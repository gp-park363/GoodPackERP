"""고객 상세의 담당·납품 주소·계좌·관리 담당 (12/21 기준정보 회의): 줄 추가·수정·빼기.
칸 정의는 specs.CUSTOMER_PARTS (엑셀 일괄 등록과 같이 쓴다)."""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app.core import audit
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import permissions as perm
from app.domain.masterdata.models import Customer
from app.web.erp.masters.engine import (
    MasterSpec,
    audit_label,
    create_obj,
    find_by_key,
    parse_row,
    update_obj,
)
from app.web.erp.masters.specs import CUSTOMER_PARTS, customer_part
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/masterdata/customers/{customer_id}/parts/{part}")


def _target(db: DB, auth: AuthInfo, customer_id: int, part: str) -> tuple[Customer, MasterSpec]:
    cust, spec = db.get(Customer, customer_id), CUSTOMER_PARTS.get(part)
    if cust is None or spec is None:
        raise NotFoundError("고객을 찾을 수 없어요.")
    if spec.read_perm and not auth.can(spec.read_perm):
        raise ForbiddenError()
    return cust, spec


def _row(db: DB, cust: Customer, spec: MasterSpec, row_id: int) -> Any:
    obj = db.get(spec.model, row_id)
    if obj is None or obj.customer_id != cust.id:
        raise NotFoundError(f"{spec.title}을(를) 찾을 수 없어요.")
    return obj


def _values(db: DB, cust: Customer, spec: MasterSpec, data: dict[str, Any]) -> dict[str, Any]:
    fields = [f for f in spec.form_fields if f.name != "customer_id"]
    return parse_row(db, spec, data, fields, partial=False) | {"customer_id": cust.id}


def _section(request: Request, db: DB, cust: Customer, part: str, toast: str) -> Response:
    db.flush()
    return render(
        templates,
        request,
        "masters/_customer_part.html",
        {"obj": cust, "part": customer_part(db, cust, part)},
        toast=toast,
    )


@router.post("")
def add(
    request: Request,
    customer_id: int,
    part: str,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.PARTY_EDIT)
    cust, spec = _target(db, auth, customer_id, part)
    values = _values(db, cust, spec, data)
    if part == "managers" and find_by_key(db, spec, values) is not None:
        raise BusinessError("이미 관리 담당으로 넣은 사람이에요.")
    create_obj(db, spec, values)
    return _section(request, db, cust, part, "추가했어요")


@router.post("/{row_id}")
def update(
    request: Request,
    customer_id: int,
    part: str,
    row_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.PARTY_EDIT)
    cust, spec = _target(db, auth, customer_id, part)
    if part == "managers":
        raise BusinessError("관리 담당은 빼고 다시 추가해 주세요.")
    update_obj(db, spec, _row(db, cust, spec, row_id), _values(db, cust, spec, data))
    return _section(request, db, cust, part, "저장했어요")


@router.post("/{row_id}/delete")
def delete(
    request: Request,
    customer_id: int,
    part: str,
    row_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.PARTY_EDIT)
    cust, spec = _target(db, auth, customer_id, part)
    obj = _row(db, cust, spec, row_id)
    entity, before, label = spec.model.__tablename__, audit.snapshot(obj), audit_label(spec, obj)
    db.delete(obj)
    audit.record(db, "delete", entity, row_id, before=before, summary=label)
    return _section(request, db, cust, part, "뺐어요")
