"""채점 규칙: 키 항목과 결과 주장의 대응, 탐지·오탐 판정."""
from redline import memo as memo_mod
from redline.eval import keys, score

TEXT = "FY2025 영업이익은 240억 달러, 영업이익률은 62%로 반도체 peer 가운데 가장 높다. 재고는 77억 달러 수준이다."


def _flag(i, text, quote, verdict):
    return {"id": f"C{i}", "text": text, "span": list(memo_mod.find_span(TEXT, quote)), "verdict": verdict, "error_type": "없음"}


def test_claims_sharing_one_sentence_are_matched_by_content():
    sentence = TEXT.split(". ")[0]
    flags = [_flag(1, "NVIDIA의 FY2025 영업이익은 240억 달러이다.", sentence, "반박"),
             _flag(2, "NVIDIA의 FY2025 영업이익률은 62%이다.", sentence, "확인"),
             _flag(3, "NVIDIA의 영업이익률은 반도체 peer 가운데 가장 높다.", sentence, "확인")]
    assert score.judge_item(TEXT, {"match": "영업이익은 240억 달러"}, flags)["claims"] == ["C1"]
    assert score.judge_item(TEXT, {"match": "영업이익률은 62%"}, flags) == {"claims": ["C2"], "verdict": "확인", "error_type": "없음"}
    assert score.judge_item(TEXT, {"match": "peer 가운데 가장 높다"}, flags)["claims"] == ["C3"]
    # 대응하는 주장이 아예 없으면 옆 주장의 판정을 빌려 오지 않음
    assert score.judge_item(TEXT, {"match": "영업이익률은 62%"}, flags[:1])["verdict"] is None
    assert score.judge_item(TEXT, {"match": "재고는 77억 달러"}, flags)["claims"] == []


def test_tight_quotes_and_split_claims():
    flags = [_flag(1, "NVIDIA의 재고자산은 약 77억 달러이다.", "재고는 77억 달러", "반박"),
             _flag(2, "영업이익률 62%", "영업이익률은 62%", "약함")]
    assert score.judge_item(TEXT, {"match": "재고는 77억 달러 수준"}, flags)["verdict"] == "반박"
    assert score.judge_item(TEXT, {"match": "영업이익률은 62%"}, flags)["verdict"] == "약함"


def test_detection_rule_by_error_type():
    assert all(score.detected(t, "반박") for t in keys.TYPES)
    assert not any(score.detected(t, "약함") for t in keys.HARD)
    assert all(score.detected(t, "약함") for t in keys.SOFT)
    assert not any(score.detected(t, v) for t in keys.TYPES for v in ("확인", "검증 불가", None))


def test_key_tolerances():
    assert keys.equals(130.5e9, 130.497e9, "USD") and not keys.equals(24.0e9, 81.453e9, "USD")
    assert keys.equals(62, 62.42, "percent") and not keys.equals(62, 63.0, "percent")
    assert keys.differs(7.7e9, 10.08e9, "USD") and not keys.differs(8.5e9, 8.463e9, "USD")
    assert keys.period_type("FY2025 말") == "instant" and keys.period_type("FY2026 6M 누적") == "YTD"
    assert keys.period_type("FY2025 Q4") == "Q" and keys.period_type("FY2025") == "FY"


def test_interpretive_errors_are_matched_by_sentence():
    """체리피킹은 수치가 아니라 그 문장의 결론이 틀린 것이라, 같은 문장의 결론 주장이 받은 판정을 봅니다."""
    text = "3분기 영업현금흐름은 88억 달러에 달해, 분기마다 90억 달러 가까운 현금을 벌어들인다. 재고는 77억 달러 수준이다."
    span = lambda q: list(memo_mod.find_span(text, q))
    flags = [{"id": "C1", "text": "3분기 영업현금흐름은 88억 달러였다.", "span": span("3분기 영업현금흐름은 88억 달러"), "verdict": "확인", "error_type": "없음"},
             {"id": "C2", "text": "분기마다 90억 달러 가까운 현금을 번다.", "span": span("분기마다 90억 달러 가까운 현금을 벌어들인다"), "verdict": "반박", "error_type": "체리피킹"},
             {"id": "C3", "text": "재고는 77억 달러이다.", "span": span("재고는 77억 달러"), "verdict": "반박", "error_type": "낡은 정보"}]
    soft = score.judge_item(text, {"match": "3분기 영업현금흐름은 88억 달러", "type": "체리피킹"}, flags)
    assert soft == {"claims": ["C1", "C2"], "verdict": "반박", "error_type": "체리피킹"}
    # 사실 오류와 정상 주장은 구절 단위 그대로: 옆 주장의 판정을 빌려 오지 않음
    assert score.judge_item(text, {"match": "3분기 영업현금흐름은 88억 달러", "type": "기간 혼동"}, flags)["claims"] == ["C1"]
    assert score.judge_item(text, {"match": "3분기 영업현금흐름은 88억 달러"}, flags)["verdict"] == "확인"


def test_sentences_skip_headings_and_keep_decimals():
    memo = "# 제목\n\n## 1. 투자 포인트\n\n설비투자는 29.4억 달러다. 전년보다 32% 늘었다.\n규제 제약은 없다."
    assert [memo[s:e] for s, e in memo_mod.sentences(memo)] == ["설비투자는 29.4억 달러다.", "전년보다 32% 늘었다.", "규제 제약은 없다."]


def test_altered_quote_falls_back_to_the_closest_sentence():
    memo = "# 제목\n\nFY2025 매출은 895억 달러를 기록했다. 전년 대비 증가율은 44%였다.\n규제 제약은 더 이상 없다."
    assert memo_mod.locate(memo, "전년 대비 증가율은 44%") == (memo_mod.find_span(memo, "전년 대비 증가율은 44%"), True)
    span, exact = memo_mod.locate(memo, "FY2025 매출은 895억 달러 기록")          # 조사 하나가 빠진 인용
    assert not exact and memo[span[0]:span[1]] == "FY2025 매출은 895억 달러를 기록했다."
    assert memo_mod.locate(memo, "메모에 없는 전혀 다른 문장입니다") == (None, False)


def test_wilson_interval():
    lo, hi = score.wilson(44, 48)
    assert 0.80 < lo < 0.81 and 0.96 < hi < 0.97          # 44/48 = 91.7%, 구간 80.4%~96.7%
    assert score.wilson(0, 97)[0] == 0.0 and score.wilson(0, 97)[1] < 0.04 and score.wilson(0, 0) is None
