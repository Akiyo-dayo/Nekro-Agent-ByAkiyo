"""多步交互：点击、输入、选择、翻页，以及经宿主放行后的提交

要点：

- **跨轮状态**：每次沙盒执行都是一个新容器，浏览器活不过一次执行。会话状态存在
  `/app/shared/browser/session/state.json`：当前地址、cookie 与 localStorage（`storage_state`）、
  滚动位置，以及「本页上做过的操作」（只记到上一次跳转为止）。下一次执行 `resume_session()`
  打开同一个地址、重放这几步，回到上次的样子。跳转会清空这份记录，所以重放的步数有上限、
  不会随会话变长。
- **写请求一律拦下**：所有非 GET/HEAD/OPTIONS 的请求在浏览器里就被拦掉（表单提交、XHR、
  `sendBeacon` 都算），只有经宿主确认的那一次 `submit()` 期间，才放行发往目标网站的写请求。
  所以重放不会把提交重做一遍，没确认的「提交」也发不出去。
- **元素编号**：`look()` 把视口里可交互的元素编号，在截图上画框标号；模型按编号操作。
  拿不到元素（画布、iframe）时用 `look(grid=True)` 的网格坐标。
- **提交要宿主放行**：`prepare_submit()` 把字段与目标地址写进 `pending_submit.json`；`submit()`
  重新算一遍要提交的内容，与写下的那份摘要一致，并由宿主放行之后才点下去。宿主读这个文件核对：
  用户明确要求提交他发来的那个网站时直接放行，否则要 `request_submit_confirmation()` 发给发起人、
  等他回复一次性确认码，核销一次就作废。

边界与 `check_isolation` 相同：这些检查防的是误用，不防恶意代码——沙盒里的代码本来就能直接调
Playwright 绕开本模块。真正的出站边界仍是宿主的 iptables；确认码只由宿主判，沙盒伪造不了。
"""

import atexit
import functools
import importlib
import io
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, TypeVar
from urllib.parse import urldefrag, urlparse

from PIL import Image, ImageDraw, ImageFont

from . import _browser
from . import _interact_js as js
from ._policy import BrowserError, check_isolation
from ._rules import (
    GRID_CELL,
    KIND_CHECK,
    KIND_INPUT,
    KIND_NAMES,
    KIND_SELECT,
    KIND_SUBMIT,
    REFUSED_KINDS,
    classify,
    grid_label,
    grid_point,
    plan_digest,
    refuse_if_forbidden,
    require_http,
    require_submit_target,
    site_of,
)
from ._text import normalize_text

MAX_MARKS = 60
# 一次执行（一段代码）里最多做几步：再多就该先看一眼结果
MAX_ACTIONS_PER_RUN = 15
MAX_LOOKS_PER_RUN = 6
# 一个会话总共最多做几步
MAX_ACTIONS_PER_SESSION = 80
# 同一页上最多攒几步要重放的操作
MAX_REPLAY = 40
MAX_SUBMITS_PER_SESSION = 3
# 两步之间至少隔多久：对网站客气一点，也给页面脚本留出反应时间
ACTION_MIN_INTERVAL = 0.5
ACTION_TIMEOUT = 8.0
NAV_TIMEOUT = 15.0
IDLE_WAIT = 5.0
SETTLE_MS = 600
REPLAY_SETTLE_MS = 200
SUBMIT_WAIT = 10.0
# 与宿主清理共享目录的 30 分钟一致
SESSION_TTL = 30 * 60
SCROLL_STEP = 700
MAX_TEXT_VALUE = 2000
STATE_VERSION = 1
# 会话的一步（包括开会话、恢复会话）最多做多久：正常最慢的是提交，约 50 秒。
# 到点还没完，多半是页面脚本卡住了浏览器的主线程，看门狗强杀浏览器（见 `_browser._Watchdog`）
STEP_WATCHDOG = 75.0
# 恢复会话要重放本页的操作（最多 MAX_REPLAY 步），给得宽一些；仍在沙盒默认的 120 秒执行超时之内
RESUME_WATCHDOG = 100.0
# 非原生架构的构建期自检会把上面的各步时限连同这两个看门狗一起放宽（见 `selfcheck._INTERACT_TIME_LIMITS`）；
# 新加看门狗类常量时要一并列进去，否则放宽后的合法耗时会被看门狗截断
# 开会话 / 恢复会话时「起浏览器 + 打开第一页」最多做几次：浏览器刚起来就被关掉（TargetClosedError）时重来一次
START_ATTEMPTS = 2

_LOGGER = logging.getLogger("nekro_browser")

# 恢复会话时滚回记下的位置：显式 instant，不跟页面 CSS 的平滑滚动，免得滚到一半就开始点
_SCROLL_TO_INSTANT = "(y) => window.scrollTo({top: y, left: 0, behavior: 'instant'})"

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_ALLOWED_KEYS = frozenset(
    {
        "Enter",
        "Tab",
        "Shift+Tab",
        "Escape",
        "Space",
        "Backspace",
        "Delete",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "PageUp",
        "PageDown",
        "Home",
        "End",
    },
)
# 这几种元素上能比较文字，确认「编号还是那个元素」；输入框、下拉框的文字会随填写变化
_TEXTUAL_KINDS = frozenset({"link", "button", "search", "submit"})

STATE_FILE = "state.json"
PENDING_FILE = "pending_submit.json"

# 本次执行（本进程）里的计数；每次沙盒执行都是新进程，自然清零
_run: dict[str, float] = {"actions": 0, "looks": 0, "last_action": 0.0}
_active: "Session | None" = None
_atexit_registered = False
# 看门狗只套最外层的一步：submit() 里调 look() 不再另起一个。`dog` 是正在计时的那只，
# 启动重试要看它出没出过手：是它杀的浏览器就不重试
_watching: dict[str, Any] = {"depth": 0, "dog": None}

_T = TypeVar("_T")


def session_dir() -> str:
    return os.path.join(_browser.OUTPUT_DIR, "session")


def _path(name: str) -> str:
    return os.path.join(session_dir(), name)


def _read_json(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = f"{path}.tmp"
    with open(temp, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False)
    os.replace(temp, path)


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _discard_files() -> None:
    _remove(_path(STATE_FILE))
    _remove(_path(PENDING_FILE))


def _host_consume(digest: str) -> None:
    """请宿主放行这份提交（按发起人的明示请求直接放行，或核销已确认的确认码）；不放行时宿主报错，这次执行随之结束

    `api_caller` 是宿主每次执行时下发进 `/app` 的回调模块，模型代码开头的
    `from api_caller import *` 用的就是它。插件没开时没有这个方法，提交直接被拒。
    """
    try:
        caller = importlib.import_module("api_caller")
    except ImportError:
        raise BrowserError("当前环境连不上宿主，没法核对用户的确认，不能提交") from None
    consume = getattr(caller, "consume_browser_submit", None)
    if consume is None:
        raise BrowserError("网页浏览插件没有开放提交确认，不能提交")
    consume(digest)


def _same_page(left: str, right: str) -> bool:
    return urldefrag(left or "")[0] == urldefrag(right or "")[0]


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _font(size: int) -> Any:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        # Pillow 10.1 以前的默认字体不能调大小
        return ImageFont.load_default()


def _brief(described: Any) -> dict[str, str] | None:
    """记进重放记录的落点 / 焦点描述：恢复时拿它核对「还是不是那个元素」"""
    if not isinstance(described, dict):
        return None
    return {
        "tag": str(described.get("tag") or ""),
        "type": str(described.get("type") or ""),
        "kind": classify(described),
        "selector": str(described.get("selector") or ""),
    }


def _run_watched(step: Callable[[], _T], owner: "Session | None", seconds: float | None = None) -> _T:
    """套上看门狗做一步：到点（默认 `STEP_WATCHDOG`）还没做完就强杀浏览器，结束会话，报人话

    `owner` 是这一步所属的会话；开会话、恢复会话时还没有会话对象，结束的是当前活动的那个。
    """
    if _watching["depth"]:
        return step()
    started = time.monotonic()
    watchdog = _browser._Watchdog(STEP_WATCHDOG if seconds is None else seconds)
    _watching["depth"] += 1
    _watching["dog"] = watchdog
    try:
        with watchdog:
            try:
                result = step()
            except Exception:
                if not watchdog.fired:
                    raise
                _stop(owner)
                raise _browser._hang_error(started) from None
    finally:
        _watching["depth"] -= 1
        _watching["dog"] = None
    if watchdog.fired:
        # 这一步自己收住了（例如提交后的收尾），但浏览器已经被关掉，会话不能再用
        _stop(owner)
    return result


def _stop(owner: "Session | None") -> None:
    if owner is not None:
        owner._shutdown()
    else:
        _shutdown_active()


def _watched(method: Callable[..., _T]) -> Callable[..., _T]:
    """给模型用的会话方法都套上看门狗"""

    @functools.wraps(method)
    def wrapper(self: "Session", *args: Any, **kwargs: Any) -> _T:
        return _run_watched(lambda: method(self, *args, **kwargs), self)

    return wrapper


@dataclass(frozen=True)
class Mark:
    """截图上的一个编号框

    Attributes:
        number: 编号（从 1 开始）
        kind: 元素种类（`_rules.KIND_*`）
        label: 元素上的文字（外部内容）
        box: 视口坐标 (x, y, 宽, 高)
    """

    number: int
    kind: str
    label: str
    box: tuple[int, int, int, int]

    def line(self) -> str:
        return f"[{self.number}] {KIND_NAMES.get(self.kind, self.kind)} {self.label}".rstrip()


@dataclass(frozen=True)
class PageView:
    """一次 `look()` 的结果

    Attributes:
        title: 页面标题（外部内容）
        url: 当前地址（外部内容）
        text: 可见正文，已截断（外部内容，交给 `view_str_content`）
        text_truncated: 正文是否被截断
        screenshot: 画好编号框（或网格）的首屏截图路径
        marks: 编号清单；编号只对这张截图有效
        grid: 截图上是否画了网格
        notes: 给模型的提示（拦下的写请求、取消的下载、页面有密码框等）
    """

    title: str
    url: str
    text: str
    text_truncated: bool
    screenshot: str
    marks: list[Mark]
    grid: bool
    notes: list[str]

    def marks_text(self) -> str:
        """编号清单，一行一个（元素文字是外部内容，交给 `view_str_content` 看）"""
        return (
            "\n".join(mark.line() for mark in self.marks)
            or "（这一屏没有找到可操作的元素，可以 look(grid=True) 用网格）"
        )

    def summary(self) -> str:
        """几行纯文本：截图路径、编号个数、提示，不含标题、正文与元素文字"""
        lines = [
            f"截图：{self.screenshot or '没有（原因见提示）'}",
            f"编号：{len(self.marks)} 个{'，画了网格' if self.grid else ''}",
        ]
        if self.notes:
            lines.append("提示：")
            lines.extend(f"  {note}" for note in self.notes)
        return "\n".join(lines)


@dataclass(frozen=True)
class SubmitPlan:
    """`prepare_submit()` 算出的要提交的内容；宿主会把它发给用户确认"""

    page_url: str
    target: str
    method: str
    kind: str
    trigger_label: str
    fields: list[dict[str, str]]
    digest: str

    def summary(self) -> str:
        visible = [field for field in self.fields if field.get("type") != "hidden"]
        hidden = len(self.fields) - len(visible)
        lines = [f"提交到：{self.target}（{self.method}）", f"字段：{len(visible)} 个"]
        lines.extend(
            f"  {_clip(field.get('label') or field.get('name', ''), 30)}：{_clip(field.get('value', ''), 40)}"
            for field in visible
        )
        if hidden:
            lines.append(f"  另有不显示的字段 {hidden} 个")
        return "\n".join(lines)


class Session:
    """一个跨多次执行的浏览器会话；用 `open_session()` / `resume_session()` 取得，不要直接构造"""

    def __init__(self, manager: Any, browser: Any, context: Any) -> None:
        self._manager = manager
        self._browser = browser
        self._context = context
        self._page: Any = None
        self._state: dict[str, Any] = {}
        self._submit_site = ""
        self._blocked_writes: list[str] = []
        self._sent_writes: list[str] = []
        self._events: list[str] = []
        self._popups: list[Any] = []
        self._closed = False

    # ------------------------------------------------------------------
    # 浏览器事件
    # ------------------------------------------------------------------

    def _guard(self, route: Any) -> None:
        """所有请求都过这里：读请求放行，写请求只在确认过的提交期间、发往目标网站时放行"""
        try:
            request = route.request
            method = str(request.method or "GET").upper()
            url = str(request.url or "")
            host = urlparse(url).hostname or "?"
            if method in _READ_METHODS:
                route.continue_()
                return
            if self._submit_site and site_of(url) == self._submit_site:
                self._sent_writes.append(f"{method} {host}")
                route.continue_()
                return
            self._blocked_writes.append(f"{method} {host}")
            route.abort("blockedbyclient")
        except Exception:
            # 判不了就拦：放行一个判不清的请求比多拦一个更糟
            try:
                route.abort("blockedbyclient")
            except Exception:
                pass

    def _on_popup(self, page: Any) -> None:
        self._popups.append(page)

    def _on_download(self, download: Any) -> None:
        self._events.append("页面想下载文件，已取消：不下载文件")
        try:
            download.cancel()
        except Exception:
            pass

    def _on_dialog(self, dialog: Any) -> None:
        # 离开页面的确认（beforeunload）点「离开」：点取消等于替模型决定留在本页，goto()、back()、
        # 点链接都会被取消。离开页面不会把任何内容交给网站，也不替用户同意什么
        if str(getattr(dialog, "type", "") or "") == "beforeunload":
            self._events.append("页面提示离开会丢掉没保存的内容，已离开（离开页面不会提交任何内容）")
            try:
                dialog.accept()
            except Exception:
                pass
            return
        # 其余对话框一律点「取消」：confirm() 点取消就是不同意，不会替用户做决定
        self._events.append("页面弹出了一个对话框，已自动点取消")
        try:
            dialog.dismiss()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    @property
    def _live_page(self) -> Any:
        if self._closed or self._page is None:
            raise BrowserError("这个浏览器会话已经结束了：请 open_session(url) 重新打开")
        return self._page

    def _wait_idle(self, seconds: float) -> None:
        try:
            self._live_page.wait_for_load_state("networkidle", timeout=seconds * 1000)
        except Exception:
            # 等不到网络空闲不算失败
            pass

    def _drain_popups(self) -> None:
        """链接在新标签页打开时，关掉新标签页，改在当前页打开它的地址"""
        popups, self._popups = self._popups, []
        for popup in popups:
            url = ""
            try:
                popup.wait_for_load_state("domcontentloaded", timeout=3000)
                url = str(popup.url or "")
            except Exception:
                pass
            try:
                popup.close()
            except Exception:
                pass
            if url.lower().startswith(("http://", "https://")):
                self._events.append("链接想在新标签页打开，已改在当前页打开")
                page = self._live_page
                started = time.monotonic()
                try:
                    page.goto(url, wait_until="load", timeout=NAV_TIMEOUT * 1000)
                except Exception as exc:
                    reason = _browser._map_error(exc, started + NAV_TIMEOUT, started)
                    raise BrowserError(f"链接要在新标签页打开，改在当前页打开时失败了：{reason}") from None

    def _settle(self, before_url: str) -> bool:
        """一步做完后等页面稳定；返回这一步是否跳到了别的页面"""
        page = self._live_page
        try:
            page.wait_for_load_state("load", timeout=IDLE_WAIT * 1000)
        except Exception:
            pass
        page.wait_for_timeout(SETTLE_MS)
        self._drain_popups()
        url = str(page.url or "")
        if not url.lower().startswith(("http://", "https://")):
            raise BrowserError("页面跳到了一个不支持的地址（不是 http(s)）：请 back() 或重新 goto(url)")
        return not _same_page(url, before_url)

    def _spend(self) -> None:
        """记一步，并检查频率上限"""
        if _run["actions"] >= MAX_ACTIONS_PER_RUN:
            raise BrowserError(
                f"这一段代码里已经做了 {MAX_ACTIONS_PER_RUN} 步：先 look() 看看结果，下一段代码再 resume_session() 继续",
            )
        if int(self._state.get("actions", 0)) >= MAX_ACTIONS_PER_SESSION:
            raise BrowserError(
                f"这个会话已经做了 {MAX_ACTIONS_PER_SESSION} 步，到上限了：请如实告诉用户，需要的话 close() 之后重新开始",
            )
        wait = ACTION_MIN_INTERVAL - (time.monotonic() - _run["last_action"])
        if wait > 0:
            self._live_page.wait_for_timeout(wait * 1000)
        _run["actions"] += 1
        _run["last_action"] = time.monotonic()
        self._state["actions"] = int(self._state.get("actions", 0)) + 1

    def _perform(self, entry: dict[str, Any]) -> None:
        """真正做一步；`_do` 与恢复会话时的重放共用"""
        page = self._live_page
        op = entry.get("op")
        timeout = ACTION_TIMEOUT * 1000
        if op == "click":
            page.locator(entry["selector"]).first.click(timeout=timeout)
        elif op == "type":
            page.locator(entry["selector"]).first.fill(entry["value"], timeout=timeout)
        elif op == "select":
            locator = page.locator(entry["selector"]).first
            try:
                locator.select_option(label=entry["value"], timeout=timeout)
            except Exception:
                locator.select_option(value=entry["value"], timeout=timeout)
        elif op == "check":
            page.locator(entry["selector"]).first.set_checked(bool(entry["value"]), timeout=timeout)
        elif op == "click_at":
            page.mouse.click(int(entry["x"]), int(entry["y"]))
        elif op == "keys":
            page.keyboard.type(entry["value"])
        elif op == "press":
            page.keyboard.press(entry["value"])
        else:
            raise BrowserError("会话记录里有不认识的操作，请 open_session(url) 重新开始")

    def _do(self, entry: dict[str, Any]) -> None:
        """做一步页面内操作，并把它记进本页的重放记录"""
        log = self._state.setdefault("log", [])
        if len(log) >= MAX_REPLAY:
            raise BrowserError(
                f"同一页上已经做了 {MAX_REPLAY} 步，再多下一轮就恢复不过来了：请先提交或换一页，或者 close() 后重新开始",
            )
        self._spend()
        before = str(self._live_page.url or "")
        # 记下做这一步时页面滚在哪：网格点击用的是视口坐标，恢复时要先滚回同一个位置再点
        scroll_y = self._scroll_y()
        if scroll_y is not None:
            entry = {**entry, "sy": scroll_y}
        try:
            self._perform(entry)
        except BrowserError:
            raise
        except Exception as exc:
            raise _action_error(exc) from None
        if self._settle(before):
            self._reset_page_log()
        else:
            log.append(entry)
        self._save()

    def _scroll_y(self) -> int | None:
        try:
            return int(self._live_page.evaluate(js.READ_SCROLL_Y) or 0)
        except BrowserError:
            raise
        except Exception:
            return None

    def _replay(self, entry: dict[str, Any]) -> None:
        """恢复会话时重做一步：先滚回当时的位置；网格操作再核对落点与焦点，对不上就报错，不在别处乱点

        首次执行时 `click_cell` / `type_cell` 做过的检查（禁止的种类、提交类按钮、焦点在不在输入框上）
        这里照样再做一遍：重放时页面可能已经变了。
        """
        page = self._live_page
        op = entry.get("op")
        scroll_y = entry.get("sy")
        if isinstance(scroll_y, int) and not isinstance(scroll_y, bool):
            page.evaluate(_SCROLL_TO_INSTANT, scroll_y)
            if op in ("click_at", "keys"):
                # 按坐标点之前让滚动带出来的布局（吸顶栏、懒加载）先稳一下
                page.wait_for_timeout(REPLAY_SETTLE_MS)
        if op == "click_at":
            described = page.evaluate(js.AT_POINT, [int(entry["x"]), int(entry["y"])])
            kind = classify(described) if isinstance(described, dict) else "button"
            refuse_if_forbidden(kind, "网格点击的位置")
            if kind == KIND_SUBMIT:
                raise BrowserError("网格点击的位置上现在是提交类按钮")
            if "at" in entry and _brief(described) != entry["at"]:
                raise BrowserError("网格点击的位置上换了一个元素")
        elif op == "keys":
            focused = page.evaluate(js.FOCUSED)
            kind = classify(focused) if isinstance(focused, dict) else ""
            refuse_if_forbidden(kind, "当前焦点")
            if kind != KIND_INPUT:
                raise BrowserError("打字之前焦点不在输入框上")
            if "focus" in entry and _brief(focused) != entry["focus"]:
                raise BrowserError("打字之前焦点落在了另一个输入框上")
        self._perform(entry)

    def _reset_page_log(self) -> None:
        self._state["log"] = []
        self._state["marks"] = []

    def _save(self) -> None:
        page = self._live_page
        url = str(page.url or "")
        # 跳到了 http(s) 以外的地址（出错页等）时保留上一个能恢复的地址
        if url.lower().startswith(("http://", "https://")):
            self._state["url"] = url
        try:
            self._state["scroll_y"] = int(page.evaluate(js.READ_SCROLL_Y) or 0)
        except Exception:
            self._state["scroll_y"] = 0
        self._state["storage"] = self._context.storage_state()
        self._state["updated_at"] = time.time()
        _write_json(_path(STATE_FILE), self._state)

    def _persist(self) -> None:
        """存会话状态，浏览器不响应时也要把内存里的状态写下去（提交计数不能丢）"""
        try:
            self._save()
        except Exception:
            self._state["updated_at"] = time.time()
            try:
                _write_json(_path(STATE_FILE), self._state)
            except OSError:
                pass

    def _mark(self, number: int) -> dict[str, Any]:
        marks = self._state.get("marks") or []
        if not marks:
            raise BrowserError("还没有编号，或者页面已经跳转：先 look() 截图打编号，再按编号操作")
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= len(marks):
            raise BrowserError(f"没有编号 {number!r}：上一次 look() 的编号是 1 ~ {len(marks)}")
        return marks[number - 1]

    def _resolve(self, number: int) -> tuple[dict[str, Any], dict[str, Any], str]:
        """编号 -> (记下的编号框, 页面上现在的描述, 种类)；元素变了、属于禁止的种类就拒绝"""
        mark = self._mark(number)
        live = self._live_page.evaluate(js.DESCRIBE, mark["selector"])
        changed = (
            not isinstance(live, dict)
            or live.get("tag") != mark.get("tag")
            or live.get("type", "") != mark.get("type", "")
            or (
                mark.get("kind") in _TEXTUAL_KINDS
                and _clip(live.get("label", ""), 80) != _clip(mark.get("label", ""), 80)
            )
        )
        if changed:
            raise BrowserError(f"编号 {number} 对应的元素已经变了（页面有变化）：请重新 look() 再操作")
        kind = classify(live)
        refuse_if_forbidden(kind, f"编号 {number}")
        return mark, live, kind

    def _build_plan(self, selector: str) -> dict[str, Any]:
        raw = self._live_page.evaluate(js.PLAN, selector)
        if not isinstance(raw, dict):
            raise BrowserError("找不到要提交的那个元素：请重新 look() 再 prepare_submit")
        if raw.get("has_password"):
            raise BrowserError("这个表单里有密码框，是登录或注册类的表单：不登录，不提交")
        if raw.get("has_captcha"):
            raise BrowserError("这个表单要填验证码：不绕过人机验证，请如实告诉用户")
        if raw.get("has_file"):
            raise BrowserError("这个表单要上传文件：不支持上传文件")
        target = str(raw.get("target") or "")
        require_submit_target(target)
        fields: list[dict[str, str]] = []
        for field in raw.get("fields") or []:
            if not isinstance(field, dict):
                continue
            fields.append(
                {key: str(field.get(key) or "")[:MAX_TEXT_VALUE] for key in ("label", "name", "type", "value")}
            )
        method = str(raw.get("method") or "").upper()
        return {
            "page_url": str(self._live_page.url or ""),
            "target": target,
            "method": method or "由页面脚本提交",
            "kind": str(raw.get("kind") or ""),
            "trigger": {"selector": selector, "label": str(raw.get("trigger_label") or "")},
            "fields": fields,
        }

    def _notes(self, title: str, url: str) -> list[str]:
        notes = list(self._events)
        self._events = []
        if self._blocked_writes:
            hosts = "、".join(sorted(set(self._blocked_writes))[:3])
            notes.append(
                f"拦下了 {len(self._blocked_writes)} 个没经确认的写请求（{hosts}）。"
                "如果你是想提交内容，请先 prepare_submit(编号)，再 submit()；只是页面统计之类的请求可以不管",
            )
            self._blocked_writes = []
        try:
            if self._live_page.evaluate(js.HAS_PASSWORD):
                notes.append("页面上有密码框：不登录，不填密码")
        except Exception:
            pass
        return _browser._collect_notes(self._live_page, title, url, notes)

    def _shutdown(self) -> None:
        global _active
        if self._closed:
            return
        self._closed = True
        try:
            self._browser.close()
        except Exception:
            pass
        try:
            self._manager.__exit__(None, None, None)
        except Exception:
            pass
        if _active is self:
            _active = None

    # ------------------------------------------------------------------
    # 给模型用的方法
    # ------------------------------------------------------------------

    @_watched
    def look(self, grid: bool = False) -> PageView:
        """截首屏，给可交互的元素编号画框

        Args:
            grid: True 时再画一层 100 像素的网格，供 `click_cell` / `type_cell` 用

        Returns:
            `PageView`；编号只对这张截图有效，页面跳转后要重新 look()
        """
        return self._look(grid, counted=True)

    def _look(self, grid: bool, counted: bool) -> PageView:
        """`look()` 的实现；提交后的结果截图不占本段代码的截图次数（`counted=False`）"""
        if counted:
            if _run["looks"] >= MAX_LOOKS_PER_RUN:
                raise BrowserError(f"这一段代码里已经截了 {MAX_LOOKS_PER_RUN} 次图：先看图，下一段代码再继续")
            _run["looks"] += 1
        page = self._live_page
        try:
            raw_marks = page.evaluate(js.COLLECT, MAX_MARKS) or []
            png = page.screenshot(type="png", timeout=_browser.SHOT_TIMEOUT * 1000)
            title = str(page.title() or "")
            raw_text = page.evaluate(js.READ_TEXT) or ""
        except BrowserError:
            raise
        except Exception as exc:
            raise _action_error(exc) from None

        stored: list[dict[str, Any]] = []
        marks: list[Mark] = []
        for raw in raw_marks:
            if not isinstance(raw, dict) or not raw.get("selector"):
                continue
            kind = classify(raw)
            box_values = raw.get("box") or [0, 0, 0, 0]
            box = (int(box_values[0]), int(box_values[1]), int(box_values[2]), int(box_values[3]))
            number = len(marks) + 1
            label = _clip(raw.get("label") or raw.get("text") or "", 40)
            marks.append(Mark(number=number, kind=kind, label=label, box=box))
            stored.append(
                {
                    "number": number,
                    "selector": str(raw["selector"]),
                    "tag": raw.get("tag", ""),
                    "type": raw.get("type", ""),
                    "label": raw.get("label", ""),
                    "kind": kind,
                },
            )

        image = Image.open(io.BytesIO(png))
        image.load()
        screenshot = _browser._save_image(_draw(image, marks, grid), "look")
        text, text_truncated = normalize_text(str(raw_text))
        url = str(page.url or "")
        self._state["marks"] = stored
        notes = self._notes(title, url)
        self._save()
        return PageView(
            title=title,
            url=url,
            text=text,
            text_truncated=text_truncated,
            screenshot=screenshot,
            marks=marks,
            grid=grid,
            notes=notes,
        )

    @_watched
    def click(self, number: int) -> None:
        """点编号对应的元素（链接、按钮、勾选框、自制下拉框都用它）；提交类按钮要走 `prepare_submit`"""
        mark, _live, kind = self._resolve(number)
        if kind == KIND_SUBMIT:
            raise BrowserError(
                f"编号 {number} 是提交类按钮（会把内容发给网站，或替用户同意条款）："
                f"先 prepare_submit({number})，再 submit()；宿主要求确认时改调 request_submit_confirmation()",
            )
        self._do({"op": "click", "selector": mark["selector"]})

    @_watched
    def type(self, number: int, text: str) -> None:
        """在编号对应的输入框里填字（会先清空原来的内容）"""
        mark, _live, kind = self._resolve(number)
        if kind != KIND_INPUT:
            hint = "下拉框请用 select(编号, 选项)" if kind == KIND_SELECT else "它不是输入框"
            raise BrowserError(f"编号 {number} 填不了字：{hint}")
        value = str(text)
        if len(value) > MAX_TEXT_VALUE:
            raise BrowserError(f"一次最多填 {MAX_TEXT_VALUE} 个字")
        self._do({"op": "type", "selector": mark["selector"], "value": value})

    @_watched
    def select(self, number: int, option: str) -> None:
        """在原生下拉框里选一项（按显示的文字，找不到再按值）"""
        mark, live, kind = self._resolve(number)
        if kind != KIND_SELECT or live.get("tag") != "select":
            raise BrowserError(f"编号 {number} 不是原生下拉框：请 click 展开，再 look() 点选项")
        self._do({"op": "select", "selector": mark["selector"], "value": str(option)})

    @_watched
    def check(self, number: int, on: bool = True) -> None:
        """勾选或取消勾选原生的勾选框、单选框"""
        mark, live, kind = self._resolve(number)
        if kind != KIND_CHECK or live.get("tag") != "input":
            raise BrowserError(f"编号 {number} 不是原生勾选框：请用 click({number})")
        self._do({"op": "check", "selector": mark["selector"], "value": bool(on)})

    def _cell(self, cell: str) -> tuple[int, int, Any]:
        """网格坐标 -> (x, y, 落点元素的描述)；落点是禁止的种类或提交类按钮就拒绝"""
        x, y = grid_point(cell, _browser.VIEWPORT)
        described = self._live_page.evaluate(js.AT_POINT, [x, y])
        kind = classify(described) if isinstance(described, dict) else "button"
        refuse_if_forbidden(kind, f"网格 {cell}")
        if kind == KIND_SUBMIT:
            raise BrowserError(
                f"网格 {cell} 点到的是提交类按钮：先 look() 拿到它的编号，再 prepare_submit(编号)、submit()；"
                "宿主要求确认时改调 request_submit_confirmation()",
            )
        return x, y, described

    @_watched
    def click_cell(self, cell: str) -> None:
        """按网格坐标点一下（先 `look(grid=True)`），例如 `click_cell("C5")`"""
        x, y, described = self._cell(cell)
        self._do({"op": "click_at", "x": x, "y": y, "at": _brief(described)})

    @_watched
    def type_cell(self, cell: str, text: str) -> None:
        """按网格坐标点一下输入框再打字"""
        x, y, described = self._cell(cell)
        self._do({"op": "click_at", "x": x, "y": y, "at": _brief(described)})
        focused = self._live_page.evaluate(js.FOCUSED)
        kind = classify(focused) if isinstance(focused, dict) else ""
        refuse_if_forbidden(kind, f"网格 {cell}")
        if kind != KIND_INPUT:
            raise BrowserError(f"网格 {cell} 点下去之后没有落在输入框上：请换个格子，或 look() 用编号")
        value = str(text)
        if not (isinstance(focused, dict) and (focused.get("tag") == "textarea" or focused.get("editable"))):
            # 单行输入框里的换行等于回车，回车可能提交表单
            value = value.replace("\r", " ").replace("\n", " ")
        if len(value) > MAX_TEXT_VALUE:
            raise BrowserError(f"一次最多填 {MAX_TEXT_VALUE} 个字")
        self._do({"op": "keys", "value": value, "focus": _brief(focused)})

    @_watched
    def press(self, key: str) -> None:
        """按一个键：Tab、Escape、方向键、翻页键等；回车与空格会先检查会不会触发提交"""
        if key not in _ALLOWED_KEYS:
            raise BrowserError(f"只支持这些键：{'、'.join(sorted(_ALLOWED_KEYS))}")
        if key in ("Enter", "Space"):
            focused = self._live_page.evaluate(js.FOCUSED)
            if isinstance(focused, dict):
                kind = classify(focused)
                refuse_if_forbidden(kind, "当前焦点")
                if kind == KIND_SUBMIT:
                    raise BrowserError(
                        "焦点在提交类按钮上，按下去就是提交：请 look() 后先 prepare_submit(编号)，再 submit()；"
                        "宿主要求确认时改调 request_submit_confirmation()"
                    )
                in_plain_form = focused.get("in_form") and not focused.get("form_search_like")
                if key == "Enter" and focused.get("tag") == "input" and in_plain_form:
                    raise BrowserError(
                        "在表单的输入框里按回车会提交表单：请 look() 后先 prepare_submit(提交按钮的编号)，再 submit()；"
                        "宿主要求确认时改调 request_submit_confirmation()"
                    )
        self._do({"op": "press", "value": key})

    @_watched
    def scroll(self, direction: str = "down", screens: int = 1) -> None:
        """上下翻页；`screens` 是翻几屏（1 ~ 5）"""
        if direction not in ("down", "up"):
            raise BrowserError('direction 只能是 "down" 或 "up"')
        count = min(max(int(screens), 1), 5)
        self._spend()
        self._live_page.evaluate(js.SCROLL_BY, SCROLL_STEP * count * (1 if direction == "down" else -1))
        self._live_page.wait_for_timeout(SETTLE_MS)
        self._save()

    @_watched
    def goto(self, url: str) -> None:
        """在当前会话里打开另一个 http(s) 链接（例如拼好的搜索结果页）"""
        target = require_http(url)
        self._spend()
        started = time.monotonic()
        try:
            self._live_page.goto(target, wait_until="load", timeout=NAV_TIMEOUT * 1000)
        except Exception as exc:
            raise _browser._map_error(exc, started + NAV_TIMEOUT, started) from None
        self._wait_idle(IDLE_WAIT)
        self._settle(target)
        self._reset_page_log()
        self._save()

    @_watched
    def back(self) -> None:
        """回到上一页"""
        self._spend()
        try:
            self._live_page.go_back(wait_until="load", timeout=NAV_TIMEOUT * 1000)
        except Exception as exc:
            raise _action_error(exc) from None
        self._settle("")
        self._reset_page_log()
        self._save()

    @_watched
    def prepare_submit(self, number: int) -> SubmitPlan:
        """算出点下这个提交按钮会提交什么，写下来交给宿主核对

        之后 `submit()`：用户明确要求提交他发来的那个网站时宿主直接放行；宿主要求确认时改调宿主方法
        `request_submit_confirmation()`，用户确认后的下一轮再 `submit()`。

        Raises:
            BrowserError: 表单里有密码框、验证码、要上传文件，或者目标不是 http(s)
        """
        mark, _live, _kind = self._resolve(number)
        plan = self._build_plan(mark["selector"])
        digest = plan_digest(plan)
        self._refuse_repeat(digest)
        _write_json(
            _path(PENDING_FILE),
            {"version": STATE_VERSION, **plan, "digest": digest, "created_at": datetime.now().isoformat()},
        )
        return SubmitPlan(
            page_url=plan["page_url"],
            target=plan["target"],
            method=plan["method"],
            kind=plan["kind"],
            trigger_label=plan["trigger"]["label"],
            fields=plan["fields"],
            digest=digest,
        )

    def _refuse_repeat(self, digest: str) -> None:
        """同一个会话里一模一样的内容已经交出去过（发出了写请求，或不知道发没发）就拒绝再交"""
        last = self._state.get("last_submit")
        if isinstance(last, dict) and last.get("digest") == digest and last.get("writes") != 0:
            raise BrowserError(
                "这份内容这个会话里已经提交过一次了：不要重复提交，先 look() 看看提交结果。"
                "用户确实要再交一份一模一样的，请如实告诉他，close() 之后重新开始",
            )

    def _result_view(self) -> PageView:
        """提交之后的结果截图；截不成也不抛错，交回一个没有截图、写明原因的 `PageView`"""
        pending = list(self._events)
        try:
            return self._look(False, counted=False)
        except Exception as exc:
            reason = exc if isinstance(exc, BrowserError) else _action_error(exc)
            # 截图之后才取走事件；取走之后存盘才失败的话，「已提交」那条在 pending 里
            notes = list(self._events) or pending
            self._events = []
            notes.append(
                f"提交之后的结果截图没截成（{reason}）。提交本身已经做了：不要重新提交，"
                "下一段代码 resume_session() 之后 look() 看结果",
            )
            try:
                url = str(self._live_page.url or "")
            except Exception:
                url = ""
            return PageView(
                title="",
                url=url,
                text="",
                text_truncated=False,
                screenshot="",
                marks=[],
                grid=False,
                notes=notes,
            )

    @_watched
    def submit(self) -> PageView:
        """提交 `prepare_submit()` 写下的那份内容，返回提交之后的截图

        先重新算一遍要提交的内容：与写下时不一样（页面变了、值变了）就拒绝；再请宿主放行——用户明确要求
        提交他发来的那个网站时直接放行，否则要有用户确认过的确认码（一次性）；宿主不放行时这次执行会报错结束，
        报错里说要确认就改调 `request_submit_confirmation()`。最后放行发往目标网站的写请求，点下按钮。

        按钮点下去之后就算已经提交：之后等页面、截结果图出了错都不再抛，写进返回值的 `notes`，
        结果截图也不占本段代码的截图次数。同一份内容在这个会话里交出去过，就拒绝再交。
        """
        pending = _read_json(_path(PENDING_FILE))
        if not pending:
            raise BrowserError(
                "没有待提交的内容：先 prepare_submit(编号)，再 submit()；宿主要求确认时改调 request_submit_confirmation()",
            )
        if int(self._state.get("submits", 0)) >= MAX_SUBMITS_PER_SESSION:
            raise BrowserError(f"这个会话已经提交过 {MAX_SUBMITS_PER_SESSION} 次，到上限了")
        trigger = pending.get("trigger")
        selector = str(trigger.get("selector", "")) if isinstance(trigger, dict) else ""
        if not selector:
            raise BrowserError("待提交的记录坏了：请重新 prepare_submit")
        plan = self._build_plan(selector)
        digest = plan_digest(plan)
        if digest != plan_digest(pending):
            raise BrowserError(
                "页面上要提交的内容和 prepare_submit 写下的不一样了（页面或填写的值变了）：请重新 prepare_submit，再 submit()",
            )
        self._refuse_repeat(digest)
        self._spend()
        _host_consume(digest)
        _remove(_path(PENDING_FILE))

        before = str(self._live_page.url or "")
        self._submit_site = site_of(plan["target"])
        try:
            self._live_page.locator(selector).first.click(timeout=ACTION_TIMEOUT * 1000)
        except BrowserError:
            self._submit_site = ""
            raise
        except Exception as exc:
            self._submit_site = ""
            raise _action_error(exc) from None

        # 按钮已经点下去，写请求可能已经发出：从这里起算「已提交」。先把计数落盘，之后的收尾（等页面、
        # 跟新标签页、截结果图）出什么错都不再抛，只写进提示——抛了模型会以为没交上，再交一遍
        self._state["submits"] = int(self._state.get("submits", 0)) + 1
        last_submit: dict[str, Any] = {"digest": digest, "at": time.time(), "writes": -1}
        self._state["last_submit"] = last_submit
        self._persist()
        problem = ""
        navigated = False
        try:
            try:
                self._live_page.wait_for_load_state("load", timeout=SUBMIT_WAIT * 1000)
            except Exception:
                pass
            self._wait_idle(IDLE_WAIT)
            navigated = self._settle(before)
        except BrowserError as error:
            problem = str(error)
        except Exception as exc:
            problem = str(_action_error(exc))
        finally:
            self._submit_site = ""
        writes = len(self._sent_writes)
        self._sent_writes = []
        last_submit["writes"] = writes
        if writes:
            self._events.append(f"已提交：发出了 {writes} 个写请求")
        else:
            self._events.append("点了提交，但没有发出写请求：可能被页面校验拦下了，请看截图")
        if problem:
            self._events.append(f"提交之后页面出了问题（{problem}）；提交本身已经做了，不要重新提交")
        if navigated:
            self._reset_page_log()
        elif not problem:
            self._events.append("提交后页面没有跳转；下一轮恢复会话时只能回到提交前的页面")
        self._persist()
        return self._result_view()

    def close(self) -> None:
        """结束会话：关掉浏览器，删掉会话状态与待提交的记录"""
        _discard_files()
        self._shutdown()


def _action_error(exc: BaseException) -> BrowserError:
    message = str(exc)
    if "Timeout" in message:
        return BrowserError("这一步超时没做成：元素可能被弹窗挡住、不可见或已经不在页面上，请重新 look() 看看")
    if "net::" in message or "ERR_" in message:
        started = time.monotonic()
        return _browser._map_error(exc, started + NAV_TIMEOUT, started)
    return BrowserError(f"这一步没做成：{type(exc).__name__}")


def _draw(image: Image.Image, marks: list[Mark], grid: bool) -> Image.Image:
    """在截图上画编号框；`grid` 时再画网格。画在图上而不是页面里：不碰页面的 DOM 与样式"""
    canvas = image.convert("RGB")
    draw = ImageDraw.Draw(canvas)
    if grid:
        small = _font(12)
        for x in range(0, canvas.width, GRID_CELL):
            draw.line([(x, 0), (x, canvas.height)], fill=(60, 120, 255), width=1)
        for y in range(0, canvas.height, GRID_CELL):
            draw.line([(0, y), (canvas.width, y)], fill=(60, 120, 255), width=1)
        for column in range(-(-canvas.width // GRID_CELL)):
            for row in range(-(-canvas.height // GRID_CELL)):
                draw.text(
                    (column * GRID_CELL + 3, row * GRID_CELL + 2),
                    grid_label(column, row),
                    fill=(30, 80, 220),
                    font=small,
                )
    font = _font(14)
    for mark in marks:
        x, y, width, height = mark.box
        if mark.kind in REFUSED_KINDS:
            color = (128, 128, 128)
        elif mark.kind == KIND_SUBMIT:
            color = (230, 120, 0)
        else:
            color = (220, 30, 30)
        draw.rectangle([x, y, x + max(width, 1), y + max(height, 1)], outline=color, width=2)
        label = str(mark.number)
        left, top, right, bottom = draw.textbbox((0, 0), label, font=font)
        tag_width = right - left + 6
        tag_height = bottom - top + 4
        tag_y = y - tag_height if y >= tag_height else y
        draw.rectangle([x, tag_y, x + tag_width, tag_y + tag_height], fill=color)
        draw.text((x + 3 - left, tag_y + 2 - top), label, fill=(255, 255, 255), font=font)
    return canvas


def _register_atexit() -> None:
    global _atexit_registered
    if not _atexit_registered:
        atexit.register(_shutdown_active)
        _atexit_registered = True


def _shutdown_active() -> None:
    if _active is not None:
        _active._shutdown()


def _launch(storage_state: dict[str, Any] | None) -> Session:
    """起浏览器、建上下文与第一张页面；出错时关掉已经起来的部分，Playwright 的异常原样往上抛（由 `_start` 翻译）"""
    global _active
    _shutdown_active()
    manager = _browser._open_playwright()
    playwright = manager.__enter__()
    browser: Any = None
    try:
        browser = playwright.chromium.launch(headless=True, args=list(_browser._LAUNCH_ARGS))
        options: dict[str, Any] = {
            "viewport": {"width": _browser.VIEWPORT[0], "height": _browser.VIEWPORT[1]},
            "user_agent": _browser.DESKTOP_UA,
            "accept_downloads": False,
            "service_workers": "block",
            "locale": "zh-CN",
        }
        if storage_state:
            options["storage_state"] = storage_state
        context = browser.new_context(**options)
        session = Session(manager, browser, context)
        context.route("**/*", session._guard)
        page = context.new_page()
        # 第一张页面建好之后再挂：否则它自己也会被当成弹出的新标签页
        context.on("page", session._on_popup)
        page.on("download", session._on_download)
        page.on("dialog", session._on_dialog)
        session._page = page
    except BaseException:
        _close_quietly(browser, manager)
        raise
    _active = session
    _register_atexit()
    return session


# 快照 / 动图也用同一个判据（`_browser._is_target_closed`）
_is_target_closed = _browser._is_target_closed


def _watchdog_fired() -> bool:
    dog = _watching.get("dog")
    return bool(dog is not None and dog.fired)


def _start(storage_state: dict[str, Any] | None, url: str) -> Session:
    """起浏览器并打开第一页（`_open` 与 `_resume` 共用），失败时关掉浏览器、翻译成 `BrowserError`

    浏览器刚起来、第一页还没打开就被关掉（Playwright 报 TargetClosedError）时，整套重来一次，并记一条
    WARNING，带上 Playwright 原始报错的开头几行（里面有浏览器自己的日志），下次偶发时有据可查。
    看门狗已经出过手（浏览器是它杀的）时不重来：照常抛，由 `_run_watched` 报「卡住」。只重来
    `START_ATTEMPTS - 1` 次；打开第一页只是读请求，写请求在这之前就已经由 `_guard` 拦着。
    """
    for attempt in range(1, START_ATTEMPTS + 1):
        session: Session | None = None
        # 只给打开第一页计时；启动阶段的报错不按超时算（与以前一样）
        started: float | None = None
        try:
            session = _launch(storage_state)
            started = time.monotonic()
            session._live_page.goto(url, wait_until="load", timeout=NAV_TIMEOUT * 1000)
            return session
        except Exception as exc:
            if started is None:
                started = time.monotonic()
            if session is not None:
                session._shutdown()
            if isinstance(exc, BrowserError):
                raise
            if attempt < START_ATTEMPTS and _is_target_closed(exc) and not _watchdog_fired():
                _browser._log_start_retry(exc, attempt, START_ATTEMPTS)
                continue
            raise _browser._map_error(exc, started + NAV_TIMEOUT, started) from None
    raise AssertionError("unreachable")


def _close_quietly(browser: Any, manager: Any) -> None:
    if browser is not None:
        try:
            browser.close()
        except Exception:
            pass
    try:
        manager.__exit__(None, None, None)
    except Exception:
        pass


def open_session(url: str) -> Session:
    """新开一个多步操作的浏览器会话（会丢掉这个频道之前的会话）

    Args:
        url: 要打开的 http(s) 链接

    Returns:
        `Session`；之后用 `look()` 截图打编号
    """
    check_isolation()
    target = require_http(url)
    _discard_files()
    return _run_watched(lambda: _open(target), None)


def _open(target: str) -> Session:
    session = _start(None, target)
    session._state = {"version": STATE_VERSION, "log": [], "marks": [], "actions": 0, "submits": 0}
    session._wait_idle(IDLE_WAIT)
    try:
        session._settle(target)
    except BrowserError:
        session._shutdown()
        raise
    session._save()
    return session


def resume_session() -> Session:
    """接着上一次执行的会话：重新打开同一页，重放本页上做过的操作

    Raises:
        BrowserError: 没有会话、已超过 30 分钟，或者页面变了、恢复不出来
    """
    check_isolation()
    state = _read_json(_path(STATE_FILE))
    if not state:
        raise BrowserError("没有可以接着用的浏览器会话（可能超过 30 分钟被清掉了）：请 open_session(url) 重新打开")
    updated_at = state.get("updated_at")
    expired = not isinstance(updated_at, (int, float)) or time.time() - float(updated_at) > SESSION_TTL
    if state.get("version") != STATE_VERSION or expired:
        _discard_files()
        raise BrowserError("上一次的浏览器会话已经过期：请 open_session(url) 重新打开")
    url = require_http(str(state.get("url") or ""))
    storage = state.get("storage")
    return _run_watched(
        lambda: _resume(state, url, storage if isinstance(storage, dict) else None),
        None,
        RESUME_WATCHDOG,
    )


def _resume(state: dict[str, Any], url: str, storage: dict[str, Any] | None) -> Session:
    session = _start(storage, url)
    session._state = state
    session._wait_idle(IDLE_WAIT)
    log = state.get("log") if isinstance(state.get("log"), list) else []
    for index, entry in enumerate(log, start=1):
        try:
            session._replay(entry if isinstance(entry, dict) else {})
            session._live_page.wait_for_timeout(REPLAY_SETTLE_MS)
            session._drain_popups()
        except Exception as exc:
            session._shutdown()
            reason = f"{exc}，" if isinstance(exc, BrowserError) else ""
            raise BrowserError(
                f"恢复上一次的页面时第 {index} 步做不成（{reason}页面可能变了）：请 open_session(url) 重新开始",
            ) from None
        if not _same_page(str(session._live_page.url or ""), url):
            session._shutdown()
            raise BrowserError("恢复上一次的页面时走到了别的页面：请 open_session(url) 重新开始")
    try:
        session._live_page.evaluate(_SCROLL_TO_INSTANT, int(state.get("scroll_y") or 0))
    except Exception:
        pass
    # 重放时拦下的写请求上一次已经报过，不重复报
    session._blocked_writes = []
    session._events = []
    return session
