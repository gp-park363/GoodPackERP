"""금형 발주 (12/17): 생산 확정 때 생긴 준비 작업을 부서별로 발주한다.

- 목형(PP03) = 목형실. 디자인 의뢰에서 먼저 발주한 목형은 Job에 이어지고(die.link_to_job),
  의뢰 없이 확정된 Job의 목형은 목형 발주 화면에서 발주한다.
- 박·형압판(PP04)·수지판(PP05) = 영업. 영업 › 박·수지판 발주 화면에서 발주·입고한다.
  입고하면 박·수지판 대장(MT·MP)에 등록된다.
  디자인부 인원은 추가 역할(design_plate)을 받으면 같은 일을 한다.

발주 금액 기본값 = 금형 단가표 (그 업체 단가 → 공통 단가): MAX(단가 × 기준 수량, 최소 금액).
기준 수량: 건당 1 / 시트 ㎡ / 시트 ㎡ × 도수. 발주자가 고칠 수 있다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify, numbering
from app.core.errors import BusinessError, NotFoundError
from app.domain.masterdata import rules as md_rules
from app.domain.masterdata import service as md
from app.domain.masterdata import tools
from app.domain.masterdata.models import Asset, Layout, Partner, ProcessDetail, ToolingRate
from app.domain.material import service as material
from app.domain.production.models import Job, PrepTask

SALES_TASKS = ("PP04", "PP05")  # 영업이 발주하는 금형
DIE = "PP03"


@dataclass
class Price:
    amount: Decimal
    unit_price: Decimal
    qty: Decimal
    source: str  # partner 그 업체 단가 / general 공통 단가 / none 없음
    rate: ToolingRate | None = None

    @property
    def label(self) -> str:
        if self.rate is None:
            return "단가 없음"
        basis = md_rules.TOOLING_BASIS.get(self.rate.basis, "")
        who = "업체 단가" if self.source == "partner" else "공통 단가"
        return f"{who} {self.unit_price:,.0f}원 × {basis} {self.qty:g}"


def _rates(db: Session, kind: str, on: date) -> list[ToolingRate]:
    return [
        r
        for r in db.scalars(
            select(ToolingRate)
            .where(ToolingRate.kind == kind, ToolingRate.is_active.is_(True))
            .order_by(ToolingRate.valid_from.desc().nulls_last(), ToolingRate.id.desc())
        )
        if r.valid_from is None or r.valid_from <= on
    ]


def colors_of(job: Job) -> int:
    """도수 (수지판 기준): 판의 앞+뒤 도수(별색 포함). 도수는 판 사양 (12/24)."""
    lay = job.layout
    n = sum(x or 0 for x in (lay.front_colors, lay.front_spot, lay.back_colors, lay.back_spot))
    return n or 1


def basis_qty(basis: str, lay: Layout | None, colors: int) -> Decimal:
    if basis == "fixed" or lay is None or not lay.sheet_length or not lay.sheet_width:
        return Decimal(1)
    area = (Decimal(lay.sheet_length) * Decimal(lay.sheet_width) / Decimal(1_000_000)).quantize(
        Decimal("0.0001")
    )
    return area * colors if basis == "area_color" else area


def default_price(
    db: Session,
    kind: str,
    partner_id: int | None,
    lay: Layout | None,
    colors: int = 1,
    on: date | None = None,
) -> Price:
    """금형 발주 금액 기본값: 그 업체 단가 → 공통 단가(협력사 비움) → 0."""
    rates = _rates(db, kind, on or clock.today())
    rate = next((r for r in rates if partner_id and r.partner_id == partner_id), None)
    source = "partner"
    if rate is None:
        rate = next((r for r in rates if r.partner_id is None), None)
        source = "general"
    if rate is None:
        return Price(Decimal(0), Decimal(0), Decimal(0), "none")
    qty = basis_qty(rate.basis, lay, colors)
    amount = max(rate.unit_price * qty, rate.min_charge).quantize(Decimal(1), ROUND_HALF_UP)
    return Price(amount, rate.unit_price, qty, source, rate)


def price_table(
    db: Session, kind: str, partners: list[Partner], lay: Layout | None, colors: int = 1
) -> dict[str, int]:
    """화면 기본값: 업체 코드 → 금액 ('' = 업체를 고르기 전, 공통 단가)."""
    out = {"": int(default_price(db, kind, None, lay, colors).amount)}
    for p in partners:
        out[p.code] = int(default_price(db, kind, p.id, lay, colors).amount)
    return out


def task_job(db: Session, task: PrepTask) -> Job | None:
    return db.get(Job, task.job_id) if task.job_id else None


def _check_order(db: Session, partner_id: int | None, cost: Decimal | None) -> Partner:
    partner = db.get(Partner, partner_id) if partner_id else None
    if partner is None:
        raise BusinessError("업체를 골라 주세요.")
    if cost is None or cost < 0:
        raise BusinessError("발주 금액을 넣어 주세요 (0 이상).")
    return partner


def order(
    db: Session,
    task: PrepTask,
    *,
    partner_id: int | None,
    cost: Decimal | None,
    due_date: date | None = None,
    note: str | None = None,
    deliver_partner_id: int | None = None,
    design_file_id: int | None = None,
) -> PrepTask:
    """박·형압판·수지판 발주 (영업). 열린 준비 작업만, 업체·금액은 꼭.
    납품처(deliver_partner_id)가 있으면 판 업체가 그 외주처로 바로 보낸다 (12/17).
    design_file_id: 디자인부가 올린 후가공 금형 파일을 발주에 연결 (12/25, 그 Job 제품의 파일만)."""
    from app.domain.production import service as prod  # 순환 참조 피하기
    from app.domain.sales import design_files as dfiles

    if task.task_code not in SALES_TASKS:
        raise BusinessError("영업이 발주하는 금형(박·형압판·수지판)이 아니에요.")
    if task.status != "open":
        raise BusinessError("발주 전 준비 작업만 발주할 수 있어요.")
    partner = _check_order(db, partner_id, cost)
    job = task_job(db, task)
    if task.task_code == prod.RESIN:
        prod.check_resin_duplicate(db, task, job)
    dest = db.get(Partner, deliver_partner_id) if deliver_partner_id else None
    if design_file_id is not None:
        allowed = {f.id for f in dfiles.tooling_choices(db, job_item_ids(job))}
        if design_file_id not in allowed:
            raise BusinessError("이 Job 제품의 후가공 금형 파일만 연결할 수 있어요.")
    task.design_file_id = design_file_id
    task.partner_id, task.cost, task.due_date = partner.id, cost, due_date
    task.deliver_partner_id = dest.id if dest else None
    task.ordered_at, task.status = clock.now(), "working"
    task.note = note or task.note
    if job is not None:
        material.refresh_job_dates(db, job)
    if dest is not None:
        label = md_rules.PLATE_ASSET_KIND[ASSET_OF_TASK[task.task_code]]
        notify.notify(
            db,
            "move.incoming",
            f"{label} 입고 예정 {task.code}",
            body=f"{partner.name}에서 바로 보내요"
            + (f" ({due_date:%m/%d} 예정)" if due_date else "")
            + ". 받으면 수령 확인해 주세요.",
            link="/",
            entity="prep_task",
            entity_id=task.id,
            partner_ids=[dest.id],
        )
    audit.record(
        db,
        "order",
        "prep_task",
        task.id,
        summary=f"{task.code} {partner.name} {cost:,.0f}원"
        + (f" → 납품 {dest.name}" if dest else ""),
    )
    return task


def default_deliver(db: Session, task: PrepTask) -> int | None:
    """납품처 기본값: 그 판을 쓰는 공정(수지판 = 인쇄, 박·형압판 = 후가공)이 외주면 그 외주처."""
    from app.domain.production import planning  # 순환 참조 피하기

    job = task_job(db, task)
    if job is None:
        return None
    wo = next(
        (
            w
            for w in job.work_orders
            if planning.PREP_OF_PROCESS.get(w.process_code) == task.task_code
            and w.status != "cancelled"
        ),
        None,
    )
    return wo.partner_id if wo is not None and wo.is_outsourced else None


def deliveries(db: Session, partner_id: int) -> list[PrepTask]:
    """외주처가 수령 확인할 박·수지판 (판 업체가 그 외주처로 바로 보낸 발주)."""
    return list(
        db.scalars(
            select(PrepTask)
            .where(
                PrepTask.task_code.in_(SALES_TASKS),
                PrepTask.deliver_partner_id == partner_id,
                PrepTask.status == "working",
            )
            .order_by(PrepTask.due_date.nulls_last(), PrepTask.code)
        )
    )


# 준비 작업 → 박·수지판 대장 구분 (12/17): 입고하면 그 판 구성의 판으로 등록한다
ASSET_OF_TASK = {"PP04": "MT", "PP05": "MP"}


def _register_plates(db: Session, task: PrepTask, lay: Layout, job: Job | None) -> list[Asset]:
    """판배열의 빈 칸마다 판 하나를 대장에 등록하고 연결 (12/17). 박·형압판은 후가공 세부 공정
    (금박·형압 …)마다 따로. 발주 금액은 나눠 넣는다."""
    kind = ASSET_OF_TASK[task.task_code]
    gaps = [k for k in tools.missing(db, lay.id, tools.needed(db, lay)) if k[0] == kind]
    gaps = gaps or [(kind, None)]
    total = task.cost or Decimal(0)
    share = (total / len(gaps)).quantize(Decimal(1), ROUND_HALF_UP)
    made = []
    for i, (_, detail_id) in enumerate(gaps):
        detail = db.get(ProcessDetail, detail_id) if detail_id else None
        label = detail.name if detail else md_rules.PLATE_ASSET_KIND[kind]
        asset = Asset(
            code=numbering.next_number(db, "asset", kind=kind),
            kind=kind,
            name=f"{lay.name} {label}" + ("판" if detail else ""),
            customer_id=lay.customer_id,
            layout_id=lay.id,  # 처음 만든 판 구성
            process_detail_id=detail_id,
            maker_partner_id=task.partner_id,
            made_on=clock.today(),
            cost=(total - share * (len(gaps) - 1)) if i == 0 else share,
            holder_partner_id=task.deliver_partner_id,  # 외주처 납품이면 그 외주처에 있다
            status="active",
        )
        db.add(asset)
        db.flush()
        tools.link(db, lay, asset, detail_id)
        made.append(asset)
    return made


def receive(
    db: Session, task: PrepTask, note: str | None = None, *, partner_id: int | None = None
) -> PrepTask:
    """금형 입고 → 준비 작업 완료 (그 공정 착수 조건이 풀린다), 박·수지판 대장에 등록.
    등록된 판은 같은 판 구성의 다음 생산 확정 때 다시 준비 작업을 만들지 않는다.
    관리번호·보관 위치는 박·수지판 대장에서 넣는다.
    납품처가 외주처면 그 외주처가 포털에서 수령 확인하고(partner_id), 판은 그 외주처에 있다.
    영업이 사내에서 누르면 대리 입력."""
    if task.task_code not in SALES_TASKS:
        raise BusinessError("영업이 발주하는 금형(박·형압판·수지판)이 아니에요.")
    if partner_id is not None and partner_id != task.deliver_partner_id:
        raise NotFoundError("입고할 판을 찾을 수 없어요.")
    if task.status != "working":
        raise BusinessError("발주한 금형만 입고할 수 있어요.")
    task.status, task.done_at = "done", clock.now()
    task.note = note or task.note
    job = task_job(db, task)
    layout_id = job.layout_id if job is not None else task.layout_id
    lay = db.get(Layout, layout_id) if layout_id else None
    summary = f"{task.code} 입고"
    if lay is not None and task.asset_id is None:
        made = _register_plates(db, task, lay, job)
        task.asset_id = made[0].id
        summary += " → 자산 " + ", ".join(a.code for a in made)
    if task.deliver_partner_id is not None:
        dest = db.get(Partner, task.deliver_partner_id)
        summary += f" ({dest.name if dest else '외주처'} 수령" + (")" if partner_id else ", 대리)")
    if job is not None:
        material.refresh_job_dates(db, job)
    audit.record(db, "done", "prep_task", task.id, summary=summary)
    return task


def order_job_die(
    db: Session,
    task: PrepTask,
    *,
    partner_id: int | None,
    cost: Decimal | None,
    due_date: date | None = None,
    note: str | None = None,
    design_file_id: int | None = None,
) -> PrepTask:
    """의뢰 없이 생산 확정된 Job의 목형 발주 (목형실). 입고는 die.complete_die (목형 대장 등록).
    design_file_id: 그 판의 칼선 도면 연결 (선택, 12/25)."""
    if task.task_code != DIE or task.status != "open":
        raise BusinessError("발주 전 목형 준비 작업만 발주할 수 있어요.")
    job = task_job(db, task)
    if job is None:
        raise BusinessError("Job의 목형 준비 작업이 아니에요.")
    from app.domain.production import die  # 순환 참조 피하기

    partner = _check_order(db, partner_id, cost)
    die.check_cutline(db, job.layout.dieline_id, design_file_id)
    md.lock_layout(db, job.layout, "목형 발주")  # 칼선과 같은 칼선의 판도 잠긴다
    task.design_file_id = design_file_id
    task.layout_id = job.layout_id
    task.dieline_id = job.layout.dieline_id
    task.partner_id, task.cost, task.due_date = partner.id, cost, due_date
    task.ordered_at, task.status = clock.now(), "working"
    task.note = note or task.note
    material.refresh_job_dates(db, job)
    audit.record(
        db,
        "order",
        "prep_task",
        task.id,
        summary=f"{task.code} {partner.name} {cost:,.0f}원 (판 구성 잠금)",
    )
    return task


def job_item_ids(job: Job | None) -> list[int]:
    return [ji.item_id for ji in job.items] if job is not None else []


def sales_tasks(db: Session, *, show_done: bool = False) -> list[PrepTask]:
    """박·수지판 발주 화면: Job의 박·형압판·수지판 준비 작업 (발주 전 → 발주함 → 입고)."""
    stmt = select(PrepTask).where(PrepTask.task_code.in_(SALES_TASKS), PrepTask.job_id.is_not(None))
    if not show_done:
        stmt = stmt.where(PrepTask.status.in_(("open", "working")))
    order_ = {"open": 0, "working": 1, "done": 2, "skipped": 3}
    return sorted(db.scalars(stmt), key=lambda t: (order_.get(t.status, 9), t.code))


def job_die_tasks(db: Session) -> list[PrepTask]:
    """목형실 발주 대기: 의뢰 없이 생산 확정된 Job의 목형 준비 작업."""
    return list(
        db.scalars(
            select(PrepTask)
            .where(
                PrepTask.task_code == DIE,
                PrepTask.job_id.is_not(None),
                PrepTask.layout_id.is_(None),
                PrepTask.status == "open",
            )
            .order_by(PrepTask.code)
        )
    )


# 준비 작업 ↔ 판배열 칸 구분 (12/17)
KIND_OF_TASK = {DIE: "MD", "PP04": "MT", "PP05": "MP"}


def close_filled(db: Session, lay: Layout) -> list[str]:
    """기존 목형·판을 판배열에 연결해 칸이 다 차면, 그 판배열 Job의 발주 전 준비 작업을 생략
    처리한다 (기존 판 사용). 이미 발주한 것은 그대로 둔다."""
    out = []
    jobs = db.scalars(
        select(Job).where(Job.layout_id == lay.id, Job.status.notin_(("closed", "cancelled")))
    ).unique()
    for job in jobs:
        keys = tools.needed(db, job.layout)
        gaps = {k for k, _ in tools.missing(db, lay.id, keys)}
        for t in job.prep_tasks:
            kind = KIND_OF_TASK.get(t.task_code)
            if kind is None or t.status != "open" or kind in gaps:
                continue
            t.status, t.done_at = "skipped", clock.now()
            t.note = "; ".join(x for x in (t.note, "기존 판배열 연결 사용") if x)
            audit.record(db, "skipped", "prep_task", t.id, summary=f"{t.code} 기존 판 사용")
            out.append(t.code)
        if out:
            material.refresh_job_dates(db, job)
    return out


# ---------------------------------- 목형 정보 (12/18): 목형은 목형실이 관리, 톰슨에 표시

DIE_PROCESS = "OP05"  # 톰슨: 목형을 쓰는 공정


def die_info(db: Session, job: Job) -> tuple[str, str] | None:
    """Job 판 구성의 목형 상태 (톰슨 작업지시에 보인다): (문구, 칩 색). 목형 작업이 없으면 None.

    목형은 목형실이 관리한다: 생산 확정 때 목형이 없으면 목형실 할 일(목형 발주 화면)로 남고,
    Job에서는 처리하지 않는다."""
    if not any(w.process_code == DIE_PROCESS for w in job.work_orders):
        return None
    asset = tools.tool(db, job.layout_id, "MD")
    if asset is not None:
        label = asset.mgmt_no or asset.code
        return f"목형 {label} {asset.name}".strip(), "green"
    from app.domain.production import die  # 순환 참조 피하기

    task = next((t for t in job.prep_tasks if t.task_code == die.DIE), None) or die.active_die(
        db, job.layout_id
    )
    if task is None:
        return "목형 없음 · 목형실 확인 필요", "red"
    if task.status == "open" and task.ordered_at is None:
        return "목형 없음 · 목형실 할 일 (발주 전)", "orange"
    if task.status == "working":
        when = f" · 입고 예정 {task.due_date:%m/%d}" if task.due_date else ""
        who = f" {task.partner.name}" if task.partner else ""
        return f"목형 발주됨{who}{when} (목형실)", "blue"
    if task.status == "skipped":
        return f"목형 생략 ({task.note or '목형실'})", "grey"
    return "목형 입고", "green"
