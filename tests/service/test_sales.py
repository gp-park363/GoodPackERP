"""M2 견적·디자인·고객 발주 서비스 (통합 시나리오 9·10·21 일부)."""

from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401  모든 테이블 등록
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item
from app.domain.sales import release
from app.domain.sales import service as svc
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, Quote, SalesOrder
from tests.service.test_release import ready_specs

pytestmark = pytest.mark.db


@pytest.fixture
def demo(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    assert seed_sales_demo(db) == []  # 두 번 넣지 않는다
    ready_specs(db)  # 생산 확정 조건: 인쇄 사양·칼사이즈 확정 (12/18)
    return db


def _order(db: Session) -> SalesOrder:
    o = db.scalar(select(SalesOrder))
    assert o is not None
    return o


def _design(db: Session, item_code: str) -> Design:
    d = db.scalar(select(Design).join(Item).where(Item.code == item_code))
    assert d is not None
    return d


def test_quote_tiers_and_set_ratio(demo: Session) -> None:
    q = demo.scalar(select(Quote))
    assert q is not None and q.status == "won"  # 데모에서 고객 발주로 전환
    (line,) = q.lines
    assert line.up == 2
    assert line.allocation_ratio == D(1)  # 세트: 박스 75% + 같은 판 속지 25%
    assert [t.qty for t in line.tiers] == [1000, 1900, 3000, 5000]
    prices = [t.unit_price for t in line.tiers]
    assert prices == sorted(prices, reverse=True)  # 고정비(판비·기본비) → 적을수록 비싸다
    t = line.tiers[1]
    assert t.total_cost == t.material_cost + t.plate_cost + t.process_cost + t.component_cost
    assert t.plate_cost == D(4 * 15000)  # 앞면 4도 → 4판 × 15,000 × 배부 100%


def test_quote_edit_reprices(demo: Session) -> None:
    q = svc.create_quote(demo, {"customer_id": demo.scalar(select(Quote.customer_id))})
    box = demo.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    line = svc.add_quote_line(demo, q, box.id, tiers="1000")
    before = line.tiers[0].unit_price
    svc.update_quote(demo, q, {"margin_rate": D("0.5")})
    assert line.tiers[0].unit_price > before
    svc.set_tier_price(demo, q, line.tiers[0], D(999))
    assert line.tiers[0].amount == D(999000)
    svc.transition_quote(demo, q, "send")
    with pytest.raises(BusinessError):
        svc.update_quote(demo, q, {"margin_rate": D("0.1")})  # 제출 뒤에는 못 고친다
    svc.transition_quote(demo, q, "reopen")
    assert q.status == "draft"


def test_unconfirmed_design_blocks_order(demo: Session) -> None:
    """시나리오 9: 미컨펌 디자인 → 1차 확정은 되지만 생산 확정은 기다린다 (변경 검토 3.1)."""
    o = _order(demo)
    kinds = sorted((ln.item.code, ln.demand_kind, ln.supply, int(ln.qty)) for ln in o.lines)
    assert kinds == [
        ("F001050002300", "order", None, 1900),
        ("I001050005100", "bom", "same_sheet", 3800),  # BOM 종속 속지 자동 추가 (2EA × 1,900)
    ]
    chk = svc.check_order(demo, o)
    assert any("I001050005100" in e and "컨펌 완료가 아니에요" in e for e in chk.errors)
    svc.confirm_order(demo, o)
    with pytest.raises(BusinessError, match="디자인 확정 전"):
        svc.confirm_due(demo, o, o.lines[0])
    with pytest.raises(BusinessError, match="디자인 미확정"):
        release.confirm_and_release(demo, o)
    assert {ln.status for ln in o.lines} == {"confirmed"}  # Job 없음

    svc.reply_proof(demo, _design(demo, "I001050005100"), "confirmed", replied_by="김담당")
    chk = svc.check_order(demo, o)
    svc.confirm_due(demo, o, o.lines[0])
    release.run(demo, order=o)
    assert o.status == "confirmed"
    assert {ln.status for ln in o.lines} == {"preparing"}  # M3 훅: Job 생성 → 준비 중
    (job,) = chk.jobs
    assert job.layout.code == "L00105001201"
    assert [it.plan.up for it in job.items] == [2, 4]
    assert job.input_sheets == job.items[0].plan.required_sheets + 1  # 여분 1매
    prep = [code for code, _ in job.prep]
    assert "PP02" not in prep  # 판배열은 목형실 확정 판 구성 그대로 (12/17)
    assert "PP03" not in prep  # 목형 MD000012 보유
    assert "PP04" in prep  # 은박(OP03 SILVER) + 박판 없음
    assert md.open_order_usage(demo, o.lines[0].item_id) == [o.code]


def test_layout_items_must_match_order(demo: Session) -> None:
    """7.3 ②: 판 구성의 속지를 '구매'로 바꾸면 판 구성 품목과 고객 발주가 달라져 확정 불가."""
    o = _order(demo)
    svc.reply_proof(demo, _design(demo, "I001050005100"), "confirmed", replied_by="김담당")
    child = next(ln for ln in o.lines if ln.demand_kind == "bom")
    svc.update_order_line(demo, o, child, {"supply": "buy"})
    chk = svc.check_order(demo, o)
    assert any("고객 발주에 없어요" in e for e in chk.errors)


def test_design_flow_and_change_after_order(demo: Session) -> None:
    """디자인 상태 전이, 고객 발주 후 디자인 변경 → 보류 →
    재컨펌 시 교체 (7.8, 시나리오 21 일부)."""
    d_ins = _design(demo, "I001050005100")
    with pytest.raises(BusinessError):
        svc.reply_proof(demo, d_ins, "confirmed")  # 컨펌자 없으면 안 됨
    svc.reply_proof(demo, d_ins, "confirmed", replied_by="김담당")
    o = _order(demo)
    svc.confirm_order(demo, o)

    d_box = _design(demo, "F001050002300")
    assert d_box.code == "F001050002300-D01-00" and len(d_box.proofs) == 2
    v2 = svc.new_design_version(demo, d_box, "뒷면 바코드 위치 변경")
    assert v2.code == "F001050002300-D01-01"  # 내부 수정: 뒷자리 +1 (변경 검토 2.7)
    assert svc.next_design_ver(demo, v2, "vendor") == (2, 0)  # 업체 새 데이터: 앞자리 +1, 00
    box_line = next(ln for ln in o.lines if ln.demand_kind == "order")
    # 소부 전이면 보류하지 않고 새 버전으로 바꾼다 (v1.4 3.6 7.8). 컨펌 전까지 관문에서 막힌다
    assert not box_line.on_hold and box_line.design_id == v2.id
    assert not svc.design_ready(box_line)

    svc.send_proof(demo, v2)
    svc.reply_proof(demo, v2, "confirmed", replied_by="김담당")
    assert not box_line.on_hold and box_line.design_id == v2.id and svc.design_ready(box_line)
    svc.transition_design(demo, v2, "fix")
    assert v2.status == "fixed"
    with pytest.raises(BusinessError):
        svc.transition_design(demo, v2, "start")


def test_qty_change_after_confirm_warns(demo: Session) -> None:
    from app.domain.production import changes

    svc.reply_proof(demo, _design(demo, "I001050005100"), "confirmed", replied_by="김담당")
    o = _order(demo)
    release.confirm_and_release(demo, o)
    box_line = next(ln for ln in o.lines if ln.demand_kind == "order")
    # 생산 확정 뒤 수량·취소는 생산관리 승인 (12/18): 바로 바꾸면 막힌다 → 요청 → 승인 때 반영
    with pytest.raises(BusinessError, match="생산관리 승인"):
        svc.update_order_line(demo, o, box_line, {"qty": D(2000)})
    with pytest.raises(BusinessError, match="생산관리 승인"):
        svc.cancel_order_line(demo, o, box_line)
    cr = changes.request_qty(demo, o, box_line, D(2000), "고객 추가")
    assert box_line.qty != D(2000) and cr.status == "pending" and "→ 2,000" in cr.summary
    with pytest.raises(BusinessError, match="승인 대기"):
        changes.request_cancel(demo, o, box_line)  # 같은 라인에 대기 중 요청이 있으면
    warnings = changes.approve(demo, cr, "Job 재계산 확인")
    assert cr.status == "approved" and box_line.qty == D(2000)
    assert warnings and "다시 계산" in warnings[0] and cr.result
    child = next(ln for ln in o.lines if ln.demand_kind == "bom")
    assert child.qty == D(4000)  # 속지 = 박스 × 2
    with pytest.raises(BusinessError):
        svc.update_order_line(demo, o, box_line, {"unit_price": D(1)})  # 생산 확정 뒤엔 수량만
    cr2 = changes.request_cancel(demo, o, box_line, "고객 취소")
    with pytest.raises(BusinessError, match="사유"):
        changes.reject(demo, cr2, "")
    changes.reject(demo, cr2, "이미 인쇄 중")
    assert box_line.status != "cancelled" and cr2.status == "rejected"
    cr3 = changes.request_cancel(demo, o, box_line, "고객 취소")
    assert changes.approve(demo, cr3)
    assert {ln.status for ln in o.lines} == {"cancelled"}
    with pytest.raises(BusinessError, match="이미"):
        changes.approve(demo, cr3)


def test_plate_material_gap_warns(demo: Session) -> None:
    """소부 판재가 공정 자재에 없으면 확정 검증 경고 (12/18): 판재 소요가 0으로 넘어가지 않게."""
    from app.domain.masterdata import service as md
    from app.domain.masterdata.models import ProcessMaterial

    o = _order(demo)
    assert not any("판재" in w for w in svc.check_order(demo, o).warnings)
    for pm in demo.scalars(select(ProcessMaterial).where(ProcessMaterial.process_code == "OP00")):
        pm.is_active = False  # 판재 지정을 모두 끔
    demo.flush()
    warns = svc.check_order(demo, o).warnings
    assert any("CTP판의 판재가 공정 자재에 없어" in w for w in warns)
    assert md.plate_material_gap(demo, None) is not None
