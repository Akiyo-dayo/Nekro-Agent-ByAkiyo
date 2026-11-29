"""把文档字节变成给模型看的文字（纯函数，调用方放进线程里跑）

只依赖 NA 本身已有的库：pypdf、python-docx、openpyxl、python-pptx。不落盘，全在内存里读。

分段口径（`start` 的含义）：

- PDF、PPT：页码，从 1 开始；一次读若干整页，直到快超过字数上限为止。
- Excel：第几个工作表，从 1 开始；一次读若干整张表。单张表太大时只显示前面的行。
- 其余（Word、CSV/TSV、纯文本）：先整篇转成文字，`start` 是从第几个字读起（从 1 开始）。

报错一律抛 :class:`DocumentError`，文案是宿主写的固定文字（只带宿主算出的数字），可以原样交给模型。
"""

import codecs
import csv
import datetime
import io
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Callable, Iterable, List, Optional, Tuple

# 单元格里的长文本截到这么多字：一格塞了整段说明时，别让它把整张表的额度吃光
MAX_CELL_CHARS = 200
# docx / xlsx / pptx 都是 zip：解压后的总大小超过这个数就不读。几十 KB 的压缩包能展开成几个 GB，
# python-docx 会把整份 XML 读进内存，NA 进程扛不住
MAX_UNZIPPED_BYTES = 512 * 1024 * 1024
# 按字数分段时，段尾往回找换行的范围（占本段长度的比例）：尽量别把一行从中间切开
_SOFT_CUT_RATIO = 0.2

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# 老格式：都是 OLE 复合文档，手头的库读不了
OLD_FORMATS = {
    ".doc": ".docx",
    ".xls": ".xlsx",
    ".ppt": ".pptx",
    ".wps": ".docx",
    ".et": ".xlsx",
    ".dps": ".pptx",
}

TEXT_EXTENSIONS = frozenset(
    {
        ".txt", ".text", ".md", ".markdown", ".rst", ".log", ".json", ".jsonl", ".ndjson",
        ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties", ".env",
        ".xml", ".html", ".htm", ".svg", ".srt", ".ass", ".vtt", ".lrc", ".tex",
        ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".css", ".scss", ".less",
        ".java", ".kt", ".kts", ".scala", ".groovy", ".gradle", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
        ".cs", ".go", ".rs", ".rb", ".php", ".pl", ".lua", ".r", ".m", ".swift", ".dart", ".sql",
        ".sh", ".bash", ".zsh", ".bat", ".cmd", ".ps1", ".dockerfile", ".makefile", ".gitignore",
    }
)  # fmt: skip

KIND_LABELS = {
    "pdf": "PDF",
    "docx": "Word 文档",
    "xlsx": "Excel 表格",
    "pptx": "PPT",
    "csv": "CSV 表格",
    "tsv": "TSV 表格",
    "text": "文本文件",
}


class DocumentError(ValueError):
    """读不了这个文件；文案是宿主写的固定文字，可以原样交给模型"""


@dataclass
class Extracted:
    """一段读取结果

    Attributes:
        kind: pdf / docx / xlsx / pptx / csv / tsv / text
        unit: page / slide / sheet / char，决定 `start` 怎么数
        total: 总页数 / 总工作表数 / 总字数
        start: 这一段从哪里开始（与 `unit` 同一口径）
        end: 这一段读到哪里为止（含）
        next_start: 下一段的 `start`；读到结尾了是 0
        text: 提取出的文字（未清洗，调用方再过不可信清洗）
        notes: 宿主写的固定提示（扫描件、某页被截断……），只含宿主算出的数字
    """

    kind: str
    unit: str
    total: int
    start: int
    end: int
    next_start: int
    text: str
    notes: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 认格式
# ---------------------------------------------------------------------------


def detect_kind(file_name: str, data: bytes) -> str:
    """先看后缀，后缀不认识（或没有）再看文件头

    QQ 群文件多半带原名；按内容哈希落盘的文件后缀是从 MIME 推出来的（docx 会变成一长串
    `.vnd.openxmlformats-...`），所以后缀认不出时要看内容。

    Raises:
        DocumentError: 老格式，或认不出是什么文件
    """
    suffix = PurePosixPath(file_name.lower()).suffix
    if suffix in OLD_FORMATS:
        raise DocumentError(old_format_message(suffix))
    if suffix == ".pdf":
        return "pdf"
    if suffix in (".docx", ".docm"):
        return "docx"
    if suffix in (".xlsx", ".xlsm"):
        return "xlsx"
    if suffix in (".pptx", ".pptm"):
        return "pptx"
    if suffix == ".csv":
        return "csv"
    if suffix == ".tsv":
        return "tsv"
    if suffix in TEXT_EXTENSIONS:
        return "text"
    return sniff_kind(data)


def old_format_message(suffix: str = "") -> str:
    if suffix in OLD_FORMATS:
        return (
            f"这是旧版 Office 格式（{suffix}），读不了。"
            f"请用户用 Office 或 WPS 打开后另存为 {OLD_FORMATS[suffix]} 再发一次"
        )
    return "这是旧版 Office 格式（.doc / .xls / .ppt），读不了。请用户另存为 .docx / .xlsx / .pptx 再发一次"


def sniff_kind(data: bytes) -> str:
    head = data[:1024]
    if b"%PDF-" in head:
        return "pdf"
    if data.startswith(OLE_MAGIC):
        raise DocumentError(old_format_message())
    if data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = set(archive.namelist())
        except (zipfile.BadZipFile, OSError, ValueError):
            raise DocumentError("这个文件像是压缩包，但已经损坏，读不了") from None
        if "word/document.xml" in names:
            return "docx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        if "ppt/presentation.xml" in names:
            return "pptx"
        raise DocumentError("这是一个压缩包，不是文档，读不了；可以让用户解压后把里面的文件单独发出来")
    if _looks_like_text(data):
        return "text"
    raise DocumentError(
        "认不出这是什么文件，读不了。支持 PDF、Word（.docx）、Excel（.xlsx）、PPT（.pptx）、CSV/TSV 和各种纯文本文件"
    )


def _looks_like_text(data: bytes) -> bool:
    if data.startswith((codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return True
    return b"\x00" not in data[:8192]


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def extract_document(file_name: str, data: bytes, start: int, max_chars: int) -> Extracted:
    """认格式、读出 `start` 起的一段

    Raises:
        DocumentError: 格式不支持、文件损坏 / 加密、`start` 超出范围等
    """
    if not data:
        raise DocumentError("这是一个空文件，里面什么都没有")
    kind = detect_kind(file_name, data)
    if kind in ("docx", "xlsx", "pptx"):
        _check_zip(data)
    reader = _READERS[kind]
    try:
        return reader(data, start, max_chars)
    except DocumentError:
        raise
    except Exception:  # noqa: BLE001 - 各家解析库的异常五花八门，统一说成「打不开」
        raise DocumentError(
            f"这个文件打不开（按 {KIND_LABELS[kind]} 解析失败）：可能已损坏、加了密码，或者后缀和实际格式对不上"
        ) from None


def _check_zip(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, OSError, ValueError):
        if data.startswith(OLE_MAGIC):
            # 改了后缀的老格式，或者加了打开密码的新格式（加密后也是 OLE 容器）
            raise DocumentError(
                "这个文件实际上是旧版 Office 格式，或者加了打开密码，读不了：请用户另存为新格式（不加密）再发"
            ) from None
        raise DocumentError("这个文件已损坏，或者后缀和实际格式对不上，读不了") from None
    if sum(info.file_size for info in infos) > MAX_UNZIPPED_BYTES:
        raise DocumentError("这个文件解压后太大了，读不了")


# ---------------------------------------------------------------------------
# 按页 / 按表分段
# ---------------------------------------------------------------------------


def _paged(
    total: int,
    start: int,
    max_chars: int,
    render: Callable[[int], str],
    unit_name: str,
) -> Tuple[List[str], int, List[int]]:
    """从第 `start` 页起逐页渲染，攒到快超过 `max_chars` 为止

    第一页总要给出来（太长就截断，并记进返回的截断页码）；后面的页放不下就停，留给下一段。

    Args:
        render: 页码 -> 这一页的文字块

    Returns:
        (各页文字块, 最后一页的页码, 被截断的页码)
    """
    if start > total:
        raise DocumentError(f"一共只有 {total} {unit_name}，start={start} 超出了范围")
    blocks: List[str] = []
    cut: List[int] = []
    used = 0
    index = start
    while index <= total:
        block = render(index)
        if blocks and used + len(block) > max_chars:
            break
        if len(block) > max_chars:
            block = block[:max_chars]
            cut.append(index)
        blocks.append(block)
        used += len(block) + 2
        index += 1
    return blocks, index - 1, cut


def read_pdf(data: bytes, start: int, max_chars: int) -> Extracted:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            unlocked = reader.decrypt("")
        except Exception:  # noqa: BLE001 - 缺加密算法依赖等情况，一样说成读不了
            unlocked = 0
        if not unlocked:
            raise DocumentError("这份 PDF 设了打开密码，读不了：请用户发一份没加密的")
    total = len(reader.pages)
    if total == 0:
        raise DocumentError("这份 PDF 里一页都没有")
    empty_pages: List[int] = []

    def render(index: int) -> str:
        try:
            text = (reader.pages[index - 1].extract_text() or "").strip()
        except Exception:  # noqa: BLE001 - 单页解析失败只影响这一页
            return f"--- 第 {index} 页 ---\n（这一页解析失败）"
        if not text:
            empty_pages.append(index)
            return f"--- 第 {index} 页 ---\n（这一页没有文字）"
        return f"--- 第 {index} 页 ---\n{text}"

    blocks, end, cut = _paged(total, start, max_chars, render, "页")
    notes = _cut_notes(cut, "页")
    # 放不下被留到下一段的那一页也渲染过，不算进这一段
    empty_in_range = [page for page in empty_pages if start <= page <= end]
    if empty_in_range and len(empty_in_range) == end - start + 1:
        if start == 1 and end == total:
            notes.insert(
                0, "这份 PDF 是图片扫描的，没有文字层，提取不出文字。可以请用户把要看的页面截图发上来，用看图能力读"
            )
        else:
            notes.insert(
                0, "这几页没有文字层（多半是图片扫描的），提取不出文字。可以请用户把要看的页面截图发上来，用看图能力读"
            )
    elif empty_in_range:
        notes.append("有的页没有文字（可能是图片或扫描页），那几页的内容看不到")
    return Extracted("pdf", "page", total, start, end, end + 1 if end < total else 0, "\n\n".join(blocks), notes)


def read_pptx(data: bytes, start: int, max_chars: int) -> Extracted:
    from pptx import Presentation

    slides = list(Presentation(io.BytesIO(data)).slides)
    total = len(slides)
    if total == 0:
        raise DocumentError("这份 PPT 里一页都没有")

    def render(index: int) -> str:
        slide = slides[index - 1]
        lines = [line for shape in slide.shapes for line in _shape_lines(shape)]
        notes_text = ""
        if slide.has_notes_slide:
            notes_text = (
                (slide.notes_slide.notes_text_frame.text or "").strip() if slide.notes_slide.notes_text_frame else ""
            )
        body = "\n".join(lines) or "（这一页没有文字）"
        if notes_text:
            body += f"\n[备注] {notes_text}"
        return f"--- 第 {index} 页 ---\n{body}"

    blocks, end, cut = _paged(total, start, max_chars, render, "页")
    return Extracted(
        "pptx", "slide", total, start, end, end + 1 if end < total else 0, "\n\n".join(blocks), _cut_notes(cut, "页")
    )


def _shape_lines(shape: Any) -> Iterable[str]:
    """一个形状里的文字：文本框、表格，组合形状往里递归"""
    sub_shapes = getattr(shape, "shapes", None)
    if sub_shapes is not None:  # 组合形状
        for sub in sub_shapes:
            yield from _shape_lines(sub)
        return
    if getattr(shape, "has_table", False):
        for row in shape.table.rows:
            yield _table_row([cell.text for cell in row.cells])
        return
    if getattr(shape, "has_text_frame", False):
        text = (shape.text_frame.text or "").strip()
        if text:
            yield text


def read_xlsx(data: bytes, start: int, max_chars: int) -> Extracted:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheets = list(workbook.worksheets)
        total = len(sheets)
        if total == 0:
            raise DocumentError("这个表格里一个工作表都没有")
        if start > total:
            raise DocumentError(f"一共只有 {total} 个工作表，start={start} 超出了范围")
        blocks: List[str] = []
        notes: List[str] = []
        used = 0
        index = start
        while index <= total:
            budget = max_chars - used
            if blocks and budget <= 0:
                break
            block, truncated = _render_sheet(index, sheets[index - 1], budget)
            if truncated and blocks:
                # 后面这张放不下：整张留给下一段，下一段从它开始、有完整的额度
                break
            blocks.append(block)
            used += len(block) + 2
            index += 1
            if truncated:
                notes.append(
                    f"第 {index - 1} 个工作表太大，只显示了前面一部分行；需要完整数据时可以在沙盒里用 pandas 读这个文件"
                )
                break
    finally:
        workbook.close()
    end = index - 1
    return Extracted("xlsx", "sheet", total, start, end, end + 1 if end < total else 0, "\n\n".join(blocks), notes)


def _render_sheet(index: int, sheet: Any, budget: int) -> Tuple[str, bool]:
    """一张工作表：标题行 + 逐行 `a | b | c`；超过 `budget` 字就停，返回 (文字, 是否截断)"""
    lines = [f"=== 工作表 {index}：{sheet.title} ==="]
    used = len(lines[0])
    rows = 0
    for row in sheet.iter_rows(values_only=True):
        cells = [_cell_text(value) for value in row]
        while cells and not cells[-1]:
            cells.pop()
        if not cells:
            continue
        line = " | ".join(cells)
        if used + len(line) + 1 > budget:
            return "\n".join(lines), True
        lines.append(line)
        used += len(line) + 1
        rows += 1
    if rows == 0:
        lines.append("（这个工作表是空的）")
    return "\n".join(lines), False


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        text = str(int(value))
    elif isinstance(value, datetime.datetime):
        text = value.isoformat(sep=" ").removesuffix(" 00:00:00")
    elif isinstance(value, (datetime.date, datetime.time)):
        text = value.isoformat()
    else:
        text = str(value)
    return _short_cell(text)


def _short_cell(text: str) -> str:
    text = " ".join(text.split())
    if len(text) > MAX_CELL_CHARS:
        text = text[:MAX_CELL_CHARS] + "…"
    return text


def _table_row(cells: Iterable[str]) -> str:
    return "| " + " | ".join(_short_cell(cell or "") for cell in cells) + " |"


def _cut_notes(cut: List[int], unit_name: str) -> List[str]:
    return [
        f"第 {index} {unit_name}的文字超过了这次的字数上限，只显示了前面一部分；可以调大 max_chars 再读这一{unit_name}"
        for index in cut
    ]


# ---------------------------------------------------------------------------
# 按字数分段
# ---------------------------------------------------------------------------


def decode_text(data: bytes) -> str:
    """按 BOM → UTF-8 → GB18030 的顺序试；都不行就按 UTF-8 读、认不出的字符换成 �

    Raises:
        DocumentError: 看起来是二进制文件
    """
    if data.startswith(codecs.BOM_UTF8):
        return data[len(codecs.BOM_UTF8) :].decode("utf-8", errors="replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    if b"\x00" in data[:8192]:
        raise DocumentError("这看起来是二进制文件，不是文本，读不了")
    for encoding in ("utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _paged_chars(kind: str, text: str, start: int, max_chars: int, notes: Optional[List[str]] = None) -> Extracted:
    total = len(text)
    if total == 0:
        return Extracted(kind, "char", 0, 1, 0, 0, "", [*(notes or []), "这个文件里没有文字内容"])
    if start > total:
        raise DocumentError(f"全文一共只有 {total} 个字，start={start} 超出了范围")
    begin = start - 1
    chunk = text[begin : begin + max_chars]
    if begin + len(chunk) < total:
        # 段尾尽量落在换行上
        soft = chunk.rfind("\n", int(len(chunk) * (1 - _SOFT_CUT_RATIO)))
        if soft > 0:
            chunk = chunk[: soft + 1]
    end = begin + len(chunk)
    return Extracted(kind, "char", total, start, end, end + 1 if end < total else 0, chunk, list(notes or []))


def read_text(data: bytes, start: int, max_chars: int) -> Extracted:
    return _paged_chars("text", decode_text(data), start, max_chars)


def _read_delimited(kind: str, delimiter: str) -> Callable[[bytes, int, int], Extracted]:
    def reader(data: bytes, start: int, max_chars: int) -> Extracted:
        text = decode_text(data)
        try:
            rows = [
                " | ".join(_short_cell(cell) for cell in row)
                for row in csv.reader(io.StringIO(text), delimiter=delimiter)
            ]
        except csv.Error:
            # 引号不配对、单个字段太长之类：按原文读，至少能看到内容
            return _paged_chars(kind, text, start, max_chars, ["表格格式不太规整，下面是原文"])
        return _paged_chars(kind, "\n".join(row for row in rows if row.strip(" |")), start, max_chars)

    return reader


def read_docx(data: bytes, start: int, max_chars: int) -> Extracted:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(io.BytesIO(data))
    parts: List[str] = []
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            text = block.text.strip()
            if not text:
                continue
            style = (block.style.name if block.style is not None else "") or ""
            level = style.removeprefix("Heading ").strip() if style.startswith("Heading ") else ""
            parts.append(f"{'#' * int(level)} {text}" if level.isdigit() and 0 < int(level) <= 6 else text)
        elif isinstance(block, Table):
            parts.append("\n".join(_docx_table_rows(block)))
    return _paged_chars("docx", "\n".join(parts), start, max_chars)


def _docx_table_rows(table: Any) -> Iterable[str]:
    for row in table.rows:
        # 横向合并的单元格，python-docx 会把同一个格子重复返回几次：按底层元素去重
        seen: List[Any] = []
        texts: List[str] = []
        for cell in row.cells:
            element = getattr(cell, "_tc", cell)
            if any(element is item for item in seen):
                continue
            seen.append(element)
            texts.append(cell.text)
        yield _table_row(texts)


_READERS = {
    "pdf": read_pdf,
    "docx": read_docx,
    "xlsx": read_xlsx,
    "pptx": read_pptx,
    "csv": _read_delimited("csv", ","),
    "tsv": _read_delimited("tsv", "\t"),
    "text": read_text,
}
