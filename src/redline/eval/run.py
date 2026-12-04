"""평가 실행: 메모마다 시스템(A0·A1·A2)을 돌려 결과를 eval/results/<시스템>/<메모>.json 에 저장합니다.

  python -m redline.eval.run --split dev --system A2            # 이미 있는 결과는 건너뜀 (--force 로 다시 실행)
  python -m redline.eval.run --split eval --system A0 A1 A2

  주장 분해는 메모마다 한 번만 하고(eval/results/claims/<메모>.json) 세 시스템이 같은 결과를 씁니다.
  분해에 든 호출·시간·비용은 각 시스템의 사용량에 더해 보고합니다.

  A0  단일 프롬프트 (도구·공시 없음)
  A1  검색·도구 + 검증만 (반증 탐색·판정 뒤 재탐색·사전 부검 없음)   = mode verify_only
  A2  REDLINE 전체
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from .. import config, graph, runtime
from ..agents import planner
from . import baseline, keys

RESULT_DIR = config.ROOT / "eval" / "results"
SYSTEMS = {"A0": "단일 프롬프트", "A1": "검색·도구 + 검증만", "A2": "REDLINE 전체"}


def result_path(system: str, memo_id: str):
    return RESULT_DIR / system / f"{memo_id}.json"


def claims_path(memo_id: str):
    return RESULT_DIR / "claims" / f"{memo_id}.json"


def shared_claims(key: dict, force: bool = False) -> dict:
    """메모의 주장 분해 결과. 없으면 한 번 만들어 저장합니다. {claims, notes, usage}"""
    path = claims_path(key["memo_id"])
    if path.exists() and not force:
        return json.loads(path.read_text(encoding="utf-8"))
    rt = runtime.create(key["ticker"], key["as_of"], persist=False)
    claims, notes = planner.extract_claims(rt, key["text"])
    u = rt.budget.snapshot()
    out = {"memo_id": key["memo_id"], "claims": claims, "notes": notes,
           "usage": {"calls": u["calls"], "seconds": u["seconds"], "usd": u["usd"]}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def run_one(system: str, key: dict, echo=None) -> dict:
    shared = shared_claims(key)
    claims = shared["claims"]
    if system == "A0":
        out = baseline.run(key["text"], key["ticker"], key["as_of"], claims=claims)
    else:
        state = graph.start_run(key["text"], key["ticker"], key["as_of"], mode="full" if system == "A2" else "verify_only",
                                echo=echo, claims=claims)
        flags = [{"id": c["id"], "text": c["text"], "span": c.get("span"), "type": c["type"],
                  **{k: state["verdicts"].get(c["id"], {}).get(k) for k in ("verdict", "error_type", "cited", "round")}}
                 for c in state.get("claims", [])]
        out = {"flags": flags, "usage": state["usage"], "status": state["status"], "run_id": state["run_id"], "state": state}
    for k in ("calls", "seconds", "usd"):           # 공유한 주장 분해의 몫을 더해 메모 1건의 전체 사용량으로 보고
        out["usage"][k] = round(out["usage"][k] + shared["usage"][k], 4)
    out["usage"]["shared_extract"] = shared["usage"]
    return {"system": system, "memo_id": key["memo_id"], "ticker": key["ticker"], "as_of": key["as_of"], "split": key["split"],
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"), **out}


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="redline.eval.run")
    ap.add_argument("--split", choices=["dev", "eval"], required=True)
    ap.add_argument("--system", nargs="+", choices=list(SYSTEMS), default=["A2"])
    ap.add_argument("--memo", nargs="*", help="메모 ID 를 지정하면 그것만 실행")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    todo = [k for k in keys.all_keys(a.split) if not a.memo or k["memo_id"] in a.memo]
    total = 0.0
    for system in a.system:
        for key in todo:
            path = result_path(system, key["memo_id"])
            if path.exists() and not a.force:
                print(f"[{system}] {key['memo_id']}: 결과가 이미 있어 건너뜀")
                continue
            print(f"[{system}] {key['memo_id']} 실행 중…", flush=True)
            try:
                res = run_one(system, key)
            except Exception as e:  # 한 건이 실패해도 나머지는 계속합니다.
                print(f"[{system}] {key['memo_id']} 실패: {type(e).__name__}: {e}", flush=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
            u = res["usage"]
            total += u["usd"]
            print(f"[{system}] {key['memo_id']}: LLM {u['calls']}회 · {u['seconds']:.0f}초 · ${u['usd']:.2f}"
                  + (f" · 한도 도달: {u['stopped']}" if u.get("stopped") else ""), flush=True)
    print(f"이번 실행 비용 합계 ${total:.2f}")


if __name__ == "__main__":
    main()
