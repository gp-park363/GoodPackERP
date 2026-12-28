"""판 화면 정리 (12/28): 「기본 정보」 카드 없이 맨 위 `판 이름 [ ]`.
원지·원단·규격은 판 사양 한 곳, [저장]은 맨 아래 한 번.
목형실은 판 사양에서 원지·원단 규격만 고친다."""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.models import AppUser
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Item
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401

pytestmark = pytest.mark.db
BOX = "F001050002300"


def _draft_plate_item(db: Session) -> Item:
    from app.domain.masterdata.demo import seed_demo

    seed_demo(db)
    box = db.scalar(select(Item).where(Item.code == BOX))
    paper = db.scalar(select(Item).where(Item.category == "P").order_by(Item.id))
    assert box is not None and paper is not None
    it = md.create_item(
        db, "F",
        {"name": "판 화면 점검", "customer_id": box.customer_id, "procurement": "make",
         "paper_item_id": paper.id, "paper_length": 788, "paper_width": 545},
        allow_duplicate=True,
    )  # fmt: skip
    assert it.plate is not None
    return it


class _Admin:
    def can(self, _: str) -> bool:
        return True


def test_plate_spec_one_place_one_save(client: TestClient, db: Session) -> None:  # noqa: F811
    it = _draft_plate_item(db)
    lay = it.plate
    assert lay is not None
    page = ok(client, f"/masterdata/layouts/{lay.id}")
    assert "기본 정보" not in page and 'class="plate-name-row"' in page
    assert 'name="sheet_item_id"' not in page and 'name="sheet_length"' not in page  # 겹치지 않음
    assert 'name="paper_length"' in page and page.count("data-foot-save") == 1
    from app.web.erp.routers.layouts import plate_ctx

    auth_values = plate_ctx(db, lay, _Admin())["plate_values"]
    r = client.post(
        f"/masterdata/layouts/{lay.id}/spec",
        data={**auth_values, "name": "새 판 이름", "paper_length": "700", "paper_width": "500"},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303), r.text[-300:]
    db.refresh(lay)
    assert lay.name == "새 판 이름" and lay.sheet_length == 700


def test_mold_edits_only_sizes(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    it = _draft_plate_item(db)
    lay = it.plate
    assert lay is not None
    die = login_as(("design_die",), make_user)
    page = ok(die, f"/masterdata/layouts/{lay.id}")
    assert "목형실은 원지·원단 규격만" in page
    r = die.post(
        f"/masterdata/layouts/{lay.id}/spec",
        data={"name": lay.name, "paper_length": "760", "paper_width": "540", "front_colors": "4"},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303), r.text[-300:]
    db.refresh(lay)
    assert lay.sheet_length == 760 and lay.front_colors != 4  # 인쇄는 못 고침
    assert lay.origin is not None  # 영업이 확인할 처음 값


def test_up_change_redraws_header_chip(client: TestClient, db: Session) -> None:  # noqa: F811
    """앉은 제품 탭에서 조를 고치면 머리의 「독판 n조」도 함께 바뀐다 (oob, 12/28)."""
    it = _draft_plate_item(db)
    lay = it.plate
    assert lay is not None
    line = lay.lines[0]
    page = ok(client, f"/masterdata/layouts/{lay.id}")
    assert (
        page.count('id="lay-up-chip"') == 1
        and "hx-swap-oob" not in page.split("lay-up-chip")[1][:40]
    )
    hx = {"HX-Request": "true", "HX-Target": "tab"}
    r = client.post(f"/masterdata/layouts/{lay.id}/lines/{line.id}", data={"up": "3"}, headers=hx)
    assert r.status_code == 200, r.text[-300:]
    assert 'id="lay-up-chip" hx-swap-oob="true">독판 3조' in r.text
    spec = client.get(f"/masterdata/layouts/{lay.id}?tab=spec", headers=hx).text
    assert 'hx-swap-oob="true">독판 3조' in spec and "3<span" in spec  # 총 조
