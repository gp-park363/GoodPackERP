"""금형 발주·단가 (12/17): 목형 = 목형실, 박·형압판·수지판 발주·단가 = 영업
(디자인부 인원은 추가 역할 design_plate), 외주처 단가 = 영업,
사내 공정 단가 = 생산관리."""

from collections.abc import Callable
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import numbering
from app.core.auth.models import AppUser
from app.core.errors import BusinessError
from app.domain.masterdata import tools
from app.domain.masterdata.models import Asset, Partner, ProcessRate, ToolingRate
from app.domain.production import die, tooling
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, PrepTask
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


@pytest.fixture
def job(client: TestClient, db: Session) -> Job:  # noqa: F811
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    j = db.scalar(select(Job))
    assert j is not None
    return j


def _task(db: Session, job: Job, code: str) -> PrepTask:
    t = next((t for t in job.prep_tasks if t.task_code == code), None)
    if t is None:
        t = PrepTask(
            code=numbering.next_number(db, "prep_task", job_no=job.code, task_code=code),
            task_code=code,
            reason="테스트",
            status="open",
        )
        job.prep_tasks.append(t)
        db.flush()
    return t


def _partner(db: Session, code: str = "V0001") -> Partner:
    p = db.scalar(select(Partner).where(Partner.code == code))
    assert p is not None
    return p


def test_default_price_from_tooling_rates(job: Job, db: Session) -> None:
    lay = job.layout
    area = D(lay.sheet_length or 0) * D(lay.sheet_width or 0) / D(1_000_000)
    p = tooling.default_price(db, "die", None, lay)
    assert p.source == "general"  # 데모: 공통 목형 단가 25만/㎡, 최소 20만
    assert p.amount == max((D(250000) * area.quantize(D("0.0001"))).quantize(D(1)), D(200000))
    v1 = _partner(db)
    db.add(ToolingRate(kind="die", partner_id=v1.id, basis="fixed", unit_price=D(330000)))
    db.flush()
    assert tooling.default_price(db, "die", v1.id, lay).amount == 330000  # 그 업체 단가 먼저
    assert tooling.default_price(db, "die", _partner(db, "V0002").id, lay).source == "general"
    resin = tooling.default_price(db, "resin", None, lay, colors=4)
    assert resin.qty == (area.quantize(D("0.0001")) * 4)  # 시트 ㎡ × 도수


def test_design_plate_role_orders_and_receives(
    job: Job, db: Session, make_user: Callable[..., AppUser]
) -> None:
    """박·수지판 발주·입고는 영업 (12/24, 디자인은 사양·조회)."""
    foil = _task(db, job, "PP04")
    v1 = _partner(db)
    assert login_as(("design",), make_user).get("/sales/tooling").status_code == 403
    plate = login_as(("sales",), make_user)
    page = ok(plate, "/sales/tooling")
    assert foil.code in page and "박·수지판 발주" in page
    r = plate.post(
        f"/sales/tooling/{foil.id}/order",
        data={"partner_id": v1.code, "cost": "150,000", "due_date": "2026-12-24"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.refresh(foil)
    assert foil.status == "working" and foil.partner_id == v1.id and foil.cost == 150000
    assert (
        plate.post(f"/sales/tooling/{foil.id}/receive", follow_redirects=False).status_code == 303
    )
    db.refresh(foil)
    assert foil.status == "done"
    # 목형실은 못 연다
    assert login_as(("design_die",), make_user).get("/sales/tooling").status_code == 403


def test_order_rules(job: Job, db: Session) -> None:
    foil = _task(db, job, "PP04")
    with pytest.raises(BusinessError, match="업체"):
        tooling.order(db, foil, partner_id=None, cost=D(1))
    with pytest.raises(BusinessError, match="금액"):
        tooling.order(db, foil, partner_id=_partner(db).id, cost=None)
    with pytest.raises(BusinessError, match="발주한 금형만"):
        tooling.receive(db, foil)
    resin1 = _task(db, job, "PP05")
    tooling.order(db, resin1, partner_id=_partner(db).id, cost=D(90000))
    resin2 = PrepTask(code="X-PP05-2", task_code="PP05", status="open", layout_id=job.layout_id)
    db.add(resin2)
    db.flush()
    with pytest.raises(BusinessError, match="이미 발주"):  # 같은 판 구성 수지판 중복
        tooling.order(db, resin2, partner_id=_partner(db).id, cost=D(90000))


def test_die_room_orders_job_die(job: Job, db: Session, make_user: Callable[..., AppUser]) -> None:
    """의뢰 없이 생산 확정된 Job의 목형: 목형실이 발주 → 생산관리가 입고 = 목형 대장 등록."""
    for a in db.scalars(select(Asset).where(Asset.layout_id == job.layout_id)):
        a.status = "disposed"
    t = _task(db, job, "PP03")
    t.layout_id, t.status = None, "open"
    db.flush()
    room = login_as(("design_die",), make_user)
    page = ok(room, "/design/dies")  # 목형 작업 › 작업 중 (12/25): 출처 = 생산 확정 Job
    dl_id = job.layout.dieline_id  # 12/28 목형 작업은 칼선마다 한 줄
    assert "생산 확정 Job" in page and job.code in page
    assert f"/design/dies/dielines/{dl_id}/order" in page
    r = room.post(
        f"/design/dies/dielines/{dl_id}/order",
        data={"partner_id": _partner(db).code, "cost": "220000"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.refresh(t)
    assert t.status == "working" and t.layout_id == job.layout_id and t.cost == 220000
    assert job.layout.locked_at is not None  # 목형 발주 → 판 구성 잠금
    assert room.post(f"/design/dies/{t.id}/done").status_code == 403  # 입고는 생산관리 (12/24)
    planner = login_as(("planning",), make_user)
    r = planner.post(f"/production/dies/{t.id}/receive", follow_redirects=False)
    assert r.status_code == 303
    db.refresh(t)
    assert t.status == "done" and t.asset_id is not None
    # 생산 Job 화면은 처리 버튼 없이 목형 상태와 목형 발주 화면 링크만 (12/18)
    detail = ok(room, f"/production/jobs/{job.id}")
    assert 'href="/design/dies"' in detail
    sales = login_as(("sales",), make_user)
    assert sales.post(f"/design/dies/{t.id}/done").status_code == 403
    assert die.DIE == "PP03"


def test_rate_screens_split_by_department(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    assert seed_sales_demo(db)
    inhouse = ok(client, "/masterdata/process-rates")
    outsource = ok(client, "/masterdata/outsource-rates")
    assert "사내 공정 단가" in inhouse and "외주 공정 단가" in outsource
    ext = db.scalar(select(ProcessRate).where(ProcessRate.partner_id.is_not(None)))
    own = db.scalar(select(ProcessRate).where(ProcessRate.partner_id.is_(None)))
    assert ext is not None and own is not None
    assert client.get(f"/masterdata/process-rates/{ext.id}").status_code == 404  # 다른 화면 행
    assert client.get(f"/masterdata/outsource-rates/{own.id}").status_code == 404
    # 단가 관리 (12/26): 부자재를 뺀 단가는 모두 영업이 고친다. 생산관리·목형실은 못 고친다
    sales = login_as(("sales",), make_user)
    for key in (
        "outsource-rates", "plate-tool-rates", "prep-rates", "process-rates", "die-rates",
        "sheet-prices", "accessory-prices",
    ):  # fmt: skip
        assert sales.get(f"/masterdata/{key}/new").status_code == 200, key
    assert sales.get("/masterdata/material-prices/new").status_code == 403
    room = login_as(("design_die",), make_user)
    assert room.get("/masterdata/die-rates/new").status_code == 403
    planner = login_as(("planning",), make_user)
    assert planner.get("/masterdata/process-rates/new").status_code == 403
    assert planner.get("/masterdata/outsource-rates/new").status_code == 403
    manager = login_as(("management",), make_user)
    assert manager.get("/masterdata/material-prices/new").status_code == 200
    assert manager.get("/masterdata/accessory-prices/new").status_code == 403
    # 사내 화면에서 등록하면 외주처 없이
    r = sales.post(
        "/masterdata/process-rates/new",
        data={"process_code": "OP02", "unit_code": "SHT", "unit_price": "11"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    row = db.scalar(select(ProcessRate).where(ProcessRate.unit_price == 11))
    assert row is not None and row.partner_id is None


def test_plate_receive_registers_plate_asset(
    job: Job, db: Session, make_user: Callable[..., AppUser]
) -> None:
    """12/17 박·수지판 대장: 입고하면 그 판 구성의 판(MT·MP)으로 등록 → 다음 확정 때 발주 안 함.
    목형 대장(MD)은 목형실, 박·수지판 대장은 영업·추가 역할이 고친다."""
    for a in db.scalars(select(Asset).where(Asset.layout_id == job.layout_id)):
        a.status = "disposed"
    resin = _task(db, job, "PP05")
    resin.status = "open"
    db.flush()
    sales = login_as(("sales",), make_user)
    sales.post(
        f"/sales/tooling/{resin.id}/order",
        data={"partner_id": _partner(db).code, "cost": "90000"},
        follow_redirects=False,
    )
    r = sales.post(f"/sales/tooling/{resin.id}/receive", follow_redirects=False)
    db.refresh(resin)
    assert resin.status == "done" and resin.asset_id is not None
    assert r.headers["location"].startswith(f"/masterdata/plate-assets/{resin.asset_id}")
    asset = db.get(Asset, resin.asset_id)
    assert asset is not None
    assert asset.kind == "MP" and asset.layout_id == job.layout_id and asset.cost == 90000
    # 대장 화면: 박·수지판 대장에만, 목형 대장엔 안 보인다
    assert asset.code in ok(sales, "/masterdata/plate-assets")
    room = login_as(("design_die",), make_user)
    assert asset.code not in ok(room, "/masterdata/assets")
    assert room.get(f"/masterdata/assets/{asset.id}").status_code == 404
    # 고치는 부서: 영업·추가 역할 = 박·수지판, 목형실 = 목형
    assert sales.get("/masterdata/plate-assets/new").status_code == 200
    assert sales.get("/masterdata/assets/new").status_code == 403
    # 디자인은 조회만 (12/25 디자인 메뉴 정리)
    design = login_as(("design",), make_user)
    assert asset.code in ok(design, "/masterdata/plate-assets")
    assert design.get("/masterdata/plate-assets/new").status_code == 403
    assert room.get("/masterdata/plate-assets/new").status_code == 403
    assert room.get("/masterdata/assets/new").status_code == 200


def test_layout_screen_links_tools_by_department(
    job: Job, db: Session, make_user: Callable[..., AppUser]
) -> None:
    """판배열 화면 목형·판 (12/17): 목형 칸 = 목형실, 박·수지판 칸 = 영업. 같은 고객 것만."""
    lay = job.layout
    plate = Asset(
        code=numbering.next_number(db, "asset", kind="MP"),
        kind="MP",
        name="기존 수지판",
        customer_id=lay.customer_id,
        status="active",
    )
    die_ = Asset(
        code=numbering.next_number(db, "asset", kind="MD"),
        kind="MD",
        name="기존 목형",
        customer_id=lay.customer_id,
        status="active",
    )
    db.add_all([plate, die_])
    db.flush()
    sales = login_as(("sales",), make_user)
    page = ok(sales, f"/masterdata/layouts/{lay.id}?tab=tools")
    assert 'id="tools"' in page and "목형·판" in page
    r = sales.post(
        f"/masterdata/layouts/{lay.id}/tools", data={"asset": plate.code}, follow_redirects=False
    )
    assert r.status_code == 303
    assert tools.tool(db, lay.id, "MP") == plate
    assert (
        sales.post(f"/masterdata/layouts/{lay.id}/tools", data={"asset": die_.code}).status_code
        == 403
    )
    room = login_as(("design_die",), make_user)
    old = tools.tool(db, lay.id, "MD")
    if old is not None:  # 생산에 쓰인 판 (12/26): 연결된 목형은 바꾸지 않는다, 빈 칸만 연결
        r = room.post(f"/masterdata/layouts/{lay.id}/tools", data={"asset": die_.code})
        assert r.status_code == 422 and tools.tool(db, lay.id, "MD") == old
        old.status = "disposed"
        db.flush()
    r = room.post(
        f"/masterdata/layouts/{lay.id}/tools", data={"asset": die_.code}, follow_redirects=False
    )
    assert r.status_code == 303 and tools.tool(db, lay.id, "MD") == die_
    assert lay.code in ok(room, f"/masterdata/assets/{die_.id}")  # 쓰는 판 구성


def test_die_cost_without_request_decided_on_die_page(
    job: Job, db: Session, make_user: Callable[..., AppUser]
) -> None:
    """의뢰 없는 목형 (12/23): 고객 발주 취소 → 목형 발주 화면에서 영업리더가 목형비 처리 결정."""
    from app.core.notify import Notification
    from app.domain.costing import service as costing
    from app.domain.sales import service as sales

    for a in db.scalars(select(Asset).where(Asset.layout_id == job.layout_id)):
        a.status = "disposed"
    t = _task(db, job, "PP03")
    t.layout_id, t.status, t.request_id = None, "open", None
    db.flush()
    tooling.order_job_die(db, t, partner_id=_partner(db).id, cost=D(220000))
    lead = login_as(("sales_lead",), make_user)  # 디자인 조회 없이 결정 권한만
    sales.cancel_order(db, job.order, "고객 취소", approved=True)
    assert die.pending_cost_decisions(db) == [t]
    note = db.scalar(
        select(Notification).where(Notification.kind == "die.cost", Notification.entity_id == t.id)
    )
    assert note is not None and note.link == "/design/dies?tab=cost"

    page = ok(lead, "/design/dies")
    assert "목형비 처리 결정" in page and t.code in page and "고객 발주 취소" in page
    assert job.order.code in page
    r = lead.post(f"/design/dies/{t.id}/cost", data={"option": "company"}, follow_redirects=False)
    assert r.status_code == 303
    db.refresh(t)
    assert t.cost_option == "company" and die.pending_cost_decisions(db) == []
    rows = costing.order_cancel_losses(db, job.order).rows
    assert any(x.kind == "die" and x.ref == t.code and x.amount == 220000 for x in rows)
    room = login_as(("design_die",), make_user)  # 목형실은 보기만
    assert room.post(f"/design/dies/{t.id}/cost", data={"option": "company"}).status_code == 403
