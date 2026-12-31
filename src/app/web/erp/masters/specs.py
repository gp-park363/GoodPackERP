"""기준정보 마스터 정의. 칸을 바꾸면 화면·엑셀 양식·검증이 함께 바뀐다.

엑셀 일괄 등록(정제 데이터 적재, 개발 계획 F8·M1)도 같은 정의를 쓴다.
"""

from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock, numbering
from app.core.auth.models import AppUser, UserRole
from app.core.auth.permissions import DATA_ACCOUNT
from app.core.errors import BusinessError
from app.core.units import Unit
from app.domain.masterdata import permissions as perm
from app.domain.masterdata import rules, tools
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import (
    EQUIPMENT_LOG_KIND,
    EQUIPMENT_STATUS,
    PALLET_MATERIALS,
    RATE_MATERIAL,
    RATE_PLY,
    RATE_PRESS,
    Asset,
    CodeValue,
    Customer,
    CustomerAccount,
    CustomerAddress,
    CustomerContact,
    CustomerManager,
    Equipment,
    Item,
    Layout,
    Location,
    MaterialPrice,
    PalletType,
    Partner,
    PrepRate,
    Process,
    ProcessDetail,
    ProcessMaterial,
    ProcessRate,
    ProcessRateTier,
    ProductComponent,
    RoutingLine,
    RoutingTemplate,
    SheetPrice,
    SheetPriceSize,
    ToolingRate,
    Warehouse,
)
from app.web.erp.masters.engine import (
    Field,
    MasterSpec,
    Ref,
    Upserted,
    create_obj,
    default_create,
    default_update,
    find_by_key,
    form_values,
    label_value,
)

# ---------------------------------------------------------------- 참조

CUSTOMER = Ref(Customer, pad=5)
PARTNER = Ref(Partner, where=lambda m: m.kind != "design")
SUPPLIER = Ref(Partner, where=lambda m: m.kind.in_(rules.SUPPLIER_KINDS))
OUTSOURCER = Ref(Partner, where=lambda m: m.kind.in_(("outsource", "both")))
PROCESS = Ref(Process, id_attr="code")
UNIT = Ref(Unit, id_attr="code")
ITEM = Ref(Item)
MATERIAL = Ref(Item, where=lambda m: m.category.in_(("P", "S", "R", "A")))
# 원지·원단은 표준 단가 (12/20). 부자재 = 관리, 부속품 = 영업 (12/26)
SUB_PRICED = Ref(Item, where=lambda m: m.category == "R")
ACC_PRICED = Ref(Item, where=lambda m: m.category == "A")
PRODUCT = Ref(Item, where=lambda m: m.category.in_(("F", "I")))
DETAIL = Ref(ProcessDetail, scope_field="process_code")
FOIL_DETAIL = Ref(ProcessDetail, where=lambda m: m.process_code == "OP03")  # 박·형압 세부 공정
WAREHOUSE = Ref(Warehouse)
EQUIPMENT = Ref(Equipment)
LAYOUT = Ref(Layout)
LOCATION = Ref(Location, key_attr="full_code", label_attr="label")

# 고객 관리 담당: 사내 아이디 (시스템 관리자 빼고)
STAFF = Ref(
    AppUser,
    key_attr="login",
    where=lambda m: (
        (m.kind == "internal")
        & m.is_active.is_(True)
        & m.id.not_in(select(UserRole.user_id).where(UserRole.role_code == "sysadmin"))
    ),
)

NOTE = Field("note", "비고", "textarea")


# ---------------------------------------------------------------- 채번 훅


def _numbered(scope: str, model: type, key_ctx: dict[str, Any] | None = None):
    """코드가 비어 있으면 자동 채번, 있으면 형식 확인 후 그대로 쓰고 일련을 올려 둔다 (J26)."""

    def create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
        ctx = key_ctx or {}
        code = values.get("code")
        if code:
            fmt = numbering.get_format(db, scope)
            try:
                parts = numbering.parse(fmt, code)
            except numbering.NumberingError as e:
                raise BusinessError(str(e)) from e
            if "seq" in parts:
                numbering.ensure_at_least(db, scope, int(parts["seq"]), **ctx)
        else:
            values["code"] = numbering.next_number(db, scope, **ctx)
        return default_create(db, model, values)

    return create


def _asset_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    return svc.create_asset(db, values)


def _asset_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    return svc.update_asset(db, obj, values)


def _material_price_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    return default_create(db, MaterialPrice, svc.check_material_price(db, values))


def _material_price_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    for k, v in svc.check_material_price(db, values).items():
        setattr(obj, k, v)
    db.flush()
    return obj


def _sheet_price_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    obj = SheetPrice(**svc.check_sheet_price(values))
    db.add(obj)
    db.flush()
    return obj


_SHEET_PRICE_KEYS = ("category", "paper_type", "gsm", "flute", "mix", "sheet_length", "sheet_width")


def _sheet_price_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    merged = {k: getattr(obj, k) for k in (*_SHEET_PRICE_KEYS, "price_unit")} | values
    for k, v in svc.check_sheet_price(merged).items():
        setattr(obj, k, v)
    db.flush()
    return obj


def _process_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    return default_create(db, Process, svc.check_shift_times(values))


def _process_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    for k, v in svc.check_shift_times(values).items():
        setattr(obj, k, v)
    return obj


def _pm_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    return default_create(db, ProcessMaterial, svc.check_process_material(db, values))


def _pm_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    for k, v in svc.check_process_material(db, values, obj).items():
        setattr(obj, k, v)
    return obj


def _detail_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    return default_create(db, ProcessDetail, svc.check_process_detail(db, values))


def _detail_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    for k, v in svc.check_process_detail(db, values, obj).items():
        setattr(obj, k, v)
    return obj


def _rate_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    return default_create(db, ProcessRate, svc.check_process_rate(db, values))


def _rate_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    for k, v in svc.check_process_rate(db, values, obj).items():
        setattr(obj, k, v)
    return obj


def _template_check(db: Session, values: dict[str, Any]) -> None:
    if "steps" in values:
        steps = svc.parse_steps(values["steps"])
        unknown = [s for s in steps if db.get(Process, s) is None]
        if not steps or unknown:
            raise BusinessError(f"공정 순서를 확인해 주세요: {', '.join(unknown) or '비어 있음'}")
        values["steps"] = ">".join(steps)


def _template_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    _template_check(db, values)
    return default_create(db, RoutingTemplate, values)


def _template_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    _template_check(db, values)
    for k, v in values.items():
        setattr(obj, k, v)
    return obj


# ---------------------------------------------------------------- 일반 마스터


def _code_normalize(db: Session, values: dict[str, Any]) -> dict[str, Any]:
    """코드표 코드: 번호 형식 자리수보다 짧으면 뒤에 0을 채운다 (12/23). 골은 B → FB."""
    if values.get("type") and isinstance(values.get("code"), str):
        code = values["code"].strip().upper()
        values = values | {"code": svc.pad_code(db, values["type"], code)}
    return values


CODES = MasterSpec(
    key="codes",
    title="코드표",
    model=CodeValue,
    edit_perm=perm.CODE_EDIT,
    description="지종·골유형·분류 코드 (검토 중). 값 추가는 작성 부서가 요청해요.",
    search=("code", "name", "type"),
    order_by=("type", "sort_order", "code"),
    key_fields=("type", "code"),
    normalize=_code_normalize,
    fields=[
        Field(
            "type",
            "종류",
            "choice",
            required=True,
            choices=rules.CODE_TYPES,
            in_list=True,
            readonly_on_edit=True,
        ),
        Field(
            "code",
            "코드",
            required=True,
            in_list=True,
            readonly_on_edit=True,
            help="영문 대문자·숫자 (N2). 자리수가 모자라면 뒤에 0을 채워요 (지종 S1 → S10). "
            "골은 B → FB로 바꿔요",
        ),
        Field("name", "이름", required=True, in_list=True),
        Field("sort_order", "정렬", "int", default=0),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)

# ---- 고객에 딸린 여러 줄 정보 (12/21 기준정보 회의): 고객 상세에서 관리, 엑셀은 표마다 따로


def _customer_address_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    return default_create(db, CustomerAddress, svc.check_customer_address(values))


def _customer_address_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    return default_update(db, obj, svc.check_customer_address(values, obj))


OF_CUSTOMER = Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER)

CUSTOMER_CONTACTS = MasterSpec(
    key="customer-contacts",
    title="고객 담당 정보",
    model=CustomerContact,
    edit_perm=perm.PARTY_EDIT,
    screens=False,
    has_active=False,
    description="고객마다 여러 명. 같은 고객·이름 줄이 있으면 고쳐요.",
    order_by=("id",),
    key_fields=("customer_id", "name"),
    label_fields=("customer_id", "name"),
    fields=[
        OF_CUSTOMER,
        Field("name", "이름", required=True),
        Field("duty", "업무", help="예: 발주, 정산"),
        Field("phone", "전화"),
        Field("email", "이메일"),
        Field("note", "비고"),
    ],
)

CUSTOMER_ADDRESSES = MasterSpec(
    key="customer-addresses",
    title="고객 납품 주소",
    model=CustomerAddress,
    edit_perm=perm.PARTY_EDIT,
    screens=False,
    has_active=False,
    description="고객마다 여러 곳. 같은 고객·주소 줄이 있으면 고쳐요.",
    order_by=("id",),
    key_fields=("customer_id", "address"),
    label_fields=("customer_id", "kind", "address"),
    create=_customer_address_create,
    update=_customer_address_update,
    fields=[
        OF_CUSTOMER,
        Field("kind", "구분", help="예: 1공장"),
        Field("address", "주소", required=True),
        Field("contact_name", "담당"),
        Field("phone", "전화"),
        Field("forklift", "지게차", "choice", choices=rules.FORKLIFT),
        Field("max_truck_ton", "최대 차량(톤)", "decimal"),
        Field("lunch_start", "점심 시작", "time"),
        Field("lunch_end", "점심 끝", "time"),
        Field("receive_start", "입고 가능 시작", "time"),
        Field("receive_end", "입고 가능 끝", "time"),
        Field("note", "비고"),
    ],
)

CUSTOMER_ACCOUNTS = MasterSpec(
    key="customer-accounts",
    title="고객 계좌 정보",
    model=CustomerAccount,
    edit_perm=perm.PARTY_EDIT,
    read_perm=DATA_ACCOUNT,
    screens=False,
    has_active=False,
    description="고객마다 여러 개. 같은 고객·계좌번호 줄이 있으면 고쳐요.",
    order_by=("id",),
    key_fields=("customer_id", "account_no"),
    label_fields=("customer_id", "bank", "account_no"),
    fields=[
        OF_CUSTOMER,
        Field("bank", "은행", required=True),
        Field("account_no", "계좌번호", required=True),
        Field("holder", "예금주"),
        Field("note", "비고"),
    ],
)

CUSTOMER_MANAGERS = MasterSpec(
    key="customer-managers",
    title="고객 관리 담당",
    model=CustomerManager,
    edit_perm=perm.PARTY_EDIT,
    screens=False,
    has_active=False,
    description="고객을 관리하는 사내 담당. ERP 아이디나 이름으로 넣어요.",
    order_by=("id",),
    key_fields=("customer_id", "user_id"),
    label_fields=("customer_id", "user_id"),
    fields=[
        OF_CUSTOMER,
        Field("user_id", "관리 담당", "ref", required=True, ref=STAFF, help="ERP 아이디나 이름"),
    ],
)

CUSTOMER_PARTS: dict[str, MasterSpec] = {
    "contacts": CUSTOMER_CONTACTS,
    "addresses": CUSTOMER_ADDRESSES,
    "accounts": CUSTOMER_ACCOUNTS,
    "managers": CUSTOMER_MANAGERS,
}
_PART_HINT = {"addresses": "맨 위 주소가 출하 납품처 기본값이에요"}


def customer_part(db: Session, cust: Customer, key: str) -> dict[str, Any]:
    """고객 상세의 한 묶음. 납품 주소는 칸이 많아 입고 조건·비고를 둘째 줄에 둔다."""
    spec = CUSTOMER_PARTS[key]
    fields = [f for f in spec.form_fields if f.name != "customer_id"]
    split = 4 if key == "addresses" else len(fields)
    m: Any = spec.model
    objs = db.scalars(select(m).where(m.customer_id == cust.id).order_by(m.id)).all()
    options = {f.name: list((f.choices or {}).items()) for f in fields if f.kind == "choice"}
    if key == "managers":
        taken = {o.user_id for o in objs}
        staff = select(AppUser).where(STAFF.where(AppUser)) if STAFF.where else select(AppUser)
        options["user_id"] = [
            (u.login, u.name)
            for u in db.scalars(staff.order_by(AppUser.name)).unique()
            if u.id not in taken
        ]
    rows = []
    for o in objs:
        labels = {f.name: label_value(db, f, getattr(o, f.name)) for f in fields}
        if key == "managers":  # 이름 먼저, (아이디). 퇴사 등으로 꺼진 아이디도 알아보게
            off = "" if o.user.is_active else " · 사용 안 함"
            labels["user_id"] = f"{o.user.name} ({o.user.login}){off}"
        title = labels[next(f.name for f in fields if f.required)]
        rows.append(
            {"id": o.id, "values": form_values(db, spec, o), "labels": labels, "title": title}
        )
    return {
        "key": key,
        "spec_key": spec.key,
        "read_perm": spec.read_perm,
        "title": spec.title.removeprefix("고객 "),
        "hint": _PART_HINT.get(key),
        "main": fields[:split],
        "more": fields[split:],
        "rows": rows,
        "options": options,
    }


_customer_numbered = _numbered("customer", Customer)
_FIRST_LINES = ("contact_name", "delivery_place")


def _customer_first_lines(db: Session, cust: Customer, given: dict[str, Any]) -> None:
    """고객 엑셀 양식의 담당자·납품장소 칸 → 담당 정보·납품 주소 한 줄 (같은 것이 있으면 그대로)."""
    if name := given.get("contact_name"):
        values = {"customer_id": cust.id, "name": name}
        if find_by_key(db, CUSTOMER_CONTACTS, values) is None:
            create_obj(db, CUSTOMER_CONTACTS, values | {"phone": cust.phone})
    if place := given.get("delivery_place"):
        values = {"customer_id": cust.id, "address": " ".join(str(place).split())}
        if find_by_key(db, CUSTOMER_ADDRESSES, values) is None:
            create_obj(db, CUSTOMER_ADDRESSES, values)


def _customer_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    first = {k: values.pop(k, None) for k in _FIRST_LINES}
    cust = _customer_numbered(db, values, options)
    _customer_first_lines(db, cust, first)
    return cust


def _customer_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    first = {k: values.pop(k, None) for k in _FIRST_LINES}
    default_update(db, obj, values)
    _customer_first_lines(db, obj, first)
    return obj


CUSTOMERS = MasterSpec(
    key="customers",
    title="거래처(고객)",
    model=Customer,
    edit_perm=perm.PARTY_EDIT,
    description="고객 코드는 숫자 4자리 (검토 중). 비우면 자동으로 매겨요. "
    "담당·납품 주소·계좌·관리 담당은 등록한 뒤 고객 화면에서 여러 개 넣어요.",
    search=("code", "name", "legacy_code", "biz_no"),
    create=_customer_create,
    update=_customer_update,
    detail_template="masters/_customer_parts.html",
    detail_context=lambda db, c: {"parts": [customer_part(db, c, k) for k in CUSTOMER_PARTS]},
    fields=[
        Field("code", "고객 코드", in_list=True, auto=True, readonly_on_edit=True),
        Field("name", "고객명", required=True, in_list=True),
        Field("biz_no", "사업자번호", in_list=True),
        Field("contact_name", "담당자", form=False, help="담당 정보의 한 줄로 들어가요"),
        Field("phone", "전화", in_list=True),
        Field("address", "주소"),
        Field("legacy_code", "현행 고객번호", in_list=True),
        Field(
            "tax_type",
            "세금형태",
            "choice",
            choices=rules.TAX_TYPE,
            default="taxable",
            in_list=True,
            help="비우면 과세. 거래명세서 세액: 과세 10%, 영세·면세 0%",
        ),
        Field("tax_issue", "세금발행일", help="예: 월말, 납품 시, 매월 15일"),
        Field("payment_terms", "결제조건", help="예: 익월 말 현금, 60일 어음"),
        Field("closing_day", "마감일", "choice", choices=rules.CLOSING_DAY, in_list=True),
        Field("delivery_place", "납품장소", form=False, help="납품 주소의 한 줄로 들어가요"),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)


def _partner_values(values: dict[str, Any], obj: Partner | None = None) -> dict[str, Any]:
    """디자인 구분은 고객 연결이 있어야 하고, 다른 구분은 고객 연결을 두지 않는다 (3.7)."""
    kind = values.get("kind", obj.kind if obj else None)
    if kind == "design":
        if not values.get("customer_id", obj.customer_id if obj else None):
            raise BusinessError("디자인 협력사는 연결 고객을 골라 주세요.")
    else:
        values["customer_id"] = None
    return values


_partner_numbered = _numbered("partner", Partner)


def _partner_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    return _partner_numbered(db, _partner_values(values), options)


def _partner_update(db: Session, obj: Partner, values: dict[str, Any]) -> Any:
    return default_update(db, obj, _partner_values(values, obj))


PARTNERS = MasterSpec(
    key="partners",
    title="협력사",
    model=Partner,
    edit_perm=perm.PARTY_EDIT,
    description="공급사·외주사·겸업, 고객 디자인팀. 코드는 V + 일련(4), 비우면 자동.",
    search=("code", "name", "legacy_code", "biz_no"),
    create=_partner_create,
    update=_partner_update,
    fields=[
        Field("code", "협력사 코드", in_list=True, auto=True, readonly_on_edit=True),
        Field("name", "협력사명", required=True, in_list=True),
        Field("kind", "구분", "choice", required=True, choices=rules.PARTNER_KIND, in_list=True),
        Field("biz_no", "사업자번호"),
        Field("contact_name", "담당자", in_list=True),
        Field("phone", "전화", in_list=True),
        Field("address", "주소"),
        Field(
            "portal_enabled",
            "포털 사용",
            "bool",
            in_list=True,
            help="쓰지 않으면 우리 담당자가 대리 입력해요",
        ),
        Field(
            "customer_id",
            "연결 고객",
            "ref",
            ref=CUSTOMER,
            help="디자인 구분만: 이 디자인팀이 그 고객의 디자인만 포털에서 등록·컨펌해요",
        ),
        Field("legacy_code", "현행 코드"),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)

PROCESSES = MasterSpec(
    key="processes",
    title="공정",
    model=Process,
    edit_perm=perm.PROCESS_EDIT,
    description="11대 표준 공정. 공정코드는 식별자이고 순서는 품목 공정에서 정해요.",
    order_by=("sort_order", "code"),
    fields=[
        Field("code", "공정코드", required=True, in_list=True, readonly_on_edit=True),
        Field("name", "공정명", required=True, in_list=True),
        Field("unit_code", "관리 단위", "ref", required=True, ref=UNIT, in_list=True),
        Field("uses_sheet", "시트 로스 계산", "bool", in_list=True, help="OP00 출력은 제외"),
        Field("is_split_point", "Split 지점", "bool", in_list=True),
        Field("after_split", "Split 후 공정(EA)", "bool"),
        Field("outsourcable", "외주 가능", "bool", in_list=True),
        Field("inhouse_capable", "사내 가능", "bool", in_list=True),
        Field("requires_detail", "세부 공정 필수", "bool", in_list=True),
        Field("sort_order", "정렬", "int", default=0),
        # 작업계획 근무조 (12/16). 비우면 기본 설정 (주간 09:00 · 야간 20:00 · 8시간)
        Field("day_start", "주간 시작", help="예: 09:00. 비우면 기본 설정"),
        Field("night_start", "야간 시작", help="예: 20:00. 비우면 기본 설정"),
        Field("shift_hours", "근무 시간(시간)", "int", help="비우면 기본 설정 (8시간)"),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
    create=_process_create,
    update=_process_update,
)

PROCESS_DETAILS = MasterSpec(
    key="process-details",
    title="세부 공정",
    model=ProcessDetail,
    edit_perm=perm.PROCESS_EDIT,
    description=("코팅·후가공·접착 종류 (검토 중). 「기본」은 세부 공정을 비운 줄에 써요."),
    search=("code", "name", "process_code"),
    order_by=("process_code", "sort_order"),
    key_fields=("process_code", "code"),
    fields=[
        Field(
            "process_code",
            "공정",
            "ref",
            required=True,
            ref=PROCESS,
            in_list=True,
            readonly_on_edit=True,
        ),
        Field("code", "코드", required=True, in_list=True, readonly_on_edit=True),
        Field("name", "이름", required=True, in_list=True),
        Field(
            "is_default",
            "기본",
            "bool",
            in_list=True,
            help="공정마다 하나. 세부 공정을 비운 줄은 이것으로 봐요 (예: 접착 → 단면)",
        ),
        Field("sort_order", "정렬", "int", default=0),
        Field("is_active", "사용", "bool", default=True, form=False),
    ],
    create=_detail_create,
    update=_detail_update,
)

ROUTING_TEMPLATES = MasterSpec(
    key="routing-templates",
    title="표준 공정 순서",
    model=RoutingTemplate,
    edit_perm=perm.ROUTING_EDIT,
    description="제품군별 표준 공정 순서. 「사양에서 만들기」가 이 순서로 공정을 만들어요.",
    order_by=("sort_order", "code"),
    create=_template_create,
    update=_template_update,
    fields=[
        Field("code", "코드", required=True, in_list=True, readonly_on_edit=True),
        Field("name", "이름", required=True, in_list=True),
        Field(
            "steps", "공정 순서", required=True, in_list=True, help="예: 00>01>02>03>05>06>07>08"
        ),
        Field(
            "production_type",
            "생산 타입",
            "choice",
            choices=rules.PRODUCTION_TYPE,
            in_list=True,
            help="사양에서 공정을 만들 때 이 타입의 템플릿을 써요 (타입마다 하나)",
        ),
        Field(
            "outsourced_steps",
            "기본 외주 공정",
            in_list=True,
            help="예: OP01 또는 OP09:V0004 (공정:외주처 코드), 쉼표로 여러 개",
        ),
        Field("sort_order", "정렬", "int", default=0),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)


def _rate_normalize(db: Session, values: dict[str, Any]) -> dict[str, Any]:
    """사내 인쇄는 세부 공정을 비우면 옵셋: 엑셀에서 같은 줄을 찾기 전에 채운다 (12/31)."""
    if values.get("process_code") == "OP01" and values.get("process_detail_id") is None:
        return values | {"process_detail_id": svc.default_detail_id(db, "OP01", "offset")}
    return values


# 같은 줄을 찾는 키: 조건만 다른 단가 줄은 서로 다른 줄이다 (12/31)
_RATE_CONDS = (
    "press", "material", "flutes", "ply", "up_from", "up_to", "printed", "valid_from",
)  # fmt: skip


def _rate_fields(outsource: bool) -> list[Field]:
    who = (
        [Field("partner_id", "외주처", "ref", required=True, ref=OUTSOURCER, in_list=True)]
        if outsource
        else [Field("equipment_id", "설비", "ref", ref=EQUIPMENT)]
    )
    return [
        Field("process_code", "공정", "ref", required=True, ref=PROCESS, in_list=True),
        Field("process_detail_id", "세부 공정", "ref", ref=DETAIL, in_list=True),
        *who,
        Field("unit_code", "과금 단위", "ref", required=True, ref=UNIT, in_list=True),
        Field("base_fee", "기본비(원)", "decimal", default=0, in_list=True),
        Field("unit_price", "단위단가(원)", "decimal", default=0, in_list=True),
        Field("min_charge", "최소 정산(원)", "decimal", default=0, in_list=True),
        # 목록에만: 조건 칸과 구간을 한 칸에
        Field("conditions", "조건·구간", form=False, excel=False, in_list=True),
        Field(
            "needs_price",
            "견적마다 단가 입력",
            "bool",
            default=False,
            help="견적 담당자가 단가를 넣는 공정 (0원에서 시작)",
        ),
        Field(
            "press",
            "판형",
            "choice",
            choices=RATE_PRESS,
            section="적용 조건 (비우면 모두에 적용)",
            help="인쇄 판형, 톰슨은 톰슨기 크기",
        ),
        Field(
            "material",
            "재질",
            "choice",
            choices=RATE_MATERIAL,
            help="원지+원지는 새 견적 계산에서 써요. 외주 발주·생산 원가에는 아직 맞지 않아요",
        ),
        Field("ply", "편면·양면", "choice", choices=RATE_PLY),
        Field("printed", "같은 면 인쇄", "flag", choices={"Y": "있음", "N": "없음"}),
        Field("up_from", "조 수 부터", "int", row="조 수", inline="{}조부터"),
        Field("up_to", "조 수 까지", "int", row="조 수", inline="{}조까지"),
        Field("flutes", "골", "multi", code_type="flute"),
        Field(
            "tier_basis",
            "구간 기준",
            "choice",
            default="sheet",
            choices={"sheet": "매수", "ream": "연수", "area": "시트 면적(㎡)"},
            section="구간 단가 (넣으면 단위단가 대신)",
            help="비우면 매수",
        ),
        Field(
            "tier_linear",
            "구간 사이를 직선으로",
            "bool",
            default=False,
            help="끄면 구간마다 같은 단가, 연수는 올림해서 세요",
        ),
        Field(
            "tiers",
            "구간",
            "rows",
            row_model=ProcessRateTier,
            columns=(
                Field("start", "기준 수량 이상", "decimal", required=True),
                Field("unit_price", "단가(원)", "decimal", required=True),
                Field("min_unit", "장당 최저(원)", "decimal"),
            ),
        ),
        Field(
            "min_unit",
            "장당 최저(원)",
            "decimal",
            section="추가 금액",
            help="매수 × 이 금액보다 적으면 이 금액으로",
        ),
        Field("setup_fee", "세팅비(원)", "decimal", default=0, help="최소 정산과 따로 더해요"),
        Field("spot_fee", "별색 1도마다(원)", "decimal", default=0),
        Field("special_fee", "특별색 1도마다(원)", "decimal", default=0, help="금·은 등"),
        Field("equiv_colors", "환산도수 고정", "int", help="비우면 도수·별색으로 계산"),
        Field(
            "spot_only_min",
            "별색 단독 최소",
            help="원색 없이 별색만 인쇄할 때 별색 수:최소 금액. 예: 3:250000, 4:400000",
        ),
        Field(
            "material_price",
            "원료비 단가(원)",
            "decimal",
            default=0,
            in_list=True,
            section="원료·기타",
            help="잉크·접착제·코팅제 등. 외주 단가에 원료가 포함되면 비워 둬요",
        ),
        Field(
            "material_basis",
            "원료비 기준",
            "choice",
            choices=rules.MATERIAL_BASIS,
            in_list=True,
        ),
        Field("std_loss_rate", "표준 로스율(%)", "percent", in_list=True),
        Field("lead_time_days", "리드타임(일)", "decimal"),
        Field("valid_from", "적용 시작일", "date", in_list=outsource),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ]


_RATE_DESC = (
    "공정비 = MAX(기본비 + 단위단가 × 수량, 최소 정산) "
    "+ 원료비 단가 × 원료비 기준 수량. "
    "과금 단위 SHTC = 매×도수, M2 = ㎡. 같은 공정에 줄이 여럿이면 세부 공정, 맞는 조건 수, "
    "최근 적용 시작일 순서로 골라요. 단가를 바꿔도 이미 낸 발주와 넣은 실적의 금액은 그대로예요."
)

# 공정단가표를 사내·외주로 나눈다 (12/17). 단가는 모두 영업이 관리 (12/26 기준 › 단가 대장)
PROCESS_RATES = MasterSpec(
    key="process-rates",
    title="사내 공정 단가",
    model=ProcessRate,
    edit_perm=perm.RATE_INHOUSE,
    view_perm="data.price",
    description="사내(설비) 공정 + 세부 공정 단가와 표준 로스율, "
    "영업이 관리해요. "
    "외주처 단가가 없을 때 외주 발주에도 써요. " + _RATE_DESC,
    search=("process_code", "note"),
    order_by=("process_code", "id"),
    key_fields=("process_code", "process_detail_id", "equipment_id", *_RATE_CONDS),
    blank_keys=("process_detail_id", "equipment_id", *_RATE_CONDS),
    normalize=_rate_normalize,
    scope=lambda m: m.partner_id.is_(None),
    fixed={"partner_id": None},
    fields=_rate_fields(outsource=False),
    create=_rate_create,  # 출력은 판형을 꼭 고른다 (12/31)
    update=_rate_update,
)

OUTSOURCE_RATES = MasterSpec(
    key="outsource-rates",
    title="외주 공정 단가",
    model=ProcessRate,
    edit_perm=perm.RATE_OUTSOURCE,
    view_perm="data.price",
    description="공정별 외주처 단가, 영업이 관리해요. 생산 확정 때 외주 발주를 이 단가로 "
    "바로 외주처에 보내요. 외주처 단가가 없으면 사내 공정 단가로 작성만 해 둬요. " + _RATE_DESC,
    search=("process_code", "note"),
    order_by=("process_code", "partner_id", "id"),
    key_fields=("process_code", "process_detail_id", "partner_id", *_RATE_CONDS),
    blank_keys=("process_detail_id", *_RATE_CONDS),
    scope=lambda m: m.partner_id.is_not(None),
    fixed={"equipment_id": None},
    fields=_rate_fields(outsource=True),
    create=_rate_create,  # 출력은 판형을 꼭 고른다 (12/31)
    update=_rate_update,
)


def _tooling_fields(kinds: dict[str, str]) -> list[Field]:
    return [
        Field("kind", "종류", "choice", required=True, choices=kinds, in_list=True,
              default=next(iter(kinds))),
        Field("partner_id", "업체", "ref", ref=OUTSOURCER, in_list=True,
              help="비우면 모든 업체 공통 단가"),
        Field("basis", "기준 수량", "choice", required=True, choices=rules.TOOLING_BASIS,
              in_list=True, default="fixed", help="시트 ㎡ = 판 구성 시트 장×폭"),
        Field("unit_price", "단가(원)", "decimal", default=0, in_list=True),
        Field("min_charge", "최소 금액(원)", "decimal", default=0, in_list=True),
        Field("lead_time_days", "리드타임(일)", "decimal"),
        Field("valid_from", "적용 시작일", "date", in_list=True),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ]  # fmt: skip


_TOOLING_DESC = (
    "발주 금액 기본값 = MAX(단가 × 기준 수량, 최소 금액), 그 업체 단가 → 공통 단가 순. "
    "발주할 때 고칠 수 있어요."
)
DIE_RATES = MasterSpec(
    key="die-rates",
    title="목형 단가",
    model=ToolingRate,
    edit_perm=perm.TOOLING_DIE,
    view_perm="data.price",
    description="목형 발주 금액 기준, 영업이 관리해요. " + _TOOLING_DESC,
    search=("note",),
    order_by=("partner_id", "valid_from", "id"),
    key_fields=(),
    scope=lambda m: m.kind == "die",
    fixed={"kind": "die"},
    fields=_tooling_fields({"die": rules.TOOLING_KIND["die"]}),
)
PLATE_TOOL_RATES = MasterSpec(
    key="plate-tool-rates",
    title="박·수지판 단가",
    model=ToolingRate,
    edit_perm=perm.TOOLING_PLATE,
    view_perm="data.price",
    description="박·형압판·수지판 발주 금액 기준, 영업이 관리해요. " + _TOOLING_DESC,
    search=("note",),
    order_by=("kind", "partner_id", "valid_from", "id"),
    key_fields=(),
    scope=lambda m: m.kind.in_(("foil", "resin")),
    fields=_tooling_fields({k: v for k, v in rules.TOOLING_KIND.items() if k != "die"}),
)

PREP_RATES = MasterSpec(
    key="prep-rates",
    title="준비비 기준 단가",
    model=PrepRate,
    edit_perm=perm.TOOLING_PLATE,
    view_perm="data.price",
    description="고객에게 청구하는 준비비 항목별 기본값, 영업이 관리해요. "
    "디자인비·목형비·박·수지판비는 새로 만들 디자인·목형·판이 있을 때만 저절로 들어가고 "
    "(박·수지판비는 판 하나마다), 이미 쓸 수 있는 것이 있거나 기준 단가가 없으면 0원이에요. "
    "다른 항목(샘플비 등)은 영업이 줄에 더할 때 이 값이 먼저 들어가요. "
    "같은 종류가 여럿이면 적용 시작일이 늦은 것을 써요.",
    search=("note",),
    order_by=("kind", "valid_from", "id"),
    key_fields=(),
    fields=[
        Field(
            "kind",
            "준비비 항목",
            "code",
            code_type="prep_kind",
            required=True,
            in_list=True,
            help="항목은 코드표 「준비비 항목」에서 더해요",
        ),
        Field(
            "amount",
            "금액(원)",
            "decimal",
            default=0,
            in_list=True,
            help="박·수지판비는 판 하나 금액",
        ),
        Field("valid_from", "적용 시작일", "date", in_list=True),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)


PROCESS_MATERIALS = MasterSpec(
    key="process-materials",
    title="공정 소모 자재",
    model=ProcessMaterial,
    edit_perm=perm.PROCESS_EDIT,
    description=(
        "공정 단위당 재고에서 빠지는 자재. "
        "출력(OP00)은 판형(대국전·하드롱)마다 쓰는 판재를 넣어요 (판 1장당). 넣지 않으면 "
        "재고를 빼지 않고 판 단가로 계산해요. "
        "Job 판재 소요·출력 실적 차감·다시 출력에 써요. "
        "잉크·접착제 같은 공정 원료는 여기가 아니라 공정단가표 원료비로 잡아요."
    ),
    search=("process_code", "note"),
    order_by=("process_code", "process_detail_id", "id"),
    key_fields=("process_code", "process_detail_id", "item_id"),
    create=_pm_create,
    update=_pm_update,
    fields=[
        Field("process_code", "공정", "ref", required=True, ref=PROCESS, in_list=True),
        Field(
            "process_detail_id",
            "세부 공정",
            "ref",
            ref=DETAIL,
            in_list=True,
            help="출력은 판형(대국전·하드롱)을 꼭 골라요. 다른 공정은 비우면 모든 세부 공정에 공통",
        ),
        Field("item_id", "자재", "ref", required=True, ref=MATERIAL, in_list=True),
        Field(
            "qty_per_unit",
            "단위당 수량",
            "decimal",
            required=True,
            default=1,
            in_list=True,
            help="공정 단위 1개당 (출력: 판 1장당 판재 1장)",
        ),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)

_PRICE_FIELDS = (
    Field("partner_id", "공급사", "ref", required=True, ref=PARTNER, in_list=True),
    Field("price_unit", "단가 단위", "ref", required=True, ref=UNIT, in_list=True),
    Field("unit_price", "단가(원)", "decimal", required=True, in_list=True),
    Field("valid_from", "적용 시작일", "date", in_list=True),
    Field("is_active", "사용", "bool", default=True, form=False),
    NOTE,
)


def _price_scope(category: str) -> Callable[[Any], Any]:
    return lambda m: m.item_id.in_(select(Item.id).where(Item.category == category))


# 자재 구매 단가를 둘로 나눈다 (12/26): 부자재 = 관리, 부속품 = 영업 (기준 › 단가 대장)
MATERIAL_PRICES = MasterSpec(
    key="material-prices",
    title="부자재 구매 단가",
    model=MaterialPrice,
    edit_perm=perm.PRICE_EDIT,
    view_perm="data.price",
    description="부자재(잉크·접착제·판재 등) 공급사별 현재 단가, 관리가 관리해요. "
    "부속품·원지·원단 단가는 기준 › 단가 대장에 넣어요.",
    create=_material_price_create,
    update=_material_price_update,
    search=("note",),
    order_by=("item_id", "partner_id"),
    key_fields=("item_id", "partner_id", "valid_from"),
    scope=_price_scope("R"),
    fields=[
        Field("item_id", "품목", "ref", required=True, ref=SUB_PRICED, in_list=True),
        *_PRICE_FIELDS,
    ],
)
ACCESSORY_PRICES = MasterSpec(
    key="accessory-prices",
    title="부속품 구매 단가",
    model=MaterialPrice,
    edit_perm=perm.ACCESSORY_PRICE,
    view_perm="data.price",
    description="부속품(패드·스티커 등 사서 넣는 것) 공급사별 현재 단가, 영업이 관리해요. "
    "부속품 발주가 이 단가를 써요.",
    create=_material_price_create,
    update=_material_price_update,
    search=("note",),
    order_by=("item_id", "partner_id"),
    key_fields=("item_id", "partner_id", "valid_from"),
    scope=_price_scope("A"),
    fields=[
        Field("item_id", "품목", "ref", required=True, ref=ACC_PRICED, in_list=True),
        *_PRICE_FIELDS,
    ],
)

SHEET_PRICES = MasterSpec(
    key="sheet-prices",
    title="원지·원단 표준 단가",
    model=SheetPrice,
    edit_perm=perm.SHEET_PRICE_EDIT,
    view_perm="data.price",
    description="공급사별 원지(지종·평량·규격)·원단(지종·골유형·규격) 단가. 견적·선발주·발주가 "
    "모두 이 단가를 써요. 규격을 비우면 그 지종의 모든 규격에 쓰는 단가 (연·㎡·kg)예요.",
    search=("paper_type", "mix", "flute", "note"),
    order_by=("category", "partner_id", "paper_type", "mix", "gsm", "flute"),
    create=_sheet_price_create,
    update=_sheet_price_update,
    fields=[
        Field("partner_id", "공급사", "ref", required=True, ref=SUPPLIER, in_list=True),
        Field(
            "category",
            "구분",
            "choice",
            required=True,
            choices={"P": "원지", "S": "원단"},
            in_list=True,
        ),
        Field("paper_type", "지종(원지)", "code", code_type="paper_type", in_list=True),
        Field("gsm", "평량(원지)", "int", in_list=True),
        Field("mix", "지종(원단)", "code", code_type="mix", in_list=True),
        Field("flute", "골유형(원단)", "code", code_type="flute", in_list=True),
        Field("sheet_length", "장(mm)", "int", in_list=True, help="비우면 규격 무관"),
        Field("sheet_width", "폭(mm)", "int", in_list=True),
        Field(
            "price_unit",
            "단가 단위",
            "choice",
            required=True,
            choices=svc.SHEET_PRICE_UNITS,
            default="SHT",
            in_list=True,
        ),
        Field("unit_price", "단가(원)", "decimal", required=True, in_list=True),
        Field("valid_from", "적용 시작일", "date", in_list=True),
        Field("is_active", "사용", "bool", default=True),
        Field(
            "sizes",
            "전지 크기",
            "rows",
            row_model=SheetPriceSize,
            row_key=2,
            columns=(
                Field("sheet_length", "장(mm)", "int", required=True),
                Field("sheet_width", "폭(mm)", "int", required=True),
                Field("ream_price", "연 단가(원)", "decimal"),
                Field("no_flip", "돌리지 않음", "bool"),
            ),
            section="전지와 발주 조건 (새 견적부터 쓰고 지금 단가 계산에는 안 써요)",
            help="살 수 있는 전지. 연 단가 종이는 크기마다 연 단가",
        ),
        Field("order_unit", "발주 단위(매)", "int"),
        Field("variant_margin", "변규격 여유(mm)", "int"),
        Field("oversize_rate", "규격 초과 할증(%)", "percent"),
        Field("discount_rate", "할인율(%)", "percent", help="참고용. 단가는 할인한 값을 넣어요"),
        NOTE,
    ],
)


def _asset_fields(id_label: str, kinds: dict[str, str] | None) -> list[Field]:
    """금형·판 자산 칸. kinds가 있으면 구분을 고르고, 없으면 화면이 정한 구분 (fixed)."""
    kind = (
        [Field("kind", "구분", "choice", required=True, choices=kinds, in_list=True,
               default=next(iter(kinds)), readonly_on_edit=True)]
        if kinds
        else []
    )  # fmt: skip
    detail = (  # 박·형압판: 금박·형압 등 세부 공정. 비우면 모든 박·형압 공정에 사용횟수가 쌓임
        [Field("process_detail_id", "세부 공정", "ref", ref=FOIL_DETAIL,
               help="박·형압판만. 비우면 모든 박·형압 공정에 써요")]
        if kinds
        else []
    )  # fmt: skip
    return [
        Field("code", id_label, in_list=True, auto=True, readonly_on_edit=True),
        Field("mgmt_no", "관리번호", in_list=True, help="사용 중인 것끼리 유일"),
        Field("location_id", "보관 위치", "ref", ref=LOCATION, in_list=True),
        Field(
            "holder_partner_id",
            "지금 있는 곳",
            "ref",
            ref=OUTSOURCER,
            in_list=True,
            readonly_on_edit=True,
            help="비우면 사내. 옮길 때는 외주 발주 화면의 사급 출고·반납으로 (수령 확인)",
        ),
        Field("outsource_no", "외주관리번호", help="외주처가 붙인 번호 (선택)"),
        *kind,
        Field("name", "자산명", required=True, in_list=True),
        Field("customer_id", "고객", "ref", ref=CUSTOMER, in_list=True, readonly_on_edit=True),
        Field(
            "owner",
            "소유",
            "choice",
            choices=rules.ASSET_OWNER,
            help="선택. 고객 소유는 폐기·반환 때 동의",
        ),
        Field(
            "layout_id",
            "처음 만든 판 구성",
            "ref",
            ref=LAYOUT,
            readonly_on_edit=True,
            help="등록하면 그 판 구성 칸에 연결돼요. 다른 판 구성은 판 구성 화면에서 연결해요",
        ),
        *detail,
        Field("maker_partner_id", "제작처", "ref", ref=PARTNER),
        Field("made_on", "제작일", "date"),
        Field("cost", "제작비(원)", "decimal"),
        Field("use_count", "누적 사용횟수", "int", default=0, in_list=True),
        Field("life_count", "기준 수명", "int", in_list=True),
        Field(
            "status", "상태", "choice", choices=rules.ASSET_STATUS, default="active", in_list=True
        ),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ]


def _asset_detail(db: Session, asset: Asset) -> dict[str, Any]:
    from app.domain.mes import assets as consign  # 순환 참조 피하기
    from app.domain.production.models import Job
    from app.domain.sales import die_files

    using = tools.layouts_using(db, asset)  # 이 목형·판을 쓰는 판 구성 (n : 1)
    ids = [lay.id for lay, _ in using]
    return {
        "where": consign.where(db, asset),
        "moves": consign.history(db, asset),
        "open": consign.open_move(db, asset),
        "using": using,
        "numbers": svc.asset_number_log(db, asset.id),  # 관리번호·보관 위치 이력
        # 목형 대장 (12/25): 판의 지금 목형 파일, 이 판들로 생산한 Job·발주서 (최근 20)
        "die_files": die_files.current_by_layout(db, ids) if asset.kind == "MD" else {},
        "jobs": list(
            db.scalars(select(Job).where(Job.layout_id.in_(ids)).order_by(Job.id.desc()).limit(20))
        )
        if ids
        else [],
    }


_ASSET_DESC = (
    "회계상 자산으로 관리하지 않고 번호·위치·판 구성 연결만 둬요. "
    "ID는 구분 + 일련 6 (바뀌지 않음). 관리번호는 보관 위치를 옮기면 바꿔요 "
    "(폐기 안 된 것끼리 유일, 이력 남음). 공정 실적의 투입 시트 수만큼 사용횟수가 쌓여요."
)
# 목형 대장 = 목형실, 박·수지판 대장 = 영업 (12/17, 발주·입고하는 부서가 관리)
ASSETS = MasterSpec(
    key="assets",
    title="목형 대장",
    model=Asset,
    edit_perm=perm.ASSET_EDIT,
    description="목형(MD), 목형실이 관리해요. 목형 입고 때 자동 등록돼요. " + _ASSET_DESC,
    search=("code", "name", "mgmt_no", "outsource_no"),
    create=_asset_create,
    update=_asset_update,
    scope=lambda m: m.kind == "MD",
    fixed={"kind": "MD"},
    detail_template="masters/_asset_moves.html",
    detail_context=_asset_detail,
    fields=_asset_fields("목형 ID", None),
)
PLATE_ASSETS = MasterSpec(
    key="plate-assets",
    title="박·수지판 대장",
    model=Asset,
    edit_perm=perm.ASSET_PLATE,
    description="박·형압판(MT)·플렉소 수지판(MP), 영업이 관리해요 (디자인부는 추가 역할). "
    "박·수지판 발주 화면에서 입고하면 자동 등록되고, 등록된 판 구성은 다음 생산 확정 때 "
    "다시 발주하지 않아요. " + _ASSET_DESC,
    search=("code", "name", "mgmt_no", "outsource_no"),
    order_by=("kind", "code"),
    create=_asset_create,
    update=_asset_update,
    scope=lambda m: m.kind.in_(tuple(rules.PLATE_ASSET_KIND)),
    detail_template="masters/_asset_moves.html",
    detail_context=_asset_detail,
    fields=_asset_fields("판 ID", rules.PLATE_ASSET_KIND),
)


def _equipment_detail(db: Session, eq: Equipment) -> dict[str, Any]:
    return {
        "logs": svc.equipment_logs(db, eq),
        "kinds": EQUIPMENT_LOG_KIND,
        "statuses": EQUIPMENT_STATUS,
        "status_default": svc.LOG_STATUS_DEFAULT,
        "today": clock.today(),
        "partners": list(
            db.scalars(select(Partner).where(Partner.is_active.is_(True)).order_by(Partner.name))
        ),
        "numbers": svc.equipment_number_log(db, eq.id),  # 관리번호·설치 위치 이력 (12/17)
    }


def _equipment_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    return svc.create_equipment(db, values)


def _equipment_update(db: Session, obj: Any, values: dict[str, Any]) -> Any:
    return svc.update_equipment(db, obj, values)


EQUIPMENTS = MasterSpec(
    key="equipment",
    title="설비 대장",
    model=Equipment,
    edit_perm=perm.EQUIPMENT_EDIT,
    description="인쇄기 등 설비 대장: 규격·판 규격·속도, 설치 위치·담당자, 정기 점검 주기. "
    "가동 상태는 태그로 표시만 해요. 점검·수리·고장 이력을 넣으면 상태와 다음 점검일이 "
    "바뀌어요. 설비 관리는 관리부: 수정은 관리부, 이력은 관리부·생산관리·현장. "
    "모든 설비의 이력은 관리 › 설비 › 수리 내역. "
    "번호는 목형과 같은 기준: 설비 ID는 구분 + 일련 6 (자동, 바뀌지 않음), "
    "관리번호는 설치 위치를 옮기면 바꿀 수 있어요 (사용 중인 같은 구분끼리 유일, 이력 남음).",
    search=("code", "mgmt_no", "name", "model", "maker", "serial_no", "note"),  # 비고 = 예전 ID
    create=_equipment_create,
    update=_equipment_update,
    detail_template="masters/_equipment_logs.html",
    detail_context=_equipment_detail,
    fields=[
        Field("code", "설비 ID", in_list=True, auto=True, readonly_on_edit=True),
        Field("mgmt_no", "관리번호", in_list=True, help="사용 중인 같은 구분끼리 유일"),
        Field(
            "kind",
            "구분",
            "code",
            required=True,
            code_type="equipment_kind",
            in_list=True,
            readonly_on_edit=True,
            help="설비 ID 앞 2자리. 구분 목록은 코드표(설비 구분)에서 고쳐요",
        ),
        Field("name", "설비명", required=True, in_list=True),
        Field("process_code", "공정", "ref", ref=PROCESS, in_list=True),
        Field(  # 태그로 표시만: 점검·수리 이력을 넣을 때 바뀐다 (12/14)
            "status",
            "가동 상태",
            "choice",
            choices=EQUIPMENT_STATUS,
            in_list=True,
            form=False,
            excel=False,
            chips={"running": "green", "maintenance": "yellow", "broken": "red"},
        ),
        Field("maker", "제조사"),
        Field("model", "모델", in_list=True),
        Field("serial_no", "제조번호"),
        Field("installed_on", "설치일", "date"),
        Field("location_id", "설치 위치", "ref", ref=LOCATION, in_list=True),
        Field("manager", "담당자", in_list=True),
        Field(
            "press",
            "판형",
            "choice",
            choices=rules.PRESS,
            in_list=True,
            help="인쇄기: 이 기계에 배정하면 출력이 이 판형으로 바뀌어요",
        ),
        Field("max_sheet_length", "최대 시트 장(mm)", "int"),
        Field("max_sheet_width", "최대 시트 폭(mm)", "int"),
        Field("min_sheet_length", "최소 시트 장(mm)", "int"),
        Field("min_sheet_width", "최소 시트 폭(mm)", "int"),
        Field("plate_length", "판 장(mm)", "int"),
        Field("plate_width", "판 폭(mm)", "int"),
        Field("max_colors", "최대 도수", "int", in_list=True),
        Field(
            "sheets_per_hour",
            "인쇄 속도(매/시)",
            "int",
            help="예상 작업 시간 계산 (비우면 운영 설정값)",
        ),
        Field("inspection_cycle_days", "정기 점검 주기(일)", "int"),
        Field(
            "next_inspection_on",
            "다음 점검일",
            "date",
            in_list=True,
            help="정기 점검을 이력에 넣으면 점검일 + 주기로 바뀌어요",
        ),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)

WAREHOUSES = MasterSpec(
    key="warehouses",
    title="창고",
    model=Warehouse,
    edit_perm=perm.WAREHOUSE_EDIT,
    description="사내 창고와 외주처 창고(사급·보관 자산 위치). "
    "창고 안 위치는 창고 상세에서 여러 개 추가·수정해요 (예: 목형창고 A01, A02). "
    "공정을 고르면 그 공정의 완료 재고 창고가 돼요.",
    fields=[
        Field("code", "창고 코드", required=True, in_list=True, readonly_on_edit=True),
        Field("name", "창고명", required=True, in_list=True),
        Field(
            "kind",
            "구분",
            "choice",
            required=True,
            choices={"internal": "사내", "partner": "외주처"},
            in_list=True,
        ),
        Field("partner_id", "외주처", "ref", ref=PARTNER, in_list=True),
        Field(
            "process_code",
            "공정 완료 재고",
            "ref",
            ref=PROCESS,
            in_list=True,
            help="고르면 이 공정에서 끝난 완제품이 이 창고에 먼저 쌓여요",
        ),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
    detail_template="masters/_warehouse_locations.html",
    detail_context=lambda db, wh: {"locations": svc.warehouse_locations(db, wh.id)},
)

LOCATIONS = MasterSpec(
    key="locations",
    title="위치",
    model=Location,
    edit_perm=perm.WAREHOUSE_EDIT,
    description="창고 안 위치 (예: 목형창고 A01, A02). 원자재·완제품 Lot과 목형·금형 등 "
    "자산의 보관 위치로 골라요. 위치 키는 창고코드-위치코드예요.",
    search=("code", "name", "full_code"),
    order_by=("warehouse_id", "code"),
    key_fields=("warehouse_id", "code"),
    fields=[
        Field(
            "warehouse_id",
            "창고",
            "ref",
            required=True,
            ref=WAREHOUSE,
            in_list=True,
            readonly_on_edit=True,
        ),
        Field("code", "위치 코드", required=True, in_list=True, readonly_on_edit=True),
        Field("full_code", "위치 키", in_list=True, form=False, excel=False),
        Field("name", "이름", in_list=True),
        Field("is_active", "사용", "bool", default=True, form=False),
    ],
)


# ---------------------------------------------------------------- 품목·구성품·라우팅 (엑셀 전용)

_ITEM_COMMON = [
    Field("code", "품목코드", auto=True, help="비우면 자동 채번, 넣으면 형식 확인 후 그대로 (J26)"),
    Field("name", "품목명", required=True),
    Field("last_order_date", "최근 주문일", "date"),
]
_ITEM_FIELDS: dict[str, list[Field]] = {
    "P": [
        Field("paper_type", "지종", "code", required=True, code_type="paper_type"),
        Field("gsm", "평량", "int", required=True),
    ],
    "S": [
        Field("mix", "지종", "code", required=True, code_type="mix"),
        Field("flute", "골유형", "code", required=True, code_type="flute"),
    ],
    "R": [
        Field("sub_category", "분류", "code", required=True, code_type="r_category"),
        Field("base_unit", "기준 단위", "ref", required=True, ref=UNIT),
    ],
    "A": [Field("sub_category", "분류", "code", required=True, code_type="a_category")],
}
_PRODUCT_FIELDS = [
    Field("customer_id", "고객", "ref", required=True, ref=CUSTOMER),
    Field(
        "production_type",
        "원지·원단",
        "choice",
        choices=rules.PRODUCTION_TYPE,
        help="원지만 → 원지, 원지+원단 → 합지, 원단만 → 골판지 태그. "
        "자재 칸과 기본 공정이 정해져요",
    ),
    Field("sabari", "싸바리", "bool", help="예면 싸바리 태그, 탈지 후 싸바리 외주"),
    Field("length", "장(박스 규격 mm)", "decimal"),
    Field("width", "폭(박스 규격 mm)", "decimal"),
    Field("height", "고(박스 규격 mm)", "decimal"),
    Field("blank_length", "칼사이즈 장(mm)", "decimal"),
    Field("blank_width", "칼사이즈 폭(mm)", "decimal"),
    Field(
        "base_sheet_item_id",
        "기준 원지·원단",
        "ref",
        ref=Ref(Item, where=lambda m: m.category.in_(("P", "S"))),
        help="원지만·원지+원단 = 원지, 원단만 = 원단",
    ),
    Field(
        "base_liner_item_id",
        "합지 원단",
        "ref",
        ref=Ref(Item, where=lambda m: m.category == "S"),
        help="원지+원단만",
    ),
    Field("print_method", "인쇄 방식", "choice", choices=rules.PRINT_METHOD),
    # 도수·별색은 면마다 한 줄 (12/25)
    Field("front_colors", "앞면 도수", "int", row="앞면 도수·별색", inline="도수 {}"),
    Field("front_spot", "앞면 별색", "int", row="앞면 도수·별색", inline="별색 {}"),
    Field("back_colors", "뒷면 도수", "int", row="뒷면 도수·별색", inline="도수 {}"),
    Field("back_spot", "뒷면 별색", "int", row="뒷면 도수·별색", inline="별색 {}"),
    Field("coating", "코팅", "multi", detail_of="OP02"),
    Field("finishes", "후가공", "multi", detail_of="OP03"),
    Field(
        "finish_design",
        "후가공 디자인 정보",
        "textarea",
        help="제품마다 다른 박·형압 위치·내용 (디자인 확인). 후가공 종류는 판 사양",
    ),
    Field("board_spec", "싸바리 보드 사양", help="두께·재질·규격 (싸바리)"),
    Field("board_supply", "보드 조달", "choice", choices=rules.BOARD_SUPPLY),
    Field(
        "resin_plate_supply",
        "수지판 조달",
        "choice",
        choices=rules.RESIN_PLATE_SUPPLY,
        help="원단만 고를 때 (플렉소)",
    ),
]
# 완제품 입력 순서·묶음 (12/14): 원지·원단은 조합을 고르지 않고 품목을 골라 조합이 정해진다
_F_PICKS = [
    Field(
        "procurement",
        "조달 방식",
        "choice",
        choices=rules.PROCUREMENT_F,
        help="비우면 생산. 구매 = 사서 파는 품목 (공정·판 구성 없음)",
    ),
    Field(
        "paper_item_id",
        "원지",
        "ref",
        ref=Ref(Item, where=lambda m: m.category == "P"),
    ),
    Field("paper_length", "원지 규격 장(mm)", "int", help="결 방향. 788×1091 ≠ 1091×788"),
    Field("paper_width", "원지 규격 폭(mm)", "int"),
    Field("board_item_id", "원단", "ref", ref=Ref(Item, where=lambda m: m.category == "S")),
    Field("board_length", "원단 규격 장(mm)", "int", help="원지 규격과 달라도 돼요"),
    Field("board_width", "원단 규격 폭(mm)", "int"),
    Field("sabari", "싸바리", "bool", help="탈지 후 싸바리 외주"),
    # 포장단위 (12/25 결속단위 → 포장단위): 「박스당 N개 · 파렛트당 N박스」 한 줄 + 기준 파렛트
    Field(
        "bundle_qty",
        "박스당 개수(EA)",
        "int",
        row="포장 수량",
        inline="박스당 {}개",
        aliases=("결속단위(EA/속)",),
    ),
    Field(
        "pallet_bundles",
        "파렛트당 박스 수",
        "int",
        row="포장 수량",
        inline="파렛트당 {}박스",
        aliases=("파레트 적재수(속)",),
    ),
    Field(
        "base_pallet_id",
        "기준 파렛트",
        "ref",
        ref=Ref(PalletType, where=lambda m: m.is_active),
        help="기준 › 파렛트에서 골라요. 포장 정보를 넣을 때 먼저 골라져요",
    ),
]
# 판 정보 / 박스 정보 (12/24 판 대장·박스 정보 분리): 판 정보 묶음은 판(판 대장)에 저장돼
# 같은 판의 제품이 함께 쓰고, 박스 정보는 제품마다
F_GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("기본", ("code", "customer_id", "procurement", "name")),
    (
        "원지·원단",
        (
            "paper_item_id",
            "paper_length",
            "paper_width",
            "board_item_id",
            "board_length",
            "board_width",
            "sabari",
        ),
    ),
    ("칼사이즈", ("blank_length", "blank_width")),
    (
        "인쇄 정보",
        (
            "print_method",
            "resin_plate_supply",
            "front_colors",
            "front_spot",
            "back_colors",
            "back_spot",
        ),
    ),
    ("코팅·후가공", ("coating", "finishes")),
    ("박스 규격", ("length", "width", "height")),
    ("싸바리 보드", ("board_spec", "board_supply")),
    ("후가공 디자인", ("finish_design",)),
    ("포장단위", ("bundle_qty", "pallet_bundles", "base_pallet_id")),
    ("기타", ("last_order_date", "note")),
]
# 판 정보 묶음 (판 대장에 저장)
PLATE_GROUPS = ("원지·원단", "칼사이즈", "인쇄 정보", "코팅·후가공")
PLATE_GROUP_FIELDS = frozenset(n for t, names in F_GROUPS if t in PLATE_GROUPS for n in names)
# 묶음 제목 옆 설명 (완제품·구성품)
PLATE_NOTE = "판 사양이라 같은 판의 제품이 함께 써요"
F_GROUP_NOTES = {
    "원지·원단": "원지만 → 원지, 원단만 → 원단(골판지), 둘 다 → 원지+원단(합지). "
    "규격은 재단해 받는 시트 크기로, 견적·발주·재고에 써요. 싸바리는 원지만 고를 때. " + PLATE_NOTE,
    "싸바리 보드": "보드 사양·조달은 싸바리일 때만 (보드 사양은 선택)",
    "박스 규격": "소수 2자리까지",
    "칼사이즈": "소수 2자리까지, 목형실 최종 확정. 목형과 1:1이라 " + PLATE_NOTE,
    "인쇄 정보": "디자인실 최종 확정. " + PLATE_NOTE,
    "코팅·후가공": "여러 개 고를 수 있어요. 선택한 순서대로 공정에 반영돼요. " + PLATE_NOTE,
    "후가공 디자인": "박 종류·위치·면적 등 제품마다",
}
# 구성품도 같은 형태 (12/14). 조달은 구매·제조·혼용, 기본 묶음에 판매 가능.
# 박스 정보는 장·폭·고만 (12/26): 생산 공정은 판을 따르고 나머지는 상위 제품에 투입·포장된다
I_SKIP_GROUPS = ("싸바리 보드", "후가공 디자인", "포장단위")
_I_PICKS = [
    Field("procurement", "조달 방식", "choice", choices=rules.PROCUREMENT),
    Field("sellable", "판매 가능", "bool"),
]
I_GROUPS = [
    ("기본", ("code", "customer_id", "procurement", "sellable", "name"))
    if t == "기본"
    else (t, names)
    for t, names in F_GROUPS
    if t not in I_SKIP_GROUPS
]
PRODUCT_GROUPS = {"F": F_GROUPS, "I": I_GROUPS}
_PRODUCT_ALL = {
    "F": {f.name: f for f in (*_ITEM_COMMON, *_PRODUCT_FIELDS, *_F_PICKS, NOTE)},
    "I": {f.name: f for f in (*_ITEM_COMMON, *_PRODUCT_FIELDS, *_F_PICKS, *_I_PICKS, NOTE)},
}


def item_fields(category: str) -> list[Field]:
    if (groups := PRODUCT_GROUPS.get(category)) is not None:
        by_name = _PRODUCT_ALL[category]
        return [by_name[n] for _, names in groups for n in names]
    return [*_ITEM_COMMON[:2], *_ITEM_FIELDS[category], *_ITEM_COMMON[2:], NOTE]


def item_groups(category: str, fields: list[Field]) -> list[tuple[str, list[Field]]]:
    """입력 화면 묶음 (완제품·구성품). 없는 칸(수정 때 잠긴 칸)은 빼고, 빈 묶음도 뺀다."""
    if (product_groups := PRODUCT_GROUPS.get(category)) is None:
        return [("", fields)]
    by_name = {f.name: f for f in fields}
    groups = [(t, [by_name[n] for n in names if n in by_name]) for t, names in product_groups]
    return [(t, fs) for t, fs in groups if fs]


# 제품 시트의 판 칸 (12/25 판 대장 4단계): 판 대장의 판에 앉힌다. 비우면 이 줄의 판 칸으로 독판
PLATE_CODE = Field(
    "plate_code",
    "판 코드·이름",
    form=False,
    help="판 대장(판 시트)의 판 코드나 같은 고객의 판 이름. 넣으면 그 판에 앉히고 이 줄의 판 칸"
    "(원지·원단·칼사이즈·인쇄·코팅·후가공)은 쓰지 않아요. 비우면 이 줄의 판 칸으로 독판을 만들어요",
)
PLATE_UP = Field(
    "plate_up", "조", "int", form=False, help="판 코드를 넣었을 때 그 판의 조 (기본 1)"
)


def _plate_by_name(db: Session, name: str, customer_id: Any) -> Layout | None:
    """같은 고객의 판 이름으로 찾는다 (수집 템플릿은 이름으로 적는다). 여럿이면 코드로 적게."""
    if not customer_id:
        return None
    found = db.scalars(
        select(Layout).where(
            Layout.customer_id == customer_id,
            Layout.name == name,
            Layout.status != "stopped",
            Layout.code_pending.is_(False),
        )
    ).all()
    if len(found) > 1:
        raise BusinessError(
            f"이름이 {name}인 판이 {len(found)}개예요: {', '.join(x.code for x in found)}",
            "판 코드로 적어 주세요.",
        )
    return found[0] if found else None


def _plate_of_code(db: Session, code: Any, customer_id: Any) -> Layout:
    text = str(code).strip()
    lay = db.scalar(select(Layout).where(Layout.code == text)) or _plate_by_name(
        db, text, customer_id
    )
    if lay is None:
        raise BusinessError(f"판 대장에 없는 판이에요: {code}", "판 시트를 먼저 올려 주세요.")
    if customer_id and lay.customer_id != customer_id:
        raise BusinessError(f"{lay.code}은(는) 다른 고객의 판이에요.")
    return lay


def _item_import(category: str):
    def create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
        code = values.pop("code", None)
        plate_code = values.pop("plate_code", None)
        up = values.pop("plate_up", None) or 1
        existing = db.scalar(select(Item).where(Item.code == code)) if code else None
        allow = options.get("allow_duplicate", False)
        if existing is not None:
            if existing.category != category:
                raise BusinessError(
                    f"{code}은(는) {rules.CATEGORIES[existing.category]} 품목이에요."
                )
            changes = {k: v for k, v in values.items() if v is not None}  # 빈 칸은 그대로 둔다
            if plate_code:
                lay = _plate_of_code(db, plate_code, existing.customer_id)
                changes = {k: v for k, v in changes.items() if k not in PLATE_GROUP_FIELDS}
                if existing.base_layout_id != lay.id:
                    svc.seat_on_plate(db, existing, lay, up)
            return Upserted(svc.update_item(db, existing, changes, allow_duplicate=allow), "update")
        plate = _plate_of_code(db, plate_code, values.get("customer_id")) if plate_code else None
        return Upserted(
            svc.create_item(
                db, category, values, allow_duplicate=allow, code=code, plate=plate, up=up
            ),
            "create",
        )

    return create


# 판 대장 엑셀 (12/25 판 대장 4단계): 판 시트. 판 칸은 품목 양식과 같은 이름·설명
_LAYOUT_CODE = Field(
    "code",
    "판 코드",
    help="비우면 같은 고객의 같은 판 이름이 있으면 그 판을 고치고, 없으면 새로 매겨요. 판 대장에 "
    "있는 코드면 그 판을 고치고, 없는 코드면 그 코드로 만들어요(미리 매긴 이관 코드, 고객 자리가 "
    "맞아야 해요)",
)


def _layout_fields() -> list[Field]:
    by_name = _PRODUCT_ALL["F"]
    plate = [by_name[n] for t, names in F_GROUPS if t in PLATE_GROUPS for n in names]
    return [
        _LAYOUT_CODE,
        by_name["customer_id"],
        Field("name", "판 이름", required=True, help="비우면 판 코드. 보통 앉을 제품 이름"),
        *plate,
        NOTE,
    ]


def _layout_import(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    code = values.pop("code", None)
    if code:
        existing = db.scalar(select(Layout).where(Layout.code == code))
    else:
        existing = _plate_by_name(db, str(values.get("name") or ""), values.get("customer_id"))
    if existing is not None:
        changes = {k: v for k, v in values.items() if v is not None}  # 빈 칸은 그대로 둔다
        return Upserted(svc.save_plate(db, changes, lay=existing), "update")
    return Upserted(svc.save_plate(db, values, code=code), "create")


LAYOUTS = MasterSpec(
    key="plates",
    title="판 대장",
    model=Layout,
    edit_perm=perm.ITEM_PERM["F"],
    screens=False,
    key_fields=(),
    fields=_layout_fields(),
    description="판 대장 일괄 등록 (판 시트). 판을 먼저 올린 뒤 완제품·구성품 시트의 "
    "판 코드 칸으로 제품을 앉혀요. 제품 시트만 올리면 줄마다 독판이 생겨요.",
    create=_layout_import,
)


def _item_spec(category: str) -> MasterSpec:
    return MasterSpec(
        key=f"items-{category}",
        title=f"품목 ({rules.CATEGORIES[category]})",
        model=Item,
        edit_perm=perm.ITEM_PERM[category],
        screens=False,
        key_fields=(),
        fields=item_fields(category)
        + ([PLATE_CODE, PLATE_UP] if category in rules.SPEC_CATEGORIES else []),
        description=f"{rules.CATEGORIES[category]} 품목 일괄 등록. "
        "빠진 필수 칸이 있으면 '미완'으로 등록돼요."
        + (
            " 판 코드를 넣으면 판 대장의 그 판에 앉아요 (판 칸은 쓰지 않음)."
            if category in rules.SPEC_CATEGORIES
            else ""
        ),
        import_options={
            "allow_duplicate": "비슷한 품목(같은 고객·품목명·박스 규격·태그)이 있어도 등록"
        },
        create=_item_import(category),
    )


def _component_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    parent = db.get(Item, values.pop("parent_item_id"))
    assert parent is not None
    existing = db.scalar(
        select(ProductComponent).where(
            ProductComponent.parent_item_id == parent.id,
            ProductComponent.child_item_id == values["child_item_id"],
        )
    )
    if existing:
        changes = {k: v for k, v in values.items() if v is not None}
        return Upserted(svc.update_component(db, existing, changes), "update")
    return Upserted(svc.add_component(db, parent, values), "create")


def _routing_create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
    item = db.get(Item, values.pop("item_id"))
    assert item is not None
    # 분할 전 공정은 기준 판의 줄, 분할 뒤 공정은 제품의 줄 (12/24)
    owner = svc.routing_owner(db, item, values["process_code"])
    col = RoutingLine.layout_id if isinstance(owner, Layout) else RoutingLine.item_id
    existing = db.scalar(
        select(RoutingLine).where(col == owner.id, RoutingLine.seq == values["seq"])
    )
    if existing:
        changes = {k: v for k, v in values.items() if v is not None}
        return Upserted(svc.update_routing_line(db, existing, changes), "update")
    return Upserted(svc.add_routing_line(db, item, values), "create")


COMPONENTS = MasterSpec(
    key="components",
    title="구성품",
    model=ProductComponent,
    edit_perm=perm.ITEM_EDIT,
    screens=False,
    key_fields=(),
    description="제품 구성품 한 단계: 속지·인서트, 패드 등 부속품. 상위 1EA당 개수. "
    "같은 상위·구성품 줄이 있으면 고쳐요.",
    create=_component_create,
    fields=[
        Field("parent_item_id", "상위 제품", "ref", required=True, ref=PRODUCT),
        Field(
            "child_item_id",
            "구성품",
            "ref",
            required=True,
            ref=Ref(Item, where=lambda m: m.category.in_(rules.COMPONENT_CATEGORIES)),
        ),
        Field("qty", "개수(상위 1EA당)", "decimal", required=True),
        Field(
            "supply",
            "조달",
            "choice",
            choices=rules.COMPONENT_SUPPLY,
            help="비우면 부속품·구매 속지 = 구매, 그 외 = 같은 판",
        ),
        Field(
            "packing",
            "포장 방식",
            "choice",
            choices=rules.COMPONENT_PACKING,
            default="input",
            help="공정 투입 = 결합 공정에 넣어 같이 포장. 별도 포장 = 공정에 넣지 않고 따로 포장"
            "(구매 부속품은 출하에서 같이 포장), 완제품 출하 때 재고 차감",
        ),
        Field(
            "input_process_code",
            "결합 공정",
            "ref",
            ref=PROCESS,
            help="공정 투입일 때만 (예: 접착, 조립). 비우면 마지막 공정",
        ),
        Field("seq", "순번", "int"),
        NOTE,
    ],
)

ROUTING = MasterSpec(
    key="routing",
    title="공정",
    model=RoutingLine,
    edit_perm=perm.ROUTING_EDIT,
    screens=False,
    key_fields=(),
    description="품목 기본 공정 줄. 순번은 10 단위. 같은 품목·순번 줄이 있으면 고쳐요. "
    "비고는 품목·판의 비고 탭에서 공정을 골라 적어요 (12/26).",
    create=_routing_create,
    fields=[
        Field("item_id", "품목", "ref", required=True, ref=PRODUCT),
        Field("seq", "순번", "int", required=True),
        Field("process_code", "공정", "ref", required=True, ref=PROCESS),
        Field("process_detail_id", "세부 공정", "ref", ref=DETAIL),
        Field("is_outsourced", "외주", "bool", default=False),
        Field("partner_id", "외주처", "ref", ref=OUTSOURCER),
        Field("loss_rate", "로스율(%)", "percent", help="비우면 공정단가표 기본값"),
        Field("lead_time_days", "리드타임(일)", "decimal"),
    ],
)


def _pallet_detail(db: Session, pt: PalletType) -> dict[str, Any]:
    from app.domain.mes import packing

    return {"stock": packing.stock(db).get(pt.id, 0), "moves": packing.moves(db, pt.id, 20)}


PALLETS = MasterSpec(
    key="pallets",
    title="파렛트",
    model=PalletType,
    edit_perm="production.pallet.edit",
    description="포장에 쓰는 파렛트 종류 (12/23): 종류(예: KCC·KPP·자사·일회용)·재질·규격. "
    "마지막 공정(탈지·접착·조립)에서 포장 정보를 넣을 때 파렛트마다 골라요. 쓴 만큼 재고에서 "
    "빠지고, 입고·출고(용도: 고객 납품용·외주 공정용 등)·조정은 "
    "출하 › 재고 관리 › 파렛트 재고에서 넣어요.",
    search=("code", "name", "kind", "note"),
    detail_template="masters/_pallet_stock.html",
    detail_context=_pallet_detail,
    fields=[
        Field("code", "파렛트 코드", required=True, in_list=True, readonly_on_edit=True),
        Field("name", "이름", required=True, in_list=True, help="예: KCC 목재 1100×1100"),
        Field("kind", "종류", in_list=True, help="예: KCC, KPP, 자사, 일회용"),
        Field("material", "재질", "choice", choices=PALLET_MATERIALS, in_list=True),
        Field("length", "규격 장(mm)", "int", in_list=True),
        Field("width", "규격 폭(mm)", "int", in_list=True),
        Field("height", "높이(mm)", "int", help="포장 고를 잴 때 참고"),
        Field(
            "returnable",
            "회수 대상",
            "bool",
            in_list=True,
            help="임대 파렛트(KCC·KPP 등): 출하로 나가면 고객에게서 돌려받아 회수 입고해요",
        ),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)

SPECS: dict[str, MasterSpec] = {
    s.key: s
    for s in [
        CUSTOMERS,
        *CUSTOMER_PARTS.values(),
        PARTNERS,
        PROCESSES,
        PROCESS_DETAILS,
        ROUTING_TEMPLATES,
        PROCESS_RATES,
        OUTSOURCE_RATES,
        DIE_RATES,
        PLATE_TOOL_RATES,
        PREP_RATES,
        PROCESS_MATERIALS,
        MATERIAL_PRICES,
        ACCESSORY_PRICES,
        SHEET_PRICES,
        ASSETS,
        PLATE_ASSETS,
        EQUIPMENTS,
        WAREHOUSES,
        LOCATIONS,
        PALLETS,
        CODES,
        LAYOUTS,
        *(_item_spec(c) for c in rules.CATEGORIES),
        COMPONENTS,
        ROUTING,
    ]
}
