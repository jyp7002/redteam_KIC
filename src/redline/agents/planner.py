"""① Planner: 메모를 원자 주장으로 나누고(Haiku), 주장별 검증 계획과 조사 묶음을 정합니다(Sonnet)."""
from __future__ import annotations

import re

from .. import memo as memo_mod
from ..llm import LLMOutputError, parse_json
from ..runtime import Runtime
from . import prompts, schemas

IMPORTANCE = {"high": 0, "medium": 1, "low": 2}
CHECKABLE = {"수치", "비교"}        # 공시 수치로 바로 확인되는 유형. 상한에 걸리면 같은 중요도에서 먼저 남깁니다


def _rank(c: dict) -> float:
    return IMPORTANCE.get(c["importance"], 1) + (0 if c["type"] in CHECKABLE else 0.5)


MIN_UNCOVERED = 12      # 문장에서 주장으로 덮이지 않고 남은 글자 수(공백·문장부호 제외)가 이보다 길면 다시 봅니다


def uncovered(memo_text: str, claims: list[dict]) -> list[dict]:
    """주장으로 덮이지 않은 부분이 남은 문장. 코드가 찾아 누락 점검 단계에 넘깁니다."""
    out = []
    for s, e in memo_mod.sentences(memo_text):
        sent = memo_text[s:e]
        if sent.startswith("작성 기준일") or len(sent) < MIN_UNCOVERED:
            continue
        mask = [False] * (e - s)
        quotes = []
        for c in claims:
            if not c["span"]:
                continue
            a, b = max(c["span"][0], s), min(c["span"][1], e)
            if b > a:
                mask[a - s:b - s] = [True] * (b - a)
                quotes.append(memo_text[a:b])
        rest = "".join(" " if m else ch for ch, m in zip(sent, mask))
        longest = max((len(re.sub(r"[\s.,·:;()\[\]\"'“”‘’~%\-]", "", part)) for part in re.split(r"\s{2,}", rest)), default=0)
        if longest >= MIN_UNCOVERED:
            out.append({"sentence": sent, "already": quotes})
    return out


def _parse_claims(memo_text: str, raw: list[dict]) -> list[dict]:
    claims = []
    for c in raw:
        text, quote = c["text"].strip(), c["quote"].strip()
        if not text:
            continue
        span, exact = memo_mod.locate(memo_text, quote)
        claims.append({"text": text, "quote": quote if exact or not span else memo_text[span[0]:span[1]], "type": c["type"],
                       "importance": c["importance"], "span": list(span) if span else None})
    return claims


def extract_claims(rt: Runtime, memo_text: str) -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    msg = rt.llm.create("extract", system=prompts.EXTRACT_SYSTEM, schema=schemas.EXTRACT, protected=True, label="주장 분해", messages=[
        {"role": "user", "content": f"<memo>\n{memo_text}\n</memo>\n\n위 투자 메모를 검증 가능한 원자 주장으로 나눠 주세요."}])
    claims = _parse_claims(memo_text, parse_json(msg)["claims"])
    # 누락 점검: 주장으로 덮이지 않은 문장·구절을 코드가 찾아 한 번 더 묻습니다.
    gaps = uncovered(memo_text, claims)
    if gaps:
        listing = "\n".join(f"{i}. 문장: {g['sentence']}\n   이미 뽑힌 구절: {' / '.join(g['already']) or '없음'}" for i, g in enumerate(gaps, 1))
        try:
            more = rt.llm.create("extract_check", system=prompts.EXTRACT_MORE_SYSTEM, schema=schemas.EXTRACT, protected=True,
                                 label="주장 분해 누락 점검", messages=[{"role": "user", "content":
                                     f"<memo>\n{memo_text}\n</memo>\n\n첫 분해에서 주장으로 다 뽑히지 않은 문장입니다.\n\n{listing}\n\n"
                                     "남은 부분에서 추가로 뽑을 주장이 있으면 내 주세요."}])
            taken = [c["span"] for c in claims if c["span"]]
            added = 0
            for c in _parse_claims(memo_text, parse_json(more)["claims"]):
                sp = c["span"]
                if sp is None or any(min(sp[1], t[1]) - max(sp[0], t[0]) > 0.5 * (sp[1] - sp[0]) for t in taken):
                    continue                     # 위치를 못 찾았거나 이미 뽑힌 구절과 겹치는 것은 버립니다
                claims.append(c)
                taken.append(sp)
                added += 1
            if added:
                notes.append(f"누락 점검에서 주장 {added}건을 추가했습니다 (덮이지 않은 문장 {len(gaps)}개 재확인).")
        except LLMOutputError:
            notes.append("누락 점검 응답을 해석하지 못해 첫 분해 결과만 씁니다.")
    # 메모에 나온 순서대로 번호를 붙입니다. 위치를 못 찾은 주장은 뒤로 보냅니다.
    claims.sort(key=lambda c: c["span"][0] if c["span"] else 10 ** 9)
    lost = sum(1 for c in claims if not c["span"])
    if lost:
        notes.append(f"주장 {lost}건은 메모에서 원문 구절의 위치를 찾지 못했습니다 (화면 표시만 생략).")
    cap = rt.limits.max_claims
    if len(claims) > cap:
        keep = sorted(range(len(claims)), key=lambda i: (_rank(claims[i]), i))[:cap]
        dropped = len(claims) - cap
        claims = [claims[i] for i in sorted(keep)]
        notes.append(f"주장이 {cap}건을 넘어 중요도 순으로 {cap}건만 다룹니다 (같은 중요도에서는 수치·비교 주장 먼저, 제외 {dropped}건).")
    for i, c in enumerate(claims, 1):
        c["id"] = f"C{i}"
    return claims, notes


def _fix_batches(batches: list[list[str]], claims: list[dict], size: int) -> list[list[str]]:
    """모든 주장이 정확히 한 묶음에, 묶음은 size 이하가 되게 고칩니다."""
    ids = [c["id"] for c in claims]
    seen: set[str] = set()
    out: list[list[str]] = []
    for b in batches:
        b = [x for x in b if x in ids and not (x in seen or seen.add(x))]
        for i in range(0, len(b), size):
            out.append(b[i:i + size])
    rest = [x for x in ids if x not in seen]
    for i in range(0, len(rest), size):
        out.append(rest[i:i + size])
    # 작은 묶음은 합쳐 호출 수를 아낍니다.
    merged: list[list[str]] = []
    for b in sorted(out, key=len, reverse=True):
        for m in merged:
            if len(m) + len(b) <= size:
                m.extend(b)
                break
        else:
            merged.append(list(b))
    order = {x: i for i, x in enumerate(ids)}
    return [sorted(m, key=order.get) for m in merged if m]


def make_plan(rt: Runtime, claims: list[dict]) -> dict:
    size = rt.limits.batch_size
    system = prompts.PLAN_SYSTEM.replace("{context}", prompts.run_context(rt.ctx)).replace("{batch_size}", str(size))
    listing = "\n".join(f"- {c['id']} [{c['type']}·{c['importance']}] {c['text']}" for c in claims)
    try:
        msg = rt.llm.create("planner", system=system, schema=schemas.PLAN, protected=True, label="검증 계획", messages=[
            {"role": "user", "content": f"주장 목록:\n{listing}\n\n주장별 검증 계획과 조사 묶음을 정해 주세요."}])
        plan = parse_json(msg)
    except LLMOutputError as e:
        rt.emit({"type": "note", "agent": "planner", "text": f"검증 계획 생성 실패 ({e}). 기본 묶음으로 진행합니다."})
        plan = {"plans": [], "batches": [], "probe_risks": []}
    by_id = {p["claim_id"]: p for p in plan["plans"]}
    for c in claims:
        p = by_id.get(c["id"], {})
        c["plan"] = {"check": p.get("check", ""), "tools": p.get("tools", []), "metric": p.get("metric", ""),
                     "period": p.get("period", "")}
    return {"batches": _fix_batches(plan["batches"], claims, size), "probe_risks": plan["probe_risks"][:6]}


def run(rt: Runtime, memo_text: str, preset: list[dict] | None = None) -> dict:
    """preset 이 있으면 주장 분해를 건너뛰고 그 주장을 씁니다 (평가에서 세 시스템이 같은 분해 결과를 쓰게 함)."""
    rt.stage("planner", "start", text="메모를 주장 단위로 나누는 중")
    claims, notes = (preset, ["주장 분해는 미리 만든 결과를 썼습니다."]) if preset else extract_claims(rt, memo_text)
    rt.stage("planner", "progress", text=f"주장 {len(claims)}건 추출. 검증 계획을 세우는 중",
             claims=[{"id": c["id"], "type": c["type"], "text": c["text"]} for c in claims])
    plan = make_plan(rt, claims) if claims else {"batches": [], "probe_risks": []}
    rt.stage("planner", "done", text=f"주장 {len(claims)}건 · 조사 묶음 {len(plan['batches'])}개", batches=plan["batches"])
    return {"claims": claims, "plan": plan, "notes": notes}
