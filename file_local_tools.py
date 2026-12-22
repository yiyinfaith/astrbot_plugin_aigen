"""Local Office/PDF tool execution engine for AIGen file generation."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import sys
import tempfile
from collections.abc import Container, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .file_inputs import CollectedFile, sanitize_upload_name
from .office_engine.compat import LiteralText, WrittenDecimal, import_pymupdf
from .office_engine.domain.document.contracts import (
    AddBlocksRequest,
    CreateDocumentRequest,
    ExportDocumentRequest,
    FinalizeDocumentRequest,
    SUPPORTED_THEMES,
    normalize_raw_block_payloads,
    normalize_slide_bullets,
)
from .office_engine.domain.document.export_pipeline import (
    export_document_via_pipeline,
)
from .office_engine.domain.document.render_backends import (
    DocumentRenderBackendConfig,
    NodeDocumentRenderBackend,
    attach_render_backend_config,
    build_document_render_backends,
)
from .office_engine.domain.document.session_store import (
    DocumentSessionStore,
    attach_document_style_defaults,
)
from .office_engine.domain.workbook.contracts import (
    CreateWorkbookRequest,
    ExportWorkbookRequest,
    WriteRowsRequest,
)
from .office_engine.domain.workbook.session_store import WorkbookSessionStore
from .office_engine.services.office_generator import OfficeGenerator
from .office_engine.services.pdf_converter import PDFConverter
from .office_engine.services.preview_generator import PreviewGenerator
from .office_engine.services.python_renderer import (
    clean_text,
    is_cell,
    item_text,
    table_rows,
    write_document,
    write_docx,
    write_pptx,
)
from .office_engine.utils import extract_ppt_text, extract_word_text

TEXT_SUFFIXES = {
    ".txt",
    ".md",
    ".markdown",
    ".json",
    ".csv",
    ".xml",
    ".yaml",
    ".yml",
    ".html",
    ".htm",
    ".py",
    ".js",
    ".ts",
    ".css",
    ".sql",
    ".log",
    ".ini",
    ".toml",
    ".cfg",
    *(
        f".{name}"
        for name in (
            "tsv svg java c h cpp hpp cs go rs rb php sh bat ps1 kt swift lua r vue jsx tsx scss less conf env "
            "properties srt vtt ass tex bib rst diff patch gradle dart scala pl m proto graphql"
        ).split()
    ),
}

_BINARY_SUFFIXES = {
    f".{name}"
    for name in (
        "pdf image png jpg jpeg gif webp bmp tif tiff ico psd heic audio mp3 wav flac ogg m4a aac amr "
        "video mp4 mov avi mkv webm zip rar 7z gz tar bz2 xz exe dll so bin iso apk jar class pyc "
        "xlsm xlsb dotx potx odt ods odp rtf epub mobi ttf otf woff woff2 db sqlite sqlite3"
    ).split()
}
MAX_READ_CHARS = 30000


def _sub_cfg(config: dict, key: str) -> dict:
    val = config.get(key)
    return dict(val) if isinstance(val, dict) else {}


_THEME_ALIASES = {
    "default": "business_report",
    "business_report": "business_report",
    "business_blue": "business_report",
    "modern": "project_review",
    "project_review": "project_review",
    "editorial": "project_review",
    "academic": "project_review",
    "executive": "executive_brief",
    "executive_brief": "executive_brief",
    "warm_amber": "executive_brief",
}

_SAFE_SCRIPT_ENV_KEYS = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMP",
    "TEMP",
    "TMPDIR",
    "VIRTUAL_ENV",
    "PYTHONHOME",
)

_ALLOWED_SCRIPT_OUTPUT_EXTS = {
    ".xlsx",
    ".xlsm",
    ".xls",
    ".csv",
    ".tsv",
    ".json",
    ".txt",
    ".md",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".docx",
    ".pptx",
}


def _normalize_theme_name(raw: str) -> str:
    key = str(raw or "").strip().lower()
    if not key:
        return "business_report"
    mapped = _THEME_ALIASES.get(key, key)
    return mapped if mapped in SUPPORTED_THEMES else "business_report"


def _unique_output_path(
    directory: Path, filename: str, reserved: Container[Path] = ()
) -> Path:
    base = sanitize_upload_name(filename, fallback="output.bin")
    candidate = _safe_child(directory, base)
    if candidate not in reserved and not candidate.exists():
        return candidate
    stem, dot, ext = base.rpartition(".")
    counter = 2
    while True:
        alt = f"{stem}_{counter}.{ext}" if dot else f"{base}_{counter}"
        candidate = _safe_child(directory, alt)
        if candidate not in reserved and not candidate.exists():
            return candidate
        counter += 1


def _read_text(path: Path) -> str:
    """Decode text the way Chinese Windows writes it: UTF-8, UTF-16 with BOM, or GBK."""
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _safe_child(base: Path, filename: str) -> Path:
    name = sanitize_upload_name(filename, fallback="output.bin")
    candidate = (base / name).resolve()
    base_resolved = base.resolve()
    if candidate != base_resolved and base_resolved not in candidate.parents:
        raise ValueError("非法文件路径。")
    return candidate


_OFFICE_SUFFIXES = {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".pdf"}
_OFFICE_TYPES = {
    "word": ".docx",
    "docx": ".docx",
    "doc": ".docx",
    "excel": ".xlsx",
    "xlsx": ".xlsx",
    "xls": ".xlsx",
    "ppt": ".pptx",
    "pptx": ".pptx",
}
_TEXT_TYPES = {
    "txt": ".txt",
    "text": ".txt",
    "md": ".md",
    "markdown": ".md",
    "csv": ".csv",
    "json": ".json",
    "html": ".html",
}
# What may follow an apostrophe that keeps a value as text.
_QUOTED_VALUE = re.compile(r"=.*|[-+]?[\d.,/:%\- ]*\d[\d.,/:%\- ]*", re.DOTALL)
_NUMBER_TEXT = re.compile(r"-?(?:0|[1-9]\d{0,10})(?:\.\d+)?")
_CODE_HEADER = re.compile(r"\s*(?:.*(?:版本号?|章节号?|编号|序号|代码|月份|年月|日期)|(?:.*\b)?(?:version|chapter|code|month|date|id))\s*", re.IGNORECASE)
_PADDED_NUMBER = re.compile(r"0\d+")


def _with_suffix(filename: str, suffix: str, fallback: str) -> str:
    """Give a file name the wanted suffix, replacing another Office suffix."""
    name = filename or fallback
    if name.lower().endswith(suffix):
        return name
    current = Path(name).suffix
    if current.lower() in _OFFICE_SUFFIXES:
        name = name[: -len(current)] or fallback
    return name + suffix


def _typed_rows(rows: list[list[Any]]) -> list[list[Any]]:
    """Store numeric text of a whole sheet as numbers so Excel can calculate with it.

    Models send table cells as text. A leading apostrophe keeps a cell as text, and
    numbers too long for Excel stay text. So do columns with zero-padded codes and
    columns whose header names a code, version or date. Trailing zeros stay visible.
    """
    header = rows[0] if rows else []
    codes = {
        index
        for index, name in enumerate(header)
        if isinstance(name, str) and _CODE_HEADER.fullmatch(name)
    }
    for row in rows:
        for index, cell in enumerate(row):
            if isinstance(cell, str) and _PADDED_NUMBER.fullmatch(cell.strip()):
                codes.add(index)

    def typed(index: int, cell: Any) -> Any:
        if is_cell(cell):
            cell = item_text(cell)
        if isinstance(cell, (list, dict)):
            return json.dumps(cell, ensure_ascii=False)
        if not isinstance(cell, str):
            return cell
        cell = clean_text(cell)
        if cell.startswith("'") and _QUOTED_VALUE.fullmatch(cell[1:]):
            text = cell[1:]
            return LiteralText(text) if text.startswith("=") else text
        text = cell.strip()
        # Excel keeps 15 significant digits.
        digits = len(text.replace(".", "").lstrip("-0"))
        if index in codes or digits > 15 or not _NUMBER_TEXT.fullmatch(text):
            return cell
        if "." not in text:
            return int(text)
        return WrittenDecimal(text) if text.endswith("0") else float(text)

    return [[typed(index, cell) for index, cell in enumerate(row)] for row in rows]


def _excel_sheets(content: list[Any]) -> list[Any]:
    """Return the sheets of a list, which may also be the rows of a single sheet."""
    if content and all(
        isinstance(item, dict)
        and any(isinstance(item.get(key), list) for key in ("data", "rows"))
        for item in content
    ):
        return content
    return [{"name": "Sheet1", "data": content}]


_BLOCK_KEYS = {
    "type", "title", "subtitle", "heading", "text", "runs", "content", "items", "bullets", "paragraph",
    "paragraphs", "table", "headers", "rows", "metrics", "path", "blocks", "columns", "data", "list",
    "hero_banner", "accent_box", "summary_card", "metric_cards", "image", "group", "toc", "page_template",
}  # fmt: skip
# Payload fields that steer the layout and never appear in the document.
_LAYOUT_KEY = re.compile(
    r"(?:.*_)?(?:type|style|align|alignment|grid|emphasis|color|font|format|variant|theme|template|density"
    r"|layout|orientation|path|url|id|level|levels|mode|size|width|height|fill|background|accent|border)"
    r"|filename|theme_name|header_footer|metadata"
)


def _payload_texts(value: Any, key: str = "") -> Iterator[str]:
    """Yield every piece of text in a document payload, layout settings left out."""
    if isinstance(value, dict):
        for name, item in value.items():
            if not _LAYOUT_KEY.fullmatch(str(name)):
                yield from _payload_texts(item, str(name))
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _payload_texts(item, key)
    elif isinstance(value, str) and value.strip():
        yield value


def _csv_text(content: Any) -> Any:
    """Write rows sent as JSON as comma-separated text; other content stays as it is."""
    rows = content
    if isinstance(content, str):
        try:
            rows = json.loads(content)
        except ValueError:
            return content
    if not isinstance(rows, list) or not any(isinstance(row, (list, dict)) for row in rows):
        return content
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerows(table_rows(rows))
    return buffer.getvalue()


def _word_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Merge the simple fields of a Word payload into ``blocks`` if it uses both.

    Also unwraps ``[{"title": ..., "paragraphs": [...]}]``, a document sent as a list,
    and turns a list of plain records into a table.
    """
    blocks = payload.get("blocks")
    if isinstance(blocks, list) and blocks:
        if all(isinstance(block, dict) and not _BLOCK_KEYS & block.keys() for block in blocks):
            payload, blocks = {**payload, "table": payload.get("table") or blocks}, []
    else:
        table = payload.get("table")
        records = isinstance(table, list) and any(isinstance(row, dict) for row in table)
        if not isinstance(table, dict) and not records:
            return payload
        blocks = []

    def simple(part: dict[str, Any]) -> list[Any]:
        paragraphs = part.get("paragraphs") or []
        paragraphs = paragraphs if isinstance(paragraphs, list) else [paragraphs]
        found = [
            item if isinstance(item, dict) else {"type": "paragraph", "text": str(item)}
            for item in paragraphs
        ]
        table = part.get("table")
        if isinstance(table, dict):
            found.append({**table, "type": "table"})
        elif isinstance(table, list) and table:
            header, *rows = table_rows(table)
            found.append({"type": "table", "headers": header, "rows": rows})
        return found

    merged = simple(payload)
    title = payload.get("title")
    for block in blocks:
        if (
            isinstance(block, dict)
            and not block.get("type")
            and any(key in block for key in ("paragraphs", "table", "blocks"))
        ):
            heading = block.get("title") or block.get("heading")
            if heading and len(blocks) == 1 and not title:
                title = heading
            elif heading:
                merged.append({"type": "heading", "level": 1, "text": str(heading)})
            for key in ("subtitle", "text", "content"):
                value = block.get(key) or []
                merged += simple({"paragraphs": value})
            merged += simple(block)
            for key in ("items", "bullets", "points"):
                if items := block.get(key):
                    merged.append({"type": "list", "items": items if isinstance(items, list) else [items]})
            if block.get("headers") or block.get("rows"):
                merged.append({"type": "table", **{key: block.get(key) or [] for key in ("headers", "rows")}})
            if block.get("metrics"):
                merged.append({"type": "metric_cards", "metrics": block["metrics"]})
            nested = block.get("blocks")
            merged += nested if isinstance(nested, list) else []
        else:
            merged.append(block)
    result = {key: value for key, value in payload.items() if key not in {"paragraphs", "table"}}
    if title:
        result["title"] = title
        # The Node renderer reads the title from the metadata.
        metadata = payload.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        result["metadata"] = {**metadata, "title": metadata.get("title") or str(title)}
    return {**result, "blocks": merged}


def _slice_text(
    pieces: Iterable[str], offset: int, limit: int
) -> tuple[str, int | None]:
    """Return one page of a text stream and the offset of the next page."""
    collected: list[str] = []
    position, end = 0, offset + limit
    for piece in pieces:
        start, position = position, position + len(piece)
        if position <= offset:
            continue
        collected.append(piece[max(0, offset - start) : max(0, end - start)])
        if position > end:
            return "".join(collected), end
    return "".join(collected), None


def local_engine_status() -> dict[str, Any]:
    """Inspect installed Python/Node/LibreOffice capabilities."""
    import importlib.util

    node_backend = NodeDocumentRenderBackend()
    with tempfile.TemporaryDirectory() as tmp:
        pdf_conv = PDFConverter(Path(tmp))
        try:
            pdf_caps = dict(pdf_conv._capabilities)
            office_to_pdf_backend = pdf_conv._office_to_pdf_backend
            word_backend = pdf_conv._word_backend
            excel_backend = pdf_conv._excel_backend
        finally:
            pdf_conv._shutdown_executor()

    return {
        "python_docx": importlib.util.find_spec("docx") is not None,
        "openpyxl": importlib.util.find_spec("openpyxl") is not None,
        "python_pptx": importlib.util.find_spec("pptx") is not None,
        "pymupdf": importlib.util.find_spec("pymupdf") is not None
        or importlib.util.find_spec("fitz") is not None,
        "pdfplumber": importlib.util.find_spec("pdfplumber") is not None,
        "pdf2docx": importlib.util.find_spec("pdf2docx") is not None,
        "node_renderer": node_backend.is_available(),
        "node_renderer_entry": str(node_backend.entry_path),
        "office_to_pdf": pdf_caps.get("office_to_pdf", False),
        "office_to_pdf_backend": office_to_pdf_backend or "不可用",
        "pdf_to_word": pdf_caps.get("pdf_to_word", False),
        "pdf_to_word_backend": word_backend or "不可用",
        "pdf_to_excel": pdf_caps.get("pdf_to_excel", False),
        "pdf_to_excel_backend": excel_backend or "不可用",
    }


class FileLocalToolbox:
    """Per-task sandboxed Office/PDF tool execution surface."""

    def __init__(
        self,
        task_dir: Path,
        config: dict,
        files: list[CollectedFile],
        images: list[bytes],
    ):
        self.task_dir = Path(task_dir)
        self.inputs_dir = self.task_dir / "inputs"
        self.outputs_dir = self.task_dir / "outputs"
        # Place task images under outputs/images so DocumentSessionStore
        # (workspace_dir=outputs_dir) resolves `images/image_1.png` directly.
        self.images_dir = self.outputs_dir / "images"
        for d in (self.inputs_dir, self.outputs_dir, self.images_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Set by the tool loop before each round; None outside of it.
        self.turns_left: int | None = None
        self._export_paths: dict[tuple[str, str], Path] = {}
        self.config = dict(config or {})
        self.word_cfg = _sub_cfg(self.config, "word")
        self.excel_cfg = _sub_cfg(self.config, "excel")

        self.excel_script_enabled = bool(
            self.excel_cfg.get("allow_local_excel_script", False)
        )
        self.default_font = str(
            self.word_cfg.get("default_font_name", "Microsoft YaHei") or "Microsoft YaHei"
        )
        self.enable_preview = bool(self.config.get("enable_preview"))

        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="aigen-file")
        try:
            self._node_backend = NodeDocumentRenderBackend()
            self._render_cfg = DocumentRenderBackendConfig(
                preferred_backend="node",
                fallback_enabled=True,
                node_renderer_entry=str(self._node_backend.entry_path),
                ppt_preferred_backend="node",
                ppt_fallback_enabled=True,
            )
            self.office_gen = OfficeGenerator(
                self.outputs_dir,
                executor=self._executor,
                render_backend_config=self._render_cfg,
                default_document_style={"font_name": self.default_font},
            )
            self.pdf_converter = PDFConverter(self.outputs_dir, executor=self._executor)
            self.preview_gen = PreviewGenerator()

            self.doc_store = DocumentSessionStore(
                workspace_dir=self.outputs_dir,
                max_documents=16,
            )
            attach_render_backend_config(self.doc_store, self._render_cfg)
            attach_document_style_defaults(
                self.doc_store,
                {"font_name": self.default_font},
            )
            self.wb_store = WorkbookSessionStore(
                workspace_dir=self.outputs_dir,
                max_workbooks=16,
            )

            self.input_paths: list[Path] = []
            self.image_paths: list[Path] = []
            self.exported_paths: list[Path] = []
            self._readable: dict[tuple, Path] = {}
            self._pdf_pages: dict[tuple, dict[int, str]] = {}

            # Materialize uploaded inputs & images into isolated task workspace.
            used_names: set[str] = set()
            for idx, item in enumerate(files, 1):
                base_name = sanitize_upload_name(item.name, fallback=f"input_{idx}.bin")
                final_name = base_name
                counter = 2
                while final_name in used_names:
                    stem, dot, ext = base_name.rpartition(".")
                    final_name = f"{stem}_{counter}.{ext}" if dot else f"{base_name}_{counter}"
                    counter += 1
                used_names.add(final_name)
                path = self.inputs_dir / final_name
                path.write_bytes(item.data)
                self.input_paths.append(path)

            for idx, raw_img in enumerate(images, 1):
                ext = ".png"
                if raw_img.startswith(b"\xff\xd8\xff"):
                    ext = ".jpg"
                elif raw_img.startswith(b"RIFF") and raw_img[8:12] == b"WEBP":
                    ext = ".webp"
                elif raw_img.startswith((b"GIF87a", b"GIF89a")):
                    ext = ".gif"
                path = self.images_dir / f"image_{idx}{ext}"
                path.write_bytes(raw_img)
                self.image_paths.append(path)
        except BaseException:
            self._executor.shutdown(wait=False)
            raise

    def close(self) -> None:
        self._executor.shutdown(wait=False)

    def _register_output(self, path: Path) -> None:
        resolved = path.resolve()
        if resolved.is_file() and resolved not in {p.resolve() for p in self.exported_paths}:
            self.exported_paths.append(resolved)

    def _find_task_file(self, filename: str) -> Path:
        name = sanitize_upload_name(filename, fallback="")
        if not name:
            raise FileNotFoundError("文件名不能为空。")
        for folder in (self.outputs_dir, self.inputs_dir, self.images_dir):
            candidate = folder / name
            if candidate.is_file():
                return candidate
        raise FileNotFoundError(f"在本次任务文件中找不到「{filename}」。")

    def build_system_prompt(self, target_format: str = "auto", word_theme: str = "") -> str:
        """Build a concise, accurate system prompt for the local-tool model."""
        enabled = [
            "Word (.docx)",
            "Excel (.xlsx)",
            "PPT (.pptx)",
            "PDF (.pdf) 与纯文本/CSV/Markdown/JSON",
        ]
        lines = [
            "你是一个专业的本地办公文件处理与生成助手，必须通过提供的工具完成文件读取、生成与转换。",
            f"当前启用的输出格式：{'、'.join(enabled)}。",
            "工作规范：",
            "1. 如用户上传了参考文件，请先调用 list_task_files / read_file 了解文件内容后再生成或修改。",
            "2. 生成高质量 Word / PPT 推荐使用结构化链路：create_document -> add_blocks / add_slides -> finalize_document -> export_document；简单文档也可直接用 create_office_file。",
            "3. 生成结构化 Excel 推荐使用 create_workbook -> write_rows -> export_workbook"
            + (
                "；需要公式、样式或图表时使用 execute_excel_script。"
                if self.excel_script_enabled
                else "；本次不能写入公式，需要计算的单元格请直接写入结果。"
            ),
            "4. 需要转换格式时使用 convert_to_pdf 或 convert_from_pdf。",
            "5. 完成所有文件导出后，用简洁中文总结生成或处理的结果（包含文件名与主要内容），不要编造未生成的路径。",
        ]
        if target_format and target_format != "auto":
            lines.append(f"本次用户指定的目标格式偏好：{target_format}。")
        if word_theme and word_theme != "default":
            lines.append(f"本次 Word 排版风格偏好：{word_theme}。")
        if self.input_paths:
            names = "、".join(p.name for p in self.input_paths)
            lines.append(f"本次任务已上传输入文件：{names}。")
        if self.image_paths:
            names = "、".join(f"images/{p.name}" for p in self.image_paths)
            lines.append(f"本次任务已上传参考图片：{names}（插图时请直接使用 `images/<文件名>` 相对路径）。")
        return "\n".join(lines)

    def tool_schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI-style function tool declarations for active local tools."""
        tools: list[dict[str, Any]] = [
            {
                "name": "list_task_files",
                "description": "列出本次任务中所有上传的输入文件、参考图片以及已生成的输出文件。",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
            {
                "name": "read_file",
                "description": (
                    "读取本次任务中的 Word、Excel、PPT、PDF（含旧版 .doc/.xls/.ppt）或文本/代码文件内容。"
                    "内容较长时分段返回；返回结果含 next_offset 表示还没有读完，需继续读取。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string", "description": "要读取的文件名"},
                        "max_chars": {
                            "type": "integer",
                            "description": f"本次最多返回字符数，默认 16000，最多 {MAX_READ_CHARS}",
                        },
                        "offset": {
                            "type": "integer",
                            "description": "从第几个字符开始读取，默认 0；继续读取时填上次返回的 next_offset",
                        },
                    },
                    "required": ["filename"],
                },
            },
            {
                "name": "create_office_file",
                "description": (
                    "一步创建简单文件（支持 word/docx、excel/xlsx、ppt/pptx、txt、md、csv、json、html）。"
                    "content 传 JSON 字符串或纯文本：Word 支持 {\"title\", \"paragraphs\", \"table\", \"blocks\"}；"
                    "Excel 支持 {\"sheets\": [{\"name\", \"data\"}]}，纯数字按数值写入，需要保留为文本时在前面加英文单引号；"
                    "PPT 支持 {\"slides\": [{\"title\", \"content\"}]}；文本类直接传正文字符串。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string", "description": "输出文件名（含扩展名，如 report.docx）"},
                        "file_type": {
                            "type": "string",
                            "description": "文件类型：word、excel、ppt、txt、md、csv、json、html",
                        },
                        "content": {
                            "type": "string",
                            "description": "结构化 JSON 字符串或纯文本内容",
                        },
                    },
                    "required": ["filename", "file_type", "content"],
                },
            },
        ]

        tools.extend(
            [
                {
                    "name": "create_document",
                    "description": "创建结构化文档会话（支持 word / ppt），返回 document_id。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "文档标题"},
                            "format": {
                                "type": "string",
                                "enum": ["word", "ppt"],
                                "description": "文档格式：word 或 ppt",
                            },
                            "theme_name": {
                                "type": "string",
                                "enum": sorted(SUPPORTED_THEMES),
                                "description": "可选主题名：business_report、project_review、executive_brief",
                            },
                        },
                        "required": ["title", "format"],
                    },
                },
                {
                    "name": "add_blocks",
                    "description": "向结构化 Word 文档追加块（heading, paragraph, list, table, summary_card, metric_cards, accent_box, hero_banner, page_break 等）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "document_id": {"type": "string"},
                            "blocks": {
                                "type": "array",
                                "items": {"type": "object"},
                                "description": "文档块对象列表，每个块必须包含 type 字段",
                            },
                        },
                        "required": ["document_id", "blocks"],
                    },
                },
                {
                    "name": "add_slides",
                    "description": "向结构化 PPT 文档追加幻灯片（title_slide, content_slide, table_slide, image_slide）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "document_id": {"type": "string"},
                            "slides": {
                                "type": "array",
                                "items": {"type": "object"},
                                "description": "幻灯片块对象列表",
                            },
                        },
                        "required": ["document_id", "slides"],
                    },
                },
                {
                    "name": "finalize_document",
                    "description": "定稿结构化 Word/PPT 文档，准备导出。",
                    "parameters": {
                        "type": "object",
                        "properties": {"document_id": {"type": "string"}},
                        "required": ["document_id"],
                    },
                },
                {
                    "name": "export_document",
                    "description": "将已定稿的结构化 Word/PPT 文档渲染导出为 .docx 或 .pptx 文件。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "document_id": {"type": "string"},
                            "output_filename": {
                                "type": "string",
                                "description": "可选输出文件名（如 report.docx / deck.pptx）",
                            },
                        },
                        "required": ["document_id"],
                    },
                },
                {
                    "name": "create_workbook",
                    "description": "创建结构化 Excel 工作簿会话，返回 workbook_id。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "工作簿标题"},
                            "sheets": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "初始工作表名称列表，如 ['汇总', '明细']",
                            },
                        },
                        "required": ["title"],
                    },
                },
                {
                    "name": "write_rows",
                    "description": (
                        "向结构化 Excel 工作簿指定工作表写入数据行，可分多次调用，默认接在已有内容后面。"
                        "单元格填写文字；纯数字会自动按数值写入，需要保留为文本时在前面加英文单引号，例如 '1001。"
                        "不支持 = 开头的公式"
                        + (
                            "，公式请用 execute_excel_script。"
                            if self.excel_script_enabled
                            else "，请写入计算好的结果。"
                        )
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "workbook_id": {"type": "string"},
                            "sheet_name": {"type": "string", "description": "目标工作表名"},
                            "rows": {
                                "type": "array",
                                "items": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "description": "二维行数据数组",
                            },
                            "start_row": {
                                "type": "integer",
                                "description": "起始行号，从 1 开始。省略时接在该表已有内容之后；填写已有内容的行号会覆盖原内容",
                            },
                        },
                        "required": ["workbook_id", "sheet_name", "rows"],
                    },
                },
                {
                    "name": "export_workbook",
                    "description": "将结构化 Excel 工作簿导出为 .xlsx 文件。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "workbook_id": {"type": "string"},
                            "output_filename": {"type": "string", "description": "输出文件名（如 sales.xlsx）"},
                        },
                        "required": ["workbook_id"],
                    },
                },
            ]
        )

        if self.excel_script_enabled:
            tools.append(
                {
                    "name": "execute_excel_script",
                    "description": (
                        "执行 Python openpyxl/pandas 脚本处理或生成复杂 Excel。"
                        "只处理本次任务的文件，不要读写其他位置、访问网络或启动其他程序。"
                        "脚本可通过环境变量 INPUT_DIR、OUTPUT_DIR 读取输入文件并写入输出 .xlsx 文件。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string", "description": "要执行的 Python 脚本源码"},
                            "output_filename": {
                                "type": "string",
                                "description": "预期生成在 OUTPUT_DIR 中的 .xlsx 文件名",
                            },
                        },
                        "required": ["code"],
                    },
                }
            )

        tools.extend(
            [
                {
                    "name": "convert_to_pdf",
                    "description": "将本次任务中的 Office 文件（.docx/.doc/.xlsx/.xls/.pptx/.ppt）转换为 PDF。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "filename": {"type": "string", "description": "要转换的源文件名"},
                        },
                        "required": ["filename"],
                    },
                },
                {
                    "name": "convert_from_pdf",
                    "description": "将本次任务中的 PDF 文件转换为 word/excel/ppt/png。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "filename": {"type": "string", "description": "源 PDF 文件名"},
                            "target_format": {
                                "type": "string",
                                "enum": ["word", "excel", "ppt", "png"],
                                "description": "目标格式：word、excel、ppt、png",
                            },
                        },
                        "required": ["filename", "target_format"],
                    },
                },
            ]
        )
        return tools

    async def execute_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Dispatch one local tool call and return a JSON string result."""
        args = arguments if isinstance(arguments, dict) else {}
        try:
            if name == "list_task_files":
                result = {
                    "ok": True,
                    "inputs": [
                        {"name": p.name, "size": p.stat().st_size}
                        for p in self.input_paths
                        if p.is_file()
                    ],
                    "images": [
                        {"name": p.name, "size": p.stat().st_size}
                        for p in self.image_paths
                        if p.is_file()
                    ],
                    "outputs": [
                        {"name": p.name, "size": p.stat().st_size}
                        for p in self.exported_paths
                        if p.is_file()
                    ],
                }
            elif name == "read_file":
                result = await self._tool_read_file(args)
            elif name == "create_office_file":
                result = await self._tool_create_office_file(args)
            elif name == "create_document":
                result = await self._tool_create_document(args)
            elif name in {"add_blocks", "add_slides"}:
                result = await self._tool_add_blocks(args, is_slides=(name == "add_slides"))
            elif name == "finalize_document":
                result = await self._tool_finalize_document(args)
            elif name == "export_document":
                result = await self._tool_export_document(args)
            elif name == "create_workbook":
                result = await self._tool_create_workbook(args)
            elif name == "write_rows":
                result = await self._tool_write_rows(args)
            elif name == "export_workbook":
                result = await self._tool_export_workbook(args)
            elif name == "execute_excel_script":
                result = await self._tool_execute_excel_script(args)
            elif name == "convert_to_pdf":
                result = await self._tool_convert_to_pdf(args)
            elif name == "convert_from_pdf":
                result = await self._tool_convert_from_pdf(args)
            else:
                result = {"ok": False, "error": f"未知工具：{name}"}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Local file tool %s failed: %s", name, exc)
            result = {"ok": False, "error": str(exc) or type(exc).__name__}
        if self.turns_left is not None and self.turns_left <= 3:
            result["turns_left"] = self.turns_left
            result["turns_note"] = "剩余工具调用轮数不多，请尽快生成并导出文件。"
        return json.dumps(result, ensure_ascii=False, default=str)

    async def _tool_read_file(self, args: dict[str, Any]) -> dict[str, Any]:
        filename = str(args.get("filename") or "").strip()
        max_chars = max(500, min(MAX_READ_CHARS, int(args.get("max_chars") or 16000)))
        offset = max(0, int(args.get("offset") or 0))
        path = self._find_task_file(filename)
        source = path
        if path.suffix.lower() in {".doc", ".ppt"}:
            source = await self._readable_copy(path)
        text, next_offset = await asyncio.to_thread(
            lambda: _slice_text(self._file_text(source), offset, max_chars)
        )
        result = {
            "ok": True,
            "filename": path.name,
            "size": path.stat().st_size,
            "content": text,
        }
        if next_offset is not None:
            result["next_offset"] = next_offset
            result["note"] = (
                f"内容未读完；以 offset={next_offset} 再次调用 read_file 可继续读取，"
                f"max_chars 最大 {MAX_READ_CHARS}。"
                + (
                    ""
                    if self.turns_left is None
                    else f"本次任务还可调用工具 {self.turns_left} 轮，请预留至少 3 轮用于生成文件；"
                    "确实读不完时，根据已读内容完成，并向用户说明只读取了一部分。"
                )
            )
        elif not text.strip():
            result["note"] = (
                "已到文件末尾，没有更多内容。"
                if offset
                else "PDF 中没有可提取的文字，可能是扫描件或纯图片，请如实告知用户，不要猜测内容。"
                if source.suffix.lower() == ".pdf"
                else "文件中没有可读取的文字，请如实告知用户，不要猜测内容。"
            )
        return result

    async def _readable_copy(self, path: Path) -> Path:
        """Turn a legacy .doc/.ppt into a text or PDF copy that can be read page by page."""
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns)
        copy = self._readable.get(key)
        if copy is not None and copy.is_file():
            return copy
        folder = self.task_dir / "readable"
        folder.mkdir(exist_ok=True)
        extract = extract_word_text if path.suffix.lower() == ".doc" else extract_ppt_text
        text = await asyncio.to_thread(extract, path)
        if text:
            copy = folder / f"{len(self._readable) + 1}.txt"
            await asyncio.to_thread(copy.write_text, text, "utf-8")
        else:
            converted = await self.pdf_converter.office_to_pdf(path)
            if not converted or not Path(converted).is_file():
                raise RuntimeError(
                    f"无法读取旧版格式 {path.suffix}：服务器需要安装 LibreOffice；"
                    f"也可以请用户另存为 {path.suffix}x 后重新发送。"
                )
            copy = folder / f"{len(self._readable) + 1}.pdf"
            Path(converted).replace(copy)
        self._readable[key] = copy
        return copy

    def _pdf_page_text(self, path: Path) -> Iterator[str]:
        """Yield page texts, keeping extracted pages for the next read_file call."""
        stat = path.stat()
        pages = self._pdf_pages.setdefault(
            (str(path), stat.st_size, stat.st_mtime_ns), {}
        )
        try:
            import pdfplumber
        except ImportError:
            with import_pymupdf().open(str(path)) as document:
                for index, page in enumerate(document):
                    if index not in pages:
                        pages[index] = page.get_text("text").strip()
                    yield pages[index]
            return
        with pdfplumber.open(str(path)) as document:
            for index, page in enumerate(document.pages):
                if index not in pages:
                    pages[index] = (page.extract_text() or "").strip()
                    page.close()
                yield pages[index]

    def _file_text(self, path: Path) -> Iterator[str]:
        """Yield a task file's text piece by piece, so large files stay cheap to page."""
        suffix = path.suffix.lower()
        if suffix in TEXT_SUFFIXES:
            yield _read_text(path)
        elif suffix == ".docx":
            yield from self._docx_text(path)
        elif suffix in {".xlsx", ".xlsm"}:
            import openpyxl

            book = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
            try:
                for sheet in book.worksheets:
                    yield f"=== 工作表: {sheet.title} ===\n"
                    sheet.reset_dimensions()  # Some exporters store a wrong size.
                    for row in sheet.iter_rows(values_only=True):
                        if any(value is not None for value in row):
                            yield " | ".join(
                                "" if value is None else str(value) for value in row
                            ) + "\n"
            finally:
                book.close()
        elif suffix == ".xls":
            import xlrd

            with xlrd.open_workbook(str(path), on_demand=True) as book:
                for name in book.sheet_names():
                    sheet = book.sheet_by_name(name)
                    yield f"=== 工作表: {name} ===\n"
                    for index in range(sheet.nrows):
                        cells = [
                            self._xls_cell(cell, book.datemode)
                            for cell in sheet.row(index)
                        ]
                        if any(cells):
                            yield " | ".join(cells) + "\n"
                    book.unload_sheet(name)
        elif suffix == ".pptx":
            from pptx import Presentation

            def shape_text(shapes: Any) -> Iterator[str]:
                for shape in shapes:
                    if getattr(shape, "has_text_frame", False):
                        if shape.text_frame.text.strip():
                            yield shape.text_frame.text.strip() + "\n"
                    if getattr(shape, "has_table", False):
                        for row in shape.table.rows:
                            yield " | ".join(c.text.strip() for c in row.cells) + "\n"
                    if hasattr(shape, "shapes"):  # Grouped shapes.
                        yield from shape_text(shape.shapes)

            for index, slide in enumerate(Presentation(str(path)).slides, 1):
                yield f"=== 第 {index} 页 ===\n"
                yield from shape_text(slide.shapes)
                if slide.has_notes_slide:
                    notes = slide.notes_slide.notes_text_frame
                    if notes is not None and notes.text.strip():
                        yield f"[备注] {notes.text.strip()}\n"
        elif suffix == ".pdf":
            for index, text in enumerate(self._pdf_page_text(path), 1):
                if text:
                    yield f"--- 第 {index} 页 ---\n{text}\n\n"
        else:
            raise ValueError(
                f"{path.name} 是二进制文件，无法按文字读取"
                f"（{path.stat().st_size} 字节）。"
            )

    @staticmethod
    def _xls_cell(cell: Any, datemode: int) -> str:
        """Show an .xls cell the way Excel does: whole numbers, dates and booleans."""
        import xlrd

        if cell.ctype == xlrd.XL_CELL_DATE:
            try:
                moment = xlrd.xldate_as_datetime(cell.value, datemode)
            except (ValueError, OverflowError, xlrd.XLDateError):
                return str(cell.value)
            return (
                moment.strftime("%H:%M:%S")
                if cell.value < 1
                else str(moment.date())
                if moment.time().isoformat() == "00:00:00"
                else str(moment)
            )
        if cell.ctype == xlrd.XL_CELL_BOOLEAN:
            return str(bool(cell.value))
        if cell.ctype == xlrd.XL_CELL_ERROR:
            return xlrd.error_text_from_code.get(cell.value, "#ERROR")
        if cell.ctype == xlrd.XL_CELL_NUMBER and cell.value == int(cell.value):
            return str(int(cell.value))
        return str(cell.value).strip()

    def _docx_text(self, path: Path) -> Iterator[str]:
        """Yield paragraphs and tables in document order."""
        from docx import Document
        from docx.table import Table
        from docx.text.paragraph import Paragraph

        document = Document(str(path))
        # iter_inner_content() needs python-docx 1.1; older versions may be installed.
        parts = (
            Table(child, document) if child.tag.endswith("}tbl") else Paragraph(child, document)
            for child in document.element.body.iterchildren()
            if child.tag.endswith(("}p", "}tbl"))
        )
        tables = 0
        for part in parts:
            if isinstance(part, Table):
                tables += 1
                yield f"\n[表格 {tables}]\n"
                for row in part.rows:
                    yield " | ".join(
                        cell.text.strip().replace("\n", " ") for cell in row.cells
                    ) + "\n"
            elif part.text.strip():
                yield part.text + "\n"
        if self.word_cfg.get("enable_docx_image_review", False):
            import zipfile

            with zipfile.ZipFile(path) as archive:
                media = [
                    f"{info.filename.rsplit('/', 1)[-1]} ({info.file_size}B)"
                    for info in archive.infolist()
                    if info.filename.startswith("word/media/") and not info.is_dir()
                ]
            if media:
                yield "\n[内嵌图片核查] " + "、".join(media[:20]) + "\n"

    async def _tool_create_office_file(self, args: dict[str, Any]) -> dict[str, Any]:
        filename = str(args.get("filename") or "").strip()
        file_type = str(args.get("file_type") or "").strip().lower().lstrip(".")
        content = args.get("content", "")
        named = Path(filename).suffix.lower()
        # Any text or code file keeps its own extension.
        is_text = bool(re.fullmatch(r"\.[a-z][a-z0-9]{0,9}", named)) and not (
            {named, f".{file_type}"} & _BINARY_SUFFIXES or named in _OFFICE_SUFFIXES
        )
        text_suffix = _TEXT_TYPES.get(file_type, "")
        office_suffix = _OFFICE_TYPES.get(file_type, "")
        if not office_suffix and not text_suffix and file_type != "pdf":
            office_suffix = _OFFICE_TYPES.get(named.lstrip("."), "")
        if not office_suffix and not text_suffix and is_text:
            text_suffix = named
        if file_type == "pdf" or not (office_suffix or text_suffix):
            kind = file_type or named or "未填写"
            return {
                "ok": False,
                "error": (
                    f"不能直接创建 {kind} 文件。PDF 请先创建 Word、Excel 或 PPT 文件，"
                    "再用 convert_to_pdf 转换；其他情况请改用 word、excel、ppt、txt、md、csv、json 或 html。"
                ),
            }

        if office_suffix and isinstance(content, (list, tuple)):
            content = json.dumps(content, ensure_ascii=False)
        if office_suffix == ".docx":
            filename = _with_suffix(filename, ".docx", "document")
            out_path = _safe_child(self.outputs_dir, filename)
            if isinstance(content, dict):
                payload = content
            elif isinstance(content, str):
                try:
                    parsed = json.loads(content)
                    if isinstance(parsed, dict):
                        payload = parsed
                    elif isinstance(parsed, list) and parsed and all(
                        isinstance(item, (dict, str)) for item in parsed
                    ):
                        payload = {"blocks": parsed}
                    elif isinstance(parsed, list) and parsed and all(
                        isinstance(item, list) for item in parsed
                    ):
                        payload = {"table": parsed}
                    else:
                        payload = self.office_gen._parse_word_content(content)
                except json.JSONDecodeError:
                    payload = self.office_gen._parse_word_content(content)
            else:
                payload = {"paragraphs": [str(content)]}
            sent, payload = payload, _word_payload(payload)
            if self._node_backend.is_available():
                try:
                    await self.office_gen._generate_word(out_path, payload)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Node Word render failed, using python-docx fallback: %s", exc)
                    await asyncio.to_thread(self._write_word, out_path, payload)
            else:
                await asyncio.to_thread(self._write_word, out_path, payload)
            self._register_output(out_path)
            return await self._written(out_path, sent)

        if office_suffix == ".xlsx":
            filename = _with_suffix(filename, ".xlsx", "workbook")
            out_path = _safe_child(self.outputs_dir, filename)
            if isinstance(content, str):
                try:
                    parsed = json.loads(content)
                    if isinstance(parsed, dict):
                        payload = parsed
                    elif isinstance(parsed, list):
                        payload = {"sheets": _excel_sheets(parsed)}
                    else:
                        payload = self.office_gen._parse_excel_content(content)
                except json.JSONDecodeError:
                    payload = self.office_gen._parse_excel_content(content)
            elif isinstance(content, dict):
                payload = content
            else:
                payload = {"sheets": _excel_sheets(content if isinstance(content, list) else [[str(content)]])}
            if not payload.get("sheets"):
                payload = {"sheets": [{"name": payload.get("title") or "Sheet1", **payload}]}
            sheets = []
            for sheet in payload["sheets"] if isinstance(payload["sheets"], list) else []:
                if isinstance(sheet, list):
                    sheet = {"data": sheet}
                if not isinstance(sheet, dict):
                    sheet = {"name": str(sheet)}
                rows = sheet.get("data") or sheet.get("rows") or []
                if not isinstance(rows, list):
                    return {
                        "ok": False,
                        "error": f"工作表“{sheet.get('name') or 'Sheet1'}”的 data 必须是二维数组。",
                    }
                headers = sheet.get("headers") or sheet.get("columns")
                sheets.append({**sheet, "data": _typed_rows(table_rows(rows, headers))})
            if not any(sheet["data"] for sheet in sheets):
                return {
                    "ok": False,
                    "error": "没有表格数据。content 需为 {\"sheets\": [{\"name\", \"data\": [[...]]}]} 或表格文本。",
                }
            await self.office_gen._generate_excel(out_path, {**payload, "sheets": sheets})
            self._register_output(out_path)
            return {"ok": True, "filename": out_path.name, "size": out_path.stat().st_size}

        if office_suffix == ".pptx":
            filename = _with_suffix(filename, ".pptx", "presentation")
            out_path = _safe_child(self.outputs_dir, filename)
            if isinstance(content, str):
                try:
                    parsed = json.loads(content)
                    if isinstance(parsed, dict):
                        payload = parsed
                    elif isinstance(parsed, list) and parsed and all(isinstance(x, dict) for x in parsed):
                        payload = {"slides": parsed}
                    elif isinstance(parsed, list) and parsed:
                        payload = {
                            "slides": [
                                item
                                if isinstance(item, dict)
                                else {"title": "", "content": [str(item)]}
                                for item in parsed
                            ]
                        }
                    else:
                        payload = self.office_gen._parse_ppt_content(content)
                except json.JSONDecodeError:
                    payload = self.office_gen._parse_ppt_content(content)
            elif isinstance(content, dict):
                payload = content
            else:
                payload = {"slides": [{"title": "演示文稿", "content": [str(content)]}]}
            slides = payload.get("slides")
            if not isinstance(slides, list) or not slides:
                fields = ("subtitle", "content", "bullets", "points", "body", "rows")
                slides = [payload] if any(payload.get(key) for key in fields) else []
            if not slides:
                return {
                    "ok": False,
                    "error": "没有幻灯片内容。content 需为 {\"slides\": [{\"title\", \"content\": [...]}]} 或纯文本。",
                }
            title = str(payload.get("title") or "").strip()
            if slides[0] is not payload and title:
                titles = {
                    str(slide.get("title") or "").strip()
                    for slide in slides
                    if isinstance(slide, dict)
                }
                if title not in titles:
                    cover = {"type": "title_slide", "title": title, "subtitle": payload.get("subtitle")}
                    slides = [cover, *slides]
            await asyncio.to_thread(
                lambda: write_pptx(
                    out_path, slides, font=self.default_font, base_dir=self.outputs_dir
                )
            )
            self._register_output(out_path)
            return await self._written(out_path, slides)

        # Plain text / markdown / csv / json / html
        # "总结.v2" as md becomes "总结.v2.md": only a known extension replaces the asked one.
        if not is_text or (file_type in _TEXT_TYPES and named not in TEXT_SUFFIXES) or (
            named != text_suffix and text_suffix not in {".txt", ".md", ".html"}
        ):
            filename = _with_suffix(filename, text_suffix, "output")
        out_path = _safe_child(self.outputs_dir, filename or "output.txt")
        if out_path.suffix.lower() == ".csv":
            content = _csv_text(content)
        text_body = (
            json.dumps(content, ensure_ascii=False, indent=2)
            if isinstance(content, (dict, list))
            else str(content)
        )
        # Excel reads a CSV file without a byte order mark in the system code page.
        encoding = "utf-8-sig" if out_path.suffix.lower() == ".csv" else "utf-8"
        await asyncio.to_thread(out_path.write_text, text_body.lstrip("\ufeff"), encoding)
        self._register_output(out_path)
        return {"ok": True, "filename": out_path.name, "size": out_path.stat().st_size}

    async def _written(self, path: Path, payload: Any) -> dict[str, Any]:
        """Report a new Word or PPT file and any text that did not get into it.

        Models invent field names; without this the text under them would be lost
        while the tool reports success.
        """

        def missing() -> list[str]:
            def plain(text: str) -> str:
                return re.sub(r"\s+", "", clean_text(text))

            if path.suffix == ".docx":
                # Unlike read_file, this covers boxes inside columns.
                import html
                import zipfile

                with zipfile.ZipFile(path) as archive:
                    xml = archive.read("word/document.xml").decode("utf-8")
                text = html.unescape("".join(re.findall(r"<w:t(?: [^>]*)?>([^<]*)<", xml)))
            else:
                text = "".join(self._file_text(path))
            written = plain(text)
            pictures = re.findall(r"\[图片未找到：[^\]]*\]", text)

            def lost(line: str) -> bool:
                # A long line may continue on the next slide or table row, so some of
                # its pieces may be cut.
                line = plain(line)
                pieces = [line[index : index + 10] for index in range(0, len(line), 10)]
                return sum(piece in written for piece in pieces) * 2 < len(pieces) + 1

            return pictures + [
                line.strip()[:60]
                for text in _payload_texts(payload)
                for line in text.splitlines()
                if line.strip() and lost(line)
            ]

        result = {"ok": True, "filename": path.name, "size": path.stat().st_size}
        absent = await asyncio.to_thread(missing)
        if absent:
            result["missing_text"] = absent[:10]
            result["note"] = (
                f"有 {len(absent)} 处文字或图片没有写入文件，可能是字段名不受支持或图片路径有误。"
                "请改用工具说明中的字段，以相同文件名重新创建。"
            )
        return result

    def _write_word(self, path: Path, payload: dict[str, Any]) -> None:
        """Write a simple Word file without the Node renderer."""
        metadata = payload.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        if payload.get("blocks"):
            # Accept the same field aliases as add_blocks.
            try:
                payload = {**payload, "blocks": normalize_raw_block_payloads(payload["blocks"])}
            except ValueError as exc:
                logger.debug("Could not normalize Word blocks: %s", exc)
        write_docx(
            path,
            {**payload, "title": payload.get("title") or metadata.get("title")},
            font=self.default_font,
            theme=_normalize_theme_name(
                metadata.get("theme_name") or self.config.get("word_theme") or ""
            ),
            base_dir=self.outputs_dir,
        )

    async def _tool_create_document(self, args: dict[str, Any]) -> dict[str, Any]:
        fmt = str(args.get("format") or "word").strip().lower()
        raw_theme = str(
            args.get("theme_name")
            or args.get("theme")
            or self.config.get("word_theme")
            or ""
        )
        payload: dict[str, Any] = {
            "title": str(args.get("title") or "未命名文档"),
            "format": fmt,
            "theme_name": _normalize_theme_name(raw_theme),
        }
        req = CreateDocumentRequest.model_validate(payload)
        doc = self.doc_store.create_document(req)
        return {
            "ok": True,
            "document_id": doc.document_id,
            "format": doc.format,
            "theme_name": doc.metadata.theme_name,
        }

    async def _tool_add_blocks(
        self, args: dict[str, Any], *, is_slides: bool = False
    ) -> dict[str, Any]:
        doc_id = str(args.get("document_id") or "").strip()
        raw_blocks = args.get("slides" if is_slides else "blocks") or []
        if is_slides and isinstance(raw_blocks, list):
            raw_blocks = normalize_slide_bullets(raw_blocks)
        normalized = normalize_raw_block_payloads(raw_blocks)
        req = AddBlocksRequest.model_validate(
            {"document_id": doc_id, "blocks": normalized}
        )
        doc = self.doc_store.add_blocks(req)
        return {"ok": True, "document_id": doc.document_id, "block_count": len(doc.blocks)}

    async def _tool_finalize_document(self, args: dict[str, Any]) -> dict[str, Any]:
        req = FinalizeDocumentRequest.model_validate(
            {"document_id": str(args.get("document_id") or "").strip()}
        )
        doc = self.doc_store.finalize_document(req)
        return {"ok": True, "document_id": doc.document_id, "status": str(doc.status)}

    def _export_path(self, owner: str, filename: str, *, chosen: bool = False) -> Path:
        """Return where a document or workbook is saved.

        Exporting it again replaces its own file. Another document with the same title
        gets a new name, unless the model chose the name to replace a file.
        """
        if chosen:
            return _safe_child(self.outputs_dir, filename)
        key = (owner, filename.lower())
        if key not in self._export_paths:
            # A path stays reserved even if its first export failed.
            self._export_paths[key] = _unique_output_path(
                self.outputs_dir, filename, set(self._export_paths.values())
            )
        return self._export_paths[key]

    async def _tool_export_document(self, args: dict[str, Any]) -> dict[str, Any]:
        doc_id = str(args.get("document_id") or "").strip()
        out_name = str(args.get("output_filename") or args.get("output_name") or "").strip()
        doc = self.doc_store.require_document(doc_id)
        ext = ".pptx" if doc.format == "ppt" else ".docx"
        chosen = bool(out_name)
        if not chosen:
            out_name = sanitize_upload_name(doc.metadata.title or doc_id, fallback=doc_id)
        if not out_name.lower().endswith(ext):
            out_name += ext
        out_path = self._export_path(doc_id, out_name, chosen=chosen)

        if self._node_backend.is_available():
            try:
                req = ExportDocumentRequest.model_validate(
                    {"document_id": doc_id, "output_name": out_path.name}
                )
                _, exported_path = await export_document_via_pipeline(
                    store=self.doc_store,
                    render_backends=build_document_render_backends(
                        doc.format, self._render_cfg
                    ),
                    request=req,
                    source="aigen_file_local_tools",
                )
                final_path = Path(exported_path)
                self._register_output(final_path)
                return {
                    "ok": True,
                    "filename": final_path.name,
                    "size": final_path.stat().st_size,
                    "backend": "node",
                }
            except Exception as exc:  # noqa: BLE001
                logger.warning("Structured Node export failed, using Python fallback: %s", exc)

        final_path = await asyncio.to_thread(
            lambda: write_document(
                doc, out_path, font=self.default_font, base_dir=self.outputs_dir
            )
        )
        self._register_output(final_path)
        return {
            "ok": True,
            "filename": final_path.name,
            "size": final_path.stat().st_size,
            "backend": "python-fallback",
        }

    async def _tool_create_workbook(self, args: dict[str, Any]) -> dict[str, Any]:
        title = str(args.get("title") or "未命名工作簿")
        payload: dict[str, Any] = {"title": title}
        payload["filename"] = _with_suffix(
            sanitize_upload_name(str(args.get("filename") or title), fallback="workbook"),
            ".xlsx",
            "workbook",
        )
        req = CreateWorkbookRequest.model_validate(payload)
        wb = self.wb_store.create_workbook(req)
        raw_sheets = args.get("sheets")
        if isinstance(raw_sheets, list):
            for sheet_name in raw_sheets:
                cleaned = str(sheet_name or "").strip()
                if cleaned:
                    wb.get_or_create_sheet(cleaned[:31])
        return {
            "ok": True,
            "workbook_id": wb.workbook_id,
            "sheets": [s.name for s in wb.worksheets],
        }

    async def _tool_write_rows(self, args: dict[str, Any]) -> dict[str, Any]:
        sheet = str(args.get("sheet") or args.get("sheet_name") or "Sheet1").strip() or "Sheet1"
        payload: dict[str, Any] = {
            "workbook_id": str(args.get("workbook_id") or "").strip(),
            "sheet": sheet,
            "rows": args.get("rows") or [],
        }
        if args.get("start_row") is not None:
            payload["start_row"] = int(args["start_row"])
        else:
            # Batches without a row number follow each other instead of overwriting.
            existing = self.wb_store.require_workbook(payload["workbook_id"]).get_sheet(sheet)
            payload["start_row"] = len(existing.rows) + 1 if existing else 1
        req = WriteRowsRequest.model_validate(payload)
        wb = self.wb_store.write_rows(req)
        last_row = req.start_row + len(req.rows) - 1
        return {
            "ok": True,
            "workbook_id": wb.workbook_id,
            "sheet_name": req.sheet,
            "written_rows": f"{req.start_row}-{last_row}",
            "next_row": len(wb.get_sheet(req.sheet).rows) + 1,
        }

    async def _tool_export_workbook(self, args: dict[str, Any]) -> dict[str, Any]:
        wb_id = str(args.get("workbook_id") or "").strip()
        out_name = str(args.get("output_filename") or args.get("output_name") or "").strip()
        if out_name and not out_name.lower().endswith(".xlsx"):
            out_name += ".xlsx"
        workbook = self.wb_store.require_workbook(wb_id)
        out_path = self._export_path(
            wb_id,
            sanitize_upload_name(out_name or workbook.metadata.preferred_filename),
            chosen=bool(out_name),
        )
        req = ExportWorkbookRequest.model_validate(
            {"workbook_id": wb_id, "output_name": out_path.name}
        )
        _, exported_path = await asyncio.to_thread(self._export_typed_workbook, req)
        final_path = Path(exported_path)
        self._register_output(final_path)
        return {"ok": True, "filename": final_path.name, "size": final_path.stat().st_size}

    def _export_typed_workbook(self, req: ExportWorkbookRequest) -> tuple[Any, Any]:
        """Export with numeric text stored as numbers.

        A column is judged as a whole, so this waits until all batches are written.
        """
        sheets = self.wb_store.require_workbook(req.workbook_id).worksheets
        originals = [(sheet, sheet.rows) for sheet in sheets]
        try:
            for sheet, rows in originals:
                sheet.rows = _typed_rows(rows)
            return self.wb_store.export_workbook(req)
        except Exception:
            for sheet, rows in originals:
                sheet.rows = rows
            raise

    async def _tool_execute_excel_script(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.excel_script_enabled:
            return {"ok": False, "error": "管理员未开启本地 Excel Python 脚本执行权限。"}
        code = str(args.get("code") or "").strip()
        if not code:
            return {"ok": False, "error": "脚本代码不能为空。"}
        script_path = self.task_dir / "_excel_task.py"
        script_path.write_text(code, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k in _SAFE_SCRIPT_ENV_KEYS}
        env["PYTHONUTF8"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        env["INPUT_DIR"] = str(self.inputs_dir)
        env["OUTPUT_DIR"] = str(self.outputs_dir)
        outputs_resolved = self.outputs_dir.resolve()
        before = {
            p.resolve()
            for p in self.outputs_dir.glob("*")
            if not p.is_symlink() and p.is_file()
        }
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                str(script_path),
                cwd=str(self.task_dir),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=60)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return {"ok": False, "error": "Excel 脚本执行超时（60秒）。"}
            except asyncio.CancelledError:
                proc.kill()
                await proc.wait()
                raise
        finally:
            script_path.unlink(missing_ok=True)

        stdout = stdout_b.decode("utf-8", "replace")[:4000]
        stderr = stderr_b.decode("utf-8", "replace")[:4000]
        if proc.returncode != 0:
            return {"ok": False, "error": f"脚本执行失败（exit {proc.returncode}）：{stderr or stdout}"}

        created: list[str] = []
        for p in sorted(self.outputs_dir.glob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            resolved = p.resolve()
            if resolved != outputs_resolved and outputs_resolved not in resolved.parents:
                continue
            if p.suffix.lower() not in _ALLOWED_SCRIPT_OUTPUT_EXTS:
                continue
            if resolved not in before or p.name == args.get("output_filename"):
                self._register_output(p)
                created.append(p.name)
        return {"ok": True, "stdout": stdout, "created_files": created}

    async def _tool_convert_to_pdf(self, args: dict[str, Any]) -> dict[str, Any]:
        src = self._find_task_file(str(args.get("filename") or ""))
        out_path = await self.pdf_converter.office_to_pdf(src)
        if not out_path or not Path(out_path).is_file():
            return {"ok": False, "error": "Office 转 PDF 失败，请确认服务器已安装 LibreOffice。"}
        out_path = Path(out_path)
        self._register_output(out_path)
        return {"ok": True, "filename": out_path.name, "size": out_path.stat().st_size}

    async def _tool_convert_from_pdf(self, args: dict[str, Any]) -> dict[str, Any]:
        src = self._find_task_file(str(args.get("filename") or ""))
        target = str(args.get("target_format") or "word").strip().lower()
        out_path = await self._convert_pdf_single(src, target)
        if not out_path or not out_path.is_file():
            return {"ok": False, "error": f"PDF 转 {target} 失败，请确认依赖库已安装。"}
        self._register_output(out_path)
        return {"ok": True, "filename": out_path.name, "size": out_path.stat().st_size}

    async def _convert_pdf_single(self, src: Path, target: str) -> Path | None:
        if target == "word":
            res = await self.pdf_converter.pdf_to_word(src)
            return Path(res) if res else None
        if target == "excel":
            res = await self.pdf_converter.pdf_to_excel(src)
            return Path(res) if res else None
        if target == "png":
            out = _unique_output_path(self.outputs_dir, f"{src.stem}_page1.png")
            res = await asyncio.to_thread(self.preview_gen.generate_preview, src, out)
            return Path(res) if res else None
        if target == "ppt":
            return await asyncio.to_thread(self._pdf_to_ppt_sync, src)
        return None

    def _pdf_to_ppt_sync(self, pdf_path: Path) -> Path:
        from pptx import Presentation
        from pptx.util import Inches

        fitz = import_pymupdf()
        prs = Presentation()
        blank = prs.slide_layouts[6]
        doc = fitz.open(str(pdf_path))
        try:
            # Slides take the first page's proportions, so portrait pages stay undistorted.
            first = doc[0].rect
            longest = max(first.width, first.height) or 1
            # PowerPoint accepts no side below one inch.
            prs.slide_width = Inches(max(1, 13.333 * first.width / longest))
            prs.slide_height = Inches(max(1, 13.333 * first.height / longest))
            for idx, page in enumerate(doc[:50]):
                pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
                tmp_png = self.task_dir / f"_pdf_slide_{idx}.png"
                try:
                    pix.save(str(tmp_png))
                    slide = prs.slides.add_slide(blank)
                    scale = min(prs.slide_width / pix.width, prs.slide_height / pix.height)
                    width, height = int(pix.width * scale), int(pix.height * scale)
                    slide.shapes.add_picture(
                        str(tmp_png),
                        (prs.slide_width - width) // 2,
                        (prs.slide_height - height) // 2,
                        width=width,
                        height=height,
                    )
                finally:
                    tmp_png.unlink(missing_ok=True)
        finally:
            doc.close()
        out = _unique_output_path(self.outputs_dir, f"{pdf_path.stem}.pptx")
        prs.save(str(out))
        return out

    async def run_direct_conversion(self, direction: str, target: str) -> tuple[list[Path], str]:
        """Run zero-token local Office<->PDF conversion on all uploaded files."""
        outputs: list[Path] = []
        errors: list[str] = []
        for src in self.input_paths:
            try:
                if direction == "office_to_pdf":
                    out = await self.pdf_converter.office_to_pdf(src)
                    out_path = Path(out) if out else None
                else:
                    out_path = await self._convert_pdf_single(src, target)
                if out_path and out_path.is_file():
                    self._register_output(out_path)
                    outputs.append(out_path)
                else:
                    errors.append(f"{src.name} 转换失败")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{src.name}：{exc}")
        if not outputs:
            raise RuntimeError("；".join(errors) or "本地格式转换失败，请检查转换依赖。")
        summary = f"已完成本地转换（{len(outputs)} 个文件）：" + "、".join(p.name for p in outputs)
        if errors:
            summary += "\n部分失败：" + "；".join(errors)
        return outputs, summary

    async def generate_previews(self, output_paths: list[Path]) -> list[Path]:
        """Generate first-page PNG previews for exported PDF/Office files when enabled."""
        if not self.enable_preview:
            return []
        previews: list[Path] = []
        for path in output_paths[:3]:
            suffix = path.suffix.lower()
            ext_tag = suffix.lstrip(".") or "file"
            out_png = _unique_output_path(path.parent, f"{path.stem}_{ext_tag}_preview.png")
            preview = await asyncio.to_thread(self.preview_gen.generate_preview, path, out_png)
            if preview and preview.is_file():
                previews.append(preview)
                continue
            # Cross-platform fallback (Linux VPS): convert Office -> temp PDF -> PNG.
            if suffix in {".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls"}:
                try:
                    tmp_pdf = await self.pdf_converter.office_to_pdf(path)
                    if tmp_pdf and Path(tmp_pdf).is_file():
                        try:
                            preview = await asyncio.to_thread(
                                self.preview_gen.generate_preview,
                                Path(tmp_pdf),
                                out_png,
                            )
                            if preview and preview.is_file():
                                previews.append(preview)
                        finally:
                            Path(tmp_pdf).unlink(missing_ok=True)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Cross-platform preview fallback skipped: %s", exc)
        return previews
