"""MES·외주 표시 이름. 판정 회의 전 '안'이다. 바뀌면 이 표만 고친다."""

OS_STATUS = {
    "draft": "작성",
    "sent": "발주",
    "accepted": "수락",
    "adjust": "조정 요청",
    "rejected": "거절",
    "done": "완료",
    "cancelled": "취소",
}
MOVE_STATUS = {"shipped": "출고", "received": "수령 확인", "diff": "수량 차이", "cancelled": "취소"}
TO_KIND = {"inhouse": "사내 반입", "partner": "외주처 직송", "customer": "고객 직납"}
PIECE_STATUS = {"wip": "공정 중", "stocked": "재고 입고", "done": "완료"}
DEFECT_REASONS = {
    "print": "인쇄 불량 (핀홀·번짐·색상)",
    "register": "핀 맞춤 불량",
    "coating": "코팅 불량",
    "die": "톰슨 불량 (터짐·타발)",
    "glue": "접착 불량",
    "damage": "파손·오염",
    "etc": "기타",
}
# Split 전 단위
SPLIT = "OP06"
PACK = "OP08"
