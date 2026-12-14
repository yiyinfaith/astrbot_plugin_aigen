"""Regressions fixed in v1.5.7."""

import importlib
import io
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import test_video_plugin as behavior


def load(name):
    return importlib.import_module(f"{behavior.PACKAGE}.{name}")


api, utils, files, billing = map(
    load, ("api_manager", "utils", "file_api_manager", "billing")
)


class Audit157Test(unittest.IsolatedAsyncioTestCase):
    def test_link_expiry_never_shows_1970(self):
        expiry = api._image_url_expiry
        self.assertEqual(expiry({}, "https://a.com/x.png?expires=3600"), "")
        want = "2025-01-01 00:00:00 UTC"
        self.assertEqual(expiry({}, "https://a.com/x.png?Expires=1735689600"), want)
        self.assertEqual(expiry({"expires_at": 1735689600000}), want)
        self.assertEqual(load("video_api_manager")._url_expiry({}, "https://a.com/v?Expires=1735689600"), want)

    def test_markdown_image_title_is_not_part_of_the_link(self):
        for text, want in (
            ('![a](https://a.com/x.png "cat")', "https://a.com/x.png"),
            ("![a](<https://a.com/x.png>)", "https://a.com/x.png"),
            ("![a](https://a.com/x.png)", "https://a.com/x.png"),
        ):
            data = {"choices": [{"message": {"content": text}}]}
            manager = api.ApiManager({})
            self.assertEqual(manager.extract_image_urls(data), [want])
            self.assertEqual(manager.extract_image_url(data), want)

    def test_image_links_next_to_chinese_text(self):
        find = utils.extract_image_urls_from_text
        self.assertEqual(find("https://a.com/x.png，改成蓝色"), ["https://a.com/x.png"])
        self.assertEqual(find("把https://a.com/x.jpg?s=1改成蓝色"), ["https://a.com/x.jpg?s=1改成蓝色"])
        self.assertEqual(find("https://a.com/x.png改成蓝色"), ["https://a.com/x.png"])
        self.assertEqual(
            find("https://a.com/x.png、https://a.com/y.png。"),
            ["https://a.com/x.png", "https://a.com/y.png"],
        )
        self.assertEqual(find("https://a.com/图片.png 好"), ["https://a.com/图片.png"])

    def test_gemini_cache_and_image_tokens_are_counted(self):
        usage = {
            "promptTokenCount": 1000,
            "candidatesTokenCount": 1300,
            "cachedContentTokenCount": 400,
            "promptTokensDetails": [
                {"modality": "TEXT", "tokenCount": 742},
                {"modality": "IMAGE", "tokenCount": 258},
            ],
            "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1290}],
        }
        acc = files._UsageAccumulator()
        acc.add_response({"usageMetadata": usage})
        acc.add_response({"usageMetadata": usage})
        detail = acc.to_payload()["usage"]
        self.assertEqual(detail["input_tokens_details"], {"cached_tokens": 800, "image_tokens": 516})
        self.assertEqual(detail["output_tokens_details"], {"image_tokens": 2580})
        direct = billing.Usage()
        direct.response({"usageMetadata": usage})
        self.assertEqual(
            [direct.values.get(k) for k in ("cr", "img", "img_o", "ai")], [400, 258, 1290, None]
        )

    def test_stream_keeps_fields_the_next_tool_turn_needs(self):
        extra = '{"google":{"thought_signature":"sig"}}'
        raw = (
            'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}\n\n'
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
            '"extra_content":' + extra + ',"function":{"name":"read_file","arguments":"{}"}}]}}]}\n\n'
        )
        message = files.FileApiManager._parse_sse_response("openai_chat", raw)["choices"][0]["message"]
        self.assertEqual(message["reasoning_content"], "think")
        self.assertEqual(
            message["tool_calls"][0]["extra_content"], {"google": {"thought_signature": "sig"}}
        )

    async def extract(self, mode, data, **config):
        with tempfile.TemporaryDirectory() as tmp:
            manager = files.FileApiManager({}, Path(tmp))
            text, paths, *_ = await manager._extract_builtin_outputs(
                data=data, outputs_dir=Path(tmp), effective={"interface_mode": mode, **config}
            )
            return text, [p.name for p in paths]

    async def test_returned_files(self):
        item = {"filename": "季度报告 v1.0", "file_data": "data:application/pdf;base64,JVBERi0xLjcgdGVzdA=="}
        chat = {"choices": [{"message": {"content": "好", "files": [item]}}]}
        _, names = await self.extract("openai_chat", chat)
        self.assertEqual(names, ["季度报告 v1.0.pdf"])
        item["filename"] = "a.pdf"
        _, names = await self.extract("openai_chat", chat)
        self.assertEqual(names, ["a.pdf"])
        item["file_data"] = "data:application/pdf;base64," + "AAAA" * 400_000
        text, names = await self.extract("openai_chat", chat, max_file_size_mb=1)
        self.assertEqual(names, [])
        self.assertIn("a.pdf", text)
        message = {"type": "message", "content": [{"type": "output_text", "text": "完成"}]}
        text, _ = await self.extract("openai_response", {"output_text": "完成", "output": [message]})
        self.assertEqual(text, "完成")

    def test_reads_gbk_text(self):
        tools = load("file_local_tools")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.csv"
            for encoding in ("gbk", "utf-8", "utf-8-sig", "utf-16"):
                path.write_bytes("姓名,成绩".encode(encoding))
                self.assertEqual(tools._read_text(path), "姓名,成绩", encoding)

    def test_pdf_pages_keep_their_proportions_in_ppt(self):
        try:
            import fitz
            from pptx import Presentation
        except ImportError:
            self.skipTest("PDF libraries are not installed")
        tools = load("file_local_tools")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "a.pdf"
            doc = fitz.open()
            doc.new_page(width=595, height=842)
            doc.new_page(width=842, height=595)
            doc.save(str(source))
            doc.close()
            box = tools.FileLocalToolbox(Path(tmp) / "task", {}, [], [])
            try:
                deck = Presentation(str(box._pdf_to_ppt_sync(source)))
            finally:
                box.close()
            self.assertGreater(deck.slide_height, deck.slide_width)
            for slide, ratio in zip(deck.slides, (595 / 842, 842 / 595)):
                shape = slide.shapes[0]
                self.assertAlmostEqual(shape.width / shape.height, ratio, places=2)
                self.assertLessEqual(shape.left + shape.width, deck.slide_width + 1)

    def test_menu_duration_wins_over_inline_flag(self):
        options = load("video_router").parse_video_command("猫 --duration 12")
        options.parameters = {"duration": 5}
        self.assertEqual(options.overrides()["duration"], 5)

    def test_per_file_price_is_readable(self):
        table = load("price_display").price_table(
            {"model": "m"}, billing.Expression('tier("base", u("files") * 0.5)', token_mode=None)
        )
        self.assertEqual(list(table["rows"][0]["fees"].values()), ["0.5/份"])

    def test_markdown_table_becomes_clean_cells(self):
        parse = load("office_engine.services.office_generator").OfficeGenerator._parse_excel_content
        for text in (
            "| 姓名 | 年龄 |\n|---|:--:|\n| 张三 | |",
            "姓名 | 年龄\n--- | ---\n张三 |",
        ):
            data = parse(None, text)["sheets"][0]["data"]
            self.assertEqual(data, [["姓名", "年龄"], ["张三", ""]])
        self.assertEqual(parse(None, "a | -- | b")["sheets"][0]["data"], [["a", "--", "b"]])

    def test_pdf_tables_with_control_characters_are_written(self):
        try:
            import openpyxl
            import pandas
        except ImportError:
            self.skipTest("pandas is not installed")
        converter = load("office_engine.services.pdf_converter")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            frame = pandas.DataFrame([["甲\x03", None]], columns=["列\x00", "列\x00"])
            empty = pandas.DataFrame([], columns=["只有表头", None])
            with pandas.ExcelWriter(str(path), engine="openpyxl") as writer:
                converter._write_tables(writer, [("一", frame), ("二", empty)])
            book = openpyxl.load_workbook(path)
            self.assertEqual([c.value for c in book["一"][1]], ["列", "列"])
            self.assertEqual(book["一"]["A2"].value, "甲")
            self.assertEqual(book["二"]["A1"].value, "只有表头")
            book.close()

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX only")
    def test_timed_out_office_conversion_stops_its_worker(self):
        converter = load("office_engine.services.pdf_converter")
        with tempfile.TemporaryDirectory() as tmp:
            mark = Path(tmp) / "pid"
            with self.assertRaises(subprocess.TimeoutExpired):
                converter._run_process_group(
                    ["sh", "-c", f"sleep 60 & echo $! > {mark}; wait"], 1
                )
            pid = int(mark.read_text())
            for _ in range(20):
                status = Path(f"/proc/{pid}/stat")
                if not status.exists() or status.read_text().split()[2] == "Z":
                    return
                time.sleep(0.1)
            self.fail("worker still running")
