"""디자인 의뢰 (설계 v1.4 개정안 3.2·3.8).

- 의뢰는 업체 1곳 + 제품 여러 개다. 견적에서 요청하거나(견적 1건에만 연결) 제품에서 바로 만든다.
- 사양은 품목에 있고 사양 차수로 관리한다. 의뢰 제품은 합판 요청값과 디자인부가 확인한 차수만 둔다.
- 한 제품은 진행 중인 의뢰 1건에만 들어간다.
- 견적에서 만든 의뢰에 제품을 더하려면 견적에 먼저 넣고 그 견적 줄을 연결한다.
- 합판 여부는 영업이 판단해 의뢰하고, 디자인부가 합판 구성으로 최종 확정한다 (여기서는 검사 안 함).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify, numbering, setting
from app.core.auth.models import AppUser
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item, Layout, SpecRevision
from app.domain.sales import permissions as perm
from app.domain.sales import rules
from app.domain.sales.models import Design, DesignRequest, DesignRequestItem, Quote, QuoteLine
from app.domain.sales.service import _customer, _product, create_design, link_quote_layouts

HEADER_FIELDS = ("title", "due_date", "contact_name", "designer_id", "note")
ITEM_FIELDS = (
    "req_layout",
    "req_up",
    "req_sheet_item_id",
    "req_sheet_length",
    "req_sheet_width",
    "req_liner_length",
    "req_liner_width",
    "est_qty",
    "note",
)


# ================================================================ 조회


def designer_choices(db: Session) -> list[tuple[int, str]]:
    """디자인 담당자로 요청할 수 있는 사람: 디자인 작업 권한이 있는 내부 사용자.

    시스템 관리자('*')는 권한만으로는 담당자가 아니라서 뺀다 (12/16).
    """
    ids = users_with_permission(db, perm.DESIGN_EDIT, explicit=True)
    if not ids:
        return []
    rows = db.execute(select(AppUser.id, AppUser.name).where(AppUser.id.in_(ids))).all()
    return sorted(((i, n) for i, n in rows), key=lambda r: r[1])


def _check_designer(db: Session, values: dict[str, Any]) -> None:
    v = values.get("designer_id")
    if v in (None, ""):
        values["designer_id"] = None
        return
    try:
        uid = int(v)
    except TypeError, ValueError:
        raise BusinessError("디자인 담당자를 목록에서 골라 주세요.") from None
    if uid not in {i for i, _ in designer_choices(db)}:
        raise BusinessError("디자인 작업 권한이 있는 사람만 담당자로 요청할 수 있어요.")
    values["designer_id"] = uid


def get_request(db: Session, request_id: int) -> DesignRequest:
    req = db.get(DesignRequest, request_id)
    if req is None:
        raise NotFoundError("디자인 의뢰를 찾을 수 없어요.")
    return req


def get_request_item(req: DesignRequest, ri_id: int) -> DesignRequestItem:
    ri = next((x for x in req.items if x.id == ri_id), None)
    if ri is None:
        raise NotFoundError("의뢰 제품을 찾을 수 없어요.")
    return ri


def active_request_of_quote(db: Session, quote_id: int) -> DesignRequest | None:
    """이 견적의 진행 중 의뢰 (12/15: 견적 하나에 하나만)."""
    return db.scalars(
        select(DesignRequest).where(
            DesignRequest.quote_id == quote_id,
            DesignRequest.status.in_(rules.REQUEST_ACTIVE),
        )
    ).first()


def active_request_of(
    db: Session, item_id: int, exclude_request_id: int | None = None
) -> DesignRequest | None:
    """이 제품이 들어 있는 진행 중 의뢰 (없으면 None)."""
    stmt = (
        select(DesignRequest)
        .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
        .where(
            DesignRequestItem.item_id == item_id,
            DesignRequest.status.in_(rules.REQUEST_ACTIVE),
        )
    )
    if exclude_request_id is not None:
        stmt = stmt.where(DesignRequest.id != exclude_request_id)
    return db.scalars(stmt).first()


def requests_of_quote(db: Session, quote_id: int) -> list[DesignRequest]:
    return list(
        db.scalars(
            select(DesignRequest)
            .where(DesignRequest.quote_id == quote_id)
            .order_by(DesignRequest.id.desc())
        )
    )


def item_unacked(ri: DesignRequestItem) -> int:
    """디자인부가 아직 확인하지 않은 사양 차수 수."""
    return max(0, (ri.item.spec_rev or 0) - (ri.ack_rev or 0))


def unacked(req: DesignRequest) -> int:
    if req.status not in rules.REQUEST_TRACKED:
        return 0
    return sum(item_unacked(ri) for ri in req.items)


def designs_of(db: Session, req: DesignRequest) -> dict[int, list[Design]]:
    ids = [ri.id for ri in req.items]
    out: dict[int, list[Design]] = {i: [] for i in ids}
    if ids:
        for d in db.scalars(
            select(Design).where(Design.request_item_id.in_(ids)).order_by(Design.version)
        ):
            assert d.request_item_id is not None
            out[d.request_item_id].append(d)
    return out


def unlinked_quote_lines(db: Session, req: DesignRequest) -> list[QuoteLine]:
    """견적에서 만든 의뢰: 아직 어느 진행 중 의뢰에도 없는 그 견적의 줄 (연결 후보)."""
    if req.quote is None:
        return []
    return [ln for ln in req.quote.lines if active_request_of(db, ln.item_id) is None]


def list_requests(
    db: Session, q: str | None = None, status: str | None = None, limit: int = 200
) -> list[DesignRequest]:
    stmt = select(DesignRequest)
    if status == "active":
        stmt = stmt.where(DesignRequest.status.in_(rules.REQUEST_ACTIVE))
    elif status in rules.REQUEST_STATUS:
        stmt = stmt.where(DesignRequest.status == status)
    if q:
        like = f"%{q.strip()}%"
        from app.domain.masterdata.models import Customer

        stmt = stmt.join(Customer, Customer.id == DesignRequest.customer_id).where(
            DesignRequest.code.ilike(like)
            | DesignRequest.title.ilike(like)
            | Customer.name.ilike(like)
        )
    return list(
        db.scalars(
            stmt.order_by(DesignRequest.due_date.nulls_last(), DesignRequest.id.desc()).limit(limit)
        ).unique()
    )


# ================================================================ 만들기


def _check_free(db: Session, item: Item, req: DesignRequest | None) -> None:
    other = active_request_of(db, item.id, exclude_request_id=req.id if req else None)
    if other is not None:
        raise BusinessError(
            f"{item.code}은(는) 진행 중인 의뢰 {other.code}에 이미 있어요.",
            "같은 제품으로 의뢰를 두 번 만들 수 없어요. 그 의뢰를 쓰거나 중지한 뒤 다시 해 주세요.",
        )


def _new_request(
    db: Session, customer_id: int, quote_id: int | None, values: dict
) -> DesignRequest:
    today = clock.today()
    _check_designer(db, values)
    req = DesignRequest(
        code=numbering.next_number(db, "design_request", date=today),
        customer_id=customer_id,
        quote_id=quote_id,
        status="draft",
        **{k: values.get(k) for k in HEADER_FIELDS},
    )
    db.add(req)
    db.flush()
    return req


def _fill_title(req: DesignRequest) -> None:
    """제목을 비우면 '제품명-의뢰' (여러 개면 '첫 제품명 외 N개-의뢰', 12/15)."""
    if (req.title or "").strip() or not req.items:
        return
    first = req.items[0].item.name
    more = len(req.items) - 1
    req.title = f"{first} 외 {more}개-의뢰" if more else f"{first}-의뢰"


def _next_seq(req: DesignRequest) -> int:
    return max((ri.seq for ri in req.items), default=0) + 10


def _add_from_line(db: Session, req: DesignRequest, ln: QuoteLine) -> DesignRequestItem:
    _check_free(db, ln.item, req)
    lay = ln.layout
    size = lay.size if lay else (ln.size or ln.item.size)
    liner = lay.liner_size if lay else (ln.liner_size or ln.item.liner_size)
    ri = DesignRequestItem(
        request_id=req.id,
        seq=_next_seq(req),
        item_id=ln.item_id,
        quote_line_id=ln.id,
        req_layout="gang" if lay is not None and lay.layout_type != "single" else "single",
        req_up=ln.up,
        req_sheet_item_id=ln.sheet_item_id,
        req_sheet_length=size.length,
        req_sheet_width=size.width,
        req_liner_length=liner.length,
        req_liner_width=liner.width,
        est_qty=", ".join(f"{t.qty:,}" for t in ln.tiers) or None,
    )
    req.items.append(ri)
    db.flush()
    return ri


def _add_product(db: Session, req: DesignRequest, item: Item) -> DesignRequestItem:
    _check_free(db, item, req)
    if any(ri.item_id == item.id for ri in req.items):
        raise BusinessError(f"{item.code}은(는) 이미 이 의뢰에 있어요.")
    ri = DesignRequestItem(
        request_id=req.id,
        seq=_next_seq(req),
        item_id=item.id,
        req_layout="single",
        req_sheet_item_id=item.base_sheet_item_id,
        req_sheet_length=item.sheet_length,
        req_sheet_width=item.sheet_width,
        req_liner_length=item.liner_length,
        req_liner_width=item.liner_width,
    )
    req.items.append(ri)
    db.flush()
    return ri


def create_from_quote(
    db: Session, q: Quote, line_ids: list[int], values: dict[str, Any] | None = None
) -> DesignRequest:
    """견적 → 디자인 의뢰 요청. 고른 견적 줄의 제품이 의뢰 제품이 된다 (의뢰는 이 견적 1건에만).
    만들면서 바로 제출한다 (디자인부 접수 대기, 12/15). 빠진 정보가 있으면 만들지 않는다."""
    if q.status not in ("draft", "sent"):
        raise BusinessError("작성·제출 상태 견적에서만 디자인 의뢰를 요청할 수 있어요.")
    lines = [ln for ln in q.lines if ln.id in set(line_ids)]
    if not lines:
        raise BusinessError("의뢰할 견적 줄을 골라 주세요.")
    if (cur := active_request_of_quote(db, q.id)) is not None:
        raise BusinessError(
            f"이 견적에는 진행 중인 디자인 의뢰가 있어요 ({cur.code}).",
            "견적 하나에 진행 중인 의뢰는 하나예요. 그 의뢰에 제품을 더해 주세요.",
        )
    req = _new_request(db, q.customer_id, q.id, values or {})
    for ln in lines:
        _add_from_line(db, req, ln)
    _fill_title(req)
    link_quote_layouts(db, q)
    audit.record(
        db,
        "create",
        "design_request",
        req.id,
        summary=f"{req.code} ← {q.code} ({len(lines)}개 제품)",
    )
    submit(db, req)  # 견적에서 의뢰하면 바로 접수 대기 (12/15)
    return req


def create_from_items(
    db: Session, customer_id: Any, item_ids: list[int], values: dict[str, Any] | None = None
) -> DesignRequest:
    """제품 → 디자인 의뢰 (견적과 연결하지 않음). 기존 제품의 디자인 변경 등."""
    cust = _customer(db, customer_id)
    if not item_ids:
        raise BusinessError("의뢰할 제품을 골라 주세요.")
    items = [_product(db, i, cust.id) for i in dict.fromkeys(item_ids)]
    req = _new_request(db, cust.id, None, values or {})
    for item in items:
        _add_product(db, req, item)
    _fill_title(req)
    audit.record(
        db, "create", "design_request", req.id, summary=f"{req.code} ({len(items)}개 제품)"
    )
    return req


# ================================================================ 고치기


def _active(req: DesignRequest) -> None:
    if req.status not in rules.REQUEST_ACTIVE:
        raise BusinessError(f"{rules.REQUEST_STATUS[req.status]}된 의뢰는 고칠 수 없어요.")


def _editable(req: DesignRequest) -> None:
    if req.status not in rules.REQUEST_EDITABLE:
        raise BusinessError(
            "작성·보완 요청 상태에서만 고칠 수 있어요.",
            "제출한 뒤에는 디자인부가 보완 요청을 해야 고칠 수 있어요.",
        )


def update_request(db: Session, req: DesignRequest, values: dict[str, Any]) -> DesignRequest:
    """의뢰 정보는 작성·보완 요청 상태에서만 (12/15: 제출 뒤엔 조회만)."""
    _editable(req)
    if "designer_id" in values:
        _check_designer(db, values)
    before = audit.snapshot(req)
    for k in HEADER_FIELDS:
        if k in values:
            setattr(req, k, values[k])
    _fill_title(req)
    audit.record(
        db,
        "update",
        "design_request",
        req.id,
        before=before,
        after=audit.snapshot(req),
        summary=req.code,
    )
    return req


def update_request_item(
    db: Session, req: DesignRequest, ri: DesignRequestItem, values: dict[str, Any]
) -> DesignRequestItem:
    """합판 요청값 (단독/합판, 예상 조, 시트) · 예상 수량 · 메모."""
    _active(req)
    if values.get("req_layout") and values["req_layout"] not in rules.REQ_LAYOUT:
        raise BusinessError("합판 요청은 단독 또는 합판이에요.")
    if values.get("req_up") is not None and values["req_up"] <= 0:
        raise BusinessError("예상 조는 1 이상이어야 해요.")
    before = audit.snapshot(ri)
    for k in ITEM_FIELDS:
        if k in values:
            setattr(ri, k, values[k])
    audit.record(
        db,
        "update_item",
        "design_request",
        req.id,
        before=before,
        after=audit.snapshot(ri),
        summary=f"{req.code} {ri.item.code}",
    )
    return ri


def add_items(db: Session, req: DesignRequest, item_ids: list[int]) -> list[DesignRequestItem]:
    """제품에서 만든 의뢰에 제품 추가. 견적에서 만든 의뢰는 견적 줄을 연결해야 한다."""
    _active(req)
    if req.quote_id is not None:
        raise BusinessError(
            "견적에서 만든 의뢰는 제품을 직접 더할 수 없어요.",
            f"견적 {req.quote.code if req.quote else ''}에 제품을 넣은 뒤 그 줄을 연결해 주세요.",
        )
    added = [_add_product(db, req, _product(db, i, req.customer_id)) for i in item_ids]
    _after_add(db, req, [ri.item for ri in added])
    return added


def link_quote_lines(
    db: Session, req: DesignRequest, line_ids: list[int]
) -> list[DesignRequestItem]:
    """견적에서 만든 의뢰에 같은 견적의 줄 연결 (중간에 제품 추가)."""
    _active(req)
    if req.quote is None:
        raise BusinessError("견적과 연결되지 않은 의뢰예요. 제품을 직접 더해 주세요.")
    lines = [ln for ln in req.quote.lines if ln.id in set(line_ids)]
    if not lines:
        raise BusinessError("연결할 견적 줄을 골라 주세요.")
    added = []
    for ln in lines:
        if any(ri.item_id == ln.item_id for ri in req.items):
            raise BusinessError(f"{ln.item.code}은(는) 이미 이 의뢰에 있어요.")
        added.append(_add_from_line(db, req, ln))
    link_quote_layouts(db, req.quote)
    _after_add(db, req, [ri.item for ri in added])
    return added


def _after_add(db: Session, req: DesignRequest, items: list[Item]) -> None:
    codes = ", ".join(i.code for i in items)
    audit.record(db, "add_item", "design_request", req.id, summary=f"{req.code} + {codes}")
    if req.status in rules.REQUEST_TRACKED:  # 디자인부가 이미 보고 있으면 합판 재검토 알림
        _notify_design(
            db, req, f"{req.code}에 제품이 추가됐어요", f"{codes} — 합판을 다시 검토해 주세요."
        )


def remove_item(db: Session, req: DesignRequest, ri: DesignRequestItem) -> None:
    _editable(req)
    if len(req.items) <= 1:
        raise BusinessError("의뢰에는 제품이 하나 이상 있어야 해요.", "의뢰를 중지해 주세요.")
    code = ri.item.code
    req.items.remove(ri)
    audit.record(db, "remove_item", "design_request", req.id, summary=f"{req.code} - {code}")


# ================================================================ 상태


def _split(text: str) -> list[str]:
    return [t.strip() for t in text.split(",") if t.strip()]


def missing_for_submit(db: Session, req: DesignRequest) -> list[str]:
    """의뢰 제출 전 빠진 것 (설정 표 기준, v1.4 3.8)."""
    out: list[str] = []
    if not req.items:
        out.append("제품이 없어요.")
    if setting.get(db, setting.REQUEST_REQUIRE_DUE) and req.due_date is None:
        out.append("희망 납기를 넣어 주세요.")
    required = {
        "F": _split(setting.get(db, setting.REQUEST_REQUIRED_F)),
        "I": _split(setting.get(db, setting.REQUEST_REQUIRED_I)),
    }
    for ri in req.items:
        item = ri.item
        empty = [f for f in required.get(item.category, []) if getattr(item, f, None) in (None, "")]
        if empty:
            labels = ", ".join(md_rules.FIELD_LABELS.get(f, f) for f in empty)
            out.append(f"{item.code} {item.name}: {labels}")
        if ri.req_layout == "gang" and not ri.req_up:
            out.append(f"{item.code}: 합판으로 요청하면 예상 조를 넣어 주세요.")
    return out


def _move(req: DesignRequest, allowed: tuple[str, ...], to: str) -> None:
    if req.status not in allowed:
        raise BusinessError(
            f"'{rules.REQUEST_STATUS[req.status]}' 상태에서는 할 수 없는 동작이에요."
        )
    req.status = to


def submit(db: Session, req: DesignRequest) -> None:
    missing = missing_for_submit(db, req)
    if missing:
        raise BusinessError("빠진 정보가 있어 제출할 수 없어요: " + " / ".join(missing))
    _move(req, ("draft", "returned"), "submitted")
    req.submitted_at = clock.now()
    req.return_reason = None
    audit.record(db, "submit", "design_request", req.id, summary=req.code)
    _notify_design(
        db, req, f"디자인 의뢰 {req.code}", f"{req.customer.name} 제품 {len(req.items)}개"
    )


def accept(db: Session, req: DesignRequest) -> None:
    """디자인부 접수. 접수한 사람이 담당이 되고, 지금 사양 차수를 확인한 것으로 본다."""
    _move(req, ("submitted",), "accepted")
    req.accepted_at = clock.now()
    req.assignee_id = req.assignee_id or current_actor().user_id
    for ri in req.items:
        ri.ack_rev = ri.item.spec_rev
    audit.record(db, "accept", "design_request", req.id, summary=req.code)


def return_request(db: Session, req: DesignRequest, reason: str | None) -> None:
    if not (reason or "").strip():
        raise BusinessError("보완할 내용을 넣어 주세요.")
    _move(req, ("submitted", "accepted"), "returned")
    req.return_reason = (reason or "").strip()
    audit.record(db, "return", "design_request", req.id, summary=f"{req.code} {req.return_reason}")
    if req.created_by:
        notify.notify(
            db,
            "design_request",
            f"디자인 의뢰 {req.code} 보완 요청",
            body=req.return_reason,
            link=f"/sales/requests/{req.id}",
            entity="design_request",
            entity_id=req.id,
            user_ids=[req.created_by],
        )


def assign_designer(db: Session, req: DesignRequest, designer_id: Any) -> None:
    """접수 때 디자인 담당자를 반드시 정한다 (12/15). 영업이 요청한 담당자가 기본값."""
    values = {"designer_id": designer_id}
    _check_designer(db, values)
    if values["designer_id"] is None:
        raise BusinessError("디자인 담당자를 골라 주세요.", "접수할 때 담당자를 꼭 정해요.")
    req.designer_id = values["designer_id"]


def accept_and_start(db: Session, req: DesignRequest, designer_id: Any) -> list[Design]:
    """접수 = 디자인 작업 시작 (12/15): 담당자를 정해 접수하고 제품마다 디자인 작업을 연다."""
    if req.status != "submitted":
        raise BusinessError("제출된 의뢰만 접수할 수 있어요.")
    assign_designer(db, req, designer_id)
    accept(db, req)
    return start_design_work(db, req)


def finish(db: Session, req: DesignRequest) -> None:
    """디자인 작업 없이 완료 (재주문·업체 데이터 그대로 등). 제출된 의뢰면 접수까지 함께."""
    if req.status == "submitted":
        accept(db, req)
    _move(req, ("accepted",), "done")
    audit.record(db, "done", "design_request", req.id, summary=req.code)


def start_design_work(db: Session, req: DesignRequest, designer_id: Any = None) -> list[Design]:
    """접수한 의뢰 → 제품마다 디자인 작업을 열고 의뢰를 마친다 (12/15).
    이어지는 일(진행 현황·컨펌·확정)은 디자인 작업에서 한다. 담당자는 반드시 있어야 한다."""
    if req.status != "accepted":
        raise BusinessError("접수한 의뢰에서만 디자인 작업을 시작할 수 있어요.")
    if designer_id not in (None, ""):
        assign_designer(db, req, designer_id)
    elif req.designer_id is None:
        raise BusinessError("디자인 담당자를 골라 주세요.", "디자인 작업에는 담당자가 꼭 있어요.")
    designs = [start_design(db, req, ri) for ri in req.items]
    _move(req, ("accepted",), "done")
    audit.record(
        db,
        "start_design",
        "design_request",
        req.id,
        summary=f"{req.code} 디자인 작업 {len(designs)}건: " + ", ".join(d.code for d in designs),
    )
    return designs


# 생산(목형)이 등록: 의뢰 중지 → 발주한 목형의 비용 처리 결정 요청 (v1.4 3.11). (db, req)
STOP_HOOKS: list[Callable[[Session, DesignRequest], None]] = []


def stop(db: Session, req: DesignRequest, reason: str | None = None) -> None:
    """중지. 제품은 다른 의뢰에 다시 넣을 수 있다. 디자인 이력·품목코드는 보존한다."""
    _move(req, rules.REQUEST_ACTIVE, "stopped")
    audit.record(db, "stop", "design_request", req.id, summary=f"{req.code} {reason or ''}".strip())
    db.flush()
    for hook in STOP_HOOKS:
        hook(db, req)


def acknowledge(db: Session, req: DesignRequest) -> int:
    """디자인부가 사양 변경을 확인했다. 확인한 차수 수를 돌려준다."""
    n = unacked(req)
    for ri in req.items:
        ri.ack_rev = ri.item.spec_rev
    if n:
        audit.record(db, "acknowledge", "design_request", req.id, summary=f"{req.code} {n}건")
    return n


def start_design(db: Session, req: DesignRequest, ri: DesignRequestItem) -> Design:
    """접수한 의뢰의 제품에 디자인 작업(버전)을 연다. 이미 진행 중이면 그 버전을 쓴다."""
    if req.status != "accepted":
        raise BusinessError("접수한 의뢰에서만 디자인 작업을 시작할 수 있어요.")
    open_ = db.scalar(
        select(Design).where(Design.item_id == ri.item_id, Design.status.in_(rules.DESIGN_OPEN))
    )
    if open_ is not None:
        if open_.request_item_id is None:
            open_.request_item_id = ri.id
        return open_
    d = create_design(
        db,
        {
            "item_id": ri.item_id,
            "quote_line_id": ri.quote_line_id,
            "due_date": req.due_date,
            "designer_id": req.designer_id or req.assignee_id,
        },
    )
    d.request_item_id = ri.id
    return d


def create_layout(
    db: Session, req: DesignRequest, ri_ids: list[int] | None = None, name: str | None = None
) -> Layout:
    """의뢰 → 합판 구성 (v1.4 3.5). 영업의 합판 요청값(함께 앉힐 제품·조·시트)을 채운다.

    디자인부가 이어서 고치고 확정한다. 의뢰 하나에 합판 구성을 여러 개 만들 수 있다.
    """
    if req.status != "accepted":
        raise BusinessError("접수한 의뢰에서만 합판 구성을 만들 수 있어요.")
    picked = [ri for ri in req.items if not ri_ids or ri.id in set(ri_ids)]
    if not picked:
        raise BusinessError("합판에 앉힐 제품을 골라 주세요.")
    first = picked[0]
    # 합판은 같은 원지·원단끼리 (12/14): 제품의 원지·원단이 먼저, 없으면 영업의 희망 시트 자재
    sheet_id = first.item.base_sheet_item_id or first.req_sheet_item_id
    liner_id = first.item.base_liner_item_id if first.item.base_sheet_item_id else None
    sheet = db.get(Item, sheet_id) if sheet_id else None
    default, liner_default = md.default_sheet_size(ri.item for ri in picked)
    length = first.req_sheet_length or default.length
    width = first.req_sheet_width or default.width
    liner_length = first.req_liner_length or liner_default.length
    liner_width = first.req_liner_width or liner_default.width
    if not (length and width):
        raise BusinessError(
            "시트 규격을 알 수 없어요.",
            "의뢰 제품에 시트 장·폭을 넣거나 품목에 원지·원단 규격을 넣어 주세요.",
        )
    child_ids = {c.child_item_id for ri in picked for c in md.components(db, ri.item_id)}
    products = [ri for ri in picked if ri.item_id not in child_ids]  # 구성품은 제품 수에서 뺀다
    layout_type = "single" if len(products) == 1 else "mixed"
    lay = md.create_layout(
        db,
        {
            "customer_id": req.customer_id,
            "name": (name or "").strip()
            or md.default_layout_name([ri.item.name for ri in products]),
            "layout_type": layout_type,
            "sheet_item_id": sheet.id if sheet else None,
            "liner_item_id": liner_id,
            "sheet_length": length,
            "sheet_width": width,
            "liner_length": liner_length,
            "liner_width": liner_width,
        },
    )
    lay.request_id = req.id
    for ri in picked:
        md.add_layout_line(db, lay, ri.item_id, ri.req_up or 1)
    audit.record(
        db,
        "create_layout",
        "design_request",
        req.id,
        summary=f"{req.code} → 합판 구성 {lay.code} ({len(picked)}개 제품)",
    )
    return lay


def layouts_of(db: Session, req: DesignRequest) -> list[Layout]:
    return list(db.scalars(select(Layout).where(Layout.request_id == req.id).order_by(Layout.code)))


def lost_quote(req: DesignRequest) -> bool:
    """견적이 실주인데 의뢰가 진행 중이면 중지 여부를 확인해야 한다."""
    return (
        req.quote is not None and req.quote.status == "lost" and req.status in rules.REQUEST_ACTIVE
    )


# ================================================================ 알림


def _notify_design(db: Session, req: DesignRequest, title: str, body: str | None = None) -> None:
    users = [req.assignee_id] if req.assignee_id else users_with_permission(db, perm.REQUEST_ACCEPT)
    if req.designer_id and req.designer_id not in users:  # 요청한 디자인 담당자도
        users = [*users, req.designer_id]
    if users:
        notify.notify(
            db,
            "design_request",
            title,
            body=body,
            link=f"/sales/requests/{req.id}",
            entity="design_request",
            entity_id=req.id,
            user_ids=users,
        )


def on_spec_change(db: Session, item: Item, rev: SpecRevision) -> None:
    """사양 차수가 오르면 그 제품의 진행 중 의뢰(제출·접수) 디자인 담당에게 알린다."""
    req = active_request_of(db, item.id)
    if req is None or req.status not in rules.REQUEST_TRACKED:
        return
    fields = ", ".join(md.spec_label(k) for k in rev.changes)
    body = f"{fields}" + (f" — {rev.reason}" if rev.reason else "")
    die_hit = [f for f in rev.changes if "합판·목형" in md_rules.SPEC_FIELDS.get(f, ())]
    locked = md.locked_layouts_of(db, item.id) if die_hit else []
    if locked:
        codes = ", ".join(lay.code for lay in locked)
        body += f" ⚠ 목형 발주한 합판 구성 {codes}: 목형 수정·폐기 검토"
    _notify_design(db, req, f"{item.code} 사양 {rev.rev_no}차로 변경", body)


md.SPEC_CHANGE_HOOKS.append(on_spec_change)


def due_soon(req: DesignRequest, today: date | None = None) -> bool:
    today = today or clock.today()
    return (
        req.due_date is not None
        and req.status in rules.REQUEST_ACTIVE
        and (req.due_date - today).days <= 7
    )
