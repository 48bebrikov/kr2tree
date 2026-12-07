"""Оркестратор этапов S0–S8. Каждый этап сохраняет читаемый JSON-артефакт в папку запуска."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import yaml

from .assemble import assemble_forest, map_quality_criteria
from .blocks import build_blocks, in_scope, plan_scenarios
from .export import dump_json, write_outputs
from .extract import dedupe_drug_rules, extract_rules
from .grounding import coding_review, ground
from .llm import LLMClient, render_prompt
from .rdf import write_program, write_rules_rdf
from .registry import SharedVocabularyRegistry
from .segment import segment_pdf
from .table_extract import attach_table_trees, extract_decision_tables
from .terminology import atomic_json
from .verify import check_tree, document_report
from .vocab import build_vocabulary

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
STAGES = ["segment", "scenarios", "extract", "vocab", "assemble", "report"]


def load_config(path: str | Path) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def run(pdf: str | Path, config_path: str | Path, run_id: str | None = None, until: str = "report", offline: bool = False, tables_html=None) -> Path:
    cfg = load_config(config_path)
    pdf = Path(pdf)
    doc_id = pdf.stem
    out = ROOT / "data" / "runs" / (run_id or doc_id)
    out.mkdir(parents=True, exist_ok=True)
    (out / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    t0 = time.time()

    doc = segment_pdf(pdf, doc_id, tables_html)
    if tables_html:
        (out / "01_tables.md").write_text("\n\n".join(t.markdown() for t in doc.tables if t.cells), encoding="utf-8")
    dump_json(out / "01_document.json", doc)
    blocks = build_blocks(doc, cfg["blocks"]["max_chars"], cfg["blocks"]["narrative_min_chars"])
    dump_json(out / "02_blocks.json", blocks)
    log.info("S1: разделов %d, тезисов %d, таблиц %d, критериев качества %d, блоков %d",
             len(doc.sections), len(doc.theses), len(doc.tables), len(doc.quality_criteria), len(blocks))
    if until == "segment":
        return out

    lc = cfg["llm"]
    llm = LLMClient(
        base_url=lc.get("base_url", ""), api_key_env=lc["api_key_env"], cache_dir=ROOT / "data" / "cache" / "llm",
        log_path=out / "llm_log.jsonl", temperature=lc["temperature"], max_tokens=lc["max_tokens"], offline=offline,
        reasoning=lc.get("reasoning"), max_cost_usd=lc.get("max_cost_usd"),
        provider=lc.get("provider", "openai"),
    )
    system = render_prompt("system")
    models = cfg["models"]
    workers = lc["workers"]

    plan = plan_scenarios(doc, blocks, llm, models["scenarios"], system)
    dump_json(out / "02_scenarios.json", plan)
    dump_json(out / "02_blocks.json", blocks)
    if until == "scenarios":
        return _finish(out, llm, t0)

    rules, rejected = extract_rules(doc, blocks, plan, llm, models["extract"], system, workers, cfg["extract"]["quote_threshold"])
    dump_json(out / "03_rules.json", rules)
    dump_json(out / "03_rejected.json", rejected)
    if until == "extract":
        return _finish(out, llm, t0)

    reg_cfg = cfg.get("registry", {})
    shared_registry = (
        SharedVocabularyRegistry(ROOT / reg_cfg.get("path", "data/registry/vocabulary_registry.json"))
        if reg_cfg.get("enabled", False)
        else None
    )
    vocab, rules, vocab_report = build_vocabulary(
        doc, rules, llm, models["vocab_induce"], models["vocab_map"], system, cfg["vocab"]["batch_size"], workers,
        shared_registry=shared_registry,
    )
    table_trees = []
    if cfg.get("table_criteria", {}).get("enabled", False):
        vocab, table_trees = extract_decision_tables(doc, vocab, llm, models["extract"], system)
    n_dup = dedupe_drug_rules(rules)
    log.info("S4: дублей препаратов %d", n_dup)
    dump_json(out / "04_vocabulary.json", vocab)
    dump_json(out / "04_rules_normalized.json", rules)
    dump_json(out / "04_vocab_report.json", vocab_report)

    def compile_terms(forest=None, previous=None):
        options = cfg.get("grounding", {})
        cache = ROOT / "data/cache/terminology"
        use_model = options.get("use_model", False) and (not offline or cache.is_dir())
        mapping = ground(doc, vocab, rules, forest, cache, options=options,
                         llm=llm if use_model else None, model=models["vocab_map"], offline=offline, previous=previous)
        atomic_json(out / "vocabulary_to_ontology.json", mapping)
        atomic_json(out / "coding_review.json", coding_review(mapping))
        write_rules_rdf(out, doc.doc_id, vocab, rules, vocab_report, mapping["terms"])
        return mapping

    mapped = compile_terms()
    if until == "vocab":
        return _finish(out, llm, t0)

    ac = cfg["assemble"]
    forest, issues, history = assemble_forest(
        doc, plan, rules, vocab, llm, models["assemble"], system,
        ac["repair_iterations"], ac["workers"], mode=ac.get("mode", "deterministic"),
    )
    if table_trees:
        forest = attach_table_trees(forest, table_trees)
        all_ids = {t.scenario_id for t in forest.trees}
        for tt in table_trees:
            issues[tt.scenario_id] = check_tree(tt, {}, vocab, all_ids, require_coverage=False)
    dump_json(out / "05_forest.json", forest)
    dump_json(out / "05_assemble_history.json", history)
    mapped = compile_terms(forest, mapped)
    if shared_registry is not None:
        reg_stat = shared_registry.register_vocabulary(doc.doc_id, vocab, mapped["terms"])
        shared_registry.save()
        shared_registry.build_alignment_graph().serialize(destination=out / "06_alignment.ttl", format="turtle")
        log.info("S4 registry: добавлено %d, переиспользовано %d, эквивалентностей %d",
                 reg_stat["added"], reg_stat["reused"], reg_stat["equivalences"])
    write_program(out, forest, vocab, rules, vocab_report, mapped["terms"])
    if until == "assemble":
        return _finish(out, llm, t0)

    qc_map = map_quality_criteria(doc, rules, vocab, llm, models["qc_map"], system)
    scope = {t.id for t in doc.theses if (s := doc.section(t.section_id)) and in_scope(s)}
    report = document_report(doc, forest, rules, rejected, issues, qc_map, scope)
    dump_json(out / "07_report.json", report)
    names = {s.id: s.name for s in plan.scenarios}
    html_path = write_outputs(out, forest, rules, vocab, names, report)
    log.info("HTML: %s", html_path)
    return _finish(out, llm, t0)


def _finish(out: Path, llm: LLMClient, t0: float) -> Path:
    summary = {**llm.totals, "elapsed_s": round(time.time() - t0, 1)}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("LLM: %s", summary)
    return out
