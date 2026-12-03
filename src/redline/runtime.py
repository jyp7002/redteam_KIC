"""실행 1건의 런타임: 도구 문맥, 모델 호출 계층, 한도, 진행 기록.

그래프 상태에는 직렬화 가능한 값만 두고, 연결·클라이언트 같은 객체는 여기에 둡니다.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from . import config, store
from .index.hybrid import Searcher
from .llm import LLM, Budget
from .tools import ToolContext


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class EventSink:
    """진행 기록. 메모리와 원장 DB(events)에 함께 남겨 화면이 실시간으로 읽고, 나중에 재현할 수 있게 합니다."""

    def __init__(self, run_id: str, persist: bool = True, echo: Callable[[dict], None] | None = None):
        self.run_id = run_id
        self.events: list[dict] = []
        self.echo = echo
        self._lock = threading.Lock()
        self._con = store.ledger() if persist else None

    def emit(self, ev: dict):
        ev = {"ts": now_iso(), **ev}
        with self._lock:
            self.events.append(ev)
            if self._con is not None:
                self._con.execute("INSERT INTO events (run_id, ts, agent, kind, payload_json) VALUES (?,?,?,?,?)",
                                  (self.run_id, ev["ts"], ev.get("agent", ""), ev.get("type", ""),
                                   json.dumps(ev, ensure_ascii=False, default=str)))
                self._con.commit()
        if self.echo:
            self.echo(ev)


@dataclass
class Runtime:
    run_id: str
    ctx: ToolContext
    llm: Any
    budget: Budget
    sink: EventSink
    limits: config.Limits = field(default_factory=config.Limits)

    def emit(self, ev: dict):
        self.sink.emit(ev)

    def stage(self, agent: str, status: str, **kw):
        self.emit({"type": "stage", "agent": agent, "status": status, **kw})


RUNTIMES: dict[str, Runtime] = {}
_searchers: dict[str, Searcher] = {}
_lock = threading.Lock()


def shared_searcher(con) -> Searcher:
    """색인은 프로세스에서 한 번만 올립니다 (스냅샷 파일 기준)."""
    key = str(config.CORPUS_DB)
    with _lock:
        if key not in _searchers:
            _searchers[key] = Searcher(con)
        return _searchers[key]


def new_run_id() -> str:
    return time.strftime("R%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def create(ticker: str, as_of: str, *, run_id: str | None = None, limits: config.Limits | None = None,
           llm: Any = None, con=None, searcher: Searcher | None = None, persist: bool = True,
           echo: Callable[[dict], None] | None = None) -> Runtime:
    run_id = run_id or new_run_id()
    limits = limits or config.Limits()
    con = con or store.corpus()
    sink = EventSink(run_id, persist=persist, echo=echo)
    ctx = ToolContext(con, searcher or shared_searcher(con), ticker.upper(), as_of, run_id=run_id, on_event=sink.emit)
    ctx.company(ticker)                      # 수집되지 않은 기업이면 여기서 멈춤
    budget = Budget(limits)
    if llm is None:
        llm = LLM(budget, on_event=sink.emit)
    else:
        llm.budget, llm.on_event = budget, sink.emit
    rt = Runtime(run_id, ctx, llm, budget, sink, limits)
    RUNTIMES[run_id] = rt
    return rt


def get(run_id: str) -> Runtime:
    return RUNTIMES[run_id]
