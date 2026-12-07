from kr2tree.logic import PathState, validate_expr
from kr2tree.models import Action, Branch, Expr, Node, Rule, ScenarioTree, VarValue, Variable, Vocabulary
from kr2tree.verify import check_tree

VOCAB = Vocabulary(variables=[
    Variable(name="severity", label="Тяжесть", type="enum",
             values=[VarValue(code=c, label=c) for c in ("mild", "moderate", "severe")]),
    Variable(name="days", label="Дней с ГБ", type="number", unit="дн/мес"),
    Variable(name="cad", label="ИБС", type="bool"),
    Variable(name="symptoms", label="Симптомы", type="set",
             values=[VarValue(code=c, label=c) for c in ("nausea", "vomiting", "aura")]),
])


def E(var, op, value=None):
    return Expr(var=var, op=op, value=value)


def rule(rid, conds=(), exc=(), polarity="recommended", inn=None):
    return Rule(id=rid, block_id="B1", scenario_id="s", section_id="3", polarity=polarity,
                action=Action(text=rid, drug_inn=inn), quote="q", condition_exprs=list(conds), exception_exprs=list(exc))


def test_validate_expr():
    assert validate_expr(E("severity", "in", ["mild"]), VOCAB) is None
    assert validate_expr(E("severity", "in", ["huge"]), VOCAB)
    assert validate_expr(E("days", ">=", "8"), VOCAB)
    assert validate_expr(E("cad", ">", 1), VOCAB)
    assert validate_expr(E("nope", "is_true"), VOCAB)


def test_path_state():
    s = PathState(VOCAB).with_exprs([E("severity", "in", ["mild", "moderate"]), E("days", ">=", 8)])
    assert s.contradicts(E("severity", "==", "severe"))
    assert not s.contradicts(E("severity", "==", "mild"))
    assert s.contradicts(E("days", "<", 8))
    assert s.entails(E("days", ">", 5))
    els = PathState(VOCAB).with_negations([[E("severity", "in", ["mild", "moderate"])]])
    assert els.entails(E("severity", "==", "severe"))


def test_contains_any_of():
    s = PathState(VOCAB).with_exprs([E("symptoms", "contains", ["nausea", "vomiting"])])
    assert s.contradicts(E("symptoms", "not_contains", ["nausea", "vomiting"]))
    assert not s.contradicts(E("symptoms", "contains", "nausea"))
    only_nausea = PathState(VOCAB).with_exprs([E("symptoms", "contains", "nausea")])
    assert only_nausea.entails(E("symptoms", "contains", ["nausea", "vomiting"]))


def make_tree(severe_leaf_rules):
    return ScenarioTree(scenario_id="s", title="s", root=Node(type="decision", label="тяжесть", branches=[
        Branch(label="лёгкий/средний", when=[E("severity", "in", ["mild", "moderate"])],
               node=Node(type="leaf", rule_ids=["R1"])),
        Branch(label="тяжёлый", when="else", node=Node(type="leaf", rule_ids=severe_leaf_rules)),
    ]))


def test_check_tree_ok():
    rules = {"R1": rule("R1", [E("severity", "in", ["mild", "moderate"])]),
             "R2": rule("R2", [E("severity", "==", "severe")], [E("cad", "is_true")])}
    errors = [i for i in check_tree(make_tree(["R2"]), rules, VOCAB, {"s"}) if i.level == "error"]
    assert errors == []


def test_check_tree_detects_errors():
    rules = {"R1": rule("R1", [E("severity", "in", ["mild", "moderate"])]),
             "R2": rule("R2", [E("severity", "==", "severe")]),
             "R3": rule("R3", [E("severity", "==", "mild")])}
    codes = {i.code for i in check_tree(make_tree(["R3", "R9"]), rules, VOCAB, {"s"}) if i.level == "error"}
    assert {"rule_contradicts_path", "unknown_rule", "uncovered_rules"} <= codes


def test_broad_constraint_and_polarity_conflict():
    tree = ScenarioTree(
        scenario_id="s", title="s",
        constraint_rule_ids=["BAN"],
        root=Node(type="leaf", rule_ids=["OK"]),
    )
    rules = {
        "OK": rule("OK", inn="дексаметазон"),
        "BAN": rule("BAN", [E("cad", "is_true")], polarity="not_recommended", inn="дексаметазон"),
    }
    codes = {i.code for i in check_tree(tree, rules, VOCAB, {"s"}) if i.level == "error"}
    assert "broad_constraint" in codes
    leaf = ScenarioTree(scenario_id="s", title="s", root=Node(
        type="leaf", rule_ids=["OK"], constraint_rule_ids=["BAN"]))
    rules["BAN"] = rule("BAN", polarity="not_recommended", inn="дексаметазон")
    codes = {i.code for i in check_tree(leaf, rules, VOCAB, {"s"}) if i.level == "error"}
    assert "polarity_conflict" in codes


def test_rule_excluded_on_path():
    tree = ScenarioTree(scenario_id="s", title="s", root=Node(type="decision", label="ИБС", branches=[
        Branch(label="да", when=[E("cad", "is_true")], node=Node(type="leaf", rule_ids=["R2"])),
        Branch(label="нет", when="else", node=Node(type="gap", label="?")),
    ]))
    rules = {"R2": rule("R2", [], [E("cad", "is_true")])}
    codes = {i.code for i in check_tree(tree, rules, VOCAB, {"s"})}
    assert "rule_excluded_on_path" in codes
