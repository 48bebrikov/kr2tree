"""S2: сборка блоков (единиц подачи в LLM) и распределение разделов по сценариям."""
from __future__ import annotations

import re

from .llm import LLMClient, render_prompt
from .models import Block, Document, Scenario, ScenarioPlan, Section

TABLE_REF = re.compile(r"(?:таб\.?|табл\.?|таблиц\w*)\s*(\d+(?:\.\d+)?[а-яa-z]?)", re.IGNORECASE)
DECISION_TOP_LEVELS = ("2", "3", "4", "5", "6", "7")


def in_scope(section: Section) -> bool:
    return section.numbered and section.id.split(".")[0] in DECISION_TOP_LEVELS


def section_path(doc: Document, section: Section) -> list[str]:
    if not section.numbered:
        return [section.title]
    parts = section.id.split(".")
    path = []
    for i in range(1, len(parts) + 1):
        s = doc.section(".".join(parts[:i]))
        if s:
            path.append(s.title)
    return path


def _with_tables(doc: Document, text: str, budget: int = 3500) -> str:
    extra = []
    for tid in dict.fromkeys(TABLE_REF.findall(text)):
        table = next((t for t in doc.tables if t.id.lower() == tid.lower()), None)
        if table and table.cells:
            rendered = table.markdown()
            if table.text in text:
                text = text.replace(table.text, rendered)
            else:
                extra.append(f"\n[Строки таблицы {table.id}]\n{rendered}")
        elif table and table.text[:80] not in text:
            extra.append(f"\n[Таблица {table.id}, на которую ссылается фрагмент]\n{table.text[:budget]}")
    return text + "".join(extra)


def _chunks(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    out, cur = [], ""
    for sent in re.split(r"(?<=[.;])\s+", text):
        if cur and len(cur) + len(sent) > max_chars:
            out.append(cur)
            cur = ""
        cur = f"{cur} {sent}".strip()
    if cur:
        out.append(cur)
    return out


def build_blocks(doc: Document, max_chars: int = 9000, narrative_min_chars: int = 300) -> list[Block]:
    blocks: list[Block] = []
    covered: dict[str, list[tuple[int, int]]] = {}
    for t in doc.theses:
        sec = doc.section(t.section_id)
        if not sec or not in_scope(sec):
            continue
        after = t.after_text[: max_chars // 2]
        text = (
            f"[Тезис-рекомендация]\n{t.text}\n"
            f"Уровень убедительности рекомендаций: {t.uur}; уровень достоверности доказательств: {t.udd}\n"
        )
        if after:
            text += f"\n[Текст после тезиса: комментарий, таблицы]\n{after}\n"
        blocks.append(
            Block(
                id=f"B{len(blocks) + 1:03d}",
                kind="thesis",
                section_id=sec.id,
                section_path=section_path(doc, sec),
                thesis_id=t.id,
                text=_with_tables(doc, text),
                uur=t.uur,
                udd=t.udd,
                page=t.page,
            )
        )
        after_pos = doc.text.find(after[:60], t.end) if after else -1
        cov_end = after_pos + len(after) if after_pos >= 0 else t.end
        covered.setdefault(sec.id, []).append((t.start, cov_end))

    for sec in doc.sections:
        if not in_scope(sec):
            continue
        spans = sorted(covered.get(sec.id, []))
        pos, leftovers = sec.start + len(sec.title), []
        for a, b in spans:
            if a > pos:
                leftovers.append(doc.text[pos:a])
            pos = max(pos, b)
        if pos < sec.end:
            leftovers.append(doc.text[pos : sec.end])
        narrative = " ".join(s.strip() for s in leftovers if s.strip())
        if len(narrative) < narrative_min_chars:
            continue
        for chunk in _chunks(narrative, max_chars):
            blocks.append(
                Block(
                    id=f"B{len(blocks) + 1:03d}",
                    kind="narrative",
                    section_id=sec.id,
                    section_path=section_path(doc, sec),
                    text=_with_tables(doc, f"[Текст раздела]\n{chunk}"),
                    page=doc.page_of(doc.text.find(chunk[:60], sec.start)) if chunk else sec.page,
                )
            )
    order = {s.id: i for i, s in enumerate(doc.sections)}
    blocks.sort(key=lambda b: (order.get(b.section_id, 0), b.kind != "narrative", b.id))
    for i, b in enumerate(blocks):
        b.id = f"B{i + 1:03d}"
    return blocks


def plan_scenarios(doc: Document, blocks: list[Block], llm: LLMClient, model: str, system: str) -> ScenarioPlan:
    lines = []
    for sec in doc.sections:
        if not in_scope(sec):
            continue
        sec_blocks = [b for b in blocks if b.section_id == sec.id]
        sample = " | ".join(b.text.split("\n", 2)[1][:160] for b in sec_blocks if b.kind == "thesis")[:600]
        lines.append(f"- {sec.id} «{sec.title}» - тезисов: {sum(b.kind == 'thesis' for b in sec_blocks)}; {sample}")
    user = render_prompt(
        "scenarios",
        kr_title=doc.title,
        age_group=doc.age_group or "",
        sections="\n".join(lines),
        algorithm=(doc.algorithm_text or "нет")[:3000],
    )
    plan = llm.json(model=model, system=system, user=user, schema=ScenarioPlan, stage="S2_scenarios")
    return _repair_plan(doc, blocks, plan)


def _repair_plan(doc: Document, blocks: list[Block], plan: ScenarioPlan) -> ScenarioPlan:
    """Каждый раздел с блоками - ровно в одном сценарии; неназначенные наследуют сценарий родителя."""
    owner: dict[str, str] = {}
    for sc in plan.scenarios:
        for sid in sc.section_ids:
            owner.setdefault(sid, sc.id)
    for sc in plan.scenarios:
        sc.section_ids = [sid for sid in sc.section_ids if owner.get(sid) == sc.id]
    needed = {b.section_id for b in blocks}
    for sid in sorted(needed - owner.keys()):
        parts = sid.split(".")
        parent = next((owner[".".join(parts[:i])] for i in range(len(parts) - 1, 0, -1) if ".".join(parts[:i]) in owner), None)
        if parent is None:
            other = next((s for s in plan.scenarios if s.id == "other"), None)
            if other is None:
                other = Scenario(id="other", name="Прочее", description="Рекомендации вне основных сценариев", section_ids=[])
                plan.scenarios.append(other)
            parent = other.id
        owner[sid] = parent
        next(s for s in plan.scenarios if s.id == parent).section_ids.append(sid)
    for b in blocks:
        b.scenario_id = owner.get(b.section_id)
    return plan
