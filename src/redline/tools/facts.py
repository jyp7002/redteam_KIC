"""xbrl_facts · peer_frames — 표준 재무수치 조회와 동종기업 횡단 비교.

기준일 통제: filed_date <= as_of 인 값만 사용하고, 같은 기간에 값이 여러 번 보고됐으면
'기준일 시점에 알려진 최신 값'을 씁니다. 최초 보고값과 다르면 restated 로 표시합니다.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass

from .. import fiscal, xbrl_map
from .context import ToolContext, ToolError, Val

PERIOD_TYPES = ("FY", "Q", "YTD", "instant")


@dataclass
class Point:
    id: str
    value: float
    unit: str
    kind: str
    start: str | None
    end: str
    fy: int
    q: int
    tag: str
    form: str = ""
    accession: str = ""
    filed: str = ""
    restated_from: dict | None = None
    derived_from: list[str] | None = None
    note: str = ""

    @property
    def label(self) -> str:
        if self.kind == "FY":
            return f"FY{self.fy}"
        if self.kind == "Q":
            return f"FY{self.fy} Q{self.q}"
        if self.kind in ("6M", "9M"):
            return f"FY{self.fy} {self.kind} 누적"
        if self.kind == "instant":
            return f"FY{self.fy} 말" if self.q == 4 else f"FY{self.fy} Q{self.q} 말"
        return f"{self.start}~{self.end}"


def resolve_tags(ctx: ToolContext, cik: int, metric: str) -> list[str]:
    m = xbrl_map.METRICS.get(metric)
    if m:
        return m["tags"]
    row = ctx.con.execute("SELECT concept FROM concepts WHERE cik=? AND concept=? COLLATE NOCASE", (cik, metric)).fetchone()
    if row:
        return [row["concept"]]
    like = ctx.con.execute("SELECT concept FROM concepts WHERE cik=? AND concept LIKE ? ORDER BY n_facts DESC LIMIT 6",
                           (cik, f"%{metric[:12]}%")).fetchall()
    hint = ", ".join(r["concept"] for r in like) or "없음"
    raise ToolError(f"'{metric}' 는 표준 지표({', '.join(xbrl_map.METRICS)})도, 이 기업이 보고한 XBRL 태그도 아닙니다. "
                    f"비슷한 태그: {hint}. search 인수로 태그를 찾아보세요.")


FORMS = ("10-K", "10-Q", "10-K/A", "10-Q/A", "8-K")     # 위임장(DEF 14A)의 보수 공시 표는 같은 태그를 다른 정의로 써서 제외
NON_ADDITIVE = ("shares", "pure")                         # 주당 값·주식 수는 누적값의 차이로 분기 값을 만들 수 없음


def _rounding_only(a: float, b: float) -> bool:
    """같은 값을 자릿수만 바꿔 다시 보고한 경우(예: 45,042.7M → 45,043M)는 정정이 아닙니다."""
    return abs(a - b) <= max(abs(b) * 1e-3, 1e-9) or (abs(a - b) <= 5e5 and (a % 1e6 == 0 or b % 1e6 == 0))


def load_points(ctx: ToolContext, ticker: str, metric: str) -> list[Point]:
    """기준일 시점에 알려진 (기간별) 값 전체. 태그가 없는 기간은 매핑표의 계산식(DERIVED)으로 채웁니다."""
    co = ctx.company(ticker)
    out = _tagged_points(ctx, co, metric)
    rule = xbrl_map.DERIVED.get(metric)
    if rule:
        have = {(p.start, p.end) for p in out}
        a = {(p.start, p.end): p for p in _tagged_points(ctx, co, rule[0])}
        b = {(p.start, p.end): p for p in _tagged_points(ctx, co, rule[1])}
        for key in sorted(a.keys() & b.keys() - have, key=lambda k: k[1]):
            x, y = a[key], b[key]
            if x.unit != y.unit:
                continue
            did, _ = ctx.new_id("D", ctx.derived, key=("D", x.id, y.id))
            p = Point(did, x.value - y.value, x.unit, x.kind, x.start, x.end, x.fy, x.q, f"{x.tag} − {y.tag}",
                      filed=max(x.filed, y.filed), derived_from=[x.id, y.id], note=rule[2])
            ctx.derived[did] = Val(p.value, p.unit, p.kind, p.start, p.end, f"{co['ticker']} {metric} {p.label} ({rule[2]})",
                                   did, co["ticker"], {"derived_from": p.derived_from, "filed": p.filed, "tag": p.tag})
            out.append(p)
    return out


def _tagged_points(ctx: ToolContext, co, metric: str) -> list[Point]:
    """보고된 태그 값. 기간마다 태그 하나를 고릅니다: 가장 최근 기간까지 보고된 태그 → 매핑표 순서 → 최신 접수."""
    tags = resolve_tags(ctx, co["cik"], metric)
    q, f = ",".join("?" * len(tags)), ",".join("?" * len(FORMS))
    rows = ctx.con.execute(
        f"SELECT * FROM facts WHERE cik=? AND concept IN ({q}) AND filed_date<=? AND form IN ({f}) ORDER BY filed_date, fact_id",
        (co["cik"], *tags, ctx.as_of, *FORMS)).fetchall()
    if not rows:
        return []
    units: dict[str, int] = {}
    for r in rows:
        units[r["unit"]] = units.get(r["unit"], 0) + 1
    unit = max(units, key=units.get)
    groups: dict[tuple, dict[str, list]] = {}
    for r in rows:
        if r["unit"] != unit:
            continue
        groups.setdefault((r["start_date"], r["end_date"]), {}).setdefault(r["concept"], []).append(r)
    # 기업이 태그를 바꾼 경우(예: LLY 연구개발비) 새 태그로 일관된 계열을 만들기 위해, 더 최근까지 보고된 태그를 먼저 봅니다.
    last_end: dict[str, str] = {}
    for by_tag in groups.values():
        for t, hist in by_tag.items():
            last_end[t] = max(last_end.get(t, ""), hist[-1]["end_date"])
    order = sorted(last_end, key=lambda t: (last_end[t], -tags.index(t)), reverse=True)
    acc2key = {r["accession"]: r["filing_key"] for r in ctx.con.execute(
        "SELECT accession, filing_key FROM filings WHERE cik=?", (co["cik"],))}
    out: list[Point] = []
    for (start, end), by_tag in groups.items():
        tag = next(t for t in order if t in by_tag)
        hist = by_tag[tag]
        first, last = hist[0], hist[-1]
        kind = fiscal.duration_kind(start, end)
        p = Point(f"F{last['fact_id']}", last["val"], unit, kind, start, end, fiscal.fiscal_year(end, co["fye"]),
                  fiscal.fiscal_quarter(end, co["fye"]), tag, last["form"] or "",
                  acc2key.get(last["accession"], last["accession"] or ""), last["filed_date"] or "")
        if not _rounding_only(first["val"], last["val"]):
            p.restated_from = {"value": first["val"], "filed": first["filed_date"], "id": f"F{first['fact_id']}"}
        out.append(p)
    return out


def _derive_quarters(ctx: ToolContext, pts: list[Point], ticker: str, metric: str) -> list[Point]:
    """분기 단독 값이 없을 때 누적값의 차이로 계산: Q2 = 6M − Q1, Q3 = 9M − 6M, Q4 = FY − 9M."""
    direct = {(p.fy, p.q): p for p in pts if p.kind == "Q"}
    if any(p.unit.endswith("/shares") or p.unit in NON_ADDITIVE for p in pts):
        return list(direct.values())            # 예: 4분기 EPS 는 연간 EPS − 9개월 EPS 가 아님 (주식 수가 달라짐)
    ytd = {(p.fy, p.kind): p for p in pts if p.kind in ("6M", "9M", "FY")}
    out = dict(direct)
    for fy in sorted({p.fy for p in pts}):
        plan = [(2, ytd.get((fy, "6M")), out.get((fy, 1))), (3, ytd.get((fy, "9M")), ytd.get((fy, "6M"))),
                (4, ytd.get((fy, "FY")), ytd.get((fy, "9M")))]
        for qn, hi, lo in plan:
            if (fy, qn) in out or hi is None or lo is None:
                continue
            did, _ = ctx.new_id("D", ctx.derived, key=("D", hi.id, lo.id))   # 같은 값은 같은 ID
            p = Point(did, hi.value - lo.value, hi.unit, "Q", None, hi.end, fy, qn, hi.tag, filed=max(hi.filed, lo.filed),
                      derived_from=[hi.id, lo.id], note="분기 단독 값이 보고되지 않아 누적값의 차이로 계산")
            ctx.derived[did] = Val(p.value, p.unit, "Q", None, p.end, f"{ticker} {metric} {p.label} (누적 차이로 계산)", did,
                                   ticker, {"derived_from": p.derived_from, "filed": p.filed, "tag": p.tag})
            out[(fy, qn)] = p
    return list(out.values())


def select(ctx: ToolContext, ticker: str, metric: str, period_type: str) -> list[Point]:
    pts = load_points(ctx, ticker, metric)
    if period_type == "FY":
        sel = [p for p in pts if p.kind == "FY"]
    elif period_type == "Q":
        sel = _derive_quarters(ctx, pts, ticker, metric)
    elif period_type == "YTD":
        sel = [p for p in pts if p.kind in ("6M", "9M")]
    elif period_type == "instant":
        sel = [p for p in pts if p.kind == "instant"]
    else:
        raise ToolError(f"period_type 은 {PERIOD_TYPES} 중 하나여야 합니다.")
    return sorted(sel, key=lambda p: (p.end, p.kind), reverse=True)


def point_to_val(p: Point, ticker: str, metric: str) -> Val:
    return Val(p.value, p.unit, p.kind, p.start, p.end, f"{ticker} {metric} {p.label}", p.id, ticker,
               {"tag": p.tag, "filed": p.filed, "source": p.accession})


def fmt_num(v: float, unit: str = "") -> str:
    if unit == "USD" and abs(v) >= 1e6:
        return f"${v / 1e9:,.3f}B" if abs(v) >= 1e9 else f"${v / 1e6:,.1f}M"
    if abs(v) >= 1000:
        return f"{v:,.0f}"
    return f"{v:,.4f}".rstrip("0").rstrip(".") if v != int(v) else f"{int(v)}"


def _row(p: Point) -> dict:
    d = {"id": p.id, "period": p.label, "start": p.start, "end": p.end, "value": p.value, "unit": p.unit,
         "display": fmt_num(p.value, p.unit), "tag": p.tag, "form": p.form, "source": p.accession, "filed": p.filed}
    if p.restated_from:
        d["restated"] = {"최초 보고값": p.restated_from["value"], "최초 접수일": p.restated_from["filed"],
                         "설명": "이 기간의 값이 이후 공시에서 수정됨. 위 value 는 기준일 시점의 최신 값"}
    if p.derived_from:
        d["derived_from"] = p.derived_from
        d["note"] = p.note or "보고된 값들로 계산"
    if p.tag in xbrl_map.TAG_NOTES:
        d["tag_note"] = xbrl_map.TAG_NOTES[p.tag]
    return {k: v for k, v in d.items() if v not in (None, "")}


SCALES = [(1.0, ""), (1000.0, "메모 값이 1,000배 작음 (million↔billion 등 단위 오류 가능)"),
          (0.001, "메모 값이 1,000배 큼 (단위 오류 가능)"), (10.0, "메모 값이 10배 작음 (자릿수 오류 가능)"),
          (0.1, "메모 값이 10배 큼 (자릿수 오류 가능)")]


def value_matches(ctx: ToolContext, ticker: str, metric: str, target: float, tol: float = 0.015, limit: int = 6) -> list[dict]:
    """메모에 적힌 값(target)과 같은 값을 가진 기간을 모든 기간 종류에서 찾습니다. 기간 혼동·낡은 정보·단위 오류 진단용."""
    pts = load_points(ctx, ticker, metric)
    allp = {p.id: p for p in pts}
    for p in _derive_quarters(ctx, pts, ticker, metric):
        allp.setdefault(p.id, p)
    latest = max((p.end for p in allp.values()), default="")
    out = []
    for p in allp.values():
        if p.value == 0 or p.kind == "other" or (latest and int(p.end[:4]) < int(latest[:4]) - 3):
            continue
        for scale, why in SCALES:
            gap = abs(target * scale - p.value) / abs(p.value)
            if gap <= tol:
                row = _row(p)
                row["match"] = why or "값이 일치"
                row["gap_pct"] = round(gap * 100, 2)
                out.append((scale != 1.0, gap, p.end, row))
                break
    out.sort(key=lambda t: (t[0], t[1], t[2]))
    return [r for *_, r in out[:limit]]


REFERENCE = {"FY": "revenue", "Q": "revenue", "YTD": "revenue", "instant": "total_assets"}


def _stale_note(ctx: ToolContext, ticker: str, metric: str, period_type: str, pts: list[Point]) -> str:
    """이 지표의 최신 값이 회사의 최신 재무제표보다 오래됐으면 알려 줍니다 (태그 변경·항목 통합으로 보고가 끊긴 경우)."""
    ref_metric = REFERENCE.get(period_type)
    if not pts or not ref_metric or metric == ref_metric:
        return ""
    try:
        ref = select(ctx, ticker, ref_metric, period_type)
    except ToolError:
        return ""
    if not ref:
        return ""
    gap = (fiscal.to_date(ref[0].end) - fiscal.to_date(pts[0].end)).days
    if gap <= 45:
        return ""
    return (f"이 지표의 가장 최근 값은 {pts[0].label} ({pts[0].end}) 입니다. 회사는 {ref[0].label} ({ref[0].end}) 까지 보고했지만 "
            "그 기간에는 이 지표가 보고되지 않았습니다. 오래된 값을 현재 값처럼 쓰지 말고, 최근 값은 filing_search 로 재무제표 표에서 확인하세요.")


# ── 도구: xbrl_facts ─────────────────────────────────────────────────────────
def xbrl_facts(ctx: ToolContext, company: str, metric: str, period_type: str, n_periods: int, search: str,
               find_value: float = 0) -> dict:
    co = ctx.company(company)
    if search.strip():
        kws = [k for k in search.lower().split() if k]
        rows = ctx.con.execute("SELECT concept, label, n_facts FROM concepts WHERE cik=? ORDER BY n_facts DESC", (co["cik"],))
        hits = [dict(r) for r in rows if all(k in (r["concept"] + " " + (r["label"] or "")).lower() for k in kws)][:15]
        return {"company": co["ticker"], "search": search, "concepts": hits,
                "note": "concept 값을 metric 인수에 그대로 넣어 조회할 수 있습니다. 세그먼트·고객별 수치처럼 차원이 붙은 값은 "
                        "이 API에 없으므로 filing_search 로 주석·표를 찾으세요."}
    n = max(1, min(int(n_periods), 12))
    pts, used = select(ctx, co["ticker"], metric, period_type)[:n], period_type
    if not pts:                                  # 잔액 지표를 FY 로 물은 경우 등: 값이 있는 기간 종류로 바꿔 돌려줍니다
        for alt in ("instant", "FY", "Q"):
            if alt != period_type and (pts := select(ctx, co["ticker"], metric, alt)[:n]):
                used = alt
                break
    hits = value_matches(ctx, co["ticker"], metric, float(find_value)) if find_value else []
    if not pts and not hits:
        return {"company": co["ticker"], "metric": metric, "rows": [],
                "note": f"기준일 {ctx.as_of} 이전에 접수된 '{metric}' 값이 없습니다. search 로 다른 태그를 찾거나, "
                        "없으면 '검증 불가'로 처리하세요."}
    out = {"company": co["ticker"], "metric": metric, "period_type": used, "fiscal_year_end": co["fye"], "as_of": ctx.as_of,
           "rows": [_row(p) for p in pts]}
    if used != period_type:
        out["note"] = f"'{metric}' 는 {period_type} 값이 없어 {used} 값을 돌려줍니다."
    stale = _stale_note(ctx, co["ticker"], metric, used, pts)
    if stale:
        out["stale_warning"] = stale
    if find_value:
        out["value_matches"] = hits
        out["value_matches_note"] = ("find_value 와 같은 값을 가진 기간 (연간·분기·누적·시점 전체에서 탐색). 메모가 말한 기간과 다르면 "
                                     "기간 혼동이나 낡은 정보일 수 있습니다.") if hits else "find_value 와 일치하는 기간이 없습니다."
    return out


# ── 도구: peer_frames ────────────────────────────────────────────────────────
MODES = ("value", "yoy_growth", "pct_of_revenue")


def _metric_value(ctx: ToolContext, ticker: str, metric: str, period_type: str, mode: str, lag: int) -> dict | None:
    pts = select(ctx, ticker, metric, period_type)
    if len(pts) <= lag:
        return None
    p = pts[lag]
    if mode == "value":
        return {"value": p.value, "unit": p.unit, "period": p.label, "end": p.end, "ids": [p.id]}
    if mode == "yoy_growth":
        prev = next((x for x in pts if x.fy == p.fy - 1 and x.q == p.q and x.kind == p.kind), None)
        if prev is None or prev.value <= 0:     # 적자·0 에서 출발한 증가율은 의미가 없어 계산하지 않습니다
            return None
        return {"value": (p.value - prev.value) / abs(prev.value) * 100, "unit": "percent", "period": p.label,
                "end": p.end, "ids": [p.id, prev.id]}
    if mode == "pct_of_revenue":
        rev = next((x for x in select(ctx, ticker, "revenue", period_type) if x.fy == p.fy and x.q == p.q), None)
        if rev is None or rev.value == 0:
            return None
        return {"value": p.value / rev.value * 100, "unit": "percent", "period": p.label, "end": p.end,
                "ids": [p.id, rev.id]}
    raise ToolError(f"mode 는 {MODES} 중 하나여야 합니다.")


def peer_frames(ctx: ToolContext, company: str, metric: str, period_type: str, mode: str, n_periods: int,
                peers: list[str]) -> dict:
    if period_type not in ("FY", "Q"):
        raise ToolError("peer_frames 의 period_type 은 FY 또는 Q 입니다.")
    co = ctx.company(company)
    default = ctx.peers(co["ticker"])
    basis = {r["ticker"]: r["basis"] for r in default}
    if peers:
        chosen = [ctx.company(p)["ticker"] for p in peers]
    else:
        chosen = [r["ticker"] for r in default]
    if not chosen:
        raise ToolError(f"{co['ticker']} 의 peer 후보가 없습니다.")
    periods = []
    for lag in range(max(1, min(int(n_periods), 4))):
        rows = []
        for t in [co["ticker"]] + chosen:
            try:
                v = _metric_value(ctx, t, metric, period_type, mode, lag)
            except ToolError:
                v = None
            limit = (500 + 366 * lag) if period_type == "FY" else (230 + 92 * lag)
            if v and (fiscal.to_date(ctx.as_of) - fiscal.to_date(v["end"])).days > limit:
                v = {"value": None, "note": f"최근 기간 값이 없음 (가장 최근 값이 {v['period']}, {v['end']} 종료)"}
            rows.append({"company": t, "role": "대상" if t == co["ticker"] else "peer",
                         "peer_basis": basis.get(t, "사용자 지정" if t != co["ticker"] else ""),
                         **(v or {"value": None, "note": "값 없음 (기준일 이전에 보고되지 않았거나 계산할 수 없음)"})})
        vals = [(r["company"], r["value"]) for r in rows if r.get("value") is not None]
        peer_vals = [v for t, v in vals if t != co["ticker"]]
        target = next((v for t, v in vals if t == co["ticker"]), None)
        stat: dict = {"n_peers_with_data": len(peer_vals)}
        if target is not None and peer_vals:
            med = statistics.median(peer_vals)
            stat.update({"target": round(target, 4), "peer_median": round(med, 4),
                         "target_minus_median": round(target - med, 4),
                         "target_rank": 1 + sum(v > target for v in peer_vals), "of": len(peer_vals) + 1,
                         "peer_min": round(min(peer_vals), 4), "peer_max": round(max(peer_vals), 4)})
        for r in rows:
            if r.get("value") is not None:
                r["value"] = round(r["value"], 4)
        periods.append({"lag": lag, "label": "최근 기간" if lag == 0 else f"{lag}개 기간 전", "rows": rows, "stats": stat})
    ends = [r["end"] for r in periods[0]["rows"] if r.get("end")]
    note = "기업마다 회계연도 종료일이 달라, 각 기업의 '기준일 시점 최근 기간'을 비교했습니다."
    if ends and (fiscal.to_date(max(ends)) - fiscal.to_date(min(ends))).days > 120:
        note += " 기간 종료일 차이가 4개월을 넘으니 해석에 주의하세요."
    return {"company": co["ticker"], "metric": metric, "mode": mode, "period_type": period_type, "as_of": ctx.as_of,
            "unit": "percent" if mode != "value" else periods[0]["rows"][0].get("unit", ""), "periods": periods, "note": note}
