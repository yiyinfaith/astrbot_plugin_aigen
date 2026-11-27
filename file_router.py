"""File generation intent parsing, dual tool-mode selection and route validation."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .video_router import VideoError

FILE_MODES = (
    "openai_chat",
    "openai_response",
    "gemini_official",
    "custom_endpoint",
)

FILE_TOOL_MODES = ("builtin", "local")
FILE_TOOL_MODE_LABELS = {
    "builtin": "模型内置工具（沙盒）",
    "local": "本地工具（Word/Excel/PPT/PDF）",
}

FILE_TARGETS = ("auto", "word", "excel", "ppt", "pdf")
FILE_TARGET_LABELS = {
    "auto": "自动判断",
    "word": "Word 文档",
    "excel": "Excel 表格",
    "ppt": "PPT 演示文稿",
    "pdf": "PDF 文档",
}
FILE_TARGET_ALIASES = {
    "auto": "auto",
    "自动": "auto",
    "word": "word",
    "doc": "word",
    "docx": "word",
    "文档": "word",
    "excel": "excel",
    "xls": "excel",
    "xlsx": "excel",
    "表格": "excel",
    "ppt": "ppt",
    "pptx": "ppt",
    "演示": "ppt",
    "演示文稿": "ppt",
    "幻灯片": "ppt",
    "pdf": "pdf",
}

OFFICE_CONVERTIBLE_TO_PDF = {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"}
PDF_CONVERTIBLE_TARGETS = {"word", "excel", "ppt"}

_SIMPLE_CONVERT_RE = re.compile(
    r"^(?:请|帮我|帮忙)?(?:直接)?(?:转换?|转为|转成|导出为?|输出为?)?\s*"
    r"(?:pdf|word|docx|excel|xlsx|ppt|pptx)(?:\s*文件|\s*文档|\s*表格|\s*格式)?[。！!？?]?$",
    re.IGNORECASE,
)


@dataclass
class FileOptions:
    """Normalized file generation / processing request options."""

    prompt: str = ""
    prompt_segments: int = 0
    target_format: str = "auto"
    tool_mode: str = ""
    parameters: dict = field(default_factory=dict)


def normalize_target_format(value: str) -> str:
    """Normalize a user or tool target format string."""
    key = str(value or "").strip().lower()
    if not key:
        return "auto"
    if key in FILE_TARGET_ALIASES:
        return FILE_TARGET_ALIASES[key]
    raise VideoError(
        "目标文件格式仅支持 auto（自动）、word、excel、ppt 或 pdf。"
    )


def parse_file_materials(
    fragments: list[str],
    target_format: str = "auto",
    tool_mode: str = "",
) -> FileOptions:
    """Merge ordered user text fragments for a file task."""
    normalized_target = normalize_target_format(target_format)
    texts = [str(item).strip() for item in fragments if str(item).strip()]
    return FileOptions(
        prompt="\n".join(texts),
        prompt_segments=len(texts),
        target_format=normalized_target,
        tool_mode=str(tool_mode or "").strip().lower(),
    )


def is_simple_conversion_prompt(prompt: str, target_format: str) -> bool:
    """Return whether prompt expresses only a direct format conversion."""
    text = str(prompt or "").strip()
    if not text:
        return True
    if not _SIMPLE_CONVERT_RE.fullmatch(text):
        return False
    lower = text.lower()
    if target_format == "pdf":
        return "pdf" in lower
    if target_format == "word":
        return "word" in lower or "docx" in lower
    if target_format == "excel":
        return "excel" in lower or "xlsx" in lower
    if target_format == "ppt":
        return "ppt" in lower or "pptx" in lower
    return False


def detect_direct_local_conversion(
    options: FileOptions,
    files: list,
    images: list,
    effective: dict,
) -> tuple[str, str] | None:
    """Detect zero-token direct local conversion (Office->PDF or PDF->Office).

    Returns ``(direction, target)`` such as ``("office_to_pdf", "pdf")`` or
    ``("pdf_to_office", "word")`` when eligible; otherwise ``None``.
    """
    if effective.get("tool_mode") != "local":
        return None
    if not files or images:
        return None

    target = effective.get("target_format", options.target_format) or "auto"
    suffixes = [
        ("." + str(getattr(item, "name", "") or "").rsplit(".", 1)[-1].lower())
        if "." in str(getattr(item, "name", "") or "")
        else ""
        for item in files
    ]

    if target == "auto" and options.prompt:
        match = _SIMPLE_CONVERT_RE.fullmatch(options.prompt.strip())
        if match:
            lower = options.prompt.strip().lower()
            if "pdf" in lower:
                target = "pdf"
            elif "word" in lower or "docx" in lower:
                target = "word"
            elif "excel" in lower or "xlsx" in lower:
                target = "excel"
            elif "ppt" in lower or "pptx" in lower:
                target = "ppt"

    if target == "pdf" and all(s in OFFICE_CONVERTIBLE_TO_PDF for s in suffixes):
        if is_simple_conversion_prompt(options.prompt, "pdf"):
            return ("office_to_pdf", "pdf")

    if target in PDF_CONVERTIBLE_TARGETS and all(s == ".pdf" for s in suffixes):
        if is_simple_conversion_prompt(options.prompt, target):
            sub_cfg = _sub_config(effective, target)
            if not sub_cfg.get("enable", True):
                return None
            return ("pdf_to_office", target)

    return None


def _sub_config(config: dict, key: str) -> dict:
    section = config.get(key)
    return dict(section) if isinstance(section, dict) else {}


def select_file_route(
    config: dict,
    options: FileOptions,
    files: list,
    images: list,
    *,
    validate_materials: bool = True,
) -> tuple[str, dict]:
    """Validate materials and build the effective file generation config."""
    from .generation_capabilities import (
        parameter_defaults,
        validate_options,
    )
    from .model_capabilities import allows, has_range, merge_model_ranges

    if not config.get("enabled", True):
        raise VideoError("生文件功能已在配置中关闭。")

    effective = {
        **{key: value for key, value in config.items() if value is not None},
        **parameter_defaults(config),
    }

    overrides = dict(options.parameters or {})
    if options.tool_mode and "tool_mode" not in overrides:
        overrides["tool_mode"] = options.tool_mode
    if options.target_format and options.target_format != "auto" and "target_format" not in overrides:
        overrides["target_format"] = options.target_format

    effective.setdefault("tool_mode", "builtin")
    effective.setdefault("interface_mode", "openai_chat")
    effective.setdefault("target_format", "auto")

    model = str(effective.get("model", "") or "").strip()
    effective["model"] = model
    effective = merge_model_ranges(effective, model)

    validated = validate_options(
        "file",
        effective,
        overrides,
        has_reference=bool(files or images),
    )
    effective.update(validated)

    tool_mode = str(effective.get("tool_mode", "builtin") or "builtin").strip().lower()
    if tool_mode not in FILE_TOOL_MODES:
        raise VideoError("工具模式仅支持 builtin（模型内置工具）或 local（本地工具）。")
    effective["tool_mode"] = tool_mode

    target_format = normalize_target_format(effective.get("target_format", "auto"))
    effective["target_format"] = target_format

    # Apply format sub-switches in local tool mode.
    if tool_mode == "local":
        word_cfg = _sub_config(effective, "word")
        excel_cfg = _sub_config(effective, "excel")
        ppt_cfg = _sub_config(effective, "ppt")
        if target_format == "word" and not word_cfg.get("enable", True):
            raise VideoError("本地工具模式的 Word 功能已在配置中关闭。")
        if target_format == "excel" and not excel_cfg.get("enable", True):
            raise VideoError("本地工具模式的 Excel 功能已在配置中关闭。")
        if target_format == "ppt" and not ppt_cfg.get("enable", True):
            raise VideoError("本地工具模式的 PPT 功能已在配置中关闭。")

    direct = detect_direct_local_conversion(options, files, images, effective)
    effective["_direct_local_conversion"] = direct

    if validate_materials:
        if not options.prompt.strip() and not files and not images:
            raise VideoError("请至少发送文字需求、文档文件或图片材料后再 /生成。")
        if not direct:
            mode = str(effective.get("interface_mode", "openai_chat") or "openai_chat")
            if mode not in FILE_MODES:
                raise VideoError(
                    "生文件接口格式仅支持 openai_chat、openai_response、gemini_official 或 custom_endpoint。"
                )
            if not model:
                raise VideoError(
                    "请先在「生文件设置」中配置默认生文件模型 ID；未提交生成任务。"
                )
            for key, count, label in (
                ("input_text", len(options.prompt), "输入文本字符数"),
                ("input_images", len(images), "输入图片数量"),
                ("input_files", len(files), "输入文件数量"),
            ):
                if has_range(effective, key) and not allows(effective, key, count):
                    raise VideoError(
                        f"模型 {model} 的{label}范围不包含当前输入 {count}。"
                    )

    return tool_mode, effective
