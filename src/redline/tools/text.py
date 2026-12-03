"""filing_search · filing_diff · quote_check — 공시 원문을 찾고, 전년과 비교하고, 인용문을 대조합니다."""
from __future__ import annotations

import difflib
import re
import unicodedata

from .context import ToolContext, ToolError

TOPICS = {
    "risk_factors": {"10-K": ["1A"], "10-Q": ["P2-1A"]},
    "mdna": {"10-K": ["7"], "10-Q": ["P1-2"]},
    "business": {"10-K": ["1"], "10-Q": []},
    "financial_notes": {"10-K": ["8"], "10-Q": ["P1-1"]},
    "market_risk": {"10-K": ["7A"], "10-Q": ["P1-3"]},
    "legal": {"10-K": ["3"], "10-Q": ["P2-1"]},
    "press_release": {"8-K": ["EX-99", "2.02", "7.01", "8.01"]},
}
SEC_LABEL = {"10-K": "Item", "10-Q": "", "8-K": "Item"}


def _location(r) -> str:
    sec = r["section"]
    if r["form"] == "10-Q" and "-" in sec:
        part, item = sec.split("-", 1)
        sec_txt = f"Part {'I' if part == 'P1' else 'II'} Item {item}"
    elif sec.startswith("EX"):
        sec_txt = "Exhibit 99"
    else:
        sec_txt = f"Item {sec}"
    parts = [f"{sec_txt} {r['section_title']}".strip()]
    if r["heading"]:
        parts.append(r["heading"][:80])
    para = f"문단 {r['para_start']}" if r["para_start"] == r["para_end"] else f"문단 {r['para_start']}–{r['para_end']}"
    return " › ".join(parts) + f" · {para}"


def _sections_for(topics: list[str], forms: list[str] | None) -> list[str] | None:
    if not topics:
        return None
    out: list[str] = []
    for t in topics:
        if t in TOPICS:
            for form, keys in TOPICS[t].items():
                if not forms or form in forms:
                    out += keys
        else:
            out.append(t)      # 'P1-2', '7' 같은 원래 키도 허용
    return out or None


# ── filing_search ────────────────────────────────────────────────────────────
def filing_search(ctx: ToolContext, company: str, query: str, forms: list[str], topics: list[str], scope: str,
                  filing_key: str, top_k: int) -> dict:
    co = ctx.company(company)
    if co["role"] != "target":
        raise ToolError(f"{co['ticker']} 는 peer 로만 수집되어 원문 검색 대상이 아닙니다. 수치는 xbrl_facts·peer_frames 로 확인하세요.")
    if not query.strip():
        raise ToolError("query 가 비어 있습니다.")
    fk = None
    if filing_key.strip():
        row = ctx.con.execute("SELECT filed_date FROM filings WHERE filing_key=? AND ticker=?", (filing_key, co["ticker"])).fetchone()
        if row is None:
            raise ToolError(f"공시 '{filing_key}' 를 찾을 수 없습니다.")
        if row["filed_date"] > ctx.as_of:
            raise ToolError(f"공시 '{filing_key}' 는 기준일({ctx.as_of}) 이후({row['filed_date']})에 접수되어 열람할 수 없습니다.")
        fk = [filing_key]
    res = ctx.searcher.search(co["ticker"], query, ctx.as_of, forms=forms or None,
                              sections=_sections_for(topics, forms or None), filing_keys=fk,
                              scope="all" if scope == "all" else "latest", top_k=max(1, min(int(top_k), 10)))
    hits = []
    for h in res["hits"]:
        ctx.seen_chunks[h["chunk_id"]] = h["text"]
        hits.append({"chunk_id": h["chunk_id"], "filing": h["filing_key"], "form": h["form"], "filed": h["filed_date"],
                     "location": _location(h), "kind": h["kind"], "text": h["text"]})
    out = {"company": co["ticker"], "as_of": ctx.as_of, "search_mode": res["mode"], "n_candidates": res["n_candidates"],
           "hits": hits}
    if not hits:
        out["note"] = "조건에 맞는 문단이 없습니다. 검색어를 영어 회계 용어로 바꾸거나 scope='all', topics=[] 로 넓혀 보세요."
    return out


# ── filing_diff ──────────────────────────────────────────────────────────────
_WORD = re.compile(r"[a-z]+|\d+(?:[.,]\d+)*%?")
_NUMS = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")


def _paras(ctx: ToolContext, filing_key: str, sections: list[str]) -> list[dict]:
    q = ",".join("?" * len(sections))
    rows = ctx.con.execute(f"SELECT chunk_id, kind, heading, text FROM chunks WHERE filing_key=? AND section IN ({q}) ORDER BY seq",
                           (filing_key, *sections)).fetchall()
    out = []
    for r in rows:
        parts = [r["text"]] if r["kind"] == "table" else r["text"].split("\n")
        for p in parts:
            if len(p) >= 40:
                out.append({"chunk_id": r["chunk_id"], "heading": r["heading"], "text": p, "kind": r["kind"],
                            "words": frozenset(_WORD.findall(p.lower()))})
    return out


def _pick_filing(ctx: ToolContext, ticker: str, form: str, before: str | None = None) -> str | None:
    q = "SELECT filing_key FROM filings WHERE ticker=? AND form=? AND filed_date<=?"
    args: list = [ticker, form, ctx.as_of]
    if before:
        q += " AND filed_date<(SELECT filed_date FROM filings WHERE filing_key=?)"
        args.append(before)
    row = ctx.con.execute(q + " ORDER BY filed_date DESC LIMIT 1", args).fetchone()
    return row["filing_key"] if row else None


def filing_diff(ctx: ToolContext, company: str, topic: str, form: str, newer: str, older: str, query: str,
                max_items: int) -> dict:
    co = ctx.company(company)
    if co["role"] != "target":
        raise ToolError(f"{co['ticker']} 는 원문이 수집되지 않은 peer 입니다.")
    if form not in ("10-K", "10-Q"):
        raise ToolError("form 은 10-K 또는 10-Q 입니다.")
    newer = newer.strip() or _pick_filing(ctx, co["ticker"], form)
    if not newer:
        raise ToolError(f"기준일 {ctx.as_of} 이전에 접수된 {form} 이 없습니다.")
    older = older.strip() or _pick_filing(ctx, co["ticker"], form, before=newer)
    if not older:
        raise ToolError(f"{newer} 보다 앞선 {form} 이 수집 범위에 없습니다.")
    meta = {}
    for k in (newer, older):
        row = ctx.con.execute("SELECT form, filed_date FROM filings WHERE filing_key=? AND ticker=?", (k, co["ticker"])).fetchone()
        if row is None:
            raise ToolError(f"공시 '{k}' 를 찾을 수 없습니다.")
        if row["filed_date"] > ctx.as_of:
            raise ToolError(f"공시 '{k}' 는 기준일({ctx.as_of}) 이후에 접수되어 열람할 수 없습니다.")
        meta[k] = row
    if topic not in TOPICS:
        raise ToolError(f"topic 은 {list(TOPICS)} 중 하나입니다.")
    new_p = _paras(ctx, newer, TOPICS[topic].get(meta[newer]["form"], []) or ["?"])
    old_p = _paras(ctx, older, TOPICS[topic].get(meta[older]["form"], []) or ["?"])
    if not new_p or not old_p:
        raise ToolError(f"'{topic}' 구간을 두 공시 모두에서 찾지 못했습니다 ({newer}: {len(new_p)}문단, {older}: {len(old_p)}문단).")

    def key(t: str) -> str:
        return re.sub(r"\W+", "", t.lower())

    old_keys = {key(p["text"]) for p in old_p}
    new_keys = {key(p["text"]) for p in new_p}
    new_rest = [p for p in new_p if key(p["text"]) not in old_keys]
    old_rest = [p for p in old_p if key(p["text"]) not in new_keys]
    added, changed, used = [], [], set()
    for p in new_rest:
        best, best_j = None, 0.0
        for i, o in enumerate(old_rest):
            if i in used or not p["words"] or not o["words"]:
                continue
            j = len(p["words"] & o["words"]) / len(p["words"] | o["words"])
            if j > best_j:
                best, best_j = i, j
        if best is not None and best_j >= 0.55:
            used.add(best)
            o = old_rest[best]
            n_new = set(_NUMS.findall(p["text"])) - set(_NUMS.findall(o["text"]))
            n_old = set(_NUMS.findall(o["text"])) - set(_NUMS.findall(p["text"]))
            changed.append({"chunk_id": p["chunk_id"], "old_chunk_id": o["chunk_id"], "heading": p["heading"],
                            "similarity": round(best_j, 2), "numbers_now": sorted(n_new)[:12],
                            "numbers_before": sorted(n_old)[:12], "now": _changed_part(o["text"], p["text"]),
                            "before": _changed_part(p["text"], o["text"]), "_text": p["text"] + " " + o["text"]})
        else:
            added.append({"chunk_id": p["chunk_id"], "heading": p["heading"], "text": p["text"][:700], "_text": p["text"]})
    removed = [{"chunk_id": o["chunk_id"], "heading": o["heading"], "text": o["text"][:700], "_text": o["text"]}
               for i, o in enumerate(old_rest) if i not in used]

    terms = [t.lower() for t in re.split(r"[\s,;]+", query) if len(t) >= 3]

    def rank(items: list[dict]) -> list[dict]:
        if terms:
            scored = [(sum(t in it["_text"].lower() for t in terms), it) for it in items]
            items = [it for s, it in sorted(scored, key=lambda x: -x[0]) if s > 0]
        else:
            items = sorted(items, key=lambda it: -(len(it.get("numbers_now", [])) * 200 + len(it["_text"])))
        out = []
        for it in items[:max(1, min(int(max_items), 8))]:
            it = {k: v for k, v in it.items() if k != "_text"}
            out.append(it)
        return out

    totals = {"added": len(added), "removed": len(removed), "changed": len(changed),
              "unchanged": len(new_p) - len(new_rest)}
    res = {"company": co["ticker"], "topic": topic, "newer": newer, "older": older, "totals": totals,
           "added": rank(added), "changed": rank(changed), "removed": rank(removed),
           "note": "added = 새 공시에만 있는 문단, removed = 이전 공시에만 있던 문단, changed = 문장이 바뀐 문단 (숫자 변화 포함)."}
    for cat in ("added", "changed", "removed"):
        for it in res[cat]:
            for cid in (it["chunk_id"], it.get("old_chunk_id")):
                if cid and cid not in ctx.seen_chunks:
                    row = ctx.con.execute("SELECT text FROM chunks WHERE chunk_id=?", (cid,)).fetchone()
                    if row:
                        ctx.seen_chunks[cid] = row["text"]
    return res


def _changed_part(a: str, b: str, limit: int = 600) -> str:
    """b 에서 a 와 달라진 문장만 뽑습니다 (원문 그대로)."""
    sa = set(re.split(r"(?<=[.;])\s+", a))
    parts = [s for s in re.split(r"(?<=[.;])\s+", b) if s not in sa]
    return (" … ".join(parts) or b)[:limit]


# ── quote_check ──────────────────────────────────────────────────────────────
_TRANS = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
                        "−": "-", " ": " ", "|": " "})


def normalize_quote(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).translate(_TRANS).lower()
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s*([,.;:()%$])\s*", r"\1", s)
    return s.strip(" \"'.")


def match_quote(quote: str, text: str) -> dict:
    """인용문이 원문에 그대로 있는지 검사. '...'·'…' 는 중간 생략으로 보고 조각이 순서대로 있는지 확인합니다."""
    nt = normalize_quote(text)
    pieces = [normalize_quote(p) for p in re.split(r"\.{3,}|…|\[\.\.\.\]", quote)]
    pieces = [p for p in pieces if p]
    if not pieces or sum(len(p) for p in pieces) < 12:
        return {"match": False, "mode": "too_short", "similarity": 0.0,
                "detail": "인용문이 너무 짧습니다 (12자 이상의 원문 구절이 필요)."}
    pos, ok = 0, True
    for p in pieces:
        i = nt.find(p, pos)
        if i < 0:
            ok = False
            break
        pos = i + len(p)
    if ok:
        return {"match": True, "mode": "exact" if len(pieces) == 1 else "exact_with_ellipsis", "similarity": 1.0}
    joined = " ".join(pieces)
    sm = difflib.SequenceMatcher(None, joined, nt, autojunk=False)
    m = sm.find_longest_match(0, len(joined), 0, len(nt))
    lo = max(0, m.b - m.a)
    window = nt[lo:lo + len(joined) + 20]
    sim = difflib.SequenceMatcher(None, joined, window, autojunk=False).ratio()
    return {"match": False, "mode": "none", "similarity": round(sim, 3), "closest_passage": window[:400],
            "detail": "원문에 이 문장이 그대로 있지 않습니다. 원문을 글자 그대로 옮기거나 다른 근거를 찾으세요."}


def quote_check(ctx: ToolContext, chunk_id: str, quote: str) -> dict:
    row = ctx.con.execute("SELECT chunk_id, ticker, filed_date, text FROM chunks WHERE chunk_id=?", (chunk_id.strip(),)).fetchone()
    if row is None:
        raise ToolError(f"chunk_id '{chunk_id}' 가 없습니다. filing_search·filing_diff 결과의 chunk_id 를 그대로 쓰세요.")
    if row["filed_date"] > ctx.as_of:
        raise ToolError(f"'{chunk_id}' 는 기준일({ctx.as_of}) 이후에 접수된 공시의 문단입니다.")
    return {"chunk_id": chunk_id, **match_quote(quote, row["text"])}
