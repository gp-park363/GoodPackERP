"""디자인 메뉴 정리 (12/25): 디자인 작업 탭(새 의뢰 접수)·확정 화면, 디자인 파일
(고객 파일 = 영업이 의뢰할 때, 디자인·후가공 금형 파일 = 디자인 작업),
박·수지판 발주에 파일 연결."""

import io
import json
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock, setting
from app.core.auth.models import AppUser
from app.core.errors import BusinessError
from app.domain.masterdata.models import Item, Partner
from app.domain.production import tooling
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job
from app.domain.sales import design_files as dfiles
from app.domain.sales import request as rq
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design, DesignRequest
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처
from tests.service.test_tooling import _task

pytestmark = pytest.mark.db

BOX = "F001050002300"


def _item(db: Session, code: str) -> Item:
    item = db.scalar(select(Item).where(Item.code == code))
    assert item is not None
    return item


def _draft_request(db: Session) -> DesignRequest:
    box = _item(db, BOX)
    req = rq.create_from_items(db, box.customer_id, [box.id])
    rq.update_request(db, req, {"due_date": clock.today() + timedelta(days=20)})
    rq.update_request_item(db, req, req.items[0], {"est_qty": "3,000"})
    return req


def _upload(c: TestClient, url: str, name: str, body: bytes, **data: str):
    return c.post(
        url,
        data=data,
        files={"file": (name, body, "application/octet-stream")},
        follow_redirects=False,
    )


def test_customer_file_on_request_until_submit(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """고객 파일은 영업이 의뢰를 쓸 때(작성·보완 요청) 첨부한다. 의뢰한 뒤에는 막는다."""
    assert seed_sales_demo(db)
    req = _draft_request(db)
    page = ok(client, f"/sales/requests/{req.id}")
    assert f'action="/sales/requests/{req.id}/files"' in page

    r = _upload(client, f"/sales/requests/{req.id}/files", "logo.ai", b"logo", note="로고 원본")
    assert r.status_code == 303
    (f,) = dfiles.current(db, request_id=req.id, kind="customer")
    assert f.note == "로고 원본" and "logo.ai" in ok(client, f"/sales/requests/{req.id}")
    assert client.get(f"/design/files/{f.id}/download").content == b"logo"

    rq.submit(db, req)
    page = ok(client, f"/sales/requests/{req.id}")
    assert f'action="/sales/requests/{req.id}/files"' not in page  # 의뢰한 뒤에는 첨부 칸 없음
    with db.begin_nested(), pytest.raises(BusinessError, match="의뢰를 쓸 때"):
        dfiles.add_customer_file(db, req, f.file)
    with db.begin_nested(), pytest.raises(BusinessError, match="의뢰를 쓸 때"):
        dfiles.retire(db, f)

    # 접수하면 디자인 작업 상세·디자인 파일 메뉴에 고객 파일이 함께 보인다 (어디서 왔는지)
    (d,) = rq.accept_and_start(db, req, str(make_user(roles=("design",)).id))
    assert "logo.ai" in ok(client, f"/sales/designs/{d.id}")
    listing = ok(client, f"/design/files?q={req.code}")
    assert "logo.ai" in listing and "고객 파일" in listing


def test_file_size_limit_is_a_setting(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    d = db.scalar(select(Design).where(Design.status == "confirmed"))
    assert d is not None
    setting.set_value(db, setting.DESIGN_FILE_MAX_MB, 1)
    big = b"x" * (1024 * 1024 + 1)
    with db.begin_nested(), pytest.raises(BusinessError, match="너무 커요"):
        dfiles.store(db, io.BytesIO(big), "big.ai")
    r = _upload(client, f"/sales/designs/{d.id}/files", "ok.ai", b"x" * 1000, kind="tooling")
    assert r.status_code == 303
    assert [f.file.original_name for f in dfiles.current(db, design_id=d.id)] == ["ok.ai"]


def test_download_needs_permission(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    assert seed_sales_demo(db)
    d = db.scalar(select(Design).where(Design.status == "confirmed"))
    assert d is not None
    assert _upload(client, f"/sales/designs/{d.id}/files", "box.ai", b"ai").status_code == 303
    (f,) = dfiles.current(db, design_id=d.id)
    floor = login_as(("floor",), make_user)
    assert floor.get(f"/design/files/{f.id}/download").status_code == 403
    assert floor.get("/design/files").status_code == 403
    design = login_as(("view_design",), make_user)
    assert design.get(f"/design/files/{f.id}/download").content == b"ai"

    # 지난 파일로 돌리면 기본 목록에서 빠지고 「전체」에 남는다
    r = client.post(
        f"/design/files/{f.id}/retire", data={"back": "/design/files"}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/design/files")
    link = f'href="/design/files/{f.id}/download"'
    assert link not in ok(client, f"/design/files?q={d.code}")
    assert link in ok(client, f"/design/files?q={d.code}&view=all")


def test_design_list_tabs_and_accept_from_new(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    """디자인 작업 한 메뉴: 새 의뢰 탭에서 접수 → 작업 중 탭. 한 줄 = 제품, 출처 = 의뢰 번호."""
    assert seed_sales_demo(db)
    req = _draft_request(db)
    rq.submit(db, req)
    designer = make_user(roles=("design",))
    page = ok(client, "/sales/designs?tab=new")
    assert req.code in page and f'action="/sales/requests/{req.id}/accept"' in page
    assert 'class="seg list-filter"' in page and 'is-active" href="/sales/designs?tab=new' in page
    assert "새 의뢰" not in ok(client, "/ui/stats/tab?t=/sales/designs&tab=new")  # 탭 줄은 주의만

    r = client.post(
        f"/sales/requests/{req.id}/accept",
        data={"designer_id": str(designer.id), "back": "/sales/designs?tab=working"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"].startswith("/sales/designs?tab=working&msg=")
    assert f'action="/sales/requests/{req.id}/accept"' not in ok(client, "/sales/designs?tab=new")
    working = ok(client, "/sales/designs?tab=working&who=all")
    assert f'href="/sales/requests/{req.id}" data-ui-panel>{req.code}</a>' in working  # 출처
    # 시안 발송한 속지는 컨펌 대기, 컨펌한 박스는 확정 대기
    assert "I001050005100-D01-00" in ok(client, "/sales/designs?tab=sent&who=all")
    assert f"{BOX}-D01-00" in ok(client, "/sales/designs?tab=confirmed&who=all")
    # 목록에서 다음 단계 (12/26): 작업 시작은 그 자리에서, 시안·컨펌·확정은 옆 패널
    d = db.scalar(select(Design).where(Design.status == "received"))
    assert d is not None
    assert f'hx-post="/sales/designs/{d.id}/start"' in working
    assert "다음 할 일" in working and "data-ui-panel>확정</a>" in ok(
        client, "/sales/designs?tab=confirmed&who=all"
    )
    r = client.post(
        f"/sales/designs/{d.id}/start",
        data={"from_list": "1", "tab": "working", "who": "all"},
        headers={"HX-Request": "true", "HX-Target": "results"},
    )
    db.refresh(d)
    assert r.status_code == 200 and d.status == "working"
    assert "작업을 시작했어요" in json.loads(r.headers["HX-Trigger"])["toast"]["message"]
    assert "<html" not in r.text and "시안·컨펌" in r.text  # 목록만 새로


def test_fix_on_design_detail_with_finish(client: TestClient, db: Session) -> None:  # noqa: F811
    """디자인 확정 = 인쇄 사양 확정: 작업 상세 한 화면에서 영업 값과 비교하고 코팅을 고쳐 확정."""
    assert seed_sales_demo(db)
    d = db.scalar(select(Design).where(Design.status == "confirmed"))
    assert d is not None
    page = ok(client, f"/sales/designs/{d.id}")
    assert 'id="fix"' in page and f'action="/sales/designs/{d.id}/fix"' in page
    item = d.item
    new = "CR_GLOSS" if item.coating != "CR_GLOSS" else "CR_MATTE"
    r = client.post(
        f"/sales/designs/{d.id}/fix",
        data={"design_fee": "300,000", "coating": new},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.headers.get("HX-Trigger")
    db.refresh(d)
    db.refresh(item)
    assert d.status == "fixed" and item.coating == new and item.print_confirmed_at is not None
    page = ok(client, f"/sales/designs/{d.id}")
    assert "확정값 고치기" in page and f'action="/design/print/{item.id}"' in page


def test_tooling_order_links_design_file(client: TestClient, db: Session) -> None:  # noqa: F811
    """박·수지판 발주: 디자인부가 올린 후가공 금형 파일을 골라 발주에 연결한다."""
    assert seed_sales_demo(db)
    assert seed_production_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    ids = tooling.job_item_ids(job)
    d = db.scalar(select(Design).where(Design.item_id.in_(ids)).order_by(Design.id.desc()))
    assert d is not None
    obj = dfiles.store(db, io.BytesIO(b"foil"), "foil.ai")
    f = dfiles.add_design_file(db, d, "tooling", obj, "박 데이터")
    foil = _task(db, job, "PP04")
    page = ok(client, "/sales/tooling")
    assert f'<option value="{f.id}"' in page and "foil.ai" in page

    v1 = db.scalar(select(Partner).where(Partner.code == "V0001"))
    assert v1 is not None
    with db.begin_nested(), pytest.raises(BusinessError, match="이 Job 제품"):  # 다른 파일은 막는다
        tooling.order(db, foil, partner_id=v1.id, cost=D(50000), design_file_id=f.id + 999)
    tooling.order(db, foil, partner_id=v1.id, cost=D(50000), design_file_id=f.id)
    assert foil.design_file_id == f.id
    page = ok(client, "/sales/tooling")
    assert f'href="/design/files/{f.id}/download"' in page and "금형 파일: foil.ai" in page
