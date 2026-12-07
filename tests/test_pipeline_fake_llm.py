"""Сквозной прогон этапов S2–S8 с подставной LLM: проверяет связку этапов без доступа к API."""
import json
import re
from pathlib import Path

import pytest

from kr2tree import pipeline
from kr2tree.assemble import assemble_forest, map_quality_criteria
from kr2tree.blocks import build_blocks, plan_scenarios
from kr2tree.export import write_outputs
from kr2tree.extract import extract_rules
from kr2tree.models import (
    ExtractionResult, MappingResult, NodeSpec, QCMapResult, ScenarioPlan, Vocabulary,
)
from kr2tree.rdf import conditions_graph
from kr2tree.segment import segment_pdf
from kr2tree.verify import document_report

PDF = Path(__file__).resolve().parents[1] / "data" / "raw" / "KR295_4.pdf"


class FakeLLM:
    totals: dict = {}

    def json(self, *, model, system, user, schema, stage, tag=""):
        if schema is ScenarioPlan:
            return ScenarioPlan.model_validate({"scenarios": [
                {"id": "acute", "name": "Купирование приступа", "description": "лёгкий/средний приступ", "section_ids": ["3.2.1"]}]})
        if schema is ExtractionResult:
            thesis = user.split("[Тезис-рекомендация]\n", 1)[1].split("\n", 1)[0]
            return ExtractionResult.model_validate({"rules": [{
                "polarity": "recommended", "kind": "alternative",
                "conditions": [{"text": "приступ лёгкой или средней тяжести", "quote": ""}],
                "action": {"type": "drug_therapy", "text": thesis[:60]}, "origin": "thesis", "quote": thesis[:80]}]})
        if schema is Vocabulary:
            return Vocabulary.model_validate({"variables": [{"name": "attack_severity", "label": "Тяжесть", "type": "enum",
                "values": [{"code": "mild", "label": "лёгкий"}, {"code": "moderate", "label": "средний"}, {"code": "severe", "label": "тяжёлый"}]}]})
        if schema is MappingResult:
            ids = re.findall(r"^(C\d{3}):", user, re.M)
            return MappingResult.model_validate({"mappings": [
                {"atom_id": i, "exprs": [{"var": "attack_severity", "op": "in", "value": ["mild", "moderate"]}]} for i in ids]})
        if schema is NodeSpec:
            if "маршрутизац" in user:
                return NodeSpec.model_validate({"type": "ref", "scenario_id": "acute", "label": "Купирование"})
            ids = [json.loads(ln)["id"] for ln in user.splitlines() if ln.startswith('{"id"')]
            return NodeSpec.model_validate({"type": "decision", "label": "Тяжесть", "branches": [
                {"label": "лёгкий/средний", "when": {"kind": "or", "operands": [
                    {"var": "attack_severity", "op": "==", "value": "mild"},
                    {"var": "attack_severity", "op": "==", "value": "moderate"}]},
                 "type": "leaf", "node_label": "НПВП", "rule_ids": ids},
                {"label": "тяжёлый", "when": "else", "type": "gap", "node_label": "см. 3.2.2"}]})
        if schema is QCMapResult:
            return QCMapResult(mappings=[])
        raise AssertionError(schema)


def test_stages_with_fake_llm(tmp_path):
    if not PDF.exists():
        pytest.skip("нет пилотной КР")
    doc = segment_pdf(PDF, "KR295_4")
    blocks = [b for b in build_blocks(doc) if b.section_id == "3.2.1" and b.kind == "thesis"]
    llm = FakeLLM()
    plan = plan_scenarios(doc, blocks, llm, "m", "sys")
    assert {b.scenario_id for b in blocks} == {"acute"}

    rules, rejected = extract_rules(doc, blocks, plan, llm, "m", "sys", workers=2)
    assert len(rules) == len(blocks) and not rejected
    assert all(r.uur for r in rules), "УУР из тезиса должен переноситься детерминированно"

    from kr2tree.vocab import build_vocabulary
    vocab, rules, vrep = build_vocabulary(doc, rules, llm, "m", "m", "sys")
    assert not vrep["unmapped"] and all(r.condition_exprs for r in rules)

    forest, issues, _ = assemble_forest(doc, plan, rules, vocab, llm, "m", "sys")
    assert not [i for i in issues["acute"] if i.level == "error"]
    assert any(item.get("@type") == "cr:Or" for item in conditions_graph(forest, vocab)["@graph"])
    qc = map_quality_criteria(doc, rules, vocab, llm, "m", "sys")
    report = document_report(doc, forest, rules, rejected, issues, qc, {b.thesis_id for b in blocks})
    assert report["theses_in_trees"] == len(blocks)
    html = write_outputs(tmp_path, forest, rules, vocab, {"acute": "Купирование"}, report)
    assert "flowchart TD" in html.read_text(encoding="utf-8")


def test_run_is_document_agnostic_and_emits_cr_rdf(tmp_path, monkeypatch):
    if not PDF.exists():
        pytest.skip("нет пилотной КР")
    config = pipeline.ROOT / "configs" / "default.yaml"
    monkeypatch.setattr(pipeline, "ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "LLMClient", lambda **kwargs: FakeLLM())
    monkeypatch.setattr(pipeline, "build_blocks", lambda doc, *args: [
        block for block in build_blocks(doc) if block.section_id == "3.2.1" and block.kind == "thesis"
    ])
    out = pipeline.run(PDF, config, until="assemble", offline=True)
    raw = json.loads((out / "06_conditions.jsonld").read_bytes())
    assert raw["@context"]["cr"] == "https://example.org/cr/vocab#"
    graph = raw["@graph"]
    assert not any(item["@id"].endswith("/dx_result_route/root") for item in graph)
    assert any(item.get("@type") == "cr:Or" for item in graph)
