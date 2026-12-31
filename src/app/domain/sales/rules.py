"""견적·디자인·발주서 표시 이름과 상태 전이 (설계서 7.7·10.2·13장).

판정 회의 전 '안'이다. 바뀌면 이 표만 고친다 (DB 제약도 같은 값으로 맞춘다).
"""

from datetime import date

# 확정 (12/29 흐름 개편 2단계): 고객과 정한 안·수량·단가. 발주서 전환은 확정 견적에서 (3a)
QUOTE_STATUS = {
    "draft": "작성",
    "sent": "제출",
    "confirmed": "확정",
    "won": "발주서",
    "lost": "실주",
}
# 실주 사유 구분 (12/21): 나중에 발주서율을 사유별로 보려고 고르게 한다
LOST_KIND = {"price": "가격", "due": "납기", "spec": "사양", "etc": "기타"}


def lost_text(kind: str | None, reason: str | None) -> str:
    """실주 사유 한 줄: '가격: 타사가 10% 낮음'. 12/21 전 실주는 구분이 없다."""
    return ": ".join(x for x in (LOST_KIND.get(kind or ""), reason) if x)


# 견적 유효 기간 (12/31 box_cals 이식). 「원자재 가격 변동 전까지」는 끝나는 날이 없다
VALID_KIND = {"price": "원자재 가격 변동 전까지", "month": "한 달", "date": "날짜 선택"}


def valid_text(kind: str | None, until: date | None) -> str:
    """유효 기간을 견적서·목록에 쓰는 말로."""
    return VALID_KIND["price"] if kind == "price" else f"{until}까지" if until else ""


DESIGN_STATUS = {
    "received": "접수",
    "working": "작업 중",
    "sent": "시안 발송",
    "revision": "수정 요청",
    "confirmed": "컨펌 완료",
    "fixed": "확정",
    "stopped": "중지",
}
# 발주서 확정에 쓸 수 있는 디자인 상태 (7.3: 컨펌 완료가 아니면 확정 불가)
DESIGN_USABLE = ("confirmed", "fixed")
DESIGN_OPEN = ("received", "working", "sent", "revision")  # 컨펌 대기
# 디자인 작업 목록 탭 (12/25 디자인 메뉴 정리): 새 의뢰 → 작업 → 컨펌 → 확정을 한 메뉴에서
DESIGN_TABS = {
    "new": "새 의뢰",
    "working": "작업 중",
    "sent": "컨펌 대기",
    "confirmed": "확정 대기",
    "done": "끝",
    "all": "전체",
}
DESIGN_TAB_STATUS: dict[str, tuple[str, ...]] = {
    "working": ("received", "working", "revision"),
    "sent": ("sent",),
    "confirmed": ("confirmed",),
    "done": ("fixed", "stopped"),
}
DESIGN_DONE_DAYS = 30  # 끝 탭은 최근 30일
DESIGN_SOURCE = {"inhouse": "사내 디자인", "outsource": "외주 디자인", "customer": "고객 제공"}
BILLING = {"separate": "별도 청구", "included": "단가 포함", "free": "무상(회사 부담)"}

# 디자인 상태 전이: 동작 → (가능한 현재 상태, 다음 상태)
DESIGN_ACTIONS: dict[str, tuple[tuple[str, ...], str]] = {
    "start": (("received", "revision"), "working"),
    "send": (("received", "working", "revision"), "sent"),
    "revise": (("sent",), "revision"),
    # 고객 컨펌 (12/15): 진행 현황 로그로 관리하므로 시안 발송 기록 없이도
    "confirm": (("received", "working", "sent", "revision"), "confirmed"),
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
DEMAND_KIND = {"order": "발주서 라인", "bom": "구성품"}
SUPPLY = {"same_sheet": "같은 판", "buy": "구매", "make": "별도 생산"}

# 준비 작업 (10.1). 발주서 확정 시 Job에 생성된다 (M3에서 Job과 함께 저장).
PREP_TASKS = {
    "PP02": "판배열 (이전 방식, 12/17부터 목형실 판 구성)",
    "PP03": "목형 제작",
    "PP04": "박·형압판 제작",
    "PP05": "플렉소 수지판 제작",
}
# 박·형압판이 필요한 후가공 세부 공정 (OP03)
FOIL_DETAILS = ("GOLD", "SILVER", "COLOR", "HOLO", "PRESS", "EMBOSS", "FOIL_PRESS")

# 디자인 의뢰·목형 의뢰 (설계 v1.4 3.8, 12/24 분리): 의뢰 → 접수 → 작업 → 확정
REQUEST_KIND = {"design": "디자인 의뢰", "die": "칼선 의뢰"}  # 12/29 목형 의뢰 → 칼선 의뢰
REQUEST_STATUS = {
    "draft": "작성",
    "submitted": "의뢰",
    "accepted": "접수",
    "working": "작업",
    "confirmed": "확정",
    "returned": "보완 요청",
    "stopped": "중지",
}
REQUEST_STEPS = ("submitted", "accepted", "working", "confirmed")  # 화면의 4단계 띠
# 한 제품(디자인)·한 판(목형)은 이 상태 의뢰 1건에만
REQUEST_ACTIVE = ("draft", "submitted", "accepted", "working", "returned")
REQUEST_EDITABLE = ("draft", "returned")  # 영업이 대상을 빼거나 머리글을 고칠 수 있는 상태
REQUEST_TRACKED = ("submitted", "accepted", "working")  # 사양 변경을 받는 쪽이 확인해야 하는 상태
# 목형 의뢰 대상(판)마다: 신규 제작 / 기존 목형 사용 / 수정
DIE_NEED = {"new": "신규 제작", "reuse": "기존 목형 사용", "modify": "수정"}
