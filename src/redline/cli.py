"""명령줄 실행.

    python -m redline.cli run examples/memo_nvda.md --ticker NVDA --as-of 2025-03-31
    python -m redline.cli approve <run_id>
    python -m redline.cli monitor <version_id> --as-of 2025-06-01
    python -m redline.cli show <run_id>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import config, graph, memo, monitor, report


def _echo(ev: dict):
    t = ev.get("type")
    if t == "stage":
        print(f"[{ev['ts'][11:19]}] {ev.get('agent', ''):<10} {ev.get('text', '')}", flush=True)
    elif t == "tool":
        mark = "·" if ev.get("ok") else "✗"
        print(f"[{ev['ts'][11:19]}]   {mark} {ev.get('agent', ''):<10} {ev['name']}: {ev.get('summary', '')}", flush=True)
    elif t == "llm":
        b = ev.get("budget", {})
        if ev.get("ok"):
            print(f"[{ev['ts'][11:19]}]   ↳ {ev['agent']:<10} {ev.get('label', '')} · 입력 {ev['in'] + ev['cache_read'] + ev['cache_write']:,}"
                  f" (캐시 {ev['cache_read']:,}) · 출력 {ev['out']:,} · ${ev['usd']:.3f} · {ev['ms'] / 1000:.0f}s"
                  f" | 누적 {b.get('calls')}회 ${b.get('usd', 0):.2f}", flush=True)
        else:
            print(f"[{ev['ts'][11:19]}]   ✗ {ev['agent']} {ev.get('error', '')}", flush=True)
    elif t == "note":
        print(f"[{ev['ts'][11:19]}]   ! {ev.get('agent', '')}: {ev.get('text', '')}", flush=True)


def _save(state: dict) -> Path:
    out = config.DATA_DIR / "runs"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{state['run_id']}.json").write_text(json.dumps(state, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    md = out / f"{state['run_id']}.md"
    md.write_text(report.to_markdown(state), encoding="utf-8")
    return md


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="redline")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="메모 1건 실행 (승인 직전까지)")
    r.add_argument("memo")
    r.add_argument("--ticker", required=True)
    r.add_argument("--as-of", required=True, help="기준일 YYYY-MM-DD")
    r.add_argument("--mode", default="full", choices=["full", "verify_only"])
    r.add_argument("--approve", action="store_true", help="실행 후 바로 승인 (평가·테스트용)")
    r.add_argument("--quiet", action="store_true")
    a = sub.add_parser("approve", help="대기 중인 실행을 승인하고 원장에 기록")
    a.add_argument("run_id")
    a.add_argument("--approver", default="reviewer")
    a.add_argument("--reject", action="store_true")
    m = sub.add_parser("monitor", help="승인된 레드라인을 새 기준일로 재점검")
    m.add_argument("version_id")
    m.add_argument("--as-of", required=True)
    s = sub.add_parser("show", help="저장된 실행 결과 보기")
    s.add_argument("run_id")
    args = ap.parse_args(argv)

    if args.cmd == "run":
        path = Path(args.memo)
        text = memo.load_memo(path.read_bytes(), path.name)
        state = graph.start_run(text, args.ticker, args.as_of, mode=args.mode, echo=None if args.quiet else _echo)
        if args.approve and state["status"] == "awaiting_approval":
            state = graph.resume_run(state["run_id"], {"approved": True, "approver": "cli"})
        md = _save(state)
        print("\n" + report.to_markdown(state))
        print(f"\n저장: {md}\n실행 ID: {state['run_id']} · 상태: {state['status']}")
        if state["status"] == "awaiting_approval":
            print(f"승인하려면: python -m redline.cli approve {state['run_id']}")
    elif args.cmd == "approve":
        state = graph.resume_run(args.run_id, {"approved": not args.reject, "approver": args.approver})
        _save(state)
        print(f"상태: {state['status']}" + (f" · 원장 버전 {state['ledger']['version_id']}" if state.get("ledger") else ""))
    elif args.cmd == "monitor":
        rep = monitor.check(args.version_id, args.as_of, echo=_echo)
        print("\n" + report.monitor_markdown(rep))
    elif args.cmd == "show":
        state = graph.load_run(args.run_id)
        if state is None:
            print("없는 실행입니다.")
            return 1
        print(report.to_markdown(state))
    return 0


if __name__ == "__main__":
    sys.exit(main())
