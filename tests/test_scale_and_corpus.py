"""Тесты промышленного масштабирования: HTML-вход, универсальный ATC, кросс-КР SPARQL, UUR/UDD, реестр и маршрутизатор."""
import json
from pathlib import Path

from rdflib import Graph, Literal, Namespace, OWL, RDF, RDFS, XSD

from kr2tree.assemble_det import assemble_forest_deterministic
from kr2tree.corpus import build_corpus, route_guidelines
from kr2tree.drug_references import lookup_atc_rxnav, supplement_drug
from kr2tree.grounding import UNITS, qualifier_name
from kr2tree.models import (
    Action, Document, Expr, Junction, Rule, Scenario, ScenarioPlan, VarValue, Variable, Vocabulary,
)
from kr2tree.rdf_terms import ATC, CR, PATIENT, SCT, local
from kr2tree.registry import SharedVocabularyRegistry
from kr2tree.segment import segment_html
from kr2tree.sparql import SparqlCompiler, evaluate_sparql, rules_by_evidence_sparql
from kr2tree.triple_model import Compiler


def test_segment_html_parses_minzdrav_structure(tmp_path):
    html = """<!doctype html><html><body>
    <div class="v-card-text">
      <div class="clin-rec-doc__content">
        <div>Тестовая нозология</div>
        <div>Год утверждения 2026 Возрастная категория Взрослые</div>
      </div>
      <div class="clin-rec-doc__content">
        <p id="doc_crat_info_1_4" class="block_title2Mob">1.4 Особенности кодирования</p>
        <p>Коды по МКБ-10: C16.1, C16.2.</p>
      </div>
      <div class="clin-rec-doc__content">
        <p id="doc_diag_2" class="block_title2Mob">2. Диагностика</p>
        <p>Рекомендуется проведение ФГДС всем пациентам с подозрением на опухоль. Уровень убедительности рекомендаций – A (уровень достоверности доказательств – 1)</p>
      </div>
      <div class="clin-rec-doc__content">
        <p id="doc_criteria" class="block_title2Mob">Критерии оценки качества медицинской помощи</p>
        <table><tr><td>1</td><td>Выполнена ФГДС</td><td>Да/Нет</td></tr></table>
      </div>
    </div></body></html>"""
    p = tmp_path / "sample_kr.html"
    p.write_text(html, encoding="utf-8")
    doc = segment_html(p, "KR_test")
    assert doc.title == "Тестовая нозология"
    assert doc.year == "2026"
    assert doc.mkb_codes == ["C16.1", "C16.2"]
    assert len(doc.theses) == 1
    assert doc.theses[0].uur == "A" and doc.theses[0].udd == "1"
    assert len(doc.quality_criteria) == 1 and "ФГДС" in doc.quality_criteria[0].text


def test_universal_qualifiers_and_qudt_units():
    assert qualifier_name({"kind": "value", "label": "тяжёлый"}) == "Severe"
    assert qualifier_name({"kind": "value", "label": "средней тяжести"}) == "Moderate"
    assert qualifier_name({"kind": "value", "label": "односторонняя"}) == "Unilateral"
    assert UNITS["мм"] == "MilliM"
    assert UNITS["см"] == "CentiM"
    assert UNITS["%"] == "PERCENT"


def test_rxnav_atc_uses_local_cache_offline(tmp_path):
    import hashlib
    h = hashlib.sha256("cisplatin".encode("utf-8")).hexdigest()[:24]
    (tmp_path / f"rxnav_atc_{h}.json").write_text(
        json.dumps({"query": "Cisplatin", "codes": [["L01XA01", "Cisplatin", "exact"]]}),
        encoding="utf-8",
    )
    codes = lookup_atc_rxnav("Cisplatin", cache_dir=tmp_path, offline=True)
    assert codes == [("L01XA01", "Cisplatin", "exact")]

    term = {"kind": "drug", "label": "цисплатин", "lookup": {"display": "Cisplatin"}, "origin": "automatic", "status": "exact_designation"}
    supplement_drug(term, cache_dir=tmp_path, offline=True)
    assert any(m["code"] == "L01XA01" and m["uri"] == str(ATC["L01XA01"]) for m in term.get("matches", []))


def test_sparql_unified_numeric_interval_and_cross_kr_has_finding_and_uur_order():
    doc = Document(
        doc_id="demo", title="Демо", text="", page_offsets=[0], sections=[], theses=[], tables=[],
        abbreviations={}, quality_criteria=[], age_group="взрослые",
    )
    vocab = Vocabulary(variables=[
        Variable(name="dur", label="Длительность", type="number", unit="ч"),
        Variable(name="sym", label="Симптомы", type="set",
                 values=[VarValue(code="nausea", label="тошнота", ontology_uri=str(SCT["422587007"]))]),
    ])
    rules = [
        Rule(
            id="R1", block_id="B1", scenario_id="diag", section_id="2", polarity="recommended",
            uur="B", udd="2",
            action=Action(text="назначение B2"), quote="q1",
            condition_exprs=[
                Expr(var="dur", op=">=", value=4),
                Expr(var="dur", op="<=", value=72),
                Expr(var="sym", op="contains", value="nausea"),
            ],
        ),
        Rule(
            id="R2", block_id="B2", scenario_id="diag", section_id="2", polarity="recommended",
            uur="A", udd="1",
            action=Action(text="назначение A1"), quote="q2",
            condition_exprs=[
                Expr(var="dur", op=">=", value=4),
                Expr(var="dur", op="<=", value=72),
                Expr(var="sym", op="contains", value="nausea"),
            ],
        ),
    ]
    plan = ScenarioPlan(scenarios=[Scenario(id="diag", name="Диагностика", description="", section_ids=["2"])])
    forest, _, _ = assemble_forest_deterministic(doc, plan, rules, vocab)
    program = Compiler(vocab, doc.doc_id).forest(forest, rules)

    # 1. RDFS subPropertyOf cr:hasFinding объявлено для set-переменной с SNOMED CT
    assert (local("property", "sym"), RDFS.subPropertyOf, CR.hasFinding) in program

    # 2. SPARQL ORDER BY ?uur ?udd ставит R2 (A1) раньше R1 (B2)
    ordered = list(program.query(rules_by_evidence_sparql(["R1", "R2"])))
    assert [str(row[0]) for row in ordered] == ["R2", "R1"]

    # 3. Кросс-КР факт cr:hasFinding sct:422587007 (без локального имени sym!) срабатывает!
    EX = Namespace("https://example.org/p/")
    pg = Graph()
    pg.add((EX.p1, RDF.type, CR.Patient))
    pg.add((EX.p1, local("property", "dur"), Literal(12, datatype=XSD.decimal)))
    pg.add((EX.p1, CR.hasFinding, SCT["422587007"]))
    hits = evaluate_sparql(program, pg, scenario="diag")
    assert len(hits) == 1 and set(hits[0]["rule_ids"]) == {"R1", "R2"}

    # 4. Невалидный граф с двумя значениями (2 и 100) НЕ проходит объединённый интервальный фильтр!
    pg_bad = Graph()
    pg_bad.add((EX.p1, RDF.type, CR.Patient))
    pg_bad.add((EX.p1, local("property", "dur"), Literal(2, datatype=XSD.decimal)))
    pg_bad.add((EX.p1, local("property", "dur"), Literal(100, datatype=XSD.decimal)))
    pg_bad.add((EX.p1, CR.hasFinding, SCT["422587007"]))
    assert evaluate_sparql(program, pg_bad, scenario="diag") == []


def test_shared_registry_and_corpus_routing(tmp_path):
    reg = SharedVocabularyRegistry(tmp_path / "reg.json")
    v1 = Vocabulary(variables=[
        Variable(name="cad_migraine", label="Ишемическая болезнь сердца", type="bool"),
        Variable(name="ecog_status", label="Статус по шкале ECOG", type="enum",
                 values=[VarValue(code="0", label="0"), VarValue(code="1", label="1")]),
    ])
    v2 = Vocabulary(variables=[
        Variable(name="ischemic_heart", label="Ишемическая болезнь сердца", type="bool"),
    ])
    reg.register_vocabulary("KR1", v1, {"feature/cad_migraine": {"uri": str(SCT["414545008"])}})
    reg.register_vocabulary("KR2", v2, {"feature/ischemic_heart": {"uri": str(SCT["414545008"])}})
    reg.save()

    assert len(reg.equivalences) == 1
    g = reg.build_alignment_graph()
    assert (local("property", "cad_migraine"), OWL.equivalentProperty, local("property", "ischemic_heart")) in g

    hits = reg.retrieve_relevant(["статус пациента по шкале ECOG 0-1"])
    assert hits and hits[0].name == "ecog_status"

    idx = {
        "guidelines": [
            {"doc_id": "KR295_4", "title": "Мигрень", "age_group": "Взрослые", "mkb_codes": ["G43.0", "G43.1"]},
            {"doc_id": "KR_gc", "title": "Рак желудка", "age_group": "Взрослые", "mkb_codes": ["C16.1", "C16.2"]},
        ]
    }
    assert [x["doc_id"] for x in route_guidelines(idx, mkb_code="G43.0")] == ["KR295_4"]
    assert [x["doc_id"] for x in route_guidelines(idx, mkb_code="C16.2")] == ["KR_gc"]
    assert [x["doc_id"] for x in route_guidelines(idx, query="желудка")] == ["KR_gc"]
