"""채점: 정답 키와 결과를 메모 위치로 맞춰 탐지율·오탐률·인용 일치·시간·비용을 냅니다.

  python -m redline.eval.score --split dev            # 표를 출력하고 eval/results/score_<split>.{md,json} 에 저장

채점 규칙 (실행 전에 고정)
- 대응: 키 항목의 구절과 결과 주장의 메모 내 위치가 겹치고, 주장 문장이 키 구절의 글자·숫자를 담고 있으면 같은 것으로 봅니다
  (한 문장에 주장이 여럿일 때 옆 주장의 판정이 섞이지 않게 함). 여러 주장이 대응하면 가장 무거운 판정(반박 > 약함 > 검증 불가 > 확인)을 씁니다.
- 해석 오류 2종(체리피킹·누락된 리스크)은 오류가 수치 자체가 아니라 그 문장이 내린 결론에 있습니다. 그래서 키 구절이 든 문장 안의
  주장 전체를 대응시킵니다 (작성 규칙상 오류 항목은 다른 키 항목과 문장을 나누어 쓰지 않습니다). dev 실행 뒤, eval 실행 전에 추가한 규칙입니다.
- 세 시스템은 메모마다 같은 주장 분해 결과를 쓰므로 대응도 같습니다.
- 탐지: 사실 오류 4종(수치 오류·기간 혼동·단위·통화 오류·낡은 정보)은 '반박'일 때만,
  해석 오류 2종(체리피킹·누락된 리스크)은 '반박' 또는 '약함'일 때 탐지로 셉니다. '반박만' 기준도 함께 보고합니다.
- 오탐: 정상 주장이 '반박'으로 판정된 경우. '약함'으로 판정된 비율은 따로 보고합니다.
- 인용 일치: 판정이 인용한 원문 인용을 스냅샷 원문과 다시 대조합니다 (실행 때의 검사와 별개로 수행).
- judgement 항목(전망·의견)은 채점하지 않습니다.
"""
from __future__ import annotations

import argparse
import json
import re
import sys

from .. import memo as memo_mod, store
from ..tools.text import match_quote
from . import keys
from .run import RESULT_DIR, SYSTEMS, result_path

SEVERITY = {"반박": 3, "약함": 2, "검증 불가": 1, "확인": 0, None: 0}


def _overlaps(a, b) -> bool:
    inter = min(a[1], b[1]) - max(a[0], b[0])
    return inter > 0 and inter >= 0.5 * min(a[1] - a[0], b[1] - b[0])


def _bigrams(s: str) -> set[str]:
    q, _ = memo_mod._squash(s)
    q = q.replace(",", "")
    return {q[i:i + 2] for i in range(len(q) - 1)}


def _numbers(s: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?", s.replace(",", "")))


def affinity(match: str, claim_text: str) -> float:
    """키 구절의 글자(2글자 단위)가 주장 문장에 얼마나 들어 있는가. 키 구절에 숫자가 있는데 주장에 그 숫자가 하나도 없으면 절반."""
    mb = _bigrams(match)
    a = len(mb & _bigrams(claim_text)) / max(1, len(mb))
    nums = _numbers(match)
    return a * 0.5 if nums and not (nums & _numbers(claim_text)) else a


def judge_item(text: str, item: dict, flags: list[dict]) -> dict:
    """키 항목 하나에 대응하는 결과 주장들과, 그 가운데 가장 무거운 판정.

    한 문장에 주장이 여럿이면 위치만으로는 옆 주장까지 잡히므로, 내용이 맞는 주장만 남깁니다.
    """
    span = memo_mod.find_span(text, item["match"])
    if item.get("type") in keys.SOFT:           # 해석 오류: 그 문장 안의 주장 전체
        s, e = memo_mod.sentence_at(text, span)
        hits = [f for f in flags if f.get("span") and min(e, f["span"][1]) - max(s, f["span"][0]) > 0.5 * (f["span"][1] - f["span"][0])]
    else:
        cands = [(affinity(item["match"], f["text"] + " " + text[f["span"][0]:f["span"][1]] if _tight(span, f["span"]) else f["text"]), f)
                 for f in flags if f.get("span") and _overlaps(span, f["span"])]
        best = max((a for a, _ in cands), default=0.0)
        hits = [f for a, f in cands if a >= 0.3 and a >= 0.5 * best]
    worst = max(hits, key=lambda f: SEVERITY.get(f.get("verdict"), 0), default=None)
    return {"claims": [f["id"] for f in hits], "verdict": worst.get("verdict") if worst else None,
            "error_type": worst.get("error_type") if worst else None}


def _tight(key_span, claim_span) -> bool:
    """주장이 가리킨 메모 구절이 키 구절과 거의 같은 범위인가 (문장 전체가 아니라 그 부분만 가리킴)."""
    inter = min(key_span[1], claim_span[1]) - max(key_span[0], claim_span[0])
    return inter >= 0.6 * (claim_span[1] - claim_span[0])


def detected(item_type: str, verdict: str | None) -> bool:
    return verdict == "반박" or (item_type in keys.SOFT and verdict == "약함")


def citations(result: dict, con) -> tuple[int, int]:
    """(판정이 인용한 원문 인용 수, 그 가운데 원문과 일치하고 기준일 이전인 수). 스냅샷과 다시 대조합니다."""
    state = result.get("state")
    if not state:
        return 0, 0
    from ..report import evidence_index
    ev = evidence_index(state)
    cited = {i for v in (state.get("verdicts") or {}).values() for i in v.get("cited") or []}
    n = ok = 0
    for i in sorted(cited):
        e = ev.get(i)
        if not e or e["kind"] != "quote":
            continue
        n += 1
        row = con.execute("SELECT text, filed_date FROM chunks WHERE chunk_id=?", (e["chunk_id"],)).fetchone()
        ok += bool(row and row["filed_date"] <= result["as_of"] and match_quote(e["quote"], row["text"])["match"])
    return n, ok


def score_memo(key: dict, result: dict, con) -> dict:
    rows = []
    for it in key["items"]:
        if it["label"] == "judgement":
            continue
        j = judge_item(key["text"], it, result["flags"])
        row = {"id": it["id"], "label": it["label"], "type": it.get("type", ""), "match": it["match"], **j}
        if it["label"] == "error":
            row["detected"] = detected(it["type"], j["verdict"])
            row["strict"] = j["verdict"] == "반박"
            row["type_ok"] = row["detected"] and j["error_type"] == it["type"]
            # 참고 지표: 해석 오류도 구절 단위로만 대응시켰을 때 (문장 단위 규칙을 더하기 전의 방식)
            jp = judge_item(key["text"], {k: v for k, v in it.items() if k != "type"}, result["flags"])
            row["detected_phrase"] = detected(it["type"], jp["verdict"])
        else:
            row["false_positive"] = j["verdict"] == "반박"
            row["doubted"] = j["verdict"] == "약함"
        rows.append(row)
    n_cite, ok_cite = citations(result, con)
    u = result["usage"]
    return {"memo_id": key["memo_id"], "items": rows, "n_cited_quotes": n_cite, "ok_cited_quotes": ok_cite,
            "calls": u["calls"], "seconds": u["seconds"], "usd": u["usd"], "stopped": u.get("stopped") or "",
            "n_claims": len(result["flags"])}


def wilson(k: int, n: int, z: float = 1.96) -> list[float] | None:
    """비율 k/n 의 95% Wilson 구간. 표본이 작아(오류 48건) 점추정만으로는 목표 달성 여부를 말하기 어렵기 때문에 함께 냅니다."""
    if not n:
        return None
    p = k / n
    mid = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / (1 + z * z / n)
    return [round(max(0.0, mid - half), 4), round(min(1.0, mid + half), 4)]


def aggregate(memos: list[dict]) -> dict:
    errs = [r for m in memos for r in m["items"] if r["label"] == "error"]
    norm = [r for m in memos for r in m["items"] if r["label"] == "normal"]
    n_cite, ok_cite = sum(m["n_cited_quotes"] for m in memos), sum(m["ok_cited_quotes"] for m in memos)

    def rate(k, n):
        return round(k / n, 4) if n else None

    by_type = {t: [sum(r["detected"] for r in errs if r["type"] == t), sum(1 for r in errs if r["type"] == t)] for t in keys.TYPES}
    det = sum(r["detected"] for r in errs)
    fp = sum(r["false_positive"] for r in norm)
    return {"n_memos": len(memos), "n_errors": len(errs), "detected": det, "detection_rate": rate(det, len(errs)),
            "detection_ci": wilson(det, len(errs)), "false_positive_ci": wilson(fp, len(norm)),
            "detected_phrase": sum(r["detected_phrase"] for r in errs),
            "detection_rate_phrase": rate(sum(r["detected_phrase"] for r in errs), len(errs)),
            "per_memo_detected": {m["memo_id"]: [sum(r["detected"] for r in m["items"] if r["label"] == "error"),
                                                 sum(1 for r in m["items"] if r["label"] == "error")] for m in memos},
            "unmatched_normals": sum(1 for r in norm if not r["claims"]),
            "max_calls": max((m["calls"] for m in memos), default=None),
            "strict_rate": rate(sum(r["strict"] for r in errs), len(errs)),
            "type_accuracy": rate(sum(r["type_ok"] for r in errs), det),
            "by_type": by_type, "n_normal": len(norm), "false_positives": sum(r["false_positive"] for r in norm),
            "false_positive_rate": rate(sum(r["false_positive"] for r in norm), len(norm)),
            "doubt_rate": rate(sum(r["doubted"] for r in norm), len(norm)),
            "unmatched_errors": sum(1 for r in errs if not r["claims"]),
            "n_cited_quotes": n_cite, "citation_match": rate(ok_cite, n_cite),
            "avg_seconds": round(sum(m["seconds"] for m in memos) / len(memos), 1) if memos else None,
            "max_seconds": max((m["seconds"] for m in memos), default=None),
            "avg_usd": round(sum(m["usd"] for m in memos) / len(memos), 3) if memos else None,
            "max_usd": max((m["usd"] for m in memos), default=None),
            "avg_calls": round(sum(m["calls"] for m in memos) / len(memos), 1) if memos else None,
            "stopped": sum(1 for m in memos if m["stopped"])}


def pct(x) -> str:
    return "-" if x is None else f"{x * 100:.1f}%"


def table(split: str, agg: dict[str, dict]) -> str:
    out = [f"## 평가 결과 ({split})", "",
           "| 시스템 | 메모 | 탐지율 | 반박만 기준 | 오탐률 | 정상을 '약함'으로 | 유형 진단 | 인용 일치 | 평균 시간 | 평균 비용 |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for s, a in agg.items():
        cite = "-" if not a["n_cited_quotes"] else f"{pct(a['citation_match'])} ({a['n_cited_quotes']}건)"
        out.append(f"| {s} {SYSTEMS[s]} | {a['n_memos']} | {pct(a['detection_rate'])} ({a['detected']}/{a['n_errors']}) | {pct(a['strict_rate'])} | "
                   f"{pct(a['false_positive_rate'])} ({a['false_positives']}/{a['n_normal']}) | {pct(a['doubt_rate'])} | {pct(a['type_accuracy'])} | "
                   f"{cite} | {a['avg_seconds']}초 | ${a['avg_usd']} |")
    out += ["", "95% 구간 (Wilson): " + " · ".join(
        f"{s} 탐지율 {pct(a['detection_ci'][0])}~{pct(a['detection_ci'][1])}, 오탐률 {pct(a['false_positive_ci'][0])}~{pct(a['false_positive_ci'][1])}"
        for s, a in agg.items())]
    out += ["", "해석 오류 2종도 구절 단위로만 대응시키면 (문장 단위 규칙을 더하기 전의 방식, 참고): " + " · ".join(
        f"{s} {pct(a['detection_rate_phrase'])} ({a['detected_phrase']}/{a['n_errors']})" for s, a in agg.items())]
    out += ["", "한도(LLM 60회 · 600초 · $3) 대비 최댓값: " + " · ".join(
        f"{s} {a['max_calls']}회 · {a['max_seconds']:.0f}초 · ${a['max_usd']:.2f}" + (f" (한도 도달 {a['stopped']}건)" if a["stopped"] else "")
        for s, a in agg.items())]
    out += ["", "### 오류 유형별 탐지 (탐지/주입)", "", "| 시스템 | " + " | ".join(keys.TYPES) + " |", "|---|" + "---|" * len(keys.TYPES)]
    for s, a in agg.items():
        out.append(f"| {s} | " + " | ".join(f"{a['by_type'][t][0]}/{a['by_type'][t][1]}" for t in keys.TYPES) + " |")
    return "\n".join(out)


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="redline.eval.score")
    ap.add_argument("--split", choices=["dev", "eval"], required=True)
    ap.add_argument("--detail", action="store_true", help="메모·항목별 결과도 출력")
    a = ap.parse_args(argv)
    ks = keys.all_keys(a.split)
    con = store.corpus()
    agg, detail = {}, {}
    for system in SYSTEMS:
        memos = []
        for key in ks:
            p = result_path(system, key["memo_id"])
            if p.exists():
                memos.append(score_memo(key, json.loads(p.read_text(encoding="utf-8")), con))
        if memos:
            agg[system], detail[system] = aggregate(memos), memos
    if not agg:
        print("채점할 결과가 없습니다. 먼저 python -m redline.eval.run 을 실행하세요.")
        return
    md = table(a.split, agg)
    print(md)
    if a.detail:
        for system, memos in detail.items():
            for m in memos:
                print(f"\n[{system}] {m['memo_id']} · 주장 {m['n_claims']}건 · LLM {m['calls']}회 · {m['seconds']:.0f}초 · ${m['usd']:.2f}"
                      + (f" · 한도 도달: {m['stopped']}" if m["stopped"] else ""))
                for r in m["items"]:
                    flag = ("탐지" if r["detected"] else "놓침") if r["label"] == "error" else \
                        ("오탐" if r["false_positive"] else "의심" if r["doubted"] else "정상")
                    print(f"  {r['id']:3s} {flag:3s} {r['type'] or '정상':9s} → {r['verdict'] or '(대응 주장 없음)'}"
                          f"{' (' + r['error_type'] + ')' if r.get('error_type') not in (None, '없음') else ''} {r['claims']} · {r['match'][:36]}")
    RESULT_DIR.mkdir(parents=True, exist_ok=True)
    (RESULT_DIR / f"score_{a.split}.md").write_text(md + "\n", encoding="utf-8")
    (RESULT_DIR / f"score_{a.split}.json").write_text(json.dumps({"summary": agg, "memos": detail}, ensure_ascii=False, indent=1),
                                                     encoding="utf-8")


if __name__ == "__main__":
    main()
