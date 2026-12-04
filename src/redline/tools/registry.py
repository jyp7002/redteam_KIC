"""도구 7종의 정의(JSON Schema, strict)와 실행기.

모델은 인수만 정하고, 기준일·대상 기업·승인 여부는 ToolContext 가 강제합니다.
도구 결과와 공시 본문은 '데이터'이며, 그 안의 지시문은 따르지 않도록 시스템 프롬프트에서 고지합니다.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from .. import xbrl_map
from . import calc as calc_mod
from . import facts, ledger, text
from .context import ToolContext, ToolError

_METRIC_DOC = ", ".join(f"{k}({v['ko']})" for k, v in xbrl_map.METRICS.items())


def _schema(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


TOOLS: dict[str, dict[str, Any]] = {
    "filing_search": {
        "description": (
            "공시 원문(10-K, 10-Q, 8-K)에서 문단·표를 찾습니다. 서술형 주장을 확인하거나 반대 근거(리스크 요인, 주석, "
            "고객 집중, 소송 등)를 찾을 때 씁니다. 결과의 chunk_id 와 원문 text 를 근거로 인용할 수 있습니다. "
            "기준일 이후 접수된 공시는 자동으로 제외됩니다. query 는 공시에 쓰일 법한 영어 표현이 가장 잘 맞고, 한글도 가능합니다."),
        "input_schema": _schema({
            "company": {"type": "string", "description": "티커. 원문 검색은 메모의 대상 기업만 가능"},
            "query": {"type": "string", "description": "찾을 내용. 예: 'customers accounted for 10% or more of revenue'"},
            "forms": {"type": "array", "items": {"type": "string", "enum": ["10-K", "10-Q", "8-K"]},
                      "description": "공시 종류 제한. 빈 배열이면 전부"},
            "topics": {"type": "array", "items": {"type": "string", "enum": list(text.TOPICS)},
                       "description": "구간 제한. 빈 배열이면 전부"},
            "scope": {"type": "string", "enum": ["latest", "all"],
                      "description": "latest = 기준일 시점 최근 10-K 와, 그 회계연도 종료일 이후에 접수된 10-Q·8-K (기본. 10-K 직전의 실적 발표 8-K 포함). all = 수집된 과거 공시 전체"},
            "filing_key": {"type": "string", "description": "특정 공시 하나만 검색할 때 (예: NVDA-10K-FY2026). 아니면 빈 문자열"},
            "top_k": {"type": "integer", "description": "돌려받을 문단 수 (1–10, 보통 5)"},
        }),
        "fn": text.filing_search,
    },
    "xbrl_facts": {
        "description": (
            "기업이 SEC에 보고한 표준 재무수치(XBRL)를 기간별로 조회합니다. 수치가 들어간 주장은 반드시 이 값으로 확인하세요. "
            f"metric 은 표준 지표 이름 [{_METRIC_DOC}] 또는 XBRL 태그 이름입니다. 결과의 id(F…/D…)를 calc 의 피연산자로 넘깁니다. "
            "기간 라벨은 회사의 회계연도 기준입니다(예: NVDA 의 FY2026 은 2026년 1월에 끝남). "
            "restated 가 있으면 그 기간의 값이 나중에 수정된 것입니다. stale_warning 이 있으면 그 지표의 보고가 끊긴 것이니 최근 값으로 쓰지 마세요. "
            "tag_note 는 그 태그의 정의입니다(예: 유동성 장기부채 포함 여부). search 에 키워드를 넣으면 값 대신 태그 목록을 돌려줍니다. "
            "find_value 에 메모의 숫자를 넣으면 그 숫자와 같은 값을 가진 다른 기간을 찾아 줍니다 (기간 혼동·낡은 정보·단위 오류 진단)."),
        "input_schema": _schema({
            "company": {"type": "string", "description": "티커 (대상 기업 또는 peer)"},
            "metric": {"type": "string", "description": "표준 지표 이름 또는 XBRL 태그. search 를 쓸 때는 빈 문자열"},
            "period_type": {"type": "string", "enum": list(facts.PERIOD_TYPES),
                            "description": "FY=연간, Q=분기 단독, YTD=누적(6M·9M), instant=시점 잔액(재무상태표)"},
            "n_periods": {"type": "integer", "description": "최근 몇 개 기간 (1–12)"},
            "search": {"type": "string", "description": "태그 검색 키워드(영어). 값 조회 시에는 빈 문자열"},
            "find_value": {"type": "number", "description": (
                "메모의 숫자가 조회한 기간의 값과 다를 때, 그 숫자가 어느 기간의 값인지 찾습니다. 지표의 기본 단위로 입력 "
                "(금액은 달러: 240억 달러 = 24000000000). 연간·분기·누적·시점 전체와 단위 1,000배·10배 차이까지 찾아 "
                "value_matches 로 돌려줍니다. 쓰지 않으면 0")},
        }),
        "fn": facts.xbrl_facts,
    },
    "calc": {
        "description": (
            "수치 계산 전용 도구. 증감률·비율·차이·합계를 직접 암산하지 말고 반드시 이 도구로 계산하세요. "
            "operands 에 이름을 붙여 넘기고 expression 에서 그 이름을 씁니다. 공시 수치는 ref 에 id(F…/D…/K…)를, "
            "메모에 적힌 주장값 같은 직접 입력은 ref 를 빈 문자열로 두고 value·unit 을 채웁니다. "
            f"허용: + - * / 괄호, 함수 {', '.join(calc_mod.FUNCS)}. "
            "pct_change(new, old)=증감률%, pct_of(part, whole)=비중%, pp_diff(a, b)=%p 차이, cagr(end, start, years). "
            "단위·기간 길이·통화가 맞지 않으면 계산하지 않고 이유를 돌려줍니다."),
        "input_schema": _schema({
            "label": {"type": "string", "description": "무엇을 계산하는지 한 줄 (예: 'FY2026 매출 전년 대비 증감률')"},
            "expression": {"type": "string", "description": "예: pct_change(rev_now, rev_prev)"},
            "operands": {"type": "array", "items": _schema({
                "name": {"type": "string", "description": "수식에서 쓸 이름 (영문 식별자)"},
                "ref": {"type": "string", "description": "공시 수치·계산 결과 id. 직접 입력이면 빈 문자열"},
                "value": {"type": "number", "description": "직접 입력 값. ref 를 쓰면 0"},
                "unit": {"type": "string", "enum": calc_mod.LITERAL_UNITS + ["-"],
                         "description": "직접 입력 값의 단위. ref 를 쓰면 '-'"},
                "note": {"type": "string", "description": "직접 입력 값의 출처 (예: '메모 C1 주장값')"},
            })},
        }),
        "fn": calc_mod.calc,
    },
    "peer_frames": {
        "description": (
            "동종기업(peer)과 같은 지표를 횡단 비교합니다. 'peer 대비 우위·열위' 주장에 씁니다. 대상 기업과 peer 각각의 "
            "기준일 시점 최근 기간 값을 구해 중앙값·순위를 돌려주고, n_periods 를 늘리면 과거 기간의 격차 추이도 봅니다. "
            "mode: value=원값, yoy_growth=전년 동기 대비 증감률(%), pct_of_revenue=매출 대비 비율(%) — 예: "
            "metric=operating_income, mode=pct_of_revenue 는 영업이익률. peers 를 비우면 근거(SIC·10-K 언급)가 기록된 기본 집합을 씁니다."),
        "input_schema": _schema({
            "company": {"type": "string", "description": "대상 기업 티커"},
            "metric": {"type": "string", "description": "표준 지표 이름 또는 XBRL 태그"},
            "period_type": {"type": "string", "enum": ["FY", "Q"]},
            "mode": {"type": "string", "enum": list(facts.MODES)},
            "n_periods": {"type": "integer", "description": "최근 몇 개 기간을 볼지 (1–4)"},
            "peers": {"type": "array", "items": {"type": "string"}, "description": "비교할 티커. 빈 배열이면 기본 peer 집합"},
        }),
        "fn": facts.peer_frames,
    },
    "filing_diff": {
        "description": (
            "같은 구간을 두 공시 사이에서 비교해 새로 생긴 문단(added), 사라진 문단(removed), 문장·숫자가 바뀐 문단(changed)을 "
            "찾습니다. 리스크 요인이 늘었는지, 주석의 수치(고객 비중 등)가 달라졌는지 볼 때 씁니다. "
            "newer·older 를 비우면 기준일 시점 최신 공시와 그 직전 공시를 비교합니다. query 로 관심 키워드를 주면 관련 변경만 추립니다."),
        "input_schema": _schema({
            "company": {"type": "string"},
            "topic": {"type": "string", "enum": [t for t in text.TOPICS if t != "press_release"]},
            "form": {"type": "string", "enum": ["10-K", "10-Q"]},
            "newer": {"type": "string", "description": "새 공시 키 (예: NVDA-10K-FY2026). 비우면 최신"},
            "older": {"type": "string", "description": "이전 공시 키. 비우면 newer 직전 공시"},
            "query": {"type": "string", "description": "관심 키워드(영어, 공백 구분). 비우면 변화가 큰 순"},
            "max_items": {"type": "integer", "description": "범주별 최대 항목 수 (1–8)"},
        }),
        "fn": text.filing_diff,
    },
    "quote_check": {
        "description": (
            "인용하려는 문장이 해당 문단(chunk_id)의 원문에 실제로 있는지 대조합니다. 근거로 제출하는 모든 인용문은 "
            "이 검사를 통과해야 하며, 통과하지 못한 인용은 판정 단계에서 폐기됩니다. 인용문은 원문을 글자 그대로(영어 그대로) 옮기세요. "
            "중간을 생략할 때는 '...' 를 씁니다."),
        "input_schema": _schema({
            "chunk_id": {"type": "string"},
            "quote": {"type": "string", "description": "원문 그대로의 인용문"},
        }),
        "fn": text.quote_check,
    },
    "ledger_write": {
        "description": "승인된 판정과 레드라인을 의사결정 원장에 기록합니다. 사람 승인 이후에만 실행됩니다.",
        "input_schema": {"type": "object", "properties": {"record": {"type": "object"}}, "required": ["record"],
                         "additionalProperties": False},
        "fn": ledger.ledger_write,
    },
}

RESEARCH_TOOLS = ["filing_search", "xbrl_facts", "calc", "peer_frames", "filing_diff", "quote_check"]


def tool_defs(names: list[str]) -> list[dict]:
    """Claude API 의 tools 인수. 이름순으로 고정해 프롬프트 캐시가 깨지지 않게 합니다."""
    return [{"name": n, "description": TOOLS[n]["description"], "input_schema": TOOLS[n]["input_schema"], "strict": True}
            for n in sorted(names)]


def summarize(name: str, res: dict) -> str:
    try:
        if name == "filing_search":
            return f"문단 {len(res['hits'])}개 ({res['search_mode']})" + (f": {res['hits'][0]['location'][:60]}" if res["hits"] else "")
        if name == "xbrl_facts":
            if "concepts" in res:
                return f"태그 {len(res['concepts'])}개"
            head = " · ".join(f"{r['period']} {r['display']}" for r in res["rows"][:3]) or "값 없음"
            if res.get("value_matches"):
                head += " | 같은 값의 기간: " + ", ".join(m["period"] for m in res["value_matches"][:3])
            return head
        if name == "calc":
            return res["steps"][:140]
        if name == "peer_frames":
            s = res["periods"][0]["stats"]
            return f"대상 {s.get('target')} vs peer 중앙값 {s.get('peer_median')} ({s.get('target_rank')}/{s.get('of')}위)"
        if name == "filing_diff":
            t = res["totals"]
            return f"{res['older']} → {res['newer']}: 추가 {t['added']} · 변경 {t['changed']} · 삭제 {t['removed']}"
        if name == "quote_check":
            return "원문 일치" if res["match"] else f"불일치 (유사도 {res['similarity']})"
        if name == "ledger_write":
            return f"원장 버전 {res['version_id']}"
    except Exception:
        pass
    return "완료"


def _clean(v):
    """모델이 '지정 안 함'을 \"\" 같은 글자로 보낸 경우 빈 문자열로 바로잡습니다."""
    if isinstance(v, str):
        return "" if v.strip() in ('""', "''", "null", "None") else v
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    return v


def execute(ctx: ToolContext, name: str, args: dict, agent: str = "") -> tuple[str, bool]:
    """(결과 JSON 문자열, is_error). 예외는 모델에게 설명 가능한 오류 메시지로 바꿉니다."""
    t0 = time.time()
    spec = TOOLS.get(name)
    ok, summary = True, ""
    try:
        if spec is None:
            raise ToolError(f"알 수 없는 도구 '{name}'.")
        fn: Callable = spec["fn"]
        args = _clean(args)
        res = fn(ctx, **args)
        out = json.dumps(res, ensure_ascii=False)
        summary = summarize(name, res)
    except ToolError as e:
        ok, out, summary = False, f"오류: {e}", str(e)[:160]
    except TypeError as e:
        ok, out, summary = False, f"오류: 인수가 올바르지 않습니다 ({e}).", "인수 오류"
    except Exception as e:  # 도구 내부 오류도 실행을 멈추지 않고 모델에 알림
        ok, out, summary = False, f"오류: 도구 내부 오류 ({type(e).__name__}: {e}).", f"내부 오류: {e}"[:160]
    ctx.emit({"type": "tool", "agent": agent, "name": name, "args": args, "ok": ok, "summary": summary,
              "ms": int((time.time() - t0) * 1000)})
    return out, not ok
