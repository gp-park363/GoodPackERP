"""디자인·목형 의뢰 분리 (12/24): 디자인 의뢰(제품, 디자인부)·목형 의뢰(판, 목형실) 따로,
의뢰 → 접수 → 작업 → 확정. 목형 의뢰 확정 = 판마다 판 구성·칼사이즈 확정."""

from collections.abc import Callable
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock
from app.core.auth.models import AppUser
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout
from app.domain.sales import design_dept
from app.domain.sales import request as rq
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX, INSERT = "F001050002300", "I001050005100"


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _due() -> dict[str, date]:
    return {"due_date": clock.today() + timedelta(days=20)}


def _plate(db: Session) -> Layout:
    box = _item(db, BOX)
    return md.create_layout_from_items(
        db, box.customer_id or 0, [(box.id, 3)], include_components=False, name="분리 확인 판"
    )


def _quote(db: Session) -> tuple[Quote, Layout]:
    """박스·속지를 한 판(견적 판)으로 묶은 견적."""
    box, insert = _item(db, BOX), _item(db, INSERT)
    q = sales.create_quote(db, {"customer_id": box.customer_id})
    a = sales.add_quote_line(db, q, box.id, tiers="1000")
    b = sales.add_quote_line(db, q, insert.id, tiers="1000")
    lay = sales.designate_quote_layout(db, q, [(a.id, 2, False), (b.id, 2, False)])
    return q, lay


def test_die_request_from_quote_to_confirmed(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    seed_sales_demo(db)
    die_user = make_user(roles=("design_die",))
    q, lay = _quote(db)
    page = ok(client, f"/masterdata/layouts/{lay.id}")
    assert "/sales/requests/from-plate/" not in page  # 판에서 의뢰하지 않음 (12/29, 견적에서)

    r = client.post(
        "/sales/requests/die/new",
        data={"quote_id": str(q.id), "line": [str(ln.id) for ln in q.lines]},
        follow_redirects=False,
    )
    assert r.status_code == 303
    req = rq.active_die_request_of(db, lay.id)  # 견적 판의 칼선에 붙음
    assert req is not None and req.kind == "die" and req.status == "draft"
    assert req.code.startswith("MR-")
    (ri,) = req.items
    assert ri.item_id is None and ri.layout_id is None
    assert ri.dieline_set_id == lay.dieline.set_id  # 칼선 의뢰 대상 = 견적의 칼선 (12/29)
    assert req.code in ok(client, f"/masterdata/layouts/{lay.id}")
    with pytest.raises(BusinessError, match="진행 중인 칼선 의뢰"):
        rq.create_dieline_request(db, q, [q.lines[0].id])  # 견적 하나에 진행 중 하나

    # 목록은 종류마다 따로. 칼선 의뢰 목록은 칼선 작업으로 (12/29)
    r = client.get("/sales/requests/die", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/design/dielines/work?tab=all"
    assert req.code not in ok(client, "/sales/requests")
    assert req.code not in ok(client, "/design/dielines/work?tab=new")  # 작성 중은 아직

    rq.update_request(db, req, _due())
    r = client.post(f"/sales/requests/{req.id}/submit", follow_redirects=False)
    assert r.status_code == 303 and req.status == "submitted"
    page = ok(client, f"/sales/requests/{req.id}")
    assert "의뢰 단계" in page and "칼선" in page and "목형실" in page
    assert die_user.id not in {i for i, _ in rq.designer_choices(db)}  # 담당 지정은 디자인만
    assert "designer_id" not in page and "목형 담당자" not in page
    with pytest.raises(BusinessError, match="보완 요청이 없어요"):
        rq.return_request(db, req, "칼선 확인")  # 보완 요청은 디자인 의뢰만 (답글 방식은 나중에)

    r = client.post(f"/sales/requests/{req.id}/accept", follow_redirects=False)  # 담당 지정 없이
    assert r.status_code == 303 and req.status == "accepted" and req.designer_id is None
    r = client.post(f"/sales/requests/{req.id}/start", follow_redirects=False)
    assert r.status_code == 303 and req.status == "working" and req.started_at is not None

    # 칼선 화면에서 판배열 칼사이즈 → 칼선 확정 = 판 확정 + 의뢰 확정 (목형 없이, 12/29)
    ds, dl = ri.dieline_set, lay.dieline
    assert ds is not None and dl is not None and dl.set_id == ds.id
    page = ok(client, f"/design/dielines/{ds.id}?ri={ri.id}")
    assert f'action="/design/dielines/{ds.id}/confirm"' in page
    box = _item(db, BOX)
    base_blank = box.blank_length
    back = f"/design/dielines/{ds.id}?ri={ri.id}"
    p = f"d{dl.id}_"
    r = client.post(
        f"/design/dielines/{ds.id}",
        data={"name": ds.name, p + "blank_length": "640", p + "blank_width": "480", "back": back},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and r.headers["location"].startswith(back)
    assert lay.blank_length == 640 and dl.blank_length == 640
    assert box.blank_length == base_blank or box.base_layout_id == lay.id
    assert ri in [
        r.ri for r in design_dept.dieline_tab_rows(design_dept.dieline_rows(db), "working")
    ]
    # 확정 안에는 파일 하나 (12/30): [저장] 때 안 칸에서 올린다
    r = client.post(
        f"/design/dielines/{ds.id}",
        data={"name": ds.name, "back": back},
        files={f"d{dl.id}_file": ("plan.dxf", b"cad", "application/octet-stream")},
        follow_redirects=False,
    )
    assert r.status_code == 303 and dl.file_id is not None
    r = client.post(f"/design/dielines/{ds.id}/confirm", follow_redirects=False)
    assert r.status_code == 303 and lay.status == "confirmed" and dl.status == "confirmed"
    assert ds.status == "confirmed"
    assert req.status == "confirmed" and req.confirmed_at is not None and lay.locked_at is None
    assert ri in [r.ri for r in design_dept.dieline_tab_rows(design_dept.dieline_rows(db), "done")]


def test_request_contact_from_customer(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """고객 담당자는 고객 정보의 담당에서 (12/28): 업무가 디자인·목형인 담당이 기본."""
    from app.domain.masterdata.models import CustomerContact

    seed_sales_demo(db)
    q, _ = _quote(db)
    for c in db.scalars(
        select(CustomerContact).where(CustomerContact.customer_id == q.customer_id)
    ):
        db.delete(c)
    db.add(CustomerContact(customer_id=q.customer_id, name="가구매", duty="발주"))
    db.add(CustomerContact(customer_id=q.customer_id, name="나디자인", duty="디자인"))
    db.add(CustomerContact(customer_id=q.customer_id, name="다목형", duty="목형 담당"))
    db.flush()
    req = rq.create_from_quote(db, q, [ln.id for ln in q.lines], _due())  # 비워 두면
    assert req.contact_name == "나디자인"
    die_req = rq.create_dieline_request(db, q, [q.lines[0].id], _due())  # 칼선 의뢰는 목형 담당
    assert die_req.contact_name == "다목형"
    die_req.status = "stopped"
    die_req2 = rq.create_dieline_request(
        db, q, [q.lines[0].id], {**_due(), "contact_name": "직접 입력"}
    )
    assert die_req2.contact_name == "직접 입력"
    detail = ok(client, f"/sales/requests/{req.id}")
    assert 'list="hd-f-contact_name-list"' in detail or req.status != "draft"


def test_die_menu_and_stats(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    seed_sales_demo(db)
    q, _ = _quote(db)
    req = rq.create_dieline_request(db, q, [ln.id for ln in q.lines], _due())
    rq.submit(db, req)
    db.commit()
    die_c = login_as(("design_die",), make_user)
    # 목형 (12/29): 메뉴 = 칼선 작업 · 칼선 대장 · 목형 작업 · 목형 대장 · 목형 파일
    page = ok(die_c, "/design/dielines/work?tab=new")
    for href in ("/design/dielines/work", "/design/dielines", "/design/dies", "/design/die-files"):
        assert f'href="{href}"' in page
    assert 'href="/sales/requests/die"' not in page
    assert req.code in page and f'action="/sales/requests/{req.id}/accept"' in page
    assert "칼선 의뢰" in ok(die_c, "/ui/stats/menu?m=목형")
    first = ok(die_c, "/design/dielines/work")  # 처음 열면 새 의뢰가 있으니 새 의뢰
    assert 'is-active" href="/design/dielines/work?tab=new"' in first
    r = die_c.post(
        f"/sales/requests/{req.id}/accept",
        data={"back": "/design/dielines/work?tab=working"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"].startswith("/design/dielines/work?tab=working")
    assert req.code in ok(die_c, "/design/dielines/work?tab=working")
