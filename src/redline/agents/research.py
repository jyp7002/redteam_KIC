"""② Verifier · ③ Challenger: 도구 호출 루프.

모델이 스스로 도구를 고르고 결과를 보고 다음 행동을 정합니다. 루프는 코드가 돌리며,
턴 수·한도·기준일·인용 일치는 코드가 강제합니다. 두 담당은 서로 다른 대화로 실행되어 상대의 결론을 보지 못합니다.
"""
from __future__ import annotations

import json

from .. import evidence
from ..llm import BudgetExceeded
from ..runtime import Runtime
from ..tools import RESEARCH_TOOLS, ToolError, execute, tool_defs
from ..tools import facts
from . import prompts, schemas

SUBMIT = "submit_findings"
ROLE_KO = {"verifier": "사실 검증", "challenger": "반증 탐색"}


def _submit_tool(role: str, memo_level: bool = False) -> dict:
    if memo_level:
        return {"name": SUBMIT, "description": "탐색을 마치고 메모가 다루지 않은 리스크·사실을 제출합니다. 한 번만 호출합니다.",
                "input_schema": schemas.OMISSION_SUBMIT, "strict": True}
    schema = schemas.VERIFIER_SUBMIT if role == "verifier" else schemas.CHALLENGER_SUBMIT
    return {"name": SUBMIT, "description": "조사를 마치고 결과를 제출합니다. 맡은 주장마다 한 항목씩 넣어 한 번만 호출합니다.",
            "input_schema": schema, "strict": True}


def _tools(role: str, memo_level: bool, strict_research: bool = True) -> list[dict]:
    defs = tool_defs(RESEARCH_TOOLS)
    if not strict_research:
        # 제출 형식만 strict 로 두고 조사 도구는 일반 도구로 (인수 오류는 실행기가 모델에게 돌려줍니다)
        defs = [{k: v for k, v in d.items() if k != "strict"} for d in defs]
    return defs + [_submit_tool(role, memo_level)]


def _task_text(role: str, claims: list[dict], memo_text: str, probe: list[str], requests: dict[str, dict],
               memo_level: bool) -> str:
    parts = [f"<memo>\n{memo_text}\n</memo>"]
    if memo_level:
        parts.append(
            "이번 작업은 주장 하나하나가 아니라 메모 전체를 봅니다. 기준일 시점의 공시에 적힌 중대한 리스크나 최신 사실 가운데 "
            "메모가 다루지 않았거나 가볍게 넘긴 것을 찾아 omissions 에 적어 주세요.\n"
            "아래 주장 목록에 이미 있는 내용의 오류는 다른 작업이 맡으니 여기서는 다루지 않습니다. 메모에 아예 없는 것만, 중요한 순으로 최대 4개 적습니다.\n"
            "살펴볼 주제 후보: " + (", ".join(probe) or "리스크 요인의 전기 대비 변화, 고객·공급 집중, 소송, 최근 8-K"))
        parts.append("메모의 주장 목록 (참고용):\n" + "\n".join(f"- {c['id']} {c['text']}" for c in claims))
        return "\n\n".join(parts)
    lines = []
    for c in claims:
        line = f"- {c['id']} [{c['type']}] {c['text']}\n  메모 원문: \"{c['quote']}\""
        plan = c.get("plan") or {}
        if role == "verifier" and plan.get("check"):
            line += f"\n  검증 계획: {plan['check']}"
        req = requests.get(c["id"])
        if req:
            line += f"\n  판정 담당의 추가 요청: {req['request']}"
            if req.get("previous"):
                line += f"\n  지난 제출 요약: {req['previous']}"
        lines.append(line)
    what = "다음 주장이 공시와 일치하는지 확인해 주세요." if role == "verifier" else \
        "다음 주장을 약화하거나 뒤집는 공시상의 사실을 찾아 주세요."
    if requests:
        what = "판정 담당이 아래 주장에 대해 추가 근거를 요청했습니다. 요청에 맞춰 더 찾아 주세요."
    parts.append(what + "\n\n" + "\n".join(lines))
    if role == "challenger" and probe and not requests:
        parts.append("반증 탐색에서 살펴볼 주제 후보: " + ", ".join(probe))
    return "\n\n".join(parts)


def _grammar_too_large(e: Exception) -> bool:
    return type(e).__name__ == "BadRequestError" and "grammar" in str(e).lower()


def run_loop(rt: Runtime, role: str, system: str, task: str, label: str, memo_level: bool = False) -> tuple[dict | None, dict]:
    """도구 호출 루프 한 번. (제출된 결과 또는 None, 통계)"""
    max_turns = rt.limits.max_tool_turns
    tools = _tools(role, memo_level)
    messages: list = [{"role": "user", "content": task}]
    stats = {"turns": 0, "tool_calls": 0, "stopped": "", "quote_retry": False}
    nudged = False
    while stats["turns"] < max_turns:
        try:
            try:
                msg = rt.llm.create(role, system=system, messages=messages, tools=tools, label=label)
            except Exception as e:
                if not _grammar_too_large(e):
                    raise
                # strict 도구가 많아 API 가 거부하면 제출 형식만 strict 로 두고 다시 시도합니다.
                tools = _tools(role, memo_level, strict_research=False)
                msg = rt.llm.create(role, system=system, messages=messages, tools=tools, label=label)
        except BudgetExceeded as e:
            stats["stopped"] = str(e)
            return None, stats
        stats["turns"] += 1
        left = max_turns - stats["turns"]
        messages.append({"role": "assistant", "content": msg.content})
        uses = [b for b in msg.content if getattr(b, "type", "") == "tool_use"]
        if msg.stop_reason == "refusal":
            stats["stopped"] = "모델이 응답을 거절함"
            return None, stats
        if not uses:
            # 도구 없이 끝냈거나 출력이 잘림: 제출을 한 번 요청합니다.
            if nudged or left <= 0:
                stats["stopped"] = "제출 없이 종료"
                return None, stats
            nudged = True
            messages.append({"role": "user", "content": f"결과는 {SUBMIT} 도구로 제출해야 합니다. 지금까지 확인한 내용으로 제출해 주세요."})
            continue
        results, submitted = [], None
        for u in uses:
            if u.name == SUBMIT:
                submitted = u
                continue
            out, is_err = execute(rt.ctx, u.name, dict(u.input), agent=role)
            stats["tool_calls"] += 1
            results.append({"type": "tool_result", "tool_use_id": u.id, "content": out, **({"is_error": True} if is_err else {})})
        if submitted is not None:
            data = dict(submitted.input)
            items = data.get("findings", []) + data.get("counters", []) + data.get("omissions", [])
            fails = evidence.quote_failures(rt.ctx, items)
            if fails and left > 0 and not stats["quote_retry"]:
                # 원문과 맞지 않는 인용이 있으면 한 번 고칠 기회를 줍니다. 그래도 맞지 않으면 그 인용은 폐기됩니다.
                stats["quote_retry"] = True
                rt.emit({"type": "note", "agent": role, "text": f"인용 {len(fails)}건이 원문과 일치하지 않아 수정 요청"})
                results.append({"type": "tool_result", "tool_use_id": submitted.id, "is_error": True, "content": (
                    "제출이 반려되었습니다. 아래 인용문이 해당 문단의 원문과 일치하지 않습니다. 원문에서 글자 그대로 복사해 고치거나 "
                    "그 인용을 빼고, 전체 결과를 다시 제출해 주세요.\n" + json.dumps(fails, ensure_ascii=False))})
                messages.append({"role": "user", "content": results})
                continue
            return data, stats
        if left == 1:
            results.append({"type": "text", "text": f"다음 턴이 마지막입니다. 추가 조사 없이 {SUBMIT} 로 제출해 주세요."})
        elif left > 1:
            results.append({"type": "text", "text": f"(남은 턴 {left}회. 마지막 턴은 제출에 써야 합니다.)"})
        messages.append({"role": "user", "content": results})
    stats["stopped"] = stats["stopped"] or "턴 상한 도달"
    return None, stats


def _diagnose(rt: Runtime, raw: dict, ok: list[dict]) -> str:
    """메모의 수치가 공시와 어긋날 때, 그 숫자가 실제로는 어느 기간의 값인지 코드가 역추적합니다.

    일치하는 기간을 찾으면 그 수치를 근거 목록에 더하고 진단 문장을 돌려줍니다 (기간 혼동·낡은 정보·단위 오류의 단서).
    """
    metric, value = (raw.get("claimed_metric") or "").strip(), raw.get("claimed_value") or 0
    if raw.get("status") == "supported" or not metric or not value:
        return ""
    try:
        hits = facts.value_matches(rt.ctx, rt.ctx.ticker, metric, float(value), limit=2)
    except ToolError:
        return ""
    exact = [h for h in hits if h["match"] == "값이 일치"]
    hits = exact or hits[:1]
    notes = []
    have = {e.get("ref") for e in ok}
    for h in hits:
        if h["id"] not in have:
            item = evidence.resolve_fact(rt.ctx, h["id"])
            if item:
                ok.append(item)
        if h["match"] != "값이 일치":
            kind = "단위·통화 오류에 해당"
        elif "start" not in h:               # 시점 잔액: 더 새 잔액이 공시돼 있는데 이전 잔액을 쓴 경우
            kind = "이전 시점의 잔액이므로 낡은 정보에 해당"
        else:
            kind = "다른 기간의 값이므로 기간 혼동에 해당"
        notes.append(f"{h['period']} 값 {h['display']} ({h['match']}, {kind})")
    rt.emit({"type": "tool", "agent": "verifier", "name": "xbrl_facts", "ok": True, "ms": 0,
             "args": {"metric": metric, "find_value": value, "by": "code"},
             "summary": "코드 역추적: 메모 값과 같은 기간 " + (", ".join(h["period"] for h in hits) or "없음")})
    return ("메모에 적힌 값은 " + "; ".join(notes) + " 과 일치합니다.") if notes else \
        "메모에 적힌 값과 일치하는 기간을 연간·분기·누적·시점 전체에서 찾지 못했습니다."


def _finding(rt: Runtime, role: str, raw: dict, cid: str, round_no: int, offset: int) -> dict:
    ok, bad = evidence.validate(rt.ctx, raw, agent=role)
    diagnosis = _diagnose(rt, raw, ok) if role == "verifier" else ""
    tag = "V" if role == "verifier" else "R"
    for i, item in enumerate(ok, offset + 1):
        item["id"] = f"{cid}.{tag}{i}"
    base = {"claim_id": cid, "side": role, "round": round_no, "error_type": raw.get("error_type", "없음"),
            "evidence": ok, "discarded": bad}
    if role == "verifier":
        base.update(status=raw["status"], claimed=raw.get("claimed", ""), actual=raw.get("actual", ""), summary=raw["summary"],
                    diagnosis=diagnosis)
    else:
        base.update(strength=raw["strength"], summary=raw["counter"])
    return base


def _empty(role: str, cid: str, round_no: int, why: str) -> dict:
    base = {"claim_id": cid, "side": role, "round": round_no, "error_type": "없음", "evidence": [], "discarded": [],
            "summary": why, "incomplete": True}
    if role == "verifier":
        base.update(status="not_verifiable", claimed="", actual="")
    else:
        base.update(strength="none")
    return base


def run(rt: Runtime, role: str, batch: dict) -> dict:
    """조사 묶음 하나를 처리합니다.

    batch: {claims, memo_text, probe_risks, requests{cid:{request, previous}}, round, memo_level, offsets{cid:n}, name}
    반환: {findings{cid: finding}, omissions[...], stats}
    """
    claims, round_no = batch["claims"], batch.get("round", 0)
    memo_level = bool(batch.get("memo_level"))
    name = batch.get("name", "")
    label = f"{ROLE_KO[role]} {name}".strip()
    ids = [c["id"] for c in claims]
    rt.stage(role, "start", batch=name, claims=[] if memo_level else ids,
             text=("메모 전체에서 누락된 리스크 탐색" if memo_level else f"{', '.join(ids)} 조사") + (f" (재탐색 {round_no}회차)" if round_no else ""))
    template = prompts.VERIFIER_SYSTEM if role == "verifier" else prompts.CHALLENGER_SYSTEM
    system = template.replace("{context}", prompts.run_context(rt.ctx)).replace("{max_turns}", str(rt.limits.max_tool_turns))
    task = _task_text(role, claims, batch["memo_text"], batch.get("probe_risks", []), batch.get("requests", {}), memo_level)
    try:
        data, stats = run_loop(rt, role, system, task, label, memo_level)
    except Exception as e:  # API 장애 등: 이 묶음만 미완으로 두고 실행은 계속합니다.
        data, stats = None, {"turns": 0, "tool_calls": 0, "stopped": f"{type(e).__name__}: {e}"[:200]}
        rt.emit({"type": "note", "agent": role, "text": f"{label}: 오류로 중단 ({stats['stopped']})"})
    findings: dict[str, dict] = {}
    omissions: list[dict] = []
    offsets = batch.get("offsets", {})
    failed: dict[str, str] = {}
    if data is not None:
        for raw in data.get("findings" if role == "verifier" else "counters", []):
            cid = raw.get("claim_id", "")
            if cid in ids and cid not in findings and not memo_level:
                try:
                    findings[cid] = _finding(rt, role, raw, cid, round_no, offsets.get(cid, 0))
                except Exception as e:     # 근거 검사 중 오류: 이 주장만 미완으로 두고 나머지는 계속합니다.
                    failed[cid] = f"{type(e).__name__}: {e}"[:160]
                    rt.emit({"type": "note", "agent": role, "text": f"{label} {cid}: 근거 검사 중 오류 ({failed[cid]})"})
        for k, raw in enumerate(data.get("omissions", []) if role == "challenger" and memo_level else [], 1):
            ok, bad = evidence.validate(rt.ctx, raw, agent=role)
            if not ok:
                continue                   # 근거가 검사를 통과하지 못한 누락 후보는 버립니다.
            oid = f"O{batch.get('omission_offset', 0) + k}"
            for i, item in enumerate(ok, 1):
                item["id"] = f"{oid}.R{i}"
            omissions.append({"id": oid, "title": raw["title"], "detail": raw["detail"],
                              "related_claims": [c for c in raw.get("related_claims", [])], "evidence": ok, "discarded": bad})
    if not memo_level:
        why = stats["stopped"] or "제출에서 빠짐"
        for cid in ids:
            findings.setdefault(cid, _empty(role, cid, round_no, f"확인하지 못했습니다 ({failed.get(cid) or why})."))
    n_bad = sum(len(f["discarded"]) for f in findings.values()) + sum(len(o["discarded"]) for o in omissions)
    rt.stage(role, "done", batch=name, claims=[] if memo_level else ids, turns=stats["turns"], tool_calls=stats["tool_calls"],
             discarded=n_bad, stopped=stats["stopped"],
             text=f"{label}: {stats['turns']}턴 · 도구 {stats['tool_calls']}회" + (f" · 폐기된 근거 {n_bad}건" if n_bad else "")
                  + (f" · 중단: {stats['stopped']}" if stats["stopped"] else ""))
    return {"findings": findings, "omissions": omissions, "stats": stats}
