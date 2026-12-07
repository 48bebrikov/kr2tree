"""Recover table cells from an explicitly paired HTML edition of the guideline."""
import re
from pathlib import Path

from bs4 import BeautifulSoup


def _compact(text):
    return "".join(ch for ch in text.casefold().replace("ё", "е") if ch.isalnum())


def _target(title, by_id, matched):
    mark = re.match(r"Таблица\s+(\d+(?:\.\d+)?[а-яa-z]?)\.", title, re.I)
    if not mark or (key := mark[1].casefold()) not in by_id:
        return None
    table = by_id[key]
    if key in matched or not _compact(table.caption).startswith(_compact(title)[:95]):
        raise ValueError(f"Таблица {table.id}: подписи источников различаются или повторяются")
    matched.add(key)
    return table


def _grid(table):
    result = []
    spans = {}
    for i, tr in enumerate(table.find_all("tr")):
        row = {}
        col = 0
        for cell in tr.find_all(["th", "td"], recursive=False):
            while (i, col) in spans:
                col += 1
            for br in cell.find_all("br"):
                br.replace_with("\n")
            for p in cell.find_all(["p", "li", "div"]):
                p.append("\n")
            value = "\n".join(s for line in cell.get_text().splitlines() if (s := " ".join(line.split())))
            width = int(cell.get("colspan", 1))
            height = int(cell.get("rowspan", 1))
            if not (1 <= width <= 128 and 1 <= height <= 1024):
                raise ValueError("Некорректный размер объединённой ячейки HTML")
            for offset in range(width):
                row[col + offset] = value if offset == 0 else ""
                for j in range(1, height):
                    spans[i + j, col + offset] = row[col + offset]
            col += width
        row.update({c: value for (r, c), value in spans.items() if r == i})
        if row:
            result.append([row.get(c, "") for c in range(max(row) + 1)])
    return result


def attach_html_tables(doc, path):
    raw = Path(path).read_bytes()
    html = BeautifulSoup(raw, "html.parser")
    front = html.get_text(" ", strip=True)[:2400]
    version = re.fullmatch(r"(?:KR|КР)?(\d+_\d+)", doc.doc_id, flags=re.I)
    if (doc.title.casefold() not in front.casefold() or (doc.year and doc.year not in front)
            or (version and not re.search(r"\bID\s*:\s*" + version[1] + r"(?![\d_])", front, re.I)
                and not re.search(rb"saved from url=\(\d+\)https://cr\.minzdrav\.gov\.ru/view-cr/"
                                  + version[1].encode() + rb"(?:\s|/)", raw[:1024], re.I))):
        raise ValueError("HTML и PDF относятся к разным клиническим рекомендациям или редакциям")
    by_id = {t.id.casefold(): t for t in doc.tables}
    matched = set()
    for grid in html.find_all("table"):
        caption = grid.find_previous_sibling()
        if caption is None:
            continue
        title = " ".join(caption.get_text().split())
        table = _target(title, by_id, matched)
        if table is None:
            continue
        table.cells = _grid(grid)
        table.html_caption = title
        following = grid.find_next_sibling()
        if following and re.match(r"^Примечани[ея]\s*[:.]", following.get_text(strip=True), re.I):
            note = [following.get_text(" ", strip=True)]
            for sib in following.find_next_siblings():
                if sib.name != "p" or not re.match(r"^(?:[¹²³\d*]|[-–])", sib.get_text(strip=True)):
                    break
                note.append(sib.get_text(" ", strip=True))
            table.notes = " ".join(note)
    if not matched:
        raise ValueError("В HTML не найдено таблиц с совпадающими подписями PDF")


def attach_markdown_tables(doc, path):
    """Read pipe tables written by scripts/html_kr_to_md.py, including escaped pipes and footnotes."""
    text = Path(path).read_text(encoding="utf-8-sig")
    title = re.search(r"^# (.+)$", text, re.M)
    year = re.search(r"Год утверждения[^\n]*?\b(20\d\d)\b", text[:1800], re.I)
    edition = re.search(r"\bID\s*:?\s*(?:КР)?(\d+(?:_\d+)?)", text[:1800], re.I)
    expected = re.fullmatch(r"(?:KR|КР)?(\d+_\d+)", doc.doc_id, re.I)
    if (not title or _compact(title[1]) != _compact(doc.title) or (doc.year and (not year or year[1] != doc.year))
            or (expected and (not edition or edition[1] not in {expected[1], expected[1].split("_")[0]}))):
        raise ValueError("Markdown и PDF относятся к разным клиническим рекомендациям или редакциям")
    lines = text.splitlines()
    by_id = {t.id.casefold(): t for t in doc.tables}
    matched = set()
    for i, line in enumerate(lines):
        caption = line.replace("**", "").strip()
        table = _target(caption, by_id, matched)
        if table is None:
            continue
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        grid = []
        while j < len(lines) and lines[j].startswith("|") and lines[j].rstrip().endswith("|"):
            inner = lines[j].strip()[1:-1]
            cells = [v.strip().replace(r"\|", "|").replace("<br>", "\n") for v in re.split(r"(?<!\\)\|", inner)]
            if not grid or not all(re.fullmatch(r":?-{3,}:?", v) for v in cells):
                grid.append(cells)
            j += 1
        if not grid or any(len(row) != len(grid[0]) for row in grid):
            raise ValueError(f"Таблица {table.id}: нарушена сетка Markdown")
        table.cells = grid[1:] if grid[0] == ["Содержание"] else grid
        table.html_caption = caption
        following = [re.sub(r"^\^(?=\d)", "", s.strip().replace("**", ""))
                     for s in lines[j:j + 12] if s.strip()]
        if following and re.match(r"^Примечани[ея]\s*[:.]", following[0], re.I):
            note = [following[0]]
            for s in following[1:]:
                if not re.match(r"^(?:[¹²³\d]+|\*+)\s*[-–.]", s):
                    break
                note.append(s)
            table.notes = " ".join(note)
    if not matched:
        raise ValueError("В Markdown не найдено таблиц с совпадающими подписями PDF")


def attach_tables(doc, path):
    if Path(path).suffix.lower() == ".md":
        attach_markdown_tables(doc, path)
    else:
        attach_html_tables(doc, path)
