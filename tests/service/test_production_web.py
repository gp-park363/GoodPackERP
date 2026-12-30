"""M3 화면: Job·발주·입고 화면과 협력사 포털 회신 (발주 → 포털 회신 → 편성 가능일 → 일정 변경)."""

from collections.abc import Callable, Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.domain.masterdata.models import Partner
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, StockLot
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job
from app.domain.sales.demo import seed_sales_demo
from app.web.portal.main import app as portal_app
from tests.service.test_auth import csrf_of, login
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


@pytest.fixture
def m3(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    return client


@pytest.fixture
def portal(
    m3: TestClient, db: Session, make_user: Callable[..., AppUser]
) -> Iterator[tuple[TestClient, PurchaseOrder]]:
    """발주를 테스트 협력사(커밋된) 것으로 바꾸고, 그 소속 사용자로 포털에 로그인한다."""
    user = make_user(roles=("partner_work",), partner=True)
    po = db.scalar(select(PurchaseOrder))
    assert po is not None and user.partner_id
    po.partner_id = user.partner_id
    db.flush()

    def override() -> Iterator[Session]:
        sp = db.begin_nested()
        try:
            yield db
            if sp.is_active:
                sp.commit()
        except Exception:
            if sp.is_active:
                sp.rollback()
            raise

    c = TestClient(portal_app)
    login(c, user)
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    portal_app.dependency_overrides[get_db] = override
    yield c, po
    portal_app.dependency_overrides.pop(get_db, None)


def test_m3_screens_open(m3: TestClient, db: Session) -> None:
    job, po = db.scalar(select(Job)), db.scalar(select(PurchaseOrder))
    assert job and po
    jobs = ok(m3, "/production/jobs")
    assert job.code in jobs and "자재 확약 대기" in jobs
    detail = ok(m3, f"/production/jobs/{job.id}")
    assert "판배열" in detail and "자재 소요" in detail and "시트 자재" in detail
    assert po.code in ok(m3, "/purchase/orders?view=open")
    page = ok(m3, f"/purchase/orders/{po.id}")
    assert "회신 대리 입력" in page and job.code in page
    ok(m3, "/purchase/receiving")
    order_jobs = ok(m3, f"/sales/orders/{job.order_id}?tab=jobs")
    assert f'href="/production/jobs/{job.id}"' in order_jobs
    nav = ok(m3, "/production/jobs")
    assert 'href="/purchase/sheets"' in nav  # 자재구매 메뉴 (12/16 원지·원단 먼저)
    assert "발주 확인" in ok(m3, "/todo")


def test_proxy_reply_and_receive(m3: TestClient, db: Session) -> None:
    po = db.scalar(select(PurchaseOrder))
    assert po is not None
    today = clock.today()
    for ln in po.lines:
        r = m3.post(
            f"/purchase/orders/{po.id}/lines/{ln.id}/reply",
            data={
                "kind": "accept",
                "method": "phone",
                "qty-1": str(int(ln.qty)),
                "date-1": (today + timedelta(days=3)).isoformat(),
            },
            follow_redirects=False,
        )
        assert r.status_code == 303, r.text[:300]
        assert ln.status == "confirmed" and ln.replies[-1].is_proxy
    job = db.scalar(select(Job))
    assert job is not None and job.ready_date == today + timedelta(days=4)
    receiving = ok(m3, "/purchase/receiving")
    assert po.code in receiving
    d = po.lines[0].deliveries[0]
    code = mat.delivery_code(db, d)
    assert code in receiving
    # 납품 라벨 바코드 스캔 → 그 납품만
    scanned = ok(m3, f"/purchase/receiving?scan={code}")
    assert f"/purchase/receiving/{d.id}" in scanned
    assert f"/purchase/receiving/{po.lines[1].deliveries[0].id}" not in scanned
    assert "찾을 수 없어요" in ok(m3, "/purchase/receiving?scan=PO-X-1-1")
    r = m3.post(
        f"/purchase/receiving/{d.id}",
        data={"qty": str(int(d.qty)), "received_on": today.isoformat()},
        follow_redirects=False,
    )
    assert r.status_code == 303 and d.status == "received"
    assert "이미 입고된 납품" in ok(m3, f"/purchase/receiving?scan={code}")
    lot = db.scalar(select(StockLot))
    assert lot is not None
    label = ok(m3, f"/shipping/lots/{lot.id}/label")
    assert 'class="barcode"' in label and lot.lot_no in label
    assert 'class="barcode"' in ok(m3, f"/production/jobs/{job.id}/print")


def test_portal_reply_flow(portal: tuple[TestClient, PurchaseOrder], db: Session) -> None:
    c, po = portal
    today = clock.today()
    assert "회신할 발주" in ok(c, "/")
    assert po.code in ok(c, "/po")
    page = ok(c, f"/po/{po.id}")
    assert "수락하고 일정 확약" in page and "단가" in page  # 자기 단가는 보인다 (미결 11 기본값)
    assert po.viewed_at is not None and po.lines[0].status == "received"  # 열람 = 수신
    line, liner = po.lines
    half = int(line.qty) // 2
    r = c.post(
        f"/po/{po.id}/lines/{line.id}/accept",
        data={
            "qty-1": str(half),
            "date-1": (today + timedelta(days=10)).isoformat(),
            "qty-2": str(int(line.qty) - half),
            "date-2": (today + timedelta(days=12)).isoformat(),
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and len(line.deliveries) == 2
    bad = c.post(
        f"/po/{po.id}/lines/{liner.id}/accept",
        data={"qty-1": "1", "date-1": today.isoformat()},
        headers={"HX-Request": "true"},
    )
    assert bad.status_code == 422  # 수량 합이 발주 수량과 다르다
    c.post(
        f"/po/{po.id}/lines/{liner.id}/accept",
        data={"qty-1": str(int(liner.qty)), "date-1": (today + timedelta(days=8)).isoformat()},
    )
    job = db.scalar(select(Job))
    assert job is not None and job.ready_date == today + timedelta(days=13)
    d = line.deliveries[1]
    r = c.post(
        f"/po/{po.id}/lines/{line.id}/deliveries/{d.id}/change",
        data={"new_date": (today + timedelta(days=19)).isoformat(), "reason": "원지 수급 지연"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and job.expected_done and job.due_date
    assert job.expected_done > job.due_date  # 납기 위험
    r = c.post(
        f"/po/{po.id}/lines/{line.id}/deliveries/{line.deliveries[0].id}/ship",
        data={"shipped_on": today.isoformat(), "vehicle": "12가3456"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and line.status == "shipped"
    d = line.deliveries[0]
    label = ok(c, f"/po/{po.id}/lines/{line.id}/deliveries/{d.id}/label")
    assert 'class="barcode"' in label and mat.delivery_code(db, d) in label


def test_portal_isolation(portal: tuple[TestClient, PurchaseOrder], db: Session) -> None:
    """다른 협력사 발주는 '없음'으로 보인다 (404), 내부 화면은 포털에 없다."""
    c, _ = portal
    v5 = db.scalar(select(Partner).where(Partner.code == "V0005"))
    assert v5 is not None
    po2 = PurchaseOrder(code="PO-OTHER", partner_id=v5.id, status="sent")
    db.add(po2)
    db.flush()
    assert c.get(f"/po/{po2.id}").status_code == 404
    assert c.post(f"/po/{po2.id}/lines/1/reject", data={"reason": "x"}).status_code == 404
    assert c.get("/purchase/orders").status_code == 404


def test_planning_proxy_reply_only(
    m3: TestClient, db: Session, make_user: Callable[..., AppUser]
) -> None:
    """생산관리: 공급사 회신·일정 변경 대리 입력만 (12/16). 발주서 수정·조정 승인은 구매."""
    from tests.service.test_masterdata_web import login_as

    po = db.scalar(select(PurchaseOrder))
    assert po is not None and po.status == "sent"
    ln = po.lines[0]
    planner = login_as(("planning",), make_user)
    page = ok(planner, f"/purchase/orders/{po.id}")
    assert "회신 대리 입력" in page and f"/lines/{ln.id}/approve" not in page
    today = clock.today()
    r = planner.post(
        f"/purchase/orders/{po.id}/lines/{ln.id}/reply",
        data={
            "kind": "accept",
            "method": "phone",
            "qty-1": str(int(ln.qty)),
            "date-1": (today + timedelta(days=3)).isoformat(),
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text[:300]
    assert ln.status == "confirmed" and ln.replies[-1].is_proxy
    d = ln.deliveries[0]
    r = planner.post(
        f"/purchase/orders/{po.id}/deliveries/{d.id}/change",
        data={
            "new_date": (today + timedelta(days=5)).isoformat(),
            "reason": "지연",
            "method": "phone",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and d.confirmed_date == today + timedelta(days=5)
    assert planner.post(f"/purchase/orders/{po.id}/lines/{ln.id}/approve").status_code == 403
    assert planner.post(f"/purchase/orders/{po.id}/cancel").status_code == 403


def test_wo_outsource_change_screens(
    m3: TestClient, db: Session, make_user: Callable[..., AppUser]
) -> None:
    """생산관리: Job 화면에서 외주 변경 요청 → 영업(고객 발주
    담당) 공정 조정 승인에서 승인 (12/18)."""
    from app.domain.mes import service as mes
    from app.domain.mes.models import OutsourceOrder
    from app.domain.production import changes
    from app.domain.production.models import WorkOrder
    from tests.service.test_masterdata_web import login_as

    job = db.scalar(select(Job))
    assert job is not None
    wo = next(w for w in job.work_orders if w.process_code == "OP02" and w.is_outsourced)
    old = mes.os_of(db, wo)
    planner = login_as(("planning",), make_user)
    page = ok(planner, f"/production/jobs/{job.id}")
    assert f"/wo/{wo.id}/outsource" in page and "자체 생산" in page
    r = planner.post(
        f"/production/jobs/{job.id}/wo/{wo.id}/outsource",
        data={"target": "inhouse", "reason": "사내 코팅기 여유"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    (cr,) = [c for c in changes.pending(db, order_id=job.order_id) if c.kind == "wo_outsource"]
    assert "영업 승인 대기" in ok(planner, f"/production/jobs/{job.id}")

    sales = login_as(("sales",), make_user)
    assert cr.summary in ok(sales, f"/board/change/{cr.id}")  # 게시판 변경 요청 글 (12/25)
    r = m3.post(f"/sales/changes/{cr.id}/approve", follow_redirects=False)  # 관리자
    assert r.status_code == 303 and cr.status == "approved"
    db.refresh(wo)
    assert not db.get(WorkOrder, wo.id).is_outsourced  # type: ignore[union-attr]
    if old is not None:
        assert db.get(OutsourceOrder, old.id).status == "cancelled"  # type: ignore[union-attr]


def test_outsource_detail_change_request(
    m3: TestClient, db: Session, make_user: Callable[..., AppUser]
) -> None:
    """외주 발주 화면에서 외주처 변경·자체 생산 요청 → 그 화면으로 돌아와 승인 대기 표시 (12/23)."""
    from app.domain.mes import service as mes
    from app.domain.production import changes
    from tests.service.test_masterdata_web import login_as

    job = db.scalar(select(Job))
    assert job is not None
    wo = next(w for w in job.work_orders if w.process_code == "OP02" and w.is_outsourced)
    os = mes.os_of(db, wo)
    assert os is not None
    planner = login_as(("planning",), make_user)
    page = ok(planner, f"/outsource/orders/{os.id}")
    assert "외주처 변경 · 자체 생산으로 돌리기" in page and "자체 생산 (사내)" in page
    r = planner.post(
        f"/production/jobs/{job.id}/wo/{wo.id}/outsource",
        data={"target": "inhouse", "reason": "사내 여유", "back": f"/outsource/orders/{os.id}"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith(f"/outsource/orders/{os.id}")
    assert any(c.kind == "wo_outsource" for c in changes.pending(db, order_id=job.order_id))
    assert "작업처 변경 영업 승인 대기" in ok(planner, f"/outsource/orders/{os.id}")
    # 자체 생산 공정은 Job 화면에서 '외주로 돌리기'
    inhouse = next(
        w for w in job.work_orders
        if not w.is_outsourced and w.status == "waiting" and not mes.is_split(w)
        and w.process.outsourcable
    )  # fmt: skip
    assert f"/wo/{inhouse.id}/outsource" in ok(planner, f"/production/jobs/{job.id}")
