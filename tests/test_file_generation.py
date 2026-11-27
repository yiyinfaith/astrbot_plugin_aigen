"""Offline tests for AIGen dual-mode file generation, collection, billing and tools."""

import base64
import importlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import test_billing as financial
import test_video_plugin as behavior
from aiohttp import web
from test_api_manager_urls import PACKAGE, load_api_manager

load_api_manager()
config_mgr = importlib.import_module(PACKAGE + ".config_manager")
billing = importlib.import_module(PACKAGE + ".billing")
finance_store = importlib.import_module(PACKAGE + ".finance_store")
file_router = importlib.import_module(PACKAGE + ".file_router")
file_inputs = importlib.import_module(PACKAGE + ".file_inputs")
file_api = importlib.import_module(PACKAGE + ".file_api_manager")
file_local = importlib.import_module(PACKAGE + ".file_local_tools")
capabilities = importlib.import_module(PACKAGE + ".generation_capabilities")
model_caps = importlib.import_module(PACKAGE + ".model_capabilities")


class FileSchemaAndRouterTest(unittest.TestCase):
    def test_file_settings_schema_structure_and_defaults(self):
        defaults = config_mgr.load_schema_defaults()
        self.assertIn("file_settings", defaults)
        fs = defaults["file_settings"]
        self.assertTrue(fs["enabled"])
        self.assertEqual(fs["tool_mode"], "builtin")
        self.assertEqual(fs["interface_mode"], "openai_chat")
        self.assertEqual(fs["model"], "gemini-4-hydrogen")
        self.assertTrue(fs["word"]["enable"])
        self.assertTrue(fs["excel"]["enable"])
        self.assertFalse(fs["excel"]["allow_local_excel_script"])
        self.assertTrue(fs["ppt"]["enable"])
        # PDF has no individual enable switch (always enabled by default).
        self.assertNotIn("enable", fs["pdf"])
        self.assertFalse(fs["pdf"]["enable_preview"])

    def test_route_validation_and_direct_local_conversion_detection(self):
        conf = config_mgr.media_config(config_mgr.load_schema_defaults(), "file")
        conf["tool_mode"] = "local"
        sample_docx = file_inputs.CollectedFile(
            name="report.docx",
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            data=b"PK\x03\x04fake",
        )
        opts = file_router.parse_file_materials(["转PDF"], target_format="pdf")
        tool_mode, effective = file_router.select_file_route(
            conf, opts, [sample_docx], []
        )
        self.assertEqual(tool_mode, "local")
        self.assertEqual(effective["_direct_local_conversion"], ("office_to_pdf", "pdf"))

        # Disabled Word toggle in local mode blocks explicit word target
        conf_no_word = {**conf, "word": {"enable": False}}
        with self.assertRaises(behavior.router.VideoError):
            file_router.select_file_route(
                conf_no_word,
                file_router.parse_file_materials(["写总结"], target_format="word"),
                [],
                [],
            )

    def test_webui_input_files_capability_range(self):
        normalized = model_caps.normalize_supported_ranges({"input_files": "0-5"})
        self.assertEqual(normalized, {"input_files": "0-5"})
        conf = {
            **config_mgr.media_config(config_mgr.load_schema_defaults(), "file"),
            "base_url": "https://api.example.com",
            "api_keys": "k",
            "_model_capabilities": {"gemini-4-hydrogen": {"input_files": "0-1"}},
        }
        files = [
            file_inputs.CollectedFile("a.txt", "text/plain", b"1"),
            file_inputs.CollectedFile("b.txt", "text/plain", b"2"),
        ]
        with self.assertRaises(behavior.router.VideoError):
            file_router.select_file_route(
                conf,
                file_router.parse_file_materials(["分析这两个文件"]),
                files,
                [],
            )


class FileDualModeExecutionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.requests = []
        self.responder = None

        async def handler(request):
            if request.method == "GET" and request.path == "/v1/files/assets/out.md":
                return web.Response(
                    body=b"# Builtin Output\n\nHello from AVA!",
                    headers={"Content-Type": "text/markdown"},
                )
            body = await request.json()
            self.requests.append((request.path, dict(request.headers), body))
            assert self.responder is not None
            return await self.responder(request, body)

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.base = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])

        self.billing = billing.BillingService(
            Path(self.directory.name) / "billing.sqlite3", {}
        )
        self.finance = finance_store.FinanceStore(self.billing.store)
        self.billing.finance = self.finance
        self.owner = self.billing.owner(financial.Identity())
        code = self.finance.create_cards("admin", uuid.uuid4().hex, "10", 1)["codes"][0]
        self.billing.store.redeem(self.owner, code)
        self.finance.save_prices(
            "admin",
            uuid.uuid4().hex,
            0,
            [{"model": "gemini-4-hydrogen", "expression": 'tier("base", p * 2 + c * 8)'}],
        )

    async def test_builtin_mode_openai_chat_uploads_file_downloads_artifact_and_bills(self):
        async def responder(request, body):
            return web.json_response(
                {
                    "id": "chatcmpl-builtin-1",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": f"已为你生成报告：[out.md]({self.base}/v1/files/assets/out.md)",
                            }
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 100000,
                        "completion_tokens": 50000,
                        "total_tokens": 150000,
                    },
                }
            )

        self.responder = responder
        conf = {
            **config_mgr.media_config(config_mgr.load_schema_defaults(), "file"),
            "tool_mode": "builtin",
            "interface_mode": "openai_chat",
            "base_url": self.base,
            "api_keys": "secret-key",
            "model": "gemini-4-hydrogen",
        }
        mgr = file_api.FileApiManager(conf, Path(self.directory.name))

        async def close_mgr():
            if mgr._session and not mgr._session.closed:
                await mgr._session.close()

        self.addAsyncCleanup(close_mgr)

        uploaded = [file_inputs.CollectedFile("notes.txt", "text/plain", b"hello world")]
        opts = file_router.parse_file_materials(["整理成 Markdown 报告"])
        _, effective = mgr.prepare(opts, uploaded, [])
        result = await billing.billed_call(
            self.billing,
            financial.Identity(),
            "file",
            effective,
            {"characters": len(opts.prompt), "images": 0, "audios": 0, "videos": 0, "files": 1},
            lambda: mgr.generate(opts, uploaded, []),
        )

        self.assertEqual(result.tool_mode, "builtin")
        self.assertEqual(len(result.paths), 1)
        self.assertEqual(result.paths[0].name, "out.md")
        self.assertIn(b"Hello from AVA!", result.paths[0].read_bytes())

        # Verify AVA/OpenAI Chat file block format was sent
        path, headers, sent_body = self.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers.get("Authorization"), "Bearer secret-key")
        user_blocks = sent_body["messages"][1]["content"]
        file_blocks = [b for b in user_blocks if b.get("type") == "file"]
        self.assertEqual(len(file_blocks), 1)
        self.assertEqual(file_blocks[0]["file"]["filename"], "notes.txt")
        self.assertTrue(file_blocks[0]["file"]["file_data"].startswith("data:text/plain;base64,"))

        # Verify exact billing: 0.1M * 2 + 0.05M * 8 = 0.2 + 0.4 = 0.6 -> remaining 9.4
        available, _ = self.billing.store.balance(self.owner)
        self.assertEqual(billing.money(available), "9.4")

    async def test_builtin_mode_gemini_official_extracts_inline_file(self):
        pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"

        async def responder(request, body):
            return web.json_response(
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "已生成 PDF 文件。"},
                                    {
                                        "inlineData": {
                                            "mimeType": "application/pdf",
                                            "displayName": "summary.pdf",
                                            "data": base64.b64encode(pdf_bytes).decode(),
                                        }
                                    },
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 50000,
                        "candidatesTokenCount": 25000,
                        "totalTokenCount": 75000,
                    },
                }
            )

        self.responder = responder
        conf = {
            **config_mgr.media_config(config_mgr.load_schema_defaults(), "file"),
            "tool_mode": "builtin",
            "interface_mode": "gemini_official",
            "base_url": self.base,
            "api_keys": "gem-key",
            "model": "gemini-4-hydrogen",
        }
        mgr = file_api.FileApiManager(conf, Path(self.directory.name))

        async def close_mgr():
            if mgr._session and not mgr._session.closed:
                await mgr._session.close()

        self.addAsyncCleanup(close_mgr)

        result = await mgr.generate(
            file_router.parse_file_materials(["生成一份 PDF 摘要"], "pdf"), [], []
        )
        self.assertEqual(len(result.paths), 1)
        self.assertEqual(result.paths[0].name, "summary.pdf")
        self.assertEqual(result.paths[0].read_bytes(), pdf_bytes)
        self.assertEqual(self.requests[0][1].get("x-goog-api-key"), "gem-key")

    async def test_local_tool_mode_multiturn_loop_creates_file_and_sums_tokens(self):
        turn = {"n": 0}

        async def responder(request, body):
            turn["n"] += 1
            if turn["n"] == 1:
                # Model first reads the uploaded text file
                return web.json_response(
                    {
                        "id": "chatcmpl-local-1",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": json.dumps({"filename": "raw.txt"}),
                                            },
                                        }
                                    ],
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 100000, "completion_tokens": 10000},
                    }
                )
            if turn["n"] == 2:
                # Model creates a markdown summary using local tool
                return web.json_response(
                    {
                        "id": "chatcmpl-local-2",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_2",
                                            "type": "function",
                                            "function": {
                                                "name": "create_office_file",
                                                "arguments": json.dumps(
                                                    {
                                                        "filename": "clean_report.md",
                                                        "file_type": "md",
                                                        "content": "# 整理报告\n\n销售额：100",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 150000, "completion_tokens": 15000},
                    }
                )
            return web.json_response(
                {
                    "id": "chatcmpl-local-3",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "已读取 raw.txt 并生成 clean_report.md。",
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 250000, "completion_tokens": 25000},
                }
            )

        self.responder = responder
        conf = {
            **config_mgr.media_config(config_mgr.load_schema_defaults(), "file"),
            "tool_mode": "local",
            "interface_mode": "openai_chat",
            "base_url": self.base,
            "api_keys": "secret-key",
            "model": "gemini-4-hydrogen",
        }
        mgr = file_api.FileApiManager(conf, Path(self.directory.name))

        async def close_mgr():
            if mgr._session and not mgr._session.closed:
                await mgr._session.close()

        self.addAsyncCleanup(close_mgr)

        uploaded = [file_inputs.CollectedFile("raw.txt", "text/plain", "销售额：100".encode("utf-8"))]
        opts = file_router.parse_file_materials(["读取 raw.txt 并输出整理后的 Markdown 报告"])
        _, effective = mgr.prepare(opts, uploaded, [])
        result = await billing.billed_call(
            self.billing,
            financial.Identity(),
            "file",
            effective,
            {"characters": len(opts.prompt), "images": 0, "audios": 0, "videos": 0, "files": 1},
            lambda: mgr.generate(opts, uploaded, []),
        )

        self.assertEqual(turn["n"], 3)
        self.assertEqual(result.tool_mode, "local")
        self.assertEqual(len(result.paths), 1)
        self.assertEqual(result.paths[0].name, "clean_report.md")
        self.assertIn("销售额：100", result.paths[0].read_text("utf-8"))
        # Verify summed tokens across all 3 turns:
        # input = 100k + 150k + 250k = 500k (0.5M * 2 = 1.0)
        # output = 10k + 15k + 25k = 50k (0.05M * 8 = 0.4)
        # total charge = 1.4 -> remaining 8.6
        available, _ = self.billing.store.balance(self.owner)
        self.assertEqual(billing.money(available), "8.6")


class FileCollectionAndPluginFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_interactive_collection_settings_switch_and_generate(self):
        plugin_cls = behavior.plugin_class()
        plugin = plugin_cls.__new__(plugin_cls)
        defaults = config_mgr.load_schema_defaults()
        plugin.conf = config_mgr.media_config(defaults, "image")
        plugin.video_conf = config_mgr.media_config(defaults, "video")
        plugin.audio_conf = config_mgr.media_config(defaults, "audio")
        plugin.file_conf = {
            **config_mgr.media_config(defaults, "file"),
            "base_url": "https://api.example.com",
            "api_keys": "k",
            "model": "gemini-4-hydrogen",
        }
        plugin.img_mgr = behavior.ImageManager(plugin.conf)
        plugin.data_mgr = SimpleNamespace(
            prompt_map={},
            video_prompt_map={},
            audio_prompt_map={},
            record_usage=AsyncMock(),
        )
        plugin.billing = None
        plugin.finance = None
        plugin._terminating = False
        plugin._llm_last_call = {}
        plugin._video_collections = {}
        plugin._video_busy = set()
        plugin._video_generation_tasks = set()
        plugin._video_collection_tasks = set()
        plugin.context = SimpleNamespace(send_message=AsyncMock())

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "summary.docx"
            out_file.write_bytes(b"PK\x03\x04docx")
            plugin.file_mgr = SimpleNamespace(
                config=plugin.file_conf,
                data_dir=Path(tmp),
                prepare=lambda opts, files, images: (
                    opts.parameters.get("tool_mode") or "builtin",
                    {**plugin.file_conf, **opts.parameters, "_direct_local_conversion": None},
                ),
                generate=AsyncMock(
                    return_value=file_api.FileResult(
                        paths=(out_file,),
                        text="已生成 summary.docx",
                        model="gemini-4-hydrogen",
                        tool_mode="local",
                    )
                ),
            )

            # 1. Start collection via /Word
            e_start = behavior.Event([], text="/Word")
            res = await plugin._collect_video_request(
                e_start, "", start=True, kind="file", file_target="word"
            )
            self.assertEqual(res, [])
            self.assertEqual(len(e_start.sent), 1)
            self.assertIn("Word", e_start.sent[0][0].text)

            # 2. Send text material
            e_msg = behavior.Event([], text="帮我写一份季度总结")
            await plugin._collect_video_request(e_msg, None, start=False)

            # 3. Open /设置 and switch tool_mode to local (option 2)
            e_set = behavior.Event([], text="/设置")
            await plugin._collect_video_request(e_set, None, start=False)
            key = plugin._video_session_key(e_set)
            mapping = plugin._video_collections[key]["settings_menu"]
            local_idx = next(k for k, v in mapping.items() if v == ("tool_mode", "local"))
            e_pick = behavior.Event([], text=local_idx)
            pick_res = await plugin._collect_video_request(e_pick, None, start=False)
            self.assertIn("参数已保存", pick_res[0].text)

            # 4. Submit with /生成
            e_go = behavior.Event([], text="/生成")
            go_res = await plugin._collect_video_request(e_go, None, start=False)
            self.assertEqual(go_res, [])
            plugin.file_mgr.generate.assert_awaited_once()
            called_opts = plugin.file_mgr.generate.await_args.args[0]
            self.assertEqual(called_opts.target_format, "word")
            self.assertEqual(called_opts.parameters.get("tool_mode"), "local")
            self.assertIn("季度总结", called_opts.prompt)
            # Sent: feedback + File + text summary
            self.assertTrue(any(type(seg).__name__ == "File" for chain in e_go.sent for seg in chain))

            # Clean up any active timer task
            for task in list(plugin._video_collection_tasks):
                task.cancel()

    async def test_get_generation_capabilities_includes_file(self):
        plugin_cls = behavior.plugin_class()
        plugin = plugin_cls.__new__(plugin_cls)
        defaults = config_mgr.load_schema_defaults()
        plugin.conf = config_mgr.media_config(defaults, "image")
        plugin.video_conf = config_mgr.media_config(defaults, "video")
        plugin.audio_conf = config_mgr.media_config(defaults, "audio")
        plugin.file_conf = config_mgr.media_config(defaults, "file")
        plugin.billing = None
        plugin.finance = None

        event = behavior.Event([], text="")
        chunks = [
            item
            async for item in plugin.get_generation_capabilities(event, media_type="file")
        ]
        joined = "\n".join(chunks)
        self.assertIn("generate_file", joined)
        self.assertIn("gemini-4-hydrogen", joined)
        self.assertIn("tool_mode", joined)

    async def test_generate_file_llm_tool_and_pdf_status_command(self):
        plugin_cls = behavior.plugin_class()
        plugin = plugin_cls.__new__(plugin_cls)
        defaults = config_mgr.load_schema_defaults()
        plugin.conf = config_mgr.media_config(defaults, "image")
        plugin.video_conf = config_mgr.media_config(defaults, "video")
        plugin.audio_conf = config_mgr.media_config(defaults, "audio")
        plugin.file_conf = {
            **config_mgr.media_config(defaults, "file"),
            "base_url": "https://api.example.com",
            "api_keys": "k",
            "model": "gemini-4-hydrogen",
            "llm_cooldown_seconds": 0,
        }
        plugin.img_mgr = behavior.ImageManager(plugin.conf)
        plugin.data_mgr = SimpleNamespace(record_usage=AsyncMock())
        plugin.billing = None
        plugin.finance = None
        plugin._terminating = False
        plugin._llm_last_call = {}
        plugin._video_collections = {}
        plugin._video_busy = set()
        plugin._video_generation_tasks = set()
        plugin._video_collection_tasks = set()

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "deck.pptx"
            out_file.write_bytes(b"PK\x03\x04pptx")
            plugin.file_mgr = SimpleNamespace(
                config=plugin.file_conf,
                data_dir=Path(tmp),
                prepare=lambda opts, files, images: (
                    "builtin",
                    {**plugin.file_conf, "_direct_local_conversion": None},
                ),
                generate=AsyncMock(
                    return_value=file_api.FileResult(
                        paths=(out_file,),
                        text="已生成 PPT",
                        model="gemini-4-hydrogen",
                        tool_mode="builtin",
                    )
                ),
            )
            ev = behavior.Event([], text="做一份项目汇报 PPT")
            out = [
                item
                async for item in plugin.generate_file(
                    ev, prompt="做一份项目汇报 PPT", target_format="ppt", use_message_media=False
                )
            ]
            self.assertEqual(out, ['{"status":"completed","media_type":"file","delivery":"sent"}'])
            self.assertTrue(any(type(seg).__name__ == "File" for chain in ev.sent for seg in chain))

            ev_status = behavior.Event([], text="/PDF状态")
            status_msgs = [item async for item in plugin.pdf_status_command(ev_status)]
            self.assertEqual(len(status_msgs), 1)
            self.assertIn("生文件能力状态", status_msgs[0][0].text)
            self.assertIn("gemini-4-hydrogen", status_msgs[0][0].text)


if __name__ == "__main__":
    unittest.main()
