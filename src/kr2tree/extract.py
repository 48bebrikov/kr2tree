"""S3: извлечение атомарных правил из блоков с программной проверкой цитат."""
from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from rapidfuzz import fuzz

from .llm import LLMClient, render_prompt
from .models import Block, Document, ExtractionResult, Rule, ScenarioPlan

log = logging.getLogger(__name__)


def norm_for_match(s: str) -> str:
    s = s.lower().replace("ё", "е").replace("*", "").replace("#", "")
    s = re.sub(r"[«»\"“”„]", "", s)
    s = re.sub(r"\s*[-–—−]\s*", "-", s)
    return re.sub(r"\s+", " ", s).strip()


# Заголовок списка и пункт цитата часто склеивает через двоеточие, хотя в тексте они не подряд.
_QUOTE_SPLIT = re.compile(r"\s*[:;]\s*|\s+\d{1,2}\s+")
_PURPOSE = re.compile(r"не для .{0,120}а для")


def _loose(s: str) -> str:
    return re.sub(r"[\[\]()]", "", norm_for_match(s))


def _phrase_coverage(quote: str, source: str) -> float:
    """Доля слов цитаты, которые входят в непрерывные фрагменты источника.

    Цитата из заголовка списка и пункта или из строки таблицы не идёт подряд,
    но каждый её кусок в тексте есть. Одиночные короткие слова не засчитываются.
    """
    words = _loose(quote).split()
    src = _loose(source)
    if not words:
        return 0.0
    covered = 0
    i = 0
    while i < len(words):
        best, lo, hi = i, i + 1, len(words) + 1
        while lo < hi:
            mid = (lo + hi) // 2
            if " ".join(words[i:mid]) in src:
                best, lo = mid, mid + 1
            else:
                hi = mid
        span = best - i
        if span >= 2 or (span == 1 and len(words[i]) >= 8):
            covered += span
        i = best if span else i + 1
    return 100.0 * covered / len(words)


def quote_score(quote: str, source: str) -> float:
    """Сходство цитаты с фрагментом. Склеенная из нескольких кусков цитата тоже проходит, если каждый кусок есть в тексте."""
    q = norm_for_match(quote)
    src = norm_for_match(source)
    if not q:
        return 0.0
    whole = float(fuzz.partial_ratio(q, src))
    parts = [p.strip() for p in _QUOTE_SPLIT.split(q) if len(p.strip()) >= 20]
    split = min(float(fuzz.partial_ratio(p, src)) for p in parts) if len(parts) >= 2 else 0.0
    return max(whole, split, _phrase_coverage(quote, source))


def _purpose_clarification(er) -> bool:
    """«Применяют не для X, а для Y» - уточнение цели, а не запрет препарата."""
    return er.polarity == "not_recommended" and bool(_PURPOSE.search(norm_for_match(er.quote)))


def apply_drug_flags(action, quote: str, source: str) -> None:
    """** после МНН - ЖНВЛП, # перед МНН - вне инструкции. Считается по тексту, не по словам модели."""
    inn = action.drug_inn
    if inn:
        for blob in (quote, source):
            m = re.search(re.escape(inn), blob, re.IGNORECASE)
            if not m:
                continue
            if blob[max(0, m.start() - 1) : m.start()] == "#":
                action.off_label = True
            if blob[m.end() : m.end() + 2] == "**":
                action.zhnvlp = True
        return
    action.zhnvlp = "**" in quote
    action.off_label = "#" in quote


def _drug_key(text: str | None) -> str:
    return norm_for_match(text or "").replace(" ", "")


def _cond_sig(rule) -> tuple:
    items = []
    for e in rule.condition_exprs:
        items.append((e.var, e.op, json.dumps(e.value, ensure_ascii=False, sort_keys=True)))
    return tuple(sorted(items))


def dedupe_drug_rules(rules: list) -> int:
    """Помечает повтор одного препарата (тезис и строка таблицы) как duplicate_of. Возвращает число дублей."""
    groups: dict = defaultdict(list)
    for rule in rules:
        inn = _drug_key(rule.action.drug_inn)
        if not inn or rule.duplicate_of:
            continue
        groups[(rule.scenario_id, rule.polarity, inn, _drug_key(rule.action.dose), _cond_sig(rule))].append(rule)
    n = 0
    for group in groups.values():
        if len(group) < 2:
            continue
        routes = {_drug_key(r.action.route) for r in group}
        nonempty = {x for x in routes if x}
        clusters = [group] if len(nonempty) <= 1 else [
            [r for r in group if _drug_key(r.action.route) == route] for route in nonempty
        ]
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            canon = max(cluster, key=lambda r: (r.origin == "thesis", bool(r.uur), bool(r.action.route), bool(r.action.dose)))
            for rule in cluster:
                if rule is not canon:
                    rule.duplicate_of = canon.id
                    n += 1
    return n


def _abbrevs_in(doc: Document, text: str) -> str:
    found = [f"{k} - {v}" for k, v in doc.abbreviations.items() if re.search(rf"(?<!\w){re.escape(k)}(?!\w)", text)]
    return "; ".join(found) or "нет"


def extract_rules(
    doc: Document,
    blocks: list[Block],
    plan: ScenarioPlan,
    llm: LLMClient,
    model: str,
    system: str,
    workers: int = 8,
    quote_threshold: float = 85.0,
) -> tuple[list[Rule], list[dict]]:
    scenarios = {s.id: s for s in plan.scenarios}

    def run(block: Block) -> tuple[Block, ExtractionResult | None]:
        try:
            return run_one(block)
        except Exception as e:  # сбой одного блока не должен останавливать прогон
            log.error("S3 %s: не удалось извлечь правила: %s", block.id, e)
            return block, None

    def run_one(block: Block) -> tuple[Block, ExtractionResult]:
        sc = scenarios.get(block.scenario_id or "")
        user = render_prompt(
            "extract_rules",
            kr_title=doc.title,
            age_group=doc.age_group or "",
            scenario_name=sc.name if sc else "-",
            scenario_description=sc.description if sc else "-",
            section_path=" → ".join(block.section_path),
            abbreviations=_abbrevs_in(doc, block.text),
            block_text=block.text,
        )
        return block, llm.json(model=model, system=system, user=user, schema=ExtractionResult, stage="S3_extract", tag=block.id)

    if hasattr(llm, "expect"):
        llm.expect("S3_extract", len(blocks))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, blocks))

    rules: list[Rule] = []
    rejected: list[dict] = []
    for block, res in results:
        if res is None:
            rejected.append({"block_id": block.id, "reason": "блок не обработан (ошибка LLM или сети), перезапустите прогон"})
            continue
        for k, er in enumerate(res.rules, 1):
            score = quote_score(er.quote, block.text)
            if score < quote_threshold:
                rejected.append({"block_id": block.id, "reason": f"цитата не найдена (score={score:.0f})", "rule": er.model_dump()})
                continue
            if _purpose_clarification(er):
                rejected.append({"block_id": block.id, "reason": "уточнение цели («не для …, а для …»), это не запрет", "rule": er.model_dump()})
                continue
            if block.kind == "thesis" and (er.origin == "thesis" or not er.uur):
                er.uur, er.udd = block.uur, block.udd
            apply_drug_flags(er.action, er.quote, block.text)
            rules.append(
                Rule(
                    **er.model_dump(),
                    id=f"R{block.id[1:]}.{k:02d}",
                    block_id=block.id,
                    scenario_id=block.scenario_id,
                    section_id=block.section_id,
                    thesis_id=block.thesis_id,
                    page=block.page,
                    quote_score=score,
                )
            )
    log.info("S3: правил %d, отклонено по цитате %d", len(rules), len(rejected))
    return rules, rejected
