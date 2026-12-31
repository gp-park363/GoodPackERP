"""채번 (개발 계획 4.1, 설계서 3.2·7·8·15장).

코드·번호 형식은 **아직 확정 전**이다 (미결 27 기준 코드: 1차 12/11 → 동결 12/30,
미결 28 업무 번호: 1차 12/18 → 모듈별 동결). 그래서

- 형식은 코드가 아니라 데이터다. `DEFAULT_FORMATS`는 설계서 안이고,
  `number_format` 테이블에 같은 scope 행이 있으면 그 값이 우선한다 (재배포 없이 변경).
- 형식은 Python format 문자열이다. 예: ``SO-{date:%Y%m%d}-{seq:03d}``.
  ``seq_key``는 일련번호가 1부터 다시 시작하는 단위다. 예: ``{date:%Y%m%d}`` → 날짜마다.
- 일련은 `number_sequence(scope, key)` 행을 잠그고 올린다 (같은 트랜잭션이 끝날 때까지 직렬화).
  트랜잭션이 롤백되면 일련도 되돌아가 번호가 비지 않는다.
- 테이블 간 연결은 내부 ID로 하므로, 형식이 바뀌면 code 컬럼만 다시 채번하면 된다 (리스크 D2).
"""

import re
from dataclasses import dataclass
from datetime import date
from string import Formatter
from typing import Any

from sqlalchemy import BigInteger, Text, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core import clock
from app.core.db import AuditMixin, Base

# ---------------------------------------------------------------- 모델


class NumberSequence(Base):
    __tablename__ = "number_sequence"

    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    last_value: Mapped[int] = mapped_column(BigInteger, nullable=False)


class NumberFormatRow(AuditMixin, Base):
    """기본 형식을 덮어쓰는 운영 형식. 행이 없으면 DEFAULT_FORMATS를 쓴다."""

    __tablename__ = "number_format"

    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    pattern: Mapped[str] = mapped_column(Text, nullable=False)
    seq_key: Mapped[str] = mapped_column(Text, nullable=False, default="")
    note: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------- 형식


class NumberingError(Exception):
    pass


@dataclass(frozen=True)
class NumberFormat:
    pattern: str
    seq_key: str = ""
    label: str = ""
    decision: str | None = None  # 근거 미결 번호 (확정되면 None 또는 확정일)

    def fields(self) -> set[str]:
        return _fields(self.pattern)


# 설계서 안 (확정 전). 바뀌면 이 표 또는 number_format 테이블만 고친다.
DEFAULT_FORMATS: dict[str, NumberFormat] = {
    # ---- 기준 코드 (설계서 3.2, 미결 27)
    # 원지 = 지종 + 평량, 원단 = 지종(지종배합) + 골유형 (12/20). 장·폭은 코드에 넣지 않고
    # 재고·발주 줄에 따로 둔다 (masterdata.sheet_size). 골유형은 2자리: 코드표에 1자리(B)로
    # 넣으면 뒤에 0을 채운다 (12/23). 골은 B → FB (12/31)
    "item.P": NumberFormat("P{paper:3}{gsm:03d}", label="원지", decision="12/20 결정"),
    "item.S": NumberFormat("S{mix:3}{flute:2}", label="원단", decision="12/20 결정"),
    "item.R": NumberFormat(
        "R{category:2}{seq:04d}", "R{category}", label="부자재", decision="미결 27"
    ),
    "item.A": NumberFormat(
        "A{category:2}{seq:04d}", "A{category}", label="부속품", decision="미결 27"
    ),
    # 완제품·구성품: 분류 + 고객 5 + 고객별 일련 5 + 리비전 2 = 13자리 (변경 검토 2.1, 12/11)
    "item.I": NumberFormat(
        "I{customer}{seq:05d}{rev:02d}", "I{customer}", label="구성품", decision="12/11 확정"
    ),
    "item.F": NumberFormat(
        "F{customer}{seq:05d}{rev:02d}", "F{customer}", label="완제품", decision="12/11 확정"
    ),
    # 목형 ID 등: 구분 + 일련 6. 고객 자리를 넣지 않는다 (변경 검토 2.8, 범용 목형 N12 해소)
    "asset": NumberFormat("{kind:2}{seq:06d}", "{kind}", label="금형·판", decision="12/11 확정"),
    # 설비 ID (12/17): 목형과 같은 기준, 설비 구분 + 일련 6
    "equipment": NumberFormat("{kind:2}{seq:06d}", "{kind}", label="설비", decision="12/17 확정"),
    "layout": NumberFormat(
        "L{customer}{seq:04d}{ver:02d}", "L{customer}", label="판 구성", decision="12/11 확정"
    ),
    # 칼선 (12/29 흐름 개편): 판과 같은 모양, 앞 글자 K
    "dieline": NumberFormat(
        "K{customer}{seq:04d}{ver:02d}", "K{customer}", label="칼선", decision="12/29 확정"
    ),
    # 디자인 버전: 앞 2 = 업체 공급 데이터, 뒤 2 = 내부 수정 (변경 검토 2.7)
    "design": NumberFormat(
        "{item_code}-D{vendor:02d}-{edit:02d}", label="디자인 버전", decision="12/11 확정"
    ),
    # 고객코드 5자리 (미결 3 종결, 변경 검토 2.1)
    "customer": NumberFormat("{seq:05d}", "customer", label="고객", decision="12/11 확정"),
    "partner": NumberFormat("V{seq:04d}", "partner", label="협력사", decision="미결 27"),
    # ---- 업무 번호 (설계서 7·8·15장, 미결 28)
    "quote": NumberFormat(
        "QT-{date:%Y%m%d}-{seq:03d}", "{date:%Y%m%d}", label="견적", decision="미결 28"
    ),
    "design_request": NumberFormat(
        "DR-{date:%Y%m%d}-{seq:03d}", "{date:%Y%m%d}", label="디자인 의뢰", decision="미결 28"
    ),
    "die_request": NumberFormat(
        "MR-{date:%Y%m%d}-{seq:03d}", "{date:%Y%m%d}", label="목형 의뢰", decision="12/24 확정"
    ),
    "sales_order": NumberFormat(
        "SO-{date:%Y%m%d}-{seq:03d}", "{date:%Y%m%d}", label="발주서", decision="미결 28"
    ),
    "job": NumberFormat("{order_no}-J{seq:02d}", "{order_no}", label="Job", decision="미결 28"),
    "piece_lot": NumberFormat(
        "{job_no}-S{seq:02d}", "{job_no}", label="개체 Lot", decision="미결 28"
    ),
    "work_order": NumberFormat(
        "{parent_no}-{routing_seq:03d}", label="작업지시(공정 순번)", decision="미결 28"
    ),
    "prep_task": NumberFormat("{job_no}-{task_code}", label="준비 작업", decision="미결 28"),
    "purchase_order": NumberFormat(
        "PO-{date:%Y%m%d}-{seq:03d}", "{date:%Y%m%d}", label="발주", decision="미결 28"
    ),
    "outsource_order": NumberFormat(
        "OS-{date:%Y%m%d}-{seq:03d}", "{date:%Y%m%d}", label="외주 발주", decision="미결 28"
    ),
    "lot": NumberFormat(
        "LT-{date:%Y%m%d}-{seq:04d}", "{date:%Y%m%d}", label="자재 Lot", decision="미결 28"
    ),
    "shipment": NumberFormat(
        "SH-{date:%Y%m%d}-{seq:03d}", "{date:%Y%m%d}", label="출하", decision="미결 28"
    ),
}

_SEQ_WIDTH = re.compile(r"^0?(\d+)d$")

# 형식 안 {이름}의 뜻 (운영 설정 번호 형식 화면에 보여 준다, 12/23)
FIELD_LABELS: dict[str, str] = {
    "paper": "원지 지종 코드",
    "gsm": "평량(g)",
    "mix": "원단 지종(지종배합) 코드",
    "flute": "골유형 코드",
    "category": "부자재·부속품 분류 코드",
    "customer": "고객 코드 5자리",
    "seq": "일련번호 (일련 단위마다 1부터)",
    "rev": "리비전 (사양이 바뀐 차수)",
    "kind": "금형·판 / 설비 구분 코드",
    "ver": "판 구성 버전",
    "item_code": "품목 코드",
    "vendor": "업체가 준 디자인 데이터 차수",
    "edit": "사내 디자인 수정 차수",
    "date": "날짜",
    "order_no": "발주서 번호",
    "job_no": "Job 번호",
    "parent_no": "상위 번호 (Job·개체 Lot)",
    "routing_seq": "공정 순번",
    "task_code": "준비 작업 코드",
}

# 형식 지정(:뒤)의 뜻
SPEC_LABELS: list[tuple[str, str]] = [
    ("{이름}", "값을 그대로 넣어요 (자리수 제한 없음)"),
    ("{이름:3}", "글자 3자리 (꼭 3자리여야 해요)"),
    ("{이름:03d}", "숫자 3자리, 모자라면 앞을 0으로 채워요 (7 → 007)"),
    ("{date:%Y%m%d}", "날짜 연월일 8자리 (20261223)"),
    ("일련 단위", "이 값이 같은 번호끼리 일련을 이어 가요. 바뀌면 1부터 다시"),
]


def text_width(fmt: NumberFormat, name: str) -> int | None:
    """형식 안 글자 칸의 자리수 ({mix:3} → 3). 자리수를 정하지 않았으면 None."""
    for _, n, spec, _ in Formatter().parse(fmt.pattern):
        if n == name and spec and spec.isdigit():
            return int(spec)
    return None


def field_labels(fmt: NumberFormat) -> list[tuple[str, str]]:
    """형식에 쓰인 {이름}과 뜻 (형식에 나온 순서)."""
    seen: list[str] = []
    for _, name, _, _ in Formatter().parse(fmt.pattern):
        if name and name not in seen:
            seen.append(name)
    return [(n, FIELD_LABELS.get(n, "")) for n in seen]


def _fields(pattern: str) -> set[str]:
    names: set[str] = set()
    for _, name, spec, conv in Formatter().parse(pattern):
        if name is None:
            continue
        if not name.isidentifier():
            raise NumberingError(f"형식 필드는 이름만 쓸 수 있어요: {{{name}}}")
        if conv:
            raise NumberingError(f"형식 변환(!{conv})은 쓸 수 없어요")
        if spec and "{" in spec:
            raise NumberingError("형식 지정 안에 필드를 넣을 수 없어요")
        names.add(name)
    return names


def _seq_width(pattern: str) -> int | None:
    for _, name, spec, _ in Formatter().parse(pattern):
        if name == "seq" and spec and (m := _SEQ_WIDTH.match(spec)):
            return int(m.group(1))
    return None


def validate(fmt: NumberFormat) -> None:
    """형식 저장 전 검사 (관리 화면에서 사용)."""
    fields = fmt.fields()
    key_fields = _fields(fmt.seq_key)
    if "seq" in key_fields:
        raise NumberingError("일련 단위(seq_key)에는 {seq}를 넣을 수 없어요")
    if "seq" in fields and not fmt.seq_key:
        raise NumberingError("일련을 쓰는 형식은 일련 단위(seq_key)가 필요해요")


def render(fmt: NumberFormat, **ctx: Any) -> str:
    """일련을 소비하지 않고 형식만 적용한다 (seq를 직접 넘기는 경우: 리비전 올리기 등)."""
    missing = fmt.fields() - ctx.keys()
    if missing:
        raise NumberingError(f"번호를 만들 값이 부족해요: {', '.join(sorted(missing))}")
    width = _seq_width(fmt.pattern)
    if width and "seq" in ctx and len(str(ctx["seq"])) > width:
        raise NumberingError(
            f"일련이 자리수({width})를 넘었어요: {ctx['seq']}. 번호 형식 자리수를 늘려야 해요."
        )
    try:
        code = fmt.pattern.format(**ctx)
    except (ValueError, TypeError) as e:
        raise NumberingError(f"번호 형식을 적용할 수 없어요: {e}") from e
    _check_fixed_width(fmt, ctx, code)
    return code


def _check_fixed_width(fmt: NumberFormat, ctx: dict[str, Any], code: str) -> None:
    """문자 필드 자리수(예: {paper:3})는 짧으면 공백이 채워지고 길면 그대로 길어지므로 막는다."""
    for _, name, spec, _ in Formatter().parse(fmt.pattern):
        if (
            name
            and spec
            and spec.isdigit()
            and isinstance(ctx.get(name), str)
            and len(ctx[name]) != int(spec)
        ):
            raise NumberingError(f"{name} 값은 {spec}자리여야 해요: {ctx[name]!r} ({code})")


def parse(fmt: NumberFormat, code: str) -> dict[str, str]:
    """번호를 형식에 맞춰 나눈다. 맞지 않으면 NumberingError.

    이미 매긴 코드를 이관할 때(J26) 일련·리비전을 알아내고, 코드가 고객·구조와 맞는지 확인한다.
    """
    regex = ["^"]
    for literal, name, spec, _ in Formatter().parse(fmt.pattern):
        regex.append(re.escape(literal))
        if name is None:
            continue
        if spec and (m := _SEQ_WIDTH.match(spec)):
            part = rf"\d{{{m.group(1)}}}"
        elif spec and spec.isdigit():
            part = rf".{{{spec}}}"
        elif name == "date" and spec:
            part = r"\d{" + str(len(date(2000, 1, 1).strftime(spec))) + "}"
        else:
            part = r".+?"
        regex.append(f"(?P<{name}>{part})")
    regex.append("$")
    m = re.match("".join(regex), code)
    if m is None:
        raise NumberingError(f"번호 형식({fmt.pattern})에 맞지 않아요: {code}")
    return m.groupdict()


# ---------------------------------------------------------------- 서비스


def get_format(db: Session, scope: str) -> NumberFormat:
    row = db.get(NumberFormatRow, scope)
    default = DEFAULT_FORMATS.get(scope)
    if row is not None:
        return NumberFormat(
            row.pattern,
            row.seq_key,
            label=default.label if default else scope,
            decision=row.note,
        )
    if default is None:
        raise NumberingError(f"번호 형식이 없어요: {scope}")
    return default


def next_value(db: Session, scope: str, key: str) -> int:
    stmt = (
        insert(NumberSequence)
        .values(scope=scope, key=key, last_value=1)
        .on_conflict_do_update(
            index_elements=[NumberSequence.scope, NumberSequence.key],
            set_={"last_value": NumberSequence.last_value + 1},
        )
        .returning(NumberSequence.last_value)
    )
    return db.execute(stmt).scalar_one()


def allocate(db: Session, scope: str, **ctx: Any) -> tuple[str, int | None]:
    """번호와 쓴 일련을 돌려준다. 형식에 {seq}가 있고 ctx에 seq가 없으면 일련을 하나 소비한다.

    {date}를 쓰는 형식에 date를 안 넘기면 오늘(업무 시간대) 날짜를 쓴다.
    일련을 기억해 두면 리비전·버전을 올릴 때 같은 일련으로 다시 만들 수 있다.
    """
    fmt = get_format(db, scope)
    fields = fmt.fields() | _fields(fmt.seq_key)
    if "date" in fields and "date" not in ctx:
        ctx["date"] = clock.today()
    if "seq" in fmt.fields() and "seq" not in ctx:
        key_ctx = {k: v for k, v in ctx.items() if k in _fields(fmt.seq_key)}
        missing = _fields(fmt.seq_key) - key_ctx.keys()
        if missing:
            raise NumberingError(f"번호를 만들 값이 부족해요: {', '.join(sorted(missing))}")
        ctx["seq"] = next_value(db, scope, fmt.seq_key.format(**key_ctx))
    return render(fmt, **ctx), ctx.get("seq")


def next_number(db: Session, scope: str, **ctx: Any) -> str:
    return allocate(db, scope, **ctx)[0]


def ensure_at_least(db: Session, scope: str, value: int, **key_ctx: Any) -> None:
    """일련을 직접 지정해 등록한 경우(이관·시드) 다음 자동 일련이 겹치지 않게 올려 둔다."""
    fmt = get_format(db, scope)
    key = fmt.seq_key.format(**key_ctx)
    stmt = (
        insert(NumberSequence)
        .values(scope=scope, key=key, last_value=value)
        .on_conflict_do_update(
            index_elements=[NumberSequence.scope, NumberSequence.key],
            set_={"last_value": func.greatest(NumberSequence.last_value, value)},
        )
    )
    db.execute(stmt)


def set_format(db: Session, scope: str, pattern: str, seq_key: str, note: str | None) -> None:
    validate(NumberFormat(pattern, seq_key))
    row = db.get(NumberFormatRow, scope) or NumberFormatRow(scope=scope)
    row.pattern, row.seq_key, row.note = pattern, seq_key, note
    db.add(row)


def current_formats(db: Session) -> dict[str, NumberFormat]:
    """관리 화면용: 기본값 + DB 덮어쓰기를 합친 현재 형식 목록."""
    overrides = {r.scope for r in db.scalars(select(NumberFormatRow))}
    return {s: get_format(db, s) for s in sorted(DEFAULT_FORMATS.keys() | overrides)}


__all__ = [
    "DEFAULT_FORMATS",
    "FIELD_LABELS",
    "SPEC_LABELS",
    "NumberFormat",
    "NumberingError",
    "allocate",
    "current_formats",
    "ensure_at_least",
    "field_labels",
    "get_format",
    "next_number",
    "parse",
    "render",
    "set_format",
    "text_width",
    "validate",
]
