"""S5–S6: сборка деревьев по одному узлу за вызов и цикл проверки."""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor

from .conditions import format_branch
from .llm import LLMClient, render_prompt
from .logic import fmt_expr
from .models import (
    Branch, ChildSpec, Document, Forest, Node, NodeSpec, QCMapResult, Rule, Scenario, ScenarioPlan, ScenarioTree, Vocabulary,
)
from .verify import Issue, branch_path, check_tree

MAX_DEPTH = 8
MAX_NODE_CALLS = 60
# Условие ветви пишет decision, который её породил. Сам узел ветви этого when не видит.
_BRANCH_ISSUE = {"bad_expr", "empty_when", "else_not_last", "unreachable"}
# Непривязанная к узлу дыра. Если уже есть ошибка конкретного узла, корень из-за неё не пересобираем.
_COVERAGE_ISSUE = {"uncovered_rules", "unreachable_scenario"}

log = logging.getLogger(__name__)


def rule_card(r: Rule) -> dict:
    a = r.action
    action = a.text + "".join(f" | {x}" for x in (a.drug_inn, a.dose, a.route, a.regimen) if x)
    card = {
        "id": r.id,
        "polarity": r.polarity,
        "kind": r.kind,
        "when": [e.model_dump() for e in r.requirements],
        "unless": [e.model_dump() for e in r.exception_exprs],
        "action": action,
        "evidence": f"{r.uur or '-'}{r.udd or ''}",
        "conditions_text": [c.text for c in r.conditions],
    }
    flags = [x for x, on in (("zhnvlp", r.action.zhnvlp), ("off_label", r.action.off_label)) if on]
    if flags:
        card["flags"] = flags
    if r.exceptions:
        card["exceptions_text"] = [c.text for c in r.exceptions]
    return card


def _ids(ids: list[str], known: set[str]) -> list[str]:
    return [i for i in ids if i in known]


def _note_under(path: str, notes: dict[str, str]) -> bool:
    prefix = path + "/"
    return any(n.startswith(prefix) for n in notes)


class _Build:
    """Сборка одного дерева короткими вызовами. Здоровый узел при исправлении берётся из прошлой версии."""

    def __init__(self, llm, model, system, stage, tag_prefix, vocab, known_rules, prompt_name, prompt_base):
        self.llm = llm
        self.model = model
        self.system = system
        self.stage = stage
        self.tag_prefix = tag_prefix
        self.vocab = vocab
        self.known_rules = known_rules
        self.prompt_name = prompt_name
        self.prompt_base = prompt_base
        self.calls = 0
        self.call_limit = MAX_NODE_CALLS
        self.call_paths: set[str] = set()
        self.notes: dict[str, str] = {}
        self.iteration = 0
        self.placed: set[str] = set()
        self.reached: set[str] = set()
        self.own_rules: list[Rule] = []
        self.by_id: dict[str, Rule] = {}
        self.root_general: list[str] = []
        self.root_constraints: list[str] = []
        self.ref_chain: set[str] = set()

    def tree_notes(self, issues: list[Issue]) -> dict[str, str]:
        local: list[Issue] = []
        coverage: list[Issue] = []
        for issue in issues:
            if issue.level != "error":
                continue
            (coverage if issue.code in _COVERAGE_ISSUE else local).append(issue)
        grouped: dict[str, list[str]] = {}

        def add(issue: Issue, where: str) -> None:
            owner = self._owner(where)
            grouped.setdefault(owner, []).append(f"- [{issue.code}] {issue.where}: {issue.message}")

        for issue in local:
            where = issue.where
            if issue.code in _BRANCH_ISSUE and "/" in where:
                where = where.rsplit("/", 1)[0]
            add(issue, where)
        # «Правило никуда не попало» не указывает узел. Пока чинится конкретный узел, корень не трогаем:
        # пропущенные id и так лежат в списке неразмещённых. Корень переспрашиваем, только если локальных ошибок нет.
        if not grouped:
            for issue in coverage:
                add(issue, issue.where)
        return {path: "Ошибки этого узла, исправь только его:\n" + "\n".join(lines) for path, lines in grouped.items()}

    def _owner(self, where: str) -> str:
        best = ""
        for path in self.call_paths:
            if (where == path or where.startswith(path + "/")) and len(path) >= len(best):
                best = path
        return best or where

    def _ask(self, path: str, scope: str, extra: dict) -> NodeSpec:
        if self.calls >= self.call_limit:
            log.warning("%s: лимит узлов %d, дальше пробел", self.tag_prefix, self.call_limit)
            return NodeSpec(type="gap", label="слишком много узлов")
        self.calls += 1
        self.call_paths.add(path)
        repair = self.notes.get(path, "")
        fields = {**self.prompt_base, **self._fields(extra)}
        fields.update(scope=scope, path=path_text(extra.get("path_lines", [])), repair=repair)
        user = render_prompt(self.prompt_name, **fields)
        tail = path.rsplit("/", 1)[-1][:40]
        try:
            return self.llm.json(
                model=self.model, system=self.system, user=user, schema=NodeSpec,
                stage=self.stage, tag=f"{self.tag_prefix}#{self.iteration}/{tail}",
            )
        except Exception as e:
            log.error("%s %s: узел не собран: %s", self.stage, path, e)
            return NodeSpec(type="gap", label="узел не собран")

    def expand(self, path: str, scope: str, previous: Node | None, depth: int, path_lines: list[str], extra: dict) -> Node:
        if depth > MAX_DEPTH:
            return Node(type="gap", label="глубина ограничена")
        dirty = path in self.notes
        under = _note_under(path, self.notes)
        if previous is not None and not dirty and not under:
            self._remember(previous)
            return previous
        if previous is not None and not dirty and under:
            return self._patch(previous, path, depth, path_lines, extra)
        spec = self._ask(path, scope, {**extra, "path_lines": path_lines})
        if depth == 0:
            self.root_general = self._by_polarity(spec.general_rule_ids, "recommended")
            self.root_constraints = self._by_polarity(spec.constraint_rule_ids, "not_recommended")
            self.placed.update(self.root_general)
            self.placed.update(self.root_constraints)
        # Узел переспрошен - потомков собираем заново: в них могли не попасть правила.
        return self._from_spec(spec, path, depth, path_lines, extra)

    def _ensure(self, node: Node | None) -> Node:
        return node if node is not None else Node(type="gap", label="сценарий уже указан")

    def _continue(self, kind: str, scenario_id: str | None, path: str, depth: int, path_lines: list[str], extra: dict) -> Node | None:
        """Продолжение ref. Тот же сценарий второй раз не разворачиваем: модель копирует переход, пока не кончится глубина."""
        if kind == "ref" and scenario_id and scenario_id in self.ref_chain:
            return None
        pushed = kind == "ref" and bool(scenario_id)
        if pushed:
            self.ref_chain.add(scenario_id)
        try:
            return self.expand(f"{path}/next", "продолжение", None, depth + 1, path_lines, extra)
        finally:
            if pushed:
                self.ref_chain.discard(scenario_id)

    def _fields(self, extra: dict) -> dict:
        fields = {k: v for k, v in extra.items() if k != "path_lines"}
        if self.prompt_name == "assemble_node":
            cards, done = _rule_blocks(self.own_rules, self.placed)
            fields["rules"] = cards
            fields["placed"] = done
        if self.prompt_name == "router_node":
            pending = sorted(set(self.known_rules) - self.reached)
            fields["reached"] = ", ".join(sorted(self.reached)) or "нет"
            fields["pending"] = ", ".join(pending) or "нет"
        return fields

    def _by_polarity(self, ids: list[str], polarity: str) -> list[str]:
        out = []
        for i in _ids(ids, self.known_rules if self.prompt_name == "assemble_node" else set(self.by_id)):
            rule = self.by_id.get(i)
            if rule is None or rule.polarity == polarity:
                out.append(i)
        return out

    def _remember_own(self, node: Node) -> None:
        self.placed.update(node.rule_ids)
        self.placed.update(node.add_on_rule_ids)
        self.placed.update(node.constraint_rule_ids)
        if node.scenario_id:
            self.reached.add(node.scenario_id)

    def _remember(self, node: Node) -> None:
        self._remember_own(node)
        for b in node.branches:
            self._remember(b.node)
        if node.next is not None:
            self._remember(node.next)

    def _dirty(self, path: str) -> bool:
        return path in self.notes or _note_under(path, self.notes)

    def _patch(self, node: Node, path: str, depth: int, path_lines: list[str], extra: dict) -> Node:
        # Свои правила и здоровые ветви помечаем до переспроса: иначе сломанный узел увидит их как неразмещённые.
        self._remember_own(node)
        if node.type == "decision":
            healthy = [i for i, b in enumerate(node.branches) if not self._dirty(branch_path(path, b.label, i))]
            for i in healthy:
                self._remember(node.branches[i].node)
            branches = []
            for i, b in enumerate(node.branches):
                bp = branch_path(path, b.label, i)
                if i in healthy:
                    branches.append(b)
                    continue
                lines = path_lines + [f"{b.label}: {format_branch(b.when, self.vocab)}"]
                target = self._ensure(self.expand(bp, f"узел «{b.label}»", b.node, depth + 1, lines, extra))
                branches.append(b.model_copy(update={"node": target}))
            return node.model_copy(update={"branches": branches})
        nxt = f"{path}/next"
        if node.next is not None and not self._dirty(nxt):
            self._remember(node.next)
        if node.next is not None and self._dirty(nxt):
            return node.model_copy(update={"next": self._ensure(self.expand(nxt, "продолжение", node.next, depth + 1, path_lines, extra))})
        return node

    def _from_spec(self, spec: NodeSpec, path: str, depth: int, path_lines: list[str], extra: dict) -> Node | None:
        if self.prompt_name == "router_node" and _router_stall(spec):
            return Node(type="gap", label=spec.label or "дальше маршрута нет")
        if spec.type == "ref" and spec.scenario_id and spec.scenario_id in self.ref_chain:
            return None
        if spec.type == "decision":
            branches = []
            ordered = _else_last(spec.branches)
            for i, child in enumerate(ordered):
                label = child.label or str(i)
                bp = branch_path(path, label, i)
                lines = path_lines + [f"{label}: {format_branch(child.when, self.vocab)}"]
                node = self._child_node(child, bp, depth, lines, extra)
                branches.append(Branch(label=label, when=child.when, node=node,
                                       source_uri=child.source_uri, source_text=child.source_text))
            return Node(type="decision", label=spec.label, branches=branches)
        node = self._terminal(spec.type, spec.label, spec.rule_ids, spec.add_on_rule_ids, spec.constraint_rule_ids, spec.scenario_id)
        if spec.has_next and spec.type in ("action", "ref"):
            node.next = self._continue(spec.type, spec.scenario_id, path, depth, path_lines, extra)
        return node

    def _child_node(self, child: ChildSpec, path: str, depth: int, path_lines: list[str], extra: dict) -> Node:
        if child.type == "decision":
            return self._ensure(self.expand(path, f"узел «{child.node_label or child.label}»", None, depth + 1, path_lines, extra))
        if child.type == "ref" and child.scenario_id and child.scenario_id in self.ref_chain:
            return Node(type="gap", label="сценарий уже указан")
        node = self._terminal(child.type, child.node_label, child.rule_ids, child.add_on_rule_ids, child.constraint_rule_ids, child.scenario_id)
        if child.has_next and child.type in ("action", "ref"):
            node.next = self._continue(child.type, child.scenario_id, path, depth, path_lines, extra)
        return node

    def _terminal(self, kind: str, label: str, rules, add_ons, constraints, scenario_id) -> Node:
        if kind == "decision":
            kind = "gap"
        known = self.known_rules if self.prompt_name == "assemble_node" else set()
        node = Node(
            type=kind,
            label=label,
            rule_ids=_ids(rules, known) if kind in ("leaf", "action") else [],
            add_on_rule_ids=_ids(add_ons, known) if kind in ("leaf", "action") else [],
            constraint_rule_ids=_ids(constraints, known) if kind in ("leaf", "action") else [],
            scenario_id=scenario_id if kind == "ref" else None,
        )
        self.placed.update(node.rule_ids)
        self.placed.update(node.add_on_rule_ids)
        self.placed.update(node.constraint_rule_ids)
        if node.scenario_id:
            self.reached.add(node.scenario_id)
        return node


def path_text(lines: list[str]) -> str:
    if not lines:
        return "корень"
    return "\n".join(lines)


def _router_stall(spec: NodeSpec) -> bool:
    """Ветвь «иначе → ещё вопрос» без новой проверки. Иначе маршрутизатор копирует пример промпта вниз по цепочке."""
    if spec.type != "decision":
        return False
    if not spec.branches:
        return True
    return all(c.when == "else" and c.type == "decision" for c in spec.branches)


def _else_last(children: list[ChildSpec]) -> list[ChildSpec]:
    body = [c for c in children if c.when != "else"]
    tail = [c for c in children if c.when == "else"]
    return body + tail[:1]


def _rule_blocks(rules: list[Rule], placed: set[str]) -> tuple[str, str]:
    pending = [r for r in rules if r.id not in placed]
    cards = "\n".join(json.dumps(rule_card(r), ensure_ascii=False) for r in pending) or "нет"
    done = ", ".join(sorted(placed)) or "нет"
    return cards, done


def _assemble_one(
    doc: Document,
    sc: Scenario,
    rules: list[Rule],
    rules_by_id: dict[str, Rule],
    vocab: Vocabulary,
    scenario_ids: set[str],
    llm: LLMClient,
    model: str,
    system: str,
    repair_iterations: int,
) -> tuple[ScenarioTree, list[Issue], list[dict]]:
    own = [r for r in rules if r.scenario_id == sc.id and not r.duplicate_of]
    known = {r.id for r in own}
    base = dict(
        kr_title=doc.title,
        age_group=doc.age_group or "",
        scenario_name=sc.name,
        scenario_description=sc.description,
        vocabulary=vocab.model_dump_json(exclude_none=True),
        scenario_ids=", ".join(sorted(scenario_ids)),
        rules="нет",
        placed="нет",
    )
    build = _Build(llm, model, system, "S5_assemble", sc.id, vocab, known, "assemble_node", base)
    build.own_rules = own
    build.by_id = rules_by_id
    history: list[dict] = []
    best: tuple[ScenarioTree, list[Issue]] | None = None
    previous: Node | None = None
    prev_general: list[str] = []
    prev_constraints: list[str] = []
    for it in range(repair_iterations + 1):
        build.iteration = it
        build.calls = 0
        build.call_paths = set()
        build.placed = set()
        build.reached = set()
        build.ref_chain = set()
        build.root_general, build.root_constraints = [], []
        # Корень не переспрашивали - списки «всем пациентам» живут в прошлом ответе, не в узлах-потомках.
        if it and sc.id not in build.notes:
            build.placed.update(prev_general)
            build.placed.update(prev_constraints)
        root = build._ensure(build.expand(sc.id, "корень сценария", previous if it else None, 0, [], {}))
        root_kept = bool(it) and sc.id not in build.notes
        general = prev_general if root_kept else build.root_general
        constraints = prev_constraints if root_kept else build.root_constraints
        tree = ScenarioTree(scenario_id=sc.id, title=sc.name, root=root, general_rule_ids=general, constraint_rule_ids=constraints)
        prev_general, prev_constraints = general, constraints
        issues = check_tree(tree, rules_by_id, vocab, scenario_ids)
        n_err = sum(i.level == "error" for i in issues)
        history.append({"iteration": it, "errors": n_err, "warnings": len(issues) - n_err, "node_calls": build.calls})
        if best is None or n_err < sum(i.level == "error" for i in best[1]):
            best = (tree, issues)
        if n_err == 0:
            break
        build.notes = build.tree_notes(issues)
        previous = root
        log.info("S5 %s#%d: ошибок %d, на исправление узлов %d", sc.id, it, n_err, len(build.notes))
    return best[0], best[1], history


def assemble_forest(
    doc: Document,
    plan: ScenarioPlan,
    rules: list[Rule],
    vocab: Vocabulary,
    llm: LLMClient,
    model: str,
    system: str,
    repair_iterations: int = 2,
    workers: int = 4,
    mode: str = "llm_node",
) -> tuple[Forest, dict[str, list[Issue]], dict]:
    if mode == "deterministic":
        from .assemble_det import assemble_forest_deterministic
        return assemble_forest_deterministic(doc, plan, rules, vocab)
    rules_by_id = {r.id: r for r in rules}
    scenarios = [sc for sc in plan.scenarios if any(r.scenario_id == sc.id for r in rules)]
    scenario_ids = {sc.id for sc in scenarios}

    def run(sc: Scenario):
        try:
            return sc.id, _assemble_one(doc, sc, rules, rules_by_id, vocab, scenario_ids, llm, model, system, repair_iterations)
        except Exception as e:  # сбой одного сценария не должен останавливать прогон
            log.error("S5 %s: дерево не собрано: %s", sc.id, e)
            return sc.id, _failed_tree(sc.id, sc.name, e)

    log.info("S5: сборка по узлам, сценариев %d", len(scenarios))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = dict(pool.map(run, scenarios))

    trees = [results[sc.id][0] for sc in scenarios]
    issues = {sid: res[1] for sid, res in results.items()}
    history = {sid: res[2] for sid, res in results.items()}
    forest = Forest(doc_id=doc.doc_id, title=doc.title, trees=trees)
    try:
        forest.router, issues["__router__"], history["__router__"] = _assemble_router(
            doc, scenarios, rules_by_id, vocab, scenario_ids, llm, model, system, repair_iterations
        )
    except Exception as e:
        log.error("S6: маршрутизатор не собран: %s", e)
        forest.router, issues["__router__"], history["__router__"] = _failed_tree("__router__", "Маршрутизация", e)
    return forest, issues, history


def _failed_tree(scenario_id: str, title: str, error: Exception) -> tuple[ScenarioTree, list[Issue], list[dict]]:
    tree = ScenarioTree(scenario_id=scenario_id, title=title, root=Node(type="gap", label="дерево не собрано: ошибка LLM"))
    return tree, [Issue("error", "llm_failed", scenario_id, str(error)[:500])], [{"error": str(error)[:500]}]


def _assemble_router(doc, scenarios, rules_by_id, vocab, scenario_ids, llm, model, system, repair_iterations):
    base = dict(
        kr_title=doc.title,
        age_group=doc.age_group or "",
        scenarios="\n".join(f"- {s.id}: {s.name} - {s.description}" for s in scenarios),
        vocabulary=vocab.model_dump_json(exclude_none=True),
        algorithm=(doc.algorithm_text or "нет")[:4000],
        reached="нет",
        pending=", ".join(sorted(scenario_ids)) or "нет",
    )
    build = _Build(llm, model, system, "S6_router", "router", vocab, set(scenario_ids), "router_node", base)
    build.call_limit = max(12, len(scenario_ids) * 3)
    build.by_id = rules_by_id
    history: list[dict] = []
    best: tuple[ScenarioTree, list[Issue]] | None = None
    previous: Node | None = None
    for it in range(repair_iterations + 1):
        build.iteration = it
        build.calls = 0
        build.call_paths = set()
        build.placed = set()
        build.reached = set()
        build.ref_chain = set()
        root = build._ensure(build.expand("__router__", "корень маршрутизации", previous if it else None, 0, [], {}))
        tree = ScenarioTree(scenario_id="__router__", title="Маршрутизация", root=root)
        issues = check_tree(tree, rules_by_id, vocab, scenario_ids, require_coverage=False)
        reached = {n.scenario_id for n in _refs(tree.root)}
        for sid in sorted(scenario_ids - reached):
            issues.append(Issue("error", "unreachable_scenario", "__router__", f"сценарий {sid} недостижим"))
        n_err = sum(i.level == "error" for i in issues)
        history.append({"iteration": it, "errors": n_err, "warnings": len(issues) - n_err, "node_calls": build.calls})
        if best is None or n_err < sum(i.level == "error" for i in best[1]):
            best = (tree, issues)
        if n_err == 0:
            break
        build.notes = build.tree_notes(issues)
        previous = root
        log.info("S6 router#%d: ошибок %d, на исправление узлов %d", it, n_err, len(build.notes))
    return best[0], best[1], history


def _refs(node):
    if node.type == "ref":
        yield node
    for b in node.branches:
        yield from _refs(b.node)
    if node.next:
        yield from _refs(node.next)


def map_quality_criteria(doc: Document, rules: list[Rule], vocab: Vocabulary, llm: LLMClient, model: str, system: str) -> dict[int, list[str]]:
    if not doc.quality_criteria:
        return {}
    lines = []
    for r in rules:
        conds = "; ".join(format_branch(e, vocab) for e in r.requirements) or "; ".join(c.text for c in r.conditions) or "-"
        neg = "НЕ " if r.polarity == "not_recommended" else ""
        lines.append(f"{r.id} | {r.scenario_id} | {neg}{r.action.text} | {conds}")
    user = render_prompt(
        "qc_map",
        kr_title=doc.title,
        criteria="\n".join(f"{q.num}. {q.text}" for q in doc.quality_criteria),
        rules="\n".join(lines),
    )
    res = llm.json(model=model, system=system, user=user, schema=QCMapResult, stage="S7_qc_map")
    known = {r.id for r in rules}
    return {m.num: [i for i in m.rule_ids if i in known] for m in res.mappings}
