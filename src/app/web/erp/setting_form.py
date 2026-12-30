"""운영 설정 변경 화면 (12/21): 설정마다 입력 칸 모양, 보기 문구, 넣을 수 있는 값.

값의 타입·기본값은 core/setting.py, 화면에서 막을 것(범위·형식)은 여기에 둔다.
잘못 넣으면 업무가 멈추는 값(시각 형식, 0분 만료 등)을 저장 전에 거른다.
"""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import time
from decimal import Decimal, InvalidOperation
from typing import Any, get_args

from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.calc import quote as quote_calc
from app.core import setting
from app.core.errors import BusinessError
from app.core.setting import SettingDef
from app.domain.masterdata import rules as md_rules
from app.domain.production import rules as prod_rules

GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("회사 정보", ("company",)),
    ("영업", ("sales",)),
    ("디자인", ("design",)),
    ("기준정보", ("masterdata",)),
    ("자재 구매", ("purchase", "material")),
    ("생산 계획", ("plan",)),
    ("생산", ("production", "calc")),
    ("원가", ("costing",)),
    ("진행 현황·알림", ("progress", "notify")),
    ("협력사 포털", ("portal",)),
    ("로그인·보안", ("auth",)),
    ("시스템 현황", ("system",)),
)


@dataclass(frozen=True)
class Hint:
    lo: Decimal | int = 0
    hi: Decimal | int | None = None
    choices: dict[str, str] = field(default_factory=dict)  # 고르는 값 → 문구 (dict 설정은 칸 이름)
    multi: bool = False  # 쉼표로 이어 저장하는 여러 개 고르기
    time: bool = False
    check: Callable[[str], str] | None = None  # 글자 값 검사, 정리한 값을 돌려준다
    required: bool = True
    empty: str = "—"  # 빈 값 문구
    help: str = ""
    caution: str = ""  # 저장 전 확인 창에 덧붙일 말


def _times(text: str) -> str:
    out = set()
    for part in split(text):
        out.add(_time(part))
    return ",".join(sorted(out))


def _time(text: str) -> str:
    if not re.fullmatch(r"\d{1,2}:\d{2}", text):
        raise ValueError(f"시각은 09:00처럼 넣어 주세요: {text}")
    h, m = text.split(":")
    if int(h) > 23 or int(m) > 59:
        raise ValueError(f"없는 시각이에요: {text}")
    return f"{time(int(h), int(m)):%H:%M}"


def _tiers(text: str) -> str:
    return ", ".join(str(n) for n in quote_calc.parse_tiers(text))


def split(text: str) -> list[str]:
    return [p.strip() for p in text.split(",") if p.strip()]


# 디자인 의뢰 제출 필수 칸으로 고를 수 있는 품목 칸
_REQUEST_F = (
    "name", "production_type", "length", "width", "height", "base_sheet_item_id",
    "base_liner_item_id", "sheet_length", "sheet_width", "print_method", "front_colors",
    "back_colors", "coating", "bundle_qty",
)  # fmt: skip
_REQUEST_I = (
    "name", "base_sheet_item_id", "sheet_length", "sheet_width", "print_method", "front_colors",
    "back_colors", "coating",
)  # fmt: skip


def _fields(names: tuple[str, ...]) -> dict[str, str]:
    return {n: md_rules.FIELD_LABELS[n] for n in names}


_OPTIONAL = Hint(required=False, empty="입력 필요")
_SUPPLY = {"company": "회사 공급", "partner": "외주사 조달"}

HINTS: dict[str, Hint] = {
    "company.name": Hint(help="거래명세서·청구서·견적서의 공급자 칸에 나와요."),
    "company.biz_no": _OPTIONAL,
    "company.ceo": _OPTIONAL,
    "company.address": _OPTIONAL,
    "company.phone": _OPTIONAL,
    "sales.prep_cost_billing": Hint(
        choices={"separate": "별도 청구", "included": "단가에 포함"},
    ),
    "sales.quote_margin_rate": Hint(hi=Decimal("0.9"), help="비율로 넣어요. 0.20 = 20%"),
    "sales.quote_tiers": Hint(
        check=_tiers, help="쉼표로 구분해요. 견적 화면은 앞 3개. 예: 1000, 5000, 10000"
    ),
    "sales.quote_valid_days": Hint(lo=1, hi=365),
    "sales.request_required_f": Hint(
        choices=_fields(_REQUEST_F), multi=True, required=False, empty="없음"
    ),
    "sales.request_required_i": Hint(
        choices=_fields(_REQUEST_I), multi=True, required=False, empty="없음"
    ),
    "masterdata.sabari_board_supply": Hint(
        choices={"partner": "외주사 조달", "company": "사급 (회사 공급)"}
    ),
    "masterdata.resin_plate_supply": Hint(choices=_SUPPLY),
    "masterdata.routing_lock_at": Hint(
        choices={"job": "생산 오더(Job)를 만들면", "die_order": "목형을 발주하면"}
    ),
    "purchase.reply_cutoff_time": Hint(time=True),
    "purchase.preorder_leftover": Hint(choices={"stock": "고객 재고", "loss": "그달 손실"}),
    "plan.shift_day_start": Hint(time=True),
    "plan.shift_night_start": Hint(time=True),
    "plan.shift_hours": Hint(lo=1, hi=24),
    "plan.sheets_per_hour": Hint(lo=1),
    "plan.release_times": Hint(
        check=_times,
        help="쉼표로 구분해요. 예: 11:00,15:00",
        caution="오늘 이미 지난 시각을 새로 넣으면 저장하고 곧 생산 확정이 한 번 실행돼요.",
    ),
    "production.plate_type_default": Hint(choices={"CTP": "CTP", "PS": "PS"}),
    "production.die_cost_option": Hint(choices=dict(prod_rules.COST_OPTION)),
    "calc.yield_decimals": Hint(
        hi=6, required=False, empty="반올림 안 함", help="비우면 반올림하지 않아요."
    ),
    "costing.allocation_basis": Hint(
        choices={"sheet": "조 수", "area": "단 면적 × 조", "quantity": "수량"}
    ),
    "progress.stage_days": Hint(
        choices={
            "design": "디자인 확정",
            "die": "목형 확정",
            "order": "생산 확정",
            "material": "자재 입고",
            "production": "생산 완료",
            "ship": "출하",
        },
        hi=365,
        help="납기 며칠 전까지 끝나야 하는지 넣어요. 비운 단계는 지연을 표시하지 않아요.",
    ),
    "notify.max_attempts": Hint(lo=1, hi=10),
    "notify.keep_days": Hint(lo=1),
    "system.job_keep_days": Hint(lo=1, hi=365),
    "system.error_keep_days": Hint(lo=7, hi=3650),
    "system.session_keep_days": Hint(lo=1, hi=365),
    "system.backup_hours": Hint(lo=1, hi=24 * 14),
    "system.copy_hours": Hint(lo=1, hi=24 * 30),
    "system.disk_warn_pct": Hint(lo=1, hi=90),
    "system.login_fail_warn": Hint(lo=1),
    "portal.price_exposure": Hint(choices={"own": "자기 단가만 보임", "none": "안 보임"}),
    "portal.login_max_failures": Hint(lo=3, hi=20),
    "portal.login_lock_minutes": Hint(lo=1, hi=1440),
    "auth.erp_login_max_failures": Hint(lo=3, hi=20),
    "auth.erp_login_lock_minutes": Hint(lo=1, hi=1440),
    "auth.erp_idle_minutes": Hint(
        lo=10, hi=1440, caution="줄이면 그 시간 넘게 쓰지 않은 사람은 바로 로그아웃돼요."
    ),
    "auth.portal_idle_minutes": Hint(
        lo=10, hi=1440, caution="줄이면 그 시간 넘게 쓰지 않은 협력사는 바로 로그아웃돼요."
    ),
    "auth.session_max_hours": Hint(lo=1, hi=168),
}


def hint(d: SettingDef[Any]) -> Hint:
    return HINTS.get(d.key, Hint())


def kind(d: SettingDef[Any]) -> str:
    """입력 칸 종류: bool · map · multi · choice · time · number · text."""
    h = hint(d)
    if isinstance(d.default, bool):
        return "bool"
    if isinstance(d.default, dict):
        return "map"
    if h.multi:
        return "multi"
    if h.choices:
        return "choice"
    if h.time:
        return "time"
    return "number" if isinstance(d.default, int | Decimal) else "text"


def show(d: SettingDef[Any], value: Any) -> str:
    """화면에 보일 값."""
    h, k = hint(d), kind(d)
    if value is None or value == "":
        return h.empty
    if k == "bool":
        return "켬" if value else "끔"
    if k == "map":
        return " · ".join(f"{v} {value[c]}" for c, v in h.choices.items() if c in value)
    if k == "multi":
        return ", ".join(h.choices.get(c, c) for c in split(value))
    if k == "choice":
        return h.choices.get(value, str(value))
    return str(value)


def grouped(db: Session) -> list[tuple[str, list[tuple[SettingDef[Any], Any, bool]]]]:
    rows = setting.all_values(db)
    return [(g, [r for r in rows if r[0].key.split(".")[0] in prefixes]) for g, prefixes in GROUPS]


def token(d: SettingDef[Any], value: Any) -> str:
    """화면을 연 뒤 다른 사람이 바꿨는지 보는 값."""
    text = json.dumps(setting.dump(d, value), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _number(d: SettingDef[Any], text: str, name: str = "값") -> int | Decimal:
    h = hint(d)
    whole = not isinstance(d.default, Decimal)
    try:
        n = Decimal(text.replace(",", ""))
    except InvalidOperation:
        raise BusinessError(f"{name}은(는) 숫자로 넣어 주세요.") from None
    if not n.is_finite() or (whole and n != n.to_integral_value()):
        raise BusinessError(f"{name}은(는) {'정수' if whole else '숫자'}로 넣어 주세요.")
    if n < h.lo:
        raise BusinessError(f"{name}은(는) {h.lo} 이상이어야 해요.")
    if n > (h.hi if h.hi is not None else 1_000_000):
        raise BusinessError(f"{name}은(는) {h.hi or 1_000_000} 이하여야 해요.")
    return int(n) if whole else n


def parse(d: SettingDef[Any], form: FormData) -> Any:
    """폼 값 → 설정 값. 넣을 수 없는 값이면 BusinessError."""
    h, k = hint(d), kind(d)
    if k == "map":
        out = {}
        for c, label in h.choices.items():
            if text := str(form.get(f"value.{c}") or "").strip():
                out[c] = _number(d, text, label)
        return out
    if k == "multi":
        picked = {str(v) for v in form.getlist("value")}
        return ", ".join(c for c in h.choices if c in picked)
    text = str(form.get("value") or "").strip()
    if not text:
        if h.required:
            raise BusinessError("값을 넣어 주세요.")
        return None if k == "number" else ""
    if k == "bool":
        if text not in ("on", "off"):
            raise BusinessError("켬·끔 중에서 골라 주세요.")
        return text == "on"
    if k == "choice":
        if text not in h.choices:
            raise BusinessError("목록에 있는 값을 골라 주세요.")
        return text
    if k == "number":
        return _number(d, text)
    check = _time if k == "time" else h.check
    try:
        return check(text) if check else text
    except ValueError as e:
        raise BusinessError(str(e)) from e


def literal_values(d: SettingDef[Any]) -> tuple[Any, ...]:
    """Literal 설정이 받을 수 있는 값 (문구 빠짐 검사용)."""
    return () if isinstance(d.type_, type) else get_args(d.type_)
