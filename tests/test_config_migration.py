"""Tests for the current grouped configuration contract."""

import copy
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import test_video_plugin as behavior

from config_manager import (
    LEGACY_KEYS,
    audio_voice,
    media_config,
    migrate_legacy_settings,
    schema_defaults,
)

ROOT = Path(__file__).resolve().parents[1]


class ConfigSchemaTest(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads((ROOT / "_conf_schema.json").read_text("utf-8"))
        self.defaults = schema_defaults(self.schema)

    def test_schema_exposes_only_current_grouped_sections(self):
        self.assertEqual(
            set(self.schema),
            {
                "global_settings",
                "text_settings",
                "image_settings",
                "video_settings",
                "audio_settings",
                "file_settings",
            },
        )
        for group in self.defaults.values():
            self.assertIsInstance(group, dict)

    def test_new_install_has_no_builtin_presets_or_legacy_fields(self):
        for kind in ("image", "video", "audio"):
            settings = self.defaults[f"{kind}_settings"]
            self.assertEqual(settings["prompt_list"], [])
            self.assertNotIn("result_image_download_retries", settings)
            self.assertNotIn("result_video_download_retries", settings)
            self.assertNotIn("download_retries", settings)
        self.assertNotIn("billing_prices", self.defaults["global_settings"])
        self.assertIn("/AI余额", self.defaults["global_settings"]["help_text"])
        self.assertNotIn("_config_layout_version", self.defaults)
        self.assertNotIn("custom_create_path", self.defaults["audio_settings"])

    def test_schema_defaults_are_independent(self):
        first = schema_defaults(self.schema)
        second = schema_defaults(self.schema)
        first["image_settings"]["prompt_list"].append("local-only")
        first["video_settings"]["routes"][0]["model"] = "local-only"
        self.assertEqual(second["image_settings"]["prompt_list"], [])
        self.assertNotEqual(
            second["video_settings"]["routes"][0]["model"], "local-only"
        )

    def test_media_config_merges_global_and_media_settings(self):
        config = copy.deepcopy(self.defaults)
        config["global_settings"]["timeout"] = 42
        config["video_settings"]["model"] = "video-model"
        self.assertEqual(
            media_config(config, "video")["timeout"],
            42,
        )
        self.assertEqual(media_config(config, "video")["model"], "video-model")

    def test_sections_are_collapsed_and_stay_compact(self):
        def leaves(items):
            for key, node in items.items():
                if node["type"] == "object":
                    yield from leaves(node["items"])
                else:
                    yield key, node

        rows = [
            row for group in self.schema.values() for row in leaves(group["items"])
        ]
        hidden = {key for key, node in rows if node.get("invisible")}
        self.assertTrue(all(group["collapsed"] for group in self.schema.values()))
        self.assertEqual(hidden, LEGACY_KEYS)
        self.assertLessEqual(
            len([key for key, node in rows if not node.get("invisible")]), 73
        )

    def test_conditions_reference_an_existing_setting_of_the_same_group(self):
        def check(items):
            for key, node in items.items():
                for name, value in node.get("condition", {}).items():
                    with self.subTest(key=key):
                        self.assertIn(name, items)
                        options = items[name].get("options", [True, False])
                        self.assertIn(value, options)
                if node["type"] == "object":
                    check(node["items"])

        for group in self.schema.values():
            check(group["items"])
        image = self.schema["image_settings"]["items"]
        self.assertEqual(image["routes"]["condition"], {"auto_route": True})
        video = self.schema["video_settings"]["items"]
        self.assertEqual(video["model"]["condition"], {"auto_route": False})

    def test_connection_is_shared_unless_a_section_overrides_it(self):
        config = copy.deepcopy(self.defaults)
        config["global_settings"].update(base_url="https://all.test", api_keys="all")
        config["video_settings"].update(base_url="https://video.test", api_keys=" ")
        for kind in ("text", "image", "audio", "file"):
            view = media_config(config, kind)
            self.assertEqual(
                (view["base_url"], view["api_keys"]), ("https://all.test", "all")
            )
        view = media_config(config, "video")
        self.assertEqual(
            (view["base_url"], view["api_keys"]), ("https://video.test", "all")
        )

    def test_a_complete_custom_address_never_comes_from_the_global_settings(self):
        config = copy.deepcopy(self.defaults)
        config["global_settings"].update(base_url="https://all.test", api_keys="all")
        for kind in ("text", "image", "video", "audio", "file"):
            config[f"{kind}_settings"]["interface_mode"] = "custom_endpoint"
            view = media_config(config, kind)
            expected = "https://all.test" if kind in {"video", "audio"} else ""
            self.assertEqual((view["base_url"], view["api_keys"]), (expected, "all"))

    def test_removed_parameters_keep_their_values_in_the_runtime_view(self):
        video = media_config(self.defaults, "video")
        self.assertEqual(
            (video["seed"], video["generate_audio"], video["watermark"], video["size"]),
            (-1, False, False, ""),
        )
        self.assertEqual(media_config(self.defaults, "audio")["speed"], 1.0)
        for kind in ("image", "video", "audio", "file"):
            self.assertFalse("enable_llm_tool" in media_config(self.defaults, kind))

    def test_voice_falls_back_to_the_default_of_each_protocol(self):
        for mode, expected in (
            ("openai_speech", "alloy"),
            ("openai_chat", "alloy"),
            ("minimax_speech", "male-qn-qingse"),
            ("gemini_official", "Kore"),
            ("dashscope", "Cherry"),
        ):
            for stored in ("", "alloy", "inherit", None):
                self.assertEqual(
                    audio_voice({"interface_mode": mode, "voice": stored}), expected
                )
            self.assertEqual(
                audio_voice({"interface_mode": mode, "voice": "mine"}), "mine"
            )

    def test_an_old_preset_switch_moves_to_the_global_settings_once(self):
        config = copy.deepcopy(self.defaults)
        self.assertEqual(migrate_legacy_settings(config), (False, []))
        config["video_settings"]["preset_need_prefix"] = True
        self.assertEqual(migrate_legacy_settings(config), (True, []))
        self.assertTrue(config["global_settings"]["preset_need_prefix"])
        self.assertTrue(media_config(config, "image")["preset_need_prefix"])
        # The administrator can turn the shared switch off again afterwards.
        config["global_settings"]["preset_need_prefix"] = False
        self.assertEqual(migrate_legacy_settings(config), (False, []))


class ToolSwitchMigrationTest(unittest.IsolatedAsyncioTestCase):
    def plugin(self, context):
        class Config(dict):
            save_config = Mock()

        config = Config(
            image_settings={"enable_llm_tool": False},
            audio_settings={"enable_llm_tool": False},
            video_settings={"enable_llm_tool": True},
        )
        cls = behavior.plugin_class()
        plugin = cls.__new__(cls)
        plugin.root_conf, plugin.context = config, context
        plugin._config_migrated, plugin._disabled_tools = migrate_legacy_settings(
            config
        )
        return plugin, config

    async def test_tools_turned_off_before_the_upgrade_stay_off(self):
        context = SimpleNamespace(deactivate_llm_tool_async=AsyncMock(return_value=True))
        plugin, config = self.plugin(context)
        await plugin._finish_legacy_migration()
        self.assertEqual(
            [call.args[0] for call in context.deactivate_llm_tool_async.await_args_list],
            ["generate_image", "generate_audio"],
        )
        self.assertTrue(config["image_settings"]["enable_llm_tool"])
        config.save_config.assert_called_once_with()
        # AstrBot owns the switch from now on, so nothing is left to carry over.
        self.assertEqual(migrate_legacy_settings(config), (False, []))

    async def test_a_failed_switch_is_kept_and_older_astrbot_is_supported(self):
        def deactivate(name):
            if name == "generate_image":
                raise RuntimeError("offline")
            return True

        plugin, config = self.plugin(SimpleNamespace(deactivate_llm_tool=deactivate))
        await plugin._finish_legacy_migration()
        self.assertFalse(config["image_settings"]["enable_llm_tool"])
        self.assertTrue(config["audio_settings"]["enable_llm_tool"])
        config.save_config.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
