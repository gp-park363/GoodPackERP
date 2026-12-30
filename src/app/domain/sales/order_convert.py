"""고객 발주 전환 (12/30 흐름 개편 3a, 문서 14.13).

확정 견적(고른 안·박스·확정 수량·확정 단가) + 안마다 확정 칼선 안 + 납기 → 고객 발주(등록).
- 판: 안마다 하나. 같은 고객·같은 칼선 안·같은 판 사양·같은 판 공정의 판이 있으면 그 판,
  없으면 새 판(정식 판 코드). 구성 조·칼사이즈·목형은 칼선 안에서, 사양·공정은 안에서.
- 제품 코드: 견적품(임시 코드)은 전환 때 정식 코드 (새 코드 / 리비전 / 기존 제품 그대로).
- 줄: 수량·단가 = 확정 수량·확정 단가, 준비비·청구 방식 = 안 박스, 판 종류 = 안.
- 사서 파는 완제품(구매품)은 판이 없다. 그 밖의 박스는 칼선 안이 있어야 한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.errors import BusinessError
from app.domain.masterdata import dielines
from app.domain.masterdata import service as md
from app.domain.masterdata.models import (
    Dieline,
    DielineSet,
    Item,
    Layout,
    LayoutLine,
    RoutingLine,
)
from app.domain.sales import quote_sheet as qs
from app.domain.sales import service as svc
from app.domain.sales.models import Quote, QuoteOption, QuoteOptionBox, SalesOrder

COATING, FINISH = "OP02", "OP03"  # 판 사양 칸으로 가는 공정 (세부 공정 코드를 쉼표로)
# 판 공정 비교 칸 (안 공정 ↔ 판 공정)
_STEP = ("process_code", "process_detail_id", "is_outsourced", "partner_id", "loss_rate")


def _bought(item: Item) -> bool:
    return item.category == "F" and item.procurement == "buy"


@dataclass
class BoxPlan:
    ob: QuoteOptionBox
    item: Item
    qty: int
    price: Decimal
    amount: Decimal
    up: int  # 견적 안의 조
    dieline_up: int | None  # 칼선 안의 조 (다르면 화면에 보이기만)
    code_choices: list[tuple[str, str]]  # (값, 이름): 견적품만
    code_default: str | None


@dataclass
class OptionPlan:
    opt: QuoteOption
    boxes: list[BoxPlan]
    candidates: list[Dieline]  # 고를 수 있는 확정 칼선 안
    dieline: Dieline | None  # 고른(처음 값) 칼선 안
    plate: Layout | None  # 이미 있는 같은 판 (없으면 새 판)
    needs_dieline: bool
    notes: list[str] = field(default_factory=list)

    @property
    def amount(self) -> Decimal:
        return sum((b.amount for b in self.boxes), Decimal(0))


# ================================================================ 고를 것


def _set_confirmed(db: Session, quote_id: int) -> list[Dieline]:
    """이 견적의 칼선에서 확정한 칼선 안."""
    sets = db.scalars(
        select(DielineSet).where(DielineSet.quote_id == quote_id, DielineSet.is_active)
    ).all()
    return [dl for s in sets for dl in s.dielines if dl.status == "confirmed"]


def candidates(db: Session, q: Quote, opt: QuoteOption) -> list[Dieline]:
    """안에 고를 수 있는 확정 칼선 안: 이 견적의 것 먼저, 그다음 안의 박스를 모두 앉힌
    같은 고객의 다른 확정 칼선 안(재발주)."""
    want = {ob.item_id for ob in opt.boxes if not _bought(ob.item)}
    out: list[Dieline] = []
    for dl in _set_confirmed(db, q.id):
        if dl not in out:
            out.append(dl)
    for item_id in want:
        for s in dielines.of_item(db, item_id):
            for dl in s.dielines:
                if (
                    dl.status == "confirmed"
                    and dl.customer_id == q.customer_id
                    and want <= {ln.item_id for ln in dl.lines}
                    and dl not in out
                ):
                    out.append(dl)
    return out


def _code_choices(db: Session, item: Item) -> tuple[list[tuple[str, str]], str | None]:
    if item.status != "quote":
        return [], None
    out = [("new", "새 제품 코드")]
    if item.revision_of_id and (src := db.get(Item, item.revision_of_id)) is not None:
        out += [
            (f"rev:{src.id}", f"{src.name} ({src.code}) 리비전"),
            (f"same:{src.id}", f"{src.name} ({src.code}) 그대로"),
        ]
    return out, svc.default_code_choice(db, item)


# ================================================================ 판 사양


def plate_values(opt: QuoteOption) -> dict[str, Any]:
    """안 → 판 사양 칸."""
    plate_steps = [p for p in opt.processes if p.item_id is None]

    def details(code: str) -> str | None:
        got = [p.detail.code for p in plate_steps if p.process_code == code and p.detail]
        return ",".join(got) or None

    return {
        "sheet_item_id": opt.sheet_item_id,
        "liner_item_id": opt.liner_item_id,
        "sheet_length": opt.sheet_length,
        "sheet_width": opt.sheet_width,
        "liner_length": opt.liner_length,
        "liner_width": opt.liner_width,
        "production_type": opt.production_type,
        "sabari": opt.sabari,
        "print_method": opt.print_method,
        "front_colors": opt.front_colors,
        "front_spot": opt.front_spot,
        "back_colors": opt.back_colors,
        "back_spot": opt.back_spot,
        "coating": details(COATING),
        "finishes": details(FINISH),
    }


def _opt_steps(opt: QuoteOption, item_id: int | None) -> list[tuple[Any, ...]]:
    return [tuple(getattr(p, k) for k in _STEP) for p in opt.processes if p.item_id == item_id]


def same_plate(db: Session, opt: QuoteOption, dl: Dieline | None) -> Layout | None:
    """같은 칼선 안·같은 판 사양·같은 판 공정의 판 (중지 빼고)."""
    if dl is None:
        return None
    want = plate_values(opt)
    steps = _opt_steps(opt, None)
    for lay in dielines.layouts_of(db, dl):
        if not lay.is_active or any(getattr(lay, k) != v for k, v in want.items()):
            continue
        have = [tuple(getattr(r, k) for k in _STEP) for r in md.plate_routing_lines(db, lay.id)]
        if have == steps:
            return lay
    return None


# ================================================================ 미리 보기


def plan(db: Session, q: Quote, picks: dict[int, int | None] | None = None) -> list[OptionPlan]:
    """전환 화면: 고른 안마다 박스·칼선 안 후보·판. picks = {안 id: 칼선 안 id | None}."""
    if q.status != "confirmed":
        raise BusinessError("확정한 견적만 고객 발주로 바꿀 수 있어요.")
    out: list[OptionPlan] = []
    for opt in [o for o in q.options if o.chosen]:
        cands = candidates(db, q, opt)
        needs = any(not _bought(ob.item) for ob in opt.boxes)
        dl: Dieline | None = None
        if needs:
            want = (picks or {}).get(opt.id)
            dl = next((d for d in cands if d.id == want), None) if want else None
            if dl is None and cands:
                dl = cands[0]
        ups = {ln.item_id: ln.up for ln in dl.lines} if dl else {}
        boxes: list[BoxPlan] = []
        for o2, ob in qs.confirmed_boxes(q):
            if o2.id != opt.id:
                continue
            qty = ob.confirmed_qty or 0
            price = ob.confirmed_price or Decimal(0)
            choices, default = _code_choices(db, ob.item)
            boxes.append(
                BoxPlan(
                    ob=ob,
                    item=ob.item,
                    qty=qty,
                    price=price,
                    amount=(price * qty).quantize(Decimal(1)),
                    up=ob.up,
                    dieline_up=ups.get(ob.item_id),
                    code_choices=choices,
                    code_default=default,
                )
            )
        p = OptionPlan(
            opt=opt,
            boxes=boxes,
            candidates=cands,
            dieline=dl,
            plate=same_plate(db, opt, dl),
            needs_dieline=needs,
        )
        if needs and dl is None:
            p.notes.append("확정한 칼선 안이 없어요. 칼선 작업에서 안을 확정해 주세요.")
        for b in boxes:
            if dl is not None and b.dieline_up is None and not _bought(b.item):
                p.notes.append(f"{b.item.name}이(가) 칼선 안 {dl.code}에 없어요.")
            elif b.dieline_up is not None and b.dieline_up != b.up:
                p.notes.append(f"{b.item.name}: 견적 {b.up}조 · 칼선 {b.dieline_up}조")
        out.append(p)
    if not out:
        raise BusinessError("확정 때 고른 안이 없어요.")
    return out


# ================================================================ 전환


def _new_plate(db: Session, q: Quote, opt: QuoteOption, dl: Dieline) -> Layout:
    names = [ob.item.name for ob in opt.boxes if not _bought(ob.item)]
    values = plate_values(opt) | {"customer_id": q.customer_id, "name": " + ".join(names)}
    values["quote_id"] = q.id
    lay = md.create_layout(db, values)
    for seq, p in enumerate([p for p in opt.processes if p.item_id is None], start=1):
        db.add(_routing(p, seq * 10, layout_id=lay.id))
    for ln in dl.lines:
        lay.lines.append(
            LayoutLine(item_id=ln.item_id, up=ln.up, seq=ln.seq, is_accessory=ln.is_accessory)
        )
    db.flush()
    dielines.attach(db, lay, dl)  # 칼사이즈·파일·목형, 칼선 안이 확정이면 판도 확정
    md.recalc_layout(db, lay, sync=False)
    return lay


def _routing(p: Any, seq: int, **owner: Any) -> RoutingLine:
    return RoutingLine(
        seq=seq,
        process_code=p.process_code,
        process_detail_id=p.process_detail_id,
        is_outsourced=p.is_outsourced,
        partner_id=p.partner_id,
        loss_rate=p.loss_rate,
        **owner,
    )


def _item_routing(db: Session, opt: QuoteOption, item: Item) -> None:
    """박스 공정(분할 뒤: 접착·조립 …): 제품에 아직 공정이 없을 때만 안에서 채운다."""
    if md.item_routing_lines(db, item.id):
        return
    steps = [p for p in opt.processes if p.item_id == item.id]
    for seq, p in enumerate(steps, start=1):
        db.add(_routing(p, 500 + seq * 10, item_id=item.id))
    db.flush()


def order_from_quote(
    db: Session,
    q: Quote,
    *,
    due_date: date | None,
    customer_po: str | None = None,
    note: str | None = None,
    picks: dict[int, int | None] | None = None,
    codes: dict[int, str] | None = None,
) -> SalesOrder:
    """확정 견적 → 고객 발주(등록).
    picks = {안 id: 칼선 안 id}, codes = {견적품 id: 코드 고르기}."""
    if due_date is None:
        raise BusinessError("납기를 넣어 주세요.")
    alive = db.scalar(
        select(SalesOrder.code).where(SalesOrder.quote_id == q.id, SalesOrder.status != "cancelled")
    )
    if alive:
        raise BusinessError(f"이 견적으로 만든 고객 발주 {alive}이(가) 있어요.")
    plans = plan(db, q, picks)
    for p in plans:
        if p.needs_dieline and p.dieline is None:
            raise BusinessError(f"{p.opt.name}: 확정한 칼선 안을 골라 주세요.")
        missing = [b.item.name for b in p.boxes if b.qty <= 0]
        if missing:
            raise BusinessError(f"{p.opt.name}: {', '.join(missing)} 확정 수량이 없어요.")
    o = svc.create_order(
        db,
        {
            "customer_id": q.customer_id,
            "quote_id": q.id,
            "due_date": due_date,
            "customer_po": customer_po,
            "note": note,
        },
    )
    for p in plans:
        lay: Layout | None = None
        if p.dieline is not None:
            lay = p.plate or _new_plate(db, q, p.opt, p.dieline)
        for b in p.boxes:
            item_lay = None if _bought(b.item) else lay
            if item_lay is not None:
                _item_routing(db, p.opt, b.item)
                if b.item.base_layout_id is None:
                    b.item.base_layout_id = item_lay.id
            svc.add_order_line(
                db,
                o,
                {
                    "item_id": b.item.id,
                    "qty": Decimal(b.qty),
                    "unit_price": b.price,
                    "layout_id": item_lay.id if item_lay else None,
                    "plate_type": p.opt.plate_type,
                    "prep": {f.kind: f.amount for f in b.ob.prep_fees},
                    "prep_billing": b.ob.prep_billing,
                },
            )
    coded = svc.code_quote_items(db, o, codes)  # 견적품 → 정식 제품 코드
    q.status = "won"
    audit.record(
        db,
        "convert",
        "quote",
        q.id,
        summary=f"{q.code} → {o.code}" + (f", 코드 {', '.join(coded)}" if coded else ""),
    )
    return o
