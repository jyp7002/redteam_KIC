"""calc — 허용된 수식만 실행하는 계산기. LLM 은 암산하지 않고 이 도구에 피연산자 ID 와 수식을 넘깁니다.

강제 규칙 (어기면 결과 없이 중단):
- 더하기·빼기·증감률: 단위와 기간 길이(FY/분기/시점)가 같아야 함
- 나누기: 기간 길이가 다른 두 흐름값(예: 분기 ÷ 연간)은 불가, 통화가 다르면 불가
- 피연산자가 공시 수치라면 기준일 이전에 접수된 값이어야 함
임의 코드 실행은 없습니다. ast 로 파싱해 사칙연산과 아래 함수만 허용합니다.
"""
from __future__ import annotations

import ast
import math

from .context import ToolContext, ToolError, Val
from .facts import fmt_num

SCALE = {"USD_thousands": ("USD", 1e3), "USD_millions": ("USD", 1e6), "USD_billions": ("USD", 1e9),
         "shares_millions": ("shares", 1e6), "shares_billions": ("shares", 1e9)}
SCALARS = {"", "ratio", "count", "years", "x"}
LITERAL_UNITS = ["USD", "USD_thousands", "USD_millions", "USD_billions", "percent", "pp", "ratio", "shares",
                 "shares_millions", "USD/shares", "count", "years"]
CURRENCIES = {"USD", "EUR", "JPY", "GBP", "CNY", "KRW", "CHF", "CAD"}
FUNCS = ("pct_change", "diff", "pp_diff", "ratio", "pct_of", "cagr", "sum", "avg", "min", "max", "abs")
MAX_NODES = 60


def resolve_operand(ctx: ToolContext, op: dict) -> Val:
    ref = (op.get("ref") or "").strip()
    name = op["name"]
    if not ref:
        unit = op.get("unit") or "ratio"
        if unit not in LITERAL_UNITS:
            raise ToolError(f"피연산자 '{name}': 단위 '{unit}' 는 허용 목록에 없습니다 ({', '.join(LITERAL_UNITS)}).")
        base, mult = SCALE.get(unit, (unit, 1.0))
        return Val(float(op["value"]) * mult, base, None, label=op.get("note") or "직접 입력", ref="literal")
    if ref[0] == "F" and ref[1:].isdigit():
        r = ctx.con.execute("SELECT f.*, c.ticker, c.fye FROM facts f JOIN companies c ON c.cik=f.cik WHERE fact_id=?",
                            (int(ref[1:]),)).fetchone()
        if r is None:
            raise ToolError(f"피연산자 '{name}': {ref} 는 존재하지 않는 수치 ID 입니다. xbrl_facts 결과의 id 를 쓰세요.")
        if r["filed_date"] > ctx.as_of:
            raise ToolError(f"피연산자 '{name}': {ref} 는 기준일({ctx.as_of}) 이후({r['filed_date']})에 접수된 값이라 쓸 수 없습니다.")
        from .. import fiscal
        kind = fiscal.duration_kind(r["start_date"], r["end_date"])
        return Val(r["val"], r["unit"], kind, r["start_date"], r["end_date"],
                   f"{r['ticker']} {r['concept']} {fiscal.period_label(r['start_date'], r['end_date'], r['fye'])}",
                   ref, r["ticker"], {"filed": r["filed_date"], "accession": r["accession"]})
    if ref[0] == "D":
        v = ctx.derived.get(ref)
        if v is None:
            raise ToolError(f"피연산자 '{name}': {ref} 는 이번 실행에서 만들어진 계산값이 아닙니다.")
        return v
    if ref[0] == "K":
        k = ctx.calcs.get(ref)
        if k is None:
            raise ToolError(f"피연산자 '{name}': {ref} 는 이번 실행의 calc 결과가 아닙니다.")
        return Val(k["result"], k["unit"], k.get("kind"), None, k.get("end"), k.get("label", ""), ref)
    raise ToolError(f"피연산자 '{name}': ref '{ref}' 형식을 알 수 없습니다 (F123, D4, K2 또는 빈 문자열).")


def _same(a: Val, b: Val, what: str):
    if a.unit != b.unit:
        raise ToolError(f"단위 불일치로 계산 중단 ({what}): '{a.label or a.ref}' 는 {a.unit}, '{b.label or b.ref}' 는 {b.unit}.")
    if a.kind and b.kind and a.kind != b.kind:
        raise ToolError(f"기간 불일치로 계산 중단 ({what}): '{a.label or a.ref}' 는 {a.kind}, '{b.label or b.ref}' 는 {b.kind}. "
                        "같은 길이의 기간끼리 비교하세요 (분기↔분기, 연간↔연간).")


def _div_check(a: Val, b: Val):
    flows = {"Q", "6M", "9M", "FY", "other"}
    if a.kind in flows and b.kind in flows and a.kind != b.kind:
        raise ToolError(f"기간 불일치로 계산 중단 (나누기): {a.kind} ÷ {b.kind}. 길이가 같은 기간의 값을 쓰세요.")
    ca, cb = a.unit.split("/")[0], b.unit.split("/")[0]
    if ca in CURRENCIES and cb in CURRENCIES and ca != cb:
        raise ToolError(f"통화 불일치로 계산 중단: {ca} 와 {cb}. 환산 없이 계산할 수 없습니다.")


def _merge_kind(a: Val, b: Val) -> str | None:
    return a.kind or b.kind


class _Eval:
    def __init__(self, env: dict[str, Val]):
        self.env = env
        self.n = 0

    def run(self, node) -> Val:
        self.n += 1
        if self.n > MAX_NODES:
            raise ToolError("수식이 너무 깁니다.")
        if isinstance(node, ast.Expression):
            return self.run(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return Val(float(node.value), "", None, label=str(node.value), ref="const")
        if isinstance(node, ast.Name):
            if node.id not in self.env:
                raise ToolError(f"수식의 '{node.id}' 는 operands 에 없습니다.")
            return self.env[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            v = self.run(node.operand)
            return Val(-v.value if isinstance(node.op, ast.USub) else v.value, v.unit, v.kind, v.start, v.end, v.label, v.ref)
        if isinstance(node, ast.BinOp):
            a, b = self.run(node.left), self.run(node.right)
            if isinstance(node.op, (ast.Add, ast.Sub)):
                if a.ref == "const" or b.ref == "const":
                    other = b if a.ref == "const" else a
                    if other.unit not in SCALARS | {"percent", "pp"}:
                        raise ToolError(f"단위 불일치로 계산 중단: 단위 없는 상수를 {other.unit} 값에 더하거나 뺄 수 없습니다.")
                    unit, kind = other.unit, other.kind
                else:
                    _same(a, b, "더하기·빼기")
                    unit, kind = a.unit, _merge_kind(a, b)
                val = a.value + b.value if isinstance(node.op, ast.Add) else a.value - b.value
                return Val(val, unit, kind, end=a.end or b.end)
            if isinstance(node.op, ast.Mult):
                unit = b.unit if a.unit in SCALARS else a.unit if b.unit in SCALARS else f"{a.unit}*{b.unit}"
                return Val(a.value * b.value, unit, _merge_kind(a, b), end=a.end or b.end)
            if isinstance(node.op, ast.Div):
                if b.value == 0:
                    raise ToolError("0 으로 나눌 수 없습니다.")
                _div_check(a, b)
                unit = "ratio" if a.unit == b.unit else a.unit if b.unit in SCALARS else \
                    f"1/{b.unit}" if a.unit in SCALARS else f"{a.unit}/{b.unit}"
                return Val(a.value / b.value, unit, None if a.unit == b.unit else _merge_kind(a, b), end=a.end or b.end)
            raise ToolError("허용되지 않는 연산자입니다 (+, -, *, / 만 가능).")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            fn = node.func.id
            if fn not in FUNCS:
                raise ToolError(f"허용되지 않는 함수 '{fn}'. 사용 가능: {', '.join(FUNCS)}")
            args = [self.run(a) for a in node.args]
            return self.call(fn, args)
        raise ToolError("허용되지 않는 수식 요소입니다. 이름, 숫자, 사칙연산, 허용 함수만 쓸 수 있습니다.")

    def call(self, fn: str, a: list[Val]) -> Val:
        def need(n):
            if len(a) != n:
                raise ToolError(f"{fn} 는 인수 {n}개가 필요합니다.")
        if fn == "pct_change":
            need(2)
            _same(a[0], a[1], "증감률")
            if a[1].value == 0:
                raise ToolError("기준값이 0 이라 증감률을 계산할 수 없습니다.")
            if a[1].value < 0:
                raise ToolError("기준값이 음수(손실)라 증감률이 의미를 갖지 않습니다. 손실 규모의 변화는 pct_change(abs(a), abs(b)) 로, "
                                "금액 변화는 diff 로 계산하세요. 부호가 바뀐 경우(흑자 전환 등)는 증감률 대신 두 값을 그대로 제시하세요.")
            if a[0].end and a[0].end == a[1].end and a[0].ref != a[1].ref and a[0].company == a[1].company:
                raise ToolError("기간 불일치로 계산 중단 (증감률): 두 값의 기간 종료일이 같습니다. 서로 다른 기간을 비교하세요.")
            return Val((a[0].value - a[1].value) / abs(a[1].value) * 100, "percent", None, end=a[0].end)
        if fn == "diff":
            need(2)
            _same(a[0], a[1], "차이")
            return Val(a[0].value - a[1].value, a[0].unit, _merge_kind(a[0], a[1]), end=a[0].end)
        if fn == "pp_diff":
            need(2)
            if a[0].unit != "percent" or a[1].unit != "percent":
                raise ToolError("pp_diff 는 percent 값 두 개의 차이(%p)를 구합니다.")
            return Val(a[0].value - a[1].value, "pp", None, end=a[0].end)
        if fn in ("ratio", "pct_of"):
            need(2)
            if a[1].value == 0:
                raise ToolError("0 으로 나눌 수 없습니다.")
            _div_check(a[0], a[1])
            if fn == "pct_of":
                if a[0].unit != a[1].unit:
                    raise ToolError(f"단위 불일치로 계산 중단 (비중): {a[0].unit} 와 {a[1].unit}.")
                if a[0].end and a[1].end and abs((_d(a[0].end) - _d(a[1].end)).days) > 10 and a[0].company == a[1].company:
                    raise ToolError(f"기간 불일치로 계산 중단 (비중): 분자({a[0].end})와 분모({a[1].end})의 기간이 다릅니다.")
                return Val(a[0].value / a[1].value * 100, "percent", None, end=a[0].end)
            unit = "ratio" if a[0].unit == a[1].unit else f"{a[0].unit}/{a[1].unit}"
            return Val(a[0].value / a[1].value, unit, None, end=a[0].end)
        if fn == "cagr":
            need(3)
            _same(a[0], a[1], "연평균 성장률")
            if a[1].value <= 0 or a[0].value <= 0 or a[2].value <= 0:
                raise ToolError("cagr 은 양수 값과 양수 기간(년)이 필요합니다.")
            return Val((math.pow(a[0].value / a[1].value, 1 / a[2].value) - 1) * 100, "percent", None, end=a[0].end)
        if fn == "abs":
            need(1)
            return Val(abs(a[0].value), a[0].unit, a[0].kind, end=a[0].end)
        if not a:
            raise ToolError(f"{fn} 는 인수가 하나 이상 필요합니다.")
        for x in a[1:]:
            _same(a[0], x, fn)
        vals = [x.value for x in a]
        v = {"sum": sum(vals), "avg": sum(vals) / len(vals), "min": min(vals), "max": max(vals)}[fn]
        return Val(v, a[0].unit, a[0].kind, end=a[0].end)


def _d(s: str):
    from datetime import date
    return date.fromisoformat(s[:10])


def calc(ctx: ToolContext, label: str, expression: str, operands: list[dict]) -> dict:
    env: dict[str, Val] = {}
    table = []
    for op in operands:
        name = op.get("name", "")
        if not name.isidentifier():
            raise ToolError(f"피연산자 이름 '{name}' 은 영문자·숫자·밑줄로 된 식별자여야 합니다.")
        v = resolve_operand(ctx, op)
        env[name] = v
        table.append({"name": name, "ref": v.ref, "value": v.value, "unit": v.unit, "period": v.kind or "",
                      "end": v.end or "", "what": v.label})
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as e:
        raise ToolError(f"수식을 해석할 수 없습니다: {e.msg}") from None
    res = _Eval(env).run(tree)
    if not math.isfinite(res.value):
        raise ToolError("계산 결과가 유한한 수가 아닙니다.")
    shown = expression
    for name in sorted(env, key=len, reverse=True):
        shown = _replace_name(shown, name, fmt_num(env[name].value, env[name].unit))
    kid = ctx.new_id("K", ctx.calcs)
    out = {"calc_id": kid, "label": label, "expression": expression, "result": round(res.value, 6), "unit": res.unit,
           "steps": f"{shown} = {fmt_num(res.value, res.unit)}" + (f" {res.unit}" if res.unit not in ("USD", "") else ""),
           "operands": table, "checks": "단위·기간·통화·기준일 검사 통과"}
    ctx.calcs[kid] = {**out, "kind": res.kind, "end": res.end}
    return out


def _replace_name(expr: str, name: str, value: str) -> str:
    import re
    return re.sub(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_(])", value, expr)
