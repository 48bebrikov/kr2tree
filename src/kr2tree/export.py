"""S8: экспорт леса деревьев в Mermaid и HTML-просмотрщик."""
from __future__ import annotations

import html
import itertools
import json
from pathlib import Path

from .conditions import branch_formula, format_branch
from .logic import fmt_expr
from .models import Condition, CriterionCount, Forest, Junction, Negation, Node, ObservationCount, Rule, ScenarioTree, SourcedCriterion, Vocabulary

def _esc(s: str) -> str:
    return s.replace('"', "#quot;").replace("\n", " ")


def _evidence_rank(r: Rule | None, rid: str) -> tuple:
    if r is None or not r.uur:
        return (3, 9, rid)
    return ({"A": 0, "B": 1, "C": 2}.get(r.uur, 3), int(r.udd) if str(r.udd).isdigit() else 9, rid)


def rule_short(r: Rule | None, rid: str) -> str:
    if r is None:
        return f"{rid} ?"
    a = r.action
    core = " ".join(x for x in (a.drug_inn, a.dose, a.route) if x) if a.drug_inn else a.text
    ev = f" [{r.uur}{r.udd}]" if r.uur else ""
    marks = (" #" if a.off_label else "") + (" **" if a.zhnvlp else "")
    link = f"<a href='#{rid}'>{rid}</a>"
    return f"{link}: {core[:160]}{marks}{ev}"


def _lines(ids: list[str], rules: dict[str, Rule], prefix: str = "") -> list[str]:
    ordered = sorted(ids, key=lambda i: _evidence_rank(rules.get(i), i))
    return [prefix + rule_short(rules.get(i), i) for i in ordered]


def _body(lines: list[str]) -> str:
    # Пустая подпись даёт n[""] / n(""), и Mermaid рисует «Syntax error in text».
    return "<br/>".join(lines) or "пустой узел"


def _edge_label(label: str, limit: int = 36) -> str:
    """Длинная подпись стрелки в одну строку обрезается прямоугольником Mermaid. Перенос - через <br/>."""
    text = _esc(label).strip()
    if not text:
        return " "
    lines: list[str] = []
    cur = ""
    for word in text.split():
        if cur and len(cur) + 1 + len(word) > limit:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    if cur:
        lines.append(cur)
    return "<br/>".join(lines)


def _draw_next(node: Node) -> Node | None:
    """Цепочка ref на один и тот же сценарий - повтор одного перехода. Хвост «глубина ограничена» после неё не рисуем."""
    nxt = node.next
    if node.type != "ref" or nxt is None or nxt.type != "ref" or nxt.scenario_id != node.scenario_id:
        return nxt
    while nxt.next is not None and nxt.next.type == "ref" and nxt.next.scenario_id == node.scenario_id:
        nxt = nxt.next
    rest = nxt.next
    if rest is not None and rest.type == "gap" and rest.label == "глубина ограничена":
        return None
    return rest


def tree_to_mermaid(tree: ScenarioTree, rules: dict[str, Rule], vocab: Vocabulary, scenario_names: dict[str, str]) -> str:
    counter = itertools.count(1)
    out = ["flowchart TD"]

    def node_text(n: Node) -> tuple[str, str, str | None]:
        nid = f"n{next(counter)}"
        link_to = (n.rule_ids or n.add_on_rule_ids or n.constraint_rule_ids or [None])[0]
        if n.type == "decision":
            return nid, f'{nid}{{"{_esc(n.label or "?")}"}}', None
        if n.type == "leaf":
            body = [f"<b>{_esc(n.label)}</b>"] if n.label else []
            body += [_esc(x) for x in _lines(n.rule_ids, rules)]
            body += [_esc(x) for x in _lines(n.add_on_rule_ids, rules, "+ ")]
            body += [_esc(x) for x in _lines(n.constraint_rule_ids, rules, "✗ ")]
            return nid, f'{nid}["{_body(body)}"]:::leaf', link_to
        if n.type == "action":
            body = [f"<b>{_esc(n.label)}</b>"] if n.label else []
            body += [_esc(x) for x in _lines(n.rule_ids, rules)]
            return nid, f'{nid}("{_body(body)}"):::action', link_to
        if n.type == "ref":
            name = scenario_names.get(n.scenario_id or "", n.scenario_id or "?")
            return nid, f'{nid}[["→ {_esc(name)}"]]:::ref', n.scenario_id
        return nid, f'{nid}[/"ПРОБЕЛ В КР: {_esc(n.label)}"/]:::gap', None

    def walk(n: Node) -> str:
        nid, decl, link_to = node_text(n)
        out.append("    " + decl)
        if link_to:
            out.append(f'    click {nid} href "#{link_to}" "Открыть"')
        for b in n.branches:
            child = walk(b.node)
            label = b.label or format_branch(b.when, vocab)
            out.append(f'    {nid} -->|"{_edge_label(label)}"| {child}')
        nxt = _draw_next(n)
        if nxt is not None:
            child = walk(nxt)
            out.append(f"    {nid} --> {child}")
        if n.on_unknown is not None:
            child = walk(n.on_unknown)
            out.append(f'    {nid} -. "Данных недостаточно" .-> {child}')
        if n.diagnostic_outcome and n.diagnostic_outcome.status == "met":
            link_checks(nid, tree.diagnostic_checks)
        return nid

    def link_checks(parent: str, scenario_ids: list[str]) -> None:
        for scenario_id in scenario_ids:
            nid = f"n{next(counter)}"
            out.append(f'    {nid}[["→ {_esc(scenario_names[scenario_id])}"]]:::ref')
            out.append(f"    {parent} -.-> {nid}")
            out.append(f'    click {nid} href "#{scenario_id}" "Открыть"')

    root = walk(tree.root)
    if tree.result_router:
        link_checks(root, tree.diagnostic_checks + [tree.result_router])
    if tree.general_rule_ids:
        out.append(f'    g0["<b>Всем пациентам сценария</b><br/>{"<br/>".join(_esc(x) for x in _lines(tree.general_rule_ids, rules))}"]:::general')
        out.append(f'    click g0 href "#{tree.general_rule_ids[0]}" "источник"')
        out.append(f"    g0 -.-> {root}")
    if tree.constraint_rule_ids:
        out.append(f'    x0["<b>Не рекомендуется</b><br/>{"<br/>".join(_esc(x) for x in _lines(tree.constraint_rule_ids, rules))}"]:::constraint')
        out.append(f'    click x0 href "#{tree.constraint_rule_ids[0]}" "источник"')
        out.append(f"    x0 -.-> {root}")
    out += [
        "    classDef leaf fill:#e8f5e9,stroke:#2e7d32",
        "    classDef action fill:#e3f2fd,stroke:#1565c0",
        "    classDef ref fill:#fff8e1,stroke:#f9a825",
        "    classDef gap fill:#ffebee,stroke:#c62828,stroke-dasharray:4",
        "    classDef general fill:#f3e5f5,stroke:#6a1b9a",
        "    classDef constraint fill:#fbe9e7,stroke:#bf360c",
    ]
    return "\n".join(out)


def write_outputs(
    out_dir: Path,
    forest: Forest,
    rules: list[Rule],
    vocab: Vocabulary,
    scenario_names: dict[str, str],
    report: dict,
) -> Path:
    by_id = {r.id: r for r in rules}
    mm_dir = out_dir / "mermaid"
    mm_dir.mkdir(parents=True, exist_ok=True)
    diagrams = []
    trees = ([forest.router] if forest.router else []) + forest.trees
    scenario_names = {**{tree.scenario_id: tree.title for tree in trees}, **scenario_names}
    for t in trees:
        code = tree_to_mermaid(t, by_id, vocab, scenario_names)
        (mm_dir / f"{t.scenario_id.strip('_')}.mmd").write_text(code, encoding="utf-8")
        diagrams.append((t, code))
    path = out_dir / "forest.html"
    path.write_text(_html(forest, diagrams, rules, vocab, report), encoding="utf-8")
    return path


def _sources(formula: Condition):
    if isinstance(formula, SourcedCriterion):
        yield formula
        yield from _sources(formula.operand)
    elif isinstance(formula, Negation):
        yield from _sources(formula.operand)
    elif isinstance(formula, ObservationCount) and formula.where is not None:
        yield from _sources(formula.where)
    elif isinstance(formula, (Junction, CriterionCount)):
        for item in formula.operands if isinstance(formula, Junction) else formula.criteria:
            yield from _sources(item)


def _html(forest, diagrams, rules, vocab, report) -> str:
    e = html.escape
    parts = [f"<h1>{e(forest.title)} - деревья решений</h1>", _summary(report)]
    parts.append("<nav>" + " · ".join(f'<a href="#{e(t.scenario_id)}">{e(t.title)}</a>' for t, _ in diagrams) + ' · <a href="#rules">Правила</a> · <a href="#vocab">Словарь</a> · <a href="#qc">Критерии качества</a></nav>')
    tree_reports = report.get("trees", {})
    for t, code in diagrams:
        info = tree_reports.get(t.scenario_id, {})
        issues = info.get("issues") or (report.get("router_issues") if t.scenario_id == "__router__" else [])
        parts.append(f'<section id="{e(t.scenario_id)}"><h2>{e(t.title)}</h2>')
        if info:
            parts.append(f"<p class=meta>узлов {info['nodes']}, листьев {info['leaves']}, пробелов {info['gaps']}, глубина {info['depth']}; ошибок {info['errors']}, предупреждений {info['warnings']}</p>")
        parts.append(f'<div class="diagram"><div class="mermaid">{e(code)}</div></div>')
        if t.root.branches and t.root.branches[0].node.diagnostic_outcome:
            formula = branch_formula(t.root.branches[0].when)
            if formula is not None:
                terms = {term.code: term for term in _sources(formula)}
                parts.append("<details><summary>Критерии и формула</summary><ul>" + "".join(
                    f'<li>{e(term.code)}. {e(term.label)}. <a href="{e(term.source_uri)}">КР, с. {term.page}</a></li>'
                    for term in terms.values()
                ) + f"</ul><p>{e(format_branch(t.root.branches[0].when, vocab))}</p></details>")
        if issues:
            parts.append("<details><summary>Замечания проверки</summary><ul>" + "".join(
                f"<li class={e(i['level'])}>[{e(i['code'])}] {e(i['where'])}: {e(i['message'])}</li>" for i in issues) + "</ul></details>")
        parts.append("</section>")

    rows = []
    for r in rules:
        conds = "<br>".join(e(format_branch(x, vocab)) for x in r.requirements) or "<i>" + e("; ".join(c.text for c in r.conditions)) + "</i>"
        exc = "<br>".join(e(fmt_expr(x, vocab)) for x in r.exception_exprs)
        rows.append(
            f'<tr id="{e(r.id)}" class="{e(r.polarity)}"><td>{e(r.id)}</td><td>{e(r.scenario_id or "")}</td><td>{e(r.kind)}</td>'
            f"<td>{'НЕ ' if r.polarity == 'not_recommended' else ''}{e(r.action.text)}"
            f"{' · ЖНВЛП' if r.action.zhnvlp else ''}{' · off-label' if r.action.off_label else ''}"
            f"{' · дубль ' + e(r.duplicate_of) if r.duplicate_of else ''}</td><td>{conds}</td><td>{exc}</td>"
            f"<td>{e((r.uur or '') + (r.udd or ''))}</td><td>{e(r.section_id)}, с. {r.page}</td><td class=q>«{e(r.quote)}» ({r.quote_score:.0f})</td></tr>"
        )
    parts.append('<section id="rules"><h2>Правила</h2><table><tr><th>id</th><th>сценарий</th><th>вид</th><th>действие</th><th>условия</th><th>исключения</th><th>УУР/УДД</th><th>источник</th><th>цитата (сходство)</th></tr>' + "".join(rows) + "</table></section>")

    vrows = "".join(
        f"<tr><td>{e(v.name)}</td><td>{e(v.label)}</td><td>{e(v.type)}</td><td>{e(', '.join(f'{x.code}={x.label}' for x in v.values))}{e(' ' + v.unit) if v.unit else ''}</td><td>{e(v.definition)}</td></tr>"
        for v in vocab.variables
    )
    parts.append(f'<section id="vocab"><h2>Словарь переменных</h2><table><tr><th>имя</th><th>название</th><th>тип</th><th>значения</th><th>определение</th></tr>{vrows}</table></section>')

    qc = report.get("quality_criteria")
    if qc:
        qrows = "".join(
            f"<tr class={'ok' if d['in_trees'] else 'miss'}><td>{d['num']}</td><td>{e(d['text'])}</td><td>{', '.join(f'<a href=#{e(i)}>{e(i)}</a>' for i in d['rule_ids'])}</td><td>{'да' if d['in_trees'] else 'нет'}</td></tr>"
            for d in qc["details"]
        )
        parts.append(f'<section id="qc"><h2>Критерии оценки качества</h2><table><tr><th>№</th><th>критерий</th><th>правила</th><th>в деревьях</th></tr>{qrows}</table></section>')

    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>{e(forest.title)}</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px;max-width:1600px}}table{{border-collapse:collapse;font-size:13px}}td,th{{border:1px solid #ccc;padding:4px;vertical-align:top}}
tr.not_recommended td{{background:#fff3f0}}tr.miss td{{background:#ffebee}}.q{{color:#555;max-width:420px}}.meta{{color:#666}}li.error{{color:#c62828}}li.warning{{color:#8d6e00}}
nav{{margin:12px 0}}
.diagram{{overflow-x:auto;overflow-y:hidden;background:#fafafa;border:1px solid #eee;padding:8px;cursor:grab}}
.diagram.dragging{{cursor:grabbing;user-select:none}}
.mermaid{{overflow:hidden}}
.mermaid foreignObject div,.mermaid foreignObject span{{white-space:normal !important}}</style>
<script type="module">import mermaid from 'https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs';
mermaid.initialize({{startOnLoad:false,securityLevel:'loose',maxTextSize:2000000,fontFamily:'system-ui,sans-serif',themeVariables:{{fontFamily:'system-ui,sans-serif',fontSize:'16px'}},flowchart:{{htmlLabels:true,useMaxWidth:false,wrappingWidth:280,nodeSpacing:50,rankSpacing:70}}}});
await document.fonts.ready;
function fitEdgeLabels(svg) {{
  svg.querySelectorAll('g.edgeLabel').forEach(g => {{
    const label = g.querySelector('g.label');
    const fo = g.querySelector('foreignObject');
    const div = fo && fo.querySelector('div');
    if (!label || !fo || !div) return;
    fo.setAttribute('width', 800);
    fo.setAttribute('height', 400);
    div.style.display = 'block';
    div.style.whiteSpace = 'normal';
    div.style.maxWidth = '240px';
    div.style.width = 'max-content';
    div.style.overflow = 'visible';
    const span = div.querySelector('span');
    if (span) {{ span.style.whiteSpace = 'normal'; span.style.display = 'inline-block'; span.style.maxWidth = '240px'; }}
    const w = Math.ceil(div.scrollWidth) + 4;
    const h = Math.ceil(div.scrollHeight) + 4;
    fo.setAttribute('width', w);
    fo.setAttribute('height', h);
    fo.setAttribute('x', 0);
    fo.setAttribute('y', 0);
    label.setAttribute('transform', 'translate(' + (-w / 2) + ', ' + (-h / 2) + ')');
  }});
}}
function contain(el, svg) {{
  const box = el.closest('.diagram');
  const vb = svg.viewBox && svg.viewBox.baseVal;
  const w = vb && vb.width ? vb.width : svg.getBBox().width;
  const h = vb && vb.height ? vb.height : svg.getBBox().height;
  const fit = Math.min(1, Math.max(0.05, (box.clientWidth - 16) / w));
  svg.style.maxWidth = 'none';
  svg.setAttribute('width', w);
  svg.setAttribute('height', h);
  svg.style.transformOrigin = '0 0';
  svg.style.transform = 'scale(' + fit + ')';
  el.style.width = Math.ceil(w * fit) + 'px';
  el.style.height = Math.ceil(h * fit) + 'px';
  box.addEventListener('pointerdown', ev => {{
    if (ev.button !== 0 || ev.target.closest('a')) return;
    box.classList.add('dragging');
    box.dataset.x = ev.clientX;
    box.dataset.y = ev.clientY;
    box.dataset.left = box.scrollLeft;
    box.dataset.top = box.scrollTop;
    box.setPointerCapture(ev.pointerId);
  }});
  box.addEventListener('pointermove', ev => {{
    if (!box.classList.contains('dragging')) return;
    box.scrollLeft = +box.dataset.left - (ev.clientX - +box.dataset.x);
    box.scrollTop = +box.dataset.top - (ev.clientY - +box.dataset.y);
  }});
  const stop = () => box.classList.remove('dragging');
  box.addEventListener('pointerup', stop);
  box.addEventListener('pointercancel', stop);
}}
for (const el of document.querySelectorAll('.mermaid')) {{
  try {{
    await mermaid.run({{nodes: [el]}});
    const svg = el.querySelector('svg');
    if (svg) {{ fitEdgeLabels(svg); contain(el, svg); }}
  }} catch (err) {{
    el.textContent = 'Схема не разобралась: ' + err.message;
  }}
}}
</script>
</head><body>{''.join(parts)}</body></html>"""


def _summary(report: dict) -> str:
    keys = [("theses_total", "тезисов"), ("theses_with_rules", "тезисов с правилами"), ("theses_in_trees", "тезисов в деревьях"),
            ("rules_total", "правил"), ("rules_duplicates", "дублей препаратов"), ("rules_in_trees", "правил в деревьях"),
            ("rules_rejected_by_quote", "отклонено (цитата не найдена)")]
    items = "".join(f"<li>{html.escape(label)}: <b>{report.get(k, '-')}</b></li>" for k, label in keys)
    qc = report.get("quality_criteria")
    if qc:
        items += f"<li>критериев качества: <b>{qc['total']}</b>, сопоставлено с правилами: <b>{qc['mapped_to_rules']}</b>, достижимо в деревьях: <b>{qc['reachable_in_trees']}</b></li>"
    return f"<ul>{items}</ul>"


def dump_json(path: Path, obj) -> None:
    if hasattr(obj, "model_dump"):
        data = obj.model_dump(mode="json")
    elif isinstance(obj, list):
        data = [o.model_dump(mode="json") if hasattr(o, "model_dump") else o for o in obj]
    else:
        data = obj
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
