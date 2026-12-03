"""레드라인: '투자 논리가 깨졌다고 볼 측정 가능한 조건'의 표현과 평가.

- metric 레드라인은 표준 재무지표를 코드가 직접 다시 계산해 임계값과 비교합니다 (모델 호출 없음).
- disclosure 레드라인은 새 공시 본문에서 읽어야 하는 수치·사건입니다. 평가는 monitor 가 맡습니다.
"""
from __future__ import annotations

import operator as op

from .tools import ToolContext, ToolError
from .tools import facts
from .tools.facts import fmt_num

OPS = {"<": op.lt, "<=": op.le, ">": op.gt, ">=": op.ge}
UNIT_SCALE = {"USD_billions": 1e9, "USD_millions": 1e6}
MODE_KO = {"value": "", "yoy_growth": "전년 동기 대비 증감률", "pct_of_revenue": "매출 대비 비율"}


def threshold_base(spec: dict) -> float:
    return float(spec["threshold"]) * UNIT_SCALE.get(spec.get("unit", ""), 1.0)


def show(value: float, spec: dict) -> str:
    unit = spec.get("unit", "")
    if unit in UNIT_SCALE:
        return fmt_num(value, "USD")
    if unit == "percent":
        return f"{value:.1f}%"
    return fmt_num(value)


def condition_text(spec: dict) -> str:
    if spec.get("operator") not in OPS:
        return spec.get("watch_for", "")
    th = spec["threshold"]
    unit = {"percent": "%", "USD_billions": "십억 달러", "USD_millions": "백만 달러"}.get(spec.get("unit", ""), "")
    th_txt = f"{th:g}{unit}" if unit == "%" else f"{th:g} {unit}".strip()
    return f"관측값 {spec['operator']} {th_txt}"


def evaluate_metric(ctx: ToolContext, spec: dict) -> dict:
    """ctx.as_of 시점에 알려진 최신 값으로 metric 레드라인을 평가합니다."""
    if spec.get("kind") != "metric" or not spec.get("metric") or spec.get("operator") not in OPS:
        return {"evaluable": False, "why": "표준 지표·연산자가 지정되지 않음"}
    mode = spec.get("mode") if spec.get("mode") in facts.MODES else "value"
    ptype = spec.get("period_type") if spec.get("period_type") in ("FY", "Q", "instant") else "Q"
    if ptype == "instant" and mode == "pct_of_revenue":
        return {"evaluable": False, "why": "시점 잔액은 매출 대비 비율로 볼 수 없음"}
    try:
        v = facts._metric_value(ctx, ctx.ticker, spec["metric"], ptype, mode, 0)
    except ToolError as e:
        return {"evaluable": False, "why": str(e)[:160]}
    if v is None:
        return {"evaluable": False, "why": "기준일 시점에 계산할 값이 없음"}
    breached = bool(OPS[spec["operator"]](v["value"], threshold_base(spec)))
    return {"evaluable": True, "value": v["value"], "display": show(v["value"], spec), "period": v["period"],
            "end": v["end"], "ids": v["ids"], "breached": breached, "as_of": ctx.as_of}


def normalize(raw: dict, rid: str, valid_claims: set[str]) -> dict:
    """모델이 제안한 레드라인을 저장 형식으로 정리합니다."""
    kind = raw["kind"] if raw["kind"] in ("metric", "disclosure") else "disclosure"
    spec = {"kind": kind, "metric": raw["metric"], "mode": raw["mode"], "period_type": raw["period_type"],
            "operator": raw["operator"], "threshold": raw["threshold"], "unit": raw["unit"],
            "search_query": raw["search_query"], "watch_for": raw["watch_for"]}
    return {"id": rid, "title": raw["title"].strip(), "rationale": raw["rationale"].strip(),
            "linked_claims": [c for c in raw["linked_claims"] if c in valid_claims], "spec": spec}
