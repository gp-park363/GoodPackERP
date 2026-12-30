"""기준정보 권한 코드. 역할별 부여는 DB role_permission (기준정보 분석 4.8 작성·확인 부서 제안)."""

from app.core.auth.permissions import define

G = "기준정보"

CODE_EDIT = define("masterdata.code.edit", "코드표 등록·수정", G)
PARTY_EDIT = define("masterdata.party.edit", "거래처·협력사 등록·수정", G)
ITEM_EDIT = define("masterdata.item.edit", "완제품·구성품 등록·수정 (영업)", G)
# 품목 분류별 수정 (12/18 역할 체계): 원지·원단 = 영업, 부자재·부속품 = 관리
ITEM_SHEET = define("masterdata.item.sheet", "원지·원단 품목 등록·수정 (영업)", G)
ITEM_SUB = define("masterdata.item.sub", "부자재·부속품 품목 등록·수정 (관리)", G)
ITEM_PERM = {
    "F": ITEM_EDIT,
    "I": ITEM_EDIT,
    "P": ITEM_SHEET,
    "S": ITEM_SHEET,
    "R": ITEM_SUB,
    "A": ITEM_SUB,
}
ITEM_ANY = (ITEM_EDIT, ITEM_SHEET, ITEM_SUB)
ITEM_RENAME = define(
    "masterdata.item.rename", "고객 발주 확정된 품목의 제품명 변경 (영업 팀장, 변경 검토 2.10)", G
)
ROUTING_EDIT = define("masterdata.routing.edit", "공정 등록·수정 (공정 추가·삭제 포함, 영업)", G)
ROUTING_ADJUST = define(
    "masterdata.routing.adjust",
    "제품 공정 정보 조정: 사내/외주·외주처·세부 공정·순서 (생산관리, 영업 승인)",
    G,
)
PROCESS_EDIT = define(
    "masterdata.process.edit", "공정·세부 공정·공정 소모 자재 등록·수정 (생산관리)", G
)
# 단가 관리 (12/26): 부자재·설비를 뺀 모든 단가는 영업 › 단가 관리에서 영업이 관리한다
RATE_INHOUSE = define("masterdata.rate.inhouse", "사내 공정 단가 등록·수정 (영업)", G)
RATE_OUTSOURCE = define(
    "masterdata.rate.outsource", "외주 단가 (공정별 외주처 단가) 등록·수정 (영업)", G
)
TOOLING_DIE = define("masterdata.tooling.die", "목형 단가 등록·수정 (영업)", G)
TOOLING_PLATE = define(
    "masterdata.tooling.plate", "박·형압판·수지판·준비비 단가 등록·수정 (영업)", G
)
PRICE_EDIT = define("masterdata.price.edit", "부자재 구매 단가 등록·수정 (관리)", G)
ACCESSORY_PRICE = define("masterdata.price.accessory", "부속품 구매 단가 등록·수정 (영업)", G)
SHEET_PRICE_EDIT = define(
    "masterdata.sheet_price.edit", "원지·원단 표준 단가 등록·수정 (영업, 12/14)", G
)
PRINT_CONFIRM = define("masterdata.print.confirm", "인쇄 사양(방식·도수) 확정 (디자인실)", G)
BLANK_CONFIRM = define("masterdata.blank.confirm", "칼사이즈 확정 (목형실)", G)
# 확정 해제 (12/18): 디자인리더는 전부, 디자인·목형은 자기가 확정한 것만 (확정 권한으로)
DESIGN_UNCONFIRM = define(
    "masterdata.design.unconfirm", "인쇄 사양·칼사이즈 확정 해제 전체 (디자인리더)", G
)
LAYOUT_EDIT = define("masterdata.layout.edit", "판 구성 작성·확정 (디자인부)", G)
ASSET_EDIT = define("masterdata.asset.edit", "금형·판 자산, 인쇄기·설비 등록·수정", G)
ASSET_PLATE = define("masterdata.asset.plate", "박·수지판 대장 등록·수정 (영업·디자인)", G)
WAREHOUSE_EDIT = define("masterdata.warehouse.edit", "창고·위치 등록·수정", G)
VIEW = define("masterdata.view", "기준정보 조회", G)
EQUIPMENT_EDIT = define("masterdata.equipment.edit", "설비 대장 등록·수정 (설비 정보, 관리부)", G)
EQUIPMENT_LOG = define("masterdata.equipment.log", "설비 점검·수리·고장 이력 기록", G)
