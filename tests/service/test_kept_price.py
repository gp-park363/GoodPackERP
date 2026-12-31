"""발주·실적에 남긴 단가와 단가 조건·구간 화면, 판 사용 개수 (12/31, 가이드 4단계)."""

import io
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.calc import process_price as pp
from app.core import clock
from app.core.audit import AuditLog
from app.core.auth.models import AppUser
from app.domain.costing import service as costing
from app.domain.costing.demo import finish_job
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import ProcessDetail, ProcessRate, ProcessRateTier, SheetPrice
from app.domain.mes import service as mes
from app.domain.mes.models import OutsourceOrder, WorkResult
from app.domain.production import planning, pricing
from app.domain.production.demo import seed_production_demo
from app.domain.production.models import Job, WorkOrder
from app.domain.production.plan_demo import seed_planning_demo
from app.domain.sales.demo import seed_sales_demo
from app.web.erp.masters import excel, specs
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db

ME = mes.Actor(user_id=None)


@pytest.fixture
def job(db: Session) -> Job:
    seed_demo(db)  # client 픽스처가 이미 넣었을 수 있다
    assert seed_sales_demo(db) and seed_production_demo(db) and seed_planning_demo(db)
    job = db.scalar(select(Job))
    assert job is not None
    return job


def _wo(job: Job, code: str) -> WorkOrder:
    return next(w for w in job.work_orders if w.process_code == code)


def _raise_all(db: Session) -> None:
    """단가표를 모두 바꾼다: 10배에 최소 금액까지."""
    for r in db.scalars(select(ProcessRate)):
        r.unit_price = (r.unit_price or D(0)) * 10 + 7
        r.min_charge = D(9_000_000)
        r.material_price = (r.material_price or D(0)) * 10 + 3
    db.flush()


def test_dump_load_round_trip() -> None:
    rate = pp.Rate(
        "ream_equiv", D("12.5"), base_fee=D(100), min_unit=D("3.25"), special_fee=D(5000),
        tiers=(pp.Tier(D(1), D(50), D(4)), pp.Tier(D("10.5"), D(40))), tier_basis="ream",
        tier_linear=True, equiv_colors=4, per_face=True, spot_only_min={3: D(250000)},
    )  # fmt: skip
    t = pricing.Terms("general", rate, "REAMC", D(9000), "plate", 7)
    assert pricing.load(pricing.dump(t)) == t
    assert pricing.dump(pricing.Terms("none", rate)) is None and pricing.load(None) is None
    # 양면합지: 2차 단가와 할증까지
    two = replace(rate, second=pp.Rate("m2", D(110)), second_rate=D("1.35"), second_setup=D(20000))
    t = replace(t, rate=two)
    data = json.loads(json.dumps(pricing.dump(t)))
    assert pricing.load(data) == t
    # 2차 칸이 없던 때 남긴 단가
    for k in ("face", "back", "second", "second_rate", "second_setup"):
        del data["rate"][k]
    old = pricing.load(data)
    assert old is not None and old.rate == rate


def test_past_amounts_stay_when_rates_change(db: Session, job: Job) -> None:
    """통과 기준: 단가표를 바꿔도 지난 발주·정산·원가 금액이 그대로."""
    finish_job(db, job)
    month = f"{clock.today():%Y-%m}"
    kinds = ("outsource",)

    def now() -> tuple[object, ...]:
        cost = costing.job_cost(db, job)
        lines = [(c.element, c.label, c.amount) for c in cost.common]
        lines += [(c.element, c.label, c.amount) for i in cost.items for c in i.lines]
        ss = costing.build_settlements(db, month, kinds=kinds)
        return lines, [(s.partner_id, s.amount, [x.note for x in s.lines]) for s in ss]

    before = now()
    assert before[1] and any(el == "process" for el, _, _ in before[0])  # type: ignore[index,union-attr]
    _raise_all(db)
    assert now() == before
    # 남긴 단가가 없으면(옛 자료) 지금 단가표로 계산한다
    for r in db.scalars(select(WorkResult)):
        r.price_terms = None
    db.flush()
    assert now() != before


def test_new_order_uses_new_rate_old_keeps(db: Session, job: Job) -> None:
    os = mes.os_of(db, _wo(job, "OP02"))
    assert os is not None and os.price_terms is not None
    old = mes.kept_price(db, os, os.qty)
    assert old.amount == os.amount
    _raise_all(db)
    assert mes.kept_price(db, os, os.qty) == old
    assert mes.os_price(db, _wo(job, "OP02")).amount == 9_000_000
    # 분할 Lot처럼 수량이 바뀌어도 발주할 때의 단가 (40원/매, 최소 50,000원)
    mes.change_qty(db, os, D(5000))
    assert (os.qty, os.unit_price, os.amount) == (5000, 40, 200000)
    # 작성 상태에서 [단가 다시 적용]은 새 단가로
    os.status = "draft"
    assert mes.apply_price(db, os).amount == os.amount == 9_000_000
    assert mes.kept_price(db, os, os.qty).amount == 9_000_000


def test_manual_price_is_the_settlement_base(db: Session, job: Job) -> None:
    os = mes.os_of(db, _wo(job, "OP02"))
    assert os is not None
    os.status = "draft"
    os.qty = D(1000)
    mes.set_price(db, os, D(70), D(70000))
    assert os.price_terms is None
    assert mes.kept_price(db, os, D(1000)).amount == 70000
    assert mes.kept_price(db, os, D(950)).amount == 66500  # 받은 수량 비율
    mes.set_price(db, os, D(0), D(80000))  # 단가 없이 금액만 = 정액
    assert mes.kept_price(db, os, D(950)).amount == 80000
    finish_job(db, job)
    st = costing.os_settle(db, os)
    assert st is not None and (st.amount, st.note) == (80000, "직접 입력 금액")


def test_partial_results_keep_first_price(db: Session, job: Job) -> None:
    """나눠 넣는 동안 단가표가 바뀌어도 한 작업은 한 단가. 단가 없던 실적은 나중 단가를 쓴다."""
    wo = _wo(job, "OP05")
    first = mes._result_price(db, wo, [])
    prior = WorkResult(work_order_id=wo.id, input_qty=D(10), good_qty=D(10), **first)
    _raise_all(db)
    assert mes._result_price(db, wo, [prior]) == first
    assert mes._result_price(db, wo, []) != first
    for r in db.scalars(select(ProcessRate).where(ProcessRate.process_code == "OP05")):
        r.is_active = False
    db.flush()
    assert mes._result_price(db, wo, []) == {"price_terms": None}


def test_plate_usage_counts(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,
    job: Job,
) -> None:
    """다시 출력한 판도 세고, 출력 뒤 판형이 바뀌어도 그대로. 외부 출력은 세지 않는다."""
    wo = _wo(job, "OP00")
    today = clock.today()
    n0 = sum(int(u.res.input_qty) for u in planning.plate_usage(db, today, today))
    for plates, press in ((4, "dg"), (1, "hl")):
        db.add(
            WorkResult(
                work_order_id=wo.id, input_qty=D(plates), good_qty=D(plates), press=press,
                ended_at=clock.now(),
            )
        )  # fmt: skip
        db.flush()
    db.add(
        WorkResult(
            work_order_id=wo.id, input_qty=D(9), good_qty=D(9), press="dg",
            ended_at=clock.now(), partner_id=_wo(job, "OP02").partner_id,
        )
    )  # fmt: skip
    db.flush()
    wo.process_detail_id = db.scalar(
        select(ProcessDetail.id).where(
            ProcessDetail.process_code == "OP00", ProcessDetail.code == "HL"
        )
    )
    db.flush()
    rows = planning.plate_usage(db, today, today)
    assert sum(int(u.res.input_qty) for u in rows) == n0 + 5
    assert {(int(u.res.input_qty), u.press) for u in rows} >= {(4, "dg"), (1, "hl")}
    assert next(u for u in rows if u.res.input_qty == 1).again
    past = today - timedelta(days=1)
    assert planning.plate_usage(db, past, past) == []
    page = ok(login_as(("design",), make_user), "/production/plates/usage")
    assert "다시 출력 1판 포함" in page and wo.code in page


def test_result_records_press(db: Session, job: Job) -> None:
    wo = _wo(job, "OP00")
    assert wo.detail is not None
    kept = mes._result_price(db, wo, [])
    assert kept["press"] == wo.detail.code.lower()
    assert kept["price_terms"]["material_price"]  # 판 단가도 남는다


# ---------------------------------------------------------------- 화면


def test_rate_screen_conditions_and_tiers(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,
) -> None:
    sales = login_as(("sales",), make_user)
    data = {
        "process_code": "OP05", "unit_code": "SHT", "unit_price": "0", "min_charge": "75000",
        "press": "hl", "material": "board", "flutes": "FE", "ply": "single", "printed": "Y",
        "up_from": "2", "up_to": "4", "tier_basis": "sheet", "setup_fee": "20000",
        "spot_only_min": "3:250000, 4 : 400000", "tiers": "1:50:30; 1,000:45; 3000:40",
    }  # fmt: skip

    def post(url: str, **kw: str) -> tuple[int, str]:
        r = sales.post(url, data=data | kw, follow_redirects=False)
        return r.status_code, r.headers.get("location", "") or r.text

    code, loc = post("/masterdata/process-rates/new")
    assert code == 303, loc
    url = loc.split("?")[0]
    row = db.get(ProcessRate, int(url.rsplit("/", 1)[1]))
    assert row is not None
    assert (row.press, row.flutes, row.printed, row.up_to) == ("hl", "FE", True, 4)
    assert row.spot_only_min == "3:250000,4:400000" and row.setup_fee == 20000
    assert [(t.start, t.unit_price, t.min_unit) for t in row.tiers] == [
        (1, 50, 30), (1000, 45, None), (3000, 40, None),
    ]  # fmt: skip
    page = ok(sales, url)
    assert 'value="1:50:30; 1000:45; 3000:40"' in page and "적용 조건" in page
    # 구간을 바꾸고 줄이고 순서를 섞어도 저장된다. 구간만 바꿔도 기록이 남는다
    keep = {t.start: t.id for t in row.tiers}
    code, loc = post(url, tiers="3000:39; 500:47; 1:50")
    assert code == 303, loc
    db.expire_all()
    assert [(t.start, t.unit_price) for t in row.tiers] == [(1, 50), (500, 47), (3000, 39)]
    assert row.tiers[0].id == keep[D(1)] and row.tiers[0].min_unit is None
    logs = list(
        db.scalars(
            select(AuditLog).where(AuditLog.entity == "process_rate", AuditLog.entity_id == row.id)
        )
    )
    assert len(logs) == 2
    # 잘못된 값
    for kw, msg in (
        ({"tiers": "1:50; 1:40"}, "두 번"),
        ({"tiers": "1:"}, "단가(원)"),
        ({"tiers": "1:-5"}, "0 이상"),
        ({"flutes": "ZZ"}, "골 코드표"),
    ):
        code, text = post(url, **kw)
        assert code == 422 and msg in text, kw
    code, text = post(url, up_from="5")
    assert code >= 400 and "조 수 범위" in text
    code, text = post(url, spot_only_min="세 도")
    assert code >= 400 and "별색" in text
    db.expire_all()
    assert len(row.tiers) == 3
    # 비우면 지운다
    code, loc = post(url, tiers="", printed="", press="")
    db.expire_all()
    assert code == 303 and row.tiers == [] and row.printed is None and row.press is None


def _import(db: Session, key: str, rows: list[dict[str, object]]) -> list[str | None]:
    spec = specs.SPECS[key]
    labels = {f.name: f.label for f in spec.excel_fields}
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    names = list(dict.fromkeys(k for r in rows for k in r))
    ws.append([labels[n] for n in names])
    for r in rows:
        ws.append([r.get(n) for n in names])
    buf = io.BytesIO()
    wb.save(buf)
    _, read = excel.read_rows(spec, buf.getvalue())
    return [excel._apply(db, spec, r, {})[0] for r in read]


def test_excel_same_condition_updates(db: Session) -> None:
    """조건까지 같은 줄만 같은 줄: 다시 올리면 고치고, 조건이 다르면 새 줄."""
    assert seed_demo(db)
    for r in db.scalars(select(ProcessRate)):
        db.delete(r)
    db.flush()
    base: dict[str, object] = {"process_code": "OP05", "unit_code": "SHT", "min_charge": 75000}
    rows: list[dict[str, object]] = [
        base | {"unit_price": 50},
        base | {"unit_price": 60, "press": "대국전", "printed": "없음"},
        base | {"unit_price": 70, "press": "하드롱", "tiers": "1:70; 500:65"},
        {"process_code": "OP01", "unit_code": "SHTC", "unit_price": 5},
    ]
    assert _import(db, "process-rates", rows) == ["create"] * 4
    for r in rows:
        r["unit_price"] = int(str(r["unit_price"])) + 1
    rows[2]["tiers"] = "1:71"
    assert _import(db, "process-rates", rows) == ["update"] * 4
    got = {(r.press, r.printed): r for r in db.scalars(select(ProcessRate))}
    assert len(got) == 3 and got["dg", False].unit_price == 61
    assert db.scalars(select(ProcessRateTier.unit_price)).all() == [71]
    spec = specs.SPECS["process-rates"]
    assert excel.template(db, spec)  # 양식도 만들어진다


def test_sheet_price_sizes(
    client: TestClient,  # noqa: F811
    make_user: Callable[..., AppUser],
    db: Session,
) -> None:
    row = db.scalar(select(SheetPrice).where(SheetPrice.category == "P"))
    assert row is not None
    sales = login_as(("sales",), make_user)
    data = {
        "partner_id": row.partner.code, "category": "P", "paper_type": row.paper_type or "",
        "gsm": str(row.gsm), "price_unit": "REAM", "unit_price": "120000", "is_active": "on",
        "sizes": "788:1091:120000; 720:1000:98000:Y", "order_unit": "250",
        "oversize_rate": "5", "variant_margin": "10",
    }  # fmt: skip
    r = sales.post(f"/masterdata/sheet-prices/{row.id}", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    db.expire_all()
    assert [(s.sheet_length, s.ream_price, s.no_flip) for s in row.sizes] == [
        (788, 120000, False), (720, 98000, True),
    ]  # fmt: skip
    assert row.oversize_rate == D("0.05") and row.order_unit == 250
    assert "720:1000:98000:Y" in ok(sales, f"/masterdata/sheet-prices/{row.id}")


def test_every_order_keeps_terms(db: Session, job: Job) -> None:
    oss = db.scalars(select(OutsourceOrder)).all()
    assert oss and all(o.price_terms for o in oss if o.price_source in ("partner", "general"))
