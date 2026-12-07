"""Командная строка: python -m kr2tree run data/raw/KR295_4.pdf"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv
from pydantic import TypeAdapter
from rdflib import Graph

from .conditions import evaluate_decision, iter_node_paths
from .corpus import build_corpus, route_guidelines
from .diagnosis import evaluate_case
from .export import dump_json, write_outputs
from .gigachat import ULTRA
from .grounding import coding_review, ground, inventory, inventory_hash, refine_mapping
from .llm import LLMClient
from .models import Document, Forest, Rule, Vocabulary
from .pipeline import ROOT, STAGES, load_config, run
from .profiles.migraine_295_4 import (
    SOURCE as MIGRAINE_SOURCE,
    bind_table_rules,
    integrate_migraine,
    matches_migraine_document,
    migraine_terms,
    prepare_migraine_facts,
    table_formulas,
)
from .rdf import conditions_graph, write_program, write_rules_rdf
from .rdf_engine import observation_graph, run_rdf
from .sparql import evaluate_sparql
from .terminology import atomic_json
from .verify import check_diagnostic_trees, tree_stats


def _read_object(path: Path) -> dict:
    result = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal)
    if not isinstance(result, dict):
        raise ValueError(f"{path}: ожидается JSON-объект")
    return result


def _normalization_report(directory: Path) -> dict:
    path = directory / "04_vocab_report.json"
    return _read_object(path) if path.is_file() else {}


def _saved_terms(directory):
    path = directory / "vocabulary_to_ontology.json"
    return _read_object(path)["terms"] if path.is_file() else None


def _ground_saved(args):
    src, dest = args.run_dir, args.out_dir
    if args.wide_search and not args.refine_from:
        raise ValueError("--wide-search требует --refine-from")
    if dest.exists():
        raise ValueError(f"Выходная папка уже существует: {dest}")
    doc = Document.model_validate_json((src / "01_document.json").read_bytes())
    vocab = Vocabulary.model_validate_json((src / "04_vocabulary.json").read_bytes())
    rules = TypeAdapter(list[Rule]).validate_json((src / "04_rules_normalized.json").read_bytes())
    tree_path = src / "05_forest.json"
    forest = Forest.model_validate_json(tree_path.read_bytes()) if tree_path.is_file() else None
    if forest and forest.doc_id != doc.doc_id:
        raise ValueError("Идентификаторы документа и леса различаются")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        directory = Path(tmp) / "run"
        directory.mkdir()
        source_map = args.replay_from or args.refine_from
        if source_map:
            mapping = json.loads(source_map.read_bytes())
            if mapping["document"] != doc.doc_id or mapping.get("inventory_sha256") != inventory_hash(inventory(doc, vocab, rules, forest)):
                raise ValueError("Сохранённая таблица сопоставлений относится к другому входному словарю")
        if not args.replay_from:
            cfg = load_config(args.config)
            options = cfg.get("grounding", {})
            llm = None
            model = ULTRA if args.gigachat else cfg["models"]["vocab_map"]
            if (args.refine_from or args.gigachat or options.get("use_model")) and not args.lexical_only:
                load_dotenv(ROOT / ".env")
                lc = cfg["llm"]
                llm = LLMClient(lc["base_url"], "GIGACHAT_CREDENTIALS" if args.gigachat else lc["api_key_env"], ROOT / "data/cache/llm",
                                directory / "grounding_llm_log.jsonl", temperature=0, max_tokens=5000,
                                offline=args.offline, reasoning=lc.get("reasoning"),
                                max_cost_usd=None if args.gigachat else lc.get("max_cost_usd"),
                                provider="gigachat" if args.gigachat else "openai")
            cache = ROOT / "data/cache/terminology"
            if args.refine_from:
                if llm is None:
                    raise ValueError("--refine-from требует модель для проверки синонимов")
                mapping = refine_mapping(mapping, cache, llm, model, workers=options.get("workers", 4),
                                         offline=args.offline, wide=args.wide_search)
            else:
                mapping = ground(doc, vocab, rules, forest, cache, options=options, llm=llm, model=model, offline=args.offline)
        atomic_json(directory / "vocabulary_to_ontology.json", mapping)
        atomic_json(directory / "coding_review.json", coding_review(mapping))
        for name in ("01_document.json", "01_tables.md", "04_vocabulary.json", "04_rules_normalized.json", "04_vocab_report.json", "05_forest.json"):
            if (src / name).is_file():
                shutil.copyfile(src / name, directory / name)
        report = _normalization_report(src)
        write_rules_rdf(directory, doc.doc_id, vocab, rules, report, mapping["terms"])
        if forest:
            write_program(directory, forest, vocab, rules, report, mapping["terms"])
        directory.rename(dest.absolute())


def _integrate_saved_run(run_dir: Path, out_dir: Path, forest: Forest, vocab: Vocabulary, tables_html=None) -> None:
    doc = Document.model_validate_json((run_dir / "01_document.json").read_bytes())
    if doc.doc_id != forest.doc_id or not matches_migraine_document(doc):
        raise ValueError("Ожидается сохранённый прогон взрослой КР «Мигрень» 295_4")
    if out_dir.exists():
        raise ValueError(f"Выходная папка уже существует: {out_dir}")
    if tables_html:
        from .html_tables import attach_tables
        attach_tables(doc, tables_html)
    formulas = table_formulas(doc)
    forest, vocab = integrate_migraine(forest, vocab, formulas=formulas)
    rules = TypeAdapter(list[Rule]).validate_json((run_dir / "04_rules_normalized.json").read_bytes())
    bind_table_rules(doc, rules, formulas)
    report = json.loads((run_dir / "07_report.json").read_text(encoding="utf-8-sig"))
    issues = check_diagnostic_trees(forest, vocab)
    stats = report.setdefault("trees", {})
    for tree in forest.trees:
        if tree.scenario_id in issues:
            findings = issues[tree.scenario_id]
            stats[tree.scenario_id] = {
                **tree_stats(tree),
                "issues": [asdict(item) for item in findings],
                "errors": sum(item.level == "error" for item in findings),
                "warnings": sum(item.level == "warning" for item in findings),
            }
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out_dir.parent, prefix=".kr2tree-") as temporary:
        ready = Path(temporary) / "run"
        ready.mkdir()
        dump_json(ready / "01_document.json", doc)
        if tables_html:
            (ready / "01_tables.md").write_text("\n\n".join(t.markdown() for t in doc.tables if t.cells), encoding="utf-8")
        dump_json(ready / "04_vocabulary.json", vocab)
        dump_json(ready / "04_rules_normalized.json", rules)
        vocab_report = _normalization_report(run_dir)
        if vocab_report:
            dump_json(ready / "04_vocab_report.json", vocab_report)
        dump_json(ready / "05_forest.json", forest)
        terms = None
        prior_file = run_dir / "vocabulary_to_ontology.json"
        if prior_file.is_file():
            prior = json.loads(prior_file.read_bytes())
            options = {"endpoint": prior["endpoint"], "version": prior["version_requested"]}
            mapping = ground(doc, vocab, rules, forest, ROOT / "data/cache/terminology",
                             options=options, offline=True, previous=prior)
            mapping["inherited_model"] = prior.get("model")
            atomic_json(ready / "vocabulary_to_ontology.json", mapping)
            terms = mapping["terms"]
        profile_terms = migraine_terms(vocab, terms)
        write_rules_rdf(ready, forest.doc_id, vocab, rules, vocab_report, profile_terms, source_uri=MIGRAINE_SOURCE)
        write_program(ready, forest, vocab, rules, vocab_report, profile_terms, source_uri=MIGRAINE_SOURCE)
        dump_json(ready / "07_report.json", report)
        write_outputs(ready, forest, rules, vocab, {tree.scenario_id: tree.title for tree in forest.trees}, report)
        ready.rename(out_dir.absolute())


def main(argv: list[str] | None = None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="kr2tree", description="Деревья решений из клинических рекомендаций")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="запустить общий пайплайн (независимый от конкретной КР)")
    r.add_argument("pdf")
    r.add_argument("--config", default=str(ROOT / "configs" / "default.yaml"))
    r.add_argument("--run-id")
    r.add_argument("--tables", "--tables-html", dest="tables_html", type=Path, help="таблицы из Markdown или HTML той же редакции КР")
    r.add_argument("--until", choices=STAGES, default="report", help="остановиться после этапа")
    r.add_argument("--offline", action="store_true", help="только кэш LLM, без запросов")
    link = sub.add_parser("ground-uris", help="сопоставить словарь готового прогона и пересобрать RDF")
    link.add_argument("run_dir", type=Path)
    link.add_argument("out_dir", type=Path)
    link.add_argument("--config", default=str(ROOT / "configs/default.yaml"))
    link.add_argument("--offline", action="store_true", help="искать только в кэше")
    link.add_argument("--lexical-only", action="store_true", help="поиск без перевода и выбора через LLM")
    modes = link.add_mutually_exclusive_group()
    modes.add_argument("--replay-from", type=Path, help="использовать готовую таблицу без сетевых запросов")
    modes.add_argument("--refine-from", type=Path, help="повторить поиск неподтвержденных кодов с альтернативными названиями")
    link.add_argument("--wide-search", action="store_true", help="расширить поиск локальных терминов при --refine-from")
    link.add_argument("--gigachat", action="store_true", help="использовать GigaChat-3-Ultra")
    rdf = sub.add_parser("export-conditions", help="выгрузить RDF-условия из готового прогона без LLM")
    rdf.add_argument("run_dir", type=Path)
    rdf.add_argument("--output", type=Path, help="по умолчанию 06_conditions.jsonld в папке прогона")
    ev = sub.add_parser("evaluate-node", help="вычислить условия внутреннего узла по JSON с фактами")
    ev.add_argument("run_dir", type=Path)
    ev.add_argument("scenario", help="идентификатор сценария дерева")
    ev.add_argument("facts", type=Path)
    ev.add_argument("--node", default="root", help="путь к узлу от root, например root/branches/1/target")
    integrate = sub.add_parser("integrate-migraine", help="подключить эталонный профиль КР «Мигрень» 295_4 к прогону")
    integrate.add_argument("run_dir", type=Path)
    integrate.add_argument("out_dir", type=Path)
    integrate.add_argument("--tables", "--tables-html", dest="tables_html", type=Path)
    case = sub.add_parser("evaluate-case", help="выполнить эталонную диагностику мигрени и выбрать следующий сценарий")
    case.add_argument("run_dir", type=Path)
    case.add_argument("facts", type=Path)
    case.add_argument("--output", type=Path, help="записать результат в JSON")
    execute = sub.add_parser("evaluate-rdf", help="выполнить выгруженное дерево на RDF-профиле")
    execute.add_argument("run_dir", type=Path)
    execute.add_argument("scenario")
    execute.add_argument("facts", type=Path)
    execute.add_argument("--rule")
    execute.add_argument("--patient", help="URI пациента в RDF")
    execute.add_argument("--attack", help="URI текущего приступа в RDF")
    execute.add_argument("--output", type=Path)
    spq = sub.add_parser("sparql-query", help="выполнить сгенерированные SPARQL 1.1 запросы на RDF-профиле пациента")
    spq.add_argument("run_dir", type=Path)
    spq.add_argument("facts", type=Path)
    spq.add_argument("--scenario", help="ограничиться одним сценарием или табличным деревом")
    spq.add_argument("--patient", help="URI пациента в RDF")
    spq.add_argument("--attack", help="URI текущего приступа в RDF")
    spq.add_argument("--output", type=Path)
    materialize = sub.add_parser("materialize-case", help="перевести JSON дневника мигрени в Turtle")
    materialize.add_argument("run_dir", type=Path)
    materialize.add_argument("facts", type=Path)
    materialize.add_argument("output", type=Path)
    corpus_cmd = sub.add_parser("build-corpus", help="собрать единый индекс, реестр признаков и выравнивание для портфеля КР")
    corpus_cmd.add_argument("run_dirs", type=Path, nargs="+", help="каталоги сохранённых прогонов КР")
    corpus_cmd.add_argument("--out", type=Path, default=ROOT / "data" / "corpus", help="выходная папка корпуса")
    route_cmd = sub.add_parser("route-kr", help="подобрать релевантные КР из корпуса по МКБ-10, жалобе или возрасту")
    route_cmd.add_argument("--corpus", type=Path, default=ROOT / "data" / "corpus" / "corpus_index.json")
    route_cmd.add_argument("--mkb", help="код МКБ-10 (например, G43.0 или C16.2)")
    route_cmd.add_argument("--query", help="текстовый запрос / жалоба / название")
    route_cmd.add_argument("--age", help="возрастная категория (например, взрослые)")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.cmd == "run":
        load_dotenv(ROOT / ".env")
        out = run(args.pdf, args.config, args.run_id, args.until, args.offline, args.tables_html)
        print(f"Результаты: {out}")
        return
    try:
        if args.cmd == "build-corpus":
            index = build_corpus(args.run_dirs, args.out)
            print(json.dumps({k: v for k, v in index.items() if k != "guidelines"}, ensure_ascii=False, indent=2))
            return
        if args.cmd == "route-kr":
            idx = json.loads(args.corpus.read_text(encoding="utf-8"))
            hits = route_guidelines(idx, mkb_code=args.mkb, query=args.query, age_group=args.age)
            print(json.dumps([{"doc_id": h["doc_id"], "title": h["title"], "mkb": h["mkb_codes"], "run_id": h["run_id"]} for h in hits], ensure_ascii=False, indent=2))
            return
        if args.cmd == "ground-uris":
            _ground_saved(args)
            print(args.out_dir)
            return
        if args.cmd == "evaluate-rdf":
            program = Graph().parse(args.run_dir / "06_conditions.jsonld", format="json-ld")
            facts = Graph().parse(args.facts, format="json-ld" if args.facts.suffix == ".jsonld" else "turtle")
            result = run_rdf(program, facts, args.scenario, args.rule, args.patient, args.attack)
            if args.output:
                dump_json(args.output, result)
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        if args.cmd == "sparql-query":
            program = Graph().parse(args.run_dir / "06_conditions.jsonld", format="json-ld")
            facts = Graph().parse(args.facts, format="json-ld" if args.facts.suffix == ".jsonld" else "turtle")
            result = evaluate_sparql(program, facts, args.scenario, args.patient, args.attack)
            if args.output:
                dump_json(args.output, result)
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        if args.cmd == "materialize-case":
            vocab = Vocabulary.model_validate_json((args.run_dir / "04_vocabulary.json").read_bytes())
            merged = migraine_terms(vocab, _saved_terms(args.run_dir))
            facts, _ = observation_graph(prepare_migraine_facts(_read_object(args.facts)), vocab, terms=merged)
            facts.serialize(destination=args.output, format="turtle")
            return
        forest = Forest.model_validate_json((args.run_dir / "05_forest.json").read_bytes())
        vocab = Vocabulary.model_validate_json((args.run_dir / "04_vocabulary.json").read_bytes())
        if args.cmd == "integrate-migraine":
            _integrate_saved_run(args.run_dir, args.out_dir, forest, vocab, args.tables_html)
            print(args.out_dir)
            return
        if args.cmd == "evaluate-case":
            result = evaluate_case(forest, vocab, _read_object(args.facts), terms=_saved_terms(args.run_dir))
            if args.output:
                dump_json(args.output, result)
                print(args.output)
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        if args.cmd == "export-conditions":
            out = args.output or args.run_dir / "06_conditions.jsonld"
            rules_path = args.run_dir / "04_rules_normalized.json"
            rules = TypeAdapter(list[Rule]).validate_json(rules_path.read_bytes()) if rules_path.is_file() else []
            dump_json(out, conditions_graph(forest, vocab, rules, _normalization_report(args.run_dir), _saved_terms(args.run_dir)))
            print(out)
            return
        trees = ([forest.router] if forest.router else []) + forest.trees
        tree = next((tree for tree in trees if tree.scenario_id == args.scenario), None)
        if tree is None:
            raise ValueError(f"Не найден сценарий {args.scenario}")
        node = next((node for path, node in iter_node_paths(tree.root) if path == args.node), None)
        if node is None:
            raise ValueError(f"Не найден узел {args.node}")
        facts = _read_object(args.facts)
        print(json.dumps(evaluate_decision(node, vocab, facts), ensure_ascii=False, indent=2))
    except (ValueError, OSError) as error:
        p.error(str(error))


if __name__ == "__main__":
    main()
