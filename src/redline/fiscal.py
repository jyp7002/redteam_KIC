"""회계연도·기간 라벨. XBRL 의 fy/fp 필드는 '그 값이 실린 보고서'의 연도라서 쓰지 않고, 기간의 시작·종료일로 직접 계산합니다."""
from __future__ import annotations

from datetime import date, timedelta


def to_date(s: str | date) -> date:
    return s if isinstance(s, date) else date.fromisoformat(s[:10])


def fye_date(year: int, mmdd: str) -> date:
    m, d = int(mmdd[:2]), int(mmdd[2:])
    if m == 1 and d <= 14:      # 52/53주 회계로 1월 첫 주에 끝나는 기업은 12월 결산으로 봅니다 (2025-12-28 종료 = FY2025)
        m, d = 12, 31
    while True:
        try:
            return date(year, m, d)
        except ValueError:
            d -= 1


def fiscal_year(end: str | date, fye: str) -> int:
    """기간 종료일이 속한 회계연도 (회계연도가 끝나는 해 기준, 52/53주 회계의 ±2주 편차 허용)."""
    e = to_date(end)
    for y in (e.year - 1, e.year, e.year + 1):
        if e <= fye_date(y, fye) + timedelta(days=14):
            return y
    return e.year + 1


def fiscal_quarter(end: str | date, fye: str) -> int:
    e = to_date(end)
    fy_end = fye_date(fiscal_year(e, fye), fye)
    back = round((fy_end - e).days / 91.31)
    return min(4, max(1, 4 - back))


def duration_kind(start: str | date | None, end: str | date) -> str:
    """instant | Q | 6M | 9M | FY | other"""
    if not start:
        return "instant"
    days = (to_date(end) - to_date(start)).days + 1
    if 80 <= days <= 100:
        return "Q"
    if 170 <= days <= 190:
        return "6M"
    if 260 <= days <= 285:
        return "9M"
    if 350 <= days <= 380:
        return "FY"
    return "other"


def period_label(start: str | None, end: str, fye: str) -> str:
    kind = duration_kind(start, end)
    fy = fiscal_year(end, fye)
    q = fiscal_quarter(end, fye)
    if kind == "FY":
        return f"FY{fy}"
    if kind == "Q":
        return f"FY{fy} Q{q}"
    if kind in ("6M", "9M"):
        return f"FY{fy} {kind} YTD"
    if kind == "instant":
        return f"FY{fy} 말" if q == 4 else f"FY{fy} Q{q} 말"
    return f"{start}~{end}"


def filing_label(form: str, report_date: str, fye: str) -> str:
    base = form.split("/")[0]
    if base == "10-K":
        return f"FY{fiscal_year(report_date, fye)}"
    if base == "10-Q":
        return f"FY{fiscal_year(report_date, fye)}Q{fiscal_quarter(report_date, fye)}"
    return report_date.replace("-", "")
