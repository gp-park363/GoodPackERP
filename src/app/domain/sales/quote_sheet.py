"""견적 박스·견적 안 (12/29 흐름 개편 2단계, 개발 현황 14.3.1·14.3.3·14.7.1).

- 견적 등록: 업체 + 박스들. 박스 = 견적품(임시 코드, 판 없음). 박스 정보는 품목에
  (제품명·장×폭×고·박스 유형·특이사항 = 비고, 원지·원단 고르기는 견적 박스에).
  「칼선 의뢰 함께」면 등록하며 의뢰한다.
- 견적 안: 원지/원단 × 인쇄·코팅·후가공 × 박스 구성. 판배열과 상관없이 영업이 계산한다.
  [안 더하기] = 지금 안 복사. 공정은 안마다 목록: 처음 값은 사양(원지·원단 조합·인쇄)으로 채우고
  영업이 더하고 뺀다. 시트 공정(item 없음)은 박스들이 배부 비율로 나누고, 박스 공정은 그 박스만.
- 계산: 안 박스 × 수량 구간마다 calc.quote (지금 견적 계산과 같은 식).
- 확정: 고른 안들이 견적 박스를 빠짐없이 한 번씩 덮고, 박스마다 수량을 정한다.
  그 수량의 단가(조정 단가 우선, 구간에 없으면 그 수량으로 계산)가 확정 단가 → 발주서 단가 (3a).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.calc import layout as layout_calc
from app.calc import loss as loss_calc
from app.calc import quote as quote_calc
from app.calc import routing as routing_calc
from app.core import audit, clock, setting
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata.models import CodeValue, Item, Process, ProcessDetail
from app.domain.sales import service as svc
from app.domain.sales.models import (
    DesignFile,
    PrepFee,
    Quote,
    QuoteBox,
    QuoteOption,
    QuoteOptionBox,
    QuoteOptionProcess,
    QuoteOptionTier,
)

BOX_TYPE = "box_type"
# 박스 칸 (품목에 저장). note = 특이사항
BOX_FIELDS = ("name", "length", "width", "height", "box_type", "note")
# 원지·원단 고르기 (견적 박스에 저장, 12/30): 칸 → 품목 분류
PAPER_FIELDS = {"paper_item_id": "P", "board_item_id": "S"}
PAPER_LABEL = {"paper_item_id": "원지", "board_item_id": "원단"}
# 안 칸 (복사·다른 칸 표시에 쓴다)
OPTION_FIELDS = (
    "production_type",
    "sabari",
    "sheet_item_id",
    "sheet_price",
    "liner_item_id",
    "liner_price",
    "sheet_length",
    "sheet_width",
    "liner_length",
    "liner_width",
    "print_method",
    "front_colors",
    "front_spot",
    "back_colors",
    "back_spot",
    "plate_price",
    "freight",
    "note",
)
PRINTED = md_rules.PRINTED


# ================================================================ 박스 유형 (코드표)


def box_types(db: Session) -> dict[str, str]:
    """고를 수 있는 박스 유형 (코드표 「박스 유형」, 사용 중, 순서대로)."""
    rows = db.scalars(
        select(CodeValue)
        .where(CodeValue.type == BOX_TYPE, CodeValue.is_active.is_(True))
        .order_by(CodeValue.sort_order, CodeValue.code)
    )
    return {c.code: c.name for c in rows}


def box_type_name(db: Session, code: str | None) -> str:
    if not code:
        return ""
    cv = db.get(CodeValue, (BOX_TYPE, code))
    return cv.name if cv else code


# ================================================================ 견적 등록 · 박스


def _editable(q: Quote) -> None:
    if q.status != "draft":
        raise BusinessError(
            "작성 상태 견적만 고칠 수 있어요.", "'다시 작성'으로 되돌린 뒤 고쳐 주세요."
        )


def _clean_box(db: Session, values: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: values[k] for k in BOX_FIELDS if k in values}
    for k in ("name", "box_type", "note"):
        if k in out:
            out[k] = str(out[k] or "").strip() or None
    if "name" in out and not out["name"]:
        raise BusinessError("박스 제품명을 넣어 주세요.")
    if out.get("box_type") and out["box_type"] not in box_types(db):
        raise BusinessError(f"박스 유형 코드표에 없는 값이에요: {out['box_type']}")
    for k in ("length", "width", "height"):
        v = out.get(k)
        if v in ("", None):
            out[k] = None
            continue
        try:
            d = Decimal(str(v))
        except ArithmeticError as e:
            raise BusinessError(f"규격은 숫자로 넣어 주세요: {v}") from e
        if d <= 0:
            raise BusinessError("규격(장·폭·고)은 0보다 커야 해요.")
        out[k] = d
    return out


def _clean_papers(db: Session, values: Mapping[str, Any]) -> dict[str, int | None]:
    """원지·원단 고르기: 품목 id 또는 코드 → id (원지는 분류 P, 원단은 S)."""
    out: dict[str, int | None] = {}
    for k, cat in PAPER_FIELDS.items():
        if k not in values:
            continue
        v = values[k]
        if v in ("", None):
            out[k] = None
            continue
        it = (
            db.get(Item, v)
            if isinstance(v, int)
            else db.scalar(select(Item).where(Item.code == str(v).split()[0].strip()))
        )
        if it is None or it.category != cat:
            raise BusinessError(f"{PAPER_LABEL[k]} 목록에 없는 값이에요: {v}")
        out[k] = it.id
    return out


def add_box(db: Session, q: Quote, values: Mapping[str, Any]) -> QuoteBox:
    """견적 박스 하나: 견적품(임시 코드 견적번호-n, 판 없음)을 만들고 견적에 붙인다."""
    _editable(q)
    vals = _clean_box(db, values)
    papers = _clean_papers(db, values)
    if not vals.get("name"):
        raise BusinessError("박스 제품명을 넣어 주세요.")
    item = md.create_item(
        db,
        "F",
        {**vals, "customer_id": q.customer_id, "procurement": "make"},
        allow_duplicate=True,
        quote_code=q.code,
        quote_id=q.id,
        with_plate=False,
    )
    box = QuoteBox(seq=max((b.seq for b in q.boxes), default=0) + 10, item_id=item.id, **papers)
    q.boxes.append(box)
    db.flush()
    audit.record(db, "add_box", "quote", q.id, summary=f"{q.code} 박스 {item.code} {item.name}")
    return box


def update_box(db: Session, q: Quote, box: QuoteBox, values: Mapping[str, Any]) -> None:
    _editable(q)
    vals = _clean_box(db, values)
    for k, v in _clean_papers(db, values).items():
        setattr(box, k, v)
    item = box.item
    for k, v in vals.items():
        setattr(item, k, v)
    db.flush()
    md.refresh_completeness(db, item)
    for opt in q.options:
        if any(ob.item_id == item.id for ob in opt.boxes):
            recalc_option(db, q, opt)
    audit.record(db, "update_box", "quote", q.id, summary=f"{q.code} 박스 {item.code}")


def remove_box(db: Session, q: Quote, box: QuoteBox) -> None:
    """견적 박스 빼기: 안이나 칼선에 쓰인 박스는 거기서 먼저 뺀다. 견적품은 사용 안 함."""
    _editable(q)
    used = [o.name for o in q.options if any(ob.item_id == box.item_id for ob in o.boxes)]
    if used:
        raise BusinessError(
            f"{box.item.name}은(는) 안({', '.join(used)})에 있어요.", "안에서 먼저 빼 주세요."
        )
    from app.domain.masterdata import dielines

    ds = dielines.of_quote(db, q.id)
    if ds is not None and any(b.item_id == box.item_id for b in ds.boxes):
        raise BusinessError(f"{box.item.name}은(는) 칼선 {ds.code}의 박스예요.")
    box.item.is_active = False
    q.boxes.remove(box)
    db.flush()
    audit.record(db, "remove_box", "quote", q.id, summary=f"{q.code} 박스 {box.item.code}")


def box_filled(row: Mapping[str, Any]) -> bool:
    """박스 줄에 넣은 값이 있는지 (빈 줄은 넘긴다)."""
    return any(str(row.get(k) or "").strip() for k in (*BOX_FIELDS, *PAPER_FIELDS))


def register_quote(
    db: Session,
    values: Mapping[str, Any],
    boxes: Sequence[Mapping[str, Any]],
    *,
    dieline: Mapping[str, Any] | None = None,
) -> Quote:
    """견적 등록 (14.3.1): 업체 + 박스들. dieline을 주면 「칼선 의뢰 함께」(박스 모두)."""
    rows = [b for b in boxes if box_filled(b)]
    if not rows:
        raise BusinessError("박스를 하나 이상 넣어 주세요.")
    q = svc.create_quote(db, dict(values))
    for b in rows:
        add_box(db, q, b)
    if dieline is not None:
        request_dieline(db, q, [b.item_id for b in q.boxes], dieline)
    return q


def request_dieline(
    db: Session, q: Quote, item_ids: Iterable[int], values: Mapping[str, Any] | None = None
) -> Any:
    """칼선 의뢰 (영업): 고른 견적 박스로. 견적 하나 = 칼선 하나."""
    from app.domain.sales import request as req_svc

    ids = set(item_ids)
    items = [b.item for b in q.boxes if b.item_id in ids]
    return req_svc.create_dieline_request_for(db, q, items, dict(values or {}))


# ================================================================ 견적 안


def _option(q: Quote, option_id: int) -> QuoteOption:
    opt = next((o for o in q.options if o.id == option_id), None)
    if opt is None:
        raise NotFoundError("견적 안을 찾을 수 없어요.")
    return opt


def add_option(db: Session, q: Quote, *, copy_from: QuoteOption | None = None) -> QuoteOption:
    """[안 더하기]: copy_from을 주면 그 안을 복사한다(다른 것만 바꾸게). 아니면 박스 모두 1조."""
    _editable(q)
    if not q.boxes:
        raise BusinessError("견적 박스를 먼저 넣어 주세요.")
    seq = max((o.seq for o in q.options), default=0) + 1
    opt = QuoteOption(name=f"안 {seq}", seq=seq)
    if copy_from is not None:
        for k in OPTION_FIELDS:
            setattr(opt, k, getattr(copy_from, k))
        for ob in copy_from.boxes:
            nb = QuoteOptionBox(
                seq=ob.seq,
                item_id=ob.item_id,
                up=ob.up,
                allocation_ratio=ob.allocation_ratio,
                component_unit_cost=ob.component_unit_cost,
                prep_cost=ob.prep_cost,
                prep_billing=ob.prep_billing,
            )
            nb.prep_fees = [PrepFee(kind=f.kind, amount=f.amount, seq=f.seq) for f in ob.prep_fees]
            opt.boxes.append(nb)
        for p in copy_from.processes:
            opt.processes.append(
                QuoteOptionProcess(
                    seq=p.seq,
                    process_code=p.process_code,
                    process_detail_id=p.process_detail_id,
                    item_id=p.item_id,
                    is_outsourced=p.is_outsourced,
                    partner_id=p.partner_id,
                    loss_rate=p.loss_rate,
                    unit_price=p.unit_price,
                )
            )
    else:
        _papers_from_boxes(db, q, opt)
        opt.freight = setting.get(db, setting.QUOTE_FREIGHT)
        opt.plate_price = svc.plate_unit_price(db, opt)
        billing = "separate"  # 견적 시트의 준비비는 별도 청구 (12/30)
        for b in q.boxes:
            opt.boxes.append(
                QuoteOptionBox(
                    seq=b.seq,
                    item_id=b.item_id,
                    up=1,
                    prep_billing=billing,
                    component_unit_cost=svc.component_unit_cost(db, b.item),
                )
            )
    q.options.append(opt)
    db.flush()
    recalc_option(db, q, opt)
    audit.record(
        db,
        "add_option",
        "quote",
        q.id,
        summary=f"{q.code} {opt.name}" + (f" ← {copy_from.name}" if copy_from else ""),
    )
    return opt


def _papers_from_boxes(db: Session, q: Quote, opt: QuoteOption) -> None:
    """새 안의 처음 원지/원단 (12/30): 첫 박스에서 고른 원지·원단. 둘 다면 원지 + 합지 원단,
    원지·원단 조합도 그대로 (원지만·원단만·원지+원단). 공정은 인쇄를 넣고 저장할 때 채운다."""
    b = next((b for b in q.boxes if b.paper_item_id or b.board_item_id), None)
    if b is None:
        return
    if b.paper_item_id and b.board_item_id:
        opt.production_type = "paper_board"
    else:
        opt.production_type = "paper" if b.paper_item_id else "board"
    sheet, liner = (b.paper_item, b.board_item) if b.paper_item_id else (b.board_item, None)
    # 단가는 시트 규격을 넣고 저장할 때 채운다 (update_option)
    if sheet is not None:
        opt.sheet_item_id = sheet.id
    if liner is not None:
        opt.liner_item_id = liner.id


def update_option(
    db: Session,
    q: Quote,
    opt: QuoteOption,
    values: Mapping[str, Any],
    *,
    boxes: Sequence[tuple[int, int]] | None = None,
    processes: Sequence[Mapping[str, Any]] | None = None,
) -> QuoteOption:
    """안 저장 ([저장] 한 번): 칸 · 박스 구성(박스·조) · 공정 목록. 원지/원단을 바꾸고 단가를
    넣지 않으면 그 자재의 기준 단가로 채운다. 공정이 비었고 원지·원단 조합이 있으면 사양으로."""
    _editable(q)
    keys = ("sheet_item_id", "liner_item_id", "sheet_price", "liner_price")
    before = {k: getattr(opt, k) for k in (*keys, "plate_price")}
    press = md.press_of(db, opt)
    for k, v in values.items():
        if k == "name":
            name = str(v or "").strip()
            if not name:
                raise BusinessError("안 이름을 넣어 주세요.")
            opt.name = name
        elif k in OPTION_FIELDS:
            setattr(opt, k, v)
    _check_option(db, opt)
    # 자재·판형이 바뀌고 단가는 그대로면 (화면은 단가 칸도 늘 보낸다) 기준 단가로 다시 채운다
    # 단가가 비었으면(박스에서 원지만 받아 시트 규격이 없던 새 안, 12/30) 저장할 때 채운다
    if (
        opt.sheet_item_id != before["sheet_item_id"] or not before["sheet_price"]
    ) and opt.sheet_price == before["sheet_price"]:
        sheet = db.get(Item, opt.sheet_item_id) if opt.sheet_item_id else None
        opt.sheet_price = svc.sheet_unit_price(db, sheet, opt.size)
    if (
        opt.liner_item_id != before["liner_item_id"] or not before["liner_price"]
    ) and opt.liner_price == before["liner_price"]:
        liner = db.get(Item, opt.liner_item_id) if opt.liner_item_id else None
        opt.liner_price = svc.sheet_unit_price(db, liner, opt.liner_size)
    if md.press_of(db, opt) != press and opt.plate_price == before["plate_price"]:
        opt.plate_price = svc.plate_unit_price(db, opt)
    if boxes is not None:
        _set_boxes(db, q, opt, boxes)
    if processes is not None:
        _set_processes(db, opt, processes)
    elif not opt.processes and opt.production_type:
        _set_processes(db, opt, suggest_processes(db, opt))
    db.flush()
    recalc_option(db, q, opt)
    audit.record(db, "update_option", "quote", q.id, summary=f"{q.code} {opt.name}")
    return opt


def _check_option(db: Session, opt: QuoteOption) -> None:
    if opt.print_method is not None and opt.print_method not in md_rules.PRINT_METHOD:
        raise BusinessError("인쇄 방식은 오프셋·UV·플렉소·무지 중 하나예요.")
    for k in ("front_colors", "front_spot", "back_colors", "back_spot"):
        v = getattr(opt, k)
        if v is not None and v < 0:
            raise BusinessError("도수는 0 이상이어야 해요.")
    for k in ("sheet_price", "liner_price", "plate_price"):
        if (getattr(opt, k) or 0) < 0:
            raise BusinessError("단가는 0 이상이어야 해요.")
    if (opt.freight or 0) < 0:
        raise BusinessError("운송비는 0 이상이어야 해요.")
    if (opt.sheet_length is None) != (opt.sheet_width is None):
        raise BusinessError("시트 규격은 장·폭을 함께 넣어 주세요.")
    if (opt.liner_length is None) != (opt.liner_width is None):
        raise BusinessError("합지 원단 규격은 장·폭을 함께 넣어 주세요.")


def _set_boxes(db: Session, q: Quote, opt: QuoteOption, rows: Sequence[tuple[int, int]]) -> None:
    """박스 구성: (견적 박스 품목, 조). 조가 0이면 이 안에서 뺀다. 남은 줄은 그대로 둔다."""
    quote_items = {b.item_id: b for b in q.boxes}
    want: dict[int, int] = {}
    for item_id, up in rows:
        if item_id not in quote_items:
            raise BusinessError("이 견적의 박스만 안에 넣을 수 있어요.")
        if up < 0:
            raise BusinessError("조는 0 이상이어야 해요.")
        if up:
            want[item_id] = up
    if not want:
        raise BusinessError("안에 박스를 하나 이상 넣어 주세요.")
    keep = {ob.item_id: ob for ob in opt.boxes}
    billing = setting.get(db, setting.PREP_COST_BILLING)
    new: list[QuoteOptionBox] = []
    for item_id, up in want.items():
        ob = keep.get(item_id) or QuoteOptionBox(
            item_id=item_id,
            prep_billing=billing,
            component_unit_cost=svc.component_unit_cost(db, quote_items[item_id].item),
        )
        ob.seq, ob.up = quote_items[item_id].seq, up
        new.append(ob)
    opt.boxes[:] = sorted(new, key=lambda ob: ob.seq)
    # 빠진 박스의 공정은 지운다
    opt.processes[:] = [p for p in opt.processes if p.item_id is None or p.item_id in want]
    db.flush()


def _set_processes(db: Session, opt: QuoteOption, rows: Sequence[Mapping[str, Any]]) -> None:
    """공정 목록 바꾸기: {process_code, process_detail_id?, item_id?, is_outsourced?,
    partner_id?, loss_rate?, unit_price?}. item_id = 박스 공정(그 안의 박스), 비우면 시트 공정."""
    box_items = {ob.item_id for ob in opt.boxes}
    out: list[QuoteOptionProcess] = []
    for i, r in enumerate(rows, start=1):
        code = str(r.get("process_code") or "").strip().upper()
        if not code:
            continue
        if db.get(Process, code) is None:
            raise BusinessError(f"없는 공정이에요: {code}")
        detail_id = r.get("process_detail_id") or None
        if code == md_rules.PLATE_PROCESS:
            detail_id = None  # 판형은 저절로 (12/31)
        if detail_id is not None:
            d = db.get(ProcessDetail, int(detail_id))
            if d is None or d.process_code != code:
                raise BusinessError(f"{code}의 세부 공정이 아니에요.")
        item_id = r.get("item_id") or None
        if item_id is not None and int(item_id) not in box_items:
            raise BusinessError("공정 대상은 이 안의 박스만 고를 수 있어요.")
        lr = r.get("loss_rate")
        up = r.get("unit_price")
        if up not in (None, "") and Decimal(str(up)) < 0:
            raise BusinessError("공정 단가는 0 이상이어야 해요.")
        out.append(
            QuoteOptionProcess(
                seq=i * 10,
                process_code=code,
                process_detail_id=int(detail_id) if detail_id else None,
                item_id=int(item_id) if item_id else None,
                is_outsourced=bool(r.get("is_outsourced")),
                partner_id=r.get("partner_id") or None,
                loss_rate=Decimal(str(lr)) if lr not in (None, "") else None,
                unit_price=Decimal(str(up)) if up not in (None, "") else None,
            )
        )
    opt.processes[:] = out
    db.flush()


def suggest_processes(db: Session, opt: QuoteOption) -> list[dict[str, Any]]:
    """사양으로 공정 처음 값: 표준 공정 순서(원지·원단 조합·싸바리) + 인쇄 방식.
    분할 뒤 공정(접착·조립 …)은 박스마다 한 줄씩. 코팅·후가공은 영업이 더한다."""
    tpl = md.template_for(db, opt.production_type, opt.sabari)
    if tpl is None:
        return []
    after_split = set(db.scalars(select(Process.code).where(Process.after_split.is_(True))))
    steps = routing_calc.suggest(
        md.parse_steps(tpl.steps),
        routing_calc.parse_outsourced(tpl.outsourced_steps),
        print_method=opt.print_method,
        coatings=(),
        finishes=(),
        assembly=False,
        component=False,
        after_split=after_split,
    )
    details = {(d.process_code, d.code): d.id for d in db.scalars(select(ProcessDetail))}
    out: list[dict[str, Any]] = []
    for st in steps:
        detail_id = details.get((st.process_code, st.detail)) if st.detail else None
        if detail_id is None:
            detail_id = md.default_detail_id(db, st.process_code, opt.print_method)
        row = {
            "process_code": st.process_code,
            "process_detail_id": detail_id,
            "is_outsourced": st.outsourced,
        }
        if st.process_code in after_split:
            out.extend({**row, "item_id": ob.item_id} for ob in opt.boxes)
        else:
            out.append(row)
    return out


def reset_processes(db: Session, q: Quote, opt: QuoteOption) -> None:
    """[사양으로 다시 채우기]: 지금 공정을 지우고 사양으로 다시."""
    _editable(q)
    if not opt.production_type:
        raise BusinessError("원지·원단 조합을 먼저 골라 주세요.")
    _set_processes(db, opt, suggest_processes(db, opt))
    recalc_option(db, q, opt)


def set_excluded(db: Session, q: Quote, opt: QuoteOption, excluded: bool) -> None:
    """「제안 안 함」: 견적서·확정에서 뺀다 (지우지 않음)."""
    _editable(q)
    opt.excluded = excluded
    db.flush()
    audit.record(
        db,
        "exclude_option" if excluded else "include_option",
        "quote",
        q.id,
        summary=f"{q.code} {opt.name}",
    )


def delete_option(db: Session, q: Quote, opt: QuoteOption) -> None:
    _editable(q)
    q.options.remove(opt)
    db.flush()
    audit.record(db, "delete_option", "quote", q.id, summary=f"{q.code} {opt.name}")


def set_box_prep(
    db: Session,
    q: Quote,
    ob: QuoteOptionBox,
    fees: Mapping[str, Decimal],
    billing: str | None = None,
) -> None:
    """안 박스 준비비: 항목(코드표 「준비비 항목」)마다 금액. 0원 항목은 뺀다."""
    _editable(q)
    from app.domain.sales import prep

    known = prep.labels(db)
    rows = []
    for i, (kind, amount) in enumerate(fees.items()):
        if kind not in known:
            raise BusinessError(f"없는 준비비 항목이에요: {kind}")
        if amount < 0:
            raise BusinessError("준비비는 0 이상이어야 해요.")
        if amount:
            rows.append(PrepFee(kind=kind, amount=amount, seq=i))
    ob.prep_fees[:] = rows
    ob.prep_cost = sum((f.amount for f in rows), Decimal(0))
    if billing is not None:
        if billing not in ("separate", "included", "free"):
            raise BusinessError("청구 방식은 별도 청구·단가 포함·무상 중 하나예요.")
        ob.prep_billing = billing
    db.flush()
    opt = next(o for o in q.options if ob in o.boxes)
    recalc_option(db, q, opt)


# ================================================================ 계산


@dataclass
class OptionCost:
    sheet: list[quote_calc.ProcessCost]  # 시트 공정 (박스들이 배부 비율로 나눔)
    by_box: dict[int, list[quote_calc.ProcessCost]]  # 박스 공정
    yield_: Decimal
    missing_rates: list[str]


def option_cost(db: Session, opt: QuoteOption) -> OptionCost:
    """공정 목록 → 공정단가표 (svc._rate와 같은 규칙). 판(OP00)은 판비로 따로."""
    sheet: list[quote_calc.ProcessCost] = []
    by_box: dict[int, list[quote_calc.ProcessCost]] = {}
    losses: list[Decimal] = []
    missing: list[str] = []
    for p in opt.processes:
        rate = svc._rate(db, p)  # type: ignore[arg-type]
        label = f"{p.process_code} {p.process.name}" + (f" {p.detail.name}" if p.detail else "")
        if p.item_id is None and p.process.uses_sheet and not p.process.after_split:
            lr = p.loss_rate if p.loss_rate is not None else (rate.std_loss_rate if rate else None)
            if lr:
                losses.append(lr)
        if p.process_code == "OP00":
            continue
        if rate is None and p.unit_price is None:
            missing.append(label)
            continue
        # 영업이 공정 단가를 넣었으면 그 단가 (12/30), 기본료·최저 금액·원료비는 공정단가표
        cost = quote_calc.ProcessCost(
            label,
            rate.base_fee if rate else Decimal(0),
            p.unit_price if p.unit_price is not None else rate.unit_price,  # type: ignore[union-attr]
            rate.min_charge if rate else Decimal(0),
            quote_calc.UNIT_BASIS.get(rate.unit_code, "ea") if rate else "ea",
            pre_split=p.item_id is None and not p.process.after_split,
            material_price=(rate.material_price or Decimal(0)) if rate else Decimal(0),
            material_basis=svc._material_basis(rate) if rate else None,
        )
        if p.item_id is None:
            sheet.append(cost)
        else:
            by_box.setdefault(p.item_id, []).append(cost)
    decimals = setting.get(db, setting.YIELD_DECIMALS)
    return OptionCost(sheet, by_box, loss_calc.cumulative_yield(losses, decimals), missing)


def process_rates(db: Session, opt: QuoteOption) -> dict[int, tuple[Decimal | None, str]]:
    """공정 칸에 보이는 공정단가표 단가와 과금 단위 (공정 줄 id → (단가, 단위 이름))."""
    from app.core.units import Unit

    units = {u.code: u.name for u in db.scalars(select(Unit))}
    out: dict[int, tuple[Decimal | None, str]] = {}
    for p in opt.processes:
        rate = svc._rate(db, p)  # type: ignore[arg-type]
        out[p.id] = (rate.unit_price, units.get(rate.unit_code, "")) if rate else (None, "")
    return out


def colors(opt: QuoteOption) -> int:
    if opt.print_method not in PRINTED:
        return 0
    return sum(x or 0 for x in (opt.front_colors, opt.front_spot, opt.back_colors, opt.back_spot))


def plates(opt: QuoteOption) -> int:
    return svc.plate_count(opt)  # type: ignore[arg-type]


def _ratios(db: Session, opt: QuoteOption) -> None:
    """배부 비율 = 조 수 비율 (calc.layout, 판 구성과 같은 규칙)."""
    if not opt.boxes:
        return
    if len(opt.boxes) == 1:
        opt.boxes[0].allocation_ratio = Decimal(1)
        return
    result = layout_calc.analyze(
        opt.sheet_length or 1,
        opt.sheet_width or 1,
        [layout_calc.LayoutLine(str(ob.item_id), ob.up) for ob in opt.boxes],
    )
    for ob, r in zip(opt.boxes, result.lines, strict=True):
        ob.allocation_ratio = r.allocation_ratio


def tier_qtys(db: Session, q: Quote) -> list[int]:
    return quote_calc.parse_tiers(svc.quote_tiers(db, q))


def box_input(
    db: Session, q: Quote, opt: QuoteOption, ob: QuoteOptionBox, qty: int, cost: OptionCost
) -> quote_calc.QuoteInput:
    return quote_calc.QuoteInput(
        colors=colors(opt),
        sheet_area=svc.sheet_area_m2(opt.size),
        qty=qty,
        up=ob.up,
        yield_=cost.yield_,
        spare_sheets=0,  # 여분 시트는 견적에서 빼고 생산에서 (12/30)
        sheet_price=opt.sheet_price,
        liner_price=opt.liner_price,
        allocation_ratio=ob.allocation_ratio,
        plates=plates(opt),
        plate_price=opt.plate_price,
        processes=[*cost.sheet, *cost.by_box.get(ob.item_id, [])],
        component_unit_cost=ob.component_unit_cost,
        prep_cost_included=ob.prep_cost if ob.prep_billing == "included" else Decimal(0),
        freight=(opt.freight or Decimal(0)) * ob.allocation_ratio,
        margin_rate=q.margin_rate,
    )


def recalc_option(db: Session, q: Quote, opt: QuoteOption) -> None:
    """배부 비율과 박스 × 수량 구간 계산. 조정 단가는 같은 수량이면 남긴다."""
    _ratios(db, opt)
    cost = option_cost(db, opt)
    qtys = tier_qtys(db, q)
    for ob in opt.boxes:
        keep = {t.qty: t for t in ob.tiers}
        tiers = []
        for n in qtys:
            t = keep.get(n) or QuoteOptionTier(qty=n)
            r = quote_calc.estimate(box_input(db, q, opt, ob, n, cost))
            t.sheets, t.material_cost, t.plate_cost = r.sheets, r.material, r.plate
            t.process_cost, t.raw_material_cost = r.process, r.raw_material
            t.component_cost, t.prep_cost, t.total_cost = r.component, r.prep, r.cost
            t.freight_cost = r.freight
            t.unit_cost, t.unit_price = r.unit_cost, r.unit_price
            t.amount = tier_price(t) * n
            tiers.append(t)
        ob.tiers[:] = tiers
    db.flush()


def recalc_quote(db: Session, q: Quote) -> None:
    """마진율·수량 구간이 바뀌면 안 모두 다시."""
    for opt in q.options:
        recalc_option(db, q, opt)


def tier_price(t: QuoteOptionTier) -> Decimal:
    return t.price_override if t.price_override is not None else t.unit_price


def set_tier_price(db: Session, q: Quote, t: QuoteOptionTier, price: Decimal | None) -> None:
    """영업이 단가를 조정한다 (비우면 계산 단가로)."""
    _editable(q)
    if price is not None and price < 0:
        raise BusinessError("단가는 0 이상이어야 해요.")
    t.price_override = price
    t.amount = tier_price(t) * t.qty
    db.flush()


def box_detail(
    db: Session, q: Quote, opt: QuoteOption, ob: QuoteOptionBox, qty: int
) -> quote_calc.QuoteResult:
    """계산 근거 (공정별 금액까지)."""
    return quote_calc.estimate(box_input(db, q, opt, ob, qty, option_cost(db, opt)))


def option_warnings(db: Session, opt: QuoteOption) -> list[str]:
    out = []
    if not opt.sheet_item_id:
        out.append("원지/원단을 골라 주세요.")
    if opt.sheet_length is None:
        out.append("시트 규격을 넣어 주세요.")
    if not opt.processes:
        out.append("공정이 없어요.")
    missing = option_cost(db, opt).missing_rates
    if missing:
        out.append("공정단가가 없는 공정: " + ", ".join(missing))
    return out


def differs(base: QuoteOption, opt: QuoteOption) -> set[str]:
    """첫 안과 다른 칸 (화면에 표시). 박스 구성·공정은 'boxes'·'processes'."""
    out = {k for k in OPTION_FIELDS if getattr(base, k) != getattr(opt, k)}
    if [(b.item_id, b.up) for b in base.boxes] != [(b.item_id, b.up) for b in opt.boxes]:
        out.add("boxes")

    def procs(o: QuoteOption) -> list[tuple[Any, ...]]:
        return [(p.process_code, p.process_detail_id, p.item_id, p.unit_price) for p in o.processes]

    if procs(base) != procs(opt):
        out.add("processes")
    return out


# ================================================================ 확정


def confirm(db: Session, q: Quote, picks: Mapping[int, Mapping[int, int]]) -> None:
    """견적 확정 (14.3.3): picks = {안 id: {박스 품목 id: 수량}}. 고른 안들이 견적 박스를
    빠짐없이 한 번씩 덮어야 한다. 박스마다 그 수량의 단가가 확정 단가."""
    if q.status not in ("draft", "sent"):
        raise BusinessError("작성·제출 상태 견적만 확정할 수 있어요.")
    if not picks:
        raise BusinessError("확정할 안을 골라 주세요.")
    chosen = [_option(q, oid) for oid in picks]
    if any(o.excluded for o in chosen):
        raise BusinessError("「제안 안 함」 안은 확정할 수 없어요.")
    covered: dict[int, str] = {}
    for opt in chosen:
        for ob in opt.boxes:
            if ob.item_id in covered:
                raise BusinessError(
                    f"{ob.item.name}이(가) 두 안({covered[ob.item_id]}, {opt.name})에 있어요.",
                    "박스마다 안 하나만 골라 주세요.",
                )
            covered[ob.item_id] = opt.name
    left = [b.item.name for b in q.boxes if b.item_id not in covered]
    if left:
        raise BusinessError(f"안에 없는 박스가 있어요: {', '.join(left)}")
    for opt in q.options:
        opt.chosen = opt in chosen
        for ob in opt.boxes:
            ob.confirmed_qty = ob.confirmed_price = None
    for opt in chosen:
        _check_sheets(opt, picks[opt.id])
        cost = option_cost(db, opt)
        for ob in opt.boxes:
            qty = int(picks[opt.id].get(ob.item_id) or 0)
            ob.confirmed_qty, ob.confirmed_price = qty, price_at(db, q, opt, ob, qty, cost)
    q.status = "confirmed"
    db.flush()
    v = svc.save_quote_version(db, q)
    audit.record(
        db,
        "confirm",
        "quote",
        q.id,
        summary=f"{q.code} {v.ver_no}차 확정 ({', '.join(o.name for o in chosen)})",
    )


def price_at(
    db: Session,
    q: Quote,
    opt: QuoteOption,
    ob: QuoteOptionBox,
    qty: int,
    cost: OptionCost | None = None,
) -> Decimal:
    """그 수량의 단가: 수량 구간에 있으면 그 단가(조정 단가 먼저), 없으면 그 수량으로 계산."""
    tier = next((t for t in ob.tiers if t.qty == qty), None)
    if tier is not None:
        return tier_price(tier)
    cost = cost or option_cost(db, opt)
    return quote_calc.estimate(box_input(db, q, opt, ob, qty, cost)).unit_price


def sheets_for(qty: int, up: int) -> int:
    """박스 수량에 드는 시트 수 = 수량 ÷ 조 (올림)."""
    return -(-qty // up) if up > 0 else 0


def _check_sheets(opt: QuoteOption, qtys: Mapping[int, int]) -> None:
    """합판(박스 둘 이상)은 같은 시트에서 박스마다 조 수만큼 나온다 (12/30):
    박스마다 수량 ÷ 조(올림)가 같은 시트 수여야 한다. 확정 화면은 이 비율로 채운다."""
    for ob in opt.boxes:
        if int(qtys.get(ob.item_id) or 0) <= 0:
            raise BusinessError(f"{ob.item.name}의 수량을 넣어 주세요.")
    if len(opt.boxes) < 2:
        return
    sheets = {sheets_for(int(qtys[ob.item_id]), ob.up) for ob in opt.boxes}
    if len(sheets) > 1:
        n = max(sheets)
        want = " · ".join(f"{ob.item.name} {n * ob.up:,}개" for ob in opt.boxes)
        raise BusinessError(
            f"{opt.name}은(는) 합판이라 박스 수량이 조 수에 맞아야 해요.",
            f"시트 {n:,}매면 {want}",
        )


def unconfirm(q: Quote) -> None:
    """확정 풀기 (다시 작성): 고른 안·확정 수량·단가를 지운다."""
    for opt in q.options:
        opt.chosen = False
        for ob in opt.boxes:
            ob.confirmed_qty = ob.confirmed_price = None


def confirmed_boxes(q: Quote) -> list[tuple[QuoteOption, QuoteOptionBox]]:
    """확정 견적의 박스: (안, 안 박스), 견적 박스 순서."""
    out = [(o, ob) for o in q.options if o.chosen for ob in o.boxes]
    order = {b.item_id: b.seq for b in q.boxes}
    return sorted(out, key=lambda x: order.get(x[1].item_id, 0))


# ================================================================ 견적 파일 (일러스트·사진)


def add_file(db: Session, q: Quote, obj: Any, note: str | None = None) -> DesignFile:
    """견적 파일 올리기 (14.3.1: 일러스트는 칸이 아니라 파일 첨부). 상태와 상관없이 올린다."""
    f = DesignFile(kind="quote", quote_id=q.id, file_id=obj.id, note=(note or "").strip() or None)
    db.add(f)
    db.flush()
    audit.record(db, "file_add", "quote", q.id, summary=f"{q.code} 견적 파일 {obj.original_name}")
    return f


def files(db: Session, q: Quote, *, old: bool = False) -> list[DesignFile]:
    """견적 파일: 지금 파일 (old=True면 지난 파일까지), 최근 것부터."""
    stmt = select(DesignFile).where(DesignFile.kind == "quote", DesignFile.quote_id == q.id)
    if not old:
        stmt = stmt.where(DesignFile.replaced_at.is_(None))
    return list(db.scalars(stmt.order_by(DesignFile.id.desc())))


def get_file(db: Session, file_row_id: int) -> DesignFile:
    f = db.get(DesignFile, file_row_id)
    if f is None or f.kind != "quote":
        raise NotFoundError("견적 파일을 찾을 수 없어요.")
    return f


def retire_file(db: Session, f: DesignFile) -> None:
    """지우지 않고 지난 파일로."""
    f.replaced_at = clock.now()
    db.flush()
    audit.record(
        db, "file_retire", "quote", f.quote_id, summary=f"견적 파일 {f.file.original_name}"
    )
