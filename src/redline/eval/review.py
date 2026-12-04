"""수동 검토표: 판정이 인용한 원문이 그 판정을 실제로 뒷받침하는지 사람이 확인할 표본을 뽑습니다.

  python -m redline.eval.review --split eval --system A2 --n 40

인용 일치율(코드 검사)은 '인용문이 원문에 있는가'만 봅니다. '그 인용이 판정의 근거가 되는가'는 코드로 잴 수 없어 표본을 사람이 읽습니다.
- 표본: 반박·약함 판정의 원문 인용과 확인 판정의 원문 인용을 절반씩, 난수 씨앗을 고정해 뽑습니다 (판정당 인용 1건).
- 출력: eval/results/review_<split>_<시스템>.csv (엑셀에서 열어 '지지' 열에 O · 부분 · X 를 적음) 와 같은 내용의 .md
- 채점: --tally 로 적어 넣은 결과를 집계합니다.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys

from ..report import evidence_index
from . import keys
from .run import RESULT_DIR, result_path

FIELDS = ["no", "memo", "claim", "판정", "오류 유형", "주장", "판정 이유", "인용 원문", "출처", "링크", "지지", "메모"]
MARKS = {"O": "지지", "부분": "부분 지지", "X": "지지하지 않음"}


def candidates(split: str, system: str) -> list[dict]:
    rows = []
    for key in keys.all_keys(split):
        path = result_path(system, key["memo_id"])
        if not path.exists():
            continue
        state = json.loads(path.read_text(encoding="utf-8")).get("state") or {}
        ev = evidence_index(state)
        text = {c["id"]: c["text"] for c in state.get("claims", [])}
        for cid, v in (state.get("verdicts") or {}).items():
            quotes = [ev[i] for i in v.get("cited") or [] if i in ev and ev[i]["kind"] == "quote"]
            if quotes and v["verdict"] in ("반박", "약함", "확인"):
                rows.append({"memo": key["memo_id"], "claim": cid, "판정": v["verdict"], "오류 유형": v.get("error_type", ""),
                             "주장": text.get(cid, ""), "판정 이유": v.get("reason", ""), "quotes": quotes})
    return rows


def sample(rows: list[dict], n: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    doubt = [r for r in rows if r["판정"] != "확인"]
    ok = [r for r in rows if r["판정"] == "확인"]
    rng.shuffle(doubt)
    rng.shuffle(ok)
    half = min(len(doubt), n - min(len(ok), n // 2))
    picked = doubt[:half] + ok[:n - half]
    out = []
    for i, r in enumerate(sorted(picked, key=lambda r: (r["memo"], int(r["claim"][1:]))), 1):
        q = rng.choice(r["quotes"])
        out.append({"no": i, **{k: r[k] for k in ("memo", "claim", "판정", "오류 유형", "주장", "판정 이유")},
                    "인용 원문": q["quote"], "출처": q.get("source", ""), "링크": q.get("url", ""), "지지": "", "메모": ""})
    return out


def write(rows: list[dict], split: str, system: str, pool: int, seed: int):
    base = RESULT_DIR / f"review_{split}_{system}"
    with open(base.with_suffix(".csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    md = [f"# 인용 지지 여부 수동 검토표 ({split} · {system})", "",
          f"원문 인용이 붙은 판정 {pool}건 가운데 {len(rows)}건 (씨앗 {seed}). '지지' 열: O = 인용이 판정을 뒷받침함, 부분 = 일부만, X = 무관하거나 반대.", ""]
    for r in rows:
        md += [f"## {r['no']}. {r['memo']} {r['claim']} · {r['판정']}" + (f" ({r['오류 유형']})" if r["오류 유형"] not in ("", "없음") else ""),
               "", f"- 주장: {r['주장']}", f"- 판정 이유: {r['판정 이유']}", f"- 인용 원문: “{r['인용 원문']}”",
               f"- 출처: {r['출처']} {r['링크']}", f"- 지지: {r['지지']}", ""]
    base.with_suffix(".md").write_text("\n".join(md), encoding="utf-8")
    return base


def tally(split: str, system: str) -> dict:
    path = (RESULT_DIR / f"review_{split}_{system}").with_suffix(".csv")
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    marks = [r["지지"].strip() for r in rows]
    done = [m for m in marks if m in MARKS]
    return {"n": len(rows), "reviewed": len(done), **{MARKS[k]: done.count(k) for k in MARKS}}


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="redline.eval.review")
    ap.add_argument("--split", choices=["dev", "eval"], required=True)
    ap.add_argument("--system", default="A2")
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--seed", type=int, default=20261222)
    ap.add_argument("--tally", action="store_true", help="적어 넣은 검토 결과를 집계")
    a = ap.parse_args(argv)
    if a.tally:
        print(json.dumps(tally(a.split, a.system), ensure_ascii=False))
        return
    pool = candidates(a.split, a.system)
    rows = sample(pool, a.n, a.seed)
    base = write(rows, a.split, a.system, len(pool), a.seed)
    print(f"원문 인용이 붙은 판정 {len(pool)}건 가운데 {len(rows)}건을 뽑았습니다: {base}.csv / .md")


if __name__ == "__main__":
    main()
