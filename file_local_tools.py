"""Local Office/PDF tool execution engine for AIGen file generation."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .file_inputs import CollectedFile, sanitize_upload_name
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


def _unique_output_path(directory: Path, filename: str) -> Path:
    base = sanitize_upload_name(filename, fallback="output.bin")
    candidate = _safe_child(directory, base)
    if not candidate.exists():
        return candidate
    stem, dot, ext = base.rpartition(".")
    counter = 2
    while True:
        alt = f"{stem}_{counter}.{ext}" if dot else f"{base}_{counter}"
        candidate = _safe_child(directory, alt)
        if not candidate.exists():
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


def _write_simple_docx(path: Path, payload: dict[str, Any], default_font: str = "Microsoft YaHei") -> None:
    """Fallback Python docx writer when Node renderer is not built."""
    from docx import Document

    doc = Document()
    title = str(payload.get("title") or "").strip()
    if title:
        doc.add_heading(title, level=0)

    blocks = payload.get("blocks")
    if isinstance(blocks, list) and blocks:
        for block in blocks:
            if not isinstance(block, dict):
                doc.add_paragraph(str(block))
                continue
            btype = str(block.get("type") or "paragraph").lower()
            if btype == "heading":
                level = max(1, min(6, int(block.get("level", 1) or 1)))
                doc.add_heading(str(block.get("text") or ""), level=level)
            elif btype == "list":
                style = "List Number" if block.get("ordered") else "List Bullet"
                for item in block.get("items") or []:
                    text = item.get("text", str(item)) if isinstance(item, dict) else str(item)
                    doc.add_paragraph(text, style=style)
            elif btype == "table":
                headers = block.get("headers") or []
                rows = block.get("rows") or []
                all_rows = ([headers] if headers else []) + list(rows)
                if all_rows:
                    cols = max(len(r) for r in all_rows)
                    tbl = doc.add_table(rows=len(all_rows), cols=cols)
                    for r_idx, row in enumerate(all_rows):
                        for c_idx in range(min(cols, len(row))):
                            cell = row[c_idx]
                            txt = cell.get("text", str(cell)) if isinstance(cell, dict) else str(cell)
                            tbl.cell(r_idx, c_idx).text = txt
            elif btype == "page_break":
                doc.add_page_break()
            else:
                text = str(block.get("text") or block.get("content") or "").strip()
                if text:
                    doc.add_paragraph(text)
    else:
        for para in payload.get("paragraphs") or []:
            text = str(para).strip()
            if text:
                doc.add_paragraph(text)
        table_data = payload.get("table")
        if isinstance(table_data, list) and table_data:
            cols = max(len(r) if isinstance(r, list) else 1 for r in table_data)
            tbl = doc.add_table(rows=len(table_data), cols=cols)
            for r_idx, row in enumerate(table_data):
                row_items = row if isinstance(row, list) else [row]
                for c_idx, val in enumerate(row_items):
                    tbl.cell(r_idx, c_idx).text = "" if val is None else str(val)
        if not title and not payload.get("paragraphs") and not table_data:
            raw_text = str(payload.get("text") or payload.get("content") or "")
            if raw_text:
                for line in raw_text.splitlines():
                    doc.add_paragraph(line)

    doc.save(str(path))


def _render_document_python_fallback(document: Any, output_path: Path, default_font: str) -> Path:
    """Fallback renderer for structured DocumentModel when Node renderer is unavailable."""
    if document.format == "ppt":
        from pptx import Presentation

        prs = Presentation()
        for block in document.blocks:
            bdict = block.model_dump(mode="json")
            btype = bdict.get("type", "")
            layout = prs.slide_layouts[0 if btype == "title_slide" else 1]
            slide = prs.slides.add_slide(layout)
            if slide.shapes.title is not None:
                slide.shapes.title.text = str(bdict.get("title") or "")
            body_lines: list[str] = []
            if bdict.get("subtitle"):
                body_lines.append(str(bdict["subtitle"]))
            for bullet in bdict.get("bullets") or bdict.get("points") or []:
                body_lines.append(str(bullet))
            if bdict.get("body"):
                body_lines.append(str(bdict["body"]))
            if body_lines and len(slide.placeholders) > 1:
                tf = slide.placeholders[1].text_frame
                tf.clear()
                for idx, line in enumerate(body_lines):
                    p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
                    p.text = line
        prs.save(str(output_path))
        return output_path

    # Word fallback
    payload = {
        "title": getattr(document.metadata, "title", ""),
        "blocks": [b.model_dump(mode="json") for b in document.blocks],
    }
    _write_simple_docx(output_path, payload, default_font=default_font)
    return output_path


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
        "pymupdf": importlib.util.find_spec("fitz") is not None,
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

        self.config = dict(config or {})
        self.word_cfg = _sub_cfg(self.config, "word")
        self.excel_cfg = _sub_cfg(self.config, "excel")
        self.ppt_cfg = _sub_cfg(self.config, "ppt")
        self.pdf_cfg = _sub_cfg(self.config, "pdf")

        self.word_enabled = bool(self.word_cfg.get("enable", True))
        self.excel_enabled = bool(self.excel_cfg.get("enable", True))
        self.ppt_enabled = bool(self.ppt_cfg.get("enable", True))
        self.excel_script_enabled = self.excel_enabled and bool(
            self.excel_cfg.get("allow_local_excel_script", False)
        )
        self.default_font = str(
            self.word_cfg.get("default_font_name", "Microsoft YaHei") or "Microsoft YaHei"
        )
        self.enable_preview = bool(
            self.config.get("enable_preview", self.pdf_cfg.get("enable_preview", False))
        )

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
        enabled = []
        if self.word_enabled:
            enabled.append("Word (.docx)")
        if self.excel_enabled:
            enabled.append("Excel (.xlsx)")
        if self.ppt_enabled:
            enabled.append("PPT (.pptx)")
        enabled.append("PDF (.pdf) 与纯文本/CSV/Markdown/JSON")
        lines = [
            "你是一个专业的本地办公文件处理与生成助手，必须通过提供的工具完成文件读取、生成与转换。",
            f"当前启用的输出格式：{'、'.join(enabled)}。",
            "工作规范：",
            "1. 如用户上传了参考文件，请先调用 list_task_files / read_file 了解文件内容后再生成或修改。",
            "2. 生成高质量 Word / PPT 推荐使用结构化链路：create_document -> add_blocks / add_slides -> finalize_document -> export_document；简单文档也可直接用 create_office_file。",
            "3. 生成结构化 Excel 推荐使用 create_workbook -> write_rows -> export_workbook；需要复杂公式/样式/图表且已启用脚本工具时可用 execute_excel_script。",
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
                "description": "读取本次任务中的 Word(.docx)、Excel(.xlsx/.csv)、PPT(.pptx)、PDF(.pdf) 或文本/代码文件内容。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string", "description": "要读取的文件名"},
                        "max_chars": {
                            "type": "integer",
                            "description": "最多返回字符数，默认 16000",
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
                    "Excel 支持 {\"sheets\": [{\"name\", \"data\"}]}；"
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

        if self.word_enabled or self.ppt_enabled:
            allowed_doc_formats = []
            if self.word_enabled:
                allowed_doc_formats.append("word")
            if self.ppt_enabled:
                allowed_doc_formats.append("ppt")
            tools.extend(
                [
                    {
                        "name": "create_document",
                        "description": f"创建结构化文档会话（支持 {' / '.join(allowed_doc_formats)}），返回 document_id。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "文档标题"},
                                "format": {
                                    "type": "string",
                                    "enum": allowed_doc_formats,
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
                ]
            )

        if self.excel_enabled:
            tools.extend(
                [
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
                        "description": "向结构化 Excel 工作簿指定工作表写入纯数据行（文本、数字或布尔值；不支持 = 公式，复杂公式请用 execute_excel_script）。",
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
                                "start_row": {"type": "integer", "description": "起始行号（1-based，可选）"},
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
                        "在隔离的任务目录中执行 Python openpyxl/pandas 脚本处理或生成复杂 Excel。"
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

        # PDF tools are always enabled (format targets follow admin switches).
        pdf_targets = ["png"]
        if self.word_enabled:
            pdf_targets.insert(0, "word")
        if self.excel_enabled:
            pdf_targets.insert(len(pdf_targets) - 1, "excel")
        if self.ppt_enabled:
            pdf_targets.insert(len(pdf_targets) - 1, "ppt")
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
                    "description": f"将本次任务中的 PDF 文件转换为 {'/'.join(pdf_targets)}。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "filename": {"type": "string", "description": "源 PDF 文件名"},
                            "target_format": {
                                "type": "string",
                                "enum": pdf_targets,
                                "description": f"目标格式：{'、'.join(pdf_targets)}",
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
            result = {"ok": False, "error": str(exc)}
        return json.dumps(result, ensure_ascii=False, default=str)

    async def _tool_read_file(self, args: dict[str, Any]) -> dict[str, Any]:
        filename = str(args.get("filename") or "").strip()
        max_chars = max(500, min(MAX_READ_CHARS, int(args.get("max_chars") or 16000)))
        path = self._find_task_file(filename)
        text = await asyncio.to_thread(self._read_file_sync, path, max_chars)
        return {
            "ok": True,
            "filename": path.name,
            "size": path.stat().st_size,
            "content": text,
        }

    def _read_file_sync(self, path: Path, max_chars: int) -> str:
        suffix = path.suffix.lower()
        if suffix in TEXT_SUFFIXES:
            raw = _read_text(path)
            return raw[:max_chars] + ("\n...[已截断]" if len(raw) > max_chars else "")
        if suffix == ".docx":
            from docx import Document

            doc = Document(str(path))
            parts: list[str] = []
            for p in doc.paragraphs:
                if p.text.strip():
                    parts.append(p.text)
            for idx, tbl in enumerate(doc.tables, 1):
                parts.append(f"\n[表格 {idx}]")
                for row in tbl.rows:
                    parts.append(" | ".join(c.text.strip().replace("\n", " ") for c in row.cells))
            if self.word_cfg.get("enable_docx_image_review", False):
                import zipfile

                try:
                    with zipfile.ZipFile(path, "r") as zf:
                        media = [
                            (info.filename.rsplit("/", 1)[-1], info.file_size)
                            for info in zf.infolist()
                            if info.filename.startswith("word/media/") and not info.is_dir()
                        ]
                    if media:
                        parts.append(
                            "\n[内嵌图片核查] "
                            + "、".join(f"{name} ({size}B)" for name, size in media[:20])
                        )
                except Exception:  # noqa: BLE001
                    pass
            text = "\n".join(parts)
            return text[:max_chars] + ("\n...[已截断]" if len(text) > max_chars else "")
        if suffix in {".xlsx", ".xlsm"}:
            import openpyxl

            wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
            try:
                parts = []
                for sheet in wb.sheetnames[:8]:
                    ws = wb[sheet]
                    parts.append(f"=== 工作表: {sheet} ===")
                    row_count = 0
                    for row in ws.iter_rows(values_only=True):
                        if any(v is not None for v in row):
                            parts.append(" | ".join("" if v is None else str(v) for v in row))
                            row_count += 1
                            if row_count >= 120:
                                parts.append("...[该表已截断]")
                                break
                text = "\n".join(parts)
                return text[:max_chars] + ("\n...[已截断]" if len(text) > max_chars else "")
            finally:
                wb.close()
        if suffix == ".pptx":
            from pptx import Presentation

            prs = Presentation(str(path))
            parts = []
            for idx, slide in enumerate(prs.slides, 1):
                parts.append(f"=== 第 {idx} 页 ===")
                for shape in slide.shapes:
                    if getattr(shape, "has_text_frame", False):
                        t = shape.text_frame.text.strip()
                        if t:
                            parts.append(t)
                    if getattr(shape, "has_table", False):
                        for row in shape.table.rows:
                            parts.append(" | ".join(c.text.strip() for c in row.cells))
            text = "\n".join(parts)
            return text[:max_chars] + ("\n...[已截断]" if len(text) > max_chars else "")
        if suffix == ".pdf":
            try:
                import pdfplumber

                parts = []
                with pdfplumber.open(str(path)) as pdf:
                    for idx, page in enumerate(pdf.pages[:40], 1):
                        txt = (page.extract_text() or "").strip()
                        if txt:
                            parts.append(f"--- 第 {idx} 页 ---\n{txt}")
                text = "\n\n".join(parts)
            except ImportError:
                import fitz

                doc = fitz.open(str(path))
                try:
                    parts = [
                        f"--- 第 {idx} 页 ---\n{page.get_text('text').strip()}"
                        for idx, page in enumerate(doc[:40], 1)
                    ]
                finally:
                    doc.close()
                text = "\n\n".join(parts)
            return text[:max_chars] + ("\n...[已截断]" if len(text) > max_chars else "")
        return f"[二进制文件 {path.name}，大小 {path.stat().st_size} 字节，无法按纯文本直接读取]"

    async def _tool_create_office_file(self, args: dict[str, Any]) -> dict[str, Any]:
        filename = str(args.get("filename") or "").strip()
        file_type = str(args.get("file_type") or "").strip().lower()
        content = args.get("content", "")

        if file_type in {"word", "docx"}:
            if not self.word_enabled:
                return {"ok": False, "error": "Word 功能已在配置中关闭。"}
            if not filename.lower().endswith(".docx"):
                filename = f"{filename or 'document'}.docx"
            out_path = _safe_child(self.outputs_dir, filename)
            if isinstance(content, dict):
                payload = content
            elif isinstance(content, str):
                try:
                    parsed = json.loads(content)
                    payload = (
                        parsed
                        if isinstance(parsed, dict)
                        else self.office_gen._parse_word_content(content)
                    )
                except json.JSONDecodeError:
                    payload = self.office_gen._parse_word_content(content)
            else:
                payload = {"paragraphs": [str(content)]}
            if self._node_backend.is_available():
                try:
                    await self.office_gen._generate_word(out_path, payload)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Node Word render failed, using python-docx fallback: %s", exc)
                    await asyncio.to_thread(_write_simple_docx, out_path, payload, self.default_font)
            else:
                await asyncio.to_thread(_write_simple_docx, out_path, payload, self.default_font)
            self._register_output(out_path)
            return {"ok": True, "filename": out_path.name, "size": out_path.stat().st_size}

        if file_type in {"excel", "xlsx"}:
            if not self.excel_enabled:
                return {"ok": False, "error": "Excel 功能已在配置中关闭。"}
            if not filename.lower().endswith(".xlsx"):
                filename = f"{filename or 'workbook'}.xlsx"
            out_path = _safe_child(self.outputs_dir, filename)
            if isinstance(content, str):
                try:
                    parsed = json.loads(content)
                    if isinstance(parsed, dict):
                        payload = parsed
                    elif isinstance(parsed, list):
                        if parsed and all(isinstance(x, dict) and "data" in x for x in parsed):
                            payload = {"sheets": parsed}
                        else:
                            payload = {"sheets": [{"name": "Sheet1", "data": parsed}]}
                    else:
                        payload = self.office_gen._parse_excel_content(content)
                except json.JSONDecodeError:
                    payload = self.office_gen._parse_excel_content(content)
            elif isinstance(content, dict):
                payload = content
            else:
                payload = {"sheets": [{"name": "Sheet1", "data": content if isinstance(content, list) else [[str(content)]]}]}
            await self.office_gen._generate_excel(out_path, payload)
            self._register_output(out_path)
            return {"ok": True, "filename": out_path.name, "size": out_path.stat().st_size}

        if file_type in {"ppt", "pptx"}:
            if not self.ppt_enabled:
                return {"ok": False, "error": "PPT 功能已在配置中关闭。"}
            if not filename.lower().endswith(".pptx"):
                filename = f"{filename or 'presentation'}.pptx"
            out_path = _safe_child(self.outputs_dir, filename)
            if isinstance(content, str):
                try:
                    parsed = json.loads(content)
                    if isinstance(parsed, dict):
                        payload = parsed
                    elif isinstance(parsed, list) and parsed and all(isinstance(x, dict) for x in parsed):
                        payload = {"slides": parsed}
                    else:
                        payload = self.office_gen._parse_ppt_content(content)
                except json.JSONDecodeError:
                    payload = self.office_gen._parse_ppt_content(content)
            elif isinstance(content, dict):
                payload = content
            else:
                payload = {"slides": [{"title": "演示文稿", "content": [str(content)]}]}
            await self.office_gen._generate_powerpoint(out_path, payload)
            self._register_output(out_path)
            return {"ok": True, "filename": out_path.name, "size": out_path.stat().st_size}

        # Plain text / markdown / csv / json / html
        ext_map = {
            "txt": ".txt",
            "text": ".txt",
            "md": ".md",
            "markdown": ".md",
            "csv": ".csv",
            "json": ".json",
            "html": ".html",
        }
        ext = ext_map.get(file_type, "")
        if ext and not filename.lower().endswith(ext):
            filename = f"{filename or 'output'}{ext}"
        out_path = _safe_child(self.outputs_dir, filename or "output.txt")
        text_body = (
            json.dumps(content, ensure_ascii=False, indent=2)
            if isinstance(content, (dict, list))
            else str(content)
        )
        await asyncio.to_thread(out_path.write_text, text_body, "utf-8")
        self._register_output(out_path)
        return {"ok": True, "filename": out_path.name, "size": out_path.stat().st_size}

    async def _tool_create_document(self, args: dict[str, Any]) -> dict[str, Any]:
        fmt = str(args.get("format") or "word").strip().lower()
        if fmt == "word" and not self.word_enabled:
            return {"ok": False, "error": "Word 功能已在配置中关闭。"}
        if fmt == "ppt" and not self.ppt_enabled:
            return {"ok": False, "error": "PPT 功能已在配置中关闭。"}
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

    async def _tool_export_document(self, args: dict[str, Any]) -> dict[str, Any]:
        doc_id = str(args.get("document_id") or "").strip()
        out_name = str(args.get("output_filename") or args.get("output_name") or "").strip()
        doc = self.doc_store.require_document(doc_id)
        ext = ".pptx" if doc.format == "ppt" else ".docx"
        if not out_name:
            out_name = sanitize_upload_name(doc.metadata.title or doc_id, fallback=doc_id)
        if not out_name.lower().endswith(ext):
            out_name += ext
        out_path = _safe_child(self.outputs_dir, out_name)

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
            _render_document_python_fallback, doc, out_path, self.default_font
        )
        self._register_output(final_path)
        return {
            "ok": True,
            "filename": final_path.name,
            "size": final_path.stat().st_size,
            "backend": "python-fallback",
        }

    async def _tool_create_workbook(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.excel_enabled:
            return {"ok": False, "error": "Excel 功能已在配置中关闭。"}
        title = str(args.get("title") or "未命名工作簿")
        payload: dict[str, Any] = {"title": title}
        if args.get("filename"):
            payload["filename"] = sanitize_upload_name(str(args["filename"]), fallback="workbook.xlsx")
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
        if not self.excel_enabled:
            return {"ok": False, "error": "Excel 功能已在配置中关闭。"}
        sheet = str(args.get("sheet") or args.get("sheet_name") or "Sheet1").strip() or "Sheet1"
        payload: dict[str, Any] = {
            "workbook_id": str(args.get("workbook_id") or "").strip(),
            "sheet": sheet,
            "rows": args.get("rows") or [],
        }
        if args.get("start_row") is not None:
            payload["start_row"] = int(args["start_row"])
        req = WriteRowsRequest.model_validate(payload)
        wb = self.wb_store.write_rows(req)
        return {"ok": True, "workbook_id": wb.workbook_id, "sheet_name": req.sheet}

    async def _tool_export_workbook(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.excel_enabled:
            return {"ok": False, "error": "Excel 功能已在配置中关闭。"}
        wb_id = str(args.get("workbook_id") or "").strip()
        out_name = str(args.get("output_filename") or args.get("output_name") or "").strip()
        if out_name and not out_name.lower().endswith(".xlsx"):
            out_name += ".xlsx"
        req = ExportWorkbookRequest.model_validate(
            {
                "workbook_id": wb_id,
                **({"output_name": sanitize_upload_name(out_name)} if out_name else {}),
            }
        )
        _, exported_path = await asyncio.to_thread(self.wb_store.export_workbook, req)
        final_path = Path(exported_path)
        self._register_output(final_path)
        return {"ok": True, "filename": final_path.name, "size": final_path.stat().st_size}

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
        if target == "word" and not self.word_enabled:
            return {"ok": False, "error": "Word 功能已在配置中关闭。"}
        if target == "excel" and not self.excel_enabled:
            return {"ok": False, "error": "Excel 功能已在配置中关闭。"}
        if target == "ppt" and not self.ppt_enabled:
            return {"ok": False, "error": "PPT 功能已在配置中关闭。"}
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
        import fitz
        from pptx import Presentation
        from pptx.util import Inches

        prs = Presentation()
        blank = prs.slide_layouts[6]
        doc = fitz.open(str(pdf_path))
        try:
            # Slides take the first page's proportions, so portrait pages stay undistorted.
            first = doc[0].rect
            longest = max(first.width, first.height) or 1
            prs.slide_width = Inches(13.333 * first.width / longest)
            prs.slide_height = Inches(13.333 * first.height / longest)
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
