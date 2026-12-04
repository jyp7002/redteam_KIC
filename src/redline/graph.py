"""REDLINE 상태 그래프 (LangGraph).

    planner ─┬─▶ verifier  (묶음별 병렬) ─┐
             └─▶ challenger (묶음별 병렬) ─┴─▶ judge ──▶ premortem ──▶ approval(사람) ──▶ ledger ──▶ finish
                        ▲                        │
                        └── 근거 부족·충돌 시 재탐색 (주장당 최대 2회) ──┘

- verifier 와 challenger 는 같은 단계에서 병렬로 돌고, 서로의 결과를 입력으로 받지 않습니다.
- approval 은 interrupt 로 멈춰 사람의 결정을 기다립니다. 승인 전에는 원장에 아무것도 쓰지 않습니다.
- 상태에는 직렬화 가능한 값만 둡니다. 체크포인트(SQLite)에 저장되어 승인 이후 이어서 실행됩니다.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Annotated, Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Send, interrupt

from . import config, memo as memo_mod, runtime, store
from .agents import judge as judge_agent
from .agents import planner as planner_agent
from .agents import premortem as premortem_agent
from .agents import research
from .tools import execute


# ── 상태 ─────────────────────────────────────────────────────────────────────
def merge_rounds(a: dict | None, b: dict | None) -> dict:
    """주장 id → 조사 결과 목록 (재탐색 결과를 뒤에 덧붙임)."""
    out = {k: list(v) for k, v in (a or {}).items()}
    for k, v in (b or {}).items():
        out.setdefault(k, []).extend(v)
    return out


def merge(a: dict | None, b: dict | None) -> dict:
    return {**(a or {}), **(b or {})}


def cat(a: list | None, b: list | None) -> list:
    return (a or []) + (b or [])


class State(TypedDict, total=False):
    run_id: str
    mode: str                      # full | verify_only
    ticker: str
    as_of: str
    memo: dict                     # {title, text, sha256}
    claims: list
    plan: dict
    verifier: Annotated[dict, merge_rounds]
    challenger: Annotated[dict, merge_rounds]
    omissions: Annotated[list, cat]
    verdicts: Annotated[dict, merge]
    omission_verdicts: Annotated[dict, merge]
    rounds: Annotated[dict, merge]         # 주장 id → 재탐색 횟수
    requests: list                         # 이번 판정에서 승인된 재탐색 요청
    premortem: dict
    approval: dict
    ledger: dict
    notes: Annotated[list, cat]
    usage: dict


# ── 노드 ─────────────────────────────────────────────────────────────────────
def planner_node(state: State) -> dict:
    rt = runtime.get(state["run_id"])
    out = planner_agent.run(rt, state["memo"]["text"], preset=state.get("claims"))
    return {"claims": out["claims"], "plan": out["plan"], "notes": out["notes"]}


def _batch(state: State, ids: list[str], name: str, **kw) -> dict:
    by_id = {c["id"]: c for c in state["claims"]}
    return {"run_id": state["run_id"], "batch": {
        "claims": [by_id[i] for i in ids], "memo_text": state["memo"]["text"], "name": name,
        "probe_risks": state["plan"].get("probe_risks", []), **kw}}


def fan_out(state: State) -> list[Send] | str:
    """계획이 끝나면 묶음마다 사실 검증과 반증 탐색을 동시에 시작합니다."""
    batches = state["plan"]["batches"]
    if not batches:
        return "judge"
    sends = [Send("verifier", _batch(state, ids, f"묶음 {i}")) for i, ids in enumerate(batches, 1)]
    if state.get("mode", "full") == "full":
        sends += [Send("challenger", _batch(state, ids, f"묶음 {i}")) for i, ids in enumerate(batches, 1)]
        sends.append(Send("challenger", _batch(state, [c["id"] for c in state["claims"]], "누락 리스크", memo_level=True)))
    return sends


def verifier_node(payload: dict) -> dict:
    rt = runtime.get(payload["run_id"])
    out = research.run(rt, "verifier", payload["batch"])
    return {"verifier": {cid: [f] for cid, f in out["findings"].items()}}


def challenger_node(payload: dict) -> dict:
    rt = runtime.get(payload["run_id"])
    out = research.run(rt, "challenger", payload["batch"])
    return {"challenger": {cid: [f] for cid, f in out["findings"].items()}, "omissions": out["omissions"]}


def judge_node(state: State) -> dict:
    rt = runtime.get(state["run_id"])
    claims, verdicts = state.get("claims", []), state.get("verdicts", {})
    rounds = dict(state.get("rounds", {}))
    asked = {r["claim_id"] for r in state.get("requests") or []}
    todo = [c for c in claims if c["id"] not in verdicts or c["id"] in asked]
    first = not verdicts
    verifier, challenger = state.get("verifier", {}), state.get("challenger", {})
    out = judge_agent.run(rt, todo, verifier, challenger, state.get("omissions", []) if first else [], rounds)
    notes = list(out["notes"])
    full = state.get("mode", "full") == "full"
    lim = rt.limits
    granted: list[dict] = []
    for cid, v in out["verdicts"].items():
        if not v["needs_more"]:
            continue
        n = rounds.get(cid, 0)
        if n >= lim.max_research_rounds:
            # 종료 조건 2: 재탐색 2회 후에도 근거 부족 → 검증 불가로 확정
            v.update(needs_more=False, verdict="검증 불가", error_type="없음",
                     reason=v["reason"] + f" 재탐색 {n}회 후에도 근거가 부족해 '검증 불가'로 확정했습니다.")
            continue
        if not full:
            v["needs_more"] = False
            continue
        est = rt.budget.calls + 4 * len({g["ask"] for g in granted} | {v["ask"]}) + 2   # 조사 루프 + 재판정 + 사전 부검
        if rt.budget.room() or est > lim.max_llm_calls or len([g for g in granted if g["ask"] == v["ask"]]) >= lim.batch_size:
            v["needs_more"] = False
            notes.append(f"{cid}: 판정 담당이 추가 근거를 요청했지만 한도 때문에 재탐색하지 않았습니다.")
            continue
        mine = (verifier if v["ask"] == "verifier" else challenger).get(cid, [])
        granted.append({"claim_id": cid, "ask": v["ask"], "request": v["request"],
                        "previous": mine[-1]["summary"] if mine else "", "round": n + 1,
                        "offset": sum(len(f["evidence"]) for f in mine)})
    if granted:
        rt.stage("judge", "loop", claims=[g["claim_id"] for g in granted],
                 text="근거 부족·충돌로 재탐색: " + ", ".join(f"{g['claim_id']}→{research.ROLE_KO[g['ask']]}" for g in granted))
    return {"verdicts": out["verdicts"], "omission_verdicts": out["omission_verdicts"], "requests": granted,
            "rounds": {g["claim_id"]: g["round"] for g in granted}, "notes": notes}


def after_judge(state: State) -> list[Send] | str:
    reqs = state.get("requests") or []
    if reqs:
        sends = []
        for role in ("verifier", "challenger"):
            mine = [r for r in reqs if r["ask"] == role]
            if mine:
                sends.append(Send(role, _batch(
                    state, [r["claim_id"] for r in mine], "재탐색", round=max(r["round"] for r in mine),
                    requests={r["claim_id"]: {"request": r["request"], "previous": r["previous"]} for r in mine},
                    offsets={r["claim_id"]: r["offset"] for r in mine})))
        return sends
    return "premortem" if state.get("mode", "full") == "full" and state.get("claims") else "finish"


def premortem_node(state: State) -> dict:
    rt = runtime.get(state["run_id"])
    out = premortem_agent.run(rt, state["memo"]["text"], state["claims"], state.get("verdicts", {}),
                              state.get("verifier", {}), state.get("challenger", {}), state.get("omissions", []),
                              state.get("omission_verdicts", {}))
    rt.stage("approval", "waiting", text="사람의 검토와 승인을 기다립니다. 승인 전에는 기록·감시를 시작하지 않습니다.")
    return {"premortem": out, "usage": rt.budget.snapshot()}


def approval_node(state: State) -> dict:
    """사람이 결정합니다: 반론에 대한 답변, 레드라인 확정과 임계값. Agent 는 여기서 멈춥니다."""
    decision = interrupt({"type": "approval", "run_id": state["run_id"],
                          "redlines": state.get("premortem", {}).get("redlines", [])})
    return {"approval": decision}


def after_approval(state: State) -> str:
    return "ledger" if (state.get("approval") or {}).get("approved") else "finish"


def ledger_record(state: State) -> dict:
    ap = state["approval"]
    verifier, challenger = state.get("verifier", {}), state.get("challenger", {})
    rows = []
    for c in state["claims"]:
        v = state["verdicts"].get(c["id"])
        if not v:
            continue
        ev = {e["id"]: e for f in verifier.get(c["id"], []) + challenger.get(c["id"], []) for e in f["evidence"]}
        cited = [ev[i] for i in v["cited"] if i in ev]
        rows.append({"claim_id": c["id"], "claim_text": c["text"], "claim_type": c["type"], "verdict": v["verdict"],
                     "rationale": v["reason"], "counter": v.get("strongest_counter", ""),
                     "evidence": [e for e in cited if e["kind"] != "calc"], "calcs": [e for e in cited if e["kind"] == "calc"],
                     "human_response": (ap.get("responses") or {}).get(c["id"], "")})
    lines = ap.get("redlines")
    if lines is None:
        lines = state.get("premortem", {}).get("redlines", [])
    return {"memo_sha256": state["memo"]["sha256"], "approver": ap.get("approver", "reviewer"), "note": ap.get("note", ""),
            "verdicts": rows,
            "redlines": [{"title": r["title"], "linked_claims": r.get("linked_claims", []),
                          "spec": {**r["spec"], "rationale": r.get("rationale", ""), "baseline": r.get("current")}}
                         for r in lines]}


def ledger_node(state: State) -> dict:
    rt = runtime.get(state["run_id"])
    rt.ctx.approved = True              # 이 값은 사람의 승인 결정으로만 바뀝니다.
    out, err = execute(rt.ctx, "ledger_write", {"record": ledger_record(state)}, agent="ledger")
    if err:
        rt.stage("ledger", "error", text=out)
        return {"ledger": {"error": out}}
    res = json.loads(out)
    rt.stage("ledger", "done", text=f"원장 버전 {res['version_id']} 기록 · 레드라인 {len(res['redline_ids'])}건 감시 시작")
    return {"ledger": res}


def finish_node(state: State) -> dict:
    rt = runtime.get(state["run_id"])
    rt.stage("run", "done", text="실행 종료", usage=rt.budget.snapshot())
    return {"usage": state.get("usage") or rt.budget.snapshot()}


# ── 그래프 ───────────────────────────────────────────────────────────────────
def build(checkpointer: Any = None):
    g = StateGraph(State)
    g.add_node("planner", planner_node)
    g.add_node("verifier", verifier_node)
    g.add_node("challenger", challenger_node)
    g.add_node("judge", judge_node)
    g.add_node("premortem", premortem_node)
    g.add_node("approval", approval_node)
    g.add_node("ledger", ledger_node)
    g.add_node("finish", finish_node)
    g.add_edge(START, "planner")
    g.add_conditional_edges("planner", fan_out, ["verifier", "challenger", "judge"])
    g.add_edge("verifier", "judge")
    g.add_edge("challenger", "judge")
    g.add_conditional_edges("judge", after_judge, ["verifier", "challenger", "premortem", "finish"])
    g.add_edge("premortem", "approval")
    g.add_conditional_edges("approval", after_approval, ["ledger", "finish"])
    g.add_edge("ledger", "finish")
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)


_graph = None
_graph_lock = threading.Lock()


def app():
    """SQLite 체크포인터가 붙은 그래프 (프로세스에서 하나)."""
    global _graph
    with _graph_lock:
        if _graph is None:
            from langgraph.checkpoint.sqlite import SqliteSaver
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(config.DATA_DIR / "checkpoints.db", check_same_thread=False, timeout=30)
            _graph = build(SqliteSaver(con))
        return _graph


def _cfg(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}, "max_concurrency": 8, "recursion_limit": 40}


def _save_run(run_id: str, state: dict, status: str, started: str | None = None):
    con = store.ledger()
    with con:
        body = json.dumps({k: v for k, v in state.items() if not k.startswith("__")}, ensure_ascii=False, default=str)
        if started:
            con.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (run_id, state["memo"]["title"], state["ticker"], state["as_of"], state["memo"]["sha256"],
                         state["memo"]["text"], started, None, status, json.dumps(state.get("usage") or {}), body))
        else:
            con.execute("UPDATE runs SET status=?, finished_at=?, usage_json=?, state_json=? WHERE run_id=?",
                        (status, runtime.now_iso() if status in ("done", "rejected", "error") else None,
                         json.dumps(state.get("usage") or {}), body, run_id))
    con.close()


def _status(graph, run_id: str, state: dict) -> str:
    snap = graph.get_state(_cfg(run_id))
    if snap.next:
        return "awaiting_approval"
    if state.get("approval") and not state["approval"].get("approved"):
        return "rejected"
    return "done"


def start_run(memo_text: str, ticker: str, as_of: str, *, title: str | None = None, mode: str = "full",
              limits: config.Limits | None = None, llm: Any = None, graph: Any = None, run_id: str | None = None,
              echo: Callable[[dict], None] | None = None, persist: bool = True, rt: runtime.Runtime | None = None,
              claims: list[dict] | None = None) -> dict:
    """메모 1건을 처음부터 실행합니다. full 모드는 사람 승인 직전에서 멈춥니다 (status=awaiting_approval)."""
    rt = rt or runtime.create(ticker, as_of, run_id=run_id, limits=limits, llm=llm, persist=persist, echo=echo)
    graph = graph or app()
    init: State = {"run_id": rt.run_id, "mode": mode, "ticker": rt.ctx.ticker, "as_of": as_of,
                   "memo": {"title": title or memo_mod.title_of(memo_text), "text": memo_text,
                            "sha256": memo_mod.sha256(memo_text)}}
    if claims:
        init["claims"] = [dict(c) for c in claims]
    started = runtime.now_iso()
    if persist:
        _save_run(rt.run_id, init, "running", started)
    rt.stage("run", "start", text=f"{rt.ctx.ticker} · 기준일 {as_of} · 모드 {mode}")
    try:
        state = graph.invoke(init, _cfg(rt.run_id))
    except Exception as e:
        rt.stage("run", "error", text=f"{type(e).__name__}: {e}"[:300])
        if persist:
            _save_run(rt.run_id, {**init, "usage": rt.budget.snapshot()}, "error")
        raise
    state = dict(state)
    state["usage"] = rt.budget.snapshot()
    state["status"] = _status(graph, rt.run_id, state)
    if persist:
        _save_run(rt.run_id, state, state["status"])
    return state


def resume_run(run_id: str, decision: dict, *, graph: Any = None, persist: bool = True) -> dict:
    """사람의 결정을 넣어 이어서 실행합니다. decision: {approved, approver, responses{cid:text}, redlines[...], note}"""
    graph = graph or app()
    if run_id not in runtime.RUNTIMES:           # 프로세스가 다시 시작된 경우: 원장 기록에 필요한 문맥만 복원
        snap = graph.get_state(_cfg(run_id))
        runtime.create(snap.values["ticker"], snap.values["as_of"], run_id=run_id, persist=persist)
    rt = runtime.get(run_id)
    rt.stage("approval", "decided", text="승인" if decision.get("approved") else "반려", approver=decision.get("approver", ""))
    state = dict(graph.invoke(Command(resume=decision), _cfg(run_id)))
    state["status"] = _status(graph, run_id, state)
    if persist:
        _save_run(run_id, state, state["status"])
    return state


def load_run(run_id: str) -> dict | None:
    con = store.ledger()
    row = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    con.close()
    if row is None:
        return None
    state = json.loads(row["state_json"] or "{}")
    state["status"] = row["status"]
    return state
