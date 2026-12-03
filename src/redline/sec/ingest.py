"""SEC 수집기: 기업 → 공시 목록 → 원문 구획 → XBRL 재무수치 → peer 근거.

실행:  python -m redline.sec.ingest            (전체)
       python -m redline.sec.ingest --tickers NVDA --no-facts
모든 요청은 SecClient 를 거치며 (초당 2회 이하, 디스크 캐시), 다시 실행해도 같은 스냅샷이 만들어집니다.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone

import lxml.html

from .. import config, fiscal, store, xbrl_map
from . import parse
from .client import SecClient, SecError

PARSER_VERSION = "1"
NON_SEARCHABLE = {"front", "15", "16", "P2-6", "9.01", "8ref"}
FORM_CODE = {"10-K": "10K", "10-Q": "10Q", "8-K": "8K"}

PEER_ALIASES = {
    "AMD": ["AMD", "Advanced Micro Devices"], "AVGO": ["Broadcom"], "QCOM": ["Qualcomm"], "INTC": ["Intel"],
    "MU": ["Micron"], "TXN": ["Texas Instruments"], "MRVL": ["Marvell"], "LRCX": ["Lam Research"],
    "KLAC": ["KLA"], "TER": ["Teradyne"], "ENTG": ["Entegris"], "ONTO": ["Onto Innovation"],
    "GM": ["General Motors"], "F": ["Ford"], "RIVN": ["Rivian"], "LCID": ["Lucid"], "ORCL": ["Oracle"],
    "GOOGL": ["Google", "Alphabet"], "AMZN": ["Amazon"], "CRM": ["Salesforce"], "ADBE": ["Adobe"], "IBM": ["IBM"],
    "PFE": ["Pfizer"], "MRK": ["Merck"], "ABBV": ["AbbVie"], "JNJ": ["Johnson & Johnson"],
    "BMY": ["Bristol-Myers", "Bristol Myers"], "AMGN": ["Amgen"], "LMT": ["Lockheed"], "RTX": ["RTX", "Raytheon"],
    "GD": ["General Dynamics"], "NOC": ["Northrop"], "GE": ["GE Aerospace", "General Electric"],
}


def log(msg: str):
    print(msg, flush=True)


# ── 기업 ─────────────────────────────────────────────────────────────────────
def ingest_companies(client: SecClient, con: sqlite3.Connection, targets: list[str]) -> dict[str, dict]:
    tk = client.tickers()
    out: dict[str, dict] = {}
    wanted: list[tuple[str, str]] = []
    for t in targets:
        wanted.append((t, "target"))
        wanted += [(p, "peer") for p in config.TARGETS[t]["peers"]]
    for ticker, role in wanted:
        if ticker in out:
            continue
        cik = tk[ticker]["cik"]
        sub = client.submissions(cik)
        row = {"cik": cik, "ticker": ticker, "name": sub["name"], "sic": sub.get("sic", ""),
               "sic_desc": sub.get("sicDescription", ""), "fye": sub.get("fiscalYearEnd") or "1231", "role": role,
               "sub": sub}
        out[ticker] = row
        prev = con.execute("SELECT role FROM companies WHERE cik=?", (cik,)).fetchone()
        if prev and prev["role"] == "target":
            role = "target"
        con.execute("INSERT OR REPLACE INTO companies VALUES (?,?,?,?,?,?,?)",
                    (cik, ticker, row["name"], row["sic"], row["sic_desc"], row["fye"], role))
    con.commit()
    return out


# ── 공시 원문 ────────────────────────────────────────────────────────────────
def _exhibit_99(client: SecClient, cik: int, accession: str) -> str | None:
    """8-K 색인 페이지에서 보도자료(EX-99.x) 문서 이름을 찾습니다."""
    try:
        page = client.document(cik, accession, f"{accession}-index.html")
    except SecError:
        return None
    doc = lxml.html.fromstring(page.content)
    for tr in doc.iter("tr"):
        tds = [td for td in tr if isinstance(td.tag, str) and td.tag.lower() == "td"]
        if len(tds) >= 4 and (tds[3].text_content() or "").strip().upper().startswith("EX-99"):
            a = tds[2].find(".//a")
            if a is not None and (a.get("href") or "").lower().endswith((".htm", ".html")):
                return a.get("href").rsplit("/", 1)[-1]
    return None


def ingest_filings(client: SecClient, con: sqlite3.Connection, co: dict, filed_from: str = config.INGEST_FILED_FROM,
                   forms: tuple[str, ...] = config.FORMS) -> int:
    r = co["sub"]["filings"]["recent"]
    rows = [dict(zip(r.keys(), vals)) for vals in zip(*r.values())]
    rows = [x for x in rows if x["form"] in forms and x["filingDate"] >= filed_from and x["primaryDocument"]]
    rows.sort(key=lambda x: (x["filingDate"], x["accessionNumber"]))
    used: set[str] = set()
    n_chunks_total = 0
    for x in rows:
        form, acc = x["form"], x["accessionNumber"]
        label = fiscal.filing_label(form, x["reportDate"] or x["filingDate"], co["fye"])
        if form == "8-K":
            label = x["filingDate"].replace("-", "")
        key = f"{co['ticker']}-{FORM_CODE[form]}-{label}"
        base, n = key, 0
        while key in used:
            n += 1
            key = f"{base}{chr(96 + n)}"
        used.add(key)

        try:
            f = client.document(co["cik"], acc, x["primaryDocument"])
        except SecError as e:
            log(f"  ! {key}: {e}")
            continue
        blocks, sections, chunks = parse.parse_filing(f.content, form)
        if form == "8-K" and "2.02" in (x.get("items") or ""):
            ex = _exhibit_99(client, co["cik"], acc)
            if ex:
                try:
                    exf = client.document(co["cik"], acc, ex)
                    eb = parse.html_to_blocks(exf.content)
                    off = len(blocks)
                    for b in eb:
                        b.idx += off
                    sec = parse.Section("EX-99", "Press release (Exhibit 99)", off, off + len(eb))
                    extra = parse.chunk_blocks(blocks + eb, [sec])
                    for c in extra:
                        c.seq = len(chunks)
                        chunks.append(c)
                except SecError as e:
                    log(f"  ! {key} exhibit: {e}")
        url = client.archive_url(co["cik"], acc, x["primaryDocument"])
        con.execute("DELETE FROM chunks WHERE filing_key=?", (key,))
        con.execute("INSERT OR REPLACE INTO filings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, acc, co["cik"], co["ticker"], form, x["filingDate"], x["acceptanceDateTime"],
                     x["reportDate"], label, x.get("items") or "", x["primaryDocument"], url, f.sha256,
                     f.fetched_at, len(chunks)))
        con.executemany(
            "INSERT INTO chunks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(f"{key}#{c.seq}", key, co["cik"], co["ticker"], form, x["filingDate"], c.seq, c.section,
              c.section_title, c.heading, c.kind, c.para_start, c.para_end, c.n_tokens,
              0 if (c.section in NON_SEARCHABLE or c.n_tokens < 8) else 1, c.text) for c in chunks])
        n_chunks_total += len(chunks)
    con.commit()
    log(f"  {co['ticker']}: 공시 {len(rows)}건, 구획 {n_chunks_total:,}개")
    return n_chunks_total


# ── XBRL 재무수치 ────────────────────────────────────────────────────────────
def ingest_facts(client: SecClient, con: sqlite3.Connection, co: dict, mapped_only: bool) -> int:
    try:
        data = client.company_facts(co["cik"]).json()
    except SecError as e:
        log(f"  ! {co['ticker']} facts: {e}")
        return 0
    con.execute("DELETE FROM facts WHERE cik=?", (co["cik"],))
    con.execute("DELETE FROM concepts WHERE cik=?", (co["cik"],))
    rows, concepts = [], []
    for taxonomy, items in data.get("facts", {}).items():
        if taxonomy not in ("us-gaap", "dei"):
            continue
        for concept, body in items.items():
            if mapped_only and concept not in xbrl_map.ALL_TAGS:
                continue
            n = 0
            for unit, facts in body.get("units", {}).items():
                for f in facts:
                    if f.get("end", "") < config.FACTS_END_FROM or f.get("val") is None:
                        continue
                    rows.append((co["cik"], taxonomy, concept, unit, f.get("start"), f["end"], float(f["val"]),
                                 f.get("accn"), f.get("fy"), f.get("fp"), f.get("form"), f.get("filed"), f.get("frame")))
                    n += 1
            if n:
                concepts.append((co["cik"], taxonomy, concept, body.get("label") or concept, n))
    con.executemany("INSERT INTO facts (cik,taxonomy,concept,unit,start_date,end_date,val,accession,fy,fp,form,"
                    "filed_date,frame) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.executemany("INSERT INTO concepts VALUES (?,?,?,?,?)", concepts)
    con.commit()
    log(f"  {co['ticker']}: 재무수치 {len(rows):,}건 / 태그 {len(concepts)}개" + (" (표준 지표만)" if mapped_only else ""))
    return len(rows)


# ── peer 근거 ────────────────────────────────────────────────────────────────
def build_peers(con: sqlite3.Connection, companies: dict[str, dict], targets: list[str]):
    for t in targets:
        co = companies[t]
        latest = con.execute("SELECT filing_key FROM filings WHERE cik=? AND form='10-K' ORDER BY filed_date DESC LIMIT 1",
                             (co["cik"],)).fetchone()
        text = ""
        if latest:
            text = "\n".join(r["text"] for r in con.execute(
                "SELECT text FROM chunks WHERE filing_key=? AND section IN ('1','1A','7')", (latest["filing_key"],)))
        con.execute("DELETE FROM peers WHERE cik=?", (co["cik"],))
        for p in config.TARGETS[t]["peers"]:
            pc = companies[p]
            same = int(pc["sic"] == co["sic"])
            mentioned = int(any(re.search(rf"\b{re.escape(a)}\b", text) for a in PEER_ALIASES.get(p, [p])))
            basis = " · ".join(filter(None, [f"SIC {co['sic']} 일치" if same else f"SIC 상이 ({pc['sic']} {pc['sic_desc']})",
                                             "10-K 본문 언급" if mentioned else ""]))
            con.execute("INSERT OR REPLACE INTO peers VALUES (?,?,?,?,?)", (co["cik"], pc["cik"], same, mentioned, basis))
    con.commit()


def run(targets: list[str], do_text: bool = True, do_facts: bool = True):
    t0 = time.time()
    client = SecClient()
    con = store.corpus(readonly=False)
    log(f"User-Agent 연락처 포함 여부: {'예' if '@' in client.user_agent else '아니오 (data.sec.gov 만 가능)'}")
    companies = ingest_companies(client, con, targets)
    log(f"기업 {len(companies)}개 (대상 {len(targets)} + peer)")
    if do_text:
        log("공시 원문 수집·분할")
        for t in targets:
            ingest_filings(client, con, companies[t])
    if do_facts:
        log("XBRL 재무수치")
        for ticker, co in companies.items():
            ingest_facts(client, con, co, mapped_only=ticker not in targets)
    build_peers(con, companies, targets)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for k, v in (("snapshot_at", now), ("parser_version", PARSER_VERSION), ("filed_from", config.INGEST_FILED_FROM)):
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))
    con.commit()
    n = {k: con.execute(f"SELECT COUNT(*) FROM {k}").fetchone()[0] for k in ("companies", "filings", "chunks", "facts")}
    log(f"완료 {time.time() - t0:.0f}s · 요청 {client.n_requests}회 · {n}")
    con.close()
    client.close()


def main(argv: list[str] | None = None):
    ap = argparse.ArgumentParser(description="SEC EDGAR 스냅샷 수집")
    ap.add_argument("--tickers", nargs="*", default=list(config.TARGETS))
    ap.add_argument("--no-text", action="store_true")
    ap.add_argument("--no-facts", action="store_true")
    a = ap.parse_args(argv)
    run([t.upper() for t in a.tickers], do_text=not a.no_text, do_facts=not a.no_facts)


if __name__ == "__main__":
    sys.exit(main())
