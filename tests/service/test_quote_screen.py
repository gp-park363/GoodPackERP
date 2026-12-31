"""견적 화면 (12/31 box_cals 견적 이식 7-3): 등록 → 박스 → 견적 시트 → 확정 → 견적서.

box_cals의 화면 시험을 옮긴 것. 저장은 화면이 보내는 값 그대로(fields) 한다."""

# pyright: basic, reportArgumentType=false, reportOptionalMemberAccess=false
# pyright: reportOptionalSubscript=false, reportOptionalIterable=false
# pyright: reportOperatorIssue=false, reportCallIssue=false
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from html import unescape
from math import ceil

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, delete, select
from sqlalchemy.orm import Session

import app.core.models
from app.calc import cutting
from app.core.auth.models import AppUser
from app.core.db import get_db
from app.domain.masterdata import service as md
from app.domain.masterdata.models import (
    Customer,
    CustomerAddress,
    PrepRate,
    ProcessRate,
    ProcessRateTier,
    SheetPrice,
    SheetPriceSize,
)
from app.domain.sales import quote_sheet as qs
from app.domain.sales import service as svc
from app.domain.sales.models import Quote, QuoteOption, QuoteOptionProcess
from app.web.erp.main import app
from tests.service.test_auth import csrf_of, login
from tests.service.test_golden import db, original_base  # noqa: F401

pytestmark = pytest.mark.db

HX = {"HX-Request": "true", "HX-Target": "quote-sheet"}
BOX = {
    "name": "상자",
    "box_type": "BT05",
    "length": "120",
    "width": "60",
    "height": "180",
    "paper_item_id": "PSCB300",
}
PACK = ("200", "40")  # 박스당 개수, 파렛트당 박스 수  # fmt: skip


_db: list[Session] = []


@contextmanager
def SessionLocal() -> Iterator[Session]:
    """지금 저장된 값을 본다. 안에서 바꾼 것은 되돌린다."""
    now = _db[-1]
    now.expire_all()
    sp = now.begin_nested()
    try:
        yield now
    finally:
        if sp.is_active:
            sp.rollback()


def _clear(db: Session) -> None:  # noqa: F811
    """단가 표만 지운다. wipe_all은 표를 잠가 로그인(다른 연결)이 기다린다."""
    for m in (SheetPriceSize, SheetPrice, ProcessRateTier, ProcessRate, PrepRate):
        db.execute(delete(m))


@pytest.fixture(scope="module")
def seeded() -> Iterator[Connection]:
    """box_cals 원본 단가 (한 번만 넣는다)."""
    with original_base(_clear) as conn:
        yield conn


@pytest.fixture
def web(make_user: Callable[..., AppUser], db: Session, storage) -> Iterator[TestClient]:  # noqa: F811
    def override() -> Iterator[Session]:
        db.commit()  # 요청마다 따로 (savepoint): 되돌려도 그 요청만
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise

    c = TestClient(app)
    login(c, make_user(roles=("sysadmin",)))
    c.headers["X-CSRF-Token"] = csrf_of(c.get("/").text)
    app.dependency_overrides[get_db] = override
    _db.append(db)
    yield c
    _db.pop()
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def place(web: TestClient, db: Session) -> tuple[str, int]:  # noqa: F811
    """(고객 코드, 납품 주소)."""
    cust = db.scalars(select(Customer).where(Customer.is_active)).first()
    assert cust
    addr = CustomerAddress(customer_id=cust.id, kind="시험", address="시험")
    db.add(addr)
    db.flush()
    return cust.code, addr.id


def fields(html: str) -> dict[str, str]:
    """브라우저가 보낼 값."""
    out: dict[str, str] = {}
    for tag in re.findall(r"<input\b[^>]*>", html):
        a = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if "name" not in a or " disabled" in tag:
            continue
        if a.get("type") in ("checkbox", "radio") and not re.search(r"\schecked", tag):
            continue
        out[a["name"]] = unescape(a.get("value", ""))
    for name, body in re.findall(r'<select\b[^>]*?name="([^"]+)"[^>]*>(.*?)</select>', html, re.S):
        m = re.search(r'<option value="([^"]*)"[^>]*\sselected', body)
        first = re.search(r'<option value="([^"]*)"', body)
        out[name] = m[1] if m else first[1] if first else ""
    for name, body in re.findall(r'<textarea\b[^>]*?name="([^"]+)"[^>]*>(.*?)</textarea>', html):
        out[name] = unescape(body)
    return out


class Sheet:
    def __init__(self, web: TestClient, place: tuple[str, int], *boxes: dict[str, str]) -> None:
        self.web = web
        data = {"customer_id": place[0], "address_id": place[1], "margin_rate": "20"}
        data |= {f"tier-{i}": n for i, n in enumerate(("1,000", "5,000", "10,000"), 1)}
        for i, b in enumerate(boxes, 1):
            data |= {f"box-new{i}-{k}": v for k, v in b.items()}
        r = web.post("/sales/quotes/new", data=data, follow_redirects=False)
        assert r.status_code == 303, re.findall(r"(?s)role=.alert.[^>]*>(.*?)</", r.text)
        self.url = r.headers["location"].split("?")[0]
        self.html = web.get(self.url).text

    def pack(self, per_box: str, per_pallet: str, opt: int | None = None) -> None:
        """안(비우면 모든 안)의 박스마다 포장 수량을 넣는다."""
        with SessionLocal() as s:
            ids = [b.id for o in self.db(s).options if opt in (None, o.id) for b in o.boxes]
        one = {f"ob{i}-pack-bundle_qty": per_box for i in ids}
        self.save("", **(one | {f"ob{i}-pack-pallet_bundles": per_pallet for i in ids}))

    def save(self, then: str = "", ok: bool = True, **change: str) -> str:
        data = fields(self.html) | change | {"then": then}
        r = self.web.post(f"{self.url}/save", data=data, headers=HX)
        if ok:
            assert r.status_code == 200, r.headers.get("HX-Trigger")
            self.html = r.text
            return r.text
        assert r.status_code >= 400
        return json.loads(r.headers["HX-Trigger"])["toast"]["message"]

    @property
    def opts(self) -> list[int]:
        return [int(x) for x in re.findall(r'id="opt-(\d+)"', self.html)]

    def db(self, s: Session) -> Quote:
        q = s.get(Quote, int(self.url.rsplit("/", 1)[1]))
        assert q
        return q


@pytest.fixture
def sheet(web: TestClient, place: tuple[str, int]) -> Sheet:
    sh = Sheet(web, place, BOX)
    sh.save("add")
    sh.pack(*PACK)
    o = sh.opts[0]
    sh.save("", **{f"o{o}-print_method": "offset", f"o{o}-front_colors": "4"})
    html = sh.save(f"layout:{o}")
    sh.save(re.findall(r'value="(apply:[^"]+)"', html)[0])
    return sh


def test_layout_fills_sheet_and_price(sheet: Sheet) -> None:
    with SessionLocal() as s:
        q = sheet.db(s)
        o = q.options[0]
        assert o.boxes[0].up > 1 and o.sheet_length and o.sheet_price
        assert [t.qty for t in o.boxes[0].tiers] == [1000, 5000, 10000]
        for t in o.boxes[0].tiers:
            assert t.unit_price == ceil(t.unit_cost / Decimal("0.8"))
            total = sum(Decimal(str(r["amount"])) for r in t.detail)
            assert abs(total - t.total_cost) <= 2  # 근거의 합 = 제조원가
        # 200개 × 40박스 = 파렛트당 8,000개
        assert [(f.pallets, f.amount) for f in o.freights] == [(1, 50000), (1, 50000), (2, 50000)]


def test_overrides_survive_save_and_reset_when_blank(sheet: Sheet) -> None:
    with SessionLocal() as s:
        o = sheet.db(s).options[0]
        t, f = o.boxes[0].tiers[0].id, o.freights[0].id
    sheet.save("", **{f"t-{t}-price": "333", f"f-{f}-amount": "12,000"})
    sheet.save()
    got = fields(sheet.html)
    assert (got[f"t-{t}-price"], got[f"f-{f}-amount"]) == ("333", "12,000")
    sheet.save("", **{f"t-{t}-price": "", f"f-{f}-amount": ""})
    with SessionLocal() as s:
        o = sheet.db(s).options[0]
        assert o.boxes[0].tiers[0].price_override is None and o.freights[0].override is None


def test_changed_box_updates_layout(sheet: Sheet) -> None:
    """박스 규격을 바꾸면 고른 배치 그대로 칼사이즈·종이 규격이 따라간다. 직접 고친 규격은 둔다."""
    msg, o = "배치를 고른 뒤 바뀌었어요", sheet.opts[0]

    def sizes() -> tuple[int | None, ...]:
        with SessionLocal() as s:
            x = sheet.db(s).options[0]
            return x.blank_length, x.blank_width, x.sheet_length, x.sheet_width

    first = sizes()
    with SessionLocal() as s:
        box = sheet.db(s).boxes[0].id
    assert msg not in sheet.save("", **{f"box-{box}-length": "121"})
    second = sizes()
    assert second[0] != first[0] and second[2:] != first[2:]
    sheet.save("", **{f"o{o}-sheet_length": "1,000", f"o{o}-sheet_width": "1,000"})
    sheet.save("", **{f"box-{box}-length": "120"})
    assert sizes() == (*first[:2], 1000, 1000)
    sheet.save("", **{f"o{o}-sheet_length": "", f"o{o}-sheet_width": ""})
    assert sizes() == first
    assert msg in sheet.save("", **{f"box-{box}-length": "900"})  # 이 배치로는 앉힐 수 없다


def test_sheet_shows_sizes_read_only(sheet: Sheet) -> None:
    """박스 규격·조·칼사이즈·종이 규격 칸은 박스 화면에만 있다."""
    o, html = sheet.opts[0], sheet.html
    at = html.index('견적 시트 <span class="text-sub">안 =')
    for k in ("sheet_length", "sheet_width"):
        assert html.count(f'name="o{o}-{k}"') == 1 and html.index(f'name="o{o}-{k}"') < at
    assert not re.search(rf'name="o{o}-up-', html[at:])
    assert "박스 화면에서 고치기" in html[at:]


def test_plate_cost_is_automatic(sheet: Sheet) -> None:
    """소부 공정은 없다. 판비 = 도수 합 × 판형별 판 단가 (원본 box_cals)."""
    o = sheet.opts[0]
    assert "소부" not in sheet.html

    def plate() -> tuple[Decimal, set[str]]:
        with SessionLocal() as s:
            opt = sheet.db(s).options[0]
            return opt.boxes[0].tiers[0].plate_cost, {p.process_code for p in opt.processes}

    won, codes = plate()
    assert won == 4 * 9000 and "OP00" not in codes
    sheet.save("", **{f"o{o}-press": "hl", f"o{o}-front_spot": "1", f"o{o}-plate_price": "1"})
    assert plate()[0] == 5 * 20000
    sheet.save("", **{f"o{o}-print_method": "uv"})
    assert plate()[0] == 5 * 9000
    sheet.save("", **{f"o{o}-print_method": "flexo"})
    assert plate()[0] == 0


def test_too_small_sheet_warns(sheet: Sheet) -> None:
    assert "보다 작아요" in sheet.save("", **{f"o{sheet.opts[0]}-sheet_length": "300"})


def test_bad_value_changes_nothing(sheet: Sheet) -> None:
    o = sheet.opts[0]
    sheet.save("", ok=False, **{f"o{o}-name": "바뀜", f"o{o}-sheet_price": "abc"})
    with SessionLocal() as s:
        assert sheet.db(s).options[0].name != "바뀜"


def test_option_actions(sheet: Sheet) -> None:
    first = sheet.opts[0]
    sheet.save(f"copy:{first}")
    second = sheet.opts[1]
    sheet.save("", **{f"o{second}-front_colors": "5"})
    assert "is-diff" in sheet.html
    sheet.save(f"exclude:{second}")
    assert "제안 안 함</span>" in sheet.html
    sheet.save(f"include:{second}")
    sheet.save(f"delete:{second}")
    assert sheet.opts == [first]


def test_panel_opens_same_sheet(sheet: Sheet, web: TestClient) -> None:
    """목록에서 누르면 옆 패널로 연다. 패널 틀의 이름(cur 등)이 견적 값을 덮지 않아야 한다."""
    html = web.get(f"{sheet.url}?tab=sheet", headers={"X-GP-Frame": "panel"}).text
    assert f"{{ tab: 'sheet', opt: {sheet.opts[0]} }}" in html
    assert f'id="opt-{sheet.opts[0]}"' in html


def test_popups(sheet: Sheet, web: TestClient) -> None:
    o = sheet.opts[0]
    tier = re.search(r'hx-get="([^"]+/tiers/\d+)"', sheet.html)
    assert tier and "제조원가" in web.get(tier[1]).text
    q = {k: v for k, v in fields(sheet.html).items() if k.startswith(f"o{o}-sheet_")}
    assert "원/매" in web.get(f"{sheet.url}/options/{o}/prices/sheet", params=q).text


def test_confirm_and_reopen(sheet: Sheet, web: TestClient) -> None:
    o = sheet.opts[0]
    with SessionLocal() as s:
        q = sheet.db(s)
        item, tier = q.boxes[0].item_id, q.options[0].boxes[0].tiers[1].unit_price
    pick = {f"pick-{o}": "1", f"qty-{o}-{item}": "5000"}
    r = web.get(f"{sheet.url}/confirm/prices", params=pick).json()
    assert r[f"{o}-{item}"]["price"] == tier
    assert web.get(f"{sheet.url}/confirm").status_code == 200
    web.post(f"{sheet.url}/confirm", data=pick)
    with SessionLocal() as s:
        q = sheet.db(s)
        assert q.status == "confirmed"
        assert q.options[0].boxes[0].confirmed_price == tier
    assert "견적서" in web.get(f"{sheet.url}/document").text
    page = web.get(sheet.url).text
    assert "저장하고 계산" not in page
    r = web.post(f"{sheet.url}/save", data=fields(page) | {"margin_rate": "50"}, headers=HX)
    assert r.status_code >= 400  # 확정한 견적은 고칠 수 없다
    web.post(f"{sheet.url}/reopen")
    assert "저장하고 계산" in web.get(sheet.url).text


def test_gang_and_joint_freight(web: TestClient, place: tuple[str, int]) -> None:
    sh = Sheet(web, place, BOX, BOX | {"name": "둘째"})
    sh.save("add")
    sh.pack(*PACK)
    with SessionLocal() as s:
        a, b = (x.item_id for x in sh.db(s).boxes)
    o = sh.opts[0]
    size = {"sheet_length": "765", "sheet_width": "505", "sheet_price": "100"}
    size |= {"print_method": "none"}
    size |= {f"up-{a}": "2", f"up-{b}": "1"}
    sh.save("", **{f"o{o}-{k}": v for k, v in size.items()})
    with SessionLocal() as s:
        ratios = [x.allocation_ratio for x in sh.db(s).options[0].boxes]
        assert sum(ratios) == 1 and ratios[0] > ratios[1]
    assert f'value="gang-apply:{o}:' in sh.save(f"layout:{o}")

    # 안 둘로 나눠 한 차로: 운송비 한 번
    sh.save(f"copy:{o}")
    o2 = sh.opts[1]
    sh.save("", **{f"o{o}-up-{b}": "0", f"o{o2}-up-{a}": "0"})
    pick = {f"pick-{o}": "1", f"pick-{o2}": "1", f"qty-{o}-{a}": "1000", f"qty-{o2}-{b}": "1000"}
    url = f"{sh.url}/confirm/prices"
    apart = web.get(url, params=pick).json()
    joint = web.get(url, params=pick | {"together": "1"}).json()
    # 따로 50,000 + 50,000 → 함께 50,000: 원가 25원/개, 단가 31.25원/개
    for k in apart:
        assert abs(apart[k]["price"] - joint[k]["price"] - 31.25) <= 1


def test_new_quote_errors(web: TestClient, place: tuple[str, int]) -> None:
    r = web.post(
        "/sales/quotes/new",
        data={"customer_id": place[0], "box-new1-name": "이름<b>", "box-new1-length": "abc"},
    )
    assert r.status_code >= 400
    assert "이름&lt;b&gt;" in r.text


def _knife(web: TestClient, key: str = "n1", pick: str = "", **box: str) -> str:
    params = {f"box-{key}-{k}": v for k, v in (BOX | box).items()} | {"key": key, "pick": pick}
    r = web.get("/sales/quotes/cutting", params=params)
    assert r.status_code == 200
    return r.text


def test_knife_grid(web: TestClient) -> None:
    html = _knife(web)
    assert "<strong>375 × 240</strong>" in html and "원지만" in html  # 원본 box_cals와 같은 값
    assert ">755×485<" in html
    got = fields(_knife(web, pick="2x2"))
    assert (got["box-n1-cols"], got["box-n1-rows"]) == ("2", "2")
    assert fields(_knife(web, pick="20x20"))["box-n1-cols"] == ""  # 한계를 넘는 배치
    assert "형태를 골라" in _knife(web, box_type="")
    assert "모두 넣어" in _knife(web, height="")
    assert "숫자로" in _knife(web, length="abc")
    assert "직접 넣어" in _knife(web, box_type="BT07")
    assert "35mm 이상" in _knife(web, box_type="BT01", width="30")
    assert "box-n1-cols" in _knife(web, pick="axb")


def test_picked_knife_fills_new_option(web: TestClient, place: tuple[str, int]) -> None:
    sh = Sheet(web, place, BOX | {"cols": "2", "rows": "2"})
    with SessionLocal() as s:
        q = sh.db(s)
        o, box = q.options[0], q.boxes[0].id
        assert (o.boxes[0].up, o.blank_length, o.blank_width) == (4, 755, 485)
        assert o.sheet_length and o.sheet_price
        first = o.id
    # 다른 배치를 고른 안은 두고, 박스 배치를 쓰던 안만 따라간다
    sh.save(f"copy:{first}")
    other = sh.opts[1]
    sh.save(f"apply:{other}:1:2")
    sh.save("", **{f"box-{box}-cols": "1", f"box-{box}-rows": "3"})
    with SessionLocal() as s:
        a, b = sh.db(s).options
        assert (a.boxes[0].up, a.grid_cols, a.grid_rows) == (3, 1, 3)
        assert (b.boxes[0].up, b.grid_cols, b.grid_rows) == (2, 1, 2)
    # 사이즈를 바꾸면 고른 배치 그대로 칼사이즈를 다시 계산한다
    sh.save("", **{f"box-{box}-length": "130"})
    with SessionLocal() as s:
        q = sh.db(s)
        assert q.boxes[0].blank_length == q.options[0].blank_length == 395


def test_box_form(web: TestClient) -> None:
    html = web.get("/sales/quotes/box-form").text
    assert re.search(r'name="box-n[0-9a-f]{8}-box_type"', html)


def _options(html: str) -> list[str]:
    m = re.search(r'<select[^>]*name="box-n1-material".*?</select>', html, re.S)
    return re.findall(r'<option value="([^"]*)"', m[0]) if m else []


def test_material_choices_follow_shape(web: TestClient) -> None:
    def form(**box: str) -> str:
        params = {"key": "n1"} | {f"box-n1-{k}": v for k, v in box.items()}
        r = web.get("/sales/quotes/material", params=params)
        assert r.headers["HX-Trigger-After-Settle"] == "spec-ready"
        return r.text

    assert _options(form(box_type="BT05")) == ["paper", "E", "B", "A", "EB", "BB", "BA"]
    assert _options(form(box_type="BT13")) == ["paper", "board"]
    assert _options(form(box_type="BT04")) == ["E", "E2", "B", "EB", "paper"]
    assert _options(form(box_type="BT07")) == []
    # 마니라는 원단 칸이 없고, E골은 E·F·G골 원단만, 양면합지는 뒤 원지까지
    assert "board_item_id" not in form(box_type="BT05", material="paper")
    html = form(box_type="BT04", material="E", board_item_id="SS18FB")
    assert 'data-list="boards-FE boards-FF boards-FG"' in html
    assert fields(html)["box-n1-board_item_id"] == ""  # 맞지 않는 원단은 비운다
    assert "back_item_id" in form(box_type="BT04", material="E2")
    # 형태에 없는 재질을 고르고 있었으면 처음 값으로
    assert 'value="E" selected' in form(box_type="BT04", material="BB")


def test_double_lamination_requires_papers(web: TestClient, place: tuple[str, int]) -> None:
    box = BOX | {"box_type": "BT04", "length": "250", "width": "250", "height": "40"}
    box |= {"material": "E2", "board_item_id": "SB01FE"}

    def post(**change: str) -> str:
        data = {"customer_id": place[0]}
        data |= {f"box-n1-{k}": v for k, v in (box | change).items()}
        r = web.post("/sales/quotes/new", data=data, follow_redirects=False)
        return "" if r.status_code == 303 else r.text

    assert "앞 원지와 뒤 원지를 모두" in post(paper_item_id="", back_item_id="PSCB300")
    assert "앞 원지와 뒤 원지를 모두" in post(back_item_id="")
    assert "맞지 않아요" in post(back_item_id="PSCB300", board_item_id="SS18FB")
    assert "쓸 수 없는 재질" in post(material="BB")
    sh = Sheet(web, place, box | {"back_item_id": "PSCB300", "cols": "1", "rows": "1"})
    sh.save("add")
    with SessionLocal() as s:
        q = sh.db(s)
        o, b = q.options[0], q.boxes[0]
        assert o.production_type == "paper_board" and o.back_item_id == b.back_item_id
        # E골(5·2) → 양면합지(6·2): 원본 G형 E골 양면합지 = 장 + 4고 + 2×6 + 2×2
        assert (o.blank_length, o.blank_width) == (b.blank_length, b.blank_width) == (620, 426)
        assert o.sheet_price and o.liner_price and o.back_price
    assert "배치를 고른 뒤 바뀌었어요" not in sh.html


@pytest.mark.parametrize(
    ("start", "end"), [((2026, 12, 30), (2027, 1, 30)), ((2027, 1, 31), (2027, 2, 28))]
)
def test_valid_month(start: tuple[int, int, int], end: tuple[int, int, int]) -> None:
    assert svc._valid_until("month", date(*start), None) == date(*end)


def test_valid_period(sheet: Sheet, web: TestClient) -> None:
    text = "원자재 가격 변동 전까지"
    assert 'value="month" selected' in sheet.html
    sheet.save("", valid_kind="price", valid_until="2099-01-02")
    with SessionLocal() as s:
        q = sheet.db(s)
        assert (q.valid_kind, q.valid_until) == ("price", None)
    assert text in web.get(f"{sheet.url}/document").text
    assert text in web.get("/sales/quotes").text
    sheet.save("", valid_kind="date", valid_until="2099-01-02")
    assert "2099-01-02까지" in web.get(f"{sheet.url}/document").text
    assert "날짜를 골라" in sheet.save("", ok=False, valid_kind="date", valid_until="")
    assert "빠를 수 없어요" in sheet.save("", ok=False, valid_kind="date", valid_until="2020-01-01")
    sheet.save("", valid_kind="month")
    with SessionLocal() as s:
        q = sheet.db(s)
        assert q.valid_until and 28 <= (q.valid_until - q.quote_date).days <= 31


def detail_id(process: str, code: str) -> str:
    with SessionLocal() as s:
        return str(next(d.id for d in md.details(s) if (d.process_code, d.code) == (process, code)))


def lines(sh: Sheet, tier: int = 1, box: int = 0) -> dict[str, Decimal]:
    """저장한 공정 금액: 이름 → 금액."""
    with SessionLocal() as s:
        t = sh.db(s).options[0].boxes[box].tiers[tier]
        return {r["label"]: Decimal(str(r["amount"])) for r in t.detail if r["group"] == "공정"}


def test_processes_like_box_cals(sheet: Sheet) -> None:
    """인쇄·코팅은 2개까지, 후가공은 여러 개, 톰슨은 한 번, 창문라미는 타공이 따라온다."""
    o = sheet.opts[0]
    assert "외주</label>" not in sheet.html and "오프셋" not in sheet.html
    assert "탈지" not in sheet.html and "싸바리" not in sheet.html
    assert set(lines(sheet)) == {"인쇄 옵셋", "톰슨", "접착 단면"}
    change = {
        "back_method": "uv", "back_colors": "1", "back_uv-UVO_ETCH": "1",
        "coat-1": detail_id("OP02", "WIN_LAMI"), "coat-2": detail_id("OP02", "OC"),
        "pp-1-detail": detail_id("OP03", "SILVER"), "pp-1-price": "70",
        "pp-2-detail": detail_id("OP03", "WINDOW"), "pp-2-price": "15",
        "pp-3-detail": "custom", "pp-3-name": "스티커", "pp-3-basis": "ea", "pp-3-price": "3",
        "pp-4-detail": detail_id("OP03", "EMBOSS"), "pp-4-price": "999",
    }  # fmt: skip
    sheet.save("", **{f"o{o}-{k}": v for k, v in change.items()})
    got = lines(sheet)
    assert list(got) == [
        "인쇄 옵셋", "인쇄 UV인쇄 (뒤)", "코팅 UV 옵션 에칭 (뒤)", "코팅 창문라미", "코팅 OC (뒤)",
        "후가공 은박", "후가공 창바리", "후가공 스티커", "후가공 엠보",
        "톰슨 타공", "톰슨", "접착 단면",
    ]  # fmt: skip
    assert got["후가공 창바리"] == 75000 and got["후가공 스티커"] == 15000
    with SessionLocal() as s:
        opt = sheet.db(s).options[0]
        assert qs.plates(opt) == 5 and opt.plate_price == 9000  # 옵셋 4 + UV 1
        emboss = next(p for p in opt.processes if p.detail and p.detail.code == "EMBOSS")
        assert emboss.unit_price == 999
    before = fields(sheet.html)
    sheet.save()  # 고치지 않고 저장하면 그대로
    assert list(lines(sheet)) == list(got) and fields(sheet.html) == before
    # 인쇄 1을 지우면 인쇄 2가 인쇄 1이 된다
    sheet.save("", **{f"o{o}-print_method": "", f"o{o}-coat-1": "", f"o{o}-pp-1-detail": ""})
    got = lines(sheet)
    assert "인쇄 UV인쇄" in got and "코팅 UV 옵션 에칭" in got and "코팅 OC" in got
    assert "톰슨 타공" not in got and "후가공 은박" not in got
    data = {k: v for k, v in fields(sheet.html).items() if not k.endswith("-thomson")}
    sheet.html = sheet.web.post(f"{sheet.url}/save", data=data, headers=HX).text
    assert "톰슨" not in lines(sheet)


def test_print_limits_warn(sheet: Sheet) -> None:
    o = sheet.opts[0]

    def save(**change: str) -> str:
        return sheet.save("", **{f"o{o}-{k}": v for k, v in change.items()})

    assert "모두 6도까지" in save(front_colors="7")
    assert "모두 5도까지" in save(front_colors="6", **{"coat-1": detail_id("OP02", "VARNISH")})
    assert "수지인쇄는 원단이 있어야" in save(print_method="flexo", front_colors="2")
    assert "도수를 넣어 주세요" in save(print_method="offset", front_colors="")
    assert "코팅은 원지" not in sheet.html


def test_window_fee_not_split_in_gang(web: TestClient, place: tuple[str, int]) -> None:
    """합판에서 박스당 후가공은 박스마다 제 수량만큼. 접착은 박스마다 한 줄."""
    sh = Sheet(web, place, BOX, SMALL)
    sh.save("make", **{"nest-mode": "gang", "nest": "1:2:2:2:0"})
    o = sh.opts[0]
    sh.save("", **{f"o{o}-pp-1-detail": detail_id("OP03", "WINDOW"), f"o{o}-pp-1-price": "10"})
    assert lines(sh, 1, 0)["후가공 창바리"] == 50000  # 5,000개
    assert lines(sh, 1, 1)["후가공 창바리"] == 100000  # 10,000개
    glue = [k for k in fields(sh.html) if re.fullmatch(rf"o{o}-gl-\d+-detail", k)]
    assert len(glue) == 2


def test_cost_pane_and_open_option(sheet: Sheet) -> None:
    """금액 창은 구간마다 항목의 합 = 제조원가. 저장해도 보던 안이 그대로 열린다."""
    with SessionLocal() as s:
        ob = sheet.db(s).options[0].boxes[0]
        rows = qs.cost_rows(ob)
        assert {"자재", "판", "공정", "운송"} <= {r.group for r in rows}
        for i, t in enumerate(ob.tiers):
            total = sum(Decimal(str(c["amount"])) for r in rows if (c := r.cells[i]))
            assert abs(total - t.total_cost) <= 2
    first = sheet.opts[0]
    sheet.save(f"copy:{first}")
    second = sheet.opts[1]
    assert fields(sheet.html)["opt"] == str(second)
    sheet.save()
    assert fields(sheet.html)["opt"] == str(second)
    sheet.save("", opt=str(first))
    assert fields(sheet.html)["opt"] == str(first)
    sheet.save(f"delete:{first}")
    assert fields(sheet.html)["opt"] == str(second)


def test_box_added_to_option_gets_glue(web: TestClient, place: tuple[str, int]) -> None:
    """0조 → 1조로 넣은 박스에 접착이 들어간다. 접착비는 조 수와 관계없이 수량 × 개당 단가."""
    sh = Sheet(web, place, BOX, BOX | {"name": "둘째"})
    sh.save("add")
    o = sh.opts[0]
    with SessionLocal() as s:
        a, b = (x.item_id for x in sh.db(s).boxes)

    def glue() -> dict[int | None, QuoteOptionProcess]:
        with SessionLocal() as s:
            ps = sh.db(s).options[0].processes
            assert [p.process_code for p in ps] == sorted(p.process_code for p in ps)
            return {p.item_id: p for p in ps if p.process_code == "OP07"}

    size = {"sheet_length": "765", "sheet_width": "505", "print_method": "none"}
    sh.save("", **{f"o{o}-{k}": v for k, v in (size | {f"up-{b}": "0"}).items()})
    assert set(glue()) == {a}
    sh.save("", **{f"o{o}-up-{b}": "1"})
    assert set(glue()) == {a, b}
    sh.save("", **{f"o{o}-base_item": str(b)})

    # 체크를 풀어 뺀 접착은 다시 저장해도 살아나지 않는다
    price = {k: "30" for k in fields(sh.html) if re.fullmatch(rf"o{o}-gl-\d+-price", k)}
    assert len(price) == 2
    sh.save("", **price)

    def won() -> list[Decimal]:
        with SessionLocal() as s:
            ob = next(x for x in sh.db(s).options[0].boxes if x.item_id == b)
            return [
                Decimal(str(r["amount"]))
                for t in ob.tiers
                for r in t.detail or []
                if r["label"].startswith("접착")
            ]

    assert won() == [50000, 150000, 300000]  # 최저 50,000 · 5,000개 × 30 · 10,000개 × 30
    sh.save("", **{f"o{o}-up-{b}": "3"})
    assert won() == [50000, 150000, 300000]
    sh.save("", **{f"o{o}-gl-{b}-detail": ""})
    sh.save()
    assert set(glue()) == {a}


def test_gang_quantities_follow_sheets(web: TestClient, place: tuple[str, int]) -> None:
    """합판: 기준 박스에 수량 구간, 다른 박스는 시트 매수 × 조. 구간을 고르면 그대로 확정된다."""
    sh = Sheet(web, place, BOX, BOX | {"name": "둘째"})
    sh.save("add")
    o = sh.opts[0]
    with SessionLocal() as s:
        a, b = (x.item_id for x in sh.db(s).boxes)
    size = {"sheet_length": "765", "sheet_width": "505", "sheet_price": "100"}
    size |= {"print_method": "none", f"up-{a}": "3", f"up-{b}": "1"}
    sh.save("", **{f"o{o}-{k}": v for k, v in size.items()})

    def tiers() -> dict[int, list[tuple[int, int]]]:
        with SessionLocal() as s:
            opt = sh.db(s).options[0]
            for i in range(3):  # 자재비의 합 = 시트 매수 × 시트 단가
                paper = sum(ob.tiers[i].material_cost for ob in opt.boxes)
                assert abs(paper - opt.boxes[0].tiers[i].sheets * opt.sheet_price) <= 1
            return {ob.item_id: [(t.qty, t.sheets) for t in ob.tiers] for ob in opt.boxes}

    got = tiers()
    assert got[a] == [(1000, 334), (5000, 1667), (10000, 3334)]
    assert got[b] == [(334, 334), (1667, 1667), (3334, 3334)]
    assert "합판 합계" in sh.html

    sh.save("", **{f"o{o}-base_item": str(b)})
    got = tiers()
    assert got[b] == [(1000, 1000), (5000, 5000), (10000, 10000)]
    assert got[a] == [(3000, 1000), (15000, 5000), (30000, 10000)]
    pick = {f"pick-{o}": "1", f"qty-{o}-{a}": "3000", f"qty-{o}-{b}": "1000"}
    prices = web.get(f"{sh.url}/confirm/prices", params=pick).json()
    assert {p["note"] for p in prices.values()} == {"수량 구간 단가"}
    assert "같은 순서의 수량" in web.get(f"{sh.url}/document").text

    # 시트 매수가 같아지는 구간은 하나로, 기준 박스를 빼면 첫 박스로
    sh.save("", **{f"o{o}-base_item": str(a), "tier-1": "1,001", "tier-2": "1,002"})
    assert tiers_len(sh) == [2, 2]
    sh.save("", **{f"o{o}-base_item": str(b)})
    sh.save("", **{f"o{o}-up-{b}": "0"})
    with SessionLocal() as s:
        opt = sh.db(s).options[0]
        assert opt.base_item_id is None and len(opt.boxes[0].tiers) == 3


def tiers_len(sh: Sheet) -> list[int]:
    with SessionLocal() as s:
        return [len(ob.tiers) for ob in sh.db(s).options[0].boxes]


SMALL = BOX | {"name": "작은 것", "length": "100", "width": "50", "height": "150"}


def test_pair_layout_rule() -> None:
    """합판 칼사이즈: 5mm 띄워 옆이나 위아래로 붙이고 시트가 작은 쪽."""
    spec = cutting.SheetSpec(
        paper=True, board=False, back_paper=False, flute=None,
        double_wall=False, laminated=False, printed=True,
    )  # fmt: skip
    a = cutting.blank("B_CROSS", Decimal(120), Decimal(60), Decimal(180))
    b = cutting.blank("B_CROSS", Decimal(100), Decimal(50), Decimal(150))
    got = {c.ups: c for c in cutting.pair_candidates(a, b, "B_CROSS", spec)}
    want = {
        (1, 1): (True, 375, 628, (638, 395)),
        (2, 1): (True, 375, 892, (902, 395)),
        (2, 2): (False, 695, 602, (622, 705)),
        (2, 4): (False, 1010, 602, (622, 1020)),
    }
    for ups, (stacked, length, width, sheet) in want.items():
        c = got[ups]
        assert (c.stacked, c.blank_length, c.blank_width, c.sheet) == (
            stacked,
            length,
            width,
            sheet,
        )
    assert a.grid(1, 1)[1] + 5 + b.grid(1, 1)[1] == 628
    limit = cutting.DIE_LIMIT["out"]
    assert all(cutting.fits(c.blank_length, c.blank_width, limit) for c in got.values())


def test_solo_and_gang_options(web: TestClient, place: tuple[str, int]) -> None:
    sh = Sheet(web, place, BOX | {"cols": "2", "rows": "2"}, SMALL)
    # 독판 배치를 골라 두면 등록하면서 박스마다 안이 생긴다
    with SessionLocal() as s:
        q = sh.db(s)
        ids = [b.id for b in q.boxes]
        items = [b.item_id for b in q.boxes]
        got = [[(ob.item_id, ob.up) for ob in o.boxes] for o in q.options]
        assert got == [[(items[0], 4)], [(items[1], 1)]]

    form = {k: v for k, v in fields(sh.html).items() if k.startswith("box-")}
    panel = web.get("/sales/quotes/knives", params=form | {"nest-mode": "gang"}).text
    cell = r"""hx-vals='{"pick": "([\d:]+)", "again": "0"}'[^>]*aria-label="상자 2조, 작은 것 4조"""
    pick = re.findall(cell, panel)[0]
    chosen = web.get(
        "/sales/quotes/knives", params=form | {"nest-mode": "gang", "pick": pick, "again": "0"}
    ).text
    assert fields(chosen)["nest"] == pick and "필요한 규격" in chosen
    assert fields(chosen)[f"box-{ids[0]}-cols"] == "2"  # 독판에서 고른 것도 남는다
    sh.save("make", **{"nest-mode": "gang", "nest": pick})
    gang = sh.opts[-1]
    assert len(sh.opts) == 3
    assert fields(sh.html)["opt"] == str(gang) and fields(sh.html)["tab"] == "sheet"

    def option() -> QuoteOption:
        with SessionLocal() as s:
            return next(o for o in sh.db(s).options if o.id == gang)

    o = option()
    assert [ob.up for ob in o.boxes] == [2, 4] and o.sheet_price
    assert f"<strong>{o.sheet_length}×{o.sheet_width}</strong>" in chosen
    assert [t.qty for t in o.boxes[1].tiers] == [2000, 10000, 20000]
    stale = "배치를 고른 뒤 바뀌었어요"
    assert re.search("(옆으로|위아래로) 붙임", sh.html)
    assert stale not in sh.save()

    html = sh.save(f"layout:{gang}")
    other = re.findall(rf'value="(gang-apply:{gang}:1:1:1:1:[01])"', html)
    sh.save(other[0])
    assert [ob.up for ob in option().boxes] == [1, 1]
    # 박스 화면에서 합판 배치를 바꾸면 그 배치를 쓰던 안이 따라간다
    assert fields(sh.html)["nest-was"] == fields(sh.html)["nest"] == other[0].split(":", 2)[2]
    sh.save("", nest=pick)
    assert [ob.up for ob in option().boxes] == [2, 4]
    old = option().blank_length, option().blank_width
    assert stale not in sh.save("", **{f"box-{ids[1]}-height": "160"})
    assert (option().blank_length, option().blank_width) != old
    sh.save("", **{f"o{gang}-up-{items[1]}": "3"})
    assert option().nest is None and option().blank_length is None


def test_gang_needs_same_paper(web: TestClient) -> None:
    form = {f"box-n1-{k}": v for k, v in BOX.items()} | {"nest-mode": "gang"}
    form |= {f"box-n2-{k}": v for k, v in (SMALL | {"paper_item_id": "PSCB350"}).items()}
    text = web.get("/sales/quotes/knives", params=form).text
    assert "종이가 같아야 해요" in text and "SC 300g" in text and "SC 350g" in text
    solo = web.get("/sales/quotes/knives", params=form | {"nest-mode": "solo"}).text
    assert "종이가 같아야 해요" in solo and 'id="knife-n2"' in solo


def test_gang_paper_rule_in_quote(web: TestClient, place: tuple[str, int]) -> None:
    """종이가 다른 두 박스는 어느 길로도 새 합판이 되지 않고, 나중에 달라지면 안에 알린다."""
    msg = "종이가 같아야 해요. 지금은"
    sh = Sheet(web, place, BOX, SMALL | {"paper_item_id": "PSCB350"})
    gang = {"nest-mode": "gang", "nest": "1:1:1:1:1"}
    assert msg in sh.save("make", ok=False, **gang)
    sh.save("add")
    with SessionLocal() as s:
        q = sh.db(s)
        assert [len(o.boxes) for o in q.options] == [1, 1]
        o, item, box = q.options[0].id, q.boxes[1].item_id, q.boxes[1].id
    assert msg in sh.save("", ok=False, **{f"o{o}-up-{item}": "1"})
    sh.save("", **{f"box-{box}-paper_item_id": "PSCB300"})
    assert msg not in sh.save("make", **gang)
    assert msg in sh.save("", **{f"box-{box}-paper_item_id": "PSCB350"})


def test_make_keeps_existing_option(web: TestClient, place: tuple[str, int]) -> None:
    sh = Sheet(web, place, BOX | {"cols": "2", "rows": "2"})
    with SessionLocal() as s:
        box = sh.db(s).boxes[0].id
    sh.save("make", **{f"box-{box}-cols": "1", f"box-{box}-rows": "3"})
    with SessionLocal() as s:
        assert [o.boxes[0].up for o in sh.db(s).options] == [4, 3]


def test_register_with_gang_and_three_boxes(web: TestClient, place: tuple[str, int]) -> None:
    data = {"customer_id": str(place[0]), "margin_rate": "20", "nest-mode": "gang"}
    data |= {"nest": "1:1:1:1:1"}
    for i, box in enumerate((BOX, SMALL, SMALL), 1):
        data |= {f"box-n{i}-{k}": v for k, v in box.items()}
    # 박스 수 제한은 없다. 셋부터는 배치를 계산하지 않고 목형실 칼선으로 (안은 비어 있다)
    r = web.post("/sales/quotes/new", data=data, follow_redirects=False)
    assert r.status_code == 303 and "tab=boxes" in r.headers["location"]
    assert 'id="opt-' not in web.get(r.headers["location"]).text
    two = {k: v for k, v in data.items() if not k.startswith("box-n3")}
    r = web.post("/sales/quotes/new", data=two, follow_redirects=False)
    assert r.status_code == 303 and "tab=boxes" not in r.headers["location"]
    page = web.get(r.headers["location"]).text
    assert len(re.findall(r'id="opt-\d+"', page)) == 1 and "합판 합계" in page


def test_picked_knife_shows_paper(web: TestClient) -> None:
    """고른 칼사이즈 → 필요한 시트 규격과 쓰는 종이."""
    html = _knife(web, pick="2x2", **BOX)
    assert "필요한 규격" in html and "SC 300g" in html
    size = re.search(r"<strong>(\d+)×(\d+)</strong></td><td>([^<]+)</td>", html)
    assert size and int(size[1]) >= 755 and "×" in size[3]
    assert "원지를 고르면" in _knife(web, pick="2x2", **(BOX | {"paper_item_id": ""}))


def test_packing_per_option(sheet: Sheet, web: TestClient) -> None:
    """포장 수량은 안마다 따로 쓰고, 확정하면 고른 안의 값이 품목에 남는다."""
    assert "bundle_qty" not in web.get("/sales/quotes/new").text
    sheet.save(f"copy:{sheet.opts[0]}")
    b = sheet.opts[1]
    sheet.pack("100", "40", opt=b)
    with SessionLocal() as s:
        q = sheet.db(s)
        assert [o.boxes[0].bundle_qty for o in q.options] == [200, 100]
        assert [o.freights[2].pallets for o in q.options] == [2, 3]  # 10,000 ÷ (개 × 40)
        assert qs.differs(q.options[0], q.options[1]) == {"packing"}
        assert q.boxes[0].item.bundle_qty is None
        assert qs.add_option(s, q).boxes[0].bundle_qty == 100  # 새 안은 마지막 안의 값으로 시작
        qs.confirm(s, q, {b: {q.boxes[0].item_id: 5000}})
        assert (q.boxes[0].item.bundle_qty, q.boxes[0].item.pallet_bundles) == (100, 40)
    with SessionLocal() as s:
        ob = sheet.db(s).options[0].boxes[0].id
    assert "정수" in sheet.save("", ok=False, **{f"ob{ob}-pack-bundle_qty": "1.5"})
    sheet.save("", **{f"ob{ob}-pack-bundle_qty": ""})
    with SessionLocal() as s:
        f = sheet.db(s).options[0].freights[0]
        assert f.pallets is None and "포장 수량이 없어요" in f.source


def test_tiers_live_in_sheet(sheet: Sheet, web: TestClient) -> None:
    assert 'name="tier-1"' not in web.get("/sales/quotes/new").text
    assert sheet.html.index('name="tier-1"') > sheet.html.index("견적 시트 <span")
    sheet.save("", **{"tier-1": "2,000"})
    with SessionLocal() as s:
        assert sheet.db(s).options[0].boxes[0].tiers[0].qty == 2000


def test_gang_cost_split_choice(web: TestClient, place: tuple[str, int]) -> None:
    """합판 비용: 조 수·사이즈 비율을 함께 보여 주고 고른 것으로 나눈다. 합계는 같다."""
    sh = Sheet(web, place, BOX, SMALL)
    sh.save("add")
    o = sh.opts[0]
    with SessionLocal() as s:
        a, b = (x.item_id for x in sh.db(s).boxes)
    size = {"sheet_length": "765", "sheet_width": "670", "sheet_price": "100"}
    size |= {"print_method": "none", f"up-{a}": "2", f"up-{b}": "4"}
    sh.save("", **{f"o{o}-{k}": v for k, v in size.items()})

    def split() -> tuple[list[Decimal], Decimal]:
        with SessionLocal() as s:
            opt = sh.db(s).options[0]
            both = qs.ratio_choices(s, opt)
            assert both["up"] and both["area"] and sum(both["area"]) == 1
            now = [ob.allocation_ratio for ob in opt.boxes]
            assert now == both[opt.ratio_basis or "up"]
            return now, sum((ob.tiers[1].material_cost for ob in opt.boxes), Decimal(0))

    by_up, total = split()
    assert fields(sh.html)[f"o{o}-ratio_basis"] == "up" and by_up[0] < Decimal("0.34")
    sh.save("", **{f"o{o}-ratio_basis": "area"})
    by_area, same = split()
    assert by_area[0] > by_up[0] and abs(total - same) <= 1
    sh.save()
    assert fields(sh.html)[f"o{o}-ratio_basis"] == "area"
    assert "조 수 또는 사이즈" in sh.save("", ok=False, **{f"o{o}-ratio_basis": "x"})
    # 형태를 모르는 박스가 있으면 조 수로 나누고 알린다
    with SessionLocal() as s:
        box = sh.db(s).boxes[1].id
    assert "비용을 조 수로 나눴어요" in sh.save("", **{f"box-{box}-box_type": "BT99"})


def test_nameless_box_is_pointed_out(web: TestClient, place: tuple[str, int]) -> None:
    """둘째 박스의 제품명이 비면 몇 번째인지 알리고 그 칸에 표시한다. 넣은 값은 남는다."""
    data = {"customer_id": str(place[0]), "margin_rate": "20"}
    for key, box in (("n1", BOX), ("n2", SMALL | {"name": ""})):
        data |= {f"box-{key}-{k}": v for k, v in box.items()}
    r = web.post("/sales/quotes/new", data=data)
    assert r.status_code == 422 and "2번째 박스의 제품명" in r.text
    assert 'id="name-error-n2"' in r.text and 'id="name-error-n1"' not in r.text
    assert fields(r.text)["box-n2-length"] == "100"
    ok = web.post("/sales/quotes/new", data=data | {"box-n2-name": "둘"}, follow_redirects=False)
    assert ok.status_code == 303


def test_material_change_starts_from_box(sheet: Sheet, web: TestClient) -> None:
    """칼사이즈가 달라지는 재질은 박스 화면에서만 바꾸고, 그 재질을 쓰던 안이 따라간다."""
    o = sheet.opts[0]
    with SessionLocal() as s:
        box = sheet.db(s).boxes[0].id

    def now() -> tuple[object, ...]:
        with SessionLocal() as s:
            x = sheet.db(s).options[0]
            return x.production_type, x.blank_length, x.blank_width, x.liner_length

    def codes() -> list[str]:
        with SessionLocal() as s:
            return [p.process_code for p in sheet.db(s).options[0].processes]

    first = now()
    msg = "박스 화면에서 재질을 다시"
    assert msg in sheet.save("", ok=False, **{f"o{o}-liner_item": "SB01FE"})
    assert msg in sheet.save("", ok=False, **{f"o{o}-sheet_item": "SS18FB"})
    sheet.save("", **{f"o{o}-sheet_item": "PSCB350"})  # 원지끼리는 견적 시트에서
    assert now() == first
    sheet.save(f"copy:{o}")

    board = {f"box-{box}-material": "E", f"box-{box}-board_item_id": "SB01FE"}
    sheet.save("", **board)
    lined = now()
    assert lined[0] == "paper_board" and lined[1] != first[1] and lined[3]
    assert "OP04" in codes() and "OP01" in codes()  # 합지가 들어가고 인쇄는 남는다
    with SessionLocal() as s:
        a, b = sheet.db(s).options
        assert a.sheet_item and a.sheet_item.code == "PSCB350"  # 시트에서 고른 원지는 둔다
        assert (b.production_type, b.blank_length) == (lined[0], lined[1])
    sheet.save("", **{f"o{o}-liner_item": "SS18FE"})  # 같은 골 원단은 견적 시트에서
    assert msg in sheet.save("", ok=False, **{f"o{o}-liner_item": "SS18FB"})
    sheet.save("", **{f"box-{box}-material": "B", f"box-{box}-board_item_id": "SS18FB"})
    assert now()[1:3] != lined[1:3]
    sheet.save("", **{f"box-{box}-material": "paper", f"box-{box}-board_item_id": ""})
    assert now() == first and "OP04" not in codes()

    # 새 안을 만들 때는 있던 안의 재질을 바꾸지 않는다
    sheet.save("make", **(board | {f"box-{box}-cols": "2", f"box-{box}-rows": "2"}))
    with SessionLocal() as s:
        kinds = [x.production_type for x in sheet.db(s).options]
        assert kinds == ["paper", "paper", "paper_board"]


def test_preview_recalculates_without_saving(sheet: Sheet, web: TestClient) -> None:
    """고치면 저장하지 않고 종이 규격·매수·금액을 함께 다시 계산한다."""
    o = sheet.opts[0]

    def state() -> tuple[object, ...]:
        with SessionLocal() as s:
            x = sheet.db(s).options[0]
            tiers = [(t.id, t.qty, t.total_cost) for t in x.boxes[0].tiers]
            return x.sheet_length, x.sheet_width, x.sheet_basis, len(x.processes), tiers

    def ask(code: int = 200, **change: str) -> str:
        r = web.post(f"{sheet.url}/preview", data=fields(sheet.html) | change)
        assert r.status_code == code
        return r.text

    def costs(html: str) -> list[str]:
        return re.findall(r"<td[^>]*>제조원가</td>(.*?)</tr>", html, re.S)

    first = state()
    change = {f"o{o}-coat-1": str(detail_id("OP02", "OPP_GLOSS")), f"o{o}-sheet_basis": "order"}
    shown = ask(**change)
    assert state() == first and "아직 저장하지 않은 값" in shown
    sheet.save("", **change)
    assert state() != first and costs(shown) == costs(sheet.html)
    size = "{}×{}".format(*state()[:2])
    assert f"<strong>{size}</strong>" in shown
    assert "숫자" in ask(422, **{f"o{o}-sheet_price": "abc"})

    # 저장 전에 새로 생긴 수량 구간에도 단가와 운송비를 넣을 수 있다
    with SessionLocal() as s:
        ob = sheet.db(s).options[0].boxes[0].id
    new = {"tier-2": "6,000"}
    names = fields(ask(**new))
    assert {f"tn-{ob}-6000-price", f"fn-{o}-6000-amount"} <= names.keys()
    new |= {f"tn-{ob}-6000-price": "321", f"fn-{o}-6000-amount": "12,345"}
    assert fields(ask(**new))[f"tn-{ob}-6000-price"] == "321"
    sheet.save("", **new)
    with SessionLocal() as s:
        x = sheet.db(s).options[0]
        t = x.boxes[0].tiers[1]
        assert (t.qty, t.price_override, t.freight_cost) == (6000, 321, 12345)


def test_unit_price_of_every_item(sheet: Sheet) -> None:
    """항목마다 단가를 고친다. 비우면 기준 단가로 돌아가고, 최저 금액은 그대로 든다."""
    o = sheet.opts[0]

    def rows() -> dict[str, str]:
        with SessionLocal() as s:
            t = sheet.db(s).options[0].boxes[0].tiers[2]
            return {r["label"]: r["amount"] + " " + r["note"] for r in t.detail}

    foil = {"pp-1-detail": detail_id("OP03", "EMBOSS"), "coat-1": detail_id("OP02", "WIN_LAMI")}
    uv = {"print_method": "uv", "front_uv-UVO_ETCH": "1"}
    sheet.save("", **{f"o{o}-{k}": str(v) for k, v in (foil | uv).items()})
    before = rows()
    prices = {
        "sheet_price": "500", "plate_fixed": "12,000", "front_print-price": "31",
        "front_uvp-UVO_ETCH": "901", "coat-1-price": "902", "pp-1-price": "903",
        "thomson-price": "904", "punch-price": "905",
    }  # fmt: skip
    sheet.save("", **{f"o{o}-{k}": v for k, v in prices.items()})
    got, after = fields(sheet.html), rows()
    assert {k: got[f"o{o}-{k}"] for k in prices} == prices
    text = " ".join(after.values())
    for n in ("500.00", "12,000", "31", "901", "902", "903", "904", "905"):
        assert f"{n}원" in text, n
    sheet.save(f"copy:{o}")
    assert fields(sheet.html)[f"o{sheet.opts[1]}-plate_fixed"] == "12,000"
    sheet.save("", **{f"o{o}-{k}": "" for k in prices})
    assert rows() == before
    sheet.save("", **{f"o{o}-thomson-price": "1"})
    assert "최소" in rows()["톰슨"]
    assert "0 이상" in sheet.save("", ok=False, **{f"o{o}-plate_fixed": "-1"})


def test_parts_carton_and_separate_fees(sheet: Sheet, web: TestClient) -> None:
    """부속은 부속품 품목에서, 카톤은 운송비에서, 별도 청구는 항목을 골라 더한다."""
    o = sheet.opts[0]
    with SessionLocal() as s:
        parts = {p.name: p.id for p in md.parts(s)}
        ob = sheet.db(s).options[0].boxes[0].id
    assert {"봉인 스티커", "신판고무", "박스타 상", "박스타 하"} <= parts.keys()
    assert "카톤박스" not in parts

    def rows() -> dict[str, tuple[str, Decimal]]:
        with SessionLocal() as s:
            t = sheet.db(s).options[0].boxes[0].tiers[1]
            return {r["label"]: (r["group"], Decimal(r["amount"])) for r in t.detail}

    x = {"x-1-part": parts["박스타 상"], "x-1-basis": "", "x-2-part": parts["신판고무"]}
    x |= {"x-1-price": "23", "x-2-price": "15000"}
    x |= {"x-2-basis": "fixed", "x-3-part": "custom", "x-3-name": "수작업", "x-3-price": "7"}
    x |= {"carton": "1"}
    sheet.save("", **{f"o{o}-{k}": str(v) for k, v in x.items()})
    got = rows()
    assert got["박스타 상"] == ("부속", 23 * 5000) and got["신판고무"] == ("부속", 15000)
    assert got["수작업"] == ("부속", 7 * 5000)
    assert got["카톤박스"] == ("운송", 550 * 25)  # 200개씩 25카톤
    kept = fields(sheet.html)
    sheet.save()
    assert rows() == got and fields(sheet.html) == kept
    sheet.save("", **{f"o{o}-carton-price": "600", f"o{o}-x-1-price": "30"})
    assert rows()["카톤박스"][1] == 600 * 25 and rows()["박스타 상"][1] == 30 * 5000
    assert "부속 이름" in sheet.save("", ok=False, **{f"o{o}-x-3-name": ""})

    pre = f"ob{ob}-prep-"
    fee = {"1-kind": "design", "1-amount": "100,000", "2-kind": "etc", "2-name": "퀵 배송비"}
    fee |= {"2-amount": "20,000", "3-kind": "etc", "3-name": "인쇄 감리", "3-amount": "30,000"}
    sheet.save("", **{pre + k: v for k, v in fee.items()})
    doc = web.get(f"{sheet.url}/document").text
    assert all(f"{n} (별도)" in doc for n in ("디자인비", "퀵 배송비", "인쇄 감리"))
    with SessionLocal() as s:
        assert sheet.db(s).options[0].boxes[0].prep_cost == 150000
    twice = {pre + "2-kind": "design"}
    assert "두 번" in sheet.save("", ok=False, **twice)
    sheet.save("", **{pre + "1-kind": "", pre + "2-kind": ""})
    assert "퀵 배송비" not in web.get(f"{sheet.url}/document").text
    assert fields(sheet.html)[pre + "1-name"] == "인쇄 감리"


def test_removed_process_stays_removed(sheet: Sheet) -> None:
    o = sheet.opts[0]
    glue = {k: "" for k in fields(sheet.html) if re.search(r"-gl-\d+-detail$", k)}
    sheet.save("", **{f"o{o}-print_method": "", f"o{o}-thomson": "", **glue})
    assert f"o{o}-thomson" not in fields(sheet.html)


def test_sheet_count_basis(sheet: Sheet) -> None:
    """종이값 매수: 처음은 필요한 매수만. 여분·발주 단위는 자동값을 영업이 고친다."""
    o = sheet.opts[0]

    def paper(tier: int = 0) -> tuple[int, str]:
        with SessionLocal() as s:
            row = sheet.db(s).options[0].boxes[0].tiers[tier].detail[0]
            return int(row["note"].split("매")[0].replace(",", "")), row["note"]

    def costs() -> list[tuple[Decimal, ...]]:
        with SessionLocal() as s:
            ts = sheet.db(s).options[0].boxes[0].tiers
            return [(t.material_cost, t.process_cost, t.freight_cost) for t in ts]

    with SessionLocal() as s:
        opt = sheet.db(s).options[0]
        need = opt.boxes[0].tiers[0].sheets
        rule = qs.buy_rule(s, opt)
        price = opt.sheet_price
    first, auto = costs(), rule.at("sheet", need)
    assert rule.basis == "need" and paper()[0] == need == auto.used
    assert auto.auto and auto.order % 100 == 0 and f"{auto.order:,}매</td>" in sheet.html

    sheet.save("", **{f"o{o}-sheet_basis": "spare"})
    assert paper()[0] == need + auto.auto
    assert abs(costs()[0][0] - first[0][0] - auto.auto * price) <= 1
    assert [c[1:] for c in costs()] == [c[1:] for c in first]  # 공정·운송비는 그대로
    sheet.save("", **{f"o{o}-sheet_basis": "order"})
    assert paper()[0] == auto.order

    key = f"o{o}-buy-spare-sheet-{need}"
    sheet.save("", **{key: "30", f"o{o}-buy-unit-sheet": "500"})
    want = -(-(need + 30) // 500) * 500
    assert paper()[0] == want and "여분 30, 500매 단위" in paper()[1]
    sheet.save("", **{key: "0"})  # 0은 여분 없음, 비우면 자동
    assert "여분 0" in paper()[1]
    sheet.save(f"copy:{o}")
    with SessionLocal() as s:
        a, b = sheet.db(s).options
        assert (a.sheet_basis, a.sheet_extra) == (b.sheet_basis, b.sheet_extra)
    assert "여분" in sheet.save("", ok=False, **{key: "-1"})
    assert "발주 단위" in sheet.save("", ok=False, **{f"o{o}-buy-unit-sheet": "0"})
    sheet.save("", **{f"o{o}-sheet_basis": "need"})
    assert costs() == first


def test_gang_spare_is_shared(web: TestClient, place: tuple[str, int]) -> None:
    """합판 여분은 시트에 한 번만 더하고 박스끼리 나눈다."""
    sh = Sheet(web, place, BOX, SMALL)
    sh.save("make", **{"nest-mode": "gang", "nest": "1:2:2:2:0"})
    o = sh.opts[0]

    def paper() -> Decimal:
        with SessionLocal() as s:
            boxes = sh.db(s).options[0].boxes
            return sum((b.tiers[0].material_cost for b in boxes), Decimal(0))

    before = paper()
    sh.save("", **{f"o{o}-sheet_basis": "spare"})
    with SessionLocal() as s:
        opt = sh.db(s).options[0]
        extra = qs.buy_rule(s, opt).at("sheet", opt.boxes[0].tiers[0].sheets).spare
        assert abs(paper() - before - extra * opt.sheet_price) <= 2


def test_pads(sheet: Sheet) -> None:
    """속지·패드: 제작은 종이값 + 가공비, 구매는 개당 단가. 박스 수량 × 박스당 장수."""
    o = sheet.opts[0]

    def total(tier: int = 0) -> Decimal:
        with SessionLocal() as s:
            return sheet.db(s).options[0].boxes[0].tiers[tier].total_cost

    first = total(), total(2)
    pad = {"source": "make", "name": "패드", "sheet": "SS18FE", "length": "110", "width": "55"}
    pad |= {"per_box": "2", "price": "3"}
    html = sheet.save("", **{f"o{o}-pad-1-{k}": v for k, v in pad.items()})
    with SessionLocal() as s:
        d = sheet.db(s).options[0].pads[0]
        up, price = d.up, d.sheet_price
        assert up and up > 1 and price and f"{d.sheet_length}×{d.sheet_width}에 {up}조" in html
    for tier, qty, was in ((0, 1000, first[0]), (2, 10000, first[1])):
        want = -(-qty * 2 // up) * price + qty * 2 * 3
        assert abs(total(tier) - was - want) <= 1

    sheet.save(f"copy:{o}")  # 복사한 안에서 구매로
    b = sheet.opts[1]
    assert fields(sheet.html)[f"o{b}-pad-1-sheet"] == "SS18FE"
    sheet.save("", **{f"o{b}-pad-1-source": "buy", f"o{b}-pad-1-price": "12.5"})
    with SessionLocal() as s:
        x, y = sheet.db(s).options
        assert (x.pads[0].source, y.pads[0].source, y.pads[0].up) == ("make", "buy", None)
        assert y.boxes[0].tiers[0].total_cost - first[0] == 25000
        assert qs.differs(x, y) == {"pads"}
    assert "1 이상" in sheet.save("", ok=False, **{f"o{o}-pad-1-per_box": "0"})
    sheet.save("", **{f"o{o}-pad-1-length": ""})
    assert "종이와 크기를 넣어야" in sheet.html
    sheet.save("", **{f"o{o}-pad-1-source": ""})  # 빼기
    assert total() == first[0]


def test_pad_belongs_to_one_box_in_gang(web: TestClient, place: tuple[str, int]) -> None:
    sh = Sheet(web, place, BOX, SMALL)
    sh.save("make", **{"nest-mode": "gang", "nest": "1:2:2:2:0"})
    o = sh.opts[0]

    def costs() -> list[Decimal]:
        with SessionLocal() as s:
            return [b.tiers[1].total_cost for b in sh.db(s).options[0].boxes]

    with SessionLocal() as s:
        second = sh.db(s).boxes[1].item_id
    before = costs()
    pad = {"source": "buy", "item": str(second), "price": "10"}
    sh.save("", **{f"o{o}-pad-1-{k}": v for k, v in pad.items()})
    a, b = costs()
    assert (a - before[0], b - before[1]) == (0, 100000)  # 둘째 박스 10,000개


PAD = {
    "name": "바닥 패드",
    "box_type": "BT14",
    "length": "118",
    "width": "58",
    "paper_item_id": "PSCB300",
    "pad_parent": "1",
    "pad_qty": "2",
}


def test_pad_as_box_on_its_own_sheet(web: TestClient, place: tuple[str, int]) -> None:
    """패드 독판: 칼사이즈 = 장 × 폭, 수량 = 박스 × 장수, 고객 단가 = 박스 + 패드."""
    sh = Sheet(web, place, BOX, PAD)
    with SessionLocal() as s:
        box, pad = (b.id for b in sh.db(s).boxes)
    grid = {f"box-{b}-{k}": "2" for b in (box, pad) for k in ("cols", "rows")}
    sh.save("make", **{"nest-mode": "solo", **grid})
    sh.pack(*PACK)
    with SessionLocal() as s:
        q = sh.db(s)
        a, b = q.options
        x, p = a.boxes[0], b.boxes[0]
        assert qs.pad_info(p.item) == qs.PadInfo(x.item_id, 2)
        assert (b.blank_length, b.blank_width) == (118 * 2 + 5, 58 * 2 + 5)
        assert [t.qty for t in p.tiers] == [2000, 10000, 20000]
        codes = {y.process_code for y in b.processes}
        assert "OP05" in codes or any("톰슨" in y.label for y in b.processes)
        assert not any(y.process_code == "OP07" for y in b.processes)
        assert all(t.freight_cost == 0 for t in p.tiers)
        both = zip(x.tiers, p.tiers, strict=True)
        want = [svc.tier_price(t) + 2 * svc.tier_price(u) for t, u in both]
        assert [qs.bundle(s, q, a, x, t).price for t in x.tiers] == want
        shot = svc.quote_snapshot(s, q)["options"]
        assert [o["name"] for o in shot] == [a.name]
        assert [Decimal(t["unit_price"]) for t in shot[0]["boxes"][0]["tiers"]] == want
        ids = a.id, b.id, x.item_id, p.item_id
    assert "패드 포함 단가" in sh.html
    doc = web.get(f"{sh.url}/document").text
    assert f"{int(want[0]):,}</td>" in doc and "+ 바닥 패드" in doc and doc.count("<h3") == 1
    # 확정: 패드 수량을 엉뚱하게 보내도 박스 수량 × 장수
    form = {f"pick-{ids[0]}": "1", f"pick-{ids[1]}": "1"}
    form |= {f"qty-{ids[0]}-{ids[2]}": "5000", f"qty-{ids[1]}-{ids[3]}": "7"}
    r = web.post(f"{sh.url}/confirm", data=form, follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as s:
        q = sh.db(s)
        got = [o.boxes[0].confirmed_qty for o in q.options]
        assert got == [5000, 10000]
        assert qs.bundle(s, q, q.options[0], q.options[0].boxes[0]).price == want[1]
    assert f"{int(want[1]):,}</td>" in web.get(f"{sh.url}/document").text


def test_pad_ganged_with_box(web: TestClient, place: tuple[str, int]) -> None:
    """패드 합판: 시트 매수는 박스와 패드 가운데 많이 필요한 쪽."""
    sh = Sheet(web, place, BOX, PAD)
    sh.save("make", **{"nest-mode": "gang", "nest": "1:2:2:2:0"})
    with SessionLocal() as s:
        q = sh.db(s)
        o = q.options[0]
        assert len(q.options) == 1 and len(o.boxes) == 2
        x, p = o.boxes
        for t, u in zip(x.tiers, p.tiers, strict=False):
            assert u.qty >= t.qty * 2 and t.sheets == u.sheets
            assert t.sheets >= max(-(-t.qty // x.up), -(-t.qty * 2 // p.up))
            whole = t.total_cost + u.total_cost
            sold = qs.bundle(s, q, o, x, t).price * t.qty
            assert sold > whole
        assert svc.quote_snapshot(s, q)["options"][0]["boxes"][0]["item_id"] == x.item_id
        assert len(svc.quote_snapshot(s, q)["options"][0]["boxes"]) == 1
    assert "· 합판" not in web.get(f"{sh.url}/document").text


def test_pad_sold_alone_and_limits(web: TestClient, place: tuple[str, int]) -> None:
    sh = Sheet(web, place, PAD)
    with SessionLocal() as s:
        b = sh.db(s).boxes[0]
        assert not qs.inside(b.item)
        key = b.id
    sh.save("make", **{f"box-{key}-cols": "3", f"box-{key}-rows": "3"})
    with SessionLocal() as s:
        q = sh.db(s)
        assert [t.qty for t in q.options[0].boxes[0].tiers] == [1000, 5000, 10000]
        assert len(svc.quote_snapshot(s, q)["options"]) == 1
    data = {"customer_id": str(place[0]), "margin_rate": "20"}
    for i in range(1, 4):
        data |= {f"box-n{i}-{k}": v for k, v in PAD.items()}
    r = web.post("/sales/quotes/new", data=data, follow_redirects=False)
    assert r.status_code == 303  # 패드 수도 제한이 없다


def test_pad_grain_turns_sheet(web: TestClient, place: tuple[str, int]) -> None:
    """원지는 시트 첫 변이 결 방향이라, 폭 방향 결이면 패드를 돌려 앉힌다."""
    got = []
    for grain in ("length", "width"):
        sh = Sheet(web, place, PAD | {"pad_grain": grain})
        with SessionLocal() as s:
            key = sh.db(s).boxes[0].id
        sh.save("make", **{f"box-{key}-cols": "4", f"box-{key}-rows": "1"})
        with SessionLocal() as s:
            o = sh.db(s).options[0]
            got.append((o.sheet_length, o.sheet_width))
    assert got[0] != got[1]


def test_turn_knife(web: TestClient, place: tuple[str, int]) -> None:
    """고른 칼사이즈의 장·폭을 바꾸면 종이 규격이 따라 바뀌고, 다시 바꾸면 처음과 같다."""
    sh = Sheet(web, place, BOX | {"cols": "2", "rows": "2"})

    def option(i: int = 0) -> tuple[object, ...]:
        with SessionLocal() as s:
            o = sh.db(s).options[i]
            return o.blank_length, o.blank_width, o.sheet_length, o.sheet_width, o.sheet_price

    first = option()
    assert first[:2] == (755, 485)
    # 박스 화면의 버튼 → 저장하면 그 배치를 쓰던 안도 따라간다
    with SessionLocal() as s:
        key = sh.db(s).boxes[0].id
    form = {k: v for k, v in fields(sh.html).items() if k.startswith("box-")}
    panel = web.get("/sales/quotes/cutting", params=form | {"key": key, "turn": "1"}).text
    assert "<strong>485 × 755</strong>" in panel and "생산에서 확인" in panel
    assert fields(panel)[f"box-{key}-turned"] == "1"
    form |= {k: v for k, v in fields(panel).items() if k.startswith("box-")}
    back = web.get("/sales/quotes/cutting", params=form | {"key": key, "turn": "1"}).text
    assert "<strong>755 × 485</strong>" in back and "생산에서 확인" not in back
    html = sh.save("", **{f"box-{key}-turned": "1"})
    turned = option()
    assert turned[:2] == (485, 755) and turned[2:4] != first[2:4]
    assert "배치를 고른 뒤 바뀌었어요" not in html and "생산에서 확인" in html
    assert option() == turned and sh.save() and option() == turned
    # 복사한 안에서 한 안만 되돌린다
    sh.save(f"copy:{sh.opts[0]}")
    assert option(1) == turned
    sh.save(f"turn:{sh.opts[1]}")
    assert option(1) == first and option(0) == turned
    sh.save(f"turn:{sh.opts[0]}")
    assert option(0) == first
    # 사이즈를 바꿔도 바꾼 방향은 그대로, 새 배치를 고르면 풀린다
    sh.save(f"turn:{sh.opts[0]}")
    sh.save(f"turn:{sh.opts[1]}")
    sh.save("", **{f"box-{key}-length": "130"})
    assert option()[0] < option()[1]  # type: ignore[operator]
    sh.save(f"apply:{sh.opts[0]}:2:2")
    assert option()[0] > option()[1]  # type: ignore[operator]


def test_turn_gang(web: TestClient, place: tuple[str, int]) -> None:
    sh = Sheet(web, place, BOX, SMALL)
    sh.save("make", **{"nest-mode": "gang", "nest": "1:1:1:1:0"})

    def option() -> tuple[object, ...]:
        with SessionLocal() as s:
            o = next(o for o in sh.db(s).options if o.nest)
            return o.blank_length, o.blank_width, o.sheet_length, o.sheet_width, o.sheet_price

    with SessionLocal() as s:
        gang = next(o.id for o in sh.db(s).options if o.nest)
    first = option()
    form = {k: v for k, v in fields(sh.html).items() if k.startswith("box-")}
    panel = web.get(
        "/sales/quotes/knives", params=form | {"nest-mode": "gang", "pick": "1:1:1:1:0:1"}
    ).text
    assert f"<strong>{first[1]} × {first[0]}</strong>" in panel
    assert '"pick": "1:1:1:1:0"' in panel  # 다시 누르면 처음대로
    sh.save(f"turn:{gang}")
    turned = option()
    assert turned[:2] == (first[1], first[0]) and turned[2:4] != first[2:4]
    assert fields(sh.html)["nest"] == fields(sh.html)["nest-was"] == "1:1:1:1:0:1"
    assert "배치를 고른 뒤 바뀌었어요" not in sh.save() and option() == turned
    sh.save("", nest="1:1:1:1:0")  # 박스 화면에서 되돌리면 안도 따라간다
    assert option() == first


@pytest.mark.parametrize("turned", [False, True])
def test_knife_shown_like_sheet(turned: bool) -> None:
    """화면의 칼사이즈는 시트(원지, 없으면 원단)와 긴 쪽이 같은 방향이다."""
    seen = 0
    for shape in dict.fromkeys((*cutting.SHAPES.values(), "PAD_L", "PAD_W")):
        for paper, board in ((True, False), (False, True), (True, True)):
            spec = cutting.SheetSpec(paper=paper, board=board, flute="E" if board else None)
            dims = (200, 150, 50) if shape == "G" else (150, 60, 200)
            b = cutting.blank(shape, *map(Decimal, dims), flute=spec.flute)
            for c in cutting.candidates(b, shape, spec):
                x = cutting.flip(c, shape, spec) if turned else c
                assert x.shown[0] * x.shown[1] == c.blank_length * c.blank_width
                if min(x.shown) < 500 or abs(x.shown[0] - x.shown[1]) < 40:
                    continue  # 최소 규격에 걸리거나 정사각형에 가까운 것
                assert (x.shown[0] > x.shown[1]) == (x.sheet[0] > x.sheet[1]), (shape, spec, x)
                seen += 1
    assert seen > 50


def test_b_type_knife_follows_sheet_on_screen(web: TestClient, place: tuple[str, int]) -> None:
    box = BOX | {"box_type": "BT03", "cols": "2", "rows": "2"}
    sh = Sheet(web, place, box)
    with SessionLocal() as s:
        o = sh.db(s).options[0]
        length, width = o.blank_width, o.blank_length  # 저장값은 펼친 방향
        assert (length > width) == (o.sheet_length > o.sheet_width)
    assert sh.html.count(f"<strong>{length}×{width}</strong>") == 2  # 박스 탭 표, 견적 시트
    assert f"<strong>{length} × {width}</strong>" in sh.html
    sh.save(f"turn:{sh.opts[0]}")
    assert f"<strong>{width}×{length}</strong>" in sh.html


def test_cheapest_partner_shown(sheet: Sheet) -> None:
    """종이 단가 옆에 가장 싼 업체. 같은 종이·단가면 함께, 고객 견적서에는 안 나온다."""
    with SessionLocal() as s:
        q = sheet.db(s)
        o = q.options[0]
        size = (int(o.sheet_length or 0), int(o.sheet_width or 0))
        found = md.quote_price_options(s, o.sheet_item, qs.SheetSize(*size))
        line = qs.paper_lines(s, o, (size, None, None))[0]
        assert line.price == min(x.per_sheet for x in found)
        assert found[0].partner.name in line.partner.split(", ")
        doc = sheet.web.get(f"/sales/quotes/{q.id}/document").text
    assert f"가장 싼 것: {line.partner} · {line.basis}" in unescape(sheet.save())
    assert line.partner not in doc


def test_press_filter_buttons(web: TestClient) -> None:
    """배치표 위 판형 버튼과 칸의 판형 이름이 맞아야 고른 것만 보일 수 있다."""
    html = _knife(web)
    assert re.findall(r'data-press="(\w+)"', html) == ["dg", "hl", "out"]
    assert 'data-only="n1"' in html
    grid = html.split("<tbody>")[1]
    assert set(re.findall(r'<button type="button" class="qs-(\w+)', grid)) <= {"dg", "hl", "out"}


def test_pair_choices_per_press() -> None:
    """합판: 조 조합마다 판형별 배치. 첫 배치는 지금까지처럼 시트가 가장 작은 것."""
    spec = cutting.SheetSpec(paper=True, board=False)
    a = cutting.blank("B_CROSS", Decimal(72), Decimal(22), Decimal(105))
    b = cutting.blank("B_FACE", Decimal(70), Decimal(20), Decimal(100))
    got = cutting.pair_choices(a, b, "B_CROSS", spec)
    assert [c[0] for c in got.values()] == cutting.pair_candidates(a, b, "B_CROSS", spec)
    assert [(c.die_press, c.sheet) for c in got[5, 9]][:2] == [
        ("hl", (795, 850)),
        ("dg", (671, 1024)),
    ]
    for found in got.values():
        assert len({c.die_press for c in found}) == len(found)
        areas = [c.sheet[0] * c.sheet[1] for c in found]
        assert areas == sorted(areas)
