"""Выполнение диагностических деревьев и переход к существующему сценарию."""
from __future__ import annotations

from collections.abc import Mapping

from .conditions import Observations, branch_formula, evaluate_condition, observation_results
from .models import (
    Condition, CriterionCount, Forest, Junction, Negation, ObservationCount, SourcedCriterion, Vocabulary,
)
from .profiles.migraine_295_4 import migraine_terms, prepare_migraine_facts
from .rdf_engine import observation_graph, run_rdf
from .triple_model import Compiler


def _explain(formula: Condition, facts: Mapping[str, object]) -> list[dict]:
    if isinstance(formula, SourcedCriterion):
        result = {
            "criterion": formula.code, "label": formula.label, "page": formula.page,
            "source_uri": formula.source_uri, "result": evaluate_condition(formula.operand, facts),
        }
        if evidence := _explain(formula.operand, facts):
            result["evidence"] = evidence
        return [result]
    if isinstance(formula, ObservationCount):
        complete, results = observation_results(formula, facts)
        collection = facts.get(formula.collection)
        evidence = {
            "collection": formula.collection,
            "minimum": formula.min_count,
            "consecutive": formula.consecutive,
            "complete": complete,
            "result": evaluate_condition(formula, facts),
            "records": results,
        }
        if formula.where is not None and isinstance(collection, Observations):
            if formula.collection in ("dx_attacks", "dx_months"):
                details = {key: _explain(formula.where, row) for key, row in collection.rows.items()}
                if any(details.values()):
                    evidence["criteria_by_record"] = details
        return [evidence]
    if isinstance(formula, Negation):
        return _explain(formula.operand, facts)
    if isinstance(formula, (Junction, CriterionCount)):
        operands = formula.operands if isinstance(formula, Junction) else formula.criteria
        return [value for child in operands for value in _explain(child, facts)]
    return []


def evaluate_case(forest: Forest, vocab: Vocabulary, raw_facts: dict, terms=None) -> dict:
    trees = {tree.scenario_id: tree for tree in forest.trees}
    entry = trees.get("diagnosis")
    if not entry or not entry.diagnostic_checks or not entry.result_router:
        raise ValueError("В сохранённом лесу нет диагностического профиля КР «Мигрень» 295_4")
    facts = prepare_migraine_facts(raw_facts)
    merged_terms = migraine_terms(vocab, terms)
    data, _ = observation_graph(facts, vocab, terms=merged_terms)
    result = run_rdf(Compiler(vocab, forest.doc_id, terms=merged_terms).forest(forest), data, "diagnosis")
    for check in result["checks"]:
        tree = trees["dx_" + check["code"].replace(".", "_")]
        check["label"] = tree.title
        branch = tree.root.branches[0]
        outcome = branch.node.diagnostic_outcome
        ontology_uri = (terms or {}).get("diagnosis/" + outcome.code, {}).get("uri") or outcome.ontology_uri
        if ontology_uri:
            check["ontology_uri"] = ontology_uri
        check["criteria"] = _explain(branch_formula(branch.when), facts)
    return result
