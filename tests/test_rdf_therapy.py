from pathlib import Path

import pytest
from pydantic import TypeAdapter
from rdflib import Graph, Literal

from kr2tree.models import Forest, Rule, Vocabulary
from kr2tree.profiles.migraine_295_4 import SOURCE, migraine_terms
from kr2tree.rdf_engine import run_rdf
from kr2tree.rdf_paths import Paths
from kr2tree.rdf_terms import CR, SCT
from kr2tree.triple_model import Compiler

ROOT = Path(__file__).resolve().parents[1]


def test_real_rule_r032_guard_and_contraindication():
    saved = ROOT / "data/runs/KR295_4"
    if not (saved / "04_rules_normalized.json").exists():
        pytest.skip("нет сохранённого прогона КР «Мигрень»")
    forest = Forest.model_validate_json((saved / "05_forest.json").read_bytes())
    vocabulary = Vocabulary.model_validate_json((saved / "04_vocabulary.json").read_bytes())
    rules = TypeAdapter(list[Rule]).validate_json((saved / "04_rules_normalized.json").read_bytes())
    terms = migraine_terms(vocabulary)
    g = Compiler(vocabulary, forest.doc_id, terms=terms, source_uri=SOURCE).forest(
        forest, [r for r in rules if r.id in {"R032.01", "R024.01"}]
    )
    data = Graph().parse(ROOT / "docs/examples/migraine/therapy_r032.ttl")
    case = "urn:cr:case:"
    for patient, predicate in [
        ("patient", CR.contraindicatedDrug), ("patient-clear", CR.prescribedDrug), ("patient-undocumented", None),
    ]:
        result = run_rdf(g, data, "acute_attack", "R032.01", case + patient)
        expected = [[case + patient, str(predicate), str(SCT["395892000"])]] if predicate else []
        assert result["decisions"] == expected
    result = run_rdf(g, data, "acute_attack", "R024.01", case + "patient-clear", case + "attack-moderate")
    assert result["decisions"] == [[case + "patient-clear", str(CR.prescribedDrug), str(SCT["387207008"])]]
    rule = g.value(predicate=CR.ruleId, object=Literal("R032.01"))
    assert g.value(rule, CR.sourcePage) == Literal(33)
    assert g.value(rule, CR.exceptionSource) is not None
    assert not Paths(g).feasible([(g.value(rule, CR.excluded), True), (g.value(rule, CR.when), True)])
