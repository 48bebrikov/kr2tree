"""S4: мультионтологическое сопоставление терминов (SNOMED CT, МКБ-10, НМУ 804н, МКГБ-3, АТХ/РЛС/MeSH, QUDT)."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel

from .conditions import iter_node_paths
from .drug_references import supplement_drug
from .rdf_terms import CR, NMU, PATIENT, QUDT, SCT, field, local
from .terminology import DEFAULT_FHIR, TerminologyServer

log = logging.getLogger(__name__)
SCOPE = CR["var/current"]
ICHD = "https://ichd-3.org/"
WHO = "https://icd.who.int/browse10/2019/en#/"
UNITS = {
    **dict.fromkeys(("ч", "час", "часа", "часов", "h", "hours"), "HR"),
    **dict.fromkeys(("мин", "минут", "минута", "минуты", "min"), "MIN"),
    **dict.fromkeys(("мг", "mg"), "MilliGM"),
    "г": "GM",
    "кг": "KiloGM",
    "мкг": "MicroGM",
    "мл": "MilliL",
    "мм": "MilliM",
    "см": "CentiM",
    "%": "PERCENT",
    **dict.fromkeys(("дн", "день", "дня", "дней", "сут", "суток", "days"), "DAY"),
    **dict.fromkeys(("нед", "неделя", "недели", "недель", "weeks"), "WK"),
    **dict.fromkeys(("мес", "месяц", "месяца", "месяцев", "months"), "MO"),
    **dict.fromkeys(("год", "года", "лет", "years"), "YR"),
}
NMU_RE = re.compile(r"\b[AB]\d{2}\.\d{2,3}\.\d{3}(?:\.\d{3})?\b")
ICD10_RE = re.compile(r"\b[A-Z]\d{2}(?:\.\d{1,2})?(?!\.\d)\b")
FSN_TAG_RE = re.compile(r"\s*\((?:disorder|finding|substance|qualifier value|procedure|observable entity|situation|morphologic abnormality|body structure)\)\s*$", re.I)

_COMPLEX_MARKERS = re.compile(r"(?:\band/or\b|[/()]|\bwith\b|\bwithout\b|\bcaused by\b|\bdue to\b|\bsecondary to\b)", re.I)
_EQUIVALENTS = {
    "depression": "depressive disorder",
    "depressive disorder": "depression",
    "anxiety": "anxiety disorder",
    "anxiety disorder": "anxiety",
    "phobia": "phobic disorder",
    "phobic disorder": "phobia",
    "pulsating headache": "throbbing headache",
    "throbbing headache": "pulsating headache",
    "neurological examination finding": "neurology examination finding",
    "neurology examination finding": "neurological examination finding",
    "arterial hypotension": "low blood pressure",
    "low blood pressure": "arterial hypotension",
}


def inventory(doc, vocab, rules, forest=None):
    terms = {}

    def add(key, kind, label, context, fallback, **extra):
        terms[key] = dict(kind=kind, label=label, context=context, fallback=str(fallback), **extra)

    for v in vocab.variables:
        # Предложенный LLM URI из словаря не считается доверенным до поиска кандидатов.
        clean = v.model_copy(update={
            "ontology_uri": None,
            "unit_uri": None,
            "values": [x.model_copy(update={"ontology_uri": None}) for x in v.values],
        })
        spec = field(clean, SCOPE)
        template = {"subject": str(spec.subject), "predicate": str(spec.predicate)}
        if v.type == "bool":
            add("feature/" + v.name, "feature", v.label, v.definition, local("feature", v.name),
                **template, type=v.type, object=True)
        else:
            # Переменные enum/set/number — свойства схемы (предикаты/контейнеры), а не находки SNOMED.
            add("property/" + v.name, "schema_property", v.label, v.definition, local("property", v.name),
                **template, type=v.type, object=str(CR["var/value"]))
        for value in v.values:
            add(f"value/{v.name}/{value.code}", "value", value.label,
                v.label + (". " + v.definition if v.definition else ""), spec.concept(value.code), **template)
        if v.unit:
            key = "unit/" + v.unit
            if key not in terms:
                add(key, "unit", v.unit, "", spec.unit or local("unit", v.unit))

    medications = defaultdict(list)
    for r in rules:
        if name := r.action.drug_inn:
            medications[name.strip().casefold()].append(r.id)
        for u in re.findall(r"(?i)\d\s*(мкг|мг|мл|г)\b", r.action.dose or ""):
            if "unit/" + u.casefold() not in terms:
                add("unit/" + u.casefold(), "unit", u.casefold(), "доза", local("unit", u.casefold()))
        for nmu_code in NMU_RE.findall(f"{r.action.text} {r.quote}"):
            if "nmu/" + nmu_code not in terms:
                add("nmu/" + nmu_code, "nmu", nmu_code, r.action.text[:160], NMU[nmu_code])
    for name, rule_ids in medications.items():
        add("drug/" + name, "drug", name, "Действующее вещество, указанное в поле МНН",
            local("drug", name), rules=rule_ids, subject=str(PATIENT),
            predicates=sorted({str(CR.prescribedDrug if r.polarity == "recommended" else CR.avoidDrug)
                               for r in rules if r.id in rule_ids}))

    if forest:
        for tree in forest.trees:
            for _, node in iter_node_paths(tree.root):
                o = node.diagnostic_outcome
                if o and o.status == "met":
                    add("diagnosis/" + o.code, "diagnosis", node.label, "Диагностический исход " + o.code,
                        o.classification_uri, subject=str(PATIENT), predicate=str(CR.hasDiagnosis))

    codes = {c for c in doc.mkb_codes if ICD10_RE.fullmatch(c)}
    for section in doc.sections:
        if "кодирован" in section.title.casefold():
            codes.update(ICD10_RE.findall(doc.text[section.start:section.end]))
    for code in sorted(codes):
        add("icd10/" + code, "icd10", code, "Перечень кодов КР", WHO + code)

    for code in sorted(set(NMU_RE.findall(doc.text))):
        if "nmu/" + code not in terms:
            add("nmu/" + code, "nmu", code, "Номенклатура медицинских услуг (Приказ № 804н)", NMU[code])

    for table in doc.tables:
        header = table.caption.casefold()
        if "классификац" not in header or not ("мкгб" in header or "головной боли-3" in header):
            continue
        body = re.split(r"\[\d+(?:[ ,–-]+\d+)*\]", table.text, maxsplit=1)[-1]
        for match in re.finditer(r"(?<![.\w])(\d{1,2}(?:\.\d+){0,5})\.?\s+(?=[А-ЯЁ])", body):
            code = match[1]
            add("ichd3/" + code, "ichd3", code, f"Таблица {table.id}, с. {table.page}", local("ichd3", code))

    if forest:
        for tree in forest.trees:
            for _, node in iter_node_paths(tree.root):
                o = node.diagnostic_outcome
                if o and o.status == "met" and o.classification_uri.startswith(ICHD):
                    key = "ichd3/" + o.code
                    if key not in terms:
                        add(key, "ichd3", o.code, "Диагностический профиль", o.classification_uri)
    return terms


class ClassifiedLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = {}
        self.href = None
        self.caption = []

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href") or ""
        if tag != "a":
            return
        self.href = None
        self.caption = []
        if not href:
            return
        url = urlsplit(urljoin(ICHD, href))
        if url.hostname != "ichd-3.org" or url.query or url.fragment:
            return
        self.href = ICHD.rstrip("/") + url.path

    def handle_data(self, data):
        if self.href:
            self.caption.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            match = re.match(r"^(\d+(?:\.\d+)*)\.?\s+\S", "".join(self.caption).strip())
            if match:
                self.links[match[1]] = self.href
            self.href = None


class Queries(BaseModel):
    queries: dict[str, str]


class Choices(BaseModel):
    choices: dict[str, int | None]


class Alternatives(BaseModel):
    queries: dict[str, list[str]]


REFINE = ("For each unresolved Russian clinical term return up to two alternative equivalent English "
          "SNOMED search phrases. The inputs are label, definition, field role, previous query. "
          "Respect polarity, timing, drug salts and combinations. A value is the object of its field: "
          "e.g. severity=moderate needs the qualifier Moderate. Never use a symptom's associated diagnosis "
          "as its synonym. For composite concepts without an equivalent give an empty list. No codes. "
          'Return JSON {"queries":{"input key":["phrase"]}} with every input key.')


TRANSLATE = ("Translate each Russian terminology label into a precise English SNOMED CT search phrase. "
             "Use its context to resolve ambiguity, preserve all qualifiers, negation, composition and temporal meaning. "
             "For drug use the English INN and keep salts, combinations and drug classes. Return JSON "
             '{"queries":{"input key":"English phrase"}}. Never return codes.')
CHOOSE = ("Assess each Russian label in its context against the listed SNOMED candidates and fully specified names. "
          "Choose the 1-based candidate index only for exact meaning. Reject broader/narrower meanings, different "
          "polarity, subjects, event timing, qualifiers, combinations, diagnosis vs symptom, product vs substance. "
          "When several could fit or no single atomic term is equivalent choose null. Return JSON "
          '{"choices":{"input key":index or null}}. Keep every input key.')


def model_batches(items, llm, model, system, schema, size, offline=False):
    keys = list(items)

    def batch(xs):
        try:
            result = llm.json(model=model, system=system,
                              user=json.dumps({k: items[k] for k in xs}, ensure_ascii=False),
                              schema=schema, stage="S4_ground_" + schema.__name__, tag=xs[0])
        except RuntimeError as error:
            if offline and "нет ответа в кэше" in str(error):
                return {}
            raise
        data = result.choices if isinstance(result, Choices) else result.queries
        missing = [k for k in xs if k not in data]
        if missing and len(xs) > 1:
            mid = (len(missing) + 1) // 2
            for subset in (missing[:mid], missing[mid:]):
                if subset:
                    data.update(batch(subset))
        return {k: data[k] for k in xs if k in data}

    with ThreadPoolExecutor(max_workers=1 if (model or "").startswith("GigaChat") else 3) as pool:
        return {k: v for part in pool.map(batch, (keys[i:i + size] for i in range(0, len(keys), size))) for k, v in part.items()}


def literal_query(key, term):
    if term["kind"] == "drug":
        latin = dict(zip("абвгдеёзийклмнопрстуфхыэ", "abvgdeeziiklmnoprstufhye"))
        latin.update({"ь": "", "ъ": "", "я": "ya", "ю": "yu", "ч": "ch", "ш": "sh", "ж": "zh",
                      "щ": "shch", "ц": "ts"})
        return "".join(latin.get(c, c) for c in term["label"].lower())
    if term["label"].isascii() or term["kind"] == "diagnosis":
        return term["label"]
    return key.rsplit("/", 1)[-1].removeprefix("dx_").replace("_", " ")


def normalize(text):
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def _singular_word(word: str) -> str:
    if len(word) <= 4:
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith(("ss", "us", "is", "as", "os")):
        return word[:-1]
    return word


def canonical_forms(text: str) -> set[str]:
    """Безопасные морфологические варианты и точные синонимы без потери квалификаторов."""
    base = normalize(FSN_TAG_RE.sub("", text))
    if not base:
        return set()
    forms = {base}
    if not _COMPLEX_MARKERS.search(text):
        words = base.split()
        singular = " ".join(_singular_word(w) for w in words)
        forms.add(singular)
        for src in list(forms):
            if eq := _EQUIVALENTS.get(src):
                forms.add(eq)
    return forms


def _candidate_forms(candidate: dict) -> set[str]:
    forms: set[str] = set()
    for name in [candidate["display"], *candidate.get("names", [])]:
        forms.add(normalize(name))
        stripped = normalize(FSN_TAG_RE.sub("", name))
        if stripped:
            forms.add(stripped)
            words = stripped.split()
            forms.add(" ".join(_singular_word(w) for w in words))
    return forms


def inventory_hash(terms):
    payload = json.dumps(terms, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


CLINICAL = {"feature", "value", "drug", "diagnosis"}


def coding_review(mapping):
    """Клинические записи, для которых итоговый URI пока остаётся в локальном пространстве имён cr:."""
    pending = []
    for key, term in mapping["terms"].items():
        if term["kind"] not in CLINICAL or not term["uri"].startswith(str(CR)):
            continue
        review = term.get("refinement", {})
        candidates = [c for c in (review.get("review_candidate"), term.get("review_candidate"),
                                   term.get("selected")) if c and c != term["uri"]]
        pending.append({"key": key, "label": term["label"], "context": term["context"],
                        "kind": term["kind"], "status": term["status"], "current_uri": term["uri"],
                        "candidate_uris": list(dict.fromkeys(candidates))})
    pending.sort(key=lambda row: (not row["candidate_uris"], row["kind"], row["key"]))
    return {"document": mapping["document"], "total": len(pending),
            "by_kind": dict(Counter(row["kind"] for row in pending)), "terms": pending}


_UNIVERSAL_QUALIFIERS = {
    "легкий": "Mild",
    "легкая": "Mild",
    "легкое": "Mild",
    "умеренный": "Moderate",
    "умеренная": "Moderate",
    "умеренное": "Moderate",
    "средней тяжести": "Moderate",
    "средняя": "Moderate",
    "выраженная": "Severe",
    "выраженный": "Severe",
    "тяжелый": "Severe",
    "тяжелая": "Severe",
    "тяжелое": "Severe",
    "односторонний": "Unilateral",
    "односторонняя": "Unilateral",
    "двусторонний": "Bilateral",
    "двусторонняя": "Bilateral",
    "острый": "Acute",
    "острая": "Acute",
    "хронический": "Chronic",
    "хроническая": "Chronic",
    "первичный": "Primary",
    "первичная": "Primary",
    "вторичный": "Secondary",
    "вторичная": "Secondary",
}


def qualifier_name(term):
    if term["kind"] == "value":
        norm = term.get("label", "").strip().casefold().replace("ё", "е")
        if norm in _UNIVERSAL_QUALIFIERS:
            return _UNIVERSAL_QUALIFIERS[norm]
    return None


def designation(text, kind):
    name = normalize(text)
    if _COMPLEX_MARKERS.search(text):
        return name
    words = name.split()
    return " ".join(_singular_word(w) for w in words)


def _search_kind(term: dict) -> str:
    kind = term["kind"]
    if kind == "value":
        if qualifier_name(term):
            return "qualifier"
        ctx = (term.get("context") or "").casefold()
        if any(w in ctx for w in ("препарат", "лекарств", "анальгетик", "нпвп")):
            return "drug"
        return "value"
    if kind == "feature":
        text = f"{term.get('label', '')} {term.get('context', '')}".casefold()
        if any(w in text for w in ("осмотр", "исследован", "консультац", "мрт", "кт ", "ээг", "терапи")):
            return "procedure"
    return kind


def corroborated(term, candidate):
    """Альтернативная формулировка требует подтверждения, независимого от предложившей её модели."""
    names = _candidate_forms(candidate)
    raw_query = term.get("search", {}).get("query", "")
    label = term.get("label", "")
    if (named := qualifier_name(term)) and normalize(named) in names:
        return "severity_qualifier_in_field"
    if canonical_forms(raw_query) & names or canonical_forms(label) & names:
        return "original_designation"
    if (label.casefold() == "ацетилсалициловая кислота" and "aspirin" in names
            and term["kind"] in {"drug", "value"}):
        return "https://pubchem.ncbi.nlm.nih.gov/compound/2244"
    return None


WIDE_REFINE = (
    "Generate at most three English SNOMED CT search phrases for each Russian term. "
    "Use the parent field and the label to determine meaning. An enum value can be a qualifier, "
    "a substance or a finding; do not turn it into an associated diagnosis. "
    "Use short searchable phrases and vary the wording from previously tried queries. "
    "For a field definition or a composite condition without a single equivalent return []. "
    'Never propose codes. Return JSON {"queries":{"input key":["phrase"]}} with every key.'
)


def refine_mapping(baseline, cache, llm, model, *, workers=4, offline=False, wide=False):
    """Повторный поиск по альтернативным формулировкам с сохранением истории и доказательств."""
    mapping = deepcopy(baseline)
    terms = mapping["terms"]
    pending = {k: t for k, t in terms.items() if t["kind"] in CLINICAL and t["origin"] != "automatic"}
    inputs = {k: [t["label"], t["context"], t["kind"], t.get("search", {}).get("query", "")] for k, t in pending.items()}
    if wide:
        pending = {k: t for k, t in pending.items() if t["origin"] == "fallback"}
        inputs = {k: [*inputs[k], [s["query"] for s in t.get("refinement", {}).get("searches", [])]]
                  for k, t in pending.items()}
    queries = model_batches(inputs, llm, model, WIDE_REFINE if wide else REFINE, Alternatives, 16, offline)
    with httpx.Client(timeout=20, follow_redirects=True) as client:
        server = TerminologyServer(client, cache, mapping["endpoint"], mapping["version_requested"], offline)

        def search(key):
            term = pending[key]
            proposed = [q.strip() for q in queries.get(key, []) if q.strip() and len(q) <= 200][:3 if wide else 2]
            searches = []
            candidates = {}
            sk = _search_kind(term)
            requests = [(q, sk) for q in proposed]
            if wide and (original := term.get("search", {}).get("query")):
                requests.insert(0, (original, sk))
            if named := qualifier_name(term):
                requests.insert(0, (named, "qualifier"))
            for q, kind in dict.fromkeys(requests):
                try:
                    s = server.search(q, kind, count=15) if wide else server.search(q, kind)
                except (ValueError, httpx.HTTPError) as error:
                    searches.append({"query": q, "error": str(error)})
                    continue
                searches.append(s)
                q_forms = canonical_forms(q)
                for c in s["candidates"]:
                    if wide or (q_forms & _candidate_forms(c)):
                        candidates[c["code"]] = (c, s["version"])
            if wide and "refinement" in term:
                term.setdefault("previous_refinements", []).append(term["refinement"])
            term["refinement"] = {"model": model, "searches": searches}
            if wide:
                term["refinement"]["strategy"] = "wide"
            return key, candidates

        with ThreadPoolExecutor(max_workers=workers) as pool:
            evidence = dict(pool.map(search, pending))
        choices_in = {k: [*inputs[k][:3], [c for c, version in options.values()]]
                      for k, options in evidence.items() if options}
        choices = model_batches(choices_in, llm, model, CHOOSE, Choices, 4 if wide else 12, offline)

        def select(key):
            t = pending[key]
            items = list(evidence[key].values())
            choice = choices[key]
            audit = t["refinement"]
            audit["candidates"] = [c["code"] for c, _ in items]
            audit["choice"] = choice
            if choice is None or not 1 <= choice <= len(items):
                return
            candidate, version = items[choice - 1]
            code = candidate["code"]
            try:
                lookup = server.verify(code, version)
            except (ValueError, httpx.HTTPError) as error:
                audit["lookup_error"] = str(error)
                return
            audit["lookup"] = lookup
            uri = str(SCT[code])
            audit["corroboration"] = corroborated(t, candidate)
            if not audit["corroboration"]:
                audit["review_candidate"] = uri
                t.update(status="needs_review", review_candidate=uri)
                return
            if t["origin"] == "existing_binding" and t["uri"] != uri:
                audit["conflict_with_binding"] = True
                return
            t["prior_decision"] = {key: t[key] for key in ("selected", "uri", "origin", "status", "lookup") if key in t}
            t.update(selected=uri, uri=uri, origin="automatic", status="refined_exact", lookup=lookup)
            if t["kind"] == "feature" and t["type"] == "bool":
                t["object"] = uri

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(select, choices))
    mapping["refinement_model"] = model
    summarize(mapping)
    return mapping


def ground(doc, vocab, rules, forest, cache, *, options=None, llm=None, model=None, offline=False, previous=None):
    opts = options or {}
    endpoint = opts.get("endpoint", DEFAULT_FHIR)
    terms = inventory(doc, vocab, rules, forest)
    signature = inventory_hash(terms)
    full = terms
    cached = (previous or {}).get("terms", {})
    terms = {k: v for k, v in full.items() if cached.get(k, {}).get("input_sha256") != inventory_hash(v)}
    for t in terms.values():
        t["input_sha256"] = inventory_hash(t)
    clinical = {k: v for k, v in terms.items() if v["kind"] in CLINICAL}
    inputs = {k: [v["label"], v["context"], v["kind"]] for k, v in clinical.items()}
    queries = model_batches(inputs, llm, model, TRANSLATE, Queries, 24, offline) if llm else {}
    with httpx.Client(timeout=20, follow_redirects=True) as client:
        server = TerminologyServer(client, cache, endpoint, opts.get("version", ""), offline)

        def search(key):
            t = clinical[key]
            q = queries.get(key) or literal_query(key, t)
            try:
                t["search"] = server.search(q, _search_kind(t))
            except (ValueError, httpx.HTTPError) as error:
                t.update(status="search_unavailable", search={"query": q, "error": str(error)})

        with ThreadPoolExecutor(max_workers=opts.get("workers", 4)) as pool:
            list(pool.map(search, clinical))
        uncertain = {}
        selected = {}
        for k, t in clinical.items():
            if "status" in t:
                continue
            s = t["search"]
            q_forms = canonical_forms(s["query"])
            exact = [i for i, c in enumerate(s["candidates"]) if q_forms & _candidate_forms(c)]
            # Латинский идентификатор переменной без перевода является лишь подсказкой.
            reliable = k in queries or t["kind"] == "drug" or normalize(s["query"]) == normalize(t["label"])
            if len(exact) == 1 and reliable and s["total"] == len(s["candidates"]):
                selected[k] = (exact[0], "exact_designation")
            elif s["candidates"] and llm:
                uncertain[k] = [*inputs[k], s["candidates"]]
            else:
                t["status"] = "needs_review" if s["candidates"] else "no_exact_match"
        if uncertain:
            choices = model_batches(uncertain, llm, model, CHOOSE, Choices, 12, offline)
            for key in uncertain.keys() - choices.keys():
                clinical[key]["status"] = "needs_review"
            for key, choice in choices.items():
                if choice is None:
                    clinical[key]["status"] = "no_exact_match"
                elif 1 <= choice <= len(clinical[key]["search"]["candidates"]):
                    selected[key] = (choice - 1, "model_exact")
                else:
                    clinical[key]["status"] = "needs_review"

        def verify(key):
            t = clinical[key]
            i, method = selected[key]
            s = t["search"]
            code = s["candidates"][i]["code"]
            try:
                t["lookup"] = server.verify(code, s["version"])
                t.update(selected=str(SCT[code]), status=method)
            except (ValueError, httpx.HTTPError) as error:
                t.update(status="lookup_unavailable", lookup={"code": code, "error": str(error)})

        with ThreadPoolExecutor(max_workers=opts.get("workers", 4)) as pool:
            list(pool.map(verify, selected))
        codes = [t for t in terms.values() if t["kind"] == "ichd3"]
        if codes:
            links = ClassifiedLinks()
            try:
                links.feed(server.get(ICHD, html=True))
                for chapter in sorted({t["label"].split(".")[0] for t in codes if t["label"] not in links.links}):
                    if chapter in links.links:
                        links.feed(server.get(links.links[chapter], html=True))
                for t in codes:
                    uri = links.links.get(t["label"])
                    t.update(selected=uri, status="classification_index" if uri else "no_exact_match", source=ICHD)
            except (ValueError, httpx.HTTPError) as error:
                for t in codes:
                    t.update(status="search_unavailable", error=str(error))
    current = finalize(doc.doc_id, terms, endpoint, model if llm else None, opts.get("version", ""), signature)
    current["terms"] = {k: terms[k] if k in terms else cached[k] for k in full}
    summarize(current, cache_dir=cache, offline=offline)
    # Автоматический 1-разовый поиск альтернативных синонимов для ненайденных терминов (например, Drug-induced -> Medication overuse).
    if llm and not offline and opts.get("auto_refine", True):
        has_missing = any(
            t["kind"] in CLINICAL and t["origin"] == "fallback" and t.get("status") == "no_exact_match"
            for t in current["terms"].values()
        )
        if has_missing:
            current = refine_mapping(current, cache, llm, model, workers=opts.get("workers", 4), offline=offline, wide=False)
            summarize(current, cache_dir=cache, offline=offline)
    return current


def finalize(doc_id, terms, endpoint, model, version, signature):
    for t in terms.values():
        if t.get("status") == "model_exact":
            search = t["search"]
            chosen = next(c for c in search["candidates"] if c["code"] == t["lookup"]["code"])
            if not (canonical_forms(search["query"]) & _candidate_forms(chosen) or corroborated(t, chosen)):
                t["review_candidate"] = t.pop("selected")
                t["status"] = "needs_review"
        if t["kind"] == "icd10":
            t.update(selected=t["fallback"], status="document_code", source="ICD-10 WHO 2019")
        elif t["kind"] == "nmu":
            t.update(selected=t["fallback"], status="nmu_804n", source="Приказ Минздрава России № 804н")
        elif t["kind"] == "schema_property":
            t.update(selected=t["fallback"], status="schema_property", uri=t["fallback"], origin="schema")
            continue
        elif t["kind"] == "unit":
            unit = UNITS.get(t["label"].casefold())
            t.update(selected=str(QUDT[unit]) if unit else None, status="unit_dictionary" if unit else "no_exact_match")
            if normalize(t["label"]) in {"дней мес", "дней в месяц", "days per month"}:
                t.update(selected=str(local("unit", "days-per-calendar-month")), status="composite_unit",
                         numerator=str(QUDT.DAY), period=str(local("period", "calendar-month")))
        existing = t["fallback"]
        bound = existing.startswith(str(SCT)) or existing == str(CR.analgesicsAndNsaidsIneffective)
        if bound and t.get("selected") != existing:
            t.update(uri=existing, origin="existing_binding")
        else:
            t.update(uri=t.get("selected") or existing, origin="automatic" if t.get("selected") else "fallback")
        if t["kind"] == "feature" and t["type"] == "bool" and t["uri"].startswith(str(SCT)):
            t["object"] = t["uri"]
    return {"document": doc_id, "inventory_sha256": signature, "endpoint": endpoint, "model": model,
            "version_requested": version, "terms": terms}


def summarize(mapping, *, cache_dir=None, offline: bool = True):
    terms = mapping["terms"]
    client = httpx.Client(timeout=12, follow_redirects=True) if (cache_dir and not offline) else None
    try:
        for term in terms.values():
            if term["kind"] in {"drug", "value"}:
                supplement_drug(term, cache_dir=cache_dir, offline=offline, client=client)
    finally:
        if client is not None:
            client.close()
    # Различные значения одного поля должны оставаться различимыми в исполняемом RDF.
    categories = defaultdict(list)
    for key, t in terms.items():
        if t["kind"] == "value":
            categories[(key.rsplit("/", 1)[0], t["uri"])].append(t)
    for group in categories.values():
        if len(group) > 1:
            for t in group:
                t.update(uri=t["fallback"], origin="existing_binding" if t["fallback"].startswith(str(SCT)) else "fallback",
                         status="value_collision")
    mapping["status_counts"] = dict(Counter(t["status"] for t in terms.values()))
    mapping["origin_counts"] = dict(Counter(t["origin"] for t in terms.values()))
    for key, term in terms.items():
        if term["kind"] == "diagnosis":
            code = key.split("/", 1)[1]
            entry = terms.get("ichd3/" + code, {})
            if entry.get("status") == "classification_index" and entry.get("selected"):
                term["classification"] = {"system": "ICHD-3", "code": code, "uri": entry["selected"]}
                matches = term.setdefault("matches", [])
                if not any(m.get("uri") == entry["selected"] for m in matches):
                    matches.append({"system": "ICHD-3", "code": code, "uri": entry["selected"], "relation": "close"})
    coverage = {}
    for kind in sorted(CLINICAL):
        items = [(k, v) for k, v in terms.items() if v["kind"] == kind]
        automatic = sum(t["origin"] == "automatic" and t["uri"].startswith(str(SCT)) for _, t in items)
        external = sum(t["origin"] == "reference_dictionary" or bool(t.get("matches")) for _, t in items)
        coverage[kind] = {
            "total": len(items),
            "automatic_snomed": automatic,
            "curated_external": sum(t["origin"] == "reference_dictionary" for _, t in items),
            "multi_ontology": sum(t["origin"] in {"automatic", "reference_dictionary"} or bool(t.get("classification")) for _, t in items),
            "with_secondary_matches": external,
        }
    coverage["diagnosis"]["indexed_ichd3"] = sum(t["kind"] == "diagnosis" and "classification" in t for t in terms.values())
    mapping["clinical_coverage"] = coverage
