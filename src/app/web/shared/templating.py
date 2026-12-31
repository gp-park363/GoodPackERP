"""공통 템플릿·HTMX 헬퍼 (개발 계획 3.3).

- HX-Request 요청이면 지정한 block만, 아니면 전체 페이지를 렌더링한다.
- 토스트는 HX-Trigger 응답 헤더로 보낸다.
"""

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from jinja2_fragments.fastapi import Jinja2Blocks

from app.core import announce
from app.core.clock import to_local
from app.core.config import BASE_DIR, get_settings
from app.core.db import SessionLocal
from app.domain.masterdata.rules import tags_of
from app.web.shared.barcode import barcode_svg, qr_svg
from app.web.shared.device import is_phone
from app.web.shared.responses import is_htmx

SHARED_TEMPLATES = BASE_DIR / "web" / "shared" / "templates"


def _mm(v: Any) -> str:
    """mm 치수: 소수 끝 0은 뺀다 (150.00 → 150, 150.50 → 150.5)."""
    if v is None or v == "":
        return ""
    try:
        d = Decimal(str(v))
    except ArithmeticError:  # 틀린 값을 다시 보여 줄 때는 넣은 글자 그대로
        return str(v)
    return f"{d.normalize():f}" if d != d.to_integral_value() else f"{d.to_integral_value():f}"


def _asset_version(path: str) -> str:
    """정적 파일 버전 (수정 시각): CSS·JS를 고치면 브라우저가 새로 받는다."""
    try:
        return str(int((BASE_DIR / "static" / path).stat().st_mtime))
    except OSError:
        return "0"


def make_templates(app_templates: Path) -> Jinja2Blocks:
    templates = Jinja2Blocks(directory=[app_templates, SHARED_TEMPLATES])
    env = templates.env
    # tojson: 한글을 \uXXXX로 바꾸지 않는다 (이름 검색 칸 목록, 12/15). <>&' 는 그대로 이스케이프
    env.policies["json.dumps_kwargs"] = {"sort_keys": True, "ensure_ascii": False}
    env.filters["num"] = _num
    env.filters["mm"] = _mm
    env.globals["can"] = _can
    env.globals["flash"] = _flash
    env.globals["barcode"] = barcode_svg
    env.globals["qr"] = qr_svg
    env.globals["is_phone"] = is_phone
    env.globals["item_tags"] = tags_of  # 품목 태그 (변경 검토 2.2)
    env.globals["asset_v"] = _asset_version
    env.globals["announcements"] = _announcements  # 공지 띠 (_announce.html)
    # 바로채널 바로가기 메뉴 (설정이 있을 때만)
    env.globals["barochannel_sso_on"] = lambda: get_settings().barochannel_sso_on
    settings = get_settings()
    env.globals["server_env"] = settings.env  # staging이면 화면 테두리·표시 (base.html)
    env.filters["regex_replace"] = lambda v, pat, rep="": re.sub(pat, rep, str(v))
    env.filters["dt"] = lambda v, fmt="%Y-%m-%d %H:%M": to_local(v).strftime(fmt) if v else ""
    return templates


def _announcements(request: Request, app: str, login: bool = False) -> list[Any]:
    """지금 보일 공지. 업무 화면은 로그인했을 때만, 로그인 화면은 '로그인 화면에도' 공지만.
    요청마다 한 번만 읽는다."""
    if not login and getattr(request.state, "auth", None) is None:
        return []
    cached: list[Any] | None = getattr(request.state, "announcements", None)
    if cached is None:
        with SessionLocal() as db:
            cached = announce.current(db, app, login=login)
            db.expunge_all()
        request.state.announcements = cached
    return cached


def _can(request: Request, code: str) -> bool:
    """템플릿에서 권한에 따라 메뉴·버튼·단가 열을 숨긴다: {% if can(request, "data.price") %}"""
    auth = getattr(request.state, "auth", None)
    return bool(auth and auth.can(code))


FLASH_MESSAGES = {
    "created": "등록했어요",
    "saved": "저장했어요",
    "board_posted": "게시판에 올렸어요. 받는 부서에 알렸어요",
    "board_replied": "답글을 달았어요",
    "withdrawn": "요청을 철회했어요",
    "design_file": "디자인 파일을 올렸어요",
    "file_uploaded": "파일을 올렸어요",
    "file_retired": "지난 파일로 돌렸어요",
    "announce_ended": "공지를 내렸어요",
    "confirmed": "확인했어요",
    "print_confirmed": "인쇄 사양을 확정했어요",
    "split_started": "출력·인쇄 작업지시를 만들었어요. 후공정은 Lot으로 나눠 주세요",
    "lot_created": "후공정 Lot을 만들었어요",
    "split_closed": "모 Job을 종료했어요",
    "supplement_requested": "부족분 추가 생산을 생산리더에게 요청했어요",
    "os_change_requested": "외주 변경을 영업에 승인 요청했어요. 승인되면 반영돼요",
    "os_changed": "외주 변경을 바로 반영하고 영업에 알렸어요",
    "unconfirmed": "확정을 풀었어요",
    "change_approved": "승인했어요. 변경을 반영했어요",
    "change_rejected": "반려했어요. 영업에 알렸어요",
    "blank_confirmed": "칼사이즈를 확정했어요",
    "revised": "새 리비전을 만들었어요",
    "activated": "다시 사용해요",
    "deactivated": "사용 안 함으로 바꿨어요",
    "password_reset": "비밀번호를 바꿨어요. 로그인 중인 화면은 모두 끊겼어요",
    "password_changed": "비밀번호를 바꿨어요. 다른 기기의 로그인은 끊겼어요",
    "logged_out": "로그아웃시켰어요. 그 화면은 다음에 누를 때 로그인 화면으로 가요",
    "account_unlocked": "잠금을 풀었어요. 바로 다시 로그인할 수 있어요",
    "baro_no_email": "바로채널로 가려면 이메일을 먼저 저장해 주세요 (바로채널 계정과 같은 이메일)",
    "submit": "생산 확인을 요청했어요",
    "confirm": "확정했어요",
    "reject": "반려했어요",
    "stop": "중지했어요",
    # 견적·디자인·발주서 (M2)
    "send": "제출했어요",
    "notices_read": "알림을 모두 읽음으로 바꿨어요",
    "lost": "실주로 바꿨어요",
    "reopen": "다시 작성할 수 있어요",
    "converted": "발주서로 바꿨어요. 납기를 확인해 주세요",
    "quote_confirmed": "견적을 확정했어요. 확정 단가가 발주서 단가가 돼요",
    "order_converted": "발주서를 만들었어요. 제품 코드·판 코드가 정해졌어요",
    "quote_item_added": "견적품을 만들어 견적에 넣고 계산했어요",
    "start": "작업을 시작했어요",
    "proof_sent": "시안을 발송했어요",
    "design_log": "진행 현황을 기록했어요",
    "activity_log": "진행 기록을 남겼어요",
    "reverted": "되돌렸어요. 담당자에게 알렸어요",
    "revision": "수정 요청을 기록했어요",
    "design_confirmed": "컨펌을 기록했어요",
    "stock_moved": "재고를 옮겼어요",
    "stock_same": "이미 그 위치에 있어요",
    "design_uploaded": "데이터를 올렸어요. 좋은상자 디자인부가 검수해요",
    # 디자인 의뢰 (v1.4)
    "item_added": "제품을 넣었어요",
    "plate_changed": "판에 앉히고 기준 판으로 정했어요",
    "item_removed": "의뢰에서 뺐어요",
    "plate_added": "칼선을 더했어요",
    "request_submit": "의뢰했어요. 받는 쪽에 알렸어요",
    "request_accept_design": "접수했어요. 제품마다 디자인 작업을 열었어요",
    "request_accept_die": "접수했어요. 칼선마다 조·칼사이즈·시트 크기를 넣어 확정해 주세요",
    "request_return": "보완을 요청했어요",
    "request_start": "작업을 시작했어요",
    "request_start-design": "디자인 작업을 열었어요",
    "request_stop": "의뢰를 중지했어요",
    "die_ordered": "목형을 발주했어요. 칼선이 잠겼어요",
    "die_linked": "기존 목형을 칼선에 연결했어요",
    "dieline_confirmed": "칼선을 확정했어요",
    "die_requested": "목형을 의뢰했어요. 목형 작업에 올라가요",
    "die_done": "목형을 입고해 자산으로 등록했어요",
    "asset_shipped": "금형·판을 사급 출고했어요. 외주처가 수령 확인하면 위치가 바뀌어요",
    "asset_received": "금형·판 수령을 확인했어요",
    "asset_cancelled": "금형·판 출고를 취소했어요",
    "asset_return_sent": "반납 출고를 넣었어요. 좋은상자가 받으면 수령 확인해요",
    "asset_returning": "반납 출고를 넣었어요. 받으면 사내 수령 확인해 주세요",
    "tool_linked": "판 구성에 연결했어요",
    "tool_linked_skip": "판 구성에 연결했어요. 발주 전이던 준비 작업은 기존 판 사용으로 생략했어요",
    "tool_unlinked": "연결을 풀었어요. 다음 생산 확정 때 이 칸은 새로 발주해요",
    "plate_done": "입고해 박·수지판 대장에 등록했어요. 관리번호·보관 위치를 넣어 주세요",
    "die_cost": "목형비 처리를 정했어요",
    "request_ack": "사양 변경을 확인했어요",
    "fix": "확정했어요",
    "review_requested": "디자인 검토를 요청했어요",
    "review_answered": "검토 결과를 회신했어요",
    "sheet_change": "변경안을 등록했어요. 담당 영업에 알렸어요",
    "sheet_change_done": "발주 변경 처리를 마쳤어요",
    "ack-changes": "목형실 수정을 확인했어요",
    "cost_added": "변경 비용을 기록했어요",
    "prod_order_released": "생산 오더를 확인했어요. Job이 만들어졌어요",
    "prod_order_partial": "일부 판만 확인했어요. 미통과 이유를 봐 주세요",
    "prod_order_failed": "검증을 통과하지 못해 확인하지 못했어요",
    "prod_order_none": "확인할 줄이 없어요 (보류 중)",
    "order_confirmed": "발주서를 1차 확정했어요. 디자인·목형이 확정되면 납기를 확정해 주세요",
    "cancelled": "취소했어요",
    "cancel_requested": "발주서 전체 취소를 생산리더에게 요청했어요 (영업리더에게도 알렸어요)",
    "order_cancelled": "발주서를 취소했어요. Job·인쇄 계획·외주 발주를 정리하고 담당자에게 "
    "알렸어요",
    # Job·구매·발주 (M3)
    "po_sent": "발주했어요. 공급사 포털로 알림이 갔어요",
    "replied": "회신을 기록했어요",
    "adjust_approved": "조정을 받아들여 확약했어요",
    "schedule_late": "일정을 바꿨어요. 납기 위험 Job이 있어요",
    "received": "입고했어요. 자재 Lot을 만들었어요",
    "received_diff": "입고했어요. 수량이 달라요: 아래에서 종료·추가 요청·반려를 골라요",
    "receipt_closed": "들어온 만큼으로 끝냈어요",
    "receipt_more": "남은 수량을 공급사에 추가 요청했어요. 확약하면 입고 예정에 보여요",
    "receipt_returned": "입고를 반려하고 같은 수량을 다시 요청했어요",
    "receipt_refused": "전량 거부했어요. 같은 수량을 공급사에 다시 요청했어요",
    "shipped": "출하 통지를 보냈어요",
    # MES·외주 (M5)
    "result": "실적을 확정했어요",
    "result_warn": "실적을 확정했어요. 자재 재고 부족 경고가 있어요",
    "result_part": "중간 실적을 넣었어요. 다 끝나면 마감해 주세요",
    "result_part_warn": "중간 실적을 넣었어요. 자재 재고 부족 경고가 있어요",
    "result_undone": "마지막 중간 실적을 취소했어요",
    "packed": "포장 정보를 넣었어요",
    "packed_warn": "포장 정보를 넣었어요. 파렛트·자재 재고가 모자라요: "
    "파렛트 재고에서 입고를 넣어 주세요",
    "pallet_moved": "파렛트 입출고를 넣었어요",
    "pallet_returned": "파렛트 회수 입고를 넣었어요",
    "split": "Split했어요. 개체 Lot을 만들었어요",
    "received_lot": "수령을 확인했어요",
    "received_material": "직납 자재 수령을 확인했어요. 귀사 보관 재고로 잡혔어요",
    "os_sent": "외주 발주했어요. 외주사 포털로 알림이 갔어요",
    "shipped_lot": "출고했어요. 받는 곳에서 수령 확인하면 재공 위치가 바뀌어요",
    "direct_shipped": "고객 직납 출고를 등록했어요. 납품 후 인수 증빙을 올려 주세요",
    "delivered": "인수 증빙을 올렸어요. 출하가 확정됐어요",
    # 출하·원가 (M6)
    "ship_created": "출하 지시를 만들었어요. 완제품 Lot을 할당했어요",
    "loaded": "적재를 확인했어요",
    "ship_confirmed": "출하를 확정했어요. 매출이 잡히고 거래명세서를 발행할 수 있어요",
    "ship_confirmed_short": "출하를 확정했어요. 별도 포장 재고가 모자라 있는 만큼만 차감했어요",
    "settle_built": "정산서를 만들었어요",
    "close_step": "마감 단계를 끝냈어요",
    "charge_billed": "목형비를 청구했어요. 청구일 매출로 잡혔어요",
    "unlocked": "잠금을 풀었어요",
}


def _flash(request: Request) -> str | None:
    """flash_redirect(..., "saved") 로 넘어온 ?msg= 를 토스트 문구로."""
    return FLASH_MESSAGES.get(request.query_params.get("msg", ""))


def _num(v: object) -> str:
    """수량·금액 표시: 천 단위 구분, 소수 끝 0 제거 (1,000 / 0.5)."""
    if v is None:
        return ""
    if isinstance(v, Decimal):
        return f"{v.normalize():,f}"
    if isinstance(v, str):  # 근거에 글로 적어 둔 금액. 틀린 입력을 다시 보일 때는 그대로
        try:
            return f"{round(Decimal(v), 4).normalize():,f}" if v else ""
        except ArithmeticError:
            return v
    return f"{v:,}"


def render(
    templates: Jinja2Blocks,
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    block: str = "content",
    status_code: int = 200,
    toast: str | None = None,
    toast_tone: str | None = None,
) -> Response:
    """HTMX 부분 요청(hx-boost 제외)이면 block만 렌더링한다. toast_tone="error"면 빨간 토스트.

    X-GP-Frame(v2 화면의 오른쪽 패널·팝업) 요청은 틀째 렌더링한다 (틀 고르기는 layout.html)."""
    partial = (
        is_htmx(request)
        and request.headers.get("HX-Boosted") != "true"
        and not request.headers.get("X-GP-Frame")
    )
    response = templates.TemplateResponse(
        request,
        name,
        {"auth": getattr(request.state, "auth", None), **(context or {})},
        status_code=status_code,
        block_name=block if partial else None,
    )
    if toast:
        detail = {"message": toast, **({"tone": toast_tone} if toast_tone else {})}
        response.headers["HX-Trigger"] = json.dumps({"toast": detail})
    return response
