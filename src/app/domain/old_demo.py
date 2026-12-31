"""옛 데모 (12/31까지 seed-demo가 넣던 것): 고객 00105 …, 옛 코드·옛 견적 줄.

명령(seed-demo)은 새 데모(app.domain.demo)를 넣는다. 이 묶음은 시험만 쓰고, 옛 견적 줄을 없애는
10단계 때 함께 지운다.
"""

from sqlalchemy.orm import Session


def seed_old_demo(db: Session, master: bool = False) -> list[str]:
    from app.domain.costing.demo import seed_costing_demo
    from app.domain.masterdata.catalog_demo import seed_catalog_demo
    from app.domain.masterdata.demo import seed_demo
    from app.domain.mes.demo import seed_mes_demo
    from app.domain.production.demo import seed_production_demo
    from app.domain.production.plan_demo import seed_equipment_demo, seed_planning_demo
    from app.domain.progress.demo import seed_progress_demo
    from app.domain.progress.recent_demo import seed_recent_demo
    from app.domain.sales.demo import seed_product_demo, seed_sales_demo

    log = seed_demo(db)
    if master:  # 기준정보만: 품목 확정·판 구성 확정·디자인 버전·인쇄기
        log += seed_product_demo(db) + seed_equipment_demo(db)
        return log + seed_catalog_demo(db)  # 고객 3곳·생산 유형·판 구성 모양 (12/17)
    log += seed_sales_demo(db)  # 기준정보가 이미 있어도 견적·발주서가 없으면 넣는다
    log += seed_production_demo(db)  # 발주서 확정 → Job·발주 (M3)
    log += seed_planning_demo(db)  # 인쇄기·작업지시·인쇄 계획 (M4)
    log += seed_mes_demo(db)  # 외주 발주 (M5)
    log += seed_costing_demo(db)  # 두 번째 발주서 끝까지 → 출하·정산 (M6)
    log += seed_catalog_demo(db)  # 고객 3곳·생산 유형·판 구성 모양 (12/17), 데모 흐름 뒤에
    log += seed_progress_demo(db)  # 식품·전자 견적·발주서 단계별 3건씩 (12/18, 진행 현황)
    log += seed_recent_demo(db)  # 발주서 비고·게시판·생산 뒤 리비전 (12/26)
    return log
