"""알림 링크는 받는 사람이 열 수 있어야 한다 (12/23 알림 점검).

목록은 부서 메뉴 권한 그대로, 상세는 알림이 가는 사람도 연다. 없는 번호로 열어 403(권한) 대신
404(없음)이 나오면 권한 검사는 통과한 것이다.
"""

import pytest
from fastapi.testclient import TestClient

from tests.service.test_masterdata_web import client, login_as  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

MISSING = 999_999_999

# 역할 → 알림 링크로 여는 상세 화면 (알림 종류)
CASES = [
    ("sales", "/sales/requests/{}"),  # design_request 보완 요청 (의뢰 작성자)
    ("sales", "/sales/designs/{}"),  # design.team·design_fee (컨펌 기록·확정)
    ("sales_lead", "/sales/requests/{}"),  # die.cost (목형비 처리 결정)
    ("finance_lead", "/sales/requests/{}"),  # die.cost
    ("planning", "/sales/orders/{}"),  # order.design_due·production.change_decided
]


@pytest.mark.parametrize(("role", "path"), CASES)
def test_notice_link_opens(client: TestClient, make_user, role: str, path: str) -> None:  # noqa: F811
    c = login_as((role,), make_user)
    assert c.get(path.format(MISSING)).status_code == 404, (role, path)


def test_lists_stay_blocked(client: TestClient, make_user) -> None:  # noqa: F811
    """상세만 열고 목록은 그대로 (부서별 대메뉴, 12/16)."""
    assert login_as(("sales",), make_user).get("/sales/requests").status_code == 403
    assert login_as(("planning",), make_user).get("/sales/orders").status_code == 403
