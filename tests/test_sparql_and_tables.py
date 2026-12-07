"""Тесты трансляции cr: RDF-деревьев в SPARQL 1.1 и универсального извлечения решающих таблиц."""
import json
from pathlib import Path

from rdflib import Graph

from kr2tree.conditions import normalize_facts
from kr2tree.models import (
    Action, Document, Expr, Forest, Junction, Negation, Node, Rule, Scenario, ScenarioPlan, ScenarioTree,
    Table, VarValue, Variable, Vocabulary,
)
from kr2tree.assemble_det import assemble_forest_deterministic
from kr2tree.profiles.migraine_295_4 import migraine_terms
from kr2tree.rdf_engine import observation_graph
from kr2tree.rdf_terms import ATTACK, CR, PATIENT, SCT
from kr2tree.sparql import SparqlCompiler, evaluate_sparql, export_sparql_queries
from kr2tree.table_extract import TableCriteriaResult, attach_table_trees, extract_decision_tables, is_decision_table
from kr2tree.triple_model import Compiler

EXAMPLE = Path(__file__).resolve().parents[1] / "docs" / "examples" / "migraine"


def test_sparql_evaluates_table_3a_and_or_not_atleast_filter():
    vocab = Vocabulary.model_validate_json((EXAMPLE / "04_vocabulary.json").read_bytes())
    forest = Forest.model_validate_json((EXAMPLE / "05_forest.json").read_bytes())
    facts_raw = json.loads((EXAMPLE / "facts.json").read_bytes())
    terms = migraine_terms(vocab)
    program = Compiler(vocab, forest.doc_id, terms=terms).forest(forest)
    compiler = SparqlCompiler(program)
    branch1 = next(b for b in program.subjects(CR.branchIndex) if int(program.value(b, CR.branchIndex)) == 1)
    expr = program.value(branch1, CR.when)
    ask = compiler.leaf_ask_query([(expr, True)])
    assert "FILTER" in ask and "UNION" in ask and "NOT EXISTS" in ask

    for updates, expected in [
        ({}, True),
        ({"duration_hours": 72}, True),
        ({"duration_hours": 72.01}, False),
        ({"pulsating": False}, False),
        ({"phonophobia": False}, False),
        ({"better_explained_by_other_diagnosis": True}, False),
    ]:
        data, _ = observation_graph(normalize_facts({**facts_raw, **updates}, vocab), vocab, ATTACK, terms=terms)
        assert bool(data.query(ask)) is expected, updates


def test_sparql_select_returns_matching_leaf_on_deterministic_tree():
    doc = Document(
        doc_id="demo", title="Демо", text="", page_offsets=[0], sections=[], theses=[], tables=[],
        abbreviations={}, quality_criteria=[], age_group="взрослые",
    )
    vocab = Vocabulary(variables=[
        Variable(name="severity", label="Тяжесть", type="enum",
                 values=[VarValue(code="mild", label="лёгкий"), VarValue(code="severe", label="тяжёлый")]),
        Variable(name="cad", label="ИБС", type="bool", ontology_uri=str(SCT["414545008"])),
    ])
    rules = [
        Rule(id="R1", block_id="B1", scenario_id="acute", section_id="3", polarity="recommended",
             action=Action(text="ибупрофен 400 мг", drug_inn="ибупрофен"), quote="q",
             condition_exprs=[Expr(var="severity", op="==", value="mild")]),
        Rule(id="R2", block_id="B2", scenario_id="acute", section_id="3", polarity="recommended",
             action=Action(text="суматриптан 50 мг", drug_inn="суматриптан"), quote="q",
             condition_exprs=[Expr(var="severity", op="==", value="severe")],
             exception_exprs=[Expr(var="cad", op="is_true")]),
    ]
    plan = ScenarioPlan(scenarios=[Scenario(id="acute", name="Купирование", description="приступ", section_ids=["3"])])
    forest, _, _ = assemble_forest_deterministic(doc, plan, rules, vocab)
    program = Compiler(vocab, doc.doc_id).forest(forest, rules)

    queries = export_sparql_queries(program, scenario="acute")
    assert len(queries) == 2

    # Пациент 1: тяжёлый приступ без ИБС -> срабатывает лист с R2
    p1, _ = observation_graph({"severity": "severe", "cad": False}, vocab, PATIENT)
    hits1 = evaluate_sparql(program, p1, scenario="acute")
    assert [h["rule_ids"] for h in hits1] == [["R2"]]

    # Пациент 2: тяжёлый приступ С ИБС (противопоказание!) -> R2 не должен сработать!
    p2, _ = observation_graph({"severity": "severe", "cad": True}, vocab, PATIENT)
    hits2 = evaluate_sparql(program, p2, scenario="acute")
    assert hits2 == []

    # Пациент 3: лёгкий приступ -> срабатывает лист с R1
    p3, _ = observation_graph({"severity": "mild", "cad": True}, vocab, PATIENT)
    hits3 = evaluate_sparql(program, p3, scenario="acute")
    assert [h["rule_ids"] for h in hits3] == [["R1"]]


def test_is_decision_table_and_generic_table_extractor():
    t_diag = Table(id="3а", caption="Таблица 3а. Диагностические критерии мигрени без ауры",
                   text="A. 5 приступов B. 4-72 ч C. 2 из 4 характеристик", start=0)
    t_tnm = Table(id="3", caption="Таблица 3. Рак желудка: группировка по стадиям (TNM)",
                  text="Стадия 0: Tis N0 M0; Стадия IA: T1 N0 M0", start=100,
                  cells=[["Стадия", "cT", "cN", "cM"], ["0", "Tis", "N0", "M0"], ["IA", "T1", "N0", "M0"]])
    t_drug = Table(id="6а", caption="Таблица 6а. Лекарственные средства, рекомендованные для купирования",
                   text="Ибупрофен Разовая доза 400 мг внутрь", start=200)
    t_uur = Table(id="П2", caption="Таблица П2. Шкала оценки уровней убедительности рекомендаций (УУР)",
                  text="A Сильная рекомендация B Условная рекомендация C Слабая рекомендация", start=300)
    assert is_decision_table(t_diag) is True
    assert is_decision_table(t_tnm) is True
    assert is_decision_table(t_drug) is False
    assert is_decision_table(t_uur) is False

    class MockLLM:
        def json(self, *, model, system, user, schema, stage, tag=""):
            assert schema is TableCriteriaResult
            return TableCriteriaResult.model_validate({
                "variables": [
                    {"name": "ct", "label": "Категория cT", "type": "enum",
                     "values": [{"code": "Tis", "label": "Tis"}, {"code": "T1", "label": "T1"}]},
                    {"name": "cn", "label": "Категория cN", "type": "enum",
                     "values": [{"code": "N0", "label": "N0"}, {"code": "N1", "label": "N1"}]},
                    {"name": "cm", "label": "Категория cM", "type": "enum",
                     "values": [{"code": "M0", "label": "M0"}, {"code": "M1", "label": "M1"}]},
                ],
                "outcomes": [{
                    "code": "IA", "label": "Стадия IA", "category": "stage",
                    "condition": {"kind": "and", "operands": [
                        {"var": "ct", "op": "==", "value": "T1"},
                        {"var": "cn", "op": "==", "value": "N0"},
                        {"var": "cm", "op": "==", "value": "M0"},
                    ]},
                    "quote": "Стадия IA: T1 N0 M0",
                }],
            })

    doc = Document(doc_id="stomach", title="Рак желудка", text="", page_offsets=[0], sections=[], theses=[],
                   tables=[t_tnm, t_drug], abbreviations={}, quality_criteria=[])
    vocab, trees = extract_decision_tables(doc, Vocabulary(variables=[]), MockLLM(), "m", "sys")
    assert len(trees) == 1 and trees[0].scenario_id == "tbl_3_ia"
    forest = attach_table_trees(
        Forest(doc_id="stomach", title="Рак желудка",
               trees=[ScenarioTree(scenario_id="diagnosis", title="Диагностика", root=Node(type="leaf", label="д"))]),
        trees,
    )
    program = Compiler(vocab, "stomach").forest(forest)
    p_ia, _ = observation_graph({"ct": "T1", "cn": "N0", "cm": "M0"}, vocab, PATIENT)
    hits = evaluate_sparql(program, p_ia, scenario="tbl_3_ia")
    assert len(hits) == 1 and hits[0]["diagnosis_code"] == "IA" and hits[0]["label"] == "Стадия IA"
    p_other, _ = observation_graph({"ct": "T1", "cn": "N1", "cm": "M0"}, vocab, PATIENT)
    assert evaluate_sparql(program, p_other, scenario="tbl_3_ia") == []
