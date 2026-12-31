"""기준정보 규칙: 설계서 예시(데모 데이터) 기준."""

from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import service as svc
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import (
    Customer,
    Item,
    Layout,
    Partner,
    ProductComponent,
    RoutingLine,
)

pytestmark = pytest.mark.db


@pytest.fixture
def demo(db: Session) -> Session:
    assert seed_demo(db), "테스트 DB에 데모 데이터가 이미 있어요"
    return db


def item(db: Session, code: str) -> Item:
    found = db.scalar(select(Item).where(Item.code == code))
    assert found is not None
    return found


def customer_id(db: Session) -> int:
    cid = db.scalar(select(Customer.id).where(Customer.code == "00105"))
    assert cid is not None
    return cid


def test_demo_matches_design_examples(demo: Session) -> None:
    lay = demo.scalar(select(Layout).where(Layout.code == "L00105001201"))
    assert lay is not None
    assert lay.sheet_area == Decimal("0.859708") and lay.effective_area == Decimal("0.8")
    assert lay.utilization is not None and round(lay.utilization * 100, 1) == Decimal("93.1")
    # 박스 + 같은 판 속지(부속품): 조 수 배부에서 속지는 0, 박스 100% (변경 검토 2.6)
    assert [ln.allocation_ratio for ln in lay.lines] == [Decimal(1), Decimal(0)]
    assert svc.item_tags(item(demo, "F001050002300")) == ["합지"]
    box = item(demo, "F001050002300")
    assert not box.is_incomplete
    assert svc.finishing_summary(svc.routing_lines(demo, box.id)) == "무광CR / 실크(별색) → 은박"
    assert seed_demo(demo) == []  # 두 번 넣지 않는다


def test_auto_number_continues_after_adopted_code(demo: Session) -> None:
    new = svc.create_item(demo, "F", {"name": "새 박스", "customer_id": customer_id(demo)})
    assert new.code == "F001050002400"  # 이관 코드 00023 다음 (고객 5 + 일련 5 + 리비전 2)
    assert new.procurement == "make"  # 비우면 생산
    ink = svc.create_item(demo, "R", {"name": "청 잉크", "sub_category": "IK", "base_unit": "KG"})
    assert ink.code == "RIK0002"


def test_new_item_is_incomplete_until_required_fields(demo: Session) -> None:
    new = svc.create_item(demo, "F", {"name": "미완 박스", "customer_id": customer_id(demo)})
    assert new.is_incomplete and "박스당 개수" in (new.missing_fields or "")
    assert new.is_active  # 등록하면 바로 사용 (12/21)


def test_code_fields_needed_to_register(demo: Session) -> None:
    with pytest.raises(BusinessError, match="고객사"):
        svc.create_item(demo, "F", {"name": "고객 없음"})


def test_same_spec_paper_is_rejected(demo: Session) -> None:
    with pytest.raises(BusinessError, match="이미 있어요"):
        svc.create_item(
            demo,
            "P",
            {
                "name": "중복",
                "paper_type": "SCB",
                "gsm": 350,
            },
        )
    with pytest.raises(BusinessError, match="장·폭을 넣지 않아요"):  # 규격은 코드가 아니라 재고에
        svc.create_item(
            demo,
            "P",
            {
                "name": "규격 넣은 원지",
                "paper_type": "SCB",
                "gsm": 300,
                "sheet_length": 788,
                "sheet_width": 1091,
            },
        )
    made = svc.create_item(demo, "S", {"name": "A골 원단", "mix": "K01", "flute": "FA"})
    assert made.code == "SK01FA"  # 지종 + 골유형


def test_duplicate_box_warns_unless_allowed(demo: Session) -> None:
    # 고객 + 품목명 + 박스 규격 + 태그가 같으면 중복 경고 (변경 검토 2.2·2.5)
    values = {
        "name": "칼라합지박스 (패드 2장 세트)",
        "customer_id": customer_id(demo),
        "production_type": "paper_board",
        "length": 150,
        "width": 100,
        "height": 120,
    }
    with pytest.raises(svc.DuplicateItemWarning) as e:
        svc.create_item(demo, "F", dict(values))
    assert [d.code for d in e.value.duplicates] == ["F001050002300"]
    assert svc.create_item(demo, "F", dict(values), allow_duplicate=True).code.endswith("00")
    # 태그가 다르면(원지 + 싸바리) 다른 품목. 싸바리는 원지만일 때만 (12/14)
    with pytest.raises(BusinessError, match="싸바리는 원지만"):
        svc.create_item(demo, "F", {**values, "sabari": True, "board_spec": "2mm"})
    sabari = svc.create_item(
        demo, "F", {**values, "production_type": "paper", "sabari": True, "board_spec": "2mm"}
    )
    assert svc.item_tags(sabari) == ["원지", "싸바리"]


def test_adopted_code_must_match_customer(demo: Session) -> None:
    with pytest.raises(BusinessError, match="customer"):
        svc.create_item(
            demo,
            "I",
            {"name": "다른 고객 코드", "customer_id": customer_id(demo)},
            code="I0999000100",
        )


def test_code_locked_fields_cannot_change(demo: Session) -> None:
    with pytest.raises(BusinessError, match="바꿀 수 없어요"):
        svc.update_item(demo, item(demo, "F001050002300"), {"procurement": "buy"})


def test_revision_copies_components_and_routing(demo: Session) -> None:
    box = item(demo, "F001050002300")
    rev = svc.revise_item(demo, box)
    assert rev.code == "F001050002301" and rev.status == "draft"
    count = lambda model, col, id_: len(demo.scalars(select(model).where(col == id_)).all())  # noqa: E731
    assert count(ProductComponent, ProductComponent.parent_item_id, rev.id) == 2
    # 포장은 공정이 아니다 (12/23). 분할 전 공정은 판의 줄이라 리비전이 함께 쓴다 (12/24)
    assert count(RoutingLine, RoutingLine.item_id, rev.id) == 2
    assert len(svc.routing_lines(demo, rev.id)) == 10


def _link(db: Session, parent: Item, child: Item, **extra: object) -> ProductComponent:
    return svc.add_component(
        db,
        parent,
        {"child_item_id": child.id, "qty": Decimal(1), "input_process_code": "OP10", **extra},
    )


def test_components_are_one_level(demo: Session) -> None:
    """v1.4 3.3: 구성품은 한 단계. 구성품의 구성품, 이미 구성품인 제품에 구성품 넣기는 안 된다."""
    box, insert = item(demo, "F001050002300"), item(demo, "I001050005100")
    sub = svc.create_item(demo, "I", {"name": "속지 안 칸막이", "customer_id": customer_id(demo)})
    with pytest.raises(BusinessError, match="한 단계"):
        _link(demo, insert, sub)  # 속지는 이미 박스의 구성품
    pad = svc.create_item(demo, "A", {"name": "EVA 패드", "sub_category": "ST"})
    _link(demo, sub, pad)  # 칸막이에 패드
    with pytest.raises(BusinessError, match="한 단계"):
        _link(demo, box, sub)  # 구성품이 있는 품목은 구성품이 될 수 없다


def test_component_categories_and_supply(demo: Session) -> None:
    box = item(demo, "F001050002300")
    with pytest.raises(BusinessError, match="부속품"):
        _link(demo, box, item(demo, "RIK0001"))  # 잉크는 공정 원료비
    with pytest.raises(BusinessError, match="부속품"):
        _link(demo, box, item(demo, "PSCB350"))  # 원지는 기준 원지 칸
    with pytest.raises(BusinessError, match="이미 구성품"):
        _link(demo, box, item(demo, "I001050005100"))
    pad = svc.create_item(demo, "A", {"name": "EVA 패드", "sub_category": "ST"})
    with pytest.raises(BusinessError, match="구매로만"):
        _link(demo, box, pad, supply="same_sheet")
    comp = _link(demo, box, pad)
    assert comp.supply == "buy"  # 부속품 기본 = 구매
    svc.update_component(demo, comp, {"qty": Decimal(2)})
    assert comp.qty == 2
    svc.delete_component(demo, comp)
    demo.flush()
    assert len(svc.components(demo, box.id)) == 2


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"process_code": "OP02"}, "세부 공정"),
        ({"process_code": "OP09"}, "외주로만"),
    ],
)
def test_routing_rules(demo: Session, values: dict, message: str) -> None:
    with pytest.raises(BusinessError, match=message):
        svc.add_routing_line(demo, item(demo, "I001050005100"), {"seq": 500, **values})


@pytest.mark.parametrize("code", ["OP06", "OP07"])
def test_split_and_pack_can_be_outsourced(demo: Session, code: str) -> None:
    """탈지·접착도 외주 가능 (12/15). 포장은 공정이 아니다 (12/23)."""
    partner = demo.scalar(select(Partner).where(Partner.kind.in_(("outsource", "both"))))
    assert partner is not None
    ln = svc.add_routing_line(
        demo,
        item(demo, "I001050005100"),
        {"seq": 500, "process_code": code, "is_outsourced": True, "partner_id": partner.id},
    )
    assert ln.is_outsourced and ln.partner_id == partner.id


def test_pack_is_not_a_process(demo: Session) -> None:
    """포장은 공정으로 넣지 않는다 (12/23): 마지막 공정 실적에서 포장 정보를 넣는다."""
    with pytest.raises(BusinessError, match="포장은 공정으로"):
        svc.add_routing_line(
            demo, item(demo, "I001050005100"), {"seq": 500, "process_code": "OP08"}
        )


def test_missing_detail_makes_item_incomplete(demo: Session) -> None:
    insert = item(demo, "I001050005100")
    assert not insert.is_incomplete
    for ln in svc.routing_lines(demo, insert.id):
        svc.delete_routing_line(demo, ln)
    assert insert.is_incomplete and insert.missing_fields == "기본 공정"


def test_layout_flow_and_new_version(demo: Session) -> None:
    lay = demo.scalar(select(Layout).where(Layout.code == "L00105001201"))
    assert lay is not None
    svc.confirm_layout(demo, lay)  # 디자인부 확정 (생산 확인 단계 없음, v1.4 3.5)
    with pytest.raises(BusinessError, match="작성 상태"):
        svc.confirm_layout(demo, lay)
    svc.update_layout_line(demo, lay, lay.lines[0], 3)  # 목형 발주 전에는 같은 버전에서 고친다
    assert lay.lines[0].up == 3
    svc.lock_layout(demo, lay, "목형 발주 테스트")
    with pytest.raises(BusinessError, match="잠긴"):
        svc.update_layout_line(demo, lay, lay.lines[0], 2)
    first = lay.lines[0].item_id
    assert lay in svc.locked_layouts_of(demo, first)
    new = svc.new_layout_version(demo, lay)
    assert new.locked_at is None
    assert new.code == "L00105001202" and new.status == "draft"
    assert new.utilization == lay.utilization


def test_layout_rejects_other_customer_item(demo: Session) -> None:
    other = Customer(code="0999", name="다른 고객")
    demo.add(other)
    demo.flush()
    lay = svc.create_layout(
        demo,
        {
            "customer_id": other.id,
            "name": "다른",
            "sheet_length": 800,
            "sheet_width": 1100,
        },
    )
    with pytest.raises(BusinessError, match="같은 고객"):
        svc.add_layout_line(demo, lay, item(demo, "I001050005100").id, 4)
