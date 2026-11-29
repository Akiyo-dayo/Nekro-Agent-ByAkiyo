"""临时抽屉与固定顶栏的层级：右侧抽屉的标题行和关闭按钮不能被顶栏压住

MainLayout 的顶栏是 fixed 定位、层级 drawer + 1；MUI 临时抽屉默认是 drawer 层级、从视口顶端画起。
两者一比，抽屉顶上 56/64px（标题、关闭 X）落在顶栏下面，点 X 实际点到顶栏；手机宽度下设置抽屉、
人物卡占满整屏，没有遮罩可点，就关不掉了。

修法放在主题里一次处理：临时抽屉统一提到 modal 层级（盖过顶栏），主导航抽屉显式留在 drawer 层级；
各页面不再各自写层级或用硬编码的顶栏高度去让位。前端没有组件测试运行器，这里做结构断言。
"""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "frontend" / "src"
THEME_PROVIDER = SRC / "theme" / "ThemeProvider.tsx"
MAIN_LAYOUT = SRC / "layouts" / "MainLayout.tsx"

# 这几个是本次问题点名的右侧抽屉，必须仍是不写层级、走主题统一规则的临时抽屉
NAMED_DRAWER_FILES = [
    SRC / "components" / "settings" / "DomainSettingsButton.tsx",
    SRC / "components" / "person" / "PersonCardDrawer.tsx",
    SRC / "components" / "affection" / "AffectionGraphView.tsx",
]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def _drawer_opening_tags(text: str) -> list[str]:
    """取出文件里每个 <Drawer ...> 开标签（到单独一行的 `>` 为止）"""
    return re.findall(r"<Drawer\b.*?\n\s*>\s*\n", text, re.DOTALL)


def _block(text: str, start_pattern: str) -> str:
    match = re.search(start_pattern, text)
    assert match, f"找不到 {start_pattern}"
    return text[match.start() : match.start() + 1200]


def test_theme_lifts_temporary_drawers_to_modal_layer() -> None:
    block = _block(_read(THEME_PROVIDER), r"MuiDrawer: \{")
    root = re.search(r"root: \(\{ ownerState, theme \}\) =>(.*?)paper:", block, re.DOTALL)
    assert root, "主题的 MuiDrawer 缺少按变体设置层级的 root 覆盖"
    body = root.group(1)
    assert "ownerState.variant === 'temporary'" in body
    assert "zIndex: theme.zIndex.modal" in body


def test_theme_keeps_default_zindex_scale() -> None:
    # 规则依赖 MUI 默认层级 drawer(1200) < 顶栏 drawer + 1 < modal(1300)，主题不能改这套刻度
    text = _read(THEME_PROVIDER)
    create = text[text.index("createTheme({") :]
    assert not re.search(r"^\s{4}zIndex:", create, re.MULTILINE)


def test_app_bar_sits_between_nav_drawer_and_modal_layer() -> None:
    text = _read(MAIN_LAYOUT)
    app_bar = _block(text, r"<AppBar\b")
    assert "zIndex: theme.zIndex.drawer + 1," in app_bar


def test_main_nav_drawer_stays_below_app_bar() -> None:
    tags = _drawer_opening_tags(_read(MAIN_LAYOUT))
    assert len(tags) == 1
    assert "zIndex: theme => theme.zIndex.drawer," in tags[0]


def test_named_right_drawers_use_theme_layering() -> None:
    for path in NAMED_DRAWER_FILES:
        tags = _drawer_opening_tags(_read(path))
        assert tags, f"{path.name} 里找不到 Drawer"
        for tag in tags:
            assert 'anchor="right"' in tag
            assert "variant=" not in tag, f"{path.name} 的抽屉应保持默认的临时变体"
            assert "zIndex" not in tag, f"{path.name} 不应自己写层级，交给主题统一处理"


def test_no_page_drawer_overrides_layer_or_reserves_app_bar_height() -> None:
    offenders: list[str] = []
    for path in SRC.rglob("*.tsx"):
        if path == MAIN_LAYOUT:
            continue
        for tag in _drawer_opening_tags(_read(path)):
            if "zIndex" in tag:
                offenders.append(f"{path.name}: 自己写了层级")
            # 抽屉已经盖过顶栏，再用顶栏高度让位只会留下一条空白
            if re.search(r"\b(mt|pt|top|marginTop|paddingTop): \{ xs: '56px'|\bpt: 8\b", tag):
                offenders.append(f"{path.name}: 硬编码了顶栏高度")
    assert not offenders, offenders
