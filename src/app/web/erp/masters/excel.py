"""엑셀 일괄 등록: 양식 내려받기 → 올리기 → 검증(오류 목록) → 확정 (개발 계획 F8, M1).

- 검증과 확정은 같은 코드로 돈다. 검증은 마지막에 되돌리고(rollback), 확정은 커밋한다.
- 한 줄이라도 오류가 있으면 확정하지 않는다 (전부 아니면 전무). 줄마다 savepoint로 오류를 모은다.
- 같은 키(코드 등)가 있으면 수정, 없으면 등록. 수정할 때 빈 칸은 바꾸지 않는다.
"""

import io
from dataclasses import dataclass, field
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import BusinessError
from app.core.numbering import NumberingError
from app.domain.masterdata import rules
from app.domain.masterdata.models import Customer, Item
from app.web.erp.masters.engine import (
    Field,
    FieldErrors,
    MasterSpec,
    Upserted,
    code_options,
    create_obj,
    find_by_key,
    ident,
    multi_options,
    parse_row,
    ref_label,
    update_obj,
)

MAX_ROWS = 5000
HEADER_FILL = PatternFill("solid", fgColor="E8F3FF")
ERROR_FILL = PatternFill("solid", fgColor="FEECEE")


def header(f: Field) -> str:
    return f.label + (" *" if f.required and not f.auto else "")


# 이름을 바꾼 칸 (12/21 용어 정리): 예전 양식으로 적은 파일도 받는다
OLD_HEADERS = {"처음 만든 판배열": "처음 만든 판 구성"}


def _clean_header(h: Any) -> str:
    label = str(h or "").replace("*", "").strip()
    return OLD_HEADERS.get(label, label)


def _allowed(db: Session, f: Field) -> str:
    match f.kind:
        case "choice":
            return ", ".join((f.choices or {}).values())
        case "code":
            return ", ".join(f"{c}({n})" for c, n in code_options(db, f.code_type or ""))
        case "bool":
            return "Y / N"
        case "date":
            return "2026-12-04"
        case "time":
            return "09:00"
        case "percent":
            return "% 숫자 (2% → 2)"
        case "ref":
            assert f.ref is not None
            return f"{f.ref.model.__tablename__} 코드"
        case "multi":
            opts = multi_options(db, f)
            return "코드나 이름, 쉼표로 여러 개: " + ", ".join(f"{c}({n})" for c, n in opts)
        case "flag":
            return " / ".join((f.choices or {}).values())
        case "rows":
            return ":".join(c.label for c in f.columns) + " 을 ; 로 이어서"
    return ""


def template(db: Session, spec: MasterSpec) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "등록"
    fields = spec.excel_fields
    for i, f in enumerate(fields, start=1):
        cell = ws.cell(row=1, column=i, value=header(f))
        cell.font = Font(bold=True)
        cell.fill = HEADER_FILL
        letter = get_column_letter(i)
        ws.column_dimensions[letter].width = max(12, len(f.label) * 2 + 4)
        if f.kind in ("text", "textarea", "code", "ref", "choice", "time", "multi", "flag", "rows"):
            for r in range(2, 502):
                ws.cell(row=r, column=i).number_format = "@"  # 00105 같은 코드가 숫자로 바뀌지 않게
    ws.freeze_panes = "A2"

    help_ws = wb.create_sheet("설명")
    help_ws.append(["칸", "필수", "넣는 값", "설명"])
    for c in help_ws[1]:
        c.font = Font(bold=True)
    for f in fields:
        required = "자동" if f.auto else ("필수" if f.required else "")
        help_ws.append([f.label, required, _allowed(db, f), f.help or ""])
    help_ws.append([])
    help_ws.append([spec.description or ""])
    for col, width in zip("ABCD", (20, 8, 50, 60), strict=True):
        help_ws.column_dimensions[col].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@dataclass
class Row:
    number: int  # 엑셀 행 번호
    raw: dict[str, Any]  # 필드 이름 → 셀 값
    cells: list[Any]


def read_rows(spec: MasterSpec, data: bytes) -> tuple[list[str], list[Row]]:
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:  # 손상·다른 형식
        raise BusinessError(
            "엑셀 파일(.xlsx)을 읽을 수 없어요.", "양식을 내려받아 다시 작성해 주세요."
        ) from e
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    try:
        headers = [_clean_header(h) for h in next(rows)]
    except StopIteration:
        raise BusinessError("빈 파일이에요.") from None
    by_label = {f.label: f for f in spec.excel_fields}
    for f in spec.excel_fields:  # 예전 칸 이름 (12/25 결속단위 → 박스당 개수 등)
        for a in f.aliases:
            by_label.setdefault(a, f)
    unknown = [h for h in headers if h and h not in by_label]
    if unknown:
        raise BusinessError(
            f"양식에 없는 칸이 있어요: {', '.join(unknown)}", "양식을 새로 내려받아 주세요."
        )
    out: list[Row] = []
    for n, values in enumerate(rows, start=2):
        if values is None or all(v in (None, "") for v in values):
            continue
        raw = {by_label[h].name: v for h, v in zip(headers, values, strict=False) if h}
        out.append(Row(n, raw, list(values)))
        if len(out) > MAX_ROWS:
            raise BusinessError(f"한 번에 {MAX_ROWS}줄까지 올릴 수 있어요. 나눠서 올려 주세요.")
    return headers, out


@dataclass
class Match:
    """이름이 같은 다른 항목 (12/22): 검증 결과에서 내용을 나란히 보고 고른다."""

    code: str
    name: str
    detail: str  # 고객·규격·태그·상태 등
    url: str | None = None
    row: int | None = None  # 같은 파일의 앞 행에서 등록한 것이면 그 행 번호


@dataclass
class RowResult:
    row: Row
    action: str | None  # create / update
    code: str | None
    error: str | None
    name: str | None = None  # 올린 이름 (이름 칸이 있는 기준정보)
    matches: list[Match] = field(default_factory=list)


def _blank(v: Any) -> bool:
    return v is None or str(v).strip() == ""


def _apply(db: Session, spec: MasterSpec, row: Row, options: dict[str, bool]) -> tuple[str, Any]:
    fields = spec.excel_fields
    # 빈 Y/N 칸은 N이 아니다 (12/20): 수정이면 그대로 두고, 등록이면 기본값 (사용 = Y)
    blank = {f.name for f in fields if f.kind == "bool" and _blank(row.raw.get(f.name))}
    given = {k: v for k, v in row.raw.items() if k not in blank}
    partial = parse_row(db, spec, given, fields, partial=True)
    if spec.normalize is not None:
        partial = spec.normalize(db, partial)
    existing = find_by_key(db, spec, partial) if spec.key_fields else None
    if existing is not None:
        return "update", update_obj(db, spec, existing, partial)
    defaults = {f.name: f.default for f in fields if f.name in blank and f.default is not None}
    full = parse_row(db, spec, given | defaults, fields, partial=False)
    obj = create_obj(db, spec, full, options)
    if isinstance(obj, Upserted):  # 품목·구성품·라우팅 훅은 안에서 등록/수정을 정한다
        return obj.action, obj.obj
    return "create", obj


# 이름이 같아도 이 칸이 다르면 다른 항목으로 본다 (같은 고객 안·같은 창고 안 …)
MATCH_SCOPE = ("customer_id", "warehouse_id", "process_code", "type")
MAX_MATCHES = 5


def _match_values(db: Session, spec: MasterSpec, row: Row) -> dict[str, Any] | None:
    """이름과 범위 칸만 변환한다. 이름 칸이 없거나 변환이 안 되면 None."""
    if not hasattr(spec.model, "name"):
        return None
    fields = [f for f in spec.excel_fields if f.name == "name" or f.name in MATCH_SCOPE]
    if not any(f.name == "name" for f in fields):
        return None
    try:
        values = parse_row(db, spec, row.raw, fields, partial=True)
    except FieldErrors:
        return None
    name = values.get("name")
    return values if isinstance(name, str) and name.strip() else None


def _describe(db: Session, spec: MasterSpec, obj: Any) -> str:
    """비교용 내용 한 줄."""
    parts: list[str] = []
    if isinstance(obj, Item):
        if obj.customer_id and (c := db.get(Customer, obj.customer_id)):
            parts.append(f"고객 {c.name}")
        size = [obj.length, obj.width, obj.height]
        if any(v is not None for v in size):
            parts.append("×".join(f"{v:g}" if v is not None else "?" for v in size))
        parts.extend(rules.tags_of(obj))
        if obj.is_incomplete:
            parts.append("미완")
    else:
        for f in spec.list_fields:
            if f.name in ("code", "name"):
                continue
            text = ref_label(db, f, getattr(obj, f.name, None))
            if text not in ("", None, "—"):
                parts.append(f"{f.label} {text}")
    if getattr(obj, "is_active", True) is False:
        parts.append("사용 안 함")
    return " · ".join(str(p) for p in parts)


def _url(spec: MasterSpec, obj: Any) -> str | None:
    if isinstance(obj, Item):
        return f"/masterdata/items/{obj.id}"
    if isinstance(obj, Customer):
        return f"/masterdata/customers/{obj.code}"
    return f"/masterdata/{spec.key}/{ident(obj)}" if spec.screens else None


def _matches(
    db: Session,
    spec: MasterSpec,
    values: dict[str, Any],
    exclude: Any,
    made: dict[tuple[Any, ...], int],
) -> list[Match]:
    """같은 이름(대소문자·앞뒤 빈칸 무시)의 다른 항목. 같은 파일 앞 행에서 만든 것은 행 번호로."""
    m = spec.model
    name = values["name"].strip().lower()
    q = select(m).where(func.lower(func.trim(m.name)) == name)
    for col in MATCH_SCOPE:
        if values.get(col) is not None and hasattr(m, col):
            q = q.where(getattr(m, col) == values[col])
    if m is Item and spec.key.startswith("items-"):
        q = q.where(Item.category == spec.key.removeprefix("items-"))
    if spec.scope is not None:
        q = q.where(spec.scope(m))
    out: list[Match] = []
    for obj in db.scalars(q.limit(MAX_MATCHES + 1)):
        if obj is exclude:
            continue
        key = (type(obj), *(inspect(obj).identity or ()))
        out.append(
            Match(
                code=str(getattr(obj, "code", "") or ""),
                name=obj.name,
                detail=_describe(db, spec, obj),
                url=None if key in made else _url(spec, obj),
                row=made.get(key),
            )
        )
    return out[:MAX_MATCHES]


def run_import(
    db: Session, spec: MasterSpec, rows: list[Row], options: dict[str, bool]
) -> list[RowResult]:
    results: list[RowResult] = []
    made: dict[tuple[Any, ...], int] = {}  # 이 파일에서 새로 등록한 항목 → 행 번호
    for row in rows:
        sp = db.begin_nested()
        obj: Any = None
        try:
            action, obj = _apply(db, spec, row, options)
            db.flush()
            sp.commit()
            result = RowResult(row, action, str(getattr(obj, "code", "") or ""), None)
            if action == "create":
                made[(type(obj), *(inspect(obj).identity or ()))] = row.number
        except FieldErrors as e:
            sp.rollback()
            result = RowResult(row, None, None, "; ".join(e.errors.values()))
        except (BusinessError, NumberingError) as e:
            sp.rollback()
            msg = e.display() if isinstance(e, BusinessError) else str(e)
            result = RowResult(row, None, None, msg)
        except IntegrityError as e:
            sp.rollback()
            result = RowResult(row, None, None, f"저장할 수 없어요 (중복·참조 오류): {e.orig}")
        if (values := _match_values(db, spec, row)) is not None:
            result.name = values["name"].strip()
            result.matches = _matches(db, spec, values, obj if result.error is None else None, made)
        results.append(result)
    return results


def _match_text(r: RowResult) -> str:
    return "\n".join(
        f"{f'이 파일 {m.row}행' if m.row else m.code} {m.name}"
        + (f" ({m.detail})" if m.detail else "")
        for m in r.matches
    )


def error_workbook(headers: list[str], results: list[RowResult]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "오류"
    ws.append(["행", "오류", "이름이 같은 항목", *headers])
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in results:
        if r.error:
            ws.append([r.row.number, r.error, _match_text(r), *r.row.cells])
            ws.cell(row=ws.max_row, column=2).fill = ERROR_FILL
    ws.column_dimensions["B"].width = 60
    ws.column_dimensions["C"].width = 50
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


__all__ = ["RowResult", "error_workbook", "read_rows", "rules", "run_import", "template"]
