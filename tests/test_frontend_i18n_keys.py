"""前端代码里写死的 i18n 键，在中英文两份语言包里都要存在

本项目的 i18next 没配 fallbackNS / parseMissingKeyHandler，缺键时界面直接显示原样键名
（比如提示词预览里的来源标签显示成 `lab.preview.sourcePreset`，全局知识库保存元数据后提示
`kbLibrary.notifications.updateSuccess`，失败原因 {{message}} 也跟着丢掉）。tsc / eslint 查不出
这类问题，这里静态扫描 `t('...')` 字面量，与语言包逐个比对。

只扫已经核对干净的页面；新加页面可以照样往 SCANS 里加。
"""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "frontend" / "src"
LOCALES = SRC / "locales"
LANGS = ("zh-CN", "en-US")

# `t('a.b.c')` / `t("a.b.c", {...})`；`tCommon(...)` 之类别名不匹配（\b 后紧跟 t）
_T_CALL = re.compile(r"\bt\(\s*(['\"])([^'\"$`{}]+)\1")

# (扫描的文件或目录, 这些文件里 t 绑定的命名空间)
SCANS = [
    ("pages/prompt-lab", "tavern"),
    ("pages/workspace/kb-library.tsx", "workspace"),
]


def _load(locale: str, namespace: str) -> dict:
    return json.loads((LOCALES / locale / f"{namespace}.json").read_text(encoding="utf-8-sig"))


def _lookup(data: dict, key: str) -> object:
    node: object = data
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _exists(data: dict, key: str) -> bool:
    if isinstance(_lookup(data, key), str):
        return True
    # 带 count 的复数键：i18next 会去找 key_one / key_other
    return any(isinstance(_lookup(data, f"{key}_{suffix}"), str) for suffix in ("one", "other"))


def _source_files(rel: str) -> list[Path]:
    path = SRC / rel
    if path.is_file():
        return [path]
    return sorted(p for p in path.rglob("*") if p.suffix in {".ts", ".tsx"})


def _referenced_keys(rel: str, namespace: str) -> list[tuple[str, str, str]]:
    """返回 (命名空间, 键, 位置)"""
    found: list[tuple[str, str, str]] = []
    for file in _source_files(rel):
        text = file.read_text(encoding="utf-8-sig")
        for match in _T_CALL.finditer(text):
            raw = match.group(2)
            ns, key = raw.split(":", 1) if ":" in raw else (namespace, raw)
            line = text.count("\n", 0, match.start()) + 1
            found.append((ns, key, f"{file.relative_to(ROOT).as_posix()}:{line}"))
    return found


@pytest.mark.parametrize("locale", LANGS)
@pytest.mark.parametrize(("rel", "namespace"), SCANS)
def test_referenced_keys_exist_in_locale(locale: str, rel: str, namespace: str) -> None:
    refs = _referenced_keys(rel, namespace)
    assert refs, f"{rel} 里没扫到任何 t('...')，扫描规则可能已经失效"
    cache: dict[str, dict] = {}
    missing = []
    for ns, key, where in refs:
        if ns not in cache:
            cache[ns] = _load(locale, ns)
        if not _exists(cache[ns], key):
            missing.append(f"{ns}:{key}（{where}）")
    assert not missing, f"{locale} 语言包缺键：" + "；".join(missing)


@pytest.mark.parametrize("locale", LANGS)
def test_preview_preset_source_label_is_translated(locale: str) -> None:
    """角色扮演预设排在聊天记录后的段落，预览里来源标签要有文案"""
    preview = (SRC / "pages/prompt-lab/PreviewTab.tsx").read_text(encoding="utf-8-sig")
    assert "t('lab.preview.sourcePreset')" in preview
    value = _lookup(_load(locale, "tavern"), "lab.preview.sourcePreset")
    assert isinstance(value, str) and value.strip()


@pytest.mark.parametrize("locale", LANGS)
def test_kb_library_update_notifications_keep_error_message(locale: str) -> None:
    """编辑全局知识文件元数据：成功 / 失败提示都要有文案，失败提示要把后端原因带出来"""
    page = (SRC / "pages/workspace/kb-library.tsx").read_text(encoding="utf-8-sig")
    assert "t('kbLibrary.notifications.updateSuccess')" in page
    assert "t('kbLibrary.notifications.updateFailed', {" in page
    data = _load(locale, "workspace")
    success = _lookup(data, "kbLibrary.notifications.updateSuccess")
    failed = _lookup(data, "kbLibrary.notifications.updateFailed")
    assert isinstance(success, str) and success.strip()
    assert isinstance(failed, str) and "{{message}}" in failed
