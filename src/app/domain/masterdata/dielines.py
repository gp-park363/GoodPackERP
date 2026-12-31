"""칼선·판배열 (12/29 흐름 개편 1단계, 12/29 회의, 개발 현황 14.2).

칼선(DielineSet) = 견적 하나에 하나. 영업이 견적에서 의뢰하면 견적의 박스가 박스 줄로 들어온다.
목형실이 박스마다 칼선 도면을 올리고 판배열(Dieline)을 여러 개 만든다 (A+B 합판, A 독판 …).
판배열 = 앉힌 박스·조, 시트 규격, 칼사이즈 하나(그 판배열 기준, 기준 원지/원단), 합판 도면, 목형.

- 판 = 판배열 + 사양. 판의 구성·조·시트·칼사이즈·판배열 파일·잠금은 판배열의 사본이다.
  판에서 고치면(지금 화면들) 판배열로 올리고(pull) 같은 판배열의 다른 판에 내려준다(push).
  판배열에서 고치면(칼선 화면) 그 판배열의 판 모두에 내려준다. 같은 판배열의 판들은 목형 하나.
- 칼선 확정 = 판배열 모두 확정 (목형은 없어도 된다). 판 하나를 확정하면 그 판배열이 확정되고,
  판배열이 모두 확정되면 칼선도 확정된다.
- 목형을 발주하면 그 판배열이 잠긴다. 고치려면 칼선 새 버전 (박스·판배열을 복사).
- 생산에 쓰인 판이 있는 판배열은 고칠 수 없다.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from app.core import audit, clock, numbering
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules
from app.domain.masterdata.models import (
    Asset,
    Customer,
    Dieline,
    DielineBox,
    DielineLine,
    DielineSet,
    Item,
    Layout,
    LayoutLine,
    LayoutTool,
)

# 판에 사본으로 두는 판배열 칸 (구성·조는 줄로 따로 맞춘다)
# 칼선 안 → 판으로 내려주는 칸. 시트 규격은 견적 안(영업)이 정해 판에 있다 (12/30 결정 4)
STRUCT = (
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
CONFIRMED_HOOKS: list[Callable[[Session, DielineSet], None]] = []


# ================================================================ 찾기


def get_set(db: Session, set_id: int) -> DielineSet:
    s = db.get(DielineSet, set_id)
    if s is None:
        raise NotFoundError("칼선을 찾을 수 없어요.")
    return s


def get(db: Session, dieline_id: int) -> Dieline:
    dl = db.get(Dieline, dieline_id)
    if dl is None:
        raise NotFoundError("칼선 안을 찾을 수 없어요.")
    return dl


def live(s: DielineSet) -> list[Dieline]:
    """칼선의 판배열 (뺀 것 빼고)."""
    return [dl for dl in s.dielines if dl.status != "stopped"]


def layouts_of(db: Session, dl: Dieline | None, *, live: bool = True) -> list[Layout]:
    """이 판배열의 판 (live = 중지 빼고)."""
    if dl is None or dl.id is None:
        return []
    stmt = select(Layout).where(Layout.dieline_id == dl.id)
    if live:
        stmt = stmt.where(Layout.status != "stopped")
    return list(db.scalars(stmt.order_by(Layout.id)).unique())


def set_layouts(db: Session, s: DielineSet, *, live: bool = True) -> list[Layout]:
    return [lay for dl in s.dielines for lay in layouts_of(db, dl, live=live)]


def of(db: Session, lay: Layout) -> Dieline:
    """판의 판배열 (없으면 판 구성으로 만든다)."""
    return ensure(db, lay)


_Older = aliased(DielineSet)


def search(
    db: Session,
    q: str | None = None,
    *,
    status: str | None = None,
    customer_id: int | None = None,
    limit: int = 300,
) -> list[DielineSet]:
    """칼선 대장: 고객·코드·이름·견적, 박스(제품)로 찾기.
    live(쓰는 칼선) = 중지 빼고 일련마다 최근 버전만, 그 밖의 상태·전체는 지난 버전도."""
    from app.domain.sales.models import Quote

    stmt = select(DielineSet).join(Customer, Customer.id == DielineSet.customer_id)
    if status == "live":
        newer = (
            select(DielineSet.id)
            .where(
                DielineSet.customer_id == _Older.customer_id,
                DielineSet.serial == _Older.serial,
                DielineSet.version > _Older.version,
            )
            .correlate(_Older)
            .exists()
        )
        older_ids = select(_Older.id).where(newer)
        stmt = stmt.where(DielineSet.status != "stopped", DielineSet.id.not_in(older_ids))
    elif status:
        stmt = stmt.where(DielineSet.status == status)
    if customer_id:
        stmt = stmt.where(DielineSet.customer_id == customer_id)
    if q and q.strip():
        like = f"%{q.strip()}%"
        boxes = (
            select(DielineBox.set_id)
            .join(Item, Item.id == DielineBox.item_id)
            .where(or_(Item.name.ilike(like), Item.code.ilike(like)))
        )
        quotes = select(Quote.id).where(Quote.code.ilike(like))
        stmt = stmt.where(
            or_(
                DielineSet.code.ilike(like),
                DielineSet.name.ilike(like),
                Customer.name.ilike(like),
                DielineSet.id.in_(boxes),
                DielineSet.quote_id.in_(quotes),
            )
        )
    return list(db.scalars(stmt.order_by(DielineSet.code.desc()).limit(limit)).unique())


def of_item(db: Session, item_id: int) -> list[DielineSet]:
    """이 박스(제품)가 들어간 칼선 (중지 빼고)."""
    ids = select(DielineBox.set_id).where(DielineBox.item_id == item_id)
    return list(
        db.scalars(
            select(DielineSet)
            .where(DielineSet.id.in_(ids), DielineSet.status != "stopped")
            .order_by(DielineSet.code)
        ).unique()
    )


def of_quote(db: Session, quote_id: int) -> DielineSet | None:
    """이 견적의 칼선 (중지 빼고 최근 버전)."""
    return db.scalars(
        select(DielineSet)
        .where(DielineSet.quote_id == quote_id, DielineSet.status != "stopped")
        .order_by(DielineSet.version.desc(), DielineSet.id.desc())
    ).first()


def _size(a: Any, b: Any) -> str:
    from app.domain.masterdata import service as md

    if a is None and b is None:
        return ""
    return "×".join(
        str(v) if isinstance(v, int) else md._mm_short(v) if v is not None else "?" for v in (a, b)
    )


def blank_text(dl: Dieline) -> str:
    return _size(dl.blank_length, dl.blank_width)


def sheet_text(dl: Dieline) -> str:
    return _size(dl.sheet_length, dl.sheet_width)


def lines_text(dl: Dieline) -> str:
    """「A 2조 + B 1조」."""
    return " + ".join(f"{ln.item.name} {ln.up}조" for ln in dl.lines)


def type_label(dl: Dieline) -> str:
    return "합판" if len(dl.lines) > 1 else "독판"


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


def _customer(db: Session, customer_id: int) -> Customer:
    cust = db.get(Customer, customer_id)
    if cust is None:
        raise BusinessError("고객사를 찾을 수 없어요.")
    return cust


def create(
    db: Session,
    customer_id: int,
    name: str,
    *,
    quote_id: int | None = None,
    item_ids: Iterable[int] = (),
    request_id: int | None = None,
    note: str | None = None,
) -> DielineSet:
    """칼선 의뢰에서 새 칼선 (작성): 고객·이름·박스. 판배열·칼사이즈·도면은 목형실이 넣는다."""
    cust = _customer(db, customer_id)
    name = (name or "").strip()
    if not name:
        raise BusinessError("칼선 이름을 넣어 주세요.")
    code, serial = _code(db, cust)
    s = DielineSet(
        code=code,
        name=name,
        customer_id=cust.id,
        quote_id=quote_id,
        serial=serial,
        version=1,
        status="draft",
        request_id=request_id,
        note=(note or "").strip() or None,
    )
    db.add(s)
    db.flush()
    for item_id in item_ids:
        _add_box(db, s, item_id)
    db.flush()
    audit.record(db, "create", "dieline_set", s.id, summary=f"{s.code} {s.name}")
    return s


def _add_box(db: Session, s: DielineSet, item_id: int) -> DielineBox:
    have = next((b for b in s.boxes if b.item_id == item_id), None)
    if have is not None:
        return have
    item = db.get(Item, item_id)
    if item is None:
        raise BusinessError("박스(제품)를 찾을 수 없어요.")
    if item.customer_id not in (None, s.customer_id):
        raise BusinessError(f"{item.code}은(는) 다른 고객의 제품이에요.")
    box = DielineBox(item_id=item.id, seq=max((b.seq for b in s.boxes), default=0) + 10)
    s.boxes.append(box)
    db.flush()
    return box


def _new_dieline(db: Session, s: DielineSet, name: str | None = None) -> Dieline:
    seq = max((dl.seq for dl in s.dielines), default=0) + 1
    dl = Dieline(
        set_id=s.id,
        seq=seq,
        code=f"{s.code}-{seq}",
        name=(name or "").strip() or f"안 {seq}",
        customer_id=s.customer_id,
        status="draft",
    )
    s.dielines.append(dl)
    db.flush()
    return dl


def add_dieline(db: Session, s: DielineSet, name: str | None = None) -> Dieline:
    """칼선 안 더하기 (목형실, 12/30): 의뢰를 보고 안을 여러 개 써 본 뒤 하나를 확정한다.
    새 안은 마지막 안의 구성 조를 복사한다(박스 하나면 독판 1조). 확정한 칼선은 새 버전에서."""
    if s.status == "stopped":
        raise BusinessError("중지된 칼선이에요.")
    if s.status == "confirmed":
        raise BusinessError("확정한 칼선이에요.", "고치려면 [새 버전]을 만들어 주세요.")
    if not s.boxes:
        raise BusinessError("칼선에 박스가 없어요.")
    last = next((d for d in reversed(live(s)) if d.lines), None)
    dl = _new_dieline(db, s, name)
    if last is not None:
        for ln in last.lines:
            dl.lines.append(DielineLine(item_id=ln.item_id, up=ln.up, seq=ln.seq))
        _recalc(dl)
    elif len(s.boxes) == 1:  # 박스 하나면 독판 1조로 시작
        dl.lines.append(DielineLine(item_id=s.boxes[0].item_id, up=1, seq=10))
        _recalc(dl)
    db.flush()
    audit.record(db, "update", "dieline_set", s.id, summary=f"{s.code} 칼선 안 {dl.name} 더함")
    return dl


def ensure(db: Session, lay: Layout) -> Dieline:
    """판에 판배열이 없으면 판 구성으로 칼선 + 판배열을 하나 만든다 (새 판, 예전 판)."""
    if lay.dieline_id is not None:
        dl = db.get(Dieline, lay.dieline_id)
        assert dl is not None
        return dl
    if lay.id is None:
        db.flush()
    cust = _customer(db, lay.customer_id)
    code, serial = _code(db, cust)
    confirmed = lay.status == "confirmed"
    s = DielineSet(
        code=code,
        name=lay.name,
        customer_id=lay.customer_id,
        quote_id=lay.quote_id,
        serial=serial,
        version=1,
        status="confirmed" if confirmed else "draft",
        confirmed_at=lay.confirmed_at,
        confirmed_by=lay.confirmed_by,
    )
    db.add(s)
    db.flush()
    for ln in lay.lines:
        _add_box(db, s, ln.item_id)
    dl = _new_dieline(db, s, lay.name)
    dl.status = s.status
    dl.confirmed_at, dl.confirmed_by = lay.confirmed_at, lay.confirmed_by
    for k in STRUCT:
        setattr(dl, k, getattr(lay, k))
    _copy_lines(lay.lines, dl)
    _recalc(dl)
    lay.dieline_id = dl.id
    md_link = next((lt for lt in _layout_tools(db, lay.id) if lt.kind == "MD"), None)
    if md_link is not None:
        dl.die_id = md_link.asset_id
    db.flush()
    return dl


# ================================================================ 판 ↔ 판배열 맞추기


def _recalc(dl: Dieline) -> None:
    dl.layout_type = "mixed" if len(dl.lines) > 1 else "single"
    dl.total_up = sum(ln.up for ln in dl.lines) or None


def _same_lines(a: Iterable[LayoutLine | DielineLine], b: Iterable[LayoutLine | DielineLine]):
    def key(ln: LayoutLine | DielineLine) -> tuple[Any, ...]:
        return (ln.item_id, ln.up, bool(ln.is_accessory))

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
            d.up, d.is_accessory = s.up, s.is_accessory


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
    """판에서 고친 구성·칼사이즈·판배열을 판배열로 올리고 같은 판배열의 다른 판에 내려준다.
    판에 새로 앉힌 제품은 칼선의 박스 줄에도 더한다."""
    dl = ensure(db, lay)
    if not _differs(dl, lay):
        return dl
    for k in STRUCT:
        setattr(dl, k, getattr(lay, k))
    _copy_lines(lay.lines, dl)
    _recalc(dl)
    for ln in lay.lines:
        _add_box(db, dl.set, ln.item_id)
    db.flush()
    push(db, dl, skip=lay.id)
    return dl


def push(db: Session, dl: Dieline, *, skip: int | None = None) -> None:
    """판배열의 구성·칼사이즈·판배열 파일·잠금을 그 판배열의 판 모두에 내려준다 (중지된 판 빼고).
    생산에 쓰인 판은 못 바꾼다."""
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
                        f"칼선 안 {dl.code}을(를) 함께 쓰는 판 {lay.code}이(가) 생산에 쓰여 "
                        "고칠 수 없어요.",
                        "칼선 새 버전을 만들어 고쳐 주세요.",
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
    """판의 목형 칸 = 판배열의 목형."""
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
    """판을 다른 판배열에 붙인다 (같은 고객). 판의 구성·칼사이즈·판배열이 판배열 것으로 바뀐다."""
    from app.domain.masterdata import service as md

    if dl.customer_id != lay.customer_id:
        raise BusinessError("같은 고객의 칼선 안만 고를 수 있어요.")
    if dl.status == "stopped":
        raise BusinessError(f"{dl.code}은(는) 뺀 칼선 안이에요.")
    if not dl.lines:
        raise BusinessError(f"{dl.code}에 앉힌 박스가 없어요.")
    if lay.dieline_id == dl.id:
        return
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
        summary=f"{lay.code} 칼선 안 {before or '없음'} → {dl.code}",
    )


# ================================================================ 고치기 (칼선 화면)


def editable(db: Session, dl: Dieline) -> None:
    """판배열을 고칠 수 있는지: 빼지 않았고, 잠금이 아니고, 생산에 쓰인 판이 없다."""
    from app.domain.masterdata import service as md

    if dl.status == "stopped" or dl.set.status == "stopped":
        raise BusinessError(
            "뺀 칼선 안·중지된 칼선은 고칠 수 없어요.", "새 버전을 만들어 고쳐 주세요."
        )
    if dl.locked_at is not None:
        why = f" ({dl.locked_reason})" if dl.locked_reason else ""
        raise BusinessError(
            f"목형을 발주해 잠긴 칼선 안이에요{why}.",
            "바꾸려면 칼선 새 버전을 만들어 주세요 (목형 수정·폐기 비용이 생겨요).",
        )
    for lay in layouts_of(db, dl):
        if md.plate_in_production(db, lay.id):
            raise BusinessError(
                f"생산에 쓰인 판 {lay.code}의 칼선 안이라 고칠 수 없어요.",
                "칼선 새 버전을 만들어 고쳐 주세요.",
            )


def _int(v: Any, label: str) -> int | None:
    t = str(v or "").strip().replace(",", "")
    if not t:
        return None
    if not t.isdigit() or int(t) <= 0:
        raise BusinessError(f"{label}은(는) 1 이상 숫자로 넣어 주세요.")
    return int(t)


def _mm(v: Any, label: str) -> Any:
    from app.domain.masterdata import service as md

    return md.mm(v, label) if str(v or "").strip() else None


def update_dieline(db: Session, dl: Dieline, values: dict[str, Any]) -> None:
    """판배열 한 번에 고치기 (칼선 화면 [저장]): 이름·기준 자재·비고는 늘, 조·시트·칼사이즈는
    고칠 수 있을 때만. ups = {item_id: 조} (비우면 이 판배열에 안 앉힘).
    칼사이즈를 바꾸면 칼사이즈 확정이 풀린다 (칼선 확정 때 다시). 판에도 내려준다."""
    changed: list[str] = []
    if "name" in values:
        name = str(values.get("name") or "").strip()
        if not name:
            raise BusinessError("칼선 안 이름을 넣어 주세요.")
        if name != dl.name:
            dl.name = name
            changed.append(f"이름 {name}")
    for k, label in (("material", "기준 자재"), ("note", "비고")):
        if k in values:
            v = str(values.get(k) or "").strip() or None
            if v != getattr(dl, k):
                setattr(dl, k, v)
                changed.append(label)

    struct: dict[str, Any] = {}
    if "blank_length" in values:
        struct["blank_length"] = _mm(values.get("blank_length"), "칼사이즈 장")
        struct["blank_width"] = _mm(values.get("blank_width"), "칼사이즈 폭")
    if "sheet_length" in values:
        struct["sheet_length"] = _int(values.get("sheet_length"), "시트 장")
        struct["sheet_width"] = _int(values.get("sheet_width"), "시트 폭")
    ups: dict[int, int] | None = None
    if "ups" in values:
        boxes = {b.item_id for b in dl.set.boxes}
        ups = {}
        for item_id, v in dict(values["ups"]).items():
            up = _int(v, "조")
            if up is not None:
                if int(item_id) not in boxes:
                    raise BusinessError("이 칼선의 박스만 앉힐 수 있어요.")
                ups[int(item_id)] = up
    new_struct = {k: v for k, v in struct.items() if getattr(dl, k) != v}
    new_lines = ups is not None and ups != {ln.item_id: ln.up for ln in dl.lines}
    if new_struct or new_lines:
        editable(db, dl)
        if "blank_length" in new_struct or "blank_width" in new_struct:
            dl.blank_confirmed_at = dl.blank_confirmed_by = None
            changed.append(
                f"칼사이즈 {_size(struct['blank_length'], struct['blank_width']) or '없음'}"
            )
        if "sheet_length" in new_struct or "sheet_width" in new_struct:
            changed.append(f"시트 {_size(struct['sheet_length'], struct['sheet_width']) or '없음'}")
        for k, v in new_struct.items():
            setattr(dl, k, v)
        if new_lines:
            assert ups is not None
            if not ups and layouts_of(db, dl):
                raise BusinessError("판이 쓰는 칼선 안에는 박스가 하나 이상 있어야 해요.")
            seq = {b.item_id: b.seq for b in dl.set.boxes}
            part = {ln.item_id: bool(ln.is_accessory) for ln in dl.lines}
            _copy_lines(
                [
                    DielineLine(
                        item_id=i, up=u, seq=seq.get(i, 10), is_accessory=part.get(i, False)
                    )
                    for i, u in ups.items()
                ],
                dl,
            )
            _recalc(dl)
            db.flush()
            for ln in dl.lines:
                if ln.item is None:
                    db.refresh(ln, ["item"])
            changed.append(f"구성 {lines_text(dl) or '없음'}")
        db.flush()
        push(db, dl)
    if changed:
        _edited(db, dl, ", ".join(changed))


def update_header(db: Session, s: DielineSet, name: str | None, note: str | None) -> None:
    """칼선 이름·비고는 잠겨도 고칠 수 있다."""
    name = (name or "").strip()
    if not name:
        raise BusinessError("칼선 이름을 넣어 주세요.")
    if (name, (note or "").strip() or None) == (s.name, s.note):
        return
    s.name, s.note = name, (note or "").strip() or None
    db.flush()
    audit.record(db, "update", "dieline_set", s.id, summary=f"{s.code} {s.name}")


def _edited(db: Session, dl: Dieline, what: str) -> None:
    db.flush()
    audit.record(db, "update", "dieline", dl.id, summary=f"{dl.code} {what}")


def stop_dieline(db: Session, dl: Dieline) -> None:
    """칼선 안 빼기 (지우지 않는다): 판·목형이 없을 때만."""
    if layouts_of(db, dl):
        raise BusinessError(f"판이 {dl.code}을(를) 써요.", "판을 다른 칼선 안으로 바꾼 뒤 빼요.")
    if die(db, dl) is not None or dl.locked_at is not None:
        raise BusinessError(f"{dl.code}에는 목형이 있어요.")
    dl.status = "stopped"
    db.flush()
    audit.record(db, "stop", "dieline", dl.id, summary=f"{dl.code} {dl.name} 뺌")
    _refresh_set(db, dl.set)


# ================================================================ 확정 · 잠금 · 버전


def missing(dl: Dieline) -> list[str]:
    """칼선 안 확정 전 빠진 것 (12/30): 구성 조 · 칼사이즈. 시트 규격은 견적 안(영업)에 있다."""
    out = []
    if not dl.lines:
        out.append("구성 조")
    if not (dl.blank_length and dl.blank_width):
        out.append("칼사이즈")
    return out


def option_missing(dl: Dieline) -> list[str]:
    """목형실이 [이 안으로 확정]하기 전 빠진 것: 구성 조 · 칼사이즈 · 파일 하나 (12/30)."""
    return missing(dl) + ([] if dl.file_id else ["파일"])


def set_missing(s: DielineSet) -> list[str]:
    """칼선에 안이 없으면 ["칼선 안"]."""
    return [] if live(s) else ["칼선 안"]


def confirm(db: Session, dl: Dieline) -> None:
    """판배열 확정 (판 확정에서): 박스·조·시트·칼사이즈. 그 판배열의 작성 중인 판도 함께 확정.
    칼선의 판배열이 모두 확정되면 칼선도 확정된다."""
    from app.domain.masterdata import service as md

    if dl.status != "draft":
        raise BusinessError("작성 중인 칼선 안만 확정할 수 있어요.")
    if miss := missing(dl):
        raise BusinessError(f"{dl.name}: {'·'.join(miss)}을(를) 넣은 뒤 확정해 주세요.")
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
        summary=f"{dl.code} {lines_text(dl)} 시트 {sheet_text(dl)} 칼사이즈 {blank_text(dl)}",
    )
    for lay in layouts_of(db, dl):
        if lay.status == "draft":
            md.confirm_layout(db, lay, from_dieline=True)
        for ln in lay.lines:
            md._spec_confirmed(db, ln.item)
    _refresh_set(db, dl.set)


def confirm_set(db: Session, s: DielineSet, dl: Dieline | None = None) -> None:
    """칼선 확정 (목형실, 12/30): 칼선 안 여럿 중 하나(dl)를 골라 확정한다. 확정 안 = 목형 기준.
    고르지 않은 작성 중인 안은 뺀다(지우지 않음). 안이 하나뿐이면 dl을 비워도 그 안.
    확정 안에는 구성 조 · 칼사이즈 · 파일 하나가 있어야 한다. 목형은 없어도 된다."""
    if s.status != "draft":
        raise BusinessError("작성 중인 칼선만 확정할 수 있어요.")
    drafts = [d for d in live(s) if d.status == "draft"]
    if dl is None:
        if len(drafts) != 1:
            raise BusinessError("확정할 칼선 안을 골라 주세요.")
        dl = drafts[0]
    if dl.set_id != s.id or dl.status != "draft":
        raise BusinessError("이 칼선의 작성 중인 안만 확정할 수 있어요.")
    if miss := option_missing(dl):
        raise BusinessError(f"{dl.name}: {'·'.join(miss)}을(를) 넣은 뒤 확정해 주세요.")
    for other in drafts:
        if other is not dl:
            stop_dieline(db, other)
    confirm(db, dl)
    _refresh_set(db, s)


def _refresh_set(db: Session, s: DielineSet) -> None:
    """판배열이 모두 확정이면 칼선 확정."""
    dls = live(s)
    if s.status == "draft" and dls and all(dl.status == "confirmed" for dl in dls):
        s.status = "confirmed"
        s.confirmed_at, s.confirmed_by = clock.now(), current_actor().user_id
        db.flush()
        audit.record(db, "confirm", "dieline_set", s.id, summary=f"{s.code} 칼선 안 {len(dls)}개")
        for hook in CONFIRMED_HOOKS:
            hook(db, s)


def lock(db: Session, dl: Dieline, reason: str) -> None:
    """목형 발주 → 판배열 잠금 (그 판배열의 판도)."""
    if dl.status != "confirmed":
        raise BusinessError("확정한 칼선 안에서 목형을 발주해요.", "칼선을 먼저 확정해 주세요.")
    if dl.locked_at is None:
        dl.locked_at, dl.locked_reason = clock.now(), reason
        db.flush()
        push(db, dl)
        audit.record(db, "lock", "dieline", dl.id, summary=f"{dl.code} {reason}")


def stop(db: Session, s: DielineSet) -> None:
    for lay in set_layouts(db, s):
        raise BusinessError(
            f"판 {lay.code}이(가) 이 칼선을 써요.",
            "판을 중지하거나 다른 칼선 안으로 바꾼 뒤 중지해요.",
        )
    s.status = "stopped"
    audit.record(db, "stop", "dieline_set", s.id, summary=s.code)


def new_version(
    db: Session, s: DielineSet, *, move: Iterable[Layout] = (), check: bool = True
) -> tuple[DielineSet, dict[int, Dieline]]:
    """칼선 새 버전 (같은 일련, 버전 +1, 작성): 박스·판배열·목형 연결·파일을 복사한다.
    move = 새 버전으로 옮길 판 (판 새 버전). 돌려주는 것: 새 칼선, 앞 판배열 id → 새 판배열.
    칼선 화면에서는(check) 확정한 칼선의 가장 최근 버전일 때만 (작성 중이면 그대로 고친다).
    판 새 버전은 검사 없이 판이 쓰던 칼선에서 만든다."""
    cust = _customer(db, s.customer_id)
    if check and s.status != "confirmed":
        raise BusinessError(
            "확정한 칼선만 새 버전을 만들어요.", "작성 중인 칼선은 그대로 고쳐 주세요."
        )
    latest = db.scalar(
        select(func.max(DielineSet.version)).where(
            DielineSet.customer_id == s.customer_id, DielineSet.serial == s.serial
        )
    )
    if check and latest is not None and latest > s.version:
        newer = db.scalar(
            select(DielineSet).where(
                DielineSet.customer_id == s.customer_id,
                DielineSet.serial == s.serial,
                DielineSet.version == latest,
            )
        )
        raise BusinessError(f"이미 새 버전 {newer.code if newer else ''}이(가) 있어요.")
    code, _ = _code(db, cust, s.serial, (latest or 0) + 1)
    new = DielineSet(
        code=code,
        name=s.name,
        customer_id=s.customer_id,
        quote_id=s.quote_id,
        serial=s.serial,
        version=(latest or 0) + 1,
        status="draft",
        request_id=s.request_id,
        note=s.note,
    )
    db.add(new)
    db.flush()
    box_map: dict[int, int] = {}
    for b in s.boxes:
        nb = DielineBox(item_id=b.item_id, seq=b.seq, note=b.note)
        new.boxes.append(nb)
        db.flush()
        box_map[b.id] = nb.id
    dl_map: dict[int, Dieline] = {}
    for dl in live(s):
        nd = Dieline(
            set_id=new.id,
            seq=dl.seq,
            code=f"{new.code}-{dl.seq}",
            name=dl.name,
            customer_id=dl.customer_id,
            material=dl.material,
            sheet_length=dl.sheet_length,
            sheet_width=dl.sheet_width,
            blank_length=dl.blank_length,
            blank_width=dl.blank_width,
            file_id=dl.file_id,
            die_id=dl.die_id,
            status="draft",
            note=dl.note,
        )
        nd.lines = [
            DielineLine(item_id=ln.item_id, up=ln.up, seq=ln.seq, is_accessory=ln.is_accessory)
            for ln in dl.lines
        ]
        _recalc(nd)
        new.dielines.append(nd)  # db.add 먼저 하면 목록을 읽을 때 한 번 더 들어간다
        db.flush()
        dl_map[dl.id] = nd
    for lay in move:
        if lay.dieline_id in dl_map:
            lay.dieline_id = dl_map[lay.dieline_id].id
    db.flush()
    _copy_files(db, s, new, box_map, {k: v.id for k, v in dl_map.items()})
    audit.record(db, "new_version", "dieline_set", new.id, summary=f"{s.code} → {new.code}")
    return new, dl_map


def _copy_files(
    db: Session,
    src: DielineSet,
    dst: DielineSet,
    box_map: dict[int, int],
    dl_map: dict[int, int],
) -> None:
    """지금 목형 파일을 새 버전에도 붙인다 (같은 파일을 가리키는 줄)."""
    from app.domain.sales.models import DesignFile

    for f in db.scalars(
        select(DesignFile).where(
            DesignFile.dieline_set_id == src.id, DesignFile.replaced_at.is_(None)
        )
    ):
        if f.dieline_id is not None and f.dieline_id not in dl_map:
            continue  # 뺀 판배열의 파일
        db.add(
            DesignFile(
                kind=f.kind,
                dieline_set_id=dst.id,
                dieline_id=dl_map.get(f.dieline_id) if f.dieline_id else None,
                dieline_box_id=box_map.get(f.dieline_box_id) if f.dieline_box_id else None,
                layout_id=f.layout_id,
                request_id=f.request_id,
                file_id=f.file_id,
                note=f.note,
            )
        )
    db.flush()


# ================================================================ 목형


def link_die(db: Session, dl: Dieline, asset: Asset | None) -> None:
    """판배열에 목형을 연결한다 (기존 목형·입고한 목형). None이면 연결을 푼다.
    그 판배열의 판 모두 목형 칸이 같아진다."""
    if asset is not None:
        if asset.kind != "MD":
            raise BusinessError("목형만 칼선 안에 연결해요.")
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
    """목형 의뢰 (목형 작업 「의뢰」). 발주서 전환 때 저절로 (3단계), 그 전에는 버튼으로."""
    if dl.status != "confirmed":
        raise BusinessError("확정한 칼선 안에서 목형을 의뢰해요.")
    if die(db, dl) is not None:
        raise BusinessError(f"{dl.code}에는 이미 목형이 있어요.")
    if dl.die_requested_at is None:
        dl.die_requested_at, dl.die_requested_by = clock.now(), current_actor().user_id
        db.flush()
        audit.record(db, "die_request", "dieline", dl.id, summary=f"{dl.code} 목형 의뢰")


@dataclass(frozen=True)
class Brief:
    """판·품목 화면에 보이는 판배열 한 줄."""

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
