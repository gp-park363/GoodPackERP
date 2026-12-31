"""견적 박스·견적 안 (12/29 흐름 개편 2단계, 개발 현황 14.7.1): 등록·칼선 의뢰 함께·안 계산·확정."""

from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import dielines
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Customer, Item, Process, ProcessDetail
from app.domain.sales import quote_sheet as qs
from app.domain.sales import service as sales
from app.domain.sales.models import Quote, QuoteOption

pytestmark = pytest.mark.db


def _customer(db: Session) -> Customer:
    c = db.scalar(select(Customer).where(Customer.code == "00105"))
    assert c is not None
    return c


def _paper(db: Session) -> Item:
    it = db.scalar(select(Item).where(Item.code == "PSCB350"))
    assert it is not None
    return it


def _register(db: Session, *, dieline: bool = False) -> Quote:
    seed_demo(db)
    return qs.register_quote(
        db,
        {"customer_id": _customer(db).id, "default_tiers": "1,000 / 3,000"},
        [
            {
                "name": "선물 상자",
                "length": "200",
                "width": "150",
                "height": "80",
                "box_type": "BT01",
                "paper_item_id": "PSCB350",  # 원지 고르기 (코드 또는 id)
                "note": "창문 있음",
            },
            {"name": "속 상자", "length": "100", "width": "80", "height": "40"},
            {"name": ""},  # 빈 줄은 넘긴다
        ],
        dieline={"title": "", "note": "두 박스"} if dieline else None,
    )


def _update(db: Session, q: Quote, opt: QuoteOption, values: dict, **kw) -> None:
    """화면의 저장처럼: 안을 고치고 다시 계산한다."""
    qs.update_option(db, q, opt, values, **kw)
    qs.recalc_quote(db, q)


def _spec(db: Session) -> dict:
    p = _paper(db)
    return {
        "production_type": "paper",
        "sheet_item_id": p.id,
        "sheet_length": 788,
        "sheet_width": 545,
        "print_method": "offset",
        "front_colors": 4,
    }


def test_box_types_in_code_table(db: Session) -> None:
    types = qs.box_types(db)
    assert len(types) == 9
    assert list(types.values())[:2] == ["A형", "B형 - 엇갈린 맞뚜껑"]
    assert "패드" in types.values()


def test_register_quote_with_boxes_and_dieline(db: Session) -> None:
    q = _register(db, dieline=True)
    assert q.status == "draft" and [b.item.name for b in q.boxes] == ["선물 상자", "속 상자"]
    gift = q.boxes[0].item
    assert gift.status == "quote" and gift.code == f"{q.code}-1" and gift.base_layout_id is None
    assert gift.box_type == "BT01" and gift.note == "창문 있음"
    assert q.boxes[0].paper_item_id == _paper(db).id and q.boxes[0].board_item_id is None
    assert gift.height == Decimal(80) and qs.box_type_name(db, gift.box_type) == "B형 - 삼면접착"
    # 칼선 의뢰 함께: 견적 하나 = 칼선 하나, 박스 둘
    ds = dielines.of_quote(db, q.id)
    assert ds is not None and ds.request_id is not None
    assert sorted(b.item_id for b in ds.boxes) == sorted(b.item_id for b in q.boxes)
    assert ds.name == "선물 상자 외 1개"
    with pytest.raises(BusinessError, match="칼선"):
        qs.remove_box(db, q, q.boxes[0])
    with pytest.raises(BusinessError, match="박스 유형"):
        qs.add_box(db, q, {"name": "x", "box_type": "없음"})
    with pytest.raises(BusinessError, match="원단 목록에 없는"):
        qs.add_box(db, q, {"name": "x", "board_item_id": "PSCB350"})  # 원지는 원단 칸에 못 넣음
    # 새 안의 처음 원지/원단 = 박스에서 고른 것, 조합·공정도 (12/30)
    opt = qs.add_option(db, q)
    assert opt.sheet_item_id == _paper(db).id and opt.production_type == "paper"
    _update(db, q, opt, {"sheet_length": 788, "sheet_width": 545})
    assert opt.sheet_price and opt.processes  # 저장하면 기준 단가·사양 공정으로
    with pytest.raises(BusinessError, match="하나 이상"):
        qs.register_quote(db, {"customer_id": _customer(db).id}, [{"name": " "}])


def test_options_calc_copy_and_diff(db: Session) -> None:
    q = _register(db)
    gift, inner = (b.item for b in q.boxes)
    # 안 1: 합판 (선물 2조 + 속 4조)
    a = qs.add_option(db, q)
    assert a.name == "안 1" and [(ob.item_id, ob.up) for ob in a.boxes] == [
        (gift.id, 1),
        (inner.id, 1),
    ]
    _update(db, q, a, _spec(db), boxes=[(gift.id, 2), (inner.id, 4)])
    _update(db, q, a, {}, processes=qs.suggest_processes(db, a))
    assert a.sheet_price > 0  # 원지 기준 단가로 채움
    codes = [p.process_code for p in a.processes]
    assert codes[0] == "OP01" and "OP00" not in codes and "OP07" in codes  # 사양으로 공정 처음 값
    glue = [p for p in a.processes if p.process_code == "OP07"]
    assert sorted(p.item_id for p in glue) == sorted([gift.id, inner.id])  # 분할 뒤 = 박스마다
    assert [ob.allocation_ratio for ob in a.boxes] == [Decimal("0.333333"), Decimal("0.666667")]
    for ob in a.boxes:
        # 합판: 첫 박스가 수량 구간, 다른 박스는 시트 매수 × 조
        n = ob.up // 2
        assert [t.qty for t in ob.tiers] == [1000 * n, 3000 * n]
        assert all(t.unit_price > 0 and t.sheets > 0 for t in ob.tiers)
        assert ob.tiers[0].unit_price >= ob.tiers[1].unit_price  # 많이 만들수록 싸다
    assert any(
        "종이가 같아야" in w for w in qs.option_warnings(db, a)
    )  # 속 상자는 원지를 안 골랐다
    # 운송비 (12/30): 처음 값 = 설정 50,000, 박스마다 배부 비율 몫이 원가에
    assert a.freight == 50000
    assert sum(ob.tiers[0].freight_cost for ob in a.boxes) == 50000
    t0 = a.boxes[0].tiers[0]
    cost0 = t0.total_cost
    _update(db, q, a, {"freight": Decimal(0)})
    assert t0.freight_cost == 0 and t0.total_cost == cost0 - 16667
    _update(db, q, a, {"freight": Decimal(50000)})
    # 공정 단가 (12/30): 넣으면 그 단가, 비우면 공정단가표
    rows = [
        {
            "process_code": p.process_code,
            "process_detail_id": p.process_detail_id,
            "item_id": p.item_id,
            "unit_price": Decimal(999) if p.process_code == "OP01" else None,
        }
        for p in a.processes
    ]
    before_proc = t0.process_cost
    _update(db, q, a, {}, processes=rows)
    printing = next(p for p in a.processes if p.process_code == "OP01")
    assert printing.unit_price == 999
    assert a.boxes[0].tiers[0].process_cost > before_proc
    for r in rows:
        r["unit_price"] = None
    _update(db, q, a, {}, processes=rows)
    assert a.boxes[0].tiers[0].process_cost == before_proc
    # 안 2: 복사 → 독판 둘로 나누지 않고 원지만 바꿈 (다른 칸 표시)
    b = qs.add_option(db, q, copy_from=a)
    assert b.name == "안 2" and [p.process_code for p in b.processes] == codes
    art = Item(code="PTEST300", name="시험 원지 300g", category="P", base_unit=_paper(db).base_unit)
    db.add(art)
    db.flush()
    _update(db, q, b, {"sheet_item_id": art.id})
    assert qs.differs(a, b) == {"sheet_item_id", "sheet_price"}
    # 안 3: 선물 상자 독판 + 코팅 공정 더하기
    c = qs.add_option(db, q, copy_from=a)
    coat = db.scalar(select(ProcessDetail).where(ProcessDetail.process_code == "OP02"))
    rows = [
        {"process_code": p.process_code, "process_detail_id": p.process_detail_id}
        for p in c.processes
        if p.item_id is None
    ] + [{"process_code": "OP02", "process_detail_id": coat.id}]
    rows.append({"process_code": "OP07", "item_id": gift.id})
    _update(db, q, c, {"name": "선물 독판"}, boxes=[(gift.id, 2), (inner.id, 0)], processes=rows)
    assert [ob.item_id for ob in c.boxes] == [gift.id] and c.boxes[0].allocation_ratio == 1
    assert {"boxes", "processes"} <= qs.differs(a, c)
    before = a.boxes[0].tiers[0].unit_price
    # 마진율을 바꾸면 다시 계산
    sales.update_quote(db, q, {"margin_rate": q.margin_rate + Decimal("0.1")})
    qs.recalc_quote(db, q)
    assert a.boxes[0].tiers[0].unit_price > before
    # 조정 단가
    t = a.boxes[0].tiers[0]
    qs.set_tier_price(db, q, t, Decimal(999))
    qs.recalc_option(db, q, a)
    assert qs.tier_price(t) == 999 and t.amount == 999 * t.qty
    with pytest.raises(BusinessError, match="세부 공정"):
        _update(db, q, c, {}, processes=[{"process_code": "OP01", "process_detail_id": coat.id}])
    with pytest.raises(BusinessError, match="없는 공정"):
        _update(db, q, c, {}, processes=[{"process_code": "OP99"}])
    assert db.get(Process, "OP07") is not None
    with pytest.raises(BusinessError, match="운송비"):
        _update(db, q, c, {"freight": Decimal(-1)})


def test_confirm_covers_boxes_once(db: Session) -> None:
    q = _register(db)
    gift, inner = (b.item for b in q.boxes)
    mixed = qs.add_option(db, q)
    _update(db, q, mixed, _spec(db), boxes=[(gift.id, 2), (inner.id, 4)])
    solo_gift = qs.add_option(db, q, copy_from=mixed)
    _update(db, q, solo_gift, {}, boxes=[(gift.id, 2), (inner.id, 0)])
    solo_inner = qs.add_option(db, q, copy_from=mixed)
    _update(db, q, solo_inner, {}, boxes=[(gift.id, 0), (inner.id, 6)])
    # 박스가 두 번 / 빠짐 / 제안 안 함
    with pytest.raises(BusinessError, match="두 안"):
        qs.confirm(
            db, q, {mixed.id: {gift.id: 1000, inner.id: 1000}, solo_gift.id: {gift.id: 1000}}
        )
    with pytest.raises(BusinessError, match="안에 없는 박스"):
        qs.confirm(db, q, {solo_gift.id: {gift.id: 1000}})
    qs.set_excluded(db, q, solo_inner, True)
    with pytest.raises(BusinessError, match="제안 안 함"):
        qs.confirm(db, q, {solo_gift.id: {gift.id: 1000}, solo_inner.id: {inner.id: 1000}})
    qs.set_excluded(db, q, solo_inner, False)
    # 제출 → 확정 (독판 둘, 구간에 없는 수량은 그 수량으로 계산)
    sales.transition_quote(db, q, "send")
    qs.confirm(db, q, {solo_gift.id: {gift.id: 1000}, solo_inner.id: {inner.id: 2000}})
    assert q.status == "confirmed" and solo_gift.chosen and solo_inner.chosen and not mixed.chosen
    g = solo_gift.boxes[0]
    assert g.confirmed_qty == 1000 and g.confirmed_price == qs.tier_price(g.tiers[0])
    i = solo_inner.boxes[0]
    t1, t3 = (qs.tier_price(t) for t in i.tiers)
    assert i.confirmed_qty == 2000 and t3 <= i.confirmed_price <= t1
    assert [ob.item_id for _, ob in qs.confirmed_boxes(q)] == [gift.id, inner.id]
    snap = sales.quote_versions(db, q.id)[0].snapshot
    assert [o["chosen"] for o in snap["options"]] == [False, True, True]
    with pytest.raises(BusinessError, match="작성 상태"):
        _update(db, q, mixed, {"note": "x"})
    # 다시 작성하면 확정이 풀린다
    sales.transition_quote(db, q, "reopen")
    assert q.status == "draft" and not solo_gift.chosen and g.confirmed_price is None
    # 확정 견적도 실주로
    # 합판은 조 수에 맞게 (선물 2조 · 속 4조 → 시트 1,500매 = 3,000 · 6,000)
    with pytest.raises(BusinessError, match="조 수에 맞아야") as e:
        qs.confirm(db, q, {mixed.id: {gift.id: 3000, inner.id: 3000}})
    assert "시트 1,500매면" in str(e.value.hint) and "6,000개" in str(e.value.hint)
    qs.confirm(db, q, {mixed.id: {gift.id: 3000, inner.id: 6000}})
    sales.transition_quote(db, q, "lost", "가격", lost_kind="price")
    assert q.status == "lost" and not gift.is_active


def test_prep_fees_on_option_box(db: Session) -> None:
    q = _register(db)
    gift = q.boxes[0].item
    a = qs.add_option(db, q)
    _update(db, q, a, _spec(db), boxes=[(gift.id, 1)])
    ob = a.boxes[0]
    before = ob.tiers[0].unit_price
    qs.set_box_prep(db, q, ob, [("design", "", Decimal(100000))], "included")
    qs.recalc_quote(db, q)
    assert ob.prep_cost == 100000 and [f.kind for f in ob.prep_fees] == ["design"]
    assert ob.tiers[0].prep_cost == 100000 and ob.tiers[0].unit_price > before
    copy = qs.add_option(db, q, copy_from=a)
    assert copy.boxes[0].prep_cost == 100000 and copy.boxes[0].prep_fees[0].kind == "design"
    with pytest.raises(BusinessError, match="준비비 항목"):
        qs.set_box_prep(db, q, ob, [("nope", "", Decimal(1))])
