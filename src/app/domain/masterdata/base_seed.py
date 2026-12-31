"""기준정보 (12/31, 가이드 4.1): 협력사, 원지·원단·부속품, 단가, 창고, 인쇄기.

`uv run goodpackerp seed-base`로 넣는다. 개발·테스트·운영이 함께 쓴다. 코드(골·지종·세부 공정 …)는
마이그레이션이 넣고, 여기서는 지종배합과 지종의 평량 비고만 더한다.

값은 base/*.csv에 있다 (box_cals 단가표에서 12/31에 뽑음). 두 번 실행해도 늘지 않는다:
같은 협력사(이름)·품목(코드)·단가 조건이 이미 있으면 화면에서 고친 값으로 보고 그대로 둔다.

확정 단가 (12/31): 원지·원단 표준 단가와 사내 공정 단가는 `apply_prices`가 base/*.csv 그대로로
바꾼다. 배포 때 마이그레이션 다음에 `seed-base`가 돌아 바로 적용된다. CSV가 바뀌었을 때(처음
포함)만 바꾸므로, 화면에서 고친 단가는 다음 확정본을 올릴 때까지 남는다.
"""

import csv
import hashlib
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core import numbering
from app.core.setting import SettingRow
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import (
    CodeValue,
    Equipment,
    Item,
    Location,
    PalletType,
    Partner,
    PrepRate,
    ProcessDetail,
    ProcessRate,
    ProcessRateTier,
    SheetPrice,
    SheetPriceSize,
    Warehouse,
)

D = Decimal
DATA = Path(__file__).with_name("base")

# 부속품: box_cals 단가에는 공급사가 없어 단가표에 넣지 못하고 비고에 적는다
PARTS = (
    ("AST0001", "봉인 스티커", None),
    ("AET0001", "신판고무", "box_cals 견적 단가: 정액 15,000원. 공급사를 정해 단가 등록"),
    ("AET0002", "박스타 상", "box_cals 견적 단가: 개당 23원. 공급사를 정해 단가 등록"),
    ("AET0003", "박스타 하", "box_cals 견적 단가: 개당 24원. 공급사를 정해 단가 등록"),
)
# 창고 하나에 위치 여러 개 (12/14). 공정 완료 재고 창고는 MES가 처음 쓸 때 만든다
WAREHOUSES = (
    ("WH01", "자재창고", (("R01", "원지 랙 1"), ("R02", "원지 랙 2"), ("R03", "부자재"))),
    ("WH02", "목형창고", (("A01", "선반 A1"), ("A02", "선반 A2"), ("A03", "선반 A3"))),
    ("WH03", "금형창고", (("B01", "선반 B1"), ("B02", "선반 B2"))),
    ("WH04", "완제품창고", (("F01", "적치 1열"), ("F02", "적치 2열"), ("S01", "출하장"))),
)
PALLETS = (
    ("PLT-KCC", "KCC 목재 1100×1100", "KCC", "wood"),
    ("PLT-PL", "플라스틱 1100×1100", "자사", "plastic"),
)
# 실제 설비 목록을 받기 전이라 판형마다 한 대 (판형이 있어야 출력·톰슨 단가를 고른다)
PRESSES = (
    ("PR000001", "PR-01", "대국전 인쇄기", "dg", (740, 1040)),
    ("PR000002", "PR-02", "하드롱 인쇄기", "hl", (None, None)),
)

# 준비비 기준 단가 (12/31 결정): 항목마다 같은 금액에서 시작하고 영업이 고친다
PREP_AMOUNT = D(100_000)


def _rows(name: str) -> Iterator[dict[str, str]]:
    with (DATA / name).open(encoding="utf-8") as f:
        yield from csv.DictReader(f)


def _dec(text: str) -> Decimal | None:
    return D(text) if text else None


def _int(text: str) -> int | None:
    return int(text) if text else None


def _parts(text: str) -> Iterator[list[str]]:
    """'788:1091; 940:640::Y' → 줄마다 칸 4개."""
    for part in text.split(";"):
        if part.strip():
            yield (part.strip().split(":") + [""] * 4)[:4]


def seed_places(db: Session) -> dict[str, Location]:
    """창고·위치·파렛트 종류. '창고코드-위치코드' → 위치 (데모도 쓴다)."""
    locs: dict[str, Location] = {}
    for wcode, wname, places in WAREHOUSES:
        wh = db.scalar(select(Warehouse).where(Warehouse.code == wcode))
        if wh is None:
            wh = Warehouse(code=wcode, name=wname, kind="internal")
            db.add(wh)
            db.flush()
        for code, name in places:
            loc = db.scalar(
                select(Location).where(Location.warehouse_id == wh.id, Location.code == code)
            )
            if loc is None:
                loc = Location(warehouse_id=wh.id, code=code, name=name)
                db.add(loc)
            locs[f"{wcode}-{code}"] = loc
    # 파렛트 종류 (12/23): 마지막 공정 포장 정보에서 고른다
    for pcode, pname, kind, material in PALLETS:
        if db.scalar(select(PalletType.id).where(PalletType.code == pcode)) is None:
            db.add(
                PalletType(
                    code=pcode, name=pname, kind=kind, material=material,
                    length=1100, width=1100, height=150, returnable=kind == "KCC",
                )
            )  # fmt: skip
    db.flush()
    return locs


def _codes(db: Session) -> int:
    """지종배합 112개와 지종의 평량 비고. 있는 코드는 빈 비고만 채운다."""
    n = 0
    for r in _rows("codes.csv"):
        cv = db.get(CodeValue, (r["type"], r["code"]))
        if cv is None:
            db.add(
                CodeValue(
                    type=r["type"], code=r["code"], name=r["name"],
                    sort_order=int(r["sort_order"]), note=r["note"] or None,
                )
            )  # fmt: skip
            n += 1
        elif not cv.note:
            cv.note = r["note"] or None
    db.flush()
    return n


def _partners(db: Session) -> tuple[dict[str, int], int]:
    """이름 → id. 같은 코드를 다른 협력사가 쓰고 있으면 다음 번호로 만든다."""
    have = {p.name: p.id for p in db.scalars(select(Partner).order_by(Partner.id.desc()))}
    taken = set(db.scalars(select(Partner.code)))
    n = 0
    for r in _rows("partners.csv"):
        if r["name"] in have:
            continue
        if r["code"] in taken:
            code = numbering.next_number(db, "partner")
        else:
            code = r["code"]
            numbering.ensure_at_least(db, "partner", int(code[1:]))
        p = Partner(code=code, name=r["name"], kind=r["kind"])
        db.add(p)
        db.flush()
        have[p.name] = p.id
        taken.add(code)
        n += 1
    return have, n


def _items(db: Session) -> int:
    """단가표에 있는 원지·원단과 부속품."""
    names = {
        (c.type, c.code): c.name
        for c in db.scalars(select(CodeValue).where(CodeValue.type.in_(("paper_type", "mix"))))
    }
    flutes = dict(db.execute(select(CodeValue.code, CodeValue.name).filter_by(type="flute")).all())  # type: ignore[arg-type]
    have = set(db.scalars(select(Item.code)))
    n = 0

    def add(category: str, code: str, **values: object) -> None:
        nonlocal n
        if code not in have:
            svc.create_item(db, category, values, code=code, allow_duplicate=True)
            have.add(code)
            n += 1

    for r in _rows("sheet_prices.csv"):
        if r["category"] == "P":
            pt, gsm = r["paper_type"], int(r["gsm"])
            name = f"{names['paper_type', pt]} {gsm}g"
            add("P", f"P{pt}{gsm:03d}", name=name, paper_type=pt, gsm=gsm)
        else:
            mix, flute = r["mix"], r["flute"]
            name = f"{names['mix', mix]} {flutes[flute]}골"
            add("S", f"S{mix}{flute}", name=name, mix=mix, flute=flute)
    for code, name, note in PARTS:
        add("A", code, name=name, sub_category=code[1:3], note=note)
    db.flush()
    return n


def _sheet_prices(db: Session, partners: dict[str, int]) -> int:
    def key(r: SheetPrice) -> tuple[object, ...]:
        return (r.partner_id, r.category, r.paper_type, r.gsm, r.mix, r.flute)

    have = {key(r) for r in db.scalars(select(SheetPrice))}
    n = 0
    for r in _rows("sheet_prices.csv"):
        price = SheetPrice(
            partner_id=partners[r["supplier"]],
            category=r["category"],
            paper_type=r["paper_type"] or None,
            gsm=_int(r["gsm"]),
            mix=r["mix"] or None,
            flute=r["flute"] or None,
            price_unit=r["price_unit"],
            unit_price=D(r["unit_price"]),
            discount_rate=_dec(r["discount_rate"]),
            order_unit=_int(r["order_unit"]),
            variant_margin=_int(r["variant_margin"]),
            oversize_rate=_dec(r["oversize_rate"]),
            note=r["note"] or None,
        )
        if key(price) in have:
            continue
        price.sizes = [
            SheetPriceSize(
                sheet_length=int(a), sheet_width=int(b), ream_price=_dec(ream), no_flip=flip == "Y"
            )
            for a, b, ream, flip in _parts(r["sizes"])
        ]
        db.add(price)
        n += 1
    db.flush()
    return n


def _process_rates(db: Session) -> int:
    details = {
        (d.process_code, d.code): d.id
        for d in db.scalars(select(ProcessDetail).where(ProcessDetail.is_active))
    }
    # 사내 단가가 하나라도 있는 공정·세부 공정은 건드리지 않는다
    have = {
        (r.process_code, r.process_detail_id)
        for r in db.scalars(select(ProcessRate).where(ProcessRate.partner_id.is_(None)))
    }
    n = 0
    for r in _rows("process_rates.csv"):
        detail = details[r["process_code"], r["detail"]] if r["detail"] else None
        if (r["process_code"], detail) in have:
            continue
        rate = ProcessRate(
            process_code=r["process_code"],
            process_detail_id=detail,
            unit_code=r["unit_code"],
            base_fee=D(0),
            unit_price=D(r["unit_price"]),
            min_charge=_dec(r["min_charge"]) or D(0),
            material_price=_dec(r["material_price"]) or D(0),
            material_basis=r["material_basis"] or None,
            press=r["press"] or None,
            material=r["material"] or None,
            flutes=r["flutes"] or None,
            ply=r["ply"] or None,
            up_from=_int(r["up_from"]),
            up_to=_int(r["up_to"]),
            printed={"Y": True, "N": False}.get(r["printed"]),
            min_unit=_dec(r["min_unit"]),
            setup_fee=_dec(r["setup_fee"]) or D(0),
            spot_fee=_dec(r["spot_fee"]) or D(0),
            special_fee=_dec(r["special_fee"]) or D(0),
            equiv_colors=_int(r["equiv_colors"]),
            spot_only_min=r["spot_only_min"] or None,
            tier_basis=r["tier_basis"],
            tier_linear=r["tier_linear"] == "Y",
            needs_price=r["needs_price"] == "Y",
            note=r["note"] or None,
        )
        rate.tiers = [
            ProcessRateTier(start=D(start), unit_price=D(price), min_unit=_dec(low))
            for start, price, low, _ in _parts(r["tiers"])
        ]
        db.add(rate)
        n += 1
    db.flush()
    return n


def _prep_rates(db: Session) -> int:
    """코드표의 준비비 항목마다 한 줄. 이미 단가가 있는 항목은 그대로 둔다."""
    have = set(db.scalars(select(PrepRate.kind)))
    kinds = db.scalars(
        select(CodeValue.code)
        .where(CodeValue.type == "prep_kind", CodeValue.is_active)
        .order_by(CodeValue.sort_order)
    )
    new = [PrepRate(kind=k, amount=PREP_AMOUNT) for k in kinds if k not in have]
    db.add_all(new)
    db.flush()
    return len(new)


def _equipment(db: Session) -> int:
    """인쇄기가 하나도 없을 때만."""
    if db.scalar(select(Equipment.id).where(Equipment.kind == "PR").limit(1)) is not None:
        return 0
    for code, mgmt_no, name, press, (length, width) in PRESSES:
        db.add(
            Equipment(
                kind="PR", code=code, mgmt_no=mgmt_no, name=name, process_code="OP01",
                press=press, max_sheet_length=length, max_sheet_width=width,
                note="예시. 실제 인쇄기로 바꿔 주세요",
            )
        )  # fmt: skip
    numbering.ensure_at_least(db, "equipment", len(PRESSES), kind="PR")
    db.flush()
    return len(PRESSES)


# 확정 단가 (12/31): 이 두 파일이 바뀌면 배포 때 단가표를 통째로 바꾼다
PRICE_FILES = ("sheet_prices.csv", "process_rates.csv")
PRICE_KEY = "base.price_version"  # setting 표에 마지막으로 적용한 확정본 (운영 설정 화면에는 없음)


def price_version() -> str:
    h = hashlib.sha256()
    for name in PRICE_FILES:
        h.update((DATA / name).read_bytes())
    return h.hexdigest()[:12]


def applied_price_version(db: Session) -> str | None:
    row = db.get(SettingRow, PRICE_KEY)
    return None if row is None else str(row.value)


def apply_prices(db: Session) -> list[str]:
    """원지·원단 표준 단가 전부와 사내 공정 단가 전부를 확정본(base/*.csv)으로 바꾼다.

    이미 적용한 확정본이면 아무것도 하지 않는다. 외주 공정 단가와 다른 단가는 그대로다.
    지난 외주 발주·실적은 그때 단가를 따로 남겨 두어(`price_terms`) 금액이 바뀌지 않는다."""
    version = price_version()
    if applied_price_version(db) == version:
        return []
    partners, _ = _partners(db)
    _items(db)
    internal = ProcessRate.partner_id.is_(None)
    sheets = db.scalar(select(func.count()).select_from(SheetPrice)) or 0
    rates = db.scalar(select(func.count()).where(internal)) or 0
    db.execute(delete(SheetPrice))
    db.execute(delete(ProcessRate).where(internal))
    db.expire_all()  # 지운 단가의 전지 크기·구간은 DB가 함께 지운다 (ondelete CASCADE)
    n_sheets = _sheet_prices(db, partners)
    n_rates = _process_rates(db)
    row = db.get(SettingRow, PRICE_KEY) or SettingRow(key=PRICE_KEY)
    row.value = version
    row.note = "확정 단가 (masterdata/base: 원지·원단 표준 단가, 사내 공정 단가)"
    db.add(row)
    db.flush()
    return [
        f"확정 단가 적용 ({version}): 원지·원단 표준 단가 {sheets}줄 → {n_sheets}줄, "
        f"사내 공정 단가 {rates}줄 → {n_rates}줄"
    ]


def seed_base(db: Session) -> list[str]:
    """협력사 → 품목 → 자재 단가 → 창고·설비 → 사내 공정 단가. 넣은 것만 한 줄씩.
    외주 단가는 받은 것이 없어 넣지 않는다 (없으면 사내 단가로 발주)."""
    log: list[str] = []

    def count(label: str, n: int) -> None:
        if n:
            log.append(f"{label} {n}개")

    count("지종·지종배합 코드", _codes(db))
    partners, n = _partners(db)
    count("협력사", n)
    count("품목 (원지·원단·부속품)", _items(db))
    count("원지·원단 표준 단가", _sheet_prices(db, partners))
    if db.scalar(select(Warehouse.id).limit(1)) is None:
        seed_places(db)
        count("창고", len(WAREHOUSES))
    count("인쇄기", _equipment(db))
    count("사내 공정 단가", _process_rates(db))
    count("준비비 기준 단가", _prep_rates(db))
    return log
