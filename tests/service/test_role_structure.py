"""역할 체계 (12/18): 업무 역할 + 리더(승인·결정만) + 조회 역할, 분류·발주별 권한.

plan/old/역할 체계 검토.md 6장.
"""

import json
from collections.abc import Callable
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock
from app.core.auth.models import AppUser
from app.domain.costing.models import Settlement
from app.domain.masterdata.models import Item, Partner
from app.domain.material import service as mat
from tests.service.test_manual_po import _sent_sub_po
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401

pytestmark = pytest.mark.db


def test_item_edit_by_category(client: TestClient, make_user: Callable[..., AppUser]) -> None:  # noqa: F811
    """완제품·구성품·원지·원단 = 영업, 부자재·부속품 = 관리."""
    sales = login_as(("sales",), make_user)
    mgmt = login_as(("management",), make_user)
    assert sales.get("/masterdata/items/new?category=F").status_code == 200
    assert sales.get("/masterdata/items/new?category=P").status_code == 200
    assert sales.get("/masterdata/items/new?category=R").status_code == 403
    page = ok(mgmt, "/masterdata/items/new?category=R")
    cats = page.split('aria-label="분류"')[1].split("</nav>")[0]
    assert "category=R" in cats and "category=F" not in cats
    assert mgmt.get("/masterdata/items/new?category=F").status_code == 403
    assert mgmt.get("/masterdata/items/new?category=P").status_code == 403
    # 목록의 새 품목 버튼은 고칠 수 있는 분류로
    assert 'href="/masterdata/items/new?category=R"' in ok(mgmt, "/masterdata/items")


def test_settlement_by_order_side(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,
) -> None:
    """정산은 발주한 쪽: 원지·원단 = 영업, 부자재·부속품 = 관리, 외주 = 영업 (12/18 2차)."""
    partner = db.scalar(select(Partner).limit(1))
    assert partner is not None
    month = f"{clock.today():%Y-%m}"
    rows = {
        k: Settlement(month=month, partner_id=partner.id, kind=k, status="draft", amount=D(1))
        for k in ("sheet", "sub", "outsource")
    }
    db.add_all(rows.values())
    db.flush()
    who = {"sheet": "sales", "sub": "management", "outsource": "sales"}
    for role in dict.fromkeys(who.values()):
        c = login_as((role,), make_user)
        for other, s in rows.items():
            r = c.post(f"/costing/settlements/{s.id}/confirm", follow_redirects=False)
            if who[other] == role:
                assert r.status_code == 303 and s.status == "confirmed", (role, other)
            elif s.status == "draft":
                assert r.status_code == 403, (role, other)


def test_unconfirm_is_design_lead(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,
) -> None:
    from app.domain.masterdata import service as md

    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    md.confirm_print(db, box, md.print_values(box))
    designer = login_as(("design",), make_user)
    page = ok(designer, f"/design/print/{box.id}")
    assert "/unconfirm" not in page and "디자인리더에게" in page
    r = designer.post(f"/design/print/{box.id}/unconfirm", data={"reason": "x"})
    assert r.status_code == 403
    lead = login_as(("design", "design_lead"), make_user)
    assert "/unconfirm" in ok(lead, f"/design/print/{box.id}")
    r = lead.post(
        f"/design/print/{box.id}/unconfirm", data={"reason": "원지 변경"}, follow_redirects=False
    )
    assert r.status_code == 303 and box.print_confirmed_at is None


def test_sub_adjust_approval_is_management_lead(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,
) -> None:
    po = _sent_sub_po(db)
    ln = po.lines[0]
    mat.request_adjust(
        db, po, ln, mat.Actor(user_id=None, partner_id=po.partner_id),
        qty=D(80), on=None, reason="재고 부족",
    )  # fmt: skip
    url = f"/purchase/orders/{po.id}/lines/{ln.id}/approve"
    mgmt = login_as(("management",), make_user)
    assert url not in ok(mgmt, f"/purchase/subs/{po.id}")
    assert mgmt.post(url).status_code == 403
    lead = login_as(("management", "management_lead"), make_user)
    assert url in ok(lead, f"/purchase/subs/{po.id}")
    assert lead.post(url, follow_redirects=False).status_code == 303


def test_user_screen_groups_roles(client: TestClient) -> None:  # noqa: F811
    page = ok(client, "/admin/users/new")
    for g in ("업무", "리더", "조회", "시스템"):
        assert f'<p class="field-label">{g}' in page
    assert 'data-views="view_design view_production"' in page  # 영업 → 조회 미리 체크
    assert "구매/외주" not in page and "생산 변경 승인 (추가 권한)" not in page


class _Users:
    """login_as가 만든 사용자를 기억한다 (id가 필요할 때)."""

    def __init__(self, make_user: Callable[..., AppUser]) -> None:
        self.make_user, self.last = make_user, None

    def __call__(self, roles: tuple[str, ...] = (), **kw: object) -> AppUser:
        self.last = self.make_user(roles, **kw)
        return self.last

    def login(self, roles: tuple[str, ...]) -> tuple[TestClient, int]:
        c = login_as(roles, self)
        assert self.last is not None
        return c, self.last.id


def test_unconfirm_own_confirm(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,
) -> None:
    """디자인·목형은 자기가 확정한 것만 해제, 디자인리더는 전부 (12/18 2차)."""
    from app.domain.masterdata import service as md

    users = _Users(make_user)
    me, my_id = users.login(("design",))
    other, _ = users.login(("design",))
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    md.confirm_print(db, box, md.print_values(box))
    box.print_confirmed_by = my_id
    db.flush()
    assert "/unconfirm" not in ok(other, f"/design/print/{box.id}")
    assert other.post(f"/design/print/{box.id}/unconfirm", data={"reason": "x"}).status_code == 403
    assert "/unconfirm" in ok(me, f"/design/print/{box.id}")
    r = me.post(
        f"/design/print/{box.id}/unconfirm", data={"reason": "도수 변경"}, follow_redirects=False
    )
    assert r.status_code == 303 and box.print_confirmed_at is None


def test_release_own_order(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,
) -> None:
    """생산 확정 수동 실행: 영업은 자기 고객 발주만,
    영업리더·생산리더는 전부, 생산관리는 못 한다."""
    from app.domain.sales.demo import seed_sales_demo
    from app.domain.sales.models import SalesOrder

    assert seed_sales_demo(db)
    o = db.scalar(select(SalesOrder))
    assert o is not None
    r = client.post(f"/sales/orders/{o.id}/confirm", follow_redirects=False)
    assert r.status_code == 303
    users = _Users(make_user)
    mine, my_id = users.login(("sales",))
    other, _ = users.login(("sales",))
    lead, _ = users.login(("sales", "sales_lead"))
    planner, _ = users.login(("planning",))
    o.created_by = my_id
    db.flush()
    assert "지금 생산 확정" in ok(mine, f"/sales/orders/{o.id}")
    assert "지금 생산 확정" in ok(lead, f"/sales/orders/{o.id}")
    assert "지금 생산 확정" not in ok(other, f"/sales/orders/{o.id}")
    assert other.post(f"/sales/orders/{o.id}/release").status_code == 403
    assert planner.post(f"/sales/orders/{o.id}/release").status_code == 403
    # 생산리더는 영업 조회 없이 전부 (생산관리 메뉴의 생산 확정, 고객 발주 상세)
    plead, _ = users.login(("planning", "production_lead"))
    assert 'href="/sales/release"' in ok(plead, "/production/jobs")
    assert "지금 생산 확정" in ok(plead, f"/sales/orders/{o.id}")
    assert 'action="/sales/release/run"' in ok(plead, "/sales/release")
    assert plead.get("/sales/orders").status_code == 403
    # 수동 실행도 생산 확정 조건 검사: 납기 미확정이면 확정 안 함
    for c in (mine, plead):
        r = c.post(f"/sales/orders/{o.id}/release")
        assert r.status_code == 200
        assert "확정 대기" in json.loads(r.headers["HX-Trigger"])["toast"]["message"]
    db.refresh(o)
    assert all(ln.released_at is None for ln in o.lines)


def _auth(db: Session, *roles: str) -> object:
    from app.core.auth.service import AuthInfo

    perms = db.scalars(
        sa_text("SELECT permission FROM role_permission WHERE role_code = ANY(:r)").bindparams(
            r=list(roles)
        )
    ).all()
    return AuthInfo(1, 1, "t", "t", "internal", None, frozenset(perms), "")


def test_sheet_proxy_and_receive_are_planning(db: Session) -> None:
    """원지·원단: 회신 대리 입력·입고 = 생산관리만 (영업·생산출하는 못 한다)."""
    from types import SimpleNamespace

    from app.web.erp.routers import purchase as pr

    sheet = SimpleNamespace(lines=[SimpleNamespace(item=SimpleNamespace(category="S"))])
    sub = SimpleNamespace(lines=[SimpleNamespace(item=SimpleNamespace(category="R"))])
    sales, planning, shipping, mgmt = (
        _auth(db, r) for r in ("sales", "planning", "shipping", "management")
    )
    assert not pr.can_proxy_po(sales, sheet)  # type: ignore[arg-type]
    assert pr.can_proxy_po(planning, sheet)  # type: ignore[arg-type]
    assert not pr.can_proxy_po(mgmt, sheet)  # type: ignore[arg-type]
    assert pr.can_proxy_po(mgmt, sub)  # type: ignore[arg-type]
    sheet_ln, sub_ln = sheet.lines[0], sub.lines[0]
    assert pr.can_receive_line(planning, sheet_ln)  # type: ignore[arg-type]
    assert not pr.can_receive_line(shipping, sheet_ln)  # type: ignore[arg-type]
    assert pr.can_receive_line(shipping, sub_ln)  # type: ignore[arg-type]


def test_view_finance_sees_price_and_cost(db: Session) -> None:
    a = _auth(db, "view_finance")
    assert a.can("data.price") and a.can("data.cost")  # type: ignore[attr-defined]
    assert not _auth(db, "view_sales").can("data.price")  # type: ignore[attr-defined]


def test_portal_two_roles_and_settlement(
    make_user: Callable[..., AppUser],
    db: Session,
) -> None:
    """협력사 역할 두 가지: 회신·실적·출고(partner_work) / 정산(partner_settlement)."""
    from app.core.db import get_db
    from app.domain.costing.models import SettlementLine
    from app.web.portal.main import app as portal_app
    from tests.service.test_auth import login

    work = make_user(roles=("partner_work",), partner=True)
    payer = make_user(roles=("partner_settlement",), partner=True)
    month = f"{clock.today():%Y-%m}"
    mine = Settlement(
        month=month, partner_id=payer.partner_id, kind="outsource", status="confirmed",
        amount=D(123000), confirmed_at=clock.now(),
    )  # fmt: skip
    draft = Settlement(month="2026-01", partner_id=payer.partner_id, kind="sheet", amount=D(1))
    theirs = Settlement(
        month=month, partner_id=work.partner_id, kind="sheet", status="confirmed", amount=D(9)
    )
    db.add_all([mine, draft, theirs])
    db.flush()
    db.add(SettlementLine(
        settlement_id=mine.id, ref="OS-TEST-1", description="싸바리", qty=D(1000),
        unit_code="EA", unit_price=D(123), amount=D(123000),
    ))  # fmt: skip
    db.flush()

    def override():
        yield db

    c, w = TestClient(portal_app), TestClient(portal_app)
    login(c, payer)  # 로그인은 앱 자기 세션으로
    login(w, work)
    portal_app.dependency_overrides[get_db] = override
    try:
        home = c.get("/").text
        assert 'href="/settlements"' in home and 'href="/po"' not in home
        page = c.get("/settlements").text
        assert f"/settlements/{mine.id}" in page and f"/settlements/{draft.id}" not in page
        assert "OS-TEST-1" in c.get(f"/settlements/{mine.id}").text
        assert c.get(f"/settlements/{theirs.id}").status_code == 404
        assert c.get(f"/settlements/{draft.id}").status_code == 404
        home = w.get("/").text
        assert 'href="/po"' in home and 'href="/os"' in home and "/settlements" not in home
        assert w.get("/settlements").status_code == 403
    finally:
        portal_app.dependency_overrides.pop(get_db, None)


def test_portal_admin_manages_portal_accounts_only(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
) -> None:
    """포털관리자 (12/18): 포털(협력사) 계정 전체 생성·변경. 내부 계정·역할 정의는 못 한다."""
    pa = login_as(("portal_admin",), make_user)
    inner = make_user(roles=("sales",))
    outer = make_user(roles=("partner_work",), partner=True)

    page = ok(pa, "/admin/users")
    assert f"/admin/users/{outer.id}" in page and f"/admin/users/{inner.id}" not in page
    assert 'href="/admin/users"' in ok(pa, "/")  # 메뉴
    new = ok(pa, "/admin/users/new")
    assert 'value="partner"' in new and 'value="internal"' not in new
    assert 'value="sales"' not in new and 'value="partner_work"' in new
    r = pa.post("/admin/users/new", data={"kind": "internal", "login": "x", "name": "x"})
    assert r.status_code == 403

    assert ok(pa, f"/admin/users/{outer.id}")
    r = pa.post(
        f"/admin/users/{outer.id}/roles", data={"role": ["partner_work", "partner_settlement"]}
    )
    assert r.status_code in (200, 303)
    r = pa.post(f"/admin/users/{outer.id}/password", data={"password": "new-password-1"})
    assert r.status_code in (200, 303)
    r = pa.post(f"/admin/users/{outer.id}/deactivate")
    assert r.status_code in (200, 303)

    assert pa.get(f"/admin/users/{inner.id}").status_code == 403
    assert pa.post(f"/admin/users/{inner.id}/password", data={"password": "x"}).status_code == 403
    assert pa.get("/admin/roles").status_code == 403
