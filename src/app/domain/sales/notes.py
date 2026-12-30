"""고객 발주 비고 (12/26 공정 비고 정리).

고객 발주에 제품을 넣으면 판·제품의 비고(기본 비고 + 공정 비고)를 고객
발주로 복사한다. 판 비고는 고객 발주 + 판,
제품 비고는 고객 발주 라인마다. 고객 발주에서 고치고, 작업지시에는 그 공정에 해당하는 비고가 보인다
(판 기본 + 판 이 공정 + 제품 기본 + 제품 이 공정).
복사 전 고객 발주(지난 고객 발주)는 기준정보의 비고를 읽는다.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.errors import BusinessError
from app.domain.masterdata.models import Item, Layout, Process, ProcessNote
from app.domain.sales.models import OrderNote, SalesOrder, SalesOrderLine

# (기본 비고, {공정 코드: 글})
Notes = tuple[str, dict[str, str]]


def _active_lines(o: SalesOrder) -> list[SalesOrderLine]:
    return [ln for ln in o.lines if ln.status != "cancelled"]


def _master(db: Session, owner: Item | Layout) -> Notes:
    col = ProcessNote.item_id if isinstance(owner, Item) else ProcessNote.layout_id
    rows = db.scalars(select(ProcessNote).where(col == owner.id))
    return (owner.note or "", {n.process_code: n.text for n in rows})


def _add(db: Session, o: SalesOrder, notes: Notes, **key: Any) -> None:
    base, per = notes
    db.add(OrderNote(order_id=o.id, process_code=None, text=base, **key))
    for code, text in per.items():
        db.add(OrderNote(order_id=o.id, process_code=code, text=text, **key))


def ensure(db: Session, o: SalesOrder) -> int:
    """아직 복사하지 않은 판·제품의 비고를 고객 발주로 복사한다 (기본 줄 = 복사했다는 표시).
    라인을 넣을 때·리비전으로 바꿀 때·생산 확정 때·비고 탭을 열 때 부른다. 복사한 수 (판 + 라인)."""
    have = db.execute(
        select(OrderNote.layout_id, OrderNote.order_line_id).where(
            OrderNote.order_id == o.id, OrderNote.process_code.is_(None)
        )
    ).all()
    plates = {lay for lay, _ in have if lay}
    lines = {ln for _, ln in have if ln}
    n = 0
    for ln in _active_lines(o):
        if ln.layout_id and ln.layout_id not in plates:
            lay = db.get(Layout, ln.layout_id)
            if lay is not None:
                _add(db, o, _master(db, lay), layout_id=lay.id)
                plates.add(lay.id)
                n += 1
        if ln.id not in lines:
            _add(db, o, _master(db, ln.item), order_line_id=ln.id)
            lines.add(ln.id)
            n += 1
    if n:
        db.flush()
    return n


@dataclass
class NoteSet:
    """비고 탭의 판 하나 또는 제품(고객 발주 라인) 하나."""

    kind: str  # plate | line
    key: int  # 판 id 또는 고객 발주 라인 id
    title: str
    code: str
    base: str
    rows: list[OrderNote] = field(default_factory=list)  # 공정 비고 (공정 순서)
    sub: str = ""  # 제품: 판 코드 / 판: 앉은 제품

    @property
    def prefix(self) -> str:
        """양식 칸 앞머리 (p12_ = 판 12, l34_ = 고객 발주 라인 34)."""
        return f"{self.kind[0]}{self.key}_"


def note_sets(db: Session, o: SalesOrder) -> tuple[list[NoteSet], list[NoteSet]]:
    """비고 탭: (판들, 제품들). 쓰는 판·라인만 (취소 라인 빼고)."""
    order = dict(db.execute(select(Process.code, Process.sort_order)).all())
    rows = list(db.scalars(select(OrderNote).where(OrderNote.order_id == o.id)))
    lines = _active_lines(o)
    plates: dict[int, NoteSet] = {}
    products: dict[int, NoteSet] = {}
    for ln in lines:
        if ln.layout_id and ln.layout_id not in plates:
            lay = db.get(Layout, ln.layout_id)
            if lay is not None:
                plates[lay.id] = NoteSet("plate", lay.id, lay.name, lay.code, "")
        products[ln.id] = NoteSet(
            "line",
            ln.id,
            ln.item.name,
            ln.item.code,
            "",
            sub=db.get(Layout, ln.layout_id).code if ln.layout_id else "",
        )
    for lay_id, ns in plates.items():
        ns.sub = ", ".join(dict.fromkeys(ln.item.name for ln in lines if ln.layout_id == lay_id))
    for r in rows:
        ns = plates.get(r.layout_id or 0) if r.layout_id else products.get(r.order_line_id or 0)
        if ns is None:
            continue
        if r.process_code is None:
            ns.base = r.text or ""
        else:
            ns.rows.append(r)
    for ns in (*plates.values(), *products.values()):
        ns.rows.sort(key=lambda r: (order.get(r.process_code, 0), r.process_code))
    return list(plates.values()), list(products.values())


def save(
    db: Session,
    o: SalesOrder,
    kind: str,
    key: int,
    base: str | None,
    rows: Iterable[tuple[str, str]],
) -> bool:
    """판 하나·제품 하나의 고객 발주 비고를 바꾼다 (기준정보는 그대로). 바뀌었는지."""
    if kind == "plate":
        if all(ln.layout_id != key for ln in _active_lines(o)):
            raise BusinessError("이 고객 발주에 쓰지 않는 판이에요.")
        owner: dict[str, Any] = {"layout_id": key}
        cond = OrderNote.layout_id == key
    else:
        if all(ln.id != key for ln in _active_lines(o)):
            raise BusinessError("이 고객 발주의 라인이 아니에요.")
        owner = {"order_line_id": key}
        cond = OrderNote.order_line_id == key
    merged: dict[str, list[str]] = {}
    for code, text in rows:
        code, text = (code or "").strip(), (text or "").strip()
        if code and text:
            if db.get(Process, code) is None:
                raise BusinessError(f"없는 공정이에요: {code}")
            merged.setdefault(code, []).append(text)
    after: dict[str | None, str] = {k: "\n".join(v) for k, v in merged.items()}
    after[None] = (base or "").strip()
    current = list(db.scalars(select(OrderNote).where(OrderNote.order_id == o.id, cond)))
    before = {r.process_code: r.text or "" for r in current}
    if before == after:
        return False
    for r in current:
        if r.process_code in after:
            r.text = after.pop(r.process_code)
        else:
            db.delete(r)
    for code, text in after.items():
        db.add(OrderNote(order_id=o.id, process_code=code, text=text, **owner))
    db.flush()
    label = "판" if kind == "plate" else "제품"
    audit.record(db, "note", "sales_order", o.id, summary=f"{o.code} {label} 비고")
    return True


# ---------------------------------------------------------------- 작업지시에 보이는 비고


class NoteBook:
    """Job들의 비고 (작업지시마다 그 공정의 비고). 한 번에 읽어 둔다."""

    def __init__(self, db: Session, jobs: Iterable[Any]) -> None:
        jobs = list(jobs)
        self.plate: dict[tuple[int, int], Notes] = {}  # (고객 발주, 판) → 비고
        self.line: dict[int, Notes] = {}  # 고객 발주 라인 → 비고
        self.items: dict[int, list[tuple[int, str]]] = {}  # Job → [(고객 발주 라인, 제품 이름)]
        if not jobs:
            return
        order_ids = {j.order_id for j in jobs}
        bases: dict[tuple[Any, ...], str] = {}  # 복사한 판·라인 (기본 줄이 있다)
        per: dict[tuple[Any, ...], dict[str, str]] = defaultdict(dict)
        for r in db.scalars(select(OrderNote).where(OrderNote.order_id.in_(order_ids))):
            k = ("p", r.order_id, r.layout_id) if r.layout_id else ("l", r.order_line_id)
            if r.process_code is None:
                bases[k] = r.text or ""
            else:
                per[k][r.process_code] = r.text or ""

        def copied(k: tuple[Any, ...]) -> Notes:
            return (bases[k], per.get(k, {}))

        for j in jobs:
            pk = ("p", j.order_id, j.layout_id)
            if pk in bases:
                self.plate[(j.order_id, j.layout_id)] = copied(pk)
            else:  # 복사 전 고객 발주: 기준정보
                lay = db.get(Layout, j.layout_id)
                self.plate[(j.order_id, j.layout_id)] = _master(db, lay) if lay else ("", {})
            items: list[tuple[int, str]] = []
            for ji in j.items:
                lk = ("l", ji.order_line_id)
                if ji.order_line_id not in self.line:
                    self.line[ji.order_line_id] = (
                        copied(lk) if lk in bases else _master(db, ji.item)
                    )
                items.append((ji.order_line_id, ji.item.name))
            self.items[j.id] = list(dict.fromkeys(items))

    def for_wo(self, job: Any, process_code: str, order_line_id: int | None = None) -> list[str]:
        """작업지시 하나의 비고: 판 기본 → 판 이 공정 → 제품 기본 → 제품 이 공정, 같은 글은 한 번.
        분할 뒤 작업지시(order_line_id)는 그 제품만, 분할 전은 Job의 모든 제품 (여럿이면 이름)."""
        out: list[str] = []

        def put(text: str | None, prefix: str = "") -> None:
            t = (text or "").strip()
            if t and (prefix + t) not in out:
                out.append(prefix + t)

        base, per = self.plate.get((job.order_id, job.layout_id), ("", {}))
        put(base)
        put(per.get(process_code))
        items = self.items.get(job.id, [])
        if order_line_id is not None:
            items = [x for x in items if x[0] == order_line_id] or [(order_line_id, "")]
        many = len({name for _, name in items}) > 1
        for line_id, name in items:
            b, p = self.line.get(line_id, ("", {}))
            prefix = f"{name}: " if many and name else ""
            put(b, prefix)
            put(p.get(process_code), prefix)
        return out


def piece_line(job: Any, piece: Any) -> int | None:
    """개체 Lot의 고객 발주 라인 (분할 뒤 작업지시의 제품
    비고). Lot에 없으면 Job의 같은 품목 라인."""
    if piece is None:
        return None
    if piece.order_line_id:
        return int(piece.order_line_id)
    return next((ji.order_line_id for ji in job.items if ji.item_id == piece.item_id), None)
