"""목형 파일 (12/25 목형 메뉴 정리): 목형실이 판에 올리는 파일.

- 고객 도면(고객이 준 칼선·도면, 있을 때만) · 판배열 파일 · 칼선 도면(CAD, 목형 발주용) · 기타.
- 모두 칼선에 붙는다 (12/29). 칼선 의뢰에서 올리면 그 의뢰(request_id)도 남긴다 (어디서 왔는지).
- 판배열 파일·칼선 도면은 칼선마다 지금 파일 하나: 새로 올리면 앞 파일은 지난 파일이 된다.
  지금 판배열 파일은 dieline.file_id → 그 칼선 판의 layout.file_id에도 둔다 (생산·외주처 포털).
- 지우지 않는다. 필요 없으면 「지난 파일로」 돌린다.
- 같은 design_file 테이블을 쓰고 크기 한도도 디자인 파일과 같은 운영 설정이다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock, files
from app.core.errors import BusinessError, NotFoundError
from app.core.files import FileObject
from app.domain.masterdata.models import Customer, Dieline, Layout
from app.domain.sales import design_files as dfiles
from app.domain.sales.models import DesignFile, DesignRequest

KIND = {
    "layout": "판배열 파일",
    "cutline": "칼선 도면",
    "die_customer": "고객 도면",
    "die_etc": "기타",
}
SINGLE = ("layout", "cutline")  # 판마다 지금 파일 하나


def store(db: Session, data: BinaryIO, name: str, content_type: str | None = None) -> FileObject:
    """목형 파일 저장: 디자인 파일과 같은 크기 한도 (운영 설정)."""
    return files.store(db, data, name, "die", content_type, max_bytes=dfiles.max_bytes(db))


def get(db: Session, file_row_id: int) -> DesignFile:
    f = db.get(DesignFile, file_row_id)
    if f is None or f.kind not in KIND:
        raise NotFoundError("목형 파일을 찾을 수 없어요.")
    return f


def _dl_id(db: Session, layout_id: int | None) -> int | None:
    lay = db.get(Layout, layout_id) if layout_id else None
    return lay.dieline_id if lay is not None else None


def current(
    db: Session, layout_id: int | None, *, kind: str | None = None, with_old: bool = False
) -> list[DesignFile]:
    """그 판의 칼선 목형 파일."""
    return of_dieline(db, _dl_id(db, layout_id), kind=kind, with_old=with_old)


def of_dieline(
    db: Session, dieline_id: int | None, *, kind: str | None = None, with_old: bool = False
) -> list[DesignFile]:
    """칼선의 목형 파일 (12/29: 목형 파일은 칼선에 붙는다)."""
    if dieline_id is None:
        return []
    stmt = select(DesignFile).where(
        DesignFile.dieline_id == dieline_id, DesignFile.kind.in_(tuple(KIND))
    )
    if kind is not None:
        stmt = stmt.where(DesignFile.kind == kind)
    if not with_old:
        stmt = stmt.where(DesignFile.replaced_at.is_(None))
    rows = list(db.scalars(stmt.order_by(DesignFile.id.desc())))
    order = list(KIND)
    return sorted(rows, key=lambda f: order.index(f.kind))


def current_by_layout(db: Session, layout_ids: list[int]) -> dict[int, list[DesignFile]]:
    """판마다 (그 판 칼선의) 지금 목형 파일."""
    out: dict[int, list[DesignFile]] = {}
    if not layout_ids:
        return out
    by_dl: dict[int, list[int]] = {}
    for lid, dl_id in db.execute(
        select(Layout.id, Layout.dieline_id).where(Layout.id.in_(layout_ids))
    ).all():
        if dl_id is not None:
            by_dl.setdefault(dl_id, []).append(lid)
    if not by_dl:
        return out
    for f in db.scalars(
        select(DesignFile)
        .where(
            DesignFile.dieline_id.in_(list(by_dl)),
            DesignFile.kind.in_(tuple(KIND)),
            DesignFile.replaced_at.is_(None),
        )
        .order_by(DesignFile.id.desc())
    ):
        assert f.dieline_id is not None
        for lid in by_dl[f.dieline_id]:
            out.setdefault(lid, []).append(f)
    return out


def cutline_choices(db: Session, dieline_id: int | None) -> list[DesignFile]:
    """목형 발주에 연결할 칼선 도면 (선택): 그 칼선의 지금 칼선 도면."""
    return of_dieline(db, dieline_id, kind="cutline") if dieline_id else []


def add(
    db: Session,
    target: Layout | Dieline,
    kind: str,
    obj: FileObject,
    note: str | None = None,
    *,
    request_id: int | None = None,
) -> DesignFile:
    """칼선에 목형 파일을 붙인다 (판에서 올려도 그 판의 칼선에). 판배열 파일은 칼선의 판 모두에."""
    from app.domain.masterdata import dielines

    if kind not in KIND:
        raise BusinessError(f"칼선에 올릴 수 없는 종류예요: {kind}")
    lay = target if isinstance(target, Layout) else None
    dl = dielines.ensure(db, lay) if lay is not None else target
    assert isinstance(dl, Dieline)
    if dl.status == "stopped" or (lay is not None and lay.status == "stopped"):
        raise BusinessError("사용 중지된 칼선이에요.")
    replaced = []
    if kind in SINGLE:
        for old in of_dieline(db, dl.id, kind=kind):
            old.replaced_at = clock.now()
            replaced.append(old)
    f = DesignFile(
        kind=kind,
        layout_id=lay.id if lay is not None else None,
        dieline_id=dl.id,
        request_id=request_id,
        file_id=obj.id,
        note=(note or "").strip() or None,
    )
    db.add(f)
    if kind == "layout":
        dl.file_id = obj.id  # 생산·외주처가 받는 지금 판배열 파일 (칼선의 판 모두)
        db.flush()
        dielines.push(db, dl)
    db.flush()
    audit.record(
        db,
        "file_add",
        "dieline",
        dl.id,
        summary=f"{dl.code} {KIND[kind]} {obj.original_name}" + (" (바꿈)" if replaced else ""),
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
    dieline: Dieline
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
    dieline_id: int | None = None,
    limit: int = 300,
) -> list[DieFileRow]:
    stmt = (
        select(DesignFile, Dieline)
        .join(Dieline, Dieline.id == DesignFile.dieline_id)
        .join(FileObject, FileObject.id == DesignFile.file_id)
        .outerjoin(Customer, Customer.id == Dieline.customer_id)
        .outerjoin(DesignRequest, DesignRequest.id == DesignFile.request_id)
        .where(DesignFile.kind.in_(tuple(KIND)))
    )
    if kind in KIND:
        stmt = stmt.where(DesignFile.kind == kind)
    if dieline_id is not None:
        stmt = stmt.where(DesignFile.dieline_id == dieline_id)
    if not with_old:
        stmt = stmt.where(DesignFile.replaced_at.is_(None))
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                FileObject.original_name.ilike(like),
                Dieline.code.ilike(like),
                Dieline.name.ilike(like),
                Customer.name.ilike(like),
                DesignRequest.code.ilike(like),
                DesignFile.note.ilike(like),
            )
        )
    out = []
    for f, dl in db.execute(stmt.order_by(DesignFile.id.desc()).limit(limit)).all():
        req = db.get(DesignRequest, f.request_id) if f.request_id else None
        out.append(DieFileRow(f, dl, req, dl.customer))
    return out
