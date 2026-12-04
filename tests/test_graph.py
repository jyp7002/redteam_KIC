"""그래프 전체 흐름 테스트 (가짜 모델): 병렬 조사, 인용 반려와 수정, 판정 폐기, 재탐색, 승인, 원장, 감시."""
import re

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from fakes import MEMO, FakeClient, make_corpus, n_assistant_turns, role_of, text_msg, tool_msg, tool_results
from redline import config, graph, monitor, runtime, store
from redline.index.hybrid import Searcher
from redline.llm import LLM, Budget

SEARCH = {"company": "ACME", "query": "customers accounted for total revenue", "forms": [], "topics": [], "scope": "all",
          "filing_key": "", "top_k": 3}
EMPTY = {"evidence": [], "fact_ids": [], "calc_ids": []}
NOVAL = {"claimed_metric": "", "claimed_value": 0}


def LIM(**kw):
    return config.Limits(batch_size=2, **kw)     # 주장 3건이 묶음 2개로 나뉘게


def handler(kw):
    role, turn = role_of(kw), n_assistant_turns(kw)
    first = kw["messages"][0]["content"]
    if role == "extract":
        return text_msg({"claims": [
            {"text": "ACME의 FY2025 매출은 전년 대비 22% 성장했다", "quote": "FY2025 매출이 전년 대비 22% 성장했다", "type": "수치", "importance": "high"},
            {"text": "ACME는 고객 기반이 분산되어 집중 리스크가 낮다", "quote": "고객 기반이 분산되어 있어 집중 리스크는 낮다", "type": "서술", "importance": "high"},
            {"text": "ACME 주요 경쟁사의 증설 계획은 제한적이다", "quote": "주요 경쟁사의 증설 계획은 제한적이다", "type": "전망", "importance": "medium"}]})
    if role == "planner":
        return text_msg({"plans": [{"claim_id": "C1", "check": "매출 2개 연도 조회 후 증감률 계산", "tools": ["xbrl_facts", "calc"],
                                    "metric": "revenue", "period": "FY2025"}],
                         "batches": [["C1", "C2"], ["C3"]], "probe_risks": ["customer concentration"]})
    if role == "verifier":
        ids = re.findall(r"^- (C\d+) \[", first, flags=re.M)
        if "추가 근거를 요청" in first:                         # 재탐색 또는 감시의 재검증
            if turn == 0:
                return tool_msg([("filing_search", SEARCH)])
            hit = tool_results(kw)[0]["hits"][0]
            return tool_msg([("submit_findings", {"findings": [
                {"claim_id": c, "status": "contradicted", "claimed": "낮음", "actual": "상위 2개 고객 비중 높음", **NOVAL,
                 "error_type": "누락된 리스크", "summary": "주석이 고객 집중을 명시합니다.",
                 "evidence": [{"chunk_id": hit["chunk_id"], "quote": hit["text"][:48]}], "fact_ids": [], "calc_ids": []}
                for c in ids]})])
        if ids == ["C3"]:
            return tool_msg([("submit_findings", {"findings": [
                {"claim_id": "C3", "status": "not_verifiable", "claimed": "제한적", "actual": "", **NOVAL, "error_type": "근거 없음",
                 "summary": "경쟁사 계획은 이 공시로 확인되지 않습니다.", **EMPTY}]})])
        if turn == 0:
            return tool_msg([("xbrl_facts", {"company": "ACME", "metric": "revenue", "period_type": "FY", "n_periods": 2, "search": "", "find_value": 0}),
                             ("filing_search", {**SEARCH, "query": "revenue increase fiscal 2025"})])
        if turn == 1:
            rows = tool_results(kw)[0]["rows"]
            return tool_msg([("calc", {"label": "FY2025 매출 증감률", "expression": "pct_change(a, b)", "operands": [
                {"name": "a", "ref": rows[0]["id"], "value": 0, "unit": "-", "note": ""},
                {"name": "b", "ref": rows[1]["id"], "value": 0, "unit": "-", "note": ""}]})])
        kid = tool_results(kw)[0]["calc_id"]
        return tool_msg([("submit_findings", {"findings": [
            {"claim_id": "C1", "status": "supported", "claimed": "22%", "actual": "22.0%", **NOVAL, "error_type": "없음",
             "summary": "매출 증감률을 계산하니 22%입니다.", "calc_ids": [kid], "fact_ids": ["F2", "F1", "F999"],
             "evidence": [{"chunk_id": "ACME-10K-FY2025#2", "quote": "an increase of 22% from fiscal 2024"}]},
            {"claim_id": "C2", "status": "not_verifiable", "claimed": "낮음", "actual": "", **NOVAL, "error_type": "없음",
             "summary": "분산을 뒷받침하는 문단을 찾지 못했습니다.", **EMPTY}]})])
    if role == "challenger":
        if "메모 전체를 봅니다" in first:
            if turn == 0:
                return tool_msg([("filing_search", SEARCH)])
            return tool_msg([("submit_findings", {"omissions": [
                {"title": "고객 집중", "detail": "상위 2개 고객이 매출의 38%입니다.", "related_claims": ["C2"],
                 "evidence": [{"chunk_id": "ACME-10K-FY2025#1", "quote": "The loss of either customer would materially harm"}],
                 "fact_ids": [], "calc_ids": []}]})])
        ids = re.findall(r"^- (C\d+) \[", first, flags=re.M)
        if ids == ["C3"]:
            return tool_msg([("submit_findings", {"counters": [
                {"claim_id": "C3", "strength": "none", "counter": "관련 공시 없음", "error_type": "없음", **EMPTY}]})])
        if turn == 0:
            return tool_msg([("filing_search", SEARCH)])
        quote = "Two customers accounted for 83% of total revenue" if turn == 1 else "Two customers accounted for 38% of total revenue"
        return tool_msg([("submit_findings", {"counters": [
            {"claim_id": "C1", "strength": "none", "counter": "반증 없음", "error_type": "없음", **EMPTY},
            {"claim_id": "C2", "strength": "strong", "counter": "상위 2개 고객이 매출의 38%로 집중되어 있습니다.",
             "error_type": "누락된 리스크", "evidence": [{"chunk_id": "ACME-10K-FY2025#1", "quote": quote}],
             "fact_ids": [], "calc_ids": []}]})])
    if role == "judge":
        ids = re.findall(r"^## (C\d+) ", first, flags=re.M)
        base = {"strongest_counter": "", "needs_more": False, "ask": "-", "request": ""}
        if ids == ["C1", "C2", "C3"]:
            return text_msg({"verdicts": [
                {"claim_id": "C1", "verdict": "확인", "reason": "계산값이 메모와 같습니다.", "error_type": "없음", "cited": ["C1.V1"], **base},
                {"claim_id": "C2", "verdict": "반박", "reason": "주석이 집중을 명시합니다.", "error_type": "누락된 리스크",
                 "cited": ["C2.R1"], "strongest_counter": "상위 2개 고객 비중 38%", "needs_more": True, "ask": "verifier",
                 "request": "10-K 주석의 고객 집중 문단을 직접 확인"},
                {"claim_id": "C3", "verdict": "확인", "reason": "근거 없이 확인이라고 함", "error_type": "없음", "cited": ["C3.V9"], **base}],
                "omissions": [{"omission_id": "O1", "material": True, "reason": "투자 논리의 핵심 리스크", "cited": ["O1.R1"]}]})
        return text_msg({"verdicts": [
            {"claim_id": c, "verdict": "반박", "reason": "공시가 주장과 어긋납니다.", "error_type": "누락된 리스크",
             "cited": [f"{c}.V1"], **base} for c in ids], "omissions": []})
    if role == "premortem":
        line = {"linked_claims": ["C1"], "kind": "metric", "metric": "operating_income", "mode": "pct_of_revenue",
                "operator": "<", "threshold": 10, "unit": "percent", "search_query": "", "watch_for": ""}
        return text_msg({
            "thesis": "AI 서버 수요로 성장하는 전력 반도체 기업.",
            "failure_scenarios": [{"title": "상위 고객 이탈", "story": "두 고객 중 하나가 이탈.", "early_signals": ["고객 비중 상승"],
                                   "linked_claims": ["C2"], "cited": ["C2.R1"]}],
            "top_counters": [{"title": "고객 집중", "argument": "상위 2개 고객이 38%.", "linked_claims": ["C2"], "cited": ["C2.R1"]},
                             {"title": "근거 없는 반론", "argument": "…", "linked_claims": [], "cited": ["C9.X1"]}],
            "ic_questions": [{"question": "상위 고객과의 계약 잔여 기간은?", "why": "집중 리스크", "linked_claims": ["C2"]}],
            "redlines": [
                {**line, "title": "연간 영업이익률 10% 미만", "rationale": "수익성 훼손", "period_type": "FY"},
                {**line, "title": "분기 영업이익률 10% 미만", "rationale": "수익성 훼손", "period_type": "Q"},
                {"title": "상위 2개 고객 매출 비중 45% 초과", "rationale": "집중 심화", "linked_claims": ["C2"], "kind": "disclosure",
                 "metric": "", "mode": "-", "period_type": "-", "operator": ">", "threshold": 45, "unit": "percent",
                 "search_query": "customers accounted for total revenue", "watch_for": "상위 2개 고객 비중"}]})
    if role == "monitor":
        return text_msg({"found": True, "chunk_id": "ACME-10Q-FY2026Q1#1", "quote": "Two customers accounted for 47% of total revenue",
                         "has_value": True, "value": 47, "triggered": False, "explanation": "상위 2개 고객 비중 47%"})
    raise AssertionError(role)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CORPUS_DB", tmp_path / "corpus.db")
    monkeypatch.setattr(config, "LEDGER_DB", tmp_path / "ledger.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    make_corpus(config.CORPUS_DB)
    con = store.corpus()
    searcher = Searcher(con, use_embeddings=False)
    monkeypatch.setattr(runtime, "shared_searcher", lambda c: searcher)
    client = FakeClient(handler)
    return {"client": client, "llm": lambda: LLM(Budget(), client=client), "graph": graph.build(InMemorySaver())}


def test_full_run_approval_ledger_and_monitor(env):
    st = graph.start_run(MEMO, "ACME", "2026-03-31", limits=LIM(), llm=env["llm"](), graph=env["graph"])
    assert st["status"] == "awaiting_approval"
    assert [c["id"] for c in st["claims"]] == ["C1", "C2", "C3"] and all(c["span"] for c in st["claims"])
    v = st["verdicts"]
    # C1: 계산·수치·인용 근거가 모두 코드 검사를 통과, 없는 수치 ID(F999)는 폐기
    f1 = st["verifier"]["C1"][0]
    assert [e["kind"] for e in f1["evidence"]] == ["calc", "fact", "fact", "quote"]
    assert f1["evidence"][0]["result"] == pytest.approx(22.0) and [d["ref"] for d in f1["discarded"]] == ["F999"]
    assert v["C1"]["verdict"] == "확인" and v["C1"]["cited"] == ["C1.V1"]
    # C2: 반증 담당의 첫 제출은 틀린 인용(83%)이라 반려되고, 고친 제출만 근거로 남음
    r2 = st["challenger"]["C2"][0]
    assert r2["evidence"][0]["quote"].endswith("38% of total revenue") and not r2["discarded"]
    # C2: 판정 담당의 요청으로 재탐색 1회 후 다시 판정
    assert st["rounds"] == {"C2": 1} and len(st["verifier"]["C2"]) == 2 and st["verifier"]["C2"][1]["round"] == 1
    assert v["C2"]["verdict"] == "반박" and v["C2"]["cited"] == ["C2.V1"]
    # C3: 유효한 근거 없이 '확인'이라 한 판정은 폐기되어 검증 불가
    assert v["C3"]["verdict"] == "검증 불가" and v["C3"].get("discarded")
    assert st["omissions"][0]["id"] == "O1" and st["omission_verdicts"]["O1"]["material"]
    pm = st["premortem"]
    assert [c["title"] for c in pm["top_counters"]] == ["고객 집중"]            # 근거 없는 반론은 제외
    rl = {r["title"]: r for r in pm["redlines"]}
    assert rl["연간 영업이익률 10% 미만"]["current"]["display"] == "17.2%" and not rl["연간 영업이익률 10% 미만"]["current"]["breached"]
    assert not rl["분기 영업이익률 10% 미만"]["current"]["evaluable"]
    # 승인 전에는 원장이 비어 있음
    assert store.ledger().execute("SELECT COUNT(*) FROM ledger_versions").fetchone()[0] == 0

    done = graph.resume_run(st["run_id"], {"approved": True, "approver": "tester", "responses": {"C2": "계약 확인 예정"}},
                            graph=env["graph"])
    assert done["status"] == "done" and done["ledger"]["n_verdicts"] == 3 and len(done["ledger"]["redline_ids"]) == 3
    led = store.ledger()
    assert led.execute("SELECT human_response FROM ledger_verdicts WHERE claim_id='C2'").fetchone()[0] == "계약 확인 예정"
    kinds = [r[0] for r in led.execute("SELECT kind FROM events WHERE run_id=? GROUP BY kind", (st["run_id"],))]
    assert {"llm", "tool", "stage"} <= set(kinds)

    # 새 공시(10-Q FY2026 Q1) 투입: 분기 영업이익률 8% 와 고객 비중 47% 가 레드라인에 도달
    rep = monitor.check(done["ledger"]["version_id"], "2026-05-31", llm=env["llm"]())
    res = {r["title"]: r for r in rep["results"]}
    assert [f["filing_key"] for f in rep["new_filings"]] == ["ACME-10Q-FY2026Q1"]
    assert not res["연간 영업이익률 10% 미만"]["breached"]
    assert res["분기 영업이익률 10% 미만"]["breached"] and res["분기 영업이익률 10% 미만"]["display"] == "8.0%"
    conc = res["상위 2개 고객 매출 비중 45% 초과"]
    assert conc["breached"] and conc["value"] == 47 and "47%" in conc["quote"]
    assert {r["claim_id"]: (r["before"], r["after"]) for r in rep["rechecks"]} == {"C1": ("확인", "반박"), "C2": ("반박", "반박")}
    assert led.execute("SELECT COUNT(*), SUM(breached) FROM monitor_events").fetchone()[:] == (3, 2)


def test_as_of_blocks_later_filings_in_monitor_read(env):
    """기준일 이전에는 이후 공시의 문단이 검색되지 않습니다."""
    rt = runtime.create("ACME", "2026-03-31", persist=False, llm=env["llm"]())
    hits = rt.ctx.searcher.search("ACME", "customers accounted for total revenue", "2026-03-31", scope="all", top_k=5)["hits"]
    assert all(h["filed_date"] <= "2026-03-31" for h in hits) and hits


def test_verify_only_mode_skips_challenger_and_premortem(env):
    st = graph.start_run(MEMO, "ACME", "2026-03-31", mode="verify_only", limits=LIM(), llm=env["llm"](), graph=env["graph"])
    assert st["status"] == "done" and "premortem" not in st and not st.get("challenger")
    roles = {role_of(c) for c in env["client"].calls}
    assert roles == {"extract", "planner", "verifier", "judge"}
    assert st["verdicts"]["C1"]["verdict"] == "확인"


def test_budget_limit_ends_run_with_incomplete_items(env):
    """종료 조건 3: 한도에 도달하면 미완 항목을 명시하고 끝냅니다 (예외로 죽지 않음)."""
    lim = LIM(max_llm_calls=3)
    st = graph.start_run(MEMO, "ACME", "2026-03-31", limits=lim, llm=env["llm"](), graph=env["graph"])
    assert st["usage"]["calls"] == 3 and "상한" in st["usage"]["stopped"]
    assert all(f[0].get("incomplete") for f in st["verifier"].values())
    assert {v["verdict"] for v in st["verdicts"].values()} == {"검증 불가"}
    assert st["premortem"].get("incomplete") and st["status"] == "awaiting_approval"


def test_rejection_writes_nothing(env):
    st = graph.start_run(MEMO, "ACME", "2026-03-31", limits=LIM(), llm=env["llm"](), graph=env["graph"])
    done = graph.resume_run(st["run_id"], {"approved": False, "approver": "tester"}, graph=env["graph"])
    assert done["status"] == "rejected" and "ledger" not in done
    assert store.ledger().execute("SELECT COUNT(*) FROM ledger_versions").fetchone()[0] == 0


def test_code_diagnoses_which_period_a_wrong_number_belongs_to(env):
    """메모가 '연간 매출 3억 달러'라고 틀리게 썼다면, 코드가 그 값이 FY2026 Q1 값임을 찾아 근거에 더합니다."""
    from redline.agents import research
    rt = runtime.create("ACME", "2026-05-31", persist=False, llm=env["llm"]())
    raw = {"claim_id": "C1", "status": "contradicted", "claimed": "3억 달러", "actual": "12.2억 달러", "claimed_metric": "revenue",
           "claimed_value": 300e6, "error_type": "수치 오류", "summary": "연간 매출과 다릅니다.", "fact_ids": ["F2"], **{"evidence": [], "calc_ids": []}}
    f = research._finding(rt, "verifier", raw, "C1", 0, 0)
    assert "FY2026 Q1" in f["diagnosis"] and [e["ref"] for e in f["evidence"]] == ["F2", "F6"]
    assert "기간 혼동" in f["diagnosis"]
    assert all(e["id"].startswith("C1.V") for e in f["evidence"])
    # 일치한 주장에는 진단을 붙이지 않음
    assert research._finding(rt, "verifier", {**raw, "status": "supported"}, "C1", 0, 0)["diagnosis"] == ""


def test_saved_run_can_be_exported_and_seeded_elsewhere(env, tmp_path, monkeypatch):
    """승인·감시까지 마친 실행을 JSON 으로 내보내, 빈 원장에 넣으면 같은 결과가 다시 보입니다 (재현 모드)."""
    from redline import demo
    st = graph.start_run(MEMO, "ACME", "2026-03-31", limits=LIM(), llm=env["llm"](), graph=env["graph"])
    st = graph.resume_run(st["run_id"], {"approved": True, "approver": "tester"}, graph=env["graph"])
    vid = st["ledger"]["version_id"]
    rep = monitor.check(vid, "2026-05-31", llm=env["llm"]())
    out = demo.export(st["run_id"], tmp_path / "demo")
    monkeypatch.setattr(config, "LEDGER_DB", tmp_path / "other" / "ledger.db")     # 새 환경의 빈 원장
    assert graph.load_run(st["run_id"]) is None
    assert demo.seed(out.parent) == [st["run_id"]] and demo.seed(out.parent) == []   # 두 번째는 건너뜀
    again = graph.load_run(st["run_id"])
    assert again["verdicts"] == st["verdicts"] and again["ledger"]["version_id"] == vid
    reps = monitor.reports(vid)
    assert len(reps) == 1 and reps[0]["n_breached"] == rep["n_breached"]
    con = store.ledger()
    assert con.execute("SELECT COUNT(*) FROM events WHERE run_id=?", (st["run_id"],)).fetchone()[0] > 5
    assert con.execute("SELECT COUNT(*) FROM ledger_redlines WHERE version_id=?", (vid,)).fetchone()[0] == len(st["ledger"]["redline_ids"])


def test_corpus_connection_is_safe_across_threads(env):
    """검증·반증 묶음이 동시에 조회해도 결과가 섞이지 않습니다 (연결은 스레드별)."""
    import threading
    con = store.corpus()
    want = {r["fact_id"]: r["val"] for r in con.execute("SELECT fact_id, val FROM facts")}
    bad = []

    def work(k):
        for i in range(300):
            fid = list(want)[(i + k) % len(want)]
            r = con.execute("SELECT val FROM facts WHERE fact_id=?", (fid,)).fetchone()
            if r is None or r["val"] != want[fid]:
                bad.append(fid)

    threads = [threading.Thread(target=work, args=(k,)) for k in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not bad


def test_extraction_gap_check_adds_missed_conclusions(env):
    """첫 분해가 빠뜨린 결론·리스크 단언을, 코드가 덮이지 않은 문장으로 찾아 한 번 더 뽑게 합니다."""
    from redline.agents import planner
    memo = ("3분기 영업현금흐름은 88억 달러에 달해, 분기마다 90억 달러 가까운 현금을 벌어들이는 체력을 갖췄다.\n"
            "세무 측면에서는 과세당국과 다투는 대규모 현안이 없어 우발 부담은 제한적이다.\n비중 확대가 타당하다.")
    asked = []

    def h(kw):
        if "누락 점검" in kw["system"]:
            asked.append(kw["messages"][0]["content"])
            return text_msg({"claims": [
                {"text": "분기마다 90억 달러 가까운 영업현금흐름을 낸다", "quote": "분기마다 90억 달러 가까운 현금을 벌어들이는 체력을 갖췄다", "type": "서술", "importance": "medium"},
                {"text": "과세당국과 다투는 대규모 현안이 없다", "quote": "과세당국과 다투는 대규모 현안이 없어", "type": "서술", "importance": "medium"},
                {"text": "3분기 영업현금흐름은 88억 달러 (다시 씀)", "quote": "3분기 영업현금흐름은 88억 달러", "type": "수치", "importance": "low"},
                {"text": "메모에 없는 구절", "quote": "원문에 없는 구절입니다", "type": "서술", "importance": "low"}]})
        return text_msg({"claims": [{"text": "3분기 영업현금흐름은 88억 달러였다", "quote": "3분기 영업현금흐름은 88억 달러",
                                     "type": "수치", "importance": "high"}]})

    rt = runtime.create("ACME", "2026-03-31", llm=LLM(Budget(), client=FakeClient(h)), persist=False)
    claims, notes = planner.extract_claims(rt, memo)
    assert [c["quote"][:6] for c in claims] == ["3분기 영업", "분기마다 9", "과세당국과 "]        # 겹치는 것·위치 없는 것은 버림, 메모 순서
    assert "이미 뽑힌 구절: 3분기 영업현금흐름은 88억 달러" in asked[0] and "과세당국" in asked[0]
    assert any("누락 점검" in n for n in notes) and [c["id"] for c in claims] == ["C1", "C2", "C3"]


def test_preset_claims_skip_extraction(env):
    """평가에서는 메모마다 한 번 만든 주장 분해 결과를 세 시스템이 같이 씁니다."""
    first = graph.start_run(MEMO, "ACME", "2026-03-31", limits=LIM(), llm=env["llm"](), graph=env["graph"], mode="verify_only")
    n_before = sum(1 for kw in env["client"].calls if role_of(kw) == "extract")
    again = graph.start_run(MEMO, "ACME", "2026-03-31", limits=LIM(), llm=env["llm"](), graph=env["graph"], mode="verify_only",
                            claims=first["claims"])
    assert sum(1 for kw in env["client"].calls if role_of(kw) == "extract") == n_before
    assert [c["id"] for c in again["claims"]] == [c["id"] for c in first["claims"]] and again["verdicts"].keys() == first["verdicts"].keys()
