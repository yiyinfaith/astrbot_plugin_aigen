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


class FileStreamKeepaliveTest(unittest.IsolatedAsyncioTestCase):
    """A CDN in front of the gateway (Cloudflare: 100–125 s) cuts a silent request: with
    use_stream every file request is streamed, so the gateway's heartbeats keep it open."""

    async def run_loop(self, method, effective, reply):
        bodies = []

        async def post(url, eff, key, body):
            bodies.append(body)
            return reply

        with tempfile.TemporaryDirectory() as tmp:
            mgr = file_api.FileApiManager({"model": "m"}, Path(tmp))
            mgr._post_model_json = post
            await getattr(mgr, method)(
                "https://gw.example.com/v1/x", {"model": "m", **effective}, "k", "sys", "做一份文档",
                [], [], None, 3, file_api._UsageAccumulator(),
            )
        return bodies

    async def test_local_tool_turns_follow_the_stream_switch(self):
        chat = {"choices": [{"message": {"content": "完成"}}]}
        on = await self.run_loop("_loop_openai_chat_tools", {"use_stream": True}, chat)
        self.assertIs(on[0]["stream"], True)
        self.assertEqual(on[0]["stream_options"], {"include_usage": True})
        off = await self.run_loop("_loop_openai_chat_tools", {"use_stream": False}, chat)
        self.assertIs(off[0]["stream"], False)
        self.assertNotIn("stream_options", off[0])
        responses = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "完成"}]}]}
        streamed = await self.run_loop("_loop_openai_responses_tools", {"use_stream": True}, responses)
        self.assertIs(streamed[0]["stream"], True)

    def test_gemini_requests_use_server_sent_events_when_streaming(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = file_api.FileApiManager({"model": "m"}, Path(tmp))
            base = {"interface_mode": "gemini_official", "model": "gemini-x", "base_url": "https://gw.example.com"}
            self.assertEqual(mgr.file_endpoint({**base, "use_stream": True}),
                             "https://gw.example.com/v1beta/models/gemini-x:streamGenerateContent?alt=sse")
            self.assertEqual(mgr.file_endpoint(base), "https://gw.example.com/v1beta/models/gemini-x:generateContent")


file_inputs = importlib.import_module(behavior.PACKAGE + ".file_inputs")


class ImageSentAsFileTest(unittest.IsolatedAsyncioTestCase):
    def manager(self, extracted):
        segment = behavior.File(name="表格.png", url="https://example.com/表格.png")

        class Manager:
            proxy = None

            def _event_chain(self, event):
                return [segment]

            @staticmethod
            def _is_image_component(seg):
                return seg is segment

            async def extract_images_from_event(self, *args, **kwargs):
                return list(extracted)

        return Manager()

    async def test_an_image_file_is_counted_once(self):
        # The extraction re-encodes the picture: its bytes differ from the file's own.
        files, images = await file_inputs.collect_file_materials(
            object(), self.manager([b"re-encoded"])
        )
        self.assertEqual(files, [])
        self.assertEqual(images, [b"re-encoded"])

    async def test_the_file_is_read_when_the_extraction_finds_nothing(self):
        original_resolve = file_inputs._resolve_file_url_or_path
        original_read = file_inputs._read_source_bytes
        file_inputs._resolve_file_url_or_path = AsyncMock(return_value="https://example.com/表格.png")
        file_inputs._read_source_bytes = AsyncMock(return_value=(b"\x89PNG\r\n\x1a\nrest", "image/png"))
        try:
            files, images = await file_inputs.collect_file_materials(object(), self.manager([]))
        finally:
            file_inputs._resolve_file_url_or_path = original_resolve
            file_inputs._read_source_bytes = original_read
        self.assertEqual(files, [])
        self.assertEqual(images, [b"\x89PNG\r\n\x1a\nrest"])


if __name__ == "__main__":
    unittest.main()
