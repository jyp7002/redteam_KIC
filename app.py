"""REDLINE 화면 (Streamlit).  실행:  streamlit run app.py

메모 업로드 → 실시간 진행(호출 도구 표시) → 판정 보드(원문 위치·수식·반론) → 승인 → 새 공시 투입 시 레드라인 재점검.
"""
from __future__ import annotations

import hmac
import html
import importlib
import json
import os
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from redline import config, demo, graph, jobs, memo as memo_mod, monitor, redlines, report, runtime, snapshot, store  # noqa: E402

st.set_page_config(page_title="REDLINE · 투자 메모 레드팀 Agent", page_icon="🟥", layout="wide")

VERDICT_CLASS = {"확인": "ok", "약함": "weak", "반박": "no", "검증 불가": "na"}
VERDICT_COLOR = {"확인": "#3aa37a", "약함": "#e0a23a", "반박": "#d7263d", "검증 불가": "#aab2bf"}
AGENT_KO = {"planner": "① Planner", "extract": "① Planner", "extract_check": "① Planner", "verifier": "② Verifier", "challenger": "③ Challenger",
            "judge": "④ Judge", "premortem": "⑤ Pre-mortem", "approval": "사람 · 승인", "ledger": "원장", "monitor": "⑥ Monitor",
            "run": "실행"}
STATUS_KO = {"running": "실행 중", "awaiting_approval": "승인 대기", "done": "승인 완료", "rejected": "반려", "error": "오류"}
UNIT_KO = {"percent": "%", "USD_billions": "십억 달러", "USD_millions": "백만 달러", "ratio": "배", "count": "건"}
PAGES = ["메모 · 실행", "판정 보드", "반박 리포트 · 질문지", "레드라인 · 승인", "감시", "실행 기록"]

CSS = """
<style>
:root{--navy:#14223f;--red:#d7263d;--ink2:#414b5b;--muted:#7a8496;--line:#e1e5eb;--g50:#eff1f4}
.block-container{padding-top:3.4rem;max-width:1500px}
.brand{font-weight:800;font-size:1.55rem;letter-spacing:.04em;color:var(--navy)}
.brand i{display:inline-block;width:.62em;height:.62em;background:var(--red);margin-right:.4em}
.tag{color:var(--muted);font-size:.86rem;margin-top:-.2rem}
.chip{display:inline-block;padding:1px 9px;border-radius:999px;font-size:.78rem;font-weight:700;color:#fff;vertical-align:middle}
.chip.ok{background:#3aa37a}.chip.weak{background:#e0a23a}.chip.no{background:#d7263d}.chip.na{background:#aab2bf}
.chip.line{background:#fff;color:var(--ink2);border:1px solid var(--line);font-weight:600}
.memo{border:1px solid var(--line);border-radius:10px;padding:18px 22px;line-height:1.95;font-size:.95rem;background:#fff}
.memo h4{margin:.9em 0 .2em;font-size:1rem;color:var(--navy)}
.memo mark{padding:2px 3px;border-radius:3px;color:inherit}
.memo mark.ok{background:#e3f4ec;border-bottom:2px solid #3aa37a}.memo mark.weak{background:#fbf0dc;border-bottom:2px solid #e0a23a}
.memo mark.no{background:#fde3e6;border-bottom:2px solid #d7263d}.memo mark.na{background:#eef0f3;border-bottom:2px solid #aab2bf}
.memo mark.sel{outline:2px solid var(--navy)}
.memo sup{font-size:.68rem;font-weight:700;color:var(--navy);margin-left:1px}
.bar{display:flex;height:10px;border-radius:6px;overflow:hidden;background:var(--g50);margin:.35rem 0 .2rem}
.card{border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:10px;background:#fff}
.card h5{margin:0 0 6px;font-size:.98rem}
.q{border-left:3px solid var(--navy);padding:4px 0 4px 12px;margin:8px 0 2px;font-size:.92rem;color:#1d2636}
.src{color:var(--muted);font-size:.8rem;margin:0 0 8px 15px}
.src a{color:var(--red);text-decoration:none;font-weight:600}
.fx{font-family:ui-monospace,Consolas,monospace;background:var(--g50);border-radius:6px;padding:6px 10px;font-size:.84rem;margin:6px 0}
.dt{color:var(--muted);font-size:.78rem;font-weight:700;letter-spacing:.02em;margin-top:10px}
.steps{display:flex;gap:6px;margin:.4rem 0 .8rem}
.step{flex:1;border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:.8rem;background:#fff}
.step b{display:block;font-size:.84rem;color:var(--navy)}
.step.run{border-color:var(--red);box-shadow:inset 3px 0 0 var(--red)}.step.done{background:#f3faf6;border-color:#bfe3d0}
.step.wait{color:#9aa3b2}.step.wait b{color:#9aa3b2}
.feed{font-size:.82rem;line-height:1.7}.feed .t{color:var(--muted);font-family:ui-monospace,Consolas,monospace;margin-right:6px}
.feed .a{display:inline-block;min-width:92px;font-weight:700;color:var(--navy)}
.feed .tool{color:var(--ink2);padding-left:14px}.feed .bad{color:var(--red)}
.rl{border-left:4px solid var(--red);padding:8px 12px;background:#fdf0f1;border-radius:0 8px 8px 0;margin:6px 0}
.small{color:var(--muted);font-size:.8rem}
</style>
"""
st.html(CSS)


# ── 데이터 접근 ──────────────────────────────────────────────────────────────
@st.cache_data(ttl=600)
def snapshot_info() -> dict | None:
    if not config.CORPUS_DB.exists():
        return None
    con = store.corpus()
    info = {
        "targets": [dict(r) for r in con.execute("SELECT ticker, name, fye FROM companies WHERE role='target' ORDER BY ticker")],
        "n_filings": con.execute("SELECT COUNT(*) FROM filings").fetchone()[0],
        "n_chunks": con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
        "n_facts": con.execute("SELECT COUNT(*) FROM facts").fetchone()[0],
        "n_companies": con.execute("SELECT COUNT(*) FROM companies").fetchone()[0],
        "max_filed": con.execute("SELECT MAX(filed_date) FROM filings").fetchone()[0],
        "min_filed": con.execute("SELECT MIN(filed_date) FROM filings").fetchone()[0],
        "meta": {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta")},
    }
    con.close()
    return info


def list_runs() -> list[dict]:
    if not config.LEDGER_DB.exists():
        return []
    con = store.ledger()
    rows = con.execute("SELECT run_id, memo_title, ticker, as_of, started_at, status FROM runs WHERE status!='monitor'"
                       " ORDER BY started_at DESC LIMIT 60").fetchall()
    con.close()
    return [dict(r) for r in rows]


def load_events(run_id: str) -> list[dict]:
    if not config.LEDGER_DB.exists():
        return []
    con = store.ledger()
    rows = con.execute("SELECT payload_json FROM events WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    con.close()
    return [json.loads(r[0]) for r in rows]


def recent_filings(ticker: str, as_of: str) -> list[dict]:
    con = store.corpus()
    rows = con.execute("SELECT filing_key, form, filed_date FROM filings WHERE ticker=? AND filed_date<=? AND form!='8-K'"
                       " ORDER BY filed_date DESC LIMIT 3", (ticker, as_of)).fetchall()
    con.close()
    return [dict(r) for r in rows]


def spent_today() -> float:
    """오늘(UTC) 시작한 실행의 API 비용 합계. 원장의 실행 기록에서 읽습니다."""
    if not config.LEDGER_DB.exists():
        return 0.0
    con = store.ledger()
    rows = con.execute("SELECT usage_json FROM runs WHERE started_at >= ?", (time.strftime("%Y-%m-%dT00:00:00", time.gmtime()),)).fetchall()
    con.close()
    return sum((json.loads(r[0]) if r[0] else {}).get("usd", 0) for r in rows)


def live_ready() -> tuple[bool, str]:
    if not (config.anthropic_api_key() or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return False, "Claude API 키가 설정되지 않아 새 실행은 할 수 없습니다. 저장된 실행은 그대로 볼 수 있습니다 (재현 모드)."
    cap = float(os.environ.get("REDLINE_DAILY_USD_CAP") or 0)
    if cap and spent_today() >= cap:
        return False, f"오늘의 API 사용 한도(${cap:.0f})에 도달해 새 실행을 받지 않습니다. 저장된 실행은 그대로 볼 수 있습니다."
    return True, ""


def gate(where: str) -> bool:
    """공개 데모 보호: REDLINE_ACCESS_CODE 가 설정돼 있으면 코드를 넣어야 모델을 호출하는 실행을 시작할 수 있습니다."""
    need = os.environ.get("REDLINE_ACCESS_CODE", "").strip()
    if not need or ss.get("unlocked"):
        return True
    # 붙여 넣을 때 따라온 앞뒤 공백·줄바꿈 때문에 맞는 코드가 거절되지 않도록 양쪽 모두 다듬어 비교합니다.
    code = st.text_input("실행 코드", type="password", key=f"code_{where}",
                         help="공개 데모에서는 안내받은 코드가 있어야 새 실행을 시작할 수 있습니다. 저장된 실행은 코드 없이 볼 수 있습니다.").strip()
    if code and hmac.compare_digest(code.encode(), need.encode()):
        ss.unlocked = True
        return True
    if code:
        st.error("실행 코드가 맞지 않습니다.")
    return False


def guess_target(text: str, tickers: list[str]) -> str | None:
    """메모 본문에 가장 자주 나오는 대상 기업 티커 (같으면 먼저 나온 쪽). 하나도 안 나오면 None."""
    best = None
    for t in tickers:
        hits = [m.start() for m in re.finditer(rf"(?<![A-Za-z]){re.escape(t)}(?![A-Za-z])", text)]
        if hits and (best is None or (len(hits), -hits[0]) > best[0]):
            best = ((len(hits), -hits[0]), t)
    return best[1] if best else None


def guess_as_of(text: str, lo: date, hi: date) -> date | None:
    """메모에 적힌 기준일 ('기준일: 2025년 8월 15일', '기준일 2025-08-15' 꼴). 고를 수 있는 범위 밖이거나 없으면 None."""
    m = re.search(r"기준일[^\d\n]{0,10}(\d{4})\s*[년./-]\s*(\d{1,2})\s*[월./-]\s*(\d{1,2})", text)
    if not m:
        return None
    try:
        d = date(*map(int, m.groups()))
    except ValueError:
        return None
    return d if lo <= d <= hi else None


# ── 작은 그리기 도구 ─────────────────────────────────────────────────────────
KST = timezone(timedelta(hours=9))
AS_OF_MIN = date(2023, 6, 1)  # 고를 수 있는 가장 이른 기준일


def kst(ts: str, fmt: str = "%H:%M:%S") -> str:
    """저장은 UTC, 화면은 한국 시간."""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(KST).strftime(fmt)
    except (ValueError, AttributeError):
        return str(ts or "")


def esc(s) -> str:
    return html.escape(str(s))


def chip(verdict: str) -> str:
    return f'<span class="chip {VERDICT_CLASS.get(verdict, "na")}">{esc(verdict)}</span>'


def verdict_bar(counts: dict) -> str:
    total = sum(counts.values()) or 1
    segs = "".join(f'<i style="width:{counts.get(k, 0) / total * 100:.1f}%;background:{VERDICT_COLOR[k]}"></i>' for k in report.ORDER)
    legend = " &nbsp; ".join(f'<span class="small"><b style="color:{VERDICT_COLOR[k]}">●</b> {k} {counts.get(k, 0)}</span>' for k in report.ORDER)
    return f'<div class="bar">{segs}</div>{legend}'


def memo_html(text: str, claims: list[dict], verdicts: dict, selected: str | None) -> str:
    groups: list[list] = []                  # [시작, 끝, [주장…]]: 겹치는 구절은 하나로 묶음
    for c in sorted([c for c in claims if c.get("span")], key=lambda c: c["span"][0]):
        a, b = c["span"]
        if groups and a < groups[-1][1]:
            groups[-1][1] = max(groups[-1][1], b)
            groups[-1][2].append(c)
        else:
            groups.append([a, b, [c]])
    out, pos = [], 0
    for a, b, cs in groups:
        out.append(esc(text[pos:a]))
        vs = [verdicts.get(c["id"], {}).get("verdict", "검증 불가") for c in cs]
        worst = min(vs, key=report.ORDER.index)
        cls = VERDICT_CLASS.get(worst, "na") + (" sel" if any(c["id"] == selected for c in cs) else "")
        ids = "·".join(c["id"] for c in cs)
        tip = " / ".join(f"{c['id']} {v}" for c, v in zip(cs, vs))
        out.append(f'<mark class="{cls}" title="{esc(tip)}">{esc(text[a:b])}<sup>{esc(ids)}</sup></mark>')
        pos = b
    out.append(esc(text[pos:]))
    lines = []
    for line in "".join(out).split(chr(10)):
        if line.startswith("#"):
            lines.append(f"<h4>{line.lstrip('#').strip()}</h4>")
        elif line.strip():
            lines.append(f"<div>{line}</div>")
    return f'<div class="memo">{"".join(lines)}</div>'


def evidence_html(e: dict) -> str:
    if e["kind"] == "quote":
        link = f' · <a href="{esc(e["url"])}" target="_blank">원문 ↗</a>' if e.get("url") else ""
        return (f'<div class="q">“{esc(e["quote"])}”</div>'
                f'<div class="src"><code>{esc(e["id"])}</code> {esc(e["source"])} · {esc(e["location"])}{link}</div>')
    if e["kind"] == "calc":
        ops = " · ".join(f'{esc(o["name"])} = {esc(o["what"])}' for o in e.get("operands", []) if o.get("what"))
        return (f'<div class="fx">{esc(e["label"])}<br><b>{esc(e["steps"])}</b></div>'
                f'<div class="src"><code>{esc(e["id"])}</code> 코드 계산 · {ops}</div>')
    link = f' · <a href="{esc(e["url"])}" target="_blank">공시 ↗</a>' if e.get("url") else ""
    return (f'<div class="fx">{esc(e["text"])}</div>'
            f'<div class="src"><code>{esc(e["id"])}</code> {esc(e["source"])} · 접수 {esc(e.get("filed") or "-")}{link}</div>')


def budget_of(events: list[dict], live: bool) -> dict:
    llm = [e for e in events if e.get("type") == "llm" and e.get("ok")]
    usd = sum(e.get("usd", 0) for e in llm)
    secs = 0.0
    if events:
        t0 = datetime.fromisoformat(events[0]["ts"].replace("Z", "+00:00"))
        t1 = datetime.now(t0.tzinfo) if live else datetime.fromisoformat(events[-1]["ts"].replace("Z", "+00:00"))
        secs = (t1 - t0).total_seconds()
    return {"calls": len(llm), "usd": usd, "seconds": secs, "tools": sum(1 for e in events if e.get("type") == "tool")}


def steps_html(events: list[dict]) -> str:
    status = {k: "wait" for k in ("planner", "verifier", "challenger", "judge", "premortem", "approval")}
    detail = {k: "" for k in status}
    open_batches: dict[str, set] = {"verifier": set(), "challenger": set()}
    done_batches = {"verifier": 0, "challenger": 0}
    for e in events:
        if e.get("type") != "stage":
            continue
        a, s = e.get("agent"), e.get("status")
        if a in ("verifier", "challenger"):
            key = (e.get("batch"), tuple(e.get("claims") or []))
            if s == "start":
                open_batches[a].add(key)
            elif s == "done":
                open_batches[a].discard(key)
                done_batches[a] += 1
            status[a] = "run" if open_batches[a] else "done"
            detail[a] = f"묶음 {done_batches[a]}개 완료" + (f" · {len(open_batches[a])}개 진행" if open_batches[a] else "")
        elif a in status:
            status[a] = {"start": "run", "progress": "run", "loop": "run", "waiting": "run", "done": "done", "decided": "done"}.get(s, status[a])
            detail[a] = e.get("text", "")[:44]
    names = [("planner", "① Planner", "주장 분해 · 계획"), ("verifier", "② Verifier", "사실 검증"),
             ("challenger", "③ Challenger", "반증 탐색"), ("judge", "④ Judge", "판정"),
             ("premortem", "⑤ Pre-mortem", "사전 부검"), ("approval", "사람 · 승인", "결정 대기")]
    return '<div class="steps">' + "".join(
        f'<div class="step {status[k]}"><b>{n}</b>{esc(detail[k] or d)}</div>' for k, n, d in names) + "</div>"


def feed_html(events: list[dict], limit: int = 60) -> str:
    rows = []
    for e in events[-limit:][::-1]:
        t = kst(e["ts"])
        a = AGENT_KO.get(e.get("agent", ""), e.get("agent", ""))
        k = e.get("type")
        if k == "stage":
            rows.append(f'<div><span class="t">{t}</span><span class="a">{esc(a)}</span>{esc(e.get("text", ""))}</div>')
        elif k == "tool":
            cls = "tool" if e.get("ok") else "tool bad"
            rows.append(f'<div class="{cls}"><span class="t">{t}</span><span class="a">{esc(a)}</span>'
                        f'<code>{esc(e["name"])}</code> {esc(e.get("summary", ""))}</div>')
        elif k == "llm" and not e.get("ok"):
            rows.append(f'<div class="tool bad"><span class="t">{t}</span><span class="a">{esc(a)}</span>모델 호출 오류: {esc(e.get("error", ""))[:160]}</div>')
        elif k == "note":
            rows.append(f'<div class="tool"><span class="t">{t}</span><span class="a">{esc(a)}</span>※ {esc(e.get("text", ""))}</div>')
    return '<div class="feed">' + "".join(rows) + "</div>"


def progress_block(events: list[dict], live: bool, limits: config.Limits | None = None, usage: dict | None = None):
    lim = limits or config.Limits()
    b = budget_of(events, live)
    if usage and usage.get("seconds"):      # 저장된 실행: 기록 간격에는 사람의 승인을 기다린 시간이 섞이므로, 실행이 잰 값을 씁니다
        b["seconds"] = usage["seconds"]
    st.html(steps_html(events))
    c1, c2, c3, c4 = st.columns(4)
    c1.progress(min(1.0, b["calls"] / lim.max_llm_calls), text=f"LLM 호출 {b['calls']} / {lim.max_llm_calls}회")
    c2.progress(min(1.0, b["seconds"] / lim.max_seconds), text=f"경과 {b['seconds']:.0f} / {lim.max_seconds:.0f}초")
    c3.progress(min(1.0, b["usd"] / lim.max_usd), text=f"비용 ${b['usd']:.2f} / ${lim.max_usd:.2f}")
    c4.markdown(f"<span class='small'>도구 호출 {b['tools']}회 · 계산·기준일·인용 일치는 코드가 강제</span>", unsafe_allow_html=True)
    with st.container(height=380):
        st.html(feed_html(events))


# ── 상태 ─────────────────────────────────────────────────────────────────────
ss = st.session_state
ss.setdefault("page", PAGES[0])
ss.setdefault("run_id", None)
ss.setdefault("job_id", None)
ss.setdefault("mon_job", None)
ss.setdefault("memo_text", "")
ss.setdefault("memo_name", "")



@st.cache_resource
def seed_demo_runs() -> list[str]:
    """재현용 실행 기록(demo/runs)을 원장에 넣습니다. 프로세스에서 한 번만."""
    return demo.seed()


@st.cache_resource(show_spinner=False)
def warm_tables() -> bool:
    """표를 처음 그릴 때 pandas 를 불러오느라 몇 초 멈추지 않도록, 서버가 켜질 때 뒤에서 미리 불러옵니다. 프로세스에서 한 번만."""
    threading.Thread(target=importlib.import_module, args=("pandas",), daemon=True).start()
    return True


@st.cache_resource(show_spinner="공시 스냅샷을 받아 오는 중입니다…", ttl=120)
def ensure_snapshot() -> bool:
    """서버가 켜질 때 스냅샷을 받지 못했으면(일시적인 접속 실패 등) 화면을 열 때 다시 받아 봅니다. 실패하면 2분 뒤에 다시 시도합니다."""
    if config.CORPUS_DB.exists() or not os.environ.get("REDLINE_SNAPSHOT_URL", "").strip():
        return config.CORPUS_DB.exists()
    try:
        return snapshot.fetch()
    except (Exception, SystemExit) as e:  # noqa: BLE001
        print(f"스냅샷 받기 실패: {type(e).__name__}: {e}", flush=True)
        return False


seed_demo_runs()
warm_tables()
ensure_snapshot()
snap = snapshot_info()
runs = list_runs()

# 주소로 바로 열기: ?run=<실행 ID 또는 latest>&view=<1~6>&claim=C3, 또는 ?example=<dev 메모 ID> (예시 메모를 채운 새 검토)
if "linked" not in ss:
    ss.linked = True
    qp = st.query_params
    ex_key = ROOT / "eval" / "memos" / "dev" / f"{qp.get('example', '')}.key.json"
    if qp.get("example") and ex_key.is_file() and ex_key.parent.resolve() == (ROOT / "eval" / "memos" / "dev").resolve():
        k = json.loads(ex_key.read_text(encoding="utf-8"))
        ss.memo_text, ss.memo_name = memo_mod.load_memo((ex_key.parent / k["memo"]).read_bytes(), k["memo"]), k["memo"]
        ss.ticker, ss.as_of = k["ticker"], date.fromisoformat(k["as_of"])
    want = qp.get("run", "")
    if want == "latest" and runs:
        want = runs[0]["run_id"]
    if want and any(r["run_id"] == want for r in runs):
        ss.run_id, ss.page = want, PAGES[1]
    if qp.get("view", "").isdigit() and 1 <= int(qp["view"]) <= len(PAGES):
        ss.page = PAGES[int(qp["view"]) - 1]
    if qp.get("claim"):
        ss.sel_claim = qp["claim"]

with st.sidebar:
    st.html('<div class="brand"><i></i>REDLINE</div><div class="tag">투자 메모를 반박하는 레드팀 AI Agent</div>')
    st.divider()
    options = [None] + [r["run_id"] for r in runs]
    labels = {None: "＋ 새 검토"} | {r["run_id"]: f"{r['ticker']} · {r['as_of']} · {STATUS_KO.get(r['status'], r['status'])} · {kst(r['started_at'], '%m-%d %H:%M')}" for r in runs}
    if ss.run_id not in options:
        options.insert(1, ss.run_id)
        labels[ss.run_id] = f"{ss.run_id} (진행 중)"
    picked = st.selectbox("실행 선택", options, index=options.index(ss.run_id), format_func=lambda x: labels[x])
    if picked != ss.run_id:
        ss.run_id, ss.page = picked, (PAGES[1] if picked else PAGES[0])
        st.rerun()
    st.divider()
    if snap:
        st.markdown(f"**공시 스냅샷** <span class='small'>(재현 가능)</span>", unsafe_allow_html=True)
        st.markdown(
            f"<span class='small'>대상 {len(snap['targets'])}개사 + peer {snap['n_companies'] - len(snap['targets'])}개사<br>"
            f"공시 {snap['n_filings']:,}건 · 문단 {snap['n_chunks']:,}개 · 재무수치 {snap['n_facts']:,}건<br>"
            f"접수일 {snap['min_filed']} ~ {snap['max_filed']}<br>수집 {snap['meta'].get('snapshot_at', '-')[:10]} · SEC EDGAR (공개 자료)</span>",
            unsafe_allow_html=True)
    st.divider()
    st.markdown("<span class='small'>매수·매도 의견을 내지 않습니다. 메모의 주장이 공개 공시로 뒷받침되는지 점검하고, 최종 판단은 사람이 합니다.</span>",
                unsafe_allow_html=True)

if snap is None:
    if os.environ.get("REDLINE_SNAPSHOT_URL", "").strip():
        st.error("공시 스냅샷을 받아 오지 못했습니다. 잠시 뒤 새로 고침해 주세요.")
    else:
        st.error("공시 스냅샷이 없습니다. 먼저 `python -m redline.sec.ingest` 와 `python -m redline.index.build` 를 실행하세요.")
    st.stop()

state = graph.load_run(ss.run_id) if ss.run_id else None
job = jobs.get(ss.job_id)
running = bool(job and not job.done and job.job_id == ss.run_id)

page = st.segmented_control("화면", PAGES, key="page", label_visibility="collapsed") or PAGES[0]


# ── 화면 1: 메모 · 실행 ──────────────────────────────────────────────────────
def page_run():
    if running or (job and job.job_id == ss.run_id and job.done and (job.error or state is None)):
        st.subheader("Agent 실행 중" if running else "실행 종료")
        live_panel()
        return
    if state is not None:
        st.subheader(state["memo"]["title"])
        c = report.counts(state)
        st.html(f"<span class='chip line'>{esc(state['ticker'])}</span> <span class='chip line'>기준일 {esc(state['as_of'])}</span> "
                f"<span class='chip line'>{esc(STATUS_KO.get(state.get('status', ''), state.get('status', '')))}</span>" + verdict_bar(c))
        st.caption("저장된 실행의 진행 기록입니다 (재현 모드: 모델을 다시 호출하지 않습니다).")
        progress_block(load_events(ss.run_id), live=False, usage=state.get("usage"))
        return

    st.subheader("투자 메모를 올리고 기준일을 정하면, Agent가 주장마다 공시 근거를 찾아 판정합니다")
    left, right = st.columns([3, 2], gap="large")
    with left:
        up = st.file_uploader("투자 메모 (PDF · Word · 텍스트)", type=["pdf", "docx", "txt", "md"])
        if up is not None and up.name != ss.memo_name:
            ss.memo_text, ss.memo_name = memo_mod.load_memo(up.getvalue(), up.name), up.name
            # 올린 메모에서 대상 기업과 기준일을 읽어 오른쪽 칸을 미리 채웁니다 (사람이 바꿀 수 있습니다).
            found_t = guess_target(ss.memo_text, [t["ticker"] for t in snap["targets"]])
            found_d = guess_as_of(ss.memo_text, AS_OF_MIN, date.fromisoformat(snap["max_filed"]))
            if found_t:
                ss.ticker = found_t
            if found_d:
                ss.as_of = found_d
            ss.prefilled = (up.name, found_t, found_d.isoformat() if found_d else None)
        ex = sorted((ROOT / "eval" / "memos" / "dev").glob("*.key.json"))
        if ex:
            c1, c2 = st.columns([3, 1])
            pick = c1.selectbox("예시 메모 (합성 메모: 일부러 오류를 심어 둔 평가용)", ex, format_func=lambda f: f.name.replace(".key.json", "").replace("_", " · 기준일 "),
                                label_visibility="collapsed")
            if c2.button("예시 불러오기", use_container_width=True):
                k = json.loads(pick.read_text(encoding="utf-8"))
                ss.memo_text, ss.memo_name = memo_mod.load_memo((pick.parent / k["memo"]).read_bytes(), k["memo"]), k["memo"]
                ss.ticker, ss.as_of = k["ticker"], date.fromisoformat(k["as_of"])
                st.rerun()
        ss.memo_text = st.text_area("메모 본문", ss.memo_text, height=360, placeholder="메모를 올리거나 여기에 붙여 넣으세요.")
    with right:
        tickers = [t["ticker"] for t in snap["targets"]]
        names = {t["ticker"]: t["name"] for t in snap["targets"]}
        if ss.get("ticker") not in tickers:
            ss.ticker = tickers[0]
        ss.setdefault("as_of", date.fromisoformat(snap["max_filed"]))
        ticker = st.selectbox("대상 기업 (MVP: 미국 상장 비금융 6개사)", tickers, key="ticker", format_func=lambda t: f"{t} · {names[t]}")
        as_of = st.date_input("기준일 (이 날짜 이후 접수된 공시는 Agent가 볼 수 없습니다)", key="as_of", min_value=AS_OF_MIN,
                              max_value=date.fromisoformat(snap["max_filed"]))
        pre = ss.get("prefilled")
        if pre and pre[0] == ss.memo_name and (pre[1] or pre[2]):
            got = " · ".join(x for x in (f"대상 기업 {pre[1]}" if pre[1] else "", f"기준일 {pre[2]}" if pre[2] else "") if x)
            st.markdown(f"<span class='small'>올린 메모에서 읽어 채웠습니다: {esc(got)}. 맞는지 확인해 주세요.</span>", unsafe_allow_html=True)
        in_memo = guess_target(ss.memo_text, tickers)
        if in_memo and in_memo != ticker:
            st.warning(f"메모 본문에는 {in_memo}가 가장 많이 나오는데 대상 기업은 {ticker}로 골라져 있습니다. 대상 기업을 확인해 주세요.")
        rf = recent_filings(ticker, as_of.isoformat())
        st.markdown("<span class='small'>기준일 시점의 최근 정기 공시: " + (", ".join(f"{r['filing_key']} ({r['filed_date']})" for r in rf) or "없음")
                    + "</span>", unsafe_allow_html=True)
        mode = st.radio("실행 범위", ["full", "verify_only"], horizontal=True,
                        format_func=lambda m: {"full": "전체 (검증 ∥ 반증 → 판정 → 사전 부검)", "verify_only": "검증 전용"}[m])
        lim = config.Limits()
        st.markdown(f"<span class='small'>메모당 한도: LLM {lim.max_llm_calls}회 · {lim.max_seconds / 60:.0f}분 · ${lim.max_usd:.0f}. "
                    "도달하면 미완 항목을 명시하고 끝냅니다.</span>", unsafe_allow_html=True)
        ok, why = live_ready()
        allowed = gate("run") if ok else False
        if not ok:
            st.info(why)
        if st.button("검토 시작", type="primary", disabled=not (ok and allowed) or not ss.memo_text.strip(), use_container_width=True):
            start_run(ss.memo_text, ticker, as_of.isoformat(), mode)


def start_run(text: str, ticker: str, as_of: str, mode: str):
    rt = runtime.create(ticker, as_of)
    job_ = jobs.start(rt.run_id, "run", lambda: graph.start_run(text, ticker, as_of, mode=mode, rt=rt), events=rt.sink.events)
    ss.run_id = ss.job_id = job_.job_id
    st.rerun()


@st.fragment(run_every=1.0)
def live_panel():
    j = jobs.get(ss.job_id)
    if j is None:
        return
    progress_block(list(j.events), live=not j.done)
    if j.error:
        st.error(f"실행 중 오류: {j.error}")
    elif j.done:
        ss.page = PAGES[1]
        st.rerun(scope="app")


# ── 화면 2: 판정 보드 ────────────────────────────────────────────────────────
def need_state() -> bool:
    if state is None or not state.get("claims"):
        st.info("왼쪽에서 실행을 고르거나 새 검토를 시작하세요." if not running else "실행이 끝나면 여기에 결과가 나타납니다.")
        return False
    return True


def page_board():
    if not need_state():
        return
    claims, verdicts = state["claims"], state.get("verdicts", {})
    ev = report.evidence_index(state)
    counts = report.counts(state)
    u = state.get("usage") or {}
    top = st.columns([5, 2])
    top[0].html(f"<b style='font-size:1.15rem'>{esc(state['memo']['title'])}</b> &nbsp;<span class='chip line'>{esc(state['ticker'])}</span> "
                f"<span class='chip line'>기준일 {esc(state['as_of'])}</span><br><span class='small'>주장 {len(claims)}건</span>" + verdict_bar(counts))
    top[1].html(f"<div class='small' style='text-align:right'>LLM {u.get('calls', 0)}회 · {u.get('seconds', 0):.0f}초 · ${u.get('usd', 0):.2f}"
                + (f"<br><b style='color:#d7263d'>한도 도달</b>: {esc(u['stopped'])}" if u.get("stopped") else "") + "</div>")
    order = sorted(claims, key=lambda c: (report.ORDER.index(verdicts.get(c["id"], {}).get("verdict", "검증 불가")), int(c["id"][1:])))
    ids = [c["id"] for c in order]
    by_id = {c["id"]: c for c in claims}
    left, right = st.columns([5, 6], gap="large")
    with right:
        pick = st.pills("판정", report.ORDER, selection_mode="multi", default=None, label_visibility="collapsed")
        shown = [i for i in ids if not pick or verdicts.get(i, {}).get("verdict") in pick] or ids
        if ss.get("sel_claim") not in shown:
            ss.sel_claim = shown[0]
        with st.container(height=300):
            sel = st.radio("주장", shown, label_visibility="collapsed", key="sel_claim",
                           format_func=lambda i: f"{report.MARK.get(verdicts.get(i, {}).get('verdict', ''), '⚪')} {i} · {verdicts.get(i, {}).get('verdict', '-')} · {by_id[i]['text'][:58]}")
    with left:
        st.html(memo_html(state["memo"]["text"], claims, verdicts, sel))
        st.caption("색 표시는 판정 등급입니다. 오른쪽에서 주장을 고르면 근거 원문의 위치, 수식, 반론을 한 화면에서 봅니다.")
    with right:
        c, v = by_id[sel], verdicts.get(sel, {})
        err = f" <span class='chip line'>{esc(v['error_type'])}</span>" if v.get("error_type") not in (None, "없음") else ""
        rounds = f" <span class='chip line'>재탐색 {v['round']}회</span>" if v.get("round") else ""
        body = [f"<div class='card'><h5>{chip(v.get('verdict', '-'))} <code>{esc(sel)}</code> {esc(c['type'])}{err}{rounds}</h5>"
                f"<div>{esc(c['text'])}</div>", f"<div class='dt'>판정 이유</div><div>{esc(v.get('reason', ''))}</div>"]
        if v.get("strongest_counter"):
            body.append(f"<div class='dt'>가장 강한 반론</div><div>{esc(v['strongest_counter'])}</div>")
        cited = [ev[i] for i in v.get("cited", []) if i in ev]
        if cited:
            body.append("<div class='dt'>근거 (원문 일치·기준일·계산을 코드가 확인한 것만)</div>" + "".join(evidence_html(e) for e in cited))
        if v.get("discarded"):
            body.append("<div class='dt'>판정 폐기</div><div>인용한 근거가 검사를 통과하지 못해 '검증 불가'로 처리했습니다.</div>")
        st.html("".join(body) + "</div>")
        with st.expander("두 담당이 따로 제출한 내용 (서로의 결과는 보지 못함)"):
            for side, name in (("verifier", "② Verifier · 사실 검증"), ("challenger", "③ Challenger · 반증 탐색")):
                for f in (state.get(side) or {}).get(sel, []):
                    head = f"**{name}**" + (f" · 재탐색 {f['round']}회차" if f.get("round") else "")
                    tag = judge_tag(f)
                    st.markdown(f"{head} · {tag}\n\n{f['summary']}" + (f"\n\n**코드 진단** {f['diagnosis']}" if f.get("diagnosis") else ""))
                    others = [e for e in f["evidence"] if e["id"] not in v.get("cited", [])]
                    if others:
                        st.html("".join(evidence_html(e) for e in others))
                    if f.get("discarded"):
                        st.caption(f"코드 검사에서 폐기된 근거 {len(f['discarded'])}건: "
                                   + "; ".join(f"{d.get('ref') or d.get('chunk_id')} ({d['why']})" for d in f["discarded"]))
            if c.get("plan", {}).get("check"):
                st.caption(f"검증 계획: {c['plan']['check']}")


def judge_tag(f: dict) -> str:
    from redline.agents.judge import STATUS_KO, STRENGTH_KO
    if f["side"] == "verifier":
        return f"상태 {STATUS_KO.get(f['status'], f['status'])} · 메모 {f.get('claimed') or '-'} · 공시 {f.get('actual') or '-'}"
    return f"반증 강도 {STRENGTH_KO.get(f['strength'], f['strength'])}"


# ── 화면 3: 반박 리포트 · 질문지 ─────────────────────────────────────────────
def page_report():
    if not need_state():
        return
    pm = state.get("premortem") or {}
    ev = report.evidence_index(state)
    if not pm:
        st.info("검증 전용 실행에는 반박 리포트가 없습니다." if state.get("mode") == "verify_only" else "사전 부검 결과가 없습니다.")
        return
    if pm.get("incomplete"):
        st.warning(f"사전 부검을 마치지 못했습니다: {pm['incomplete']}")
    a, b = st.columns([6, 5], gap="large")
    with a:
        st.markdown("#### ② 반박 리포트")
        if pm.get("thesis"):
            st.html(f"<div class='card'><div class='dt' style='margin-top:0'>메모의 투자 논리</div>{esc(pm['thesis'])}</div>")
        for i, t in enumerate(pm.get("top_counters") or [], 1):
            rel = " ".join(f"<span class='chip line'>{esc(x)}</span>" for x in t.get("linked_claims", []))
            st.html(f"<div class='card'><h5>반론 {i}. {esc(t['title'])} {rel}</h5><div>{esc(t['argument'])}</div>"
                    + "".join(evidence_html(ev[x]) for x in t["cited"] if x in ev) + "</div>")
        oms = [o for o in state.get("omissions") or [] if (state.get("omission_verdicts") or {}).get(o["id"], {}).get("material")]
        if oms:
            st.markdown("##### 메모가 다루지 않은 리스크")
            for o in oms:
                st.html(f"<div class='card'><h5>{esc(o['title'])}</h5><div>{esc(o['detail'])}</div>"
                        + "".join(evidence_html(e) for e in o["evidence"][:3]) + "</div>")
    with b:
        st.markdown("#### 실패 시나리오 <span class='small'>3년 뒤 이 투자가 실패했다면</span>", unsafe_allow_html=True)
        for s_ in pm.get("failure_scenarios") or []:
            sig = "".join(f"<li>{esc(x)}</li>" for x in s_["early_signals"])
            st.html(f"<div class='card'><h5>{esc(s_['title'])}</h5><div>{esc(s_['story'])}</div><div class='dt'>조기 경보</div><ul style='margin:.2rem 0 0 1rem'>{sig}</ul></div>")
        st.markdown("#### ③ 심의 질문지")
        for i, q in enumerate(pm.get("ic_questions") or [], 1):
            rel = " ".join(f"<span class='chip line'>{esc(x)}</span>" for x in q.get("linked_claims", []))
            st.html(f"<div class='card'><b>{i}. {esc(q['question'])}</b> {rel}<div class='small' style='margin-top:4px'>{esc(q['why'])}</div></div>")
    st.download_button("결과 문서 내려받기 (Markdown)", report.to_markdown(state), file_name=f"REDLINE_{state['run_id']}.md")


# ── 화면 4: 레드라인 · 승인 ──────────────────────────────────────────────────
def page_approval():
    if not need_state():
        return
    pm = state.get("premortem") or {}
    lines = pm.get("redlines") or []
    led = state.get("ledger") or {}
    status = state.get("status")
    st.markdown("#### ④ 레드라인 <span class='small'>투자 논리가 깨졌다고 볼 측정 가능한 조건. Agent는 제안만 하고, 확정은 사람이 합니다.</span>",
                unsafe_allow_html=True)
    if led.get("version_id"):
        st.success(f"승인 완료 · 원장 버전 {led['version_id']} · {kst(led['approved_at'], '%Y-%m-%d %H:%M')} (KST) · 레드라인 {len(led['redline_ids'])}건 감시 중")
    elif status == "rejected":
        st.warning("반려된 실행입니다. 원장에 기록되지 않았고 감시도 시작되지 않았습니다.")
    if not lines:
        st.info("레드라인 제안이 없습니다.")
        return
    editable = status == "awaiting_approval"
    weak = [c for c in state["claims"] if state["verdicts"].get(c["id"], {}).get("verdict") in ("반박", "약함")]
    with st.form("approval"):
        edited = []
        for r in lines:
            spec, cur = r["spec"], r.get("current") or {}
            cols = st.columns([0.6, 6, 2.2])
            keep = cols[0].checkbox("채택", value=True, key=f"keep_{r['id']}", disabled=not editable, label_visibility="collapsed")
            kind = "코드 재계산" if spec["kind"] == "metric" else "새 공시 본문 확인"
            now = f" · 현재 <b>{esc(cur['display'])}</b> ({esc(cur['period'])})" if cur.get("evaluable") else ""
            rel = " ".join(f"<span class='chip line'>{esc(x)}</span>" for x in r.get("linked_claims", []))
            cols[1].html(f"<div class='rl'><b>{esc(r['title'])}</b> {rel}<br><span class='small'>{kind} · {esc(redlines.condition_text(spec))}{now}</span>"
                         f"<br><span class='small'>{esc(r['rationale'])}</span>"
                         + (f"<br><span class='small' style='color:#d7263d'>주의: {esc(r['note'])}</span>" if r.get("note") else "") + "</div>")
            th = spec["threshold"]
            if spec.get("operator") in redlines.OPS:
                th = cols[2].number_input(f"임계값 ({spec['operator']} · {UNIT_KO.get(spec['unit'], spec['unit'])})", value=float(spec["threshold"]), key=f"th_{r['id']}",
                                          disabled=not editable)
            if keep:
                edited.append({**r, "spec": {**spec, "threshold": th}})
        responses = {}
        if weak:
            with st.expander(f"반론에 대한 답변 남기기 (선택 · 반박·약함 {len(weak)}건)"):
                for c in weak:
                    v = state["verdicts"][c["id"]]
                    responses[c["id"]] = st.text_input(f"{c['id']} · {v['verdict']} · {c['text'][:70]}", key=f"resp_{c['id']}", disabled=not editable,
                                                       placeholder="수용 / 보완 예정 / 반론에 대한 답변")
        cc = st.columns([3, 2, 2])
        approver = cc[0].text_input("승인자", value="", placeholder="이름 또는 직함", disabled=not editable)
        ok_ = cc[1].form_submit_button("승인하고 감시 시작", type="primary", disabled=not editable, use_container_width=True)
        no_ = cc[2].form_submit_button("반려", disabled=not editable, use_container_width=True)
    if editable and (ok_ or no_):
        decision = {"approved": bool(ok_), "approver": approver.strip() or "reviewer",
                    "responses": {k: v for k, v in responses.items() if v.strip()}, "redlines": edited}
        graph.resume_run(state["run_id"], decision)
        st.rerun()
    if editable:
        st.caption("승인 전에는 원장에 아무것도 기록되지 않고 감시도 시작되지 않습니다.")


# ── 화면 5: 감시 ─────────────────────────────────────────────────────────────
def page_monitor():
    if not need_state():
        return
    led = state.get("ledger") or {}
    if not led.get("version_id"):
        st.info("승인된 실행만 감시할 수 있습니다. '레드라인 · 승인' 화면에서 승인하세요.")
        return
    vid = led["version_id"]
    st.markdown(f"#### ⑥ 레드라인 감시 <span class='small'>원장 버전 {esc(vid)} · 승인 당시 기준일 {esc(state['as_of'])}</span>", unsafe_allow_html=True)
    mj = jobs.get(ss.mon_job)
    if mj and not mj.done:
        st.markdown("**새 공시로 재점검 중**")
        monitor_live()
        return
    con = store.corpus()
    nxt = monitor.next_filing_dates(con, state["ticker"], state["as_of"])
    con.close()
    c1, c2 = st.columns([4, 2])
    if nxt:
        opt = c1.selectbox("새 공시 투입 (스냅샷에 들어 있는, 승인 이후 접수된 공시)", nxt,
                           format_func=lambda f: f"{f['filing_key']} · {f['filed_date']} 접수 (이 날짜까지의 공시로 재점검)")
        ok, why = live_ready()
        allowed = gate("monitor") if ok else False
        if c2.button("재점검 실행", type="primary", disabled=not (ok and allowed), use_container_width=True):
            as_of = opt["filed_date"]
            rt = runtime.create(state["ticker"], as_of, run_id=f"M-{vid}-{as_of}")
            ss.mon_job = jobs.start(rt.run_id, "monitor", lambda: monitor.check(vid, as_of, rt=rt), events=rt.sink.events).job_id
            st.rerun()
        if not ok:
            st.caption(why)
    else:
        st.caption("스냅샷에 승인 이후 접수된 정기 공시가 없습니다.")
    if mj and mj.error:
        st.error(mj.error)
    reps = monitor.reports(vid)
    if not reps:
        st.caption("아직 재점검 이력이 없습니다.")
    for rep in reps:
        hit = rep["n_breached"]
        with st.container(border=True):
            st.markdown(f"**{rep['base_as_of']} → {rep['as_of']}** · 새 공시 " + ", ".join(f"`{f['filing_key']}`" for f in rep["new_filings"])
                        + f" · LLM {rep['usage']['calls']}회 ${rep['usage']['usd']:.2f}")
            (st.error if hit else st.success)(f"레드라인 {len(rep['results'])}건 중 {hit}건 도달" if hit else "도달한 레드라인이 없습니다.")
            for r in rep["results"]:
                mark = "🔴 도달" if r["breached"] else "🟢 이상 없음"
                body = f"<div class='card'><h5>{mark} · {esc(r['title'])}</h5><div>{esc(r.get('explanation', ''))}</div>"
                if r.get("quote"):
                    link = f' · <a href="{esc(r["url"])}" target="_blank">원문 ↗</a>' if r.get("url") else ""
                    body += f"<div class='q'>“{esc(r['quote'])}”</div><div class='src'>{esc(r.get('source', ''))} · {esc(r.get('location', ''))}{link}</div>"
                st.html(body + "</div>")
            if rep["rechecks"]:
                st.markdown("**연결된 주장 재검증** (새 기준일의 공시로 다시 검증·판정)")
                for x in rep["rechecks"]:
                    st.html(f"<div class='card'><h5><code>{esc(x['claim_id'])}</code> {chip(x['before'])} → {chip(x['after'])}</h5>"
                            f"<div class='small'>{esc(x['claim_text'])}</div><div style='margin-top:6px'>{esc(x['reason'])}</div>"
                            + "".join(evidence_html(e) for e in x.get("evidence", [])[:4]) + "</div>")


@st.fragment(run_every=1.0)
def monitor_live():
    j = jobs.get(ss.mon_job)
    if j is None:
        return
    with st.container(height=320):
        st.html(feed_html(list(j.events)))
    if j.done:
        st.rerun(scope="app")


# ── 화면 6: 실행 기록 ────────────────────────────────────────────────────────
def page_log():
    if ss.run_id is None:
        st.info("실행을 고르면 모델 호출과 도구 호출 기록을 볼 수 있습니다.")
        return
    events = list(job.events) if running else load_events(ss.run_id)
    u = (state or {}).get("usage") or {}
    st.markdown("#### 실행 기록 <span class='small'>모든 모델 호출과 도구 호출이 남습니다</span>", unsafe_allow_html=True)
    if u.get("by_role"):
        rows = [{"역할": AGENT_KO.get(k, k), "호출": v["calls"], "입력 토큰": v["in"] + v["cache_read"] + v["cache_write"],
                 "캐시 읽기": v["cache_read"], "출력 토큰": v["out"], "비용($)": round(v["usd"], 3)} for k, v in u["by_role"].items()]
        st.dataframe(rows, hide_index=True, use_container_width=True)
    table = []
    for e in events:
        k = e.get("type")
        if k == "tool":
            table.append({"시각": kst(e["ts"]), "담당": AGENT_KO.get(e.get("agent", ""), e.get("agent", "")), "종류": "도구", "이름": e["name"],
                          "내용": e.get("summary", ""), "인수": json.dumps(e.get("args", {}), ensure_ascii=False)[:300], "ms": e.get("ms")})
        elif k == "llm":
            table.append({"시각": kst(e["ts"]), "담당": AGENT_KO.get(e.get("agent", ""), e.get("agent", "")), "종류": "모델", "이름": e.get("model", ""),
                          "내용": (f"{e.get('label', '')} · 입력 {e.get('in', 0) + e.get('cache_read', 0) + e.get('cache_write', 0):,} · 출력 {e.get('out', 0):,} · ${e.get('usd', 0):.3f}"
                                   if e.get("ok") else f"오류: {e.get('error', '')[:120]}"), "인수": "", "ms": e.get("ms")})
        elif k in ("stage", "note"):
            table.append({"시각": kst(e["ts"]), "담당": AGENT_KO.get(e.get("agent", ""), e.get("agent", "")), "종류": "단계", "이름": e.get("status", ""),
                          "내용": e.get("text", ""), "인수": "", "ms": None})
    st.dataframe(table, hide_index=True, use_container_width=True, height=520)
    if state and state.get("notes"):
        st.markdown("**처리 메모**\n" + "\n".join(f"- {n}" for n in state["notes"]))


{PAGES[0]: page_run, PAGES[1]: page_board, PAGES[2]: page_report, PAGES[3]: page_approval, PAGES[4]: page_monitor,
 PAGES[5]: page_log}[page]()
