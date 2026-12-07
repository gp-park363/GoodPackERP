"""Job·준비 작업 표시 이름 (설계서 7.4·10.1)."""

JOB_STATUS = {
    "created": "생성",
    "preparing": "준비 중",
    "ready": "생산 가능",
    "running": "진행",
    "hold": "보류",
    "split": "Split 완료",
    "closed": "종료",
}
PREP_STATUS = {"open": "대기", "working": "작업 중", "done": "완료", "skipped": "생략"}
