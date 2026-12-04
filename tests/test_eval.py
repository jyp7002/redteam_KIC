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
