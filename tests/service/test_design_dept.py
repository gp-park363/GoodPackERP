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
        "/sales/requests/die",
        "/sales/requests/die?status=",
        "/design/dies",
        "/design/dies?view=all",
        "/design/proofs",
        "/design/proofs?tab=all",
        "/design/cip",
        "/design/cip?tab=all",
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
    assert 'class="tab" href="/sales/designs">디자인</a>' in tabs  # 묶음 탭 = 첫 하위 메뉴로
    # 목형 묶음 탭 = 첫 하위 메뉴 목형 작업 (12/25 목형 메뉴 정리: 작업 · 대장 · 파일 · 단가)
    # 12/29 1단계: 목형 묶음 첫 하위 메뉴 = 칼선 작업
    assert 'href="/design/dielines/work"' in tabs and ">목형</a>" in tabs
    assert 'class="tab" href="/production/plates">출력</a>' in tabs  # 출력 작업 먼저 (12/25)
    sub = page.split('aria-label="목형 하위 메뉴"')[1].split("</nav>")[0]
    for href in ("/masterdata/assets", "/design/die-files"):
        assert f'class="" href="{href}"' in sub
    assert 'class="is-active" href="/design/dies" aria-current="page">목형 작업</a>' in sub
    assert "/sales/requests/die" not in sub
    assert 'href="/sales/requests"' not in sub and "/design/output" not in sub
    assert 'href="/design">디자인 전체</a>' in page  # 탭이 아니라 버튼

    # 12/25 디자인 메뉴 정리: 작업 · 대장 · 파일 (의뢰 받기·인쇄 사양 확정은 디자인 작업 안에서)
    page = ok(v2, "/sales/designs")
    sub = page.split('aria-label="디자인 하위 메뉴"')[1].split("</nav>")[0]
    for label in ("디자인 작업", "디자인 대장", "디자인 파일", "박·수지판 대장"):
        assert f">{label}</a>" in sub
    for label in ("디자인 의뢰", "인쇄 사양 확정", "디자인 검토"):
        assert f">{label}</a>" not in sub
    assert 'class="tab is-active" href="/sales/designs" aria-current="true">디자인</a>' in page
    out = ok(v2, "/design/proofs")
    sub = out.split('aria-label="출력 하위 메뉴"')[1].split("</nav>")[0]
    labels = [t.split(">")[-1] for t in sub.split("</a>")[:-1]]
    assert labels == ["출력 작업", "교정지", "CIP"]
    page = ok(v2, "/design/die-files")
    assert 'class="tab is-active" href="/design/dielines/work" aria-current="true">목형</a>' in page
    sub = page.split('aria-label="목형 하위 메뉴"')[1].split("</nav>")[0]
    assert 'class="is-active" href="/design/die-files" aria-current="page">목형 파일</a>' in sub
    hub = ok(v2, "/design")
    for t in ("디자인실 업무", "목형실 업무", "출력실 업무", 'href="/design/dies"'):
        assert t in hub
    # 기준정보 (12/17): 묶음과 단독 메뉴가 섞인다. 단독 메뉴는 하위 메뉴 없이 탭
    md = ok(v2, "/masterdata/customers")
    tabs = md.split('class="tabs v2-tabs"')[1].split("</nav>")[0]
    labels = [t.split(">")[-1] for t in tabs.split("</a>")[:-1]]
    assert labels == [
        "품목 대장", "판 대장", "거래처 대장", "공정 대장", "설비 대장", "금형 대장",
        "창고 대장",
    ]  # fmt: skip
    active = 'class="tab is-active" href="/masterdata/customers" aria-current="true">거래처 대장'
    assert active in md
    sub = md.split('aria-label="거래처 대장 하위 메뉴"')[1].split("</nav>")[0]
    assert ">고객</a>" in sub and ">협력사</a>" in sub
    prices = ok(v2, "/masterdata/material-prices")
    assert ">단가</a>" in prices and 'aria-label="부자재 하위 메뉴"' in prices  # 관리 › 부자재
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
    for path in ("/design/dies", "/sales/requests/die"):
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
    # 교정지·CIP 목록 (12/25): 줄 안에서 넣고 그 목록으로 돌아온다
    r = client.get("/design/output", follow_redirects=False)
    assert r.headers["location"] == "/design/proofs"
    assert d.code not in ok(client, "/design/proofs")  # 입력 전만 (교정지 번호 넣음)
    assert "P-2612-09" in ok(client, "/design/proofs?tab=done")
    r = client.post(
        f"/design/output/{d.id}",
        data={"proof_no": "P-2612-10", "spot_data": "", "back": "/design/proofs?tab=all"},
        follow_redirects=False,
    )
    assert r.headers["location"].startswith("/design/proofs?tab=all") and d.proof_no == "P-2612-10"
    assert "CIP3 A면" in ok(client, f"/design/cip?tab=done&q={lay.code}")
    r = client.post(
        f"/design/output/{d.id}/cip",
        data={"layout_id": str(lay.id), "data": "CIP3 B면", "back": "/design/cip?tab=all"},
        follow_redirects=False,
    )
    assert r.headers["location"].startswith("/design/cip?tab=all")
    assert "CIP3 B면" in ok(client, f"/design/cip?tab=all&q={lay.code}")
    tab = ok(client, "/ui/stats/tab?t=/design/cip&tab=done")
    assert 'is-active" href="/design/cip?tab=done"' in tab and "입력 전" in tab


def test_register_design_file_upload(client: TestClient, db: Session) -> None:  # noqa: F811
    """디자인 파일은 디자인 작업에 올리고 (12/25 디자인 메뉴 정리), 새 디자인 파일을 올리면
    전 파일은 지난 파일이 된다. 대장에는 파일 링크, 디자인 파일 메뉴에서 모아 본다."""
    from app.domain.sales import design_files as dfiles
    from app.domain.sales import rules as sales_rules
    from app.domain.sales.models import Design

    assert seed_sales_demo(db)
    d = db.scalars(select(Design).where(Design.status.in_(sales_rules.DESIGN_USABLE))).first()
    assert d is not None and not dfiles.current(db, design_id=d.id, kind="design")

    r = client.post(
        f"/sales/designs/{d.id}/files",
        data={"kind": "design", "note": "원본"},
        files={"file": ("box.ai", b"%!PS-Adobe", "application/postscript")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    (first,) = dfiles.current(db, design_id=d.id, kind="design")
    assert first.file_id != d.confirmed_file_id
    r = client.get(f"/design/files/{first.id}/download")
    assert r.status_code == 200 and r.content == b"%!PS-Adobe"
    assert "box.ai" in ok(client, f"/sales/designs/{d.id}")
    assert f'href="/design/files/{first.id}/download"' in ok(client, "/design/register")
    assert "box.ai" in ok(client, f"/design/files?q={d.code}")

    r = client.post(
        "/design/files",
        data={"design": d.code, "kind": "design"},
        files={"file": ("box-v2.ai", b"v2", "application/postscript")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    (now,) = dfiles.current(db, design_id=d.id, kind="design")
    db.refresh(first)
    assert now.id != first.id and first.replaced_at is not None
    page = ok(client, f"/design/files?q={d.code}")
    old_link = f'href="/design/files/{first.id}/download"'
    assert "box-v2.ai" in page and old_link not in page
    assert old_link in ok(client, f"/design/files?q={d.code}&view=all")
