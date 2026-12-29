"""기준정보 공통 화면(목록·등록·수정)과 엑셀 일괄 등록."""

import io
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import files
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import NotFoundError
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import Equipment
from app.web.erp.masters import excel
from app.web.erp.masters.engine import (
    Field,
    FieldErrors,
    MasterSpec,
    code_options,
    create_obj,
    detail_options,
    form_values,
    ident,
    load,
    parse_row,
    record_change,
    ref_label,
    ref_options,
    search_query,
    update_obj,
)
from app.web.erp.masters.specs import SPECS
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/masterdata")
PAGE_SIZE = 50
# 보기 줄 수 (12/18): 목록 검색줄에서 고른다. 고른 값은 쿠키로 기억해 기준정보 목록에 같이 쓴다
ROW_CHOICES = (20, 50, 100, 200)
ROWS_COOKIE = "gp-rows"


def page_size(request: Request, size: int | None = None) -> int:
    """이번 목록의 줄 수: 주소의 size → 쿠키 → 기본 50. 정한 값(20·50·100·200)만 받는다."""
    if size is None:
        raw = request.cookies.get(ROWS_COOKIE, "")
        size = int(raw) if raw.isdigit() else None
    return size if size in ROW_CHOICES else PAGE_SIZE


def get_spec(key: str) -> MasterSpec:
    spec = SPECS.get(key)
    if spec is None:
        raise NotFoundError("없는 기준정보 화면이에요.")
    return spec


def require_perm(auth: AuthInfo, *codes: str) -> None:
    """codes 중 하나라도 있으면 통과 (예: 조회 권한 또는 처리 권한)."""
    if not auth.can_any(*codes):
        raise ForbiddenError()


def can_edit(auth: AuthInfo, spec: MasterSpec) -> bool:
    return auth.can(spec.edit_perm) and (spec.read_perm is None or auth.can(spec.read_perm))


def require_edit(auth: AuthInfo, spec: MasterSpec) -> None:
    if not can_edit(auth, spec):
        raise ForbiddenError()


def field_options(db: Session, fields: list[Field]) -> dict[str, list[tuple[str, str]]]:
    """선택 칸 목록: choice / code / ref(datalist)."""
    out: dict[str, list[tuple[str, str]]] = {}
    for f in fields:
        if f.kind == "choice":
            out[f.name] = list((f.choices or {}).items())
        elif f.kind == "code":
            out[f.name] = code_options(db, f.code_type or "")
        elif f.kind == "ref":
            out[f.name] = ref_options(db, f)
        elif f.kind == "multi":
            out[f.name] = detail_options(db, f.detail_of or "")
    return out


def flash_redirect(url: str, msg: str) -> Response:
    sep = "&" if "?" in url else "?"
    return RedirectResponse(f"{url}{sep}msg={quote(msg)}", status_code=303)


# ================================================================ 목록


@router.get("")
def index(request: Request, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, "masterdata.view")
    return render(
        templates,
        request,
        "masters/index.html",
        {"page_title": "기준 전체", "specs": [s for s in SPECS.values() if s.screens]},
    )


# 엑셀 일괄 등록 화면의 묶음: 기준정보 메뉴의 대장 이름과 같게 (12/22)
IMPORT_PARTS = (
    "품목 대장",
    "거래처 대장",
    "공정 대장",
    "설비 대장",
    "금형 대장",
    "단가 관리",
    "창고 대장",
    "기타",
)
_PART_OF = {
    "customers": "거래처 대장",
    "customer-contacts": "거래처 대장",
    "customer-addresses": "거래처 대장",
    "customer-accounts": "거래처 대장",
    "customer-managers": "거래처 대장",
    "partners": "거래처 대장",
    "processes": "공정 대장",
    "process-details": "공정 대장",
    "routing-templates": "공정 대장",
    "process-materials": "공정 대장",
    "process-rates": "단가 관리",
    "outsource-rates": "단가 관리",
    "equipment": "설비 대장",
    "assets": "금형 대장",
    "plate-assets": "금형 대장",
    "die-rates": "단가 관리",
    "plate-tool-rates": "단가 관리",
    "prep-rates": "단가 관리",
    "sheet-prices": "단가 관리",
    "material-prices": "단가 관리",
    "accessory-prices": "단가 관리",
    "warehouses": "창고 대장",
    "locations": "창고 대장",
    "components": "품목 대장",
    "routing": "품목 대장",
}


def import_part(spec: MasterSpec) -> str:
    if spec.key.startswith("items-"):
        return "품목 대장"
    return _PART_OF.get(spec.key, "기타")


def import_home(spec: MasterSpec) -> str:
    """등록 결과를 확인할 기준정보 화면 (전용 화면이 있는 품목·고객 하위 정보는 그 화면)."""
    if spec.key.startswith("items-"):
        return f"/masterdata/items?category={spec.key.removeprefix('items-')}"
    if spec.key in ("components", "routing"):
        return "/masterdata/items"
    if spec.key.startswith("customer-"):
        return "/masterdata/customers"
    return f"/masterdata/{spec.key}"


@router.get("/import")
def import_index(
    request: Request, key: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """왼쪽에서 항목을 고르면 오른쪽에서 양식 내려받기 → 올리기 → 검증 → 등록 (12/22)."""
    require_perm(auth, "masterdata.view")
    specs = [s for s in SPECS.values() if can_edit(auth, s)]
    groups = [(p, [s for s in specs if import_part(s) == p]) for p in IMPORT_PARTS]
    spec = next((s for s in specs if s.key == key), None)
    return render(
        templates,
        request,
        "masters/import_index.html",
        {
            "page_title": "엑셀 일괄 등록",
            "groups": [(p, ss) for p, ss in groups if ss],
            "spec": spec,
            "home": import_home(spec) if spec else None,
            "result": None,
        },
    )


@router.get("/{key}")
def list_page(
    request: Request,
    key: str,
    db: DB,
    q: str | None = None,
    inactive: bool = False,
    page: int = 1,
    size: int | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    spec = get_spec(key)
    if not spec.screens:
        raise NotFoundError("이 기준정보는 전용 화면에서 관리해요.")
    require_perm(auth, spec.view_perm)
    stmt = search_query(spec, q, inactive)
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    page, size = max(page, 1), page_size(request, size)
    objs = db.scalars(stmt.limit(size).offset((page - 1) * size)).all()
    rows = [
        {
            "ident": ident(o),
            "cells": [ref_label(db, f, getattr(o, f.name)) for f in spec.list_fields],
            "raw": [getattr(o, f.name) for f in spec.list_fields],
            "active": getattr(o, "is_active", True),
        }
        for o in objs
    ]
    return render(
        templates,
        request,
        "masters/list.html",
        {
            "page_title": spec.title,
            "spec": spec,
            "rows": rows,
            "q": q or "",
            "inactive": inactive,
            "page": page,
            "pages": max((total + size - 1) // size, 1),
            "size": size,
            "total": total,
            "can_edit": can_edit(auth, spec),
            # v2: 탭이 아닌 목록(코드표 등)도 상세를 오른쪽 패널로 연다
            "panel_base": f"/masterdata/{spec.key}",
            "panel_label": spec.title,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


# ================================================================ 엑셀 일괄 등록


def _options(spec: MasterSpec, data: dict[str, Any]) -> dict[str, bool]:
    return {k: data.get(k) in ("on", "true", "1") for k in spec.import_options}


@router.get("/{key}/import")
def import_page(request: Request, key: str, auth: AuthInfo = Depends(current_auth)) -> Response:
    spec = get_spec(key)
    require_edit(auth, spec)
    return render(
        templates,
        request,
        "masters/import.html",
        {
            "page_title": f"{spec.title} 엑셀 일괄 등록",
            "spec": spec,
            "home": import_home(spec),
            "result": None,
        },
        block=_import_block(request),
    )


def _import_block(request: Request) -> str:
    """엑셀 일괄 등록 화면의 오른쪽 칸(#import-pane)만 바꾸는 요청이면 그 칸만 그린다."""
    return "pane" if request.headers.get("HX-Target") == "import-pane" else "content"


@router.get("/{key}/import/template.xlsx")
def import_template(key: str, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    spec = get_spec(key)
    require_edit(auth, spec)
    data = excel.template(db, spec)
    return _xlsx(data, f"{spec.title}_양식.xlsx")


def _xlsx(data: bytes, filename: str) -> Response:
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


def _validate(db: Session, spec: MasterSpec, file_id: int, options: dict[str, bool]):
    obj, fh = files.open_for_download(db, file_id, purpose="엑셀 일괄 등록")
    if obj.category != "import":
        raise NotFoundError("일괄 등록 파일이 아니에요.")
    with fh:
        headers, rows = excel.read_rows(spec, fh.read())
    return headers, excel.run_import(db, spec, rows, options)


def _summary(results: list[excel.RowResult]) -> dict[str, int]:
    return {
        "total": len(results),
        "create": sum(1 for r in results if r.action == "create"),
        "update": sum(1 for r in results if r.action == "update"),
        "error": sum(1 for r in results if r.error),
    }


@router.post("/{key}/import")
def import_upload(
    request: Request,
    key: str,
    db: DB,
    upload: UploadFile = File(...),
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """올린 파일을 저장하고 검증만 한다 (저장 내용은 되돌림)."""
    spec = get_spec(key)
    require_edit(auth, spec)
    stored = files.store(
        db, upload.file, upload.filename or "upload.xlsx", "import", upload.content_type
    )
    options = _options(spec, data)
    sp = db.begin_nested()
    try:
        _, results = _validate(db, spec, stored.id, options)
    finally:
        sp.rollback()
    return _import_result(request, spec, stored.id, options, results, confirmed=False)


@router.post("/{key}/import/confirm")
def import_confirm(
    request: Request,
    key: str,
    db: DB,
    file_id: int = Form(...),
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """검증을 다시 하고, 오류가 없을 때만 모두 등록한다 (전부 아니면 전무)."""
    spec = get_spec(key)
    require_edit(auth, spec)
    options = _options(spec, data)
    sp = db.begin_nested()
    _, results = _validate(db, spec, file_id, options)
    if any(r.error for r in results):
        sp.rollback()
        return _import_result(request, spec, file_id, options, results, confirmed=False)
    sp.commit()
    return _import_result(request, spec, file_id, options, results, confirmed=True)


def _import_result(
    request: Request,
    spec: MasterSpec,
    file_id: int,
    options: dict[str, bool],
    results: list[excel.RowResult],
    *,
    confirmed: bool,
) -> Response:
    return render(
        templates,
        request,
        "masters/import.html",
        {
            "page_title": f"{spec.title} 엑셀 일괄 등록",
            "spec": spec,
            "home": import_home(spec),
            "result": {
                "file_id": file_id,
                "options": options,
                "summary": _summary(results),
                "errors": [r for r in results if r.error][:200],
                # 오류는 아니지만 이름이 같은 항목이 있는 행: 내용을 보고 확인한다 (12/22)
                "checks": [r for r in results if not r.error and r.matches][:200],
                "confirmed": confirmed,
            },
        },
        block=_import_block(request),
        toast=f"{len(results)}건을 등록했어요" if confirmed else None,
    )


@router.get("/{key}/import/errors.xlsx")
def import_errors(
    request: Request,
    key: str,
    file_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    spec = get_spec(key)
    require_edit(auth, spec)
    options = {k: request.query_params.get(k) == "1" for k in spec.import_options}
    sp = db.begin_nested()
    try:
        headers, results = _validate(db, spec, file_id, options)
    finally:
        sp.rollback()
    return _xlsx(excel.error_workbook(headers, results), f"{spec.title}_오류목록.xlsx")


# ================================================================ 등록·수정


def _form_page(
    request: Request,
    db: Session,
    spec: MasterSpec,
    *,
    obj: Any = None,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    fields = spec.form_fields
    if values is None:
        values = (
            form_values(db, spec, obj)
            if obj is not None
            else {f.name: "" if f.default is None else str(f.default) for f in fields}
        )
    return render(
        templates,
        request,
        "masters/form.html",
        {
            "page_title": f"{spec.title} {'수정' if obj is not None else '등록'}",
            "spec": spec,
            "fields": fields,
            "obj": obj,
            "ident": ident(obj) if obj is not None else None,
            "values": values,
            "errors": errors or {},
            "options": field_options(db, fields),
            "panel_base": f"/masterdata/{spec.key}",
            "panel_label": spec.title,
            "detail": (
                spec.detail_context(db, obj)
                if obj is not None and spec.detail_context is not None
                else {}
            ),
        },
        status_code=status_code,
        block="form" if errors else "content",
    )


@router.get("/{key}/new")
def new_form(
    request: Request, key: str, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    spec = get_spec(key)
    require_edit(auth, spec)
    return _form_page(request, db, spec)


@router.post("/{key}/new")
def create(
    request: Request,
    key: str,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    spec = get_spec(key)
    require_edit(auth, spec)
    try:
        values = parse_row(db, spec, data, spec.form_fields, partial=False)
        obj = create_obj(db, spec, values)
    except FieldErrors as e:
        return _form_page(request, db, spec, values=data, errors=e.errors, status_code=422)
    db.flush()
    return flash_redirect(f"/masterdata/{key}/{ident(obj)}", "created")


@router.get("/{key}/{id_}")
def edit_form(
    request: Request, key: str, id_: str, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    spec = get_spec(key)
    require_perm(auth, spec.view_perm)
    return _form_page(request, db, spec, obj=load(db, spec, id_))


@router.post("/{key}/{id_}")
def update(
    request: Request,
    key: str,
    id_: str,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    spec = get_spec(key)
    require_edit(auth, spec)
    obj = load(db, spec, id_)
    fields = [f for f in spec.form_fields if not f.readonly_on_edit]
    try:
        values = parse_row(db, spec, data, fields, partial=False)
        update_obj(db, spec, obj, values)
    except FieldErrors as e:
        merged = form_values(db, spec, obj) | data
        return _form_page(
            request, db, spec, obj=obj, values=merged, errors=e.errors, status_code=422
        )
    return flash_redirect(f"/masterdata/{key}/{id_}", "saved")


@router.post("/{key}/{id_}/active")
def toggle_active(
    key: str, id_: str, db: DB, active: bool = Form(...), auth: AuthInfo = Depends(current_auth)
) -> Response:
    spec = get_spec(key)
    require_edit(auth, spec)
    obj = load(db, spec, id_)
    if active and isinstance(obj, Equipment):  # 되돌릴 때 관리번호가 이미 쓰이면 막는다 (12/17)
        svc.check_equipment_numbers(db, {"is_active": True}, obj)
    if obj.is_active != active:
        obj.is_active = active  # 삭제하지 않고 사용 여부로 끈다 (N4)
        record_change(db, spec, obj, "activate" if active else "deactivate")
    return flash_redirect(f"/masterdata/{key}/{id_}", "activated" if active else "deactivated")
