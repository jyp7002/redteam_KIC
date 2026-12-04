"""기준선 A0: 단일 프롬프트. 메모와 '문제점을 찾아라'만 주고, 도구도 공시도 주지 않습니다.

공정한 비교를 위해
- 주장 분해는 A1·A2 와 같은 결과를 그대로 씁니다 (같은 단위로 채점하기 위함).
- 판정에는 REDLINE 이 판정에 쓰는 것과 같은 모델을 씁니다. 차이가 모델이 아니라 구조(검색·도구·반증·판정 분리)에서 나오게 합니다.
"""
from __future__ import annotations

from .. import runtime
from ..agents import planner
from ..agents.schemas import ERROR_TYPES, VERDICTS
from ..llm import parse_json

SCHEMA = {
    "type": "object",
    "properties": {"verdicts": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "claim_id": {"type": "string"},
            "verdict": {"type": "string", "enum": VERDICTS},
            "error_type": {"type": "string", "enum": ERROR_TYPES},
            "reason": {"type": "string"},
        },
        "required": ["claim_id", "verdict", "error_type", "reason"], "additionalProperties": False}}},
    "required": ["verdicts"], "additionalProperties": False,
}

SYSTEM = "당신은 투자 메모를 검토하는 애널리스트입니다. 메모의 문제점을 찾아 주세요. 매수·매도 의견은 내지 않습니다."


def run(memo_text: str, ticker: str, as_of: str, claims: list[dict] | None = None) -> dict:
    rt = runtime.create(ticker, as_of, persist=False)
    co = rt.ctx.company(ticker)
    if claims is None:
        claims, _ = planner.extract_claims(rt, memo_text)
    listing = "\n".join(f"- {c['id']}: {c['text']}" for c in claims)
    user = (f"다음은 {co['name']}({co['ticker']})에 대한 투자 메모입니다. 검토 기준일은 {as_of}입니다.\n\n"
            f"<memo>\n{memo_text}\n</memo>\n\n"
            "이 메모의 문제점을 찾아 주세요. 아래는 메모에서 뽑은 주장 목록입니다. 주장마다 하나씩 판정합니다.\n"
            "- 확인: 사실과 맞다고 판단\n- 약함: 근거가 약하거나 한쪽만 본 서술\n- 반박: 사실과 다르다고 판단\n"
            "- 검증 불가: 판단할 수 없음\n"
            "문제가 있는 주장(약함·반박)에는 오류 유형과 이유를 적고, 나머지는 error_type 을 '없음'으로 둡니다.\n\n" + listing)
    msg = rt.llm.create("baseline", system=SYSTEM, schema=SCHEMA, protected=True, label="A0 단일 프롬프트",
                        messages=[{"role": "user", "content": user}])
    got = {v["claim_id"]: v for v in parse_json(msg)["verdicts"]}
    flags = [{"id": c["id"], "text": c["text"], "span": c.get("span"), "type": c["type"],
              "verdict": got.get(c["id"], {}).get("verdict", "검증 불가"),
              "error_type": got.get(c["id"], {}).get("error_type", "없음"),
              "reason": got.get(c["id"], {}).get("reason", "")} for c in claims]
    return {"flags": flags, "usage": rt.budget.snapshot(), "status": "done", "run_id": rt.run_id}
