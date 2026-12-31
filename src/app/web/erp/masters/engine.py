"""기준정보 공통 틀: 필드 정의 하나로 목록·등록·수정·엑셀 일괄 등록을 만든다.

데모 → 의견 → 보완 주기가 1주라서 칸 추가·이름 변경은 specs.py의 필드 정의만 고치면
화면·엑셀 양식·검증이 같이 바뀌게 한다.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from sqlalchemy import ColumnElement, String, cast, func, inspect, or_, select
from sqlalchemy.orm import Session

from app.core import audit
from app.core.errors import BusinessError
from app.domain.masterdata import rules

Kind = Literal[
    "text",
    "textarea",
    "int",
    "decimal",
    "percent",
    "bool",
    "date",
    "time",  # "HH:MM" 글자로 저장
    "choice",
    "code",
    "ref",
    "multi",  # 여러 개 선택 (쉼표로 저장), 목록은 detail_of 공정의 세부 공정 또는 code_type 코드표
    "flag",  # 있음/없음/비움 (bool | None), 이름은 choices의 Y·N
    "rows",  # 딸린 줄 (12/31, 단가 구간·전지 크기): columns 칸의 표. 한 칸 글자로도 받는다
]

TRUE_WORDS = {"on", "true", "1", "y", "yes", "예", "사용", "o", "v"}
FALSE_WORDS = {"off", "false", "0", "n", "no", "아니오", "미사용", "x", ""}


@dataclass(frozen=True)
class Ref:
    """다른 테이블 참조. 화면·엑셀에서는 코드로 입력하고 저장은 내부 ID."""

    model: type
    key_attr: str = "code"
    label_attr: str = "name"
    id_attr: str = "id"
    where: Callable[[Any], ColumnElement[bool]] | None = None  # 모델 → 조건
    scope_field: str | None = None  # 같은 행의 다른 칸 값으로 범위 제한 (세부 공정 ← 공정)
    scope_attr: str | None = None
    pad: int | None = None  # 엑셀이 숫자로 바꾼 코드(00105 → 105)를 자리수에 맞춰 되살림


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: Kind = "text"
    required: bool = False
    choices: Mapping[str, str] | None = None
    code_type: str | None = None  # kind="code": code_value.type
    ref: Ref | None = None
    in_list: bool = False
    help: str | None = None
    readonly_on_edit: bool = False
    auto: bool = False  # 비우면 자동 채번
    default: Any = None
    form: bool = True
    excel: bool = True
    chips: Mapping[str, str] | None = None  # 목록에 태그로: 값 → 색 (예: 설비 상태)
    detail_of: str | None = None  # kind="multi": 세부 공정 목록을 가져올 공정 코드
    # 한 줄 묶기 (12/25): 이어 있는 칸의 row가 같으면 「row」 이름 하나에 칸을 나란히.
    # inline = 칸 앞뒤 글자, {}가 칸 자리 (예: "박스당 {}개")
    row: str | None = None
    inline: str | None = None
    aliases: tuple[str, ...] = ()  # 엑셀: 예전 칸 이름도 받는다 (이름을 바꿨을 때)
    section: str | None = None  # 이 칸 앞에 넣을 작은 제목 (칸이 많은 단가 화면, 12/31)
    # kind="rows": 줄 모델과 칸. 앞의 row_key개 칸이 같은 줄은 하나만 (구간 시작, 장×폭)
    row_model: type | None = None
    columns: tuple[Field, ...] = ()
    row_key: int = 1


@dataclass(frozen=True)
class Upserted:
    """등록·수정을 스스로 정하는 훅(품목·구성품·라우팅 엑셀)이 무엇을 했는지 알린다."""

    obj: Any
    action: Literal["create", "update"]


@dataclass
class MasterSpec:
    key: str
    title: str
    model: type
    fields: list[Field]
    edit_perm: str
    view_perm: str = "masterdata.view"
    # 이 정보를 보거나 넣으려면 더 있어야 하는 권한 (12/24: 고객 계좌 = data.account)
    read_perm: str | None = None
    search: tuple[str, ...] = ("code", "name")
    order_by: tuple[str, ...] = ("code",)
    key_fields: tuple[str, ...] = ("code",)  # 엑셀: 같은 키가 있으면 수정
    # 비어 있어도 되는 키 (12/31, 공정 단가 조건): 비우면 비어 있는 행과 같은 것으로 본다
    blank_keys: tuple[str, ...] = ()
    # 훅: create(db, values, options) / update(db, obj, values). 없으면 기본 저장.
    create: Callable[[Session, dict[str, Any], dict[str, bool]], Any] | None = None
    update: Callable[[Session, Any, dict[str, Any]], Any] | None = None
    # 값 맞추기 (예: 코드표 코드 자리수, 12/23). 엑셀은 같은 키 찾기 전에, 등록은 저장 전에
    normalize: Callable[[Session, dict[str, Any]], dict[str, Any]] | None = None
    screens: bool = True  # False면 엑셀 일괄 등록만 (전용 화면이 있는 품목·구성품·라우팅)
    has_active: bool = True
    label_fields: tuple[str, ...] = ()  # 기록 조회에 남길 이름 칸 (비우면 코드·이름)
    description: str | None = None
    group: str = "기준정보"
    import_options: dict[str, str] = field(default_factory=dict)  # 체크박스 옵션 이름 → 설명
    # 수정 화면 아래에 붙일 부분 (예: 설비 점검 이력): 템플릿 경로와 그 템플릿에 줄 값
    detail_template: str | None = None
    detail_context: Callable[[Session, Any], dict[str, Any]] | None = None
    # 한 표를 화면 여러 개로 나눌 때 (12/17: 공정단가 사내·외주, 금형 단가 목형·판):
    # scope = 이 화면 행 조건 (모델 → SQL 조건), fixed = 등록·수정 때 넣는 값
    scope: Callable[[Any], Any] | None = None
    fixed: dict[str, Any] = field(default_factory=dict)

    def field(self, name: str) -> Field:
        return next(f for f in self.fields if f.name == name)

    @property
    def list_fields(self) -> list[Field]:
        return [f for f in self.fields if f.in_list]

    @property
    def form_fields(self) -> list[Field]:
        return [f for f in self.fields if f.form]

    @property
    def excel_fields(self) -> list[Field]:
        return [f for f in self.fields if f.excel]


# ================================================================ 값 변환


class FieldErrors(BusinessError):
    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("입력한 값을 확인해 주세요.", "; ".join(errors.values()))
        self.errors = errors


def _text(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)  # 엑셀 숫자 셀 12.0 → 12
    s = str(raw).strip()
    return s or None


_NAME_CODE = re.compile(r"^(.*)\(([^()]+)\)\s*$")


def _lookup_ref(db: Session, f: Field, key: str, row: Mapping[str, Any]) -> Any:
    ref = f.ref
    assert ref is not None
    model = ref.model
    q = select(getattr(model, ref.id_attr)).where(getattr(model, ref.key_attr) == key)
    if ref.where is not None:
        q = q.where(ref.where(model))
    if ref.scope_field:
        scope_val = row.get(ref.scope_field)
        if scope_val is None:
            raise ValueError(f"{f.label}을(를) 찾으려면 먼저 상위 값을 넣어 주세요")
        q = q.where(getattr(model, ref.scope_attr or ref.scope_field) == scope_val)
    found = db.scalars(q.limit(2)).all()
    if not found and ref.pad and key.isdigit() and len(key) < ref.pad:
        return _lookup_ref(db, f, key.zfill(ref.pad), row)
    if not found and (m := _NAME_CODE.match(key)):  # '이름 (코드)'
        return _lookup_ref(db, f, m.group(2).strip(), row)
    if not found and ref.label_attr:  # 이름으로 친 경우 (12/15): 하나일 때만
        nq = select(getattr(model, ref.id_attr)).where(getattr(model, ref.label_attr) == key)
        if ref.where is not None:
            nq = nq.where(ref.where(model))
        if ref.scope_field and row.get(ref.scope_field) is not None:
            nq = nq.where(getattr(model, ref.scope_attr or ref.scope_field) == row[ref.scope_field])
        named = db.scalars(nq.limit(2)).all()
        if len(named) > 1:
            raise ValueError(f"{f.label} '{key}' 이름이 여럿이에요. 목록에서 골라 주세요")
        found = named
    if not found:
        raise ValueError(f"{f.label} '{key}'을(를) 찾을 수 없어요")
    return found[0]


def parse_value(db: Session, f: Field, raw: Any, row: Mapping[str, Any]) -> Any:
    """화면 입력·엑셀 셀 값을 저장할 값으로 바꾼다. 잘못된 값이면 ValueError(사람이 읽는 문구)."""
    match f.kind:
        case "bool":
            if isinstance(raw, bool):
                return raw
            s = (_text(raw) or "").lower()
            if s in TRUE_WORDS:
                return True
            if s in FALSE_WORDS:
                return False
            raise ValueError(f"{f.label}은(는) Y/N으로 넣어 주세요")
    s = _text(raw)
    if s is None:
        return None
    match f.kind:
        case "text" | "textarea":
            return s
        case "int":
            try:
                d = Decimal(s.replace(",", ""))
            except InvalidOperation:
                raise ValueError(f"{f.label}은(는) 숫자로 넣어 주세요") from None
            if d != d.to_integral_value():
                raise ValueError(f"{f.label}은(는) 정수로 넣어 주세요")
            return int(d)
        case "decimal" | "percent":
            try:
                d = Decimal(s.replace(",", "").rstrip("%"))
            except InvalidOperation:
                raise ValueError(f"{f.label}은(는) 숫자로 넣어 주세요") from None
            return d / 100 if f.kind == "percent" else d
        case "date":
            if isinstance(raw, datetime):
                return raw.date()
            if isinstance(raw, date):
                return raw
            try:
                return date.fromisoformat(s.replace(".", "-").replace("/", "-"))
            except ValueError:
                raise ValueError(f"{f.label}은(는) 2026-12-04 형식으로 넣어 주세요") from None
        case "time":
            try:
                return rules.hhmm(raw)
            except ValueError:
                raise ValueError(f"{f.label}은(는) 09:00처럼 넣어 주세요") from None
        case "choice":
            assert f.choices is not None
            if s in f.choices:
                return s
            by_label = {v: k for k, v in f.choices.items()}
            if s in by_label:
                return by_label[s]
            raise ValueError(f"{f.label}은(는) {', '.join(f.choices.values())} 중 하나예요")
        case "code":
            from app.domain.masterdata.models import CodeValue

            if m := _NAME_CODE.match(s):  # '이름 (코드)'
                s = m.group(2).strip()
            cv = db.get(CodeValue, (f.code_type, s.upper()))
            if cv is None and f.code_type:  # 자리수가 모자란 코드 (S1 → S10, 골 B → FB)
                from app.domain.masterdata.service import code_width, pad_code

                if (w := code_width(db, f.code_type)) and len(s) <= w:
                    cv = db.get(CodeValue, (f.code_type, pad_code(db, f.code_type, s.upper())))
            if cv is None:  # 이름으로 친 경우 (12/15)
                cv = db.scalars(
                    select(CodeValue).where(CodeValue.type == f.code_type, CodeValue.name == s)
                ).first()
            if cv is None or not cv.is_active:
                raise ValueError(f"{f.label} 코드표에 없는 값이에요: {s}")
            return cv.code
        case "ref":
            return _lookup_ref(db, f, s, row)
        case "multi":
            # 코드나 이름 (12/20): CR_MATTE, 무광CR 둘 다 받는다
            opts = multi_options(db, f)
            by_name = {name: code for code, name in opts}
            parts = [c.strip() for c in s.replace(";", ",").split(",") if c.strip()]
            codes = [by_name.get(c, c.upper()) for c in parts]
            if f.code_type and (bad := set(codes) - {c for c, _ in opts}):
                raise ValueError(f"{f.label} 코드표에 없는 값이에요: {', '.join(sorted(bad))}")
            return ", ".join(dict.fromkeys(codes)) or None
        case "flag":
            names = f.choices or {}
            if s == names.get("Y") or s.lower() in TRUE_WORDS:
                return True
            if s == names.get("N") or s.lower() in FALSE_WORDS:
                return False
            raise ValueError(f"{f.label}은(는) {', '.join(names.values())} 중 하나예요")
        case "rows":
            return _parse_rows(db, f, s)
    raise ValueError(f"알 수 없는 칸 종류: {f.kind}")


def _parse_rows(db: Session, f: Field, text: str) -> list[dict[str, Any]]:
    """딸린 줄: 줄은 ; 또는 줄바꿈, 칸은 : 로 나눈 글자. 화면의 표도 이 모양으로 보낸다."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for n, line in enumerate((x for x in re.split(r"[;\n]", text) if x.strip(" :")), start=1):
        cells = [c.strip() for c in line.split(":")]
        if len(cells) > len(f.columns):
            raise ValueError(f"{f.label} {n}번째 줄은 {' : '.join(c.label for c in f.columns)}로")
        row: dict[str, Any] = {}
        for c, cell in zip(f.columns, cells + [""] * len(f.columns), strict=False):
            try:
                v = parse_value(db, c, cell, row)
            except ValueError as e:
                raise ValueError(f"{f.label} {n}번째 줄: {e}") from None
            if v is None and c.required:
                raise ValueError(f"{f.label} {n}번째 줄: {c.label}을(를) 넣어 주세요")
            if isinstance(v, (int, Decimal)) and v < 0:
                raise ValueError(f"{f.label} {n}번째 줄: {c.label}은(는) 0 이상이어야 해요")
            row[c.name] = v
        key = tuple(row[c.name] for c in f.columns[: f.row_key])
        if key in seen:
            raise ValueError(f"{f.label}에 같은 줄이 두 번 있어요: {' × '.join(map(str, key))}")
        seen.add(key)
        out.append(row)
    return out


def parse_row(
    db: Session,
    spec: MasterSpec | None,
    raw: Mapping[str, Any],
    fields: Sequence[Field],
    *,
    partial: bool,
) -> dict[str, Any]:
    """여러 칸을 한 번에 변환. 오류는 모아서 FieldErrors.

    partial=True(엑셀 수정)면 빈 칸은 '바꾸지 않음'으로 본다.
    """
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for f in fields:
        if f.name not in raw and f.kind != "bool":
            continue
        if f.kind == "bool" and f.name not in raw and partial:
            continue
        try:
            v = parse_value(db, f, raw.get(f.name), values)
        except ValueError as e:
            errors[f.name] = str(e)
            continue
        if v is None:
            if partial:
                continue
            if f.required and not f.auto:
                errors[f.name] = f"{f.label}을(를) 넣어 주세요"
                continue
            if f.default is not None:
                v = f.default
            if f.kind == "rows":
                v = []
        values[f.name] = v
    if errors:
        raise FieldErrors(errors)
    return values


# ================================================================ 화면 묶음 (12/25)
# 장·폭·고처럼 짧은 숫자 칸이 줄마다 하나씩이면 화면이 길고 칸이 쓸데없이 넓다.
# 이어 있는 *_length·*_width·*_height 칸은 「원지 규격 장×폭 (mm)」 한 줄에 칸을 나란히 둔다.

_DIM_SUFFIX = {"length": "장", "width": "폭", "height": "고"}
_DIM_LABEL = re.compile(r"^(?P<pre>.*?)\s*(?P<word>장|폭|고)\s*\((?P<unit>[^()]*)\)\s*$")


@dataclass(frozen=True)
class FieldRow:
    """한 줄에 나란히 넣는 칸들 (장×폭×고). 템플릿은 members가 있으면 묶음으로 그린다."""

    label: str
    members: tuple[Field, ...]
    kind: str = "dims"  # dims = 장×폭×고 (칸 사이 ×), inline = 칸 앞뒤 글자 (Field.inline)

    @property
    def name(self) -> str:
        return self.members[0].name

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.members)

    @property
    def words(self) -> tuple[str, ...]:
        """칸마다 안내 글자: 장·폭·고 (inline 묶음은 없음)."""
        if self.kind != "dims":
            return tuple("" for _ in self.members)
        return tuple(_DIM_SUFFIX[f.name.rpartition("_")[2]] for f in self.members)

    @property
    def texts(self) -> tuple[tuple[str, str], ...]:
        """칸마다 (앞 글자, 뒤 글자). '박스당 {}개' → ('박스당', '개')."""
        out = []
        for f in self.members:
            before, _, after = (f.inline or "{}").partition("{}")
            out.append((before.strip(), after.strip()))
        return tuple(out)

    @property
    def section(self) -> str | None:
        return self.members[0].section

    @property
    def required(self) -> bool:
        return any(f.required for f in self.members)

    @property
    def auto(self) -> bool:
        return False

    @property
    def readonly_on_edit(self) -> bool:
        return any(f.readonly_on_edit for f in self.members)

    @property
    def help(self) -> str | None:
        return " · ".join(f.help for f in self.members if f.help) or None


def _dim_parts(f: Any) -> tuple[str, str, str] | None:
    """(이름 앞부분, 앞말, 단위). '원지 규격 장(mm)' → ('paper_', '원지 규격', 'mm'),
    '장(박스 규격 mm)' → ('', '박스 규격', 'mm')."""
    if getattr(f, "kind", None) not in ("int", "decimal") or getattr(f, "members", None):
        return None
    head, _, tail = f.name.rpartition("_")
    if tail not in _DIM_SUFFIX or not (m := _DIM_LABEL.match(f.label)):
        return None
    if m["word"] != _DIM_SUFFIX[tail]:
        return None
    pre, unit = m["pre"].strip(), m["unit"].strip()
    if not pre and " " in unit:  # '장(박스 규격 mm)'
        pre, unit = unit.rsplit(" ", 1)
    return (f"{head}_" if head else "", pre, unit)


def form_units(fields: Sequence[Any]) -> list[Any]:
    """화면에 그릴 순서대로 칸 또는 묶음(FieldRow). 이어 있는 장·폭(·고) 칸만 묶는다."""
    out: list[Any] = []
    i = 0
    while i < len(fields):
        f = fields[i]
        if getattr(f, "row", None):
            group = [f]
            while (
                i + len(group) < len(fields)
                and getattr(fields[i + len(group)], "row", None) == f.row
            ):
                group.append(fields[i + len(group)])
            out.append(FieldRow(f.row, tuple(group), kind="inline"))
            i += len(group)
            continue
        key = _dim_parts(f)
        if key and f.name.endswith("length"):
            group = [f]
            for nxt in ("width", "height"):
                if i + len(group) < len(fields):
                    g = fields[i + len(group)]
                    if _dim_parts(g) == key and g.name == key[0] + nxt:
                        group.append(g)
                        continue
                break
            if len(group) > 1:
                row = FieldRow("", tuple(group))
                label = " ".join(x for x in (key[1], "×".join(row.words)) if x)
                out.append(FieldRow(f"{label} ({key[2]})" if key[2] else label, row.members))
                i += len(group)
                continue
        out.append(f)
        i += 1
    return out


# ================================================================ 표시


def display_value(db: Session, f: Field, value: Any) -> str:
    if value is None:
        return ""
    match f.kind:
        case "bool":
            return "Y" if value else "N"
        case "choice":
            return (f.choices or {}).get(value, str(value))
        case "flag":
            return (f.choices or {})["Y" if value else "N"]
        case "rows":
            return "; ".join(
                ":".join(
                    ("Y" if v else "") if c.kind == "bool" else display_value(db, c, v)
                    for c, v in ((c, getattr(r, c.name)) for c in f.columns)
                ).rstrip(":")
                for r in value
            )
        case "percent":
            return f"{(Decimal(value) * 100).normalize():f}"
        case "decimal":
            return f"{Decimal(value).normalize():f}"
        case "ref":
            ref = f.ref
            assert ref is not None
            obj = db.scalar(select(ref.model).where(getattr(ref.model, ref.id_attr) == value))
            return str(getattr(obj, ref.key_attr)) if obj else ""
    return str(value)


def ref_label(db: Session, f: Field, value: Any) -> str:
    """목록용: 코드 + 이름."""
    if value is None or f.ref is None:
        return display_value(db, f, value)
    obj = db.scalar(select(f.ref.model).where(getattr(f.ref.model, f.ref.id_attr) == value))
    if obj is None:
        return ""
    return f"{getattr(obj, f.ref.key_attr)} {getattr(obj, f.ref.label_attr, '') or ''}".strip()


def code_name(db: Session, code_type: str, code: str) -> str:
    from app.domain.masterdata.models import CodeValue

    return (
        db.scalar(select(CodeValue.name).where(CodeValue.type == code_type, CodeValue.code == code))
        or ""
    )


def list_value(db: Session, f: Field, value: Any) -> str:
    """목록용: 코드표 값은 '이름 (코드)', 참조는 코드 + 이름."""
    if f.kind == "code" and value:
        name = code_name(db, f.code_type or "", str(value))
        return f"{name} ({value})" if name and name != value else str(value)
    return ref_label(db, f, value)


def label_value(db: Session, f: Field, value: Any) -> str:
    """보기용: 코드·참조는 '코드 이름', 선택은 이름, 나머지는 display_value."""
    if value is None or value == "":
        return ""
    if f.kind == "ref":
        return ref_label(db, f, value)
    if f.kind == "code":
        return f"{value} {code_name(db, f.code_type or '', str(value))}".strip()
    if f.kind == "multi":
        names = dict(multi_options(db, f))
        codes = [c.strip() for c in str(value).split(",") if c.strip()]
        return ", ".join(f"{c} {names.get(c, '')}".strip() for c in codes)
    return display_value(db, f, value)


def detail_options(db: Session, process_code: str) -> list[tuple[str, str]]:
    """세부 공정 (코드, 이름): 코팅·후가공 여러 개 선택 칸."""
    from app.domain.masterdata.models import ProcessDetail

    q = (
        select(ProcessDetail)
        .where(ProcessDetail.process_code == process_code, ProcessDetail.is_active.is_(True))
        .order_by(ProcessDetail.sort_order, ProcessDetail.code)
    )
    return [(d.code, d.name) for d in db.scalars(q)]


def multi_options(db: Session, f: Field) -> list[tuple[str, str]]:
    return code_options(db, f.code_type) if f.code_type else detail_options(db, f.detail_of or "")


def ref_options(db: Session, f: Field, limit: int = 2000) -> list[tuple[str, str]]:
    """입력 도움말(datalist)용 (코드, 이름)."""
    if f.ref is None:
        return []
    m = f.ref.model
    q = select(m)
    if f.ref.where is not None:
        q = q.where(f.ref.where(m))
    if hasattr(m, "is_active"):
        q = q.where(m.is_active.is_(True))
    q = q.order_by(getattr(m, f.ref.key_attr)).limit(limit)
    return [
        (str(getattr(o, f.ref.key_attr)), str(getattr(o, f.ref.label_attr, "") or ""))
        for o in db.scalars(q)
    ]


def customer_products(db: Session, customer_id: int | None) -> list[tuple[str, str]]:
    """그 고객의 완제품·구성품만 (12/28: 영업 화면의 제품 고르기). 고객을 모르면 비운다."""
    from app.domain.masterdata.models import Item

    if customer_id is None:
        return []
    q = (
        select(Item)
        .where(
            Item.category.in_(("F", "I")),
            Item.customer_id == customer_id,
            Item.is_active.is_(True),
        )
        .order_by(Item.code)
    )
    return [(it.code, it.name) for it in db.scalars(q)]


def code_options(db: Session, code_type: str) -> list[tuple[str, str]]:
    from app.domain.masterdata.models import CodeValue

    q = (
        select(CodeValue)
        .where(CodeValue.type == code_type, CodeValue.is_active.is_(True))
        .order_by(CodeValue.sort_order, CodeValue.code)
    )
    return [(c.code, c.name) for c in db.scalars(q)]


def form_values(db: Session, spec: MasterSpec, obj: Any) -> dict[str, str]:
    return {f.name: display_value(db, f, getattr(obj, f.name, None)) for f in spec.fields}


# ================================================================ 식별자·조회


def ident(obj: Any) -> str:
    """URL용 기본 키 문자열 (복합 키는 ~로 잇는다)."""
    return "~".join(str(v) for v in inspect(obj).identity or ())


def load(db: Session, spec: MasterSpec, ident_str: str) -> Any:
    pk_cols = inspect(spec.model).primary_key
    parts = ident_str.split("~")
    if len(parts) != len(pk_cols):
        raise BusinessError("잘못된 주소예요.")
    key: list[Any] = [
        int(p) if col.type.python_type is int else p for p, col in zip(parts, pk_cols, strict=True)
    ]
    obj = db.get(spec.model, tuple(key) if len(key) > 1 else key[0])
    if obj is not None and not in_scope(db, spec, obj):
        obj = None
    if obj is None:
        from app.core.errors import NotFoundError

        raise NotFoundError(f"{spec.title}을(를) 찾을 수 없어요.")
    return obj


def in_scope(db: Session, spec: MasterSpec, obj: Any) -> bool:
    if spec.scope is None:
        return True
    m = spec.model
    pk = inspect(m).primary_key
    ids = [getattr(obj, c.key) for c in pk]
    stmt = (
        select(func.count())
        .select_from(m)
        .where(spec.scope(m), *(c == v for c, v in zip(pk, ids, strict=True)))
    )
    return bool(db.scalar(stmt))


def search_query(spec: MasterSpec, q: str | None, include_inactive: bool) -> Any:
    m = spec.model
    stmt = select(m)
    if spec.scope is not None:
        stmt = stmt.where(spec.scope(m))
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(*(cast(getattr(m, f), String).ilike(like) for f in spec.search)))
    if spec.has_active and not include_inactive:
        stmt = stmt.where(m.is_active.is_(True))
    return stmt.order_by(*(getattr(m, f) for f in spec.order_by))


def find_by_key(db: Session, spec: MasterSpec, values: Mapping[str, Any]) -> Any | None:
    """엑셀 일괄 등록: 키 칸이 모두 있으면 기존 행을 찾는다."""
    need = [k for k in spec.key_fields if k not in spec.blank_keys]
    if not spec.key_fields or any(values.get(k) is None for k in need):
        return None
    m = spec.model
    stmt = select(m).where(*(getattr(m, k) == values.get(k) for k in spec.key_fields))
    if spec.scope is not None:
        stmt = stmt.where(spec.scope(m))
    return db.scalar(stmt)


def default_create(db: Session, model: type, values: dict[str, Any]) -> Any:
    obj = model(**values)
    db.add(obj)
    db.flush()
    return obj


# 등록·수정 서비스가 스스로 감사 기록을 남기는 표 (여기서 또 남기지 않는다)
SELF_AUDITED = {
    "item", "layout", "product_component", "routing_line", "asset", "equipment", "location",
    "code_value",
}  # fmt: skip


def audit_label(spec: MasterSpec, obj: Any) -> str:
    """감사 기록에 남길 이름: 코드·이름, 없으면(단가표) 정렬 칸 값."""
    keys = list(spec.label_fields) or [k for k in ("code", "name") if hasattr(obj, k)]
    keys = keys or list(spec.order_by)
    out: list[str] = []
    for k in keys:
        v = getattr(obj, k, None)
        if k.endswith("_id"):  # 참조는 번호 대신 코드·이름
            ref = getattr(obj, k.removesuffix("_id"), None)
            v = getattr(ref, "name", None) or getattr(ref, "code", None) or v
        if v not in (None, ""):
            out.append(str(v))
    return " ".join([spec.title, *out])


def snapshot(spec: MasterSpec, obj: Any) -> dict[str, Any]:
    """감사 기록용 값: 표의 칸 + 딸린 줄 (단가 구간·전지 크기)."""
    out = audit.snapshot(obj)
    for f in spec.fields:
        if f.kind == "rows":
            out[f.name] = [
                {c.name: str(getattr(r, c.name)) for c in f.columns} for r in getattr(obj, f.name)
            ]
    return out


def _take_rows(spec: MasterSpec, values: dict[str, Any]) -> list[tuple[Field, list[Any]]]:
    """딸린 줄 값을 values에서 떼어 낸다 (저장 훅은 표의 칸만 받는다)."""
    return [(f, values.pop(f.name)) for f in spec.fields if f.kind == "rows" and f.name in values]


def _save_rows(db: Session, obj: Any, taken: list[tuple[Field, list[Any]]]) -> None:
    """같은 키의 줄은 고치고, 없어진 줄은 먼저 지운 뒤 새 줄을 넣는다 (겹침 방지)."""
    for f, rows in taken:
        assert f.row_model is not None
        keys = [c.name for c in f.columns[: f.row_key]]
        new = {tuple(r[k] for k in keys): r for r in rows}
        items = getattr(obj, f.name)
        for it in list(items):
            row = new.pop(tuple(getattr(it, k) for k in keys), None)
            if row is None:
                items.remove(it)
            else:
                for k, v in row.items():
                    setattr(it, k, v)
        db.flush()
        items.extend(f.row_model(**r) for r in new.values())
        db.flush()
        db.expire(obj, [f.name])  # 정한 순서로 다시 읽는다


def record_change(
    db: Session, spec: MasterSpec, obj: Any, action: str, before: dict[str, Any] | None = None
) -> None:
    """고객·협력사·공정·단가표 등록·수정 기록 (12/21, 관리 › 기록 조회).
    바뀐 게 없으면 안 남긴다."""
    after = snapshot(spec, obj)
    skip = {"updated_at", "updated_by", "version"}
    if before is not None and all(before.get(k) == v for k, v in after.items() if k not in skip):
        return
    audit.record(
        db,
        action,
        spec.model.__tablename__,
        getattr(obj, "id", None),
        before=before,
        after=after,
        summary=audit_label(spec, obj),
    )


def create_obj(
    db: Session, spec: MasterSpec, values: dict[str, Any], options: dict[str, bool] | None = None
) -> Any:
    values = values | spec.fixed
    if spec.normalize is not None:
        values = spec.normalize(db, values)
    rows = _take_rows(spec, values)
    if spec.create is not None:
        obj = spec.create(db, values, options or {})
    else:
        obj = default_create(db, spec.model, values)
    _save_rows(db, obj, rows)
    if spec.model.__tablename__ not in SELF_AUDITED:
        db.flush()
        record_change(db, spec, obj, "create")
    return obj


def update_obj(db: Session, spec: MasterSpec, obj: Any, values: dict[str, Any]) -> Any:
    values = values | spec.fixed
    before = snapshot(spec, obj)
    rows = _take_rows(spec, values)
    if spec.update is not None:
        obj = spec.update(db, obj, values)
    else:
        obj = default_update(db, obj, values)
    _save_rows(db, obj, rows)
    if spec.model.__tablename__ not in SELF_AUDITED:
        db.flush()
        record_change(db, spec, obj, "update", before)
    return obj


def default_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    for k, v in values.items():
        setattr(obj, k, v)
    db.flush()
    return obj
