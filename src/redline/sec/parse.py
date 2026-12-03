"""공시 HTML → 블록(문단·표) → 항목(Item) → 약 350토큰 구획.

원칙
- 원문 문장을 바꾸지 않습니다 (공백만 정규화). 인용문 대조(quote_check)가 이 텍스트를 기준으로 합니다.
- 표는 헤더 행과 단위 문구를 보존하고, 길면 헤더를 반복해 나눕니다.
- 각 구획은 공시 내 문단 번호 범위(para_start–para_end)를 가집니다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import lxml.html

BLOCK_TAGS = {"div", "p", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "section",
              "article", "center", "body", "html", "tr", "td", "th", "dl", "dt", "dd", "pre", "hr", "font-block"}
DROP_TAGS = {"script", "style", "head", "title", "ix:header", "ix:hidden", "ix:references", "ix:resources"}
_WS = re.compile(r"[ \t\r\n\f\v    ​]+")
_NUM = re.compile(r"^\(?[\$€£]?\s?[\d,]+(\.\d+)?\s?\)?\s?(%|x|bps)?$|^[—–-]$|^\(?[\d,]+(\.\d+)?\)?$")
_BOLD = re.compile(r"font-weight\s*:\s*(bold|[6-9]00)", re.I)
_HIDDEN = re.compile(r"display\s*:\s*none", re.I)

TARGET_TOKENS = 350
MAX_TOKENS = 460


def norm(s: str) -> str:
    return _WS.sub(" ", s).strip()


def est_tokens(s: str) -> int:
    """대략적인 토큰 수 (영문 공시 기준: 단어 수 × 1.3, 숫자·기호가 많은 표는 글자 수 / 3.2 와 비교해 큰 값)."""
    return max(int(len(s.split()) * 1.3), int(len(s) / 4.2))


@dataclass
class Block:
    idx: int
    kind: str                 # "text" | "table"
    text: str
    bold: bool = False
    rows: list[list[str]] = field(default_factory=list)  # kind == "table"


# ── HTML → 블록 ──────────────────────────────────────────────────────────────
class _Walker:
    def __init__(self):
        self.blocks: list[Block] = []
        self.buf: list[tuple[str, bool]] = []

    def flush(self):
        if not self.buf:
            return
        text = norm("".join(t for t, _ in self.buf))
        if text:
            total = sum(len(t.strip()) for t, _ in self.buf)
            bold = sum(len(t.strip()) for t, b in self.buf if b)
            self.blocks.append(Block(len(self.blocks), "text", text, bold=total > 0 and bold / total > 0.8))
        self.buf = []

    def add(self, text: str | None, bold: bool):
        if text:
            self.buf.append((text, bold))

    def walk(self, el, bold: bool):
        self.add(el.text, bold)
        for ch in el:
            tag = ch.tag
            if not isinstance(tag, str):          # 주석 등
                self.add(ch.tail, bold)
                continue
            tag = tag.lower()
            style = ch.get("style") or ""
            if tag in DROP_TAGS or _HIDDEN.search(style):
                self.add(ch.tail, bold)
                continue
            ch_bold = bold or tag in ("b", "strong") or bool(_BOLD.search(style))
            if tag == "table":
                self.flush()
                self.table(ch)
            elif tag in BLOCK_TAGS:
                self.flush()
                self.walk(ch, ch_bold)
                self.flush()
            elif tag == "br":
                self.add(" ", bold)
            else:
                self.walk(ch, ch_bold)
            self.add(ch.tail, bold)

    def table(self, el):
        rows: list[list[str]] = []
        bold_chars = total_chars = 0
        for tr in el.iter("tr"):
            cells = []
            for td in tr:
                if not isinstance(td.tag, str) or td.tag.lower() not in ("td", "th"):
                    continue
                t = norm(td.text_content())
                if t:
                    cells.append(t)
                    total_chars += len(t)
                    if _BOLD.search(td.get("style") or "") or td.find(".//b") is not None or any(
                            _BOLD.search(s.get("style") or "") for s in td.iter("span", "div", "font")):
                        bold_chars += len(t)
            cells = _merge_cells(cells)
            if cells:
                rows.append(cells)
        if not rows:
            return
        n_num = sum(1 for r in rows for c in r if _NUM.match(c))
        width = max(len(r) for r in rows)
        if width <= 2 and n_num <= max(1, len(rows) // 4):
            # 배치용 표 (글머리표 목록·표지 등): 행을 문단으로 취급
            all_bold = total_chars > 0 and bold_chars / total_chars > 0.8
            for r in rows:
                text = norm(" ".join(r))
                if text and text not in ("•", "·", "-"):
                    self.blocks.append(Block(len(self.blocks), "text", text, bold=all_bold and len(text) < 200))
            return
        text = "\n".join(" | ".join(r) for r in rows)
        self.blocks.append(Block(len(self.blocks), "table", text, rows=rows))


def _merge_cells(cells: list[str]) -> list[str]:
    """인라인 XBRL 표에서 분리된 '$' · ')' · '%' 셀을 숫자와 합칩니다."""
    out: list[str] = []
    pending = ""
    for c in cells:
        if c in ("$", "€", "£", "("):
            pending += c
            continue
        if c in (")", "%", ")%", "pts", "x") and out:
            out[-1] += c
            continue
        out.append(pending + c)
        pending = ""
    if pending and out:
        out[-1] += pending
    return out


_PAGE_NO = re.compile(r"^(page\s*)?\d{1,3}$|^[A-Z]-?\d{1,3}$|^table of contents$", re.I)
_RUNNING = re.compile(r"^(part\s+[ivx]+|item\s+\d{1,2}[a-c]?(\s*(,|and)\s*\d{1,2}[a-c]?)*)\.?$", re.I)


def html_to_blocks(html: bytes | str) -> list[Block]:
    doc = lxml.html.fromstring(html)
    w = _Walker()
    body = doc.find(".//body")
    w.walk(body if body is not None else doc, False)
    w.flush()
    blocks = [b for b in w.blocks if not (b.kind == "text" and _PAGE_NO.match(b.text))]
    # 쪽마다 반복되는 머리글 ("PART I", "Item 1A")은 본문이 아니므로 제거
    counts: dict[tuple[str, bool], int] = {}
    for b in blocks:
        if b.kind == "text" and len(b.text) < 40 and _RUNNING.match(b.text):
            counts[(b.text, b.bold)] = counts.get((b.text, b.bold), 0) + 1
    running = {k for k, n in counts.items() if n >= 4}
    if running:
        blocks = [b for b in blocks if not (b.kind == "text" and (b.text, b.bold) in running)]
    for i, b in enumerate(blocks):
        b.idx = i
    return blocks


# ── 항목(Item) 분할 ──────────────────────────────────────────────────────────
_PART = re.compile(r"^part\s+(i{1,3}|iv)\b[\s.:—–-]*(.*)$", re.I)
_ITEM = re.compile(r"^item\s+(\d{1,2}[a-c]?)\s*[.:—–-]?\s*(.*)$", re.I)
_ITEM_8K = re.compile(r"^item\s+(\d\.\d{2})\s*[.:—–-]?\s*(.*)$", re.I)
_NOTE = re.compile(r"^(note\s+\d{1,2})\s*[.:—–-]+\s*(.{3,120})$", re.I)

ITEM_TITLES_10K = {
    "1": "Business", "1A": "Risk Factors", "1B": "Unresolved Staff Comments", "1C": "Cybersecurity",
    "2": "Properties", "3": "Legal Proceedings", "4": "Mine Safety Disclosures",
    "5": "Market for Registrant's Common Equity", "6": "Reserved", "7": "MD&A",
    "7A": "Quantitative and Qualitative Disclosures About Market Risk", "8": "Financial Statements",
    "9": "Changes in and Disagreements with Accountants", "9A": "Controls and Procedures",
    "9B": "Other Information", "9C": "Foreign Jurisdictions", "10": "Directors and Officers",
    "11": "Executive Compensation", "12": "Security Ownership", "13": "Related Transactions",
    "14": "Principal Accountant Fees", "15": "Exhibits", "16": "Form 10-K Summary",
}
ITEM_TITLES_10Q = {
    "P1-1": "Financial Statements", "P1-2": "MD&A", "P1-3": "Market Risk", "P1-4": "Controls and Procedures",
    "P2-1": "Legal Proceedings", "P2-1A": "Risk Factors", "P2-2": "Unregistered Sales of Equity Securities",
    "P2-3": "Defaults", "P2-4": "Mine Safety", "P2-5": "Other Information", "P2-6": "Exhibits",
}


@dataclass
class Section:
    key: str          # "1A", "7", "P1-2", "2.02", "front"
    title: str
    start: int        # 블록 인덱스 (포함)
    end: int          # 블록 인덱스 (제외)


def split_sections(blocks: list[Block], form: str) -> list[Section]:
    """Item 제목으로 구간을 나눕니다. 목차의 같은 제목은 '가장 긴 구간'을 고르는 방식으로 제외합니다."""
    base = form.split("/")[0]
    cands: list[tuple[int, str, str]] = []   # (block idx, key, title)
    part = ""
    last_num = -1.0
    for b in blocks:
        if b.kind != "text" or len(b.text) > 160:
            continue
        t = b.text
        if base == "8-K":
            m = _ITEM_8K.match(t)
            if m:
                cands.append((b.idx, m.group(1), norm(m.group(2))))
            continue
        m = _PART.match(t)
        if m and len(t) < 60:
            part = {"i": "P1", "ii": "P2", "iii": "P3", "iv": "P4"}[m.group(1).lower()]
            last_num = -1.0
            continue
        m = _ITEM.match(t)
        if m:
            num = m.group(1).upper()
            if base == "10-Q":
                # PART 제목이 없는 문서 대비: 항목 번호가 되돌아가면 PART 가 바뀐 것으로 봅니다
                order = float(re.match(r"\d+", num).group()) + (0.1 * (ord(num[-1]) - 64) if num[-1].isalpha() else 0)
                if order <= last_num and num == "1":
                    part = "P2" if (part or "P1") == "P1" else "P1"
                last_num = order
                key = f"{part or 'P1'}-{num}"
            else:
                key = num
            cands.append((b.idx, key, norm(m.group(2))))
    if not cands:
        return [Section("body", "", 0, len(blocks))]

    spans = []
    for i, (idx, key, title) in enumerate(cands):
        end = cands[i + 1][0] if i + 1 < len(cands) else len(blocks)
        size = sum(len(blocks[j].text) for j in range(idx, end))
        spans.append((idx, end, key, title, size))
    best: dict[str, tuple] = {}
    for sp in spans:
        if sp[2] not in best or sp[4] > best[sp[2]][4]:
            best[sp[2]] = sp
    chosen = sorted(best.values())
    titles = ITEM_TITLES_10Q if base == "10-Q" else ITEM_TITLES_10K if base == "10-K" else {}
    sections: list[Section] = []
    if chosen[0][0] > 0:
        sections.append(Section("front", "Cover / Front matter", 0, chosen[0][0]))
    for i, (idx, _end, key, title, _size) in enumerate(chosen):
        end = chosen[i + 1][0] if i + 1 < len(chosen) else len(blocks)
        sections.append(Section(key, titles.get(key) or title, idx, end))
    if base == "10-K":
        sections = _relocate_financials(blocks, sections)
    return sections


_FS_START = re.compile(
    r"^(index to (consolidated )?financial statements|report of independent registered public accounting firm"
    r"|consolidated (statements? of|balance sheets?)|.{0,60}consolidated statements of (income|operations))", re.I)


def _relocate_financials(blocks: list[Block], sections: list[Section]) -> list[Section]:
    """Item 8 이 '뒤쪽 참조'만 담고 재무제표·주석이 Item 15/16 뒤에 붙은 10-K (NVDA, AMAT 등) 처리."""
    def size(s: Section) -> int:
        return sum(len(blocks[j].text) for j in range(s.start, s.end))

    item8 = next((s for s in sections if s.key == "8"), None)
    if item8 is not None and size(item8) > 20_000:
        return sections
    for s in sections:
        if s.key in ("15", "16") and size(s) > 40_000:
            cut = next((j for j in range(s.start + 1, s.end)
                        if blocks[j].kind == "text" and len(blocks[j].text) < 140 and _FS_START.match(blocks[j].text)), None)
            if cut is None:
                continue
            out = []
            for t in sections:
                if t is s:
                    out.append(Section(s.key, s.title, s.start, cut))
                    out.append(Section("8", "Financial Statements and Notes", cut, s.end))
                elif t.key == "8":
                    out.append(Section("8ref", "Financial Statements (reference)", t.start, t.end))
                else:
                    out.append(t)
            return out
    return sections


# ── 구획 ─────────────────────────────────────────────────────────────────────
@dataclass
class Chunk:
    seq: int
    section: str
    section_title: str
    heading: str          # 가장 가까운 소제목 (예: "Note 14 - Segment Information")
    kind: str             # "text" | "table"
    para_start: int
    para_end: int
    text: str
    n_tokens: int


def _is_heading(b: Block) -> bool:
    if b.kind != "text":
        return False
    t = b.text
    if _NOTE.match(t):
        return True
    return b.bold and len(t) <= 140 and not t.endswith((".", ";", ",")) and not _NUM.match(t)


def _split_table(b: Block, caption: str) -> list[tuple[str, int]]:
    rows = b.rows
    head_n = 0
    for r in rows[:4]:
        if any(_NUM.match(c) for c in r[1:]) and not all(re.match(r"^(19|20)\d\d$", c) for c in r if _NUM.match(c)):
            break
        head_n += 1
    head = [" | ".join(r) for r in rows[:head_n]]
    body = [" | ".join(r) for r in rows[head_n:]]
    prefix = ([caption] if caption else []) + head
    out, cur = [], []
    budget = MAX_TOKENS - est_tokens("\n".join(prefix))
    for line in body:
        if cur and est_tokens("\n".join(cur + [line])) > max(budget, 120):
            out.append("\n".join(prefix + cur))
            cur = []
        cur.append(line)
    if cur or not out:
        out.append("\n".join(prefix + cur))
    return [(t, est_tokens(t)) for t in out]


def _split_long_text(text: str) -> list[str]:
    """아주 긴 문단은 문장 경계에서 나눕니다 (원문 문자는 그대로)."""
    if est_tokens(text) <= MAX_TOKENS:
        return [text]
    sents = re.split(r"(?<=[.;:])\s+(?=[A-Z(•\d\"“])", text)
    out, cur = [], ""
    for s in sents:
        if cur and est_tokens(cur + " " + s) > TARGET_TOKENS:
            out.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip()
    if cur:
        out.append(cur)
    return out


def chunk_blocks(blocks: list[Block], sections: list[Section]) -> list[Chunk]:
    chunks: list[Chunk] = []

    def emit(sec: Section, heading: str, kind: str, s: int, e: int, text: str):
        if text.strip():
            chunks.append(Chunk(len(chunks), sec.key, sec.title, heading, kind, s, e, text, est_tokens(text)))

    for sec in sections:
        heading = ""
        cur: list[Block] = []
        cur_tok = 0

        def flush():
            nonlocal cur, cur_tok
            if cur:
                emit(sec, heading, "text", cur[0].idx, cur[-1].idx, "\n".join(b.text for b in cur))
            cur, cur_tok = [], 0

        for i in range(sec.start, sec.end):
            b = blocks[i]
            if b.kind == "table":
                caption = ""
                if cur and len(cur[-1].text) <= 220:     # 표 바로 앞의 짧은 문단 = 표 제목·단위
                    caption = cur[-1].text
                    cap_block = cur.pop()
                    flush()
                    start = cap_block.idx
                else:
                    flush()
                    start = b.idx
                for text, _tok in _split_table(b, caption):
                    emit(sec, heading, "table", start, b.idx, text)
                continue
            if _is_heading(b):
                flush()
                m = _NOTE.match(b.text)
                heading = f"{m.group(1).title()} - {m.group(2)}" if m else b.text
                cur, cur_tok = [b], est_tokens(b.text)
                continue
            parts = _split_long_text(b.text)
            if len(parts) > 1:
                flush()
                for p in parts:
                    emit(sec, heading, "text", b.idx, b.idx, p)
                continue
            tok = est_tokens(b.text)
            if cur and cur_tok + tok > TARGET_TOKENS:
                flush()
            cur.append(b)
            cur_tok += tok
        flush()
    for i, c in enumerate(chunks):
        c.seq = i
    return chunks


def parse_filing(html: bytes | str, form: str) -> tuple[list[Block], list[Section], list[Chunk]]:
    blocks = html_to_blocks(html)
    sections = split_sections(blocks, form)
    return blocks, sections, chunk_blocks(blocks, sections)
