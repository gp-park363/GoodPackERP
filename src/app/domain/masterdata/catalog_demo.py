"""데모 제품 구성 (12/17): 고객 3곳, 원지·원단·원지+원단·싸바리, 판 구성 3가지 모양.

기준정보 데모(masterdata.demo, 고객 00105 데모 화장품)에 더한다. `seed-demo` 가 기준정보·
제품 데모에 이어 넣는다. 고객 '데모 식품'이 이미 있으면 아무것도 하지 않는다.

| 고객 | 제품 | 원지·원단 | 코팅 | 후가공 | 판 구성 |
|---|---|---|---|---|---|
| 데모 화장품 (기존) | 칼라합지박스 + 패드 | 원지+원단 | 무광 | 실크·은박 | 제품 1 + 패드 2 |
| 데모 식품 | 과자 단상자 A·B | 원지 | 유광 | 금박 | 두 제품 각 2 |
| 데모 식품 | 무지 소스 단상자 | 원지 (무지) | UV | 없음 | 제품 2 (2판은 목형 같이 씀) |
| 데모 식품 | 선물세트 박스 + 패드 | 원지+원단 | 없음 | 형압 | 제품 1 + 패드 2 |
| 데모 전자 | 외박스 소·대 | 원단 (플렉소, 수지판 회사) | 없음 | 없음 | 두 제품 각 2 |
| 데모 전자 | 부품 박스 | 원단 (플렉소, 수지판 외주사) | 없음 | 없음 | 제품 2 |
| 데모 전자 | 싸바리 케이스 | 원지 + 싸바리 | 무광 | 금박 | 제품 2 |

목형·판은 판배열 칸마다 연결한다 (n : 1, 12/17). 형압판·수지판은 외주처에 사급으로 가 있다.
설비는 인쇄기 말고 출력기·톰슨·접착기를 설비 ID(구분 + 일련)·관리번호로 더한다.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import numbering
from app.domain.masterdata import service as svc
from app.domain.masterdata import tools
from app.domain.masterdata.models import (
    Asset,
    Customer,
    CustomerContact,
    Equipment,
    Item,
    Layout,
    Location,
    PalletType,
    Partner,
    ProcessDetail,
    ProcessRate,
    Warehouse,
)

D = Decimal
FIRST_CUSTOMER = "데모 식품"  # 이 고객의 제품이 있으면 이미 넣은 것
OUTSOURCED_FINISHING = ("OP02", "OP03")  # 코팅·후가공은 외주 (데모 화장품과 같게)


def _detail(db: Session, process_code: str, code: str) -> ProcessDetail:
    d = db.scalar(
        select(ProcessDetail).where(
            ProcessDetail.process_code == process_code, ProcessDetail.code == code
        )
    )
    assert d is not None, f"세부 공정이 없어요: {process_code}/{code}"
    return d


def _customer(db: Session, name: str) -> Customer:
    have = db.scalar(select(Customer).where(Customer.name == name))
    if have is not None:
        return have
    c = Customer(code=numbering.next_number(db, "customer"), name=name)
    db.add(c)
    db.flush()
    # 고객 담당 (12/28): 디자인 의뢰의 고객 담당자를 여기서 가져온다
    short = name.replace("데모 ", "")
    db.add(CustomerContact(customer_id=c.id, name=f"{short} 구매", duty="발주"))
    db.add(
        CustomerContact(
            customer_id=c.id, name=f"{short} 디자인", duty="디자인", phone="02-000-0000"
        )
    )
    return c


def _partner(db: Session, name: str, kind: str) -> Partner:
    have = db.scalar(select(Partner).where(Partner.name == name))
    if have is not None:
        return have
    p = Partner(code=numbering.next_number(db, "partner"), name=name, kind=kind)
    db.add(p)
    db.flush()
    return p


def _material(db: Session, category: str, values: dict[str, Any]) -> Item:
    if category == "P":  # 원지·원단은 사양이 코드다 (기준정보에 이미 있을 수 있다)
        same = Item.code == f"P{values['paper_type']}{values['gsm']:03d}"
    else:
        same = Item.code == f"S{values['mix']}{values['flute']}"
    have = db.scalar(select(Item).where(same))
    if have is not None:
        return have
    it = svc.create_item(db, category, values, allow_duplicate=True)
    db.flush()
    return it


def _location(db: Session, wh: str, loc: str) -> int | None:
    return db.scalar(
        select(Location.id)
        .join(Warehouse, Warehouse.id == Location.warehouse_id)
        .where(Warehouse.code == wh, Location.code == loc)
    )


def _outsource_finishing(db: Session, item: Item) -> None:
    """사양으로 만든 라우팅의 코팅·후가공을 외주로: 공정단가표에 외주 단가가 있는 곳."""
    for ln in svc.routing_lines(db, item.id):
        if ln.process_code in OUTSOURCED_FINISHING:
            ln.is_outsourced = True
            ln.partner_id = svc._rate_partner(db, ln.process_code, ln.process_detail_id)
    svc.refresh_completeness(db, item)


def _product(db: Session, category: str, values: dict[str, Any]) -> Item:
    it = svc.create_item(db, category, values, allow_duplicate=True)
    db.flush()
    svc.generate_routing(db, it, replace=True)  # 구성품을 더한 뒤에도 다시 부른다
    _outsource_finishing(db, it)
    return it


def _layout(
    db: Session, cust: Customer, name: str, size: tuple[int, int], lines: list[tuple[Item, int]]
) -> Layout:
    # 판 먼저 구조 (12/24): 첫 제품의 판 사양으로 판을 만들고, 앉힌 제품이 그 판을 함께 쓴다
    return svc.create_layout_from_items(
        db,
        cust.id,
        [(it.id, up) for it, up in lines],
        include_components=False,
        name=name,
        sheet_length=size[0],
        sheet_width=size[1],
    )


def seed_catalog_demo(db: Session) -> list[str]:
    """넣은 것을 한 줄씩 돌려준다. 기준정보 데모가 없거나 이미 넣었으면 빈 목록."""
    first = db.scalar(select(Customer).where(Customer.name == FIRST_CUSTOMER))
    if first is not None and db.scalar(
        select(Item.id).where(Item.customer_id == first.id).limit(1)
    ):
        return []  # 제품까지 넣은 것 (reset-sales --products 뒤에는 고객을 그대로 다시 쓴다)
    fresh = first is None  # 처음 넣기: 단가까지 (제품만 다시 넣을 때는 단가가 남아 있다)
    paper = db.scalar(select(Item).where(Item.code == "PSCB350"))
    liner = db.scalar(select(Item).where(Item.code == "SK01FE"))
    v0001 = db.scalar(select(Partner).where(Partner.name == "A코팅"))
    v0003 = db.scalar(select(Partner).where(Partner.name == "C박"))
    v0004 = db.scalar(select(Partner).where(Partner.name == "한국제지"))
    v0005 = db.scalar(select(Partner).where(Partner.name == "D목형"))
    if not (paper and liner and v0001 and v0003 and v0004 and v0005):
        return []  # 기준정보 데모(seed_demo)가 먼저
    log: list[str] = []

    # ---- 고객 2곳 (데모 화장품 00105와 함께 3곳)
    food, elec = (_customer(db, name) for name in ("데모 식품", "데모 전자"))
    log.append(f"고객 {food.code} {food.name}, {elec.code} {elec.name}")

    # ---- 협력사: 골판지 인쇄(플렉소 외주), 싸바리
    flexo = _partner(db, "E골판지인쇄", "outsource")
    sabari = _partner(db, "F싸바리", "outsource")
    log.append(f"협력사 {flexo.code} {flexo.name}, {sabari.code} {sabari.name}")

    # ---- 자재: 원단만 박스용 양면 원단, 싸바리 싸개지
    bboard = _material(
        db,
        "S",
        {
            "name": "B골 양면 K01",
            "flute": "FB",
            "mix": "K01",
        },
    )
    art = _material(
        db,
        "P",
        {
            "name": "아트지 150g",
            "paper_type": "ART",
            "gsm": 150,
        },
    )
    for mat, size, price in ((bboard, (1100, 1300), 420), (art, (545, 788), 60)):
        if fresh:
            db.add(svc.sheet_price_for(mat, v0004.id, size, D(price)))
    log.append(f"자재 {bboard.code} {bboard.name}, {art.code} {art.name}")

    # ---- 외주 단가: 라우팅을 만들 때 외주처가 정해진다 (공정단가표의 외주 단가)
    for proc, detail, partner, unit, price, minimum in (
        ("OP02", "CR_GLOSS", v0001, "SHT", 35, 50000),
        ("OP02", "UVO_GLOSS", v0001, "SHT", 45, 50000),
        ("OP03", "GOLD", v0003, "SHT", 55, 60000),
        ("OP03", "PRESS", v0003, "SHT", 40, 50000),
        ("OP01", "FLEXO", flexo, "SHT", 80, 100000),  # 플렉소 인쇄 (원단만)
        ("OP09", None, sabari, "EA", 350, 100000),  # 싸바리 (보드 외주사 조달)
    ):
        if not fresh:
            continue
        db.add(
            ProcessRate(
                process_code=proc,
                process_detail_id=_detail(db, proc, detail).id if detail else None,
                partner_id=partner.id,
                unit_code=unit,
                base_fee=D(0),
                unit_price=D(price),
                min_charge=D(minimum),
            )
        )
    db.flush()
    log.append("외주 단가 6줄 (유광·UV 코팅, 금박·형압, 플렉소 인쇄, 싸바리)")

    # ---- 데모 식품: 원지
    offset = {"print_method": "offset", "front_colors": 4, "bundle_qty": 100}
    snack = {
        **offset,
        "customer_id": food.id,
        "production_type": "paper",
        "coating": "CR_GLOSS",
        "finishes": "GOLD",
        "base_sheet_item_id": paper.id,
        "sheet_length": 788,
        "sheet_width": 1091,
        "blank_length": 380,
        "blank_width": 520,
    }
    snack_a = _product(
        db, "F", {**snack, "name": "과자 단상자 A (초코)", "length": 70, "width": 50, "height": 150}
    )
    snack_b = _product(
        db, "F", {**snack, "name": "과자 단상자 B (딸기)", "length": 70, "width": 50, "height": 150}
    )
    sauce = _product(
        db,
        "F",
        {
            "customer_id": food.id,
            "name": "무지 소스 단상자",
            "production_type": "paper",
            "print_method": "none",  # 무지: 출력·인쇄 없음
            "coating": "UVO_GLOSS",
            "length": 200,
            "width": 150,
            "height": 60,
            "blank_length": 500,
            "blank_width": 780,
            "bundle_qty": 50,
            "base_sheet_item_id": paper.id,
            "sheet_length": 788,
            "sheet_width": 1091,
        },
    )
    gift_common = {
        **offset,
        "customer_id": food.id,
        "production_type": "paper_board",
        "finishes": "PRESS",  # 코팅 없음, 형압만
        "base_sheet_item_id": paper.id,
        "sheet_length": 788,
        "sheet_width": 1091,
        "base_liner_item_id": liner.id,
        "liner_length": 788,
        "liner_width": 1091,
    }
    gift_pad = _product(
        db,
        "I",
        {
            **gift_common,
            "name": "선물세트 패드",
            "procurement": "make",
            "length": 295,  # 박스 안에 들어가는 평판: 고 없음 → 박스 면적 = 장 × 폭 (12/28)
            "width": 215,
            "blank_length": 250,
            "blank_width": 300,
        },
    )
    gift = _product(
        db,
        "F",
        {
            **gift_common,
            "name": "명절 선물세트 박스 (패드 2장)",
            "length": 300,
            "width": 220,
            "height": 90,
            "blank_length": 600,
            "blank_width": 700,
            "bundle_qty": 20,
        },
    )
    svc.add_component(
        db,
        gift,
        {"child_item_id": gift_pad.id, "qty": D(2), "supply": "same_sheet",
         "packing": "input", "input_process_code": "OP10"},
    )  # fmt: skip
    svc.generate_routing(db, gift, replace=True)  # 조립(OP10)이 들어간다
    _outsource_finishing(db, gift)

    # ---- 데모 전자: 원단만 (플렉소), 싸바리
    carton = {
        "customer_id": elec.id,
        "production_type": "board",
        "print_method": "flexo",
        "front_colors": 2,
        "base_sheet_item_id": bboard.id,
        "sheet_length": 1100,
        "sheet_width": 1300,
        "bundle_qty": 20,
    }
    outer_s = _product(
        db,
        "F",
        {
            **carton,
            "name": "외박스 소",
            "resin_plate_supply": "company",  # 수지판은 회사가 만들어 외주 인쇄처에 사급
            "length": 250,
            "width": 200,
            "height": 150,
            "blank_length": 500,
            "blank_width": 650,
        },
    )
    outer_l = _product(
        db,
        "F",
        {
            **carton,
            "name": "외박스 대",
            "resin_plate_supply": "company",
            "length": 250,
            "width": 200,
            "height": 180,
            "blank_length": 500,
            "blank_width": 650,
        },
    )
    parts = _product(
        db,
        "F",
        {
            **carton,
            "name": "부품 박스",
            "front_colors": 1,
            "resin_plate_supply": "partner",  # 외주 인쇄처가 수지판까지 조달
            "length": 400,
            "width": 300,
            "height": 250,
            "blank_length": 600,
            "blank_width": 1150,
        },
    )
    case = _product(
        db,
        "F",
        {
            **offset,
            "customer_id": elec.id,
            "name": "이어폰 싸바리 케이스",
            "production_type": "paper",
            "sabari": True,
            "board_spec": "회색 판지 2mm",
            "board_supply": "partner",  # 싸바리 외주사가 보드 조달
            "coating": "CR_MATTE",
            "finishes": "GOLD",
            "length": 120,
            "width": 100,
            "height": 50,
            "blank_length": 350,
            "blank_width": 450,
            "bundle_qty": 30,
            "base_sheet_item_id": art.id,
            "sheet_length": 545,
            "sheet_width": 788,
        },
    )
    products = [snack_a, snack_b, sauce, gift_pad, gift, outer_s, outer_l, parts, case]
    for it in products:
        svc.confirm_item_on_order(db, it)
    log.append("품목 확정: " + ", ".join(f"{it.code} {it.name}" for it in products))

    # ---- 판 구성 (판배열)
    lay_snack = _layout(db, food, "과자 단상자 A·B 혼합", (788, 1091), [(snack_a, 2), (snack_b, 2)])
    lay_sauce = _layout(db, food, "무지 소스 단상자 2조", (788, 1091), [(sauce, 2)])
    lay_gift = _layout(db, food, "선물세트 박스 + 패드", (788, 1091), [(gift, 1), (gift_pad, 2)])
    lay_outer = _layout(db, elec, "외박스 소·대 혼합", (1100, 1300), [(outer_s, 2), (outer_l, 2)])
    lay_parts = _layout(db, elec, "부품 박스 2조", (1100, 1300), [(parts, 2)])
    lay_case = _layout(db, elec, "싸바리 케이스 2조", (545, 788), [(case, 2)])
    layouts = [lay_snack, lay_sauce, lay_gift, lay_outer, lay_parts, lay_case]

    # ---- 목형·판: 판배열 칸마다 (목형실 목형, 영업 박·수지판)
    die_loc = _location(db, "WH02", "A02")
    plate_loc = _location(db, "WH03", "B02")

    def asset(kind: str, name: str, cust: Customer, mgmt: str, **kw: Any) -> Asset:
        # 제품만 비운 뒤(reset-sales --products)에는 박·수지판 대장이 남아 있다: 다시 연결
        have = db.scalar(select(Asset).where(Asset.kind == kind, Asset.mgmt_no == mgmt))
        if have is not None and have.status != "disposed":
            for k, v in kw.items():
                setattr(have, k, v)
            db.flush()
            return have
        return svc.create_asset(
            db,
            {
                "kind": kind,
                "name": name,
                "customer_id": cust.id,
                "owner": "customer" if kind == "MD" else "company",
                "mgmt_no": mgmt,
                "maker_partner_id": v0005.id,
                "location_id": die_loc if kind == "MD" else plate_loc,
                "use_count": 0,
                "status": "active",
                **kw,
            },
        )

    for i, lay in enumerate(layouts, start=13):  # MD000012는 데모 화장품
        cust = food if lay.customer_id == food.id else elec
        asset("MD", f"{lay.name} 목형", cust, f"A-02-{i:03d}", layout_id=lay.id)
    gold, press = _detail(db, "OP03", "GOLD"), _detail(db, "OP03", "PRESS")
    plates = [
        asset("MT", "과자 로고 금박판", food, "B-02-004", layout_id=lay_snack.id,
              process_detail_id=gold.id),
        asset("MT", "선물세트 형압판", food, "B-02-005", layout_id=lay_gift.id,
              process_detail_id=press.id),
        asset("MT", "싸바리 케이스 금박판", elec, "B-02-006", layout_id=lay_case.id,
              process_detail_id=gold.id),
        asset("MP", "외박스 2도 수지판", elec, "B-02-007", layout_id=lay_outer.id,
              maker_partner_id=flexo.id),
    ]  # fmt: skip
    # 데모 화장품 판배열의 은박 칸 (박스·패드 은박). 이미 만든 Job의 준비 작업은 그대로 둔다
    cosme = db.scalar(select(Layout).where(Layout.code == "L00105001201"))
    silver = _detail(db, "OP03", "SILVER")
    if cosme is not None and tools.tool(db, cosme.id, "MT", silver.id) is None:
        plates.append(
            asset("MT", "칼라합지박스 은박판", cosme.customer, "B-02-008",
                  process_detail_id=silver.id)
        )  # fmt: skip
        tools.link(db, cosme, plates[-1], silver.id)
    log.append(
        f"목형 {len(layouts)}개, 박·형압판·수지판 {len(plates)}개 (판배열 칸에 연결): "
        + ", ".join(p.code for p in plates)
    )

    # ---- 확정 → 무지 소스 단상자 2판 (시트·조는 같음, 목형은 1판과 같이 씀 = n : 1)
    for lay in layouts:
        svc.confirm_layout(db, lay)
    sauce_v2 = svc.new_layout_version(db, lay_sauce)
    svc.recalc_layout(db, sauce_v2)
    svc.confirm_layout(db, sauce_v2)
    log.append(
        "판 구성 확정: "
        + ", ".join(f"{lay.code} {lay.name}" for lay in [*layouts, sauce_v2])
        + f" ({sauce_v2.code}는 {lay_sauce.code}의 목형을 같이 씀)"
    )

    # ---- 사급: 형압판은 박 외주처(C박), 수지판은 플렉소 외주처에 가 있다 (대리 입력)
    from app.domain.mes import assets as consign  # 순환 import 피함 (mes → masterdata)
    from app.domain.mes import service as mes

    proxy = mes.Actor(None, method="proxy", is_proxy=True)
    for plate, to in ((plates[1], v0003), (plates[3], flexo)):
        if plate.holder_partner_id == to.id:
            continue  # 남아 있던 판이 이미 그 외주처에 있다
        mv = consign.ship(db, plate, proxy, to_partner_id=to.id, note="데모: 사급 보관")
        consign.receive(db, mv, proxy)
    log.append(f"사급: {plates[1].code} → {v0003.name}, {plates[3].code} → {flexo.name}")

    log += _recent_catalog(
        db, (snack_a, gift, gift_pad, outer_l, case), (lay_snack, lay_gift, lay_outer)
    )

    # ---- 설비: 인쇄기 말고 (설비 ID 자동 = 구분 + 일련 6, 관리번호)
    for kind, name, proc, mgmt, sph in (
        ("PL", "판 출력기", "OP00", "PL-01", None),
        ("DC", "톰슨기 1호", "OP05", "DC-01", 3000),
        ("GL", "접착기 1호", "OP07", "GL-01", 8000),
    ):
        if db.scalar(select(Equipment.id).where(Equipment.name == name)):
            continue
        eq = svc.create_equipment(
            db,
            {"kind": kind, "name": name, "process_code": proc, "mgmt_no": mgmt,
             "sheets_per_hour": sph},
        )  # fmt: skip
        log.append(f"설비 {eq.code} {name} (관리번호 {mgmt})")
    db.flush()
    return log


def _recent_catalog(db: Session, items: tuple[Item, ...], plates: tuple[Layout, ...]) -> list[str]:
    """12/25~26 바뀐 기준정보: 기준 파렛트(박스당·파렛트당), 판·제품 비고 (기본 + 공정).
    발주서보다 먼저 적어 진행 현황 데모 발주서로 복사된다."""
    snack, gift, gift_pad, outer, case = items
    lay_snack, lay_gift, lay_outer = plates
    pallets = {p.code: p for p in db.scalars(select(PalletType))}
    kcc, plastic = pallets.get("PLT-KCC"), pallets.get("PLT-PL")
    for it, per_pallet, pt in ((snack, 60, kcc), (gift, 24, plastic), (outer, 30, kcc)):
        it.pallet_bundles = per_pallet
        it.base_pallet_id = pt.id if pt else None
    db.flush()
    notes: list[tuple[Item | Layout, str, list[tuple[str, str]]]] = [
        (lay_snack, "A·B 혼합판: 톰슨 뒤 품목별로 나눠 적재", [
            ("OP01", "B 품목 빨강은 별색 견본 맞춤"),
            ("OP03", "금박 위치 ±1mm"),
        ]),
        (snack, "식품 포장재: 인쇄면 오염 주의", []),
        (lay_gift, "", [("OP03", "형압 깊이 시안 견본과 같게")]),
        (gift, "명절 납품: 박스 겉면 긁힘 없이", [("OP10", "패드 2장을 위아래로")]),
        (gift_pad, "", [("OP06", "탈지 뒤 패드은 100장씩 묶기")]),
        (lay_outer, "플렉소 2도, 외주 인쇄", [("OP01", "수지판은 사급 보관분 사용")]),
        (case, "싸바리 외주: 보드 조달은 외주사", [("OP09", "모서리 접착 들뜸 확인")]),
    ]  # fmt: skip
    n = 0
    for owner, base, rows in notes:
        svc.save_notes(db, owner, base or owner.note, rows)
        n += 1
    return [f"기준 파렛트 3개 제품, 판·제품 비고 {n}곳 (12/26)"]
