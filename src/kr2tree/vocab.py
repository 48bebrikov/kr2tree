"""S4: индукция словаря переменных пациента и нормализация условий правил."""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from .extract import norm_for_match
from .llm import LLMClient, render_prompt
from .logic import validate_expr
from .models import AtomMapping, Document, Expr, MappingResult, Rule, Vocabulary

log = logging.getLogger(__name__)


def collect_atoms(rules: list[Rule]) -> tuple[dict[str, str], dict[str, str], dict[str, set[str]]]:
    """Возвращает: atom_id → текст, нормализованный текст → atom_id, atom_id → сценарии."""
    atoms: dict[str, str] = {}
    by_key: dict[str, str] = {}
    scenarios: dict[str, set[str]] = defaultdict(set)
    for r in rules:
        for a in r.conditions + r.exceptions:
            key = norm_for_match(a.text)
            if key not in by_key:
                aid = f"C{len(atoms) + 1:03d}"
                by_key[key] = aid
                atoms[aid] = a.text
            scenarios[by_key[key]].add(r.scenario_id or "?")
    return atoms, by_key, scenarios


def _atom_lines(atoms: dict[str, str], scenarios: dict[str, set[str]], counts: dict[str, int]) -> str:
    return "\n".join(f"{aid} [{', '.join(sorted(scenarios[aid]))}; ×{counts[aid]}] {text}" for aid, text in atoms.items())


def build_vocabulary(
    doc: Document,
    rules: list[Rule],
    llm: LLMClient,
    induce_model: str,
    map_model: str,
    system: str,
    batch_size: int = 60,
    workers: int = 8,
    shared_registry=None,
) -> tuple[Vocabulary, list[Rule], dict]:
    atoms, by_key, scenarios = collect_atoms(rules)
    counts: dict[str, int] = defaultdict(int)
    for r in rules:
        for a in r.conditions + r.exceptions:
            counts[by_key[norm_for_match(a.text)]] += 1

    terms_sec = next((s for s in doc.sections if s.title.lower().startswith("термины")), None)
    terms = doc.text[terms_sec.start : terms_sec.end][:6000] if terms_sec else "нет"
    if shared_registry is not None:
        hint = shared_registry.format_prompt_hint(list(atoms.values()))
        if hint:
            terms = f"{terms}\n\n{hint}" if terms != "нет" else hint
    vocab = llm.json(
        model=induce_model,
        system=system,
        user=render_prompt(
            "vocab_induce",
            kr_title=doc.title,
            age_group=doc.age_group or "",
            terms=terms,
            atoms=_atom_lines(atoms, scenarios, counts),
        ),
        schema=Vocabulary,
        stage="S4_vocab_induce",
    )
    _dedupe_variables(vocab)

    ids = list(atoms)
    batches = [ids[i : i + batch_size] for i in range(0, len(ids), batch_size)]

    def run(batch: list[str]) -> MappingResult:
        user = render_prompt(
            "vocab_map",
            vocabulary=vocab.model_dump_json(exclude_none=True),
            atoms="\n".join(f"{aid}: {atoms[aid]}" for aid in batch),
        )
        try:
            return llm.json(model=map_model, system=system, user=user, schema=MappingResult, stage="S4_vocab_map", tag=batch[0])
        except Exception as e:  # атомы батча попадут в unmapped с причиной «нет ответа»
            log.error("S4 %s: не удалось сопоставить условия: %s", batch[0], e)
            return MappingResult(mappings=[])

    if hasattr(llm, "expect"):
        llm.expect("S4_vocab_map", len(batches))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, batches))

    for res in results:
        for v in res.new_variables:
            if vocab.get(v.name) is None:
                vocab.variables.append(v)

    mapping: dict[str, AtomMapping] = {}
    invalid: list[dict] = []
    for res in results:
        for m in res.mappings:
            if m.atom_id not in atoms:
                continue
            good = []
            for e in m.exprs:
                err = validate_expr(e, vocab)
                if err:
                    invalid.append({"atom_id": m.atom_id, "text": atoms[m.atom_id], "expr": e.model_dump(), "error": err})
                else:
                    good.append(e)
            mapping[m.atom_id] = AtomMapping(atom_id=m.atom_id, exprs=good, unmapped_reason=m.unmapped_reason)

    unmapped = [
        {"atom_id": aid, "text": atoms[aid], "reason": (mapping[aid].unmapped_reason if aid in mapping else "нет ответа")}
        for aid in atoms
        if aid not in mapping or not mapping[aid].exprs
    ]
    for r in rules:
        r.condition_exprs = _exprs_for(r.conditions, by_key, mapping)
        r.exception_exprs = _exprs_for(r.exceptions, by_key, mapping)

    report = {
        "atoms": len(atoms),
        "variables": len(vocab.variables),
        "unmapped": unmapped,
        "invalid_exprs": invalid,
        "atom_table": {
            aid: {"text": atoms[aid], "exprs": [e.model_dump() for e in mapping[aid].exprs] if aid in mapping else []}
            for aid in atoms
        },
    }
    log.info("S4: условий %d, переменных %d, не формализовано %d", len(atoms), len(vocab.variables), len(unmapped))
    return vocab, rules, report


def _exprs_for(atoms, by_key, mapping) -> list[Expr]:
    out: list[Expr] = []
    seen = set()
    for a in atoms:
        m = mapping.get(by_key[norm_for_match(a.text)])
        for e in m.exprs if m else []:
            sig = json.dumps(e.model_dump(), sort_keys=True, ensure_ascii=False)
            if sig not in seen:
                seen.add(sig)
                out.append(e)
    return out


def _dedupe_variables(vocab: Vocabulary) -> None:
    seen, out = set(), []
    for v in vocab.variables:
        if v.name not in seen:
            seen.add(v.name)
            out.append(v)
    vocab.variables = out
