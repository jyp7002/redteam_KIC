"""⑥ Monitor: 승인된 레드라인을 새 공시가 들어올 때마다 다시 점검합니다.

- metric 레드라인: 코드가 새 기준일의 값으로 재계산해 임계값과 비교 (모델 호출 없음)
- disclosure 레드라인: 승인 이후 접수된 공시에서만 관련 문단을 검색하고, 모델이 읽은 수치·사건은
  인용문이 원문과 일치할 때만 인정. 임계값 비교는 코드가 수행
- 도달한 레드라인에 연결된 주장은 새 기준일로 다시 검증·판정합니다.
승인되지 않은 실행에는 원장 기록이 없으므로 감시도 시작되지 않습니다.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable

from . import evidence, redlines, runtime, store
from .agents import judge as judge_agent
from .agents import prompts, research, schemas
from .llm import BudgetExceeded, LLMOutputError, parse_json


def list_versions(ticker: str | None = None) -> list[dict]:
    con = store.ledger()
    q = "SELECT v.*, (SELECT COUNT(*) FROM ledger_redlines r WHERE r.version_id=v.version_id) n_redlines FROM ledger_versions v"
    rows = con.execute(q + (" WHERE ticker=?" if ticker else "") + " ORDER BY approved_at DESC", (ticker,) if ticker else ()).fetchall()
    con.close()
    return [dict(r) for r in rows]


def new_filings(con, ticker: str, after: str, upto: str) -> list[dict]:
    rows = con.execute("SELECT filing_key, form, label, filed_date, items, url FROM filings WHERE ticker=? AND filed_date>?"
                       " AND filed_date<=? ORDER BY filed_date", (ticker, after, upto)).fetchall()
    return [dict(r) for r in rows]


def next_filing_dates(con, ticker: str, after: str, limit: int = 6) -> list[dict]:
    """데모용: 승인 기준일 이후 스냅샷에 들어 있는 공시 접수일 (새 공시 투입 시점 후보)."""
    rows = con.execute("SELECT filing_key, form, filed_date FROM filings WHERE ticker=? AND filed_date>? AND form IN ('10-K','10-Q')"
                       " ORDER BY filed_date LIMIT ?", (ticker, after, limit)).fetchall()
    return [dict(r) for r in rows]


def _number_in_quote(value: float, quote: str) -> bool:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", quote) if x.replace(",", "").replace(".", "")]
    return any(abs(n - value) <= 1e-6 * max(1.0, abs(value)) for n in nums)


def _read_disclosure(rt: runtime.Runtime, line: dict, spec: dict, filings: list[dict]) -> dict:
    keys = [f["filing_key"] for f in filings]
    t0 = time.time()
    res = rt.ctx.searcher.search(rt.ctx.ticker, spec.get("search_query") or line["title"], rt.ctx.as_of,
                                 filing_keys=keys, scope="all", top_k=6)
    hits = res["hits"]
    rt.emit({"type": "tool", "agent": "monitor", "name": "filing_search", "ok": True, "ms": int((time.time() - t0) * 1000),
             "args": {"query": spec.get("search_query"), "filings": keys}, "summary": f"새 공시에서 문단 {len(hits)}개"})
    if not hits:
        return {"found": False, "breached": False, "explanation": "새 공시에서 관련 문단을 찾지 못했습니다."}
    passages = "\n\n".join(f"[{h['chunk_id']}] ({h['filing_key']}, 접수 {h['filed_date']})\n{h['text']}" for h in hits)
    cond = redlines.condition_text(spec)
    user = (f"레드라인: {line['title']}\n무엇을 볼지: {spec.get('watch_for') or '-'}\n도달 조건: {cond or '-'} (단위: {spec.get('unit', '-')})\n\n"
            f"<passages>\n{passages}\n</passages>\n\n위 문단에서 이 레드라인과 직접 관련된 수치나 사건을 읽어 주세요.")
    try:
        msg = rt.llm.create("monitor", system=prompts.MONITOR_SYSTEM, schema=schemas.MONITOR_READ, protected=True,
                            label=f"레드라인 읽기 {line['redline_id'][-3:]}", messages=[{"role": "user", "content": user}])
        r = parse_json(msg)
    except (BudgetExceeded, LLMOutputError) as e:
        return {"found": False, "breached": False, "explanation": f"읽기 실패: {e}"}
    if not r["found"]:
        return {"found": False, "breached": False, "explanation": r["explanation"]}
    chk = evidence.check_quote(rt.ctx, r["chunk_id"], r["quote"], agent="monitor")
    if not chk.get("match"):
        return {"found": False, "breached": False, "explanation": "모델이 든 인용문이 원문과 일치하지 않아 결과를 폐기했습니다."}
    row = rt.ctx.con.execute("SELECT * FROM chunks WHERE chunk_id=?", (r["chunk_id"],)).fetchone()
    src = evidence.filing_source(rt.ctx, row["filing_key"])
    out = {"found": True, "chunk_id": r["chunk_id"], "quote": r["quote"], "explanation": r["explanation"],
           "source": f"{src['source']} (접수 {src['filed']})", "url": src["url"],
           "location": evidence._location(row)}
    if spec.get("operator") in redlines.OPS:
        if not r["has_value"]:
            return {**out, "breached": False, "explanation": r["explanation"] + " (비교할 수치는 문단에 없음)"}
        if not _number_in_quote(r["value"], r["quote"]):
            return {**out, "breached": False, "explanation": "읽은 수치가 인용문에 그대로 나오지 않아 인정하지 않았습니다."}
        breached = bool(redlines.OPS[spec["operator"]](r["value"], float(spec["threshold"])))
        return {**out, "value": r["value"], "display": f"{r['value']:g}" + ("%" if spec.get("unit") == "percent" else ""),
                "breached": breached}
    return {**out, "breached": bool(r["triggered"])}


def check(version_id: str, new_as_of: str, *, llm: Any = None, recheck: bool = True, persist: bool = True,
          echo: Callable[[dict], None] | None = None, rt: runtime.Runtime | None = None) -> dict:
    """승인된 원장 버전의 레드라인을 new_as_of 시점의 공시로 재점검합니다."""
    led = store.ledger()
    ver = led.execute("SELECT * FROM ledger_versions WHERE version_id=?", (version_id,)).fetchone()
    if ver is None:
        led.close()
        raise ValueError(f"원장 버전 '{version_id}' 이 없습니다. 승인된 실행만 감시할 수 있습니다.")
    lines = [dict(r) for r in led.execute("SELECT * FROM ledger_redlines WHERE version_id=? AND status='active'", (version_id,))]
    old = {r["claim_id"]: dict(r) for r in led.execute("SELECT * FROM ledger_verdicts WHERE version_id=?", (version_id,))}
    run = led.execute("SELECT state_json FROM runs WHERE run_id=?", (ver["run_id"],)).fetchone()
    ticker, base_as_of = ver["ticker"], ver["as_of"]
    if new_as_of <= base_as_of:
        led.close()
        raise ValueError(f"새 기준일({new_as_of})은 승인 당시 기준일({base_as_of}) 이후여야 합니다.")
    rt = rt or runtime.create(ticker, new_as_of, run_id=f"M-{version_id}-{new_as_of}", llm=llm, persist=persist, echo=echo)
    started = runtime.now_iso()
    filings = new_filings(rt.ctx.con, ticker, base_as_of, new_as_of)
    rt.stage("monitor", "start", text=f"{ticker} · {base_as_of} → {new_as_of} · 새 공시 {len(filings)}건 · 레드라인 {len(lines)}건")
    results = []
    for line in lines:
        spec = json.loads(line["spec_json"])
        res: dict = {"redline_id": line["redline_id"], "title": line["title"], "kind": spec["kind"],
                     "condition": redlines.condition_text(spec), "linked_claims": [c for c in line["linked_claims"].split(",") if c]}
        if not filings:
            res.update(breached=False, explanation="승인 이후 새로 접수된 공시가 없습니다.")
        elif spec["kind"] == "metric":
            cur = redlines.evaluate_metric(rt.ctx, spec)
            base = spec.get("baseline") or {}
            if not cur["evaluable"]:
                res.update(breached=False, explanation=f"계산 불가: {cur['why']}")
            else:
                moved = cur["period"] != base.get("period")
                res.update(breached=cur["breached"], value=cur["value"], display=cur["display"], period=cur["period"],
                           ids=cur["ids"], baseline=base.get("display", ""), baseline_period=base.get("period", ""),
                           explanation=(f"{cur['period']} 값 {cur['display']}" + (f" (승인 시점 {base.get('period')} {base.get('display')})" if base.get("display") else "")
                                        + ("" if moved else " · 새 기간의 값은 아직 공시되지 않음")))
        else:
            res.update(_read_disclosure(rt, {**line, "redline_id": line["redline_id"]}, spec, filings))
        results.append(res)
        rt.stage("monitor", "alert" if res["breached"] else "progress", redline=line["redline_id"],
                 text=("레드라인 도달: " if res["breached"] else "이상 없음: ") + f"{line['title']} · {res.get('explanation', '')}")
        if persist:
            with led:
                led.execute("INSERT INTO monitor_events (redline_id, checked_at, as_of, value, threshold, breached, detail_json)"
                            " VALUES (?,?,?,?,?,?,?)", (line["redline_id"], runtime.now_iso(), new_as_of, res.get("value"),
                                                       spec.get("threshold"), int(res["breached"]),
                                                       json.dumps(res, ensure_ascii=False, default=str)))
    led.close()
    # 도달한 레드라인에 연결된 주장을 새 기준일로 다시 검증·판정
    rechecks: list[dict] = []
    hit = [r for r in results if r["breached"]]
    ids = list(dict.fromkeys(c for r in hit for c in r["linked_claims"]))
    if recheck and ids and run is not None:
        state = json.loads(run["state_json"])
        claims = [c for c in state.get("claims", []) if c["id"] in ids][: rt.limits.batch_size]
        if claims:
            why = {c["id"]: "; ".join(r["title"] for r in hit if c["id"] in r["linked_claims"]) for c in claims}
            batch = {"claims": claims, "memo_text": state["memo"]["text"], "name": "레드라인 재검증", "round": 0,
                     "requests": {c["id"]: {"request": f"레드라인 '{why[c['id']]}' 에 도달했습니다. 새 기준일 {new_as_of} 까지 접수된 "
                                                       "최신 공시로 이 주장이 여전히 성립하는지 다시 확인해 주세요.",
                                            "previous": f"승인 당시 판정: {old.get(c['id'], {}).get('verdict', '-')}"} for c in claims}}
            found = research.run(rt, "verifier", batch)
            ver_f = {cid: [f] for cid, f in found["findings"].items()}
            judged = judge_agent.run(rt, claims, ver_f, {}, [], {})
            for c in claims:
                v = judged["verdicts"][c["id"]]
                ev = {e["id"]: e for e in ver_f[c["id"]][0]["evidence"]}
                rechecks.append({"claim_id": c["id"], "claim_text": c["text"], "before": old.get(c["id"], {}).get("verdict", "-"),
                                 "after": v["verdict"], "reason": v["reason"], "evidence": [ev[i] for i in v["cited"] if i in ev]})
    report = {"version_id": version_id, "ticker": ticker, "base_as_of": base_as_of, "as_of": new_as_of, "new_filings": filings,
              "results": results, "rechecks": rechecks, "n_breached": len(hit), "usage": rt.budget.snapshot(),
              "monitor_run_id": rt.run_id}
    rt.stage("monitor", "done", text=f"레드라인 {len(results)}건 점검 · 도달 {len(hit)}건 · 재검증 {len(rechecks)}건")
    if persist:                              # 재점검 결과도 실행 기록으로 남깁니다 (화면의 이력·재현용).
        con = store.ledger()
        with con:
            con.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (rt.run_id, f"레드라인 재점검 {version_id}", ticker, new_as_of, "", "", started, runtime.now_iso(),
                         "monitor", json.dumps(report["usage"]), json.dumps(report, ensure_ascii=False, default=str)))
        con.close()
    return report


def reports(version_id: str) -> list[dict]:
    """이 원장 버전에 대해 지금까지 수행한 재점검 결과 (최신순)."""
    con = store.ledger()
    rows = con.execute("SELECT state_json FROM runs WHERE status='monitor' AND run_id LIKE ? ORDER BY as_of DESC",
                       (f"M-{version_id}-%",)).fetchall()
    con.close()
    return [json.loads(r["state_json"]) for r in rows]
