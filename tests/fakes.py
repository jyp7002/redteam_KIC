"""API 없이 그래프 전체를 돌리기 위한 가짜 Claude 클라이언트와 작은 공시 스냅샷."""
from __future__ import annotations

import itertools
import json
from types import SimpleNamespace as NS

from redline import store

_ids = itertools.count(1)


def text_msg(obj) -> NS:
    body = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return NS(content=[NS(type="text", text=body)], stop_reason="end_turn", model="fake",
              usage=NS(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0, cache_creation_input_tokens=0))


def tool_msg(calls: list[tuple[str, dict]]) -> NS:
    blocks = [NS(type="tool_use", id=f"tu{next(_ids)}", name=n, input=i) for n, i in calls]
    return NS(content=blocks, stop_reason="tool_use", model="fake",
              usage=NS(input_tokens=1500, output_tokens=300, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeClient:
    """client.messages.stream(**kw) 를 흉내 냅니다. handler(kw) 가 응답 메시지를 정합니다."""

    def __init__(self, handler):
        self.handler = handler
        self.messages = self
        self.calls: list[dict] = []

    def stream(self, **kw):
        self.calls.append(kw)
        msg = self.handler(kw)

        class _S:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def get_final_message(s):
                return msg
        return _S()


def role_of(kw: dict) -> str:
    head = kw["system"].split("입니다")[0]
    for key, role in (("주장 분해", "extract"), ("계획 담당", "planner"), ("사실 검증 담당", "verifier"),
                      ("반증 탐색 담당", "challenger"), ("판정 담당", "judge"), ("사전 부검 담당", "premortem"),
                      ("감시 담당", "monitor")):
        if key in head:
            return role
    raise AssertionError(f"unknown role: {head}")


def tool_results(kw: dict) -> list[dict]:
    """마지막 사용자 턴의 도구 결과를 (JSON 이면 해석해서) 돌려줍니다."""
    last = kw["messages"][-1]["content"]
    out = []
    for b in last if isinstance(last, list) else []:
        if b.get("type") == "tool_result":
            try:
                out.append(json.loads(b["content"]))
            except (json.JSONDecodeError, TypeError):
                out.append({"_raw": b["content"], "_error": bool(b.get("is_error"))})
    return out


def n_assistant_turns(kw: dict) -> int:
    return sum(1 for m in kw["messages"] if m["role"] == "assistant")


RISK_2025 = ("Two customers accounted for 38% of total revenue (2024: 31%). The loss of either customer would materially "
             "harm our results of operations.")
RISK_2026Q1 = ("Two customers accounted for 47% of total revenue in the first quarter of fiscal 2026. Our dependence on a "
               "small number of customers has increased.")
MDNA_2025 = "Revenue for fiscal 2025 was $1,220 million, an increase of 22% from fiscal 2024, driven by AI server demand."


def make_corpus(path) -> None:
    """ACME: FY2024·FY2025 연간 실적과, 승인 이후 접수되는 FY2026 Q1 10-Q 하나."""
    con = store.connect(path)
    con.execute("INSERT INTO companies VALUES (1,'ACME','Acme Power Semi','3674','Semiconductors','1231','target')")
    con.execute("INSERT INTO companies VALUES (2,'PEER','Peer Devices','3674','Semiconductors','1231','peer')")
    con.execute("INSERT INTO peers VALUES (1,2,1,1,'SIC 3674 일치 · 10-K 본문 언급')")
    filings = [("ACME-10K-FY2025", "a25", "10-K", "2026-02-10", "2025-12-31", "FY2025"),
               ("ACME-10Q-FY2026Q1", "a26q1", "10-Q", "2026-05-05", "2026-03-31", "FY2026Q1")]
    for key, acc, form, filed, rep, label in filings:
        con.execute("INSERT INTO filings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, acc, 1, "ACME", form, filed, filed, rep, label, "", "d.htm", f"https://example.test/{key}", "sha", filed, 2))
    chunks = [("ACME-10K-FY2025#1", "ACME-10K-FY2025", "10-K", "2026-02-10", 1, "8", "Financial Statements", "Note 14 - Concentrations", RISK_2025),
              ("ACME-10K-FY2025#2", "ACME-10K-FY2025", "10-K", "2026-02-10", 2, "7", "MD&A", "Results of Operations", MDNA_2025),
              ("ACME-10Q-FY2026Q1#1", "ACME-10Q-FY2026Q1", "10-Q", "2026-05-05", 1, "P1-1", "Financial Statements", "Note 9 - Concentrations", RISK_2026Q1)]
    for cid, fk, form, filed, seq, sec, title, head, text in chunks:
        con.execute("INSERT INTO chunks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, fk, 1, "ACME", form, filed, seq, sec, title, head, "text", seq, seq, 40, 1, text))
    facts = [  # id, cik, concept, start, end, val, accession, form, filed
        (1, 1, "Revenues", "2024-01-01", "2024-12-31", 1000e6, "a25", "10-K", "2026-02-10"),
        (2, 1, "Revenues", "2025-01-01", "2025-12-31", 1220e6, "a25", "10-K", "2026-02-10"),
        (3, 1, "OperatingIncomeLoss", "2025-01-01", "2025-12-31", 210e6, "a25", "10-K", "2026-02-10"),
        (4, 1, "OperatingIncomeLoss", "2024-01-01", "2024-12-31", 150e6, "a25", "10-K", "2026-02-10"),
        (5, 1, "Revenues", "2025-01-01", "2025-03-31", 280e6, "a26q1", "10-Q", "2026-05-05"),
        (6, 1, "Revenues", "2026-01-01", "2026-03-31", 300e6, "a26q1", "10-Q", "2026-05-05"),
        (7, 1, "OperatingIncomeLoss", "2026-01-01", "2026-03-31", 24e6, "a26q1", "10-Q", "2026-05-05"),
        (8, 2, "Revenues", "2025-01-01", "2025-12-31", 900e6, "p25", "10-K", "2026-02-20"),
        (9, 2, "OperatingIncomeLoss", "2025-01-01", "2025-12-31", 99e6, "p25", "10-K", "2026-02-20"),
    ]
    for fid, cik, concept, s, e, v, acc, form, filed in facts:
        con.execute("INSERT INTO facts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (fid, cik, "us-gaap", concept, "USD", s, e, v, acc, 2025, "FY", form, filed, None))
        con.execute("INSERT OR IGNORE INTO concepts VALUES (?,?,?,?,?)", (cik, "us-gaap", concept, concept, 1))
    con.commit()
    con.close()


MEMO = """# ACME 신규 편입 검토 메모

ACME는 AI 서버용 전력 반도체 수요에 힘입어 FY2025 매출이 전년 대비 22% 성장했다.
고객 기반이 분산되어 있어 집중 리스크는 낮다고 판단한다.
주요 경쟁사의 증설 계획은 제한적이다.
"""
