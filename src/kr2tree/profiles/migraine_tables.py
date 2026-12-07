"""Compile the criterion language in the diagnostic tables of guideline 295_4.

The vocabulary binds phrases to observations. Numbered lists, connectives,
thresholds and references are read from the source, before RDF compilation.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..models import CriterionCount, Document, Expr, Junction, Negation, ObservationCount, SourcedCriterion, Table


def group(kind, operands):
    items = list(operands)
    return items[0] if len(items) == 1 else Junction(kind=kind, operands=items)


def both(*items):
    return group("and", items)


def either(*items):
    return group("or", items)


def yes(var):
    return Expr(var="dx_" + var, op="is_true")


def compare(var, op, value):
    return Expr(var="dx_" + var, op=op, value=value)


def records(collection, minimum, where=None, *, consecutive=False):
    return ObservationCount(kind="observations", collection="dx_" + collection, min_count=minimum,
                            where=where, consecutive=consecutive)


def neg(condition):
    return Negation(kind="not", operand=condition)


LETTERS = str.maketrans("АВСЕ", "ABCE")
DASH = r"[-–—−]"
NUMBERS = {"один": 1, "одним": 1, "два": 2, "две": 2, "три": 3, "трех": 3,
           "четырех": 4, "пять": 5, "шести": 6}
NUM = r"(?:[0-9]+|" + "|".join(NUMBERS) + ")"


def number(text):
    return int(text) if text.isdigit() else NUMBERS[text]


@dataclass(frozen=True)
class Row:
    code: str
    quote: str
    page: int
    uri: str

    def wrap(self, operand):
        return SourcedCriterion(kind="criterion", code=self.code, label=self.quote.split(":")[0],
                                page=self.page, source_uri=self.uri, source_quote=self.quote, operand=operand)

    def match(self, pattern):
        value = self.quote.casefold().replace("ё", "е").strip(" .")
        match = re.fullmatch(pattern, value)
        if not match:
            raise ValueError(f"Таблица {self.code}: неизвестная формулировка «{self.quote}»")
        return match.groups()

    def numbered(self):
        header, sep, body = self.quote.partition(":")
        parts = re.split(r"(?<!\S)([0-9]+)[.)]\s*", body)
        if not sep or parts[0].strip() or parts[1::2] != [str(i + 1) for i in range(len(parts[1::2]))] or len(parts) < 3:
            raise ValueError(f"Таблица {self.code}: нарушена нумерация списка")
        return Row(self.code, header, self.page, self.uri), [
            Row(f"{self.code}.{n}", text.strip(), self.page, self.uri)
            for n, text in zip(parts[1::2], parts[2::2])]


def rows(doc: Document, table: Table, letters: str, uri: str):
    main, _, notes = table.text.partition("Примечания:")
    if table.cells:
        main = " ".join(" ".join(cell.split()) for row in table.cells for cell in row if cell)
        notes = table.notes.removeprefix("Примечания:").strip() or notes
    markers = [m for m in re.finditer(r"(?<!\S)([A-EАВСЕ])\.\s+", main)
               if not re.search(r"(?:[-–—−]| и)\s*$", main[:m.start()])]
    if "".join(m[1].translate(LETTERS) for m in markers) != letters:
        raise ValueError(f"Таблица {table.id}: ожидались строки {letters}")
    result = {}
    for i, (letter, mark) in enumerate(zip(letters, markers)):
        stop = markers[i + 1].start() if i + 1 < len(markers) else len(main)
        quote = main[mark.end():stop].strip(" \t\n\r\uf0b7")
        page = table.page if table.cells else doc.page_of(table.start + mark.start())
        result[letter] = Row(table.id + "." + letter, quote, page, uri)
    return result, notes.strip()


def threshold(minimum, items, code):
    if not 1 <= minimum <= len(items):
        raise ValueError(f"Таблица {code}: порог {minimum} вне списка")
    if minimum == 1:
        return group("or", items)
    return CriterionCount(kind="count", min_count=minimum, criteria=items)


def listed(row, header_pattern, atom):
    header, parts = row.numbered()
    minimum, *size = header.match(header_pattern)
    if size and number(size[0]) != len(parts):
        raise ValueError(f"Таблица {row.code}: длина списка расходится с заголовком")
    return row.wrap(threshold(number(minimum), [atom(item) for item in parts], row.code))


PAIN = {
    "односторонняя локализация": "unilateral", "пульсирующий характер": "pulsating",
    "тошнота": "nausea", "рвота": "vomiting", "фотофобия": "photophobia", "фонофобия": "phonophobia",
    "гб усиливается от обычной физической активности": "activity_aggravates",
    "требует прекращения обычной физической активности": "activity_avoided",
}


def pain_item(row):
    text = row.quote.casefold().removesuffix(" (например, ходьба или подъём по лестнице)").strip(" .")
    intensity = re.fullmatch(r"(слабая|средняя|выраженная) или (слабая|средняя|выраженная) интенсивност[ьи] боли", text)
    if intensity:
        levels = {"слабая": "mild", "средняя": "moderate", "выраженная": "severe"}
        return compare("intensity", "in", [levels[v] for v in intensity.groups()])
    try:
        # И binds within a single alternative. A numbered item counts once.
        return group("or", [group("and", [yes(PAIN[x]) for x in alt.split(" и ")])
                            for alt in re.split(r" (?:и/или|или|либо) ", text)])
    except KeyError as exc:
        raise ValueError(f"Таблица {row.code}: неизвестный признак «{exc.args[0]}»") from exc


def references(text, criteria, code):
    text = text.upper().translate(LETTERS)
    interval = re.fullmatch(rf"([A-E])\s*{DASH}\s*([A-E])", text)
    if interval:
        keys = [chr(i) for i in range(ord(interval[1]), ord(interval[2]) + 1)]
    else:
        keys = re.split(r"\s+И\s+", text)
    if not keys or any(k not in criteria for k in keys):
        raise ValueError(f"Таблица {code}: неизвестная ссылка «{text}»")
    return group("and", [criteria[k] for k in keys])


def attacks(row, criteria, extra=None):
    count, refs = row.match(rf"по меньшей мере ({NUM}) приступ\w*, отвечающих критериям (.+)")
    condition = references(refs, criteria, row.code)
    if extra is not None:
        condition = both(extra, condition)
    return row.wrap(records("attacks", number(count), condition))


def exclusion(row, dx):
    row.match(r"гб не соответствует в большей степени другому диагнозу из мкгб-3")
    return row.wrap(neg(yes("other_explains_" + dx)))


def pain_table(doc, table, uri):
    r, notes = rows(doc, table, "ABCDE", uri)
    if notes:
        raise ValueError(f"Таблица {table.id}: неизвестное примечание")
    low, high = r["B"].match(rf"продолжительность приступов (\d+)\s*{DASH}\s*(\d+) часа "
                             r"\(без лечения или при отсутствии эффекта от лечения\)")
    if int(low) > int(high):
        raise ValueError(f"Таблица {table.id}: обратный интервал длительности")
    criteria = {
        "B": r["B"].wrap(both(compare("duration_hours", ">=", int(low)), compare("duration_hours", "<=", int(high)))),
        "C": listed(r["C"], rf"гб имеет как минимум ({NUM}) из следующих ({NUM}) характеристик", pain_item),
        "D": listed(r["D"], rf"гб сопровождается как минимум ({NUM}) и[зх] следующих симптомов", pain_item),
    }
    # Absence of aura is an additional constraint of the reference profile.
    no_aura = neg(records("aura_symptoms", 1))
    return criteria, both(attacks(r["A"], criteria, no_aura), exclusion(r["E"], "1_1"))


AURA_TYPES = {"зрительные": ["visual"], "сенсорные": ["sensory"], "речевые и/или связанные с языком": ["speech_language", "aphasia"],
              "двигательные": ["motor"], "стволовые": ["brainstem"], "ретинальные": ["retinal"]}


def aura_table(doc, table, uri):
    r, notes = rows(doc, table, "ABCD", uri)
    note = Row(table.id + ".notes", notes, table.page, uri)
    motor_hours, = note.match(
        r"¹ - при возникновении 3 симптомов во время ауры допустимая максимальная продолжительность 180 минут\. "
        r"моторные симптомы могут длиться до (\d+) часов; 2 - афазия всегда рассматривается как односторонний симптом; "
        r"возможно развитие дизартрии; 3 - осцилляции и ощущение покалывания рассматриваются как позитивные симптомы ауры \[8\]")
    header, items = r["B"].numbered()
    minimum, = header.match(rf"({NUM}) или более из следующих полностью обратимых симптомов ауры")
    try:
        types = [code for row in items for code in AURA_TYPES[row.quote.casefold()]]
    except KeyError as exc:
        raise ValueError(f"Таблица {table.id}.B: неизвестный тип ауры {exc}") from exc
    rev = r["B"].wrap(records("aura_symptoms", number(minimum), both(compare("aura_kind", "in", types), yes("aura_reversible"))))

    def feature(row):
        text = row.quote.casefold()
        if "постепенно нарастает" in text:
            op, minutes = row.match(r"как минимум один симптом ауры постепенно нарастает в течение\s*([>≥])\s*(\d+) минут")
            expr = records("aura_symptoms", 1, compare("aura_spread_minutes", {">": ">", "≥": ">="}[op], int(minutes)))
        elif "последовательно" in text:
            n, = row.match(rf"({NUM}) или более симптома возникают последовательно")
            expr = both(records("aura_symptoms", number(n)), yes("aura_succession"))
        elif "каждый" in text:
            lo, hi = row.match(rf"каждый из отдельно взятых симптомов длится (\d+)\s*{DASH}\s*(\d+) минут¹")
            duration = both(compare("aura_duration_minutes", ">=", int(lo)), either(
                compare("aura_duration_minutes", "<=", int(hi)),
                both(compare("aura_kind", "==", "motor"), compare("aura_duration_minutes", "<=", int(motor_hours) * 60))))
            expr = both(records("aura_symptoms", 1), neg(records("aura_symptoms", 1, neg(duration))))
        elif "односторонним" in text:
            row.match(r"как минимум один из симптомов ауры является односторонним2")
            expr = records("aura_symptoms", 1, either(yes("aura_unilateral"), compare("aura_kind", "==", "aphasia")))
        elif "позитивным" in text:
            row.match(r"как минимум один из симптомов ауры является позитивным3")
            expr = records("aura_symptoms", 1, yes("aura_positive"))
        else:
            minutes, = row.match(r"в течение (\d+) минут после ауры или во время нее возникает гб")
            expr = both(yes("headache_occurred"), either(yes("headache_with_aura"), compare("headache_after_aura_minutes", "<=", int(minutes))))
        return row.wrap(expr)

    criteria = {"B": rev, "C": listed(r["C"], rf"по меньшей мере ({NUM}) из следующих ({NUM}) характеристик", feature)}
    return criteria, both(attacks(r["A"], criteria), exclusion(r["D"], "1_2"))


def chronic_table(doc, table, uri, pain, aura):
    r, notes = rows(doc, table, "ABCD", uri)
    if notes:
        raise ValueError(f"Таблица {table.id}: неизвестное примечание")
    days, months = r["A"].match(r"гб \(мигренеподобная гб и/или гб по типу головной боли напряжения\) "
                               r"≥\s*(\d+) дней в месяц на протяжении ≥\s*(\d+) месяцев, удовлетворяющая критериям [вb] и [сc]")
    count, refs_pain, refs_aura = r["B"].match(
        r"возникает у пациента, который имел в анамнезе не менее (\d+) приступов, удовлетворяющих критериям "
        r"(.+?) 1\.1 м без ауры и/или критериям (.+?) 1\.2 м с аурой")
    n, period, day_pain, day_aura = r["C"].match(
        r"возникновение гб ≥\s*(\d+) дней в месяц в течение (\d+) месяцев, соответствующей любому из следующих критериев: "
        r"– м без ауры \(1\.1 по критериям (.+?)\) – м с аурой \(1\.2 по критериям (.+?)\) "
        r"– по мнению пациента имелся приступ м, купированный или облегчаемый приемом селективных агонистов "
        r"серотониновых 5ht1-рецепторов \(триптанов\) или препаратов, содержащих эрготамин")
    if months != period:
        raise ValueError(f"Таблица {table.id}: различаются окна наблюдения A и C")
    day = either(references(day_pain, pain, r["C"].code), references(day_aura, aura, r["C"].code),
                 both(yes("believed_migraine_at_onset"), yes("relieved_by_triptan_or_ergot")))
    month = both(r["A"].wrap(records("headache_days", int(days))), r["C"].wrap(records("headache_days", int(n), day)))
    history = either(both(neg(records("aura_symptoms", 1)), references(refs_pain, pain, r["B"].code)),
                     references(refs_aura, aura, r["B"].code))
    return both(records("months", int(months), month, consecutive=True), r["B"].wrap(records("attacks", int(count), history)),
                exclusion(r["D"], "1_3"))


_TRIPTANS = "селективных агонистов серотониновых 5ht1-рецепторов (триптанов)"
_COMBO = "анальгетиков, содержащих компоненты из разных классов, обладающих обезболивающим действием"
_MIX = f"прием любых комбинаций эрготамина, {_TRIPTANS}, анальгетиков и нпвп"
_GROUP_TEXT = {
    "ergotamine": ("препаратов, содержащих эрготамин", "прием препаратов, содержащих эрготамин,"),
    "triptans": (_TRIPTANS, f"прием одного или более {_TRIPTANS}"),
    "nonopioids": ("других анальгетиков и антипиретиков, нпвп", ""),
    "paracetamol": ("парацетамола", "прием парацетамола"),
    "nsaids": ("нпвп", "прием одного или нескольких нпвп"),
    "aspirin": ("ацетилсалициловой кислоты", "прием ацетилсалициловой кислоты"),
    "other_nonopioids": ("других анальгетиков и антипиретиков", "прием одного или более анальгетиков и антипиретиков"),
    "opioids": ("опиоидов", "прием одного или более опиоидов"),
    "combinations": (_COMBO, "прием одного или более " + _COMBO),
}


def check_medication_row(row, code, drug_group):
    text = re.sub(r"-\s+", "-", row.quote.casefold().replace("ё", "е").replace("*", ""))
    text = re.sub(r"\s+", " ", text).strip().removeprefix(code + ". ")
    text = re.sub(r"[≥>]\s*\d+ дней в месяц", "{days}", text)
    title = "гб, связанная с "
    if drug_group in _GROUP_TEXT:
        name, use = _GROUP_TEXT[drug_group]
        expected = title + "избыточным приемом " + name + (" " + use + " {days}" if use else "")
    elif drug_group == "multiple_known":
        name = "применением нескольких классов лекарственных средств (без четкого превалирования какого-либо одного класса)"
        # In the PDF text layer the first line of the right cell precedes the rest of the left cell on page 21.
        text = text.replace("с прием любых комбинаций эрготамина, селективных " + name,
                            "с " + name + " прием любых комбинаций эрготамина, селективных")
        expected = title + name + " " + _MIX + " {days} без четкого злоупотребления отдельным лекарственным средством или классом лекарственных средств"
    elif drug_group == "multiple_unverified":
        expected = (title + "неуточненным избыточным применением нескольких классов лекарственных средств " + _MIX
                    + " {days}, когда сложно точно установить само лекарственное средство, его количество и кратность приема")
    else:
        expected = title + "избыточным приемом других препаратов прием {days} любых других лекарственных средств, не обозначенных выше"
    if text != expected:
        raise ValueError(f"Таблица {row.code}: неизвестное условие приёма для группы {drug_group}")


def medication_tables(doc, general, subtypes, uri, drug_groups):
    r, notes = rows(doc, general, "ABC", uri)
    if notes:
        raise ValueError(f"Таблица {general.id}: неизвестное примечание")
    op, days = r["A"].match(r"гб, возникающая ([>≥])\s*(\d+) дней в месяц у пациента, исходно имеющего первичную гб")
    duration_op, months = r["B"].match(
        r"регулярное злоупотребление на протяжении (более чем|не менее) (\d+) месяцев одним или более препаратами "
        r"для купирования острой боли и/или симптоматического лечения гб")
    group_for = {code: group_name for code, group_name, *_ in drug_groups}
    body = (" ".join(" ".join(cell.split()) for row in subtypes.cells for cell in row if cell)
            if subtypes.cells else subtypes.text)
    markers = list(re.finditer(r"(?<!\S)(8\.2(?:\.\d+)+)\.\s+", body))
    if len(markers) != len(group_for) or {m[1] for m in markers} != set(group_for):
        raise ValueError(f"Таблица {subtypes.id}: неполный или неизвестный перечень форм")
    header = body[:markers[0].start()].strip()
    period = re.search(r"\(регулярный прием на протяжении (\d+) и более месяцев\):$", header)
    if not period:
        raise ValueError(f"Таблица {subtypes.id}: неизвестный период приёма")
    row_by_code, limits = {}, {}
    for i, marker in enumerate(markers):
        code = marker[1]
        end = markers[i + 1].start() if i + 1 < len(markers) else len(body)
        quote = body[marker.start():end].strip()
        anchor = re.search(r"(?<![\d.])" + re.escape(code) + r"\.\s", subtypes.text)
        if not anchor:
            raise ValueError(f"Таблица {subtypes.id}: код {code} отсутствует в PDF")
        row = Row(f"{subtypes.id}.{code}", quote, doc.page_of(subtypes.start + anchor.start()), uri)
        check_medication_row(row, code, group_for[code])
        row_by_code[code] = row
        matches = re.findall(r"([≥>])\s*(\d+) дней в месяц", quote)
        if not matches and any(k.startswith(code + ".") for k in group_for):
            continue  # A group heading may have its threshold only in the child rows.
        if len(matches) != 1:
            raise ValueError(f"Таблица {row.code}: ожидался один порог дней приёма")
        sign, n = matches[0]
        limits[code] = int(n) + (sign == ">")
    for code in row_by_code.keys() - limits.keys():
        child_limits = {v for k, v in limits.items() if k.startswith(code + ".")}
        if len(child_limits) != 1:
            raise ValueError(f"Таблица {subtypes.id}.{code}: дочерние формы имеют разные пороги")
        limits[code] = child_limits.pop()

    def exposure(code):
        # Duration and frequency must describe the same medication-use record.
        checks = [compare("drug_group", "==", group_for[code]), compare("use_days_per_month", ">=", limits[code]),
                  compare("use_duration_months", ">=", int(period[1]))]
        checks.append(compare("use_duration_months", ">" if duration_op == "более чем" else ">=", int(months)))
        return both(*checks)

    a = r["A"].wrap(both(yes("preexisting_primary_headache"), records("latest_month", 1,
                         records("headache_days", int(days) + (op == ">")))))
    b = r["B"].wrap(records("medication_use", 1, group("or", [exposure(k) for k in group_for])))
    result = {"8.2": both(a, b, exclusion(r["C"], "8_2"))}
    individual = [exposure(k) for k in group_for if k not in {"8.2.6", "8.2.7"}]
    for k, row in row_by_code.items():
        check = records("medication_use", 1, exposure(k))
        if k == "8.2.6":
            check = both(check, neg(records("medication_use", 1, group("or", individual))))
        result[k] = row.wrap(check)
    return result


def compile_tables(doc, uri, drug_groups):
    tables = {t.id: t for t in doc.tables}
    pain, without = pain_table(doc, tables["3а"], uri)
    aura, with_aura = aura_table(doc, tables["3б"], uri)
    return {"1.1": without, "1.2": with_aura, "1.3": chronic_table(doc, tables["3в"], uri, pain, aura),
            **medication_tables(doc, tables["4а"], tables["4б"], uri, drug_groups)}
