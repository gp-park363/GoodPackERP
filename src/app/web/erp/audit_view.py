"""기록 조회·문서 조회 이력에 쓰는 감사 기록 표시 이름 (12/21).

audit.record(db, 동작, 대상, …)의 동작·대상 코드를 화면 말로 바꾼다. 새 코드를 더하면 여기도 채운다
(tests/service/test_admin_docs.py가 빠진 것을 찾는다).
"""

from typing import Any

from app.core.audit import AuditLog
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata.models import EQUIPMENT_LOG_KIND
from app.web.erp.masters.specs import SPECS

ENTITY: dict[str, str] = {
    "quote": "견적",
    "design_request": "디자인·목형 의뢰",
    "design": "디자인",
    "design_review": "디자인 검토",
    "design_file": "디자인 파일",
    "layout": "판 구성",
    "dieline_set": "칼선",
    "dieline": "판배열",
    "sales_order": "발주서",
    "sales_order_line": "발주서 라인",
    "change_request": "변경 요청",
    "job": "Job",
    "prep_task": "준비 작업",
    "work_plan": "작업계획",
    "work_order": "작업지시",
    "purchase_order": "발주",
    "mrp_requirement": "자재 소요",
    "stock_lot": "재고",
    "outsource_order": "외주",
    "lot_move": "외주 이동·반입",
    "shipment": "출하",
    "settlement": "정산서",
    "month_close": "월 마감",
    "item": "품목",
    "board_post": "게시판 글",
    "product_component": "구성품",
    "routing_line": "품목 공정",
    "asset": "목형·판",
    "equipment": "설비",
    "warehouse": "창고",
    "pallet_type": "파렛트",
    "location": "창고 위치",
    "customer": "고객",
    "customer_contact": "고객 담당",
    "customer_address": "고객 납품 주소",
    "customer_account": "고객 계좌",
    "customer_manager": "고객 관리 담당",
    "partner": "협력사",
    "process": "공정",
    "process_detail": "세부 공정",
    "routing_template": "표준 공정 순서",
    "process_rate": "공정 단가",
    "tooling_rate": "목형·판 단가",
    "process_material": "공정 소모 자재",
    "material_price": "자재 구매 단가",
    "sheet_price": "원지·원단 표준 단가",
    "code_value": "코드표",
    "app_user": "사용자",
    "role": "역할",
    "setting": "운영 설정",
    "announcement": "공지",
    "audit_log": "기록 조회",
}

ACTION: dict[str, str] = {
    "create": "등록",
    "file_add": "파일 첨부",
    "file_retire": "지난 파일로",
    "update": "수정",
    "delete": "삭제",
    "activate": "다시 사용",
    "deactivate": "사용 안 함",
    "seat": "판에 앉히기",
    "revive": "다시 씀",
    "confirm": "확정",
    "cancel": "취소",
    "stop": "중지",
    "send": "보냄",
    "receive": "받음",
    "ship": "출고",
    "done": "완료",
    "end": "내림",
    "start": "시작",
    "hold": "보류",
    "release": "생산 확정",
    "reject": "거절·반려",
    "approve": "승인",
    "request": "요청",
    "die_request": "목형 의뢰",
    "withdraw": "요청 취소",
    "answer": "회신",
    "accept": "수락·접수",
    "adjust": "조정 요청",
    # 견적·디자인
    "lost": "실주",
    "reopen": "다시 작성",
    "convert": "발주서로 바꿈",
    "unconvert": "발주서 취소로 견적 확정으로",
    "add_line": "품목 추가",
    # 견적 박스·견적 안 (12/29 흐름 개편 2단계)
    "add_box": "박스 더하기",
    "update_box": "박스 수정",
    "remove_box": "박스 빼기",
    "add_option": "안 더하기",
    "apply_dieline": "칼선 넣기",
    "update_option": "안 저장",
    "exclude_option": "제안 안 함",
    "include_option": "다시 제안",
    "delete_option": "안 지우기",
    "update_line": "품목 수정",
    "remove_line": "품목 빼기",
    "refresh_line": "다시 산출",
    "compose": "제품·판 구성 지정",
    "layout": "판 구성 지정",
    "dieline": "칼선 지정",
    "sheet_price": "원지 단가 변경",
    "submit": "제출",
    "return": "보완 요청",
    "acknowledge": "사양 변경 확인",
    "add_item": "대상 추가",
    "update_item": "대상 수정",
    "remove_item": "제품 빼기",
    "create_layout": "판 구성 만들기",
    "start_design": "디자인 작업 만들기",
    "send_proof": "시안 발송",
    "revision": "수정 요청",
    "fix": "디자인 확정",
    "fee": "디자인비 변경",
    "fee_billing": "디자인비 청구 방법",
    "prep": "준비비",
    "output_data": "출력 데이터",
    "cip": "CIP 데이터",
    # 판 구성·품목·금형
    "code": "정식 코드 부여",
    "changes": "목형실 변경 알림",
    "changes_ack": "목형실 변경 확인",
    "attach_file": "파일 올림",
    "link_tool": "금형 연결",
    "unlink_tool": "금형 연결 해제",
    "lock": "잠금",
    "new_version": "새 버전",
    "sheet_change": "발주 변경 요청",
    "sheet_change_done": "발주 변경 처리",
    "copy": "복사",
    "unhold": "보류 풀기",
    "note": "비고 수정",
    "revise": "새 리비전",
    "same": "기존 품목으로 연결",
    "change_request": "사양 변경 요청",
    "print_confirm": "인쇄 사양 확정",
    "blank_confirm": "칼사이즈 확정",
    "blank_edit": "칼사이즈 수정",
    "unconfirm_print": "인쇄 사양 확정 해제",
    "unconfirm_blank": "칼사이즈 확정 해제",
    "design_file": "디자인 파일 올림",
    "generate": "공정 자동 생성",
    "apply_template": "공정 틀 적용",
    **{f"equipment_{k}": v for k, v in EQUIPMENT_LOG_KIND.items()},
    # 발주서
    "cancel_line": "라인 취소",
    "change_cost": "변경 비용",
    "delivery_call": "납품 요청",
    "due_confirm": "납기 확정",
    "due_reset": "납기 확정 풀림",
    "plate_type": "판 종류 변경",
    "ctp": "CTP 표시 변경",
    "press": "판형 변경",
    "preorder": "선발주",
    "preorder_cancel": "선발주 취소",
    "preorder_drop": "선발주 정리",
    "preorder_match": "선발주 맞춤",
    "purchase": "구매 발주",
    "short_close": "부족 마감",
    # 생산
    "design_swap": "디자인 바꿈",
    "split": "Split",
    "split_start": "분할 납품 시작",
    "split_lot": "분할 Lot 만들기",
    "split_fit": "분할 수량 맞춤",
    "split_close": "분할 납품 종료",
    "supplement": "보충 생산",
    "link": "연결",
    "order": "업체 발주",
    "skipped": "생략",
    "open": "대기",
    "waiting": "대기",
    "working": "작업 시작",
    "remake": "다시 출력",
    "result": "실적 입력",
    "pack": "포장 정보",
    "pallet_in": "파렛트 입고",
    "pallet_out": "파렛트 출고",
    "pallet_adjust": "파렛트 조정",
    "pallet_return": "파렛트 회수",
    "film_done": "필름 출력 완료",
    "outsource_change": "외주 변경",
    "plan": "편성",
    "unplan": "편성 해제",
    "move": "이동",
    "assign": "기계 배정",
    "cost_decide": "비용 처리 결정",
    "bill": "청구",
    # 구매·외주·출하
    "receive_unscheduled": "일정 없이 입고",
    "leftover": "남는 수량 처리",
    "write_off": "손실 처리",
    "price": "단가 변경",
    "due_change": "요청일 변경",
    "settle": "수량 차이 처리",
    "direct_ship": "고객 직납",
    "invoice_charge": "명세표 항목 추가",
    "invoice_charge_del": "명세표 항목 삭제",
    "invoice_free": "무상 수량",
    "ship_qty": "출하 수량",
    "result_part": "중간 실적",
    "result_undo": "중간 실적 취소",
    # 마감
    "close_sales": "매출 마감",
    "close_settle": "정산 마감",
    "close_count": "실사 마감",
    "close_cost": "원가 확정",
    "close_lock": "월 잠금",
    "unlock": "월 잠금 해제",
    # 사용자·시스템
    "login": "로그인",
    "login_failed": "로그인 실패",
    "login_denied": "로그인 거부",
    "change_password": "비밀번호 변경 (본인)",
    "password_change_failed": "비밀번호 변경 실패",
    "reset_password": "비밀번호 변경 (관리자)",
    "logout_forced": "로그아웃시킴",
    "logout_all": "모든 화면 로그아웃",
    "admin_revert": "관리자 처리 (되돌리기)",
    "set_roles": "역할 변경",
    "set_permissions": "권한 변경",
    "receipt_close": "입고 차이 종료",
    "receipt_more": "추가 납품 요청",
    "receipt_return": "입고 반려",
    "receipt_refuse": "입고 전량 거부",
    "reset": "기본값으로",
    "export": "엑셀 받기",
}
# 대상에 따라 뜻이 다른 동작
SPECIAL: dict[tuple[str, str], str] = {
    ("quote", "send"): "제출",
    ("purchase_order", "send"): "발주",
    ("outsource_order", "send"): "발주",
    ("purchase_order", "receive"): "입고",
    ("job", "release"): "보류 해제",
    ("design", "confirm"): "고객 컨펌",
    ("sales_order", "confirm"): "1차 확정",
    ("work_plan", "move"): "계획 옮김",
    ("app_user", "unlock"): "계정 잠금 풀기",
}
FIELD: dict[str, str] = {
    **{f.name: f.label for s in SPECS.values() for f in s.fields},
    **md_rules.FIELD_LABELS,
    "name": "이름",
    "note": "메모",
    "status": "상태",
    "is_active": "사용",
    "due_date": "납기",
    "roles": "역할",
    "added": "추가",
    "removed": "삭제",
    "permissions": "권한",
    "email": "이메일",
    "phone": "휴대폰",
    "employee_no": "사원번호",
    "process_codes": "담당 공정",
    "login": "아이디",
    "kind": "구분",
    "code": "코드",
    "qty": "수량",
    "from": "이전",
    "value": "값",
    "default": "기본값",
    "label": "이름",
}
SKIP = {"id", "version", "created_at", "created_by", "updated_at", "updated_by"}


def entity_label(entity: str) -> str:
    return ENTITY.get(entity, entity)


def action_label(entity: str, action: str) -> str:
    return SPECIAL.get((entity, action)) or ACTION.get(action, action)


def _show(v: Any) -> str:
    if v is None or v == "" or v == []:
        return "없음"
    if isinstance(v, bool):
        return "예" if v else "아니오"
    if isinstance(v, list):
        return ", ".join(str(x) for x in v)
    return str(v)


def changes(log: AuditLog) -> list[str]:
    """바뀐 칸: '납기: 2026-12-01 → 2026-12-05'. 등록은 넣은 값만."""
    before, after = log.before or {}, log.after or {}
    out: list[str] = []
    for k in dict.fromkeys([*before, *after]):
        if k in SKIP:
            continue
        label = FIELD.get(k, k)
        if k in before and k in after:
            out.append(f"{label}: {_show(before[k])} → {_show(after[k])}")
        elif (v := after.get(k, before.get(k))) not in (None, "", []):
            out.append(f"{label}: {_show(v)}")
    return out
