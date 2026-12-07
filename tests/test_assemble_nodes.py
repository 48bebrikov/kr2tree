"""Сборка по узлам: вложенный вопрос - отдельный вызов, чинится только сломанный узел."""
from kr2tree.assemble import assemble_forest
from kr2tree.models import (
    Action, Document, Expr, NodeSpec, Rule, Scenario, ScenarioPlan, Variable, Vocabulary,
)


class Scripted:
    def __init__(self):
        self.tags: list[str] = []

    def json(self, *, model, system, user, schema, stage, tag=""):
        self.tags.append(tag)
        assert schema is NodeSpec
        assert "верни дерево целиком" not in user
        if "маршрутизац" in user:
            return NodeSpec(type="ref", scenario_id="s", label="лечение")
        if "корень сценария" in user:
            return NodeSpec(type="decision", label="Тяжесть", branches=[
                {"label": "тяжёлый", "when": [Expr(var="severe", op="is_true")], "type": "decision", "node_label": "Чем лечить"},
                {"label": "иначе", "when": "else", "type": "leaf", "node_label": "наблюдение", "rule_ids": ["R1"]},
            ])
        return NodeSpec(type="leaf", label="препарат", rule_ids=["R2"])


def test_nested_decision_is_a_separate_call_and_passes_check():
    doc = Document(
        doc_id="d", title="t", text="", page_offsets=[0], sections=[], theses=[], tables=[],
        abbreviations={}, quality_criteria=[], age_group="взрослые",
    )
    rules = [
        Rule(polarity="recommended", action=Action(text="наблюдать"), quote="q", id="R1", block_id="B1", scenario_id="s", section_id="3"),
        Rule(polarity="recommended", action=Action(text="дать препарат"), quote="q", id="R2", block_id="B2", scenario_id="s", section_id="3"),
    ]
    vocab = Vocabulary(variables=[Variable(name="severe", label="Тяжёлый приступ", type="bool")])
    plan = ScenarioPlan(scenarios=[Scenario(id="s", name="Лечение", description="купирование", section_ids=["3"])])
    llm = Scripted()
    forest, issues, history = assemble_forest(doc, plan, rules, vocab, llm, "m", "sys", repair_iterations=1)
    assert not [i for i in issues["s"] if i.level == "error"]
    assert not [i for i in issues["__router__"] if i.level == "error"]
    assert history["s"][0]["node_calls"] == 2
    assert any(tag.startswith("s#0/") and tag != "s#0/s" for tag in llm.tags)
    assert forest.trees[0].root.type == "decision"
    assert forest.trees[0].root.branches[0].node.type == "leaf"
    assert forest.trees[0].root.branches[0].node.rule_ids == ["R2"]


def _world(rules):
    doc = Document(
        doc_id="d", title="t", text="", page_offsets=[0], sections=[], theses=[], tables=[],
        abbreviations={}, quality_criteria=[], age_group="взрослые",
    )
    vocab = Vocabulary(variables=[Variable(name="severe", label="Тяжёлый", type="bool")])
    plan = ScenarioPlan(scenarios=[Scenario(id="s", name="Лечение", description="купирование", section_ids=["3"])])
    return doc, plan, vocab


def _rule(rid, polarity="recommended"):
    return Rule(
        polarity=polarity, action=Action(text=rid), quote="q", id=rid, block_id="B1", scenario_id="s", section_id="3",
    )


class _RepairLLM:
    def __init__(self, answer):
        self.answer = answer
        self.tags: list[str] = []
        self.users: dict[str, str] = {}

    def json(self, *, model, system, user, schema, stage, tag=""):
        self.tags.append(tag)
        self.users[tag] = user
        assert schema is NodeSpec
        if "маршрутизац" in user:
            return NodeSpec(type="ref", scenario_id="s", label="лечение")
        return self.answer(tag, user)


def test_repair_touches_only_broken_node_and_keeps_scenario_rules():
    def answer(tag, user):
        if "корень сценария" in user:
            return NodeSpec(
                general_rule_ids=["R0"], constraint_rule_ids=["C1"], type="decision", label="Тяжесть",
                branches=[
                    {"label": "тяжёлый", "when": [Expr(var="severe", op="is_true")], "type": "decision", "node_label": "Препарат"},
                    {"label": "иначе", "when": "else", "type": "leaf", "node_label": "наблюдение", "rule_ids": ["R1"]},
                ],
            )
        if "#0/" in tag:
            return NodeSpec(type="leaf", label="пусто")
        return NodeSpec(type="leaf", label="препарат", rule_ids=["R2"])

    rules = [_rule("R0"), _rule("R1"), _rule("R2"), _rule("C1", "not_recommended")]
    doc, plan, vocab = _world(rules)
    llm = _RepairLLM(answer)
    forest, issues, history = assemble_forest(doc, plan, rules, vocab, llm, "m", "sys", repair_iterations=1)
    assert not [i for i in issues["s"] if i.level == "error"]
    tree = forest.trees[0]
    assert tree.general_rule_ids == ["R0"]
    assert tree.constraint_rule_ids == ["C1"]
    assert history["s"][0]["node_calls"] == 2
    assert history["s"][1]["node_calls"] == 1
    assert "s#1/s" not in llm.tags
    repair = llm.users["s#1/тяжёлый"]
    head, pending = repair.split("Правила, которые ещё нужно разместить", 1)
    placed = head.split("Уже размещённые правила", 1)[1]
    assert all(rid in placed for rid in ("R0", "R1", "C1"))
    assert '"id": "R2"' in pending
    assert all(f'"id": "{rid}"' not in pending for rid in ("R0", "R1", "C1"))


def test_branch_condition_is_repaired_on_the_decision_that_wrote_it():
    """when принадлежит узлу-условию. Метка со слэшем не должна сдвигаться на соседнюю ветвь."""
    calls = {"root": 0, "plain": 0, "slash": 0}

    def answer(tag, user):
        if "корень сценария" in user:
            calls["root"] += 1
            if calls["root"] == 1:
                return NodeSpec(type="decision", label="Форма", branches=[
                    {"label": "форма", "when": [Expr(var="severe", op="is_true")], "type": "decision", "node_label": "Обычная"},
                    {"label": "форма/тяжесть", "when": [{"var": "no_such", "op": "is_true"}], "type": "decision", "node_label": "Со слэшем"},
                    {"label": "иначе", "when": "else", "type": "gap", "node_label": "нет"},
                ])
            return NodeSpec(type="decision", label="Форма", branches=[
                {"label": "форма", "when": [Expr(var="severe", op="is_true")], "type": "leaf", "node_label": "обычная", "rule_ids": ["R1"]},
                {"label": "форма/тяжесть", "when": "else", "type": "leaf", "node_label": "тяжёлая", "rule_ids": ["R2"]},
            ])
        if "Обычная" in user:
            calls["plain"] += 1
            return NodeSpec(type="leaf", label="обычная", rule_ids=["R1"])
        calls["slash"] += 1
        return NodeSpec(type="leaf", label="тяжёлая", rule_ids=["R2"])

    rules = [_rule("R1"), _rule("R2")]
    doc, plan, vocab = _world(rules)
    forest, issues, _ = assemble_forest(doc, plan, rules, vocab, _RepairLLM(answer), "m", "sys", repair_iterations=1)
    assert not [i for i in issues["s"] if i.level == "error"]
    assert calls == {"root": 2, "plain": 1, "slash": 1}
    labels = [b.label for b in forest.trees[0].root.branches]
    assert labels == ["форма", "форма/тяжесть"]


def test_missing_rule_without_local_error_reasks_root():
    calls = {"root": 0}

    def answer(tag, user):
        if "корень сценария" not in user:
            raise AssertionError(user)
        calls["root"] += 1
        if calls["root"] == 1:
            return NodeSpec(type="decision", label="Тяжесть", branches=[
                {"label": "да", "when": [Expr(var="severe", op="is_true")], "type": "gap", "node_label": "нет"},
                {"label": "иначе", "when": "else", "type": "gap", "node_label": "нет"},
            ])
        return NodeSpec(type="decision", label="Тяжесть", branches=[
            {"label": "да", "when": [Expr(var="severe", op="is_true")], "type": "leaf", "node_label": "препарат", "rule_ids": ["R1"]},
            {"label": "иначе", "when": "else", "type": "gap", "node_label": "нет"},
        ])

    rules = [_rule("R1")]
    doc, plan, vocab = _world(rules)
    forest, issues, history = assemble_forest(doc, plan, rules, vocab, _RepairLLM(answer), "m", "sys", repair_iterations=1)
    assert not [i for i in issues["s"] if i.level == "error"]
    assert calls["root"] == 2
    assert [h["node_calls"] for h in history["s"]] == [1, 1]
    assert forest.trees[0].root.branches[0].node.rule_ids == ["R1"]


def test_router_stops_on_an_else_only_decision():
    seen: list[str] = []

    class L:
        def json(self, *, model, system, user, schema, stage, tag=""):
            seen.append(tag)
            if "маршрутизац" in user:
                return NodeSpec(type="decision", label="Дальше", branches=[
                    {"label": "иначе", "when": "else", "type": "decision", "node_label": "Дальше"},
                ])
            return NodeSpec(type="leaf", label="препарат", rule_ids=["R1"])

    rules = [_rule("R1")]
    doc, plan, vocab = _world(rules)
    forest, _, history = assemble_forest(doc, plan, rules, vocab, L(), "m", "sys", repair_iterations=0)
    assert [t for t in seen if t.startswith("router")] == ["router#0/__router__"]
    assert forest.router.root.type == "gap"
    assert history["__router__"][0]["node_calls"] == 1


def test_repeated_ref_does_not_chain():
    seen: list[str] = []

    class L:
        def json(self, *, model, system, user, schema, stage, tag=""):
            seen.append(tag)
            if "маршрутизац" in user:
                return NodeSpec(type="ref", scenario_id="s", label="лечение")
            if "корень сценария" in user:
                return NodeSpec(type="action", label="консультация", rule_ids=["R1"], has_next=True)
            return NodeSpec(type="ref", scenario_id="prophylaxis", label="профилактика", has_next=True)

    doc, plan, vocab = _world([_rule("R1")])
    forest, _, _ = assemble_forest(doc, plan, [_rule("R1")], vocab, L(), "m", "sys", repair_iterations=0)
    root = forest.trees[0].root
    assert root.type == "action" and root.next is not None
    assert root.next.type == "ref" and root.next.scenario_id == "prophylaxis"
    assert root.next.next is None
    assert [t for t in seen if t.startswith("s#")] == ["s#0/s", "s#0/next", "s#0/next"]


def test_empty_leaf_and_action_keep_mermaid_valid():
    from kr2tree.export import tree_to_mermaid
    from kr2tree.models import Branch, Node, ScenarioTree

    tree = ScenarioTree(scenario_id="s", title="t", root=Node(type="decision", label="вопрос", branches=[
        Branch(label="да", when="else", node=Node(type="leaf")),
        Branch(label="нет", when="else", node=Node(type="action")),
    ]))
    code = tree_to_mermaid(tree, {}, Vocabulary(variables=[]), {})
    assert '[""]' not in code and '("")' not in code
    assert code.count("пустой узел") == 2


def test_branch_heading_uses_the_condition_not_da():
    from kr2tree.models import Expr
    from kr2tree.to_pdf import branch_heading

    vocab = Vocabulary(variables=[Variable(name="visit_type", label="Тип визита", type="enum", values=[
        {"code": "repeat_neurologist", "label": "повторный прием врача-невролога"},
    ])])
    cond = branch_heading("да", [Expr(var="visit_type", op="==", value="repeat_neurologist")], vocab)
    assert cond.startswith("Тип визита")
    assert "да" not in cond
    assert branch_heading("иначе", "else", vocab) == "иначе"


def test_long_edge_label_is_wrapped():
    from kr2tree.export import tree_to_mermaid
    from kr2tree.models import Branch, Node, ScenarioTree

    label = "эпизодическая мигрень с большим числом дней головной боли в месяц"
    tree = ScenarioTree(scenario_id="s", title="t", root=Node(type="decision", label="форма", branches=[
        Branch(label=label, when="else", node=Node(type="leaf", label="итог")),
    ]))
    code = tree_to_mermaid(tree, {}, Vocabulary(variables=[]), {})
    assert "<br/>" in code
    assert label not in code


def test_deterministic_assembly_zero_errors_no_empty_nodes_and_full_coverage():
    from kr2tree.models import VarValue
    from kr2tree.export import tree_to_mermaid

    doc = Document(
        doc_id="d", title="t", text="", page_offsets=[0], sections=[], theses=[], tables=[],
        abbreviations={}, quality_criteria=[], age_group="взрослые",
    )
    vocab = Vocabulary(variables=[
        Variable(name="severity", label="Тяжесть", type="enum",
                 values=[VarValue(code=c, label=c) for c in ("mild", "moderate", "severe")]),
        Variable(name="cad", label="ИБС", type="bool"),
        Variable(name="rf1", label="Симптом 1", type="bool"),
        Variable(name="rf2", label="Симптом 2", type="bool"),
        Variable(name="rf3", label="Симптом 3", type="bool"),
        Variable(name="rf4", label="Симптом 4", type="bool"),
    ])
    rules = [
        Rule(id="R0", block_id="B0", scenario_id="s1", section_id="3", polarity="recommended",
             action=Action(text="общая рекомендация"), quote="q"),
        Rule(id="R1", block_id="B1", scenario_id="s1", section_id="3", polarity="recommended",
             action=Action(text="НПВП", drug_inn="ибупрофен"), quote="q",
             condition_exprs=[Expr(var="severity", op="in", value=["mild", "moderate"])]),
        Rule(id="R2", block_id="B2", scenario_id="s1", section_id="3", polarity="recommended",
             action=Action(text="триптан", drug_inn="суматриптан"), quote="q",
             condition_exprs=[Expr(var="severity", op="==", value="severe")],
             exception_exprs=[Expr(var="cad", op="is_true")]),
        Rule(id="R3", block_id="B3", scenario_id="s2", section_id="2", polarity="recommended",
             action=Action(text="МРТ 1"), quote="q", condition_exprs=[Expr(var="rf1", op="is_true")]),
        Rule(id="R4", block_id="B4", scenario_id="s2", section_id="2", polarity="recommended",
             action=Action(text="МРТ 2"), quote="q", condition_exprs=[Expr(var="rf2", op="is_true")]),
        Rule(id="R5", block_id="B5", scenario_id="s2", section_id="2", polarity="recommended",
             action=Action(text="МРТ 3"), quote="q", condition_exprs=[Expr(var="rf3", op="is_true")]),
        Rule(id="R6", block_id="B6", scenario_id="s2", section_id="2", polarity="recommended",
             action=Action(text="МРТ 4"), quote="q", condition_exprs=[Expr(var="rf4", op="is_true")]),
        Rule(id="C1", block_id="B7", scenario_id="s1", section_id="3", polarity="not_recommended",
             action=Action(text="опиоиды", drug_inn="трамадол"), quote="q"),
    ]
    plan = ScenarioPlan(scenarios=[
        Scenario(id="s2", name="Диагностика", description="поиск красных флагов", section_ids=["2"]),
        Scenario(id="s1", name="Лечение", description="купирование", section_ids=["3"]),
    ])
    forest, issues, history = assemble_forest(doc, plan, rules, vocab, None, "m", "sys", mode="deterministic")
    for key, found in issues.items():
        assert not found, f"{key}: {found}"
    assert all(h[0]["node_calls"] == 0 for h in history.values())
    for tree in forest.trees:
        code = tree_to_mermaid(tree, {r.id: r for r in rules}, vocab, {"s1": "Лечение", "s2": "Диагностика"})
        assert "пустой узел" not in code
    # Диагностика (раздел 2) должна идти первой в маршрутизаторе, лечение (раздел 3) — следом.
    assert forest.router.root.scenario_id == "s2"
    assert forest.router.root.next.scenario_id == "s1"
