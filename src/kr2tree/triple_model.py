"""Компиляция правил и узлов в RDF (онтология cr:). Переменные шаблонов — именованные URI."""
from collections import defaultdict
from decimal import Decimal
import re
from urllib.parse import quote

from rdflib import BNode, Graph, Literal, OWL, RDF, RDFS, URIRef, XSD
from rdflib.collection import Collection
from rdflib.namespace import DCTERMS, PROV, SKOS

from .conditions import branch_formula, count_bounds, iter_node_paths
from .extract import norm_for_match
from .logic import _as_list, validate_expr
from .models import CriterionCount, Expr, Junction, Negation, ObservationCount, SourcedCriterion
from .rdf_terms import (
    ATC, ATTACK, BASE, CR, ICD10_NS, NMU, PATIENT, QUDT, SCT, VALUE, field, local, row_subject,
)

NMU_PATTERN = re.compile(r"\b[AB]\d{2}\.\d{2,3}\.\d{3}(?:\.\d{3})?\b")


def scenario_node_uri(doc_id, scenario_id, path="root", group="scenarios"):
    return f"{BASE}document/{quote(doc_id, safe='')}/{group}/{quote(scenario_id, safe='')}/{path}"


def graph():
    result = Graph()
    result.bind("cr", CR)
    result.bind("sct", SCT)
    result.bind("skos", SKOS)
    result.bind("prov", PROV)
    result.bind("qudt", QUDT)
    result.bind("atc", ATC)
    result.bind("nmu", NMU)
    return result


def decimal(value):
    lexical = format(Decimal(str(value)), "f")
    return Literal(lexical if "." in lexical else lexical + ".0", datatype=XSD.decimal)


def put(g, subject, *pairs):
    for predicate, value in pairs:
        g.add((subject, predicate, value))
    return subject


def rdf_list(g, values):
    return Collection(g, BNode(), values).uri if values else RDF.nil


def statement(g, subject, predicate, obj, kind=CR.TriplePattern):
    return put(g, BNode(), (RDF.type, RDF.Statement), (RDF.type, kind),
               (RDF.subject, subject), (RDF.predicate, predicate), (RDF.object, obj))


def schema(g, collections=None):
    for cls in ("Patient", "AttackEpisode", "HeadacheDay", "DiaryMonth", "MedicationUse", "AuraObservation",
                "ObservationRecord", "Node", "Branch", "Rule", "TriplePattern", "DecisionStatement",
                "And", "Or", "Not", "AtLeast", "Filter", "ObservationCount", "Criterion"):
        put(g, CR[cls], (RDF.type, OWL.Class))
    for predicate in (CR.hasSymptom, CR.hasFinding, CR.hasCondition, CR.hasDiagnosis, CR.prescribedDrug,
                      CR.avoidDrug, CR.contraindicatedDrug, CR.contraindicatedCondition,
                      CR.recommendsAction, CR.avoidAction, CR.attackSeverity, CR.painIntensity,
                      CR.priorTreatmentResult):
        put(g, predicate, (RDF.type, OWL.ObjectProperty))
    for predicate in (CR.hasDiagnosis, CR.prescribedDrug, CR.avoidDrug, CR.contraindicatedDrug, CR.hasCondition):
        put(g, predicate, (RDFS.domain, CR.Patient))
    put(g, CR.contraindicatedCondition, (RDFS.domain, CR.Rule))
    for col in (collections or {}).values():
        put(g, col["predicate"], (RDF.type, OWL.ObjectProperty), (RDFS.range, col["range"]))
        put(g, col["variable"], (RDF.type, CR.TemplateVariable))
    for var in (PATIENT, ATTACK, VALUE):
        put(g, var, (RDF.type, CR.TemplateVariable))


class Compiler:
    def __init__(self, vocab, doc_id, vocabulary_report=None, terms=None, source_uri=None):
        self.g = graph()
        self.vocab = {item.name: item for item in vocab.variables}
        self.vocab_collections = {item.name: item for item in getattr(vocab, "collections", [])}
        self.terms = terms or {}
        self.doc = URIRef(BASE + "document/" + quote(doc_id, safe=""))
        self.source = URIRef(source_uri) if source_uri else self.doc
        self.unmapped = {norm_for_match(item["text"]) for key in ("unmapped", "invalid_exprs")
                         for item in (vocabulary_report or {}).get(key, [])}
        self._collections = self._resolve_collections()
        schema(self.g, self._collections)

    def _resolve_collections(self):
        resolved = {}
        for key, entry in self.terms.items():
            if key.startswith("collection/"):
                name = key.split("/", 1)[1]
                resolved[name] = {
                    "subject": URIRef(entry["subject"]),
                    "predicate": URIRef(entry["predicate"]),
                    "variable": URIRef(entry["variable"]),
                    "range": URIRef(entry["range"]),
                }
        for name in self.vocab_collections:
            if name not in resolved:
                resolved[name] = {
                    "subject": PATIENT,
                    "predicate": local("collection", name),
                    "variable": CR["var/" + quote(name, safe="")],
                    "range": CR.ObservationRecord,
                }
        return resolved

    def _collection(self, name: str):
        if name not in self._collections:
            self._collections[name] = {
                "subject": PATIENT,
                "predicate": local("collection", name),
                "variable": CR["var/" + quote(name, safe="")],
                "range": CR.ObservationRecord,
            }
            put(self.g, self._collections[name]["predicate"], (RDF.type, OWL.ObjectProperty), (RDFS.range, CR.ObservationRecord))
            put(self.g, self._collections[name]["variable"], (RDF.type, CR.TemplateVariable))
        return self._collections[name]

    def _emit_matches(self, concept: URIRef, entry: dict | None):
        if not entry:
            return
        for ext in entry.get("matches", []):
            match_uri = URIRef(ext["uri"])
            if match_uri == concept:
                continue
            rel = SKOS.exactMatch if ext.get("relation", "exact") == "exact" else SKOS.closeMatch
            put(self.g, concept, (rel, match_uri))

    def group(self, kind, operands):
        if not operands:
            return CR.TrueCondition if kind == CR.And else CR.FalseCondition
        if len(operands) == 1:
            return operands[0]
        return put(self.g, BNode(), (RDF.type, kind), (CR.operands, rdf_list(self.g, operands)))

    def negate(self, operand):
        return put(self.g, BNode(), (RDF.type, CR.Not), (CR.operand, operand))

    def field(self, var, scope):
        spec = field(var, scope, self.terms)
        g = self.g
        put(g, spec.predicate, (RDF.type, RDF.Property))
        is_local_prop = str(spec.predicate).startswith(str(CR) + "property/")
        if spec.object is None and var.type in {"bool", "number", "enum"}:
            put(g, spec.predicate, (RDF.type, OWL.FunctionalProperty))
        if spec.unit:
            put(g, spec.predicate, (CR.unit, spec.unit))
            unit = self.terms.get("unit/" + (var.unit or ""), {})
            if "numerator" in unit:
                put(g, spec.unit, (CR.numeratorUnit, URIRef(unit["numerator"])),
                    (CR.referencePeriod, URIRef(unit["period"])))
        feature = self.terms.get("feature/" + var.name) or self.terms.get("property/" + var.name) or {}
        if var.type != "bool" and feature.get("selected"):
            put(g, spec.predicate, (DCTERMS.subject, URIRef(feature["uri"])))
        if var.type == "bool" and spec.object is not None:
            self._emit_matches(spec.object, feature)
            if is_local_prop and str(spec.object).startswith(str(SCT)):
                put(g, spec.predicate, (RDFS.subPropertyOf, CR.hasFinding))
        return spec

    def condition(self, expr, scope=PATIENT):
        g = self.g
        if isinstance(expr, Expr):
            if validate_expr(expr, VocabularyView(self.vocab)):
                return CR.Unresolved
            var = self.vocab[expr.var]
            spec = self.field(var, scope)
            if var.type == "bool":
                term = statement(g, spec.subject, spec.predicate,
                                 spec.object if spec.object is not None else Literal(True))
                return self.negate(term) if expr.op == "is_false" else term
            if var.type == "number":
                pattern = statement(g, spec.subject, spec.predicate, VALUE)
                return put(g, BNode(), (RDF.type, CR.Filter), (CR.pattern, pattern),
                           (CR.operator, Literal(expr.op)), (CR.bound, decimal(expr.value)))
            terms = []
            for code in _as_list(expr.value):
                concept = spec.concept(code)
                entry = self.terms.get(f"value/{var.name}/{code}")
                if concept.startswith(str(CR)) and concept != CR.analgesicsAndNsaidsIneffective:
                    label = next(item.label for item in var.values if item.code == code)
                    put(g, concept, (RDFS.label, Literal(label, lang="ru")))
                self._emit_matches(concept, entry)
                if var.type == "set" and str(concept).startswith(str(SCT)) and str(spec.predicate).startswith(str(CR) + "property/"):
                    put(g, spec.predicate, (RDFS.subPropertyOf, CR.hasFinding))
                terms.append(statement(g, spec.subject, spec.predicate, concept))
            result = self.group(CR.Or, terms)
            return self.negate(result) if expr.op in {"!=", "not_in", "not_contains"} else result
        if isinstance(expr, Junction):
            return self.group(CR.And if expr.kind == "and" else CR.Or, [self.condition(x, scope) for x in expr.operands])
        if isinstance(expr, Negation):
            return self.negate(self.condition(expr.operand, scope))
        if isinstance(expr, SourcedCriterion):
            criterion = put(g, BNode(), (RDF.type, CR.Criterion), (CR.criterionCode, Literal(expr.code)),
                            (RDFS.label, Literal(expr.label)), (CR.sourcePage, Literal(expr.page)),
                            (PROV.wasDerivedFrom, URIRef(expr.source_uri)), (CR.operand, self.condition(expr.operand, scope)))
            if expr.source_quote:
                put(g, criterion, (CR.quote, Literal(expr.source_quote)))
            return criterion
        if isinstance(expr, ObservationCount):
            col = self._collection(expr.collection)
            subj = scope if col["subject"] == CR["var/current"] else col["subject"]
            p = statement(g, subj, col["predicate"], col["variable"])
            return put(g, BNode(), (RDF.type, CR.ObservationCount), (CR.pattern, p),
                       (CR.operand, self.condition(expr.where, col["variable"]) if expr.where is not None else CR.TrueCondition),
                       (CR.minimum, Literal(expr.min_count)), (CR.consecutive, Literal(expr.consecutive)))
        if isinstance(expr, CriterionCount):
            lo, hi = count_bounds(expr)
            operands = [self.condition(x, scope) for x in expr.criteria]

            def threshold(n):
                return put(g, BNode(), (RDF.type, CR.AtLeast), (CR.minimum, Literal(n)),
                           (CR.operands, rdf_list(g, operands)))

            result = threshold(lo)
            return self.group(CR.And, [result, self.negate(threshold(hi + 1))]) if hi < len(expr.criteria) else result
        raise TypeError(type(expr))

    def rule(self, rule):
        g = self.g
        root = self.doc + "/rules/" + quote(rule.id, safe="")
        put(g, root, (RDF.type, CR.Rule), (CR.ruleId, Literal(rule.id)), (CR.quote, Literal(rule.quote)),
            (CR.section, Literal(rule.section_id)), (PROV.wasDerivedFrom, self.source))
        if rule.thesis_id:
            put(g, root, (CR.thesisId, Literal(rule.thesis_id)))
        if rule.uur:
            put(g, root, (CR.uur, Literal(rule.uur)))
        if rule.udd and str(rule.udd).isdigit():
            put(g, root, (CR.udd, Literal(int(rule.udd))))
        if rule.page:
            put(g, root, (CR.sourcePage, Literal(rule.page)))
        if rule.duplicate_of:
            put(g, root, (CR.duplicateOf, self.doc + "/rules/" + quote(rule.duplicate_of, safe="")))
        scope = ATTACK if rule.scenario_id == "acute_attack" else PATIENT
        required = [self.condition(x, scope) for x in rule.requirements]
        exceptions = [self.condition(x, scope) for x in rule.exception_exprs]
        if rule.condition_formula is None and rule.conditions and (not required or any(norm_for_match(a.text) in self.unmapped for a in rule.conditions)):
            required.append(CR.Unresolved)
        if rule.exceptions and (not exceptions or any(norm_for_match(a.text) in self.unmapped for a in rule.exceptions)):
            exceptions.append(CR.Unresolved)
        eligible = self.group(CR.And, required)
        blocked = self.group(CR.Or, exceptions)
        put(g, root, (CR.eligible, eligible), (CR.excluded, blocked),
            (CR.when, self.group(CR.And, [eligible, self.negate(blocked)])))
        for expr, node in zip(rule.exception_exprs, exceptions):
            put(g, node, (PROV.wasDerivedFrom, root))
            if expr.var in self.vocab and not validate_expr(expr, VocabularyView(self.vocab)):
                var = self.vocab[expr.var]
                spec = self.field(var, scope)
                if var.type == "bool" and spec.object is not None:
                    put(g, root, (CR.contraindicatedCondition, spec.object))
                elif var.type in {"enum", "set"}:
                    for code in _as_list(expr.value):
                        put(g, root, (CR.contraindicatedCondition, spec.concept(code)))
        if rule.exceptions:
            evidence = URIRef(str(root) + "/exception-evidence")
            put(g, evidence, (PROV.wasDerivedFrom, self.source), (CR.section, Literal(rule.section_id)))
            if rule.page:
                put(g, evidence, (CR.sourcePage, Literal(rule.page)))
            for exc in rule.exceptions:
                quote_text = exc.quote or exc.text
                put(g, root, (CR.exceptionQuote, Literal(quote_text)))
                put(g, evidence, (CR.quote, Literal(quote_text)))
            put(g, root, (CR.exceptionSource, evidence), (PROV.wasDerivedFrom, evidence))
        name = rule.action.drug_inn
        predicate = CR.recommendsAction if rule.polarity == "recommended" else CR.avoidAction
        concept = local("action", rule.id)
        if name:
            entry = self.terms.get("drug/" + name.strip().casefold())
            concept = URIRef(entry["uri"]) if entry else local("drug", name.casefold())
            predicate = CR.prescribedDrug if rule.polarity == "recommended" else CR.avoidDrug
            self._emit_matches(concept, entry)
        for nmu_code in sorted(set(NMU_PATTERN.findall(f"{rule.action.text} {rule.quote}"))):
            put(g, root, (CR.nmuCode, Literal(nmu_code)))
            put(g, concept, (SKOS.closeMatch, NMU[nmu_code]))
        put(g, concept, (RDFS.label, Literal(name or rule.action.text, lang="ru")))
        emit = statement(g, PATIENT, predicate, concept, CR.DecisionStatement)
        put(g, root, (CR.emits, emit))
        if rule.action.dose:
            put(g, root, (CR.dose, Literal(rule.action.dose)))
        return root, eligible, blocked, emit, concept if predicate == CR.prescribedDrug else None

    def rule_tree(self, entry, rule_data):
        g = self.g
        rule, eligible, blocked, emit, drug = rule_data
        root = URIRef(str(rule) + "/tree")
        assess = URIRef(str(root) + "/exclusions")
        good = URIRef(str(root) + "/applicable")
        bad = URIRef(str(root) + "/excluded")
        no = URIRef(str(root) + "/inapplicable")
        unknown = URIRef(str(root) + "/unknown")
        for node, kind, label in ((root, "decision", "Условия правила"), (assess, "decision", "Исключения правила"),
                                  (good, "leaf", "Правило применимо"), (bad, "leaf", "Исключение выполнено"),
                                  (no, "leaf", "Условия правила не выполнены"), (unknown, "leaf", "Недостаточно данных")):
            put(g, node, (RDF.type, CR.Node), (CR.kind, Literal(kind)), (RDFS.label, Literal(label)), (PROV.wasDerivedFrom, rule))
        for node, expr, yes, otherwise in ((root, eligible, assess, no), (assess, blocked, bad, good)):
            if expr in {CR.TrueCondition, CR.FalseCondition}:
                g.set((node, CR.kind, Literal("action")))
                put(g, node, (CR.next, yes if expr == CR.TrueCondition else otherwise))
            else:
                self.branches(node, [("Да", expr, yes), ("Нет", None, otherwise)])
                put(g, node, (CR.unknownTarget, unknown))
        put(g, good, (CR.emits, emit))
        if drug and any(g.objects(rule, CR.contraindicatedCondition)):
            put(g, bad, (CR.emits, statement(g, PATIENT, CR.contraindicatedDrug, drug, CR.DecisionStatement)))
            for evidence in g.objects(rule, CR.exceptionSource):
                put(g, bad, (PROV.wasDerivedFrom, evidence))
        put(g, entry, (CR.ruleTree, root))
        return root

    def branches(self, node, entries):
        for index, (label, condition, target) in enumerate(entries, 1):
            branch = URIRef(str(node) + f"/branches/{index}")
            put(self.g, branch, (RDF.type, CR.Branch), (CR.branchIndex, Literal(index)),
                (RDFS.label, Literal(label)), (CR.target, target))
            if condition is not None:
                put(self.g, branch, (CR.when, condition))
            put(self.g, node, (CR.hasBranch, branch))

    def forest(self, forest, rules=()):
        g = self.g
        all_trees = [(tree, "scenarios") for tree in forest.trees]
        if forest.router:
            all_trees.insert(0, (forest.router, "router"))
        roots = {tree.scenario_id: URIRef(scenario_node_uri(forest.doc_id, tree.scenario_id, group=group))
                 for tree, group in all_trees}
        compiled = {rule.id: self.rule(rule) for rule in rules}
        attached = defaultdict(set)
        for tree, group in all_trees:
            root = roots[tree.scenario_id]
            put(g, root, (CR.scenarioId, Literal(tree.scenario_id)), (CR.scenarioTitle, Literal(tree.title)))
            scope = ATTACK if tree.scenario_id == "acute_attack" or fold_is_attack_example(forest.doc_id) else PATIENT
            for path, node in iter_node_paths(tree.root):
                uri = URIRef(scenario_node_uri(forest.doc_id, tree.scenario_id, path, group))
                put(g, uri, (RDF.type, CR.Node), (CR.kind, Literal(node.type)), (RDFS.label, Literal(node.label)))
                outcome = node.diagnostic_outcome
                if outcome is not None:
                    index_term = self.terms.get("ichd3/" + outcome.code, {})
                    classification = (index_term.get("selected") if outcome.classification_uri.startswith("https://ichd-3.org/") else None) or outcome.classification_uri
                    put(g, uri, (CR.diagnosisCode, Literal(outcome.code)), (CR.outcomeStatus, Literal(outcome.status)),
                        (CR.classificationURI, URIRef(classification)))
                    diag_term = self.terms.get("diagnosis/" + outcome.code, {})
                    if code := diag_term.get("icd10_code"):
                        put(g, uri, (CR.icd10Code, Literal(code)), (CR.icd10Source, ICD10_NS[code]))
                    if outcome.status == "met":
                        concept = URIRef(diag_term.get("uri") or outcome.ontology_uri or classification)
                        self._emit_matches(concept, diag_term)
                        if classification and str(concept) != str(classification):
                            put(g, concept, (SKOS.closeMatch, URIRef(classification)))
                        put(g, uri, (CR.emits, statement(g, PATIENT, CR.hasDiagnosis, concept, CR.DecisionStatement)))
                if (path == "root" and tree.result_router) or (outcome and outcome.status == "met"):
                    for check in tree.diagnostic_checks:
                        put(g, uri, (CR.hasDiagnosticCheck, roots[check]))
                if path == "root" and tree.result_router:
                    put(g, uri, (CR.resultRouter, roots[tree.result_router]))
                if node.scenario_id in roots:
                    put(g, uri, (CR.referencesScenario, roots[node.scenario_id]))
                if node.next:
                    put(g, uri, (CR.next, URIRef(str(uri) + "/next")))
                if node.on_unknown:
                    put(g, uri, (CR.unknownTarget, URIRef(str(uri) + "/unknown")))
                for relation, rule_ids in (
                    (CR.appliesRule, node.rule_ids + node.add_on_rule_ids), (CR.constraintRule, node.constraint_rule_ids),
                    (CR.appliesRule, tree.general_rule_ids if path == "root" else []),
                    (CR.constraintRule, tree.constraint_rule_ids if path == "root" else []),
                ):
                    for rid in rule_ids:
                        if rid in compiled:
                            put(g, uri, (relation, compiled[rid][0]), (PROV.wasDerivedFrom, compiled[rid][0]))
                            attached[tree.scenario_id].add(rid)
                entries = []
                for index, branch in enumerate(node.branches, 1):
                    expr = branch_formula(branch.when)
                    condition = self.condition(expr, scope) if expr is not None else None if branch.when == "else" else CR.Unresolved
                    child = URIRef(str(uri) + f"/branches/{index}/target")
                    entries.append((branch.label, condition, child))
                    branch_uri = URIRef(str(uri) + f"/branches/{index}")
                    if branch.source_uri:
                        put(g, branch_uri, (PROV.wasDerivedFrom, URIRef(branch.source_uri)))
                    if branch.source_text:
                        put(g, branch_uri, (CR.quote, Literal(branch.source_text)))
                    if condition and node.branches[index - 1].node.diagnostic_outcome:
                        for criterion in criteria(g, condition):
                            put(g, child, (PROV.wasDerivedFrom, criterion))
                self.branches(uri, entries)
        for scenario, ids in attached.items():
            for rid in sorted(ids):
                self.rule_tree(roots[scenario], compiled[rid])
        return g


def fold_is_attack_example(doc_id):
    return doc_id.endswith("-table-3a-example")


def criteria(g, node):
    if (node, RDF.type, CR.Criterion) in g:
        yield node
    for child in g.objects(node, CR.operand):
        yield from criteria(g, child)
    for head in g.objects(node, CR.operands):
        for child in g.items(head):
            yield from criteria(g, child)


class VocabularyView:
    def __init__(self, variables):
        self.get = variables.get
