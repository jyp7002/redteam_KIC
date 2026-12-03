"""도구 실행 문맥. 기준일·대상 기업·승인 여부처럼 '모델이 바꿀 수 없는 값'은 여기서만 정해집니다."""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from ..index.hybrid import Searcher


class ToolError(Exception):
    """도구가 요청을 거부하거나 계산을 중단할 때. 메시지는 모델에게 그대로 전달됩니다."""


@dataclass
class Val:
    """계산에 쓰이는 값 하나: 숫자 + 단위 + 기간 종류 + 출처."""
    value: float
    unit: str                      # USD, percent, pp, ratio, shares, USD/shares, ...
    kind: str | None = None        # instant | Q | 6M | 9M | FY | other | None(스칼라)
    start: str | None = None
    end: str | None = None
    label: str = ""
    ref: str = ""                  # F123 / D4 / K2 / literal
    company: str = ""
    meta: dict = field(default_factory=dict)


@dataclass
class ToolContext:
    con: sqlite3.Connection
    searcher: Searcher
    ticker: str
    as_of: str                                           # YYYY-MM-DD, 코드가 강제
    approved: bool = False                               # 사람 승인 이후에만 True
    run_id: str = ""
    derived: dict[str, Val] = field(default_factory=dict)        # D#: 도구가 계산한 분기값 등
    calcs: dict[str, dict] = field(default_factory=dict)         # K#: calc 결과
    seen_chunks: dict[str, str] = field(default_factory=dict)    # 모델에게 보여 준 구획
    on_event: Callable[[dict], None] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _company_cache: dict[str, Any] = field(default_factory=dict)

    def company(self, ticker: str) -> sqlite3.Row:
        t = (ticker or self.ticker).upper().strip()
        if t in self._company_cache:
            return self._company_cache[t]
        row = self.con.execute("SELECT * FROM companies WHERE ticker=?", (t,)).fetchone()
        if row is None:
            known = [r["ticker"] for r in self.con.execute("SELECT ticker FROM companies ORDER BY ticker")]
            raise ToolError(f"'{t}' 는 수집된 기업이 아닙니다. 사용 가능: {', '.join(known)}")
        self._company_cache[t] = row
        return row

    def peers(self, ticker: str | None = None) -> list[sqlite3.Row]:
        co = self.company(ticker or self.ticker)
        return self.con.execute(
            "SELECT c.*, p.same_sic, p.mentioned, p.basis FROM peers p JOIN companies c ON c.cik=p.peer_cik"
            " WHERE p.cik=? ORDER BY c.ticker", (co["cik"],)).fetchall()

    def new_id(self, prefix: str, store: dict) -> str:
        with self._lock:
            i = len(store) + 1
            return f"{prefix}{i}"

    def emit(self, event: dict):
        if self.on_event:
            self.on_event(event)
