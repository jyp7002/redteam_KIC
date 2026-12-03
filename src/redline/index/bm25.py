"""BM25 (Okapi) — 의존성 없이 numpy 로 구현. 숫자·티커·회계 용어의 정확 일치에 강합니다."""
from __future__ import annotations

import math
import re
from collections import Counter

import numpy as np

_TOKEN = re.compile(r"[a-z]+(?:'[a-z]+)?|\d+(?:[.,]\d+)*")
_STOP = frozenset("""a an and are as at be by for from has have in is it its of on or that the this to was were will with
we our us which their they not may can could would such also than other any these those been being""".split())


def tokenize(text: str) -> list[str]:
    out = []
    for t in _TOKEN.findall(text.lower()):
        if t in _STOP:
            continue
        if t[0].isdigit():
            t = t.replace(",", "")
        elif len(t) > 4 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]          # 가벼운 복수형 정규화 (customers → customer)
        out.append(t)
    return out


class BM25:
    def __init__(self, docs: list[str], k1: float = 1.4, b: float = 0.75):
        self.k1, self.b = k1, b
        self.n = len(docs)
        tfs = [Counter(tokenize(d)) for d in docs]
        self.doc_len = np.array([sum(tf.values()) for tf in tfs], dtype=np.float32)
        self.avg_len = float(self.doc_len.mean()) if self.n else 0.0
        post: dict[str, tuple[list[int], list[int]]] = {}
        for i, tf in enumerate(tfs):
            for term, f in tf.items():
                p = post.setdefault(term, ([], []))
                p[0].append(i)
                p[1].append(f)
        self.post = {t: (np.array(ix, dtype=np.int32), np.array(fs, dtype=np.float32)) for t, (ix, fs) in post.items()}

    def scores(self, query: str) -> np.ndarray:
        s = np.zeros(self.n, dtype=np.float32)
        if not self.n:
            return s
        for term in set(tokenize(query)):
            p = self.post.get(term)
            if p is None:
                continue
            ix, tf = p
            idf = math.log(1 + (self.n - len(ix) + 0.5) / (len(ix) + 0.5))
            norm = tf + self.k1 * (1 - self.b + self.b * self.doc_len[ix] / self.avg_len)
            s[ix] += idf * tf * (self.k1 + 1) / norm
        return s
