"""디자인 의뢰 → 디자인 작업 (12/15).

의뢰 화면: 디자인부는 접수·보완 요청, 접수 뒤 '디자인 작업 시작' 또는 '디자인 작업 없이 완료'만.
정보 수정·제품 더하기/빼기·판 구성 만들기는 없다.
디자인 작업: 발송 기록 대신 진행 현황 로그, 고객 컨펌은 따로. 디자인비·청구는 영업만.
"""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.models import AppUser
from app.core.errors import BusinessError
from app.domain.board import service as board
from app.domain.board.models import BoardFile, BoardPost
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item
from app.domain.sales import request as rq
from app.domain.sales import service as svc
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, DesignRequest
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX, INSERT = "F001050002300", "I001050005100"


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _submitted(db: Session) -> DesignRequest:
    seed_demo(db)
    seed_sales_demo(db)
    for d in db.scalars(select(Design)):  # 데모 디자인은 닫아 둔다 (제품마다 열린 작업 하나)
        d.status = "stopped"
    box = _item(db, BOX)
    q = svc.create_quote(db, {"customer_id": box.customer_id})
    svc.add_quote_line(db, q, box.id, tiers="1000")
    svc.add_quote_line(db, q, _item(db, INSERT).id, tiers="1000")
    req = rq.create_from_quote(db, q, [ln.id for ln in q.lines], {"due_date": q.valid_until})
    assert req.status == "submitted"  # 견적에서 의뢰하면 바로 접수 대기 (12/15)
    return req


def _designer(db: Session) -> int:
    choices = rq.designer_choices(db)
    assert choices
    return choices[0][0]


def test_request_screen_accept_then_start_design(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    make_user(roles=("design",))  # 담당자 후보 (빈 DB에서도 고를 사람이 있게)
    req = _submitted(db)
    page = ok(client, f"/sales/requests/{req.id}")
    # 의뢰에서는 담당자 지정·접수만 (12/15): 보완 요청·작업 없이 완료·변경 확인은 없다
    assert "접수 (디자인 작업)" in page and 'name="designer_id" required' in page
    for gone in ("디자인 작업 없이 완료", "보완할 내용", f"/sales/requests/{req.id}/ack"):
        assert gone not in page
    for action in ("done", "return", "ack", "confirm"):
        assert client.post(f"/sales/requests/{req.id}/{action}").status_code == 404
    # 제출 뒤에는 의뢰 정보를 고치지 못한다, 제품 더하기·빼기·판 구성 만들기 없음
    assert "의뢰 정보는 작성·보완 요청 상태에서 영업만 고쳐요" in page
    for gone in (
        "판 구성 만들기",
        f"/sales/requests/{req.id}/items",
        "제품 더하기",
        "견적 줄 연결",
    ):
        assert gone not in page
    r = client.post(f"/sales/requests/{req.id}", data={"title": "x"})
    assert r.status_code == 422

    # 접수 = 담당자 지정(필수) + 디자인 작업 시작
    assert client.post(f"/sales/requests/{req.id}/accept").status_code == 422
    db.refresh(req)
    assert req.status == "submitted"
    who = _designer(db)
    r = client.post(
        f"/sales/requests/{req.id}/accept", data={"designer_id": str(who)}, follow_redirects=False
    )
    assert r.status_code == 303
    db.refresh(req)
    assert req.status == "working"  # 접수 + 디자인 작업 시작 → 작업 (12/24: 의뢰를 닫지 않는다)
    designs = rq.designs_of(db, req)
    assert all(designs[ri.id] for ri in req.items)
    d = designs[req.items[0].id][0]
    assert d.logs and "열림" in d.logs[-1].content
    assert req.designer_id == who and d.designer_id == who
    assert d.code in ok(client, f"/sales/requests/{req.id}")


def test_finish_without_design(db: Session) -> None:
    req = _submitted(db)
    rq.finish(db, req)  # 제출된 의뢰를 바로 (접수 + 확정)
    assert req.status == "confirmed" and not any(rq.designs_of(db, req).values())


def test_design_progress_log_and_confirm(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    req = _submitted(db)
    owner = make_user(roles=("design",))
    (d, *_) = rq.accept_and_start(db, req, owner.id)
    page = ok(client, f"/sales/designs/{d.id}")
    assert "게시판" in page and "발송 기록" not in page and "컨펌 기록" in page
    # 진행 현황은 탭으로 나눔 (12/28): 컨펌 기록은 작업 탭 아래 [컨펌 기록]
    # 목형 작업처럼 한 화면 (12/28): 탭·아래 고정 버튼 없이 카드 안 버튼, 진행 현황은 맨 아래
    assert "?tab=log" not in page and "data-foot-save" not in page
    assert 'type="submit">컨펌 기록' in page and page.index("고객 컨펌") < page.index(
        'id="activity"'
    )
    # 컨펌한 고객 담당자 = 고객 정보의 담당에서 고르기, 기본은 의뢰의 고객 담당자 (12/28)
    cf = page[page.index('id="cf-by"') :].split("</select>")[0]
    assert 'name="confirmed_by_name" required' in cf and "<option" in cf
    if req.contact_name:
        assert f'value="{req.contact_name}" selected' in cf
    # 게시판 통합 (12/28): 디자인 작업 게시판은 사내 누구나 바로 쓴다 (처리는 담당자·디자인리더만)
    quick = 'action="/board/quick"'
    other = make_user(roles=("design",))
    as_other = login_as(("design",), lambda roles: other)
    assert quick in as_other.get(f"/sales/designs/{d.id}").text
    sales = login_as(("sales",), make_user)
    assert quick in sales.get(f"/sales/designs/{d.id}").text
    r = sales.post(
        "/board/quick",
        data={"entity": "design", "entity_id": str(d.id), "depts": ["design"],
              "content": "고객이 로고 크기 줄여 달라고 함", "next": f"/sales/designs/{d.id}"},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and d.status != "confirmed", r.text[-300:]  # 컨펌 전
    mine = login_as(("design",), lambda roles: owner)
    r = mine.post(
        f"/activity/design/{d.id}",
        data={"content": "1차 시안 메일 발송"},
        files={"file": ("draft1.pdf", b"%PDF-1.4 test", "application/pdf")},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith(f"/sales/designs/{d.id}")
    posts = board.posts_for(db, "design", d.id)
    assert [p.title for p in posts][:2] == ["1차 시안 메일 발송", "고객이 로고 크기 줄여 달라고 함"]
    draft = db.scalar(
        select(BoardFile).join(BoardPost, BoardFile.post_id == BoardPost.id)
        .where(BoardPost.entity == "design", BoardPost.entity_id == d.id)
    )  # fmt: skip
    assert draft is not None
    page = ok(client, f"/sales/designs/{d.id}")
    assert "1차 시안 메일 발송" in page and "고객이 로고 크기 줄여 달라고 함" in page
    assert mine.post(f"/activity/design/{d.id}", data={"content": " "}).status_code == 422

    # 고객 컨펌: 파일을 안 올리면 마지막 파일이 컨펌본
    assert client.post(f"/sales/designs/{d.id}/confirm", data={}).status_code == 422
    r = client.post(
        f"/sales/designs/{d.id}/confirm",
        data={"confirmed_by_name": "김담당", "note": "메일 회신"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.refresh(d)
    assert d.status == "confirmed" and d.confirmed_by_name == "김담당"
    assert d.confirmed_file_id == draft.file_id  # 게시판에 마지막으로 올린 파일
    assert d.logs[0].kind == "confirm" and "김담당" in d.logs[0].content
    page = ok(client, f"/sales/designs/{d.id}")
    assert "컨펌본" in page and "draft1.pdf" in page
    assert client.get(f"/sales/designs/{d.id}/files/{draft.file_id}").status_code == 200
    assert client.get(f"/board/files/{draft.id}").status_code == 200

    # 디자인 확정: 디자인비를 남기고, 품목 인쇄 사양도 디자인 버전 값으로 확정
    d.front_colors = (d.item.front_colors or 0) + 1
    item = d.item
    assert item.print_confirmed_at is None
    r = client.post(
        f"/sales/designs/{d.id}/fix", data={"design_fee": "150,000"}, follow_redirects=False
    )
    assert r.status_code == 303
    db.refresh(d)
    assert d.status == "fixed" and d.design_fee == 150000
    assert item.print_confirmed_at is not None and item.front_colors == d.front_colors
    assert item.print_confirm_reason and d.code in item.print_confirm_reason
    contents = [lg.content for lg in d.logs]
    assert "디자인 확정" in contents and any("디자인비 150,000원" in c for c in contents)
    # 확정 뒤에도 게시판에 남긴다 (12/28)
    r = mine.post(
        f"/activity/design/{d.id}", data={"content": "인쇄 뒤 고객 만족"}, follow_redirects=False
    )
    assert r.status_code == 303
    assert any(p.title == "인쇄 뒤 고객 만족" for p in board.posts_for(db, "design", d.id))

    # 청구는 영업이 견적·수주 준비비에서 (12/24), 디자인비 금액은 확정 때 남긴 값 그대로
    designer = login_as(("design",), make_user)
    page = ok(designer, f"/sales/designs/{d.id}")
    assert "청구 방식은 영업이 견적·수주의 준비비에서" in page
    r = designer.post(f"/sales/designs/{d.id}/fee", data={"design_fee": "1"})
    assert r.status_code >= 400
    db.refresh(d)
    assert d.design_fee == 150000


def test_request_designer(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """영업이 디자인 담당자를 요청하면 접수 때 디자인 버전 담당이 된다 (12/15)."""
    seed_demo(db)
    seed_sales_demo(db)
    for d in db.scalars(select(Design)):
        d.status = "stopped"
    designer = make_user(roles=("design",))
    sales_only = make_user(roles=("sales",))
    assert designer.id in {i for i, _ in rq.designer_choices(db)}
    box = _item(db, BOX)
    q = svc.create_quote(db, {"customer_id": box.customer_id})
    svc.add_quote_line(db, q, box.id, tiers="1000")
    page = ok(client, f"/sales/quotes/{q.id}?step=4")
    assert 'name="designer_id"' in page and designer.name in page
    with pytest.raises(BusinessError, match="디자인 작업 권한"):
        rq.create_from_quote(db, q, [q.lines[0].id], {"designer_id": str(sales_only.id)})
    r = client.post(
        f"/sales/requests/from-quote/{q.id}",
        data={
            "line": str(q.lines[0].id),
            "designer_id": str(designer.id),
            "due_date": "2027-01-10",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    req = rq.active_request_of_quote(db, q.id)
    assert req is not None and req.designer_id == designer.id
    assert f"요청 디자인 담당 {designer.name}" in ok(client, f"/sales/requests/{req.id}")
    with pytest.raises(BusinessError, match="담당자를 골라"):
        rq.accept_and_start(db, req, None)
    (d,) = rq.accept_and_start(db, req, req.designer_id)  # 기본값 = 영업이 요청한 담당
    assert d.designer_id == designer.id
    assert f"<dt>디자인 담당</dt><dd>{designer.name}</dd>" in ok(client, f"/sales/designs/{d.id}")


def test_request_title_defaults_to_product_name(client: TestClient, db: Session) -> None:  # noqa: F811
    seed_demo(db)
    seed_sales_demo(db)
    for d in db.scalars(select(Design)):
        d.status = "stopped"
    box, insert = _item(db, BOX), _item(db, INSERT)
    q = svc.create_quote(db, {"customer_id": box.customer_id})
    svc.add_quote_line(db, q, box.id, tiers="1000")
    svc.add_quote_line(db, q, insert.id, tiers="1000")
    req = rq.create_from_quote(db, q, [q.lines[0].id], {"title": "  ", "due_date": q.valid_until})
    assert req.title == f"{box.name}-의뢰"
    req.status = "stopped"
    two = rq.create_from_items(db, box.customer_id, [box.id, insert.id])  # 제품에서: 작성 상태
    assert two.title == f"{box.name} 외 1개-의뢰"
    rq.update_request(db, two, {"title": "설 선물세트"})
    assert two.title == "설 선물세트"
    rq.update_request(db, two, {"title": None})  # 다시 비우면 다시 채운다
    assert two.title == f"{box.name} 외 1개-의뢰"


def test_design_list_mine_and_all(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    req = _submitted(db)
    other = make_user(roles=("design",))
    (d, *_) = rq.accept_and_start(db, req, other.id)
    # 기본 = 나에게 할당된 작업만, '전체'면 다 보인다 (디자인 작업 권한이 있을 때)
    mine = ok(client, "/sales/designs")
    assert d.code not in mine and "내 작업" in mine and "다른 사람 작업은 '전체'에서" in mine
    page = ok(client, "/sales/designs?who=all")
    assert d.code in page and other.name in page
    # 탭 지표도 같은 범위로 세고, 링크에 담당 필터를 붙인다
    stats_all = page.split('class="seg list-filter"')[1].split("</nav>")[0]  # 목록 위 필터
    assert "who=all" in stats_all and "who=mine" not in stats_all
    assert "who=mine" in ok(client, "/ui/stats/tab?t=/sales/designs")
    # 담당자로 로그인하면 기본 목록에 자기 작업이 보인다
    as_other = login_as(("design",), lambda roles: other)
    assert d.code in as_other.get("/sales/designs").text
