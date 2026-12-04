"""저장된 실행을 JSON 으로 내보내고, 새 환경의 원장에 다시 넣습니다 (재현 모드).

데모 서버는 처음 켜질 때 demo/runs/*.json 을 원장에 넣어, 모델을 호출하지 않고도 결과와 진행 기록을 보여 줍니다.

  python -m redline.demo export <run_id>      # demo/runs/<run_id>.json (승인·감시 기록 포함)
  python -m redline.demo seed                 # demo/runs/*.json 을 원장에 넣음 (이미 있으면 건너뜀)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from . import config, store

DEMO_DIR = config.ROOT / "demo" / "runs"
AUTO_ID = {"events", "monitor_events"}      # id 가 자동 증가인 표: 넣을 때 id 를 새로 매김


def _rows(con, sql: str, args: tuple) -> list[dict]:
    return [dict(r) for r in con.execute(sql, args)]


def _in(values: list[str]) -> str:
    return ",".join("?" * len(values)) or "''"


def export(run_id: str, out_dir: Path | None = None) -> Path:
    con = store.ledger()
    versions = _rows(con, "SELECT * FROM ledger_versions WHERE run_id=?", (run_id,))
    vids = [v["version_id"] for v in versions]
    run_ids = [run_id] + [r["run_id"] for v in vids for r in con.execute("SELECT run_id FROM runs WHERE run_id LIKE ?", (f"M-{v}-%",))]
    redlines = _rows(con, f"SELECT * FROM ledger_redlines WHERE version_id IN ({_in(vids)})", tuple(vids))
    rids = [r["redline_id"] for r in redlines]
    tables = {
        "runs": _rows(con, f"SELECT * FROM runs WHERE run_id IN ({_in(run_ids)})", tuple(run_ids)),
        "events": _rows(con, f"SELECT * FROM events WHERE run_id IN ({_in(run_ids)}) ORDER BY id", tuple(run_ids)),
        "ledger_versions": versions,
        "ledger_verdicts": _rows(con, f"SELECT * FROM ledger_verdicts WHERE version_id IN ({_in(vids)})", tuple(vids)),
        "ledger_redlines": redlines,
        "monitor_events": _rows(con, f"SELECT * FROM monitor_events WHERE redline_id IN ({_in(rids)}) ORDER BY id", tuple(rids)),
    }
    con.close()
    if not tables["runs"]:
        raise SystemExit(f"없는 실행입니다: {run_id}")
    out = (out_dir or DEMO_DIR) / f"{run_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"run_id": run_id, "tables": tables}, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def seed(src_dir: Path | None = None) -> list[str]:
    """demo/runs 의 실행을 원장에 넣습니다. 이미 있는 실행은 건드리지 않습니다. 넣은 실행 ID 목록을 돌려줍니다."""
    files = sorted((src_dir or DEMO_DIR).glob("*.json"))
    if not files:
        return []
    con = store.ledger()
    added = []
    for f in files:
        data = json.loads(f.read_text(encoding="utf-8"))
        if con.execute("SELECT 1 FROM runs WHERE run_id=?", (data["run_id"],)).fetchone():
            continue
        with con:
            for table, rows in data["tables"].items():
                for row in rows:
                    if table in AUTO_ID:
                        row = {k: v for k, v in row.items() if k != "id"}
                    cols = list(row)
                    con.execute(f"INSERT OR IGNORE INTO {table} ({','.join(cols)}) VALUES ({_in(cols)})", tuple(row[c] for c in cols))
        added.append(data["run_id"])
    con.close()
    return added


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    args = argv if argv is not None else sys.argv[1:]
    if len(args) == 2 and args[0] == "export":
        print(f"내보냄: {export(args[1])}")
    elif args == ["seed"]:
        print(f"원장에 넣은 실행: {seed() or '없음 (이미 있거나 demo/runs 가 비어 있음)'}")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
