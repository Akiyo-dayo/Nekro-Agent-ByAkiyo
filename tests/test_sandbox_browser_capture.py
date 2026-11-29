"""`nekro_browser` 浏览器层的截止时间、错误说明、看门狗与动图

假 Playwright + 假时钟：`time.monotonic` 读一个可拨的值，`time.sleep` 把它往前拨；假页面的截图要 0.3 秒，
给它的超时不够 300 毫秒时像真 Playwright 一样抛 "Timeout Xms exceeded"。看门狗的用例用真时间，
卡住的调用等在一个事件上，「强杀浏览器」换成把事件放开。
"""

# 夹具从 test_sandbox_nekro_browser 导入，pytest 按参数名注入
# ruff: noqa: F811

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
from PIL import Image

from tests.test_sandbox_nekro_browser import (  # noqa: F401 - 复用夹具与假对象
    _FakePage,
    _install_fake,
    browser_layer,
    fake_env,
    isolated,
    nekro_browser,
    policy,
    shared_root,
)

SHOT_SECONDS = 0.3


class _Clock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


class _TimedPage(_FakePage):
    """截图要 0.3 秒；goto 的耗时可设；`never_idle` 时一直等不到网络空闲（等满超时再抛）"""

    def __init__(
        self,
        clock: _Clock,
        *,
        goto_seconds: float = 0.0,
        never_idle: bool = False,
        fail_shot: int = 0,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._clock = clock
        self._goto_seconds = goto_seconds
        self._never_idle = never_idle
        # 第几次截图失败（从 1 数），0 表示不失败
        self._fail_shot = fail_shot

    def goto(self, url: str, wait_until: str, timeout: float) -> None:
        self._clock.now += self._goto_seconds
        super().goto(url, wait_until, timeout)

    def wait_for_load_state(self, state: str, timeout: float) -> None:
        if self._never_idle:
            self._clock.now += timeout / 1000
            raise Exception(f"Timeout {timeout:.0f}ms exceeded while waiting for {state}")

    def screenshot(self, **kwargs: Any) -> bytes:
        timeout = float(kwargs.get("timeout") or 0)
        if self._fail_shot and len(self.screenshot_calls) + 1 == self._fail_shot:
            self.screenshot_calls.append(kwargs)
            raise Exception("Target page, context or browser has been closed")
        if timeout < SHOT_SECONDS * 1000:
            self.screenshot_calls.append(kwargs)
            self._clock.now += timeout / 1000
            raise Exception(f"Timeout {timeout:.0f}ms exceeded.")
        self._clock.now += SHOT_SECONDS
        return super().screenshot(**kwargs)


def _use_clock(layer: Any, monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    monkeypatch.setattr(layer.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(layer.time, "sleep", clock.sleep)


# ---------------------------------------------------------------------------
# 截止时间：等网络空闲要给截图留时间，截到的段到点照样交回
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("goto_seconds", [5.0, 6.0, 7.0])
def test_slow_long_page_without_network_idle_keeps_all_segments(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, goto_seconds: float
) -> None:
    """load 要 6、7 秒、一直等不到网络空闲的 8 段长页面：以前第 8 段的截图超时被压到 1 毫秒，整次报超时"""
    layer = fake_env["browser_layer"]
    clock = _Clock()
    _use_clock(layer, monkeypatch, clock)
    page = _TimedPage(clock, goto_seconds=goto_seconds, never_idle=True, scroll_height=6400)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com/long", full_page=True)

    assert len(result.screenshots) == 8
    assert any("没有完全加载完" in note for note in result.notes)
    assert clock.now - 100.0 <= layer.SNAPSHOT_DEADLINE


@pytest.mark.parametrize("full_page", [False, True])
def test_very_slow_load_still_gets_a_screenshot(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, full_page: bool
) -> None:
    """load 用了 12.5 秒又等不到网络空闲：首屏、整页都至少交回一张图，并提示可能没加载完"""
    layer = fake_env["browser_layer"]
    clock = _Clock()
    _use_clock(layer, monkeypatch, clock)
    page = _TimedPage(clock, goto_seconds=12.5, never_idle=True)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com/slow", full_page=full_page)

    assert len(result.screenshots) == 1
    assert any("没有完全加载完" in note for note in result.notes)


def test_first_screen_shot_gets_a_minimum_timeout_after_the_deadline(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """load 本身就用满了 20 秒：首屏截图的超时不随总截止压成 1 毫秒"""
    layer = fake_env["browser_layer"]
    clock = _Clock()
    _use_clock(layer, monkeypatch, clock)
    page = _TimedPage(clock, goto_seconds=layer.SNAPSHOT_DEADLINE + 1)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com/slow")

    assert len(result.screenshots) == 1
    assert page.screenshot_calls[0]["timeout"] >= layer.MIN_SHOT_TIMEOUT * 1000


def test_full_page_out_of_time_keeps_the_captured_segments(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """load 用了 15 秒的长页面：只剩 5 秒，截到哪算哪，交回已截的段并说明"""
    layer = fake_env["browser_layer"]
    clock = _Clock()
    _use_clock(layer, monkeypatch, clock)
    page = _TimedPage(clock, goto_seconds=15.0, scroll_height=6400)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com/long", full_page=True)

    assert 1 <= len(result.screenshots) < 8
    assert any("时间不够" in note for note in result.notes)


def test_a_failed_segment_keeps_the_ones_before_it(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """第 3 段截图出错（浏览器被关、截图超时）：交回前 2 段，不整次报错"""
    layer = fake_env["browser_layer"]
    clock = _Clock()
    _use_clock(layer, monkeypatch, clock)
    page = _TimedPage(clock, scroll_height=6400, fail_shot=3)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com/long", full_page=True)

    assert len(result.screenshots) == 2
    assert any("只截了前 2 段" in note for note in result.notes)


def test_a_failed_first_segment_is_still_an_error(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    layer = fake_env["browser_layer"]
    clock = _Clock()
    _use_clock(layer, monkeypatch, clock)
    page = _TimedPage(clock, scroll_height=6400, fail_shot=1)
    _install_fake(layer, monkeypatch, page)

    with pytest.raises(layer.BrowserError):
        layer.snapshot("https://example.com/long", full_page=True)


def test_full_page_scrolls_instantly(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """不写 behavior 会沿用页面 CSS 的平滑滚动，停 0.4 秒时还没滚到位，各段接缝处少几行"""
    layer = fake_env["browser_layer"]
    page = _FakePage(scroll_height=3000)
    _install_fake(layer, monkeypatch, page)

    layer.snapshot("https://example.com", full_page=True)

    scrolls = [script for script in page.evaluated if "scrollTo" in script]
    assert scrolls
    assert all("behavior: 'instant'" in script for script in scrolls)


# ---------------------------------------------------------------------------
# 整页长图：钉在视口里的元素（fixed / sticky）从第 2 段起藏掉，免得每段重复
# ---------------------------------------------------------------------------


class _PinnedPage(_FakePage):
    """带钉住元素的页面：记下每次截图时钉住的元素藏没藏、滚在哪；藏 / 恢复 / 记原位的脚本按模块常量认"""

    def __init__(self, layer: Any, *, fail_hide: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._layer = layer
        self._fail_hide = fail_hide
        self.hidden = False
        self.shots: List[Dict[str, Any]] = []
        self.recorded_at: List[int] = []
        self.hide_tops: List[int] = []
        self.restores = 0
        self.overlay_checked_while_hidden: List[bool] = []

    def evaluate(self, script: str) -> Any:
        layer = self._layer
        if script == layer._PIN_RECORD:
            self.evaluated.append(script)
            self.recorded_at.append(self.scroll_y)
            return None
        if script == layer._PIN_RESTORE:
            self.evaluated.append(script)
            self.restores += 1
            self.hidden = False
            return 0
        prefix = layer._PIN_HIDE.split("SEGMENT_TOP")[0]
        if script.startswith(prefix):
            self.evaluated.append(script)
            if self._fail_hide:
                raise Exception("Evaluation failed: page script threw")
            self.hide_tops.append(int(script[len(prefix) :].strip().rstrip(")")))
            self.hidden = True
            return 1
        if script == layer._FIND_OVERLAY:
            self.overlay_checked_while_hidden.append(self.hidden)
        return super().evaluate(script)

    def screenshot(self, **kwargs: Any) -> bytes:
        self.shots.append({"scroll_y": self.scroll_y, "hidden": self.hidden, "recorded": bool(self.recorded_at)})
        return super().screenshot(**kwargs)


def _pin_scripts(layer: Any, page: _FakePage) -> List[str]:
    prefix = layer._PIN_HIDE.split("SEGMENT_TOP")[0]
    return [
        script
        for script in page.evaluated
        if script in (layer._PIN_RECORD, layer._PIN_RESTORE) or script.startswith(prefix)
    ]


def test_full_page_hides_pinned_elements_from_the_second_segment(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """维基这类页面左右边栏、吸顶栏钉在视口里：第 1 段原样，第 2 段起截图前藏掉，截完恢复"""
    layer = fake_env["browser_layer"]
    page = _PinnedPage(layer, scroll_height=3000)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com/wiki", full_page=True)

    assert len(result.screenshots) == 4
    # 第 1 段：没藏，原位还没记（记原位在第 1 段截完、往下滚之前）
    assert page.shots[0] == {"scroll_y": 0, "hidden": False, "recorded": False}
    assert page.recorded_at == [0]
    # 第 2 段起：都在藏好之后截，藏的时候按这一段的起点判断 sticky 元素原位截没截过
    assert [shot["hidden"] for shot in page.shots[1:]] == [True, True, True]
    assert page.hide_tops == [800, 1600, 2400]
    # 截完恢复一次，而且在判断弹窗遮罩之前：提示要按页面原样判断
    assert page.restores == 1
    assert page.hidden is False
    assert page.overlay_checked_while_hidden == [False]
    # 各段拼起来的高度不变：只藏不改布局
    heights = [Image.open(path).size[1] for path in result.screenshots]
    assert sum(heights) == 3000


def test_the_pin_hiding_script_keeps_the_layout_and_only_takes_pinned_elements(browser_layer: Any) -> None:
    """规则写在页面脚本里（本机没有浏览器跑不了）：钉住的元素只设 visibility，不动布局，恢复原来的内联值"""
    hide = browser_layer._pin_hide_script(1600)
    assert hide.rstrip().endswith("(1600)")
    assert "'fixed'" in hide and "'sticky'" in hide
    assert "setProperty('visibility', 'hidden', 'important')" in hide
    assert "display" not in hide
    # sticky 按第 1 段记下的原位判断，判不准（没记过）的不藏
    assert "middle === undefined || middle > segmentTop" in hide
    assert "(rect.top + rect.bottom) / 2" in browser_layer._PIN_RECORD
    assert "removeProperty('visibility')" in browser_layer._PIN_RESTORE
    assert "entry.priority" in browser_layer._PIN_RESTORE


@pytest.mark.parametrize(("full_page", "scroll_height"), [(False, 3000), (True, 800)])
def test_a_single_screen_does_not_touch_pinned_elements(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, full_page: bool, scroll_height: int
) -> None:
    """首屏截图、只有一屏高的整页：只有第 1 段，页头吸顶照原样，也不跑藏 / 恢复的脚本"""
    layer = fake_env["browser_layer"]
    page = _PinnedPage(layer, scroll_height=scroll_height)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com", full_page=full_page)

    assert len(result.screenshots) == 1
    assert page.shots == [{"scroll_y": 0, "hidden": False, "recorded": False}]
    assert _pin_scripts(layer, page) == []


def test_a_failing_hide_script_still_captures_every_segment(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """藏不成（页面脚本出错）只是照原样截，不少截一段、不报错"""
    layer = fake_env["browser_layer"]
    page = _PinnedPage(layer, scroll_height=3000, fail_hide=True)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com", full_page=True)

    assert len(result.screenshots) == 4
    assert not any("没截成" in note for note in result.notes)
    assert page.restores == 1


# ---------------------------------------------------------------------------
# 错误说明
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("net::ERR_TOO_MANY_REDIRECTS at https://example.com/", "重定向"),
        ("net::ERR_SSL_PROTOCOL_ERROR at https://example.com/", "加密连接"),
        ("net::ERR_ABORTED at https://example.com/file.zip", "下载"),
        ("Download is starting", "文件下载"),
        ("net::ERR_EMPTY_RESPONSE at http://example.com/", "没有返回任何内容"),
        ("net::ERR_TIMED_OUT at http://example.com/", "超时"),
        ("net::ERR_BLOCKED_BY_CLIENT at http://example.com/", "拦下"),
        ("net::ERR_UNKNOWN_URL_SCHEME at http://example.com/", "net::ERR_UNKNOWN_URL_SCHEME"),
    ],
)
def test_navigation_errors_keep_their_reason(browser_layer: Any, message: str, expected: str) -> None:
    started = time.monotonic()
    error = browser_layer._map_error(Exception(message), started + 15, started)
    assert expected in str(error)
    assert not str(error).startswith("浏览器出错：Exception")
    # 只回固定句子与错误码，不带网址
    assert "example.com" not in str(error)


# ---------------------------------------------------------------------------
# 看门狗：页面脚本卡住主线程时，title()/evaluate() 没有超时
# ---------------------------------------------------------------------------


class _HangingTitlePage(_FakePage):
    """document.title 取不回来，直到浏览器被强杀"""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.released = threading.Event()

    def title(self) -> str:
        self.released.wait(10)
        raise Exception("Target page, context or browser has been closed")


def test_a_page_that_hangs_the_browser_is_killed_at_the_deadline(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = fake_env["browser_layer"]
    page = _HangingTitlePage()
    browser = _install_fake(layer, monkeypatch, page)
    kills: List[float] = []

    def _kill() -> int:
        kills.append(time.monotonic())
        page.released.set()
        return 1

    monkeypatch.setattr(layer, "_kill_browser_processes", _kill)
    monkeypatch.setattr(layer, "SNAPSHOT_DEADLINE", 0.2)
    monkeypatch.setattr(layer, "WATCHDOG_GRACE", 0.1)

    started = time.monotonic()
    with pytest.raises(layer.BrowserError, match="卡住"):
        layer.snapshot("https://example.com/busy")

    assert len(kills) == 1
    assert time.monotonic() - started < 5
    assert browser.closed is True


def test_the_watchdog_stays_quiet_when_the_page_is_fine(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = fake_env["browser_layer"]
    _install_fake(layer, monkeypatch, _FakePage())
    kills: List[int] = []
    monkeypatch.setattr(layer, "_kill_browser_processes", lambda: kills.append(1) or 0)

    layer.snapshot("https://example.com")

    assert kills == []


def test_watchdog_exit_waits_for_a_kill_already_in_progress(
    browser_layer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """定时器已经醒了、正在扫 /proc 时收尾：要等这次强杀做完再返回

    不等的话调用方接着起的新浏览器（下一步、重开的会话）会被这次迟到的扫描当成本进程的浏览器一起杀掉。
    """
    entered = threading.Event()
    release = threading.Event()
    order: List[str] = []

    def _slow_kill() -> int:
        entered.set()
        release.wait(5)
        order.append("kill done")
        return 1

    monkeypatch.setattr(browser_layer, "_kill_browser_processes", _slow_kill)
    watchdog = browser_layer._Watchdog(0)
    watchdog.__enter__()
    assert entered.wait(5)

    def _exit() -> None:
        watchdog.__exit__(None, None, None)
        order.append("exit returned")

    exiting = threading.Thread(target=_exit)
    exiting.start()
    exiting.join(0.3)
    assert exiting.is_alive(), "收尾没有等正在进行的强杀"
    release.set()
    exiting.join(5)
    assert order == ["kill done", "exit returned"]
    assert watchdog.fired is True


def test_a_watchdog_that_wakes_after_exit_kills_nothing(browser_layer: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """`Timer.cancel()` 拦不住已经越过检查的定时器线程：收尾之后才轮到的强杀什么也不做"""
    kills: List[int] = []
    monkeypatch.setattr(browser_layer, "_kill_browser_processes", lambda: kills.append(1) or 1)
    watchdog = browser_layer._Watchdog(60)
    with watchdog:
        pass

    watchdog._fire()

    assert kills == []
    assert watchdog.fired is False


def test_kill_browser_processes_only_kills_our_browser_descendants(
    browser_layer: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """只杀本进程派生出来、名字像浏览器的进程；Playwright 的驱动（node）与别人的浏览器不动"""
    me = os.getpid()
    table = {
        5001: ("node", me),
        5002: ("chrome-headless", 5001),
        5003: ("chrome_crashpad", 5002),
        5004: ("headless_shell", me),
        5005: ("python3", me),
        5006: ("chrome", 99999),
    }
    for pid, (name, ppid) in table.items():
        folder = tmp_path / str(pid)
        folder.mkdir()
        (folder / "stat").write_text(f"{pid} ({name}) S {ppid} 1 1 0 -1", encoding="utf-8")
    (tmp_path / "self").mkdir()
    killed: List[int] = []
    monkeypatch.setattr(browser_layer, "_PROC_ROOT", str(tmp_path))
    monkeypatch.setattr(browser_layer.os, "kill", lambda pid, _signal: killed.append(pid))

    assert browser_layer._kill_browser_processes() == 3
    assert sorted(killed) == [5002, 5003, 5004]


def test_kill_browser_processes_without_proc_does_nothing(
    browser_layer: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(browser_layer, "_PROC_ROOT", str(tmp_path / "missing"))
    assert browser_layer._kill_browser_processes() == 0


# ---------------------------------------------------------------------------
# 动图：真实帧时长、宽度上限、先关浏览器再合成
# ---------------------------------------------------------------------------


def _gif_total_ms(path: str) -> int:
    total = 0
    with Image.open(path) as gif:
        for index in range(gif.n_frames):
            gif.seek(index)
            total += int(gif.info.get("duration", 0))
    return total


def test_gif_frame_timing_follows_the_real_capture_time(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """fps=12、每帧截图要 0.12 秒（比 1/12 秒慢）：GIF 的总时长按真实录到的时长，不快放"""
    layer = fake_env["browser_layer"]
    clock = _Clock()
    _use_clock(layer, monkeypatch, clock)
    shot_times: List[float] = []

    class _SlowShotPage(_FakePage):
        def screenshot(self, **kwargs: Any) -> bytes:
            shot_times.append(clock.now)
            clock.now += 0.12
            return super().screenshot(**kwargs)

    _install_fake(layer, monkeypatch, _SlowShotPage(screenshot_size=(640, 480)))

    path = layer.record_gif("https://example.com/anim", seconds=4, fps=12)

    real_span = shot_times[-1] - shot_times[0] + 0.12
    assert _gif_total_ms(path) / 1000 == pytest.approx(real_span, rel=0.05)


def test_gif_frame_timing_keeps_the_nominal_rate_when_capture_keeps_up(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = fake_env["browser_layer"]
    clock = _Clock()
    _use_clock(layer, monkeypatch, clock)
    _install_fake(layer, monkeypatch, _FakePage(screenshot_size=(640, 480)))

    path = layer.record_gif("https://example.com/anim", seconds=2, fps=8)

    assert _gif_total_ms(path) == pytest.approx(2000, abs=40)


def test_gif_is_at_most_640_wide_and_composed_after_the_browser_closed(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """视口开到 1280×1280：输出宽 640，合成时浏览器已经关了，交给合成的是缩好的调色板帧"""
    layer = fake_env["browser_layer"]
    page = _FakePage(screenshot_size=(1280, 1280))
    browser = _install_fake(layer, monkeypatch, page)
    seen: Dict[str, Any] = {}
    real_build = layer.build_gif

    def _build(frames: List[Image.Image], fps: int, max_width: int, durations_ms: Any = None) -> bytes:
        seen["browser_closed"] = browser.closed
        seen["modes"] = {frame.mode for frame in frames}
        seen["widths"] = {frame.width for frame in frames}
        return real_build(frames, fps, max_width=max_width, durations_ms=durations_ms)

    monkeypatch.setattr(layer, "build_gif", _build)

    path = layer.record_gif("https://example.com/anim", seconds=1, fps=4, size=(1280, 1280))

    assert browser.contexts[0].options["viewport"] == {"width": 1280, "height": 1280}
    assert seen == {"browser_closed": True, "modes": {"P"}, "widths": {640}}
    with Image.open(path) as gif:
        assert gif.width == 640
        assert gif.height == 640


def test_build_gif_uses_the_given_durations(browser_layer: Any) -> None:
    import importlib
    import io

    images = importlib.import_module("nekro_browser._images")
    frames = [Image.new("RGB", (64, 48), (index * 60, 20, 30)) for index in range(3)]
    data = images.build_gif(frames, fps=12, max_width=640, durations_ms=[123, 5, 250])
    durations = []
    with Image.open(io.BytesIO(data)) as gif:
        for index in range(gif.n_frames):
            gif.seek(index)
            durations.append(int(gif.info["duration"]))
    # 以 10 毫秒取整、累计不漂；每帧至少 20 毫秒
    assert durations[1] >= 20
    assert sum(durations) == pytest.approx(123 + 5 + 250, abs=20)
