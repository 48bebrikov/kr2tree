"""Трёхзначное выполнение RDF-деревьев (онтология cr:) на графе наблюдений."""
from itertools import combinations, product
import operator
from urllib.parse import quote

from rdflib import Graph, Literal, OWL, RDF, RDFS, URIRef
from rdflib.namespace import PROV

from .conditions import Observations
from .rdf_terms import ATTACK, CR, PATIENT, field, local
from .triple_model import decimal, graph, put, statement

OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le, "==": operator.eq}
CASE = "urn:cr:case:"


def all_truth(values):
    values = list(values)
    return False if False in values else None if None in values else True


def any_truth(values):
    values = list(values)
    return True if True in values else None if None in values else False


def triple(g, node):
    return tuple(g.value(node, p, any=False) for p in (RDF.subject, RDF.predicate, RDF.object))


def operands(g, node):
    return tuple(g.items(g.value(node, CR.operands)))


def kind(g, node):
    return next((t for t in g.objects(node, RDF.type) if str(t).startswith(str(CR))), None)


def as_dnf(g, expression, positive=True):
    """ДНФ как дизъюнкция списков литералов (RDF-узел, знак).

    AT_LEAST(k, x1, ...) разворачивается в дизъюнкцию сочетаний. Фильтр
    числового значения и квантор по записям служат атомами этой операции.
    """
    if expression in (CR.TrueCondition, CR.FalseCondition):
        return [()] if (expression == CR.TrueCondition) == positive else []
    tag = kind(g, expression)
    if tag in {CR.Criterion, CR.Not}:
        return as_dnf(g, g.value(expression, CR.operand), positive if tag == CR.Criterion else not positive)
    if tag == CR.AtLeast:
        items = operands(g, expression)
        k = int(g.value(expression, CR.minimum))
        if not positive:
            k = len(items) - k + 1
        return [sum(parts, ()) for choice in combinations(items, max(0, k))
                for parts in product(*(as_dnf(g, item, positive) for item in choice))]
    if tag in {CR.And, CR.Or}:
        parts = [as_dnf(g, x, positive) for x in operands(g, expression)]
        if (tag == CR.And) == positive:
            return [sum(row, ()) for row in product(*parts)]
        return [clause for part in parts for clause in part]
    return [((expression, positive),)]


def _collection_spec(name: str, terms: dict | None):
    if terms and (entry := terms.get("collection/" + name)):
        return (
            URIRef(entry["subject"]),
            URIRef(entry["predicate"]),
            URIRef(entry["variable"]),
            URIRef(entry["range"]),
        )
    return (
        PATIENT,
        local("collection", name),
        CR["var/" + quote(name, safe="")],
        CR.ObservationRecord,
    )


def observation_graph(values, vocab, scope=PATIENT, terms=None):
    """Адаптер прежнего JSON. Значения проверяются до построения триплетов."""
    data = graph()
    patient, attack = URIRef(CASE + "patient"), URIRef(CASE + "attack")
    put(data, patient, (RDF.type, CR.Patient))
    put(data, attack, (RDF.type, CR.AttackEpisode))
    env = {PATIENT: patient, ATTACK: attack, scope: patient if scope == PATIENT else attack}
    variables = {var.name: var for var in vocab.variables}

    def add(items, current, bindings):
        for name, value in items.items():
            if value is None:
                continue
            if isinstance(value, Observations):
                subj, pred, variable, typ = _collection_spec(name, terms)
                parent = bindings[current if subj == CR["var/current"] else subj]
                if value.complete:
                    put(data, parent, (CR.closedProperty, pred))
                for index, (identifier, fields) in enumerate(value.rows.items(), 1):
                    row = URIRef(str(parent) + "/" + name + "/" + quote(identifier, safe=""))
                    put(data, parent, (pred, row))
                    put(data, row, (RDF.type, typ), (CR.order, Literal(index)), (CR.recordId, Literal(identifier)))
                    add(fields, variable, {**bindings, variable: row})
                continue
            spec = field(variables[name], current, terms)
            subject = bindings[spec.subject]
            if spec.object is not None:
                if value:
                    put(data, subject, (spec.predicate, spec.object))
                else:
                    statement(data, subject, spec.predicate, spec.object, CR.Absent)
            elif spec.variable.type == "set":
                put(data, subject, (CR.closedProperty, spec.predicate))
                for code in value:
                    put(data, subject, (spec.predicate, spec.concept(code)))
            elif spec.variable.type == "enum":
                put(data, subject, (spec.predicate, spec.concept(value)))
            else:
                obj = decimal(value) if spec.variable.type == "number" else Literal(value)
                put(data, subject, (spec.predicate, obj))

    add(values, scope, env)
    return data, env


class Engine:
    def __init__(self, program: Graph, data: Graph, bindings):
        self.program, self.data, self.bindings = program, data, bindings
        self.absent = {triple(data, node) for node in data.subjects(RDF.type, CR.Absent)}
        if any(row in data for row in self.absent):
            raise ValueError("В профиле RDF одновременно заданы наличие и отсутствие факта")

    def matched(self, pattern, env):
        subject, predicate, obj = triple(self.program, pattern)
        entity = env.get(subject, subject)
        return entity, predicate, env.get(obj, obj)

    def records(self, expr, env):
        g = self.program
        pattern = g.value(expr, CR.pattern)
        subject, pred, _ = self.matched(pattern, env)
        rows = set(self.data.objects(subject, pred))
        consecutive = bool(g.value(expr, CR.consecutive))
        if consecutive:
            orders = {row: self.data.value(row, CR.order, any=False) for row in rows}
            if any(value is None for value in orders.values()) or len(set(orders.values())) != len(rows):
                raise ValueError("Для последовательных наблюдений нужны уникальные cr:order")
            rows = sorted(rows, key=lambda row: int(orders[row]))
        else:
            rows = sorted(rows, key=str)
        bound_variable = g.value(pattern, RDF.object)
        return ((subject, CR.closedProperty, pred) in self.data, [
            (row, self.truth(g.value(expr, CR.operand), {**env, bound_variable: row})) for row in rows
        ])

    def truth(self, expr, env=None):
        if env is None:
            env = self.bindings
        g, data = self.program, self.data
        if expr in (CR.TrueCondition, CR.FalseCondition, CR.Unresolved):
            return {CR.TrueCondition: True, CR.FalseCondition: False, CR.Unresolved: None}[expr]
        tag = kind(g, expr)
        if tag == CR.TriplePattern:
            row = self.matched(expr, env)
            subject, pred, _ = row
            values = set(data.objects(subject, pred))
            functional = (pred, RDF.type, OWL.FunctionalProperty) in g
            if functional and len(values) > 1:
                raise ValueError(f"Несколько значений функционального свойства {pred}")
            if row in data:
                return True
            if row in self.absent or (subject, CR.closedProperty, pred) in data or functional and values:
                return False
            return None
        if tag == CR.Filter:
            s, p, _ = self.matched(g.value(expr, CR.pattern), env)
            actual = data.value(s, p, any=False)
            if actual is None:
                return None
            limit = g.value(expr, CR.bound).toPython()
            number = actual.toPython()
            if not isinstance(number, (int, float, type(limit))) or isinstance(number, bool):
                raise ValueError(f"Для {p} нужен числовой RDF-литерал")
            return OPS[str(g.value(expr, CR.operator))](number, limit)
        if tag in (CR.Criterion, CR.Not):
            value = self.truth(g.value(expr, CR.operand), env)
            return not value if tag == CR.Not and value is not None else value
        if tag in (CR.And, CR.Or):
            reducer = all_truth if tag == CR.And else any_truth
            return reducer(self.truth(child, env) for child in operands(g, expr))
        if tag == CR.AtLeast:
            values = [self.truth(child, env) for child in operands(g, expr)]
            return threshold(values, int(g.value(expr, CR.minimum)), True, False)
        if tag == CR.ObservationCount:
            closed, rows = self.records(expr, env)
            return threshold([value for _, value in rows], int(g.value(expr, CR.minimum)),
                             closed, bool(g.value(expr, CR.consecutive)))
        raise ValueError(f"Неизвестное условие RDF {expr}")

    def branch(self, node):
        g = self.program
        found, previous, results = [], [], []
        for branch in sorted(g.objects(node, CR.hasBranch), key=lambda item: int(g.value(item, CR.branchIndex))):
            expr = g.value(branch, CR.when)
            if expr is None:
                value = any_truth(previous)
                value = not value if value is not None else None
            else:
                value = self.truth(expr)
                previous.append(value)
            results.append({"index": int(g.value(branch, CR.branchIndex)), "label": str(g.value(branch, RDFS.label)),
                            "result": "unknown" if value is None else str(value).lower()})
            if value is True:
                found.append(branch)
        if len(found) > 1:
            return "overlap", None, results
        if any(item["result"] == "unknown" for item in results):
            return "unknown", g.value(node, CR.unknownTarget), results
        if found:
            return "selected", g.value(found[0], CR.target), results
        return "no_match", None, results

    def walk(self, root, follow_refs=False):
        g = self.program
        trace, visited = [], set()
        while root not in visited:
            visited.add(root)
            if follow_refs and g.value(root, CR.resultRouter):
                return root, trace
            if g.value(root, CR.kind) == Literal("decision"):
                status, target, branches = self.branch(root)
                trace.append({"node": str(root), "question": str(g.value(root, RDFS.label)),
                              "status": status, "branches": branches, "target": str(target) if target else None})
                if not target:
                    return root, trace
                root = target
                continue
            target = g.value(root, CR.referencesScenario) if follow_refs else None
            if target is None:
                target = g.value(root, CR.next)
            if target is None:
                return root, trace
            root = target
        raise ValueError(f"Циклический переход {root}")

    def decisions(self, leaf):
        g = self.program
        nodes = list(g.objects(leaf, CR.emits))
        return self._safe_statements(nodes)

    def applicable_rules(self, leaf):
        g = self.program
        if g.value(leaf, CR.kind) == Literal("decision"):
            return []
        results = []
        for relation in (CR.appliesRule, CR.constraintRule):
            for rule in sorted(g.objects(leaf, relation), key=str):
                if self.truth(g.value(rule, CR.when)) is True:
                    decisions = self._safe_statements(g.objects(rule, CR.emits))
                    if decisions:
                        results.append({"rule": str(g.value(rule, CR.ruleId)), "decisions": decisions})
        return results

    def _safe_statements(self, nodes):
        g = self.program
        nodes = list(nodes)
        if not nodes:
            return []
        safety = {}
        for rule in g.subjects(RDF.type, CR.Rule):
            if any(g.objects(rule, CR.contraindicatedCondition)):
                _, _, drug = triple(g, g.value(rule, CR.emits))
                state = self.truth(g.value(rule, CR.excluded))
                safety[drug] = any_truth([safety.get(drug, False), state])
        values = []
        for statement_id in nodes:
            subject, predicate, obj = self.matched(statement_id, self.bindings)
            if predicate == CR.prescribedDrug and safety.get(obj, False) is not False:
                continue
            values.append([str(subject), str(predicate), str(obj)])
        return values


def threshold(values, k, closed, consecutive):
    def count(allowed):
        if not consecutive:
            return sum(value in allowed for value in values)
        length = longest = 0
        for value in values:
            length = length + 1 if value in allowed else 0
            longest = max(longest, length)
        return longest

    if count({True}) >= k:
        return True
    return False if closed and count({True, None}) < k else None


def run_rdf(program, data, scenario, rule=None, patient=None, attack=None):
    patient = URIRef(patient or CASE + "patient")
    attack = URIRef(attack or CASE + "attack")
    root = program.value(predicate=CR.scenarioId, object=Literal(scenario), any=False)
    if root is None:
        raise ValueError(f"Неизвестный RDF-сценарий {scenario}")
    engine = Engine(program, data, {PATIENT: patient, ATTACK: attack})
    if rule is None and program.value(root, CR.resultRouter):
        return diagnostic_run(engine, root)
    if rule:
        root = next((item for item in program.objects(root, CR.ruleTree)
                     if program.value(program.value(item, PROV.wasDerivedFrom), CR.ruleId) == Literal(rule)), None)
        if root is None:
            raise ValueError(f"Правило {rule} не связано со сценарием {scenario}")
    leaf, trace = engine.walk(root, follow_refs=rule is None)
    if rule is None and program.value(leaf, CR.resultRouter):
        result = diagnostic_run(engine, leaf)
        result["router_trace"] = trace
        return result
    return {"leaf_uri": str(leaf), "label": str(program.value(leaf, RDFS.label)), "trace": trace,
            "decisions": engine.decisions(leaf), "applicable_rules": engine.applicable_rules(leaf)}


def diagnostic_run(engine, root):
    g = engine.program
    results = {}

    def walk(check):
        leaf, trace = engine.walk(check)
        code = g.value(leaf, CR.diagnosisCode)
        if code is None:
            raise ValueError(f"В диагностическом листе {leaf} отсутствует классификационный код")
        code = str(code)
        status = str(g.value(leaf, CR.outcomeStatus))
        results[code] = {"code": code, "status": status, "leaf_uri": str(leaf),
                         "classification_uri": str(g.value(leaf, CR.classificationURI)),
                         "trace": trace, "decisions": engine.decisions(leaf)}
        if icd10 := g.value(leaf, CR.icd10Code):
            results[code]["icd10_code"] = str(icd10)
        for child in sorted(g.objects(leaf, CR.hasDiagnosticCheck), key=str):
            walk(child)

    for check in sorted(g.objects(root, CR.hasDiagnosticCheck), key=str):
        walk(check)
    codes = {code for code, result in results.items() if result["status"] == "met"}
    diagnoses = [result for code, result in results.items() if code in codes
                 and not (code in {"1.1", "1.2"} and "1.3" in codes)
                 and not (code.startswith("8.2") and any(other.startswith(code + ".") for other in codes))]

    states = {code: {"met": True, "not_met": False}.get(result["status"]) for code, result in results.items()}
    data = engine.data + Graph()
    for name, value in {
        "dx_found_migraine": any_truth(states.get(code) for code in ("1.1", "1.2", "1.3")),
        "dx_found_chronic": states.get("1.3"), "dx_found_moh": states.get("8.2"),
    }.items():
        if value is not None:
            put(data, engine.bindings[PATIENT], (local("property", name), Literal(value)))
    router = Engine(g, data, engine.bindings)
    leaf, trace = router.walk(g.value(root, CR.resultRouter))
    target = g.value(leaf, CR.referencesScenario)
    route = {
        "status": "selected" if target else "insufficient_data" if any(step["status"] == "unknown" for step in trace) else "review",
        "scenario_id": str(g.value(target, CR.scenarioId)) if target else None,
        "label": str(g.value(target, CR.scenarioTitle) if target else g.value(leaf, RDFS.label)),
        "leaf_uri": str(leaf), "target_uri": str(target) if target else None, "steps": trace,
    }
    return {"entry_uri": str(root), "checks": list(results.values()), "diagnoses": diagnoses, "route": route}
