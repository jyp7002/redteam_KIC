"""Agent 출력 형식 (JSON Schema). 모든 필드는 필수이고, '없음'은 빈 문자열·빈 배열로 표현합니다."""
from __future__ import annotations

from .. import xbrl_map

CLAIM_TYPES = ["수치", "비교", "서술", "전망"]
VERDICTS = ["확인", "약함", "반박", "검증 불가"]
ERROR_TYPES = ["없음", "수치 오류", "기간 혼동", "단위·통화 오류", "체리피킹", "누락된 리스크", "낡은 정보", "근거 없음"]


def obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def arr(items: dict, desc: str = "") -> dict:
    d = {"type": "array", "items": items}
    if desc:
        d["description"] = desc
    return d


def s(desc: str = "", enum: list | None = None) -> dict:
    d: dict = {"type": "string"}
    if desc:
        d["description"] = desc
    if enum:
        d["enum"] = enum
    return d


EVIDENCE = arr(obj({"chunk_id": s("filing_search·filing_diff 가 돌려준 chunk_id"),
                    "quote": s("그 문단 text 에서 글자 그대로 복사한 원문 구절 (영어 그대로, 12자 이상)")}),
               "근거 인용문. 없으면 빈 배열")
FACT_IDS = arr(s(), "근거가 된 공시 수치 id (F…, D…). 없으면 빈 배열")
CALC_IDS = arr(s(), "근거가 된 calc 결과 id (K…). 없으면 빈 배열")

# ── ① Planner ────────────────────────────────────────────────────────────────
EXTRACT = obj({
    "claims": arr(obj({
        "text": s("주장 하나를 그 자체로 이해되게 다시 쓴 한국어 한 문장 (주어·기간·수치 포함)"),
        "quote": s("메모에서 이 주장을 담은 가장 짧은 구절을 글자 그대로 복사. 한 문장에 주장이 여럿이면 문장 전체가 아니라 "
                   "주장마다 해당 부분만 잘라, 다른 주장의 구절과 겹치지 않게 합니다"),
        "type": s("수치=공시 숫자로 확인되는 주장, 비교=peer·과거 대비 우열, 서술=사업·리스크에 대한 정성 진술, 전망=미래 예측",
                  CLAIM_TYPES),
        "importance": s("투자 논리에서 차지하는 비중", ["high", "medium", "low"]),
    })),
})

PLAN = obj({
    "plans": arr(obj({
        "claim_id": s(),
        "check": s("무엇을 어떤 순서로 확인할지 한국어 한두 문장"),
        "tools": arr(s(enum=["filing_search", "xbrl_facts", "calc", "peer_frames", "filing_diff", "quote_check"])),
        "metric": s("관련 표준 지표 이름. 없으면 빈 문자열"),
        "period": s("확인할 회계 기간 (예: FY2026, FY2027 Q1). 없으면 빈 문자열"),
    })),
    "batches": arr(arr(s()), "함께 조사할 주장 id 묶음. 같은 지표·같은 문단을 보는 주장끼리 묶음"),
    "probe_risks": arr(s(), "메모가 가볍게 넘겼거나 언급하지 않은 것으로 보여 반증 탐색에서 살펴볼 주제 (영어 검색어 수준, 3~6개)"),
})

# ── ② Verifier · ③ Challenger 가 submit_findings 로 제출하는 형식 ───────────
VERIFIER_SUBMIT = obj({
    "findings": arr(obj({
        "claim_id": s(),
        "status": s("supported=공시와 일치, contradicted=공시와 어긋남, partially_supported=일부만 일치, "
                    "not_verifiable=수집된 공시로 확인할 수 없음",
                    ["supported", "contradicted", "partially_supported", "not_verifiable"]),
        "claimed": s("메모가 말한 값·내용 (짧게)"),
        "actual": s("공시가 말하는 값·내용 (짧게). 찾지 못했으면 빈 문자열"),
        "claimed_metric": s("주장이 표준 재무지표 하나의 값을 말한다면 그 지표 이름 (xbrl_facts 의 metric). 아니면 빈 문자열"),
        "claimed_value": {"type": "number", "description": "그 지표에 대해 메모가 적은 값을 기본 단위로 (금액은 달러: 240억 달러 = 24000000000). "
                                                         "비율·증감률 주장이거나 해당 없으면 0"},
        "error_type": s("어긋났다면 그 원인", ERROR_TYPES),
        "summary": s("한국어 2~3문장: 무엇을 조회했고 공시가 무엇을 말하는지"),
        "evidence": EVIDENCE, "fact_ids": FACT_IDS, "calc_ids": CALC_IDS,
    })),
})

# 반증 탐색은 제출 형식을 둘로 나눕니다 (묶음 조사용 / 메모 전체 누락 탐색용). 형식 하나가 작아야 strict 도구로 쓸 수 있습니다.
CHALLENGER_SUBMIT = obj({
    "counters": arr(obj({
        "claim_id": s(),
        "strength": s("strong=주장과 정면으로 어긋나는 공시 사실, moderate=주장을 의미 있게 약화, weak=참고할 맥락, none=반증을 찾지 못함",
                      ["strong", "moderate", "weak", "none"]),
        "counter": s("한국어 2~3문장: 찾은 반증과 그것이 주장을 어떻게 약화하는지. 없으면 무엇을 찾아봤는지"),
        "error_type": s("반증이 가리키는 문제 유형", ERROR_TYPES),
        "evidence": EVIDENCE, "fact_ids": FACT_IDS, "calc_ids": CALC_IDS,
    })),
})

OMISSION_SUBMIT = obj({
    "omissions": arr(obj({
        "title": s("메모가 다루지 않은 리스크·사실의 이름 (한국어, 짧게)"),
        "detail": s("한국어 2~3문장: 공시가 무엇을 말하고, 왜 이 메모의 투자 논리에 중요한지"),
        "related_claims": arr(s(), "관련된 주장 id. 없으면 빈 배열"),
        "evidence": EVIDENCE, "fact_ids": FACT_IDS, "calc_ids": CALC_IDS,
    }), "메모 전체에서 빠진 중대한 리스크·최신 사실 (중요한 순, 최대 5개). 없으면 빈 배열"),
})

# ── ④ Judge ──────────────────────────────────────────────────────────────────
JUDGE = obj({
    "verdicts": arr(obj({
        "claim_id": s(),
        "verdict": s(enum=VERDICTS),
        "reason": s("한국어 2~3문장. 근거 ID 가 보여 주는 사실로만 설명"),
        "strongest_counter": s("이 주장에 대한 가장 강한 반론 한두 문장. 없으면 빈 문자열"),
        "error_type": s(enum=ERROR_TYPES),
        "cited": arr(s(), "판단의 근거로 삼은 근거 ID (예: C3.V1, C3.R2)"),
        "needs_more": {"type": "boolean", "description": "추가 탐색으로 판정이 달라질 수 있을 때만 true"},
        "ask": s("needs_more 일 때 누구에게 요청할지", ["verifier", "challenger", "-"]),
        "request": s("needs_more 일 때 무엇을 더 찾아야 하는지 (지표·기간·문단을 구체적으로). 아니면 빈 문자열"),
    })),
    "omissions": arr(obj({
        "omission_id": s(),
        "material": {"type": "boolean", "description": "투자 논리에 실질적으로 중요한 누락이면 true"},
        "reason": s("한국어 한두 문장"),
        "cited": arr(s()),
    }), "누락 후보에 대한 판단. 후보가 없으면 빈 배열"),
})

# ── ⑤ Pre-mortem ─────────────────────────────────────────────────────────────
REDLINE = obj({
    "title": s("한국어 한 줄. 예: '상위 2개 고객 매출 비중 45% 초과 시 투자 논리 재검토'"),
    "rationale": s("한국어 한두 문장: 왜 이 조건이 투자 논리의 붕괴 신호인지"),
    "linked_claims": arr(s()),
    "kind": s("metric=표준 재무지표로 코드가 재계산, disclosure=새 공시 본문에서 찾아야 하는 수치·사건", ["metric", "disclosure"]),
    "metric": s("kind=metric 일 때 표준 지표 이름. 아니면 빈 문자열", [""] + list(xbrl_map.METRICS)),
    "mode": s("value=원값, yoy_growth=전년 동기 대비 증감률(%), pct_of_revenue=매출 대비 비율(%)",
              ["value", "yoy_growth", "pct_of_revenue", "-"]),
    "period_type": s(enum=["FY", "Q", "instant", "-"]),
    "operator": s("도달 조건: 관측값 (operator) threshold. 조건이 수치가 아니면 '-'", ["<", "<=", ">", ">=", "-"]),
    "threshold": {"type": "number", "description": "임계값. unit 기준. 수치 조건이 아니면 0"},
    "unit": s(enum=["percent", "USD_billions", "USD_millions", "ratio", "count", "-"]),
    "search_query": s("kind=disclosure 일 때 새 공시에서 해당 문단을 찾을 영어 검색어. 아니면 빈 문자열"),
    "watch_for": s("kind=disclosure 일 때 무엇이 보이면 도달로 볼지 한국어 한 문장. 아니면 빈 문자열"),
})

PREMORTEM = obj({
    "thesis": s("메모의 투자 논리를 한국어 두세 문장으로 요약"),
    "failure_scenarios": arr(obj({
        "title": s(),
        "story": s("'3년 뒤 이 투자가 실패했다'고 가정했을 때 그 경위 (한국어 2~3문장, 공시 근거에 기반)"),
        "early_signals": arr(s(), "먼저 나타날 조기 경보 신호 (공시에서 관측 가능한 것)"),
        "linked_claims": arr(s()),
        "cited": arr(s(), "근거 ID"),
    }), "서로 다른 실패 경위 3개"),
    "top_counters": arr(obj({
        "title": s(),
        "argument": s("한국어 2~3문장"),
        "linked_claims": arr(s()),
        "cited": arr(s(), "근거 ID. 하나 이상"),
    }), "가장 강한 반론 3개, 강한 순"),
    "ic_questions": arr(obj({
        "question": s("투자위원회가 작성자에게 확인해야 할 질문 (한국어 한 문장)"),
        "why": s("이 질문이 필요한 이유 (한국어 한 문장)"),
        "linked_claims": arr(s()),
    }), "5~8개"),
    "redlines": arr(REDLINE, "3~5개. 측정 가능한 조건만"),
})

# ── ⑥ Monitor: 새 공시 본문에서 레드라인 관련 수치·사건을 읽을 때 ───────────
MONITOR_READ = obj({
    "found": {"type": "boolean", "description": "문단들에서 레드라인과 직접 관련된 내용을 찾았으면 true"},
    "chunk_id": s("근거 문단. 못 찾았으면 빈 문자열"),
    "quote": s("그 문단에서 글자 그대로 복사한 근거 구절. 못 찾았으면 빈 문자열"),
    "has_value": {"type": "boolean", "description": "임계값과 비교할 수치를 읽었으면 true"},
    "value": {"type": "number", "description": "읽은 수치 (레드라인의 unit 기준). 없으면 0"},
    "triggered": {"type": "boolean", "description": "수치 조건이 아닌 레드라인에서, 도달로 볼 사건이 공시됐으면 true"},
    "explanation": s("한국어 한두 문장"),
})
