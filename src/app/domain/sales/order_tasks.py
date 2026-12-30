"""발주서 확정 뒤 할 일 (12/31 흐름 개편 4-1, 문서 14.14).

[발주서 확정] 때 한 번에 만든다. 이미 있는 것(쓸 수 있는 디자인·목형, 진행 중 의뢰·발주서)은
다시 만들지 않는다.
① 디자인 의뢰: 인쇄·후가공이 있고 쓸 수 있는 디자인이 없는 제품을 모아 하나 → 디자인실
② 목형 의뢰: 판의 칼선 안에 목형이 없을 때 → 목형실
③ 원지·원단 발주서 초안: 견적에서 전환한 발주서만. 판마다 시트 수량, 견적 단가
   (공급사·단가를 모르면 할 일 카드에서 직접)
④ 생산 오더: 생산관리 확인 대기. 게시판 「진행」 글 + 생산관리 알림
발주서 상세 첫 카드 「할 일」이 넷의 상태를 보여 준다 (tasks).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BusinessError
from app.domain.masterdata import dielines
from app.domain.masterdata.models import Layout
from app.domain.sales import request as rq
from app.domain.sales import service as svc
from app.domain.sales.models import DesignRequest, SalesOrder, SalesOrderLine

REQUEST_STATE = {
    "draft": "작성",
    "submitted": "의뢰",
    "accepted": "접수",
    "working": "작업 중",
    "confirmed": "확정",
    "returned": "보완 요청",
    "stopped": "중지",
}


def top_lines(o: SalesOrder) -> list[SalesOrderLine]:
    return [
        ln
        for ln in o.lines
        if ln.status != "cancelled" and ln.demand_kind == "order" and not svc.bought_product(ln)
    ]


def _plates(o: SalesOrder) -> list[Layout]:
    out: dict[int, Layout] = {}
    for ln in o.lines:
        if ln.status != "cancelled" and ln.layout is not None:
            out.setdefault(ln.layout.id, ln.layout)
    return list(out.values())


def needs_design_items(db: Session, o: SalesOrder) -> list[SalesOrderLine]:
    """디자인이 필요한데 쓸 수 있는 디자인도, 진행 중 의뢰도 없는 줄."""
    out: list[SalesOrderLine] = []
    for ln in top_lines(o):
        plate = svc.plate_of(ln)
        if plate is None or not svc.needs_design(plate) or svc.design_ready(ln):
            continue
        if rq.active_request_of(db, ln.item_id) is not None:
            continue
        out.append(ln)
    return out


def make(db: Session, o: SalesOrder) -> list[str]:
    """할 일 만들기. 한 일을 한 줄씩 돌려준다 (확정 토스트·기록)."""
    done: list[str] = []
    # ① 디자인 의뢰
    lines = needs_design_items(db, o)
    if lines:
        req = rq.create_from_items(
            db,
            o.customer_id,
            [ln.item_id for ln in lines],
            {"due_date": o.due_date, "note": f"발주서 {o.code}"},
        )
        req.order_id = o.id
        rq.submit(db, req)
        done.append(f"디자인 의뢰 {req.code}")
    # ② 목형 의뢰
    for lay in _plates(o):
        dl = lay.dieline
        if dl is None or dl.status != "confirmed" or dielines.die(db, dl) is not None:
            continue
        if dl.die_requested_at is None:
            dielines.request_die(db, dl)
            done.append(f"목형 의뢰 {dl.code}")
    # ③ 원지·원단 발주서 초안
    from app.domain.material import preorder

    # 견적에서 전환한 발주서만 저절로 (견적 단가가 기준). 그 밖에는 할 일 카드에서 직접
    if any(ln.option_box_id for ln in o.lines) and not preorder.preorders(db, o.id):
        for s in preorder.suggest(db, o):
            if not s.qty or not s.size:
                continue
            try:
                with db.begin_nested():
                    preorder.create(db, o, s.item.id, Decimal(s.qty), size=s.size)
                done.append(f"원지·원단 발주서 {s.item.code} {s.qty:,}매")
            except BusinessError:
                continue  # 공급사·단가를 모르면 할 일 카드에서 직접 (원지·원단 발주)
    # ④ 생산 오더
    _production_order(db, o)
    done.append("생산 오더")
    return done


def _production_order(db: Session, o: SalesOrder) -> None:
    from app.domain.board import service as board

    rows = [
        f"- {ln.item.name} {ln.qty:,.0f}개"
        + (f" · 판 {ln.layout.code}" if ln.layout else "")
        + f" · 납기 {ln.due_date or o.due_date}"
        for ln in top_lines(o)
    ]
    board.create_post(
        db,
        category="progress",
        title=f"생산 오더: {o.code} {o.customer.name}",
        body="\n".join(["생산관리 확인을 기다려요.", *rows]),
        entity="sales_order",
        entity_id=o.id,
        depts=["planning"],
    )


# ================================================================ 할 일 카드


@dataclass
class Task:
    key: str  # design / die / sheet / production
    label: str
    state: str  # 화면 글자
    tone: str  # ok / wait / none (칩 색)
    links: list[tuple[str, str]]  # (글자, 주소)


def tasks(db: Session, o: SalesOrder) -> list[Task]:
    if o.status != "confirmed":
        return []
    out: list[Task] = []
    # ① 디자인
    reqs = list(
        db.scalars(
            select(DesignRequest)
            .where(DesignRequest.order_id == o.id, DesignRequest.kind == "design")
            .order_by(DesignRequest.id)
        )
    )
    need = [ln for ln in top_lines(o) if (p := svc.plate_of(ln)) and svc.needs_design(p)]
    if not need:
        out.append(Task("design", "디자인 의뢰", "필요 없음", "none", []))
    elif all(svc.design_ready(ln) for ln in need):
        out.append(Task("design", "디자인 의뢰", "디자인 확정", "ok", []))
    else:
        links = [(r.code, f"/sales/requests/{r.id}") for r in reqs]
        state = ", ".join(REQUEST_STATE.get(r.status, r.status) for r in reqs) or "의뢰 없음"
        out.append(Task("design", "디자인 의뢰", state, "wait", links))
    # ② 목형
    plates = [lay for lay in _plates(o) if lay.dieline is not None]
    if not plates:
        out.append(Task("die", "목형 의뢰", "필요 없음", "none", []))
    else:
        parts, links, ok = [], [], True
        for lay in plates:
            dl = lay.dieline
            assert dl is not None
            die = dielines.die(db, dl)
            if die is not None:
                parts.append(f"{lay.code} 목형 {die.code}")
            else:
                ok = False
                parts.append(f"{lay.code} {'의뢰함' if dl.die_requested_at else '의뢰 전'}")
            links.append((dl.code, f"/design/dielines/{dl.set_id}"))
        out.append(Task("die", "목형 의뢰", " · ".join(parts), "ok" if ok else "wait", links))
    # ③ 원지·원단
    from app.domain.material import preorder
    from app.domain.material.models import PurchaseOrder

    reqs_sheet = preorder.preorders(db, o.id)
    if not reqs_sheet:
        out.append(Task("sheet", "원지·원단 발주", "발주서 없음", "wait", []))
    else:
        links = []
        states = []
        for r in reqs_sheet:
            pl = preorder.po_line_of(db, r)
            po = db.get(PurchaseOrder, pl.po_id) if pl is not None else None
            if po is not None:
                links.append((po.code, f"/sales/sheet-orders/{po.id}"))
                states.append(po.status)
        tone = "ok" if states and all(s != "draft" for s in states) else "wait"
        label = "발주함" if tone == "ok" else "초안 (발주 전)"
        out.append(Task("sheet", "원지·원단 발주", label, tone, links))
    # ④ 생산 오더
    tops = top_lines(o)
    rel = [ln for ln in tops if ln.released_at is not None]
    if not tops:
        out.append(Task("production", "생산 오더", "필요 없음", "none", []))
    elif len(rel) == len(tops):
        jobs = [("생산 작업", f"/sales/orders/{o.id}?tab=jobs")]
        out.append(Task("production", "생산 오더", "생산 확인", "ok", jobs))
    else:
        state = f"생산관리 확인 대기 ({len(rel)}/{len(tops)})"
        links = [("생산 오더", "/production/orders")]
        if rel:
            links.append(("생산 작업", f"/sales/orders/{o.id}?tab=jobs"))
        out.append(Task("production", "생산 오더", state, "wait", links))
    return out
