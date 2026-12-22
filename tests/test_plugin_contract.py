import ast
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PluginContractTest(unittest.TestCase):
    def test_user_finance_commands_are_formally_registered_with_descriptions(self):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        registered = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for decorator in node.decorator_list:
                if (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "command"
                ):
                    registered[ast.literal_eval(decorator.args[0])] = node
        for name in ("AI充值", "AI余额", "AI账单"):
            self.assertIn(name, registered)
            self.assertIn("用法：/" + name, ast.get_docstring(registered[name]))
        self.assertNotIn("生成卡密", registered)
        self.assertNotIn("模型价格", registered)

    def test_schema_removes_only_requested_feature_groups(self):
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        removed = {
            "model_list",
            "text_to_image_model",
            "text_to_image_api_url",
            "text_to_image_api_keys",
            "image_aspect_ratio",
            "enable_luxury_mode",
            "luxury_request_count",
            "user_whitelist",
            "user_blacklist",
            "enable_obedient_mode",
            "obedient_whitelist",
            "group_whitelist",
            "group_blacklist",
            "enable_user_limit",
            "enable_group_limit",
            "enable_checkin",
            "checkin_fixed_reward",
            "enable_random_checkin",
            "checkin_random_reward_max",
            "preset_table_quality",
            "preset_table_columns",
            "enable_llm_auto_detect",
            "context_rounds",
            "auto_detect_confidence",
            "context_max_messages",
            "context_max_sessions",
            "enable_preset_ref_images",
            "enable_persona_mode",
            "persona_name",
            "persona_description",
            "persona_trigger_keywords",
            "persona_scene_prompts",
            "persona_default_prompt",
            "persona_photo_style",
            "enable_rebellious_mode",
            "rebellious_probability",
            "batch_max_images",
            "batch_concurrency",
            "batch_retries",
        }
        self.assertFalse(removed.intersection(schema))
        image_schema = schema["image_settings"]["items"]
        self.assertIn("model", image_schema)
        self.assertIn("image_resolution", image_schema)
        self.assertEqual(image_schema["prompt_list"]["default"], [])
        self.assertEqual(
            set(schema),
            {
                "global_settings",
                "text_settings",
                "image_settings",
                "video_settings",
                "audio_settings",
                "file_settings",
            },
        )
        self.assertNotIn("billing_prices", schema["global_settings"]["items"])
        self.assertNotIn("result_image_download_retries", image_schema)
        self.assertNotIn("download_retries", image_schema)
        self.assertNotIn(
            "result_video_download_retries",
            schema["video_settings"]["items"],
        )
        self.assertFalse(
            any(
                key.startswith("custom_")
                for key in schema["audio_settings"]["items"]
                if key != "custom_prompt_need_prefix"
            )
        )
        visible = [name for name, node in schema.items() if not node.get("invisible")]
        self.assertEqual(
            visible,
            [
                "global_settings",
                "text_settings",
                "image_settings",
                "video_settings",
                "audio_settings",
                "file_settings",
            ],
        )
        self.assertNotIn("仅generic模式", json.dumps(schema, ensure_ascii=False))

    def test_single_tool_and_unified_generation_path_are_present(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        api = (ROOT / "api_manager.py").read_text(encoding="utf-8")
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(main.count("@filter.llm_tool"), 5)
        self.assertIn('@filter.llm_tool(name="generate_image")', main)
        self.assertIn("async def generate_image(", main)
        for field in (
            "resolution: str =",
            "aspect_ratio: str =",
            "size: str =",
            "quality: str =",
            "background: str =",
            "output_format: str =",
            "output_compression: int | None =",
            "moderation: str =",
            "style: str =",
            "n: int | None =",
            "max_num_results: int | None =",
            "input_fidelity: str =",
            "partial_images: int | None =",
            "action: str =",
        ):
            self.assertIn(field, main)
        self.assertNotIn("generate_image_tool", main)
        self.assertTrue(schema["image_settings"]["items"]["enable_llm_tool"]["default"])
        self.assertTrue(schema["video_settings"]["items"]["enable_llm_tool"]["default"])
        tool_start = main.index('@filter.llm_tool(name="generate_image")')
        tool_source = main[tool_start:]
        self.assertIn("show_progress=False", tool_source)
        self.assertIn("include_result_text=False", tool_source)
        self.assertNotIn("use_text_to_image_api", main + api)
        self.assertNotIn("text_to_image_model", main + api)

    def test_new_trigger_switches_replace_legacy_prefix_setting(self):
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        image_schema = schema["image_settings"]["items"]
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("prefix", schema)
        self.assertEqual(image_schema["extra_prefix"]["default"], ["生图"])
        self.assertTrue(image_schema["custom_prompt_need_prefix"]["default"])
        self.assertFalse(image_schema["preset_need_prefix"]["default"])
        self.assertNotIn("memelite", json.dumps(schema, ensure_ascii=False).lower())
        self.assertNotIn("memelite", main.lower())
        self.assertNotIn("memelite", readme.lower())

    def test_personal_limit_is_not_used_for_generation(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        data_manager = (ROOT / "data_manager.py").read_text(encoding="utf-8")
        self.assertNotIn("decrease_user_count", main)
        self.assertNotIn("decrease_group_count", main)
        self.assertNotIn("_quota", main)
        self.assertNotIn("次数不足", main)
        self.assertNotIn("个人剩余：", main)
        self.assertNotIn("get_user_count", data_manager)
        self.assertNotIn("get_group_count", data_manager)
        self.assertIn("match_keyword_in_text", main)

    def test_removed_commands_and_legacy_helpers_are_gone(self):
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        data_manager = (ROOT / "data_manager.py").read_text(encoding="utf-8")
        image_manager = (ROOT / "image_manager.py").read_text(encoding="utf-8")
        api_manager = (ROOT / "api_manager.py").read_text(encoding="utf-8")
        utils = (ROOT / "utils.py").read_text(encoding="utf-8")

        self.assertNotIn("切换API模式", main)
        self.assertNotIn("切换模型", main)
        self.assertNotIn("user_prompts", data_manager)
        self.assertNotIn("preset_images", data_manager)
        self.assertNotIn("extract_pdfs_from_event", image_manager)
        self.assertNotIn("create_preset_table", image_manager)
        self.assertNotIn("_normalize_call_api_args", api_manager)
        self.assertNotIn("generic_prefer_images_api", api_manager)
        self.assertNotIn("normalize_model_list", utils)


if __name__ == "__main__":
    unittest.main()
