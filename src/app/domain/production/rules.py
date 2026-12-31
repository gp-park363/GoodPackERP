"""Job·준비 작업 표시 이름 (설계서 7.4·10.1)."""

JOB_STATUS = {
    "created": "생성",
    "review": "분할 확인 대기",
    "preparing": "준비 중",
    "ready": "생산 가능",
    "running": "진행",
    "hold": "보류",
    "split": "Split 완료",
    "closed": "종료",
    "cancelled": "취소",
}
PREP_STATUS = {"open": "대기", "working": "작업 중", "done": "완료", "skipped": "생략"}
# 발주서 무산 시 목형비 처리 (v1.4 3.11)
COST_OPTION = {
    "charge": "고객 청구",
    "company": "회사 부담",
    "asset": "자산 보유",
    "dispose": "폐기",
}
WO_STATUS = {
    "waiting": "대기",
    "working": "작업 중",
    "done": "완료",
    "remake": "다시 출력",
    "cancelled": "취소",
}
PLATE_STATUS = {"waiting": "대기", "working": "출력 중", "done": "완료", "remake": "다시 출력"}
PLAN_STATUS = {"planned": "작성", "confirmed": "확정", "running": "진행", "done": "완료"}
SHIFT = {"night": "야간", "day": "주간"}
# 신호등 (11.2): 자재 상태 → 색
SIGNAL = {
    "blocked": ("편성 불가", "grey"),
    "received": ("자재 입고", "green"),
    "confirmed": ("자재 확약", "yellow"),
    "waiting": ("회신 대기", "grey"),
    "late": ("확약일 지남", "red"),
}
