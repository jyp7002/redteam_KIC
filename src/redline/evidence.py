"""근거 검증. 모델이 제출한 근거(인용문·수치 ID·계산 ID)를 코드가 원본과 대조해, 통과한 것만 판정 단계로 넘깁니다.

- 인용문: 해당 문단 원문에 글자 그대로 있어야 함 (quote_check 와 같은 규칙)
- 수치 ID: 기준일 이전에 접수된 공시 값이어야 함
- 계산 ID: 이번 실행에서 calc 도구가 만든 결과여야 함
"""
from __future__ import annotations

from . import fiscal
from .tools import ToolContext, execute
from .tools.facts import fmt_num
from .tools.text import _location

FORM_KO = {"10-K": "10-K", "10-Q": "10-Q", "8-K": "8-K"}


def filing_source(ctx: ToolContext, filing_key: str) -> dict:
    r = ctx.con.execute("SELECT ticker, form, label, filed_date, url FROM filings WHERE filing_key=?", (filing_key,)).fetchone()
    if r is None:
        return {"source": filing_key, "url": "", "filed": ""}
    return {"source": f"{r['ticker']} {r['form']} {r['label']}", "url": r["url"] or "", "filed": r["filed_date"]}


def check_quote(ctx: ToolContext, chunk_id: str, quote: str, agent: str) -> dict:
    """quote_check 도구를 코드가 직접 실행합니다 (도구 사용 기록에 남음)."""
    import json
    out, err = execute(ctx, "quote_check", {"chunk_id": chunk_id, "quote": quote}, agent=agent)
    if err:
        return {"match": False, "detail": out}
    return json.loads(out)


def resolve_fact(ctx: ToolContext, ref: str) -> dict | None:
    ref = ref.strip()
    if ref.startswith("F") and ref[1:].isdigit():
        r = ctx.con.execute(
            "SELECT f.*, c.ticker, c.fye, fl.filing_key, fl.url FROM facts f JOIN companies c ON c.cik=f.cik"
            " LEFT JOIN filings fl ON fl.accession=f.accession WHERE f.fact_id=?", (int(ref[1:]),)).fetchone()
        if r is None or r["filed_date"] > ctx.as_of:
            return None
        period = fiscal.period_label(r["start_date"], r["end_date"], r["fye"])
        return {"kind": "fact", "ref": ref, "company": r["ticker"], "tag": r["concept"], "period": period,
                "value": r["val"], "unit": r["unit"], "display": fmt_num(r["val"], r["unit"]), "filed": r["filed_date"],
                "source": (f"{r['ticker']} {r['form']} · XBRL" if not r["filing_key"] else
                           filing_source(ctx, r["filing_key"])["source"] + " · XBRL"),
                "url": r["url"] or "", "text": f"{r['ticker']} {r['concept']} {period} = {fmt_num(r['val'], r['unit'])}"}
    if ref.startswith("D"):
        v = ctx.derived.get(ref)
        if v is None:
            return None
        return {"kind": "fact", "ref": ref, "company": v.company, "tag": v.meta.get("tag", ""), "period": v.label,
                "value": v.value, "unit": v.unit, "display": fmt_num(v.value, v.unit), "filed": v.meta.get("filed", ""),
                "source": "XBRL 누적값의 차이로 계산", "url": "", "derived_from": v.meta.get("derived_from", []),
                "text": f"{v.label} = {fmt_num(v.value, v.unit)}"}
    return None


def resolve_calc(ctx: ToolContext, ref: str) -> dict | None:
    k = ctx.calcs.get(ref.strip())
    if not k:
        return None
    return {"kind": "calc", "ref": ref.strip(), "label": k["label"], "expression": k["expression"], "steps": k["steps"],
            "result": k["result"], "unit": k["unit"], "operands": k["operands"], "text": f"{k['label']}: {k['steps']}"}


def validate(ctx: ToolContext, raw: dict, agent: str) -> tuple[list[dict], list[dict]]:
    """제출된 근거 한 묶음 → (통과한 근거, 폐기한 근거). 순서는 계산 → 수치 → 인용."""
    ok: list[dict] = []
    bad: list[dict] = []
    seen: set = set()
    for ref in raw.get("calc_ids", []):
        if ref in seen:
            continue
        seen.add(ref)
        item = resolve_calc(ctx, ref)
        (ok if item else bad).append(item or {"kind": "calc", "ref": ref, "why": "이번 실행의 calc 결과가 아님"})
    for ref in raw.get("fact_ids", []):
        if ref in seen:
            continue
        seen.add(ref)
        item = resolve_fact(ctx, ref)
        (ok if item else bad).append(item or {"kind": "fact", "ref": ref, "why": "없는 수치 ID 이거나 기준일 이후 접수"})
    for ev in raw.get("evidence", []):
        cid, quote = (ev.get("chunk_id") or "").strip(), (ev.get("quote") or "").strip()
        if not cid or not quote or (cid, quote) in seen:
            continue
        seen.add((cid, quote))
        row = ctx.con.execute("SELECT * FROM chunks WHERE chunk_id=?", (cid,)).fetchone()
        if row is None:
            bad.append({"kind": "quote", "chunk_id": cid, "quote": quote, "why": "없는 문단 ID"})
            continue
        res = check_quote(ctx, cid, quote, agent)
        if not res.get("match"):
            bad.append({"kind": "quote", "chunk_id": cid, "quote": quote, "why": "원문과 일치하지 않음",
                        "similarity": res.get("similarity"), "closest": res.get("closest_passage", "")})
            continue
        src = filing_source(ctx, row["filing_key"])
        ok.append({"kind": "quote", "chunk_id": cid, "quote": quote, "match": res.get("mode", "exact"),
                   "source": f"{src['source']} (접수 {src['filed']})", "location": _location(row), "url": src["url"],
                   "filed": src["filed"], "text": f"{src['source']} · {_location(row)}: \"{quote}\""})
    return ok, bad


def quote_failures(ctx: ToolContext, raws: list[dict]) -> list[dict]:
    """제출 전에 미리 보는 검사: 원문과 맞지 않는 인용만 돌려줍니다 (모델에게 고칠 기회를 주기 위함)."""
    from .tools.text import match_quote
    out = []
    for raw in raws:
        for ev in raw.get("evidence", []):
            cid, quote = (ev.get("chunk_id") or "").strip(), (ev.get("quote") or "").strip()
            if not cid or not quote:
                continue
            row = ctx.con.execute("SELECT text, filed_date FROM chunks WHERE chunk_id=?", (cid,)).fetchone()
            if row is None:
                out.append({"chunk_id": cid, "quote": quote[:200], "problem": "없는 chunk_id"})
            elif row["filed_date"] > ctx.as_of:
                out.append({"chunk_id": cid, "quote": quote[:200], "problem": "기준일 이후 공시"})
            else:
                m = match_quote(quote, row["text"])
                if not m["match"]:
                    out.append({"chunk_id": cid, "quote": quote[:200], "problem": m.get("detail", "불일치"),
                                "closest_passage": m.get("closest_passage", "")})
    return out
