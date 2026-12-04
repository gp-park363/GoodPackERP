"""홈(현황 대시보드), 확인할 일, 통합 검색, 화면 견본."""

from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import or_, select

from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules
from app.domain.masterdata import service as md_svc
from app.domain.masterdata.models import Customer, Item, Layout, Partner
from app.web.erp import home_sample as sample
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def home(request: Request) -> Response:
    """통합 경영 대시보드 (샘플). 지표가 결정되면 home_sample의 값을 실제 집계로 바꾼다."""
    months = sample.SAMPLE["months"]
    return render(
        templates,
        request,
        "home.html",
        {
            "page_title": sample.SAMPLE["title"],
            "s": sample.SAMPLE,
            "is_sample": sample.IS_SAMPLE,
            "chart": sample.chart(months),
            "spark": sample.spark_points,
        },
    )


@router.get("/status", response_class=HTMLResponse)
def status(
    request: Request, db: DB, q: str | None = None, auth: AuthInfo = Depends(current_auth)
) -> Response:
    """기준정보 현황 (실제 데이터)."""
    ctx: dict = {"page_title": "기준정보 현황", "rules": rules, "q": q or ""}
    if auth.can(md_perm.VIEW):
        ctx["o"] = md_svc.overview(db)
        ctx["todo"] = md_svc.todo_lists(db, limit=3)
        ctx["changes"] = md_svc.recent_changes(db, q)
        ctx["warn_layouts"] = [
            (lay, w)
            for lay in db.scalars(select(Layout).where(Layout.status.in_(("draft", "pending"))))
            for w in md_svc.layout_warnings(db, lay)
        ][:3]
    return render(
        templates,
        request,
        "status.html",
        ctx,
        block="changes" if request.headers.get("HX-Target") == "changes" else "content",
    )


@router.get("/todo", response_class=HTMLResponse)
def todo(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    require_perm(auth, md_perm.VIEW)
    return render(
        templates,
        request,
        "todo.html",
        {
            "page_title": "확인할 일",
            "lists": md_svc.todo_lists(db),
            "can_confirm_item": auth.can(md_perm.ITEM_CONFIRM),
            "can_confirm_layout": auth.can(md_perm.LAYOUT_CONFIRM),
            "rules": rules,
        },
    )


@router.get("/search", response_class=HTMLResponse)
def search(
    request: Request, db: DB, q: str = "", auth: AuthInfo = Depends(current_auth)
) -> Response:
    require_perm(auth, md_perm.VIEW)
    q = q.strip()
    groups: list[tuple[str, str, list[tuple[str, str, str]]]] = []
    if q:
        like, qq = f"%{q}%", quote(q)
        items = db.scalars(
            select(Item)
            .where(or_(Item.code.ilike(like), Item.name.ilike(like), Item.legacy_code.ilike(like)))
            .order_by(Item.code)
            .limit(30)
        ).all()
        groups.append(
            (
                "품목",
                f"/masterdata/items?q={qq}",
                [
                    (
                        f"/masterdata/items/{i.id}",
                        i.code,
                        f"{i.name} · {rules.CATEGORIES[i.category]}",
                    )
                    for i in items
                ],
            )
        )
        lays = db.scalars(
            select(Layout)
            .where(or_(Layout.code.ilike(like), Layout.name.ilike(like)))
            .order_by(Layout.code)
            .limit(20)
        ).all()
        groups.append(
            (
                "합판 구성",
                f"/masterdata/layouts?q={qq}",
                [(f"/masterdata/layouts/{x.id}", x.code, x.name) for x in lays],
            )
        )
        for label, model, key in (("고객", Customer, "customers"), ("협력사", Partner, "partners")):
            rows = db.scalars(
                select(model)
                .where(or_(model.code.ilike(like), model.name.ilike(like)))
                .order_by(model.code)
                .limit(20)
            ).all()
            groups.append(
                (
                    label,
                    f"/masterdata/{key}?q={qq}",
                    [(f"/masterdata/{key}/{r.id}", r.code, r.name) for r in rows],
                )
            )
    return render(
        templates,
        request,
        "search.html",
        {
            "page_title": "통합 검색",
            "search_q": q,
            "groups": groups,
            "total": sum(len(g[2]) for g in groups),
        },
    )


@router.get("/demo", response_class=HTMLResponse)
def demo(request: Request) -> Response:
    return render(templates, request, "demo.html", {"page_title": "화면 견본"})


@router.post("/demo/toast", response_class=HTMLResponse)
def demo_toast(request: Request) -> Response:
    return render(
        templates,
        request,
        "demo.html",
        {"page_title": "화면 견본"},
        block="toast_demo",
        toast="저장했어요",
    )


@router.post("/demo/error")
def demo_error() -> Response:
    raise BusinessError(
        "확정할 수 없어요: 디자인 컨펌이 안 됐어요.", "디자인 컨펌을 먼저 받아 주세요."
    )
