"""沙盒模块 `nekro_browser` 的多步交互：编号、操作、拒绝、写请求拦截、确认后提交、跨执行恢复、频率上限

不启动真浏览器：假页面按「是哪一段脚本」（`_interact_js` 里的常量）分派 `evaluate`，元素是一组
描述字典，填写的值记在假页面上。真浏览器由镜像构建期的 `python -m nekro_browser.selfcheck` 覆盖。

「跨执行」的模拟：每次执行都是新进程、新浏览器。用例结束一次执行时关掉会话、清零本进程计数，
下一次执行换一个全新的假浏览器，只有共享目录里的状态文件留下来。
"""

from __future__ import annotations

import importlib
import io
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
SANDBOX_DIR = REPO_ROOT / "sandbox"
PAGE_URL = "https://form.example.com/apply"
TARGET_URL = "https://form.example.com/submit"


@pytest.fixture()
def nb(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """导入沙盒模块；输出目录指到临时共享目录，假装已装上网络隔离"""
    sys.path.insert(0, str(SANDBOX_DIR))
    for name in [key for key in sys.modules if key == "nekro_browser" or key.startswith("nekro_browser.")]:
        del sys.modules[name]
    try:
        module = importlib.import_module("nekro_browser")
        browser_layer = importlib.import_module("nekro_browser._browser")
        monkeypatch.setattr(browser_layer, "OUTPUT_DIR", str(tmp_path / "shared" / "browser"))
        monkeypatch.setenv("NEKRO_SANDBOX_ISOLATED", "1")
        monkeypatch.delenv("NEKRO_BROWSER_SELFCHECK", raising=False)
        yield module
    finally:
        interact = sys.modules.get("nekro_browser._interact")
        if interact is not None:
            interact._shutdown_active()
        for name in [key for key in sys.modules if key == "nekro_browser" or key.startswith("nekro_browser.")]:
            del sys.modules[name]
        sys.path.remove(str(SANDBOX_DIR))


@pytest.fixture()
def interact(nb: Any) -> Any:
    return importlib.import_module("nekro_browser._interact")


@pytest.fixture()
def js(nb: Any) -> Any:
    return importlib.import_module("nekro_browser._interact_js")


@pytest.fixture()
def rules(nb: Any) -> Any:
    return importlib.import_module("nekro_browser._rules")


# ---------------------------------------------------------------------------
# 假 Playwright
# ---------------------------------------------------------------------------


def el(
    selector: str,
    tag: str,
    *,
    type: str = "",  # noqa: A002 - 与页面描述的字段名一致
    label: str = "",
    name: str = "",
    box: Tuple[int, int, int, int] = (10, 10, 120, 30),
    in_form: bool = False,
    form_search_like: bool = False,
    autocomplete: str = "",
    href: str = "",
    download: bool = False,
    frame_src: str = "",
) -> Dict[str, Any]:
    return {
        "tag": tag,
        "type": type,
        "role": "",
        "id": "",
        "name": name,
        "autocomplete": autocomplete,
        "placeholder": "",
        "aria": "",
        "label": label,
        "text": label if tag in ("a", "button") else "",
        "href": href,
        "same_page_anchor": False,
        "download": download,
        "editable": False,
        "in_form": in_form,
        "form_search_like": form_search_like,
        "formmethod": "get" if form_search_like else ("post" if in_form else ""),
        "frame_src": frame_src,
        "box": list(box),
        "selector": selector,
    }


def form_page_elements() -> List[Dict[str, Any]]:
    """一张公开报名表：一个不跳转的「展开」按钮、姓名、城市、同意勾选、提交按钮"""
    return [
        el("#more", "button", type="button", label="展开说明", box=(10, 10, 100, 30)),
        el("#name", "input", type="text", label="姓名", name="name", box=(10, 60, 300, 30), in_form=True),
        el("#city", "select", label="请选择", name="city", box=(10, 110, 200, 30), in_form=True),
        el("#agree", "input", type="checkbox", label="我已阅读须知", name="agree", box=(10, 160, 20, 20), in_form=True),
        el("#go", "button", type="submit", label="提交", box=(10, 210, 100, 40), in_form=True),
    ]


class FakeRoute:
    def __init__(self, method: str, url: str) -> None:
        self.request = type("Req", (), {"method": method, "url": url})()
        self.outcome = ""

    def continue_(self) -> None:
        self.outcome = "continue"

    def abort(self, error_code: str = "") -> None:
        self.outcome = f"abort:{error_code}"


class FakeLocator:
    def __init__(self, page: "FakePage", selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> "FakeLocator":
        return self

    def _check(self) -> None:
        if self.selector not in self.page.elements:
            raise Exception(f"Timeout 8000ms exceeded waiting for {self.selector}")

    def click(self, timeout: float) -> None:
        self._check()
        self.page.calls.append(("click", self.selector, None))
        self.page.focused = self.selector
        effect = self.page.on_click.get(self.selector)
        if effect is not None:
            effect()

    def fill(self, value: str, timeout: float) -> None:
        self._check()
        self.page.calls.append(("fill", self.selector, value))
        self.page.values[self.selector] = value

    def select_option(self, label: Optional[str] = None, value: Optional[str] = None, timeout: float = 0) -> None:
        self._check()
        self.page.calls.append(("select", self.selector, label if label is not None else value))
        self.page.values[self.selector] = label if label is not None else value

    def set_checked(self, checked: bool, timeout: float) -> None:
        self._check()
        self.page.calls.append(("check", self.selector, checked))
        self.page.values[self.selector] = "已勾选" if checked else ""


class FakeMouse:
    def __init__(self, page: "FakePage") -> None:
        self.page = page

    def click(self, x: int, y: int) -> None:
        self.page.calls.append(("mouse", f"{x},{y}", None))
        hit = self.page.element_at(x, y)
        if hit is not None:
            self.page.focused = hit["selector"]


class FakeKeyboard:
    def __init__(self, page: "FakePage") -> None:
        self.page = page

    def press(self, key: str) -> None:
        self.page.calls.append(("press", key, None))

    def type(self, text: str) -> None:  # noqa: A003 - 与 Playwright 同名
        self.page.calls.append(("keys", self.page.focused or "", text))
        if self.page.focused:
            self.page.values[self.page.focused] = text


class FakePage:
    def __init__(self, elements: List[Dict[str, Any]], url: str = PAGE_URL) -> None:
        self.url = url
        self.elements: Dict[str, Dict[str, Any]] = {item["selector"]: item for item in elements}
        self.order = [item["selector"] for item in elements]
        self.values: Dict[str, str] = {}
        self.calls: List[Tuple[str, str, Any]] = []
        self.goto_calls: List[str] = []
        self.handlers: Dict[str, Callable[..., Any]] = {}
        self.on_click: Dict[str, Callable[[], None]] = {}
        self.focused: Optional[str] = None
        self.scroll_y = 0
        self.mouse = FakeMouse(self)
        self.keyboard = FakeKeyboard(self)
        self.context: Optional["FakeContext"] = None
        self.target = TARGET_URL

    # 导航
    def goto(self, url: str, wait_until: str = "load", timeout: float = 0) -> None:
        self.goto_calls.append(url)
        self.url = url

    def go_back(self, wait_until: str = "load", timeout: float = 0) -> None:
        self.calls.append(("back", "", None))

    def wait_for_load_state(self, state: str = "load", timeout: float = 0) -> None:
        return None

    def wait_for_timeout(self, ms: float) -> None:
        return None

    def title(self) -> str:
        return "报名表"

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        self.handlers[event] = handler

    def query_selector(self, selector: str) -> Any:
        return None

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def screenshot(self, **kwargs: Any) -> bytes:
        buffer = io.BytesIO()
        Image.new("RGB", (1280, 800), (250, 250, 250)).save(buffer, format="PNG")
        return buffer.getvalue()

    def element_at(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        for selector in self.order:
            left, top, width, height = self.elements[selector]["box"]
            if left <= x <= left + width and top <= y <= top + height:
                return self.elements[selector]
        return None

    def plan(self, selector: str) -> Optional[Dict[str, Any]]:
        trigger = self.elements.get(selector)
        if trigger is None:
            return None
        fields = []
        has_password = False
        for key in self.order:
            item = self.elements[key]
            if not item["in_form"] or item["tag"] == "button":
                continue
            if item["type"] == "password":
                has_password = True
                continue
            value = self.values.get(key, "")
            if item["type"] == "checkbox" and not value:
                continue
            fields.append(
                {"label": item["label"], "name": item["name"], "type": item["type"] or item["tag"], "value": value},
            )
        return {
            "kind": "form",
            "method": "post",
            "target": self.target,
            "fields": fields,
            "has_password": has_password,
            "has_file": False,
            "has_captcha": False,
            "trigger_label": trigger["label"],
        }

    def evaluate(self, script: str, arg: Any = None) -> Any:
        interact_js = sys.modules["nekro_browser._interact_js"]
        if script == interact_js.COLLECT:
            return [dict(self.elements[key]) for key in self.order][:arg]
        if script == interact_js.DESCRIBE:
            item = self.elements.get(arg)
            return dict(item) if item else None
        if script == interact_js.FOCUSED:
            return dict(self.elements[self.focused]) if self.focused in self.elements else None
        if script == interact_js.AT_POINT:
            hit = self.element_at(int(arg[0]), int(arg[1]))
            return dict(hit) if hit else None
        if script == interact_js.PLAN:
            return self.plan(arg)
        if script == interact_js.READ_TEXT:
            return "报名须知\n请如实填写"
        if script == interact_js.READ_SCROLL_Y:
            return self.scroll_y
        if script in (interact_js.SCROLL_TO, sys.modules["nekro_browser._interact"]._SCROLL_TO_INSTANT):
            self.scroll_y = int(arg)
            return None
        if script == interact_js.SCROLL_BY:
            self.scroll_y = max(0, self.scroll_y + int(arg))
            return None
        if script == interact_js.HAS_PASSWORD:
            return any(item["type"] == "password" for item in self.elements.values())
        return None


class FakeContext:
    def __init__(self, page: FakePage, options: Dict[str, Any]) -> None:
        self.page = page
        self.options = options
        self.route_handler: Optional[Callable[[Any], None]] = None
        self.handlers: Dict[str, Callable[..., Any]] = {}
        page.context = self

    def route(self, pattern: str, handler: Callable[[Any], None]) -> None:
        self.route_handler = handler

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        self.handlers[event] = handler

    def new_page(self) -> FakePage:
        return self.page

    def storage_state(self) -> Dict[str, Any]:
        return {"cookies": [{"name": "sid", "value": "anon-1", "domain": "form.example.com"}], "origins": []}

    def fire(self, method: str, url: str) -> str:
        """模拟页面发出一个请求，返回拦截器的处置"""
        assert self.route_handler is not None
        route = FakeRoute(method, url)
        self.route_handler(route)
        return route.outcome


class FakeBrowser:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.contexts: List[FakeContext] = []
        self.closed = False

    def new_context(self, **options: Any) -> FakeContext:
        context = FakeContext(self.page, options)
        self.contexts.append(context)
        return context

    def close(self) -> None:
        self.closed = True


class FakeManager:
    def __init__(self, browser: FakeBrowser) -> None:
        launcher = type("Chromium", (), {"launch": lambda _self, **_kwargs: browser})()
        self.playwright = type("Playwright", (), {"chromium": launcher})()

    def __enter__(self) -> Any:
        return self.playwright

    def __exit__(self, *args: Any) -> None:
        return None


def new_run(interact: Any, monkeypatch: pytest.MonkeyPatch, page: FakePage) -> FakeBrowser:
    """开始一次新的沙盒执行：关掉上一次的浏览器、清零本进程计数、换一个全新的假浏览器"""
    interact._shutdown_active()
    interact._run.update({"actions": 0, "looks": 0, "last_action": 0.0})
    browser = FakeBrowser(page)
    browser_layer = sys.modules["nekro_browser._browser"]
    monkeypatch.setattr(browser_layer, "_open_playwright", lambda: FakeManager(browser))
    return browser


@pytest.fixture()
def consumed(interact: Any, monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """宿主核销：默认放行并记下摘要；用例可以换成抛错"""
    digests: List[str] = []
    monkeypatch.setattr(interact, "_host_consume", digests.append)
    return digests


def open_form(interact: Any, monkeypatch: pytest.MonkeyPatch, nb: Any) -> Tuple[Any, FakePage, FakeBrowser]:
    page = FakePage(form_page_elements())
    browser = new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    return session, page, browser


# ---------------------------------------------------------------------------
# 纯规则
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("descriptor", "expected"),
    [
        (el("a", "input", type="password"), "password"),
        (el("a", "input", type="text", autocomplete="new-password"), "password"),
        (el("a", "input", type="text", label="短信验证码"), "captcha"),
        (el("a", "input", type="text", name="captcha_code"), "captcha"),
        (el("a", "iframe", frame_src="https://challenges.cloudflare.com/x"), "captcha"),
        (el("a", "input", type="file"), "file"),
        (el("a", "a", label="下载", href="https://x.com/f.zip", download=True), "download"),
        (el("a", "button", type="submit", label="下一步", in_form=True), "submit"),
        (el("a", "button", type="", label="随便", in_form=True), "submit"),
        (el("a", "div", label="提交"), "submit"),
        (el("a", "button", type="button", label="同意并继续"), "submit"),
        (el("a", "button", type="submit", label="搜索", in_form=True, form_search_like=True), "search"),
        (el("a", "a", label="提交作业说明", href="https://x.com/help"), "link"),
        (el("a", "button", type="button", label="展开说明", in_form=True), "button"),
        (el("a", "input", type="text", label="姓名"), "input"),
        (el("a", "select", label="城市"), "select"),
        (el("a", "input", type="checkbox", label="同意"), "check"),
    ],
)
def test_classify(rules: Any, descriptor: Dict[str, Any], expected: str) -> None:
    assert rules.classify(descriptor) == expected


@pytest.mark.parametrize(
    ("url", "site"),
    [
        ("https://www.wjx.cn/vm/abc", "wjx.cn"),
        ("https://a.b.example.com.cn/x", "example.com.cn"),
        ("http://127.0.0.1:8080/x", "127.0.0.1"),
        ("https://example.com", "example.com"),
    ],
)
def test_site_of(rules: Any, url: str, site: str) -> None:
    assert rules.site_of(url) == site


def test_submit_targets_must_be_http_without_userinfo(rules: Any) -> None:
    assert rules.require_submit_target(TARGET_URL) == TARGET_URL
    for bad in (
        "https://www.wjx.cn@evil.example/submit",
        "https://user:pass@form.example.com/submit",
        "javascript:void(0)",
        "https:///submit",
    ):
        with pytest.raises(rules.BrowserError, match="不提交"):
            rules.require_submit_target(bad)


def test_grid_point_maps_cells_to_centres(rules: Any) -> None:
    assert rules.grid_point("A1", (1280, 800)) == (50, 50)
    assert rules.grid_point("c5", (1280, 800)) == (250, 450)
    for bad in ("Z1", "A9", "5C", ""):
        with pytest.raises(rules.BrowserError):
            rules.grid_point(bad, (1280, 800))


def test_plan_digest_changes_with_any_value(rules: Any) -> None:
    plan = {
        "page_url": PAGE_URL,
        "target": TARGET_URL,
        "method": "POST",
        "kind": "form",
        "trigger": {"selector": "#go", "label": "提交"},
        "fields": [{"label": "姓名", "name": "name", "type": "text", "value": "张三"}],
    }
    changed = json.loads(json.dumps(plan))
    changed["fields"][0]["value"] = "李四"
    assert rules.plan_digest(plan) == rules.plan_digest(json.loads(json.dumps(plan)))
    assert rules.plan_digest(plan) != rules.plan_digest(changed)


# ---------------------------------------------------------------------------
# 打开会话、编号
# ---------------------------------------------------------------------------


def test_open_session_requires_isolation(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEKRO_SANDBOX_ISOLATED")
    new_run(interact, monkeypatch, FakePage(form_page_elements()))
    with pytest.raises(nb.BrowserError, match="网络隔离"):
        nb.open_session(PAGE_URL)


@pytest.mark.parametrize(
    "target", ["file:///app/shared/x.html", "/app/shared/x.html", "javascript:alert(1)", "data:text/html,x"]
)
def test_open_session_only_accepts_http(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    new_run(interact, monkeypatch, FakePage(form_page_elements()))
    with pytest.raises(nb.BrowserError, match="http"):
        nb.open_session(target)


def test_context_blocks_downloads_and_installs_the_write_guard(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session, page, browser = open_form(interact, monkeypatch, nb)
    context = browser.contexts[0]
    assert context.options["accept_downloads"] is False
    assert context.options["service_workers"] == "block"
    assert "storage_state" not in context.options
    assert context.route_handler is not None
    assert page.goto_calls == [PAGE_URL]


def test_look_numbers_elements_and_draws_boxes(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)

    view = session.look()

    assert [mark.number for mark in view.marks] == [1, 2, 3, 4, 5]
    assert [mark.kind for mark in view.marks] == ["button", "input", "select", "check", "submit"]
    assert "[2] 输入框 姓名" in view.marks_text()
    assert "[5] 提交按钮（要先确认）" in view.marks_text()
    shot = Path(view.screenshot)
    assert shot.is_file()
    # 编号框画在截图上：输入框左边框是红色，提交按钮是橙色
    with Image.open(shot) as image:
        rgb = image.convert("RGB")
        assert rgb.getpixel((10, 75)) == (220, 30, 30)
        assert rgb.getpixel((10, 230)) == (230, 120, 0)
    # 正文与元素文字不进摘要
    assert "报名须知" not in view.summary()
    assert "姓名" not in view.summary()


def test_grid_look_and_click_cell(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)
    view = session.look(grid=True)
    assert view.grid is True

    session.click_cell("B1")  # (150, 50)：空白处

    assert ("mouse", "150,50", None) in page.calls


def test_grid_click_on_a_password_field_is_refused(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    elements = [el("#pw", "input", type="password", label="密码", box=(100, 0, 200, 100))]
    page = FakePage(elements)
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)

    with pytest.raises(nb.BrowserError, match="密码"):
        session.type_cell("B1", "hunter2")
    assert not [call for call in page.calls if call[0] in ("mouse", "keys")]


# ---------------------------------------------------------------------------
# 操作与拒绝
# ---------------------------------------------------------------------------


def test_click_type_select_check_by_number(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)
    session.look()

    session.click(1)
    session.type(2, "张三")
    session.select(3, "北京")
    session.check(4)

    assert ("click", "#more", None) in page.calls
    assert page.values == {"#name": "张三", "#city": "北京", "#agree": "已勾选"}


def test_type_into_something_that_is_not_an_input_is_refused(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    with pytest.raises(nb.BrowserError, match="select"):
        session.type(3, "北京")
    with pytest.raises(nb.BrowserError, match="不是输入框"):
        session.type(1, "x")


@pytest.mark.parametrize(
    ("element", "reason"),
    [
        (el("#pw", "input", type="password", label="密码"), "密码"),
        (el("#cap", "input", type="text", label="验证码"), "人机验证"),
        (el("#up", "input", type="file", label="附件"), "上传"),
        (el("#dl", "a", label="下载", href="https://x.com/a.zip", download=True), "下载"),
    ],
)
def test_forbidden_elements_are_refused(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, element: Dict[str, Any], reason: str
) -> None:
    page = FakePage([element])
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    session.look()

    with pytest.raises(nb.BrowserError, match=reason):
        session.type(1, "secret")
    with pytest.raises(nb.BrowserError, match=reason):
        session.click(1)
    assert not [call for call in page.calls if call[0] in ("click", "fill")]


def test_a_submit_button_cannot_be_clicked_directly(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)
    session.look()

    with pytest.raises(nb.BrowserError, match="prepare_submit"):
        session.click(5)
    assert ("click", "#go", None) not in page.calls


def test_a_search_box_button_is_allowed(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    elements = [
        el("#q", "input", type="search", label="搜索", in_form=True, form_search_like=True),
        el("#s", "button", type="submit", label="搜索", in_form=True, form_search_like=True, box=(10, 60, 60, 30)),
    ]
    page = FakePage(elements)
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    session.look()

    session.type(1, "天气")
    session.click(2)

    assert ("click", "#s", None) in page.calls


def test_enter_in_a_form_field_is_refused_but_tab_is_fine(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    page.focused = "#name"

    with pytest.raises(nb.BrowserError, match="回车会提交"):
        session.press("Enter")
    session.press("Tab")
    with pytest.raises(nb.BrowserError, match="只支持"):
        session.press("Control+Enter")

    assert ("press", "Tab", None) in page.calls
    assert ("press", "Enter", None) not in page.calls


def test_a_changed_element_behind_a_number_is_refused(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    page.elements["#more"]["label"] = "删除全部"

    with pytest.raises(nb.BrowserError, match="变了"):
        session.click(1)


def test_unknown_numbers_and_missing_look_are_refused(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    with pytest.raises(nb.BrowserError, match="look"):
        session.click(1)
    session.look()
    with pytest.raises(nb.BrowserError, match="1 ~ 5"):
        session.click(9)


def test_dialogs_are_dismissed_and_downloads_cancelled(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)

    class _Handle:
        def __init__(self) -> None:
            self.done = ""

        def dismiss(self) -> None:
            self.done = "dismiss"

        def cancel(self) -> None:
            self.done = "cancel"

    dialog, download = _Handle(), _Handle()
    page.handlers["dialog"](dialog)
    page.handlers["download"](download)
    view = session.look()

    assert dialog.done == "dismiss"
    assert download.done == "cancel"
    assert any("对话框" in note for note in view.notes)
    assert any("下载" in note for note in view.notes)


# ---------------------------------------------------------------------------
# 写请求拦截与提交
# ---------------------------------------------------------------------------


def test_write_requests_are_blocked_without_confirmation(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, _page, browser = open_form(interact, monkeypatch, nb)
    context = browser.contexts[0]

    assert context.fire("GET", "https://form.example.com/a.js") == "continue"
    assert context.fire("POST", TARGET_URL) == "abort:blockedbyclient"
    assert context.fire("PUT", "https://elsewhere.example.org/x") == "abort:blockedbyclient"

    view = session.look()
    assert any("拦下了 2 个" in note for note in view.notes)


def test_prepare_submit_writes_the_plan(nb: Any, interact: Any, rules: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    session.check(4)

    plan = session.prepare_submit(5)

    assert plan.target == TARGET_URL
    assert plan.method == "POST"
    assert [(field["label"], field["value"]) for field in plan.fields] == [
        ("姓名", "张三"),
        ("请选择", ""),
        ("我已阅读须知", "已勾选"),
    ]
    pending = json.loads((Path(interact.session_dir()) / "pending_submit.json").read_text(encoding="utf-8"))
    assert pending["trigger"]["selector"] == "#go"
    assert rules.plan_digest(pending) == plan.digest
    assert "张三" in plan.summary()


def test_prepare_submit_refuses_a_target_with_userinfo(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)
    page.target = "https://www.wjx.cn@evil.example/submit"
    session.look()

    with pytest.raises(nb.BrowserError, match="用户名或密码"):
        session.prepare_submit(5)
    assert not (Path(interact.session_dir()) / "pending_submit.json").exists()


def test_prepare_submit_refuses_a_form_with_a_password_field(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    elements = [
        el("#user", "input", type="text", label="用户名", name="user", in_form=True),
        el("#pw", "input", type="password", label="密码", name="pw", in_form=True, box=(10, 60, 200, 30)),
        el("#login", "button", type="submit", label="登录", in_form=True, box=(10, 110, 80, 30)),
    ]
    page = FakePage(elements)
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    view = session.look()
    assert any("密码框" in note for note in view.notes)

    with pytest.raises(nb.BrowserError, match="密码框"):
        session.prepare_submit(3)
    assert not (Path(interact.session_dir()) / "pending_submit.json").exists()


def test_submit_without_a_plan_is_refused(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    with pytest.raises(nb.BrowserError, match="prepare_submit"):
        session.submit()
    assert consumed == []


def test_submit_stops_when_the_host_has_no_confirmation(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    session.prepare_submit(5)

    def _refuse(_digest: str) -> None:
        # 真实环境里宿主报错时 api_caller 打印原因并 exit(1)
        raise SystemExit(1)

    monkeypatch.setattr(interact, "_host_consume", _refuse)
    with pytest.raises(SystemExit):
        session.submit()
    assert ("click", "#go", None) not in page.calls


def test_submit_after_confirmation_sends_only_to_the_target_site(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    session, page, browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    plan = session.prepare_submit(5)
    context = browser.contexts[0]
    outcomes: List[str] = []

    def _submit_effect() -> None:
        outcomes.append(context.fire("POST", TARGET_URL))
        outcomes.append(context.fire("POST", "https://tracker.example.net/collect"))
        page.url = "https://form.example.com/thanks"

    page.on_click["#go"] = _submit_effect

    view = session.submit()

    assert consumed == [plan.digest]
    assert outcomes == ["continue", "abort:blockedbyclient"]
    assert any("已提交" in note for note in view.notes)
    # 提交完立刻关上
    assert context.fire("POST", TARGET_URL) == "abort:blockedbyclient"
    assert not (Path(interact.session_dir()) / "pending_submit.json").exists()


def test_submit_refuses_when_the_values_changed_after_confirmation(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    session.prepare_submit(5)
    session.type(2, "李四")

    with pytest.raises(nb.BrowserError, match="不一样"):
        session.submit()
    assert consumed == []
    assert ("click", "#go", None) not in page.calls


# ---------------------------------------------------------------------------
# 跨执行恢复
# ---------------------------------------------------------------------------


def test_resume_restores_cookies_address_and_page_actions(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.click(1)
    session.type(2, "张三")
    session.select(3, "北京")
    session.scroll("down")

    # 第二次执行：全新的浏览器和页面，只有共享目录里的状态还在
    fresh = FakePage(form_page_elements(), url="about:blank")
    browser = new_run(interact, monkeypatch, fresh)
    resumed = nb.resume_session()

    options = browser.contexts[0].options
    assert options["storage_state"]["cookies"][0]["value"] == "anon-1"
    assert fresh.goto_calls == [PAGE_URL]
    assert [call[0:2] for call in fresh.calls] == [("click", "#more"), ("fill", "#name"), ("select", "#city")]
    assert fresh.values == {"#name": "张三", "#city": "北京"}
    assert fresh.scroll_y == interact.SCROLL_STEP
    # 上一次的编号仍然可用，不必重新 look()
    resumed.check(4)
    assert fresh.values["#agree"] == "已勾选"


def test_resume_then_submit_matches_the_confirmed_plan(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    plan = session.prepare_submit(5)

    fresh = FakePage(form_page_elements(), url="about:blank")
    new_run(interact, monkeypatch, fresh)
    nb.resume_session().submit()

    assert consumed == [plan.digest]
    assert ("click", "#go", None) in fresh.calls


def test_a_navigation_clears_the_replay_log_and_the_numbers(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    elements = [el("#next", "a", label="下一页", href="https://form.example.com/page2")]
    page = FakePage(elements)
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    session.look()

    def _navigate() -> None:
        page.url = "https://form.example.com/page2"

    page.on_click["#next"] = _navigate
    session.click(1)

    state = json.loads((Path(interact.session_dir()) / "state.json").read_text(encoding="utf-8"))
    assert state["url"] == "https://form.example.com/page2"
    assert state["log"] == []
    with pytest.raises(nb.BrowserError, match="look"):
        session.click(1)

    fresh = FakePage(elements, url="about:blank")
    new_run(interact, monkeypatch, fresh)
    nb.resume_session()
    assert fresh.goto_calls == ["https://form.example.com/page2"]
    assert fresh.calls == []


def test_resume_without_a_session_or_after_expiry_is_refused(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_run(interact, monkeypatch, FakePage(form_page_elements()))
    with pytest.raises(nb.BrowserError, match="open_session"):
        nb.resume_session()

    open_form(interact, monkeypatch, nb)
    state_path = Path(interact.session_dir()) / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["updated_at"] = time.time() - interact.SESSION_TTL - 1
    state_path.write_text(json.dumps(state), encoding="utf-8")

    new_run(interact, monkeypatch, FakePage(form_page_elements()))
    with pytest.raises(nb.BrowserError, match="过期"):
        nb.resume_session()
    assert not state_path.exists()


def test_resume_fails_loudly_when_the_page_changed(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")

    changed = FakePage([item for item in form_page_elements() if item["selector"] != "#name"], url="about:blank")
    new_run(interact, monkeypatch, changed)
    with pytest.raises(nb.BrowserError, match="第 1 步"):
        nb.resume_session()


def test_close_removes_the_session(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, _page, browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.prepare_submit(5)

    session.close()

    assert browser.closed is True
    assert not (Path(interact.session_dir()) / "state.json").exists()
    assert not (Path(interact.session_dir()) / "pending_submit.json").exists()
    with pytest.raises(nb.BrowserError, match="结束"):
        session.look()


# ---------------------------------------------------------------------------
# 频率上限
# ---------------------------------------------------------------------------


def test_actions_per_run_are_capped(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interact, "MAX_ACTIONS_PER_RUN", 3)
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.click(1)
    session.type(2, "a")
    session.type(2, "b")

    with pytest.raises(nb.BrowserError, match="3 步"):
        session.type(2, "c")


def test_actions_per_session_are_capped_across_runs(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interact, "MAX_ACTIONS_PER_SESSION", 2)
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.click(1)
    session.type(2, "a")

    new_run(interact, monkeypatch, FakePage(form_page_elements(), url="about:blank"))
    resumed = nb.resume_session()
    with pytest.raises(nb.BrowserError, match="上限"):
        resumed.type(2, "b")


def test_replay_log_per_page_is_capped(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interact, "MAX_REPLAY", 2)
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "a")
    session.click(1)

    with pytest.raises(nb.BrowserError, match="同一页"):
        session.type(2, "b")


def test_actions_are_spaced_out(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, page, _browser = open_form(interact, monkeypatch, nb)
    waits: List[float] = []
    monkeypatch.setattr(page, "wait_for_timeout", waits.append)
    session.look()

    session.click(1)
    session.click(1)

    assert any(0 < wait <= interact.ACTION_MIN_INTERVAL * 1000 for wait in waits)


def test_looks_per_run_are_capped(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    for _ in range(interact.MAX_LOOKS_PER_RUN):
        session.look()
    with pytest.raises(nb.BrowserError, match="截了"):
        session.look()
