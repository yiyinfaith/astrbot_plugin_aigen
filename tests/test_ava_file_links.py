"""File generation through an AVA-style gateway: download links and request timeout."""

from __future__ import annotations

import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_video_plugin as behavior

file_api = importlib.import_module(behavior.PACKAGE + ".file_api_manager")

ROOT = Path(__file__).resolve().parent.parent
LINK = "https://ava.example.com/v1/files/assets/" + "a" * 32 + ".pptx/%E5%B9%B4%E5%BA%A6%E6%80%BB%E7%BB%93.pptx"


class AvaFileLinkTest(unittest.IsolatedAsyncioTestCase):
    async def test_downloaded_link_leaves_the_text_and_keeps_the_name(self):
        answer = (
            "已为您生成演示文稿：年度总结.pptx\n\n"
            "### 内容\n- 封面\n\n"
            f"[年度总结.pptx]({LINK})"
        )
        with tempfile.TemporaryDirectory() as tmp:
            mgr = file_api.FileApiManager({"model": "m"}, Path(tmp))
            mgr._download_artifact = AsyncMock(return_value=(b"PK\x03\x04pptx", "application/octet-stream"))
            text, paths, fallback = await mgr._extract_builtin_outputs(
                data={"choices": [{"message": {"content": answer}}]},
                outputs_dir=Path(tmp),
                effective={"interface_mode": "openai_chat", "max_file_size_mb": 5},
            )
        self.assertEqual([p.name for p in paths], ["年度总结.pptx"])
        self.assertEqual(fallback, [])
        self.assertNotIn("http", text)
        self.assertTrue(text.startswith("已为您生成演示文稿：年度总结.pptx"))
        self.assertTrue(text.endswith("- 封面"))

    async def test_link_inside_a_sentence_keeps_its_label_and_failed_links_stay(self):
        answer = f"请查看 [年度总结.pptx]({LINK}) 和 [备份.docx](https://ava.example.com/v1/files/assets/x.docx/b.docx)。"
        with tempfile.TemporaryDirectory() as tmp:
            mgr = file_api.FileApiManager({"model": "m"}, Path(tmp))
            mgr._download_artifact = AsyncMock(side_effect=[(b"PK\x03\x04", ""), None])
            text, paths, fallback = await mgr._extract_builtin_outputs(
                data={"choices": [{"message": {"content": answer}}]},
                outputs_dir=Path(tmp),
                effective={"interface_mode": "openai_chat", "max_file_size_mb": 5},
            )
        self.assertEqual(len(paths), 1)
        self.assertEqual(len(fallback), 1)
        self.assertIn("请查看 年度总结.pptx 和 [备份.docx](https://", text)

    def test_request_timeout_default_and_bounds(self):
        self.assertEqual(file_api.file_request_timeout({}), 600)
        # The global single-request timeout no longer cuts a sandbox turn short.
        self.assertEqual(file_api.file_request_timeout({"timeout": 120}), 600)
        self.assertEqual(file_api.file_request_timeout({"request_timeout": 5}), 30)
        self.assertEqual(file_api.file_request_timeout({"request_timeout": 99999}), 3600)
        self.assertEqual(file_api.file_request_timeout({"request_timeout": "x"}), 600)
        schema = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"))
        self.assertEqual(schema["file_settings"]["items"]["request_timeout"]["default"], 600)


if __name__ == "__main__":
    unittest.main()
