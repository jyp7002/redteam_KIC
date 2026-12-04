"""하이브리드 검색: BM25 순위 + 임베딩 순위를 RRF(Reciprocal Rank Fusion)로 결합.

기준일(as_of) 이후에 접수된 공시는 후보에서 제외합니다. 이 차단은 모델이 바꿀 수 없는 코드 규칙입니다.
"""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass

import numpy as np

from .bm25 import BM25
from .embed import DIM, get_embedder

RRF_K = 60
POOL = 60


@dataclass
class _CompanyIndex:
    rows: list[sqlite3.Row]
    bm25: BM25
    emb: np.ndarray | None        # (N, DIM) float32, 없으면 None
    filed: np.ndarray             # 접수일 문자열 배열
    by_id: dict[str, int]


class Searcher:
    def __init__(self, con: sqlite3.Connection, use_embeddings: bool = True):
        self.con = con
        self.use_embeddings = use_embeddings
        self._idx: dict[str, _CompanyIndex] = {}
        self._lock = threading.Lock()

    def _load(self, ticker: str) -> _CompanyIndex:
        with self._lock:
            if ticker in self._idx:
                return self._idx[ticker]
            rows = self.con.execute(
                "SELECT chunk_id, filing_key, form, filed_date, section, section_title, heading, kind, para_start,"
                " para_end, n_tokens, text FROM chunks WHERE ticker=? AND searchable=1 ORDER BY filed_date, filing_key, seq",
                (ticker,)).fetchall()
            texts = [f"{r['section_title']} {r['heading']}\n{r['text']}" for r in rows]
            emb = None
            if self.use_embeddings and rows:
                vecs = dict(self.con.execute(
                    "SELECT e.chunk_id, e.vec FROM chunk_emb e JOIN chunks c ON c.chunk_id=e.chunk_id WHERE c.ticker=?",
                    (ticker,)).fetchall())
                if len(vecs) >= len(rows) * 0.99:
                    emb = np.zeros((len(rows), DIM), dtype=np.float32)
                    for i, r in enumerate(rows):
                        v = vecs.get(r["chunk_id"])
                        if v is not None:
                            emb[i] = np.frombuffer(v, dtype=np.float16)
            ci = _CompanyIndex(rows, BM25(texts), emb, np.array([r["filed_date"] for r in rows]),
                               {r["chunk_id"]: i for i, r in enumerate(rows)})
            self._idx[ticker] = ci
            return ci

    def latest_scope(self, ticker: str, as_of: str) -> list[str]:
        """기준일 시점의 '현재 상태': 가장 최근 10-K 와, 그 10-K 가 다루는 회계연도 종료일 이후에 접수된 10-Q·8-K.

        실적 발표 8-K 는 10-K 보다 며칠~몇 주 먼저 나옵니다. 접수일이 아니라 회계연도 종료일을 기준으로 잘라야
        그 8-K(다음 해 가이던스가 실리는 문서)가 빠지지 않습니다.
        """
        k = self.con.execute("SELECT filing_key, filed_date, report_date FROM filings WHERE ticker=? AND form='10-K'"
                             " AND filed_date<=? ORDER BY filed_date DESC LIMIT 1", (ticker, as_of)).fetchone()
        if not k:
            return [r["filing_key"] for r in self.con.execute(
                "SELECT filing_key FROM filings WHERE ticker=? AND filed_date<=?", (ticker, as_of))]
        since = min(k["report_date"] or k["filed_date"], k["filed_date"])
        later = self.con.execute("SELECT filing_key FROM filings WHERE ticker=? AND filed_date>? AND filed_date<=?"
                                 " AND filing_key!=? AND form!='10-K'", (ticker, since, as_of, k["filing_key"])).fetchall()
        return [k["filing_key"]] + [r["filing_key"] for r in later]

    def search(self, ticker: str, query: str, as_of: str, *, forms: list[str] | None = None,
               sections: list[str] | None = None, filing_keys: list[str] | None = None,
               scope: str = "latest", top_k: int = 6) -> dict:
        ci = self._load(ticker)
        if not ci.rows:
            return {"hits": [], "mode": "empty", "n_candidates": 0}
        mask = ci.filed <= as_of                                   # ← 기준일 차단
        if filing_keys:
            fk = set(filing_keys)
            mask &= np.array([r["filing_key"] in fk for r in ci.rows])
        elif scope == "latest":
            fk = set(self.latest_scope(ticker, as_of))
            mask &= np.array([r["filing_key"] in fk for r in ci.rows])
        if forms:
            fs = set(forms)
            mask &= np.array([r["form"] in fs for r in ci.rows])
        if sections:
            ss = set(sections)
            mask &= np.array([r["section"] in ss for r in ci.rows])
        cand = np.flatnonzero(mask)
        if cand.size == 0:
            return {"hits": [], "mode": "empty", "n_candidates": 0}

        full = ci.bm25.scores(query)
        bm = full[cand]
        bm_order = [int(i) for i in cand[np.argsort(-bm)][:POOL] if full[i] > 0]
        rrf: dict[int, float] = {}
        ranks: dict[int, dict] = {}
        for rank, i in enumerate(bm_order):
            rrf[i] = rrf.get(i, 0) + 1 / (RRF_K + rank + 1)
            ranks.setdefault(i, {})["bm25"] = rank + 1
        mode = "bm25"
        emb = get_embedder() if (self.use_embeddings and ci.emb is not None) else None
        if emb is not None:
            q = emb.query(query)
            sims = ci.emb[cand] @ q
            for rank, j in enumerate(np.argsort(-sims)[:POOL]):
                i = int(cand[j])
                rrf[i] = rrf.get(i, 0) + 1 / (RRF_K + rank + 1)
                ranks.setdefault(i, {})["dense"] = rank + 1
            mode = "hybrid"
        top = sorted(rrf.items(), key=lambda kv: -kv[1])[:top_k]
        hits = []
        for i, score in top:
            r = ci.rows[i]
            hits.append({**{k: r[k] for k in r.keys()}, "score": round(score, 5), "ranks": ranks.get(i, {})})
        return {"hits": hits, "mode": mode, "n_candidates": int(cand.size)}

    def get_chunk(self, chunk_id: str) -> sqlite3.Row | None:
        return self.con.execute("SELECT * FROM chunks WHERE chunk_id=?", (chunk_id,)).fetchone()


def build_embeddings(con: sqlite3.Connection, batch_size: int = 16, log=print) -> int:
    """아직 임베딩이 없는 구획만 계산해 chunk_emb 에 float16 으로 저장합니다."""
    emb = get_embedder()
    if emb is None:
        return 0
    rows = con.execute("SELECT c.chunk_id, c.section_title, c.heading, c.text FROM chunks c LEFT JOIN chunk_emb e"
                       " ON e.chunk_id=c.chunk_id WHERE c.searchable=1 AND e.chunk_id IS NULL").fetchall()
    log(f"임베딩 대상 {len(rows):,}개")
    done = 0
    step = batch_size * 40
    for s in range(0, len(rows), step):
        part = rows[s:s + step]
        vecs = emb.passages([f"{r['section_title']} {r['heading']}\n{r['text']}" for r in part], batch_size)
        con.executemany("INSERT OR REPLACE INTO chunk_emb VALUES (?,?)",
                        [(r["chunk_id"], v.astype(np.float16).tobytes()) for r, v in zip(part, vecs)])
        con.commit()
        done += len(part)
        log(f"  {done:,}/{len(rows):,}")
    return done
