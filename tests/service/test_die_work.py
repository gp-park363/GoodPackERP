"""목형 메뉴 (12/29 칼선): 칼선 작업(칼선 확정, 목형 없이), 목형 작업(목형 제작: 의뢰·발주·입고),
목형 파일(고객 도면·기타는 칼선, 칼선 도면은 박스, 합판 도면은 판배열), 목형 대장 링크."""

import io
from collections.abc import Callable
from datetime import date, timedelta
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
from app.domain.masterdata.models import Asset, Item, Layout, Partner
from app.domain.production import die
from app.domain.sales import design_dept, die_files
from app.domain.sales import request as rq
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import DesignRequest, Quote
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

BOX = "F001050002300"


def _box(db: Session) -> Item:
    it = db.scalar(select(Item).where(Item.code == BOX))
    assert it is not None
    return it


def _request(db: Session, name: str) -> tuple[DesignRequest, Layout]:
    """견적 판 → 칼선 의뢰(견적에서, 그 판의 칼선에 붙음) → 접수."""
    box = _box(db)
    q = sales.create_quote(db, {"customer_id": box.customer_id})
    ln = sales.add_quote_line(db, q, box.id, tiers="1000")
    lay = sales.designate_quote_layout(db, q, [(ln.id, 3, False)])
    lay.name = name
    req = rq.create_dieline_request(db, q, [ln.id], {"title": name, "due_date": _due()})
    rq.submit(db, req)
    rq.accept(db, req)
    return req, lay


def _due() -> date:
    return clock.today() + timedelta(days=20)


def _quote(db: Session) -> Quote:
    """같은 고객의 박스 둘이 든 견적."""
    box = _box(db)
    other = db.scalar(
        select(Item).where(
            Item.customer_id == box.customer_id, Item.id != box.id, Item.code.like("F%")
        )
    )
    other = other or db.scalar(select(Item).where(Item.code == "I001050005100"))
    assert other is not None
    q = sales.create_quote(db, {"customer_id": box.customer_id})
    sales.add_quote_line(db, q, box.id, tiers="1000")
    sales.add_quote_line(db, q, other.id, tiers="1000")
    return q


def _partner(db: Session) -> Partner:
    p = db.scalar(select(Partner).where(Partner.code == "V0001"))
    assert p is not None
    return p


def test_die_files_on_plate(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """판배열 파일은 판배열마다 지금 파일 하나 (layout.file_id도 따라간다), 지난 파일은 남긴다."""
    seed_sales_demo(db)
    req, lay = _request(db, "파일 판")
    (ri,) = req.items
    assert ri.dieline_set_id == lay.dieline.set_id
    ds, dl = ri.dieline_set, lay.dieline
    back = f"/design/dielines/{ds.id}?ri={ri.id}"
    for name in ("a.dxf", "b.dxf"):
        r = client.post(
            f"/design/dielines/{ds.id}/files",
            data={"kind": "layout", "target": f"d{dl.id}", "request_id": str(req.id), "back": back},
            files={"file": (name, name.encode(), "application/octet-stream")},
            follow_redirects=False,
        )  # fmt: skip
        assert r.status_code == 303 and r.headers["location"].startswith(back)
    (now,) = die_files.current(db, lay.id, kind="layout")
    assert now.file.original_name == "b.dxf" and lay.file_id == now.file_id
    assert now.request_id == req.id and now.dieline_id == dl.id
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
    # 고객 도면·기타는 칼선 공통, 여러 개
    die_files.add(db, ds, "die_customer", die_files.store(db, io.BytesIO(b"x"), "cust.pdf"))
    page = ok(client, back)
    assert "c.dxf" in page and "cust.pdf" in page and "a.dxf" not in page
    listing = ok(client, f"/design/die-files?q={ds.code}")
    assert "c.dxf" in listing and "고객 도면" in listing and "a.dxf" not in listing
    assert "a.dxf" in ok(client, f"/design/die-files?q={ds.code}&view=all")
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
    """칼선 작업: 칼선 안에 칼사이즈 · 파일 하나를 넣고 그 안으로 칼선 확정 (목형 없이, 12/30)."""
    for ri in req.items:
        ds = ri.dieline_set
        assert ds is not None
        for dl in dielines.live(ds):
            dielines.update_dieline(db, dl, {"blank_length": "640", "blank_width": "480"})
            die_files.add(db, dl, "layout", die_files.store(db, io.BytesIO(b"l"), "plan.dxf"))
        dielines.confirm_set(db, ds)


def test_order_die_with_cutline(client: TestClient, db: Session) -> None:  # noqa: F811
    """칼선 확정(목형 없이) → 목형 의뢰 → 목형 작업에서 발주 (판배열 잠금).
    칼선 도면은 그 판배열 것만."""
    seed_sales_demo(db)
    req, lay = _request(db, "발주 판")
    (ri,) = req.items
    assert lay is not None and lay.status == "draft"
    dl = lay.dieline
    _, other_lay = _request(db, "다른 판")
    assert other_lay is not None
    other = other_lay.dieline
    cut = die_files.add(db, dl, "cutline", die_files.store(db, io.BytesIO(b"cad"), "cut.dxf"))
    alien = die_files.add(db, other, "cutline", die_files.store(db, io.BytesIO(b"x"), "x.dxf"))
    _confirm(db, req)
    assert dl.status == "confirmed" and lay.status == "confirmed" and dl.set.status == "confirmed"
    assert req.status == "confirmed" and lay.locked_at is None  # 목형 없이 확정
    p = _partner(db)
    with db.begin_nested(), pytest.raises(BusinessError, match="목형 업체"):
        die.order_dieline(db, dl, partner_id=None)
    with db.begin_nested(), pytest.raises(BusinessError, match="도면만"):
        die.order_dieline(db, dl, partner_id=p.id, design_file_id=alien.id)

    dielines.request_die(db, dl)
    page = ok(client, "/design/dies?tab=request")
    assert dl.code in page and f'<option value="{cut.id}"' in page and "cut.dxf" in page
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
    with db.begin_nested(), pytest.raises(BusinessError, match=r"잠긴 칼선 안|잠겼"):
        dielines.update_dieline(db, dl, {"blank_length": "650", "blank_width": "480"})
    asset = die.complete_die(db, task)  # 입고 → 판배열에 연결 (그 판배열의 판도)
    assert dl.die_id == asset.id and tools.tool(db, lay.id, "MD") == asset


def test_link_existing_die(client: TestClient, db: Session) -> None:  # noqa: F811
    """기존 목형 연결 (발주 없음) → 목형 작업 끝, 목형 대장에서 판·파일·Job."""
    seed_sales_demo(db)
    req, lay = _request(db, "연결 판")
    (ri,) = req.items
    ds = ri.dieline_set
    assert lay is not None and ds is not None
    dl = lay.dieline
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
    page = ok(client, f"/design/dielines/{ds.id}?ri={ri.id}")
    assert f'<option value="{asset.id}"' in page
    rows = design_dept.dieline_tab_rows(design_dept.dieline_rows(db, ds.code), "working")
    assert [r.ri for r in rows] == [ri]

    r = client.post(
        f"/design/dielines/{ds.id}/dielines/{dl.id}/die",
        data={"asset_id": str(asset.id)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert tools.tool(db, lay.id, "MD") == asset and die.active_die(db, lay.id) is None
    assert ri.die_need == "reuse" and req.status == "accepted"  # 목형 연결은 확정이 아니다
    # 판 대장에서 판을 확정하면 판배열 확정 → 칼선 확정 = 의뢰 확정
    md.update_layout_blank(db, lay, "640", "480")
    md.confirm_layout(db, lay)
    assert dl.status == "confirmed" and ds.status == "confirmed" and req.status == "confirmed"
    done = design_dept.dieline_tab_rows(design_dept.dieline_rows(db, ds.code), "done")
    assert [r.ri for r in done] == [ri]
    assert ds.code in ok(client, "/design/dielines/work?tab=done")

    die_files.add(db, dl, "layout", die_files.store(db, io.BytesIO(b"l"), "plate.dxf"))
    page = ok(client, f"/masterdata/assets/{asset.id}")
    assert "plate.dxf" in page and "쓰인 Job·고객 발주" in page and lay.code in page


def test_dieline_work_tabs_and_die_tabs(client: TestClient, db: Session) -> None:  # noqa: F811
    seed_sales_demo(db)
    q = _quote(db)
    req = rq.create_dieline_request(
        db, q, [ln.id for ln in q.lines], {"title": "새 칼선", "due_date": _due()}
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


def test_dieline_request_from_quote(client: TestClient, db: Session) -> None:  # noqa: F811
    """칼선 의뢰 (12/29 회의): 견적에서, 견적 하나 = 칼선 하나. 칼선에 박스 여러 개(박스마다
    칼선 도면), 판배열 여러 개 (판배열마다 박스·조·시트·기준 원지/원단에 맞는 칼사이즈 하나·
    합판 도면·목형)."""
    seed_sales_demo(db)
    q = _quote(db)
    a, b = (ln.item for ln in q.lines)
    page = ok(client, "/sales/requests/die/new")
    assert 'name="quote"' in page  # 견적부터 고른다
    page = ok(client, f"/sales/requests/die/new?quote={q.id}")
    assert "칼선 이름" in page and "요청 내용" in page and "고객 도면" in page
    assert page.count('name="line"') == 2
    r = client.post(
        "/sales/requests/die/new",
        data={
            "quote_id": str(q.id),
            "line": [str(ln.id) for ln in q.lines],
            "title": "세트 칼선",
            "note": "두 박스 합판",
        },
        files={"file": ("고객도면.pdf", b"%PDF-1.4", "application/pdf")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    req = db.scalar(select(DesignRequest).where(DesignRequest.title == "세트 칼선"))
    assert req is not None and req.kind == "die" and req.note == "두 박스 합판"
    (ri,) = req.items
    ds = ri.dieline_set
    assert ds is not None and ri.item_id is None and ri.layout_id is None
    assert ds.quote_id == q.id and dielines.of_quote(db, q.id) is ds
    assert [x.item_id for x in ds.boxes] == [a.id, b.id] and ds.dielines == []
    assert [f.kind for f in die_files.of_set(db, ds.id)] == ["die_customer"]
    with db.begin_nested(), pytest.raises(BusinessError, match="진행 중인 칼선 의뢰"):
        rq.create_dieline_request(db, q, [q.lines[0].id], {"title": "또"})
    assert f"/design/dielines/{ds.id}" in ok(client, f"/sales/quotes/{q.id}?step=4")

    req.due_date = _due()
    rq.submit(db, req)
    rq.accept(db, req)
    assert dielines.set_missing(ds) == ["칼선 안"]
    base = f"/design/dielines/{ds.id}"
    # 판배열 둘: 합판 (A 2조 + B 1조), 독판 (B 4조)
    r = client.post(f"{base}/dielines", follow_redirects=False)
    assert r.status_code == 303
    (m1,) = ds.dielines
    b_only = dielines.add_dieline(db, ds, "B 독판")
    page = ok(client, f"{base}?ri={ri.id}")
    assert f'id="dl-{m1.id}"' in page and f'name="d{m1.id}_up_{a.id}"' in page
    r = client.post(
        base,
        data={
            "name": ds.name,
            f"d{m1.id}_name": "합판",
            f"d{m1.id}_material": "SC 350g",
            f"d{m1.id}_up_{a.id}": "2",
            f"d{m1.id}_up_{b.id}": "1",
            f"d{m1.id}_sheet_length": "788",
            f"d{m1.id}_sheet_width": "1091",
            f"d{m1.id}_blank_length": "640",
            f"d{m1.id}_blank_width": "480",
            f"d{b_only.id}_up_{b.id}": "4",
            f"d{b_only.id}_sheet_length": "636",
            f"d{b_only.id}_sheet_width": "939",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert m1.layout_type == "mixed" and m1.total_up == 3 and m1.material == "SC 350g"
    assert dielines.lines_text(m1).count("조") == 2 and b_only.layout_type == "single"
    # 칼선 안 둘 중 하나로 확정 (12/30): 확정 안에는 구성 조 · 칼사이즈 · 파일 하나
    assert dielines.option_missing(b_only) == ["칼사이즈", "파일"]
    assert dielines.option_missing(m1) == ["파일"]
    with db.begin_nested(), pytest.raises(BusinessError, match="골라 주세요"):
        dielines.confirm_set(db, ds)
    with db.begin_nested(), pytest.raises(BusinessError, match="칼사이즈·파일"):
        dielines.confirm_set(db, ds, b_only)
    # 박스 칼선 도면·판배열 합판 도면
    (box_a,) = [x for x in ds.boxes if x.item_id == a.id]
    for target, name in ((f"b{box_a.id}", "a.dxf"), (f"d{m1.id}", "m1.dxf")):
        kind = "cutline" if target.startswith("b") else "layout"
        r = client.post(
            f"{base}/files",
            data={"kind": kind, "target": target},
            files={"file": (name, b"cad", "application/octet-stream")},
            follow_redirects=False,
        )
        assert r.status_code == 303
    assert m1.file_id is not None and b_only.file_id is None
    assert "a.dxf" in ok(client, base)
    dielines.update_dieline(db, b_only, {"blank_length": "320", "blank_width": "450"})
    assert dielines.option_missing(m1) == [] and dielines.option_missing(b_only) == ["파일"]
    # 안 하나(합판)로 칼선 확정 → 고르지 않은 안은 빠짐 (12/30)
    r = client.post(f"{base}/confirm", data={"dieline_id": str(m1.id)}, follow_redirects=False)
    assert r.status_code == 303
    assert ds.status == "confirmed" and req.status == "confirmed"
    assert m1.status == "confirmed" and b_only.status == "stopped" and dielines.live(ds) == [m1]
    # 판은 확정 안을 골라 구성·칼사이즈·목형을 함께 쓴다
    lay = md.create_layout_from_items(
        db, ds.customer_id, [(a.id, 2), (b.id, 1)], include_components=False, name="합판 판"
    )
    dielines.attach(db, lay, m1)
    assert lay.dieline_id == m1.id and lay.blank_length == D(640) and lay.status == "confirmed"
    assert [x.id for x in dielines.layouts_of(db, m1)] == [lay.id]
    assert ds in dielines.of_item(db, b.id) and ds in dielines.of_item(db, a.id)
    with db.begin_nested(), pytest.raises(BusinessError, match="확정한 칼선"):
        dielines.add_dieline(db, ds)


def test_dieline_version_stop_and_register(client: TestClient, db: Session) -> None:  # noqa: F811
    """판배열 빼기, 새 버전(확정한 칼선의 최근 버전에서만), 칼선 대장 찾기 (12/29)."""
    seed_sales_demo(db)
    q = _quote(db)
    a, b = (ln.item for ln in q.lines)
    req = rq.create_dieline_request(db, q, [ln.id for ln in q.lines], {"due_date": _due()})
    rq.submit(db, req)
    rq.accept(db, req)
    ds = req.items[0].dieline_set
    assert ds is not None
    keep, drop = dielines.add_dieline(db, ds, "합판"), dielines.add_dieline(db, ds, "뺄 것")
    base = f"/design/dielines/{ds.id}"
    r = client.post(f"{base}/dielines/{drop.id}/stop", follow_redirects=False)
    assert r.status_code == 303 and drop.status == "stopped" and dielines.live(ds) == [keep]
    with db.begin_nested(), pytest.raises(BusinessError, match="확정한 칼선만"):
        dielines.new_version(db, ds)  # 작성 중이면 그대로 고친다
    dielines.update_dieline(
        db,
        keep,
        {
            "ups": {a.id: "2", b.id: "1"},
            "sheet_length": "788",
            "sheet_width": "1091",
            "blank_length": "640",
            "blank_width": "480",
        },
    )
    die_files.add(db, keep, "layout", die_files.store(db, io.BytesIO(b"l"), "m.dxf"))
    dielines.confirm_set(db, ds)
    assert ds.status == "confirmed" and "새 버전" in ok(client, base)

    r = client.post(f"{base}/new-version", follow_redirects=False)
    assert r.status_code == 303
    new = dielines.of_quote(db, q.id)
    assert new is not None and new.id != ds.id and new.version == 2 and new.status == "draft"
    assert new.code.endswith("02") and new.serial == ds.serial
    assert [x.item_id for x in new.boxes] == [a.id, b.id]
    (nd,) = dielines.live(new)  # 뺀 판배열은 옮기지 않는다
    assert nd.name == "합판" and dielines.lines_text(nd) == dielines.lines_text(keep)
    assert nd.file_id == keep.file_id and [f.kind for f in die_files.of_dieline(db, nd.id)]
    assert ds.status == "confirmed"  # 앞 버전은 그대로 (판이 쓰는 동안)
    with db.begin_nested(), pytest.raises(BusinessError, match="이미 새 버전"):
        dielines.new_version(db, ds)
    assert "/new-version" not in ok(client, base)  # 앞 버전 화면에는 버튼이 없다

    # 칼선 대장: 쓰는 칼선은 최근 버전만, 전체는 지난 버전까지
    live = ok(client, f"/design/dielines?q={a.name}")
    assert new.code in live and ds.code not in live
    assert ds.code in ok(client, f"/design/dielines?q={a.name}&status=all")
    assert new.code in ok(client, f"/design/dielines?q={q.code}")  # 견적 번호로도
    found = {x.id for x in dielines.search(db, b.code, status="live")}  # 박스 코드로도
    assert new.id in found and ds.id not in found

    # 판이 쓰는 판배열은 빼지 못한다
    lay = md.create_layout_from_items(
        db, q.customer_id, [(a.id, 2), (b.id, 1)], include_components=False, name="세트 판"
    )
    dielines.attach(db, lay, keep)
    with db.begin_nested(), pytest.raises(BusinessError, match="판이"):
        dielines.stop_dieline(db, keep)
