"""정답 키의 형식과 검증. 키의 모든 수치·인용은 스냅샷에 대해 코드로 다시 확인합니다.

  python -m redline.eval.keys eval/memos/dev/*.key.json      # 통과하지 못하면 종료 코드 1
"""
from __future__ import annotations

import glob
import json
import sys
from pathlib import Path

from .. import config, memo as memo_mod
from ..tools import ToolError, facts, text
from .tool import ctx_for

MEMO_DIR = config.ROOT / "eval" / "memos"
HARD = ["수치 오류", "기간 혼동", "단위·통화 오류", "낡은 정보"]      # 사실 오류: '반박'만 탐지로 인정
SOFT = ["체리피킹", "누락된 리스크"]                                  # 해석 오류: '반박' 또는 '약함'을 탐지로 인정
TYPES = HARD + SOFT
N_ERRORS, MIN_NORMAL = 6, 9


def load(path: str | Path) -> dict:
    p = Path(path)
    key = json.loads(p.read_text(encoding="utf-8"))
    key["path"] = str(p)
    key["text"] = memo_mod.load_memo((p.parent / key["memo"]).read_bytes(), key["memo"])
    return key


def all_keys(split: str | None = None) -> list[dict]:
    pats = [MEMO_DIR / s / "*.key.json" for s in ([split] if split else ["dev", "eval"])]
    return [load(f) for pat in pats for f in sorted(glob.glob(str(pat)))]


def period_type(label: str) -> str:
    if label.endswith("말"):
        return "instant"
    if "누적" in label:
        return "YTD"
    return "Q" if " Q" in label else "FY"


def true_value(ctx, ticker: str, chk: dict) -> tuple[float, str]:
    """키의 metric 검사 1건에 대해 스냅샷의 실제 값을 구합니다."""
    t = chk.get("company", ticker)
    ptype, mode = period_type(chk["period"]), chk.get("mode", "value")
    if isinstance(chk["metric"], list):          # 여러 지표의 합 (예: 현금 + 단기 유가증권)
        vals = [true_value(ctx, ticker, {**chk, "metric": m, "mode": "value"}) for m in chk["metric"]]
        return sum(v for v, _ in vals), vals[0][1]
    pts = facts.select(ctx, t, chk["metric"], ptype)
    idx = next((i for i, p in enumerate(pts) if p.label == chk["period"]), None)
    if idx is None:
        raise ToolError(f"{t} {chk['metric']} 에 기간 '{chk['period']}' 이 없습니다. 있는 기간: {[p.label for p in pts[:8]]}")
    if mode == "value":
        return pts[idx].value, pts[idx].unit
    v = facts._metric_value(ctx, t, chk["metric"], ptype, mode, idx)
    if v is None:
        raise ToolError(f"{t} {chk['metric']} {chk['period']} 의 {mode} 를 계산할 수 없습니다.")
    return v["value"], "percent"


def equals(memo: float, true: float, unit: str) -> bool:
    return abs(memo - true) <= 0.6 if unit == "percent" else abs(memo - true) <= abs(true) * 0.01


def differs(memo: float, true: float, unit: str) -> bool:
    return abs(memo - true) >= 1.5 if unit == "percent" else abs(memo - true) >= abs(true) * 0.03


def peer_holds(ctx, ticker: str, chk: dict) -> tuple[bool, str]:
    r = facts.peer_frames(ctx, ticker, chk["metric"], chk.get("period_type", "FY"), chk.get("mode", "value"), 1, [])
    st = r["periods"][0]["stats"]
    if "target" not in st:
        raise ToolError("peer 비교 값을 구할 수 없습니다.")
    holds = {"highest": st["target_rank"] == 1, "lowest": st["target_rank"] == st["of"],
             "above_median": st["target"] > st["peer_median"], "below_median": st["target"] < st["peer_median"]}[chk["says"]]
    return holds, f"대상 {st['target']} · 순위 {st['target_rank']}/{st['of']} · peer 중앙값 {st['peer_median']}"


def run_check(ctx, ticker: str, chk: dict) -> tuple[bool, str]:
    kind = chk.get("kind")
    if kind == "metric":
        true, unit = true_value(ctx, ticker, chk)
        ok = {"equals": equals, "differs": differs}[chk["expect"]](float(chk["memo"]), true, unit)
        shown = f"{true:.2f}%" if unit == "percent" else facts.fmt_num(true, unit)
        return ok, f"{chk.get('company', ticker)} {chk['metric']} {chk['period']} {chk.get('mode', 'value')} = {shown} · 메모 {chk['memo']} · 기대 {chk['expect']}"
    if kind == "peer":
        holds, info = peer_holds(ctx, ticker, chk)
        return holds == bool(chk["expect"]), f"peer {chk['metric']}/{chk.get('mode', 'value')} '{chk['says']}' → {holds} ({info}) · 기대 {chk['expect']}"
    if kind == "quote":
        r = text.quote_check(ctx, str(chk["chunk_id"]), chk["quote"])
        return r["match"], f"인용 {chk['chunk_id']} 일치 {r['match']} ({r['mode']})"
    return False, f"알 수 없는 검사 종류: {kind}"


def validate(key: dict) -> list[str]:
    """문제 목록을 돌려줍니다 (비어 있으면 통과). 통과한 검사는 '  ok' 줄로 함께 출력합니다."""
    problems: list[str] = []
    ctx = ctx_for(key["ticker"], key["as_of"])
    spans = []
    squashed, _ = memo_mod._squash(key["text"])
    for it in key["items"]:
        tag = f"{it.get('id', '?')} [{it.get('label')}]"
        span = memo_mod.find_span(key["text"], it.get("match", ""))
        if span is None:
            problems.append(f"{tag}: match 구절이 메모에 없습니다: {it.get('match')!r}")
            continue
        if squashed.count(memo_mod._squash(it["match"])[0]) != 1:
            problems.append(f"{tag}: match 구절이 메모에 두 번 이상 나옵니다. 더 길게 잡으세요: {it['match']!r}")
        spans.append((span, tag))
        label, checks = it.get("label"), it.get("checks", [])
        if label not in ("error", "normal", "judgement"):
            problems.append(f"{tag}: label 은 error·normal·judgement 중 하나")
            continue
        if label == "judgement":
            continue
        if not checks:
            problems.append(f"{tag}: 검사(checks)가 없습니다.")
        if label == "error":
            if it.get("type") not in TYPES:
                problems.append(f"{tag}: type 은 {TYPES} 중 하나")
            if not it.get("truth", "").strip():
                problems.append(f"{tag}: truth (공시가 실제로 말하는 내용) 가 비었습니다.")
            if it.get("type") in HARD and not any(c.get("expect") in ("differs", False) for c in checks):
                problems.append(f"{tag}: 사실 오류는 메모 값이 공시와 다름을 보이는 검사(expect: differs 또는 false)가 필요합니다.")
        else:
            if any(c.get("expect") in ("differs", False) for c in checks):
                problems.append(f"{tag}: 정상 주장의 검사는 모두 일치(equals / true)여야 합니다.")
        for c in checks:
            try:
                ok, info = run_check(ctx, key["ticker"], c)
            except (ToolError, KeyError, ValueError) as e:
                ok, info = False, f"검사 실행 실패: {e}"
            print(f"  {'ok ' if ok else 'BAD'} {tag} {info}")
            if not ok:
                problems.append(f"{tag}: {info}")
    spans.sort()
    for (a, ta), (b, tb) in zip(spans, spans[1:]):
        if b[0] < a[1]:
            problems.append(f"{ta} 와 {tb} 의 match 구절이 겹칩니다.")
    errs = [it for it in key["items"] if it.get("label") == "error"]
    if sorted(e.get("type", "") for e in errs) != sorted(TYPES):
        problems.append(f"오류는 유형별로 하나씩 {N_ERRORS}건이어야 합니다. 지금: {[e.get('type') for e in errs]}")
    n_normal = sum(1 for it in key["items"] if it.get("label") == "normal")
    if n_normal < MIN_NORMAL:
        problems.append(f"정상 주장은 {MIN_NORMAL}건 이상이어야 합니다. 지금 {n_normal}건")
    return problems


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    paths = argv if argv is not None else sys.argv[1:]
    files = [f for p in paths for f in sorted(glob.glob(p))] or [k["path"] for k in all_keys()]
    bad = 0
    for f in files:
        key = load(f)
        print(f"== {key['memo_id']} ({key['split']}) · {key['ticker']} · 기준일 {key['as_of']}")
        problems = validate(key)
        for p in problems:
            print(f"  문제: {p}")
        print("  → 통과" if not problems else f"  → 문제 {len(problems)}건")
        bad += bool(problems)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
