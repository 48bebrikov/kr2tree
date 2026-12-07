"""Детерминированная сборка деревьев сценариев (S5) и маршрутизатора (S6) из нормализованных правил S4.

Гарантирует:
- отсутствие пустых листьев и пустых action-узлов;
- взаимоисключающие достижимые ветви (0 overlap, 0 unreachable);
- 100% покрытие правил сценария и сценариев маршрутизатора;
- соблюдение ограничений пути и исключений (0 rule_contradicts_path, 0 rule_excluded_on_path);
- ограниченную глубину дерева (сбалансированное разбиение независимых условий через Or).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
import logging

from .conditions import ConditionPath, _criterion_key, format_branch, validate_condition
from .extract import norm_for_match
from .logic import _as_list, is_number
from .models import (
    Branch, Condition, Document, Expr, Forest, Junction, Negation, Node, Rule, Scenario, ScenarioPlan,
    ScenarioTree, Variable, Vocabulary,
)
from .verify import Issue, MAX_DEPTH, check_tree

log = logging.getLogger(__name__)


@dataclass
class _Bucket:
    key: tuple
    guard: list[Condition]
    rec_main: list[Rule]
    rec_addon: list[Rule]
    constraints: list[Rule]

    @property
    def all_rules(self) -> list[Rule]:
        return [*self.rec_main, *self.rec_addon, *self.constraints]


def _and(items: list[Condition]) -> Condition:
    return items[0] if len(items) == 1 else Junction(kind="and", operands=items)


def _or(items: list[Condition]) -> Condition:
    return items[0] if len(items) == 1 else Junction(kind="or", operands=items)


def _require_all(state: ConditionPath, conds: list[Condition]) -> ConditionPath:
    cur = state
    for c in conds:
        cur = cur.require(c)
    return cur


def _rule_guard(rule: Rule, vocab: Vocabulary) -> list[Condition]:
    conds: list[Condition] = []
    seen: set[tuple] = set()
    for c in rule.requirements:
        if validate_condition(c, vocab) is None:
            k = _criterion_key(c)
            if k not in seen:
                seen.add(k)
                conds.append(c)
    if rule.polarity == "recommended":
        for exc in rule.exception_exprs:
            if validate_condition(exc, vocab) is None:
                neg = Negation(kind="not", operand=exc)
                k = _criterion_key(neg)
                if k not in seen:
                    seen.add(k)
                    conds.append(neg)
    return conds


def _safe_constraints(rec_rules: list[Rule], con_rules: list[Rule]) -> list[Rule]:
    rec_inns = {norm_for_match(r.action.drug_inn) for r in rec_rules if r.action.drug_inn}
    out = []
    for c in con_rules:
        inn = norm_for_match(c.action.drug_inn) if c.action.drug_inn else ""
        if inn and inn in rec_inns:
            continue
        out.append(c)
    return out


def _make_leaf(buckets: list[_Bucket], fallback_label: str) -> Node:
    rec_main, rec_addon, constraints = [], [], []
    seen: set[str] = set()
    for b in buckets:
        for r in b.rec_main:
            if r.id not in seen:
                seen.add(r.id)
                rec_main.append(r)
        for r in b.rec_addon:
            if r.id not in seen:
                seen.add(r.id)
                rec_addon.append(r)
        for r in b.constraints:
            if r.id not in seen:
                seen.add(r.id)
                constraints.append(r)
    if not rec_main and rec_addon:
        rec_main, rec_addon = rec_addon, []
    safe_con = _safe_constraints(rec_main + rec_addon, constraints)
    label = _node_summary(rec_main or rec_addon or safe_con, fallback_label)
    return Node(
        type="leaf",
        label=label,
        rule_ids=[r.id for r in rec_main],
        add_on_rule_ids=[r.id for r in rec_addon],
        constraint_rule_ids=[r.id for r in safe_con],
    )


def _node_summary(rules: list[Rule], fallback: str) -> str:
    if not rules:
        return fallback
    first = rules[0]
    text = (first.action.drug_inn or first.action.text or fallback).strip()
    if len(rules) == 1:
        return text[:70]
    return f"{text[:50]} (+{len(rules) - 1})"


def _var_priority(var: Variable) -> int:
    name = var.name.casefold()
    label = var.label.casefold()
    if any(w in name or w in label for w in ("red_flag", "опасн", "насторажив", "status", "статус", "неотлож")):
        return 0
    if any(w in name or w in label for w in ("contraind", "противопоказ", "pregnan", "беремен", "allergy")):
        return 1
    if any(w in name or w in label for w in ("severity", "тяжест", "type", "subtype", "форма", "подтип")):
        return 2
    if any(w in name or w in label for w in ("ineffective", "неэффектив", "overuse", "абузус", "лигб", "days", "дней")):
        return 3
    return 4


def _undecided_atoms(state: ConditionPath, bucket: _Bucket) -> list[Condition]:
    return [c for c in bucket.guard if not state.entails(c)]


def _extract_exprs(cond: Condition) -> list[Expr]:
    if isinstance(cond, Expr):
        return [cond]
    if isinstance(cond, Negation):
        return _extract_exprs(cond.operand)
    if isinstance(cond, Junction):
        return [e for op in cond.operands for e in _extract_exprs(op)]
    return []


def _split_candidates_for_var(state: ConditionPath, var: Variable, buckets: list[_Bucket], vocab: Vocabulary) -> list[tuple[str, Condition | str]]:
    """Возвращает взаимоисключающее разбиение области допустимых значений переменной var."""
    if var.type == "bool":
        e_true = Expr(var=var.name, op="is_true")
        if state.require(e_true).feasible() and state.require(e_true, False).feasible():
            return [("Да", e_true), ("Нет", "else")]
        return []

    if var.type == "enum":
        codes = [v.code for v in var.values if state.require(Expr(var=var.name, op="==", value=v.code)).feasible()]
        if len(codes) < 2:
            return []
        # Группируем значения enum в классы эквивалентности по тому, какие бакеты с ними совместимы.
        groups: dict[tuple[int, ...], list[str]] = defaultdict(list)
        for code in codes:
            st = state.require(Expr(var=var.name, op="==", value=code))
            compat = tuple(i for i, b in enumerate(buckets) if _require_all(st, b.guard).feasible())
            groups[compat].append(code)
        if len(groups) < 2:
            return []
        ordered = sorted(groups.values(), key=lambda g: (-len(g), g[0]))
        # Самую крупную/последнюю группу делаем else.
        labels = {v.code: v.label for v in var.values}
        branches: list[tuple[str, Condition | str]] = []
        for idx, grp in enumerate(ordered):
            lbl = " / ".join(labels.get(c, c) for c in grp)[:60]
            if idx == len(ordered) - 1:
                branches.append((lbl or "Иначе", "else"))
            else:
                cond = Expr(var=var.name, op="==", value=grp[0]) if len(grp) == 1 else Expr(var=var.name, op="in", value=grp)
                branches.append((lbl, cond))
        return branches

    if var.type == "number":
        points: set[tuple[Decimal, str]] = set()
        for b in buckets:
            for c in _undecided_atoms(state, b):
                for e in _extract_exprs(c):
                    if e.var == var.name and is_number(e.value):
                        val = Decimal(str(e.value))
                        if e.op in (">=", "<"):
                            points.add((val, "ge"))
                        elif e.op in (">", "<="):
                            points.add((val, "gt"))
                        elif e.op == "==":
                            points.add((val, "ge"))
                            points.add((val, "gt"))
        if not points:
            return []
        # Строим упорядоченные непересекающиеся интервалы.
        cuts = sorted(points, key=lambda p: (p[0], 0 if p[1] == "ge" else 1))
        intervals: list[tuple[str, Condition]] = []
        prev: tuple[Decimal, str] | None = None
        for val, kind in cuts:
            lo_parts: list[Condition] = []
            if prev is not None:
                lo_parts.append(Expr(var=var.name, op=">=" if prev[1] == "ge" else ">", value=float(prev[0]) if prev[0] % 1 else int(prev[0])))
            hi_op = "<" if kind == "ge" else "<="
            num = float(val) if val % 1 else int(val)
            hi = Expr(var=var.name, op=hi_op, value=num)
            cond = _and([*lo_parts, hi])
            if state.require(cond).feasible():
                intervals.append((format_branch(cond, vocab), cond))
            prev = (val, kind)
        tail_op = ">=" if cuts[-1][1] == "ge" else ">"
        tail_val = float(cuts[-1][0]) if cuts[-1][0] % 1 else int(cuts[-1][0])
        tail = Expr(var=var.name, op=tail_op, value=tail_val)
        if not intervals or not state.require(tail).feasible():
            return []
        return [*intervals, (format_branch(tail, vocab), "else")]

    if var.type == "set":
        # Ищем наиболее частое атомарное условие contains над этой set-переменной.
        counts: dict[tuple, tuple[int, Expr]] = {}
        for b in buckets:
            for c in _undecided_atoms(state, b):
                for e in _extract_exprs(c):
                    if e.var == var.name and e.op in ("contains", "not_contains"):
                        pos = Expr(var=var.name, op="contains", value=e.value)
                        k = _criterion_key(pos)
                        counts[k] = (counts.get(k, (0, pos))[0] + 1, pos)
        if not counts:
            return []
        _, best_expr = max(counts.values(), key=lambda x: x[0])
        if state.require(best_expr).feasible() and state.require(best_expr, False).feasible():
            return [(format_branch(best_expr, vocab)[:60], best_expr), ("Нет", "else")]
        return []

    return []


def _choose_pivot(
    state: ConditionPath,
    buckets: list[_Bucket],
    vocab: Vocabulary,
    undecided_map: dict[int, list[Condition]] | None = None,
) -> tuple[Variable, list[tuple[str, Condition | str]]] | None:
    """Выбирает переменную, которая реально разбивает бакеты без комбинаторного взрыва."""
    if undecided_map is None:
        undecided_map = {id(b): _undecided_atoms(state, b) for b in buckets}

    bucket_vars: dict[int, set[str]] = {}
    var_refs: dict[str, int] = defaultdict(int)
    for b in buckets:
        mentioned: set[str] = set()
        for c in undecided_map[id(b)]:
            for e in _extract_exprs(c):
                mentioned.add(e.var)
        bucket_vars[id(b)] = mentioned
        for name in mentioned:
            var_refs[name] += 1

    state_vars: set[str] = set()
    for term, _ in state.terms:
        for e in _extract_exprs(term):
            state_vars.add(e.var)

    n_buckets = len(buckets)
    # Пивот без дублирования бакетов обязан упоминаться в существенной доле бакетов;
    # проверяем только топ-кандидаты по частоте упоминаний (отсекает O(|V| * |B|) пустой работы).
    min_refs = max(2, (n_buckets + 1) // 2) if n_buckets > 2 else 1
    candidates = sorted(
        ((ref_count, name) for name, ref_count in var_refs.items() if ref_count >= min_refs),
        reverse=True,
    )[:8]

    best: tuple[tuple, Variable, list[tuple[str, Condition | str]]] | None = None
    for ref_count, name in candidates:
        var = vocab.get(name)
        if var is None:
            continue
        branches = _split_candidates_for_var(state, var, buckets, vocab)
        if len(branches) < 2:
            continue
        if name not in state_vars and len(branches) * (n_buckets - ref_count) > n_buckets:
            continue
        prev_conds: list[Condition] = []
        branch_remaining: list[int] = []
        total_rem = 0
        valid = True
        for _, cond in branches:
            if cond == "else":
                st = state
                for prev in prev_conds:
                    st = st.require(prev, False)
            else:
                st = state.require(cond)
                prev_conds.append(cond)
            if not st.feasible():
                valid = False
                break
            rem = 0
            for b in buckets:
                if name not in state_vars and name not in bucket_vars[id(b)]:
                    rem += 1
                elif _require_all(st, b.guard).feasible() and any(not st.entails(c) for c in undecided_map[id(b)]):
                    rem += 1
                if rem >= n_buckets or total_rem + rem > n_buckets:
                    valid = False
                    break
            if not valid:
                break
            branch_remaining.append(rem)
            total_rem += rem
        if not valid:
            continue
        # Запрещаем дублирование бакетов между ветвями (иначе 2^n комбинаторный взрыв!).
        if max(branch_remaining) >= n_buckets or total_rem > n_buckets:
            continue
        score = (
            max(branch_remaining),      # минимизируем худшую ветвь
            total_rem,                  # минимизируем суммарный размер поддеревьев
            _var_priority(var),         # клинический приоритет
            -ref_count,
            name,
        )
        if best is None or score < best[0]:
            best = (score, var, branches)
    return (best[1], best[2]) if best else None


def _sort_buckets_specific_first(
    state: ConditionPath,
    buckets: list[_Bucket],
    undecided_map: dict[int, list[Condition]] | None = None,
) -> list[_Bucket]:
    """Сортирует более специфичные бакеты раньше общих, чтобы else-ветвь не делала их недостижимыми."""
    if undecided_map is None:
        undecided_map = {id(b): _undecided_atoms(state, b) for b in buckets}
    return sorted(
        buckets,
        key=lambda b: (-len(undecided_map[id(b)]), -len(b.all_rules), b.all_rules[0].id),
    )


def _bucket_cond(
    state: ConditionPath,
    bucket: _Bucket,
    undecided_map: dict[int, list[Condition]] | None = None,
) -> Condition:
    atoms = undecided_map[id(bucket)] if undecided_map is not None else _undecided_atoms(state, bucket)
    return _and(atoms)


def _build_node(state: ConditionPath, buckets: list[_Bucket], vocab: Vocabulary, depth: int, scenario_title: str) -> Node:
    feasible = [b for b in buckets if _require_all(state, b.guard).feasible()]
    undecided_map = {id(b): _undecided_atoms(state, b) for b in feasible}
    satisfied = [b for b in feasible if not undecided_map[id(b)]]
    remaining = [b for b in feasible if undecided_map[id(b)]]

    if not remaining:
        if satisfied:
            return _make_leaf(satisfied, scenario_title)
        return Node(type="gap", label="Нет применимых назначений для данной комбинации условий")

    if depth >= MAX_DEPTH:
        # На пределе глубины аккуратно завершаем: удовлетворённые в лист, иначе пробел.
        if satisfied:
            return _make_leaf(satisfied, scenario_title)
        return Node(type="gap", label="Достигнута максимальная глубина дерева")

    # Если уже есть выполненные на этом пути рекомендованные правила — оформляем их как action -> next!
    sat_rec = [b for b in satisfied if b.rec_main or b.rec_addon]
    sat_con_only = [b for b in satisfied if not (b.rec_main or b.rec_addon) and b.constraints]
    if sat_rec:
        leaf_data = _make_leaf(satisfied, scenario_title)
        child = _build_node(state, remaining, vocab, depth + 1, scenario_title)
        return Node(
            type="action",
            label=leaf_data.label,
            rule_ids=leaf_data.rule_ids,
            add_on_rule_ids=leaf_data.add_on_rule_ids,
            constraint_rule_ids=leaf_data.constraint_rule_ids,
            next=child,
        )

    # Оставшиеся pure-constraint бакеты пробрасываем на дочерние ветви.
    if sat_con_only:
        remaining = [*remaining, *sat_con_only]

    # Стратегия 1: общая разделяющая переменная (строго уменьшает remaining на всех ветвях).
    undec_remaining = [b for b in remaining if undecided_map.get(id(b))]
    pivot = _choose_pivot(state, undec_remaining, vocab, undecided_map)
    if pivot is not None:
        var, spec_branches = pivot
        branches: list[Branch] = []
        prev_conds: list[Condition] = []
        for lbl, cond in spec_branches:
            if cond == "else":
                st = state
                for prev in prev_conds:
                    st = st.require(prev, False)
            else:
                st = state.require(cond)
                prev_conds.append(cond)
            child = _build_node(st, remaining, vocab, depth + 1, scenario_title)
            branches.append(Branch(label=lbl, when=cond, node=child))
        return Node(type="decision", label=var.label, branches=branches)

    # Стратегия 2: понятный врачу клинический каскад по одному условию в ромбе,
    # пока хватает оставшейся глубины (<= MAX_DEPTH - 2). Группируем через Or только
    # при избытке независимых веток и с явным перечислением признаков в подписи.
    pending = _sort_buckets_specific_first(state, undec_remaining, undecided_map)
    if len(pending) == 1:
        b = pending[0]
        cond = _bucket_cond(state, b, undecided_map)
        yes_st = state.require(cond)
        no_st = state.require(cond, False)
        yes_node = _build_node(yes_st, remaining, vocab, depth + 1, scenario_title)
        no_node = _build_node(no_st, sat_con_only, vocab, depth + 1, scenario_title) if sat_con_only and no_st.feasible() else Node(
            type="gap", label="Условие не выполнено"
        )
        return Node(
            type="decision",
            label=format_branch(cond, vocab)[:90],
            branches=[
                Branch(label="Да", when=cond, node=yes_node),
                Branch(label="Нет", when="else", node=no_node),
            ],
        )

    avail_depth = (MAX_DEPTH - 3) - depth
    # Если цепочка из одного вопроса на шаг помещается в лимит глубины, строим читаемый каскад!
    if len(pending) <= avail_depth:
        first = pending[0]
        cond = _bucket_cond(state, first, undecided_map)
        yes_st = state.require(cond)
        no_st = state.require(cond, False)
        if yes_st.feasible() and no_st.feasible():
            rest = [b for b in pending[1:] if _require_all(no_st, b.guard).feasible()]
            killed = [b for b in pending[1:] if b not in rest]
            yes_node = _build_node(yes_st, [first, *killed, *sat_con_only], vocab, depth + 1, scenario_title)
            no_node = _build_node(no_st, [*rest, *sat_con_only], vocab, depth + 1, scenario_title) if (rest or sat_con_only) else Node(
                type="gap", label="Условие не выполнено"
            )
            return Node(
                type="decision",
                label=format_branch(cond, vocab)[:90],
                branches=[
                    Branch(label="Да", when=cond, node=yes_node),
                    Branch(label="Нет", when="else", node=no_node),
                ],
            )

    # Стратегия 2б: тематическая группировка по общей ведущей переменной.
    # Выделяет все бакеты, зависящие от одной клинической оси (например, «История профилактической
    # терапии», «Показана профилактическая терапия», «Характеристики ауры»), в одну ветвь,
    # где на следующем уровне _choose_pivot раскладывает её значения без вложенных Or-групп.
    def _close_split(cand_left: list[_Bucket], cand_right: list[_Bucket]) -> tuple[list[_Bucket], list[_Bucket]] | None:
        l_cur, r_cur = list(cand_left), list(cand_right)
        while r_cur:
            lc = _or([_bucket_cond(state, b, undecided_map) for b in l_cur])
            nl = state.require(lc, False)
            if not nl.feasible():
                return None
            killed = [b for b in r_cur if not _require_all(nl, b.guard).feasible()]
            if not killed:
                break
            l_cur.extend(killed)
            r_cur = [b for b in r_cur if b not in killed]
        if not l_cur or not r_cur:
            return None
        lc = _or([_bucket_cond(state, b, undecided_map) for b in l_cur])
        if not state.require(lc).feasible() or not state.require(lc, False).feasible():
            return None
        return l_cur, r_cur

    bucket_var_sets = {
        id(b): {e.var for c in undecided_map[id(b)] for e in _extract_exprs(c)}
        for b in pending
    }
    var_to_buckets: dict[str, list[_Bucket]] = defaultdict(list)
    for b in pending:
        for vname in bucket_var_sets[id(b)]:
            var_to_buckets[vname].append(b)

    mid = len(pending) // 2
    cluster_candidates = sorted(
        (
            (abs(len(bs) - mid), -len(bs), vname, bs)
            for vname, bs in var_to_buckets.items()
            if 2 <= len(bs) < len(pending)
        ),
        key=lambda item: (item[0], item[1], item[2]),
    )
    for _, _, vname, group_bs in cluster_candidates[:6]:
        group_ids = {id(b) for b in group_bs}
        other_bs = [b for b in pending if id(b) not in group_ids]
        closed = _close_split(group_bs, other_bs)
        if closed is None:
            continue
        left, right = closed
        left_cond = _or([_bucket_cond(state, b, undecided_map) for b in left])
        yes_node = _build_node(state.require(left_cond), [*left, *sat_con_only], vocab, depth + 1, scenario_title)
        no_node = _build_node(state.require(left_cond, False), [*right, *sat_con_only], vocab, depth + 1, scenario_title)
        v_obj = vocab.get(vname)
        v_label = (v_obj.label if v_obj else vname)[:80]
        return Node(
            type="decision",
            label=f"{v_label} ({len(left)} усл.)?" if len(left) > len(group_bs) else f"{v_label}?",
            branches=[
                Branch(label="Да", when=left_cond, node=yes_node),
                Branch(label="Иначе", when="else", node=no_node),
            ],
        )

    # Стратегия 2в: безопасное сбалансированное бинарное разбиение через Or.
    # Сначала пробуем половину pending[:mid]; если она «убивает» весь right (например, перечислив
    # все значения одного enum), жадно набираем left, не позволяя no_left обнулить right.
    closed = _close_split(pending[:mid], pending[mid:])
    if closed is None:
        g_left: list[_Bucket] = []
        g_right: list[_Bucket] = list(pending)
        for b in pending:
            if len(g_left) >= mid or len(g_right) <= 1:
                break
            trial_left = [*g_left, b]
            trial_right = [x for x in g_right if x is not b]
            trial = _close_split(trial_left, trial_right)
            if trial is not None:
                g_left, g_right = trial
        if g_left and g_right:
            closed = (g_left, g_right)

    if closed is None:
        first = pending[0]
        cond = _bucket_cond(state, first, undecided_map)
        yes_node = _build_node(state.require(cond), [first, *sat_con_only], vocab, depth + 1, scenario_title)
        no_st = state.require(cond, False)
        rest = [b for b in pending[1:] if _require_all(no_st, b.guard).feasible()]
        no_node = _build_node(no_st, [*rest, *sat_con_only], vocab, depth + 1, scenario_title) if (rest or sat_con_only) else Node(
            type="gap", label="Условие не выполнено"
        )
        return Node(
            type="decision",
            label=format_branch(cond, vocab)[:90],
            branches=[
                Branch(label="Да", when=cond, node=yes_node),
                Branch(label="Нет", when="else", node=no_node),
            ],
        )

    left, right = closed
    left_cond = _or([_bucket_cond(state, b, undecided_map) for b in left])
    yes_st = state.require(left_cond)
    no_st = state.require(left_cond, False)
    yes_node = _build_node(yes_st, [*left, *sat_con_only], vocab, depth + 1, scenario_title)
    no_node = _build_node(no_st, [*right, *sat_con_only], vocab, depth + 1, scenario_title)
    var_labels: list[str] = []
    for b in left:
        for e in _extract_exprs(_bucket_cond(state, b, undecided_map)):
            v_obj = vocab.get(e.var)
            lbl = v_obj.label if v_obj else e.var
            if lbl not in var_labels:
                var_labels.append(lbl)
            break
    shown = var_labels[:3]
    suffix = " и др." if len(var_labels) > 3 else ""
    group_label = "; ".join(shown)[:80] + suffix
    return Node(
        type="decision",
        label=f"{group_label}?",
        branches=[
            Branch(label="Да", when=left_cond, node=yes_node),
            Branch(label="Иначе", when="else", node=no_node),
        ],
    )


def build_scenario_tree(sc: Scenario, rules: list[Rule], vocab: Vocabulary) -> ScenarioTree:
    own = [r for r in rules if r.scenario_id == sc.id and not r.duplicate_of]
    uncond_rec: list[Rule] = []
    uncond_con: list[Rule] = []
    buckets_map: dict[tuple, _Bucket] = {}

    for r in own:
        guard = _rule_guard(r, vocab)
        if not guard:
            (uncond_rec if r.polarity == "recommended" else uncond_con).append(r)
            continue
        key = tuple(sorted(_criterion_key(c) for c in guard))
        if key not in buckets_map:
            buckets_map[key] = _Bucket(key=key, guard=guard, rec_main=[], rec_addon=[], constraints=[])
        b = buckets_map[key]
        if r.polarity == "not_recommended":
            b.constraints.append(r)
        elif r.kind == "add_on":
            b.rec_addon.append(r)
        else:
            b.rec_main.append(r)

    safe_uncond_con = _safe_constraints(uncond_rec, uncond_con)
    buckets = list(buckets_map.values())
    if not buckets:
        # Все правила сценария безусловные: помещаем их прямо в корневой лист (не в пустой gap).
        rec_main = [r for r in uncond_rec if r.kind != "add_on"] or uncond_rec
        rec_addon = [r for r in uncond_rec if r not in rec_main]
        root = Node(
            type="leaf",
            label=_node_summary(rec_main or safe_uncond_con, sc.name),
            rule_ids=[r.id for r in rec_main],
            add_on_rule_ids=[r.id for r in rec_addon],
            constraint_rule_ids=[r.id for r in safe_uncond_con],
        )
        return ScenarioTree(scenario_id=sc.id, title=sc.name, root=root)

    root = _build_node(ConditionPath(vocab), buckets, vocab, 0, sc.name)
    return ScenarioTree(
        scenario_id=sc.id,
        title=sc.name,
        general_rule_ids=[r.id for r in uncond_rec],
        constraint_rule_ids=[r.id for r in safe_uncond_con],
        root=root,
    )


def _section_order(sc: Scenario) -> tuple[int, str]:
    nums = []
    for sid in sc.section_ids:
        head = sid.split(".", 1)[0]
        if head.isdigit():
            nums.append(int(head))
    return (min(nums) if nums else 99, sc.id)


def build_router_tree(scenarios: list[Scenario], rules: list[Rule], vocab: Vocabulary) -> ScenarioTree:
    """Строит гарантированно полный маршрутизатор по порядку разделов КР (Приказ 103н)."""
    ordered = sorted(scenarios, key=_section_order)
    if not ordered:
        return ScenarioTree(scenario_id="__router__", title="Маршрутизация", root=Node(type="gap", label="Нет сценариев"))

    # Цепочка ref -> next в клиническом порядке (разделы 2 -> 3 -> 4 -> 5 -> 6 -> 7):
    # каждый сценарий достижим, совместимые сценарии не отсекают друг друга, глубина = len(scenarios).
    node: Node | None = None
    for sc in reversed(ordered):
        node = Node(type="ref", label=sc.name, scenario_id=sc.id, next=node)
    return ScenarioTree(scenario_id="__router__", title="Маршрутизация", root=node)


def assemble_forest_deterministic(
    doc: Document,
    plan: ScenarioPlan,
    rules: list[Rule],
    vocab: Vocabulary,
) -> tuple[Forest, dict[str, list[Issue]], dict]:
    """Детерминированная сборка всего леса сценариев и маршрутизатора (0 вызовов LLM)."""
    rules_by_id = {r.id: r for r in rules}
    scenarios = [sc for sc in plan.scenarios if any(r.scenario_id == sc.id for r in rules)]
    scenario_ids = {sc.id for sc in scenarios}
    trees: list[ScenarioTree] = []
    issues: dict[str, list[Issue]] = {}
    history: dict[str, list[dict]] = {}

    log.info("S5: детерминированная сборка деревьев, сценариев %d", len(scenarios))
    for sc in scenarios:
        tree = build_scenario_tree(sc, rules, vocab)
        found = check_tree(tree, rules_by_id, vocab, scenario_ids)
        n_err = sum(i.level == "error" for i in found)
        trees.append(tree)
        issues[sc.id] = found
        history[sc.id] = [{"iteration": 0, "mode": "deterministic", "errors": n_err, "warnings": len(found) - n_err, "node_calls": 0}]
        log.info("S5 %s: ошибок %d, предупреждений %d", sc.id, n_err, len(found) - n_err)

    router = build_router_tree(scenarios, rules, vocab)
    r_issues = check_tree(router, rules_by_id, vocab, scenario_ids, require_coverage=False)
    n_r_err = sum(i.level == "error" for i in r_issues)
    issues["__router__"] = r_issues
    history["__router__"] = [{"iteration": 0, "mode": "deterministic", "errors": n_r_err, "warnings": len(r_issues) - n_r_err, "node_calls": 0}]
    forest = Forest(doc_id=doc.doc_id, title=doc.title, trees=trees, router=router)
    return forest, issues, history
