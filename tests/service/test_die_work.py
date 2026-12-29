"""목형 메뉴 (12/29 칼선): 칼선 작업(칼선 확정, 목형 없이), 목형 작업(목형 제작: 의뢰·발주·입고),
목형 파일(고객 도면·판배열 파일·칼선 도면·기타, 칼선에 붙음), 목형 대장 링크."""

import io
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock, numbering
from app.core.auth.models import AppUser
from app.core.errors import BusinessError
from app.domain.masterdata import dielines, tools
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Asset, Item, Partner
from app.domain.production import die
from app.domain.sales import design_dept, die_files
from app.domain.sales import request as rq
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import DesignRequest
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

BOX = "F001050002300"


def _box(db: Session) -> Item:
    it = db.scalar(select(Item).where(Item.code == BOX))
    assert it is not None
    return it


def _request(db: Session, name: str) -> DesignRequest:
    """판 → 목형 의뢰 → 접수."""
    box = _box(db)
    lay = md.create_layout_from_items(
        db, box.customer_id or 0, [(box.id, 3)], include_components=False, name=name
    )
    req = rq.create_die_from_layouts(
        db, lay.customer_id, [lay.id], {"due_date": clock.today() + timedelta(days=20)}
    )
    rq.submit(db, req)
    rq.accept(db, req)
    return req


def _partner(db: Session) -> Partner:
    p = db.scalar(select(Partner).where(Partner.code == "V0001"))
    assert p is not None
    return p


def test_die_files_on_plate(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """판배열 파일은 판마다 지금 파일 하나 (layout.file_id도 따라간다), 지우지 않고 지난 파일로."""
    seed_sales_demo(db)
    req = _request(db, "파일 판")
    (ri,) = req.items
    lay = ri.layout
    assert lay is not None and ri.dieline_id == lay.dieline_id
    back = f"/design/dielines/{ri.dieline_id}?ri={ri.id}"
    for name in ("a.dxf", "b.dxf"):
        r = client.post(
            f"/design/dielines/{ri.dieline_id}/files",
            data={"kind": "layout", "request_id": str(req.id), "back": back},
            files={"file": (name, name.encode(), "application/octet-stream")},
            follow_redirects=False,
        )
        assert r.status_code == 303 and r.headers["location"].startswith(back)
    (now,) = die_files.current(db, lay.id, kind="layout")
    assert now.file.original_name == "b.dxf" and lay.file_id == now.file_id
    assert now.request_id == req.id
    assert len(die_files.current(db, lay.id, kind="layout", with_old=True)) == 2
    # 판 대장 판배열 올리기도 같은 곳에 쌓인다
    r = client.post(
        f"/masterdata/layouts/{lay.id}/file",
        files={"file": ("c.dxf", b"c", "application/octet-stream")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    (now,) = die_files.current(db, lay.id, kind="layout")
    assert now.file.original_name == "c.dxf" and lay.file_id == now.file_id
    # 고객 도면·기타는 여러 개
    die_files.add(db, lay, "die_customer", die_files.store(db, io.BytesIO(b"x"), "cust.pdf"))
    page = ok(client, back)
    assert "c.dxf" in page and "cust.pdf" in page and "a.dxf" not in page
    code = lay.dieline.code
    listing = ok(client, f"/design/die-files?q={code}")
    assert "c.dxf" in listing and "고객 도면" in listing and "a.dxf" not in listing
    assert "a.dxf" in ok(client, f"/design/die-files?q={code}&view=all")
    assert "c.dxf" not in ok(client, f"/design/files?q={lay.code}")  # 디자인 파일과 따로

    # 받기 권한: 디자인 메뉴·목형 발주·Job 보기
    floor = login_as(("finance",), make_user)  # Job·디자인 메뉴를 보지 않는 역할
    assert floor.get(f"/design/die-files/{now.id}/download").status_code == 403
    viewer = login_as(("view_design",), make_user)
    assert viewer.get(f"/design/die-files/{now.id}/download").content == b"c"
    assert viewer.post(f"/design/die-files/{now.id}/retire").status_code == 403

    r = client.post(
        f"/design/die-files/{now.id}/retire", data={"back": back}, follow_redirects=False
    )
    assert r.status_code == 303 and lay.file_id is None  # 지금 판배열 파일이 빠진다


def _confirm(db: Session, req: DesignRequest) -> None:
    """칼선 작업: 칼사이즈 넣고 칼선 확정 (목형 없이)."""
    for ri in req.items:
        dl = ri.dieline
        assert dl is not None
        dielines.update_blank(db, dl, "640", "480")
        dielines.confirm(db, dl)


def test_order_die_with_cutline(client: TestClient, db: Session) -> None:  # noqa: F811
    """칼선 확정(목형 없이) → 목형 의뢰 → 목형 작업에서 발주 (칼선 잠금).
    칼선 도면은 그 칼선 것만."""
    seed_sales_demo(db)
    req = _request(db, "발주 판")
    (ri,) = req.items
    lay, dl = ri.layout, ri.dieline
    assert lay is not None and dl is not None and lay.status == "draft"
    other = _request(db, "다른 판").items[0].dieline
    assert other is not None
    cut = die_files.add(db, dl, "cutline", die_files.store(db, io.BytesIO(b"cad"), "cut.dxf"))
    alien = die_files.add(db, other, "cutline", die_files.store(db, io.BytesIO(b"x"), "x.dxf"))
    _confirm(db, req)
    assert dl.status == "confirmed" and lay.status == "confirmed"
    assert req.status == "confirmed" and lay.locked_at is None  # 목형 없이 확정
    p = _partner(db)
    with db.begin_nested(), pytest.raises(BusinessError, match="목형 업체"):
        die.order_dieline(db, dl, partner_id=None)
    with db.begin_nested(), pytest.raises(BusinessError, match="칼선 도면"):
        die.order_dieline(db, dl, partner_id=p.id, design_file_id=alien.id)

    dielines.request_die(db, dl)
    page = ok(client, "/design/dies?tab=request")
    assert dl.code in page and f'<option value="{cut.id}" selected>cut.dxf</option>' in page
    r = client.post(
        f"/design/dies/dielines/{dl.id}/order",
        data={"partner_id": p.code, "cost": "180000", "design_file_id": str(cut.id)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    task = die.active_die(db, dieline_id=dl.id)
    assert task is not None and task.design_file_id == cut.id and task.cost == 180000
    assert task.request_id == req.id and task.dieline_id == dl.id
    assert dl.locked_at is not None and lay.locked_at is not None and ri.die_need == "new"
    assert dl.code in ok(client, "/design/dies?tab=waiting")
    with db.begin_nested(), pytest.raises(BusinessError, match="이미 목형 작업"):
        die.order_dieline(db, dl, partner_id=p.id)
    with db.begin_nested(), pytest.raises(BusinessError, match="잠긴 칼선"):
        dielines.update_blank(db, dl, "650", "480")
    asset = die.complete_die(db, task)  # 입고 → 칼선에 연결 (그 칼선의 판도)
    assert dl.die_id == asset.id and tools.tool(db, lay.id, "MD") == asset


def test_link_existing_die(client: TestClient, db: Session) -> None:  # noqa: F811
    """기존 목형 연결 (발주 없음) → 목형 작업 끝, 목형 대장에서 판·파일·Job."""
    seed_sales_demo(db)
    req = _request(db, "연결 판")
    (ri,) = req.items
    lay, dl = ri.layout, ri.dieline
    assert lay is not None and dl is not None
    asset = Asset(
        code=numbering.next_number(db, "asset", kind="MD"),
        kind="MD",
        name="기존 목형",
        customer_id=lay.customer_id,
        status="active",
        cost=D(1),
    )
    db.add(asset)
    db.flush()
    page = ok(client, f"/design/dielines/{dl.id}?ri={ri.id}")
    assert f'<option value="{asset.id}"' in page
    rows = design_dept.dieline_tab_rows(design_dept.dieline_rows(db, dl.code), "working")
    assert [r.ri for r in rows] == [ri]

    r = client.post(
        f"/design/dielines/{dl.id}/die",
        data={"asset_id": str(asset.id)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert tools.tool(db, lay.id, "MD") == asset and die.active_die(db, lay.id) is None
    assert ri.die_need == "reuse" and req.status == "accepted"  # 목형 연결은 확정이 아니다
    # 판 대장에서 판을 확정하면 칼선 확정 = 의뢰 확정
    md.update_layout_blank(db, lay, "640", "480")
    md.confirm_layout(db, lay)
    assert dl.status == "confirmed" and req.status == "confirmed"
    done = design_dept.dieline_tab_rows(design_dept.dieline_rows(db, dl.code), "done")
    assert [r.ri for r in done] == [ri]
    assert dl.code in ok(client, "/design/dielines/work?tab=done")

    die_files.add(db, lay, "layout", die_files.store(db, io.BytesIO(b"l"), "plate.dxf"))
    page = ok(client, f"/masterdata/assets/{asset.id}")
    assert "plate.dxf" in page and "쓰인 Job·수주" in page and lay.code in page


def test_dieline_work_tabs_and_die_tabs(client: TestClient, db: Session) -> None:  # noqa: F811
    seed_sales_demo(db)
    box = _box(db)
    req = rq.create_dieline_request(
        db, box.customer_id, {"title": "새 칼선", "due_date": clock.today() + timedelta(days=20)}
    )
    rq.submit(db, req)
    page = ok(client, "/design/dielines/work?tab=new")
    assert req.code in page and f'action="/sales/requests/{req.id}/accept"' in page
    assert req.code not in ok(client, "/design/dielines/work?tab=working")
    for label in ("새 의뢰", "작업 중", "확정"):  # 상태는 목록 위 필터
        assert label in page
    assert "칼사이즈 없음" in ok(client, "/ui/stats/tab?t=/design/dielines/work&tab=working")
    die_page = ok(client, "/design/dies")
    for label in ("의뢰", "입고 대기", "끝"):
        assert label in die_page
    assert "목형비 결정" in ok(client, "/ui/stats/tab?t=/design/dies&tab=request")
    assert ok(client, "/design/dies?tab=cost")
    r = client.get(f"/sales/requests/die?q={req.code}", follow_redirects=False)
    assert r.headers["location"] == f"/design/dielines/work?tab=all&q={req.code}"


def test_dieline_request_customer_only(client: TestClient, db: Session) -> None:  # noqa: F811
    """칼선 의뢰 (12/29): 고객 + 필요한 정보만 (제품 없음), 의뢰 하나 = 칼선 하나.
    목형실이 칼사이즈를 넣어 확정하고, 판은 나중에 이 칼선을 골라 칼사이즈·목형을 함께 쓴다."""
    seed_sales_demo(db)
    box = _box(db)
    cust = box.customer
    assert cust is not None
    page = ok(client, "/sales/requests/die/new")
    assert "칼선 이름" in page and "요청 내용" in page and "고객 도면" in page
    assert 'name="items"' not in page and "combine" not in page  # 제품을 고르지 않는다
    r = client.post(
        "/sales/requests/die/new",
        data={"customer_id": cust.code, "title": "쇼핑백 칼선", "note": "A4 쇼핑백 손잡이 구멍"},
        files={"file": ("고객도면.pdf", b"%PDF-1.4", "application/pdf")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    req = db.scalar(select(DesignRequest).where(DesignRequest.title == "쇼핑백 칼선"))
    assert req is not None and req.kind == "die" and req.note == "A4 쇼핑백 손잡이 구멍"
    (ri,) = req.items
    dl = ri.dieline
    assert dl is not None and ri.item_id is None and ri.layout_id is None
    assert dl.name == "쇼핑백 칼선" and dl.customer_id == cust.id and dl.status == "draft"
    assert [f.kind for f in die_files.of_dieline(db, dl.id)] == ["die_customer"]
    r = client.post("/sales/requests/die/new", data={"customer_id": cust.code})
    assert r.status_code == 422  # 칼선 이름은 꼭

    req.due_date = clock.today() + timedelta(days=20)
    rq.submit(db, req)
    rq.accept(db, req)
    page = ok(client, f"/design/dielines/{dl.id}?ri={ri.id}")
    assert "A4 쇼핑백 손잡이 구멍" in page and "up_" not in page and "sheet_length" not in page
    assert dielines.missing(dl) == ["칼사이즈"]
    r = client.post(
        f"/design/dielines/{dl.id}",
        data={"name": dl.name, "blank_length": "320", "blank_width": "450"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and dl.blank_length == D(320)
    dielines.confirm(db, dl)
    assert dl.status == "confirmed" and req.status == "confirmed"
    # 판이 이 칼선을 고르면 칼사이즈가 칼선 것으로 (제품·조·시트는 판에)
    lay = md.create_layout_from_items(
        db, cust.id, [(box.id, 2)], include_components=False, name="쇼핑백 판"
    )
    dielines.attach(db, lay, dl)
    assert lay.dieline_id == dl.id and lay.blank_length == D(320) and lay.status == "confirmed"
    assert [x.id for x in dielines.layouts_of(db, dl)] == [lay.id]
    assert dl in dielines.of_item(db, box.id)
