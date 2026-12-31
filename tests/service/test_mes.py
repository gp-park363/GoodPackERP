"""M5: 실적 → 외주 직송 → 사내 반입 → Split → 결합 → 포장 (견적부터 이어지는 흐름 검증의 생산 구간).

통합 시나리오 2·5·6·15~18 (개발 계획 M5) 를 서비스 수준에서 확인한다.
"""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Asset, Item, Partner, ProcessRate
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, StockLot
from app.domain.mes import service as mes
from app.domain.mes.models import LotMove, LotUsage, OutsourceOrder, PieceLot
from app.domain.production import planning
from app.domain.production import service as prod
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, WorkOrder
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales.demo import seed_sales_demo

pytestmark = pytest.mark.db

ME = mes.Actor(user_id=None)  # 사내 작업자 (태블릿)


@pytest.fixture
def m5(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    po = db.scalar(select(PurchaseOrder))
    assert po is not None
    for ln in po.lines:  # 원지·원단 확약 → 입고
        mat.accept(db, po, ln, [(ln.qty, clock.today())], mat.Actor(user_id=None))
        mat.receive(db, ln.deliveries[0], ln.qty, None)
    return db


def _job(db: Session) -> Job:
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _wo(job: Job, process: str, nth: int = 0) -> WorkOrder:
    return [w for w in job.work_orders if w.process_code == process and not w.piece_lot_id][nth]


def _partner(db: Session, code: str) -> mes.Actor:
    pid = db.scalar(select(Partner.id).where(Partner.code == code))
    assert pid is not None
    return mes.Actor(user_id=None, partner_id=pid)


def _outsource(db: Session, wo: WorkOrder, code: str, good: int, *, first: bool = False) -> None:
    """외주처 code: (사급 출고면 사내가 보냄) 수령 확인 → 실적 → 다음으로 출고."""
    them = _partner(db, code)
    if first:
        mes.ship(db, wo, ME)
    mv = db.scalar(select(LotMove).where(LotMove.status == "shipped"))
    assert mv is not None and mv.to_partner_id == them.partner_id
    mes.receive_move(db, mv, them, mv.qty, None)
    mes.record_result(
        db, wo, them, input_qty=mv.qty, good_qty=D(good), defect_qty=mv.qty - good,
        defect_reason="coating" if mv.qty > good else None,
    )  # fmt: skip
    mes.ship(db, wo, them)


def test_outsource_orders_created_with_rate(m5: Session) -> None:
    job = _job(m5)
    oss = list(m5.scalars(select(OutsourceOrder).order_by(OutsourceOrder.id)))
    assert [o.partner.code for o in oss] == ["V0001", "V0002", "V0003"]
    coat = oss[0]
    # 외주처 단가가 있으면 생산 확정 때 바로 외주처로 보낸다 (12/17, 영업이 단가 관리)
    assert coat.qty == job.input_sheets and coat.status == "sent"
    assert {o.price_source for o in oss} == {"partner"}
    # 코팅 단가 40원/매, 최소 정산 50,000원 → MAX(0 + 40 × 1,011, 50,000)
    assert coat.unit_price == 40 and coat.amount == 50000


def test_outsource_price_fallback_and_manual(m5: Session) -> None:
    """외주처 단가 없음 → 일반(사내) 공정단가 → 없으면 0, 작성으로 두고 단가를 다시·직접 넣는다."""
    job = _job(m5)
    coat = _wo(job, "OP02")
    os = mes.os_of(m5, coat)
    assert os is not None
    os.status, os.sent_at = "draft", None  # 작성 상태로 되돌려 확인
    for r in m5.scalars(select(ProcessRate).where(ProcessRate.process_code == "OP02")):
        r.is_active = r.partner_id is None  # 외주처 단가를 끈다
    p = mes.apply_price(m5, os)
    assert p.source in ("general", "none") and os.price_source == p.source
    for r in m5.scalars(select(ProcessRate).where(ProcessRate.process_code == "OP02")):
        r.is_active = False
    assert mes.apply_price(m5, os).source == "none" and os.amount == 0
    mes.set_price(m5, os, D(45), D(55000))
    assert os.price_source == "manual" and os.amount == 55000
    # 미래 적용일 단가는 아직 안 쓴다
    later = ProcessRate(
        process_code="OP02", partner_id=os.partner_id, unit_code="SHT", unit_price=D(99),
        valid_from=clock.today() + timedelta(days=3),
    )  # fmt: skip
    m5.add(later)
    m5.flush()
    assert mes.apply_price(m5, os).source == "none"
    later.valid_from = clock.today()
    p = mes.apply_price(m5, os)
    assert p.source == "partner" and os.unit_price == 99 and os.amount == 99 * job.input_sheets


def test_full_flow_to_finished_lot(m5: Session) -> None:
    job = _job(m5)
    for os in m5.scalars(select(OutsourceOrder)):
        if os.status == "draft":  # 외주처 단가가 있으면 이미 자동 발송 (12/17)
            mes.send_os(m5, os)
        them = mes.Actor(user_id=None, partner_id=os.partner_id)
        mes.os_reply(m5, os, them, "accept", start=clock.today(), finish=clock.today())
    # 출력 → 인쇄 (사내)
    _, warn = mes.record_result(m5, _wo(job, "OP00"), ME, input_qty=D(4), good_qty=D(4))
    assert any("하드롱 판재 재고 부족" in w for w in warn)  # 판재 재고 없음 → 경고만
    printing = _wo(job, "OP01")
    mes.record_result(
        m5, printing, ME, input_qty=D(1011), good_qty=D(1000), defect_qty=D(11),
        defect_reason="print",
    )  # fmt: skip
    assert job.status == "running" and job.wip_qty == 1000
    assert "판 폐기" in (_wo(job, "OP00").note or "")
    paper = m5.scalar(select(Item).where(Item.code == "PSCB350"))
    assert paper and mat.on_hand(m5, paper.id) == 0  # 원지 1,011매 투입 차감
    # 다음 공정(합지)은 재공이 외주로 나가기 전엔 순서상 막힌다
    with pytest.raises(BusinessError, match="앞 공정"):
        mes.record_result(m5, _wo(job, "OP04"), ME, input_qty=D(1), good_qty=D(1))
    # 코팅(A) → 실크(B) → 은박(C) 직송 → 사내 반입
    _outsource(m5, _wo(job, "OP02"), "V0001", 995, first=True)
    # 박·형압판(PP04) 입고 전이면 외주 후가공도 실적을 못 넣는다 (12/17)
    foil = next(t for t in job.prep_tasks if t.task_code == "PP04")
    # 은박만 기다리고, 판을 안 쓰는 실크는 기다리지 않는다 (12/31)
    assert planning.prep_unmet(job, _wo(job, "OP03", 0)) == []
    assert planning.prep_unmet(job, _wo(job, "OP03", 1)) == ["박·형압판(PP04) 미준비"]
    prod.set_prep_status(m5, foil, "done", "테스트")
    _outsource(m5, _wo(job, "OP03", 0), "V0002", 990)
    _outsource(m5, _wo(job, "OP03", 1), "V0003", 985)
    back = m5.scalar(select(LotMove).where(LotMove.status == "shipped"))
    assert back is not None and back.to_kind == "inhouse" and job.wip_partner_id is not None
    with pytest.raises(BusinessError, match="차이 사유"):
        mes.receive_move(m5, back, ME, D(980), None)
    mes.receive_move(m5, back, ME, D(980), "운송 중 파손 5매")
    assert job.wip_partner_id is None and job.wip_qty == 980 and back.status == "diff"
    assert mes.diff_moves(m5) == [back]
    assert all(o.status == "done" for o in m5.scalars(select(OutsourceOrder)))
    # 합지 → 톰슨 (목형 사용횟수 누적)
    mes.record_result(m5, _wo(job, "OP04"), ME, input_qty=D(980), good_qty=D(978), defect_qty=D(2),
                      defect_reason="etc")  # fmt: skip
    die = m5.scalar(select(Asset).where(Asset.kind == "MD"))
    before = die.use_count if die else 0
    mes.record_result(m5, _wo(job, "OP05"), ME, input_qty=D(978), good_qty=D(975), defect_qty=D(3),
                      defect_reason="die")  # fmt: skip
    assert die is not None and die.use_count == before + 978
    # 탈지 Split: 박스 2UP, 속지 4UP
    box, ins = sorted(job.items, key=lambda ji: ji.up)
    with pytest.raises(BusinessError, match="차이 사유"):
        mes.split(m5, job, ME, input_sheets=D(975), done_sheets=D(970),
                  rows={box.item_id: (D(1930), D(0)), ins.item_id: (D(3880), D(0))})  # fmt: skip
    pieces = mes.split(
        m5, job, ME, input_sheets=D(975), done_sheets=D(970),
        rows={box.item_id: (D(1930), D(10)), ins.item_id: (D(3870), D(10))},
    )  # fmt: skip
    assert [p.code for p in pieces] == [f"{job.code}-S01", f"{job.code}-S02"]
    assert job.status == "split"
    s_box, s_ins = pieces
    assert s_ins.status == "stocked" and mat.on_hand(m5, ins.item_id) == 3870  # 속지 재고 입고
    piece_wos = [w for w in job.work_orders if w.piece_lot_id == s_box.id]
    # 포장은 공정이 아니다 (12/23): 조립이 마지막 공정 (그 실적에서 포장 정보)
    assert [w.code for w in piece_wos] == [f"{s_box.code}-090", f"{s_box.code}-100"]
    glue, assemble = piece_wos
    mes.record_result(m5, glue, ME, input_qty=D(1930), good_qty=D(1925), defect_qty=D(5),
                      defect_reason="glue")  # fmt: skip
    # 조립: 착수 가능 = MIN(본체 1,925, 속지 3,870 ÷ 2 = 1,935)
    assert mes.startable_qty(m5, assemble) == 1925
    mes.record_result(m5, assemble, ME, input_qty=D(1925), good_qty=D(1925))
    assert mat.on_hand(m5, ins.item_id) == 3870 - 2 * 1925  # 속지 투입 차감
    used = m5.scalars(select(LotUsage).where(LotUsage.item_id == ins.item_id)).all()
    assert any(u.kind == "consume" and u.qty == 3850 for u in used)  # Lot 추적
    fg = m5.scalar(select(StockLot).where(StockLot.lot_no == s_box.code))
    assert fg is not None and fg.qty == 1925 and s_box.status == "done"
    line = next(ji.order_line for ji in job.items if ji.item_id == box.item_id)
    assert line.status == "produced"


def test_outsource_isolation_and_rules(m5: Session) -> None:
    job = _job(m5)
    coat = _wo(job, "OP02")
    os = mes.os_of(m5, coat)
    assert os is not None
    os.status, os.sent_at = "draft", None  # 작성 상태로 되돌려 확인 (단가 있으면 자동 발송)
    with pytest.raises(NotFoundError):
        mes.get_os(m5, os.id, partner_id=os.partner_id)  # 발주 전(작성)은 포털에 없다
    if os.status == "draft":  # 외주처 단가가 있으면 이미 자동 발송 (12/17)
        mes.send_os(m5, os)
    other = _partner(m5, "V0002")
    with pytest.raises(NotFoundError):
        mes.os_reply(m5, os, other, "accept", start=clock.today(), finish=clock.today())
    with pytest.raises(BusinessError, match="사유"):
        mes.os_reply(m5, os, _partner(m5, "V0001"), "reject")
    # 외주 실적은 사내 태블릿에서 못 넣는다 (대리 입력만)
    with pytest.raises(BusinessError):
        mes.record_result(m5, coat, ME, input_qty=D(1), good_qty=D(1))
    assert m5.scalar(select(PieceLot)) is None


def test_portal_today_stages(m5: Session) -> None:
    job = _job(m5)
    mes.record_result(m5, _wo(job, "OP00"), ME, input_qty=D(4), good_qty=D(4))
    mes.record_result(m5, _wo(job, "OP01"), ME, input_qty=D(1011), good_qty=D(1011))
    coat = _wo(job, "OP02")
    os = mes.os_of(m5, coat)
    assert os is not None
    if os.status == "draft":  # 외주처 단가가 있으면 이미 자동 발송 (12/17)
        mes.send_os(m5, os)
    a = _partner(m5, "V0001")
    assert assert_ids(mes.portal_os_today(m5, a.partner_id).to_reply) == [os.id]  # type: ignore[arg-type]
    mes.os_reply(m5, os, a, "accept", start=clock.today(), finish=clock.today())
    mes.ship(m5, coat, ME)  # 사급 출고
    t = mes.portal_os_today(m5, a.partner_id)  # type: ignore[arg-type]
    assert len(t.to_receive) == 1 and t.to_work == []
    mes.receive_move(m5, t.to_receive[0], a, D(1011), None)
    assert assert_ids(mes.portal_os_today(m5, a.partner_id).to_work) == [os.id]  # type: ignore[arg-type]


def assert_ids(rows: list[OutsourceOrder]) -> list[int]:
    return [r.id for r in rows]


def test_input_lot_scan(m5: Session) -> None:
    """투입 Lot 스캔: 스캔한 Lot부터 차감, 없는 Lot·다른 자재 Lot은 막는다 (15.2)."""
    job = _job(m5)
    mes.record_result(m5, _wo(job, "OP00"), ME, input_qty=D(4), good_qty=D(4))
    lay = job.layout
    assert lay.sheet_item_id and lay.liner_item_id
    old = m5.scalar(select(StockLot).where(StockLot.item_id == lay.sheet_item_id))
    assert old is not None
    size = {"sheet_length": lay.sheet_length, "sheet_width": lay.sheet_width}
    lay.liner_length, lay.liner_width = 800, 1100  # 합지 원단은 원지와 규격이 다르다 (12/20)
    liner_size = {"sheet_length": 800, "sheet_width": 1100}
    wrong = StockLot(lot_no="SCAN-L2", item_id=lay.liner_item_id, qty=D(500), **size)
    turned = StockLot(lot_no="SCAN-P3", item_id=lay.sheet_item_id, qty=D(9000),
                      sheet_length=lay.sheet_width, sheet_width=lay.sheet_length)  # fmt: skip
    later = StockLot(lot_no="SCAN-P2", item_id=lay.sheet_item_id, qty=D(500), **size,
                     received_on=clock.today())  # fmt: skip
    liner = StockLot(lot_no="SCAN-L1", item_id=lay.liner_item_id, qty=D(500), **liner_size,
                     received_on=clock.today())  # fmt: skip
    m5.add_all([turned, later, liner, wrong])
    m5.flush()
    printing = _wo(job, "OP01")
    assert [i.id for i in mes.input_items(m5, printing)] == [lay.sheet_item_id]
    assert mes.parse_lot_nos(" scan-p2\nX,Y ") == ["scan-p2", "X", "Y"]
    with pytest.raises(BusinessError, match="찾을 수 없어요"):
        mes.record_result(m5, printing, ME, input_qty=D(600), good_qty=D(600), lot_nos=["NOPE"])
    with pytest.raises(BusinessError, match="투입 자재가 아니에요"):
        mes.record_result(m5, printing, ME, input_qty=D(600), good_qty=D(600),
                          lot_nos=["SCAN-L1"])  # fmt: skip
    with pytest.raises(BusinessError, match="규격이 달라요"):  # 장·폭이 뒤바뀐 Lot = 다른 재고
        mes.record_result(m5, printing, ME, input_qty=D(600), good_qty=D(600),
                          lot_nos=["SCAN-P3"])  # fmt: skip
    assert printing.status != "done"
    before = old.qty
    res, _ = mes.record_result(m5, printing, ME, input_qty=D(600), good_qty=D(600),
                               lot_nos=["scan-p2"])  # fmt: skip
    # 스캔한 Lot 500매를 먼저 다 쓰고, 나머지 100매는 먼저 들어온 Lot에서
    assert later.qty == 0 and old.qty == before - 100
    used = {u.stock_lot_id: u.qty for u in m5.scalars(
        select(LotUsage).where(LotUsage.result_id == res.id))}  # fmt: skip
    assert used == {later.id: 500, old.id: 100} and turned.qty == 9000
    # 합지: 원지는 첫 공정에서 이미 썼고, 합지 원단 Lot만 맞으면 된다
    laminate = _wo(job, "OP04")
    assert [i.id for i in mes.input_items(m5, laminate)] == [lay.liner_item_id]
    # 원단은 원단 규격의 Lot만: 원지 규격의 원단 Lot은 막고, 모자라도 쓰지 않는다
    need = {lay.liner_item_id: D(600)}
    with pytest.raises(BusinessError, match="규격이 달라요"):
        mes.check_scanned(m5, laminate, [wrong], need)
    mes.check_scanned(m5, laminate, [liner], need)
    warnings: list[str] = []
    mes._consume_all(m5, res, need, warnings, [liner])
    assert liner.qty == 0 and wrong.qty == 500
    assert any("800×1100 재고 부족 100" in w for w in warnings)
