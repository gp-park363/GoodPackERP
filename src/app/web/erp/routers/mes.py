"""MES 화면 (설계서 8·15·16, 개발 계획 M5): 태블릿 실적·Split·사내 반입·재공 현황·외주 발주.

태블릿은 작업지시서 바코드를 스캔(= 번호 입력)해서 들어간다. 큰 글씨·큰 버튼.
"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, files
from app.core.auth.models import AppUser
from app.core.auth.permissions import DATA_PRICE
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Equipment, Partner
from app.domain.material import rules as mat_rules
from app.domain.mes import assets as consign
from app.domain.mes import packing, rules
from app.domain.mes import permissions as perm
from app.domain.mes import service as mes
from app.domain.mes.models import LotMove, OutsourceOrder, PieceLot
from app.domain.production import changes, planning, pricing, tooling
from app.domain.production import permissions as prod_perm
from app.domain.production import rules as prod_rules
from app.domain.production.models import Job, WorkOrder
from app.domain.sales.notes import NoteBook, piece_line
from app.web.erp.routers.masters import flash_redirect, require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB, form_dict
from app.web.shared.templating import render

router = APIRouter()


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


def _int(v: Any, label: str, *, default: int | None = None) -> int | None:
    s = str(v or "").replace(",", "").strip()
    if not s:
        return default
    try:
        return int(Decimal(s))
    except InvalidOperation, ValueError:
        raise BusinessError(f"{label}은(는) 숫자로 넣어 주세요.") from None


PALLET_KEYS = ("pallet", "box_qty", "boxes", "loose", "count", "length", "width", "height")


def pallet_rows(data: dict[str, Any]) -> list[packing.PalletRow]:
    """포장 화면의 파렛트 줄: p-{n}-pallet, p-{n}-box_qty … (비운 줄은 건너뜀)."""
    nums = sorted(
        {int(k.split("-")[1]) for k in data if k.startswith("p-") and k.split("-")[1].isdigit()}
    )
    rows = []
    for n in nums:
        v = {k: data.get(f"p-{n}-{k}") for k in PALLET_KEYS}
        if not any(str(x or "").strip() for k, x in v.items() if k not in ("count", "box_qty")):
            continue
        rows.append(
            packing.PalletRow(
                pallet_type_id=_int(v["pallet"], "파렛트"),
                box_qty=_int(v["box_qty"], "박스 입수", default=0) or 0,
                boxes=_int(v["boxes"], "박스 수", default=0) or 0,
                loose=_int(v["loose"], "낱개", default=0) or 0,
                count=_int(v["count"], "파렛트 수", default=1) or 0,
                length=_int(v["length"], "장"),
                width=_int(v["width"], "폭"),
                height=_int(v["height"], "고"),
            )
        )
    return rows


def _wo(db: Session, wo_id: int) -> WorkOrder:
    wo = db.get(WorkOrder, wo_id)
    if wo is None:
        raise NotFoundError("작업지시를 찾을 수 없어요.")
    return wo


def _actor(auth: AuthInfo, data: dict[str, Any] | None = None) -> mes.Actor:
    """사내 입력. 외주 공정을 우리가 넣으면 대리 입력 (17.1)."""
    proxy = bool(data and data.get("proxy"))
    method = str((data or {}).get("method") or "phone") if proxy else "portal"
    return mes.Actor(auth.user_id, method=method, is_proxy=proxy)


def ready_work(db: Session) -> list[WorkOrder]:
    """지금 사내에서 할 수 있는 작업: 대기 + 앞 공정 완료 + 재공 사내 (태블릿 첫 화면)."""
    out = []
    for wo in db.scalars(
        select(WorkOrder)
        .join(Job)
        .where(
            WorkOrder.status.in_(("waiting", "working")),
            WorkOrder.is_outsourced.is_(False),
            Job.status.notin_(("hold", "closed")),
        )
        .order_by(Job.due_date.nulls_last(), WorkOrder.code)
    ).unique():
        chain = mes.chain(db, wo)
        if any(w.routing_seq < wo.routing_seq and w.status != "done" for w in chain):
            continue
        if wo.process_code != planning.PLATE and mes.holder(db, wo) is not None:
            continue
        if wo.piece_lot_id is None and wo.process_code == planning.PLATE:
            continue  # 출력은 출력 작업 목록에서
        out.append(wo)
    return out


# ================================================================ 태블릿 실적


@router.get("/mes")
def mes_home(
    request: Request,
    db: DB,
    code: str | None = None,
    view: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """실적 첫 화면. 담당 공정이 있는 사용자는 그 공정부터, view=all이면 전체 (12/21)."""
    require_perm(auth, prod_perm.FLOOR_VIEW)
    if code:
        wo = mes.wo_by_code(db, code)
        if mes.is_split(wo):
            return RedirectResponse(f"/mes/split/{wo.job_id}", status_code=303)
        return RedirectResponse(f"/mes/wo/{wo.id}", status_code=303)
    user = db.get(AppUser, auth.user_id)
    procs = planning.user_processes(user.process_codes if user else None)
    ready = ready_work(db)
    mine = [w for w in ready if w.process_code in procs]
    show_all = view == "all" or not procs
    return render(
        templates,
        request,
        "mes/home.html",
        {
            "page_title": "공정 실적",
            "ready": ready if show_all else mine,
            "show_all": show_all,
            "has_mine": bool(procs),
            "counts": (len(mine), len(ready)),
            "job_of": lambda w: mes.job_of(db, w),
            "rules": rules,
            "is_split": mes.is_split,
            "waits": lambda w: planning.waits(db, w),  # 「목형 대기」 … (12/31)
            "holder": lambda w: mes.holder(db, w),
            "to_pack": packing.pending(db),
        },
    )


def _wo_page(
    request: Request, db: Session, wo: WorkOrder, auth: AuthInfo, status_code: int = 200
) -> Response:
    job = mes.job_of(db, wo)
    flow = mes.chain(db, wo)
    results = {w.id: mes.totals(db, w) for w in flow}  # 나눠 넣은 실적 합계 (12/23)
    entries = mes.results_of(db, wo)
    done = mes.totals_of(entries)
    piece = mes.piece_of(db, wo)
    # 포장 정보 (12/23 수정): 사내 마지막 공정 실적에서
    is_pack = packing.needs_pack(db, wo) and wo.status in ("waiting", "working")
    pallets = packing.pallets_of(db, wo.id)
    expected = mes.input_qty(db, wo)
    left = max(expected - done.input_qty, Decimal(0)) if done else expected
    carry = done.carry if done else Decimal(0)  # 투입하고 아직 처리 안 한 수량 (이어서)
    return render(
        templates,
        request,
        "mes/wo.html",
        {
            "page_title": wo.code,
            "wo": wo,
            "job": job,
            "piece": piece,
            # 공정 비고 (12/26): 판 기본 → 판 이 공정 → 제품 기본 → 제품 이 공정 (발주서 비고)
            "plan_notes": NoteBook(db, [job]).for_wo(job, wo.process_code, piece_line(job, piece)),
            "flow": flow,
            "results": results,
            "entries": entries,
            "done": done,
            "last": entries[-1] if entries else None,
            "expected": expected,
            "default_input": left,
            "carry": carry,
            "default_good": left + carry,
            # 포장 화면 목표 = 이 공정 전체 수량 − 앞서 넣은 불량 (파렛트는 전체 양품을 담는다)
            "pack_target": expected - (done.defect_qty if done else Decimal(0)),
            "can_split_entry": mes.can_split_entry(wo),
            "startable": mes.startable_qty(db, wo),
            # 포장하는 공정이면 별도 포장 구성품·부속품을 알려 준다 (공정에 넣지 않음)
            "separate": md.separate_components(db, piece.item_id) if piece and is_pack else [],
            "input_items": mes.input_items(db, wo),
            "unmet": planning.start_conditions(db, wo) if wo.piece_lot_id is None else [],
            "die_info": tooling.die_info(db, job)
            if wo.process_code == tooling.DIE_PROCESS
            else None,
            "plate_gap": md.plate_price(db, wo.detail.code.lower()).gap
            if wo.process_code == planning.PLATE and wo.detail and not wo.is_outsourced
            else None,
            "holder_id": mes.holder(db, wo),
            "os": mes.os_of(db, wo),
            "equipments": list(
                db.scalars(
                    select(Equipment)
                    .where(
                        Equipment.process_code == wo.process_code,
                        Equipment.is_active.is_(True),
                    )
                    .order_by(Equipment.code)
                )
            ),
            "rules": rules,
            "prod_rules": prod_rules,
            "mat_rules": mat_rules,
            "can_edit": auth.can(perm.RESULT_EDIT),
            "can_proxy": auth.can(perm.OS_EDIT),
            "is_split": mes.is_split,
            # 포장 (12/23)
            "is_pack": is_pack,
            "pallet_types": packing.types(db) if is_pack else [],
            "pallet_stock": packing.stock(db) if is_pack else {},
            "pack_defaults": packing.defaults(piece.item)
            if is_pack and piece
            else (None, None, None),
            "pallets": pallets,
        },
        status_code=status_code,
    )


@router.get("/mes/wo/{wo_id}")
def wo_page(
    request: Request, wo_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, prod_perm.FLOOR_VIEW, prod_perm.JOB_VIEW)
    wo = _wo(db, wo_id)
    if mes.is_split(wo):  # 탈지·싸바리 = Split 화면 (작업계획·작업지시 목록에서 와도, 12/23)
        return RedirectResponse(f"/mes/split/{wo.job_id}", status_code=303)
    return _wo_page(request, db, wo, auth)


@router.post("/mes/wo/{wo_id}")
def wo_result(
    wo_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    wo = _wo(db, wo_id)
    require_perm(auth, perm.OS_EDIT if wo.is_outsourced else perm.RESULT_EDIT)
    eq = str(data.get("equipment_id") or "")
    part = data.get("part") == "1"  # 중간 실적 (12/23): 교대·일자별로 나눠 넣기
    if packing.needs_pack(db, wo) and not part:  # 마지막 공정 마감 = 실적 + 포장 정보 (12/23)
        _, warnings = packing.record_packing(
            db,
            wo,
            _actor(auth, data),
            pallet_rows(data),
            defect_qty=_dec(data.get("defect_qty"), "불량 수량", required=False),
            defect_reason=data.get("defect_reason") or None,
            equipment_id=int(eq) if eq.isdigit() else None,
            note=(data.get("note") or "").strip() or None,
            lot_nos=mes.parse_lot_nos(data.get("lot_nos")),
        )
        return flash_redirect(f"/mes/wo/{wo.id}", "packed_warn" if warnings else "packed")
    _, warnings = mes.record_result(
        db,
        wo,
        _actor(auth, data),
        input_qty=_dec(data.get("input_qty"), "투입 수량"),
        good_qty=_dec(data.get("good_qty"), "양품 수량"),
        defect_qty=_dec(data.get("defect_qty"), "불량 수량", required=False),
        defect_reason=data.get("defect_reason") or None,
        equipment_id=int(eq) if eq.isdigit() else None,
        note=(data.get("note") or "").strip() or None,
        lot_nos=mes.parse_lot_nos(data.get("lot_nos")),
        close=not part,
    )
    if part:
        return flash_redirect(f"/mes/wo/{wo.id}", "result_part_warn" if warnings else "result_part")
    nxt = mes.next_wo(db, wo)
    msg = "result_warn" if warnings else "result"
    if nxt is not None and not nxt.is_outsourced and mes.holder(db, nxt) is None:
        if mes.is_split(nxt):
            return flash_redirect(f"/mes/split/{wo.job_id}", msg)
        return flash_redirect(f"/mes/wo/{nxt.id}", msg)
    return flash_redirect("/mes", msg)


@router.post("/mes/wo/{wo_id}/close")
def wo_close(wo_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """넣은 중간 실적만으로 마감 (12/23): 더 넣을 수량 없이 다음 공정으로."""
    require_perm(auth, perm.RESULT_EDIT)
    wo = _wo(db, wo_id)
    if packing.needs_pack(db, wo):
        raise BusinessError("마지막 공정은 포장 정보와 함께 마감해요.")
    _, warnings = mes.record_result(db, wo, _actor(auth), input_qty=Decimal(0), good_qty=Decimal(0))
    msg = "result_warn" if warnings else "result"
    nxt = mes.next_wo(db, wo)
    if nxt is not None and not nxt.is_outsourced and mes.holder(db, nxt) is None:
        if mes.is_split(nxt):
            return flash_redirect(f"/mes/split/{wo.job_id}", msg)
        return flash_redirect(f"/mes/wo/{nxt.id}", msg)
    return flash_redirect("/mes", msg)


@router.post("/mes/wo/{wo_id}/undo")
def wo_undo(wo_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """마감 전 마지막 중간 실적 취소 (12/23)."""
    require_perm(auth, perm.RESULT_EDIT)
    mes.undo_part(db, _wo(db, wo_id), _actor(auth))
    return flash_redirect(f"/mes/wo/{wo_id}", "result_undone")


# ================================================================ Split


@router.get("/mes/split/{job_id}")
def split_page(
    request: Request,
    job_id: int,
    db: DB,
    done: str | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, prod_perm.FLOOR_VIEW, prod_perm.JOB_VIEW)
    job = db.get(Job, job_id)
    if job is None:
        raise NotFoundError("Job을 찾을 수 없어요.")
    wip = job.wip_qty or Decimal(0)
    done_sheets = _dec(done, "완료 시트", required=False) if done else wip
    pieces = list(db.scalars(select(PieceLot).where(PieceLot.job_id == job.id)))
    swo = mes.split_wo(job)
    outsourced = swo is not None and swo.is_outsourced
    return render(
        templates,
        request,
        "mes/split.html",
        {
            "page_title": f"Split {job.code}",
            "job": job,
            "wip": wip,
            "done_sheets": done_sheets,
            "rows": mes.split_preview(db, job, done_sheets),
            "pieces": pieces,
            "split_wo": swo,
            # 탈지가 마지막 공정인 품목: Split 뒤 품목별 포장 정보 (12/23)
            "to_pack": packing.pending(db, job.id),
            "piece_pallets": {p.id: packing.piece_pallets(db, p.id) for p in pieces},
            "pallet_types": packing.types(db),
            "pallet_stock": packing.stock(db),
            "pack_defaults": packing.defaults,
            "can_pack": auth.can(perm.RESULT_EDIT),
            # 외주처 Split(싸바리)은 외주사가 포털에서. 사내는 외주 담당의 대리 입력만
            "can_edit": auth.can(perm.OS_EDIT if outsourced else perm.RESULT_EDIT),
            "outsourced": outsourced,
            "rules": rules,
        },
        block="rows" if request.headers.get("HX-Target") == "split-rows" else "content",
    )


@router.post("/mes/split/{job_id}")
def split(
    job_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    job = db.get(Job, job_id)
    if job is None:
        raise NotFoundError("Job을 찾을 수 없어요.")
    swo = mes.split_wo(job)
    require_perm(auth, perm.OS_EDIT if swo is not None and swo.is_outsourced else perm.RESULT_EDIT)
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
        _actor(auth, data),
        input_sheets=_dec(data.get("input_sheets"), "투입 시트"),
        done_sheets=_dec(data.get("done_sheets"), "완료 시트"),
        rows=rows,
        diff_reason=(data.get("diff_reason") or "").strip() or None,
    )
    return flash_redirect(f"/mes/split/{job_id}", "split")


@router.post("/mes/split/{job_id}/pack/{piece_id}")
def split_pack(
    job_id: int,
    piece_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """탈지가 마지막 공정인 품목의 포장 정보 (12/23)."""
    require_perm(auth, perm.RESULT_EDIT)
    piece = db.get(PieceLot, piece_id)
    if piece is None or piece.job_id != job_id:
        raise NotFoundError("개체 Lot을 찾을 수 없어요.")
    warnings = packing.pack_piece(db, piece, pallet_rows(data))
    return flash_redirect(f"/mes/split/{job_id}", "packed_warn" if warnings else "packed")


# ================================================================ 사내 반입·수량 차이


@router.get("/mes/moves")
def moves_page(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, prod_perm.FLOOR_VIEW, perm.MOVE_RECEIVE)  # 출하도 반입 수령
    recent = list(db.scalars(select(LotMove).order_by(LotMove.id.desc()).limit(30)).unique())
    return render(
        templates,
        request,
        "mes/moves.html",
        {
            "page_title": "사내 반입·Lot 이동",
            "incoming": mes.moves(db, inhouse=True),
            "diffs": mes.diff_moves(db),
            "recent": recent,
            "jobs": {m.job_id: db.get(Job, m.job_id) for m in recent},
            "pieces": {
                p.id: p
                for p in db.scalars(
                    select(PieceLot).where(
                        PieceLot.id.in_([m.piece_lot_id for m in recent if m.piece_lot_id])
                    )
                )
            },
            "rules": rules,
            "can_receive": auth.can(perm.MOVE_RECEIVE),
        },
    )


@router.post("/mes/moves/{move_id}/receive")
def receive(
    move_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    move = db.get(LotMove, move_id)
    if move is None:
        raise NotFoundError("출고를 찾을 수 없어요.")
    # 사내 반입은 현장, 외주처 수령 대리 입력은 외주 담당
    require_perm(auth, perm.MOVE_RECEIVE if move.to_kind == "inhouse" else perm.OS_EDIT)
    mes.receive_move(
        db,
        move,
        mes.Actor(auth.user_id, is_proxy=move.to_kind != "inhouse"),
        _dec(data.get("received_qty"), "받은 수량"),
        (data.get("diff_reason") or "").strip() or None,
    )
    back = str(data.get("back") or "/mes/moves")
    return flash_redirect(back if back.startswith("/") else "/mes/moves", "received_lot")


@router.post("/mes/moves/{move_id}/settle")
def settle(
    move_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """수량 차이 처리 완료 (손실 처리·재발송 결정은 메모로 남긴다, 정산은 M6)."""
    require_perm(auth, perm.MOVE_RECEIVE)
    move = db.get(LotMove, move_id)
    if move is None or move.status != "diff":
        raise NotFoundError("차이 건을 찾을 수 없어요.")
    note = (data.get("note") or "").strip()
    if not note:
        raise BusinessError("처리 내용을 넣어 주세요 (예: 손실 처리, 재발송 요청).")
    move.status, move.note = "received", f"차이 처리: {note}"
    audit.record(db, "settle", "lot_move", move.id, summary=note)
    return flash_redirect("/mes/moves", "saved")


# ================================================================ 재공 현황


@router.get("/mes/wip")
def wip(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """Job × 공정별 재공 (7.6): 어느 공정까지 몇 매/EA, 지금 어디(사내/외주처)에 있는지."""
    require_perm(auth, prod_perm.FLOOR_VIEW)
    jobs = list(
        db.scalars(
            select(Job).where(Job.status.in_(("running", "split"))).order_by(Job.due_date)
        ).unique()
    )
    pieces = {j.id: list(db.scalars(select(PieceLot).where(PieceLot.job_id == j.id))) for j in jobs}
    results: dict[int, mes.Totals | None] = {}
    for j in jobs:
        for w in j.work_orders:
            results[w.id] = mes.totals(db, w)  # 나눠 넣은 실적 합계 (12/23)
    return render(
        templates,
        request,
        "mes/wip.html",
        {
            "page_title": "재공 현황",
            "jobs": jobs,
            "pieces": pieces,
            "results": results,
            "open_move": lambda j, p=None: mes.open_move(db, j, p),
            "rules": rules,
            "prod_rules": prod_rules,
        },
    )


# ================================================================ 외주 발주


@router.get("/outsource/orders")
def os_list(
    request: Request,
    db: DB,
    view: str = "open",
    status: str = "",
    flag: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """status: 그 상태만. flag=late: 요청 완료일이 지난 진행 중 외주 (화면 v2 지표)."""
    require_perm(auth, perm.OS_VIEW)
    stmt = select(OutsourceOrder)
    if status in rules.OS_STATUS:
        stmt = stmt.where(OutsourceOrder.status == status)
    elif view != "all" or flag == "late":
        stmt = stmt.where(OutsourceOrder.status.notin_(("done", "cancelled")))
    if flag == "late":
        stmt = stmt.where(OutsourceOrder.required_date < clock.today())
    oss = list(db.scalars(stmt.order_by(OutsourceOrder.id.desc()).limit(300)).unique())
    return render(
        templates,
        request,
        "mes/os_list.html",
        {
            "page_title": "외주 발주",
            "oss": oss,
            "wos": (wos := {o.id: mes.os_wo(db, o) for o in oss}),
            # 고객·제품으로 알아보게 (12/22)
            "jobs": {w.job_id: db.get(Job, w.job_id) for w in wos.values()},
            "stage": {o.id: mes.os_stage(db, o) for o in oss},
            "view": view,
            "rules": rules,
            "can_price": auth.can(DATA_PRICE),
        },
    )


@router.get("/outsource/orders/{os_id}")
def os_detail(
    request: Request, os_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.OS_VIEW)
    os = mes.get_os(db, os_id)
    wo = mes.os_wo(db, os)
    job = mes.job_of(db, wo)
    piece = mes.piece_of(db, wo)
    return render(
        templates,
        request,
        "mes/os_detail.html",
        {
            "page_title": os.code,
            "os": os,
            "wo": wo,
            "job": job,
            "piece": piece,
            "stage": mes.os_stage(db, os),
            "holder_id": mes.holder(db, wo),
            # 금형·판 사급 (12/17): 이 공정에 쓰는 목형·박·수지판, 준비 상태, 수지판 외주사 조달
            "assets": consign.os_assets(db, os),
            "asset_where": {a.id: consign.where(db, a) for a, _ in consign.os_assets(db, os)},
            "prep_unmet": planning.prep_unmet(job, wo),
            "resin_partner": wo.process_code == planning.PRINT and consign.resin_by_partner(job),
            "move": mes.open_move(db, job, piece),
            "result": mes.result_of(db, wo),
            "default_input": mes.input_qty(db, wo),
            "prev_done": all(
                w.status == "done" for w in mes.chain(db, wo) if w.routing_seq < wo.routing_seq
            ),
            "logs": list(
                db.scalars(
                    select(audit.AuditLog)
                    .where(
                        audit.AuditLog.entity == "outsource_order",
                        audit.AuditLog.entity_id == os.id,
                    )
                    .order_by(audit.AuditLog.id.desc())
                    .limit(30)
                )
            ),
            "today": clock.today(),
            "rules": rules,
            "can_edit": auth.can(perm.OS_EDIT),
            # 외주 발주 보내기·단가는 영업 (12/24)
            "can_order": auth.can(perm.OS_ORDER),
            "can_price": auth.can(DATA_PRICE),
            "price_sources": mes.PRICE_SOURCE,
            # 견적에서 넣은 단가는 참고로만 보인다 (12/31)
            "quoted_price": pricing.quote_price(db, wo) if os.status == "draft" else None,
            # 작업처 변경 (12/23): 외주처 바꾸기·자체 생산으로 → 영업 승인
            "os_pending": changes.pending_wo(db, job).get(wo.id),
            "os_partners": [
                p
                for p in db.scalars(
                    select(Partner)
                    .where(Partner.kind.in_(("outsource", "both")), Partner.is_active.is_(True))
                    .order_by(Partner.name)
                )
                if p.id != wo.partner_id
            ],
        },
    )


@router.post("/outsource/orders/{os_id}/reprice")
def os_reprice(os_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """작성 중 외주 발주에 지금 외주 단가(외주처 → 사내)를 다시 넣는다 (12/17)."""
    require_perm(auth, perm.OS_ORDER)
    require_perm(auth, DATA_PRICE)
    mes.apply_price(db, mes.get_os(db, os_id))
    return flash_redirect(f"/outsource/orders/{os_id}", "saved")


@router.post("/outsource/orders/{os_id}/price")
def os_set_price(
    os_id: int,
    db: DB,
    unit_price: str = Form(""),
    amount: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """외주 발주 담당(영업)이 단가·금액을 직접 넣는다 (업체 견적 등, 12/17)."""
    require_perm(auth, perm.OS_ORDER)
    require_perm(auth, DATA_PRICE)
    try:
        amt = Decimal(amount.replace(",", "").strip())
        up = Decimal(unit_price.replace(",", "").strip() or "0")
    except InvalidOperation as e:
        raise BusinessError("단가·금액은 숫자로 넣어 주세요.") from e
    mes.set_price(db, mes.get_os(db, os_id), up, amt)
    return flash_redirect(f"/outsource/orders/{os_id}", "saved")


@router.post("/outsource/orders/{os_id}/send")
def os_send(os_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, perm.OS_ORDER)
    mes.send_os(db, mes.get_os(db, os_id))
    return flash_redirect(f"/outsource/orders/{os_id}", "os_sent")


@router.post("/outsource/orders/{os_id}/ship")
def os_ship(os_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """사급 출고 (사내 → 외주처). 외주처에서 다음으로 보내는 출고는 대리 입력."""
    require_perm(auth, perm.OS_EDIT)
    os = mes.get_os(db, os_id)
    wo = mes.os_wo(db, os)
    proxy = mes.holder(db, wo) is not None
    actor = mes.Actor(auth.user_id, method="phone", is_proxy=proxy)
    mes.ship(db, wo, actor)
    return flash_redirect(f"/outsource/orders/{os_id}", "shipped_lot")


@router.post("/outsource/orders/{os_id}/reply")
def os_proxy_reply(
    os_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.OS_EDIT)
    os = mes.get_os(db, os_id)

    def d(k: str) -> date | None:
        v = str(data.get(k) or "")
        return date.fromisoformat(v) if v else None

    mes.os_reply(
        db,
        os,
        mes.Actor(auth.user_id, method=str(data.get("method") or "phone"), is_proxy=True),
        str(data.get("kind") or ""),
        start=d("start_plan"),
        finish=d("finish_plan"),
        reason=(data.get("reason") or "").strip() or None,
    )
    return flash_redirect(f"/outsource/orders/{os_id}", "replied")


def _inline(db: Session, file_id: int | None, purpose: str) -> Response:
    if file_id is None:
        raise NotFoundError("사진이 없어요.")
    obj, fh = files.open_for_download(db, file_id, purpose=purpose)
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(obj.original_name)}"},
    )


@router.get("/mes/moves/{move_id}/photo")
def move_photo(move_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """수령 차이 사진 (외주사가 포털에서 올린 것)."""
    require_perm(auth, prod_perm.FLOOR_VIEW, perm.MOVE_RECEIVE)
    move = db.get(LotMove, move_id)
    if move is None:
        raise NotFoundError("출고를 찾을 수 없어요.")
    return _inline(db, move.photo_file_id, f"수령 차이 사진 {move.id}")


@router.get("/mes/wo/{wo_id}/photo")
def result_photo(wo_id: int, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """실적 불량 사진."""
    require_perm(auth, prod_perm.FLOOR_VIEW, prod_perm.JOB_VIEW)
    wo = _wo(db, wo_id)
    res = mes.result_of(db, wo)
    return _inline(db, res.photo_file_id if res else None, f"불량 사진 {wo.code}")


# ================================================================ 파렛트 재고 (12/23)


@router.get("/production/pallets")
def pallet_stock(
    request: Request, db: DB, type: int | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """파렛트 종류별 재고와 입출고. 포장 사용은 포장 정보에서 저절로 빠진다."""
    require_perm(auth, prod_perm.JOB_VIEW, prod_perm.FLOOR_VIEW, perm.PALLET_EDIT)
    kinds = packing.types(db, active_only=False)
    return render(
        templates,
        request,
        "mes/pallets.html",
        {
            "page_title": "파렛트 재고",
            "kinds": kinds,
            "stock": packing.stock(db),
            "moves": packing.moves(db, type, 100),
            "outstanding": packing.outstanding(db),
            "type_id": type,
            "type_name": next((k.name for k in kinds if k.id == type), None),
            "partners": list(
                db.scalars(
                    select(Partner).where(Partner.is_active.is_(True)).order_by(Partner.name)
                )
            ),
            "MOVE_KIND": packing.MOVE_KIND,
            "PURPOSE": packing.PURPOSE,
            "signed": packing.signed_qty,
            "today": clock.today(),
            "can_edit": auth.can(perm.PALLET_EDIT),
        },
    )


@router.post("/production/pallets")
def pallet_move(
    db: DB, data: dict[str, Any] = Depends(form_dict), auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.PALLET_EDIT)
    tid = _int(data.get("pallet_type_id"), "파렛트")
    qty = _int(data.get("qty"), "수량")
    if tid is None or qty is None:
        raise BusinessError("파렛트와 수량을 넣어 주세요.")
    on = str(data.get("moved_on") or "").strip()
    try:
        day = date.fromisoformat(on) if on else None
    except ValueError:
        raise BusinessError("날짜를 다시 넣어 주세요.") from None
    partner = _int(data.get("partner_id"), "거래처")
    packing.add_move(
        db, tid, str(data.get("kind") or ""), qty, on=day, partner_id=partner,
        note=data.get("note"), purpose=str(data.get("purpose") or "") or None,
    )  # fmt: skip
    return flash_redirect(f"/production/pallets?type={tid}", "pallet_moved")
