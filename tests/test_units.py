"""스냅샷 없이 도는 단위 테스트: 회계 기간, 계산기 규칙, 인용 대조, 공시 분할, BM25."""
import sqlite3

import pytest

from redline import fiscal, store
from redline.index.bm25 import BM25, tokenize
from redline.index.hybrid import Searcher
from redline.sec import parse
from redline.tools import ToolContext, ToolError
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
