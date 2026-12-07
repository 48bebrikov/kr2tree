"""Генератор автономной веб-страницы (прототипа МИС/СППВР) для интерактивной проверки
решающих деревьев и RDF-графа любого прогона kr2tree без запуска сервера.

Единая карта пациента слева -> автоматический вывод всех сработавших диагнозов,
назначений, противопоказаний, RDF-профиля и SPARQL 1.1 запросов справа.

Использование:
    python scripts/build_mis_demo.py data/runs/KR295_4_deepseek_v4_1_flash
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def _compact_terms(onto: dict) -> dict:
    out = {}
    for k, v in onto.get("terms", {}).items():
        out[k] = {
            "kind": v.get("kind"),
            "label": v.get("label"),
            "uri": v.get("uri"),
            "predicate": v.get("predicate"),
            "object": v.get("object"),
            "status": v.get("status"),
            "origin": v.get("origin"),
            "matches": [
                {"system": m.get("system"), "code": m.get("code"), "uri": m.get("uri"), "relation": m.get("relation")}
                for m in v.get("matches", [])
            ],
        }
    return out


def _compact_rules(rules: list[dict]) -> dict[str, dict]:
    out = {}
    for r in rules:
        act = r.get("action") or {}
        out[r["id"]] = {
            "id": r["id"],
            "scenario_id": r.get("scenario_id"),
            "thesis_id": r.get("thesis_id"),
            "section_id": r.get("section_id"),
            "page": r.get("page"),
            "uur": r.get("uur"),
            "udd": r.get("udd"),
            "polarity": r.get("polarity"),
            "kind": r.get("kind"),
            "text": act.get("text") or "",
            "drug_inn": act.get("drug_inn"),
            "dose": act.get("dose"),
            "quote": r.get("quote") or "",
            "requirements": r.get("requirements") or [],
            "exception_exprs": r.get("exception_exprs") or [],
            "exceptions_text": [e.get("text") or "" for e in (r.get("exceptions") or [])],
            "duplicate_of": r.get("duplicate_of"),
        }
    return out


def _compact_queries(queries_data: dict) -> list[dict]:
    out = []
    for q in queries_data.get("queries", []):
        out.append({
            "scenario_id": q.get("scenario_id"),
            "leaf_uri": q.get("leaf_uri"),
            "label": q.get("label"),
            "kind": q.get("kind"),
            "rule_ids": q.get("rule_ids") or [],
            "diagnosis_code": q.get("diagnosis_code"),
            "decisions": q.get("decisions") or [],
            "select_sparql": q.get("select_sparql") or "",
            "ask_sparql": q.get("ask_sparql") or "",
        })
    return out


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>МИС / СППВР — Единая карта пациента (__TITLE__)</title>
<style>
  :root {
    --bg: #f4f6f9;
    --card: #ffffff;
    --border: #dce2ea;
    --text: #1b2430;
    --muted: #5c6878;
    --blue: #18589c;
    --blue-bg: #ebf3fc;
    --green: #177245;
    --green-bg: #e7f6ee;
    --red: #b42318;
    --red-bg: #fdeceb;
    --amber: #9c6210;
    --amber-bg: #fef5e5;
    --mono: ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", Menlo, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text);
    line-height: 1.45; font-size: 14px;
  }
  header {
    background: #102a43; color: #fff; padding: 14px 22px;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
    box-shadow: 0 2px 6px rgba(16,42,67,.18);
  }
  header h1 { margin: 0; font-size: 18px; font-weight: 600; }
  header .sub { font-size: 12px; color: #bcccdc; margin-top: 2px; }
  .mode-switch {
    display: inline-flex; background: rgba(255,255,255,.12); border-radius: 6px; padding: 3px;
  }
  .mode-switch button {
    border: 0; background: transparent; color: #d9e2ec; padding: 5px 10px;
    border-radius: 4px; font-size: 12px; cursor: pointer; font-weight: 500;
  }
  .mode-switch button.active { background: #fff; color: #102a43; }
  .preset-bar {
    background: #fff; border-bottom: 1px solid var(--border); padding: 10px 22px;
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
  }
  .preset-bar .lbl { font-size: 12px; font-weight: 600; color: var(--muted); margin-right: 4px; }
  .btn {
    border: 1px solid var(--border); background: #fff; color: var(--text);
    padding: 5px 11px; border-radius: 6px; font-size: 12px; cursor: pointer; font-weight: 500;
    transition: all .12s;
  }
  .btn:hover { background: var(--blue-bg); border-color: var(--blue); color: var(--blue); }
  .btn.danger:hover { background: var(--red-bg); border-color: var(--red); color: var(--red); }
  .btn.primary { background: var(--blue); color: #fff; border-color: var(--blue); }
  .btn.primary:hover { background: #12447a; color: #fff; }
  .layout {
    display: grid; grid-template-columns: minmax(380px, 490px) 1fr; gap: 16px;
    padding: 16px 22px 32px; max-width: 1600px; margin: 0 auto; align-items: start;
  }
  @media (max-width: 980px) { .layout { grid-template-columns: 1fr; } }
  .panel {
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    box-shadow: 0 1px 3px rgba(16,24,40,.04); overflow: hidden;
  }
  .panel-head {
    padding: 12px 16px; border-bottom: 1px solid var(--border); background: #f9fafb;
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  }
  .panel-head h2 { margin: 0; font-size: 15px; font-weight: 600; }
  .panel-body { padding: 14px 16px; }
  .filter-row {
    display: flex; gap: 8px; align-items: center; margin-bottom: 12px; flex-wrap: wrap;
  }
  .filter-row input[type="search"] {
    flex: 1; min-width: 160px; padding: 6px 10px; border: 1px solid var(--border);
    border-radius: 6px; font-size: 13px;
  }
  .filter-row select {
    padding: 6px 8px; border: 1px solid var(--border); border-radius: 6px; font-size: 12px; background: #fff;
  }
  .fields-list { max-height: 74vh; overflow-y: auto; padding-right: 4px; }
  details.var-group {
    border: 1px solid var(--border); border-radius: 8px; margin-bottom: 10px; background: #fafbfc;
    overflow: hidden;
  }
  details.var-group summary {
    padding: 9px 12px; cursor: pointer; font-weight: 600; font-size: 13px;
    background: #f1f5f9; display: flex; justify-content: space-between; align-items: center;
    user-select: none; list-style: none;
  }
  details.var-group summary::-webkit-details-marker { display: none; }
  details.var-group[open] summary { border-bottom: 1px solid var(--border); }
  .var-group-body { padding: 10px 10px 4px; }
  .field-card {
    border: 1px solid var(--border); border-radius: 7px; padding: 9px 11px; margin-bottom: 8px;
    background: #fff; transition: border-color .15s;
  }
  .field-card.filled { border-left: 3px solid var(--blue); }
  .field-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; margin-bottom: 5px; }
  .field-label { font-weight: 600; font-size: 13px; }
  .field-def { font-size: 11.5px; color: var(--muted); margin-bottom: 6px; }
  .field-meta { font-size: 10.5px; color: #8290a0; font-family: var(--mono); margin-top: 5px; }
  .badge {
    display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 600;
    white-space: nowrap;
  }
  .badge.need { background: var(--amber-bg); color: var(--amber); }
  .badge.ok { background: var(--green-bg); color: var(--green); }
  .badge.no { background: #edf1f5; color: var(--muted); }
  .badge.err { background: var(--red-bg); color: var(--red); }
  .badge.blue { background: var(--blue-bg); color: var(--blue); }
  .seg { display: inline-flex; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
  .seg button {
    border: 0; background: #fff; padding: 4px 11px; font-size: 12px; cursor: pointer;
    border-right: 1px solid var(--border); color: var(--muted);
  }
  .seg button:last-child { border-right: 0; }
  .seg button.sel-unk { background: #f1f5f9; color: var(--text); font-weight: 600; }
  .seg button.sel-yes { background: var(--green); color: #fff; font-weight: 600; }
  .seg button.sel-no { background: var(--red); color: #fff; font-weight: 600; }
  .num-row { display: flex; align-items: center; gap: 8px; }
  .num-row input {
    width: 110px; padding: 5px 8px; border: 1px solid var(--border); border-radius: 6px; font-size: 13px;
  }
  .num-row .unit { font-size: 12px; color: var(--muted); }
  .chips { display: flex; flex-wrap: wrap; gap: 5px; }
  .chip {
    border: 1px solid var(--border); background: #f8fafc; color: var(--text);
    padding: 4px 9px; border-radius: 16px; font-size: 12px; cursor: pointer; user-select: none;
  }
  .chip.on { background: var(--blue); color: #fff; border-color: var(--blue); }
  .closed-toggle {
    display: inline-flex; align-items: center; gap: 5px; margin-top: 6px; font-size: 11.5px; color: var(--muted);
    cursor: pointer;
  }
  select.enum-sel {
    width: 100%; padding: 6px 8px; border: 1px solid var(--border); border-radius: 6px; font-size: 13px; background: #fff;
  }
  .out-tabs { display: flex; gap: 4px; flex-wrap: wrap; }
  .out-tab {
    border: 1px solid transparent; background: transparent; color: var(--muted);
    padding: 6px 12px; border-radius: 6px; font-size: 13px; cursor: pointer; font-weight: 600;
  }
  .out-tab.active { background: var(--blue-bg); color: var(--blue); border-color: #c5dcf5; }
  .summary-strip {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-bottom: 14px;
  }
  .stat-card {
    border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; background: #fafbfc;
  }
  .stat-card .num { font-size: 20px; font-weight: 700; line-height: 1.1; }
  .stat-card .lbl { font-size: 11.5px; color: var(--muted); margin-top: 3px; }
  .stat-card.ok { background: var(--green-bg); border-color: #a7f3d0; }
  .stat-card.ok .num { color: var(--green); }
  .stat-card.err { background: var(--red-bg); border-color: #fecaca; }
  .stat-card.err .num { color: var(--red); }
  .dx-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; margin-bottom: 14px;
  }
  .dx-card {
    border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; background: #fff;
  }
  .dx-card.met { border-color: #4ade80; background: var(--green-bg); box-shadow: 0 2px 6px rgba(23,114,69,.1); }
  .dx-card.not_met { border-color: var(--border); background: #f8fafc; opacity: .78; }
  .dx-card.insufficient_data { border-color: #fcd34d; background: var(--amber-bg); }
  .dx-title { font-weight: 600; font-size: 13px; margin: 5px 0 3px; }
  .dx-uri { font-family: var(--mono); font-size: 11px; color: #065f46; word-break: break-all; }
  .section-title {
    font-size: 12.5px; font-weight: 700; text-transform: uppercase; letter-spacing: .03em;
    color: var(--muted); margin: 16px 0 8px; display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .scenario-filter {
    display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 12px;
  }
  .sc-pill {
    border: 1px solid var(--border); background: #fff; color: var(--text);
    padding: 4px 10px; border-radius: 999px; font-size: 12px; cursor: pointer;
    display: inline-flex; align-items: center; gap: 5px;
  }
  .sc-pill.active { background: var(--blue); color: #fff; border-color: var(--blue); }
  .sc-pill .cnt {
    font-size: 11px; font-weight: 700; padding: 0 5px; border-radius: 999px;
    background: rgba(0,0,0,.07);
  }
  .sc-pill.active .cnt { background: rgba(255,255,255,.22); }
  .rule-card {
    border: 1px solid var(--border); border-left: 4px solid var(--green);
    border-radius: 7px; padding: 10px 12px; margin-bottom: 8px; background: #fff;
  }
  .rule-card.contra { border-left-color: var(--red); background: #fffafa; }
  .rule-card.constraint { border-left-color: var(--amber); background: #fffdf7; }
  .rule-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; flex-wrap: wrap; }
  .rule-title { font-weight: 600; font-size: 13.5px; }
  .rule-tags { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 5px; }
  .tag {
    font-family: var(--mono); font-size: 11px; padding: 1px 6px; border-radius: 4px;
    background: #f1f5f9; color: #334155; border: 1px solid #e2e8f0;
  }
  .tag.sct { background: #ecfdf5; color: #065f46; border-color: #a7f3d0; }
  .tag.atc { background: #eff6ff; color: #1e40af; border-color: #bfdbfe; }
  .tag.nmu { background: #f5f3ff; color: #5b21b6; border-color: #ddd6fe; }
  .tag.sc { background: #f8fafc; color: #475569; font-family: var(--sans); }
  details.quote { margin-top: 6px; font-size: 12px; color: var(--muted); }
  details.quote summary { cursor: pointer; font-weight: 500; color: var(--blue); }
  details.quote p { margin: 5px 0 0; padding: 6px 9px; background: #f8fafc; border-radius: 5px; border-left: 2px solid #cbd5e1; }
  details.trace-acc {
    border: 1px solid var(--border); border-radius: 7px; margin-bottom: 7px; background: #fff; overflow: hidden;
  }
  details.trace-acc summary {
    padding: 8px 11px; cursor: pointer; font-size: 12.5px; font-weight: 600; background: #fafbfc;
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
  }
  .trace-body { padding: 8px 11px; border-top: 1px solid var(--border); }
  .trace-step {
    padding: 5px 8px; border-left: 3px solid #cbd5e1; margin-bottom: 5px; font-size: 12px; background: #fcfcfd;
  }
  .trace-step.ok { border-left-color: var(--green); }
  .trace-step.unk { border-left-color: #f59e0b; background: #fffdf5; }
  .trace-step.gap { border-left-color: #94a3b8; }
  pre.code {
    margin: 0; padding: 12px; background: #0f172a; color: #e2e8f0; border-radius: 8px;
    font-family: var(--mono); font-size: 12px; overflow-x: auto; line-height: 1.45; white-space: pre-wrap;
  }
  .code-bar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; gap: 8px; flex-wrap: wrap; }
  .empty-hint {
    padding: 16px; border: 1px dashed var(--border); border-radius: 8px; text-align: center;
    color: var(--muted); font-size: 13px; background: #fafbfc;
  }
  table.onto-tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
  table.onto-tbl th, table.onto-tbl td {
    border: 1px solid var(--border); padding: 6px 8px; text-align: left; vertical-align: top;
  }
  table.onto-tbl th { background: #f8fafc; font-weight: 600; }
  .mono { font-family: var(--mono); font-size: 11.5px; word-break: break-all; }
</style>
</head>
<body>

<header>
  <div>
    <h1>МИС / СППВР — Единая карта пациента: <span id="kr-title"></span></h1>
    <div class="sub" id="kr-sub"></div>
  </div>
  <div>
    <div class="mode-switch" title="Переключение между трёхзначной логикой Клини (открытый мир) и семантикой SPARQL 1.1 (замкнутый мир)">
      <button id="mode-kleene" class="active" onclick="setMode('kleene')">3-значная логика (открытый мир)</button>
      <button id="mode-cwa" onclick="setMode('cwa')">Замкнутый мир (SPARQL CWA)</button>
    </div>
  </div>
</header>

<div class="preset-bar" id="preset-bar">
  <span class="lbl">Клинические примеры:</span>
</div>

<div class="layout">
  <!-- ЛЕВАЯ ПАНЕЛЬ: ЕДИНАЯ КАРТА ПАЦИЕНТА -->
  <section class="panel">
    <div class="panel-head">
      <h2>Единая карта пациента</h2>
      <span class="badge blue" id="filled-count">Заполнено: 0</span>
    </div>
    <div class="panel-body">
      <div class="filter-row">
        <input type="search" id="var-search" placeholder="Поиск симптома, признака или анамнеза..." oninput="renderFields()">
        <select id="var-scope" onchange="renderFields()">
          <option value="all">Все разделы карты</option>
          <option value="filled">Только заполненные</option>
        </select>
      </div>
      <div class="fields-list" id="fields-list"></div>
    </div>
  </section>

  <!-- ПРАВАЯ ПАНЕЛЬ: ЕДИНОЕ ЗАКЛЮЧЕНИЕ ПО ВСЕМ ДЕРЕВЬЯМ -->
  <section class="panel">
    <div class="panel-head">
      <div class="out-tabs">
        <button class="out-tab active" data-tab="clinical" onclick="setOutTab('clinical')">Единое заключение СППВР</button>
        <button class="out-tab" data-tab="trace" onclick="setOutTab('trace')">Трассировка деревьев</button>
        <button class="out-tab" data-tab="rdf" onclick="setOutTab('rdf')">RDF-профиль пациента</button>
        <button class="out-tab" data-tab="sparql" onclick="setOutTab('sparql')">Сработавшие SPARQL 1.1</button>
        <button class="out-tab" data-tab="onto" onclick="setOutTab('onto')">Привязка URI</button>
      </div>
    </div>
    <div class="panel-body" id="output-area"></div>
  </section>
</div>

<script id="kr-data" type="application/json">__DATA_JSON__</script>
<script>
const DATA = JSON.parse(document.getElementById("kr-data").textContent);
const VARS = Object.fromEntries(DATA.vocab.variables.map(v => [v.name, v]));
const TREES = Object.fromEntries(DATA.forest.trees.map(t => [t.scenario_id, t]));
const RULES = DATA.rules;
const TERMS = DATA.terms;
const QUERIES = DATA.queries;

const state = {
  mode: "kleene",        // "kleene" | "cwa"
  outTab: "clinical",    // "clinical" | "trace" | "rdf" | "sparql" | "onto"
  scenarioFilter: "all", // "all" или конкретный scenario_id для фильтрации рекомендаций
  values: {},
  closedSets: {},
  openGroups: new Set(["grp_diag_tables"]), // по умолчанию открыт блок диагностических признаков
};

// ---------- Сбор переменных по деревьям и автоматическая группировка единой карты ----------
function collectVarsCond(c, out) {
  if (!c || typeof c === "string") return;
  if (Array.isArray(c)) { c.forEach(x => collectVarsCond(x, out)); return; }
  if (c.var) out.add(c.var);
  if (c.operand) collectVarsCond(c.operand, out);
  if (c.where) collectVarsCond(c.where, out);
  if (c.operands) c.operands.forEach(x => collectVarsCond(x, out));
  if (c.criteria) c.criteria.forEach(x => collectVarsCond(x, out));
}
function collectVarsNode(n, out) {
  if (!n) return;
  (n.branches || []).forEach(b => { collectVarsCond(b.when, out); collectVarsNode(b.node, out); });
  collectVarsNode(n.next, out);
  collectVarsNode(n.on_unknown, out);
}

const TREE_VARS = {};
DATA.forest.trees.forEach(t => {
  const s = new Set();
  collectVarsNode(t.root, s);
  TREE_VARS[t.scenario_id] = Array.from(s);
});

// Единая карта: каждая переменная попадает ровно в один логический раздел (без дублирования!)
function buildFormGroups() {
  const assigned = new Set();
  const groups = [];

  const tableTrees = DATA.forest.trees.filter(t => t.scenario_id.startsWith("tbl_"));
  if (tableTrees.length) {
    const diagTableVars = [];
    for (const tt of tableTrees) {
      for (const vn of TREE_VARS[tt.scenario_id]) {
        if (!assigned.has(vn) && VARS[vn]) {
          assigned.add(vn);
          diagTableVars.push(VARS[vn]);
        }
      }
    }
    if (diagTableVars.length) {
      groups.push({ id: "grp_diag_tables", title: "Симптомы и диагностические критерии (все таблицы КР)", vars: diagTableVars });
    }
  }

  for (const t of DATA.forest.trees) {
    if (t.scenario_id.startsWith("tbl_")) continue;
    const list = [];
    for (const vn of TREE_VARS[t.scenario_id]) {
      if (!assigned.has(vn) && VARS[vn]) {
        assigned.add(vn);
        list.push(VARS[vn]);
      }
    }
    if (list.length) {
      groups.push({ id: "grp_" + t.scenario_id, title: t.title, vars: list });
    }
  }

  const rest = DATA.vocab.variables.filter(v => !assigned.has(v.name));
  if (rest.length) {
    groups.push({ id: "grp_other", title: "Прочие признаки словаря", vars: rest });
  }
  return groups;
}
const FORM_GROUPS = buildFormGroups();

// ---------- Логический движок (3-значная логика Клини / CWA) ----------
function asList(x) { return Array.isArray(x) ? x : (x == null ? [] : [x]); }

function evalExpr(expr) {
  const v = VARS[expr.var];
  if (!v) return "unknown";
  const val = state.values[expr.var];
  const isCwa = state.mode === "cwa";

  if (v.type === "bool") {
    if (val === undefined) {
      if (!isCwa) return "unknown";
      return expr.op === "is_false" ? "true" : "false";
    }
    return (val === (expr.op === "is_true")) ? "true" : "false";
  }
  if (v.type === "number") {
    if (val === undefined || Number.isNaN(val)) return isCwa ? "false" : "unknown";
    const bound = Number(expr.value);
    const ops = { ">": val > bound, ">=": val >= bound, "<": val < bound, "<=": val <= bound, "==": val === bound };
    return ops[expr.op] ? "true" : "false";
  }
  if (v.type === "enum") {
    if (val === undefined) {
      if (!isCwa) return "unknown";
      return (expr.op === "!=" || expr.op === "not_in") ? "true" : "false";
    }
    const targets = new Set(asList(expr.value));
    let res = targets.has(val);
    if (expr.op === "!=" || expr.op === "not_in") res = !res;
    return res ? "true" : "false";
  }
  if (v.type === "set") {
    const chosen = state.values[expr.var] || new Set();
    const targets = asList(expr.value);
    const hasHit = targets.some(code => chosen.has(code));
    const isClosed = isCwa || !!state.closedSets[expr.var];
    if (expr.op === "contains") return hasHit ? "true" : (isClosed ? "false" : "unknown");
    if (expr.op === "not_contains") return hasHit ? "false" : (isClosed ? "true" : "unknown");
  }
  return "unknown";
}

function evalCond(c) {
  if (!c) return "true";
  if (Array.isArray(c)) {
    let hasUnk = false;
    for (const item of c) {
      const r = evalCond(item);
      if (r === "false") return "false";
      if (r === "unknown") hasUnk = true;
    }
    return hasUnk ? "unknown" : "true";
  }
  if (c.var) return evalExpr(c);
  if (c.kind === "not") {
    const r = evalCond(c.operand);
    return r === "true" ? "false" : (r === "false" ? "true" : "unknown");
  }
  if (c.kind === "and" || c.kind === "or") {
    const decisive = c.kind === "and" ? "false" : "true";
    let hasUnk = false;
    for (const op of (c.operands || [])) {
      const r = evalCond(op);
      if (r === decisive) return decisive;
      if (r === "unknown") hasUnk = true;
    }
    if (hasUnk) return "unknown";
    return c.kind === "and" ? "true" : "false";
  }
  if (c.kind === "count") {
    const res = (c.criteria || []).map(evalCond);
    const t = res.filter(x => x === "true").length;
    const p = t + res.filter(x => x === "unknown").length;
    const lo = c.min_count ?? 0;
    const hi = c.max_count ?? res.length;
    if (p < lo || t > hi) return "false";
    if (t >= lo && p <= hi) return "true";
    return "unknown";
  }
  if (c.operand) return evalCond(c.operand);
  return "unknown";
}

function missingVarsCond(c, out) {
  if (!c) return;
  if (Array.isArray(c)) { c.forEach(x => { if (evalCond(x) === "unknown") missingVarsCond(x, out); }); return; }
  if (c.var) { if (evalExpr(c) === "unknown") out.add(c.var); return; }
  if (c.kind === "not") { missingVarsCond(c.operand, out); return; }
  if (c.kind === "and" || c.kind === "or") {
    if (evalCond(c) !== "unknown") return;
    (c.operands || []).forEach(op => { if (evalCond(op) === "unknown") missingVarsCond(op, out); });
    return;
  }
  if (c.kind === "count") {
    if (evalCond(c) !== "unknown") return;
    (c.criteria || []).forEach(cr => { if (evalCond(cr) === "unknown") missingVarsCond(cr, out); });
  }
}

function runTree(tree) {
  const trace = [];
  const appliedRules = new Set(tree.general_rule_ids || []);
  const constraintRules = new Set(tree.constraint_rule_ids || []);
  const missing = new Set();
  const matchedPaths = [];
  let outcome = null;
  let status = "done";

  function step(node, path) {
    if (!node) return;
    if (node.type === "decision") {
      const results = [];
      let chosenBranch = null;
      let chosenIdx = -1;
      for (let i = 0; i < (node.branches || []).length; i++) {
        const b = node.branches[i];
        const r = b.when === "else"
          ? (results.includes("true") ? "false" : (results.includes("unknown") ? "unknown" : "true"))
          : evalCond(b.when);
        results.push(r);
        if (r === "true" && chosenBranch === null) { chosenBranch = b; chosenIdx = i + 1; }
      }
      if (chosenBranch) {
        trace.push({ kind: "ok", label: node.label, branch: chosenBranch.label, detail: "Условие выполнено" });
        step(chosenBranch.node, `${path}/branches/${chosenIdx}/target`);
      } else if (results.includes("unknown")) {
        (node.branches || []).forEach((b, i) => {
          if (b.when !== "else" && results[i] === "unknown") missingVarsCond(b.when, missing);
        });
        status = "unknown";
        trace.push({
          kind: "unk",
          label: node.label,
          branch: "Недостаточно данных",
          detail: "Требуется уточнить: " + Array.from(missing).map(v => VARS[v]?.label || v).join(", ")
        });
        if (node.on_unknown) step(node.on_unknown, `${path}/unknown`);
      } else {
        status = "gap";
        trace.push({ kind: "gap", label: node.label, branch: "Нет совпадений", detail: "" });
      }
      return;
    }
    if (node.type === "action") {
      (node.rule_ids || []).forEach(id => appliedRules.add(id));
      (node.add_on_rule_ids || []).forEach(id => appliedRules.add(id));
      (node.constraint_rule_ids || []).forEach(id => constraintRules.add(id));
      matchedPaths.push(path);
      trace.push({ kind: "ok", label: "Действие: " + node.label, branch: "применено", detail: `Правил: ${(node.rule_ids||[]).length}` });
      if (node.next) step(node.next, `${path}/next`);
      return;
    }
    if (node.type === "leaf") {
      (node.rule_ids || []).forEach(id => appliedRules.add(id));
      (node.add_on_rule_ids || []).forEach(id => appliedRules.add(id));
      (node.constraint_rule_ids || []).forEach(id => constraintRules.add(id));
      matchedPaths.push(path);
      if (node.diagnostic_outcome) outcome = { ...node.diagnostic_outcome, label: node.label };
      trace.push({ kind: outcome?.status === "insufficient_data" ? "unk" : "ok", label: "Итог: " + node.label, branch: "лист", detail: "" });
      return;
    }
    if (node.type === "gap") {
      status = "gap";
      trace.push({ kind: "gap", label: node.label, branch: "конец ветви", detail: "" });
    }
  }

  step(tree.root, "root");

  const activeRules = [];
  const excludedRules = [];
  const seenExcluded = new Set();
  for (const rid of appliedRules) {
    const r = RULES[rid];
    if (!r) continue;
    const excs = r.exception_exprs || [];
    const blockedReasons = [];
    for (let i = 0; i < excs.length; i++) {
      if (evalCond(excs[i]) === "true") {
        blockedReasons.push(r.exceptions_text[i] || `${excs[i].var} ${excs[i].op} ${excs[i].value}`);
      }
    }
    if (blockedReasons.length) {
      excludedRules.push({ ...r, blockedReasons, scenarioTitle: tree.title });
      seenExcluded.add(r.id);
    } else {
      activeRules.push({ ...r, scenarioTitle: tree.title });
    }
  }
  // Правила сценария, отсечённые веткой дерева именно из-за противопоказания (семантика cr:ruleTree)
  for (const r of Object.values(RULES)) {
    if (r.scenario_id !== tree.scenario_id || r.duplicate_of || r.polarity !== "recommended" || seenExcluded.has(r.id)) continue;
    const excs = r.exception_exprs || [];
    if (!excs.length) continue;
    if (!(r.requirements || []).every(req => evalCond(req) === "true")) continue;
    const blockedReasons = [];
    for (let i = 0; i < excs.length; i++) {
      if (evalCond(excs[i]) === "true") {
        blockedReasons.push(r.exceptions_text[i] || `${excs[i].var} ${excs[i].op} ${excs[i].value}`);
      }
    }
    if (blockedReasons.length) {
      excludedRules.push({ ...r, blockedReasons, scenarioTitle: tree.title });
      seenExcluded.add(r.id);
    }
  }
  const activeConstraints = Array.from(constraintRules).map(id => RULES[id]).filter(Boolean).map(r => ({ ...r, scenarioTitle: tree.title }));

  // Какие правила сработали именно по конкретным условиям (не просто общие general_rule_ids)
  const generalSet = new Set(tree.general_rule_ids || []);
  const specificRules = activeRules.filter(r => !generalSet.has(r.id));

  return {
    scenario_id: tree.scenario_id,
    title: tree.title,
    isTable: tree.scenario_id.startsWith("tbl_"),
    trace, outcome, status,
    missing: Array.from(missing),
    activeRules, specificRules, excludedRules, activeConstraints, matchedPaths,
  };
}

function runAllTrees() {
  const res = {};
  for (const t of DATA.forest.trees) res[t.scenario_id] = runTree(t);
  return res;
}

// ---------- Генерация RDF-профиля пациента (Turtle) ----------
function shortUri(uri) {
  if (!uri) return "";
  let s = uri;
  try { s = decodeURIComponent(uri); } catch (e) {}
  if (s.startsWith("http://snomed.info/id/")) return "sct:" + s.slice("http://snomed.info/id/".length);
  if (s.startsWith("http://purl.bioontology.org/ontology/ATC/")) return "atc:" + s.slice("http://purl.bioontology.org/ontology/ATC/".length);
  if (s.startsWith("https://example.org/cr/vocab#")) return "cr:" + s.slice("https://example.org/cr/vocab#".length);
  if (s.startsWith("http://qudt.org/vocab/unit/")) return "qudt:" + s.slice("http://qudt.org/vocab/unit/".length);
  return `<${s}>`;
}

function buildPatientTurtle() {
  const lines = [
    "@prefix cr:   <https://example.org/cr/vocab#> .",
    "@prefix sct:  <http://snomed.info/id/> .",
    "@prefix xsd:  <http://www.w3.org/2001/XMLSchema#> .",
    "@prefix ex:   <https://example.org/patient/> .",
    "",
    "ex:p1 a cr:Patient ;",
  ];
  const pTriples = [];
  const absentBlocks = [];
  const usedOntoRows = [];

  for (const v of DATA.vocab.variables) {
    const val = state.values[v.name];
    const propUri = `https://example.org/cr/vocab#property/${v.name}`;
    const featTerm = TERMS["feature/" + v.name] || TERMS["property/" + v.name];

    if (v.type === "bool" && val !== undefined) {
      const objUri = (featTerm && featTerm.uri && featTerm.uri.startsWith("http://snomed.info/id/")) ? featTerm.uri : null;
      if (val === true) {
        pTriples.push(`    <${propUri}> ${objUri ? shortUri(objUri) : '"true"^^xsd:boolean'} ;`);
      } else {
        absentBlocks.push(
`[ a cr:Absent ;
  rdf:subject ex:p1 ;
  rdf:predicate <${propUri}> ;
  rdf:object ${objUri ? shortUri(objUri) : '"true"^^xsd:boolean'} ] .`
        );
      }
      usedOntoRows.push({ label: v.label, type: "bool", value: val ? "Да" : "Нет (cr:Absent)", crUri: propUri, extUri: objUri || "—" });
    } else if (v.type === "number" && val !== undefined && !Number.isNaN(val)) {
      const numStr = Number.isInteger(val) ? `${val}.0` : String(val);
      pTriples.push(`    <${propUri}> "${numStr}"^^xsd:decimal ;`);
      const uTerm = v.unit ? TERMS["unit/" + v.unit] : null;
      usedOntoRows.push({ label: v.label, type: "number", value: `${val} ${v.unit || ""}`.trim(), crUri: propUri, extUri: uTerm?.uri || "—" });
    } else if (v.type === "enum" && val !== undefined) {
      const valTerm = TERMS[`value/${v.name}/${val}`];
      const objUri = valTerm?.uri || `https://example.org/cr/vocab#value/${v.name}/${val}`;
      pTriples.push(`    <${propUri}> ${shortUri(objUri)} ;`);
      const lbl = v.values.find(x => x.code === val)?.label || val;
      usedOntoRows.push({ label: `${v.label} = ${lbl}`, type: "enum", value: val, crUri: propUri, extUri: objUri });
    } else if (v.type === "set") {
      const chosen = state.values[v.name] || new Set();
      if (state.closedSets[v.name]) pTriples.push(`    cr:closedProperty <${propUri}> ;`);
      for (const code of chosen) {
        const valTerm = TERMS[`value/${v.name}/${code}`];
        const objUri = valTerm?.uri || `https://example.org/cr/vocab#value/${v.name}/${code}`;
        pTriples.push(`    <${propUri}> ${shortUri(objUri)} ;`);
        const lbl = v.values.find(x => x.code === code)?.label || code;
        usedOntoRows.push({ label: `${v.label}: ${lbl}`, type: "set", value: code, crUri: propUri, extUri: objUri });
      }
    }
  }

  if (pTriples.length === 0) {
    lines[lines.length - 1] = "ex:p1 a cr:Patient .";
  } else {
    pTriples[pTriples.length - 1] = pTriples[pTriples.length - 1].replace(/;$/, ".");
    lines.push(...pTriples);
  }
  if (absentBlocks.length) {
    lines.push("", "# Явно опровергнутые факты (трёхзначная логика Клини)", ...absentBlocks);
  }
  return { turtle: lines.join("\n"), usedOntoRows };
}

// ---------- Клинические примеры ----------
function buildPresets() {
  const has = (...names) => names.every(n => Boolean(VARS[n]));
  const list = [];
  if (has("migraine_attacks_count", "attack_duration_hours", "headache_characteristics", "associated_symptoms", "no_better_alternative_diagnosis")) {
    list.push({
      name: "Мигрень без ауры (тошнота)",
      open: ["grp_diag_tables"],
      apply: () => {
        state.values = {
          migraine_attacks_count: 6,
          attack_duration_hours: 12,
          headache_characteristics: new Set(["unilateral", "pulsating"]),
          associated_symptoms: new Set(["nausea"]),
          no_better_alternative_diagnosis: true,
        };
        state.closedSets = { headache_characteristics: true, associated_symptoms: true };
      }
    });
    list.push({
      name: "Мигрень без ауры (фото- + фонофобия)",
      open: ["grp_diag_tables"],
      apply: () => {
        state.values = {
          migraine_attacks_count: 6,
          attack_duration_hours: 12,
          headache_characteristics: new Set(["unilateral", "pulsating"]),
          associated_symptoms: new Set(["photophobia", "phonophobia"]),
          no_better_alternative_diagnosis: true,
        };
        state.closedSets = { headache_characteristics: true, associated_symptoms: true };
      }
    });
    list.push({
      name: "Только фотофобия (критерий D не выполнен)",
      open: ["grp_diag_tables"],
      apply: () => {
        state.values = {
          migraine_attacks_count: 6,
          attack_duration_hours: 12,
          headache_characteristics: new Set(["unilateral", "pulsating"]),
          associated_symptoms: new Set(["photophobia"]),
          no_better_alternative_diagnosis: true,
        };
        state.closedSets = { headache_characteristics: true, associated_symptoms: true };
      }
    });
  }
  if (has("aura_attack_count", "aura_visual", "aura_fully_reversible", "aura_gradual_over_5_min", "aura_symptom_duration_5_60_min", "aura_unilateral", "no_better_alternative_diagnosis")) {
    list.push({
      name: "Мигрень с аурой (табл. 3б)",
      open: ["grp_diag_tables"],
      apply: () => {
        state.values = {
          aura_attack_count: 3,
          aura_visual: true,
          aura_fully_reversible: true,
          aura_gradual_over_5_min: true,
          aura_symptom_duration_5_60_min: true,
          aura_unilateral: true,
          no_better_alternative_diagnosis: true,
        };
        state.closedSets = {};
      }
    });
  }
  if (has("migraine_attack_present", "attack_severity", "acute_treatment_history", "cardiovascular_comorbidities")) {
    list.push({
      name: "Тяжёлый приступ (назначение триптанов)",
      open: ["grp_acute_attack"],
      apply: () => {
        state.values = {
          migraine_attacks_count: 6,
          attack_duration_hours: 12,
          headache_characteristics: new Set(["unilateral", "pulsating"]),
          associated_symptoms: new Set(["nausea"]),
          no_better_alternative_diagnosis: true,
          migraine_attack_present: true,
          attack_severity: "severe",
          acute_treatment_history: new Set(["other_analgesics_ineffective"]),
          cardiovascular_comorbidities: new Set(),
          migraine_status: false,
          migraine_subtypes: new Set(["without_aura"]),
        };
        state.closedSets = {
          headache_characteristics: true, associated_symptoms: true,
          cardiovascular_comorbidities: true, migraine_subtypes: true, acute_treatment_history: true,
        };
      }
    });
    list.push({
      name: "Тяжёлый приступ + ИБС (запрет триптанов!)",
      open: ["grp_acute_attack"],
      apply: () => {
        state.values = {
          migraine_attacks_count: 6,
          attack_duration_hours: 12,
          headache_characteristics: new Set(["unilateral", "pulsating"]),
          associated_symptoms: new Set(["nausea"]),
          no_better_alternative_diagnosis: true,
          migraine_attack_present: true,
          attack_severity: "severe",
          acute_treatment_history: new Set(["other_analgesics_ineffective"]),
          cardiovascular_comorbidities: new Set(["ischemic_heart_disease"]),
          migraine_status: false,
          migraine_subtypes: new Set(["without_aura"]),
        };
        state.closedSets = {
          headache_characteristics: true, associated_symptoms: true,
          cardiovascular_comorbidities: true, migraine_subtypes: true, acute_treatment_history: true,
        };
      }
    });
  }
  return list;
}
const PRESETS = buildPresets();

function renderPresets() {
  const bar = document.getElementById("preset-bar");
  bar.innerHTML = `<span class="lbl">Клинические примеры:</span>`;
  PRESETS.forEach(p => {
    const b = document.createElement("button");
    b.className = "btn";
    b.textContent = p.name;
    b.onclick = () => {
      p.apply();
      state.scenarioFilter = "all";
      (p.open || []).forEach(g => state.openGroups.add(g));
      renderAll();
    };
    bar.appendChild(b);
  });
  const clearBtn = document.createElement("button");
  clearBtn.className = "btn danger";
  clearBtn.textContent = "Очистить карту";
  clearBtn.onclick = () => { state.values = {}; state.closedSets = {}; state.scenarioFilter = "all"; renderAll(); };
  bar.appendChild(clearBtn);
}

// ---------- Рендер левой панели (единая карта с аккордеонами) ----------
function isFilled(v) {
  const val = state.values[v.name];
  if (v.type === "set") return (val && val.size > 0) || !!state.closedSets[v.name];
  return val !== undefined && !(typeof val === "number" && Number.isNaN(val));
}

function makeFieldCard(v) {
  const card = document.createElement("div");
  card.className = "field-card" + (isFilled(v) ? " filled" : "");
  card.innerHTML = `
    <div class="field-top"><div class="field-label">${esc(v.label)}</div></div>
    ${v.definition ? `<div class="field-def">${esc(v.definition)}</div>` : ""}
  `;
  const ctrl = document.createElement("div");

  if (v.type === "bool") {
    const val = state.values[v.name];
    const seg = document.createElement("div");
    seg.className = "seg";
    [
      ["Неизвестно", undefined, val === undefined ? "sel-unk" : ""],
      ["Да", true, val === true ? "sel-yes" : ""],
      ["Нет", false, val === false ? "sel-no" : ""],
    ].forEach(([lbl, target, cls]) => {
      const b = document.createElement("button");
      b.textContent = lbl;
      if (cls) b.className = cls;
      b.onclick = () => {
        if (target === undefined) delete state.values[v.name];
        else state.values[v.name] = target;
        renderAll();
      };
      seg.appendChild(b);
    });
    ctrl.appendChild(seg);
  } else if (v.type === "number") {
    const row = document.createElement("div");
    row.className = "num-row";
    const inp = document.createElement("input");
    inp.type = "number";
    inp.step = "any";
    inp.placeholder = "число...";
    if (state.values[v.name] !== undefined) inp.value = state.values[v.name];
    inp.oninput = () => {
      if (inp.value === "") delete state.values[v.name];
      else state.values[v.name] = Number(inp.value);
      updateFilledCounter();
      renderOutput();
    };
    row.appendChild(inp);
    if (v.unit) {
      const u = document.createElement("span");
      u.className = "unit";
      u.textContent = v.unit;
      row.appendChild(u);
    }
    if (state.values[v.name] !== undefined) {
      const clr = document.createElement("button");
      clr.className = "btn";
      clr.textContent = "×";
      clr.onclick = () => { delete state.values[v.name]; renderAll(); };
      row.appendChild(clr);
    }
    ctrl.appendChild(row);
  } else if (v.type === "enum") {
    const sel = document.createElement("select");
    sel.className = "enum-sel";
    const opt0 = document.createElement("option");
    opt0.value = "";
    opt0.textContent = "— Не указано (unknown) —";
    sel.appendChild(opt0);
    for (const item of (v.values || [])) {
      const opt = document.createElement("option");
      opt.value = item.code;
      const vt = TERMS[`value/${v.name}/${item.code}`];
      const sct = vt?.uri?.startsWith("http://snomed.info/id/") ? ` [${shortUri(vt.uri)}]` : "";
      opt.textContent = item.label + sct;
      if (state.values[v.name] === item.code) opt.selected = true;
      sel.appendChild(opt);
    }
    sel.onchange = () => {
      if (!sel.value) delete state.values[v.name];
      else state.values[v.name] = sel.value;
      renderAll();
    };
    ctrl.appendChild(sel);
  } else if (v.type === "set") {
    const chosen = state.values[v.name] || new Set();
    const chips = document.createElement("div");
    chips.className = "chips";
    for (const item of (v.values || [])) {
      const ch = document.createElement("span");
      ch.className = "chip" + (chosen.has(item.code) ? " on" : "");
      const vt = TERMS[`value/${v.name}/${item.code}`];
      const sct = vt?.uri?.startsWith("http://snomed.info/id/") ? ` (${shortUri(vt.uri)})` : "";
      ch.textContent = item.label + sct;
      ch.onclick = () => {
        const next = new Set(state.values[v.name] || []);
        if (next.has(item.code)) next.delete(item.code); else next.add(item.code);
        state.values[v.name] = next;
        renderAll();
      };
      chips.appendChild(ch);
    }
    ctrl.appendChild(chips);
    if (state.mode === "kleene") {
      const lbl = document.createElement("label");
      lbl.className = "closed-toggle";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = !!state.closedSets[v.name];
      cb.onchange = () => { state.closedSets[v.name] = cb.checked; renderAll(); };
      lbl.appendChild(cb);
      lbl.appendChild(document.createTextNode("Перечень собран полностью (cr:closedProperty)"));
      ctrl.appendChild(lbl);
    }
  }
  card.appendChild(ctrl);
  const meta = document.createElement("div");
  meta.className = "field-meta";
  meta.textContent = `cr:property/${v.name} (${v.type})`;
  card.appendChild(meta);
  return card;
}

function updateFilledCounter() {
  const n = DATA.vocab.variables.filter(isFilled).length;
  document.getElementById("filled-count").textContent = `Заполнено: ${n} / ${DATA.vocab.variables.length}`;
}

function renderFields() {
  updateFilledCounter();
  const query = (document.getElementById("var-search").value || "").trim().toLowerCase();
  const scope = document.getElementById("var-scope").value;
  const box = document.getElementById("fields-list");
  box.innerHTML = "";

  let renderedAny = false;
  for (const grp of FORM_GROUPS) {
    let vars = grp.vars;
    if (scope === "filled") vars = vars.filter(isFilled);
    if (query) {
      vars = vars.filter(v =>
        v.label.toLowerCase().includes(query) ||
        v.name.toLowerCase().includes(query) ||
        (v.definition || "").toLowerCase().includes(query) ||
        (v.values || []).some(val => val.label.toLowerCase().includes(query))
      );
    }
    if (!vars.length) continue;
    renderedAny = true;

    const filledInGrp = vars.filter(isFilled).length;
    const det = document.createElement("details");
    det.className = "var-group";
    det.open = Boolean(query) || scope === "filled" || state.openGroups.has(grp.id);
    det.ontoggle = () => {
      if (det.open) state.openGroups.add(grp.id);
      else state.openGroups.delete(grp.id);
    };
    const sum = document.createElement("summary");
    sum.innerHTML = `<span>${esc(grp.title)}</span><span class="badge ${filledInGrp ? "blue" : "no"}">${filledInGrp} / ${vars.length}</span>`;
    det.appendChild(sum);

    const body = document.createElement("div");
    body.className = "var-group-body";
    for (const v of vars) body.appendChild(makeFieldCard(v));
    det.appendChild(body);
    box.appendChild(det);
  }
  if (!renderedAny) {
    box.innerHTML = `<div class="empty-hint">Нет признаков, подходящих под фильтр.</div>`;
  }
}

// ---------- Рендер правой панели (единое заключение по всем деревьям) ----------
function setMode(m) {
  state.mode = m;
  document.getElementById("mode-kleene").classList.toggle("active", m === "kleene");
  document.getElementById("mode-cwa").classList.toggle("active", m === "cwa");
  renderAll();
}
function setOutTab(t) {
  state.outTab = t;
  document.querySelectorAll(".out-tab").forEach(el => el.classList.toggle("active", el.dataset.tab === t));
  renderOutput();
}
function setScenarioFilter(sc) {
  state.scenarioFilter = sc;
  renderOutput();
}

function evRank(r) {
  const u = { A: 0, B: 1, C: 2 }[r.uur] ?? 3;
  const d = /^\d+$/.test(String(r.udd || "")) ? Number(r.udd) : 9;
  return u * 10 + d;
}
function sortByEvidence(list) {
  return [...list].sort((a, b) => evRank(a) - evRank(b) || String(a.id).localeCompare(String(b.id)));
}

function renderRuleCard(r, kind) {
  const drugKey = r.drug_inn ? "drug/" + r.drug_inn.trim().toLowerCase() : null;
  const drugTerm = drugKey ? TERMS[drugKey] : null;
  const sctTag = drugTerm?.uri?.startsWith("http://snomed.info/id/") ? `<span class="tag sct">${esc(shortUri(drugTerm.uri))}</span>` : "";
  const atcMatch = (drugTerm?.matches || []).find(m => m.system === "WHO ATC");
  const atcTag = atcMatch ? `<span class="tag atc">ATC: ${esc(atcMatch.code)}</span>` : "";
  const nmuMatches = (r.text + " " + r.quote).match(/\b[AB]\d{2}\.\d{2,3}\.\d{3}(?:\.\d{3})?\b/g) || [];
  const nmuTags = [...new Set(nmuMatches)].map(c => `<span class="tag nmu">НМУ: ${esc(c)}</span>`).join("");
  const evTag = r.uur ? `<span class="tag" style="background:#fef3c7;color:#92400e;border-color:#fde68a;font-weight:700;">УУР ${esc(r.uur)}${r.udd ? " / УДД " + esc(r.udd) : ""}</span>` : "";

  const cls = kind === "contra" ? "rule-card contra" : (kind === "constraint" ? "rule-card constraint" : "rule-card");
  const badge = kind === "contra"
    ? `<span class="badge err">ПРОТИВОПОКАЗАНО</span>`
    : (kind === "constraint" ? `<span class="badge need">Ограничение</span>` : `<span class="badge ok">Рекомендовано</span>`);

  const title = r.drug_inn ? `${r.drug_inn}${r.dose ? " — " + r.dose : ""}` : r.text;
  const reasonHtml = (r.blockedReasons && r.blockedReasons.length)
    ? `<div style="margin-top:5px;font-size:12px;color:#b42318;"><strong>Причина исключения:</strong> ${esc(r.blockedReasons.join("; "))}</div>`
    : "";

  return `
    <div class="${cls}">
      <div class="rule-head">
        <div class="rule-title">${esc(title)}</div>
        ${badge}
      </div>
      ${r.drug_inn && r.text ? `<div style="font-size:12px;color:#475569;margin-top:3px;">${esc(r.text)}</div>` : ""}
      ${reasonHtml}
      <div class="rule-tags">
        <span class="tag sc">${esc(r.scenarioTitle || r.scenario_id)}</span>
        ${evTag}
        <span class="tag">${esc(r.id)}</span>
        ${r.thesis_id ? `<span class="tag">Тезис ${esc(r.thesis_id)}</span>` : ""}
        ${r.section_id ? `<span class="tag">Разд. ${esc(r.section_id)}</span>` : ""}
        ${r.page ? `<span class="tag">с. ${esc(r.page)}</span>` : ""}
        ${sctTag}${atcTag}${nmuTags}
      </div>
      ${r.quote ? `<details class="quote"><summary>Цитата из КР</summary><p>${esc(r.quote)}</p></details>` : ""}
    </div>
  `;
}

function renderOutput() {
  const allRes = runAllTrees();
  const tableResults = DATA.forest.trees.filter(t => t.scenario_id.startsWith("tbl_")).map(t => allRes[t.scenario_id]);
  const scenarioResults = DATA.forest.trees.filter(t => !t.scenario_id.startsWith("tbl_")).map(t => allRes[t.scenario_id]);

  const metDx = tableResults.filter(r => r.outcome?.status === "met");
  const allExcluded = scenarioResults.flatMap(r => r.excludedRules);
  const allSpecific = scenarioResults.flatMap(r => r.specificRules);
  const allActive = scenarioResults.flatMap(r => r.activeRules);
  const allConstraints = scenarioResults.flatMap(r => r.activeConstraints);

  const area = document.getElementById("output-area");

  if (state.outTab === "clinical") {
    let html = `
      <div class="summary-strip">
        <div class="stat-card ${metDx.length ? "ok" : ""}">
          <div class="num">${metDx.length}</div>
          <div class="lbl">Подтверждённых диагнозов (из ${tableResults.length} таблиц)</div>
        </div>
        <div class="stat-card ${allSpecific.length ? "ok" : ""}">
          <div class="num">${allSpecific.length}</div>
          <div class="lbl">Адресных назначений по условиям</div>
        </div>
        <div class="stat-card ${allExcluded.length ? "err" : ""}">
          <div class="num">${allExcluded.length}</div>
          <div class="lbl">Выявленных противопоказаний</div>
        </div>
        <div class="stat-card">
          <div class="num">${allActive.length}</div>
          <div class="lbl">Всего применимых правил (вкл. общие)</div>
        </div>
      </div>
    `;

    // 1. Все диагностические таблицы сразу (подтверждённые наверх!)
    if (tableResults.length) {
      const ordered = [...tableResults].sort((a, b) => {
        const rank = s => s === "met" ? 0 : (s === "insufficient_data" ? 1 : 2);
        return rank(a.outcome?.status) - rank(b.outcome?.status);
      });
      html += `<div class="section-title"><span>Диагнозы по классификационным таблицам КР (проверяются параллельно)</span></div><div class="dx-grid">`;
      for (const tr of ordered) {
        const st = tr.outcome ? tr.outcome.status : "insufficient_data";
        const badgeTxt = st === "met" ? "ПОДТВЕРЖДЁН" : (st === "not_met" ? "Не выполнен" : "Недостаточно данных");
        const badgeCls = st === "met" ? "ok" : (st === "not_met" ? "no" : "need");
        const dxTerm = tr.outcome ? TERMS["diagnosis/" + tr.outcome.code] : null;
        const uriStr = dxTerm?.uri ? shortUri(dxTerm.uri) : (tr.outcome?.classification_uri ? shortUri(tr.outcome.classification_uri) : "");
        html += `
          <div class="dx-card ${st}">
            <span class="badge ${badgeCls}">${badgeTxt}</span>
            <div class="dx-title">${esc(tr.title)}</div>
            ${st === "met" && uriStr ? `<div class="dx-uri">cr:hasDiagnosis ${esc(uriStr)}</div>` : ""}
            ${st === "insufficient_data" && tr.missing.length ? `<div style="font-size:11.5px;color:#9c6210;margin-top:4px;">Не хватает: ${tr.missing.slice(0,3).map(v => esc(VARS[v]?.label || v)).join(", ")}${tr.missing.length > 3 ? "…" : ""}</div>` : ""}
          </div>
        `;
      }
      html += `</div>`;
    }

    // 2. Фильтр по клиническим сценариям (по умолчанию — ВСЕ этапы сразу)
    html += `<div class="section-title"><span>Решения по клиническим сценариям ведения пациента</span></div>`;
    html += `<div class="scenario-filter">`;
    html += `<button class="sc-pill ${state.scenarioFilter === "all" ? "active" : ""}" onclick="setScenarioFilter('all')">Все сценарии <span class="cnt">${allSpecific.length + allExcluded.length}</span></button>`;
    for (const sr of scenarioResults) {
      const cnt = sr.specificRules.length + sr.excludedRules.length;
      html += `<button class="sc-pill ${state.scenarioFilter === sr.scenario_id ? "active" : ""}" onclick="setScenarioFilter('${esc(sr.scenario_id)}')">${esc(sr.title)} <span class="cnt">${cnt}</span></button>`;
    }
    html += `</div>`;

    const shownSc = state.scenarioFilter === "all" ? scenarioResults : scenarioResults.filter(s => s.scenario_id === state.scenarioFilter);
    const shownExcluded = shownSc.flatMap(s => s.excludedRules);
    const shownSpecific = shownSc.flatMap(s => s.specificRules);
    const shownGeneral = shownSc.flatMap(s => {
      const sp = new Set(s.specificRules.map(x => x.id));
      return s.activeRules.filter(x => !sp.has(x.id));
    });
    const shownConstraints = shownSc.flatMap(s => s.activeConstraints);

    if (shownExcluded.length) {
      html += `<div class="section-title"><span>Выявленные противопоказания (${shownExcluded.length})</span></div>`;
      html += sortByEvidence(shownExcluded).map(r => renderRuleCard(r, "contra")).join("");
    }
    if (shownSpecific.length) {
      html += `<div class="section-title"><span>Сработавшие адресные назначения — отсортировано по УУР/УДД (${shownSpecific.length})</span></div>`;
      html += sortByEvidence(shownSpecific).map(r => renderRuleCard(r, "rec")).join("");
    }
    if (shownConstraints.length) {
      html += `<div class="section-title"><span>Действующие ограничения (${shownConstraints.length})</span></div>`;
      html += sortByEvidence(shownConstraints).map(r => renderRuleCard(r, "constraint")).join("");
    }
    if (shownGeneral.length) {
      html += `
        <details class="trace-acc" style="margin-top:12px;">
          <summary><span>Общие безусловные рекомендации сценариев (${shownGeneral.length})</span><span class="badge no">показать</span></summary>
          <div class="trace-body">${sortByEvidence(shownGeneral).map(r => renderRuleCard(r, "rec")).join("")}</div>
        </details>
      `;
    }
    if (!metDx.length && !shownExcluded.length && !shownSpecific.length) {
      html += `<div class="empty-hint" style="margin-top:10px;">Отметьте симптомы и показатели пациента в единой карте слева (или нажмите один из клинических примеров сверху) — система автоматически проверит все диагностические таблицы и сценарии.</div>`;
    }
    area.innerHTML = html;
    return;
  }

  if (state.outTab === "trace") {
    let html = `<div class="section-title"><span>Пошаговая трассировка по всем ${DATA.forest.trees.length} деревьям</span></div>`;
    for (const t of DATA.forest.trees) {
      const r = allRes[t.scenario_id];
      const badge = r.outcome
        ? (r.outcome.status === "met" ? `<span class="badge ok">Подтверждён</span>` : (r.outcome.status === "not_met" ? `<span class="badge no">Не выполнен</span>` : `<span class="badge need">Недостаточно данных</span>`))
        : (r.specificRules.length || r.excludedRules.length ? `<span class="badge ok">Сработали правила (${r.specificRules.length})</span>` : (r.status === "unknown" ? `<span class="badge need">Ожидает данные</span>` : `<span class="badge no">Только общие</span>`));
      const autoOpen = (r.outcome?.status === "met" || r.specificRules.length > 0 || r.excludedRules.length > 0) ? "open" : "";
      html += `
        <details class="trace-acc" ${autoOpen}>
          <summary><span>${esc(t.title)}</span>${badge}</summary>
          <div class="trace-body">
            ${r.trace.map(s => `<div class="trace-step ${s.kind}"><strong>${esc(s.label)}</strong> &rarr; <em>${esc(s.branch)}</em>${s.detail ? `<div style="color:#64748b;font-size:11.5px;">${esc(s.detail)}</div>` : ""}</div>`).join("")}
          </div>
        </details>
      `;
    }
    area.innerHTML = html;
    return;
  }

  if (state.outTab === "rdf") {
    const { turtle } = buildPatientTurtle();
    area.innerHTML = `
      <div class="code-bar">
        <strong>Сгенерированный RDF-граф пациента (формат Turtle, онтология cr:)</strong>
        <button class="btn primary" onclick="copyText('rdf-code')">Скопировать Turtle</button>
      </div>
      <pre class="code" id="rdf-code">${esc(turtle)}</pre>
    `;
    return;
  }

  if (state.outTab === "sparql") {
    const matchedQueries = [];
    for (const t of DATA.forest.trees) {
      const r = allRes[t.scenario_id];
      for (const q of QUERIES) {
        if (q.scenario_id === t.scenario_id && r.matchedPaths.some(p => q.leaf_uri.endsWith("/" + p))) {
          matchedQueries.push({ ...q, treeTitle: t.title });
        }
      }
    }
    if (!matchedQueries.length) {
      area.innerHTML = `<div class="empty-hint">Пока не сработал ни один узел-решение. Заполните карту пациента слева или выберите клинический пример сверху — здесь появятся все сработавшие запросы SPARQL 1.1.</div>`;
      return;
    }
    area.innerHTML = matchedQueries.map((q, idx) => `
      <div style="margin-bottom:16px;">
        <div class="code-bar">
          <strong>${esc(q.treeTitle)} &rarr; ${esc(q.label)} (${q.rule_ids.length ? "правил: " + q.rule_ids.length : "диагноз"})</strong>
          <button class="btn primary" onclick="copyText('sp-${idx}')">Скопировать SPARQL</button>
        </div>
        <pre class="code" id="sp-${idx}">${esc(q.select_sparql)}</pre>
      </div>
    `).join("");
    return;
  }

  if (state.outTab === "onto") {
    const { usedOntoRows } = buildPatientTurtle();
    if (!usedOntoRows.length) {
      area.innerHTML = `<div class="empty-hint">Заполните хотя бы один признак пациента слева, чтобы увидеть сопоставление введённых фактов с URI онтологий.</div>`;
      return;
    }
    area.innerHTML = `
      <table class="onto-tbl">
        <thead><tr><th>Признак / симптом</th><th>Тип</th><th>Значение</th><th>Локальный URI (cr:)</th><th>Внешняя онтология / значение</th></tr></thead>
        <tbody>
          ${usedOntoRows.map(row => `
            <tr>
              <td>${esc(row.label)}</td>
              <td><code>${esc(row.type)}</code></td>
              <td>${esc(row.value)}</td>
              <td class="mono">${esc(shortUri(row.crUri))}</td>
              <td class="mono">${esc(shortUri(row.extUri))}</td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    `;
  }
}

function renderAll() { renderFields(); renderOutput(); }
function copyText(id) {
  const el = document.getElementById(id);
  if (el) navigator.clipboard?.writeText(el.textContent).catch(() => {});
}
function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

document.getElementById("kr-title").textContent = `${DATA.forest.doc_id} «${DATA.forest.title}»`;
document.getElementById("kr-sub").textContent =
  `Единая оценка всех ${DATA.forest.trees.length} деревьев | Правил: ${Object.keys(RULES).length} | Признаков: ${DATA.vocab.variables.length} | SPARQL 1.1: ${QUERIES.length}`;
renderPresets();
renderAll();
</script>
</body>
</html>
"""


def build(run_dir: Path, out_path: Path | None = None) -> Path:
    vocab = json.loads((run_dir / "04_vocabulary.json").read_text(encoding="utf-8"))
    rules = json.loads((run_dir / "04_rules_normalized.json").read_text(encoding="utf-8"))
    forest = json.loads((run_dir / "05_forest.json").read_text(encoding="utf-8"))
    onto = json.loads((run_dir / "vocabulary_to_ontology.json").read_text(encoding="utf-8"))
    queries = json.loads((run_dir / "06_queries.json").read_text(encoding="utf-8"))

    payload = {
        "vocab": vocab,
        "rules": _compact_rules(rules),
        "forest": forest,
        "terms": _compact_terms(onto),
        "queries": _compact_queries(queries),
    }
    raw_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = (
        HTML_TEMPLATE
        .replace("__TITLE__", f"{forest.get('doc_id', '')} {forest.get('title', '')}".strip())
        .replace("__DATA_JSON__", raw_json)
    )
    target = out_path or (run_dir / "mis_demo.html")
    target.write_text(html, encoding="utf-8")
    return target


PORTAL_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>СППВР / Портфель клинических рекомендаций</title>
<style>
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; background: #f4f6f9; color: #1b2430; }
  header { background: #102a43; color: #fff; padding: 18px 28px; }
  header h1 { margin: 0; font-size: 20px; }
  header .sub { font-size: 13px; color: #bcccdc; margin-top: 4px; }
  main { max-width: 1120px; margin: 22px auto; padding: 0 20px; }
  .search-box {
    background: #fff; border: 1px solid #dce2ea; border-radius: 10px; padding: 16px;
    display: grid; grid-template-columns: 200px 1fr 180px; gap: 10px; margin-bottom: 18px;
  }
  @media (max-width: 720px) { .search-box { grid-template-columns: 1fr; } }
  input, select { padding: 9px 11px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 14px; }
  .stats { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 16px; }
  .pill { background: #fff; border: 1px solid #dce2ea; border-radius: 8px; padding: 8px 14px; font-size: 13px; }
  .pill b { color: #18589c; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 14px; }
  .card { background: #fff; border: 1px solid #dce2ea; border-radius: 10px; padding: 16px; box-shadow: 0 1px 3px rgba(0,0,0,.04); }
  .card h2 { margin: 0 0 6px; font-size: 17px; color: #102a43; }
  .meta { font-size: 12.5px; color: #5c6878; margin-bottom: 10px; }
  .mkb-list { display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 12px; }
  .mkb { font-family: ui-monospace, Consolas, monospace; font-size: 11.5px; padding: 2px 6px; border-radius: 4px; background: #ebf3fc; color: #18589c; }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; }
  a.btn { text-decoration: none; padding: 7px 13px; border-radius: 6px; font-size: 13px; font-weight: 600; border: 1px solid #18589c; color: #18589c; }
  a.btn.primary { background: #18589c; color: #fff; }
</style>
</head>
<body>
<header>
  <h1>Мульти-КР портал СППВР (маршрутизатор портфеля клинических рекомендаций)</h1>
  <div class="sub">Верхний триаж по МКБ-10, возрастной категории и клиническому запросу — активирует только релевантные КР из корпуса</div>
</header>
<main>
  <div class="stats" id="stats"></div>
  <div class="search-box">
    <input id="mkb" placeholder="Код МКБ-10 (напр. G43.0, C16.2)" oninput="render()">
    <input id="q" placeholder="Поиск по нозологии или идентификатору КР..." oninput="render()">
    <select id="age" onchange="render()">
      <option value="">Любой возраст</option>
      <option value="взрослые">Взрослые</option>
      <option value="дети">Дети</option>
    </select>
  </div>
  <div class="grid" id="grid"></div>
</main>
<script id="corpus-data" type="application/json">__CORPUS_JSON__</script>
<script>
const CORPUS = JSON.parse(document.getElementById("corpus-data").textContent);
document.getElementById("stats").innerHTML = `
  <div class="pill">КР в портфеле: <b>${CORPUS.total_guidelines}</b></div>
  <div class="pill">Решающих деревьев: <b>${CORPUS.total_trees}</b></div>
  <div class="pill">Клинических правил: <b>${CORPUS.total_rules}</b></div>
  <div class="pill">Запросов SPARQL 1.1: <b>${CORPUS.total_sparql_queries}</b></div>
  <div class="pill">Признаков в общем реестре: <b>${CORPUS.registry_variables}</b></div>
  <div class="pill">Аксиом выравнивания RDF: <b>${CORPUS.alignment_triples}</b></div>
`;
function mkbMatch(p, codes) {
  const u = p.trim().toUpperCase();
  if (!u) return true;
  return (codes || []).some(c => {
    const cu = c.toUpperCase();
    return cu === u || u.startsWith(cu + ".") || cu.startsWith(u + ".") || cu.startsWith(u);
  });
}
function render() {
  const mkb = document.getElementById("mkb").value.trim();
  const q = document.getElementById("q").value.trim().toLowerCase();
  const age = document.getElementById("age").value.toLowerCase();
  const items = CORPUS.guidelines.filter(g => {
    if (mkb && !mkbMatch(mkb, g.mkb_codes)) return false;
    if (age && g.age_group && !g.age_group.toLowerCase().includes(age)) return false;
    if (q && !(`${g.title} ${g.doc_id} ${(g.mkb_codes||[]).join(" ")}`).toLowerCase().includes(q)) return false;
    return true;
  });
  const grid = document.getElementById("grid");
  if (!items.length) {
    grid.innerHTML = `<div class="card">По заданным параметрам релевантные клинические рекомендации не найдены.</div>`;
    return;
  }
  grid.innerHTML = items.map(g => `
    <div class="card">
      <h2>${g.title}</h2>
      <div class="meta">ID: <code>${g.doc_id}</code> | Год: ${g.year || "—"} | Категория: ${g.age_group || "—"}<br>
      Деревьев: <b>${g.trees_total}</b> | Правил: <b>${g.rules_total}</b> | SPARQL 1.1: <b>${g.sparql_queries}</b> | SNOMED: <b>${g.snomed_bound}</b> | WHO ATC: <b>${g.atc_bound}</b></div>
      <div class="mkb-list">${(g.mkb_codes || []).map(c => `<span class="mkb">${c}</span>`).join("")}</div>
      <div class="actions">
        <a class="btn primary" href="../runs/${g.run_id}/mis_demo.html">Открыть карту МИС</a>
        <a class="btn" href="../runs/${g.run_id}/forest.html">Граф деревьев</a>
      </div>
    </div>
  `).join("");
}
render();
</script>
</body>
</html>
"""


def build_portal(corpus_index: Path, out_path: Path | None = None) -> Path:
    data = json.loads(corpus_index.read_text(encoding="utf-8"))
    raw = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = PORTAL_TEMPLATE.replace("__CORPUS_JSON__", raw)
    target = out_path or (corpus_index.parent / "mis_portal.html")
    target.write_text(html, encoding="utf-8")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description="Сборка автономного МИС-симулятора или мульти-КР портала")
    parser.add_argument("run_dir", type=Path, nargs="?", help="Каталог прогона (например, data/runs/KR295_4_deepseek_v4_1_flash)")
    parser.add_argument("--portal", type=Path, default=None, help="Путь к corpus_index.json для сборки мульти-КР портала")
    parser.add_argument("-o", "--output", type=Path, default=None, help="Путь к итоговому HTML-файлу")
    args = parser.parse_args()
    if args.portal:
        out = build_portal(args.portal, args.output)
        print(f"OK portal: {out} ({out.stat().st_size:,} bytes)")
        return
    if not args.run_dir:
        parser.error("Укажите run_dir или --portal")
    out = build(args.run_dir, args.output)
    print(f"OK: {out} ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
