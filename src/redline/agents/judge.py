"""④ Judge: 검증 근거와 반증 근거를 대조해 판정합니다. 조사에 쓴 모델과 다른 모델(Opus)이 맡습니다.

코드가 강제하는 것
- Judge 는 근거를 ID 로만 인용합니다. 근거 목록의 인용문·수치·계산은 이미 코드 검사를 통과한 것입니다.
- 확인·약함·반박인데 유효한 인용 ID 가 하나도 없으면 그 판정은 폐기되어 '검증 불가'가 됩니다.
- 재탐색은 주장당 최대 2회. 그래도 근거가 부족하면 '검증 불가'로 확정합니다.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from ..llm import BudgetExceeded, LLMOutputError, parse_json
from ..runtime import Runtime
from . import prompts, schemas

JUDGE_BATCH = 8
STATUS_KO = {"supported": "일치", "contradicted": "어긋남", "partially_supported": "일부 일치", "not_verifiable": "확인 불가"}
STRENGTH_KO = {"strong": "강함", "moderate": "중간", "weak": "약함", "none": "없음"}
KIND_KO = {"calc": "계산", "fact": "수치", "quote": "인용"}


def evidence_lines(items: list[dict]) -> str:
    if not items:
        return "  (제출된 근거 없음)"
    return "\n".join(f"  - {e['id']} ({KIND_KO[e['kind']]}) {e['text']}" for e in items)


def claim_block(c: dict, v_rounds: list[dict], r_rounds: list[dict]) -> str:
    out = [f"## {c['id']} [{c['type']}] {c['text']}", f"메모 원문: \"{c['quote']}\""]
    if v_rounds:
        for f in v_rounds:
            head = "[사실 검증]" + (f" 재탐색 {f['round']}회차" if f["round"] else "")
            out.append(f"{head} 상태: {STATUS_KO.get(f['status'], f['status'])} · 메모: {f.get('claimed') or '-'} · "
                       f"공시: {f.get('actual') or '-'} · 추정 원인: {f.get('error_type', '없음')}\n  요약: {f['summary']}\n"
                       + (f"  코드 진단: {f['diagnosis']}\n" if f.get("diagnosis") else "") + evidence_lines(f["evidence"]))
    else:
        out.append("[사실 검증] 수행되지 않음")
    if r_rounds:
        for f in r_rounds:
            head = "[반증 탐색]" + (f" 재탐색 {f['round']}회차" if f["round"] else "")
            out.append(f"{head} 강도: {STRENGTH_KO.get(f['strength'], f['strength'])} · 유형: {f.get('error_type', '없음')}\n"
                       f"  요약: {f['summary']}\n" + evidence_lines(f["evidence"]))
    else:
        out.append("[반증 탐색] 수행되지 않음")
    return "\n".join(out)


def omission_block(o: dict) -> str:
    rel = ", ".join(o.get("related_claims", [])) or "-"
    return f"## {o['id']} [누락 후보] {o['title']} (관련 주장: {rel})\n  설명: {o['detail']}\n" + evidence_lines(o["evidence"])


def _call(rt: Runtime, system: str, blocks: list[str], label: str) -> dict:
    user = ("아래 주장들을 판정해 주세요. 주장마다 verdicts 에 한 항목씩 넣습니다.\n\n" + "\n\n".join(blocks))
    msg = rt.llm.create("judge", system=system, schema=schemas.JUDGE, protected=True, label=label,
                        messages=[{"role": "user", "content": user}])
    return parse_json(msg)


def run(rt: Runtime, claims: list[dict], verifier: dict, challenger: dict, omissions: list[dict],
        rounds: dict[str, int]) -> dict:
    """claims: 이번에 판정할 주장들. 반환: {verdicts{cid: v}, omission_verdicts{oid: v}, notes[]}"""
    system = prompts.JUDGE_SYSTEM.replace("{context}", prompts.run_context(rt.ctx))
    rt.stage("judge", "start", claims=[c["id"] for c in claims], text=f"주장 {len(claims)}건 판정 중")
    groups = [claims[i:i + JUDGE_BATCH] for i in range(0, len(claims), JUDGE_BATCH)] or [[]]
    notes: list[str] = []

    def work(i: int, group: list[dict]) -> dict:
        blocks = [claim_block(c, verifier.get(c["id"], []), challenger.get(c["id"], [])) for c in group]
        if i == 0:
            blocks += [omission_block(o) for o in omissions]
        if not blocks:
            return {"verdicts": [], "omissions": []}
        try:
            return _call(rt, system, blocks, f"판정 {i + 1}/{len(groups)}")
        except (BudgetExceeded, LLMOutputError) as e:
            notes.append(f"판정 호출 실패: {e}")
            return {"verdicts": [], "omissions": [], "failed": str(e)}

    with ThreadPoolExecutor(max_workers=max(1, min(4, len(groups)))) as ex:
        outs = list(ex.map(lambda p: work(*p), enumerate(groups)))

    raw = {v["claim_id"]: v for o in outs for v in o["verdicts"]}
    verdicts: dict[str, dict] = {}
    for c in claims:
        cid = c["id"]
        valid = {e["id"] for f in verifier.get(cid, []) + challenger.get(cid, []) for e in f["evidence"]}
        valid |= {e["id"] for o in omissions if cid in o.get("related_claims", []) for e in o["evidence"]}
        v = raw.get(cid)
        if v is None:
            why = next((o["failed"] for o in outs if o.get("failed")), "판정 결과에서 빠짐")
            verdicts[cid] = {"claim_id": cid, "verdict": "검증 불가", "reason": f"판정을 마치지 못했습니다 ({why}).",
                             "strongest_counter": "", "error_type": "없음", "cited": [], "needs_more": False, "ask": "-",
                             "request": "", "incomplete": True}
            continue
        cited = [x for x in dict.fromkeys(v["cited"]) if x in valid]
        out = {"claim_id": cid, "verdict": v["verdict"], "reason": v["reason"], "strongest_counter": v["strongest_counter"],
               "error_type": v["error_type"] if v["verdict"] in ("약함", "반박") else "없음", "cited": cited,
               "needs_more": bool(v["needs_more"]) and v["ask"] in ("verifier", "challenger") and bool(v["request"].strip()),
               "ask": v["ask"], "request": v["request"].strip(), "round": rounds.get(cid, 0)}
        if out["verdict"] != "검증 불가" and not cited:
            # 근거 인용이 검사를 통과하지 못했거나 없는 판정은 내보내지 않습니다.
            out.update(verdict="검증 불가", discarded=True, error_type="없음",
                       reason="판정이 인용한 근거가 원문 일치 검사를 통과한 근거 목록에 없어 판정을 폐기했습니다. "
                              f"(원래 판정: {v['verdict']})")
            notes.append(f"{cid}: 유효한 인용 근거가 없어 판정 폐기")
        verdicts[cid] = out
    omission_verdicts: dict[str, dict] = {}
    known = {o["id"]: {e["id"] for e in o["evidence"]} for o in omissions}
    for o in outs:
        for ov in o.get("omissions", []):
            oid = ov["omission_id"]
            if oid in known:
                cited = [x for x in ov["cited"] if x in known[oid]]
                omission_verdicts[oid] = {"material": bool(ov["material"]) and bool(cited), "reason": ov["reason"], "cited": cited}
    counts: dict[str, int] = {}
    for v in verdicts.values():
        counts[v["verdict"]] = counts.get(v["verdict"], 0) + 1
    rt.stage("judge", "done", claims=[c["id"] for c in claims], counts=counts,
             verdicts={k: v["verdict"] for k, v in verdicts.items()},
             text="판정: " + " · ".join(f"{k} {n}" for k, n in counts.items()))
    return {"verdicts": verdicts, "omission_verdicts": omission_verdicts, "notes": notes}
