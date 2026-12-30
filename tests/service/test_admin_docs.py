"""관리 › 문서 조회 · 기록 조회, 최초 확정 납기, 실주 사유 구분 (12/21 묶음 2)."""

import ast
import io
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import audit, clock
from app.core.activity import STATUS_LABELS, ActivityLog
from app.core.audit import AuditLog
from app.core.auth.models import AppUser
from app.core.auth.permissions import has
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.board.models import BoardPost
from app.domain.costing import period
from app.domain.costing import service as costing
from app.domain.costing.demo import finish_job
from app.domain.material import service as mat
from app.domain.material.models import PurchaseOrder, PurchaseOrderLine
from app.domain.mes.models import OutsourceOrder
from app.domain.production.models import Job
from app.domain.progress import docs
from app.domain.sales import service as sales
from app.domain.sales.models import Quote, SalesOrder
from app.domain.shipping import service as shipping
from app.web.erp import audit_view
from tests.integration import builder as b
from tests.service.test_masterdata_web import client, login_as, ok  # noqa: F401  같은 픽스처

pytestmark = pytest.mark.db


def make_order(db: Session) -> tuple[SalesOrder, Job]:
    """생산 확정까지 간 고객 발주: 원단 발주, 외주 코팅이 있는 Job."""
    w = b.world(db)
    bd = b.sheet(w, "S", "문서조회 원단", 900, flute="BD")
    steps: list[b.Step] = [
        ("OP05", None, None), ("OP06", None, None), ("OP07", None, None),
    ]  # fmt: skip
    box = b.product(
        w, "문서조회 상자", steps=steps, sheet_item=bd, print_method="none", blank=(700, 1000)
    )
    b.confirm(w, box)
    lay = b.layout(w, [(box, 1)], sheet_item=bd)
    o = b.order(w, [(box, 1000, 900)], layout_of={box.id: lay})
    (job,) = b.jobs_of(w, o)
    return o, job


def po_of(db: Session, job: Job) -> PurchaseOrder:
    po = db.scalar(
        select(PurchaseOrder)
        .join(PurchaseOrderLine)
        .where(PurchaseOrderLine.job_id == job.id)
        .limit(1)
    )
    assert po is not None
    return po


def needs(db: Session, entity: str, obj: object) -> list[docs.Need]:
    doc = docs.doc_of(db, entity, obj)
    return docs.needs(db, doc, docs.rows_of(db, doc)[0])


# ------------------------------------------------------------------ 찾기


def test_search_by_code_and_name(db: Session) -> None:
    o, job = make_order(db)
    po = po_of(db, job)
    wo = job.work_orders[0]
    for entity, obj in (
        ("sales_order", o),
        ("job", job),
        ("purchase_order", po),
        ("work_order", wo),
    ):
        found = docs.search(db, obj.code.lower())
        assert found.exact is not None and found.exact.key == f"{entity}-{obj.id}"
    # 일부 번호·제품·협력사 이름
    keys = {d.entity for d in docs.search(db, "문서조회 상자").docs}
    assert {"sales_order", "job", "layout"} <= keys
    assert po.code in {d.code for d in docs.search(db, po.partner.name, "purchase_order").docs}
    assert {d.entity for d in docs.search(db, o.code, "job").docs} == {"job"}
    o.customer_po = "고객-778"
    db.flush()
    assert docs.search(db, "고객-778").docs[0].party == o.customer.name
    assert docs.search(db, "%").docs == [] and docs.search(db, "").docs == []


# ------------------------------------------------------------------ 멈춘 이유


def test_purchase_order_needs(db: Session, make_user: Callable[..., AppUser]) -> None:
    buyer = make_user(roles=("sales",))
    make_user(roles=("sysadmin",))
    _o, job = make_order(db)
    po = po_of(db, job)
    if po.status == "draft":
        (n,) = needs(db, "purchase_order", po)
        assert "아직 발주하지 않은" in n.why and buyer.name in n.people and n.dept == "영업"
        mat.send_po(db, po)
    po.reply_due_at = clock.now() - timedelta(hours=1)
    (n,) = needs(db, "purchase_order", po)
    assert "회신 대기" in n.why and "지남" in n.why and n.bad and po.partner.name in n.dept
    ln = po.lines[0]
    when = clock.today() + timedelta(days=9)
    mat.request_adjust(db, po, ln, mat.Actor(user_id=None), qty=ln.qty, on=when, reason="원단 부족")
    (n,) = needs(db, "purchase_order", po)
    assert "조정 요청" in n.why and "원단 부족" in n.why and n.bad


def test_work_order_and_job_needs(db: Session) -> None:
    _o, job = make_order(db)
    first, second = job.work_orders[0], job.work_orders[1]
    assert any("앞 공정" in n.why for n in needs(db, "work_order", second))
    assert needs(db, "work_order", first)  # 첫 공정: 계획·목형 등 할 일이 있다
    assert all(n.why.startswith(first.process.name) for n in needs(db, "job", job))
    job.status, job.hold_reason = "hold", "디자인 변경"
    db.flush()
    (n,) = needs(db, "job", job)
    assert n.bad and "디자인 변경" in n.why and n.dept == "생산관리"


def test_done_documents_have_nothing_to_do(db: Session) -> None:
    o, job = make_order(db)
    finish_job(db, job)
    line = o.lines[0]
    sh = shipping.create_shipment(db, o, {line.id: line.qty})
    (n,) = needs(db, "shipment", sh)
    assert "출하 확정 전" in n.why
    shipping.load(db, sh)
    shipping.confirm(db, sh, None)
    db.flush()
    db.expire_all()
    for entity, obj in (
        ("shipment", sh),
        ("job", job),
        ("work_order", job.work_orders[0]),
        ("purchase_order", po_of(db, job)),
        ("sales_order", o),
    ):
        assert needs(db, entity, obj) == [], entity
    for s in costing.build_settlements(db, period.month_of(clock.today())):
        assert "확정 전" in needs(db, "settlement", s)[0].why


def test_every_demo_document_opens(client: TestClient, db: Session) -> None:  # noqa: F811
    """데모 데이터의 모든 문서: 화면이 열리고 상태 이름이 한글이다."""
    from app.cli import _seed

    _seed(db, master=False)
    seen = set()
    for entity, k in docs.KINDS.items():
        for obj in db.scalars(select(k.model).limit(12)).unique():
            doc = docs.doc_of(db, entity, obj)
            assert obj.status in k.status, (entity, obj.status)
            page = ok(client, doc.admin_url)
            assert "멈춘 이유와 다음 할 일" in page and doc.code in page
            assert client.get(doc.url).status_code == 200, doc.url  # 원래 화면 주소
            seen.add(entity)
    assert seen >= set(docs.KINDS) - {"settlement"}, set(docs.KINDS) - seen
    assert db.scalar(select(OutsourceOrder.id).limit(1))  # 외주 단계도 지나갔다


# ------------------------------------------------------------------ 상태 기록·이력


def test_status_logged_for_lines_without_activity(db: Session) -> None:
    assert {"sales_order_line", "work_order", "prep_task", "layout", "settlement"} <= set(
        STATUS_LABELS
    )
    _o, job = make_order(db)
    wo = job.work_orders[0]
    doc = docs.doc_of(db, "work_order", wo)
    assert docs.since(db, doc).exact
    wo.status = "working"
    db.flush()
    log = db.scalar(
        select(ActivityLog).where(
            ActivityLog.entity == "work_order", ActivityLog.entity_id == wo.id
        )
    )
    assert log is not None and log.content == "상태: 대기 → 작업 중"
    assert docs.since(db, doc).at == log.created_at
    events = docs.history(db, docs.doc_of(db, "job", job))  # Job 이력에 딸린 작업지시도
    assert any(e.log is not None and e.log.id == log.id and e.part for e in events)
    assert any(e.audit is not None and e.audit.action == "create" for e in events)


# ------------------------------------------------------------------ 화면


def test_docs_screen(
    client: TestClient,  # noqa: F811
    db: Session,
    make_user: Callable[..., AppUser],
) -> None:
    o, job = make_order(db)
    wo = job.work_orders[0]
    r = client.get("/admin/docs", params={"q": o.code}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/admin/docs/sales_order-{o.id}"
    part = client.get(  # 입력 중에는 목록
        "/admin/docs",
        params={"q": o.code},
        headers={"HX-Request": "true", "HX-Target": "results"},
        follow_redirects=False,
    )
    assert part.status_code == 200 and job.code in part.text and "<form" not in part.text
    page = ok(client, f"/admin/docs/purchase_order-{po_of(db, job).id}")
    assert o.code in page and job.code in page and "공급사" in page
    assert client.get("/admin/docs/job-0").status_code == 404
    assert client.get("/admin/docs/nope-1").status_code == 404

    # 답변: 작업지시에서 쓰면 Job에 남고, 고른 사람에게 진행 현황 링크로 알린다
    who = make_user(roles=("planning",))
    r = client.post(
        f"/admin/docs/work_order-{wo.id}/log",
        data={"content": "내일 오전에 편성하기로 함", "to": f"user:{who.id}"},
    )
    assert r.status_code == 200
    db.expire_all()
    post = db.scalar(
        select(BoardPost).where(BoardPost.entity == "job", BoardPost.entity_id == job.id)
    )
    assert post is not None and post.title == "내일 오전에 편성하기로 함"  # Job 게시판 (12/28)
    note = db.scalar(
        select(Notification).where(
            Notification.recipient_user_id == who.id, Notification.channel == "in_app"
        )
    )
    assert note is not None and note.link == f"/progress?panel=/progress/order-{o.id}"
    lay = client.post(f"/admin/docs/layout-{job.layout_id}/log", data={"content": "x"})
    assert lay.status_code == 422


def test_only_admins_see_documents_and_records(client: TestClient, make_user) -> None:  # noqa: F811
    c = login_as(("sales_lead",), make_user)
    for path in ("/admin/docs", "/admin/docs/job-1", "/admin/audit", "/admin/audit/export.xlsx"):
        assert c.get(path).status_code == 403, path
    # '모든 조회' 패턴으로는 열리지 않는다
    assert not has({"*.view"}, "admin.docs") and not has({"*.view"}, "admin.audit")


# ------------------------------------------------------------------ 기록 조회


def test_audit_screen_filters_and_export(client: TestClient, db: Session) -> None:  # noqa: F811
    o, job = make_order(db)
    audit.record(
        db, "update", "customer", 7, summary="=1+1", before={"name": "가"}, after={"name": "나"}
    )
    db.flush()
    page = ok(client, f"/admin/audit?entity=sales_order&id={o.id}")
    assert "1차 확정" in page and o.code in page and f"/admin/docs/sales_order-{o.id}" in page
    assert job.code not in page
    assert "조건에 맞는 기록이 없어요" in ok(client, "/admin/audit?start=2020-01-01&end=2020-01-02")
    assert "가 → 나" in ok(client, "/admin/audit?entity=customer&q=%3D1")
    ok(client, "/admin/audit?start=이상한값&page=999&entity=zzz&action=zzz")

    r = client.get("/admin/audit/export.xlsx", params={"entity": "customer", "start": ""})
    assert r.status_code == 200
    ws = load_workbook(io.BytesIO(r.content)).active
    assert ws is not None
    cells = [c for row in ws.iter_rows() for c in row if c.value == "=1+1"]
    assert cells and all(c.data_type == "s" for c in cells)  # 수식으로 실행되지 않는다
    log = db.scalar(select(AuditLog).where(AuditLog.entity == "audit_log"))
    assert log is not None and log.action == "export"


def test_download_records(client: TestClient, db: Session, storage) -> None:  # noqa: F811
    from app.core import files

    obj = files.store(db, io.BytesIO(b"hello"), "도면-가.pdf", "design", "application/pdf")
    files.open_for_download(db, obj.id, purpose="디자인 시안 D1")[1].close()
    db.flush()
    page = ok(client, "/admin/audit?source=files&q=도면")
    assert "도면-가.pdf" in page and "디자인 시안 D1" in page
    r = client.get("/admin/audit/export.xlsx?source=files")
    assert r.status_code == 200


def test_master_changes_are_recorded(client: TestClient, db: Session) -> None:  # noqa: F811
    """고객·단가 같은 공통 기준정보도 누가 바꿨는지 남는다."""
    from app.domain.masterdata.models import Customer
    from app.web.erp.masters.engine import create_obj, update_obj
    from app.web.erp.masters.specs import SPECS

    spec = SPECS["customers"]
    c = db.scalar(select(Customer).limit(1))
    assert c is not None
    old = c.name

    def logs() -> list[AuditLog]:
        db.flush()
        return list(
            db.scalars(
                select(AuditLog)
                .where(AuditLog.entity == "customer", AuditLog.entity_id == c.id)
                .order_by(AuditLog.id)
            )
        )

    n = len(logs())
    update_obj(db, spec, c, {"name": old})  # 그대로면 안 남긴다
    assert len(logs()) == n
    update_obj(db, spec, c, {"name": "바뀐 고객"})
    log = logs()[-1]
    assert "바뀐 고객" in (log.summary or "") and f"{old} → 바뀐 고객" in " ".join(
        audit_view.changes(log)
    )
    client.post(f"/masterdata/customers/{c.id}/active", data={"active": "false"})
    assert logs()[-1].action == "deactivate"
    values = {"code": "W99", "name": "시험 창고", "kind": "internal"}
    wh = create_obj(db, SPECS["warehouses"], values)
    assert db.scalar(
        select(AuditLog.id).where(AuditLog.entity == "warehouse", AuditLog.entity_id == wh.id)
    )


def test_audit_labels_cover_every_record() -> None:
    """코드에서 남기는 감사 기록의 대상·동작에 모두 한글 이름이 있다."""
    missing: set[str] = set()
    for path in (Path(__file__).parents[2] / "src/app").rglob("*.py"):
        for n in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
                continue
            if n.func.attr != "record" or len(n.args) < 3:
                continue
            action, entity = n.args[1], n.args[2]
            options = [action.body, action.orelse] if isinstance(action, ast.IfExp) else [action]
            for a in options:
                if isinstance(a, ast.Constant) and a.value not in audit_view.ACTION:
                    missing.add(str(a.value))
            if isinstance(entity, ast.Constant) and entity.value not in audit_view.ENTITY:
                missing.add(str(entity.value))
    assert missing == set()


# ------------------------------------------------------------------ 최초 확정 납기·실주 사유


def test_first_due_date_is_kept(db: Session) -> None:
    o, _job = make_order(db)
    line = o.lines[0]
    first = line.first_due_date
    assert first is not None and first == (line.due_date or o.due_date)
    later = first + timedelta(days=5)
    sales.update_order_line(db, o, line, {"due_date": later}, approved=True)
    assert line.due_date == later and line.first_due_date == first
    # 납기 확정이 풀려 다시 확정해도 처음 납기는 그대로
    line.released_at = None
    line.status = "confirmed"
    sales.reset_due(db, [line], "시험")
    assert line.due_confirmed_at is None
    sales.confirm_due(db, o, line)
    assert line.due_confirmed_at is not None and line.first_due_date == first


def test_lost_kind_is_required(client: TestClient, db: Session) -> None:  # noqa: F811
    o, _job = make_order(db)
    q = sales.create_quote(db, {"customer_id": o.customer_id})
    with pytest.raises(BusinessError):
        sales.transition_quote(db, q, "lost", "비쌈")
    with pytest.raises(BusinessError):
        sales.transition_quote(db, q, "lost", " ", lost_kind="etc")
    assert q.status == "draft"
    assert client.post(f"/sales/quotes/{q.id}/lost", data={"reason": "x"}).status_code == 422
    r = client.post(
        f"/sales/quotes/{q.id}/lost", data={"lost_kind": "price", "reason": "타사가 10% 낮음"}
    )
    assert r.status_code == 200
    db.expire_all()
    q = db.get(Quote, q.id)
    assert q is not None and (q.status, q.lost_kind) == ("lost", "price")
    assert "실주 사유 가격: 타사가 10% 낮음" in ok(client, f"/sales/quotes/{q.id}")
    assert "가격" in ok(client, "/sales/quotes")
    assert "가격: 타사가 10% 낮음" in ok(client, f"/progress/quote-{q.id}")
