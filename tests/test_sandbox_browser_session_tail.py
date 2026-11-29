"""`nekro_browser` 多步会话：提交之后的收尾、新标签页、对话框、恢复会话时的重放、看门狗、启动重试

复用 `test_sandbox_browser_interact` 的假 Playwright：假页面按脚本常量分派 `evaluate`，
「跨执行」用 `new_run` 换一个全新的假浏览器，只留共享目录里的状态文件。
"""

# 夹具从 test_sandbox_browser_interact 导入，pytest 按参数名注入
# ruff: noqa: F811

from __future__ import annotations

import json
import logging
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from tests.test_sandbox_browser_interact import (  # noqa: F401 - 复用夹具与假对象
    PAGE_URL,
    TARGET_URL,
    FakeBrowser,
    FakeManager,
    FakePage,
    consumed,
    el,
    form_page_elements,
    interact,
    js,
    nb,
    new_run,
    open_form,
    rules,
)


def _state(interact: Any) -> Dict[str, Any]:
    return json.loads((Path(interact.session_dir()) / "state.json").read_text(encoding="utf-8"))


def _post_on_submit(page: FakePage, browser: Any, outcomes: List[str], *, thanks: bool = True) -> None:
    context = browser.contexts[0]

    def _effect() -> None:
        outcomes.append(context.fire("POST", TARGET_URL))
        if thanks:
            page.url = "https://form.example.com/thanks"

    page.on_click["#go"] = _effect


# ---------------------------------------------------------------------------
# 提交之后的收尾出错不再抛：模型会以为没交上，再交一遍
# ---------------------------------------------------------------------------


def test_submit_after_the_look_limit_still_reports_the_submission(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    """同一段代码里已经 look() 满了：提交后的结果截图不占名额"""
    session, page, browser = open_form(interact, monkeypatch, nb)
    for _ in range(interact.MAX_LOOKS_PER_RUN):
        session.look()
    session.type(2, "张三")
    session.prepare_submit(5)
    outcomes: List[str] = []
    _post_on_submit(page, browser, outcomes)

    view = session.submit()

    assert outcomes == ["continue"]
    assert view.screenshot
    assert any("已提交：发出了 1 个写请求" in note for note in view.notes)
    assert _state(interact)["submits"] == 1


def test_a_failed_result_screenshot_returns_a_view_that_says_it_was_sent(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    session, page, browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    session.prepare_submit(5)
    outcomes: List[str] = []
    _post_on_submit(page, browser, outcomes)
    original_effect = page.on_click["#go"]

    def _effect_then_slow_shot() -> None:
        original_effect()

        def _slow_shot(**_kwargs: Any) -> bytes:
            raise Exception("Timeout 5000ms exceeded.")

        page.screenshot = _slow_shot  # type: ignore[method-assign]

    page.on_click["#go"] = _effect_then_slow_shot

    view = session.submit()

    assert outcomes == ["continue"]
    assert view.screenshot == ""
    assert any("已提交" in note for note in view.notes)
    assert any("不要重新提交" in note for note in view.notes)
    assert "没有（原因见提示）" in view.summary()
    state = _state(interact)
    assert state["submits"] == 1
    assert state["last_submit"]["writes"] == 1


def test_a_failure_after_the_click_is_reported_not_raised_and_still_counted(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    """点下去之后页面跳到了不支持的地址：以前 submit() 抛错，计数和状态都没存"""
    session, page, browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    session.prepare_submit(5)
    context = browser.contexts[0]
    outcomes: List[str] = []

    def _effect() -> None:
        outcomes.append(context.fire("POST", TARGET_URL))
        page.url = "chrome-error://chromewebdata/"

    page.on_click["#go"] = _effect

    view = session.submit()

    assert outcomes == ["continue"]
    assert any("提交之后页面出了问题" in note and "不要重新提交" in note for note in view.notes)
    state = _state(interact)
    assert state["submits"] == 1
    # 存下来的仍是能恢复的 http(s) 地址
    assert state["url"] == PAGE_URL


def test_the_same_content_is_not_submitted_twice(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    """不跳转的表单提交之后表单还在：同一份内容再 prepare_submit / submit 会被拒绝"""
    session, page, browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    session.prepare_submit(5)
    outcomes: List[str] = []
    _post_on_submit(page, browser, outcomes, thanks=False)
    session.submit()

    with pytest.raises(nb.BrowserError, match="已经提交过"):
        session.prepare_submit(5)
    assert len(consumed) == 1


def test_a_submission_blocked_by_page_validation_can_be_retried(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, consumed: List[str]
) -> None:
    """点了但一个写请求都没发出（页面校验拦下）：不算交过，可以改了再交"""
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    session.prepare_submit(5)
    view = session.submit()
    assert any("没有发出写请求" in note for note in view.notes)

    session.prepare_submit(5)


# ---------------------------------------------------------------------------
# 新标签页、对话框
# ---------------------------------------------------------------------------


class _Popup:
    url = "https://slow.example.net/"

    def wait_for_load_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def close(self) -> None:
        return None


def test_popup_navigation_failure_is_a_browser_error(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    page = FakePage([el("#open", "a", label="在新窗口打开", href="https://form.example.com/other")])
    browser = new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    session.look()
    context = browser.contexts[0]
    page.on_click["#open"] = lambda: context.handlers["page"](_Popup())

    def _goto(url: str, wait_until: str = "load", timeout: float = 0) -> None:
        raise Exception('Timeout 15000ms exceeded.\nCall log:\n  - navigating to "https://slow.example.net/"')

    page.goto = _goto  # type: ignore[method-assign]

    with pytest.raises(nb.BrowserError) as raised:
        session.click(1)
    message = str(raised.value)
    assert "新标签页" in message
    assert "超时" in message
    assert "Call log" not in message


class _Dialog:
    def __init__(self, kind: str) -> None:
        self.type = kind
        self.handled = ""

    def accept(self, *_args: Any) -> None:
        self.handled = "accept"

    def dismiss(self) -> None:
        self.handled = "dismiss"


def test_beforeunload_is_accepted_and_other_dialogs_are_dismissed(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """离开页面的确认点「离开」，否则 goto()/back()/点链接都会被取消；confirm() 照旧点取消"""
    session, page, _browser = open_form(interact, monkeypatch, nb)
    leave = _Dialog("beforeunload")
    confirm = _Dialog("confirm")
    page.handlers["dialog"](leave)
    page.handlers["dialog"](confirm)

    assert leave.handled == "accept"
    assert confirm.handled == "dismiss"
    notes = session.look().notes
    assert any("已离开" in note for note in notes)
    assert any("已自动点取消" in note for note in notes)


# ---------------------------------------------------------------------------
# 恢复会话：网格操作在当时的滚动位置重放，并复查落点与焦点
# ---------------------------------------------------------------------------


def _track_clicks(page: FakePage, clicks: List[Tuple[str, int]]) -> None:
    original = page.mouse.click

    def _click(x: int, y: int) -> None:
        clicks.append((f"{x},{y}", page.scroll_y))
        original(x, y)

    page.mouse.click = _click  # type: ignore[method-assign]


def test_replayed_grid_click_happens_at_the_same_scroll_position(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clicks: List[Tuple[str, int]] = []
    session, page, _browser = open_form(interact, monkeypatch, nb)
    _track_clicks(page, clicks)
    session.look(grid=True)
    session.scroll("down")
    session.click_cell("C5")

    fresh = FakePage(form_page_elements(), url="about:blank")
    _track_clicks(fresh, clicks)
    new_run(interact, monkeypatch, fresh)
    nb.resume_session()

    assert clicks == [("250,450", interact.SCROLL_STEP), ("250,450", interact.SCROLL_STEP)]
    # 重放完回到上次停的位置
    assert fresh.scroll_y == interact.SCROLL_STEP


def test_replay_refuses_when_another_element_is_under_the_grid_point(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = el("#board", "canvas", box=(0, 400, 1280, 100))
    page = FakePage([board])
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    session.look(grid=True)
    session.click_cell("C5")

    promo = el("#promo", "a", label="活动说明", href="https://form.example.com/promo", box=(0, 400, 1280, 100))
    fresh = FakePage([promo], url="about:blank")
    new_run(interact, monkeypatch, fresh)
    with pytest.raises(nb.BrowserError, match="换了一个元素"):
        nb.resume_session()
    assert not any(call[0] == "mouse" for call in fresh.calls)


def test_replayed_typing_refuses_a_password_box_that_took_the_focus(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = el("#name", "input", type="text", label="姓名", box=(0, 400, 1280, 100))
    page = FakePage([name])
    new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    session.look(grid=True)
    session.type_cell("C5", "张三")

    password = el("#pw", "input", type="password", label="密码", box=(0, 0, 100, 20))
    fresh = FakePage([el("#name", "input", type="text", label="姓名", box=(0, 400, 1280, 100)), password])
    fresh.url = "about:blank"
    original = fresh.mouse.click

    def _steal_focus(x: int, y: int) -> None:
        original(x, y)
        fresh.focused = "#pw"

    fresh.mouse.click = _steal_focus  # type: ignore[method-assign]
    new_run(interact, monkeypatch, fresh)
    with pytest.raises(nb.BrowserError, match="密码"):
        nb.resume_session()
    assert not any(call[0] == "keys" for call in fresh.calls)


# ---------------------------------------------------------------------------
# 看门狗：页面脚本卡住浏览器主线程
# ---------------------------------------------------------------------------


class _HangingPage(FakePage):
    def __init__(self) -> None:
        super().__init__(form_page_elements())
        self.hang = False
        self.released = threading.Event()

    def evaluate(self, script: str, arg: Any = None) -> Any:
        if self.hang and script == js_collect():
            self.released.wait(10)
            raise Exception("Target page, context or browser has been closed")
        return super().evaluate(script, arg)


def js_collect() -> str:
    import sys

    return sys.modules["nekro_browser._interact_js"].COLLECT


def test_a_step_stuck_on_a_hung_page_is_cut_off_and_explained(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    page = _HangingPage()
    browser = new_run(interact, monkeypatch, page)
    session = nb.open_session(PAGE_URL)
    kills: List[int] = []

    def _kill() -> int:
        kills.append(1)
        page.released.set()
        return 1

    monkeypatch.setattr(sys.modules["nekro_browser._browser"], "_kill_browser_processes", _kill)
    monkeypatch.setattr(interact, "STEP_WATCHDOG", 0.2)
    page.hang = True

    with pytest.raises(nb.BrowserError, match="卡住"):
        session.look()

    assert kills == [1]
    assert browser.closed is True
    with pytest.raises(nb.BrowserError, match="已经结束"):
        session.look()


# ---------------------------------------------------------------------------
# 启动重试：浏览器刚起来就被关掉（TargetClosedError）时重开一次
# ---------------------------------------------------------------------------


class TargetClosedError(Exception):
    """与 Playwright 的异常同名：模块按类型名认，不导入 playwright"""


_CLOSED = (
    "BrowserContext.new_page: Target page, context or browser has been closed\n"
    "Browser logs:\n"
    "<launching> chrome-headless-shell --headless\n"
    "[pid=123][err] fatal"
)


class _ClosedAtLaunch(FakeBrowser):
    """建第一张页面（`new_page`）或打开第一页（`goto`）时浏览器已经被关掉；给了 `release` 就先卡住等它"""

    def __init__(self, where: str, release: threading.Event | None = None) -> None:
        super().__init__(FakePage(form_page_elements()))
        self.where = where
        self.release = release

    def new_context(self, **options: Any) -> Any:
        context = super().new_context(**options)

        def _closed(*_args: Any, **_kwargs: Any) -> Any:
            if self.release is not None:
                self.release.wait(10)
            raise TargetClosedError(_CLOSED)

        if self.where == "new_page":
            context.new_page = _closed
        else:
            context.page.goto = _closed
        return context


def _launches(interact: Any, monkeypatch: pytest.MonkeyPatch, browsers: List[Any]) -> List[Any]:
    """开始一次新的执行，之后每启动一次浏览器依次交出一个假浏览器；返回实际起过的"""
    new_run(interact, monkeypatch, FakePage(form_page_elements()))
    queue = list(browsers)
    launched: List[Any] = []

    def _open() -> Any:
        browser = queue.pop(0)
        launched.append(browser)
        return FakeManager(browser)

    monkeypatch.setattr(sys.modules["nekro_browser._browser"], "_open_playwright", _open)
    return launched


def _start_warnings(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "nekro_browser" and record.levelno == logging.WARNING
    ]


@pytest.mark.parametrize("where", ["new_page", "goto"])
def test_a_browser_closed_right_after_launch_is_restarted_once(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, where: str
) -> None:
    """实测：构建自检与线上第一次开会话都偶发 TargetClosedError，重开就好。重开一次，并记 WARNING 带上原始报错"""
    broken = _ClosedAtLaunch(where)
    good = FakeBrowser(FakePage(form_page_elements()))
    launched = _launches(interact, monkeypatch, [broken, good])

    with caplog.at_level(logging.WARNING, logger="nekro_browser"):
        session = nb.open_session(PAGE_URL)

    assert launched == [broken, good]
    assert broken.closed is True
    assert session._live_page is good.page
    # 原始的浏览器页面对象不以公开属性交给模型（实测模型会 dir(s) 翻出来直接用，绕开交互层）
    assert not hasattr(session, "page")
    assert not [name for name in dir(session) if not name.startswith("_") and "page" in name.lower()]
    assert good.page.goto_calls == [PAGE_URL]
    warnings = _start_warnings(caplog)
    assert len(warnings) == 1
    assert "TargetClosedError" in warnings[0]
    # 浏览器自己的日志带进 WARNING，下次偶发时有据可查
    assert "Browser logs" in warnings[0]
    assert session.look().marks


def test_resume_restarts_once_when_the_browser_closes_at_launch(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, _page, _browser = open_form(interact, monkeypatch, nb)
    session.look()
    session.type(2, "张三")
    broken = _ClosedAtLaunch("new_page")
    good = FakeBrowser(FakePage(form_page_elements()))
    launched = _launches(interact, monkeypatch, [broken, good])

    resumed = nb.resume_session()

    assert launched == [broken, good]
    assert resumed._live_page is good.page
    assert good.page.values == {"#name": "张三"}


def test_a_browser_that_keeps_closing_at_launch_is_reported_after_one_retry(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spare = FakeBrowser(FakePage(form_page_elements()))
    launched = _launches(interact, monkeypatch, [_ClosedAtLaunch("new_page"), _ClosedAtLaunch("goto"), spare])

    with caplog.at_level(logging.WARNING, logger="nekro_browser"):
        with pytest.raises(nb.BrowserError, match="TargetClosedError"):
            nb.open_session(PAGE_URL)

    assert len(launched) == 2
    assert all(browser.closed for browser in launched)
    assert len(_start_warnings(caplog)) == 1


def test_other_launch_errors_are_not_retried(nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class _NoBrowser(FakeBrowser):
        def new_context(self, **options: Any) -> Any:
            raise Exception("BrowserType.launch: Executable doesn't exist")

    launched = _launches(interact, monkeypatch, [_NoBrowser(FakePage([])), FakeBrowser(FakePage(form_page_elements()))])

    with pytest.raises(nb.BrowserError, match="没有装浏览器"):
        nb.open_session(PAGE_URL)

    assert len(launched) == 1


def test_no_restart_when_the_watchdog_killed_the_browser(
    nb: Any, interact: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """浏览器是看门狗杀的（启动卡住）：照常报「卡住」，不拿重试掩盖"""
    release = threading.Event()
    broken = _ClosedAtLaunch("new_page", release)
    launched = _launches(interact, monkeypatch, [broken, FakeBrowser(FakePage(form_page_elements()))])
    kills: List[int] = []

    def _kill() -> int:
        kills.append(1)
        release.set()
        return 1

    monkeypatch.setattr(sys.modules["nekro_browser._browser"], "_kill_browser_processes", _kill)
    monkeypatch.setattr(interact, "STEP_WATCHDOG", 0.2)

    with caplog.at_level(logging.WARNING, logger="nekro_browser"):
        with pytest.raises(nb.BrowserError, match="卡住"):
            nb.open_session(PAGE_URL)

    assert kills == [1]
    assert launched == [broken]
    assert _start_warnings(caplog) == []
