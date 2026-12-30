"""견적 화면 (12/29 흐름 개편 2단계, 개발 현황 14.3.1·14.3.3·14.7.1).

- 견적 등록: 업체 + 박스 줄(제품명·박스 유형·원지/원단·장×폭×고·특이사항) + 파일 첨부(일러스트)
  + 「칼선 의뢰 함께」.
- 견적 한 화면: 기본 · 박스 · 칼선 · 파일 · 견적 시트(안 카드 나란히, 첫 안과 다른 칸 표시) ·
  확정(팝업: 안 고르기 + 박스마다 수량). 칸마다 바로 저장하지 않고 카드마다 [저장] 한 번.
- 옛 견적(견적 줄로 만든 견적)은 2-3까지 옛 화면(quotes._detail)으로 연다.
- 고객 발주 전환 (3a, 14.13): 확정 견적 + 안마다 확정 칼선 안 + 납기 → 고객 발주(등록).

quotes 라우터보다 먼저 등록한다 (같은 주소 /sales/quotes/{id}/… 를 여기서 먼저 받는다).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote as urlquote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.calc import quote as quote_calc
from app.core import files as core_files
from app.core import setting
from app.core.auth.permissions import DATA_PRICE
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import dielines
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Process, ProcessDetail
from app.domain.sales import design_files as dfiles
from app.domain.sales import order_convert as oc
from app.domain.sales import permissions as perm
from app.domain.sales import prep, rules
from app.domain.sales import quote_sheet as qs
from app.domain.sales import request as req_svc
from app.domain.sales import service as svc
from app.domain.sales.models import Quote, QuoteOption, QuoteOptionBox, SalesOrder
from app.web.erp.masters.engine import FieldErrors, display_value, parse_row
from app.web.erp.routers import quotes as old
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.routers.requests import DIE_FIELDS
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/quotes")

BOX_ROWS = 2  # 등록 화면 처음 박스 수 (12/30: 둘)
TABS = ("info", "boxes", "files", "sheet")  # 견적 화면 탭 (12/30): 기본 정보·박스·파일·견적 시트
TIER_BOXES = 3  # 수량 구간 칸 수 (12/30: [ ] [ ] [ ], 처음 값 = 설정 기본값)
PROCESS_BLANKS = 2  # 안 공정 표 아래 빈 줄 (더하기)


def _quote(db: Session, quote_id: int) -> Quote:
    return old._quote(db, quote_id)


# ================================================================ 입력 읽기


def _int(v: Any, what: str) -> int | None:
    s = str(v or "").replace(",", "").strip()
    if not s:
        return None
    if not s.lstrip("-").isdigit():
        raise BusinessError(f"{what}은(는) 정수로 넣어 주세요: {s}")
    return int(s)


def _dec(v: Any, what: str) -> Decimal | None:
    s = str(v or "").replace(",", "").strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation as e:
        raise BusinessError(f"{what}은(는) 숫자로 넣어 주세요: {s}") from e


def _box_rows(data: dict[str, Any], prefix: str = "box") -> dict[str, dict[str, Any]]:
    """box-<키>-<칸> → {키: {칸: 값}} (키 = 견적 박스 id 또는 new1 …)."""
    out: dict[str, dict[str, Any]] = {}
    for k, v in data.items():
        if not k.startswith(prefix + "-"):
            continue
        _, key, field = k.split("-", 2)
        if field in qs.BOX_FIELDS or field in qs.PAPER_FIELDS:
            out.setdefault(key, {})[field] = v
    return out


def _filled(row: dict[str, Any]) -> bool:
    return qs.box_filled(row)


def _paper_choices(db: Session) -> dict[str, list[tuple[str, str]]]:
    """박스 원지·원단 고르기 (12/30): 원지 = 분류 P, 원단 = 분류 S (사용 중)."""
    rows = db.execute(
        select(Item.category, Item.code, Item.name)
        .where(Item.category.in_(("P", "S")), Item.is_active.is_(True))
        .order_by(Item.name)
    ).all()
    return {
        "paper_item_id": [(c, n) for cat, c, n in rows if cat == "P"],
        "board_item_id": [(c, n) for cat, c, n in rows if cat == "S"],
    }


def _tier_inputs(db: Session, text: str | None) -> list[str]:
    """수량 구간 칸 값: 견적 값(없으면 설정 기본값)을 칸 수만큼 (모자라면 빈 칸)."""
    try:
        qtys = quote_calc.parse_tiers(text or setting.get(db, setting.QUOTE_TIERS))
    except ValueError:
        qtys = []
    vals = [f"{n:,}" for n in qtys[:TIER_BOXES]]
    return vals + [""] * (TIER_BOXES - len(vals))


def _join_tiers(data: dict[str, Any]) -> dict[str, Any]:
    """tier-1 … tier-3 칸 → default_tiers 글 (비우면 설정 기본값)."""
    keys = [f"tier-{i}" for i in range(1, TIER_BOXES + 1)]
    if not any(k in data for k in keys):
        return data
    parts = [str(data.get(k) or "").replace(",", "").strip() for k in keys]
    return {**data, "default_tiers": " ".join(p for p in parts if p)}


def _sheet_choices(db: Session) -> list[tuple[str, str]]:
    rows = db.execute(
        select(Item.code, Item.name)
        .where(Item.category.in_(("P", "S")), Item.is_active.is_(True))
        .order_by(Item.category, Item.name)
    ).all()
    return [(c, n) for c, n in rows]


def _item_id(db: Session, code: Any, what: str) -> int | None:
    s = str(code or "").strip()
    if not s:
        return None
    it = db.scalar(select(Item).where(Item.code == s))
    if it is None or it.category not in ("P", "S"):
        raise BusinessError(f"{what}은(는) 원지·원단 목록에서 골라 주세요: {s}")
    return it.id


def _option_values(db: Session, data: dict[str, Any]) -> dict[str, Any]:
    v: dict[str, Any] = {"name": data.get("name", "")}
    pt = str(data.get("production_type") or "").strip() or None
    if pt is not None and pt not in md_rules.PRODUCTION_TYPE:
        raise BusinessError("원지·원단 조합을 목록에서 골라 주세요.")
    v["production_type"] = pt
    v["sabari"] = bool(data.get("sabari"))
    v["sheet_item_id"] = _item_id(db, data.get("sheet_item"), "원지/원단")
    v["liner_item_id"] = _item_id(db, data.get("liner_item"), "합지 원단")
    for k, label in (
        ("sheet_length", "시트 장"),
        ("sheet_width", "시트 폭"),
        ("liner_length", "합지 원단 장"),
        ("liner_width", "합지 원단 폭"),
        ("front_colors", "앞 도수"),
        ("front_spot", "앞 별색"),
        ("back_colors", "뒤 도수"),
        ("back_spot", "뒤 별색"),
    ):
        v[k] = _int(data.get(k), label)
    pm = str(data.get("print_method") or "").strip() or None
    v["print_method"] = pm
    v["plate_type"] = str(data.get("plate_type") or "CTP")
    for k, label in (
        ("sheet_price", "시트 단가"),
        ("liner_price", "합지 원단 단가"),
        ("plate_price", "판 단가"),
        ("freight", "운송비"),
    ):
        d = _dec(data.get(k), label)
        if d is not None:
            v[k] = d
    v["note"] = str(data.get("note") or "").strip() or None
    return v


def _option_boxes(data: dict[str, Any]) -> list[tuple[int, int]]:
    out = []
    for k, val in data.items():
        if k.startswith("up-") and k[3:].isdigit():
            out.append((int(k[3:]), _int(val, "조") or 0))
    return out


def _option_processes(data: dict[str, Any]) -> list[dict[str, Any]]:
    """p-<n>-code/detail/item/out/loss/price, p-<n>-del 이면 뺀다. n 순서대로."""
    keys = sorted({int(k.split("-")[1]) for k in data if k.startswith("p-") and k.count("-") >= 2})
    rows = []
    for n in keys:
        if data.get(f"p-{n}-del"):
            continue
        code = str(data.get(f"p-{n}-code") or "").strip()
        if not code:
            continue
        rows.append(
            {
                "process_code": code,
                "process_detail_id": _int(data.get(f"p-{n}-detail"), "세부 공정"),
                "item_id": _int(data.get(f"p-{n}-item"), "공정 대상"),
                "is_outsourced": bool(data.get(f"p-{n}-out")),
                "loss_rate": _dec(data.get(f"p-{n}-loss"), "로스율"),
                "unit_price": _dec(data.get(f"p-{n}-price"), "공정 단가"),
            }
        )
    return rows


# ================================================================ 화면


def _sheet_ctx(db: Session, q: Quote, auth: AuthInfo) -> dict[str, Any]:
    offered = [o for o in q.options if not o.excluded]
    base = offered[0] if offered else None
    ds = dielines.of_quote(db, q.id)
    return {
        "page_title": q.code,
        "q": q,
        "rules": rules,
        "rules_md": md_rules,
        "qs": qs,
        "box_types": qs.box_types(db),
        "box_size": md.box_size_text,
        "base": base,
        "diff": {o.id: qs.differs(base, o) if base and o is not base else set() for o in q.options},
        "warnings": {o.id: qs.option_warnings(db, o) for o in q.options},
        "proc_rates": {o.id: qs.process_rates(db, o) for o in q.options},
        "tier_qtys": qs.tier_qtys(db, q),
        "tiers_default": svc.quote_tiers(db, q),
        "tier_price": qs.tier_price,
        "processes": db.execute(select(Process.code, Process.name).order_by(Process.code)).all(),
        "details": db.execute(
            select(ProcessDetail.id, ProcessDetail.process_code, ProcessDetail.name).order_by(
                ProcessDetail.process_code, ProcessDetail.id
            )
        ).all(),
        "process_blanks": PROCESS_BLANKS,
        "sheet_choices": _sheet_choices(db),
        "prep_labels": prep.labels(db),
        "prep_kinds": prep.kinds(db),
        "files": qs.files(db, q),
        "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
        "dieline": ds,
        "die_request": req_svc.active_request_of_quote(db, q.id, "die"),
        "versions": svc.quote_versions(db, q.id),
        "fields": old.EDIT_FIELDS,
        "values": {f.name: display_value(db, f, getattr(q, f.name)) for f in old.EDIT_FIELDS},
        "tier_inputs": _tier_inputs(db, q.default_tiers),
        "paper_choices": _paper_choices(db),
        "options": field_options(db, old.EDIT_FIELDS),
        "errors": {},
        "editable": q.status == "draft" and auth.can(perm.QUOTE_EDIT),
        "can_edit": auth.can(perm.QUOTE_EDIT),
        "can_request": auth.can(perm.REQUEST_EDIT),
        "can_price": auth.can(DATA_PRICE),
        "can_order": auth.can(perm.ORDER_EDIT),
        "orders": db.scalars(
            select(SalesOrder).where(SalesOrder.quote_id == q.id).order_by(SalesOrder.id)
        ).all(),
    }


def _sheet(
    request: Request,
    db: Session,
    q: Quote,
    auth: AuthInfo,
    *,
    toast: str | None = None,
    status_code: int = 200,
    **extra: Any,
) -> Response:
    if extra.get("tab") not in TABS:
        extra["tab"] = "sheet"  # 처음 보이는 탭 = 견적 시트
    return render(
        templates,
        request,
        "sales/quotes/sheet.html",
        {**_sheet_ctx(db, q, auth), **extra},
        status_code=status_code,
        block="sheet_body" if request.headers.get("HX-Target") == "quote-sheet" else "content",
        toast=toast,
    )


@router.get("/new")
def new_quote(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    return _new_page(request, db, auth)


def _new_page(
    request: Request,
    db: Session,
    auth: AuthInfo,
    data: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    data = data or {}
    rows = _box_rows(data)
    keys = [k for k in rows if _filled(rows[k])] or [f"n{i}" for i in range(1, BOX_ROWS + 1)]
    return render(
        templates,
        request,
        "sales/quotes/new.html",
        {
            "page_title": "견적 등록",
            "fields": old.HEADER_FIELDS,
            "values": data,
            "tier_inputs": [str(data.get(f"tier-{i}") or "") for i in range(1, TIER_BOXES + 1)]
            if any(f"tier-{i}" in data for i in range(1, TIER_BOXES + 1))
            else _tier_inputs(db, None),
            "paper_choices": _paper_choices(db),
            "errors": errors or {},
            "options": field_options(db, old.HEADER_FIELDS),
            "box_types": qs.box_types(db),
            "box_keys": keys,
            "box_rows": rows,
            "can_request": auth.can(perm.REQUEST_EDIT),
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
        },
        status_code=status_code,
    )


@router.post("/new")
async def create_quote(
    request: Request, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """견적 등록 (14.3.1): 업체 + 박스들 + 파일, 「칼선 의뢰 함께」면 등록하며 칼선 의뢰."""
    require_perm(auth, perm.QUOTE_EDIT)
    form = await request.form()
    data = {k: v for k, v in form.items() if isinstance(v, str)}
    uploads = [f for f in form.getlist("files") if not isinstance(f, str) and f.filename]
    try:
        values = parse_row(db, None, _join_tiers(data), old.HEADER_FIELDS, partial=False)
    except FieldErrors as e:
        return _new_page(request, db, auth, data, e.errors, status_code=422)
    rows = _box_rows(data)
    dieline = None
    if data.get("with_dieline"):
        require_perm(auth, perm.REQUEST_EDIT)
        try:
            die_data = {k.removeprefix("die-"): v for k, v in data.items() if k.startswith("die-")}
            dieline = parse_row(db, None, die_data, DIE_FIELDS, partial=False)
        except FieldErrors as e:
            return _new_page(request, db, auth, data, e.errors, status_code=422)
    try:
        q = qs.register_quote(db, values, [rows[k] for k in rows], dieline=dieline)
        for up in uploads:
            obj = dfiles.store(db, up.file, up.filename or "file", up.content_type)  # type: ignore[union-attr]
            qs.add_file(db, q, obj)
    except BusinessError as e:
        db.rollback()
        return _new_page(request, db, auth, data, {"boxes": e.display()}, status_code=422)
    return flash_redirect(f"/sales/quotes/{q.id}", "created")


@router.get("/{quote_id}")
def quote_detail(
    request: Request,
    quote_id: int,
    db: DB,
    tab: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW)  # 상세는 디자인 조회로도 (링크)
    return _sheet(request, db, _quote(db, quote_id), auth, tab=tab)


# ---------------------------------------------------------------- 저장 (아래 [저장] 하나, 12/30)


def _sub(data: Mapping[str, Any], prefix: str) -> dict[str, Any]:
    """o12-name → name: 한 양식에 여러 안이 있어 칸 이름 앞에 안 번호를 붙인다."""
    return {k.removeprefix(prefix): v for k, v in data.items() if k.startswith(prefix)}


def _save_all(db: Session, q: Quote, auth: AuthInfo, data: dict[str, Any]) -> None:
    """기본 정보 · 박스 · 안(칸·조·공정) · 조정 단가 · 준비비를 한 번에. 틀리면 모두 되돌린다."""
    require_perm(auth, md_perm.ITEM_PERM["F"])  # 견적 박스 = 견적품
    try:
        values = parse_row(db, None, _join_tiers(data), old.EDIT_FIELDS, partial=False)
    except FieldErrors as e:
        raise BusinessError(" / ".join(e.errors.values())) from e
    svc.update_quote(db, q, values)
    rows = _box_rows(data)
    by_id = {str(b.id): b for b in q.boxes}
    for key, row in rows.items():
        if key in by_id:
            qs.update_box(db, q, by_id[key], row)
        elif _filled(row):
            qs.add_box(db, q, row)
    for opt in list(q.options):
        sub = _sub(data, f"o{opt.id}-")
        if not sub.get("has_processes"):
            continue  # 화면에 없던 안 (그 사이 더한 안)
        procs: list[dict[str, Any]] | None = _option_processes(sub)
        if not procs and not opt.processes:
            procs = None  # 첫 저장: 공정이 비었으면 사양(원지·원단 조합·인쇄)으로 채운다
        qs.update_option(
            db, q, opt, _option_values(db, sub), boxes=_option_boxes(sub), processes=procs
        )
    tiers = {t.id: t for o in q.options for ob in o.boxes for t in ob.tiers}
    if auth.can(DATA_PRICE):
        for k, v in data.items():
            if k.startswith("t-") and k.endswith("-price"):
                tier = tiers.get(int(k[2:-6])) if k[2:-6].isdigit() else None
                price = _dec(v, "조정 단가")
                if tier is not None and price != tier.price_override:
                    qs.set_tier_price(db, q, tier, price)
    for o in q.options:
        for ob in o.boxes:
            sub = _sub(data, f"ob{ob.id}-")
            if not sub:
                continue
            fees = {
                k.removeprefix("prep-"): _dec(v, "준비비") or Decimal(0)
                for k, v in sub.items()
                if k.startswith("prep-")
            }
            now = {f.kind: f.amount for f in ob.prep_fees}
            billing = str(sub.get("prep_billing") or ob.prep_billing)
            if {k: v for k, v in fees.items() if v} != now or billing != ob.prep_billing:
                qs.set_box_prep(db, q, ob, fees, billing)
    qs.recalc_quote(db, q)


@router.post("/{quote_id}/save")
async def save(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """견적 화면 아래 [저장] 하나 (12/30): 작성 중이면 모든 칸, 파일은 상태와 상관없이."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    form = await request.form()
    data = {k: v for k, v in form.items() if isinstance(v, str)}
    uploads = [f for f in form.getlist("files") if not isinstance(f, str) and f.filename]
    if q.status == "draft":
        _save_all(db, q, auth, data)
    for up in uploads:
        obj = dfiles.store(db, up.file, up.filename or "file", up.content_type)  # type: ignore[union-attr]
        qs.add_file(db, q, obj, data.get("file_note"))
    return _sheet(request, db, q, auth, toast="저장했어요", tab=str(data.get("tab") or ""))


# ---------------------------------------------------------------- 기본 · 박스


@router.post("/{quote_id}/boxes/{box_id}/delete")
def delete_box(
    request: Request, quote_id: int, box_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    box = next((b for b in q.boxes if b.id == box_id), None)
    if box is None:
        raise NotFoundError("견적 박스를 찾을 수 없어요.")
    qs.remove_box(db, q, box)
    return _sheet(request, db, q, auth, toast="박스를 뺐어요", tab="boxes")


@router.post("/{quote_id}/dieline")
def request_dieline(
    request: Request,
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """[칼선 의뢰] (나중에): 박스 모두로. 고객 도면은 의뢰 화면에서 더 올린다."""
    require_perm(auth, perm.REQUEST_EDIT)
    q = _quote(db, quote_id)
    try:
        values = parse_row(db, None, data, DIE_FIELDS, partial=False)
    except FieldErrors as e:
        raise BusinessError(" / ".join(e.errors.values())) from e
    req = qs.request_dieline(db, q, [b.item_id for b in q.boxes], values)
    return flash_redirect(f"/sales/requests/{req.id}", "created")


# ---------------------------------------------------------------- 파일


@router.get("/{quote_id}/files/{file_row_id}")
def download(
    quote_id: int, file_row_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW)
    f = qs.get_file(db, file_row_id)
    if f.quote_id != quote_id:
        raise NotFoundError("견적 파일을 찾을 수 없어요.")
    obj, fh = core_files.open_for_download(
        db, f.file_id, purpose=f"견적 파일 {f.file.original_name}"
    )
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{urlquote(obj.original_name)}"
        },
    )


@router.post("/{quote_id}/files/{file_row_id}/retire")
def retire(
    request: Request,
    quote_id: int,
    file_row_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    f = qs.get_file(db, file_row_id)
    if f.quote_id != q.id:
        raise NotFoundError("견적 파일을 찾을 수 없어요.")
    qs.retire_file(db, f)
    return _sheet(request, db, q, auth, toast="지난 파일로 돌렸어요", tab="files")


# ---------------------------------------------------------------- 견적 안


def _opt(q: Quote, option_id: int) -> QuoteOption:
    return qs._option(q, option_id)


@router.post("/{quote_id}/options")
def add_option(
    request: Request,
    quote_id: int,
    db: DB,
    copy_from: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """[안 더하기]: copy_from = 복사할 안 (비우면 박스 모두 1조 새 안)."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    src = _opt(q, int(copy_from)) if copy_from.isdigit() else None
    opt = qs.add_option(db, q, copy_from=src)
    return _sheet(request, db, q, auth, toast=f"{opt.name}을(를) 더했어요", focus=opt.id)


@router.post("/{quote_id}/options/{option_id}/{action}")
def option_action(
    request: Request,
    quote_id: int,
    option_id: int,
    action: str,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """안 동작: reset(사양으로 공정 다시) · exclude(제안 안 함) · include · delete."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    opt = _opt(q, option_id)
    match action:
        case "reset":
            qs.reset_processes(db, q, opt)
            toast = "사양으로 공정을 다시 채웠어요"
        case "exclude":
            qs.set_excluded(db, q, opt, True)
            toast = f"{opt.name}은(는) 제안하지 않아요"
        case "include":
            qs.set_excluded(db, q, opt, False)
            toast = f"{opt.name}을(를) 다시 제안해요"
        case "delete":
            qs.delete_option(db, q, opt)
            toast = f"{opt.name}을(를) 지웠어요"
        case _:
            raise NotFoundError("없는 동작이에요.")
    return _sheet(request, db, q, auth, toast=toast)


def _box(q: Quote, box_id: int) -> tuple[QuoteOption, QuoteOptionBox]:
    for o in q.options:
        for ob in o.boxes:
            if ob.id == box_id:
                return o, ob
    raise NotFoundError("안의 박스를 찾을 수 없어요.")


# ---------------------------------------------------------------- 확정


@router.get("/{quote_id}/confirm")
def confirm_form(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """견적 확정 팝업: 안 고르기 + 박스마다 수량 (고른 안들이 박스를 빠짐없이 한 번씩)."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    return render(
        templates,
        request,
        "sales/quotes/confirm.html",
        {"page_title": f"{q.code} 견적 확정", "q": q, "qs": qs, "tier_price": qs.tier_price},
    )


@router.get("/{quote_id}/confirm/prices")
def confirm_prices(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """확정 화면: 안 o의 박스 수량(qty-<품목 id>)마다 적용 단가·금액 (12/30)."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    opt = _opt(q, _int(request.query_params.get("o"), "안") or 0)
    cost = qs.option_cost(db, opt)
    rows: dict[str, dict[str, float | None]] = {}
    total = Decimal(0)
    for ob in opt.boxes:
        n = _int(request.query_params.get(f"qty-{ob.item_id}"), "수량") or 0
        if n <= 0:
            rows[str(ob.item_id)] = {"price": None, "amount": None}
            continue
        price = qs.price_at(db, q, opt, ob, n, cost)
        rows[str(ob.item_id)] = {"price": float(price), "amount": float(price * n)}
        total += price * n
    return JSONResponse({"items": rows, "total": float(total)})


@router.post("/{quote_id}/confirm")
def confirm(
    request: Request,
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """pick-<안 id> = 고름, qty-<안 id>-<박스 품목 id> = 수량."""
    require_perm(auth, perm.QUOTE_EDIT)
    q = _quote(db, quote_id)
    picks: dict[int, dict[int, int]] = {}
    for k in data:
        if k.startswith("pick-") and k[5:].isdigit():
            oid = int(k[5:])
            opt = _opt(q, oid)
            picks[oid] = {
                ob.item_id: _int(data.get(f"qty-{oid}-{ob.item_id}"), "수량") or 0
                for ob in opt.boxes
            }
    qs.confirm(db, q, picks)
    return flash_redirect(f"/sales/quotes/{q.id}", "quote_confirmed")


# ---------------------------------------------------------------- 고객 발주 전환 (3a, 14.13)


def _convert_picks(q: Quote, data: Mapping[str, Any]) -> dict[int, int | None]:
    """dl-<안 id> = 칼선 안 id."""
    out: dict[int, int | None] = {}
    for o in q.options:
        if o.chosen and f"dl-{o.id}" in data:
            out[o.id] = _int(data.get(f"dl-{o.id}"), "칼선 안")
    return out


def _convert_page(
    request: Request, db: Session, q: Quote, data: Mapping[str, Any], status_code: int = 200
) -> Response:
    plans = oc.plan(db, q, _convert_picks(q, data))
    return render(
        templates,
        request,
        "sales/quotes/convert.html",
        {
            "page_title": f"{q.code} 고객 발주 전환",
            "q": q,
            "plans": plans,
            "data": data,
            "total": sum((p.amount for p in plans), Decimal(0)),
        },
        status_code=status_code,
    )


@router.get("/{quote_id}/convert")
def convert_form(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """전환 화면: 안마다 칼선 안 · 박스마다 제품 코드 · 판(있던 판/새 판) 미리 보기 + 납기."""
    require_perm(auth, perm.ORDER_EDIT)
    return _convert_page(request, db, _quote(db, quote_id), request.query_params)


@router.post("/{quote_id}/convert")
def convert(
    request: Request,
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """due_date · customer_po · note, dl-<안 id> = 칼선 안, code-<견적품 id> = 코드 고르기."""
    require_perm(auth, perm.ORDER_EDIT)
    q = _quote(db, quote_id)
    raw = str(data.get("due_date") or "").strip()
    try:
        due = date.fromisoformat(raw) if raw else None
    except ValueError as e:
        raise BusinessError(f"납기 날짜를 알 수 없어요: {raw}") from e
    codes = {
        int(k[5:]): str(v) for k, v in data.items() if k.startswith("code-") and k[5:].isdigit()
    }
    o = oc.order_from_quote(
        db,
        q,
        due_date=due,
        customer_po=str(data.get("customer_po") or "").strip() or None,
        note=str(data.get("note") or "").strip() or None,
        picks=_convert_picks(q, data),
        codes=codes,
    )
    return flash_redirect(f"/sales/orders/{o.id}", "order_converted")
