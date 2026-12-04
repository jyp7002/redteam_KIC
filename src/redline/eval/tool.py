"""평가 메모 작성용 도구. Agent 가 쓰는 것과 같은 스냅샷·같은 기준일 차단을 거칩니다.

  python -m redline.eval.tool sheet NVDA 2025-03-31              # 기준일 시점의 수치표
  python -m redline.eval.tool call  NVDA 2025-03-31 filing_search '{"query": "customer concentration"}'
"""
from __future__ import annotations

import argparse
import json
import sys

from .. import runtime
from ..tools import TOOLS, ToolError, facts

FLOW = ["revenue", "cost_of_revenue", "gross_profit", "operating_income", "net_income", "eps_diluted", "rd_expense",
        "sga_expense", "operating_cash_flow", "capex", "buybacks", "dividends_paid"]
STOCK = ["cash", "marketable_securities", "inventory", "accounts_receivable", "long_term_debt", "short_term_debt",
         "total_assets", "total_liabilities", "equity"]
RATIOS = [("revenue", "yoy_growth"), ("gross_profit", "pct_of_revenue"), ("operating_income", "pct_of_revenue"),
          ("net_income", "pct_of_revenue"), ("rd_expense", "pct_of_revenue"), ("operating_income", "yoy_growth"),
          ("net_income", "yoy_growth")]
DEFAULTS = {"n_periods": 4, "top_k": 6, "scope": "latest", "period_type": "FY", "mode": "value", "max_items": 8, "form": "10-K"}


def ctx_for(ticker: str, as_of: str):
    return runtime.create(ticker, as_of, persist=False).ctx


def sheet(ticker: str, as_of: str) -> str:
    ctx = ctx_for(ticker, as_of)
    co = ctx.company(ticker)
    out = [f"# {co['ticker']} · {co['name']} · 회계연도 종료 {co['fye']} · 기준일 {as_of}",
           "(기준일까지 접수된 공시의 값만 보입니다. 기간 라벨은 회사 회계연도 기준입니다.)"]
    rows = ctx.con.execute("SELECT filing_key, form, filed_date FROM filings WHERE ticker=? AND filed_date<=? AND form!='8-K'"
                           " ORDER BY filed_date DESC LIMIT 5", (co["ticker"], as_of)).fetchall()
    out.append("\n## 최근 정기 공시\n" + " | ".join(f"{r['filing_key']} ({r['filed_date']})" for r in rows))
    rows = ctx.con.execute("SELECT filing_key, filed_date FROM filings WHERE ticker=? AND filed_date<=? AND form='8-K'"
                           " ORDER BY filed_date DESC LIMIT 6", (co["ticker"], as_of)).fetchall()
    out.append("최근 8-K: " + " | ".join(f"{r['filing_key']} ({r['filed_date']})" for r in rows))
    for ptype, metrics, n, title in (("FY", FLOW, 3, "연간"), ("Q", FLOW, 6, "분기 단독"), ("YTD", FLOW, 3, "누적"),
                                     ("instant", STOCK, 5, "시점 잔액")):
        out.append(f"\n## {title} ({ptype})")
        for m in metrics:
            try:
                pts = facts.select(ctx, co["ticker"], m, ptype)[:n]
            except ToolError:
                continue
            if pts:
                out.append(f"{m:22s} " + " | ".join(f"{p.label} {facts.fmt_num(p.value, p.unit)}" for p in pts))
    for ptype, n in (("FY", 3), ("Q", 6)):
        out.append(f"\n## 비율 ({ptype}, %)")
        for m, mode in RATIOS:
            vals = []
            for lag in range(n):
                try:
                    v = facts._metric_value(ctx, co["ticker"], m, ptype, mode, lag)
                except ToolError:
                    v = None
                if v:
                    vals.append(f"{v['period']} {v['value']:.2f}")
            if vals:
                out.append(f"{m + '/' + mode:34s} " + " | ".join(vals))
    out.append("\n## peer 비교 (각 기업의 기준일 시점 최근 연간)")
    for m, mode in RATIOS[:5] + [("revenue", "value")]:
        try:
            r = facts.peer_frames(ctx, co["ticker"], m, "FY", mode, 1, [])
        except ToolError as e:
            out.append(f"{m}/{mode}: {e}")
            continue
        st = r["periods"][0]["stats"]
        vals = ", ".join(f"{x['company']} {x['value']:,.2f}" if mode != "value" else f"{x['company']} {x['value'] / 1e9:,.1f}B"
                         for x in r["periods"][0]["rows"] if x.get("value") is not None)
        out.append(f"{m + '/' + mode:34s} 순위 {st.get('target_rank')}/{st.get('of')} · peer 중앙값 {st.get('peer_median')} · {vals}")
    return "\n".join(out)


def call(ticker: str, as_of: str, name: str, args_json: str, limit: int = 14000) -> str:
    if name not in TOOLS or name == "ledger_write":
        return f"도구 이름은 {[t for t in TOOLS if t != 'ledger_write']} 중 하나입니다."
    ctx = ctx_for(ticker, as_of)
    args = json.loads(args_json or "{}")
    for k, spec in TOOLS[name]["input_schema"]["properties"].items():
        if k not in args:
            args[k] = (ticker if k == "company" else DEFAULTS[k] if k in DEFAULTS
                       else [] if spec["type"] == "array" else 0 if spec["type"] in ("integer", "number") else "")
    try:
        res = TOOLS[name]["fn"](ctx, **args)
    except ToolError as e:
        return f"도구 오류: {e}"
    s = json.dumps(res, ensure_ascii=False, indent=1, default=str)
    return s if len(s) <= limit else s[:limit] + f"\n… (이하 {len(s) - limit:,}자 생략. top_k·n_periods 를 줄이거나 검색어를 좁히세요)"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="redline.eval.tool")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sheet")
    s.add_argument("ticker")
    s.add_argument("as_of")
    c = sub.add_parser("call")
    c.add_argument("ticker")
    c.add_argument("as_of")
    c.add_argument("tool")
    c.add_argument("args", nargs="?", default="{}")
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    print(sheet(a.ticker, a.as_of) if a.cmd == "sheet" else call(a.ticker, a.as_of, a.tool, a.args))


if __name__ == "__main__":
    main()
