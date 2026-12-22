"""Regression tests for the v1.5.10 audit: triggers, history, API responses, URLs."""

import asyncio
import json
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_file_generation as files
import test_text_generation as texts
import test_video_plugin as behavior
from test_image_input_order import At, Reply

Plain = behavior.Plain
VideoError = behavior.router.VideoError
file_api = behavior.file_api
utils = behavior.utils
FileApiManager = file_api.FileApiManager


def sse(*events) -> str:
    return "\n\n".join("data: " + json.dumps(event) for event in events)


class TriggerTest(behavior.VideoPluginTest):
    """Commands and presets as users really type them."""

    def test_command_words_may_be_followed_by_a_new_line(self):
        plugin = self.plugin
        self.assertEqual(plugin._resolve_draw_prompt("/生图\n一只猫")[0], "一只猫")
        self.assertEqual(plugin._resolve_video_prompt("/生视频\n海浪")[0], "海浪")
        self.assertEqual(plugin._resolve_file_command("/生文件\n写周报"), ("auto", "写周报"))
        self.assertEqual(plugin._resolve_audio_command("/生音频\n朗读"), "朗读")
        self.assertIsNone(plugin._resolve_file_command("/文件夹在哪里"))
        self.assertIsNone(plugin._resolve_audio_command("/音频格式"))
        self.assertTrue(plugin._starts_with_command("AI帮助\n生图", plugin._HELP_COMMANDS))

    async def test_private_chat_never_starts_a_recording_from_conversation(self):
        self.plugin.data_mgr.audio_prompt_map = {"钢琴": "钢琴曲"}
        self.plugin._collect_video_request = AsyncMock(return_value=[])
        text = "我想学钢琴怎么开始"

        def private(typed, original, prefix=""):
            event = behavior.Event([Plain(original)], text=typed)
            event.get_group_id = lambda: ""
            event.is_at_or_wake_command = True
            event.message_obj = SimpleNamespace(message_str=original)
            if prefix:
                event.set_extra("_consumed_wake_prefix", prefix)
            return event

        async def started(event):
            self.plugin._collect_video_request.reset_mock()
            [_ async for _ in self.plugin.on_preset_request(event)]
            return self.plugin._collect_video_request.await_count == 1

        self.assertFalse(await started(private(text, text)))
        self.assertTrue(await started(private("钢琴", "钢琴")))
        self.assertTrue(await started(private(text, "/" + text, "/")))
        self.assertTrue(await started(private(text, "/" + text)))
        group = behavior.Event([At("bot"), Plain(text)], text=text)
        group.is_at_or_wake_command = True
        self.assertTrue(await started(group))

    async def test_tool_timeouts_are_explained_to_the_model(self):
        self.plugin.video_mgr.generate = AsyncMock(side_effect=asyncio.TimeoutError())
        replies = [
            str(x) async for x in self.plugin.generate_video(behavior.Event([]), prompt="猫")
        ]
        self.assertIn("不要立即重复提交", "".join(replies))


for _name in dir(behavior.VideoPluginTest):
    if _name.startswith("test_"):
        # Reuse only the fixture; the inherited cases already run in their own module.
        setattr(TriggerTest, _name, None)


class TextRequestTest(texts.TextModuleTest):
    def test_nicknames_with_spaces_do_not_hide_the_preset(self):
        event = texts.TextEvent(
            [At("123"), Plain(" 画像 50")], "@小 明(123)  画像 50"
        )
        request = self.resolve(event)
        self.assertEqual(
            (request["preset"], request["target"], request["rounds"]), ("画像", "123", "50")
        )

    def test_trailing_numbers(self):
        request = self.resolve(
            texts.mention("/生文字", " 他会怎么过 2026", woken=True), True
        )
        self.assertEqual((request["prompt"], request["rounds"]), ("他会怎么过 2026", ""))
        self.assertEqual(self.plugin.chat_history.rounds("500"), 200)
        self.assertEqual(self.plugin.chat_history.rounds("0"), 30)
        self.assertEqual(self.resolve(texts.mention("画像", " 500"))["rounds"], "500")

    def test_mention_after_a_quoted_message_only_wakes_the_bot(self):
        quoted = Reply([])
        for chain in (
            [quoted, At("10000"), Plain(" /画像")],
            [quoted, Plain(" "), At("10000"), Plain("画像")],
        ):
            event = texts.TextEvent(chain, "画像", woken=True)
            self.assertEqual(self.resolve(event, True)["target"], "")

    async def test_an_empty_history_page_is_reported_and_not_remembered(self):
        rows, self.bot.messages = self.bot.messages, []
        reply = await self.send(texts.mention("画像", bot=self.bot))
        self.assertIn("没有读取到群聊记录", reply)
        self.assertEqual(self.requests, [])
        self.bot.messages = rows
        self.assertEqual(await self.send(texts.mention("画像", bot=self.bot)), "他很友善")


for _name in dir(texts.TextModuleTest):
    if _name.startswith("test_"):
        setattr(TextRequestTest, _name, None)


class FileResponseTest(unittest.IsolatedAsyncioTestCase):
    def test_conversion_phrases(self):
        for text in ("转换为pdf", "帮我转换成PDF", "转pdf", "转为PDF", "导出成 pdf", "转换PDF格式"):
            with self.subTest(text):
                self.assertTrue(files.file_router._SIMPLE_CONVERT_RE.fullmatch(text))
        self.assertFalse(files.file_router._SIMPLE_CONVERT_RE.fullmatch("转换为pdf并总结"))

    def test_streams_that_fail_halfway_are_failures(self):
        parse = FileApiManager._parse_sse_response
        delta = {"choices": [{"delta": {"content": "一半"}}]}
        for mode, events in (
            ("openai_chat", [delta, {"error": {"message": "overloaded"}}]),
            ("gemini_official", [{"error": {"message": "overloaded"}}]),
            ("openai_response", [{"type": "error", "message": "overloaded", "error": None}]),
            ("openai_response", [{"type": "response.failed", "response": {"error": {"message": "overloaded"}}}]),
        ):
            with self.subTest(mode), self.assertRaisesRegex(VideoError, "overloaded"):
                parse(mode, sse(*events))
        raw = [json.dumps({"choices": [{"delta": {"content": text}}]}, ensure_ascii=False) for text in ("第一\u2028第二", "尾")]
        separator = parse("openai_chat", "\n\n".join("data: " + event for event in raw))
        self.assertEqual(separator["choices"][0]["message"]["content"], "第一\u2028第二尾")
        empty = {"type": "response.failed", "response": {"error": {"code": "", "message": ""}}}
        with self.assertRaisesRegex(VideoError, "未提供具体原因"):
            parse("openai_response", sse({"type": "response.output_text.delta", "delta": "半"}, empty))
        final = {"type": "response.completed", "response": {"output": [], "output_text": ""}}
        full = parse("openai_response", sse({"type": "response.output_text.delta", "delta": "全文"}, final))
        self.assertEqual(full["output_text"], "全文")
        ok = parse("openai_chat", sse({**delta, "error": None}))
        self.assertEqual(ok["choices"][0]["message"]["content"], "一半")

    def test_responses_stream_keeps_items_missing_from_the_final_event(self):
        call = {"type": "function_call", "name": "read_file", "call_id": "c", "arguments": "{}"}
        events = [
            {"type": "response.output_text.delta", "delta": "正文"},
            {"type": "response.output_item.done", "output_index": 1, "item": call},
            {"type": "response.output_item.done", "output_index": 0, "item": {"type": "reasoning"}},
        ]
        done = {
            "type": "response.completed",
            "response": {"id": "r", "output": [], "usage": {"input_tokens": 3}},
        }
        for tail in ([done], []):
            with self.subTest(completed=bool(tail)):
                data = FileApiManager._parse_sse_response(
                    "openai_response", sse(*events, *tail)
                )
                self.assertEqual(
                    [item["type"] for item in data["output"]], ["reasoning", "function_call"]
                )
                self.assertEqual(data["output_text"], "正文")
        self.assertNotIn("usage", data)


class FileRequestTest(files.FileDualModeExecutionTest):
    def manager(self, **overrides):
        conf = {
            **files.config_mgr.media_config(files.config_mgr.load_schema_defaults(), "file"),
            "tool_mode": "builtin",
            "interface_mode": "openai_chat",
            "base_url": self.base,
            "api_keys": "secret-key",
            "model": "gemini-4-hydrogen",
            **overrides,
        }
        manager = FileApiManager(conf, Path(self.directory.name))

        async def close():
            if manager._session and not manager._session.closed:
                await manager._session.close()

        self.addAsyncCleanup(close)
        return manager

    def answer(self, *replies):
        replies = list(replies)

        async def responder(request, body):
            return files.web.json_response(replies.pop(0) if len(replies) > 1 else replies[0])

        self.responder = responder

    async def billed(self, manager, prompt="写报告"):
        options = files.file_router.parse_file_materials([prompt])
        _, effective = manager.prepare(options, [], [])
        return await files.billing.billed_call(
            self.billing,
            files.financial.Identity(),
            "file",
            effective,
            {"characters": 3, "images": 0, "audios": 0, "videos": 0, "files": 0},
            lambda: manager.generate(options, [], []),
        )

    def balance(self):
        return files.billing.money(self.billing.store.balance(self.owner)[0])

    async def test_error_object_with_http_200_is_reported_without_the_key(self):
        for padding in ("", "x" * 212 + " "):
            self.answer({"error": {"message": padding + "secret-key quota exhausted"}})
            with self.assertRaisesRegex(VideoError, "接口返回错误") as caught:
                await self.billed(self.manager())
            self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(self.balance(), "10")

    async def test_short_keys_do_not_damage_streamed_answers(self):
        chunk = {"created": 1712345678, "choices": [{"delta": {"content": "编号 123"}}]}

        async def responder(request, body):
            return files.web.Response(text=sse(chunk), content_type="text/event-stream")

        self.responder = responder
        manager = self.manager(api_keys="123", use_stream=True)
        self.assertEqual((await self.billed(manager)).text, "编号 123")
        chunk["error"] = {"message": "bad key 123"}
        with self.assertRaisesRegex(VideoError, r"bad key \[redacted\]"):
            await self.billed(manager)

    async def test_an_empty_error_placeholder_keeps_the_answer(self):
        answer = {"choices": [{"message": {"content": "正常"}}]}
        for error in ({"message": "", "type": "", "code": None}, {"code": 0, "message": "success"}, {}, ""):
            self.answer({**answer, "error": error})
            self.assertEqual((await self.billed(self.manager())).text, "正常")

    async def test_running_out_of_tool_turns(self):
        def call(name, **arguments):
            function = {"name": name, "arguments": json.dumps(arguments)}
            message = {
                "content": "继续处理",
                "tool_calls": [{"id": "c", "type": "function", "function": function}],
            }
            return {
                "choices": [{"message": message}],
                "usage": {"prompt_tokens": 100000, "completion_tokens": 0},
            }

        self.answer(call("list_files"))
        with self.assertRaisesRegex(VideoError, "轮数上限（2 轮）"):
            await self.billed(self.manager(tool_mode="local", max_tool_turns=2))
        self.assertEqual(self.balance(), "10")
        self.answer(
            call("create_office_file", filename="a.md", file_type="md", content="# 甲"),
            call("list_files"),
        )
        result = await self.billed(self.manager(tool_mode="local", max_tool_turns=2))
        self.assertEqual([path.name for path in result.paths], ["a.md"])
        self.assertIn("可能不完整", result.text)
        self.assertEqual(self.balance(), "9.6")

    async def extract(self, manager, data):
        outputs = Path(tempfile.mkdtemp(dir=self.directory.name))
        return await manager._extract_builtin_outputs(
            data=data, outputs_dir=outputs, effective=manager.config
        )

    async def test_cited_web_pages_are_not_delivered_as_files(self):
        manager = self.manager(interface_mode="openai_response")
        manager._download_artifact = AsyncMock(return_value=(b"<html>", "text/html"))
        part = {
            "type": "output_text",
            "text": "结论",
            "annotations": [
                {"type": "url_citation", "url": "https://news.example/a", "title": "新闻"}
            ],
        }
        text, paths, fallback, _ = await self.extract(
            manager, {"output": [{"type": "message", "content": [part]}]}
        )
        self.assertEqual((text, paths, fallback), ("结论", [], []))
        manager._download_artifact.assert_not_awaited()

    async def test_only_links_written_by_the_model_are_limited_to_public_hosts(self):
        manager = self.manager()
        manager._download_artifact = AsyncMock(return_value=(b"x", "text/plain"))
        await self.extract(
            manager,
            {
                "choices": [
                    {
                        "message": {
                            "content": "[b.txt](https://cdn.example/b.txt)",
                            "files": [{"name": "a.txt", "url": "http://10.0.0.5:9000/a.txt"}],
                        }
                    }
                ]
            },
        )
        strict = {
            call.args[0].rsplit("/", 1)[1]: call.kwargs["strict"]
            for call in manager._download_artifact.await_args_list
        }
        self.assertEqual(strict, {"a.txt": False, "b.txt": True})


for _name in dir(files.FileDualModeExecutionTest):
    if _name.startswith("test_"):
        setattr(FileRequestTest, _name, None)


class ArtifactUrlTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Each case answers the fake-IP probe with its own addresses.
        state = patch.dict(utils._fake_ip_state)
        state.start()
        self.addCleanup(state.stop)
        utils._fake_ip_state["until"] = 0.0

    async def allowed(self, url, base="", addresses=("93.184.216.34",), **options):
        utils._fake_ip_state["until"] = 0.0
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80)) for ip in addresses]
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", AsyncMock(return_value=infos)):
            try:
                await utils.check_artifact_url(url, base, **options)
            except (utils.UnsafeUrlError, utils.aiohttp.ClientError):
                return False
        return True

    async def test_addresses_behind_a_hostname(self):
        url = "https://cdn.example/a.png"
        for addresses, normal, strict in (
            (["93.184.216.34"], True, True),
            (["127.0.0.1"], False, False),
            (["169.254.169.254"], False, False),
            (["10.0.0.8"], True, False),
            (["198.18.0.7"], True, True),
            (["93.184.216.34", "127.0.0.1"], False, False),
            (["198.18.0.7", "fc00::12"], True, True),
            (["93.184.216.34", "fc00::12"], True, False),
        ):
            with self.subTest(addresses):
                self.assertEqual(await self.allowed(url, addresses=addresses), normal)
                self.assertEqual(
                    await self.allowed(url, addresses=addresses, strict=True), strict
                )
        self.assertTrue(await self.allowed(url, addresses=["127.0.0.1"], proxied=True))
        self.assertFalse(
            await self.allowed(url, addresses=["10.0.0.5"], proxied=True, strict=True)
        )

    async def test_names_only_a_proxy_could_resolve(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", AsyncMock(side_effect=OSError())):
            url = "http://wiki.corp.example.com/a.docx"
            await utils.check_artifact_url(url, strict=True)
            with self.assertRaises(utils.UnsafeUrlError):
                await utils.check_artifact_url(url, strict=True, proxied=True)
            # A failed probe is repeated soon.
            await utils._fake_ip_dns()
        self.assertLess(utils._fake_ip_state["until"] - utils.monotonic(), 10)

    async def test_private_names_stay_blocked_behind_a_proxy(self):
        fake = {"addresses": ["198.18.0.7", "fd00::5"], "strict": True}
        self.assertTrue(await self.allowed("https://a.example/f", **fake))
        self.assertFalse(await self.allowed("https://a.example/f", proxied=True, **fake))
        for host in ("minio:9000", "files.lan"):
            self.assertFalse(
                await self.allowed(f"http://{host}/a.docx", strict=True, proxied=True)
            )

    async def test_a_blocked_direct_route_leaves_the_proxy_route_running(self):
        manager = behavior.image_api.ApiManager({})
        manager._get_session = AsyncMock(return_value=self.Session())
        with self.resolved("127.0.0.1"):
            result = await manager._download_result_image(
                "https://storage.googleapis.com/a.png", proxy="http://proxy.example:1"
            )
        self.assertEqual(result, b"image")

    def resolved(self, *addresses):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in addresses]
        loop = asyncio.get_running_loop()
        return patch.object(loop, "getaddrinfo", AsyncMock(return_value=infos))

    async def test_a_host_blocked_by_local_dns_still_offers_its_link(self):
        manager = behavior.image_api.ApiManager({})
        manager._get_session = AsyncMock(return_value=self.Session())
        url = "https://img.example/a.png"
        with (
            self.resolved("0.0.0.0"),
            patch.object(behavior.image_api, "MEDIA_ATTEMPTS", 1),
            self.assertRaises(behavior.image_api.ImageDownloadError) as caught,
        ):
            await manager._download_result_image(url)
        self.assertEqual(caught.exception.url, url)

    async def test_the_fake_ip_range_counts_only_with_fake_ip_dns(self):
        async def lookup(host, *_args, **_options):
            address = "93.184.216.34" if host == "example.com" else "198.19.249.2"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

        with patch.object(asyncio.get_running_loop(), "getaddrinfo", lookup):
            with self.assertRaises(utils.UnsafeUrlError):
                await utils.ensure_public_url("https://a.example/a.png")
            self.assertEqual(await utils._public_addresses(["198.19.249.2"]), [])

    class Session:
        """Redirect the direct request to a blocked address; serve the proxied one."""

        def get(self, url, *, proxy=None, **_):
            blocked = proxy is None

            class Response:
                status = 302 if blocked else 200
                headers = {"Location": "https://blocked.example/a.png"} if blocked else {}

                content_length = None

                @property
                def content(self):
                    return self

                async def iter_chunked(self, _size):
                    yield b"image"

                async def __aenter__(self):
                    await asyncio.sleep(0 if blocked else 0.05)
                    return self

                async def __aexit__(self, *_):
                    return False

            return Response()

    async def test_a_name_cannot_change_its_address_after_the_check(self):
        shared, base = object(), "http://192.168.1.5:3000"
        with patch.object(utils, "check_artifact_url", AsyncMock()):
            for url, options, reused in (
                ("https://a.example/f", {}, True),
                (base + "/f", {"strict": True}, True),
                ("https://a.example/f", {"strict": True, "proxied": True}, True),
                ("https://a.example/f", {"strict": True}, False),
            ):
                async with utils.artifact_session(shared, url, base, **options) as session:
                    self.assertEqual(session is shared, reused)
                    if not reused:
                        self.assertIsInstance(session.connector._resolver, utils.PublicResolver)

    async def test_the_configured_api_host(self):
        base = "http://192.168.1.5:3000"
        self.assertTrue(await self.allowed("http://192.168.1.5:9000/a.png", base))
        self.assertTrue(await self.allowed(base + "/a.docx", base, strict=True))
        self.assertFalse(await self.allowed("http://192.168.1.5:9000/a", base, strict=True))
        self.assertFalse(await self.allowed("http://192.168.1.6:3000/a.png", base))

    async def test_fake_ip_dns_is_accepted_only_for_hostnames(self):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.7", 80))]
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", AsyncMock(return_value=infos)):
            await utils.ensure_public_url("https://img.example/a.png")
            with self.assertRaises(utils.UnsafeUrlError):
                await utils.ensure_public_url("http://198.18.0.7/a.png")

    async def test_reference_audio_timeouts_do_not_mention_billing(self):
        cls = behavior.audio_api.AudioApiManager
        manager = cls.__new__(cls)
        manager.config, manager.data_dir = {"interface_mode": "openai_chat"}, Path(tempfile.gettempdir())
        manager.build_request = lambda *_: ("", "", {}, {})
        manager.get_key = AsyncMock(return_value="k")
        manager.download_audio = AsyncMock(side_effect=asyncio.TimeoutError())
        with self.assertRaisesRegex(VideoError, "尚未提交生成") as caught:
            await manager._generate_audio("朗读", ["https://a.example/a.mp3"])
        self.assertNotIn("计费", str(caught.exception))

    def test_error_text_is_never_empty(self):
        self.assertIn("超时", utils.error_text(asyncio.TimeoutError()))
        self.assertEqual(utils.error_text(ConnectionResetError()), "ConnectionResetError")
        self.assertEqual(utils.error_text(ValueError("坏参数")), "坏参数")


if __name__ == "__main__":
    unittest.main()
