"""엑셀 일괄 등록: 양식 내려받기 → 올리기 → 검증(오류 목록) → 확정 (개발 계획 F8, M1).

- 검증과 확정은 같은 코드로 돈다. 검증은 마지막에 되돌리고(rollback), 확정은 커밋한다.
- 한 줄이라도 오류가 있으면 확정하지 않는다 (전부 아니면 전무). 줄마다 savepoint로 오류를 모은다.
- 같은 키(코드 등)가 있으면 수정, 없으면 등록. 수정할 때 빈 칸은 바꾸지 않는다.
"""

import io
from dataclasses import dataclass
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import BusinessError
from app.core.numbering import NumberingError
from app.domain.masterdata import rules
from app.web.erp.masters.engine import (
    Field,
    FieldErrors,
    MasterSpec,
    Upserted,
    code_options,
    create_obj,
    detail_options,
    find_by_key,
    parse_row,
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
            opts = detail_options(db, f.detail_of or "")
            return "코드나 이름, 쉼표로 여러 개: " + ", ".join(f"{c}({n})" for c, n in opts)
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
        if f.kind in ("text", "textarea", "code", "ref", "choice", "time"):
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
class RowResult:
    row: Row
    action: str | None  # create / update
    code: str | None
    error: str | None


def _blank(v: Any) -> bool:
    return v is None or str(v).strip() == ""


def _apply(db: Session, spec: MasterSpec, row: Row, options: dict[str, bool]) -> tuple[str, Any]:
    fields = spec.excel_fields
    # 빈 Y/N 칸은 N이 아니다 (12/20): 수정이면 그대로 두고, 등록이면 기본값 (사용 = Y)
    blank = {f.name for f in fields if f.kind == "bool" and _blank(row.raw.get(f.name))}
    given = {k: v for k, v in row.raw.items() if k not in blank}
    partial = parse_row(db, spec, given, fields, partial=True)
    existing = find_by_key(db, spec, partial) if spec.key_fields else None
    if existing is not None:
        return "update", update_obj(db, spec, existing, partial)
    defaults = {f.name: f.default for f in fields if f.name in blank and f.default is not None}
    full = parse_row(db, spec, given | defaults, fields, partial=False)
    obj = create_obj(db, spec, full, options)
    if isinstance(obj, Upserted):  # 품목·구성품·라우팅 훅은 안에서 등록/수정을 정한다
        return obj.action, obj.obj
    return "create", obj


def run_import(
    db: Session, spec: MasterSpec, rows: list[Row], options: dict[str, bool]
) -> list[RowResult]:
    results: list[RowResult] = []
    for row in rows:
        sp = db.begin_nested()
        try:
            action, obj = _apply(db, spec, row, options)
            db.flush()
            sp.commit()
            results.append(RowResult(row, action, str(getattr(obj, "code", "") or ""), None))
        except FieldErrors as e:
            sp.rollback()
            results.append(RowResult(row, None, None, "; ".join(e.errors.values())))
        except (BusinessError, NumberingError) as e:
            sp.rollback()
            msg = e.display() if isinstance(e, BusinessError) else str(e)
            results.append(RowResult(row, None, None, msg))
        except IntegrityError as e:
            sp.rollback()
            results.append(
                RowResult(row, None, None, f"저장할 수 없어요 (중복·참조 오류): {e.orig}")
            )
    return results


def error_workbook(headers: list[str], results: list[RowResult]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "오류"
    ws.append(["행", "오류", *headers])
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in results:
        if r.error:
            ws.append([r.row.number, r.error, *r.row.cells])
            ws.cell(row=ws.max_row, column=2).fill = ERROR_FILL
    ws.column_dimensions["B"].width = 60
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


__all__ = ["RowResult", "error_workbook", "read_rows", "rules", "run_import", "template"]
