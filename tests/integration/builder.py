"""통합 시나리오용 데이터 빌더: 데모 기준정보(고객 00105·협력사·원지·원단) 위에 제품을 만든다.

시나리오마다 다른 제품(무지 골판지, 플렉소, 이종 혼재, 구매 속지 …)이 필요해서
품목(생산 타입·기준 원지) → 구성품 → 라우팅 → 합판 구성 → 디자인 컨펌 → 수주 확정을
한 번에 만든다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock, numbering
from app.core.auth.service import create_user
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import confirm_specs, seed_demo
from app.domain.masterdata.models import (
    Customer,
    Equipment,
    Item,
    Layout,
    Partner,
    ProcessDetail,
)
from app.domain.production.models import Job
from app.domain.production.plan_demo import PRINTERS
from app.domain.sales import release
from app.domain.sales import service as sales
from app.domain.sales.models import SalesOrder

D = Decimal
Step = tuple[str, str | None, str | None]  # (공정, 세부 공정 코드, 외주처 코드)

OFFSET_STEPS: list[Step] = [
    ("OP00", None, None),
    ("OP01", None, None),
    ("OP05", None, None),
    ("OP06", None, None),
    ("OP07", None, None),
    ("OP08", None, None),
]


@dataclass
class World:
    db: Session
    cust: Customer
    partners: dict[str, Partner]
    paper: Item  # 마닐라 350g (원지)
    board: Item  # E골 편면 (합지 원단)

    def partner(self, code: str) -> Partner:
        return self.partners[code]


SHEET = (788, 1091)  # 시나리오 시트 규격 (장, 폭)
LINER = SHEET  # 합지 원단 규격


def world(db: Session) -> World:
    seed_demo(db)
    for code, name, colors, sph in PRINTERS:  # 인쇄기 PR000001·2 (계획 데모의 나머지는 안 넣는다)
        db.add(
            Equipment(
                kind="PR",
                code=code, name=name, process_code="OP01", max_sheet_length=800,
                max_sheet_width=1100, max_colors=colors, sheets_per_hour=sph,
            )
        )  # fmt: skip
    numbering.ensure_at_least(db, "equipment", len(PRINTERS), kind="PR")
    db.flush()
    cust = db.scalar(select(Customer).where(Customer.code == "00105"))
    paper = db.scalar(select(Item).where(Item.category == "P").order_by(Item.id))
    board = db.scalar(select(Item).where(Item.category == "S").order_by(Item.id))
    assert cust and paper and board
    partners = {p.code: p for p in db.scalars(select(Partner))}
    # 권한자에게 가는 알림(입고 검사·직납 출하 등)의 받는 사람. 빈 DB(CI)에서도 알림이 쌓이게.
    create_user(db, "it-staff", "통합 테스트 담당", "test-password-1", roles=("sysadmin",))
    return World(db, cust, partners, paper, board)


def _detail(db: Session, process: str, code: str) -> int:
    pid = db.scalar(
        select(ProcessDetail.id).where(
            ProcessDetail.process_code == process, ProcessDetail.code == code
        )
    )
    assert pid is not None
    return pid


def sheet(w: World, category: str, name: str, price: int, **values: Any) -> Item:
    """시트 자재(원지 P / 원단 S) + 공급사 V0004 단가."""
    base: dict[str, Any] = {"name": name}
    if category == "P":
        base |= {"paper_type": "MNL", "gsm": 350}
    else:
        base |= {"flute": "BF", "mix": "K01"}
    it = md.create_item(w.db, category, base | values, allow_duplicate=True)
    w.db.add(md.sheet_price_for(it, w.partner("V0004").id, SHEET, D(price)))
    w.db.flush()
    return it


def product(
    w: World,
    name: str,
    *,
    category: str = "F",
    steps: list[Step],
    sheet_item: Item,
    liner: Item | None = None,
    print_method: str = "offset",  # offset / flexo / none(무지)
    colors: int = 4,
    blank: tuple[int, int] = (500, 600),
    sabari: bool = False,
    procurement: str | None = None,
    sellable: bool = False,
) -> Item:
    values: dict[str, Any] = {
        "customer_id": w.cust.id,
        "name": name,
        "blank_length": blank[0],
        "blank_width": blank[1],
        "base_sheet_item_id": sheet_item.id,
        "sheet_length": SHEET[0],
        "sheet_width": SHEET[1],
    }
    values["print_method"] = print_method
    if print_method != "none":
        values["front_colors"] = colors
    if liner is not None:
        values["base_liner_item_id"] = liner.id
        values["liner_length"], values["liner_width"] = LINER
    values["production_type"] = (
        "paper_board" if liner is not None else "board" if sheet_item.category == "S" else "paper"
    )
    if category == "F":
        values |= {
            "sabari": sabari,
            "length": 150,
            "width": 100,
            "height": 120,
            "bundle_qty": 50,
            "pallet_bundles": 40,
        }
    else:
        values |= {"procurement": procurement or "make", "sellable": sellable}
    it = md.create_item(w.db, category, values, allow_duplicate=True)
    w.db.flush()
    if steps:
        md.clear_routing(w.db, it)  # 기본 라우팅 대신 시나리오 라우팅
    for i, (proc, detail, partner) in enumerate(steps, start=1):
        md.add_routing_line(
            w.db,
            it,
            {
                "seq": i * 10,
                "process_code": proc,
                "process_detail_id": _detail(w.db, proc, detail) if detail else None,
                "is_outsourced": partner is not None,
                "partner_id": w.partner(partner).id if partner else None,
            },
        )
    md.refresh_completeness(w.db, it)
    return it


def component(w: World, parent: Item, child: Item, qty: str, process: str) -> None:
    md.add_component(
        w.db,
        parent,
        {"child_item_id": child.id, "qty": D(qty), "input_process_code": process},
    )


def confirm(w: World, *items: Item) -> None:
    for it in items:
        md.refresh_completeness(w.db, it)
        if it.status == "draft":
            assert not it.is_incomplete, f"{it.code} 필수 칸 누락: {it.missing_fields}"
            md.confirm_item(w.db, it)


def layout(
    w: World,
    items: list[tuple[Item, int]],
    *,
    sheet_item: Item,
    liner: Item | None = None,
    layout_type: str | None = None,
    name: str = "시나리오 합판",
) -> Layout:
    lay = md.create_layout(
        w.db,
        {
            "customer_id": w.cust.id,
            "name": name,
            "layout_type": layout_type or ("single" if len(items) == 1 else "mixed"),
            "sheet_item_id": sheet_item.id,
            "liner_item_id": liner.id if liner else None,
            "sheet_length": SHEET[0],
            "sheet_width": SHEET[1],
            "liner_length": LINER[0] if liner else None,
            "liner_width": LINER[1] if liner else None,
        },
    )
    for it, up in items:
        md.add_layout_line(w.db, lay, it.id, up)
        if it.base_layout_id is None:
            it.base_layout_id = lay.id
    md.confirm_layout(w.db, lay)
    return lay


def design(w: World, item: Item) -> None:
    """인쇄 품목 디자인을 컨펌까지."""
    d = sales.create_design(w.db, {"item_id": item.id, "due_date": clock.today()})
    sales.send_proof(w.db, d)
    sales.reply_proof(w.db, d, "confirmed", replied_by="담당")


def order(
    w: World,
    lines: list[tuple[Item, int, int]],
    *,
    layout_of: dict[int, Layout] | None = None,
    confirm_now: bool = True,
) -> SalesOrder:
    o = sales.create_order(
        w.db, {"customer_id": w.cust.id, "due_date": clock.today() + timedelta(days=20)}
    )
    # 시나리오 제품은 디자인부가 인쇄 사양·칼사이즈를 확정해 둔 제품 (생산 확정 조건, 12/18)
    confirm_specs(w.db, [it for it, _, _ in lines])
    for it, qty, price in lines:
        values: dict[str, Any] = {"item_id": it.id, "qty": D(qty), "unit_price": D(price)}
        if layout_of and it.id in layout_of:
            values["layout_id"] = layout_of[it.id].id
        sales.add_order_line(w.db, o, values)
    if confirm_now:
        release.confirm_and_release(w.db, o)  # 1차 확정 → 납기 → 생산 확정
    return o


def jobs_of(w: World, o: SalesOrder) -> list[Job]:
    return list(w.db.scalars(select(Job).where(Job.order_id == o.id).order_by(Job.id)))
