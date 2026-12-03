"""ledger_write — 승인된 판정·레드라인을 의사결정 원장에 버전으로 남깁니다. 사람 승인 전에는 실행되지 않습니다."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from .. import store
from .context import ToolContext, ToolError


def ledger_write(ctx: ToolContext, record: dict) -> dict:
    if not ctx.approved:
        raise ToolError("사람 승인 전에는 원장에 기록할 수 없습니다 (ledger_write 는 승인 이후에만 실행).")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = json.dumps(record, ensure_ascii=False, sort_keys=True)
    version_id = f"V{now[:10].replace('-', '')}-{hashlib.sha256((body + now).encode()).hexdigest()[:8]}"
    con = store.ledger()
    with con:
        parent = con.execute("SELECT version_id FROM ledger_versions WHERE ticker=? AND memo_sha256=? ORDER BY approved_at"
                             " DESC LIMIT 1", (ctx.ticker, record.get("memo_sha256", ""))).fetchone()
        con.execute("INSERT INTO ledger_versions VALUES (?,?,?,?,?,?,?,?,?)",
                    (version_id, ctx.run_id, ctx.ticker, ctx.as_of, now, record.get("approver", "reviewer"),
                     record.get("memo_sha256", ""), parent["version_id"] if parent else None, record.get("note", "")))
        for v in record.get("verdicts", []):
            con.execute("INSERT INTO ledger_verdicts VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (version_id, v["claim_id"], v.get("claim_text", ""), v.get("claim_type", ""), v.get("verdict", ""),
                         v.get("rationale", ""), v.get("counter", ""), json.dumps(v.get("evidence", []), ensure_ascii=False),
                         json.dumps(v.get("calcs", []), ensure_ascii=False), v.get("human_response", "")))
        ids = []
        for i, r in enumerate(record.get("redlines", []), 1):
            rid = f"{version_id}-R{i}"
            ids.append(rid)
            con.execute("INSERT INTO ledger_redlines VALUES (?,?,?,?,?,?,?,?)",
                        (rid, version_id, ctx.ticker, r.get("title", ""), json.dumps(r.get("spec", {}), ensure_ascii=False),
                         ",".join(r.get("linked_claims", [])), "active", now))
    con.close()
    return {"version_id": version_id, "approved_at": now, "n_verdicts": len(record.get("verdicts", [])),
            "redline_ids": ids, "parent_version": parent["version_id"] if parent else None}
