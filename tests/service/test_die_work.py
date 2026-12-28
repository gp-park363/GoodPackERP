"""목형 메뉴 정리 (12/25): 목형 작업(판마다 한 줄, 기존 목형 연결·신규 발주 = 확정),
목형 파일(고객 도면·판배열 파일·칼선 도면·기타, 판에 붙음), 목형 대장 링크."""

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
from app.domain.masterdata import service as md
from app.domain.masterdata import tools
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
    assert lay is not None
    back = f"/design/dies/plates/{ri.id}"
    for name in ("a.dxf", "b.dxf"):
        r = client.post(
            f"/design/layouts/{lay.id}/files",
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
    listing = ok(client, f"/design/die-files?q={lay.code}")
    assert "c.dxf" in listing and "고객 도면" in listing and "a.dxf" not in listing
    assert "a.dxf" in ok(client, f"/design/die-files?q={lay.code}&view=all")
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


def test_confirm_by_order_with_cutline(client: TestClient, db: Session) -> None:  # noqa: F811
    """신규 발주 = 판 구성·칼사이즈 확정 + 의뢰 확정. 칼선 도면은 그 판 것만 연결."""
    seed_sales_demo(db)
    req = _request(db, "발주 판")
    (ri,) = req.items
    lay = ri.layout
    assert lay is not None and lay.status == "draft"
    other = _request(db, "다른 판").items[0].layout
    assert other is not None
    cut = die_files.add(db, lay, "cutline", die_files.store(db, io.BytesIO(b"cad"), "cut.dxf"))
    alien = die_files.add(db, other, "cutline", die_files.store(db, io.BytesIO(b"x"), "x.dxf"))
    p = _partner(db)
    with db.begin_nested(), pytest.raises(BusinessError, match="목형 업체"):
        die.confirm_by_order(db, req, lay.id, partner_id=None)
    with db.begin_nested(), pytest.raises(BusinessError, match="칼선 도면"):
        die.confirm_by_order(db, req, lay.id, partner_id=p.id, design_file_id=alien.id)
    assert lay.status == "draft" and req.status == "accepted"  # 아무것도 안 바뀜

    page = ok(client, f"/design/dies/plates/{ri.id}")
    assert f'<option value="{cut.id}" selected>cut.dxf</option>' in page
    r = client.post(
        f"/design/dies/plates/{ri.id}/order",
        data={"partner_id": p.code, "cost": "180000", "design_file_id": str(cut.id)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    task = die.active_die(db, lay.id)
    assert task is not None and task.design_file_id == cut.id and task.cost == 180000
    assert lay.status == "confirmed" and lay.locked_at is not None
    assert req.status == "confirmed" and ri.die_need == "new"
    page = ok(client, f"/design/dies/plates/{ri.id}")
    assert f'href="/design/die-files/{cut.id}/download"' in page
    assert f'action="/design/dies/plates/{ri.id}/order"' not in page  # 확정 뒤에는 없음
    with db.begin_nested(), pytest.raises(BusinessError, match="이미 목형 작업"):
        die.confirm_by_order(db, req, lay.id, partner_id=p.id)


def test_confirm_by_link_existing_die(client: TestClient, db: Session) -> None:  # noqa: F811
    """기존 목형 연결 = 확정 (발주 없음) → 끝 탭, 목형 대장에서 판·파일·Job."""
    seed_sales_demo(db)
    req = _request(db, "연결 판")
    (ri,) = req.items
    lay = ri.layout
    assert lay is not None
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
    page = ok(client, f"/design/dies/plates/{ri.id}")
    assert f'<option value="{asset.id}"' in page
    rows = design_dept.die_tab_rows(design_dept.die_rows(db, lay.code), "working")
    assert [r.ri for r in rows] == [ri]

    # 판 대장에서 판만 확정해도 목형이 없으면 의뢰는 확정이 아니다
    md.confirm_layout(db, lay)
    assert lay.status == "confirmed" and req.status == "accepted"
    r = client.post(
        f"/design/dies/plates/{ri.id}/link",
        data={"asset_id": str(asset.id)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert tools.tool(db, lay.id, "MD") == asset and die.active_die(db, lay.id) is None
    assert req.status == "confirmed" and ri.die_need == "reuse"
    done = design_dept.die_tab_rows(design_dept.die_rows(db, lay.code), "done")
    assert [r.ri for r in done] == [ri]
    assert lay.code in ok(client, "/design/dies?tab=done")

    die_files.add(db, lay, "layout", die_files.store(db, io.BytesIO(b"l"), "plate.dxf"))
    page = ok(client, f"/masterdata/assets/{asset.id}")
    assert "plate.dxf" in page and "쓰인 Job·수주" in page and lay.code in page


def test_die_list_tabs_and_cost_tab(client: TestClient, db: Session) -> None:  # noqa: F811
    seed_sales_demo(db)
    box = _box(db)
    lay = md.create_layout_from_items(
        db, box.customer_id or 0, [(box.id, 2)], include_components=False, name="새 의뢰 판"
    )
    req = rq.create_die_from_layouts(
        db, lay.customer_id, [lay.id], {"due_date": clock.today() + timedelta(days=20)}
    )
    rq.submit(db, req)
    page = ok(client, "/design/dies?tab=new")
    assert req.code in page and f'action="/sales/requests/{req.id}/accept"' in page
    assert req.code not in ok(client, "/design/dies?tab=working")
    tab = ok(client, "/ui/stats/tab?t=/design/dies&tab=new")  # 탭 줄은 주의 지표 (12/28)
    for label in ("칼사이즈 없음", "목형비 결정"):
        assert label in tab
    for label in ("새 의뢰", "작업 중", "입고 대기", "끝"):  # 상태는 목록 위 필터
        assert label in page
    assert ok(client, "/design/dies?tab=cost")
    r = client.get(f"/sales/requests/die?q={req.code}", follow_redirects=False)
    assert r.headers["location"] == f"/design/dies?tab=new&q={req.code}"
