"""SEC EDGAR 공식 API 클라이언트.

- 초당 요청 수 제한 (기본 2회/초, SEC 정책 상한 10회/초보다 낮게)
- User-Agent 명시 (SEC 공정 접근 정책)
- 지수 백오프 재시도 2회
- 응답을 gzip 으로 디스크에 보관해 재현 가능하게 함 (수집 시각·SHA-256 기록)
"""
from __future__ import annotations

import gzip
import hashlib
import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .. import config

DATA = "https://data.sec.gov"
WWW = "https://www.sec.gov"


class SecError(RuntimeError):
    pass


@dataclass
class Fetched:
    url: str
    content: bytes
    sha256: str
    fetched_at: str  # ISO-8601 UTC
    from_cache: bool

    def json(self):
        return json.loads(self.content)

    def text(self, encoding: str = "utf-8") -> str:
        return self.content.decode(encoding, errors="replace")


class SecClient:
    def __init__(self, cache_dir: Path | None = None, max_rps: float = config.SEC_MAX_RPS,
                 user_agent: str | None = None, offline: bool = False):
        self.cache_dir = Path(cache_dir or config.RAW_DIR)
        self.min_interval = 1.0 / max_rps
        self.user_agent = user_agent or config.sec_user_agent()
        self.offline = offline
        self._lock = threading.Lock()
        self._last = 0.0
        self._http = httpx.Client(
            headers={"User-Agent": self.user_agent, "Accept-Encoding": "gzip, deflate"},
            timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=True,
        )
        self.n_requests = 0

    # ── 캐시 ──────────────────────────────────────────────────────────────
    def _cache_path(self, url: str) -> Path:
        u = urlparse(url)
        tail = u.path.strip("/").replace("/", "__")
        if u.query:
            tail += "__" + hashlib.sha1(u.query.encode()).hexdigest()[:10]
        return self.cache_dir / u.netloc / (tail + ".gz")

    def _read_cache(self, url: str) -> Fetched | None:
        p = self._cache_path(url)
        if not p.exists():
            return None
        content = gzip.decompress(p.read_bytes())
        meta_p = p.with_suffix(".meta.json")
        meta = json.loads(meta_p.read_text()) if meta_p.exists() else {}
        return Fetched(url, content, meta.get("sha256") or hashlib.sha256(content).hexdigest(),
                       meta.get("fetched_at", ""), True)

    def _write_cache(self, url: str, content: bytes) -> Fetched:
        p = self._cache_path(url)
        p.parent.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(content).hexdigest()
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        p.write_bytes(gzip.compress(content, compresslevel=6))
        p.with_suffix(".meta.json").write_text(json.dumps({"url": url, "sha256": sha, "fetched_at": at}))
        return Fetched(url, content, sha, at, False)

    # ── 요청 ──────────────────────────────────────────────────────────────
    def get(self, url: str, refresh: bool = False, retries: int = 2) -> Fetched:
        if not refresh:
            hit = self._read_cache(url)
            if hit is not None:
                return hit
        if self.offline:
            raise SecError(f"offline 모드인데 캐시에 없습니다: {url}")
        delay = 1.5
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            with self._lock:
                wait = self.min_interval - (time.monotonic() - self._last)
                if wait > 0:
                    time.sleep(wait)
                self._last = time.monotonic()
            try:
                self.n_requests += 1
                r = self._http.get(url)
                if r.status_code == 200:
                    return self._write_cache(url, r.content)
                if r.status_code == 404:
                    raise SecError(f"404 Not Found: {url}")
                if r.status_code == 403:
                    raise SecError(
                        f"403 Forbidden: {url} — SEC는 연락처가 포함된 User-Agent를 요구합니다. "
                        "환경변수 SEC_USER_AGENT 를 '이름 이메일' 형식으로 설정하세요.")
                last_err = SecError(f"HTTP {r.status_code}: {url}")
            except httpx.HTTPError as e:  # 네트워크 오류는 재시도
                last_err = e
            if attempt < retries:
                time.sleep(delay)
                delay *= 2
        raise SecError(f"요청 실패 ({retries + 1}회 시도): {url}: {last_err}")

    # ── 엔드포인트 ────────────────────────────────────────────────────────
    def tickers(self) -> dict[str, dict]:
        """ticker → {cik, title}"""
        raw = self.get(f"{WWW}/files/company_tickers.json").json()
        return {v["ticker"].upper(): {"cik": int(v["cik_str"]), "title": v["title"]} for v in raw.values()}

    def submissions(self, cik: int, refresh: bool = False) -> dict:
        return self.get(f"{DATA}/submissions/CIK{cik:010d}.json", refresh=refresh).json()

    def submissions_file(self, name: str) -> dict:
        return self.get(f"{DATA}/submissions/{name}").json()

    def company_facts(self, cik: int, refresh: bool = False) -> Fetched:
        return self.get(f"{DATA}/api/xbrl/companyfacts/CIK{cik:010d}.json", refresh=refresh)

    def frames(self, taxonomy: str, concept: str, unit: str, period: str) -> dict:
        return self.get(f"{DATA}/api/xbrl/frames/{taxonomy}/{concept}/{unit}/{period}.json").json()

    @staticmethod
    def archive_url(cik: int, accession: str, name: str) -> str:
        return f"{WWW}/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{name}"

    def filing_index(self, cik: int, accession: str) -> dict:
        return self.get(self.archive_url(cik, accession, "index.json")).json()

    def document(self, cik: int, accession: str, name: str) -> Fetched:
        return self.get(self.archive_url(cik, accession, name))

    def close(self):
        self._http.close()
