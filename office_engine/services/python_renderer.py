"""Plain Python Word/PPT writer used when the Node renderer is not built.

Layout is simpler than the Node renderer's, but every block keeps its content:
text, runs, tables, cards, columns, pictures and page settings all reach the file.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

THEME_ACCENTS = {
    "business_report": "1F4E79",
    "project_review": "0F766E",
    "executive_brief": "B45309",
}
_PAGE_NUMBER_FORMATS = {"decimal", "upperRoman", "lowerRoman", "upperLetter", "lowerLetter"}
# Values of python-docx's WD_ALIGN_PARAGRAPH, which is imported only on use.
_ALIGNMENTS = {"left": 0, "center": 1, "right": 2, "justify": 3}


def clean_text(value: Any) -> str:
    """Return text without the control characters XML files cannot store."""
    text = "" if value is None else str(value)
    return "".join(
        char
        for char in text
        if char in "\t\n\r"
        or (ord(char) >= 32 and not 0xD800 <= ord(char) <= 0xDFFF and ord(char) < 0xFFFE)
        or ord(char) > 0xFFFF
    )


def item_text(value: Any) -> str:
    """Flatten a plain string, a text/runs object or a table cell to text."""
    if isinstance(value, dict):
        runs = value.get("runs")
        text = clean_text(value.get("text"))
        if isinstance(runs, list) and runs:
            joined = "".join(item_text(run) for run in runs)
            return joined if not text.strip() or joined == text else text + joined
        return text
    return clean_text(value)


def _entry(value: Any) -> Any:
    """Give a list item or table cell without text/runs a text made of its other fields."""
    if not isinstance(value, dict) or item_text(value).strip():
        return value
    parts = [
        clean_text(value[key]).strip()
        for key in ("title", "label", "name", "content", "value", "description")
        if isinstance(value.get(key), (str, int, float))
    ]
    return {**value, "text": "：".join(part for part in parts if part)}


_CELL_KEYS = {
    "text", "runs", "type", "style", "fill", "background", "color", "text_color", "bold", "italic", "underline",
    "strikethrough", "align", "font_name", "font_size", "font_scale", "border", "col_span", "row_span",
}  # fmt: skip


def is_cell(value: Any) -> bool:
    """Return whether a dictionary is one formatted table cell, not a record."""
    return isinstance(value, dict) and bool({"text", "runs"} & value.keys()) and value.keys() <= _CELL_KEYS


def _column(header: Any) -> tuple[Any, str]:
    """Return a column's heading and the record field it shows."""
    if not isinstance(header, dict) or is_cell(header):
        return header, item_text(header)
    label = next(
        (header[key] for key in ("header", "title", "label", "name", "text", "key", "field") if header.get(key)), ""
    )
    field = next((header[key] for key in ("key", "field", "dataIndex", "name") if header.get(key)), label)
    return clean_text(label), clean_text(field)


def table_parts(rows: list[Any], headers: Any = None) -> tuple[list[Any], list[list[Any]]]:
    """Split a table into its header row, possibly empty, and rows of cells.

    Args:
        rows: Lists, ``{"cells": [...]}``, records keyed by column or single values.
        headers: Column names or ``{"header", "key"}`` objects given separately; they
            also order the records' fields.
    """
    columns = [_column(header) for header in headers] if isinstance(headers, (list, tuple)) else []
    head = [label for label, _ in columns]
    names = [field for _, field in columns]
    rows = [
        row["cells"] if isinstance(row, dict) and isinstance(row.get("cells"), list) else row
        for row in rows
    ]
    records = {
        index: {str(key): value for key, value in row.items()}
        for index, row in enumerate(rows)
        if isinstance(row, dict) and (not is_cell(row) or set(names) & row.keys())
    }
    keys = list(dict.fromkeys(key for record in records.values() for key in record))
    if keys and not set(keys) & set(names):
        # Display names over other field names. Their order is only certain if one
        # record has every field; otherwise the field names are the safe headings.
        full = next((list(record) for record in records.values() if len(record) == len(keys)), [])
        if len(full) == len(names):
            names = full
        else:
            head, names = [], []
    for key in keys:
        if key not in names:
            names.append(key)
            head.append(key)
    result: list[list[Any]] = []
    for index, row in enumerate(rows):
        if index in records:
            result.append([records[index].get(name) for name in names])
        else:
            result.append(list(row) if isinstance(row, (list, tuple)) else [row])
    if head and not records and result[:1] == [head]:
        del result[0]
    return head, result


def table_rows(rows: list[Any], headers: Any = None) -> list[list[Any]]:
    """Return the rows of a table, its header row first if it has one."""
    head, body = table_parts(rows, headers)
    return [head, *body] if head else body


def _body(block: dict) -> Any:
    """Return a block's text or runs, or the ``content`` some models send instead."""
    if item_text(block).strip():
        return block
    return "\n".join(item_text(_entry(item)) for item in _items(block.get("content")))


def _items(value: Any) -> list:
    if isinstance(value, (list, tuple)):
        return list(value)
    return [] if value in (None, "") else [value]


def _hex(value: Any) -> str:
    """Return a six-digit colour without "#", or an empty string."""
    color = str(value or "").strip().lstrip("#").upper()
    return color if len(color) == 6 and not set(color) - set("0123456789ABCDEF") else ""


def _ink(fill: Any) -> str:
    """Return white for text on a dark fill, otherwise no explicit colour."""
    color = _hex(fill)
    if not color:
        return ""
    red, green, blue = (int(color[index : index + 2], 16) for index in (0, 2, 4))
    return "FFFFFF" if red * 299 + green * 587 + blue * 114 < 128000 else ""


def _uses_variant(config: dict, variant: str) -> bool:
    """Return whether header/footer settings ask for a first or even page variant."""
    switch = "different_first_page" if variant == "first" else "different_odd_even"
    return bool(
        config.get(switch)
        or str(config.get(f"{variant}_page_header_text") or "").strip()
        or str(config.get(f"{variant}_page_footer_text") or "").strip()
        or config.get(f"{variant}_page_show_page_number") is not None
    )


def _number(value: Any, default: int, low: int, high: int) -> int:
    """Read an optional number a model may have written in words."""
    try:
        return max(low, min(high, int(value or default)))
    except (TypeError, ValueError, OverflowError):
        return default


def _level(heading: dict) -> int:
    return _number(heading.get("level"), 1, 1, 6)


def _headings(blocks: Any) -> list[tuple[str, int]]:
    """List the text and level of every heading, nested blocks included."""
    found: list[tuple[str, int]] = []
    for block in _items(blocks):
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type") or "").lower()
        if kind == "heading" and item_text(block).strip():
            found.append((item_text(block).strip(), _level(block)))
        elif kind == "group":
            found += _headings(block.get("blocks"))
        elif kind == "columns":
            for column in _items(block.get("columns")):
                if isinstance(column, dict):
                    found += _headings(column.get("blocks"))
        elif kind == "page_template" and isinstance(block.get("data"), dict):
            found += [
                (item_text(section.get("title")).strip(), 1)
                for section in _items(block["data"].get("sections"))
                if isinstance(section, dict)
            ]
    return found


def _asset(base_dir: Path | None, reference: Any) -> Path | None:
    """Resolve a picture reference inside the task's output folder."""
    if base_dir is None:
        return None
    root = Path(base_dir).resolve()
    name = str(reference or "").strip()
    # Uploaded pictures lie in images/, but models also use their bare names.
    for candidate in ((root / name).resolve(), (root / "images" / name).resolve()):
        if root in candidate.parents and candidate.is_file():
            return candidate
    return None


def _unreadable_picture(path: Path) -> str:
    return f"[图片无法读取：{clean_text(path.name)}]"


def _missing_picture(block: dict, key: str) -> str:
    return f"[图片未找到：{clean_text(block.get(key))}]"


class _WordWriter:
    def __init__(self, font: str, accent: str, base_dir: Path | None):
        from docx import Document

        self.doc = Document()
        self._default_page(self.doc.sections[0])
        self.font, self.base_dir = font, base_dir
        self.accent = accent
        self.sections: list[dict] = []
        self.headings: list[tuple[str, int]] = []
        self._use_fonts()

    @staticmethod
    def _default_page(section, landscape: bool = False) -> None:
        from docx.shared import Cm

        sides = (Cm(29.7), Cm(21)) if landscape else (Cm(21), Cm(29.7))
        section.page_width, section.page_height = sides
        for side in ("top", "bottom", "left", "right"):
            setattr(section, side + "_margin", Cm(2))

    def _use_fonts(self) -> None:
        from docx.oxml.ns import qn
        from docx.shared import RGBColor

        for style in self.doc.styles:
            name = style.name
            if name != "Normal" and name != "Title" and not name.startswith("Heading "):
                continue
            style.font.name = self.font
            fonts = style.element.get_or_add_rPr().get_or_add_rFonts()
            # Theme fonts win over explicit names, so they have to go.
            for attribute in list(fonts.attrib):
                if attribute.endswith(("Theme", "theme")):
                    del fonts.attrib[attribute]
            for slot in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
                fonts.set(qn(slot), self.font)
            if name != "Normal":
                style.font.color.rgb = RGBColor.from_string(self.accent)

    # Text -----------------------------------------------------------------
    def _runs(self, paragraph, value: Any, *, bold: bool = False, color: str = ""):
        from docx.shared import Pt, RGBColor

        runs = value.get("runs") if isinstance(value, dict) else None
        text = clean_text(value.get("text")) if isinstance(value, dict) else clean_text(value)
        parts: list[dict] = []
        if isinstance(runs, list) and runs:
            joined = "".join(item_text(run) for run in runs)
            if text.strip() and text != joined:
                parts.append({"text": text})
            parts += [run if isinstance(run, dict) else {"text": run} for run in runs]
        elif text:
            # Table cells carry their own formatting next to the text.
            parts.append({**value, "text": text} if isinstance(value, dict) else {"text": text})
        for part in parts:
            content = clean_text(part.get("text"))
            url = str(part.get("url") or "").strip()
            if url and url != content:
                content += f"（{url}）"
            run = paragraph.add_run(content)
            run.bold = bool(part.get("bold")) or bold or None
            run.italic = bool(part.get("italic")) or None
            run.underline = bool(part.get("underline") or url) or None
            run.font.strike = bool(part.get("strikethrough")) or None
            if part.get("code"):
                run.font.name = "Consolas"
            run_color = _hex(part.get("color")) or _hex(color)
            if run_color:
                run.font.color.rgb = RGBColor.from_string(run_color)
            scale = part.get("font_scale")
            if isinstance(scale, (int, float)) and 0.5 <= scale <= 3:
                run.font.size = Pt(round(11 * scale, 1))
        return paragraph

    def _paragraph(self, target, value: Any, *, style=None, align="", **options):
        paragraph = target.add_paragraph(style=style)
        alignment = _ALIGNMENTS.get(str(align or ""))
        if alignment is not None:
            paragraph.alignment = alignment
        return self._runs(paragraph, value, **options)

    def _list(self, target, items: Any, ordered: bool = False) -> None:
        """Write a list; ordered lists carry explicit numbers and always start at 1."""
        for index, item in enumerate(map(_entry, _items(items)), 1):
            if ordered:
                from docx.shared import Cm, Pt

                paragraph = target.add_paragraph()
                paragraph.paragraph_format.left_indent = Cm(0.9)
                paragraph.paragraph_format.first_line_indent = Cm(-0.6)
                paragraph.paragraph_format.space_after = Pt(4)
                paragraph.add_run(f"{index}. ")
                self._runs(paragraph, item)
            else:
                self._paragraph(target, item, style="List Bullet")

    # Tables and cards -------------------------------------------------------
    def _shade(self, cell, color: str) -> None:
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        color = _hex(color)
        if not color:
            return
        shading = OxmlElement("w:shd")
        shading.set(qn("w:val"), "clear")
        shading.set(qn("w:color"), "auto")
        shading.set(qn("w:fill"), color)
        cell._tc.get_or_add_tcPr().append(shading)

    def _grid(self, target, rows: int, columns: int):
        if target is self.doc:
            table = target.add_table(rows=rows, cols=columns)
        else:
            width = getattr(target, "width", None) or self._text_width()
            table = target.add_table(rows=rows, cols=columns)
            table.autofit = True
            for column in table.columns:
                column.width = int(width / columns)
        table.style = "Table Grid"
        return table

    def _text_width(self):
        section = self.doc.sections[-1]
        return section.page_width - section.left_margin - section.right_margin

    def _table(self, target, block: dict) -> None:
        caption = item_text(block.get("caption") or block.get("title"))
        if caption:
            self._paragraph(target, caption, bold=True)
        # Each entry is (cell value, column span, row span, header flag).
        lines: list[list[tuple[Any, int, int, bool]]] = []
        groups = [group for group in _items(block.get("header_groups")) if isinstance(group, dict)]
        if groups:
            lines.append(
                [(group.get("title"), _number(group.get("span"), 1, 1, 63), 1, True) for group in groups]
            )
        headers, rows = table_parts(_items(block.get("rows")), block.get("headers") or block.get("columns"))
        if headers:
            lines.append([(header, 1, 1, True) for header in headers])
        for row in rows:
            cells = [_entry(cell) for cell in row]
            lines.append(
                [
                    (
                        cell,
                        _number(cell.get("col_span"), 1, 1, 63) if isinstance(cell, dict) else 1,
                        _number(cell.get("row_span"), 1, 1, 9999) if isinstance(cell, dict) else 1,
                        False,
                    )
                    for cell in cells
                ]
            )
        placed: list[tuple[int, int, int, int, Any, bool]] = []
        occupied: set[tuple[int, int]] = set()
        width = len(headers) or max((len(line) for line in lines), default=0)
        for row_index, line in enumerate(lines):
            column = covered = 0
            excess = sum(col_span for _, col_span, _, _ in line) - width
            for value, col_span, row_span, header in line:
                blank = not item_text(value).strip() and col_span == row_span == 1
                if blank and covered and excess > 0:
                    covered, excess = covered - 1, excess - 1
                    continue  # Placeholder written after a cell that spans columns.
                covered = col_span - 1
                if blank and (row_index, column) in occupied:
                    column += 1  # Placeholder written for a merged cell above.
                    continue
                while (row_index, column) in occupied:
                    column += 1
                row_span = min(row_span, len(lines) - row_index)
                # A span must not run into a cell merged down from above.
                free = 1
                while free < col_span and (row_index, column + free) not in occupied:
                    free += 1
                col_span = free
                placed.append((row_index, column, row_span, col_span, value, header))
                occupied.update(
                    (row_index + down, column + right)
                    for down in range(row_span)
                    for right in range(col_span)
                )
                column += col_span
        if not placed:
            return
        columns = max(column for _, column in occupied) + 1
        table = self._grid(target, len(lines), columns)
        # table.cell() rebuilds this list on every call, which is slow for long tables.
        cells = table._cells
        for row_index, column, row_span, col_span, value, header in placed:
            cell = cells[row_index * columns + column]
            if row_span > 1 or col_span > 1:
                last = (row_index + row_span - 1) * columns + column + col_span - 1
                cell = cell.merge(cells[last])
            style = value if isinstance(value, dict) else {}
            fill = self.accent if header else style.get("fill")
            alignment = _ALIGNMENTS.get(str(style.get("align") or ""))
            if alignment is not None:
                cell.paragraphs[0].alignment = alignment
            self._runs(
                cell.paragraphs[0],
                value,
                bold=header or bool(style.get("bold")),
                color=_hex(style.get("text_color")) or _ink(fill),
            )
            self._shade(cell, fill)
        self._gap(target)

    def _gap(self, target) -> None:
        """Keep neighbouring tables apart; Word joins tables with nothing between."""
        from docx.shared import Pt

        paragraph = target.add_paragraph()
        paragraph.paragraph_format.space_after = Pt(0)

    def _box(
        self, target, title: Any, body: list, *, fill: Any = None, title_color: Any = None
    ) -> None:
        """Write a titled, shaded one-cell box; body holds (value, is_list) pairs."""
        table = self._grid(target, 1, 1)
        cell = table.cell(0, 0)
        fill = _hex(fill) or "F3F6FA"
        self._shade(cell, fill)
        paragraph = cell.paragraphs[0]
        used = bool(item_text(title).strip())
        if used:
            self._runs(paragraph, title, bold=True, color=_hex(title_color) or _ink(fill) or self.accent)
        for value, bullet in body:
            if not item_text(value).strip():
                continue
            line = cell.add_paragraph(style="List Bullet" if bullet else None) if used or bullet else paragraph
            if bullet and not used:
                paragraph._p.getparent().remove(paragraph._p)
            used = True
            self._runs(line, value, color=_ink(fill))
        self._gap(target)

    def _metrics(self, target, metrics: Any, defaults: dict | None = None) -> None:
        cards = [card for card in _items(metrics) if isinstance(card, dict)]
        if not cards:
            return
        from docx.shared import Pt

        table = self._grid(target, 1, len(cards))
        for index, card in enumerate(cards):
            cell = table.cell(0, index)
            colors = {**(defaults or {}), **{key: value for key, value in card.items() if value}}
            fill = _hex(colors.get("fill_color")) or "F3F6FA"
            self._shade(cell, fill)
            for key in ("label", "value", "delta", "note"):
                if key in {"delta", "note"} and not item_text(card.get(key)).strip():
                    continue
                line = self._runs(
                    cell.paragraphs[0] if key == "label" else cell.add_paragraph(),
                    card.get(key),
                    bold=key == "value",
                    color=_hex(colors.get(key + "_color")) or _ink(fill),
                )
                if key == "value":
                    for run in line.runs:
                        run.font.size = Pt(16)
        self._gap(target)

    # Pages ------------------------------------------------------------------
    @staticmethod
    def _field_part(paragraph, kind: str, instruction: str = "") -> None:
        """Append the begin, instr, separate or end mark of a field."""
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        if kind == "instr":
            node = OxmlElement("w:instrText")
            node.set(qn("xml:space"), "preserve")
            node.text = instruction
        else:
            node = OxmlElement("w:fldChar")
            node.set(qn("w:fldCharType"), kind)
        paragraph.add_run()._r.append(node)

    def _field(self, paragraph, instruction: str, placeholder: str) -> None:
        self._field_part(paragraph, "begin")
        self._field_part(paragraph, "instr", instruction)
        self._field_part(paragraph, "separate")
        paragraph.add_run(placeholder)
        self._field_part(paragraph, "end")

    def _fill_part(
        self, section, part, config: dict, kind: str, variant: str, *, used: bool
    ) -> bool:
        """Write one header or footer; variant is "", "first_page_" or "even_page_"."""
        from docx.enum.text import WD_TAB_ALIGNMENT
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Pt, RGBColor

        left = clean_text(config.get(f"{kind}_left"))
        right = clean_text(config.get(f"{kind}_right"))
        if not left.strip():
            left = clean_text(config.get(f"{variant}{kind}_text"))
            if variant == "even_page_" and not left.strip():
                left = clean_text(config.get(f"{kind}_text"))
        number = config.get(f"{variant}show_page_number") if variant else None
        if number is None:
            number = config.get("show_page_number")
        if number is False:
            left, right = ("" if "{PAGE}" in text else text for text in (left, right))
        alone = False
        if number and kind == "footer" and "{PAGE}" not in left + right:
            alone = not (left.strip() or right.strip())
            right = f"{right} {{PAGE}}" if right.strip() else "{PAGE}"
        filled = bool(left.strip() or right.strip())
        if not filled and not used:
            return False  # Nothing to write and no earlier section to hide.
        part.is_linked_to_previous = False
        if not filled:
            return True
        paragraph = part.paragraphs[0]
        paragraph.style = self.doc.styles["Normal"]
        paragraph.paragraph_format.space_after = Pt(0)
        if alone:
            paragraph.alignment = _ALIGNMENTS.get(config.get("page_number_align"), 2)
        elif right.strip():
            width = section.page_width - section.left_margin - section.right_margin
            paragraph.paragraph_format.tab_stops.add_tab_stop(width, WD_TAB_ALIGNMENT.RIGHT)
            left += "\t"
        for index, text in enumerate((left + right).split("{PAGE}")):
            if index:
                self._field(paragraph, "PAGE", "1")
            if text:
                paragraph.add_run(text)
        for run in paragraph.runs:
            run.font.size, run.font.color.rgb = Pt(9), RGBColor(0x59, 0x59, 0x59)
        edge = "bottom" if kind == "header" else "top"
        if config.get(f"{kind}_border_{edge}"):
            borders, line = OxmlElement("w:pBdr"), OxmlElement(f"w:{edge}")
            color = _hex(config.get(f"{kind}_border_color")) or "BFBFBF"
            for name, value in (("val", "single"), ("sz", "4"), ("space", "1"), ("color", color)):
                line.set(qn(f"w:{name}"), value)
            borders.append(line)
            paragraph._p.get_or_add_pPr().insert_element_before(
                borders, "w:shd", "w:tabs", "w:suppressAutoHyphens", "w:spacing", "w:ind", "w:jc", "w:rPr"
            )
        return True

    def _finish_sections(self) -> None:
        """Write the headers and footers of every section.

        Each section gets its own parts instead of Word's links to the previous one,
        and odd/even pages are a document-wide switch, so this runs at the end.
        """
        odd_even = any(_uses_variant(config, "even") for config in self.sections)
        if odd_even:
            self.doc.settings.odd_and_even_pages_header_footer = True
        used: set[str] = set()
        for section, config in zip(self.doc.sections, self.sections):
            first = _uses_variant(config, "first")
            section.different_first_page_header_footer = first
            for variant, active in (("", True), ("first_page_", first), ("even_page_", odd_even)):
                if not active:
                    continue
                for kind in ("header", "footer"):
                    name = variant + kind
                    part = getattr(section, name)
                    if self._fill_part(section, part, config, kind, variant, used=name in used):
                        used.add(name)

    def _page_numbers(self, section, config: dict, start: Any = None) -> None:
        """Set the page number format and restart, dropping the inherited ones."""
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        properties = section._sectPr
        for old in properties.findall(qn("w:pgNumType")):
            properties.remove(old)
        number_format = config.get("page_number_format")
        number_format = number_format if number_format in _PAGE_NUMBER_FORMATS else ""
        if not number_format and start is None:
            return
        numbering = OxmlElement("w:pgNumType")
        if number_format:
            numbering.set(qn("w:fmt"), number_format)
        if start is not None:
            numbering.set(qn("w:start"), str(start))
        columns = properties.find(qn("w:cols"))
        if columns is not None:
            columns.addprevious(numbering)
        else:
            properties.append(numbering)

    def open_section(self, config: Any, *, inherit: bool = False) -> dict:
        """Remember the header/footer settings that apply to the newest section."""
        config = {
            key: value
            for key, value in (config if isinstance(config, dict) else {}).items()
            if value is not None
        }
        if inherit:
            # A special first page belongs to one section only.
            base = {
                key: value
                for key, value in self.sections[-1].items()
                if not key.startswith("first_page_") and key != "different_first_page"
            }
            config = {**base, **config}
        self.sections.append(config)
        return config

    def _section(self, block: dict) -> None:
        from docx.enum.section import WD_ORIENT, WD_SECTION
        from docx.shared import Cm

        section = self.doc.add_section(
            {
                "continuous": WD_SECTION.CONTINUOUS,
                "odd_page": WD_SECTION.ODD_PAGE,
                "even_page": WD_SECTION.EVEN_PAGE,
                "new_column": WD_SECTION.NEW_COLUMN,
            }.get(block.get("start_type"), WD_SECTION.NEW_PAGE)
        )
        # A new section copies the page of the previous one; start from the defaults.
        landscape = block.get("page_orientation") == "landscape"
        self._default_page(section, landscape)
        section.orientation = WD_ORIENT.LANDSCAPE if landscape else WD_ORIENT.PORTRAIT
        margins = block.get("margins") if isinstance(block.get("margins"), dict) else {}
        for side in ("top", "bottom", "left", "right"):
            value = margins.get(side + "_cm")
            if isinstance(value, (int, float)) and value > 0:
                setattr(section, side + "_margin", Cm(value))
        config = self.open_section(
            block.get("header_footer"), inherit=block.get("inherit_header_footer") is not False
        )
        start = (block.get("page_number_start") or 1) if block.get("restart_page_numbering") else None
        self._page_numbers(section, config, start)

    def _toc(self, target, block: dict) -> None:
        from docx.shared import Cm, Pt

        if block.get("start_on_new_page"):
            self._page_break(target)
        self._paragraph(target, block.get("title") or "目录", bold=True, color=self.accent)
        levels = _number(block.get("levels"), 3, 1, 6)
        entries = [(text, level) for text, level in self.headings if level <= levels]
        # The field shows this list until the reader updates it to add page numbers;
        # converters such as LibreOffice print it as it is.
        paragraph = target.add_paragraph()
        self._field_part(paragraph, "begin")
        self._field_part(paragraph, "instr", f'TOC \\o "1-{levels}" \\h \\z \\u')
        self._field_part(paragraph, "separate")
        for index, (text, level) in enumerate(entries):
            if index:
                paragraph = target.add_paragraph()
            paragraph.paragraph_format.left_indent = Cm(0.8 * (level - 1))
            paragraph.paragraph_format.space_after = Pt(4)
            paragraph.add_run(text)
        self._field_part(paragraph, "end")

    def _page_break(self, target) -> None:
        from docx.enum.text import WD_BREAK

        target.add_paragraph().add_run().add_break(WD_BREAK.PAGE)

    def _page_template(self, target, block: dict) -> None:
        data = block.get("data") if isinstance(block.get("data"), dict) else {}
        if data.get("name"):
            self._paragraph(target, data.get("name"), style="Title")
            for key in ("headline", "contact_line"):
                if item_text(data.get(key)).strip():
                    self._paragraph(target, data.get(key))
            for section in _items(data.get("sections")):
                if not isinstance(section, dict):
                    self._paragraph(target, section)
                    continue
                self._paragraph(target, section.get("title"), style="Heading 1")
                for entry in _items(section.get("entries")):
                    if not isinstance(entry, dict):
                        self._paragraph(target, entry)
                        continue
                    heading = "　".join(
                        part
                        for part in (item_text(entry.get("heading")), item_text(entry.get("date")))
                        if part
                    )
                    self._paragraph(target, heading, bold=True)
                    if item_text(entry.get("subtitle")).strip():
                        self._paragraph(target, entry.get("subtitle"))
                    self._list(target, entry.get("details"))
                self._list(target, section.get("lines"))
        else:
            self._paragraph(target, data.get("title"), style="Title")
            if item_text(data.get("subtitle")).strip():
                self._paragraph(target, data.get("subtitle"))
            self._box(
                target, data.get("summary_title") or "核心摘要", [(data.get("summary_text"), False)]
            )
            self._metrics(target, data.get("metrics"))
            if item_text(data.get("footer_note")).strip():
                self._paragraph(target, data.get("footer_note"))
        if data.get("auto_page_break"):
            self._page_break(target)

    # Dispatch ---------------------------------------------------------------
    def block(self, value: Any, target=None) -> None:
        """Write one block to the document or into a table cell."""
        target = target if target is not None else self.doc
        if not isinstance(value, dict):
            if item_text(value).strip():
                self._paragraph(target, value)
            return
        kind = str(value.get("type") or "").lower()
        if not kind:
            kind = next(
                (
                    name
                    for key, name in (
                        ("rows", "table"),
                        ("items", "list"),
                        ("bullets", ""),
                        ("metrics", "metric_cards"),
                        ("columns", "columns"),
                        ("blocks", "group"),
                        ("path", "image"),
                    )
                    if value.get(key)
                ),
                "paragraph",
            )
        style = value.get("style") if isinstance(value.get("style"), dict) else {}
        align = style.get("align") or ""
        if kind == "heading":
            self._paragraph(target, value, style=f"Heading {_level(value)}", align=align)
        elif kind == "paragraph" and str(value.get("variant") or "body") != "body":
            self._box(target, value.get("title"), [(_body(value), False)])
        elif kind == "paragraph":
            if item_text(value.get("title")).strip():
                self._paragraph(target, value.get("title"), bold=True)
            body = _body(value)
            if item_text(body).strip():
                self._paragraph(target, body, align=align, bold=style.get("emphasis") == "strong")
        elif kind == "list":
            self._list(target, value.get("items"), bool(value.get("ordered")))
        elif kind == "table":
            self._table(target, value)
        elif kind == "summary_card":
            self._box(
                target,
                value.get("title"),
                [(_body(value), False)]
                + [(_entry(item), True) for item in _items(value.get("items"))],
            )
        elif kind == "accent_box":
            self._box(
                target,
                value.get("title"),
                [(_body(value), False)]
                + [(_entry(item), True) for item in _items(value.get("items"))],
                fill=value.get("fill_color"),
                title_color=value.get("title_color"),
            )
        elif kind == "metric_cards":
            defaults = {key: value.get(key) for key in ("fill_color", "label_color")}
            self._metrics(target, value.get("metrics"), defaults)
        elif kind == "hero_banner":
            table = self._grid(target, 1, 1)
            cell = table.cell(0, 0)
            fill = _hex(value.get("theme_color")) or self.accent
            self._shade(cell, fill)
            color = _hex(value.get("text_color")) or _ink(fill)
            self._runs(cell.paragraphs[0], value.get("title"), bold=True, color=color)
            if item_text(value.get("subtitle")).strip():
                self._runs(
                    cell.add_paragraph(),
                    value.get("subtitle"),
                    color=_hex(value.get("subtitle_color")) or color,
                )
            self._gap(target)
        elif kind == "image":
            self._picture(target, value)
        elif kind == "group":
            for child in _items(value.get("blocks")):
                self.block(child, target)
        elif kind == "columns":
            self._columns(target, value)
        elif kind == "page_break":
            self._page_break(target)
        elif kind == "section_break":
            if target is self.doc:  # A table cell cannot start a new section.
                self._section(value)
        elif kind == "toc":
            self._toc(target, value)
        elif kind == "page_template":
            self._page_template(target, value)
        else:
            self._unknown(target, value)

    def _unknown(self, target, value: dict) -> None:
        """Keep the wording of a block type this writer does not know."""
        for key in ("title", "subtitle", "text", "content", "caption"):
            if item_text(value.get(key)).strip():
                self._paragraph(target, value.get(key), bold=key == "title")
        for key in ("items", "bullets", "points"):
            self._list(target, value.get(key))

    def _picture(self, target, value: dict) -> None:
        from docx.shared import Emu

        path = _asset(self.base_dir, value.get("path"))
        if path is None:
            self._paragraph(target, _missing_picture(value, "path"))
            return
        limit = getattr(target, "width", None) if target is not self.doc else None
        limit = int((limit or self._text_width()) * 0.98)
        paragraph = target.add_paragraph()
        paragraph.alignment = _ALIGNMENTS["center"]
        shape, wanted = _insert_picture(paragraph.add_run().add_picture, path), value.get("width_px")
        if shape is None:
            paragraph.add_run(_unreadable_picture(path))
            return
        width = int(wanted) * 9525 if isinstance(wanted, int) and wanted > 0 else shape.width
        # Long screenshots must fit the page height as well.
        section = self.doc.sections[-1]
        height = section.page_height - section.top_margin - section.bottom_margin - 720000
        width = min(width, limit, int(height * shape.width / shape.height))
        shape.height = Emu(int(shape.height * width / shape.width))
        shape.width = Emu(width)
        if item_text(value.get("caption")).strip():
            self._paragraph(target, value.get("caption"), align="center")

    def _columns(self, target, value: dict) -> None:
        columns = [column for column in _items(value.get("columns")) if isinstance(column, dict)]
        if not columns:
            return
        table = target.add_table(rows=1, cols=len(columns))
        width = getattr(target, "width", None) if target is not self.doc else None
        width = int((width or self._text_width()) / len(columns))
        for index, column in enumerate(columns):
            cell = table.cell(0, index)
            cell.width = width
            first = cell.paragraphs[0]
            for child in _items(column.get("blocks")):
                self.block(child, cell)
            # A cell must end with a paragraph; drop the empty leading one if possible.
            if len(cell.paragraphs) > 1:
                first._p.getparent().remove(first._p)
        self._gap(target)


def _insert_picture(insert: Callable[[Any], Any], path: Path) -> Any:
    """Insert a picture, re-encoding formats the Office libraries do not accept.

    They reject WebP, CMYK pictures and JPEG files without a JFIF or Exif header.
    Returns None if the file is not a readable picture at all.
    """
    try:
        return insert(str(path))
    except Exception:  # noqa: BLE001
        from io import BytesIO

        from PIL import Image

        buffer = BytesIO()
        try:
            with Image.open(path) as image:
                clear = "A" in image.getbands() or "transparency" in image.info
                image.convert("RGBA" if clear else "RGB").save(buffer, "PNG")
            buffer.seek(0)
            return insert(buffer)
        except Exception:  # noqa: BLE001
            return None


def write_docx(
    path: Path,
    payload: dict[str, Any],
    *,
    font: str = "Microsoft YaHei",
    theme: str = "business_report",
    base_dir: Path | None = None,
) -> Path:
    """Write a Word file from a block payload or the simple title/paragraph form.

    Args:
        path: Destination file.
        payload: ``title`` plus ``blocks``, or ``paragraphs``/``text``/``table``.
        font: Font used for body text and headings, Chinese text included.
        theme: Theme name selecting the heading colour.
        base_dir: Folder that picture references are relative to.

    Returns:
        The written path.
    """
    accent = _hex(payload.get("accent_color"))
    writer = _WordWriter(
        font,
        accent or THEME_ACCENTS.get(theme) or THEME_ACCENTS["business_report"],
        base_dir,
    )
    title = clean_text(payload.get("title")).strip()
    blocks = [block for block in _items(payload.get("blocks")) if block not in (None, "")]
    writer._page_numbers(writer.doc.sections[0], writer.open_section(payload.get("header_footer")))
    first = blocks[0] if blocks and isinstance(blocks[0], dict) else {}
    opening = item_text(first).strip() or item_text(first.get("title")).strip()
    # A banner or first heading that repeats the title would print it twice.
    if title and opening != title and first.get("type") != "page_template":
        writer.doc.add_heading(title, level=0)
    writer.headings = _headings(blocks)
    for block in blocks:
        writer.block(block)
    if not blocks:
        paragraphs = [text for text in _items(payload.get("paragraphs")) if item_text(text).strip()]
        if not paragraphs:
            paragraphs = [
                line
                for item in _items(payload.get("text")) or _items(payload.get("content"))
                for line in item_text(_entry(item)).splitlines()
                if line.strip()
            ]
        for paragraph in paragraphs:
            writer.block(paragraph)
        table = payload.get("table")
        if isinstance(table, list) and table:
            writer._table(writer.doc, {"headers": _items(table[0]), "rows": table[1:]})
    writer._finish_sections()
    writer.doc.save(str(path))
    return Path(path)


def _line_count(text: str, width: float, size: int) -> int:
    """Estimate how many lines a text takes; CJK characters are twice as wide."""
    total = 0
    for line in text.split("\n"):
        units = sum(1 if ord(char) > 0x2E7F else 0.55 for char in line) * size
        total += max(1, -int(-units // max(width, size)))
    return total


def _split_line(text: str, width: float, size: int, limit: int = 10) -> list[str]:
    """Split text that would take more than ``limit`` lines into several pieces."""
    if _line_count(text, width, size) <= limit:
        return [text]
    pieces, current, units = [], "", 0.0
    for char in text:
        current += char
        units += 1 if ord(char) > 0x2E7F else 0.55
        if units * size >= width * (limit - 1) and (ord(char) > 0x2E7F or not char.isalnum()):
            pieces.append(current)
            current, units = "", 0.0
        elif units * size >= width * limit:  # One endless word.
            pieces.append(current)
            current, units = "", 0.0
    return [*pieces, current] if current else pieces


def _fit(
    heights: Callable[[int], list[float]], sizes: tuple[int, ...], room: float
) -> tuple[int, list[slice]]:
    """Pick the largest font size that fits, or split at the smallest one."""
    for size in sizes:
        values = heights(size)
        if sum(values) <= room:
            return size, [slice(0, len(values))]
    pages, start, used = [], 0, 0.0
    for index, value in enumerate(values):
        if index > start and used + value > room:
            pages.append(slice(start, index))
            start, used = index, 0.0
        used += value
    return size, [*pages, slice(start, len(values))]


def _paged_slides(slides: list[Any], width: float) -> list[dict[str, Any]]:
    """Turn slide blocks into pages that fit, splitting long text and tables.

    Args:
        slides: Slide blocks.
        width: Usable width in points.

    Returns:
        Pages with ``title``, ``cover``, ``lines``, ``rows`` (header row first),
        ``picture`` and ``size``, the font size of the lines or of the table.
    """
    result: list[dict[str, Any]] = []
    for raw in slides:
        block = raw if isinstance(raw, dict) else {"bullets": [raw]}
        table = block.get("table")
        if isinstance(table, dict):
            block = {**block, "headers": table.get("headers") or table.get("columns"), "rows": table.get("rows")}
        elif isinstance(table, list) and table:
            head, *rest = table_rows(table)
            block = {**block, "headers": head, "rows": rest}
        lines = [
            piece
            for value in (
                block.get("subtitle"),
                *_items(block.get("bullets") or block.get("points") or block.get("content")),
                *_items(block.get("text")),
                *_items(block.get("body")),
            )
            for line in item_text(_entry(value)).splitlines()
            if line.strip()
            for piece in _split_line(line, width - 60, 16)
        ]
        raw_headers, raw_rows = table_parts(_items(block.get("rows")), block.get("headers"))
        headers = [item_text(_entry(cell)) for cell in raw_headers]
        rows = [[item_text(_entry(cell)) for cell in row] for row in raw_rows]
        rows = [row for row in rows if row]
        if rows:
            room = width / max(len(row) for row in (headers, *rows)) - 15
            split = []
            for row in rows:
                cells = [_split_line(cell, room, 12) for cell in row]
                split += [
                    [parts[index] if index < len(parts) else "" for parts in cells]
                    for index in range(max(map(len, cells)))
                ]
            rows = split
        picture = bool(block.get("image_path") or block.get("path"))
        cover = str(block.get("type")) == "title_slide"

        def text_heights(size: int) -> list[float]:
            return [
                _line_count(line, width - 60, size) * size * 1.25 + size * 0.45
                for line in lines  # noqa: B023
            ]

        pages: list[dict[str, Any]] = []
        # A short note stays above the table or picture; longer text gets its own page.
        note = lines if (rows or headers or picture) and sum(text_heights(18)) <= 58 else []
        if lines and not note:
            if cover:
                pages.append({"lines": lines})
            else:
                size, parts = _fit(text_heights, (24, 20, 18, 16), 330)
                pages += [{"lines": lines[part], "size": size} for part in parts]
        if rows or headers:
            columns = max(len(row) for row in (headers, *rows))

            def row_height(row: list[str], size: int) -> float:
                room = width / columns - 15  # noqa: B023
                count = max((_line_count(cell, room, size) for cell in row), default=1)
                return count * size * 1.25 + 8

            size, parts = _fit(
                lambda size: [row_height(row, size) for row in rows],  # noqa: B023
                (16, 14, 12),
                375 - row_height(headers, 16) - (58 if note else 0),
            )
            head = [headers] if headers else []
            pages += [
                {"rows": [*head, *rows[part]], "size": size, "lines": [] if index else note}
                for index, part in enumerate(parts)
            ]
        if picture:
            pages.append({"picture": True, "lines": [] if rows or headers else note})
        title = item_text(block.get("title")).strip()
        for index, page in enumerate(pages or [{}]):
            page["title"] = f"{title}（续）" if index and title else title
            result.append({"block": block, "cover": cover, "lines": [], **page})
    return result


def write_pptx(
    path: Path,
    slides: list[Any],
    *,
    font: str = "Microsoft YaHei",
    base_dir: Path | None = None,
) -> Path:
    """Write a 16:9 deck from title, content, table and picture slides.

    Args:
        path: Destination file.
        slides: Slide blocks as dictionaries.
        font: Font for all slide text.
        base_dir: Folder that picture references are relative to.

    Returns:
        The written path.
    """
    from pptx import Presentation
    from pptx.enum.text import PP_ALIGN
    from pptx.oxml.ns import qn
    from pptx.util import Inches, Pt

    deck = Presentation()
    # The bundled template is 4:3. Its placeholders inherit their boxes from the
    # layouts, so those are stretched together with the page.
    ratio = Inches(13.333) / deck.slide_width
    deck.slide_width = Inches(13.333)
    for holder in (deck.slide_master, *deck.slide_layouts):
        for shape in holder.placeholders:
            if shape._element.spPr.find(qn("a:xfrm")) is not None:
                shape.left, shape.width = int(shape.left * ratio), int(shape.width * ratio)

    def use_font(frame, size: int | None = None) -> None:
        for paragraph in frame.paragraphs:
            for run in paragraph.runs:
                run.font.name = font
                properties = run._r.get_or_add_rPr()
                east = properties.find(qn("a:ea"))
                if east is None:
                    east = properties.makeelement(qn("a:ea"), {})
                    properties.append(east)
                east.set("typeface", font)
                if size:
                    run.font.size = Pt(size)

    for page in _paged_slides(slides, float(Inches(12.1)) / 12700):
        block, cover, rows, lines = page["block"], page["cover"], page.get("rows"), page["lines"]
        picture = page.get("picture") and (block.get("image_path") or block.get("path"))
        # Layouts: 0 title page, 1 title and body, 5 title only.
        slide = deck.slides.add_slide(
            deck.slide_layouts[5 if rows or picture else 0 if cover else 1]
        )
        title = page["title"]
        if title:
            slide.shapes.title.text = title
            use_font(slide.shapes.title.text_frame)
        else:
            slide.shapes.title._element.getparent().remove(slide.shapes.title._element)
        top, height = Inches(1.6), deck.slide_height - Inches(2.1)
        body = next((shape for shape in slide.placeholders if shape.placeholder_format.idx == 1), None)
        if body is not None:
            if lines:
                body.text_frame.text = "\n".join(lines)
                body.text_frame.word_wrap = True
                use_font(body.text_frame, None if cover else page["size"])
            else:
                body._element.getparent().remove(body._element)
        elif lines:
            box = slide.shapes.add_textbox(Inches(0.6), top, deck.slide_width - Inches(1.2), Inches(0.6))
            box.text_frame.word_wrap = True
            box.text_frame.text = "\n".join(lines)
            use_font(box.text_frame, 18)
            top, height = top + Inches(0.8), height - Inches(0.8)
        if rows:
            columns = max(len(row) for row in rows)
            table = slide.shapes.add_table(
                len(rows),
                columns,
                Inches(0.6),
                top,
                deck.slide_width - Inches(1.2),
                min(height, Inches(0.45) * len(rows)),
            ).table
            for row_index, row in enumerate(rows):
                for column, text in enumerate(row):
                    frame = table.cell(row_index, column).text_frame
                    frame.text = text
                    use_font(frame, page["size"])
        if picture:
            source = _asset(base_dir, picture)
            caption = item_text(block.get("caption")).strip()
            if source is None:
                missing = _missing_picture(block, "image_path" if block.get("image_path") else "path")
                caption = f"{caption}\n{missing}".strip()
            elif (
                shape := _insert_picture(
                    lambda item, shapes=slide.shapes: shapes.add_picture(item, 0, top), source
                )
            ) is None:
                caption = f"{caption}\n{_unreadable_picture(source)}".strip()
            else:
                room = height - (Inches(0.6) if caption else 0)
                scale = min((deck.slide_width - Inches(1.2)) / shape.width, room / shape.height)
                shape.width, shape.height = int(shape.width * scale), int(shape.height * scale)
                shape.left = (deck.slide_width - shape.width) // 2
            if caption:
                box = slide.shapes.add_textbox(
                    Inches(0.6),
                    deck.slide_height - Inches(0.95),
                    deck.slide_width - Inches(1.2),
                    Inches(0.6),
                )
                box.text_frame.word_wrap = True
                box.text_frame.text = caption
                for paragraph in box.text_frame.paragraphs:
                    paragraph.alignment = PP_ALIGN.CENTER
                use_font(box.text_frame, 16)
    deck.save(str(path))
    return Path(path)


def _block_payload(block: Any) -> dict[str, Any]:
    """Dump one block, keeping only the header/footer settings that were given."""
    payload = block.model_dump(mode="json")
    if getattr(block, "header_footer", None) is not None:
        payload["header_footer"] = block.header_footer.model_dump(mode="json", exclude_unset=True)
    if getattr(block, "blocks", None):
        payload["blocks"] = [_block_payload(child) for child in block.blocks]
    for column, dumped in zip(getattr(block, "columns", None) or [], payload.get("columns") or []):
        dumped["blocks"] = [_block_payload(child) for child in column.blocks]
    return payload


def write_document(document: Any, path: Path, *, font: str, base_dir: Path | None = None) -> Path:
    """Write a structured Word or PPT session document.

    Args:
        document: ``DocumentModel`` holding the metadata and blocks.
        path: Destination file.
        font: Configured document font.
        base_dir: Folder that picture references are relative to.

    Returns:
        The written path.
    """
    blocks = [_block_payload(block) for block in document.blocks]
    metadata = document.metadata
    if document.format == "ppt":
        return write_pptx(path, blocks, font=font, base_dir=base_dir)
    return write_docx(
        path,
        {
            "title": metadata.title,
            "blocks": blocks,
            "accent_color": metadata.accent_color,
            "header_footer": metadata.header_footer.model_dump(mode="json", exclude_unset=True),
        },
        font=font,
        theme=metadata.theme_name,
        base_dir=base_dir,
    )
