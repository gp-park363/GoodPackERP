"""고객 담당·납품 주소·계좌·관리 담당, 마감일 (12/21 기준정보 회의)."""

import re
from collections.abc import Callable
from datetime import time
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.audit import AuditLog
from app.core.auth.models import AppUser
from app.core.errors import BusinessError
from app.domain.masterdata import rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import (
    Customer,
    CustomerAccount,
    CustomerAddress,
    CustomerContact,
    CustomerManager,
)
from app.web.erp.masters.engine import create_obj
from app.web.erp.masters.excel import Row, run_import
from app.web.erp.masters.specs import SPECS
from tests.service.test_bundle4 import as_role  # noqa: F401
from tests.service.test_masterdata_web import client  # noqa: F401


@pytest.fixture
def cust(db: Session) -> Customer:
    return create_obj(db, SPECS["customers"], {"name": "여러줄 고객", "phone": "02-1"})


def rows(db: Session, model: type, cust: Customer) -> list:
    m = model
    return list(db.scalars(select(m).where(m.customer_id == cust.id).order_by(m.id)))  # type: ignore


def test_add_edit_delete(
    client: TestClient,  # noqa: F811
    db: Session,
    cust: Customer,
) -> None:
    base = f"/masterdata/customers/{cust.id}/parts"
    page = client.get(f"/masterdata/customers/{cust.id}").text
    for title in ("담당 정보", "납품 주소", "계좌 정보", "관리 담당", "말일 마감"):
        assert title in page

    client.headers["HX-Request"] = "true"  # 화면처럼 묶음만 다시 그린다
    for name in ("김발주", "이정산"):
        r = client.post(f"{base}/contacts", data={"name": name, "duty": "발주", "email": "a@b.c"})
        assert r.status_code == 200 and name in r.text
    first, second = rows(db, CustomerContact, cust)
    assert client.post(f"{base}/contacts", data={"name": ""}).status_code >= 400
    client.post(
        f"{base}/contacts/{second.id}", data={"name": "이정산", "duty": "정산", "email": ""}
    )
    assert (first.duty, second.duty, second.email) == ("발주", "정산", None)

    data = {
        "kind": "1공장", "address": "경기 화성 1", "contact_name": "박입고", "phone": "010-1",
        "forklift": "yes", "max_truck_ton": "5", "lunch_start": "12:00", "lunch_end": "13:00",
        "receive_start": "09:00", "receive_end": "17:00", "note": "후문",
    }  # fmt: skip
    assert client.post(f"{base}/addresses", data=data).status_code == 200
    [addr] = rows(db, CustomerAddress, cust)
    assert addr.max_truck_ton == Decimal(5)
    assert addr.conditions == (
        "지게차 있음 · 최대 5톤 · 점심 12:00~13:00 · 입고 09:00~17:00 · 후문"
    )
    r = client.post(f"{base}/addresses/{addr.id}", data=data | {"lunch_end": "11:00"})
    assert r.status_code >= 400
    client.post(f"{base}/accounts", data={"bank": "기업은행", "account_no": "001-02"})
    [acc] = rows(db, CustomerAccount, cust)

    # 다른 고객 주소로는 못 고친다
    other = create_obj(db, SPECS["customers"], {"name": "남의 고객"})
    url = f"/masterdata/customers/{other.id}/parts/accounts/{acc.id}/delete"
    assert client.post(url).status_code == 404
    assert client.post(f"{base}/accounts/{acc.id}/delete").status_code == 200
    assert rows(db, CustomerAccount, cust) == []
    log = db.scalars(
        select(AuditLog).where(AuditLog.entity == "customer_account", AuditLog.entity_id == acc.id)
    ).all()
    assert [x.action for x in log] == ["create", "delete"]
    assert "여러줄 고객" in (log[0].summary or "")


def test_managers_are_staff(
    client: TestClient,  # noqa: F811
    db: Session,
    cust: Customer,
    make_user: Callable[..., AppUser],
) -> None:
    base = f"/masterdata/customers/{cust.id}/parts/managers"
    sales, admin, partner = make_user(("sales",)), make_user(("sysadmin",)), make_user(partner=True)
    page = client.get(f"/masterdata/customers/{cust.id}").text
    options = set(re.findall(r'<option value="([^"]+)"', page))
    assert sales.login in options and not {admin.login, partner.login} & options
    assert client.post(base, data={"user_id": partner.login}).status_code >= 400
    assert client.post(base, data={"user_id": sales.login}).status_code == 200
    assert client.post(base, data={"user_id": sales.login}).status_code >= 400  # 두 번은 안 됨
    assert [m.user_id for m in rows(db, CustomerManager, cust)] == [sales.id]


def test_view_only_role_cannot_edit(
    as_role: Callable[..., TestClient],  # noqa: F811
    cust: Customer,
) -> None:
    c = as_role("shipping")
    page = c.get(f"/masterdata/customers/{cust.id}")
    assert page.status_code == 200 and "/parts/" not in page.text
    r = c.post(f"/masterdata/customers/{cust.id}/parts/contacts", data={"name": "x"})
    assert r.status_code == 403


def test_accounts_only_for_sales_finance_management(
    as_role: Callable[..., TestClient],  # noqa: F811
    db: Session,
    cust: Customer,
) -> None:
    """계좌는 영업·경리·관리(리더 포함)만 본다 (12/24). 기준정보 관리자도 계좌는 못 본다."""
    db.add(CustomerAccount(customer_id=cust.id, bank="기업은행", account_no="777-88"))
    db.flush()
    for role in ("sales", "finance_lead", "management"):
        page = as_role(role).get(f"/masterdata/customers/{cust.id}")
        assert page.status_code == 200 and "777-88" in page.text, role
    for role in ("masterdata_admin", "shipping", "view_sales"):
        c = as_role(role)
        page = c.get(f"/masterdata/customers/{cust.id}")
        assert page.status_code == 200 and "777-88" not in page.text, role
        assert "계좌" not in page.text.split("담당 정보", 1)[-1], role
        url = f"/masterdata/customers/{cust.id}/parts/accounts"
        assert c.post(url, data={"bank": "x", "account_no": "1"}).status_code == 403, role
    admin = as_role("masterdata_admin")
    assert admin.get("/masterdata/customer-accounts/import").status_code == 403
    assert admin.get("/masterdata/customer-contacts/import").status_code == 200


def test_excel(db: Session, cust: Customer) -> None:
    # 고객 양식의 담당자·납품장소는 담당 정보·납품 주소 한 줄로. 두 번 올려도 늘지 않는다
    raw = {"code": cust.code, "contact_name": "김담당", "delivery_place": "화성\n2동",
           "closing_day": "25일 마감"}  # fmt: skip
    for _ in range(2):
        [res] = run_import(db, SPECS["customers"], [Row(2, dict(raw), [])], {})
        assert (res.action, res.error) == ("update", None)
    assert cust.closing_day == "25"
    [c] = rows(db, CustomerContact, cust)
    assert (c.name, c.phone) == ("김담당", "02-1")
    assert [a.address for a in rows(db, CustomerAddress, cust)] == ["화성 2동"]
    # 납품 주소 양식: 같은 주소면 고치고, 엑셀 시각 셀도 받는다
    spec = SPECS["customer-addresses"]
    raws = [
        {"customer_id": cust.code, "address": "화성 2동", "forklift": "없음"},
        {"customer_id": cust.code, "address": "청주", "receive_start": time(8, 30)},
        {"customer_id": cust.code, "address": "부산", "receive_start": "25시"},
    ]
    res = run_import(db, spec, [Row(i, r, []) for i, r in enumerate(raws)], {})
    assert [r.action for r in res] == ["update", "create", None]
    a, b = rows(db, CustomerAddress, cust)
    assert (a.forklift, b.receive_start) == ("no", "08:30")


def test_delivery_to_falls_back(db: Session, cust: Customer) -> None:
    cust.address = "본사"
    assert md.delivery_to(db, cust) == ("본사", "02-1")
    db.add(CustomerContact(customer_id=cust.id, name="김담당"))
    db.flush()
    assert md.delivery_to(db, cust) == ("본사", "김담당 02-1")
    db.add(CustomerAddress(customer_id=cust.id, address="공장", contact_name="박입고"))
    db.flush()
    assert md.delivery_to(db, cust) == ("공장", "박입고")
    with pytest.raises(BusinessError):
        md.check_customer_address({"max_truck_ton": Decimal(0)})
    with pytest.raises(ValueError):
        rules.hhmm("9시")
    assert db.scalar(select(func.count()).select_from(CustomerContact))
