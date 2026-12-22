"""平台兼容性检测

将 _IS_WINDOWS、_WIN32COM_AVAILABLE、_ANTIWORD_AVAILABLE 等跨模块共享的
平台检测逻辑集中于此，避免 utils.py 和 pdf_converter.py 各自重复定义。
"""

import platform
import shutil


def import_pymupdf():
    """Return PyMuPDF under its current module name, or the deprecated ``fitz``.

    Raises:
        ImportError: If PyMuPDF is not installed.
    """
    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf
    return pymupdf


class LiteralText(str):
    """Cell text that starts with "=" but must not become an Excel formula."""


class WrittenDecimal(float):
    """A number written with trailing zeros, such as 12.50, that Excel should show."""

    def __new__(cls, text: str):
        number = super().__new__(cls, text)
        number.number_format = "0." + "0" * len(text.partition(".")[2])
        return number


def write_cell_value(cell, value) -> None:
    """Set an openpyxl cell value, keeping literal text and trailing zeros."""
    cell.value = value
    if isinstance(value, WrittenDecimal):
        cell.number_format = value.number_format
    if isinstance(value, LiteralText):
        cell.data_type = "s"
        cell.quotePrefix = True


_IS_WINDOWS: bool = platform.system() == "Windows"
_ANTIWORD_AVAILABLE: bool = shutil.which("antiword") is not None

_WIN32COM_AVAILABLE: bool = False

if _IS_WINDOWS:
    try:
        import pythoncom  # noqa: F401
        import win32com.client  # noqa: F401

        _WIN32COM_AVAILABLE = True
    except ImportError:
        pass
