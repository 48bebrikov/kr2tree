"""Трансляция RDF-деревьев онтологии cr: в стандартные SPARQL 1.1 запросы и их выполнение."""
from __future__ import annotations

from dataclasses import dataclass
import itertools
import re

from rdflib import Graph, Literal, RDF, RDFS, URIRef

from .rdf_engine import kind, operands, triple
from .rdf_terms import ATC, ATTACK, CR, NMU, PATIENT, QUDT, SCT

PREFIXES = "\n".join([
    f"PREFIX cr: <{CR}>",
    f"PREFIX sct: <{SCT}>",
    f"PREFIX qudt: <{QUDT}>",
    f"PREFIX atc: <{ATC}>",
    f"PREFIX nmu: <{NMU}>",
    "PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>",
    "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>",
    "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>",
])


def _var_name(uri: URIRef) -> str:
    tail = str(uri).rsplit("/", 1)[-1].rsplit("#", 1)[-1]
    clean = re.sub(r"[^A-Za-z0-9_]", "_", tail) or "x"
    return "?" + clean


def _term_sparql(term, env: dict[URIRef, str]) -> str:
    if isinstance(term, URIRef):
        if term in env:
            return env[term]
        if (term, RDF.type, CR.TemplateVariable) in _EMPTY:
            return _var_name(term)
        return f"<{term}>"
    if isinstance(term, Literal):
        return term.n3()
    return f"<{term}>"


_EMPTY = Graph()


class SparqlCompiler:
    """Компилирует условия cr: (TriplePattern, And, Or, Not, AtLeast, Filter, ObservationCount) в SPARQL 1.1."""

    def __init__(self, program: Graph):
        self.g = program
        self._counter = itertools.count(1)
        self._template_vars = set(program.subjects(RDF.type, CR.TemplateVariable)) | {PATIENT, ATTACK}

    def _fresh(self, prefix: str = "v") -> str:
        return f"?{prefix}{next(self._counter)}"

    def _fmt(self, term, env: dict[URIRef, str]) -> str:
        if isinstance(term, URIRef):
            if term in env:
                return env[term]
            if term in self._template_vars:
                return _var_name(term)
            return f"<{term}>"
        if isinstance(term, Literal):
            return term.n3()
        return f"<{term}>"

    def expr_pattern(self, expr, env: dict[URIRef, str]) -> str:
        g = self.g
        if expr == CR.TrueCondition:
            return "# TRUE"
        if expr == CR.FalseCondition:
            return "FILTER (false)"
        if expr == CR.Unresolved:
            return "FILTER (false) # Unresolved"

        tag = kind(g, expr)
        if tag == CR.TriplePattern:
            s, p, o = triple(g, expr)
            s_fmt, p_fmt, o_fmt = self._fmt(s, env), self._fmt(p, env), self._fmt(o, env)
            # Кросс-КР совместимость: для находок SNOMED CT сопоставляем и локальный предикат, и канонический cr:hasFinding.
            if (
                isinstance(p, URIRef)
                and isinstance(o, URIRef)
                and str(o).startswith(str(SCT))
                and p != CR.hasFinding
                and (p, RDFS.subPropertyOf, CR.hasFinding) in g
            ):
                return f"{s_fmt} ({p_fmt}|cr:hasFinding) {o_fmt} ."
            return f"{s_fmt} {p_fmt} {o_fmt} ."
        if tag == CR.Filter:
            s, p, _ = triple(g, g.value(expr, CR.pattern))
            op = str(g.value(expr, CR.operator))
            bound = g.value(expr, CR.bound)
            v = self._fresh("num")
            sparql_op = "=" if op == "==" else op
            return f"{self._fmt(s, env)} {self._fmt(p, env)} {v} . FILTER ({v} {sparql_op} {bound.n3()})"
        if tag == CR.Criterion:
            return self.expr_pattern(g.value(expr, CR.operand), env)
        if tag == CR.Not:
            inner = self.expr_pattern(g.value(expr, CR.operand), env)
            return f"FILTER NOT EXISTS {{ {inner} }}"
        if tag == CR.And:
            # Объединяем числовые фильтры одного (субъект, предикат) на общей переменной (?num >= 4.0 && ?num <= 72.0).
            children = operands(g, expr)
            grouped_filters: dict[tuple[str, str], list[tuple[str, str]]] = {}
            parts: list[str] = []
            for c in children:
                if kind(g, c) == CR.Filter:
                    fs, fp, _ = triple(g, g.value(c, CR.pattern))
                    fop = str(g.value(c, CR.operator))
                    fbound = g.value(c, CR.bound)
                    sparql_op = "=" if fop == "==" else fop
                    grouped_filters.setdefault((self._fmt(fs, env), self._fmt(fp, env)), []).append((sparql_op, fbound.n3()))
                else:
                    pat = self.expr_pattern(c, env)
                    if pat and pat != "# TRUE":
                        parts.append(pat)
            for (s_fmt, p_fmt), conds in grouped_filters.items():
                v = self._fresh("num")
                expr_str = " && ".join(f"{v} {op} {b}" for op, b in conds)
                parts.append(f"{s_fmt} {p_fmt} {v} . FILTER ({expr_str})")
            return "\n  ".join(parts)
        if tag == CR.Or:
            parts = [self.expr_pattern(c, env) for c in operands(g, expr)]
            return " UNION ".join(f"{{ {p} }}" for p in parts)
        if tag == CR.AtLeast:
            k = int(g.value(expr, CR.minimum))
            terms = [f"IF(EXISTS {{ {self.expr_pattern(c, env)} }}, 1, 0)" for c in operands(g, expr)]
            return f"FILTER (({' + '.join(terms)}) >= {k})"
        if tag == CR.ObservationCount:
            pattern = g.value(expr, CR.pattern)
            s, p, bound_var = triple(g, pattern)
            row_var = self._fresh("obs")
            sub_env = {**env, bound_var: row_var}
            parent_ref = self._fmt(s, env)
            where_expr = g.value(expr, CR.operand)
            inner = self.expr_pattern(where_expr, sub_env) if where_expr and where_expr != CR.TrueCondition else ""
            k = int(g.value(expr, CR.minimum))
            if parent_ref.startswith("?"):
                return (
                    f"{{ SELECT {parent_ref} WHERE {{ {parent_ref} {self._fmt(p, env)} {row_var} . {inner} }} "
                    f"GROUP BY {parent_ref} HAVING (COUNT(DISTINCT {row_var}) >= {k}) }}"
                )
            cnt = self._fresh("cnt")
            return (
                f"{{ SELECT (COUNT(DISTINCT {row_var}) AS {cnt}) WHERE {{ {parent_ref} {self._fmt(p, env)} {row_var} . {inner} }} }} "
                f"FILTER ({cnt} >= {k})"
            )
        raise ValueError(f"Неизвестный узел условия RDF: {expr}")

    def path_where(self, guards: list[tuple[URIRef, bool]], env: dict[URIRef, str]) -> str:
        lines = []
        for expr, positive in guards:
            pat = self.expr_pattern(expr, env)
            if not pat or pat == "# TRUE":
                if not positive:
                    lines.append("FILTER (false)")
                continue
            lines.append(pat if positive else f"FILTER NOT EXISTS {{ {pat} }}")
        return "\n  ".join(lines)

    def leaf_ask_query(self, guards: list[tuple[URIRef, bool]], patient_uri: str | None = None, attack_uri: str | None = None) -> str:
        env: dict[URIRef, str] = {}
        bind_lines = []
        if patient_uri:
            env[PATIENT] = f"<{patient_uri}>"
        else:
            env[PATIENT] = "?patient"
            bind_lines.append("?patient a cr:Patient .")
        if attack_uri:
            env[ATTACK] = f"<{attack_uri}>"
        else:
            env[ATTACK] = "?attack"
        body = self.path_where(guards, env)
        if "?attack" in body and not attack_uri:
            bind_lines.append("OPTIONAL { ?patient cr:hasAttack ?attack . } ?attack a cr:AttackEpisode .")
        clauses = "\n  ".join([*bind_lines, body]).strip()
        return f"{PREFIXES}\nASK WHERE {{\n  {clauses}\n}}"

    def leaf_select_query(self, leaf_uri: URIRef, label: str, guards: list[tuple[URIRef, bool]],
                          patient_uri: str | None = None, attack_uri: str | None = None) -> str:
        env: dict[URIRef, str] = {}
        bind_lines = []
        if patient_uri:
            env[PATIENT] = f"<{patient_uri}>"
            bind_lines.append(f"BIND(<{patient_uri}> AS ?patient)")
        else:
            env[PATIENT] = "?patient"
            bind_lines.append("?patient a cr:Patient .")
        if attack_uri:
            env[ATTACK] = f"<{attack_uri}>"
        else:
            env[ATTACK] = "?attack"
        body = self.path_where(guards, env)
        if "?attack" in body and not attack_uri:
            bind_lines.append("?attack a cr:AttackEpisode .")
        escaped_lbl = Literal(label).n3()
        bind_lines.append(f"BIND(<{leaf_uri}> AS ?leaf)")
        bind_lines.append(f"BIND({escaped_lbl} AS ?leafLabel)")
        clauses = "\n  ".join([*bind_lines, body]).strip()
        return f"{PREFIXES}\nSELECT ?patient ?leaf ?leafLabel WHERE {{\n  {clauses}\n}}"


@dataclass(frozen=True)
class LeafQuery:
    scenario_id: str
    leaf_uri: str
    label: str
    kind: str
    rule_ids: list[str]
    diagnosis_code: str | None
    decisions: list[list[str]]
    ask_sparql: str
    select_sparql: str


def export_sparql_queries(program: Graph, scenario: str | None = None,
                          patient_uri: str | None = None, attack_uri: str | None = None) -> list[LeafQuery]:
    """Собирает стандартные SPARQL 1.1 запросы для всех листьев/решений графа (или выбранного сценария)."""
    compiler = SparqlCompiler(program)
    results: list[LeafQuery] = []

    def rule_ids_of(node):
        ids = []
        for rel in (CR.appliesRule, CR.constraintRule):
            for rule in sorted(program.objects(node, rel), key=str):
                if rid := program.value(rule, CR.ruleId):
                    ids.append(str(rid))
        return ids

    def decisions_of(node):
        out = []
        for stmt in program.objects(node, CR.emits):
            s, p, o = triple(program, stmt)
            out.append([str(s), str(p), str(o)])
        return out

    def walk(sc_id: str, node: URIRef, guards: list[tuple[URIRef, bool]], seen: set[URIRef]):
        if node in seen:
            return
        seen = seen | {node}
        node_kind = str(program.value(node, CR.kind) or "")
        if node_kind == "decision":
            prev: list[URIRef] = []
            for branch in sorted(program.objects(node, CR.hasBranch), key=lambda b: int(program.value(b, CR.branchIndex))):
                expr = program.value(branch, CR.when)
                step = [(expr, True)] if expr is not None else [(item, False) for item in prev]
                if expr is not None:
                    prev.append(expr)
                target = program.value(branch, CR.target)
                if target is not None:
                    walk(sc_id, target, guards + step, seen)
            return
        if node_kind == "leaf":
            label = str(program.value(node, RDFS.label) or "")
            dx_code = program.value(node, CR.diagnosisCode)
            status = str(program.value(node, CR.outcomeStatus) or "")
            if dx_code is not None and status != "met":
                return
            rids = rule_ids_of(node)
            decs = decisions_of(node)
            if rids or decs or dx_code is not None:
                results.append(LeafQuery(
                    scenario_id=sc_id,
                    leaf_uri=str(node),
                    label=label,
                    kind=node_kind,
                    rule_ids=rids,
                    diagnosis_code=str(dx_code) if dx_code else None,
                    decisions=decs,
                    ask_sparql=compiler.leaf_ask_query(guards, patient_uri, attack_uri),
                    select_sparql=compiler.leaf_select_query(node, label, guards, patient_uri, attack_uri),
                ))
            for child in sorted(program.objects(node, CR.hasDiagnosticCheck), key=str):
                walk(sc_id, child, [], seen)
            return
        if node_kind == "action":
            label = str(program.value(node, RDFS.label) or "")
            rids = rule_ids_of(node)
            if rids:
                results.append(LeafQuery(
                    scenario_id=sc_id,
                    leaf_uri=str(node),
                    label=label,
                    kind=node_kind,
                    rule_ids=rids,
                    diagnosis_code=None,
                    decisions=decisions_of(node),
                    ask_sparql=compiler.leaf_ask_query(guards, patient_uri, attack_uri),
                    select_sparql=compiler.leaf_select_query(node, label, guards, patient_uri, attack_uri),
                ))
            for nxt in program.objects(node, CR.next):
                walk(sc_id, nxt, guards, seen)
            for check in sorted(program.objects(node, CR.hasDiagnosticCheck), key=str):
                walk(sc_id, check, [], seen)

    for root in sorted(program.subjects(CR.scenarioId), key=str):
        sc_id = str(program.value(root, CR.scenarioId))
        if sc_id == "__router__" or (scenario and sc_id != scenario):
            continue
        walk(sc_id, root, [], set())
    return results


def evaluate_sparql(program: Graph, patient_data: Graph, scenario: str | None = None,
                    patient_uri: str | None = None, attack_uri: str | None = None) -> list[dict]:
    """Выполняет сгенерированные SPARQL 1.1 запросы на RDF-графе пациента и возвращает сработавшие узлы."""
    queries = export_sparql_queries(program, scenario=scenario, patient_uri=patient_uri, attack_uri=attack_uri)
    matched: list[dict] = []
    for q in queries:
        rows = list(patient_data.query(q.select_sparql))
        if rows:
            matched.append({
                "scenario_id": q.scenario_id,
                "leaf_uri": q.leaf_uri,
                "label": q.label,
                "kind": q.kind,
                "rule_ids": q.rule_ids,
                "diagnosis_code": q.diagnosis_code,
                "decisions": q.decisions,
                "patients": sorted({str(row[0]) for row in rows}),
                "sparql": q.select_sparql,
            })
    return matched


def rules_by_evidence_sparql(rule_ids: list[str] | None = None) -> str:
    """Стандартный SPARQL 1.1 запрос для ранжирования правил по силе доказательности (УУР A->C, УДД 1->5)."""
    vals = ""
    if rule_ids:
        quoted = " ".join(Literal(rid).n3() for rid in rule_ids)
        vals = f"  VALUES ?ruleId {{ {quoted} }}\n"
    return (
        f"{PREFIXES}\n"
        "SELECT ?ruleId ?uur ?udd ?dose ?quote WHERE {\n"
        f"{vals}"
        "  ?rule a cr:Rule ;\n"
        "        cr:ruleId ?ruleId .\n"
        "  OPTIONAL { ?rule cr:uur ?uur . }\n"
        "  OPTIONAL { ?rule cr:udd ?udd . }\n"
        "  OPTIONAL { ?rule cr:dose ?dose . }\n"
        "  OPTIONAL { ?rule cr:quote ?quote . }\n"
        "}\n"
        "ORDER BY COALESCE(?uur, \"Z\") COALESCE(?udd, 9) ?ruleId"
    )
