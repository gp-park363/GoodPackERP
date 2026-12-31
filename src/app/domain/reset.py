"""영업부터 진행된 데이터 비우기 (12/22): 견적·디자인
의뢰·디자인 작업·발주서·Job·작업계획·발주·재고·
MES·외주·출하·정산과 그 알림·진행 기록·기록·첨부 파일. 계정·역할·기준정보(품목·고객·협력사·설비·
단가·판 구성·목형·박·수지판 대장, 품목의 인쇄 사양·칼사이즈 확정)는 남긴다.

남기는 표가 지우는 표를 가리키면(예: 판 구성 → 견적·의뢰) 그 칸만 비운다. 한 트랜잭션이라
도중에 실패하면 아무것도 지워지지 않는다. 개발·시연·테스트 서버에서만 (cli reset-sales)."""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import CheckConstraint, CursorResult, Table, delete, func, select, text, update
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401  모든 테이블 등록
from app.core import numbering
from app.core.activity import ActivityLog
from app.core.audit import AuditLog
from app.core.auth.models import AppUser, UserSession
from app.core.db import Base
from app.core.files import FileDownloadLog, FileObject, get_storage
from app.core.notify import Notification
from app.core.numbering import NumberSequence
from app.domain.masterdata.models import (
    Asset,
    AssetNumberLog,
    Dieline,
    DielineBox,
    DielineLine,
    DielineSet,
    Item,
    ItemUnitConversion,
    Layout,
    LayoutLine,
    LayoutTool,
    MaterialPrice,
    Partner,
    ProcessMaterial,
    ProcessNote,
    ProductComponent,
    RoutingLine,
    SpecRevision,
)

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
# 완제품·구성품 (clear_products)
PRODUCT_CATEGORIES = ("F", "I")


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
        checked = " ".join(  # 검사 조건에 쓰인 칸(예: 판 또는 라인 하나)은 비우지 않는다
            str(c.sqltext) for c in t.constraints if isinstance(c, CheckConstraint)
        )
        for fk in t.foreign_keys:
            if fk.column.table.name in names and fk.parent.nullable:
                if fk.parent.name in checked:
                    continue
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
    _clear_orphan_files(db, log)
    return log


def clear_products(db: Session) -> list[str]:
    """완제품·구성품과 그 디자인·판 구성·목형까지 비운다 (12/22). 영업 데이터를 먼저 비운다.
    원지·자재 품목, 고객·협력사·설비·단가는 남긴다. 박·수지판(MT·MP) 대장은 남기고 연결만 비운다."""
    log = clear_sales_data(db)
    log = [line for line in log if not line.startswith("남은 첨부 파일")]
    item_ids = list(db.scalars(select(Item.id).where(Item.category.in_(PRODUCT_CATEGORIES))))
    layout_ids = list(db.scalars(select(Layout.id)))
    dieline_ids = list(db.scalars(select(Dieline.id)))
    set_ids = list(db.scalars(select(DielineSet.id)))
    die_ids = list(db.scalars(select(Asset.id).where(Asset.kind == "MD")))

    # 남는 쪽의 연결 비우기
    _run(db, update(Item).values(base_layout_id=None))
    _run(db, update(Dieline).values(die_id=None))
    _run(db, update(Item).where(Item.revision_of_id.in_(item_ids)).values(revision_of_id=None))
    _run(db, update(RoutingLine).where(RoutingLine.asset_id.in_(die_ids)).values(asset_id=None))
    n = _run(
        db,
        update(Asset)
        .where(Asset.kind != "MD", (Asset.layout_id.is_not(None)) | Asset.item_id.in_(item_ids))
        .values(layout_id=None, item_id=None),
    )
    if n:
        log.append(f"박·수지판 대장 {n}건은 남기고 판 구성·품목 연결만 비움")

    # 목형 → 판 구성 → 품목 순으로 지운다 (목형이 판 구성을 가리킨다)
    steps: list[tuple[str, Any]] = [
        ("판 구성 금형 연결", delete(LayoutTool)),
        ("목형 관리번호 이력", delete(AssetNumberLog).where(AssetNumberLog.asset_id.in_(die_ids))),
        ("목형 대장", delete(Asset).where(Asset.id.in_(die_ids))),
        ("판 구성 품목", delete(LayoutLine)),
        ("판 공정 비고", delete(ProcessNote).where(ProcessNote.layout_id.is_not(None))),
        ("판 공정", delete(RoutingLine).where(RoutingLine.layout_id.is_not(None))),
        ("판 구성", delete(Layout)),
        ("판배열 박스", delete(DielineLine)),
        ("판배열", delete(Dieline)),
        ("칼선 박스", delete(DielineBox)),
        ("칼선", delete(DielineSet)),
        (
            "구성품 연결",
            delete(ProductComponent).where(
                ProductComponent.parent_item_id.in_(item_ids)
                | ProductComponent.child_item_id.in_(item_ids)
            ),
        ),
        ("품목 라우팅", delete(RoutingLine).where(RoutingLine.item_id.in_(item_ids))),
        ("품목 공정 비고", delete(ProcessNote).where(ProcessNote.item_id.in_(item_ids))),
        ("사양 차수", delete(SpecRevision).where(SpecRevision.item_id.in_(item_ids))),
        ("단위 환산", delete(ItemUnitConversion).where(ItemUnitConversion.item_id.in_(item_ids))),
        ("자재 단가", delete(MaterialPrice).where(MaterialPrice.item_id.in_(item_ids))),
        ("공정 자재", delete(ProcessMaterial).where(ProcessMaterial.item_id.in_(item_ids))),
        ("완제품·구성품", delete(Item).where(Item.id.in_(item_ids))),
    ]
    for label, stmt in steps:
        n = _run(db, stmt)
        if n:
            log.append(f"{label} {n}건")

    # 그 품목·판 구성·목형의 진행 기록·알림·기록, 번호는 처음부터
    gone = {"item": item_ids, "layout": layout_ids, "asset": die_ids, "dieline": dieline_ids}
    gone["dieline_set"] = set_ids
    for model in (ActivityLog, Notification, AuditLog):
        for entity, ids in gone.items():
            _run(db, delete(model).where(model.entity == entity, model.entity_id.in_(ids)))
    scopes = [f"item.{c}" for c in PRODUCT_CATEGORIES]
    n = _run(
        db,
        delete(NumberSequence).where(
            NumberSequence.scope.in_(scopes)
            | (NumberSequence.scope == "layout")
            | (NumberSequence.scope == "dieline")
            | ((NumberSequence.scope == "asset") & (NumberSequence.key == "MD"))
        ),
    )
    if n:
        log.append(f"품목·판 구성·목형 번호 {n}개 처음부터")
    _clear_orphan_files(db, log)
    return log


def _clear_orphan_files(db: Session, log: list[str]) -> None:
    """아무 데도 안 쓰는 첨부 파일 (DB 행 + 저장 파일은 커밋 뒤)."""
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
    remaining = db.scalar(select(func.count()).select_from(FileObject)) or 0
    log.append(f"남은 첨부 파일 {remaining}개")
    _delete_files_after_commit(db, [f.storage_key for f in orphans])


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


# ---------------------------------------------------------------- 기준정보까지 모두 비우기 (12/31)

# 남기는 표: 계정·역할·권한, 운영 설정, 번호 형식, 코드(마이그레이션이 넣음), 운영 기록
KEEP_TABLES = frozenset(
    {
        "alembic_version", "app_user", "user_role", "user_session", "role", "role_permission",
        "process", "process_detail", "unit", "unit_conversion", "code_value", "routing_template",
        "setting", "number_format", "announcement", "backup_log", "error_log", "system_alert",
    }
)  # fmt: skip
_PORTAL_FK = "fk_app_user_partner_id_partner"


@dataclass(frozen=True)
class PortalLink:
    """비우기 전 포털 계정이 이어진 협력사."""

    user_id: int
    login: str
    code: str
    name: str
    kind: str


def wipe_all(db: Session) -> tuple[int, list[PortalLink]]:
    """KEEP_TABLES만 남기고 모두 비운다. 번호는 처음부터, 저장 파일은 커밋 뒤 지운다.

    이어서 기준정보나 데모를 넣고 **같은 트랜잭션에서** `relink_portal`을 불러야 한다
    (그 사이 포털 계정은 없는 협력사를 가리킨다)."""
    links = [
        PortalLink(*r)
        for r in db.execute(
            select(AppUser.id, AppUser.login, Partner.code, Partner.name, Partner.kind)
            .join(Partner, Partner.id == AppUser.partner_id)
            .order_by(AppUser.id)
        ).all()
    ]
    files = list(db.scalars(select(FileObject.storage_key)))
    tables = [
        t
        for t in db.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
        if t not in KEEP_TABLES and not t.startswith("procrastinate_")
    ]
    db.flush()
    db.expunge_all()
    db.execute(text(f"ALTER TABLE app_user DROP CONSTRAINT {_PORTAL_FK}"))
    db.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY"))
    # 쓰는 곳이 없어졌으므로 「사용 안 함」으로 남긴 옛 코드도 지운다
    for t in ("code_value", "process_detail"):
        db.execute(text(f"DELETE FROM {t} WHERE NOT is_active"))
    _delete_files_after_commit(db, files)
    return len(tables), links


def relink_portal(db: Session, links: list[PortalLink]) -> list[str]:
    """포털 계정을 이름이 같은 협력사에 다시 잇는다. 코드는 새로 매겨 다른 회사일 수 있어 안 본다.

    같은 협력사가 없으면 옛 협력사를 「사용 안 함」으로 되살려 잇고, 계정은 사용 중지한다."""
    log: list[str] = []
    ids = {p.name: p.id for p in db.scalars(select(Partner).order_by(Partner.id.desc()))}
    lost: dict[str, int] = {}
    for k in links:
        pid = ids.get(k.name)
        if pid is None and k.name not in lost:
            old = Partner(
                code=numbering.next_number(db, "partner"),
                name=k.name,
                kind="outsource" if k.kind == "design" else k.kind,  # 디자인은 고객이 있어야 한다
                is_active=False,
                note="비우기 전 포털 계정이 쓰던 협력사",
            )
            db.add(old)
            db.flush()
            lost[k.name] = old.id
        user = db.get_one(AppUser, k.user_id)
        user.partner_id = pid or lost[k.name]
        if pid is None:
            user.is_active = False
            db.execute(delete(UserSession).where(UserSession.user_id == user.id))
            log.append(f"포털 계정 {k.login} 사용 중지 (협력사 {k.name}이(가) 새 기준정보에 없음)")
        else:
            log.append(f"포털 계정 {k.login} → 협력사 {k.name}")
    db.flush()
    db.execute(
        text(
            f"ALTER TABLE app_user ADD CONSTRAINT {_PORTAL_FK} "
            "FOREIGN KEY (partner_id) REFERENCES partner (id)"
        )
    )
    return log
