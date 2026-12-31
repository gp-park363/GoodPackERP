"""새 견적의 금액이 box_cals 원본(JS)과 같은지 (12/31 견적 이식 7-3). 기준값 = tests/golden.

견적 안을 실제 서비스로 만들어(코드표·공정단가표·원지 단가 → 계산) 공정마다 금액을 맞춰 본다.
±1원은 반올림 순서 차이다.
"""

from __future__ import annotations

import csv
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from math import ceil
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, select
from sqlalchemy.orm import Session

from app.calc import cutting
from app.core import units  # noqa: F401  (단위 표 등록)
from app.core.db import engine
from app.domain.masterdata import base_seed
from app.domain.masterdata import service as md
from app.domain.masterdata.models import CodeValue, Customer, Item, ProcessRate
from app.domain.masterdata.sheet_size import SheetSize
from app.domain.reset import wipe_all
from app.domain.sales import quote_sheet as qs

GOLDEN = Path(__file__).parents[1] / "golden"
CASES = json.loads((GOLDEN / "cases.json").read_text(encoding="utf-8"))
PAPER_TYPES = {
    "SC": "SCB", "AB라이트": "ABR", "아트": "ART", "IV": "IV0", "BV": "BV0", "B": "B00",
    "KB": "KB0", "알리킹": "ALK", "CCP": "CCP", "뷰티팩": "BTP", "스노우": "SNW",
    "편아트": "PAT", "모조(백상)": "MOJ",
}  # fmt: skip
MIX_GSM = {"KLB175": "KLB", "KLB300": "KLB", "KK180": "KK"}
BOX = {
    "A형": "BT05", "B형-엇갈린맞뚜껑": "BT03", "B형-마주보는맞뚜껑": "BT02",
    "B형-십자조립": "BT13", "B형-삼면접착": "BT01", "G형": "BT04",
}  # fmt: skip
COAT = {
    "유광라미": "OPP_GLOSS", "무광라미": "OPP_MATTE", "벨벳라미": "VELVET", "유광CR": "CR_GLOSS",
    "유광IR": "IR_GLOSS", "OC": "OC", "고주파": "HF", "기계코팅": "VARNISH",
}  # fmt: skip
POST = {"형압": "PRESS", "엠보": "EMBOSS", "에칭": "ETCH", "실크": "SILK_SPOT", "박": "GOLD"}
GLUE = {"단면": "M1", "3면": "M3", "2면": "M2", "4면": "M4"}


@contextmanager
def original_base(clear: Callable[[Session], object]) -> Iterator[Connection]:
    """기준정보를 한 번만 넣고 모두 되돌린다 (시험이 800개라 하나마다 넣으면 오래 걸린다).

    기준값은 검토 전 원본 단가로 만들었다. 검토에서 바뀐 두 가지(원지·원단 표준 단가,
    외주 톰슨 한계의 단가)만 원본 값으로 바꿔 넣고 나머지는 지금 기준정보를 그대로 쓴다."""
    with pytest.MonkeyPatch.context() as mp, engine.connect() as conn:
        rows = base_seed._rows

        def original(name: str) -> Iterator[dict[str, str]]:
            if name == "sheet_prices.csv":
                with (GOLDEN / name).open(encoding="utf-8") as f:
                    yield from csv.DictReader(f)
            else:
                yield from rows(name)

        mp.setattr(base_seed, "_rows", original)
        trans = conn.begin()
        with Session(bind=conn, join_transaction_mode="create_savepoint") as s:
            clear(s)  # 마이그레이션이 넣은 견본 단가를 지운다
            base_seed.seed_base(s)
            die = s.scalars(
                select(ProcessRate).where(
                    ProcessRate.process_code == "OP05", ProcessRate.press == "out"
                )
            ).one()
            die.unit_price, die.min_charge, die.needs_price = Decimal(150), Decimal(100_000), False
            s.add(Customer(code="G0001", name="비교 시험"))
            s.commit()
        yield conn
        trans.rollback()


@pytest.fixture(scope="module")
def seeded() -> Iterator[Connection]:
    with original_base(wipe_all) as conn:
        yield conn


@pytest.fixture
def db(seeded: Connection) -> Iterator[Session]:
    point = seeded.begin_nested()
    with Session(bind=seeded, join_transaction_mode="create_savepoint") as s:
        yield s
    point.rollback()


def paper(db: Session, p: list[Any]) -> Item:
    code = f"P{PAPER_TYPES[p[0]]}{p[1]:03d}"
    it = db.scalar(select(Item).where(Item.code == code))
    if it is None:
        pytest.skip(f"{code}: 검토 문서에서 뺀 원지")
    return it


def board(db: Session, b: list[str]) -> Item:
    name = b[0]
    for k, v in MIX_GSM.items():
        name = name.replace(k, v)
    mix = db.scalar(select(CodeValue.code).where(CodeValue.type == "mix", CodeValue.name == name))
    flute = b[1] if len(b[1]) == 2 else f"F{b[1]}"
    return db.scalars(select(Item).where(Item.code == f"S{mix}{flute}")).one()


def near(got: Decimal, want: float, tol: float = 1) -> bool:
    return abs(float(got) - want) <= tol


def build(db: Session, c: dict[str, Any]) -> tuple[Any, Any]:
    customer = db.scalar(select(Customer.id).where(Customer.code == "G0001"))
    q = qs.register_quote(
        db,
        {"customer_id": customer, "default_tiers": "500 3000 24000"},
        [{"name": "시험", "box_type": BOX[c["type"]], "length": c["dims"]["L"],
          "width": c["dims"]["W"], "height": c["dims"]["H"]}],
    )  # fmt: skip
    opt = qs.add_option(db, q)
    d = {(x.process_code, x.code): x.id for x in md.details(db)}
    pr = c["print"] or {}
    method = {"옵셋": "offset", "UV인쇄": "uv", "수지인쇄": "flexo", None: "none"}[pr.get("type")]
    procs: list[dict[str, Any]] = []
    if pr:
        code = {"offset": "OFFSET", "uv": "UV", "flexo": "FLEXO"}[method]
        procs.append({"process_code": "OP01", "process_detail_id": d["OP01", code]})
    if c["coating"]:
        procs.append({"process_code": "OP02", "process_detail_id": d["OP02", COAT[c["coating"]]]})
    if c["postpress"]:
        v = c["postpress"]["value"]
        fee = c["postpress"].get("fee")
        # 원본은 뒤 원지가 있으면 에칭 면적을 뒤 원지로 본다
        procs.append(
            {"process_code": "OP03", "process_detail_id": d["OP03", POST[v]],
             "unit_price": Decimal(fee) if fee else None, "on_back": v == "에칭" and c["back"]}
        )  # fmt: skip
    if "lamination" in c["res"]:
        procs.append({"process_code": "OP04"})
    procs.append({"process_code": "OP05"})
    # 원본은 큰 B형을 저절로 수접으로 바꾼다. 새 화면은 처음 값과 경고로 권한다
    glue = "HAND" if qs.hand_glue(db, q.boxes[0].item) else GLUE[c["gluing"]]
    procs.append(
        {"process_code": "OP07", "process_detail_id": d["OP07", glue],
         "item_id": q.boxes[0].item_id, "unit_price": Decimal(c["gluingPrice"])}
    )  # fmt: skip
    main = c["sheet"] or c["liner"]
    combo = {"double": "paper_board", "mama": "paper"}.get(c["combo"], c["combo"])
    values = {
        "production_type": combo,
        "sheet_item_id": (paper(db, c["paper"]) if c["paper"] else board(db, c["board"])).id,
        "liner_item_id": board(db, c["board"]).id if combo == "paper_board" else None,
        "back_item_id": paper(db, c["paper2"]).id if c["paper2"] else None,
        "sheet_length": main[0], "sheet_width": main[1],
        "print_method": method,
        "front_colors": pr.get("colors"), "front_spot": pr.get("special"),
        "front_special": pr.get("specialPlus"),
        "blank_length": c["blank"][0], "blank_width": c["blank"][1],
        "grid_cols": c["grid"][0], "grid_rows": c["grid"][1],
    }  # fmt: skip
    if combo == "paper_board":
        values |= {"liner_length": c["liner"][0], "liner_width": c["liner"][1]}
    if c["back"]:
        values |= {"back_length": c["back"][0], "back_width": c["back"][1]}
    up = c["grid"][0] * c["grid"][1]
    qs.update_option(db, q, opt, values, boxes=[(q.boxes[0].item_id, up)], processes=procs)
    return q, opt


@pytest.mark.parametrize("c", CASES, ids=range(len(CASES)))
def test_same_as_js(db: Session, c: dict[str, Any]) -> None:
    q, opt = build(db, c)
    spec = qs.sheet_spec(db, opt)
    it = q.boxes[0].item

    # 칼사이즈 · 판형 · 시트 크기
    b = cutting.blank(
        cutting.SHAPES[it.box_type or ""], it.length, it.width, it.height,
        flute=spec.flute, both_sides=c["combo"] == "double",
    )  # fmt: skip
    # 딱 0.5mm로 끝나면 원본의 소수 오차로 1mm 다를 수 있다 (938.5 → 원본 938)
    assert all(abs(x - y) <= 1 for x, y in zip(b.grid(*c["grid"]), c["blank"], strict=True))
    ctx = qs.rate_context(db, opt)
    assert ctx.press == c["press"]
    sheet, liner, back = cutting.sheet_sizes(
        c["blank"][0],
        c["blank"][1],
        c["press"],
        spec,
        swap=cutting.SHAPES[it.box_type or ""] in cutting.SWAP_GRAIN,
    )
    assert list(sheet) == (c["sheet"] or c["liner"])
    assert (list(liner) if liner else None) == (c["liner"] if c["sheet"] else None)
    assert (list(back) if back else None) == c["back"]

    # 공정비 · 판비 (수량 구간마다)
    cost = qs.option_cost(db, opt)
    assert not cost.missing_rates
    for i, qty in enumerate(c["qty"]):
        r = qs.quote_calc.estimate(
            qs.box_input(q, opt, opt.boxes[0], {opt.boxes[0].item_id: qty}, cost, Decimal(0))
        )
        lines = {p.process_code: ln for p, ln in zip(opt.processes, r.process_lines, strict=True)}
        res = c["res"]
        if "print" in res:
            assert near(lines["OP01"].amount + r.plate, res["print"][0][i]), lines["OP01"].note
        for key, code in (("coating", "OP02"), ("postpress", "OP03"), ("lamination", "OP04"),
                          ("thomson", "OP05"), ("gluing", "OP07")):  # fmt: skip
            if key in res:
                # 벨벳은 원본이 장당 단가를 원 단위로 먼저 반올림한다
                tol = r.sheets * 0.5 + 1 if c["coating"] == "벨벳라미" and key == "coating" else 1
                assert near(lines[code].amount, res[key][0][i], tol), (key, lines[code].note)


def option_of(db: Session, item: Item, size: list[int], supplier: str) -> Any:
    opts = md.quote_price_options(db, item, SheetSize(*size))
    return next((o for o in opts if o.partner.name == supplier), None)


@pytest.mark.parametrize("c", CASES, ids=range(len(CASES)))
def test_sheet_price_same_as_js(db: Session, c: dict[str, Any]) -> None:
    """시트 1매 단가. 원본의 여분·주문 단위 올림은 견적에서 쓰지 않으므로 매당 금액으로 본다."""
    for key, ref, size in (("paper", "paper", "sheet"), ("paper2", "paper2", "back")):
        if not c[ref]:
            continue
        got = option_of(db, paper(db, c[ref]), c[size], c[ref][2])
        want = c["res"][key]
        if "error" in want:
            assert got is None
            continue
        n = want["sheets"][-1]
        assert got is not None
        assert abs(float(got.per_sheet) * n - want["amounts"][-1]) <= 1, got.label
    if c["board"]:
        got = option_of(db, board(db, c["board"]), c["liner"], c["board"][2])
        want = c["res"]["board"]
        if "error" in want:
            assert got is None
            return
        up = c["grid"][0] * c["grid"][1]
        n = ceil(ceil(c["qty"][-1] / up) / want["lanes"]) * want["lanes"]
        assert abs(float(got.per_sheet) * n - want["amounts"][-1]) <= 1, got.label
