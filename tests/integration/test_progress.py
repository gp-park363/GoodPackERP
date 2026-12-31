"""전사 진행 현황 (12/18): 발주서 건 한 줄, 칸 7개, 마감 전까지 보기, 진행 기록 합치기·알림."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock, setting
from app.core.auth.models import AppUser
from app.core.notify import Notification
from app.domain.board import service as board
from app.domain.board.models import BoardFile, BoardPost
from app.domain.costing.demo import finish_job
from app.domain.costing.models import MonthClose
from app.domain.mes.models import PieceLot
from app.domain.progress import service as pg
from app.domain.sales import service as sales
from app.domain.shipping import service as shipping
from tests.integration import builder as b
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
D = Decimal
CORR: list[b.Step] = [("OP05", None, None), ("OP06", None, None), ("OP07", None, None)]  # fmt: skip


def _cells(row: pg.Row) -> dict[str, tuple[str, str]]:
    return {c.stage: (c.state, c.text) for c in row.cells}


def _order(db: Session):
    w = b.world(db)
    bd = b.sheet(w, "S", "B골 양면 원단", 900, flute="FB")
    box = b.product(
        w, "무지 골판지 진행", steps=CORR, sheet_item=bd, print_method="none", blank=(700, 1000)
    )
    b.confirm(w, box)
    lay = b.layout(w, [(box, 1)], sheet_item=bd)
    o = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    return o, job, box


def test_order_row_from_release_to_shipment(db: Session) -> None:
    o, job, box = _order(db)
    row = pg.get_row(db, "order", o.id)
    assert row is not None
    cells = _cells(row)
    assert cells["quote"][0] == "na" and cells["design"] == ("na", "인쇄 없음")
    # 생산 확정 때 생긴 Job 목형 작업이 발주 전이면 목형실 차례 (12/22)
    assert cells["die"] == ("doing", "목형 발주 전 1") and cells["order"] == ("done", "생산 확정")
    assert cells["material"][0] == "doing"  # 원단 발주, 입고 전
    assert cells["production"][0] == "doing" and cells["production"][1].startswith("공정 0/")
    assert cells["ship"][0] == "todo"
    assert set(row.now_depts) == {"die", "purchase", "production"}

    hints = {c.stage: (c.dept_key, c.todo) for c in row.now}
    assert hints["material"][0] == "purchase" and "입고 처리" in hints["material"][1]
    assert hints["production"][0] == "production" and "작업계획" in hints["production"][1]

    finish_job(db, job)  # 자재 입고 + 공정 실적
    db.flush()
    db.expire_all()
    cells = _cells(pg.get_row(db, "order", o.id))  # type: ignore[arg-type]
    assert cells["material"][0] == "done" and cells["production"][0] == "done"
    assert cells["ship"] == ("doing", "출하 대기")  # 생산이 끝나면 출하 차례

    lot = db.scalar(select(PieceLot).where(PieceLot.job_id == job.id, PieceLot.item_id == box.id))
    assert lot is not None
    line = o.lines[0]
    sh = shipping.create_shipment(db, o, {line.id: line.qty})
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    db.flush()
    db.expire_all()
    row = pg.get_row(db, "order", o.id)
    assert row is not None and row.done and row.finished_on == sh.ship_date

    # 마감 전까지: 출하 끝난 발주서도 그달 마감 잠금 전까지 보인다
    keys = lambda show: {r.key for r in pg.board(db, pg.Filter(show=show))}  # noqa: E731
    assert row.key in keys("close") and row.key not in keys("open")
    db.add(MonthClose(month=f"{sh.ship_date:%Y-%m}", lock_at=clock.now()))
    db.flush()
    assert row.key not in keys("close") and row.key in keys("all")


def test_deadline_setting(db: Session) -> None:
    o, _job, _box = _order(db)
    o.due_date = clock.today()  # 오늘 납기: 생산(−1일)은 기한 지남, 출하(0일)는 주의
    db.flush()
    row = pg.get_row(db, "order", o.id)
    assert row is not None
    late = {c.stage: c.late for c in row.cells}
    assert late["production"] == "late" and late["ship"] == "warn" and row.late == "late"
    setting.set_value(db, pg.STAGE_DAYS, {"production": 0, "ship": 0, "material": 0})
    setting.set_value(db, pg.WARN_DAYS, 0)
    row = pg.get_row(db, "order", o.id)
    assert row is not None and {c.late for c in row.cells} == {"", "warn"}


def test_board_screen_and_log(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    o, job, _box = _order(db)
    board.quick_post(db, "job", job.id, "인쇄기 점검으로 반나절 밀림")
    html = ok(client, "/progress")
    assert o.code in html and "진행 현황" in html
    assert 'id="pg-refresh"' in html and 'hx-target="#results"' in html  # 열린 화면 자동 갱신
    ln = o.lines[0]
    qty = f'<span class="pg-qty">{ln.qty:,.0f}{ln.item.base_unit}</span>'
    assert qty in html  # 발주서 수량
    assert "무지 골판지 진행" in ok(client, "/progress?dept=production")
    assert o.code not in ok(client, "/progress?dept=design")
    # 필터를 바꾸면 목록 부분만 다시 그린다 (막힘·지연만 해제 → 500이던 것)
    part = client.get(
        "/progress?q=&customer=&owner=&dept=&show=close",
        headers={"HX-Request": "true", "HX-Target": "results"},
    )
    assert part.status_code == 200 and o.code in part.text and "pg-band" in part.text
    panel = ok(client, f"/progress/order-{o.id}")
    assert "인쇄기 점검으로 반나절 밀림" in panel  # Job 기록이 발주서 줄에 모인다
    assert job.code in panel
    assert f'<span class="pg-qty">{ln.qty:,.0f}{ln.item.base_unit}</span>' in panel

    sales_user = make_user(roles=("sales",))
    r = client.post(
        f"/progress/order-{o.id}/log",
        data={"content": "고객이 출하 하루 당겨 달래요", "to": f"user:{sales_user.id}"},
    )
    assert r.status_code == 200, r.text[:300]
    assert (
        "고객이 출하 하루 당겨 달래요" in r.text
        and "1명에게 알렸어요" in json.loads(r.headers["HX-Trigger"])["toast"]["message"]
    )
    # 12/28 게시판 통합: 진행 현황에서 쓴 글은 발주서 게시판 「진행」 글
    post = db.scalars(
        select(BoardPost).where(
            BoardPost.entity == "sales_order",
            BoardPost.entity_id == o.id,
            BoardPost.title == "고객이 출하 하루 당겨 달래요",
        )
    ).one()  # 생산 오더가 저절로 남긴 글도 있어 제목으로 찾는다 (12/31)
    assert post.category == "progress"
    note = db.scalar(
        select(Notification).where(
            Notification.kind == "progress_note",
            Notification.recipient_user_id == sales_user.id,
            Notification.channel == "in_app",
        )
    )
    assert note is not None and note.link == f"/progress?panel=/progress/order-{o.id}"
    # 빈 기록은 막는다
    assert client.post(f"/progress/order-{o.id}/log", data={"content": " "}).status_code == 422
    assert client.get("/progress/order-0").status_code == 404

    # 첨부: 게시판 글에 붙고 사내 누구나 받는다
    r = client.post(
        f"/progress/order-{o.id}/log",
        data={"content": "출하 사진"},
        files={"file": ("photo.txt", b"hello", "text/plain")},
    )
    assert "photo.txt" in r.text
    bf = db.scalar(
        select(BoardFile).join(BoardPost, BoardFile.post_id == BoardPost.id)
        .where(BoardPost.entity == "sales_order", BoardPost.entity_id == o.id)
    )  # fmt: skip
    assert bf is not None
    floor = login_as(("floor",), make_user)
    r = floor.get(f"/board/files/{bf.id}")
    assert r.status_code == 200 and r.content == b"hello"


def test_hint_owner() -> None:
    c = pg.Cell("design", "doing", "시안 컨펌 대기")
    pg._hint(c)
    assert c.dept_key == "sales" and "컨펌" in c.todo  # 고객 컨펌은 영업 차례
    c = pg.Cell("order", "blocked", "생산 확정 대기: 원지 미확약")
    pg._hint(c)
    assert c.dept_key == "sales" and "대기 이유" in c.todo
    c = pg.Cell("ship", "todo")
    pg._hint(c)
    assert c.todo == "" and c.dept_key == "shipping"


def test_handoff_notifications(db: Session, make_user: Callable[..., AppUser]) -> None:
    shipper = make_user(roles=("shipping",))
    planner = make_user(roles=("planning",))
    o, job, _box = _order(db)

    def sent_to(uid: int) -> list[str]:
        return [
            n.title
            for n in db.scalars(
                select(Notification).where(
                    Notification.kind == "progress_turn",
                    Notification.recipient_user_id == uid,
                    Notification.channel == "in_app",
                )
            )
        ]

    assert pg.notify_handoffs(db) == 0  # 처음 본 줄은 기억만
    assert pg.notify_handoffs(db) == 0  # 바뀐 게 없으면 다시 안 알린다
    finish_job(db, job)
    db.flush()
    db.expire_all()
    assert pg.notify_handoffs(db) > 0
    assert any(o.code in t and "출하 차례" in t for t in sent_to(shipper.id))
    assert sent_to(planner.id) == []  # 생산은 끝났다
    assert pg.notify_handoffs(db) == 0

    setting.set_value(db, pg.HANDOFF_NOTIFY, False)
    assert pg.notify_handoffs(db) == 0


def test_sales_rep_filter(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """영업 담당 필터 (12/18): 목록은 영업 권한자만, 고르면 그 사람이 작성한 건."""
    rep = make_user(roles=("sales",))
    planner = make_user(roles=("planning",))
    o, _job, _box = _order(db)
    o.created_by = rep.id
    db.flush()
    html = ok(client, "/progress")
    # 영업 담당 목록만 본다 (고객 번호와 사용자 번호가 같을 수 있다)
    owners = html.split('name="owner"')[1].split("</select>")[0]
    assert f'<option value="{rep.id}"' in owners and f'<option value="{planner.id}"' not in owners
    assert "내가 작성한 건" not in html  # 시스템 관리자는 영업 담당이 아니다
    assert o.code in ok(client, f"/progress?owner={rep.id}")
    assert o.code not in ok(client, f"/progress?owner={planner.id}")
    mine = login_as(("sales",), make_user)
    assert "내가 작성한 건" in ok(mine, "/progress")


def test_demo_has_two_or_more_rows_per_customer(db: Session) -> None:
    """데모 (12/18): 고객 3곳 모두 진행 현황에 2건 이상, 단계가 고루 보인다."""
    from collections import Counter

    from app.domain.old_demo import seed_old_demo as _seed
    from app.domain.progress.demo import seed_progress_demo

    log = _seed(db, master=False)
    assert any("[진행 현황]" in x for x in log)
    assert seed_progress_demo(db) == []  # 두 번 넣지 않는다
    rows = pg.board(db, pg.Filter(show="all"))
    per = Counter(r.customer.name for r in rows)
    assert all(per[c] >= 2 for c in ("데모 화장품", "데모 식품", "데모 전자")), per
    texts = {
        (r.customer.name, c.stage, c.state, c.text.split(" ")[0]) for r in rows for c in r.cells
    }
    assert ("데모 식품", "quote", "doing", "제출") in texts
    assert ("데모 식품", "die", "done", "판") in texts  # 견적 줄에 확정 판 구성
    assert ("데모 식품", "design", "doing", "의뢰") in texts  # 접수 대기
    assert ("데모 식품", "order", "doing", "1차") in texts
    assert ("데모 전자", "design", "doing", "시안") in texts  # 시안 컨펌 대기
    assert ("데모 전자", "quote", "doing", "작성") in texts
    assert any(
        r.customer.name == "데모 전자"
        and dict((c.stage, c.state) for c in r.cells)["ship"] == "doing"
        for r in rows
    )


def test_board_more_products_tooltip(client: TestClient, db: Session) -> None:  # noqa: F811
    """제품 3개 이상: 앞 2개만 보이고 「외 n」에 마우스를 올리면 전체 제품·수량"""
    w = b.world(db)
    bd = b.sheet(w, "S", "B골 양면 원단", 900, flute="FB")
    boxes = [
        b.product(
            w, f"여러 제품 {i}", steps=CORR, sheet_item=bd, print_method="none", blank=(700, 1000)
        )
        for i in range(3)
    ]
    o = b.order(w, [(bx, 1000 * (i + 1), 900) for i, bx in enumerate(boxes)], confirm_now=False)
    html = ok(client, "/progress")
    assert o.code in html
    assert 'class="pg-more"' in html and ">외 1</span>" in html
    tip = "&#10;".join(f"{bx.name} {1000 * (i + 1):,}EA" for i, bx in enumerate(boxes))
    assert tip in html  # 제품명 수량 (코드 없이)
    # 목록은 두 줄, 둘째 줄 끝에 「외 1」
    assert f">{boxes[1].name}</span>" in html and f"({boxes[1].code})" not in html
    assert f">{boxes[2].name}</span>" not in html


def test_preorder_cells_follow_each_step(db: Session) -> None:
    """견적 → 의뢰 접수 → 디자인 → 디자인 확정 → 목형 의뢰 → 판 구성·칼사이즈 → 목형 발주·입고."""
    from datetime import timedelta

    from app.core.auth.service import create_user
    from app.domain.masterdata import service as md
    from app.domain.masterdata.demo import seed_demo
    from app.domain.masterdata.models import Item, Layout, Partner
    from app.domain.production import die
    from app.domain.sales import request as rq

    seed_demo(db)
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    ins = db.scalar(select(Item).where(Item.code == "I001050005100"))
    assert box is not None and ins is not None
    q = sales.create_quote(db, {"customer_id": box.customer_id})
    l1 = sales.add_quote_line(db, q, box.id, tiers="1000")
    l2 = sales.add_quote_line(db, q, ins.id, tiers="1000")
    # 속지만 견적 ②에서 따로 판(독판, 임시 코드)을 지정 → 목형 의뢰로 목형실에 (12/24 분리)
    sales.designate_quote_layout(db, q, [(l2.id, l2.up, False)])
    sales.transition_quote(db, q, "send")
    r = rq.create_from_quote(db, q, [l1.id, l2.id], {"due_date": clock.today() + timedelta(30)})

    def cell(stage: str) -> tuple[str, str]:
        db.flush()
        db.expire_all()
        row = pg.get_row(db, "quote", q.id)
        assert row is not None
        return _cells(row)[stage]

    assert cell("design") == ("doing", "의뢰 접수 대기")
    rq.accept(db, r)
    assert cell("design") == ("doing", "디자인 작업 시작 전")  # '확정 0/0'이던 것
    u = create_user(db, "pg-designer", "디자이너", "test-password-1", roles=("design",))
    designs = rq.start_design_work(db, r, u.id)
    for d in designs:
        sales.send_proof(db, d)
        sales.reply_proof(db, d, "confirmed", replied_by="고객")
    assert cell("design") == ("doing", "디자인 확정 전 2")  # 컨펌 뒤 인쇄 사양 확정까지
    for d in designs:
        sales.fix_design(db, d)
    assert cell("design") == ("done", "확정 2/2")

    assert pg.layouts_of(db, [r.id]) == []  # 디자인 의뢰에는 판이 없다
    mr = rq.create_dieline_request(db, q, [l2.id], {"due_date": clock.today() + timedelta(30)})
    rq.submit(db, mr)
    rq.accept(db, mr)
    (lay,) = pg.layouts_of(db, [mr.id])  # 속지 독판 (목형 의뢰의 판 = 목형 발주 대상)
    base = db.get(Layout, l1.layout_id)
    assert base is not None
    if base.status == "draft":
        md.confirm_layout(db, base)
    assert cell("die")[1].startswith("판 구성 확정 1/2")
    md.confirm_layout(db, lay)
    assert cell("die") == ("doing", "목형 발주 전 1")
    partner = db.scalars(select(Partner).where(Partner.kind.in_(("outsource", "both")))).first()
    assert partner is not None
    task = die.order_die(db, lay, partner_id=partner.id, cost=D(100000))
    assert cell("die") == ("doing", "목형 입고 대기 1")
    die.complete_die(db, task)
    state, text = cell("die")
    assert state == "done" and text.endswith("목형 있음")
