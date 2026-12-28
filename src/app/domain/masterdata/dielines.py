"""칼선 (12/29 흐름 개편 1단계, 개발 현황 14.2).

칼선 = 구성(제품·조, 독판·합판) · 칼사이즈 · 시트 크기 · 판배열·칼선 도면 · 목형.
판 = 칼선 + 사양(원지·원단, 인쇄, 코팅·후가공, 판 공정). 같은 칼선의 판들은 목형 하나를 함께 쓴다.

- 판의 구성 칸(줄·조, 칼사이즈, 시트 크기, 판배열 파일, 잠금, 목형 칸)은 칼선의 사본이다.
  판에서 고치면(지금 화면들) 칼선으로 올리고(pull) 같은 칼선의 다른 판에 내려준다(push).
  칼선에서 고치면(칼선 작업) 그 칼선의 판 모두에 내려준다.
- 칼선 확정은 목형 없이 한다. 확정하면 작성 중인 판도 함께 확정된다(판 확정 = 칼선 확정).
- 목형을 발주하면 칼선이 잠긴다(그 칼선의 판도). 고치려면 칼선 새 버전.
- 생산에 쓰인 판이 있는 칼선은 구성을 바꿀 수 없다 (판 새 버전 → 칼선도 새 버전).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock, numbering
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules
from app.domain.masterdata.models import (
    Asset,
    Customer,
    Dieline,
    DielineLine,
    Item,
    Layout,
    LayoutLine,
    LayoutTool,
)

# 판에 사본으로 두는 칼선 칸
STRUCT = (
    "sheet_length",
    "sheet_width",
    "blank_length",
    "blank_width",
    "blank_confirmed_at",
    "blank_confirmed_by",
    "file_id",
    "locked_at",
    "locked_reason",
)
STATUS = rules.LAYOUT_STATUS

# 칼선 확정 뒤 (sales가 등록: 칼선 의뢰 단계, 디자인 담당 알림)
CONFIRMED_HOOKS: list[Callable[[Session, Dieline], None]] = []


# ================================================================ 찾기


def get(db: Session, dieline_id: int) -> Dieline:
    dl = db.get(Dieline, dieline_id)
    if dl is None:
        raise NotFoundError("칼선을 찾을 수 없어요.")
    return dl


def layouts_of(db: Session, dl: Dieline | None, *, live: bool = True) -> list[Layout]:
    """이 칼선의 판 (live = 중지 빼고)."""
    if dl is None or dl.id is None:
        return []
    stmt = select(Layout).where(Layout.dieline_id == dl.id)
    if live:
        stmt = stmt.where(Layout.status != "stopped")
    return list(db.scalars(stmt.order_by(Layout.id)).unique())


def of(db: Session, lay: Layout) -> Dieline:
    """판의 칼선 (없으면 판 구성으로 만든다)."""
    return ensure(db, lay)


def search(
    db: Session,
    q: str | None = None,
    *,
    status: str | None = None,
    customer_id: int | None = None,
    limit: int = 300,
) -> list[Dieline]:
    """칼선 대장: 고객·제품·코드로 찾기. 지난 버전도 나온다."""
    stmt = select(Dieline).join(Customer, Customer.id == Dieline.customer_id)
    if status == "live":
        stmt = stmt.where(Dieline.status != "stopped")
    elif status:
        stmt = stmt.where(Dieline.status == status)
    if customer_id:
        stmt = stmt.where(Dieline.customer_id == customer_id)
    if q and q.strip():
        like = f"%{q.strip()}%"
        items = (
            select(DielineLine.dieline_id)
            .join(Item, Item.id == DielineLine.item_id)
            .where(or_(Item.name.ilike(like), Item.code.ilike(like)))
        )
        stmt = stmt.where(
            or_(
                Dieline.code.ilike(like),
                Dieline.name.ilike(like),
                Customer.name.ilike(like),
                Dieline.id.in_(items),
            )
        )
    return list(db.scalars(stmt.order_by(Dieline.code.desc()).limit(limit)).unique())


def of_item(db: Session, item_id: int) -> list[Dieline]:
    """이 제품이 들어간 칼선 (중지 빼고)."""
    return list(
        db.scalars(
            select(Dieline)
            .join(DielineLine, DielineLine.dieline_id == Dieline.id)
            .where(DielineLine.item_id == item_id, Dieline.status != "stopped")
            .order_by(Dieline.code)
        ).unique()
    )


def blank_text(dl: Dieline) -> str:
    from app.domain.masterdata import service as md

    if dl.blank_length is None and dl.blank_width is None:
        return ""
    return "×".join(md._mm_short(v) for v in (dl.blank_length, dl.blank_width))


def die(db: Session, dl: Dieline) -> Asset | None:
    """지금 쓰는 목형 (폐기 아님)."""
    a = db.get(Asset, dl.die_id) if dl.die_id else None
    return a if a is not None and a.status != "disposed" and a.is_active else None


# ================================================================ 만들기


def _code(db: Session, cust: Customer, serial: int | None = None, ver: int = 1) -> tuple[str, int]:
    if serial is None:
        code, seq = numbering.allocate(db, "dieline", customer=cust.code, ver=ver)
        return code, seq or 0
    fmt = numbering.get_format(db, "dieline")
    return numbering.render(fmt, customer=cust.code, seq=serial, ver=ver), serial


def _check_item(db: Session, customer_id: int, item: Item | None) -> Item:
    from app.domain.masterdata import service as md

    if item is None:
        raise BusinessError("제품을 찾을 수 없어요.")
    if item.category not in ("F", "I"):
        raise BusinessError("칼선에는 완제품·구성품만 넣을 수 있어요.")
    if item.customer_id != customer_id:
        raise BusinessError(f"{item.name}은(는) 다른 고객의 제품이에요.")
    if rules.is_bought(item.category, md.snapshot(item)):
        raise BusinessError(f"{item.name}은(는) 구매해서 파는 품목이라 칼선이 없어요.")
    return item


def default_name(items: list[Item]) -> str:
    from app.domain.masterdata import service as md

    return md.default_layout_name([it.name for it in items])


def create(
    db: Session,
    customer_id: int,
    items: Iterable[tuple[int, int]],
    *,
    name: str | None = None,
    request_id: int | None = None,
    note: str | None = None,
) -> Dieline:
    """칼선 의뢰에서 새 칼선 (작성): 제품·조. 칼사이즈·시트 크기는 목형실이 넣는다."""
    cust = db.get(Customer, customer_id)
    if cust is None:
        raise BusinessError("고객사를 찾을 수 없어요.")
    pairs = list(items)
    if not pairs:
        raise BusinessError("칼선에 넣을 제품을 골라 주세요.")
    picked: list[Item] = []
    for item_id, up in pairs:
        it = _check_item(db, cust.id, db.get(Item, item_id))
        if up <= 0:
            raise BusinessError("조는 1 이상이어야 해요.")
        if it in picked:
            raise BusinessError(f"{it.name}을(를) 두 번 넣었어요.")
        picked.append(it)
    code, serial = _code(db, cust)
    dl = Dieline(
        code=code,
        name=(name or "").strip() or default_name(picked),
        customer_id=cust.id,
        serial=serial,
        version=1,
        status="draft",
        request_id=request_id,
        note=(note or "").strip() or None,
    )
    dl.lines = [
        DielineLine(item_id=it.id, up=up, seq=(i + 1) * 10)
        for i, (it, (_, up)) in enumerate(zip(picked, pairs, strict=True))
    ]
    db.add(dl)
    db.flush()
    _recalc(dl)
    audit.record(db, "create", "dieline", dl.id, summary=f"{dl.code} {dl.name}")
    return dl


def ensure(db: Session, lay: Layout) -> Dieline:
    """판에 칼선이 없으면 판 구성으로 하나 만든다 (새 판, 예전 판)."""
    if lay.dieline_id is not None:
        dl = db.get(Dieline, lay.dieline_id)
        assert dl is not None
        return dl
    if lay.id is None:
        db.flush()
    cust = db.get(Customer, lay.customer_id)
    assert cust is not None
    code, serial = _code(db, cust)
    dl = Dieline(
        code=code,
        name=lay.name,
        customer_id=lay.customer_id,
        serial=serial,
        version=1,
        status="confirmed" if lay.status == "confirmed" else "draft",
        confirmed_at=lay.confirmed_at,
        confirmed_by=lay.confirmed_by,
        **{k: getattr(lay, k) for k in STRUCT},
    )
    dl.lines = [_line_of(ln) for ln in lay.lines]
    db.add(dl)
    db.flush()
    _recalc(dl)
    lay.dieline_id = dl.id
    md_link = next((lt for lt in _layout_tools(db, lay.id) if lt.kind == "MD"), None)
    if md_link is not None:
        dl.die_id = md_link.asset_id
    db.flush()
    return dl


def _line_of(ln: LayoutLine | DielineLine) -> DielineLine:
    return DielineLine(item_id=ln.item_id, up=ln.up, seq=ln.seq, is_accessory=ln.is_accessory)


def _recalc(dl: Dieline) -> None:
    dl.layout_type = "mixed" if len(dl.lines) > 1 else "single"
    dl.total_up = sum(ln.up for ln in dl.lines)


# ================================================================ 판 ↔ 칼선 맞추기


def _same_lines(a: Iterable[LayoutLine | DielineLine], b: Iterable[LayoutLine | DielineLine]):
    def key(ln: LayoutLine | DielineLine) -> tuple[Any, ...]:
        return (ln.item_id, ln.up, ln.seq, bool(ln.is_accessory))

    return sorted(map(key, a)) == sorted(map(key, b))


def _copy_lines(src: Iterable[LayoutLine | DielineLine], dst: Layout | Dieline) -> None:
    """줄을 item 기준으로 맞춘다 (같은 품목 줄은 고치고, 없는 것은 지우고, 새 것은 더함)."""
    want = {ln.item_id: ln for ln in src}
    cls = LayoutLine if isinstance(dst, Layout) else DielineLine
    for ln in list(dst.lines):
        if ln.item_id not in want:
            dst.lines.remove(ln)  # type: ignore[arg-type]
    have = {ln.item_id: ln for ln in dst.lines}
    for item_id, s in want.items():
        d = have.get(item_id)
        if d is None:
            dst.lines.append(  # type: ignore[arg-type]
                cls(item_id=item_id, up=s.up, seq=s.seq, is_accessory=s.is_accessory)
            )
        else:
            d.up, d.seq, d.is_accessory = s.up, s.seq, s.is_accessory


def _differs(dl: Dieline, lay: Layout) -> bool:
    if any(getattr(dl, k) != getattr(lay, k) for k in STRUCT):
        return True
    return not _same_lines(dl.lines, lay.lines)


def _only_new_file(dl: Dieline, lay: Layout) -> bool:
    """다른 데가 없고 판에 없던 판배열 파일만 생긴다."""
    if lay.file_id is not None or dl.file_id is None:
        return False
    same = all(getattr(dl, k) == getattr(lay, k) for k in STRUCT if k != "file_id")
    return same and _same_lines(dl.lines, lay.lines)


def pull(db: Session, lay: Layout) -> Dieline:
    """판에서 고친 구성을 칼선으로 올리고 같은 칼선의 다른 판에 내려준다."""
    dl = ensure(db, lay)
    if not _differs(dl, lay):
        return dl
    for k in STRUCT:
        setattr(dl, k, getattr(lay, k))
    _copy_lines(lay.lines, dl)
    _recalc(dl)
    db.flush()
    push(db, dl, skip=lay.id)
    return dl


def push(db: Session, dl: Dieline, *, skip: int | None = None) -> None:
    """칼선의 구성을 그 칼선의 판 모두에 내려준다 (중지된 판 빼고). 생산에 쓰인 판은 못 바꾼다."""
    from app.domain.masterdata import service as md

    for lay in layouts_of(db, dl):
        if lay.id == skip:
            continue
        if _differs(dl, lay):
            if _only_new_file(dl, lay):  # 판배열 파일 처음 올리기는 생산 중이어도 (12/17)
                lay.file_id = dl.file_id
                db.flush()
            else:
                if md.plate_in_production(db, lay.id):
                    raise BusinessError(
                        f"칼선 {dl.code}을(를) 함께 쓰는 판 {lay.code}이(가) 생산에 쓰여 "
                        "고칠 수 없어요.",
                        "판 새 버전을 만들면 칼선도 새 버전이 돼요.",
                    )
                for k in STRUCT:
                    setattr(lay, k, getattr(dl, k))
                _copy_lines(dl.lines, lay)
                db.flush()
                md.recalc_layout(db, lay, sync=False)
        _push_die(db, dl, lay)


def _layout_tools(db: Session, layout_id: int) -> list[LayoutTool]:
    return list(db.scalars(select(LayoutTool).where(LayoutTool.layout_id == layout_id)).unique())


def _push_die(db: Session, dl: Dieline, lay: Layout) -> None:
    """판의 목형 칸 = 칼선의 목형."""
    lt = next((x for x in _layout_tools(db, lay.id) if x.kind == "MD"), None)
    if dl.die_id is None:
        if lt is not None:
            db.delete(lt)
            db.flush()
        return
    if lt is None:
        db.add(LayoutTool(layout_id=lay.id, kind="MD", process_detail_id=None, asset_id=dl.die_id))
        db.flush()
    elif lt.asset_id != dl.die_id:
        lt.asset_id = dl.die_id
        db.flush()


def attach(db: Session, lay: Layout, dl: Dieline) -> None:
    """판을 다른 칼선에 붙인다 (같은 고객, 같은 제품 구성). 판의 구성이 칼선 것으로 바뀐다."""
    from app.domain.masterdata import service as md

    if dl.customer_id != lay.customer_id:
        raise BusinessError("같은 고객의 칼선만 고를 수 있어요.")
    if dl.status == "stopped":
        raise BusinessError(f"{dl.code}은(는) 중지된 칼선이에요.")
    if lay.dieline_id == dl.id:
        return
    if {ln.item_id for ln in dl.lines} != {ln.item_id for ln in lay.lines}:
        raise BusinessError(
            "판의 제품과 칼선의 제품이 달라요.", "같은 제품이 들어간 칼선만 고를 수 있어요."
        )
    md.check_layout_editable(lay)
    before = lay.dieline.code if lay.dieline else None
    lay.dieline_id = dl.id
    db.flush()
    db.refresh(lay, ["dieline"])
    push(db, dl)
    if dl.status == "confirmed" and lay.status == "draft":
        md.confirm_layout(db, lay, from_dieline=True)
    audit.record(
        db,
        "dieline",
        "layout",
        lay.id,
        summary=f"{lay.code} 칼선 {before or '없음'} → {dl.code}",
    )


# ================================================================ 칼선 고치기 (칼선 작업)


def editable(db: Session, dl: Dieline) -> None:
    """구성을 고칠 수 있는지: 중지·잠금이 아니고, 생산에 쓰인 판이 없다."""
    from app.domain.masterdata import service as md

    if dl.status == "stopped":
        raise BusinessError("중지된 칼선은 고칠 수 없어요.", "새 버전을 만들어 고쳐 주세요.")
    if dl.locked_at is not None:
        why = f" ({dl.locked_reason})" if dl.locked_reason else ""
        raise BusinessError(
            f"목형을 발주해 잠긴 칼선이에요{why}.",
            "조·배치·시트를 바꾸려면 칼선 새 버전을 만들어 주세요 (목형 수정·폐기 비용이 생겨요).",
        )
    for lay in layouts_of(db, dl):
        if md.plate_in_production(db, lay.id):
            raise BusinessError(
                f"생산에 쓰인 판 {lay.code}의 칼선이라 고칠 수 없어요.",
                "칼선 새 버전을 만들어 고쳐 주세요.",
            )


def _first_layout(db: Session, dl: Dieline) -> Layout | None:
    lays = layouts_of(db, dl)
    return lays[0] if lays else None


def add_line(db: Session, dl: Dieline, item_id: int, up: int) -> None:
    from app.domain.masterdata import service as md

    editable(db, dl)
    if (lay := _first_layout(db, dl)) is not None:
        md.add_layout_line(db, lay, item_id, up)  # 판 검사(원지·공정 맞음)까지, 올리고 내려줌
        return
    it = _check_item(db, dl.customer_id, db.get(Item, item_id))
    if up <= 0:
        raise BusinessError("조는 1 이상이어야 해요.")
    if any(ln.item_id == it.id for ln in dl.lines):
        raise BusinessError("이미 넣은 제품이에요. 조를 고쳐 주세요.")
    seq = max((ln.seq for ln in dl.lines), default=0) + 10
    dl.lines.append(DielineLine(item_id=it.id, up=up, seq=seq))
    _recalc(dl)
    _edited(db, dl, f"{it.name} 더함 (조 {up})")


def update_line(db: Session, dl: Dieline, line_id: int, up: int) -> None:
    from app.domain.masterdata import service as md

    editable(db, dl)
    line = next((ln for ln in dl.lines if ln.id == line_id), None)
    if line is None:
        raise NotFoundError("칼선 줄을 찾을 수 없어요.")
    if up <= 0:
        raise BusinessError("조는 1 이상이어야 해요.")
    if (lay := _first_layout(db, dl)) is not None:
        ll = next(x for x in lay.lines if x.item_id == line.item_id)
        md.update_layout_line(db, lay, ll, up)
        return
    if line.up != up:
        line.up = up
        _recalc(dl)
        _edited(db, dl, f"{line.item.name} 조 {up}")


def remove_line(db: Session, dl: Dieline, line_id: int) -> None:
    from app.domain.masterdata import service as md

    editable(db, dl)
    line = next((ln for ln in dl.lines if ln.id == line_id), None)
    if line is None:
        raise NotFoundError("칼선 줄을 찾을 수 없어요.")
    if len(dl.lines) == 1:
        raise BusinessError("칼선에는 제품이 하나 이상 있어야 해요.")
    if (lay := _first_layout(db, dl)) is not None:
        ll = next(x for x in lay.lines if x.item_id == line.item_id)
        md.remove_layout_line(db, lay, ll)
        return
    name = line.item.name
    dl.lines.remove(line)
    _recalc(dl)
    _edited(db, dl, f"{name} 뺌")


def update_sizes(
    db: Session,
    dl: Dieline,
    *,
    blank: tuple[Any, Any] | None = None,
    sheet: tuple[Any, Any] | None = None,
) -> None:
    """칼사이즈·시트 크기. 칼사이즈를 바꾸면 칼사이즈 확정이 풀린다 (칼선 확정 때 다시)."""
    from app.domain.masterdata import service as md

    editable(db, dl)
    if blank is not None:
        bl = md.mm(blank[0], "칼사이즈 장") if str(blank[0] or "").strip() else None
        bw = md.mm(blank[1], "칼사이즈 폭") if str(blank[1] or "").strip() else None
    else:
        bl, bw = dl.blank_length, dl.blank_width
    if sheet is not None:
        sl, sw = (_int(sheet[0], "시트 장"), _int(sheet[1], "시트 폭"))
    else:
        sl, sw = dl.sheet_length, dl.sheet_width
    if (bl, bw, sl, sw) == (dl.blank_length, dl.blank_width, dl.sheet_length, dl.sheet_width):
        return
    lay = _first_layout(db, dl)
    if lay is not None:
        if (sl, sw) != (lay.sheet_length, lay.sheet_width):
            md.update_layout(db, lay, {"sheet_length": sl, "sheet_width": sw})
        if (bl, bw) != (lay.blank_length, lay.blank_width) and bl and bw:
            md.update_layout_blank(db, lay, bl, bw)
        db.refresh(dl)
        return
    if (bl, bw) != (dl.blank_length, dl.blank_width):
        dl.blank_confirmed_at = dl.blank_confirmed_by = None
    dl.blank_length, dl.blank_width, dl.sheet_length, dl.sheet_width = bl, bw, sl, sw
    _edited(db, dl, f"칼사이즈 {blank_text(dl) or '없음'} · 시트 {dl.size.text or '없음'}")


def _int(v: Any, label: str) -> int | None:
    text = str(v or "").replace(",", "").strip()
    if not text:
        return None
    if not text.isdigit() or int(text) <= 0:
        raise BusinessError(f"{label}은(는) 1 이상의 정수(mm)로 넣어 주세요.")
    return int(text)


def update_header(db: Session, dl: Dieline, name: str | None, note: str | None) -> None:
    """이름·비고는 잠겨도 고칠 수 있다."""
    name = (name or "").strip()
    if not name:
        raise BusinessError("칼선 이름을 넣어 주세요.")
    dl.name, dl.note = name, (note or "").strip() or None
    db.flush()
    audit.record(db, "update", "dieline", dl.id, summary=f"{dl.code} {dl.name}")


def _edited(db: Session, dl: Dieline, what: str) -> None:
    db.flush()
    audit.record(db, "update", "dieline", dl.id, summary=f"{dl.code} {what}")


# ================================================================ 확정 · 잠금 · 버전


def missing(dl: Dieline) -> list[str]:
    out = []
    if not dl.lines:
        out.append("제품")
    if not (dl.blank_length and dl.blank_width):
        out.append("칼사이즈")
    if not (dl.sheet_length and dl.sheet_width):
        out.append("시트 크기")
    return out


def confirm(db: Session, dl: Dieline) -> None:
    """칼선 확정 (목형실): 구성·칼사이즈·시트 크기. 목형은 없어도 된다.
    작성 중인 판도 함께 확정된다 (판 확정 = 칼선 확정)."""
    from app.domain.masterdata import service as md

    if dl.status != "draft":
        raise BusinessError("작성 중인 칼선만 확정할 수 있어요.")
    if miss := missing(dl):
        raise BusinessError(f"{'·'.join(miss)}을(를) 넣은 뒤 확정해 주세요.")
    now, who = clock.now(), current_actor().user_id
    dl.status = "confirmed"
    dl.confirmed_at, dl.confirmed_by = now, who
    if dl.blank_confirmed_at is None:
        dl.blank_confirmed_at, dl.blank_confirmed_by = now, who
    db.flush()
    push(db, dl)
    audit.record(
        db,
        "confirm",
        "dieline",
        dl.id,
        summary=f"{dl.code} 칼사이즈 {blank_text(dl)} · 시트 {dl.size.text}",
    )
    for lay in layouts_of(db, dl):
        if lay.status == "draft":
            md.confirm_layout(db, lay, from_dieline=True)
    for ln in dl.lines:
        md._spec_confirmed(db, ln.item)
    for hook in CONFIRMED_HOOKS:
        hook(db, dl)


def lock(db: Session, dl: Dieline, reason: str) -> None:
    """목형 발주 → 칼선 잠금 (그 칼선의 판도)."""
    if dl.status != "confirmed":
        raise BusinessError("확정한 칼선에서 목형을 발주해요.", "칼선을 먼저 확정해 주세요.")
    if dl.locked_at is None:
        dl.locked_at, dl.locked_reason = clock.now(), reason
        db.flush()
        push(db, dl)
        audit.record(db, "lock", "dieline", dl.id, summary=f"{dl.code} {reason}")


def stop(db: Session, dl: Dieline) -> None:
    for lay in layouts_of(db, dl):
        raise BusinessError(
            f"판 {lay.code}이(가) 이 칼선을 써요.",
            "판을 중지하거나 다른 칼선으로 바꾼 뒤 중지해요.",
        )
    dl.status = "stopped"
    audit.record(db, "stop", "dieline", dl.id, summary=dl.code)


def new_version(db: Session, dl: Dieline, *, layouts: Iterable[Layout] = ()) -> Dieline:
    """칼선 새 버전 (같은 일련, 버전 +1, 작성). 목형 연결은 이어받는다 (목형실이 바꿀 수 있다).
    layouts = 새 버전으로 옮길 판 (판 새 버전)."""
    cust = db.get(Customer, dl.customer_id)
    assert cust is not None
    latest = db.scalar(
        select(func.max(Dieline.version)).where(
            Dieline.customer_id == dl.customer_id, Dieline.serial == dl.serial
        )
    )
    code, _ = _code(db, cust, dl.serial, (latest or 0) + 1)
    new = Dieline(
        code=code,
        name=dl.name,
        customer_id=dl.customer_id,
        serial=dl.serial,
        version=(latest or 0) + 1,
        status="draft",
        sheet_length=dl.sheet_length,
        sheet_width=dl.sheet_width,
        blank_length=dl.blank_length,
        blank_width=dl.blank_width,
        file_id=dl.file_id,
        die_id=dl.die_id,
        request_id=dl.request_id,
        note=dl.note,
    )
    new.lines = [_line_of(ln) for ln in dl.lines]
    db.add(new)
    db.flush()
    _recalc(new)
    for lay in layouts:
        lay.dieline_id = new.id
    db.flush()
    _copy_files(db, dl, new)
    audit.record(db, "new_version", "dieline", new.id, summary=f"{dl.code} → {new.code}")
    return new


def _copy_files(db: Session, src: Dieline, dst: Dieline) -> None:
    """지금 목형 파일을 새 버전에도 붙인다 (같은 파일을 가리키는 줄)."""
    from app.domain.sales.models import DesignFile

    for f in db.scalars(
        select(DesignFile).where(DesignFile.dieline_id == src.id, DesignFile.replaced_at.is_(None))
    ):
        db.add(
            DesignFile(
                kind=f.kind,
                dieline_id=dst.id,
                layout_id=f.layout_id,
                request_id=f.request_id,
                file_id=f.file_id,
                note=f.note,
            )
        )
    db.flush()


# ================================================================ 목형


def link_die(db: Session, dl: Dieline, asset: Asset | None) -> None:
    """칼선에 목형을 연결한다 (기존 목형·입고한 목형). None이면 연결을 푼다.
    그 칼선의 판 모두 목형 칸이 같아진다."""
    if asset is not None:
        if asset.kind != "MD":
            raise BusinessError("목형만 칼선에 연결해요.")
        if asset.status == "disposed":
            raise BusinessError(f"{asset.code}은(는) 폐기한 목형이에요.")
        if asset.customer_id is not None and asset.customer_id != dl.customer_id:
            raise BusinessError(
                f"{asset.code}은(는) 다른 고객의 목형이에요.", "같은 고객 것(또는 범용)만 연결해요."
            )
    before = db.get(Asset, dl.die_id) if dl.die_id else None
    new_id = asset.id if asset is not None else None
    if dl.die_id == new_id:
        for lay in layouts_of(db, dl):
            _push_die(db, dl, lay)
        return
    dl.die_id = new_id
    db.flush()
    for lay in layouts_of(db, dl):
        _push_die(db, dl, lay)
    audit.record(
        db,
        "link_tool" if asset is not None else "unlink_tool",
        "dieline",
        dl.id,
        summary=f"{dl.code} 목형 "
        + (
            f"{before.code + ' → ' if before else ''}{asset.code}"
            if asset is not None
            else f"{before.code if before else ''} 연결 해제"
        ),
    )


def die_candidates(db: Session, dl: Dieline) -> list[Asset]:
    """연결할 수 있는 목형: 같은 고객(또는 범용), 폐기 아님."""
    return list(
        db.scalars(
            select(Asset)
            .where(
                Asset.kind == "MD",
                Asset.status != "disposed",
                Asset.is_active.is_(True),
                Asset.customer_id.is_(None) | (Asset.customer_id == dl.customer_id),
            )
            .order_by(Asset.code)
        )
    )


def request_die(db: Session, dl: Dieline) -> None:
    """목형 의뢰 (목형 작업 「의뢰」). 수주 전환 때 저절로 (3단계), 그 전에는 버튼으로."""
    if dl.status != "confirmed":
        raise BusinessError("확정한 칼선에서 목형을 의뢰해요.")
    if die(db, dl) is not None:
        raise BusinessError(f"{dl.code}에는 이미 목형이 있어요.")
    if dl.die_requested_at is None:
        dl.die_requested_at, dl.die_requested_by = clock.now(), current_actor().user_id
        db.flush()
        audit.record(db, "die_request", "dieline", dl.id, summary=f"{dl.code} 목형 의뢰")


@dataclass(frozen=True)
class Brief:
    """판·품목 화면에 보이는 칼선 한 줄."""

    dieline: Dieline
    die: Asset | None
    layouts: int

    @property
    def label(self) -> str:
        return STATUS.get(self.dieline.status, self.dieline.status)


def brief(db: Session, dl: Dieline | None) -> Brief | None:
    if dl is None:
        return None
    return Brief(dl, die(db, dl), len(layouts_of(db, dl)))
