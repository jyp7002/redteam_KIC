"""⑤ Pre-mortem: 실패 시나리오, 가장 강한 반론 3개, 심의 질문지, 레드라인 제안.

레드라인의 '현재 값'은 모델이 쓰지 않고 코드가 계산해 붙입니다. 근거 없는 반론은 내보내지 않습니다.
"""
from __future__ import annotations

from .. import redlines
from ..llm import BudgetExceeded, LLMOutputError, parse_json
from ..runtime import Runtime
from . import prompts, schemas
from .judge import evidence_lines


def _board_text(claims: list[dict], verdicts: dict, verifier: dict, challenger: dict, omissions: list[dict],
                omission_verdicts: dict) -> tuple[str, set[str]]:
    blocks, valid = [], set()
    for c in claims:
        v = verdicts.get(c["id"])
        if not v:
            continue
        ev = {e["id"]: e for f in verifier.get(c["id"], []) + challenger.get(c["id"], []) for e in f["evidence"]}
        # 확인된 주장은 인용된 근거만, 나머지는 모든 근거를 보여 줍니다.
        shown = [ev[i] for i in v["cited"] if i in ev] if v["verdict"] == "확인" else list(ev.values())
        valid |= {e["id"] for e in shown}
        blocks.append(f"## {c['id']} [{c['type']}·{c['importance']}] {c['text']}\n판정: {v['verdict']}"
                      + (f" ({v['error_type']})" if v.get("error_type") not in (None, "없음") else "")
                      + f"\n  이유: {v['reason']}"
                      + (f"\n  가장 강한 반론: {v['strongest_counter']}" if v.get("strongest_counter") else "")
                      + "\n" + evidence_lines(shown))
    for o in omissions:
        ov = omission_verdicts.get(o["id"], {})
        if not ov.get("material"):
            continue
        valid |= {e["id"] for e in o["evidence"]}
        blocks.append(f"## {o['id']} [메모가 다루지 않은 리스크] {o['title']}\n  설명: {o['detail']}\n  판정 담당 의견: {ov.get('reason', '')}\n"
                      + evidence_lines(o["evidence"]))
    return "\n\n".join(blocks), valid


def run(rt: Runtime, memo_text: str, claims: list[dict], verdicts: dict, verifier: dict, challenger: dict,
        omissions: list[dict], omission_verdicts: dict) -> dict:
    rt.stage("premortem", "start", text="실패 시나리오와 레드라인을 쓰는 중")
    board, valid = _board_text(claims, verdicts, verifier, challenger, omissions, omission_verdicts)
    system = prompts.PREMORTEM_SYSTEM.replace("{context}", prompts.run_context(rt.ctx))
    user = f"<memo>\n{memo_text}\n</memo>\n\n# 판정 보드와 근거\n\n{board}\n\n위 자료로 사전 부검 산출물을 써 주세요."
    try:
        msg = rt.llm.create("premortem", system=system, schema=schemas.PREMORTEM, protected=True, label="사전 부검",
                            messages=[{"role": "user", "content": user}])
        raw = parse_json(msg)
    except (BudgetExceeded, LLMOutputError) as e:
        rt.stage("premortem", "done", text=f"사전 부검을 마치지 못했습니다 ({e})")
        return {"thesis": "", "failure_scenarios": [], "top_counters": [], "ic_questions": [], "redlines": [],
                "incomplete": str(e)}
    ids = {c["id"] for c in claims}
    keep = lambda xs: [x for x in dict.fromkeys(xs) if x in valid]          # noqa: E731
    link = lambda xs: [x for x in dict.fromkeys(xs) if x in ids]            # noqa: E731
    scenarios = [{**s, "cited": keep(s["cited"]), "linked_claims": link(s["linked_claims"])} for s in raw["failure_scenarios"]]
    counters = []
    for c in raw["top_counters"]:
        cited = keep(c["cited"])
        if cited:                           # 근거 ID 가 없는 반론은 싣지 않습니다.
            counters.append({**c, "cited": cited, "linked_claims": link(c["linked_claims"])})
    questions = [{**q, "linked_claims": link(q["linked_claims"])} for q in raw["ic_questions"]]
    lines = []
    for i, r in enumerate(raw["redlines"][:6], 1):
        rl = redlines.normalize(r, f"RL{i}", ids)
        if rl["spec"]["kind"] == "metric":
            rl["current"] = redlines.evaluate_metric(rt.ctx, rl["spec"])
            if not rl["current"]["evaluable"]:
                rl["note"] = f"코드로 계산할 수 없어 사람이 확인해야 합니다 ({rl['current']['why']})."
            elif rl["current"]["breached"]:
                rl["note"] = "기준일 시점의 값으로 이미 조건에 도달해 있습니다. 임계값을 조정하세요."
        lines.append(rl)
    out = {"thesis": raw["thesis"], "failure_scenarios": scenarios[:3], "top_counters": counters[:3],
           "ic_questions": questions[:8], "redlines": lines}
    rt.stage("premortem", "done", text=f"실패 시나리오 {len(out['failure_scenarios'])} · 반론 {len(out['top_counters'])} · "
                                       f"질문 {len(out['ic_questions'])} · 레드라인 {len(out['redlines'])}")
    return out
