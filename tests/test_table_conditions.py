import itertools
import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from kr2tree.conditions import evaluate_condition
from kr2tree.html_tables import attach_tables
from kr2tree.models import Document, Rule
from kr2tree.profiles.migraine_295_4 import (
    PROFILE_VOCABULARY,
    bind_table_rules,
    migraine_terms,
    prepare_migraine_facts,
    table_formulas,
)
from kr2tree.rdf_engine import Engine, observation_graph
from kr2tree.triple_model import Compiler


ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "data/runs/KR295_4"


def document(source=None):
    doc = Document.model_validate_json((RUN / "01_document.json").read_bytes())
    if source:
        attach_tables(doc, ROOT / source)
    return doc


def test_markdown_preserves_all_numbered_html_tables_and_notes():
    md, html = document("КР_migren.md"), document("КР_migren.html")
    assert len(md.tables) == 15
    for left, right in zip(md.tables, html.tables, strict=True):
        assert left.cells and (left.cells, left.notes) == (right.cells, right.notes)
    drugs = next(t for t in md.tables if t.id == "6а")
    assert len(drugs.cells[1:]) == 7
    assert next(row[1] for row in drugs.cells if row[0].startswith("Кетопрофен")) == "75 мг или 150 мг внутрь"


@pytest.mark.parametrize("source", [None, "КР_migren.md"])
def test_source_conditions_and_bound_rules_preserve_attack_scoping(source):
    doc = document(source)
    formulas = table_formulas(doc)
    assert len(formulas) == 16
    rules = TypeAdapter(list[Rule]).validate_json((RUN / "04_rules_normalized.json").read_bytes())
    bind_table_rules(doc, rules, formulas)
    rule = next(r for r in rules if r.id == "R001.02")
    assert rule.condition_formula == formulas["1.1"] and rule.condition_exprs == []
    terms = migraine_terms(PROFILE_VOCABULARY)
    compiler = Compiler(PROFILE_VOCABULARY, doc.doc_id, terms=terms)
    _, eligible, _, _, _ = compiler.rule(rule)
    symptoms = ["dx_nausea", "dx_vomiting", "dx_photophobia", "dx_phonophobia"]
    case = json.loads((ROOT / "docs/examples/migraine/case_chronic_moh.json").read_bytes())
    case = {key: case[key] for key in ("dx_attacks", "dx_other_explains_1_1")}
    for flags in itertools.product((False, True), repeat=4):
        for attack in case["dx_attacks"]:
            attack.update(zip(symptoms, flags))
        expected = flags[0] or flags[1] or (flags[2] and flags[3])
        facts = prepare_migraine_facts(case)
        actual = evaluate_condition(rule.condition_formula, facts)
        assert actual == ("true" if expected else "false"), flags
        graph, bindings = observation_graph(facts, PROFILE_VOCABULARY, terms=terms)
        assert Engine(compiler.g, graph, bindings).truth(eligible) is expected

    for attack in case["dx_attacks"]:
        attack.update(dx_nausea=False, dx_vomiting=False, dx_photophobia=True)
        attack.pop("dx_phonophobia", None)
    facts = prepare_migraine_facts(case)
    graph, bindings = observation_graph(facts, PROFILE_VOCABULARY, terms=terms)
    assert Engine(compiler.g, graph, bindings).truth(eligible) is None


def test_changed_source_thresholds_and_connective_change_the_formula():
    doc = document("КР_migren.md")
    table = next(t for t in doc.tables if t.id == "3а")
    table.cells = [[c.replace("5 приступов", "6 приступов").replace("фотофобия и фонофобия", "фотофобия или фонофобия")
                    for c in row] for row in table.cells]
    formula = table_formulas(doc)["1.1"]
    assert formula.operands[0].operand.min_count == 6
    case = json.loads((ROOT / "docs/examples/migraine/case_chronic_moh.json").read_bytes())
    assert evaluate_condition(formula, prepare_migraine_facts(case)) == "true"
    table.cells[-2] = ["2. неизвестный симптом"]
    with pytest.raises(ValueError, match="3а.D.2"):
        table_formulas(doc)


def test_added_drug_qualifier_is_not_dropped():
    doc = document("КР_migren.md")
    table = next(t for t in doc.tables if t.id == "4б")
    table.cells[1][-1] += " только у взрослых старше 60 лет"
    with pytest.raises(ValueError, match="4б.8.2.1"):
        table_formulas(doc)
