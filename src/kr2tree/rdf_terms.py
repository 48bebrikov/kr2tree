"""Онтологические пространства имён и сопоставление словаря этапа 4 с RDF-предикатами."""
from dataclasses import dataclass, replace
from urllib.parse import quote

from rdflib import Namespace, URIRef

from .models import Variable

BASE = "https://example.org/cr/"
CR = Namespace(BASE + "vocab#")
SCT = Namespace("http://snomed.info/id/")
QUDT = Namespace("http://qudt.org/vocab/unit/")
ATC = Namespace("http://purl.bioontology.org/ontology/ATC/")
ICD10_NS = Namespace("https://icd.who.int/browse10/2019/en#/")
NMU = Namespace("https://nsi.rosminzdrav.ru/dictionaries/1.2.643.5.1.13.13.11.1070#")

PATIENT = CR["var/patient"]
ATTACK = CR["var/attack"]
OBSERVATION = CR["var/observation"]
VALUE = CR["var/value"]


def local(part: str, name: str) -> URIRef:
    return CR[part + "/" + quote(name, safe="")]


def row_subject(name: str, current: URIRef, collections: dict | None = None) -> URIRef:
    if collections and name in collections:
        subj = collections[name][0]
        return current if subj is None else subj
    if name in {"dx_aura_symptoms", "dx_headache_days"}:
        return current
    return PATIENT


@dataclass(frozen=True)
class Field:
    subject: URIRef
    predicate: URIRef
    variable: Variable
    object: URIRef | None = None
    unit: URIRef | None = None
    mapped_values: dict | None = None

    def concept(self, code: str) -> URIRef:
        if self.mapped_values and (entry := self.mapped_values.get(f"value/{self.variable.name}/{code}")):
            return URIRef(entry["uri"])
        value = next(item for item in self.variable.values if item.code == code)
        return URIRef(value.ontology_uri) if value.ontology_uri else local("value", f"{self.variable.name}/{code}")


def field(var: Variable, scope: URIRef, terms=None) -> Field:
    spec = _base_field(var, scope)
    if not terms:
        return spec
    term = terms.get("feature/" + var.name) or terms.get("property/" + var.name) or {}
    obj = spec.object
    if var.type == "bool" and "object" in term:
        obj = URIRef(term["object"]) if isinstance(term["object"], str) else None
    unit = terms.get("unit/" + (var.unit or ""), {}).get("uri")
    subject = URIRef(term["subject"]) if term.get("subject") else spec.subject
    if subject == CR["var/current"]:
        subject = scope
    return replace(
        spec,
        subject=subject,
        predicate=URIRef(term.get("predicate", spec.predicate)),
        object=obj,
        unit=URIRef(unit) if unit else spec.unit,
        mapped_values=terms,
    )


def _base_field(var: Variable, scope: URIRef) -> Field:
    concept = URIRef(var.ontology_uri) if var.type == "bool" and var.ontology_uri else None
    predicate = CR.hasFinding if concept is not None else local("property", var.name)
    return Field(
        scope,
        predicate,
        var,
        object=concept,
        unit=URIRef(var.unit_uri) if var.unit_uri else None,
    )
