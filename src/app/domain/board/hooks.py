"""승인 요청 ↔ 게시판 (12/25 결정 Q2): 요청이 생기면 「변경 요청」 글이 생기고, 승인·반려·철회하면
그 글에 답글로 남고 닫힌다. 알림은 승인 요청 쪽(changes)이 보내므로 여기서는 보내지 않는다."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.board import service as board
from app.domain.board.models import BoardPost
from app.domain.production import changes
from app.domain.production.models import ChangeRequest

# 승인하는 쪽 → 받는 부서
SIDE_DEPTS = {"production": ("planning",), "sales": ("sales",)}
DECISION = {"approved": "승인", "rejected": "반려", "withdrawn": "철회"}


def _target(cr: ChangeRequest) -> tuple[str | None, int | None]:
    job_id = (cr.payload or {}).get("job_id")
    if cr.kind == "supplement" and job_id:
        return "job", int(job_id)
    if cr.order_id:
        return "sales_order", cr.order_id
    if cr.item_id:
        return "item", cr.item_id
    return None, None


def on_created(db: Session, cr: ChangeRequest) -> None:
    entity, entity_id = _target(cr)
    board.create_post(
        db,
        category="change",
        title=f"[{changes.KIND.get(cr.kind, cr.kind)}] {cr.summary}",
        body=cr.reason,
        entity=entity,
        entity_id=entity_id,
        depts=SIDE_DEPTS[changes.side_of(cr)],
        change_request_id=cr.id,
        quiet=True,
    )


def post_for(db: Session, cr_id: int) -> BoardPost | None:
    return db.scalar(select(BoardPost).where(BoardPost.change_request_id == cr_id))


def on_decided(db: Session, cr: ChangeRequest) -> None:
    post = post_for(db, cr.id)
    if post is None:  # 게시판 전에 만든 요청
        return
    text = " · ".join(
        x for x in (DECISION.get(cr.status, cr.status), cr.decision_note, cr.result) if x
    )
    board.close_by_system(db, post, "cancelled" if cr.status == "withdrawn" else "done", text)


changes.CREATED_HOOKS.append(on_created)
changes.DECIDED_HOOKS.append(on_decided)
