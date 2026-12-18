"""고객 디자인팀 포털 (변경 검토 3.7, 7.4).

디자인은 직접 하고 생산만 맡기는 고객의 디자인팀을 협력사 구분 '디자인'으로 등록하고
고객을 연결한다. 그 소속 아이디는 연결 고객의 품목 디자인만 본다.

- 디자인팀이 데이터를 올리면 새 디자인 버전(앞자리 +1, 출처 '고객 제공')을 만들고 시안으로 올린다.
- 시안 컨펌·수정 요청도 디자인팀이 한다 (우리가 고친 뒷자리 버전 포함).
- 디자인 확정은 사내 디자인부만 한다 (인쇄 가능 검수). 판 발주·디자인 검토 회신은 포털에 없다.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import notify
from app.core.auth.service import users_with_permission
from app.core.errors import BusinessError, NotFoundError
from app.core.files import FileObject
from app.domain.masterdata.models import Item, Partner
from app.domain.sales import permissions as perm
from app.domain.sales import service as svc
from app.domain.sales.models import Design, DesignProof


@dataclass
class TeamItem:
    item: Item
    latest: Design | None

    @property
    def waiting(self) -> bool:
        """디자인팀이 할 일: 컨펌 대기 시안이 있다."""
        d = self.latest
        return d is not None and d.status == "sent" and bool(d.proofs)


def customer_of(db: Session, partner_id: int) -> int:
    p = db.get(Partner, partner_id)
    if p is None or p.kind != "design" or p.customer_id is None or not p.is_active:
        raise NotFoundError("디자인팀으로 등록한 협력사가 아니에요.")
    return p.customer_id


def items(db: Session, partner_id: int) -> list[TeamItem]:
    """연결 고객의 인쇄 품목과 최신 디자인 버전. 컨펌할 것이 위로."""
    cid = customer_of(db, partner_id)
    rows = []
    for it in db.scalars(
        select(Item)
        .where(Item.customer_id == cid, Item.is_active.is_(True), Item.category.in_(("F", "I")))
        .order_by(Item.code)
    ):
        if not svc.needs_design(it):
            continue
        latest = db.scalar(
            select(Design).where(Design.item_id == it.id).order_by(Design.version.desc()).limit(1)
        )
        rows.append(TeamItem(it, latest))
    return sorted(rows, key=lambda r: not r.waiting)


def get_item(db: Session, partner_id: int, item_id: int) -> Item:
    it = db.get(Item, item_id)
    if it is None or it.customer_id != customer_of(db, partner_id):
        raise NotFoundError("품목을 찾을 수 없어요.")
    return it


def get_design(db: Session, partner_id: int, design_id: int) -> Design:
    d = db.get(Design, design_id)
    if d is None or d.item.customer_id != customer_of(db, partner_id):
        raise NotFoundError("디자인을 찾을 수 없어요.")
    return d


def versions(db: Session, item: Item) -> list[Design]:
    return list(
        db.scalars(select(Design).where(Design.item_id == item.id).order_by(Design.version.desc()))
    )


def proof_file(db: Session, partner_id: int, file_id: int) -> DesignProof:
    """내려받을 수 있는 시안 파일 (연결 고객 품목의 시안만)."""
    p = db.scalar(select(DesignProof).where(DesignProof.file_id == file_id).limit(1))
    if p is None:
        raise NotFoundError("파일을 찾을 수 없어요.")
    get_design(db, partner_id, p.design_id)
    return p


def _tell_designers(db: Session, d: Design, title: str, body: str) -> None:
    ids = users_with_permission(db, perm.DESIGN_CONFIRM) or users_with_permission(
        db, perm.DESIGN_EDIT
    )
    if ids:
        notify.notify(
            db,
            "design.team",
            title,
            body=body,
            link=f"/sales/designs/{d.id}",
            entity="design",
            entity_id=d.id,
            user_ids=ids,
        )


def upload(
    db: Session, partner_id: int, item: Item, file: FileObject | None, note: str | None
) -> Design:
    """디자인팀 데이터 등록 → 새 버전(앞자리 +1)을 시안으로. 우리 디자인부가 검수한다."""
    get_item(db, partner_id, item.id)
    if file is None:
        raise BusinessError("디자인 데이터 파일을 올려 주세요.")
    note = (note or "").strip() or None
    last = db.scalar(
        select(Design).where(Design.item_id == item.id).order_by(Design.version.desc()).limit(1)
    )
    if last is None:
        d = svc.create_design(
            db,
            {"item_id": item.id, "source": "customer", "change_summary": note},
            vendor_ver=1,
            edit_ver=0,
        )
    else:
        d = svc.new_design_version(db, last, note or "고객 디자인팀 새 데이터", "vendor")
    d.source = "customer"
    svc.send_proof(db, d, file)
    _tell_designers(
        db,
        d,
        f"고객 디자인팀 데이터 {d.code}",
        f"{item.name}: 새 데이터가 올라왔어요. 인쇄 가능한지 검수해 주세요."
        + (f" ({note})" if note else ""),
    )
    return d


def reply(
    db: Session,
    partner_id: int,
    d: Design,
    result: str,
    *,
    replied_by: str,
    changes: str | None = None,
) -> None:
    """디자인팀 컨펌·수정 요청. 컨펌해도 확정은 우리 디자인부가 한다."""
    get_design(db, partner_id, d.id)
    svc.reply_proof(db, d, result, replied_by=replied_by, changes=changes)
    if result == "confirmed":
        _tell_designers(
            db,
            d,
            f"고객 디자인팀 컨펌 {d.code}",
            f"{d.item.name}: {replied_by} 컨펌. 검수 뒤 디자인을 확정해 주세요.",
        )
    else:
        _tell_designers(
            db, d, f"고객 디자인팀 수정 요청 {d.code}", f"{d.item.name}: {changes or ''}"
        )
