"""PDF для просмотра: каждая схема на листе своего размера, текст не сжимается под A4."""
from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .export import _draw_next
from .conditions import format_branch
from .models import Forest, Node, Rule, ScenarioTree, Vocabulary

CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
_SVG_ATTR = re.compile(r'\b(width|height)="([0-9.]+)"')


def _chrome() -> Path:
    if CHROME.exists():
        return CHROME
    found = shutil.which("chrome") or shutil.which("google-chrome")
    if not found:
        raise RuntimeError("Не найден Chrome, без него схемы в PDF не нарисовать")
    return Path(found)


def _serve(directory: Path) -> tuple[ThreadingHTTPServer, int]:
    handler = partial(SimpleHTTPRequestHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def _run_chrome(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        [str(_chrome()), "--headless=new", "--disable-gpu", "--no-pdf-header-footer", *args],
        cwd=cwd, capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", errors="replace")[:2000])
    return proc.stdout.decode("utf-8", errors="replace")


def _extract_svgs(page: str) -> list[str]:
    svgs: list[str] = []
    i = 0
    while True:
        start = page.find("<svg", i)
        if start < 0:
            break
        depth = 1
        j = start + 4
        while j < len(page):
            nxt = page.find("<svg", j)
            close = page.find("</svg>", j)
            if close < 0:
                return svgs
            if nxt != -1 and nxt < close:
                depth += 1
                j = nxt + 4
            else:
                depth -= 1
                j = close + len("</svg>")
                if depth == 0:
                    svgs.append(page[start:j])
                    i = j
                    break
        else:
            break
    return svgs


def _svg_size(svg: str) -> tuple[float, float]:
    attrs = dict(_SVG_ATTR.findall(svg[:800]))
    return float(attrs.get("width", "0")), float(attrs.get("height", "0"))


def _render_html(codes: list[tuple[str, str]]) -> str:
    blocks = "\n".join(f'<h2>{html.escape(title)}</h2><div class="mermaid">{html.escape(code)}</div>' for title, code in codes)
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<style>body{{margin:0}}.mermaid svg{{max-width:none !important}}</style>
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
    const span = div.querySelector('span');
    if (span) {{ span.style.whiteSpace = 'normal'; span.style.display = 'inline-block'; span.style.maxWidth = '240px'; }}
    const w = Math.ceil(div.scrollWidth) + 4;
    const h = Math.ceil(div.scrollHeight) + 4;
    fo.setAttribute('width', w);
    fo.setAttribute('height', h);
    label.setAttribute('transform', 'translate(' + (-w / 2) + ', ' + (-h / 2) + ')');
  }});
}}
for (const el of document.querySelectorAll('.mermaid')) {{
  await mermaid.run({{nodes: [el]}});
  const svg = el.querySelector('svg');
  if (svg) fitEdgeLabels(svg);
}}
document.body.dataset.ready = '1';
</script></head><body>{blocks}</body></html>"""


def _namespace_svg(svg: str, prefix: str) -> str:
    """В каждой схеме узлы называются n1, n2, … В одном HTML одинаковые id склеивают рисунки при печати."""
    ids = sorted(set(re.findall(r'\bid="([^"]+)"', svg)), key=len, reverse=True)
    for item in ids:
        svg = svg.replace(f'id="{item}"', f'id="{prefix}{item}"')
        svg = svg.replace(f"url(#{item})", f"url(#{prefix}{item})")
        svg = svg.replace(f"url('#{item}')", f"url('#{prefix}{item}')")
        svg = svg.replace(f'href="#{item}"', f'href="#{prefix}{item}"')
    return svg


def _prefix_mermaid(code: str, prefix: str) -> str:
    ids = set(re.findall(r"\b((?:n|g)\d+)\b", code))
    if not ids:
        return code
    pattern = re.compile(r"\b(?:" + "|".join(sorted(ids, key=len, reverse=True)) + r")\b")
    return pattern.sub(lambda match: prefix + match.group(0), code)


def _cover_html(title: str, summary: str) -> str:
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<style>
@page {{ size: A4; margin: 16mm; }}
body {{ margin: 0; font-family: system-ui, sans-serif; }}
h1 {{ font-size: 22px; }}
p, li {{ font-size: 16px; }}
</style></head><body>
<h1>{html.escape(title)} - деревья решений</h1>{summary}
<p>Каждая схема на отдельном большом листе, текст не ужат. В просмотрщике выберите масштаб 100% или больше: режим «страница целиком» снова делает рисунок мелким. На лист A4 схема целиком не помещается.</p>
<ul><li>зелёный - итоговое назначение</li><li>синий - шаг действия</li>
<li>жёлтый - переход в другой сценарий</li><li>красный пунктир - пробел: рекомендация этого не закрывает</li>
<li>фиолетовый - верно для всех пациентов сценария</li></ul>
</body></html>"""


def _sheet_html(name: str, meta: str, svg: str, svg_w: float, svg_h: float) -> str:
    page_w = max((svg_w + 80) / 96 * 25.4, 210)
    page_h = max((svg_h + 200) / 96 * 25.4, 297)
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<style>
@page {{ size: {page_w:.1f}mm {page_h:.1f}mm; margin: 8mm; }}
body {{ margin: 0; font-family: system-ui, sans-serif; }}
h2 {{ font-size: 28px; margin: 0 0 8px; }}
p {{ font-size: 16px; }}
svg {{ max-width: none !important; }}
</style></head><body>
<h2>{html.escape(name)}</h2><p>{html.escape(meta)}</p>
{_namespace_svg(svg, "p_")}
</body></html>"""


def branch_heading(label: str, when, vocab: Vocabulary) -> str:
    """В схеме подпись часто равна «да». Для чтения нужно само условие."""
    cond = format_branch(when, vocab)
    name = (label or "").strip()
    if not name or name.lower() in {"да", "нет", "иначе"}:
        return cond
    if name.lower() == cond.lower():
        return cond
    return f"{name}. {cond}"


def _rule_line(rules: dict[str, Rule], rid: str, prefix: str = "") -> str:
    rule = rules.get(rid)
    if rule is None:
        return f"{prefix}{rid}: правило не найдено"
    action = rule.action
    core = " ".join(x for x in (action.drug_inn, action.dose, action.route) if x) if action.drug_inn else action.text
    ev = f" [{rule.uur}{rule.udd}]" if rule.uur else ""
    marks = (" #" if action.off_label else "") + (" **" if action.zhnvlp else "")
    return f"{prefix}{rid}: {core}{marks}{ev}"


def _rules_html(ids: list[str], rules: dict[str, Rule], prefix: str = "") -> str:
    if not ids:
        return ""
    items = "".join(f"<li>{html.escape(_rule_line(rules, rid, prefix))}</li>" for rid in ids)
    return f"<ul class=rules>{items}</ul>"


def _node_html(node: Node, rules: dict[str, Rule], vocab: Vocabulary, names: dict[str, str]) -> str:
    kind = node.type
    label = html.escape(node.label or ("пустой узел" if kind in {"leaf", "action"} else "без подписи"))
    body = ""
    if kind == "ref":
        title = names.get(node.scenario_id or "", node.scenario_id or "сценарий")
        body = f'<div class="node ref">Переход: {html.escape(title)}</div>'
    elif kind == "gap":
        body = f'<div class="node gap">Пробел: {html.escape(node.label or "рекомендация это не закрывает")}</div>'
    elif kind == "decision":
        body = f'<div class="node decision">{label}</div>'
    elif kind == "action":
        rules_html = _rules_html(node.rule_ids, rules) + _rules_html(node.constraint_rule_ids, rules, "нельзя ")
        body = f'<div class="node action"><div class=name>{label}</div>{rules_html}</div>'
    else:
        rules_html = (
            _rules_html(node.rule_ids, rules)
            + _rules_html(node.add_on_rule_ids, rules, "дополнительно ")
            + _rules_html(node.constraint_rule_ids, rules, "нельзя ")
        )
        body = f'<div class="node leaf"><div class=name>{label}</div>{rules_html}</div>'
    branches = []
    for branch in node.branches:
        heading = html.escape(branch_heading(branch.label, branch.when, vocab))
        klass = "when else" if branch.when == "else" else "when"
        branches.append(f'<div class=branch><div class="{klass}">{heading}</div>{_node_html(branch.node, rules, vocab, names)}</div>')
    kids = f'<div class=kids>{"".join(branches)}</div>' if branches else ""
    nxt = _draw_next(node)
    follow = f'<div class=follow>далее</div>{_node_html(nxt, rules, vocab, names)}' if nxt is not None else ""
    return body + kids + follow


def _tree_section(tree: ScenarioTree, rules: dict[str, Rule], vocab: Vocabulary, names: dict[str, str], meta: str) -> str:
    general = _rules_html(tree.general_rule_ids, rules)
    banned = _rules_html(tree.constraint_rule_ids, rules, "нельзя ")
    head = ""
    if general or banned:
        head = f'<div class="node general"><div class=name>Для всего сценария</div>{general}{banned}</div>'
    return (
        f'<section class=tree><h2>{html.escape(tree.title)}</h2>'
        f'<p class=meta>{html.escape(meta)}</p>{head}{_node_html(tree.root, rules, vocab, names)}</section>'
    )


def readable_html(forest: Forest, rules: list[Rule], vocab: Vocabulary, names: dict[str, str], report: dict) -> str:
    by_id = {r.id: r for r in rules}
    info = report.get("trees", {})
    trees = ([forest.router] if forest.router else []) + forest.trees
    parts = []
    for tree in trees:
        src = info.get(tree.scenario_id) or {}
        meta = ""
        if src:
            meta = (f"узлов {src['nodes']}, листьев {src['leaves']}, пробелов {src['gaps']}, "
                    f"глубина {src['depth']}; ошибок {src['errors']}, предупреждений {src['warnings']}")
        parts.append(_tree_section(tree, by_id, vocab, names, meta))
    summary = (
        f"<li>тезисов в деревьях: <b>{report.get('theses_in_trees', '-')}</b> из {report.get('theses_total', '-')}</li>"
        f"<li>правил в деревьях: <b>{report.get('rules_in_trees', '-')}</b> из {report.get('rules_total', '-')}</li>"
    )
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>{html.escape(forest.title)}</title>
<style>
@page {{ size: A4; margin: 14mm 14mm 16mm; }}
body {{ font-family: system-ui, sans-serif; font-size: 11pt; color: #222; margin: 0; }}
h1 {{ font-size: 18pt; margin: 0 0 8px; }}
h2 {{ font-size: 14pt; margin: 0 0 4px; }}
.cover {{ page-break-after: always; }}
.tree {{ break-before: page; }}
.meta, .note {{ color: #555; font-size: 10pt; }}
.node {{ break-inside: avoid; margin: 4px 0; padding: 6px 8px; border-radius: 6px; }}
.decision {{ border: 1.5px solid #222; font-weight: 650; }}
.leaf {{ background: #e8f5e9; border-left: 4px solid #2e7d32; }}
.action {{ background: #e3f2fd; border-left: 4px solid #1565c0; }}
.ref {{ background: #fff8e1; border-left: 4px solid #f9a825; }}
.gap {{ background: #ffebee; border-left: 4px solid #c62828; }}
.general {{ background: #f3e5f5; border-left: 4px solid #6a1b9a; }}
.kids {{ margin: 2px 0 8px 12px; padding-left: 8px; border-left: 1px solid #ccc; }}
.when {{ font-size: 10pt; color: #333; margin: 8px 0 2px; }}
.when::before {{ content: "если "; font-weight: 650; }}
.when.else::before {{ content: none; }}
.follow {{ font-size: 10pt; color: #555; margin: 4px 0 2px 12px; }}
.rules {{ margin: 4px 0 0; padding-left: 16px; }}
.rules li {{ margin: 1px 0; }}
.name {{ font-weight: 650; }}
</style></head><body>
<section class=cover><h1>{html.escape(forest.title)} - деревья решений</h1>
<p>Та же сборка, разложенная по листам A4. Ветки подписаны условием, а не словом «да». Цвет блока: зелёный - назначение, синий - шаг, жёлтый - переход в другой сценарий, красный - пробел, фиолетовый - верно для всех пациентов сценария.</p>
<ul>{summary}</ul>
<p class=note>Рисунок схемы на большом листе - в файле forest.pdf. Этот файл - чтобы читать текст.</p>
</section>
{''.join(parts)}</body></html>"""


def _print_pdf(html_text: str, work: Path, out: Path) -> None:
    work.mkdir(exist_ok=True)
    (work / "read.html").write_text(html_text, encoding="utf-8")
    server, port = _serve(work)
    try:
        target = out.resolve()
        _run_chrome(["--virtual-time-budget=30000", f"--print-to-pdf={target}", f"http://127.0.0.1:{port}/read.html"], work)
        deadline = time.time() + 20
        while time.time() < deadline and not (target.exists() and target.stat().st_size > 1000):
            time.sleep(0.25)
        if not target.exists():
            raise RuntimeError("Chrome не записал PDF")
    finally:
        server.shutdown()


def write_readable_pdf(run_dir: Path) -> Path:
    run_dir = Path(run_dir)
    forest = Forest.model_validate_json((run_dir / "05_forest.json").read_text(encoding="utf-8"))
    report = json.loads((run_dir / "07_report.json").read_text(encoding="utf-8"))
    rules = [Rule.model_validate(r) for r in json.loads((run_dir / "04_rules_normalized.json").read_text(encoding="utf-8"))]
    vocab = Vocabulary.model_validate_json((run_dir / "04_vocabulary.json").read_text(encoding="utf-8"))
    plan = json.loads((run_dir / "02_scenarios.json").read_text(encoding="utf-8"))
    names = {s["id"]: s["name"] for s in plan["scenarios"]}
    out = run_dir / "forest_a4.pdf"
    _print_pdf(readable_html(forest, rules, vocab, names, report), run_dir / "_pdf_read", out)
    shutil.rmtree(run_dir / "_pdf_read", ignore_errors=True)
    return out


def _print_one(work: Path, port: int, name: str, dest: Path) -> Path:
    target = dest.resolve()
    _run_chrome(
        ["--virtual-time-budget=30000", f"--print-to-pdf={target}", f"http://127.0.0.1:{port}/{name}"],
        work,
    )
    deadline = time.time() + 20
    while time.time() < deadline and not (target.exists() and target.stat().st_size > 1000):
        time.sleep(0.25)
    if not target.exists() or target.stat().st_size < 1000:
        raise RuntimeError(f"Chrome не записал {dest.name}")
    return target


def _merge_pdfs(parts: list[Path], out: Path) -> None:
    import fitz

    merged = fitz.open()
    try:
        for part in parts:
            src = fitz.open(part)
            merged.insert_pdf(src)
            src.close()
        tmp = out.with_name(out.stem + ".tmp.pdf")
        merged.save(tmp)
    finally:
        merged.close()
    tmp.replace(out)


def write_forest_pdf(run_dir: Path) -> Path:
    run_dir = Path(run_dir)
    forest = Forest.model_validate_json((run_dir / "05_forest.json").read_text(encoding="utf-8"))
    report = json.loads((run_dir / "07_report.json").read_text(encoding="utf-8"))
    trees = ([forest.router] if forest.router else []) + forest.trees
    codes = []
    for tree in trees:
        code = (run_dir / "mermaid" / f"{tree.scenario_id.strip('_')}.mmd").read_text(encoding="utf-8")
        codes.append((tree.title, tree.scenario_id, code))
    work = run_dir / "_pdf"
    work.mkdir(exist_ok=True)
    server, port = _serve(work)
    try:
        sheets = []
        info = report.get("trees", {})
        for i, (title, sid, code) in enumerate(codes):
            print(f"схема {i + 1}/{len(codes)}: {title}", flush=True)
            (work / "render.html").write_text(
                _render_html([(title, _prefix_mermaid(code, f"s{i}_"))]), encoding="utf-8"
            )
            page = _run_chrome(
                ["--virtual-time-budget=120000", "--dump-dom", f"http://127.0.0.1:{port}/render.html"], work
            )
            svgs = _extract_svgs(page)
            if len(svgs) != 1:
                raise RuntimeError(f"«{title}»: отрисовано схем {len(svgs)}, ожидалась одна")
            svg = svgs[0]
            if sid == "diagnosis" and "R064.01" in svg:
                raise RuntimeError("В схему диагностики попали узлы другого сценария")
            w, h = _svg_size(svg)
            meta_src = info.get(sid) or {}
            meta = ""
            if meta_src:
                meta = (f"узлов {meta_src['nodes']}, листьев {meta_src['leaves']}, пробелов {meta_src['gaps']}, "
                        f"глубина {meta_src['depth']}; ошибок {meta_src['errors']}, предупреждений {meta_src['warnings']}")
            sheets.append((title, meta, svg, w, h))
        summary_bits = [
            ("тезисов", report.get("theses_total")),
            ("тезисов в деревьях", report.get("theses_in_trees")),
            ("правил", report.get("rules_total")),
            ("правил в деревьях", report.get("rules_in_trees")),
        ]
        summary = "<ul>" + "".join(f"<li>{html.escape(str(label))}: <b>{value}</b></li>" for label, value in summary_bits) + "</ul>"
        parts: list[Path] = []
        (work / "cover.html").write_text(_cover_html(forest.title, summary), encoding="utf-8")
        parts.append(_print_one(work, port, "cover.html", work / "cover.pdf"))
        for i, (title, meta, svg, w, h) in enumerate(sheets):
            print(f"лист {i + 1}/{len(sheets)}: {title}", flush=True)
            name = f"sheet{i}.html"
            (work / name).write_text(_sheet_html(title, meta, svg, w, h), encoding="utf-8")
            parts.append(_print_one(work, port, name, work / f"sheet{i}.pdf"))
        out = (run_dir / "forest.pdf").resolve()
        _merge_pdfs(parts, out)
        shutil.rmtree(work, ignore_errors=True)
        return out
    finally:
        server.shutdown()
