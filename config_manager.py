"""Helpers for the current grouped AstrBot configuration layout."""

from __future__ import annotations

import copy
import json
from pathlib import Path

AUDIO_ADAPTER_DEFAULTS = {
    "custom_create_path": "/v2/video_generation",
    "custom_query_path": "/v2/query/video_generation/{task_id}",
    "custom_body_template": '{"model":"{model}","prompt":"{prompt}","audios":"{audios}"}',
    "custom_headers": "{}",
    "custom_id_path": "id",
    "custom_status_path": "status",
    "custom_url_path": "url",
    "custom_error_path": "error.message",
    "custom_base64_path": "audio_base64",
    "custom_success_status": "",
    "custom_failure_status": "",
}

# Total attempts for each download and delivery stage, including the first one.
MEDIA_ATTEMPTS = 2
# Generated artifacts stay on disk this long.
CACHE_HOURS = 24
# Request parameters that always have a value. The JSON defaults override them.
FIXED_PARAMETERS = {
    "video": {"size": "", "seed": -1, "generate_audio": False, "watermark": False},
    "audio": {"speed": 1.0},
    "file": {"enable_preview": False},
}
# Voice used when none is configured. Voice names differ between protocols.
AUDIO_VOICES = {
    "minimax_speech": "male-qn-qingse",
    "gemini_official": "Kore",
    "dashscope": "Cherry",
}
DEFAULT_VOICE = "alloy"
# Settings of released versions that the schema keeps hidden for one purpose:
# migrate_legacy_settings() carries their values over after an upgrade.
LEGACY_TOOL_SWITCHES = {
    "image": "generate_image",
    "video": "generate_video",
    "audio": "generate_audio",
    "file": "generate_file",
}
LEGACY_KEYS = {"enable_llm_tool", "preset_need_prefix"}


def schema_defaults(schema: dict) -> dict:
    """Build an independent configuration tree from the current schema."""
    return {
        key: schema_defaults(node["items"])
        if node["type"] == "object"
        else copy.deepcopy(node.get("default"))
        for key, node in schema.items()
    }


def media_config(config: dict, kind: str = "image") -> dict:
    """Build one section's runtime view on top of the global settings.

    An empty address or key follows the global settings. A complete custom
    address belongs to one section only, so it never comes from there.

    Args:
        config: Grouped plugin configuration.
        kind: text, image, video, audio or file.

    Returns:
        An independent flat configuration for the section.
    """
    shared = config.get("global_settings", {})
    section = {
        key: value
        for key, value in config.get(f"{kind}_settings", {}).items()
        if key not in LEGACY_KEYS
    }
    view = {**shared, **FIXED_PARAMETERS.get(kind, {}), **section}
    for key in ("base_url", "api_keys"):
        if not str(section.get(key) or "").strip():
            view[key] = shared.get(key, "")
    if (
        kind in {"text", "image", "file"}
        and view.get("interface_mode") == "custom_endpoint"
    ):
        view["base_url"] = section.get("base_url", "")
    return view


def audio_voice(config: dict) -> str:
    """Return the configured voice, or the protocol's own default.

    Older versions stored "alloy" for every installation, so for protocols
    without that voice it means that nothing was chosen.
    """
    voice = str(config.get("voice") or "").strip()
    if voice in {"", "inherit", DEFAULT_VOICE}:
        return AUDIO_VOICES.get(config.get("interface_mode"), DEFAULT_VOICE)
    return voice


def migrate_legacy_settings(config: dict) -> tuple[bool, list[str]]:
    """Carry over switches that moved to the global settings or to AstrBot.

    Args:
        config: Grouped plugin configuration, updated in place.

    Returns:
        Whether the configuration changed, and the sections whose function
        tool was turned off and still has to be deactivated in AstrBot.
    """
    changed = False
    for kind in ("image", "video"):
        section = config.get(f"{kind}_settings", {})
        if section.get("preset_need_prefix"):
            config.setdefault("global_settings", {})["preset_need_prefix"] = True
            section["preset_need_prefix"] = False
            changed = True
    disabled = [
        kind
        for kind in LEGACY_TOOL_SWITCHES
        if config.get(f"{kind}_settings", {}).get("enable_llm_tool") is False
    ]
    return changed, disabled


def load_schema_defaults() -> dict:
    """Load the plugin schema defaults for tooling and offline checks."""
    return schema_defaults(
        json.loads(Path(__file__).with_name("_conf_schema.json").read_text("utf-8"))
    )
