"""WebUI 一批界面问题与频道目录轮询的回归断言

前端没有组件测试运行器，这里沿用仓库里的做法做结构断言，钉住几处修过的根因：

- 频道流每条事件都让目录重取一次（多实例一起聊时约每秒一次）：现在事件只在本地打补丁，
  重取要合并、限频、页面在后台时不发；
- 手机宽度顶栏：身份标识与实例切换器互相挤压、文字叠到图标上；
- 图谱空态在窄屏上被挤出画布；
- 新建实例向导「实例标识」的浮动标签和框里的字叠在一起；
- 剪贴板只在用户点「复制」时写；
- 人物卡入口对「没有实例的会话」（网页测试会话）给出正确原因；
- 记忆页「来源频道」下拉里同名频道分不清。
"""

import json
import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "frontend" / "src"


def _read(*parts: str) -> str:
    return SRC.joinpath(*parts).read_text(encoding="utf-8-sig")


def _block_after(text: str, anchor: str) -> str:
    """从 anchor 开始取函数体：行尾的第一个 `{` 起到配对的右括号

    参数解构与返回类型里也有大括号，但都不在行尾，所以按「行尾的 `{`」找函数体起点。
    """
    start = text.index(anchor)
    open_index = text.index("{\n", start)
    depth = 0
    for index in range(open_index, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise AssertionError(f"找不到 {anchor} 的配对右括号")


class TestChannelDirectoryRefetch:
    def _hook(self) -> str:
        return _read("hooks", "useChannelDirectory.ts")

    def test_stream_events_do_not_invalidate_directly(self) -> None:
        text = self._hook()
        handler = _block_after(text, "chatChannelApi.streamChannels((event) =>")
        # 事件回调里不能再直接 invalidate：每条消息一条事件，直接 invalidate 就是每秒一次重取
        assert "invalidateQueries" not in handler
        assert "scheduleDirectory()" in handler
        assert "scheduleList(" in handler

    def test_known_channel_updates_skip_the_directory_refetch(self) -> None:
        text = self._hook()
        body = _block_after(text, "function needsDirectoryRefetch(")
        assert "'created'" in body
        assert "'deleted'" in body
        # 已知频道的状态更新本地已经补好，不重取；查不到的频道只为它重取一次
        assert "return false" in body
        assert "unknownAlreadyRequested" in body

    def test_refetches_are_rate_limited_and_paused_in_background(self) -> None:
        text = self._hook()
        interval = re.search(r"CHANNEL_LIST_REFETCH_INTERVAL_MS = ([\d_]+)", text)
        delay = re.search(r"DIRECTORY_REFETCH_DELAY_MS = ([\d_]+)", text)
        assert interval and delay
        assert int(interval.group(1).replace("_", "")) >= 30_000
        assert int(delay.group(1).replace("_", "")) >= 1_000
        assert text.count("document.hidden") >= 2
        assert "visibilitychange" in text
        # 卸载时把定时器清掉
        assert "clearTimeout(directoryTimer)" in text
        assert "clearTimeout(listTimer)" in text

    def test_directory_query_is_mounted_once(self) -> None:
        """目录只由一个 Provider 挂一次，各页面经 Context 共享同一个查询键的结果"""
        users = [
            path
            for path in SRC.rglob("*.ts*")
            if "useChannelDirectory()" in path.read_text(encoding="utf-8-sig") and path.name != "useChannelDirectory.ts"
        ]
        assert [path.name for path in users] == ["ChannelDirectoryProvider.tsx"]


class TestMobileTopBar:
    def test_identity_badge_does_not_shrink_and_goes_icon_only_on_phones(self) -> None:
        text = _read("layouts", "MainLayout.tsx")
        badge = _block_after(text, "function TenantIdentityBadge(")
        assert "flexShrink: 0" in badge
        assert "label={isSmall ? undefined : label}" in badge
        # 文字收进提示里，读屏也能读到身份名
        assert "title={isSmall ? `${label} · ${tooltip}` : tooltip}" in badge
        # 平台身份不再用地球图标，免得与旁边「全局视图」的地球图标撞在一起
        assert "PublicIcon" not in badge

    def test_instance_switcher_does_not_shrink_and_has_a_tooltip(self) -> None:
        text = _read("components", "common", "InstanceScopeSwitcher.tsx")
        assert "<SimpleTooltip title={open ? '' : scopeLabel}>" in text
        assert re.search(r"sx=\{\{\s*flexShrink: 0,", text)
        assert "endIcon={compactInstanceChip ? undefined : <ExpandMoreIcon />}" in text

    def test_page_title_keeps_room_on_phones(self) -> None:
        # 375 宽时右侧按钮把标题挤到只剩首字母：手机宽度收起页面图标与文档、GitHub 两个外链
        text = _read("layouts", "MainLayout.tsx")
        start = text.index("<AppBar")
        toolbar = text[start : text.index("</Toolbar>", start)]
        assert (
            "<Box sx={{ display: { xs: 'none', sm: 'flex' }, alignItems: 'center' }}>{getCurrentPage()?.icon}</Box>"
            in toolbar
        )
        docs = toolbar[toolbar.index("https://doc.nekro.ai") :]
        assert "display: { xs: 'none', sm: 'inline-flex' }" in docs[: docs.index("</IconActionButton>")]
        github = toolbar[toolbar.index("https://github.com/KroMiose/nekro-agent") :]
        assert "display: { xs: 'none', sm: 'inline-flex' }" in github[: github.index("</ActionButton>")]
        assert "<ThemeToggleButton size={isSmall ? 'small' : 'medium'}" in toolbar


class TestAtlasEmptyState:
    def test_empty_overlay_covers_the_canvas(self) -> None:
        text = _read("components", "memory", "atlas", "AtlasGraph.tsx")
        overlay = text[text.index(": !layout.nodes.length ? (") : text.index("{empty}")]
        assert "position: 'absolute'" in overlay
        assert "inset: 0" in overlay
        assert "boxSizing: 'border-box'" in overlay

    def test_empty_card_never_grows_past_the_canvas(self) -> None:
        text = _read("components", "memory", "atlas", "AtlasEmptyState.tsx")
        assert "width: 'min(360px, 100%)'" in text
        assert "minWidth: 0" in text


class TestWizardInstanceKeyLabel:
    def test_labels_stay_floated(self) -> None:
        text = _read("pages", "console", "wizard", "steps", "BasicInfoStep.tsx")
        assert "inputLabel: { shrink: true }" in text
        field = text[text.index("label={t('basic.instanceKey')}") :]
        field = field[: field.index("/>")]
        assert "textSlotProps" in field
        assert 'autoComplete="off"' in field


class TestClipboardWritesNeedACopyAction:
    """剪贴板只能在点「复制」的处理函数里写，不能出现在 effect 里"""

    CALL = re.compile(r"\bcopyText\(|navigator\.clipboard\.writeText\(")
    ENCLOSING = re.compile(r"useEffect\(|useLayoutEffect\(|onClick=|const \w*[Cc]opy\w* = |function \w*[Cc]opy\w*\(")

    def test_every_write_sits_in_a_copy_handler(self) -> None:
        offenders: list[str] = []
        for path in SRC.rglob("*.ts*"):
            if path.name == "clipboard.ts":
                continue
            lines = path.read_text(encoding="utf-8-sig").splitlines()
            for number, line in enumerate(lines):
                if not self.CALL.search(line) or line.lstrip().startswith(("import", "//", "*")):
                    continue
                enclosing = ""
                for previous in range(number, max(-1, number - 40), -1):
                    match = self.ENCLOSING.search(lines[previous])
                    if match:
                        enclosing = match.group(0)
                        break
                if not enclosing or enclosing.startswith(("useEffect", "useLayoutEffect")):
                    offenders.append(f"{path.relative_to(SRC)}:{number + 1}")
        assert not offenders, offenders


class TestPersonCardInstancelessHint:
    def test_button_explains_instanceless_sessions(self) -> None:
        text = _read("components", "person", "PersonCardButton.tsx")
        assert "instancelessAdapters?: string[]" in text
        assert "t('noInstanceInstanceless')" in text

    def test_affection_graph_passes_the_flag(self) -> None:
        text = _read("components", "affection", "AffectionGraphView.tsx")
        assert "instancelessAdapters={metaStrings(node.metadata, 'instanceless_adapters')}" in text

    def test_hint_no_longer_only_says_pick_an_instance(self) -> None:
        for locale in ("zh-CN", "en-US"):
            data = json.loads(_read("locales", locale, "person.json"))
            assert data["noInstanceInstanceless"]
            # 原来的提示只说「先在顶栏选实例」，网页测试会话的用户照做也选不到
            assert data["noInstance"] != "这个人只在实例组里出现，先在顶栏选一个实例"
            assert "web" in data["noInstance"].lower() or "网页" in data["noInstance"]


class TestMemoryChannelOptions:
    def test_filter_bar_uses_disambiguated_labels(self) -> None:
        text = _read("components", "memory", "ScopeFilterBar.tsx")
        assert "channelOptionsOf(options)" in text
        assert "label: channel.channel_name || channel.chat_key" not in text

    def test_duplicate_names_get_the_instance_then_the_chat_key(self) -> None:
        text = _read("components", "memory", "scopeLabels.ts")
        body = _block_after(text, "export function channelOptionsOf(")
        assert "parseInstanceKeyFromChatKey(channel.chat_key)" in body
        assert "instanceNames.get(instanceKey) ?? instanceKey" in body
        # 同一实例里仍撞名时退到会话标识
        assert "`${baseLabels[index]} · ${channel.chat_key}`" in body
