import json
from pathlib import Path

import pytest
from rdflib import Graph, Literal, RDF, URIRef

from kr2tree.diagnosis import evaluate_case
from kr2tree.models import Forest, Node, ScenarioTree, Vocabulary
from kr2tree.profiles.migraine_295_4 import DRUGS, integrate_migraine, migraine_terms
from kr2tree.rdf import conditions_graph, scenario_node_uri
from kr2tree.rdf_engine import triple
from kr2tree.rdf_terms import CR, PATIENT, SCT
from kr2tree.verify import check_diagnostic_trees


@pytest.fixture
def profile():
    scenarios = [
        ScenarioTree(scenario_id=name, title=name, root=Node(type="leaf", label=name))
        for name in ("diagnosis", "acute_attack", "prophylaxis", "medication_overuse_headache")
    ]
    route = ScenarioTree(scenario_id="__router__", title="Маршрутизатор",
                         root=Node(type="ref", scenario_id="diagnosis"))
    forest = Forest(doc_id="KR295_4", title="Мигрень", trees=scenarios, router=route)
    return integrate_migraine(forest, Vocabulary(variables=[]))


@pytest.fixture
def case():
    return json.loads((Path(__file__).resolve().parents[1] /
                       "docs/examples/migraine/case_chronic_moh.json").read_bytes())


def outcome(result, code):
    return next(item for item in result["checks"] if item["code"] == code)


def test_full_case_counts_attacks_and_routes_both_diagnoses(profile, case):
    result = evaluate_case(*profile, case)
    assert [item["code"] for item in result["diagnoses"]] == ["1.3", "8.2.2"]
    assert result["route"]["scenario_id"] == "medication_overuse_headache"
    assert outcome(result, "1.1")["status"] == "met"
    assert outcome(result, "1.2")["status"] == "not_met"
    history = outcome(result, "1.1")["criteria"][0]["evidence"][0]["records"]
    assert history == {**{f"A{i}": "true" for i in range(1, 6)}, "A6": "false"}


@pytest.mark.parametrize(("phonophobia", "expected"), [(False, "not_met"), (None, "insufficient_data")])
def test_one_migrainous_attack_cannot_borrow_a_symptom_from_another(profile, case, phonophobia, expected):
    case["dx_attacks"][0]["dx_phonophobia"] = phonophobia
    result = evaluate_case(*profile, case)
    assert outcome(result, "1.1")["status"] == expected


def test_incomplete_attack_collection_preserves_uncertainty(profile, case):
    case["dx_attacks"] = {"items": case["dx_attacks"][:4], "complete": False}
    assert outcome(evaluate_case(*profile, case), "1.1")["status"] == "insufficient_data"
    case["dx_attacks"]["items"] = [*case["dx_attacks"]["items"],
                                    {**case["dx_attacks"]["items"][0], "id": "A5"}]
    assert outcome(evaluate_case(*profile, case), "1.1")["status"] == "met"


@pytest.mark.parametrize(("spread", "expected"), [(5, "not_met"), (6, "met")])
def test_aura_counts_qualified_attacks_and_aphasia_is_unilateral(profile, spread, expected):
    symptom = {
        "id": "s1", "dx_aura_kind": "aphasia", "dx_aura_reversible": True, "dx_aura_spread_minutes": spread,
        "dx_aura_duration_minutes": 60, "dx_aura_unilateral": False, "dx_aura_positive": False,
    }
    case = {
        "dx_attacks": [{"id": key, "dx_aura_symptoms": [symptom], "dx_headache_occurred": False}
                       for key in ("A1", "A2")],
        "dx_months": [], "dx_medication_use": [], "dx_other_explains_1_2": False, "dx_ongoing_attack": True,
    }
    result = evaluate_case(*profile, case)
    assert outcome(result, "1.2")["status"] == expected
    if expected == "met":
        assert result["route"]["scenario_id"] == "acute_attack"


def test_chronic_requires_three_consecutive_qualifying_months(profile, case):
    case["dx_months"][1]["dx_headache_days"] = case["dx_months"][1]["dx_headache_days"][:7]
    assert outcome(evaluate_case(*profile, case), "1.3")["status"] == "not_met"


def test_table_4a_uses_strict_source_limits(profile, case):
    case["dx_months"][-1]["dx_headache_days"].pop()
    result = evaluate_case(*profile, case)
    assert outcome(result, "8.2")["status"] == "not_met"
    assert all(not item["code"].startswith("8.2.") for item in result["checks"])


@pytest.mark.parametrize(("months", "expected"), [(3, "not_met"), (3.25, "met")])
def test_moh_duration_is_strictly_more_than_three_months(profile, case, months, expected):
    case["dx_medication_use"][0]["dx_use_duration_months"] = months
    assert outcome(evaluate_case(*profile, case), "8.2")["status"] == expected


@pytest.mark.parametrize(("code", "group", "minimum"), [(code, group, days) for code, group, days, _, _ in DRUGS])
def test_every_table_4b_group_can_reach_its_leaf(profile, case, code, group, minimum):
    case["dx_medication_use"][0].update(dx_drug_group=group, dx_use_days_per_month=minimum)
    assert outcome(evaluate_case(*profile, case), code)["status"] == "met"
    case["dx_medication_use"][0]["dx_use_days_per_month"] = minimum - 1
    assert outcome(evaluate_case(*profile, case), "8.2")["status"] == "not_met"


def test_group_cannot_inherit_other_groups_duration_or_override_specific_code(profile, case):
    case["dx_medication_use"] += [
        {"id": "combined", "dx_drug_group": "multiple_known", "dx_use_days_per_month": 11, "dx_use_duration_months": 4},
        {"id": "aspirin", "dx_drug_group": "aspirin", "dx_use_days_per_month": 16, "dx_use_duration_months": 3},
    ]
    result = evaluate_case(*profile, case)
    assert outcome(result, "8.2.6")["status"] == "not_met"
    assert outcome(result, "8.2.3.2.1")["status"] == "not_met"


def test_case_rejects_duplicate_attacks_dates_and_computed_inputs(profile, case):
    with pytest.raises(ValueError, match="повторяющийся id"):
        evaluate_case(*profile, case | {"dx_attacks": [case["dx_attacks"][0]] * 5})
    with pytest.raises(ValueError, match="последовательными"):
        evaluate_case(*profile, case | {"dx_months": case["dx_months"][::2]})
    with pytest.raises(ValueError, match="вычисляются"):
        evaluate_case(*profile, case | {"dx_found_migraine": True})


def test_rdf_connects_source_conditions_results_and_router(profile, case):
    forest, vocab = profile
    assert all(not issues for issues in check_diagnostic_trees(forest, vocab).values())
    assert integrate_migraine(forest, vocab) == profile
    result = evaluate_case(*profile, case)
    g = Graph().parse(data=json.dumps(conditions_graph(forest, vocab, terms=migraine_terms(vocab))), format="json-ld")
    assert result["entry_uri"] == scenario_node_uri(forest.doc_id, "diagnosis")
    assert (URIRef(scenario_node_uri(forest.doc_id, "__router__", group="router")),
            CR.referencesScenario, URIRef(result["entry_uri"])) in g
    assert (URIRef(result["route"]["leaf_uri"]), CR.referencesScenario, URIRef(result["route"]["target_uri"])) in g
    assert len(list(g.objects(URIRef(outcome(result, "8.2")["leaf_uri"]), CR.hasDiagnosticCheck))) == len(DRUGS)
    criterion = g.value(predicate=CR.criterionCode, object=Literal("3а.A"))
    assert g.value(criterion, CR.sourcePage) == Literal(16)
    count = g.value(criterion, CR.operand)
    assert g.value(count, CR.minimum) == Literal(5)
    assert triple(g, g.value(count, CR.pattern))[1] == CR.hasAttack
    chronic = outcome(result, "1.3")
    assert triple(g, g.value(URIRef(chronic["leaf_uri"]), CR.emits)) == (PATIENT, CR.hasDiagnosis, SCT["427419006"])
    assert g.value(URIRef(chronic["leaf_uri"]), CR.classificationURI) == URIRef(chronic["classification_uri"])
    assert result["diagnoses"][0]["ontology_uri"] == chronic["ontology_uri"]
    assert "ontology_uri" not in outcome(result, "8.2.2")

    old_photo = vocab.get("dx_photophobia").model_copy(
        update={"ontology_uri": "http://purl.obolibrary.org/obo/HP_0000613"}
    )
    old_vocab = vocab.model_copy(update={
        "variables": [old_photo if item.name == old_photo.name else item for item in vocab.variables],
    })
    assert integrate_migraine(forest, old_vocab) == profile
