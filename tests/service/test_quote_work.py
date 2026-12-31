"""견적의 ERP 기능 (12/31, 7-4): 작성자·영업리더 권한, 확정 칼선 가져오기, 0원 공정, 단가 보기."""

# pyright: basic, reportArgumentType=false, reportOptionalMemberAccess=false
# pyright: reportOptionalSubscript=false, reportOptionalIterable=false
from __future__ import annotations

import io
import re
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.auth.models import AppUser
from app.domain.masterdata import dielines
from app.domain.sales import die_files
from app.domain.sales import quote_sheet as qs
from app.domain.sales.models import Quote
from tests.service.test_masterdata_web import login_as
from tests.service.test_quote_screen import (  # noqa: F401
    BOX,
    HX,
    Sheet,
    db,
    fields,
    place,
    seeded,
    sheet,
    web,
)

pytestmark = pytest.mark.db


def _quote(s: Sheet, db: Session) -> Quote:  # noqa: F811
    db.expire_all()
    return s.db(db)


def _confirmed(db: Session, q: Quote, ups: dict[int, int], size: tuple[str, str]) -> int:  # noqa: F811
    """목형실이 칼선 안을 만들어 확정한 것."""
    ds = dielines.of_quote(db, q.id)
    dl = (dielines.live(ds) or [dielines.add_dieline(db, ds)])[0]
    dielines.update_dieline(db, dl, {"ups": ups, "blank_length": size[0], "blank_width": size[1]})
    die_files.add(db, dl, "layout", die_files.store(db, io.BytesIO(b"l"), "plan.dxf"))
    dielines.confirm_set(db, ds)
    db.commit()
    return dl.id


# ================================================================ 작성자 · 영업리더


def test_only_author_and_lead(
    web: TestClient,  # noqa: F811
    place: tuple[str, int],  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,  # noqa: F811
) -> None:
    author = login_as(("sales",), make_user)
    other = login_as(("sales",), make_user)
    lead = login_as(("sales", "sales_lead"), make_user)
    sh = Sheet(author, place, BOX)
    sh.save("add")
    tier = re.search(r'hx-get="([^"]+/tiers/\d+)"', sh.html)[1]
    page = other.get(sh.url).text
    assert "작성자와 영업리더만 고쳐요" in page
    assert "저장하고 계산" not in page and "견적 확정" not in page and "새 안" not in page
    assert other.get(tier).status_code == 200  # 보기는 된다
    assert other.get(f"{sh.url}/document").status_code == 200
    data = fields(sh.html) | {"margin_rate": "40"}
    qid = sh.url.rsplit("/", 1)[1]
    tries = {
        "save": lambda c: c.post(f"{sh.url}/save", data=data, headers=HX),
        "preview": lambda c: c.post(f"{sh.url}/preview", data=data),
        "confirm_form": lambda c: c.get(f"{sh.url}/confirm"),
        "confirm": lambda c: c.post(f"{sh.url}/confirm", data={}),
        "send": lambda c: c.post(f"{sh.url}/send"),
        "lost": lambda c: c.post(f"{sh.url}/lost", data={"lost_kind": "price"}),
        "reopen": lambda c: c.post(f"{sh.url}/reopen"),
        "convert_form": lambda c: c.get(f"{sh.url}/convert"),
        "convert": lambda c: c.post(f"{sh.url}/convert", data={}),
        "dieline": lambda c: c.post(f"{sh.url}/dieline", data={"title": "", "note": ""}),
        "die_form": lambda c: c.get(f"/sales/requests/die/new?quote={qid}"),
        "die_new": lambda c: c.post("/sales/requests/die/new", data={"quote_id": qid}),
    }
    assert {k: f(other).status_code for k, f in tries.items()} == dict.fromkeys(tries, 403)
    assert _quote(sh, db).code not in other.get("/sales/requests/die/new").text
    assert _quote(sh, db).code in author.get("/sales/requests/die/new").text
    q = _quote(sh, db)
    assert q.status == "draft" and q.margin_rate != 40
    for c, margin in ((lead, "30"), (author, "25")):
        r = c.post(f"{sh.url}/save", data=fields(sh.html) | {"margin_rate": margin}, headers=HX)
        assert r.status_code == 200
        assert _quote(sh, db).margin_rate * 100 == int(margin)


def test_price_permission(
    sheet: Sheet,  # noqa: F811
    make_user: Callable[..., AppUser],
) -> None:
    """단가 보기 권한이 없으면 견적은 열어도 금액·마진율·견적서는 못 본다."""
    viewer = login_as(("view_sales",), make_user)
    page = viewer.get(sheet.url).text
    assert "안 비교" in page
    for word in ("제조원가", "마진율", "원/매", "견적 금액", "고객용 견적서", "근거 보기"):
        assert word not in page, word
    tier = re.search(r'hx-get="([^"]+/tiers/\d+)"', sheet.html)[1]
    for url in (tier, f"{sheet.url}/document", f"{sheet.url}/confirm", f"{sheet.url}/versions/1"):
        assert viewer.get(url).status_code == 403, url
    assert viewer.get("/sales/quotes").status_code == 200


# ================================================================ 칼선 가져오기


def test_dieline_result_into_option(
    web: TestClient,  # noqa: F811
    place: tuple[str, int],  # noqa: F811
    db: Session,  # noqa: F811
) -> None:
    """박스 3종: 배치를 계산하지 않고 목형실이 확정한 조와 칼사이즈를 안에 넣는다."""
    sh = Sheet(web, place, BOX, BOX | {"name": "둘째"}, BOX | {"name": "셋째"})
    r = web.post(f"{sh.url}/dieline", data={"title": "세 박스", "note": ""})
    assert r.status_code == 200, r.text[:300]
    q = _quote(sh, db)
    ids = [b.item_id for b in q.boxes]
    page = web.get(sh.url).text
    assert "새 안 만들기" not in page  # 아직 확정 전
    ups = dict(zip(ids, (4, 2, 1), strict=True))
    dl = _confirmed(db, q, ups, ("900.4", "600"))
    sh.html = web.get(sh.url).text
    assert f'value="die:{dl}"' in sh.html

    sh.save(f"die:{dl}")
    [opt] = _quote(sh, db).options
    assert {ob.item_id: ob.up for ob in opt.boxes} == ups
    assert (opt.blank_length, opt.blank_width, opt.dieline_id) == (901, 600, dl)
    assert opt.sheet_length is None  # 종이는 담당자가 넣는다
    assert "넣음" in sh.html and "목형실 칼선에서" in sh.html

    big = {f"o{opt.id}-sheet_length": "1000", f"o{opt.id}-sheet_width": "700"}
    sh.save("", **big)
    [opt] = _quote(sh, db).options
    assert (opt.dieline_id, opt.blank_length, opt.sheet_length) == (dl, 901, 1000)
    assert opt.boxes[0].tiers[0].sheets == 250  # 1,000개 ÷ 4조
    assert not [w for w in qs.layout_warnings(db, opt) if "칼선" in w]
    sh.save("", **{f"o{opt.id}-sheet_length": "800"})
    [opt] = _quote(sh, db).options
    assert any("칼사이즈보다 작아요" in w for w in qs.layout_warnings(db, opt))

    sh.save("", **{f"o{opt.id}-up-{ids[0]}": "3"})  # 조를 고치면 칼선과 끊긴다
    [opt] = _quote(sh, db).options
    assert opt.dieline_id is None and opt.blank_length is None
    sh.save(f"die:{dl}:{opt.id}")
    [opt] = _quote(sh, db).options
    assert opt.dieline_id == dl and opt.boxes[0].up == 4
    assert "찾을 수 없" in sh.save(f"die:{dl}:99999", ok=False)

    ds = dielines.of_quote(db, q.id)  # 목형실이 새 버전을 만들면 알린다
    dielines.new_version(db, ds)
    db.commit()
    [opt] = _quote(sh, db).options
    assert any("새 버전" in w for w in qs.layout_warnings(db, opt))
    assert "확정한 칼선만" in sh.save(f"die:{dl}", ok=False)


def test_dieline_single_box_keeps_over_grid(
    sheet: Sheet,  # noqa: F811
    web: TestClient,  # noqa: F811
    db: Session,  # noqa: F811
) -> None:
    """배치를 계산한 안에 칼선을 넣으면 계산한 배치 대신 칼선 값이 남는다. 다시 고르면 끊긴다."""
    web.post(f"{sheet.url}/dieline", data={"title": "", "note": ""})
    q = _quote(sheet, db)
    item, old = q.boxes[0].item_id, q.options[0].id
    dl = _confirmed(db, q, {item: 3}, ("700", "500"))
    sheet.html = web.get(sheet.url).text
    sheet.save(f"die:{dl}:{old}")
    sheet.save("")
    [opt] = _quote(sheet, db).options
    assert (opt.boxes[0].up, opt.blank_length, opt.grid_cols) == (3, 700, None)
    html = sheet.save(f"layout:{opt.id}")
    sheet.save(re.findall(r'value="(apply:[^"]+)"', html)[0])
    [opt] = _quote(sheet, db).options
    assert opt.dieline_id is None and opt.grid_cols


# ================================================================ 0원 공정


def test_zero_prices_shown_on_confirm(
    sheet: Sheet,  # noqa: F811
    web: TestClient,  # noqa: F811
    db: Session,  # noqa: F811
) -> None:
    [opt] = _quote(sheet, db).options
    before = qs.zero_prices(db, opt)
    assert not any("톰슨" in x for x in before)
    sheet.save("", **{f"o{opt.id}-thomson-price": "0"})
    [opt] = _quote(sheet, db).options
    names = qs.zero_prices(db, opt)
    page = web.get(f"{sheet.url}/confirm").text
    assert "단가가 0원이에요" in page
    assert set(names) - set(before) == {"톰슨"}, names
    item = opt.boxes[0].item_id
    pick = {f"pick-{opt.id}": "1", f"qty-{opt.id}-{item}": "5000"}
    web.post(f"{sheet.url}/confirm", data=pick)
    assert _quote(sheet, db).status == "confirmed"  # 막지는 않는다


# ================================================================ 기준 단가


def test_standard_price_follows_size(sheet: Sheet, db: Session) -> None:  # noqa: F811
    """소수 넷째 자리보다 긴 기준 단가도 다시 읽었을 때 직접 고친 단가로 보지 않는다."""
    oid = sheet.opts[0]
    for length in ("1020", "900"):
        sheet.save("", **{f"o{oid}-sheet_length": length, f"o{oid}-sheet_width": "700"})
        [opt] = _quote(sheet, db).options
        assert opt.sheet_price and opt.sheet_price == qs.sheet_standard(db, opt, "sheet"), length
        assert fields(sheet.html)[f"o{oid}-sheet_price"] == ""  # 직접 넣은 단가가 아니다
