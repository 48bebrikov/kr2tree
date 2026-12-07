"""S0: извлечение текста из PDF клинической рекомендации."""
from __future__ import annotations

import re
from pathlib import Path

import fitz  # PyMuPDF


def read_pdf_pages(path: str | Path) -> list[str]:
    """Возвращает текст каждой страницы; колонтитул с номером страницы удаляется."""
    doc = fitz.open(str(path))
    pages = []
    for i, page in enumerate(doc):
        lines = [ln.replace("\t", " ").rstrip() for ln in page.get_text().splitlines()]
        pages.append("\n".join(_drop_page_number(lines, i + 1)))
    return pages


def _drop_page_number(lines: list[str], page_no: int) -> list[str]:
    for idx, ln in enumerate(lines):
        if not ln.strip():
            continue
        if ln.strip() == str(page_no):
            return lines[:idx] + lines[idx + 1 :]
        break
    return lines


_WS = re.compile(r"\s+")


def flatten(pages: list[str]) -> tuple[str, list[int]]:
    """Склеивает страницы в одну строку с одиночными пробелами; возвращает смещения начала страниц."""
    parts, offsets, pos = [], [], 0
    for page in pages:
        flat = _WS.sub(" ", page).strip()
        offsets.append(pos)
        parts.append(flat)
        pos += len(flat) + 1
    return " ".join(parts), offsets
