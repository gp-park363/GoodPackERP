"""v1.4 3단계: BOM 없는 제품 사양 (생산 타입·구성품·사양 라우팅) + 공정 원료비 (3.1·3.3·3.4)."""

import json
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401  모든 테이블 등록
from app.calc import quote as quote_calc
from app.calc import routing as routing_calc
from app.core.errors import BusinessError
from app.domain.costing import service as costing
from app.domain.costing.demo import finish_job
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, ProcessRate
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

BOX, INSERT = "F001050002300", "I001050005100"
AFTER_SPLIT = {"OP07", "OP10"}


# ================================================================ 순수 계산


def _suggest(steps: str, out: str | None = None, **kw: object) -> list[str]:
    args: dict = {
        "print_method": "offset",
        "coatings": [],
        "finishes": [],
        "assembly": False,
        "component": False,
        "after_split": AFTER_SPLIT,
    } | kw
    got = routing_calc.suggest(steps.split(">"), routing_calc.parse_outsourced(out), **args)
    return [
        s.process_code + (f"·{s.detail}" if s.detail else "") + ("!" if s.outsourced else "")
        for s in got
    ]


PAPER = "OP00>OP01>OP02>OP03>OP05>OP06>OP07>OP08"
PRE = ("OP00", "OP01")  # 세부 공정 기본값이 있는 공정 (판 종류, 인쇄 방식)


def test_suggest_routing_options() -> None:
    assert _suggest(PAPER) == ["OP00", "OP01·OFFSET", "OP05", "OP06", "OP07"]
    assert _suggest(PAPER, coatings=["MATTE"], finishes=["SILK", "GOLD"]) == [
        "OP00", "OP01·OFFSET", "OP02·MATTE", "OP03·SILK", "OP03·GOLD",
        "OP05", "OP06", "OP07",
    ]  # fmt: skip
    assert _suggest(PAPER, print_method="none") == ["OP05", "OP06", "OP07"]
    # 무지만 소부·인쇄를 뺀다 (12/15): 플렉소도 기본은 소부 포함, 필요 없으면 라우팅에서 지운다
    assert _suggest(PAPER, print_method="flexo")[:2] == ["OP00", "OP01·FLEXO"]
    # 조립은 끝에, 포장은 공정이 아니다 (12/23: 예전 표준 순서에 남은 포장도 뺀다)
    assert _suggest(PAPER, assembly=True)[-2:] == ["OP07", "OP10"]
    # Split 뒤 제외
    assert _suggest(PAPER, component=True) == ["OP00", "OP01·OFFSET", "OP05", "OP06"]


def test_suggest_routing_outsourced_print() -> None:
    """원단 타입: 인쇄 외주. 기본 라우팅은 소부부터 (12/15), 외주 표시는 인쇄에."""
    board = _suggest("OP00>OP01>OP05>OP06>OP07>OP08", "OP01")
    assert board == ["OP00", "OP01·OFFSET!", "OP05", "OP06", "OP07"]
    assert routing_calc.parse_outsourced("OP01, op09:V0004") == {"OP01": None, "OP09": "V0004"}


def test_raw_material_cost_in_quote() -> None:
    base = quote_calc.QuoteInput(
        qty=1000,
        up=2,
        yield_=D(1),
        spare_sheets=0,
        sheet_price=D(0),
        allocation_ratio=D("0.5"),
        colors=5,
        sheet_area=D("0.5"),
        plates=5,
        processes=[
            # 인쇄: 가공 매당 10원 + 잉크 매×도수당 2원
            quote_calc.ProcessCost("OP01", D(0), D(10), D(0), "sheet", True, D(2), "sheet_color"),
            # 코팅: 가공 ㎡당 100원 + 코팅제 ㎡당 30원
            quote_calc.ProcessCost("OP02", D(0), D(100), D(0), "m2", True, D(30), "m2"),
            # 접착: EA당 5원 + 접착제 EA당 1원 (Split 뒤 → 배부 없음)
            quote_calc.ProcessCost("OP07", D(0), D(5), D(0), "ea", False, D(1), "ea"),
        ],
    )
    r = quote_calc.estimate(base)
    assert r.sheets == 500
    printing, coating, gluing = r.process_lines
    # 인쇄: 가공 500 × 10 × 0.5 = 2,500, 원료 2 × 500 × 5 × 0.5 = 2,500
    assert (printing.amount, printing.material) == (D(5000), D(2500))
    # 코팅: 250㎡ → 가공 100 × 250 × 0.5 = 12,500, 원료 30 × 250 × 0.5 = 3,750
    assert coating.qty == D(250) and (coating.amount, coating.material) == (D(16250), D(3750))
    assert (gluing.amount, gluing.material) == (D(6000), D(1000))
    assert r.raw_material == D(7250)
    assert r.process == D(27250)


# ================================================================ 서비스


@pytest.fixture
def demo(db: Session) -> Session:
    seed_demo(db)
    return db


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


@pytest.mark.db
def test_production_type_checks_sheets(demo: Session) -> None:
    box = _item(demo, BOX)
    assert box.production_type == "paper_board"
    with pytest.raises(BusinessError, match="원지\\+원단 품목의 합지 원단"):
        md.update_item(demo, box, {"base_liner_item_id": box.base_sheet_item_id})
    with pytest.raises(BusinessError, match="합지 원단을\\(를\\) 쓰지 않아요"):
        md.update_item(demo, box, {"production_type": "paper"})  # 합지 원단이 남아 있다
    with pytest.raises(BusinessError, match="코팅 세부 공정에 없는"):
        md.update_item(demo, box, {"coating": "NOPE"})
    md.update_item(demo, box, {"finishes": "silk,gold, silk"})
    assert box.finishes == "SILK, GOLD"


@pytest.mark.db
def test_sabari_defaults_and_optional_board_spec(demo: Session) -> None:
    box = _item(demo, BOX)
    item = md.create_item(
        demo,
        "F",
        {
            "name": "싸바리 선물함",
            "customer_id": box.customer_id,
            "production_type": "paper",
            "sabari": True,
            "base_sheet_item_id": box.base_sheet_item_id,
        },
        allow_duplicate=True,
    )
    assert item.board_supply == "partner"  # 설정 기본값: 외주사 조달
    assert md.item_tags(item) == ["원지", "싸바리"]
    # 보드 사양은 선택 (12/14): 비어 있어도 미완이 아니다
    assert "싸바리 보드 사양" not in (item.missing_fields or "")
    md.update_item(demo, item, {"board_spec": "2.5mm 회색 보드"})
    assert item.board_spec == "2.5mm 회색 보드"


@pytest.mark.db
def test_generate_routing_from_spec(demo: Session) -> None:
    box, insert = _item(demo, BOX), _item(demo, INSERT)
    with pytest.raises(BusinessError, match="이미 공정"):
        md.generate_routing(demo, box)
    lines = md.generate_routing(demo, box, replace=True)
    codes = [ln.process_code + (f"·{ln.detail.code}" if ln.detail else "") for ln in lines]
    # 원지+원단 템플릿 + 무광 코팅 + 실크·은박 + 구성품 조립(OP10)
    assert codes == [
        "OP00·CTP", "OP01·OFFSET", "OP02·MATTE", "OP03·SILK", "OP03·SILVER",
        "OP04", "OP05", "OP06", "OP07·M1", "OP10",  # 접착 = 기본 단면 (12/18)
    ]  # fmt: skip
    ins = md.generate_routing(demo, insert, replace=True)
    # 박스와 같은 판: 탈지까지 같은 공정 (코팅·후가공·합지)
    assert [ln.process_code for ln in ins] == [
        "OP00", "OP01", "OP02", "OP03", "OP03", "OP04", "OP05", "OP06",
    ]  # fmt: skip

    # 원단 타입: 인쇄 외주, 외주처는 공정단가표에서 못 찾으면 미완 (라우팅 외주처)
    board_sheet = box.base_liner_item_id  # 원단
    md.update_item(
        demo,
        box,
        {
            "production_type": "board",
            "base_liner_item_id": None,
            "base_sheet_item_id": board_sheet,
        },
    )
    lines = md.generate_routing(demo, box, replace=True)
    first = lines[0]
    assert first.process_code == "OP01"  # 원단만은 인쇄부터 (12/15)
    assert first.is_outsourced and first.partner_id is None
    assert "공정 외주처" in (box.missing_fields or "")
    assert box.resin_plate_supply == "company"


@pytest.mark.db
def test_plate_line_defaults_to_plate_type(demo: Session) -> None:
    """공정을 만들 때 소부 세부 공정 기본 = 판 종류 기본값 CTP (12/16, 운영 설정으로 바꾼다)."""
    from app.core import setting
    from app.domain.masterdata.models import RoutingTemplate

    box = _item(demo, BOX)
    md.clear_routing(demo, box)
    tpl = next(t for t in demo.scalars(select(RoutingTemplate)) if "OP00" in t.steps)
    assert tpl is not None
    lines = md.apply_routing_template(demo, box, tpl.code)
    plate = next(ln for ln in lines if ln.process_code == "OP00")
    demo.refresh(plate)
    assert plate.detail is not None and plate.detail.code == "CTP"
    printing = next(ln for ln in lines if ln.process_code == "OP01")
    demo.refresh(printing)  # 인쇄 = 품목 인쇄 방식 (12/17)
    assert printing.detail is not None and printing.detail.code == "OFFSET"
    # 그 밖은 비움. 접착은 세부 공정 「기본」 단면접착 (12/18)
    rest = [ln for ln in lines if ln.process_code not in PRE]
    assert all(ln.process_detail_id is None for ln in rest if ln.process_code != "OP07")
    assert all(ln.detail and ln.detail.code == "M1" for ln in rest if ln.process_code == "OP07")

    md.clear_routing(demo, box)
    setting.set_value(demo, setting.PLATE_TYPE_DEFAULT, "PS")
    ln = md.add_routing_line(demo, box, {"process_code": "OP00", "is_outsourced": False})
    demo.refresh(ln)
    assert ln.detail is not None and ln.detail.code == "PS"


@pytest.mark.db
def test_quote_raw_material_from_rates(demo: Session) -> None:
    seed_sales_demo(demo)
    rate = demo.scalar(
        select(ProcessRate).where(
            ProcessRate.process_code == "OP01", ProcessRate.partner_id.is_(None)
        )
    )
    assert rate is not None
    rate.material_price, rate.material_basis = D(2), "sheet_color"  # 잉크: 매×도수당 2원
    box = _item(demo, BOX)
    q = sales.create_quote(demo, {"customer_id": box.customer_id})
    line = sales.add_quote_line(demo, q, box.id, tiers="1000")
    (t,) = line.tiers
    colors = sales.colors_of(box)
    assert colors == 4
    expected = quote_calc.won(D(2) * t.sheets * colors * line.allocation_ratio)
    assert t.raw_material_cost == expected > 0
    detail = sales.quote_detail(demo, q, line, 1000)
    printing = next(pl for pl in detail.process_lines if pl.label.startswith("OP01"))
    assert printing.material == expected


@pytest.mark.db
def test_actual_cost_has_raw_material(db: Session) -> None:
    assert seed_demo(db)
    seed_sales_demo(db)
    seed_production_demo(db)
    seed_planning_demo(db)
    for code, basis, price in (("OP01", "sheet_color", 2), ("OP07", "ea", 1)):
        r = db.scalar(
            select(ProcessRate).where(
                ProcessRate.process_code == code, ProcessRate.partner_id.is_(None)
            )
        )
        assert r is not None
        r.material_price, r.material_basis = D(price), basis
    job = db.scalar(select(Job))
    assert job is not None
    finish_job(db, job)
    cost = costing.job_cost(db, job)
    raws = [c for c in cost.common if c.label.endswith("원료")]
    assert raws and raws[0].label.startswith("인쇄")
    printed = next(c for c in cost.common if c.label.startswith("인쇄") and " 가공 " in c.label)
    sheets = int(printed.label.split("가공 ")[1].replace(",", "").rstrip("매SHT"))
    assert raws[0].amount == costing.won(D(2) * sheets * 4)  # 매 × 4도 × 2원
    glue = [c for item in cost.items for c in item.lines if c.label.endswith("원료")]
    assert glue  # 접착 (Split 뒤 개체 공정)


# ================================================================ 화면


@pytest.mark.db
def test_component_and_routing_screens(client: TestClient, db: Session) -> None:  # noqa: F811
    box = _item(db, BOX)
    pad = md.create_item(db, "A", {"name": "EVA 패드", "sub_category": "ST"})
    db.flush()
    url = f"/masterdata/items/{box.id}"
    hx = {"HX-Request": "true", "HX-Target": "tab"}
    r = client.post(
        f"{url}/components",
        data={"child_item_id": pad.code, "qty": "1", "input_process_code": "OP08"},
        headers=hx,
    )
    assert r.status_code == 200 and f">{pad.code}</a>" in r.text
    assert json.loads(r.headers["HX-Trigger"])["toast"]["message"] == "구성품을 넣었어요"
    comp = next(c for c in md.components(db, box.id) if c.child_item_id == pad.id)
    assert comp.supply == "buy"
    r = client.post(f"{url}/components/{comp.id}", data={"qty": "3"}, headers=hx)
    assert r.status_code == 200 and comp.qty == 3
    r = client.post(f"{url}/components/{comp.id}/delete", headers=hx)
    assert r.status_code == 200 and f">{pad.code}</a>" not in r.text

    routing = ok(client, f"{url}?tab=routing")
    assert "사양 기준으로 다시 만들기" in routing and "OP02·MATTE" in routing
    r = client.post(f"{url}/routing/generate", data={"replace": "true"}, headers=hx)
    assert r.status_code == 200 and "HX-Trigger" in r.headers
    basic = ok(client, f"{url}?tab=basic")  # 완제품 입력 묶음 (12/14): 원지·원단은 품목으로 고른다
    assert ">판 정보" in basic and ">박스 정보" in basic
    assert box.plate is not None  # 합판·확정 판의 원지·원단은 판 대장 판 사양 탭에서 (12/24)
    spec = ok(client, f"/masterdata/layouts/{box.plate.id}?tab=spec")
    assert 'name="paper_item_id"' in spec and 'name="board_item_id"' in spec
    rates = ok(client, "/masterdata/process-rates")
    assert "원료비 단가" in rates


def test_default_routing_on_save(demo: Session) -> None:
    """완제품 기본 공정 (12/15): 저장 때 라우팅이 없으면 사양으로 만든다. 고친 라우팅은 그대로."""
    box = _item(demo, BOX)
    paper, board = box.base_sheet_item_id, box.base_liner_item_id

    def make(name: str, **values: object) -> list[str]:
        it = md.create_item(
            demo,
            "F",
            {"customer_id": box.customer_id, "name": name, "procurement": "make", **values},
            allow_duplicate=True,
        )
        return [
            ln.process_code + (f"·{ln.detail.code}" if ln.detail else "")
            for ln in md.routing_lines(demo, it.id)
        ]

    printed = {"print_method": "offset", "front_colors": 4}
    # 원지만: 소부·인쇄·톰슨·탈지·접착, 원단만은 인쇄부터 (포장은 공정이 아니다, 12/23)
    # 소부 기본 CTP (12/16), 접착 기본 단면 M1 (12/18)
    base = ["OP00·CTP", "OP01·OFFSET", "OP05", "OP06", "OP07·M1"]
    assert make("원지만", paper_item_id=paper, **printed) == base
    assert make("원단만", board_item_id=board, **printed) == base[1:]  # 원단은 인쇄부터
    # 원지+원단: 합지 포함
    assert make("합지", paper_item_id=paper, board_item_id=board, **printed) == [
        "OP00·CTP", "OP01·OFFSET", "OP04", "OP05", "OP06", "OP07·M1",
    ]  # fmt: skip
    # 무지: 소부·인쇄 빼기
    assert make("무지", paper_item_id=paper, print_method="none") == base[2:]
    # 싸바리: 접착 대신 싸바리
    assert make("싸바리", paper_item_id=paper, sabari=True, **printed) == [
        "OP00·CTP", "OP01·OFFSET", "OP05", "OP06", "OP09",
    ]  # fmt: skip
    # 가공 정보는 고른 순서대로 코팅 → 후가공
    got = make(
        "가공", paper_item_id=paper, coating="SPOT_UV, MATTE", finishes="SILVER, SILK", **printed
    )
    assert got[2:6] == ["OP02·SPOT_UV", "OP02·MATTE", "OP03·SILVER", "OP03·SILK"]

    # 고친 라우팅은 다시 저장해도 덮지 않는다
    it = demo.scalars(select(Item).where(Item.name == "원지만")).one()
    md.delete_routing_line(demo, md.routing_lines(demo, it.id)[-1])
    md.update_item(demo, it, {"coating": "MATTE"}, allow_duplicate=True)
    assert [ln.process_code for ln in md.routing_lines(demo, it.id)] == [
        c.split("·")[0] for c in base[:-1]
    ]
