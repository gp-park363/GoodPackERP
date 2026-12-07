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
