"""디자인 파일 (12/25 디자인 메뉴 정리).

- 고객 파일: 영업이 디자인 의뢰를 쓸 때(작성·보완 요청) 의뢰에 첨부한다.
- 디자인 파일(원본)·후가공 금형 파일(박·형압·수지판 제작용)·기타: 디자인실이 디자인 작업에 올린다.
- 고객·제품에는 붙이지 않는다. 찾을 때 의뢰·디자인을 거쳐 고객·제품을 보여 줄 뿐이다.
- 다시 올려도 지우지 않는다. 디자인 파일은 버전마다 지금 파일 하나(새로 올리면 앞 파일이 지난
  파일), 나머지 종류는 여러 개를 두고 필요 없으면 「지난 파일로」 돌린다.
- 시안·컨펌본은 지금처럼 디자인 작업(design_proof, design.confirmed_file_id)에 두고 목록에만 함께
  보인다. 확정한 디자인 버전의 컨펌본은 바꿀 수 없다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock, files, setting
from app.core.errors import BusinessError, NotFoundError
from app.core.files import FileObject
from app.domain.masterdata.models import Customer, Item
from app.domain.sales import rules
from app.domain.sales.models import (
    Design,
    DesignFile,
    DesignProof,
    DesignRequest,
    DesignRequestItem,
)

KIND = {
    "customer": "고객 파일",
    "design": "디자인 파일",
    "tooling": "후가공 금형 파일",
    "etc": "기타",
}
DESIGN_KINDS = ("design", "tooling", "etc")  # 디자인 작업에 올리는 종류
# 목록에만 보이는 종류 (디자인 작업에 있는 파일)
SHOWN_KIND = KIND | {"proof": "시안", "confirmed": "컨펌본"}
SINGLE = ("design",)  # 버전마다 지금 파일 하나


def max_bytes(db: Session) -> int:
    return setting.get(db, setting.DESIGN_FILE_MAX_MB) * 1024 * 1024


def store(db: Session, data: BinaryIO, name: str, content_type: str | None = None) -> FileObject:
    """디자인 파일 저장: 운영 설정 한도(MB)를 넘으면 막는다."""
    return files.store(db, data, name, "design", content_type, max_bytes=max_bytes(db))


def request_of(db: Session, d: Design) -> DesignRequest | None:
    if d.request_item_id is None:
        return None
    ri = db.get(DesignRequestItem, d.request_item_id)
    return db.get(DesignRequest, ri.request_id) if ri else None


def _check_request(req: DesignRequest) -> None:
    if req.kind != "design":
        raise BusinessError("고객 파일은 디자인 의뢰에 첨부해요.")
    if req.status not in rules.REQUEST_EDITABLE:
        raise BusinessError(
            "고객 파일은 의뢰를 쓸 때(작성·보완 요청) 첨부해요.",
            "의뢰한 뒤에 받은 파일은 디자인실이 디자인 작업에 기타로 올려요.",
        )


def _check_design(d: Design) -> None:
    if d.status == "stopped":
        raise BusinessError("중지된 디자인 버전이에요.")


def add_customer_file(
    db: Session, req: DesignRequest, obj: FileObject, note: str | None = None
) -> DesignFile:
    _check_request(req)
    f = DesignFile(kind="customer", request_id=req.id, file_id=obj.id, note=_note(note))
    db.add(f)
    db.flush()
    audit.record(
        db,
        "file_add",
        "design_request",
        req.id,
        summary=f"{req.code} 고객 파일 {obj.original_name}",
    )
    return f


def add_design_file(
    db: Session, d: Design, kind: str, obj: FileObject, note: str | None = None
) -> DesignFile:
    """디자인 작업에 파일을 올린다. 디자인 파일(원본)은 앞 파일을 지난 파일로 돌린다.
    확정 뒤에도 올린다 (대장 기록용)."""
    if kind not in DESIGN_KINDS:
        raise BusinessError(f"디자인 작업에 올릴 수 없는 종류예요: {kind}")
    _check_design(d)
    replaced = []
    if kind in SINGLE:
        for old in current(db, design_id=d.id, kind=kind):
            old.replaced_at = clock.now()
            replaced.append(old)
    f = DesignFile(kind=kind, design_id=d.id, file_id=obj.id, note=_note(note))
    db.add(f)
    db.flush()
    label = KIND[kind]
    audit.record(db, "design_file", "design", d.id, summary=f"{d.code} {label} {obj.original_name}")
    from app.domain.sales.service import add_design_log

    add_design_log(db, d, f"{label} {'바꿈' if replaced else '올림'}", kind="status", file=obj)
    return f


def retire(db: Session, f: DesignFile) -> None:
    """지난 파일로 돌린다 (지우지 않는다)."""
    if f.replaced_at is not None:
        return
    if f.kind == "customer":
        req = db.get(DesignRequest, f.request_id)
        assert req is not None
        _check_request(req)
    f.replaced_at = clock.now()
    db.flush()
    audit.record(
        db,
        "file_retire",
        "design_file",
        f.id,
        summary=f"{KIND[f.kind]} {f.file.original_name} 지난 파일로",
    )


def _note(note: str | None) -> str | None:
    return (note or "").strip() or None


def get(db: Session, file_row_id: int) -> DesignFile:
    f = db.get(DesignFile, file_row_id)
    if f is None or f.kind not in KIND:  # 목형 파일은 die_files
        raise NotFoundError("디자인 파일을 찾을 수 없어요.")
    return f


def current(
    db: Session,
    *,
    design_id: int | None = None,
    request_id: int | None = None,
    kind: str | None = None,
    with_old: bool = False,
) -> list[DesignFile]:
    stmt = select(DesignFile).where(DesignFile.kind.in_(tuple(KIND)))
    if design_id is not None:
        stmt = stmt.where(DesignFile.design_id == design_id)
    if request_id is not None:
        stmt = stmt.where(DesignFile.request_id == request_id)
    if kind is not None:
        stmt = stmt.where(DesignFile.kind == kind)
    if not with_old:
        stmt = stmt.where(DesignFile.replaced_at.is_(None))
    return list(db.scalars(stmt.order_by(DesignFile.kind, DesignFile.id.desc())))


def design_file_of(db: Session, d: Design) -> DesignFile | None:
    """그 버전의 지금 디자인 파일(원본)."""
    return next(iter(current(db, design_id=d.id, kind="design")), None)


def of_design(db: Session, d: Design, with_old: bool = False) -> list[DesignFile]:
    """디자인 작업 화면의 파일: 의뢰의 고객 파일 + 이 버전의 파일."""
    req = request_of(db, d)
    out = current(db, request_id=req.id, with_old=with_old) if req else []
    return out + current(db, design_id=d.id, with_old=with_old)


def tooling_choices(db: Session, item_ids: list[int]) -> list[DesignFile]:
    """박·수지판 발주에 연결할 후가공 금형 파일: 그 제품들의 디자인 작업에 있는 지금 파일."""
    if not item_ids:
        return []
    return list(
        db.scalars(
            select(DesignFile)
            .join(Design, Design.id == DesignFile.design_id)
            .where(
                Design.item_id.in_(item_ids),
                DesignFile.kind == "tooling",
                DesignFile.replaced_at.is_(None),
            )
            .order_by(Design.version.desc(), DesignFile.id.desc())
        )
    )


# ================================================================ 디자인 › 디자인 파일 목록


@dataclass
class FileRow:
    kind: str  # SHOWN_KIND 키
    file: FileObject
    url: str  # 받기 주소
    design: Design | None
    request: DesignRequest | None
    item: Item | None
    customer: Customer | None
    at: datetime
    current: bool
    row: DesignFile | None = None  # design_file 행 (지난 파일로 돌릴 수 있는 것)
    note: str | None = None

    @property
    def kind_label(self) -> str:
        return SHOWN_KIND[self.kind]


def _req_item(db: Session, req: DesignRequest) -> Item | None:
    items = [ri.item for ri in req.items if ri.item is not None]
    return items[0] if len(items) == 1 else None


def rows(
    db: Session,
    *,
    q: str | None = None,
    kind: str | None = None,
    with_old: bool = False,
    limit: int = 300,
) -> list[FileRow]:
    """디자인 파일 목록: design_file + 시안·컨펌본. 최근 것부터."""
    like = f"%{q.strip()}%" if q and q.strip() else None
    out: list[FileRow] = []
    if kind in (None, "", *KIND):
        stmt = (
            select(DesignFile)
            .outerjoin(Design, Design.id == DesignFile.design_id)
            .outerjoin(DesignRequest, DesignRequest.id == DesignFile.request_id)
            .join(FileObject, FileObject.id == DesignFile.file_id)
            .where(DesignFile.kind.in_(tuple(KIND)))
        )
        if kind:
            stmt = stmt.where(DesignFile.kind == kind)
        if not with_old:
            stmt = stmt.where(DesignFile.replaced_at.is_(None))
        if like:
            stmt = (
                stmt.outerjoin(Item, Item.id == Design.item_id)
                .outerjoin(
                    Customer,
                    Customer.id.in_([Item.customer_id, DesignRequest.customer_id]),
                )
                .where(
                    or_(
                        FileObject.original_name.ilike(like),
                        Design.code.ilike(like),
                        DesignRequest.code.ilike(like),
                        DesignRequest.title.ilike(like),
                        Item.name.ilike(like),
                        Customer.name.ilike(like),
                    )
                )
            )
        for f in db.scalars(stmt.order_by(DesignFile.id.desc()).limit(limit)).unique():
            d = db.get(Design, f.design_id) if f.design_id else None
            req = db.get(DesignRequest, f.request_id) if f.request_id else None
            item = d.item if d else (_req_item(db, req) if req else None)
            cust = item.customer if item else (req.customer if req else None)
            out.append(
                FileRow(
                    f.kind,
                    f.file,
                    f"/design/files/{f.id}/download",
                    d,
                    req,
                    item,
                    cust,
                    f.created_at,
                    f.replaced_at is None,
                    f,
                    f.note,
                )
            )
    if kind in (None, "", "proof", "confirmed"):
        stmt2 = (
            select(DesignProof, Design)
            .join(Design, Design.id == DesignProof.design_id)
            .join(FileObject, FileObject.id == DesignProof.file_id)
            .join(Item, Item.id == Design.item_id)
            .outerjoin(Customer, Customer.id == Item.customer_id)
        )
        if like:
            stmt2 = stmt2.where(
                or_(
                    FileObject.original_name.ilike(like),
                    Design.code.ilike(like),
                    Item.name.ilike(like),
                    Customer.name.ilike(like),
                )
            )
        for p, d in db.execute(stmt2.order_by(DesignProof.id.desc()).limit(limit)).all():
            confirmed = p.file_id == d.confirmed_file_id
            k = "confirmed" if confirmed else "proof"
            if kind and kind != k:
                continue
            obj = db.get(FileObject, p.file_id)
            assert obj is not None
            out.append(
                FileRow(
                    k,
                    obj,
                    f"/sales/designs/{d.id}/files/{obj.id}",
                    d,
                    request_of(db, d),
                    d.item,
                    d.item.customer,
                    p.created_at,
                    True,
                    note=f"{p.round}회차",
                )
            )
        # 시안 없이 컨펌 기록 때 올린 컨펌본
        stmt3 = (
            select(Design)
            .join(FileObject, FileObject.id == Design.confirmed_file_id)
            .join(Item, Item.id == Design.item_id)
            .outerjoin(Customer, Customer.id == Item.customer_id)
            .where(
                Design.confirmed_file_id.not_in(
                    select(DesignProof.file_id).where(
                        DesignProof.design_id == Design.id, DesignProof.file_id.is_not(None)
                    )
                )
            )
        )
        if like:
            stmt3 = stmt3.where(
                or_(
                    FileObject.original_name.ilike(like),
                    Design.code.ilike(like),
                    Item.name.ilike(like),
                    Customer.name.ilike(like),
                )
            )
        if kind in (None, "", "confirmed"):
            for d in db.scalars(stmt3.order_by(Design.id.desc()).limit(limit)).unique():
                obj = db.get(FileObject, d.confirmed_file_id)
                assert obj is not None
                out.append(
                    FileRow(
                        "confirmed",
                        obj,
                        f"/sales/designs/{d.id}/files/{obj.id}",
                        d,
                        request_of(db, d),
                        d.item,
                        d.item.customer,
                        d.confirmed_at or obj.created_at,
                        True,
                        note=d.confirmed_by_name,
                    )
                )
    out.sort(key=lambda r: r.at, reverse=True)
    return out[:limit]


def current_by_design(db: Session, design_ids: list[int]) -> dict[int, list[DesignFile]]:
    """디자인 대장: 디자인 id → 지금 파일 (디자인 파일·후가공 금형 파일·기타)."""
    out: dict[int, list[DesignFile]] = {}
    if not design_ids:
        return out
    for f in db.scalars(
        select(DesignFile)
        .where(DesignFile.design_id.in_(design_ids), DesignFile.replaced_at.is_(None))
        .order_by(DesignFile.kind, DesignFile.id.desc())
    ):
        assert f.design_id is not None
        out.setdefault(f.design_id, []).append(f)
    return out
