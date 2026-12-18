"""설비 대장·점검 이력 (12/14)."""

from collections.abc import Callable, Iterator
from datetime import timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models
from app.core import clock
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Equipment, Location
from app.domain.production.plan_demo import seed_equipment_demo
from app.web.erp.main import app
from tests.service.test_auth import csrf_of, login

pytestmark = pytest.mark.db


@pytest.fixture
def client(make_user: Callable[..., AppUser], db: Session) -> Iterator[Callable[..., TestClient]]:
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

    def make(*roles: str) -> TestClient:
        c = TestClient(app)
        app.dependency_overrides.pop(get_db, None)
        login(c, make_user(roles=roles))
        c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
        app.dependency_overrides[get_db] = override
        return c

    yield make
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def p01(db: Session) -> Equipment:
    assert seed_demo(db) and seed_equipment_demo(db)
    eq = db.scalar(select(Equipment).where(Equipment.code == "PR000001"))
    assert eq is not None
    return eq


def test_logs_change_status_and_next_inspection(
    p01: Equipment, db: Session, make_user: Callable[..., AppUser]
) -> None:
    make_user(roles=("planning",))  # 고장 알림 받을 생산관리 (빈 DB에서도 받는 사람이 있게)
    p01.inspection_cycle_days = 30
    today = clock.today()
    md.add_equipment_log(db, p01, {"kind": "breakdown", "content": "급지부 걸림"})
    assert p01.status == "broken"
    assert db.scalar(select(Notification).where(Notification.kind == "equipment.broken"))
    assert p01 in md.equipment_attention(db)
    md.add_equipment_log(
        db, p01, {"kind": "repair", "content": "센서 교체", "cost": D(150000),
                  "downtime_hours": D("3.5")},
    )  # fmt: skip
    assert p01.status == "running"
    md.add_equipment_log(
        db, p01, {"kind": "inspection", "content": "월 점검", "occurred_on": today}
    )
    assert p01.next_inspection_on == today + timedelta(days=30)
    assert p01 not in md.equipment_attention(db)
    p01.next_inspection_on = today + timedelta(days=3)  # 7일 안 → 확인할 일
    assert p01 in md.equipment_attention(db)
    assert [lg.kind for lg in md.equipment_logs(db, p01)] == ["inspection", "repair", "breakdown"]
    with pytest.raises(BusinessError, match="내용"):
        md.add_equipment_log(db, p01, {"kind": "other", "content": " "})


def test_equipment_screens(
    make_user: Callable[..., AppUser], p01: Equipment, db: Session,
    client: Callable[..., TestClient],
) -> None:  # fmt: skip
    planner = client("planning")
    page = planner.get(f"/masterdata/equipment/{p01.id}").text
    assert "점검·수리 이력" in page and "이력 넣기" in page and "제조사" in page
    assert 'name="status"' not in page  # 상태는 고치지 않고 태그로 표시만
    loc = db.scalar(select(Location).where(Location.full_code == "WH04-F01"))
    assert loc is not None
    r = client("management").post(  # 설비 관리는 관리부 (12/17)
        f"/masterdata/equipment/{p01.id}",
        data={"name": p01.name, "maker": "하이델베르크",
              "location_id": "WH04-F01", "inspection_cycle_days": "30"},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303, r.text
    assert p01.maker == "하이델베르크" and p01.location_id == loc.id
    r = planner.post(
        f"/equipment/{p01.id}/logs",
        data={"kind": "breakdown", "content": "모터 과열", "status_after": "broken",
              "cost": "", "downtime_hours": ""},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and p01.status == "broken"
    assert "모터 과열" in planner.get(f"/masterdata/equipment/{p01.id}").text
    assert "설비 확인" in planner.get("/todo").text
    assert '<span class="chip chip-red">고장</span>' in planner.get("/masterdata/equipment").text
    # 설비 정보 수정은 관리부만 (12/17, 생산관리·현장은 이력만)
    r = client("management").post(
        f"/masterdata/equipment/{p01.id}", data={"name": "1호기"}, follow_redirects=False
    )
    assert r.status_code == 303 and p01.status == "broken"  # 정보를 고쳐도 상태는 그대로
    for role in ("design", "floor", "sales", "planning", "view_management"):
        assert (
            client(role).post(f"/masterdata/equipment/{p01.id}", data={"name": "x"}).status_code
            == 403
        )
    sales = client("sales")
    assert (
        sales.post(f"/equipment/{p01.id}/logs", data={"kind": "other", "content": "x"}).status_code
        == 403
    )


def test_equipment_log_list(
    make_user: Callable[..., AppUser], p01: Equipment, db: Session,
    client: Callable[..., TestClient],
) -> None:  # fmt: skip
    """자재구매 › 설비 › 수리 내역 (12/17): 모든 설비 이력, 설비를 골라 넣기, 거르기."""
    boss = client("management")
    r = boss.post(
        "/equipment/logs",
        data={"equipment_id": str(p01.id), "kind": "repair", "content": "급지부 롤러 교체",
              "cost": "120,000", "status_after": "running"},
        follow_redirects=False,
    )  # fmt: skip
    assert r.status_code == 303 and r.headers["location"].startswith("/equipment/logs")
    page = boss.get("/equipment/logs").text
    assert "급지부 롤러 교체" in page and "120,000" in page and p01.name in page
    assert 'href="/equipment/logs"' in page  # 메뉴 (자재구매 › 설비)
    other = boss.get("/equipment/logs?kind=breakdown").text
    assert "급지부 롤러 교체" not in other
    # 이력 권한이 없으면 보기만
    view = client("view_management").get("/equipment/logs").text
    assert "급지부 롤러 교체" in view and 'action="/equipment/logs"' not in view
    assert (
        client("sales").post("/equipment/logs", data={"equipment_id": str(p01.id)}).status_code
        == 403
    )


def test_equipment_id_and_mgmt_no_like_dies(
    make_user: Callable[..., AppUser],  # 먼저: db 롤백 뒤에 사용자를 지운다
    p01: Equipment,
    db: Session,
    client: Callable[..., TestClient],
) -> None:
    """12/17 설비도 목형과 같은 기준: 설비 ID = 구분 + 일련 6 (자동, 바뀌지 않음), 관리번호는
    사용 중인 같은 구분끼리 유일, 관리번호·설치 위치가 바뀌면 이력."""
    assert p01.kind == "PR"  # 지금 설비 코드는 그대로, 구분은 공정(인쇄)으로
    mgr = client("management")
    r = mgr.post(
        "/masterdata/equipment/new",
        data={"kind": "DC", "name": "3호기 톰슨", "mgmt_no": "T-01"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    eq = db.scalar(select(Equipment).where(Equipment.name == "3호기 톰슨"))
    assert eq is not None and eq.code.startswith("DC") and len(eq.code) == 8
    # 같은 구분 사용 중인 관리번호는 막고, 다른 구분이면 된다
    with pytest.raises(BusinessError, match="쓰고 있어요"):
        md.create_equipment(db, {"kind": "DC", "name": "중복", "mgmt_no": "T-01"})
    other = md.create_equipment(db, {"kind": "PR", "name": "인쇄기", "mgmt_no": "T-01"})
    assert other.code.startswith("PR")
    with pytest.raises(BusinessError, match="구분과 맞지"):
        md.create_equipment(db, {"kind": "DC", "name": "이관", "code": "PR000099"})
    # 관리번호를 바꾸면 이력, ID·구분은 그대로
    md.update_equipment(db, eq, {"mgmt_no": "T-09", "kind": "PR", "code": "X"}, reason="이설")
    assert eq.kind == "DC" and eq.code.startswith("DC") and eq.mgmt_no == "T-09"
    (log,) = md.equipment_number_log(db, eq.id)
    assert log.mgmt_no == "T-01" and log.reason == "이설"
    page = mgr.get(f"/masterdata/equipment/{eq.id}").text
    assert "관리번호·위치 이력" in page and "T-01" in page
    assert eq in db.scalars(select(Equipment).where(Equipment.mgmt_no == "T-09"))
    # 사용 안 함은 번호를 놓아준다. 되돌릴 때 번호가 쓰이면 막는다
    eq.is_active = False
    db.flush()
    md.create_equipment(db, {"kind": "DC", "name": "새 톰슨", "mgmt_no": "T-09"})
    r = mgr.post(f"/masterdata/equipment/{eq.id}/active", data={"active": "true"})
    assert r.status_code == 422 or "쓰고 있어요" in r.text
    db.refresh(eq)
    assert eq.is_active is False


def test_demo_printer_ids_have_8_digits(p01: Equipment) -> None:
    """설비 ID 8자리 통일 (12/17): 인쇄기도 구분 + 일련 6."""
    assert p01.code == "PR000001" and p01.kind == "PR" and p01.mgmt_no == "PR-01"
