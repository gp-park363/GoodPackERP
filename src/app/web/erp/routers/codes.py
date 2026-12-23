"""코드표 (12/15): 종류를 고르고 그 종류의 코드를 표에서 바로 추가·수정·뺀다.
코드는 품목 칸에 글자로 저장되므로 만든 뒤에는 바꾸지 않는다 (이름·정렬·사용·비고만).
엑셀 일괄 등록은 기준정보 공통 화면 (/masterdata/codes/import) 그대로."""

import re
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.audit import snapshot
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as perm
from app.domain.masterdata import rules
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import CodeValue
from app.web.erp.masters.specs import CODES, SPECS
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/masterdata/codes")
CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]*$")


def _type(code_type: str | None) -> str:
    if code_type in rules.CODE_TYPES:
        return code_type  # type: ignore[return-value]
    return next(iter(rules.CODE_TYPES))


def _rows(db: Session, code_type: str) -> list[CodeValue]:
    return list(
        db.scalars(
            select(CodeValue)
            .where(CodeValue.type == code_type)
            .order_by(CodeValue.sort_order, CodeValue.code)
        )
    )


def code_usage(db: Session, code_type: str, code: str) -> int:
    """이 코드를 쓰는 기준정보 행 수 (품목 지종·골·분류, 자산 구분 등)."""
    seen: set[tuple[Any, str]] = set()
    total = 0
    for spec in SPECS.values():
        for f in spec.fields:
            if f.kind != "code" or f.code_type != code_type or (spec.model, f.name) in seen:
                continue
            seen.add((spec.model, f.name))
            col = getattr(spec.model, f.name, None)
            if col is not None:
                total += db.scalar(select(func.count()).where(col == code)) or 0
    return total


def _page(
    request: Request, db: Session, auth: AuthInfo, code_type: str, toast: str | None = None
) -> Response:
    return render(
        templates,
        request,
        "masters/codes.html",
        {
            "page_title": CODES.title,
            "spec": CODES,
            "types": rules.CODE_TYPES,
            "code_type": code_type,
            "rows": _rows(db, code_type),
            "code_width": svc.code_width(db, code_type),
            "counts": dict(
                db.execute(select(CodeValue.type, func.count()).group_by(CodeValue.type)).all()
            ),
            "can_edit": auth.can(perm.CODE_EDIT),
            "panel_base": "/masterdata/codes",
            "panel_label": CODES.title,
        },
        toast=toast,
        block="code_table" if request.headers.get("HX-Target") == "code-table" else "content",
    )


def _get(db: Session, code_type: str, code: str) -> CodeValue:
    cv = db.get(CodeValue, (code_type, code))
    if cv is None:
        raise NotFoundError("코드를 찾을 수 없어요.")
    return cv


def _int(v: Any) -> int:
    s = str(v or "").strip()
    if not s:
        return 0
    if not s.lstrip("-").isdigit():
        raise BusinessError("정렬은 숫자로 넣어 주세요.")
    return int(s)


@router.get("")
def codes_page(
    request: Request, db: DB, type: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, CODES.view_perm)
    return _page(request, db, auth, _type(type))


@router.post("/{code_type}/rows")
def add_code(
    request: Request,
    code_type: str,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.CODE_EDIT)
    if code_type not in rules.CODE_TYPES:
        raise NotFoundError("코드 종류를 찾을 수 없어요.")
    code = str(data.get("code") or "").strip().upper()
    name = str(data.get("name") or "").strip()
    if not CODE_RE.match(code):
        raise BusinessError("코드는 영문 대문자·숫자로 넣어 주세요.")
    code = svc.pad_code(db, code_type, code)  # 자리수가 모자라면 뒤에 0 (12/23)
    if not name:
        raise BusinessError("이름을 넣어 주세요.")
    if db.get(CodeValue, (code_type, code)) is not None:
        raise BusinessError(f"{rules.CODE_TYPES[code_type]}에 코드 {code}이(가) 이미 있어요.")
    cv = CodeValue(
        type=code_type,
        code=code,
        name=name,
        sort_order=_int(data.get("sort_order")),
        note=str(data.get("note") or "").strip() or None,
        is_active=True,
    )
    db.add(cv)
    db.flush()
    audit.record(db, "create", "code_value", after=snapshot(cv), summary=f"{code_type}:{code}")
    return _page(request, db, auth, code_type, toast=f"코드 {code}을(를) 추가했어요")


@router.post("/{code_type}/rows/{code}")
def update_code(
    request: Request,
    code_type: str,
    code: str,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.CODE_EDIT)
    cv = _get(db, code_type, code)
    name = str(data.get("name") or "").strip()
    if not name:
        raise BusinessError("이름을 넣어 주세요.")
    before = snapshot(cv)
    cv.name = name
    cv.sort_order = _int(data.get("sort_order"))
    cv.is_active = data.get("is_active") == "on"
    cv.note = str(data.get("note") or "").strip() or None
    db.flush()
    audit.record(
        db, "update", "code_value", before=before, after=snapshot(cv), summary=f"{code_type}:{code}"
    )
    return _page(request, db, auth, code_type, toast="코드를 고쳤어요")


@router.post("/{code_type}/rows/{code}/delete")
def delete_code(
    request: Request,
    code_type: str,
    code: str,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.CODE_EDIT)
    cv = _get(db, code_type, code)
    if used := code_usage(db, code_type, code):
        raise BusinessError(
            f"코드 {code}은(는) 기준정보 {used}건에서 쓰고 있어 뺄 수 없어요.",
            "'사용'을 끄면 더는 고를 수 없어요.",
        )
    before = snapshot(cv)
    db.delete(cv)
    db.flush()
    audit.record(db, "delete", "code_value", before=before, summary=f"{code_type}:{code}")
    return _page(request, db, auth, code_type, toast=f"코드 {code}을(를) 뺐어요")
