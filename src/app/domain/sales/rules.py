"""견적·디자인·수주 표시 이름과 상태 전이 (설계서 7.7·10.2·13장).

판정 회의 전 '안'이다. 바뀌면 이 표만 고친다 (DB 제약도 같은 값으로 맞춘다).
"""

QUOTE_STATUS = {"draft": "작성", "sent": "제출", "won": "수주", "lost": "실주"}

DESIGN_STATUS = {
    "received": "접수",
    "working": "작업 중",
    "sent": "시안 발송",
    "revision": "수정 요청",
    "confirmed": "컨펌 완료",
    "fixed": "확정",
    "stopped": "중지",
}
# 수주 확정에 쓸 수 있는 디자인 상태 (7.3: 컨펌 완료가 아니면 확정 불가)
DESIGN_USABLE = ("confirmed", "fixed")
DESIGN_OPEN = ("received", "working", "sent", "revision")  # 컨펌 대기
DESIGN_SOURCE = {"inhouse": "사내 디자인", "outsource": "외주 디자인", "customer": "고객 제공"}
BILLING = {"separate": "별도 청구", "included": "단가 포함", "free": "무상(회사 부담)"}

# 디자인 상태 전이: 동작 → (가능한 현재 상태, 다음 상태)
DESIGN_ACTIONS: dict[str, tuple[tuple[str, ...], str]] = {
    "start": (("received", "revision"), "working"),
    "send": (("received", "working", "revision"), "sent"),
    "revise": (("sent",), "revision"),
    "confirm": (("sent",), "confirmed"),
    "fix": (("confirmed",), "fixed"),
    "stop": (("received", "working", "sent", "revision", "confirmed", "fixed"), "stopped"),
}

ORDER_STATUS = {"draft": "등록", "confirmed": "확정", "cancelled": "취소"}
LINE_STATUS = {
    "registered": "등록",
    "confirmed": "확정",
    "preparing": "준비 중",
    "ready": "생산 가능",
    "producing": "생산 중",
    "produced": "생산 완료",
    "shipped": "출하 완료",
    "cancelled": "취소",
}
DEMAND_KIND = {"order": "수주 라인", "bom": "BOM 종속"}
SUPPLY = {"same_sheet": "같은 판", "buy": "구매", "make": "별도 생산"}
# 품목 조달 구분(I) → 수주 라인 구성품 조달 기본값 (7.2)
SUPPLY_DEFAULT = {"make": "same_sheet", "buy": "buy", "mixed": "same_sheet"}

# 준비 작업 (10.1). 수주 확정 시 Job에 생성된다 (M3에서 Job과 함께 저장).
PREP_TASKS = {
    "PP02": "판배열·출력 데이터",
    "PP03": "목형 제작",
    "PP04": "박·형압판 제작",
    "PP05": "플렉소 수지판 제작",
}
# 박·형압판이 필요한 후가공 세부 공정 (OP03)
FOIL_DETAILS = ("GOLD", "SILVER", "COLOR", "HOLO", "PRESS", "EMBOSS", "FOIL_PRESS")
