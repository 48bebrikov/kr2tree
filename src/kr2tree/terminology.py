"""Версионный поиск по терминологическому серверу FHIR, независимый от конкретной КР."""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx

SYSTEM = "http://snomed.info/sct"
DEFAULT_FHIR = "https://tx.fhir.org/r4"
SUBSTANCES = "105590001"
FINDINGS = "404684003"
DISORDERS = "64572001"
PROCEDURES = "71388002"
QUALIFIERS = "362981000"

HIERARCHIES = {
    "drug": SUBSTANCES,
    "qualifier": QUALIFIERS,
    "diagnosis": DISORDERS,
    "feature": FINDINGS,
    "finding": FINDINGS,
    "procedure": PROCEDURES,
}


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        tmp = Path(f.name)
        try:
            json.dump(value, f, ensure_ascii=False, indent=1)
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class TerminologyServer:
    def __init__(self, client, cache, endpoint=DEFAULT_FHIR, version="", offline=False):
        self.client = client
        self.cache = Path(cache)
        self.endpoint = endpoint.rstrip("/")
        self.version = version
        self.offline = offline

    def get(self, url, params=None, *, html=False):
        params = params or {}
        key = json.dumps([url, params, html], sort_keys=True, ensure_ascii=False)
        file = self.cache / (hashlib.sha256(key.encode()).hexdigest() + ".json")
        if file.is_file():
            return json.loads(file.read_text(encoding="utf-8"))
        if self.offline:
            raise ValueError("offline_cache_miss")
        for attempt in range(3):
            try:
                response = self.client.get(url, params=params, headers={
                    "Accept": "text/html" if html else "application/fhir+json"})
                if response.status_code in (429, 502, 503, 504) and attempt < 2:
                    time.sleep(1 + 2 * attempt)
                    continue
                response.raise_for_status()
                result = response.text if html else response.json()
                if isinstance(result, dict) and result.get("resourceType") == "OperationOutcome":
                    raise ValueError("FHIR OperationOutcome")
                atomic_json(file, result)
                return result
            except httpx.TransportError:
                if attempt == 2:
                    raise
                time.sleep(1 + attempt)

    def search(self, query, kind, *, count=15):
        hierarchy = HIERARCHIES.get(kind)
        subset = SYSTEM + "?fhir_vs" + ("=isa/" + hierarchy if hierarchy else "")
        params = {"url": subset, "filter": query, "count": count, "activeOnly": "true",
                  "includeDesignations": "true", "_format": "json"}
        if self.version:
            params["system-version"] = SYSTEM + "|" + self.version
        response = self.get(self.endpoint + "/ValueSet/$expand", params)
        if "expansion" not in response:
            raise ValueError("FHIR response has no expansion")
        exp = response["expansion"]
        version = next((p["valueUri"].split("|")[-1] for p in exp.get("parameter", [])
                        if p.get("name") == "used-codesystem" and p.get("valueUri", "").startswith(SYSTEM + "|")), "")
        if self.version and version and version != self.version:
            raise ValueError("expansion returned a different SNOMED edition")
        items = []
        for c in exp.get("contains", []):
            if c.get("system") == SYSTEM and not c.get("inactive") and re.fullmatch(r"[0-9]+", c.get("code", "")):
                items.append({"code": c["code"], "display": c["display"],
                              "names": sorted({d["value"] for d in c.get("designation", []) if d.get("value")})})
        return {"query": query, "value_set": subset, "version": version or self.version,
                "total": exp.get("total"), "candidates": items}

    def verify(self, code, version):
        params = {"system": SYSTEM, "code": code, "property": "inactive", "_format": "json"}
        if version:
            params["version"] = version
        response = self.get(self.endpoint + "/CodeSystem/$lookup", params)
        fields = response.get("parameter", [])
        display = next((p.get("valueString") for p in fields if p.get("name") == "display"), None)
        release = next((p.get("valueString") for p in fields if p.get("name") == "version"), None)
        active = any(any(x.get("valueCode") == "inactive" for x in p.get("part", [])) and
                     any(x.get("name") == "value" and x.get("valueBoolean") is False for x in p["part"])
                     for p in fields if p.get("name") == "property")
        if not display or not active or not release or (version and release != version):
            raise ValueError("lookup did not confirm an active code in the requested edition")
        return {"code": code, "display": display, "version": release}
