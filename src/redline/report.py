"""실행 결과를 사람이 읽는 문서(Markdown)로: 판정 보드, 반박 리포트, 심의 질문지, 레드라인."""
from __future__ import annotations

from . import redlines

ORDER = ["반박", "약함", "검증 불가", "확인"]
MARK = {"확인": "🟢", "약함": "🟡", "반박": "🔴", "검증 불가": "⚪"}


def evidence_index(state: dict) -> dict[str, dict]:
    idx: dict[str, dict] = {}
    for side in ("verifier", "challenger"):
        for rounds in (state.get(side) or {}).values():
            for f in rounds:
                for e in f["evidence"]:
                    idx[e["id"]] = e
    for o in state.get("omissions") or []:
        for e in o["evidence"]:
            idx[e["id"]] = e
    return idx


def counts(state: dict) -> dict[str, int]:
    out = {k: 0 for k in ORDER}
    for v in (state.get("verdicts") or {}).values():
        out[v["verdict"]] = out.get(v["verdict"], 0) + 1
    return out


def evidence_md(e: dict) -> str:
    if e["kind"] == "quote":
        link = f" [원문]({e['url']})" if e.get("url") else ""
        return f"  - `{e['id']}` “{e['quote']}” — {e['source']} · {e['location']}{link}"
    if e["kind"] == "calc":
        return f"  - `{e['id']}` 계산: {e['label']} → `{e['steps']}`"
    return f"  - `{e['id']}` 수치: {e['text']} ({e['source']}, 접수 {e.get('filed') or '-'})"


def to_markdown(state: dict) -> str:
    memo, ev = state["memo"], evidence_index(state)
    c = counts(state)
    u = state.get("usage") or {}
    out = [f"# REDLINE 검토 결과: {memo['title']}", "",
           f"- 대상 기업 {state['ticker']} · 기준일 {state['as_of']} · 실행 {state['run_id']} · 상태 {state.get('status', '')}",
           f"- 주장 {sum(c.values())}건: " + " · ".join(f"{k} {c[k]}" for k in ORDER),
           f"- 사용량: LLM 호출 {u.get('calls', 0)}회 · {u.get('seconds', 0):.0f}초 · ${u.get('usd', 0):.2f}"
           + (f" · 한도 도달: {u['stopped']}" if u.get("stopped") else ""), ""]
    out += ["## ① 판정 보드", ""]
    verdicts = state.get("verdicts") or {}
    for c_ in sorted(state.get("claims") or [], key=lambda x: (ORDER.index(verdicts.get(x["id"], {}).get("verdict", "검증 불가")),
                                                              int(x["id"][1:]))):
        v = verdicts.get(c_["id"])
        if not v:
            continue
        tag = f" ({v['error_type']})" if v.get("error_type") not in (None, "없음") else ""
        out += [f"### {MARK[v['verdict']]} {c_['id']} · {v['verdict']}{tag} · {c_['type']}", f"> {c_['text']}", "",
                f"- 판정 이유: {v['reason']}"]
        if v.get("strongest_counter"):
            out.append(f"- 가장 강한 반론: {v['strongest_counter']}")
        if v.get("round"):
            out.append(f"- 재탐색 {v['round']}회 후 판정")
        cited = [ev[i] for i in v["cited"] if i in ev]
        if cited:
            out.append("- 근거:")
            out += [evidence_md(e) for e in cited]
        out.append("")
    oms = [o for o in state.get("omissions") or [] if (state.get("omission_verdicts") or {}).get(o["id"], {}).get("material")]
    pm = state.get("premortem") or {}
    out += ["## ② 반박 리포트", ""]
    if pm.get("thesis"):
        out += [f"**메모의 투자 논리** {pm['thesis']}", ""]
    for i, t in enumerate(pm.get("top_counters") or [], 1):
        out += [f"### 반론 {i}. {t['title']}", t["argument"], ""] + [evidence_md(ev[x]) for x in t["cited"] if x in ev] + [""]
    if oms:
        out += ["### 메모가 다루지 않은 리스크", ""]
        for o in oms:
            out += [f"- **{o['title']}** {o['detail']}"] + [evidence_md(e) for e in o["evidence"]]
        out.append("")
    if pm.get("failure_scenarios"):
        out += ["### 실패 시나리오 (3년 뒤 실패했다면)", ""]
        for s in pm["failure_scenarios"]:
            out += [f"- **{s['title']}** {s['story']}", f"  - 조기 경보: {'; '.join(s['early_signals'])}"]
        out.append("")
    out += ["## ③ 심의 질문지", ""]
    for i, q in enumerate(pm.get("ic_questions") or [], 1):
        rel = f" ({', '.join(q['linked_claims'])})" if q.get("linked_claims") else ""
        out.append(f"{i}. {q['question']}{rel}\n   - {q['why']}")
    out += ["", "## ④ 레드라인 (제안)", ""]
    for r in pm.get("redlines") or []:
        cur = r.get("current") or {}
        now = f" · 현재 {cur['display']} ({cur['period']})" if cur.get("evaluable") else ""
        cond = redlines.condition_text(r["spec"])
        out.append(f"- **{r['title']}** [{r['id']} · {'코드 재계산' if r['spec']['kind'] == 'metric' else '공시 본문 확인'}"
                   f"{' · ' + cond if cond else ''}{now}]\n  - {r['rationale']}"
                   + (f"\n  - 주의: {r['note']}" if r.get("note") else ""))
    if state.get("ledger", {}).get("version_id"):
        out += ["", f"승인 기록: 원장 버전 `{state['ledger']['version_id']}` ({state['ledger']['approved_at']})"]
    if state.get("notes"):
        out += ["", "## 처리 메모", ""] + [f"- {n}" for n in state["notes"]]
    out += ["", "_이 문서는 메모의 주장이 공개 공시로 뒷받침되는지 점검한 결과이며, 매수·매도 의견이 아닙니다._"]
    return "\n".join(out)


def monitor_markdown(rep: dict) -> str:
    out = [f"# 레드라인 재점검: {rep['ticker']} ({rep['base_as_of']} → {rep['as_of']})", "",
           "새 공시: " + (", ".join(f"{f['filing_key']} ({f['filed_date']})" for f in rep["new_filings"]) or "없음"), ""]
    for r in rep["results"]:
        out.append(f"- {'🔴 도달' if r['breached'] else '🟢 이상 없음'} **{r['title']}** · {r.get('explanation', '')}")
        if r.get("quote"):
            out.append(f"  - “{r['quote']}” — {r.get('source', '')} · {r.get('location', '')}")
    if rep["rechecks"]:
        out += ["", "## 연결된 주장 재검증", ""]
        for x in rep["rechecks"]:
            out.append(f"- {x['claim_id']} {x['before']} → **{x['after']}**: {x['reason']}")
    return "\n".join(out)
