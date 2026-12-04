"""기준정보 규칙: 설계서 예시(데모 데이터) 기준."""

from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import service as svc
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import BomLine, Customer, Item, Layout, RoutingLine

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
    cid = db.scalar(select(Customer.id).where(Customer.code == "0105"))
    assert cid is not None
    return cid


def test_demo_matches_design_examples(demo: Session) -> None:
    lay = demo.scalar(select(Layout).where(Layout.code == "L0105001201"))
    assert lay is not None
    assert lay.sheet_area == Decimal("0.88") and lay.effective_area == Decimal("0.8")
    assert lay.utilization is not None and round(lay.utilization * 100, 1) == Decimal("90.9")
    assert [ln.allocation_ratio for ln in lay.lines] == [Decimal("0.75"), Decimal("0.25")]
    box = item(demo, "F0105CB002300")
    assert not box.is_incomplete
    assert svc.finishing_summary(svc.routing_lines(demo, box.id)) == "무광 / 실크 → 은박"
    assert seed_demo(demo) == []  # 두 번 넣지 않는다


def test_auto_number_continues_after_adopted_code(demo: Session) -> None:
    new = svc.create_item(
        demo, "F", {"name": "새 박스", "customer_id": customer_id(demo), "structure": "CB"}
    )
    assert new.code == "F0105CB002400"  # 이관 코드 0023 다음
    ink = svc.create_item(demo, "R", {"name": "청 잉크", "sub_category": "IK", "base_unit": "KG"})
    assert ink.code == "RIK0002"


def test_new_item_is_incomplete_until_required_fields(demo: Session) -> None:
    new = svc.create_item(
        demo, "F", {"name": "미완 박스", "customer_id": customer_id(demo), "structure": "A1"}
    )
    assert new.is_incomplete and "결속단위" in (new.missing_fields or "")
    with pytest.raises(BusinessError, match="미완"):
        svc.confirm_item(demo, new)


def test_code_fields_needed_to_register(demo: Session) -> None:
    with pytest.raises(BusinessError, match="지기구조"):
        svc.create_item(demo, "F", {"name": "구조 없음", "customer_id": customer_id(demo)})


def test_same_spec_paper_is_rejected(demo: Session) -> None:
    with pytest.raises(BusinessError, match="이미 있어요"):
        svc.create_item(
            demo,
            "P",
            {
                "name": "중복",
                "paper_type": "MNL",
                "gsm": 350,
                "sheet_length": 788,
                "sheet_width": 1091,
            },
        )


def test_duplicate_box_warns_unless_allowed(demo: Session) -> None:
    values = {
        "name": "같은 치수",
        "customer_id": customer_id(demo),
        "structure": "CB",
        "length": 150,
        "width": 100,
        "height": 120,
    }
    with pytest.raises(svc.DuplicateItemWarning) as e:
        svc.create_item(demo, "F", dict(values))
    assert [d.code for d in e.value.duplicates] == ["F0105CB002300"]
    assert svc.create_item(demo, "F", dict(values), allow_duplicate=True).code.endswith("00")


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
        svc.update_item(demo, item(demo, "F0105CB002300"), {"structure": "A1"})


def test_revision_copies_bom_and_routing(demo: Session) -> None:
    box = item(demo, "F0105CB002300")
    rev = svc.revise_item(demo, box)
    assert rev.code == "F0105CB002301" and rev.status == "draft"
    count = lambda model, col, id_: len(demo.scalars(select(model).where(col == id_)).all())  # noqa: E731
    assert count(BomLine, BomLine.parent_item_id, rev.id) == 6
    assert count(RoutingLine, RoutingLine.item_id, rev.id) == 11


def test_bom_cycle_is_blocked(demo: Session) -> None:
    insert = item(demo, "I0105005100")
    sub = svc.create_item(demo, "I", {"name": "속지 안 칸막이", "customer_id": customer_id(demo)})

    def link(parent: Item, child: Item) -> None:
        svc.add_bom_line(
            demo,
            parent,
            {
                "child_item_id": child.id,
                "qty": Decimal(1),
                "material_kind": "component",
                "input_process_code": "OP10",
            },
        )

    link(insert, sub)
    with pytest.raises(BusinessError, match="순환"):
        link(sub, insert)


def test_bom_material_kind_must_match_category(demo: Session) -> None:
    with pytest.raises(BusinessError, match="시트 자재"):
        svc.add_bom_line(
            demo,
            item(demo, "F0105CB002300"),
            {
                "child_item_id": item(demo, "RIK0001").id,
                "qty": Decimal(1),
                "material_kind": "sheet",
                "input_process_code": "OP01",
            },
        )


def test_multi_level_bom_tree(demo: Session) -> None:
    nodes = svc.flatten(svc.bom_tree(demo, item(demo, "F0105CB002300").id))
    nested = [(n.level, n.line.child.code) for n in nodes if n.level == 2]
    assert nested == [(2, "PMNL35007881091"), (2, "RIK0001")]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"process_code": "OP02"}, "세부 공정"),
        ({"process_code": "OP06", "is_outsourced": True}, "외주로 할 수 없어요"),
        ({"process_code": "OP09"}, "외주로만"),
    ],
)
def test_routing_rules(demo: Session, values: dict, message: str) -> None:
    with pytest.raises(BusinessError, match=message):
        svc.add_routing_line(demo, item(demo, "I0105005100"), {"seq": 500, **values})


def test_missing_detail_makes_item_incomplete(demo: Session) -> None:
    insert = item(demo, "I0105005100")
    assert not insert.is_incomplete
    for ln in svc.routing_lines(demo, insert.id):
        svc.delete_routing_line(demo, ln)
    assert insert.is_incomplete and insert.missing_fields == "기본 라우팅"


def test_layout_flow_and_new_version(demo: Session) -> None:
    lay = demo.scalar(select(Layout).where(Layout.code == "L0105001201"))
    assert lay is not None
    with pytest.raises(BusinessError, match="대기"):
        svc.confirm_layout(demo, lay)
    svc.submit_layout(demo, lay)
    svc.confirm_layout(demo, lay)
    with pytest.raises(BusinessError, match="고칠 수 없어요"):
        svc.update_layout_line(demo, lay, lay.lines[0], 3)
    new = svc.new_layout_version(demo, lay)
    assert new.code == "L0105001202" and new.status == "draft"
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
            "layout_type": "single",
            "sheet_length": 800,
            "sheet_width": 1100,
        },
    )
    with pytest.raises(BusinessError, match="같은 고객"):
        svc.add_layout_line(demo, lay, item(demo, "I0105005100").id, 4)
