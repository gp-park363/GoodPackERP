"""FastAPI 앱 ①: 내부 ERP (사내망 전용)."""

from app.web.erp.landing import landing
from app.web.erp.routers import (
    activity,
    admin,
    admin_docs,
    admin_system,
    announcements,
    asset_moves,
    board,
    change_costs,
    changes,
    codes,
    costing,
    customers,
    design_dept,
    design_files,
    designs,
    die_files,
    dielines,
    equipment,
    home,
    items,
    jobs,
    layouts,
    masters,
    mes,
    order_status,
    orders,
    planning,
    prod_orders,
    production_progress,
    progress,
    purchase,
    quote_items,
    quote_sheet,
    quotes,
    release,
    requests,
    reviews,
    shipping,
    stock,
    tooling,
    warehouses,
)
from app.web.erp.templating import templates
from app.web.shared.app_factory import create_base_app
from app.web.shared.auth_routes import make_auth_router
from app.web.shared.go_routes import make_go_router
from app.web.shared.me_routes import make_me_router
from app.web.shared.notice_routes import make_notice_router

app = create_base_app("좋은상자 ERP", "erp")
app.include_router(make_auth_router("erp", templates, "좋은상자 ERP", landing=landing))
app.include_router(make_me_router("erp", templates, landing=landing))  # 내 정보 (12/21)
app.include_router(make_notice_router("erp", templates))  # 받은 알림 (12/21)
app.include_router(make_go_router())  # 바로채널 바로가기 (12/22)
app.include_router(home.router)
app.include_router(progress.router)  # 진행 현황 (12/18, 로그인 첫 화면)
app.include_router(activity.router)
app.include_router(admin.router)
app.include_router(announcements.router)  # 관리 › 공지 (12/22)
app.include_router(admin_docs.router)  # 문서 조회·기록 조회 (12/21)
app.include_router(admin_system.router)  # 시스템 현황·오류 기록 (12/23)
# 품목·판 구성은 /masterdata/{key} 공통 화면보다 먼저 등록한다 (경로 우선순위)
app.include_router(items.router)
app.include_router(codes.router)  # 코드표 (masters보다 먼저)
app.include_router(customers.router)  # 고객 상세의 담당·납품 주소·계좌 (masters보다 먼저)
app.include_router(warehouses.router)  # 창고 상세의 위치 (masters보다 먼저)
app.include_router(layouts.router)
app.include_router(masters.router)
app.include_router(quote_sheet.router)  # 견적 등록·견적 시트 (12/29 2단계, quotes보다 먼저)
app.include_router(quotes.router)
app.include_router(quote_items.router)  # 영업 › 견적품 (12/15)
app.include_router(design_files.router)  # /sales/designs·requests/{id}/files 가 {action}보다 먼저
app.include_router(die_files.router)
app.include_router(requests.router)
app.include_router(designs.router)
app.include_router(design_dept.router)
app.include_router(dielines.router)
app.include_router(order_status.router)  # 영업 › 발주서로 만든 일 현황 (12/30)
app.include_router(orders.router)
app.include_router(release.router)
app.include_router(reviews.router)
app.include_router(change_costs.router)
app.include_router(tooling.router)  # 영업 › 박·수지판 발주 (12/17)
app.include_router(asset_moves.router)  # 금형·판 사급 출고·반납 (12/17)
app.include_router(jobs.router)
app.include_router(prod_orders.router)  # 생산 › 생산 오더 (12/31, 4-2)
app.include_router(production_progress.router)  # 생산 › 진행 현황 (12/23)
app.include_router(board.router)  # 게시판 (12/25)
app.include_router(changes.router)  # 생산 변경 승인 (12/18)
app.include_router(equipment.router)
app.include_router(planning.router)
app.include_router(purchase.router)
app.include_router(purchase.sales_router)  # 영업 › 원지·원단 발주
app.include_router(mes.router)
app.include_router(shipping.router)
app.include_router(stock.router)
app.include_router(costing.router)
