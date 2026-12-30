"""홈 대시보드 샘플 (plan/old/화면구성.png 기준).

홈 화면 구성·지표는 아직 결정 전이다(미결: 홈 대시보드 구성). 그동안은 이 파일의 샘플 값으로
화면을 보여 주고, 결정되면 지표별로 실제 집계 함수로 바꾼다. 템플릿(home.html)은 그대로 둔다.
값을 바꿀 때는 SAMPLE만 고친다. 그래프 좌표는 아래 함수가 계산한다.
"""

from dataclasses import dataclass
from typing import Literal

Tone = Literal["blue", "green", "yellow", "red", "orange", "grey"]

IS_SAMPLE = True  # 결정된 실제 데이터로 바꾸면 False (화면의 '샘플 데이터' 표시가 사라진다)


@dataclass(frozen=True)
class Kpi:
    label: str
    value: str
    unit: str
    delta: str
    delta_tone: Tone
    sub_label: str
    sub_value: str
    spark: tuple[float, ...]
    spark_kind: Literal["area", "line", "bars", "progress"]
    color: str
    progress: float | None = None  # 0~100


@dataclass(frozen=True)
class Month:
    label: str
    sales: float  # 매출액 (억 원)
    cost: float  # 매입/원가
    cash: float  # 순현금흐름
    forecast: bool = False


@dataclass(frozen=True)
class Alert:
    title: str
    detail: str
    value: str
    tone: Tone
    href: str | None = None


@dataclass(frozen=True)
class LedgerRow:
    no: str
    kind: str
    partner: str
    summary: str
    amount: int  # 원
    date: str
    owner: str
    status: str
    tone: Tone


SAMPLE = {
    "title": "통합 경영 운영 및 전표 현황",
    "status": ("4분기 결산 정상 진행", "green"),
    "synced_at": "2026-12-04 12:30",
    "kpis": [
        Kpi(
            "4분기 누적 매출액 (달성률)",
            "₩ 482.6",
            "억",
            "+12.4% YoY",
            "green",
            "",
            "",
            (3, 3.4, 3.2, 4.1, 4.4, 5.6, 6.0),
            "area",
            "#3182F6",
            progress=94.2,
        ),
        Kpi(
            "영업이익률 (Operating Margin)",
            "18.4",
            "%",
            "+1.8%p MoM",
            "green",
            "영업이익",
            "₩ 88.8억",
            (2.0, 2.4, 2.2, 2.8, 2.6, 3.4, 3.9),
            "line",
            "#03B26C",
        ),
        Kpi(
            "매출채권 회전일수 (DSO)",
            "42.5",
            "일",
            "+3.2일 주의",
            "orange",
            "목표 기준치",
            "38.0일",
            (3.6, 3.7, 3.5, 3.6, 3.3, 3.0, 2.7),
            "line",
            "#FE9800",
        ),
        Kpi(
            "재고자산 회전율 (Inventory)",
            "8.2",
            "회/년",
            "+0.6회 개선",
            "blue",
            "가용 재고가액",
            "₩ 64.2억",
            (2, 3, 3.5, 5, 6.5),
            "bars",
            "#6B5CF6",
        ),
    ],
    "chart_title": "월별 매출 · 매입 및 현금흐름 추이 (2026)",
    "chart_sub": "수익성 분석 기준 (단위: 억 원)",
    "months": [
        Month("7월", 68, 52, 12),
        Month("8월", 72, 56, 14),
        Month("9월", 78, 61, 15),
        Month("10월", 74, 58, 13),
        Month("11월", 88, 66, 18),
        Month("12월(예상)", 96, 72, 21, forecast=True),
    ],
    "alerts_title": "프로세스 병목 및 이상 징후",
    "alerts": [
        Alert(
            "여신 한도 초과 고객 발주 승인 대기",
            "(주)데모화장품 · 영업1팀 김담당",
            "₩4.85억",
            "yellow",
        ),
        Alert(
            "원지 입고 지연 (D+2)",
            "한국제지 · 마닐라 350g 788×1091 납기 변경 요청",
            "PO-4412",
            "red",
        ),
        Alert(
            "현금흐름 인사이트", "12월 말 예상 가용 현금 +18.4억 증가 전망", "분석 보기 →", "blue"
        ),
    ],
    "alerts_foot": ("자동 전표 매칭률", "97.8%"),
    "ledger_title": "통합 고객 발주 · 발주 및 회계 전표 원장",
    "ledger": [
        LedgerRow(
            "SO-20261126-001",
            "고객 발주",
            "(주)데모화장품",
            "칼라합지박스 세트 1,900개",
            12_350_000,
            "2026-11-26",
            "김담당",
            "생산 중",
            "blue",
        ),
        LedgerRow(
            "PO-4412",
            "발주",
            "한국제지",
            "마닐라 350g 788×1091 1,000매",
            1_800_000,
            "2026-11-27",
            "이구매",
            "입고 지연",
            "red",
        ),
        LedgerRow(
            "PO-4415",
            "외주 발주",
            "A코팅",
            "무광 코팅 1,000매",
            680_000,
            "2026-11-28",
            "이구매",
            "확약",
            "yellow",
        ),
        LedgerRow(
            "AR-20261130-014",
            "매출 전표",
            "(주)데모화장품",
            "11월 출하분 거래명세",
            8_420_000,
            "2026-11-30",
            "박관리",
            "전기 완료",
            "green",
        ),
        LedgerRow(
            "AP-20261130-022",
            "매입 전표",
            "한국제지",
            "11월 원지 매입",
            5_960_000,
            "2026-11-30",
            "박관리",
            "전기 완료",
            "green",
        ),
        LedgerRow(
            "SO-20261201-003",
            "고객 발주",
            "(주)샘플식품",
            "골판지박스 A형 5,000개",
            9_750_000,
            "2026-12-01",
            "최영업",
            "디자인 컨펌 대기",
            "yellow",
        ),
        LedgerRow(
            "PO-4418",
            "외주 발주",
            "B실크",
            "실크 인쇄 2,000매",
            1_120_000,
            "2026-12-02",
            "이구매",
            "회신 대기",
            "grey",
        ),
        LedgerRow(
            "SO-20261202-007",
            "고객 발주",
            "(주)샘플제약",
            "싸바리박스 800개",
            6_240_000,
            "2026-12-02",
            "김담당",
            "견적 확정",
            "blue",
        ),
        LedgerRow(
            "PO-4420",
            "발주",
            "D목형",
            "목형 MD000013 제작",
            450_000,
            "2026-12-03",
            "이구매",
            "확약",
            "yellow",
        ),
        LedgerRow(
            "AR-20261203-002",
            "매출 전표",
            "(주)샘플식품",
            "선금 청구",
            3_000_000,
            "2026-12-03",
            "박관리",
            "승인 대기",
            "orange",
        ),
        LedgerRow(
            "AP-20261203-009",
            "매입 전표",
            "A코팅",
            "11월 외주 코팅비",
            2_140_000,
            "2026-12-03",
            "박관리",
            "승인 대기",
            "orange",
        ),
        LedgerRow(
            "SO-20261204-001",
            "고객 발주",
            "(주)데모화장품",
            "칼라합지박스 재주문 3,000개",
            18_900_000,
            "2026-12-04",
            "김담당",
            "등록",
            "grey",
        ),
    ],
}


# ---------------------------------------------------------------- 그래프 좌표 (SVG)


def spark_points(values: tuple[float, ...], width: float = 84, height: float = 32) -> str:
    """선 그래프 점 'x,y x,y …' (위쪽이 큰 값)."""
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1
    step = width / (len(values) - 1)
    return " ".join(
        f"{i * step:.1f},{height - 2 - (v - lo) / span * (height - 4):.1f}"
        for i, v in enumerate(values)
    )


@dataclass(frozen=True)
class ChartGeom:
    width: int
    height: int
    bars: list[dict]
    line: str
    grid: list[tuple[float, str]]


def chart(months: list[Month], width: int = 900, height: int = 260) -> ChartGeom:
    """막대 2개(매출·원가) + 순현금흐름 선. 아래 28px는 월 이름 자리."""
    plot_h = height - 28
    top = max(max(m.sales, m.cost) for m in months) * 1.12
    slot = width / len(months)
    bw = min(28, slot / 5)
    bars, pts = [], []
    for i, m in enumerate(months):
        cx = slot * i + slot / 2
        hs, hc = m.sales / top * plot_h, m.cost / top * plot_h
        bars.append(
            {
                "m": m,
                "cx": cx,
                "sales": (cx - bw - 3, plot_h - hs, bw, hs),
                "cost": (cx + 3, plot_h - hc, bw, hc),
            }
        )
        pts.append(f"{cx:.1f},{plot_h - m.cash / top * plot_h:.1f}")
    grid = [(plot_h - plot_h * f, f"{top * f:.0f}") for f in (0.25, 0.5, 0.75)]
    return ChartGeom(width, height, bars, " ".join(pts), grid)
