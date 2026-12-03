"""임베딩 색인 생성:  python -m redline.index.build"""
from __future__ import annotations

import sys
import time

from .. import store
from .hybrid import build_embeddings


def main():
    t0 = time.time()
    con = store.corpus(readonly=False)
    n = build_embeddings(con, log=lambda m: print(m, flush=True))
    total = con.execute("SELECT COUNT(*) FROM chunk_emb").fetchone()[0]
    print(f"완료: 새로 {n:,}개, 전체 {total:,}개, {time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    sys.exit(main())
