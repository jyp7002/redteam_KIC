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


def load_points(ctx: ToolContext, ticker: str, metric: str) -> list[Point]:
    """기준일 시점에 알려진 (기간별) 값 전체. 태그 우선순위 → 최신 접수 순으로 하나를 고릅니다."""
    co = ctx.company(ticker)
    tags = resolve_tags(ctx, co["cik"], metric)
    q = ",".join("?" * len(tags))
    rows = ctx.con.execute(
        f"SELECT * FROM facts WHERE cik=? AND concept IN ({q}) AND filed_date<=? ORDER BY filed_date, fact_id",
        (co["cik"], *tags, ctx.as_of)).fetchall()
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
    acc2key = {r["accession"]: r["filing_key"] for r in ctx.con.execute(
        "SELECT accession, filing_key FROM filings WHERE cik=?", (co["cik"],))}
    out: list[Point] = []
    for (start, end), by_tag in groups.items():
        tag = next(t for t in tags if t in by_tag)
        hist = by_tag[tag]
        first, last = hist[0], hist[-1]
        kind = fiscal.duration_kind(start, end)
        p = Point(f"F{last['fact_id']}", last["val"], unit, kind, start, end, fiscal.fiscal_year(end, co["fye"]),
                  fiscal.fiscal_quarter(end, co["fye"]), tag, last["form"] or "",
                  acc2key.get(last["accession"], last["accession"] or ""), last["filed_date"] or "")
        if abs(first["val"] - last["val"]) > 1e-9 * max(1.0, abs(last["val"])):
            p.restated_from = {"value": first["val"], "filed": first["filed_date"], "id": f"F{first['fact_id']}"}
        out.append(p)
    return out


def _derive_quarters(ctx: ToolContext, pts: list[Point], ticker: str, metric: str) -> list[Point]:
    """분기 단독 값이 없을 때 누적값의 차이로 계산: Q2 = 6M − Q1, Q3 = 9M − 6M, Q4 = FY − 9M."""
    direct = {(p.fy, p.q): p for p in pts if p.kind == "Q"}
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
                      derived_from=[hi.id, lo.id])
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
        d["note"] = "분기 단독 값이 보고되지 않아 누적값의 차이로 계산"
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
    pts = select(ctx, co["ticker"], metric, period_type)[:max(1, min(int(n_periods), 12))]
    if not pts:
        return {"company": co["ticker"], "metric": metric, "rows": [],
                "note": f"기준일 {ctx.as_of} 이전에 접수된 '{metric}' ({period_type}) 값이 없습니다. search 로 다른 태그를 찾거나, "
                        "없으면 '검증 불가'로 처리하세요."}
    out = {"company": co["ticker"], "metric": metric, "fiscal_year_end": co["fye"], "as_of": ctx.as_of,
           "rows": [_row(p) for p in pts]}
    if find_value:
        hits = value_matches(ctx, co["ticker"], metric, float(find_value))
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
        if prev is None or prev.value == 0:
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
            rows.append({"company": t, "role": "대상" if t == co["ticker"] else "peer",
                         "peer_basis": basis.get(t, "사용자 지정" if t != co["ticker"] else ""),
                         **(v or {"value": None, "note": "기준일 이전 값 없음"})})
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
