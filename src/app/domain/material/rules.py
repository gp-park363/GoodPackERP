"""자재·구매 표시 이름 (설계서 14장). 판정 회의 전 '안'이다. 바뀌면 이 표만 고친다."""

PO_STATUS = {"draft": "작성", "sent": "발주", "closed": "완료", "cancelled": "취소"}
LINE_STATUS = {
    "draft": "작성",
    "ordered": "발주",  # 공급사가 아직 안 열어 봄
    "received": "회신 대기",  # 포털에서 열람(수신) 후 미회신
    "confirmed": "확약",
    "adjust": "조정 요청",
    "rejected": "거절",
    "shipped": "출하 통지",
    "partial": "부분 입고",
    "done": "입고 완료",
    "cancelled": "취소",
}
WAITING_REPLY = ("ordered", "received")  # 미회신
NEEDS_BUYER = ("adjust", "rejected")  # 구매 담당 확인 필요 (17.5)
OPEN_LINES = ("ordered", "received", "confirmed", "adjust", "shipped", "partial")

REPLY_KIND = {
    "accept": "수락·확약",
    "adjust": "조정 요청",
    "reject": "거절",
    "change": "일정 변경",
    "ship": "출하 통지",
    "approve_adjust": "조정 승인",
    # 입고 수량 차이 처리 (12/22)
    "close": "차이 종료",
    "more": "추가 요청",
    "return": "입고 반려",
    "confirm_more": "요청 확약",
}
# 납품 일정 상태 (12/22: 요청 = 추가·재납품 요청, 공급사 확약 대기 / 반려 = 입고 거부)
DELIVERY_STATUS = {
    "requested": "확약 요청",
    "confirmed": "확약",
    "shipped": "출하 통지",
    "received": "입고",
    "returned": "반려",
    "cancelled": "취소",
}
PENDING_DELIVERY = ("requested", "confirmed", "shipped")  # 아직 안 들어온 납품 일정
# 입고 수량이 납품 일정 수량과 다를 때 처리 (12/22)
DIFF_ACTION = {
    "open": "차이 처리 필요",
    "closed": "종료",
    "more": "추가 요청",
    "returned": "반려",
}
REPLY_METHOD = {"portal": "포털", "phone": "전화", "mail": "메일", "messenger": "메신저"}

REQ_KIND = {
    "sheet": "시트 자재",
    "plate": "Job 자재(판재)",
    "general": "일반 자재",
    "component": "구성품",
    "accessory": "부속품",
}
REQ_ACTION = {
    "purchase": "발주",
    "stock": "재고 충당",
    "refill": "안전재고 보충",
    "same_sheet": "같은 판",
    "make": "별도 생산",
    "none": "공급사 없음",
}
