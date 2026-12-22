"""영업부터 진행된 데이터 비우기 (12/22): 견적·디자인 의뢰·디자인 작업·수주·Job·작업계획·발주·재고·
MES·외주·출하·정산과 그 알림·진행 기록·기록·첨부 파일. 계정·역할·기준정보(품목·고객·협력사·설비·
단가·판 구성·목형·박·수지판 대장, 품목의 인쇄 사양·칼사이즈 확정)는 남긴다.

남기는 표가 지우는 표를 가리키면(예: 판 구성 → 견적·의뢰) 그 칸만 비운다. 한 트랜잭션이라
도중에 실패하면 아무것도 지워지지 않는다. 개발·시연·테스트 서버에서만 (cli reset-sales)."""

from __future__ import annotations

import warnings
from typing import Any, cast

from sqlalchemy import CursorResult, Table, delete, func, select, text, update
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401  모든 테이블 등록
from app.core.activity import ActivityLog
from app.core.audit import AuditLog
from app.core.db import Base
from app.core.files import FileDownloadLog, FileObject, get_storage
from app.core.notify import Notification
from app.core.numbering import NumberSequence

# 지우는 업무 모듈 (영업 → 생산 → 자재 → 현장 → 출하 → 정산)
MODULES = (
    "app.domain.sales.models",
    "app.domain.production.models",
    "app.domain.material.models",
    "app.domain.mes.models",
    "app.domain.progress.models",
    "app.domain.shipping.models",
    "app.domain.costing.models",
)
# 채번: 지우는 문서의 번호는 처음부터 (stock_lot·piece_lot 번호 = lot·piece_lot)
EXTRA_SCOPES = ("lot",)


def _sorted() -> list[Table]:
    with warnings.catch_warnings():  # 계정·고객·협력사 순환은 여기와 상관없다
        warnings.simplefilter("ignore")
        return list(Base.metadata.sorted_tables)


def sales_tables() -> list[Table]:
    """지울 표: 위 모듈에 정의된 표 (의존 순서)."""
    return [t for t in _sorted() if _module_of(t) in MODULES]


def _module_of(t: Table) -> str | None:
    for mapper in Base.registry.mappers:
        if mapper.local_table is t:
            return mapper.class_.__module__
    return None


def _run(db: Session, stmt: Any) -> int:
    """UPDATE·DELETE 하고 바뀐 행 수."""
    return cast(CursorResult[Any], db.execute(stmt)).rowcount


def clear_sales_data(db: Session) -> list[str]:
    """영업부터 진행된 데이터를 지우고 무엇을 했는지 줄로 돌려준다."""
    gone = sales_tables()
    names = {t.name for t in gone}
    log: list[str] = []

    # 1) 남기는 표 → 지우는 표 연결은 비운다 (판 구성의 견적·의뢰 등)
    for t in _sorted():
        if t.name in names:
            continue
        for fk in t.foreign_keys:
            if fk.column.table.name not in names:
                continue
            col = fk.parent
            if not col.nullable:
                if db.scalar(select(func.count()).select_from(t)):
                    raise RuntimeError(f"{t.name}.{col.name}은(는) 비울 수 없어요.")
                continue
            n = _run(db, update(t).where(col.is_not(None)).values({col.name: None}))
            if n:
                log.append(f"{t.name}.{col.name} 연결 {n}건 비움")

    # 2) 지우는 표끼리 서로 가리키는 칸(순환)을 먼저 비우고, 의존 역순으로 지운다
    for t in gone:
        for fk in t.foreign_keys:
            if fk.column.table.name in names and fk.parent.nullable:
                db.execute(update(t).values({fk.parent.name: None}))
    for t in reversed(gone):
        n = _run(db, delete(t))
        if n:
            log.append(f"{t.name} {n}건")
    for t in gone:
        for c in t.columns:
            if c.identity is not None:
                db.execute(text(f'ALTER TABLE "{t.name}" ALTER COLUMN "{c.name}" RESTART WITH 1'))

    # 3) 그 문서들의 진행 기록·알림·기록
    for model, label in ((ActivityLog, "진행 기록"), (Notification, "알림"), (AuditLog, "기록")):
        n = _run(db, delete(model).where(model.entity.in_(names)))
        if n:
            log.append(f"{label} {n}건")

    # 4) 채번: 지운 문서의 번호는 처음부터
    scopes = names | set(EXTRA_SCOPES)
    n = _run(db, delete(NumberSequence).where(NumberSequence.scope.in_(scopes)))
    if n:
        log.append(f"번호 {n}개 처음부터")

    # 5) 아무 데도 안 쓰는 첨부 파일 (DB 행 + 저장 파일)
    db.flush()
    used: set[int] = set()
    for t in _sorted():
        for fk in t.foreign_keys:
            if fk.column.table.name == "file_object" and t.name != "file_download_log":
                used |= set(db.scalars(select(fk.parent).where(fk.parent.is_not(None))))
    orphans = list(db.scalars(select(FileObject).where(FileObject.id.not_in(used or {0}))))
    if orphans:
        ids = [f.id for f in orphans]
        db.execute(delete(FileDownloadLog).where(FileDownloadLog.file_id.in_(ids)))
        db.execute(delete(FileObject).where(FileObject.id.in_(ids)))
        log.append(f"첨부 파일 {len(orphans)}개")
    db.flush()
    keys = [f.storage_key for f in orphans]
    remaining = db.scalar(select(func.count()).select_from(FileObject)) or 0
    log.append(f"남은 첨부 파일 {remaining}개")
    _delete_files_after_commit(db, keys)
    return log


def _delete_files_after_commit(db: Session, keys: list[str]) -> None:
    """저장 파일은 커밋된 뒤에 지운다 (되돌리면 파일이 남아 있어야 하므로)."""
    if not keys:
        return
    from sqlalchemy import event

    @event.listens_for(db, "after_commit", once=True)
    def _gone(_session: Session) -> None:
        storage = get_storage()
        for k in keys:
            storage.delete(k)
