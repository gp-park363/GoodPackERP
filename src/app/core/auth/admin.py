"""역할·권한·사용자 관리 (설계 v1.4 개정안 3.13).

- 권한 코드는 코드에서 정의한다(permissions.define). 이 화면은 역할에 무엇을 줄지(role_permission)와
  사용자에게 어떤 역할을 줄지(user_role)를 바꾼다.
- 부여 값은 코드 하나 또는 패턴("sales.*", "*")이다. 화면은 코드를 체크박스로, 패턴을 글자로 다룬다.
- 시스템 관리자가 모두 사라지는 변경(마지막 관리자의 역할 제거·비활성화 등)은 막는다.
- 바꿀 때마다 감사 로그를 남긴다 (역할은 entity_id 대신 summary에 역할 코드).
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core import setting as settings_store
from app.core.auth import permissions
from app.core.auth.models import AppUser, Role, RolePermission, UserRole, UserSession
from app.core.auth.service import (
    ERP_IDLE_MINUTES,
    PORTAL_IDLE_MINUTES,
    create_user,
    hash_password,
    revoke_session,
    revoke_user_sessions,
    users_with_permission,
)
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError

ROLE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
SCOPES = {"erp": "내부 ERP", "portal": "협력사 포털"}
USER_KINDS = {"internal": "내부", "partner": "협력사"}
KIND_SCOPE = {"internal": "erp", "partner": "portal"}


# ================================================================ 권한 목록


def load_registry() -> dict[str, permissions.Permission]:
    """모든 모듈의 권한 코드를 등록부에 올린다 (domain/*/permissions.py)."""
    import app.domain as domain

    for mod in pkgutil.iter_modules(domain.__path__):
        if mod.ispkg:
            try:
                importlib.import_module(f"app.domain.{mod.name}.permissions")
            except ModuleNotFoundError as e:
                if e.name != f"app.domain.{mod.name}.permissions":
                    raise
    return permissions.REGISTRY


def scope_of(code: str) -> str:
    return "portal" if code.startswith("portal.") else "erp"


def grouped(scope: str) -> list[tuple[str, list[permissions.Permission]]]:
    """화면용: 그룹별 권한 (등록 순서 유지)."""
    out: dict[str, list[permissions.Permission]] = {}
    for p in load_registry().values():
        if scope_of(p.code) == scope:
            out.setdefault(p.group, []).append(p)
    return list(out.items())


def is_pattern(value: str) -> bool:
    return any(ch in value for ch in "*?[")


@dataclass(frozen=True)
class Grant:
    """역할 화면 한 줄: 직접 부여(체크박스)와 패턴으로 포함되는지."""

    perm: permissions.Permission
    direct: bool
    via: tuple[str, ...]  # 이 권한을 포함하는 패턴


def role_grants(db: Session, role_code: str) -> set[str]:
    return set(
        db.scalars(select(RolePermission.permission).where(RolePermission.role_code == role_code))
    )


def grant_table(
    db: Session, role: Role
) -> tuple[list[tuple[str, list[Grant]]], list[str], list[str]]:
    """(그룹별 줄, 패턴 목록, 등록부에 없는 코드 목록)."""
    granted = role_grants(db, role.code)
    patterns = sorted(g for g in granted if is_pattern(g))
    registry = load_registry()
    unknown = sorted(g for g in granted if not is_pattern(g) and g not in registry)
    rows = [
        (
            group,
            [
                Grant(
                    p,
                    p.code in granted,
                    tuple(pt for pt in patterns if permissions.matches(pt, p.code)),
                )
                for p in perms
            ],
        )
        for group, perms in grouped(role.scope)
    ]
    return rows, patterns, unknown


# ================================================================ 관리자 보호


def _ensure_admin_remains(db: Session) -> None:
    db.flush()
    if not users_with_permission(db, permissions.ADMIN_USERS):
        raise BusinessError(
            "사용자·역할을 관리할 사람이 아무도 없게 돼요.",
            "다른 사람에게 '사용자·역할 관리' 권한을 먼저 준 뒤 바꿔 주세요.",
        )


# ================================================================ 역할


def get_role(db: Session, code: str) -> Role:
    role = db.get(Role, code)
    if role is None:
        raise NotFoundError("역할을 찾을 수 없어요.")
    return role


def list_roles(db: Session) -> list[tuple[Role, int, int]]:
    """(역할, 사용자 수, 부여 수)."""
    users = dict(
        db.execute(
            select(UserRole.role_code, func.count())
            .join(AppUser, AppUser.id == UserRole.user_id)
            .where(AppUser.is_active.is_(True))
            .group_by(UserRole.role_code)
        ).all()
    )
    grants = dict(
        db.execute(
            select(RolePermission.role_code, func.count()).group_by(RolePermission.role_code)
        ).all()
    )
    roles = db.scalars(select(Role).order_by(Role.scope, Role.sort_order, Role.code)).all()
    return [(r, users.get(r.code, 0), grants.get(r.code, 0)) for r in roles]


def create_role(
    db: Session,
    code: str,
    name: str,
    scope: str,
    description: str | None = None,
    copy_from: str | None = None,
) -> Role:
    code = (code or "").strip().lower()
    name = (name or "").strip()
    if not ROLE_CODE_RE.match(code):
        raise BusinessError(
            "역할 코드는 영문 소문자로 시작하고 영문 소문자·숫자·밑줄만 써요 (2~31자).",
            "예: design_lead",
        )
    if not name:
        raise BusinessError("역할 이름을 넣어 주세요.")
    if db.get(Role, code) is not None:
        raise BusinessError(f"이미 있는 역할 코드예요: {code}")
    source = get_role(db, copy_from) if copy_from else None
    if source is not None:
        scope = source.scope
    if scope not in SCOPES:
        raise BusinessError("역할 범위는 내부 ERP 또는 협력사 포털이에요.")
    last = db.scalar(select(func.max(Role.sort_order)).where(Role.scope == scope)) or 0
    role = Role(
        code=code,
        name=name,
        scope=scope,
        description=(description or "").strip() or None,
        sort_order=last + 10,
        is_active=True,
    )
    db.add(role)
    db.flush()
    copied = sorted(role_grants(db, source.code)) if source else []
    for perm in copied:
        db.add(RolePermission(role_code=code, permission=perm))
    db.flush()
    audit.record(
        db,
        "create",
        "role",
        after={"code": code, "name": name, "scope": scope, "permissions": copied},
        summary=f"{code} {name}" + (f" (복사: {source.code})" if source else ""),
    )
    return role


def update_role(
    db: Session, role: Role, name: str, description: str | None, sort_order: int | None = None
) -> Role:
    name = (name or "").strip()
    if not name:
        raise BusinessError("역할 이름을 넣어 주세요.")
    before = audit.snapshot(role)
    role.name = name
    role.description = (description or "").strip() or None
    if sort_order is not None:
        role.sort_order = sort_order
    audit.record(db, "update", "role", before=before, after=audit.snapshot(role), summary=role.code)
    return role


def set_role_active(db: Session, role: Role, active: bool) -> None:
    if role.is_active == active:
        return
    role.is_active = active
    if not active:
        _ensure_admin_remains(db)
    audit.record(db, "activate" if active else "deactivate", "role", summary=role.code)


def set_role_permissions(
    db: Session, role: Role, codes: list[str] | set[str], patterns_text: str | None
) -> tuple[list[str], list[str]]:
    """역할의 부여 값을 통째로 바꾼다. (추가된 값, 빠진 값)을 돌려준다.

    codes = 체크한 권한 코드, patterns_text = 한 줄에 하나씩 패턴.
    등록부에 없는 기존 코드(모듈에서 없어진 권한)는 건드리지 않는다.
    """
    registry = load_registry()
    wanted: set[str] = set()
    for code in codes:
        if code not in registry:
            raise BusinessError(f"없는 권한 코드예요: {code}")
        if scope_of(code) != role.scope:
            raise BusinessError(
                f"{registry[code].label}은(는) {SCOPES[role.scope]} 역할에 줄 수 없어요."
            )
        wanted.add(code)
    for line in (patterns_text or "").splitlines():
        pt = line.strip()
        if not pt:
            continue
        if not is_pattern(pt):
            if pt not in registry:
                raise BusinessError(f"없는 권한 코드예요: {pt}")
            wanted.add(pt)
            continue
        hits = [c for c in registry if permissions.matches(pt, c)]
        if not hits:
            raise BusinessError(f"'{pt}' 패턴에 맞는 권한이 없어요.", "예: sales.*, *.view")
        if pt != "*" and any(scope_of(c) != role.scope for c in hits):
            raise BusinessError(f"'{pt}' 패턴에 {SCOPES[role.scope]} 밖의 권한이 들어가요.")
        wanted.add(pt)

    current = role_grants(db, role.code)
    keep_unknown = {g for g in current if not is_pattern(g) and g not in registry}
    wanted |= keep_unknown
    added = sorted(wanted - current)
    removed = sorted(current - wanted)
    if not added and not removed:
        return [], []
    for perm in removed:
        row = db.get(RolePermission, (role.code, perm))
        if row is not None:
            db.delete(row)
    for perm in added:
        db.add(RolePermission(role_code=role.code, permission=perm))
    if removed:
        _ensure_admin_remains(db)
    audit.record(
        db,
        "set_permissions",
        "role",
        before={"removed": removed},
        after={"added": added},
        summary=role.code,
    )
    return added, removed


def role_history(db: Session, code: str, limit: int = 50) -> list[audit.AuditLog]:
    return list(
        db.scalars(
            select(audit.AuditLog)
            .where(
                audit.AuditLog.entity == "role",
                or_(audit.AuditLog.summary == code, audit.AuditLog.summary.like(f"{code} %")),
            )
            .order_by(audit.AuditLog.id.desc())
            .limit(limit)
        )
    )


def role_members(db: Session, code: str) -> list[AppUser]:
    return list(
        db.scalars(
            select(AppUser)
            .join(UserRole, UserRole.user_id == AppUser.id)
            .where(UserRole.role_code == code)
            .order_by(AppUser.is_active.desc(), AppUser.name)
        )
    )


# ================================================================ 권한별 보유자


@dataclass(frozen=True)
class Holder:
    user: AppUser
    roles: tuple[Role, ...]  # 이 권한을 주는 역할


def holders(db: Session, code: str) -> tuple[list[tuple[Role, list[str]]], list[Holder]]:
    """권한 하나를 가진 (역할, 부여 값) 목록과 활성 사용자 목록."""
    if code not in load_registry():
        raise NotFoundError("권한을 찾을 수 없어요.")
    by_role: dict[str, list[str]] = {}
    for role_code, perm in db.execute(select(RolePermission.role_code, RolePermission.permission)):
        if permissions.matches(perm, code):
            by_role.setdefault(role_code, []).append(perm)
    roles = {r.code: r for r in db.scalars(select(Role).where(Role.code.in_(by_role)))}
    role_rows = [(roles[c], sorted(v)) for c, v in sorted(by_role.items()) if c in roles]
    active_roles = [c for c, r in roles.items() if r.is_active]
    users: dict[int, tuple[AppUser, list[Role]]] = {}
    for user, role_code in db.execute(
        select(AppUser, UserRole.role_code)
        .join(UserRole, UserRole.user_id == AppUser.id)
        .where(UserRole.role_code.in_(active_roles), AppUser.is_active.is_(True))
        .order_by(AppUser.name)
    ):
        users.setdefault(user.id, (user, []))[1].append(roles[role_code])
    return role_rows, [Holder(u, tuple(rs)) for u, rs in users.values()]


# ================================================================ 사용자


def get_user(db: Session, user_id: int) -> AppUser:
    user = db.get(AppUser, user_id)
    if user is None:
        raise NotFoundError("사용자를 찾을 수 없어요.")
    return user


def list_users(
    db: Session,
    q: str | None = None,
    kind: str | None = None,
    active: str | None = None,
    department: str | None = None,
) -> list[AppUser]:
    stmt = select(AppUser)
    if department in DEPARTMENTS:
        stmt = stmt.where(AppUser.department == department)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(AppUser.login.ilike(like), AppUser.name.ilike(like), AppUser.email.ilike(like))
        )
    if kind in USER_KINDS:
        stmt = stmt.where(AppUser.kind == kind)
    if active == "y":
        stmt = stmt.where(AppUser.is_active.is_(True))
    elif active == "n":
        stmt = stmt.where(AppUser.is_active.is_(False))
    return list(db.scalars(stmt.order_by(AppUser.is_active.desc(), AppUser.name).limit(500)))


def user_role_codes(user: AppUser) -> list[str]:
    return sorted(r.role_code for r in user.roles)


USER_FIELDS = ("name", "email", "phone", "employee_no", "department", "process_codes")
# 내부 계정의 부서 (12/23). 표시·찾기용이고 권한은 역할로 준다
DEPARTMENTS = ("영업부", "디자인부", "생산부", "관리부", "경리부", "개발부")


def _clean_user_values(db: Session, values: dict[str, str | None], user_id: int | None) -> dict:
    out = {k: ((values.get(k) or "").strip() or None) for k in USER_FIELDS if k in values}
    if "name" in out and not out["name"]:
        raise BusinessError("이름을 넣어 주세요.")
    emp = out.get("employee_no")
    if emp and db.scalar(
        select(AppUser.id).where(AppUser.employee_no == emp, AppUser.id != (user_id or 0))
    ):
        raise BusinessError(f"이미 쓰는 사원번호예요: {emp}")
    dept = out.get("department")
    if dept and dept not in DEPARTMENTS:
        raise BusinessError(f"부서는 {'·'.join(DEPARTMENTS)} 중에서 골라 주세요.")
    procs = out.get("process_codes")
    if procs:  # 담당 공정 (공정 팀장, 12/16): "op01 op05" → "OP01, OP05"
        codes = [c.upper() for c in procs.replace(",", " ").split()]
        out["process_codes"] = ", ".join(dict.fromkeys(codes))
    return out


def add_user(
    db: Session,
    login: str,
    name: str,
    password: str,
    *,
    kind: str = "internal",
    partner_id: int | None = None,
    roles: list[str] | tuple[str, ...] = (),
    email: str | None = None,
    phone: str | None = None,
    employee_no: str | None = None,
    barochannel_use: bool = False,
    department: str | None = None,
) -> AppUser:
    if kind not in USER_KINDS:
        raise BusinessError("사용자 구분은 내부 또는 협력사예요.")
    if kind == "partner" and partner_id is None:
        raise BusinessError("협력사 사용자는 소속 협력사를 골라 주세요.")
    if not (login or "").strip():
        raise BusinessError("아이디를 넣어 주세요.")
    # 저장 전에 모두 검사한다 (화면이 오류를 폼에 다시 보여 줄 때 절반만 저장된 상태가 없게)
    if db.scalar(select(AppUser.id).where(AppUser.login == login.strip().lower())):
        raise BusinessError(f"이미 있는 아이디예요: {login.strip().lower()}")
    hash_password(password)
    for code in roles:
        role = get_role(db, code)
        if role.scope != KIND_SCOPE[kind]:
            raise BusinessError(f"{role.name} 역할은 {USER_KINDS[kind]} 사용자에게 줄 수 없어요.")
    extra = _clean_user_values(
        db,
        {
            "name": name,
            "email": email,
            "phone": phone,
            "employee_no": employee_no,
            "department": department if kind == "internal" else None,
        },
        None,
    )
    user = create_user(
        db,
        login,
        extra["name"],
        password,
        kind=kind,  # type: ignore[arg-type]
        partner_id=partner_id if kind == "partner" else None,
        roles=roles,
    )
    for k in ("email", "phone", "employee_no", "department"):
        setattr(user, k, extra.get(k))
    user.barochannel_use = kind == "partner" and barochannel_use
    user.must_change_password = True  # 첫 로그인 때 본인이 바꾼다 (12/21)
    db.flush()
    audit.record(
        db,
        "create",
        "app_user",
        user.id,
        after={
            "login": user.login,
            "name": user.name,
            "kind": kind,
            "department": user.department,
            "roles": sorted(roles),
        },
        summary=user.login,
    )
    return user


def update_user(
    db: Session,
    user: AppUser,
    values: dict[str, str | None],
    *,
    barochannel_use: bool | None = None,
) -> AppUser:
    """barochannel_use: 관리자 화면에서만 넘긴다 (None이면 그대로). 협력사 계정만 켤 수 있다."""
    clean = _clean_user_values(db, values, user.id)
    if user.kind != "internal":
        clean.pop("department", None)  # 부서는 내부 계정만
    before = audit.snapshot(user, exclude={"password_hash"})
    for k, v in clean.items():
        setattr(user, k, v)
    if barochannel_use is not None:
        user.barochannel_use = user.kind == "partner" and barochannel_use
    audit.record(
        db,
        "update",
        "app_user",
        user.id,
        before=before,
        after=audit.snapshot(user, exclude={"password_hash"}),
        summary=user.login,
    )
    return user


def set_user_roles(db: Session, user: AppUser, codes: list[str] | set[str]) -> None:
    scope = KIND_SCOPE[user.kind]
    wanted = set(codes)
    for code in wanted:
        role = get_role(db, code)
        if role.scope != scope:
            raise BusinessError(
                f"{role.name} 역할은 {USER_KINDS[user.kind]} 사용자에게 줄 수 없어요."
            )
    current = set(user_role_codes(user))
    added, removed = sorted(wanted - current), sorted(current - wanted)
    if not added and not removed:
        return
    for ur in list(user.roles):
        if ur.role_code in removed:
            user.roles.remove(ur)
    for code in added:
        user.roles.append(UserRole(user_id=user.id, role_code=code))
    if removed:
        _ensure_admin_remains(db)
    audit.record(
        db,
        "set_roles",
        "app_user",
        user.id,
        before={"roles": sorted(current)},
        after={"roles": sorted(wanted)},
        summary=user.login,
    )


def set_user_active(db: Session, user: AppUser, active: bool) -> None:
    if user.is_active == active:
        return
    if not active and user.id == current_actor().user_id:
        raise BusinessError("내 계정은 사용 안 함으로 바꿀 수 없어요.")
    user.is_active = active
    if not active:
        _ensure_admin_remains(db)
        revoke_user_sessions(db, user.id)
    else:
        user.failed_login_count = 0
        user.locked_until = None
    audit.record(
        db, "activate" if active else "deactivate", "app_user", user.id, summary=user.login
    )


def reset_password(db: Session, user: AppUser, password: str) -> None:
    """관리자가 새 비밀번호를 정해 준다. 로그인 중인 세션은 모두 끊는다.
    남이 정해 준 비밀번호는 다음 로그인 때 본인이 바꾼다 (12/21)."""
    user.password_hash = hash_password(password)
    user.must_change_password = user.id != current_actor().user_id
    user.failed_login_count = 0
    user.locked_until = None
    revoke_user_sessions(db, user.id)
    audit.record(db, "reset_password", "app_user", user.id, summary=user.login)


def user_history(db: Session, user_id: int, limit: int = 50) -> list[audit.AuditLog]:
    return list(
        db.scalars(
            select(audit.AuditLog)
            .where(
                audit.AuditLog.entity == "app_user",
                audit.AuditLog.entity_id == user_id,
                audit.AuditLog.action.notin_(("login", "login_failed")),
            )
            .order_by(audit.AuditLog.id.desc())
            .limit(limit)
        )
    )


def effective_permissions(db: Session, user: AppUser) -> list[permissions.Permission]:
    """사용자가 실제로 가진 권한 (활성 역할의 부여 값을 펼친 결과)."""
    granted = set(
        db.scalars(
            select(RolePermission.permission)
            .join(UserRole, UserRole.role_code == RolePermission.role_code)
            .join(Role, Role.code == UserRole.role_code)
            .where(UserRole.user_id == user.id, Role.is_active.is_(True))
        )
    )
    return [p for p in load_registry().values() if permissions.has(granted, p.code)]


# ------------------------------------------------------------ 접속 현황 (12/23 묶음 4)


@dataclass
class LiveSession:
    session: UserSession
    user: AppUser
    device: str
    idle_until: datetime


def device_of(user_agent: str | None) -> str:
    """브라우저 정보를 짧게: 'Windows · Chrome', 'iPhone · Safari'."""
    ua = user_agent or ""
    os_ = next(
        (
            name
            for key, name in (
                ("iPhone", "iPhone"),
                ("iPad", "iPad"),
                ("Android", "Android"),
                ("Windows", "Windows"),
                ("Mac OS X", "Mac"),
                ("CrOS", "ChromeOS"),
                ("Linux", "Linux"),
            )
            if key in ua
        ),
        "",
    )
    browser = next(
        (
            name
            for key, name in (
                ("Whale/", "Whale"),
                ("SamsungBrowser/", "삼성 인터넷"),
                ("Edg/", "Edge"),
                ("KAKAOTALK", "카카오톡"),
                ("Firefox/", "Firefox"),
                ("CriOS/", "Chrome"),
                ("Chrome/", "Chrome"),
                ("Safari/", "Safari"),
            )
            if key in ua
        ),
        "",
    )
    text = " · ".join(x for x in (os_, browser) if x)
    return text or (ua[:40] if ua else "알 수 없음")


def live_sessions(db: Session, app: str | None = None, *, q: str = "") -> list[LiveSession]:
    """지금 쓸 수 있는 세션 (폐기·만료·유휴 만료 전). 최근에 쓴 순."""
    now = clock.now()
    idle = {
        "erp": timedelta(minutes=settings_store.get(db, ERP_IDLE_MINUTES)),
        "portal": timedelta(minutes=settings_store.get(db, PORTAL_IDLE_MINUTES)),
    }
    stmt = (
        select(UserSession, AppUser)
        .join(AppUser, AppUser.id == UserSession.user_id)
        .where(
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
            UserSession.last_seen_at > now - max(idle.values()),
            AppUser.is_active.is_(True),
        )
        .order_by(UserSession.last_seen_at.desc())
    )
    if app:
        stmt = stmt.where(UserSession.app == app)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(AppUser.name.ilike(like), AppUser.login.ilike(like), UserSession.ip.ilike(like))
        )
    out: list[LiveSession] = []
    for sess, user in db.execute(stmt).all():
        until = min(sess.last_seen_at + idle[sess.app], sess.expires_at)
        if until > now:
            out.append(LiveSession(sess, user, device_of(sess.user_agent), until))
    return out


def locked_users(db: Session, kind: str | None = None) -> list[AppUser]:
    stmt = select(AppUser).where(AppUser.locked_until > clock.now()).order_by(AppUser.locked_until)
    if kind:
        stmt = stmt.where(AppUser.kind == kind)
    return list(db.scalars(stmt))


def get_session(db: Session, session_id: int) -> UserSession:
    sess = db.get(UserSession, session_id)
    if sess is None:
        raise NotFoundError("접속 기록이 없어요.")
    return sess


def force_logout(db: Session, sess: UserSession, current_session_id: int | None) -> None:
    """그 화면(세션) 하나만 로그아웃시킨다. 다음에 누르는 순간 로그인 화면으로 간다."""
    if sess.id == current_session_id:
        raise BusinessError(
            "지금 쓰는 화면은 여기서 로그아웃할 수 없어요.", "오른쪽 위 메뉴에서 로그아웃해 주세요."
        )
    if sess.revoked_at is not None:
        return
    revoke_session(db, sess.id)
    user = db.get(AppUser, sess.user_id)
    audit.record(
        db,
        "logout_forced",
        "app_user",
        sess.user_id,
        summary=f"{user.login if user else sess.user_id} {sess.app} {sess.ip or ''}".strip(),
    )


def logout_everywhere(db: Session, user: AppUser, current_session_id: int | None) -> int:
    """그 사람의 모든 화면을 로그아웃시킨다 (내 계정이면 지금 화면은 남긴다)."""
    n = len(
        [
            s
            for s in live_sessions(db)
            if s.user.id == user.id and s.session.id != current_session_id
        ]
    )
    revoke_user_sessions(
        db, user.id, keep=current_session_id if user.id == current_actor().user_id else None
    )
    audit.record(db, "logout_all", "app_user", user.id, summary=f"{user.login} {n}곳")
    return n


def unlock(db: Session, user: AppUser) -> None:
    """로그인 실패로 잠긴 계정을 푼다. 비밀번호는 그대로."""
    if not (user.locked_until and user.locked_until > clock.now()) and not user.failed_login_count:
        return
    user.locked_until = None
    user.failed_login_count = 0
    audit.record(db, "unlock", "app_user", user.id, summary=user.login)
