"""작업지시 단가 찾기 (12/31, 가이드 1장·3단계): 외주는 외주처 → 사내 → 입력 필요,
사내 원가는 사내 단가 → 확정 견적 단가 → 0원."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core import clock
from app.core.errors import BusinessError
from app.domain.costing import service as costing
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, Partner, ProcessDetail, ProcessRate
from app.domain.mes import service as mes
from app.domain.mes.models import WorkResult
from app.domain.production import pricing
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, WorkOrder
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote, QuoteOption, QuoteOptionBox, QuoteOptionProcess

pytestmark = pytest.mark.db


@pytest.fixture
def job(db: Session) -> Job:
    assert seed_demo(db) and seed_sales_demo(db) and seed_production_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _wo(job: Job, code: str) -> WorkOrder:
    return next(w for w in job.work_orders if w.process_code == code)


def _rate(db: Session, process: str, price: float, **kw: object) -> ProcessRate:
    r = ProcessRate(
        process_code=process, unit_code=str(kw.pop("unit_code", "SHT")), unit_price=D(str(price)),
        base_fee=D(0), min_charge=D(str(kw.pop("min_charge", 0))), **kw,
    )  # fmt: skip
    db.add(r)
    db.flush()
    return r


def _off(db: Session, process: str) -> None:
    for r in db.scalars(select(ProcessRate).where(ProcessRate.process_code == process)):
        r.is_active = False
    db.flush()


def test_find_rate_order(db: Session) -> None:
    """세부 공정 > 맞는 조건 수 > 최근 적용 시작일. 어긋난 조건·미래 단가는 빠진다."""
    assert seed_demo(db)
    _off(db, "OP05")
    today = clock.today()
    ctx = md.RateContext(die_press="hl", material="board", flute="FE", ply="single", up=2)

    def found(c: md.RateContext = ctx, detail: int | None = None) -> D | None:
        r = md.find_rate(db, "OP05", detail, None, c)
        return r.unit_price if r else None

    assert found() is None
    _rate(db, "OP05", 10)
    _rate(db, "OP05", 11, valid_from=today - timedelta(days=1))
    _rate(db, "OP05", 99, valid_from=today + timedelta(days=1))
    assert found() == 11
    _rate(db, "OP05", 20, press="hl")
    _rate(db, "OP05", 30, press="hl", flutes="FB, FE", up_from=2, up_to=4)
    _rate(db, "OP05", 40, press="dg", material="board", ply="single", up_from=1)
    assert found() == 30
    assert found(replace(ctx, up=5)) == 20
    assert found(replace(ctx, die_press="out")) == 11
    detail = db.scalar(select(ProcessDetail).where(ProcessDetail.process_code == "OP05"))
    if detail is None:
        detail = ProcessDetail(process_code="OP05", code="X1", name="시험", sort_order=1)
        db.add(detail)
        db.flush()
    _rate(db, "OP05", 50, process_detail_id=detail.id)
    assert found(detail=detail.id) == 50


def test_outsource_partner_first(db: Session, job: Job) -> None:
    """세부 공정을 비운 외주처 단가도 세부 공정까지 맞는 사내 단가보다 먼저."""
    wo = next(w for w in job.work_orders if w.process_code == "OP02")
    _off(db, "OP02")
    _rate(db, "OP02", 70, process_detail_id=wo.process_detail_id)
    p = pricing.outsource(db, wo, D(1000))
    assert (p.source, p.amount) == ("general", 70000)
    _rate(db, "OP02", 0, partner_id=wo.partner_id, needs_price=True, min_charge=30000)
    assert pricing.outsource(db, wo, D(1000)).source == "general"  # 0원 외주처 줄은 건너뜀
    _rate(db, "OP02", 55, partner_id=wo.partner_id)
    p = pricing.outsource(db, wo, D(1000))
    assert (p.source, p.amount) == ("partner", 55000)
    other = db.scalar(select(Partner).where(Partner.id != wo.partner_id))
    assert other is not None
    _off(db, "OP02")
    _rate(db, "OP02", 5, partner_id=other.id)  # 다른 외주처 단가는 쓰지 않는다
    assert pricing.outsource(db, wo, D(1000)) == pricing.Priced(D(0), D(0), D(1000), None, "none")


def test_open_rate_needs_input(db: Session, job: Job) -> None:
    """0원 줄은 단가 입력 필요(최소 금액은 잡힘). 정액(최소 금액만) 줄은 그대로 쓴다."""
    wo = _wo(job, "OP02")
    _off(db, "OP02")
    r = _rate(db, "OP02", 0, needs_price=True, min_charge=60000)
    p = mes.os_price(db, wo, D(1000))
    assert (p.source, p.amount) == ("none", 60000)
    r.needs_price = False
    assert mes.os_price(db, wo, D(1000)).source == "general"


def _quoted(db: Session, job: Job, process: str, price: int) -> QuoteOptionProcess:
    """이 Job의 발주서 줄을 확정 견적 안에 잇고, 그 공정 단가를 넣는다."""
    ji = job.items[0]
    q = db.scalar(select(Quote))
    assert q is not None
    opt = QuoteOption(quote_id=q.id, name="시험 안", chosen=True)
    db.add(opt)
    db.flush()
    box = QuoteOptionBox(option_id=opt.id, item_id=ji.item_id, up=1)
    p = QuoteOptionProcess(option_id=opt.id, process_code=process, unit_price=D(price))
    db.add_all([box, p])
    db.flush()
    db.expire(opt)
    ji.order_line.option_box_id = box.id
    db.flush()
    return p


def test_inhouse_falls_back_to_quote(db: Session, job: Job) -> None:
    wo = _wo(job, "OP05")
    normal = pricing.inhouse(db, wo, D(3000))
    assert normal.source == "general" and normal.amount > 0
    p = _quoted(db, job, "OP05", 150)
    # 사내 단가가 있으면 견적에서 고친 단가는 쓰지 않는다
    assert pricing.inhouse(db, wo, D(3000)) == normal
    _off(db, "OP05")
    # 단가 줄이 없으면 공정 단위(매)로: 3,000매 × 150원 (개당이 아니다)
    got = pricing.inhouse(db, wo, D(3000))
    assert (got.source, got.amount, got.unit) == ("quote", 450000, "SHT")
    # 0원 줄이면 그 줄의 과금 단위·최소 금액으로
    _rate(db, "OP05", 0, needs_price=True, min_charge=500000)
    got = pricing.inhouse(db, wo, D(3000))
    assert (got.source, got.amount) == ("quote", 500000)
    p.unit_price = None
    db.flush()
    assert pricing.inhouse(db, wo, D(3000)).source == "none"
    # 외주 발주에는 견적 단가를 넣지 않는다
    p.unit_price = D(150)
    assert pricing.outsource(db, wo, D(3000)).source == "none"
    assert pricing.quote_price(db, wo) == 150


def test_unit_conversion_same_for_both(db: Session, job: Job) -> None:
    """매 작업의 EA·㎡·매×도수 단가를 사내 원가도 환산한다 (전에는 매수로만 곱했다)."""
    wo, lay = _wo(job, "OP05"), job.layout
    up = sum(ll.up for ll in lay.lines)
    area = D(lay.sheet_length or 0) * D(lay.sheet_width or 0) / D(1_000_000)
    colors = sum(x or 0 for x in (lay.front_colors, lay.front_spot, lay.back_colors, lay.back_spot))
    for unit, qty in (("EA", 1000 * up), ("M2", 1000 * area), ("SHTC", 1000 * colors)):
        _off(db, "OP05")
        _rate(db, "OP05", 10, unit_code=unit)
        want = (D(10) * qty).quantize(D(1), rounding="ROUND_HALF_UP")
        assert pricing.inhouse(db, wo, D(1000)).amount == want
        assert pricing.outsource(db, wo, D(1000)).amount == want


def test_partial_results_charge_base_once(db: Session, job: Job) -> None:
    """실적을 나눠 넣어도 기본비·최소 금액은 한 번."""
    wo = _wo(job, "OP05")
    _off(db, "OP05")
    _rate(db, "OP05", 10, min_charge=75000)
    for n in (1000, 2000):
        db.add(WorkResult(work_order_id=wo.id, input_qty=D(n), good_qty=D(n)))
    db.flush()
    lines = [ln for ln in costing._wo_lines(db, wo, {}, post=False) if ln.element == "process"]
    assert [ln.amount for ln in lines] == [75000]


def test_unknown_unit_is_rejected(db: Session) -> None:
    assert seed_demo(db)
    with pytest.raises(BusinessError, match="과금 단위"):
        md.check_process_rate(db, {"process_code": "OP05", "unit_code": "KG"})


def test_context_of_plate(db: Session, job: Job) -> None:
    """원지 + 원단 판: 재질·골·조 합·인쇄, 판형은 출력 작업지시를 따른다."""
    ctx = pricing.context(db, job)
    board = db.get(Item, job.layout.liner_item_id)
    assert board is not None
    assert (ctx.material, ctx.flute) == ("board", board.flute)
    assert ctx.ply in ("single", "double") and ctx.printed
    assert ctx.up == sum(ll.up for ll in job.layout.lines)
    plate = _wo(job, "OP00")
    plate.detail = md.plate_detail(db, "dg")
    db.flush()
    assert pricing.context(db, job).press == "dg"
