"""Hugging Face Spaces 에 데모를 올립니다 (Docker Space + 비공개 데이터셋의 스냅샷).

  hf auth login                                   # 한 번만. 쓰기 권한이 있는 토큰
  python -m redline.snapshot pack                 # dist/redline_snapshot.db.gz (이미 있으면 생략)
  python deploy/hf_space.py --dry-run             # 올라갈 파일 목록만 확인 (로그인 불필요)
  python deploy/hf_space.py                       # 비공개 데이터셋과 비공개 Space 를 만들고 파일을 올림
  python deploy/hf_space.py --public              # 제출 직전: Space 를 공개로 전환

올리는 것
  · 데이터셋 <계정>/redline-snapshot (항상 비공개): dist/redline_snapshot.db.gz. 공시 원문이 들어 있어 공개하지 않습니다.
  · Space <계정>/redline: git 에 커밋된 파일 가운데 Dockerfile 이 쓰는 것만 (코드 · 화면 · 개발용 예시 메모 · 재현용 실행 기록).
    git 이 추적하지 않는 파일은 올라가지 않습니다.
  · Space 변수: REDLINE_SNAPSHOT_URL, REDLINE_SNAPSHOT_SHA256, REDLINE_DAILY_USD_CAP

비밀값 (API 키, 데이터셋 읽기 토큰, 실행 코드)
  값을 명령줄에 적지 않도록 파일에서 읽습니다. 파일은 저장소 밖에 둡니다.
    python deploy/hf_space.py --secret ANTHROPIC_API_KEY=@<키 파일> --secret REDLINE_SNAPSHOT_TOKEN=@<토큰 파일> --secret REDLINE_ACCESS_CODE=@<코드 파일>
  또는 Space 의 Settings → Variables and secrets 에서 직접 넣습니다.
  · ANTHROPIC_API_KEY         없으면 재현 모드로만 동작합니다
  · REDLINE_SNAPSHOT_TOKEN    비공개 데이터셋을 읽을 수 있는 읽기 전용 토큰. 없으면 스냅샷을 받지 못합니다
  · REDLINE_ACCESS_CODE       새 실행을 시작할 때 묻는 코드
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "dist" / "redline_snapshot.db.gz"

# Dockerfile 의 COPY 대상과 같게 유지합니다 (README.md 는 설정 머리말을 붙여 따로 만듭니다)
SPACE_FILES = ("Dockerfile", ".dockerignore", "pyproject.toml", "constraints.txt", "NOTICE.md", "LICENSE", "app.py", "app.css", ".streamlit/config.toml")
SPACE_DIRS = ("src/", "eval/memos/dev/", "demo/", "static/")
SECRET_NAMES = ("ANTHROPIC_API_KEY", "REDLINE_SNAPSHOT_TOKEN", "REDLINE_ACCESS_CODE")

SPACE_HEADER = """---
title: REDLINE
emoji: 🟥
colorFrom: red
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
short_description: 투자 메모를 반박하는 레드팀 AI Agent
---

"""


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def tracked() -> list[str]:
    """Space 에 올릴 파일: git 이 추적하는 것만 (작업 폴더의 임시 파일 · 비밀값이 섞이지 않게)."""
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True).stdout.decode("utf-8")
    files = [f for f in out.split("\0") if f and (f in SPACE_FILES or f.startswith(SPACE_DIRS))]
    missing = [f for f in SPACE_FILES if f not in files]
    if missing:
        raise SystemExit(f"git 에 커밋되지 않은 파일이 있습니다: {', '.join(missing)}")
    return sorted(files)


def stage(files: list[str], dest: Path) -> None:
    for f in files:
        target = dest / f
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / f, target)
    (dest / "README.md").write_text(SPACE_HEADER + (ROOT / "README.md").read_text(encoding="utf-8"), encoding="utf-8", newline="\n")


def read_secrets(pairs: list[str]) -> dict[str, str]:
    out = {}
    for pair in pairs:
        name, sep, src = pair.partition("=@")
        if not sep or name not in SECRET_NAMES:
            raise SystemExit(f"--secret 은 이름=@파일 꼴이어야 합니다 ({' · '.join(SECRET_NAMES)}): {name}")
        value = Path(src).expanduser().read_text(encoding="utf-8-sig").strip()
        if not value:
            raise SystemExit(f"{name}: 파일이 비어 있습니다")
        out[name] = value
    return out


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user", help="Hugging Face 계정 또는 조직 이름 (기본: 로그인한 계정)")
    ap.add_argument("--space", default="redline")
    ap.add_argument("--dataset", default="redline-snapshot")
    ap.add_argument("--daily-cap", default="10", help="하루 API 비용 상한 (달러)")
    ap.add_argument("--public", action="store_true", help="Space 를 공개로 둡니다 (기본은 비공개). 데이터셋은 항상 비공개")
    ap.add_argument("--skip-snapshot", action="store_true", help="스냅샷 묶음은 다시 올리지 않습니다")
    ap.add_argument("--secret", action="append", default=[], metavar="이름=@파일", help="Space 비밀값을 파일에서 읽어 넣습니다")
    ap.add_argument("--dry-run", action="store_true", help="올라갈 파일 목록만 보여 주고 끝냅니다")
    a = ap.parse_args(argv)

    files = tracked()
    secrets = read_secrets(a.secret)
    dirty = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--", *SPACE_FILES, *SPACE_DIRS, "README.md"],
                           capture_output=True, check=True).stdout.decode("utf-8").strip()
    if dirty:
        print("주의: 커밋하지 않은 변경이 있습니다. 작업 폴더의 현재 내용이 올라갑니다.\n" + dirty)
    if not SNAPSHOT.exists():
        raise SystemExit(f"{SNAPSHOT} 이 없습니다. 먼저 python -m redline.snapshot pack 을 실행하세요.")
    digest = sha256(SNAPSHOT)
    if a.dry_run:
        print(f"Space 에 올릴 파일 {len(files) + 1}개 (README.md 포함):")
        print("\n".join(f"  {f}" for f in ["README.md", *files]))
        print(f"데이터셋에 올릴 파일: {SNAPSHOT.name} · {SNAPSHOT.stat().st_size / 1e6:.1f} MB · SHA-256 {digest}")
        print(f"비밀값: {', '.join(secrets) or '없음 (Space 설정에서 직접 넣기)'}")
        return

    from huggingface_hub import HfApi, hf_hub_url
    api = HfApi()
    user = a.user or api.whoami()["name"]
    space_id, data_id = f"{user}/{a.space}", f"{user}/{a.dataset}"
    print(f"Space {space_id} ({'공개' if a.public else '비공개'}) · 데이터셋 {data_id} (비공개)")

    api.create_repo(data_id, repo_type="dataset", private=True, exist_ok=True)
    if not a.skip_snapshot:
        api.upload_file(path_or_fileobj=str(SNAPSHOT), path_in_repo=SNAPSHOT.name, repo_id=data_id, repo_type="dataset",
                        commit_message="REDLINE 공시 스냅샷")
        print(f"스냅샷 올림: {SNAPSHOT.stat().st_size / 1e6:.1f} MB · SHA-256 {digest}")

    api.create_repo(space_id, repo_type="space", space_sdk="docker", private=not a.public, exist_ok=True)
    api.update_repo_settings(space_id, repo_type="space", private=not a.public)
    # 변수와 비밀값을 먼저 넣어, 파일을 올린 뒤의 첫 빌드부터 쓰이게 합니다
    for key, value in (("REDLINE_SNAPSHOT_URL", hf_hub_url(data_id, SNAPSHOT.name, repo_type="dataset")),
                       ("REDLINE_SNAPSHOT_SHA256", digest),
                       ("REDLINE_DAILY_USD_CAP", str(a.daily_cap))):
        api.add_space_variable(space_id, key, value)
    for key, value in secrets.items():
        api.add_space_secret(space_id, key, value)
    with tempfile.TemporaryDirectory() as tmp:
        stage(files, Path(tmp))
        api.upload_folder(repo_id=space_id, repo_type="space", folder_path=tmp, delete_patterns=["*"], commit_message="REDLINE 데모")

    host = f"{user}-{a.space}".lower().replace("_", "-").replace(".", "-")
    left = [n for n in SECRET_NAMES if n not in secrets]
    print(f"올렸습니다: https://huggingface.co/spaces/{space_id} · 화면 주소 https://{host}.hf.space")
    if left:
        print(f"아직 넣지 않은 비밀값: {', '.join(left)}\n"
              f"  --secret 이름=@파일 로 다시 실행하거나 https://huggingface.co/spaces/{space_id}/settings 에서 넣습니다.")


if __name__ == "__main__":
    main()
