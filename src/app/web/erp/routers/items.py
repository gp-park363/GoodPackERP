"""품목 화면: 목록(코드·품목명·고객 검색, 태그, 미완 필터), 분류별 등록,
상세(기본·구성품·라우팅·사양·이력)."""

from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select, true
from sqlalchemy.orm import Session

from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.core.units import Unit
from app.domain.board.service import names as board_names
from app.domain.masterdata import permissions as perm
from app.domain.masterdata import rules
from app.domain.masterdata import service as svc
from app.domain.masterdata.models import (
    Customer,
    Item,
    Layout,
    Process,
    ProcessDetail,
    ProductComponent,
    RoutingLine,
)
from app.domain.production import changes
from app.domain.production.models import Job, JobItem
from app.domain.sales import design_dept as dept
from app.domain.sales import service as sales_svc
from app.domain.sales.models import Quote, SalesOrder, SalesOrderLine
from app.web.erp.masters.engine import Field, FieldErrors, display_value, label_value, parse_row
from app.web.erp.masters.specs import (
    COMPONENTS,
    F_GROUP_NOTES,
    PLATE_GROUP_FIELDS,
    PLATE_GROUPS,
    ROUTING,
    item_fields,
    item_groups,
)
from app.web.erp.routers.masters import (
    field_options,
    flash_redirect,
    form_dict,
    page_size,
    require_perm,
)
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/masterdata/items")

# 구성품 넣기 (12/26): 구성품·개수·포장 방식만. 조달은 판에서, 투입 공정은 제품의 마지막 공정
COMP_FORM = [COMPONENTS.field(n) for n in ("child_item_id", "qty", "packing")]
ROUTING_FORM = [f for f in ROUTING.fields if f.name != "item_id"]


def note_rows(form: Any, pre: str = "") -> list[tuple[str, str]]:
    """비고 탭 폼의 공정 비고 줄 (공정, 글) (12/26). pre = 칸 이름 앞머리 (수주 비고 탭)."""
    codes, texts = form.getlist(f"{pre}process_code"), form.getlist(f"{pre}text")
    return [(str(c), str(t)) for c, t in zip(codes, texts, strict=False)]


def _notes_ctx(db: Session, ctx: dict[str, Any], owner: Item | Layout, can: bool) -> None:
    ctx["notes"] = svc.process_notes(db, owner)
    ctx["base_note"] = owner.note
    ctx["can_notes"] = can
    ctx["note_processes"] = db.execute(
        select(Process.code, Process.name)
        .where(Process.is_active.is_(True))
        .order_by(Process.sort_order, Process.code)
    ).all()


def _item(db: Session, item_id: int) -> Item:
    item = db.get(Item, item_id)
    if item is None:
        raise NotFoundError("품목을 찾을 수 없어요.")
    return item


def _plate_choices(db: Session, customer_id: int | None = None) -> list[tuple[str, str]]:
    """앉힐 수 있는 판 (판 대장의 정식 코드 판, 중지 빼고). 고객을 알면 그 고객 것만."""
    stmt = select(Layout.code, Layout.name).where(
        Layout.status != "stopped", Layout.code_pending.is_(False), Layout.locked_at.is_(None)
    )
    if customer_id is not None:
        stmt = stmt.where(Layout.customer_id == customer_id)
    return [(c, n) for c, n in db.execute(stmt.order_by(Layout.code)).all()]


def _quote_plate_choices(db: Session, q: Quote) -> list[tuple[str, str]]:
    """견적품을 앉힐 수 있는 판 (12/25): 이 견적에서 고칠 수 있는 견적 판."""
    return [
        (lay.code, lay.name)
        for lay in sales_svc.quote_layouts(db, q)
        if sales_svc.quote_plate_editable(q, lay)
    ]


def _plate_by_code(db: Session, code: Any) -> Layout:
    text = str(code or "").split()[0].strip() if str(code or "").strip() else ""
    lay = db.scalar(select(Layout).where(Layout.code == text)) if text else None
    if lay is None:
        raise BusinessError("앉힐 판을 판 대장에서 골라 주세요.")
    return lay


def plate_editable(db: Session, item: Item) -> bool:
    """품목 화면에서 판 정보를 고칠 수 있나 (12/24): 판이 없거나, 이 제품만 앉은 작성 중 독판.
    합판·확정 판은 판 대장에서 고친다."""
    lay = item.plate
    if lay is None:
        return True
    mates = {ll.item_id for ll in lay.lines} | {u.id for u in svc.plate_users(db, lay.id)}
    return lay.status == "draft" and mates <= {item.id}


def _fields(category: str, *, editing: bool) -> list[Field]:
    fields = item_fields(category)
    if editing:
        locked = set(rules.CODE_LOCKED[category]) | {"code"}
        if category in ("F", "I"):  # 제품 비고는 비고 탭에서 (12/26)
            locked.add("note")
        fields = [f for f in fields if f.name not in locked]
    return fields


# ================================================================ 목록


@router.get("")
def list_items(
    request: Request,
    db: DB,
    category: str | None = None,
    q: str | None = None,
    use: str = "on",
    incomplete: bool = False,
    page: int = 1,
    size: int | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    stmt = select(Item)
    if category in rules.CATEGORIES:
        stmt = stmt.where(Item.category == category)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Item.code.ilike(like),
                Item.name.ilike(like),
                Item.customer_id.in_(select(Customer.id).where(Customer.name.ilike(like))),
            )
        )
    stmt = stmt.where(Item.status != "quote")  # 견적품은 영업 › 견적품에서 본다 (12/15)
    if incomplete:
        stmt = stmt.where(Item.is_incomplete.is_(True))
    if use != "all":  # 사용(기본) / 사용 안 함 / 전체
        stmt = stmt.where(Item.is_active.is_(use != "off"))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page, size = max(page, 1), page_size(request, size)
    items = db.scalars(stmt.order_by(Item.code).limit(size).offset((page - 1) * size)).all()
    return render(
        templates,
        request,
        "items/list.html",
        {
            "page_title": "품목",
            "items": items,
            "categories": rules.CATEGORIES,
            "category": category or "",
            "q": q or "",
            "use": use,
            "incomplete": incomplete,
            "page": page,
            "pages": max((total + size - 1) // size, 1),
            "size": size,
            "total": total,
            "can_edit": auth.can_any(*perm.ITEM_ANY),
            "edit_categories": [c for c in rules.CATEGORIES if auth.can(perm.ITEM_PERM[c])],
            "rules": rules,
        },
        block="results" if request.headers.get("HX-Target") == "results" else "content",
    )


# ================================================================ 등록


def _new_page(
    request: Request,
    db: Session,
    category: str,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    duplicates: list[Item] | None = None,
    status_code: int = 200,
    source: Item | None = None,
) -> Response:
    fields = _fields(category, editing=False)
    copy_id = (values or {}).get("copy_from")
    if source is None and copy_id and str(copy_id).isdigit():
        source = db.get(Item, int(copy_id))
    quote_id = str((values or {}).get("quote_id") or "")
    quote = db.get(Quote, int(quote_id)) if quote_id.isdigit() else None
    parent_id = str((values or {}).get("parent_id") or "")
    return render(
        templates,
        request,
        "items/new.html",
        {
            "page_title": f"{rules.CATEGORIES[category]} 등록",
            "category": category,
            "categories": rules.CATEGORIES,
            "item_perm": perm.ITEM_PERM,  # 분류별 수정 권한 (12/18): 고칠 수 있는 분류만 탭
            "fields": fields,
            "groups": item_groups(category, fields),
            "group_notes": F_GROUP_NOTES,
            "plate_titles": PLATE_GROUPS,
            # 판 고르기 (12/24 판 대장): 새 독판(기본) / 판 대장의 판에 앉히기.
            # 견적품은 이 견적의 견적 판에 앉히기 (견적 ② 판 카드, 12/25). 사양 변경은 새 독판만
            "plate_pick": category in rules.SPEC_CATEGORIES
            and (quote is None or (source is None and bool(_quote_plate_choices(db, quote)))),
            "plate_choices": (_quote_plate_choices(db, quote) if quote else _plate_choices(db))
            if category in rules.SPEC_CATEGORIES
            else [],
            "values": values or {"base_unit": rules.DEFAULT_UNIT[category] or ""},
            "errors": errors or {},
            "duplicates": duplicates or [],
            "options": field_options(db, fields),
            "source": source,
            "quote": quote,
            "parent": (top := _parent_item(db, parent_id) if parent_id.isdigit() else None),
            "parent_inputs": svc.input_process_choices(db, top) if top else [],
            "packings": rules.COMPONENT_PACKING,
            "copy_choices": db.execute(
                select(Item.code, Item.name)
                .where(Item.category == category, Item.is_active.is_(True))
                # 견적품은 견적 고객의 제품만 복사 (12/15)
                .where(Item.customer_id == quote.customer_id if quote else true())
                .order_by(Item.code)
            ).all(),
        },
        status_code=status_code,
        block="form" if (errors or duplicates) else "content",
    )


@router.get("/new")
def new_item(
    request: Request,
    db: DB,
    category: str = "F",
    copy: str | None = None,
    quote: int | None = None,
    plate: str | None = None,
    parent: int | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    if category not in rules.CATEGORIES:
        category = "F"
    require_perm(auth, perm.ITEM_PERM[category])
    q = _draft_quote(db, quote) if quote else None
    if parent is not None:
        # 완제품 구성품 탭 [새 제작 구성품] (12/28): 같은 판(제품 판에 앉히기) 또는 새 판
        top = _parent_item(db, parent)
        first = {
            "base_unit": rules.DEFAULT_UNIT["I"] or "",
            "customer_id": top.customer.code if top.customer else "",
            "procurement": "make",
            "parent_id": top.id,
            "comp_qty": "1",
        }
        if plate == "same" and top.plate is not None:
            first |= {"plate_mode": "existing", "plate_code": f"{top.plate.code} {top.plate.name}"}
        return _new_page(request, db, "I", first)
    if copy:
        # 품목 복사 (12/15): 고른 품목의 칸을 채운 등록 화면. 코드는 저장할 때 새로 만든다
        source = db.scalar(select(Item).where(Item.code == copy.split()[0].strip()))
        if source is None:  # 이름으로 친 경우 (12/15)
            source = db.scalars(select(Item).where(Item.name == copy.strip())).first()
        if source is None:
            raise NotFoundError(f"복사할 품목을 찾을 수 없어요: {copy}")
        category = source.category
        fields = [f for f in _fields(category, editing=False) if f.name != "code"]
        values: dict[str, Any] = {
            f.name: display_value(db, f, getattr(source, f.name, None)) for f in fields
        }
        values["copy_from"] = source.id
        if q is not None:
            if source.customer_id != q.customer_id:
                raise BusinessError(
                    f"견적 고객({q.customer.name})의 제품만 사양 변경할 수 있어요: {source.code}"
                )
            values["quote_id"] = q.id
        return _new_page(request, db, category, values, source=source)
    if q is not None:
        # 견적의 새 제품 (12/15, 3.9): 고객은 견적 고객으로
        if category not in rules.SPEC_CATEGORIES:
            category = "F"
        cust = q.customer
        first: dict[str, Any] = {
            "base_unit": rules.DEFAULT_UNIT[category] or "",
            "customer_id": cust.code,
            "procurement": "make" if category == "F" else "",
            "quote_id": q.id,
        }
        lay = db.get(Layout, int(plate)) if plate and plate.isdigit() else None
        if lay is not None and sales_svc.quote_plate_editable(q, lay):
            # 판 카드의 [제품 앉히기 › 새 제품]: 그 판에 앉히기를 골라 둔다
            first |= {"plate_mode": "existing", "plate_code": f"{lay.code} {lay.name}"}
        return _new_page(request, db, category, first)
    return _new_page(request, db, category)


def _parent_item(db: Session, item_id: Any) -> Item:
    """새 구성품을 붙일 완제품 (12/28): 기준정보 완제품, 생산에 쓰이기 전."""
    top = db.get(Item, int(item_id))
    if top is None or top.category != "F" or top.status == "quote":
        raise NotFoundError("구성품을 붙일 완제품을 찾을 수 없어요.")
    return top


def _draft_quote(db: Session, quote_id: Any) -> Quote:
    q = db.get(Quote, int(quote_id))
    if q is None:
        raise NotFoundError("견적을 찾을 수 없어요.")
    if q.status != "draft":
        raise BusinessError("작성 상태 견적에만 제품을 넣을 수 있어요.")
    return q


def _picked_plate(db: Session, category: str, data: dict[str, Any]) -> tuple[Layout | None, int]:
    """등록 양식의 판 고르기: 「기존 판에 앉히기」면 (판, 조), 아니면 (None, 1)."""
    if category not in rules.SPEC_CATEGORIES or data.get("plate_mode") != "existing":
        return None, 1
    plate = _plate_by_code(db, data.get("plate_code"))
    up_text = str(data.get("plate_up") or "1").strip()
    if not up_text.isdigit() or int(up_text) < 1:
        raise FieldErrors({"plate_up": "조는 1 이상 숫자로 넣어 주세요."})
    return plate, int(up_text)


@router.post("/new")
def create_item(
    request: Request,
    db: DB,
    category: str = Form(...),
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    if category not in rules.CATEGORIES:
        raise BusinessError("품목 분류를 골라 주세요.")
    require_perm(auth, perm.ITEM_PERM[category])
    fields = _fields(category, editing=False)
    copy_id = str(data.get("copy_from") or "")
    source = db.get(Item, int(copy_id)) if copy_id.isdigit() else None
    q = _draft_quote(db, data["quote_id"]) if str(data.get("quote_id") or "").isdigit() else None
    if q is not None:
        data["customer_id"] = q.customer.code  # 견적품의 고객은 견적 고객 (화면에서 잠금)
    if str(data.get("parent_id") or "").isdigit():  # 새 구성품의 고객은 제품 고객 (12/28)
        top = _parent_item(db, data["parent_id"])
        data["customer_id"] = top.customer.code if top.customer else ""
    try:
        values = parse_row(db, None, data, fields, partial=False)
        code = values.pop("code", None)
        if q is not None:
            # 견적품: 임시 코드, 견적 줄로 바로 넣는다 (12/15, 3.9)
            if source is not None and source.customer_id != q.customer_id:
                raise BusinessError(f"견적 고객({q.customer.name})의 제품만 사양 변경할 수 있어요.")
            plate, up = _picked_plate(db, category, data)
            if plate is not None:
                sales_svc.check_quote_plate(q, plate)
            item = svc.create_item(
                db,
                category,
                values,
                quote_code=q.code,
                quote_id=q.id,
                source=source,
                plate=plate,
                up=up,
            )
            sales_svc.add_quote_line(db, q, item.id)
            if plate is not None:
                sales_svc.rederive_plate_lines(db, q, plate)  # 같은 판 제품의 배부 비율
            return flash_redirect(f"/sales/quotes/{q.id}?step=2", "quote_item_added")
        top = _parent_item(db, data["parent_id"]) if str(data.get("parent_id") or "") else None
        comp_qty = None
        if top is not None:
            comp_qty = str(data.get("comp_qty") or "").strip()
            try:
                if Decimal(comp_qty) <= 0:
                    raise InvalidOperation
            except InvalidOperation:
                raise FieldErrors({"comp_qty": "개수를 넣어 주세요 (제품 1EA당)."}) from None
        plate, up = _picked_plate(db, category, data)
        item = svc.create_item(
            db,
            category,
            values,
            allow_duplicate=data.get("allow_duplicate") == "on",
            code=code,
            plate=plate,
            up=up,
        )
        if source is not None:
            svc.copy_structure(db, source, item)
        if top is not None and comp_qty is not None:
            svc.add_component(
                db,
                top,
                {
                    "child_item_id": item.id,
                    "qty": Decimal(comp_qty),
                    "packing": str(data.get("comp_packing") or "input"),
                    "input_process_code": str(data.get("comp_process") or "") or None,
                },
            )
            return flash_redirect(f"/masterdata/items/{top.id}?tab=components", "created")
    except FieldErrors as e:
        return _new_page(request, db, category, data, e.errors, status_code=422)
    except svc.DuplicateItemWarning as e:
        return _new_page(request, db, category, data, duplicates=e.duplicates, status_code=422)
    except BusinessError as e:
        if data.get("plate_mode") != "existing":
            raise
        return _new_page(request, db, category, data, {"plate_code": e.display()}, status_code=422)
    return flash_redirect(f"/masterdata/items/{item.id}", "created")


# ================================================================ 상세


def _detail(
    request: Request,
    db: Session,
    item: Item,
    auth: AuthInfo,
    tab: str,
    *,
    values: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    duplicates: list[Item] | None = None,
    status_code: int = 200,
    toast: str | None = None,
    compare: tuple[int, int] | None = None,
) -> Response:
    fields = _fields(item.category, editing=True)
    ctx: dict[str, Any] = {
        "page_title": item.name,
        "item": item,
        "tab": tab,
        "rules": rules,
        "can_edit": auth.can(perm.ITEM_PERM[item.category]),
        "can_routing": auth.can(perm.ROUTING_EDIT),
        "can_adjust": auth.can(perm.ROUTING_ADJUST),
        "adjustable": svc.ROUTING_ADJUSTABLE,
        "has_product_tabs": item.category in ("F", "I"),
        # 생산에 쓰인 품목 (12/25): 읽기 전용, 바꾸려면 리비전
        "in_production": svc.in_production(db, item.id),
        "errors": errors or {},
        "duplicates": duplicates or [],
        "revisions": db.scalars(
            select(Item)
            .where(
                Item.category == item.category,
                Item.customer_id == item.customer_id,
                Item.serial == item.serial,
                Item.id != item.id,
            )
            .order_by(Item.revision)
        ).all()
        if item.serial is not None
        else [],
    }
    # 디자인부 탭: 칼사이즈·인쇄·출력·목형 상태만 보여 준다 (관리는 /design, 12/14)
    if tab == "design" and item.category in ("F", "I"):
        ctx["output"] = sales_svc.item_output_data(db, item)
        ctx["layout_dies"] = dept.item_layout_dies(db, item)
    if tab == "basic":
        ctx["die_locked"] = svc.locked_layouts_of(db, item.id)
        # 판 카드 (12/24 판 대장): 판 요약·같은 판의 제품, 판 정보는 독판·작성 중일 때만 여기서
        lay = item.plate
        ctx["plate"] = lay
        ctx["plate_titles"] = PLATE_GROUPS
        ctx["plate_editable"] = plate_editable(db, item)
        if lay is not None:
            ctx["plate_summary"] = sales_svc.plate_summary(db, lay)
            ctx["plate_mates"] = [ll for ll in lay.lines if ll.item_id != item.id]
            ctx["plate_choices"] = [
                (c, n) for c, n in _plate_choices(db, item.customer_id) if c != lay.code
            ]
        ctx["locked_fields"] = sorted(set() if ctx["plate_editable"] else PLATE_GROUP_FIELDS)
        if ctx["in_production"]:  # 생산에 쓰인 품목: 포장 정보만 (12/26)
            ctx["locked_fields"] = sorted(
                f.name for f in fields if f.name not in svc.PRODUCTION_EDITABLE
            )
        ctx["fields"] = fields
        ctx["groups"] = item_groups(item.category, fields)
        ctx["group_notes"] = F_GROUP_NOTES
        ctx["values"] = values or {
            f.name: display_value(db, f, getattr(item, f.name)) for f in fields
        }
        ctx["options"] = field_options(db, fields)
        # 코드·참조 칸은 '코드 이름'으로 보여 준다 (읽기 전용 칸, 참조 입력 칸 아래 이름)
        ctx["labels"] = {
            f.name: label_value(db, f, getattr(item, f.name))
            for f in fields
            if f.kind in ("ref", "code", "choice", "multi")
        }
        spec = {f.name: f for f in item_fields(item.category)}
        ctx["locked"] = [
            (
                spec[f].label if f in spec else rules.FIELD_LABELS.get(f, f),
                label_value(db, spec.get(f) or Field(f, f), getattr(item, f)),
            )
            for f in rules.CODE_LOCKED[item.category]
        ]
    elif tab == "components":
        ctx["comps"] = svc.components(db, item.id)
        # 생산에 쓰인 품목 (12/25): 구성품도 리비전에서 고친다. 지난 변경 요청은 기록으로 보인다
        ctx["comp_locked"] = ctx["in_production"]
        ctx["comp_changes"] = changes.for_item(db, item.id, prefix="component_")
        ctx["me_id"] = auth.user_id
        ctx["change_kind"] = changes.KIND
        ctx["change_status"] = changes.STATUS
        ctx["change_chip"] = changes.STATUS_CHIP
        ctx["parents"] = db.scalars(
            select(Item)
            .join(ProductComponent, ProductComponent.parent_item_id == Item.id)
            .where(ProductComponent.child_item_id == item.id)
        ).all()
        ctx["fields"] = COMP_FORM
        ctx["options"] = field_options(db, COMP_FORM)
        ctx["input_choices"] = svc.input_process_choices(db, item)  # 접착·조립 고르기 (12/28)
        ctx["values"] = values or {}
        ctx["process_names"] = dict(db.execute(select(Process.code, Process.name)).all())
        ctx["unit_names"] = dict(db.execute(select(Unit.code, Unit.name)).all())
    elif tab == "routing":
        # 판 공정(분할 전, 판의 것)과 품목 공정(분할 뒤, 이 제품) 나눠 보기 (12/26)
        ctx["plate_lines"] = svc.plate_routing_lines(db, item.base_layout_id)
        ctx["lines"] = svc.item_routing_lines(db, item.id)
        ctx["all_lines"] = ctx["plate_lines"] + ctx["lines"]
        ctx["summary"] = svc.finishing_summary(ctx["all_lines"])
        ctx["after_split"] = set(
            db.scalars(select(Process.code).where(Process.after_split.is_(True)))
        )
        # 생산에 쓰인 품목 (12/25): 공정은 리비전에서. 생산 중 공정 조정은 생산관리가 (요청)
        ctx["routing_locked"] = ctx["in_production"]
        # 구성품 공정은 판을 따른다 (12/26). 혼자 앉은 작성 중 독판이면 완제품처럼 여기서 (12/28)
        ctx["comp_plate_shared"] = item.category == "I" and not plate_editable(db, item)
        if ctx["comp_plate_shared"]:
            ctx["can_routing"] = ctx["can_adjust"] = False
        if ctx["routing_locked"]:  # 생산에 쓰인 제품: 공정은 생산관리가 Job에서 (12/26)
            ctx["can_routing"] = ctx["can_adjust"] = False
        # 판 공정은 판이 생산에 쓰였으면 잠근다 (12/26): 같은 판의 다른 제품이 Job을 만들었을 때도
        why = svc.plate_routing_lock(db, item.base_layout_id)  # 잠금 시점은 운영 설정 (12/28)
        ctx["plate_locked"] = why is not None
        ctx["plate_lock_label"] = svc.PLATE_LOCK_LABEL.get(why or "", "")
        ctx["plate_lock_why"] = why
        ctx["can_plate_routing"] = ctx["can_routing"] and not ctx["plate_locked"]
        ctx["can_plate_adjust"] = ctx["can_adjust"] and not ctx["plate_locked"]
        ctx["routing_changes"] = changes.for_item(db, item.id)
        ctx["me_id"] = auth.user_id
        ctx["change_kind"] = changes.KIND
        ctx["change_status"] = changes.STATUS
        ctx["change_chip"] = changes.STATUS_CHIP
        ctx["fields"] = ROUTING_FORM
        ctx["options"] = field_options(db, ROUTING_FORM)
        ctx["values"] = values or {}
        # 그리드에서 바로 고치기 (12/15): 줄마다 그 공정의 세부 공정만 고른다
        details: dict[str, list[tuple[str, str]]] = {}
        for d in db.scalars(
            select(ProcessDetail)
            .where(ProcessDetail.is_active.is_(True))
            .order_by(ProcessDetail.sort_order, ProcessDetail.code)
        ):
            details.setdefault(d.process_code, []).append((d.code, d.name))
        ctx["details_by_process"] = details
        try:
            ctx["suggested"] = svc.suggest_routing(db, item)
            ctx["suggest_error"] = None
        except BusinessError as e:
            ctx["suggested"] = []
            ctx["suggest_error"] = e.message
    elif tab == "notes":
        _notes_ctx(db, ctx, item, auth.can(perm.ITEM_PERM[item.category]))
        ctx["notes_url"] = f"/masterdata/items/{item.id}/notes"
        ctx["notes_hint"] = (
            "제품 비고: 이 제품에만 해당하는 비고예요. 판 전체에 해당하면 판의 비고 탭에 적어요."
        )
    elif tab == "history":
        ctx["logs"] = svc.item_history(db, item.id)
    elif tab == "revisions":
        # 리비전 이력 (12/25): 리비전마다 바뀐 칸·사유·만든 사람, 쓰인 수주·Job
        rows = svc.revision_history(db, item)
        ids = [r.item.id for r in rows]
        used: dict[int, list[tuple[str, str]]] = {i: [] for i in ids}
        for item_id, code, jid in db.execute(
            select(JobItem.item_id, Job.code, Job.id)
            .join(Job, Job.id == JobItem.job_id)
            .where(JobItem.item_id.in_(ids))
            .distinct()
            .order_by(Job.code)
        ):
            used[item_id].append((code, f"/production/jobs/{jid}"))
        orders: dict[int, list[SalesOrder]] = {i: [] for i in ids}
        for item_id, o in db.execute(
            select(SalesOrderLine.item_id, SalesOrder)
            .join(SalesOrder, SalesOrder.id == SalesOrderLine.order_id)
            .where(SalesOrderLine.item_id.in_(ids))
            .distinct()
            .order_by(SalesOrder.id.desc())
        ):
            orders[item_id].append(o)
        ctx["rev_rows"] = rows
        ctx["rev_jobs"] = used
        ctx["rev_orders"] = orders
        ctx["rev_names"] = board_names(db, [r.item.created_by for r in rows])
    elif tab == "spec":
        revs = svc.spec_revisions(db, item.id)
        ctx["revs"] = revs
        ctx["spec_label"] = svc.spec_label
        ctx["spec_value"] = lambda f, v: svc.spec_value(db, f, v)
        ctx["reason_kinds"] = rules.SPEC_REASON_KIND
        ctx["impacts"] = rules.SPEC_FIELDS
        cmp_from, cmp_to = compare or (None, None)
        if revs and cmp_from and cmp_to and cmp_from != cmp_to:
            lo, hi = sorted((cmp_from, cmp_to))
            ctx["compare"] = (lo, hi, svc.spec_diff(db, item.id, lo, hi))
    target = request.headers.get("HX-Target")
    return render(
        templates,
        request,
        "items/detail.html",
        ctx,
        status_code=status_code,
        block="tab" if target == "tab" else "content",
        toast=toast,
    )


@router.get("/{item_id}")
def item_detail(
    request: Request,
    item_id: int,
    db: DB,
    tab: str = "basic",
    from_: int | None = Query(None, alias="from"),
    to: int | None = None,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW)
    if tab not in (
        "basic",
        "design",
        "components",
        "routing",
        "notes",
        "history",
        "spec",
        "board",
        "revisions",
    ):
        tab = "basic"
    item = _item(db, item_id)
    compare = (from_, to) if from_ is not None and to is not None else None
    if tab == "spec" and compare is None and item.spec_rev > 1:
        compare = (item.spec_rev - 1, item.spec_rev)  # 기본: 직전 차수와 비교
    if compare and compare[0] == 0:  # 확인한 차수가 없으면(0) 1차부터
        compare = (1, compare[1])
    return _detail(request, db, item, auth, tab, compare=compare)


@router.post("/{item_id}")
def update_item(
    request: Request,
    item_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    item = _item(db, item_id)
    require_perm(auth, perm.ITEM_PERM[item.category])
    locked: set[str] = set()
    if not plate_editable(db, item):  # 합판·확정 판의 판 정보는 판 대장에서 (12/24)
        locked |= PLATE_GROUP_FIELDS
    fields = [f for f in _fields(item.category, editing=True) if f.name not in locked]
    if svc.in_production(db, item.id):  # 생산에 쓰인 품목: 포장 정보만, 나머지는 리비전 (12/26)
        fields = [f for f in fields if f.name in svc.PRODUCTION_EDITABLE]
    try:
        values = parse_row(db, None, data, fields, partial=False)
        svc.update_item(
            db,
            item,
            values,
            allow_duplicate=data.get("allow_duplicate") == "on",
            reason=data.get("spec_reason"),
            reason_kind=data.get("spec_reason_kind") or None,
            can_rename=auth.can(perm.ITEM_RENAME),
        )
    except FieldErrors as e:
        return _detail(
            request, db, item, auth, "basic", values=data, errors=e.errors, status_code=422
        )
    except svc.DuplicateItemWarning as e:  # 저장 전에 걸러지므로 되돌릴 것이 없다
        return _detail(
            request, db, item, auth, "basic", values=data, duplicates=e.duplicates, status_code=422
        )
    return flash_redirect(f"/masterdata/items/{item.id}", "saved")


@router.post("/{item_id}/plate")
def change_plate(
    item_id: int,
    db: DB,
    plate_code: str = Form(""),
    up: int = Form(1),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """기준 판 바꾸기: 판 대장의 같은 고객 판에 앉힌다 (12/24)."""
    item = _item(db, item_id)
    require_perm(auth, perm.ITEM_PERM[item.category])
    svc.seat_on_plate(db, item, _plate_by_code(db, plate_code), up)
    return flash_redirect(f"/masterdata/items/{item.id}", "plate_changed")


@router.post("/{item_id}/revise")
def revise(
    item_id: int, db: DB, reason: str = Form(""), auth: AuthInfo = Depends(current_auth)
) -> Response:
    item = _item(db, item_id)
    require_perm(auth, perm.ITEM_PERM[item.category])
    new = svc.revise_item(db, item, reason)
    return flash_redirect(f"/masterdata/items/{new.id}", "revised")


@router.post("/{item_id}/notes")
async def save_notes(
    request: Request, item_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """비고 탭 저장 (12/26): 기본 비고 + 공정 비고. 생산에 쓰인 제품도 고칠 수 있다."""
    item = _item(db, item_id)
    require_perm(auth, perm.ITEM_PERM[item.category])
    form = await request.form()
    svc.save_notes(db, item, str(form.get("note") or ""), note_rows(form))
    return _detail(request, db, item, auth, "notes", toast="비고를 저장했어요")


@router.post("/{item_id}/active")
def set_active(
    item_id: int, db: DB, active: bool = Form(...), auth: AuthInfo = Depends(current_auth)
) -> Response:
    item = _item(db, item_id)
    require_perm(auth, perm.ITEM_PERM[item.category])
    svc.set_item_active(db, item, active)
    return flash_redirect(f"/masterdata/items/{item_id}", "activated" if active else "deactivated")


# ================================================================ 구성품 (v1.4 3.3)


def _comp(db: Session, item: Item, comp_id: int) -> ProductComponent:
    comp = db.get(ProductComponent, comp_id)
    if comp is None or comp.parent_item_id != item.id:
        raise NotFoundError("구성품 줄을 찾을 수 없어요.")
    return comp


@router.post("/{item_id}/components")
def add_component(
    request: Request,
    item_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    item = _item(db, item_id)
    require_perm(auth, perm.ITEM_PERM[item.category])
    svc.check_not_in_production(db, item)  # 생산에 쓰인 품목은 리비전에서 (12/25)
    try:
        values = parse_row(db, COMPONENTS, data, COMP_FORM, partial=False)
        picked = str(data.get("input_process_code") or "")
        offered = dict(svc.input_process_choices(db, item))  # 고른 접착·조립만, 아니면 마지막 공정
        values["input_process_code"] = picked if picked in offered else None
        svc.add_component(db, item, values)
    except FieldErrors as e:
        return _detail(
            request, db, item, auth, "components", values=data, errors=e.errors, status_code=422
        )
    return _detail(request, db, item, auth, "components", toast="구성품을 넣었어요")


@router.post("/{item_id}/components/{comp_id}")
def update_component(
    request: Request,
    item_id: int,
    comp_id: int,
    db: DB,
    qty: str = Form(...),
    supply: str = Form(""),
    packing: str = Form(""),
    input_process_code: str = Form(""),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    item = _item(db, item_id)
    require_perm(auth, perm.ITEM_PERM[item.category])
    svc.check_not_in_production(db, item)
    comp = _comp(db, item, comp_id)
    names = ("qty", "supply", "packing", "input_process_code")
    fields = [COMPONENTS.field(n) for n in names]
    # 보내지 않은 칸(변경 요청 양식 등)은 그대로 둔다
    sent = dict(zip(names, (qty, supply, packing, input_process_code), strict=True))
    raw = {k: v for k, v in sent.items() if k == "qty" or v}
    values = parse_row(db, COMPONENTS, raw, fields, partial=False)
    if values.get("packing", comp.packing) == "input" and not values.get("input_process_code"):
        # 공정 투입으로 돌리면 전 결합 공정, 없으면 마지막 공정 (서비스에서)
        values["input_process_code"] = comp.input_process_code
    svc.update_component(db, comp, values)
    return _detail(request, db, item, auth, "components", toast="구성품을 고쳤어요")


@router.post("/{item_id}/components/{comp_id}/delete")
def delete_component(
    request: Request,
    item_id: int,
    comp_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    item = _item(db, item_id)
    require_perm(auth, perm.ITEM_PERM[item.category])
    svc.check_not_in_production(db, item)
    svc.delete_component(db, _comp(db, item, comp_id))
    db.flush()
    return _detail(request, db, item, auth, "components", toast="구성품을 뺐어요")


# ================================================================ 라우팅


ADJUST_REQUESTED = "영업에 공정 조정 승인을 요청했어요. 승인되면 반영돼요"


def _change_reason(data: dict[str, Any]) -> str:
    return str(data.get("change_reason") or "")


def _no_sales_routing(db: Session, item: Item) -> None:
    """생산에 쓰인 품목의 공정은 고치지 않는다: 리비전에서 고친다 (12/25).
    생산 중 공정 조정은 생산관리가 생산(Job) 화면에서 한다 (12/26)."""
    if svc.in_production(db, item.id):
        raise BusinessError(
            f"생산에 쓰인 품목이라 공정을 고칠 수 없어요: {item.code}",
            "이번 생산의 공정은 생산관리가 Job 화면에서 조정해요. "
            "다음 수주부터 바꾸려면 [리비전 만들기]로 고쳐 주세요.",
        )


@router.post("/{item_id}/routing")
def add_routing(
    request: Request,
    item_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ROUTING_EDIT)
    item = _item(db, item_id)
    if data.get("grid"):
        # 공정 추가 한 줄: 작업처 칸 하나 (비우면 자체)
        data["is_outsourced"] = "true" if data.get("partner_id") else ""
    try:
        _no_sales_routing(db, item)
        values = parse_row(db, ROUTING, data, ROUTING_FORM, partial=False)
        svc.add_routing_line(db, item, values)
    except FieldErrors as e:
        return _detail(
            request, db, item, auth, "routing", values=data, errors=e.errors, status_code=422
        )
    return _detail(request, db, item, auth, "routing", toast="공정을 추가했어요")


@router.post("/{item_id}/routing/generate")
def generate_routing(
    request: Request,
    item_id: int,
    db: DB,
    replace: bool = Form(False),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.ROUTING_EDIT)
    item = _item(db, item_id)
    _no_sales_routing(db, item)
    svc.generate_routing(db, item, replace=replace)
    return _detail(request, db, item, auth, "routing", toast="사양에서 공정을 만들었어요")


@router.post("/{item_id}/routing/{line_id}")
def update_routing(
    request: Request,
    item_id: int,
    line_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    item = _item(db, item_id)
    line = db.get(RoutingLine, line_id)
    if line is None or not svc.line_of_item(item, line):
        raise NotFoundError("공정 줄을 찾을 수 없어요.")
    _no_sales_routing(db, item)  # 생산에 쓰인 품목은 생산관리도 Job에서 (12/26)
    # 생산 확정된 품목은 영업이 못 고친다 (12/18): 공정 조정 권한(생산관리)이면 조정 요청으로
    full = auth.can(perm.ROUTING_EDIT)
    if full and auth.can(perm.ROUTING_ADJUST) and changes.routing_locked(db, item.id):
        full = False
    if not full:
        require_perm(auth, perm.ROUTING_ADJUST)
    # 세부 공정은 이 줄의 공정 안에서 찾는다
    data = {**data, "process_code": line.process_code}
    fields = [
        ROUTING.field(n)
        for n in (
            "seq",
            "process_code",
            "process_detail_id",
            "is_outsourced",
            "partner_id",
            "loss_rate",
            "lead_time_days",
        )
    ]
    if data.get("grid"):
        # 그리드: 작업처 칸 하나 (비우면 자체, 고르면 그 외주처로 외주)
        data["is_outsourced"] = "true" if data.get("partner_id") else ""
    if not full:
        # 생산: 고칠 수 있는 칸만, 영업에 알림 (변경 검토 3.4)
        fields = [ROUTING.field(n) for n in ("process_code", *svc.ROUTING_ADJUSTABLE)]
        values = parse_row(db, ROUTING, {"seq": line.seq, **data}, fields, partial=False)
        values.pop("process_code")
        # 생산의 공정 조정도 영업 승인 뒤 반영 (12/18)
        if (
            changes.request_routing_adjust(db, line, values, _change_reason(data), item=item)
            is None
        ):
            return _detail(request, db, item, auth, "routing", toast="바뀐 칸이 없어요")
        return _detail(request, db, item, auth, "routing", toast=ADJUST_REQUESTED)
    _no_sales_routing(db, item)
    values = parse_row(db, ROUTING, {"seq": line.seq, **data}, fields, partial=False)
    values.pop("process_code")
    svc.update_routing_line(db, line, values)
    return _detail(request, db, item, auth, "routing", toast="공정 줄을 고쳤어요")


@router.post("/{item_id}/components/changes/{req_id}/withdraw")
def withdraw_component_change(
    request: Request, item_id: int, req_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    item = _item(db, item_id)
    require_perm(auth, perm.ITEM_PERM[item.category])
    cr = changes.get(db, req_id)
    if cr.item_id != item.id or cr.kind not in changes.COMPONENT_KINDS:
        raise NotFoundError("변경 요청을 찾을 수 없어요.")
    changes.withdraw(db, cr)
    return _detail(request, db, item, auth, "components", toast="변경 요청을 철회했어요")


@router.post("/{item_id}/routing/changes/{req_id}/withdraw")
def withdraw_routing_change(
    request: Request, item_id: int, req_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    if not auth.can(perm.ROUTING_EDIT):
        require_perm(auth, perm.ROUTING_ADJUST)
    item = _item(db, item_id)
    cr = changes.get(db, req_id)
    if cr.item_id != item.id:
        raise NotFoundError("변경 요청을 찾을 수 없어요.")
    changes.withdraw(db, cr)
    return _detail(request, db, item, auth, "routing", toast="변경 요청을 철회했어요")


@router.post("/{item_id}/routing/{line_id}/delete")
def delete_routing(
    request: Request, item_id: int, line_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.ROUTING_EDIT)
    item = _item(db, item_id)
    line = db.get(RoutingLine, line_id)
    if line is None or not svc.line_of_item(item, line):
        raise NotFoundError("공정 줄을 찾을 수 없어요.")
    _no_sales_routing(db, item)
    svc.delete_routing_line(db, line)
    return _detail(request, db, item, auth, "routing", toast="공정을 뺐어요")
