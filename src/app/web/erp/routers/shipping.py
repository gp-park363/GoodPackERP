"""출하·재고 화면 (설계서 18장, 개발 계획 M6): 출하 대기 → 출하 지시 → 스캔 적재 → 출하 확정.

포장·결속 라벨과 재고 조회(사내·외주처)도 여기서.
"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock, files, setting
from app.core.auth.permissions import DATA_PRICE
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.material.models import StockLot
from app.domain.mes import packing
from app.domain.mes import permissions as mes_perm
from app.domain.mes.models import PieceLot
from app.domain.sales import permissions as sales_perm
from app.domain.sales import prep
from app.domain.sales.models import ChangeCost, SalesOrder
from app.domain.shipping import permissions as perm
from app.domain.shipping import service as shipping
from app.domain.shipping.models import CHARGE_DETAILS, CHARGE_NAMES, Shipment
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter()

STATUS = {"draft": "출하 지시", "confirmed": "출하 확정", "cancelled": "취소"}


def _dec(v: Any) -> Decimal:
    s = str(v or "").replace(",", "").strip()
    try:
        return Decimal(s) if s else Decimal(0)
    except InvalidOperation:
        raise BusinessError("수량은 숫자로 넣어 주세요.") from None


def _date(v: Any) -> date | None:
    s = str(v or "").strip()
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        raise BusinessError("날짜 형식이 맞지 않아요.") from None


@router.get("/shipping")
def ready(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.VIEW)
    rows = shipping.ready_lines(db)
    by_order: dict[int, list[shipping.ReadyLine]] = {}
    for r in rows:
        by_order.setdefault(r.order.id, []).append(r)
    return render(
        templates,
        request,
        "shipping/ready.html",
        {
            "page_title": "출하 대기",
            "groups": list(by_order.values()),
            "addresses": {
                cid: md.customer_addresses(db, cid) for cid in {r.order.customer_id for r in rows}
            },
            # 별도 포장 (12/24 D): 같이 실을 구성품·부속품과 사내 재고
            "separate": {
                item_id: [
                    (c, shipping.in_house_stock(db, c.child_item_id))
                    for c in md.separate_components(db, item_id)
                ]
                for item_id in {r.line.item_id for r in rows}
            },
            "today": clock.today(),
            "can_edit": auth.can(perm.EDIT),
        },
    )


@router.post("/shipping/shipments")
def create(
    db: DB, data: dict[str, Any] = Depends(form_dict), auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.EDIT)
    order = db.get(SalesOrder, int(str(data.get("order_id") or 0)))
    if order is None:
        raise NotFoundError("고객 발주를 찾을 수 없어요.")
    qtys = {
        int(k.removeprefix("qty-")): _dec(v)
        for k, v in data.items()
        if k.startswith("qty-") and k.removeprefix("qty-").isdigit()
    }
    # 고객 납품 주소에서 고른 곳 (12/21). 안 고르면 첫 주소
    ship_to = None
    if data.get("address_id"):
        addrs = md.customer_addresses(db, order.customer_id)
        ship_to = next((a.address for a in addrs if str(a.id) == data["address_id"]), None)
        if ship_to is None:
            raise NotFoundError("납품 주소를 찾을 수 없어요.")
    sh = shipping.create_shipment(
        db,
        order,
        qtys,
        ship_date=_date(data.get("ship_date")),
        ship_to=ship_to,
        vehicle=(data.get("vehicle") or "").strip() or None,
        note=(data.get("note") or "").strip() or None,
    )
    return flash_redirect(f"/shipping/shipments/{sh.id}", "ship_created")


@router.get("/shipping/shipments")
def shipments(
    request: Request,
    db: DB,
    view: str = "open",
    status: str = "",
    flag: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """status: 그 상태만. flag=proof: 인수 사진 없는 확정 출하 (화면 v2 지표)."""
    require_perm(auth, perm.VIEW)
    stmt = select(Shipment)
    if flag == "proof":
        stmt = stmt.where(Shipment.status == "confirmed", Shipment.proof_file_id.is_(None))
    elif status in STATUS:
        stmt = stmt.where(Shipment.status == status)
    elif view != "all":
        stmt = stmt.where(Shipment.status == "draft")
    rows = list(db.scalars(stmt.order_by(Shipment.id.desc()).limit(300)).unique())
    return render(
        templates,
        request,
        "shipping/list.html",
        {
            "page_title": "출하",
            "rows": rows,
            "orders": {
                o.id: o
                for o in db.scalars(
                    select(SalesOrder).where(SalesOrder.id.in_({r.order_id for r in rows}))
                ).unique()
            },
            "view": view,
            "STATUS": STATUS,
            "can_price": auth.can(DATA_PRICE),
        },
    )


def _shipment(db: Session, shipment_id: int) -> Shipment:
    return shipping.get(db, shipment_id)


@router.get("/shipping/shipments/{shipment_id}")
def detail(
    request: Request, shipment_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    # 거래명세표 항목은 영업 일이라 출하 조회 없이도 상세는 연다 (12/18 역할 체계)
    require_perm(auth, perm.VIEW, sales_perm.INVOICE_EDIT)
    sh = _shipment(db, shipment_id)
    picks = [p for sl in sh.lines for p in sl.picks]
    return render(
        templates,
        request,
        "shipping/detail.html",
        {
            "page_title": sh.code,
            "sh": sh,
            "order": db.get(SalesOrder, sh.order_id),
            "delivery": next(
                (a for a in md.customer_addresses(db, sh.customer_id) if a.address == sh.ship_to),
                None,
            ),
            "loaded": sum(1 for p in picks if p.loaded_at),
            "total_picks": len(picks),
            "STATUS": STATUS,
            "can_edit": auth.can(perm.EDIT),
            "can_price": auth.can(DATA_PRICE),
            "can_bill": auth.can(sales_perm.INVOICE_EDIT) and sh.status == "draft",
            "unbilled": shipping.unbilled_costs(db, sh.order_id) if sh.status == "draft" else [],
            # 별도 청구 준비비 → 개발비 (12/24): 출하 지시 때 저절로, 뺐으면 여기서 다시
            "unbilled_prep": shipping.unbilled_prep(db, sh.order_id)
            if sh.status == "draft"
            else [],
            "prep_label": prep.labels(db),
            "charge_names": CHARGE_NAMES,
            "charge_details": CHARGE_DETAILS,
            # 파렛트 (12/23): 줄마다 실리는 파렛트, 확정 뒤 회수 대상
            "line_pallets": packing.shipment_pallets(db, sh),
            # 별도 포장 구성품·부속품: 완제품과 같이 싣고 출하 확정 때 재고 차감
            "separate_parts": shipping.separate_parts(db, sh),
            "returns": packing.return_rows(db, sh) if sh.status == "confirmed" else [],
            "can_return": auth.can(mes_perm.PALLET_EDIT) or auth.can(perm.EDIT),
            "today": clock.today(),
        },
    )


@router.post("/shipping/shipments/{shipment_id}/pallet-return")
def pallet_return(
    shipment_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """출하로 나간 회수 대상 파렛트(KCC 등)를 돌려받아 재고로 입고 (12/23)."""
    require_perm(auth, mes_perm.PALLET_EDIT, perm.EDIT)
    sh = _shipment(db, shipment_id)
    try:
        tid = int(str(data.get("pallet_type_id") or 0))
        qty = int(str(data.get("qty") or "").replace(",", "").strip())
    except ValueError:
        raise BusinessError("파렛트와 수량을 숫자로 넣어 주세요.") from None
    packing.add_return(
        db, sh, tid, qty, on=_date(data.get("moved_on")), note=str(data.get("note") or "")
    )
    return flash_redirect(f"/shipping/shipments/{shipment_id}", "pallet_returned")


@router.post("/shipping/shipments/{shipment_id}/free")
def set_free(
    shipment_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """거래명세표 납품수량·무상 나누기 (영업, 변경 검토 3.8)."""
    require_perm(auth, sales_perm.INVOICE_EDIT)
    sh = _shipment(db, shipment_id)
    shipping.set_free(db, sh, int(str(data.get("line_id") or 0)), _dec(data.get("free_qty")))
    return flash_redirect(f"/shipping/shipments/{shipment_id}", "saved")


@router.post("/shipping/shipments/{shipment_id}/qty")
def set_qty(
    shipment_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """실제 출하 수량 고치기 (12/23): 거래명세서 납품수량·무상이 이 수량 기준으로 다시 나뉨."""
    require_perm(auth, perm.EDIT)
    sh = _shipment(db, shipment_id)
    shipping.set_qty(db, sh, int(str(data.get("line_id") or 0)), _dec(data.get("qty")))
    return flash_redirect(f"/shipping/shipments/{shipment_id}", "saved")


@router.post("/shipping/shipments/{shipment_id}/charges")
def add_charge(
    shipment_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """품목 없는 줄: 개발비 등, 또는 고객 청구 변경 비용 (change_cost_id)."""
    require_perm(auth, sales_perm.INVOICE_EDIT)
    sh = _shipment(db, shipment_id)
    cost = None
    if data.get("change_cost_id"):
        cost = db.get(ChangeCost, int(str(data["change_cost_id"])))
        if cost is None:
            raise NotFoundError("변경 비용을 찾을 수 없어요.")
    due = None
    if data.get("order_line_id") and data.get("prep_kind"):
        line_id, kind = int(str(data["order_line_id"])), str(data["prep_kind"])
        due = next(
            (
                x
                for x in shipping.unbilled_prep(db, sh.order_id)
                if x.line.id == line_id and x.kind == kind
            ),
            None,
        )
        if due is None:
            raise NotFoundError("청구할 준비비를 찾을 수 없어요. 화면을 새로 고쳐 주세요.")
    raw = str(data.get("amount") or "").replace(",", "").strip()
    try:
        amount = Decimal(raw) if raw else Decimal(0)
    except InvalidOperation:
        raise BusinessError("금액은 숫자로 넣어 주세요.") from None
    shipping.add_charge(
        db,
        sh,
        str(data.get("description") or ""),
        amount,
        detail=str(data.get("detail") or ""),
        change_cost=cost,
        prep_due=due,
    )
    return flash_redirect(f"/shipping/shipments/{shipment_id}", "saved")


@router.post("/shipping/shipments/{shipment_id}/charges/{charge_id}/delete")
def remove_charge(
    shipment_id: int, charge_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, sales_perm.INVOICE_EDIT)
    shipping.remove_charge(db, _shipment(db, shipment_id), charge_id)
    return flash_redirect(f"/shipping/shipments/{shipment_id}", "saved")


@router.post("/shipping/shipments/{shipment_id}/load")
def load(
    shipment_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """스캔 적재: Lot 번호 하나, 또는 all=1이면 전부 (스캐너 없을 때)."""
    require_perm(auth, perm.EDIT)
    sh = _shipment(db, shipment_id)
    lot_no = None if data.get("all") else str(data.get("lot_no") or "").strip()
    if lot_no == "":
        raise BusinessError("Lot 번호를 스캔해 주세요.")
    shipping.load(db, sh, lot_no)
    return flash_redirect(f"/shipping/shipments/{shipment_id}", "loaded")


@router.post("/shipping/shipments/{shipment_id}/confirm")
def confirm(
    shipment_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.EDIT)
    sh = _shipment(db, shipment_id)
    if sh.direct_partner_id:  # 외주처 직납: 인수 증빙을 전화로 받아 대리 입력
        short = shipping.confirm_direct(
            db, sh, None, auth.user_id, receiver_name=str(data.get("receiver_name") or "")
        )
    else:
        short = shipping.confirm(db, sh, auth.user_id)
    msg = "ship_confirmed_short" if short else "ship_confirmed"
    return flash_redirect(f"/shipping/shipments/{shipment_id}", msg)


@router.get("/shipping/shipments/{shipment_id}/proof")
def proof(shipment_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """직납 인수 사진 (외주사가 포털에서 올린 것)."""
    require_perm(auth, perm.VIEW)
    sh = _shipment(db, shipment_id)
    if sh.proof_file_id is None:
        raise NotFoundError("인수 사진이 없어요.")
    obj, fh = files.open_for_download(db, sh.proof_file_id, purpose=f"직납 인수 {sh.code}")
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(obj.original_name)}"},
    )


@router.post("/shipping/shipments/{shipment_id}/cancel")
def cancel(shipment_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.EDIT)
    shipping.cancel(db, _shipment(db, shipment_id))
    return flash_redirect(f"/shipping/shipments/{shipment_id}", "cancelled")


@router.get("/shipping/shipments/{shipment_id}/invoice")
def invoice(
    request: Request, shipment_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """거래명세서 (출하 확정 때 발행, 브라우저 인쇄)."""
    require_perm(auth, perm.VIEW)
    sh = _shipment(db, shipment_id)
    if sh.status != "confirmed":
        raise BusinessError("거래명세서는 출하 확정 뒤에 발행해요.")
    supply = sh.supply
    rate, vat = md.vat_of(sh.customer, supply)  # 고객 세금형태 (12/14)
    return templates.TemplateResponse(
        request,
        "shipping/invoice.html",
        {
            "sh": sh,
            "order": db.get(SalesOrder, sh.order_id),
            "supply": supply,
            "vat": vat,
            "vat_rate": rate,
            "tax_label": md_rules.TAX_TYPE[sh.customer.tax_type],
            "total": supply + vat,
            "company": setting.company(db),
            # 비고: 파렛트 종류·수 (12/23)
            "line_pallets": packing.shipment_pallets(db, sh),
        },
    )


@router.get("/shipping/lots/{lot_id}/label")
def label(
    request: Request, lot_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """포장 라벨: Lot 번호(Code128 바코드)·품목·수량(EA·박스)."""
    require_perm(auth, perm.VIEW)
    lot = db.get(StockLot, lot_id)
    if lot is None:
        raise NotFoundError("Lot을 찾을 수 없어요.")
    piece = db.scalar(select(PieceLot).where(PieceLot.code == lot.lot_no))
    bundle = lot.item.bundle_qty or 0
    return templates.TemplateResponse(
        request,
        "shipping/label.html",
        {
            "lot": lot,
            "piece": piece,
            "customer": lot.item.customer.name if lot.item.customer else "",
            "bundle": bundle,
            "bundles": int(lot.qty // bundle) if bundle else None,
            "rest": int(lot.qty % bundle) if bundle else None,
            "today": clock.today(),
        },
    )


@router.get("/inventory")
def inventory(
    request: Request,
    db: DB,
    category: str | None = None,
    q: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """재고 조회: 사내 Lot 재고(품목별) + 재공(사내·외주처, 이동 중)."""
    require_perm(auth, perm.VIEW)
    return render(
        templates,
        request,
        "shipping/inventory.html",
        {
            "page_title": "재고 조회",
            "rows": shipping.stock(db, category or None, q),
            "wip": shipping.wip(db),
            "category": category or "",
            "q": q or "",
            "categories": md_rules.CATEGORIES,
            "can_price": auth.can(DATA_PRICE),
        },
    )
