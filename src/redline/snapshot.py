"""공시 스냅샷을 묶고(pack), 서버에서 받아 옵니다(fetch).

원문이 담긴 스냅샷은 저장소에 올리지 않습니다. 데모 서버는 비공개 위치에 둔 묶음을 받아 쓰거나,
`python -m redline.sec.ingest` 로 SEC 에서 직접 다시 만듭니다.

  python -m redline.snapshot pack                 # dist/redline_snapshot.db.gz 와 SHA-256
  python -m redline.snapshot fetch                # REDLINE_SNAPSHOT_URL 에서 받아 data/redline.db 로 (이미 있으면 그대로 둠)
  python -m redline.snapshot model                # 임베딩 모델을 미리 받아 둠 (서버 이미지 빌드용)

fetch 가 읽는 환경변수: REDLINE_SNAPSHOT_URL, REDLINE_SNAPSHOT_TOKEN (있으면 Authorization: Bearer), REDLINE_SNAPSHOT_SHA256 (있으면 대조)
"""
from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import sqlite3
import sys
from pathlib import Path

from . import config

DIST = config.ROOT / "dist"
NAME = "redline_snapshot.db.gz"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def pack() -> Path:
    DIST.mkdir(exist_ok=True)
    tmp = DIST / "redline_snapshot.db"
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(config.CORPUS_DB)
    con.execute("VACUUM INTO ?", (str(tmp),))     # WAL 을 합친 깨끗한 사본
    con.close()
    out = DIST / NAME
    with open(tmp, "rb") as src, gzip.open(out, "wb", compresslevel=6) as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    tmp.unlink()
    print(f"{out} · {out.stat().st_size / 1e6:.1f} MB\nSHA-256 {_sha256(out)}")
    return out


def fetch() -> bool:
    """스냅샷이 준비되면 True."""
    if config.CORPUS_DB.exists():
        return True
    url = os.environ.get("REDLINE_SNAPSHOT_URL", "").strip()
    if not url:
        print("스냅샷이 없습니다. REDLINE_SNAPSHOT_URL 을 설정하거나 python -m redline.sec.ingest 로 수집하세요.")
        return False
    import httpx
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    gz = config.DATA_DIR / NAME
    token = os.environ.get("REDLINE_SNAPSHOT_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=120) as r:
        r.raise_for_status()
        with open(gz, "wb") as f:
            for block in r.iter_bytes(1 << 20):
                f.write(block)
    want = os.environ.get("REDLINE_SNAPSHOT_SHA256", "").strip().lower()
    if want and _sha256(gz) != want:
        gz.unlink()
        raise SystemExit("받은 스냅샷의 SHA-256 이 맞지 않습니다.")
    part = config.CORPUS_DB.with_suffix(".part")
    with gzip.open(gz, "rb") as src, open(part, "wb") as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    part.replace(config.CORPUS_DB)
    gz.unlink()
    print(f"스냅샷 준비: {config.CORPUS_DB} · {config.CORPUS_DB.stat().st_size / 1e6:.1f} MB")
    return True


def model():
    from .index.embed import Embedder
    Embedder()
    print(f"임베딩 모델 준비: {config.MODEL_DIR}")


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    args = argv if argv is not None else sys.argv[1:]
    cmd = {"pack": pack, "fetch": fetch, "model": model}.get(args[0] if args else "")
    if cmd is None:
        print(__doc__)
        return
    cmd()


if __name__ == "__main__":
    main()
