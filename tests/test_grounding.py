import httpx
from rdflib import RDF
from rdflib.namespace import SKOS

from kr2tree.grounding import ClassifiedLinks, corroborated, finalize, ground, inventory, refine_mapping, summarize
from kr2tree.models import Document, Expr, Rule, Section, VarValue, Variable, Vocabulary
from kr2tree.rdf_engine import observation_graph
from kr2tree.rdf_terms import ATC, CR, NMU, PATIENT, SCT
from kr2tree.terminology import DISORDERS, FINDINGS, SUBSTANCES, SYSTEM, TerminologyServer
from kr2tree.triple_model import Compiler


def test_paraphrase_does_not_drop_a_diagnosis_alternative_or_a_qualifier():
    term = {"label": "Диссомния", "kind": "value", "search": {"query": "dyssomnia (insomnia)"}}
    assert not corroborated(term, {"display": "Insomnia", "names": []})
    term.update(label="Абузус и/или ЛИГБ", search={"query": "medication overuse and/or medication-overuse headache"})
    assert not corroborated(term, {"display": "Medication overuse headache", "names": []})


def test_corroborated_accepts_safe_plurals_and_exact_clinical_equivalents():
    assert corroborated(
        {"label": "барбитураты", "kind": "value", "search": {"query": "Barbiturates"}},
        {"display": "Barbiturate", "names": ["Barbiturate (substance)"]},
    ) == "original_designation"
    assert corroborated(
        {"label": "депрессия", "kind": "value", "search": {"query": "Depression"}},
        {"display": "Depressive disorder", "names": ["Depressive disorder (disorder)"]},
    ) == "original_designation"
    assert corroborated(
        {"label": "пульсирующий характер", "kind": "value", "search": {"query": "Pulsating headache"}},
        {"display": "Throbbing headache", "names": []},
    ) == "original_designation"


def test_wide_refinement_checks_nonliteral_hits_without_accepting_unconfirmed_paraphrases(tmp_path, monkeypatch):
    from kr2tree import grounding

    key = "feature/symptom"
    term = {"kind": "feature", "type": "bool", "label": "Признак", "context": "Example",
            "uri": "urn:local:symptom", "fallback": "urn:local:symptom", "origin": "fallback",
            "status": "no_exact_match", "search": {"query": "Specific sign"}, "object": True,
            "refinement": {"searches": [{"query": "Previous query"}]}}
    baseline = {"document": "example", "endpoint": "https://example.test", "version_requested": "release",
                "terms": {key: term}}
    candidate = {"code": "123", "display": "Related sign", "names": []}

    def search(self, query, kind, *, count):
        assert count == 15
        return {"query": query, "version": "release", "candidates": [candidate]}

    def batches(items, llm, model, system, schema, size, offline):
        if schema is grounding.Alternatives:
            assert items[key][-1] == ["Previous query"]
            return {key: ["Related symptom"]}
        assert items[key][-1] == [candidate]
        return {key: 1}

    monkeypatch.setattr(TerminologyServer, "search", search)
    monkeypatch.setattr(TerminologyServer, "verify", lambda self, code, version: {"code": code})
    monkeypatch.setattr(grounding, "model_batches", batches)
    unresolved = refine_mapping(baseline, tmp_path, None, "test", wide=True)["terms"][key]
    assert unresolved["uri"] == term["uri"]
    assert unresolved["status"] == "needs_review"
    assert unresolved["previous_refinements"] == [term["refinement"]]

    candidate["names"] = ["Specific sign"]
    resolved = refine_mapping(baseline, tmp_path, None, "test", wide=True)["terms"][key]
    assert resolved["origin"] == "automatic"
    assert resolved["object"] == str(SCT["123"])


def test_supplemental_drug_mapping_preserves_ingredients_and_source_system():
    from kr2tree.drug_references import supplement_drug

    def map_label(label, kind="drug", context=""):
        t = {"label": label, "kind": kind, "context": context, "origin": "fallback", "status": "no_exact_match"}
        supplement_drug(t)
        return t

    a = map_label("ботулинический токсин типа а - гемагглютинин комплекс")
    b = map_label("Ботулинический токсин типа A-гемагглютинин комплекс")
    assert a["uri"] == b["uri"] and b["external_code"]["code"] == "314"
    assert map_label("ботулинический токсин типа А")["origin"] == "fallback"
    assert map_label("ацетилсалициловая кислота+кофеин+парацетамол+витамин C")["origin"] == "fallback"
    triptans = map_label("триптаны")
    assert triptans["external_code"]["code"] == "M0483514"
    assert any(m["uri"] == str(ATC["N02CC"]) for m in triptans["matches"])
    nsaid_val = map_label("НПВП", kind="value", context="Классы препаратов при ЛИГБ")
    assert nsaid_val["uri"] == str(ATC["M01A"]) and nsaid_val["origin"] == "reference_dictionary"


def test_schema_properties_and_nmu_codes_separated_from_snomed_clinical_terms(tmp_path):
    text = "Раздел 1.4 Кодирование: G43.0, G43.1. Исследование A05.23.009 и B01.023.001."
    doc = Document(
        doc_id="demo", title="Демо", mkb_codes=["G43.0"], text=text, page_offsets=[0],
        sections=[Section(id="1.4", title="Кодирование по МКБ-10", level=2, numbered=True, start=0, end=len(text))],
        theses=[], tables=[], abbreviations={}, quality_criteria=[],
    )
    vocab = Vocabulary(variables=[
        Variable(name="severity", label="Тяжесть", type="enum", values=[VarValue(code="mild", label="лёгкая")]),
        Variable(name="duration_h", label="Длительность", type="number", unit="ч"),
        Variable(name="nausea", label="Тошнота", type="bool"),
    ])
    rule = Rule(
        id="R1", section_id="2", block_id="B1", scenario_id="diag",
        quote="Рекомендуется МРТ головного мозга (A05.23.009)", polarity="recommended",
        action={"type": "diagnostic_test", "text": "МРТ головного мозга (A05.23.009)"},
    )
    inv = inventory(doc, vocab, [rule])
    assert inv["property/severity"]["kind"] == "schema_property"
    assert inv["property/duration_h"]["kind"] == "schema_property"
    assert inv["feature/nausea"]["kind"] == "feature"
    assert "nmu/A05.23.009" in inv and "nmu/B01.023.001" in inv
    assert "icd10/A05.23" not in inv
    assert "icd10/G43.0" in inv and "icd10/G43.1" in inv

    mapping = ground(doc, vocab, [rule], None, tmp_path, offline=True)
    assert mapping["terms"]["property/severity"]["origin"] == "schema"
    assert mapping["clinical_coverage"]["feature"]["total"] == 1
    assert mapping["terms"]["nmu/A05.23.009"]["status"] == "nmu_804n"

    c = Compiler(vocab, "demo", terms=mapping["terms"])
    root, _, _, emit, _ = c.rule(rule)
    action_concept = c.g.value(emit, RDF.object)
    assert (action_concept, SKOS.closeMatch, NMU["A05.23.009"]) in c.g
    assert str(c.g.value(root, CR.nmuCode)) == "A05.23.009"


def test_external_search_is_used_by_rule_compiler_and_patient_graph(tmp_path, monkeypatch):
    doc = Document(doc_id="other", title="Other guideline", text="", page_offsets=[], sections=[],
                   theses=[], tables=[], abbreviations={}, quality_criteria=[])
    vocab = Vocabulary(variables=[Variable(name="symptom_x", type="bool", label="Example sign")])
    rule = Rule(id="R7", section_id="2", block_id="B1", scenario_id="workup", quote="Example", polarity="recommended",
                condition_exprs=[Expr(var="symptom_x", op="is_true")], action={"drug_inn": "суматриптан", "text": "X"})

    def search(self, query, kind):
        code = "395892000" if kind == "drug" else "54321"
        return {"query": query, "candidates": [{"code": code, "display": query, "names": []}],
                "total": 1, "version": "release"}

    monkeypatch.setattr(TerminologyServer, "search", search)
    monkeypatch.setattr(TerminologyServer, "verify", lambda self, code, v: {"code": code, "display": code, "version": v})
    terms = ground(doc, vocab, [rule], None, tmp_path)["terms"]
    c = Compiler(vocab, "other", terms=terms)
    _, eligible, _, emit, _ = c.rule(rule)
    assert c.g.value(eligible, RDF.object) == SCT["54321"]
    assert c.g.value(emit, RDF.object) == SCT["395892000"]
    assert (SCT["395892000"], SKOS.exactMatch, ATC["N02CC01"]) in c.g
    data, bindings = observation_graph({"symptom_x": True}, vocab, terms=terms)
    assert (bindings[PATIENT], c.g.value(eligible, RDF.predicate), SCT["54321"]) in data


def test_versioned_cache_replays_hierarchy_scoping_and_rejects_inactive(tmp_path):
    from pytest import raises

    calls = []

    def handler(req):
        calls.append(req)
        if req.url.path.endswith("$expand"):
            assert req.url.params["activeOnly"] == "true"
            return httpx.Response(200, json={"expansion": {"contains": [
                {"code": "101", "system": SYSTEM, "display": "X"},
                {"code": "102", "system": SYSTEM, "display": "inactive", "inactive": True}]}})
        return httpx.Response(200, json={"parameter": [
            {"name": "display", "valueString": "X"}, {"name": "version", "valueString": "release"},
            {"name": "property", "part": [{"name": "code", "valueCode": "inactive"}, {"name": "value", "valueBoolean": True}]}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        server = TerminologyServer(client, tmp_path, version="release")
        result = server.search("x", "drug")
        assert [c["code"] for c in result["candidates"]] == ["101"]
        assert result["value_set"].endswith("=isa/" + SUBSTANCES)
        assert server.search("x", "feature")["value_set"].endswith("=isa/" + FINDINGS)
        assert server.search("x", "diagnosis")["value_set"].endswith("=isa/" + DISORDERS)
        with raises(ValueError, match="active code"):
            server.verify("101", "release")
        server.offline = True
        assert server.search("x", "drug") == result
        with raises(ValueError, match="cache_miss"):
            server.search("new", "drug")
        assert len(calls) == 4


def test_model_choice_with_lost_qualifier_and_category_collisions():
    def term(query, name):
        return {"kind": "value", "status": "model_exact", "selected": str(SCT["123"]), "fallback": f"urn:local:{name}",
                "lookup": {"code": "123"}, "search": {"query": query, "candidates": [{"code": "123", "display": "X", "names": []}]}}

    terms = {"value/field/a": term("X", "a"), "value/field/b": term("X", "b"),
             "value/other/c": term("X with Y", "c")}
    summarize(finalize("doc", terms, "fhir", "model", "version", "hash"))
    assert {v["uri"] for v in terms.values()} == {"urn:local:a", "urn:local:b", "urn:local:c"}
    assert terms["value/other/c"]["status"] == "needs_review"
    assert terms["value/field/b"]["status"] == "value_collision"


def test_classification_uses_visible_code_even_if_slug_has_no_number():
    p = ClassifiedLinks()
    p.feed('<a href="/word/">4. <em>Other</em> headache disorders</a>'
           '<a href="https://other.example/word/">4. Other</a>')
    assert p.links == {"4": "https://ichd-3.org/word/"}


def test_proposed_uri_in_generated_vocabulary_is_not_an_accepted_fallback(tmp_path):
    doc = Document(doc_id="other", title="Other", text="", page_offsets=[], sections=[],
                   theses=[], tables=[], abbreviations={}, quality_criteria=[])
    v = Variable(name="unverified_sign", type="bool", label="Clinical sign", ontology_uri=str(SCT["123"]))
    vocab = Vocabulary(variables=[v])
    terms = ground(doc, vocab, [], None, tmp_path, offline=True)["terms"]
    entry = terms["feature/unverified_sign"]
    assert entry["status"] == "search_unavailable" and entry["object"] is True
    c = Compiler(vocab, "other", terms=terms)
    atom = c.condition(Expr(var=v.name, op="is_true"))
    assert c.g.value(atom, RDF.object).toPython() is True
