"""판 구성 목형실 수정 → 영업 확인 (12/15).

목형실은 품목 구성을 바꾸지 못하고 조·칼사이즈·시트 크기만 고친다.
확정하면 견적·의뢰에서 온 값과 달라진 내용을 남기고 영업에 알린다. 영업은 견적·의뢰에서 확인한다.
"""

from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.models import AppUser
from app.core.notify import Notification
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item, Layout
from app.domain.production import die
from app.domain.sales import request as rq
from app.domain.sales import service as svc
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db
BOX, INSERT = "F001050002300", "I001050005100"
HX = {"HX-Request": "true", "HX-Target": "layout-body"}


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _quote_layout(db: Session, q: Quote) -> None:
    """견적 ②에서 견적 줄을 모두 한 묶음(A)으로: 이 견적의 판 구성(임시 코드)이 생긴다."""
    svc.compose_quote(db, q, [svc.ComposeRow(ln.id, ln.up, group="A") for ln in q.lines])


def _solo_layout(db: Session) -> tuple[Quote, Layout]:
    """견적 → 의뢰: 견적에서 지정한 속지 판 구성(임시 코드)이 의뢰에 붙는다."""
    seed_demo(db)
    seed_sales_demo(db)
    box, insert = _item(db, BOX), _item(db, INSERT)
    q = svc.create_quote(db, {"customer_id": box.customer_id})
    svc.add_quote_line(db, q, box.id, tiers="1000")
    svc.add_quote_line(db, q, insert.id, tiers="1000")
    rows = [svc.ComposeRow(ln.id, ln.up, group="A" * (ln.item_id == insert.id)) for ln in q.lines]
    svc.compose_quote(db, q, rows)
    q.created_by = db.scalar(select(AppUser.id).order_by(AppUser.id).limit(1))
    req = rq.create_from_quote(db, q, [ln.id for ln in q.lines], {"due_date": q.valid_until})
    (lay,) = [lay for lay in die.summary_for_request(db, req)["layouts"] if lay.quote_id == q.id]
    return q, lay


def test_mold_edits_then_sales_ack(client: TestClient, db: Session) -> None:  # noqa: F811
    q, lay = _solo_layout(db)
    (ln,) = lay.lines
    up0, sheet0 = ln.up, (lay.sheet_length or 0, lay.sheet_width or 0)
    assert lay.origin is None and lay.changes is None

    # 품목 구성은 못 바꾼다 (넣기·빼기 없음)
    page = ok(client, f"/masterdata/layouts/{lay.id}")
    assert "/lines/" + str(ln.id) + "/delete" not in page and "넣기" not in page
    assert f"/masterdata/layouts/{lay.id}/blank" in page
    assert client.post(f"/masterdata/layouts/{lay.id}/lines", data={}).status_code in (404, 405)

    # 조·칼사이즈·시트 크기는 고친다
    r = client.post(
        f"/masterdata/layouts/{lay.id}/lines/{ln.id}", data={"up": str(up0 + 1)}, headers=HX
    )
    assert r.status_code == 200
    r = client.post(
        f"/masterdata/layouts/{lay.id}/blank",
        data={"blank_length": "300.5", "blank_width": "200"},
        headers=HX,
    )
    assert r.status_code == 200
    db.refresh(lay)  # 칼사이즈는 판에 하나 (12/24)
    assert lay.blank_length == D("300.5") and lay.blank_confirmed_at is None
    assert lay.effective_area == md.knife_area(lay)
    sheet_type = lay.layout_type
    data = {
        "name": lay.name,
        "sheet_length": str(sheet0[0] + 10),
        "sheet_width": str(sheet0[1]),
        "liner_length": str(lay.liner_length or ""),
        "liner_width": str(lay.liner_width or ""),
        "layout_type": "mixed",  # 목형실은 유형을 못 바꾼다 (무시)
    }
    assert client.post(f"/masterdata/layouts/{lay.id}", data=data, headers=HX).status_code == 200
    db.refresh(lay)
    assert lay.sheet_length == sheet0[0] + 10 and lay.layout_type == sheet_type
    assert lay.origin is not None
    page = ok(client, f"/masterdata/layouts/{lay.id}?tab=lines")
    assert "확정하면 이 내용을 영업에 알려요" in page

    # 확정하면 바뀐 내용을 남기고 영업에 알린다
    md.confirm_layout(db, lay)
    assert lay.blank_confirmed_at is not None  # 판 구성 확정 = 칼사이즈도 확정 (12/22)
    changes = lay.changes or []
    assert any(f"조 {up0} → {up0 + 1}" in c for c in changes)
    assert any("칼사이즈" in c and "300.5×200" in c for c in changes)
    assert any(f"시트 {sheet0[0]}×{sheet0[1]} → {sheet0[0] + 10}×{sheet0[1]}" in c for c in changes)
    note = db.scalar(
        select(Notification).where(
            Notification.entity == "layout", Notification.entity_id == lay.id
        )
    )
    assert note is not None and note.recipient_user_id == q.created_by

    # 영업: 견적 화면에 알림, 확인하면 사라진다
    page = ok(client, f"/sales/quotes/{q.id}?step=2")
    assert "목형실이 판 구성을 바꿨어요" in page and lay.code in page
    r = client.post(
        f"/masterdata/layouts/{lay.id}/ack-changes",
        data={"next": f"/sales/quotes/{q.id}?step=2"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith(f"/sales/quotes/{q.id}")
    db.refresh(lay)
    assert lay.changes_ack_at is not None
    assert "목형실이 판 구성을 바꿨어요" not in ok(client, f"/sales/quotes/{q.id}?step=2")
    assert "영업 확인" in ok(client, f"/masterdata/layouts/{lay.id}?tab=lines")

    # 확정 뒤 다시 고치면 다시 영업 확인
    md.update_layout_line(db, lay, ln, up0)
    assert lay.changes_ack_at is None and not any("조" in c for c in lay.changes or [])


def test_no_changes_no_notice(db: Session) -> None:
    q, lay = _solo_layout(db)
    md.confirm_layout(db, lay)
    assert lay.changes is None and svc.unacked_layout_changes(db, q) == []


def test_quote_shows_changes_and_reopen_after_design_and_mold(
    client: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """디자인·목형에서 고쳐 확정하면 (12/22): 제출 견적 어느 단계에서나 맨 위에 바뀐 내용과
    '다시 작성', 다시 작성하면 ③ 계산으로, '모두 다시 산출'하면 알림이 사라진다."""
    from datetime import timedelta

    from app.core import clock
    from app.core.auth.service import create_user
    from app.domain.progress import service as pg

    seed_demo(db)
    box, insert = _item(db, BOX), _item(db, INSERT)
    q = svc.create_quote(db, {"customer_id": box.customer_id})
    l1 = svc.add_quote_line(db, q, box.id, tiers="1000")
    l2 = svc.add_quote_line(db, q, insert.id, tiers="1000")
    _quote_layout(db, q)
    svc.transition_quote(db, q, "send")
    r = rq.create_from_quote(db, q, [l1.id, l2.id], {"due_date": clock.today() + timedelta(30)})
    rq.accept(db, r)
    u = create_user(db, "dz-q", "디자이너", "test-password-1", roles=("design",))
    for d in rq.start_design_work(db, r, u.id):
        d.front_colors = (d.front_colors or 0) + 1  # 디자인에서 도수를 바꿔 확정
        svc.send_proof(db, d)
        svc.reply_proof(db, d, "confirmed", replied_by="고객")
        svc.fix_design(db, d)
    assert pg.layouts_of(db, [r.id]) == []  # 디자인 의뢰에는 판이 없다 (12/24 분리)
    db.refresh(l1)
    lay = l1.layout
    assert lay is not None
    md.update_layout_blank(db, lay, "301", "201")  # 목형실 칼사이즈 변경
    md.confirm_layout(db, lay)
    db.flush()

    for step in ("", "?step=2", "?step=4"):
        page = ok(client, f"/sales/quotes/{q.id}{step}")
        assert 'id="quote-stale"' in page and "디자인·목형에서 바뀐 내용" in page
        assert (
            f'action="/sales/quotes/{q.id}/reopen"' in page
            and "목형실이 판 구성을 바꿨어요" in page
        )
    r = client.post(f"/sales/quotes/{q.id}/reopen", follow_redirects=False)
    assert r.status_code == 303 and "step=3" in r.headers["location"]
    page = ok(client, f"/sales/quotes/{q.id}?step=3")
    assert "모두 다시 산출" in page and f"/sales/quotes/{q.id}/lines/{l1.id}/refresh" in page
    r = client.post(f"/sales/quotes/{q.id}/refresh", headers=HX)
    assert r.status_code == 200
    db.expire_all()
    assert not any(svc.stale_reasons(ln) for ln in q.lines)
    assert 'id="quote-stale"' not in ok(client, f"/sales/quotes/{q.id}?step=3")
