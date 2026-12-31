"""운영 규칙값 (개발 계획 4.2: "결정 사항 제안값은 setting에 넣는다").

미결 사항은 데모 후 확정되므로 코드에 상수로 박지 않는다.
- 여기 `define()`으로 키·기본값(설계서 제안값)·근거 미결 번호를 등록한다.
- `setting` 테이블에 값이 있으면 그 값이 우선한다 (관리 화면에서 변경, 재배포 불필요).
- 값은 등록한 타입으로 검증한다 (pydantic TypeAdapter).

확정되면 기본값을 확정값으로 바꾸고 decision에 확정 내용을 적는다.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter
from sqlalchemy import Text, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core import audit
from app.core.db import AuditMixin, Base
from app.core.errors import BusinessError


class SettingRow(AuditMixin, Base):
    __tablename__ = "setting"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)  # 변경 사유·회의 결정 근거


@dataclass(frozen=True)
class SettingDef[T]:
    key: str
    type_: Any
    default: T
    label: str
    decision: str | None = None
    adapter: TypeAdapter[T] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "adapter", TypeAdapter(self.type_))
        self.adapter.validate_python(self.default)


REGISTRY: dict[str, SettingDef[Any]] = {}


def define[T](
    key: str, type_: Any, default: T, label: str, decision: str | None = None
) -> SettingDef[T]:
    if key in REGISTRY:
        raise ValueError(f"중복 설정 키: {key}")
    d = SettingDef(key, type_, default, label, decision)
    REGISTRY[key] = d
    return d


def get[T](db: Session, d: SettingDef[T]) -> T:
    row = db.get(SettingRow, d.key)
    if row is None:
        return d.default
    return d.adapter.validate_python(row.value)


def set_value[T](db: Session, d: SettingDef[T], value: T, note: str | None = None) -> None:
    value = d.adapter.validate_python(value)
    row = db.get(SettingRow, d.key) or SettingRow(key=d.key)
    row.value = d.adapter.dump_python(value, mode="json")
    row.note = note
    db.add(row)


def reset(db: Session, d: SettingDef[Any]) -> None:
    """DB 값을 지워 기본값으로 되돌린다."""
    if row := db.get(SettingRow, d.key):
        db.delete(row)


def dump(d: SettingDef[Any], value: Any) -> Any:
    """저장·비교용 JSON 값."""
    return d.adapter.dump_python(value, mode="json")


def change[T](
    db: Session, d: SettingDef[T], value: T, note: str, *, to_default: bool = False
) -> None:
    """관리 화면에서 바꾸기 (12/21): 사유 필수, 감사 기록(누가·이전 → 새 값·사유)."""
    note = note.strip()
    if not note:
        raise BusinessError("바꾸는 사유를 넣어 주세요.")
    before = dump(d, get(db, d))
    if to_default:
        if db.get(SettingRow, d.key) is None:
            raise BusinessError("이미 기본값이에요.")
        reset(db, d)
        value = d.default
    else:
        if dump(d, d.adapter.validate_python(value)) == before:
            raise BusinessError("바뀐 값이 없어요.")
        set_value(db, d, value, note)
    db.flush()
    audit.record(
        db,
        "reset" if to_default else "update",
        "setting",
        summary=d.key,  # 키가 글자라 entity_id 대신 여기에 둔다
        # before를 따로 주면 같은 값이 빠지므로 한 묶음으로 남긴다
        after={"from": before, "value": dump(d, value), "note": note, "default": to_default},
    )


def history(db: Session, d: SettingDef[Any], limit: int = 50) -> list[audit.AuditLog]:
    return list(
        db.scalars(
            select(audit.AuditLog)
            .where(audit.AuditLog.entity == "setting", audit.AuditLog.summary == d.key)
            .order_by(audit.AuditLog.id.desc())
            .limit(limit)
        )
    )


def all_values(db: Session) -> list[tuple[SettingDef[Any], Any, bool]]:
    """관리 화면용: (정의, 현재 값, 기본값에서 바뀌었는지)."""
    rows = {r.key: r for r in db.scalars(select(SettingRow))}
    out = []
    for key, d in sorted(REGISTRY.items()):
        if key in rows:
            out.append((d, d.adapter.validate_python(rows[key].value), True))
        else:
            out.append((d, d.default, False))
    return out


# ------------------------------------------------------------ 운영 규칙값 (설계서 22.2 제안값)

PLATE_LEAD_MINUTES = define(
    "plan.plate_lead_minutes", int, 120, "출력 리드타임(분): 인쇄 시작 전", "미결 8"
)
LAYOUT_PREP_LEAD_DAYS = define(
    "plan.layout_prep_lead_days",
    int,
    1,
    "출력 준비 기간(일): 디자인 컨펌 기한 = 인쇄 시작 − 출력 리드타임 − 이 일수",
    "v1.4 3.6 (가정값)",
)
PLATE_OS_LEAD_DAYS = define(
    "plan.plate_os_lead_days",
    int,
    1,
    "외부 출력(출력소) 납기 = 인쇄 예정일 − N일 (가정값, 11.3)",
    "확정 필요 (11.3)",
)
# 근무조 (12/16): 작업계획은 오늘 야간 · 내일 주간. 공정마다 다르면 기준정보 공정에서 바꾼다
SHIFT_DAY_START = define("plan.shift_day_start", str, "09:00", "주간 근무 시작 시각", "12/16 기본")
SHIFT_NIGHT_START = define(
    "plan.shift_night_start", str, "20:00", "야간 근무 시작 시각", "12/16 기본"
)
SHIFT_HOURS = define(
    "plan.shift_hours", int, 8, "근무조 기본 근무 시간(시간), 넘으면 추가근무로 표시", "12/16 기본"
)
PRINT_SHEETS_PER_HOUR = define(
    "plan.sheets_per_hour", int, 5000, "인쇄 속도 기본값(매/시), 설비에 값이 없을 때", "확정 필요"
)
MAKEREADY_MINUTES = define(
    "plan.makeready_minutes", int, 30, "인쇄 Job 전환 준비 시간(분)", "확정 필요"
)
PREP_BUFFER_DAYS = define(
    "plan.prep_buffer_days", Decimal, Decimal("0.5"), "입고 후 인쇄까지 준비 여유(일)", "미결 15"
)
REPLY_DEADLINE_DAYS = define(
    "purchase.reply_deadline_days", int, 0, "공급사 회신 기한(발주일 + N일, 0 = 당일)", "미결 14"
)
REPLY_CUTOFF_TIME = define(
    "purchase.reply_cutoff_time",
    str,
    "18:00",
    "회신 기한 마감 시각 (가정값, 미결 14 확정 시 함께 정함)",
    "미결 14",
)
ALLOCATION_BASIS = define(
    "costing.allocation_basis",
    Literal["area", "sheet", "quantity"],
    "sheet",
    "공동원가 배부 기준: sheet = 조 수 (같은 판 부속품 0), area = 단 면적 × 조, quantity = 수량",
    "12/11 확정 (조 수), 변경 검토 2.6",
)
PREP_COST_BILLING = define(
    "sales.prep_cost_billing",
    Literal["separate", "included"],
    "separate",
    "준비 비용(디자인·목형·판) 청구 방식 기본값",
    "미결 20",
)
PORTAL_PRICE_EXPOSURE = define(
    "portal.price_exposure",
    Literal["own", "none"],
    "own",
    "협력사 단가 노출 범위 (자기 단가만)",
    "미결 11",
)
PORTAL_MASK_CUSTOMER = define(
    "portal.mask_customer_name", bool, True, "직납 시 고객명 마스킹", "미결 12"
)
PORTAL_LOGIN_MAX_FAILURES = define(
    "portal.login_max_failures", int, 5, "포털 로그인 실패 잠금 횟수 (가정값)", "T3"
)
PORTAL_LOCK_MINUTES = define(
    "portal.login_lock_minutes", int, 30, "포털 로그인 잠금 시간(분) (가정값)", "T3"
)
# 내부 ERP도 외부(모바일)에서 접속하므로 같은 방식으로 잠근다 (12/16 운영 배포)
ERP_LOGIN_MAX_FAILURES = define(
    "auth.erp_login_max_failures", int, 5, "내부 ERP 로그인 실패 잠금 횟수 (가정값)", "운영 배포"
)
ERP_LOCK_MINUTES = define(
    "auth.erp_login_lock_minutes", int, 15, "내부 ERP 로그인 잠금 시간(분) (가정값)", "운영 배포"
)
YIELD_DECIMALS = define(
    "calc.yield_decimals",
    int | None,
    3,
    "누적 수율 반올림 자리수 (설계서 7.5 예시는 0.951로 계산, 없음 = 반올림 안 함)",
    "확정 필요 (7.5 예시 기준)",
)
DEFAULT_SPARE_SHEETS = define(
    "production.default_spare_sheets",
    int,
    1,
    "Job 기본 여분 시트(매, 기계 세팅용). Job마다 바꿀 수 있음",
    "확정 필요 (7.5 예시 기준)",
)
QUOTE_MARGIN_RATE = define(
    "sales.quote_margin_rate",
    Decimal,
    Decimal("0.20"),
    "견적 목표 마진율 기본값 (가정값, 견적마다 바꿀 수 있음)",
    "확정 필요 (실제 견적 검산, 진행 계획 6.1)",
)
# 디자인 의뢰 제출 시 필수 칸 (설계 v1.4 3.8). 품목 칸 이름을 쉼표로
REQUEST_REQUIRED_F = define(
    "sales.request_required_f",
    str,
    "name, production_type, length, width, height, base_sheet_item_id, print_method, front_colors",
    "디자인 의뢰 제출 필수 칸 (완제품)",
    "v1.4 3.8 안",
)
REQUEST_REQUIRED_I = define(
    "sales.request_required_i",
    str,
    "name, base_sheet_item_id, print_method",
    "디자인 의뢰 제출 필수 칸 (구성품)",
    "v1.4 3.8 안",
)
QUOTE_PLATE_STOP_DAYS = define(
    "sales.quote_plate_stop_days",
    int,
    30,
    "견적 유효 기한이 지나고 이 날수가 지나면 그 견적의 견적 판을 중지 (실주는 바로). "
    "목형·판을 발주했거나 다른 곳에서 쓰는 판은 그대로",
    "12/24 판 대장 확인 5",
)
REQUEST_REQUIRE_DUE = define(
    "sales.request_require_due", bool, True, "디자인 의뢰 제출 시 희망 납기 필수", "v1.4 3.8 안"
)
ADJUST_SALES_APPROVAL = define(
    "production.adjust_sales_approval",
    bool,
    True,
    "생산 확정 뒤 외주 변경(외주↔자체·외주처 변경)을 영업이 승인. "
    "끄면 생산관리가 바로 바꾸고 영업에 알림",
    "12/24 결정 2",
)
DIRECT_TO_OUTSOURCER = define(
    "material.direct_to_outsourcer",
    bool,
    True,
    "첫 시트 공정(인쇄 등)이 외주면 원지·원단을 그 외주처로 직납 발주",
    "2.1, 14.3",
)
SABARI_BOARD_SUPPLY = define(
    "masterdata.sabari_board_supply",
    Literal["partner", "company"],
    "partner",
    "싸바리 보드 조달 기본값 (외주사 조달 / 사급)",
    "v1.4 3.1",
)
RESIN_PLATE_SUPPLY = define(
    "masterdata.resin_plate_supply",
    Literal["company", "partner"],
    "company",
    "원단 외주 인쇄 수지판 조달 기본값 (회사 공급 / 외주사 직접)",
    "v1.4 3.1",
)
ROUTING_LOCK_AT = define(
    "masterdata.routing_lock_at",
    Literal["job", "die_order"],
    "job",
    "판 공정 잠금 시점: job = 그 판으로 생산 오더(Job)를 만들면 / "
    "die_order = 그 판의 목형을 발주하면 (품목 공정은 늘 Job 뒤 잠금)",
    "12/28 결정: 기본 Job",
)
DIE_COST_OPTION = define(
    "production.die_cost_option",
    Literal["charge", "company", "asset", "dispose"],
    "company",
    "발주서 무산 시 목형비 처리 기본값 (고객 청구 / 회사 부담 / 자산 보유 / 폐기)",
    "v1.4 3.11 · 7장 4",
)
PREORDER_LEFTOVER = define(
    "purchase.preorder_leftover",
    Literal["stock", "loss"],
    "stock",
    "선발주하고 남은 원지·원단 처리 기본값 (고객 재고 / 그달 손실). 건별로 바꿀 수 있음",
    "v1.4 3.10",
)
QUOTE_TIERS = define(
    "sales.quote_tiers",
    str,
    "1000, 5000, 10000",
    "견적 수량 구간 기본값 (견적마다 바꿀 수 있음, 견적 화면 칸 3개)",
    "확정 필요 (13.1 예시값)",
)
QUOTE_FREIGHT = define(
    "sales.quote_freight",
    Decimal,
    Decimal("50000"),
    "견적 안 운송비 기본값(원, 수량 구간마다 한 번, 안마다 바꿀 수 있음)",
    "가정값 (12/30)",
)
QUOTE_CARTON_PRICE = define(
    "sales.quote_carton_price",
    Decimal,
    Decimal("550"),
    "견적 카톤(포장 박스) 1개 단가 처음 값(원, 견적마다 바꿀 수 있음)",
    "box_cals 값 (12/31)",
)
DOUBLE_LAMI_RATE = define(
    "sales.double_lami_rate",
    str,
    "135/99",
    "양면합지 2차 단가 할증 (양면 단가에 곱함)",
    "box_cals 값 (12/31)",
)
DOUBLE_LAMI_SETUP = define(
    "sales.double_lami_setup",
    Decimal,
    Decimal("20000"),
    "양면합지 최소 금액에 더하는 공임(원)",
    "box_cals 값 (12/31)",
)
HAND_GLUE_OVER = define(
    "sales.hand_glue_over",
    Decimal,
    Decimal("500"),
    "B형 박스에서 장+폭이 이보다 크면 수접을 권함(mm)",
    "box_cals 값 (12/31)",
)
QUOTE_VALID_DAYS = define(
    "sales.quote_valid_days", int, 30, "견적 유효 기간(일) (가정값)", "확정 필요"
)
DESIGN_CONFIRM_LEAD_DAYS = define(
    "sales.design_confirm_lead_days",
    int,
    10,
    "디자인 컨펌 대기 경고: 희망 납기 − 생산 리드타임(일) 이 다가오면 경고 (가정값)",
    "확정 필요 (10.2)",
)
DESIGN_FILE_MAX_MB = define(
    "design.file_max_mb",
    int,
    200,
    "디자인 파일(고객 파일·디자인 파일·후가공 금형 파일) 한 파일의 최대 크기(MB)",
    "12/25 디자인 메뉴 정리 확인 7",
)
DESIGN_WARN_BEFORE_DAYS = define(
    "sales.design_warn_before_days", int, 3, "컨펌 기한 며칠 전부터 경고할지 (가정값)", "확정 필요"
)
ORDER_RISK_DAYS = define(
    "sales.order_risk_days",
    int,
    14,
    "납기 위험: 확정 전 발주서의 납기가 N일 안이면 위험 표시 (가정값, M3 편성 가능일로 대체)",
    "확정 필요 (14.4)",
)
PRODUCTION_LEAD_DAYS = define(
    "purchase.production_lead_days",
    int,
    7,
    "요청 입고일 = 발주서 납기 − 생산 리드타임(일) (가정값, 14.3)",
    "확정 필요 (14.3)",
)
AFTER_PRINT_LEAD_DAYS = define(
    "production.after_print_lead_days",
    int,
    3,
    "예상 완료일 = 편성 가능일 + 인쇄 이후 표준 리드타임(일) (가정값, 14.4)",
    "확정 필요 (14.4)",
)
NOTIFY_MAX_ATTEMPTS = define("notify.max_attempts", int, 3, "알림 발송 재시도 횟수", None)
NOTIFY_KEEP_DAYS = define(
    "notify.keep_days",
    Annotated[int, Field(ge=1)],
    90,
    "읽은 알림 보관 기간(일), 지나면 지움",
    "12/21 기본",
)


# ------------------------------------------------------------ 시스템 현황 (12/23 묶음 3)
_POS = Annotated[int, Field(ge=1)]
SYSTEM_JOB_KEEP_DAYS = define(
    "system.job_keep_days", _POS, 14, "끝난 자동 작업 기록 보관 기간(일), 지나면 지움", "12/23 기본"
)
SYSTEM_ERROR_KEEP_DAYS = define(
    "system.error_keep_days", _POS, 180, "오류 기록 보관 기간(일), 지나면 지움", "12/23 기본"
)
SYSTEM_SESSION_KEEP_DAYS = define(
    "system.session_keep_days",
    _POS,
    30,
    "끝난 로그인 세션 보관 기간(일), 지나면 지움",
    "12/23 기본",
)
SYSTEM_BACKUP_HOURS = define(
    "system.backup_hours", _POS, 26, "마지막 백업이 이 시간보다 오래되면 주의", "12/23 기본"
)
SYSTEM_COPY_HOURS = define(
    "system.copy_hours",
    _POS,
    72,
    "서버 밖(개발 PC) 백업 복사가 이 시간보다 오래되면 주의 (주말에 PC가 꺼져 있을 수 있음)",
    "12/23 기본",
)
SYSTEM_DISK_WARN_PCT = define(
    "system.disk_warn_pct",
    Annotated[int, Field(ge=1, le=90)],
    20,
    "디스크 남은 용량이 이 %보다 적으면 주의",
    "12/23 기본",
)
SYSTEM_LOGIN_FAIL_WARN = define(
    "system.login_fail_warn",
    _POS,
    20,
    "최근 1시간 로그인 실패가 이 횟수 이상이면 주의",
    "12/23 기본",
)


# ------------------------------------------------------------ 회사 정보 (거래명세서·청구서·견적서)

COMPANY_NAME = define("company.name", str, "(주)좋은상자", "회사명 (인쇄 문서 공급자)", None)
COMPANY_BIZ_NO = define("company.biz_no", str, "", "사업자등록번호", "입력 필요")
COMPANY_CEO = define("company.ceo", str, "", "대표자", "입력 필요")
COMPANY_ADDRESS = define("company.address", str, "", "사업장 주소", "입력 필요")
COMPANY_PHONE = define("company.phone", str, "", "대표 전화·팩스", "입력 필요")


def company(db: Session) -> dict[str, str]:
    """인쇄 문서의 공급자 칸. 운영 설정에서 바꾼다."""
    return {
        "name": get(db, COMPANY_NAME),
        "biz_no": get(db, COMPANY_BIZ_NO),
        "ceo": get(db, COMPANY_CEO),
        "address": get(db, COMPANY_ADDRESS),
        "phone": get(db, COMPANY_PHONE),
    }
