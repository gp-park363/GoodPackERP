"""디자인 의뢰·목형 의뢰 (설계 v1.4 개정안 3.2·3.8, 12/24 분리).

- 디자인 의뢰(kind=design): 디자인부가 받는다. 대상 = 제품.
  확정 = 제품마다 디자인 확정 + 인쇄 사양 확정.
- 칼선 의뢰(kind=die, 12/29 목형 의뢰 → 칼선 의뢰): 견적에서 하고 목형실이 받는다. 대상 = 칼선
  (견적 하나 = 칼선 하나, 견적의 박스가 칼선 박스). 확정 = 칼선 확정(판배열 모두: 박스·조·시트·
  칼사이즈). 목형은 없어도 된다.
  목형 발주·입고는 따로 「목형 작업」 (목형실 발주 → 생산관리 입고).
- 단계: 작성 → 의뢰(제출) → 접수(담당자) → 작업 → 확정. 작업·확정은 대상마다 진행하고, 대상이 모두
  확정되면 의뢰가 확정된다. 두 의뢰는 따로 진행하고 서로 알리기만 한다.
- 한 건 = 업체 1곳 + 대상 여러 개. 견적에서 요청하거나(견적 1건에만 연결, 종류마다 진행 중 하나)
  제품·판 대장에서 바로 만든다. 한 제품(디자인)·한 판(목형)은 진행 중인 의뢰 1건에만.
- 판 구성 요청값(독판·합판·조·시트)은 없다: 판은 영업이 견적 ②·판 대장에서 정한다.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from app.core import audit, clock, notify, numbering, setting
from app.core.auth.models import AppUser
from app.core.auth.service import users_with_permission
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import dielines, tools
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import DielineSet, Item, Layout, LayoutLine, SpecRevision
from app.domain.sales import permissions as perm
from app.domain.sales import rules
from app.domain.sales import service as sales
from app.domain.sales.models import Design, DesignRequest, DesignRequestItem, Quote, QuoteLine
from app.domain.sales.service import _customer, _product, create_design

HEADER_FIELDS = ("title", "due_date", "contact_name", "designer_id", "note")
ITEM_FIELDS = ("est_qty", "note", "die_need")
SCOPE = {"design": "design_request", "die": "die_request"}  # 번호
RECEIVER = {"design": "디자인부", "die": "목형실"}


# ================================================================ 조회


def _receiver_perm(kind: str) -> str:
    return perm.REQUEST_ACCEPT if kind == "design" else perm.DIE_REQUEST_ACCEPT


CONTACT_DUTY = {"design": "디자인", "die": "목형"}


def contact_choices(db: Session, customer_id: int | None) -> list[tuple[str, str]]:
    """고객 담당자 후보 (12/28): 고객 정보의 담당(이름, '업무 · 전화')."""
    from app.domain.masterdata.models import CustomerContact

    if customer_id is None:
        return []
    rows = db.scalars(
        select(CustomerContact)
        .where(CustomerContact.customer_id == customer_id)
        .order_by(CustomerContact.id)
    ).all()
    return [(c.name, " · ".join(x for x in (c.duty, c.phone) if x)) for c in rows]


def default_contact(db: Session, customer_id: int | None, kind: str = "design") -> str | None:
    """의뢰 고객 담당자 기본값: 업무에 디자인(목형 의뢰는 목형)이 있는 담당, 없으면 첫 담당."""
    rows = contact_choices(db, customer_id)
    word = CONTACT_DUTY.get(kind, "")
    for name, info in rows:
        if word and word in info:
            return name
    return rows[0][0] if rows else None


def designer_choices(db: Session) -> list[tuple[int, str]]:
    """디자인 담당자로 요청·지정할 수 있는 사람: 디자인 작업 권한.
    담당자 지정은 디자인 의뢰만 (12/24).

    시스템 관리자('*')는 권한만으로는 담당자가 아니라서 뺀다 (12/16).
    """
    ids = users_with_permission(db, perm.DESIGN_EDIT, explicit=True)
    if not ids:
        return []
    rows = db.execute(select(AppUser.id, AppUser.name).where(AppUser.id.in_(ids))).all()
    return sorted(((i, n) for i, n in rows), key=lambda r: r[1])


def _check_designer(db: Session, values: dict[str, Any], kind: str = "design") -> None:
    v = values.get("designer_id")
    if kind == "die" and "designer_id" in values:
        values["designer_id"] = None  # 담당자 지정은 디자인 의뢰만 (12/24)
        return
    if v in (None, ""):
        values["designer_id"] = None
        return
    try:
        uid = int(v)
    except TypeError, ValueError:
        raise BusinessError("담당자를 목록에서 골라 주세요.") from None
    if uid not in {i for i, _ in designer_choices(db)}:
        raise BusinessError("디자인 작업 권한이 있는 사람만 담당자로 요청할 수 있어요.")
    values["designer_id"] = uid


def get_request(db: Session, request_id: int) -> DesignRequest:
    req = db.get(DesignRequest, request_id)
    if req is None:
        raise NotFoundError("의뢰를 찾을 수 없어요.")
    return req


def get_request_item(req: DesignRequest, ri_id: int) -> DesignRequestItem:
    ri = next((x for x in req.items if x.id == ri_id), None)
    if ri is None:
        raise NotFoundError("의뢰 대상을 찾을 수 없어요.")
    return ri


def kind_label(req: DesignRequest) -> str:
    return rules.REQUEST_KIND[req.kind]


def item_of(ri: DesignRequestItem) -> Item:
    """디자인 의뢰 대상 제품."""
    assert ri.item is not None, "디자인 의뢰 대상은 제품이에요"
    return ri.item


def plate_item(lay: Layout) -> Item | None:
    """판의 대표 제품: 칼사이즈는 판에 하나라서 본체 제품 하나로 확정한다."""
    main = [ll for ll in lay.lines if not ll.is_accessory and ll.allocation_ratio != 0]
    first = (main or list(lay.lines) or [None])[0]
    return first.item if first is not None else None


def layout_of(ri: DesignRequestItem) -> Layout:
    """예전 목형 의뢰 대상 판 (12/29 전 의뢰만)."""
    assert ri.layout is not None, "판이 있는 예전 목형 의뢰가 아니에요"
    return ri.layout


def dieline_of(ri: DesignRequestItem) -> DielineSet:
    """칼선 의뢰 대상 칼선 (12/29: 견적 하나 = 칼선 하나)."""
    assert ri.dieline_set is not None, "칼선 의뢰 대상은 칼선이에요"
    return ri.dieline_set


def active_request_of_quote(
    db: Session, quote_id: int, kind: str = "design"
) -> DesignRequest | None:
    """이 견적의 진행 중 의뢰 (12/15: 견적 하나에 종류마다 하나만)."""
    return db.scalars(
        select(DesignRequest).where(
            DesignRequest.quote_id == quote_id,
            DesignRequest.kind == kind,
            DesignRequest.status.in_(rules.REQUEST_ACTIVE),
        )
    ).first()


def active_request_of(
    db: Session, item_id: int, exclude_request_id: int | None = None
) -> DesignRequest | None:
    """이 제품이 들어 있는 진행 중 디자인 의뢰 (없으면 None)."""
    stmt = (
        select(DesignRequest)
        .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
        .where(
            DesignRequest.kind == "design",
            DesignRequestItem.item_id == item_id,
            DesignRequest.status.in_(rules.REQUEST_ACTIVE),
        )
    )
    if exclude_request_id is not None:
        stmt = stmt.where(DesignRequest.id != exclude_request_id)
    return db.scalars(stmt).first()


def _set_id(db: Session, layout_id: int) -> int | None:
    """판의 칼선 id (판 → 판배열 → 칼선)."""
    lay = db.get(Layout, layout_id)
    return lay.dieline.set_id if lay is not None and lay.dieline is not None else None


def active_die_request_of(
    db: Session, layout_id: int, exclude_request_id: int | None = None
) -> DesignRequest | None:
    """이 판의 칼선이 들어 있는 진행 중 칼선 의뢰."""
    dl_id = _set_id(db, layout_id)
    if dl_id is None:
        return None
    return active_dieline_request_of(db, dl_id, exclude_request_id)


def active_dieline_request_of(
    db: Session, set_id: int, exclude_request_id: int | None = None
) -> DesignRequest | None:
    """이 칼선이 들어 있는 진행 중 칼선 의뢰."""
    stmt = (
        select(DesignRequest)
        .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
        .where(
            DesignRequest.kind == "die",
            DesignRequestItem.dieline_set_id == set_id,
            DesignRequest.status.in_(rules.REQUEST_ACTIVE),
        )
    )
    if exclude_request_id is not None:
        stmt = stmt.where(DesignRequest.id != exclude_request_id)
    return db.scalars(stmt).first()


def die_requests_of_layout(db: Session, layout_id: int) -> list[DesignRequest]:
    """이 판의 칼선 의뢰 (최근 순, 중지 포함)."""
    dl_id = _set_id(db, layout_id)
    return die_requests_of_set(db, dl_id) if dl_id is not None else []


def die_requests_of_set(db: Session, set_id: int) -> list[DesignRequest]:
    """이 칼선의 칼선 의뢰 (최근 순, 중지 포함)."""
    return list(
        db.scalars(
            select(DesignRequest)
            .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
            .where(DesignRequest.kind == "die", DesignRequestItem.dieline_set_id == set_id)
            .order_by(DesignRequest.id.desc())
        ).unique()
    )


def requests_of_quote(db: Session, quote_id: int, kind: str | None = None) -> list[DesignRequest]:
    stmt = select(DesignRequest).where(DesignRequest.quote_id == quote_id)
    if kind:
        stmt = stmt.where(DesignRequest.kind == kind)
    return list(db.scalars(stmt.order_by(DesignRequest.id.desc())))


def item_unacked(ri: DesignRequestItem) -> int:
    """디자인부가 아직 확인하지 않은 사양 차수 수 (디자인 의뢰 제품)."""
    if ri.item is None:
        return 0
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
    """견적에서 만든 디자인 의뢰: 아직 어느 진행 중 디자인 의뢰에도 없는 그 견적의 줄."""
    if req.quote is None:
        return []
    return [ln for ln in req.quote.lines if active_request_of(db, ln.item_id) is None]


def quote_plates(q: Quote) -> list[Layout]:
    """견적의 판 (② 판마다 묶은 순서, 중지 빼고). 따로 찍는 견적품 구성품의 판도 (12/28)."""
    out = [lay for lay, _ in sales.quote_plates(q) if lay is not None and lay.status != "stopped"]
    db = object_session(q)
    if db is not None:
        for child in sales.quote_component_items(db, q):
            lay = child.plate
            if lay is not None and lay.status != "stopped" and lay not in out:
                out.append(lay)
    return out


def unlinked_quote_plates(db: Session, q: Quote) -> list[Layout]:
    """견적의 판 중 아직 진행 중 목형 의뢰에 없는 판."""
    return [lay for lay in quote_plates(q) if active_die_request_of(db, lay.id) is None]


def die_needed(db: Session, lay: Layout) -> str | None:
    """목형 의뢰가 필요한 까닭 (없으면 None): 확정 전 판, 목형 없는 판."""
    if lay.status == "draft":
        return "판 확정 전"
    if tools.tool(db, lay.id, "MD") is None:
        return "목형 없음"
    return None


def list_requests(
    db: Session,
    q: str | None = None,
    status: str | None = None,
    limit: int = 200,
    kind: str = "design",
) -> list[DesignRequest]:
    stmt = select(DesignRequest).where(DesignRequest.kind == kind)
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
            f"{item.code}은(는) 진행 중인 디자인 의뢰 {other.code}에 이미 있어요.",
            "같은 제품으로 의뢰를 두 번 만들 수 없어요. 그 의뢰를 쓰거나 중지한 뒤 다시 해 주세요.",
        )


def _check_free_plate(db: Session, lay: Layout, req: DesignRequest | None) -> None:
    other = active_die_request_of(db, lay.id, exclude_request_id=req.id if req else None)
    if other is not None:
        raise BusinessError(
            f"{lay.code}은(는) 진행 중인 칼선 의뢰 {other.code}에 이미 있어요.",
            "같은 칼선으로 의뢰를 두 번 만들 수 없어요. 그 의뢰를 쓰거나 중지한 뒤 다시 해 주세요.",
        )


def _new_request(
    db: Session, kind: str, customer_id: int, quote_id: int | None, values: dict
) -> DesignRequest:
    today = clock.today()
    _check_designer(db, values, kind)
    req = DesignRequest(
        code=numbering.next_number(db, SCOPE[kind], date=today),
        kind=kind,
        customer_id=customer_id,
        quote_id=quote_id,
        status="draft",
        **{k: values.get(k) for k in HEADER_FIELDS},
    )
    if not (req.contact_name or "").strip():  # 고객 정보의 담당에서 (12/28)
        req.contact_name = default_contact(db, customer_id, kind)
    db.add(req)
    db.flush()
    return req


def _fill_title(req: DesignRequest) -> None:
    """제목을 비우면 '대상명-의뢰' (여러 개면 '첫 대상명 외 N개-의뢰', 12/15)."""
    if (req.title or "").strip() or not req.items:
        return
    first = req.items[0]
    name = first.item.name if first.item else first.dieline_set.name if first.dieline_set else ""
    more = len(req.items) - 1
    req.title = f"{name} 외 {more}개-의뢰" if more else f"{name}-의뢰"


def _next_seq(req: DesignRequest) -> int:
    return max((ri.seq for ri in req.items), default=0) + 10


def _add_from_line(db: Session, req: DesignRequest, ln: QuoteLine) -> DesignRequestItem:
    _check_free(db, ln.item, req)
    ri = DesignRequestItem(
        request_id=req.id,
        seq=_next_seq(req),
        item_id=ln.item_id,
        quote_line_id=ln.id,
        est_qty=", ".join(f"{t.qty:,}" for t in ln.tiers) or None,
    )
    req.items.append(ri)
    db.flush()
    return ri


def _add_product(db: Session, req: DesignRequest, item: Item) -> DesignRequestItem:
    _check_free(db, item, req)
    if any(ri.item_id == item.id for ri in req.items):
        raise BusinessError(f"{item.code}은(는) 이미 이 의뢰에 있어요.")
    ri = DesignRequestItem(request_id=req.id, seq=_next_seq(req), item_id=item.id)
    req.items.append(ri)
    db.flush()
    return ri


def _add_plate(db: Session, req: DesignRequest, lay: Layout) -> DesignRequestItem:
    """목형 의뢰에 판 넣기.
    목형 구분 기본값: 판에 목형이 있으면 기존 목형 사용, 없으면 신규 제작."""
    if lay.customer_id != req.customer_id:
        raise BusinessError(f"{lay.code}은(는) 다른 고객의 판이에요.")
    if lay.status == "stopped":
        raise BusinessError(f"{lay.code}은(는) 중지된 판이에요.")
    ds = dielines.ensure(db, lay).set
    if any(ri.layout_id == lay.id or ri.dieline_set_id == ds.id for ri in req.items):
        raise BusinessError(f"{lay.code}은(는) 이미 이 의뢰에 있어요.")
    _check_free_plate(db, lay, req)
    need = "reuse" if tools.tool(db, lay.id, "MD") is not None else "new"
    ri = DesignRequestItem(
        request_id=req.id,
        seq=_next_seq(req),
        layout_id=lay.id,
        dieline_set_id=ds.id,
        die_need=need,
    )
    req.items.append(ri)
    # 판의 의뢰 (목형 작업·목형비 처리 결정이 이 의뢰를 따른다)
    old = db.get(DesignRequest, lay.request_id) if lay.request_id else None
    if old is None or old.status == "stopped" or old.kind != "die":
        lay.request_id = req.id
    db.flush()
    return ri


def _add_dieline(db: Session, req: DesignRequest, ds: DielineSet) -> DesignRequestItem:
    """칼선 의뢰에 칼선 넣기 (12/29)."""
    if ds.customer_id != req.customer_id:
        raise BusinessError(f"{ds.code}은(는) 다른 고객의 칼선이에요.")
    if ds.status == "stopped":
        raise BusinessError(f"{ds.code}은(는) 중지된 칼선이에요.")
    if any(ri.dieline_set_id == ds.id for ri in req.items):
        raise BusinessError(f"{ds.code}은(는) 이미 이 의뢰에 있어요.")
    other = active_dieline_request_of(db, ds.id, exclude_request_id=req.id)
    if other is not None:
        raise BusinessError(f"{ds.code}은(는) 진행 중인 칼선 의뢰 {other.code}에 이미 있어요.")
    ri = DesignRequestItem(request_id=req.id, seq=_next_seq(req), dieline_set_id=ds.id)
    req.items.append(ri)
    if ds.request_id is None:
        ds.request_id = req.id
    db.flush()
    return ri


def create_dieline_request(
    db: Session, q: Quote, line_ids: list[int], values: dict[str, Any] | None = None
) -> DesignRequest:
    """칼선 의뢰 (영업, 12/29 회의): 견적에서 한다. 견적 하나 = 칼선 하나.
    고른 견적 줄의 박스가 칼선의 박스 줄이 된다. 필요한 정보(칼선 이름·요청 내용·희망 납기·
    고객 도면)를 준다. 목형실이 박스마다 칼선 도면, 판배열(박스·조·시트·칼사이즈·합판 도면)을
    넣어 확정한다."""
    _quote_open(q)
    lines = [ln for ln in q.lines if ln.id in set(line_ids)]
    if not lines:
        raise BusinessError("칼선을 의뢰할 박스를 골라 주세요.")
    _one_per_quote(db, q, "die")
    cur = dielines.of_quote(db, q.id)
    if cur is not None and cur.status == "confirmed":
        raise BusinessError(
            f"이 견적의 칼선 {cur.code}은(는) 확정됐어요.",
            "견적 하나에 칼선 하나예요. 바꾸려면 칼선 화면에서 새 버전을 만들어 주세요.",
        )
    vals = dict(values or {})
    name = str(vals.get("title") or "").strip() or (
        lines[0].item.name + (f" 외 {len(lines) - 1}개" if len(lines) > 1 else "")
    )
    vals["title"] = name
    req = _new_request(db, "die", q.customer_id, q.id, vals)
    if cur is not None:  # 견적 판으로 이미 생긴 칼선(작성 중)에 의뢰를 붙이고 박스를 더한다
        ds = cur
        for ln in lines:
            dielines._add_box(db, ds, ln.item_id)
        if not ds.request_id:
            ds.request_id = req.id
    else:
        ds = dielines.create(
            db,
            q.customer_id,
            name,
            quote_id=q.id,
            item_ids=[ln.item_id for ln in lines],
            request_id=req.id,
        )
    _add_dieline(db, req, ds)
    audit.record(
        db,
        "create",
        "design_request",
        req.id,
        summary=f"{req.code} ← {q.code} 칼선 {name} (박스 {len(lines)}개)",
    )
    return req


def create_from_quote(
    db: Session, q: Quote, line_ids: list[int], values: dict[str, Any] | None = None
) -> DesignRequest:
    """견적 → 디자인 의뢰. 고른 견적 줄의 제품이 의뢰 제품이 된다 (의뢰는 이 견적 1건에만).
    만들면서 바로 의뢰한다 (디자인부 접수 대기, 12/15). 빠진 정보가 있으면 만들지 않는다."""
    _quote_open(q)
    lines = [ln for ln in q.lines if ln.id in set(line_ids)]
    if not lines:
        raise BusinessError("의뢰할 견적 줄을 골라 주세요.")
    _one_per_quote(db, q, "design")
    req = _new_request(db, "design", q.customer_id, q.id, values or {})
    for ln in lines:
        _add_from_line(db, req, ln)
    _fill_title(req)
    audit.record(
        db,
        "create",
        "design_request",
        req.id,
        summary=f"{req.code} ← {q.code} ({len(lines)}개 제품)",
    )
    submit(db, req)
    return req


def create_die_from_quote(
    db: Session, q: Quote, layout_ids: list[int], values: dict[str, Any] | None = None
) -> DesignRequest:
    """견적 → 목형 의뢰. 고른 견적 판이 의뢰 대상이 된다.
    만들면서 바로 의뢰한다 (목형실 접수 대기)."""
    _quote_open(q)
    plates = [lay for lay in quote_plates(q) if lay.id in set(layout_ids)]
    if not plates:
        raise BusinessError("의뢰할 판을 골라 주세요.")
    _one_per_quote(db, q, "die")
    req = _new_request(db, "die", q.customer_id, q.id, values or {})
    for lay in plates:
        _add_plate(db, req, lay)
    _fill_title(req)
    audit.record(
        db,
        "create",
        "design_request",
        req.id,
        summary=f"{req.code} ← {q.code} (판 {len(plates)}개)",
    )
    submit(db, req)
    return req


def _quote_open(q: Quote) -> None:
    if q.status not in ("draft", "sent"):
        raise BusinessError("작성·제출 상태 견적에서만 의뢰할 수 있어요.")


def _one_per_quote(db: Session, q: Quote, kind: str) -> None:
    if (cur := active_request_of_quote(db, q.id, kind)) is not None:
        label = rules.REQUEST_KIND[kind]
        raise BusinessError(
            f"이 견적에는 진행 중인 {label}가 있어요 ({cur.code}).",
            f"견적 하나에 진행 중인 {label}는 하나예요. 그 의뢰에 더해 주세요.",
        )


def create_from_items(
    db: Session, customer_id: Any, item_ids: list[int], values: dict[str, Any] | None = None
) -> DesignRequest:
    """제품 → 디자인 의뢰 (견적과 연결하지 않음). 기존 제품의 디자인 변경 등."""
    cust = _customer(db, customer_id)
    if not item_ids:
        raise BusinessError("의뢰할 제품을 골라 주세요.")
    items = [_product(db, i, cust.id) for i in dict.fromkeys(item_ids)]
    req = _new_request(db, "design", cust.id, None, values or {})
    for item in items:
        _add_product(db, req, item)
    _fill_title(req)
    audit.record(
        db, "create", "design_request", req.id, summary=f"{req.code} ({len(items)}개 제품)"
    )
    return req


def create_die_from_layouts(
    db: Session, customer_id: Any, layout_ids: list[int], values: dict[str, Any] | None = None
) -> DesignRequest:
    """판 → 목형 의뢰 (판 대장에서, 견적과 연결하지 않음). 판 새 버전·칼 변경 등."""
    cust = _customer(db, customer_id)
    lays = [db.get(Layout, i) for i in dict.fromkeys(layout_ids)]
    if not lays or any(lay is None for lay in lays):
        raise BusinessError("의뢰할 판을 골라 주세요.")
    req = _new_request(db, "die", cust.id, None, values or {})
    for lay in lays:
        assert lay is not None
        _add_plate(db, req, lay)
    _fill_title(req)
    audit.record(db, "create", "design_request", req.id, summary=f"{req.code} (판 {len(lays)}개)")
    return req


# ================================================================ 고치기


def _active(req: DesignRequest) -> None:
    if req.status not in rules.REQUEST_ACTIVE:
        raise BusinessError(f"{rules.REQUEST_STATUS[req.status]}된 의뢰는 고칠 수 없어요.")


def _editable(req: DesignRequest) -> None:
    if req.status not in rules.REQUEST_EDITABLE:
        raise BusinessError(
            "작성·보완 요청 상태에서만 고칠 수 있어요.",
            "의뢰한 뒤에는 받는 쪽이 보완을 요청해야 고칠 수 있어요.",
        )


def update_request(db: Session, req: DesignRequest, values: dict[str, Any]) -> DesignRequest:
    """의뢰 정보는 작성·보완 요청 상태에서만 (12/15: 의뢰 뒤엔 조회만)."""
    _editable(req)
    if "designer_id" in values:
        _check_designer(db, values, req.kind)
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
    """예상 수량 · 메모 · 목형 구분(목형 의뢰)."""
    _active(req)
    if "die_need" in values:
        if req.kind != "die":
            raise BusinessError("목형 구분은 목형 의뢰에서만 정해요.")
        if values["die_need"] not in rules.DIE_NEED:
            raise BusinessError("목형 구분은 신규 제작·기존 목형 사용·수정 중 하나예요.")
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
        summary=f"{req.code} {_target_code(ri)}",
    )
    return ri


def _target_code(ri: DesignRequestItem) -> str:
    return ri.item.code if ri.item else ri.dieline_set.code if ri.dieline_set else ""


def add_items(db: Session, req: DesignRequest, item_ids: list[int]) -> list[DesignRequestItem]:
    """제품에서 만든 디자인 의뢰에 제품 추가. 견적에서 만든 의뢰는 견적 줄을 연결해야 한다."""
    _active(req)
    if req.kind != "design":
        raise BusinessError("목형 의뢰에는 판을 더해요.")
    if req.quote_id is not None:
        raise BusinessError(
            "견적에서 만든 의뢰는 제품을 직접 더할 수 없어요.",
            f"견적 {req.quote.code if req.quote else ''}에 제품을 넣은 뒤 그 줄을 연결해 주세요.",
        )
    added = [_add_product(db, req, _product(db, i, req.customer_id)) for i in item_ids]
    _after_add(db, req, [item_of(ri).code for ri in added])
    return added


def link_quote_lines(
    db: Session, req: DesignRequest, line_ids: list[int]
) -> list[DesignRequestItem]:
    """견적에서 만든 디자인 의뢰에 같은 견적의 줄 연결 (중간에 제품 추가)."""
    _active(req)
    if req.kind != "design":
        raise BusinessError("목형 의뢰에는 판을 더해요.")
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
    _after_add(db, req, [item_of(ri).code for ri in added])
    return added


def add_plates(db: Session, req: DesignRequest, layout_ids: list[int]) -> list[DesignRequestItem]:
    """목형 의뢰에 판 추가: 견적 의뢰면 그 견적의 판, 아니면 같은 고객의 판."""
    _active(req)
    if req.kind != "die":
        raise BusinessError("디자인 의뢰에는 제품을 더해요.")
    if req.quote is not None:
        lays = [lay for lay in quote_plates(req.quote) if lay.id in set(layout_ids)]
    else:
        lays = [lay for i in layout_ids if (lay := db.get(Layout, i)) is not None]
    if not lays:
        raise BusinessError("더할 판을 골라 주세요.")
    added = [_add_plate(db, req, lay) for lay in lays]
    _after_add(db, req, [dieline_of(ri).code for ri in added])
    return added


def _after_add(db: Session, req: DesignRequest, codes_: list[str]) -> None:
    codes = ", ".join(codes_)
    audit.record(db, "add_item", "design_request", req.id, summary=f"{req.code} + {codes}")
    if req.status in rules.REQUEST_TRACKED:  # 받는 쪽이 이미 보고 있으면 알림
        _notify_receiver(
            db, req, f"{req.code}에 대상이 추가됐어요", f"{codes} — 다시 검토해 주세요."
        )
    if req.status == "confirmed":
        req.status = "working"  # 새 대상이 확정될 때까지 작업
        req.confirmed_at = None


def remove_item(db: Session, req: DesignRequest, ri: DesignRequestItem) -> None:
    _editable(req)
    if len(req.items) <= 1:
        raise BusinessError("의뢰에는 대상이 하나 이상 있어야 해요.", "의뢰를 중지해 주세요.")
    code = _target_code(ri)
    req.items.remove(ri)
    audit.record(db, "remove_item", "design_request", req.id, summary=f"{req.code} - {code}")


# ================================================================ 상태


def _split(text: str) -> list[str]:
    return [t.strip() for t in text.split(",") if t.strip()]


def missing_for_submit(db: Session, req: DesignRequest) -> list[str]:
    """의뢰 전 빠진 것 (디자인 의뢰는 설정 표 기준, v1.4 3.8)."""
    out: list[str] = []
    if not req.items:
        out.append("제품이 없어요." if req.kind == "design" else "칼선이 없어요.")
    if setting.get(db, setting.REQUEST_REQUIRE_DUE) and req.due_date is None:
        out.append("희망 납기를 넣어 주세요.")
    if req.kind == "die":
        for ri in req.items:
            dl = dieline_of(ri)
            if dl.status == "stopped":
                out.append(f"{dl.code}: 중지된 칼선이에요. 빼고 다시 골라 주세요.")
        return out
    required = {
        "F": _split(setting.get(db, setting.REQUEST_REQUIRED_F)),
        "I": _split(setting.get(db, setting.REQUEST_REQUIRED_I)),
    }
    for ri in req.items:
        item = item_of(ri)
        empty = [f for f in required.get(item.category, []) if getattr(item, f, None) in (None, "")]
        if empty:
            labels = ", ".join(md_rules.FIELD_LABELS.get(f, f) for f in empty)
            out.append(f"{item.code} {item.name}: {labels}")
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
        raise BusinessError("빠진 정보가 있어 의뢰할 수 없어요: " + " / ".join(missing))
    _move(req, ("draft", "returned"), "submitted")
    req.submitted_at = clock.now()
    req.return_reason = None
    audit.record(db, "submit", "design_request", req.id, summary=req.code)
    what = f"제품 {len(req.items)}개" if req.kind == "design" else f"칼선 {len(req.items)}개"
    _notify_receiver(db, req, f"{kind_label(req)} {req.code}", f"{req.customer.name} {what}")


def accept(db: Session, req: DesignRequest) -> None:
    """접수. 접수한 사람이 담당이 되고(정한 담당자가 없으면),
    지금 사양 차수를 확인한 것으로 본다."""
    _move(req, ("submitted",), "accepted")
    req.accepted_at = clock.now()
    req.assignee_id = req.assignee_id or current_actor().user_id
    for ri in req.items:
        if ri.item is not None:
            ri.ack_rev = ri.item.spec_rev
    audit.record(db, "accept", "design_request", req.id, summary=req.code)


def return_request(db: Session, req: DesignRequest, reason: str | None) -> None:
    """보완 요청 (디자인 의뢰만, 답글 방식은 나중에 검토)."""
    if req.kind != "design":
        raise BusinessError("목형 의뢰에는 보완 요청이 없어요.", "진행 기록에 남겨 주세요.")
    if not (reason or "").strip():
        raise BusinessError("보완할 내용을 넣어 주세요.")
    _move(req, ("submitted", "accepted"), "returned")
    req.return_reason = (reason or "").strip()
    audit.record(db, "return", "design_request", req.id, summary=f"{req.code} {req.return_reason}")
    if req.created_by:
        notify.notify(
            db,
            "design_request",
            f"{kind_label(req)} {req.code} 보완 요청",
            body=req.return_reason,
            link=f"/sales/requests/{req.id}",
            entity="design_request",
            entity_id=req.id,
            user_ids=[req.created_by],
        )


def assign_designer(db: Session, req: DesignRequest, designer_id: Any) -> None:
    """접수 때 담당자를 반드시 정한다 (12/15). 영업이 요청한 담당자가 기본값."""
    values = {"designer_id": designer_id}
    _check_designer(db, values, req.kind)
    if values["designer_id"] is None:
        raise BusinessError("담당자를 골라 주세요.", "접수할 때 담당자를 꼭 정해요.")
    req.designer_id = values["designer_id"]
    req.assignee_id = values["designer_id"]


def accept_and_start(db: Session, req: DesignRequest, designer_id: Any) -> list[Design]:
    """접수: 담당자를 정한다. 디자인 의뢰는 제품마다 디자인 작업(버전)을 연다 (12/15).
    의뢰는 닫지 않고 작업 → 확정까지 이 화면에서 본다 (12/24)."""
    if req.status != "submitted":
        raise BusinessError("의뢰된 건만 접수할 수 있어요.")
    if req.kind == "die":  # 목형 의뢰는 담당 지정 없이 목형실이 접수 (12/24)
        accept(db, req)
        return []
    assign_designer(db, req, designer_id)
    accept(db, req)
    return start_design_work(db, req)


def finish(db: Session, req: DesignRequest) -> None:
    """디자인 작업 없이 확정 (재주문·업체 데이터 그대로 등). 의뢰된 건이면 접수까지 함께."""
    if req.kind != "design":
        raise BusinessError("목형 의뢰는 판마다 판 구성·칼사이즈를 확정하면 확정돼요.")
    if req.status == "submitted":
        accept(db, req)
    _move(req, ("accepted", "working"), "confirmed")
    req.confirmed_at = clock.now()
    audit.record(db, "confirm", "design_request", req.id, summary=f"{req.code} (디자인 작업 없이)")
    _notify_requester(db, req, f"{kind_label(req)} {req.code} 확정")


def start_design_work(db: Session, req: DesignRequest, designer_id: Any = None) -> list[Design]:
    """접수한 디자인 의뢰 → 제품마다 디자인 작업을 연다 (12/15). 이어지는 일(시안·컨펌·확정)은
    디자인 작업에서 하고, 의뢰 단계는 그에 따라 작업 → 확정으로 간다 (12/24)."""
    if req.kind != "design":
        raise BusinessError("디자인 의뢰에서만 디자인 작업을 열어요.")
    if req.status not in ("accepted", "working"):
        raise BusinessError("접수한 의뢰에서만 디자인 작업을 시작할 수 있어요.")
    if designer_id not in (None, ""):
        assign_designer(db, req, designer_id)
    elif req.designer_id is None:
        raise BusinessError("디자인 담당자를 골라 주세요.", "디자인 작업에는 담당자가 꼭 있어요.")
    designs = [start_design(db, req, ri) for ri in req.items]
    if req.status == "accepted":  # 디자인 작업을 열면 작업 (12/24)
        req.status = "working"
        req.started_at = clock.now()
    audit.record(
        db,
        "start_design",
        "design_request",
        req.id,
        summary=f"{req.code} 디자인 작업 {len(designs)}건: " + ", ".join(d.code for d in designs),
    )
    refresh(db, req)
    return designs


def start_work(db: Session, req: DesignRequest) -> None:
    """작업 시작 (목형 의뢰: 판 구성·칼사이즈·판배열 작업)."""
    _move(req, ("accepted",), "working")
    req.started_at = clock.now()
    audit.record(db, "start", "design_request", req.id, summary=req.code)


# 목형 작업이 등록: 의뢰 중지 → 발주한 목형의 비용 처리 결정 요청 (v1.4 3.11). (db, req)
STOP_HOOKS: list[Callable[[Session, DesignRequest], None]] = []


def stop(db: Session, req: DesignRequest, reason: str | None = None) -> None:
    """중지. 대상은 다른 의뢰에 다시 넣을 수 있다. 디자인 이력·품목코드는 보존한다.
    확정한 의뢰도 중지한다 (실주 등: 발주한 목형의 비용 처리를 정하려고)."""
    _move(req, (*rules.REQUEST_ACTIVE, "confirmed"), "stopped")
    audit.record(db, "stop", "design_request", req.id, summary=f"{req.code} {reason or ''}".strip())
    db.flush()
    for hook in STOP_HOOKS:
        hook(db, req)


def acknowledge(db: Session, req: DesignRequest) -> int:
    """받는 쪽이 사양 변경을 확인했다. 확인한 차수 수를 돌려준다."""
    n = unacked(req)
    for ri in req.items:
        if ri.item is not None:
            ri.ack_rev = ri.item.spec_rev
    if n:
        audit.record(db, "acknowledge", "design_request", req.id, summary=f"{req.code} {n}건")
    return n


def start_design(db: Session, req: DesignRequest, ri: DesignRequestItem) -> Design:
    """접수한 디자인 의뢰의 제품에 디자인 작업(버전)을 연다. 이미 진행 중이면 그 버전을 쓴다."""
    if req.status not in ("accepted", "working"):
        raise BusinessError("접수한 의뢰에서만 디자인 작업을 시작할 수 있어요.")
    item = item_of(ri)
    open_ = db.scalar(
        select(Design).where(Design.item_id == item.id, Design.status.in_(rules.DESIGN_OPEN))
    )
    if open_ is not None:
        if open_.request_item_id is None:
            open_.request_item_id = ri.id
        return open_
    d = create_design(
        db,
        {
            "item_id": item.id,
            "quote_line_id": ri.quote_line_id,
            "due_date": req.due_date,
            "designer_id": req.designer_id or req.assignee_id,
        },
    )
    d.request_item_id = ri.id
    return d


# ================================================================ 대상 진행 → 의뢰 단계


def design_done(db: Session, ri: DesignRequestItem) -> bool:
    """디자인 의뢰 제품 확정: 디자인 확정 + 인쇄하면 인쇄 사양 확정."""
    item = item_of(ri)
    last = db.scalars(
        select(Design)
        .where(Design.item_id == item.id, Design.status != "stopped")
        .order_by(Design.id.desc())
    ).first()
    if last is None or last.status != "fixed":
        return False
    return not sales.is_printed(item) or item.print_confirmed_at is not None


def design_started(db: Session, ri: DesignRequestItem) -> bool:
    return (
        db.scalar(
            select(Design.id)
            .where(
                Design.request_item_id == ri.id,
                Design.status.not_in(("received", "stopped")),
            )
            .limit(1)
        )
        is not None
    )


def plate_done(ri: DesignRequestItem) -> bool:
    """칼선 의뢰 대상 확정 (12/29): 칼선 확정 (판배열 모두). 목형은 없어도 된다."""
    return dieline_of(ri).status == "confirmed"


def target_done(db: Session, ri: DesignRequestItem) -> bool:
    return plate_done(ri) if ri.dieline_set_id else design_done(db, ri)


def refresh(db: Session, req: DesignRequest) -> None:
    """대상 진행에 따라 의뢰 단계를 맞춘다: 접수 → 작업(하나라도 시작) → 확정(모두 확정)."""
    if req.status not in ("accepted", "working") or not req.items:
        return
    live = [ri for ri in req.items if not (ri.dieline_set and ri.dieline_set.status == "stopped")]
    if live and all(target_done(db, ri) for ri in live):
        req.status = "confirmed"
        req.confirmed_at = clock.now()
        req.started_at = req.started_at or req.confirmed_at
        audit.record(db, "confirm", "design_request", req.id, summary=req.code)
        _notify_requester(db, req, f"{kind_label(req)} {req.code} 확정")
        return
    started = any(
        target_done(db, ri) or (ri.item_id is not None and design_started(db, ri)) for ri in live
    )
    if req.status == "accepted" and started:
        req.status = "working"
        req.started_at = clock.now()
        audit.record(db, "start", "design_request", req.id, summary=req.code)


def _refresh_for_item(db: Session, item: Item) -> None:
    for req in db.scalars(
        select(DesignRequest)
        .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
        .where(
            DesignRequest.kind == "design",
            DesignRequestItem.item_id == item.id,
            DesignRequest.status.in_(("accepted", "working")),
        )
    ).unique():
        refresh(db, req)


def on_design_changed(db: Session, d: Design) -> None:
    """디자인 작업 진행(시작·시안·컨펌·확정) → 그 제품의 디자인 의뢰 단계."""
    _refresh_for_item(db, d.item)


def on_spec_confirmed(db: Session, item: Item) -> None:
    """인쇄 사양·칼사이즈 확정 → 디자인 의뢰 단계 (같은 판 제품도)."""
    for it in [item, *md.plate_users(db, item.base_layout_id)]:
        _refresh_for_item(db, it)


def on_dieline_confirmed(db: Session, ds: DielineSet) -> None:
    """칼선 확정 (12/29) → 그 칼선의 칼선 의뢰 단계,
    칼선 박스 제품의 디자인 담당에게 「칼선 확정」."""
    for req in db.scalars(
        select(DesignRequest)
        .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
        .where(
            DesignRequest.kind == "die",
            DesignRequestItem.dieline_set_id == ds.id,
            DesignRequest.status.in_(("accepted", "working")),
        )
    ).unique():
        refresh(db, req)
    item_ids = sorted({b.item_id for b in ds.boxes})
    if not item_ids:
        return
    for req in db.scalars(
        select(DesignRequest)
        .join(DesignRequestItem, DesignRequestItem.request_id == DesignRequest.id)
        .where(
            DesignRequest.kind == "design",
            DesignRequestItem.item_id.in_(item_ids),
            DesignRequest.status.in_(rules.REQUEST_TRACKED),
        )
    ).unique():
        _notify_receiver(
            db,
            req,
            f"칼선 확정: {ds.code}",
            f"{ds.name} 칼선을 목형실이 확정했어요 (판배열 "
            + ", ".join(f"{dl.name} 칼사이즈 {dielines.blank_text(dl)}" for dl in dielines.live(ds))
            + "). 디자인에 반영해 주세요.",
        )


dielines.CONFIRMED_HOOKS.append(on_dieline_confirmed)
md.SPEC_CONFIRMED_HOOKS.append(on_spec_confirmed)
sales.DESIGN_CHANGED_HOOKS.append(on_design_changed)


def layouts_of(db: Session, req: DesignRequest) -> list[Layout]:
    """칼선 의뢰 칼선의 판 / 디자인 의뢰 제품이 앉은 판 (보기만)."""
    if req.kind == "die":
        out: list[Layout] = []
        for ri in req.items:
            if ri.dieline_set is None:
                continue
            for lay in dielines.set_layouts(db, ri.dieline_set):
                if lay not in out:
                    out.append(lay)
        return out
    ids = {ri.item_id for ri in req.items if ri.item_id}
    if not ids:
        return []
    return list(
        db.scalars(
            select(Layout)
            .join(LayoutLine, LayoutLine.layout_id == Layout.id)
            .where(LayoutLine.item_id.in_(ids), Layout.status != "stopped")
            .order_by(Layout.code)
        ).unique()
    )


def lost_quote(req: DesignRequest) -> bool:
    """견적이 실주인데 의뢰가 진행 중이면 중지 여부를 확인해야 한다."""
    return (
        req.quote is not None and req.quote.status == "lost" and req.status in rules.REQUEST_ACTIVE
    )


# ================================================================ 알림


def _notify_receiver(db: Session, req: DesignRequest, title: str, body: str | None = None) -> None:
    """받는 쪽: 담당자(접수 뒤) 또는 받는 권한자 + 요청한 담당자."""
    users = (
        [req.assignee_id]
        if req.assignee_id
        else users_with_permission(db, _receiver_perm(req.kind))
    )
    if req.designer_id and req.designer_id not in users:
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


def _notify_requester(db: Session, req: DesignRequest, title: str) -> None:
    if req.created_by:
        notify.notify(
            db,
            "design_request",
            title,
            body=req.title,
            link=f"/sales/requests/{req.id}",
            entity="design_request",
            entity_id=req.id,
            user_ids=[req.created_by],
        )


def on_spec_change(db: Session, item: Item, rev: SpecRevision) -> None:
    """사양 차수가 오르면 그 제품의 진행 중 디자인 의뢰와,
    그 제품이 앉은 판의 목형 의뢰 담당에게 알린다."""
    fields = ", ".join(md.spec_label(k) for k in rev.changes)
    body = f"{fields}" + (f" — {rev.reason}" if rev.reason else "")
    req = active_request_of(db, item.id)
    if req is not None and req.status in rules.REQUEST_TRACKED:
        die_hit = [f for f in rev.changes if "판 구성·목형" in md_rules.SPEC_FIELDS.get(f, ())]
        locked = md.locked_layouts_of(db, item.id) if die_hit else []
        extra = ""
        if locked:
            codes = ", ".join(lay.code for lay in locked)
            extra = f" ⚠ 목형 발주한 판 구성 {codes}: 목형 수정·폐기 검토"
        _notify_receiver(db, req, f"{item.code} 사양 {rev.rev_no}차로 변경", body + extra)
    lay_ids = db.scalars(select(LayoutLine.layout_id).where(LayoutLine.item_id == item.id)).all()
    seen: set[int] = set()
    for lid in lay_ids:
        die_req = active_die_request_of(db, lid)
        if die_req is None or die_req.id in seen or die_req.status not in rules.REQUEST_TRACKED:
            continue
        seen.add(die_req.id)
        _notify_receiver(db, die_req, f"{item.code} 사양 {rev.rev_no}차로 변경", body)


md.SPEC_CHANGE_HOOKS.append(on_spec_change)


def due_soon(req: DesignRequest, today: date | None = None) -> bool:
    today = today or clock.today()
    return (
        req.due_date is not None
        and req.status in rules.REQUEST_ACTIVE
        and (req.due_date - today).days <= 7
    )
