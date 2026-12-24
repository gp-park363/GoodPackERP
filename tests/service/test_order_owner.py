"""발주 담당 옮김 (12/24): 수주에 딸린 발주는 영업, Job 뒤 조정은 생산.

외주 발주 단가·발송 = 영업, 사급 출고 = 생산관리. 구매 부속품 발주 = 영업, 입고 = 생산관리.
목형 발주 = 목형실, 입고 = 생산관리. 외주 변경은 설정을 끄면 영업 승인 없이 바로 반영.
"""

from collections.abc import Callable
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import setting
from app.core.auth.models import AppUser
from app.core.auth.service import AuthInfo, user_permissions
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout, Partner
from app.domain.material import manual
from app.domain.mes import service as mes
from app.domain.mes.models import OutsourceOrder
from app.domain.production import changes, die
from app.domain.production.models import Job
from app.domain.sales import request as rq
from app.domain.sales.demo import seed_sales_demo
from app.web.erp import nav
from tests.integration.test_wo_outsource import _coating_wo
from tests.service.test_die import _accepted_request, _partner
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401
from tests.service.test_mes_web import m5  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def test_outsource_order_by_sales_ship_by_planning(
    m5: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    job = db.scalar(select(Job))
    assert job is not None
    mes.create_outsource_orders(db, job)
    os = db.scalar(select(OutsourceOrder).where(OutsourceOrder.status.in_(("draft", "sent"))))
    assert os is not None
    os.status, os.sent_at = "draft", None  # 외주처 자동 발송을 되돌려 작성 상태로
    db.flush()
    sales_c = login_as(("sales",), make_user)
    plan_c = login_as(("planning",), make_user)

    page = ok(plan_c, f"/outsource/orders/{os.id}")
    assert f'action="/outsource/orders/{os.id}/send"' not in page
    assert plan_c.post(f"/outsource/orders/{os.id}/send").status_code == 403
    assert f'action="/outsource/orders/{os.id}/send"' in ok(sales_c, f"/outsource/orders/{os.id}")
    r = sales_c.post(f"/outsource/orders/{os.id}/send", follow_redirects=False)
    assert r.status_code == 303 and os.status != "draft"
    assert sales_c.post(f"/outsource/orders/{os.id}/ship").status_code == 403  # 사급 출고는 생산


def _hrefs(db: Session, make_user: Callable[..., AppUser], role: str) -> dict[str, str]:
    """그 역할이 볼 수 있는 메뉴 {주소: 메뉴 묶음}."""
    user = make_user(roles=(role,))
    perms = user_permissions(db, user.id)
    auth = AuthInfo(0, user.id, user.login, user.name, "internal", None, perms, "")
    return {
        i.href: g.label
        for section in nav.NAV
        for g in section.groups
        if nav.allowed(auth, g.perm)
        for i in g.items
        if nav.allowed(auth, i.perm)
    }


def test_menus_by_owner(db: Session, make_user: Callable[..., AppUser]) -> None:
    s = _hrefs(db, make_user, "sales")
    assert s.get("/purchase/accessories") == "영업" and "/production/dies" not in s
    assert "/purchase/accessories/receiving" not in s
    p = _hrefs(db, make_user, "planning")
    assert p.get("/production/dies") == "생산관리"
    assert p.get("/purchase/accessories/receiving") == "생산관리"
    assert "/purchase/accessories" not in p
    d = _hrefs(db, make_user, "design")
    assert "/sales/tooling" not in d and s.get("/sales/tooling") == "영업"  # 박·수지판 발주


def test_accessory_po_group(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    sticker, glue = _item(db, "AST0001"), _item(db, "RGL0001")
    assert manual.group_of(sticker) == "acc" and manual.group_of(glue) == "sub"
    acc_ids = {i.id for i in manual.items(db, "acc")}
    assert sticker.id in acc_ids and glue.id not in acc_ids
    supplier = db.scalar(select(Partner).where(Partner.kind.in_(("supplier", "both"))))
    assert supplier is not None
    with pytest.raises(BusinessError):
        manual.create(db, supplier.id, [manual.LineInput(glue.id, D(10))], group="acc")
    po = manual.create(db, supplier.id, [manual.LineInput(sticker.id, D(100))], group="acc")
    assert manual.groups_of(po) == {"acc"}

    sales_c = login_as(("sales",), make_user)
    assert po.code in ok(sales_c, "/purchase/accessories")
    assert ok(sales_c, "/purchase/accessories/new")
    plan_c = login_as(("planning",), make_user)
    assert plan_c.get("/purchase/accessories/new").status_code == 403
    assert po.code not in ok(client, "/purchase/subs")  # 부자재 목록에는 없다


def test_die_receive_by_planning(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    seed_sales_demo(db)
    req = _accepted_request(db)
    rq.create_layout(db, req, [ri.id for ri in req.items], "세트 판 구성")
    (lay,) = rq.layouts_of(db, req)
    assert isinstance(lay, Layout)
    md.confirm_layout(db, lay)
    task = die.order_die(db, lay, partner_id=_partner(db).id, cost=D(200000))
    assert task in die.receiving(db)

    design_c = login_as(("design",), make_user)
    assert design_c.post(f"/design/dies/{task.id}/done").status_code == 403  # 입고는 생산관리
    plan_c = login_as(("planning",), make_user)
    assert task.code in ok(plan_c, "/production/dies")
    r = plan_c.post(f"/production/dies/{task.id}/receive", follow_redirects=False)
    assert r.status_code == 303 and task.status == "done" and task.asset_id is not None
    assert task not in die.receiving(db)
    n = db.scalar(select(Notification).where(Notification.kind == "die.received"))
    assert n is not None and n.link == f"/masterdata/assets/{task.asset_id}"


def test_outsource_change_without_sales_approval(db: Session) -> None:
    w, _job, wo = _coating_wo(db)
    setting.set_value(db, setting.ADJUST_SALES_APPROVAL, False)
    old = mes.os_of(db, wo)
    assert old is not None
    cr = changes.request_wo_outsource(
        db, wo, is_outsourced=True, partner_id=w.partner("V0005").id, reason="일정 지연"
    )
    assert cr.status == "approved" and wo.partner_id == w.partner("V0005").id
    assert old.status == "cancelled"
    new = mes.os_of(db, wo)
    assert new is not None and new.partner_id == w.partner("V0005").id
    assert changes.pending_wo(db, _job) == {}
