"""网页正文的整理：合并空白、截断到上限

纯逻辑，不依赖浏览器。
"""

import re

_WHITESPACE = re.compile(r"\s+")


def normalize_text(raw: str, limit: int = 8000) -> tuple[str, bool]:
    """把 innerText 压成适合放进模型的文本

    每行去掉首尾空白、行内连续空白合成一个空格、连续空行合成一行；
    超过 limit 个字符就截断。

    Args:
        raw: 页面取到的原始文本
        limit: 字符上限

    Returns:
        `(整理后的文本, 是否被截断)`
    """
    lines: list[str] = []
    for raw_line in (raw or "").splitlines():
        line = _WHITESPACE.sub(" ", raw_line).strip()
        if not line and (not lines or not lines[-1]):
            # 开头的空行与连续空行只留一行；末尾的空行不保留
            continue
        lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    text = "\n".join(lines)
    if len(text) > limit:
        return text[:limit], True
    return text, False
