"""v1.4 5단계: 판 종류 CTP/PS (3.6), 판재 소요·차감 (3.10), PS 필름 출력."""

from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Item
from app.domain.material import service as mat
from app.domain.material.models import Requirement
from app.domain.mes import service as mes
from app.domain.production import planning
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, WorkOrder
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Quote, SalesOrder
from tests.service.test_masterdata_web import client, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

ME = mes.Actor(user_id=None)


@pytest.fixture
def m3(db: Session) -> Session:
    assert seed_demo(db)
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    return db


def _job(db: Session) -> Job:
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _plate_wo(job: Job) -> WorkOrder:
    wo = mat.plate_wo(job)
    assert wo is not None
    return wo


def _order(db: Session) -> SalesOrder:
    o = db.scalar(select(SalesOrder).where(SalesOrder.status == "confirmed"))
    assert o is not None
    return o


def _plate_reqs(db: Session, job: Job) -> list[tuple[str, D, str | None]]:
    return [
        (r.item.code, r.gross_qty, r.note)
        for r in db.scalars(
            select(Requirement)
            .where(Requirement.job_id == job.id, Requirement.kind == "plate")
            .order_by(Requirement.id)
        )
    ]


def test_plate_price_by_type(m3: Session) -> None:
    """판 단가: 판 종류별 단가 행이 있으면 그 행, 없으면 세부 공정 없는 행."""
    assert sales.plate_unit_price(m3, "CTP") == 15000
    assert sales.plate_unit_price(m3, "PS") == 12000
    assert sales.plate_unit_price(m3) == 15000  # 설정 기본값 CTP
    won = m3.scalar(select(Quote))
    assert won is not None
    q = sales.create_quote(m3, {"customer_id": won.customer_id})
    ln = sales.add_quote_line(m3, q, won.lines[0].item_id)
    assert ln.plate_type == "CTP" and ln.plate_price == 15000
    sales.update_quote_line(m3, q, ln, {"plate_type": "PS"})
    assert ln.plate_type == "PS" and ln.plate_price == 12000
    with pytest.raises(BusinessError):
        sales.update_quote_line(m3, q, ln, {"plate_type": "FLEXO"})


def test_job_plate_detail_and_requirement(m3: Session) -> None:
    """확정 시 소부 작업지시 세부 공정 = 판 종류, 판재 소요 = 판 수 × 그 판 종류의 판재."""
    job = _job(m3)
    wo = _plate_wo(job)
    assert wo.detail is not None and wo.detail.code == "CTP"
    assert _plate_reqs(m3, job) == [("RPL0001", D(job.plates), None)]


def test_change_plate_type_before_plating(m3: Session) -> None:
    """확정 뒤에도 소부 시작 전이면 판 종류를 바꾸고, 판재 소요가 PS 판재로 바뀐다."""
    order, job = _order(m3), _job(m3)
    line = next(ln for ln in order.lines if ln.layout_id == job.layout_id)
    sales.set_plate_type(m3, order, line, "PS")
    # 같은 판 구성(같은 Job) 라인이 모두 바뀐다
    assert {ln.plate_type for ln in order.lines if ln.layout_id == job.layout_id} == {"PS"}
    wo = _plate_wo(job)
    assert wo.detail is not None and wo.detail.code == "PS"
    assert {r.process_detail_id for r in job.routing if r.process_code == "OP00"} == {
        wo.process_detail_id
    }
    assert _plate_reqs(m3, job) == [("RPL0002", D(job.plates), None)]
    assert sales.set_plate_type(m3, order, line, "PS") == []  # 같은 값이면 그대로

    wo.status = "working"  # 소부 시작 뒤에는 못 바꾼다
    with pytest.raises(BusinessError, match="소부를 이미 시작"):
        sales.set_plate_type(m3, order, line, "CTP")


def test_one_plate_type_per_job(m3: Session) -> None:
    """한 Job(같은 판 구성) 라인의 판 종류가 다르면 확정 검증 오류."""
    confirmed = _order(m3)
    box = next(ln for ln in confirmed.lines if ln.demand_kind == "order")
    o = sales.create_order(m3, {"customer_id": confirmed.customer_id})
    sales.add_order_line(m3, o, {"item_id": box.item_id, "qty": D(1000), "plate_type": "PS"})
    assert {ln.plate_type for ln in o.lines} == {"PS"}  # 속지는 상위 라인을 따른다
    assert not any("판 종류" in e for e in sales.check_order(m3, o).errors)
    o.lines[-1].plate_type = "CTP"
    assert any("판 종류가 달라요" in e for e in sales.check_order(m3, o).errors)


def test_ps_film_before_plate_done(m3: Session) -> None:
    order, job = _order(m3), _job(m3)
    line = next(ln for ln in order.lines if ln.layout_id == job.layout_id)
    sales.set_plate_type(m3, order, line, "PS")
    wo = _plate_wo(job)
    assert planning.needs_film(wo)
    with pytest.raises(BusinessError, match="소부를 시작한 뒤"):
        planning.film_done(m3, wo)
    wo.status = "working"
    with pytest.raises(BusinessError, match="필름 출력"):
        planning.set_plate_status(m3, wo, "done")
    planning.film_done(m3, wo)
    planning.set_plate_status(m3, wo, "done")
    assert wo.status == "done" and wo.film_done_at is not None


def test_remake_adds_plate_requirement(m3: Session) -> None:
    """재소부는 다시 만드는 판 수만큼 판재 소요를 더한다."""
    job = _job(m3)
    wo = _plate_wo(job)
    assert not planning.needs_film(wo)  # CTP는 필름 없음
    wo.status = "done"
    with pytest.raises(BusinessError, match="판 수"):
        planning.set_plate_status(m3, wo, "remake", "판 불량", plates=job.plates + 1)
    planning.set_plate_status(m3, wo, "remake", "인쇄 중 판 불량", plates=1)
    assert wo.status == "remake" and wo.urgent
    assert _plate_reqs(m3, job)[-1] == ("RPL0001", D(1), "재소부 1판: 인쇄 중 판 불량")


def test_plate_consumption_by_type(m3: Session) -> None:
    """소부 실적 → 작업지시 판 종류의 판재를 실적(투입 판 수)만큼 차감."""
    assert seed_planning_demo(m3)  # 인쇄 계획 확정 → 소부 착수 조건
    job = _job(m3)
    wo = _plate_wo(job)
    ps = md.plate_detail(m3, "PS")
    assert ps is not None
    wo.detail = ps
    _, warn = mes.record_result(
        m3, wo, ME, input_qty=D(4), good_qty=D(3), defect_qty=D(1), defect_reason="print"
    )
    ps_item = m3.scalar(select(Item).where(Item.code == "RPL0002"))
    assert ps_item is not None
    assert any(f"{ps_item.name} 재고 부족 4" in w for w in warn)
    assert not any("CTP 판재" in w for w in warn)


# ---------------------------------------------------------------- 화면


@pytest.fixture
def m4(client: TestClient, db: Session) -> TestClient:  # noqa: F811
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    assert seed_planning_demo(db)
    return client


def test_web_plate_type_change_and_ps_film(m4: TestClient, db: Session) -> None:
    order, job = _order(db), _job(db)
    line = next(ln for ln in order.lines if ln.layout_id == job.layout_id)
    page = ok(m4, f"/sales/orders/{order.id}")
    assert "판 종류" in page and "CTP" in page
    r = m4.post(
        f"/sales/orders/{order.id}/lines/{line.id}",
        data={"plate_type": "PS"},
        headers={"HX-Request": "true", "HX-Target": "tab"},
    )
    assert r.status_code == 200 and line.plate_type == "PS"
    wo = _plate_wo(job)
    assert wo.detail is not None and wo.detail.code == "PS"
    url = f"/production/plates/{wo.id}"
    assert m4.post(url, data={"status": "working"}, follow_redirects=False).status_code == 303
    plates = ok(m4, "/production/plates")
    assert "필름 출력 전" in plates and f"{url}/film" in plates
    assert f"{wo.code} 필름 출력을 완료로 할까요?" in plates  # 진행 버튼은 확인 창 (12/22)
    assert m4.post(f"{url}/film", follow_redirects=False).status_code == 303
    assert wo.film_done_at is not None
    assert "필름 출력 완료" in ok(m4, "/production/plates")
    assert m4.post(url, data={"status": "done"}, follow_redirects=False).status_code == 303
    assert wo.status == "done"
    # 재소부: 판 수를 넣으면 그만큼 판재 소요를 더한다
    m4.post(url, data={"status": "remake", "note": "판 긁힘", "plates": "1"})
    assert _plate_reqs(db, job)[-1] == ("RPL0002", D(1), "재소부 1판: 판 긁힘")


def test_floor_requests_remake_only(m4: TestClient, db: Session, make_user) -> None:
    """소부 처리는 출력실, 현장은 재소부 요청만 (12/16). 요청 뒤 Job 화면으로 돌아간다."""
    from tests.service.test_masterdata_web import login_as

    job = _job(db)
    wo = _plate_wo(job)
    url = f"/production/plates/{wo.id}"
    floor = login_as(("floor",), make_user)
    assert floor.post(url, data={"status": "working"}).status_code == 403
    assert floor.get("/production/plates").status_code == 403
    assert m4.post(url, data={"status": "working"}, follow_redirects=False).status_code == 303
    assert m4.post(url, data={"status": "done"}, follow_redirects=False).status_code == 303
    assert f'action="{url}"' in ok(floor, f"/production/jobs/{job.id}")  # 재소부 버튼
    r = floor.post(url, data={"status": "remake", "note": "판 불량"}, follow_redirects=False)
    assert r.status_code == 303 and f"/production/jobs/{job.id}" in r.headers["location"]
    assert wo.status == "remake" and wo.urgent


def test_process_material_screen(client: TestClient, db: Session) -> None:  # noqa: F811
    """공정 소모 자재 화면 (12/16): 판 종류별 판재. 소부는 판 종류 필수, 끄면 소요에서 빠진다.
    client 픽스처가 기준정보 데모(판재 CTP ← RPL0001, PS ← RPL0002)를 깐다."""
    base = "/masterdata/process-materials"
    page = ok(client, base)
    assert "CTP 판재" in page and "PS 판재" in page
    r = client.post(
        f"{base}/new", data={"process_code": "OP00", "item_id": "RPL0001", "qty_per_unit": "1"}
    )
    assert r.status_code == 422 and "판 종류" in r.text
    r = client.post(
        f"{base}/new",
        data={
            "process_code": "OP00",
            "process_detail_id": "CTP",
            "item_id": "RPL0001",
            "qty_per_unit": "1",
        },
    )
    assert r.status_code == 422 and "이미 등록" in r.text
    ps = md.plate_detail(db, "PS")
    ctp = md.plate_detail(db, "CTP")
    assert ps and ctp
    codes = [db.get(Item, pm.item_id).code for pm in md.plate_materials(db, ps.id)]  # type: ignore[union-attr]
    assert codes == ["RPL0002"]
    row = md.plate_materials(db, ctp.id)[0]
    assert client.post(f"{base}/{row.id}/active", data={"active": "false"}).status_code in (
        200,
        303,
    )
    assert md.plate_materials(db, ctp.id) == []
    # 꺼 둔 행과 같은 걸 새로 넣으면 다시 켜라고 알려 준다
    r = client.post(
        f"{base}/new",
        data={
            "process_code": "OP00",
            "process_detail_id": "CTP",
            "item_id": "RPL0001",
            "qty_per_unit": "1",
        },
    )
    assert r.status_code == 422 and "다시 켜" in r.text
