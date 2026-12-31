"""데모 데이터: 설계서 예시(3.2 코드, 구성품, 4.4 라우팅, 6장 판 구성, 4.5 로스율).

`uv run goodpackerp seed-demo` 로 넣는다. 고객 00105가 이미 있으면 아무것도 하지 않는다.
판정 회의 뒤 기준이 바뀌면 이 파일의 값만 고친다.

직접 넣은 데이터가 있는 DB에도 더할 수 있다 (12/16): 같은 코드의 자재·창고·판재 설정·사내 공정
단가는 있는 것을 쓰고, 같은 코드에 다른 협력사가 있으면 데모 협력사는 새 코드로 만든다.
"""

from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock, numbering
from app.domain.masterdata import rules, tools
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import (
    Asset,
    CodeValue,
    Customer,
    CustomerAddress,
    CustomerContact,
    Item,
    Layout,
    Location,
    MaterialPrice,
    PalletType,
    Partner,
    ProcessDetail,
    ProcessMaterial,
    ProcessRate,
    SheetPrice,
    ToolingRate,
    Warehouse,
)

D = Decimal


def _inhouse_rate(db: Session, process_code: str, detail_id: int | None) -> bool:
    """사내 공정 단가가 이미 있으면 데모 단가를 더하지 않는다 (같은 조건 두 줄이면 고르기 모호)."""
    return bool(
        db.scalar(
            select(ProcessRate.id).where(
                ProcessRate.process_code == process_code,
                ProcessRate.process_detail_id.is_(None)
                if detail_id is None
                else ProcessRate.process_detail_id == detail_id,
                ProcessRate.partner_id.is_(None),
            )
        )
    )


def _detail(db: Session, process_code: str, code: str) -> int:
    pid = db.scalar(
        select(ProcessDetail.id).where(
            ProcessDetail.process_code == process_code, ProcessDetail.code == code
        )
    )
    assert pid is not None, f"세부 공정이 없어요: {process_code}/{code}"
    return pid


# 데모가 쓰는 코드표 값 (12/26): 코드표를 정리한 DB(골유형 2자리 E0·B0 등)에도 넣을 수 있게,
# 없는 값만 더한다. 있는데 사용 안 함이면 그대로 둔다 (그 DB의 결정)
DEMO_CODES: tuple[tuple[str, str, str], ...] = (
    ("flute", "E0", "E골"),
    ("flute", "B0", "B골"),
    ("mix", "K01", "K.B"),
    ("paper_type", "MNL", "마닐라"),
    ("paper_type", "ART", "아트"),
)


def ensure_codes(db: Session) -> None:
    for type_, code, name in DEMO_CODES:
        if db.get(CodeValue, (type_, code)) is None:
            db.add(CodeValue(type=type_, code=code, name=name, sort_order=900))
    db.flush()


def seed_demo(db: Session) -> list[str]:
    """넣은 것을 한 줄씩 돌려준다. 이미 있으면 빈 목록.
    제품만 비운 뒤(reset-sales --products)에는 고객·협력사·단가는 두고
    제품·판·목형만 다시 넣는다."""
    have_cust = db.scalar(select(Customer).where(Customer.code == "00105"))
    if have_cust is not None and db.scalar(
        select(Item.id).where(Item.customer_id == have_cust.id).limit(1)
    ):
        return []
    fresh = have_cust is None  # 처음 넣기: 고객·단가까지
    log: list[str] = []
    ensure_codes(db)

    # ---- 거래처 (고객 00105는 코드 예시 그대로, 일련을 올려 둔다)
    numbering.ensure_at_least(db, "customer", 105)
    cust = have_cust or Customer(code="00105", name="데모 화장품", closing_day="end")
    db.add(cust)
    db.flush()
    if fresh:
        db.add(CustomerContact(customer_id=cust.id, name="김담당", duty="발주"))
        db.add(CustomerContact(customer_id=cust.id, name="박디자인", duty="디자인·목형"))
        db.add(
            CustomerAddress(
                customer_id=cust.id,
                kind="물류센터",
                address="경기 화성시 데모로 1",
                contact_name="이입고",
                forklift="yes",
                max_truck_ton=5,
                lunch_start="12:00",
                lunch_end="13:00",
                receive_start="09:00",
                receive_end="17:00",
            )
        )
    partners: dict[str, Partner] = {}  # 데모 코드 → 협력사
    numbering.ensure_at_least(db, "partner", 5)
    for code, name, kind in [
        ("V0001", "A코팅", "outsource"),
        ("V0002", "B실크", "outsource"),
        ("V0003", "C박", "outsource"),
        ("V0004", "한국제지", "supply"),
        ("V0005", "D목형", "both"),
    ]:
        have = db.scalar(select(Partner).where(Partner.code == code))
        if have is not None and have.name == name:  # 같은 협력사가 이미 있다
            partners[code] = have
            continue
        real = code if have is None else numbering.next_number(db, "partner")
        partners[code] = Partner(code=real, name=name, kind=kind)
        db.add(partners[code])
        if real != code:
            log.append(f"협력사 {code}가 이미 있어 데모 {name}은(는) {real}")
    db.flush()
    log.append("고객 00105, 협력사 " + ", ".join(f"{p.code} {p.name}" for p in partners.values()))

    # ---- 자재 (원지 코드 = 지종·평량, 원단 코드 = 지종·골유형. 규격은 제품 쪽에)
    def item(category: str, values: dict[str, Any], code: str | None = None) -> Item:
        have = (
            db.scalar(select(Item).where(Item.code == code))
            if code
            else db.scalar(
                select(Item).where(Item.category == category, Item.name == values["name"]).limit(1)
            )
        )
        if have is not None:  # 같은 코드의 자재가 이미 있으면 그대로 쓴다
            log.append(f"{have.code} {have.name} (있는 품목)")
            return have
        it = svc.create_item(db, category, values, code=code, allow_duplicate=True)
        db.flush()
        log.append(f"{it.code} {it.name}")
        return it

    paper = item(
        "P",
        {
            "name": "마닐라 350g",
            "paper_type": "MNL",
            "gsm": 350,
        },
    )
    board = item(
        "S",
        {
            "name": "E골 편면 K01",
            "flute": "E0",
            "mix": "K01",
        },
    )
    # 잉크·접착제는 재고로 쓰지 않고 공정 원료비로 계산한다 (v1.4 3.4). 매입 품목으로만 둔다
    item("R", {"name": "오프셋 잉크(먹)", "sub_category": "IK", "base_unit": "KG"}, code="RIK0001")
    item("R", {"name": "접착제", "sub_category": "GL", "base_unit": "KG"}, code="RGL0001")
    plate = item(
        "R", {"name": "대국전 판재", "sub_category": "PL", "base_unit": "PLATE"}, code="RPL0001"
    )
    hl_plate = item(
        "R", {"name": "하드롱 판재", "sub_category": "PL", "base_unit": "PLATE"}, code="RPL0002"
    )
    sticker = item("A", {"name": "봉인 스티커", "sub_category": "ST"}, code="AST0001")

    # ---- 구성품·완제품 (코드 예시 그대로: 일련 0051, 0023)
    common = {
        "customer_id": cust.id,
        "print_method": "offset",
        "front_colors": 4,
        "sheet_length": 788,  # 원지·원단 규격 (12/20)
        "sheet_width": 1091,
        "liner_length": 788,  # 원단 규격은 원지와 달라도 된다
        "liner_width": 1091,
    }
    insert = item(
        "I",
        {
            **common,
            "name": "패드",
            "procurement": "make",
            "length": 145,  # 박스 안에 들어가는 평판: 고 없음 → 박스 면적 = 장 × 폭 (12/28)
            "width": 95,
            "production_type": "paper_board",  # 박스와 같은 판: 같은 원지·원단 (12/14)
            "coating": "MATTE",  # 같은 판은 탈지까지 공정이 같다 (12/14)
            "finishes": "SILK, SILVER",
            "blank_length": 200,
            "blank_width": 250,
            "base_sheet_item_id": paper.id,
            "base_liner_item_id": board.id,
        },
        code="I001050005100",
    )
    box = item(
        "F",
        {
            **common,
            "name": "칼라합지박스 (패드 2장 세트)",
            "production_type": "paper_board",  # 인쇄면 원지 + 합지 원단
            "coating": "MATTE",
            "finishes": "SILK, SILVER",
            "length": 150,
            "width": 100,
            "height": 120,
            "blank_length": 500,
            "blank_width": 600,
            "bundle_qty": 50,
            "pallet_bundles": 40,
            "base_sheet_item_id": paper.id,
            "base_liner_item_id": board.id,
        },
        code="F001050002300",
    )

    # ---- 구성품 (v1.4 3.3: BOM 대신 한 단계). 원지·원단은 기준 칸, 잉크·접착제는 원료비
    for child, qty, supply in ((insert, "2", "same_sheet"), (sticker, "1", "buy")):
        svc.add_component(
            db,
            box,
            {
                "child_item_id": child.id,
                "qty": D(qty),
                "supply": supply,
                "input_process_code": "OP10",
            },
        )
    # 판형 → 사용 판재 (12/31): 대국전 ← RPL0001, 하드롱 ← RPL0002
    for code, pl in (("DG", plate), ("HL", hl_plate)):
        if db.scalar(
            select(ProcessMaterial.id).where(
                ProcessMaterial.process_code == "OP00",
                ProcessMaterial.process_detail_id == _detail(db, "OP00", code),
            )
        ):
            continue  # 판형별 판재가 이미 있다
        db.add(
            ProcessMaterial(
                process_code="OP00",
                process_detail_id=_detail(db, "OP00", code),
                item_id=pl.id,
                qty_per_unit=D(1),
            )
        )
    log.append("구성품 (속지 2, 스티커 1) + 판재 OP00 대국전 ← RPL0001, 하드롱 ← RPL0002")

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
        ("OP10", None, None),  # 포장은 공정이 아니다 (12/23): 조립 실적에서 포장 정보
    ]
    svc.clear_routing(db, box)  # 기본 라우팅 대신 예시 라우팅 (외주처 포함)
    svc.clear_routing(db, insert)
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
    log.append("공정: 박스 10줄, 속지 8줄 (Split 전 공정은 박스와 같음)")

    if fresh:  # 제품만 다시 넣을 때는 단가가 남아 있다
        # ---- 공정단가표 (4.5 로스율 예시: OP01 2%, OP02 1%, OP05 1.5%, OP06 0.5%)
        for proc, unit, loss, base, price in [
            ("OP01", "SHT", "0.02", 30000, 25),
            ("OP04", "SHT", "0.01", 20000, 30),
            ("OP05", "SHT", "0.015", 20000, 15),
            ("OP06", "SHT", "0.005", 0, 5),
            ("OP07", "EA", "0.005", 10000, 20),  # 단면접착 (기본). 삼면접착은 아래
            ("OP10", "EA", None, 0, 10),
        ]:
            # 인쇄 = 오프셋 (사내 인쇄기, 12/17), 접착 = 단면접착 (12/18)
            detail = {"OP01": "OFFSET", "OP07": "M1"}.get(proc)
            detail = _detail(db, proc, detail) if detail else None
            if _inhouse_rate(db, proc, detail):
                continue
            db.add(
                ProcessRate(
                    process_code=proc,
                    process_detail_id=detail,
                    unit_code=unit,
                    base_fee=D(base),
                    unit_price=D(price),
                    min_charge=D(0),
                    std_loss_rate=D(loss) if loss else None,
                )
            )
        # 판 단가 = 원료비 단가(판), 출력비 = 단위단가 0 (12/31, 가이드 2.1)
        for press, price in (("DG", 9000), ("HL", 20000)):
            if not _inhouse_rate(db, "OP00", _detail(db, "OP00", press)):
                db.add(
                    ProcessRate(
                        process_code="OP00",
                        process_detail_id=_detail(db, "OP00", press),
                        unit_code="PLATE",
                        base_fee=D(0),
                        unit_price=D(0),
                        min_charge=D(0),
                        material_price=D(price),
                        material_basis="plate",
                    )
                )
        # 삼면접착 사내 단가 (12/18): 단면 20원 · 삼면 30원, 기본비·로스율은 같게
        if not _inhouse_rate(db, "OP07", _detail(db, "OP07", "M3")):
            db.add(
                ProcessRate(
                    process_code="OP07",
                    process_detail_id=_detail(db, "OP07", "M3"),
                    unit_code="EA",
                    base_fee=D(10000),
                    unit_price=D(30),
                    min_charge=D(0),
                    std_loss_rate=D("0.005"),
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
        # 금형 단가 (12/17, 예시값): 12/26부터 모두 영업
        for kind, basis, price, minimum in [
            ("die", "area", 250000, 200000),  # 시트 ㎡당
            ("foil", "fixed", 150000, 0),  # 건당
            ("resin", "area_color", 90000, 80000),  # 시트 ㎡ × 도수
        ]:
            db.add(ToolingRate(kind=kind, basis=basis, unit_price=D(price), min_charge=D(minimum)))
        # 부자재 구매 단가 (관리). 접착제는 원료비로 계산해 발주·원가에 영향 없음
        glue = db.scalar(select(Item).where(Item.code == "RGL0001"))
        if glue is not None:
            db.add(
                MaterialPrice(
                    item_id=glue.id,
                    partner_id=partners["V0004"].id,
                    price_unit="KG",
                    unit_price=D(3500),
                )
            )
        # 원지·원단 표준 단가 (12/14): 공급사 × 지종·평량(골)·규격. 규격 비우면 규격 무관
        for pcode, cat, ptype, gsm, mix, flute, size, unit, price in (
            ("V0004", "P", "MNL", 350, None, None, (788, 1091), "SHT", 180),
            ("V0004", "S", None, None, "K01", "E0", (788, 1091), "SHT", 260),
            ("V0005", "P", "MNL", 350, None, None, (788, 1091), "REAM", 95000),  # 매당 190원
            ("V0005", "P", "MNL", 350, None, None, None, "KG", 640),  # 규격 무관 (kg)
            (
                "V0005",
                "S",
                None,
                None,
                "K01",
                "E0",
                None,
                "M2",
                310,
            ),  # 규격 무관 (㎡), 매당 266.5원
        ):
            db.add(
                SheetPrice(
                    partner_id=partners[pcode].id,
                    category=cat,
                    paper_type=ptype,
                    gsm=gsm,
                    mix=mix,
                    flute=flute,
                    sheet_length=size[0] if size else None,
                    sheet_width=size[1] if size else None,
                    price_unit=unit,
                    unit_price=D(price),
                )
            )
        log.append("공정단가표 9줄, 원지·원단 표준 단가 5줄")

    # ---- 판 구성 L00105001201 (788×1091, 박스 2조 + 속지 4조 → 93.1%)
    numbering.ensure_at_least(db, "layout", 11, customer="00105")
    lay = svc.create_layout(
        db,
        {
            "customer_id": cust.id,
            "name": "칼라합지박스 + 속지 세트",
            "sheet_item_id": paper.id,
            "liner_item_id": board.id,
            "sheet_length": 788,
            "sheet_width": 1091,
            "liner_length": 788,
            "liner_width": 1091,
        },
    )
    svc.add_layout_line(db, lay, box.id, 2)
    svc.add_layout_line(db, lay, insert.id, 4)
    # 판 먼저 구조 (12/24): 박스·속지가 이 판의 사양을 함께 쓴다. 칼사이즈는 목형과 1:1 (판에 하나)
    svc.set_base_plate(db, box, lay)
    svc.set_base_plate(db, insert, lay)
    # 시연 처음 값 (목형실 수정 기록 없이)
    lay.blank_length, lay.blank_width = Decimal(800), Decimal(1000)
    svc.recalc_layout(db, lay)
    log.append(f"판 구성 {lay.code} 사용률 {lay.utilization}")

    # ---- 창고·목형
    # 창고 하나에 위치 여러 개 (12/14). 공정 완료 재고 창고는 MES가 처음 쓸 때 만든다
    locs: dict[str, Location] = {}
    for wcode, wname, places in (
        ("WH01", "자재창고", (("R01", "원지 랙 1"), ("R02", "원지 랙 2"), ("R03", "부자재"))),
        ("WH02", "목형창고", (("A01", "선반 A1"), ("A02", "선반 A2"), ("A03", "선반 A3"))),
        ("WH03", "금형창고", (("B01", "선반 B1"), ("B02", "선반 B2"))),
        ("WH04", "완제품창고", (("F01", "적치 1열"), ("F02", "적치 2열"), ("S01", "출하장"))),
    ):
        wh = db.scalar(select(Warehouse).where(Warehouse.code == wcode))
        if wh is None:
            wh = Warehouse(code=wcode, name=wname, kind="internal")
            db.add(wh)
            db.flush()
        for code, name in places:
            have = db.scalar(
                select(Location).where(Location.warehouse_id == wh.id, Location.code == code)
            )
            locs[f"{wcode}-{code}"] = have or Location(warehouse_id=wh.id, code=code, name=name)
            if have is None:
                db.add(locs[f"{wcode}-{code}"])
    db.flush()
    # 파렛트 종류 (12/23): 마지막 공정 포장 정보에서 고른다
    for pcode, pname, kind, mat, size in (
        ("PLT-KCC", "KCC 목재 1100×1100", "KCC", "wood", (1100, 1100, 150)),
        ("PLT-PL", "플라스틱 1100×1100", "자사", "plastic", (1100, 1100, 150)),
    ):
        if db.scalar(select(PalletType.id).where(PalletType.code == pcode)) is None:
            db.add(PalletType(code=pcode, name=pname, kind=kind, material=mat,
                              length=size[0], width=size[1], height=size[2],
                              returnable=kind == "KCC"))  # fmt: skip
    db.flush()
    loc = locs["WH02-A01"]
    numbering.ensure_at_least(db, "asset", 12, kind="MD")
    if db.scalar(select(Asset.id).where(Asset.code == "MD000012")) is None:
        die = Asset(
            code="MD000012",  # 목형 ID (구분 + 일련 6, 변경 검토 2.8)
            kind="MD",
            mgmt_no="A-01-012",  # 관리번호 (목형실, 보관 위치를 옮기면 바뀜)
            name="칼라합지박스 목형",
            customer_id=cust.id,
            owner="customer",
            layout_id=lay.id,
            maker_partner_id=partners["V0005"].id,
            location_id=loc.id,
            use_count=0,
            status="active",
        )
        db.add(die)
        db.flush()
        tools.link(db, lay, die)  # 판배열 목형 칸 (12/17)
    # 박·수지판 대장 (12/17, 영업): 고객 로고 박판. 판 구성에 안 붙인 범용이라 확정에 영향 없음
    numbering.ensure_at_least(db, "asset", 3, kind="MT")
    if db.scalar(select(Asset.id).where(Asset.code == "MT000003")) is None:
        db.add(
            Asset(
                code="MT000003",
                kind="MT",
                mgmt_no="B-01-003",
                name="칼라합지 로고 금박판",
                customer_id=cust.id,
                owner="company",
                maker_partner_id=partners["V0005"].id,
                location_id=locs["WH03-B01"].id,
                use_count=0,
                status="active",
            )
        )
    log.append(
        "창고 4곳(자재·목형·금형·완제품)과 위치, 목형 MD000012 (목형창고 A01), "
        "박판 MT000003 (금형창고 B01)"
    )
    db.flush()
    log += _recent_master(db, box, insert)
    return log


def _recent_master(db: Session, box: Item, insert: Item) -> list[str]:
    """12/25~26 바뀐 기준정보: 기준 파렛트, 구성품 포장 방식(공정 투입 / 별도 포장), 판·제품 비고.
    비고는 발주서를 넣기 전에 적어 두어 데모 발주서로 복사된다."""
    kcc = db.scalar(select(PalletType).where(PalletType.code == "PLT-KCC"))
    box.base_pallet_id = kcc.id if kcc else None
    for comp in svc.components(db, box.id):
        if comp.child_item_id == insert.id:  # 패드은 박스 조립(OP10)에 넣는다
            comp.packing, comp.input_process_code = "input", "OP10"
        else:  # 봉인 스티커는 출하 때 박스와 따로 포장
            comp.packing, comp.input_process_code = "separate", None
    db.flush()
    plate = db.get(Layout, box.base_layout_id) if box.base_layout_id else None
    if plate is not None:
        svc.save_notes(
            db,
            plate,
            "박스 1조 + 패드 4조 합판. 재단 뒤 패드은 따로 묶어 조립으로 보낸다",
            [
                ("OP01", "고객 색 견본(12월 시안) 기준으로 4도 색 맞춤"),
                ("OP05", "패드 칼선 깊이 먼저 확인"),
            ],
        )
    svc.save_notes(
        db,
        box,
        "바코드 위치는 고객 견본과 같게",
        [("OP10", "패드 2장 넣은 뒤 덮개 닫기, 봉인 스티커는 별도 포장")],
    )
    return [
        f"{box.code} 기준 파렛트 {kcc.name if kcc else '-'}, 구성품 포장 방식(패드=공정 투입,"
        " 스티커=별도 포장), 판·제품 비고 (12/26)"
    ]


def confirm_specs(db: Session, items: Iterable[Item | Layout | None]) -> int:
    """데모·시험: 생산 확정할 제품은 이미 만들어 온 제품(재주문)이라 보고 인쇄 사양·칼사이즈를
    디자인부가 확정해 둔다. 생산 확정은 두 확정이 끝나야 내려간다 (12/18).
    판 먼저 구조 (12/24): 확정은 판에 있다. 제품은 기준 판을, 판(발주서 라인의 판)은 그 판을."""
    n = 0
    seen: set[int] = set()
    for obj in items:
        if obj is None:
            continue
        if isinstance(obj, Item):
            if obj.category not in rules.SPEC_CATEGORIES or obj.plate is None:
                continue  # 구매품은 판이 없다
            if obj.plate.id in seen:
                continue
            seen.add(obj.plate.id)
            if obj.print_confirmed_at is None:
                svc.confirm_print(db, obj, svc.print_values(obj), reason="데모: 기존 제품")
                n += 1
            if obj.blank_confirmed_at is None and all(getattr(obj, f) for f in rules.BLANK_FIELDS):
                svc.confirm_blank(db, obj, None, reason="데모: 기존 제품")
                n += 1
            continue
        if obj.id in seen:
            continue
        seen.add(obj.id)
        now = clock.now()
        if obj.print_confirmed_at is None:
            obj.print_confirmed_at = now
            n += 1
        if obj.blank_confirmed_at is None and obj.blank_length and obj.blank_width:
            obj.blank_confirmed_at = now
            n += 1
    db.flush()
    return n
