"""Публикация общего RDF-представления этапов 4–6 (онтология cr:) и SPARQL 1.1 запросов."""
from dataclasses import asdict
import json

from rdflib.plugins.serializers.turtle import TurtleSerializer

from .export import dump_json
from .rdf_paths import check_paths
from .sparql import export_sparql_queries
from .triple_model import Compiler, graph, schema
from .triple_model import scenario_node_uri as scenario_node_uri


class ExplicitListTurtle(TurtleSerializer):
    def isValidList(self, node):
        # Keep rdf:first/rdf:rest explicit so an already serialized tail is never emitted twice.
        return False


def conditions_graph(forest, vocab, rules=(), vocabulary_report=None, terms=None, source_uri=None):
    program = Compiler(vocab, forest.doc_id, vocabulary_report, terms, source_uri=source_uri).forest(forest, rules)
    return json.loads(program.serialize(format="json-ld", auto_compact=True))


def write_rules_rdf(directory, doc_id, vocab, rules, vocabulary_report=None, terms=None, source_uri=None):
    compiler = Compiler(vocab, doc_id, vocabulary_report, terms, source_uri=source_uri)
    for rule in rules:
        compiler.rule(rule)
    compiler.g.serialize(destination=directory / "04_rules_rdf.jsonld", format="json-ld", auto_compact=True)


def write_program(directory, forest, vocab, rules, vocabulary_report=None, terms=None, source_uri=None):
    program = Compiler(vocab, forest.doc_id, vocabulary_report, terms, source_uri=source_uri).forest(forest, rules)
    program.serialize(destination=directory / "06_conditions.jsonld", format="json-ld", auto_compact=True)
    with (directory / "06_conditions.ttl").open("wb") as output:
        ExplicitListTurtle(program).serialize(output)
    ontology = graph()
    schema(ontology)
    ontology.serialize(destination=directory / "06_ontology.ttl", format="turtle")
    dump_json(directory / "06_path_checks.json", {"issues": check_paths(program)})
    queries = [asdict(q) for q in export_sparql_queries(program)]
    dump_json(directory / "06_queries.json", {"total": len(queries), "queries": queries})
