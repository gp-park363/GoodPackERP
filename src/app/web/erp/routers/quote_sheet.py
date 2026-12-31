"""견적 화면 (12/31 box_cals 견적 이식 7-3, 가이드 5장).

- 견적 등록: 고객·납품 주소·유효 기간 + 박스(형태·사이즈·재질) + 칼사이즈 고르기 + 파일
  + 「칼선 의뢰 함께」. 칼사이즈를 고르면 그 배치로 첫 안까지 만든다.
- 견적 한 화면: 기본 정보 · 박스 · 파일 · 견적 시트(안마다 속성과 항목별 금액, 안 비교).
  저장은 아래 [저장하고 계산] 하나. 안 복사·배치 바꾸기 같은 동작도 /save로 보내 넣던 값을 먼저
  저장한 뒤 실행한다 (then=동작:번호). /preview는 저장하지 않고 다시 계산해 보여 주기만 한다.
- 확정: 안 고르기 + 박스마다 수량. 고칠 때는 단가 보기 권한도 있어야 한다.
- 발주서 전환 (3a, 14.13): 확정 견적 + 안마다 확정 칼선 안 + 납기 → 발주서(등록).

quotes 라우터보다 먼저 등록한다 (같은 주소 /sales/quotes/{id}/… 를 여기서 먼저 받는다).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from secrets import token_hex
from typing import Any
from urllib.parse import quote as urlquote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.calc import cutting
from app.calc import quote as quote_calc
from app.calc.cutting import PRESS_LABEL, SHAPES
from app.core import files as core_files
from app.core import setting
from app.core.auth.permissions import DATA_PRICE
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import dielines
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import Customer, CustomerAddress, Item
from app.domain.masterdata.sheet_size import SheetSize
from app.domain.sales import design_files as dfiles
from app.domain.sales import order_convert as oc
from app.domain.sales import permissions as perm
from app.domain.sales import prep, rules
from app.domain.sales import quote_sheet as qs
from app.domain.sales import request as req_svc
from app.domain.sales import service as svc
from app.domain.sales.models import Quote, SalesOrder
from app.web.erp.masters.engine import FieldErrors, parse_row
from app.web.erp.routers import quotes as old
from app.web.erp.routers.masters import flash_redirect, form_dict, require_perm
from app.web.erp.routers.requests import DIE_FIELDS
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter(prefix="/sales/quotes")

BOX_ROWS = 1
MODES = ("solo", "gang")  # 독판 · 합판
BOX_KEYS = (*qs.BOX_FIELDS, *qs.PAPER_FIELDS, "material", *qs.GRID_FIELDS, "turned", *qs.PAD_KEYS)
TABS = ("info", "boxes", "files", "sheet")
TIER_BOXES = 3
MAX_FIELDS = 20_000  # 안이 여럿이면 한 양식의 칸이 1,000개를 넘는다


async def _form(request: Request) -> FormData:
    return await request.form(max_fields=MAX_FIELDS)


FORM = Depends(_form)


def _texts(form: FormData) -> dict[str, str]:
    return {k: v for k, v in form.items() if isinstance(v, str)}


def _uploads(form: FormData) -> list[Any]:
    return [f for f in form.getlist("files") if not isinstance(f, str) and f.filename]


def _store(db: Session, q: Quote, form: FormData, note: str | None = None) -> None:
    for up in _uploads(form):
        qs.add_file(db, q, dfiles.store(db, up.file, up.filename, up.content_type), note)


def _quote(db: Session, quote_id: int) -> Quote:
    return old._quote(db, quote_id)


def _require_edit(auth: AuthInfo) -> None:
    """견적 시트는 원가·단가로 짠 화면이라 단가 보기 권한 없이 고칠 수 없다."""
    require_perm(auth, perm.QUOTE_EDIT)
    require_perm(auth, DATA_PRICE)


def _work(db: Session, quote_id: int, auth: AuthInfo) -> Quote:
    """고칠 견적: 단가를 보는 작성자·영업리더."""
    q = _quote(db, quote_id)
    old.require_work(db, q, auth)
    require_perm(auth, DATA_PRICE)
    return q


def _part(request: Request, name: str, ctx: dict[str, Any]) -> Response:
    """화면 일부 (틀 없이)."""
    return templates.TemplateResponse(request, f"sales/quotes/{name}", ctx)


# ================================================================ 입력 읽기


def to_int(v: Any, what: str) -> int | None:
    s = str(v or "").replace(",", "").strip()
    if not s:
        return None
    n = s.removeprefix("-")
    if not n.isascii() or not n.isdigit() or len(s) > 12:
        raise BusinessError(f"{what}은(는) 정수로 넣어 주세요: {s}")
    return int(s)


def to_dec(v: Any, what: str) -> Decimal | None:
    s = str(v or "").replace(",", "").strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation as e:
        raise BusinessError(f"{what}은(는) 숫자로 넣어 주세요: {s}") from e
    if not d.is_finite() or abs(d) >= 10**12:
        raise BusinessError(f"{what} 값이 너무 커요: {s}")
    return d


def to_date(v: Any, what: str) -> date | None:
    s = str(v or "").strip()
    try:
        return date.fromisoformat(s) if s else None
    except ValueError as e:
        raise BusinessError(f"{what} 날짜를 알 수 없어요: {s}") from e


def _sub(data: Mapping[str, str], prefix: str) -> dict[str, str]:
    return {k.removeprefix(prefix): v for k, v in data.items() if k.startswith(prefix)}


def _box_rows(data: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    """box-<키>-<칸> → {키: {칸: 값}}"""
    out: dict[str, dict[str, Any]] = {}
    for k, v in data.items():
        parts = k.split("-", 2)
        if len(parts) == 3 and parts[0] == "box" and parts[2] in BOX_KEYS:
            out.setdefault(parts[1], {})[parts[2]] = v
    return out


def _header(data: Mapping[str, str]) -> dict[str, Any]:
    margin = to_dec(data.get("margin_rate"), "목표 마진율")
    tiers = [str(data.get(f"tier-{i}") or "").strip() for i in range(1, TIER_BOXES + 1)]
    out = {
        "address_id": to_int(data.get("address_id"), "납품 주소"),
        "valid_kind": data.get("valid_kind"),
        "valid_until": to_date(data.get("valid_until"), "유효 기간"),
        "margin_rate": None if margin is None else margin / 100,
        "note": str(data.get("note") or "").strip() or None,
    }
    if "tier-1" in data:  # 견적 시트에서 고친다 (등록할 때는 설정의 기본 구간)
        out["default_tiers"] = " ".join(t.replace(",", "") for t in tiers if t)
    return out


INTS = {
    "sheet_length": "시트 장", "sheet_width": "시트 폭",
    "liner_length": "합지 원단 장", "liner_width": "합지 원단 폭",
    "back_length": "뒤 원지 장", "back_width": "뒤 원지 폭",
    "front_colors": "앞 도수", "front_spot": "앞 별색", "front_special": "앞 특별색",
    "back_colors": "뒤 도수", "back_spot": "뒤 별색", "back_special": "뒤 특별색",
}  # fmt: skip
DECS = {
    "sheet_price": "시트 단가", "liner_price": "합지 원단 단가", "back_price": "뒤 원지 단가",
    "freight": "운송비",
}  # fmt: skip


def _option_values(db: Session, d: Mapping[str, str]) -> dict[str, Any]:
    v: dict[str, Any] = {"name": d.get("name", "")}
    for k in ("print_method", "back_method", "press", "note"):
        v[k] = str(d.get(k) or "").strip() or None
    if "ratio_basis" in d:
        v["ratio_basis"] = None if d["ratio_basis"] == "up" else d["ratio_basis"]
    if "sheet_basis" in d:
        if d["sheet_basis"] not in qs.SHEET_BASIS:
            raise BusinessError("종이 매수 기준을 골라 주세요.")
        v["sheet_basis"] = None if d["sheet_basis"] == "need" else d["sheet_basis"]
        v["sheet_extra"] = _sheet_extra(d)
    if "base_item" in d:
        v["base_item_id"] = to_int(d["base_item"], "기준 박스")
    cats: dict[str, str | None] = {}
    for which in qs.SHEETS:
        it = qs.item_by_code(db, d.get(f"{which}_item"), qs.SHEET_LABEL[which])
        v[f"{which}_item_id"] = it.id if it else None
        cats[which] = it.category if it else None
    if cats["sheet"] == "S" and cats["liner"]:
        raise BusinessError(
            "합지 원단은 원지를 골랐을 때만 넣을 수 있어요.",
            "원지/원단 칸에 원지를 고르거나 합지 원단을 비워 주세요.",
        )
    if cats["sheet"]:  # 조합은 고른 원지·원단으로 정한다
        paper = "paper_board" if cats["liner"] else "paper"
        v["production_type"] = paper if cats["sheet"] == "P" else "board"
    for k, label in INTS.items():
        if k in d:
            v[k] = to_int(d[k], label)
    for k, label in DECS.items():
        if k in d:
            n = to_dec(d[k], label)  # 시트 단가를 비우면 기준 단가
            v[k] = n if n is not None or k in qs.SHEET_PRICES else Decimal(0)
    if "plate_fixed" in d:
        v["plate_fixed"] = to_dec(d["plate_fixed"], "판 단가")
    _order_prints(v)
    return v


def _sheet_extra(d: Mapping[str, str]) -> dict[str, Any] | None:
    """buy-spare-<자재>-<필요한 매수>, buy-unit-<자재>. 비운 칸은 자동."""
    spare: dict[str, dict[str, int]] = {}
    unit: dict[str, int] = {}
    for k, v in _sub(d, "buy-").items():
        kind, which, *rest = k.split("-")
        if which not in qs.SHEETS:
            continue
        n = to_int(v, "여분 매수" if kind == "spare" else "발주 단위")
        if n is None:
            continue
        if kind == "spare" and rest and rest[0].isdigit():
            if n < 0:
                raise BusinessError("여분 매수는 0 이상이어야 해요.")
            spare.setdefault(which, {})[rest[0]] = n
        elif kind == "unit":
            if n <= 0:
                raise BusinessError("발주 단위는 1 이상이어야 해요.")
            unit[which] = n
    out = {k: x for k, x in (("spare", spare), ("unit", unit)) if x}
    return out or None


def _order_prints(v: dict[str, Any]) -> None:
    """인쇄 1을 지우고 인쇄 2만 남기면 인쇄 1로 옮긴다. 고르지 않은 인쇄의 도수는 비운다."""
    parts = ("colors", "spot", "special")
    if v["print_method"] in (None, "none"):
        v["print_method"], v["back_method"] = v["back_method"] or "none", None
        for k in parts:
            v[f"front_{k}"], v[f"back_{k}"] = v.get(f"back_{k}"), None
    if not v["back_method"]:
        v |= {f"back_{k}": None for k in parts}
    if v["print_method"] == "none":
        v |= {f"front_{k}": None for k in parts}


def _option_boxes(d: Mapping[str, str]) -> list[tuple[int, int]]:
    return [
        (int(k[3:]), to_int(v, "조") or 0)
        for k, v in d.items()
        if k.startswith("up-") and k[3:].isdigit()
    ]


def _numbered(d: Mapping[str, str], prefix: str) -> list[dict[str, str]]:
    """p-<n>-<칸> → n 순서대로 줄. 「빼기」를 고른 줄은 뺀다."""
    rows: dict[int, dict[str, str]] = {}
    for k, v in d.items():
        parts = k.split("-", 2)
        if len(parts) == 3 and parts[0] == prefix and parts[1].isdigit():
            rows.setdefault(int(parts[1]), {})[parts[2]] = v
    return [rows[n] for n in sorted(rows) if not rows[n].get("del")]


def _option_processes(
    db: Session, opt: qs.QuoteOption, d: Mapping[str, str], values: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """인쇄·코팅·후가공·합지·톰슨·접착 칸 → 공정 목록."""
    sides = [
        s for s in ("front", "back") if d.get(f"{s}_method" if s == "back" else "print_method")
    ]
    uv = [tuple(k for k in md_rules.UV_OPTIONS if d.get(f"{s}_uv-{k}")) for s in sides]
    coats = [
        (n, to_dec(d.get(f"coat-{i}-price"), "코팅 단가"))
        for i in (1, 2)
        if (n := to_int(d.get(f"coat-{i}"), "코팅"))
    ]
    prices = {f"coat-{i}": p for i, (_n, p) in enumerate(coats, 1)}
    for i, s in enumerate(sides):  # 인쇄 1을 지우면 인쇄 2가 1로 온다
        prices[f"print-{i}"] = to_dec(d.get(f"{s}_print-price"), "인쇄 단가")
        for k in md_rules.UV_OPTIONS:
            prices[f"uv-{i}-{k}"] = to_dec(d.get(f"{s}_uvp-{k}"), "UV옵션 단가")
    for k, label in (("lam", "합지"), ("thomson", "톰슨"), ("punch", "타공")):
        prices[k] = to_dec(d.get(f"{k}-price"), f"{label} 단가")
    finishes = [
        qs.Finish(
            None if r["detail"] == "custom" else to_int(r["detail"], "후가공"),
            to_dec(r.get("price"), "후가공 단가"),
            to_int(r.get("item"), "후가공 대상"),
            r.get("name", "").strip(),
            r.get("basis") or "sheet",
        )
        for r in _numbered(d, "pp")
        if r.get("detail")
    ]
    glue = {
        int(k[3:-7]): (n, to_dec(d.get(f"{k[:-7]}-price"), "접착 단가"))
        for k, v in d.items()
        if re.fullmatch(r"gl-\d+-detail", k) and (n := to_int(v, "접착 방식"))
    }
    form = qs.ProcessForm(
        (*uv, (), ())[:2],  # type: ignore[arg-type]
        tuple(c for c, _p in coats), tuple(finishes), bool(d.get("lam")), bool(d.get("thomson")),
        glue, prices,
    )  # fmt: skip
    return qs.build_processes(db, opt, form, values["print_method"], values["back_method"])


def _option_extras(d: Mapping[str, str]) -> list[dict[str, Any]]:
    """부속: x-<줄>-part(품목 id 또는 custom)·name·basis·price·item. 카톤: carton·carton-price."""
    rows: list[dict[str, Any]] = [
        {
            "part_id": None if r["part"] == "custom" else to_int(r["part"], "부속품"),
            "name": r.get("name"),
            "basis": r.get("basis"),
            "item_id": to_int(r.get("item"), "부속 대상"),
            "unit_price": to_dec(r.get("price"), "부속 단가"),
        }
        for r in _numbered(d, "x")
        if r.get("part")
    ]
    if d.get("carton"):
        price = to_dec(d.get("carton-price"), "카톤 단가")
        rows.append({"name": qs.CARTON, "basis": "pack", "unit_price": price})
    return rows


def _option_pads(d: Mapping[str, str]) -> list[dict[str, Any]]:
    """pad-<줄>-source·name·item·per_box·sheet·length·width·price"""
    return [
        {
            "source": r["source"], "name": r.get("name"), "sheet_item": r.get("sheet"),
            "item_id": to_int(r.get("item"), "속지를 넣을 박스"),
            "per_box": to_int(r.get("per_box"), "박스당 장수"),
            "length": to_int(r.get("length"), "속지 장"),
            "width": to_int(r.get("width"), "속지 폭"),
            "unit_price": to_dec(r.get("price"), "속지 단가"),
        }
        for r in _numbered(d, "pad")
        if r.get("source")
    ]  # fmt: skip


# ================================================================ 화면


def _papers(db: Session, cats: tuple[str, ...]) -> list[tuple[str, str]]:
    rows = db.execute(
        select(Item.code, Item.name)
        .where(Item.category.in_(cats), Item.is_active.is_(True))
        .order_by(Item.category, Item.name)
    )
    return [(c, n) for c, n in rows]


def _tier_inputs(db: Session, text: str | None) -> list[str]:
    try:
        qtys = quote_calc.parse_tiers(text or setting.get(db, setting.QUOTE_TIERS))
    except ValueError:
        qtys = []
    vals = [f"{n:,}" for n in qtys[:TIER_BOXES]]
    return vals + [""] * (TIER_BOXES - len(vals))


FLUTE_CODES = {"A": "FA", "B": "FB", "E": "FE FF FG", "EB": "EB", "BB": "BB", "BA": "BA"}


def _board_lists(form: qs.MaterialForm) -> str:
    """재질에 맞는 원단 목록 (_lists.html의 list-boards-<골 코드>)."""
    if form.flutes is None:
        return "boards"
    codes = " ".join(FLUTE_CODES[f] for f in form.flutes)
    return " ".join(f"boards-{c}" for c in codes.split())


def _spec_tools(db: Session) -> dict[str, Any]:
    """박스 스펙 화면이 쓰는 함수."""
    return {
        "pad_info": qs.pad_info,
        "knife": lambda row: qs.knife(db, row),
        "board_lists": _board_lists,
        "material": lambda row: qs.material_form(db, row),
        "item_name": lambda code: db.scalar(select(Item.name).where(Item.code == code)) or code,
    }


def _box_values(box: qs.QuoteBox, order: list[int]) -> dict[str, Any]:
    """저장한 박스 → 폼 값. order = 패드가 아닌 박스의 품목 id."""
    it, pad = box.item, qs.pad_info(box.item)
    papers = {
        k: p.code if (p := getattr(box, k.removesuffix("_id"))) else "" for k in qs.PAPER_FIELDS
    }
    parent = order.index(pad.parent_id) + 1 if pad.parent_id in order else 0
    return {
        **{k: getattr(it, k) for k in qs.BOX_FIELDS}, **papers,
        "material": box.material, "cols": box.grid_cols, "rows": box.grid_rows,
        "turned": "1" if box.turned else "",
        "pad_parent": str(parent), "pad_qty": pad.qty, "pad_grain": pad.grain or "",
    }  # fmt: skip


def _nest(text: str | None) -> qs.Nest | None:
    """'가로:세로:가로:세로:위아래(0·1)' → 합판 배치. 끝에 ':1'이 더 있으면 장·폭을 바꾼 것."""
    v = (text or "").split(":")
    if len(v) not in (5, 6) or not all(x.isdigit() and len(x) < 4 for x in v):
        return None
    a, b, c, d, stacked, turned = map(int, (*v, "0")[:6])
    return a, b, c, d, bool(stacked), bool(turned)


def _knives(
    db: Session, rows: Mapping[str, Mapping[str, Any]], mode: str | None, nest: str | None,
    *, was: str = "", again: bool = False,
) -> dict[str, Any]:  # fmt: skip
    """칼사이즈 창: 박스가 하나면 독판, 둘이면 독판·합판. was = 안에서 쓰고 있는 합판 배치."""
    filled = [(k, row) for k, row in rows.items() if qs.box_filled(row)]
    pads = [row.get("box_type") == md_rules.PAD_TYPE for _k, row in filled]
    at = qs.gang_pair(pads)
    pair = [filled[i] for i in at] if at else []
    out: dict[str, Any] = {
        "rows": filled, "pair": [k for k, _row in pair],
        "with_pad": bool(at and pads[at[0]] != pads[at[1]]),
        "mode": mode if pair and mode in MODES else "solo",
        "nest": "", "was": was, "again": again, "gang": None, "why": "", "note": "",
    }  # fmt: skip
    if pair and out["mode"] == "solo":
        out["note"] = qs.gang_note(db, [row for _k, row in pair])
    if out["mode"] == "gang":
        try:
            out["gang"] = qs.gang_preview(db, [row for _k, row in pair], _nest(nest))
        except BusinessError as e:
            out["why"] = e.display()
        else:
            out["nest"] = nest if out["gang"].picked else ""
    return out


def _addresses(db: Session, customer_id: int | None = None) -> list[tuple[int, str, str]]:
    """납품 주소 (번호, 고객 코드, 이름)."""
    stmt = (
        select(CustomerAddress, Customer.code)
        .join(Customer, Customer.id == CustomerAddress.customer_id)
        .where(Customer.is_active.is_(True))
        .order_by(CustomerAddress.id)
    )
    if customer_id is not None:
        stmt = stmt.where(CustomerAddress.customer_id == customer_id)
    return [
        (a.id, code, f"{a.kind} · {a.address}" if a.kind else a.address)
        for a, code in db.execute(stmt)
    ]


def _sheet_ctx(db: Session, q: Quote, auth: AuthInfo) -> dict[str, Any]:
    mine = old.can_work(q, auth)
    offered = [o for o in q.options if not o.excluded]
    base = offered[0] if offered else None
    papers, boards = _papers(db, ("P",)), _papers(db, ("S",))
    return {
        "page_title": q.code,
        "q": q,
        "rules": rules,
        "rules_md": md_rules,
        "qs": qs,
        "box_types": qs.box_types(db),
        **_spec_tools(db),
        "base": base,
        "diff": {o.id: qs.differs(base, o) if base and o is not base else set() for o in q.options},
        "warnings": {o.id: qs.option_warnings(db, o) for o in q.options},
        "ctx_of": {o.id: qs.rate_context(db, o) for o in q.options},
        "blank_of": {o.id: qs.shown_blank(db, o) for o in q.options},
        "paper_of": {
            o.id: qs.paper_lines(
                db, o, [(s.length, s.width) for s in (o.size, o.liner_size, o.back_size)]
            )
            for o in q.options
        },
        "press_label": PRESS_LABEL,
        "tier_qtys": qs.tier_qtys(db, q),
        "tier_price": qs.tier_price,
        "process_form": {
            # 원지/원단을 고르기 전에만 표준 공정을 채워 보인다. 그 뒤에 뺀 것은 그대로 둔다
            o.id: qs.read_processes(db, o, fill=q.status == "draft" and not o.sheet_item_id)
            for o in q.options
        },
        "hints": {o.id: qs.price_hints(db, o) for o in q.options},
        "standard": {
            o.id: {w: qs.sheet_standard(db, o, w) for w in qs.SHEETS}
            | {"plate": qs.plate_standard(db, o)}
            for o in q.options
        },
        "details": {
            c: [
                d
                for d in md.details(db)
                if d.process_code == c and d.code not in md_rules.UV_OPTIONS
            ]
            for c in ("OP02", "OP03", "OP07")
        },
        "same_flute": lambda it: _board_lists(
            qs.MaterialForm(flutes=(cutting.flute_name(it.flute) or "",))
        ),
        "pad_lists": "papers "
        + _board_lists(qs.MaterialForm(flutes=cutting.material_flutes("", "board"))),
        "cost_rows": qs.cost_rows,
        "ratio_choices": {o.id: qs.ratio_choices(db, o) for o in q.options if len(o.boxes) > 1},
        "buys": {o.id: qs.buy_rule(db, o) for o in q.options if o.boxes},
        "parts": md.parts(db),
        "carton_price": qs.carton_price(db),
        "paper_only": papers,
        "board_only": boards,
        "sheet_choices": [*papers, *boards],
        "paper_choices": {"paper_item_id": papers, "board_item_id": boards},
        "prep_kinds": md.codes(db, "prep_kind"),
        "prep_rates": prep.rates(db, prep.kinds(db)),
        "versions": svc.quote_versions(db, q.id),
        "addresses": _addresses(db, q.customer_id),
        "values": {
            "valid_until": q.valid_until,
            "valid_kind": q.valid_kind or "date",
            "margin_rate": f"{(q.margin_rate * 100).normalize():f}",
            "note": q.note,
            "address_id": q.address_id,
        },
        "tier_inputs": _tier_inputs(db, q.default_tiers),
        "ro": q.status != "draft" or not mine or not auth.can(DATA_PRICE),
        "author": old.author(db, q),
        "can_edit": mine,
        "can_price": auth.can(DATA_PRICE),
        "can_request": mine and auth.can(perm.REQUEST_EDIT),
        "can_order": mine and auth.can(perm.ORDER_EDIT) and auth.can(DATA_PRICE),
        "dieline": dielines.of_quote(db, q.id),
        "die_done": [
            (
                dl,
                dielines.lines_text(dl),
                dielines.blank_text(dl),
                dielines.sheet_text(dl),
                qs.dieline_options(q, dl),
            )
            for dl in qs.confirmed_dielines(db, q.id)
        ],
        "die_request": req_svc.active_request_of_quote(db, q.id, "die"),
        "files": qs.files(db, q),
        "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
        "orders": db.scalars(
            select(SalesOrder).where(SalesOrder.quote_id == q.id).order_by(SalesOrder.id)
        ).all(),
        "layout": None,
        "gang": None,
        "boxes": [
            (b, _box_values(b, [x.item_id for x in q.boxes if not qs.is_pad(x.item)]))
            for b in q.boxes
        ],
        "bundles": qs.bundles(db, q),
    }


def _sheet(
    request: Request,
    db: Session,
    q: Quote,
    auth: AuthInfo,
    *,
    toast: str | None = None,
    tab: str = "",
    opt: str | int = "",
    **extra: Any,
) -> Response:
    part = request.headers.get("HX-Target") == "quote-sheet"
    ctx = {**_sheet_ctx(db, q, auth), "tab": tab if tab in TABS else "sheet", **extra}
    nests = [n for o in q.options if (n := qs.saved_nest(o))]
    if "nest" not in ctx and nests:  # 이미 합판 안이 있으면 그 배치부터 보인다
        ctx |= {"mode": "gang", "nest": qs.nest_code(nests[0])}
    rows = {str(b.id): row for b, row in ctx["boxes"]}
    used = {qs.nest_code(n) for n in nests}
    was = n if (n := ctx.get("nest") or "") in used else ""
    ctx["kn"] = _knives(db, rows, ctx.get("mode"), ctx.get("nest"), was=was)
    # 보고 있던 안. 없으면 확정한 안 → 기준 안 → 첫 안
    chosen = next((o for o in q.options if o.chosen), None) or ctx["base"]
    first = chosen or next(iter(q.options), None)
    ctx["cur_opt"] = next((o for o in q.options if str(o.id) == str(opt)), first)
    if not part:
        return render(templates, request, "sales/quotes/sheet.html", ctx, toast=toast)
    r = _part(request, "_sheet_body.html", ctx)
    if toast:
        r.headers["HX-Trigger"] = json.dumps({"toast": {"message": toast}})
    return r


def _new_page(
    request: Request, db: Session, auth: AuthInfo, data: Mapping[str, str], error: str | None = None
) -> Response:
    rows = _box_rows(data)
    keys = [k for k in rows if qs.box_filled(rows[k])] or [f"n{i + 1}" for i in range(BOX_ROWS)]
    customers = db.execute(
        select(Customer.code, Customer.name)
        .where(Customer.is_active.is_(True))
        .order_by(Customer.name)
    ).all()
    margin = setting.get(db, setting.QUOTE_MARGIN_RATE) * 100
    return render(
        templates,
        request,
        "sales/quotes/new.html",
        {
            "page_title": "견적 등록", "rules": rules,
            "values": {"margin_rate": f"{margin:g}", "valid_kind": "month", **data},
            "customers": [(c, n) for c, n in customers],
            "addresses": _addresses(db),
            "paper_choices": {
                "paper_item_id": _papers(db, ("P",)), "board_item_id": _papers(db, ("S",)),
            },
            **_spec_tools(db),
            "box_types": qs.box_types(db), "box_keys": keys, "box_rows": rows, "error": error,
            "kn": _knives(db, rows, data.get("nest-mode"), data.get("nest")),
            "nameless": [k for k in keys if error and qs.nameless(rows.get(k, {}))],
            "ro": False, "press_label": PRESS_LABEL,
            "can_request": auth.can(perm.REQUEST_EDIT),
            "max_mb": dfiles.max_bytes(db) // (1024 * 1024),
        },
        status_code=422 if error else 200,
    )  # fmt: skip


def _customer_id(db: Session, code: str | None) -> int:
    found = db.scalar(
        select(Customer.id).where(
            Customer.code == str(code or "").strip(), Customer.is_active.is_(True)
        )
    )
    if found is None:
        raise BusinessError("고객을 목록에서 골라 주세요.")
    return found


def _die_values(db: Session, data: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return parse_row(db, None, dict(data), DIE_FIELDS, partial=False)
    except FieldErrors as e:
        raise BusinessError(" / ".join(e.errors.values())) from e


@router.get("/new")
def new_quote(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    _require_edit(auth)
    return _new_page(request, db, auth, {})


@router.post("/new")
def create_quote(
    request: Request, db: DB, form: FormData = FORM, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """견적 등록: 고객 + 박스들 + 파일. 칼사이즈를 골랐으면 안까지, 「함께」면 칼선 의뢰도."""
    _require_edit(auth)
    data = _texts(form)
    if data.get("with_dieline"):
        require_perm(auth, perm.REQUEST_EDIT)
    try:
        values = {**_header(data), "customer_id": _customer_id(db, data.get("customer_id"))}
        dieline = _die_values(db, _sub(data, "die-")) if data.get("with_dieline") else None
        q = qs.register_quote(db, values, list(_box_rows(data).values()), dieline=dieline)
        made = _make(db, q, data)
        _store(db, q, form)
    except BusinessError as e:
        db.rollback()
        return _new_page(request, db, auth, data, e.display())
    # 고른 칼사이즈가 있으면 안까지 만들었으니 견적 시트로, 없으면 칼사이즈부터
    return flash_redirect(f"/sales/quotes/{q.id}" + ("" if made else "?tab=boxes"), "created")


def _make(db: Session, q: Quote, data: Mapping[str, str]) -> list[qs.QuoteOption]:
    """고른 칼사이즈로 안 만들기. 합판 = 안 하나, 독판 = 박스마다 안 하나. 고른 것이 없으면 []."""
    pair = qs.gang_pair([qs.is_pad(b.item) for b in q.boxes])
    if pair and data.get("nest-mode") == "gang":
        n = _nest(data.get("nest"))
        if not n:
            return []
        rest = [b for i, b in enumerate(q.boxes) if i not in pair]  # 합판에 넣지 않은 패드
        a, b = (q.boxes[i].id for i in pair)
        return [qs.add_gang(db, q, a, b, n), *(qs.add_option(db, q, boxes=[x]) for x in rest)]
    # 칼사이즈를 계산하지 않는 형태는 빈 안을 만들고 박스 화면에서 조·시트를 넣는다
    ready = any(b.grid_cols or (b.item.box_type and b.item.box_type not in SHAPES) for b in q.boxes)
    return qs.add_solo(db, q) if ready else []


@router.get("/knives")
def knives_panel(
    request: Request,
    db: DB,
    pick: str = "",
    again: bool = False,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """박스를 다 넣은 뒤의 칼사이즈 창. pick = 고른 합판 배치."""
    _require_edit(auth)
    d = dict(request.query_params)
    was = d.get("nest-was", "")
    kn = _knives(db, _box_rows(d), d.get("nest-mode"), pick or d.get("nest"), was=was, again=again)
    return _part(request, "_knives.html", {"kn": kn, "ro": False, "press_label": PRESS_LABEL,
                                         **_spec_tools(db)},
    )  # fmt: skip


@router.get("/cutting")
def cutting_panel(
    request: Request,
    db: DB,
    key: str,
    pick: str = "",
    again: bool = False,
    turn: bool = False,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """박스 스펙 → 칼사이즈 격자. pick = 가로x세로 (0x0이면 고른 것 지우기), turn = 장·폭 바꾸기."""
    _require_edit(auth)
    if not key.isalnum():
        raise NotFoundError("없는 박스예요.")
    row = _box_rows(dict(request.query_params)).get(key, {})
    if pick:
        row["cols"], _, row["rows"] = pick.partition("x")
        row["turned"] = ""
    if turn:
        row["turned"] = "" if row.get("turned") else "1"
    ctx = {"key": key, "k": qs.knife(db, row), "press_label": PRESS_LABEL, "ro": False}
    return _part(request, "_knife.html", {**ctx, "again": again})


@router.get("/material")
def material_panel(
    request: Request, db: DB, key: str, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """형태나 재질을 바꾸면 고를 수 있는 재질·원지·원단을 다시 그린다. 맞지 않는 값은 비운다."""
    _require_edit(auth)
    if not key.isalnum():
        raise NotFoundError("없는 박스예요.")
    row = _box_rows(dict(request.query_params)).get(key, {})
    form = qs.material_form(db, row)
    board = qs._find(db, row.get("board_item_id"))
    if board and not qs.board_fits(form.flutes, board):
        row["board_item_id"] = ""
    if not form.double:
        row["back_item_id"] = ""
    r = _part(request, "_material.html", {"key": key, "row": row, "ro": False, **_spec_tools(db)})
    r.headers["HX-Trigger-After-Settle"] = "spec-ready"  # 바뀐 재질로 칼사이즈를 다시 계산
    return r


@router.get("/box-form")
def box_form(
    request: Request, db: DB, pad: bool = False, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """빈 박스 한 칸. pad = 형태를 패드로."""
    _require_edit(auth)
    row = {"box_type": md_rules.PAD_TYPE, "name": "패드"} if pad else {}
    ctx = {
        "key": f"n{token_hex(4)}", "row": row, "box": None, "ro": False,
        "box_types": qs.box_types(db), "press_label": PRESS_LABEL, **_spec_tools(db),
    }  # fmt: skip
    return _part(request, "_box_row.html", ctx)


@router.get("/{quote_id}")
def quote_detail(
    request: Request,
    quote_id: int,
    db: DB,
    tab: str = "",
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW)  # 상세는 디자인 조회로도 (링크)
    return _sheet(request, db, _quote(db, quote_id), auth, tab=tab)


# ================================================================ 저장


def _save_all(db: Session, q: Quote, data: Mapping[str, str]) -> None:
    """기본 정보 · 박스 · 안 · 조정 단가 · 운송비 · 준비비를 한 번에. 틀리면 모두 되돌린다."""
    qs._editable(q)
    svc.update_quote(db, q, _header(data))
    picks, papers = qs.box_picks(q), qs.box_papers(q)
    layouts = {o.id: qs.layout_now(db, o) for o in q.options}
    by_id = {str(b.id): b for b in q.boxes}
    rows = _box_rows(data)
    qs.check_names(list(rows.values()))
    pads: dict[int, Mapping[str, Any]] = {}
    for key, row in rows.items():
        box = by_id.get(key)
        if box:
            qs.update_box(db, q, box, row)
        elif not key.isdigit() and qs.box_filled(row):
            box = qs.add_box(db, q, row)
        if box:
            pads[box.item_id] = row
    qs.link_pads(db, q, pads)
    for opt in q.options:
        d = _sub(data, f"o{opt.id}-")
        if not d.get("has_processes"):
            continue  # 화면에 없던 안
        values, material = _option_values(db, d), qs.option_material(db, opt)
        procs = _option_processes(db, opt, d, values)
        qs.update_option(
            db, q, opt, values,
            boxes=_option_boxes(d) or None, processes=procs, extras=_option_extras(d),
            pads=_option_pads(d),
        )  # fmt: skip
        qs.check_material(db, opt, material)
        for ob in opt.boxes:
            qs.set_box_pack(q, ob, _sub(data, f"ob{ob.id}-pack-"))
            fees = _sub(data, f"ob{ob.id}-")
            if fees.get("has_prep"):
                rows_ = [r for r in _numbered(fees, "prep") if r.get("kind")]
                qs.set_box_prep(
                    db, q, ob,
                    [(r["kind"], r.get("name", ""), _fee(r.get("amount"))) for r in rows_],
                )  # fmt: skip
        for f in opt.freights:
            if f"f-{f.id}-amount" in data:
                qs.set_freight(q, f, to_dec(data[f"f-{f.id}-amount"], "운송비"))
        for ob in opt.boxes:
            for t in ob.tiers:
                if f"t-{t.id}-price" in data:
                    qs.set_tier_price(db, q, t, to_dec(data[f"t-{t.id}-price"], "조정 단가"))
    make = data.get("then") == "make"  # 새 안을 만들 때는 있던 안의 재질·배치를 그대로 둔다
    if not make:
        qs.follow_papers(db, q, papers)
    for opt in q.options:
        qs.follow_spec(db, opt, layouts[opt.id])
    if not make:
        qs.follow_boxes(db, q, picks)
        was, new = _nest(data.get("nest-was")), _nest(data.get("nest"))
        if data.get("nest-mode") == "gang" and was and new:
            qs.follow_nest(db, q, was, new)
    qs.recalc_quote(db, q)
    if _late_values(db, q, data):
        qs.recalc_quote(db, q)


def _fee(v: Any) -> Decimal:
    return to_dec(v, "별도 청구 금액") or Decimal(0)


def _late_values(db: Session, q: Quote, data: Mapping[str, str]) -> bool:
    """저장 전에 새로 생긴 수량 구간에 넣은 값: tn-<안 박스>-<수량>-price, fn-<안>-<수량>-amount."""
    found = False
    for opt in q.options:
        for f in opt.freights:
            if v := data.get(f"fn-{opt.id}-{f.qty}-amount"):
                qs.set_freight(q, f, to_dec(v, "운송비"))
                found = True
        for ob in opt.boxes:
            for t in ob.tiers:
                if v := data.get(f"tn-{ob.id}-{t.qty}-price"):
                    qs.set_tier_price(db, q, t, to_dec(v, "조정 단가"))
                    found = True
    return found


def _then(
    db: Session, q: Quote, action: str, data: Mapping[str, str]
) -> tuple[str, dict[str, Any]]:
    """저장한 뒤 할 동작 → (토스트, 화면에 더 넘길 값)."""
    name, *args = action.split(":")
    if not all(a.isdigit() for a in args):
        raise NotFoundError("없는 동작이에요.")
    ids = [int(a) for a in args]
    if name == "add" and not ids:
        if any(qs.is_pad(b.item) for b in q.boxes) or qs.papers_differ(
            q.boxes
        ):  # 종이가 다르면 한 안에 넣을 수 없다
            made = qs.add_solo(db, q)
            return f"{', '.join(o.name for o in made)} 추가했어요", {"opt": made[0].id}
        new = qs.add_option(db, q)
        return f"{new.name} 추가했어요", {"opt": new.id}
    if name == "make" and not ids:
        made = _make(db, q, data)
        if not made:
            pair = qs.gang_pair([qs.is_pad(b.item) for b in q.boxes])
            gang = pair and data.get("nest-mode") == "gang"
            if gang and pair and (why := qs.gang_reason(*(q.boxes[i] for i in pair))):
                raise BusinessError(why)
            raise BusinessError("칼사이즈에서 배치를 먼저 골라 주세요.")
        text = f"{', '.join(o.name for o in made)} 만들었어요"
        return text, {"opt": made[0].id, "tab": "sheet"}
    if name == "box-delete" and len(ids) == 1:
        box = next((b for b in q.boxes if b.id == ids[0]), None)
        if box is None:
            raise NotFoundError("견적 박스를 찾을 수 없어요.")
        qs.remove_box(db, q, box)
        return "박스를 뺐어요", {"tab": "boxes"}
    if name == "die" and len(ids) in (1, 2):
        into = qs.apply_dieline(db, q, ids[0], qs._option(q, ids[1]) if ids[1:] else None)
        return f"{into.name}에 칼선의 조와 칼사이즈를 넣었어요", {"opt": into.id, "tab": "boxes"}
    if not ids:
        raise NotFoundError("없는 동작이에요.")
    opt = qs._option(q, ids[0])
    match name, ids[1:]:
        case "copy", []:
            new = qs.add_option(db, q, copy_from=opt)
            return f"{new.name} 추가했어요", {"opt": new.id}
        case "exclude" | "include", []:
            qs.set_excluded(db, q, opt, name == "exclude")
            how = "제안하지 않아요" if name == "exclude" else "다시 제안해요"
            return f"{opt.name}: {how}", {}
        case "delete", []:
            qs.delete_option(db, q, opt)
            return f"{opt.name} 지웠어요", {}
        case "layout", [] if len(opt.boxes) == 2:
            return "", {"gang": qs.gang_table_for(db, opt)}
        case "gang-apply", [_, _, _, _, _]:
            qs.apply_gang(db, q, opt, (*ids[1:5], bool(ids[5]), False))  # type: ignore[arg-type]
            up = " + ".join(f"{ob.up}조" for ob in opt.boxes)
            nest = ":".join(str(i) for i in ids[1:])
            return f"합판 {up}를 넣었어요", {"mode": "gang", "nest": nest}
        case "turn", []:
            qs.turn_layout(db, q, opt)
            n = qs.saved_nest(opt)
            size = "×".join(map(str, qs.shown_blank(db, opt) or ()))
            return f"{opt.name}: 칼사이즈를 {size}로 바꿨어요", (
                {"mode": "gang", "nest": qs.nest_code(n)} if n else {}
            )
        case "layout", []:
            return "", {"layout": {"opt": opt, "rows": qs.layout_candidates(db, q, opt)}}
        case "apply", [cols, rows]:
            qs.apply_layout(db, q, opt, cols, rows)
            return f"{cols}×{rows} 배치로 {cols * rows}조를 넣었어요", {}
    raise NotFoundError("없는 동작이에요.")


@router.post("/{quote_id}/save")
def save(
    request: Request,
    quote_id: int,
    db: DB,
    form: FormData = FORM,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """아래 [저장하고 계산] 하나: 작성 중이면 모든 칸, 파일은 상태와 상관없이."""
    q = _quote(db, quote_id)
    old.require_work(db, q, auth)
    data = _texts(form)
    toast, extra = "저장했어요", {}
    if q.status == "draft":
        require_perm(auth, DATA_PRICE)
        require_perm(auth, md_perm.ITEM_PERM["F"])  # 견적 박스 = 견적품
        _save_all(db, q, data)
        if data.get("then"):
            toast, extra = _then(db, q, data["then"], data)
    elif "margin_rate" in data:  # 다른 곳에서 먼저 제출·확정한 견적의 예전 화면
        raise BusinessError(
            f"{rules.QUOTE_STATUS[q.status]} 견적은 고칠 수 없어요.",
            "화면을 새로 고친 뒤 [다시 작성]을 눌러 주세요.",
        )
    _store(db, q, form, data.get("file_note"))
    keep = {k: data.get(k, "") for k in ("tab", "opt")}
    if "nest-mode" in data:
        keep |= {"mode": data["nest-mode"], "nest": data.get("nest", "")}
    db.flush()
    r = _sheet(request, db, q, auth, toast=toast or None, **{**keep, **extra})
    if extra.get("tab") == "sheet":  # 박스 화면 아래에서 새 안으로 옮겨 간다
        r.headers["HX-Reswap"] = "innerHTML show:window:top"
    return r


@router.post("/{quote_id}/preview")
def preview(
    request: Request,
    quote_id: int,
    db: DB,
    form: FormData = FORM,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """저장하지 않고 지금 화면 값으로 견적 시트를 다시 계산해 보여 준다 (quote.js 「바로 계산」)."""
    q = _work(db, quote_id, auth)
    data = _texts(form)
    saved = {
        "t": {t.id for o in q.options for ob in o.boxes for t in ob.tiers},
        "f": {f.id for o in q.options for f in o.freights},
    }
    boxes = {ob.id for o in q.options for ob in o.boxes}
    try:
        _save_all(db, q, data)
        if {ob.id for o in q.options for ob in o.boxes} != boxes:
            raise BusinessError("안의 박스 구성이 바뀌었어요.", "[저장하고 계산]을 눌러 주세요.")
        ctx = _sheet_ctx(db, q, auth)
        cur = next((o for o in q.options if str(o.id) == data.get("opt")), q.options[0])
        return _part(request, "_live.html", {**ctx, "cur_opt": cur, "saved": saved})
    except BusinessError as e:
        return Response(e.display(), status_code=e.status_code, media_type="text/plain")
    finally:
        db.rollback()


# ================================================================ 근거 · 공급사 단가


@router.get("/{quote_id}/tiers/{tier_id}")
def tier_detail(
    request: Request, quote_id: int, tier_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """계산 근거 창."""
    require_perm(auth, perm.VIEW)
    require_perm(auth, DATA_PRICE)
    q = _quote(db, quote_id)
    for o in q.options:
        for ob in o.boxes:
            for t in ob.tiers:
                if t.id == tier_id:
                    ctx = {"q": q, "o": o, "ob": ob, "t": t, "tier_price": qs.tier_price}
                    return _part(request, "_detail.html", ctx)
    raise NotFoundError("저장한 계산을 찾을 수 없어요.", "[저장]한 뒤 다시 눌러 주세요.")


@router.get("/{quote_id}/options/{option_id}/prices/{which}")
def price_options(
    request: Request,
    quote_id: int,
    option_id: int,
    which: str,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """공급사별 시트 단가. 화면에 넣은 자재·규격(저장 전이어도)으로 찾는다."""
    opt = qs._option(_work(db, quote_id, auth), option_id)
    if which not in qs.SHEETS:
        raise NotFoundError("없는 자재 칸이에요.")
    d = _sub(dict(request.query_params), f"o{opt.id}-")
    item = qs.item_by_code(db, d.get(f"{which}_item"), qs.SHEET_LABEL[which])
    if item is None:
        raise BusinessError(f"{qs.SHEET_LABEL[which]} 칸을 먼저 골라 주세요.")
    size = SheetSize(to_int(d.get(f"{which}_length"), "장"), to_int(d.get(f"{which}_width"), "폭"))
    return _part(
        request,
        "_prices.html",
        {
            "item": item, "size": size, "field": f"o{opt.id}-{which}_price",
            "rows": md.quote_price_options(db, item, size),
            "missing": qs.price_missing(db, item, size),
        },
    )  # fmt: skip


# ================================================================ 칼선 의뢰 · 파일


@router.post("/{quote_id}/dieline")
def request_dieline(
    request: Request,
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """[칼선 의뢰] (나중에): 박스 모두로. 고객 도면은 의뢰 화면에서 더 올린다."""
    require_perm(auth, perm.REQUEST_EDIT)
    q = _quote(db, quote_id)
    old.require_work(db, q, auth)
    req = qs.request_dieline(db, q, [b.item_id for b in q.boxes], _die_values(db, data))
    return flash_redirect(f"/sales/requests/{req.id}", "created")


# ---------------------------------------------------------------- 파일


@router.get("/{quote_id}/files/{file_row_id}")
def download(
    quote_id: int, file_row_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, perm.VIEW, perm.DESIGN_VIEW)
    f = qs.get_file(db, file_row_id)
    if f.quote_id != quote_id:
        raise NotFoundError("견적 파일을 찾을 수 없어요.")
    obj, fh = core_files.open_for_download(
        db, f.file_id, purpose=f"견적 파일 {f.file.original_name}"
    )
    return StreamingResponse(
        fh,
        media_type=obj.content_type or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{urlquote(obj.original_name)}"
        },
    )


@router.post("/{quote_id}/files/{file_row_id}/retire")
def retire(
    request: Request,
    quote_id: int,
    file_row_id: int,
    db: DB,
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    q = _quote(db, quote_id)
    old.require_work(db, q, auth)
    f = qs.get_file(db, file_row_id)
    if f.quote_id != q.id:
        raise NotFoundError("견적 파일을 찾을 수 없어요.")
    qs.retire_file(db, f)
    return _sheet(request, db, q, auth, toast="지난 파일로 돌렸어요", tab="files")


# ---------------------------------------------------------------- 확정


def _picks(q: Quote, data: Mapping[str, str]) -> dict[int, dict[int, int]]:
    """pick-<안 id> = 고름, qty-<안 id>-<박스 품목 id> = 수량."""
    return {
        o.id: {
            ob.item_id: to_int(data.get(f"qty-{o.id}-{ob.item_id}"), "수량") or 0 for ob in o.boxes
        }
        for o in q.options
        if data.get(f"pick-{o.id}")
    }


@router.get("/{quote_id}/confirm")
def confirm_form(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """견적 확정 팝업: 안 고르기 + 박스마다 수량 (고른 안들이 박스를 빠짐없이 한 번씩)."""
    q = _work(db, quote_id, auth)
    if q.status not in ("draft", "sent"):
        raise BusinessError("작성·제출 상태 견적만 확정할 수 있어요.")
    data = [
        {
            "id": o.id,
            "name": o.name,
            "on": False,
            "zero": qs.zero_prices(db, o),
            "boxes": [
                {
                    "item": ob.item_id,
                    "name": ob.item.name,
                    "up": ob.up,
                    "parent": qs.pad_info(ob.item).parent_id,
                    "per": qs.pad_info(ob.item).qty,
                    "qty": ob.tiers[0].qty if ob.tiers else 0,
                    "tiers": [{"qty": t.qty, "price": float(qs.tier_price(t))} for t in ob.tiers],
                }
                for ob in o.boxes
            ],
        }
        for o in q.options
        if not o.excluded
    ]
    return render(
        templates,
        request,
        "sales/quotes/confirm.html",
        {"page_title": f"{q.code} 견적 확정", "q": q, "data": data},
    )


@router.get("/{quote_id}/confirm/prices")
def confirm_prices(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """확정 화면: 고른 안의 박스 수량마다 적용 단가."""
    q = _work(db, quote_id, auth)
    data = dict(request.query_params)
    prices = qs.confirm_prices(db, q, _picks(q, data), together=bool(data.get("together")))
    return JSONResponse(
        {f"{o}-{i}": {"price": float(p.price), "note": p.note} for (o, i), p in prices.items()}
    )


@router.post("/{quote_id}/confirm")
def confirm(
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """pick-<안 id> = 고름, qty-<안 id>-<박스 품목 id> = 수량, together = 한 차로 납품."""
    q = _work(db, quote_id, auth)
    qs.confirm(db, q, _picks(q, data), together=bool(data.get("together")))
    return flash_redirect(f"/sales/quotes/{q.id}", "quote_confirmed")


# ---------------------------------------------------------------- 발주서 전환 (3a, 14.13)


def _convert_picks(q: Quote, data: Mapping[str, Any]) -> dict[int, int | None]:
    """dl-<안 id> = 칼선 안 id."""
    out: dict[int, int | None] = {}
    for o in q.options:
        if o.chosen and f"dl-{o.id}" in data:
            out[o.id] = to_int(data.get(f"dl-{o.id}"), "칼선 안")
    return out


def _convert_page(
    request: Request, db: Session, q: Quote, data: Mapping[str, Any], status_code: int = 200
) -> Response:
    plans = oc.plan(db, q, _convert_picks(q, data))
    return render(
        templates,
        request,
        "sales/quotes/convert.html",
        {
            "page_title": f"{q.code} 발주서 전환",
            "q": q,
            "plans": plans,
            "data": data,
            "total": sum((p.amount for p in plans), Decimal(0)),
        },
        status_code=status_code,
    )


@router.get("/{quote_id}/convert")
def convert_form(
    request: Request, quote_id: int, db: DB, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """전환 화면: 안마다 칼선 안 · 박스마다 제품 코드 · 판(있던 판/새 판) 미리 보기 + 납기."""
    require_perm(auth, perm.ORDER_EDIT)
    return _convert_page(request, db, _work(db, quote_id, auth), request.query_params)


@router.post("/{quote_id}/convert")
def convert(
    request: Request,
    quote_id: int,
    db: DB,
    data: dict[str, Any] = Depends(form_dict),
    auth: AuthInfo = Depends(current_auth),
) -> Response:
    """due_date · note, dl-<안 id> = 칼선 안, code-<견적품 id> = 코드 고르기."""
    require_perm(auth, perm.ORDER_EDIT)
    q = _work(db, quote_id, auth)
    raw = str(data.get("due_date") or "").strip()
    try:
        due = date.fromisoformat(raw) if raw else None
    except ValueError as e:
        raise BusinessError(f"납기 날짜를 알 수 없어요: {raw}") from e
    codes = {
        int(k[5:]): str(v) for k, v in data.items() if k.startswith("code-") and k[5:].isdigit()
    }
    o = oc.order_from_quote(
        db,
        q,
        due_date=due,
        note=str(data.get("note") or "").strip() or None,
        picks=_convert_picks(q, data),
        codes=codes,
    )
    return flash_redirect(f"/sales/orders/{o.id}", "order_converted")
