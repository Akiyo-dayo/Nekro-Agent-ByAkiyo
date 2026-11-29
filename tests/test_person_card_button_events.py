"""人物卡入口：抽屉和实例菜单里的点击不能冒泡到入口所在的整行 / 组头

React 合成事件沿组件树冒泡、会穿过 Portal（MUI Drawer / Menu 都走 Portal）。PersonCardButton
把菜单和抽屉渲染成自己的子节点，而入口放在状态页人物表的可点击行里（点行打开档案详情）、
记忆页按人分组的 AccordionSummary 里（点组头展开 / 收起）。抽屉里点遮罩、复制账号、选实例时
如果不拦，就会顺手触发外层的整行 / 组头点击。

前端没有组件测试运行器，这里做结构断言：菜单和抽屉必须包在一层无条件拦截 click / mousedown
冒泡的容器里。
"""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "frontend" / "src"
BUTTON = SRC / "components" / "person" / "PersonCardButton.tsx"


def _read() -> str:
    return BUTTON.read_text(encoding="utf-8-sig")


def _wrapper_body(text: str) -> str:
    """取出带 onClick / onMouseDown 拦截的那层容器的内容"""
    match = re.search(
        r"<span\b[^>]*onClick=\{stopBubble\}[^>]*onMouseDown=\{stopBubble\}[^>]*>(.*?)</span>",
        text,
        re.DOTALL,
    )
    assert match, "菜单和抽屉外面缺少拦截 click / mousedown 冒泡的容器"
    return match.group(1)


def test_menu_and_drawer_are_inside_bubble_guard() -> None:
    body = _wrapper_body(_read())
    assert "<Menu" in body
    assert "<PersonCardDrawer" in body


def test_bubble_guard_is_unconditional() -> None:
    text = _read()
    match = re.search(r"const stopBubble = \([^)]*\) => \{(.*?)\n  \}", text, re.DOTALL)
    assert match, "找不到 stopBubble"
    body = match.group(1)
    assert "event.stopPropagation()" in body
    # 不能只在 stopPropagation=true 的入口才拦：抽屉里的点击对任何宿主都不该生效
    assert "if (stopPropagation)" not in body


def test_drawer_and_menu_render_only_once() -> None:
    text = _read()
    assert text.count("<PersonCardDrawer") == 1
    assert text.count("<Menu\n") + text.count("<Menu ") == 1
