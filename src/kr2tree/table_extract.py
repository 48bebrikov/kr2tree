"""Универсальный опциональный экстрактор решающих таблиц (критерии, стадирование, скрининг) для любой КР."""
from __future__ import annotations

import logging
import re
from typing import Literal

from pydantic import BaseModel

from .conditions import validate_condition
from .llm import LLMClient, render_prompt
from .models import (
    Branch, Condition, DiagnosticOutcome, Document, Forest, Node, ScenarioTree, Table, Variable, Vocabulary,
)
from .rdf_terms import CR, local

log = logging.getLogger(__name__)

_SKIP_CAPTION = re.compile(
    r"(?:шкала оценки уровн|уровень достоверности|уровень убедительности|критерии (?:оценки )?качества|"
    r"разовая доза|рекомендуемые режимы|лекарственные средства|препараты,\s*рекомендован|"
    r"группы препаратов|принадлежность регионарных|перечень|лекарственные препараты для)",
    re.I,
)
_DECISION_CAPTION = re.compile(
    r"(?:диагностические критерии|критерии диагностики|критерии установления|группировка по стадиям|"
    r"стадирование|стратификация риска|скрининг|классификаци\w+ по стадиям|оценка степени|шкала\s+(?:риск|оценк|тяжест))",
    re.I,
)
_CRITERION_LETTERS = re.compile(r"(?<!\S)([A-EАВСЕ])\.\s+")
_DOSE_BODY = re.compile(r"(?:разовая доза|суточная доза|мг/м²|цикличность|дни введения)", re.I)


def is_decision_table(table: Table) -> bool:
    """Определяет без хардкода конкретной болезни, задаёт ли таблица формальные критерии классификации/диагноза/стадии."""
    caption = f"{table.caption} {table.html_caption}".strip()
    body = table.markdown() if table.cells else table.text
    if not body or len(body) < 40:
        return False
    if _SKIP_CAPTION.search(caption):
        return False
    if _DOSE_BODY.search(body[:300]) and not _DECISION_CAPTION.search(caption):
        return False
    if _DECISION_CAPTION.search(caption):
        return True
    # Проверка на классическую структуру критериев A., B., C. в теле таблицы.
    trans = str.maketrans("АВСЕ", "ABCE")
    letters = {m.group(1).translate(trans) for m in _CRITERION_LETTERS.finditer(body)}
    if {"A", "B", "C"} <= letters:
        return True
    return False


class TableOutcome(BaseModel):
    code: str
    label: str
    category: Literal["diagnosis", "stage", "risk", "classification"] = "diagnosis"
    condition: Condition
    quote: str = ""


class TableCriteriaResult(BaseModel):
    variables: list[Variable] = []
    outcomes: list[TableOutcome] = []


TableCriteriaResult.model_rebuild()


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", text.strip()).strip("_").lower() or "item"


def _abbrevs_for(text: str, abbreviations: dict[str, str]) -> str:
    found = [f"{k} — {v}" for k, v in abbreviations.items() if re.search(rf"(?<!\w){re.escape(k)}(?!\w)", text)]
    return "; ".join(found[:25]) or "нет"


def extract_decision_tables(
    doc: Document,
    vocab: Vocabulary,
    llm: LLMClient,
    model: str,
    system: str,
) -> tuple[Vocabulary, list[ScenarioTree]]:
    """Находит решающие таблицы в любой КР и извлекает из них исполнимые деревья решений + атомарные переменные."""
    candidates = [t for t in doc.tables if is_decision_table(t)]
    if not candidates:
        log.info("S4b: решающие таблицы в документе не обнаружены — шаг пропущен")
        return vocab, []

    log.info("S4b: обнаружено решающих таблиц: %d (%s)", len(candidates), ", ".join(t.id for t in candidates))
    known_vars = {v.name: v for v in vocab.variables}
    trees: list[ScenarioTree] = []
    used_ids: set[str] = set()

    for table in candidates:
        table_text = (table.markdown() if table.cells else table.text)[:9000]
        existing_summary = "\n".join(
            f"- {v.name} ({v.type}): {v.label}" + (f" [{', '.join(x.code for x in v.values)}]" if v.values else "")
            for v in known_vars.values()
        ) or "нет"
        user = render_prompt(
            "extract_table_criteria",
            kr_title=doc.title,
            age_group=doc.age_group or "",
            abbreviations=_abbrevs_for(table_text, doc.abbreviations),
            table_id=table.id,
            page=str(table.page or "?"),
            caption=table.html_caption or table.caption,
            table_text=table_text,
            existing_variables=existing_summary,
        )
        try:
            res = llm.json(
                model=model,
                system=system,
                user=user,
                schema=TableCriteriaResult,
                stage="S4b_table_criteria",
                tag=f"T_{table.id}",
            )
        except Exception as exc:
            log.warning("S4b таблица %s: не удалось извлечь критерии: %s", table.id, exc)
            continue

        # Безопасно добавляем новые переменные (не перезаписывая конфликтующие существующие).
        merged_vars = dict(known_vars)
        for v in res.variables:
            if v.name not in merged_vars:
                merged_vars[v.name] = v
        trial_vocab = Vocabulary(variables=list(merged_vars.values()), collections=list(vocab.collections))

        accepted_outcomes = 0
        for outcome in res.outcomes:
            err = validate_condition(outcome.condition, trial_vocab)
            if err:
                log.warning("S4b таблица %s (%s): отклонена некорректная формула: %s", table.id, outcome.code, err)
                continue
            sid = f"tbl_{_slug(table.id)}_{_slug(outcome.code)}"
            while sid in used_ids:
                sid += "_x"
            used_ids.add(sid)
            class_uri = str(local("table_outcome", f"{doc.doc_id}/{table.id}/{outcome.code}"))
            met_leaf = Node(
                type="leaf",
                label=outcome.label,
                diagnostic_outcome=DiagnosticOutcome(
                    status="met",
                    code=outcome.code,
                    classification_uri=class_uri,
                ),
            )
            not_met_leaf = Node(
                type="leaf",
                label=f"Критерии «{outcome.label}» не выполнены",
                diagnostic_outcome=DiagnosticOutcome(
                    status="not_met",
                    code=outcome.code,
                    classification_uri=class_uri,
                ),
            )
            unknown_leaf = Node(
                type="leaf",
                label="Недостаточно данных",
                diagnostic_outcome=DiagnosticOutcome(
                    status="insufficient_data",
                    code=outcome.code,
                    classification_uri=class_uri,
                ),
            )
            tree = ScenarioTree(
                scenario_id=sid,
                title=f"Таблица {table.id}: {outcome.label}",
                root=Node(
                    type="decision",
                    label=f"Выполнены критерии «{outcome.label}» (табл. {table.id})?",
                    branches=[
                        Branch(
                            label="Да",
                            when=outcome.condition,
                            node=met_leaf,
                            source_text=outcome.quote or f"Таблица {table.id}, с. {table.page or '?'}",
                        ),
                        Branch(label="Нет", when="else", node=not_met_leaf),
                    ],
                    on_unknown=unknown_leaf,
                ),
            )
            trees.append(tree)
            accepted_outcomes += 1
        if accepted_outcomes:
            known_vars = merged_vars
            log.info("S4b таблица %s: извлечено %d вычислимых критериальных деревьев", table.id, accepted_outcomes)

    return Vocabulary(variables=list(known_vars.values()), collections=list(vocab.collections)), trees


def attach_table_trees(forest: Forest, table_trees: list[ScenarioTree]) -> Forest:
    """Присоединяет извлечённые из таблиц деревья классификации к лесу и к сценарию диагностики (если он есть)."""
    if not table_trees:
        return forest
    existing_ids = {t.scenario_id for t in forest.trees}
    new_trees = [t for t in table_trees if t.scenario_id not in existing_ids]
    if not new_trees:
        return forest
    diag = next((t for t in forest.trees if t.scenario_id == "diagnosis"), None)
    updated = []
    for t in forest.trees:
        if diag is not None and t.scenario_id == diag.scenario_id:
            checks = list(dict.fromkeys([*t.diagnostic_checks, *(x.scenario_id for x in new_trees)]))
            updated.append(t.model_copy(update={"diagnostic_checks": checks}))
        else:
            updated.append(t)
    return forest.model_copy(update={"trees": [*updated, *new_trees]})
