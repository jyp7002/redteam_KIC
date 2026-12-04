"""SQLite 저장소. 공시 스냅샷(corpus)과 의사결정 원장(ledger)을 서로 다른 파일로 둡니다."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from . import config

CORPUS_SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    cik INTEGER PRIMARY KEY, ticker TEXT UNIQUE, name TEXT, sic TEXT, sic_desc TEXT,
    fye TEXT, role TEXT                      -- role: target | peer
);
CREATE TABLE IF NOT EXISTS filings (
    filing_key TEXT PRIMARY KEY,             -- 예: NVDA-10K-FY2026, NVDA-10Q-FY2027Q2, BA-8K-20260728
    accession TEXT UNIQUE, cik INTEGER, ticker TEXT, form TEXT,
    filed_date TEXT, accepted_at TEXT, report_date TEXT, label TEXT, items TEXT,
    primary_doc TEXT, url TEXT, sha256 TEXT, fetched_at TEXT, n_chunks INTEGER
);
CREATE INDEX IF NOT EXISTS ix_filings_cik ON filings(cik, filed_date);
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,               -- {filing_key}#{seq}
    filing_key TEXT, cik INTEGER, ticker TEXT, form TEXT, filed_date TEXT,
    seq INTEGER, section TEXT, section_title TEXT, heading TEXT, kind TEXT,
    para_start INTEGER, para_end INTEGER, n_tokens INTEGER, searchable INTEGER, text TEXT
);
CREATE INDEX IF NOT EXISTS ix_chunks_filing ON chunks(filing_key, seq);
CREATE INDEX IF NOT EXISTS ix_chunks_cik ON chunks(cik, filed_date);
CREATE TABLE IF NOT EXISTS chunk_emb (chunk_id TEXT PRIMARY KEY, vec BLOB);
CREATE TABLE IF NOT EXISTS facts (
    fact_id INTEGER PRIMARY KEY, cik INTEGER, taxonomy TEXT, concept TEXT, unit TEXT,
    start_date TEXT, end_date TEXT, val REAL, accession TEXT, fy INTEGER, fp TEXT, form TEXT,
    filed_date TEXT, frame TEXT
);
CREATE INDEX IF NOT EXISTS ix_facts_lookup ON facts(cik, concept, end_date, filed_date);
CREATE TABLE IF NOT EXISTS concepts (
    cik INTEGER, taxonomy TEXT, concept TEXT, label TEXT, n_facts INTEGER,
    PRIMARY KEY (cik, taxonomy, concept)
);
CREATE TABLE IF NOT EXISTS peers (
    cik INTEGER, peer_cik INTEGER, same_sic INTEGER, mentioned INTEGER, basis TEXT,
    PRIMARY KEY (cik, peer_cik)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, memo_title TEXT, ticker TEXT, as_of TEXT, memo_sha256 TEXT, memo_text TEXT,
    started_at TEXT, finished_at TEXT, status TEXT, usage_json TEXT, state_json TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, run_id TEXT, ts TEXT, agent TEXT, kind TEXT, payload_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_run ON events(run_id, id);
-- 승인 이후에만 기록되는 원장 (ledger_write)
CREATE TABLE IF NOT EXISTS ledger_versions (
    version_id TEXT PRIMARY KEY, run_id TEXT, ticker TEXT, as_of TEXT, approved_at TEXT, approver TEXT,
    memo_sha256 TEXT, parent_version TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS ledger_verdicts (
    version_id TEXT, claim_id TEXT, claim_text TEXT, claim_type TEXT, verdict TEXT, rationale TEXT,
    counter TEXT, evidence_json TEXT, calcs_json TEXT, human_response TEXT,
    PRIMARY KEY (version_id, claim_id)
);
CREATE TABLE IF NOT EXISTS ledger_redlines (
    redline_id TEXT PRIMARY KEY, version_id TEXT, ticker TEXT, title TEXT, spec_json TEXT,
    linked_claims TEXT, status TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS monitor_events (
    id INTEGER PRIMARY KEY, redline_id TEXT, checked_at TEXT, as_of TEXT, value REAL, threshold REAL,
    breached INTEGER, detail_json TEXT
);
"""


def connect(path: Path | str | None = None, schema: str = CORPUS_SCHEMA, readonly: bool = False) -> sqlite3.Connection:
    path = Path(path or config.CORPUS_DB)
    if readonly:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, check_same_thread=False, timeout=30)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path, check_same_thread=False, timeout=30)
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(schema)
    con.row_factory = sqlite3.Row
    return con


class PerThread:
    """스레드마다 따로 여는 읽기 전용 연결.

    검증과 반증 묶음은 여러 스레드에서 동시에 돕니다. sqlite3 연결 하나를 스레드들이 같이 쓰면
    같은 SQL 의 준비된 문장을 서로 덮어써서 오류가 나거나 빈 결과가 돌아옵니다. 그래서 연결은 스레드별로 둡니다.
    """

    def __init__(self, opener):
        self._open = opener
        self._local = threading.local()

    def _con(self) -> sqlite3.Connection:
        con = getattr(self._local, "con", None)
        if con is None:
            con = self._local.con = self._open()
        return con

    def execute(self, sql: str, params=()):
        return self._con().execute(sql, params)

    def close(self):
        con = getattr(self._local, "con", None)
        if con is not None:
            con.close()
            self._local.con = None


def corpus(readonly: bool = True) -> sqlite3.Connection | PerThread:
    if not readonly:
        return connect(config.CORPUS_DB, CORPUS_SCHEMA)
    path = config.CORPUS_DB                     # 여는 시점의 경로를 고정
    return PerThread(lambda: connect(path, CORPUS_SCHEMA, readonly=True))


def ledger() -> sqlite3.Connection:
    return connect(config.LEDGER_DB, LEDGER_SCHEMA)
