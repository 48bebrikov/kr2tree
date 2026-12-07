"""Логика выражений над переменными пациента: проверка, домены значений, совместимость."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal

from .models import Expr, Variable, Vocabulary

OPS_BY_TYPE = {
    "bool": {"is_true", "is_false"},
    "enum": {"==", "!=", "in", "not_in"},
    "number": {">", ">=", "<", "<=", "=="},
    "set": {"contains", "not_contains"},
}


def _as_list(value) -> list:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple, set)) else [value]


def validate_expr(expr: Expr, vocab: Vocabulary) -> str | None:
    var = vocab.get(expr.var)
    if var is None:
        return f"неизвестная переменная {expr.var}"
    if expr.op not in OPS_BY_TYPE[var.type]:
        return f"оператор {expr.op} недопустим для {var.name} ({var.type})"
    if var.type in ("enum", "set"):
        codes = {v.code for v in var.values}
        bad = [c for c in _as_list(expr.value) if not isinstance(c, str) or c not in codes]
        if bad or not _as_list(expr.value):
            return f"{var.name}: неизвестные значения {bad or expr.value}"
    if var.type == "number" and not is_number(expr.value):
        return f"{var.name}: ожидается число, получено {expr.value!r}"
    return None


def is_number(value) -> bool:
    return (type(value) is int or type(value) is float and math.isfinite(value)
            or isinstance(value, Decimal) and value.is_finite())


def fmt_expr(expr: Expr, vocab: Vocabulary | None = None) -> str:
    var = vocab.get(expr.var) if vocab else None
    name = var.label if var else expr.var
    labels = {v.code: v.label for v in var.values} if var else {}
    vals = ", ".join(labels.get(str(c), str(c)) for c in _as_list(expr.value))
    return {
        "is_true": f"{name}",
        "is_false": f"НЕТ: {name}",
        "==": f"{name} = {vals}",
        "!=": f"{name} ≠ {vals}",
        "in": f"{name} ∈ {{{vals}}}",
        "not_in": f"{name} ∉ {{{vals}}}",
        "contains": f"{name} ∋ {vals}",
        "not_contains": f"{name} ∌ {vals}",
    }.get(expr.op, f"{name} {expr.op} {vals}")


# ---------- домены значений вдоль пути дерева ----------


@dataclass
class Domain:
    var: Variable
    allowed: set | None = None  # enum, bool
    lo: float | Decimal = -math.inf
    lo_incl: bool = True
    hi: float | Decimal = math.inf
    hi_incl: bool = True
    must: set = field(default_factory=set)  # set: содержит все эти значения
    must_not: set = field(default_factory=set)
    any_of: list[set] = field(default_factory=list)  # set: в каждой группе - хотя бы одно значение

    @classmethod
    def full(cls, var: Variable) -> "Domain":
        if var.type == "enum":
            return cls(var, allowed={v.code for v in var.values})
        if var.type == "bool":
            return cls(var, allowed={True, False})
        return cls(var)

    def copy(self) -> "Domain":
        return Domain(self.var, None if self.allowed is None else set(self.allowed), self.lo, self.lo_incl,
                      self.hi, self.hi_incl, set(self.must), set(self.must_not), [set(g) for g in self.any_of])

    def empty(self) -> bool:
        if self.allowed is not None and not self.allowed:
            return True
        if self.var.type == "number":
            return self.lo > self.hi or (self.lo == self.hi and not (self.lo_incl and self.hi_incl))
        if self.var.type == "set":
            if self.must & self.must_not:
                return True
            if any(not (group - self.must_not) for group in self.any_of):
                return True
        return False

    def _apply_op(self, op: str, value) -> "Domain":
        d = self.copy()
        t = self.var.type
        if t == "bool":
            d.allowed &= {op == "is_true"}
        elif t == "enum":
            vals = set(_as_list(value))
            if op in ("==", "in"):
                d.allowed &= vals
            else:
                d.allowed -= vals
        elif t == "number":
            v = Decimal(str(value))
            if op in (">", ">="):
                if v > d.lo or (v == d.lo and op == ">"):
                    d.lo, d.lo_incl = v, op == ">="
            elif op in ("<", "<="):
                if v < d.hi or (v == d.hi and op == "<"):
                    d.hi, d.hi_incl = v, op == "<="
            elif op == "==":
                if v > d.lo:
                    d.lo, d.lo_incl = v, True
                if v < d.hi:
                    d.hi, d.hi_incl = v, True
        elif t == "set":
            vals = set(_as_list(value))
            # несколько значений у contains - «хотя бы одно» (тошнота и/или рвота, любой из симптомов)
            if op == "contains":
                if len(vals) <= 1:
                    d.must |= vals
                else:
                    d.any_of.append(vals)
            elif op == "not_contains":
                d.must_not |= vals
        return d

    def apply(self, expr: Expr) -> "Domain":
        return self._apply_op(expr.op, expr.value)

    def negate_apply(self, expr: Expr) -> "Domain | None":
        """Домен при ложности expr; None, если отрицание не представимо."""
        if self.var.type == "number" and expr.op == "==":
            return None
        neg = {"is_true": "is_false", "is_false": "is_true", "==": "!=", "!=": "==", "in": "not_in",
               "not_in": "in", ">": "<=", ">=": "<", "<": ">=", "<=": ">", "contains": "not_contains",
               "not_contains": "contains"}
        nop = neg.get(expr.op)
        if nop is None:
            return None
        if expr.op == "not_contains" and len(_as_list(expr.value)) > 1:
            d = self.copy()
            d.any_of.append(set(_as_list(expr.value)))
            return d
        return self._apply_op(nop, expr.value)


class PathState:
    """Ограничения на переменные, накопленные по пути от корня."""

    def __init__(self, vocab: Vocabulary, domains: dict[str, Domain] | None = None,
                 var_index: dict[str, Variable] | None = None):
        self.vocab = vocab
        self.domains = domains or {}
        self._var_index = var_index if var_index is not None else {v.name: v for v in vocab.variables}

    def _domain(self, var: str) -> Domain | None:
        if var in self.domains:
            return self.domains[var]
        v = self._var_index.get(var)
        return Domain.full(v) if v else None

    def with_exprs(self, exprs: list[Expr]) -> "PathState":
        doms = dict(self.domains)
        for e in exprs:
            d = (doms.get(e.var) or self._domain(e.var))
            if d is not None:
                doms[e.var] = d.apply(e)
        return PathState(self.vocab, doms, self._var_index)

    def with_negations(self, sibling_whens: list[list[Expr]]) -> "PathState":
        doms = dict(self.domains)
        for exprs in sibling_whens:
            if len(exprs) != 1:
                continue
            e = exprs[0]
            d = doms.get(e.var) or self._domain(e.var)
            if d is None:
                continue
            nd = d.negate_apply(e)
            if nd is not None:
                doms[e.var] = nd
        return PathState(self.vocab, doms, self._var_index)

    def contradicts(self, expr: Expr) -> bool:
        d = self.domains.get(expr.var)
        return d is not None and d.apply(expr).empty()

    def entails(self, expr: Expr) -> bool:
        d = self.domains.get(expr.var)
        if d is None:
            return False
        nd = d.negate_apply(expr)
        return nd is not None and nd.empty()

    def empty_vars(self) -> list[str]:
        return [v for v, d in self.domains.items() if d.empty()]
