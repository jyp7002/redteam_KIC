"""REDLINE 화면 (Streamlit).  실행:  streamlit run app.py

메모 업로드 → 실시간 진행(호출 도구 표시) → 판정 보드(원문 위치·수식·반론) → 승인 → 새 공시 투입 시 레드라인 재점검.
화면 스타일은 app.css, 서체는 static/ 에 있습니다 (기획서·발표 자료와 같은 색과 서체).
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

st.set_page_config(page_title="REDLINE · 투자 메모 레드팀 Agent", page_icon="🟥", layout="wide", initial_sidebar_state="collapsed")

VERDICT_CLASS = {"확인": "ok", "약함": "weak", "반박": "no", "검증 불가": "na"}
VERDICT_BADGE = {"확인": "green", "약함": "orange", "반박": "red", "검증 불가": "gray"}     # 위젯 라벨 안의 색 표지
AGENT_KO = {"planner": "Planner", "extract": "Planner", "extract_check": "Planner", "verifier": "Verifier", "challenger": "Challenger",
            "judge": "Judge", "premortem": "Pre-mortem", "approval": "사람 · 승인", "ledger": "원장", "monitor": "Monitor",
            "run": "실행"}
AGENT_NO = {"planner": 1, "extract": 1, "extract_check": 1, "verifier": 2, "challenger": 3, "judge": 4, "premortem": 5, "monitor": 6}   # 여섯 Agent 의 번호
ROLE_NOTE = {"extract": "주장 분해", "extract_check": "누락 점검", "planner": "검증 계획"}                  # 사용량 표에서 같은 담당의 호출을 구분
STATUS_KO = {"running": "실행 중", "awaiting_approval": "승인 대기", "done": "승인 완료", "rejected": "반려", "error": "오류"}
STATUS_CLASS = {"done": "ok", "awaiting_approval": "weak", "rejected": "na", "error": "no"}
UNIT_KO = {"percent": "%", "USD_billions": "십억 달러", "USD_millions": "백만 달러", "ratio": "배", "count": "건"}
PAGES = ["메모 · 실행", "판정 보드", "반박 리포트 · 질문지", "레드라인 · 승인", "감시", "실행 기록"]

st.html(f"<style>{(ROOT / 'app.css').read_text(encoding='utf-8')}</style>")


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
PERSON = '<i class="me"></i>'     # 사람 단계 표시 (app.css 가 그립니다)


def kst(ts: str, fmt: str = "%H:%M:%S") -> str:
    """저장은 UTC, 화면은 한국 시간."""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(KST).strftime(fmt)
    except (ValueError, AttributeError):
        return str(ts or "")


def esc(s) -> str:
    return html.escape(str(s))


def md_plain(s: str) -> str:
    """위젯 라벨(Markdown)에 넣는 본문: 기호가 서식이나 수식으로 해석되지 않게 합니다."""
    return re.sub(r"([\\`*_\[\]$~<>|])", r"\\\1", s)


def chip(verdict: str) -> str:
    return f'<span class="chip {VERDICT_CLASS.get(verdict, "na")}">{esc(verdict)}</span>'


def cids(ids) -> str:
    """연결된 주장 번호 꼬리표."""
    return "".join(f'<span class="chip cid">{esc(x)}</span>' for x in ids or [])


def sec(title: str, no: str = "", sub: str = "") -> str:
    """구역 제목: [번호] 제목 설명."""
    return ('<div class="sec">' + (f'<span class="no">{esc(no)}</span>' if no else "") + f'<div class="h2">{esc(title)}</div>'
            + (f"<small>{esc(sub)}</small>" if sub else "") + "</div>")


def run_header_html(s: dict, started: str | None) -> str:
    """실행 머리: 메모 제목 · 대상 · 기준일 · 상태와 판정 점수판."""
    c, u = report.counts(s), s.get("usage") or {}
    status = s.get("status", "")
    tiles = f'<div class="sb"><b>{len(s["claims"])}</b><span>주장</span></div>' + "".join(
        f'<div class="sb {VERDICT_CLASS[k]}"><b>{c.get(k, 0)}</b><span>{k}</span></div>' for k in report.ORDER)
    when = f" · {kst(started, '%Y-%m-%d %H:%M')} KST" if started else ""
    stopped = f' · <em>한도 도달: {esc(u["stopped"])}</em>' if u.get("stopped") else ""
    only = '<span class="chip line">검증 전용</span>' if s.get("mode") == "verify_only" else ""
    return (f'<div class="rh"><div class="rh-l"><div class="eyebrow">{esc(s["run_id"])}{when}</div>'
            f'<div class="h1">{esc(s["memo"]["title"])}</div>'
            f'<div class="rh-m"><span class="chip tk">{esc(s["ticker"])}</span><span class="chip line">기준일 {esc(s["as_of"])}</span>'
            f'<span class="chip {STATUS_CLASS.get(status, "line")}">{esc(STATUS_KO.get(status, status))}</span>{only}</div></div>'
            f'<div class="rh-r"><div class="sbs">{tiles}</div>'
            f'<div class="use">LLM {u.get("calls", 0)}회 · {u.get("seconds", 0):.0f}초 · ${u.get("usd", 0):.2f}{stopped}</div></div></div>')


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
            lines.append(f'<div class="mh{"" if lines else " t"}">{line.lstrip("#").strip()}</div>')
        elif line.strip():
            lines.append(f"<div>{line}</div>")
    legend = "".join(f'<span><i class="{VERDICT_CLASS[k]}"></i>{k}</span>' for k in report.ORDER)
    return f'<div class="memo"><div class="memo-h"><b>메모 원문</b><div class="legend">{legend}</div></div>{"".join(lines)}</div>'


def quote_html(quote: str, source: str, location: str, url: str | None, eid: str = "") -> str:
    link = f' · <a href="{esc(url)}" target="_blank">원문 ↗</a>' if url else ""
    tag = f'<span class="id">{esc(eid)}</span>' if eid else ""
    return (f'<div class="ev quote"><span class="kd">원문 인용</span>“{esc(quote)}”'
            f'<div class="src">{tag}{esc(source)} · {esc(location)}{link}</div></div>')


def evidence_html(e: dict) -> str:
    if e["kind"] == "quote":
        return quote_html(e["quote"], e["source"], e["location"], e.get("url"), e["id"])
    if e["kind"] == "calc":
        ops = " · ".join(f'{esc(o["name"])} = {esc(o["what"])}' for o in e.get("operands", []) if o.get("what"))
        return (f'<div class="ev calc"><span class="kd">코드 계산</span><div class="fx"><span>{esc(e["label"])}</span><br>{esc(e["steps"])}</div>'
                f'<div class="src"><span class="id">{esc(e["id"])}</span>{ops}</div></div>')
    link = f' · <a href="{esc(e["url"])}" target="_blank">공시 ↗</a>' if e.get("url") else ""
    return (f'<div class="ev fact"><span class="kd">공시 수치</span><div class="fx">{esc(e["text"])}</div>'
            f'<div class="src"><span class="id">{esc(e["id"])}</span>{esc(e["source"])} · 접수 {esc(e.get("filed") or "-")}{link}</div></div>')


def budget_of(events: list[dict], live: bool) -> dict:
    llm = [e for e in events if e.get("type") == "llm" and e.get("ok")]
    usd = sum(e.get("usd", 0) for e in llm)
    secs = 0.0
    if events:
        t0 = datetime.fromisoformat(events[0]["ts"].replace("Z", "+00:00"))
        t1 = datetime.now(t0.tzinfo) if live else datetime.fromisoformat(events[-1]["ts"].replace("Z", "+00:00"))
        secs = (t1 - t0).total_seconds()
    return {"calls": len(llm), "usd": usd, "seconds": secs, "tools": sum(1 for e in events if e.get("type") == "tool")}


def steps_html(events: list[dict], preview: bool = False) -> str:
    """여섯 단계의 진행 상태. 검증과 반증은 병렬로 돌기 때문에 한 묶음으로 그립니다. preview: 실행 전에 순서만 보여 줄 때."""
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

    def node(k: str, no: str, name: str, d: str) -> str:
        s = "pre" if preview else status[k]
        dot = "✓" if s == "done" else no
        return f'<div class="node {s}"><span class="dot">{dot}</span><div><b>{name}</b><small>{esc(detail[k] or d)}</small></div></div>'

    link = '<span class="link"></span>'
    return ('<div class="steps">' + node("planner", "1", "Planner", "주장 분해 · 검증 계획") + link
            + '<div class="par">' + node("verifier", "2", "Verifier", "사실 검증") + node("challenger", "3", "Challenger", "반증 탐색") + "</div>" + link
            + node("judge", "4", "Judge", "판정 · 근거 부족 시 재탐색") + link + node("premortem", "5", "Pre-mortem", "사전 부검 · 레드라인 제안") + link
            + node("approval", PERSON, "사람 · 승인", "승인해야 원장 기록 · 감시 시작") + "</div>")


def feed_html(events: list[dict], limit: int = 60) -> str:
    rows = []
    for e in events[-limit:][::-1]:
        k = e.get("type")
        if k == "stage":
            cls, body = "", esc(e.get("text", ""))
        elif k == "tool":
            cls, body = ("tool" if e.get("ok") else "tool bad"), f'<span class="fn">{esc(e["name"])}</span>{esc(e.get("summary", ""))}'
        elif k == "llm" and not e.get("ok"):
            cls, body = "tool bad", "모델 호출 오류: " + esc(e.get("error", ""))[:160]
        elif k == "note":
            cls, body = "tool", "※ " + esc(e.get("text", ""))
        else:
            continue
        rows.append(f'<div class="r {cls}"><span class="t">{kst(e["ts"])}</span>'
                    f'<span class="a">{esc(AGENT_KO.get(e.get("agent", ""), e.get("agent", "")))}</span><span class="x">{body}</span></div>')
    return '<div class="feed">' + "".join(rows) + "</div>"


def gauge(label: str, value: str, limit: str, ratio: float) -> str:
    cls = " over" if ratio >= 1 else " warn" if ratio >= 0.85 else ""
    return (f'<div class="g{cls}"><div class="gl"><span>{label}</span><b>{value}<small> / {limit}</small></b></div>'
            f'<div class="gb"><i style="width:{min(1.0, ratio) * 100:.1f}%"></i></div></div>')


def progress_block(events: list[dict], live: bool, limits: config.Limits | None = None, usage: dict | None = None):
    lim = limits or config.Limits()
    b = budget_of(events, live)
    if usage and usage.get("seconds"):      # 저장된 실행: 기록 간격에는 사람의 승인을 기다린 시간이 섞이므로, 실행이 잰 값을 씁니다
        b["seconds"] = usage["seconds"]
    st.html(steps_html(events))
    st.html('<div class="gauges">'
            + gauge("LLM 호출", str(b["calls"]), f"{lim.max_llm_calls}회", b["calls"] / lim.max_llm_calls)
            + gauge("경과", f"{b['seconds']:.0f}", f"{lim.max_seconds:.0f}초", b["seconds"] / lim.max_seconds)
            + gauge("비용", f"${b['usd']:.2f}", f"${lim.max_usd:.2f}", b["usd"] / lim.max_usd)
            + f'<div class="g note"><b>도구 호출 {b["tools"]}회</b><br>계산·기준일·인용 일치는 코드가 강제</div></div>')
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

# ── 상단 바: 이름 · 실행 선택 · 새 검토 · 공시 스냅샷 ─────────────────────────
with st.container(key="topbar"):
    c_brand, c_run, c_new, c_meta = st.columns([3.2, 4.4, 1.3, 3.1], vertical_alignment="center")
    c_brand.html('<div class="brand"><i></i><b>REDLINE</b><span>투자 메모를 반박하는<br>레드팀 AI Agent</span></div>')
    options = [None] + [r["run_id"] for r in runs]
    labels = {None: "＋ 새 검토"} | {r["run_id"]: f"{r['ticker']} · {r['as_of']} · {STATUS_KO.get(r['status'], r['status'])} · {kst(r['started_at'], '%m-%d %H:%M')}" for r in runs}
    if ss.run_id not in options:
        options.insert(1, ss.run_id)
        labels[ss.run_id] = f"{ss.run_id} (진행 중)"
    picked = c_run.selectbox("실행 선택", options, index=options.index(ss.run_id), format_func=lambda x: labels[x], label_visibility="collapsed")
    if picked != ss.run_id:
        ss.run_id, ss.page = picked, (PAGES[1] if picked else PAGES[0])
        st.rerun()
    if c_new.button("새 검토", icon=":material/add:", disabled=ss.run_id is None, use_container_width=True):
        ss.run_id, ss.page = None, PAGES[0]
        st.rerun()
    if snap:
        c_meta.html(f'<div class="meta"><b>공시 스냅샷</b><span class="pill">재현 가능</span><br>'
                    f'<span class="m">SEC EDGAR · 수집 {esc(snap["meta"].get("snapshot_at", "-")[:10])} · 공시 {snap["n_filings"]:,}건</span></div>')

shell = st.container(key="shell")

if snap is None:
    with shell:
        if os.environ.get("REDLINE_SNAPSHOT_URL", "").strip():
            st.error("공시 스냅샷을 받아 오지 못했습니다. 잠시 뒤 새로 고침해 주세요.")
        else:
            st.error("공시 스냅샷이 없습니다. 먼저 `python -m redline.sec.ingest` 와 `python -m redline.index.build` 를 실행하세요.")
    st.stop()

state = graph.load_run(ss.run_id) if ss.run_id else None
job = jobs.get(ss.job_id)
running = bool(job and not job.done and job.job_id == ss.run_id)

with shell:
    if state is not None and state.get("claims"):
        st.html(run_header_html(state, next((r["started_at"] for r in runs if r["run_id"] == ss.run_id), None)))
    # 화면 탭은 실행을 골랐을 때만 보입니다. 새 검토에는 첫 화면뿐입니다.
    page = (st.segmented_control("화면", PAGES, key="page", label_visibility="collapsed") or PAGES[0]) if ss.run_id is not None else PAGES[0]


# ── 화면 1: 메모 · 실행 ──────────────────────────────────────────────────────
def page_run():
    if running or (job and job.job_id == ss.run_id and job.done and (job.error or state is None)):
        st.html(sec("Agent 실행 중" if running else "실행 종료",
                    sub="여섯 단계가 순서대로 진행됩니다. 끝나면 판정 보드로 넘어갑니다." if running else ""))
        live_panel()
        return
    if state is not None:
        st.html(sec("진행 기록", sub="저장된 실행의 진행 기록입니다 (재현 모드: 모델을 다시 호출하지 않습니다)."))
        progress_block(load_events(ss.run_id), live=False, usage=state.get("usage"))
        return

    st.html('<div class="hero"><div class="k">새 검토</div>'
            '<div class="h1">투자 메모를 올리고 기준일을 정하면, Agent가 주장마다 공시 근거를 찾아 판정합니다</div></div>')
    st.html(steps_html([], preview=True))
    saved = [r for r in runs if r["status"] in ("done", "awaiting_approval")]
    if saved:
        with st.container(key="saved"):
            c1, c2 = st.columns([6, 1.5], vertical_alignment="center")
            c1.html(f"<div class='tx'><b>결과부터 보려면</b> 저장된 실행 <b>{esc(saved[0]['ticker'])} · 기준일 {esc(saved[0]['as_of'])}</b>을 여세요. "
                    "모델을 다시 호출하지 않고 판정 보드, 반박 리포트, 레드라인 감시까지 그대로 볼 수 있습니다.</div>")
            if c2.button("저장된 실행 열기", icon=":material/arrow_forward:", use_container_width=True):
                ss.run_id, ss.page = saved[0]["run_id"], PAGES[1]
                st.rerun()
    left, right = st.columns([3, 2], gap="medium")
    with left, st.container(border=True, key="box_memo"):
        st.html('<div class="boxh"><span>1</span>메모</div>')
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
        ss.memo_text = st.text_area("메모 본문", ss.memo_text, height=330, placeholder="메모를 올리거나 여기에 붙여 넣으세요.")
    with right, st.container(border=True, key="box_setup"):
        st.html('<div class="boxh"><span>2</span>대상과 기준일</div>')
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
        st.markdown("<span class='small'>기준일 시점의 최근 정기 공시: <span class='m'>" + (", ".join(f"{r['filing_key']} ({r['filed_date']})" for r in rf) or "없음")
                    + "</span></span>", unsafe_allow_html=True)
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
        st.info("위에서 실행을 고르거나 새 검토를 시작하세요." if not running else "실행이 끝나면 여기에 결과가 나타납니다.")
        return False
    return True


def page_board():
    if not need_state():
        return
    claims, verdicts = state["claims"], state.get("verdicts", {})
    ev = report.evidence_index(state)
    order = sorted(claims, key=lambda c: (report.ORDER.index(verdicts.get(c["id"], {}).get("verdict", "검증 불가")), int(c["id"][1:])))
    ids = [c["id"] for c in order]
    by_id = {c["id"]: c for c in claims}

    def claim_label(i: str) -> str:
        v = verdicts.get(i, {}).get("verdict")
        text = by_id[i]["text"]
        return f":{VERDICT_BADGE.get(v, 'gray')}-badge[{v or '-'}] **{i}** {md_plain(text if len(text) <= 62 else text[:60] + '…')}"

    left, right = st.columns([5, 6], gap="medium")
    with right:
        pick = st.pills("판정", report.ORDER, selection_mode="multi", default=None, label_visibility="collapsed")
        shown = [i for i in ids if not pick or verdicts.get(i, {}).get("verdict") in pick] or ids
        if ss.get("sel_claim") not in shown:
            ss.sel_claim = shown[0]
        with st.container(height=310):
            sel = st.radio("주장", shown, label_visibility="collapsed", key="sel_claim", format_func=claim_label)
    with left:
        st.html(sec("판정 보드", no="결과물 1", sub="주장을 고르면 근거 원문의 위치, 수식, 반론을 봅니다."))
        st.html(memo_html(state["memo"]["text"], claims, verdicts, sel))
    with right:
        c, v = by_id[sel], verdicts.get(sel, {})
        err = f"<span class='chip line'>{esc(v['error_type'])}</span>" if v.get("error_type") not in (None, "없음") else ""
        rounds = f"<span class='chip line'>재탐색 {v['round']}회</span>" if v.get("round") else ""
        body = [f"<div class='card'><div class='ct'>{chip(v.get('verdict', '-'))}<span class='chip cid'>{esc(sel)}</span>"
                f"<span class='ty'>{esc(c['type'])}</span>{err}{rounds}</div><div class='claim'>{esc(c['text'])}</div>",
                f"<div class='dt'>판정 이유</div><div class='tx'>{esc(v.get('reason', ''))}</div>"]
        if v.get("strongest_counter"):
            body.append(f"<div class='dt'>가장 강한 반론</div><div class='tx'>{esc(v['strongest_counter'])}</div>")
        cited = [ev[i] for i in v.get("cited", []) if i in ev]
        if cited:
            body.append("<div class='dt'>근거 (원문 일치·기준일·계산을 코드가 확인한 것만)</div>" + "".join(evidence_html(e) for e in cited))
        if v.get("discarded"):
            body.append("<div class='dt'>판정 폐기</div><div class='tx'>인용한 근거가 검사를 통과하지 못해 '검증 불가'로 처리했습니다.</div>")
        st.html("".join(body) + "</div>")
        with st.expander("두 담당이 따로 제출한 내용 (서로의 결과는 보지 못함)"):
            for side, name in (("verifier", "Verifier · 사실 검증"), ("challenger", "Challenger · 반증 탐색")):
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
    a, b = st.columns([6, 5], gap="medium")
    with a:
        st.html(sec("반박 리포트", no="결과물 2"))
        if pm.get("thesis"):
            st.html(f"<div class='thesis'><div class='dt'>메모의 투자 논리</div><div class='tx'>{esc(pm['thesis'])}</div></div>")
        for i, t in enumerate(pm.get("top_counters") or [], 1):
            st.html(f"<div class='card'><div class='ct'><span class='num'>반론 {i:02d}</span>{esc(t['title'])} {cids(t.get('linked_claims'))}</div>"
                    f"<div class='tx'>{esc(t['argument'])}</div>" + "".join(evidence_html(ev[x]) for x in t["cited"] if x in ev) + "</div>")
        oms = [o for o in state.get("omissions") or [] if (state.get("omission_verdicts") or {}).get(o["id"], {}).get("material")]
        if oms:
            st.html(sec("메모가 다루지 않은 리스크"))
            for o in oms:
                st.html(f"<div class='card'><div class='ct'>{esc(o['title'])}</div><div class='tx'>{esc(o['detail'])}</div>"
                        + "".join(evidence_html(e) for e in o["evidence"][:3]) + "</div>")
        st.download_button("결과 문서 내려받기 (Markdown)", report.to_markdown(state), file_name=f"REDLINE_{state['run_id']}.md", icon=":material/download:")
    with b:
        st.html(sec("실패 시나리오", sub="3년 뒤 이 투자가 실패했다면"))
        for s_ in pm.get("failure_scenarios") or []:
            sig = "".join(f"<li>{esc(x)}</li>" for x in s_["early_signals"])
            st.html(f"<div class='card'><div class='ct'>{esc(s_['title'])}</div><div class='tx'>{esc(s_['story'])}</div>"
                    f"<div class='dt'>조기 경보</div><ul>{sig}</ul></div>")
        st.html(sec("심의 질문지", no="결과물 3"))
        qs = "".join(f"<div class='qa'><span class='n'>{i:02d}</span><div><b>{esc(q['question'])}</b> {cids(q.get('linked_claims'))}"
                     f"<small>{esc(q['why'])}</small></div></div>" for i, q in enumerate(pm.get("ic_questions") or [], 1))
        if qs:
            st.html(f"<div class='card'>{qs}</div>")


# ── 화면 4: 레드라인 · 승인 ──────────────────────────────────────────────────
def page_approval():
    if not need_state():
        return
    pm = state.get("premortem") or {}
    lines = pm.get("redlines") or []
    led = state.get("ledger") or {}
    status = state.get("status")
    st.html(sec("레드라인", no="결과물 4", sub="투자 논리가 깨졌다고 볼 측정 가능한 조건. Agent는 제안만 하고, 확정은 사람이 합니다."))
    if led.get("version_id"):
        st.html(f"<div class='banner ok'><b>승인 완료</b><span>원장 버전 <span class='m'>{esc(led['version_id'])}</span></span>"
                f"<span>{kst(led['approved_at'], '%Y-%m-%d %H:%M')} (KST)</span><span>레드라인 {len(led['redline_ids'])}건 감시 중</span></div>")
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
            cols = st.columns([0.45, 6.4, 2.2], vertical_alignment="center")
            keep = cols[0].checkbox("채택", value=True, key=f"keep_{r['id']}", disabled=not editable, label_visibility="collapsed")
            kind = "<span class='kd2'>코드 재계산</span>" if spec["kind"] == "metric" else "<span class='kd2 q'>새 공시 본문 확인</span>"
            now = f"<span class='now'>현재 <b>{esc(cur['display'])}</b> ({esc(cur['period'])})</span>" if cur.get("evaluable") else ""
            cond = redlines.condition_text(spec)
            cols[1].html(f"<div class='rl'><div class='ct'>{esc(r['title'])} {cids(r.get('linked_claims'))}</div>"
                         f"<div class='cond'>{kind}<span class='{'m' if len(cond) <= 30 else 'w'}'>{esc(cond)}</span>{now}</div>"
                         f"<div class='why'>{esc(r['rationale'])}</div>"
                         + (f"<div class='warn'>주의: {esc(r['note'])}</div>" if r.get("note") else "") + "</div>")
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
        cc = st.columns([3, 2, 2], vertical_alignment="bottom")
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
    st.html(sec("레드라인 감시", no="Agent 6", sub=f"원장 버전 {vid} · 승인 당시 기준일 {state['as_of']}"))
    mj = jobs.get(ss.mon_job)
    if mj and not mj.done:
        st.markdown("**새 공시로 재점검 중**")
        monitor_live()
        return
    con = store.corpus()
    nxt = monitor.next_filing_dates(con, state["ticker"], state["as_of"])
    con.close()
    c1, c2 = st.columns([4, 2], vertical_alignment="bottom")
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
            st.html(f"<div class='mon-h'><b>{esc(rep['base_as_of'])} → {esc(rep['as_of'])}</b><span>새 공시</span>"
                    + cids(f["filing_key"] for f in rep["new_filings"])
                    + f"<span class='use'>LLM {rep['usage']['calls']}회 · ${rep['usage']['usd']:.2f}</span></div>"
                    + (f"<div class='banner bad'><b>레드라인 {len(rep['results'])}건 중 {hit}건 도달</b></div>" if hit
                       else "<div class='banner ok'><b>도달한 레드라인이 없습니다.</b></div>"))
            for r in rep["results"]:
                mark = "<span class='chip no'>도달</span>" if r["breached"] else "<span class='chip ok'>이상 없음</span>"
                body = f"<div class='card'><div class='ct'>{mark}{esc(r['title'])}</div><div class='tx'>{esc(r.get('explanation', ''))}</div>"
                if r.get("quote"):
                    body += quote_html(r["quote"], r.get("source", ""), r.get("location", ""), r.get("url"))
                st.html(body + "</div>")
            if rep["rechecks"]:
                st.html(sec("연결된 주장 재검증", sub="새 기준일의 공시로 다시 검증·판정"))
                for x in rep["rechecks"]:
                    st.html(f"<div class='card'><div class='ct'><span class='chip cid'>{esc(x['claim_id'])}</span>{chip(x['before'])}"
                            f"<span class='ty'>→</span>{chip(x['after'])}</div>"
                            f"<div class='small'>{esc(x['claim_text'])}</div><div class='tx' style='margin-top:6px'>{esc(x['reason'])}</div>"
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
    st.html(sec("실행 기록", sub="모든 모델 호출과 도구 호출이 남습니다"))
    if u.get("by_role"):
        total = sum(v["usd"] for v in u["by_role"].values()) or 1.0
        rows = "".join(
            f"<tr><td><span class='rn'>{AGENT_NO.get(k, '')}</span>{esc(AGENT_KO.get(k, k))}" + (f"<small>{ROLE_NOTE[k]}</small>" if k in ROLE_NOTE else "") + "</td>"
            f"<td>{v['calls']}</td><td>{v['in'] + v['cache_read'] + v['cache_write']:,}</td><td>{v['cache_read']:,}</td><td>{v['out']:,}</td>"
            f"<td><span class='bar'><i style='width:{v['usd'] / total * 100:.0f}%'></i></span>${v['usd']:.3f}</td></tr>"
            for k, v in u["by_role"].items())
        vs = list(u["by_role"].values())
        foot = (f"<tr><td>합계</td><td>{sum(v['calls'] for v in vs)}</td><td>{sum(v['in'] + v['cache_read'] + v['cache_write'] for v in vs):,}</td>"
                f"<td>{sum(v['cache_read'] for v in vs):,}</td><td>{sum(v['out'] for v in vs):,}</td><td>${sum(v['usd'] for v in vs):.3f}</td></tr>")
        st.html("<table class='tbl'><thead><tr><th>담당</th><th>호출</th><th>입력 토큰</th><th>캐시 읽기</th><th>출력 토큰</th><th>비용</th></tr></thead>"
                f"<tbody>{rows}</tbody><tfoot>{foot}</tfoot></table>")
    table = []
    for e in events:
        k = e.get("type")
        who = AGENT_KO.get(e.get("agent", ""), e.get("agent", ""))
        ms = f"{e['ms']:,}" if isinstance(e.get("ms"), (int, float)) else ""
        if k == "tool":
            table.append({"시각": kst(e["ts"]), "담당": who, "종류": "도구", "이름": e["name"],
                          "내용": e.get("summary", ""), "인수": json.dumps(e.get("args", {}), ensure_ascii=False)[:300], "ms": ms})
        elif k == "llm":
            table.append({"시각": kst(e["ts"]), "담당": who, "종류": "모델", "이름": e.get("model", ""),
                          "내용": (f"{e.get('label', '')} · 입력 {e.get('in', 0) + e.get('cache_read', 0) + e.get('cache_write', 0):,} · 출력 {e.get('out', 0):,} · ${e.get('usd', 0):.3f}"
                                   if e.get("ok") else f"오류: {e.get('error', '')[:120]}"), "인수": "", "ms": ms})
        elif k in ("stage", "note"):
            table.append({"시각": kst(e["ts"]), "담당": who, "종류": "단계", "이름": e.get("status", ""),
                          "내용": e.get("text", ""), "인수": "", "ms": ""})
    st.dataframe(table, hide_index=True, width="stretch", height=520)
    if state and state.get("notes"):
        st.markdown("**처리 메모**\n" + "\n".join(f"- {n}" for n in state["notes"]))


with shell:
    {PAGES[0]: page_run, PAGES[1]: page_board, PAGES[2]: page_report, PAGES[3]: page_approval, PAGES[4]: page_monitor,
     PAGES[5]: page_log}[page]()
    st.html(f'<div class="foot"><div><b>매수·매도 의견을 내지 않습니다.</b> 메모의 주장이 공개 공시로 뒷받침되는지 점검하고, 최종 판단은 사람이 합니다.</div>'
            f'<div class="r"><b>공시 스냅샷</b> 대상 {len(snap["targets"])}개사 + peer {snap["n_companies"] - len(snap["targets"])}개사 · '
            f'공시 {snap["n_filings"]:,}건 · 문단 {snap["n_chunks"]:,}개 · 재무수치 {snap["n_facts"]:,}건<br>'
            f'접수일 {esc(snap["min_filed"])} ~ {esc(snap["max_filed"])} · 수집 {esc(snap["meta"].get("snapshot_at", "-")[:10])} · SEC EDGAR (공개 자료)</div></div>')
