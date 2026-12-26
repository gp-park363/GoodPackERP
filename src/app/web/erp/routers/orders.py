"""수주 화면 (설계서 7·13.3).

등록(견적 전환·직접) → 라인(구성품 속지 자동) → 1차 확정 → 라인별 납기 최종 확정
→ 생산 확정(스케줄잡 11·15시, 급한 건 수동) (변경 검토 3.1·3.2).
"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core.auth.permissions import DATA_COST, DATA_PRICE
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.costing import service as costing
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Customer, Item, Layout, Partner, Process
from app.domain.masterdata.sheet_size import SheetSize
from app.domain.material import permissions as mat_perm
from app.domain.material import preorder
from app.domain.material import service as mat
from app.domain.material.models import Requirement
from app.domain.production import changes
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as job_rules
from app.domain.production import service as prod
from app.domain.production.models import Job
from app.domain.sales import buy, prep, release, reorder, review, rules, sheet_change
from app.domain.sales import notes as order_notes
from app.domain.sales import permissions as perm
from app.domain.sales import request as req_svc
from app.domain.sales import service as svc
from app.domain.sales.models import DeliveryCall, Design, SalesOrder, SalesOrderLine
from app.domain.shipping import service as shipping
from app.web.erp.masters.engine import Field, FieldErrors, display_value, parse_row
from app.web.erp.masters.specs import CUSTOMER, PRODUCT, Ref
from app.web.erp.routers.items import note_rows
from app.web.erp.routers.masters import field_options, flash_redirect, form_dict, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/orders")

LAYOUT = Ref(Layout, where=lambda m: m.status != "stopped")
DESIGN = Ref(Design, where=lambda m: m.status != "stopped")

HEADER_FIELDS = [
    Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER),
    Field("due_date", "납기", "date"),
    Field("customer_po", "고객 발주 번호"),
    Field("note", "비고", "textarea"),
]
EDIT_FIELDS = HEADER_FIELDS[1:]
ADD_LINE_FIELDS = [
    Field("item_id", "품목", "ref", required=True, ref=PRODUCT, help="박스만 넣으면 속지가 붙어요"),
    Field("qty", "수량(EA)", "decimal", required=True),
    Field("unit_price", "단가(원)", "decimal"),
    Field("due_date", "납기", "date", help="비우면 수주 납기"),
    Field("layout_id", "판 구성", "ref", ref=LAYOUT, help="비우면 품목의 기준 판 구성"),
    Field("design_id", "디자인 작업", "ref", ref=DESIGN, help="비우면 최신 컨펌 버전"),
    Field("plate_type", "판 종류", "choice", choices=md_rules.PLATE_TYPE, help="비우면 기본값"),
    Field(
        "split_delivery",
        "분할 납품",
        "bool",
        help="최종 납기만 넣어요. 납품할 때마다 [납품 요청]으로 생산에 알려요",
    ),
]
LINE_FIELDS = [
    Field("qty", "수량(EA)", "decimal", required=True),
    Field("unit_price", "단가(원)", "decimal"),
    Field("due_date", "납기", "date"),
    Field("layout_id", "판 구성", "ref", ref=LAYOUT),
    Field("design_id", "디자인 작업", "ref", ref=DESIGN),
    Field("supply", "구성품 조달", "choice", choices=rules.SUPPLY, help="구성품 라인만"),
    Field("plate_type", "판 종류", "choice", choices=md_rules.PLATE_TYPE, help="소부 시작 전까지"),
    Field(
        "split_delivery",
        "분할 납품",
        "bool",
        help="최종 납기만 넣어요. 납품할 때마다 [납품 요청]으로 생산에 알려요",
    ),
]
TABS = [
    ("lines", "품목"),
    ("jobs", "판 구성"),
    ("notes", "비고"),  # 12/26 판·제품 비고 (복사본)
    ("check", "확정 검증"),
    ("preorder", "선발주"),
    ("activity", "게시판·기록"),  # 12/25 게시판
    ("history", "변경 이력"),
]
# 품목 탭 보기 세 가지 (12/26, 견적과 같게): 한 화면 · 단계 탭 · 좌우 2단, 사용자마다 쿠키로 기억
ORDER_VIEWS = ("stack", "tabs", "split")
VIEW_COOKIE = "gp-order-view"
# 취소가 있는 수주에만 (12/23): 수주 취소로 생긴 손실과 아직 정할 비용
CANCEL_TAB = ("losses", "취소 손실")
SHEET = Ref(Item, where=lambda m: m.category.in_(("P", "S")))
PREORDER_FIELDS = [
    Field("item_id", "원지·원단", "ref", required=True, ref=SHEET),
    Field("sheet_length", "시트 장(mm)", "int", help="결 방향. 비우면 위 제안의 규격"),
    Field("sheet_width", "시트 폭(mm)", "int"),
    Field("qty", "수량(매)", "decimal", required=True, help="견적 산출 시트 수 또는 직접"),
    Field("note", "비고"),
]
FLAG_LABELS = {
    "risk": "납기 위험",
    "design": "디자인 대기",
    "design_late": "컨펌 기한 지남",
    "die": "목형 대기",
    "due": "납기 미확정",
    "hold": "보류",
}
TAG_LABELS = {
    "due": ("납기 미확정", "chip-orange"),
    "design": ("디자인 미확정", "chip-orange"),
    "die": ("목형 미확정", "chip-orange"),
    "released": ("생산 확정", "chip-green"),
    "review": ("디자인 검토 중", "chip-orange"),
    "review_cond": ("검토 조건부", "chip-orange"),
    "review_no": ("디자인 검토 불가", "chip-red"),
    "sheet_change": ("발주 변경 처리 중", "chip-orange"),
}


def _plate_groups(roots: list[SalesOrderLine]) -> list[tuple[Layout | None, list[SalesOrderLine]]]:
    """수주 라인을 판마다 묶는다 (처음 나온 순서). 판이 없는 라인(구매품)은 라인마다."""
    out: list[tuple[Layout | None, list[SalesOrderLine]]] = []
    at: dict[int, int] = {}
    for ln in roots:
        if ln.layout is None:
            out.append((None, [ln]))
        elif ln.layout.id in at:
            out[at[ln.layout.id]][1].append(ln)
        else:
            at[ln.layout.id] = len(out)
            out.append((ln.layout, [ln]))
    return out


def _review_tag(db: Session, ln: SalesOrderLine) -> list[str]:
    """디자인 검토 표시 (막지 않음, 변경 검토 3.5). 생산 확정한 라인에는 붙이지 않는다."""
    if ln.released_at is not None or ln.status == "cancelled":
        return []
    t = review.tag(review.latest(db, order_line=ln))
    out = [t] if t else []
    if ln.layout is not None and sheet_change.open_change(db, ln.layout) is not None:
        out.append("sheet_change")  # 목형 확정을 막는다 (3.6)
    return out


def _overrun(db: Session, o: SalesOrder, chk: svc.OrderCheck) -> dict[int, str]:
    """라인별 "n% 초과" 표시 (변경 검토 3.3): 생산 확정한 라인은 Job, 아니면 예상
    (판 구성 탭 계산)."""
    out = {
        it.line.id: svc.overrun_label(it.plan.overrun_ratio)
        for jp in chk.jobs
        for it in jp.items
        if it.plan.overrun_qty > 0
    }
    for job in prod.order_jobs(db, o.id):
        for ji in job.items:
            if ji.overrun_qty and ji.required_qty:
                out[ji.order_line_id] = svc.overrun_label(ji.overrun_qty / ji.required_qty)
    return out


def can_release(auth: AuthInfo, o: SalesOrder) -> bool:
    """이 수주 생산 확정 수동 실행: 영업리더·생산리더(전부) 또는 작성한 영업 담당자 (12/18).

    실행은 스케줄과 같은 생산 확정 조건 검사를 거친다 (release.run → 미통과면 확정 안 함)."""
    return auth.can(perm.ORDER_RELEASE) or (
        auth.can(perm.RELEASE_OWN) and o.created_by == auth.user_id
    )


def _order(db: Session, order_id: int) -> SalesOrder:
    o = db.get(SalesOrder, order_id)
    if o is None:
        raise NotFoundError("수주를 찾을 수 없어요.")
    return o


def _line(o: SalesOrder, line_id: int) -> SalesOrderLine:
    line = next((ln for ln in o.lines if ln.id == line_id), None)
    if line is None:
        raise NotFoundError("수주 라인을 찾을 수 없어요.")
    return line


@router.get("")
def list_orders(
    request: Request,
    db: DB,
    q: str | None = None,
    status: str | None = None,
    flag: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    stmt = select(SalesOrder).join(Customer)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                SalesOrder.code.ilike(like),
                SalesOrder.customer_po.ilike(like),
                Customer.name.ilike(like),
                Customer.code.ilike(like),
            )
        )
    if status in rules.ORDER_STATUS:
        stmt = stmt.where(SalesOrder.status == status)
    elif status != "all":
        stmt = stmt.where(SalesOrder.status != "cancelled")
    orders = list(
        db.scalars(stmt.order_by(SalesOrder.due_date.nulls_last(), SalesOrder.id.desc()).limit(300))
        .unique()
        .all()
    )
    flags = {o.id: svc.order_flags(db, o) for o in orders}
    if flag in FLAG_LABELS:
        orders = [o for o in orders if flag in flags[o.id]]
    return render(
        templates,
        request,
        "sales/orders/list.html",
        {
            "page_title": "수주",
            "orders": orders,
            "q": q or "",
            "status": status or "",
            "flag": flag or "",
            "flags": flags,
            "flag_labels": FLAG_LABELS,
            "rules": rules,
            "totals": {o.id: svc.order_total(o) for o in orders},
            # 수주 단계 (12/15): 지금 할 단계와 끝난 라인 수
            "order_steps": (osteps := {o.id: svc.order_steps(o) for o in orders}),
            "steps_now": {oid: svc.order_step_now(st) for oid, st in osteps.items()},
            "can_edit": auth.can(perm.ORDER_EDIT),
            "can_price": auth.can(DATA_PRICE),
            "count": db.scalar(select(func.count()).select_from(SalesOrder)) or 0,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


def _new_page(
    request: Request,
    db: Session,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    return render(
        templates,
        request,
        "sales/new.html",
        {
            "page_title": "새 수주",
            "action": "/sales/orders/new",
            "desc": "견적이 있으면 견적 화면의 '수주로 바꾸기'가 편해요. 만든 뒤 품목을 넣어요.",
            "fields": HEADER_FIELDS,
            "values": values or {},
            "errors": errors or {},
            "options": field_options(db, HEADER_FIELDS),
        },
        status_code=status_code,
        block="form" if errors else "content",
    )


@router.get("/new")
def new_order(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    return _new_page(request, db)


@router.post("/new")
def create_order(
    request: Request,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    try:
        values = parse_row(db, None, data, HEADER_FIELDS, partial=False)
    except FieldErrors as e:
        return _new_page(request, db, data, e.errors, status_code=422)
    o = svc.create_order(db, values)
    return flash_redirect(f"/sales/orders/{o.id}", "created")


def _history(db: Session, o: SalesOrder) -> list[audit.AuditLog]:
    return list(
        db.scalars(
            select(audit.AuditLog)
            .where(audit.AuditLog.entity == "sales_order", audit.AuditLog.entity_id == o.id)
            .order_by(audit.AuditLog.id.desc())
            .limit(100)
        )
    )


def _detail(
    request: Request,
    db: Session,
    o: SalesOrder,
    auth: AuthInfo,
    tab: str = "lines",
    *,
    errors: dict[str, str] | None = None,
    add_values: dict[str, Any] | None = None,
    status_code: int = 200,
    toast: str | None = None,
    step: int | None = None,
) -> Response:
    chk = svc.check_order(db, o)
    tabs = [*TABS, CANCEL_TAB] if costing.has_cancellation(db, o) else TABS
    steps = svc.order_steps(o)
    step_now = svc.order_step_now(steps)
    picked = request.query_params.get("view")
    view = picked if picked in ORDER_VIEWS else request.cookies.get(VIEW_COOKIE)
    ctx: dict[str, Any] = {
        "view": view if view in ORDER_VIEWS else "stack",
        "today": clock.today(),
        "page_title": o.code,
        "o": o,
        "tab": tab if tab in dict(tabs) else "lines",
        "tabs": tabs,
        "rules": rules,
        "chk": chk,
        # 포장 방식 (12/24 D): 생산 확정 전 확인 목록에 구성품마다
        "packing_rows": [(ln, c) for ln in o.lines for c in md.components(db, ln.item_id)]
        if tab == "check"
        else [],
        "process_names": md.process_names(db) if tab == "check" else {},
        "flags": svc.order_flags(db, o),
        "flag_labels": FLAG_LABELS,
        "total": svc.order_total(o),
        "errors": errors or {},
        "can_edit": auth.can(perm.ORDER_EDIT),
        "can_confirm": auth.can(perm.ORDER_CONFIRM),
        "can_release": can_release(auth, o),
        "tags": {ln.id: svc.line_tags(o, ln) + _review_tag(db, ln) for ln in o.lines},
        "reviews": {ln.id: review.latest(db, order_line=ln) for ln in o.lines},
        "can_review_request": auth.can(perm.ORDER_EDIT) and o.status != "cancelled",
        "tag_labels": TAG_LABELS,
        "bought": {ln.id for ln in o.lines if svc.bought_product(ln)},
        "can_purchase": auth.can(perm.ORDER_PURCHASE) and o.status == "confirmed",
        "overrun": _overrun(db, o, chk),
        "pending_release": o.status == "confirmed"
        and any(ln.status == "confirmed" and ln.released_at is None for ln in o.lines),
        "can_price": auth.can(DATA_PRICE),
        "open": o.status == "draft" and auth.can(perm.ORDER_EDIT),
        # 견적품 (12/15, 3.9): 1차 확정 때 붙일 코드 고르기
        "quote_items": [
            (it, svc.code_choice_options(db, it), svc.default_code_choice(db, it))
            for it in {ln.item.id: ln.item for ln in o.lines if ln.item.status == "quote"}.values()
        ]
        if o.status == "draft"
        else [],
        # 수주 단계 (12/15): 표시줄 + 품목 탭 위의 단계 카드 (?step=N, 기본은 지금 할 단계)
        "steps": steps,
        "step_now": step_now,
        "step": step if step in svc.ORDER_STEPS else step_now,
        "due_ready": {ln.id: svc.due_ready(o, ln) for ln in o.lines},
        "release_times": ", ".join(f"{t:%H:%M}" for t in release.release_times(db)),
        # 디자인 없는 줄 → 디자인 의뢰 (12/16): 진행 중 의뢰가 있으면 그 의뢰를 보여 준다
        "line_request": {
            ln.id: req_svc.active_request_of(db, ln.item_id) for ln in o.lines if not ln.design_id
        },
        "can_request": auth.can(perm.REQUEST_EDIT),
        # 생산 확정 뒤 변경 요청 (12/18): 수량 변경·라인 취소는 생산관리 승인 뒤 반영
        "changes": changes.for_order(db, o.id),
        "change_kind": changes.KIND,
        "change_status": changes.STATUS,
        "change_chip": changes.STATUS_CHIP,
        "can_approve": auth.can(prod_perm.CHANGE_APPROVE),
    }
    ctx["pending_lines"] = {}
    for c in ctx["changes"]:
        if c.status == "pending" and c.order_line_id:
            ctx["pending_lines"].setdefault(c.order_line_id, []).append(c)
    if ctx["tab"] == "lines":
        bought = [ln for ln in o.lines if ln.id in ctx["bought"]]
        ctx["buy"] = {ln.id: buy.status(db, ln) for ln in bought}
        ctx["buy_defaults"] = {ln.id: buy.defaults(db, ln) for ln in bought}
        ctx["suppliers"] = (
            list(
                db.scalars(
                    select(Partner)
                    .where(Partner.kind.in_(md_rules.SUPPLIER_KINDS), Partner.is_active.is_(True))
                    .order_by(Partner.name)
                )
            )
            if bought and ctx["can_purchase"]
            else []
        )
        lines = o.lines
        ctx["roots"] = [ln for ln in lines if ln.parent_line_id is None]
        ctx["children"] = {ln.id: [c for c in lines if c.parent_line_id == ln.id] for ln in lines}
        # 판마다 묶어 보기 (12/25 판 대장 4단계): 견적 ②와 같은 모양, 판 사양 요약은 머리 줄에
        ctx["plate_groups"] = _plate_groups(ctx["roots"])
        ctx["plate_summary"] = lambda lay: svc.plate_summary(db, lay)
        ctx["rules_md"] = md_rules
        ctx["fields"] = EDIT_FIELDS
        ctx["values"] = {f.name: display_value(db, f, getattr(o, f.name)) for f in EDIT_FIELDS}
        ctx["add_fields"] = ADD_LINE_FIELDS
        ctx["add_values"] = add_values or {}
        ctx["line_fields"] = LINE_FIELDS
        # 분할 납품 (12/18): 납품 요청·출하 수량
        split = [ln for ln in ctx["roots"] if ln.split_delivery and ln.status != "cancelled"]
        ctx["split_lines"] = split
        ctx["calls"] = {ln.id: svc.delivery_calls(db, ln.id) for ln in split}
        ctx["shipped"] = {ln.id: shipping.shipped_qty(db, ln.id) for ln in split}
        # 부족 마감 (12/18): 일부 출하한 라인
        ctx["shipped_all"] = {
            ln.id: shipping.shipped_qty(db, ln.id)
            for ln in ctx["roots"]
            if ln.released_at and ln.demand_kind == "order"
        }
        lot_ids = {c.job_id for cs in ctx["calls"].values() for c in cs if c.job_id}
        ctx["lot_codes"] = (
            dict(db.execute(select(Job.id, Job.code).where(Job.id.in_(lot_ids))).all())
            if lot_ids
            else {}
        )
        ctx["line_values"] = {
            ln.id: {f.name: display_value(db, f, getattr(ln, f.name)) for f in LINE_FIELDS}
            for ln in lines
        }
        ctx["options"] = field_options(db, EDIT_FIELDS + ADD_LINE_FIELDS + LINE_FIELDS)
        ctx["revision_holds"] = {
            ln.id: new for ln in lines if (new := svc.revision_hold_item(db, ln)) is not None
        }
        ctx["can_change_approve"] = auth.can(prod_perm.CHANGE_APPROVE)
        # 리비전으로 바꾸기 (12/25 Q3): 확정 수주의 제품 라인에 뒤 리비전이 있으면
        ctx["newer_revs"] = (
            {
                ln.id: revs
                for ln in lines
                if ln.demand_kind == "order"
                and ln.status not in ("cancelled", "produced", "shipped")
                and (revs := svc.newer_revisions(db, ln))
            }
            if o.status == "confirmed"
            else {}
        )
        # 준비비 (12/24): 제품 줄마다 세 칸 + 청구 방식, 거래명세서에 넣었는지
        ctx["prep_lines"] = [
            ln for ln in ctx["roots"] if ln.demand_kind == "order" and ln.status != "cancelled"
        ]
        ctx["prep_billed"] = prep.billed(db, (ln.id for ln in ctx["prep_lines"]))
        ctx["prep"] = prep
        ctx["prep_kinds"] = prep.kinds(db)
        ctx["prep_labels"] = prep.labels(db)
        ctx["prep_kind_rates"] = prep.rates(db, ctx["prep_kinds"])
        # 재수주 (12/24): 등록 상태 수주에서 지난 수주 줄을 불러온다
        ctx["reorder"] = (
            reorder.candidates(db, o) if o.status == "draft" and ctx["can_edit"] else []
        )
    elif ctx["tab"] == "jobs":
        ctx["real_jobs"] = prod.order_jobs(db, o.id)
        ctx["jobs"] = {j.layout_id: j for j in ctx["real_jobs"] if j.status != "cancelled"}
        ctx["job_rules"] = job_rules
    elif ctx["tab"] == "preorder":
        ctx["preorders"] = [(r, preorder.po_line_of(db, r)) for r in preorder.preorders(db, o.id)]
        ctx["suggestions"] = preorder.suggest(db, o) if preorder.open_for_preorder(o) else []
        # 기준 단가 (12/16): 견적 산출 → 자재·표준 단가. 영업이 공급사·단가를 확정한다
        ctx["bases"] = {
            (s.item.id, s.size): preorder.price_bases(db, o, s.item, s.size)
            for s in ctx["suggestions"]
        }
        ctx["suppliers"] = list(
            db.scalars(
                select(Partner)
                .where(Partner.kind.in_(md_rules.SUPPLIER_KINDS), Partner.is_active.is_(True))
                .order_by(Partner.name)
            )
        )
        ctx["preorder_open"] = preorder.open_for_preorder(o)
        ctx["change_costs"] = sheet_change.costs_of_order(db, o.id)
        ctx["cost_kinds"] = sheet_change.COST_KIND
        ctx["pre_fields"] = PREORDER_FIELDS
        ctx["options"] = field_options(db, PREORDER_FIELDS)
        ctx["leftover_labels"] = preorder.LEFTOVER
        ctx["can_preorder"] = auth.can(mat_perm.PREORDER)
        ctx["can_leftover"] = auth.can(prod_perm.COST_DECIDE)
    elif ctx["tab"] == "check":
        ctx["release_state"] = release.STATE
        ctx["runs"] = release.order_results(db, o.id)
    elif ctx["tab"] == "notes":
        if o.status != "cancelled":
            order_notes.ensure(db, o)
        ctx["plate_notes"], ctx["line_notes"] = order_notes.note_sets(db, o)
        ctx["note_processes"] = db.execute(
            select(Process.code, Process.name)
            .where(Process.is_active.is_(True))
            .order_by(Process.sort_order, Process.code)
        ).all()
        ctx["can_notes"] = ctx["can_edit"] and o.status != "cancelled"
    elif ctx["tab"] == "history":
        ctx["logs"] = _history(db, o)
    elif ctx["tab"] == "losses":
        ctx["losses"] = costing.order_cancel_losses(db, o)
        ctx["loss_kind"] = costing.LOSS_KIND
        # 금액은 원가 보기 권한 (영업·경리, 12/23). 없으면 항목만
        ctx["can_cost"] = auth.can(DATA_COST)
    if ctx["tab"] in ("lines", "preorder") and o.status == "draft":
        ctx["customer_stock"] = mat.customer_stock(db, o.customer_id)
    resp = render(
        templates,
        request,
        "sales/orders/detail.html",
        ctx,
        status_code=status_code,
        block="tab" if request.headers.get("HX-Target") == "tab" else "content",
        toast=toast,
    )
    if picked in ORDER_VIEWS:
        resp.set_cookie(VIEW_COOKIE, picked, max_age=365 * 86400, samesite="lax")
    return resp


@router.get("/{order_id}")
def order_detail(
    request: Request,
    order_id: int,
    db: DB,
    tab: str = "lines",
    step: int | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    # 상세는 디자인 조회로도 (링크), 생산 확정 실행 권한(생산리더)으로도 (12/18).
    # 생산관리도 (12/23): 컨펌 기한·변경 결과 알림이 수주로 간다. 목록은 여전히 영업 조회
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW, perm.ORDER_RELEASE, prod_perm.PLAN_EDIT)
    return _detail(request, db, _order(db, order_id), auth, tab, step=step)


@router.post("/{order_id}")
def update_order(
    request: Request,
    order_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    try:
        values = parse_row(db, None, data, EDIT_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, o, auth, errors=e.errors, status_code=422)
    svc.update_order(db, o, values)
    return _detail(request, db, o, auth, toast="저장했어요")


# ---------------------------------------------------------------- 원지·원단 선발주 (v1.4 3.10)


def _preorder(o: SalesOrder, db: Session, req_id: int) -> Requirement:
    r = db.get(Requirement, req_id)
    if r is None or r.order_id != o.id or not r.preorder:
        raise NotFoundError("선발주를 찾을 수 없어요.")
    return r


@router.post("/{order_id}/preorders")
def add_preorder(
    request: Request,
    order_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, mat_perm.PREORDER)
    o = _order(db, order_id)
    try:
        values = parse_row(db, None, data, PREORDER_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, o, auth, "preorder", errors=e.errors, status_code=422)
    md.check_size_pair(values.get("sheet_length"), values.get("sheet_width"))
    partner = str(data.get("partner_id") or "").strip()
    raw = str(data.get("unit_price") or "").replace(",", "").strip()
    try:
        price = Decimal(raw) if raw else None
    except InvalidOperation:
        raise BusinessError("단가는 숫자로 넣어 주세요.") from None
    preorder.create(
        db,
        o,
        values["item_id"],
        values["qty"],
        note=values.get("note"),
        partner_id=int(partner) if partner.isdigit() else None,
        unit_price=price,
        size=SheetSize(values.get("sheet_length"), values.get("sheet_width")),
    )
    return _detail(request, db, o, auth, "preorder", toast="선발주 발주서 초안을 만들었어요")


@router.post("/{order_id}/preorders/{req_id}/settle")
def settle_preorder(
    request: Request, order_id: int, req_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """취소된 수주의 선발주 정리 (12/23): 초안이면 지우고, 보낸 발주면 남는 수량으로."""
    require_perm(auth, mat_perm.PREORDER, prod_perm.COST_DECIDE)
    o = _order(db, order_id)
    msg = preorder.settle_cancelled(db, _preorder(o, db, req_id))
    return _detail(request, db, o, auth, "preorder", toast=msg)


@router.post("/{order_id}/preorders/{req_id}/cancel")
def cancel_preorder(
    request: Request, order_id: int, req_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, mat_perm.PREORDER)
    o = _order(db, order_id)
    preorder.cancel(db, _preorder(o, db, req_id))
    return _detail(request, db, o, auth, "preorder", toast="선발주를 취소했어요")


@router.post("/{order_id}/preorders/{req_id}/leftover")
def preorder_leftover(
    request: Request,
    order_id: int,
    req_id: int,
    db: DB,
    option: str = Form(...),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, prod_perm.COST_DECIDE)
    o = _order(db, order_id)
    preorder.decide_leftover(db, _preorder(o, db, req_id), option)
    return _detail(request, db, o, auth, "preorder", toast="남는 수량 처리를 바꿨어요")


@router.post("/{order_id}/notes")
async def save_notes(
    request: Request, order_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """수주 비고 탭 저장 (12/26): 판·제품마다 기본 비고 + 공정 비고. 기준정보는 그대로."""
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    if o.status == "cancelled":
        raise BusinessError("취소된 수주예요.")
    order_notes.ensure(db, o)
    form = await request.form()
    plates, lines = order_notes.note_sets(db, o)
    n = 0
    for ns in (*plates, *lines):
        if f"{ns.prefix}note" not in form:
            continue
        base = str(form.get(f"{ns.prefix}note") or "")
        n += order_notes.save(db, o, ns.kind, ns.key, base, note_rows(form, ns.prefix))
    toast = "비고를 저장했어요" if n else "바뀐 비고가 없어요"
    return _detail(request, db, o, auth, "notes", toast=toast)


@router.post("/{order_id}/lines")
def add_line(
    request: Request,
    order_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    try:
        values = parse_row(db, None, data, ADD_LINE_FIELDS, partial=False)
    except FieldErrors as e:
        return _detail(request, db, o, auth, errors=e.errors, add_values=data, status_code=422)
    svc.add_order_line(db, o, values)
    return _detail(request, db, o, auth, toast="품목을 넣었어요")


@router.post("/{order_id}/lines/{line_id}")
def update_line(
    request: Request,
    order_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    line = _line(o, line_id)
    try:
        values = parse_row(db, None, data, LINE_FIELDS, partial=True)
    except FieldErrors as e:
        return _detail(request, db, o, auth, errors=e.errors, status_code=422)
    # 분할 납품 체크 칸: 칸이 있던 양식만 (체크를 풀면 칸이 안 와서 split_shown으로 안다)
    if line.demand_kind == "order" and not line.released_at and data.get("split_shown"):
        values["split_delivery"] = bool(data.get("split_delivery"))
    warnings = _apply_line(db, o, line, values, str(data.get("change_reason") or ""))
    return _detail(request, db, o, auth, toast=warnings[0] if warnings else "저장했어요")


def _apply_line(
    db: Session, o: SalesOrder, line: SalesOrderLine, values: dict[str, Any], reason: str
) -> list[str]:
    """줄 고치기 (한 줄 양식·한 번 저장 같이). 판 종류는 확정 뒤에도 소부 시작 전까지(같은 Job
    라인 같이, v1.4 3.6), 생산 확정한 라인의 수량·납기는 생산관리 변경 요청(12/18)."""
    plate_type = values.pop("plate_type", None)
    warnings: list[str] = []
    if plate_type and plate_type != line.plate_type:
        warnings += svc.set_plate_type(db, o, line, plate_type)
    qty = values.get("qty")
    if svc.released(o, line) and qty is not None and qty != line.qty:
        values.pop("qty")
        changes.request_qty(db, o, line, qty, reason)
        warnings.insert(0, "수량 변경을 생산관리에 요청했어요. 승인되면 바뀌어요")
    due = values.get("due_date")
    if svc.released(o, line) and due is not None and due != line.due_date:
        values.pop("due_date")
        changes.request_due(db, o, line, due, reason)
        warnings.insert(0, "납기 변경을 생산관리에 요청했어요. 승인되면 바뀌어요")
    if values:
        warnings += svc.update_order_line(db, o, line, values)
    return warnings


# 한 번 저장 (12/26): 표의 줄 칸 이름 → 줄 필드
SAVE_LINE_KEYS = {"qty": "qty", "price": "unit_price", "due": "due_date", "pt": "plate_type"}


@router.post("/{order_id}/save")
async def save_order(
    request: Request, order_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """품목 탭 아래 [저장] 한 번 (12/26 견적처럼): 기본 정보 + 줄마다 수량·단가·납기·판 종류·분할
    납품 + 준비비. 바뀐 것만 고친다. 생산 확정한 줄의 수량·납기는 변경 사유와 함께 생산관리에
    요청."""
    require_perm(auth, perm.ORDER_EDIT)
    form = await request.form()
    data = {k: v for k, v in form.items() if isinstance(v, str)}
    o = _order(db, order_id)
    fields = {f.name: f for f in LINE_FIELDS}
    reason = str(data.get("change_reason") or "")
    warnings: list[str] = []
    changed = 0
    # 기본 정보
    if any(f.name in data for f in EDIT_FIELDS):
        try:
            head = parse_row(db, None, data, EDIT_FIELDS, partial=False)
        except FieldErrors as e:
            return _detail(request, db, o, auth, errors=e.errors, status_code=422)
        if any(head[k] != getattr(o, k) for k in head):
            svc.update_order(db, o, head)
            changed += 1
    # 줄
    for ln in list(o.lines):
        if f"ln-{ln.id}" not in data or ln.status == "cancelled":
            continue
        raw = {
            fn: data[f"{key}-{ln.id}"]
            for key, fn in SAVE_LINE_KEYS.items()
            if f"{key}-{ln.id}" in data
        }
        try:
            values = parse_row(db, None, raw, [fields[k] for k in raw], partial=True)
        except FieldErrors as e:
            msg = "; ".join(f"{fields[k].label} {v}" for k, v in e.errors.items())
            raise BusinessError(f"{ln.item.name}: {msg}") from e
        values = {k: v for k, v in values.items() if v is not None and v != getattr(ln, k)}
        if data.get(f"split-shown-{ln.id}"):
            split = bool(data.get(f"split-{ln.id}"))
            if split != ln.split_delivery:
                values["split_delivery"] = split
        if values:
            warnings += _apply_line(db, o, ln, values, reason)
            changed += 1
    # 준비비
    for ln in o.lines:
        rows = prep.parse_rows(form, f"l{ln.id}_")
        if rows is None or ln.demand_kind != "order" or ln.status == "cancelled":
            continue
        billing = str(form.get(f"l{ln.id}_prep_billing") or "") or None
        before = prep.fees(ln), ln.prep_billing
        svc.set_order_prep(db, o, ln, None, billing, rows)
        if (prep.fees(ln), ln.prep_billing) != before:
            changed += 1
    toast = warnings[0] if warnings else ("저장했어요" if changed else "바뀐 것이 없어요")
    return _detail(request, db, o, auth, toast=toast)


@router.post("/{order_id}/lines/{line_id}/prep")
async def set_prep(
    request: Request,
    order_id: int,
    line_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """준비비 (영업, 12/24): 항목 표(12/26) + 청구 방식. 이미 거래명세서에 넣은 항목은 못 고친다."""
    require_perm(auth, perm.ORDER_EDIT)
    form = await request.form()
    o = _order(db, order_id)
    line = _line(o, line_id)
    billing = str(form.get("prep_billing") or "") or None
    data = {k: v for k, v in form.multi_items() if not hasattr(v, "read")}
    svc.set_order_prep(db, o, line, prep.parse_fees(data), billing, prep.parse_rows(form))
    return _detail(request, db, o, auth, toast="준비비를 저장했어요")


@router.post("/{order_id}/reorder")
def add_from_last(
    request: Request,
    order_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """지난 수주 불러오기 (12/24): pick-{줄 id} 체크, qty-{줄 id}, due-{줄 id}."""
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    picks: list[reorder.Pick] = []
    for key in data:
        if not key.startswith("pick-"):
            continue
        line_id = int(key.removeprefix("pick-"))
        raw = str(data.get(f"qty-{line_id}") or "").replace(",", "").strip()
        due = str(data.get(f"due-{line_id}") or "").strip()
        try:
            qty = Decimal(raw) if raw else Decimal(0)
            day = date.fromisoformat(due) if due else None
        except ArithmeticError, ValueError:
            raise BusinessError("수량은 숫자로, 납기는 날짜로 넣어 주세요.") from None
        picks.append(reorder.Pick(line_id, qty, day))
    made = reorder.add_from_last(db, o, picks)
    sources = ", ".join(f"{ln.item.name} {src}" for ln, src in made)
    return _detail(request, db, o, auth, toast=f"{len(made)}개 품목을 넣었어요 (단가: {sources})")


@router.post("/{order_id}/lines/{line_id}/delete")
def delete_line(
    request: Request, order_id: int, line_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    svc.delete_order_line(db, o, _line(o, line_id))
    return _detail(request, db, o, auth, toast="품목을 뺐어요")


@router.post("/{order_id}/lines/{line_id}/cancel")
def cancel_line(
    request: Request,
    order_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_CONFIRM)
    o = _order(db, order_id)
    line = _line(o, line_id)
    if svc.released(o, line):  # 생산 확정한 라인 (12/18): 생산관리 승인 뒤 취소
        reason = str(data.get("reason") or data.get("change_reason") or "")
        changes.request_cancel(db, o, line, reason)
        return _detail(request, db, o, auth, toast="라인 취소를 생산관리에 요청했어요")
    warnings = svc.cancel_order_line(db, o, line)
    return _detail(request, db, o, auth, toast=warnings[0] if warnings else "취소했어요")


@router.post("/{order_id}/lines/{line_id}/revision")
def swap_revision(
    request: Request,
    order_id: int,
    line_id: int,
    db: DB,
    item_id: int = Form(...),
    reason: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """리비전으로 바꾸기 (12/25 Q3): 생산 확정한 라인은 게시판 변경 요청 → 생산리더 승인."""
    require_perm(auth, perm.ORDER_CONFIRM)
    o = _order(db, order_id)
    line = _line(o, line_id)
    new = db.get(Item, item_id)
    if new is None:
        raise NotFoundError("리비전을 찾을 수 없어요.")
    if svc.released(o, line):
        changes.request_revision_swap(db, o, line, new, reason)
        return _detail(request, db, o, auth, toast="리비전 바꾸기를 생산리더에게 요청했어요")
    msgs = svc.swap_line_revision(db, o, line, new)
    return _detail(request, db, o, auth, toast=msgs[-1])


@router.post("/{order_id}/lines/{line_id}/revision-hold")
def revision_hold(
    request: Request,
    order_id: int,
    line_id: int,
    db: DB,
    action: str = Form(...),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """리비전 바꾸기로 보류한 라인 (소부 시작): 생산리더가 계속할지 바꿀지 정한다."""
    require_perm(auth, prod_perm.CHANGE_APPROVE)
    o = _order(db, order_id)
    msgs = svc.resolve_revision_hold(db, o, _line(o, line_id), action)
    return _detail(request, db, o, auth, toast=msgs[-1])


@router.post("/{order_id}/changes/{req_id}/withdraw")
def withdraw_change(
    request: Request, order_id: int, req_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    cr = changes.get(db, req_id)
    if cr.order_id != o.id:
        raise NotFoundError("변경 요청을 찾을 수 없어요.")
    changes.withdraw(db, cr)
    return _detail(request, db, o, auth, toast="변경 요청을 철회했어요")


@router.post("/{order_id}/confirm")
def confirm(
    order_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """1차 확정 (변경 검토 3.1). 디자인·목형 미확정이어도 확정한다.
    견적품은 고른 코드(code-<품목 id> = new | rev:<id> | same:<id>)로 정식 품목이 된다 (3.9)."""
    require_perm(auth, perm.ORDER_CONFIRM)
    choices = {
        int(k.removeprefix("code-")): str(v)
        for k, v in data.items()
        if k.startswith("code-") and k.removeprefix("code-").isdigit()
    }
    svc.confirm_order(db, _order(db, order_id), choices)
    return flash_redirect(f"/sales/orders/{order_id}", "order_confirmed")


@router.post("/{order_id}/lines/{line_id}/due-confirm")
def due_confirm(
    request: Request, order_id: int, line_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """납기 최종 확정 (담당 영업, 라인별). 다음 생산 확정 때 생산으로 내려간다."""
    require_perm(auth, perm.ORDER_CONFIRM)
    o = _order(db, order_id)
    svc.confirm_due(db, o, _line(o, line_id))
    return _detail(request, db, o, auth, toast="납기를 확정했어요. 다음 생산 확정 때 내려가요")


@router.post("/{order_id}/lines/{line_id}/purchase")
def purchase_line(
    request: Request,
    order_id: int,
    line_id: int,
    db: DB,
    partner_id: str = Form(""),
    qty: str = Form(""),
    unit_price: str = Form(""),
    required_date: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """구매 완제품 발주 (영업, 변경 검토 3.2): 발주서를 만들어 공급사에 보낸다."""
    require_perm(auth, perm.ORDER_PURCHASE)
    o = _order(db, order_id)
    try:
        q = Decimal(qty.replace(",", "").strip() or "0")
        price = Decimal(unit_price.replace(",", "").strip()) if unit_price.strip() else None
        due = date.fromisoformat(required_date) if required_date.strip() else None
    except InvalidOperation, ValueError:
        raise BusinessError("수량·단가·입고일을 확인해 주세요.") from None
    po = buy.purchase(
        db,
        o,
        _line(o, line_id),
        partner_id=int(partner_id) if partner_id.isdigit() else None,
        qty=q,
        unit_price=price,
        required_date=due,
    )
    return _detail(request, db, o, auth, toast=f"구매 발주 {po.code}를 보냈어요")


@router.post("/{order_id}/change-costs")
def add_change_cost(
    order_id: int,
    db: DB,
    kind: str = Form(""),
    amount: str = Form(""),
    note: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """변경 비용 기록 (변경 검토 3.6): 고객 청구·영업비·손실 처리, 수주에 연결만."""
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    try:
        value = Decimal(amount.replace(",", "").strip())
    except InvalidOperation as e:
        raise BusinessError("금액을 확인해 주세요.") from e
    sheet_change.add_cost(db, o, sheet_change.CostInput(o.id, kind, value, note))
    return flash_redirect(f"/sales/orders/{order_id}?tab=preorder", "cost_added")


@router.post("/{order_id}/release")
def release_now(
    request: Request, order_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """이 수주만 지금 생산 확정 (급한 건). 스케줄잡과 같은 검사를 한다."""
    o = _order(db, order_id)
    if not can_release(auth, o):
        require_perm(auth, perm.ORDER_RELEASE)  # 권한 없음 응답
    r = release.run(db, order=o)
    if r.released:
        msg = f"생산 확정 {r.released}건"
    elif r.failed:
        msg = "생산 확정 미통과: 확정 검증 탭을 확인해 주세요"
    else:
        msg = "생산 확정할 라인이 없어요 (납기·디자인·목형 확정 대기)"
    return _detail(request, db, o, auth, "jobs" if r.released else "check", toast=msg)


@router.get("/{order_id}/cancel-check")
def cancel_check(
    request: Request, order_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """수주 전체 취소 확인 팝업 (12/18): 막는 문제·영향을 보여 주고 확인 뒤 취소(요청)."""
    require_perm(auth, perm.ORDER_CONFIRM)
    o = _order(db, order_id)
    pending = [cr for cr in changes.pending(db, order_id=o.id) if cr.kind == "cancel_order"]
    return render(
        templates,
        request,
        "sales/orders/cancel_check.html",
        {
            "page_title": f"수주 취소 확인 {o.code}",
            "o": o,
            "blocks": svc.cancel_blocks(db, o) if o.status != "cancelled" else [],
            "impact": svc.cancel_impact(db, o) if o.status != "cancelled" else [],
            "released": svc.order_released(o),
            "pending": pending,
        },
    )


@router.post("/{order_id}/cancel-request")
def cancel_request(
    order_id: int,
    db: DB,
    reason: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """생산 확정한 수주 전체 취소 요청 → 생산리더 승인, 영업리더 알림 (12/18)."""
    require_perm(auth, perm.ORDER_CONFIRM)
    changes.request_cancel_order(db, _order(db, order_id), reason)
    return flash_redirect(f"/sales/orders/{order_id}", "cancel_requested")


@router.post("/{order_id}/cancel")
def cancel(
    order_id: int,
    db: DB,
    reason: str | None = Form(None),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ORDER_CONFIRM)
    out = svc.cancel_order(db, _order(db, order_id), reason)
    return flash_redirect(f"/sales/orders/{order_id}", "order_cancelled" if out else "cancelled")


@router.post("/{order_id}/lines/{line_id}/delivery-calls")
def add_delivery_call(
    request: Request,
    order_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """분할 납품 요청 (12/18): 이번 납품 수량·납기를 생산관리에 알린다."""
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    line = _line(o, line_id)
    try:
        qty = Decimal(str(data.get("qty") or "").replace(",", ""))
    except InvalidOperation:
        raise BusinessError("수량을 숫자로 넣어 주세요.") from None
    due = date.fromisoformat(str(data["due_date"])) if data.get("due_date") else None
    svc.request_delivery(db, o, line, qty, due, data.get("note"))
    return _detail(request, db, o, auth, toast="납품 요청을 생산관리에 보냈어요")


@router.post("/{order_id}/lines/{line_id}/short-close")
def short_close(
    request: Request,
    order_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """부족 마감 (12/18): 고객이 덜 받기로 해 출하한 수량으로 라인을 끝낸다."""
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    line = _line(o, line_id)
    short = svc.short_close_line(db, o, line, str(data.get("reason") or ""))
    return _detail(request, db, o, auth, toast=f"부족 마감했어요 ({short:,.0f}개 덜 출하)")


@router.post("/{order_id}/delivery-calls/{call_id}/cancel")
def cancel_delivery_call(
    request: Request, order_id: int, call_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.ORDER_EDIT)
    o = _order(db, order_id)
    call = db.get(DeliveryCall, call_id)
    if call is None or call.order_line_id not in {ln.id for ln in o.lines}:
        raise NotFoundError("납품 요청을 찾을 수 없어요.")
    svc.cancel_delivery_call(db, call)
    return _detail(request, db, o, auth, toast="납품 요청을 취소했어요")
