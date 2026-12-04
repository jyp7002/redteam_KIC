"""스냅샷 없이 도는 단위 테스트: 회계 기간, 계산기 규칙, 인용 대조, 공시 분할, BM25."""
import sqlite3

import pytest

from redline import fiscal, store
from redline.index.bm25 import BM25, tokenize
from redline.index.hybrid import Searcher
from redline.sec import parse
from redline.tools import ToolContext, ToolError, facts
from redline.tools.calc import calc
from redline.tools.text import match_quote


# ── 회계 기간 ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("end,fye,fy,q", [
    ("2026-01-25", "0131", 2026, 4),   # NVDA: 1월 말 종료, 52/53주
    ("2025-04-27", "0131", 2026, 1),
    ("2025-10-26", "0131", 2026, 3),
    ("2025-09-30", "0630", 2026, 1),   # MSFT: 6월 종료
    ("2026-06-30", "0630", 2026, 4),
    ("2026-01-25", "1026", 2026, 1),   # AMAT: 10월 종료
    ("2024-10-27", "1026", 2024, 4),
    ("2025-03-31", "1231", 2025, 1),
    ("2026-01-03", "1231", 2025, 4),   # 12월 결산이지만 1월 초에 끝나는 53주 회계
    ("2025-12-28", "0103", 2025, 4),   # J&J: 등록된 결산일이 1월 초여도 12월 말에 끝난 해는 그 해의 회계연도
    ("2027-01-03", "0103", 2026, 4),
    ("2025-09-28", "0103", 2025, 3),
])
def test_fiscal_year_and_quarter(end, fye, fy, q):
    assert fiscal.fiscal_year(end, fye) == fy
    assert fiscal.fiscal_quarter(end, fye) == q


def test_duration_kind_and_labels():
    assert fiscal.duration_kind("2025-01-27", "2026-01-25") == "FY"
    assert fiscal.duration_kind("2025-04-28", "2025-07-27") == "Q"
    assert fiscal.duration_kind("2025-01-27", "2025-07-27") == "6M"
    assert fiscal.duration_kind(None, "2026-01-25") == "instant"
    assert fiscal.period_label("2025-04-28", "2025-07-27", "0131") == "FY2026 Q2"
    assert fiscal.filing_label("10-Q", "2026-07-26", "0131") == "FY2027Q2"
    assert fiscal.filing_label("10-K", "2025-10-26", "1026") == "FY2025"


# ── 계산기 ───────────────────────────────────────────────────────────────────
@pytest.fixture()
def ctx(tmp_path):
    con = store.connect(tmp_path / "c.db")
    con.execute("INSERT INTO companies VALUES (1,'ACME','Acme Corp','3674','Semis','1231','target')")
    rows = [  # fact_id, concept, start, end, val, filed
        (1, "Revenues", "2024-01-01", "2024-12-31", 1000.0, "2025-02-01"),
        (2, "Revenues", "2025-01-01", "2025-12-31", 1220.0, "2026-02-01"),
        (3, "Revenues", "2025-10-01", "2025-12-31", 330.0, "2026-02-01"),
        (4, "OperatingIncomeLoss", "2025-01-01", "2025-12-31", 210.0, "2026-02-01"),
        (5, "Assets", None, "2025-12-31", 5000.0, "2026-02-01"),
        (6, "Revenues", "2026-01-01", "2026-12-31", 1500.0, "2027-02-01"),
    ]
    for fid, concept, s, e, v, filed in rows:
        con.execute("INSERT INTO facts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (fid, 1, "us-gaap", concept, "USD", s, e, v, "acc", 2025, "FY", "10-K", filed, None))
    con.commit()
    return ToolContext(con, Searcher(con, use_embeddings=False), "ACME", "2026-06-30")


def ref(name, fid):
    return {"name": name, "ref": f"F{fid}", "value": 0, "unit": "-", "note": ""}


def lit(name, value, unit):
    return {"name": name, "ref": "", "value": value, "unit": unit, "note": "메모"}


def test_calc_pct_change_and_margin(ctx):
    r = calc(ctx, "성장률", "pct_change(a, b)", [ref("a", 2), ref("b", 1)])
    assert r["result"] == pytest.approx(22.0) and r["unit"] == "percent"
    m = calc(ctx, "영업이익률", "pct_of(oi, rev)", [ref("oi", 4), ref("rev", 2)])
    assert m["result"] == pytest.approx(17.213115, abs=1e-5)
    # 계산 결과를 다음 계산의 피연산자로
    d = calc(ctx, "주장과의 차이", "pp_diff(claimed, actual)", [lit("claimed", 19.2, "percent"),
                                                         {"name": "actual", "ref": m["calc_id"], "value": 0, "unit": "-", "note": ""}])
    assert d["unit"] == "pp" and d["result"] == pytest.approx(1.986885, abs=1e-5)


def test_calc_blocks_period_mismatch(ctx):
    with pytest.raises(ToolError, match="기간 불일치"):
        calc(ctx, "분기 vs 연간", "pct_change(q, fy)", [ref("q", 3), ref("fy", 1)])
    with pytest.raises(ToolError, match="기간 불일치"):
        calc(ctx, "분기 ÷ 연간", "q / fy", [ref("q", 3), ref("fy", 2)])
    with pytest.raises(ToolError, match="기간 불일치"):
        calc(ctx, "흐름 + 잔액", "fy + bs", [ref("fy", 2), ref("bs", 5)])


def test_calc_blocks_unit_mismatch_and_scales_literals(ctx):
    with pytest.raises(ToolError, match="단위 불일치"):
        calc(ctx, "USD - %", "a - b", [ref("a", 2), lit("b", 22, "percent")])
    r = calc(ctx, "백만 단위 주장값", "a - b", [ref("a", 2), lit("b", 0.00122, "USD_millions")])
    assert r["result"] == pytest.approx(0.0)


def test_calc_blocks_facts_after_as_of(ctx):
    with pytest.raises(ToolError, match="기준일"):
        calc(ctx, "미래 값", "a * 1", [ref("a", 6)])


def test_find_value_diagnoses_period_and_unit_confusion(ctx):
    from redline.tools.facts import xbrl_facts
    # 메모가 '연간 매출 330'이라고 썼다면: 330 은 4분기 값
    r = xbrl_facts(ctx, "ACME", "revenue", "FY", 2, "", find_value=330)
    assert [(m["period"], m["match"]) for m in r["value_matches"]] == [("FY2025 Q4", "값이 일치")]
    # 1,000배 어긋난 값은 단위 오류 후보로
    r = xbrl_facts(ctx, "ACME", "revenue", "FY", 2, "", find_value=1.22)
    assert r["value_matches"][0]["period"] == "FY2025" and "1,000배" in r["value_matches"][0]["match"]
    # 기준일 이후 접수된 값(FY2026 1500)은 후보에 나오지 않음
    assert xbrl_facts(ctx, "ACME", "revenue", "FY", 2, "", find_value=1500)["value_matches"] == []


@pytest.mark.parametrize("expr", ["__import__('os').system('x')", "a.real", "a if a else b", "[a][0]", "lambda: a",
                                   "a ** 2", "open('x')", "a; b"])
def test_calc_rejects_arbitrary_code(ctx, expr):
    with pytest.raises(ToolError):
        calc(ctx, "x", expr, [ref("a", 2), ref("b", 1)])


# ── 인용 대조 ────────────────────────────────────────────────────────────────
TEXT = "For fiscal year 2026, sales to one direct customer represented 22% of total revenue and sales to another " \
       "direct customer represented 14% of total revenue, all of which were primarily attributable to the Compute & " \
       "Networking segment.\nTotal | $ 215,938 | $ 130,497"


def test_quote_exact_and_normalized():
    assert match_quote("sales to one direct customer represented 22% of total revenue", TEXT)["match"]
    assert match_quote("“Sales to one direct  customer represented 22 % of total revenue”", TEXT)["match"]
    assert match_quote("sales to one direct customer represented 22% ... attributable to the Compute & Networking segment", TEXT)["match"]
    assert match_quote("Total $215,938 $130,497", TEXT)["match"]            # 표의 구분선은 무시


def test_quote_rejects_altered_numbers_and_paraphrase():
    assert not match_quote("sales to one direct customer represented 32% of total revenue", TEXT)["match"]
    assert not match_quote("one customer made up 22 percent of revenue", TEXT)["match"]
    assert match_quote("22%", TEXT)["mode"] == "too_short"
    # 순서가 뒤바뀐 생략 인용은 불일치
    assert not match_quote("attributable to the Compute & Networking segment ... sales to one direct customer", TEXT)["match"]


# ── 공시 분할 ────────────────────────────────────────────────────────────────
HTML = """<html><body>
<div><table><tr><td>Item 1.</td><td>Business</td><td>3</td></tr><tr><td>Item 1A.</td><td>Risk Factors</td><td>9</td></tr></table></div>
<div style="font-weight:700">Item 1. Business</div>
<div>We design widgets. <span>Our customers include large enterprises.</span></div>
<div style="display:none">hidden xbrl text</div>
<div><span style="font-weight:bold">Item 1A. Risk Factors</span></div>
<div>Two customers accounted for 38% of total revenue (2024: 31%).</div>
<div><b>Item 7. Management's Discussion and Analysis</b></div>
<div>(In millions, except percentages)</div>
<table><tr><td></td><td>2025</td><td>2024</td></tr>
<tr><td>Revenue</td><td>$</td><td>1,220</td><td>$</td><td>1,000</td></tr>
<tr><td>Operating margin</td><td>17.2</td><td>%</td><td>15.0</td><td>%</td></tr></table>
<div>12</div>
</body></html>"""


def test_parse_sections_tables_and_hidden_text():
    blocks, sections, chunks = parse.parse_filing(HTML, "10-K")
    keys = [s.key for s in sections]
    assert keys == ["front", "1", "1A", "7"]
    text = "\n".join(c.text for c in chunks)
    assert "hidden xbrl text" not in text
    risk = next(c for c in chunks if c.section == "1A")
    assert "Two customers accounted for 38% of total revenue (2024: 31%)." in risk.text
    table = next(c for c in chunks if c.kind == "table" and c.section == "7")
    assert "(In millions, except percentages)" in table.text       # 단위 문구가 표와 함께 보존됨
    assert "Revenue | $1,220 | $1,000" in table.text               # '$' 셀이 숫자와 합쳐짐
    assert "Operating margin | 17.2% | 15.0%" in table.text
    assert all(b.text != "12" for b in blocks)                      # 쪽 번호 제거


def test_10q_parts_are_distinguished():
    html = "<html><body>" + "".join(f"<div><b>{h}</b></div><div>{'text ' * 30}</div>" for h in [
        "PART I", "Item 1. Financial Statements", "Item 2. MD&A", "PART II", "Item 1. Legal Proceedings",
        "Item 1A. Risk Factors"]) + "</body></html>"
    _, sections, _ = parse.parse_filing(html, "10-Q")
    assert [s.key for s in sections if s.key != "front"] == ["P1-1", "P1-2", "P2-1", "P2-1A"]


# ── BM25 ─────────────────────────────────────────────────────────────────────
def test_bm25_ranks_exact_terms():
    docs = ["Our customers include cloud providers.", "Two customers accounted for 38% of revenue.",
            "We face export control risks in China."]
    bm = BM25(docs)
    assert int(bm.scores("customer accounted 38% revenue").argmax()) == 1
    assert int(bm.scores("export controls China").argmax()) == 2
    assert tokenize("Customers' 1,220.5 revenues") == ["customer", "1220.5", "revenue"]


# ── 재무수치 계열 만들기 ────────────────────────────────────────────────
@pytest.fixture()
def series(tmp_path):
    """BETA: 태그 변경, 태그 없는 매출총이익, 위임장 수치, 반올림 재보고, 주당 값, 적자에서 출발한 증가율."""
    con = store.connect(tmp_path / "s.db")
    con.execute("INSERT INTO companies VALUES (1,'BETA','Beta Pharma','2834','Pharma','1231','target')")
    con.execute("INSERT INTO companies VALUES (2,'OLDP','Old Peer','2834','Pharma','1231','peer')")
    con.execute("INSERT INTO peers VALUES (1,2,1,1,'SIC 2834 일치')")
    Y = lambda y: (f"{y}-01-01", f"{y}-12-31")
    rows = [  # cik, concept, unit, start, end, val, form, filed
        (1, "Revenues", "USD", *Y(2024), 1000e6, "10-K", "2025-02-10"),
        (1, "Revenues", "USD", *Y(2025), 1200e6, "10-K", "2026-02-10"),
        (1, "CostOfGoodsAndServicesSold", "USD", *Y(2025), 240e6, "10-K", "2026-02-10"),
        (1, "NetIncomeLoss", "USD", *Y(2023), -50e6, "10-K", "2024-02-10"),
        (1, "NetIncomeLoss", "USD", *Y(2024), 300.4e6, "10-K", "2025-02-10"),
        (1, "NetIncomeLoss", "USD", *Y(2024), 300e6, "10-K", "2026-02-10"),          # 백만 단위로 다시 보고: 정정 아님
        (1, "NetIncomeLoss", "USD", *Y(2025), 400e6, "10-K", "2026-02-10"),
        (1, "NetIncomeLoss", "USD", *Y(2025), 415e6, "DEF 14A", "2026-04-01"),       # 위임장의 보수 공시 표: 쓰지 않음
        (1, "ResearchAndDevelopmentExpense", "USD", *Y(2023), 90e6, "10-K", "2024-02-10"),
        (1, "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost", "USD", *Y(2023), 80e6, "10-K", "2025-02-10"),
        (1, "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost", "USD", *Y(2024), 100e6, "10-K", "2025-02-10"),
        (1, "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost", "USD", *Y(2025), 120e6, "10-K", "2026-02-10"),
        (1, "EarningsPerShareDiluted", "USD/shares", *Y(2025), 4.0, "10-K", "2026-02-10"),
        (1, "EarningsPerShareDiluted", "USD/shares", "2025-01-01", "2025-09-30", 2.9, "10-Q", "2025-11-01"),
        (1, "OperatingIncomeLoss", "USD", *Y(2025), 500e6, "10-K", "2026-02-10"),
        (1, "OperatingIncomeLoss", "USD", "2025-01-01", "2025-09-30", 360e6, "10-Q", "2025-11-01"),
        (1, "Assets", "USD", None, "2025-12-31", 5000e6, "10-K", "2026-02-10"),
        (1, "CashAndCashEquivalentsAtCarryingValue", "USD", None, "2025-12-31", 700e6, "10-K", "2026-02-10"),
        (1, "ShortTermInvestments", "USD", None, "2025-06-30", 150e6, "10-Q", "2025-08-01"),   # 이후 보고가 끊긴 항목
        (1, "LongTermDebt", "USD", None, "2025-12-31", 900e6, "10-K", "2026-02-10"),
        (2, "Revenues", "USD", *Y(2021), 500e6, "10-K", "2022-02-10"),               # 4년 전 값뿐인 peer
        (2, "NetIncomeLoss", "USD", *Y(2021), 200e6, "10-K", "2022-02-10"),
    ]
    for i, (cik, concept, unit, s_, e, v, form, filed) in enumerate(rows, 1):
        con.execute("INSERT INTO facts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (i, cik, "us-gaap", concept, unit, s_, e, v, f"acc{i}", 2025, "FY", form, filed, None))
    con.commit()
    return ToolContext(con, Searcher(con, use_embeddings=False), "BETA", "2026-06-30")


def test_series_uses_the_tag_reported_most_recently(series):
    rd = {p.label: (p.value, p.tag) for p in facts.select(series, "BETA", "rd_expense", "FY")}
    assert rd["FY2023"] == (80e6, "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost")   # 옛 태그의 90 이 아님
    assert facts._metric_value(series, "BETA", "rd_expense", "FY", "yoy_growth", 0)["value"] == pytest.approx(20.0)


def test_proxy_statement_values_and_rounding_are_not_restatements(series):
    ni = {p.label: p for p in facts.select(series, "BETA", "net_income", "FY")}
    assert ni["FY2025"].value == 400e6 and ni["FY2025"].restated_from is None       # DEF 14A 의 415 는 무시
    assert ni["FY2024"].value == 300e6 and ni["FY2024"].restated_from is None       # 300.4 → 300 은 자릿수 차이


def test_gross_profit_is_derived_only_when_untagged(series):
    gp = facts.select(series, "BETA", "gross_profit", "FY")
    assert [(p.label, p.value) for p in gp] == [("FY2025", 960e6)] and gp[0].id.startswith("D")
    row = facts.xbrl_facts(series, "BETA", "gross_profit", "FY", 4, "")["rows"][0]
    assert "매출 − 매출원가" in row["note"] and len(row["derived_from"]) == 2
    out = calc(series, "매출총이익률", "pct_of(gp, rev)", [
        {"name": "gp", "ref": gp[0].id, "value": 0, "unit": "-", "note": ""}, ref("rev", 2)])
    assert out["result"] == pytest.approx(80.0)


def test_per_share_values_are_not_derived_by_subtraction(series):
    assert [p.label for p in facts.select(series, "BETA", "eps_diluted", "Q")] == []          # 4.0 − 2.9 는 4분기 EPS 가 아님
    q4 = [p for p in facts.select(series, "BETA", "operating_income", "Q") if p.label == "FY2025 Q4"]
    assert q4 and q4[0].value == 140e6                                                         # 금액은 누적 차이로 계산


def test_growth_from_a_loss_is_not_computed(series):
    assert facts._metric_value(series, "BETA", "net_income", "FY", "yoy_growth", 1) is None   # FY2024: −50 → 300
    with pytest.raises(ToolError, match="음수"):
        calc(series, "순이익 증가율", "pct_change(a, b)", [ref("a", 6), ref("b", 4)])


def test_balance_metric_falls_back_and_warns_when_stale(series):
    out = facts.xbrl_facts(series, "BETA", "cash", "FY", 4, "", find_value=700e6)             # 잔액을 FY 로 물어도
    assert out["period_type"] == "instant" and out["rows"][0]["value"] == 700e6 and out["value_matches"]
    stale = facts.xbrl_facts(series, "BETA", "marketable_securities", "instant", 4, "")
    assert "보고되지 않았습니다" in stale["stale_warning"] and "stale_warning" not in out
    assert "유동성 장기부채" in facts.xbrl_facts(series, "BETA", "long_term_debt", "instant", 1, "")["rows"][0]["tag_note"]


def test_peer_comparison_skips_values_from_old_periods(series):
    r = facts.peer_frames(series, "BETA", "net_income", "FY", "pct_of_revenue", 1, [])["periods"][0]
    old = next(x for x in r["rows"] if x["company"] == "OLDP")
    assert old["value"] is None and "FY2021" in old["note"] and r["stats"]["n_peers_with_data"] == 0


def test_latest_scope_keeps_the_earnings_release_before_the_10k(tmp_path):
    con = store.connect(tmp_path / "f.db")
    con.execute("INSERT INTO companies VALUES (1,'ACME','Acme','3674','Semis','1231','target')")
    filings = [("ACME-10K-FY2024", "10-K", "2025-02-10", "2024-12-31"), ("ACME-8K-20251030", "8-K", "2025-10-30", "2025-10-30"),
               ("ACME-8K-20260128", "8-K", "2026-01-28", "2026-01-28"), ("ACME-10K-FY2025", "10-K", "2026-02-10", "2025-12-31"),
               ("ACME-10Q-FY2026Q1", "10-Q", "2026-05-05", "2026-03-31")]
    for i, (key, form, filed, rep) in enumerate(filings):
        con.execute("INSERT INTO filings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, f"a{i}", 1, "ACME", form, filed, filed, rep, key, "", "d.htm", "https://example.test", "sha", filed, 0))
    con.commit()
    s = Searcher(con, use_embeddings=False)
    assert s.latest_scope("ACME", "2026-03-01") == ["ACME-10K-FY2025", "ACME-8K-20260128"]   # 10-K 12일 전의 실적 발표 포함
    assert s.latest_scope("ACME", "2026-06-01") == ["ACME-10K-FY2025", "ACME-8K-20260128", "ACME-10Q-FY2026Q1"]
    assert s.latest_scope("ACME", "2026-02-01") == ["ACME-10K-FY2024", "ACME-8K-20251030", "ACME-8K-20260128"]


def test_word_memo_is_loaded_with_tables(tmp_path):
    import docx
    from redline import memo
    d = docx.Document()
    d.add_heading("A사 편입 메모", 1)
    d.add_paragraph("FY2025 매출은 전년 대비 22% 성장했다.")
    t = d.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "영업이익률", "17.2%"
    path = tmp_path / "memo.docx"
    d.save(path)
    text = memo.load_memo(path.read_bytes(), "memo.docx")
    assert "22% 성장" in text and "영업이익률 | 17.2%" in text
    assert memo.find_span(text, "전년 대비 22% 성장") is not None
