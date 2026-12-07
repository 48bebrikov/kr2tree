"""Конвертация HTML-версии клинической рекомендации (Рубрикатор Минздрава) в Markdown."""
from __future__ import annotations

import argparse
import base64
import re
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString, Tag

from kr2tree.html_tables import _grid

_WS = re.compile(r"[ \t\r\f\v]+")
_MULTI_NL = re.compile(r"\n{3,}")


def _clean_inline(text: str) -> str:
    return _WS.sub(" ", text.replace("\xa0", " "))


def _render_inline(node: Tag | NavigableString) -> str:
    if isinstance(node, NavigableString):
        return _clean_inline(str(node))
    if not isinstance(node, Tag):
        return ""
    name = node.name.lower()
    if name == "br":
        return "  \n"
    if name == "img":
        return ""
    inner = "".join(_render_inline(ch) for ch in node.children)
    if not inner.strip():
        return " " if inner else ""
    if name in ("strong", "b"):
        stripped = inner.strip()
        if stripped:
            lead = " " if inner[0].isspace() else ""
            trail = " " if inner[-1].isspace() else ""
            return f"{lead}**{stripped}**{trail}"
    if name in ("em", "i"):
        stripped = inner.strip()
        if stripped:
            lead = " " if inner[0].isspace() else ""
            trail = " " if inner[-1].isspace() else ""
            return f"{lead}*{stripped}*{trail}"
    if name == "sup":
        return f"^{inner.strip()}" if inner.strip() else ""
    return inner


def _render_list(lst: Tag, indent: int = 0) -> list[str]:
    ordered = lst.name.lower() == "ol"
    lines: list[str] = []
    idx = 1
    for li in lst.find_all("li", recursive=False):
        prefix = f"{'  ' * indent}{idx}. " if ordered else f"{'  ' * indent}- "
        if ordered:
            idx += 1
        inline_parts: list[str] = []
        nested_lines: list[str] = []
        for ch in li.children:
            if isinstance(ch, Tag) and ch.name.lower() in ("ul", "ol"):
                if inline_parts:
                    text = _WS.sub(" ", "".join(inline_parts)).strip()
                    if text:
                        lines.append(f"{prefix}{text}")
                        prefix = "  " * (indent + 1)
                    inline_parts.clear()
                nested_lines.extend(_render_list(ch, indent + 1))
            elif isinstance(ch, Tag) and ch.name.lower() == "p":
                text = _WS.sub(" ", _render_inline(ch)).strip()
                if text:
                    inline_parts.append(text + " ")
            else:
                inline_parts.append(_render_inline(ch))
        tail_text = _WS.sub(" ", "".join(inline_parts)).strip()
        if tail_text:
            lines.append(f"{prefix}{tail_text}")
        lines.extend(nested_lines)
    return lines


def _format_cell(text: str) -> str:
    cleaned = "<br>".join(line.strip() for line in text.splitlines() if line.strip())
    return cleaned.replace("|", "\\|")


def _render_table(table: Tag) -> str:
    rows = _grid(table)
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    norm_rows = [r + [""] * (ncols - len(r)) for r in rows]

    # Для 1-колоночных таблиц без явного заголовка <th> не делаем первую строку критерием-шапкой.
    has_th = bool(table.find("th"))
    if ncols == 1 and not has_th:
        header = ["Содержание"]
        body = norm_rows
    else:
        header = norm_rows[0]
        body = norm_rows[1:]

    out = [
        "| " + " | ".join(_format_cell(c) for c in header) + " |",
        "| " + " | ".join("---" for _ in range(ncols)) + " |",
    ]
    for row in body:
        out.append("| " + " | ".join(_format_cell(c) for c in row) + " |")
    return "\n".join(out)


class _ImageSaver:
    def __init__(self, out_dir: Path | None, rel_prefix: str) -> None:
        self.out_dir = out_dir
        self.rel_prefix = rel_prefix
        self.count = 0

    def save(self, img: Tag) -> str:
        src = (img.get("src") or "").strip()
        if not src.startswith("data:image/"):
            return ""
        m = re.match(r"^data:image/([a-zA-Z0-9+.-]+);base64,(.+)$", src, re.DOTALL)
        if not m:
            return "<!-- image -->"
        ext = m.group(1).lower().split("+")[0]
        if ext == "jpeg":
            ext = "jpg"
        self.count += 1
        if self.out_dir is None:
            return "<!-- image -->"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        fname = f"image_{self.count}.{ext}"
        (self.out_dir / fname).write_bytes(base64.b64decode(m.group(2)))
        alt = (img.get("alt") or f"Изображение {self.count}").strip()
        return f"![{alt}]({self.rel_prefix}/{fname})"


def _render_block_children(node: Tag, images: _ImageSaver) -> list[str]:
    parts: list[str] = []
    for ch in node.children:
        if isinstance(ch, NavigableString):
            txt = _WS.sub(" ", str(ch)).strip()
            if txt:
                parts.append(txt)
            continue
        if not isinstance(ch, Tag):
            continue
        name = ch.name.lower()
        cls = ch.get("class") or []
        if "block_title2Mob" in cls:
            title = _WS.sub(" ", ch.get_text(" ", strip=True)).strip()
            if title:
                parts.append(f"## {title}")
        elif name in ("h1", "h2", "h3", "h4"):
            lvl = int(name[1])
            title = _WS.sub(" ", ch.get_text(" ", strip=True)).strip()
            if title:
                parts.append(f"{'#' * lvl} {title}")
        elif name == "table":
            md_tbl = _render_table(ch)
            if md_tbl:
                parts.append(md_tbl)
        elif name in ("ul", "ol"):
            lst_lines = _render_list(ch)
            if lst_lines:
                parts.append("\n".join(lst_lines))
        elif name == "img":
            md_img = images.save(ch)
            if md_img:
                parts.append(md_img)
        elif name == "p":
            imgs = ch.find_all("img")
            if imgs and not ch.get_text(strip=True):
                for im in imgs:
                    md_img = images.save(im)
                    if md_img:
                        parts.append(md_img)
            else:
                txt = _WS.sub(" ", _render_inline(ch)).strip()
                if txt:
                    parts.append(txt)
                for im in imgs:
                    md_img = images.save(im)
                    if md_img:
                        parts.append(md_img)
        else:
            parts.extend(_render_block_children(ch, images))
    return parts


def _render_metadata_block(block: Tag) -> str:
    lines: list[str] = []
    for ch in block.find_all(recursive=False):
        parts = [_WS.sub(" ", s).strip() for s in ch.stripped_strings]
        parts = [p for p in parts if p]
        if not parts:
            continue
        if not lines:
            lines.append(f"# {parts[0]}")
            if len(parts) > 1:
                lines.append(" ".join(parts[1:]))
        else:
            lines.append(" ".join(parts))
    return "\n\n".join(lines)


def convert_html_to_markdown(html_path: Path, md_path: Path, extract_images: bool = True) -> dict:
    soup = BeautifulSoup(html_path.read_text(encoding="utf-8"), "html.parser")
    blocks = soup.select("div.v-card-text > div.clin-rec-doc__content")
    if not blocks:
        raise ValueError("Не найдены блоки clin-rec-doc__content в HTML")

    img_dir = md_path.parent / f"{md_path.stem}_images" if extract_images else None
    images = _ImageSaver(img_dir, f"{md_path.stem}_images")

    sections: list[str] = []
    for idx, block in enumerate(blocks):
        if idx == 0:
            meta = _render_metadata_block(block)
            if meta:
                sections.append(meta)
        else:
            rendered = _render_block_children(block, images)
            if rendered:
                sections.append("\n\n".join(rendered))

    markdown = _MULTI_NL.sub("\n\n", "\n\n".join(sections)).strip() + "\n"
    md_path.write_text(markdown, encoding="utf-8")
    return {
        "blocks": len(blocks),
        "tables": len(soup.select("div.v-card-text table")),
        "images": images.count,
        "chars": len(markdown),
        "lines": len(markdown.splitlines()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert Minzdrav KR HTML to Markdown.")
    parser.add_argument("input_html", type=Path)
    parser.add_argument("-o", "--output", type=Path, default=None)
    parser.add_argument("--no-images", action="store_true", help="Do not extract base64 images.")
    args = parser.parse_args()

    out = args.output or args.input_html.with_suffix(".md")
    stats = convert_html_to_markdown(args.input_html, out, extract_images=not args.no_images)
    print(f"Saved: {out.resolve()}")
    print(
        f"Blocks: {stats['blocks']} | Tables: {stats['tables']} | "
        f"Images: {stats['images']} | Lines: {stats['lines']} | Chars: {stats['chars']}"
    )


if __name__ == "__main__":
    main()
