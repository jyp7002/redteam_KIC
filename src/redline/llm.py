"""Claude 호출 계층과 메모 1건당 한도(호출 수·시간·비용) 추적.

- 모든 모델 호출은 LLM.create 하나를 지납니다. 호출 전에 한도를 확인하고, 호출 후 실제 사용량으로 비용을 더합니다.
- 조사 단계(Verifier·Challenger)는 판정·사전 부검 몫을 남겨 두고 멈춥니다 (protected=False).
- 테스트에서는 같은 인터페이스의 FakeLLM 으로 바꿔 끼웁니다.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import config


class BudgetExceeded(Exception):
    """메모당 한도에 도달. 메시지는 사용자에게 그대로 보여 줍니다."""


class LLMOutputError(Exception):
    """모델 출력이 약속한 형식이 아님 (잘림, 거절, JSON 오류)."""


@dataclass
class Budget:
    limits: config.Limits = field(default_factory=config.Limits)
    t0: float = field(default_factory=time.time)
    calls: int = 0
    usd: float = 0.0
    tokens: dict = field(default_factory=lambda: {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0})
    by_role: dict = field(default_factory=dict)
    stopped: str = ""                       # 한도에 걸렸다면 그 이유
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def elapsed(self) -> float:
        return time.time() - self.t0

    def room(self, protected: bool = False) -> str:
        """남은 여유가 없으면 이유를, 있으면 빈 문자열을 돌려줍니다."""
        lim = self.limits
        r_calls, r_sec, r_usd = (0, 0.0, 0.0) if protected else (lim.reserve_calls, lim.reserve_seconds, lim.reserve_usd)
        if self.calls >= lim.max_llm_calls - r_calls:
            return f"LLM 호출 {self.calls}회 (상한 {lim.max_llm_calls}회" + ("" if protected else f", 판정용 {r_calls}회 남김") + ")"
        if self.elapsed() >= lim.max_seconds - r_sec:
            return f"경과 {self.elapsed():.0f}초 (상한 {lim.max_seconds:.0f}초)"
        if self.usd >= lim.max_usd - r_usd:
            return f"비용 ${self.usd:.2f} (상한 ${lim.max_usd:.2f})"
        return ""

    def begin(self, protected: bool = False):
        with self._lock:
            why = self.room(protected)
            if why:
                self.stopped = self.stopped or why
                raise BudgetExceeded(f"메모당 한도 도달: {why}")
            self.calls += 1

    def finish(self, role: str, spec: config.ModelSpec, usage: dict) -> float:
        usd = (usage["in"] * spec.usd_in + usage["out"] * spec.usd_out + usage["cache_read"] * spec.usd_cache_read
               + usage["cache_write"] * spec.usd_cache_write) / 1e6
        with self._lock:
            self.usd += usd
            r = self.by_role.setdefault(role, {"calls": 0, "usd": 0.0, "in": 0, "out": 0, "cache_read": 0, "cache_write": 0})
            r["calls"] += 1
            r["usd"] += usd
            for k in self.tokens:
                self.tokens[k] += usage[k]
                r[k] += usage[k]
        return usd

    def snapshot(self) -> dict:
        lim = self.limits
        return {"calls": self.calls, "max_calls": lim.max_llm_calls, "seconds": round(self.elapsed(), 1),
                "max_seconds": lim.max_seconds, "usd": round(self.usd, 4), "max_usd": lim.max_usd,
                "tokens": dict(self.tokens), "stopped": self.stopped,
                "by_role": {k: {**v, "usd": round(v["usd"], 4)} for k, v in self.by_role.items()}}


def _usage(msg: Any) -> dict:
    u = getattr(msg, "usage", None)
    g = lambda k: int(getattr(u, k, 0) or 0)  # noqa: E731
    return {"in": g("input_tokens"), "out": g("output_tokens"), "cache_read": g("cache_read_input_tokens"),
            "cache_write": g("cache_creation_input_tokens")}


def text_of(msg: Any) -> str:
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


def parse_json(msg: Any) -> dict:
    """구조화 출력(output_config.format)의 JSON 을 꺼냅니다."""
    if msg.stop_reason == "refusal":
        raise LLMOutputError("모델이 응답을 거절했습니다.")
    if msg.stop_reason == "max_tokens":
        raise LLMOutputError("출력이 길이 상한에서 잘렸습니다.")
    raw = text_of(msg).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise LLMOutputError(f"JSON 해석 실패: {e}") from None


class LLM:
    def __init__(self, budget: Budget, on_event: Callable[[dict], None] | None = None, client: Any = None,
                 roles: dict[str, config.ModelSpec] | None = None):
        self.budget = budget
        self.on_event = on_event
        self.roles = roles or config.model_roles()
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import anthropic
            key = config.anthropic_api_key()
            # 키가 없으면 SDK 기본 인증(ANTHROPIC_API_KEY, ant auth login)을 그대로 씁니다.
            self._client = anthropic.Anthropic(api_key=key, max_retries=4, timeout=300.0) if key \
                else anthropic.Anthropic(max_retries=4, timeout=300.0)
        return self._client

    def create(self, role: str, *, system: str, messages: list, tools: list | None = None, schema: dict | None = None,
               max_tokens: int = 16000, protected: bool = False, label: str = "") -> Any:
        """한 번의 모델 호출. tools 를 주면 도구 호출 루프의 한 턴, schema 를 주면 JSON 구조화 출력."""
        spec = self.roles[role]
        self.budget.begin(protected)
        out_cfg: dict = {"effort": spec.effort}
        if schema is not None:
            out_cfg["format"] = {"type": "json_schema", "schema": schema}
        kw: dict = {"model": spec.model, "max_tokens": max_tokens, "system": system, "messages": messages,
                    "cache_control": {"type": "ephemeral"}, "output_config": out_cfg}
        if tools:
            kw["tools"] = tools
        t0 = time.time()
        try:
            # 긴 판정 호출도 시간 초과 없이 받도록 스트리밍으로 받고 최종 메시지만 씁니다.
            with self.client.messages.stream(**kw) as stream:
                msg = stream.get_final_message()
        except Exception as e:
            self._emit({"type": "llm", "agent": role, "label": label, "model": spec.model, "ok": False,
                        "error": f"{type(e).__name__}: {e}"[:300], "ms": int((time.time() - t0) * 1000)})
            raise
        usage = _usage(msg)
        usd = self.budget.finish(role, spec, usage)
        self._emit({"type": "llm", "agent": role, "label": label, "model": getattr(msg, "model", spec.model), "ok": True,
                    "stop_reason": msg.stop_reason, **usage, "usd": round(usd, 5), "ms": int((time.time() - t0) * 1000),
                    "budget": {"calls": self.budget.calls, "usd": round(self.budget.usd, 4),
                               "seconds": round(self.budget.elapsed(), 1)}})
        return msg

    def _emit(self, ev: dict):
        if self.on_event:
            self.on_event(ev)
