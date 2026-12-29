"""목형 파일 (12/25 목형 메뉴 정리): 목형실이 판에 올리는 파일.

- 고객 도면(고객이 준 칼선·도면, 있을 때만) · 판배열 파일(합판 도면) · 칼선 도면(CAD) · 기타.
- 모두 칼선(dieline_set)에 붙는다 (12/29). 합판 도면은 판배열(dieline_id)에, 칼선 도면은 박스 줄
  (dieline_box_id, 박스마다)이나 판배열에. 칼선 의뢰에서 올리면 그 의뢰(request_id)도 남긴다.
- 판배열 파일은 판배열마다, 칼선 도면은 박스·판배열마다 지금 파일 하나: 새로 올리면 앞 파일은
  지난 파일이 된다. 지금 판배열 파일은 dieline.file_id → 그 판배열 판의 layout.file_id에도 둔다
  (생산·외주처 포털).
- 지우지 않는다. 필요 없으면 「지난 파일로」 돌린다.
- 같은 design_file 테이블을 쓰고 크기 한도도 디자인 파일과 같은 운영 설정이다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, BinaryIO

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock, files
from app.core.errors import BusinessError, NotFoundError
from app.core.files import FileObject
from app.domain.masterdata.models import Customer, Dieline, DielineBox, DielineSet, Layout
from app.domain.sales import design_files as dfiles
from app.domain.sales.models import DesignFile, DesignRequest

KIND = {
    "layout": "판배열 파일",
    "cutline": "칼선 도면",
    "die_customer": "고객 도면",
    "die_etc": "기타",
}
SINGLE = ("layout", "cutline")  # 판배열·박스마다 지금 파일 하나


def store(db: Session, data: BinaryIO, name: str, content_type: str | None = None) -> FileObject:
    """목형 파일 저장: 디자인 파일과 같은 크기 한도 (운영 설정)."""
    return files.store(db, data, name, "die", content_type, max_bytes=dfiles.max_bytes(db))


def get(db: Session, file_row_id: int) -> DesignFile:
    f = db.get(DesignFile, file_row_id)
    if f is None or f.kind not in KIND:
        raise NotFoundError("목형 파일을 찾을 수 없어요.")
    return f


def _dl(db: Session, layout_id: int | None) -> Dieline | None:
    lay = db.get(Layout, layout_id) if layout_id else None
    return lay.dieline if lay is not None else None


def _query(kind: str | None, with_old: bool) -> Any:
    stmt = select(DesignFile).where(DesignFile.kind.in_(tuple(KIND)))
    if kind is not None:
        stmt = stmt.where(DesignFile.kind == kind)
    if not with_old:
        stmt = stmt.where(DesignFile.replaced_at.is_(None))
    return stmt


def _sorted(rows: list[DesignFile]) -> list[DesignFile]:
    order = list(KIND)
    return sorted(rows, key=lambda f: order.index(f.kind))


def current(
    db: Session, layout_id: int | None, *, kind: str | None = None, with_old: bool = False
) -> list[DesignFile]:
    """그 판의 목형 파일: 판배열 파일 + 칼선 공통 파일(박스 칼선 도면·고객 도면·기타)."""
    dl = _dl(db, layout_id)
    return for_dieline(db, dl, kind=kind, with_old=with_old) if dl is not None else []


def for_dieline(
    db: Session, dl: Dieline, *, kind: str | None = None, with_old: bool = False
) -> list[DesignFile]:
    """판배열에 쓰는 목형 파일: 이 판배열 것 + 칼선 공통(판배열 지정 없는 것)."""
    stmt = _query(kind, with_old).where(
        DesignFile.dieline_set_id == dl.set_id,
        or_(DesignFile.dieline_id.is_(None), DesignFile.dieline_id == dl.id),
    )
    return _sorted(list(db.scalars(stmt.order_by(DesignFile.id.desc()))))


def of_dieline(
    db: Session, dieline_id: int | None, *, kind: str | None = None, with_old: bool = False
) -> list[DesignFile]:
    """판배열 자기 파일 (합판 도면·판배열 칼선 도면)."""
    if dieline_id is None:
        return []
    stmt = _query(kind, with_old).where(DesignFile.dieline_id == dieline_id)
    return _sorted(list(db.scalars(stmt.order_by(DesignFile.id.desc()))))


def of_set(
    db: Session, set_id: int | None, *, kind: str | None = None, with_old: bool = False
) -> list[DesignFile]:
    """칼선의 목형 파일 모두."""
    if set_id is None:
        return []
    stmt = _query(kind, with_old).where(DesignFile.dieline_set_id == set_id)
    return _sorted(list(db.scalars(stmt.order_by(DesignFile.id.desc()))))


def current_by_layout(db: Session, layout_ids: list[int]) -> dict[int, list[DesignFile]]:
    """판마다 (그 판 판배열·칼선의) 지금 목형 파일."""
    out: dict[int, list[DesignFile]] = {}
    for lid in layout_ids:
        if files_ := current(db, lid):
            out[lid] = files_
    return out


def cutline_choices(db: Session, dieline_id: int | None) -> list[DesignFile]:
    """목형 발주에 연결할 도면 (선택): 그 판배열의 지금 합판 도면·칼선 도면 (박스 것 포함)."""
    dl = db.get(Dieline, dieline_id) if dieline_id else None
    if dl is None:
        return []
    return [f for f in for_dieline(db, dl) if f.kind in ("layout", "cutline")]


def add(
    db: Session,
    target: Layout | Dieline | DielineSet,
    kind: str,
    obj: FileObject,
    note: str | None = None,
    *,
    request_id: int | None = None,
    box_id: int | None = None,
) -> DesignFile:
    """칼선에 목형 파일을 붙인다. 판에서 올리면 그 판의 판배열에. 판배열 파일(합판 도면)은
    판배열에만(그 판배열의 판 모두에 내려준다), 칼선 도면은 박스 줄(box_id)이나 판배열에."""
    from app.domain.masterdata import dielines

    if kind not in KIND:
        raise BusinessError(f"칼선에 올릴 수 없는 종류예요: {kind}")
    lay = target if isinstance(target, Layout) else None
    dl: Dieline | None = None
    if lay is not None:
        dl = dielines.ensure(db, lay)
    elif isinstance(target, Dieline):
        dl = target
    s = dl.set if dl is not None else target
    assert isinstance(s, DielineSet)
    box = db.get(DielineBox, box_id) if box_id else None
    if box is not None and box.set_id != s.id:
        raise BusinessError("이 칼선의 박스가 아니에요.")
    if s.status == "stopped" or (lay is not None and lay.status == "stopped"):
        raise BusinessError("사용 중지된 칼선이에요.")
    if kind == "layout" and dl is None:
        raise BusinessError("판배열 파일(합판 도면)은 판배열에 올려요.")
    if kind not in ("layout", "cutline"):
        box = None
    if box is not None:
        dl = None  # 박스 칼선 도면은 칼선 공통
    replaced = []
    if kind in SINGLE:
        olds = of_dieline(db, dl.id, kind=kind) if dl is not None else []
        if box is not None:
            olds = [f for f in of_set(db, s.id, kind=kind) if f.dieline_box_id == box.id]
        for old in olds:
            old.replaced_at = clock.now()
            replaced.append(old)
    f = DesignFile(
        kind=kind,
        layout_id=lay.id if lay is not None else None,
        dieline_set_id=s.id,
        dieline_id=dl.id if dl is not None and kind in ("layout", "cutline") else None,
        dieline_box_id=box.id if box is not None else None,
        request_id=request_id,
        file_id=obj.id,
        note=(note or "").strip() or None,
    )
    db.add(f)
    if kind == "layout" and dl is not None:
        dl.file_id = obj.id  # 생산·외주처가 받는 지금 판배열 파일 (판배열의 판 모두)
        db.flush()
        dielines.push(db, dl)
    db.flush()
    where = f" {box.item.name}" if box is not None else f" {dl.name}" if dl is not None else ""
    audit.record(
        db,
        "file_add",
        "dieline_set",
        s.id,
        summary=f"{s.code}{where} {KIND[kind]} {obj.original_name}"
        + (" (바꿈)" if replaced else ""),
    )
    return f


def retire(db: Session, f: DesignFile) -> None:
    """지난 파일로 돌린다 (지우지 않는다). 지금 판배열 파일이면 판에서도 뺀다."""
    if f.replaced_at is not None:
        return
    from app.domain.masterdata import dielines

    f.replaced_at = clock.now()
    dl = db.get(Dieline, f.dieline_id) if f.dieline_id else None
    if dl is not None and f.kind == "layout" and dl.file_id == f.file_id:
        dl.file_id = None
        db.flush()
        dielines.push(db, dl)
    db.flush()
    audit.record(
        db,
        "file_retire",
        "design_file",
        f.id,
        summary=f"{KIND[f.kind]} {f.file.original_name} 지난 파일로",
    )


# ================================================================ 디자인 › 목형 파일 목록


@dataclass
class DieFileRow:
    row: DesignFile
    dieline_set: DielineSet
    dieline: Dieline | None  # 판배열 파일이면
    request: DesignRequest | None
    customer: Customer | None

    @property
    def kind_label(self) -> str:
        return KIND[self.row.kind]

    @property
    def file(self) -> FileObject:
        return self.row.file

    @property
    def current(self) -> bool:
        return self.row.replaced_at is None

    @property
    def at(self) -> datetime:
        return self.row.created_at


def rows(
    db: Session,
    *,
    q: str | None = None,
    kind: str | None = None,
    with_old: bool = False,
    set_id: int | None = None,
    limit: int = 300,
) -> list[DieFileRow]:
    stmt = (
        select(DesignFile, DielineSet)
        .join(DielineSet, DielineSet.id == DesignFile.dieline_set_id)
        .join(FileObject, FileObject.id == DesignFile.file_id)
        .outerjoin(Customer, Customer.id == DielineSet.customer_id)
        .outerjoin(DesignRequest, DesignRequest.id == DesignFile.request_id)
        .where(DesignFile.kind.in_(tuple(KIND)))
    )
    if kind in KIND:
        stmt = stmt.where(DesignFile.kind == kind)
    if set_id is not None:
        stmt = stmt.where(DesignFile.dieline_set_id == set_id)
    if not with_old:
        stmt = stmt.where(DesignFile.replaced_at.is_(None))
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                FileObject.original_name.ilike(like),
                DielineSet.code.ilike(like),
                DielineSet.name.ilike(like),
                Customer.name.ilike(like),
                DesignRequest.code.ilike(like),
                DesignFile.note.ilike(like),
            )
        )
    out = []
    for f, ds in db.execute(stmt.order_by(DesignFile.id.desc()).limit(limit)).all():
        req = db.get(DesignRequest, f.request_id) if f.request_id else None
        dl = db.get(Dieline, f.dieline_id) if f.dieline_id else None
        out.append(DieFileRow(f, ds, dl, req, ds.customer))
    return out
