"""데모 데이터: 설계서 예시(3.2 코드, 4.3 BOM, 4.4 라우팅, 6장 합판 구성, 4.5 로스율).

`uv run goodpackerp seed-demo` 로 넣는다. 고객 0105가 이미 있으면 아무것도 하지 않는다.
판정 회의 뒤 기준이 바뀌면 이 파일의 값만 고친다.
"""

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import numbering
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import (
    Asset,
    Customer,
    Item,
    Location,
    MaterialPrice,
    Partner,
    ProcessDetail,
    ProcessMaterial,
    ProcessRate,
    Warehouse,
)

D = Decimal


def _detail(db: Session, process_code: str, code: str) -> int:
    pid = db.scalar(
        select(ProcessDetail.id).where(
            ProcessDetail.process_code == process_code, ProcessDetail.code == code
        )
    )
    assert pid is not None, f"세부 공정이 없어요: {process_code}/{code}"
    return pid


def seed_demo(db: Session) -> list[str]:
    """넣은 것을 한 줄씩 돌려준다. 이미 있으면 빈 목록."""
    if db.scalar(select(Customer.id).where(Customer.code == "0105")):
        return []
    log: list[str] = []

    # ---- 거래처 (고객 0105는 코드 예시 그대로, 일련을 올려 둔다)
    numbering.ensure_at_least(db, "customer", 105)
    cust = Customer(code="0105", name="데모 화장품", contact_name="김담당")
    db.add(cust)
    partners: dict[str, Partner] = {}
    for code, name, kind in [
        ("V0001", "A코팅", "outsource"),
        ("V0002", "B실크", "outsource"),
        ("V0003", "C박", "outsource"),
        ("V0004", "한국제지", "supply"),
        ("V0005", "D목형", "both"),
    ]:
        partners[code] = Partner(code=code, name=name, kind=kind)
        db.add(partners[code])
    numbering.ensure_at_least(db, "partner", 5)
    db.flush()
    log.append("고객 0105, 협력사 V0001~V0005")

    # ---- 자재 (원지·원단은 규격으로 코드가 정해진다)
    def item(category: str, values: dict[str, Any], code: str | None = None) -> Item:
        it = svc.create_item(db, category, values, code=code, allow_duplicate=True)
        db.flush()
        log.append(f"{it.code} {it.name}")
        return it

    paper = item(
        "P",
        {
            "name": "마닐라 350g 788×1091",
            "paper_type": "MNL",
            "gsm": 350,
            "sheet_length": 788,
            "sheet_width": 1091,
        },
    )
    board = item(
        "S",
        {
            "name": "E골 편면 K01 788×1091",
            "flute": "EF",
            "mix": "K01",
            "sheet_length": 788,
            "sheet_width": 1091,
        },
    )
    ink = item(
        "R", {"name": "오프셋 잉크(먹)", "sub_category": "IK", "base_unit": "KG"}, code="RIK0001"
    )
    glue = item("R", {"name": "접착제", "sub_category": "GL", "base_unit": "KG"}, code="RGL0001")
    plate = item(
        "R", {"name": "CTP 판재", "sub_category": "PL", "base_unit": "PLATE"}, code="RPL0001"
    )
    sticker = item("A", {"name": "봉인 스티커", "sub_category": "ST"}, code="AST0001")

    # ---- 구성품·완제품 (코드 예시 그대로: 일련 0051, 0023)
    common = {"customer_id": cust.id, "print_method": "offset", "front_colors": 4}
    insert = item(
        "I",
        {
            **common,
            "name": "속지",
            "procurement": "make",
            "blank_length": 200,
            "blank_width": 250,
            "base_sheet_item_id": paper.id,
        },
        code="I0105005100",
    )
    box = item(
        "F",
        {
            **common,
            "name": "칼라합지박스 (속지 2장 세트)",
            "structure": "CB",
            "length": 150,
            "width": 100,
            "height": 120,
            "blank_length": 500,
            "blank_width": 600,
            "bundle_qty": 50,
            "pallet_bundles": 40,
            "base_sheet_item_id": paper.id,
            "base_liner_item_id": board.id,
            "legacy_code": "GP-0105-23",
        },
        code="F0105CB002300",
    )

    # ---- BOM (설계서 4.3, 잉크·접착제는 g → kg)
    def bom(parent: Item, child: Item, qty: str, kind: str, process: str) -> None:
        svc.add_bom_line(
            db,
            parent,
            {
                "child_item_id": child.id,
                "qty": D(qty),
                "material_kind": kind,
                "input_process_code": process,
            },
        )

    bom(box, paper, "0.5", "sheet", "OP01")
    bom(box, board, "0.5", "sheet", "OP04")
    bom(box, ink, "0.002", "general", "OP01")
    bom(box, glue, "0.0015", "general", "OP07")
    bom(box, insert, "2", "component", "OP10")
    bom(box, sticker, "1", "general", "OP10")
    bom(insert, paper, "0.25", "sheet", "OP01")
    bom(insert, ink, "0.0005", "general", "OP01")
    db.add(ProcessMaterial(process_code="OP00", item_id=plate.id, qty_per_unit=D(1)))
    log.append("BOM (4.3) + 공정 자재 OP00 ← RPL0001")

    # ---- 라우팅 (4.4 예시 + 합지·조립)
    steps: list[tuple[str, str | None, str | None]] = [
        ("OP00", None, None),
        ("OP01", None, None),
        ("OP02", "MATTE", "V0001"),
        ("OP03", "SILK", "V0002"),
        ("OP03", "SILVER", "V0003"),
        ("OP04", None, None),
        ("OP05", None, None),
        ("OP06", None, None),
        ("OP07", None, None),
        ("OP10", None, None),
        ("OP08", None, None),
    ]
    for i, (proc, detail, partner) in enumerate(steps, start=1):
        svc.add_routing_line(
            db,
            box,
            {
                "seq": i * 10,
                "process_code": proc,
                "process_detail_id": _detail(db, proc, detail) if detail else None,
                "is_outsourced": partner is not None,
                "partner_id": partners[partner].id if partner else None,
            },
        )
    # 같은 판의 속지는 Split 전 공정이 박스와 같아야 한다 (7.3 ④): OP00~OP06은 박스와 같게
    for i, (proc, detail, partner) in enumerate(steps[:8], start=1):
        svc.add_routing_line(
            db,
            insert,
            {
                "seq": i * 10,
                "process_code": proc,
                "process_detail_id": _detail(db, proc, detail) if detail else None,
                "is_outsourced": partner is not None,
                "partner_id": partners[partner].id if partner else None,
            },
        )
    log.append("라우팅: 박스 11줄, 속지 8줄 (Split 전 공정은 박스와 같음)")

    # ---- 공정단가표 (4.5 로스율 예시: OP01 2%, OP02 1%, OP05 1.5%, OP06 0.5%)
    for proc, unit, loss, base, price in [
        ("OP00", "PLATE", None, 0, 15000),
        ("OP01", "SHT", "0.02", 30000, 25),
        ("OP04", "SHT", "0.01", 20000, 30),
        ("OP05", "SHT", "0.015", 20000, 15),
        ("OP06", "SHT", "0.005", 0, 5),
        ("OP07", "EA", "0.005", 10000, 20),
        ("OP10", "EA", None, 0, 10),
        ("OP08", "EA", None, 0, 5),
    ]:
        db.add(
            ProcessRate(
                process_code=proc,
                unit_code=unit,
                base_fee=D(base),
                unit_price=D(price),
                min_charge=D(0),
                std_loss_rate=D(loss) if loss else None,
            )
        )
    # 외주 단가: 코팅·후가공 외주처별 (OP03은 실크·은박 외주처가 다르다, 23.2 #22)
    for proc, detail, partner, price, minimum, loss in [
        ("OP02", "MATTE", "V0001", 40, 50000, D("0.01")),
        ("OP03", "SILK", "V0002", 30, 40000, None),  # 로스율 미정 (예시값 없음)
        ("OP03", "SILVER", "V0003", 55, 60000, None),
    ]:
        db.add(
            ProcessRate(
                process_code=proc,
                process_detail_id=_detail(db, proc, detail),
                partner_id=partners[partner].id,
                unit_code="SHT",
                base_fee=D(0),
                unit_price=D(price),
                min_charge=D(minimum),
                std_loss_rate=loss,
            )
        )
    for mat_item, price in ((paper, 180), (board, 260)):  # 원지·합지 원단 (매당)
        db.add(
            MaterialPrice(
                item_id=mat_item.id,
                partner_id=partners["V0004"].id,
                price_unit="SHT",
                unit_price=D(price),
            )
        )
    log.append("공정단가표 9줄, 자재 단가 2줄 (원지·원단)")

    # ---- 합판 구성 L0105001201 (800×1100, 박스 2UP + 속지 4UP → 90.9%)
    numbering.ensure_at_least(db, "layout", 11, customer="0105")
    lay = svc.create_layout(
        db,
        {
            "customer_id": cust.id,
            "name": "칼라합지박스 + 속지 세트",
            "layout_type": "set",
            "sheet_item_id": paper.id,
            "liner_item_id": board.id,
            "sheet_length": 800,
            "sheet_width": 1100,
        },
    )
    svc.add_layout_line(db, lay, box.id, 2)
    svc.add_layout_line(db, lay, insert.id, 4)
    box.base_layout_id = lay.id
    log.append(f"합판 구성 {lay.code} 사용률 {lay.utilization}")

    # ---- 창고·목형
    wh = Warehouse(code="WH01", name="본사 자재창고", kind="internal")
    db.add(wh)
    db.flush()
    loc = Location(warehouse_id=wh.id, code="A-01", name="목형 선반")
    db.add(loc)
    db.flush()
    numbering.ensure_at_least(db, "asset", 12, kind="MD", customer="0105")
    db.add(
        Asset(
            code="MD01050012",
            kind="MD",
            name="칼라합지박스 목형",
            customer_id=cust.id,
            owner="customer",
            layout_id=lay.id,
            maker_partner_id=partners["V0005"].id,
            location_id=loc.id,
            use_count=0,
            status="active",
        )
    )
    log.append("창고 WH01/A-01, 목형 MD01050012")
    db.flush()
    return log
