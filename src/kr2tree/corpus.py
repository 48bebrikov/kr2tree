"""Индекс и маршрутизатор портфеля клинических рекомендаций (масштабирование на десятки и сотни КР).

Решает задачу верхнего триажа: по коду МКБ-10, возрастной категории или клиническому запросу
активируются только релевантные КР (1–3 из сотен), а междокументный реестр признаков
выравнивает их словари в единый граф corpus_alignment.ttl.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .models import Document, Vocabulary
from .registry import SharedVocabularyRegistry

_WORD_RE = re.compile(r"[a-zа-яё0-9]{3,}", re.I)


def _mkb_matches(patient_code: str, doc_codes: list[str]) -> bool:
    p = patient_code.strip().upper()
    if not p:
        return False
    for dc in doc_codes:
        c = dc.strip().upper()
        # Совпадение точное (G43.0 == G43.0) или по рубрике (G43 покрывает G43.0, и наоборот).
        if p == c or p.startswith(c + ".") or c.startswith(p + "."):
            return True
    return False


def build_corpus(run_dirs: list[Path], out_dir: Path) -> dict:
    """Строит индекс портфеля КР, общий реестр признаков и RDF-граф междокументного выравнивания."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    registry = SharedVocabularyRegistry()
    guidelines: list[dict] = []

    for rdir in run_dirs:
        rdir = Path(rdir)
        doc_path = rdir / "01_document.json"
        vocab_path = rdir / "04_vocabulary.json"
        report_path = rdir / "07_report.json"
        if not (doc_path.is_file() and vocab_path.is_file()):
            continue
        doc = Document.model_validate_json(doc_path.read_bytes())
        vocab = Vocabulary.model_validate_json(vocab_path.read_bytes())
        terms = {}
        onto_path = rdir / "vocabulary_to_ontology.json"
        if onto_path.is_file():
            terms = json.loads(onto_path.read_text(encoding="utf-8")).get("terms", {})
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
        queries_path = rdir / "06_queries.json"
        n_queries = json.loads(queries_path.read_text(encoding="utf-8")).get("total", 0) if queries_path.is_file() else 0

        reg_stat = registry.register_vocabulary(doc.doc_id, vocab, terms)
        nmu_codes = sorted(t["label"] for t in terms.values() if t.get("kind") == "nmu")
        snomed_count = sum(
            1 for t in terms.values()
            if "snomed.info" in str(t.get("uri", ""))
            or any("snomed.info" in str(m.get("uri", "")) for m in t.get("matches", []))
        )
        atc_count = sum(
            1 for t in terms.values()
            if any(m.get("system") == "WHO ATC" for m in t.get("matches", []))
        )
        guidelines.append({
            "run_id": rdir.name,
            "run_dir": str(rdir.resolve()),
            "doc_id": doc.doc_id,
            "title": doc.title,
            "year": doc.year,
            "age_group": doc.age_group,
            "mkb_codes": doc.mkb_codes,
            "nmu_codes_count": len(nmu_codes),
            "theses_total": report.get("theses_total", len(doc.theses)),
            "theses_in_trees": report.get("theses_in_trees", 0),
            "rules_total": report.get("rules_total", 0),
            "trees_total": len(report.get("trees", {})),
            "variables_total": len(vocab.variables),
            "sparql_queries": n_queries,
            "snomed_bound": snomed_count,
            "atc_bound": atc_count,
            "registry_reused": reg_stat["reused"],
            "ttl_path": str((rdir / "06_conditions.ttl").resolve()),
        })

    reg_path = registry.save(out_dir / "vocabulary_registry.json")
    align_graph = registry.build_alignment_graph()
    align_path = out_dir / "corpus_alignment.ttl"
    align_graph.serialize(destination=align_path, format="turtle")

    shared_vars = [e.name for e in registry.entries.values() if len(e.source_docs) >= 2]
    index = {
        "total_guidelines": len(guidelines),
        "total_rules": sum(g["rules_total"] for g in guidelines),
        "total_trees": sum(g["trees_total"] for g in guidelines),
        "total_sparql_queries": sum(g["sparql_queries"] for g in guidelines),
        "registry_variables": len(registry.entries),
        "shared_variables_across_docs": shared_vars,
        "cross_doc_equivalences": len(registry.equivalences),
        "alignment_triples": len(align_graph),
        "registry_path": str(reg_path.resolve()),
        "alignment_path": str(align_path.resolve()),
        "guidelines": guidelines,
    }
    (out_dir / "corpus_index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    return index


def route_guidelines(
    index: dict,
    *,
    mkb_code: str | None = None,
    query: str | None = None,
    age_group: str | None = None,
) -> list[dict]:
    """Верхний маршрутизатор портфеля КР: выбирает релевантные КР по МКБ-10, жалобе и возрасту."""
    candidates = list(index.get("guidelines", []))
    if age_group:
        ag = age_group.strip().casefold()
        filtered = [g for g in candidates if not g.get("age_group") or ag in g["age_group"].casefold()]
        if filtered:
            candidates = filtered

    if mkb_code:
        by_mkb = [g for g in candidates if _mkb_matches(mkb_code, g.get("mkb_codes", []))]
        if by_mkb:
            return by_mkb

    if query:
        q_toks = {w[:5] for w in _WORD_RE.findall(query.casefold().replace("ё", "е"))}
        scored = []
        for g in candidates:
            hay = f"{g.get('title', '')} {' '.join(g.get('mkb_codes', []))} {g.get('doc_id', '')}".casefold().replace("ё", "е")
            h_toks = {w[:5] for w in _WORD_RE.findall(hay)}
            score = len(q_toks & h_toks)
            if query.casefold() in hay:
                score += 5
            if score > 0:
                scored.append((score, g))
        scored.sort(key=lambda x: (-x[0], x[1]["doc_id"]))
        return [g for _, g in scored]

    return candidates
