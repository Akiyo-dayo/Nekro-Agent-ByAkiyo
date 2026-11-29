"""沙盒内模块 `nekro_browser` 的纯逻辑与浏览器层

这里不启动真浏览器：浏览器层用一组最小假对象替代 `_open_playwright()`，纯逻辑（策略、
图片、正文）跑真实代码。真浏览器由镜像构建期的 `python -m nekro_browser.selfcheck` 覆盖。

模块从 `sandbox/` 目录导入（镜像构建时 `COPY . /app`，`sys.path[0]` 就是 `/app`）。
"""

from __future__ import annotations

import importlib
import io
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
SANDBOX_DIR = REPO_ROOT / "sandbox"


@pytest.fixture()
def nekro_browser() -> Any:
    """把 `sandbox/` 插到 sys.path 最前面导入模块，结束后还原

    返回模块本身；相关的子模块通过 `importlib.import_module` 取，便于用例 monkeypatch。
    """
    sys.path.insert(0, str(SANDBOX_DIR))
    for name in [key for key in sys.modules if key == "nekro_browser" or key.startswith("nekro_browser.")]:
        del sys.modules[name]
    try:
        yield importlib.import_module("nekro_browser")
    finally:
        for name in [key for key in sys.modules if key == "nekro_browser" or key.startswith("nekro_browser.")]:
            del sys.modules[name]
        sys.path.remove(str(SANDBOX_DIR))


@pytest.fixture()
def policy(nekro_browser: Any) -> Any:
    return importlib.import_module("nekro_browser._policy")


@pytest.fixture()
def browser_layer(nekro_browser: Any) -> Any:
    return importlib.import_module("nekro_browser._browser")


@pytest.fixture()
def shared_root(tmp_path: Path, policy: Any, monkeypatch: pytest.MonkeyPatch) -> Path:
    """共享目录指到临时目录"""
    root = tmp_path / "shared"
    root.mkdir()
    monkeypatch.setattr(policy, "SHARED_ROOT", str(root))
    return root


@pytest.fixture()
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """假装沙盒已经装上网络隔离"""
    monkeypatch.setenv("NEKRO_SANDBOX_ISOLATED", "1")
    monkeypatch.delenv("NEKRO_BROWSER_SELFCHECK", raising=False)


# ---------------------------------------------------------------------------
# 导入行为
# ---------------------------------------------------------------------------


def test_importing_the_module_does_not_import_playwright(nekro_browser: Any) -> None:
    """`import nekro_browser` 本身不许把 playwright 拖进来，否则本机测不了"""
    assert "playwright" not in sys.modules
    assert nekro_browser.snapshot is not None


# ---------------------------------------------------------------------------
# 策略
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target",
    [
        "http://example.com/a",
        "https://example.com/a",
        "HTTPS://Example.COM/A",
        "Http://example.com",
    ],
)
def test_http_and_https_pass_through_unchanged(policy: Any, target: str) -> None:
    assert policy.resolve_target(target) == target


def test_a_regular_file_inside_the_shared_dir_is_allowed(policy: Any, shared_root: Path) -> None:
    page = shared_root / "index.html"
    page.write_text("<html></html>", encoding="utf-8")
    resolved = policy.resolve_target(page.as_uri())
    assert resolved.startswith("file://")
    assert os.path.realpath(page) in resolved


def test_a_dot_relative_path_inside_the_shared_dir_is_allowed(
    policy: Any,
    shared_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`./` 开头是沙盒里模型最常写的形式"""
    (shared_root / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.chdir(shared_root)
    resolved = policy.resolve_target("./index.html")
    assert resolved.startswith("file://")
    assert os.path.realpath(shared_root / "index.html") in resolved


def test_the_shared_dir_path_is_accepted_as_a_relative_looking_target(policy: Any, shared_root: Path) -> None:
    """`file://` 写法也要走同一套解析"""
    page = shared_root / "note.txt"
    page.write_text("hi", encoding="utf-8")
    assert policy.resolve_target(page.as_uri()).startswith("file://")


@pytest.mark.parametrize("target", ["/etc/passwd", "file:///etc/passwd"])
def test_files_outside_the_shared_dir_are_refused(policy: Any, shared_root: Path, target: str) -> None:
    with pytest.raises(policy.BrowserError):
        policy.resolve_target(target)


@pytest.mark.skipif(os.name == "nt", reason="Windows 上普通用户建不了符号链接，Linux CI 覆盖")
def test_a_symlink_pointing_outside_the_shared_dir_is_refused(policy: Any, shared_root: Path) -> None:
    link = shared_root / "escape.html"
    await_target = Path("/etc/passwd")
    if not await_target.exists():
        pytest.skip("没有 /etc/passwd 可以指")
    link.symlink_to(await_target)
    with pytest.raises(policy.BrowserError):
        policy.resolve_target(str(link))


@pytest.mark.parametrize(
    "target",
    [
        "data:text/html,<h1>x</h1>",
        "javascript:alert(1)",
        "chrome://settings",
        "about:blank",
        "ftp://example.com/x",
        "",
    ],
)
def test_other_schemes_are_refused(policy: Any, shared_root: Path, target: str) -> None:
    with pytest.raises(policy.BrowserError):
        policy.resolve_target(target)


@pytest.mark.parametrize("value", [None, "0", "", "true"])
def test_isolation_missing_or_off_refuses_to_start(
    policy: Any,
    monkeypatch: pytest.MonkeyPatch,
    value: Optional[str],
) -> None:
    monkeypatch.delenv("NEKRO_BROWSER_SELFCHECK", raising=False)
    if value is None:
        monkeypatch.delenv("NEKRO_SANDBOX_ISOLATED", raising=False)
    else:
        monkeypatch.setenv("NEKRO_SANDBOX_ISOLATED", value)
    with pytest.raises(policy.BrowserError, match="网络隔离"):
        policy.check_isolation()


def test_isolation_on_passes(policy: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEKRO_BROWSER_SELFCHECK", raising=False)
    monkeypatch.setenv("NEKRO_SANDBOX_ISOLATED", "1")
    assert policy.check_isolation() is None


def test_selfcheck_env_alone_passes(policy: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """构建期自检的容器没有隔离，只靠这个变量放行"""
    monkeypatch.delenv("NEKRO_SANDBOX_ISOLATED", raising=False)
    monkeypatch.setenv("NEKRO_BROWSER_SELFCHECK", "1")
    assert policy.check_isolation() is None


# ---------------------------------------------------------------------------
# 图片
# ---------------------------------------------------------------------------


def test_a_small_image_stays_png(browser_layer: Any) -> None:
    images = importlib.import_module("nekro_browser._images")
    img = Image.new("RGB", (320, 200), (10, 20, 30))
    data, extension = images.encode_for_output(img)
    assert extension == "png"
    assert data.startswith(b"\x89PNG")


def test_a_huge_noise_image_is_compressed_below_the_limit(browser_layer: Any) -> None:
    images = importlib.import_module("nekro_browser._images")
    img = Image.frombytes("RGB", (1280, 6400), os.urandom(1280 * 6400 * 3))
    data, extension = images.encode_for_output(img)
    assert extension == "jpg"
    assert len(data) <= images.MAX_IMAGE_BYTES


def test_split_segments_of_a_2000_pixel_page(browser_layer: Any) -> None:
    images = importlib.import_module("nekro_browser._images")
    img = Image.new("RGB", (1280, 2000), (200, 200, 200))
    segments, truncated = images.split_segments(img, 800, 8)
    assert len(segments) == 3
    assert [segment.height for segment in segments] == [800, 800, 400]
    assert truncated is False


def test_split_segments_truncates_a_10000_pixel_page(browser_layer: Any) -> None:
    images = importlib.import_module("nekro_browser._images")
    img = Image.new("RGB", (1280, 10000), (200, 200, 200))
    segments, truncated = images.split_segments(img, 800, 8)
    assert len(segments) == 8
    assert truncated is True


def test_build_gif_produces_a_valid_gif(browser_layer: Any) -> None:
    images = importlib.import_module("nekro_browser._images")
    frames = [Image.new("RGB", (960, 720), (index * 40 % 255, 20, 30)) for index in range(5)]
    data = images.build_gif(frames, fps=5, max_width=640)
    with Image.open(io.BytesIO(data)) as gif:
        assert gif.format == "GIF"
        assert gif.n_frames == 5
        assert gif.width <= 640


def test_build_gif_without_frames_raises(browser_layer: Any) -> None:
    images = importlib.import_module("nekro_browser._images")
    policy = importlib.import_module("nekro_browser._policy")
    with pytest.raises(policy.BrowserError):
        images.build_gif([], fps=8, max_width=640)


# ---------------------------------------------------------------------------
# 正文
# ---------------------------------------------------------------------------


def test_normalize_text_collapses_blank_lines_and_spaces(browser_layer: Any) -> None:
    text = importlib.import_module("nekro_browser._text")
    normalized, truncated = text.normalize_text("  第一行   有  空格 \n\n\n  \n第二行\t制表符\n\n")
    assert normalized == "第一行 有 空格\n\n第二行 制表符"
    assert truncated is False


def test_normalize_text_truncates_past_the_limit(browser_layer: Any) -> None:
    text = importlib.import_module("nekro_browser._text")
    normalized, truncated = text.normalize_text("a" * 50, limit=20)
    assert normalized == "a" * 20
    assert truncated is True


# ---------------------------------------------------------------------------
# 浏览器层：假对象
# ---------------------------------------------------------------------------


class _FakePage:
    """只实现浏览器层用到的方法"""

    def __init__(
        self,
        *,
        title: str = "示例页面",
        url: str = "https://example.com/final",
        text: str = "正文第一行\n正文第二行",
        scroll_height: int = 800,
        screenshot_size: Tuple[int, int] = (1280, 800),
        goto_error: Optional[Exception] = None,
        networkidle_timeout: bool = False,
        has_challenge: bool = False,
        has_overlay: bool = False,
        screenshot_error: Optional[Exception] = None,
        no_window_scroll: bool = False,
    ) -> None:
        self._title = title
        self.url = url
        self._text = text
        self._scroll_height = scroll_height
        self._screenshot_size = screenshot_size
        self._goto_error = goto_error
        self._networkidle_timeout = networkidle_timeout
        self._has_challenge = has_challenge
        self._has_overlay = has_overlay
        self._screenshot_error = screenshot_error
        self._no_window_scroll = no_window_scroll
        self.scroll_y = 0
        self.closed = False
        self.evaluated: List[str] = []
        self.screenshot_calls: List[Dict[str, Any]] = []
        # 每次截图换一种底色：Pillow 存 GIF 时会把**完全相同**的相邻帧合并掉，
        # 假页面若一直返回同一张图，帧数就永远只有 1
        self._frame_counter = 0
        self.visited: Optional[str] = None

    def goto(self, url: str, wait_until: str, timeout: float) -> None:
        if self._goto_error is not None:
            raise self._goto_error
        # 刻意不改 `url`：真实浏览器里 `page.url` 是跟随重定向之后的最终地址，
        # 假页面用构造参数把它定下来
        self.visited = url

    def wait_for_load_state(self, state: str, timeout: float) -> None:
        if self._networkidle_timeout:
            raise Exception(f"Timeout {timeout}ms exceeded while waiting for {state}")

    def title(self) -> str:
        return self._title

    def evaluate(self, script: str) -> Any:
        self.evaluated.append(script)
        scroll = re.fullmatch(r"window\.scrollTo\(\{top: (\d+), left: 0, behavior: 'instant'\}\)", script)
        if scroll:
            # 与真浏览器一样：最多滚到「页面高度 - 视口高度」；不随窗口滚动的页面停在 0
            limit = 0 if self._no_window_scroll else max(0, self._scroll_height - self._screenshot_size[1])
            self.scroll_y = min(int(scroll.group(1)), limit)
            return None
        if "scrollY" in script:
            return self.scroll_y
        # 找遮罩的脚本里也读 innerText（认登录浮层），要排在读正文前面判
        if "getComputedStyle" in script:
            return self._has_overlay
        if "innerText" in script:
            return self._text
        if "scrollHeight" in script:
            return self._scroll_height
        return None

    def query_selector(self, selector: str) -> Any:
        return object() if self._has_challenge and "challenges.cloudflare.com" in selector else None

    def screenshot(self, **kwargs: Any) -> bytes:
        self.screenshot_calls.append(kwargs)
        if self._screenshot_error is not None:
            raise self._screenshot_error
        # 真浏览器上整页截图在长页面要几十秒且不响应超时，浏览器层不许再用
        assert "full_page" not in kwargs and "clip" not in kwargs
        width, height = self._screenshot_size
        img = Image.new("RGB", (width, max(1, height)), (120, 140, 160 + self._frame_counter % 60))
        self._frame_counter += 1
        buffer = io.BytesIO()
        img.save(buffer, format="PNG")
        return buffer.getvalue()


class _FakeBrowser:
    def __init__(self, page: _FakePage) -> None:
        self._page = page
        self.contexts: List["_FakeContext"] = []
        self.closed = False
        self.chromium: _FakeChromium | None = None

    def new_context(self, **kwargs: Any) -> "_FakeContext":
        context = _FakeContext(self._page, kwargs)
        self.contexts.append(context)
        return context

    def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self, page: _FakePage, options: Dict[str, Any]) -> None:
        self._page = page
        self.options = options

    def new_page(self) -> _FakePage:
        return self._page


class _FakeChromium:
    def __init__(self, browser: _FakeBrowser) -> None:
        self._browser = browser
        self.launch_kwargs: Optional[Dict[str, Any]] = None
        browser.chromium = self

    def launch(self, **kwargs: Any) -> _FakeBrowser:
        self.launch_kwargs = kwargs
        return self._browser


class _FakePlaywright:
    def __init__(self, browser: _FakeBrowser) -> None:
        self.chromium = _FakeChromium(browser)


class _FakePlaywrightManager:
    def __init__(self, playwright: _FakePlaywright) -> None:
        self._playwright = playwright

    def __enter__(self) -> _FakePlaywright:
        return self._playwright

    def __exit__(self, *args: Any) -> None:
        return None


@pytest.fixture()
def fake_env(
    browser_layer: Any,
    shared_root: Path,
    isolated: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Dict[str, Any]:
    """把输出目录指到临时目录，并准备好装假 Playwright 的坑"""
    monkeypatch.setattr(browser_layer, "OUTPUT_DIR", str(shared_root / "browser"))
    # 用例不需要真的等节拍
    monkeypatch.setattr(browser_layer.time, "sleep", lambda _seconds: None)
    return {"browser_layer": browser_layer, "shared_root": shared_root, "tmp_path": tmp_path}


def _install_fake(browser_layer: Any, monkeypatch: pytest.MonkeyPatch, page: _FakePage) -> _FakeBrowser:
    browser = _FakeBrowser(page)
    manager = _FakePlaywrightManager(_FakePlaywright(browser))
    monkeypatch.setattr(browser_layer, "_open_playwright", lambda: manager)
    return browser


class TargetClosedError(Exception):
    """与 Playwright 的异常同名：模块按类型名认，不导入 playwright"""


_CLOSED = (
    "Page.goto: Target page, context or browser has been closed\n"
    "Browser logs:\n"
    "<launching> chrome-headless-shell --headless\n"
    "[pid=123][err] fatal"
)


def _install_sequence(
    browser_layer: Any, monkeypatch: pytest.MonkeyPatch, pages: List[_FakePage]
) -> List[_FakeBrowser]:
    """每起一次 Playwright 依次交出一张假页面；返回实际起过的假浏览器"""
    queue = list(pages)
    launched: List[_FakeBrowser] = []

    def _open() -> _FakePlaywrightManager:
        browser = _FakeBrowser(queue.pop(0))
        launched.append(browser)
        return _FakePlaywrightManager(_FakePlaywright(browser))

    monkeypatch.setattr(browser_layer, "_open_playwright", _open)
    return launched


def _start_warnings(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "nekro_browser" and record.levelno == logging.WARNING
    ]


def test_snapshot_restarts_once_when_the_browser_closes_before_the_first_page(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """实测：构建自检的长页快照 9 秒时报 TargetClosedError，重跑就过。多步会话早就重来一次，快照也一样"""
    layer = fake_env["browser_layer"]
    launched = _install_sequence(layer, monkeypatch, [_FakePage(goto_error=TargetClosedError(_CLOSED)), _FakePage()])
    before = layer.start_retries

    with caplog.at_level(logging.WARNING, logger="nekro_browser"):
        result = layer.snapshot("https://example.com")

    assert len(launched) == 2 and all(browser.closed for browser in launched)
    assert len(result.screenshots) == 1
    assert layer.start_retries == before + 1
    warnings = _start_warnings(caplog)
    assert len(warnings) == 1 and "TargetClosedError" in warnings[0] and "Browser logs" in warnings[0]


def test_snapshot_reports_a_browser_that_keeps_closing_after_one_restart(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = fake_env["browser_layer"]
    closing = [_FakePage(goto_error=TargetClosedError(_CLOSED)) for _ in range(2)]
    launched = _install_sequence(layer, monkeypatch, [*closing, _FakePage()])

    with pytest.raises(layer.BrowserError, match="TargetClosedError"):
        layer.snapshot("https://example.com")

    assert len(launched) == 2


def test_snapshot_is_not_restarted_once_the_page_has_opened(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一页打开之后才关掉的（页面崩了之类）不重来：再开一遍多半还是崩，白白多花一倍时间"""
    layer = fake_env["browser_layer"]
    launched = _install_sequence(
        layer, monkeypatch, [_FakePage(screenshot_error=TargetClosedError(_CLOSED)), _FakePage()]
    )

    with pytest.raises(layer.BrowserError, match="TargetClosedError"):
        layer.snapshot("https://example.com")

    assert len(launched) == 1


def test_record_gif_restarts_once_when_the_browser_closes_before_the_first_page(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = fake_env["browser_layer"]
    launched = _install_sequence(layer, monkeypatch, [_FakePage(goto_error=TargetClosedError(_CLOSED)), _FakePage()])

    path = layer.record_gif("https://example.com", seconds=1, fps=2)

    assert len(launched) == 2 and os.path.exists(path)


def test_snapshot_first_screen(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage()
    browser = _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com")

    assert len(result.screenshots) == 1
    assert result.title == "示例页面"
    assert result.final_url == "https://example.com/final"
    assert result.text == "正文第一行\n正文第二行"
    assert Path(result.screenshots[0]).is_file()
    assert Path(result.screenshots[0]).parent == Path(layer.OUTPUT_DIR)
    assert result.truncated is False
    # 每次调用都要把浏览器关掉
    assert browser.closed is True
    # 启动参数里不许出现无头 UA
    assert "HeadlessChrome" not in layer.DESKTOP_UA
    assert page.screenshot_calls[0]["type"] == "png"
    # 上下文按设计来：不授权限、不下载、挡住 service worker
    context_options = browser.contexts[0].options
    assert context_options["accept_downloads"] is False
    assert context_options["service_workers"] == "block"
    assert "permissions" not in context_options
    assert browser.chromium.launch_kwargs["args"] == ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]


@pytest.mark.parametrize(
    ("scroll_height", "expected_segments", "expected_truncated"),
    [(3000, 4, False), (12000, 8, True)],
)
def test_snapshot_full_page(
    fake_env: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    scroll_height: int,
    expected_segments: int,
    expected_truncated: bool,
) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage(scroll_height=scroll_height)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com", full_page=True)

    assert len(result.screenshots) == expected_segments
    assert result.truncated is expected_truncated
    assert result.summary().count(str(Path(layer.OUTPUT_DIR))) == expected_segments
    # 逐屏截：每段一张视口截图
    assert len(page.screenshot_calls) == expected_segments
    # 各段拼起来正好是页面（或段数上限）的高度：最后一屏滚不满时要裁掉重复的部分
    heights = [Image.open(path).size[1] for path in result.screenshots]
    assert sum(heights) == min(scroll_height, layer.SEGMENT_HEIGHT * layer.MAX_SEGMENTS)
    # 截完滚回顶部
    assert page.scroll_y == 0


def test_full_page_stops_when_the_page_does_not_scroll(
    fake_env: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正文在内部滚动容器里时窗口滚不动：截一段就停，并如实提示"""
    layer = fake_env["browser_layer"]
    page = _FakePage(scroll_height=3000, no_window_scroll=True)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com", full_page=True)

    assert len(result.screenshots) == 1
    assert any("不随窗口滚动" in note for note in result.notes)


def test_full_page_keeps_what_it_got_when_time_runs_out(
    fake_env: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """时间用完时交回已经截到的段，不整个报超时"""
    layer = fake_env["browser_layer"]
    page = _FakePage(scroll_height=6000)
    _install_fake(layer, monkeypatch, page)
    real_remaining = layer._remaining

    def remaining_after_two_shots(deadline: float) -> float:
        # 前两段截完之后宣布到点
        return 0.0 if len(page.screenshot_calls) >= 2 else real_remaining(deadline)

    monkeypatch.setattr(layer, "_remaining", remaining_after_two_shots)

    result = layer.snapshot("https://example.com", full_page=True)

    assert len(result.screenshots) == 2
    assert any("时间不够" in note for note in result.notes)


def test_timeout_error_reports_the_real_elapsed_seconds(
    fake_env: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """截图过程中不响应超时：报错要写实际用掉的秒数，不能写上限"""
    layer = fake_env["browser_layer"]
    page = _FakePage(goto_error=Exception("Timeout 15000ms exceeded"))
    _install_fake(layer, monkeypatch, page)
    clock = iter([100.0, 159.0])
    monkeypatch.setattr(layer.time, "monotonic", lambda: next(clock, 159.0))

    with pytest.raises(layer.BrowserError) as raised:
        layer.snapshot("https://example.com")

    assert "用了 59 秒" in str(raised.value)


def test_networkidle_timeout_is_not_a_failure(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage(networkidle_timeout=True)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com")

    assert len(result.screenshots) == 1
    assert any("没有完全加载完" in note for note in result.notes)


def test_goto_dns_failure_becomes_a_chinese_browser_error(
    fake_env: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage(goto_error=Exception("net::ERR_NAME_NOT_RESOLVED at https://x"))
    browser = _install_fake(layer, monkeypatch, page)

    with pytest.raises(layer.BrowserError) as raised:
        layer.snapshot("https://x")

    message = str(raised.value)
    assert "找不到这个网址的域名" in message
    assert "Traceback" not in message
    assert browser.closed is True, "失败路径也必须关掉浏览器"


def test_login_url_is_noted(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage(url="https://example.com/login")
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com/")

    assert result.final_url == "https://example.com/login"
    assert any("需要登录" in note for note in result.notes)


def test_challenge_iframe_is_noted(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Cloudflare 这类人机验证会藏在一个 iframe 里"""
    layer = fake_env["browser_layer"]
    page = _FakePage(has_challenge=True)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com")

    assert any("需要登录" in note for note in result.notes)


def test_overlay_is_noted(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage(has_overlay=True)
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com")

    assert any("弹窗" in note for note in result.notes)


def test_login_overlay_is_called_out_as_not_a_login_wall(
    fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """没登录的访客常被弹登录浮层：提示要说清不代表内容要登录，免得模型以为「没有登录态、做不了」"""
    layer = fake_env["browser_layer"]
    page = _FakePage(has_overlay="login")
    _install_fake(layer, monkeypatch, page)

    result = layer.snapshot("https://example.com")

    assert layer.LOGIN_OVERLAY_NOTE in result.notes
    assert "不代表内容要登录" in layer.LOGIN_OVERLAY_NOTE
    assert "页面上可能有弹窗或遮罩挡住内容" not in result.notes


def test_overlay_check_ignores_layout_parts(fake_env: Dict[str, Any]) -> None:
    """实测 B 站视频页报了「可能有弹窗或遮罩」：很高的 sticky 侧栏按整块面积算超过 30%。

    判定脚本本身在真浏览器里对过 12 种页面（sticky 侧栏、只露一截的 fixed、点得穿的装饰层、整页容器、
    登录框、cookie 横幅等）；这里钉住几条关键口径，免得改回去
    """
    script = fake_env["browser_layer"]._FIND_OVERLAY
    assert "position !== 'fixed'" in script and "sticky" not in script, "sticky 是版面，不是浮层"
    assert "getBoundingClientRect" in script and "offsetWidth" not in script, "面积按露在视口里的部分算"
    assert "pointerEvents === 'none'" in script, "点得穿又没有字的装饰层不算"
    assert "text.length > 4000" in script, "把整页内容包在里面的容器不算"


def test_browser_is_closed_even_when_screenshot_fails(
    fake_env: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage(screenshot_error=Exception("Executable doesn't exist at /opt/playwright-browsers"))
    browser = _install_fake(layer, monkeypatch, page)

    with pytest.raises(layer.BrowserError) as raised:
        layer.snapshot("https://example.com")

    assert "没有装浏览器" in str(raised.value)
    assert browser.closed is True


def test_record_gif_takes_four_frames(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage(screenshot_size=(640, 480))
    browser = _install_fake(layer, monkeypatch, page)

    path = layer.record_gif("https://example.com", seconds=1, fps=4)

    assert Path(path).is_file()
    assert Path(path).parent == Path(layer.OUTPUT_DIR)
    assert len(page.screenshot_calls) == 4
    with Image.open(path) as gif:
        assert gif.n_frames == 4
    assert browser.closed is True


def test_record_gif_clamps_seconds_and_fps(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage(screenshot_size=(640, 480))
    _install_fake(layer, monkeypatch, page)

    path = layer.record_gif("https://example.com", seconds=100, fps=100)

    assert len(page.screenshot_calls) == layer.GIF_MAX_FRAMES
    with Image.open(path) as gif:
        assert gif.n_frames == layer.GIF_MAX_FRAMES


def test_summary_does_not_contain_the_page_text(fake_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    layer = fake_env["browser_layer"]
    page = _FakePage(text="秘密正文内容")
    _install_fake(layer, monkeypatch, page)

    summary = layer.snapshot("https://example.com").summary()

    assert "秘密正文内容" not in summary
    assert "标题：" in summary
    assert "最终地址：" in summary


def test_summary_tells_the_model_to_look_at_the_screenshot(
    fake_env: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实测时模型被问颜色直接拿正文答：截图路径后面要紧跟一句「先看图」"""
    layer = fake_env["browser_layer"]
    _install_fake(layer, monkeypatch, _FakePage())

    result = layer.snapshot("https://example.com")
    lines = result.summary().splitlines()

    hint_index = lines.index(layer.SCREENSHOT_HINT)
    # 紧跟在最后一个截图路径后面
    assert lines[hint_index - 1].strip() == result.screenshots[-1]
    # 模块不知道部署用哪个看图方法，两个名字都要有
    assert "look_at_screenshot" in layer.SCREENSHOT_HINT
    assert "describe_screenshot" in layer.SCREENSHOT_HINT
    assert "颜色" in layer.SCREENSHOT_HINT


def test_summary_has_no_screenshot_hint_without_screenshots(fake_env: Dict[str, Any]) -> None:
    layer = fake_env["browser_layer"]
    snapshot = layer.PageSnapshot(
        title="t",
        final_url="https://example.com/",
        text="",
        text_truncated=False,
        screenshots=[],
        truncated=False,
        notes=[],
    )

    assert layer.SCREENSHOT_HINT not in snapshot.summary()
