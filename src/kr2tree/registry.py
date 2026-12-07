"""Междокументный реестр признаков (Shared Vocabulary Registry) для масштабирования на сотни КР.

Обеспечивает:
1. Подбор релевантных уже существующих переменных для переиспользования на этапе S4 (vocab_induce).
2. Регистрацию словарей новых КР и автоматическое выявление эквивалентных признаков между разными КР
   (по общему SNOMED CT URI, одинаковому имени или нормализованной русской метке).
3. Экспорт графа междокументного выравнивания в RDF (owl:equivalentProperty, skos:exactMatch).
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from rdflib import Graph, Literal, OWL, RDF, RDFS, URIRef
from rdflib.namespace import SKOS

from .models import Variable, Vocabulary
from .rdf_terms import CR, SCT, local

_TOK_RE = re.compile(r"[a-zа-яё0-9]{3,}", re.I)
_STOP = {
    "при", "для", "или", "если", "есть", "нет", "без", "над", "под", "более", "менее",
    "пациента", "пациентов", "пациент", "наличие", "отсутствие", "лечение", "терапия",
    "the", "and", "for", "with", "without", "from", "that", "this",
}


def _norm_label(text: str) -> str:
    s = " ".join(re.findall(r"[a-zа-яё0-9]+", (text or "").casefold().replace("ё", "е")))
    return s


def _tokens(text: str) -> set[str]:
    out = set()
    for w in _TOK_RE.findall((text or "").casefold().replace("ё", "е")):
        if w in _STOP:
            continue
        # Простое усечение окончаний (стемминг) для устойчивого совпадения русских форм.
        out.add(w[:6] if len(w) > 6 else w)
    return out


@dataclass
class RegistryEntry:
    name: str
    type: str
    label: str
    definition: str = ""
    unit: str | None = None
    values: list[dict] = field(default_factory=list)
    source_docs: list[str] = field(default_factory=list)
    snomed_uris: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "type": self.type,
            "label": self.label,
            "definition": self.definition,
            "unit": self.unit,
            "values": self.values,
            "source_docs": self.source_docs,
            "snomed_uris": self.snomed_uris,
        }

    @classmethod
    def from_dict(cls, data: dict) -> RegistryEntry:
        return cls(
            name=data["name"],
            type=data["type"],
            label=data.get("label", ""),
            definition=data.get("definition", ""),
            unit=data.get("unit"),
            values=list(data.get("values", [])),
            source_docs=list(data.get("source_docs", [])),
            snomed_uris=list(data.get("snomed_uris", [])),
        )


class SharedVocabularyRegistry:
    """Единый растущий реестр признаков across-КР + автоматическое выравнивание схем."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else None
        self.entries: dict[str, RegistryEntry] = {}
        self.equivalences: list[dict] = []
        self.docs: list[str] = []
        if self.path and self.path.is_file():
            self.load(self.path)

    def load(self, path: Path) -> None:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.docs = list(data.get("docs", []))
        self.entries = {k: RegistryEntry.from_dict(v) for k, v in data.get("entries", {}).items()}
        self.equivalences = list(data.get("equivalences", []))

    def save(self, path: Path | None = None) -> Path:
        target = Path(path or self.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "docs": sorted(set(self.docs)),
            "total_variables": len(self.entries),
            "total_equivalences": len(self.equivalences),
            "entries": {k: v.to_dict() for k, v in sorted(self.entries.items())},
            "equivalences": self.equivalences,
        }
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        return target

    def retrieve_relevant(self, atom_texts: list[str], top_k: int = 35) -> list[RegistryEntry]:
        """Возвращает наиболее релевантные переменные реестра для набора текстовых условий новой КР."""
        if not self.entries or not atom_texts:
            return []
        doc_tokens: set[str] = set()
        for t in atom_texts:
            doc_tokens |= _tokens(t)
        if not doc_tokens:
            return []
        scored: list[tuple[float, RegistryEntry]] = []
        for entry in self.entries.values():
            e_toks = _tokens(f"{entry.label} {entry.definition} {entry.name.replace('_', ' ')}")
            for val in entry.values:
                e_toks |= _tokens(val.get("label", ""))
            if not e_toks:
                continue
            overlap = len(doc_tokens & e_toks)
            if overlap == 0:
                continue
            # Приоритет: совпадение токенов + популярность признака в уже обработанных КР.
            score = overlap / (len(e_toks) ** 0.5) + 0.15 * len(entry.source_docs)
            scored.append((score, entry))
        scored.sort(key=lambda x: (-x[0], x[1].name))
        return [e for _, e in scored[:top_k]]

    def format_prompt_hint(self, atom_texts: list[str], top_k: int = 35) -> str:
        """Форматирует блок существующих переменных для передачи в промпт этапа S4."""
        hits = self.retrieve_relevant(atom_texts, top_k=top_k)
        if not hits:
            return ""
        lines = [
            "Существующие канонические переменные из общего реестра других КР "
            "(если признак совпадает по смыслу и типу — переиспользуй его точное имя и коды значений):"
        ]
        for e in hits:
            vals = f" [{', '.join(v['code'] for v in e.values[:8])}]" if e.values else ""
            unit = f", ед.: {e.unit}" if e.unit else ""
            lines.append(f"- {e.name} ({e.type}{unit}): {e.label}{vals}")
        return "\n".join(lines)

    def register_vocabulary(self, doc_id: str, vocab: Vocabulary, terms: dict | None = None) -> dict:
        """Регистрирует переменные документа в реестре и пересчитывает междокументные эквивалентности."""
        terms = terms or {}
        if doc_id not in self.docs:
            self.docs.append(doc_id)

        reused = 0
        added = 0
        for v in vocab.variables:
            sct_uris = self._snomed_uris_for(v, terms)
            val_dicts = [{"code": x.code, "label": x.label} for x in v.values]
            if v.name in self.entries:
                entry = self.entries[v.name]
                if doc_id not in entry.source_docs:
                    entry.source_docs.append(doc_id)
                existing_codes = {x["code"] for x in entry.values}
                for vd in val_dicts:
                    if vd["code"] not in existing_codes:
                        entry.values.append(vd)
                        existing_codes.add(vd["code"])
                for u in sct_uris:
                    if u not in entry.snomed_uris:
                        entry.snomed_uris.append(u)
                reused += 1
            else:
                self.entries[v.name] = RegistryEntry(
                    name=v.name,
                    type=v.type,
                    label=v.label,
                    definition=v.definition or "",
                    unit=v.unit,
                    values=val_dicts,
                    source_docs=[doc_id],
                    snomed_uris=sct_uris,
                )
                added += 1

        self._rebuild_equivalences()
        return {"doc_id": doc_id, "added": added, "reused": reused, "equivalences": len(self.equivalences)}

    def _snomed_uris_for(self, v: Variable, terms: dict) -> list[str]:
        found: list[str] = []
        ft = terms.get("feature/" + v.name) or terms.get("property/" + v.name) or {}
        if str(ft.get("uri", "")).startswith(str(SCT)):
            found.append(str(ft["uri"]))
        if v.type in {"enum", "set"}:
            for val in v.values:
                vt = terms.get(f"value/{v.name}/{val.code}") or {}
                if str(vt.get("uri", "")).startswith(str(SCT)):
                    found.append(str(vt["uri"]))
        return sorted(set(found))

    def _rebuild_equivalences(self) -> None:
        """Выявляет эквивалентные свойства разных КР по совпадению SNOMED CT URI или точной русской метки."""
        by_label: dict[tuple[str, str], list[str]] = defaultdict(list)
        by_snomed: dict[tuple[str, str], list[str]] = defaultdict(list)

        for name, entry in self.entries.items():
            nl = _norm_label(entry.label)
            if nl and len(nl) >= 5:
                by_label[(entry.type, nl)].append(name)
            if entry.type == "bool":
                for u in entry.snomed_uris:
                    by_snomed[("bool", u)].append(name)

        pairs: dict[tuple[str, str], dict] = {}
        for (_, nl), names in by_label.items():
            if len(names) < 2:
                continue
            ordered = sorted(names)
            canon = ordered[0]
            for other in ordered[1:]:
                key = (canon, other)
                pairs[key] = {
                    "canonical": canon,
                    "alias": other,
                    "relation": "owl:equivalentProperty",
                    "reason": f"exact_label:{nl}",
                    "docs": sorted(set(self.entries[canon].source_docs + self.entries[other].source_docs)),
                }
        for (_, uri), names in by_snomed.items():
            if len(names) < 2:
                continue
            ordered = sorted(names)
            canon = ordered[0]
            for other in ordered[1:]:
                key = (canon, other)
                pairs[key] = {
                    "canonical": canon,
                    "alias": other,
                    "relation": "owl:equivalentProperty",
                    "reason": f"shared_snomed:{uri}",
                    "docs": sorted(set(self.entries[canon].source_docs + self.entries[other].source_docs)),
                }
        self.equivalences = sorted(pairs.values(), key=lambda x: (x["canonical"], x["alias"]))

    def build_alignment_graph(self) -> Graph:
        """Экспортирует граф междокументного выравнивания в RDF (Turtle)."""
        g = Graph()
        g.bind("cr", CR)
        g.bind("sct", SCT)
        g.bind("owl", OWL)
        g.bind("rdfs", RDFS)
        g.bind("skos", SKOS)

        for name, entry in sorted(self.entries.items()):
            prop = local("property", name)
            g.add((prop, RDF.type, RDF.Property))
            g.add((prop, RDFS.label, Literal(entry.label, lang="ru")))
            if entry.type in {"bool", "set"} and entry.snomed_uris:
                g.add((prop, RDFS.subPropertyOf, CR.hasFinding))
            for u in entry.snomed_uris:
                g.add((prop, SKOS.relatedMatch, URIRef(u)))

        for eq in self.equivalences:
            p1 = local("property", eq["canonical"])
            p2 = local("property", eq["alias"])
            g.add((p1, OWL.equivalentProperty, p2))
            g.add((p2, OWL.equivalentProperty, p1))
        return g
