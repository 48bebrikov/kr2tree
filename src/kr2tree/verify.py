"""S7: проверка деревьев (структура, ссылки, логическая согласованность путей, покрытие)."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from .conditions import ConditionPath, branch_formula, format_branch, validate_condition
from .extract import norm_for_match
from .models import Condition, Document, Forest, Node, Rule, ScenarioTree, Vocabulary

MAX_DEPTH = 15


@dataclass
class Issue:
    level: str  # error | warning
    code: str
    where: str
    message: str


def branch_path(parent: str, label: str, index: int) -> str:
    """Путь ветви. Слэш в подписи не становится уровнем: «лёгкий/средний» иначе выглядит как потомок «лёгкий»."""
    segment = (label or str(index)).replace("/", "∕")
    return f"{parent}/{segment}"


def iter_nodes(node: Node):
    yield node
    for b in node.branches:
        yield from iter_nodes(b.node)
    if node.next:
        yield from iter_nodes(node.next)
    if node.on_unknown:
        yield from iter_nodes(node.on_unknown)


def used_rule_ids(tree: ScenarioTree) -> set[str]:
    ids = set(tree.general_rule_ids) | set(tree.constraint_rule_ids)
    for n in iter_nodes(tree.root):
        ids |= set(n.rule_ids) | set(n.add_on_rule_ids) | set(n.constraint_rule_ids)
    return ids


def tree_stats(tree: ScenarioTree) -> dict:
    nodes = list(iter_nodes(tree.root))

    def depth(n: Node) -> int:
        kids = [b.node for b in n.branches] + [child for child in (n.next, n.on_unknown) if child is not None]
        return 1 + max((depth(k) for k in kids), default=0)

    return {
        "nodes": len(nodes),
        "decisions": sum(n.type == "decision" for n in nodes),
        "leaves": sum(n.type == "leaf" for n in nodes),
        "actions": sum(n.type == "action" for n in nodes),
        "gaps": sum(n.type == "gap" for n in nodes),
        "refs": sum(n.type == "ref" for n in nodes),
        "depth": depth(tree.root),
    }


def check_tree(
    tree: ScenarioTree,
    rules: dict[str, Rule],
    vocab: Vocabulary,
    scenario_ids: set[str],
    require_coverage: bool = True,
    allow_labelled_leaves: bool = False,
) -> list[Issue]:
    issues: list[Issue] = []

    def add(level, code, where, msg):
        issues.append(Issue(level, code, where, msg))

    def check_ids(ids, where, want_polarity):
        for rid in ids:
            r = rules.get(rid)
            if r is None:
                add("error", "unknown_rule", where, f"нет правила {rid}")
            elif r.polarity != want_polarity:
                add("error", "polarity", where, f"{rid}: ожидается {want_polarity}, у правила {r.polarity}")

    def holds(state: ConditionPath, r: Rule) -> bool:
        return all(state.entails(e) for e in r.requirements)

    def drug_of(rid: str) -> str:
        r = rules.get(rid)
        return norm_for_match(r.action.drug_inn) if r and r.action.drug_inn else ""

    root_state = ConditionPath(vocab)
    for rid in tree.constraint_rule_ids:
        r = rules.get(rid)
        if r and r.requirements and not holds(root_state, r):
            add("error", "broad_constraint", f"{tree.scenario_id}/constraints",
                f"{rid}: у запрета есть условия, его нельзя ставить на весь сценарий - помести на ветвь, где условия выполнены")

    def walk(node: Node, state: ConditionPath, where: str, depth: int):
        if depth > MAX_DEPTH:
            add("error", "too_deep", where, f"глубина больше {MAX_DEPTH}")
            return
        if node.type == "decision":
            if len(node.branches) < 2:
                add("error", "single_branch", where, "у узла-условия меньше двух ветвей")
            prev_whens: list[tuple[int, Condition]] = []
            for i, b in enumerate(node.branches):
                bw = branch_path(where, b.label, i)
                child = state
                if b.when == "else":
                    if i != len(node.branches) - 1:
                        add("error", "else_not_last", bw, "ветвь else должна быть последней")
                    for _, other in prev_whens:
                        child = child.require(other, False)
                else:
                    formula = branch_formula(b.when)
                    if formula is None:
                        add("error", "empty_when", bw, "пустое условие ветви (используйте else)")
                    elif error := validate_condition(formula, vocab):
                        add("error", "bad_expr", bw, error)
                    else:
                        child = state.require(formula)
                        for j, other in prev_whens:
                            if child.require(other).feasible():
                                add("warning", "overlap", bw, f"ветвь пересекается с ветвью №{j + 1}")
                        prev_whens.append((i, formula))
                if not child.feasible():
                    add("error", "unreachable", bw, "противоречивые условия на пути")
                    continue
                walk(b.node, child, bw, depth + 1)
            if node.branches and node.branches[-1].when != "else":
                add("warning", "no_else", where, "нет ветви else: возможны непокрытые случаи")
        elif node.type in ("leaf", "action"):
            has_result = (
                node.diagnostic_outcome is not None
                or (node.type == "leaf" and bool(node.constraint_rule_ids))
                or (allow_labelled_leaves and node.type == "leaf" and node.label)
            )
            if not node.rule_ids and not has_result:
                add("error", "empty_leaf", where, f"узел {node.type} без правил")
            check_ids(node.rule_ids + node.add_on_rule_ids, where, "recommended")
            check_ids(node.constraint_rule_ids, where, "not_recommended")
            for rid in node.rule_ids + node.add_on_rule_ids:
                r = rules.get(rid)
                if r is None:
                    continue
                for e in r.requirements:
                    if state.contradicts(e):
                        add("error", "rule_contradicts_path", where, f"{rid}: условие {format_branch(e, vocab)} противоречит пути")
                    elif not state.entails(e):
                        add("warning", "condition_not_entailed", where, f"{rid}: путь не гарантирует условие {format_branch(e, vocab)}")
                for e in r.exception_exprs:
                    if state.entails(e):
                        add("error", "rule_excluded_on_path", where, f"{rid}: на этом пути выполнено исключение {e.var} {e.op} {e.value}")
                if r.scenario_id != tree.scenario_id:
                    add("warning", "foreign_rule", where, f"{rid} из сценария {r.scenario_id}")
            banned: dict[str, str] = {}
            for rid in list(node.constraint_rule_ids) + list(tree.constraint_rule_ids):
                r = rules.get(rid)
                if r is None:
                    continue
                if any(state.contradicts(e) for e in r.requirements):
                    if rid in node.constraint_rule_ids:
                        add("error", "constraint_contradicts_path", where, f"{rid}: условие запрета противоречит пути")
                    continue
                if r.requirements and not holds(state, r):
                    if rid in node.constraint_rule_ids:
                        add("error", "constraint_not_entailed", where, f"{rid}: условия запрета на этом пути не выполнены")
                    continue
                inn = drug_of(rid)
                if inn:
                    banned.setdefault(inn, rid)
            for rid in node.rule_ids + node.add_on_rule_ids:
                inn = drug_of(rid)
                if inn and inn in banned:
                    add("error", "polarity_conflict", where, f"{rid} рекомендует {inn}, а {banned[inn]} это запрещает")
            if node.type == "action" and node.next:
                walk(node.next, state, f"{where}/next", depth + 1)
        elif node.type == "ref":
            if node.scenario_id not in scenario_ids:
                add("error", "bad_ref", where, f"неизвестный сценарий {node.scenario_id}")
            if node.next:
                walk(node.next, state, f"{where}/next", depth + 1)
        if node.on_unknown:
            walk(node.on_unknown, state, f"{where}/unknown", depth + 1)

    walk(tree.root, root_state, tree.scenario_id, 0)
    check_ids(tree.general_rule_ids, f"{tree.scenario_id}/general", "recommended")
    check_ids(tree.constraint_rule_ids, f"{tree.scenario_id}/constraints", "not_recommended")

    if require_coverage:
        used = used_rule_ids(tree)
        own = [r for r in rules.values() if r.scenario_id == tree.scenario_id and not r.duplicate_of]
        missing_rec = [r.id for r in own if r.polarity == "recommended" and r.id not in used]
        missing_neg = [r.id for r in own if r.polarity == "not_recommended" and r.id not in used]
        if missing_rec:
            add("error", "uncovered_rules", tree.scenario_id, f"не использованы правила: {', '.join(missing_rec)}")
        if missing_neg:
            add("warning", "uncovered_constraints", tree.scenario_id, f"не использованы запреты: {', '.join(missing_neg)}")
    return issues


def check_diagnostic_trees(forest: Forest, vocab: Vocabulary) -> dict[str, list[Issue]]:
    entry = next((tree for tree in forest.trees if tree.result_router), None)
    if entry is None:
        return {}
    trees = {tree.scenario_id: tree for tree in forest.trees}
    pending = [*entry.diagnostic_checks, entry.result_router]
    checked = {}
    for scenario_id in pending:
        if scenario_id in checked:
            continue
        tree = trees[scenario_id]
        checked[scenario_id] = check_tree(
            tree, {}, vocab, set(trees), require_coverage=False,
            allow_labelled_leaves=scenario_id == entry.result_router,
        )
        pending.extend(tree.diagnostic_checks)
    return checked


def document_report(
    doc: Document,
    forest: Forest,
    rules: list[Rule],
    rejected: list[dict],
    tree_issues: dict[str, list[Issue]],
    qc_map: dict[int, list[str]] | None,
    in_scope_thesis_ids: set[str],
) -> dict:
    used = set()
    for t in forest.trees:
        used |= used_rule_ids(t)
    by_id = {r.id: r for r in rules}
    used |= {r.id for r in rules if r.duplicate_of and r.duplicate_of in used}
    theses_with_rules = {r.thesis_id for r in rules if r.thesis_id}
    theses_used = {by_id[i].thesis_id for i in used if i in by_id and by_id[i].thesis_id}
    report = {
        "doc_id": doc.doc_id,
        "title": doc.title,
        "theses_total": len(in_scope_thesis_ids),
        "theses_with_rules": len(theses_with_rules & in_scope_thesis_ids),
        "theses_in_trees": len(theses_used & in_scope_thesis_ids),
        "theses_without_rules": sorted(in_scope_thesis_ids - theses_with_rules),
        "rules_total": len(rules),
        "rules_duplicates": sum(1 for r in rules if r.duplicate_of),
        "rules_in_trees": len(used & set(by_id)),
        "rules_rejected_by_quote": len(rejected),
        "trees": {
            t.scenario_id: {
                **tree_stats(t),
                "errors": sum(i.level == "error" for i in tree_issues.get(t.scenario_id, [])),
                "warnings": sum(i.level == "warning" for i in tree_issues.get(t.scenario_id, [])),
                "issues": [asdict(i) for i in tree_issues.get(t.scenario_id, [])],
            }
            for t in forest.trees
        },
    }
    if forest.router is not None:
        report["router_issues"] = [asdict(i) for i in tree_issues.get("__router__", [])]
    if qc_map is not None:
        covered = {n: [r for r in ids if r in used] for n, ids in qc_map.items()}
        report["quality_criteria"] = {
            "total": len(doc.quality_criteria),
            "mapped_to_rules": sum(bool(ids) for ids in qc_map.values()),
            "reachable_in_trees": sum(bool(ids) for ids in covered.values()),
            "details": [
                {"num": q.num, "text": q.text, "rule_ids": qc_map.get(q.num, []), "in_trees": covered.get(q.num, [])}
                for q in doc.quality_criteria
            ],
        }
    return report
