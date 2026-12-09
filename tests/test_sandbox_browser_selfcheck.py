"""沙盒镜像构建期自检 `nekro_browser.selfcheck` 的判据与时限

发版工作流按 linux/amd64,linux/arm64 构建沙盒镜像，arm64 走 QEMU 用户态模拟，浏览器在里面慢好几倍。
自检要是在模拟环境里也卡「长页整页 15 秒内截完」这种墙钟时限，量的就是模拟器而不是代码，发版构建会无故失败。

这里不起浏览器：用虚拟时钟替换 `_browser.time`，把「启动浏览器 / 打开页面 / 等网络空闲 / 每张截图」的耗时
设成参数，固定的落定等待照代码原样计入，看非原生架构下放宽后的自检能不能照常过、原生 x86_64 上时限判据还在不在。
"""

from __future__ import annotations

import importlib
import io
import re
import sys
import types
from pathlib import Path
from typing import Any, Dict

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
SANDBOX_DIR = REPO_ROOT / "sandbox"

# 原生 x86_64 上大致的耗时；networkidle 至少 500ms 的静默窗口不随 CPU 变慢
NATIVE_COST = {"launch": 0.8, "goto": 0.2, "networkidle": 0.5, "shot": 0.15}


def _slowed(factor: float) -> Dict[str, float]:
    return {
        key: (value * factor if key != "networkidle" else 0.5 + 0.1 * (factor - 1))
        for key, value in NATIVE_COST.items()
    }


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


class _TallPage:
    """3 万像素高的页面：每个操作按给定耗时推进虚拟时钟"""

    HEIGHT = 30000

    def __init__(self, clock: _Clock, cost: Dict[str, float]) -> None:
        self.clock = clock
        self.cost = cost
        self.url = "https://example.com/tall.html"
        self.scroll_y = 0

    def goto(self, url: str, wait_until: str, timeout: float) -> None:
        self.clock.now += self.cost["goto"]

    def wait_for_load_state(self, state: str, timeout: float) -> None:
        self.clock.now += self.cost["networkidle"]

    def title(self) -> str:
        return "长页自检"

    def evaluate(self, script: str) -> Any:
        # 浏览器层逐屏滚动用 behavior: 'instant'（盖过页面的平滑滚动），旧写法也认
        scroll = re.fullmatch(
            r"window\.scrollTo\((?:0, (\d+)|\{top: (\d+), left: 0, behavior: 'instant'\})\)", script
        )
        if scroll:
            self.scroll_y = min(int(scroll.group(1) or scroll.group(2)), self.HEIGHT - 800)
            return None
        if "scrollY" in script:
            return self.scroll_y
        if "innerText" in script:
            return ""
        if "scrollHeight" in script:
            return self.HEIGHT
        return False

    def query_selector(self, selector: str) -> Any:
        return None

    def screenshot(self, **kwargs: Any) -> bytes:
        self.clock.now += self.cost["shot"]
        buffer = io.BytesIO()
        Image.new("RGB", (1280, 800), (200, 200, 255)).save(buffer, format="PNG")
        return buffer.getvalue()


@pytest.fixture()
def modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """从 `sandbox/` 导入自检与浏览器层，结束后还原（自检会改写浏览器层的模块级时限）"""
    sys.path.insert(0, str(SANDBOX_DIR))
    for name in [key for key in sys.modules if key == "nekro_browser" or key.startswith("nekro_browser.")]:
        del sys.modules[name]
    try:
        browser_layer = importlib.import_module("nekro_browser._browser")
        monkeypatch.setenv("NEKRO_BROWSER_SELFCHECK", "1")
        monkeypatch.delenv("NEKRO_BROWSER_SELFCHECK_STRICT_TIMING", raising=False)
        monkeypatch.setattr(browser_layer, "OUTPUT_DIR", str(tmp_path / "out"))
        yield types.SimpleNamespace(
            selfcheck=importlib.import_module("nekro_browser.selfcheck"),
            browser=browser_layer,
            interact=importlib.import_module("nekro_browser._interact"),
        )
    finally:
        for name in [key for key in sys.modules if key == "nekro_browser" or key.startswith("nekro_browser.")]:
            del sys.modules[name]
        sys.path.remove(str(SANDBOX_DIR))


def _run_tall_page(modules: Any, monkeypatch: pytest.MonkeyPatch, cost: Dict[str, float]) -> Any:
    """按给定耗时跑一次长页整页，返回 (段数, 截断标记, 耗时)"""
    layer = modules.browser
    clock = _Clock()
    monkeypatch.setattr(layer, "time", types.SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep))
    page = _TallPage(clock, cost)

    def launch(**kwargs: Any) -> Any:
        clock.now += cost["launch"]
        return types.SimpleNamespace(
            new_context=lambda **_: types.SimpleNamespace(new_page=lambda: page),
            close=lambda: None,
        )

    class _Manager:
        def __enter__(self) -> Any:
            return types.SimpleNamespace(chromium=types.SimpleNamespace(launch=launch))

        def __exit__(self, *args: Any) -> None:
            return None

    monkeypatch.setattr(layer, "_open_playwright", lambda: _Manager())
    started = clock.monotonic()
    tall = layer.snapshot("https://example.com/tall.html", full_page=True)
    return len(tall.screenshots), tall.truncated, clock.monotonic() - started


class TestStrictTiming:
    @pytest.mark.parametrize("machine", ["x86_64", "AMD64"])
    def test_native_x86_64_checks_the_wall_clock(
        self, modules: Any, monkeypatch: pytest.MonkeyPatch, machine: str
    ) -> None:
        monkeypatch.setattr(modules.selfcheck.platform, "machine", lambda: machine)
        assert modules.selfcheck._strict_timing() is True

    @pytest.mark.parametrize("machine", ["aarch64", "arm64", "armv7l", ""])
    def test_other_architectures_only_check_functionality(
        self, modules: Any, monkeypatch: pytest.MonkeyPatch, machine: str
    ) -> None:
        monkeypatch.setattr(modules.selfcheck.platform, "machine", lambda: machine)
        assert modules.selfcheck._strict_timing() is False

    @pytest.mark.parametrize(("value", "machine", "expected"), [("1", "aarch64", True), ("0", "x86_64", False)])
    def test_env_override(
        self, modules: Any, monkeypatch: pytest.MonkeyPatch, value: str, machine: str, expected: bool
    ) -> None:
        monkeypatch.setattr(modules.selfcheck.platform, "machine", lambda: machine)
        monkeypatch.setenv("NEKRO_BROWSER_SELFCHECK_STRICT_TIMING", value)
        assert modules.selfcheck._strict_timing() is expected


class TestTallPageVerdict:
    def test_strict_rejects_a_slow_run(self, modules: Any) -> None:
        ok, detail = modules.selfcheck._tall_page_verdict(8, True, 16.0, True, 8)
        assert not ok
        assert "15s" in detail

    def test_relaxed_accepts_a_slow_run_with_every_segment(self, modules: Any) -> None:
        ok, _ = modules.selfcheck._tall_page_verdict(8, True, 120.0, False, 8)
        assert ok

    def test_a_restart_at_launch_is_not_held_against_the_time_limit(self, modules: Any) -> None:
        """浏览器刚启动就被关掉、重来过一次：耗时里含了失败的那次启动，只查功能"""
        ok, detail = modules.selfcheck._tall_page_verdict(8, True, 24.0, True, 8, restarted=True)
        assert ok and "重来过一次" in detail
        ok, _ = modules.selfcheck._tall_page_verdict(7, True, 24.0, True, 8, restarted=True)
        assert not ok, "功能照样要截满"

    @pytest.mark.parametrize(("segments", "truncated"), [(7, True), (8, False)])
    def test_relaxed_still_checks_functionality(self, modules: Any, segments: int, truncated: bool) -> None:
        ok, _ = modules.selfcheck._tall_page_verdict(segments, truncated, 1.0, False, 8)
        assert not ok


class TestEmulatedBuild:
    """QEMU 下浏览器整体慢上一个数量级：放宽后的自检要照常截满长页，原生构建上的时限判据不能丢"""

    def test_every_relaxed_limit_exists_and_is_a_number(self, modules: Any) -> None:
        for module, names in (
            (modules.browser, modules.selfcheck._BROWSER_TIME_LIMITS),
            (modules.interact, modules.selfcheck._INTERACT_TIME_LIMITS),
        ):
            for name in names:
                assert isinstance(getattr(module, name), float), f"{module.__name__}.{name}"

    def test_every_watchdog_limit_is_in_the_relaxed_list(self, modules: Any) -> None:
        """看门狗时限要和它管着的各步时限一起放宽：会话层的看门狗常量、浏览器层看门狗依据的总截止都得在放宽列表里"""
        interact_watchdogs = {
            name
            for name, value in vars(modules.interact).items()
            if name.isupper() and name.endswith("_WATCHDOG") and isinstance(value, float)
        }
        assert interact_watchdogs >= {"STEP_WATCHDOG", "RESUME_WATCHDOG"}
        assert interact_watchdogs <= set(modules.selfcheck._INTERACT_TIME_LIMITS)
        browser_deadlines = {
            name
            for name, value in vars(modules.browser).items()
            if name.isupper() and name.endswith("_DEADLINE") and isinstance(value, float)
        }
        assert browser_deadlines <= set(modules.selfcheck._BROWSER_TIME_LIMITS)

    @pytest.mark.parametrize("relaxed", [False, True])
    def test_step_watchdog_covers_the_slowest_legal_step(self, modules: Any, relaxed: bool) -> None:
        """放宽前后，看门狗都不能比会话一步的最长合法耗时还短（开会话：导航 + 等空闲；提交：动作 + 等提交 + 等空闲）"""
        selfcheck = modules.selfcheck
        interact = modules.interact
        if relaxed:
            selfcheck._relax_time_limits(
                [(modules.browser, selfcheck._BROWSER_TIME_LIMITS), (interact, selfcheck._INTERACT_TIME_LIMITS)],
                selfcheck._RELAXED_TIME_FACTOR,
            )
        open_budget = interact.NAV_TIMEOUT + interact.IDLE_WAIT
        submit_budget = interact.ACTION_TIMEOUT + interact.SUBMIT_WAIT + interact.IDLE_WAIT
        assert interact.STEP_WATCHDOG >= open_budget
        assert interact.STEP_WATCHDOG >= submit_budget
        assert interact.RESUME_WATCHDOG >= interact.STEP_WATCHDOG

    def test_session_step_uses_the_relaxed_watchdog(self, modules: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """会话一步的看门狗在调用时读模块常量：放宽之后真正生效的是放宽后的时限"""
        selfcheck = modules.selfcheck
        interact = modules.interact
        armed: list[float] = []

        class _FakeWatchdog:
            fired = False

            def __init__(self, seconds: float) -> None:
                armed.append(seconds)

            def __enter__(self) -> "_FakeWatchdog":
                return self

            def __exit__(self, *_exc: Any) -> None:
                return None

        monkeypatch.setattr(modules.browser, "_Watchdog", _FakeWatchdog)
        native = interact.STEP_WATCHDOG
        selfcheck._relax_time_limits([(interact, selfcheck._INTERACT_TIME_LIMITS)], selfcheck._RELAXED_TIME_FACTOR)
        assert interact._run_watched(lambda: "ok", None) == "ok"
        assert armed == [pytest.approx(native * selfcheck._RELAXED_TIME_FACTOR)]

    def test_slow_emulation_without_relaxing_truncates_the_tall_page(
        self, modules: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """对照：不放宽时，慢 10 倍的长页截不满 8 段，功能判据也会失败"""
        segments, truncated, elapsed = _run_tall_page(modules, monkeypatch, _slowed(10))
        ok, _ = modules.selfcheck._tall_page_verdict(segments, truncated, elapsed, False, modules.browser.MAX_SEGMENTS)
        assert not ok

    @pytest.mark.parametrize("slowdown", [5, 10, 15])
    def test_slow_emulation_passes_once_relaxed(
        self, modules: Any, monkeypatch: pytest.MonkeyPatch, slowdown: int
    ) -> None:
        selfcheck = modules.selfcheck
        selfcheck._relax_time_limits(
            [(modules.browser, selfcheck._BROWSER_TIME_LIMITS), (modules.interact, selfcheck._INTERACT_TIME_LIMITS)],
            selfcheck._RELAXED_TIME_FACTOR,
        )
        segments, truncated, elapsed = _run_tall_page(modules, monkeypatch, _slowed(slowdown))
        assert elapsed > selfcheck._TALL_PAGE_LIMIT_SECONDS
        ok, detail = selfcheck._tall_page_verdict(segments, truncated, elapsed, False, modules.browser.MAX_SEGMENTS)
        assert ok, detail

    def test_native_speed_still_passes_the_strict_check(self, modules: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        segments, truncated, elapsed = _run_tall_page(modules, monkeypatch, _slowed(1))
        ok, detail = modules.selfcheck._tall_page_verdict(
            segments, truncated, elapsed, True, modules.browser.MAX_SEGMENTS
        )
        assert ok, detail

    def test_native_build_still_fails_a_performance_regression(
        self, modules: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """原生 x86_64 上照旧卡 15 秒：退回整页一次截完之类的性能回归要在构建期露馅"""
        segments, truncated, elapsed = _run_tall_page(modules, monkeypatch, _slowed(6))
        ok, _ = modules.selfcheck._tall_page_verdict(segments, truncated, elapsed, True, modules.browser.MAX_SEGMENTS)
        assert not ok


class TestMainRelaxesOnlyWhenEmulated:
    """`main()` 在非 x86_64 上放宽浏览器层各步时限，原生 x86_64 上不动"""

    class _Stop(Exception):
        pass

    def _run_main_until_serving(self, modules: Any, monkeypatch: pytest.MonkeyPatch, machine: str) -> None:
        monkeypatch.setattr(modules.selfcheck.platform, "machine", lambda: machine)

        def stop(directory: str) -> Any:
            raise self._Stop()

        monkeypatch.setattr(modules.selfcheck, "_serve", stop)
        with pytest.raises(self._Stop):
            modules.selfcheck.main()

    def test_emulated_build_relaxes_every_limit(self, modules: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        selfcheck = modules.selfcheck
        before = {
            (module.__name__, name): getattr(module, name)
            for module, names in (
                (modules.browser, selfcheck._BROWSER_TIME_LIMITS),
                (modules.interact, selfcheck._INTERACT_TIME_LIMITS),
            )
            for name in names
        }
        self._run_main_until_serving(modules, monkeypatch, "aarch64")
        for (module_name, name), value in before.items():
            current = getattr(sys.modules[module_name], name)
            assert current == pytest.approx(value * selfcheck._RELAXED_TIME_FACTOR), f"{module_name}.{name}"
        # 固定的落定等待给页面用，与 CPU 快慢无关，不放宽
        assert modules.browser.SETTLE_SECONDS == 1.0

    def test_native_build_keeps_the_limits(self, modules: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        deadline = modules.browser.SNAPSHOT_DEADLINE
        nav = modules.interact.NAV_TIMEOUT
        step_watchdog = modules.interact.STEP_WATCHDOG
        self._run_main_until_serving(modules, monkeypatch, "x86_64")
        assert modules.browser.SNAPSHOT_DEADLINE == deadline
        assert modules.interact.NAV_TIMEOUT == nav
        # 线上沙盒的看门狗要卡在 120 秒执行超时之内，原生构建不动它
        assert modules.interact.STEP_WATCHDOG == step_watchdog


class TestEmulatedLaunchFailure:
    """模拟架构上浏览器一启动就被关掉（公开 v0.4.8 的 arm64 构建）：一项都没跑成时跳过，不让构建失败"""

    class _Server:
        def shutdown(self) -> None:
            return None

        def server_close(self) -> None:
            return None

    def _run(self, modules: Any, monkeypatch: pytest.MonkeyPatch, machine: str, fail_after: int) -> int:
        selfcheck = modules.selfcheck
        monkeypatch.setenv("NEKRO_BROWSER_SELFCHECK", "1")
        monkeypatch.setattr(selfcheck.platform, "machine", lambda: machine)
        monkeypatch.setattr(selfcheck, "_REPORTED", [])
        monkeypatch.setattr(selfcheck, "_serve", lambda directory: (self._Server(), "http://127.0.0.1:1/index.html"))
        calls = {"n": 0}

        def snapshot(url: str, full_page: bool = False) -> Any:
            calls["n"] += 1
            if calls["n"] > fail_after:
                raise RuntimeError("浏览器出错：TargetClosedError")
            return types.SimpleNamespace(screenshots=["a.png"], title="自检页面", truncated=False)

        monkeypatch.setattr(modules.browser, "snapshot", snapshot)
        return selfcheck.main()

    def test_emulated_build_skips_when_the_browser_never_starts(
        self, modules: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._run(modules, monkeypatch, "aarch64", fail_after=0) == 0
        assert "[跳过]" in capsys.readouterr().out

    def test_native_build_still_fails_when_the_browser_never_starts(
        self, modules: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._run(modules, monkeypatch, "x86_64", fail_after=0) == 1

    def test_emulated_build_fails_once_the_browser_has_started(
        self, modules: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """首屏已经截成（浏览器起得来），后面再出错就是真问题"""
        assert self._run(modules, monkeypatch, "aarch64", fail_after=1) == 1
