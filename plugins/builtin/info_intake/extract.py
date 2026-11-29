"""从网页里取出正文（标准库 `html.parser`，不起浏览器、不加依赖）

做法很朴素：丢掉脚本、样式、导航、页脚、侧栏、表单控件这些不是正文的块，按块级标签分行，
同一行表格的单元格之间用 ` | ` 隔开；页面有 `<article>` / `<main>` 且里面的字够多时只取它。
`<form>` 本身不整块丢：ASP.NET WebForms 等老站把整个 body 包在一个 form 里。
标签写坏（导航没闭合吞掉了后面全部）、或严格模式取到的字远少于宽松模式时，退回只丢脚本与样式重取一遍。
标题只收第一个不在噪声块里的 `<title>`（内联 SVG 图标里的 `<title>` 不算）。

这里只管「取文字」，清洗（剥控制字符、限长）由调用方用 `untrusted_content` 做。
"""

import codecs
import re
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple

# 正文之外的块：整块丢掉。只能放有结束标签的元素：`<embed>` 这类空元素没有 `</embed>`，放进来会把后面全吞掉；
# `<head>` 也不放（不少页面漏写 `</head>`），它里面的 title / meta / script / style 各有处理。
# `<form>` 不放：整页包在 form 里的老站会被整页丢掉；表单控件（按钮、下拉框、输入框）单独丢，`<input>` 本来没有文字
_NOISE_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "canvas",
        "iframe",
        "object",
        "nav",
        "footer",
        "aside",
        "button",
        "select",
        "textarea",
        "dialog",
    },
)
# 标签写坏时的退路：只丢肯定不是文字的
_MINIMAL_NOISE_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "br",
        "hr",
        "li",
        "ul",
        "ol",
        "dl",
        "dt",
        "dd",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
        "table",
        "section",
        "article",
        "main",
        "header",
        "blockquote",
        "pre",
        "figure",
        "figcaption",
        "address",
        "details",
        "summary",
    },
)
_FOCUS_TAGS = frozenset({"article", "main"})
# `<article>` / `<main>` 里至少要有这么多字才只取它，不然多半是个空壳
_MIN_FOCUS_CHARS = 200
# 整页取出来的字比这还少，就当标签写坏了，退回宽松模式重取
_MIN_TEXT_CHARS = 50
# 严格模式（没用上 article / main 时）取到的字不到宽松模式的这么多分之一，也当正文被某个噪声块吞了
_LOOSE_RATIO = 4
_CELL_TAGS = frozenset({"td", "th"})
_CELL_SEPARATOR = " | "

_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-:.]+)""", re.IGNORECASE)


class _TextCollector(HTMLParser):
    def __init__(self, noise_tags: frozenset):
        super().__init__(convert_charrefs=True)
        self._noise_tags = noise_tags
        self._noise_depth: Dict[str, int] = {}
        self._focus_depth = 0
        self._in_title = False
        self._title_done = False
        self._row_cells = 0  # 当前表格行里已经出过几个单元格
        self.dropped_chars = 0  # 丢在导航、侧栏这类噪声块里的字数（脚本、样式之类本来就不是文字，不算）
        self.title_parts: List[str] = []
        self.description = ""
        self.parts: List[str] = []
        self.focus_parts: List[str] = []

    @property
    def _in_noise(self) -> bool:
        return any(self._noise_depth.values())

    def _emit(self, text: str) -> None:
        self.parts.append(text)
        if self._focus_depth:
            self.focus_parts.append(text)

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, "str | None"]]) -> None:
        if tag == "title":
            # 只收第一个不在噪声块里的标题：`<svg><title>关闭菜单</title></svg>` 是图标的无障碍说明
            self._in_title = not self._in_noise and not self._title_done
            return
        if tag == "meta":
            values = {key.lower(): (value or "") for key, value in attrs}
            if (
                values.get("name", "").lower() == "description"
                or values.get("property", "").lower() == "og:description"
            ):
                self.description = self.description or values.get("content", "")
            return
        if tag in self._noise_tags:
            self._noise_depth[tag] = self._noise_depth.get(tag, 0) + 1
            return
        if tag in _FOCUS_TAGS:
            self._focus_depth += 1
        if self._in_noise:
            return
        if tag == "tr":
            self._row_cells = 0
        elif tag in _CELL_TAGS:
            # 同一行的单元格之间加分隔：不然「2023」「12.5」「3.4」会粘成「202312.53.4」
            if self._row_cells:
                self._emit(_CELL_SEPARATOR)
            self._row_cells += 1
        if tag in _BLOCK_TAGS:
            self._emit("\n- " if tag == "li" else "\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            if self._in_title:
                self._title_done = True
            self._in_title = False
            return
        if tag in self._noise_tags:
            if self._noise_depth.get(tag):
                self._noise_depth[tag] -= 1
            return
        if not self._in_noise and tag in _BLOCK_TAGS:
            self._emit("\n")
        if tag in _FOCUS_TAGS and self._focus_depth:
            self._focus_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._in_noise:
            if not any(self._noise_depth.get(tag) for tag in _MINIMAL_NOISE_TAGS):
                self.dropped_chars += len(data.strip())
            return
        self._emit(data)


def _tidy(parts: List[str]) -> str:
    """压掉行内多余空白、空行与连着重复的行"""
    lines: List[str] = []
    for raw_line in "".join(parts).splitlines():
        line = " ".join(raw_line.split())
        if not line or line == "-":
            continue
        if lines and lines[-1] == line:
            continue
        lines.append(line)
    return "\n".join(lines)


def _collect(html: str, noise_tags: frozenset) -> _TextCollector:
    collector = _TextCollector(noise_tags)
    try:
        collector.feed(html)
        collector.close()
    except AssertionError:
        # 老版本的 html.parser 遇到极端畸形的标记会断言失败：已经收集到的照用
        pass
    return collector


def extract_page_text(html: str, max_chars: Optional[int] = None) -> Tuple[str, str, str]:
    """返回 `(标题, 描述, 正文)`，都是未清洗的原始文字

    `html.parser` 是纯 Python，耗时随输入线性增长：给了 `max_chars` 就先把标记截到这么长，
    严格与宽松两遍都只解析截过的这一份。调用方应在线程里跑它，别占住事件循环。
    """
    if max_chars is not None and len(html) > max_chars:
        html = html[:max_chars]
    collector = _collect(html, _NOISE_TAGS)
    text = _tidy(collector.parts)
    focus = _tidy(collector.focus_parts)
    use_focus = len(focus) >= _MIN_FOCUS_CHARS
    if use_focus:
        text = focus
    # 绝对量：整页太少；相对量：没取到 article / main，且丢掉的文字远多于留下的（正文被某个噪声块整个吞了）。
    # 相对量先按严格模式丢掉的字数估一下，够格了才真去解析第二遍，平常的页面不多花一遍时间
    swallowed = not use_focus and len(text) * _LOOSE_RATIO < len(text) + collector.dropped_chars
    if len(text) < _MIN_TEXT_CHARS or swallowed:
        loose = _tidy(_collect(html, _MINIMAL_NOISE_TAGS).parts)
        if len(loose) > len(text) and (len(text) < _MIN_TEXT_CHARS or len(text) * _LOOSE_RATIO < len(loose)):
            text = loose
    title = " ".join("".join(collector.title_parts).split())
    return title, collector.description.strip(), text


def _known_codec(name: str) -> str:
    """网页声明的编码名对应的文本编码；认不出、或者是 rot13 / hex / base64 这类非文本编码时返回空串"""
    try:
        info = codecs.lookup(name)
    except (LookupError, TypeError, ValueError):
        return ""
    # `_is_text_encoding` 是标准库区分 bytes<->str 编码与其他变换的标记，没有公开的替代
    if not getattr(info, "_is_text_encoding", False):
        return ""
    return info.name


def decode_body(body: bytes, header_charset: str) -> str:
    """按响应头 → `<meta charset>` → UTF-8 的顺序猜编码；UTF-8 坏字太多时再试 GB18030

    声明的编码只要解码出任何异常（`idna` 这类只认 strict 的、`undefined` 这类永远失败的），都回落 UTF-8：
    异常原文不能漏给模型。
    """
    if body.startswith(codecs.BOM_UTF8):
        return body[len(codecs.BOM_UTF8) :].decode("utf-8", errors="replace")
    codec = _known_codec(header_charset) if header_charset else ""
    if not codec:
        match = _META_CHARSET.search(body[:4096])
        if match:
            codec = _known_codec(match.group(1).decode("ascii", errors="ignore"))
    if codec and codec != "utf-8":
        # 国内老站常把 GBK 页面标成 gb2312：GB18030 是它们的超集，统一按它解，少出乱码
        if codec in ("gb2312", "gbk"):
            codec = "gb18030"
        try:
            return body.decode(codec, errors="replace")
        except Exception:  # noqa: BLE001 - 网页声明的编码不可信，任何失败都按 UTF-8 重来
            codec = ""
    text = body.decode("utf-8", errors="replace")
    bad = text.count("�")
    if not codec and bad > max(10, len(text) // 100):
        return body.decode("gb18030", errors="replace")
    return text
