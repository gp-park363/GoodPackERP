"""역할·권한·사용자 관리 (설계 v1.4 개정안 3.13): 서비스 규칙과 화면."""

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.auth import admin as svc
from app.core.auth.models import AppUser, RolePermission, UserSession
from app.core.auth.permissions import ADMIN_USERS
from app.core.auth.service import authenticate, create_user, user_permissions
from app.core.db import get_db
from app.core.errors import BusinessError
from app.web.erp.main import app
from tests.service.conftest import PASSWORD
from tests.service.test_auth import csrf_of, login

pytestmark = pytest.mark.db


@pytest.fixture
def admin_user(db: Session) -> AppUser:
    """마지막 관리자 보호 규칙 때문에 관리자 한 명을 깔아 둔다."""
    return create_user(db, "adm-base", "기본 관리자", PASSWORD, roles=("sysadmin",))


# ================================================================ 권한 등록부


def test_registry_loads_every_module() -> None:
    reg = svc.load_registry()
    for code in ("admin.users", "masterdata.view", "sales.order.confirm", "shipping.view"):
        assert code in reg
    groups = dict(svc.grouped("erp"))
    assert "시스템" in groups and "영업" in groups
    assert all(svc.scope_of(p.code) == "portal" for _, ps in svc.grouped("portal") for p in ps)


# ================================================================ 역할


def test_masterdata_admin_role(db: Session) -> None:
    """기준정보 관리자 (12/16): 기준정보 권한 전체, 시스템 관리 권한은 없다."""
    from app.core.auth.permissions import has

    u = create_user(db, "md-admin", "기준정보 관리자", PASSWORD, roles=("masterdata_admin",))
    perms = user_permissions(db, u.id)
    reg = svc.load_registry()
    md = [c for c in reg if c.startswith("masterdata.")]
    assert md and all(has(perms, c) for c in md)
    assert not has(perms, ADMIN_USERS) and not has(perms, "admin.settings")
    assert not has(perms, "sales.order.confirm")


def test_create_role_copies_permissions(db: Session, admin_user: AppUser) -> None:
    role = svc.create_role(db, "design_head", "디자인 팀장", "erp", copy_from="sales")
    assert role.scope == "erp"
    assert svc.role_grants(db, "design_head") == svc.role_grants(db, "sales")
    log = db.scalar(
        select(audit.AuditLog)
        .where(audit.AuditLog.entity == "role")
        .order_by(audit.AuditLog.id.desc())
    )
    assert log is not None and (log.summary or "").startswith("design_head")


@pytest.mark.parametrize("code", ["Design", "1abc", "a", "has space", "sales"])
def test_create_role_rejects_bad_or_duplicate_code(
    db: Session, admin_user: AppUser, code: str
) -> None:
    with pytest.raises(BusinessError):
        svc.create_role(db, code, "이름", "erp")


def test_set_role_permissions_codes_and_patterns(db: Session, admin_user: AppUser) -> None:
    role = svc.create_role(db, "t_role", "테스트", "erp")
    added, removed = svc.set_role_permissions(
        db, role, ["sales.view", "sales.order.edit"], "costing.*\n\n"
    )
    assert added == ["costing.*", "sales.order.edit", "sales.view"] and removed == []
    rows, patterns, unknown = svc.grant_table(db, role)
    assert patterns == ["costing.*"] and unknown == []
    flat = {g.perm.code: g for _, gs in rows for g in gs}
    assert flat["sales.view"].direct and not flat["sales.quote.edit"].direct
    assert flat["costing.close"].via == ("costing.*",) and not flat["costing.close"].direct
    # 다시 저장: 하나 빼고 패턴 지우기
    added, removed = svc.set_role_permissions(db, role, ["sales.view"], "")
    assert added == [] and removed == ["costing.*", "sales.order.edit"]
    # 바뀐 게 없으면 감사 로그도 없다
    count = len(svc.role_history(db, "t_role"))
    assert svc.set_role_permissions(db, role, ["sales.view"], "") == ([], [])
    assert len(svc.role_history(db, "t_role")) == count


@pytest.mark.parametrize(
    ("codes", "patterns", "msg"),
    [
        (["no.such"], "", "없는 권한"),
        (["portal.po.view"], "", "줄 수 없어요"),
        ([], "nothing.*", "맞는 권한이 없어요"),
        ([], "portal.*", "밖의 권한"),
        ([], "no.such", "없는 권한"),
    ],
)
def test_set_role_permissions_validates(
    db: Session, admin_user: AppUser, codes: list[str], patterns: str, msg: str
) -> None:
    role = svc.create_role(db, "t_val", "검증", "erp")
    with pytest.raises(BusinessError, match=msg):
        svc.set_role_permissions(db, role, codes, patterns)


def test_unknown_codes_are_kept(db: Session, admin_user: AppUser) -> None:
    role = svc.create_role(db, "t_old", "옛 권한", "erp")
    db.add(RolePermission(role_code="t_old", permission="old.removed.perm"))
    db.flush()
    svc.set_role_permissions(db, role, ["sales.view"], "")
    assert svc.role_grants(db, "t_old") == {"old.removed.perm", "sales.view"}


def test_cannot_remove_last_admin_permission(db: Session) -> None:
    """관리자가 한 명뿐이면 sysadmin의 '*'를 지우거나 역할을 끌 수 없다."""
    for uid in svc.users_with_permission(db, ADMIN_USERS):
        svc.get_user(db, uid).is_active = False
    db.flush()
    create_user(db, "adm-only", "유일 관리자", PASSWORD, roles=("sysadmin",))
    role = svc.get_role(db, "sysadmin")
    with pytest.raises(BusinessError, match="관리할 사람이 아무도"):
        svc.set_role_permissions(db, role, [], "")
    with pytest.raises(BusinessError, match="관리할 사람이 아무도"):
        svc.set_role_active(db, role, False)


# ================================================================ 사용자


def test_add_user_and_roles(db: Session, admin_user: AppUser) -> None:
    u = svc.add_user(db, "Kim.Design", "김디자인", PASSWORD, roles=["design"], employee_no="E100")
    assert u.login == "kim.design" and svc.user_role_codes(u) == ["design"]
    assert "masterdata.view" in user_permissions(db, u.id)
    svc.set_user_roles(db, u, ["design", "sales"])
    assert svc.user_role_codes(u) == ["design", "sales"]
    effective = {p.code for p in svc.effective_permissions(db, u)}
    assert "sales.view" in effective and "admin.users" not in effective
    actions = [h.action for h in svc.user_history(db, u.id)]
    assert actions[:2] == ["set_roles", "create"]


def test_barochannel_use_partner_only(
    db: Session, admin_user: AppUser, make_user: Callable[..., AppUser]
) -> None:
    """바로채널 사용 여부 (12/23): 협력사 계정만 켠다, 본인 정보 저장(None)은 그대로 둔다."""
    partner = db.get_one(AppUser, make_user(partner=True).id)
    svc.update_user(db, partner, {"name": partner.name}, barochannel_use=True)
    assert partner.barochannel_use
    svc.update_user(db, partner, {"name": partner.name})
    assert partner.barochannel_use
    svc.update_user(db, partner, {"name": partner.name}, barochannel_use=False)
    assert not partner.barochannel_use
    internal = svc.add_user(db, "baro.in", "내부", PASSWORD, barochannel_use=True)
    assert not internal.barochannel_use


def test_department_internal_only(
    db: Session, admin_user: AppUser, make_user: Callable[..., AppUser]
) -> None:
    """부서 (12/23): 내부 계정만, 목록에서 부서로 찾는다. 재무 역할 이름은 경리로."""
    u = svc.add_user(db, "dept.in", "내부", PASSWORD, department="경리부")
    assert u.department == "경리부"
    assert u in svc.list_users(db, department="경리부")
    assert u not in svc.list_users(db, department="영업부")
    svc.update_user(db, u, {"department": ""})
    assert u.department is None
    partner = db.get_one(AppUser, make_user(partner=True).id)
    svc.update_user(db, partner, {"department": "영업부"})
    assert partner.department is None
    names = {r.code: r.name for r, _, _ in svc.list_roles(db)}
    assert (names["finance"], names["finance_lead"], names["view_finance"]) == (
        "경리",
        "경리리더",
        "경리조회",
    )


@pytest.mark.parametrize(
    ("kwargs", "msg"),
    [
        ({"login": "adm-base"}, "이미 있는 아이디"),
        ({"password": "short"}, "8자 이상"),
        ({"roles": ["partner_work"]}, "줄 수 없어요"),
        ({"kind": "partner"}, "소속 협력사"),
        ({"name": " "}, "이름"),
        ({"employee_no": "DUP1"}, "사원번호"),
        ({"department": "총무부"}, "부서는"),
    ],
)
def test_add_user_validates_before_saving(
    db: Session, admin_user: AppUser, kwargs: dict[str, Any], msg: str
) -> None:
    admin_user.employee_no = "DUP1"
    db.flush()
    args: dict[str, Any] = {"login": "new.user", "name": "새 사용자", "password": PASSWORD}
    args |= kwargs
    before = db.scalar(select(AppUser.id).order_by(AppUser.id.desc()))
    with pytest.raises(BusinessError, match=msg):
        svc.add_user(
            db,
            args.pop("login"),
            args.pop("name"),
            args.pop("password"),
            **args,
        )
    assert db.scalar(select(AppUser.id).order_by(AppUser.id.desc())) == before


def test_deactivate_revokes_sessions_and_blocks_login(db: Session, admin_user: AppUser) -> None:
    u = svc.add_user(db, "leaver", "퇴사자", PASSWORD, roles=["sales"])
    db.add(
        UserSession(
            token_hash="x" * 64,
            user_id=u.id,
            app="erp",
            csrf_token="c",
            last_seen_at=svc_now(),
            expires_at=svc_now(),
        )
    )
    db.flush()
    svc.set_user_active(db, u, False)
    sess = db.scalar(select(UserSession).where(UserSession.user_id == u.id))
    assert sess is not None and sess.revoked_at is not None
    with pytest.raises(BusinessError):
        authenticate(db, "leaver", PASSWORD, "erp", None)
    svc.set_user_active(db, u, True)
    assert authenticate(db, "leaver", PASSWORD, "erp", None).id == u.id


def test_reset_password(db: Session, admin_user: AppUser) -> None:
    u = svc.add_user(db, "forgot", "잊은 사람", PASSWORD)
    u.failed_login_count = 4
    svc.reset_password(db, u, "brand-new-pass")
    assert u.failed_login_count == 0
    assert authenticate(db, "forgot", "brand-new-pass", "erp", None).id == u.id
    with pytest.raises(BusinessError, match="8자 이상"):
        svc.reset_password(db, u, "short")


def test_cannot_strip_last_admin_user(db: Session) -> None:
    for uid in svc.users_with_permission(db, ADMIN_USERS):
        svc.get_user(db, uid).is_active = False
    db.flush()
    only = create_user(db, "adm-last", "마지막 관리자", PASSWORD, roles=("sysadmin",))
    with pytest.raises(BusinessError, match="관리할 사람이 아무도"):
        svc.set_user_roles(db, only, [])
    with pytest.raises(BusinessError, match="관리할 사람이 아무도"):
        svc.set_user_active(db, only, False)
    second = create_user(db, "adm-2", "둘째 관리자", PASSWORD, roles=("sysadmin",))
    svc.set_user_roles(db, only, [])  # 다른 관리자가 있으면 된다
    assert svc.users_with_permission(db, ADMIN_USERS) == [second.id]


def test_holders(db: Session, admin_user: AppUser) -> None:
    u = svc.add_user(db, "holder", "보유자", PASSWORD, roles=["sales"])
    role_rows, users = svc.holders(db, "sales.order.confirm")
    assert ("sysadmin", ["*"]) in [(r.code, v) for r, v in role_rows]
    ids = {h.user.id for h in users}
    assert admin_user.id in ids
    has_sales_confirm = "sales.order.confirm" in user_permissions(db, u.id)
    assert (u.id in ids) == has_sales_confirm


def svc_now():
    from app.core import clock

    return clock.now()


# ================================================================ 화면


@pytest.fixture
def client(make_user: Callable[..., AppUser], db: Session) -> Iterator[TestClient]:
    def override() -> Iterator[Session]:
        sp = db.begin_nested()
        try:
            yield db
            if sp.is_active:
                sp.commit()
        except Exception:
            if sp.is_active:
                sp.rollback()
            raise

    c = TestClient(app)
    login(c, make_user(roles=("sysadmin",)))
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    app.dependency_overrides[get_db] = override
    yield c
    app.dependency_overrides.pop(get_db, None)


def test_admin_screens_and_flow(client: TestClient, db: Session) -> None:
    for url in (
        "/admin/users",
        "/admin/roles",
        "/admin/users/new",
        "/admin/roles/sales",
        "/admin/permissions/sales.order.confirm",
    ):
        r = client.get(url)
        assert r.status_code == 200, f"{url}: {r.status_code}"
    assert "역할·권한" in client.get("/admin/users").text  # 관리 탭
    # 검색 결과만 다시 그릴 때(HX-Target=results)도 상태 칩이 그려진다 (12/23 검색 오류)
    part = client.get(
        "/admin/users?q=&dept=", headers={"HX-Request": "true", "HX-Target": "results"}
    )
    assert part.status_code == 200 and "<table" in part.text and "<html" not in part.text

    r = client.post(
        "/admin/roles/new",
        data={"code": "design_head", "name": "디자인 팀장", "copy_from": "design"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/roles/design_head")
    r = client.post(
        "/admin/roles/design_head/permissions",
        data={"perm": ["masterdata.view", "masterdata.layout.edit"], "patterns": "sales.*"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert svc.role_grants(db, "design_head") == {
        "masterdata.view",
        "masterdata.layout.edit",
        "sales.*",
    }
    page = client.get("/admin/roles/design_head").text
    assert "패턴 포함 sales.*" in page

    r = client.post(
        "/admin/users/new",
        data={
            "kind": "internal",
            "login": "lee.d",
            "name": "이디자인",
            "password": PASSWORD,
            "role": ["design_head"],
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    user = db.scalar(select(AppUser).where(AppUser.login == "lee.d"))
    assert user is not None and svc.user_role_codes(user) == ["design_head"]
    detail = client.get(f"/admin/users/{user.id}").text
    assert "디자인 팀장" in detail and "판 구성 작성" in detail

    # 오류는 폼에 다시 보여 준다 (아이디 중복)
    r = client.post(
        "/admin/users/new",
        data={"kind": "internal", "login": "lee.d", "name": "중복", "password": PASSWORD},
    )
    assert r.status_code == 422 and "이미 있는 아이디" in r.text

    r = client.post(f"/admin/users/{user.id}/deactivate", follow_redirects=False)
    assert r.status_code == 303 and not user.is_active


def test_admin_screens_need_permission(make_user: Callable[..., AppUser]) -> None:
    c = TestClient(app)
    login(c, make_user(roles=("sales",)))
    assert c.get("/admin/users").status_code == 403
    assert c.get("/admin/roles").status_code == 403
    assert "역할·권한" not in c.get("/").text
