"""고객 발주 전체 취소 화면 (12/18): 확인 팝업 → 생산리더 승인
요청, 영업리더 알림, 승인 화면에 영향."""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.models import AppUser
from app.core.notify import Notification
from app.domain.production.models import ChangeRequest
from app.domain.sales import release
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, ok  # noqa: F401
from tests.service.test_release import _confirm_insert, _order, ready_specs

pytestmark = pytest.mark.db


def test_cancel_popup_request_and_approve(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    lead = make_user(roles=("sales", "sales_lead"))
    assert seed_sales_demo(db)
    ready_specs(db)
    o = _order(db)
    page = ok(client, f"/sales/orders/{o.id}")
    assert f"/sales/orders/{o.id}/cancel-check" in page and "data-ui-modal" in page
    _confirm_insert(db)
    release.confirm_and_release(db, o)

    pop = ok(client, f"/sales/orders/{o.id}/cancel-check")
    assert "취소하면 일어나는 일" in pop and "cancel-request" in pop
    assert "위 내용을 확인했어요" in pop and "생산리더 승인" in pop
    # 생산 확정한 고객 발주는 바로 취소 안 됨
    r = client.post(f"/sales/orders/{o.id}/cancel", data={"reason": "x"})
    assert r.status_code >= 400 and "생산리더 승인" in r.text and o.status == "confirmed"

    r = client.post(
        f"/sales/orders/{o.id}/cancel-request",
        data={"reason": "고객 사정", "confirm": "on"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and o.status == "confirmed"
    cr = db.scalar(select(ChangeRequest).where(ChangeRequest.kind == "cancel_order"))
    assert cr is not None and cr.status == "pending"
    # 영업리더 알림 (영향 포함)
    note = db.scalar(
        select(Notification).where(
            Notification.kind == "order.cancel_info", Notification.recipient_user_id == lead.id
        )
    )
    assert note is not None and "영향" in (note.body or "")
    assert "고객 발주 취소 승인 대기" in ok(client, f"/sales/orders/{o.id}")
    assert "취소 영향" in ok(client, f"/board/change/{cr.id}")  # 게시판 변경 요청 글 (12/25)

    r = client.post(f"/production/changes/{cr.id}/approve", data={"note": ""})
    assert r.status_code in (200, 303) and cr.status == "approved" and o.status == "cancelled"
