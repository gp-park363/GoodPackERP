"""디자인부 업무 (12/14): 디자인실·목형실·출력실 화면과 메뉴, 목형실 역할."""

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.masterdata.models import Item
from app.domain.sales.demo import seed_sales_demo
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처
from tests.service.test_ui_v2 import v2  # noqa: F401


def test_design_dept_screens_open(client: TestClient, db: Session) -> None:  # noqa: F811
    assert seed_sales_demo(db)
    for path in (
        "/design/print",
        "/design/print?view=all",
        "/design/blanks",
        "/design/blanks?view=all",
        "/design/dies",
        "/design/dies?view=all",
        "/design/output",
        "/design/output?view=all",
    ):
        ok(client, path)
    box = db.scalars(select(Item).where(Item.category == "F", Item.is_active.is_(True))).first()
    assert box is not None
    page = ok(client, f"/design/blanks/{box.id}")
    assert 'id="blank-spec"' in page and 'id="item-dies"' in page


def test_v2_design_menu_three_levels(v2: TestClient) -> None:  # noqa: F811
    """3단 (기준정보 › 품목 대장 › 분류처럼): 디자인 › 디자인·목형·출력 › 하위 메뉴."""
    page = ok(v2, "/design/dies")
    assert '<h1 class="page-title">디자인</h1>' in page
    tabs = page.split('aria-label="디자인 묶음"')[1].split("</nav>")[0]
    assert 'class="tab" href="/sales/requests">디자인</a>' in tabs  # 묶음 탭 = 첫 하위 메뉴로
    # 목형 묶음 탭 = 첫 하위 메뉴 목형 의뢰 (12/24 의뢰 분리)
    assert 'class="tab is-active" href="/sales/requests/die" aria-current="true">목형</a>' in tabs
    assert 'class="tab" href="/design/output">출력</a>' in tabs
    sub = page.split('aria-label="목형 하위 메뉴"')[1].split("</nav>")[0]
    for href in ("/sales/requests/die", "/design/blanks", "/masterdata/assets"):
        assert f'class="" href="{href}"' in sub
    assert 'class="is-active" href="/design/dies" aria-current="page">목형 발주</a>' in sub
    assert 'href="/sales/requests"' not in sub and "/design/output" not in sub
    assert 'href="/design">디자인 전체</a>' in page  # 탭이 아니라 버튼

    page = ok(v2, "/sales/requests")
    sub = page.split('aria-label="디자인 하위 메뉴"')[1].split("</nav>")[0]
    for label in ("디자인 의뢰", "디자인 작업", "인쇄 사양 확정"):
        assert f">{label}</a>" in sub
    assert ">디자인 검토</a>" not in sub  # 12/17 디자인 의뢰 화면에 합쳤다
    assert 'class="tab is-active" href="/sales/requests" aria-current="true">디자인</a>' in page
    assert 'aria-label="출력 하위 메뉴"' in ok(v2, "/design/output")
    page = ok(v2, "/sales/requests/die")
    assert 'class="tab is-active" href="/sales/requests/die" aria-current="true">목형</a>' in page
    sub = page.split('aria-label="목형 하위 메뉴"')[1].split("</nav>")[0]
    assert 'class="is-active" href="/sales/requests/die" aria-current="page">목형 의뢰</a>' in sub
    hub = ok(v2, "/design")
    for t in ("디자인실 업무", "목형실 업무", "출력실 업무", 'href="/design/dies"'):
        assert t in hub
    # 기준정보 (12/17): 묶음과 단독 메뉴가 섞인다. 단독 메뉴는 하위 메뉴 없이 탭
    md = ok(v2, "/masterdata/customers")
    tabs = md.split('class="tabs v2-tabs"')[1].split("</nav>")[0]
    labels = [t.split(">")[-1] for t in tabs.split("</a>")[:-1]]
    assert labels == [
        "품목 대장", "판 대장", "거래처 대장", "공정 대장", "설비 대장", "금형 대장",
        "자재 단가 대장", "창고 대장",
    ]  # fmt: skip
    active = 'class="tab is-active" href="/masterdata/customers" aria-current="true">거래처 대장'
    assert active in md
    sub = md.split('aria-label="거래처 대장 하위 메뉴"')[1].split("</nav>")[0]
    assert ">고객</a>" in sub and ">협력사</a>" in sub
    prices = ok(v2, "/masterdata/material-prices")
    assert ">자재 구매 단가</a>" in prices and 'aria-label="자재 단가 대장 하위 메뉴"' in prices
    # 품목 대장 › 분류 하위 메뉴 (12/17): 같은 목록, 주소의 category로 하위 메뉴가 정해진다
    items = ok(v2, "/masterdata/items?category=P")
    sub = items.split('aria-label="품목 대장 하위 메뉴"')[1].split("</nav>")[0]
    assert '"/masterdata/items?category=P" aria-current="page">원지</a>' in sub
    assert "전체</a>" not in sub and ">완제품</a>" in sub and 'name="category" value="P"' in items
    assert '<h1 class="page-title">기준정보</h1>' in items  # 탭 화면
    # 전체는 메뉴에서 뺐다 (12/21): 링크로 열면 품목 대장 묶음에 남는다
    every = ok(v2, "/masterdata/items")
    assert 'href="/masterdata/items?category=F" aria-current="true">품목 대장</a>' in every
    new = ok(v2, "/masterdata/items/new?category=S")
    assert 'aria-current="page">원단</a>' in new
    eq = ok(v2, "/equipment/logs")
    assert 'aria-label="설비 대장 하위 메뉴"' in eq or 'aria-label="설비 하위 메뉴"' in eq
    loc = ok(v2, "/masterdata/locations")
    assert 'aria-label="창고 대장 하위 메뉴"' in loc and 'aria-current="page">위치</a>' in loc
    assert 'class="tab" href="/masterdata/layouts"' in md  # 판 대장은 기준정보 (12/24)
    assert "/masterdata/layouts" not in sub  # 목형 하위 메뉴에서는 뺐다


def test_die_room_role(client: TestClient, make_user) -> None:  # noqa: F811
    c = login_as(("design_die",), make_user)
    for path in ("/design/dies", "/design/blanks"):
        assert '<h1 class="page-title">디자인</h1>' in ok(c, path), path
    assert '<h1 class="page-title">기준정보</h1>' in ok(c, "/masterdata/layouts")  # 판 대장


def test_output_data_in_output_menu(client: TestClient, db: Session) -> None:  # noqa: F811
    """출력실 데이터·CIP는 디자인 정보가 아니라 디자인 › 출력 메뉴에서 관리 (12/14)."""
    from tests.service.test_master_bundle2 import _first_design, _layout

    assert seed_sales_demo(db)
    d, lay = _first_design(db), _layout(db)
    design_page = ok(client, f"/sales/designs/{d.id}")
    assert f'href="/design/output/{d.id}"' in design_page
    assert 'name="proof_no"' not in design_page and "/cip" not in design_page
    assert client.post(f"/sales/designs/{d.id}/output", data={"proof_no": "x"}).status_code in (
        404,
        405,
    )

    page = ok(client, f"/design/output/{d.id}")
    assert 'name="proof_no"' in page and f'value="{lay.id}"' in page
    r = client.post(
        f"/design/output/{d.id}",
        data={"proof_no": "P-2612-09", "spot_data": "PANTONE 186C"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and d.proof_no == "P-2612-09"
    r = client.post(
        f"/design/output/{d.id}/cip",
        data={"layout_id": str(lay.id), "data": "CIP3 A면"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "CIP3 A면" in ok(client, f"/design/output/{d.id}")
    assert f'href="/design/output/{d.id}"' in ok(client, "/design/output?view=all")


def test_register_design_file_upload(client: TestClient, db: Session) -> None:  # noqa: F811
    """디자인 대장에서 디자인 파일(원본 데이터)을 올리고 바꾼다 (12/22). 컨펌본과 따로."""
    from app.domain.sales import rules as sales_rules
    from app.domain.sales.models import Design

    assert seed_sales_demo(db)
    d = db.scalars(select(Design).where(Design.status.in_(sales_rules.DESIGN_USABLE))).first()
    assert d is not None and d.design_file_id is None
    page = ok(client, "/design/register")
    assert f'action="/design/register/{d.id}/file"' in page

    r = client.post(
        f"/design/register/{d.id}/file",
        files={"file": ("box.ai", b"%!PS-Adobe", "application/postscript")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db.refresh(d)
    first = d.design_file_id
    assert first is not None and first != d.confirmed_file_id
    r = client.get(f"/sales/designs/{d.id}/files/{first}")
    assert r.status_code == 200 and r.content == b"%!PS-Adobe"
    assert "box.ai" in ok(client, f"/sales/designs/{d.id}")

    r = client.post(
        f"/design/register/{d.id}/file",
        files={"file": ("box-v2.ai", b"v2", "application/postscript")},
        follow_redirects=False,
    )
    db.refresh(d)
    assert r.status_code == 303 and d.design_file_id not in (None, first)
