"""Regression tests for bugs identified and fixed during the full code audit."""

from __future__ import annotations

import base64
import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image as PILImage

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_video_plugin as behavior

utils = importlib.import_module(behavior.PACKAGE + ".utils")
api_manager_mod = importlib.import_module(behavior.PACKAGE + ".api_manager")
image_manager_mod = importlib.import_module(behavior.PACKAGE + ".image_manager")
image_router = importlib.import_module(behavior.PACKAGE + ".image_router")
audio_router = importlib.import_module(behavior.PACKAGE + ".audio_router")
video_router = importlib.import_module(behavior.PACKAGE + ".video_router")
file_local = importlib.import_module(behavior.PACKAGE + ".file_local_tools")
file_api = importlib.import_module(behavior.PACKAGE + ".file_api_manager")
capabilities = importlib.import_module(behavior.PACKAGE + ".generation_capabilities")
gen_params = importlib.import_module(behavior.PACKAGE + ".generation_params")
model_caps = importlib.import_module(behavior.PACKAGE + ".model_capabilities")
billing = importlib.import_module(behavior.PACKAGE + ".billing")
model_prices = importlib.import_module(behavior.PACKAGE + ".model_prices")
finance_store = importlib.import_module(behavior.PACKAGE + ".finance_store")


class FullAuditFixRegressionTest(unittest.IsolatedAsyncioTestCase):
    async def test_structured_word_ppt_excel_local_tools_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            img_buf = io.BytesIO()
            PILImage.new("RGB", (40, 40), (10, 120, 220)).save(img_buf, format="PNG")
            tb = file_local.FileLocalToolbox(
                Path(tmp),
                {"word": {"enable": True}, "excel": {"enable": True}, "ppt": {"enable": True}},
                [],
                [img_buf.getvalue()],
            )
            try:
                # Uploaded image is placed under outputs/images for DocumentSessionStore
                self.assertTrue((tb.outputs_dir / "images" / "image_1.png").is_file())

                # Structured Word flow with theme alias
                res = json.loads(
                    await tb.execute_tool(
                        "create_document",
                        {"title": "季度复盘", "format": "word", "theme": "modern"},
                    )
                )
                self.assertTrue(res["ok"], res)
                doc_id = res["document_id"]
                res_blk = json.loads(
                    await tb.execute_tool(
                        "add_blocks",
                        {
                            "document_id": doc_id,
                            "blocks": [
                                {"type": "heading", "level": 1, "text": "核心结论"},
                                {"type": "paragraph", "text": "增长显著。"},
                            ],
                        },
                    )
                )
                self.assertTrue(res_blk["ok"], res_blk)
                res_fin = json.loads(
                    await tb.execute_tool("finalize_document", {"document_id": doc_id})
                )
                self.assertTrue(res_fin["ok"], res_fin)
                res_exp = json.loads(
                    await tb.execute_tool(
                        "export_document",
                        {"document_id": doc_id, "output_filename": "review_no_ext"},
                    )
                )
                self.assertTrue(res_exp["ok"], res_exp)
                self.assertTrue(res_exp["filename"].endswith(".docx"))
                self.assertGreater(res_exp["size"], 0)

                # Structured PPT flow with dict bullets
                ppt_doc = json.loads(
                    await tb.execute_tool(
                        "create_document", {"title": "汇报", "format": "ppt"}
                    )
                )
                self.assertTrue(ppt_doc["ok"], ppt_doc)
                res_slides = json.loads(
                    await tb.execute_tool(
                        "add_slides",
                        {
                            "document_id": ppt_doc["document_id"],
                            "slides": [
                                {
                                    "type": "content_slide",
                                    "title": "亮点",
                                    "bullets": [{"text": "第一点"}, "第二点"],
                                }
                            ],
                        },
                    )
                )
                self.assertTrue(res_slides["ok"], res_slides)
                await tb.execute_tool(
                    "finalize_document", {"document_id": ppt_doc["document_id"]}
                )
                ppt_exp = json.loads(
                    await tb.execute_tool(
                        "export_document", {"document_id": ppt_doc["document_id"]}
                    )
                )
                self.assertTrue(ppt_exp["ok"], ppt_exp)
                self.assertTrue(ppt_exp["filename"].endswith(".pptx"))

                # Structured Excel workbook flow
                wb_res = json.loads(
                    await tb.execute_tool(
                        "create_workbook", {"title": "销售表", "sheets": ["汇总", "明细"]}
                    )
                )
                self.assertTrue(wb_res["ok"], wb_res)
                self.assertIn("汇总", wb_res["sheets"])
                wr_res = json.loads(
                    await tb.execute_tool(
                        "write_rows",
                        {
                            "workbook_id": wb_res["workbook_id"],
                            "sheet_name": "汇总",
                            "rows": [["区域", "销售额"], ["华东", 1200]],
                        },
                    )
                )
                self.assertTrue(wr_res["ok"], wr_res)
                ex_res = json.loads(
                    await tb.execute_tool(
                        "export_workbook",
                        {
                            "workbook_id": wb_res["workbook_id"],
                            "output_filename": "sales_summary",
                        },
                    )
                )
                self.assertTrue(ex_res["ok"], ex_res)
                self.assertTrue(ex_res["filename"].endswith(".xlsx"))
                self.assertGreater(ex_res["size"], 0)

                # Plain-text create_office_file for Word must not produce blank docx
                plain_word = json.loads(
                    await tb.execute_tool(
                        "create_office_file",
                        {
                            "filename": "plain_note.docx",
                            "file_type": "word",
                            "content": "第一段正文内容\n第二段正文内容",
                        },
                    )
                )
                self.assertTrue(plain_word["ok"], plain_word)
                read_back = json.loads(
                    await tb.execute_tool("read_file", {"filename": "plain_note.docx"})
                )
                self.assertIn("第一段正文内容", read_back["content"])

                # Gemini schema compatibility: every property must declare "type"
                for schema in tb.tool_schemas():
                    for prop_name, prop in schema["parameters"].get("properties", {}).items():
                        self.assertIn("type", prop, f"{schema['name']}.{prop_name} missing type")
                        if prop["type"] == "array":
                            self.assertIn("items", prop)
                            if prop["items"].get("type") == "array":
                                self.assertIn("items", prop["items"])
            finally:
                tb.close()

    async def test_excel_script_strips_env_secrets_and_blocks_disallowed_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("AIGEN_AUDIT_SECRET_TEST")
            os.environ["AIGEN_AUDIT_SECRET_TEST"] = "TOP_SECRET_VALUE"
            tb = file_local.FileLocalToolbox(
                Path(tmp),
                {"excel": {"enable": True, "allow_local_excel_script": True}},
                [],
                [],
            )
            try:
                res = json.loads(
                    await tb.execute_tool(
                        "execute_excel_script",
                        {
                            "code": (
                                "import os, pathlib\n"
                                "print('LEAK=' + os.environ.get('AIGEN_AUDIT_SECRET_TEST', 'NONE'))\n"
                                "out = pathlib.Path(os.environ['OUTPUT_DIR'])\n"
                                "(out / 'ok.csv').write_text('a,b\\n1,2\\n', encoding='utf-8')\n"
                                "(out / 'bad.sh').write_text('echo hi', encoding='utf-8')\n"
                            )
                        },
                    )
                )
                self.assertTrue(res["ok"], res)
                self.assertIn("LEAK=NONE", res["stdout"])
                self.assertEqual(res["created_files"], ["ok.csv"])
            finally:
                tb.close()
                if old is None:
                    os.environ.pop("AIGEN_AUDIT_SECRET_TEST", None)
                else:
                    os.environ["AIGEN_AUDIT_SECRET_TEST"] = old

    async def test_usage_accumulator_preserves_total_tokens_and_handles_null_candidates(self):
        acc = file_api._UsageAccumulator()
        acc.add_response({"id": "resp-123", "usage": {"total_tokens": 5000}})
        payload = acc.to_payload()
        self.assertEqual(payload["id"], "resp-123")
        self.assertEqual(payload["usage"], {"total_tokens": 5000})
        self.assertNotIn("input_tokens", payload["usage"])
        usage = billing.Usage()
        usage.response(payload)
        self.assertEqual(usage.values["total_tokens"], 5000)

        acc2 = file_api._UsageAccumulator()
        acc2.add_response(
            {
                "usageMetadata": {
                    "promptTokenCount": 100,
                    "candidatesTokenCount": None,
                    "thoughtsTokenCount": 50,
                }
            }
        )
        p2 = acc2.to_payload()
        self.assertEqual(p2["usage"]["input_tokens"], 100)
        self.assertEqual(p2["usage"]["output_tokens"], 50)

    async def test_gemini_sse_coalescing_and_bare_data_url_extraction(self):
        sse = (
            'data: {"candidates":[{"content":{"parts":[{"text":"下载 [a.txt](https://ex"}]}}]}\n'
            'data: {"candidates":[{"content":{"parts":[{"text":"ample.com/a.txt)"}]}}]}\n'
        )
        parsed = file_api.FileApiManager._parse_sse_response("gemini_official", sse)
        parts = parsed["candidates"][0]["content"]["parts"]
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]["text"], "下载 [a.txt](https://example.com/a.txt)")

        b64 = base64.b64encode(b"hello file").decode("ascii")
        with tempfile.TemporaryDirectory() as tmp:
            mgr = file_api.FileApiManager({"model": "m"}, Path(tmp))
            text, paths, _, _ = await mgr._extract_builtin_outputs(
                data={
                    "choices": [
                        {
                            "message": {
                                "content": f"Here is file: data:text/plain;base64,{b64} and trailing English prose."
                            }
                        }
                    ]
                },
                outputs_dir=Path(tmp),
                effective={"interface_mode": "openai_chat", "max_file_size_mb": 5},
            )
            self.assertEqual(len(paths), 1)
            self.assertEqual(paths[0].read_bytes(), b"hello file")
            self.assertIn("trailing English prose", text)

    def test_ssrf_artifact_guard_and_error_detail_recursion_and_capabilities(self):
        for bad in (
            "http://127.0.0.1:6185/secret",
            "http://127.1/secret",
            "http://2130706433/secret",
            "http://0x7f000001/secret",
            "http://0177.0.0.1/secret",
            "http://0/secret",
            "http://2852039166/latest/meta-data/",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost/admin",
            "http://localhost./admin",
            "http://foo.local./a.png",
            "http://metadata.google.internal./computeMetadata/v1/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://user:pass@example.com/a.png",
            "file:///etc/passwd",
        ):
            with self.assertRaises(utils.UnsafeUrlError, msg=bad):
                utils.ensure_safe_artifact_url(bad, allowed_host="api.example.com")
        self.assertTrue(
            utils.ensure_safe_artifact_url("http://127.0.0.1:9999/a.png", allowed_host="127.0.0.1")
        )
        self.assertFalse(
            utils.ensure_safe_artifact_url("https://storage.googleapis.com/a.png", allowed_host="api.example.com")
        )

        # concise_error_detail must not RecursionError on numeric JSON arrays
        self.assertEqual(utils.concise_error_detail("[429]"), "429")
        self.assertEqual(utils.concise_error_detail([400, 429]), "400; 429")
        self.assertIn(
            "API key not valid",
            utils.concise_error_detail('[{"error": {"code": 400, "message": "API key not valid."}}]'),
        )

        # Image supported_ranges is no longer dead code
        specs = capabilities.parameter_specs(
            "image",
            {
                "interface_mode": "openai_image",
                "model": "gpt-image-1",
                "supported_ranges": {"output_resolution": "2K,4K", "output_aspect_ratio": "1:1,16:9"},
            },
        )
        self.assertEqual(specs["resolution"].choices, ("2K", "4K"))
        self.assertEqual(specs["aspect_ratio"].choices, ("1:1", "16:9"))

        # model_capabilities handles float-formatted integers
        self.assertEqual(model_caps._numeric_values("5.0,10.0"), (5, 10))

        # generation_params validates default ratio & scans past invalid ratio tokens
        self.assertEqual(gen_params.normalize_aspect_ratio("invalid", default="bad"), "1:1")
        resolved = gen_params.resolve_image_generation_params("1/2 cup of coffee in 16:9")
        self.assertEqual(resolved["aspect_ratio"], "16:9")

    def test_billing_files_variable_overflow_and_comparison_guards(self):
        expr = model_prices.compile_price({"model": "file-m", "expression": "files * 0.5"})
        self.assertFalse(expr.legacy)

        for bad_expr in (
            "p / 1e-9999999",
            'u("resolution") == "832p" ? (nil < nil ? 1 : 2) : 3',
            "true < false ? 1 : 2",
        ):
            with self.assertRaises(billing.BillingError, msg=bad_expr):
                model_prices.compile_price({"model": "m", "expression": bad_expr})

        with tempfile.TemporaryDirectory() as tmp:
            store = billing.BillingStore(Path(tmp) / "billing.db")
            fin = finance_store.FinanceStore(store)
            for bad_amount in ("1e999999", "1e-9999999"):
                with self.assertRaises(billing.BillingError, msg=bad_amount):
                    fin.set_balance("admin", "op-" + bad_amount, "qq", "u1", "0", bad_amount)

    async def test_media_pipeline_null_error_inherit_voice_local_read_and_aspect(self):
        png_buf = io.BytesIO()
        PILImage.new("RGB", (4, 4), (255, 0, 0)).save(png_buf, format="PNG")
        b64_png = base64.b64encode(png_buf.getvalue()).decode("ascii")
        mgr = api_manager_mod.ApiManager({"model": "gpt-image-1"})
        res = await mgr._parse_images_api_success_response(
            json.dumps({"data": [{"b64_json": b64_png}], "error": None})
        )
        self.assertIsInstance(res, bytes)

        url = mgr.extract_image_url(
            {"data": [{"b64_json": None, "url": "https://cdn.example.com/a.png"}]}
        )
        self.assertEqual(url, "https://cdn.example.com/a.png")

        _, eff = audio_router.select_audio_route(
            {
                "enabled": True,
                "auto_route": True,
                "interface_mode": "minimax_speech",
                "minimax_voice": "male-qn-qingse",
                "routes": [
                    {
                        "__template_key": "text_to_speech",
                        "model": "speech-2.8-hd",
                        "voice": "inherit",
                    }
                ],
            },
            audio_router.parse_audio_materials(["你好"], "朗读"),
            [],
        )
        self.assertEqual(eff["minimax_voice"], "male-qn-qingse")
        self.assertNotEqual(eff.get("voice"), "inherit")

        img_eff = image_router.select_image_route(
            {
                "auto_route": True,
                "model": "gpt-image-1",
                "_model_capabilities": {"gpt-image-1": {"output_resolution": "2K,4K"}},
                "routes": [{"__template_key": "text_to_image", "model": ""}],
            },
            [],
            "gpt-image-1",
        )
        self.assertEqual(img_eff.get("supported_ranges", {}).get("output_resolution"), "2K,4K")

        im = image_manager_mod.ImageManager({})
        with tempfile.TemporaryDirectory() as tmp:
            secret_file = Path(tmp) / "secret.png"
            secret_file.write_bytes(png_buf.getvalue())
            with self.assertRaises(image_manager_mod.UnsafeImageUrlError):
                await im.load_user_url(str(secret_file))

        wide_buf = io.BytesIO()
        PILImage.new("RGB", (2000, 1), (0, 255, 0)).save(wide_buf, format="PNG")
        out_img = im._extract_first_frame_sync(wide_buf.getvalue())
        self.assertIsNotNone(out_img)

        opts = video_router.parse_video_command(["动作迁移 --duration 5.5"])
        self.assertEqual(opts.duration, 5.5)


if __name__ == "__main__":
    unittest.main()
