"""Семантика условий внутренних узлов и проверка путей по доменам признаков."""
from __future__ import annotations

import operator
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from .logic import PathState, _as_list, fmt_expr, is_number, validate_expr
from .models import (
    BranchCondition, Condition, CriterionCount, Expr, Junction, Negation, Node,
    ObservationCount, SourcedCriterion, Vocabulary,
)

Truth = Literal["true", "false", "unknown"]
COMPARISONS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le, "==": operator.eq}


def branch_formula(when: BranchCondition) -> Condition | None:
    if when == "else" or when == []:
        return None
    if isinstance(when, list):
        return when[0] if len(when) == 1 else Junction(kind="and", operands=when)
    return when


def count_bounds(formula: CriterionCount) -> tuple[int, int]:
    return formula.min_count or 0, len(formula.criteria) if formula.max_count is None else formula.max_count


def _criterion_key(formula: Condition) -> tuple:
    if isinstance(formula, Expr):
        if formula.op in ("is_true", "is_false"):
            values = ()
        elif is_number(formula.value):
            values = (Decimal(str(formula.value)),)
        else:
            values = tuple(sorted(set(_as_list(formula.value))))
        return ("atom", formula.var, formula.op, values)
    if isinstance(formula, Negation):
        return ("not", _criterion_key(formula.operand))
    if isinstance(formula, CriterionCount):
        return ("count", count_bounds(formula), frozenset(map(_criterion_key, formula.criteria)))
    if isinstance(formula, SourcedCriterion):
        return _criterion_key(formula.operand)
    if isinstance(formula, ObservationCount):
        where = _criterion_key(formula.where) if formula.where is not None else None
        return ("observations", formula.collection, formula.consecutive, formula.min_count, where)
    return (formula.kind, frozenset(map(_criterion_key, formula.operands)))


def validate_condition(formula: Condition, vocab: Vocabulary) -> str | None:
    if isinstance(formula, Expr):
        return validate_expr(formula, vocab)
    if isinstance(formula, (Negation, SourcedCriterion)):
        return validate_condition(formula.operand, vocab)
    if isinstance(formula, ObservationCount):
        if not any(collection.name == formula.collection for collection in vocab.collections):
            return f"неизвестная коллекция наблюдений {formula.collection}"
        return validate_condition(formula.where, vocab) if formula.where is not None else None
    items = formula.criteria if isinstance(formula, CriterionCount) else formula.operands
    for item in items:
        if error := validate_condition(item, vocab):
            return error
    if isinstance(formula, CriterionCount):
        lo, hi = count_bounds(formula)
        if (formula.min_count is None and formula.max_count is None) or not 0 <= lo <= hi <= len(items):
            return "для count укажите хотя бы одну границу и соблюдайте 0 ≤ min_count ≤ max_count ≤ число критериев"
        if len(set(map(_criterion_key, items))) != len(items):
            return "повторяющийся критерий в count"
    return None


def _format(formula: Condition, vocab: Vocabulary) -> str:
    if isinstance(formula, Expr):
        return fmt_expr(formula, vocab)
    if isinstance(formula, Negation):
        return f"НЕ ({_format(formula.operand, vocab)})"
    if isinstance(formula, SourcedCriterion):
        return f"{formula.code} {_format(formula.operand, vocab)}"
    if isinstance(formula, ObservationCount):
        collection = next((c.label for c in vocab.collections if c.name == formula.collection), formula.collection)
        order = " подряд" if formula.consecutive else ""
        where = f", где {_format(formula.where, vocab)}" if formula.where is not None else ""
        return f"{collection}: не менее {formula.min_count}{order}{where}"
    if isinstance(formula, CriterionCount):
        lo, hi = count_bounds(formula)
        items = ", ".join(_format(item, vocab) for item in formula.criteria)
        return f"{lo} ≤ ЧИСЛО({items}) ≤ {hi}"
    joiner = " И " if formula.kind == "and" else " ИЛИ "
    return "(" + joiner.join(_format(item, vocab) for item in formula.operands) + ")"


def format_branch(when: BranchCondition, vocab: Vocabulary) -> str:
    if when == "else":
        return "иначе"
    formula = branch_formula(when)
    return _format(formula, vocab) if formula is not None else "без условия"


@dataclass(frozen=True)
class Observations:
    rows: dict[str, dict]
    complete: bool


def _normalize_observations(value: object, vocab: Vocabulary) -> Observations:
    complete = True
    if isinstance(value, dict) and "items" in value and set(value) <= {"items", "complete"}:
        complete = value.get("complete", True)
        value = value["items"]
    if not isinstance(value, list) or type(complete) is not bool:
        raise ValueError("ожидается список наблюдений или объект с items и флагом complete")
    rows = {}
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
            raise ValueError("каждая запись наблюдения должна иметь непустой строковый id")
        identifier = item["id"]
        if identifier in rows:
            raise ValueError(f"повторяющийся id наблюдения {identifier}")
        try:
            rows[identifier] = normalize_facts({key: val for key, val in item.items() if key != "id"}, vocab)
        except ValueError as error:
            raise ValueError(f"{identifier}: {error}") from error
    return Observations(rows, complete)


def normalize_facts(facts: Mapping[str, object], vocab: Vocabulary) -> dict:
    normalized = {}
    collections = {collection.name for collection in vocab.collections}
    for name, value in facts.items():
        if name in collections:
            if value is not None:
                try:
                    normalized[name] = _normalize_observations(value, vocab)
                except ValueError as error:
                    raise ValueError(f"{name}: {error}") from error
            continue
        var = vocab.get(name)
        if var is None:
            raise ValueError(f"Неизвестный признак {name}")
        if value is None:
            continue
        if var.type == "number":
            if isinstance(value, dict):
                expected_units = {unit for unit in (var.unit, var.unit_uri) if unit}
                if set(value) != {"value", "unit"} or not isinstance(value["unit"], str) or value["unit"] not in expected_units:
                    raise ValueError(f"{name}: ожидается единица {var.unit or var.unit_uri or 'без единицы'}")
                value = value["value"]
            if not is_number(value):
                raise ValueError(f"{name}: ожидается конечное число")
            value = Decimal(str(value))
        elif var.type == "bool":
            if type(value) is not bool:
                raise ValueError(f"{name}: ожидается true или false")
        else:
            codes = {item.code for item in var.values}
            items = value if var.type == "set" else [value]
            if not isinstance(items, list) or any(not isinstance(item, str) or item not in codes for item in items):
                raise ValueError(f"{name}: ожидаются коды из словаря ({var.type})")
            if var.type == "set":
                value = set(items)
        normalized[name] = value
    return normalized


def observation_results(formula: ObservationCount, facts: Mapping[str, object]) -> tuple[bool, dict[str, Truth]]:
    collection = facts.get(formula.collection)
    if not isinstance(collection, Observations):
        return False, {}
    return collection.complete, {
        identifier: evaluate_condition(formula.where, row) if formula.where is not None else "true"
        for identifier, row in collection.rows.items()
    }


def _longest_run(results: list[Truth], allowed: set[Truth]) -> int:
    longest = length = 0
    for result in results:
        length = length + 1 if result in allowed else 0
        longest = max(longest, length)
    return longest


def evaluate_condition(formula: Condition, facts: Mapping[str, object]) -> Truth:
    """Вычисление проверенной формулы по нормализованным фактам одного случая."""
    if isinstance(formula, Expr):
        value = facts.get(formula.var)
        if value is None:
            return "unknown"
        if formula.op in ("is_true", "is_false"):
            result = value == (formula.op == "is_true")
        elif isinstance(value, Decimal):
            result = COMPARISONS[formula.op](value, Decimal(str(formula.value)))
        else:
            values = set(_as_list(formula.value))
            result = bool(value & values) if isinstance(value, set) else value in values
            if formula.op in ("!=", "not_in", "not_contains"):
                result = not result
        return "true" if result else "false"
    if isinstance(formula, Negation):
        result = evaluate_condition(formula.operand, facts)
        return {"true": "false", "false": "true", "unknown": "unknown"}[result]
    if isinstance(formula, SourcedCriterion):
        return evaluate_condition(formula.operand, facts)
    if isinstance(formula, ObservationCount):
        complete, by_id = observation_results(formula, facts)
        results = list(by_id.values())
        if formula.consecutive:
            confirmed = _longest_run(results, {"true"})
            possible = _longest_run(results, {"true", "unknown"})
        else:
            confirmed = results.count("true")
            possible = confirmed + results.count("unknown")
        if confirmed >= formula.min_count:
            return "true"
        return "false" if complete and possible < formula.min_count else "unknown"
    if isinstance(formula, Junction):
        decisive = "false" if formula.kind == "and" else "true"
        has_unknown = False
        for item in formula.operands:
            result = evaluate_condition(item, facts)
            if result == decisive:
                return decisive
            has_unknown |= result == "unknown"
        if has_unknown:
            return "unknown"
        return "true" if formula.kind == "and" else "false"
    results = [evaluate_condition(item, facts) for item in formula.criteria]
    true_count = results.count("true")
    possible_count = true_count + results.count("unknown")
    lo, hi = count_bounds(formula)
    if possible_count < lo or true_count > hi:
        return "false"
    return "true" if lo <= true_count and possible_count <= hi else "unknown"


def evaluate_decision(node: Node, vocab: Vocabulary, facts: Mapping[str, object]) -> dict:
    return select_branch(node, vocab, normalize_facts(facts, vocab))


def select_branch(node: Node, vocab: Vocabulary, normalized: Mapping[str, object]) -> dict:
    """Выбор ветви для уже нормализованного случая."""
    if node.type != "decision" or len(node.branches) < 2:
        raise ValueError("Ожидается внутренний узел с двумя или более ветвями")
    results: list[Truth] = []
    for index, branch in enumerate(node.branches, 1):
        if branch.when == "else":
            if index != len(node.branches):
                raise ValueError("Ветвь else должна быть последней")
            result = "false" if "true" in results else "unknown" if "unknown" in results else "true"
        else:
            formula = branch_formula(branch.when)
            error = validate_condition(formula, vocab) if formula is not None else "пустое условие"
            if error:
                raise ValueError(f"Ветвь {index}: {error}")
            result = evaluate_condition(formula, normalized)
        results.append(result)
    matches = [index for index, result in enumerate(results, 1) if result == "true"]
    selected = None
    if len(matches) > 1:
        status = "overlap"
    elif "unknown" in results:
        status = "unknown"
    elif matches:
        status, selected = "selected", matches[0]
    else:
        status = "no_match"
    return {"status": status, "selected": selected, "branches": [
        {"index": index, "label": branch.label, "result": result}
        for index, (branch, result) in enumerate(zip(node.branches, results), 1)
    ]}


def iter_node_paths(node: Node, path: str = "root") -> Iterator[tuple[str, Node]]:
    yield path, node
    for index, branch in enumerate(node.branches, 1):
        yield from iter_node_paths(branch.node, f"{path}/branches/{index}/target")
    if node.next is not None:
        yield from iter_node_paths(node.next, f"{path}/next")
    if node.on_unknown is not None:
        yield from iter_node_paths(node.on_unknown, f"{path}/unknown")


def _satisfy_all(terms: tuple[tuple[Condition, bool], ...], state: PathState) -> Iterator[PathState]:
    if not terms:
        yield state
        return
    formula, expected = terms[0]
    for candidate in _satisfy(formula, expected, state):
        yield from _satisfy_all(terms[1:], candidate)


def _satisfy_count(criteria: list[Condition], lo: int, hi: int, state: PathState, index: int = 0) -> Iterator[PathState]:
    remaining = len(criteria) - index
    if lo > remaining or hi < 0:
        return
    if lo <= 0 and hi >= remaining:
        yield state
        return
    for value in (True, False):
        for candidate in _satisfy(criteria[index], value, state):
            yield from _satisfy_count(criteria, lo - value, hi - value, candidate, index + 1)


def _satisfy(formula: Condition, expected: bool, state: PathState) -> Iterator[PathState]:
    if isinstance(formula, Expr):
        if not expected and formula.op == "==" and state.vocab.get(formula.var).type == "number":
            for op in ("<", ">"):
                yield from _satisfy(formula.model_copy(update={"op": op}), True, state)
            return
        candidate = state.with_exprs([formula]) if expected else state.with_negations([[formula]])
        if not candidate.empty_vars():
            yield candidate
    elif isinstance(formula, Negation):
        yield from _satisfy(formula.operand, not expected, state)
    elif isinstance(formula, SourcedCriterion):
        yield from _satisfy(formula.operand, expected, state)
    elif isinstance(formula, ObservationCount):
        # Доменный анализ скалярных признаков не описывает множество наблюдений.
        # Обе возможности остаются достижимыми до вычисления по данным случая.
        yield state
    elif isinstance(formula, Junction):
        if (formula.kind == "and") == expected:
            yield from _satisfy_all(tuple((item, expected) for item in formula.operands), state)
        else:
            for item in formula.operands:
                yield from _satisfy(item, expected, state)
    else:
        lo, hi = count_bounds(formula)
        if expected:
            yield from _satisfy_count(formula.criteria, lo, hi, state)
        else:
            yield from _satisfy_count(formula.criteria, 0, lo - 1, state)
            yield from _satisfy_count(formula.criteria, hi + 1, len(formula.criteria), state)


def _formula_vars(formula: Condition) -> set[str]:
    if isinstance(formula, Expr):
        return {formula.var}
    if isinstance(formula, (Negation, SourcedCriterion)):
        return _formula_vars(formula.operand)
    if isinstance(formula, ObservationCount):
        return set()
    if isinstance(formula, Junction):
        out: set[str] = set()
        for item in formula.operands:
            out |= _formula_vars(item)
        return out
    out = set()
    for item in formula.criteria:
        out |= _formula_vars(item)
    return out


def _expr_possible(expr: Expr, expected: bool, state: PathState) -> bool:
    d = state._domain(expr.var)
    if d is None:
        return True
    nd = d.apply(expr) if expected else d.negate_apply(expr)
    return nd is None or not nd.empty()


def _apply_expr(expr: Expr, expected: bool, state: PathState) -> PathState | None:
    d = state._domain(expr.var)
    if d is None:
        return state
    nd = d.apply(expr) if expected else d.negate_apply(expr)
    if nd is None:
        return state
    if nd.empty():
        return None
    doms = dict(state.domains)
    doms[expr.var] = nd
    return PathState(state.vocab, doms, state._var_index)


def _is_plain_expr(formula: Condition, expected: bool, vocab: Vocabulary) -> bool:
    if not isinstance(formula, Expr):
        return False
    if not expected and formula.op == "==":
        var = vocab.get(formula.var)
        if var is not None and var.type == "number":
            return False
    return True


def _flatten_conjunction(items: list[tuple[Condition, bool]], vocab: Vocabulary) -> tuple[list[tuple[Expr, bool]], list[tuple[str, object]]]:
    """Разделяет конъюнкцию на плоские литералы и ветвящиеся цели."""
    literals: list[tuple[Expr, bool]] = []
    branches: list[tuple[str, object]] = []
    stack = list(reversed(items))
    while stack:
        formula, expected = stack.pop()
        while isinstance(formula, (Negation, SourcedCriterion)):
            if isinstance(formula, Negation):
                expected = not expected
            formula = formula.operand
        if isinstance(formula, ObservationCount):
            continue
        if isinstance(formula, Expr):
            if _is_plain_expr(formula, expected, vocab):
                literals.append((formula, expected))
            else:
                alts = [(formula.model_copy(update={"op": "<"}), True), (formula.model_copy(update={"op": ">"}), True)]
                branches.append(("or", alts))
        elif isinstance(formula, Junction):
            if (formula.kind == "and") == expected:
                for item in reversed(formula.operands):
                    stack.append((item, expected))
            else:
                branches.append(("or", [(item, expected) for item in formula.operands]))
        else:
            branches.append(("count", (formula, expected)))
    return literals, branches


def _simplify_alt(formula: Condition, expected: bool, state: PathState) -> Literal["true", "false", "unknown"]:
    """Быстрая проверка одного дизъюнкта относительно текущего PathState."""
    literals, sub_branches = _flatten_conjunction([(formula, expected)], state.vocab)
    if not literals and not sub_branches:
        return "true"
    cur = state
    all_entailed = not sub_branches
    for expr, exp in literals:
        nxt = _apply_expr(expr, exp, cur)
        if nxt is None:
            return "false"
        if all_entailed and _expr_possible(expr, not exp, state):
            all_entailed = False
        cur = nxt
    if all_entailed:
        return "true"
    return "unknown"


def _branch_vars(branch: tuple[str, object]) -> set[str]:
    kind, payload = branch
    if kind == "or":
        out: set[str] = set()
        for f, _ in payload:
            out |= _formula_vars(f)
        return out
    formula, _ = payload
    return _formula_vars(formula)


def _split_components(branches: list[tuple[str, object]]) -> list[list[tuple[str, object]]]:
    if len(branches) <= 1:
        return [branches] if branches else []
    var_sets = [_branch_vars(b) for b in branches]
    var_to_idx: dict[str, list[int]] = {}
    for i, vs in enumerate(var_sets):
        for v in vs:
            var_to_idx.setdefault(v, []).append(i)
    seen = [False] * len(branches)
    components: list[list[tuple[str, object]]] = []
    for i in range(len(branches)):
        if seen[i]:
            continue
        comp_idx = [i]
        seen[i] = True
        head = 0
        while head < len(comp_idx):
            cur = comp_idx[head]
            head += 1
            for v in var_sets[cur]:
                for nxt in var_to_idx[v]:
                    if not seen[nxt]:
                        seen[nxt] = True
                        comp_idx.append(nxt)
        components.append([branches[idx] for idx in comp_idx])
    return components


def _is_feasible(items: list[tuple[Condition, bool]], state: PathState) -> bool:
    """DPLL-проверка выполнимости: unit propagation + разбиение на независимые компоненты."""
    queue = list(items)
    pending: list[tuple[str, object]] = []
    cur = state

    while True:
        # 1. Применяем все детерминированные конъюнктивные литералы.
        literals, new_branches = _flatten_conjunction(queue, cur.vocab)
        queue.clear()
        for expr, exp in literals:
            nxt = _apply_expr(expr, exp, cur)
            if nxt is None:
                return False
            cur = nxt
        pending.extend(new_branches)

        # 2. Упрощаем дизъюнкции и делаем unit propagation.
        next_pending: list[tuple[str, object]] = []
        propagated = False
        for kind, payload in pending:
            if kind != "or":
                next_pending.append((kind, payload))
                continue
            kept: list[tuple[Condition, bool]] = []
            already_true = False
            for alt_f, alt_exp in payload:
                status = _simplify_alt(alt_f, alt_exp, cur)
                if status == "true":
                    already_true = True
                    break
                if status == "unknown":
                    kept.append((alt_f, alt_exp))
            if already_true:
                continue
            if not kept:
                return False
            if len(kept) == 1:
                queue.append(kept[0])
                propagated = True
            else:
                next_pending.append(("or", kept))
        pending = next_pending
        if not propagated:
            break

    if not pending:
        return True

    # 3. Независимые компоненты по переменным решаются по отдельности (без перемножения).
    for comp in _split_components(pending):
        if not _solve_component(comp, cur):
            return False
    return True


def _solve_component(comp: list[tuple[str, object]], state: PathState) -> bool:
    if not comp:
        return True
    if len(comp) == 1 and comp[0][0] == "or":
        for alt_f, alt_exp in comp[0][1]:
            if _is_feasible([(alt_f, alt_exp)], state):
                return True
        return False

    # Если один и тот же направленный литерал встречается в нескольких клаузах компоненты,
    # бинарное DPLL-ветвление с приоритетом самой частой полярности (best_exp первой!)
    # сразу удовлетворяет все эти клаузы на первом шаге и мгновенно находит SAT.
    lit_counts: dict[tuple, tuple[int, Expr, bool]] = {}
    for kind, payload in comp:
        if kind != "or":
            continue
        seen_in_clause: set[tuple] = set()
        for alt_f, alt_exp in payload:
            lits, _ = _flatten_conjunction([(alt_f, alt_exp)], state.vocab)
            for expr, exp in lits:
                if (
                    _is_plain_expr(expr, True, state.vocab)
                    and _is_plain_expr(expr, False, state.vocab)
                    and _expr_possible(expr, True, state)
                    and _expr_possible(expr, False, state)
                ):
                    key = (_criterion_key(expr), exp)
                    if key not in seen_in_clause:
                        seen_in_clause.add(key)
                        prev = lit_counts.get(key)
                        lit_counts[key] = ((prev[0] + 1) if prev else 1, expr, exp)

    def _to_item(rk: str, rp: object) -> tuple[Condition, bool]:
        if rk == "or":
            return (Junction(kind="or", operands=[
                f if exp else Negation(kind="not", operand=f) for f, exp in rp
            ]), True)
        return rp

    if lit_counts:
        best_count, best_expr, best_exp = max(lit_counts.values(), key=lambda x: x[0])
        if best_count >= 2:
            all_items = [_to_item(rk, rp) for rk, rp in comp]
            if _is_feasible([(best_expr, best_exp), *all_items], state):
                return True
            return _is_feasible([(best_expr, not best_exp), *all_items], state)

    # MRV: выбираем ветвление с наименьшим числом альтернатив.
    best_i = min(
        range(len(comp)),
        key=lambda i: len(comp[i][1]) if comp[i][0] == "or" else 1000,
    )
    kind, payload = comp[best_i]
    rest_items = [_to_item(rk, rp) for i, (rk, rp) in enumerate(comp) if i != best_i]

    if kind == "or":
        cur_state = state
        for alt_f, alt_exp in payload:
            if _is_feasible([(alt_f, alt_exp), *rest_items], cur_state):
                return True
            # Если альтернатива — простой литерал, фиксируем её отрицание для следующих ветвей.
            if _is_plain_expr(alt_f, not alt_exp, cur_state.vocab):
                nxt = _apply_expr(alt_f, not alt_exp, cur_state)
                if nxt is None:
                    return False
                cur_state = nxt
        return False

    formula, expected = payload
    for cand in _satisfy(formula, expected, state):
        if _is_feasible(rest_items, cand):
            return True
    return False


@dataclass(frozen=True)
class ConditionPath:
    vocab: Vocabulary
    terms: tuple[tuple[Condition, bool], ...] = ()

    def require(self, formula: Condition, expected: bool = True) -> ConditionPath:
        return ConditionPath(self.vocab, (*self.terms, (formula, expected)))

    def feasible(self) -> bool:
        return _is_feasible(list(self.terms), PathState(self.vocab))

    def contradicts(self, formula: Condition) -> bool:
        return validate_condition(formula, self.vocab) is None and not self.require(formula).feasible()

    def entails(self, formula: Condition) -> bool:
        return validate_condition(formula, self.vocab) is None and not self.require(formula, False).feasible()
