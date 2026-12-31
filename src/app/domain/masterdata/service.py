"""기준정보 서비스: 품목 채번·등록·확인·리비전, 구성품, 라우팅, 판 구성.

입력은 화면·엑셀에서 이미 타입 변환된 dict. 업무 규칙 검사는 여기서 한다.
"""

import hashlib
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import column, func, select, table
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from app.calc import layout as layout_calc
from app.calc import plate as plate_calc
from app.calc import process_price, sheet_fit
from app.calc import routing as routing_calc
from app.core import audit, clock, notify, numbering, setting
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import dielines, rules, tools
from app.domain.masterdata.models import (
    EQUIPMENT_LOG_KIND,
    EQUIPMENT_STATUS,
    PLATE_FIELDS,
    Asset,
    AssetNumberLog,
    CodeValue,
    Customer,
    CustomerAddress,
    CustomerContact,
    Equipment,
    EquipmentLog,
    EquipmentNumberLog,
    Item,
    Layout,
    LayoutLine,
    LayoutTool,
    Location,
    MaterialPrice,
    Partner,
    Process,
    ProcessDetail,
    ProcessMaterial,
    ProcessNote,
    ProcessRate,
    ProductComponent,
    RoutingLine,
    RoutingTemplate,
    SheetPrice,
    SpecRevision,
    Warehouse,
    plate_attr,
)
from app.domain.masterdata.sheet_size import (
    NO_SIZE,
    SHEET_CATEGORIES,
    SheetSize,
    sizes_text,
)

MM2_PER_M2 = Decimal(1_000_000)
MAX_REVISION = 99  # 품목코드 리비전 2자리 (변경 검토 2.1)


def snapshot(obj: Any, exclude: set[str] | None = None) -> dict[str, Any]:
    """audit.snapshot + 품목이면 판 사양 칸 (값은 기준 판에 있다, 12/24 판 먼저 구조)."""
    out = audit.snapshot(obj, exclude)
    if isinstance(obj, Item):
        out |= {
            f: audit.jsonable(getattr(obj, f))
            for f in PLATE_FIELDS
            if not exclude or f not in exclude
        }
    return out


class DuplicateItemWarning(BusinessError):
    """같은 고객·구조·규격 품목이 이미 있음 (J47). 확인하면 그래도 등록할 수 있다."""

    status_code = 409

    def __init__(self, duplicates: list[Item]) -> None:
        codes = ", ".join(f"{d.code} {d.name}" for d in duplicates[:5])
        super().__init__(
            f"비슷한 품목이 이미 있어요: {codes}",
            "같은 품목이면 기존 품목을 쓰고, 다른 품목이면 '그래도 등록'을 눌러 주세요.",
        )
        self.duplicates = duplicates


# ================================================================ 공통


def _get[T](db: Session, model: type[T], id_: Any, what: str) -> T:
    obj = db.get(model, id_)
    if obj is None:
        raise NotFoundError(f"{what}을(를) 찾을 수 없어요.")
    return obj


def code_width(db: Session, code_type: str) -> int | None:
    """코드표 종류의 코드 자리수: 그 코드가 들어가는 번호 형식 자리수 (없으면 None)."""
    if (where := rules.CODE_NUMBER_FIELD.get(code_type)) is None:
        return None
    return numbering.text_width(numbering.get_format(db, where[0]), where[1])


def pad_code(db: Session, code_type: str, code: str) -> str:
    """코드표 코드 맞추기 (12/23): 자리수가 모자라면 뒤에 0을 채운다 (S1 → S10).
    골은 앞에 F를 붙인다 (B·B0 → FB, 12/31). 넘치면 품목 코드를 만들 수 없으니 막는다."""
    width = code_width(db, code_type)
    if code_type == "flute" and (single := code.removesuffix("0")) in rules.SINGLE_FLUTES:
        return f"F{single}"
    if width is None or len(code) == width:
        return code
    if len(code) > width:
        raise BusinessError(
            f"{rules.CODE_TYPES.get(code_type, code_type)} 코드는 {width}자리예요: {code}",
            f"{width}자리 이하로 넣어 주세요. 모자란 자리는 뒤에 0을 채워요.",
        )
    return code.ljust(width, "0")


def _check_code_values(db: Session, category: str, values: dict[str, Any]) -> None:
    for fld, ctype in rules.FIELD_CODE_TYPE[category].items():
        v = values.get(fld)
        if v in (None, ""):
            continue
        cv = db.get(CodeValue, (ctype, v))
        if cv is None or not cv.is_active:
            raise BusinessError(
                f"{rules.CODE_TYPES[ctype]} 코드표에 없는 값이에요: {v}",
                "코드표에 먼저 등록하거나 다른 값을 골라 주세요.",
            )


def _customer(db: Session, customer_id: Any) -> Customer:
    c = db.get(Customer, customer_id) if customer_id else None
    if c is None or not c.is_active:
        raise BusinessError("고객사를 찾을 수 없어요.")
    return c


# ================================================================ 품목


def _code_context(db: Session, category: str, values: dict[str, Any]) -> dict[str, Any]:
    match category:
        case "P":
            return {
                "paper": values["paper_type"],
                "gsm": values["gsm"],
            }
        case "S":
            return {"mix": values["mix"], "flute": values["flute"]}
        case "R" | "A":
            return {"category": values["sub_category"]}
        case "I":
            return {"customer": _customer(db, values["customer_id"]).code, "rev": 0}
        case "F":
            return {"customer": _customer(db, values["customer_id"]).code, "rev": 0}
    raise BusinessError(f"알 수 없는 품목 분류예요: {category}")


def _adopt_code(
    db: Session, fmt: numbering.NumberFormat, scope: str, code: str, ctx: dict[str, Any]
) -> tuple[int, int]:
    """이미 매긴 코드를 받아들인다: 형식 확인 → 고객·구조 일치 확인 → 일련 올려 두기."""
    try:
        parts = numbering.parse(fmt, code)
    except numbering.NumberingError as e:
        raise BusinessError(str(e)) from e
    for k, v in ctx.items():
        if k in parts and k not in ("seq", "rev") and parts[k] != str(v):
            raise BusinessError(f"코드의 {k} 자리({parts[k]})가 입력한 값({v})과 달라요: {code}")
    if db.scalar(select(Item.id).where(Item.code == code)):
        raise BusinessError(f"이미 있는 코드예요: {code}")
    serial = int(parts["seq"])
    key_ctx = {k: v for k, v in ctx.items() if k not in ("seq", "rev")}
    numbering.ensure_at_least(db, scope, serial, **key_ctx)
    return serial, int(parts.get("rev") or 0)


def _dec(v: Any) -> Decimal | None:
    """스냅샷(문자열)·폼 값 → Decimal (치수 비교용)."""
    return None if v in (None, "") else Decimal(str(v))


def find_duplicates(
    db: Session, category: str, values: dict[str, Any], exclude_id: int | None = None
) -> list[Item]:
    """같은 고객 + 품목명 + 박스 규격 + 태그의 품목 (J47, 변경 검토 2.2·2.5).
    원지·원단은 코드가 같으면 같은 품목."""
    if category not in ("F", "I") or not values.get("customer_id"):
        return []
    q = select(Item).where(
        Item.category == category,
        Item.customer_id == values["customer_id"],
        Item.is_active.is_(True),
        func.lower(Item.name) == str(values.get("name") or "").strip().lower(),
        *(
            getattr(Item, f).is_not_distinct_from(_dec(values.get(f)))
            for f in ("length", "width", "height")
        ),
    )
    if exclude_id:
        q = q.where(Item.id != exclude_id)
    tags = rules.item_tags(category, values)
    return [it for it in db.scalars(q.limit(50)) if item_tags(it) == tags][:10]


def _check_name_free(db: Session, item: Item, name: str) -> None:
    """같은 고객 안에서 품목명이 겹치지 않게 (J19, 변경 검토 2.10).
    같은 품목의 다른 리비전은 제외."""
    if item.category not in ("F", "I") or item.customer_id is None:
        return
    q = select(Item).where(
        Item.category == item.category,
        Item.customer_id == item.customer_id,
        Item.is_active.is_(True),
        Item.id != item.id,
        func.lower(Item.name) == name.lower(),
    )
    if item.serial is not None:
        q = q.where(Item.serial != item.serial)
    other = db.scalar(q.limit(1))
    if other is not None:
        raise BusinessError(
            f"같은 고객에 같은 품목명이 있어요: {other.code} {other.name}",
            "모양·용도 같은 구분어를 붙여 주세요 (J19).",
        )


def item_tags(item: Item) -> list[str]:
    """품목 태그 (변경 검토 2.2). 목록·작업지시서·엑셀에 코드와 함께 보여준다."""
    return rules.tags_of(item)


def routing_state(db: Session, item_id: int | None) -> rules.RoutingState:
    if item_id is None:
        return rules.RoutingState(False, False)
    lines = routing_lines(db, item_id)
    # 마지막 공정은 탈지·접착·조립·싸바리 (12/23). 포장은 공정이 아니다 (마지막 공정 실적에서 입력)
    bad_last = bool(lines) and (
        lines[-1].process_code not in rules.LAST_PROCESSES
        or any(ln.process_code == rules.PACK_PROCESS for ln in lines)
    )
    return rules.RoutingState(
        has_lines=bool(lines),
        missing_detail=any(
            ln.process.requires_detail and ln.process_detail_id is None for ln in lines
        ),
        missing_partner=any(ln.is_outsourced and ln.partner_id is None for ln in lines),
        bad_last=bad_last,
    )


def refresh_completeness(db: Session, item: Item) -> None:
    db.flush()
    missing = rules.missing_fields(item.category, snapshot(item), routing_state(db, item.id))
    item.is_incomplete = bool(missing)
    item.missing_fields = rules.labels(missing) or None


# 품목 테이블의 칸 (판 사양 칸은 빼고)
ITEM_COLUMNS = {
    c.key
    for c in Item.__table__.columns
    if c.key
    not in {
        "id",
        "code",
        "category",
        "serial",
        "revision",
        "revision_of_id",
        "status",
        "confirmed_at",
        "confirmed_by",
        "is_incomplete",
        "missing_fields",
        "created_at",
        "updated_at",
        "created_by",
        "updated_by",
        "row_version",
        "spec_rev",
    }
}
# 품목 화면·이관에서 넣는 판 사양 칸 (기준 판에 저장된다). 확정 칸은 확정 화면에서만
PLATE_INPUT = set(PLATE_FIELDS) - {
    "blank_confirmed_at",
    "blank_confirmed_by",
    "print_confirmed_at",
    "print_confirmed_by",
    "print_requested",
    "print_confirm_reason",
}
ITEM_FIELDS = ITEM_COLUMNS | PLATE_INPUT
# 화면의 원지·원단 선택(12/14)과 규격(12/20): 저장 칸이 아니고 _apply_materials가 저장 칸으로 바꾼다
MATERIAL_PICKS = {
    "paper_item_id",
    "board_item_id",
    "paper_length",
    "paper_width",
    "board_length",
    "board_width",
}


def _clean(values: dict[str, Any]) -> dict[str, Any]:
    unknown = set(values) - ITEM_FIELDS - MATERIAL_PICKS
    if unknown:
        raise BusinessError(f"품목에 없는 칸이에요: {', '.join(sorted(unknown))}")
    out = {k: (None if v == "" else v) for k, v in values.items()}
    for f in rules.SIZE_FIELDS:  # 박스 규격·칼사이즈: mm 소수 2자리까지
        if out.get(f) is not None:
            out[f] = mm(out[f], rules.FIELD_LABELS.get(f, f))
    return out


def _mm_text(v: Decimal | None) -> str:
    return "—" if v is None else f"{v.normalize():f}"


def mm(v: Any, label: str = "치수") -> Decimal:
    """mm 값 (소수 2자리까지). 더 작은 자리는 받지 않는다."""
    try:
        d = Decimal(str(v).replace(",", "").strip())
    except InvalidOperation:
        raise BusinessError(f"{label}은(는) 숫자로 넣어 주세요.") from None
    if d <= 0:
        raise BusinessError(f"{label}은(는) 0보다 커야 해요.")
    q = d.quantize(Decimal("0.01"))
    if q != d:
        raise BusinessError(f"{label}은(는) 소수 2자리까지 넣어 주세요: {v}")
    return q


def create_item(
    db: Session,
    category: str,
    values: dict[str, Any],
    *,
    allow_duplicate: bool = False,
    code: str | None = None,
    quote_code: str | None = None,
    quote_id: int | None = None,
    source: Item | None = None,
    plate: Layout | None = None,
    up: int = 1,
    with_plate: bool = True,
) -> Item:
    """품목 등록. code를 주면 그 코드로 등록한다 (프로젝트팀이 미리 채번한 이관 데이터, J26).
    이때 코드가 형식·고객·구조와 맞는지 확인하고, 다음 자동 일련이 겹치지 않게 올려 둔다.

    완제품·구성품(생산)은 기준 판을 함께 만든다 (독판, 작성 상태, 12/24 판 먼저 구조).
    원지·원단·인쇄·칼사이즈 같은 판 사양은 그 판에 저장된다.
    plate를 주면 새 독판 대신 그 판에 up조로 앉힌다 (판 사양은 그 판 것, 12/24 판 대장)."""
    if plate is not None:
        drop = {*PLATE_FIELDS, *SIZE_PICKS, "paper_item_id", "board_item_id"}
        values = {k: v for k, v in values.items() if k not in drop}
        values.update(plate_spec_values(plate))
    if category not in rules.CATEGORIES:
        raise BusinessError(f"알 수 없는 품목 분류예요: {category}")
    if quote_code and category not in rules.SPEC_CATEGORIES:
        raise BusinessError("견적에서는 완제품·구성품만 새로 만들 수 있어요.")
    values = _clean(values)
    values.setdefault("base_unit", rules.DEFAULT_UNIT[category])
    if values.get("base_unit") is None:
        values["base_unit"] = rules.DEFAULT_UNIT[category]
    missing = [f for f in rules.CODE_FIELDS[category] if values.get(f) in (None, "")]
    if missing:
        raise BusinessError(
            f"{rules.CATEGORIES[category]} 코드를 만들려면 {rules.labels(missing)}이(가) 필요해요."
        )
    _check_code_values(db, category, values)
    if category == "F" and values.get("procurement") is None:
        values["procurement"] = "make"
    _apply_materials(db, category, values)
    _check_product_spec(db, category, values, values)
    plate_values = {k: values.pop(k) for k in list(values) if k in PLATE_FIELDS}
    if quote_code:
        return _create_quote_item(
            db,
            category,
            values,
            plate_values,
            quote_code,
            quote_id,
            source,
            plate=plate,
            up=up,
            with_plate=with_plate,
        )

    ctx = _code_context(db, category, values)
    fmt = numbering.get_format(db, f"item.{category}")
    revision = 0
    if category in ("P", "S"):
        computed = numbering.render(fmt, **ctx)
        if code and code != computed:
            raise BusinessError(
                f"코드가 사양과 맞지 않아요: {code} (사양으로 만든 코드 {computed})"
            )
        code = computed
        if (existing := db.scalar(select(Item).where(Item.code == code))) is not None:
            raise BusinessError(
                f"같은 사양의 {rules.CATEGORIES[category]}이(가) 이미 있어요: "
                f"{existing.code} {existing.name}",
                "기존 코드를 써 주세요.",
            )
        serial = None
    else:
        if not allow_duplicate and (dups := find_duplicates(db, category, values | plate_values)):
            raise DuplicateItemWarning(dups)
        if code:
            serial, revision = _adopt_code(db, fmt, f"item.{category}", code, ctx)
        else:
            code, serial = numbering.allocate(db, f"item.{category}", **ctx)

    item = Item(code=code, category=category, serial=serial, revision=revision, **values)
    db.add(item)
    db.flush()
    # with_plate=False: 견적 박스 (12/29 흐름 개편 2단계). 판은 발주서 전환 때 판배열로 (3a)
    if not with_plate:
        pass
    elif plate is not None:
        seat_on_plate(db, item, plate, up)
    else:
        attach_plate(db, item, plate_values)
    refresh_completeness(db, item)
    audit.record(db, "create", "item", item.id, after=snapshot(item), summary=code)
    record_spec(db, item, None, "등록")
    ensure_default_routing(db, item)
    return item


def quote_item_code(db: Session, quote_code: str) -> str:
    """견적품 임시 코드: 견적번호-n (12/15). 정식 코드는 발주서 1차 확정 때."""
    used = db.scalars(select(Item.code).where(Item.code.like(f"{quote_code}-%"))).all()
    nums = [int(c.rsplit("-", 1)[1]) for c in used if c.rsplit("-", 1)[1].isdigit()]
    return f"{quote_code}-{max(nums, default=0) + 1}"


def _create_quote_item(
    db: Session,
    category: str,
    values: dict[str, Any],
    plate_values: dict[str, Any],
    quote_code: str,
    quote_id: int | None,
    source: Item | None,
    *,
    plate: Layout | None = None,
    up: int = 1,
    with_plate: bool = True,
) -> Item:
    """견적품 (변경 검토 3.9): 코드 없이 견적한다. 구매 품목은 미리 등록한 품목으로 (R5).
    기존 제품 사양 변경이면 source = 원래 품목 (발주서 1차 확정 때 그 품목의 리비전이 된다)."""
    if values.get("procurement") == "buy":
        raise BusinessError(
            "구매 품목은 견적에서 새로 만들지 않아요.",
            "품목으로 먼저 등록한 뒤 견적에 넣어 주세요.",
        )
    item = Item(
        code=quote_item_code(db, quote_code),
        category=category,
        serial=None,
        revision=0,
        revision_of_id=source.id if source else None,
        status="quote",
        **values,
    )
    db.add(item)
    db.flush()
    # 견적품의 판은 견적 판 (임시 코드). 사양 변경이면 원래 품목의 판을 복사해 바꾼다.
    # plate를 주면 이 견적의 견적 판에 앉힌다 (견적 ② 판 카드의 [제품 앉히기], 12/25)
    # with_plate=False: 견적 박스 (12/29 흐름 개편 2단계). 판은 발주서 전환 때 판배열로 (3a)
    if not with_plate:
        pass
    elif plate is not None:
        seat_on_plate(db, item, plate, up)
    else:
        attach_plate(
            db,
            item,
            plate_values,
            quote=(quote_id, quote_code),
            copy_from=source.plate if source is not None else None,
        )
    refresh_completeness(db, item)
    audit.record(db, "create", "item", item.id, after=snapshot(item), summary=f"견적품 {item.code}")
    record_spec(db, item, None, f"견적품 ({source.code} 사양 변경)" if source else "견적품")
    if source is not None:
        copy_structure(db, source, item)
    elif with_plate:
        ensure_default_routing(db, item)
    return item


# 제품 칸 (판 사양 칸과 기준 판 빼고): 바뀌면 같은 제품이 아니다
PRODUCT_SPEC_FIELDS = set(rules.SPEC_FIELDS) - set(PLATE_FIELDS) - {"base_layout_id"}


def same_spec(db: Session, a: Item, b: Item) -> bool:
    """사양 변경 견적품이 원래 품목과 같은지: 사양·구성품·공정
    (같으면 발주서 때 원래 품목 그대로)."""
    # 판 사양(원지·인쇄·칼사이즈·분할 전 공정)은 보지 않는다: 판이 바뀌어도 제품 코드는 그대로
    # (12/24). 제품 칸(박스 규격·결속·구성품·분할 뒤 공정)이 바뀌면 리비전
    keys = PRODUCT_SPEC_FIELDS | {"name", "customer_id", "category"}
    sa, sb = snapshot(a), snapshot(b)
    if any(sa.get(k) != sb.get(k) for k in keys):
        return False

    def comps(i: Item) -> list[tuple[Any, ...]]:
        return [tuple(getattr(c, k) for k in _COMP_COPY) for c in components(db, i.id)]

    def steps(i: Item) -> list[tuple[Any, ...]]:
        return [tuple(getattr(ln, k) for k in _ROUTING_COPY) for ln in item_routing_lines(db, i.id)]

    return comps(a) == comps(b) and steps(a) == steps(b)


def code_quote_item(db: Session, item: Item, revision_of: Item | None = None) -> str:
    """견적품에 정식 코드를 붙인다 (발주서 1차 확정, 3.9 R4): 새 품목 또는 기존 품목의 리비전.
    품목도 이때 확정한다 (디자인·목형 확정 전이어도). 임시 코드를 돌려준다."""
    if item.status != "quote":
        raise BusinessError(f"{item.code}은(는) 견적품이 아니에요.")
    temp = item.code
    if revision_of is not None:
        if revision_of.serial is None or revision_of.category != item.category:
            raise BusinessError(f"{revision_of.code}의 리비전으로 만들 수 없어요.")
        if revision_of.customer_id != item.customer_id:
            raise BusinessError("다른 고객 품목의 리비전으로 만들 수 없어요.")
        latest = db.scalar(
            select(func.max(Item.revision)).where(
                Item.category == item.category,
                Item.customer_id == item.customer_id,
                Item.serial == revision_of.serial,
            )
        )
        rev = (latest or 0) + 1
        if rev > MAX_REVISION:
            raise BusinessError(
                f"리비전은 {MAX_REVISION}까지예요: {revision_of.code}", "새 품목으로 해 주세요."
            )
        ctx = _code_context(db, item.category, snapshot(item)) | {
            "seq": revision_of.serial,
            "rev": rev,
        }
        item.code = numbering.render(numbering.get_format(db, f"item.{item.category}"), **ctx)
        item.serial, item.revision, item.revision_of_id = revision_of.serial, rev, revision_of.id
    else:
        ctx = _code_context(db, item.category, snapshot(item))
        item.code, item.serial = numbering.allocate(db, f"item.{item.category}", **ctx)
        item.revision, item.revision_of_id = 0, None
    confirm_item_on_order(db, item)
    audit.record(db, "code", "item", item.id, summary=f"{temp} → {item.code}")
    return temp


def confirm_item_on_order(db: Session, item: Item) -> None:
    """발주서 1차 확정 때 품목 확정 (3.9 R4). 디자인·목형
    확정은 기다리지 않는다 (태그로 보인다)."""
    if item.status == "confirmed":
        return
    item.status = "confirmed"
    item.confirmed_at = clock.now()
    item.confirmed_by = current_actor().user_id
    db.flush()


def _detail_codes(db: Session, process_code: str) -> set[str]:
    return set(
        db.scalars(select(ProcessDetail.code).where(ProcessDetail.process_code == process_code))
    )


def _apply_materials(
    db: Session, category: str, values: dict[str, Any], current: Item | None = None
) -> None:
    """화면의 원지·원단 선택(paper_item_id, board_item_id)을 저장 칸으로 바꾼다 (12/14).

    원지만 → 원지, 원단만 → 원단, 둘 다 → 원지+원단 조합. 한쪽만 들어오면 다른 쪽은 지금 값."""
    sizes = {f: values.pop(f) for f in SIZE_PICKS if f in values}
    picked = "paper_item_id" in values or "board_item_id" in values
    if category in rules.SPEC_CATEGORIES and (sizes or picked):
        _apply_sizes(
            values,
            sizes,
            current,
            paper=bool(values.get("paper_item_id", current and current.paper_item_id)),
            board=bool(values.get("board_item_id", current and current.board_item_id)),
        )
    if not picked:
        return
    paper_id = values.pop("paper_item_id", current.paper_item_id if current else None)
    board_id = values.pop("board_item_id", current.board_item_id if current else None)
    if category not in rules.SPEC_CATEGORIES:
        return
    for ref_id, want in ((paper_id, "P"), (board_id, "S")):
        ref = db.get(Item, ref_id) if ref_id else None
        if ref_id and (ref is None or ref.category != want):
            raise BusinessError(
                f"{rules.CATEGORIES[want]} 칸에는 {rules.CATEGORIES[want]}을 골라 주세요."
            )
    values["production_type"] = rules.production_type_of(bool(paper_id), bool(board_id))
    values["base_sheet_item_id"] = paper_id or board_id
    values["base_liner_item_id"] = board_id if paper_id else None


SIZE_PICKS = ("paper_length", "paper_width", "board_length", "board_width")


def _apply_sizes(
    values: dict[str, Any],
    sizes: dict[str, Any],
    current: Item | None,
    *,
    paper: bool,
    board: bool,
) -> None:
    """화면의 원지 규격·원단 규격을 저장 칸으로 바꾼다 (12/20). 두 규격은 달라도 된다.

    원지가 있으면 sheet_* = 원지, liner_* = 원단. 원단만이면 sheet_* = 원단.
    넣지 않은 쪽은 지금 값. 자재를 빼고 더해도 남은 자재의 규격은 따라간다."""
    for has, name, kind in ((paper, "원지를", "paper"), (board, "원단을", "board")):
        if not has and (sizes.get(f"{kind}_length") or sizes.get(f"{kind}_width")):
            raise BusinessError(f"{name[:2]} 규격을 넣으려면 {name} 먼저 골라 주세요.")
    if not (paper or board):
        return
    for side in ("length", "width"):
        p, b = (
            sizes.get(f"{kind}_{side}", getattr(current, f"{kind}_{side}", None))
            for kind in ("paper", "board")
        )
        # 저장 칸을 직접 준 값(데모·이관)이 먼저
        values.setdefault(f"sheet_{side}", (p if paper else b) or None)
        values.setdefault(f"liner_{side}", (b if paper and board else None) or None)


def check_size_pair(length: Any, width: Any, what: str = "시트") -> None:
    """장·폭은 둘 다 넣거나 둘 다 비운다. 0 이하는 받지 않는다."""
    if bool(length) != bool(width):
        raise BusinessError(f"{what} 장·폭은 둘 다 넣거나 둘 다 비워 주세요.")
    if any(v is not None and int(v) < 0 for v in (length, width)):
        raise BusinessError(f"{what} 장·폭은 0보다 커야 해요.")


def _check_product_spec(
    db: Session, category: str, values: dict[str, Any], merged: dict[str, Any]
) -> None:
    """원지·원단 조합·싸바리·자재 칸·코팅·후가공 (v1.4 3.1, 변경 검토 2.2).
    values에 기본값을 채운다."""
    if category not in rules.SPEC_CATEGORIES:
        if values.get("sheet_length") or values.get("sheet_width"):
            raise BusinessError(
                "원지·원단 품목에는 장·폭을 넣지 않아요.",
                "규격은 제품의 원지·원단 규격과 발주·재고에서 관리해요.",
            )
        return
    ptype = merged.get("production_type")
    check_size_pair(
        merged.get("sheet_length"),
        merged.get("sheet_width"),
        "원단 규격" if ptype == "board" else "원지 규격",
    )
    if ptype == "paper_board":
        check_size_pair(merged.get("liner_length"), merged.get("liner_width"), "원단 규격")
    elif merged.get("liner_length") or merged.get("liner_width"):
        values["liner_length"] = values["liner_width"] = None  # 합지일 때만
    if ptype is not None and ptype not in rules.PRODUCTION_TYPE:
        raise BusinessError(f"알 수 없는 원지·원단 조합이에요: {ptype}")
    if merged.get("sabari") and ptype != "paper":
        raise BusinessError("싸바리는 원지만 고를 때 쓸 수 있어요.")
    if not merged.get("sabari") and (merged.get("board_spec") or merged.get("board_supply")):
        values["board_spec"] = values["board_supply"] = None  # 싸바리일 때만 (12/14)
    if ptype != "board" and merged.get("resin_plate_supply"):
        values["resin_plate_supply"] = None  # 수지판 조달은 원단만일 때 (12/14)
    proc = merged.get("procurement")
    if category == "F" and proc is not None and proc not in rules.PROCUREMENT_F:
        raise BusinessError("완제품 조달 구분은 생산·구매 중 하나예요.")
    if values.get("coating"):  # 여러 개 (12/14), 쉼표로
        codes = routing_calc.split_codes(values["coating"])
        unknown = [c for c in codes if c not in _detail_codes(db, "OP02")]
        if unknown:
            raise BusinessError(f"코팅 세부 공정에 없는 코드예요: {', '.join(unknown)}")
        values["coating"] = ", ".join(dict.fromkeys(codes)) or None
    if values.get("finishes"):
        codes = routing_calc.split_codes(values["finishes"])
        unknown = [c for c in codes if c not in _detail_codes(db, "OP03")]
        if unknown:
            raise BusinessError(f"후가공 세부 공정에 없는 코드예요: {', '.join(unknown)}")
        values["finishes"] = ", ".join(dict.fromkeys(codes)) or None
    if ptype is None:
        return
    sheet_cat, liner_cat = rules.PRODUCTION_SHEETS[ptype]
    label = rules.PRODUCTION_TYPE[ptype]
    for f, want in (("base_sheet_item_id", sheet_cat), ("base_liner_item_id", liner_cat)):
        ref_id = merged.get(f)
        if not ref_id or (f not in values and "production_type" not in values):
            continue
        ref = db.get(Item, ref_id)
        if ref is None:
            continue
        if want is None:
            raise BusinessError(f"{label} 품목은 {rules.FIELD_LABELS[f]}을(를) 쓰지 않아요.")
        if ref.category != want:
            raise BusinessError(
                f"{label} 품목의 {rules.FIELD_LABELS[f]}은(는) "
                f"{rules.CATEGORIES[want]}이어야 해요: {ref.code}"
            )
    if merged.get("sabari") and not merged.get("board_supply"):
        values["board_supply"] = setting.get(db, setting.SABARI_BOARD_SUPPLY)
    if ptype == "board" and not merged.get("resin_plate_supply"):
        values["resin_plate_supply"] = setting.get(db, setting.RESIN_PLATE_SUPPLY)


# ================================================================ 생산에 쓰인 품목·판 (12/25)
# 생산 확정으로 Job에 한 번이라도 들어간 품목·판은 고치지 않는다. 바꾸려면 리비전(판은 새 버전).
# 묶음별 잠금(12/18 담당 잠금)·변경 요청은 없앴다: 소통은 게시판, Job 전에는 바로 고친다.

_JOB_ITEM = table("job_item", column("item_id"))
_JOB = table("job", column("layout_id"))

# 확정 묶음 → 확정 권한 (확정한 칸이 바뀌어 확정이 풀리면 그 부서에 알림)
CONFIRM_OWNER_PERM = {"print": "masterdata.print.confirm", "blank": "masterdata.blank.confirm"}

IN_PRODUCTION_HINT = (
    "이번 발주서에 필요한 내용은 발주서 › 비고 탭에 적고, 사양을 바꾸려면 [리비전 만들기]로 "
    "새 리비전을 만들어 고쳐 주세요 (지난 생산 사양은 그대로 남아요)."
)
# 생산에 쓰인 품목에서도 고치는 칸 (12/26): 비고(비고 탭)와 포장 정보만, 나머지는 리비전
PRODUCTION_EDITABLE = ("bundle_qty", "pallet_bundles", "base_pallet_id")


def in_production(db: Session, item_id: int | None) -> bool:
    """생산에 쓰인 품목: Job(취소된 것 포함)에 한 번이라도 들어갔다 (Q4)."""
    if item_id is None:
        return False
    q = select(_JOB_ITEM.c.item_id).where(_JOB_ITEM.c.item_id == item_id).limit(1)
    return db.execute(q).first() is not None


def plate_in_production(db: Session, layout_id: int | None) -> bool:
    """생산에 쓰인 판: 이 판(버전)으로 Job이 만들어졌다."""
    if layout_id is None:
        return False
    q = select(_JOB.c.layout_id).where(_JOB.c.layout_id == layout_id).limit(1)
    return db.execute(q).first() is not None


def plate_routing_lock(db: Session, layout_id: int | None) -> str | None:
    """판 공정이 잠겼으면 까닭: 'job'(생산 오더를 만든 판) · 'die_order'(목형을 발주한 판,
    운영 설정 masterdata.routing_lock_at = die_order일 때만). 안 잠겼으면 None (12/28)."""
    if layout_id is None:
        return None
    if plate_in_production(db, layout_id):
        return "job"
    if setting.get(db, setting.ROUTING_LOCK_AT) == "die_order":
        lay = db.get(Layout, layout_id)
        if lay is not None and lay.locked_at is not None:
            return "die_order"
    return None


PLATE_LOCK_LABEL = {"job": "생산에 쓰인 판", "die_order": "목형을 발주한 판"}


def check_not_in_production(db: Session, item: Item) -> None:
    if in_production(db, item.id):
        raise BusinessError(f"생산에 쓰인 품목이라 고칠 수 없어요: {item.code}", IN_PRODUCTION_HINT)


def _update_in_production(db: Session, item: Item, values: dict[str, Any]) -> Item:
    """생산에 쓰인 품목: 포장 정보만 고친다 (12/26). 다른 칸이 바뀌면 리비전으로."""
    values = _clean(values)
    bad = [
        k
        for k, v in values.items()
        if k not in PRODUCTION_EDITABLE
        and k not in MATERIAL_PICKS
        and not _same(v, getattr(item, k, None))
    ]
    if bad:
        names = ", ".join(rules.FIELD_LABELS.get(f, f) for f in bad)
        raise BusinessError(
            f"생산에 쓰인 품목은 비고·포장 정보만 고칠 수 있어요: {names}", IN_PRODUCTION_HINT
        )
    before = snapshot(item)
    for k in PRODUCTION_EDITABLE:
        if k in values:
            setattr(item, k, values[k])
    db.flush()
    refresh_completeness(db, item)
    audit.record(
        db,
        "update",
        "item",
        item.id,
        before=before,
        after=snapshot(item),
        summary=f"{item.code} 포장 정보",
    )
    return item


def _same(a: Any, b: Any) -> bool:
    if a in (None, "") and b in (None, ""):
        return True
    if isinstance(a, str) and isinstance(b, str):
        return a.replace(" ", "") == b.replace(" ", "")
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except InvalidOperation, ValueError:
        return a == b


def _reconfirm_notice(db: Session, item: Item, group: str, changed: list[str]) -> None:
    """확정한 칸이 바뀌어 확정이 풀렸다 → 맡은 부서(확정 권한자)에 다시 확정하라고 알린다."""
    dept, what, _fields, url = rules.CONFIRM_GROUPS[group]
    me = current_actor().user_id
    ids = [
        u for u in users_with_permission(db, CONFIRM_OWNER_PERM[group], explicit=True) if u != me
    ]
    if not ids:
        return
    names = ", ".join(rules.FIELD_LABELS.get(f, f) for f in changed)
    notify.notify(
        db,
        "item.reconfirm",
        f"{what} 다시 필요: {item.name}",
        body=f"확정한 칸이 바뀌었어요: {names}. {dept}에서 다시 확정해 주세요.",
        link=f"{url}{item.id}",
        entity="item",
        entity_id=item.id,
        user_ids=ids,
    )


def unconfirm(db: Session, item: Item, group: str, reason: str) -> None:
    """확정 해제 (사유): 그 묶음이 다시 영업 차례가 된다. 처음 등록한 사람에게 알린다."""
    reason = (reason or "").strip()
    if not reason:
        raise BusinessError("확정을 푸는 사유를 넣어 주세요.")
    dept, what, _fields, _url = rules.CONFIRM_GROUPS[group]
    if group == "print":
        if item.print_confirmed_at is None:
            raise BusinessError("확정되지 않은 인쇄 사양이에요.")
        item.print_confirmed_at = item.print_confirmed_by = None
        item.print_requested = item.print_confirm_reason = None
    else:
        if item.blank_confirmed_at is None:
            raise BusinessError("확정되지 않은 칼사이즈예요.")
        item.blank_confirmed_at = item.blank_confirmed_by = None
    audit.record(db, f"unconfirm_{group}", "item", item.id, summary=f"{item.code} {reason}")
    me = current_actor().user_id
    ids = [u for u in (item.created_by,) if u and u != me]
    if ids:
        notify.notify(
            db,
            "item.unconfirmed",
            f"{what} 해제: {item.name}",
            body=f"{dept}: {reason}. 영업이 고칠 수 있어요.",
            link=f"/masterdata/items/{item.id}",
            entity="item",
            entity_id=item.id,
            user_ids=ids,
        )


def _check_plate_material(item: Item, values: dict[str, Any]) -> None:
    """원지·원단이 바뀌면 판 새 버전 (12/24): 확정한 판에서는 바로 바꾸지 않는다."""
    lay = item.plate
    if lay is None or lay.status != "confirmed":
        return
    if any(k in values and values[k] != getattr(item, k) for k in PLATE_MATERIALS):
        raise BusinessError(
            f"확정한 판 {lay.code}의 원지·원단은 바로 바꿀 수 없어요.",
            "판 화면에서 새 버전을 만들어 고쳐 주세요 (이 판을 쓰는 제품은 새 버전으로 옮겨요).",
        )


PLATE_MATERIALS = ("base_sheet_item_id", "base_liner_item_id")


def _reset_confirms(db: Session, item: Item, before: dict[str, Any], owner: str | None) -> None:
    """확정 뒤 그 묶음 칸이 바뀌면 다시 확정 전으로 (디자인실·목형실이 다시 확정, 12/25)."""
    confirmed = {"print": item.print_confirmed_at, "blank": item.blank_confirmed_at}
    for group, at in confirmed.items():
        if at is None:
            continue
        fields = rules.CONFIRM_GROUPS[group][2]
        changed = [f for f in fields if f in before and not _same(before[f], getattr(item, f))]
        if not changed:
            continue
        if group == "print":
            item.print_confirmed_at = item.print_confirmed_by = None
            item.print_requested = item.print_confirm_reason = None
        else:
            item.blank_confirmed_at = item.blank_confirmed_by = None
        if owner != group:
            _reconfirm_notice(db, item, group, changed)


def update_item(
    db: Session,
    item: Item,
    values: dict[str, Any],
    *,
    allow_duplicate: bool = False,
    reason: str | None = None,
    reason_kind: str | None = None,
    can_rename: bool = True,
    owner: str | None = None,
) -> Item:
    """품목 수정. 완제품·구성품의 사양 칸이 바뀌면 사양 차수를 올린다 (reason = 변경 사유).
    발주서 확정된 품목의 제품명은 권한자만 바꾼다 (can_rename, 변경 검토 2.10).
    코드·리비전·디자인 버전은 그대로, 이력은 사양 차수·변경 이력에 남는다.

    생산에 쓰인 품목은 고치지 않는다 (리비전으로, 12/25). 확정한 칸(인쇄 정보·칼사이즈 묶음)이
    바뀌면 확정이 풀리고 맡은 부서에 알린다. owner = 그 부서가 확정 화면에서 고칠 때 (알림 없음)."""
    if in_production(db, item.id):
        return _update_in_production(db, item, values)
    if reason_kind and reason_kind not in rules.SPEC_REASON_KIND:
        raise BusinessError("변경 구분은 고객 요청·내부 검토·디자인부 중 하나예요.")
    values = _clean(values)
    for f in rules.CODE_LOCKED[item.category]:
        if f in values and values[f] != getattr(item, f):
            raise BusinessError(
                f"{rules.FIELD_LABELS.get(f, f)}은(는) 코드에 들어가서 바꿀 수 없어요.",
                "규격·구조가 바뀌면 리비전을 올리거나 새 품목으로 등록해 주세요.",
            )
    _check_code_values(db, item.category, values)
    new_name = values.get("name")
    if new_name is not None and str(new_name).strip() != item.name:
        if item.status == "confirmed" and not can_rename:
            raise BusinessError(
                "발주서 확정된 품목의 제품명은 권한자만 바꿀 수 있어요.",
                "영업 팀장에게 요청해 주세요.",
            )
        values["name"] = str(new_name).strip()
        _check_name_free(db, item, values["name"])
    before = snapshot(item)
    _apply_materials(db, item.category, values, item)
    _check_product_spec(db, item.category, values, {**before, **values})
    if not allow_duplicate and item.category in ("F", "I"):
        merged_all = {**before, **values}
        if dups := find_duplicates(db, item.category, merged_all, exclude_id=item.id):
            raise DuplicateItemWarning(dups)
    spec_before = spec_snapshot(item)
    plate_values = {k: v for k, v in values.items() if k in PLATE_FIELDS}
    _check_plate_material(item, values)
    if item.base_layout_id and plate_in_production(db, item.base_layout_id):
        changed = [k for k, v in plate_values.items() if not _same(v, getattr(item, k))]
        if changed:
            names = ", ".join(rules.FIELD_LABELS.get(f, f) for f in changed)
            raise BusinessError(
                f"생산에 쓰인 판의 판 정보라 고칠 수 없어요: {names}",
                "판 화면에서 새 버전을 만들어 고쳐 주세요.",
            )
    if any(v not in (None, "", False) for v in plate_values.values()):
        attach_plate(db, item, {})
    # 같은 판을 기준 판으로 쓰는 다른 제품도 판 사양이 함께 바뀐다 (사양 차수도 함께)
    siblings = [
        (it, spec_snapshot(it)) for it in plate_users(db, item.base_layout_id) if it.id != item.id
    ]
    for k, v in values.items():
        setattr(item, k, v)
    if (plate_values or {"length", "width", "height"} & set(values)) and item.plate is not None:
        db.flush()
        recalc_layout(db, item.plate)  # 품목 화면에서 고친 판 사양도 면적·사용률에 (12/28)
    _reset_confirms(db, item, before, owner)
    if before.get("print_method") != item.print_method:
        sync_print_detail(db, item)
    refresh_completeness(db, item)
    audit.record(
        db, "update", "item", item.id, before=before, after=snapshot(item), summary=item.code
    )
    record_spec(db, item, spec_before, (reason or "").strip() or None, reason_kind or None)
    for it, it_before in siblings:
        record_spec(db, it, it_before, f"같은 판 {item.code}에서 판 사양 변경", reason_kind or None)
    ensure_default_routing(db, item)
    return item


# ================================================================ 인쇄 사양 확정 (설계 v1.4 3.2)


def print_values(item: Item) -> dict[str, Any]:
    return {f: getattr(item, f) for f in rules.PRINT_FIELDS}


def print_source(item: Item | Layout) -> str:
    """견적·선발주가 쓰는 인쇄 사양: 'confirmed'(디자인부 확정) / 'requested'(요청값)."""
    return "confirmed" if item.print_confirmed_at else "requested"


def confirm_print(
    db: Session, item: Item, values: dict[str, Any] | None = None, reason: str | None = None
) -> Item:
    """디자인부가 인쇄 방식·도수를 확정한다. 요청값과 다르게 확정하면 사유를 남기고,
    사양 차수가 올라 영향받는 문서(견적 판 수 등)에 '다시 산출' 경고가 뜬다."""
    if item.category not in rules.SPEC_CATEGORIES:
        raise BusinessError("완제품·구성품만 인쇄 사양을 확정해요.")
    requested = print_values(item)
    group = rules.CONFIRM_GROUPS["print"][2]  # 인쇄 칸 + 코팅·후가공 (12/18)
    changed = {
        f: v for f, v in (values or {}).items() if f in group and not _same(v, getattr(item, f))
    }
    reason = (reason or "").strip() or None
    if changed and not reason:
        raise BusinessError("요청값과 다르게 확정하면 사유를 넣어 주세요.")
    if changed:
        update_item(
            db,
            item,
            changed,
            allow_duplicate=True,
            reason=reason,
            reason_kind="design",
            owner="print",
        )
    item.print_requested = requested if changed else None
    item.print_confirm_reason = reason if changed else None
    item.print_confirmed_at = clock.now()
    item.print_confirmed_by = current_actor().user_id
    audit.record(
        db,
        "print_confirm",
        "item",
        item.id,
        summary=f"{item.code} 인쇄 사양 확정"
        + (f" (요청값과 다름: {', '.join(changed)} · {reason})" if changed else ""),
    )
    _spec_confirmed(db, item)
    return item


SHEET_SIZE_FIELDS = ("sheet_length", "sheet_width", "liner_length", "liner_width")


def confirm_blank(
    db: Session, item: Item, values: dict[str, Any] | None = None, reason: str | None = None
) -> Item:
    """목형실이 칼사이즈(장·폭)를 확정한다 (목형 확정, 12/14).

    바꿔서 확정하면 사유를 남기고 사양 차수가 오른다."""
    if item.category not in rules.SPEC_CATEGORIES:
        raise BusinessError("완제품·구성품만 칼사이즈를 확정해요.")
    current = {f: getattr(item, f) for f in rules.BLANK_FIELDS}
    # 칼사이즈 + 박스 규격(장·폭·고)도 목형실이 고쳐서 확정한다 (담당 잠금, 12/18)
    # 원지·원단 규격도 목형실이 고친다 (12/20). mm 정수
    box = {f: getattr(item, f) for f in ("length", "width", "height", *SHEET_SIZE_FIELDS)}
    given: dict[str, Any] = {
        f: None if v is None else int(v) if f in SHEET_SIZE_FIELDS else mm(v)
        for f, v in (values or {}).items()
    }
    changed = {f: v for f, v in given.items() if f in current | box and v != (current | box)[f]}
    merged = current | changed
    if not all(merged.values()):
        raise BusinessError("칼사이즈 장·폭을 넣은 뒤 확정해 주세요.")
    reason = (reason or "").strip() or None
    if changed and not reason:
        raise BusinessError("칼사이즈를 바꿔서 확정하면 사유를 넣어 주세요.")
    if changed:
        update_item(
            db,
            item,
            changed,
            allow_duplicate=True,
            reason=reason,
            reason_kind="design",
            owner="blank",
        )
    item.blank_confirmed_at = clock.now()
    item.blank_confirmed_by = current_actor().user_id
    audit.record(
        db,
        "blank_confirm",
        "item",
        item.id,
        summary=f"{item.code} 칼사이즈 확정 "
        f"{_mm_text(item.blank_length)}×{_mm_text(item.blank_width)}"
        + (f" (변경: {reason})" if changed else ""),
    )
    _spec_confirmed(db, item)
    return item


# 인쇄 사양·칼사이즈 확정 뒤 (12/18): 생산 확정 조건이 채워졌을 수 있다 → 영업 쪽 알림
SPEC_CONFIRMED_HOOKS: list[Callable[[Session, Item], None]] = []


def _spec_confirmed(db: Session, item: Item) -> None:
    db.flush()
    for hook in SPEC_CONFIRMED_HOOKS:
        hook(db, item)


# ================================================================ 사양 차수 (설계 v1.4 3.2)

# 영업(sales)이 등록: 사양이 바뀌면 진행 중인 디자인 의뢰의 담당에게 알린다. (db, item, 새 차수)
SPEC_CHANGE_HOOKS: list[Callable[[Session, Item, SpecRevision], None]] = []


def spec_snapshot(item: Item) -> dict[str, Any]:
    full = snapshot(item)
    out = {k: full.get(k) for k in rules.SPEC_FIELDS}
    for f in rules.SIZE_FIELDS:  # mm: 정수면 숫자 그대로 (예전 차수와 같게), 아니면 "150.5"
        v = getattr(item, f)
        if v is not None:
            d = Decimal(v)
            out[f] = int(d) if d == d.to_integral_value() else f"{d.normalize():f}"
    return out


def record_spec(
    db: Session,
    item: Item,
    before: dict[str, Any] | None,
    reason: str | None = None,
    reason_kind: str | None = None,
) -> SpecRevision | None:
    """사양 차수를 올리고 스냅샷을 남긴다. before=None이면 1차(등록), 바뀐 칸이 없으면 안 남긴다."""
    if item.category not in rules.SPEC_CATEGORIES:
        return None
    db.flush()
    after = spec_snapshot(item)
    changes = (
        {}
        if before is None
        else {k: [before.get(k), v] for k, v in after.items() if before.get(k) != v}
    )
    if before is not None and not changes:
        return None
    item.spec_rev = (item.spec_rev or 0) + 1
    rev = SpecRevision(
        item_id=item.id,
        rev_no=item.spec_rev,
        snapshot=after,
        changes=changes,
        reason=reason,
        reason_kind=reason_kind,
    )
    db.add(rev)
    db.flush()
    if before is not None:
        for hook in SPEC_CHANGE_HOOKS:
            hook(db, item, rev)
    return rev


def spec_revisions(db: Session, item_id: int) -> list[SpecRevision]:
    return list(
        db.scalars(
            select(SpecRevision)
            .where(SpecRevision.item_id == item_id)
            .order_by(SpecRevision.rev_no.desc())
        )
    )


def spec_revision(db: Session, item_id: int, rev_no: int) -> SpecRevision:
    rev = db.scalar(
        select(SpecRevision).where(SpecRevision.item_id == item_id, SpecRevision.rev_no == rev_no)
    )
    if rev is None:
        raise NotFoundError(f"{rev_no}차 사양이 없어요.")
    return rev


def spec_diff(
    db: Session, item_id: int, from_rev: int, to_rev: int
) -> list[tuple[str, Any, Any, tuple[str, ...]]]:
    """두 차수 사이에 바뀐 칸: (칸, 이전, 이후, 영향). 칸 순서는 SPEC_FIELDS."""
    a = spec_revision(db, item_id, from_rev).snapshot
    b = spec_revision(db, item_id, to_rev).snapshot
    return [
        (k, a.get(k), b.get(k), impacts)
        for k, impacts in rules.SPEC_FIELDS.items()
        if a.get(k) != b.get(k)
    ]


def spec_label(field_name: str) -> str:
    return rules.FIELD_LABELS.get(field_name, field_name)


def _mm_short(v: Decimal | None) -> str:
    """150.00 → 150, 150.50 → 150.5"""
    if v is None:
        return "?"
    return f"{v.to_integral_value():f}" if v == v.to_integral_value() else f"{v.normalize():f}"


def box_size_text(item: Item) -> str:
    """박스 규격 장×폭×고 (없으면 빈 문자열)."""
    if item.length is None and item.width is None and item.height is None:
        return ""
    return "×".join(_mm_short(v) for v in (item.length, item.width, item.height))


def blank_size_text(obj: Item | Layout) -> str:
    """칼사이즈 장×폭 (없으면 빈 문자열). 제품이면 기준 판의 칼사이즈."""
    if obj.blank_length is None and obj.blank_width is None:
        return ""
    return "×".join(_mm_short(v) for v in (obj.blank_length, obj.blank_width))


def _detail_names(db: Session, codes: str | None) -> str:
    out = []
    for c in [c.strip() for c in (codes or "").split(",") if c.strip()]:
        name = db.scalar(select(ProcessDetail.name).where(ProcessDetail.code == c).limit(1))
        out.append(name or c)
    return ", ".join(out)


def print_text(item: Item | Layout) -> str:
    """인쇄 정보 한 줄: 오프셋 · 앞 4도+별색 1 · 뒤 1도. 판을 주면 그 판의 인쇄 사양."""
    if not item.print_method:
        return ""
    parts = [rules.PRINT_METHOD.get(item.print_method, item.print_method)]
    if item.print_method != "none":
        for side, colors, spot in (
            ("앞", item.front_colors, item.front_spot),
            ("뒤", item.back_colors, item.back_spot),
        ):
            if colors or spot:
                parts.append(f"{side} {colors or 0}도" + (f"+별색 {spot}" if spot else ""))
    return " · ".join(parts)


@dataclass
class BriefRow:
    """디자인 의뢰 화면의 박스 규격·인쇄 한 칸. 이름 먼저, 코드는 (코드) (12/15).
    chip: "blank" = 목형 확정(칼사이즈), "print" = 디자인 확정(인쇄), 항목명 옆에 표시."""

    label: str
    value: str
    code: str | None = None
    href: str | None = None
    chip: str | None = None


def item_brief(db: Session, item: Item) -> list[BriefRow]:
    """디자인 의뢰 화면용 박스 규격·인쇄 정보 (12/15). 빈 칸은 '—'."""
    sheet = db.get(Item, item.base_sheet_item_id) if item.base_sheet_item_id else None
    box, blank, printing = box_size_text(item), blank_size_text(item), print_text(item)
    rows = [
        BriefRow("박스 규격", f"{box} mm" if box else ""),
        BriefRow("칼사이즈", f"{blank} mm" if blank else "", chip="blank"),
        BriefRow("생산 타입", rules.PRODUCTION_TYPE.get(item.production_type or "", "")),
        BriefRow(
            "원지·원단",
            sheet.name if sheet else "",
            sheet.code if sheet else None,
            f"/masterdata/items/{sheet.id}" if sheet else None,
        ),
        BriefRow(item.size_label, f"{item.size.text} mm" if item.size else ""),
        *(
            [BriefRow("원단 규격", f"{item.liner_size.text} mm" if item.liner_size else "")]
            if item.base_liner_item_id
            else []
        ),
        BriefRow("인쇄", printing, chip="print"),
        BriefRow("코팅", _detail_names(db, item.coating)),
        BriefRow("후가공", _detail_names(db, item.finishes)),
    ]
    for r in rows:
        r.value = r.value or "—"
    return rows


def spec_value(db: Session, field_name: str, value: Any) -> str:
    """사양 값 보기용 (품목 참조는 코드, 선택 값은 이름)."""
    if value is None or value == "":
        return "—"
    if field_name in ("base_sheet_item_id", "base_liner_item_id"):
        ref = db.get(Item, value)
        return f"{ref.code} {ref.name}" if ref else str(value)
    if field_name == "base_layout_id":
        lay = db.get(Layout, value)
        return lay.code if lay else str(value)
    if field_name == "print_method":
        return rules.PRINT_METHOD.get(value) or str(value)
    if field_name == "procurement":
        return rules.PROCUREMENT_F.get(value) or rules.PROCUREMENT.get(value) or str(value)
    if field_name == "production_type":
        return rules.PRODUCTION_TYPE.get(value) or str(value)
    if isinstance(value, bool):
        return "예" if value else "아니요"
    return str(value)


def revise_item(db: Session, item: Item, reason: str | None = None) -> Item:
    """리비전 올리기 (J6~J8): 같은 일련, 리비전 +1. 구성품·라우팅을 복사한다.
    생산에 쓰인 품목을 바꿀 때 쓴다 (12/25). reason = 리비전 사유 (리비전 이력에 보인다)."""
    reason = (reason or "").strip() or None
    if item.category not in ("F", "I") or item.serial is None:
        raise BusinessError("리비전은 완제품·구성품만 올릴 수 있어요.")
    latest = db.scalar(
        select(func.max(Item.revision)).where(
            Item.category == item.category,
            Item.customer_id == item.customer_id,
            Item.serial == item.serial,
        )
    )
    rev = (latest or 0) + 1
    if rev > MAX_REVISION:
        raise BusinessError(
            f"리비전은 {MAX_REVISION}까지예요: {item.code}", "새 품목으로 등록해 주세요."
        )
    ctx = _code_context(db, item.category, snapshot(item)) | {"seq": item.serial, "rev": rev}
    code = numbering.render(numbering.get_format(db, f"item.{item.category}"), **ctx)
    copy = {k: getattr(item, k) for k in ITEM_COLUMNS}  # 기준 판(판 사양)은 함께 쓴다
    new = Item(
        code=code,
        category=item.category,
        serial=item.serial,
        revision=rev,
        revision_of_id=item.id,
        **copy,
    )
    db.add(new)
    db.flush()
    for c in components(db, item.id):
        db.add(ProductComponent(parent_item_id=new.id, **{k: getattr(c, k) for k in _COMP_COPY}))
    for ln in item_routing_lines(db, item.id):
        db.add(RoutingLine(item_id=new.id, **{k: getattr(ln, k) for k in _ROUTING_COPY}))
    db.flush()
    copy_notes(db, item, new)
    # 리비전의 판 (12/25): 앞 판의 새 버전에 앞 리비전 대신 앉는다. 앞 판은 앞 리비전이 그대로 쓴다
    if item.plate is not None and any(ll.item_id == item.id for ll in item.plate.lines):
        new_layout_version(db, item.plate, revision=(item, new))
    refresh_completeness(db, new)
    why = f" · {reason}" if reason else ""
    audit.record(db, "revise", "item", new.id, summary=f"{item.code} → {code}{why}")
    record_spec(db, new, None, f"{item.code} 리비전{why}")
    return new


PLATE_CONFIRMS_ITEM = (
    "print_confirmed_at",
    "print_confirmed_by",
    "print_requested",
    "print_confirm_reason",
    "blank_confirmed_at",
    "blank_confirmed_by",
    "created_at",
    "created_by",
    "updated_at",
    "updated_by",
)
# 리비전 이력에서 견줄 칸 (확정 기록·코드·상태는 빼고)
_REV_SKIP = {"code", "revision", "revision_of_id", "base_layout_id", "status", "is_active"}
_REV_SKIP |= {"is_incomplete", "missing_fields", "spec_rev", *PLATE_CONFIRMS_ITEM}


@dataclass(frozen=True)
class RevisionRow:
    item: Item
    changes: list[tuple[str, str, str]]  # (칸 이름, 앞 리비전 값, 이 리비전 값) 보기용
    reason: str | None


def revision_history(db: Session, item: Item) -> list[RevisionRow]:
    """같은 일련의 리비전들 (리비전 순서): 앞 리비전과 달라진 칸·사유 (리비전 이력 탭, 12/25)."""
    if item.serial is None:
        return []
    revs = list(
        db.scalars(
            select(Item)
            .where(
                Item.category == item.category,
                Item.customer_id == item.customer_id,
                Item.serial == item.serial,
            )
            .order_by(Item.revision)
        )
    )
    reasons = {
        log.entity_id: (log.summary or "").partition(" · ")[2] or None
        for log in db.scalars(
            select(audit.AuditLog).where(
                audit.AuditLog.entity == "item",
                audit.AuditLog.action == "revise",
                audit.AuditLog.entity_id.in_([r.id for r in revs]),
            )
        )
    }
    out: list[RevisionRow] = []
    prev: dict[str, Any] | None = None
    for r in revs:
        snap = {k: v for k, v in snapshot(r).items() if k in ITEM_COLUMNS | set(PLATE_FIELDS)}
        changes = []
        if prev is not None:
            for k, v in snap.items():
                if k not in _REV_SKIP and not _same(prev.get(k), v):
                    changes.append(
                        (spec_label(k), spec_value(db, k, prev.get(k)), spec_value(db, k, v))
                    )
        out.append(RevisionRow(r, changes, reasons.get(r.id)))
        prev = snap
    return out


def copy_structure(db: Session, source: Item, new: Item) -> None:
    """품목 복사 (12/15): 원본의 구성품·분할 뒤 공정을 새 품목에 복사한다. 저장 때 만든 기본 공정
    대신 원본 공정을 쓴다. 판 사양·판 공정은 새 품목의 판을 만들 때 복사했다 (attach_plate).
    디자인·목형은 복사하지 않는다 (새 품목은 새로 확정)."""
    if new.category not in rules.SPEC_CATEGORIES or source.category != new.category:
        return
    clear_routing(db, new, plate=False)
    for c in components(db, source.id):
        db.add(ProductComponent(parent_item_id=new.id, **{k: getattr(c, k) for k in _COMP_COPY}))
    for ln in item_routing_lines(db, source.id):
        db.add(RoutingLine(item_id=new.id, **{k: getattr(ln, k) for k in _ROUTING_COPY}))
    db.flush()
    copy_notes(db, source, new)
    refresh_completeness(db, new)
    audit.record(db, "copy", "item", new.id, summary=f"{source.code} → {new.code}")


def set_item_active(db: Session, item: Item, active: bool) -> None:
    item.is_active = active
    audit.record(db, "activate" if active else "deactivate", "item", item.id, summary=item.code)


def item_history(db: Session, item_id: int) -> list[audit.AuditLog]:
    return list(
        db.scalars(
            select(audit.AuditLog)
            .where(audit.AuditLog.entity.in_(("item", "product_component", "routing_line")))
            .where(
                (audit.AuditLog.entity_id == item_id)
                | (audit.AuditLog.summary.like(f"item#{item_id} %"))
            )
            .order_by(audit.AuditLog.id.desc())
            .limit(100)
        )
    )


def open_order_usage(db: Session, item_id: int) -> list[str]:
    """진행 중 발주서에서 이 품목을 쓰는지 (J46 영향 경고)."""
    from app.domain.sales.service import open_orders_using  # 영업 → 기준정보 의존 방향 유지

    return open_orders_using(db, item_id)


# ================================================================ 구성품 (v1.4 3.3)

_COMP_COPY = ("seq", "child_item_id", "qty", "supply", "packing", "input_process_code", "note")


def components(db: Session, item_id: int) -> list[ProductComponent]:
    return list(
        db.scalars(
            select(ProductComponent)
            .where(ProductComponent.parent_item_id == item_id)
            .order_by(ProductComponent.seq, ProductComponent.id)
        )
    )


def default_supply(child: Item, parent: Item | None = None) -> str:
    """부속품·구매 속지는 구매. 만드는 속지는 판에서 (12/26): 상위 제품과 같은 판이면 같은 판,
    다른 판이면 별도 생산. 판을 아직 모르면 같은 판."""
    if child.category == "A" or child.procurement == "buy":
        return "buy"
    if parent is not None and parent.base_layout_id and child.base_layout_id:
        lay = parent.plate
        same = child.base_layout_id == parent.base_layout_id or (
            lay is not None and any(ll.item_id == child.id for ll in lay.lines)
        )
        return "same_sheet" if same else "make"
    return "same_sheet"


# 구성품을 넣을 수 있는 결합 공정 (12/28): 제품 공정에 접착·조립이 둘 다 있으면 고른다
INPUT_PROCESSES = ("OP07", "OP10")


def input_process_choices(db: Session, parent: Item) -> list[tuple[str, str]]:
    """공정 투입 구성품을 넣을 공정 후보: 제품 공정(판 + 품목) 중 접착·조립, 공정 순서대로."""
    out: list[tuple[str, str]] = []
    for ln in routing_lines(db, parent.id):
        if ln.process_code in INPUT_PROCESSES and ln.process_code not in dict(out):
            proc = db.get(Process, ln.process_code)
            out.append((ln.process_code, proc.name if proc else ln.process_code))
    return out


def _check_component(
    db: Session, parent: Item, values: dict[str, Any], comp_id: int | None
) -> Item:
    if parent.category not in rules.SPEC_CATEGORIES:
        raise BusinessError("구성품은 완제품·구성품에만 넣을 수 있어요.")
    child = _get(db, Item, values["child_item_id"], "구성품")
    if child.id == parent.id:
        raise BusinessError("자기 자신을 구성품으로 넣을 수 없어요.")
    if child.category not in rules.COMPONENT_CATEGORIES:
        raise BusinessError(
            f"구성품은 구성품(속지·인서트)이나 부속품(패드 등)만 넣을 수 있어요: {child.code}",
            "원지·원단은 기준 원지·원단 칸에, 잉크·접착제는 공정 원료비로 계산해요.",
        )
    if not child.is_active:
        raise BusinessError(f"사용하지 않는 품목이에요: {child.code}")
    if db.scalar(
        select(ProductComponent.id).where(ProductComponent.parent_item_id == child.id).limit(1)
    ) or db.scalar(
        select(ProductComponent.id).where(ProductComponent.child_item_id == parent.id).limit(1)
    ):
        raise BusinessError("구성품은 한 단계만 둘 수 있어요 (구성품의 구성품은 안 돼요).")
    if Decimal(values["qty"]) <= 0:
        raise BusinessError("개수는 0보다 커야 해요.")
    supply = values.get("supply") or default_supply(child, parent)
    if supply not in rules.COMPONENT_SUPPLY:
        raise BusinessError(f"알 수 없는 조달 방법이에요: {supply}")
    if child.category == "A" and supply != "buy":
        raise BusinessError("부속품은 구매로만 조달해요.")
    values["supply"] = supply
    packing = values.get("packing") or "input"
    if packing not in rules.COMPONENT_PACKING:
        raise BusinessError(f"알 수 없는 포장 방식이에요: {packing}")
    values["packing"] = packing
    if packing == "separate":
        values["input_process_code"] = None  # 별도 포장은 공정에 넣지 않는다
    elif not values.get("input_process_code") and (steps := routing_lines(db, parent.id)):
        values["input_process_code"] = steps[-1].process_code  # 비우면 마지막 공정에 넣는다
    code = values.get("input_process_code")
    if packing == "input" and not code:
        raise BusinessError(
            "공정 투입이면 결합 공정을 골라 주세요.",
            "공정에 넣지 않으면 포장 방식을 별도 포장으로.",
        )
    if code and db.get(Process, code) is None:
        raise BusinessError("결합 공정을 찾을 수 없어요.")
    steps_now = {ln.process_code for ln in routing_lines(db, parent.id)}
    was = db.get(ProductComponent, comp_id) if comp_id else None
    changed = code != (was.input_process_code if was else None)  # 지난 값은 그대로 둔다
    # 조립은 조립 투입 구성품이 있으면 공정에 붙는다 (사양에서 만들기): 접착·조립은 늘 된다
    if code and changed and steps_now and code not in steps_now and code not in INPUT_PROCESSES:
        raise BusinessError(
            f"{parent.name}의 공정에 없는 공정이에요: {code}",
            "제품 공정의 접착·조립 중에서 골라요.",
        )
    dup = select(ProductComponent.id).where(
        ProductComponent.parent_item_id == parent.id,
        ProductComponent.child_item_id == child.id,
    )
    if comp_id:
        dup = dup.where(ProductComponent.id != comp_id)
    if db.scalar(dup):
        raise BusinessError(f"{child.code}은(는) 이미 구성품에 있어요. 개수를 고쳐 주세요.")
    return child


def check_component(
    db: Session, parent: Item, values: dict[str, Any], comp_id: int | None = None
) -> Item:
    """구성품 값 검사 (변경 요청 때 미리, 12/18). 조달 기본값을 values에 채운다."""
    return _check_component(db, parent, values, comp_id)


def component_values(comp: ProductComponent) -> dict[str, Any]:
    return {k: getattr(comp, k) for k in _COMP_COPY}


def add_component(db: Session, parent: Item, values: dict[str, Any]) -> ProductComponent:
    values = dict(values)
    child = _check_component(db, parent, values, None)
    if values.get("seq") in (None, ""):
        last = db.scalar(
            select(func.max(ProductComponent.seq)).where(
                ProductComponent.parent_item_id == parent.id
            )
        )
        values["seq"] = (last or 0) + 10
    comp = ProductComponent(parent_item_id=parent.id, **values)
    db.add(comp)
    db.flush()
    _recalc_shared_plate(db, parent, comp.child_item_id)
    audit.record(
        db,
        "create",
        "product_component",
        comp.id,
        after=snapshot(comp),
        summary=f"item#{parent.id} {parent.code} + {child.code}",
    )
    return comp


def quick_accessory(
    db: Session,
    name: str,
    sub_category: str,
    unit_price: Decimal | None = None,
    partner_id: int | None = None,
) -> Item:
    """견적에서 구매 부속품(스티커 등)을 이름·분류·단가만으로 바로 등록한다 (12/24 D).
    단가를 넣으면 그 구매처의 단가(EA)로 남겨 구성비·발주 단가가 된다."""
    if not name.strip():
        raise BusinessError("부속품 이름을 넣어 주세요.")
    if unit_price is not None and unit_price < 0:
        raise BusinessError("단가는 0 이상으로 넣어 주세요.")
    partner = None
    if unit_price:
        if partner_id is None:
            raise BusinessError("단가를 넣으면 구매처도 골라 주세요.")
        partner = _get(db, Partner, partner_id, "구매처")
        if partner.kind not in rules.SUPPLIER_KINDS:
            raise BusinessError(f"{partner.name}은(는) 공급 거래처가 아니에요.")
    item = create_item(db, "A", {"name": name.strip(), "sub_category": sub_category})
    if partner is not None and unit_price:
        price = MaterialPrice(
            item_id=item.id,
            partner_id=partner.id,
            price_unit=item.base_unit,
            unit_price=unit_price,
            valid_from=clock.today(),
        )
        db.add(price)
        db.flush()
        audit.record(
            db,
            "create",
            "material_price",
            price.id,
            after=snapshot(price),
            summary=f"{item.code} {partner.name} {unit_price:,.0f}원",
        )
    return item


def process_names(db: Session) -> dict[str, str]:
    """공정 코드 → 이름."""
    return {c: n for c, n in db.execute(select(Process.code, Process.name))}


def separate_components(db: Session, item_id: int) -> list[ProductComponent]:
    """별도 포장 구성품·부속품: 공정에 넣지 않고 따로 포장해 완제품 출하 때 같이 보낸다."""
    return [c for c in components(db, item_id) if c.packing == "separate"]


def update_component(
    db: Session, comp: ProductComponent, values: dict[str, Any]
) -> ProductComponent:
    parent = _get(db, Item, comp.parent_item_id, "상위 품목")
    merged = {k: getattr(comp, k) for k in _COMP_COPY} | values
    _check_component(db, parent, merged, comp.id)
    before = snapshot(comp)
    old_child = comp.child_item_id
    for k in _COMP_COPY:
        setattr(comp, k, merged[k])
    db.flush()
    for child_id in {old_child, comp.child_item_id}:
        _recalc_shared_plate(db, parent, child_id)
    audit.record(
        db,
        "update",
        "product_component",
        comp.id,
        before=before,
        after=snapshot(comp),
        summary=f"item#{parent.id} {parent.code}",
    )
    return comp


def delete_component(db: Session, comp: ProductComponent) -> None:
    audit.record(
        db,
        "delete",
        "product_component",
        comp.id,
        before=snapshot(comp),
        summary=f"item#{comp.parent_item_id} 구성품 삭제",
    )
    parent, child_id = db.get(Item, comp.parent_item_id), comp.child_item_id
    db.delete(comp)
    db.flush()
    if parent is not None:
        _recalc_shared_plate(db, parent, child_id)


def _recalc_shared_plate(db: Session, parent: Item, child_id: int) -> None:
    """같은 판에 앉은 구성품을 넣고 빼면 그 판의 배부 비율이 바뀐다 (부속품 배부 0, 12/28)."""
    lay = parent.plate
    if lay is not None and any(ll.item_id == child_id for ll in lay.lines):
        recalc_layout(db, lay)


# ================================================================ 라우팅

_ROUTING_COPY = (
    "seq",
    "process_code",
    "process_detail_id",
    "is_outsourced",
    "partner_id",
    "asset_id",
    "loss_rate",
    "lead_time_days",
    "note",
)


def _check_routing(
    db: Session, owner: Item | Layout, values: dict[str, Any], line_id: int | None
) -> None:
    """공정 줄 검사. owner = 제품(분할 뒤 공정) 또는 판(분할 전 공정, 12/24)."""
    if isinstance(owner, Item) and owner.category not in ("F", "I"):
        raise BusinessError("공정은 완제품·구성품에만 만들 수 있어요.")
    proc = _get(db, Process, values["process_code"], "공정")
    if proc.code == rules.PACK_PROCESS:  # 12/23
        raise BusinessError(
            "포장은 공정으로 넣지 않아요.",
            "마지막 공정(탈지·접착·조립) 실적에서 포장 정보를 넣어요.",
        )
    if proc.code == rules.PLATE_PROCESS:
        values["process_detail_id"] = None  # 판형은 고르지 않는다: Job을 만들 때 판에서 (12/31)
    detail_id = values.get("process_detail_id")
    if detail_id:
        detail = _get(db, ProcessDetail, detail_id, "세부 공정")
        if detail.process_code != proc.code:
            raise BusinessError(f"{detail.name}은(는) {proc.name} 공정의 세부 공정이 아니에요.")
    elif (default_id := default_detail_id(db, proc.code, owner.print_method)) is not None:
        # 비우면 기본 세부 공정 (12/18): 인쇄 = 인쇄 방식, 그 밖 = 「기본」
        values["process_detail_id"] = default_id
    elif proc.requires_detail:
        raise BusinessError(f"{proc.name} 공정은 세부 공정을 골라야 해요.")
    if values.get("is_outsourced"):
        if not proc.outsourcable:
            raise BusinessError(f"{proc.name} 공정은 외주로 할 수 없어요.")
        partner = db.get(Partner, values.get("partner_id")) if values.get("partner_id") else None
        if partner is None:
            raise BusinessError("외주 공정은 외주처를 골라야 해요.")
        if partner.kind not in ("outsource", "both"):
            raise BusinessError(f"{partner.name}은(는) 외주처로 등록되어 있지 않아요.")
    else:
        if not proc.inhouse_capable:
            raise BusinessError(f"{proc.name} 공정은 외주로만 할 수 있어요.")
        values["partner_id"] = None
    col = RoutingLine.item_id if isinstance(owner, Item) else RoutingLine.layout_id
    dup = select(RoutingLine.id).where(col == owner.id, RoutingLine.seq == values["seq"])
    if line_id:
        dup = dup.where(RoutingLine.id != line_id)
    if db.scalar(dup):
        raise BusinessError(f"순번 {values['seq']}이(가) 이미 있어요.")


def is_plate_step(db: Session, process_code: str) -> bool:
    """판의 공정(분할 전: 출력~탈지·싸바리)인지. 분할 뒤 공정(접착·조립)은 제품의 공정 (12/24)."""
    proc = db.get(Process, process_code)
    return proc is not None and not proc.after_split


def routing_owner(db: Session, item: Item, process_code: str) -> Item | Layout:
    """제품 화면에서 공정을 더할 때 그 줄의 주인: 분할 전이면 기준 판, 뒤면 제품."""
    if not is_plate_step(db, process_code):
        return item
    plate = attach_plate(db, item, {})
    if plate is None:
        raise BusinessError(f"{item.code}은(는) 판이 없어 분할 전 공정을 넣을 수 없어요.")
    return plate


def _line_owner(db: Session, line: RoutingLine) -> Item | Layout:
    if line.item_id is not None:
        return _get(db, Item, line.item_id, "품목")
    return _get(db, Layout, line.layout_id, "판")


def _line_items(db: Session, line: RoutingLine) -> list[Item]:
    """공정 줄이 바뀌면 다시 볼 제품: 제품 줄은 그 제품, 판 줄은 그 판을 기준 판으로 쓰는 제품."""
    if line.item_id is not None:
        return [_get(db, Item, line.item_id, "품목")]
    return plate_users(db, line.layout_id)


def line_of_item(item: Item, line: RoutingLine) -> bool:
    """제품 화면에서 고칠 수 있는 줄: 제품 줄이나 기준 판의 줄."""
    return line.item_id == item.id or (
        line.layout_id is not None and line.layout_id == item.base_layout_id
    )


def _owner_label(owner: Item | Layout) -> str:
    return f"item#{owner.id} {owner.code}" if isinstance(owner, Item) else f"판 {owner.code}"


def prepare_routing_line(db: Session, item: Item, values: dict[str, Any]) -> dict[str, Any]:
    """공정 추가 값 채우기·검사 (순번·기본 세부 공정). 변경 요청 때 미리 검사하려고 따로 둔다.
    분할 전 공정은 기준 판의 줄, 분할 뒤 공정은 제품의 줄이 된다 (12/24)."""
    owner = routing_owner(db, item, values["process_code"])
    check_routing_open(db, owner)
    if values.get("seq") in (None, ""):
        # 판 줄은 판 줄 뒤에, 제품 줄은 판·제품 줄 모두의 뒤에
        lines = (
            routing_lines(db, item.id)
            if isinstance(owner, Item)
            else (plate_routing_lines(db, owner.id))
        )
        values["seq"] = max((ln.seq for ln in lines), default=0) + 10
    if not values.get("process_detail_id"):  # 인쇄 = 인쇄 방식, 그 밖 = 「기본」
        values["process_detail_id"] = default_detail_id(
            db, values["process_code"], owner.print_method
        )
    _check_routing(db, owner, values, None)
    return values


def check_routing_update(db: Session, line: RoutingLine, values: dict[str, Any]) -> None:
    """공정 줄 변경 값 검사만 (변경 요청 때)."""
    owner = _line_owner(db, line)
    check_routing_open(db, owner)
    _check_routing(db, owner, {k: getattr(line, k) for k in _ROUTING_COPY} | values, line.id)


def add_routing_line(db: Session, item: Item, values: dict[str, Any]) -> RoutingLine:
    prepare_routing_line(db, item, values)  # 생산에 쓰인 판·품목이면 여기서 막는다
    owner = routing_owner(db, item, values["process_code"])
    line = RoutingLine(**_owner_key(owner), **values)
    db.add(line)
    db.flush()
    audit.record(
        db,
        "create",
        "routing_line",
        line.id,
        after=snapshot(line),
        summary=_owner_label(owner),
    )
    for it in _line_items(db, line):
        refresh_completeness(db, it)
    return line


PLATE_IN_PRODUCTION_HINT = (
    "이번 생산의 공정은 생산관리가 Job 화면에서 조정해요. "
    "다음 생산부터 바꾸려면 판 새 버전(리비전)을 만들어 고쳐 주세요."
)


def check_routing_open(db: Session, owner: Item | Layout) -> None:
    """생산에 쓰인 품목·판의 공정은 고치지 않는다 (12/26): 판 공정은 같은 판 제품이 함께 쓴다."""
    if isinstance(owner, Layout):
        if why := plate_routing_lock(db, owner.id):
            raise BusinessError(
                f"{PLATE_LOCK_LABEL[why]}이라 판 공정을 고칠 수 없어요: {owner.code}",
                PLATE_IN_PRODUCTION_HINT,
            )
    elif in_production(db, owner.id):
        raise BusinessError(
            f"생산에 쓰인 품목이라 공정을 고칠 수 없어요: {owner.code}", IN_PRODUCTION_HINT
        )


def _owner_key(owner: Item | Layout) -> dict[str, int]:
    return {"item_id": owner.id} if isinstance(owner, Item) else {"layout_id": owner.id}


def update_routing_line(db: Session, line: RoutingLine, values: dict[str, Any]) -> RoutingLine:
    owner = _line_owner(db, line)
    check_routing_open(db, owner)
    merged = {k: getattr(line, k) for k in _ROUTING_COPY} | values
    _check_routing(db, owner, merged, line.id)
    before = snapshot(line)
    for k in _ROUTING_COPY:
        setattr(line, k, merged[k])
    db.flush()
    db.expire(line, ["process", "detail", "partner"])
    audit.record(
        db,
        "update",
        "routing_line",
        line.id,
        before=before,
        after=snapshot(line),
        summary=_owner_label(owner),
    )
    for it in _line_items(db, line):
        refresh_completeness(db, it)
    return line


# 생산이 고칠 수 있는 칸 (변경 검토 3.4). 공정 추가·삭제는 영업이 (확정 뒤면 리비전 +1)
ROUTING_ADJUSTABLE = ("seq", "process_detail_id", "is_outsourced", "partner_id")


def routing_label(ln: RoutingLine) -> str:
    """알림·이력용: '20 OP03 후가공 은박 · 외주 ○○'."""
    out = f"{ln.seq} {ln.process_code} {ln.process.name}"
    if ln.detail:
        out += f" {ln.detail.name}"
    return out + (f" · 외주 {ln.partner.name}" if ln.is_outsourced and ln.partner else " · 사내")


def adjust_routing_line(db: Session, line: RoutingLine, values: dict[str, Any]) -> tuple[str, str]:
    """생산의 제품 공정 정보 조정. 고칠 수 있는 칸만 받는다. (전, 후) 표시를 돌려준다.
    다음 오더부터 적용된다 (이미 만든 Job·지난 견적은 그대로)."""
    extra = sorted(k for k in values if k not in ROUTING_ADJUSTABLE)
    if extra:
        raise BusinessError(
            "생산은 사내/외주·외주처·세부 공정·순서만 고칠 수 있어요.",
            "공정을 더하거나 빼려면 영업에 요청해 주세요 (확정 품목은 리비전).",
        )
    before = routing_label(line)
    update_routing_line(db, line, dict(values))
    db.refresh(line)
    return before, routing_label(line)


def delete_routing_line(db: Session, line: RoutingLine) -> None:
    owner = _line_owner(db, line)
    check_routing_open(db, owner)
    items = _line_items(db, line)
    audit.record(
        db,
        "delete",
        "routing_line",
        line.id,
        before=snapshot(line),
        summary=_owner_label(owner),
    )
    db.delete(line)
    db.flush()
    for it in items:
        refresh_completeness(db, it)


# ================================================================ 판형 (12/31)


def plate_detail(db: Session, press: str | None) -> ProcessDetail | None:
    """판형(dg·hl) → 출력(OP00) 세부 공정 (DG 대국전 / HL 하드롱)."""
    if not press:
        return None
    return db.scalar(
        select(ProcessDetail).where(
            ProcessDetail.process_code == rules.PLATE_PROCESS, ProcessDetail.code == press.upper()
        )
    )


def press_of(db: Session, spec: Any) -> str:
    """판형 (판·견적 안): 칼사이즈와 합지 원단의 골로 저절로 (calc/plate.py).
    칼사이즈가 없으면 시트 규격, 그것도 없으면 대국전."""
    liner = db.get(Item, spec.liner_item_id) if spec.liner_item_id else None
    return plate_calc.press_for(
        (getattr(spec, "blank_length", None), getattr(spec, "blank_width", None)),
        (spec.sheet_length, spec.sheet_width),
        liner_flute=liner.flute if liner else None,
        uv=spec.print_method == "uv",
    )


# ================================================================ 공정 단가 (12/31)


@dataclass(frozen=True)
class RateContext:
    """공정 단가의 조건을 고르는 사양."""

    press: str = plate_calc.DG  # 인쇄 판형
    die_press: str = plate_calc.DG  # 톰슨 판형 (dg·hl·out)
    material: str = "paper"  # paper 원지만 / board 원단 있음
    flute: str | None = None
    ply: str | None = None  # single 편면 / double 양면
    up: int = 1  # 시트에 앉힌 조 합
    printed: bool = False  # 앞면에 원색 인쇄
    back_printed: bool = False  # 뒷면에 원색 인쇄
    mama: bool = False  # 원지 + 뒤 원지 (원단 없음)


def rate_context(db: Session, spec: Any, *, press: str | None = None, up: int = 1) -> RateContext:
    """판(견적 안)의 사양 → 단가 조건. press = 배정한 인쇄기 등으로 이미 정한 인쇄 판형."""
    items = [db.get(Item, i) for i in (spec.liner_item_id, spec.sheet_item_id) if i]
    board = next((it for it in items if it is not None and it.category == "S"), None)
    mix = db.get(CodeValue, ("mix", board.mix)) if board is not None and board.mix else None
    # 지종배합 겹 수: K.K 2겹 = 편면, K.K.K 3겹 = 양면
    double = sheet_fit.is_double_wall(mix.name if mix else None)
    back_method = getattr(spec, "back_method", None) or spec.print_method
    return RateContext(
        press=press or press_of(db, spec),
        die_press=plate_calc.die_press(
            (spec.blank_length, spec.blank_width), (spec.sheet_length, spec.sheet_width)
        ),
        material="board" if board is not None else "paper",
        flute=board.flute if board is not None else None,
        ply=("double" if double else "single") if board is not None else None,
        up=up or 1,
        printed=spec.print_method in rules.PRINTED and bool(spec.front_colors),
        back_printed=back_method in rules.PRINTED and bool(spec.back_colors),
        mama=board is None and getattr(spec, "back_item_id", None) is not None,
    )


def _conditions(r: ProcessRate, c: RateContext, *, on_back: bool, ply: str | None) -> int:
    """맞는 조건 수. 하나라도 어긋나면 -1. 비운 조건은 세지 않는다."""
    press = c.die_press if r.process_code == "OP05" else c.press
    material = "mama" if r.process_code == "OP04" and c.mama else c.material
    printed = c.back_printed if on_back else c.printed
    flutes = [f.strip() for f in (r.flutes or "").split(",")]
    checks = (
        (r.press, r.press == press),
        (r.material, r.material == material),
        (r.flutes, c.flute in flutes),
        (r.ply, r.ply == (ply or c.ply)),
        (r.up_from, (r.up_from or 0) <= c.up),
        (r.up_to, c.up <= (r.up_to or 0)),
        (r.printed, r.printed == printed),
    )
    used = [ok for want, ok in checks if want is not None and want != ""]
    return len(used) if all(used) else -1


def find_rate(
    db: Session,
    process_code: str,
    detail_id: int | None,
    partner_id: int | None,
    ctx: RateContext,
    on: date | None = None,
    *,
    on_back: bool = False,
    ply: str | None = None,
) -> ProcessRate | None:
    """그 업체(None = 사내)의 단가 줄 중 가장 잘 맞는 줄: 세부 공정 > 맞는 조건 수 > 최근 적용.
    on_back = 뒤 원지·뒷면에 하는 공정, ply = 편면·양면을 정해서 (양면합지 2차).
    업체를 섞어 찾지 않는다: 외주처 줄이 없을 때 사내 줄을 찾는 것은 부르는 쪽이 정한다."""
    day = on or clock.today()
    detail_id = detail_id or marked_default_detail_id(db, process_code)
    best: tuple[tuple[bool, int, date, int], ProcessRate] | None = None
    for r in db.scalars(
        select(ProcessRate).where(
            ProcessRate.process_code == process_code,
            ProcessRate.partner_id.is_(None)
            if partner_id is None
            else ProcessRate.partner_id == partner_id,
            ProcessRate.is_active.is_(True),
        )
    ):
        if r.process_detail_id not in (None, detail_id) or (r.valid_from and r.valid_from > day):
            continue
        n = _conditions(r, ctx, on_back=on_back, ply=ply)
        rank = (r.process_detail_id is not None, n, r.valid_from or date.min, r.id)
        if n >= 0 and (best is None or rank > best[0]):
            best = (rank, r)
    return best[1] if best else None


def rate_basis(unit: str) -> process_price.Basis:
    if unit not in process_price.UNIT_BASIS:
        raise BusinessError(f"공정 단가에 쓸 수 없는 과금 단위예요: {unit}")
    return process_price.UNIT_BASIS[unit]


def calc_rate(rate: ProcessRate, price: Decimal | None = None) -> process_price.Rate:
    """단가표 한 줄 → 계산에 쓰는 형태. price = 담당자가 넣은 단가. 외주·원가·견적이 함께 쓴다."""
    return process_price.Rate(
        basis=rate_basis(rate.unit_code),
        unit_price=rate.unit_price,
        base_fee=rate.base_fee,
        min_charge=rate.min_charge,
        min_unit=rate.min_unit,
        setup_fee=rate.setup_fee,
        spot_fee=rate.spot_fee,
        special_fee=rate.special_fee,
        tiers=tuple(process_price.Tier(t.start, t.unit_price, t.min_unit) for t in rate.tiers),
        tier_basis=rate.tier_basis,  # type: ignore[arg-type]
        tier_linear=rate.tier_linear,
        equiv_colors=rate.equiv_colors,
        fixed_price=price,
        per_face=rate.process_code == routing_calc.PRINT
        and (rate.unit_code in ("SHTE", "REAMC") or bool(rate.spot_fee)),
        spot_only_min=process_price.parse_spot_only(rate.spot_only_min),
    )


def check_shift_times(values: dict[str, Any]) -> dict[str, Any]:
    """공정 근무조 시작 (작업계획, 12/16): '9' · '9:00' · '0900' → '09:00'. 비우면 기본 설정."""
    out = dict(values)
    for key, label in (("day_start", "주간 시작"), ("night_start", "야간 시작")):
        if key not in out:
            continue
        try:
            out[key] = rules.hhmm(out[key])
        except ValueError:
            raise BusinessError(f"{label}은 09:00처럼 넣어 주세요.") from None
    hours = out.get("shift_hours")
    if hours is not None and not 1 <= int(hours) <= 24:
        raise BusinessError("근무 시간은 1~24시간으로 넣어 주세요.")
    return out


def check_process_material(
    db: Session, values: dict[str, Any], obj: ProcessMaterial | None = None
) -> dict[str, Any]:
    """공정 소모 자재 저장 전 검사 (12/16). 출력은 판형(대국전·하드롱)마다 판재가 달라
    세부 공정을 꼭 고른다 (비우면 두 판형 모두에 들어간다)."""
    v = (
        {k: getattr(obj, k) for k in ("process_code", "process_detail_id", "item_id")}
        if obj
        else {}
    )
    v |= values
    qty = v.get("qty_per_unit", obj.qty_per_unit if obj else None)
    if qty is None or Decimal(qty) <= 0:
        raise BusinessError("단위당 수량은 0보다 커야 해요.")
    if v.get("process_code") == rules.PLATE_PROCESS and v.get("process_detail_id") is None:
        raise BusinessError(
            "출력은 판형(세부 공정)을 골라 주세요.",
            "대국전과 하드롱마다 쓰는 판재를 넣어요.",
        )
    if v.get("process_detail_id") is not None:
        d = db.get(ProcessDetail, v["process_detail_id"])
        if d is None or d.process_code != v.get("process_code"):
            raise BusinessError("세부 공정이 이 공정의 것이 아니에요.")
    dup = db.scalar(
        select(ProcessMaterial).where(
            ProcessMaterial.process_code == v.get("process_code"),
            ProcessMaterial.process_detail_id.is_(None)
            if v.get("process_detail_id") is None
            else ProcessMaterial.process_detail_id == v["process_detail_id"],
            ProcessMaterial.item_id == v.get("item_id"),
            ProcessMaterial.id != (obj.id if obj else -1),
        )
    )
    if dup is not None:
        raise BusinessError(
            "같은 공정·세부 공정에 이미 등록한 자재예요.",
            None if dup.is_active else "사용 안 함으로 꺼 둔 행이 있어요. 그 행을 다시 켜 주세요.",
        )
    return values


def check_process_rate(
    db: Session, values: dict[str, Any], obj: ProcessRate | None = None
) -> dict[str, Any]:
    """공정 단가 저장 전 (12/17): 사내 출력은 판형(대국전·하드롱)을 꼭 고른다 (12/31).
    세부 공정을 비우면 사내 인쇄는 오프셋 (사내 인쇄기).
    외주 인쇄는 비우면 오프셋·플렉소 공통 단가."""
    proc = values.get("process_code", obj.process_code if obj else None)
    detail = values.get("process_detail_id", obj.process_detail_id if obj else None)
    partner = values.get("partner_id", obj.partner_id if obj else None)
    unit = values.get("unit_code", obj.unit_code if obj else None)
    if unit is not None and unit not in process_price.UNIT_BASIS:
        raise BusinessError(
            "공정 단가에 쓸 수 없는 과금 단위예요.",
            "매, 판, 개(EA), 매×도수, ㎡ 중에서 골라 주세요.",
        )
    lo = values.get("up_from", obj.up_from if obj else None)
    hi = values.get("up_to", obj.up_to if obj else None)
    if lo is not None and hi is not None and lo > hi:
        raise BusinessError("조 수 범위를 확인해 주세요 (부터가 까지보다 커요).")
    if text := values.get("spot_only_min"):
        parts = [p.strip() for p in str(text).split(",") if p.strip()]
        if not all(re.fullmatch(r"\d+\s*:\s*\d+", p) for p in parts):
            raise BusinessError(
                "별색 단독 최소는 별색 수:금액으로 넣어 주세요.", "예: 3:250000, 4:400000"
            )
        values["spot_only_min"] = ",".join(re.sub(r"\s", "", p) for p in parts)
    if proc == rules.PLATE_PROCESS and not detail and partner is None:
        raise BusinessError("출력 단가는 판형(세부 공정: 대국전·하드롱)을 골라 주세요.")
    elif proc == routing_calc.PRINT and not detail and partner is None:
        values["process_detail_id"] = default_detail_id(db, proc, "offset")
    return values


def codes(db: Session, kind: str) -> dict[str, str]:
    """코드표 (사용 중, 순서대로) 코드 → 이름."""
    rows = db.scalars(
        select(CodeValue)
        .where(CodeValue.type == kind, CodeValue.is_active.is_(True))
        .order_by(CodeValue.sort_order, CodeValue.code)
    )
    return {c.code: c.name for c in rows}


def processes(db: Session) -> list[Process]:
    """사용 중인 공정, 순서대로."""
    return list(
        db.scalars(select(Process).where(Process.is_active.is_(True)).order_by(Process.sort_order))
    )


def details(db: Session) -> list[ProcessDetail]:
    """사용 중인 세부 공정, 공정·순서대로."""
    return list(
        db.scalars(
            select(ProcessDetail)
            .where(ProcessDetail.is_active.is_(True))
            .order_by(ProcessDetail.process_code, ProcessDetail.sort_order)
        )
    )


@dataclass(frozen=True)
class Part:
    """견적에서 고르는 부속품과 처음 기준·단가. 단가가 없으면 None."""

    id: int
    name: str
    group: str  # 분류 이름
    basis: str
    price: Decimal | None


def parts(db: Session) -> list[Part]:
    """견적에서 고르는 부속품(A): 기준·단가는 자재 구매 단가의 최근 것 (분류 순서대로)."""
    groups = codes(db, "a_category")
    names = list(groups.values())
    prices: dict[int, MaterialPrice] = {}
    for r in db.scalars(
        select(MaterialPrice)
        .join(Item, Item.id == MaterialPrice.item_id)
        .where(Item.category == "A", MaterialPrice.is_active.is_(True))
        .order_by(MaterialPrice.valid_from.desc().nulls_last(), MaterialPrice.id.desc())
    ):
        prices.setdefault(r.item_id, r)
    out = []
    for it in db.scalars(select(Item).where(Item.category == "A", Item.is_active.is_(True))):
        r = prices.get(it.id)
        out.append(
            Part(
                it.id,
                it.name,
                groups.get(it.sub_category or "", "기타"),
                (r.basis if r else None) or "ea",
                r.unit_price if r else None,
            )
        )
    return sorted(out, key=lambda x: (names.index(x.group) if x.group in names else 99, x.name))


def default_detail_id(
    db: Session, process_code: str, print_method: str | None = None
) -> int | None:
    """공정을 만들 때 세부 공정 기본값: 출력은 비움 (판형은 Job을 만들 때 판에서, 12/31),
    인쇄는 품목의 인쇄 방식 (오프셋·플렉소, 12/17), 그 밖은 세부 공정 화면의 「기본」 (12/18)."""
    if process_code == routing_calc.PRINT:
        code = routing_calc.PRINT_DETAIL.get(print_method or "")
        return _detail_id(db, process_code, code) if code else None
    if process_code == rules.PLATE_PROCESS:
        return None
    return marked_default_detail_id(db, process_code)


def marked_default_detail_id(db: Session, process_code: str) -> int | None:
    """세부 공정 화면에서 「기본」으로 표시한 세부 공정 (12/18, 예: 접착 → 단면접착)."""
    return db.scalar(
        select(ProcessDetail.id).where(
            ProcessDetail.process_code == process_code,
            ProcessDetail.is_default.is_(True),
            ProcessDetail.is_active.is_(True),
        )
    )


def check_process_detail(
    db: Session, values: dict[str, Any], obj: ProcessDetail | None = None
) -> dict[str, Any]:
    """세부 공정 저장 전 (12/18): 「기본」은 공정마다 하나.
    새로 켜면 같은 공정의 다른 기본은 끈다."""
    if values.get("is_default"):
        proc = values.get("process_code", obj.process_code if obj else None)
        for d in db.scalars(
            select(ProcessDetail).where(
                ProcessDetail.process_code == proc,
                ProcessDetail.is_default.is_(True),
                ProcessDetail.id != (obj.id if obj else -1),
            )
        ):
            d.is_default = False
    return values


def _detail_id(db: Session, process_code: str, code: str) -> int | None:
    return db.scalar(
        select(ProcessDetail.id).where(
            ProcessDetail.process_code == process_code, ProcessDetail.code == code
        )
    )


def sync_print_detail(db: Session, item: Item) -> None:
    """인쇄 방식이 바뀌면 라우팅 인쇄 줄의 세부 공정도 바꾼다 (12/17). 무지면 그대로 둔다."""
    detail_id = default_detail_id(db, routing_calc.PRINT, item.print_method)
    if detail_id is None:
        return
    for ln in plate_routing_lines(db, item.base_layout_id):
        if ln.process_code == routing_calc.PRINT and ln.process_detail_id != detail_id:
            ln.process_detail_id = detail_id


def plate_materials(db: Session, detail_id: int | None) -> list[ProcessMaterial]:
    """판 1장당 판재: 그 판형에 지정한 판재 + 세부 공정 없이 공통으로 지정한 판재."""
    q = select(ProcessMaterial).where(
        ProcessMaterial.process_code == rules.PLATE_PROCESS, ProcessMaterial.is_active.is_(True)
    )
    cond = ProcessMaterial.process_detail_id.is_(None)
    if detail_id is not None:
        cond = cond | (ProcessMaterial.process_detail_id == detail_id)
    return list(db.scalars(q.where(cond).order_by(ProcessMaterial.id)))


def item_price(db: Session, item_id: int) -> Decimal | None:
    """자재(부자재) 지금 구매 단가: 발주와 같은 규칙, 가장 최근 적용. 없으면 None."""
    return db.scalar(
        select(MaterialPrice.unit_price)
        .where(MaterialPrice.item_id == item_id, MaterialPrice.is_active.is_(True))
        .order_by(MaterialPrice.valid_from.desc().nulls_last(), MaterialPrice.id.desc())
        .limit(1)
    )


@dataclass(frozen=True)
class PlatePrice:
    """판 1장 = 판재 단가(사용 판재, 없으면 판 단가) + 출력비 (가이드 2.1, 12/31)."""

    material: Decimal
    output: Decimal
    gap: str | None = None  # 사용 판재는 있는데 단가가 없어 판 단가로 계산함

    @property
    def total(self) -> Decimal:
        return self.material + self.output


def plate_price(db: Session, press: str) -> PlatePrice:
    detail = plate_detail(db, press)
    rate = db.scalars(
        select(ProcessRate)
        .where(
            ProcessRate.process_code == rules.PLATE_PROCESS,
            ProcessRate.partner_id.is_(None),
            ProcessRate.is_active.is_(True),
            ProcessRate.process_detail_id.is_(None)
            | (ProcessRate.process_detail_id == (detail.id if detail else -1)),
        )
        .order_by(ProcessRate.process_detail_id.nulls_last(), ProcessRate.id)
    ).first()
    base = output = Decimal(0)
    if rate is not None:
        output = rate.unit_price
        if rate.material_basis == "plate":
            base = rate.material_price or Decimal(0)
    used = plate_materials(db, detail.id if detail else None)
    if not used:  # 판재를 정하지 않은 것은 정상: 판 단가로
        return PlatePrice(base, output)
    total = Decimal(0)
    for pm in used:
        price = item_price(db, pm.item_id)
        if not price:
            item = _get(db, Item, pm.item_id, "판재")
            return PlatePrice(
                base,
                output,
                f"{rules.PRESS[press]} 판재 {item.name}의 단가가 없어 판 단가"
                f"({base:,.0f}원)로 계산했어요 (단가 대장에서 판재 단가를 넣어 주세요).",
            )
        total += price * pm.qty_per_unit
    return PlatePrice(total, output)


def template_for(
    db: Session, production_type: str | None, sabari: bool = False
) -> RoutingTemplate | None:
    """원지·원단 조합 + 싸바리 여부의 표준 라우팅 (routing_template.production_type 키)."""
    key = rules.routing_key(production_type, sabari)
    if key is None:
        return None
    return db.scalar(
        select(RoutingTemplate).where(
            RoutingTemplate.production_type == key,
            RoutingTemplate.is_active.is_(True),
        )
    )


def suggest_routing(db: Session, item: Item) -> list[routing_calc.Step]:
    """사양(원지·원단·싸바리·인쇄·코팅·후가공·구성품)에서 라우팅 안 (v1.4 3.3).
    무지면 출력·인쇄가 빠진다 (변경 검토 2.2)."""
    if item.category not in rules.SPEC_CATEGORIES:
        raise BusinessError("공정은 완제품·구성품에만 만들 수 있어요.")
    if rules.is_bought(item.category, snapshot(item)):
        raise BusinessError("구매해서 파는 품목은 공정이 없어요.")
    if not item.production_type:
        raise BusinessError("원지·원단 조합을 먼저 넣어 주세요.")
    tpl = template_for(db, item.production_type, item.sabari)
    if tpl is None:
        tags = " ".join(item_tags(item))
        raise BusinessError(
            f"{tags} 품목의 표준 공정 순서가 없어요.",
            "기준정보 → 표준 공정 순서에서 원지·원단 조합을 지정해 주세요.",
        )
    after_split = set(db.scalars(select(Process.code).where(Process.after_split.is_(True))))
    is_component = item.category == "I" or bool(
        db.scalar(
            select(ProductComponent.id).where(ProductComponent.child_item_id == item.id).limit(1)
        )
    )
    assembly = any(c.input_process_code == routing_calc.ASSEMBLY for c in components(db, item.id))
    return routing_calc.suggest(
        parse_steps(tpl.steps),
        routing_calc.parse_outsourced(tpl.outsourced_steps),
        print_method=item.print_method,
        coatings=routing_calc.split_codes(item.coating),
        finishes=routing_calc.split_codes(item.finishes),
        assembly=assembly,
        component=is_component,
        after_split=after_split,
    )


def _rate_partner(db: Session, process_code: str, detail_id: int | None) -> int | None:
    rows = db.scalars(
        select(ProcessRate).where(
            ProcessRate.process_code == process_code,
            ProcessRate.partner_id.is_not(None),
            ProcessRate.is_active.is_(True),
        )
    ).all()
    exact = [r for r in rows if r.process_detail_id == detail_id]
    pick = (exact or [r for r in rows if r.process_detail_id is None] or [None])[0]
    return pick.partner_id if pick else None


def generate_routing(
    db: Session, item: Item, *, replace: bool = False, plate_part: bool = True
) -> list[RoutingLine]:
    """사양에서 라우팅을 만든다. 기존 줄이 있으면 replace=True일 때만 지우고 새로 만든다.
    만든 뒤에는 사용자가 고칠 수 있고, 고친 내용은 그 품목의 라우팅으로 남는다.

    분할 전 공정은 기준 판의 줄 (같은 판의 제품이 함께 쓴다), 분할 뒤 공정은 제품의 줄 (12/24).
    plate_part=False면 제품 줄만 만든다 (같은 판의 다른 제품이 판 공정을 이미 만들었을 때).
    판 공정이 잠긴 판(생산에 쓰임, 설정에 따라 목형 발주)이면 제품 줄만 만든다 (12/26)."""
    steps = suggest_routing(db, item)
    plate = attach_plate(db, item, {})
    if plate is None:
        raise BusinessError(f"{item.code}은(는) 판이 없어 공정을 만들 수 없어요.")
    check_routing_open(db, item)
    if plate_part and plate_routing_lock(db, plate.id):
        plate_part = False
    existing = item_routing_lines(db, item.id) + (
        plate_routing_lines(db, plate.id) if plate_part else []
    )
    if existing and not replace:
        raise BusinessError(
            "이미 공정 줄이 있어요.", "다시 만들면 지금 줄을 지우고 사양 기준으로 새로 만들어요."
        )
    for ln in existing:
        db.delete(ln)
    db.flush()
    details = {(d.process_code, d.code): d.id for d in db.scalars(select(ProcessDetail))}
    partners = {p.code: p.id for p in db.scalars(select(Partner))}
    lines = []
    for i, st in enumerate(steps, start=1):
        on_plate = is_plate_step(db, st.process_code)
        if on_plate and not plate_part:
            continue
        detail_id = details.get((st.process_code, st.detail)) if st.detail else None
        if detail_id is None:  # 인쇄는 인쇄 방식 (12/17), 출력은 비움 (판형, 12/31)
            detail_id = default_detail_id(db, st.process_code, item.print_method)
        partner_id = None
        if st.outsourced:  # 템플릿 외주처 → 공정단가표에 외주 단가가 있는 곳. 없으면 미완 표시
            partner_id = (partners.get(st.partner) if st.partner else None) or _rate_partner(
                db, st.process_code, detail_id
            )
        ln = RoutingLine(
            **({"layout_id": plate.id} if on_plate else {"item_id": item.id}),
            seq=i * 10,
            process_code=st.process_code,
            process_detail_id=detail_id,
            is_outsourced=st.outsourced,
            partner_id=partner_id,
        )
        db.add(ln)
        lines.append(ln)
    db.flush()
    audit.record(
        db,
        "generate",
        "routing_line",
        None,
        summary=f"item#{item.id} {item.code} ← 사양 ({len(lines)}줄)",
    )
    for it in {item, *plate_users(db, plate.id)} if plate_part else {item}:
        refresh_completeness(db, it)
    return lines


def clear_routing(db: Session, item: Item, *, plate: bool = True) -> None:
    """라우팅 줄을 모두 지운다 (데모·이관처럼 라우팅을 직접 넣을 때, 기본 라우팅 대신).
    plate=False면 제품 줄(분할 뒤)만."""
    lines = routing_lines(db, item.id) if plate else item_routing_lines(db, item.id)
    for ln in lines:
        db.delete(ln)
    db.flush()


def ensure_default_routing(db: Session, item: Item) -> list[RoutingLine]:
    """라우팅이 없는 완제품·구성품은 사양으로 기본 라우팅을 만든다 (12/15).
    판 공정이든 제품 공정이든 줄이 있으면 그대로 (사용자가 고친 라우팅을 덮지 않는다).
    사양이 모자라면 넘어간다 (미완)."""
    if item.category not in rules.SPEC_CATEGORIES or item.plate is None:
        return []
    if routing_lines(db, item.id):
        return []
    db.flush()
    try:
        return generate_routing(db, item)
    except BusinessError:
        return []


def parse_steps(steps: str) -> list[str]:
    """'00>01>02' 또는 'OP00>OP01' → ['OP00','OP01',...]."""
    out = []
    for s in steps.replace(" ", "").split(">"):
        if not s:
            continue
        out.append(s if s.upper().startswith("OP") else f"OP{s.zfill(2)}")
    return [s.upper() for s in out]


def routing_lines(db: Session, item_id: int) -> list[RoutingLine]:
    """제품의 공정 = 기준 판의 공정(분할 전) + 제품의 공정(분할 뒤) (12/24)."""
    item = db.get(Item, item_id)
    plate = plate_routing_lines(db, item.base_layout_id) if item and item.base_layout_id else []
    return plate + item_routing_lines(db, item_id)


def item_routing_lines(db: Session, item_id: int) -> list[RoutingLine]:
    """제품 자신의 공정 줄 (분할 뒤: 접착·조립)."""
    return list(
        db.scalars(
            select(RoutingLine).where(RoutingLine.item_id == item_id).order_by(RoutingLine.seq)
        )
    )


def plate_routing_lines(db: Session, layout_id: int | None) -> list[RoutingLine]:
    """판의 공정 줄 (분할 전: 출력~탈지·싸바리). 같은 판의 제품은 같은 공정."""
    if layout_id is None:
        return []
    return list(
        db.scalars(
            select(RoutingLine).where(RoutingLine.layout_id == layout_id).order_by(RoutingLine.seq)
        )
    )


def job_routing_lines(db: Session, layout_id: int | None, item_id: int) -> list[RoutingLine]:
    """발주서·Job에서 그 판으로 만들 때의 공정: 그 판의 공정 + 제품의 공정."""
    return plate_routing_lines(db, layout_id) + item_routing_lines(db, item_id)


def finishing_summary(lines: Iterable[RoutingLine]) -> str:
    """코팅·후가공 요약 (설계서 3.4): '무광 / 실크 → 은박'."""
    coat = [ln.detail.name for ln in lines if ln.process_code == "OP02" and ln.detail]
    fin = [ln.detail.name for ln in lines if ln.process_code == "OP03" and ln.detail]
    parts = [" → ".join(coat), " → ".join(fin)]
    return " / ".join(p for p in parts if p)


# ================================================================ 판 구성

# 판 사양 칸 (판을 복사하거나 새 버전을 만들 때 그대로 가져간다). 확정 칸은 가져가지 않는다
PLATE_SPEC = (
    "sheet_item_id",
    "liner_item_id",
    "sheet_length",
    "sheet_width",
    "liner_length",
    "liner_width",
    "production_type",
    "sabari",
    "print_method",
    "front_colors",
    "front_spot",
    "back_colors",
    "back_spot",
    "coating",
    "finishes",
    "resin_plate_supply",
    "blank_length",
    "blank_width",
)
PLATE_CONFIRMS = (
    "print_confirmed_at",
    "print_confirmed_by",
    "print_requested",
    "print_confirm_reason",
    "blank_confirmed_at",
    "blank_confirmed_by",
)
LAYOUT_FIELDS = ("name", *PLATE_SPEC, "note")


# ------------------------------------------------------------ 판 사양 (12/24 판 먼저 구조)


def needs_plate(category: str, values: dict[str, Any]) -> bool:
    """판(판 사양)이 있는 품목: 완제품·구성품 중 생산하는 것. 구매 제품·구매 속지는 없다."""
    if category not in rules.SPEC_CATEGORIES or rules.is_bought(category, values):
        return False
    return not (category == "I" and values.get("procurement") == "buy")


def plate_users(db: Session, layout_id: int | None) -> list[Item]:
    """이 판을 기준 판으로 쓰는 제품 (판 사양을 함께 쓴다)."""
    if layout_id is None:
        return []
    return list(db.scalars(select(Item).where(Item.base_layout_id == layout_id).order_by(Item.id)))


def copy_plate_spec(db: Session, src: Layout, dst: Layout, *, confirms: bool = False) -> None:
    """판 사양과 판 공정 줄을 복사한다 (합판 만들기·견적 사양 변경·새 버전)."""
    for k in PLATE_SPEC + (PLATE_CONFIRMS if confirms else ()):
        setattr(dst, k, getattr(src, k))
    for ln in plate_routing_lines(db, dst.id):
        db.delete(ln)
    db.flush()
    for ln in plate_routing_lines(db, src.id):
        db.add(RoutingLine(layout_id=dst.id, **{k: getattr(ln, k) for k in _ROUTING_COPY}))
    db.flush()
    copy_notes(db, src, dst)


# ------------------------------------------------------------ 공정 비고 (12/26)


def _note_owner(owner: Item | Layout) -> Any:
    return (
        ProcessNote.item_id == owner.id
        if isinstance(owner, Item)
        else (ProcessNote.layout_id == owner.id)
    )


def process_notes(db: Session, owner: Item | Layout) -> list[ProcessNote]:
    """판·제품의 공정 비고 (공정 순서). 기본 비고는 판·품목의 비고 칸(note)."""
    return list(
        db.scalars(
            select(ProcessNote)
            .join(Process, Process.code == ProcessNote.process_code)
            .where(_note_owner(owner))
            .order_by(Process.sort_order, Process.code)
        )
    )


def save_notes(
    db: Session, owner: Item | Layout, base: str | None, rows: Iterable[tuple[str, str]]
) -> None:
    """비고 탭 저장 (12/26): 기본 비고 + 공정 비고 줄 전체를 바꾼다. 글이 빈 줄은 지운다.
    같은 공정을 두 번 고르면 한 줄로 합친다. 생산에 쓰인 판·제품도 고칠 수 있다 (사양이 아님)."""
    merged: dict[str, list[str]] = {}
    for code, text in rows:
        code, text = (code or "").strip(), (text or "").strip()
        if not code or not text:
            continue
        if db.get(Process, code) is None:
            raise BusinessError(f"없는 공정이에요: {code}")
        merged.setdefault(code, []).append(text)
    before = {n.process_code: n.text for n in process_notes(db, owner)}
    before_base = owner.note
    owner.note = (base or "").strip() or None
    after = {k: "\n".join(v) for k, v in merged.items()}
    for n in process_notes(db, owner):
        if n.process_code in after:
            n.text = after.pop(n.process_code)
        else:
            db.delete(n)
    key = {"item_id": owner.id} if isinstance(owner, Item) else {"layout_id": owner.id}
    for code, text in after.items():
        db.add(ProcessNote(process_code=code, text=text, **key))
    db.flush()
    now = {n.process_code: n.text for n in process_notes(db, owner)}
    if now != before or owner.note != before_base:
        audit.record(  # 품목·판 변경 이력에 보이게 (동작 = 비고 수정)
            db,
            "note",
            "item" if isinstance(owner, Item) else "layout",
            owner.id,
            before={"note": before_base, **before},
            after={"note": owner.note, **now},
            summary=f"{owner.code} 비고",
        )


def copy_notes(db: Session, src: Item | Layout, dst: Item | Layout) -> None:
    """공정 비고 복사 (리비전·판 새 버전·품목 복사). 기본 비고는 note 칸이라 함께 복사된다."""
    key = {"item_id": dst.id} if isinstance(dst, Item) else {"layout_id": dst.id}
    for n in db.scalars(select(ProcessNote).where(_note_owner(dst))):
        db.delete(n)
    db.flush()
    for n in process_notes(db, src):
        db.add(ProcessNote(process_code=n.process_code, text=n.text, **key))
    db.flush()


def same_plate_spec(db: Session, a: Layout | None, b: Layout | None) -> bool:
    """두 판의 판 사양·판 공정이 같은지 (견적품을 기존 제품 그대로 붙일 때 판도 그대로 쓸지)."""
    if a is None or b is None:
        return a is b
    if any(getattr(a, k) != getattr(b, k) for k in PLATE_SPEC):
        return False

    def steps(lay: Layout) -> list[tuple[Any, ...]]:
        lines = plate_routing_lines(db, lay.id)
        return [tuple(getattr(ln, k) for k in _ROUTING_COPY) for ln in lines]

    return steps(a) == steps(b)


def new_plate(
    db: Session,
    item: Item,
    *,
    quote: tuple[int | None, str] | None = None,
    copy_from: Layout | None = None,
) -> Layout:
    """제품의 독판(조 1, 작성)을 만들고 기준 판으로 정한다. quote = (견적 id, 견적번호): 견적 판
    (임시 코드, 목형실 확정 때 정식 코드). copy_from = 판 사양·판 공정을 복사할 판."""
    cust = _customer(db, item.customer_id)
    if quote is not None:
        code, serial = quote_layout_code(db, quote[1]), 0
        extra: dict[str, Any] = {"quote_id": quote[0], "code_pending": True}
    else:
        code, serial = numbering.allocate(db, "layout", customer=cust.code, ver=1)
        extra = {}
    lay = Layout(
        code=code,
        name=default_layout_name([item.name]),
        customer_id=cust.id,
        serial=serial or 0,
        layout_version=1,
        status="draft",
        **extra,
    )
    db.add(lay)
    db.flush()
    if copy_from is not None:
        copy_plate_spec(db, copy_from, lay)
    lay.lines.append(LayoutLine(item_id=item.id, up=1, seq=10))
    item.base_layout_id = lay.id
    db.flush()
    recalc_layout(db, lay)
    audit.record(
        db, "create", "layout", lay.id, after=snapshot(lay), summary=f"{code} ({item.code})"
    )
    return lay


def copy_plate_to_quote(db: Session, src: Layout, quote: tuple[int, str]) -> Layout:
    """판을 견적 판으로 복사한다 (견적 ②의 「이 견적에서 새 판」, 12/25): 판 사양·판 공정·앉은
    제품·조·부속품을 그대로, 인쇄 확정은 이어받고 칼사이즈 확정은 목형과 1:1이라 새로.
    제품의 기준 판은 바꾸지 않는다 (견적 판은 그 견적에서만 쓴다)."""
    if src.status == "stopped":
        raise BusinessError(f"{src.code}은(는) 중지된 판이에요.")
    lay = Layout(
        code=quote_layout_code(db, quote[1]),
        name=src.name,
        customer_id=src.customer_id,
        serial=0,
        layout_version=1,
        status="draft",
        quote_id=quote[0],
        code_pending=True,
    )
    db.add(lay)
    db.flush()
    copy_plate_spec(db, src, lay)
    for k in PRINT_CONFIRMS:
        setattr(lay, k, getattr(src, k))
    for ll in sorted(src.lines, key=lambda x: x.seq):
        lay.lines.append(
            LayoutLine(item_id=ll.item_id, up=ll.up, seq=ll.seq, is_accessory=ll.is_accessory)
        )
    db.flush()
    recalc_layout(db, lay)
    audit.record(
        db, "create", "layout", lay.id, after=snapshot(lay), summary=f"{lay.code} ({src.code} 복사)"
    )
    return lay


def _layout_picks(lay: Layout) -> dict[str, Any]:
    """판의 원지·원단을 품목 양식의 고르기 칸으로 (원지 / 원단, 규격)."""
    sheet = lay.sheet_item_id
    is_board = lay.liner_item_id is None and lay.production_type == "board"
    paper_id = None if is_board else sheet
    board_id = sheet if is_board else lay.liner_item_id
    out: dict[str, Any] = {"paper_item_id": paper_id, "board_item_id": board_id}
    if paper_id:
        out |= {"paper_length": lay.sheet_length, "paper_width": lay.sheet_width}
        out |= {"board_length": lay.liner_length, "board_width": lay.liner_width}
    else:
        out |= {"board_length": lay.sheet_length, "board_width": lay.sheet_width}
    return out


def _adopt_layout_code(db: Session, code: str, customer: Customer) -> tuple[int, int]:
    """미리 매긴 판 코드를 받아들인다 (이관 데이터): 형식·고객 자리 확인, 일련 올려 두기."""
    fmt = numbering.get_format(db, "layout")
    try:
        parts = numbering.parse(fmt, code)
    except numbering.NumberingError as e:
        raise BusinessError(str(e)) from e
    if parts.get("customer") != customer.code:
        raise BusinessError(f"판 코드의 고객 자리({parts.get('customer')})가 고객과 달라요: {code}")
    if db.scalar(select(Layout.id).where(Layout.code == code)):
        raise BusinessError(f"이미 있는 판 코드예요: {code}")
    serial = int(parts["seq"])
    numbering.ensure_at_least(db, "layout", serial, customer=customer.code)
    return serial, int(parts.get("ver") or 1)


def save_plate(
    db: Session, values: dict[str, Any], *, lay: Layout | None = None, code: str | None = None
) -> Layout:
    """판 대장 엑셀 (12/25 판 대장 4단계): 판을 만들거나(lay 없음) 고친다. 값은 품목 양식의 판 칸
    이름(원지·원단 고르기와 규격 포함) + 고객·판 이름·비고. 고칠 때 빈 칸은 그대로.
    code를 주면 그 코드로 만든다 (미리 매긴 이관 코드). 제품은 제품 시트의 판 코드로 앉힌다."""
    values = dict(values)
    customer_id = values.pop("customer_id", None)
    name = values.pop("name", None)
    note = values.pop("note", None)
    picks = {
        k: values.pop(k) for k in ("paper_item_id", "board_item_id", *SIZE_PICKS) if k in values
    }
    if lay is not None:
        _editable(lay)
        if customer_id and customer_id != lay.customer_id:
            raise BusinessError(f"{lay.code}의 고객은 바꿀 수 없어요.")
        if picks:
            picks = _layout_picks(lay) | {k: v for k, v in picks.items() if v is not None}
    elif not (picks.get("paper_item_id") or picks.get("board_item_id")):
        raise BusinessError("원지나 원단을 넣어 주세요.")
    if picks:
        _apply_materials(db, "F", picks)
    spec = {k: v for k, v in (values | picks).items() if k in PLATE_FIELDS}
    check_size_pair(spec.get("sheet_length"), spec.get("sheet_width"), "원지·원단")
    if lay is None:
        if not spec.get("sheet_length"):
            raise BusinessError("원지·원단 규격(장·폭)을 넣어 주세요.")
        cust = _customer(db, customer_id)
        ver = 1
        if code:
            serial, ver = _adopt_layout_code(db, code, cust)
        else:
            code, serial = numbering.allocate(db, "layout", customer=cust.code, ver=1)
        lay = Layout(
            code=code,
            name=(name or "").strip() or code,
            customer_id=cust.id,
            serial=serial,
            layout_version=ver,
            status="draft",
            note=note,
        )
        db.add(lay)
        db.flush()
        before = None
    else:
        keep_layout_origin(lay)
        before = snapshot(lay)
        if name:
            lay.name = name
        if note is not None:
            lay.note = note
    for k, v in spec.items():
        setattr(lay, plate_attr(k), v)
    for ll in lay.lines:  # 원지·원단을 바꾸면 앉은 제품과 맞아야 한다
        _check_line_material(lay, ll.item)
    db.flush()
    recalc_layout(db, lay)
    audit.record(
        db,
        "create" if before is None else "update",
        "layout",
        lay.id,
        before=before,
        after=snapshot(lay),
        summary=f"{lay.code} (엑셀)",
    )
    return lay


def attach_plate(
    db: Session,
    item: Item,
    values: dict[str, Any],
    *,
    quote: tuple[int | None, str] | None = None,
    copy_from: Layout | None = None,
) -> Layout | None:
    """판 사양 값을 기준 판에 넣는다. 판이 없는 생산 제품이면 독판을 만든다.
    판이 없는 품목(구매 등)의 판 사양 값은 쓰지 않는다. 기준 판을 돌려준다."""
    if not needs_plate(item.category, snapshot(item)):
        return item.plate
    lay = item.plate or new_plate(db, item, quote=quote, copy_from=copy_from)
    for k, v in values.items():
        setattr(lay, plate_attr(k), v)
    db.flush()
    if values:
        recalc_layout(db, lay)  # 시트·칼사이즈 면적, 사용률 (12/28)
    return lay


# 판 사양 중 값 칸 (확정 기록은 빼고): 기존 판에 앉힐 때 제품 값으로 쓴다
_PLATE_VALUE_FIELDS = tuple(
    f
    for f in PLATE_FIELDS
    if f not in ("blank_confirmed_at", "blank_confirmed_by", "print_confirmed_at",
                 "print_confirmed_by", "print_requested", "print_confirm_reason")
)  # fmt: skip


def plate_spec_values(lay: Layout) -> dict[str, Any]:
    """판의 판 사양 값 (품목 쪽 칸 이름)."""
    return {f: getattr(lay, plate_attr(f)) for f in _PLATE_VALUE_FIELDS}


def seat_on_plate(db: Session, item: Item, lay: Layout, up: int = 1) -> None:
    """제품을 그 판에 앉히고 기준 판으로 정한다 (판 대장의 판, 12/24). 같은 고객의 판만,
    잠긴(목형 발주한) 판은 새 버전으로. 이미 앉아 있으면 기준 판만 바꾼다."""
    check_not_in_production(db, item)
    if lay.customer_id != item.customer_id:
        raise BusinessError(f"{lay.code}은(는) 다른 고객의 판이에요.")
    if lay.status == "stopped":
        raise BusinessError(f"{lay.code}은(는) 중지된 판이에요.")
    if not needs_plate(item.category, snapshot(item)):
        raise BusinessError("구매 품목은 판에 앉히지 않아요.")
    if up < 1:
        raise BusinessError("조는 1 이상이어야 해요.")
    if item.base_layout_id is None:  # 새 제품: 판 사양(유형·원지)을 그 판에서 읽게 먼저
        item.base_layout_id = lay.id
        db.flush()
    if not any(ll.item_id == item.id for ll in lay.lines):
        add_layout_line(db, lay, item.id, up)
    set_base_plate(db, item, lay)
    audit.record(db, "seat", "item", item.id, summary=f"{item.code} → 판 {lay.code} {up}조")


def set_base_plate(db: Session, item: Item, lay: Layout) -> None:
    """기준 판을 바꾼다. 예전 판이 이 제품만 쓰던 작성 중 독판이고 쓰는 곳이 없으면 중지한다."""
    old = item.plate
    if old is not None and old.id == lay.id:
        return
    item.base_layout_id = lay.id
    db.flush()
    if old is not None and _spare_plate(db, old, lay.quote_id):
        old.status = "stopped"
        audit.record(db, "stop", "layout", old.id, summary=f"{old.code} ({item.code} 판 옮김)")


# 판을 쓰는 곳 (sales·production이 등록): 발주서 라인·견적 줄·Job이 이 판을 쓰면 True.
# 세 번째 인자 = 빼고 볼 견적 id (그 견적의 ② 판 구성을 다시 짜는 중이면 그 견적 줄은 안 센다)
PLATE_USED_CHECKS: list[Callable[[Session, Layout, int | None], bool]] = []


def plate_used(db: Session, lay: Layout, quote_id: int | None = None) -> bool:
    """견적 줄(quote_id 견적은 빼고)·발주서 라인·Job이 이 판을 쓰는지."""
    return any(check(db, lay, quote_id) for check in PLATE_USED_CHECKS)


def _spare_plate(db: Session, lay: Layout, quote_id: int | None = None) -> bool:
    """버려도 되는 판: 작성 중, 기준 판으로 쓰는 제품 없음, 목형·판 연결 없음, 쓰는 곳 없음."""
    if lay.status != "draft" or plate_users(db, lay.id):
        return False
    if db.scalar(select(LayoutTool.id).where(LayoutTool.layout_id == lay.id).limit(1)):
        return False
    return not plate_used(db, lay, quote_id)


def _check_sheet_item(db: Session, item_id: Any, what: str) -> None:
    if item_id:
        it = _get(db, Item, item_id, what)
        if it.category not in ("P", "S"):
            raise BusinessError(f"{what}은(는) 원지·원단만 고를 수 있어요: {it.code}")


def _check_layout_liner(values: dict[str, Any]) -> None:
    """합지 원단이 있으면 그 규격도 있어야 한다 (원지와 달라도 된다, 12/20). 없으면 비운다."""
    if not values.get("liner_item_id"):
        values["liner_length"] = values["liner_width"] = None
    elif not values.get("liner_length") or not values.get("liner_width"):
        raise BusinessError(
            "합지 원단의 장·폭을 넣어 주세요.", "품목의 원단 규격이나 판 구성에 넣어요."
        )


def create_layout(db: Session, values: dict[str, Any]) -> Layout:
    cust = _customer(db, values.pop("customer_id", None))
    _check_sheet_item(db, values.get("sheet_item_id"), "시트 자재")
    _check_sheet_item(db, values.get("liner_item_id"), "합지 원단")
    if not values.get("sheet_length") or not values.get("sheet_width"):
        raise BusinessError("시트 장·폭을 넣어 주세요.")
    _check_layout_liner(values)
    pending = values.pop("pending_code", None)
    if pending:
        # 견적 판 구성 (12/15, 3.9 R2): 임시 코드, 목형실이 확정할 때 정식 코드
        code, serial = pending, 0
        values["code_pending"] = True
    else:
        code, serial = numbering.allocate(db, "layout", customer=cust.code, ver=1)
    lay = Layout(code=code, customer_id=cust.id, serial=serial, layout_version=1, **values)
    db.add(lay)
    db.flush()
    audit.record(db, "create", "layout", lay.id, after=snapshot(lay), summary=code)
    return lay


def quote_layout_code(db: Session, quote_code: str) -> str:
    """견적 판 구성 임시 코드: 견적번호-Ln (12/15). 정식 코드는 목형실 확정 때."""
    used = db.scalars(select(Layout.code).where(Layout.code.like(f"{quote_code}-L%"))).all()
    nums = [int(c.rsplit("-L", 1)[1]) for c in used if c.rsplit("-L", 1)[1].isdigit()]
    return f"{quote_code}-L{max(nums, default=0) + 1}"


# ------------------------------------------------------------ 판 구성: 품목 먼저 고르기 (12/14)


def material_key(item: Item) -> tuple[int | None, int | None]:
    """기준 시트 자재·합지 원단. 판 구성의 시트 자재와 맞아야 한다."""
    return item.base_sheet_item_id, item.base_liner_item_id


Process_ = tuple[tuple[str, str | None], ...]


def process_key(db: Session, item: Item) -> Process_ | None:
    """판 구성에서 비교할 공정 순서 (공정 코드, 세부 공정 코드): 처음부터 탈지까지 (12/14).
    라우팅이 있으면 라우팅, 없으면 사양에서 낸 안. 낼 수 없으면 None."""
    lines = routing_lines(db, item.id)
    if lines:
        steps = [(ln.process_code, ln.detail.code if ln.detail else None) for ln in lines]
    else:
        try:
            steps = [(st.process_code, st.detail) for st in suggest_routing(db, item)]
        except BusinessError:
            return None
    codes = [c for c, _ in steps]
    if rules.LAYOUT_SAME_UNTIL in codes:
        steps = steps[: codes.index(rules.LAYOUT_SAME_UNTIL) + 1]
    return tuple(steps)


def process_text(db: Session, key: Process_) -> str:
    names = {p.code: p.name for p in db.scalars(select(Process))}
    details = {(d.process_code, d.code): d.name for d in db.scalars(select(ProcessDetail))}
    return " → ".join(
        names.get(code, code) + (f" {details.get((code, det), det)}" if det else "")
        for code, det in key
    )


FitKey = tuple[str | None, int | None, int | None, Process_ | None, SheetSize, SheetSize]


_NO_FIT: FitKey = (None, None, None, None, NO_SIZE, NO_SIZE)


def fit_key(db: Session, item: Item) -> FitKey:
    """합판 가능 묶음 (12/14): 같은 생산 유형(원지만·원단만·원지+원단)·원지·원단·공정·규격."""
    return (
        item.production_type,
        *material_key(item),
        process_key(db, item),
        item.size,
        item.liner_size,
    )


def _fit_error(db: Session, ref: Item, item: Item) -> str | None:
    if item.production_type != ref.production_type:
        kinds = rules.PRODUCTION_TYPE
        return (
            f"{item.code}은(는) {kinds.get(item.production_type or '', '유형 미입력')}이라 "
            f"{kinds.get(ref.production_type or '', '')} 제품과 합판할 수 없어요."
        )
    if material_key(item) != material_key(ref):
        return f"{item.code}은(는) 원지·원단이 달라 합판할 수 없어요."
    for label, mine, theirs in (
        (item.size_label, item.size, ref.size),
        ("원단 규격", item.liner_size, ref.liner_size),
    ):
        if mine and theirs and mine != theirs:  # 한쪽이 비었으면 판 구성 시트에 맞춘다
            return (
                f"{item.code}은(는) {label}({mine.text})이 {theirs.text}과 달라 합판할 수 없어요."
            )
    if process_key(db, item) != process_key(db, ref):
        return f"{item.code}은(는) 공정이 달라 합판할 수 없어요."
    return None


def default_sheet_size(items: Iterable[Item]) -> tuple[SheetSize, SheetSize]:
    """판 구성의 (시트, 합지 원단) 규격 기본값: 앉힐 제품의 규격 (제품끼리는 같다, 12/20)."""
    items = list(items)
    return (
        next((it.size for it in items if it.size), NO_SIZE),
        next((it.liner_size for it in items if it.liner_size), NO_SIZE),
    )


@dataclass
class MaterialGroup:
    """한 고객의 합판할 수 있는 품목 묶음 (같은 생산 유형·원지·원단·공정)."""

    key: FitKey
    sheet: Item | None
    liner: Item | None
    items: list[Item]
    process: str = ""

    @property
    def sizes_text(self) -> str:
        return sizes_text(self.key[4], self.key[5])

    @property
    def ready(self) -> bool:
        return self.sheet is not None and self.key[0] is not None and self.key[3] is not None

    @property
    def dom_id(self) -> str:
        """화면에서 묶음을 가리키는 짧은 값 (요청이 바뀌어도 같다)."""
        return "g" + hashlib.sha1(repr(self.key).encode()).hexdigest()[:10]

    @property
    def type_label(self) -> str:
        return rules.PRODUCTION_TYPE.get(self.key[0] or "", "")

    @property
    def why_not(self) -> str:
        if self.sheet is None or self.key[0] is None:
            return "품목에 원지·원단을 넣어야 합판할 수 있어요"
        return "공정을 알 수 없어요. 품목 사양·공정을 확인해 주세요"


def layout_candidates(db: Session, customer_id: int) -> list[MaterialGroup]:
    """고객의 완제품·구성품(구매품 빼고)을 합판 가능 묶음으로. 고를 수 없는 품목은 맨 뒤."""
    items = db.scalars(
        select(Item)
        .where(
            Item.customer_id == customer_id,
            Item.category.in_(("F", "I")),
            Item.is_active.is_(True),
        )
        .order_by(Item.category, Item.code)
    ).all()
    groups: dict[FitKey, MaterialGroup] = {}
    for it in items:
        if rules.is_bought(it.category, snapshot(it)):
            continue
        key = fit_key(db, it) if it.base_sheet_item_id else _NO_FIT
        g = groups.get(key)
        if g is None:
            sheet = db.get(Item, key[1]) if key[1] else None
            liner = db.get(Item, key[2]) if key[2] else None
            g = groups[key] = MaterialGroup(
                key,
                sheet,
                liner,
                [],
                process_text(db, key[3]) if key[3] else "",
            )
        g.items.append(it)
    return sorted(
        groups.values(),
        key=lambda g: (not g.ready, g.key[0] or "", g.sheet.code if g.sheet else "", g.process),
    )


def _check_line_material(lay: Layout, item: Item) -> None:
    if lay.sheet_item_id is None or item.base_sheet_item_id is None:
        return
    if material_key(item) != (lay.sheet_item_id, lay.liner_item_id):
        raise BusinessError(
            f"{item.code}은(는) 원지·원단이 이 판 구성과 달라요.",
            "같은 원지·원단을 쓰는 제품끼리만 합판할 수 있어요.",
        )


def _same_sheet_children(db: Session, item_ids: Iterable[int]) -> set[int]:
    return {
        b.child_item_id for i in item_ids for b in components(db, i) if b.supply == "same_sheet"
    }


def _check_line_fit(db: Session, lay: Layout, item: Item) -> None:
    """품목을 더할 때: 시트 자재와 원지·원단, 그리고 생산 유형·공정(탈지까지)이 같아야 한다.
    같은 판 구성품도 같은 기준 (12/14)."""
    _check_line_material(lay, item)
    ref = lay.lines[0].item if lay.lines else None
    if ref is not None and (msg := _fit_error(db, ref, item)):
        raise BusinessError(msg, "같은 유형·원지·원단·공정인 제품끼리만 합판할 수 있어요.")


def default_layout_name(names: list[str]) -> str:
    """판 구성 이름을 비우면 '제품명-구성' (여러 개면 '첫 제품명 외 N개-구성', 12/15)."""
    more = len(names) - 1
    return f"{names[0]} 외 {more}개-구성" if more > 0 else f"{names[0]}-구성"


def create_layout_from_items(
    db: Session,
    customer_id: int,
    picks: list[tuple[int, int]],
    *,
    include_components: bool = True,
    name: str | None = None,
    sheet_length: int | None = None,
    sheet_width: int | None = None,
    liner_length: int | None = None,
    liner_width: int | None = None,
    note: str | None = None,
    accessory_ids: set[int] | None = None,
    quote: tuple[int, str] | None = None,
) -> Layout:
    """품목을 먼저 고르고 판 구성을 만든다 (12/14).

    같은 고객, 같은 생산 유형(원지만·원단만·원지+원단)·원지·원단·공정끼리만.
    고른 제품의 구성품(같은 판)은 기본으로 따라 들어온다. 시트 장·폭은 제품의 원지·원단 규격.
    accessory_ids = 부속품으로 표시한 품목 (배부 0, 몫은 본체로). quote = (견적 id, 견적번호):
    견적에서 만든 판 구성은 임시 코드로 두고 목형실 확정 때 정식 코드 (12/15, 3.9 R2).
    """
    accessory_ids = accessory_ids or set()
    if not picks:
        raise BusinessError("앉힐 품목을 골라 주세요.")
    chosen: list[tuple[Item, int]] = []
    for item_id, up in picks:
        it = _get(db, Item, item_id, "품목")
        if it.customer_id != customer_id:
            raise BusinessError(
                f"{it.code}은(는) 다른 고객의 품목이에요.", "같은 고객 제품끼리만 앉힐 수 있어요."
            )
        if not it.base_sheet_item_id:
            raise BusinessError(
                f"{it.code}에 원지·원단이 없어요.", "품목에 원지·원단을 먼저 넣어 주세요."
            )
        chosen.append((it, up))
    ids = {it.id for it, _ in chosen}
    child_ids = _same_sheet_children(db, ids)
    # 구성품·부속품은 제품 수에서 뺀다
    products = [it for it, _ in chosen if it.id not in child_ids | accessory_ids]
    if not products:
        raise BusinessError("구성품만 골랐어요. 제품을 골라 주세요.")
    ref = products[0]
    for it, _ in chosen:  # 구성품도 같은 유형·원지·원단·공정(탈지까지)
        if msg := _fit_error(db, ref, it):
            raise BusinessError(msg, "같은 유형·원지·원단·공정인 제품끼리만 합판할 수 있어요.")
    sheet_id, liner_id = material_key(ref)
    size, liner_size = default_sheet_size(it for it, _ in chosen)
    if sheet_length or sheet_width:
        size = SheetSize(sheet_length or size.length, sheet_width or size.width)
    if liner_length or liner_width:
        liner_size = SheetSize(liner_length or liner_size.length, liner_width or liner_size.width)
    if not size:
        raise BusinessError(
            f"{ref.code}의 {ref.size_label}이 없어요.",
            "품목에 규격을 넣거나 시트 장·폭을 직접 넣어 주세요.",
        )
    if liner_id and not liner_size:
        raise BusinessError(
            f"{ref.code}의 원단 규격이 없어요.",
            "품목에 원단 규격을 넣거나 합지 원단 장·폭을 직접 넣어 주세요.",
        )
    lay = create_layout(
        db,
        {
            "customer_id": customer_id,
            "name": (name or "").strip() or default_layout_name([p.name for p in products]),
            "sheet_item_id": sheet_id,
            "liner_item_id": liner_id,
            "sheet_length": size.length,
            "sheet_width": size.width,
            "liner_length": liner_size.length,
            "liner_width": liner_size.width,
            "note": note,
            **(
                {"quote_id": quote[0], "pending_code": quote_layout_code(db, quote[1])}
                if quote
                else {}
            ),
        },
    )
    # 판 사양·판 공정은 기준 제품의 판에서 (12/24). 시트 규격은 위에서 정한 값
    if ref.plate is not None:
        copy_plate_spec(db, ref.plate, lay)
        lay.sheet_length, lay.sheet_width = size.length, size.width
        lay.liner_length, lay.liner_width = liner_size.length, liner_size.width
        _carry_print_confirm(lay, ref.plate, [it.plate for it, _ in chosen])
    for it, up in chosen:
        ll = add_layout_line(db, lay, it.id, up, check_fit=False)  # 위에서 확인
        if it.id in accessory_ids:
            ll.is_accessory = True
        adopt_plate(db, it, lay)
    if accessory_ids:
        recalc_layout(db, lay)
    if include_components:
        for it, up in chosen:
            for b in components(db, it.id):
                child = b.child
                if (
                    b.supply != "same_sheet"
                    or child.id in ids
                    or child.category not in ("F", "I")
                    or not child.is_active
                    or _fit_error(db, ref, child)
                ):
                    continue  # 유형·원지·원단·공정이 다른 구성품은 판 구성 따로 (경고로 알린다)
                ids.add(child.id)
                add_layout_line(db, lay, child.id, max(1, math.ceil(up * b.qty)), check_fit=False)
                adopt_plate(db, child, lay)
    return lay


PRINT_CONFIRMS = ("print_confirmed_at", "print_confirmed_by", "print_requested")
PRINT_CONFIRMS += ("print_confirm_reason",)


def _carry_print_confirm(lay: Layout, ref: Layout, plates: list[Layout | None]) -> None:
    """새 판의 인쇄 사양 확정은 이어받는다: 앉힌 제품의 판이 모두 디자인부 확정이고 인쇄 사양
    (인쇄·도수·코팅·후가공)이 같으면. 칼사이즈 확정은 목형과 1:1이라 이어받지 않는다 (12/24)."""
    group = rules.CONFIRM_GROUPS["print"][2]
    for p in plates:
        if p is None or p.print_confirmed_at is None:
            return
        if any(getattr(p, plate_attr(f)) != getattr(ref, plate_attr(f)) for f in group):
            return
    for k in PRINT_CONFIRMS:
        setattr(lay, k, getattr(ref, k))


def adopt_plate(db: Session, item: Item, lay: Layout) -> None:
    """새로 만든 판에 앉힌 제품의 기준 판이 아직 혼자 쓰는 작성 중 독판이면 이 판으로 옮긴다
    (합판을 만들면 같은 판 제품이 판 사양을 함께 쓴다, 12/24). 확정했거나 다른 곳에서 쓰는
    판이면 기준 판은 그대로 둔다 (이 판은 따로 쓰는 판)."""
    old = item.plate
    if old is None or old.id == lay.id or old.status != "draft" or old.locked_at is not None:
        return
    # 같은 견적에서 다시 짜는 견적 판이면 합판이어도 옮긴다 (견적 ② 묶음 바꾸기)
    regroup = old.quote_id is not None and old.quote_id == lay.quote_id
    if not regroup and any(ln.item_id != item.id for ln in old.lines):
        return
    if plate_used(db, old, lay.quote_id):
        return
    set_base_plate(db, item, lay)


def check_layout_editable(lay: Layout) -> None:
    _editable(lay)


def _editable(lay: Layout) -> None:
    """작성·확정 상태는 고칠 수 있다. 목형을 발주해 잠겼거나 중지면 새 버전으로 (v1.4 3.5).
    생산에 쓰인 판도 새 버전으로 (12/25)."""
    db = object_session(lay)
    if db is not None and lay.id is not None and plate_in_production(db, lay.id):
        raise BusinessError(
            f"생산에 쓰인 판이라 고칠 수 없어요: {lay.code}", "새 버전을 만들어 고쳐 주세요."
        )
    if lay.status == "stopped":
        raise BusinessError("중지된 판 구성은 고칠 수 없어요.", "새 버전을 만들어 고쳐 주세요.")
    if lay.locked_at is not None:
        why = f" ({lay.locked_reason})" if lay.locked_reason else ""
        raise BusinessError(
            f"목형을 발주해 잠긴 판 구성이에요{why}.",
            "조·배치·시트를 바꾸려면 새 버전을 만들어 주세요 (목형 수정·폐기 비용이 생겨요).",
        )
    if lay.dieline_id is not None and db is not None:  # 같은 판배열의 판이 생산에 쓰였으면
        for other in dielines.layouts_of(db, lay.dieline):
            if other.id != lay.id and plate_in_production(db, other.id):
                raise BusinessError(
                    f"칼선 안을 함께 쓰는 판 {other.code}이(가) 생산에 쓰여 고칠 수 없어요.",
                    "새 버전을 만들어 고쳐 주세요 (칼선도 새 버전이 돼요).",
                )


def update_layout(db: Session, lay: Layout, values: dict[str, Any]) -> Layout:
    _editable(lay)
    keep_layout_origin(lay)
    _check_sheet_item(db, values.get("sheet_item_id"), "시트 자재")
    _check_sheet_item(db, values.get("liner_item_id"), "합지 원단")
    liner = {
        k: values.get(k, getattr(lay, k)) for k in ("liner_item_id", "liner_length", "liner_width")
    }
    _check_layout_liner(liner)
    values = values | liner
    before = snapshot(lay)
    for k, v in values.items():
        setattr(lay, k, v)
    for ln in lay.lines:  # 시트 자재를 바꾸면 품목의 원지·원단과 맞아야 한다
        _check_line_material(lay, ln.item)
    recalc_layout(db, lay)
    audit.record(
        db, "update", "layout", lay.id, before=before, after=snapshot(lay), summary=lay.code
    )
    _after_mold_edit(db, lay)
    return lay


def add_layout_line(
    db: Session, lay: Layout, item_id: int, up: int, *, check_fit: bool = True
) -> LayoutLine:
    _editable(lay)
    item = _get(db, Item, item_id, "품목")
    if item.category not in ("F", "I"):
        raise BusinessError("판 구성에는 완제품·구성품만 넣을 수 있어요.")
    if item.customer_id != lay.customer_id:
        raise BusinessError("판 구성의 품목은 모두 같은 고객의 품목이어야 해요 (미결 2).")
    if rules.is_bought(item.category, snapshot(item)):
        raise BusinessError(f"{item.code}은(는) 구매해서 파는 품목이라 판 구성이 없어요.")
    if up <= 0:
        raise BusinessError("조는 1 이상이어야 해요.")
    if any(ln.item_id == item.id for ln in lay.lines):
        raise BusinessError("이미 넣은 품목이에요. 조를 고쳐 주세요.")
    if check_fit:
        _check_line_fit(db, lay, item)
    else:
        _check_line_material(lay, item)
    if not lay.lines and _blank_spec(db, lay) and item.plate is not None and item.plate is not lay:
        # 빈 판에 처음 앉히는 제품: 판 사양·판 공정은 그 제품의 판에서 (시트 규격은 이 판 값)
        sizes = {k: getattr(lay, k) for k in SHEET_SIZE_FIELDS}
        copy_plate_spec(db, item.plate, lay)
        for k, v in sizes.items():
            setattr(lay, k, v if v else getattr(lay, k))
    seq = max((ln.seq for ln in lay.lines), default=0) + 10
    line = LayoutLine(item_id=item.id, up=up, seq=seq)
    lay.lines.append(line)
    recalc_layout(db, lay)
    return line


def _blank_spec(db: Session, lay: Layout) -> bool:
    """판 사양이 아직 비어 있다 (원지·원단 조합·인쇄 방식·판 공정이 없음)."""
    return (
        lay.production_type is None
        and lay.print_method is None
        and not plate_routing_lines(db, lay.id)
    )


def update_layout_line(db: Session, lay: Layout, line: LayoutLine, up: int) -> None:
    _editable(lay)
    if up <= 0:
        raise BusinessError("조는 1 이상이어야 해요.")
    keep_layout_origin(lay)
    line.up = up
    recalc_layout(db, lay)
    _after_mold_edit(db, lay)


def update_layout_blank(db: Session, lay: Layout, length: Any, width: Any) -> None:
    """목형실이 판의 칼사이즈를 고친다 (칼사이즈는 목형과 1:1, 판에 하나, 12/24).
    칼사이즈 확정은 풀리고(판 구성 확정 때 다시) 기준 판으로 쓰는 제품의 사양 차수가 오른다."""
    _editable(lay)
    values = {"blank_length": mm(length, "칼사이즈 장"), "blank_width": mm(width, "칼사이즈 폭")}
    if all(getattr(lay, k) == v for k, v in values.items()):
        return
    keep_layout_origin(lay)
    users = [(it, spec_snapshot(it)) for it in plate_users(db, lay.id)]
    for k, v in values.items():
        setattr(lay, k, v)
    lay.blank_confirmed_at = lay.blank_confirmed_by = None
    for it, before in users:
        record_spec(db, it, before, f"판 {lay.code}에서 목형실 수정", "design")
    recalc_layout(db, lay)
    audit.record(
        db,
        "blank_edit",
        "layout",
        lay.id,
        summary=f"{lay.code} 칼사이즈 {_mm_text(lay.blank_length)}×{_mm_text(lay.blank_width)}",
    )
    _after_mold_edit(db, lay)


def confirm_layout_blank(db: Session, lay: Layout, length: Any = None, width: Any = None) -> None:
    """판의 칼사이즈만 확정 (목형 의뢰 작업 화면, 12/24): 기준 판이 아닌 판(견적 판·새 버전)용.
    값을 바꾸면 먼저 고치고(사양 차수), 판 구성 확정 전이어도 칼사이즈는 확정해 둔다."""
    if length not in (None, "") or width not in (None, ""):
        update_layout_blank(db, lay, length or lay.blank_length, width or lay.blank_width)
    if not (lay.blank_length and lay.blank_width):
        raise BusinessError("칼사이즈 장·폭을 넣은 뒤 확정해 주세요.")
    lay.blank_confirmed_at = clock.now()
    lay.blank_confirmed_by = current_actor().user_id
    dielines.pull(db, lay)
    audit.record(
        db,
        "blank_confirm",
        "layout",
        lay.id,
        summary=f"{lay.code} 칼사이즈 확정 "
        f"{_mm_text(lay.blank_length)}×{_mm_text(lay.blank_width)}",
    )
    for ll in lay.lines:
        _spec_confirmed(db, ll.item)


def layout_state(lay: Layout) -> dict[str, Any]:
    """영업 확인용 비교 값: 시트 장·폭, 품목별 조·칼사이즈."""
    return {
        "sheet": [lay.sheet_length, lay.sheet_width],
        "liner": [lay.liner_length, lay.liner_width],
        "blank": blank_size_text(lay),
        "lines": {
            str(ll.item_id): {
                "name": ll.item.name,
                "up": ll.up,
            }
            for ll in lay.lines
        },
    }


def keep_layout_origin(lay: Layout) -> None:
    """목형실이 처음 고치기 전 값을 남긴다 (견적·의뢰에서 온 값)."""
    if lay.origin is None:
        lay.origin = layout_state(lay)


def layout_changes(lay: Layout) -> list[str]:
    """처음 값과 지금 값의 차이 (예: "시트 605×505 → 788×545", "속지: 조 4 → 1")."""
    if lay.origin is None:
        return []
    now = layout_state(lay)
    out: list[str] = []
    (ol, ow), (nl, nw) = lay.origin["sheet"], now["sheet"]
    if (ol, ow) != (nl, nw):
        out.append(f"시트 {ol}×{ow} → {nl}×{nw} mm")
    # 예전에 남긴 처음 값에는 원단 규격이 없다
    was_liner, liner = SheetSize(*lay.origin.get("liner", now["liner"])), lay.liner_size
    if was_liner != liner:
        out.append(f"합지 원단 {was_liner.text or '없음'} → {liner.text or '없음'} mm")
    was_blank = lay.origin.get("blank", now["blank"])
    if was_blank != now["blank"]:
        out.append(f"칼사이즈 {was_blank or '없음'} → {now['blank'] or '없음'} mm")
    for key, cur in now["lines"].items():
        was = lay.origin["lines"].get(key)
        if was is None:
            continue
        if was["up"] != cur["up"]:
            out.append(f"{cur['name']}: 조 {was['up']} → {cur['up']}")
    return out


# 영업에 알림 (sales가 등록): (db, 판 구성, 바뀐 내용)
LAYOUT_CHANGED_HOOKS: list[Callable[[Session, Layout, list[str]], None]] = []


def _refresh_changes(db: Session, lay: Layout) -> None:
    """확정 때(확정 뒤 고치면 그때도) 바뀐 내용을 남기고 영업에 알린다. 영업 확인은 다시."""
    changes = layout_changes(lay)
    if changes == (lay.changes or []):
        return
    lay.changes = changes or None
    lay.changes_ack_at = None
    lay.changes_ack_by = None
    if changes:
        audit.record(db, "changes", "layout", lay.id, summary=f"{lay.code}: " + ", ".join(changes))
        for hook in LAYOUT_CHANGED_HOOKS:
            hook(db, lay, changes)


def _after_mold_edit(db: Session, lay: Layout) -> None:
    if lay.status == "confirmed":
        _refresh_changes(db, lay)


def after_mold_edit(db: Session, lay: Layout) -> None:
    """목형실이 판 사양(원지·원단 규격)을 고친 뒤 (12/28): 확정 판이면 영업 확인 대상으로."""
    _after_mold_edit(db, lay)


def ack_layout_changes(db: Session, lay: Layout) -> None:
    """영업이 목형실 수정 내용을 확인했다."""
    if not lay.changes:
        raise BusinessError("확인할 변경 내용이 없어요.")
    lay.changes_ack_at = clock.now()
    lay.changes_ack_by = current_actor().user_id
    audit.record(db, "changes_ack", "layout", lay.id, summary=f"{lay.code} 영업 확인")


def remove_layout_line(db: Session, lay: Layout, line: LayoutLine) -> None:
    _editable(lay)
    lay.lines.remove(line)
    recalc_layout(db, lay)


def knife_area(obj: Item | Layout) -> Decimal | None:
    """칼사이즈 면적 (㎡) = 칼사이즈 장 × 폭. 없으면 None (사용률을 계산하지 않음)."""
    if not obj.blank_length or not obj.blank_width:
        return None
    return Decimal(obj.blank_length) * Decimal(obj.blank_width) / MM2_PER_M2


def _side_area(item: Item | None) -> Decimal | None:
    return layout_calc.side_area(item.length, item.width, item.height) if item else None


def layout_components(db: Session, item_ids: set[int]) -> set[int]:
    """같은 판의 부속품: 본체(상위 품목)가 같은 판에 있는 구성품 (배부 0, 변경 검토 2.6)."""
    if not item_ids:
        return set()
    rows = db.execute(
        select(ProductComponent.child_item_id).where(
            ProductComponent.parent_item_id.in_(item_ids),
            ProductComponent.child_item_id.in_(item_ids),
        )
    )
    return {r[0] for r in rows}


def recalc_layout(
    db: Session, lay: Layout, *, sync: bool = True
) -> layout_calc.LayoutResult | None:
    """유형(독판·합판)·사용률·배부 비율(조 수)·비교 비율(단 면적)을 정해 저장한다 (calc.layout).
    사용률 = 칼사이즈(목형, 판에 하나) 면적 ÷ 시트 면적 (12/24). 시트 규격이 없으면 비운다.
    sync: 판 구성을 칼선으로 올리고 같은 칼선의 다른 판에 내려준다 (12/29, dielines.pull)."""
    result = _recalc_layout(db, lay)
    if sync:
        dielines.pull(db, lay)
    return result


def _recalc_layout(db: Session, lay: Layout) -> layout_calc.LayoutResult | None:
    lay.layout_type = "mixed" if len(lay.lines) > 1 else "single"
    sized = bool(lay.sheet_length and lay.sheet_width)
    sheet_area = lay.size.area_m2 if sized else None
    if not lay.lines:
        lay.sheet_area = sheet_area
        lay.effective_area = lay.utilization = None
        lay.total_up = 0
        db.flush()
        return None
    items = {ln.item_id: db.get(Item, ln.item_id) for ln in lay.lines}
    comps = layout_components(db, set(items))
    result = layout_calc.analyze(
        lay.sheet_length or 1,  # 시트 규격이 없으면 1×1로 계산하고 면적은 비운다
        lay.sheet_width or 1,
        [
            layout_calc.LayoutLine(
                str(ln.item_id),
                ln.up,
                side_area=_side_area(items[ln.item_id]),
                component=ln.item_id in comps or ln.is_accessory,
            )
            for ln in lay.lines
        ],
    )
    blank = knife_area(lay)
    lay.sheet_area = sheet_area
    lay.effective_area = blank
    lay.utilization = (
        layout_calc.ratio(blank / sheet_area) if blank is not None and sheet_area else None
    )
    lay.total_up = result.total_up
    for ln, r in zip(lay.lines, result.lines, strict=True):
        ln.occupied_area = r.occupied_area
        ln.allocation_ratio = r.allocation_ratio
        ln.compare_ratio = r.compare_ratio
    db.flush()
    return result


def item_box_area(item: Item | None) -> Decimal | None:
    """박스 면적 (㎡, 12/28) = 단 면적 (장 + 폭) × 2 × 고. 고가 없는 패드·속지는 장 × 폭."""
    if item is None or not item.length or not item.width:
        return None
    side = _side_area(item)
    if side is not None:
        return side
    return Decimal(item.length) * Decimal(item.width) / MM2_PER_M2


@dataclass(frozen=True)
class BoxArea:
    """판의 박스 면적 (12/28): 칼사이즈 사용률과 함께 보이는 박스 기준 사용률."""

    area: Decimal | None  # Σ 박스 면적 × 조 (박스 규격이 없는 제품이 있으면 None)
    ratio: Decimal | None  # 박스 면적 ÷ 시트 면적
    lines: dict[int, Decimal | None]  # 줄 id → 박스 면적 × 조
    missing: list[str]  # 박스 규격이 없는 제품 이름


def layout_box_area(lay: Layout) -> BoxArea:
    lines: dict[int, Decimal | None] = {}
    missing: list[str] = []
    for ln in lay.lines:
        one = item_box_area(ln.item)
        lines[ln.id] = one * ln.up if one is not None else None
        if one is None:
            missing.append(ln.item.name)
    if not lay.lines or missing:
        return BoxArea(None, None, lines, missing)
    area = sum((a for a in lines.values() if a is not None), Decimal(0))
    sheet = lay.sheet_area
    ratio = layout_calc.ratio(area / sheet) if sheet else None
    return BoxArea(area.quantize(Decimal("0.0001")), ratio, lines, missing)


def layout_warnings(db: Session, lay: Layout) -> list[str]:
    """사용률 초과, 세트 조 비율이 구성품 개수와 다름 (설계서 6.2), 판 구성 기준이 다른 품목."""
    warns: list[str] = []
    if lay.utilization and lay.utilization > 1:
        warns.append("칼사이즈가 시트 면적보다 커요. 칼사이즈·시트 규격을 확인해 주세요.")
    liner_area = lay.liner_size.area_m2
    if liner_area and lay.effective_area and lay.effective_area > liner_area:
        warns.append("칼사이즈가 합지 원단 면적보다 커요. 원단 규격을 확인해 주세요.")
    by_item = {ln.item_id: ln for ln in lay.lines}
    ref = lay.lines[0].item if lay.lines else None
    for ln in lay.lines:
        if ref is not None and ln.item is not ref and (msg := _fit_error(db, ref, ln.item)):
            warns.append(msg)
        if (
            lay.sheet_item_id
            and ln.item.base_sheet_item_id
            and material_key(ln.item) != (lay.sheet_item_id, lay.liner_item_id)
        ):
            warns.append(f"{ln.item.code}의 원지·원단이 판 구성의 시트 자재와 달라요.")
        for label, mine, theirs in (
            (ln.item.size_label, ln.item.size, lay.size),
            ("원단 규격", ln.item.liner_size, lay.liner_size),
        ):
            if mine and mine != theirs:
                warns.append(
                    f"{ln.item.code}의 {label}({mine.text})이 판 구성({theirs.text or '없음'})과 "
                    "달라요. 발주·재고는 판 구성의 규격으로 잡아요."
                )
        for b in components(db, ln.item_id):
            comp = by_item.get(b.child_item_id)
            if comp is None and b.supply == "same_sheet" and b.child.category in ("F", "I"):
                if _fit_error(db, ln.item, b.child):
                    warns.append(
                        f"구성품 {b.child.code}은(는) 유형·원지·원단·공정(탈지까지)이 달라 "
                        "판 구성을 따로 만들어야 해요."
                    )
                else:
                    warns.append(f"구성품 {b.child.code}이(가) 이 판 구성에 없어요.")
            if comp is not None:
                msg = layout_calc.check_set_ratio(ln.up, comp.up, b.qty)
                if msg:
                    warns.append(f"{ln.item.code} ↔ {comp.item.code}: {msg}")
    return warns


# 영업이 등록: 목형실 판 구성 확정 → 발주서 라인 "납기 최종 확정 필요" 알림 (변경 검토 3.1)
LAYOUT_CONFIRMED_HOOKS: list[Callable[[Session, Layout], None]] = []
# 영업이 등록: 판 구성 확정을 막는 이유 (예: 발주 변경 처리 중, 변경 검토 3.6). 없으면 None
LAYOUT_CONFIRM_CHECKS: list[Callable[[Session, Layout], str | None]] = []


def confirm_layout(db: Session, lay: Layout, *, from_dieline: bool = False) -> None:
    """디자인부 확정 (v1.4 3.5). 확정된 판 구성만 생산 확정에 쓸 수 있다.
    판 확정 = 칼선 확정 (12/29): 칼선이 작성 중이면 칼선을 확정하고, 그 칼선의 작성 중인 판이
    모두 함께 확정된다 (from_dieline = 칼선 확정에서 부름)."""
    if lay.status != "draft":
        raise BusinessError("작성 상태에서만 확정할 수 있어요.")
    if not lay.lines:
        raise BusinessError("품목을 넣은 뒤 확정해 주세요.")
    for check in LAYOUT_CONFIRM_CHECKS:
        if why := check(db, lay):
            raise BusinessError(why)
    # 판 구성 확정 = 판의 칼사이즈도 확정 (칼사이즈는 목형과 1:1, 판에 하나, 12/24)
    if not all(getattr(lay, f) for f in rules.BLANK_FIELDS):
        raise BusinessError(
            "판의 칼사이즈 장·폭이 없어요.",
            "칼사이즈를 넣은 뒤 판 구성을 확정해 주세요. 확정하면 칼사이즈도 함께 확정돼요.",
        )
    if not lay.sheet_length or not lay.sheet_width:
        raise BusinessError("시트 장·폭을 넣은 뒤 판 구성을 확정해 주세요.")
    if not from_dieline:
        dl = dielines.pull(db, lay)
        if dl.status == "draft":
            dielines.confirm(db, dl)  # 이 판도 함께 확정된다
            return
    if lay.code_pending:  # 견적 판 구성: 목형실 확정 때 정식 코드 (3.9 R2)
        temp = lay.code
        lay.code, serial = numbering.allocate(db, "layout", customer=lay.customer.code, ver=1)
        lay.serial = serial or 0
        lay.code_pending = False
        audit.record(db, "code", "layout", lay.id, summary=f"{temp} → {lay.code}")
    lay.status = "confirmed"
    lay.confirmed_at = clock.now()
    lay.confirmed_by = current_actor().user_id
    audit.record(db, "confirm", "layout", lay.id, summary=lay.code)
    if lay.blank_confirmed_at is None:
        lay.blank_confirmed_at = clock.now()
        lay.blank_confirmed_by = current_actor().user_id
        audit.record(
            db,
            "blank_confirm",
            "layout",
            lay.id,
            summary=f"{lay.code} 칼사이즈 확정 {_mm_text(lay.blank_length)}×"
            f"{_mm_text(lay.blank_width)} (판 구성 확정)",
        )
        for it in plate_users(db, lay.id):
            _spec_confirmed(db, it)
    _refresh_changes(db, lay)
    db.flush()
    for hook in LAYOUT_CONFIRMED_HOOKS:
        hook(db, lay)


def lock_layout(db: Session, lay: Layout, reason: str) -> None:
    """목형 발주 → 잠금. 그 뒤 조·배치·시트 변경은 새 버전으로 (v1.4 3.2 잠금 시점)."""
    if lay.status != "confirmed":
        raise BusinessError("확정된 판 구성에서만 목형을 발주할 수 있어요.")
    if lay.locked_at is None:
        lay.locked_at = clock.now()
        lay.locked_reason = reason
        audit.record(db, "lock", "layout", lay.id, summary=f"{lay.code} {reason}")
        dl = dielines.pull(db, lay)  # 칼선과 같은 칼선의 판도 잠긴다
        audit.record(db, "lock", "dieline", dl.id, summary=f"{dl.code} {reason}")


def locked_layouts_of(db: Session, item_id: int) -> list[Layout]:
    """이 품목이 들어간, 목형 발주로 잠긴 판 구성 (구조·치수 변경 경고)."""
    return list(
        db.scalars(
            select(Layout)
            .join(LayoutLine, LayoutLine.layout_id == Layout.id)
            .where(
                LayoutLine.item_id == item_id,
                Layout.locked_at.is_not(None),
                Layout.status != "stopped",
            )
        ).unique()
    )


def stop_layout(db: Session, lay: Layout) -> None:
    lay.status = "stopped"
    audit.record(db, "stop", "layout", lay.id, summary=lay.code)


def new_layout_version(
    db: Session, lay: Layout, *, revision: tuple[Item, Item] | None = None
) -> Layout:
    """버전 올리기 (조·시트 규격 변경, N13). 같은 일련, 버전 +1, '작성' 상태.

    revision = (앞 리비전, 새 리비전) (12/25): 품목 리비전의 판. 앞 리비전 자리에 새 리비전이
    앉고 새 리비전만 이 판을 기준 판으로 쓴다 (앞 리비전·같은 판 제품은 앞 판 그대로).
    판 사양이 같으니 상태·확정(인쇄·칼사이즈)을 이어받는다."""
    latest = db.scalar(
        select(func.max(Layout.layout_version)).where(
            Layout.customer_id == lay.customer_id, Layout.serial == lay.serial
        )
    )
    ver = (latest or 0) + 1
    code = numbering.render(
        numbering.get_format(db, "layout"), customer=lay.customer.code, seq=lay.serial, ver=ver
    )
    new = Layout(
        code=code,
        customer_id=lay.customer_id,
        serial=lay.serial,
        layout_version=ver,
        request_id=lay.request_id,
        **{k: getattr(lay, k) for k in LAYOUT_FIELDS},
    )
    swap = {revision[0].id: revision[1].id} if revision else {}
    new.lines = [
        LayoutLine(item_id=swap.get(ln.item_id, ln.item_id), up=ln.up, seq=ln.seq)
        for ln in lay.lines
    ]
    # 칼선도 새 버전 (12/29): 이 판의 판배열은 새 칼선의 같은 판배열로. 목형 연결·파일은 이어받는다
    old_dl = dielines.ensure(db, lay)
    _, dl_map = dielines.new_version(db, old_dl.set, check=False)
    new_dl = dl_map[old_dl.id]
    new.dieline_id = new_dl.id
    for k in dielines.STRUCT:
        setattr(new, k, getattr(new_dl, k))
    db.add(new)
    db.flush()
    copy_plate_spec(db, lay, new, confirms=revision is not None)
    if revision is None:
        for k in PRINT_CONFIRMS:  # 인쇄 사양은 그대로라 확정도 이어받는다 (칼사이즈는 다시 확정)
            setattr(new, k, getattr(lay, k))
        # 판 먼저 구조 (12/24): 이 판을 기준 판으로 쓰던 제품은 새 버전을 기준 판으로
        for it in plate_users(db, lay.id):
            it.base_layout_id = new.id
    else:
        if lay.status == "confirmed":
            new.status = "confirmed"
            new.confirmed_at, new.confirmed_by = lay.confirmed_at, lay.confirmed_by
            if new_dl.status == "draft":  # 같은 구성(제품만 리비전)이라 칼선 확정도 이어받는다
                new_dl.status = "confirmed"
                new_dl.confirmed_at, new_dl.confirmed_by = lay.confirmed_at, lay.confirmed_by
        revision[1].base_layout_id = new.id
    db.flush()
    recalc_layout(db, new)
    tools.copy_links(db, lay, new)  # 목형·판 연결을 이어받는다 (12/17, 목형실이 바꿀 수 있다)
    why = f" ({revision[1].code} 리비전)" if revision else ""
    audit.record(db, "new_version", "layout", new.id, summary=f"{lay.code} → {code}{why}")
    return new


# ================================================================ 현황 (홈·확인할 일)


@dataclass(frozen=True)
class Overview:
    items_total: int
    items_complete: int  # 필수 칸이 다 찬 품목
    items_incomplete: int
    by_category: dict[str, tuple[int, int]]  # 분류 → (전체, 필수 칸 다 참)
    layouts_total: int
    layouts_confirmed: int
    layouts_draft: int
    avg_utilization: Decimal | None


def overview(db: Session) -> Overview:
    active = Item.is_active.is_(True)
    rows = db.execute(
        select(Item.category, Item.is_incomplete, func.count())
        .where(active)
        .group_by(Item.category, Item.is_incomplete)
    ).all()
    by_cat = {c: [0, 0] for c in rules.CATEGORIES}
    for cat, inc, n in rows:
        by_cat[cat][0] += n
        if not inc:
            by_cat[cat][1] += n
    total = sum(v[0] for v in by_cat.values())
    complete = sum(v[1] for v in by_cat.values())
    lay_rows = dict(
        db.execute(
            select(Layout.status, func.count())
            .where(Layout.is_active.is_(True))
            .group_by(Layout.status)
        ).all()
    )
    avg = db.scalar(select(func.avg(Layout.utilization)).where(Layout.status == "confirmed"))
    return Overview(
        items_total=total,
        items_complete=complete,
        items_incomplete=total - complete,
        by_category={k: (v[0], v[1]) for k, v in by_cat.items()},
        layouts_total=sum(lay_rows.values()),
        layouts_confirmed=lay_rows.get("confirmed", 0),
        layouts_draft=lay_rows.get("draft", 0),
        avg_utilization=avg,
    )


def todo_lists(db: Session, limit: int = 50) -> dict[str, list[Any]]:
    """확인할 일: 확정 전 판 구성(디자인부), 미완 품목."""
    active = Item.is_active.is_(True)
    return {
        "layouts_draft": list(
            db.scalars(
                select(Layout)
                .where(Layout.status == "draft", Layout.is_active.is_(True))
                .order_by(Layout.updated_at)
            )
        ),
        "items_incomplete": list(
            db.scalars(
                select(Item)
                .where(active, Item.is_incomplete.is_(True))
                .order_by(Item.updated_at.desc())
                .limit(limit)
            )
        ),
        "equipment": equipment_attention(db),
    }


def recent_changes(db: Session, q: str | None = None, limit: int = 10) -> list[audit.AuditLog]:
    stmt = select(audit.AuditLog).where(
        audit.AuditLog.entity.in_(
            ("item", "product_component", "routing_line", "layout", "customer", "partner")
        )
    )
    if q:
        stmt = stmt.where(audit.AuditLog.summary.ilike(f"%{q.strip()}%"))
    return list(db.scalars(stmt.order_by(audit.AuditLog.id.desc()).limit(limit)))


# ================================================================ 목형 ID·관리번호 (변경 검토 2.8)


def _mgmt_taken(db: Session, kind: str, mgmt_no: str, exclude_id: int | None) -> Asset | None:
    q = select(Asset).where(
        Asset.kind == kind, Asset.mgmt_no == mgmt_no, Asset.status != "disposed"
    )
    if exclude_id is not None:
        q = q.where(Asset.id != exclude_id)
    return db.scalar(q.limit(1))


def check_asset_numbers(db: Session, values: dict[str, Any], asset: Asset | None = None) -> None:
    """관리번호는 폐기되지 않은 같은 구분끼리 유일. 폐기한 것을 되돌릴 때 번호가 이미 쓰이면
    새 번호를 받아야 한다."""
    kind = values.get("kind") or (asset.kind if asset else None)
    mgmt = values.get("mgmt_no", asset.mgmt_no if asset else None)
    status = values.get("status") or (asset.status if asset else "active")
    if not kind or not mgmt or status == "disposed":
        return
    other = _mgmt_taken(db, kind, mgmt, asset.id if asset else None)
    if other is not None:
        hint = (
            "폐기한 것을 되돌리면 새 관리번호를 넣어 주세요."
            if asset is not None and asset.status == "disposed"
            else "사용 중인 다른 번호를 넣어 주세요."
        )
        raise BusinessError(f"관리번호 {mgmt}은(는) {other.code}가 쓰고 있어요.", hint)


def create_asset(db: Session, values: dict[str, Any]) -> Asset:
    """목형·판 등록. 코드(목형 ID)는 구분 + 일련 6으로 자동 (바뀌지 않음)."""
    values = {k: (None if v == "" else v) for k, v in values.items()}
    if isinstance(values.get("mgmt_no"), str):
        values["mgmt_no"] = values["mgmt_no"].strip() or None
    check_asset_numbers(db, values)
    code = values.pop("code", None)
    fmt = numbering.get_format(db, "asset")
    if code:
        try:
            parts = numbering.parse(fmt, code)
        except numbering.NumberingError as e:
            raise BusinessError(str(e)) from e
        if parts.get("kind") != values["kind"]:
            raise BusinessError(f"코드가 구분과 맞지 않아요: {code}")
        numbering.ensure_at_least(db, "asset", int(parts["seq"]), kind=values["kind"])
    else:
        code = numbering.next_number(db, "asset", kind=values["kind"])
    asset = Asset(code=code, **values)
    db.add(asset)
    db.flush()
    audit.record(db, "create", "asset", asset.id, after=snapshot(asset), summary=code)
    lay = db.get(Layout, asset.layout_id) if asset.layout_id else None
    if lay is not None:  # 처음 만든 판 구성이면 그 칸에 연결 (12/17)
        tools.link(db, lay, asset, asset.process_detail_id)
    return asset


def update_asset(
    db: Session, asset: Asset, values: dict[str, Any], reason: str | None = None
) -> Asset:
    """수정. 관리번호·보관 위치가 바뀌면 바뀌기 전 값을 이력에 남긴다 (예전 번호로도 찾기)."""
    values = {k: (None if v == "" else v) for k, v in values.items()}
    if isinstance(values.get("mgmt_no"), str):
        values["mgmt_no"] = values["mgmt_no"].strip() or None
    values.pop("code", None)
    check_asset_numbers(db, values, asset)
    moved = ("mgmt_no" in values and values["mgmt_no"] != asset.mgmt_no) or (
        "location_id" in values and values["location_id"] != asset.location_id
    )
    if moved and (asset.mgmt_no or asset.location_id):
        db.add(
            AssetNumberLog(
                asset_id=asset.id,
                mgmt_no=asset.mgmt_no,
                location_id=asset.location_id,
                reason=reason,
            )
        )
    before = snapshot(asset)
    for k, v in values.items():
        setattr(asset, k, v)
    db.flush()
    audit.record(
        db, "update", "asset", asset.id, before=before, after=snapshot(asset), summary=asset.code
    )
    return asset


# ======================================================== 설비 ID·관리번호 (12/17, 목형 기준)


def check_equipment_numbers(
    db: Session, values: dict[str, Any], eq: Equipment | None = None
) -> None:
    """관리번호는 사용 중인 같은 구분 설비끼리 유일. 사용 안 함(폐기·매각)을 되돌릴 때 번호가
    이미 쓰이면 새 번호를 받아야 한다."""
    kind = values.get("kind") or (eq.kind if eq else None)
    mgmt = values.get("mgmt_no", eq.mgmt_no if eq else None)
    active = values.get("is_active", eq.is_active if eq else True)
    if not kind or not mgmt or not active:
        return
    q = select(Equipment).where(
        Equipment.kind == kind, Equipment.mgmt_no == mgmt, Equipment.is_active.is_(True)
    )
    if eq is not None:
        q = q.where(Equipment.id != eq.id)
    other = db.scalar(q.limit(1))
    if other is not None:
        hint = (
            "사용 안 함이던 설비를 되돌리면 새 관리번호를 넣어 주세요."
            if eq is not None and not eq.is_active
            else "사용 중인 다른 번호를 넣어 주세요."
        )
        raise BusinessError(f"관리번호 {mgmt}은(는) {other.code}가 쓰고 있어요.", hint)


def _clean_numbers(values: dict[str, Any]) -> dict[str, Any]:
    values = {k: (None if v == "" else v) for k, v in values.items()}
    if isinstance(values.get("mgmt_no"), str):
        values["mgmt_no"] = values["mgmt_no"].strip() or None
    return values


def create_equipment(db: Session, values: dict[str, Any]) -> Equipment:
    """설비 등록. 설비 ID는 구분 + 일련 6으로 자동 (바뀌지 않음). 엑셀 이관으로 ID를 주면
    형식을 확인하고 다음 자동 일련이 겹치지 않게 올린다."""
    values = _clean_numbers(values)
    values["kind"] = values.get("kind") or "ET"
    check_equipment_numbers(db, values)
    code = values.pop("code", None)
    if code:
        try:
            parts = numbering.parse(numbering.get_format(db, "equipment"), code)
        except numbering.NumberingError as e:
            raise BusinessError(str(e)) from e
        if parts.get("kind") != values["kind"]:
            raise BusinessError(f"설비 ID가 구분과 맞지 않아요: {code}")
        numbering.ensure_at_least(db, "equipment", int(parts["seq"]), kind=values["kind"])
    else:
        code = numbering.next_number(db, "equipment", kind=values["kind"])
    eq = Equipment(code=code, **values)
    db.add(eq)
    db.flush()
    audit.record(db, "create", "equipment", eq.id, after=snapshot(eq), summary=code)
    return eq


def update_equipment(
    db: Session, eq: Equipment, values: dict[str, Any], reason: str | None = None
) -> Equipment:
    """수정. 관리번호·설치 위치가 바뀌면 바뀌기 전 값을 이력에 남긴다 (예전 번호로도 찾기)."""
    values = _clean_numbers(values)
    values.pop("code", None)
    values.pop("kind", None)  # 구분은 ID에 들어가 바꾸지 않는다
    check_equipment_numbers(db, values, eq)
    moved = ("mgmt_no" in values and values["mgmt_no"] != eq.mgmt_no) or (
        "location_id" in values and values["location_id"] != eq.location_id
    )
    if moved and (eq.mgmt_no or eq.location_id):
        db.add(
            EquipmentNumberLog(
                equipment_id=eq.id, mgmt_no=eq.mgmt_no, location_id=eq.location_id, reason=reason
            )
        )
    before = snapshot(eq)
    for k, v in values.items():
        setattr(eq, k, v)
    db.flush()
    audit.record(
        db, "update", "equipment", eq.id, before=before, after=snapshot(eq), summary=eq.code
    )
    return eq


def equipment_number_log(db: Session, equipment_id: int) -> list[EquipmentNumberLog]:
    return list(
        db.scalars(
            select(EquipmentNumberLog)
            .where(EquipmentNumberLog.equipment_id == equipment_id)
            .order_by(EquipmentNumberLog.id.desc())
        )
    )


def find_assets(db: Session, q: str, *, include_disposed: bool = False) -> list[Asset]:
    """목형 ID·관리번호·예전 관리번호·외주관리번호로 찾는다. 폐기한 것은 고를 때만."""
    q = q.strip()
    if not q:
        return []
    old_ids = select(AssetNumberLog.asset_id).where(AssetNumberLog.mgmt_no == q)
    stmt = select(Asset).where(
        (Asset.code == q) | (Asset.mgmt_no == q) | (Asset.outsource_no == q) | Asset.id.in_(old_ids)
    )
    if not include_disposed:
        stmt = stmt.where(Asset.status != "disposed")
    return list(db.scalars(stmt.order_by(Asset.code)))


def asset_number_log(db: Session, asset_id: int) -> list[AssetNumberLog]:
    return list(
        db.scalars(
            select(AssetNumberLog)
            .where(AssetNumberLog.asset_id == asset_id)
            .order_by(AssetNumberLog.id.desc())
        )
    )


def item_dies(db: Session, item: Item) -> list[Asset]:
    """품목마스터에 보여줄 목형 (연결만, 변경 검토 2.4): 이 품목이 들어간 판 구성의 목형."""
    lay_ids = select(LayoutLine.layout_id).where(LayoutLine.item_id == item.id)
    asset_ids = select(LayoutTool.asset_id).where(
        LayoutTool.kind == "MD", LayoutTool.layout_id.in_(lay_ids)
    )
    return list(
        db.scalars(
            select(Asset)
            .where(Asset.id.in_(asset_ids), Asset.status != "disposed")
            .order_by(Asset.code)
        )
    )


# ================================================================ 창고·위치 (12/14)


def process_stock_location(db: Session, process_code: str) -> Location:
    """공정 완료 재고 위치: 그 공정에서 끝난 완제품이 먼저 쌓이는 곳.
    공정 창고(process_code)가 없으면 '공정명 완료' 창고와 위치 01을 만든다."""
    wh = db.scalar(
        select(Warehouse)
        .where(Warehouse.process_code == process_code, Warehouse.is_active.is_(True))
        .order_by(Warehouse.id)
        .limit(1)
    )
    if wh is None:
        proc = db.get(Process, process_code)
        wh = Warehouse(
            code=f"WP-{process_code}",
            name=f"{proc.name if proc else process_code} 완료",
            kind="internal",
            process_code=process_code,
            note="공정 완료 재고 (자동 생성)",
        )
        db.add(wh)
        db.flush()
    loc = db.scalar(
        select(Location)
        .where(Location.warehouse_id == wh.id, Location.is_active.is_(True))
        .order_by(Location.code)
        .limit(1)
    )
    if loc is None:
        loc = Location(warehouse_id=wh.id, code="01", name="완료 재고")
        db.add(loc)
        db.flush()
    return loc


# ================================================================ 설비 대장·점검 이력 (12/14)

INSPECTION_SOON_DAYS = 7  # 다음 점검일이 이 안으로 오면 '확인할 일'


def equipment_attention(db: Session, today: date | None = None) -> list[Equipment]:
    """확인할 일: 고장·점검 중인 설비, 다음 점검일이 지났거나 7일 안인 설비."""
    soon = (today or clock.today()) + timedelta(days=INSPECTION_SOON_DAYS)
    return list(
        db.scalars(
            select(Equipment)
            .where(
                Equipment.is_active.is_(True),
                (Equipment.status != "running") | (Equipment.next_inspection_on <= soon),
            )
            .order_by(Equipment.next_inspection_on.nulls_first(), Equipment.code)
        )
    )


def equipment_logs(db: Session, eq: Equipment) -> list[EquipmentLog]:
    return list(
        db.scalars(
            select(EquipmentLog)
            .where(EquipmentLog.equipment_id == eq.id)
            .order_by(EquipmentLog.occurred_on.desc(), EquipmentLog.id.desc())
        )
    )


def equipment_log_list(
    db: Session,
    *,
    equipment_id: int | None = None,
    kind: str | None = None,
    start: date | None = None,
    end: date | None = None,
) -> list[EquipmentLog]:
    """모든 설비의 점검·수리·고장 이력 (관리 › 설비 › 수리 내역, 12/17). 최근 것부터."""
    stmt = select(EquipmentLog).join(Equipment, Equipment.id == EquipmentLog.equipment_id)
    if equipment_id:
        stmt = stmt.where(EquipmentLog.equipment_id == equipment_id)
    if kind:
        stmt = stmt.where(EquipmentLog.kind == kind)
    if start:
        stmt = stmt.where(EquipmentLog.occurred_on >= start)
    if end:
        stmt = stmt.where(EquipmentLog.occurred_on <= end)
    stmt = stmt.order_by(EquipmentLog.occurred_on.desc(), EquipmentLog.id.desc())
    return list(db.scalars(stmt))


# 이력 구분별 기록 후 상태 기본값 (화면에서 바꿀 수 있다)
LOG_STATUS_DEFAULT = {
    "inspection": "running",
    "repair": "running",
    "parts": "running",
    "breakdown": "broken",
}


def add_equipment_log(db: Session, eq: Equipment, values: dict[str, Any]) -> EquipmentLog:
    """점검·수리·고장 기록 → 설비 상태와 다음 점검일을 바꾼다. 고장이면 생산관리에 알린다."""
    kind = values.get("kind") or ""
    if kind not in EQUIPMENT_LOG_KIND:
        raise BusinessError("구분을 골라 주세요.")
    content = (values.get("content") or "").strip()
    if not content:
        raise BusinessError("내용을 넣어 주세요.")
    status = values.get("status_after") or LOG_STATUS_DEFAULT.get(kind, eq.status)
    if status not in EQUIPMENT_STATUS:
        raise BusinessError("기록 후 상태를 골라 주세요.")
    cost = values.get("cost") or Decimal(0)
    if cost < 0:
        raise BusinessError("비용은 0 이상이에요.")
    on = values.get("occurred_on") or clock.today()
    log = EquipmentLog(
        equipment_id=eq.id,
        occurred_on=on,
        kind=kind,
        content=content,
        cost=cost,
        partner_id=values.get("partner_id"),
        downtime_hours=values.get("downtime_hours"),
        status_after=status,
    )
    db.add(log)
    before = eq.status
    eq.status = status
    if kind == "inspection" and eq.inspection_cycle_days:
        eq.next_inspection_on = on + timedelta(days=eq.inspection_cycle_days)
    db.flush()
    audit.record(
        db,
        f"equipment_{kind}",
        "equipment",
        eq.id,
        summary=f"{eq.label} {EQUIPMENT_LOG_KIND[kind]}: {content}"
        + (
            f" (상태 {EQUIPMENT_STATUS[before]} → {EQUIPMENT_STATUS[status]})"
            if before != status
            else ""
        ),
    )
    if status == "broken" and before != "broken":
        ids = users_with_permission(db, "production.plan.edit")
        if ids:
            notify.notify(
                db,
                "equipment.broken",
                f"설비 고장 {eq.label}",
                body=f"{content}. 인쇄 계획에서 이 설비 편성을 확인해 주세요.",
                link=f"/masterdata/equipment/{eq.id}",
                entity="equipment",
                entity_id=eq.id,
                user_ids=ids,
            )
    return log


# ================================================================ 원지·원단 표준 단가 (12/14)

SHEET_PRICE_UNITS = {"SHT": "매", "REAM": "연(500매)", "M2": "㎡", "KG": "kg"}


@dataclass
class PriceOption:
    """시트 1매 단가 후보 (공급사별). source: 표준 단가."""

    partner: Partner
    per_sheet: Decimal
    source: str
    label: str  # 예: "연 45,000원 (SC 350g 788×1091)"


def per_sheet_price(unit: str, price: Decimal, sheet: Item, size: SheetSize) -> Decimal | None:
    """단가 → 이 규격 시트 1매 단가. ㎡·kg은 규격을 알아야 한다."""
    area = size.area_m2
    match unit:
        case "SHT":
            return price
        case "REAM":
            return price / 500
        case "M2":
            return price * area if area else None
        case "KG":
            return price * Decimal(sheet.gsm) * area / 1000 if area and sheet.gsm else None
    return None


def _spec_label(r: SheetPrice) -> str:
    kind = f"{r.paper_type} {r.gsm}g" if r.category == "P" else f"{r.mix} {r.flute}"
    size = (
        f" {r.sheet_length}×{r.sheet_width}" if r.sheet_length and r.sheet_width else " 규격 무관"
    )
    return f"{kind}{size}"


def _other_size(r: SheetPrice, size: SheetSize) -> bool:
    return bool(r.size) and r.size != size


def fitted_per_sheet(
    db: Session, r: SheetPrice, sheet: Item, size: SheetSize
) -> tuple[Decimal, str] | None:
    """사는 크기로 매당 단가 (box_cals, 12/31): 원지는 전지·절수·변규격, 원단은 폭·다폭.

    견적이 쓴다. 발주·선발주는 구매 확인 전까지 연 단가 원지만 쓴다 (가이드 6장)."""
    if not size.length or not size.width:
        return None
    if r.category == "S":
        if r.price_unit != "M2":
            return None
        mix = db.get(CodeValue, ("mix", sheet.mix or ""))
        fit = sheet_fit.board_fit(
            size.width, double=sheet_fit.is_double_wall(mix.name if mix else None)
        )
        if fit is None:
            return None
        area = Decimal(size.length * fit.roll_width) / 1_000_000 / fit.lanes
        return r.unit_price * area, fit.text
    by_ream = r.price_unit == "REAM"
    paper = sheet_fit.paper_fit(
        size.length,
        size.width,
        [
            sheet_fit.StockSize(s.sheet_length, s.sheet_width, s.no_flip, s.ream_price)
            for s in r.sizes
        ],
        variant_margin=r.variant_margin,
        oversize_rate=r.oversize_rate,
        by_ream=by_ream,
    )
    if paper is None:
        return None
    if by_ream:
        assert paper.ream_price is not None
        return paper.ream_price / 500, f"연 {paper.ream_price:,.0f}원, {paper.text}"
    v = per_sheet_price(r.price_unit, r.unit_price, sheet, SheetSize(paper.length, paper.width))
    return None if v is None else (v, paper.text)


def standard_per_sheet(db: Session, r: SheetPrice, sheet: Item, size: SheetSize) -> Decimal | None:
    """표준 단가 한 줄 → 이 시트 1매 단가. 규격이 다른 매·연 단가는 면적 비율로 (12/15 결정):
    788×1091 매당 500원이면 605×505는 500 × (605×505)/(788×1091). kg·㎡ 단가는 원래 면적으로."""
    if r.price_unit == "REAM" and r.sizes:  # 전지마다 연 단가가 다르다 (12/31)
        fit = fitted_per_sheet(db, r, sheet, size)
        return fit[0] if fit else None
    v = per_sheet_price(r.price_unit, r.unit_price, sheet, size)
    if v is None or r.price_unit not in ("SHT", "REAM") or not _other_size(r, size):
        return v
    mine, base = size.area_m2, r.size.area_m2
    if mine is None or base is None:
        return None  # 이 시트 규격을 몰라 환산 못 함
    return v * mine / base


def _quoted_per_sheet(
    db: Session, r: SheetPrice, sheet: Item, size: SheetSize
) -> tuple[Decimal, str] | None:
    """견적의 매당 단가와 근거 (box_cals): 사는 크기를 알면 그 크기로, 모르면 면적으로."""
    label = f"{SHEET_PRICE_UNITS[r.price_unit]} {r.unit_price:,.0f}원"
    if r.sizes or (r.category == "S" and r.price_unit == "M2"):
        fit = fitted_per_sheet(db, r, sheet, size)
        if fit is None or r.price_unit == "REAM":
            return fit
        return fit[0], f"{label}, {fit[1]}"
    v = standard_per_sheet(db, r, sheet, size)
    if v is None:
        return None
    if r.price_unit in ("SHT", "REAM") and _other_size(r, size):
        label += f", {r.size.text} → 면적 비율"
    return v, label


def standard_prices(
    db: Session, sheet: Item, size: SheetSize, today: date | None = None, *, quote: bool = False
) -> list[SheetPrice]:
    """시트 품목에 맞는 표준 단가 줄 (지종·평량 / 원단은 지종·골유형이 같은 것).

    공급사마다 가장 맞는 한 줄: 규격 일치 > 규격 무관 > 다른 규격(면적 비율로 환산),
    그다음 최근 적용. quote = 견적: 그것도 같으면 싼 줄."""
    if sheet.category == "P" and sheet.paper_type and sheet.gsm:
        match = (SheetPrice.paper_type == sheet.paper_type, SheetPrice.gsm == sheet.gsm)
    elif sheet.category == "S" and sheet.mix and sheet.flute:
        match = (SheetPrice.mix == sheet.mix, SheetPrice.flute == sheet.flute)
    else:
        return []
    on = today or clock.today()
    stmt = select(SheetPrice).where(
        SheetPrice.is_active.is_(True),
        SheetPrice.category == sheet.category,
        (SheetPrice.valid_from.is_(None)) | (SheetPrice.valid_from <= on),
        *match,
    )
    best: dict[int, tuple[tuple[int, date, Decimal, int], SheetPrice]] = {}
    for r in db.scalars(stmt):
        level = 0 if _other_size(r, size) else (2 if r.size else 1)
        cheap = -r.unit_price if quote else Decimal(0)
        rank = (level, r.valid_from or date.min, cheap, r.id)
        if r.partner_id not in best or rank > best[r.partner_id][0]:
            best[r.partner_id] = (rank, r)
    return [r for _, r in best.values()]


def quote_price_options(db: Session, sheet: Item | None, size: SheetSize) -> list[PriceOption]:
    """견적의 시트 단가 후보 (12/31): 공급사별, 사는 크기로 계산한 매당 단가, 싼 순."""
    if sheet is None:
        return []
    out: list[PriceOption] = []
    for r in standard_prices(db, sheet, size, quote=True):
        if found := _quoted_per_sheet(db, r, sheet, size):
            out.append(PriceOption(r.partner, found[0], "표준 단가", found[1]))
    return sorted(out, key=lambda o: o.per_sheet)


def sheet_price_options(db: Session, sheet: Item | None, size: SheetSize) -> list[PriceOption]:
    """이 규격의 시트 단가 후보: 공급사별 표준 단가, 싼 순. 선발주·발주·자재 소요가 쓴다 (12/20)."""
    if sheet is None:
        return []
    out: list[PriceOption] = []
    for r in standard_prices(db, sheet, size):
        v = standard_per_sheet(db, r, sheet, size)
        if v is None:
            continue
        unit = SHEET_PRICE_UNITS[r.price_unit]
        fit = fitted_per_sheet(db, r, sheet, size) if r.price_unit == "REAM" and r.sizes else None
        scaled = (
            " → 면적 비율로 환산"
            if r.price_unit in ("SHT", "REAM") and _other_size(r, size)
            else ""
        )
        out.append(
            PriceOption(
                r.partner,
                v,
                "표준 단가",
                f"{unit} {r.unit_price:,.0f}원 ({_spec_label(r)}{scaled})"
                if fit is None
                else f"{fit[1]} ({_spec_label(r)})",
            )
        )
    return sorted(out, key=lambda o: o.per_sheet)


def order_unit(
    db: Session, sheet: Item | None, size: SheetSize, price: Decimal | None = None
) -> int | None:
    """견적의 발주 단위(매): 이 단가를 준 공급사의 것, 없으면 가장 싼 공급사의 것 (12/31)."""
    if sheet is None:
        return None
    rows = [
        (found[0], r.order_unit)
        for r in standard_prices(db, sheet, size, quote=True)
        if (found := _quoted_per_sheet(db, r, sheet, size))
    ]
    rows.sort(key=lambda x: (x[0] != price, x[0]))
    return rows[0][1] if rows else None


def sheet_price_for(
    sheet: Item, partner_id: int, size: tuple[int | None, int | None], price: Decimal
) -> SheetPrice:
    """이 자재·규격의 매당 표준 단가 한 줄 (데모·테스트용)."""
    return SheetPrice(
        partner_id=partner_id,
        category=sheet.category,
        paper_type=sheet.paper_type,
        gsm=sheet.gsm,
        mix=sheet.mix,
        flute=sheet.flute,
        sheet_length=size[0],
        sheet_width=size[1],
        price_unit="SHT",
        unit_price=price,
    )


def sheet_price_missing(db: Session, sheet: Item | None, size: SheetSize) -> str:
    """시트 단가를 못 찾은 이유 (견적 경고용, 12/15)."""
    if sheet is None:
        return "원지·원단이 없어요. 판 사양에서 원지·원단을 넣어 주세요."
    kind = "원지" if sheet.category == "P" else "원단"
    if sheet.category == "P" and not (sheet.paper_type and sheet.gsm):
        return f"원지 {sheet.code}에 지종·평량이 없어요."
    if sheet.category == "S" and not (sheet.mix and sheet.flute):
        return f"원단 {sheet.code}에 지종·골유형이 없어요."
    rows = standard_prices(db, sheet, size)
    spec = (
        f"{code_label(db, 'paper_type', sheet.paper_type)} {sheet.gsm}g"
        if sheet.category == "P"
        else f"{sheet.mix} {sheet.flute}"
    )
    if not rows:
        return (
            f"{kind} {sheet.code}({spec})에 맞는 표준 단가가 없어요. "
            f"{kind} 지종이 맞는지, 표준 단가에 {spec}이(가) 있는지 확인해 주세요."
        )
    if not size:
        return (
            "제품의 원지·원단 규격이 없어 표준 단가를 매당으로 바꾸지 못해요. "
            "품목에 원지 규격·원단 규격을 넣어 주세요."
        )
    return f"{kind} {sheet.code}의 단가를 계산하지 못했어요."


def code_label(db: Session, code_type: str, code: str | None) -> str:
    """코드표 이름 (없으면 코드 그대로)."""
    if not code:
        return ""
    cv = db.get(CodeValue, (code_type, code))
    return f"{cv.name}({code})" if cv else code


def check_material_price(db: Session, values: dict[str, Any]) -> dict[str, Any]:
    """자재 구매 단가는 부자재·부속품·구매품만. 원지·원단은 표준 단가에 규격과 함께 넣는다."""
    item = db.get(Item, values["item_id"]) if values.get("item_id") else None
    if item is not None and item.category in SHEET_CATEGORIES:
        raise BusinessError(
            f"{item.code}: 원지·원단 단가는 자재 구매 단가에 넣지 않아요.",
            "원지·원단 표준 단가에 규격과 함께 넣어 주세요.",
        )
    return values


def check_sheet_price(values: dict[str, Any]) -> dict[str, Any]:
    """표준 단가 입력 확인: 원지는 지종·평량, 원단은 지종·골유형.

    규격은 장·폭 둘 다 넣거나 둘 다 비운다."""
    cat = values.get("category")
    if cat == "P":
        if not values.get("paper_type") or not values.get("gsm"):
            raise BusinessError("원지는 지종과 평량을 넣어 주세요.")
        values["flute"] = values["mix"] = None
    elif cat == "S":
        if not values.get("mix") or not values.get("flute"):
            raise BusinessError("원단은 지종과 골유형을 골라 주세요.")
        values["gsm"] = values["paper_type"] = None
        if values.get("price_unit") == "KG":
            raise BusinessError("원단은 kg 단가를 쓰지 않아요. 매·연·㎡로 넣어 주세요.")
    if bool(values.get("sheet_length")) != bool(values.get("sheet_width")):
        raise BusinessError("규격은 장·폭을 둘 다 넣거나 둘 다 비워 주세요.")
    if not values.get("sheet_length") and values.get("price_unit") == "SHT":
        raise BusinessError("규격 무관 단가는 매가 아니라 연·㎡·kg으로 넣어 주세요.")
    return values


# ================================================================ 고객 거래 조건 (12/14)


def vat_of(customer: Customer | None, supply: Decimal) -> tuple[int, Decimal]:
    """거래명세서 세액: 세금형태가 과세면 10%, 영세·면세면 0%. (세율 %, 세액 원)"""
    rate = rules.TAX_RATE.get(customer.tax_type if customer else "taxable", 10)
    return rate, (supply * rate / 100).quantize(Decimal(1))


# ====================================================== 고객 납품 주소 (12/21)


def customer_addresses(db: Session, customer_id: int) -> list[CustomerAddress]:
    """먼저 등록한 순. 첫 주소가 출하 납품처 기본값이다."""
    return list(
        db.scalars(
            select(CustomerAddress)
            .where(CustomerAddress.customer_id == customer_id)
            .order_by(CustomerAddress.id)
        )
    )


def delivery_to(db: Session, cust: Customer) -> tuple[str | None, str]:
    """기본 납품지 (주소, 담당 연락처). 비어 있는 것은 고객 주소·첫 담당·대표 전화로 채운다."""
    first = next(iter(customer_addresses(db, cust.id)), None)
    if first is not None and first.contact:
        return first.address, first.contact
    person = db.scalar(
        select(CustomerContact)
        .where(CustomerContact.customer_id == cust.id)
        .order_by(CustomerContact.id)
        .limit(1)
    )
    name, phone = (person.name, person.phone or cust.phone) if person else (None, cust.phone)
    return (
        first.address if first else cust.address,
        " ".join(x for x in (name, phone) if x),
    )


def check_customer_address(
    values: dict[str, Any], obj: CustomerAddress | None = None
) -> dict[str, Any]:
    def now(key: str) -> Any:
        return values.get(key, getattr(obj, key, None))

    if now("max_truck_ton") is not None and not 0 < now("max_truck_ton") < 1000:
        raise BusinessError("최대 차량 톤수를 확인해 주세요.")
    # 입고 시간은 밤을 넘길 수 있어 순서를 보지 않는다
    if now("lunch_start") and now("lunch_end") and now("lunch_start") >= now("lunch_end"):
        raise BusinessError("점심시간은 끝이 시작보다 늦어야 해요.")
    return values


# ====================================================== 창고 위치 (12/15: 창고 상세에서 관리)


def warehouse_locations(db: Session, warehouse_id: int) -> list[Location]:
    return list(
        db.scalars(
            select(Location).where(Location.warehouse_id == warehouse_id).order_by(Location.code)
        )
    )


def _location_code(db: Session, wh: Warehouse, code: Any, location_id: int | None) -> str:
    code = str(code or "").strip()
    if not code:
        raise BusinessError("위치 코드를 넣어 주세요.")
    dup = select(Location.id).where(Location.warehouse_id == wh.id, Location.code == code)
    if location_id:
        dup = dup.where(Location.id != location_id)
    if db.scalar(dup):
        raise BusinessError(f"{wh.name}에 위치 {code}이(가) 이미 있어요.")
    return code


def add_location(db: Session, wh: Warehouse, code: Any, name: Any) -> Location:
    loc = Location(
        warehouse_id=wh.id,
        code=_location_code(db, wh, code, None),
        name=str(name or "").strip() or None,
    )
    db.add(loc)
    db.flush()
    audit.record(db, "create", "location", loc.id, after=snapshot(loc), summary=loc.full_code)
    return loc


def update_location(db: Session, loc: Location, code: Any, name: Any, is_active: bool) -> Location:
    before = snapshot(loc)
    loc.code = _location_code(db, loc.warehouse, code, loc.id)
    loc.name = str(name or "").strip() or None
    loc.is_active = is_active
    db.flush()
    audit.record(
        db, "update", "location", loc.id, before=before, after=snapshot(loc), summary=loc.full_code
    )
    return loc


def delete_location(db: Session, loc: Location) -> None:
    """쓴 적 있는 위치(재고·이동·자산 기록)는 지우지 않고 '사용 안 함'으로 끈다."""
    before = snapshot(loc)
    try:
        with db.begin_nested():
            db.delete(loc)
            db.flush()
    except IntegrityError:
        raise BusinessError(
            f"{loc.full_code}은(는) 재고·자산 기록에 쓰여서 뺄 수 없어요.",
            "'사용'을 끄면 더는 고를 수 없어요.",
        ) from None
    audit.record(db, "delete", "location", before["id"], before=before, summary=before["full_code"])
