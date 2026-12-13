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
