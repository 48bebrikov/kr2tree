"""Универсальное сопоставление лекарственных веществ и классов с WHO ATC (RxNav NLM API + локальный кэш), РЛС и MeSH."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path

import httpx

from .rdf_terms import ATC

log = logging.getLogger(__name__)
_RXNAV = "https://rxnav.nlm.nih.gov/REST"


def drug_name(label):
    # Нормализуем только типографику: соль, ингредиент или уточнение меняют ключ.
    label = label.casefold().replace("ё", "е")
    label = re.sub(r"\bтипа [aа]\b", "типа а", label)
    return " ".join(re.sub(r"\s*([+\-])\s*", r"\1", label).split())


_RLS = "https://www.rlsnet.ru/active-substance/"
_MESH = "http://id.nlm.nih.gov/mesh/"
REFERENCES = {
    "ацетилсалициловая кислота+кофеин+парацетамол": (
        "РЛС", "34", _RLS + "acetilsalicilovaya-kislota-kofein-paracetamol-34",
        "Ацетилсалициловая кислота + Кофеин + Парацетамол"),
    "ботулинический токсин типа а-гемагглютинин комплекс": (
        "РЛС", "314", _RLS + "botuliniceskii-toksin-tipa-a-gemagglyutinin-kompleks-314",
        "Ботулинический токсин типа A гемагглютинин комплекс"),
    "триптаны": ("MeSH", "M0483514", _MESH + "M0483514", "Triptans"),
    "барбитураты": ("MeSH", "D001463", _MESH + "D001463", "Barbiturates"),
    "нпвп": ("WHO ATC", "M01A", str(ATC["M01A"]), "Antiinflammatory and antirheumatic products, non-steroids"),
    "нестероидные противовоспалительные препараты": (
        "WHO ATC", "M01A", str(ATC["M01A"]), "Antiinflammatory and antirheumatic products, non-steroids"),
    "опиоиды": ("WHO ATC", "N02A", str(ATC["N02A"]), "Opioids"),
    "спазмолитики": ("WHO ATC", "A03A", str(ATC["A03A"]), "Drugs for functional gastrointestinal disorders"),
    "неопиоидные анальгетики": ("WHO ATC", "N02B", str(ATC["N02B"]), "Other analgesics and antipyretics"),
    "другие анальгетики и антипиретики": ("WHO ATC", "N02B", str(ATC["N02B"]), "Other analgesics and antipyretics"),
    "бета-адреноблокаторы": ("WHO ATC", "C07A", str(ATC["C07A"]), "Beta blocking agents"),
    "антидепрессанты": ("WHO ATC", "N06A", str(ATC["N06A"]), "Antidepressants"),
    "противоэпилептические препараты": ("WHO ATC", "N03A", str(ATC["N03A"]), "Antiepileptics"),
    "ингибиторы апф": ("WHO ATC", "C09A", str(ATC["C09A"]), "ACE inhibitors, plain"),
    "блокаторы рецепторов ангиотензина ii": ("WHO ATC", "C09C", str(ATC["C09C"]), "Angiotensin II receptor blockers, plain"),
    "блокаторы кальциевых каналов": ("WHO ATC", "C08", str(ATC["C08"]), "Calcium channel blockers"),
}

ATC_CODES = {
    "ацетилсалициловая кислота": ("N02BA01", "Acetylsalicylic acid"),
    "парацетамол": ("N02BE01", "Paracetamol"),
    "метамизол натрия": ("N02BB02", "Metamizole sodium"),
    "эрготамин": ("N02CA02", "Ergotamine"),
    "суматриптан": ("N02CC01", "Sumatriptan"),
    "золмитриптан": ("N02CC03", "Zolmitriptan"),
    "ризатриптан": ("N02CC04", "Rizatriptan"),
    "элетриптан": ("N02CC06", "Eletriptan"),
    "ибупрофен": ("M01AE01", "Ibuprofen"),
    "напроксен": ("M01AE02", "Naproxen"),
    "кетопрофен": ("M01AE03", "Ketoprofen"),
    "диклофенак": ("M01AB05", "Diclofenac"),
    "кеторолак": ("M01AB15", "Ketorolac"),
    "целекоксиб": ("M01AH01", "Celecoxib"),
    "метоклопрамид": ("A03FA01", "Metoclopramide"),
    "домперидон": ("A03FA03", "Domperidone"),
    "пропранолол": ("C07AA05", "Propranolol"),
    "метопролол": ("C07AB02", "Metoprolol"),
    "топирамат": ("N03AX11", "Topiramate"),
    "вальпроевая кислота": ("N03AG01", "Valproic acid"),
    "амитриптилин": ("N06AA09", "Amitriptyline"),
    "венлафаксин": ("N06AX16", "Venlafaxine"),
    "кандесартан": ("C09CA06", "Candesartan"),
    "эренумаб": ("N02CD01", "Erenumab"),
    "фреманезумаб": ("N02CD03", "Fremanezumab"),
    "триптаны": ("N02CC", "Selective serotonin (5HT1) agonists"),
    "барбитураты": ("N05CA", "Barbiturates, plain"),
}


def _is_drug_value(term: dict) -> bool:
    if term.get("kind") == "drug":
        return True
    if term.get("kind") != "value":
        return False
    ctx = (term.get("context") or "").casefold()
    return any(w in ctx for w in ("препарат", "лекарств", "анальгетик", "нпвп", "триптан", "терапи"))


def lookup_atc_rxnav(
    english_name: str,
    cache_dir: Path | None = None,
    offline: bool = False,
    client: httpx.Client | None = None,
) -> list[tuple[str, str, str]]:
    """Универсальный поиск кодов WHO ATC по английскому МНН через открытый API RxNav (NLM/NIH).

    Возвращает список (atc_code, display, relation), где relation == 'exact' для 7-символьного кода вещества
    или 'close' для 5-символьного кода фармакологической группы (ATC 4-го уровня).
    """
    clean = " ".join(re.sub(r"\s*\([^)]*\)\s*", " ", english_name or "").split()).strip()
    if not clean or len(clean) > 120:
        return []
    key_hash = hashlib.sha256(clean.casefold().encode("utf-8")).hexdigest()[:24]
    cache_file = (Path(cache_dir) / f"rxnav_atc_{key_hash}.json") if cache_dir else None
    if cache_file and cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            return [tuple(row) for row in cached.get("codes", [])]
        except (ValueError, OSError):
            pass
    if offline:
        return []

    own_client = client is None
    http = client or httpx.Client(timeout=12, follow_redirects=True)
    results: list[tuple[str, str, str]] = []
    try:
        r = http.get(f"{_RXNAV}/rxcui.json", params={"name": clean, "search": 1})
        rxcuis = (r.json().get("idGroup") or {}).get("rxnormId") or [] if r.status_code == 200 else []
        if rxcuis:
            pr = http.get(f"{_RXNAV}/rxcui/{rxcuis[0]}/property.json", params={"propName": "ATC"})
            if pr.status_code == 200:
                props = ((pr.json().get("propConceptGroup") or {}).get("propConcept")) or []
                seen = set()
                for item in props:
                    code = (item.get("propValue") or "").strip().upper()
                    if code and code not in seen:
                        seen.add(code)
                        results.append((code, clean, "exact" if len(code) >= 7 else "close"))
        if not results:
            rc = http.get(f"{_RXNAV}/rxclass/class/byDrugName.json", params={"drugName": clean, "relaSource": "ATC"})
            if rc.status_code == 200:
                infos = ((rc.json().get("rxclassDrugInfoList") or {}).get("rxclassDrugInfo")) or []
                # Если нашли rxcui через rxclass — пробуем получить 7-символьный код ATC.
                first_rxcui = next((i.get("minConcept", {}).get("rxcui") for i in infos if i.get("minConcept")), None)
                if first_rxcui:
                    pr = http.get(f"{_RXNAV}/rxcui/{first_rxcui}/property.json", params={"propName": "ATC"})
                    if pr.status_code == 200:
                        props = ((pr.json().get("propConceptGroup") or {}).get("propConcept")) or []
                        for item in props:
                            code = (item.get("propValue") or "").strip().upper()
                            if code:
                                results.append((code, clean, "exact" if len(code) >= 7 else "close"))
                if not results:
                    seen = set()
                    for info in infos:
                        cls = info.get("rxclassMinConceptItem") or {}
                        code = (cls.get("classId") or "").strip().upper()
                        cname = cls.get("className") or clean
                        if code and code not in seen:
                            seen.add(code)
                            results.append((code, cname, "close"))
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("RxNav ATC lookup failed for %r: %s", clean, exc)
        return []
    finally:
        if own_client:
            http.close()

    if cache_file:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps({"query": clean, "codes": [list(x) for x in results]}, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        except OSError:
            pass
    return results


def _english_drug_name(term: dict) -> str:
    lookup = term.get("lookup") or {}
    if lookup.get("display"):
        return str(lookup["display"])
    search = term.get("search") or {}
    if search.get("query"):
        return str(search["query"])
    return ""


def supplement_drug(term, *, cache_dir: Path | None = None, offline: bool = True, client: httpx.Client | None = None):
    if not term.get("label"):
        return
    key = drug_name(term["label"])
    matched_atc = False
    if atc := ATC_CODES.get(key):
        if term.get("kind") == "drug" or _is_drug_value(term):
            code, display = atc
            matches = term.setdefault("matches", [])
            atc_uri = str(ATC[code])
            if not any(m.get("uri") == atc_uri for m in matches):
                matches.append({"system": "WHO ATC", "code": code, "display": display, "uri": atc_uri, "relation": "exact"})
            matched_atc = True

    if not matched_atc and term.get("kind") == "drug":
        eng = _english_drug_name(term)
        if eng:
            for code, display, rel in lookup_atc_rxnav(eng, cache_dir=cache_dir, offline=offline, client=client)[:3]:
                matches = term.setdefault("matches", [])
                atc_uri = str(ATC[code])
                if not any(m.get("uri") == atc_uri for m in matches):
                    matches.append({"system": "WHO ATC", "code": code, "display": display, "uri": atc_uri, "relation": rel})

    record = REFERENCES.get(key)
    if not record or term.get("origin") not in {"fallback", "reference_dictionary"}:
        return
    if not _is_drug_value(term):
        return
    system, code, uri, display = record
    source = uri
    if system == "MeSH":
        descriptor = "D014363" if code == "M0483514" else code
        source = "https://meshb.nlm.nih.gov/record/ui?ui=" + descriptor
    elif system == "WHO ATC":
        source = "https://atcddd.fhi.no/atc_ddd_index/?code=" + code
    term.setdefault("snomed_status", term["status"])
    term.update(
        uri=uri,
        origin="reference_dictionary",
        status="dictionary_exact",
        external_code={"system": system, "code": code, "display": display, "source": source},
    )
