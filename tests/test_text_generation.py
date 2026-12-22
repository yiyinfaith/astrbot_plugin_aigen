"""Offline tests for text presets, chat history collection, billing and portraits."""

import asyncio
import importlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_video_plugin as behavior
from aiohttp import web
from test_api_manager_urls import PACKAGE, load_api_manager
from test_image_input_order import At

load_api_manager()
config_mgr = importlib.import_module(PACKAGE + ".config_manager")
billing = importlib.import_module(PACKAGE + ".billing")
finance_store = importlib.import_module(PACKAGE + ".finance_store")
chat_history = importlib.import_module(PACKAGE + ".chat_history")
text_api = importlib.import_module(PACKAGE + ".text_api_manager")
DataManager = importlib.import_module(PACKAGE + ".data_manager").DataManager
Plain = behavior.Plain
PRESETS = ["画像", "正画像", "负画像", "克隆人格", "找对象"]


class Bot:
    """Serve a group history newest-page-first, repeating the anchor message."""

    def __init__(self, messages, page=3):
        self.messages, self.page, self.pages, self.fail = messages, page, 0, False

    async def call_action(self, action, **params):
        if action != "get_group_msg_history":
            return {"nickname": "小明", "sex": "male", "phone": "13800000000"}
        self.pages += 1
        if self.fail:
            raise RuntimeError("offline")
        end = len(self.messages)
        if params.get("message_id"):
            end = 1 + next(
                i
                for i, row in enumerate(self.messages)
                if row["message_id"] == params["message_id"]
            )
        return {"messages": self.messages[max(0, end - self.page) : end]}


def message(index, uid, text):
    return {
        "message_id": index,
        "time": index,
        "sender": {"user_id": uid},
        "message": [{"type": "text", "data": {"text": text}}],
    }


class TextEvent(behavior.Event):
    unified_msg_origin = "bot:GroupMessage:group"

    def __init__(self, chain, text, *, woken=False, bot=None, sender="99", admin=False):
        super().__init__(chain, text=text)
        self.is_at_or_wake_command = woken
        self.bot, self._sender_id, self.admin = bot, sender, admin

    def get_self_id(self):
        return "10000"

    def get_platform_name(self):
        return "aiocqhttp"

    def is_admin(self):
        return self.admin


def mention(text, rest="", woken=False, target="123", **kwargs):
    """Mirror the adapter: plain text, an At segment, then more plain text."""
    chain = [Plain(text), At(target)] + ([Plain(rest)] if rest else [])
    return TextEvent(
        chain, f"{text} @小明({target}) {rest}".strip(), woken=woken, **kwargs
    )


class TextModuleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.requests, self.failures = [], []
        self.reply = {
            "id": "r1",
            "choices": [{"message": {"content": "<think>想</think>他很友善"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
        }

        async def handler(request):
            self.requests.append(
                (request.path_qs, dict(request.headers), await request.json())
            )
            if self.failures:
                return web.Response(status=self.failures.pop(0), text="busy")
            if isinstance(self.reply, str):
                return web.Response(text=self.reply, content_type="text/event-stream")
            return web.json_response(self.reply)

        app = web.Application()
        app.router.add_post("/{path:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.base = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])

        cls = behavior.plugin_class()
        self.plugin = plugin = cls.__new__(cls)
        self.conf = plugin.text_conf = {
            **config_mgr.media_config(config_mgr.load_schema_defaults(), "text"),
            "interface_mode": "openai_chat",
            "base_url": self.base,
            "api_keys": "k",
            "model": "writer",
        }
        plugin.conf, plugin.video_conf = {"model": "image"}, {}
        plugin.audio_conf, plugin.file_conf = {}, {}
        plugin.context = SimpleNamespace()
        plugin.data_mgr = DataManager(root, {}, text_config=self.conf)
        await plugin.data_mgr.initialize()
        self.context = SimpleNamespace()
        plugin.text_mgr = text_api.TextApiManager(self.conf, root, self.context)
        plugin.chat_history = chat_history.ChatHistory(self.conf)
        plugin.billing = billing.BillingService(root / "billing.sqlite3", {})
        plugin.finance = finance_store.FinanceStore(plugin.billing.store)
        plugin.billing.finance = plugin.finance
        plugin._text_busy, plugin._video_generation_tasks = set(), set()
        plugin._video_collections, plugin._video_busy = {}, set()
        plugin._terminating = False

        async def close():
            if plugin.text_mgr._session:
                await plugin.text_mgr._session.close()

        self.addAsyncCleanup(close)
        self.bot = Bot(
            [message(i, "123" if i % 2 else "456", f"第{i}句") for i in range(1, 11)]
        )

    def price(self, amount="10", expression='tier("base", p * 2 + c * 8)'):
        owner = json.dumps(["aiocqhttp", "99"], separators=(",", ":"))
        if amount:
            code = self.plugin.finance.create_cards(
                "admin", uuid.uuid4().hex, amount, 1
            )["codes"][0]
            self.plugin.billing.store.redeem(owner, code)
        self.plugin.finance.save_prices(
            "admin", uuid.uuid4().hex, 0, [{"model": "writer", "expression": expression}]
        )
        return lambda: billing.money(self.plugin.billing.store.balance(owner)[0])

    async def send(self, event):
        replies = [r async for r in self.plugin.on_preset_request(event)]
        return "\n".join(part.text for chain in replies for part in chain)

    def resolve(self, event, prefixed=False):
        return self.plugin._resolve_text_command(event, event.message_str, prefixed)

    def test_section_sits_above_images_and_ships_the_five_presets(self):
        schema = json.loads(
            (Path(__file__).parents[1] / "_conf_schema.json").read_text("utf-8")
        )
        names = list(schema)
        self.assertEqual(
            names.index("text_settings") + 1, names.index("image_settings")
        )
        self.assertEqual(list(self.plugin.data_mgr.text_prompt_map), PRESETS)
        for preset in schema["text_settings"]["items"]["prompt_list"]["default"]:
            # AstrBot edits list items in a single-line input.
            self.assertNotIn("\n", preset)

    def test_unprefixed_presets_ignore_ordinary_conversation(self):
        for event in (
            TextEvent([Plain("找对象")], "找对象"),
            TextEvent([Plain("找对象好难")], "找对象好难"),
            mention("找对象", "这事怎么样了"),
            mention("帮我画像"),
            mention("生文字", "写首诗"),
        ):
            self.assertIsNone(self.resolve(event), event.message_str)
        request = self.resolve(mention("画像", " 50"))
        self.assertEqual((request["target"], request["rounds"]), ("123", "50"))
        leading = TextEvent(
            [At("123"), Plain(" 画像")], "@小明(123)  画像"
        )
        self.assertEqual(self.resolve(leading)["preset"], "画像")
        self.conf["preset_need_prefix"] = True
        self.assertIsNone(self.resolve(mention("画像")))

    def test_prefixed_requests_keep_extra_text_and_custom_prompts(self):
        request = self.resolve(mention("/画像", " 重点说饮食 20", woken=True), True)
        self.assertEqual(
            (request["preset"], request["extra"], request["rounds"]),
            ("画像", "重点说饮食", "20"),
        )
        request = self.resolve(mention("/生文字", " 夸夸他", woken=True), True)
        self.assertEqual(
            (request["preset"], request["prompt"], request["target"]),
            ("自定义", "夸夸他", "123"),
        )
        # Without a member the trailing number belongs to the prompt.
        event = TextEvent([Plain("/生文字 写 3")], "生文字 写 3", woken=True)
        self.assertEqual(self.resolve(event, True)["prompt"], "写 3")
        # A leading @bot only wakes it; a later one asks about the bot itself.
        woken = TextEvent([At("10000"), Plain("画像"), At("123")], "画像 @小明(123)")
        self.assertEqual(self.resolve(woken, True)["target"], "123")
        itself = TextEvent([Plain("画像"), At("10000")], "画像")
        self.assertEqual(self.resolve(itself, True)["target"], "10000")

    async def test_analysis_uses_ordered_history_and_bills_real_tokens(self):
        balance = self.price()
        event = mention("画像", bot=self.bot)
        self.assertEqual(await self.send(event), "他很友善")
        self.assertTrue(event.stopped)
        path, headers, body = self.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer k")
        self.assertIn("性格标签", body["messages"][0]["content"])
        material = body["messages"][1]["content"]
        self.assertIn("1. 第1句\n2. 第3句\n3. 第5句\n4. 第7句\n5. 第9句\n", material)
        self.assertNotIn("第2句", material)
        self.assertNotIn("13800000000", material)
        self.assertIn("画像", event.sent[0][0].text)
        self.assertIn("10 条群消息中提取到 小明 的 5 条", event.sent[1][0].text)
        self.assertEqual(balance(), "9.994")
        _, orders = self.plugin.billing.store.listing("review")
        self.assertEqual((orders[0]["media"], orders[0]["status"]), ("text", "settled"))
        stats = self.plugin.data_mgr.daily_stats["by_media"]["text"]["users"]
        self.assertEqual(stats, {"99": 1})

    async def test_history_scan_is_shared_limited_and_expires(self):
        history = self.plugin.chat_history
        event = mention("画像", bot=self.bot)
        first = await history.collect(event, "123", 2)
        self.assertEqual((first.texts, self.bot.pages), (["第7句", "第9句"], 2))
        # Another member reuses those pages; more rounds continue from the cursor.
        other = await history.collect(event, "456", 2)
        self.assertEqual((other.texts[-1], self.bot.pages), ("第10句", 2))
        self.assertEqual(len((await history.collect(event, "123", 50)).texts), 5)
        pages = self.bot.pages
        self.conf["max_msg_count"] = 2
        latest = await history.collect(event, "123", 50)
        self.assertEqual((latest.texts, self.bot.pages), (["第7句", "第9句"], pages))
        self.conf["history_cache_minutes"] = 0
        await history.collect(event, "123", 1)
        self.assertEqual(self.bot.pages, pages + 1)

    async def test_time_limit_uses_partial_history_and_later_continues(self):
        history, clock = self.plugin.chat_history, [0.0]
        event = mention("画像", bot=self.bot)
        read_page = chat_history.ChatHistory._read_page

        async def slow(event, scan):
            clock[0] += 40
            await read_page(event, scan)

        with (
            patch.object(chat_history, "monotonic", lambda: clock[0]),
            patch.object(history, "_read_page", slow),
        ):
            partial = await history.collect(event, "123", 50)
            self.assertEqual((partial.texts, self.bot.pages), (["第7句", "第9句"], 2))
            self.assertTrue(partial.timed_out)
            complete = await history.collect(event, "123", 4)
        self.assertEqual((len(complete.texts), self.bot.pages), (4, 4))
        self.assertFalse(complete.timed_out)

    async def test_failures_are_free_and_explain_themselves(self):
        balance = self.price()
        self.failures = [400]
        self.assertIn(
            "生文字接口错误（HTTP 400）", await self.send(mention("画像", bot=self.bot))
        )
        self.reply = {"choices": [{"message": {"content": ""}}], "usage": {}}
        self.assertIn("未返回文字", await self.send(mention("画像", bot=self.bot)))
        self.assertEqual((balance(), len(self.requests)), ("10", 2))
        self.plugin.chat_history._groups.clear()
        self.bot.fail = True
        self.assertIn(
            "读取群聊记录失败", await self.send(mention("画像", bot=self.bot))
        )
        self.assertIsNone(self.plugin.data_mgr.get_portrait("123"))

    async def test_temporary_errors_retry_and_charge_once(self):
        balance = self.price(expression='tier("base", fixed(1))')
        self.failures = [503, 429]
        with patch.object(text_api.asyncio, "sleep", new=AsyncMock()):
            self.assertEqual(
                await self.send(mention("画像", bot=self.bot)), "他很友善"
            )
        self.assertEqual((len(self.requests), balance()), (3, "9"))

    async def test_insufficient_balance_stops_before_reading_history(self):
        self.price(amount="")
        self.assertIn("余额不足", await self.send(mention("画像", bot=self.bot)))
        self.assertEqual((self.bot.pages, self.requests), (0, []))

    async def test_access_rules(self):
        self.conf["protected_user_ids"] = ["123"]
        self.assertIn("保护名单", await self.send(mention("画像", bot=self.bot)))
        self.conf["protected_user_ids"] = []
        self.conf["admin_presets"] = ["负画像"]
        self.assertIn("仅管理员", await self.send(mention("负画像", bot=self.bot)))
        self.assertEqual(self.requests, [])
        self.assertEqual(
            await self.send(mention("负画像", bot=self.bot, admin=True)), "他很友善"
        )
        self.assertIn("QQ（OneBot）群聊", await self.send(mention("画像")))
        hint = TextEvent([Plain("/画像")], "画像", woken=True)
        self.assertIn("用法：画像 @群友", await self.send(hint))
        self.conf["enabled"] = False
        silent = mention("画像", bot=self.bot)
        self.assertEqual((await self.send(silent), silent.stopped), ("", False))

    async def test_same_user_cannot_start_two_requests_at_once(self):
        gate = asyncio.Event()

        async def slow(*args):
            await gate.wait()
            return text_api.TextResult("完成", "writer")

        self.plugin.text_mgr.generate = slow
        first = asyncio.create_task(self.send(mention("画像", bot=self.bot)))
        while not self.plugin._text_busy:
            await asyncio.sleep(0)
        self.assertIn("正在运行", await self.send(mention("画像", bot=self.bot)))
        gate.set()
        self.assertEqual(await first, "完成")
        self.assertFalse(self.plugin._text_busy)

    async def test_recording_materials_are_not_taken_as_presets(self):
        event = mention("画像", bot=self.bot)
        key = self.plugin._video_session_key(event)
        self.plugin._video_collections[key] = {"kind": "video"}
        self.plugin._collect_video_request = AsyncMock(return_value=[])
        await self.send(event)
        self.plugin._collect_video_request.assert_awaited_once()
        self.assertEqual(self.requests, [])

    async def test_custom_prompt_without_member_and_other_protocols(self):
        event = lambda: TextEvent([Plain("/生文字 写诗")], "生文字 写诗", woken=True)
        self.assertEqual(await self.send(event()), "他很友善")
        self.assertEqual(
            self.requests[-1][2]["messages"], [{"role": "user", "content": "写诗"}]
        )
        self.plugin.text_mgr.config.update(
            interface_mode="openai_response",
            parameter_defaults='{"temperature":0.5,"max_tokens":99}',
        )
        self.reply = {
            "output": [
                {"type": "reasoning", "content": [{"text": "想"}]},
                {"type": "message", "content": [{"type": "output_text", "text": "R"}]},
            ]
        }
        self.assertEqual(await self.send(event()), "R")
        path, _, body = self.requests[-1]
        self.assertEqual(
            (path, body["max_output_tokens"], body["temperature"]),
            ("/v1/responses", 99, 0.5),
        )
        self.plugin.text_mgr.config.update(
            interface_mode="gemini_official", use_stream=True
        )
        parts = [{"text": "想", "thought": True}, {"text": "G"}]
        self.reply = "data: " + json.dumps(
            {"candidates": [{"content": {"parts": parts}}]}
        )
        self.assertEqual(await self.send(event()), "G")
        path, headers, body = self.requests[-1]
        self.assertEqual(
            path, "/v1beta/models/writer:streamGenerateContent?alt=sse"
        )
        self.assertEqual(headers["x-goog-api-key"], "k")
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 99)

    async def test_astrbot_provider_streams_and_reports_usage(self):
        balance = self.price()
        usage = SimpleNamespace(input=1000, output=500, input_cached=0, total=1500)
        calls = []

        class Provider:
            def get_model(self):
                return "writer"

            async def text_chat(self, **kwargs):
                calls.append("plain")
                return SimpleNamespace(
                    role="assistant", completion_text="完整", usage=usage, id="a"
                )

            async def text_chat_stream(self, **kwargs):
                calls.append(kwargs)
                yield SimpleNamespace(is_chunk=True, completion_text="完")
                yield SimpleNamespace(
                    is_chunk=False,
                    role="assistant",
                    completion_text="完整",
                    usage=usage,
                    id="b",
                )

        self.context.get_using_provider = lambda umo=None: Provider()
        self.context.get_provider_by_id = lambda provider_id: None
        self.plugin.text_mgr.config.update(
            interface_mode="astrbot_provider", use_stream=True
        )
        self.assertEqual(await self.send(mention("画像", bot=self.bot)), "完整")
        self.assertIn("性格标签", calls[0]["system_prompt"])
        self.assertEqual(balance(), "9.994")
        self.plugin.text_mgr.config["use_stream"] = False
        self.assertEqual(await self.send(mention("画像", bot=self.bot)), "完整")
        self.assertEqual((calls[-1], balance()), ("plain", "9.988"))
        self.plugin.text_mgr.config["provider_id"] = "gone"
        self.assertIn(
            "gone 不存在或未启用", await self.send(mention("画像", bot=self.bot))
        )

    async def test_saved_portrait_can_be_viewed_and_optionally_injected(self):
        async def view(event):
            return [r async for r in self.plugin.view_portrait_command(event)][0][
                0
            ].text

        look = mention("/查看画像", woken=True)
        self.assertIn("暂无", await view(look))
        await self.send(mention("画像", bot=self.bot))
        self.assertEqual(await view(look), "【小明】的画像\n他很友善")
        reloaded = DataManager(Path(self.directory.name), {})
        await reloaded.initialize()
        self.assertEqual(reloaded.get_portrait("123")["preset"], "画像")

        speaker = TextEvent([], "你好", sender="123")
        request = SimpleNamespace(system_prompt="人格")
        await self.plugin.inject_portrait(speaker, request)
        self.assertEqual(request.system_prompt, "人格")
        self.conf["inject_portrait"] = True
        await self.plugin.inject_portrait(speaker, request)
        self.assertIn("他很友善", request.system_prompt)
        await self.send(mention("克隆人格", bot=self.bot))
        request.system_prompt = "人格"
        await self.plugin.inject_portrait(speaker, request)
        self.assertEqual(request.system_prompt, "人格")


if __name__ == "__main__":
    unittest.main()
