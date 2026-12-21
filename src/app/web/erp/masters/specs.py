"""기준정보 마스터 정의. 칸을 바꾸면 화면·엑셀 양식·검증이 함께 바뀐다.

엑셀 일괄 등록(정제 데이터 적재, 개발 계획 F8·M1)도 같은 정의를 쓴다.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import clock, numbering
from app.core.errors import BusinessError
from app.core.units import Unit
from app.domain.masterdata import permissions as perm
from app.domain.masterdata import rules, tools
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import (
    EQUIPMENT_LOG_KIND,
    EQUIPMENT_STATUS,
    Asset,
    CodeValue,
    Customer,
    Equipment,
    Item,
    Layout,
    Location,
    MaterialPrice,
    Partner,
    Process,
    ProcessDetail,
    ProcessMaterial,
    ProcessRate,
    ProductComponent,
    RoutingLine,
    RoutingTemplate,
    SheetPrice,
    ToolingRate,
    Warehouse,
)
from app.web.erp.masters.engine import (
    Field,
    MasterSpec,
    Ref,
    Upserted,
    default_create,
    default_update,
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
PRICED = Ref(Item, where=lambda m: m.category.in_(("R", "A")))  # 원지·원단은 표준 단가 (12/20)
PRODUCT = Ref(Item, where=lambda m: m.category.in_(("F", "I")))
DETAIL = Ref(ProcessDetail, scope_field="process_code")
FOIL_DETAIL = Ref(ProcessDetail, where=lambda m: m.process_code == "OP03")  # 박·형압 세부 공정
WAREHOUSE = Ref(Warehouse)
EQUIPMENT = Ref(Equipment)
LAYOUT = Ref(Layout)
LOCATION = Ref(Location, key_attr="full_code", label_attr="label")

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

CODES = MasterSpec(
    key="codes",
    title="코드표",
    model=CodeValue,
    edit_perm=perm.CODE_EDIT,
    description="지종·골유형·분류 코드 (검토 중). 값 추가는 작성 부서가 요청해요.",
    search=("code", "name", "type"),
    order_by=("type", "sort_order", "code"),
    key_fields=("type", "code"),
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
            help="영문 대문자·숫자 (N2)",
        ),
        Field("name", "이름", required=True, in_list=True),
        Field("sort_order", "정렬", "int", default=0),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)

CUSTOMERS = MasterSpec(
    key="customers",
    title="거래처(고객)",
    model=Customer,
    edit_perm=perm.PARTY_EDIT,
    description="고객 코드는 숫자 4자리 (검토 중). 비우면 자동으로 매겨요.",
    search=("code", "name", "legacy_code", "biz_no"),
    create=_numbered("customer", Customer),
    fields=[
        Field("code", "고객 코드", in_list=True, auto=True, readonly_on_edit=True),
        Field("name", "고객명", required=True, in_list=True),
        Field("biz_no", "사업자번호", in_list=True),
        Field("contact_name", "담당자"),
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
        Field("delivery_place", "납품장소", "textarea", help="출하 납품처 기본값 (비우면 주소)"),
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
        Field("uses_sheet", "시트 로스 계산", "bool", in_list=True, help="OP00 소부는 제외"),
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
            help="공정마다 하나. 세부 공정을 비운 줄은 이것으로 봐요 (예: 접착 → 단면접착)",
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
    description="제품군별 표준 공정 순서. 품목 공정을 여기서 시작해요.",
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
        Field(
            "material_price",
            "원료비 단가(원)",
            "decimal",
            default=0,
            in_list=True,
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
    "과금 단위 SHTC = 매×도수, M2 = ㎡. 적용 시작일이 지난 것 중 가장 최근 것을 써요."
)

# 공정단가표를 부서별로 나눈다 (12/17): 사내 공정 단가 = 생산관리, 외주처 단가 = 영업
PROCESS_RATES = MasterSpec(
    key="process-rates",
    title="사내 공정 단가",
    model=ProcessRate,
    edit_perm=perm.PROCESS_EDIT,
    view_perm="data.price",
    description="사내(설비) 공정 + 세부 공정 단가와 표준 로스율, "
    "생산관리가 관리. "
    "외주처가 없을 때 외주 발주·견적의 일반 단가로도 써요. " + _RATE_DESC,
    search=("process_code", "note"),
    order_by=("process_code", "id"),
    key_fields=("process_code", "process_detail_id", "equipment_id", "valid_from"),
    scope=lambda m: m.partner_id.is_(None),
    fixed={"partner_id": None},
    fields=_rate_fields(outsource=False),
    create=_rate_create,  # 소부 세부 공정 비우면 CTP (12/17)
    update=_rate_update,
)

OUTSOURCE_RATES = MasterSpec(
    key="outsource-rates",
    title="외주 공정 단가",
    model=ProcessRate,
    edit_perm=perm.RATE_OUTSOURCE,
    view_perm="data.price",
    description="공정별 외주처 단가, 영업이 관리해요. 생산 확정 때 외주 발주를 이 단가로 "
    "바로 외주처에 보내요. 외주처 단가가 없으면 사내 공정 단가(일반 단가)로 작성만 해 둬요. "
    + _RATE_DESC,
    search=("process_code", "note"),
    order_by=("process_code", "partner_id", "id"),
    key_fields=("process_code", "process_detail_id", "partner_id", "valid_from"),
    scope=lambda m: m.partner_id.is_not(None),
    fixed={"equipment_id": None},
    fields=_rate_fields(outsource=True),
    create=_rate_create,  # 소부 세부 공정 비우면 CTP (12/17)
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
    description="목형 발주 금액 기준, 목형실이 관리해요. " + _TOOLING_DESC,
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


PROCESS_MATERIALS = MasterSpec(
    key="process-materials",
    title="공정 소모 자재",
    model=ProcessMaterial,
    edit_perm=perm.PROCESS_EDIT,
    description=(
        "공정 단위당 재고에서 빠지는 자재. "
        "소부(OP00)는 판 종류마다 판재가 달라요: CTP판 → CTP 판재, PS판 → PS 판재 (판 1장당). "
        "Job 판재 소요·소부 실적 차감·재소부에 써요. "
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
            help="소부는 판 종류(CTP·PS)를 꼭 골라요. 다른 공정은 비우면 모든 세부 공정에 공통",
        ),
        Field("item_id", "자재", "ref", required=True, ref=MATERIAL, in_list=True),
        Field(
            "qty_per_unit",
            "단위당 수량",
            "decimal",
            required=True,
            default=1,
            in_list=True,
            help="공정 단위 1개당 (소부: 판 1장당 판재 1장)",
        ),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
    ],
)

MATERIAL_PRICES = MasterSpec(
    key="material-prices",
    title="자재 구매 단가",
    model=MaterialPrice,
    edit_perm=perm.PRICE_EDIT,
    view_perm="data.price",
    description="부자재·부속품 공급사별 현재 단가. 원지·원단은 규격마다 달라 "
    "원지·원단 표준 단가에 넣어요.",
    create=_material_price_create,
    update=_material_price_update,
    search=("note",),
    order_by=("item_id", "partner_id"),
    key_fields=("item_id", "partner_id", "valid_from"),
    fields=[
        Field("item_id", "품목", "ref", required=True, ref=PRICED, in_list=True),
        Field("partner_id", "공급사", "ref", required=True, ref=PARTNER, in_list=True),
        Field("price_unit", "단가 단위", "ref", required=True, ref=UNIT, in_list=True),
        Field("unit_price", "단가(원)", "decimal", required=True, in_list=True),
        Field("valid_from", "적용 시작일", "date", in_list=True),
        Field("is_active", "사용", "bool", default=True, form=False),
        NOTE,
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

    return {
        "where": consign.where(db, asset),
        "moves": consign.history(db, asset),
        "open": consign.open_move(db, asset),
        "using": tools.layouts_using(db, asset),  # 이 목형·판을 쓰는 판 구성 (n : 1)
        "numbers": svc.asset_number_log(db, asset.id),  # 관리번호·보관 위치 이력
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
    "모든 설비의 이력은 자재구매 › 설비 › 수리 내역. "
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
    Field("front_colors", "앞면 도수", "int"),
    Field("front_spot", "앞면 별색", "int"),
    Field("back_colors", "뒷면 도수", "int"),
    Field("back_spot", "뒷면 별색", "int"),
    Field("coating", "코팅", "multi", detail_of="OP02"),
    Field("finishes", "후가공", "multi", detail_of="OP03"),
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
    Field("bundle_qty", "결속단위(EA/속)", "int"),
    Field("pallet_bundles", "파레트 적재수(속)", "int"),
]
F_GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("기본", ("code", "customer_id", "procurement")),
    (
        "품목",
        (
            "name",
            "paper_item_id",
            "paper_length",
            "paper_width",
            "board_item_id",
            "board_length",
            "board_width",
        ),
    ),
    ("싸바리", ("sabari", "board_spec", "board_supply")),
    ("박스 규격", ("length", "width", "height")),
    ("칼사이즈", ("blank_length", "blank_width")),
    (
        "인쇄 정보",
        (
            "print_method",
            "front_colors",
            "front_spot",
            "back_colors",
            "back_spot",
            "resin_plate_supply",
        ),
    ),
    ("가공 정보", ("coating", "finishes")),
    ("결속단위", ("bundle_qty", "pallet_bundles")),
    ("비고", ("last_order_date", "note")),
]
# 묶음 제목 옆 설명 (완제품·구성품)
F_GROUP_NOTES = {
    "품목": "원지만 → 원지, 원단만 → 원단(골판지), 둘 다 → 원지+원단(합지). "
    "규격은 재단해 받는 시트 크기로, 견적·발주·재고에 써요",
    "싸바리": "원지만 고를 때 쓸 수 있어요. 보드 사양·조달은 싸바리일 때만 (보드 사양은 선택)",
    "박스 규격": "소수 2자리까지",
    "칼사이즈": "소수 2자리까지, 목형실 최종 확정",
    "인쇄 정보": "디자인실 최종 확정",
    "가공 정보": "여러 개 고를 수 있어요. 선택한 순서대로 공정에 반영돼요.",
}
# 구성품도 같은 형태 (12/14). 조달은 구매·제조·혼용, 기본 묶음에 판매 가능
_I_PICKS = [
    Field("procurement", "조달 방식", "choice", choices=rules.PROCUREMENT),
    Field("sellable", "판매 가능", "bool"),
]
I_GROUPS = [
    ("기본", ("code", "customer_id", "procurement", "sellable")) if t == "기본" else (t, names)
    for t, names in F_GROUPS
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


def _item_import(category: str):
    def create(db: Session, values: dict[str, Any], options: dict[str, bool]) -> Any:
        code = values.pop("code", None)
        existing = db.scalar(select(Item).where(Item.code == code)) if code else None
        allow = options.get("allow_duplicate", False)
        if existing is not None:
            if existing.category != category:
                raise BusinessError(
                    f"{code}은(는) {rules.CATEGORIES[existing.category]} 품목이에요."
                )
            changes = {k: v for k, v in values.items() if v is not None}  # 빈 칸은 그대로 둔다
            return Upserted(svc.update_item(db, existing, changes, allow_duplicate=allow), "update")
        return Upserted(
            svc.create_item(db, category, values, allow_duplicate=allow, code=code), "create"
        )

    return create


def _item_spec(category: str) -> MasterSpec:
    return MasterSpec(
        key=f"items-{category}",
        title=f"품목 ({rules.CATEGORIES[category]})",
        model=Item,
        edit_perm=perm.ITEM_PERM[category],
        screens=False,
        key_fields=(),
        fields=item_fields(category),
        description=f"{rules.CATEGORIES[category]} 품목 일괄 등록. "
        "빠진 필수 칸이 있으면 '미완'으로 등록돼요.",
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
    existing = db.scalar(
        select(RoutingLine).where(RoutingLine.item_id == item.id, RoutingLine.seq == values["seq"])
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
        Field("input_process_code", "결합 공정", "ref", required=True, ref=PROCESS),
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
    description="품목 기본 공정 줄. 순번은 10 단위. 같은 품목·순번 줄이 있으면 고쳐요.",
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
        NOTE,
    ],
)


SPECS: dict[str, MasterSpec] = {
    s.key: s
    for s in [
        CUSTOMERS,
        PARTNERS,
        PROCESSES,
        PROCESS_DETAILS,
        ROUTING_TEMPLATES,
        PROCESS_RATES,
        OUTSOURCE_RATES,
        DIE_RATES,
        PLATE_TOOL_RATES,
        PROCESS_MATERIALS,
        MATERIAL_PRICES,
        SHEET_PRICES,
        ASSETS,
        PLATE_ASSETS,
        EQUIPMENTS,
        WAREHOUSES,
        LOCATIONS,
        CODES,
        *(_item_spec(c) for c in rules.CATEGORIES),
        COMPONENTS,
        ROUTING,
    ]
}
