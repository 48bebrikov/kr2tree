"""S1: структурная сегментация КР по типовой форме (приказ Минздрава № 103н). Без LLM."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .ingest import flatten, read_pdf_pages
from .models import Document, QualityCriterion, Section, Table, Thesis

log = logging.getLogger(__name__)

DASH = r"[-–—−]"
LETTER = r"[ABCАВС]"
UUR_ANCHOR = re.compile(
    rf"Уровень\s+убедительности\s+рекомендаци[йи]\s*{DASH}?\s*\(?\s*({LETTER})\s*\)?\s*[;,]?\s*"
    rf"\(?\s*уровень\s+достоверности\s+доказательств?\s*{DASH}?\s*([1-5])\s*\)?",
    re.IGNORECASE,
)
BULLET = re.compile(r"[●•]")
REC_WORD = re.compile(r"(Не\s+)?(Рекомендуе?тся|Рекомендуются|Рекомендовано|Рекомендована)", re.IGNORECASE)
REC_START = re.compile(r"(?:Не\s+р|Р)екоменд(?:уе?тся|уются|овано|ована)")
TABLE_CAPTION = re.compile(r"Таблица\s+(\d+(?:\.\d+)?[а-яa-z]?)\.?\s")
CYR2LAT = str.maketrans({"А": "A", "В": "B", "С": "C"})
QC_TITLE = "критерии оценки качества медицинской помощи"


@dataclass
class TocEntry:
    title: str
    page: int


def _compact(s: str) -> str:
    return re.sub(r"[^0-9a-zа-я]", "", s.lower().replace("ё", "е"))


def _compact_with_map(s: str) -> tuple[str, list[int]]:
    chars, idx = [], []
    for i, ch in enumerate(s.lower().replace("ё", "е")):
        if ch.isalnum():
            chars.append(ch)
            idx.append(i)
    return "".join(chars), idx


# ---------- оглавление ----------

_TRAILING_PAGE = re.compile(r"^(.*?\S)\s+(\d{1,3})\s*$")


def parse_toc(pages: list[str]) -> tuple[list[TocEntry], int]:
    """Разбирает текстовое оглавление. Возвращает записи и индекс страницы, где оно закончилось."""
    start_page = next((i for i, p in enumerate(pages) if re.search(r"^\s*Оглавление\s*$", p, re.M)), None)
    if start_page is None:
        raise ValueError("Не найдено оглавление")
    entries: list[TocEntry] = []
    pending: list[str] = []
    seen_header = False
    for pi in range(start_page, len(pages)):
        body_pages = [e.page for e in entries if not _is_toc_title(e.title)]
        if body_pages and pi + 1 >= min(body_pages):
            return entries, pi
        for raw in pages[pi].splitlines():
            line = raw.strip()
            if not line:
                continue
            if not seen_header:
                seen_header = line == "Оглавление"
                continue
            if line.isdigit():
                if pending:
                    entries.append(TocEntry(" ".join(pending), int(line)))
                    pending = []
                continue
            m = _TRAILING_PAGE.match(line)
            if m and not re.fullmatch(r"\d+(\.\d+)*\.?", m.group(1)):
                pending.append(m.group(1))
                entries.append(TocEntry(" ".join(pending), int(m.group(2))))
                pending = []
            else:
                pending.append(line)
    return entries, len(pages)


def _is_toc_title(title: str) -> bool:
    return title.strip().lower() == "оглавление"


def _section_id(title: str) -> tuple[str, int, bool]:
    m = re.match(r"^(\d+(?:\.\d+)*)\.?\s+", title)
    if m:
        num = m.group(1)
        return num, num.count(".") + 1, True
    m = re.match(r"^Приложение\s+([А-ЯA-Z]\d*)", title)
    if m:
        return f"Приложение {m.group(1)}", 1, False
    return re.sub(r"\s+", " ", title).strip(" ."), 1, False


# ---------- основной разбор ----------


def segment_pdf(path: str | Path, doc_id: str | None = None, tables_html=None) -> Document:
    p = Path(path)
    if p.suffix.lower() in {".html", ".htm"}:
        return segment_html(p, doc_id or p.stem)
    pages = read_pdf_pages(p)
    doc = segment_pages(pages, doc_id or p.stem)
    if tables_html:
        from .html_tables import attach_tables
        attach_tables(doc, tables_html)
    return doc


def segment_html(path: str | Path, doc_id: str | None = None) -> Document:
    """Универсальный разбор HTML-страницы клинической рекомендации (Рубрикатор Минздрава РФ, Приказ № 103н)."""
    from bs4 import BeautifulSoup, NavigableString, Tag
    from .html_tables import _grid

    p = Path(path)
    did = doc_id or p.stem
    soup = BeautifulSoup(p.read_text(encoding="utf-8", errors="ignore"), "html.parser")
    blocks = soup.select("div.v-card-text > div.clin-rec-doc__content")
    if not blocks:
        blocks = soup.find_all(id="block2")
    if not blocks:
        raise ValueError(f"{p}: не найдены разделы КР (clin-rec-doc__content / block2)")

    ws = re.compile(r"[ \t\r\f\v]+")

    def clean(s: str) -> str:
        return ws.sub(" ", s.replace("\xa0", " ")).strip()

    # 1. Метаданные из первого блока (титульная карточка Рубрикатора).
    meta_block = blocks[0]
    meta_lines = [clean(s) for s in meta_block.stripped_strings if clean(s)]
    meta_flat = " ".join(meta_lines)
    title = meta_lines[0] if meta_lines else did
    year_m = re.search(r"Год\s+утверждения[^0-9]{0,40}(\d{4})", meta_flat, re.I)
    year = year_m.group(1) if year_m else None
    age_m = re.search(r"Возрастная\s+категория\s+([А-ЯЁа-яё,\s\-]+?)(?:Специальность|Разработчик|ID|Кодирование|$)", meta_flat, re.I)
    age_group = clean(age_m.group(1)) if age_m else None

    # 2. Последовательная сборка текста, разделов и таблиц с сохранением смещений.
    chunks: list[str] = []
    cur_len = 0
    sec_marks: list[tuple[int, str]] = []
    tables: list[Table] = []
    table_seq = 0
    last_para = ""
    qc_table_rows: list[list[str]] = []
    in_qc = False

    def append_text(piece: str) -> int:
        nonlocal cur_len
        start = cur_len
        if chunks:
            chunks.append("\n")
            cur_len += 1
            start = cur_len
        chunks.append(piece)
        cur_len += len(piece)
        return start

    def walk_html(node: Tag) -> None:
        nonlocal table_seq, last_para, in_qc
        for ch in node.children:
            if isinstance(ch, NavigableString):
                t = clean(str(ch))
                if t:
                    append_text(t)
                    last_para = t
                continue
            if not isinstance(ch, Tag):
                continue
            name = ch.name.lower()
            cls = ch.get("class") or []
            el_id = ch.get("id") or ""
            if "block_title2Mob" in cls or el_id.startswith("doc_") or name in ("h1", "h2", "h3", "h4"):
                heading = clean(ch.get_text(" ", strip=True))
                if heading:
                    pos = append_text(heading)
                    sec_marks.append((pos, heading))
                    in_qc = heading.lower().startswith(QC_TITLE)
                    last_para = heading
            elif name == "table":
                rows = _grid(ch)
                if not rows:
                    continue
                if in_qc:
                    qc_table_rows.extend(rows)
                table_seq += 1
                cap_el = ch.find("caption")
                raw_cap = clean(cap_el.get_text(" ", strip=True)) if cap_el else last_para
                m_tid = TABLE_CAPTION.search(raw_cap)
                tid = m_tid.group(1) if m_tid else f"T{table_seq:02d}"
                # Избегаем дублирования идентификаторов таблиц
                if any(x.id == tid for x in tables):
                    tid = f"{tid}_{table_seq}"
                flat_rows = "\n".join(" | ".join(c.replace("\n", " ") for c in row) for row in rows)
                pos = append_text(flat_rows)
                tables.append(Table(
                    id=tid,
                    caption=raw_cap[:240],
                    html_caption=raw_cap[:240],
                    text=flat_rows,
                    cells=rows,
                    start=pos,
                    page=1,
                ))
            elif name in ("p", "li"):
                if ch.find("table"):
                    walk_html(ch)
                    continue
                t = clean(ch.get_text(" ", strip=True))
                if t:
                    prefix = "● " if name == "li" else ""
                    append_text(prefix + t)
                    last_para = t
            elif name in ("script", "style", "svg", "noscript"):
                continue
            else:
                walk_html(ch)

    for block in blocks[1:]:
        walk_html(block)

    full_text = "".join(chunks)
    sections: list[Section] = []
    for i, (start, heading) in enumerate(sec_marks):
        end = sec_marks[i + 1][0] if i + 1 < len(sec_marks) else len(full_text)
        sid, level, numbered = _section_id(heading)
        sections.append(Section(id=sid, title=heading, level=level, numbered=numbered, start=start, end=end, page=1))

    # Коды МКБ-10 из титула и раздела 1.4 «Особенности кодирования»
    mkb_codes: list[str] = []
    for s in sections:
        if "кодирован" in s.title.lower():
            mkb_codes.extend(re.findall(r"\b[A-Z]\d{2}(?:\.\d{1,2})?\b", full_text[s.start:s.end]))
    if not mkb_codes:
        mkb_codes = re.findall(r"\b[A-Z]\d{2}(?:\.\d{1,2})?\b", meta_flat)
    mkb_codes = list(dict.fromkeys(mkb_codes))

    doc = Document(
        doc_id=did,
        title=title,
        mkb_codes=mkb_codes,
        age_group=age_group,
        year=year,
        text=full_text,
        page_offsets=[0],
        sections=sections,
        theses=[],
        tables=tables,
        abbreviations={},
        quality_criteria=[],
    )
    doc.theses = _parse_theses(doc)
    doc.abbreviations = _parse_abbreviations(doc)

    # Критерии качества: в HTML Рубрикатора они лежат в строках таблицы раздела doc_criteria.
    qcs: list[QualityCriterion] = []
    cur_group: str | None = None
    for row in qc_table_rows:
        cells = [clean(c) for c in row]
        non_empty = [c for c in cells if c]
        if not non_empty:
            continue
        if len(non_empty) == 1 and not re.match(r"^\d+", non_empty[0]):
            if "критери" not in non_empty[0].lower():
                cur_group = non_empty[0][:100]
            continue
        if len(cells) >= 2 and re.fullmatch(r"\d+\.?", cells[0]):
            crit_text = cells[1]
            if crit_text and "критерий качества" not in crit_text.lower():
                qcs.append(QualityCriterion(num=len(qcs) + 1, group=cur_group, text=crit_text))
    doc.quality_criteria = qcs if qcs else _parse_quality_criteria(doc)
    return doc


def segment_pages(pages: list[str], doc_id: str) -> Document:
    text, page_offsets = flatten(pages)
    toc, toc_end_page = parse_toc(pages)
    body_start = page_offsets[toc_end_page] if toc_end_page < len(page_offsets) else 0

    sections = _locate_sections(text, toc, body_start)
    doc = Document(
        doc_id=doc_id,
        title="",
        text=text,
        page_offsets=page_offsets,
        sections=sections,
        theses=[],
        tables=[],
        abbreviations={},
        quality_criteria=[],
    )
    for s in doc.sections:
        s.page = doc.page_of(s.start)
    _parse_title_page(doc, pages[0] if pages else "")
    doc.theses = _parse_theses(doc)
    doc.tables = _parse_tables(doc)
    doc.abbreviations = _parse_abbreviations(doc)
    doc.quality_criteria = _parse_quality_criteria(doc)
    alg = next((s for s in doc.sections if s.id == "Приложение Б"), None)
    if alg:
        doc.algorithm_text = text[alg.start : alg.end].strip()
    return doc


def _locate_sections(text: str, toc: list[TocEntry], body_start: int) -> list[Section]:
    compact, cmap = _compact_with_map(text)
    cpos = next((i for i, off in enumerate(cmap) if off >= body_start), 0)
    found: list[tuple[int, TocEntry]] = []
    for entry in toc:
        if _is_toc_title(entry.title):
            continue
        key = _compact(entry.title)
        hit = -1
        for n in (60, 35, 20):
            hit = compact.find(key[:n], cpos)
            if hit >= 0:
                break
        if hit < 0:
            log.warning("Раздел из оглавления не найден в тексте: %s", entry.title)
            continue
        found.append((cmap[hit], entry))
        cpos = hit + 1
    sections: list[Section] = []
    for i, (start, entry) in enumerate(found):
        end = found[i + 1][0] if i + 1 < len(found) else len(text)
        sid, level, numbered = _section_id(entry.title)
        sections.append(Section(id=sid, title=entry.title, level=level, numbered=numbered, start=start, end=end))
    return sections


def _parse_title_page(doc: Document, first_page: str) -> None:
    lines = [ln.strip() for ln in first_page.splitlines() if ln.strip()]
    title_lines: list[str] = []
    try:
        i = next(i for i, ln in enumerate(lines) if ln.lower().startswith("клинические рекомендации"))
        for ln in lines[i + 1 :]:
            if ln.lower().startswith(("кодирование", "возрастная")):
                break
            title_lines.append(ln)
    except StopIteration:
        pass
    doc.title = " ".join(title_lines) or doc.doc_id
    flat = " ".join(lines)
    m = re.search(r"Кодирование.*?:(.*?)(Возрастная|Год|Разработчик|$)", flat)
    if m:
        doc.mkb_codes = re.findall(r"[A-Z]\d{2}(?:\.\d{1,2})?", m.group(1))
    m = re.search(r"Возрастная категория:\s*([^\n]+?)(Год|Разработчик|$)", flat)
    if m:
        doc.age_group = m.group(1).strip()
    m = re.search(r"Год утверждения:\s*(\d{4})", flat)
    if m:
        doc.year = m.group(1)


def _numbered_region(doc: Document) -> tuple[int, int]:
    numbered = [s for s in doc.sections if s.numbered]
    if not numbered:
        return 0, len(doc.text)
    return numbered[0].start, numbered[-1].end


def _section_at(doc: Document, offset: int) -> Section | None:
    hit = None
    for s in doc.sections:
        if s.start <= offset < s.end:
            hit = s
    return hit


def _parse_theses(doc: Document) -> list[Thesis]:
    text = doc.text
    lo, hi = _numbered_region(doc)
    anchors = [m for m in UUR_ANCHOR.finditer(text, lo, hi)]
    theses: list[Thesis] = []
    prev_end = lo
    lead_in, lead_polarity = "", "unknown"
    for m in anchors:
        sec = _section_at(doc, m.start())
        window_lo = max(prev_end, sec.start if sec else lo)
        start, has_marker = _thesis_start(text, window_lo, m.start())
        body = text[start : m.start()].strip(" ●•.,;")
        if has_marker:
            rw = REC_WORD.search(body[:80])
            polarity = ("not_recommended" if rw.group(1) else "recommended") if rw else "unknown"
            colon = body.rfind(":")
            lead_in, lead_polarity = (body[: colon + 1], polarity) if colon > 0 else ("", polarity)
        else:
            # пункт списка «…следующих средств: X [..], УУР; Y [..], УУР» - наследует вводную фразу
            body = f"{lead_in} {body}".strip() if lead_in else body
            polarity = lead_polarity
        theses.append(
            Thesis(
                id=f"T{len(theses) + 1:03d}",
                section_id=sec.id if sec else "?",
                polarity=polarity,
                text=body,
                uur=m.group(1).upper().translate(CYR2LAT),
                udd=m.group(2),
                start=start,
                end=m.end(),
                page=doc.page_of(start),
            )
        )
        prev_end = m.end()
    for i, t in enumerate(theses):
        sec = doc.section(t.section_id)
        stop = min(
            theses[i + 1].start if i + 1 < len(theses) else hi,
            sec.end if sec else hi,
        )
        t.after_text = text[t.end : max(t.end, stop)].strip(" ●•")
    return theses


def _thesis_start(text: str, lo: int, hi: int) -> tuple[int, bool]:
    """Начало тезиса перед якорем УУР/УДД и признак того, что найден маркер начала."""
    window = text[lo:hi]
    bullets = [b for b in BULLET.finditer(window) if not text[lo + b.end() :].lstrip().startswith("Уровень")]
    if bullets:
        return lo + bullets[-1].start(), True
    recs = list(REC_START.finditer(window))
    if recs:
        return lo + recs[-1].start(), True
    return lo, False


def _parse_tables(doc: Document) -> list[Table]:
    text = doc.text
    stops = sorted({t.start for t in doc.theses} | {s.start for s in doc.sections})
    caps = list(TABLE_CAPTION.finditer(text, _numbered_region(doc)[0]))
    tables: list[Table] = []
    seen: set[str] = set()
    for i, m in enumerate(caps):
        tid = m.group(1)
        if tid in seen:
            continue
        seen.add(tid)
        nxt = [p for p in stops if p > m.start()]
        end = min(
            nxt[0] if nxt else len(text),
            caps[i + 1].start() if i + 1 < len(caps) else len(text),
            m.start() + 6000,
        )
        comment = re.search(r"\bКомментари[ий]\s*:", text[m.start():end])
        if comment:
            end = m.start() + comment.start()
        body = text[m.start() : end].strip()
        tables.append(Table(id=tid, caption=body[:200], text=body, start=m.start(), page=doc.page_of(m.start())))
    return tables


_ABBR = re.compile(r"(?:^|\s)([A-ZА-ЯЁ][\w/\-]{0,10}(?:\s[A-ZА-ЯЁ0-9][\w/\-]{0,6})?)\s[-–—−]\s")


def _parse_abbreviations(doc: Document) -> dict[str, str]:
    sec = next((s for s in doc.sections if s.title.lower().startswith("список сокращений")), None)
    if not sec:
        return {}
    chunk = doc.text[sec.start + len("Список сокращений") : sec.end]
    marks = list(_ABBR.finditer(chunk))
    result: dict[str, str] = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(chunk)
        result[m.group(1).strip()] = chunk[m.end() : end].strip(" ;,.")
    return result


_YESNO = re.compile(r"Д\s*а\s*/\s*Н\s*е\s*т", re.IGNORECASE)
_QC_NUM = re.compile(r"(?:^|\s)(\d{1,3})\.?\s+(?=[А-ЯЁA-Z])")


def _parse_quality_criteria(doc: Document) -> list[QualityCriterion]:
    sec = next((s for s in doc.sections if s.title.lower().startswith(QC_TITLE)), None)
    if not sec:
        return []
    chunks = _YESNO.split(doc.text[sec.start : sec.end])[:-1]
    result: list[QualityCriterion] = []
    expected = 1
    for chunk in chunks:
        nums = list(_QC_NUM.finditer(chunk))
        m = next((n for n in nums if int(n.group(1)) == expected), None)
        if m is None:
            m = next((n for n in nums if int(n.group(1)) == 1), None)
            if m is None:
                continue
            expected = 1
        prefix = chunk[: m.start()].strip()
        group = prefix if prefix and len(prefix) <= 80 and not re.search(r"\d", prefix) else None
        result.append(QualityCriterion(num=len(result) + 1, group=group, text=chunk[m.end() :].strip()))
        expected += 1
    return result


def save_document(doc: Document, path: str | Path) -> None:
    Path(path).write_text(doc.model_dump_json(indent=1), encoding="utf-8")
