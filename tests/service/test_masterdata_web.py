"""기준정보 화면: 모든 화면이 열리고, 등록·수정·엑셀 일괄 등록이 된다.

앱의 DB 세션을 테스트 트랜잭션으로 바꿔 끼워, 끝나면 모두 되돌린다.
"""

import io
import json
import re
from collections.abc import Callable, Iterator, Sequence

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Customer, Item, Layout
from app.web.erp.main import app
from app.web.erp.masters.specs import SPECS
from tests.service.test_auth import csrf_of, login

pytestmark = pytest.mark.db


@pytest.fixture
def client(make_user: Callable[..., AppUser], db: Session, storage) -> Iterator[TestClient]:
    seed_demo(db)

    def override() -> Iterator[Session]:
        sp = db.begin_nested()  # 요청마다 savepoint: 오류면 그 요청만 되돌린다
        try:
            yield db
            if sp.is_active:
                sp.commit()
        except Exception:
            if sp.is_active:
                sp.rollback()
            raise

    c = TestClient(app)
    login(c, make_user(roles=("sysadmin",)))  # 로그인 세션은 커밋돼야 미들웨어가 읽는다
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    app.dependency_overrides[get_db] = override
    yield c
    app.dependency_overrides.pop(get_db, None)


def login_as(roles: tuple[str, ...], make_user: Callable[..., AppUser]) -> TestClient:
    """client 픽스처가 켜진 동안 다른 역할로 로그인한 클라이언트 (세션은 덮어쓰기 없이 커밋)."""
    saved = app.dependency_overrides.pop(get_db, None)
    c = TestClient(app)
    login(c, make_user(roles=roles))
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    if saved is not None:
        app.dependency_overrides[get_db] = saved
    return c


def ok(c: TestClient, url: str) -> str:
    r = c.get(url)
    assert r.status_code == 200, f"{url}: {r.status_code} {r.text[:300]}"
    return r.text


def test_every_screen_opens(client: TestClient, db: Session) -> None:
    home = ok(client, "/demo/dashboard")  # 샘플 대시보드 (home_sample.py), 12/21 메뉴에서 뺌
    assert "통합 경영 운영" in home and "샘플 데이터" in home and "SO-20261126-001" in home
    status = ok(client, "/status")
    assert "분류별 품목" in status and "확인이 필요해요" in status
    ok(client, "/demo")
    assert "품목 확인 대기" not in ok(client, "/todo")  # [확인] 단계 없앰 (12/21)
    found = ok(client, "/search?q=00105")
    assert "F001050002300" in found and "L00105001201" in found
    crumbs = ok(client, "/masterdata/items?category=F")
    assert 'aria-current="page"' in crumbs  # 왼쪽 메뉴 '품목' 선택 표시
    ok(client, "/masterdata")
    picker = ok(client, "/masterdata/import")
    assert "왼쪽에서 올릴 항목을 골라요" in picker and "거래처 대장" in picker
    for key, spec in SPECS.items():
        ok(client, f"/masterdata/{key}/import")
        assert f'hx-get="/masterdata/{key}/import"' in picker  # 왼쪽 목록에서 고른다
        assert 'id="import-pane"' in ok(client, f"/masterdata/import?key={key}")
        assert client.get(f"/masterdata/{key}/import/template.xlsx").status_code == 200
        if spec.screens and key != "codes":  # 코드표는 전용 화면 (test_code_table)
            listing = ok(client, f"/masterdata/{key}")
            ok(client, f"/masterdata/{key}/new")
            first = re.search(rf'href="(/masterdata/{key}/(?!new|import)[^"]+)"', listing)
            if first:  # 수정 화면 (데모 데이터가 있는 기준정보)
                ok(client, first.group(1))
            else:
                # 준비비 기준 단가는 시연 데이터에 넣지 않는다 (없으면 0원, 12/24)
                # 부속품 구매 단가도 넣지 않는다: 넣으면 데모 발주(공급사)가 바뀐다 (12/26)
                assert key in ("equipment", "prep-rates", "accessory-prices"), (
                    f"{key}: 데모 데이터가 없어요"
                )
    ok(
        client,
        "/masterdata/customers/00105".replace(
            "00105", str(db.scalar(select(Customer.id).where(Customer.code == "00105")))
        ),
    )
    for c in "FIPSRA":
        ok(client, f"/masterdata/items/new?category={c}")
    page = ok(client, "/masterdata/items?q=데모 화장품")  # 고객 이름으로 검색 (변경 검토 2.5)
    assert "F001050002300" in page
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None
    for tab in ("basic", "components", "routing", "history", "spec"):
        ok(client, f"/masterdata/items/{box.id}?tab={tab}")
    part = client.get(
        f"/masterdata/items/{box.id}?tab=components",
        headers={"HX-Request": "true", "HX-Target": "tab"},
    )
    assert "I001050005100" in part.text and "<html" not in part.text
    lay = db.scalar(select(Layout).where(Layout.code == "L00105001201"))
    assert lay is not None
    assert "93.1" in ok(client, f"/masterdata/layouts/{lay.id}")  # 사용률 (판 사양 탭)
    page = ok(client, f"/masterdata/layouts/{lay.id}?tab=lines")
    assert "100.0%" in page  # 박스 + 같은 판 속지: 조 수 배부 박스 100%
    for tab in ("routing", "tools", "usage", "history"):
        ok(client, f"/masterdata/layouts/{lay.id}?tab={tab}")
    ok(client, "/masterdata/layouts")
    ok(client, "/masterdata/layouts/new")
    # 검색 결과만 다시 그릴 때(HX-Target=results)도 매크로가 보여야 한다 (12/23)
    part = client.get("/masterdata/layouts", headers={"HX-Request": "true", "HX-Target": "results"})
    assert part.status_code == 200 and "L00105001201" in part.text


def test_item_codes_show_names(client: TestClient, db: Session) -> None:
    """고객·공정·단위 같은 코드 칸은 코드와 이름을 같이 보여 준다. 품목 태그도 보인다."""
    box = db.scalar(select(Item).where(Item.code == "F001050002300"))
    assert box is not None and box.customer is not None
    customer = f"{box.customer.code} {box.customer.name}"
    page = ok(client, f"/masterdata/items/{box.id}?tab=basic")
    assert f"<dd>{customer}</dd>" in page  # 고칠 수 없는 칸
    assert "합지</span>" in page  # 원지 + 원단 → 합지 태그
    listing = ok(client, "/masterdata/items?category=F")
    assert "합지</span>" in listing
    assert f"{box.customer.code}</span> {box.customer.name}" in listing
    comps = ok(client, f"/masterdata/items/{box.id}?tab=components")
    # 공정 투입이면 투입 공정 이름, 접착·조립이 둘 다 있으면 고르기 (12/28)
    assert "에 투입</span>" in comps or "에 투입</option>" in comps


def test_create_customer_by_form(client: TestClient, db: Session) -> None:
    r = client.post(
        "/masterdata/customers/new", data={"name": "새 고객", "code": ""}, follow_redirects=False
    )
    assert r.status_code == 303 and "msg=created" in r.headers["location"]
    created = db.scalar(select(Customer).where(Customer.name == "새 고객"))
    assert created is not None and created.code == "00106"  # 00105 다음
    page = client.get(r.headers["location"]).text
    assert 'id="flash"' in page and "등록했어요" in page


def test_form_errors_are_shown(client: TestClient) -> None:
    r = client.post("/masterdata/customers/new", data={"name": ""})
    assert r.status_code == 422 and "넣어 주세요" in r.text


def test_item_create_warns_duplicate_then_allows(client: TestClient, db: Session) -> None:
    data = {
        "category": "F",
        "name": "칼라합지박스 (패드 2장 세트)",
        "customer_id": "00105",
        "paper_item_id": "PMNL350",  # 원지 + 원단 → 합지 (12/14)
        "board_item_id": "SK01E0",
        "length": "150",
        "width": "100",
        "height": "120",
    }
    r = client.post("/masterdata/items/new", data=data, follow_redirects=False)
    assert r.status_code == 422 and "비슷한 품목" in r.text
    r = client.post(
        "/masterdata/items/new", data={**data, "allow_duplicate": "on"}, follow_redirects=False
    )
    assert r.status_code == 303
    names = db.scalars(select(Item).where(Item.name == "칼라합지박스 (패드 2장 세트)")).all()
    assert len(names) == 2


def test_business_error_becomes_toast(client: TestClient, db: Session) -> None:
    insert = db.scalar(select(Item).where(Item.code == "I001050005100"))
    assert insert is not None
    r = client.post(
        f"/masterdata/items/{insert.id}/routing",
        data={"seq": "500", "process_code": "OP02"},
        headers={"HX-Request": "true", "HX-Target": "tab"},
    )
    assert r.status_code == 422 and r.headers["HX-Reswap"] == "none"
    assert "세부 공정" in json.loads(r.headers["HX-Trigger"])["toast"]["message"]


def test_layout_line_up_change_recalculates(client: TestClient, db: Session) -> None:
    lay = db.scalar(select(Layout).where(Layout.code == "L00105001201"))
    assert lay is not None
    line = lay.lines[1]
    r = client.post(
        f"/masterdata/layouts/{lay.id}/lines/{line.id}",
        data={"up": "2"},
        headers={"HX-Request": "true", "HX-Target": "layout-body"},
    )
    assert r.status_code == 200 and "<html" not in r.text
    db.refresh(lay)
    assert lay.total_up == 4


def _xlsx(rows: Sequence[Sequence[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for row in rows:
        ws.append(list(row))  # pyright: ignore[reportArgumentType]
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_excel_import_validates_then_registers(client: TestClient, db: Session) -> None:
    tpl = load_workbook(
        io.BytesIO(client.get("/masterdata/customers/import/template.xlsx").content)
    )
    header = [c.value for c in tpl.worksheets[0][1]]
    name_col = next(i for i, h in enumerate(header) if str(h).startswith("고객명"))

    code_col = next(i for i, h in enumerate(header) if str(h).startswith("고객 코드"))

    def row(name: str, code: str | None = None) -> list[object]:
        r: list[object] = [None] * len(header)
        r[name_col], r[code_col] = name, code
        return r

    bad = _xlsx([header, row("엑셀 고객 1"), row("엑셀 고객 X", code="12AB")])
    r = client.post("/masterdata/customers/import", files={"upload": ("c.xlsx", bad)})
    assert r.status_code == 200 and "오류가 있으면" in r.text
    assert db.scalar(select(Customer).where(Customer.name == "엑셀 고객 1")) is None

    good = _xlsx([header, row("엑셀 고객 1"), row("엑셀 고객 2")])
    r = client.post("/masterdata/customers/import", files={"upload": ("c.xlsx", good)})
    assert "2행 등록하기" in r.text
    assert db.scalar(select(Customer).where(Customer.name == "엑셀 고객 1")) is None  # 검증만
    file_id = re.search(r'name="file_id" value="(\d+)"', r.text)
    assert file_id
    r = client.post("/masterdata/customers/import/confirm", data={"file_id": file_id.group(1)})
    assert r.status_code == 200 and "등록 완료" in r.text
    assert db.scalar(select(Customer).where(Customer.name == "엑셀 고객 2")) is not None
    assert 'href="/masterdata/customers"' in r.text  # 결과는 해당 기준정보 화면에서 확인


def test_excel_import_pane_only(client: TestClient) -> None:
    """일괄 등록 화면 오른쪽 칸을 바꾸는 요청은 그 칸만 그린다 (12/22)."""
    h = {"HX-Request": "true", "HX-Target": "import-pane"}
    r = client.get("/masterdata/items-F/import", headers=h)
    assert r.status_code == 200
    assert r.text.lstrip().startswith('<div id="import-pane"') and "<html" not in r.text
    assert 'href="/masterdata/items?category=F"' in r.text


def test_excel_same_name_shows_matches(client: TestClient, db: Session) -> None:
    """이름이 같은 항목이 있으면 검증 결과에 그 내용을 보여준다 (12/22)."""
    from app.web.erp.masters.excel import Row, run_import

    old = db.scalars(select(Customer).order_by(Customer.code)).first()
    assert old is not None
    rows = [
        Row(2, {"code": None, "name": f" {old.name.upper()} "}, []),  # 기존 고객과 같은 이름
        Row(3, {"code": None, "name": "엑셀 같은 이름"}, []),
        Row(4, {"code": None, "name": "엑셀 같은 이름"}, []),  # 같은 파일 3행과 같은 이름
    ]
    first, second, third = run_import(db, SPECS["customers"], rows, {})
    assert [m.code for m in first.matches] == [old.code]
    assert first.matches[0].url == f"/masterdata/customers/{old.code}"
    assert second.matches == []
    assert [m.row for m in third.matches] == [3] and third.matches[0].url is None

    tpl = load_workbook(
        io.BytesIO(client.get("/masterdata/customers/import/template.xlsx").content)
    )
    header = [c.value for c in tpl.worksheets[0][1]]
    name_col = next(i for i, h in enumerate(header) if str(h).startswith("고객명"))
    line: list[object] = [None] * len(header)
    line[name_col] = old.name
    r = client.post(
        "/masterdata/customers/import", files={"upload": ("c.xlsx", _xlsx([header, line]))}
    )
    assert "이름이 같은 항목이 있는 행이 1개예요" in r.text
    assert f'href="/masterdata/customers/{old.code}"' in r.text

    # 품목: 같은 분류·같은 고객의 같은 품목명이면 고객·규격·태그를 함께 보여준다
    item = db.scalars(
        select(Item).where(Item.category == "F", Item.customer_id.is_not(None))
    ).first()
    assert item is not None
    cust = db.get(Customer, item.customer_id)
    assert cust is not None
    raw = {"name": item.name, "customer_id": cust.code}
    [res] = run_import(db, SPECS["items-F"], [Row(2, raw, [])], {})
    found = [m for m in res.matches if m.code == item.code]
    assert found and f"고객 {cust.name}" in found[0].detail
    assert found[0].url == f"/masterdata/items/{item.id}"


def test_excel_blank_active_is_not_no(client: TestClient, db: Session) -> None:
    """「사용」을 비우면 등록은 사용(Y), 수정은 그대로 둔다 (12/20)."""
    from app.web.erp.masters.excel import Row, run_import

    def put(**raw: object) -> Customer:
        [res] = run_import(db, SPECS["customers"], [Row(2, dict(raw), [])], {})
        assert res.error is None, res.error
        return db.scalars(select(Customer).where(Customer.code == res.code)).one()

    c = put(code=None, name="엑셀 고객 사용", is_active=None)
    assert c.is_active is True
    assert put(code=c.code, name="엑셀 고객 사용", is_active="N").is_active is False
    assert put(code=c.code, name="이름만 바꿈", is_active=None).is_active is False
    assert put(code=c.code, name="이름만 바꿈", is_active="Y").is_active is True
    assert put(code=c.code, name="또 바꿈", is_active=" ").is_active is True


def test_view_only_user_cannot_edit(client: TestClient, make_user: Callable[..., AppUser]) -> None:
    viewer = TestClient(app)
    app.dependency_overrides.pop(get_db, None)
    login(viewer, make_user(roles=("design",)))  # 디자인: 조회만 (4.8 안)
    page = viewer.get("/masterdata/customers")
    assert page.status_code == 200 and "새로 등록" not in page.text
    assert viewer.get("/masterdata/customers/new").status_code == 403
    assert viewer.get("/masterdata/process-rates").status_code == 403  # 단가는 data.price


def test_list_rows_per_page(client: TestClient, db: Session) -> None:
    """보기 줄 수 (12/18): 주소의 size → 쿠키(gp-rows) → 기본 50. 정한 값만 받는다."""

    def shown(url: str) -> tuple[int, str]:
        page = ok(client, url)
        body = page.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        selected = re.search(r'<option value="(\d+)" selected>\d+줄씩', page)
        return body.count("<tr"), selected.group(1) if selected else ""

    from app.web.erp.masters.engine import create_obj

    url = "/masterdata/process-details"
    for i in range(25):  # 세부 공정을 더해 20줄을 넘게
        values = {"process_code": "OP03", "code": f"T{i:02d}", "name": f"테스트 {i}"}
        create_obj(db, SPECS["process-details"], values | {"sort_order": 900 + i})
    db.flush()
    assert shown(f"{url}?size=20") == (20, "20")
    assert shown(f"{url}?size=20&page=2")[0] > 0
    assert shown(f"{url}?size=7")[1] == "50"  # 정한 값이 아니면 기본
    client.cookies.set("gp-rows", "20")
    assert shown(url) == (20, "20")  # 쿠키로 기억
    assert shown("/masterdata/items")[1] == "20"  # 품목 목록도 같은 값
    client.cookies.delete("gp-rows")


def test_item_state_is_use_or_not(client: TestClient, db: Session) -> None:
    """품목 상태는 사용 / 사용 안 함 둘뿐이다. 등록하면 바로 사용 (12/21)."""
    item = db.scalar(select(Item).where(Item.code == "I001050005100"))
    assert item is not None
    page = f"/masterdata/items/{item.id}"
    items = "/masterdata/items?category=I"
    assert "● 사용<" in ok(client, page) and f"{page}/confirm" not in ok(client, page)
    assert item.code in ok(client, items) and item.code not in ok(client, items + "&use=off")

    r = client.post(f"{page}/active", data={"active": "false"}, follow_redirects=False)
    assert r.status_code == 303
    assert "● 사용 안 함<" in ok(client, page)
    assert item.code not in ok(client, items)
    assert item.code in ok(client, items + "&use=off")
    assert item.code in ok(client, items + "&use=all")
