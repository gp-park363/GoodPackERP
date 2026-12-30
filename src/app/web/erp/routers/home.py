"""홈(현황 대시보드), 확인할 일, 통합 검색, 화면 견본."""

from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.auth.permissions import ADMIN_SETTINGS
from app.core.auth.service import AuthInfo
from app.core.errors import BusinessError
from app.domain.board import service as board_svc
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import rules
from app.domain.masterdata import service as md_svc
from app.domain.masterdata.models import Customer, Item, Layout, Partner
from app.domain.material import permissions as mat_perm
from app.domain.material import service as mat_svc
from app.domain.production import permissions as prod_perm
from app.domain.production import service as prod_svc
from app.domain.sales import permissions as sales_perm
from app.domain.sales import service as sales_svc
from app.domain.sales.models import Design, Quote, SalesOrder
from app.web.erp import home_sample as sample
from app.web.erp import stats
from app.web.erp.landing import landing
from app.web.erp.routers.masters import require_perm
from app.web.erp.templating import templates
from app.web.shared.auth import current_auth, require
from app.web.shared.deps import DB
from app.web.shared.templating import render

router = APIRouter()


@router.get("/ui/stats/menu", response_class=HTMLResponse)
def ui_menu_stats(
    request: Request, db: DB, m: str = "", auth: AuthInfo = Depends(current_auth)
) -> Response:
    """화면 v2 대메뉴 지표 (제목 줄). 화면을 그린 뒤 따로 불러온다."""
    rows = stats.menu_stats(db, m, auth.can)
    return templates.TemplateResponse(request, "_ui_stats.html", {"kind": "menu", "stats": rows})


@router.get("/ui/stats/tab", response_class=HTMLResponse)
def ui_tab_stats(
    request: Request, db: DB, t: str = "", auth: AuthInfo = Depends(current_auth)
) -> Response:
    """화면 v2 탭 지표 (탭 줄 오른쪽). 나머지 쿼리는 지금 목록 필터 (고른 지표 표시)."""
    query = {k: v for k, v in request.query_params.items() if k != "t"}
    rows = stats.tab_stats(db, t, query, auth.can, auth.user_id)
    if stats.in_list(t):  # 상태는 목록 위 필터에, 탭 줄에는 주의 지표만 (12/28)
        rows = [r for r in rows if r.group == "flag"]
    return templates.TemplateResponse(request, "_ui_stats.html", {"kind": "tab", "stats": rows})


@router.get("/")
def home(request: Request, db: DB, auth: AuthInfo = Depends(current_auth)) -> Response:
    """접속 주소: 진행 현황으로. 로그인이 남은 현장 사용자의 휴대폰은 실적 입력으로 (12/21).

    화면 안에서 눌러 온 것(Referer 있음)은 늘 진행 현황."""
    to = "/progress" if "referer" in request.headers else landing(request, db, auth.user_id)
    return RedirectResponse(to, status_code=303)


@router.get("/demo/dashboard", response_class=HTMLResponse)
def sample_dashboard(
    request: Request, _auth: AuthInfo = Depends(require(ADMIN_SETTINGS))
) -> Response:
    """옛 통합 현황 (샘플 값). 12/21 메뉴에서 빼고 화면 견본으로만 남긴다."""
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
            for lay in db.scalars(select(Layout).where(Layout.status == "draft"))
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
            "sales": (
                sales_svc.todo(db)
                if auth.can_any(sales_perm.VIEW, sales_perm.DESIGN_VIEW)
                else None
            ),
            "can_sales": auth.can(sales_perm.VIEW),
            "can_design": auth.can(sales_perm.DESIGN_VIEW),
            "design_alert": lambda d: sales_svc.design_alert(db, d),
            "purchase": mat_svc.todo(db) if auth.can(mat_perm.VIEW) else None,
            "late_jobs": prod_svc.late_jobs(db) if auth.can(prod_perm.JOB_VIEW) else [],
            "can_confirm_layout": auth.can(md_perm.LAYOUT_EDIT),
            "rules": rules,
            # 게시판 (12/25): 내 부서로 온 열린 변경 요청
            "board_open": board_svc.rows(
                db,
                board_svc.listing(
                    db,
                    auth.user_id,
                    board_svc.Filter(view="mine", category="change", status="open"),
                ),
            ),
        },
    )


def _sales_search(
    db: Session, like: str, qq: str, auth: AuthInfo
) -> list[tuple[str, str, list[tuple[str, str, str]]]]:
    """통합 검색: 고객 발주(번호·고객 발주서 번호)·견적 (영업 조회)·디자인 번호 (디자인 조회)."""
    orders = db.scalars(
        select(SalesOrder)
        .where(or_(SalesOrder.code.ilike(like), SalesOrder.customer_po.ilike(like)))
        .order_by(SalesOrder.id.desc())
        .limit(20)
    ).unique()
    quotes_ = db.scalars(
        select(Quote).where(Quote.code.ilike(like)).order_by(Quote.id.desc()).limit(20)
    ).unique()
    designs = db.scalars(
        select(Design).where(Design.code.ilike(like)).order_by(Design.code).limit(20)
    ).unique()
    out = [
        (
            "고객 발주",
            f"/sales/orders?q={qq}&status=all",
            [(f"/sales/orders/{o.id}", o.code, o.customer.name) for o in orders],
        ),
        (
            "견적",
            f"/sales/quotes?q={qq}",
            [(f"/sales/quotes/{x.id}", x.code, x.customer.name) for x in quotes_],
        ),
        (
            "디자인",
            f"/sales/designs?q={qq}&view=all",
            [(f"/sales/designs/{d.id}", d.code, d.item.name) for d in designs],
        ),
    ]
    sales, design = auth.can(sales_perm.VIEW), auth.can(sales_perm.DESIGN_VIEW)
    return [g for g in out if (design if g[0] == "디자인" else sales)]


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
            .where(
                or_(
                    Item.code.ilike(like),
                    Item.name.ilike(like),
                    Item.customer_id.in_(select(Customer.id).where(Customer.name.ilike(like))),
                )
            )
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
                "판 구성",
                f"/masterdata/layouts?q={qq}",
                [(f"/masterdata/layouts/{x.id}", x.code, x.name) for x in lays],
            )
        )
        groups += _sales_search(db, like, qq, auth)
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
