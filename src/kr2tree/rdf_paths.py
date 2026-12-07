"""Этап 6: ограничения над позициями RDF-триплетов вдоль пути."""
from collections import defaultdict

from rdflib import Literal, OWL, RDF

from .conditions import ConditionPath
from .models import CriterionCount, Expr, Junction, Negation, Variable, VarValue, Vocabulary
from .rdf_engine import kind, operands, triple
from .rdf_terms import CR


class Paths:
    def __init__(self, g):
        self.g = g
        self.variables = {}
        self.enums = defaultdict(set)
        for atom in g.subjects(RDF.type, CR.TriplePattern):
            subject, pred, obj = triple(g, atom)
            if (pred, RDF.type, OWL.FunctionalProperty) in g and not isinstance(obj, Literal):
                if (obj, RDF.type, CR.TemplateVariable) not in g:
                    self.enums[(subject, pred)].add(str(obj))

    def atom(self, key, op, value=None, typ="bool"):
        key = str(key)
        if key not in self.variables:
            self.variables[key] = Variable(name=key, label=key, type=typ)
        return Expr(var=key, op=op, value=value)

    def lower(self, expr):
        g = self.g
        if expr in (CR.TrueCondition, CR.FalseCondition):
            return self.atom("constant", "is_true" if expr == CR.TrueCondition else "is_false")
        if expr == CR.Unresolved:
            return self.atom("unresolved", "is_true")
        tag = kind(g, expr)
        if tag == CR.TriplePattern:
            s, p, o = triple(g, expr)
            if (s, p) in self.enums:
                key = str((s, p))
                if key not in self.variables:
                    self.variables[key] = Variable(name=key, label=key, type="enum", values=[
                        VarValue(code=v, label=v) for v in sorted(self.enums[s, p] | {"other"})
                    ])
                return Expr(var=key, op="==", value=str(o))
            if isinstance(o, Literal) and type(o.toPython()) is bool:
                return self.atom((s, p), "is_true" if o.toPython() else "is_false")
            return self.atom((s, p, o), "is_true")
        if tag == CR.Filter:
            s, p, _ = triple(g, g.value(expr, CR.pattern))
            return self.atom((s, p), str(g.value(expr, CR.operator)), g.value(expr, CR.bound).toPython(), "number")
        if tag == CR.ObservationCount:
            pattern = triple(g, g.value(expr, CR.pattern))
            operand = self.lower(g.value(expr, CR.operand))
            key = ("count", pattern, operand.model_dump_json(), str(g.value(expr, CR.consecutive)))
            return self.atom(key, ">=", int(g.value(expr, CR.minimum)), "number")
        if tag in (CR.Not, CR.Criterion):
            item = self.lower(g.value(expr, CR.operand))
            return Negation(kind="not", operand=item) if tag == CR.Not else item
        if tag == CR.AtLeast:
            items = list(operands(g, expr))
            k = int(g.value(expr, CR.minimum))
            if k == 0 or k > len(items):
                return self.lower(CR.TrueCondition if k == 0 else CR.FalseCondition)
            return CriterionCount(kind="count", min_count=k, criteria=[self.lower(item) for item in items])
        if tag in (CR.And, CR.Or):
            return Junction(kind="and" if tag == CR.And else "or", operands=[self.lower(item) for item in operands(g, expr)])
        raise ValueError(f"Неизвестное условие RDF {expr}")

    def feasible(self, terms):
        lowered = tuple((self.lower(expr), sign) for expr, sign in terms)
        state = ConditionPath(Vocabulary(variables=list(self.variables.values())), lowered)
        return state.require(self.atom("constant", "is_true")).feasible() if "constant" in self.variables else state.feasible()


def check_paths(g):
    validator = Paths(g)
    issues = []

    def walk(node, terms):
        previous = []
        for branch in sorted(g.objects(node, CR.hasBranch), key=lambda b: int(g.value(b, CR.branchIndex))):
            expr = g.value(branch, CR.when)
            guard = [(expr, True)] if expr is not None else [(item, False) for item in previous]
            path = terms + guard
            if expr is not None:
                for other in previous:
                    if validator.feasible(path + [(other, True)]):
                        issues.append({"node": str(branch), "issue": "overlap"})
                        break
                previous.append(expr)
            if validator.feasible(path):
                walk(g.value(branch, CR.target), path)
            else:
                issues.append({"node": str(branch), "issue": "unreachable"})
        for rule in g.objects(node, CR.appliesRule):
            guard = g.value(rule, CR.when)
            if guard:
                if not validator.feasible(terms + [(guard, True)]):
                    issue = "rule_unreachable"
                elif validator.feasible(terms + [(guard, False)]):
                    issue = "rule_not_entailed"
                else:
                    continue
                issues.append({"node": str(node), "rule": str(g.value(rule, CR.ruleId)), "issue": issue})
        for nxt in g.objects(node, CR.next):
            walk(nxt, terms)

    for root in sorted(set(g.subjects(CR.scenarioId)) | set(g.objects(None, CR.ruleTree)), key=str):
        walk(root, [])
    return issues
