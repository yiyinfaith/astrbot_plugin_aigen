import base64
import importlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import web
from PIL import Image
from test_api_manager_urls import PACKAGE, load_api_manager

load_api_manager()
module = importlib.import_module(PACKAGE + ".video_api_manager")
VideoApiManager, VideoError = module.VideoApiManager, module.VideoError
VideoDownloadError = module.VideoDownloadError
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isomiso2" + b"\0" * 32


class VideoImageSourceTest(unittest.TestCase):
    def test_actual_png_bytes_cache_paths_and_encoded_sources(self):
        out = io.BytesIO()
        Image.new("RGB", (2, 2), "red").save(out, format="PNG")
        raw = out.getvalue()
        encoded = base64.b64encode(raw).decode("ascii")
        expected = "data:image/png;base64," + encoded
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "QQ 图片 #1.png"
            path.write_bytes(raw)
            for source in (
                raw,
                bytearray(raw),
                str(path),
                path.as_uri(),
                "base64://" + encoded,
                expected,
            ):
                with self.subTest(source_type=type(source).__name__):
                    self.assertEqual(module.image_source(source), expected)
            path.write_bytes(b"not an image")
            with self.assertRaisesRegex(VideoError, "格式无法识别"):
                module.image_source(str(path))

    def test_public_qq_url_is_preserved_and_unresolved_token_is_rejected(self):
        url = "https://multimedia.nt.qq.com.cn/download?appid=1407&rkey=signed"
        self.assertEqual(module.image_source(url), url)
        with self.assertRaisesRegex(VideoError, "重新发送或引用图片"):
            module.image_source("UNRESOLVED_QQ_IMAGE_TOKEN.jpg")


class VideoPayloadTest(unittest.TestCase):
    def manager(self, mode, model="minimax_h3_lightx2v_no_pic", **extra):
        return VideoApiManager(
            dict(
                interface_mode=mode,
                model=model,
                duration=1,
                resolution="480p",
                aspect_ratio="16:9",
                **extra,
            ),
            Path("unused"),
        )

    def test_openai_reference_shape_and_seconds(self):
        m = self.manager("openai_video", "minimax_h3_lightx2v_v5")
        create, _query, body, _headers = m.build_request(
            "hello", ["image1", "image2"], [], []
        )
        self.assertEqual(create, "/v1/videos")
        self.assertEqual(body["seconds"], 1)
        self.assertEqual(
            body["input_reference"], [{"image_url": "image1"}, {"image_url": "image2"}]
        )
        self.assertNotIn("stream", body)

    def test_minimax_first_last_frame_roles(self):
        m = self.manager("minimax", "minimax_h3_lightx2v")
        _, _, body, _ = m.build_request("hello", ["a", "b"], [], [])
        self.assertEqual(body["resolution"], "480P")
        self.assertEqual(body["ratio"], "adaptive")
        self.assertEqual(
            [x["role"] for x in body["content"][1:]], ["first_frame", "last_frame"]
        )

    def test_minimax_square_ratio_uses_documented_provider_fallback(self):
        m = self.manager("minimax", "minimax_h3_image_audio_to_video")
        m.config["aspect_ratio"] = "1:1"
        _, _, body, _ = m.build_request("", ["a"], ["b"], [])
        self.assertEqual(body["ratio"], "1:1")
        m.config["interface_mode"] = "openai_video"
        with self.assertRaisesRegex(VideoError, "方形"):
            m.build_request("", ["a"], ["b"], [])

    def test_native_uses_model_in_path_and_native_resolution(self):
        m = self.manager("autodl_native", "minimax_h3_z0902")
        create, _, body, _ = m.build_request("hello", ["a"], [], [])
        self.assertEqual(create, "/api/v1/comfyui/comfyui_workflow/minimax_h3_z0902")
        self.assertNotIn("model", body)
        self.assertEqual(body["resolution"], "480p横(864*480)")
        self.assertEqual(body["ref_image_0"], "a")

    def test_audio_sync_matches_deployed_decoder_and_rejects_text(self):
        for mode in ("openai_video", "minimax", "autodl_native"):
            m = self.manager(mode, "minimax_h3_image_audio_to_video")
            _, _, body, _ = m.build_request("", ["a"], ["b"], [])
            self.assertNotIn("prompt", body)
            self.assertNotIn("seed", body)
            self.assertEqual(
                body["seconds" if mode == "openai_video" else "audio_duration"],
                1,
            )
            with self.assertRaisesRegex(VideoError, "不支持提示词"):
                m.build_request("must not disappear", ["a"], ["b"], [])

    def test_dashscope_accepts_legacy_and_generic_wan_models(self):
        legacy = self.manager("dashscope", "wan2.2-animate-move", use_stream=True)
        _, _, body, headers = legacy.build_request("", ["a"], [], ["b"])
        self.assertEqual(set(body), {"model", "input", "parameters"})
        self.assertEqual(body["parameters"], {"mode": "wan-std", "check_image": True})
        self.assertEqual(headers["X-DashScope-Async"], "enable")
        self.assertNotIn("stream", body)

        generic = self.manager("dashscope", "wan3.0-video", use_stream=True)
        _, _, body, headers = generic.build_request(
            "人物向镜头挥手", ["a", "b"], ["c"], ["d"]
        )
        self.assertEqual(body["model"], "wan3.0-video")
        self.assertEqual(body["input"]["img_url"], "a")
        self.assertEqual(body["input"]["image_urls"], ["a", "b"])
        self.assertEqual(body["input"]["audio_url"], "c")
        self.assertEqual(body["input"]["video_url"], "d")
        self.assertEqual(body["input"]["prompt"], "人物向镜头挥手")
        self.assertEqual(headers["X-DashScope-Async"], "enable")

    def test_autodl_accepts_forward_compatible_workflow_id(self):
        m = self.manager("autodl_native", "my-custom-wan-model")
        create, _, body, _ = m.build_request("hello", ["a"], ["b"], ["c"])
        self.assertEqual(create, "/api/v1/comfyui/comfyui_workflow/my-custom-wan-model")
        self.assertEqual(body["prompt"], "hello")
        self.assertEqual(body["duration"], 1)
        self.assertEqual(body["ref_image_0"], "a")
        self.assertEqual(body["ref_audio_0"], "b")
        self.assertEqual(body["ref_video_0"], "c")

    def test_forward_compatible_model_can_use_media_without_prompt(self):
        for mode in ("openai_video", "minimax", "autodl_native", "seedance"):
            with self.subTest(mode):
                m = self.manager(mode, "provider-model-with-media-input")
                _create, _query, body, _headers = m.build_request("", ["image"], [], [])
                if mode == "openai_video":
                    self.assertEqual(body["input_reference"], {"image_url": "image"})
                elif mode == "minimax" or mode == "seedance":
                    self.assertTrue(body["content"])
                else:
                    self.assertEqual(body["ref_image_0"], "image")

    def test_seedance_reference_media_and_succeeded_result(self):
        m = self.manager("seedance", "doubao-seedance-1-0-pro", generate_audio=True)
        _, query, body, _ = m.build_request("hello", ["a", "b"], ["c"], ["d"])
        self.assertEqual(query, "/api/v3/contents/generations/tasks/{task_id}")
        self.assertEqual(len(body["content"]), 5)
        self.assertTrue(body["generate_audio"])
        self.assertEqual(
            m.parse_task(
                {
                    "id": "x",
                    "status": "succeeded",
                    "content": {"video_url": "https://media.test/v.mp4"},
                }
            )[:3],
            ("x", "succeeded", "https://media.test/v.mp4"),
        )

    def test_custom_template_typed_tokens_and_response_paths(self):
        m = self.manager(
            "custom_endpoint",
            custom_body_template=json.dumps(
                {
                    "description": "{prompt}",
                    "seconds": "{duration}",
                    "pictures": "{images}",
                    "stream": "{stream}",
                }
            ),
            custom_id_path="output.id",
            custom_status_path="output.state",
            custom_url_path="output.results.0.url",
            use_stream=True,
        )
        _, _, body, _ = m.build_request('quotes " and \n newline', ["a"], [], [])
        self.assertEqual(body["seconds"], 1)
        self.assertEqual(body["pictures"], ["a"])
        self.assertIs(body["stream"], True)
        self.assertEqual(
            m.parse_task(
                {
                    "output": {
                        "id": "t",
                        "state": "done",
                        "results": [{"url": "https://media.test/v.mp4"}],
                    }
                }
            )[:3],
            ("t", "done", "https://media.test/v.mp4"),
        )

    def test_model_media_constraints_reject_before_paid_submission(self):
        with self.assertRaises(VideoError):
            self.manager("openai_video").build_request(
                "hello", ["must not silently drop"], [], []
            )
        with self.assertRaises(VideoError):
            self.manager("minimax", "minimax_h3_lightx2v").build_request(
                "hello", ["a"], [], []
            )
        with self.assertRaises(VideoError):
            self.manager("minimax", "minimax_h3_lightx2v_v5").build_request(
                "hello", ["a"], [], [], 15
            )

    def test_invalid_natural_duration_ratio_and_exact_size_are_not_silently_changed(
        self,
    ):
        for prompt in ("猫 -1秒", "猫 1.5秒", "猫 2:1"):
            with self.subTest(prompt), self.assertRaises(VideoError):
                self.manager("openai_video").build_request(prompt, [], [], [])
        with self.assertRaises(VideoError):
            self.manager("openai_video", size="1280x720").build_request(
                "cloud", [], [], []
            )

    def test_explicit_quality_overrides_take_precedence_and_tasks_are_isolated(self):
        import io

        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (1, 1)).save(buffer, "PNG")
        m = self.manager("openai_video")
        m.config["routes"] = {"image_to_video": {"interface_mode": "openai_video"}}
        _, prepared = m.prepare(
            "猫 768p 9:16",
            [buffer.getvalue()],
            [],
            [],
            options=module.VideoOptions(resolution="480p", aspect_ratio="16:9"),
        )
        _, _, body, _ = prepared.build_request("猫 768p 9:16", ["image"], [], [])
        self.assertEqual(body["model"], "minimax_h3_lightx2v_v5")
        self.assertEqual(
            (body["resolution"], body["orientation"]), ("480p", "landscape")
        )
        self.assertEqual(m.config["model"], "minimax_h3_lightx2v_no_pic")

    def test_documented_official_alias_constraints_reject_incompatible_frame_resolution(
        self,
    ):
        m = self.manager("minimax", "MiniMax-H3", reference_mode="first_last_frame")
        m.config.update(duration=5, resolution="1440p")
        with self.assertRaises(VideoError):
            m.build_request("hello", ["first", "last"], [], [])

    def test_base_url_normalization_and_prompt_overrides(self):
        for base in (
            "https://api.test",
            "https://api.test/v1",
            "https://api.test/v1/videos",
        ):
            self.assertEqual(
                module.endpoint(base, "/v1/videos"), "https://api.test/v1/videos"
            )
        self.assertEqual(
            module.endpoint(
                "https://ark.test/api/v3", "/api/v3/contents/generations/tasks"
            ),
            "https://ark.test/api/v3/contents/generations/tasks",
        )
        self.assertEqual(
            module.endpoint("https://api.test/proxy", "/v1/videos"),
            "https://api.test/proxy/v1/videos",
        )
        p = module.video_params("一秒? 实际 1秒 768p 9:16", {"duration": 5})
        self.assertEqual(
            (p["duration"], p["resolution"], p["ratio"]), (1, "768p", "9:16")
        )
        self.assertEqual(
            module.media_sources("data:video/mp4;base64,YQ=="),
            ["data:video/mp4;base64,YQ=="],
        )


class VideoLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.requests = []
        self.polls = 0
        self.fail = False
        self.download_failures = 0
        self.sse = False
        self.app = web.Application()
        self.app.router.add_post("/v1/videos", self.create)
        self.app.router.add_get("/v1/videos/task", self.poll)
        self.app.router.add_get("/result.mp4", self.download)
        self.app.router.add_post("/v2/video_generation", self.create)
        self.app.router.add_get("/v2/query/video_generation/task", self.poll)
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])
        polling = patch.object(VideoApiManager, "poll_interval", 0.1)
        polling.start()
        self.addCleanup(polling.stop)
        self.manager = VideoApiManager(
            {
                "interface_mode": "openai_video",
                "base_url": self.base,
                "api_keys": "do-not-send-to-media",
                "model": "minimax_h3_lightx2v_no_pic",
                "duration": 1,
                "resolution": "480p",
                "aspect_ratio": "16:9",
                "poll_timeout": 10,
                "use_stream": True,
                "auto_route": False,
            },
            Path(self.tmp.name),
        )

    async def asyncTearDown(self):
        if self.manager._session:
            await self.manager._session.close()
        await self.runner.cleanup()
        self.tmp.cleanup()

    async def create(self, request):
        self.requests.append(await request.json())
        if self.fail:
            return web.json_response({"error": "rejected"}, status=500)
        if self.sse:
            return web.Response(
                text='data: {"id":"task","status":"queued"}\n\ndata: {"heartbeat":true}\n\n',
                content_type="text/event-stream",
            )
        if request.path.startswith("/v2/"):
            return web.json_response({"task_id": "task"})
        return web.json_response({"id": "task", "status": "queued"})

    async def poll(self, request):
        self.polls += 1
        if request.path.startswith("/v2/"):
            return web.json_response(
                {
                    "task": {
                        "id": "task",
                        "status": "running" if self.polls == 1 else "succeeded",
                        **(
                            {"content": {"url": self.base + "/result.mp4"}}
                            if self.polls > 1
                            else {}
                        ),
                    }
                }
            )
        if self.polls == 1:
            return web.json_response({"id": "task", "status": "in_progress"})
        return web.json_response(
            {"id": "task", "status": "completed", "url": self.base + "/result.mp4"}
        )

    async def download(self, request):
        self.assertNotIn("Authorization", request.headers)
        if self.download_failures:
            self.download_failures -= 1
            return web.Response(status=503, text="temporary media failure")
        return web.Response(body=MP4, content_type="video/mp4")

    async def test_submit_once_poll_twice_download_without_key_and_record(self):
        result = await self.manager.generate("hello", [])
        self.assertEqual(result.path.read_bytes(), MP4)
        self.assertEqual(result.url, self.base + "/result.mp4")
        self.assertEqual(result.url_expires_at, "")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.polls, 2)
        self.assertNotIn("stream", self.requests[0])
        self.assertEqual(self.requests[0]["seconds"], 1)
        info = json.loads(next(self.manager.data_dir.glob("*.json")).read_text("utf-8"))
        self.assertEqual(info["task_id"], "task")
        self.assertEqual(info["status"], "completed")
        self.assertNotIn("do-not-send-to-media", json.dumps(info))

    async def test_record_storage_failure_does_not_abandon_or_resubmit_paid_task(self):
        with patch.object(Path, "write_text", side_effect=OSError(28, "disk full")):
            result = await self.manager.generate("hello", [])
        self.assertEqual(result.task_id, "task")
        self.assertEqual(result.path.read_bytes(), MP4)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.polls, 2)
        self.assertEqual(list(self.manager.data_dir.glob("*.json")), [])
        self.assertEqual(list(self.manager.data_dir.glob("*.tmp")), [])

    async def test_failed_record_update_keeps_previous_task_id_intact(self):
        self.manager.data_dir.mkdir(parents=True, exist_ok=True)
        job = self.manager.data_dir / "task.json"
        original = {"task_id": "task", "status": "queued"}
        job.write_text(json.dumps(original), "utf-8")
        with patch.object(Path, "replace", side_effect=OSError(28, "disk full")):
            saved = await self.manager._save_job_record(
                job, {"task_id": "task", "status": "completed"}
            )
        self.assertFalse(saved)
        self.assertEqual(json.loads(job.read_text("utf-8")), original)
        self.assertFalse(job.with_suffix(".tmp").exists())

    async def test_timeout_without_saved_record_still_returns_paid_task_id(self):
        self.manager.config["poll_timeout"] = 1
        request = AsyncMock(return_value={"id": "task-paid", "status": "queued"})
        with (
            patch.object(VideoApiManager, "_json_request", new=request),
            patch.object(Path, "write_text", side_effect=OSError(28, "disk full")),
            self.assertRaises(VideoError) as raised,
        ):
            await self.manager.generate("hello", [])
        self.assertIn("task-paid", str(raised.exception))
        self.assertNotIn("任务记录已保留", str(raised.exception))
        self.assertEqual(
            sum(args.args[0] == "POST" for args in request.await_args_list), 1
        )

    async def test_download_retries_stop_after_two_attempts(self):
        self.download_failures = 1
        result = await self.manager.generate("hello", [])
        self.assertEqual(result.path.read_bytes(), MP4)
        self.download_failures = 3
        with self.assertRaises(VideoDownloadError):
            await self.manager.generate("hello", [])

    async def test_download_failure_keeps_upstream_url_for_fallback(self):
        with (
            patch.object(
                VideoApiManager,
                "download_video",
                new=AsyncMock(side_effect=VideoError("download unavailable")),
            ),
            self.assertRaises(VideoDownloadError) as raised,
        ):
            await self.manager.generate("hello", [])
        self.assertEqual(raised.exception.url, self.base + "/result.mp4")
        self.assertEqual(raised.exception.url_expires_at, "")
        info = json.loads(next(self.manager.data_dir.glob("*.json")).read_text("utf-8"))
        self.assertEqual(info["url"], self.base + "/result.mp4")

    def test_url_expiry_is_read_without_inventing_a_ttl(self):
        self.assertEqual(
            module._url_expiry(
                {"output": {"expires_at": 1_800_000_000}},
                "https://media.test/result.mp4",
            ),
            "2027-01-15 08:00:00 UTC",
        )
        self.assertEqual(
            # Below a real timestamp this is a lifetime, not a date.
            module._url_expiry({}, "https://media.test/result.mp4?expires=123"),
            "",
        )
        self.assertEqual(module._url_expiry({}, "https://media.test/result.mp4"), "")

    async def test_sse_heartbeat_does_not_lose_task_id(self):
        self.sse = True
        result = await self.manager.generate("hello", [])
        self.assertEqual(result.task_id, "task")
        self.assertEqual(len(self.requests), 1)

    async def test_minimax_v2_submit_poll_download_lifecycle(self):
        self.manager.config["interface_mode"] = "minimax"
        result = await self.manager.generate("first text second text", [])
        self.assertEqual(result.path.read_bytes(), MP4)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.polls, 2)
        self.assertEqual(
            self.requests[0]["content"],
            [{"type": "text", "text": "first text second text"}],
        )
        self.assertEqual(self.requests[0]["duration"], 1)

    async def test_permanent_poll_error_keeps_id_and_is_not_retried(self):
        original = VideoApiManager._json_request
        polls = []

        async def request(manager, method, *args):
            if method == "GET":
                polls.append(method)
                raise module.VideoHttpError("API Key 鉴权失败（HTTP 401）", 401)
            return await original(manager, method, *args)

        with (
            patch.object(VideoApiManager, "_json_request", request),
            self.assertRaisesRegex(VideoError, "task.*401"),
        ):
            await self.manager.generate("hello", [])
        self.assertEqual(len(polls), 1)
        self.assertEqual(len(self.requests), 1)

    async def test_failed_submission_is_never_retried(self):
        self.fail = True
        with self.assertRaises(VideoError):
            await self.manager.generate("hello", [])
        self.assertEqual(len(self.requests), 1)

    async def test_invalid_query_template_does_not_submit(self):
        self.manager.config.update(
            interface_mode="custom_endpoint",
            custom_query_path="/missing-placeholder",
            custom_body_template="{}",
        )
        with self.assertRaises(VideoError):
            await self.manager.generate("hello", [])
        self.assertEqual(self.requests, [])

    async def test_poll_failure_keeps_task_id_and_record_without_resubmitting(self):
        original = VideoApiManager._json_request

        async def request(manager, method, *args):
            if method == "GET":
                raise VideoError("temporary")
            return await original(manager, method, *args)

        with (
            patch.object(VideoApiManager, "_json_request", request),
            self.assertRaisesRegex(VideoError, "task"),
        ):
            await self.manager.generate("hello", [])
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(list(self.manager.data_dir.glob("*.json")))
