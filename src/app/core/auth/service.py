"""로그인·세션·사용자 서비스."""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core import setting as settings_store
from app.core.auth import permissions
from app.core.auth.models import AppUser, Role, RolePermission, UserRole, UserSession
from app.core.context import Actor, acting_as
from app.core.errors import BusinessError

AppName = Literal["erp", "portal"]
APP_USER_KIND: dict[str, str] = {"erp": "internal", "portal": "partner"}
MIN_PASSWORD_LENGTH = 8
LAST_SEEN_THROTTLE = timedelta(minutes=1)

_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("timing-equalizer")

# ------------------------------------------------------------ 세션 관련 설정 (가정값)

ERP_IDLE_MINUTES = settings_store.define(
    "auth.erp_idle_minutes", int, 480, "내부 ERP 세션 유휴 만료(분)", "가정값"
)
PORTAL_IDLE_MINUTES = settings_store.define(
    "auth.portal_idle_minutes", int, 60, "포털 세션 유휴 만료(분)", "가정값"
)
SESSION_MAX_HOURS = settings_store.define(
    "auth.session_max_hours", int, 12, "세션 최대 유지(시간), 넘으면 다시 로그인", "가정값"
)


class LoginError(BusinessError):
    status_code = 401


class ForbiddenError(BusinessError):
    status_code = 403

    def __init__(
        self, message: str = "이 기능을 쓸 권한이 없어요.", hint: str | None = None
    ) -> None:
        super().__init__(message, hint or "필요하면 시스템 관리자에게 권한을 요청해 주세요.")


@dataclass(frozen=True)
class AuthInfo:
    """요청마다 세션에서 읽은 로그인 정보."""

    session_id: int
    user_id: int
    login: str
    name: str
    kind: str
    partner_id: int | None
    permissions: frozenset[str]
    csrf_token: str
    must_change_password: bool = False
    barochannel_use: bool = False  # 협력사 계정의 바로채널 사용 여부 (12/23)

    def can(self, code: str) -> bool:
        return permissions.has(self.permissions, code)

    def can_any(self, *codes: str) -> bool:
        """하나라도 있으면 (조회 권한 또는 처리 권한 등)."""
        return any(self.can(c) for c in codes)


# ------------------------------------------------------------ 비밀번호


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise BusinessError(f"비밀번호는 {MIN_PASSWORD_LENGTH}자 이상이어야 해요.")
    return _hasher.hash(password)


def _verify(hash_: str, password: str) -> bool:
    try:
        return _hasher.verify(hash_, password)
    except VerificationError, InvalidHashError:
        return False


# ------------------------------------------------------------ 사용자


def create_user(
    db: Session,
    login: str,
    name: str,
    password: str,
    *,
    kind: Literal["internal", "partner"] = "internal",
    partner_id: int | None = None,
    roles: list[str] | tuple[str, ...] = (),
) -> AppUser:
    login = login.strip().lower()
    if db.scalar(select(AppUser.id).where(AppUser.login == login)):
        raise BusinessError(f"이미 있는 아이디예요: {login}")
    user = AppUser(
        login=login,
        name=name,
        kind=kind,
        partner_id=partner_id,
        password_hash=hash_password(password),
    )
    db.add(user)
    db.flush()
    for code in roles:
        role = db.get(Role, code)
        if role is None:
            raise BusinessError(f"없는 역할이에요: {code}")
        if role.scope != ("erp" if kind == "internal" else "portal"):
            raise BusinessError(f"{role.name} 역할은 이 사용자에게 줄 수 없어요.")
        user.roles.append(UserRole(user_id=user.id, role_code=code))
    db.flush()
    return user


def user_permissions(db: Session, user_id: int) -> frozenset[str]:
    rows = db.scalars(
        select(RolePermission.permission)
        .join(UserRole, UserRole.role_code == RolePermission.role_code)
        .join(Role, Role.code == UserRole.role_code)
        .where(UserRole.user_id == user_id, Role.is_active.is_(True))
    )
    return frozenset(rows)


def users_with_permission(db: Session, code: str, *, explicit: bool = False) -> list[int]:
    """권한(패턴 포함)을 가진 활성 내부 사용자 ID. 알림 받을 담당자 찾기용 (예: 생산관리).

    explicit=True면 모든 권한('*', 시스템 관리자)만으로 갖게 된 사람은 뺀다 (담당자 목록용).
    """
    rows = db.execute(
        select(UserRole.user_id, RolePermission.permission)
        .join(RolePermission, RolePermission.role_code == UserRole.role_code)
        .join(Role, Role.code == UserRole.role_code)
        .join(AppUser, AppUser.id == UserRole.user_id)
        .where(Role.is_active.is_(True), AppUser.is_active.is_(True), AppUser.kind == "internal")
    ).all()
    perms: dict[int, set[str]] = {}
    for uid, perm in rows:
        if explicit and perm == "*":
            continue
        perms.setdefault(uid, set()).add(perm)
    return sorted(uid for uid, ps in perms.items() if permissions.has(frozenset(ps), code))


def users_with_role(db: Session, role_code: str) -> list[int]:
    """역할을 가진 활성 내부 사용자 ID (리더 알림용, 예: 영업리더)."""
    return sorted(
        db.scalars(
            select(UserRole.user_id)
            .join(Role, Role.code == UserRole.role_code)
            .join(AppUser, AppUser.id == UserRole.user_id)
            .where(
                UserRole.role_code == role_code,
                Role.is_active.is_(True),
                AppUser.is_active.is_(True),
                AppUser.kind == "internal",
            )
        ).unique()
    )


# ------------------------------------------------------------ 로그인


def _check_locked(user: AppUser, now: datetime) -> None:
    if user.locked_until and user.locked_until > now:
        minutes = int((user.locked_until - now).total_seconds() // 60) + 1
        raise LoginError(
            "로그인 실패가 많아 잠시 잠겼어요.",
            f"{minutes}분 뒤 다시 시도하거나 담당자에게 문의해 주세요.",
        )


def _count_failure(db: Session, user: AppUser, app: AppName, now: datetime) -> None:
    """비밀번호가 틀린 횟수를 세고, 한도를 넘으면 잠근다."""
    user.failed_login_count += 1
    # 두 앱 모두 외부에서 접속한다 (ERP 모바일 사용, 12/16). 잠금 해제는 관리 → 사용자
    if app == "portal":
        max_key, lock_key = (
            settings_store.PORTAL_LOGIN_MAX_FAILURES,
            settings_store.PORTAL_LOCK_MINUTES,
        )
    else:
        max_key, lock_key = (
            settings_store.ERP_LOGIN_MAX_FAILURES,
            settings_store.ERP_LOCK_MINUTES,
        )
    if user.failed_login_count >= settings_store.get(db, max_key):
        minutes = settings_store.get(db, lock_key)
        user.locked_until = now + timedelta(minutes=minutes)
        user.failed_login_count = 0


def authenticate(db: Session, login: str, password: str, app: AppName, ip: str | None) -> AppUser:
    """실패하면 LoginError.

    실패 횟수·잠금 상태는 예외 전에 세션에 반영하므로, 호출한 쪽이 예외를 잡고 커밋한다.
    """
    generic = LoginError("아이디 또는 비밀번호가 맞지 않아요.", "다시 확인해 주세요.")
    user = db.scalar(select(AppUser).where(AppUser.login == login.strip().lower()))
    if user is None:
        _verify(_DUMMY_HASH, password)  # 응답 시간으로 아이디 존재 여부를 알 수 없게
        raise generic
    now = clock.now()
    with acting_as(Actor(user_id=user.id, partner_id=user.partner_id, ip=ip)):
        _check_locked(user, now)
        if not _verify(user.password_hash, password):
            _count_failure(db, user, app, now)
            audit.record(db, "login_failed", "app_user", user.id, summary=app)
            raise generic
        if not user.is_active or user.kind != APP_USER_KIND[app]:
            audit.record(db, "login_denied", "app_user", user.id, summary=app)
            raise generic
        if _hasher.check_needs_rehash(user.password_hash):
            user.password_hash = _hasher.hash(password)
        user.failed_login_count = 0
        user.locked_until = None
        user.last_login_at = now
        audit.record(db, "login", "app_user", user.id, summary=app)
    return user


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(
    db: Session, user: AppUser, app: AppName, ip: str | None, user_agent: str | None
) -> str:
    """새 세션을 만들고 쿠키에 넣을 토큰을 돌려준다 (로그인마다 새 토큰: 세션 고정 방지)."""
    token = secrets.token_urlsafe(32)
    now = clock.now()
    max_hours = settings_store.get(db, SESSION_MAX_HOURS)
    db.add(
        UserSession(
            token_hash=_hash_token(token),
            user_id=user.id,
            app=app,
            csrf_token=secrets.token_urlsafe(32),
            last_seen_at=now,
            expires_at=now + timedelta(hours=max_hours),
            ip=ip,
            user_agent=(user_agent or "")[:300],
        )
    )
    return token


def load_session(db: Session, token: str, app: AppName, *, touch: bool = True) -> AuthInfo | None:
    """쿠키 토큰으로 세션을 읽는다. 만료·폐기·비활성 사용자면 None.

    touch=False: 사람이 누른 요청이 아니면(새 알림 확인) 유휴 시간을 늘리지 않는다.
    """
    row = db.execute(
        select(UserSession, AppUser)
        .join(AppUser, AppUser.id == UserSession.user_id)
        .where(UserSession.token_hash == _hash_token(token), UserSession.app == app)
    ).first()
    if row is None:
        return None
    sess, user = row
    now = clock.now()
    idle = settings_store.get(db, ERP_IDLE_MINUTES if app == "erp" else PORTAL_IDLE_MINUTES)
    if (
        sess.revoked_at is not None
        or sess.expires_at <= now
        or sess.last_seen_at + timedelta(minutes=idle) <= now
        or not user.is_active
    ):
        return None
    if touch and now - sess.last_seen_at > LAST_SEEN_THROTTLE:
        sess.last_seen_at = now
    return AuthInfo(
        session_id=sess.id,
        user_id=user.id,
        login=user.login,
        name=user.name,
        kind=user.kind,
        partner_id=user.partner_id,
        permissions=user_permissions(db, user.id),
        csrf_token=sess.csrf_token,
        must_change_password=user.must_change_password,
        barochannel_use=user.barochannel_use,
    )


def revoke_session(db: Session, session_id: int) -> None:
    db.execute(
        update(UserSession)
        .where(UserSession.id == session_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=func.now())
    )


def revoke_user_sessions(db: Session, user_id: int, *, keep: int | None = None) -> None:
    """비밀번호 변경·사용자 비활성화 시 모든 세션을 끊는다. keep: 남길 세션(지금 쓰는 화면)."""
    stmt = update(UserSession).where(
        UserSession.user_id == user_id, UserSession.revoked_at.is_(None)
    )
    if keep is not None:
        stmt = stmt.where(UserSession.id != keep)
    db.execute(stmt.values(revoked_at=func.now()))


def change_own_password(
    db: Session,
    user: AppUser,
    current: str,
    new: str,
    confirm: str,
    *,
    app: AppName,
    session_id: int,
) -> None:
    """본인이 비밀번호를 바꾼다 (내 정보). 지금 화면만 두고 다른 로그인은 끊는다.

    현재 비밀번호가 틀리면 로그인 실패와 똑같이 세고 잠근다. authenticate처럼 호출한 쪽이
    예외를 잡고 커밋해야 실패 횟수가 남는다.
    """
    now = clock.now()
    _check_locked(user, now)
    if not _verify(user.password_hash, current):
        _count_failure(db, user, app, now)
        audit.record(db, "password_change_failed", "app_user", user.id, summary=app)
        raise BusinessError("현재 비밀번호가 맞지 않아요.")
    if new != confirm:
        raise BusinessError("새 비밀번호가 서로 달라요.")
    if new == current:
        raise BusinessError("지금과 다른 비밀번호를 넣어 주세요.")
    user.password_hash = hash_password(new)
    user.must_change_password = False
    user.failed_login_count = 0
    user.locked_until = None
    revoke_user_sessions(db, user.id, keep=session_id)
    audit.record(db, "change_password", "app_user", user.id, summary=user.login)
