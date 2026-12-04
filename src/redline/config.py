"""경로, 대상 기업, 모델, 한도 설정. 비밀값은 여기 두지 않고 환경변수/외부 파일에서만 읽습니다."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("REDLINE_DATA_DIR", ROOT / "data"))
RAW_DIR = DATA_DIR / "raw"
CORPUS_DB = DATA_DIR / "redline.db"      # 공시 스냅샷 (기업·공시·구획·재무수치)
LEDGER_DB = DATA_DIR / "ledger.db"       # 실행 기록·의사결정 원장
INDEX_DIR = DATA_DIR / "index"
MODEL_DIR = Path(os.environ.get("REDLINE_MODEL_DIR", ROOT / "models"))

# 수집 범위: 이 날짜 이후 접수된 공시 (최근 3개 회계연도 + 진행 연도)
INGEST_FILED_FROM = "2023-01-01"
FACTS_END_FROM = "2020-01-01"
FORMS = ("10-K", "10-Q", "8-K")

# ── 대상 기업: 미국 상장 비금융 6개사 ───────────────────────────────────────
# peers 는 후보 목록입니다. 수집 시 SIC 일치 여부와 10-K 본문 언급 여부를 근거로 함께 기록합니다.
TARGETS: dict[str, dict] = {
    "NVDA": {"peers": ["AMD", "AVGO", "QCOM", "INTC", "MU", "TXN", "MRVL"]},
    "AMAT": {"peers": ["LRCX", "KLAC", "TER", "ENTG", "ONTO"]},
    "TSLA": {"peers": ["GM", "F", "RIVN", "LCID"]},
    "MSFT": {"peers": ["ORCL", "GOOGL", "AMZN", "CRM", "ADBE", "IBM"]},
    "LLY": {"peers": ["PFE", "MRK", "ABBV", "JNJ", "BMY", "AMGN"]},
    "BA": {"peers": ["LMT", "RTX", "GD", "NOC", "GE"]},
}

# ── SEC 접근 ────────────────────────────────────────────────────────────────
SEC_MAX_RPS = 2.0  # 기획서 약속: 초당 2회 이하 (SEC 정책 상한은 10회)
SEC_UA_FILE = Path(os.environ.get("SEC_USER_AGENT_FILE", Path.home() / ".config" / "redline" / "sec_user_agent"))
SEC_UA_DEFAULT = "research-prototype/0.1"  # 연락처 없는 UA는 data.sec.gov 만 허용됩니다


def sec_user_agent() -> str:
    """SEC 공정 접근 정책이 요구하는 User-Agent. 환경변수 → 저장소 밖 파일 → 일반 이름 순."""
    ua = os.environ.get("SEC_USER_AGENT", "").strip()
    if ua:
        return ua
    if SEC_UA_FILE.exists():
        return SEC_UA_FILE.read_text(encoding="utf-8").strip()
    return SEC_UA_DEFAULT


# ── 모델 (기획서 ④) ─────────────────────────────────────────────────────────
@dataclass(frozen=True)
class ModelSpec:
    model: str
    effort: str
    usd_in: float      # $/1M input
    usd_out: float     # $/1M output
    usd_cache_read: float
    usd_cache_write: float


PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}


def _spec(env: str, default_model: str, effort: str) -> ModelSpec:
    model = os.environ.get(env, default_model)
    p = PRICES.get(model, PRICES["claude-opus-5-5"])
    return ModelSpec(model, os.environ.get(env + "_EFFORT", effort), *p)


def model_roles() -> dict[str, ModelSpec]:
    return {
        "extract": _spec("REDLINE_MODEL_EXTRACT", "claude-haiku-5-5", "low"),     # 주장 추출·분류
        "extract_check": _spec("REDLINE_MODEL_EXTRACT_CHECK", "claude-sonnet-5-5", "low"),   # 분해에서 빠진 문장 재확인
        "planner": _spec("REDLINE_MODEL_PLANNER", "claude-sonnet-5-5", "medium"),    # 검증 계획
        "verifier": _spec("REDLINE_MODEL_VERIFIER", "claude-sonnet-5-5", "medium"),  # 도구 호출 루프
        "challenger": _spec("REDLINE_MODEL_CHALLENGER", "claude-sonnet-5-5", "medium"),
        "judge": _spec("REDLINE_MODEL_JUDGE", "claude-opus-5-5", "high"),            # 검증 모델과 분리
        "premortem": _spec("REDLINE_MODEL_PREMORTEM", "claude-opus-5-5", "high"),
        "monitor": _spec("REDLINE_MODEL_MONITOR", "claude-sonnet-5-5", "medium"),    # 새 공시에서 레드라인 관련 문단 읽기
        "baseline": _spec("REDLINE_MODEL_BASELINE", "claude-opus-5-5", "high"),      # 평가 기준선 A0 (단일 프롬프트)
    }


# ── 메모 1건당 한도 (기획서 ③ 종료 조건 3) ─────────────────────────────────
@dataclass
class Limits:
    max_llm_calls: int = 60
    max_seconds: float = 600.0
    max_usd: float = 3.0
    max_research_rounds: int = 2   # 주장당 재탐색 횟수
    max_tool_turns: int = 6        # 도구 루프 1회의 최대 턴
    # 조사 단계가 판정·사전 부검 몫으로 남겨 두는 여유
    reserve_calls: int = 7
    reserve_seconds: float = 150.0
    reserve_usd: float = 0.7
    batch_size: int = 8            # 도구 루프 1회가 맡는 주장 수
    max_claims: int = 36           # 메모 1건에서 다루는 주장 수 상한 (중요도 순, 같은 중요도면 수치·비교 주장 먼저)


@dataclass
class Settings:
    limits: Limits = field(default_factory=Limits)
    as_of: str = ""


def anthropic_api_key() -> str | None:
    """ANTHROPIC_API_KEY → REDLINE_ANTHROPIC_KEY_FILE 순으로 읽습니다. 없으면 None (SDK 기본 인증에 맡김)."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key:
        return key
    f = os.environ.get("REDLINE_ANTHROPIC_KEY_FILE", "").strip()
    if f and Path(f).exists():
        return Path(f).read_text(encoding="utf-8").strip()
    return None
