"""게시판 (12/25 검토 「게시판·생산 오더 뒤 리비전」): 글·답글·첨부·받는 부서 알림.

- 사내 사용자는 모두 보고 쓴다 (내부 공유). 협력사 포털에는 없다.
- 받는 부서는 역할로 정한다 (사용자 부서 칸은 표시용이라서). 받는 부서 사람에게 알림이 간다.
- 승인 요청(change_request)이 생기면 그 글이 저절로 생기고, 승인·반려·철회하면 답글로 남고 닫힌다.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core import audit, clock, files, notify
from app.core.auth.models import AppUser, UserRole
from app.core.auth.service import users_with_role
from app.core.context import current_actor
from app.core.errors import BusinessError, NotFoundError
from app.domain.board.models import BoardFile, BoardPost, BoardReply

# 진행 (12/28 통합): 문서 화면에서 바로 남기는 진행 기록. 상태 없음, 알림은 받는 부서를 고를 때만
CATEGORY = {
    "progress": "진행",
    "change": "변경 요청",
    "question": "문의",
    "share": "공유",
    "etc": "기타",
}
NO_STATUS = ("share", "progress")
CATEGORY_CHIP = {
    "progress": "chip-green",
    "change": "chip-orange",
    "question": "chip-blue",
    "share": "chip-grey",
    "etc": "chip-grey",
}
STATUS = {"open": "열림", "done": "완료", "cancelled": "취소", "info": ""}
STATUS_CHIP = {"open": "chip-orange", "done": "chip-green", "cancelled": "chip-grey", "info": ""}


@dataclass(frozen=True)
class Dept:
    label: str
    roles: tuple[str, ...]


# 받는 부서 → 역할 (12/18 역할 체계). 리더는 그 부서 글을 함께 받는다
DEPTS: dict[str, Dept] = {
    "sales": Dept("영업", ("sales", "sales_lead")),
    "design": Dept("디자인", ("design", "design_lead")),
    "die": Dept("목형", ("design_die", "design_lead")),
    "output": Dept("출력", ("design_output", "design_lead")),
    "planning": Dept("생산관리", ("planning", "production_lead")),
    "floor": Dept("생산현장", ("floor", "floor_lead")),
    "shipping": Dept("출하", ("shipping",)),
    "management": Dept("관리", ("management", "management_lead")),
    "finance": Dept("경리", ("finance", "finance_lead")),
}


def dept_labels(keys: Iterable[str]) -> str:
    return "·".join(DEPTS[k].label for k in keys if k in DEPTS)


def user_depts(db: Session, user_id: int | None) -> set[str]:
    """그 사용자가 속한 받는 부서 (역할로)."""
    if user_id is None:
        return set()
    roles = set(db.scalars(select(UserRole.role_code).where(UserRole.user_id == user_id)))
    return {k for k, d in DEPTS.items() if roles & set(d.roles)}


def dept_users(db: Session, keys: Iterable[str]) -> list[int]:
    ids: set[int] = set()
    for k in keys:
        for role in DEPTS[k].roles if k in DEPTS else ():
            ids |= set(users_with_role(db, role))
    return sorted(ids)


# ---------------------------------------------------------------- 대상


@dataclass(frozen=True)
class Target:
    label: str  # 종류 이름
    url: str  # 문서 화면 ({id})


TARGETS: dict[str, Target] = {
    "sales_order": Target("고객 발주", "/sales/orders/{id}"),
    "quote": Target("견적", "/sales/quotes/{id}"),
    "item": Target("품목", "/masterdata/items/{id}"),
    "layout": Target("판", "/masterdata/layouts/{id}"),
    "job": Target("Job", "/production/jobs/{id}"),
    "design_request": Target("디자인·목형 의뢰", "/sales/requests/{id}"),
    "purchase_order": Target("발주", "/purchase/orders/{id}"),
    "outsource_order": Target("외주", "/outsource/orders/{id}"),
    "shipment": Target("출하", "/shipping/shipments/{id}"),
    "design": Target("디자인 작업", "/sales/designs/{id}"),  # 12/28: 디자인 진행 현황 → 게시판
}


def _models() -> dict[str, Any]:
    from app.domain.masterdata.models import Item, Layout
    from app.domain.material.models import PurchaseOrder
    from app.domain.mes.models import OutsourceOrder
    from app.domain.production.models import Job
    from app.domain.sales.models import Design, DesignRequest, Quote, SalesOrder
    from app.domain.shipping.models import Shipment

    return {
        "sales_order": SalesOrder,
        "quote": Quote,
        "item": Item,
        "layout": Layout,
        "job": Job,
        "design_request": DesignRequest,
        "purchase_order": PurchaseOrder,
        "outsource_order": OutsourceOrder,
        "shipment": Shipment,
        "design": Design,
    }


def target_label(obj: Any) -> str:
    """보기용 이름: 코드 + 이름(품목·판) 또는 거래처."""
    name = getattr(obj, "name", None)
    if name:
        return f"{name} ({obj.code})"
    item = getattr(obj, "item", None)  # 디자인 작업: 품목 이름
    if item is not None and getattr(item, "name", None):
        return f"{item.name} ({obj.code})"
    who = getattr(obj, "customer", None) or getattr(obj, "partner", None)
    return f"{obj.code} {who.name}" if who is not None else str(obj.code)


def load_target(db: Session, entity: str, entity_id: int) -> Any:
    model = _models().get(entity)
    obj = db.get(model, entity_id) if model is not None else None
    if obj is None:
        raise NotFoundError("고른 대상을 찾을 수 없어요.")
    return obj


def target_url(post: BoardPost) -> str | None:
    t = TARGETS.get(post.entity or "")
    return t.url.format(id=post.entity_id) if t and post.entity_id else None


def target_options(db: Session, entity: str, limit: int = 400) -> list[tuple[str, str]]:
    """대상 고르기 목록 (최근 것부터): (ID, 이름)."""
    model = _models().get(entity)
    if model is None:
        return []
    rows = db.scalars(select(model).order_by(model.id.desc()).limit(limit))
    return [(str(o.id), target_label(o)) for o in rows]


# ---------------------------------------------------------------- 쓰기


def _me() -> int | None:
    return current_actor().user_id


def _clean(text: str | None) -> str:
    return (text or "").strip()


def _attach(db: Session, post: BoardPost, uploads: Sequence[Any], reply: BoardReply | None) -> None:
    """uploads = (파일, 이름, content_type). 빈 것은 건너뛴다."""
    for fh, name, ctype in uploads:
        if not name:
            continue
        obj = files.store(db, fh, name, "board", ctype)
        db.add(BoardFile(post_id=post.id, reply_id=reply.id if reply else None, file_id=obj.id))


def _post_link(post: BoardPost) -> str:
    return f"/board/{post.id}"


def create_post(
    db: Session,
    *,
    category: str,
    title: str,
    body: str | None = None,
    entity: str | None = None,
    entity_id: int | None = None,
    depts: Iterable[str] = (),
    uploads: Sequence[Any] = (),
    change_request_id: int | None = None,
    extra_user_ids: Iterable[int] = (),
    quiet: bool = False,  # 알림 없이 (승인 요청 글: 알림은 승인 요청 쪽이 보낸다)
) -> BoardPost:
    if category not in CATEGORY:
        raise BusinessError("분류를 골라 주세요.")
    title = _clean(title)
    if not title:
        raise BusinessError("제목을 넣어 주세요.")
    keys = [k for k in dict.fromkeys(depts) if k in DEPTS]
    label = None
    if entity:
        if entity not in TARGETS or entity_id is None:
            raise BusinessError("대상을 골라 주세요.")
        label = target_label(load_target(db, entity, entity_id))
    else:
        entity_id = None
    post = BoardPost(
        category=category,
        title=title[:200],
        body=_clean(body) or None,
        entity=entity or None,
        entity_id=entity_id,
        entity_label=label,
        depts=keys,
        status="info" if category in NO_STATUS else "open",
        change_request_id=change_request_id,
    )
    db.add(post)
    db.flush()
    _attach(db, post, uploads, None)
    me = _me()
    ids = [u for u in {*dept_users(db, keys), *extra_user_ids} if u != me]
    if ids and not quiet:
        notify.notify(
            db,
            "board.post",
            f"[{CATEGORY[category]}] {post.title}",
            body=" · ".join(x for x in (label, (post.body or "")[:200]) if x) or None,
            link=_post_link(post),
            entity="board_post",
            entity_id=post.id,
            user_ids=sorted(ids),
        )
    audit.record(db, "create", "board_post", post.id, summary=post.title[:300])
    return post


def quick_post(
    db: Session,
    entity: str,
    entity_id: int,
    content: str,
    *,
    uploads: Sequence[Any] = (),
    depts: Iterable[str] = (),
) -> BoardPost:
    """문서 화면에서 바로 남기는 진행 글 (12/28): 내용 첫 줄이 제목, 길면 본문에 전부.
    받는 부서를 고르면 알림, 안 고르면 알림 없이 공유."""
    text = _clean(content)
    if not text and not any(name for _, name, _ in uploads):
        raise BusinessError("남길 내용을 넣어 주세요.")
    first = (text.splitlines() or [""])[0].strip()
    title = first if len(first) <= 60 else first[:60] + "…"
    if not title:
        title = next((name for _, name, _ in uploads if name), "(첨부)")
    return create_post(
        db,
        category="progress",
        title=title,
        body=text if text != title else None,
        entity=entity,
        entity_id=entity_id,
        depts=depts,
        uploads=uploads,
    )


def get(db: Session, post_id: int) -> BoardPost:
    post = db.get(BoardPost, post_id)
    if post is None:
        raise NotFoundError("게시글을 찾을 수 없어요.")
    return post


def _people(post: BoardPost) -> set[int]:
    """글을 쓴 사람과 답글을 단 사람."""
    out = {post.created_by} if post.created_by else set()
    return out | {r.created_by for r in post.replies if r.created_by and r.kind == "reply"}


def reply(
    db: Session,
    post: BoardPost,
    body: str,
    uploads: Sequence[Any] = (),
    *,
    kind: str = "reply",
    quiet: bool = False,
) -> BoardReply:
    body = _clean(body)
    if not body and not any(name for _, name, _ in uploads):
        raise BusinessError("답글 내용을 넣어 주세요.")
    rp = BoardReply(post_id=post.id, kind=kind, body=body or "(첨부)")
    db.add(rp)
    db.flush()
    _attach(db, post, uploads, rp)
    db.refresh(post, ["replies"])
    me = _me()
    ids = [u for u in _people(post) if u != me]
    if ids and not quiet:
        notify.notify(
            db,
            "board.reply",
            f"답글: {post.title}",
            body=rp.body[:200],
            link=f"{_post_link(post)}#r{rp.id}",
            entity="board_post",
            entity_id=post.id,
            user_ids=sorted(ids),
        )
    return rp


def can_edit(post: BoardPost, user_id: int | None) -> bool:
    """쓴 사람이 답글이 달리기 전까지만 고친다 (Q6)."""
    return (
        user_id is not None
        and post.created_by == user_id
        and post.change_request_id is None
        and not post.replies
    )


def edit(db: Session, post: BoardPost, title: str, body: str | None) -> None:
    if not can_edit(post, _me()):
        raise BusinessError("답글이 달린 글은 고칠 수 없어요.", "고칠 내용은 답글로 남겨 주세요.")
    title = _clean(title)
    if not title:
        raise BusinessError("제목을 넣어 주세요.")
    post.title, post.body = title[:200], _clean(body) or None
    db.flush()


def can_close(db: Session, post: BoardPost, user_id: int | None) -> bool:
    """쓴 사람이나 받는 부서 사람이 완료·취소한다. 승인 요청 글은 승인·반려로만 닫힌다."""
    if user_id is None or post.status != "open" or post.change_request_id is not None:
        return False
    return post.created_by == user_id or bool(user_depts(db, user_id) & set(post.depts))


def set_status(db: Session, post: BoardPost, status: str, note: str | None = None) -> None:
    if status not in ("done", "cancelled", "open"):
        raise BusinessError("상태를 확인해 주세요.")
    me = _me()
    if status == "open":
        if post.status not in ("done", "cancelled") or post.change_request_id is not None:
            raise BusinessError("다시 열 수 없는 글이에요.")
        post.status, post.closed_by, post.closed_at = "open", None, None
        reply(db, post, f"다시 열었어요. {_clean(note)}".strip(), kind="system")
        return
    if not can_close(db, post, me):
        raise BusinessError("쓴 사람이나 받는 부서만 닫을 수 있어요.")
    _close(db, post, status)
    reply(db, post, f"{STATUS[status]}. {_clean(note)}".strip().rstrip("."), kind="system")


def close_by_system(db: Session, post: BoardPost, status: str, text: str) -> None:
    """승인·반려·철회처럼 다른 처리로 닫힐 때: 답글(system)로 남기고 닫는다. 알림은 처리 쪽이."""
    _close(db, post, status)
    reply(db, post, text, kind="system", quiet=True)


def _close(db: Session, post: BoardPost, status: str) -> None:
    post.status, post.closed_by, post.closed_at = status, _me(), clock.now()
    db.flush()


# ---------------------------------------------------------------- 목록


@dataclass
class Filter:
    view: str = "mine"  # mine = 내 부서로 온 글, written = 내가 쓴 글, all = 전체
    category: str | None = None
    status: str | None = None  # open = 열린 것만
    entity: str | None = None
    q: str | None = None


def listing(db: Session, user_id: int | None, f: Filter, limit: int = 300) -> list[BoardPost]:
    stmt = select(BoardPost)
    if f.view == "mine":
        mine = sorted(user_depts(db, user_id))
        stmt = stmt.where(BoardPost.depts.overlap(mine)) if mine else stmt.where(False)
    elif f.view == "written":
        stmt = stmt.where(BoardPost.created_by == user_id)
    if f.category in CATEGORY:
        stmt = stmt.where(BoardPost.category == f.category)
    if f.status == "open":
        stmt = stmt.where(BoardPost.status == "open")
    if f.entity in TARGETS:
        stmt = stmt.where(BoardPost.entity == f.entity)
    if f.q and f.q.strip():
        like = f"%{f.q.strip()}%"
        stmt = stmt.where(
            or_(
                BoardPost.title.ilike(like),
                BoardPost.body.ilike(like),
                BoardPost.entity_label.ilike(like),
            )
        )
    return list(db.scalars(stmt.order_by(BoardPost.id.desc()).limit(limit)))


def for_targets(db: Session, pairs: Iterable[tuple[str, int]]) -> list[BoardPost]:
    """여러 대상에 걸린 글 (고객 발주 탭: 고객 발주·라인 품목·판·Job·출하)."""
    conds = [(BoardPost.entity == e) & (BoardPost.entity_id == i) for e, i in dict.fromkeys(pairs)]
    if not conds:
        return []
    return list(db.scalars(select(BoardPost).where(or_(*conds)).order_by(BoardPost.id.desc())))


def order_targets(db: Session, order: Any) -> list[tuple[str, int]]:
    """고객 발주에 이어진 대상: 고객 발주·견적·라인 품목·Job·Job의 판·출하."""
    from app.domain.production.models import Job
    from app.domain.shipping.models import Shipment

    pairs: list[tuple[str, int]] = [("sales_order", order.id)]
    if getattr(order, "quote_id", None):
        pairs.append(("quote", order.quote_id))
    pairs += [("item", ln.item_id) for ln in order.lines if ln.item_id]
    for job in db.scalars(select(Job).where(Job.order_id == order.id)):
        pairs.append(("job", job.id))
        if job.layout_id:
            pairs.append(("layout", job.layout_id))
    pairs += [
        ("shipment", s)
        for s in db.scalars(select(Shipment.id).where(Shipment.order_id == order.id))
    ]
    from app.domain.sales.models import Design

    item_ids = [ln.item_id for ln in order.lines if ln.item_id]
    if item_ids:  # 디자인 작업 글도 고객 발주에 모은다 (12/28)
        pairs += [
            ("design", i) for i in db.scalars(select(Design.id).where(Design.item_id.in_(item_ids)))
        ]
    return pairs


def open_count(db: Session, user_id: int | None) -> int:
    """내 부서로 온 열린 변경 요청 (확인할 일·메뉴 배지)."""
    mine = sorted(user_depts(db, user_id))
    if not mine:
        return 0
    return len(
        db.scalars(
            select(BoardPost.id).where(
                BoardPost.depts.overlap(mine),
                BoardPost.category == "change",
                BoardPost.status == "open",
            )
        ).all()
    )


def names(db: Session, ids: Iterable[int | None]) -> dict[int, str]:
    want = {i for i in ids if i}
    if not want:
        return {}
    return dict(db.execute(select(AppUser.id, AppUser.name).where(AppUser.id.in_(want))).all())


@dataclass(frozen=True)
class PostRow:
    """문서 화면 게시판 줄 (세션 밖에서 그린다)."""

    id: int
    title: str
    category_label: str
    category_chip: str
    status: str
    status_label: str
    status_chip: str
    entity_label: str | None
    author: str
    created_at: Any
    replies: int
    category: str = ""
    body: str | None = None
    files: tuple[tuple[int, str], ...] = ()  # (BoardFile id, 이름): 진행 글은 목록에서 바로


def rows(db: Session, posts: Iterable[BoardPost]) -> list[PostRow]:
    out = []
    for p in posts:
        out.append(
            PostRow(
                id=p.id,
                title=p.title,
                category_label=CATEGORY[p.category],
                category_chip=CATEGORY_CHIP[p.category],
                status=p.status,
                status_label=STATUS[p.status],
                status_chip=STATUS_CHIP[p.status],
                entity_label=p.entity_label,
                author=p.author.name if p.author else "",
                created_at=p.created_at,
                replies=sum(1 for r in p.replies if r.kind == "reply"),
                category=p.category,
                body=p.body,
                files=tuple(
                    (f.id, f.file.original_name) for f in p.files if f.reply_id is None and f.file
                ),
            )
        )
    return out


def posts_for(db: Session, entity: str, entity_id: int, *, related: bool = False) -> list[PostRow]:
    pairs: list[tuple[str, int]] = [(entity, entity_id)]
    if related and entity == "sales_order":
        pairs = order_targets(db, load_target(db, entity, entity_id))
    elif related and entity == "design":  # 디자인 작업 게시판은 그 품목 글도 (12/28)
        d = load_target(db, entity, entity_id)
        pairs.append(("item", d.item_id))
    return rows(db, for_targets(db, pairs))
