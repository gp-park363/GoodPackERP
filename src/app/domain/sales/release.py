"""생산 확정 (변경 검토 3.2): 디자인 확정 + 목형(판 구성) 확정 + 납기 최종 확정이 된 라인을 모아
지금의 확정 검증(check_order)을 돌리고, 통과하면 Job·준비 작업·발주서를 만든다 (훅).

- 실행 단위: 같은 발주서에서 같은 판 구성을 쓰는 라인 + 그 구성품. 한 Job은 한 판 구성이므로
  하나라도 덜 되면 단위 전체를 대기로 둔다.
- 상태: released(생산 확정) / failed(세 가지는 됐지만 검증 미통과) / waiting(확정 대기).
- 미통과 이유는 줄(release_block)에 남긴다. 알림은 없다 (12/31).
- 실행: 생산관리가 생산 › 생산 오더에서 발주서 하나씩 [확인] (12/31, 4-2). 스케줄은 없앴다.
- 구매해서 파는 완제품은 대상이 아니다.
"""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core.context import current_actor
from app.core.errors import BusinessError
from app.domain.sales import notes as order_notes
from app.domain.sales import service as svc
from app.domain.sales.models import ReleaseRun, SalesOrder, SalesOrderLine

STATE = {"released": "생산 확정", "failed": "미통과", "waiting": "확정 대기"}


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


def waiting_reasons(o: SalesOrder, unit: list[SalesOrderLine]) -> list[str]:
    """확인을 막는 것은 보류뿐 (12/31, 4-2): 디자인·목형이 덜 끝나도 생산관리가 확인한다.
    납기는 발주서 확정 때 정해진다."""
    return [f"{ln.item.code} 보류: {ln.hold_reason}" for ln in unit if ln.on_hold]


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


def _mark_failed(unit: list[SalesOrderLine], reasons: list[str]) -> None:
    """미통과 이유를 줄에 남긴다 (전사 진행 현황 막힘). 알림은 없앴다 (12/31, 4-2):
    생산관리가 생산 오더 화면에서 이유를 본다."""
    for ln in unit:
        ln.release_block = "; ".join(reasons)


def release_order(db: Session, o: SalesOrder, run: ReleaseRun) -> list[dict[str, Any]]:
    """발주서 하나의 생산 확정. 단위별 결과를 돌려준다."""
    results: list[dict[str, Any]] = []
    ready: list[list[SalesOrderLine]] = []
    for unit in units(o):
        if wait := waiting_reasons(o, unit):
            results.append(_entry(o, unit, "waiting", wait))
            continue
        chk = svc.check_order(db, o, unit)
        if chk.errors:
            results.append(_entry(o, unit, "failed", chk.errors))
            _mark_failed(unit, chk.errors)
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
            _mark_failed(unit, chk.errors)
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
    """생산 확정 실행. order를 주면 그 발주서만 (급한 건 수동 실행)."""
    if order is not None and order.status != "confirmed":
        raise BusinessError("1차 확정한 발주서만 생산 확정해요.")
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


def recent_runs(db: Session, limit: int = 30) -> list[ReleaseRun]:
    return list(db.scalars(select(ReleaseRun).order_by(ReleaseRun.id.desc()).limit(limit)))


def order_results(
    db: Session, order_id: int, limit: int = 20
) -> list[tuple[ReleaseRun, dict[str, Any]]]:
    """발주서 하나의 생산 확정 결과 (최근 실행부터). 대기는 마지막 실행 것만 보인다."""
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
    """1차 확정 → (기다릴 것이 없으면 납기까지 확정) → 이 발주서 생산 확정을 한 번에.
    재주문처럼 디자인·목형이 이미 확정된 발주서, 데모·시험용 (화면·스케줄은 쓰지 않는다).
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
