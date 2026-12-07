"""Эталонный профиль КР 295_4 «Мигрень» (взрослые): таблицы диагностики и привязки примера."""
from __future__ import annotations

from datetime import date
import re
from typing import Literal

from ..conditions import Observations, normalize_facts
from ..models import (
    Branch, Condition, CriterionCount, DiagnosticOutcome, Document, Expr, Forest, Junction,
    Negation, Node, ObservationCollection, ObservationCount, ScenarioTree, SourcedCriterion,
    Variable, VarValue, Vocabulary,
)
from ..rdf_terms import ATTACK, CR, PATIENT, QUDT, SCT, local
from .migraine_tables import compile_tables, rows

SOURCE = "https://cr.minzdrav.gov.ru/preview-cr/295_4"
ICHD = "https://ichd-3.org/"
MIGRAINE = ICHD + "1-migraine/"
MOH = ICHD + "8-headache-attributed-to-a-substance-or-its-withdrawal/8-2-medication-overuse-headache-moh/"
NONOPIOID = "8-2-3-simple-analgesic-overuse-headache/"
NSAID = NONOPIOID + "8-2-3-2-acetylsalicylic-acid-overuse-headache/"
SNOMED = "http://snomed.info/id/"
UNIT = "http://qudt.org/vocab/unit/"
PAGES = {"3а": 16, "3б": 17, "3в": 18, "4а": 19, "4б": 20}

MONTH = CR["var/month"]
DAY = CR["var/day"]
AURA = CR["var/aura"]
USE = CR["var/use"]

COLLECTIONS = {
    "dx_attacks": (PATIENT, CR.hasAttack, ATTACK, CR.AttackEpisode),
    "dx_aura_symptoms": (ATTACK, CR.hasAuraObservation, AURA, CR.AuraObservation),
    "dx_months": (PATIENT, CR.hasDiaryMonth, MONTH, CR.DiaryMonth),
    "dx_latest_month": (PATIENT, CR.hasLatestMonth, MONTH, CR.DiaryMonth),
    "dx_headache_days": (MONTH, CR.hasHeadacheDay, DAY, CR.HeadacheDay),
    "dx_medication_use": (PATIENT, CR.hasMedicationUse, USE, CR.MedicationUse),
}
SYMPTOMS = {
    "nausea": "422587007", "vomiting": "249497008", "photophobia": "409668002",
    "phonophobia": "313387002", "unilateral": "162300006", "pulsating": "162308004",
}
NUMERIC = {
    "duration_hours": (CR.durationHours, QUDT.HR),
    "aura_spread_minutes": (CR.auraSpreadMinutes, QUDT.MIN),
    "aura_duration_minutes": (CR.auraDurationMinutes, QUDT.MIN),
    "headache_after_aura_minutes": (CR.headacheAfterAuraMinutes, QUDT.MIN),
    "use_days_per_month": (CR.useDaysPerMonth, None),
    "use_duration_months": (CR.useDurationMonths, None),
}
INTENSITY = {"mild": SCT["255604002"], "moderate": SCT["6736007"], "severe": SCT["24484000"]}
CARDIO = {"ischemic_heart_disease": SCT["414545008"], "peripheral_occlusive_disease": SCT["399957001"]}
ICD10 = {"1.1": "G43.0", "1.2": "G43.1", "1.3": "G43.3", "8.2": "G44.4"}
DRUG = {
    "суматриптан": SCT["395892000"], "ибупрофен": SCT["387207008"],
    "парацетамол": SCT["387517004"], "ацетилсалициловая кислота": SCT["387458008"],
}

CRITERION_EXCERPTS = {
    "3а.A": "По меньшей мере 5 приступов, отвечающих критериям В - D.",
    "3а.B": "Продолжительность приступов 4 - 72 часа (без лечения или при отсутствии эффекта от лечения)",
    "3а.C": "ГБ имеет как минимум 2 из следующих четырёх характеристик:",
    "3а.D": "фотофобия и фонофобия",
    "3а.E": "ГБ не соответствует в большей степени другому диагнозу из МКГБ-3",
    "3б.A": "По меньшей мере 2 приступа, отвечающих критериям В и С",
    "3б.B": "Один или более из следующих полностью обратимых симптомов ауры:",
    "3б.C": "По меньшей мере три из следующих шести характеристик:",
    "3б.C.1": "как минимум один симптом ауры постепенно нарастает в течение >5 минут",
    "3б.C.2": "два или более симптома возникают последовательно",
    "3б.C.3": "каждый из отдельно взятых симптомов длится 5-60 минут",
    "3б.C.4": "как минимум один из симптомов ауры является односторонним",
    "3б.C.5": "как минимум один из симптомов ауры является позитивным",
    "3б.C.6": "в течение 60 минут после ауры или во время нее возникает ГБ",
    "3б.D": "ГБ не соответствует в большей степени другому диагнозу из МКГБ-3",
    "3в.A": "≥ 15 дней в месяц на протяжении ≥ 3 месяцев",
    "3в.B": "Возникает у пациента, который имел в анамнезе не менее 5 приступов",
    "3в.C": "Возникновение ГБ ≥ 8 дней в месяц в течение 3 месяцев",
    "3в.D": "ГБ не соответствует в большей степени другому диагнозу из МКГБ-3",
    "4а.A": "ГБ, возникающая > 15 дней в месяц у пациента, исходно имеющего первичную ГБ",
    "4а.B": "Регулярное злоупотребление на протяжении более чем 3 месяцев",
    "4а.C": "ГБ не соответствует в большей степени другому диагнозу из МКГБ-3",
    "4б.8.2.2": "рецепторов (триптанов) ≥ 10 дней в месяц",
}
SNOMED_DIAGNOSES = {
    "1.1": "56097005",
    "1.2": "4473006",
    "1.3": "427419006",
    "8.2": "698803006",
}
SNOMED_INTENSITY = {"mild": "255604002", "moderate": "6736007", "severe": "24484000"}
SNOMED_DRUG_GROUPS = {
    "ergotamine": "395975005",
    "nonopioids": "373216001",
    "paracetamol": "387517004",
    "nsaids": "372665008",
    "aspirin": "387458008",
}

DRUGS = (
    ("8.2.1", "ergotamine", 10, "Эрготамин", "8-2-1-ergotamine-overuse-headache/"),
    ("8.2.2", "triptans", 10, "Триптаны", "8-2-2-triptan-overuse-headache/"),
    ("8.2.3", "nonopioids", 15, "Неопиоидные анальгетики", NONOPIOID),
    ("8.2.3.1", "paracetamol", 15, "Парацетамол", NONOPIOID + "8-2-3-1-paracetamol-acetaminophen-overuse-headache/"),
    ("8.2.3.2", "nsaids", 15, "НПВП", NSAID),
    ("8.2.3.2.1", "aspirin", 15, "Ацетилсалициловая кислота", NSAID + "8-2-3-2-1-acetylsalicylic-acid-overuse-headache/"),
    ("8.2.3.3", "other_nonopioids", 15, "Другие анальгетики и антипиретики",
     NONOPIOID + "8-2-3-3-other-non-steroidal-anti-inflammatory-drug-nsaid-overuse-headache/"),
    ("8.2.4", "opioids", 10, "Опиоиды", "8-2-4-opioid-overuse-headache/"),
    ("8.2.5", "combinations", 10, "Комбинированные анальгетики", "8-2-5-combination-analgesic-overuse-headache/"),
    ("8.2.6", "multiple_known", 10, "Несколько классов без отдельного избыточного применения",
     "8-2-6-medication-overuse-headache-attributed-to-multiple-drug-classes-not-individually-overused/"),
    ("8.2.7", "multiple_unverified", 10, "Несколько классов с неуточнённым приёмом",
     "8-2-7-medication-overuse-headache-attributed-to-unverified-overuse-of-multiple-drug-classes/"),
    ("8.2.8", "other_drugs", 10, "Другие препараты", "8-2-8-medication-overuse-headache-attributed-to-other-medication/"),
)


def migraine_terms(vocab: Vocabulary, base_terms: dict | None = None) -> dict:
    """Формирует словарь привязок для эталонного профиля КР «Мигрень» 295_4 поверх общего словаря."""
    terms = dict(base_terms or {})
    for col_name, (subj, pred, var_uri, cls_uri) in COLLECTIONS.items():
        terms.setdefault(
            f"collection/{col_name}",
            {
                "kind": "collection",
                "subject": str(CR["var/current"] if col_name in {"dx_aura_symptoms", "dx_headache_days"} else subj),
                "predicate": str(pred),
                "variable": str(var_uri),
                "range": str(cls_uri),
            },
        )
    for name, sctid in DRUG.items():
        terms.setdefault(f"drug/{name}", {"kind": "drug", "label": name, "uri": str(sctid), "origin": "existing_binding"})
    for code, icd in ICD10.items():
        terms.setdefault(f"diagnosis/{code}", {"kind": "diagnosis", "label": code, "icd10_code": icd,
                                               "uri": str(SCT[SNOMED_DIAGNOSES[code]]) if code in SNOMED_DIAGNOSES else ""})
        if entry := terms.get(f"diagnosis/{code}"):
            entry.setdefault("icd10_code", icd)
    for var in vocab.variables:
        key = f"feature/{var.name}"
        short = var.name.removeprefix("dx_")
        if short in SYMPTOMS and var.type == "bool":
            terms.setdefault(key, {"kind": "feature", "subject": str(CR["var/current"]),
                                   "predicate": str(CR.hasSymptom), "object": str(SCT[SYMPTOMS[short]]),
                                   "uri": str(SCT[SYMPTOMS[short]]), "type": "bool"})
        elif short in NUMERIC:
            pred, unit = NUMERIC[short]
            entry = {"kind": "feature", "subject": str(CR["var/current"]), "predicate": str(pred), "type": var.type}
            terms.setdefault(key, entry)
            if unit and var.unit:
                terms.setdefault(f"unit/{var.unit}", {"kind": "unit", "uri": str(unit)})
        elif short in {"intensity", "pain_intensity"}:
            terms.setdefault(key, {"kind": "feature", "subject": str(CR["var/current"]),
                                   "predicate": str(CR.painIntensity), "type": var.type})
            for code, uri in INTENSITY.items():
                terms.setdefault(f"value/{var.name}/{code}", {"kind": "value", "uri": str(uri)})
        elif var.name == "attack_severity":
            terms.setdefault(key, {"kind": "feature", "subject": str(ATTACK),
                                   "predicate": str(CR.attackSeverity), "type": var.type})
            for code, uri in INTENSITY.items():
                terms.setdefault(f"value/{var.name}/{code}", {"kind": "value", "uri": str(uri)})
        elif var.name == "acute_therapy_experience":
            terms.setdefault(key, {"kind": "feature", "subject": str(ATTACK),
                                   "predicate": str(CR.priorTreatmentResult), "type": var.type})
            terms.setdefault(f"value/{var.name}/nsaid_analgesics_ineffective",
                             {"kind": "value", "uri": str(CR.analgesicsAndNsaidsIneffective)})
        elif var.name == "cardiovascular_conditions":
            terms.setdefault(key, {"kind": "feature", "subject": str(PATIENT),
                                   "predicate": str(CR.hasCondition), "type": var.type})
            for code, uri in CARDIO.items():
                terms.setdefault(f"value/{var.name}/{code}", {"kind": "value", "uri": str(uri)})
        elif var.name == "migraine_subtype":
            terms.setdefault(key, {"kind": "feature", "subject": str(PATIENT),
                                   "predicate": str(CR.migraineSubtype), "type": var.type})
            for code, sctid in (("with_brainstem_aura", "83351003"), ("without_aura", "56097005"), ("with_aura", "4473006")):
                terms.setdefault(f"value/{var.name}/{code}", {"kind": "value", "uri": str(SCT[sctid])})
    return terms


def _snomed(sctid: str | None) -> str | None:
    return SNOMED + sctid if sctid else None


def _bool(name: str, label: str, sctid: str | None = None) -> Variable:
    return Variable(name=name, label=label, type="bool", ontology_uri=_snomed(sctid))


def _number(name: str, label: str, unit: str, term: str | None = None) -> Variable:
    return Variable(name=name, label=label, type="number", unit=unit, unit_uri=UNIT + term if term else None)


def _enum(
    name: str, label: str, values: tuple[tuple[str, str], ...], concepts: dict[str, str] | None = None,
) -> Variable:
    concepts = concepts or {}
    return Variable(name=name, label=label, type="enum", values=[
        VarValue(code=code, label=text, ontology_uri=_snomed(concepts.get(code))) for code, text in values
    ])


PROFILE_VOCABULARY = Vocabulary(
    collections=[
        ObservationCollection(name="dx_attacks", label="Отдельные приступы в анамнезе",
                              definition="Один идентификатор соответствует одному приступу."),
        ObservationCollection(name="dx_aura_symptoms", label="Симптомы ауры одного приступа или дня"),
        ObservationCollection(name="dx_months", label="Последовательные месяцы дневника головной боли"),
        ObservationCollection(name="dx_headache_days", label="Различные дни с головной болью в одном месяце"),
        ObservationCollection(name="dx_latest_month", label="Последний месяц предоставленного дневника"),
        ObservationCollection(name="dx_medication_use", label="Периоды регулярного приёма препаратов",
                              definition="Минимальное число различных дней приёма в месяц в указанном непрерывном периоде."),
    ],
    variables=[
        _number("dx_duration_hours", "Длительность приступа без эффективного лечения", "ч", "HR"),
        _bool("dx_unilateral", "Односторонняя локализация боли", "162300006"),
        _bool("dx_pulsating", "Пульсирующая головная боль", "162308004"),
        _enum("dx_intensity", "Интенсивность боли",
              (("mild", "Лёгкая"), ("moderate", "Средняя"), ("severe", "Выраженная")), SNOMED_INTENSITY),
        _bool("dx_activity_aggravates", "Обычная физическая активность усиливает боль"),
        _bool("dx_activity_avoided", "Из-за боли пациент избегает обычной активности"),
        _bool("dx_nausea", "Тошнота во время головной боли", "422587007"),
        _bool("dx_vomiting", "Рвота во время головной боли", "249497008"),
        _bool("dx_photophobia", "Фотофобия во время головной боли", "409668002"),
        _bool("dx_phonophobia", "Фонофобия во время головной боли", "313387002"),
        _enum("dx_aura_kind", "Тип симптома ауры", (
            ("visual", "Зрительный"), ("sensory", "Сенсорный"), ("speech_language", "Речь или язык"),
            ("aphasia", "Афазия"), ("motor", "Двигательный"), ("brainstem", "Стволовой"), ("retinal", "Ретинальный"),
        ), {"aphasia": "87486003"}),
        _bool("dx_aura_reversible", "Полная обратимость симптома ауры"),
        _number("dx_aura_spread_minutes", "Время постепенного нарастания симптома ауры", "мин", "MIN"),
        _number("dx_aura_duration_minutes", "Длительность отдельного симптома ауры", "мин", "MIN"),
        _bool("dx_aura_unilateral", "Односторонний симптом ауры"),
        _bool("dx_aura_positive", "Позитивный симптом ауры"),
        _bool("dx_aura_succession", "Два или более симптома ауры возникают последовательно"),
        _bool("dx_headache_with_aura", "Головная боль возникает во время ауры", "25064002"),
        _bool("dx_headache_occurred", "Головная боль возникла", "25064002"),
        _number("dx_headache_after_aura_minutes", "Интервал от окончания ауры до головной боли", "мин", "MIN"),
        _bool("dx_believed_migraine_at_onset", "В начале дня пациент счёл боль мигренью"),
        _bool("dx_relieved_by_triptan_or_ergot", "Боль облегчилась после триптана или эрготамина"),
        _bool("dx_preexisting_primary_headache", "Первичная головная боль существовала до избыточного приёма"),
        _bool("dx_other_explains_1_1", "Другой диагноз лучше объясняет случай при проверке 1.1"),
        _bool("dx_other_explains_1_2", "Другой диагноз лучше объясняет случай при проверке 1.2"),
        _bool("dx_other_explains_1_3", "Другой диагноз лучше объясняет случай при проверке 1.3"),
        _bool("dx_other_explains_8_2", "Другой диагноз лучше объясняет случай при проверке 8.2"),
        _enum("dx_drug_group", "Категория приёма препарата",
              tuple((group, label) for _, group, _, label, _ in DRUGS), SNOMED_DRUG_GROUPS),
        _number("dx_use_days_per_month", "Минимальное число разных дней с приёмом за месяц", "дней в месяц"),
        _number("dx_use_duration_months", "Длительность непрерывного периода регулярного приёма", "мес"),
        _bool("dx_ongoing_attack", "Приступ продолжается в момент оценки"),
        _bool("dx_prevention_indicated", "Показания к профилактике установлены в общей схеме"),
        _bool("dx_found_migraine", "Выполнены критерии одной из форм мигрени"),
        _bool("dx_found_chronic", "Выполнены критерии хронической мигрени"),
        _bool("dx_found_moh", "Выполнены общие критерии ЛИГБ"),
    ],
)

_PAIN_FACTS = {
    "dx_unilateral", "dx_pulsating", "dx_intensity", "dx_activity_aggravates", "dx_activity_avoided",
    "dx_nausea", "dx_vomiting", "dx_photophobia", "dx_phonophobia",
}
_AURA_TIMING = {
    "dx_aura_symptoms", "dx_aura_succession", "dx_headache_with_aura", "dx_headache_occurred",
    "dx_headache_after_aura_minutes",
}
_FIELDS_BY_SCOPE = {
    "случай": {
        "dx_attacks", "dx_months", "dx_medication_use", "dx_preexisting_primary_headache", "dx_other_explains_1_1",
        "dx_other_explains_1_2", "dx_other_explains_1_3", "dx_other_explains_8_2",
        "dx_ongoing_attack", "dx_prevention_indicated",
    },
    "dx_attacks": _PAIN_FACTS | _AURA_TIMING | {"dx_duration_hours"},
    "dx_headache_days": _PAIN_FACTS | _AURA_TIMING | {"dx_believed_migraine_at_onset", "dx_relieved_by_triptan_or_ergot"},
    "dx_months": {"dx_headache_days"},
    "dx_aura_symptoms": {
        "dx_aura_kind", "dx_aura_reversible", "dx_aura_spread_minutes", "dx_aura_duration_minutes",
        "dx_aura_unilateral", "dx_aura_positive",
    },
    "dx_medication_use": {"dx_drug_group", "dx_use_days_per_month", "dx_use_duration_months"},
}


def _and(*operands: Condition) -> Junction:
    return Junction(kind="and", operands=list(operands))


def _or(*operands: Condition) -> Junction:
    return Junction(kind="or", operands=list(operands))


def _not(operand: Condition) -> Negation:
    return Negation(kind="not", operand=operand)


def _yes(name: str) -> Expr:
    return Expr(var=name, op="is_true")


def _records(name: str, minimum: int, where: Condition | None = None, *, consecutive: bool = False) -> ObservationCount:
    return ObservationCount(kind="observations", collection=name, min_count=minimum, where=where, consecutive=consecutive)


def _criterion(code: str, label: str, operand: Condition) -> SourcedCriterion:
    page = 21 if code in {"4б.8.2.6", "4б.8.2.7", "4б.8.2.8"} else PAGES[code.split(".", 1)[0]]
    return SourcedCriterion(kind="criterion", code=code, label=label, operand=operand, source_uri=SOURCE, page=page,
                            source_quote=CRITERION_EXCERPTS.get(code, ""))


def _pain_criteria() -> tuple[Condition, Condition, Condition]:
    duration = _criterion("3а.B", "Длительность от 4 до 72 часов без эффективного лечения", _and(
        Expr(var="dx_duration_hours", op=">=", value=4),
        Expr(var="dx_duration_hours", op="<=", value=72),
    ))
    pain = _criterion("3а.C", "Две или более из четырёх характеристик боли", CriterionCount(
        kind="count", min_count=2, criteria=[
            _yes("dx_unilateral"),
            _yes("dx_pulsating"),
            Expr(var="dx_intensity", op="in", value=["moderate", "severe"]),
            _or(_yes("dx_activity_aggravates"), _yes("dx_activity_avoided")),
        ],
    ))
    associated = _criterion("3а.D", "Тошнота или рвота либо сочетание фотофобии и фонофобии", _or(
        _yes("dx_nausea"), _yes("dx_vomiting"), _and(_yes("dx_photophobia"), _yes("dx_phonophobia")),
    ))
    return duration, pain, associated


def _aura_criteria() -> Condition:
    symptoms = "dx_aura_symptoms"
    reversible = _criterion("3б.B", "Один или более полностью обратимых симптомов ауры", _records(
        symptoms, 1, _and(
            Expr(var="dx_aura_kind", op="in", value=["visual", "sensory", "speech_language", "aphasia", "motor", "brainstem", "retinal"]),
            _yes("dx_aura_reversible"),
        ),
    ))
    motor = Expr(var="dx_aura_kind", op="==", value="motor")
    duration = _and(
        Expr(var="dx_aura_duration_minutes", op=">=", value=5),
        _or(Expr(var="dx_aura_duration_minutes", op="<=", value=60),
            _and(motor, Expr(var="dx_aura_duration_minutes", op="<=", value=4320))),
    )
    features = _criterion("3б.C", "Три или более из шести характеристик ауры", CriterionCount(
        kind="count", min_count=3, criteria=[
            _criterion("3б.C.1", "Постепенное нарастание хотя бы одного симптома более 5 минут", _records(
                symptoms, 1, Expr(var="dx_aura_spread_minutes", op=">", value=5),
            )),
            _criterion("3б.C.2", "Не менее двух симптомов возникают последовательно",
                       _and(_records(symptoms, 2), _yes("dx_aura_succession"))),
            _criterion("3б.C.3", "Длительность каждого симптома с исключением для двигательных",
                       _and(_records(symptoms, 1), _not(_records(symptoms, 1, _not(duration))))),
            _criterion("3б.C.4", "Хотя бы один односторонний симптом, включая афазию", _records(
                symptoms, 1, _or(_yes("dx_aura_unilateral"), Expr(var="dx_aura_kind", op="==", value="aphasia")),
            )),
            _criterion("3б.C.5", "Хотя бы один позитивный симптом", _records(symptoms, 1, _yes("dx_aura_positive"))),
            _criterion("3б.C.6", "Боль во время ауры или в течение 60 минут после", _and(
                _yes("dx_headache_occurred"),
                _or(_yes("dx_headache_with_aura"), Expr(var="dx_headache_after_aura_minutes", op="<=", value=60)),
            )),
        ],
    ))
    return _and(reversible, features)


def _check_tree(
    code: str, label: str, uri: str, condition: Condition, checks: list[str] | None = None,
) -> ScenarioTree:
    def leaf(status: Literal["met", "not_met", "insufficient_data"], title: str) -> Node:
        return Node(type="leaf", label=title, diagnostic_outcome=DiagnosticOutcome(
            status=status, code=code, classification_uri=uri, ontology_uri=_snomed(SNOMED_DIAGNOSES.get(code)),
        ))

    return ScenarioTree(
        scenario_id="dx_" + code.replace(".", "_"), title=label, diagnostic_checks=checks or [],
        root=Node(type="decision", label=f"Выполнены ли критерии {code}?",
                  branches=[
                      Branch(label="Да", when=condition, node=leaf("met", label)),
                      Branch(label="Нет", when="else", node=leaf("not_met", "Критерии не выполнены")),
                  ],
                  on_unknown=leaf("insufficient_data", "Недостаточно данных")),
    )


def _migraine_checks() -> list[ScenarioTree]:
    duration, pain, associated = _pain_criteria()
    without_aura = _and(_not(_records("dx_aura_symptoms", 1)), duration, pain, associated)
    with_aura = _aura_criteria()
    migraine_day = _or(_and(pain, associated), with_aura,
                       _and(_yes("dx_believed_migraine_at_onset"), _yes("dx_relieved_by_triptan_or_ergot")))
    chronic_a = _criterion("3в.A", "Не менее 15 дней с головной болью в месяц",
                           _records("dx_headache_days", 15))
    chronic_c = _criterion("3в.C", "Не менее восьми дней с признаками мигрени в месяц",
                           _records("dx_headache_days", 8, migraine_day))
    return [
        _check_tree("1.1", "Мигрень без ауры", MIGRAINE + "1-1-migraine-without-aura/", _and(
            _criterion("3а.A", "Минимум пять приступов без ауры, отвечающих B–D",
                       _records("dx_attacks", 5, without_aura)),
            _criterion("3а.E", "Другой диагноз не объясняет случай лучше", _not(_yes("dx_other_explains_1_1"))),
        )),
        _check_tree("1.2", "Мигрень с аурой", MIGRAINE + "1-2-migraine-with-aura/", _and(
            _criterion("3б.A", "Минимум два приступа, отвечающих B и C", _records("dx_attacks", 2, with_aura)),
            _criterion("3б.D", "Другой диагноз не объясняет случай лучше", _not(_yes("dx_other_explains_1_2"))),
        )),
        _check_tree("1.3", "Хроническая мигрень", MIGRAINE + "1-3-chronic-migraine/", _and(
            _records("dx_months", 3, _and(chronic_a, chronic_c), consecutive=True),
            _criterion("3в.B", "Минимум пять приступов в анамнезе по критериям мигрени без ауры или с аурой",
                       _records("dx_attacks", 5, _or(without_aura, with_aura))),
            _criterion("3в.D", "Другой диагноз не объясняет случай лучше", _not(_yes("dx_other_explains_1_3"))),
        )),
    ]


def _exposure(group: str, days: int, *, general: bool) -> Condition:
    return _and(
        Expr(var="dx_drug_group", op="==", value=group),
        Expr(var="dx_use_days_per_month", op=">=", value=days),
        Expr(var="dx_use_duration_months", op=">" if general else ">=", value=3),
    )


def _medication_checks() -> list[ScenarioTree]:
    independent = [(group, days) for code, group, days, _, _ in DRUGS if code not in {"8.2.6", "8.2.7"}]
    individual_overuse = _records("dx_medication_use", 1, _or(*(
        _exposure(group, days, general=True) for group, days in independent
    )))

    def subtype(code: str, group: str, days: int) -> Condition:
        exposure = _records("dx_medication_use", 1, _exposure(group, days, general=False))
        if code == "8.2.6":
            return _and(exposure, _not(individual_overuse))
        return exposure

    subtypes = [
        _check_tree(code, f"ЛИГБ · {label}", MOH + suffix, _criterion(
            f"4б.{code}", f"{label}, от {days} дней приёма в месяц", _and(
                subtype(code, group, days),
                _records("dx_medication_use", 1, _exposure(group, days, general=True)),
            ),
        ))
        for code, group, days, label, suffix in DRUGS
    ]
    general = _check_tree("8.2", "Лекарственно-индуцированная головная боль", MOH, _and(
        _criterion("4а.A", "Первичная головная боль в анамнезе и более 15 дней с болью за месяц", _and(
            _yes("dx_preexisting_primary_headache"),
            _records("dx_latest_month", 1, _records("dx_headache_days", 16)),
        )),
        _criterion("4а.B", "Избыточный приём дольше трёх месяцев с порогом из таблицы 4б",
                   _records("dx_medication_use", 1, _or(*(
                       _exposure(group, days, general=True) for _, group, days, _, _ in DRUGS
                   )))),
        _criterion("4а.C", "Другой диагноз не объясняет случай лучше", _not(_yes("dx_other_explains_8_2"))),
    ), [tree.scenario_id for tree in subtypes])
    return [general, *subtypes]


def _result_router(scenario_ids: set[str]) -> ScenarioTree:
    review = Node(type="leaf", label="Продолжить диагностическое уточнение")
    incomplete = Node(type="leaf", label="Нужны дополнительные данные для выбора сценария")

    def decide(title: str, condition: Condition, agree: Node, otherwise: Node) -> Node:
        return Node(type="decision", label=title, on_unknown=incomplete, branches=[
            Branch(label="Да", when=condition, node=agree),
            Branch(label="Нет", when="else", node=otherwise),
        ])

    def ref(name: str) -> Node:
        return Node(type="ref", scenario_id=name)

    strategy = next((ref(name) for name in ("treatment_strategy_and_lifestyle", "nondrug_and_rehabilitation",
                                           "nonpharmacological_rehabilitation") if name in scenario_ids), review)
    routine = strategy
    if "prophylaxis" in scenario_ids:
        routine = decide("Есть показания к профилактическому сценарию?",
                         _or(_yes("dx_found_chronic"), _yes("dx_prevention_indicated")), ref("prophylaxis"), routine)
    if "acute_attack" in scenario_ids:
        routine = decide("Приступ продолжается?", _yes("dx_ongoing_attack"), ref("acute_attack"), routine)
    root = decide("Выполнены критерии мигрени?", _yes("dx_found_migraine"), routine, review)
    combined = next((name for name in ("migraine_with_moh", "medication_overuse_headache") if name in scenario_ids), None)
    if combined:
        root = decide("Сочетаются мигрень и ЛИГБ?", _and(_yes("dx_found_migraine"), _yes("dx_found_moh")), ref(combined), root)
    return ScenarioTree(scenario_id="dx_result_route", title="Маршрутизация после проверки критериев", root=root)


def matches_migraine_document(doc: Document) -> bool:
    pages = {table.id: table.page for table in doc.tables}
    return (doc.title == "Мигрень" and doc.year == "2024" and doc.age_group == "взрослые"
            and all(pages.get(table) == page for table, page in PAGES.items()))


def table_formulas(doc):
    return compile_tables(doc, SOURCE, DRUGS)


def bind_table_rules(doc, rules, formulas):
    """Заменяет диагностические правила, подтверждённые одной из таблиц 3а–4б."""
    tables = {t.id: t for t in doc.tables if t.id in PAGES}
    codes = {"3а": "1.1", "3б": "1.2", "3в": "1.3", "4а": "8.2"}

    def normalized(quote):
        quote = re.sub(r"(?<!\w)([АВСЕ])(?=\.)", lambda m: m[1].translate(str.maketrans("АВСЕ", "ABCE")), quote)
        return re.sub(r"\s+", "", quote.casefold())

    letters = {"3а": "ABCDE", "3б": "ABCD", "3в": "ABCD", "4а": "ABC"}

    def complete_evidence(table, quotes):
        criteria, _ = rows(doc, table, letters[table.id], SOURCE)
        evidence = [re.sub(r"^[a-e]\.", "", normalized(q)) for q in quotes]
        for row in criteria.values():
            body = normalized(row.quote)
            if not any(len(q) >= 12 and (q in body or body in q) for q in evidence):
                return False
        return True

    for rule in rules:
        if rule.origin != "table" or rule.action.type != "diagnosis" or rule.polarity != "recommended":
            continue
        quotes = [rule.quote, *(atom.quote for atom in rule.conditions)]
        if any(not q.strip() for q in quotes):
            continue
        sources = [t for t in tables.values() if all(normalized(q) in normalized(t.text) or
                   (t.cells and normalized(q) in normalized(" ".join(" ".join(row) for row in t.cells))) for q in quotes)]
        if len(sources) != 1:
            continue
        table = sources[0]
        if table.id == "4б":
            match = re.search(r"(?<![\d.])(8\.2(?:\.\d+)+)(?![\d.])", rule.action.text)
            if not match or match[1] not in formulas:
                continue
            subtype = formulas[match[1]]
            if normalized(rule.quote) not in normalized(subtype.source_quote):
                continue
            formula = _and(formulas["8.2"], subtype)
        else:
            if not complete_evidence(table, quotes):
                continue
            formula = formulas[codes[table.id]]
        rule.condition_formula = formula
        rule.condition_exprs = []
        rule.page = table.page if table.id != "4б" else subtype.page


def profile_vocabulary(vocab):
    if ({v.name for v in vocab.variables} & {c.name for c in PROFILE_VOCABULARY.collections}
            or {c.name for c in vocab.collections} & {v.name for v in PROFILE_VOCABULARY.variables}):
        raise ValueError("Имена признаков и коллекций диагностического профиля пересекаются")

    def merge(existing, expected):
        known = {v.name: v for v in existing}
        for var in expected:
            if var.name in known and known[var.name] != var:
                raise ValueError(f"Имя признака диагностического профиля уже занято: {var.name}")
            known[var.name] = var
        return list(known.values())

    return Vocabulary(variables=merge(vocab.variables, PROFILE_VOCABULARY.variables),
                      collections=merge(vocab.collections, PROFILE_VOCABULARY.collections))


def integrate_migraine(forest: Forest, vocab: Vocabulary, *, formulas=None) -> tuple[Forest, Vocabulary]:
    """Связывает формулы КР 295_4 с диагностикой и реальными сценариями сохранённого леса."""
    existing = {tree.scenario_id: tree for tree in forest.trees}
    if formulas is None:
        checks = [*_migraine_checks(), *_medication_checks()]
    else:
        subtypes = [_check_tree(code, f"ЛИГБ · {label}", MOH + suffix, formulas[code])
                    for code, _, _, label, suffix in DRUGS]
        checks = [_check_tree(code, label, MIGRAINE + slug, formulas[code]) for code, label, slug in (
            ("1.1", "Мигрень без ауры", "1-1-migraine-without-aura/"),
            ("1.2", "Мигрень с аурой", "1-2-migraine-with-aura/"),
            ("1.3", "Хроническая мигрень", "1-3-chronic-migraine/"))]
        checks.extend([_check_tree("8.2", "Лекарственно-индуцированная головная боль", MOH, formulas["8.2"],
                                  [t.scenario_id for t in subtypes]), *subtypes])
    profile_ids = {tree.scenario_id for tree in checks} | {"dx_result_route"}
    profile_fields = {item.name for item in [*PROFILE_VOCABULARY.variables, *PROFILE_VOCABULARY.collections]}
    entry = existing.get("diagnosis")
    if entry and entry.result_router == "dx_result_route":
        existing = {name: tree for name, tree in existing.items() if name not in profile_ids}
        vocab = Vocabulary(
            variables=[item for item in vocab.variables if item.name not in profile_fields],
            collections=[item for item in vocab.collections if item.name not in profile_fields],
        )
    router = _result_router(set(existing))
    if profile_ids.intersection(existing):
        raise ValueError("Идентификаторы диагностического профиля уже заняты")
    entry = entry or ScenarioTree(
        scenario_id="diagnosis", title="Диагностика", root=Node(type="action", label="Проверка диагностических таблиц"),
    )
    entry = entry.model_copy(update={
        "diagnostic_checks": ["dx_1_1", "dx_1_2", "dx_1_3", "dx_8_2"],
        "result_router": router.scenario_id,
    })
    existing[entry.scenario_id] = entry
    return (
        forest.model_copy(update={"trees": [*existing.values(), *checks, router]}),
        profile_vocabulary(vocab),
    )


def prepare_migraine_facts(raw: dict) -> dict:
    """Проверяет идентификаторы дневника и строит ссылку на его последний месяц."""
    reserved = {"dx_latest_month", "dx_found_migraine", "dx_found_chronic", "dx_found_moh"}
    if reserved.intersection(raw):
        raise ValueError("Последний месяц и результаты диагностики вычисляются из входных наблюдений")
    facts = normalize_facts(raw, PROFILE_VOCABULARY)
    _validate_scope(facts, "случай", "случай")
    months = facts.get("dx_months")
    if months is not None:
        try:
            dates = [date.fromisoformat(f"{key}-01") for key in months.rows]
        except ValueError as error:
            raise ValueError("Идентификаторы dx_months должны иметь формат ГГГГ-ММ") from error
        if [item.strftime("%Y-%m") for item in dates] != list(months.rows):
            raise ValueError("Идентификаторы dx_months должны иметь формат ГГГГ-ММ")
        ordinals = [item.year * 12 + item.month for item in dates]
        for earlier, later in zip(ordinals, ordinals[1:]):
            if later != earlier + 1:
                raise ValueError("Месяцы дневника должны быть последовательными и идти от раннего к позднему")
        for month, row in months.rows.items():
            days = row.get("dx_headache_days")
            if days is None:
                continue
            for identifier in days.rows:
                try:
                    day = date.fromisoformat(identifier)
                except ValueError as error:
                    raise ValueError(f"{month}: ожидаются даты головной боли в формате ГГГГ-ММ-ДД") from error
                if day.isoformat() != identifier or not identifier.startswith(month + "-"):
                    raise ValueError(f"{identifier}: день головной боли должен относиться к месяцу {month}")
        if months.rows:
            latest = next(reversed(months.rows))
            facts["dx_latest_month"] = Observations({latest: months.rows[latest]}, True)
        elif months.complete:
            facts["dx_latest_month"] = Observations({}, True)
    return facts


def _validate_scope(facts: dict, scope: str, path: str) -> None:
    unexpected = facts.keys() - _FIELDS_BY_SCOPE[scope]
    if unexpected:
        raise ValueError(f"{path}: признак {min(unexpected)} задан вне своей коллекции")
    for key, value in facts.items():
        if isinstance(value, Observations):
            for identifier, row in value.rows.items():
                _validate_scope(row, key, f"{path}/{key}/{identifier}")
        elif PROFILE_VOCABULARY.get(key).type == "number":
            if value < 0:
                raise ValueError(f"{path}/{key}: требуется неотрицательное значение")
            if key == "dx_use_days_per_month" and (value > 31 or value != int(value)):
                raise ValueError(f"{path}/{key}: требуется целое число от 0 до 31")
    if scope in {"dx_attacks", "dx_headache_days"}:
        has_timing = facts.get("dx_headache_with_aura") is True or "dx_headache_after_aura_minutes" in facts
        if has_timing:
            if facts.get("dx_headache_occurred") is False:
                raise ValueError(f"{path}: время головной боли противоречит зафиксированному отсутствию боли")
            facts["dx_headache_occurred"] = True
