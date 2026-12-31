"""새 데모 (12/31): 새 기준정보(seed-base) 위에 고객과 견적·발주서를 단계별로 넣는다.

옛 데모(masterdata.demo 등)는 옛 코드·옛 견적 줄로 만들어 새 기준정보와 맞지 않는다. 이 데모는
처리 함수(견적 등록 → 안 → 확정 → 칼선 확정 → 발주서 전환 → 발주서 확정 → 생산 확인)를 그대로
타서 화면에서 한 것과 같다. 개발·테스트 서버에서만 쓴다 (`goodpackerp seed-demo`).

| 고객 | 견적 | 단계 |
|---|---|---|
| 데모 식품 | 과자 선물 상자 | 견적 작성 중, 칼선 의뢰 (목형실 접수 대기) |
| 데모 화장품 | 크림 단상자 | 견적 제출 |
| 데모 화장품 | 샘플 상자 | 실주 (가격) |
| 데모 식품 | 선물 세트 (상자 + 속 상자, 합판) | 견적 확정 → 칼선 확정 → 발주서 등록 |
| 데모 화장품 | 앰플 세트 상자 | 발주서 확정 (디자인·목형 의뢰, 원지 발주서 초안, 생산 오더 대기) |
| 데모 식품 | 소스 박스 | 생산 확인까지 (Job) |

데모 고객이 이미 있으면 아무것도 하지 않는다.
"""

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock, numbering
from app.domain.masterdata import dielines
from app.domain.masterdata.models import Customer, CustomerAddress, CustomerContact, Item
from app.domain.sales import die_files, release
from app.domain.sales import order_convert as oc
from app.domain.sales import quote_sheet as qs
from app.domain.sales import service as sales
from app.domain.sales.models import Quote

CUSTOMERS = (
    ("데모 식품", "서울시 금천구 가산디지털1로 1", "02-111-1111"),
    ("데모 화장품", "경기도 화성시 동탄산단 2길 2", "031-222-2222"),
)


@dataclass(frozen=True)
class Box:
    name: str
    size: tuple[int, int, int]  # 장 × 폭 × 고 (mm)
    up: int  # 견적 조
    qty: int  # 확정 수량


@dataclass(frozen=True)
class Case:
    customer: str
    title: str
    stage: str  # draft · sent · lost · order · confirmed · released
    boxes: Sequence[Box]
    paper: str  # 원지 품목 코드 (기준정보)
    sheet: tuple[int, int]  # 시트 규격
    colors: int
    tiers: str
    blank: tuple[int, int] = (640, 480)  # 확정 칼사이즈
    note: str = ""


CASES = (
    Case(
        "데모 식품", "과자 선물 상자", "draft",
        (Box("과자 선물 상자", (240, 180, 60), 2, 3000),),
        "PSCB350", (788, 545), 4, "1,000 / 3,000 / 5,000",
        note="칼선 의뢰 함께 (목형실 접수 대기)",
    ),
    Case(
        "데모 화장품", "크림 단상자", "sent",
        (Box("크림 단상자", (60, 60, 150), 8, 10000),),
        "PSCB350", (788, 545), 4, "5,000 / 10,000 / 20,000",
    ),
    Case(
        "데모 화장품", "샘플 상자", "lost",
        (Box("샘플 상자", (90, 60, 30), 12, 5000),),
        "PSCB300", (788, 545), 2, "3,000 / 5,000",
    ),
    Case(
        "데모 식품", "선물 세트", "order",
        (Box("선물 상자", (200, 150, 80), 2, 3000), Box("속 상자", (100, 80, 40), 4, 6000)),
        "PSCB350", (788, 545), 4, "1,000 / 3,000",
    ),
    Case(
        "데모 화장품", "앰플 세트 상자", "confirmed",
        (Box("앰플 세트 상자", (180, 120, 50), 3, 4000),),
        "PSCB350", (788, 545), 4, "2,000 / 4,000",
    ),
    Case(
        "데모 식품", "소스 박스", "released",
        (Box("소스 박스", (150, 100, 120), 2, 2000),),
        "PSCB300", (788, 545), 2, "2,000 / 5,000",
    ),
)  # fmt: skip


def _customer(db: Session, name: str, address: str, phone: str) -> Customer:
    c = Customer(code=numbering.next_number(db, "customer"), name=name, phone=phone)
    db.add(c)
    db.flush()
    short = name.replace("데모 ", "")
    db.add(CustomerContact(customer_id=c.id, name=f"{short} 구매", duty="발주", phone=phone))
    db.add(CustomerContact(customer_id=c.id, name=f"{short} 디자인", duty="디자인"))
    db.add(CustomerAddress(customer_id=c.id, kind="delivery", address=address))
    db.flush()
    return c


def _quote(db: Session, cust: Customer, case: Case) -> Quote:
    paper = db.scalar(select(Item).where(Item.code == case.paper))
    if paper is None:
        raise RuntimeError(f"기준정보에 원지 {case.paper}가 없어요 (seed-base 먼저).")
    q = qs.register_quote(
        db,
        {"customer_id": cust.id, "default_tiers": case.tiers, "note": f"데모: {case.title}"},
        [
            {
                "name": b.name,
                **dict(zip(("length", "width", "height"), map(str, b.size), strict=True)),
            }
            for b in case.boxes
        ],
        dieline={"title": case.title, "note": case.note},
    )
    opt = qs.add_option(db, q)
    qs.update_option(
        db,
        q,
        opt,
        {
            "production_type": "paper",
            "sheet_item_id": paper.id,
            "sheet_length": case.sheet[0],
            "sheet_width": case.sheet[1],
            "print_method": "offset",
            "front_colors": case.colors,
        },
        boxes=[(b.item.id, box.up) for b, box in zip(q.boxes, case.boxes, strict=True)],
    )
    # 포장 (박스당 개수 · 파렛트당 박스 수): 견적을 확정하면 제품에 저장된다
    for ob in opt.boxes:
        qs.set_box_pack(q, ob, {"bundle_qty": 50, "pallet_bundles": 40})
    qs.recalc_quote(db, q)
    return q


def _confirm_dieline(db: Session, q: Quote, case: Case) -> None:
    """목형실: 견적의 조 그대로, 칼사이즈와 판배열 파일을 넣고 확정."""
    ds = dielines.of_quote(db, q.id)
    assert ds is not None
    dl = (dielines.live(ds) or [dielines.add_dieline(db, ds)])[0]
    ups = {b.item.id: box.up for b, box in zip(q.boxes, case.boxes, strict=True)}
    dielines.update_dieline(
        db,
        dl,
        {"ups": ups, "blank_length": str(case.blank[0]), "blank_width": str(case.blank[1])},
    )
    die_files.add(db, dl, "layout", die_files.store(db, io.BytesIO(b"demo"), "판배열.dxf"))
    dielines.confirm_set(db, ds)


def _run(db: Session, cust: Customer, case: Case) -> str:
    q = _quote(db, cust, case)
    if case.stage == "draft":
        return f"견적 {q.code} {case.title}: 작성 중, 칼선 의뢰"
    sales.transition_quote(db, q, "send")
    if case.stage == "sent":
        return f"견적 {q.code} {case.title}: 제출"
    if case.stage == "lost":
        sales.transition_quote(db, q, "lost", "다른 업체 단가가 낮음", lost_kind="price")
        return f"견적 {q.code} {case.title}: 실주 (가격)"
    (opt,) = q.options
    picks: Mapping[int, Mapping[int, int]] = {
        opt.id: {b.item.id: box.qty for b, box in zip(q.boxes, case.boxes, strict=True)}
    }
    qs.confirm(db, q, picks)
    _confirm_dieline(db, q, case)
    due = clock.today() + timedelta(days=21)
    o = oc.order_from_quote(db, q, due_date=due, note=f"데모: {case.title}")
    if case.stage == "order":
        return f"견적 {q.code} 확정 → 발주서 {o.code} 등록"
    sales.confirm_order(db, o)
    if case.stage == "confirmed":
        return f"견적 {q.code} → 발주서 {o.code} 확정 (디자인·목형 의뢰, 원지 초안, 생산 오더)"
    r = release.run(db, order=o)
    if not r.released:
        reasons = "; ".join(
            str(x) for e in r.results for x in (e.get("reasons") or [e.get("state")])
        )
        raise RuntimeError(f"데모 생산 확인이 안 됐어요 ({o.code}): {reasons}")
    return f"견적 {q.code} → 발주서 {o.code} 확정 → 생산 확인 (Job {r.released}개)"


def seed_new_demo(db: Session) -> list[str]:
    names = [n for n, _, _ in CUSTOMERS]
    if db.scalar(select(Customer.id).where(Customer.name.in_(names)).limit(1)) is not None:
        return []
    custs: dict[str, Customer] = {n: _customer(db, n, a, p) for n, a, p in CUSTOMERS}
    log = [f"고객 {c.code} {c.name}" for c in custs.values()]
    for case in CASES:
        log.append(_run(db, custs[case.customer], case))
    db.flush()
    return log
