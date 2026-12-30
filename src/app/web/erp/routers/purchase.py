"""발주·입고 화면 (설계서 14.3·14.5·17.5).

발주 목록은 '확인할 것'이 먼저: 작성(발주 전) · 회신 기한 초과 · 조정 요청/거절.
공급사 회신은 포털이 기본이고, 전화·메일로 받으면 여기서 대리 입력한다 (대리 표시가 남는다).
"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core.auth.models import AppUser
from app.core.auth.permissions import DATA_PRICE
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata.models import Item, Location, Partner
from app.domain.masterdata.rules import COMPONENT_CATEGORIES
from app.domain.masterdata.sheet_size import SHEET_CATEGORIES
from app.domain.material import manual, receipt_diff, rules
from app.domain.material import permissions as perm
from app.domain.material import service as mat
from app.domain.material.models import Delivery, PurchaseOrder, PurchaseOrderLine
from app.domain.production import rules as job_rules
from app.web.erp.routers.masters import flash_redirect, form_dict, require_perm
from app.web.erp.routers.order_status import rows_of
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/purchase")

VIEWS = {"attention": "확인할 것", "open": "진행 중", "all": "전체"}


def _po(db: Session, po_id: int) -> PurchaseOrder:
    return mat.get_po(db, po_id)


SHEET_BASE = "/sales/sheet-orders"  # 영업 › 원지·원단 발주 (12/14)


def is_sheet_po(po: PurchaseOrder) -> bool:
    """원지·원단만 든 발주 = 영업이 관리하는 원지·원단 발주."""
    return bool(po.lines) and all(ln.item.category in SHEET_CATEGORIES for ln in po.lines)


# 구분 권한 (12/16): 전체 권한(purchase.view·order.edit·receive) 또는 그 구분 권한


def can_view_group(auth: AuthInfo, group: str | None) -> bool:
    return auth.can(perm.VIEW) or (group is not None and auth.can(perm.GROUP_PERMS[group][0]))


def can_order_group(auth: AuthInfo, group: str | None) -> bool:
    return auth.can(perm.ORDER_EDIT) or (group is not None and auth.can(perm.GROUP_PERMS[group][1]))


def can_receive_line(auth: AuthInfo, line: PurchaseOrderLine) -> bool:
    group = manual.group_of(line.item)
    return auth.can(perm.RECEIVE) or (group is not None and auth.can(perm.GROUP_PERMS[group][2]))


def can_diff_line(auth: AuthInfo, line: PurchaseOrderLine) -> bool:
    """입고 수량 차이 처리 (12/22): 그 줄 구분의 발주 권한 또는 입고 권한."""
    return can_order_group(auth, manual.group_of(line.item)) or can_receive_line(auth, line)


def can_view_po(auth: AuthInfo, po: PurchaseOrder) -> bool:
    return auth.can(perm.VIEW) or any(
        g is not None and can_view_group(auth, g) for g in manual.groups_of(po)
    )


def can_edit_po(auth: AuthInfo, po: PurchaseOrder) -> bool:
    """발주서의 모든 줄 구분에 발주 권한이 있어야 (섞인 발주서는 양쪽 또는 전체 권한)."""
    if auth.can(perm.ORDER_EDIT):
        return True
    groups = manual.groups_of(po)
    return bool(groups) and all(can_order_group(auth, g) for g in groups)


def can_approve_adjust(auth: AuthInfo, po: PurchaseOrder) -> bool:
    """공급사 조정 받아들이기 (12/18): 원지·원단 = 발주 담당(영업), 부자재·부속품 = 관리리더."""
    if auth.can(perm.ORDER_EDIT):
        return True
    groups = manual.groups_of(po)
    return bool(groups) and all(g is not None and auth.can(perm.ADJUST_PERMS[g]) for g in groups)


def _view_po(auth: AuthInfo, db: Session, po_id: int) -> PurchaseOrder:
    po = _po(db, po_id)
    if not can_view_po(auth, po):
        require_perm(auth, perm.VIEW)  # 권한 없음 응답
    return po


def _edit_po(auth: AuthInfo, db: Session, po_id: int) -> PurchaseOrder:
    po = _po(db, po_id)
    if not can_edit_po(auth, po):
        require_perm(auth, perm.ORDER_EDIT)  # 권한 없음 응답
    return po


def can_proxy_po(auth: AuthInfo, po: PurchaseOrder) -> bool:
    """공급사 회신·일정 변경 대리 입력: 발주 담당 또는 대리 입력 권한 (12/16)."""
    if auth.can(perm.ORDER_EDIT):
        return True
    groups = manual.groups_of(po)
    if "sheet" in groups:  # 원지·원단 = 생산관리만 (12/18: 발주한 영업이 아니라 입고하는 쪽)
        return auth.can(perm.REPLY_PROXY) and can_view_po(auth, po)
    return can_edit_po(auth, po) or (auth.can(perm.REPLY_PROXY) and can_view_po(auth, po))


def _proxy_po(auth: AuthInfo, db: Session, po_id: int) -> PurchaseOrder:
    po = _po(db, po_id)
    if not can_proxy_po(auth, po):
        require_perm(auth, perm.ORDER_EDIT, perm.REPLY_PROXY)  # 권한 없음 응답
    return po


# 자재구매 구분 화면 (12/16): 원지·원단 / 부자재·부속품. 처리는 /purchase/orders/... 를 같이 쓴다
# 12/24: 구매 부속품(A)은 영업 발주·생산관리 입고라 화면을 따로 (/purchase/accessories)
GROUP_BASE = {"sheet": "/purchase/sheets", "acc": "/purchase/accessories", "sub": "/purchase/subs"}


def _group_at(path: str) -> str | None:
    """화면 주소의 구분 (/purchase/sheets… / accessories… / subs…). 전체 화면이면 None."""
    return next((g for g, b in GROUP_BASE.items() if path == b or path.startswith(b + "/")), None)


def _require_order(auth: AuthInfo, group: str | None) -> None:
    if not can_order_group(auth, group):
        require_perm(auth, perm.ORDER_EDIT, *([perm.GROUP_PERMS[group][1]] if group else []))


def _back(request: Request, po_id: int) -> str:
    """처리한 화면(영업 원지·원단 발주 / 자재구매 구분 화면)으로 돌아간다."""
    ref = request.headers.get("referer") or ""
    bases = [SHEET_BASE, *GROUP_BASE.values()]
    base = next((b for b in bases if b + "/" in ref or ref.endswith(b)), "/purchase/orders")
    return f"{base}/{po_id}"


def _dec(v: Any, label: str) -> Decimal | None:
    s = str(v or "").replace(",", "").strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        raise BusinessError(f"{label}은(는) 숫자로 넣어 주세요.") from None


def _date(v: Any, label: str) -> date | None:
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise BusinessError(f"{label} 형식이 맞지 않아요 (예: 2026-12-20).") from None


def _method(data: dict[str, Any]) -> str:
    m = str(data.get("method") or "")
    return m if m in rules.REPLY_METHOD else "phone"


def attention(db: Session, po: PurchaseOrder, now: Any = None) -> list[str]:
    """목록 강조: 작성(발주 전) · 회신 기한 초과 · 구매 담당 확인 필요."""
    now = now or clock.now()
    out = []
    if po.status == "draft":
        out.append("draft")
    if po.status == "sent":
        waiting = any(ln.status in rules.WAITING_REPLY for ln in po.lines)
        if waiting and po.reply_due_at and po.reply_due_at < now:
            out.append("overdue")
        elif waiting:
            out.append("waiting")
        if any(ln.status in rules.NEEDS_BUYER for ln in po.lines):
            out.append("buyer")
    return out


ATTENTION = {
    "draft": ("발주 전", "blue"),
    "overdue": ("회신 기한 초과", "red"),
    "waiting": ("회신 대기", "yellow"),
    "buyer": ("조정·거절 확인", "orange"),
}


def _list(
    request: Request,
    db: Session,
    auth: AuthInfo,
    q: str | None,
    view: str,
    flag: str,
    *,
    base: str = "/purchase/orders",
    title: str = "발주",
    sheet_only: bool = False,
    group: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Response:
    view = view if view in VIEWS else "attention"
    flag = flag if flag in ATTENTION else ""
    stmt = select(PurchaseOrder).join(Partner, PurchaseOrder.partner_id == Partner.id)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(PurchaseOrder.code.ilike(like), Partner.name.ilike(like), Partner.code.ilike(like))
        )
    if view != "all":
        stmt = stmt.where(PurchaseOrder.status.in_(("draft", "sent")))
    pos = list(db.scalars(stmt.order_by(PurchaseOrder.id.desc()).limit(300)).unique())
    if sheet_only:
        pos = [po for po in pos if is_sheet_po(po)]
    if group:
        pos = [po for po in pos if manual.in_group(po, group)]
    now = clock.now()
    flags = {po.id: attention(db, po, now) for po in pos}
    if flag:
        pos = [po for po in pos if flag in flags[po.id]]
    elif view == "attention":
        pos = [po for po in pos if set(flags[po.id]) & {"draft", "overdue", "buyer"}]
    order = {"overdue": 0, "buyer": 1, "draft": 2, "waiting": 3}
    pos.sort(key=lambda p: min((order[f] for f in flags[p.id]), default=9))
    return render(
        templates,
        request,
        "purchase/list.html",
        {
            "page_title": title,
            "pos": pos,
            "flags": flags,
            "attention": ATTENTION,
            "q": q or "",
            "view": view,
            "views": VIEWS,
            "flag": flag,
            "rules": rules,
            "can_price": auth.can(DATA_PRICE),
            "base": base,
            "sheet_only": sheet_only,
            "can_create": group != "sheet"
            and not sheet_only
            and can_order_group(auth, group or "sub"),
            "new_url": f"{GROUP_BASE[group or 'sub']}/new",
            "new_label": f"{manual.GROUPS[group or 'sub'][0]} 발주",
            "group": group,
            "group_label": manual.GROUPS[group][0] if group else "",
            **(extra or {}),
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


# ---------------------------------------------------------------- 부자재·부속품 직접 발주 (12/16)

MAX_ROWS = 30


def _rows(data: dict[str, Any], can_price: bool) -> list[manual.LineInput]:
    """item-N · qty-N · price-N · date-N · note-N (품목을 비운 줄은 건너뛴다)."""
    rows = []
    for i in range(1, MAX_ROWS + 1):
        item = str(data.get(f"item-{i}") or "")
        if not item.isdigit():
            continue
        qty = _dec(data.get(f"qty-{i}"), "수량")
        if qty is None:
            raise BusinessError(f"{i}번째 줄 수량을 넣어 주세요.")
        rows.append(
            manual.LineInput(
                item_id=int(item),
                qty=qty,
                unit_price=_dec(data.get(f"price-{i}"), "단가") if can_price else None,
                required_date=_date(data.get(f"date-{i}"), "요청 입고일"),
                note=str(data.get(f"note-{i}") or "").strip() or None,
            )
        )
    return rows


def _new_page(
    request: Request,
    db: Session,
    auth: AuthInfo,
    values: dict[str, Any] | None = None,
    error: str | None = None,
    group: str | None = None,
) -> Response:
    values = values or {}
    filled = [i for i in range(1, MAX_ROWS + 1) if values.get(f"item-{i}")]
    items = manual.items(db, group)
    by_partner, base = manual.price_table(db, items)
    prices = {  # 화면: 공급사 단가 먼저, 없으면 기준 단가 (12/16)
        "partner": {p: {i: float(v) for i, v in m.items()} for p, m in by_partner.items()},
        "base": {i: float(v) for i, v in base.items()},
    }
    return render(
        templates,
        request,
        "purchase/new.html",
        {
            "page_title": f"{manual.GROUPS[group][0] if group else '부자재·부속품'} 발주",
            "suppliers": manual.suppliers(db),
            "items": items,
            "stock": {it.id: mat.available(db, it.id) for it in items},
            "prices": prices,
            "categories": {c: md_rules.CATEGORIES[c] for c in manual.cats_of(group)},
            "values": values,
            "row_count": max([5, *filled]),
            "max_rows": MAX_ROWS,
            "error": error,
            "can_price": auth.can(DATA_PRICE),
            "action": request.url.path,
        },
        status_code=422 if error else 200,
    )


@router.get("/accessories/new")
@router.get("/subs/new")
@router.get("/orders/new")
def new_po(
    request: Request,
    db: DB,
    item: int | None = None,
    qty: int | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """직접 발주: 구매 부속품(영업) / 부자재(관리) / 전체 화면은 둘 다 (12/24)."""
    group = _group_at(request.url.path)
    _require_order(auth, group or "sub")
    values = {"item-1": str(item)} if item else {}
    if item and qty:
        values["qty-1"] = str(qty)
    return _new_page(request, db, auth, values, group=group)


@router.post("/accessories/new")
@router.post("/subs/new")
@router.post("/orders/new")
def create_po(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    group = _group_at(request.url.path)
    _require_order(auth, group or "sub")
    sp = db.begin_nested()
    try:
        partner = str(data.get("partner_id") or "")
        rows = _rows(data, auth.can(DATA_PRICE))
        for r in rows:  # 전체 화면: 넣은 품목의 구분마다 발주 권한
            it = db.get(Item, r.item_id)
            if it is not None and not can_order_group(auth, manual.group_of(it)):
                raise BusinessError(f"{it.name}은(는) 발주 권한이 없는 구분이에요.")
        po = manual.create(
            db,
            int(partner) if partner.isdigit() else None,
            rows,
            str(data.get("note") or "").strip() or None,
            group=group,
        )
        sp.commit()
    except BusinessError as e:
        sp.rollback()
        return _new_page(request, db, auth, data, e.display(), group=group)
    return flash_redirect(f"{GROUP_BASE[group or 'sub']}/{po.id}", "created")


@router.post("/orders/{po_id}/add-line")
def add_line(
    request: Request,
    po_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """작성 중인 발주서에 부자재·부속품 줄 추가 (그 품목 구분의 발주 권한)."""
    po = _edit_po(auth, db, po_id)
    rows = _rows(data, auth.can(DATA_PRICE))
    if not rows:
        raise BusinessError("더할 품목을 골라 주세요.")
    for row in rows:
        it = db.get(Item, row.item_id)
        _require_order(auth, manual.group_of(it) if it else "sub")
    for row in rows:
        manual.add_line(db, po, row)
    return flash_redirect(_back(request, po_id), "saved")


@router.post("/orders/{po_id}/lines/{line_id}/delete")
def remove_line(
    request: Request, po_id: int, line_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    po = _edit_po(auth, db, po_id)
    manual.remove_line(db, po, mat.get_line(po, line_id))
    return flash_redirect(_back(request, po_id), "saved")


@router.get("/sheets")
@router.get("/accessories")
@router.get("/subs")
def group_pos(
    request: Request,
    db: DB,
    q: str | None = None,
    view: str = "attention",
    flag: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """원지·원단 / 구매 부속품 / 부자재 발주 (12/16, 12/24): 그 구분 품목이 든 발주서만."""
    group = _group_at(request.url.path) or "sub"
    require_perm(auth, perm.VIEW, perm.GROUP_PERMS[group][0])
    return _list(
        request,
        db,
        auth,
        q,
        view,
        flag,
        base=GROUP_BASE[group],
        title=f"{manual.GROUPS[group][0]} 발주",
        group=group,
    )


@router.get("/sheets/stock")
def sheet_stock(
    request: Request, db: DB, q: str = "", auth: AuthInfo = Depends(current_auth)
) -> Response:
    """원지·원단 재고 (12/23, 생산관리): 품목·규격별 재고·고객 전용·외주처 보관·입고 예정."""
    require_perm(auth, perm.VIEW, perm.SHEET_VIEW)
    return render(
        templates,
        request,
        "purchase/sheet_stock.html",
        {
            "page_title": "원지·원단 재고",
            "rows": mat.sheet_stock(db, q),
            "q": q.strip(),
        },
    )


@router.get("/accessories/stock")
@router.get("/subs/stock")
def sub_stock(
    request: Request, db: DB, short: bool = False, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """부자재 / 구매 부속품 재고·발주 잔량·미발주 소요 (12/16, 12/24). 부족하면 바로 발주."""
    group = _group_at(request.url.path) or "sub"
    require_perm(auth, perm.VIEW, perm.GROUP_PERMS[group][0])
    rows = manual.stock_rows(db, group)
    n_short = sum(1 for r in rows if r.short > 0)
    return render(
        templates,
        request,
        "purchase/sub_stock.html",
        {
            "page_title": f"{manual.GROUPS[group][0]} 재고·소요",
            "rows": [r for r in rows if r.short > 0] if short else rows,
            "short": short,
            "n_short": n_short,
            "n_all": len(rows),
            "can_create": can_order_group(auth, group),
            "new_url": f"{GROUP_BASE[group]}/new",
            "new_label": f"{manual.GROUPS[group][0]} 발주",
            "base": GROUP_BASE[group],
        },
    )


@router.get("/sheets/{po_id:int}")
@router.get("/accessories/{po_id:int}")
@router.get("/subs/{po_id:int}")
def group_po_detail(
    request: Request, po_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    group = _group_at(request.url.path) or "sub"
    return _detail(request, db, _view_po(auth, db, po_id), auth, base=GROUP_BASE[group])


@router.get("/orders")
def list_pos(
    request: Request,
    db: DB,
    q: str | None = None,
    view: str = "attention",
    flag: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """flag: 그 표시(ATTENTION)가 있는 진행 중 발주만 (화면 v2 지표)."""
    require_perm(auth, perm.VIEW)
    return _list(request, db, auth, q, view, flag)


# 영업 › 원지·원단 발주 (12/14): 원지·원단만 든 발주를 영업이 관리한다. 처리는 발주 화면과 같다
sales_router = APIRouter(prefix=SHEET_BASE)


@sales_router.get("")
def sheet_orders(
    request: Request,
    db: DB,
    q: str | None = None,
    view: str = "attention",
    flag: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    if not auth.can(perm.SHEET_ORDER):
        require_perm(auth, perm.VIEW)
    # 발주해야 할 것 (12/30): 확정한 발주서 중 원지·원단 발주서가 없거나 아직 초안인 것
    todo, _ = rows_of(db, "sheet")
    return _list(
        request,
        db,
        auth,
        q,
        view,
        flag,
        base=SHEET_BASE,
        title="원지·원단",
        sheet_only=True,
        extra={"order_todo": todo, "can_sheet": auth.can(perm.SHEET_ORDER)},
    )


@sales_router.get("/{po_id}")
def sheet_order_detail(
    request: Request, po_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    if not auth.can(perm.SHEET_ORDER):
        require_perm(auth, perm.VIEW)
    po = _po(db, po_id)
    if not is_sheet_po(po):
        raise NotFoundError("원지·원단 발주가 아니에요.")
    return _detail(request, db, po, auth, base=SHEET_BASE)


def _detail(
    request: Request,
    db: Session,
    po: PurchaseOrder,
    auth: AuthInfo,
    base: str = "/purchase/orders",
) -> Response:
    add_items: list = []
    add_prices: dict[int, tuple] = {}
    # 줄 더하기: 발주 권한이 있는 구분 품목, 공급사 단가 품목 먼저
    groups = [g for g in ("acc", "sub") if can_order_group(auth, g)]
    if po.status == "draft" and groups:
        items = [it for it in manual.items(db) if manual.group_of(it) in groups]
        by_partner, std = manual.price_table(db, items)
        mine = by_partner.get(po.partner_id, {})
        add_prices = {i: (mine[i], True) if i in mine else (std[i], False) for i in {*mine, *std}}
        add_items = sorted(items, key=lambda it: it.id not in mine)
    users = {r.user_id for ln in po.lines for r in ln.replies if r.user_id}  # 회신자 이름
    names = (
        dict(db.execute(select(AppUser.id, AppUser.name).where(AppUser.id.in_(users))).all())
        if users
        else {}
    )
    jobs = {ln.id: mat.jobs_of_line(db, ln.id) for ln in po.lines}  # 이 발주를 기다리는 Job
    return render(
        templates,
        request,
        "purchase/detail.html",
        {
            "page_title": po.code,
            "po": po,
            "flags": attention(db, po),
            "attention": ATTENTION,
            "rules": rules,
            "job_rules": job_rules,
            "names": names,
            "jobs": jobs,
            "today": clock.today(),
            "can_edit": can_edit_po(auth, po),
            "can_approve_adjust": can_approve_adjust(auth, po),
            "can_proxy": can_proxy_po(auth, po),
            # 작성 중: 부자재·부속품 줄 더하기·직접 넣은 줄 빼기 (12/16)
            "add_items": add_items,
            "add_prices": add_prices,
            "removable": {ln.id for ln in po.lines if manual.is_manual(db, ln)},
            "can_price": auth.can(DATA_PRICE),
            "base": base,
            # 입고 수량 차이 처리 (12/22)
            "diffs": receipt_diff.open_diffs(db, po_id=po.id),
            "can_diff": lambda ln: can_diff_line(auth, ln),
            "diff_text": receipt_diff.diff_text,
            "logs": list(
                db.scalars(
                    select(audit.AuditLog)
                    .where(
                        audit.AuditLog.entity == "purchase_order", audit.AuditLog.entity_id == po.id
                    )
                    .order_by(audit.AuditLog.id.desc())
                    .limit(50)
                )
            ),
        },
    )


@router.get("/orders/{po_id}")
def po_detail(
    request: Request, po_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    return _detail(request, db, _view_po(auth, db, po_id), auth)


@router.post("/orders/{po_id}/send")
def send(request: Request, po_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    mat.send_po(db, _edit_po(auth, db, po_id))
    return flash_redirect(_back(request, po_id), "po_sent")


@router.post("/orders/{po_id}/cancel")
def cancel(
    request: Request,
    po_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    mat.cancel_po(db, _edit_po(auth, db, po_id), data.get("reason") or None)
    return flash_redirect(_back(request, po_id), "cancelled")


@router.post("/orders/{po_id}/lines/{line_id}")
def edit_line(
    request: Request,
    po_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """발주 전(작성) 수량·단가·요청 입고일 고치기."""
    po = _edit_po(auth, db, po_id)
    mat.update_po_line(
        db,
        po,
        mat.get_line(po, line_id),
        {
            "qty": _dec(data.get("qty"), "수량"),
            "unit_price": _dec(data.get("unit_price"), "단가") if auth.can(DATA_PRICE) else None,
            "required_date": _date(data.get("required_date"), "요청 입고일"),
        },
    )
    return flash_redirect(_back(request, po_id), "saved")


@router.post("/orders/{po_id}/lines/{line_id}/reply")
def proxy_reply(
    request: Request,
    po_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """전화·메일로 받은 회신을 대신 넣는다 (17.1 대리 입력)."""
    po = _proxy_po(auth, db, po_id)
    line = mat.get_line(po, line_id)
    method = _method(data)
    actor = mat.Actor(auth.user_id, method=method, is_proxy=True)
    kind = data.get("kind")
    reason = (data.get("reason") or "").strip() or None
    if kind == "accept":
        mat.accept(db, po, line, mat.parse_schedule(data), actor)
    elif kind == "adjust":
        mat.request_adjust(
            db,
            po,
            line,
            actor,
            qty=_dec(data.get("adjust_qty"), "수량"),
            on=_date(data.get("adjust_date"), "날짜"),
            reason=reason,
        )
    elif kind == "reject":
        mat.reject(db, po, line, actor, reason)
    else:
        raise BusinessError("회신 종류를 골라 주세요.")
    return flash_redirect(_back(request, po_id), "replied")


@router.post("/orders/{po_id}/lines/{line_id}/approve")
def approve(
    request: Request, po_id: int, line_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    po = _po(db, po_id)
    if not can_approve_adjust(auth, po):
        require_perm(auth, perm.ORDER_EDIT, perm.SUB_ADJUST)  # 권한 없음 응답
    mat.approve_adjust(db, po, mat.get_line(po, line_id), auth.user_id)
    return flash_redirect(_back(request, po_id), "adjust_approved")


@router.post("/orders/{po_id}/deliveries/{delivery_id}/change")
def change(
    request: Request,
    po_id: int,
    delivery_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    po = _proxy_po(auth, db, po_id)  # 공급사가 알려 온 일정 변경 대리 입력
    d = db.get(Delivery, delivery_id)
    line = db.get(PurchaseOrderLine, d.line_id) if d else None
    if d is None or line is None or line.po_id != po.id:
        raise NotFoundError("납품 일정을 찾을 수 없어요.")
    new = _date(data.get("new_date"), "새 날짜")
    if new is None:
        raise BusinessError("새 날짜를 넣어 주세요.")
    method = _method(data)
    late = mat.change_schedule(
        db,
        po,
        line,
        d,
        new,
        (data.get("reason") or "").strip() or None,
        mat.Actor(auth.user_id, method=method, is_proxy=True),
    )
    return flash_redirect(_back(request, po_id), "schedule_late" if late else "saved")


# ================================================================ 입고


def _group_of_path(path: str) -> str | None:
    return next((g for g, b in GROUP_BASE.items() if path.startswith(b + "/")), None)


@router.get("/receiving")
@router.get("/sheets/receiving")
@router.get("/accessories/receiving")
@router.get("/subs/receiving")
def receiving(
    request: Request,
    db: DB,
    scan: str = "",
    late: bool = False,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """입고 예정. 공급사 납품 라벨 바코드를 스캔하면(scan) 그 납품만 보여 준다. late: 지연만.
    /sheets·/subs 아래면 그 구분 품목만 (12/16). 부자재·부속품은 일정 없이도 입고한다."""
    group = _group_of_path(request.url.path)
    require_perm(auth, perm.VIEW, *([perm.GROUP_PERMS[group][0]] if group else []))
    rows = []
    found: Delivery | None = None
    expected = mat.expected_receipts(db)
    if late:
        today = clock.today()
        expected = [d for d in expected if d.confirmed_date and d.confirmed_date < today]
    if scan.strip():
        found = mat.find_delivery(db, scan)
        expected = [d for d in expected if found is not None and d.id == found.id]
    for d in expected:
        line = db.get(PurchaseOrderLine, d.line_id)
        assert line is not None
        if not manual.line_in_group(line, group):
            continue
        po = db.get(PurchaseOrder, line.po_id)
        rows.append((d, line, po))
    locations = list(
        db.scalars(
            select(Location).where(Location.is_active.is_(True)).order_by(Location.full_code)
        )
    )
    return render(
        templates,
        request,
        "purchase/receiving.html",
        {
            "page_title": f"{manual.GROUPS[group][0]} 입고" if group else "입고",
            "rows": rows,
            "here": request.url.path,
            "po_base": GROUP_BASE[group] if group else "/purchase/orders",
            "rules": rules,
            "locations": locations,
            "today": clock.today(),
            "can_recv": lambda ln: can_receive_line(auth, ln),
            "sheet_cats": SHEET_CATEGORIES,
            "any_recv": any(can_receive_line(auth, ln) for _, ln, _ in rows),
            # 일정 없이 입고할 부자재·부속품 (12/16): 부자재·부속품·전체 입고 화면, 스캔 아닐 때
            "unscheduled": [
                row
                for row in manual.unscheduled_lines(db)
                if can_receive_line(auth, row[1]) and manual.line_in_group(row[1], group)
            ]
            if group != "sheet" and not scan.strip()
            else [],
            "lots": [
                lot
                for lot in mat.recent_lots(db)
                if not group or lot.item.category in manual.GROUPS[group][1]
            ],
            "scan": scan.strip(),
            "scan_done": found is not None and found.status == "received",
            "components": COMPONENT_CATEGORIES,
            "code_of": lambda d: mat.delivery_code(db, d),
            # 입고 수량 차이 처리 (12/22)
            "diffs": [
                r
                for r in receipt_diff.open_diffs(db)
                if manual.line_in_group(r.line, group) and can_view_po(auth, r.po)
            ]
            if not scan.strip()
            else [],
            "can_diff": lambda ln: can_diff_line(auth, ln),
            "diff_text": receipt_diff.diff_text,
            # 입고 뒤 반려 (12/23): 최근 입고 Lot 중 쓰기 전인 것
            "returnable": {
                lot.id: (d, ln)
                for lot in mat.recent_lots(db)
                if lot.delivery_id
                and (d := db.get(Delivery, lot.delivery_id)) is not None
                and (ln := db.get(PurchaseOrderLine, d.line_id)) is not None
                and can_diff_line(auth, ln)
                and receipt_diff.returnable(db, d)
            },
        },
    )


@router.post("/deliveries/{delivery_id}/diff")
def receipt_diff_action(
    request: Request,
    delivery_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """입고 수량 차이 처리 (12/22): action = close(종료) / more(추가 요청) / return(반려).
    refuse(전량 거부, 12/23) = 입고 예정 납품을 받지 않고 돌려보냄. return은 수량대로 들어온
    입고도 쓰기 전이면 반려한다 (품질)."""
    d = db.get(Delivery, delivery_id)
    line = db.get(PurchaseOrderLine, d.line_id) if d else None
    if d is None or line is None:
        raise NotFoundError("납품 일정을 찾을 수 없어요.")
    if not can_diff_line(auth, line):
        require_perm(auth, perm.ORDER_EDIT, perm.RECEIVE)  # 권한 없음 응답
    po = _po(db, line.po_id)
    actor = mat.Actor(auth.user_id)
    want = _date(data.get("want"), "희망일")
    match data.get("action"):
        case "close":
            receipt_diff.close(db, po, line, d, actor, data.get("note"))
            msg = "receipt_closed"
        case "more":
            receipt_diff.request_more(
                db, po, line, d, actor, qty=_dec(data.get("qty"), "요청 수량"), want=want,
                note=data.get("note"),
            )  # fmt: skip
            msg = "receipt_more"
        case "return":
            receipt_diff.return_delivery(db, po, line, d, actor, data.get("reason"), want=want)
            msg = "receipt_returned"
        case "refuse":  # 전량 거부: 입고하지 않고 돌려보냄 (12/23)
            receipt_diff.refuse(db, po, line, d, actor, data.get("reason"), want=want)
            msg = "receipt_refused"
        case _:
            raise BusinessError("처리 방법을 골라 주세요.")
    ref = request.headers.get("referer") or ""
    back = _receiving_back(request) if "/receiving" in ref else _back(request, po.id)
    return flash_redirect(back, msg)


@router.post("/orders/{po_id}/deliveries/{delivery_id}/confirm")
def proxy_confirm_requested(
    request: Request,
    po_id: int,
    delivery_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """추가·재납품 요청에 공급사 확약일을 대신 넣는다 (전화·메일, 12/22)."""
    po = _proxy_po(auth, db, po_id)
    d = db.get(Delivery, delivery_id)
    line = next((ln for ln in po.lines if d is not None and ln.id == d.line_id), None)
    if d is None or line is None:
        raise NotFoundError("납품 일정을 찾을 수 없어요.")
    actor = mat.Actor(auth.user_id, method=_method(data), is_proxy=True)
    receipt_diff.confirm_requested(db, po, line, d, _date(data.get("on"), "확약일"), actor)
    return flash_redirect(_back(request, po_id), "replied")


@router.post("/receiving/line/{line_id}")
def receive_unscheduled(
    request: Request,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """부자재·부속품: 회신·납품 일정 없이 들어온 물건 입고 (12/16)."""
    line = db.get(PurchaseOrderLine, line_id)
    if line is None:
        raise NotFoundError("발주 줄을 찾을 수 없어요.")
    if not can_receive_line(auth, line):
        require_perm(auth, perm.RECEIVE, perm.SUB_RECEIVE)  # 권한 없음 응답
    qty = _dec(data.get("qty"), "입고 수량")
    if qty is None:
        raise BusinessError("입고 수량을 넣어 주세요.")
    loc = str(data.get("location_id") or "")
    manual.receive_unscheduled(
        db,
        _po(db, line.po_id),
        line,
        qty,
        int(loc) if loc.isdigit() else None,
        _date(data.get("received_on"), "입고일"),
    )
    return flash_redirect(_receiving_back(request), "received")


def _receiving_back(request: Request) -> str:
    ref = request.headers.get("referer") or ""
    return next(
        (b + "/receiving" for b in GROUP_BASE.values() if b + "/receiving" in ref),
        "/purchase/receiving",
    )


@router.post("/receiving/{delivery_id}")
def receive(
    request: Request,
    delivery_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    d = db.get(Delivery, delivery_id)
    if d is None:
        raise NotFoundError("납품 일정을 찾을 수 없어요.")
    rline = db.get(PurchaseOrderLine, d.line_id)
    if rline is None or not can_receive_line(auth, rline):  # 전체 또는 그 구분 입고 권한
        require_perm(auth, perm.RECEIVE)
    qty = _dec(data.get("qty"), "입고 수량")
    if qty is None:
        raise BusinessError("입고 수량을 넣어 주세요.")
    loc = str(data.get("location_id") or "")
    line = db.get(PurchaseOrderLine, d.line_id)
    po = db.get(PurchaseOrder, line.po_id) if line else None
    direct = po is not None and po.deliver_partner_id is not None
    mat.receive(
        db,
        d,
        qty,
        int(loc) if loc.isdigit() else None,
        _date(data.get("received_on"), "입고일"),
        # 외주처 직납을 우리가 넣으면 대리 입력 (17.1)
        actor=mat.Actor(auth.user_id, method="phone", is_proxy=True) if direct else None,
        diff_reason=str(data.get("diff_reason") or "") or None,
        reject_qty=_dec(data.get("reject_qty"), "불합격 수량"),
        reject_reason=str(data.get("reject_reason") or "") or None,
        maker=str(data.get("maker") or "") or None,
    )
    # 수량이 다르면 아래 '입고 수량 차이 처리'에서 종료·추가 요청·반려 (12/22)
    msg = "received_diff" if d.diff_action == "open" else "received"
    return flash_redirect(_receiving_back(request), msg)
