"""부서별 대메뉴에 맞춘 역할 권한 (12/16): 메뉴별 조회 권한과 역할 기본값."""

import pytest
from fastapi.testclient import TestClient

from tests.service.test_masterdata_web import client, login_as  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

# 역할 → (열리는 화면, 막힌 화면)
CASES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # 디자인부: 디자인 메뉴, 영업 목록은 아님. 디자인실·목형실은 Job 화면(준비 작업)
    "design": (("/sales/requests", "/design/print", "/production/jobs"), ("/sales/orders", "/mes")),
    # 출력실: 소부 작업 (디자인 › 출력, 12/16), Job 목록은 아님
    "design_output": (
        ("/design/proofs", "/design/cip", "/production/plates"),
        ("/sales/quotes", "/production/jobs", "/mes"),
    ),
    # 현장: 소부 처리는 출력실, 현장은 재소부 요청만 (Job 화면)
    "floor": (("/mes", "/production/jobs"), ("/production/plates", "/sales/requests")),
    # 출하는 반입 알림을 받으니 사내 반입은 연다 (생산현장의 다른 화면은 아님)
    "shipping": (("/mes/moves", "/shipping"), ("/mes", "/mes/wip")),
    # 12/18 역할 체계: 업무 역할은 자기 부서, 다른 부서는 조회 역할로
    # 영업: 원지·원단 매입 정산은 영업, 원가(Job 원가)·마감은 재무, 생산현장·출하는 생산조회로
    "sales": (
        ("/sales/orders", "/sales/tooling", "/costing/settlements", "/purchase/sheets"),
        ("/costing/jobs", "/costing/close", "/mes/wip", "/shipping", "/purchase/subs"),
    ),
    # 관리: 부자재·부속품 구매 + 설비, 부자재 매입 정산
    "management": (
        (
            "/purchase/subs",
            "/costing/settlements",
            "/equipment/logs",
            "/masterdata/material-prices",
        ),
        ("/purchase/sheets", "/costing/close", "/sales/orders", "/costing/jobs"),
    ),
    "finance": (("/costing/jobs", "/costing/close"), ("/production/jobs", "/sales/orders")),
    "finance_lead": (("/costing/close",), ("/sales/orders",)),
    # 조회 역할
    "view_sales": (("/sales/orders", "/sales/quotes"), ("/production/jobs", "/costing/jobs")),
    "view_production": (
        ("/production/jobs", "/mes/wip", "/shipping", "/outsource/orders"),
        ("/sales/orders", "/costing/jobs"),
    ),
    "view_finance": (
        ("/costing/jobs", "/costing/settlements", "/costing/close"),
        ("/sales/orders",),
    ),
    "masterdata_admin": (("/masterdata/material-prices", "/masterdata/process-rates"), ()),
}


@pytest.mark.parametrize("role", CASES)
def test_role_menu_access(client: TestClient, make_user, role: str) -> None:  # noqa: F811
    c = login_as((role,), make_user)
    opens, blocked = CASES[role]
    for path in opens:
        assert c.get(path).status_code == 200, (role, path)
    for path in blocked:
        assert c.get(path).status_code == 403, (role, path)


def test_design_role_menus(client: TestClient, make_user) -> None:  # noqa: F811
    page = login_as(("design_output",), make_user).get("/design/proofs").text
    assert 'href="/sales/designs"' in page and 'href="/sales/quotes"' not in page
    assert 'href="/production/plates">출력 작업</a>' in page  # 출력 파트 첫 메뉴 (12/25)
    assert 'href="/production/jobs"' not in page


def test_outsource_edit_moved_to_planning(db) -> None:
    from sqlalchemy import select

    from app.core.auth.models import RolePermission

    holders = set(
        db.scalars(
            select(RolePermission.role_code).where(RolePermission.permission == "outsource.edit")
        )
    )
    assert "planning" in holders and "purchasing" not in holders


def test_design_role_opens_linked_order_and_quote(client: TestClient, make_user, db) -> None:  # noqa: F811
    """디자인부는 영업 목록은 못 보지만 의뢰·디자인에서 링크한 견적·고객 발주 상세는 본다."""
    from sqlalchemy import select

    from app.domain.sales.demo import seed_sales_demo
    from app.domain.sales.models import Quote, SalesOrder

    assert seed_sales_demo(db)
    o = db.scalars(select(SalesOrder).limit(1)).first()
    q = db.scalars(select(Quote).limit(1)).first()
    assert o and q
    c = login_as(("design_output",), make_user)
    assert c.get(f"/sales/orders/{o.id}").status_code == 200
    assert c.get(f"/sales/quotes/{q.id}").status_code == 200
    assert c.get("/sales/orders").status_code == 403
