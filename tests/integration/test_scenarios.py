"""통합 테스트 ① (개발 계획 9주차): 설계서 23.2 시나리오를 처음부터 끝까지 서비스 계층으로 돌린다.

시나리오마다 제품을 새로 만들고(builder) 수주 확정 → Job → 자재 → 계획·소부 → MES → Split →
출하·원가 중 그 시나리오의 확인 포인트를 검증한다. 결과표는 docs/통합테스트_1차_결과.md.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.errors import BusinessError, NotFoundError
from app.core.notify import Notification
from app.domain.costing import service as costing
from app.domain.costing.demo import _receive_materials, finish_job
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Asset, Equipment, Item, Layout, MaterialPrice, ProcessRate
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine, Requirement, StockLot
from app.domain.mes import service as mes
from app.domain.mes.models import LotMove, LotUsage, PieceLot
from app.domain.production import planning
from app.domain.production import service as prod
from app.domain.production.models import WorkOrder, WorkPlan
from app.domain.sales import release
from app.domain.sales import service as sales
from app.domain.sales.models import Design
from app.domain.shipping import service as shipping
from tests.integration import builder as b

pytestmark = pytest.mark.db

D = Decimal
ME = mes.Actor(user_id=None)
CORR_PLAIN: list[b.Step] = [("OP05", None, None), ("OP06", None, None), ("OP07", None, None),
                            ("OP08", None, None)]  # fmt: skip


def _codes(job) -> list[str]:
    return [wo.process_code for wo in job.work_orders]


def _reqs(db: Session, job) -> list[Requirement]:
    return list(db.scalars(select(Requirement).where(Requirement.job_id == job.id)))


def _usages(db: Session, res, item) -> list[LotUsage]:
    return list(
        db.scalars(
            select(LotUsage).where(
                LotUsage.result_id == res.id,
                LotUsage.item_id == item.id,
                LotUsage.kind == "consume",
            )
        )
    )


def _notes(db: Session, kind: str) -> int:
    return len(db.scalars(select(Notification).where(Notification.kind == kind)).all())


def _piece(db: Session, job, item) -> PieceLot:
    p = db.scalar(select(PieceLot).where(PieceLot.job_id == job.id, PieceLot.item_id == item.id))
    assert p is not None
    return p


# ---- 1. 골판지 무지 단독 1UP


def test_s01_corrugated_plain_single(db: Session) -> None:
    w = b.world(db)
    bd = b.sheet(w, "S", "B골 양면 원단", 900, flute="BD")
    box = b.product(
        w, "무지 골판지 A형", steps=CORR_PLAIN, sheet_item=bd, print_method="none",
        blank=(700, 1000),
    )  # fmt: skip
    b.confirm(w, box)
    lay = b.layout(w, [(box, 1)], sheet_item=bd)
    o = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay})  # 무지: 디자인 없이 확정
    (job,) = b.jobs_of(w, o)

    # 인쇄 구간 없음: 소부·인쇄 작업지시도, 판배열(PP02)도 없다
    assert "OP00" not in _codes(job) and "OP01" not in _codes(job)
    assert _codes(job)[0] == "OP05"
    assert "PP02" not in {t.task_code for t in job.prep_tasks}
    assert job.plates == 0
    # 원단 발주
    sheet_req = next(r for r in _reqs(db, job) if r.item_id == bd.id)
    assert sheet_req.action == "purchase" and sheet_req.net_qty == job.input_sheets
    assert sheet_req.po_line_id is not None

    finish_job(db, job)
    p = _piece(db, job, box)
    assert p.status in ("stocked", "done") and p.qty > 0
    cost = costing.job_cost(db, job)
    assert cost.element_total("plate") == 0 and cost.element_total("material") > 0


# ---- 3. 오프셋 4UP


def test_s03_offset_four_up(db: Session) -> None:
    w = b.world(db)
    box = b.product(
        w, "오프셋 4UP", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(300, 350), colors=4
    )
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper)
    b.design(w, box)
    o = b.order(w, [(box, 4000, 120)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)

    assert job.plates == 4  # 4도 = 판 4장
    (ji,) = job.items
    assert ji.up == 4
    assert ji.expected_qty >= ji.required_qty == 4000
    plate_wo = planning.wo_of(job, planning.PLATE)
    assert plate_wo is not None and plate_wo.planned_qty == 4

    finish_job(db, job)
    # 판재 차감: 소부 실적 4판 → CTP 판재 Lot 사용
    plate_cost = costing.job_cost(db, job).element_total("plate")
    assert plate_cost > 0
    # Split 예상 = 시트 × 4
    p = _piece(db, job, box)
    assert p.expected_qty % 4 == 0 and p.good_qty == p.expected_qty  # Split 예상 = 시트 × 4


# ---- 4. 한 수주 A·B 이종 혼재


def test_s04_mixed_layout_jo_allocation(db: Session) -> None:
    w = b.world(db)
    a = b.product(w, "A박스 큰 것", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(500, 520))
    bb = b.product(w, "B박스 작은 것", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(250, 260))
    b.confirm(w, a, bb)
    lay = b.layout(w, [(a, 1), (bb, 2)], sheet_item=w.paper)
    b.design(w, a)
    b.design(w, bb)
    o = b.order(w, [(a, 1000, 300), (bb, 1500, 150)], layout_of={a.id: lay, bb.id: lay})
    (job,) = b.jobs_of(w, o)  # 같은 합판 → Job 하나

    # 투입 시트 = 두 품목 중 큰 필요 시트
    need = max(-(-1000 // 1), -(-1500 // 2))
    assert job.input_sheets >= need
    by_item = {ji.item_id: ji for ji in job.items}
    assert by_item[bb.id].overrun_qty >= 0 and by_item[a.id].overrun_qty >= 0

    finish_job(db, job)
    cost = costing.job_cost(db, job)
    ia = next(i for i in cost.items if i.ji.item_id == a.id)
    ib = next(i for i in cost.items if i.ji.item_id == bb.id)
    # 조 수 배부 (변경 검토 2.6): A 1조 vs B 2조 → B가 2배 (칼사이즈 크기와 무관)
    assert abs(ib.allocated - 2 * ia.allocated) <= 2
    assert ia.allocated + ib.allocated == cost.common_total
    # 판비도 같은 비율로 나뉜다
    assert ib.by_element["plate"] > ia.by_element["plate"] > 0
    # 단 면적 비교: 두 박스 규격이 같아 조 수 배부와 같다
    assert ia.compare_allocated == ia.allocated and ia.compare_diff == 0
    # 초과 생산분은 그 품목 재고 (출하 후 남는 Lot)
    line_b = next(ln for ln in o.lines if ln.item_id == bb.id)
    sh = shipping.create_shipment(db, o, {line_b.id: line_b.qty})
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    left = sum((f for _, f in shipping.free_lots(db, bb.id)), D(0))
    assert left == ib.final_qty - line_b.qty


# ---- 13. 인쇄 순서 변경 / 소부 후 Job 취소


def _plan_ready(db: Session, job) -> WorkOrder:
    for t in job.prep_tasks:
        if t.status not in ("done", "skipped"):
            prod.set_prep_status(db, t, "done", "시나리오")
    printing = planning.wo_of(job, planning.PRINT)
    assert printing is not None
    return printing


def _offset_job(w: b.World, name: str, qty: int = 2000):
    box = b.product(w, name, steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(300, 350))
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper, name=name)
    b.design(w, box)
    o = b.order(w, [(box, qty, 120)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    return o, job


def _put(db: Session, wo: WorkOrder, eq_id: int | None, day: date) -> list[str]:
    """작업계획: day 주간 (그 전날을 오늘로 보고 근무조를 고른다)."""
    return planning.set_plan(db, wo, (day, "day"), eq_id, today=day - timedelta(days=1))


def test_s13_reorder_and_cancel_after_plate(db: Session) -> None:
    w = b.world(db)
    o1, j1 = _offset_job(w, "13-첫째")
    _, j2 = _offset_job(w, "13-둘째")
    p02 = db.scalar(select(Equipment).where(Equipment.code == "P02"))
    assert p02 is not None
    day = clock.today() + timedelta(days=5)
    pr1, pr2 = _plan_ready(db, j1), _plan_ready(db, j2)
    _put(db, pr1, p02.id, day)
    _put(db, pr2, p02.id, day)
    # 인쇄 순서 변경 (공정 팀장): 둘째를 앞으로 → 소부 목록도 같은 순서
    second = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == pr2.id))
    assert second is not None
    planning.move_plan(db, second, -1)
    order = [p.work_order_id for p in planning.group_plans(db, day, "day", "OP01", p02.id)]
    assert order == [pr2.id, pr1.id]
    for p in planning.group_plans(db, day, "day", "OP01", p02.id):
        p.status, p.confirmed_at = "confirmed", clock.now()
    plates = [r.job.id for r in planning.plate_list(db, preview=True)]
    assert plates.index(j2.id) < plates.index(j1.id)

    # 첫째 Job 소부 완료 뒤 수주 취소 → 편성 해제·판 폐기·손실 원가
    for po_line in db.scalars(select(PurchaseOrderLine).where(PurchaseOrderLine.job_id == j1.id)):
        po_line.status = "confirmed"
    plate_wo = planning.wo_of(j1, planning.PLATE)
    assert plate_wo is not None
    mes.record_result(db, plate_wo, ME, input_qty=D(4), good_qty=D(4))
    msgs = sales.cancel_order(db, o1, "고객 취소")
    assert j1.status == "cancelled"
    assert db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == pr1.id)) is None
    assert pr1.status == "cancelled"
    assert any("판 폐기" in m for m in msgs)
    assert any("발주" in m for m in msgs)  # 원지 발주는 구매 담당에게 알림
    cost = costing.job_cost(db, j1)
    assert cost.cancelled and cost.element_total("plate") > 0
    # 둘째 Job은 그대로
    assert j2.status != "cancelled"
    assert db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == pr2.id)) is not None


def test_s13_line_cancel_of_mixed_job_keeps_job(db: Session) -> None:
    """두 품목 혼재 Job에서 한 라인만 취소하면 Job은 유지하고 경고만 (재계산은 시나리오 19)."""
    w = b.world(db)
    a = b.product(w, "13-혼재 A", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(300, 350))
    c = b.product(w, "13-혼재 B", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(300, 350))
    b.confirm(w, a, c)
    lay = b.layout(w, [(a, 2), (c, 2)], sheet_item=w.paper)
    b.design(w, a)
    b.design(w, c)
    o = b.order(w, [(a, 1000, 100), (c, 1000, 100)], layout_of={a.id: lay, c.id: lay})
    (job,) = b.jobs_of(w, o)
    line_c = next(ln for ln in o.lines if ln.item_id == c.id)
    msgs = sales.cancel_order_line(db, o, line_c)
    assert job.status != "cancelled"
    assert any("일부 라인만" in m for m in msgs)


# ---- 2. 플렉소 재주문: 수지판 재사용·사용횟수


FLEXO: list[b.Step] = [("OP01", None, None), ("OP05", None, None), ("OP06", None, None),
                       ("OP07", None, None), ("OP08", None, None)]  # fmt: skip


def _asset(w: b.World, code: str, kind: str, lay, detail: str | None = None) -> Asset:
    a = Asset(
        code=code, kind=kind, name=f"시나리오 {kind}", customer_id=w.cust.id, owner="customer",
        layout_id=lay.id, use_count=0, life_count=None, status="active",
        process_detail_id=b._detail(w.db, "OP03", detail) if detail else None,
    )  # fmt: skip
    w.db.add(a)
    w.db.flush()
    return a


def test_s02_flexo_reorder_reuses_resin_plate(db: Session) -> None:
    w = b.world(db)
    bd = b.sheet(w, "S", "B골 양면 원단 (플렉소)", 900, flute="BD")
    box = b.product(
        w, "플렉소 2도 골판지", steps=FLEXO, sheet_item=bd, print_method="flexo", colors=2,
        blank=(700, 1000),
    )  # fmt: skip
    b.confirm(w, box)
    lay = b.layout(w, [(box, 1)], sheet_item=bd)
    b.design(w, box)
    o1 = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay})
    (j1,) = b.jobs_of(w, o1)
    assert "OP00" not in _codes(j1)  # 플렉소는 소부 없음
    assert {"PP05", "PP03"} <= {t.task_code for t in j1.prep_tasks}  # 수지판·목형 새로
    mp = _asset(w, "MP-S02", "MP", lay)  # PP05 수지판 제작 완료 → 자산 등록
    md_ = _asset(w, "MD-S02", "MD", lay)
    finish_job(db, j1)
    sheets1 = mes.result_of(db, planning.wo_of(j1, planning.PRINT)).input_qty  # type: ignore[union-attr, arg-type]
    assert mp.use_count == sheets1  # 인쇄 시트 수 = 수지판 사용횟수
    assert md_.use_count > 0

    o2 = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay})  # 재주문
    (j2,) = b.jobs_of(w, o2)
    prep2 = {t.task_code for t in j2.prep_tasks}
    assert "PP05" not in prep2 and "PP03" not in prep2  # 수지판·목형 재사용
    assert "PP02" not in prep2  # 같은 합판 구성·디자인 → 판배열 재사용
    finish_job(db, j2)
    sheets2 = mes.result_of(db, planning.wo_of(j2, planning.PRINT)).input_qty  # type: ignore[union-attr, arg-type]
    assert mp.use_count == sheets1 + sheets2  # 누적


# ---- 5. 박스 + 속지 같은 판, 접착 시 결합


def test_s05_insert_same_sheet_combined_at_gluing(db: Session) -> None:
    w = b.world(db)
    insert = b.product(
        w, "5-속지", category="I", sheet_item=w.paper, blank=(200, 250),
        steps=[("OP00", None, None), ("OP01", None, None), ("OP05", None, None),
               ("OP06", None, None)],
    )  # fmt: skip
    box = b.product(w, "5-박스 (접착 결합)", steps=b.OFFSET_STEPS, sheet_item=w.paper)
    b.component(w, box, insert, "1", "OP07")
    b.confirm(w, insert, box)
    lay = b.layout(w, [(box, 2), (insert, 2)], sheet_item=w.paper)
    b.design(w, box)
    b.design(w, insert)
    o = b.order(w, [(box, 1000, 500)], layout_of={box.id: lay})
    child = next(ln for ln in o.lines if ln.demand_kind == "bom")
    assert child.item_id == insert.id and child.supply == "same_sheet" and child.qty == 1000
    (job,) = b.jobs_of(w, o)
    assert {ji.item_id for ji in job.items} == {box.id, insert.id}

    finish_job(db, job)
    box_p, ins_p = _piece(db, job, box), _piece(db, job, insert)
    glue = next(wo for wo in job.work_orders if wo.piece_lot_id == box_p.id
                and wo.process_code == "OP07")  # fmt: skip
    res = mes.result_of(db, glue)
    assert res is not None
    used = _usages(db, res, insert)
    assert used and sum(u.qty for u in used) == res.input_qty  # 박스 1개당 속지 1장 차감
    lot = db.get(StockLot, used[0].stock_lot_id)
    assert lot is not None and lot.lot_no == ins_p.code  # Lot 추적: 같은 Job 속지 Lot
    cost = costing.job_cost(db, job)
    ib = next(i for i in cost.items if i.ji.item_id == box.id)
    ii = next(i for i in cost.items if i.ji.item_id == insert.id)
    # 같은 판 속지는 배부 0, 공동원가는 모두 박스에 (변경 검토 2.6). 속지 Lot 단가도 0원
    assert ii.allocated == 0 and ib.allocated == cost.common_total
    assert ib.by_element.get("component", D(0)) == 0


# ---- 6 + 22. 조립 결합, 후가공 2개 외주 (데모 제품)


def test_s06_s22_assembly_and_two_finishing_outsources(db: Session) -> None:
    w = b.world(db)
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    insert = db.scalar(select(Item).where(Item.code == "I001050005100"))
    assert box is not None and insert is not None and box.base_layout_id
    lay = db.get(Layout, box.base_layout_id)
    assert lay is not None
    if lay.status != "confirmed":
        md.confirm_layout(db, lay)
    b.confirm(w, insert, box)
    mt = _asset(w, "MT-S22", "MT", lay, "SILVER")  # 은박판
    b.design(w, box)
    b.design(w, insert)
    o = b.order(w, [(box, 1000, 1500)])
    (job,) = b.jobs_of(w, o)
    assert "PP04" not in {t.task_code for t in job.prep_tasks}  # 박판 있음

    # OP03 두 줄 → 순번 작업지시 -040, -050, 외주 발주 2건 (외주처 각각)
    op03 = [wo for wo in job.work_orders if wo.process_code == "OP03"]
    assert [wo.code[-4:] for wo in op03] == ["-040", "-050"]
    assert [wo.detail.code for wo in op03] == ["SILK", "SILVER"]  # type: ignore[union-attr]
    oss = [mes.os_of(db, wo) for wo in op03]
    assert all(oss) and len({x.partner_id for x in oss}) == 2  # type: ignore[union-attr]

    finish_job(db, job)
    # 은박 실적 → 박판 사용횟수 (실크는 해당 없음)
    silver = mes.result_of(db, op03[1])
    assert silver is not None and mt.use_count == silver.input_qty
    # 줄별 외주비·로스: 실크·은박 외주비가 작업지시별 원가 줄로, 불량은 작업지시별 실적으로
    cost = costing.job_cost(db, job)
    out_by_wo = {c.wo.id: c.amount for c in cost.common if c.element == "outsource" and c.wo}
    assert out_by_wo[op03[0].id] > 0 and out_by_wo[op03[1].id] > 0
    assert len(out_by_wo) == 3  # 코팅·실크·은박
    silk = mes.result_of(db, op03[0])
    assert silk is not None and silk.defect_qty > 0 and silver.defect_qty > 0
    assert silver.input_qty == silk.good_qty  # 실크 양품이 은박으로 이동
    # OP07은 박스만, OP10에서 속지 투입
    box_p = _piece(db, job, box)
    ins_p = _piece(db, job, insert)
    assert not [wo for wo in job.work_orders if wo.piece_lot_id == ins_p.id
                and wo.process_code == "OP07"]  # fmt: skip
    asm = next(wo for wo in job.work_orders if wo.piece_lot_id == box_p.id
               and wo.process_code == "OP10")  # fmt: skip
    res = mes.result_of(db, asm)
    assert res is not None
    used = _usages(db, res, insert)
    assert sum(u.qty for u in used) == res.input_qty * 2  # 세트당 속지 2장


# ---- 7. 속지 구매 후 조립


def test_s07_bought_insert_assembly(db: Session) -> None:
    w = b.world(db)
    insert = md.create_item(
        db, "I",
        {"customer_id": w.cust.id, "name": "7-구매 속지", "procurement": "buy",
         "blank_length": 200, "blank_width": 250, "print_method": "none"},
        allow_duplicate=True,
    )  # fmt: skip
    db.add(MaterialPrice(item_id=insert.id, partner_id=w.partner("V0004").id, price_unit="EA",
                         unit_price=D(35)))  # fmt: skip
    steps = [*b.OFFSET_STEPS[:-1], ("OP10", None, None), ("OP08", None, None)]
    box = b.product(w, "7-박스 (구매 속지 조립)", steps=steps, sheet_item=w.paper)
    b.component(w, box, insert, "2", "OP10")
    b.confirm(w, insert, box)
    lay = b.layout(w, [(box, 2)], sheet_item=w.paper)
    b.design(w, box)
    o = b.order(w, [(box, 1000, 800)], layout_of={box.id: lay})
    child = next(ln for ln in o.lines if ln.demand_kind == "bom")
    assert child.supply == "buy"
    (job,) = b.jobs_of(w, o)
    req = next(r for r in db.scalars(select(Requirement).where(Requirement.order_id == o.id))
               if r.item_id == insert.id)  # fmt: skip
    assert req.action == "purchase" and req.net_qty == 2000 and req.po_line_id

    # 속지 발주 → 공급사 확약 → 입고 검사: 2,100장 왔는데 100장 불합격 → 합격분만 Lot (G1)
    po_line = db.get(PurchaseOrderLine, req.po_line_id)
    assert po_line is not None
    po = db.get(PurchaseOrder, po_line.po_id)
    assert po is not None
    mat.send_po(db, po)
    mat.accept(db, po, po_line, [(po_line.qty, clock.today())], mat.Actor(user_id=None))
    d = po_line.deliveries[0]
    assert mat.find_delivery(db, mat.delivery_code(db, d).lower()) is d  # 납품 라벨 스캔
    assert mat.find_delivery(db, "PO-없음") is None
    came = po_line.qty + 100
    with pytest.raises(BusinessError, match="불합격 사유"):
        mat.receive(db, d, came, None, reject_qty=D(100))
    with pytest.raises(BusinessError, match="합격 수량이 없어요"):
        mat.receive(db, d, came, None, reject_qty=came, reject_reason="인쇄 번짐")
    before = _notes(db, "po.inspect_reject")
    lot = mat.receive(db, d, came, None, reject_qty=D(100), reject_reason="인쇄 번짐")
    assert lot.unit_cost == 35 and lot.qty == po_line.qty
    assert d.received_qty == po_line.qty and d.reject_qty == 100 and d.reject_reason == "인쇄 번짐"
    assert po_line.status == "done"
    assert _notes(db, "po.inspect_reject") > before  # 구매 담당 알림
    finish_job(db, job)  # 원지 발주·입고 → 생산
    box_p = _piece(db, job, box)
    asm = next(wo for wo in job.work_orders if wo.piece_lot_id == box_p.id
               and wo.process_code == "OP10")  # fmt: skip
    res = mes.result_of(db, asm)
    assert res is not None and res.input_qty > 0
    cost = costing.job_cost(db, job)
    ib = cost.items[0]
    # 구성품 원가 = 매입 단가 × 투입 (속지 2장 × 35원)
    assert ib.by_element["component"] == res.input_qty * 2 * 35


# ---- 8. 속지 별도 생산 후 조립 (속지 단독 Job, 충당 순서)


def _insert_stock(db: Session, item: Item, qty: int, no: str) -> None:
    db.add(StockLot(lot_no=no, item_id=item.id, qty=D(qty), received_on=clock.today()))
    db.flush()


def test_s08_separately_made_insert(db: Session) -> None:
    w = b.world(db)
    insert = b.product(w, "8-별도 속지", category="I", steps=b.OFFSET_STEPS[:4],
                       sheet_item=w.paper, blank=(200, 250))  # fmt: skip
    steps = [*b.OFFSET_STEPS[:-1], ("OP10", None, None), ("OP08", None, None)]
    box = b.product(w, "8-박스 (별도 속지 조립)", steps=steps, sheet_item=w.paper)
    md.add_component(db, box, {"child_item_id": insert.id, "qty": D(2),
                               "input_process_code": "OP10", "supply": "make"})  # fmt: skip
    b.confirm(w, insert, box)
    lay_box = b.layout(w, [(box, 2)], sheet_item=w.paper)
    b.layout(w, [(insert, 4)], sheet_item=w.paper, name="속지 합판")
    b.design(w, box)
    b.design(w, insert)
    _insert_stock(db, insert, 500, "S08-LOT-1")

    # ① 재고 500 먼저 충당 → 남은 1,500만 속지 단독 Job
    o = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay_box})
    child = next(ln for ln in o.lines if ln.demand_kind == "bom")
    assert child.supply == "make" and child.qty == 2000
    jobs = b.jobs_of(w, o)
    assert len(jobs) == 2
    ins_job = next(j for j in jobs if j.items[0].item_id == insert.id)
    assert [ji.item_id for ji in ins_job.items] == [insert.id]  # 박스와 섞지 않은 단독 Job
    assert ins_job.items[0].required_qty == 1500
    req = db.scalar(select(Requirement).where(Requirement.order_id == o.id,
                                              Requirement.item_id == insert.id))  # fmt: skip
    assert req is not None and req.action == "make" and req.job_id == ins_job.id
    assert req.allocated_qty == 500 and req.net_qty == 1500
    assert req.note == f"별도 Job {ins_job.code}"
    assert mat.available(db, insert.id) == 0  # 충당한 재고는 다른 수주가 못 쓴다
    chk = sales.check_order(db, o, o.lines)  # 다시 검증해도 자기 충당분은 재고로 본다
    assert chk.stock_cover[child.id] == 500
    assert any("재고 500EA 먼저 충당" in n for jp in chk.jobs for n in jp.notes)

    # ② 재고가 넉넉하면 속지 Job을 만들지 않고 재고로 모두 충당
    _insert_stock(db, insert, 3000, "S08-LOT-2")
    o2 = b.order(w, [(box, 500, 900)], layout_of={box.id: lay_box})
    (j2,) = b.jobs_of(w, o2)
    assert [ji.item_id for ji in j2.items] == [box.id]
    req2 = db.scalar(select(Requirement).where(Requirement.order_id == o2.id,
                                               Requirement.item_id == insert.id))  # fmt: skip
    assert req2 is not None and req2.action == "stock" and req2.allocated_qty == 1000
    assert mat.available(db, insert.id) == 2000


# ---- 10. 재주문 (디자인·합판 구성 동일)


def test_s10_reorder_same_layout_and_design(db: Session) -> None:
    w = b.world(db)
    _, j1 = _offset_job(w, "10-재주문 박스")
    finish_job(db, j1)  # PP02 완료
    box = j1.items[0].item
    first_design = j1.items[0].design_id
    o2 = b.order(w, [(box, 3000, 120)], layout_of={box.id: j1.layout})
    line = o2.lines[0]
    assert line.design_id == first_design  # 기존 컨펌 디자인 자동 선택, 재컨펌 없음
    (j2,) = b.jobs_of(w, o2)
    assert "PP02" not in {t.task_code for t in j2.prep_tasks}  # 판배열 생략
    assert planning.wo_of(j2, planning.PLATE) is not None  # OP00 소부는 다시
    chk = sales.check_order(db, o2, o2.lines)
    assert any("판배열 재사용" in n for jp in chk.jobs for n in jp.notes)


# ---- 10-2. 라인별 생산 확정 (변경 검토 3.1·3.2): 합판 구성이 늦은 라인은 나중에 내려간다


def test_s10b_lines_released_separately(db: Session) -> None:
    w = b.world(db)
    box_a = b.product(w, "10b-가", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(300, 350))
    box_b = b.product(w, "10b-나", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(300, 350))
    b.confirm(w, box_a, box_b)
    lay_a = b.layout(w, [(box_a, 4)], sheet_item=w.paper, name="10b-가")
    b.design(w, box_a)
    b.design(w, box_b)
    o = b.order(w, [(box_a, 1000, 100), (box_b, 1000, 100)], layout_of={box_a.id: lay_a},
                confirm_now=False)  # fmt: skip
    line_a, line_b = o.lines
    assert line_b.layout_id is None
    assert sales.confirm_order(db, o) == [line_a]  # 가는 기다릴 것이 없어 납기까지
    assert sales.line_tags(o, line_b) == ["due", "die"]

    r = release.run(db, order=o)
    assert (r.released, r.waiting) == (1, 1)
    (j1,) = b.jobs_of(w, o)
    assert line_a.released_at and line_b.released_at is None

    lay_b = b.layout(w, [(box_b, 4)], sheet_item=w.paper, name="10b-나")  # 목형실 확정
    sales.update_order_line(db, o, line_b, {"layout_id": lay_b.id})  # 생산 확정 전이라 고친다
    assert sales.line_tags(o, line_b) == ["due"]
    sales.confirm_due(db, o, line_b)
    assert release.run(db).released == 1
    j1b, j2 = b.jobs_of(w, o)
    assert j1b is j1 and j2.layout_id == lay_b.id and j1.code != j2.code


# ---- 14. 소부 외주(출력소) + 사내 인쇄


def test_s14_outsourced_plate_due_follows_print_plan(db: Session) -> None:
    w = b.world(db)
    steps: list[b.Step] = [("OP00", None, "V0002"), *b.OFFSET_STEPS[1:]]
    box = b.product(w, "14-출력소 소부", steps=steps, sheet_item=w.paper, blank=(300, 350))
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper)
    b.design(w, box)
    o = b.order(w, [(box, 2000, 120)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    plate = next(wo for wo in job.work_orders if wo.process_code == "OP00")
    assert plate.is_outsourced
    os = mes.os_of(db, plate)
    assert os is not None and os.required_date == job.due_date  # 편성 전: 납기 기준
    with pytest.raises(BusinessError, match="판배열"):  # 외주 소부 관문: 판배열 완료 (v1.4 3.9)
        mes.send_os(db, os)
    printing = _plan_ready(db, job)
    mes.send_os(db, os)
    them = mes.Actor(user_id=None, partner_id=os.partner_id, method="portal")
    mes.os_reply(db, os, them, "accept", start=clock.today(), finish=clock.today())

    p02 = db.scalar(select(Equipment).where(Equipment.code == "P02"))
    assert p02 is not None
    day = clock.today() + timedelta(days=5)
    msgs = _put(db, printing, p02.id, day)
    assert os.required_date == day - timedelta(days=1)  # 출력소 납기 = 인쇄 예정일 − 여유
    assert any("납기" in m for m in msgs)
    assert _notes(db, "os.due_change") == 1
    _put(db, printing, p02.id, day + timedelta(days=2))  # 인쇄 계획 변경
    assert os.required_date == day + timedelta(days=1)
    _put(db, printing, None, day + timedelta(days=2))  # 같은 날 기계만 바꾸면 납기 그대로
    assert _notes(db, "os.due_change") == 2

    # 출력소가 포털에서 소부 실적 → 사내 인쇄
    plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == printing.id))
    assert plan is not None
    plan.status, plan.confirmed_at = "confirmed", clock.now()
    for ln in db.scalars(select(PurchaseOrderLine).where(PurchaseOrderLine.job_id == job.id)):
        ln.status = "confirmed"
    mes.record_result(db, plate, them, input_qty=D(4), good_qty=D(4))
    assert os.status == "done"
    _receive_materials(db, job)  # 원지 입고
    mes.record_result(db, printing, ME, input_qty=D(500), good_qty=D(500))
    cost = costing.job_cost(db, job)
    assert any(c.wo is plate and c.element == "outsource" for c in cost.common)


# ---- 21. 수주 후 디자인 변경 (소부 전 / 소부 후)


def _new_version(db: Session, item) -> None:
    cur = db.scalars(select(Design).where(Design.item_id == item.id).order_by(Design.id)).all()[-1]
    sales.new_design_version(db, cur, "로고 변경")


def _reconfirm(db: Session, item) -> None:
    new = db.scalars(select(Design).where(Design.item_id == item.id).order_by(Design.id)).all()[-1]
    sales.send_proof(db, new)
    sales.reply_proof(db, new, "confirmed", replied_by="고객 담당")


def test_s21_design_change_before_plate(db: Session) -> None:
    w = b.world(db)
    o, job = _offset_job(w, "21-소부 전 변경")
    p02 = db.scalar(select(Equipment).where(Equipment.code == "P02"))
    assert p02 is not None
    printing = _plan_ready(db, job)
    _put(db, printing, p02.id, clock.today() + timedelta(days=3))
    first_design = o.lines[0].design_id

    # 소부 전 변경 (v1.4 3.6 7.8): Job 보류·편성 해제 없이 새 버전으로 바꾸고 판배열만 다시
    _new_version(db, job.items[0].item)
    assert job.status != "hold" and not o.lines[0].on_hold
    assert o.lines[0].design_id != first_design  # 새 버전으로 교체
    assert job.items[0].design_id == o.lines[0].design_id
    plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == printing.id))
    assert plan is not None and plan.status == "planned"  # 가편성으로 남는다
    pp02 = next(t for t in job.prep_tasks if t.task_code == "PP02")
    assert pp02.status == "open"  # 판배열 재작업
    with pytest.raises(BusinessError, match="디자인 컨펌 대기"):
        prod.set_prep_status(db, pp02, "done", "시나리오")  # 판배열은 컨펌 뒤
    _put(db, printing, p02.id, clock.today() + timedelta(days=1))  # 작성은 된다
    n, skipped = planning.confirm(db)
    assert n == 0 and any("디자인 컨펌 대기" in s for s in skipped)

    _reconfirm(db, job.items[0].item)
    assert planning.design_gate(job) is None
    _plan_ready(db, job)  # 판배열 재작업 완료
    n, _ = planning.confirm(db)
    assert n == 1


def test_s21_design_change_after_plate_scraps_and_replates(db: Session) -> None:
    w = b.world(db)
    _, job = _offset_job(w, "21-소부 후 변경")
    p02 = db.scalar(select(Equipment).where(Equipment.code == "P02"))
    assert p02 is not None
    printing = _plan_ready(db, job)
    day = clock.today() + timedelta(days=3)
    _put(db, printing, p02.id, day)
    plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == printing.id))
    assert plan is not None
    plan.status, plan.confirmed_at = "confirmed", clock.now()
    for ln in db.scalars(select(PurchaseOrderLine).where(PurchaseOrderLine.job_id == job.id)):
        ln.status = "confirmed"
    plate = planning.wo_of(job, planning.PLATE)
    assert plate is not None
    mes.record_result(db, plate, ME, input_qty=D(4), good_qty=D(4))

    _new_version(db, job.items[0].item)
    assert plate.status == "waiting" and "판 폐기" in (plate.note or "")
    _reconfirm(db, job.items[0].item)
    _plan_ready(db, job)  # 판배열 재작업 완료
    _put(db, printing, p02.id, day)
    plan = db.scalar(select(WorkPlan).where(WorkPlan.work_order_id == printing.id))
    assert plan is not None
    plan.status, plan.confirmed_at = "confirmed", clock.now()
    mes.record_result(db, plate, ME, input_qty=D(4), good_qty=D(4))  # 재소부
    assert len(costing._results(db, plate)) == 2
    cost = costing.job_cost(db, job)
    assert cost.element_total("loss") > 0  # 버린 첫 판 = 손실 원가
    assert cost.element_total("plate") > 0


# ---- 범위 밖 (보완 단계로 미룬 기능): 결과표에 사유를 남긴다


# ---- 15. 싸바리 외주 직납 (외주사 포털 Split, 직납 인수 증빙)

SABARI: list[b.Step] = [("OP00", None, None), ("OP01", None, None), ("OP09", None, "V0005")]


def _sabari(w: b.World, name: str, steps: list[b.Step]) -> tuple[Item, Layout]:
    box = b.product(w, name, steps=steps, sheet_item=w.paper, sabari=True, blank=(300, 350))
    box.board_spec = "그레이보드 2mm"
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper)
    b.design(w, box)
    return box, lay


def test_s15_sabari_direct_delivery(db: Session) -> None:
    w = b.world(db)
    sab = w.partner("V0005")
    db.add(ProcessRate(process_code="OP09", partner_id=sab.id, unit_code="SHT", base_fee=D(0),
                       unit_price=D(300), min_charge=D(0)))  # fmt: skip
    box, lay = _sabari(w, "15-싸바리박스 (직납)", SABARI)
    o = b.order(w, [(box, 1000, 2500)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    swo = mes.split_wo(job)
    assert swo is not None and swo.process_code == "OP09" and swo.is_outsourced
    os = mes.os_of(db, swo)
    assert os is not None and os.partner_id == sab.id
    them = mes.Actor(user_id=None, partner_id=sab.id, method="portal")
    with pytest.raises(BusinessError, match="Split"):  # 싸바리 입고는 실적이 아니라 Split
        mes.record_result(db, swo, them, input_qty=D(10), good_qty=D(10))

    # 소부 → 인쇄 (사내) → 사급 출고 → 외주사 수령 → 포털 Split (품목별 양품 확정)
    finish_job(db, job)
    res = mes.result_of(db, swo)
    assert res is not None and res.partner_id == sab.id and not res.is_proxy
    assert os.status == "done" and job.status == "split" and job.wip_partner_id is None
    p = _piece(db, job, box)
    assert p.holder_partner_id == sab.id and p.status == "stocked"  # Split 후 공정 없음
    lot = db.scalar(select(StockLot).where(StockLot.lot_no == p.code))
    assert lot is not None and lot.holder_partner_id == sab.id and lot.qty == p.qty
    assert mes.os_stage(db, os) == "deliver"
    assert os in mes.portal_os_today(db, sab.id).to_ship

    # 사내 출하는 외주처 재고를 쓰지 않는다 → 직납만
    with pytest.raises(BusinessError, match="모자라요"):
        shipping.create_shipment(db, o, {o.lines[0].id: D(100)})
    with pytest.raises(NotFoundError):  # 다른 외주사는 못 본다
        shipping.direct_ship(db, w.partner("V0001").id, lot, D(100))
    sh = shipping.direct_ship(db, sab.id, lot, D(1000))
    assert sh.direct_partner_id == sab.id and sh.status == "draft"
    assert all(pk.loaded_at for sl in sh.lines for pk in sl.picks)
    assert shipping.direct_drafts(db, sab.id, [o.lines[0].id]) == [sh]
    with pytest.raises(BusinessError, match="인수 증빙"):  # 증빙 없이 사내에서 확정 불가
        shipping.confirm(db, sh, None)
    with pytest.raises(BusinessError, match="인수자"):
        shipping.confirm_direct(db, sh, sab.id, None, receiver_name=" ")

    # 인수 증빙 → 출하 확정 = 매출, 거래명세서, 출하 담당 알림
    before = _notes(db, "shipment.direct")
    shipping.confirm_direct(db, sh, sab.id, None, receiver_name="고객 물류 김OO")
    assert sh.status == "confirmed" and sh.receiver_name == "고객 물류 김OO"
    assert o.lines[0].status == "shipped" and lot.qty == p.qty - 1000
    assert sh.lines[0].amount == 1000 * 2500 and (sh.lines[0].cost_amount or 0) > 0
    assert _notes(db, "shipment.direct") > before  # 출하 권한자마다
    cost = costing.job_cost(db, job)
    assert cost.element_total("outsource") > 0  # 싸바리 외주비 (Split 전 Job 원가)


def test_s15_sabari_then_inhouse_packing(db: Session) -> None:
    """표준 라우팅(… → OP09 → OP08): 외주처 Split 뒤 개체 Lot을 사내로 보내 포장한다."""
    w = b.world(db)
    sab = w.partner("V0005")
    box, lay = _sabari(w, "15-싸바리박스 (사내 포장)", [*SABARI, ("OP08", None, None)])
    o = b.order(w, [(box, 800, 2500)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    finish_job(db, job)
    p = _piece(db, job, box)
    back = db.scalar(select(LotMove).where(LotMove.piece_lot_id == p.id))
    assert back is not None and back.from_partner_id == sab.id and back.to_kind == "inhouse"
    assert back.status == "received" and p.holder_partner_id is None
    pack = next(wo for wo in job.work_orders if wo.piece_lot_id == p.id)
    assert pack.process_code == "OP08" and pack.status == "done"
    lot = db.scalar(select(StockLot).where(StockLot.lot_no == p.code))
    assert lot is not None and lot.holder_partner_id is None  # 사내 재고 → 일반 출하


# ---- 16. 공급사 → 외주 인쇄소 직납 → 코팅 외주 직송


def test_s16_supplier_to_outsourced_printer(db: Session) -> None:
    w = b.world(db)
    printer, coater = w.partner("V0002"), w.partner("V0001")
    board = b.sheet(w, "S", "16-원단 (시트 재단)", 420, flute="BD")
    steps: list[b.Step] = [("OP01", None, "V0002"), ("OP02", "MATTE", "V0001"),
                           *b.OFFSET_STEPS[2:]]  # fmt: skip
    box = b.product(w, "16-원단 박스 (외주 인쇄)", steps=steps, sheet_item=board)
    b.confirm(w, box)
    lay = b.layout(w, [(box, 2)], sheet_item=board)
    b.design(w, box)
    o = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)

    # 원단 발주: 입고지 = 외주 인쇄소 (자재를 쓰는 첫 공정이 외주 인쇄)
    req = next(r for r in _reqs(db, job) if r.item_id == board.id)
    assert req.po_line_id is not None
    line = db.get(PurchaseOrderLine, req.po_line_id)
    assert line is not None
    po = db.get(PurchaseOrder, line.po_id)
    assert po is not None and po.deliver_partner_id == printer.id
    assert po.ship_to and printer.name in po.ship_to
    mat.send_po(db, po)
    supplier = mat.Actor(user_id=None, partner_id=po.partner_id)
    mat.accept(db, po, line, [(line.qty, clock.today())], supplier)
    d = line.deliveries[0]
    mat.ship_notice(db, po, line, d, supplier, shipped_on=clock.today(), qty=line.qty)
    assert d in mes.portal_os_today(db, printer.id).to_receive_material
    stock_here = StockLot(lot_no="S16-HOME", item_id=board.id, qty=D(500))  # 사내 재고
    db.add(stock_here)
    db.flush()

    # 수령 확인은 외주 인쇄소가 (사내 입고·다른 외주사는 안 됨), 차이는 사유 필수
    with pytest.raises(BusinessError, match="외주처 직납"):
        mat.receive(db, d, line.qty, None)
    with pytest.raises(NotFoundError):
        mat.receive(db, d, line.qty, None, actor=mat.Actor(None, partner_id=coater.id))
    them = mat.Actor(user_id=None, partner_id=printer.id)
    got = line.qty - 10
    with pytest.raises(BusinessError, match="차이 사유"):
        mat.receive(db, d, got, None, actor=them)
    before = _notes(db, "po.receive_diff")
    lot = mat.receive(db, d, got, None, actor=them, diff_reason="파손 10매")
    assert lot.holder_partner_id == printer.id and lot.qty == got
    assert d.diff_reason == "파손 10매" and _notes(db, "po.receive_diff") > before
    assert job.wip_partner_id == printer.id  # 사급 출고 없이 인쇄소에서 바로 작업
    assert not mes.portal_os_today(db, printer.id).to_receive_material

    # 외주 인쇄 실적 → 인쇄소 보관 원단에서 차감 (사내 재고는 그대로) → 코팅 외주로 직송
    p_wo = next(wo for wo in job.work_orders if wo.process_code == "OP01")
    c_wo = next(wo for wo in job.work_orders if wo.process_code == "OP02")
    for t in job.prep_tasks:  # 외주 인쇄 발주 관문: 판배열 완료 (11.4)
        if t.status not in ("done", "skipped"):
            prod.set_prep_status(db, t, "done", "시나리오")
    for wo in (p_wo, c_wo):
        os = mes.os_of(db, wo)
        assert os is not None
        mes.send_os(db, os)
        who = mes.Actor(user_id=None, partner_id=os.partner_id)
        mes.os_reply(db, os, who, "accept", start=clock.today(), finish=clock.today())
    pr = mes.Actor(user_id=None, partner_id=printer.id)
    res, _ = mes.record_result(db, p_wo, pr, input_qty=got, good_qty=got - 5, defect_qty=D(5),
                               defect_reason="print")  # fmt: skip
    used = _usages(db, res, board)
    assert [u.stock_lot_id for u in used] == [lot.id] and lot.qty == 0
    assert stock_here.qty == 500
    mv = mes.ship(db, p_wo, pr)
    assert mv.to_kind == "partner" and mv.to_partner_id == coater.id
    mes.receive_move(db, mv, mes.Actor(user_id=None, partner_id=coater.id), mv.qty, None)
    assert job.wip_partner_id == coater.id
    cost = costing.job_cost(db, job)
    assert cost.element_total("material") == got * 420  # 직납 원단도 발주 단가로
