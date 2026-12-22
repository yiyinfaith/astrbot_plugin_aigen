"""Regression tests for the v1.5.10 audit: local Office tools and file reading."""

import importlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import test_video_plugin as behavior

file_inputs = importlib.import_module(behavior.PACKAGE + ".file_inputs")
local = importlib.import_module(behavior.PACKAGE + ".file_local_tools")


def picture() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (120, 60), "red").save(buffer, "PNG")
    return buffer.getvalue()


def all_docx_text(path: Path) -> str:
    """Read every text node, including tables, headers and footers."""
    import re
    import zipfile

    with zipfile.ZipFile(path) as archive:
        parts = [
            archive.read(name).decode("utf-8")
            for name in archive.namelist()
            if name.startswith("word/") and name.endswith(".xml")
        ]
    return "\n".join("".join(re.findall(r"<w:t[ >][^<]*|<w:t>[^<]*", part)) for part in parts)


class LocalToolboxTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        # The Node renderer is an optional build step; these tests cover the default.
        blocked = patch.object(local.NodeDocumentRenderBackend, "is_available", return_value=False)
        blocked.start()
        self.addCleanup(blocked.stop)

    def toolbox(self, files=(), images=(), **config):
        root = Path(tempfile.mkdtemp(dir=self.directory.name))
        box = local.FileLocalToolbox(
            root,
            {"word": {"default_font_name": "SimSun"}, **config},
            [file_inputs.CollectedFile(name, "", data) for name, data in files],
            list(images),
        )
        self.addCleanup(box.close)
        return box

    async def call(self, box, name, **arguments):
        return json.loads(await box.execute_tool(name, arguments))

    async def test_word_blocks_keep_all_content_without_the_node_renderer(self):
        box = self.toolbox(images=[picture()])
        created = await self.call(box, "create_document", title="季度报告", format="word")
        blocks = [
            {"type": "hero_banner", "title": "横幅标题", "subtitle": "横幅副标题"},
            {"type": "heading", "text": "一级标题", "level": 1},
            {"type": "paragraph", "runs": [{"text": "粗体片段", "bold": True}, {"text": "普通片段"}]},
            {"type": "list", "ordered": True, "items": ["第一项", {"runs": [{"text": "片段项"}]}]},
            {"type": "summary_card", "title": "摘要卡片", "items": ["要点甲", "要点乙"]},
            {
                "type": "metric_cards",
                "metrics": [{"label": "营收", "value": "128万", "delta": "+12%", "note": "同比"}],
            },
            {"type": "accent_box", "title": "提示框", "text": "提示正文", "items": ["提示条目"]},
            {
                "type": "table",
                "caption": "表格标题",
                "headers": ["名称", "数量"],
                "rows": [[{"text": "加粗单元格", "bold": True}, "1"], ["第二行", "2"]],
            },
            {"type": "group", "blocks": [{"type": "paragraph", "text": "分组内文字"}]},
            {
                "type": "columns",
                "columns": [
                    {"blocks": [{"type": "paragraph", "text": "左栏文字"}]},
                    {"blocks": [{"type": "table", "headers": ["右栏表头"], "rows": [["右栏单元格"]]}]},
                ],
            },
            {"type": "image", "path": "images/image_1.png", "caption": "图片说明"},
            {
                "type": "section_break",
                "page_orientation": "landscape",
                "header_footer": {"header_text": "页眉文字", "show_page_number": True},
            },
            {"type": "toc", "title": "目录标题"},
            {
                "type": "page_template",
                "template": "business_review_cover",
                "data": {
                    "title": "封面标题",
                    "summary_text": "封面摘要",
                    "metrics": [{"label": "封面指标", "value": "99"}],
                },
            },
        ]
        added = await self.call(
            box, "add_blocks", document_id=created["document_id"], blocks=blocks
        )
        self.assertTrue(added["ok"], added)
        await self.call(box, "finalize_document", document_id=created["document_id"])
        result = await self.call(box, "export_document", document_id=created["document_id"])
        self.assertTrue(result["ok"], result)
        path = box.outputs_dir / result["filename"]
        text = all_docx_text(path)
        for expected in (
            "季度报告 横幅标题 横幅副标题 一级标题 粗体片段 普通片段 第一项 片段项 摘要卡片 要点甲 要点乙 "
            "营收 128万 +12% 同比 提示框 提示正文 提示条目 表格标题 名称 加粗单元格 第二行 分组内文字 左栏文字 "
            "右栏表头 右栏单元格 图片说明 页眉文字 目录标题 封面标题 封面摘要 封面指标 99"
        ).split():
            self.assertIn(expected, text)

        from docx import Document
        from docx.oxml.ns import qn

        document = Document(str(path))
        self.assertEqual(len(document.inline_shapes), 1)
        self.assertEqual(document.sections[-1].orientation, 1)
        fonts = document.styles["Normal"].element.rPr.rFonts
        self.assertEqual(fonts.get(qn("w:eastAsia")), "SimSun")
        self.assertIsNone(fonts.get(qn("w:asciiTheme")))

    async def test_word_themes_differ_and_repeated_titles_print_once(self):
        colours = set()
        for theme in sorted(local.SUPPORTED_THEMES):
            box = self.toolbox()
            created = await self.call(
                box, "create_document", title="标题", format="word", theme_name=theme
            )
            await self.call(
                box,
                "add_blocks",
                document_id=created["document_id"],
                blocks=[{"type": "heading", "text": "标题", "level": 1}],
            )
            result = await self.call(box, "export_document", document_id=created["document_id"])
            from docx import Document

            document = Document(str(box.outputs_dir / result["filename"]))
            self.assertEqual([p.text for p in document.paragraphs], ["标题"])
            colours.add(str(document.styles["Heading 1"].font.color.rgb))
        self.assertEqual(len(colours), 3)

    async def test_simple_word_file_keeps_body_when_a_title_is_given(self):
        box = self.toolbox()
        result = await self.call(
            box,
            "create_office_file",
            filename="说明.doc",
            file_type="word",
            content=json.dumps({"title": "通知", "content": "第一行\n第二行"}, ensure_ascii=False),
        )
        self.assertEqual(result["filename"], "说明.docx")
        text = all_docx_text(box.outputs_dir / result["filename"])
        for expected in ("通知", "第一行", "第二行"):
            self.assertIn(expected, text)

    async def test_merged_cells_unknown_blocks_and_missing_pictures(self):
        box = self.toolbox()
        blocks = [
            {
                "type": "table",
                "headers": ["甲", "乙", "丙"],
                "rows": [[{"text": "跨两行", "row_span": 2}, {"text": "跨两列", "col_span": 2}], ["", "2", "3"]],
            },
            {"type": "callout", "title": "未知块", "text": "未知正文", "items": ["未知条目"]},
            {"type": "image", "path": "../../secret.png"},
            "纯文字块",
        ]
        result = await self.call(
            box,
            "create_office_file",
            filename="a.docx",
            file_type="docx",
            content=json.dumps(blocks, ensure_ascii=False),
        )
        self.assertTrue(result["ok"], result)
        from docx import Document

        document = Document(str(box.outputs_dir / "a.docx"))
        table = document.tables[0]
        self.assertEqual(table.cell(1, 0).text, table.cell(2, 0).text)
        self.assertEqual(table.cell(1, 1).text, table.cell(1, 2).text)
        self.assertEqual((table.cell(2, 1).text, table.cell(2, 2).text), ("2", "3"))
        text = all_docx_text(box.outputs_dir / "a.docx")
        for expected in ("未知块", "未知正文", "未知条目", "图片未找到", "纯文字块"):
            self.assertIn(expected, text)

    async def test_slides_keep_tables_and_pictures(self):
        box = self.toolbox(images=[picture()])
        created = await self.call(box, "create_document", title="汇报", format="ppt")
        added = await self.call(
            box,
            "add_slides",
            document_id=created["document_id"],
            slides=[
                {"type": "title_slide", "title": "封面", "subtitle": "副标题"},
                {"type": "content_slide", "title": "要点", "bullets": ["甲", "乙"]},
                {"type": "table_slide", "title": "数据", "headers": ["列一", "列二"], "rows": [["1", "2"]]},
                {"type": "image_slide", "title": "图", "image_path": "images/image_1.png", "caption": "图注"},
            ],
        )
        self.assertTrue(added["ok"], added)
        result = await self.call(box, "export_document", document_id=created["document_id"])
        content = await self.call(box, "read_file", filename=result["filename"])
        for expected in ("封面", "副标题", "甲", "乙", "列一 | 列二", "1 | 2", "图注"):
            self.assertIn(expected, content["content"])

        from pptx import Presentation

        deck = Presentation(str(box.outputs_dir / result["filename"]))
        self.assertEqual(len(deck.slides), 4)
        shapes = list(deck.slides[3].shapes)
        self.assertTrue(any(shape.shape_type == 13 for shape in shapes))
        for slide in deck.slides:
            for shape in slide.shapes:
                self.assertGreaterEqual(shape.left, 0)
                self.assertLessEqual(shape.left + shape.width, deck.slide_width)
                self.assertLessEqual(shape.top + shape.height, deck.slide_height)

    async def test_rows_without_a_row_number_are_appended(self):
        box = self.toolbox()
        book = await self.call(box, "create_workbook", title="销售", sheets=["明细"])
        base = {"workbook_id": book["workbook_id"], "sheet_name": "明细"}
        first = await self.call(box, "write_rows", **base, rows=[["编号", "金额"], ["001", "12.5"]])
        second = await self.call(box, "write_rows", **base, rows=[["120", "8"], ["'7", "-3"]])
        self.assertEqual((first["written_rows"], first["next_row"]), ("1-2", 3))
        self.assertEqual((second["written_rows"], second["next_row"]), ("3-4", 5))
        fixed = await self.call(box, "write_rows", **base, rows=[["改", "1"]], start_row=1)
        self.assertEqual((fixed["written_rows"], fixed["next_row"]), ("1-1", 5))
        result = await self.call(box, "export_workbook", workbook_id=book["workbook_id"])

        import openpyxl

        sheet = openpyxl.load_workbook(str(box.outputs_dir / result["filename"]))["明细"]
        self.assertEqual(
            [list(row) for row in sheet.iter_rows(values_only=True)],
            [["改", 1], ["001", 12.5], ["120", 8], ["7", -3]],
        )

    def test_numeric_text_becomes_numbers_only_when_lossless(self):
        self.assertEqual(
            local._typed_rows([["12", "007", "123456789012345678", "1,234", True, None, "'5"]]),
            [[12, "007", "123456789012345678", "1,234", True, None, "5"]],
        )
        # One padded code keeps its whole column as text.
        self.assertEqual(local._typed_rows([["010"], ["200"]]), [["010"], ["200"]])
        self.assertEqual(
            local._typed_rows([["价格"], ["99.5"], ["100.00"], ["3"]]), [["价格"], [99.5], [100.0], [3]]
        )
        self.assertEqual(local._typed_rows([["版本"], ["1.2"], ["1.10"]])[2], ["1.10"])
        precise = [["1.234567890123456789"], ["12345678901.123456"]]
        self.assertEqual(local._typed_rows(precise), precise)

    async def test_columns_are_typed_as_a_whole_when_exported(self):
        import openpyxl

        box = self.toolbox()
        book = (await self.call(box, "create_workbook", title="名单"))["workbook_id"]
        for rows in ([["编号", "金额"], ["001", "9.50"]], [["100", "20.00"]]):
            await self.call(box, "write_rows", workbook_id=book, sheet_name="表", rows=rows)
        done = await self.call(box, "export_workbook", workbook_id=book)
        sheet = openpyxl.load_workbook(box.outputs_dir / done["filename"]).active
        self.assertEqual([c.value for c in sheet["A"]], ["编号", "001", "100"])
        self.assertEqual([c.value for c in sheet["B"]], ["金额", 9.5, 20])
        self.assertEqual(sheet["B2"].number_format, "0.00")
        done = await self.call(
            box,
            "create_office_file",
            filename="a.xlsx",
            file_type="excel",
            content="| 产品 | 金额 |\n|---|---|\n| A | 120 |",
        )
        sheet = openpyxl.load_workbook(box.outputs_dir / done["filename"]).active
        self.assertEqual(sheet["B2"].value, 120)

    def sections(self, blocks, header_footer=None):
        """Return the section XML and the text and field codes of each header/footer."""
        import re

        from docx import Document

        path = Path(self.directory.name) / "sections.docx"
        local.write_docx(path, {"blocks": blocks, "header_footer": header_footer or {}})
        result = []
        for section in Document(str(path)).sections:
            parts = {}
            for name in ("header", "footer", "first_page_footer", "even_page_footer", "first_page_header"):
                part = getattr(section, name)
                xml = "" if part.is_linked_to_previous else part._element.xml
                parts[name] = "".join(re.findall(r"<w:(?:t|instrText)(?: [^>]*)?>([^<]*)", xml))
            result.append((section._sectPr.xml, parts))
        return result

    def test_page_number_settings_do_not_leak_between_sections(self):
        body = {"type": "paragraph", "text": "正文"}
        roman = {"page_number_format": "upperRoman", "different_first_page": True, "first_page_header_text": "封面"}
        found = self.sections(
            [
                body,
                {"type": "section_break", "restart_page_numbering": True, "header_footer": roman},
                body,
                {
                    "type": "section_break",
                    "restart_page_numbering": True,
                    "header_footer": {"page_number_format": "decimal"},
                },
                body,
                {"type": "section_break"},
                {"type": "section_break", "inherit_header_footer": False},
                body,
            ],
            {"header_text": "H", "show_page_number": True},
        )
        self.assertEqual([xml.count("<w:pgNumType") for xml, _ in found], [0, 1, 1, 1, 0])
        self.assertIn('w:fmt="upperRoman"', found[1][0])
        self.assertIn('w:fmt="decimal"', found[2][0])
        self.assertNotIn("w:start=", found[3][0])
        self.assertLess(found[2][0].index("<w:pgNumType"), found[2][0].index("<w:cols"))
        self.assertEqual(["<w:titlePg" in xml for xml, _ in found], [False, True, False, False, False])
        self.assertEqual([parts["header"] for _, parts in found], ["H", "H", "H", "H", ""])
        self.assertEqual(found[1][1]["first_page_header"], "封面")
        # The number falls back to the general setting on special pages.
        self.assertIn("PAGE", found[1][1]["first_page_footer"])
        self.assertNotIn("PAGE", found[4][1]["footer"])

    def test_even_pages_and_page_placeholders(self):
        config = {"footer_text": "F", "show_page_number": True, "different_odd_even": True}
        parts = self.sections([{"type": "paragraph", "text": "正文"}], config)[0][1]
        self.assertEqual(parts["footer"], parts["even_page_footer"])
        self.assertTrue(parts["footer"].startswith("F") and "PAGE" in parts["footer"])
        parts = self.sections([], {"footer_right": "第 {PAGE} 页"})[0][1]
        self.assertEqual(parts["footer"], "第 PAGE1 页")

    async def test_unusual_and_broken_pictures_do_not_stop_the_export(self):
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("CMYK", (60, 40)).save(buffer, "JPEG")
        bare = io.BytesIO()
        Image.new("RGB", (60, 40), "blue").save(bare, "JPEG")
        # Drop the JFIF segment, as some cameras and tools do.
        data = bare.getvalue()
        bare_jpeg = data[:2] + data[4 + int.from_bytes(data[4:6], "big") :]
        box = self.toolbox(images=[picture()])
        for name, content in (("a.jpg", buffer.getvalue()), ("b.jpg", bare_jpeg), ("c.jpg", b"no")):
            (box.outputs_dir / name).write_bytes(content)
        blocks = [{"type": "image", "path": name} for name in ("a.jpg", "b.jpg", "c.jpg")]
        done = await self.call(
            box, "create_office_file", filename="p.docx", file_type="word", content=json.dumps({"blocks": blocks})
        )
        self.assertTrue(done["ok"], done)
        path = box.outputs_dir / "p.docx"
        from docx import Document

        self.assertEqual(len(Document(str(path)).inline_shapes), 2)
        self.assertIn("图片无法读取：c.jpg", all_docx_text(path))

    async def test_field_aliases_and_dark_cards(self):
        box = self.toolbox()
        blocks = [
            {"type": "heading", "title": "别名标题"},
            {"type": "table", "headers": ["甲", "乙"], "rows": [{"cells": ["一", "二"]}]},
            {
                "type": "metric_cards",
                "metrics": [{"label": "营收", "value": "128", "fill_color": "1F4E79", "value_color": "FFCC00"}],
            },
        ]
        done = await self.call(
            box, "create_office_file", filename="n.docx", file_type="word", content=json.dumps({"blocks": blocks})
        )
        self.assertTrue(done["ok"], done)
        path = box.outputs_dir / "n.docx"
        text = all_docx_text(path)
        for part in ("别名标题", "一", "二", "营收"):
            self.assertIn(part, text)
        from docx import Document

        card = Document(str(path)).tables[-1].cell(0, 0).paragraphs
        self.assertEqual([str(p.runs[0].font.color.rgb) for p in card], ["FFFFFF", "FFCC00"])

    async def test_quoted_formulas_stay_text(self):
        import openpyxl

        box = self.toolbox()
        book = (await self.call(box, "create_workbook", title="t"))["workbook_id"]
        await self.call(box, "write_rows", workbook_id=book, sheet_name="s", rows=[["a"], ["'=1+1"]])
        first = await self.call(box, "export_workbook", workbook_id=book)
        second = await self.call(
            box,
            "create_office_file",
            filename="b.xlsx",
            file_type="excel",
            content=json.dumps({"sheets": [{"name": "s", "data": [["a"], ["'=1+1"], ["=1+1"]]}]}),
        )
        for done in (first, second):
            cell = openpyxl.load_workbook(box.outputs_dir / done["filename"]).active["A2"]
            self.assertEqual((cell.value, cell.data_type), ("=1+1", "s"))
        sheet = openpyxl.load_workbook(box.outputs_dir / "b.xlsx").active
        self.assertEqual(sheet["A3"].data_type, "f")

    def test_colour_names_span_placeholders_and_nested_templates(self):
        from docx import Document

        path = Path(self.directory.name) / "x.docx"
        cover = {"type": "page_template", "data": {"title": "栏内标题", "summary_text": "摘要"}}
        local.write_docx(
            path,
            {
                "title": "x",
                "accent_color": "purple",
                "blocks": [
                    {
                        "type": "table",
                        "headers": ["a", "b", "c"],
                        "rows": [[{"text": "A", "col_span": 2}, "", "B"], [{"text": "C", "col_span": 2}, ""]],
                    },
                    {"type": "columns", "columns": [{"blocks": [cover]}, {"blocks": []}]},
                ],
            },
        )
        table, columns = Document(str(path)).tables
        self.assertEqual(len(table.columns), 3)
        self.assertEqual([cell.text for cell in table.rows[1].cells], ["A", "A", "B"])
        self.assertIn("栏内标题", columns.cell(0, 0).text)

    def test_table_of_contents_lists_the_headings(self):
        import re

        from docx import Document

        path = Path(self.directory.name) / "toc.docx"
        headings = [{"type": "heading", "text": text, "level": level} for text, level in (("一", 1), ("二", 2), ("三", 4))]
        local.write_docx(path, {"blocks": [{"type": "toc"}, headings[0], {"type": "group", "blocks": headings[1:]}]})
        document = Document(str(path))
        self.assertEqual([p.text for p in document.paragraphs], ["目录", "一", "二", "一", "二", "三"])
        marks = re.findall(r'w:fldCharType="(\w+)"', document.element.xml)
        self.assertEqual(marks, ["begin", "separate", "end"])

    async def test_long_slides_continue_on_the_next_one(self):
        from pptx import Presentation

        box = self.toolbox()
        deck = (await self.call(box, "create_document", title="汇报", format="ppt"))["document_id"]
        rows = [[f"行{index}", "说明" * (index % 40)] for index in range(40)]
        await self.call(
            box,
            "add_slides",
            document_id=deck,
            slides=[
                {"type": "table_slide", "title": "数据", "headers": ["名称", "说明"], "rows": rows},
                {"type": "content_slide", "title": "要点", "bullets": ["很长的要点内容" * 12] * 12},
            ],
        )
        done = await self.call(box, "export_document", document_id=deck, output_filename="d.pptx")
        slides = list(Presentation(str(box.outputs_dir / done["filename"])).slides)
        tables = [shape.table for slide in slides for shape in slide.shapes if shape.has_table]
        self.assertGreater(len(tables), 1)
        self.assertTrue(all(table.cell(0, 0).text == "名称" for table in tables))
        names = [row.cells[0].text for table in tables for row in list(table.rows)[1:]]
        self.assertEqual(names, [f"行{index}" for index in range(40)])
        titles = [slide.shapes.title.text for slide in slides]
        self.assertIn("数据（续）", titles)
        self.assertIn("要点（续）", titles)

    def test_powerpoint_reader_covers_tables_and_groups(self):
        from types import SimpleNamespace as Shape

        office = importlib.import_module(behavior.PACKAGE + ".office_engine.utils")

        def text(value):
            return Shape(HasText=bool(value), TextRange=Shape(Text=value))

        def box(value):
            return Shape(Type=17, HasTable=False, HasTextFrame=True, TextFrame=text(value))

        table = Shape(
            Rows=Shape(Count=1), Columns=Shape(Count=2), Cell=lambda row, column: Shape(Shape=box(f"{row}{column}"))
        )
        shapes = [
            box("标题"),
            Shape(Type=6, GroupItems=[box("组内"), box("")]),
            Shape(Type=19, HasTable=True, Table=table),
        ]
        self.assertEqual(list(office._extract_com_shape_texts(shapes)), ["标题", "组内", "11\t12"])

    def write(self, *blocks, **payload):
        from docx import Document

        path = Path(self.directory.name) / "w.docx"
        local.write_docx(path, {"blocks": list(blocks), **payload})
        return Document(str(path))

    def test_loosely_written_blocks_keep_their_text(self):
        document = self.write(
            {"type": "summary_card", "title": "S", "text": "卡片正文"},
            {"type": "paragraph", "variant": "summary_box", "content": "框内正文"},
            {"type": "list", "items": [{"content": "甲"}, {"title": "乙", "description": "丙"}]},
            {"type": "table", "rows": [[{"value": 5}, {"content": "格"}]]},
            {"type": "page_template", "data": {"name": "N", "sections": ["附注", {"title": "s", "entries": ["条目"]}]}},
        )
        text = document.element.xml
        for part in ("卡片正文", "框内正文", "甲", "乙：丙", ">5<", "格", "附注", "条目"):
            self.assertIn(part, text)
        document = self.write(*({"type": "heading", "text": "h", "level": level} for level in ("2", 7, None, "x")))
        self.assertEqual(
            [p.style.name for p in document.paragraphs], ["Heading 2", "Heading 6", "Heading 1", "Heading 1"]
        )

    def test_page_layout_returns_to_the_defaults(self):
        document = self.write(
            {"type": "paragraph", "text": "a"},
            {"type": "section_break", "page_orientation": "landscape", "margins": {"left_cm": 6}},
            {"type": "section_break"},
        )
        pages = [(s.page_width > s.page_height, round(s.left_margin.cm)) for s in document.sections]
        self.assertEqual(pages, [(False, 2), (True, 6), (False, 2)])

    def test_long_pictures_and_long_tables(self):
        from time import perf_counter

        from docx import Document
        from PIL import Image

        folder = Path(self.directory.name)
        Image.new("RGB", (60, 600)).save(folder / "tall.png")
        path = folder / "p.docx"
        local.write_docx(path, {"blocks": [{"type": "image", "path": "tall.png", "width_px": 600}]}, base_dir=folder)
        shape = Document(str(path)).inline_shapes[0]
        self.assertLess(shape.height.cm, 25.7)
        self.assertAlmostEqual(shape.height / shape.width, 10, places=1)
        started = perf_counter()
        self.write({"type": "table", "rows": [[str(row)] * 8 for row in range(400)]})
        self.assertLess(perf_counter() - started, 20)

    async def test_files_with_the_same_title_do_not_replace_each_other(self):
        box = self.toolbox()
        names = []
        for value in ("甲", "乙"):
            book = (await self.call(box, "create_workbook", title="周报"))["workbook_id"]
            await self.call(box, "write_rows", workbook_id=book, sheet_name="s", rows=[[value]])
            names.append((await self.call(box, "export_workbook", workbook_id=book))["filename"])
        self.assertEqual(names, ["周报.xlsx", "周报_2.xlsx"])
        names = []
        for value in ("甲", "乙"):
            doc = (await self.call(box, "create_document", title="周报"))["document_id"]
            await self.call(box, "add_blocks", document_id=doc, blocks=[{"type": "paragraph", "text": value}])
            for _ in range(2):
                names.append((await self.call(box, "export_document", document_id=doc))["filename"])
        self.assertEqual(names, ["周报.docx"] * 2 + ["周报_2.docx"] * 2)

    async def test_content_shapes_models_really_send(self):
        import openpyxl
        from docx import Document
        from pptx import Presentation

        box = self.toolbox()

        async def create(name, kind, content):
            return await self.call(box, "create_office_file", filename=name, file_type=kind, content=content)

        for content in ({"data": [["a"], ["1"]]}, {"headers": ["a"], "rows": [["1"]]}, [["a"], ["1"]]):
            done = await create("a.xlsx", "excel", content)
            sheet = openpyxl.load_workbook(box.outputs_dir / done["filename"]).active
            self.assertEqual([c.value for c in sheet["A"]], ["a", 1])
        self.assertFalse((await create("e.xlsx", "excel", {"title": "空"}))["ok"])
        await create("l.docx", "word", ["第一段", "第二段"])
        paragraphs = Document(str(box.outputs_dir / "l.docx")).paragraphs
        self.assertEqual([p.text for p in paragraphs], ["第一段", "第二段"])
        await create("l.pptx", "ppt", [{"title": "页", "content": ["点"]}, "单独一页"])
        self.assertEqual(len(Presentation(str(box.outputs_dir / "l.pptx")).slides), 2)

    async def test_simple_fields_are_never_lost(self):
        import openpyxl
        from pptx import Presentation

        box = self.toolbox()

        async def create(name, kind, content):
            return await self.call(
                box, "create_office_file", filename=name, file_type=kind, content=json.dumps(content)
            )

        table = {"type": "table", "title": "表名", "headers": ["A"], "rows": [["格"]]}
        for content, expected in (
            ({"title": "X", "paragraphs": ["段落"], "blocks": [table]}, ("X", "段落", "表名", "格")),
            ({"title": "T", "paragraphs": ["p"], "table": {"headers": ["头"], "rows": [["格"]]}}, ("p", "头", "格")),
            ([{"title": "列表标题", "paragraphs": ["正文"]}], ("列表标题", "正文")),
            ([{"title": "甲", "paragraphs": ["一"]}, {"title": "乙", "table": [["二"]]}], ("甲", "一", "乙", "二")),
            ({"paragraphs": ["a\ud83d b"]}, ("a b",)),
        ):
            with self.subTest(content=str(content)[:40]):
                done = await create("s.docx", "word", content)
                self.assertTrue(done["ok"], done)
                text = all_docx_text(box.outputs_dir / "s.docx")
                for part in expected:
                    self.assertIn(part, text)
        for content in (
            {"title": "T", "content": ["正文"]},
            {"slides": [{"title": "T", "bullets": ["正文"]}]},
        ):
            await create("s.pptx", "ppt", content)
            slides = Presentation(str(box.outputs_dir / "s.pptx")).slides
            texts = [shape.text_frame.text for shape in slides[0].shapes]
            self.assertEqual((len(slides), texts), (1, ["T", "正文"]))
        self.assertFalse((await create("n.pptx", "ppt", {"title": "T"}))["ok"])
        await create("s.xlsx", "excel", {"sheets": [{"name": "数据", "data": [["a\ud83d"]]}, {"name": "备注"}]})
        self.assertEqual(openpyxl.load_workbook(box.outputs_dir / "s.xlsx").sheetnames, ["数据", "备注"])
        failed = await create("s.xlsx", "excel", {"sheets": [{"name": "坏", "data": "x"}]})
        self.assertIn("坏", failed["error"])

    async def test_records_become_tables(self):
        import openpyxl

        box = self.toolbox()
        records = [{"姓名": "张三", "分数": "90"}, {"分数": "80", "姓名": "李四"}]
        await self.call(box, "create_office_file", filename="r.xlsx", file_type="excel", content=json.dumps(records))
        sheet = openpyxl.load_workbook(box.outputs_dir / "r.xlsx").active
        self.assertEqual(
            [list(row) for row in sheet.iter_rows(values_only=True)], [["姓名", "分数"], ["张三", 90], ["李四", 80]]
        )
        for content in (records, json.dumps(records), "姓名,分数\n张三,90\n李四,80\n"):
            await self.call(box, "create_office_file", filename="r.csv", file_type="csv", content=content)
            text = (box.outputs_dir / "r.csv").read_text("utf-8-sig")
            self.assertEqual(text, "姓名,分数\n张三,90\n李四,80\n")
        table = self.write({"type": "table", "headers": ["姓名", "分数"], "rows": records}).tables[0]
        self.assertEqual([cell.text for cell in table.rows[2].cells], ["李四", "80"])
        header = [["渠道", "Conversion Rate", "Monthly Sales", "Updated Price", "代码行数"]]
        typed = local._typed_rows([*header, ["A", "0.12", "10.5", "3.5", "1.5"]])[1]
        self.assertEqual(typed, ["A", 0.12, 10.5, 3.5, 1.5])

    def slides(self, *slides):
        from pptx import Presentation

        path = Path(self.directory.name) / "deck.pptx"
        local.write_pptx(path, list(slides), base_dir=Path(self.directory.name))
        return list(Presentation(str(path)).slides)

    def test_slide_text_is_split_once_and_never_covered(self):
        (Path(self.directory.name) / "p.png").write_bytes(picture())

        def texts(slide):
            return "\n".join(shape.text_frame.text for shape in slide.shapes if shape.has_text_frame)

        found = self.slides(
            {"title": "T", "content": "\n".join(f"第{index}行" for index in range(40)), "body": "结尾", "subtitle": "副题"}
        )
        self.assertGreater(len(found), 1)
        everything = "\n".join(map(texts, found))
        for part in ("副题", "结尾", "第0行", "第39行"):
            self.assertEqual(everything.split("\n").count(part), 1)
        found = self.slides({"title": "T", "content": [{"title": "要点", "description": "说明"}, "普通"]})
        self.assertIn("要点：说明\n普通", texts(found[0]))
        found = self.slides(
            {"title": "T", "bullets": ["要点"] * 8, "headers": ["A"], "rows": [["1"]], "image_path": "p.png"}
        )
        self.assertEqual(
            [(any(s.has_table for s in f.shapes), any(s.shape_type == 13 for s in f.shapes)) for f in found],
            [(False, False), (True, False), (False, True)],
        )
        found = self.slides({"title": "T", "subtitle": "说明", "headers": ["A"], "rows": [["1"]]})
        self.assertEqual(len(found), 1)

    async def test_text_that_reached_no_file_is_reported(self):
        box = self.toolbox()

        async def create(name, content):
            return await self.call(
                box, "create_office_file", filename=name, file_type=name[-4:], content=json.dumps(content)
            )

        done = await create("a.docx", {"blocks": [{"type": "heading", "text": "标题", "level": "1", "旁注": "丢失的话"}]})
        self.assertEqual((done["ok"], done["missing_text"]), (True, ["丢失的话"]))
        done = await create("a.pptx", {"slides": [{"title": "页", "content": ["点"], "备注": "丢失的话"}]})
        self.assertEqual(done["missing_text"], ["丢失的话"])
        clean = [
            {"type": "columns", "columns": [{"blocks": [{"type": "accent_box", "title": "框", "text": "A & <B>"}]}]},
            {"type": "paragraph", "runs": [{"text": "前"}, {"text": "后"}], "style": {"align": "center"}},
            {"type": "page_template", "data": {"title": "封面", "summary_text": "摘要"}},
        ]
        self.assertNotIn("missing_text", await create("b.docx", {"title": "题", "blocks": clean}))
        long = "这是没有换行的长段落，" * 300
        self.assertNotIn("missing_text", await create("b.pptx", {"slides": [{"title": "页", "content": [long]}]}))

    async def test_records_and_aliases_in_word_and_ppt(self):
        from docx import Document
        from pptx import Presentation

        box = self.toolbox()
        records = [{"姓名": "甲", "年龄": 1}, {"姓名": "乙", "年龄": 2}]

        async def create(name, content):
            done = await self.call(
                box, "create_office_file", filename=name, file_type=name[-4:], content=json.dumps(content)
            )
            self.assertTrue(done["ok"], done)
            self.assertNotIn("missing_text", done)
            return box.outputs_dir / name

        for content in (records, {"title": "T", "table": records}, {"table": records, "blocks": [{"type": "toc", "levels": "all"}]}):
            table = Document(str(await create("r.docx", content))).tables[0]
            self.assertEqual([[c.text for c in row.cells] for row in table.rows], [["姓名", "年龄"], ["甲", "1"], ["乙", "2"]])
        text = all_docx_text(
            await create(
                "h.docx",
                {"blocks": [{"heading": "一、概述", "paragraphs": ["p1"]}, {"text": "前言", "table": [["a"], ["b"]]}]},
            )
        )
        for part in ("一、概述", "p1", "前言", "b"):
            self.assertIn(part, text)
        for slide in ({"title": "t", "text": "hello"}, {"title": "t", "table": [["a", "b"], ["1", "2"]]}, {"title": "t", "rows": [[]]}):
            await create("t.pptx", {"slides": [slide]})
        path = await create("t.pptx", {"slides": [{"title": "t", "headers": ["a"], "rows": [["长" * 3000]]}]})
        tables = [s.table for slide in Presentation(str(path)).slides for s in slide.shapes if s.has_table]
        self.assertGreater(len(tables), 1)
        self.assertEqual("".join(r.cells[0].text for t in tables for r in list(t.rows)[1:]), "长" * 3000)

    def test_spans_do_not_swallow_cells_merged_from_above(self):
        table = self.write(
            {
                "type": "table",
                "headers": ["a", "b", "c"],
                "rows": [["1", {"text": "x", "row_span": 2}, "2"], [{"text": "wide", "col_span": 2}, "z"]],
            }
        ).tables[0]
        self.assertEqual([cell.text for cell in table.rows[1].cells], ["1", "x", "2"])
        self.assertEqual([cell.text for cell in table.rows[2].cells], ["wide", "x", "z"])

    async def test_text_and_code_files_keep_their_extension(self):
        box = self.toolbox()
        for name, kind in (("Main.java", "java"), ("a.svg", ""), ("a.tsv", "tsv"), ("run.sh", "txt"), ("v1.0 说明.txt", "")):
            done = await self.call(box, "create_office_file", filename=name, file_type=kind, content="x")
            self.assertEqual(done.get("filename"), name)
        done = await self.call(box, "create_office_file", filename="总结.v2", file_type="md", content="x")
        self.assertEqual(done["filename"], "总结.v2.md")
        self.assertFalse((await self.call(box, "create_office_file", filename="a.zip", file_type="", content="x"))["ok"])

    async def test_every_number_shows_as_it_was_written(self):
        import openpyxl

        rows = [["项目", "2023", "2024.10", "长度"], ["甲", "1.50", "2.30", "1.5"], ["乙", "100", "3", "1.50"]]
        box = self.toolbox()
        book = (await self.call(box, "create_workbook", title="a"))["workbook_id"]
        await self.call(box, "write_rows", workbook_id=book, sheet_name="s", rows=rows)
        await self.call(box, "export_workbook", workbook_id=book, output_filename="a.xlsx")
        content = json.dumps([{"name": "s", "rows": rows}])
        await self.call(box, "create_office_file", filename="b.xlsx", file_type="excel", content=content)
        for name in ("a.xlsx", "b.xlsx"):
            sheet = openpyxl.load_workbook(box.outputs_dir / name)["s"]
            shown = [
                [
                    f"{cell.value:.{len(cell.number_format) - 2}f}" if cell.number_format != "General" else str(cell.value)
                    for cell in row
                ]
                for row in sheet.iter_rows()
            ]
            self.assertEqual(shown, rows)
            self.assertEqual([cell.value for cell in sheet["D"]], ["长度", 1.5, 1.5])

    async def test_table_rows_in_every_form(self):
        from pptx import Presentation

        table = local.table_rows
        self.assertEqual(table([{"b": 1, "a": 2}], ["a", "b"]), [["a", "b"], [2, 1]])
        self.assertEqual(table([{"cells": ["a", "b"]}, {"cells": ["c", "d"]}]), [["a", "b"], ["c", "d"]])
        self.assertEqual(table([{"id": 1, "text": "x"}]), [["id", "text"], [1, "x"]])
        self.assertEqual(table([{"text": "x"}], ["text"]), [["text"], ["x"]])
        self.assertEqual(table([{"text": "x", "bold": True}]), [[{"text": "x", "bold": True}]])
        people = [{"name": "张三", "score": 90}, {"score": 80, "name": "李四"}]
        expected = [["姓名", "分数"], ["张三", 90], ["李四", 80]]
        self.assertEqual(table(people, ["姓名", "分数"]), expected)
        self.assertEqual(table(people[:1], ["姓名", "score"]), [["姓名", "score", "name"], [None, 90, "张三"]])
        # Without one complete record or an equal count the order is unknown.
        partial = [{"name": "A", "city": "X"}, {"name": "B", "age": 5, "city": "Y"}]
        shown = [["姓名", "年龄", "城市"], ["A", None, "X"], ["B", 5, "Y"]]
        self.assertEqual(table(partial, ["姓名", "年龄", "城市"]), shown)
        self.assertEqual(table([{"a": 1}, {"b": 2}], ["甲", "乙"]), [["a", "b"], [1, None], [None, 2]])
        self.assertEqual(table([{"name": "A", "age": 5}], ["姓名", "年龄", "备注"]), [["name", "age"], ["A", 5]])
        columns = [{"header": "姓名", "key": "name", "width": 20}, {"header": "年龄", "key": "age"}]
        self.assertEqual(table([{"age": 5, "name": "张三"}], columns), [["姓名", "年龄"], ["张三", 5]])
        typed_block = {"type": "table", "columns": columns, "rows": [{"age": 5, "name": "张三"}]}
        for value in (typed_block, {**typed_block, "type": ""}):
            shown = [[c.text for c in row.cells] for row in self.write(value).tables[0].rows]
            self.assertEqual(shown, [["姓名", "年龄"], ["张三", "5"]])
        texts = [[str(cell) for cell in row] for row in expected]
        block = {"type": "table", "headers": ["姓名", "分数"], "rows": people}
        self.assertEqual([[c.text for c in row.cells] for row in self.write(block).tables[0].rows], texts)
        path = Path(self.directory.name) / "t.pptx"
        local.write_pptx(path, [{"title": "T", **block}])
        shapes = [shape for shape in Presentation(str(path)).slides[0].shapes if shape.has_table]
        self.assertEqual([[c.text for c in row.cells] for row in shapes[0].table.rows], texts)

    async def test_word_sections_keep_every_field(self):
        from docx import Document
        from PIL import Image

        box = self.toolbox()
        table = {
            "type": "table", "headers": ["", "方案A", 2023], "rows": [["价格", "1", {"text": "2", "fill": "F3F6FA"}]],
            "header_fill": "1F4E79", "banded_row_fill": "EEEEEE",
        }  # fmt: skip
        section = {"heading": "第一节", "text": "引言", "paragraphs": ["正文"], "bullets": ["要点"], "subtitle": "副标题"}
        Image.new("RGB", (4, 4)).save(box.images_dir / "image_1.png")

        async def create(*blocks):
            content = json.dumps({"title": "T", "blocks": list(blocks)})
            return await self.call(box, "create_office_file", filename="a.docx", file_type="word", content=content)

        done = await create(section, table, {"type": "image", "path": "image_1.png"})
        self.assertNotIn("missing_text", done)
        document = Document(str(box.outputs_dir / "a.docx"))
        texts = [paragraph.text for paragraph in document.paragraphs]
        for text in ("第一节", "副标题", "引言", "正文", "要点"):
            self.assertIn(text, texts)
        self.assertEqual([c.text for c in document.tables[0].rows[0].cells], ["", "方案A", "2023"])
        self.assertEqual(len(document.inline_shapes), 1)
        done = await create({"type": "image", "path": "none.png"})
        self.assertIn("none.png", done["missing_text"][0])
        done = await create({"paragraphs": ["正文"], "unknown_field": "丢失的话"})
        self.assertEqual(done["missing_text"], ["丢失的话"])

    def test_the_node_renderer_accepts_unwrapped_sections(self):
        from pydantic import TypeAdapter

        contracts = sys.modules[local.normalize_raw_block_payloads.__module__]
        payload = local._word_payload(
            {
                "title": "T",
                "blocks": [
                    {"heading": "h", "text": "引言", "paragraphs": ["正文"], "bullets": ["点"], "headers": ["a"], "rows": [{"a": 1}]}
                ],
            }
        )
        blocks = contracts.normalize_raw_block_payloads(payload["blocks"])
        adapter = TypeAdapter(contracts.BlockInput)
        kinds = [adapter.validate_python(block).type for block in blocks]
        self.assertEqual(kinds, ["heading", "paragraph", "paragraph", "list", "table"])

    def test_only_a_marking_apostrophe_is_removed(self):
        texts = ["'90s 怀旧", "'A' 级", "'007", "'2024-01-01", "'=A1"]
        self.assertEqual(local._typed_rows([texts]), [["'90s 怀旧", "'A' 级", "007", "2024-01-01", "=A1"]])

    async def test_a_wrong_sheet_size_does_not_hide_cells(self):
        import re
        import zipfile

        import openpyxl

        box = self.toolbox()
        book = openpyxl.Workbook()
        for row in (["a", "b"], ["c", "d"]):
            book.active.append(row)
        source = box.outputs_dir / "source.xlsx"
        book.save(source)
        with zipfile.ZipFile(source) as old, zipfile.ZipFile(box.outputs_dir / "x.xlsx", "w") as new:
            for item in old.namelist():
                data = old.read(item)
                if item == "xl/worksheets/sheet1.xml":
                    data, count = re.subn(rb'<dimension ref="[^"]+"', b'<dimension ref="A1"', data)
                    self.assertEqual(count, 1)
                new.writestr(item, data)
        text = "".join(box._file_text(box.outputs_dir / "x.xlsx"))
        self.assertIn("a | b\nc | d", text)

    def test_a_very_long_pdf_page_becomes_a_slide(self):
        import pymupdf
        from pptx import Presentation

        box = self.toolbox()
        path = Path(self.directory.name) / "long.pdf"
        with pymupdf.open() as document:
            document.new_page(width=400, height=9000)
            document.save(path)
        deck = Presentation(str(box._pdf_to_ppt_sync(path)))
        picture = deck.slides[0].shapes[0]
        self.assertEqual(deck.slide_width, 914400)
        self.assertGreaterEqual(picture.left, 0)

    def test_untyped_blocks_are_recognized_by_their_fields(self):
        payload = local._word_payload({"blocks": [{"paragraph": {"text": "一"}}, {"paragraph": {"text": "二"}}]})
        self.assertNotIn("table", str(payload))
        document = self.write({"headers": ["甲"], "rows": [["1"], ["2"]]}, {"items": ["项"]}, {"bullets": ["点"]})
        self.assertEqual([row.cells[0].text for row in document.tables[0].rows], ["甲", "1", "2"])
        text = document.element.xml
        self.assertTrue("项" in text and "点" in text)
        document = self.write(content=["a", "b"])
        self.assertEqual([p.text for p in document.paragraphs], ["a", "b"])

    def test_trailing_zeros_stay_visible(self):
        rows = [["产品", "2024.9", "2024.10", "单价"], ["A", "10", "20", "1.50"]]
        typed = local._typed_rows(rows)
        self.assertEqual(typed, [["产品", 2024.9, 2024.1, "单价"], ["A", 10, 20, 1.5]])
        self.assertEqual((typed[0][2].number_format, typed[1][3].number_format), ("0.00", "0.00"))
        self.assertEqual(local.table_rows([["甲"], ["1"]], ["甲"]), [["甲"], ["1"]])

    async def test_settings_and_split_cells_are_not_reported_as_lost(self):
        box = self.toolbox()
        table = {
            "type": "table", "headers": ["a"], "rows": [["b"]], "table_style": "report_grid",
            "border_style": "standard", "caption_emphasis": "strong",
        }  # fmt: skip
        done = await self.call(
            box, "create_office_file", filename="a.docx", file_type="word", content=json.dumps({"blocks": [table]})
        )
        self.assertNotIn("missing_text", done)
        words = "".join(chr(0x4E00 + index) for index in range(400))
        for length in range(150, 350, 20):
            slide = {"title": "t", "headers": ["a", "b", "c", "d"], "rows": [[words[:length], "x", "y", "z"]]}
            done = await self.call(
                box, "create_office_file", filename="a.pptx", file_type="ppt", content=json.dumps({"slides": [slide]})
            )
            self.assertNotIn("missing_text", done)

    async def test_ppt_records_and_overall_title(self):
        from pptx import Presentation

        box = self.toolbox()
        content = {"title": "总题", "slides": [{"title": "A", "table": [{"h1": "1", "h2": "2"}]}]}
        await self.call(
            box, "create_office_file", filename="a.pptx", file_type="ppt", content=json.dumps(content)
        )
        cover, page = Presentation(str(box.outputs_dir / "a.pptx")).slides
        self.assertEqual(cover.shapes.title.text, "总题")
        table = next(shape.table for shape in page.shapes if shape.has_table)
        self.assertEqual([[c.text for c in row.cells] for row in table.rows], [["h1", "h2"], ["1", "2"]])

    async def test_a_corrected_workbook_replaces_the_named_file(self):
        box = self.toolbox()
        for value in ("错", "对"):
            book = (await self.call(box, "create_workbook", title="销售"))["workbook_id"]
            await self.call(box, "write_rows", workbook_id=book, sheet_name="s", rows=[[value]])
            done = await self.call(box, "export_workbook", workbook_id=book, output_filename="sales.xlsx")
            self.assertEqual(done["filename"], "sales.xlsx")
        self.assertEqual(len(box.exported_paths), 1)

    async def test_a_failed_export_keeps_its_name(self):
        box = self.toolbox()
        first = box._export_path("a", "同名.docx")
        self.assertNotEqual(box._export_path("b", "同名.docx"), first)
        self.assertEqual(box._export_path("a", "同名.docx"), first)

    async def test_the_model_learns_how_many_rounds_remain(self):
        box = self.toolbox(files=[("长文.txt", ("字" * 40000).encode())])
        self.assertNotIn("轮", (await self.call(box, "read_file", filename="长文.txt"))["note"])
        box.turns_left = 8
        page = await self.call(box, "read_file", filename="长文.txt")
        self.assertIn("8 轮", page["note"])
        self.assertNotIn("turns_left", page)
        box.turns_left = 2
        self.assertEqual((await self.call(box, "list_task_files"))["turns_left"], 2)

    async def test_unsupported_types_are_refused_instead_of_written_as_text(self):
        box = self.toolbox()
        for filename, kind in (("a.pdf", "pdf"), ("a.pdf", ""), ("a.txt", "pdf"), ("a.png", "image")):
            with self.subTest(filename=filename, kind=kind):
                result = await self.call(
                    box, "create_office_file", filename=filename, file_type=kind, content="内容"
                )
                self.assertFalse(result["ok"])
        self.assertEqual(box.exported_paths, [])
        result = await self.call(
            box, "create_office_file", filename="run.py", file_type="py", content="print(1)"
        )
        self.assertEqual(result["filename"], "run.py")

    async def test_csv_files_open_correctly_in_excel(self):
        box = self.toolbox()
        result = await self.call(
            box, "create_office_file", filename="名单", file_type="csv", content="姓名,分数\n小明,90"
        )
        raw = (box.outputs_dir / result["filename"]).read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn("小明", raw.decode("utf-8-sig"))

    async def test_long_workbooks_are_read_to_the_end(self):
        import openpyxl

        book = openpyxl.Workbook()
        for index in range(1, 1001):
            book.active.append([f"行{index}", index])
        buffer = io.BytesIO()
        book.save(buffer)
        box = self.toolbox(files=[("数据.xlsx", buffer.getvalue())])
        pages, offset = [], 0
        while offset is not None:
            result = await self.call(
                box, "read_file", filename="数据.xlsx", max_chars=4000, offset=offset
            )
            self.assertTrue(result["ok"], result)
            pages.append(result["content"])
            offset = result.get("next_offset")
        text = "".join(pages)
        self.assertGreater(len(pages), 1)
        self.assertEqual([f"行{i} | {i}" for i in range(1, 1001)], text.splitlines()[1:])

    async def test_pdf_reads_past_page_forty_and_reports_scans(self):
        import fitz

        document = fitz.open()
        for index in range(1, 46):
            document.new_page().insert_text((72, 72), f"page-{index}")
        scan = fitz.open()
        scan.new_page().insert_image(fitz.Rect(0, 0, 120, 60), stream=picture())
        box = self.toolbox(files=[("长.pdf", document.tobytes()), ("扫描.pdf", scan.tobytes())])
        result = await self.call(box, "read_file", filename="长.pdf")
        self.assertIn("page-45", result["content"])
        result = await self.call(box, "read_file", filename="扫描.pdf")
        self.assertIn("扫描件", result["note"])

    async def test_docx_is_read_in_document_order(self):
        from docx import Document

        document = Document()
        document.add_paragraph("表格之前")
        document.add_table(rows=1, cols=1).cell(0, 0).text = "单元格"
        document.add_paragraph("表格之后")
        buffer = io.BytesIO()
        document.save(buffer)
        box = self.toolbox(files=[("a.docx", buffer.getvalue())])
        content = (await self.call(box, "read_file", filename="a.docx"))["content"]
        self.assertLess(content.index("表格之前"), content.index("单元格"))
        self.assertLess(content.index("单元格"), content.index("表格之后"))

    async def test_legacy_office_files_are_converted_once_or_reported(self):
        import fitz

        document = fitz.open()
        document.new_page().insert_text((72, 72), "legacy text")
        box = self.toolbox(files=[("旧.doc", b"\xd0\xcf\x11\xe0"), ("旧.ppt", b"\xd0\xcf\x11\xe0")])
        converted = box.outputs_dir / "converted.pdf"

        async def convert(_path):
            converted.write_bytes(document.tobytes())
            return converted

        with (
            patch.object(local, "extract_word_text", return_value=None),
            patch.object(local, "extract_ppt_text", return_value=None),
        ):
            box.pdf_converter.office_to_pdf = AsyncMock(side_effect=convert)
            for _ in range(2):
                result = await self.call(box, "read_file", filename="旧.doc")
                self.assertIn("legacy text", result["content"])
            self.assertEqual(box.pdf_converter.office_to_pdf.await_count, 1)
            self.assertFalse(converted.exists())
            box.pdf_converter.office_to_pdf = AsyncMock(return_value=None)
            result = await self.call(box, "read_file", filename="旧.ppt")
            self.assertFalse(result["ok"])
            self.assertIn("LibreOffice", result["error"])

    async def test_xls_cells_read_like_excel(self):
        import xlrd
        from types import SimpleNamespace

        def show(kind, value):
            cell = SimpleNamespace(ctype=kind, value=value)
            return local.FileLocalToolbox._xls_cell(cell, 0)

        self.assertEqual(show(xlrd.XL_CELL_NUMBER, 12.0), "12")
        self.assertEqual(show(xlrd.XL_CELL_NUMBER, 1.5), "1.5")
        self.assertEqual(show(xlrd.XL_CELL_DATE, 45292.0), "2024-01-01")
        self.assertEqual(show(xlrd.XL_CELL_BOOLEAN, 1), "True")
        self.assertEqual(show(xlrd.XL_CELL_TEXT, " 甲 "), "甲")


if __name__ == "__main__":
    unittest.main()
