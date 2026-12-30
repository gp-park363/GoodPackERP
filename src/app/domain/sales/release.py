"""생산 확정 (변경 검토 3.2): 디자인 확정 + 목형(판 구성) 확정 + 납기 최종 확정이 된 라인을 모아
지금의 확정 검증(check_order)을 돌리고, 통과하면 Job·준비 작업·발주서를 만든다 (훅).

- 실행 단위: 같은 고객 발주에서 같은 판 구성을 쓰는 라인 + 그 구성품. 한 Job은 한 판 구성이므로
  하나라도 덜 되면 단위 전체를 대기로 둔다.
- 상태: released(생산 확정) / failed(세 가지는 됐지만 검증 미통과) / waiting(확정 대기).
- 미통과는 담당 영업(1차 확정자)에 알린다. 이유가 같으면 처음 한 번만 (6장 Q8).
- 스케줄: worker가 5분마다 run_scheduled를 부르고, 설정 시각(plan.release_times)이 지났으면
  그 시각 실행 기록이 없을 때 한 번 돈다. 주말은 설정(plan.release_on_holiday)에 따른다.
- 구매해서 파는 완제품은 대상이 아니다.
"""

from collections.abc import Iterable
from datetime import datetime, time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock, notify, setting
from app.core.context import current_actor
from app.core.errors import BusinessError
from app.domain.sales import notes as order_notes
from app.domain.sales import service as svc
from app.domain.sales.models import ReleaseRun, SalesOrder, SalesOrderLine

STATE = {"released": "생산 확정", "failed": "미통과", "waiting": "확정 대기"}
WAIT_LABELS = {"due": "납기 미확정", "design": "디자인 미확정", "die": "목형 미확정"}


def _candidates(o: SalesOrder) -> list[SalesOrderLine]:
    return [
        ln
        for ln in o.lines
        if ln.status == "confirmed" and ln.released_at is None and not svc.bought_product(ln)
    ]


def units(o: SalesOrder) -> list[list[SalesOrderLine]]:
    """생산 확정 전 라인을 실행 단위로 묶는다 (구성품 ↔ 상위, 같은 판 구성)."""
    lines = _candidates(o)
    parent = {ln.id: ln.id for ln in lines}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def join(a: int, b: int) -> None:
        if a in parent and b in parent:
            parent[find(a)] = find(b)

    by_layout: dict[int, int] = {}
    for ln in lines:
        if ln.parent_line_id is not None:
            join(ln.id, ln.parent_line_id)
        if ln.layout_id is not None:
            if ln.layout_id in by_layout:
                join(ln.id, by_layout[ln.layout_id])
            else:
                by_layout[ln.layout_id] = ln.id
    groups: dict[int, list[SalesOrderLine]] = {}
    for ln in lines:
        groups.setdefault(find(ln.id), []).append(ln)
    return list(groups.values())


def _wait_label(ln: SalesOrderLine, tag: str) -> str:
    """대기 이유에 빠진 확정을 붙인다 (12/18): 인쇄 사양·칼사이즈 확정 전."""
    label = WAIT_LABELS[tag]
    plate = svc.plate_of(ln)
    if tag == "design" and svc.design_ready(ln) and plate and plate.print_confirmed_at is None:
        return f"{label} (인쇄 사양 확정 전)"
    if tag == "die" and (ln.layout is None or ln.layout.blank_confirmed_at is None):
        return f"{label} (칼사이즈 확정 전)"
    return label


def waiting_reasons(o: SalesOrder, unit: list[SalesOrderLine]) -> list[str]:
    out: list[str] = []
    for ln in unit:
        tags = svc.line_tags(o, ln)
        out += [f"{ln.item.code} {_wait_label(ln, t)}" for t in tags if t in WAIT_LABELS]
        if ln.on_hold:
            out.append(f"{ln.item.code} 보류: {ln.hold_reason}")
    return out


def _entry(
    o: SalesOrder, unit: list[SalesOrderLine], state: str, reasons: list[str]
) -> dict[str, Any]:
    return {
        "order_id": o.id,
        "order_code": o.code,
        "lines": [ln.item.code for ln in unit],
        "state": state,
        "reasons": reasons,
    }


def _notify_failed(
    db: Session, o: SalesOrder, unit: list[SalesOrderLine], reasons: list[str]
) -> None:
    why = "; ".join(reasons)
    if all(ln.release_block == why for ln in unit):
        return  # 같은 이유는 처음 한 번만 (6장 Q8)
    for ln in unit:
        ln.release_block = why
    if o.confirmed_by:
        notify.notify(
            db,
            "order.release_failed",
            f"생산 확정 미통과: {o.code} {', '.join(ln.item.code for ln in unit)}",
            body=why,
            link=f"/sales/orders/{o.id}?tab=check",
            entity="sales_order",
            entity_id=o.id,
            user_ids=[o.confirmed_by],
        )


def release_order(db: Session, o: SalesOrder, run: ReleaseRun) -> list[dict[str, Any]]:
    """고객 발주 하나의 생산 확정. 단위별 결과를 돌려준다."""
    results: list[dict[str, Any]] = []
    ready: list[list[SalesOrderLine]] = []
    for unit in units(o):
        if wait := waiting_reasons(o, unit):
            results.append(_entry(o, unit, "waiting", wait))
            continue
        chk = svc.check_order(db, o, unit)
        if chk.errors:
            results.append(_entry(o, unit, "failed", chk.errors))
            _notify_failed(db, o, unit, chk.errors)
            continue
        ready.append(unit)
    if not ready:
        return results
    order_notes.ensure(db, o)  # 비고를 아직 복사하지 않은 판·제품 (12/26)
    lines = [ln for unit in ready for ln in unit]
    chk = svc.check_order(db, o, lines)
    if chk.errors:  # 단위별로는 통과했는데 함께 묶어 걸리는 경우 (같은 판 종류 등)
        for unit in ready:
            results.append(_entry(o, unit, "failed", chk.errors))
            _notify_failed(db, o, unit, chk.errors)
        return results
    rest = [ln for ln in _candidates(o) if ln not in lines]
    for hook in svc.ORDER_RELEASED_HOOKS:
        hook(db, o, chk, not rest)
    now = clock.now()
    for ln in lines:
        ln.released_at = now
        ln.release_run_id = run.id
        ln.release_block = None
    for unit in ready:
        entry = _entry(o, unit, "released", [])
        entry["overrun"] = [m for m in chk.overrun if m.split(" ")[0] in entry["lines"]]
        results.append(entry)
    audit.record(
        db,
        "release",
        "sales_order",
        o.id,
        summary=f"{o.code} 생산 확정 {', '.join(ln.item.code for ln in lines)}"
        + (f" ({'; '.join(chk.overrun)})" if chk.overrun else ""),
    )
    return results


def run(
    db: Session, *, kind: str = "manual", slot: str | None = None, order: SalesOrder | None = None
) -> ReleaseRun:
    """생산 확정 실행. order를 주면 그 고객 발주만 (급한 건 수동 실행)."""
    if order is not None and order.status != "confirmed":
        raise BusinessError("1차 확정한 고객 발주만 생산 확정해요.")
    r = ReleaseRun(
        kind=kind,
        slot=slot,
        order_id=order.id if order else None,
        ran_at=clock.now(),
        ran_by=current_actor().user_id,
    )
    db.add(r)
    db.flush()
    svc.notify_due_ready(db)  # 목형실 판 구성 확정 등으로 준비된 라인 알림 (빠진 것 보충)
    orders: Iterable[SalesOrder]
    if order is not None:
        orders = [order]
    else:
        orders = db.scalars(
            select(SalesOrder)
            .where(
                SalesOrder.status == "confirmed",
                SalesOrder.id.in_(
                    select(SalesOrderLine.order_id).where(
                        SalesOrderLine.status == "confirmed",
                        SalesOrderLine.released_at.is_(None),
                    )
                ),
            )
            .order_by(SalesOrder.id)
        ).all()
    results: list[dict[str, Any]] = []
    for o in orders:
        results += release_order(db, o, r)
    r.results = results
    r.released = sum(1 for e in results if e["state"] == "released")
    r.failed = sum(1 for e in results if e["state"] == "failed")
    r.waiting = sum(1 for e in results if e["state"] == "waiting")
    db.flush()
    return r


def release_times(db: Session) -> list[time]:
    out: list[time] = []
    for part in str(setting.get(db, setting.RELEASE_TIMES)).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(time.fromisoformat(part))
        except ValueError:
            continue  # 잘못 넣은 값은 건너뛴다 (관리 화면 안내)
    return sorted(out)


def due_slot(db: Session, now: datetime | None = None) -> str | None:
    """지금 돌아야 할 스케줄 실행 시각 (오늘 지난 시각 중 가장 늦은 것). 없으면 None."""
    local = (now or clock.now()).astimezone(clock.local_tz())
    if local.weekday() >= 5 and not setting.get(db, setting.RELEASE_ON_HOLIDAY):
        return None
    past = [t for t in release_times(db) if t <= local.time()]
    if not past:
        return None
    return f"{local.date().isoformat()} {max(past):%H:%M}"


def run_scheduled(db: Session, now: datetime | None = None) -> ReleaseRun | None:
    slot = due_slot(db, now)
    if slot is None or db.scalar(select(ReleaseRun.id).where(ReleaseRun.slot == slot)):
        return None
    return run(db, kind="schedule", slot=slot)


def recent_runs(db: Session, limit: int = 30) -> list[ReleaseRun]:
    return list(db.scalars(select(ReleaseRun).order_by(ReleaseRun.id.desc()).limit(limit)))


def order_results(
    db: Session, order_id: int, limit: int = 20
) -> list[tuple[ReleaseRun, dict[str, Any]]]:
    """고객 발주 하나의 생산 확정 결과 (최근 실행부터). 대기는 마지막 실행 것만 보인다."""
    out: list[tuple[ReleaseRun, dict[str, Any]]] = []
    seen_waiting = False
    for r in db.scalars(
        select(ReleaseRun)
        .where(
            ReleaseRun.results.contains([{"order_id": order_id}])  # JSONB @>
        )
        .order_by(ReleaseRun.id.desc())
        .limit(limit)
    ):
        entries = [e for e in r.results if e["order_id"] == order_id]
        if seen_waiting:
            entries = [e for e in entries if e["state"] != "waiting"]
        seen_waiting = True
        out += [(r, e) for e in entries]
    return out


def confirm_and_release(db: Session, o: SalesOrder) -> ReleaseRun:
    """1차 확정 → (기다릴 것이 없으면 납기까지 확정) → 이 고객 발주 생산 확정을 한 번에.
    재주문처럼 디자인·목형이 이미 확정된 고객 발주, 데모·시험용 (화면·스케줄은 쓰지 않는다).
    품목 인쇄 사양·칼사이즈는 기존 제품으로 보고 확정해 둔다. 다 내려가지 않으면 오류."""
    from app.domain.masterdata.demo import confirm_specs

    confirm_specs(db, [x for ln in o.lines for x in (ln.item, ln.layout)])
    if o.status == "draft":
        svc.confirm_order(db, o)
    r = run(db, order=o)
    left = [e for e in r.results if e["state"] != "released"]
    if left:
        e = left[0]
        raise BusinessError(
            f"생산 확정하지 못했어요: {'; '.join(e['reasons'])}"
            + (f" 외 {len(left) - 1}건" if len(left) > 1 else ""),
            "'확정 검증' 탭에서 확인해 주세요.",
        )
    return r
