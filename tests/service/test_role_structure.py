"""역할 체계 (12/18): 업무 역할 + 리더(승인·결정만) + 조회 역할, 분류·발주별 권한.

plan/역할 체계 검토.md 6장.
"""

from collections.abc import Callable
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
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
    assert "category=F" not in page.split("</nav>")[0].split('aria-label="분류"')[-1]
    assert mgmt.get("/masterdata/items/new?category=F").status_code == 403
    assert mgmt.get("/masterdata/items/new?category=P").status_code == 403
    # 목록의 새 품목 버튼은 고칠 수 있는 분류로
    assert 'href="/masterdata/items/new?category=R"' in ok(mgmt, "/masterdata/items")


def test_settlement_by_order_side(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,
) -> None:
    """정산은 발주한 쪽: 원지·원단 = 영업, 부자재·부속품 = 관리, 외주 = 생산관리."""
    partner = db.scalar(select(Partner).limit(1))
    assert partner is not None
    month = f"{clock.today():%Y-%m}"
    rows = {
        k: Settlement(month=month, partner_id=partner.id, kind=k, status="draft", amount=D(1))
        for k in ("sheet", "sub", "outsource")
    }
    db.add_all(rows.values())
    db.flush()
    who = {"sheet": "sales", "sub": "management", "outsource": "planning"}
    for kind, role in who.items():
        c = login_as((role,), make_user)
        for other, s in rows.items():
            r = c.post(f"/costing/settlements/{s.id}/confirm", follow_redirects=False)
            if other == kind:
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
