"""역할 체계 (12/18): 업무 역할 + 리더 역할(승인·결정만, 따로 준다) + 조회 역할

plan/역할 체계 검토.md 6장 결정:
- 업무: 영업 · 디자인 · 목형 · 출력 · 생산관리 · 생산현장 · 생산출하 · 관리 · 재무
- 리더: 영업리더 · 디자인리더 · 생산리더 · 생산현장리더 · 관리리더 · 재무리더
- 조회: 영업조회 · 디자인조회 · 생산조회 · 관리조회 · 재무조회 (다른 부서 메뉴는 이것으로)
- 원지·원단 발주 = 영업, 입고 = 생산관리. 관리 = 부자재·부속품 구매 + 설비 관리
- 협력사 등록 = 영업·관리, 창고 = 생산관리, 매입·외주 정산 = 발주한 쪽
- 확정 해제 = 디자인리더, 월 마감 잠금·해제 = 재무리더, 부자재 발주 조정 승인 = 관리리더
- 박·수지판 발주 = 디자인·영업 (추가 역할 없앰), 생산 변경 승인 = 생산리더 (추가 역할 없앰)
- 단가·원가 열은 조회 역할에 주지 않는다 (단가 = 영업·생산관리·관리·재무, 원가 = 재무)
- 없애는 역할: 구매/외주·원지·원단 구매·부자재·부속품 구매·박·수지판 발주·생산 변경 승인
- 정산서 종류: purchase → sheet(원지·원단·구매품) / sub(부자재·부속품)

코드가 1:1로 맞는 역할은 코드를 두고 이름만 바꾼다.

Revision ID: d3b8f6a2c4e7
Revises: c9a4e2b7d1f3
Create Date: 2026-12-18 20:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd3b8f6a2c4e7'
down_revision: Union[str, Sequence[str], None] = 'c9a4e2b7d1f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

M = "masterdata.view"

# code: (이름, 정렬, 설명, 권한)
ROLES: dict[str, tuple[str, int, str, tuple[str, ...]]] = {
    # ---------------------------------------------------------------- 업무
    "sales": ("영업", 10, "견적·수주·디자인 의뢰, 완제품·원지·원단 품목·공정, 원지·원단·박·수지판 발주", (
        M, "data.price", "sales.view", "sales.quote.edit", "sales.order.edit",
        "sales.order.confirm", "sales.request.edit", "sales.design.confirm", "sales.invoice.edit",
        "sales.order.purchase", "masterdata.item.edit", "masterdata.item.sheet",
        "masterdata.routing.edit", "masterdata.party.edit", "masterdata.sheet_price.edit",
        "masterdata.rate.outsource", "masterdata.tooling.plate", "masterdata.asset.plate",
        "production.plate.foil", "production.plate.resin", "production.job.view",
        "purchase.preorder", "purchase.sheet.order", "purchase.sheet.view",
        "purchase.reply.proxy", "costing.settle.sheet", "costing.settle.view",
    )),
    "design": ("디자인", 20, "디자인 의뢰 접수·작업·검토, 인쇄 사양 확정, 합판 구성, 박·수지판 발주", (
        M, "design.view", "sales.request.accept", "sales.design.edit", "sales.design.review",
        "sales.design.confirm", "sales.design.output", "masterdata.print.confirm",
        "masterdata.blank.confirm", "masterdata.layout.edit", "masterdata.asset.edit",
        "masterdata.asset.plate", "production.die.order", "production.prep.edit",
        "production.job.view", "production.plate.foil", "production.plate.resin",
    )),
    "design_die": ("목형", 24, "칼사이즈 확정, 합판 구성, 목형 단가·발주·입고", (
        M, "design.view", "masterdata.asset.edit", "masterdata.blank.confirm",
        "masterdata.layout.edit", "masterdata.tooling.die", "production.die.order",
        "production.job.view", "production.prep.edit",
    )),
    "design_output": ("출력", 25, "소부 처리, 교정지 번호·별색·CIP", (
        M, "design.view", "production.plate.edit", "sales.design.output",
    )),
    "planning": ("생산관리", 30, "Job·작업계획, 공정 조정 요청, 외주 발주, 원지·원단 입고, 창고", (
        M, "data.price", "production.job.view", "production.floor.view", "production.plan.edit",
        "production.prep.edit", "production.plate.remake", "masterdata.routing.adjust",
        "masterdata.process.edit", "masterdata.item.confirm", "masterdata.asset.edit",
        "masterdata.equipment.log", "masterdata.warehouse.edit", "outsource.edit",
        "outsource.view", "purchase.sheet.receive", "purchase.sheet.view",
        "purchase.reply.proxy", "mes.move.receive",
        "mes.result.edit", "shipping.stock.move", "shipping.view", "sales.order.release",
        "costing.settle.outsource", "costing.settle.view",
    )),
    "floor": ("생산현장", 40, "실적 입력, 사내 반입, 재소부 요청, 설비 점검·수리 기록", (
        M, "masterdata.equipment.log", "mes.move.receive", "mes.result.edit",
        "production.floor.view", "production.job.view", "production.plate.remake",
    )),
    "shipping": ("생산출하", 48, "출하·적재·출하 확정, 재고 이동, 입고 처리", (
        M, "shipping.edit", "shipping.stock.move", "shipping.view", "mes.move.receive",
        "purchase.receive", "purchase.view",
    )),
    "management": ("관리", 60, "부자재·부속품 구매(발주·입고·재고·품목·단가), 협력사, 설비 관리", (
        M, "data.price", "purchase.sub.order", "purchase.sub.receive", "purchase.sub.view",
        "purchase.reply.proxy", "masterdata.item.sub", "masterdata.price.edit",
        "masterdata.party.edit", "masterdata.equipment.edit", "masterdata.equipment.log",
        "costing.settle.sub", "costing.settle.view",
    )),
    "finance": ("재무", 70, "원가·손익, 정산 조회, 월 마감 조회", (
        M, "data.price", "data.cost", "costing.view", "costing.settle.view",
        "costing.close.view",
    )),
    # ---------------------------------------------------------------- 리더 (업무 역할과 같이 준다)
    "sales_lead": ("영업리더", 15, "리더: 품목 제품명 변경, 생산 확정 수동 실행, 무산 비용 결정", (
        M, "masterdata.item.rename", "sales.order.release", "production.cost.decide",
    )),
    "design_lead": ("디자인리더", 18, "리더: 인쇄 사양·칼사이즈 확정 해제", (
        M, "design.view", "masterdata.design.unconfirm",
    )),
    "production_lead": ("생산리더", 28, "리더: 생산 확정 뒤 변경 승인 (수량·납기·라인 취소·공정)", (
        M, "production.job.view", "production.change.approve",
    )),
    "floor_lead": ("생산현장리더", 45, "리더: 작업계획 기계 배정·순서 (담당 공정)", (
        M, "mes.result.edit", "production.equipment.assign", "production.floor.view",
        "production.job.view",
    )),
    "management_lead": ("관리리더", 58, "리더: 부자재·부속품 발주 조정 승인", (
        M, "purchase.sub.view", "purchase.sub.adjust",
    )),
    "finance_lead": ("재무리더", 68, "리더: 월 마감 잠금·잠금 해제, 무산 비용 결정", (
        M, "costing.close", "costing.close.view", "production.cost.decide",
    )),
    # ---------------------------------------------------------------- 조회 (다른 부서 메뉴)
    "view_sales": ("영업조회", 200, "조회: 견적·수주·원지·원단 발주", (
        M, "sales.view", "purchase.sheet.view",
    )),
    "view_design": ("디자인조회", 210, "조회: 디자인 의뢰·작업·대장·목형·출력", (M, "design.view")),
    "view_production": ("생산조회", 220, "조회: Job·작업계획·생산현장·외주·출하·재고", (
        M, "production.job.view", "production.floor.view", "outsource.view", "shipping.view",
    )),
    "view_management": ("관리조회", 230, "조회: 부자재·부속품 발주·입고·재고, 설비", (
        M, "purchase.sub.view",
    )),
    "view_finance": ("재무조회", 240, "조회: 원가·손익·정산·월 마감 (원가 열 제외)", (
        M, "costing.view", "costing.settle.view", "costing.close.view",
    )),
}
DROPPED = ("purchasing", "purchase_sheet", "purchase_sub", "design_plate", "production_change")


def _exec(sql: str, **kw) -> None:
    op.execute(sa.text(sql).bindparams(**kw))


def upgrade() -> None:
    for code in DROPPED:
        _exec("DELETE FROM user_role WHERE role_code = :c", c=code)
        _exec("DELETE FROM role_permission WHERE role_code = :c", c=code)
        _exec("DELETE FROM role WHERE code = :c", c=code)
    for code, (name, sort, desc, perms) in ROLES.items():
        _exec(
            "INSERT INTO role (code, name, scope, description, sort_order, is_active) "
            "VALUES (:c, :n, 'erp', :d, :s, true) "
            "ON CONFLICT (code) DO UPDATE SET name = :n, description = :d, sort_order = :s, "
            "is_active = true",
            c=code, n=name, d=desc, s=sort,
        )
        _exec("DELETE FROM role_permission WHERE role_code = :c", c=code)
        for p in perms:
            _exec(
                "INSERT INTO role_permission (role_code, permission) VALUES (:c, :p)",
                c=code, p=p,
            )
    # 정산서 종류: 매입을 발주한 쪽으로 (지금 있는 매입 정산서는 원지·원단으로 둔다)
    op.drop_constraint(op.f("ck_settlement_kind"), "settlement", type_="check")
    op.execute("UPDATE settlement SET kind = 'sheet' WHERE kind = 'purchase'")
    op.create_check_constraint("kind", "settlement", "kind IN ('sheet', 'sub', 'outsource')")


def downgrade() -> None:
    """역할 권한은 되돌리지 않는다 (없앤 역할은 다시 만들어야 한다). 정산서 종류만 되돌린다."""
    op.drop_constraint(op.f("ck_settlement_kind"), "settlement", type_="check")
    op.execute("UPDATE settlement SET kind = 'purchase' WHERE kind IN ('sheet', 'sub')")
    op.create_check_constraint("kind", "settlement", "kind IN ('purchase', 'outsource')")
    for code in ("design_lead", "production_lead", "management_lead", "finance_lead",
                 "view_sales", "view_design", "view_production", "view_management",
                 "view_finance"):
        _exec("DELETE FROM user_role WHERE role_code = :c", c=code)
        _exec("DELETE FROM role_permission WHERE role_code = :c", c=code)
        _exec("DELETE FROM role WHERE code = :c", c=code)
