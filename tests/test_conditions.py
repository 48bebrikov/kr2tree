import json
from pathlib import Path

import pytest
from rdflib import Graph, Literal, RDF
from rdflib.compare import isomorphic

from kr2tree.conditions import ConditionPath, evaluate_decision, normalize_facts, validate_condition
from kr2tree.models import CriterionCount, Expr, Forest, Vocabulary
from kr2tree.profiles.migraine_295_4 import migraine_terms
from kr2tree.rdf import conditions_graph
from kr2tree.rdf_engine import Engine, as_dnf, observation_graph, operands, triple
from kr2tree.rdf_paths import Paths
from kr2tree.rdf_terms import ATTACK, CR, QUDT, SCT, VALUE

EXAMPLE = Path(__file__).resolve().parents[1] / "docs" / "examples" / "migraine"
VOCAB = Vocabulary.model_validate_json((EXAMPLE / "04_vocabulary.json").read_text(encoding="utf-8"))
FOREST = Forest.model_validate_json((EXAMPLE / "05_forest.json").read_text(encoding="utf-8"))
NODE = FOREST.trees[0].root
FACTS = json.loads((EXAMPLE / "facts.json").read_text(encoding="utf-8"))
TERMS = migraine_terms(VOCAB)


@pytest.mark.parametrize(("updates", "status", "selected"), [
    ({}, "selected", 1),
    ({"duration_hours": 72}, "selected", 1),
    ({"duration_hours": 72.01}, "selected", 2),
    ({"pulsating": None}, "unknown", None),
    ({"pulsating": False}, "selected", 2),
    ({"better_explained_by_other_diagnosis": None}, "unknown", None),
    ({"phonophobia": False}, "selected", 2),
    ({"unilateral": False, "pulsating": False, "activity_avoided": True, "activity_aggravates": True}, "selected", 2),
])
def test_evaluate_criteria_from_table_3a(updates, status, selected):
    result = evaluate_decision(NODE, VOCAB, FACTS | updates)
    assert (result["status"], result["selected"]) == (status, selected)


def test_evaluate_rejects_incompatible_unit():
    with pytest.raises(ValueError, match="duration_hours"):
        evaluate_decision(NODE, VOCAB, FACTS | {"duration_hours": {"value": 4, "unit": "s"}})


def test_count_constraints_and_not_equal_follow_from_path():
    left = Expr(var="unilateral", op="is_true")
    right = Expr(var="pulsating", op="is_true")
    exactly_one = CriterionCount(kind="count", min_count=1, max_count=1, criteria=[left, right])
    state = ConditionPath(VOCAB).require(exactly_one).require(left)
    assert state.feasible()
    assert state.contradicts(right)
    assert state.entails(Expr(var="pulsating", op="is_false"))
    duplicate = exactly_one.model_copy(update={"criteria": [left, left]})
    assert validate_condition(duplicate, VOCAB) is not None

    threshold = Expr(var="duration_hours", op="==", value=4)
    four_or_more = Expr(var="duration_hours", op=">=", value=4)
    above_four = Expr(var="duration_hours", op=">", value=4)
    assert ConditionPath(VOCAB).require(threshold, False).require(four_or_more).entails(above_four)


def test_rdf_links_and_types_match_the_example():
    g = Graph().parse(data=json.dumps(conditions_graph(FOREST, VOCAB, terms=TERMS)), format="json-ld")
    assert isomorphic(g, Graph().parse(EXAMPLE / "06_conditions.jsonld", format="json-ld"))
    count = g.value(predicate=RDF.type, object=CR.AtLeast)
    assert len(operands(g, count)) == 4 and g.value(count, CR.minimum) == Literal(2)
    assert all(len(clause) == 2 for clause in as_dnf(g, count))
    assert any(triple(g, node) == (ATTACK, CR.hasSymptom, SCT["409668002"])
               for node in g.subjects(RDF.type, CR.TriplePattern))
    lower = g.value(predicate=CR.operator, object=Literal(">="))
    upper = g.value(predicate=CR.operator, object=Literal("<="))
    assert triple(g, g.value(lower, CR.pattern)) == (ATTACK, CR.durationHours, VALUE)
    assert (CR.durationHours, CR.unit, QUDT.HR) in g
    assert not Paths(g).feasible([(lower, True), (lower, False)])
    assert Paths(g).feasible([(lower, True), (upper, True)])
    for hours, expected in [(3.99, False), (4, True), (72, True), (72.01, False), (None, None)]:
        data, env = observation_graph(normalize_facts({**FACTS, "duration_hours": hours}, VOCAB), VOCAB, ATTACK, terms=TERMS)
        engine = Engine(g, data, env)
        assert engine.truth(g.value(g.value(predicate=CR.branchIndex, object=Literal(1)), CR.when)) is expected
