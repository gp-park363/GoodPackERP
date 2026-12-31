"""견적 박스·견적 안 (12/29 흐름 개편 2단계, 12/31 box_cals 견적 이식).

- 견적 등록: 고객 + 박스들. 박스 = 견적품(임시 코드, 판 없음). 박스 정보는 품목에, 원지·원단·재질과
  고른 배치는 견적 박스에. 「칼선 의뢰 함께」면 등록하며 의뢰한다.
- 칼사이즈: 박스 유형·규격·재질로 계산한 추정값이다. 배치(독판·합판)를 고르면 안의 조·시트 규격이
  채워진다. 자동 배치는 박스 2개까지, 셋 이상은 조·시트를 직접 넣는다 (박스 수 제한은 없다).
- 견적 안: 원지/원단 × 인쇄·코팅·후가공 × 박스 구성. 시트 공정은 박스들이 배부 비율로 나누고
  박스 공정은 그 박스만. 공정 단가는 사내 단가표와 담당자가 넣은 값만 쓴다 (외주 단가는 안 씀).
- 패드: 박스에 넣는 패드 = 구성품(I)으로 박스에 붙는다(product_component). 값은 박스 단가에
  더하고 발주서에 따로 줄이 없다. 따로 파는 패드 = 제품(F).
- 확정: 고른 안들이 견적 박스를 빠짐없이 한 번씩 덮는다. 확정 단가 = 패드까지 더한 박스 단가.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from decimal import ROUND_HALF_UP, Decimal
from math import ceil
from typing import Any

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session, object_session

from app.calc import cutting, plate, process_price, ratio, sheet_fit
from app.calc import estimate as quote_calc
from app.calc import loss as loss_calc
from app.calc import routing as routing_calc
from app.calc import spare as spare_calc
from app.calc.job import required_sheets
from app.calc.quote import parse_tiers
from app.core import audit, clock, setting
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import dielines
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import (
    CodeValue,
    Dieline,
    Item,
    Process,
    ProcessDetail,
    ProductComponent,
)
from app.domain.masterdata.sheet_size import SheetSize
from app.domain.sales import rules
from app.domain.sales import service as svc
from app.domain.sales.models import (
    DesignFile,
    PrepFee,
    Quote,
    QuoteBox,
    QuoteOption,
    QuoteOptionBox,
    QuoteOptionExtra,
    QuoteOptionFreight,
    QuoteOptionPad,
    QuoteOptionProcess,
    QuoteOptionTier,
)

ZERO = Decimal(0)
PRICE_STEP = Decimal("0.0001")
BOX_TYPE = "box_type"
BOX_FIELDS = ("name", "length", "width", "height", "box_type", "note")
PACK_FIELDS = {"bundle_qty": "박스당 개수", "pallet_bundles": "파렛트당 박스 수"}  # 안마다
PAPER_FIELDS = {"paper_item_id": "P", "board_item_id": "S", "back_item_id": "P"}  # 뒤 원지
GANG_BOXES = 2  # 자동 배치로 함께 앉히는 박스 수
PAD_KEYS = ("pad_parent", "pad_qty", "pad_grain")  # 박스 화면의 패드 칸
GRID_FIELDS = ("cols", "rows")  # 박스 스펙에서 고른 배치
SHEET_PRICES = ("sheet_price", "liner_price", "back_price")
PAPER_LABEL = {"paper_item_id": "원지", "board_item_id": "원단", "back_item_id": "뒤 원지"}
OPTION_FIELDS = (
    "production_type", "sabari",
    "sheet_item_id", "sheet_price", "liner_item_id", "liner_price",
    "sheet_length", "sheet_width", "liner_length", "liner_width",
    "print_method", "front_colors", "front_spot", "back_colors", "back_spot",
    "plate_price", "freight", "note",

    "back_item_id", "back_price", "back_length", "back_width",
    "front_special", "back_special",
    "grid_cols", "grid_rows", "blank_length", "blank_width", "press", "base_item_id",
    "nest", "ratio_basis", "back_method", "sheet_basis", "sheet_extra", "plate_fixed",
    "turned", "dieline_id",
)  # fmt: skip
PAD_FIELDS = (  # 박스 속지·패드
    "seq", "item_id", "name", "source", "per_box", "unit_price", "sheet_item_id",
    "length", "width", "up", "sheet_length", "sheet_width", "sheet_price",
)  # fmt: skip
PAD_MAX_UP = 24
PRINTED = md_rules.PRINTED
COLOR_FIELDS = (
    "front_colors", "front_spot", "front_special", "back_colors", "back_spot", "back_special",
)  # fmt: skip
# 자재 세 자리: (품목 칸, 단가 칸, 장, 폭)
SHEETS = {
    "sheet": ("sheet_item_id", "sheet_price", "sheet_length", "sheet_width"),
    "liner": ("liner_item_id", "liner_price", "liner_length", "liner_width"),
    "back": ("back_item_id", "back_price", "back_length", "back_width"),
}
SHEET_LABEL = {"sheet": "원지/원단", "liner": "합지 원단", "back": "뒤 원지"}


def box_types(db: Session) -> dict[str, str]:
    """고를 수 있는 박스 유형 (코드표 「박스 유형」, 사용 중, 순서대로)."""
    return md.codes(db, BOX_TYPE)


def box_type_name(db: Session, code: str | None) -> str:
    cv = db.get(CodeValue, (BOX_TYPE, code)) if code else None
    return cv.name if cv else code or ""


# ================================================================ 견적 등록 · 박스


def is_pad(item: Item) -> bool:
    return item.box_type == md_rules.PAD_TYPE


@dataclass(frozen=True)
class PadInfo:
    """패드를 넣는 박스(품목 id, 비우면 따로 판매)·박스당 장수·결 방향."""

    parent_id: int | None = None
    qty: int = 1
    grain: str | None = None


def pad_info(item: Item) -> PadInfo:
    """넣을 박스·장수는 구성품(product_component), 결은 견적 박스에 있다.
    저장하지 않은 박스(화면에서 미리 계산)는 _draft_box가 적어 둔 것."""
    if not is_pad(item):
        return PadInfo()
    state = inspect(item)
    if "pad" in state.info:
        return state.info["pad"]
    db = object_session(item)
    if db is None:
        return PadInfo()
    comp = _pad_comp(db, item) if inside(item) else None
    grain = db.scalar(select(QuoteBox.pad_grain).where(QuoteBox.item_id == item.id).limit(1))
    return PadInfo(comp.parent_item_id, int(comp.qty), grain) if comp else PadInfo(grain=grain)


def _pad_comp(db: Session, pad: Item) -> ProductComponent | None:
    return db.scalar(select(ProductComponent).where(ProductComponent.child_item_id == pad.id))


def shape_of(item: Item) -> str | None:
    """칼사이즈를 계산하는 형태 이름. 패드는 결까지."""
    shape = cutting.SHAPES.get(item.box_type or "")
    if shape != "PAD":
        return shape
    return {"length": "PAD_L", "width": "PAD_W"}.get(pad_info(item).grain or "", shape)


def _editable(q: Quote) -> None:
    if q.status != "draft":
        raise BusinessError(
            "작성 상태 견적만 고칠 수 있어요.", "'다시 작성'으로 되돌린 뒤 고쳐 주세요."
        )


def _number(v: Any, what: str) -> Decimal | None:
    if v in ("", None):
        return None
    try:
        d = Decimal(str(v).replace(",", ""))
    except ArithmeticError as e:
        raise BusinessError(f"{what}은(는) 숫자로 넣어 주세요: {v}") from e
    if not d.is_finite() or d <= 0:
        raise BusinessError(f"{what}은(는) 0보다 커야 해요.")
    return d


def _clean_box(db: Session, values: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: values[k] for k in BOX_FIELDS if k in values}
    for k in ("name", "box_type", "note"):
        if k in out:
            out[k] = str(out[k] or "").strip() or None
    if "name" in out and not out["name"]:
        raise BusinessError("박스 제품명을 넣어 주세요.")
    if out.get("box_type") and out["box_type"] not in box_types(db):
        raise BusinessError(f"박스 유형 코드표에 없는 값이에요: {out['box_type']}")
    for k in ("length", "width", "height"):
        if k in out:
            out[k] = _number(out[k], "규격(장·폭·고)")
    if out.get("box_type") == md_rules.PAD_TYPE:
        out["height"] = None
    return out


def _pad_qty(values: Mapping[str, Any]) -> int:
    n = _number(values.get("pad_qty"), "박스당 패드 장수") or Decimal(1)
    if n != int(n):
        raise BusinessError("박스당 패드 장수는 정수로 넣어 주세요.")
    return int(n)


def _pad_grain(values: Mapping[str, Any]) -> str | None:
    grain = str(values["pad_grain"] or "")
    if grain not in md_rules.PAD_GRAIN:
        raise BusinessError("패드의 결 방향을 목록에서 골라 주세요.")
    return grain or None


def link_pads(db: Session, q: Quote, rows: Mapping[int, Mapping[str, Any]]) -> None:
    """패드마다 넣을 박스와 장수를 정한다. rows = 품목 id → 박스 칸 값.
    pad_parent = 몇 번째 박스("0"이면 따로 판매). 값이 없으면 지금 그대로, 새 패드는 첫 박스.

    박스에 넣는 패드는 구성품(I)으로 그 박스에 붙인다. 따로 파는 패드는 제품(F)."""
    db.flush()
    boxes = [b.item for b in q.boxes if not is_pad(b.item)]
    ids = {x.id for x in boxes}
    for b in q.boxes:
        item, comp = b.item, _pad_comp(db, b.item)
        now = comp.parent_item_id if comp else None
        values = rows.get(item.id, {})
        parent = None
        if is_pad(item):
            v = str(values.get("pad_parent", "" if comp else "1"))
            if v.isdigit():
                parent = boxes[min(int(v), len(boxes)) - 1].id if int(v) and boxes else None
            else:
                parent = now if now in ids else None
        else:
            b.pad_grain = None
        if comp is not None and parent != now:
            md.delete_component(db, comp)
            comp = None
        item.category = "I" if parent else "F"
        if parent is None:
            continue
        qty = _pad_qty(values) if "pad_qty" in values else int(comp.qty) if comp else 1
        if comp is None:
            md.add_component(
                db,
                db.get_one(Item, parent),
                {"child_item_id": item.id, "qty": Decimal(qty), "supply": "make",
                 "packing": "separate"},
            )  # fmt: skip
        elif comp.qty != qty:
            md.update_component(db, comp, {"qty": Decimal(qty)})
    db.flush()


def pads_of(q: Quote, item_id: int) -> list[Item]:
    """이 박스에 넣는 패드."""
    pads = [b.item for b in q.boxes if inside(b.item)]
    return [x for x in pads if pad_info(x).parent_id == item_id]


def inside(item: Item) -> bool:
    """박스에 넣는 패드인가 (구성품). 접착·포장·운송이 없고 단가는 박스에 더한다."""
    return is_pad(item) and item.category == "I"


def set_box_pack(q: Quote, ob: QuoteOptionBox, values: Mapping[str, Any]) -> None:
    """이 안에서 박스를 포장하는 수량. 운송비와 포장비 계산에 쓴다."""
    _editable(q)
    for k, label in PACK_FIELDS.items():
        if k in values:
            n = _number(values[k], label)
            if n is not None and n != int(n):
                raise BusinessError(f"{label}은(는) 정수로 넣어 주세요.")
            setattr(ob, k, int(n) if n is not None else None)


def _start_pack(q: Quote, ob: QuoteOptionBox) -> None:
    """안에 새로 넣은 박스의 포장: 마지막 안에서 쓴 값, 없으면 품목에 적힌 값."""
    used = [x for o in q.options for x in o.boxes if x.item_id == ob.item_id and x is not ob]
    src = next((x for x in reversed(used) if x.bundle_qty or x.pallet_bundles), ob.item)
    ob.bundle_qty, ob.pallet_bundles = src.bundle_qty, src.pallet_bundles


def _clean_papers(db: Session, values: Mapping[str, Any]) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for k, cat in PAPER_FIELDS.items():
        if k in values:
            v = values[k]
            it = db.get(Item, v) if isinstance(v, int) else item_by_code(db, v, PAPER_LABEL[k])
            if it is not None and it.category != cat:
                raise BusinessError(f"{PAPER_LABEL[k]} 목록에 없는 값이에요: {values[k]}")
            out[k] = it.id if it else None
    return out


def item_by_code(db: Session, code: Any, what: str) -> Item | None:
    s = str(code or "").strip()
    if not s:
        return None
    it = db.scalar(select(Item).where(Item.code == s))
    if it is None or it.category not in ("P", "S"):
        raise BusinessError(f"{what}은(는) 목록에서 골라 주세요: {s}")
    return it


def add_box(db: Session, q: Quote, values: Mapping[str, Any]) -> QuoteBox:
    """견적 박스 하나 = 견적품(임시 코드 견적번호-n)."""
    _editable(q)
    vals = _clean_box(db, values)
    papers = _clean_papers(db, values)
    if not vals.get("name"):
        raise BusinessError("박스 제품명을 넣어 주세요.")
    item = md.create_item(
        db,
        "F",
        {**vals, "customer_id": q.customer_id, "procurement": "make"},
        allow_duplicate=True,
        quote_code=q.code,
        quote_id=q.id,
        with_plate=False,
    )
    box = QuoteBox(seq=max((b.seq for b in q.boxes), default=0) + 10, item_id=item.id, **papers)
    box.item = item
    if is_pad(item) and "pad_grain" in values:
        box.pad_grain = _pad_grain(values)
    q.boxes.append(box)
    db.flush()
    _set_spec(db, box, values)
    db.flush()
    audit.record(db, "add_box", "quote", q.id, summary=f"{q.code} 박스 {item.code} {item.name}")
    return box


def update_box(db: Session, q: Quote, box: QuoteBox, values: Mapping[str, Any]) -> None:
    _editable(q)
    vals = _clean_box(db, values)
    before = _box_state(box)
    for k, v in _clean_papers(db, values).items():
        setattr(box, k, v)
    for k, v in vals.items():
        setattr(box.item, k, v)
    if is_pad(box.item) and "pad_grain" in values:
        box.pad_grain = _pad_grain(values)
    db.flush()
    _set_spec(db, box, values)
    db.flush()
    if _box_state(box) != before:
        md.refresh_completeness(db, box.item)
        audit.record(db, "update_box", "quote", q.id, summary=f"{q.code} 박스 {box.item.code}")


def _box_state(box: QuoteBox) -> tuple[Any, ...]:
    keys = ("material", "grid_cols", "grid_rows", "turned", "pad_grain", *PAPER_FIELDS)
    return tuple(getattr(box.item, k) for k in BOX_FIELDS) + tuple(getattr(box, k) for k in keys)


# ---------------------------------------------------------------- 박스 스펙 → 칼사이즈


@dataclass(frozen=True)
class KnifeCell:
    cols: int
    rows: int
    length: int
    width: int
    press: str | None  # dg / hl / out, 외주 한계도 넘으면 None
    swap: bool = False  # 시트가 장·폭을 바꿔 앉은 방향인가

    @property
    def shown(self) -> tuple[int, int]:
        """시트와 같은 방향으로 적은 칼사이즈."""
        return (self.width, self.length) if self.swap else (self.length, self.width)

    @property
    def up(self) -> int:
        return self.cols * self.rows

    def flipped(self) -> KnifeCell:
        """장·폭을 서로 바꾼 것."""
        return replace(self, length=self.width, width=self.length)


@dataclass(frozen=True)
class Knife:
    """박스 형태·사이즈·재질로 계산한 칼사이즈. message가 있으면 계산하지 못한 이유."""

    message: str = ""
    material: str = ""
    unit: KnifeCell | None = None  # 1조
    table: tuple[tuple[KnifeCell, ...], ...] = ()  # 줄 = 세로 조, 칸 = 가로 조
    picked: KnifeCell | None = None
    papers: tuple[PaperLine, ...] = ()  # 고른 배치에 맞는 종이
    warnings: tuple[str, ...] = ()
    turned: bool = False  # 고른 칼사이즈의 장·폭을 바꿨나


@dataclass(frozen=True)
class PaperLine:
    """칼사이즈에 맞는 종이: 필요한 시트 규격과, 그 시트를 뜨는 가장 싼 종이(정규격·변규격)."""

    key: str  # sheet / liner / back
    label: str  # 원지 / 원단 / 뒤 원지
    name: str
    size: str
    basis: str = ""  # 사는 종이와 단가 근거
    price: Decimal | None = None  # 원/매
    partner: str = ""  # 가장 싼 공급사. 같은 종이·단가면 함께


def paper_lines(
    db: Session, opt: QuoteOption, sizes: Sequence[tuple[int | None, int | None] | None]
) -> tuple[PaperLine, ...]:
    """sizes = (시트, 합지 원단, 뒤 원지) 규격."""
    first = "원단" if opt.production_type == "board" else "원지"
    out = []
    for w, label, size in zip(SHEETS, (first, "원단", "뒤 원지"), sizes, strict=True):
        if not size or not all(size):
            continue
        it: Item | None = getattr(opt, f"{w}_item")
        found = md.quote_price_options(db, it, SheetSize(*size))
        top = found[0] if found else None
        text = f"{size[0]}×{size[1]}"
        if top:
            same = [x for x in found if (x.per_sheet, x.label) == (top.per_sheet, top.label)]
            who = ", ".join(dict.fromkeys(x.partner.name for x in same))
            name = it.name if it else ""
            out.append(PaperLine(w, label, name, text, top.label, top.per_sheet, who))
        else:
            out.append(PaperLine(w, label, it.name if it else "", text))
    return tuple(out)


def _draft_spec(db: Session, box: QuoteBox, opt: QuoteOption) -> cutting.SheetSpec:
    """박스 재질로 본 시트 사양. 원지·원단을 아직 고르지 않았으면 재질로 짐작한다."""
    spec = sheet_spec(db, opt)
    flutes = cutting.material_flutes(cutting.SHAPES[box.item.box_type or ""], box.material or "")
    if not flutes:
        return replace(spec, paper=True, board=False)
    if box.board_item:
        return spec
    double = box.material == cutting.DOUBLE_E
    return replace(
        spec, paper=bool(box.paper_item) or double, board=True, back_paper=double,
        flute=flutes[0], double_wall=flutes[0] in ("EB", "BB", "BA"),
    )  # fmt: skip


def _material_of(shape: str, paper: Item | None, board: Item | None, back: Item | None) -> str:
    """재질을 고르지 않은 박스: 원지·원단으로 정한다. 형태에 없는 골이면 그 골을 그대로 돌려준다."""
    if board is None:
        return cutting.PAPER if paper else cutting.MATERIALS[shape][0]
    flute = cutting.flute_name(board.flute) or ""
    if flute == "E" and back and cutting.DOUBLE_E in cutting.MATERIALS[shape]:
        return cutting.DOUBLE_E
    for m in cutting.MATERIALS[shape]:
        if flute in cutting.material_flutes(shape, m):
            return m
    return flute


@dataclass(frozen=True)
class MaterialForm:
    """형태에서 고를 수 있는 재질과, 그 재질에 필요한 원지·원단 칸."""

    options: tuple[tuple[str, str], ...] = ()  # 비면 재질을 제한하지 않는 형태
    value: str = ""
    flutes: tuple[str, ...] | None = None  # 고를 수 있는 원단 골. None = 모두, () = 원단 없음
    double: bool = False  # 양면합지: 원지·뒤 원지 필수


def board_fits(flutes: tuple[str, ...] | None, board: Item) -> bool:
    return flutes is None or cutting.flute_name(board.flute) in flutes


def material_form(db: Session, values: Mapping[str, Any]) -> MaterialForm:
    shape = cutting.SHAPES.get(str(values.get("box_type") or ""))
    if shape is None:
        return MaterialForm()
    allowed = cutting.MATERIALS[shape]
    m = str(values.get("material") or "")
    if not m:
        m = _material_of(shape, *(_find(db, values.get(k)) for k in PAPER_FIELDS))
    if m not in allowed:
        m = allowed[0]
    return MaterialForm(
        tuple((x, cutting.material_label(shape, x)) for x in allowed),
        m,
        cutting.material_flutes(shape, m),
        m == cutting.DOUBLE_E,
    )


def _find(db: Session, code: Any) -> Item | None:
    return db.scalar(select(Item).where(Item.code == str(code))) if code else None


def _set_material(box: QuoteBox, material: str) -> None:
    """재질과 원지·원단이 서로 맞는지 확인하고 저장한다."""
    name = box.item.name
    shape = shape_of(box.item)
    if shape is None:
        box.material = box.back_item_id = box.back_item = None
        return
    m = material or _material_of(shape, box.paper_item, box.board_item, box.back_item)
    if m not in cutting.MATERIALS[shape]:
        can = ", ".join(cutting.material_label(shape, x) for x in cutting.MATERIALS[shape])
        raise BusinessError(
            f"{name}: 이 형태에서 쓸 수 없는 재질이에요.", f"고를 수 있는 재질: {can}"
        )
    label = cutting.material_label(shape, m)
    board = box.board_item
    if board is not None and not board_fits(cutting.material_flutes(shape, m), board):
        raise BusinessError(
            f"{name}: {board.name}은(는) 재질 「{label}」에 맞지 않아요.",
            "원단을 다시 골라 주세요.",
        )
    if m == cutting.DOUBLE_E:
        if box.paper_item_id is None or box.back_item_id is None:
            raise BusinessError(f"{name}: 양면합지는 앞 원지와 뒤 원지를 모두 골라 주세요.")
    else:
        box.back_item_id = box.back_item = None
    box.material = m


def knife(db: Session, values: Mapping[str, Any]) -> Knife:
    """화면에 넣은 값(박스 칸 이름 그대로)으로 칼사이즈 격자를 계산한다. 저장하지 않는다."""
    if not values.get("box_type"):
        return Knife("박스 형태를 골라 주세요.")
    try:
        dims = [_number(values.get(k), "규격(장·폭·고)") for k in ("length", "width", "height")]
    except BusinessError as e:
        return Knife(e.message)
    try:
        pick = tuple(int(values.get(k) or 0) for k in GRID_FIELDS)
    except ValueError:
        pick = (0, 0)
    k = _knife(str(values["box_type"]), dims, material_form(db, values).value, pick)
    if k.unit is None:
        return k
    try:
        box = _draft_box(db, values, 1)
    except BusinessError:  # 재질과 원지·원단이 아직 안 맞는다
        return _face_sheet(k, cutting.SHAPES[str(values["box_type"])], PAPER_ONLY)
    turned = _on(values.get("turned"))
    opt = _trial(box)
    spec = _draft_spec(db, box, opt)
    k = _face_sheet(k, shape_of(box.item) or "", spec)
    if (c := k.picked) is None:
        return k
    if spec.board and not spec.paper:
        opt.production_type = "board"
    press = cutting.print_press(c.length, c.width, spec)
    swap = cutting.swaps(shape_of(box.item) or "", c.length, c.width, press, spec) != turned
    sizes = cutting.sheet_sizes(c.length, c.width, press, spec, swap=swap)
    warn = tuple(cutting.sheet_warnings(sizes[0], press, spec))
    if turned:
        k, warn = replace(k, picked=c.flipped(), turned=True), (*warn, TURNED_NOTE)
    return replace(k, papers=paper_lines(db, opt, sizes), warnings=warn)


PAPER_ONLY = cutting.SheetSpec(paper=True, board=False)


def _face_sheet(k: Knife, shape: str, spec: cutting.SheetSpec) -> Knife:
    """칼사이즈마다 시트와 같은 방향인지 적어 둔다."""

    def cell(c: KnifeCell) -> KnifeCell:
        press = cutting.print_press(c.length, c.width, spec)
        return replace(c, swap=cutting.against_sheet(shape, c.length, c.width, press, spec))

    return replace(
        k,
        unit=cell(k.unit) if k.unit else None,
        table=tuple(tuple(cell(c) for c in r) for r in k.table),
        picked=cell(k.picked) if k.picked else None,
    )


def shown_blank(db: Session, opt: QuoteOption) -> tuple[int, int] | None:
    """안의 칼사이즈를 시트와 같은 방향으로 적은 것. 저장값은 박스를 펼친 방향 그대로다."""
    if not opt.blank_length or not opt.blank_width:
        return None
    size = (opt.blank_length, opt.blank_width)
    if opt.dieline_id:  # 칼선의 칼사이즈는 목형실이 적은 그대로
        return size
    try:
        if opt.nest:
            _a, _b, shape, spec = _pair_input(db, opt)
        else:
            shape, spec = shape_of(opt.boxes[0].item) or "", sheet_spec(db, opt)
    except BusinessError:
        return size
    turned = (size[1], size[0])
    length, width = turned if opt.turned else size
    press = cutting.print_press(length, width, spec)
    return turned if cutting.against_sheet(shape, length, width, press, spec) else size


TURNED_NOTE = "장·폭 크기를 맞바꿔서 종이의 결·골 방향도 바뀌었어요. 생산에서 확인해 주세요."


def _on(v: Any) -> bool:
    return str(v or "") in ("1", "True")


def _knife(
    box_type: str, dims: Sequence[Decimal | None], material: str, pick: tuple[int, ...]
) -> Knife:
    shape = cutting.SHAPES.get(box_type)
    if shape is None:
        return Knife(
            "이 형태는 칼사이즈를 계산하지 않아요. 안을 만든 뒤 조·시트를 직접 넣어 주세요."
        )
    kind = cutting.material_label(shape, material)
    if not all(dims[:2] if shape == "PAD" else dims):
        need = "장·폭을" if shape == "PAD" else "장·폭·고를 모두"
        return Knife(f"{need} 넣어 주세요.", kind)
    flutes = cutting.material_flutes(shape, material)
    try:
        b = cutting.blank(
            shape,
            *dims,
            flute=flutes[0] if flutes else None,
            both_sides=material == cutting.DOUBLE_E,
        )
    except cutting.CuttingError as e:
        return Knife(str(e), kind)

    def cell(m: int, n: int) -> KnifeCell:
        size = b.grid(m, n)
        return KnifeCell(m, n, *size, cutting.die_press(*size))

    span = range(1, cutting.MAX_GRID + 1)
    across = [m for m in span if cell(m, 1).press]
    down = [n for n in span if cell(1, n).press]
    table = tuple(tuple(cell(m, n) for m in across) for n in down)
    unit = cell(1, 1)
    if not table:
        return Knife("1조도 외주 톰슨 한계(1630×1180)를 넘어요.", kind, unit)
    found = next((c for r in table for c in r if (c.cols, c.rows) == pick and c.press), None)
    return Knife("", kind, unit, table, found)


def _set_spec(db: Session, box: QuoteBox, values: Mapping[str, Any]) -> None:
    """재질과 고른 배치를 저장한다. 칼사이즈는 다시 계산하고, 못 쓰는 배치면 비운다."""
    for w in ("paper", "board", "back"):
        setattr(box, f"{w}_item", _item(db, getattr(box, f"{w}_item_id")))
    _set_material(box, str(values.get("material", box.material) or ""))
    pick = (box.grid_cols or 0, box.grid_rows or 0)
    if "cols" in values:
        pick = tuple(
            int(v) if (v := str(values.get(k) or "")).isdigit() else 0 for k in GRID_FIELDS
        )
    it = box.item
    c = _knife(it.box_type or "", (it.length, it.width, it.height), box.material or "", pick).picked
    box.grid_cols, box.grid_rows = (c.cols, c.rows) if c else (None, None)
    turned = _on(values.get("turned")) if "cols" in values else bool(box.turned)
    box.turned = True if c and turned else None
    if c and turned:
        c = c.flipped()
    box.blank_length, box.blank_width = (c.length, c.width) if c else (None, None)


Pick = tuple[int | None, int | None, bool]  # 가로·세로 배치, 장·폭을 바꿨나


def box_picks(q: Quote) -> dict[int, Pick]:
    return {b.item_id: _pick(b) for b in q.boxes}


def _pick(x: QuoteBox | QuoteOption) -> Pick:
    return x.grid_cols, x.grid_rows, bool(x.turned)


def follow_boxes(db: Session, q: Quote, before: Mapping[int, Pick]) -> None:
    """박스에서 바꾼 배치를 안에 넣는다.

    시트가 비어 있는 안과, 지금까지 박스의 배치를 그대로 쓰던 안만. 다른 배치를 고른 안은 둔다."""
    now = box_picks(q)
    for opt in q.options:
        if len(opt.boxes) != 1 or opt.dieline_id:
            continue
        item_id = opt.boxes[0].item_id
        new, old = now[item_id], before.get(item_id)
        following = old and old[0] and old == _pick(opt)
        if not opt.sheet_length or (following and new != old):
            _use_box_pick(db, q, opt)


def _use_box_pick(db: Session, q: Quote, opt: QuoteOption) -> None:
    box = next(b for b in q.boxes if b.item_id == opt.boxes[0].item_id)
    shape = shape_of(box.item)
    if not box.grid_cols or not opt.sheet_item_id or not opt.production_type or not shape:
        return
    spec = sheet_spec(db, opt)
    try:
        found = cutting.candidates(_blank(box.item, shape, spec), shape, spec)
    except cutting.CuttingError:
        return
    pick = (box.grid_cols, box.grid_rows)
    c = next((c for c in found if (c.cols, c.rows) == pick), None)
    if c:
        before = _before(db, opt)
        _apply(opt, cutting.flip(c, shape, spec) if box.turned else c, turned=bool(box.turned))
        _refill(db, opt, before)
        db.flush()


def follow_nest(db: Session, q: Quote, old: Nest, new: Nest) -> None:
    """합판 배치를 바꾸면 그 배치를 쓰던 안도 바꾼다."""
    if old != new:
        for opt in q.options:
            if len(opt.boxes) == 2 and saved_nest(opt) == old:
                apply_gang(db, q, opt, new)


Layout = cutting.Candidate | cutting.PairCandidate


def layout_now(db: Session, opt: QuoteOption) -> Layout | None:
    """안에 저장한 배치를 지금 박스 규격·재질·인쇄로 다시 계산한 것."""
    if opt.nest:
        return _nested_now(db, opt)
    if not opt.grid_cols or len(opt.boxes) != 1:
        return None
    item = opt.boxes[0].item
    shape = shape_of(item)
    if not shape:
        return None
    spec = sheet_spec(db, opt)
    try:
        found = cutting.candidates(_blank(item, shape, spec), shape, spec)
    except cutting.CuttingError:
        return None
    grid = (opt.grid_cols, opt.grid_rows)
    c = next((c for c in found if (c.cols, c.rows) == grid), None)
    return cutting.flip(c, shape, spec) if c and opt.turned else c


def follow_spec(db: Session, opt: QuoteOption, old: Layout | None) -> None:
    """박스 규격·재질·인쇄가 바뀌면 같은 배치로 칼사이즈와 종이 규격을 다시 계산한다.

    old = 저장하기 전에 계산한 것. 박스 화면에서 직접 고친 종이 규격은 둔다. 비우면 계산값."""
    now = layout_now(db, opt)
    if now is None:
        return
    before = _before(db, opt)
    stale = old is None or (opt.blank_length, opt.blank_width) != (
        old.blank_length, old.blank_width,
    )  # fmt: skip
    opt.blank_length, opt.blank_width = now.blank_length, now.blank_width
    for w, (item, _p, length, width) in SHEETS.items():
        size, was = getattr(now, w), getattr(old, w) if old else None
        got = (getattr(opt, length), getattr(opt, width))
        if size and getattr(opt, item) and (stale or got in ((None, None), was)):
            setattr(opt, length, size[0])
            setattr(opt, width, size[1])
    _refill(db, opt, before)
    db.flush()


def remove_box(db: Session, q: Quote, box: QuoteBox) -> None:
    _editable(q)
    used = [o.name for o in q.options if any(ob.item_id == box.item_id for ob in o.boxes)]
    if used:
        raise BusinessError(
            f"{box.item.name}은(는) 안({', '.join(used)})에 있어요.", "안에서 먼저 빼 주세요."
        )
    if pads := pads_of(q, box.item_id):
        raise BusinessError(
            f"{box.item.name}에 넣는 패드({', '.join(x.name for x in pads)})가 있어요.",
            "패드에서 넣을 박스를 먼저 바꿔 주세요.",
        )
    ds = dielines.of_quote(db, q.id)
    if ds is not None and any(b.item_id == box.item_id for b in ds.boxes):
        raise BusinessError(f"{box.item.name}은(는) 칼선 {ds.code}의 박스예요.")
    if (comp := _pad_comp(db, box.item)) is not None:
        md.delete_component(db, comp)
    box.item.is_active = False
    q.boxes.remove(box)
    db.flush()
    audit.record(db, "remove_box", "quote", q.id, summary=f"{q.code} 박스 {box.item.code}")


def box_filled(row: Mapping[str, Any]) -> bool:
    return any(str(row.get(k) or "").strip() for k in (*BOX_FIELDS, *PAPER_FIELDS))


def nameless(row: Mapping[str, Any]) -> bool:
    """값을 넣었는데 제품명이 빈 박스."""
    return box_filled(row) and not str(row.get("name") or "").strip()


def check_names(rows: Sequence[Mapping[str, Any]]) -> None:
    """제품명이 빈 박스가 몇 번째인지 알려 준다."""
    left = [f"{i}번째" for i, r in enumerate(rows, 1) if nameless(r)]
    if left:
        raise BusinessError(f"{', '.join(left)} 박스의 제품명을 넣어 주세요.")


def register_quote(
    db: Session,
    values: Mapping[str, Any],
    boxes: Sequence[Mapping[str, Any]],
    *,
    dieline: Mapping[str, Any] | None = None,
) -> Quote:
    """견적 등록: 고객 + 박스들. dieline을 주면 「칼선 의뢰 함께」(박스 모두)."""
    check_names(boxes)
    rows = [b for b in boxes if box_filled(b)]
    if not rows:
        raise BusinessError("박스를 하나 이상 넣어 주세요.")
    q = svc.create_quote(db, dict(values))
    made = [(add_box(db, q, b), b) for b in rows]
    link_pads(db, q, {x.item_id: b for x, b in made})
    if dieline is not None:
        request_dieline(db, q, [b.item_id for b in q.boxes], dieline)
    return q


def request_dieline(
    db: Session, q: Quote, item_ids: Iterable[int], values: Mapping[str, Any] | None = None
) -> Any:
    """칼선 의뢰 (영업): 고른 견적 박스로. 견적 하나 = 칼선 하나."""
    from app.domain.sales import request as req_svc

    ids = set(item_ids)
    items = [b.item for b in q.boxes if b.item_id in ids]
    return req_svc.create_dieline_request_for(db, q, items, dict(values or {}))


# ================================================================ 견적 안


def _option(q: Quote, option_id: int) -> QuoteOption:
    opt = next((o for o in q.options if o.id == option_id), None)
    if opt is None:
        raise NotFoundError("견적 안을 찾을 수 없어요.")
    return opt


def _copy(src: QuoteOption, dst: QuoteOption) -> QuoteOption:
    """안 내용 복사 (계산 결과·확정은 빼고)."""
    for k in OPTION_FIELDS:
        setattr(dst, k, getattr(src, k))
    dst.sheet_item, dst.liner_item, dst.back_item = src.sheet_item, src.liner_item, src.back_item
    for ob in src.boxes:
        nb = QuoteOptionBox(
            seq=ob.seq,
            item_id=ob.item_id,
            up=ob.up,
            allocation_ratio=ob.allocation_ratio,
            component_unit_cost=ob.component_unit_cost,
            prep_cost=ob.prep_cost,
            prep_billing=ob.prep_billing,
            bundle_qty=ob.bundle_qty,
            pallet_bundles=ob.pallet_bundles,
        )
        nb.item = ob.item
        nb.prep_fees = [
            PrepFee(kind=f.kind, amount=f.amount, seq=f.seq, name=f.name) for f in ob.prep_fees
        ]
        dst.boxes.append(nb)
    for p in src.processes:
        np = QuoteOptionProcess(
            seq=p.seq,
            process_code=p.process_code,
            process_detail_id=p.process_detail_id,
            item_id=p.item_id,
            is_outsourced=p.is_outsourced,
            partner_id=p.partner_id,
            loss_rate=p.loss_rate,
            unit_price=p.unit_price,
            on_back=p.on_back,
            custom_name=p.custom_name,
            custom_basis=p.custom_basis,
        )
        np.process, np.detail, np.item = p.process, p.detail, p.item
        dst.processes.append(np)
    for x in src.extras:
        dst.extras.append(
            QuoteOptionExtra(
                seq=x.seq,
                item_id=x.item_id,
                name=x.name,
                basis=x.basis,
                unit_price=x.unit_price,
                part_id=x.part_id,
            )
        )
    for d in src.pads:
        nd = QuoteOptionPad(**{k: getattr(d, k) for k in PAD_FIELDS})
        nd.sheet_item = d.sheet_item
        dst.pads.append(nd)
    return dst


def add_option(
    db: Session,
    q: Quote,
    *,
    copy_from: QuoteOption | None = None,
    boxes: Sequence[QuoteBox] | None = None,
) -> QuoteOption:
    """[안 더하기]: copy_from을 주면 그 안을 복사한다. 아니면 박스(boxes, 없으면 모두) 1조."""
    _editable(q)
    if not q.boxes:
        raise BusinessError("견적 박스를 먼저 넣어 주세요.")
    seq = max((o.seq for o in q.options), default=0) + 1
    opt = QuoteOption(name=f"안 {seq}", seq=seq)
    if copy_from is not None:
        _copy(copy_from, opt)
    else:
        for k in ("sheet_price", "liner_price", "back_price"):
            setattr(opt, k, ZERO)
        opt.sabari = False
        chosen = q.boxes if boxes is None else boxes
        _papers_from_boxes(chosen, opt)
        opt.freight = setting.get(db, setting.QUOTE_FREIGHT)
        opt.plate_price = ZERO  # recalc_option이 채운다
        for b in chosen:
            ob = QuoteOptionBox(
                seq=b.seq, item_id=b.item_id, up=1, prep_billing="separate", allocation_ratio=1,
                component_unit_cost=ZERO, prep_cost=ZERO,
            )  # fmt: skip
            ob.item = b.item
            _start_pack(q, ob)
            opt.boxes.append(ob)
        _set_processes(db, opt, suggest_processes(db, opt))
    q.options.append(opt)
    db.flush()
    if copy_from is None and len(opt.boxes) == 1:
        _use_box_pick(db, q, opt)
    recalc_option(db, q, opt)
    note = f" ← {copy_from.name}" if copy_from else ""
    audit.record(db, "add_option", "quote", q.id, summary=f"{q.code} {opt.name}{note}")
    return opt


def _papers_from_boxes(boxes: Sequence[QuoteBox], opt: QuoteOption) -> None:
    """새 안의 처음 원지/원단: 첫 박스에서 고른 것."""
    b = next((b for b in boxes if b.paper_item_id or b.board_item_id), None)
    if b is None:
        return
    if b.paper_item_id and b.board_item_id:
        opt.production_type = "paper_board"
        opt.liner_item_id, opt.liner_item = b.board_item_id, b.board_item
    else:
        opt.production_type = "paper" if b.paper_item_id else "board"
    opt.sheet_item_id = b.paper_item_id or b.board_item_id
    opt.sheet_item = b.paper_item if b.paper_item_id else b.board_item
    opt.back_item_id, opt.back_item = b.back_item_id, b.back_item


def _sheet_state(opt: QuoteOption, which: str) -> tuple[int | None, SheetSize, Decimal]:
    item, price, length, width = SHEETS[which]
    return (
        getattr(opt, item),
        SheetSize(getattr(opt, length), getattr(opt, width)),
        getattr(opt, price) or ZERO,
    )


@dataclass(frozen=True)
class _Before:
    """저장 전 자재. 단가를 기준 단가로 다시 채울지 정할 때 본다."""

    sheets: dict[str, tuple[int | None, SheetSize, Decimal]]
    auto: dict[str, bool]  # 지금 단가가 기준 단가인가 (손으로 고치지 않았나)


def _before(db: Session, opt: QuoteOption) -> _Before:
    sheets = {w: _sheet_state(opt, w) for w in SHEETS}
    auto = {
        w: not price or sheet_unit_price(db, _item(db, item), size) == price
        for w, (item, size, price) in sheets.items()
    }
    return _Before(sheets, auto)


def _item(db: Session, item_id: int | None) -> Item | None:
    return db.get(Item, item_id) if item_id else None


def _refill(db: Session, opt: QuoteOption, before: _Before) -> None:
    """자재·시트 규격이 바뀌면 기준 단가로 다시 채운다. 손으로 고친 단가는 자재가
    바뀔 때만 다시 채운다."""
    for w, (old_item, old_size, old_price) in before.sheets.items():
        item, size, price = _sheet_state(opt, w)
        name = SHEETS[w][1]
        if item is None:
            setattr(opt, name, ZERO)
        elif price == old_price and (
            item != old_item or (before.auto[w] and (size != old_size or not price))
        ):
            setattr(opt, name, sheet_unit_price(db, _item(db, item), size))
    _set_plate(db, opt)


def _set_plate(db: Session, opt: QuoteOption) -> None:
    """판비 = 도수 합 × 판 단가. 영업이 고친 단가가 없으면 판형(대국전·하드롱)의 기준 단가."""
    fixed = opt.plate_fixed
    opt.plate_price = fixed if fixed is not None else plate_standard(db, opt)


def plate_standard(db: Session, opt: QuoteOption) -> Decimal:
    return md.plate_price(db, plate_press(db, opt)).total


def sheet_unit_price(db: Session, item: Item | None, size: SheetSize) -> Decimal:
    """사는 크기로 계산한 가장 싼 공급사의 매당 단가. 없으면 0원."""
    found = md.quote_price_options(db, item, size)
    if not found:
        return ZERO
    # 저장하는 자리(넷째)에 맞춘다. 아니면 다시 읽었을 때 직접 고친 단가로 보인다
    return found[0].per_sheet.quantize(PRICE_STEP, ROUND_HALF_UP)


def price_missing(db: Session, item: Item, size: SheetSize) -> str:
    """시트 단가를 못 찾은 이유."""
    if md.standard_prices(db, item, size, quote=True):
        return f"{item.name}: {size.text}가 들어가는 규격이 없어요. 단가를 직접 넣어 주세요."
    return f"{item.name}: 표준 단가가 없어요. 단가를 직접 넣어 주세요."


def sheet_standard(db: Session, opt: QuoteOption, which: str) -> Decimal:
    """이 자재·규격의 기준 단가 (원/매)."""
    item, size, _price = _sheet_state(opt, which)
    return sheet_unit_price(db, _item(db, item), size)


def update_option(
    db: Session,
    q: Quote,
    opt: QuoteOption,
    values: Mapping[str, Any],
    *,
    boxes: Sequence[tuple[int, int]] | None = None,
    processes: Sequence[Mapping[str, Any]] | None = None,
    extras: Sequence[Mapping[str, Any]] | None = None,
    pads: Sequence[Mapping[str, Any]] | None = None,
) -> QuoteOption:
    """안 저장: 칸 · 박스 구성(박스·조) · 공정 · 부속·포장."""
    _editable(q)
    before, state = _before(db, opt), _state(opt)
    old_grid = (opt.grid_cols, opt.grid_rows)
    old_items = {ob.item_id for ob in opt.boxes}
    for k, v in values.items():
        if k == "name":
            name = str(v or "").strip()
            if not name:
                raise BusinessError("안 이름을 넣어 주세요.")
            opt.name = name
        elif k in OPTION_FIELDS:
            setattr(opt, k, ZERO if v is None and k in SHEET_PRICES else v)
    if opt.production_type != "paper_board":  # 합지 원단은 원지+원단일 때만
        opt.liner_item_id = opt.liner_length = opt.liner_width = None
    if opt.back_item_id is None:
        opt.back_length = opt.back_width = None
    for w in SHEETS:
        setattr(opt, f"{w}_item", _item(db, _sheet_state(opt, w)[0]))
    _check_option(opt)
    if boxes is not None:
        ups = [(ob.item_id, ob.up) for ob in opt.boxes]
        _set_boxes(q, opt, boxes)
        # 첫 박스가 처음 기준이라 비워 둔다. 이 안에서 뺀 박스도 기준이 될 수 없다
        if opt.base_item_id not in {ob.item_id for ob in opt.boxes[1:]}:
            opt.base_item_id = None
        now = [(ob.item_id, ob.up) for ob in opt.boxes]
        # 조를 손으로 바꾸면 제안한 배치·칼사이즈는 맞지 않는다
        if now != ups and (opt.grid_cols, opt.grid_rows) == old_grid:
            opt.grid_cols = opt.grid_rows = opt.blank_length = opt.blank_width = None
            opt.nest = opt.turned = opt.dieline_id = None
    if processes is not None:
        added = {ob.item_id for ob in opt.boxes} - old_items
        _set_processes(db, opt, _with_new_boxes(db, opt, processes, added))
    elif not opt.processes and opt.production_type:
        _set_processes(db, opt, suggest_processes(db, opt))
    if extras is not None:
        _set_extras(db, opt, extras)
    if pads is not None:
        _set_pads(db, opt, pads)
    _refill(db, opt, before)
    for w, (_i, price, _l, _w) in SHEETS.items():  # 단가를 비우면 기준 단가
        if price in values and values[price] is None:
            setattr(opt, price, sheet_standard(db, opt, w))
    opt.sabari = any(p.process_code == "OP09" for p in opt.processes)
    db.flush()
    if _state(opt) != state:
        audit.record(db, "update_option", "quote", q.id, summary=f"{q.code} {opt.name}")
    return opt


def _check_option(opt: QuoteOption) -> None:
    if opt.production_type not in (None, *md_rules.PRODUCTION_TYPE):
        raise BusinessError("원지·원단 조합을 목록에서 골라 주세요.")
    if any(m not in (None, *md_rules.PRINT_METHOD) for m in (opt.print_method, opt.back_method)):
        raise BusinessError("인쇄 방식은 옵셋·UV·플렉소·무지 중 하나예요.")
    if opt.press not in (None, cutting.DG, cutting.HL):
        raise BusinessError("판형은 대국전·하드롱 중 하나예요.")
    want = {"sheet": "S" if opt.production_type == "board" else "P", "liner": "S", "back": "P"}
    for w, cat in want.items():
        it: Item | None = getattr(opt, f"{w}_item")
        if it is not None and opt.production_type and it.category != cat:
            kind = "원지" if cat == "P" else "원단"
            raise BusinessError(f"{SHEET_LABEL[w]} 칸에는 {kind}를 골라 주세요: {it.name}")
    if any((getattr(opt, k) or 0) < 0 for k in COLOR_FIELDS):
        raise BusinessError("도수는 0 이상이어야 해요.")
    if any((getattr(opt, k) or 0) < 0 for k in SHEET_PRICES) or (opt.plate_fixed or 0) < 0:
        raise BusinessError("단가는 0 이상이어야 해요.")
    if opt.ratio_basis not in (None, *RATIO_BASIS):
        raise BusinessError("비용 나누는 기준은 조 수 또는 사이즈예요.")
    if (opt.freight or 0) < 0:
        raise BusinessError("운송비는 0 이상이어야 해요.")
    for w, (_i, _p, length, width) in SHEETS.items():
        a, b = getattr(opt, length), getattr(opt, width)
        if (a is None) != (b is None):
            raise BusinessError(f"{SHEET_LABEL[w]} 규격은 장·폭을 함께 넣어 주세요.")
        if a is not None and (a <= 0 or b <= 0):
            raise BusinessError(f"{SHEET_LABEL[w]} 규격은 0보다 커야 해요.")


def _check_pads(q: Quote, opt: QuoteOption, want: set[int]) -> None:
    """패드가 든 합판은 박스 하나와 그 박스의 패드 하나까지."""
    items = [b.item for b in q.boxes if b.item_id in want]
    pads = [x for x in items if is_pad(x)]
    if not pads or len(items) < 2:
        return
    boxes = [x for x in items if not is_pad(x)]
    if len(pads) != 1 or len(boxes) != 1:
        raise BusinessError(f"{opt.name}: 패드 합판은 박스 하나와 패드 하나까지 할 수 있어요.")
    if pad_info(pads[0]).parent_id not in (None, boxes[0].id):
        raise BusinessError(f"{opt.name}: 패드는 넣을 박스와만 합판할 수 있어요.")


def _set_boxes(q: Quote, opt: QuoteOption, rows: Sequence[tuple[int, int]]) -> None:
    """박스 구성: (견적 박스 품목, 조). 조가 0이면 이 안에서 뺀다."""
    quote_items = {b.item_id: b for b in q.boxes}
    want: dict[int, int] = {}
    for item_id, up in rows:
        if item_id not in quote_items:
            raise BusinessError("이 견적의 박스만 안에 넣을 수 있어요.")
        if up < 0:
            raise BusinessError("조는 0 이상이어야 해요.")
        if up:
            want[item_id] = up
    if not want:
        raise BusinessError("안에 박스를 하나 이상 넣어 주세요.")
    keep = {ob.item_id: ob for ob in opt.boxes}
    _check_pads(q, opt, set(want))
    grown = len(want) > 1 and not want.keys() <= keep.keys()  # 새로 합판이 된다
    if grown and (why := papers_differ([quote_items[i] for i in want])):
        raise BusinessError(f"{opt.name}: {why}", SAME_PAPER_HINT)
    new: list[QuoteOptionBox] = []
    for item_id, up in want.items():
        ob = keep.get(item_id)
        if ob is None:
            ob = QuoteOptionBox(
                item_id=item_id, prep_billing="separate", component_unit_cost=ZERO, prep_cost=ZERO
            )
            ob.item = quote_items[item_id].item
            _start_pack(q, ob)
        ob.seq, ob.up = quote_items[item_id].seq, up
        new.append(ob)
    opt.boxes[:] = sorted(new, key=lambda ob: ob.seq)
    opt.processes[:] = [p for p in opt.processes if p.item_id is None or p.item_id in want]
    opt.extras[:] = [x for x in opt.extras if x.item_id is None or x.item_id in want]
    opt.pads[:] = [x for x in opt.pads if x.item_id in want]


def _set_processes(db: Session, opt: QuoteOption, rows: Sequence[Mapping[str, Any]]) -> None:
    """공정 목록 바꾸기. item_id = 박스 공정, 비우면 시트 공정. on_back = 뒤 원지·뒷면."""
    box_items = {ob.item_id: ob.item for ob in opt.boxes}
    out: list[QuoteOptionProcess] = []
    for i, r in enumerate(rows, start=1):
        code = str(r.get("process_code") or "").strip().upper()
        if not code or code == md_rules.PLATE_PROCESS:  # 판비는 도수로 계산한다
            continue
        proc = db.get(Process, code)
        if proc is None:
            raise BusinessError(f"없는 공정이에요: {code}")
        detail_id = r.get("process_detail_id") or None
        detail = db.get(ProcessDetail, int(detail_id)) if detail_id else None
        if detail_id and (detail is None or detail.process_code != code):
            raise BusinessError(f"{proc.name}의 세부 공정이 아니에요.")
        item_id = r.get("item_id") or None
        if item_id is not None and int(item_id) not in box_items:
            # 이 안에서 막 뺀 박스의 공정은 함께 뺀다
            continue
        up = r.get("unit_price")
        if up is not None and up < 0:
            raise BusinessError("공정 단가는 0 이상이어야 해요.")
        p = QuoteOptionProcess(
            seq=i * 10,
            process_code=code,
            process_detail_id=detail.id if detail else None,
            item_id=int(item_id) if item_id else None,
            is_outsourced=bool(r.get("is_outsourced")),
            partner_id=r.get("partner_id") or None,
            loss_rate=r.get("loss_rate"),
            unit_price=up,
            on_back=bool(r.get("on_back")),
            custom_name=r.get("custom_name") or None,
            custom_basis=r.get("custom_basis") or None,
        )
        p.process, p.detail = proc, detail
        p.item = box_items[int(item_id)] if item_id else None
        out.append(p)
    opt.processes[:] = out


def _set_extras(db: Session, opt: QuoteOption, rows: Sequence[Mapping[str, Any]]) -> None:
    """부속과 카톤(basis = pack). 기준·단가를 비우면 부속품 단가(material_price)·카톤 단가."""
    stock = {p.id: p for p in md.parts(db)}
    box_items = {ob.item_id for ob in opt.boxes}
    out: list[QuoteOptionExtra] = []
    for i, r in enumerate(rows, start=1):
        std = stock.get(r.get("part_id") or 0)
        if r.get("part_id") and std is None:  # 이제 쓰지 않는 부속품: 넣어 둔 이름으로 남긴다
            old = next((x for x in opt.extras if x.part_id == r["part_id"]), None)
            if old is None:
                raise BusinessError("부속품을 목록에서 골라 주세요.")
            r = {**r, "name": old.name, "basis": r.get("basis") or old.basis}
        name = std.name if std else str(r.get("name") or "").strip()
        if not name:
            raise BusinessError("부속 이름을 넣어 주세요.")
        basis = r.get("basis") or (std.basis if std else "ea")
        if basis not in md_rules.EXTRA_BASIS:
            raise BusinessError("부속 기준을 목록에서 골라 주세요.")
        price = r.get("unit_price")
        if price is None:
            price = carton_price(db) if basis == "pack" else (std.price if std else None) or ZERO
        if price < 0:
            raise BusinessError("부속·카톤 단가는 0 이상이어야 해요.")
        item_id = r.get("item_id")
        if item_id is not None and item_id not in box_items:
            continue
        out.append(
            QuoteOptionExtra(
                seq=i * 10,
                item_id=item_id,
                name=name,
                basis=basis,
                unit_price=price,
                part_id=r.get("part_id"),
            )
        )
    opt.extras[:] = out


CARTON = "카톤박스"


def carton_price(db: Session) -> Decimal:
    """카톤 하나의 처음 단가 (운영 설정)."""
    return setting.get(db, setting.QUOTE_CARTON_PRICE)


def _pad_layout(
    db: Session, it: Item, length: int, width: int
) -> tuple[int, tuple[int, int], Decimal] | None:
    """속지를 한 장당 가장 싸게 앉히는 (조, 시트, 매당 단가). 단가를 못 찾으면 None."""
    mix = db.get(CodeValue, ("mix", it.mix)) if it.mix else None
    spec = cutting.SheetSpec(
        paper=it.category == "P", board=it.category == "S", flute=it.flute,
        double_wall=sheet_fit.is_double_wall(mix.name if mix else None),
    )  # fmt: skip
    best: tuple[Decimal, int, tuple[int, int], Decimal] | None = None
    for m in range(1, PAD_MAX_UP + 1):
        for n in range(1, PAD_MAX_UP // m + 1):
            press = cutting.die_press(length * m, width * n)
            # 대국전 톰슨기에 맞춘다. 한 장이 그보다 크면 한 장만
            if press is None or (press != cutting.DG and m * n > 1):
                continue
            size = cutting.sheet_sizes(length * m, width * n, press, spec, swap=False)[0]
            price = sheet_unit_price(db, it, SheetSize(*size))
            if price and (best is None or (price / (m * n), m * n) < best[:2]):
                best = (price / (m * n), m * n, size, price)
    return best[1:] if best else None


def _set_pads(db: Session, opt: QuoteOption, rows: Sequence[Mapping[str, Any]]) -> None:
    """박스 속지·패드. 종이와 크기가 그대로면 전에 계산한 시트와 단가를 쓴다."""
    names = {ob.item_id: ob.item.name for ob in opt.boxes}
    kept = {(d.sheet_item_id, d.length, d.width): d for d in opt.pads if d.up}
    out: list[QuoteOptionPad] = []
    for i, r in enumerate(rows, start=1):
        source = r.get("source")
        if not source:
            continue
        if source not in md_rules.PAD_SOURCE:
            raise BusinessError("속지는 제작이나 구매 중에서 골라 주세요.")
        name = str(r.get("name") or "").strip() or "속지"
        item_id = r.get("item_id") or opt.boxes[0].item_id
        if item_id not in names:
            continue
        per_box, price = r.get("per_box"), r.get("unit_price") or ZERO
        per_box = 1 if per_box is None else per_box
        if per_box < 1:
            raise BusinessError(f"{name}: 박스당 장수는 1 이상이어야 해요.")
        if price < 0:
            raise BusinessError(f"{name}: 단가는 0 이상이어야 해요.")
        pad = QuoteOptionPad(
            seq=i * 10, item_id=item_id, name=name, source=source, per_box=per_box,
            unit_price=price, sheet_price=ZERO,
        )  # fmt: skip
        length, width = r.get("length"), r.get("width")
        pad.length, pad.width = length, width
        if any(x is not None and x <= 0 for x in (pad.length, pad.width)):
            raise BusinessError(f"{name}: 크기는 0보다 커야 해요.")
        it = item_by_code(db, r.get("sheet_item"), f"{name} 종이") if source == "make" else None
        if it is not None:
            pad.sheet_item_id, pad.sheet_item = it.id, it
        if it is not None and length and width:
            old = kept.get((it.id, length, width))
            found = (
                (old.up, (old.sheet_length, old.sheet_width), old.sheet_price)
                if old
                else _pad_layout(db, it, length, width)
            )
            if found:
                pad.up, (pad.sheet_length, pad.sheet_width), pad.sheet_price = found
        out.append(pad)
    opt.pads[:] = out


def _pads(opt: QuoteOption, ob: QuoteOptionBox) -> list[quote_calc.Pad]:
    return [
        quote_calc.Pad(d.name, d.per_box, d.unit_price, d.up or 0, d.sheet_price)
        for d in opt.pads
        if d.item_id == ob.item_id
    ]


def _pad_note(d: quote_calc.Pad, qty: int) -> str:
    n = qty * d.per_box
    if not d.up:
        return f"{n:,}장 × {d.price:,.2f}원"
    text = f"종이 {d.sheets(qty):,}매({d.up}조) × {d.sheet_price:,.2f}원"
    return text + (f" + 가공 {n:,}장 × {d.price:,.2f}원" if d.price else "")


def hand_glue(db: Session, item: Item) -> bool:
    """B형이고 장+폭이 크면 수접 (box_cals autoHandGlue)."""
    shape = shape_of(item) or ""
    over = setting.get(db, setting.HAND_GLUE_OVER)
    return shape.startswith("B_") and (item.length or 0) + (item.width or 0) > over


def suggest_processes(db: Session, opt: QuoteOption) -> list[dict[str, Any]]:
    """사양으로 공정 처음 값: 표준 공정 순서 + 인쇄 방식. 코팅·후가공은 영업이 더한다.
    뒤 원지가 있으면 원지만이어도 합지, 큰 B형은 수접."""
    tpl = md.template_for(db, opt.production_type, opt.sabari)
    if tpl is None:
        return []
    procs = {p.code: p for p in md.processes(db)}
    after_split = {c for c, p in procs.items() if p.after_split}
    steps = md.parse_steps(tpl.steps)
    if opt.back_item_id and "OP04" not in steps:
        steps.insert(steps.index("OP05") if "OP05" in steps else len(steps), "OP04")
    ids = {(d.process_code, d.code): d.id for d in md.details(db)}
    known = ("OP09", *md_rules.QUOTE_PROCESSES)
    out: list[dict[str, Any]] = []
    for st in routing_calc.suggest(
        steps,
        routing_calc.parse_outsourced(tpl.outsourced_steps),
        print_method=opt.print_method,
        coatings=(),
        finishes=(),
        assembly=False,
        component=False,
        after_split=after_split,
    ):
        if st.process_code not in procs or st.process_code not in known:
            continue  # 판비는 도수로 계산하고, 탈지·조립은 담당자가 켠다
        detail_id = ids.get((st.process_code, st.detail or "")) or md.default_detail_id(
            db, st.process_code, opt.print_method
        )
        row = {
            "process_code": st.process_code,
            "process_detail_id": detail_id,
        }
        if st.process_code not in after_split:
            out.append(row)
            if st.process_code == "OP01" and faces(opt)[1].total:
                out.append(_print_row(db, opt.back_method or opt.print_method or "", True))
            continue
        for ob in opt.boxes:
            if is_pad(ob.item):  # 패드는 붙이지 않는다
                continue
            big = st.process_code == "OP07" and hand_glue(db, ob.item)
            out.append(
                {
                    **row,
                    "item_id": ob.item_id,
                    "process_detail_id": ids.get(("OP07", "HAND")) if big else detail_id,
                }
            )
    return out


def _with_new_boxes(
    db: Session, opt: QuoteOption, rows: Sequence[Mapping[str, Any]], added: set[int]
) -> list[Mapping[str, Any]]:
    """안에 새로 넣은 박스(0조 → 1조 이상)의 접착을 표준 공정대로 더한다.
    박스마다 하는 공정이라 없으면 그 박스 원가에서 접착비가 빠진다."""
    out = list(rows)
    if not added:
        return out
    order = {p.code: p.sort_order for p in md.processes(db)}
    items = {ob.item_id: ob.item for ob in opt.boxes}
    build = next((r for r in out if r["process_code"] == "OP10" and r.get("item_id")), None)
    more = [{**build, "item_id": i} for i in added if not is_pad(items[i])] if build else []
    for new in [*suggest_processes(db, opt), *more]:
        code = new["process_code"]
        if new.get("item_id") not in added:
            continue
        if any(r["process_code"] == code and r.get("item_id") in (None, "") for r in out):
            continue  # 모든 박스에 하는 줄이 이미 있다
        at = [i for i, r in enumerate(out, 1) if order.get(r["process_code"], 0) <= order[code]]
        out.insert(max(at, default=0), new)
    return out


def _print_row(db: Session, method: str, back: bool) -> dict[str, Any]:
    detail = md._detail_id(db, "OP01", routing_calc.PRINT_DETAIL[method])
    return {"process_code": "OP01", "process_detail_id": detail, "on_back": back}


@dataclass(frozen=True)
class Finish:
    """후가공 한 줄. detail_id가 비면 직접 이름을 넣은 것."""

    detail_id: int | None = None
    price: Decimal | None = None
    item_id: int | None = None  # 합판에서 이 박스에만
    name: str = ""
    basis: str = "sheet"


@dataclass(frozen=True)
class ProcessForm:
    """견적 시트의 공정 고르기 (box_cals 화면과 같은 구성).

    인쇄 2개, 코팅 2개, 후가공 여러 개, 합지·톰슨은 안에 한 번, 접착은 박스마다 한 번."""

    uv: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())  # 인쇄 1·2의 UV 옵션 코드
    coatings: tuple[int, ...] = ()
    finishes: tuple[Finish, ...] = ()
    lamination: bool = False
    thomson: bool = False
    glue: dict[int, tuple[int, Decimal | None]] = field(
        default_factory=dict
    )  # 박스 품목 → 방식·단가
    # 영업이 고친 단가: print-0·1, uv-<0·1>-<코드>, coat-1·2, punch, lam, thomson (없으면 기준 단가)
    prices: Mapping[str, Decimal | None] = field(default_factory=dict)
    others: Mapping[str, Decimal | None] = field(default_factory=dict)  # 탈지·싸바리·조립 → 단가


def _slot(code: str, detail: str, back: bool, item_id: int | None, seen: dict[str, int]) -> str:
    """공정 한 줄이 들어가는 화면 칸. 코팅·후가공은 나온 순서로 번호를 붙인다."""
    if code == "OP01":
        return f"print-{int(back)}"
    if code == "OP02" and detail in md_rules.UV_OPTIONS:
        return f"uv-{int(back)}-{detail}"
    if code in ("OP02", "OP03"):
        seen[code] = seen.get(code, 0) + 1
        return f"{'coat' if code == 'OP02' else 'pp'}-{seen[code]}"
    if code == "OP07":
        return f"gl-{item_id}"
    return {"OP04": "lam", "OP05": "punch" if detail == "PUNCH" else "thomson"}.get(code, code)


def needs_lamination(opt: QuoteOption) -> bool:
    return bool(opt.back_item_id or opt.production_type == "paper_board")


def read_processes(db: Session, opt: QuoteOption, *, fill: bool = True) -> ProcessForm:
    """저장한 공정 → 화면. fill이면 공정이 빈 안에 표준 공정을 골라 보인다."""
    codes = {d.id: d.code for d in md.details(db)}
    rows: list[dict[str, Any]] = [
        {
            "process_code": p.process_code, "process_detail_id": p.process_detail_id,
            "item_id": p.item_id, "unit_price": p.unit_price, "on_back": p.on_back,
            "custom_name": p.custom_name, "custom_basis": p.custom_basis,
        }
        for p in opt.processes
    ]  # fmt: skip
    if not rows and fill:
        rows = suggest_processes(db, opt)
    uv: tuple[list[str], list[str]] = ([], [])
    coats, finishes, glue = [], [], {}
    prices: dict[str, Decimal | None] = {}
    seen: dict[str, int] = {}
    for r in rows:
        detail_id = r.get("process_detail_id")
        code, detail = r["process_code"], codes.get(detail_id or 0, "")
        slot = _slot(code, detail, bool(r.get("on_back")), r.get("item_id"), seen)
        prices[slot] = r.get("unit_price")
        if code == "OP02" and detail in md_rules.UV_OPTIONS:
            uv[bool(r.get("on_back"))].append(detail)
        elif code == "OP02" and detail_id:
            coats.append(detail_id)
        elif code == "OP03":
            finishes.append(
                Finish(
                    detail_id, r.get("unit_price"), r.get("item_id"),
                    r.get("custom_name") or "", r.get("custom_basis") or "sheet",
                )
            )  # fmt: skip
        elif code == "OP07" and detail_id:
            for ob in opt.boxes:
                if r.get("item_id") in (None, ob.item_id):
                    glue[ob.item_id] = (detail_id, r.get("unit_price"))
    return ProcessForm(
        (tuple(uv[0]), tuple(uv[1])), tuple(coats), tuple(finishes),
        any(r["process_code"] == "OP04" for r in rows),
        any(r["process_code"] == "OP05" and codes.get(r.get("process_detail_id") or 0) != "PUNCH"
            for r in rows),
        glue, prices,
        {r["process_code"]: r.get("unit_price") for r in rows
         if r["process_code"] in md_rules.QUOTE_OTHERS},
    )  # fmt: skip


def build_processes(
    db: Session, opt: QuoteOption, f: ProcessForm, front: str | None, back: str | None
) -> list[dict[str, Any]]:
    """화면에서 고른 것 → 공정 목록. front·back = 인쇄 1·2의 방식 (없으면 인쇄 안 함)."""
    details = {d.id: d for d in md.details(db)}
    ids = {(d.process_code, d.code): d.id for d in details.values()}

    def check(detail_id: int, code: str) -> str:
        d = details.get(detail_id)
        if d is None or d.process_code != code:
            raise BusinessError("목록에 있는 공정을 골라 주세요.")
        return d.code

    out: list[dict[str, Any]] = []
    methods = [(m, i == 1) for i, m in enumerate((front, back)) if m in routing_calc.PRINT_DETAIL]
    price = f.prices.get
    out += [_print_row(db, m, b) | {"unit_price": price(f"print-{int(b)}")} for m, b in methods]
    out += [
        {
            "process_code": "OP02",
            "process_detail_id": ids["OP02", code],
            "on_back": b,
            "unit_price": price(f"uv-{int(b)}-{code}"),
        }
        for m, b in methods
        if m == "uv"
        for code in f.uv[b]
        if code in md_rules.UV_OPTIONS
    ]
    # 코팅 2는 뒷면 (뒤 원지가 있으면 뒤 원지)
    coats = [check(c, "OP02") for c in f.coatings]
    out += [
        {
            "process_code": "OP02",
            "process_detail_id": c,
            "on_back": i > 0,
            "unit_price": price(f"coat-{i + 1}"),
        }
        for i, c in enumerate(f.coatings)
    ]
    for x in f.finishes:
        row: dict[str, Any] = {"process_code": "OP03", "item_id": x.item_id}
        if x.detail_id:
            code = check(x.detail_id, "OP03")
            row |= {
                "process_detail_id": x.detail_id,
                "unit_price": x.price,
                "on_back": code == "ETCH" and bool(opt.back_item_id),
            }
        else:
            if not x.name:
                raise BusinessError("후가공 이름을 넣어 주세요.")
            if x.basis not in md_rules.FINISH_BASIS:
                raise BusinessError("후가공 단가 기준은 통당·박스당 중 하나예요.")
            row |= {"custom_name": x.name, "custom_basis": x.basis, "unit_price": x.price}
        out.append(row)
    if f.lamination and needs_lamination(opt):
        out.append({"process_code": "OP04", "unit_price": price("lam")})
    if "WIN_LAMI" in coats:  # 창문라미는 타공이 따라온다
        punch = ids["OP05", "PUNCH"]
        out.append(
            {"process_code": "OP05", "process_detail_id": punch, "unit_price": price("punch")}
        )
    if f.thomson:
        out.append({"process_code": "OP05", "unit_price": price("thomson")})
    out += [_other_row(db, c, f.others[c]) for c in ("OP06", "OP09") if c in f.others]
    if "OP09" in f.others and opt.production_type != "paper":
        raise BusinessError("싸바리는 원지만 고를 때 쓸 수 있어요.")
    for item_id, (detail_id, glue_price) in f.glue.items():
        check(detail_id, "OP07")
        out.append(
            {
                "process_code": "OP07", "process_detail_id": detail_id,
                "item_id": item_id, "unit_price": glue_price,
            }
        )  # fmt: skip
    if "OP10" in f.others:  # 조립은 박스마다 (넣는 패드는 빼고)
        row = _other_row(db, "OP10", f.others["OP10"])
        out += [row | {"item_id": ob.item_id} for ob in opt.boxes if not is_pad(ob.item)]
    return out


def _other_row(db: Session, code: str, price: Decimal | None) -> dict[str, Any]:
    detail = md.default_detail_id(db, code)
    return {"process_code": code, "process_detail_id": detail, "unit_price": price}


# ---------------------------------------------------------------- 재질: 박스 화면이 앞 단계

Papers = tuple[int | None, int | None, int | None]  # 원지·원단·뒤 원지 품목 id
Material = tuple[bool, str | None, bool]  # 원지가 있나, 원단 골, 뒤 원지가 있나. 칼사이즈를 정한다


def box_papers(q: Quote) -> dict[int, Papers]:
    return {b.item_id: (b.paper_item_id, b.board_item_id, b.back_item_id) for b in q.boxes}


def _material(paper: int | None, board: Item | None, back: int | None) -> Material:
    return bool(paper), cutting.flute_name(board.flute) if board else None, bool(back)


def _option_papers(opt: QuoteOption) -> Papers:
    if opt.production_type == "board":
        return None, opt.sheet_item_id, opt.back_item_id
    return opt.sheet_item_id, opt.liner_item_id, opt.back_item_id


def option_material(db: Session, opt: QuoteOption) -> Material:
    paper, board, back = _option_papers(opt)
    return _material(paper, _item(db, board), back)


def check_material(db: Session, opt: QuoteOption, old: Material) -> None:
    """견적 시트에서는 칼사이즈가 그대로인 종이로만 바꾼다."""
    if any(old) and option_material(db, opt) != old:
        raise BusinessError(
            f"{opt.name}: 원지·원단 조합이나 골을 바꾸면 칼사이즈가 달라져요.",
            "박스 화면에서 재질을 다시 골라 주세요.",
        )


def follow_papers(db: Session, q: Quote, before: Mapping[int, Papers]) -> None:
    """박스 화면에서 재질을 바꾸면, 바꾸기 전 재질을 쓰던 안도 바꾼다.

    견적 시트에서 따로 고른 종이는 그 자리(원지·원단·뒤 원지)가 남아 있으면 둔다."""
    after = box_papers(q)
    for opt in q.options:
        boxes = [b for b in q.boxes if any(ob.item_id == b.item_id for ob in opt.boxes)]
        if not boxes or papers_differ(boxes):
            continue
        new = after[boxes[0].item_id]
        mine = option_material(db, opt)
        old = next(
            (
                x
                for b in boxes
                if (x := before.get(b.item_id)) not in (None, new)
                and _material(x[0], _item(db, x[1]), x[2]) == mine  # type: ignore[index]
            ),
            None,
        )
        if old is None or not any(new):
            continue
        prices = _before(db, opt)
        flute = _material(new[0], _item(db, new[1]), new[2])[1]
        cur = _option_papers(opt)
        keep = [
            c if c and n and c != o and (i != 1 or flute == mine[1]) else n
            for i, (c, o, n) in enumerate(zip(cur, old, new, strict=True))
        ]
        paper, board, back = keep
        opt.production_type = "paper_board" if paper and board else "paper" if paper else "board"
        opt.sheet_item_id, opt.back_item_id = paper or board, back
        opt.liner_item_id = board if paper else None
        for w, (_i, _p, length, width) in SHEETS.items():
            it = _item(db, getattr(opt, f"{w}_item_id"))
            setattr(opt, f"{w}_item", it)
            if it is None and w != "sheet":
                setattr(opt, length, None)
                setattr(opt, width, None)
        needed = mine[2] or (mine[0] and bool(mine[1]))
        _set_lamination(db, opt, newly=not needed)
        _refill(db, opt, prices)
    db.flush()


def _set_lamination(db: Session, opt: QuoteOption, *, newly: bool) -> None:
    if not opt.processes:
        _set_processes(db, opt, suggest_processes(db, opt))
    elif not needs_lamination(opt):
        opt.processes[:] = [p for p in opt.processes if p.process_code != "OP04"]
    elif newly and all(p.process_code != "OP04" for p in opt.processes):
        form = read_processes(db, opt)
        back = opt.back_method or opt.print_method if faces(opt)[1].total else None
        rows = build_processes(db, opt, replace(form, lamination=True), opt.print_method, back)
        _set_processes(db, opt, rows)


def set_excluded(db: Session, q: Quote, opt: QuoteOption, excluded: bool) -> None:
    _editable(q)
    if opt.excluded == excluded:
        return
    opt.excluded = excluded
    db.flush()
    action = "exclude_option" if excluded else "include_option"
    audit.record(db, action, "quote", q.id, summary=f"{q.code} {opt.name}")


def delete_option(db: Session, q: Quote, opt: QuoteOption) -> None:
    _editable(q)
    q.options.remove(opt)
    db.flush()
    audit.record(db, "delete_option", "quote", q.id, summary=f"{q.code} {opt.name}")


def set_box_prep(
    db: Session,
    q: Quote,
    ob: QuoteOptionBox,
    fees: Sequence[tuple[str, str, Decimal]],
    billing: str | None = None,
) -> None:
    """안 박스 준비비(별도 청구): 고른 항목마다 (항목, 기타의 이름, 금액)."""
    _editable(q)
    known = md.codes(db, "prep_kind")
    rows: list[tuple[str, str | None, Decimal]] = []
    etc = 0
    for kind, name, amount in fees:
        kind = kind.rstrip("0123456789")
        if kind not in known:
            raise BusinessError(f"없는 준비비 항목이에요: {kind}")
        if amount < 0:
            raise BusinessError("준비비는 0 이상이어야 해요.")
        if kind == "etc":  # 기타는 이름을 달리해 여러 번 넣을 수 있다
            etc += 1
            kind = f"etc{etc}" if etc > 1 else kind
        elif any(k == kind for k, _n, _a in rows):
            raise BusinessError(f"별도 청구에 {known[kind]}가 두 번 있어요.")
        rows.append((kind, name.strip() or None if kind.startswith("etc") else None, amount))
    old = {f.kind: f for f in ob.prep_fees}
    new = []
    for i, (kind, name, amount) in enumerate(rows):
        f = old.get(kind) or PrepFee(kind=kind)
        f.amount, f.seq, f.name = amount, i, name
        new.append(f)
    ob.prep_fees[:] = new
    ob.prep_cost = sum((f.amount for f in new), ZERO)
    if billing is not None:
        if billing not in ("separate", "included", "free"):
            raise BusinessError("청구 방식은 별도 청구·단가 포함·무상 중 하나예요.")
        ob.prep_billing = billing
    db.flush()


# ================================================================ 사양 → 판형 · 단가 조건


def _board(opt: QuoteOption) -> Item | None:
    if opt.production_type == "paper_board":
        return opt.liner_item
    return opt.sheet_item if opt.production_type == "board" else None


def faces(opt: QuoteOption) -> tuple[process_price.Face, process_price.Face]:
    """앞·뒤 인쇄. 뒤 원지가 있으면 뒷면은 뒤 원지에 찍는다."""
    none = process_price.Face()
    return (
        process_price.Face(opt.front_colors or 0, opt.front_spot or 0, opt.front_special or 0)
        if opt.print_method in PRINTED
        else none,
        process_price.Face(
            opt.back_colors or 0,
            opt.back_spot or 0,
            opt.back_special or 0,
            area=opt.back_size.area_m2 if opt.back_item_id else None,
        )
        if (opt.back_method or opt.print_method) in PRINTED
        else none,
    )


def sheet_spec(db: Session, opt: QuoteOption) -> cutting.SheetSpec:
    board = _board(opt)
    mix = db.get(CodeValue, ("mix", board.mix)) if board and board.mix else None
    return cutting.SheetSpec(
        paper=opt.production_type in ("paper", "paper_board"),
        board=opt.production_type in ("board", "paper_board"),
        back_paper=opt.back_item_id is not None,
        flute=board.flute if board else None,
        double_wall=sheet_fit.is_double_wall(mix.name if mix else None) if board else False,
        laminated=any(p.detail and p.detail.code in md_rules.LAMI_DETAILS for p in opt.processes),
        printed=any(f.total for f in faces(opt)),
    )


def rate_context(db: Session, opt: QuoteOption) -> md.RateContext:
    """공정 단가의 조건 (판형·재질·골·조수·인쇄)."""
    spec = sheet_spec(db, opt)
    blank = (opt.blank_length, opt.blank_width)
    length, width = blank if all(blank) else (opt.sheet_length, opt.sheet_width)
    press = cutting.print_press(length, width, spec) if length and width else cutting.DG
    front, back = faces(opt)
    return md.RateContext(
        press=opt.press or press,
        die_press=plate.die_press(blank, (opt.sheet_length, opt.sheet_width)),
        material="board" if spec.board else "paper",
        mama=spec.back_paper and not spec.board,
        flute=spec.flute,
        ply=("double" if spec.double_wall else "single") if spec.board else None,
        up=sum(ob.up for ob in opt.boxes) or 1,
        printed=front.colors > 0,
        back_printed=back.colors > 0,
    )


def print_methods(opt: QuoteOption) -> tuple[str | None, str | None]:
    """인쇄 1·2의 방식."""
    return opt.print_method, opt.back_method or opt.print_method


def plate_press(db: Session, opt: QuoteOption) -> str:
    """판 단가를 고르는 판형. UV는 대국전 판만 쓴다."""
    used = {m for m, f in zip(print_methods(opt), faces(opt), strict=True) if f.total}
    return cutting.DG if used == {"uv"} else rate_context(db, opt).press


# ================================================================ 계산


@dataclass
class OptionCost:
    sheet: list[quote_calc.ProcessCost]  # 시트 공정 (박스들이 배부 비율로 나눔)
    by_box: dict[int, list[quote_calc.ProcessCost]]  # 박스 공정
    yield_: Decimal
    missing_rates: list[str]
    needs_price: list[str]  # 견적마다 단가를 넣는 공정인데 비어 있음
    ctx: md.RateContext
    buy: BuyRule | None = None  # 종이값에 여분을 넣을 때만
    # 공정 줄마다 계산에 쓰는 값 (화면의 단가 칸)
    lines: list[tuple[QuoteOptionProcess, quote_calc.ProcessCost]] = field(default_factory=list)


SHEET_BASIS = {"need": "필요한 매수만", "spare": "여분 포함", "order": "여분 + 발주 단위"}


@dataclass(frozen=True)
class Buy:
    """자재 하나를 사는 매수."""

    need: int
    auto: int  # 자동 여분
    spare: int  # 쓰는 여분 (영업이 넣은 값 먼저)
    unit: int | None  # 발주 단위
    order: int  # 여분을 더해 발주 단위로 올린 매수
    used: int  # 종이값을 계산하는 매수


@dataclass(frozen=True)
class BuyRule:
    """종이 매수: 자재마다 여분과 발주 단위 (box_cals 규칙, 영업이 고칠 수 있다)."""

    basis: str
    work: spare_calc.SpareWork
    papers: Mapping[str, bool]  # 자재 → 원지인가 (아니면 원단)
    units: Mapping[str, int | None]  # 단가표의 발주 단위
    fixed: Mapping[str, Any]  # quote_option.sheet_extra

    def at(self, which: str, need: int) -> Buy:
        if self.papers[which]:
            auto = spare_calc.paper_spare(need, self.work, self.units[which])
        else:
            auto = spare_calc.board_spare(need, self.work)
        spare = self.fixed.get("spare", {}).get(which, {}).get(str(need), auto)
        unit = self.fixed.get("unit", {}).get(which) or self.units[which]
        order = spare_calc.round_up(need + spare, unit)
        used = {"spare": need + spare, "order": order}.get(self.basis, need)
        return Buy(need, auto, spare, unit, order, used)

    def extra(self, need: int) -> tuple[int, int, int]:
        """필요한 매수보다 더 사는 매수 (시트, 합지 원단, 뒤 원지)."""
        a, b, c = (self.at(w, need).used - need if w in self.papers else 0 for w in SHEETS)
        return a, b, c


def buy_rule(db: Session, opt: QuoteOption, ctx: md.RateContext | None = None) -> BuyRule:
    ctx = ctx or rate_context(db, opt)
    codes = [(p.process_code, p.detail.code if p.detail else "") for p in opt.processes]
    details = [d for _, d in codes]
    papers, units = {}, {}
    for w, (_i, price, _l, _w) in SHEETS.items():
        it: Item | None = getattr(opt, f"{w}_item")
        if it is not None:
            papers[w] = it.category == "P"
            units[w] = md.order_unit(db, it, _sheet_state(opt, w)[1], getattr(opt, price))
    work = spare_calc.SpareWork(
        up=ctx.up,
        hardrong=ctx.press != cutting.DG,
        die_hardrong=ctx.die_press != cutting.DG,
        prints=[f for f in faces(opt) if f.total],
        foil=any(d in rules.FOIL_DETAILS for d in details),
        silk=any(d.startswith("SILK") for d in details),
        windows=details.count("WIN_LAMI"),
        lamination=any(c == "OP04" for c, _ in codes),
        handwork=any(k in x.name for x in opt.extras for k in ("수작업", "수접")),
        thomson=any(c == "OP05" and d != "PUNCH" for c, d in codes),
        glues=tuple(d for c, d in codes if c == "OP07"),
    )
    return BuyRule(opt.sheet_basis or "need", work, papers, units, opt.sheet_extra or {})


def buy_sheets(opt: QuoteOption) -> list[int]:
    """수량 구간마다 필요한 시트 매수 (같은 매수는 한 번)."""
    return list(dict.fromkeys(t.sheets for t in base_box(opt).tiers)) if opt.boxes else []


def _rate(db: Session, p: QuoteOptionProcess, ctx: md.RateContext) -> Any:
    """사내 단가표에서 맞는 줄. 외주로 할 공정도 견적은 사내 단가다 (12/31)."""
    return md.find_rate(db, p.process_code, p.process_detail_id, None, ctx, on_back=p.on_back)


def process_cost(
    rate: Any, label: str, *, pre_split: bool, price: Decimal | None = None, back: bool = False
) -> quote_calc.ProcessCost:
    """공정단가표 한 줄 → 견적 계산에 쓰는 형태 (md.calc_rate + 이름·원료비)."""
    r = replace(md.calc_rate(rate, price), back=back)
    return quote_calc.ProcessCost(
        **{f.name: getattr(r, f.name) for f in fields(r)},
        label=label,
        pre_split=pre_split,
        material_price=rate.material_price or ZERO,
        material_basis=svc._material_basis(rate),
    )


def _typed_cost(
    label: str, price: Decimal | None, basis: process_price.Basis, pre_split: bool
) -> quote_calc.ProcessCost:
    """단가표에 줄이 없어 담당자가 넣은 단가로만 계산하는 공정."""
    return quote_calc.ProcessCost(
        basis=basis, unit_price=price or ZERO, label=label, pre_split=pre_split
    )


def option_cost(db: Session, opt: QuoteOption) -> OptionCost:
    """공정 목록 → 공정단가표. 판(OP00)은 판비로 따로."""
    ctx = rate_context(db, opt)
    cost = OptionCost([], {}, Decimal(1), [], [], ctx)
    losses: list[Decimal] = []
    two_prints = any(p.process_code == "OP01" and p.on_back for p in opt.processes)
    for p in opt.processes:
        label = p.label
        rate = _rate(db, p, ctx)
        pre_split = p.item_id is None and not p.process.after_split
        if pre_split and p.process.uses_sheet:
            lr = p.loss_rate if p.loss_rate is not None else (rate.std_loss_rate if rate else None)
            if lr:
                losses.append(lr)
        if p.process_code == md_rules.PLATE_PROCESS:
            continue
        if p.custom_name:
            custom: process_price.Basis = "ea" if p.custom_basis == "ea" else "sheet"
            if p.unit_price is None:
                cost.needs_price.append(p.label)
            split = pre_split and custom == "sheet"
            c = _typed_cost(label, p.unit_price, custom, split)
            (cost.sheet if p.item_id is None else cost.by_box.setdefault(p.item_id, [])).append(c)
            cost.lines.append((p, c))
            continue
        if rate is None and p.unit_price is None:
            cost.missing_rates.append(p.label)
            continue
        if rate is None:
            c = _typed_cost(label, p.unit_price, md.rate_basis(p.process.unit_code), pre_split)
        else:
            if rate.needs_price and p.unit_price is None:
                cost.needs_price.append(p.label)
            c = process_cost(rate, label, pre_split=pre_split, price=p.unit_price, back=p.on_back)
            if p.process_code == "OP01" and two_prints:
                c = replace(c, face=int(p.on_back))
            if p.detail and p.detail.code == "FLEXO":
                c = replace(c, on_board=True)
            if c.basis == "ea":  # 박스당 단가는 박스마다 제 수량만큼. 배부 비율로 나누지 않는다
                c = replace(c, pre_split=False)
            if p.process_code == "OP04" and opt.back_item_id:
                c = _lamination(db, opt, p, c, ctx)
        if p.process_code == "OP04" and opt.back_item_id and ctx.mama and opt.back_size:
            c = replace(c, back=(opt.back_size.area_m2 or ZERO) > (opt.size.area_m2 or ZERO))
        cost.lines.append((p, c))
        if p.item_id is None:
            cost.sheet.append(c)
        else:
            cost.by_box.setdefault(p.item_id, []).append(c)
    cost.buy = buy_rule(db, opt, ctx) if opt.sheet_basis else None
    cost.yield_ = loss_calc.cumulative_yield(losses, setting.get(db, setting.YIELD_DECIMALS))
    return cost


PRICE_UNIT = {
    "sheet": "원/매", "ea": "원/개", "plate": "원/판", "m2": "원/㎡", "sheet_color": "원/매·도",
    "sheet_equiv": "원/매·도", "ream_equiv": "원/연·도",
}  # fmt: skip


@dataclass(frozen=True)
class PriceHint:
    """항목 옆 단가 칸에 흐리게 보이는 기준 단가와 단위."""

    unit: str
    standard: str  # 수량 구간마다 다르면 「40~55」. 견적마다 넣는 단가면 빈칸
    note: str


def price_hints(db: Session, opt: QuoteOption) -> dict[str, PriceHint]:
    """화면 칸 → 기준 단가 (공정단가표). 영업이 단가를 고쳐도 최저 금액은 그대로 든다."""
    cost = option_cost(db, opt)
    needs = buy_sheets(opt) or [0]
    out: dict[str, PriceHint] = {}
    seen: dict[str, int] = {}
    for p, c in cost.lines:
        slot = _slot(p.process_code, p.detail.code if p.detail else "", p.on_back, p.item_id, seen)
        size = opt.back_size if c.back and opt.back_size else opt.size
        found = [] if p.custom_name else [
            process_price.standard_unit(c, n, size.area_m2 or ZERO, cost.ctx.press) for n in needs
        ]  # fmt: skip
        shown = [f"{x.quantize(Decimal('0.1')).normalize():,f}" for x in (min(found), max(found))
                 if x] if found else []  # fmt: skip
        notes = [f"최저 {c.min_charge:,.0f}원"] if c.min_charge else []
        notes += [f"세팅 {c.setup_fee:,.0f}원"] if c.setup_fee else []
        notes += ["1·2차 모두"] if c.second else []
        out[slot] = PriceHint(
            PRICE_UNIT[c.basis], "~".join(dict.fromkeys(shown)), " · ".join(notes)
        )
    return out


def _lamination(
    db: Session,
    opt: QuoteOption,
    p: QuoteOptionProcess,
    first: quote_calc.ProcessCost,
    ctx: md.RateContext,
) -> quote_calc.ProcessCost:
    """양면합지(원지 + 원단 + 뒤 원지): 2차는 양면 단가에 할증."""
    if ctx.mama:
        return first
    r = md.find_rate(db, "OP04", p.process_detail_id, None, ctx, ply="double")
    if r is None:
        return first
    return replace(
        first,
        second=process_cost(r, first.label, pre_split=True, price=p.unit_price),
        second_rate=process_price.parse_ratio(setting.get(db, setting.DOUBLE_LAMI_RATE)),
        second_setup=setting.get(db, setting.DOUBLE_LAMI_SETUP),
    )


def colors(opt: QuoteOption) -> int:
    return sum(f.total for f in faces(opt))


def plates(opt: QuoteOption) -> int:
    return svc.option_plate_count(opt)


RATIO_BASIS = {"up": "조 수", "area": "사이즈"}


def ratio_choices(db: Session, opt: QuoteOption) -> dict[str, list[Decimal] | None]:
    """합판 비용을 나누는 비율 두 가지 (안 박스 순서).

    up = 조 수 (ERP 규칙), area = 1조 칼사이즈 면적 × 조. 칼사이즈를 모르는 박스가 있으면 None."""
    ups = [Decimal(ob.up) for ob in opt.boxes]
    return {"up": _shares(ups), "area": _shares(w) if (w := _areas(db, opt)) else None}


def _shares(weights: Sequence[Decimal]) -> list[Decimal]:
    out = [ratio(w / sum(weights, ZERO)) for w in weights]
    out[-1] = 1 - sum(out[:-1], ZERO)  # 반올림해도 합은 1
    return out


def _areas(db: Session, opt: QuoteOption) -> list[Decimal] | None:
    spec = sheet_spec(db, opt)
    out = []
    for ob in opt.boxes:
        shape = shape_of(ob.item)
        if shape is None:
            return None
        try:
            length, width = _blank(ob.item, shape, spec).grid(1, 1)
        except cutting.CuttingError:
            return None
        out.append(Decimal(length * width * ob.up))
    return out


def _ratios(db: Session, opt: QuoteOption) -> None:
    """배부 비율. 처음은 조 수, 안에서 사이즈를 고르면 칼사이즈 면적 (계산할 수 없으면 조 수)."""
    if not opt.boxes:
        return
    both = ratio_choices(db, opt)
    picked = both[opt.ratio_basis or "up"] or both["up"] or []
    for ob, r in zip(opt.boxes, picked, strict=True):
        ob.allocation_ratio = r


def tier_qtys(db: Session, q: Quote) -> list[int]:
    return parse_tiers(svc.quote_tiers(db, q))


def base_box(opt: QuoteOption) -> QuoteOptionBox:
    """수량 구간을 적용하는 박스. 고르지 않았으면 첫 박스."""
    boxes = [ob for ob in opt.boxes if not is_pad(ob.item)] or opt.boxes
    return next((ob for ob in boxes if ob.item_id == opt.base_item_id), boxes[0])


def tier_plan(opt: QuoteOption, qtys: Sequence[int]) -> list[tuple[int, dict[int, int]]]:
    """수량 구간 → (기준 수량, 박스 품목 id → 수량). 합판은 같은 시트에서 나오는 수량으로:
    시트 매수 = 기준 수량 ÷ 기준 박스 조(올림), 다른 박스 = 시트 매수 × 조.
    박스에 넣는 패드는 박스 수량 × 박스당 장수."""
    if not opt.boxes:
        return []
    base = base_box(opt)
    out: dict[int, tuple[int, dict[int, int]]] = {}
    pads = {ob.item_id: pad_info(ob.item).qty for ob in opt.boxes if inside(ob.item)}
    for n in qtys:
        if pads:
            rest = {base.item_id: n} if base.item_id not in pads else {}
            out[n] = (n, rest | {i: n * per for i, per in pads.items()})
            continue
        sheets = sheets_for(n, base.up)
        plan = {ob.item_id: sheets * ob.up for ob in opt.boxes} | {base.item_id: n}
        # 합판에서 시트 매수가 같은 구간은 다른 박스 수량도 같다 → 하나만
        out[sheets if len(opt.boxes) > 1 else n] = (n, plan)
    return list(out.values())


def tier_at(opt: QuoteOption, ob: QuoteOptionBox, qty: int) -> QuoteOptionTier | None:
    """기준 수량이 qty인 구간에서 이 박스의 계산."""
    for f, t in zip(opt.freights, ob.tiers, strict=False):
        if f.qty == qty:
            return t
    return None


def _extras(opt: QuoteOption, ob: QuoteOptionBox) -> list[quote_calc.Extra]:
    return [
        quote_calc.Extra(x.name, x.basis, x.unit_price, ob.bundle_qty, share=x.item_id is None)
        for x in opt.extras
        if x.item_id in (None, ob.item_id)
        # 안 전체의 개당·포장비는 박스에만. 함께 앉힌 패드에는 붙지 않는다
        and not (x.item_id is None and x.basis in ("ea", "pack") and _tucked(opt, ob))
    ]


def _tucked(opt: QuoteOption, ob: QuoteOptionBox) -> bool:
    """박스와 함께 앉힌 패드인가."""
    return len(opt.boxes) > 1 and inside(ob.item)


def box_input(
    q: Quote, opt: QuoteOption, ob: QuoteOptionBox, load: Mapping[int, int], cost: OptionCost,
    freight: Decimal,
) -> quote_calc.QuoteInput:  # fmt: skip
    """load = 박스 품목 id → 수량 (함께 찍는 것까지), freight = 이 박스가 질 운송비."""
    qty = load[ob.item_id]
    need = max(
        required_sheets(n, x.up, cost.yield_)
        for x in opt.boxes
        if (n := load.get(x.item_id) or 0) > 0
    )
    shared = [c for c in cost.sheet if not (c.basis == "ea" and _tucked(opt, ob))]
    return quote_calc.QuoteInput(
        colors=colors(opt),
        sheet_area=svc.sheet_area_m2(opt.size),
        qty=qty,
        up=ob.up,
        yield_=cost.yield_,
        spare_sheets=0,  # 여분은 생산에서
        sheet_price=opt.sheet_price,
        liner_price=opt.liner_price,
        allocation_ratio=ob.allocation_ratio,
        plates=plates(opt),
        plate_price=opt.plate_price,
        processes=[*shared, *cost.by_box.get(ob.item_id, [])],
        sheets=need,
        component_unit_cost=ob.component_unit_cost,
        prep_cost_included=ob.prep_cost if ob.prep_billing == "included" else ZERO,
        freight=freight,
        margin_rate=q.margin_rate,
        press=cost.ctx.press,
        faces=faces(opt),
        back_price=opt.back_price,
        back_area=opt.back_size.area_m2,
        extras=_extras(opt, ob),
        pads=_pads(opt, ob),
        extra_sheets=cost.buy.extra(need) if cost.buy else (0, 0, 0),
    )


@dataclass(frozen=True)
class Freight:
    """운송비 (12/31): 지역·차량 표는 9단계. 지금은 안의 기본 운송비와 파렛트 수만."""

    amount: Decimal
    pallets: int | None
    text: str


def freight_for(loads: Sequence[tuple[QuoteOptionBox, int]], default: Decimal | None) -> Freight:
    """loads = (안 박스, 수량). 한 차에 함께 싣는다. 포장 수량을 모르면 파렛트 수는 비운다."""
    pallets = 0
    for ob, qty in loads:
        n = quote_calc.pallet_count(qty, ob.bundle_qty, ob.pallet_bundles)
        if n is None:
            return Freight(default or ZERO, None, f"기본값 · {ob.item.name}의 포장 수량이 없어요")
        pallets += n
    return Freight(default or ZERO, pallets, f"기본값 · 파렛트 {pallets:,}개")


def option_freight(opt: QuoteOption, qtys: Mapping[int, int]) -> Freight:
    """이 수량(박스 품목 id → 수량)을 한 차에 실을 때 운송비."""
    if all(inside(ob.item) for ob in opt.boxes):
        return Freight(ZERO, 0, "박스에 넣어 보내요")
    loads = [
        (ob, n) for ob in opt.boxes if not inside(ob.item) and (n := qtys.get(ob.item_id) or 0) > 0
    ]
    return freight_for(loads, opt.freight)


def recalc_option(db: Session, q: Quote, opt: QuoteOption) -> None:
    """배부 비율과 박스 × 수량 구간 계산. 조정 단가·고친 운송비는 같은 수량이면 남긴다."""
    _ratios(db, opt)
    _set_plate(db, opt)
    cost = option_cost(db, opt)
    plan = tier_plan(opt, tier_qtys(db, q))
    old = {f.qty: f for f in opt.freights}
    freights = []
    for n, load in plan:
        f = old.get(n) or QuoteOptionFreight(qty=n)
        fq = option_freight(opt, load)
        f.pallets, f.amount, f.source = fq.pallets, fq.amount, fq.text
        freights.append(f)
    opt.freights[:] = freights
    for ob in opt.boxes:
        keep = {t.qty: t for t in ob.tiers}
        tiers = []
        for f, (_n, load) in zip(freights, plan, strict=True):
            qty = load[ob.item_id]
            t = keep.get(qty) or QuoteOptionTier(qty=qty)
            r = quote_calc.estimate(
                box_input(q, opt, ob, load, cost, f.value * ob.allocation_ratio)
            )
            t.sheets, t.material_cost, t.plate_cost = r.sheets, r.material, r.plate
            t.process_cost, t.raw_material_cost = r.process, r.raw_material
            t.component_cost, t.prep_cost, t.total_cost = r.component, r.prep, r.cost
            t.freight_cost = r.freight
            t.unit_cost, t.unit_price = r.unit_cost, r.unit_price
            t.amount = tier_price(t) * qty
            own = {
                c.label for c in (*cost.sheet, *cost.by_box.get(ob.item_id, [])) if not c.pre_split
            }
            t.detail = detail_rows(opt, ob, r, f, own, cost.buy)
            tiers.append(t)
        ob.tiers[:] = tiers
    db.flush()


def _extra_note(x: quote_calc.Extra, r: quote_calc.QuoteResult, share: str) -> str:
    if x.basis == "pack":
        n = cartons(r.qty, x.pack_qty)
        return f"{n:,}카톤 × {x.price:,.0f}원" if n else "박스당 개수를 넣어야 계산해요"
    if x.basis == "ea":
        return f"{r.qty:,}개 × {x.price:,.2f}원"
    many = f"{r.sheets:,}매 × " if x.basis == "sheet" else ""
    return f"{many}{x.price:,.0f}원" + (share if x.share else "")


def cartons(qty: int, pack_qty: int | None) -> int:
    """이 수량을 담는 카톤 수."""
    return -(-qty // pack_qty) if pack_qty else 0


def detail_rows(
    opt: QuoteOption,
    ob: QuoteOptionBox,
    r: quote_calc.QuoteResult,
    f: QuoteOptionFreight | None,
    own: set[str],
    buy: BuyRule | None = None,
) -> list[dict[str, Any]]:
    """계산 근거: 항목·금액·식. 저장해 두어 단가표가 바뀌어도 그때 값을 본다."""

    def row(group: str, label: str, amount: Decimal, note: str) -> dict[str, Any]:
        return {"group": group, "label": label, "amount": str(amount), "note": note}

    share = "" if ob.allocation_ratio == 1 else f" × 배부 {ob.allocation_ratio * 100:.1f}%"
    rows = []
    for which, (_i, price, _l, _w) in SHEETS.items():
        it: Item | None = getattr(opt, f"{which}_item")
        if it is not None:
            p = getattr(opt, price)
            size = {"sheet": opt.size, "liner": opt.liner_size, "back": opt.back_size}[which]
            b = buy.at(which, r.sheets) if buy else None
            n, why = b.used if b else r.sheets, ""
            if b and n != r.sheets:
                why = f" (필요 {b.need:,} + 여분 {b.spare:,}"
                why += f", {b.unit:,}매 단위)" if opt.sheet_basis == "order" and b.unit else ")"
            amt = process_price.won(n * p * ob.allocation_ratio)
            rows.append(
                row("자재", f"{it.name} {size.text}", amt, f"{n:,}매{why} × {p:,.2f}원{share}")
            )
    if r.plate:
        rows.append(
            row("판", "판비", r.plate, f"{plates(opt)}판 × {opt.plate_price:,.0f}원{share}")
        )
    for ln in r.process_lines:
        extra = "" if ln.label in own else share
        rows.append(row("공정", ln.label, ln.amount, ln.note + extra))
    pads = _pads(opt, ob)
    extras = _extras(opt, ob)
    notes = [_extra_note(x, r, share) for x in extras] + [_pad_note(d, r.qty) for d in pads]
    groups = ["운송" if x.basis == "pack" else "부속" for x in extras] + ["부속"] * len(pads)
    rows += [
        row(group, name, amt, note)
        for (name, amt), note, group in zip(r.extra_lines, notes, groups, strict=True)
    ]
    if r.prep:
        rows.append(row("준비비", "단가에 포함한 준비비", r.prep, ""))
    if r.freight:
        note = (
            (f"{f.value:,.0f}원{share} · " + ("직접 고침" if f.override is not None else f.source))
            if f
            else ""
        )
        rows.append(row("운송", "운송비", r.freight, note))
    return rows


@dataclass(frozen=True)
class CostRow:
    """항목별 금액 창의 한 줄: 항목 × 수량 구간. 그 구간에 없는 항목은 None."""

    group: str
    label: str
    cells: list[dict[str, Any] | None]


COST_GROUPS = (
    "자재",
    "판",
    "공정",
    "부속",
    "부속·포장",
    "준비비",
    "운송",
)  # 부속·포장은 예전 저장값


def cost_rows(ob: QuoteOptionBox) -> list[CostRow]:
    """저장한 근거(detail)를 항목 × 구간으로 모은다. 이름이 같은 항목은 나온 순서로 짝짓는다."""
    rows: dict[tuple[str, str, int], CostRow] = {}
    for i, t in enumerate(ob.tiers):
        seen: dict[tuple[str, str], int] = {}
        for d in t.detail or []:
            key = (d["group"], d["label"])
            nth = seen[key] = seen.get(key, 0) + 1
            row = rows.setdefault((*key, nth), CostRow(*key, [None] * len(ob.tiers)))
            row.cells[i] = d
    order = {g: i for i, g in enumerate(COST_GROUPS)}
    return sorted(rows.values(), key=lambda r: order.get(r.group, len(order)))


def recalc_quote(db: Session, q: Quote) -> None:
    for opt in q.options:
        recalc_option(db, q, opt)


tier_price = svc.tier_price


def set_tier_price(db: Session, q: Quote, t: QuoteOptionTier, price: Decimal | None) -> None:
    """영업이 단가를 조정한다 (비우면 계산 단가로)."""
    _editable(q)
    if price is not None and price < 0:
        raise BusinessError("단가는 0 이상이어야 해요.")
    if t.price_override == price:
        return
    t.price_override = price
    t.amount = tier_price(t) * t.qty
    db.flush()
    text = f"{t.qty:,}개 단가 " + (f"{price:,.0f}원으로 조정" if price is not None else "조정 풀기")
    audit.record(db, "price", "quote", q.id, summary=f"{q.code} {text}")


def set_freight(q: Quote, f: QuoteOptionFreight, amount: Decimal | None) -> None:
    """영업이 운송비를 고친다 (비우면 계산값)."""
    _editable(q)
    if amount is not None and amount < 0:
        raise BusinessError("운송비는 0 이상이어야 해요.")
    f.override = amount


def option_warnings(db: Session, opt: QuoteOption) -> list[str]:
    out: list[str] = []
    if not opt.sheet_item_id:
        out.append("원지/원단을 골라 주세요.")
    if opt.sheet_length is None:
        out.append("종이 규격이 없어요. 박스 화면에서 칼사이즈를 고르거나 규격을 넣어 주세요.")
    if opt.production_type == "paper_board" and not opt.liner_item_id:
        out.append("합지 원단을 골라 주세요.")
    for w, (_i, price, _l, _w) in SHEETS.items():
        it: Item | None = getattr(opt, f"{w}_item")
        size = _sheet_state(opt, w)[1]
        if it is None:
            continue
        if not size and w != "sheet":
            out.append(f"{SHEET_LABEL[w]} 규격을 박스 화면에서 넣어 주세요.")
        elif size and not getattr(opt, price):
            out.append(price_missing(db, it, size))
    if not opt.processes:
        out.append("공정이 없어요.")
    cost = option_cost(db, opt)
    if cost.missing_rates:
        out.append("공정단가가 없는 공정: " + ", ".join(dict.fromkeys(cost.missing_rates)))
    if cost.needs_price:
        out.append("단가를 넣어야 하는 공정: " + ", ".join(dict.fromkeys(cost.needs_price)))
    codes = {p.process_code for p in opt.processes}
    out += _print_warnings(db, opt, cost.ctx.press)
    if plates(opt) and not opt.plate_price:
        out.append("공정단가표에 판 단가가 없어 판비가 0원이에요.")
    if len(opt.boxes) > 1:
        ids = {ob.item_id for ob in opt.boxes}
        q = db.get(Quote, opt.quote_id)
        if q and (why := papers_differ([b for b in q.boxes if b.item_id in ids])):
            out.append(f"{why} {SAME_PAPER_HINT}")
    if needs_lamination(opt) and "OP04" not in codes:
        out.append("합지 공정이 없어요.")
    spec, ctx = sheet_spec(db, opt), cost.ctx
    if opt.size:
        out += cutting.sheet_warnings((opt.sheet_length, opt.sheet_width), ctx.press, spec)  # type: ignore[arg-type]
    if ctx.die_press == cutting.OUT:
        out.append("사내 톰슨 한계(1270×910)를 넘어요. 톰슨 단가를 직접 넣어 주세요.")
    out += layout_warnings(db, opt)
    if opt.ratio_basis == "area" and len(opt.boxes) > 1 and not _areas(db, opt):
        out.append("칼사이즈를 모르는 박스가 있어 비용을 조 수로 나눴어요.")
    for ob in opt.boxes:
        glue = [
            p for p in opt.processes if p.process_code == "OP07" and p.item_id in (None, ob.item_id)
        ]
        if hand_glue(db, ob.item) and any(not p.detail or p.detail.code != "HAND" for p in glue):
            out.append(f"{ob.item.name}: 장+폭이 커서 기계 접착 대신 수접을 권해요.")
        for d in opt.pads:
            if d.item_id != ob.item_id:
                continue
            if d.source == "make" and not d.up:
                out.append(
                    f"{d.name}: 이 크기로 종이 단가를 찾지 못했어요. 종이나 크기를 확인해 주세요."
                    if d.sheet_item_id and d.length and d.width
                    else f"{d.name}: 종이와 크기를 넣어야 종이값을 계산해요."
                )
            elif d.source == "buy" and not d.unit_price:
                out.append(f"{d.name}: 구매 단가가 0원이에요.")
        packed = not inside(ob.item) and any(
            x.basis == "pack" and x.item_id in (None, ob.item_id) for x in opt.extras
        )
        if packed and not ob.bundle_qty:
            out.append(f"{ob.item.name}: 포장에 박스당 개수를 넣어야 카톤비를 계산해요.")
    return out


def _print_warnings(db: Session, opt: QuoteOption, press: str) -> list[str]:
    """인쇄·코팅의 한계 (원본 modules/print, coating)."""
    out = []
    paper = opt.production_type != "board"
    board = _board(opt) is not None
    codes = [(p.detail.code, p.on_back) for p in opt.processes if p.detail]
    if not paper and any(p.process_code == "OP02" for p in opt.processes):
        out.append("코팅은 원지가 있어야 해요.")
    for i, (method, f) in enumerate(zip(print_methods(opt), faces(opt), strict=True)):
        name = f"인쇄 {i + 1}"
        if method not in PRINTED or (i == 1 and not opt.back_method and not f.total):
            continue
        label = md_rules.PRINT_METHOD[method]
        if not f.total:
            out.append(f"{name}: 도수를 넣어 주세요.")
            continue
        if method == "flexo":
            most = 3
            if not board:
                out.append(f"{name}: 수지인쇄는 원단이 있어야 해요.")
        elif not paper:
            most = 99
            out.append(f"{name}: {label}은(는) 원지가 있어야 해요.")
        elif method == "uv":
            most = 8 - sum(c in md_rules.UV_OPTIONS and back == (i == 1) for c, back in codes)
            if f.colors > 5:
                out.append(f"{name}: UV인쇄는 원색 5도까지예요 (지금 {f.colors}도).")
            s = opt.back_size if i == 1 and opt.back_item_id else opt.size
            if s.length and s.width and not cutting.fits(s.length, s.width, (1020, 720)):
                out.append(f"{name}: UV인쇄 용지 한계(1020×720)를 넘어요.")
        else:
            most = cutting.MAX_COLORS[press] - (("VARNISH", i == 1) in codes)
            label = f"{label} {cutting.PRESS_LABEL[press]}"
        if f.total > most:
            out.append(f"{name}: {label}은(는) 모두 {most}도까지예요 (지금 {f.total}도).")
    return out


def layout_warnings(db: Session, opt: QuoteOption) -> list[str]:
    """재질이 박스 형태에 맞는지와 칼사이즈·종이 규격이 지금 사양에 맞는지."""
    out = []
    board = _board(opt)
    for ob in opt.boxes:
        shape = shape_of(ob.item)
        if shape and opt.sheet_item:
            m = _material_of(shape, opt.sheet_item, board, opt.back_item)
            if m not in cutting.MATERIALS[shape]:
                can = ", ".join(cutting.material_label(shape, x) for x in cutting.MATERIALS[shape])
                out.append(f"{ob.item.name}: 이 형태에 쓰지 않는 재질이에요. 쓸 수 있는 것: {can}")
    if opt.turned:
        out.append(TURNED_NOTE)
    return out + (_dieline_warnings(db, opt) if opt.dieline_id else _stale_layout(db, opt))


def _dieline_warnings(db: Session, opt: QuoteOption) -> list[str]:
    """가져온 칼선이 바뀌었는지, 넣은 종이에 칼사이즈가 들어가는지."""
    dl = db.get(Dieline, opt.dieline_id)
    if dl is None or dl.status != "confirmed" or dl not in confirmed_dielines(db, opt.quote_id):
        return ["가져온 칼선이 새 버전으로 바뀌고 있어요. 확정되면 박스 화면에서 다시 넣어 주세요."]
    ups = {ob.item_id: ob.up for ob in opt.boxes}
    if ups != _dieline_ups(dl) or _dieline_blank(dl) != (opt.blank_length, opt.blank_width):
        return [f"칼선 {dl.code}이(가) 가져온 뒤 바뀌었어요. 박스 화면에서 다시 넣어 주세요."]
    out = []
    for w in SHEETS:
        got = _sheet_state(opt, w)[1]
        if not got.length or not got.width or not opt.blank_length or not opt.blank_width:
            continue
        sheet = (max(got.length, got.width), min(got.length, got.width))
        if not cutting.fits(opt.blank_length, opt.blank_width, sheet):
            out.append(f"{SHEET_LABEL[w]} 규격이 칼선의 칼사이즈보다 작아요.")
    return out


def _stale_layout(db: Session, opt: QuoteOption) -> list[str]:
    """저장한 칼사이즈·시트가 지금 박스 규격·재질·코팅과 맞는지."""
    if not opt.grid_cols and not opt.nest:
        size = (opt.sheet_length or 0, opt.sheet_width or 0)
        if not opt.press and not cutting.fits(*size, cutting.DIE_LIMIT[cutting.DG]):
            return ["칼사이즈를 몰라 시트 규격으로 판형을 정했어요. 다르면 판형을 골라 주세요."]
        return []
    if not opt.nest and len(opt.boxes) != 1:
        return []
    return _stale_sizes(opt, layout_now(db, opt))


def _stale_sizes(opt: QuoteOption, now: Layout | None) -> list[str]:
    if now is None or (now.blank_length, now.blank_width) != (opt.blank_length, opt.blank_width):
        return ["박스 규격·재질이 배치를 고른 뒤 바뀌었어요. 박스 화면에서 다시 골라 주세요."]
    out = []
    for w, size in (("sheet", now.sheet), ("liner", now.liner), ("back", now.back)):
        got = _sheet_state(opt, w)[1]
        if not size or not got.length or not got.width:
            continue
        if not cutting.fits(*size, (max(got.length, got.width), min(got.length, got.width))):
            out.append(f"{SHEET_LABEL[w]} 규격이 이 배치에 필요한 {size[0]}×{size[1]}보다 작아요.")
    return out


def _blank(item: Item, shape: str, spec: cutting.SheetSpec) -> cutting.Blank:
    return cutting.blank(
        shape,
        item.length,
        item.width,
        item.height,
        flute=spec.flute,
        both_sides=spec.board and spec.back_paper,
    )


def _state(o: QuoteOption) -> dict[str, Any]:
    """안의 내용 (계산 결과는 빼고). 두 안의 다른 칸과 저장 전후를 견줄 때."""
    steps = ("process_code", "process_detail_id", "item_id", "unit_price", "on_back",
             "custom_name", "custom_basis")  # fmt: skip
    parts = ("name", "basis", "item_id", "unit_price", "part_id")
    return {k: getattr(o, k) for k in OPTION_FIELDS} | {
        "boxes": [(b.item_id, b.up) for b in o.boxes],
        "processes": [tuple(getattr(p, k) for k in steps) for p in o.processes],
        "extras": [tuple(getattr(x, k) for k in parts) for x in o.extras],
        "pads": [tuple(getattr(d, k) for k in PAD_FIELDS if k != "seq") for d in o.pads],
    }


def differs(base: QuoteOption, opt: QuoteOption) -> set[str]:
    """첫 안과 다른 칸 (화면에 표시)."""
    a, b = _state(base), _state(opt)
    out = {k for k in a if a[k] != b[k]}
    packs = {x.item_id: (x.bundle_qty, x.pallet_bundles) for x in base.boxes}
    if any(packs.get(x.item_id, p) != p for x in opt.boxes if (p := _pack(x))):
        out.add("packing")
    return out


def _pack(ob: QuoteOptionBox) -> tuple[int | None, int | None]:
    return ob.bundle_qty, ob.pallet_bundles


# ================================================================ 조·시트 제안


@dataclass(frozen=True)
class LayoutChoice:
    c: cutting.Candidate
    unit_costs: list[Decimal]  # 수량 구간마다 개당 원가
    warnings: tuple[str, ...]


MAX_CHOICES = 30


def layout_candidates(db: Session, q: Quote, opt: QuoteOption) -> list[LayoutChoice]:
    """박스 유형·규격으로 배치마다 시트와 개당 원가. 가운데 수량 구간이 싼 순."""
    if len(opt.boxes) != 1:
        raise BusinessError("박스 셋 이상을 앉힌 합판은 조·시트를 직접 넣어 주세요.")
    if not opt.production_type or not opt.sheet_item_id:
        raise BusinessError("원지·원단 조합과 원지/원단을 먼저 골라 주세요.")
    item = opt.boxes[0].item
    shape = shape_of(item)
    if shape is None:
        raise BusinessError(
            "이 박스 유형은 칼사이즈를 계산할 수 없어요.", "조·시트를 직접 넣어 주세요."
        )
    spec = sheet_spec(db, opt)
    try:
        blank = _blank(item, shape, spec)
    except cutting.CuttingError as e:
        raise BusinessError(f"{item.name}: {e}") from e
    # 조 수가 같으면 시트가 작은 배치만 남긴다
    best: dict[tuple[int, str], cutting.Candidate] = {}
    for c in cutting.candidates(blank, shape, spec):
        key = (c.up, c.press)
        if c.sheet and (key not in best or _area(c.sheet) < _area(best[key].sheet)):
            best[key] = c
    pool = sorted(best.values(), key=lambda c: (bool(c.warnings), c.up))[:MAX_CHOICES]
    qtys = tier_qtys(db, q)
    per = pad_info(item).qty if inside(item) else 1
    out = []
    for c in pool:
        trial = _copy(opt, QuoteOption(name=opt.name, seq=0))
        _apply(trial, c)
        for w in SHEETS:
            it, size, _p = _sheet_state(trial, w)
            setattr(trial, SHEETS[w][1], sheet_unit_price(db, _item(db, it), size))
        _set_plate(db, trial)
        cost = option_cost(db, trial)
        missing = tuple(
            f"{getattr(trial, f'{w}_item').name} 단가 없음"
            for w in SHEETS
            if getattr(trial, f"{w}_item") is not None and not getattr(trial, SHEETS[w][1])
        )
        costs = []
        for n in qtys:
            load = {item.id: n * per}
            freight = option_freight(trial, load).amount
            r = quote_calc.estimate(box_input(q, trial, trial.boxes[0], load, cost, freight))
            costs.append(r.unit_cost)
        out.append(LayoutChoice(c, costs, (*c.warnings, *missing)))
    mid = len(qtys) // 2
    return sorted(out, key=lambda x: (bool(x.warnings), x.unit_costs[mid]))


def _area(size: tuple[int, int] | None) -> int:
    return size[0] * size[1] if size else 0


def _apply(opt: QuoteOption, c: cutting.Candidate, *, turned: bool = False) -> None:
    opt.nest = opt.dieline_id = None
    opt.turned = turned or None
    opt.grid_cols, opt.grid_rows = c.cols, c.rows
    opt.blank_length, opt.blank_width = c.blank_length, c.blank_width
    opt.boxes[0].up = c.up
    opt.sheet_length, opt.sheet_width = c.sheet or (None, None)
    opt.liner_length, opt.liner_width = c.liner or (None, None)
    opt.back_length, opt.back_width = c.back or (None, None)


def apply_layout(db: Session, q: Quote, opt: QuoteOption, cols: int, rows: int) -> None:
    """고른 배치를 안에 넣고 시트·판 단가를 기준 단가로 채운다."""
    _editable(q)
    pick = next(
        (x.c for x in layout_candidates(db, q, opt) if (x.c.cols, x.c.rows) == (cols, rows)), None
    )
    if pick is None:
        raise BusinessError("이 배치는 쓸 수 없어요.", "[배치 바꾸기]를 다시 열어 주세요.")
    before = _before(db, opt)
    _apply(opt, pick)
    _show_on_box(q, opt)
    _refill(db, opt, before)
    db.flush()
    recalc_option(db, q, opt)


def _show_on_box(q: Quote, opt: QuoteOption) -> None:
    """박스에서 고른 배치를 쓰는 안이 없어졌으면 박스 화면도 이 안의 배치를 보인다."""
    box = next(b for b in q.boxes if b.item_id == opt.boxes[0].item_id)
    solo = [o for o in q.options if [ob.item_id for ob in o.boxes] == [box.item_id]]
    if not any(_pick(o) == _pick(box) for o in solo):
        box.grid_cols, box.grid_rows, box.turned = opt.grid_cols, opt.grid_rows, opt.turned
        box.blank_length, box.blank_width = opt.blank_length, opt.blank_width


def turn_layout(db: Session, q: Quote, opt: QuoteOption) -> None:
    """안에 넣은 칼사이즈의 장·폭을 서로 바꾼다. 종이 규격·단가도 다시 계산한다."""
    _editable(q)
    if n := saved_nest(opt):
        apply_gang(db, q, opt, (*n[:5], not n[5]))
        return
    before, was = _before(db, opt), opt.turned
    opt.turned = None if was else True
    c = layout_now(db, opt)
    if not isinstance(c, cutting.Candidate):
        opt.turned = was
        raise BusinessError("칼사이즈를 먼저 골라 주세요.", "[배치 바꾸기]에서 고를 수 있어요.")
    _apply(opt, c, turned=bool(opt.turned))
    _show_on_box(q, opt)
    _refill(db, opt, before)
    db.flush()
    recalc_option(db, q, opt)


# ================================================================ 독판 · 합판

# 첫 박스 가로·세로, 둘째 박스 가로·세로, 위아래인가, 칼사이즈의 장·폭을 바꿨나
Nest = tuple[int, int, int, int, bool, bool]


def nest_code(n: Nest) -> str:
    """화면에서 주고받는 글자: 가로:세로:가로:세로:위아래(:1 = 장·폭 크기 맞바꿈)."""
    return ":".join(str(int(x)) for x in (n if n[5] else n[:5]))


@dataclass(frozen=True)
class Gang:
    """합판 칼사이즈 표. 줄 = 첫 박스 조, 칸 = 둘째 박스 조. opt = 배치를 바꿀 안."""

    items: tuple[Item, Item]
    ups: tuple[tuple[int, ...], tuple[int, ...]]
    cells: dict[tuple[int, int], tuple[cutting.PairCandidate, ...]]  # 판형마다 하나, 작은 시트부터
    picked: cutting.PairCandidate | None = None
    opt: QuoteOption | None = None
    papers: tuple[PaperLine, ...] = ()
    turn: str = ""  # 고른 배치의 장·폭을 바꾼 코드
    turned: bool = False

    @property
    def turned_note(self) -> str:
        return TURNED_NOTE

    @property
    def pad(self) -> Item | None:
        """함께 앉히는 패드 (박스에 넣는 것만)."""
        return next((x for x in self.items if is_pad(x)), None)

    def at(self, m: int, n: int) -> cutting.PairCandidate | None:
        """이 조 조합에서 고른 배치. 목록에 없는 예전 배치면 처음 보이는 것."""
        p, found = self.picked, self.cells.get((m, n), ())
        if p is None or p.ups != (m, n) or not found:
            return None
        same = (c for c in found if (c.grids, c.stacked) == (p.grids, p.stacked))
        return next(same, found[0])

    def even(self, m: int, n: int) -> bool:
        """박스 수에 패드 수가 꼭 맞아 남는 것이 없는 조 조합인가."""
        if self.pad is None:
            return False
        box, pad = (n, m) if self.pad is self.items[0] else (m, n)
        return pad == box * pad_info(self.pad).qty


def gang_pair(pads: Sequence[bool]) -> tuple[int, int] | None:
    """함께 앉힐 두 줄의 자리: 박스 둘, 아니면 박스 하나와 패드 하나. pads = 줄마다 패드인가."""
    boxes = [i for i, pad in enumerate(pads) if not pad]
    if len(boxes) == GANG_BOXES:
        return boxes[0], boxes[1]
    return (0, 1) if len(boxes) == 1 and len(pads) == 2 else None


SAME_PAPER_HINT = "박스의 종이를 같게 맞추거나 독판으로 계산해 주세요."


def papers_differ(boxes: Sequence[QuoteBox]) -> str:
    """합판은 한 시트에 찍으므로 종이(원지·원단·뒤 원지)가 같아야 한다. 다르면 무엇이 다른지."""
    kinds = {tuple(getattr(b, k) for k in PAPER_FIELDS) for b in boxes}
    if len(kinds) < 2:
        return ""
    names = [
        " + ".join(it.name for w in ("paper", "board", "back") if (it := getattr(b, f"{w}_item")))
        for b in boxes
    ]
    now = ", ".join(
        f"{b.item.name} 「{n or '안 고름'}」" for b, n in zip(boxes, names, strict=True)
    )
    return f"합판은 두 박스의 종이가 같아야 해요. 지금은 {now}이에요."


def gang_reason(a: QuoteBox, b: QuoteBox) -> str:
    """두 박스를 한 시트에 앉혀 계산할 수 없는 이유. 빈 글이면 된다."""
    shapes = [shape_of(x.item) for x in (a, b)]
    if not all(shapes):
        return "칼사이즈를 계산할 수 없는 형태가 있어요."
    if not all(x.paper_item_id or x.board_item_id for x in (a, b)):
        return "두 박스의 원지·원단을 먼저 골라 주세요."
    if why := papers_differ((a, b)):
        return f"{why} {SAME_PAPER_HINT}"
    if not cutting.same_grain(*shapes):  # type: ignore[arg-type]
        return "결 방향이 다른 형태라 합판을 할 수 없어요."
    return ""


def _pair_input(
    db: Session, opt: QuoteOption
) -> tuple[cutting.Blank, cutting.Blank, str, cutting.SheetSpec]:
    """안에 든 두 박스의 1조 칼사이즈. 재질·코팅은 이 안의 것으로 본다."""
    spec = sheet_spec(db, opt)
    items = [ob.item for ob in opt.boxes]
    shapes = [shape_of(it) for it in items]
    if len(items) != 2 or not all(shapes):
        raise BusinessError(
            "이 박스 유형은 칼사이즈를 계산할 수 없어요.", "조·시트를 직접 넣어 주세요."
        )
    if not cutting.same_grain(*shapes):  # type: ignore[arg-type]
        raise BusinessError("결 방향이 다른 형태라 함께 앉히는 배치를 계산하지 않아요.")
    blanks = []
    main = next((x for x in shapes if x and not x.startswith("PAD")), shapes[0]) or ""
    for it, shape in zip(items, shapes, strict=True):
        try:
            b = _blank(it, shape or "", spec)
            # 결을 정한 패드는 박스를 앉히는 방향에 맞춰 돌린다
            fixed = shape in ("PAD_L", "PAD_W") and main != shape
            if fixed and cutting.swaps(shape or "", 0, 0, "", spec) != (main in cutting.SWAP_GRAIN):
                b = cutting.turned(b)
            blanks.append(b)
        except cutting.CuttingError as e:
            raise BusinessError(f"{it.name}: {e}") from e
    return blanks[0], blanks[1], main, spec


def _trial(*boxes: QuoteBox) -> QuoteOption:
    """저장하지 않는 안: 박스 스펙의 재질로 시트를 계산할 때."""
    opt = QuoteOption(name="", seq=0, sabari=False)
    _papers_from_boxes(boxes, opt)
    for x in boxes:
        ob = QuoteOptionBox(item_id=x.item_id, up=1)
        ob.item = x.item
        opt.boxes.append(ob)
    return opt


def _pair_boxes(q: Quote, ids: Sequence[int]) -> tuple[QuoteBox, QuoteBox]:
    found = [b for b in q.boxes if b.id in ids]
    if len(found) != 2:
        raise NotFoundError("견적 박스를 찾을 수 없어요.")
    a, b = found
    if why := gang_reason(a, b):
        raise BusinessError(why)
    return a, b


def _gang(db: Session, opt: QuoteOption, nest: Nest | None) -> Gang:
    cells = cutting.pair_choices(*_pair_input(db, opt))
    ups = tuple(sorted({u[0] for u in cells})), tuple(sorted({u[1] for u in cells}))
    items = opt.boxes[0].item, opt.boxes[1].item
    c = _pair_at(db, opt, nest) if nest else None
    papers = paper_lines(db, opt, (c.sheet, c.liner, c.back)) if c else ()
    if pads := [i for i, x in enumerate(items) if is_pad(x)]:
        ups = _near(ups, cells, pads[0], pad_info(items[pads[0]]).qty, c.ups if c else None)
    turn = nest_code((*nest[:5], not nest[5])) if nest else ""
    return Gang(items, ups, cells, c, papers=papers, turn=turn, turned=bool(nest and nest[5]))


def _near(
    ups: tuple[tuple[int, ...], tuple[int, ...]],
    cells: Mapping[tuple[int, int], Any],
    at: int,
    per: int,
    picked: tuple[int, int] | None,
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """패드는 작아 조가 많다. 박스 조마다 꼭 맞는 패드 조, 없으면 바로 아래와 위만 보인다."""
    keep = {picked[at]} if picked else set()
    for m in ups[1 - at]:
        can = [u[at] for u in cells if u[1 - at] == m]
        want = m * per
        if want in can:
            keep.add(want)
        else:
            keep |= {max((n for n in can if n < want), default=want)}
            keep |= {min((n for n in can if n > want), default=want)}
    shown = tuple(n for n in ups[at] if n in keep)
    return (shown, ups[1]) if at == 0 else (ups[0], shown)


def gang_preview(db: Session, rows: Sequence[Mapping[str, Any]], nest: Nest | None = None) -> Gang:
    """화면에 넣은 두 박스로 합판 칼사이즈를 계산한다. 저장하지 않는다."""
    a, b = (_draft_box(db, row, i) for i, row in enumerate(rows, 1))
    if why := gang_reason(a, b):
        raise BusinessError(why)
    return _gang(db, _trial(a, b), nest)


def gang_note(db: Session, rows: Sequence[Mapping[str, Any]]) -> str:
    """독판을 고른 동안에도 보여 줄 안내: 종이가 달라 합판을 할 수 없는 까닭."""
    try:
        pair = [_draft_box(db, row, i) for i, row in enumerate(rows, 1)]
    except BusinessError:
        return ""
    return papers_differ(pair) if all(b.paper_item_id or b.board_item_id for b in pair) else ""


def _draft_box(db: Session, row: Mapping[str, Any], nth: int) -> QuoteBox:
    spec = {k: row.get(k) for k in ("box_type", "length", "width", "height")}
    name = str(row.get("name") or "").strip() or f"{nth}번 박스"
    box = QuoteBox(**_clean_papers(db, row))
    alone = str(row.get("pad_parent") or "") == "0"  # 따로 파는 패드
    box.item = Item(category="F", **_clean_box(db, {**spec, "name": name}))
    if is_pad(box.item):
        box.item.category = "F" if alone else "I"
        grain = _pad_grain(row) if "pad_grain" in row else None
        inspect(box.item).info["pad"] = PadInfo(None, 1 if alone else _pad_qty(row), grain)
    for w in ("paper", "board", "back"):
        setattr(box, f"{w}_item", _item(db, getattr(box, f"{w}_item_id")))
    _set_material(box, str(row.get("material") or ""))
    return box


def gang_table_for(db: Session, opt: QuoteOption) -> Gang:
    """이미 만든 합판 안의 배치 바꾸기."""
    return replace(_gang(db, opt, saved_nest(opt)), opt=opt)


def saved_nest(opt: QuoteOption) -> Nest | None:
    grids = (opt.nest or {}).get("grids", {})
    try:
        (a, b), (c, d) = (grids[str(ob.item_id)] for ob in opt.boxes)
    except KeyError, ValueError:
        return None
    return a, b, c, d, bool((opt.nest or {}).get("stacked")), bool(opt.turned)


def _pair_at(db: Session, opt: QuoteOption, n: Nest) -> cutting.PairCandidate | None:
    a, b, shape, spec = _pair_input(db, opt)
    if not all(1 <= x <= cutting.MAX_GRID for x in n[:4]):
        return None
    c = cutting.pair_at(a, b, ((n[0], n[1]), (n[2], n[3])), n[4], shape, spec)
    return cutting.flip(c, shape, spec) if c and n[5] else c


def _nested_now(db: Session, opt: QuoteOption) -> cutting.PairCandidate | None:
    """저장한 합판 배치를 지금 박스 규격·재질로 다시 계산한 것."""
    try:
        return _pair_at(db, opt, n) if (n := saved_nest(opt)) else None
    except BusinessError:
        return None


def nest_text(opt: QuoteOption) -> str:
    grids = (opt.nest or {}).get("grids", {})
    parts = [
        f"{ob.item.name} {g[0]}×{g[1]}" for ob in opt.boxes if (g := grids.get(str(ob.item_id)))
    ]
    how = "위아래로" if (opt.nest or {}).get("stacked") else "옆으로"
    return f"{' + '.join(parts)} ({how} 붙임)" if parts else ""


def apply_gang(db: Session, q: Quote, opt: QuoteOption, n: Nest) -> None:
    """고른 합판 배치를 안의 조·시트 규격에 넣고 단가를 기준 단가로 채운다."""
    _editable(q)
    c = _pair_at(db, opt, n)
    if c is None:
        raise BusinessError("이 배치는 쓸 수 없어요.", "합판 배치를 다시 열어 주세요.")
    before = _before(db, opt)
    opt.grid_cols = opt.grid_rows = opt.dieline_id = None
    opt.turned = n[5] or None
    opt.nest = {
        "stacked": c.stacked,
        "grids": {str(ob.item_id): list(g) for ob, g in zip(opt.boxes, c.grids, strict=True)},
    }
    opt.blank_length, opt.blank_width = c.blank_length, c.blank_width
    for ob, up in zip(opt.boxes, c.ups, strict=True):
        ob.up = up
    opt.sheet_length, opt.sheet_width = c.sheet
    opt.liner_length, opt.liner_width = c.liner or (None, None)
    opt.back_length, opt.back_width = c.back or (None, None)
    _refill(db, opt, before)
    db.flush()
    recalc_option(db, q, opt)


def add_gang(db: Session, q: Quote, a_id: int, b_id: int, n: Nest) -> QuoteOption:
    opt = add_option(db, q, boxes=_pair_boxes(q, (a_id, b_id)))
    apply_gang(db, q, opt, n)
    return opt


def add_solo(db: Session, q: Quote) -> list[QuoteOption]:
    """독판: 박스마다 안 하나. 박스 스펙에서 고른 배치가 들어간다."""
    return [add_option(db, q, boxes=[b]) for b in q.boxes]


# ================================================================ 칼선 결과


def confirmed_dielines(db: Session, quote_id: int) -> list[Dieline]:
    """목형실이 확정한 이 견적의 칼선 안 (가장 최근 버전)."""
    ds = dielines.of_quote(db, quote_id)
    return [dl for dl in dielines.live(ds) if dl.status == "confirmed"] if ds else []


def _dieline_ups(dl: Dieline) -> dict[int, int]:
    return {ln.item_id: ln.up for ln in dl.lines}


def _dieline_blank(dl: Dieline) -> tuple[int | None, int | None]:
    """칼사이즈 (안에는 mm 단위 올림)."""
    a, b = dl.blank_length, dl.blank_width
    return (ceil(a) if a else None, ceil(b) if b else None)


def dieline_options(q: Quote, dl: Dieline) -> list[QuoteOption]:
    """이 칼선 안을 넣을 수 있는 견적 안: 박스 구성이 같은 것."""
    want = set(_dieline_ups(dl))
    return [o for o in q.options if {ob.item_id for ob in o.boxes} == want]


def apply_dieline(
    db: Session, q: Quote, dieline_id: int, opt: QuoteOption | None = None
) -> QuoteOption:
    """확정 칼선의 조와 칼사이즈를 안에 넣는다. opt가 없으면 그 박스들로 새 안을 만든다.
    종이 규격은 담당자가 넣는다 (박스 3종 이상은 배치를 계산하지 않는다)."""
    _editable(q)
    dl = next((d for d in confirmed_dielines(db, q.id) if d.id == dieline_id), None)
    if dl is None:
        raise BusinessError("이 견적에서 목형실이 확정한 칼선만 가져올 수 있어요.")
    ups = _dieline_ups(dl)
    if opt is None:
        boxes = [b for b in q.boxes if b.item_id in ups]
        if len(boxes) != len(ups):
            raise BusinessError(f"칼선 {dl.code}에 이 견적에 없는 박스가 있어요.")
        opt = add_option(db, q, boxes=boxes)
    elif opt not in dieline_options(q, dl):
        raise BusinessError(f"{opt.name}의 박스가 칼선 {dl.code}과(와) 달라요.")
    opt.dieline_id = dl.id
    opt.grid_cols = opt.grid_rows = opt.nest = opt.turned = None
    opt.blank_length, opt.blank_width = _dieline_blank(dl)
    for ob in opt.boxes:
        ob.up = ups[ob.item_id]
    _set_plate(db, opt)
    db.flush()
    recalc_option(db, q, opt)
    audit.record(
        db, "apply_dieline", "quote", q.id, summary=f"{q.code} {opt.name} ← 칼선 {dl.code}"
    )
    return opt


# ================================================================ 확정


def zero_prices(db: Session, opt: QuoteOption) -> list[str]:
    """단가가 0원이거나 아직 넣지 않은 공정과 종이. 확정을 막지 않고 확인 창에 보인다."""
    cost = option_cost(db, opt)
    names = [*cost.missing_rates, *cost.needs_price]
    names += [p.label for p in opt.processes if p.unit_price is not None and not p.unit_price]
    amounts: dict[str, Decimal] = {}
    for ob in opt.boxes:
        for t in ob.tiers:
            for r in t.detail or []:
                if r["group"] in ("공정", "판"):
                    amounts[r["label"]] = amounts.get(r["label"], ZERO) + Decimal(r["amount"])
    names += [k for k, v in amounts.items() if not v]
    if plates(opt) and not opt.plate_price:
        names.append("판비")
    for w, (_i, price, _l, _w) in SHEETS.items():
        it: Item | None = getattr(opt, f"{w}_item")
        if it is not None and not getattr(opt, price):
            names.append(it.name)
    return list(dict.fromkeys(names))


@dataclass(frozen=True)
class ConfirmPrice:
    price: Decimal
    note: str


def confirm_prices(
    db: Session, q: Quote, picks: Mapping[int, Mapping[int, int]], *, together: bool = False
) -> dict[tuple[int, int], ConfirmPrice]:
    """(안 id, 박스 품목 id) → 확정할 단가.

    수량 구간에 있으면 그 단가(조정 단가 먼저), 없으면 그 수량으로 계산한다.
    together: 안 여럿을 한 차로 → 운송비를 한 번만, 파렛트 수(모르면 박스 수)로 나눈다."""
    opts = [(_option(q, oid), qtys) for oid, qtys in fill_pads(q, picks).items()]
    joint = together and sum(any(not inside(b.item) for b in o.boxes) for o, _ in opts) > 1
    shares: dict[tuple[int, int], Decimal] = {}
    if joint:
        rows = [
            (o, ob, n)
            for o, qtys in opts
            for ob in o.boxes
            if not inside(ob.item) and (n := qtys.get(ob.item_id) or 0) > 0
        ]
        total = max((o.freight or ZERO for o, _ in opts), default=ZERO)
        weights = [
            quote_calc.pallet_count(n, ob.bundle_qty, ob.pallet_bundles) for _, ob, n in rows
        ]
        ws = [Decimal(w or 0) for w in weights] if all(weights) else [Decimal(1)] * len(rows)
        whole = sum(ws, ZERO) or Decimal(1)
        shares = {
            (o.id, ob.item_id): total * w / whole for (o, ob, _), w in zip(rows, ws, strict=True)
        }
    out: dict[tuple[int, int], ConfirmPrice] = {}
    for opt, qtys in opts:
        cost = option_cost(db, opt)
        single = option_freight(opt, qtys).amount
        for ob in opt.boxes:
            n = qtys.get(ob.item_id) or 0
            if n <= 0:
                continue
            tier = next((t for t in ob.tiers if t.qty == n), None)
            if tier is not None and (not joint or tier.price_override is not None):
                note = "조정 단가" if tier.price_override is not None else "수량 구간 단가"
                out[opt.id, ob.item_id] = ConfirmPrice(tier_price(tier), note)
                continue
            f = shares.get((opt.id, ob.item_id), ZERO) if joint else single * ob.allocation_ratio
            r = quote_calc.estimate(box_input(q, opt, ob, qtys, cost, f))
            note = "운송비를 나눠 계산" if joint else "이 수량으로 계산"
            out[opt.id, ob.item_id] = ConfirmPrice(r.unit_price, note)
    return out


def only_pads(opt: QuoteOption) -> bool:
    """박스에 넣는 패드만 든 안. 고객 견적서에는 박스 단가에 더해 낸다."""
    return all(inside(ob.item) for ob in opt.boxes)


def sold_together(q: Quote) -> bool:
    """따로 파는 제품이 둘 이상 든 합판 안이 있는가."""
    return any(sum(not inside(x.item) for x in o.boxes) > 1 for o in q.options if not o.excluded)


def fill_pads(q: Quote, picks: Mapping[int, Mapping[int, int]]) -> dict[int, dict[int, int]]:
    """고른 안들의 패드 수량을 박스 수량 × 박스당 장수로 채운다."""
    qtys = {i: n for row in picks.values() for i, n in row.items()}
    pads = {b.item_id: pad_info(b.item) for b in q.boxes if inside(b.item)}
    out = {}
    for oid, row in picks.items():
        out[oid] = dict(row)
        for i in row.keys() & pads.keys():
            if n := qtys.get(pads[i].parent_id or 0):
                out[oid][i] = n * pads[i].qty
    return out


@dataclass(frozen=True)
class Bundle:
    """패드까지 더한 박스 단가."""

    price: Decimal
    pads: tuple[tuple[Item, Decimal], ...] = ()  # 패드, 장당 단가
    missing: tuple[str, ...] = ()  # 안이 없어 더하지 못한 패드


def pad_place(q: Quote, opt: QuoteOption, pad: Item) -> tuple[QuoteOption, QuoteOptionBox] | None:
    """이 안의 박스 단가에 더할 패드: 함께 앉힌 것, 없으면 확정한 안, 없으면 패드만 든 첫 안."""
    found = [
        (o, ob) for o in q.options for ob in o.boxes if ob.item_id == pad.id and not o.excluded
    ]
    solo = [x for x in found if len(x[0].boxes) == 1]
    here = [(opt, ob) for ob in opt.boxes if ob.item_id == pad.id]
    return next(iter([*here, *(x for x in solo if x[0].chosen), *solo]), None)


def bundle(
    db: Session, q: Quote, opt: QuoteOption, ob: QuoteOptionBox, t: QuoteOptionTier | None = None
) -> Bundle:
    """고객에게 내는 박스 단가 = 박스 + 패드 장수 × 패드 단가.
    t가 없으면 확정한 단가 (확정할 때 이미 패드를 더해 두었다)."""
    price = tier_price(t) if t else ob.confirmed_price or ZERO
    pads, missing = [], []
    for pad in pads_of(q, ob.item_id):
        place = pad_place(q, opt, pad)
        if place is None:
            missing.append(pad.name)
            continue
        o, x = place
        if t is None:
            pads.append((pad, x.confirmed_price or ZERO))
            continue
        per = pad_info(pad).qty
        n = t.qty * per
        tier = next((y for y in x.tiers if y.qty == n), None)
        each = tier_price(tier) if tier else _own_price(db, q, o, x, n)
        pads.append((pad, each))
        price += each * per
    return Bundle(price, tuple(pads), tuple(missing))


def bundles(db: Session, q: Quote) -> dict[int, Bundle]:
    """구간 id → 패드까지 더한 단가. 패드를 넣는 박스만."""
    return {
        t.id: bundle(db, q, o, ob, t)
        for o in q.options
        for ob in o.boxes
        if pads_of(q, ob.item_id)
        for t in ob.tiers
    }


def _own_price(db: Session, q: Quote, opt: QuoteOption, ob: QuoteOptionBox, qty: int) -> Decimal:
    """패드를 더하지 않은 그 수량의 단가."""
    if qty <= 0:
        return ZERO
    return confirm_prices(db, q, {opt.id: {ob.item_id: qty}})[opt.id, ob.item_id].price


def price_at(db: Session, q: Quote, opt: QuoteOption, ob: QuoteOptionBox, qty: int) -> Decimal:
    """그 수량의 박스 단가 (재발주): 수량 구간에 있으면 그 단가(조정 단가 먼저), 없으면 그 수량으로
    계산. 박스에 넣는 패드 값까지."""
    price = _own_price(db, q, opt, ob, qty)
    for pad in pads_of(q, ob.item_id):
        if place := pad_place(q, opt, pad):
            per = pad_info(pad).qty
            price += _own_price(db, q, *place, qty * per) * per
    return price


def confirm(
    db: Session, q: Quote, picks: Mapping[int, Mapping[int, int]], *, together: bool = False
) -> None:
    """견적 확정: 고른 안들이 견적 박스를 빠짐없이 한 번씩 덮어야 한다."""
    if q.status not in ("draft", "sent"):
        raise BusinessError("작성·제출 상태 견적만 확정할 수 있어요.")
    if not picks:
        raise BusinessError("확정할 안을 골라 주세요.")
    picks = fill_pads(q, picks)
    chosen = [_option(q, oid) for oid in picks]
    if any(o.excluded for o in chosen):
        raise BusinessError("「제안 안 함」 안은 확정할 수 없어요.")
    covered: dict[int, str] = {}
    for opt in chosen:
        for ob in opt.boxes:
            if ob.item_id in covered:
                raise BusinessError(
                    f"{ob.item.name}이(가) 두 안({covered[ob.item_id]}, {opt.name})에 있어요.",
                    "박스마다 안 하나만 골라 주세요.",
                )
            covered[ob.item_id] = opt.name
    left = [b.item.name for b in q.boxes if b.item_id not in covered]
    if left:
        raise BusinessError(f"안에 없는 박스가 있어요: {', '.join(left)}")
    for opt in chosen:
        _check_sheets(opt, picks[opt.id])
    prices = {k: v.price for k, v in confirm_prices(db, q, picks, together=together).items()}
    each = {i: v for (_, i), v in prices.items()}
    unconfirm(q)
    for opt in chosen:
        opt.chosen = True
        for ob in opt.boxes:
            ob.confirmed_qty = picks[opt.id][ob.item_id]
            # 박스에 넣는 패드 값은 확정 단가부터 박스에 (12/31). 발주서·재발주가 그대로 쓴다
            ob.confirmed_price = prices[opt.id, ob.item_id] + sum(
                (each[x.id] * pad_info(x).qty for x in pads_of(q, ob.item_id)), ZERO
            )
            _keep_pack(db, ob)
    _set_supply(db, q, chosen)
    q.status = "confirmed"
    db.flush()
    v = svc.save_quote_version(db, q)
    names = ", ".join(o.name for o in chosen)
    audit.record(db, "confirm", "quote", q.id, summary=f"{q.code} {v.ver_no}차 확정 ({names})")


def _keep_pack(db: Session, ob: QuoteOptionBox) -> None:
    """확정한 안의 포장 수량을 품목에 (출하가 쓴다). 바뀐 것만 기록을 남긴다."""
    new = {k: v for k in PACK_FIELDS if (v := getattr(ob, k)) is not None}
    if all(getattr(ob.item, k) == v for k, v in new.items()):
        return
    before = md.snapshot(ob.item)
    for k, v in new.items():
        setattr(ob.item, k, v)
    db.flush()
    md.refresh_completeness(db, ob.item)
    audit.record(
        db, "update", "item", ob.item_id, before=before, after=md.snapshot(ob.item),
        summary=f"{ob.item.code} 견적 확정의 포장 수량",
    )  # fmt: skip


def _set_supply(db: Session, q: Quote, chosen: Sequence[QuoteOption]) -> None:
    """패드를 박스와 함께 앉힌 안이면 같은 판, 아니면 별도 생산."""
    for b in q.boxes:
        if inside(b.item) and (comp := _pad_comp(db, b.item)) is not None:
            ids = [{ob.item_id for ob in o.boxes} for o in chosen]
            same = any({b.item_id, comp.parent_item_id} <= x for x in ids)
            comp.supply = "same_sheet" if same else "make"


def sheets_for(qty: int, up: int) -> int:
    return -(-qty // up) if up > 0 else 0


def _check_sheets(opt: QuoteOption, qtys: Mapping[int, int]) -> None:
    """합판은 박스마다 수량 ÷ 조(올림)가 같은 시트 수여야 한다."""
    for ob in opt.boxes:
        if int(qtys.get(ob.item_id) or 0) <= 0:
            raise BusinessError(f"{ob.item.name}의 수량을 넣어 주세요.")
    if len(opt.boxes) < 2:
        return
    sheets = {sheets_for(int(qtys[ob.item_id]), ob.up) for ob in opt.boxes if not inside(ob.item)}
    if len(sheets) > 1:
        n = max(sheets)
        want = " · ".join(f"{ob.item.name} {n * ob.up:,}개" for ob in opt.boxes)
        raise BusinessError(
            f"{opt.name}은(는) 합판이라 박스 수량이 조 수에 맞아야 해요.",
            f"시트 {n:,}매면 {want}",
        )


def unconfirm(q: Quote) -> None:
    """확정 풀기 (다시 작성): 고른 안·확정 수량·단가를 지운다."""
    for opt in q.options:
        opt.chosen = False
        for ob in opt.boxes:
            ob.confirmed_qty = ob.confirmed_price = None


def confirmed_boxes(q: Quote) -> list[tuple[QuoteOption, QuoteOptionBox]]:
    """확정 견적의 박스: (안, 안 박스), 견적 박스 순서. 박스에 넣는 패드는 박스 단가에 들어 있어
    빼고 준다."""
    out = [(o, ob) for o in q.options if o.chosen for ob in o.boxes if not inside(ob.item)]
    order = {b.item_id: b.seq for b in q.boxes}
    return sorted(out, key=lambda x: order.get(x[1].item_id, 0))


# ================================================================ 견적 파일 (일러스트·사진)


def add_file(db: Session, q: Quote, obj: Any, note: str | None = None) -> DesignFile:
    """견적 파일 올리기 (14.3.1: 일러스트는 칸이 아니라 파일 첨부). 상태와 상관없이 올린다."""
    f = DesignFile(kind="quote", quote_id=q.id, file_id=obj.id, note=(note or "").strip() or None)
    db.add(f)
    db.flush()
    audit.record(db, "file_add", "quote", q.id, summary=f"{q.code} 견적 파일 {obj.original_name}")
    return f


def files(db: Session, q: Quote, *, old: bool = False) -> list[DesignFile]:
    """견적 파일: 지금 파일 (old=True면 지난 파일까지), 최근 것부터."""
    stmt = select(DesignFile).where(DesignFile.kind == "quote", DesignFile.quote_id == q.id)
    if not old:
        stmt = stmt.where(DesignFile.replaced_at.is_(None))
    return list(db.scalars(stmt.order_by(DesignFile.id.desc())))


def get_file(db: Session, file_row_id: int) -> DesignFile:
    f = db.get(DesignFile, file_row_id)
    if f is None or f.kind != "quote":
        raise NotFoundError("견적 파일을 찾을 수 없어요.")
    return f


def retire_file(db: Session, f: DesignFile) -> None:
    """지우지 않고 지난 파일로."""
    f.replaced_at = clock.now()
    db.flush()
    audit.record(
        db, "file_retire", "quote", f.quote_id, summary=f"견적 파일 {f.file.original_name}"
    )
