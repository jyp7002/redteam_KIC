"""투자 메모 입력: PDF·Word·텍스트를 본문 문자열로 바꾸고, 주장 인용 구절의 위치를 찾습니다."""
from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from pathlib import Path


def load_memo(data: bytes, name: str) -> str:
    ext = Path(name).suffix.lower()
    if ext == ".pdf":
        from pypdf import PdfReader
        pages = [p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages]
        text = "\n\n".join(pages)
    elif ext == ".docx":
        import docx
        d = docx.Document(io.BytesIO(data))
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            parts += [" | ".join(c.text.strip() for c in r.cells) for r in t.rows]
        text = "\n".join(parts)
    else:
        for enc in ("utf-8-sig", "utf-8", "cp949"):
            try:
                text = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = data.decode("utf-8", errors="replace")
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _squash(s: str) -> tuple[str, list[int]]:
    """공백·따옴표 차이를 무시한 비교용 문자열과, 각 문자의 원래 위치."""
    out, pos = [], []
    for i, ch in enumerate(s):
        ch = unicodedata.normalize("NFKC", ch).lower()
        if ch.isspace() or ch in "\"'“”‘’*_`":
            continue
        for c in ch:
            out.append(c)
            pos.append(i)
    return "".join(out), pos


def find_span(memo: str, quote: str) -> tuple[int, int] | None:
    """메모 안에서 quote 가 차지하는 (시작, 끝) 위치. 없으면 None."""
    m, pos = _squash(memo)
    q, _ = _squash(quote)
    if len(q) < 4:
        return None
    i = m.find(q)
    if i < 0:
        return None
    return pos[i], pos[i + len(q) - 1] + 1


def title_of(memo: str, fallback: str = "투자 메모") -> str:
    for line in memo.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:80]
    return fallback
