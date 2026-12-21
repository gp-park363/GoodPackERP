"""포털 외주 (설계서 17.4~17.6): 발주 열람·회신 → 재공 수령 확인 → 작업 실적 → 출고(직송·사내 반입).

싸바리(OP09)처럼 외주 입고가 Split 지점이면 실적 대신 품목별 양품을 확정한다(Split). 그 뒤
개체 Lot은 사내로 보내거나, 완제품이면 고객에게 직납하고 인수 증빙을 올린다(출하 확정).

모든 조회·입력은 PartnerContext의 partner_id로 범위를 강제한다. 다른 외주사 발주는 '없음'(404).
외주사에게는 요청 완료일만 보이고, 고객명은 설정(미결 12)에 따라 가린다.
"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response, StreamingResponse

from app.core import files, setting
from app.core.auth.service import AuthInfo, ForbiddenError
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Asset
from app.domain.material.models import StockLot
from app.domain.mes import assets as consign
from app.domain.mes import permissions as perm
from app.domain.mes import rules
from app.domain.mes import service as mes
from app.domain.mes.models import LotMove, PieceLot
from app.domain.production import planning, tooling
from app.domain.production.models import PrepTask
from app.domain.shipping import service as shipping
from app.domain.shipping.models import Shipment
from app.web.portal.templating import templates
from app.web.shared.auth import PartnerContext, current_auth, partner_context
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter(prefix="/os")


def _need(auth: AuthInfo, code: str) -> None:
    if not auth.can(code):
        raise ForbiddenError()


def _actor(partner: PartnerContext) -> mes.Actor:
    return mes.Actor(partner.user_id, partner_id=partner.partner_id, method="portal")


def _back(os_id: int, msg: str) -> Response:
    return RedirectResponse(f"/os/{os_id}?msg={msg}", status_code=303)


def _dec(v: Any, label: str, *, required: bool = True) -> Decimal:
    s = str(v or "").replace(",", "").strip()
    if not s:
        if required:
            raise BusinessError(f"{label}을(를) 넣어 주세요.")
        return Decimal(0)
    try:
        return Decimal(s)
    except InvalidOperation:
        raise BusinessError(f"{label}은(는) 숫자로 넣어 주세요.") from None


def _date(v: Any) -> date | None:
    s = str(v or "").strip()
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        raise BusinessError("날짜 형식이 맞지 않아요.") from None


def customer_label(db: DB, name: str) -> str:
    """고객명 마스킹 (미결 12): 첫 글자만 남긴다."""
    if not setting.get(db, setting.PORTAL_MASK_CUSTOMER):
        return name
    return (name[:1] + "○" * max(len(name) - 1, 2)) if name else ""


@router.get("")
def os_list(
    request: Request,
    db: DB,
    view: str = "open",
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_VIEW)
    oss = mes.portal_os(db, partner.partner_id, open_only=view != "all")
    return render(
        templates,
        request,
        "os_list.html",
        {
            "page_title": "외주",
            "oss": oss,
            "wos": {o.id: mes.os_wo(db, o) for o in oss},
            "stage": {o.id: mes.os_stage(db, o) for o in oss},
            "view": view,
            "rules": rules,
            "nav": "os",
        },
    )


@router.get("/{os_id}")
def os_detail(
    request: Request,
    os_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_VIEW)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    mes.mark_os_viewed(os)  # 열람 = 수신
    wo = mes.os_wo(db, os)
    job = mes.job_of(db, wo)
    piece = mes.piece_of(db, wo)
    move = mes.open_move(db, job, piece)
    nxt = mes.next_wo(db, wo)
    split = mes.is_split(wo)
    held = mes.held_pieces(db, job, partner.partner_id) if split else []
    stock = mes.held_stock(db, job, partner.partner_id) if split else []
    drafts = shipping.direct_drafts(
        db, partner.partner_id, [p.order_line_id for p in held if p.order_line_id]
    )
    deliver_address, deliver_contact = md.delivery_to(db, job.order.customer)
    return render(
        templates,
        request,
        "os_detail.html",
        {
            "page_title": os.code,
            "os": os,
            "wo": wo,
            "job": job,
            "piece": piece,
            "items": [ji.item for ji in job.items] if piece is None else [piece.item],
            "customer": customer_label(db, job.order.customer.name),
            "stage": mes.os_stage(db, os),
            "move": move if move and move.to_partner_id == partner.partner_id else None,
            "result": mes.result_of(db, wo),
            "default_input": mes.input_qty(db, wo),
            "input_items": mes.input_items(db, wo),
            "work_files": mes.work_files(db, os),
            "file_statuses": mes.OS_FILE_STATUSES,
            "next_to": (
                nxt.partner.name
                if nxt is not None and nxt.is_outsourced and nxt.partner
                else "좋은상자 (사내 반입)"
            ),
            "rules": rules,
            "nav": "os",
            # Split (싸바리 외주 입고): 품목별 예상 개체 수, 보관 중인 개체 Lot·완제품, 직납
            "split": split,
            "split_rows": mes.split_preview(db, job, job.wip_qty or Decimal(0)) if split else [],
            "held": [(p, mes.to_ship_wo(db, p)) for p in held],
            "stock": [(lot, shipping.free_qty(db, lot)) for lot in stock],
            "drafts": drafts,
            # 직납 건은 납품지 주소와 담당자 연락처만 (미결 12)
            "deliver_to": {
                "address": deliver_address,
                "contact": deliver_contact,
            },
            "can_reply": auth.can(perm.PORTAL_OS_REPLY),
            "can_result": auth.can(perm.PORTAL_OS_RESULT),
            "can_ship": auth.can(perm.PORTAL_OS_SHIP),
            # 금형·판 (12/17): 이 공정에 쓰는 것 + 이 Job 것 중 귀사에 있는 것 (반납)
            "assets": _portal_assets(db, os, job, partner.partner_id),
            "prep_unmet": planning.prep_unmet(job, wo),
            "resin_partner": wo.process_code == planning.PRINT and consign.resin_by_partner(job),
        },
    )


def _portal_assets(db: DB, os: Any, job: Any, partner_id: int) -> list[tuple[Any, Any]]:
    rows = consign.os_assets(db, os)
    seen = {a.id for a, _ in rows}
    rows += [
        (a, consign.open_move(db, a)) for a in consign.held(db, partner_id, job) if a.id not in seen
    ]
    # 다른 외주처로 가는 이동은 보이지 않게 (보낸 곳·받는 곳이 귀사인 것만)
    return [
        (a, mv if mv and partner_id in (mv.to_partner_id, mv.from_partner_id) else None)
        for a, mv in rows
    ]


@router.get("/{os_id}/files/{file_id}")
def os_file(
    os_id: int,
    file_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """외주 작업 파일 내려받기 (판배열·디자인 확정). 다운로드 기록에 외주처가 남는다 (G5)."""
    _need(auth, perm.PORTAL_OS_VIEW)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    mes.work_file(db, os, file_id)
    obj, fh = files.open_for_download(db, file_id, purpose=f"외주 작업 파일 {os.code}")
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(obj.original_name)}"},
    )


@router.post("/{os_id}/reply")
def os_reply(
    os_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_REPLY)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    mes.os_reply(
        db,
        os,
        _actor(partner),
        str(data.get("kind") or ""),
        start=_date(data.get("start_plan")),
        finish=_date(data.get("finish_plan")),
        reason=(data.get("reason") or "").strip() or None,
    )
    return _back(os_id, "replied")


@router.post("/assets/moves/{move_id}/receive")
def asset_receive(
    move_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """금형·판 수령 확인 (12/17): 받으면 귀사에 있는 것으로 바뀐다."""
    _need(auth, perm.PORTAL_OS_RESULT)
    mv = consign.get_move(db, move_id)
    if mv.to_partner_id != partner.partner_id:
        raise NotFoundError("출고를 찾을 수 없어요.")
    consign.receive(db, mv, _actor(partner))
    if mv.outsource_order_id:
        return _back(mv.outsource_order_id, "asset_received")
    return RedirectResponse("/?msg=asset_received", status_code=303)


@router.post("/plates/{task_id}/receive")
def plate_receive(
    task_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """판 업체가 바로 보낸 박·수지판 수령 확인 (12/17): 입고 처리, 귀사에 있는 판으로 등록."""
    _need(auth, perm.PORTAL_OS_RESULT)
    task = db.get(PrepTask, task_id)
    if task is None or task.deliver_partner_id != partner.partner_id:
        raise NotFoundError("입고할 판을 찾을 수 없어요.")
    tooling.receive(db, task, partner_id=partner.partner_id)
    return RedirectResponse("/?msg=asset_received", status_code=303)


@router.post("/{os_id}/assets/{asset_id}/return")
def asset_return(
    os_id: int,
    asset_id: int,
    db: DB,
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """금형·판 반납 (귀사 → 좋은상자). 좋은상자가 받으면 수령 확인한다."""
    _need(auth, perm.PORTAL_OS_SHIP)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    asset = db.get(Asset, asset_id)
    if asset is None or asset.holder_partner_id != partner.partner_id:
        raise NotFoundError("금형·판을 찾을 수 없어요.")
    consign.ship(db, asset, _actor(partner), to_partner_id=None, os=None)
    return _back(os.id, "asset_return_sent")


@router.post("/{os_id}/receive/{move_id}")
def os_receive(
    os_id: int,
    move_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    photo: UploadFile | None = File(None),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """사급·재공 수령 확인. 수량이 다르면 사유 필수, 사진은 선택 (17.4)."""
    _need(auth, perm.PORTAL_OS_RESULT)
    mes.get_os(db, os_id, partner_id=partner.partner_id)
    move = db.get(LotMove, move_id)
    if move is None or move.to_partner_id != partner.partner_id:
        raise NotFoundError("출고를 찾을 수 없어요.")
    mes.receive_move(
        db,
        move,
        _actor(partner),
        _dec(data.get("received_qty"), "받은 수량"),
        (data.get("diff_reason") or "").strip() or None,
        _photo(db, photo),
    )
    return _back(os_id, "received_lot")


@router.post("/{os_id}/result")
def os_result(
    os_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    photo: UploadFile | None = File(None),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_RESULT)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    mes.record_result(
        db,
        mes.os_wo(db, os),
        _actor(partner),
        input_qty=_dec(data.get("input_qty"), "투입 수량"),
        good_qty=_dec(data.get("good_qty"), "양품 수량"),
        defect_qty=_dec(data.get("defect_qty"), "불량 수량", required=False),
        defect_reason=data.get("defect_reason") or None,
        note=(data.get("note") or "").strip() or None,
        lot_nos=mes.parse_lot_nos(data.get("lot_nos")),
        photo_file_id=_photo(db, photo),
    )
    return _back(os_id, "result")


def _photo(db: DB, photo: UploadFile | None) -> int | None:
    """현장 사진 (선택): 이미지만 받는다."""
    if photo is None or not photo.filename:
        return None
    if not (photo.content_type or "").startswith("image/"):
        raise BusinessError("사진은 이미지 파일로 올려 주세요.")
    return files.store(db, photo.file, photo.filename, "photo", photo.content_type).id


@router.post("/{os_id}/split")
def os_split(
    os_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """싸바리 등 외주 입고 Split: 품목별 양품·불량 확정 → 개체 Lot (8.1, 17.4)."""
    _need(auth, perm.PORTAL_OS_RESULT)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    job = mes.job_of(db, mes.os_wo(db, os))
    rows = {
        ji.item_id: (
            _dec(data.get(f"good-{ji.item_id}"), f"{ji.item.name} 양품"),
            _dec(data.get(f"defect-{ji.item_id}"), "불량", required=False),
        )
        for ji in job.items
    }
    mes.split(
        db,
        job,
        _actor(partner),
        input_sheets=_dec(data.get("input_sheets"), "투입 시트"),
        done_sheets=_dec(data.get("done_sheets"), "완료 시트"),
        rows=rows,
        diff_reason=(data.get("diff_reason") or "").strip() or None,
    )
    return _back(os_id, "split")


def _held_piece(db: DB, os_id: int, piece_id: int, partner: PartnerContext) -> PieceLot:
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    piece = db.get(PieceLot, piece_id)
    job = mes.job_of(db, mes.os_wo(db, os))
    if piece is None or piece.job_id != job.id or piece.holder_partner_id != partner.partner_id:
        raise NotFoundError("개체 Lot을 찾을 수 없어요.")
    return piece


@router.post("/{os_id}/pieces/{piece_id}/ship")
def os_ship_piece(
    os_id: int,
    piece_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """Split 뒤 개체 Lot 출고 (사내 포장 등 다음 공정으로)."""
    _need(auth, perm.PORTAL_OS_SHIP)
    piece = _held_piece(db, os_id, piece_id, partner)
    wo = mes.to_ship_wo(db, piece)
    if wo is None:
        raise BusinessError("보낼 개체 Lot이 아니에요.")
    mes.ship(
        db,
        wo,
        _actor(partner),
        qty=_dec(data.get("qty"), "보낼 수량") if data.get("qty") else None,
        note=(data.get("note") or "").strip() or None,
    )
    return _back(os_id, "shipped_lot")


@router.post("/{os_id}/lots/{lot_id}/direct")
def os_direct(
    os_id: int,
    lot_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """보관 중인 완제품을 고객에게 직납 출고 (16.1 ③). 인수 증빙을 올리면 출하 확정."""
    _need(auth, perm.PORTAL_OS_SHIP)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    lot = db.get(StockLot, lot_id)
    job = mes.job_of(db, mes.os_wo(db, os))
    if lot is None or lot not in mes.held_stock(db, job, partner.partner_id):
        raise NotFoundError("재고를 찾을 수 없어요.")
    shipping.direct_ship(
        db,
        partner.partner_id,
        lot,
        _dec(data.get("qty"), "납품 수량"),
        note=(data.get("note") or "").strip() or None,
    )
    return _back(os_id, "direct_shipped")


@router.post("/{os_id}/shipments/{shipment_id}/proof")
def os_proof(
    os_id: int,
    shipment_id: int,
    db: DB,
    receiver_name: str | None = Form(None),
    photo: UploadFile | None = File(None),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """고객 직납 인수 증빙: 인수자 성명 또는 사진 → 출하 확정 (17.4, 18장)."""
    _need(auth, perm.PORTAL_OS_SHIP)
    mes.get_os(db, os_id, partner_id=partner.partner_id)
    sh = db.get(Shipment, shipment_id)
    if sh is None or sh.direct_partner_id != partner.partner_id:
        raise NotFoundError("출하를 찾을 수 없어요.")
    obj = None
    if photo is not None and photo.filename:
        if not (photo.content_type or "").startswith("image/"):
            raise BusinessError("인수 사진은 이미지 파일로 올려 주세요.")
        obj = files.store(db, photo.file, photo.filename, "photo", photo.content_type)
    shipping.confirm_direct(
        db,
        sh,
        partner.partner_id,
        partner.user_id,
        receiver_name=receiver_name,
        proof_file_id=obj.id if obj else None,
    )
    return _back(os_id, "delivered")


@router.post("/{os_id}/ship")
def os_ship(
    os_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    partner: PartnerContext = Depends(partner_context),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    _need(auth, perm.PORTAL_OS_SHIP)
    os = mes.get_os(db, os_id, partner_id=partner.partner_id)
    mes.ship(
        db,
        mes.os_wo(db, os),
        _actor(partner),
        qty=_dec(data.get("qty"), "보낼 수량") if data.get("qty") else None,
        note=(data.get("note") or "").strip() or None,
    )
    return _back(os_id, "shipped_lot")
