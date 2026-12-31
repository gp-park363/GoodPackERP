"""출력: 판형(대국전·하드롱)·판 단가·CTP 표시·대기 공정 (12/31, 가이드 2단계 + 14.14의 4-3)."""

from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.calc.plate import press_for
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.costing import service as costing
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import (
    Equipment,
    Item,
    MaterialPrice,
    Partner,
    ProcessMaterial,
    ProcessRate,
)
from app.domain.material import service as mat
from app.domain.material.models import Requirement
from app.domain.mes import service as mes
from app.domain.mes.models import LotUsage
from app.domain.production import changes, planning
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, PrepTask, WorkOrder, WorkPlan
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import SalesOrder
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

ME = mes.Actor(user_id=None)


@pytest.fixture
def m3(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    return db


def _job(db: Session) -> Job:
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _plate_wo(job: Job) -> WorkOrder:
    wo = mat.plate_wo(job)
    assert wo is not None
    return wo


def _order(db: Session) -> SalesOrder:
    o = db.scalar(select(SalesOrder).where(SalesOrder.status == "confirmed"))
    assert o is not None
    return o


def _plate_reqs(db: Session, job: Job) -> list[tuple[str, D, str | None]]:
    return [
        (r.item.code, r.gross_qty, r.note)
        for r in db.scalars(
            select(Requirement)
            .where(Requirement.job_id == job.id, Requirement.kind == "plate")
            .order_by(Requirement.id)
        )
    ]


def _press_of(wo: WorkOrder) -> str | None:
    return wo.detail.code if wo.detail else None


def _material(db: Session, press: str) -> ProcessMaterial:
    detail = md.plate_detail(db, press)
    assert detail is not None
    return md.plate_materials(db, detail.id)[0]


def _printer(db: Session, press: str) -> Equipment:
    eq = db.scalar(select(Equipment).where(Equipment.code == "PR000001"))
    assert eq is not None
    eq.press = press
    db.flush()
    return eq


def _print_plan(db: Session, job: Job) -> WorkPlan:
    plan = db.scalar(
        select(WorkPlan)
        .join(WorkOrder, WorkOrder.id == WorkPlan.work_order_id)
        .where(WorkOrder.job_id == job.id, WorkOrder.process_code == "OP01")
    )
    assert plan is not None
    return plan


def _start_plate(db: Session, job: Job) -> WorkOrder:
    """출력 시작까지."""
    wo = _plate_wo(job)
    planning.set_plate_status(db, wo, "working")
    return wo


@pytest.mark.parametrize(
    ("blank", "sheet", "flute", "uv", "press"),
    [
        ((1020, 720), (None, None), None, False, "dg"),
        ((720, 1020), (None, None), None, False, "dg"),  # 장폭 순서와 상관없이
        ((1021, 720), (None, None), None, False, "hl"),
        ((700, 730), (None, None), None, False, "dg"),
        ((None, None), (1040, 740), None, False, "dg"),  # 칼사이즈 전이면 시트 규격
        ((None, None), (1040, 741), None, False, "hl"),
        ((None, None), (None, None), None, False, "dg"),
        ((500, 500), (None, None), "FA", False, "hl"),  # 무거운 골 합지
        ((500, 500), (None, None), "EB", False, "hl"),
        ((500, 500), (None, None), "FE", False, "dg"),
        ((1200, 900), (None, None), "EB", True, "dg"),  # UV는 대국전
    ],
)
def test_press_rule(blank, sheet, flute, uv, press) -> None:
    """판형은 칼사이즈·시트 규격·골로 저절로 (가이드 2.2)."""
    assert press_for(blank, sheet, liner_flute=flute, uv=uv) == press


def test_plate_price(m3: Session) -> None:
    """판 단가 = 판재 단가(사용 판재, 없으면 판형의 판 단가) + 출력비 (가이드 2.1)."""
    # 데모: 사용 판재는 있는데 단가가 없다 → 판 단가로 계산하고 알린다
    for press, base in (("dg", 9000), ("hl", 20000)):
        price = md.plate_price(m3, press)
        assert price.total == base and price.gap and "판 단가" in price.gap
    # 사용 판재를 안 정한 것은 정상: 알림 없음
    pm = _material(m3, "hl")
    pm.is_active = False
    m3.flush()
    price = md.plate_price(m3, "hl")
    assert (price.total, price.gap) == (20000, None)
    # 판재 단가가 있으면 그 값, 출력비는 따로 더한다
    partner = m3.scalar(select(Partner))
    assert partner is not None
    m3.add(
        MaterialPrice(
            item_id=_material(m3, "dg").item_id,
            partner_id=partner.id,
            price_unit="PLATE",
            unit_price=D(7500),
        )
    )
    rate = m3.scalar(
        select(ProcessRate).where(
            ProcessRate.process_code == "OP00", ProcessRate.material_price == 9000
        )
    )
    assert rate is not None
    rate.unit_price = D(500)
    m3.flush()
    price = md.plate_price(m3, "dg")
    assert (price.material, price.output, price.total, price.gap) == (7500, 500, 8000, None)
    assert sales.plate_unit_price(m3) == 8000


def test_job_press_and_requirement(m3: Session) -> None:
    """확정 때 출력 세부 공정 = 판형(사람이 고르지 않음), 판재 소요 = 판 수 × 그 판형의 판재."""
    job = _job(m3)
    wo = _plate_wo(job)
    press = md.press_of(m3, job.layout)
    assert _press_of(wo) == press.upper()
    code = m3.get_one(Item, _material(m3, press).item_id).code
    assert _plate_reqs(m3, job) == [(code, D(job.plates), None)]


def test_ctp_is_only_a_mark(m3: Session) -> None:
    """CTP 체크(기본 켬)는 표시만: 판형·판재·판 단가는 그대로. 출력 시작 뒤에는 못 바꾼다."""
    order, job = _order(m3), _job(m3)
    line = next(ln for ln in order.lines if ln.layout_id == job.layout_id)
    assert line.ctp and job.ctp
    wo = _plate_wo(job)
    before = (wo.process_detail_id, _plate_reqs(m3, job))
    sales.set_ctp(m3, order, line, False)
    # 같은 판 구성(같은 Job) 라인이 모두 바뀐다
    assert {ln.ctp for ln in order.lines if ln.layout_id == job.layout_id} == {False}
    assert not job.ctp
    assert (wo.process_detail_id, _plate_reqs(m3, job)) == before
    wo.status = "working"
    with pytest.raises(BusinessError, match="출력을 이미 시작"):
        sales.set_ctp(m3, order, line, True)


def test_printer_press_changes_plates(m3: Session) -> None:
    """인쇄기를 바꿔 판형이 달라지면 세부 공정·판재 소요를 다시. 출력한 뒤면 다시 출력으로."""
    assert seed_planning_demo(m3)
    job = _job(m3)
    wo, plan = _plate_wo(job), _print_plan(m3, job)
    old = _press_of(wo)
    other = "hl" if old == "DG" else "dg"
    planning.assign_equipment(m3, plan, None)
    msgs = planning.assign_equipment(m3, plan, _printer(m3, other).id)
    assert msgs and "판형" in msgs[0]
    assert _press_of(wo) == other.upper()
    assert {r.process_detail_id for r in job.routing if r.process_code == "OP00"} == {
        wo.process_detail_id
    }
    code = m3.get_one(Item, _material(m3, other).item_id).code
    assert _plate_reqs(m3, job) == [(code, D(job.plates), None)]
    # 기계를 빼면 판의 판형으로 돌아온다
    planning.assign_equipment(m3, plan, None)
    assert _press_of(wo) == old
    # 출력을 끝낸 뒤 판형이 다른 기계로: 다시 출력
    _start_plate(m3, job)
    planning.set_plate_status(m3, wo, "done")
    assert planning.plate_started(job)
    msgs = planning.assign_equipment(m3, plan, _printer(m3, other).id)
    assert "다시 출력" in " ".join(msgs)
    assert (wo.status, wo.urgent, _press_of(wo)) == ("remake", True, other.upper())


def test_done_records_result_and_undo(m3: Session) -> None:
    """목록의 [완료]가 출력 실적(판 수)을 남기고, 완료 취소가 실적을 지운다 (12/31)."""
    assert seed_planning_demo(m3)
    job = _job(m3)
    wo = _start_plate(m3, job)
    with pytest.raises(BusinessError, match="판 수"):
        planning.set_plate_status(m3, wo, "done", plates=0)
    warn = planning.set_plate_status(m3, wo, "done", plates=job.plates + 1)
    assert wo.status == "done" and any("재고 부족" in w for w in warn)
    assert [r.good_qty for r in mes.results_of(m3, wo)] == [job.plates + 1]
    assert mes.undo_plate(m3, wo) is not None
    assert mes.results_of(m3, wo) == []


def test_no_plate_material_counts_only(m3: Session) -> None:
    """판형의 사용 판재를 안 정하면 재고는 안 빼고 실적(판 수)만 남는다 (가이드 2.1)."""
    for press in ("dg", "hl"):
        _material(m3, press).is_active = False
    m3.flush()
    assert seed_planning_demo(m3)
    job = _job(m3)
    wo = _start_plate(m3, job)
    assert planning.set_plate_status(m3, wo, "done") == []
    res = mes.results_of(m3, wo)[-1]
    assert res.good_qty == job.plates
    assert m3.scalar(select(LotUsage.id).where(LotUsage.result_id == res.id)) is None


def test_plate_cost_without_material(m3: Session) -> None:
    """뺀 판재가 없으면 원가의 판비 = 판 수 × 판 단가 (하드롱 20,000)."""
    for press in ("dg", "hl"):
        _material(m3, press).is_active = False
    m3.flush()
    assert seed_planning_demo(m3)
    job = _job(m3)
    wo = _start_plate(m3, job)
    planning.set_plate_status(m3, wo, "done")
    base = {"DG": 9000, "HL": 20000}[_press_of(wo) or ""]

    def total(element: str) -> D:
        lines = costing._wo_lines(m3, wo, {}, post=False)
        return sum((ln.amount for ln in lines if ln.element == element), D(0))

    assert (total("plate"), total("loss")) == (base * job.plates, 0)
    # 1판만 다시 출력: 그 1판만 손실
    planning.set_plate_status(m3, wo, "remake", "판 긁힘", plates=1)
    planning.set_plate_status(m3, wo, "done")
    assert (total("plate"), total("loss")) == (base * job.plates, base)


def test_outsourced_plate_uses_no_material(m3: Session) -> None:
    """외부 출력: 판재 소요가 없고 우리 판재를 빼지 않는다. 사내로 되돌리면 다시 생긴다."""
    job = _job(m3)
    wo = _plate_wo(job)
    before = _plate_reqs(m3, job)
    assert before
    partner = m3.scalar(select(Partner).where(Partner.code == "V0001"))
    assert partner is not None
    out = {"work_order_id": wo.id, "is_outsourced": True, "partner_id": partner.id}
    changes._apply_wo_outsource(m3, out)
    assert wo.is_outsourced and _plate_reqs(m3, job) == []
    assert mes.material_needs(m3, wo, D(4), D(4)) == {}
    changes._apply_wo_outsource(m3, {**out, "is_outsourced": False, "partner_id": None})
    assert _plate_reqs(m3, job) == before


def test_remake_adds_plate_requirement(m3: Session) -> None:
    """다시 출력은 다시 만드는 판 수만큼 판재 소요를 더하고, 완료하면 그 판 수로 실적을 남긴다."""
    assert seed_planning_demo(m3)
    job = _job(m3)
    wo = _start_plate(m3, job)
    planning.set_plate_status(m3, wo, "done")
    with pytest.raises(BusinessError, match="판 수"):
        planning.set_plate_status(m3, wo, "remake", "판 불량", plates=job.plates + 1)
    planning.set_plate_status(m3, wo, "remake", "인쇄 중 판 불량", plates=1)
    assert wo.status == "remake" and wo.urgent
    _, qty, note = _plate_reqs(m3, job)[-1]
    assert (qty, note) == (D(1), "다시 출력 1판: 인쇄 중 판 불량")
    planning.set_plate_status(m3, wo, "done")
    assert [r.good_qty for r in mes.results_of(m3, wo)] == [job.plates, 1]


def test_waits_and_ready_notice(m3: Session, make_user) -> None:
    """대기 공정 (4-3): 목형 입고 전 톰슨은 「목형 대기」, 입고되면 사라지고 알림."""
    make_user(roles=("planning",))  # 생산관리: 알림 받는 사람
    job = _job(m3)
    cut = next(w for w in job.work_orders if w.process_code == "OP05")
    die = PrepTask(code=f"{job.code}-PP03", task_code="PP03", status="open")
    job.prep_tasks.append(die)
    m3.flush()
    assert "목형 대기" in planning.waits(m3, cut)
    die.status = "done"
    m3.flush()
    planning.on_prep_ready(m3, job, "PP03")
    note = m3.scalar(select(Notification).where(Notification.kind == "production.ready"))
    assert note is not None and note.title == f"목형 준비됨: {job.code}"
    assert "목형 대기" not in planning.waits(m3, cut)
    # 디자인 확정 전이면 출력·인쇄 모두 대기
    wo = _plate_wo(job)
    design = next(ji.design for ji in job.items if ji.design is not None)
    design.status = "sent"
    m3.flush()
    printing = next(w for w in job.work_orders if w.process_code == "OP01")
    assert "디자인 대기" in planning.waits(m3, wo)
    assert "디자인 대기" in planning.waits(m3, printing)
    with pytest.raises(BusinessError, match="디자인 컨펌"):
        planning.set_plate_status(m3, wo, "working")


# ---------------------------------------------------------------- 화면


@pytest.fixture
def m4(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    return client


def test_web_ctp_mark_and_complete(m4: TestClient, db: Session) -> None:
    order, job = _order(db), _job(db)
    line = next(ln for ln in order.lines if ln.layout_id == job.layout_id)
    page = ok(m4, f"/sales/orders/{order.id}")
    assert "CTP" in page and "판 종류" not in page
    # 체크를 풀면 칸이 안 와서 숨은 칸 ctp-shown으로 안다
    r = m4.post(
        f"/sales/orders/{order.id}/save",
        data={f"ln-{line.id}": "1", f"ctp-shown-{line.id}": "1"},
        headers={"HX-Request": "true", "HX-Target": "tab"},
    )
    assert r.status_code == 200 and not line.ctp and not job.ctp
    wo = _plate_wo(job)
    url = f"/production/plates/{wo.id}"
    assert "CTP 아님" in ok(m4, "/production/plates")
    assert m4.post(url, data={"status": "working"}, follow_redirects=False).status_code == 303
    assert "출력한 판 수" in ok(m4, "/production/plates")
    r = m4.post(url, data={"status": "done", "plates": "5"}, follow_redirects=False)
    assert r.status_code == 303 and wo.status == "done"
    assert mes.results_of(db, wo)[-1].good_qty == 5
    # 다시 출력: 판 수를 넣으면 그만큼 판재 소요를 더한다
    m4.post(url, data={"status": "remake", "note": "판 긁힘", "plates": "1"})
    assert _plate_reqs(db, job)[-1][1:] == (D(1), "다시 출력 1판: 판 긁힘")


def test_floor_requests_remake_only(m4: TestClient, db: Session, make_user) -> None:
    """출력 처리는 출력실, 현장은 다시 출력 요청만 (12/16). 요청 뒤 Job 화면으로 돌아간다."""
    from tests.service.test_masterdata_web import login_as

    job = _job(db)
    wo = _plate_wo(job)
    url = f"/production/plates/{wo.id}"
    floor = login_as(("floor",), make_user)
    assert floor.post(url, data={"status": "working"}).status_code == 403
    assert floor.get("/production/plates").status_code == 403
    assert m4.post(url, data={"status": "working"}, follow_redirects=False).status_code == 303
    assert m4.post(url, data={"status": "done"}, follow_redirects=False).status_code == 303
    assert f'action="{url}"' in ok(floor, f"/production/jobs/{job.id}")  # 다시 출력 버튼
    r = floor.post(url, data={"status": "remake", "note": "판 불량"}, follow_redirects=False)
    assert r.status_code == 303 and f"/production/jobs/{job.id}" in r.headers["location"]
    assert wo.status == "remake" and wo.urgent


def test_process_material_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    """공정 소모 자재 화면 (12/16): 판형별 판재. 출력은 판형 필수, 끄면 소요에서 빠진다.
    client 픽스처가 기준정보 데모(판재 대국전 ← RPL0001, 하드롱 ← RPL0002)를 깐다."""
    base = "/masterdata/process-materials"
    page = ok(client, base)
    assert "대국전 판재" in page and "하드롱 판재" in page
    r = client.post(
        f"{base}/new", data={"process_code": "OP00", "item_id": "RPL0001", "qty_per_unit": "1"}
    )
    assert r.status_code == 422 and "판형" in r.text
    r = client.post(
        f"{base}/new",
        data={
            "process_code": "OP00",
            "process_detail_id": "DG",
            "item_id": "RPL0001",
            "qty_per_unit": "1",
        },
    )
    assert r.status_code == 422 and "이미 등록" in r.text
    ps = md.plate_detail(db, "hl")
    ctp = md.plate_detail(db, "dg")
    assert ps and ctp
    codes = [db.get(Item, pm.item_id).code for pm in md.plate_materials(db, ps.id)]  # type: ignore[union-attr]
    assert codes == ["RPL0002"]
    row = md.plate_materials(db, ctp.id)[0]
    assert client.post(f"{base}/{row.id}/active", data={"active": "false"}).status_code in (
        200,
        303,
    )
    assert md.plate_materials(db, ctp.id) == []
    # 꺼 둔 행과 같은 걸 새로 넣으면 다시 켜라고 알려 준다
    r = client.post(
        f"{base}/new",
        data={
            "process_code": "OP00",
            "process_detail_id": "DG",
            "item_id": "RPL0001",
            "qty_per_unit": "1",
        },
    )
    assert r.status_code == 422 and "다시 켜" in r.text
