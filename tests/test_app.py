"""화면 스모크 테스트: 창을 띄우지 않고 각 화면이 예외 없이 그려지는지 확인합니다 (스냅샷과 저장된 실행이 있을 때만)."""
from pathlib import Path

import pytest

from redline import config, store

APP = str(Path(__file__).resolve().parents[1] / "app.py")

pytestmark = pytest.mark.skipif(not config.CORPUS_DB.exists(), reason="공시 스냅샷 없음")


def _latest_run(status):
    if not config.LEDGER_DB.exists():
        return None
    con = store.ledger()
    row = con.execute("SELECT run_id FROM runs WHERE status=? ORDER BY started_at DESC LIMIT 1", (status,)).fetchone()
    con.close()
    return row[0] if row else None


def test_start_page_renders():
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception, at.exception
    assert any("검토 시작" in b.label for b in at.button)


@pytest.mark.parametrize("page", ["메모 · 실행", "판정 보드", "반박 리포트 · 질문지", "레드라인 · 승인", "감시", "실행 기록"])
def test_pages_render_for_saved_run(page):
    run_id = _latest_run("done") or _latest_run("awaiting_approval")
    if run_id is None:
        pytest.skip("저장된 실행 없음")
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(APP, default_timeout=60)
    at.session_state["run_id"] = run_id
    at.session_state["page"] = page
    at.run()
    assert not at.exception, at.exception


def test_access_code_gates_new_runs(monkeypatch):
    """공개 데모 보호: 실행 코드가 맞아야 '검토 시작'이 열립니다."""
    from streamlit.testing.v1 import AppTest
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("REDLINE_ACCESS_CODE", "open-sesame\n")  # 비밀값을 붙여 넣을 때 줄바꿈이 따라온 경우
    at = AppTest.from_file(APP, default_timeout=60)
    at.session_state["memo_text"] = "메모"
    at.run()
    start = lambda: next(b for b in at.button if "검토 시작" in b.label)  # noqa: E731
    assert start().disabled
    at.text_input(key="code_run").set_value("wrong").run()
    assert start().disabled and at.error
    at.text_input(key="code_run").set_value(" open-sesame ").run()  # 입력에 공백이 따라와도 통과
    assert not start().disabled and not at.exception


def test_target_mismatch_warning():
    """메모 본문에 나오는 기업과 고른 대상 기업이 다르면 경고하고, 같으면 조용합니다."""
    from streamlit.testing.v1 import AppTest
    memo = (Path(APP).parent / "eval" / "memos" / "dev" / "MSFT_2025-08-15.md").read_text(encoding="utf-8")
    for ticker, warned in (("AMAT", True), ("MSFT", False)):
        at = AppTest.from_file(APP, default_timeout=60)
        at.session_state["memo_text"] = memo
        at.session_state["ticker"] = ticker
        at.run()
        assert not at.exception, at.exception
        assert any("MSFT" in w.value for w in at.warning) == warned


def test_memo_prefill_helpers():
    """올린 메모에서 대상 기업과 기준일을 읽는 규칙 (화면 스크립트 안의 순수 함수만 떼어 확인)."""
    import ast
    from datetime import date
    import re
    tree = ast.parse(Path(APP).read_text(encoding="utf-8"))
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("guess_target", "guess_as_of")]
    ns = {"re": re, "date": date}
    exec(compile(ast.Module(body=fns, type_ignores=[]), APP, "exec"), ns)  # noqa: S102
    tickers = ["AMAT", "BA", "LLY", "MSFT", "NVDA", "TSLA"]
    lo, hi = date(2023, 6, 1), date(2026, 11, 23)
    assert ns["guess_target"]("# Microsoft(MSFT) 메모\nNVDA 대비 MSFT 의 성장", tickers) == "MSFT"
    assert ns["guess_target"]("# 보잉(BA) 메모", tickers) == "BA"
    assert ns["guess_target"]("EBITDA 와 BASE 만 나오는 글", tickers) is None
    assert ns["guess_as_of"]("작성 기준일: 2025년 8월 15일 · 해외주식운용", lo, hi) == date(2025, 8, 15)
    assert ns["guess_as_of"]("기준일 2026-02-28", lo, hi) == date(2026, 2, 28)
    assert ns["guess_as_of"]("기준일: 2031년 1월 1일", lo, hi) is None
    assert ns["guess_as_of"]("기준일: 2025년 2월 31일", lo, hi) is None
    assert ns["guess_as_of"]("날짜 없는 메모", lo, hi) is None
