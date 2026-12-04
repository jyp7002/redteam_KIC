"""표준 지표 → XBRL 태그 매핑표 (우선순위 순). 기업마다 쓰는 태그가 달라 여러 후보를 둡니다.

매핑에 없는 지표는 xbrl_facts 도구의 concept 검색으로 기업 고유 태그를 찾을 수 있고,
그래도 없으면 Agent 는 틀린 판정 대신 '검증 불가'를 냅니다 (기획서 ⑥ 리스크 대응).
"""
from __future__ import annotations

METRICS: dict[str, dict] = {
    "revenue": {"ko": "매출", "tags": ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
                                      "RevenueFromContractWithCustomerIncludingAssessedTax"]},
    "cost_of_revenue": {"ko": "매출원가", "tags": ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold"]},
    "gross_profit": {"ko": "매출총이익", "tags": ["GrossProfit"]},
    "operating_income": {"ko": "영업이익", "tags": ["OperatingIncomeLoss"]},
    "pretax_income": {"ko": "세전이익", "tags": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"]},
    "net_income": {"ko": "순이익", "tags": ["NetIncomeLoss", "ProfitLoss"]},
    "eps_diluted": {"ko": "희석 EPS", "tags": ["EarningsPerShareDiluted"]},
    "rd_expense": {"ko": "연구개발비", "tags": ["ResearchAndDevelopmentExpense",
                                              "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost"]},
    "sga_expense": {"ko": "판매관리비", "tags": ["SellingGeneralAndAdministrativeExpense"]},
    "operating_cash_flow": {"ko": "영업현금흐름", "tags": ["NetCashProvidedByUsedInOperatingActivities"]},
    "capex": {"ko": "설비투자", "tags": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
                                          "PaymentsToAcquireOtherPropertyPlantAndEquipment"]},
    "cash": {"ko": "현금및현금성자산", "tags": ["CashAndCashEquivalentsAtCarryingValue"]},
    "marketable_securities": {"ko": "단기 유가증권", "tags": ["MarketableSecuritiesCurrent", "ShortTermInvestments",
                                                       "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
                                                       "DebtSecuritiesCurrent"]},
    "long_term_debt": {"ko": "장기부채", "tags": ["LongTermDebtNoncurrent", "LongTermDebt",
                                               "LongTermDebtAndCapitalLeaseObligations"]},
    "short_term_debt": {"ko": "단기부채", "tags": ["LongTermDebtCurrent", "DebtCurrent", "ShortTermBorrowings",
                                                "LongTermDebtAndCapitalLeaseObligationsCurrent"]},
    "total_assets": {"ko": "총자산", "tags": ["Assets"]},
    "total_liabilities": {"ko": "총부채", "tags": ["Liabilities"]},
    "equity": {"ko": "자기자본", "tags": ["StockholdersEquity",
                                       "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]},
    "inventory": {"ko": "재고자산", "tags": ["InventoryNet", "InventoryNetOfAllowancesCustomerAdvancesAndProgressBillings"]},
    "accounts_receivable": {"ko": "매출채권", "tags": ["AccountsReceivableNetCurrent"]},
    "shares_diluted": {"ko": "희석 주식수", "tags": ["WeightedAverageNumberOfDilutedSharesOutstanding"]},
    "buybacks": {"ko": "자사주 매입", "tags": ["PaymentsForRepurchaseOfCommonStock"]},
    "dividends_paid": {"ko": "배당금 지급", "tags": ["PaymentsOfDividends", "PaymentsOfDividendsCommonStock"]},
}

# 태그가 없는 기간에만 두 지표의 차이로 계산해 채우는 지표 (결과에 '계산값'으로 표시)
DERIVED: dict[str, tuple[str, str, str]] = {
    "gross_profit": ("revenue", "cost_of_revenue", "매출총이익 태그가 없어 매출 − 매출원가로 계산"),
}

# 이름만 보고 쓰면 틀리기 쉬운 태그의 정의 (조회 결과에 함께 표시)
TAG_NOTES: dict[str, str] = {
    "LongTermDebt": "XBRL 정의상 1년 내 만기분(유동성 장기부채)을 포함한 차입금 총액입니다. short_term_debt 와 더하면 중복 계산됩니다.",
    "LongTermDebtAndCapitalLeaseObligations": "비유동 차입금에 금융리스 부채가 포함된 값입니다.",
    "ProfitLoss": "비지배지분 귀속분을 포함한 순이익입니다.",
    "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost": "인수한 진행 중 연구개발(IPR&D) 비용을 뺀 연구개발비입니다.",
}

ALL_TAGS: set[str] = {t for m in METRICS.values() for t in m["tags"]}
TAG_TO_METRIC: dict[str, str] = {t: k for k, m in METRICS.items() for t in m["tags"]}
