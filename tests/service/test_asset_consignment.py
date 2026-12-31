"""금형·판 사급 (12/17): 외주 공정에 목형·박·수지판을 보내고(사급 출고) 받는다(수령 확인·반납).
박·수지판 납품처(외주처 직납), 외주 공정 착수 조건, 수지판 외주사 조달."""

from collections.abc import Callable, Iterator
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import numbering
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import tools
from app.domain.masterdata.models import Asset, Partner
from app.domain.mes import assets as consign
from app.domain.mes import service as mes
from app.domain.mes.models import OutsourceOrder
from app.domain.production import planning, tooling
from app.domain.production.models import Job, PrepTask, WorkOrder
from app.web.portal.main import app as portal_app
from tests.service.test_auth import csrf_of, login
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401
from tests.service.test_mes_web import m5  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


def _job(db: Session) -> Job:
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _foil_wo(job: Job) -> WorkOrder:
    return next(w for w in job.work_orders if w.process_code == "OP03" and w.is_outsourced)


@pytest.fixture
def foil(
    m5: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> Iterator[tuple[TestClient, OutsourceOrder, Asset]]:
    """박 후가공 외주를 테스트 외주사 것으로, 그 판 구성의 박판(사내 보관), 포털 로그인."""
    user = make_user(roles=("partner_work",), partner=True)
    job = _job(db)
    wo = _foil_wo(job)
    wo.partner_id = user.partner_id
    db.flush()
    mes.create_outsource_orders(db, job)
    os = mes.os_of(db, wo)
    assert os is not None
    assert user.partner_id is not None
    os.partner_id = user.partner_id
    if os.status == "draft":
        mes.send_os(db, os)
    plate = Asset(
        code=numbering.next_number(db, "asset", kind="MT"),
        kind="MT",
        name="테스트 금박판",
        layout_id=job.layout_id,
        status="active",
    )
    db.add(plate)
    db.flush()
    tools.link(db, job.layout, plate, wo.process_detail_id)  # 판배열 박판 칸 (12/17)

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
    yield c, os, plate
    portal_app.dependency_overrides.pop(get_db, None)


def test_ship_receive_and_return(
    m5: TestClient,  # noqa: F811
    foil: tuple[TestClient, OutsourceOrder, Asset],
    db: Session,
) -> None:
    portal, os, plate = foil
    # ERP 외주 발주 화면: 이 공정에 쓰는 박판, 사급 출고 버튼
    page = ok(m5, f"/outsource/orders/{os.id}")
    assert "금형·판 사급" in page and plate.code in page and "사급 출고" in page
    r = m5.post(f"/outsource/orders/{os.id}/assets/{plate.id}/ship", follow_redirects=False)
    assert r.status_code == 303
    mv = consign.open_move(db, plate)
    assert mv is not None and mv.to_partner_id == os.partner_id and plate.holder_partner_id is None
    with pytest.raises(BusinessError, match="수령 확인을 기다리"):  # 두 번 보내기 막음
        consign.ship(db, plate, mes.Actor(None), to_partner_id=os.partner_id)
    # 포털: 오늘 할 일·외주 화면에 보이고, 수령 확인하면 그 외주처에 있다
    assert plate.code in ok(portal, "/")
    assert "수령 확인" in ok(portal, f"/os/{os.id}")
    r = portal.post(f"/os/assets/moves/{mv.id}/receive", follow_redirects=False)
    assert r.status_code == 303
    db.refresh(plate)
    assert plate.holder_partner_id == os.partner_id and mv.status == "received"
    with pytest.raises(BusinessError, match="이미"):
        consign.ship(db, plate, mes.Actor(None), to_partner_id=os.partner_id)
    # 다른 외주처는 받을 수 없고 반납도 못 한다
    other = mes.Actor(None, partner_id=db.scalar(select(Partner.id).where(Partner.code == "V0001")))
    with pytest.raises(NotFoundError):
        consign.ship(db, plate, other, to_partner_id=None)
    # 외주처 반납 → 사내 수령 확인 (외주 담당)
    r = portal.post(f"/os/{os.id}/assets/{plate.id}/return", follow_redirects=False)
    assert r.status_code == 303
    back = consign.open_move(db, plate)
    assert back is not None and back.to_partner_id is None
    assert back in consign.incoming(db, None)
    reg = ok(m5, f"/masterdata/plate-assets/{plate.id}")
    assert "사급 출고·반납" in reg and "사내 반납 수령 확인" in reg
    r = m5.post(f"/assets/moves/{back.id}/receive", follow_redirects=False)
    assert r.status_code == 303
    db.refresh(plate)
    assert plate.holder_partner_id is None
    assert len(consign.history(db, plate)) == 2


def test_outsourced_result_needs_plate(
    foil: tuple[TestClient, OutsourceOrder, Asset], db: Session
) -> None:
    """박판(PP04) 입고 전이면 외주처도 후가공 실적을 못 넣는다. 수지판(PP05)은 인쇄 조건."""
    _, os, _ = foil
    job = _job(db)
    wo = mes.os_wo(db, os)
    task = next((t for t in job.prep_tasks if t.task_code == "PP04"), None)
    assert task is not None and task.status != "done"
    assert planning.prep_unmet(job, wo) == []  # 실크는 박·형압판을 안 쓴다 (12/31)
    silver = next(w for w in job.work_orders if w.detail is not None and w.detail.code == "SILVER")
    assert planning.prep_unmet(job, silver) == ["박·형압판(PP04) 미준비"]
    printing = planning.wo_of(job, planning.PRINT)
    assert printing is not None
    resin = PrepTask(
        code=numbering.next_number(db, "prep_task", job_no=job.code, task_code="PP05"),
        task_code="PP05",
        status="open",
    )
    job.prep_tasks.append(resin)
    db.flush()
    assert "수지판(PP05) 미준비" in planning.start_conditions(db, printing)


def test_plate_delivered_to_outsourcer(
    foil: tuple[TestClient, OutsourceOrder, Asset],
    db: Session,
) -> None:
    """박판을 쓰는 후가공이 외주면 납품처 기본값 = 그 외주처. 외주처가 포털에서 수령 확인 → 입고,
    대장에는 그 외주처에 있는 판으로 등록."""
    portal, os, _ = foil
    job = _job(db)
    task = next(t for t in job.prep_tasks if t.task_code == "PP04")
    assert tooling.default_deliver(db, task) == os.partner_id
    maker = db.scalar(select(Partner).where(Partner.code == "V0001"))
    assert maker is not None
    tooling.order(db, task, partner_id=maker.id, cost=D(120000), deliver_partner_id=os.partner_id)
    assert task in tooling.deliveries(db, os.partner_id)
    with pytest.raises(NotFoundError):  # 다른 외주처는 입고 못 함
        tooling.receive(db, task, partner_id=maker.id)
    assert task.code in ok(portal, "/")
    r = portal.post(f"/os/plates/{task.id}/receive", follow_redirects=False)
    assert r.status_code == 303
    db.refresh(task)
    assert task.status == "done" and task.asset_id is not None
    asset = db.get(Asset, task.asset_id)
    assert asset is not None and asset.kind == "MT"
    assert asset.holder_partner_id == os.partner_id  # 처음부터 외주처에 있다
    assert planning.prep_unmet(job, mes.os_wo(db, os)) == []


def test_resin_supplied_by_outsourcer_skips_resin_order(
    m5: TestClient,  # noqa: F811
    db: Session,
) -> None:
    """수지판 조달 = 외주사 직접이면 회사가 수지판(PP05)을 발주하지 않는다."""
    from app.domain.sales import service as sales
    from app.domain.sales.models import SalesOrder

    order = db.scalar(select(SalesOrder))
    assert order is not None
    items = [ln.item for ln in order.lines]
    for it in items:
        it.print_method = "flexo"
    db.flush()
    for a in db.scalars(select(Asset).where(Asset.kind == "MP")):
        a.status = "disposed"
    db.flush()

    def preps() -> set[str]:
        chk = sales.check_order(db, order, list(order.lines))  # 이미 확정된 라인도 다시 검증
        return {code for jp in chk.jobs for code, _ in jp.prep}

    assert "PP05" in preps()
    for it in items:
        it.resin_plate_supply = "partner"
    db.flush()
    assert "PP05" not in preps()
    assert consign.resin_by_partner(_job(db))
