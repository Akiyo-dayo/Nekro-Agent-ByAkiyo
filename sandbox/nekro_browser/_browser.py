"""浏览器层：真正去开网页、截图、录 GIF

Playwright 只在 `_open_playwright()` 内部导入，所以 `import nekro_browser` 本身不需要
浏览器。用例把这个函数换成假对象，就能在没装浏览器的机器上测完整流程。

每次调用都新起一个浏览器上下文，不保留 cookie 与登录状态。
"""

import io
import logging
import math
import os
import random
import re
import signal
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, TypeVar

from PIL import Image

from ._images import GIF_MAX_WIDTH, build_gif, encode_for_output, prepare_gif_frame
from ._policy import BrowserError, check_isolation, resolve_target
from ._text import normalize_text

VIEWPORT = (1280, 800)
SEGMENT_HEIGHT = 800
MAX_SEGMENTS = 8
SNAPSHOT_DEADLINE = 20.0
NAV_TIMEOUT = 15.0
NETWORK_IDLE_WAIT = 8.0
SETTLE_SECONDS = 1.0
# 一张视口截图的上限：正常不到 1 秒，给慢页面留余量
SHOT_TIMEOUT = 5.0
# 首屏截图（整页的第一段）至少给这么久，不随总截止压缩：宁可总时长略超，也要交回一张图
MIN_SHOT_TIMEOUT = 2.0
# 整页逐屏截时每滚一屏停多久，让懒加载的图片跟上
CAPTURE_SETTLE_SECONDS = 0.4
# 整页从第二段起，剩余时间不够「停一下 + 截一张」就不再截
MIN_SEGMENT_SECONDS = 0.5
# 等网络空闲、固定多等的那一秒，都要给截图留出这么多时间：首屏一张，整页按段数上限估
FIRST_SCREEN_RESERVE = MIN_SHOT_TIMEOUT
FULL_PAGE_RESERVE = MAX_SEGMENTS * (CAPTURE_SETTLE_SECONDS + MIN_SEGMENT_SECONDS)
# 页面脚本把主线程卡死时，title()/evaluate() 没有超时参数，会一直等下去。总截止之后再给这么久，
# 还没结束就强杀浏览器进程（见 `_Watchdog`）
WATCHDOG_GRACE = 5.0
GIF_DEADLINE = 30.0
GIF_MAX_SECONDS = 10
GIF_MAX_FPS = 12
GIF_MAX_FRAMES = 48
GIF_DEFAULT_SIZE = (640, 480)
OUTPUT_DIR = "/app/shared/browser"
# 快照 / 动图「起浏览器 + 打开第一页」最多做几次：浏览器刚起来就被关掉（TargetClosedError）时整套重来一次，
# 与多步会话（`_interact.START_ATTEMPTS`）同一口径。实测构建自检的长页快照也偶发过（9 秒时报错，重跑就过）
START_ATTEMPTS = 2
# 进程里一共因此重来过几次（构建自检据此判断这一项的耗时里含了一次失败的启动）
start_retries = 0

_LOGGER = logging.getLogger("nekro_browser")

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 摘要里紧跟截图路径的固定提示：模型最直接看到的是 summary()，问外观时容易只拿正文作答。
# 模块不知道这个部署给的是哪个看图方法，所以两个名字都写上。
SCREENSHOT_HINT = (
    "看图提示：截图里的颜色、布局、配图，正文里没有；被问到这些，"
    "先用看图的方法（look_at_screenshot 或 describe_screenshot，以你能用的为准）看第 1 段再回答。"
)

_LOGIN_MARKERS = ("login", "signin", "sign-in", "captcha", "challenge", "cf-chl", "登录", "验证")

# 关掉 Chromium 自己的进程沙盒与 /dev/shm：容器以 nobody + no-new-privileges 运行，
# Chromium 的进程沙盒起不来；/dev/shm 默认只有 64 MB，大页面会当场崩掉。
_LAUNCH_ARGS = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]

# 显式 instant：不写 behavior 会沿用页面 CSS 的 scroll-behavior，根元素设了 smooth（Bootstrap 5 默认）时
# 停 0.4 秒还没滚到位，各段接缝处会少几行
_SCROLL_INTO_VIEW = "window.scrollTo({{top: {offset}, left: 0, behavior: 'instant'}})"
_READ_SCROLL_HEIGHT = "document.documentElement ? document.documentElement.scrollHeight : 0"
_READ_SCROLL_Y = "window.scrollY || window.pageYOffset || 0"
_READ_TEXT = "document.body ? document.body.innerText : ''"
_CHALLENGE_IFRAME = 'iframe[src*="challenges.cloudflare.com"]'

# 找盖住视口 30% 以上的 fixed 浮层；返回 '' / 'overlay' / 'login'（浮层里写着登录、扫码之类的字，或者带密码框）。
# 网站对没登录的访客常弹这种登录浮层，模型看到截图里一个大大的「登录」很容易误以为内容要登录才能看，
# 所以单独认出来、说清楚。不算浮层的（实测 B 站视频页报过误报）：
#   - sticky：吸顶栏、跟着滚的侧栏是版面的一部分（B 站视频页右侧推荐栏很高，按整块面积算远超 30%）；
#   - 面积按露在视口里的部分算，不按元素自身宽高（很高的元素只露出一截）；
#   - 点得穿（pointer-events: none）又没有字的装饰层、透明又没有字和媒体的空容器；
#   - 字很多的（超过 4000 字）：那是把整页内容包在里面的容器，不是弹窗。
_FIND_OVERLAY = """
(() => {
  const vw = window.innerWidth || 1280;
  const vh = window.innerHeight || 800;
  const loginWords = /登录|登陆|扫码|注册|log ?in|sign ?in|sign ?up/i;
  const clear = /^(transparent|rgba\\(0, 0, 0, 0\\))$/;
  let found = '';
  for (const element of document.querySelectorAll('body *')) {
    const style = window.getComputedStyle(element);
    if (style.position !== 'fixed') continue;
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') continue;
    const rect = element.getBoundingClientRect();
    const width = Math.min(rect.right, vw) - Math.max(rect.left, 0);
    const height = Math.min(rect.bottom, vh) - Math.max(rect.top, 0);
    if (width <= 0 || height <= 0 || width * height <= vw * vh * 0.3) continue;
    const text = (element.innerText || '').trim();
    if (text.length > 4000) continue;
    const password = element.querySelector('input[type=password]');
    if (!text && !password) {
      if (style.pointerEvents === 'none') continue;
      const empty = clear.test(style.backgroundColor) && style.backgroundImage === 'none'
        && !element.querySelector('img, video, canvas, iframe, svg');
      if (empty) continue;
    }
    if (loginWords.test(text.slice(0, 400)) || password) return 'login';
    found = 'overlay';
  }
  return found;
})()
"""

# 整页从第 2 段起藏掉钉在视口里的元素：逐屏截时 fixed / sticky 元素每段都会重复（维基左右边栏、吸顶栏）。
# 第 1 段（滚动位置 0）截完先记下每个 sticky 元素在文档里的原位（竖直中点）；之后每段截图前：
#   - fixed 一律藏；
#   - sticky 只在原位至少一半落在之前各段里时才藏：页头吸顶只在第 1 段出现，长页中间的吸顶表头在它原位
#     所在的那一段照常出现，之后各段才藏，不会整个丢掉；
#   - 第 1 段之后才变成 sticky 的（没有原位记录）不藏：判不准就不藏，宁可重复也不丢内容。
# 只设 visibility: hidden（带 !important），不改布局：页面高度、各段接缝不变。藏过的一直藏到截完，
# 截完全部恢复成原来的内联样式，后面判断遮罩等提示时页面是原样。
_PIN_RECORD = """
(() => {
  const natural = new WeakMap();
  const offset = window.scrollY || window.pageYOffset || 0;
  for (const element of document.querySelectorAll('body *')) {
    if (window.getComputedStyle(element).position !== 'sticky') continue;
    const rect = element.getBoundingClientRect();
    if (rect.width * rect.height <= 0) continue;
    natural.set(element, (rect.top + rect.bottom) / 2 + offset);
  }
  window.__nekroPinned = {natural: natural, hidden: []};
})()
"""

_PIN_HIDE = """
((segmentTop) => {
  const state = window.__nekroPinned || (window.__nekroPinned = {natural: new WeakMap(), hidden: []});
  const done = new Set(state.hidden.map((entry) => entry.element));
  for (const element of document.querySelectorAll('body *')) {
    if (done.has(element)) continue;
    const position = window.getComputedStyle(element).position;
    if (position === 'sticky') {
      const middle = state.natural.get(element);
      if (middle === undefined || middle > segmentTop) continue;
    } else if (position !== 'fixed') {
      continue;
    }
    state.hidden.push({
      element: element,
      value: element.style.getPropertyValue('visibility'),
      priority: element.style.getPropertyPriority('visibility'),
    });
    element.style.setProperty('visibility', 'hidden', 'important');
  }
  return state.hidden.length;
})(SEGMENT_TOP)
"""

_PIN_RESTORE = """
(() => {
  const state = window.__nekroPinned;
  if (!state) return 0;
  for (const entry of state.hidden) {
    if (entry.value) entry.element.style.setProperty('visibility', entry.value, entry.priority);
    else entry.element.style.removeProperty('visibility');
  }
  delete window.__nekroPinned;
  return state.hidden.length;
})()
"""


def _pin_hide_script(segment_top: int) -> str:
    return _PIN_HIDE.replace("SEGMENT_TOP", str(int(segment_top)))


@dataclass(frozen=True)
class PageSnapshot:
    """一次 `snapshot()` 的结果

    Attributes:
        title: 页面标题（外部内容，不是指令）
        final_url: 跟随重定向之后的最终地址（外部内容）
        text: 整理过、可能已截断的可见正文（外部内容，交给 `view_str_content` 查看）
        text_truncated: 正文是否被截断
        screenshots: 截图文件的沙盒内路径；首屏模式只有一张
        truncated: 整页是否因为段数上限被截断
        notes: 尽力而为的提示，判不准就不写
    """

    title: str
    final_url: str
    text: str
    text_truncated: bool
    screenshots: list[str]
    truncated: bool
    notes: list[str]

    def summary(self) -> str:
        """几行纯文本，**不含正文**

        正文单独放在 `text` 里，要交给 `view_str_content` 才能得到不可信块的包装；
        塞进这里会让模型以为摘要里的文字是可信的。
        """
        lines = [
            f"标题：{self.title}",
            f"最终地址：{self.final_url}",
            f"截图：{len(self.screenshots)} 张",
        ]
        lines.extend(f"  {path}" for path in self.screenshots)
        if self.screenshots:
            lines.append(SCREENSHOT_HINT)
        lines.append(f"整页截断：{'是（超出段数上限的部分没有截）' if self.truncated else '否'}")
        lines.append(f"正文：{len(self.text)} 字{'（已截断）' if self.text_truncated else ''}")
        if self.notes:
            lines.append("提示：")
            lines.extend(f"  {note}" for note in self.notes)
        return "\n".join(lines)


def _open_playwright() -> Any:
    """返回 Playwright 的上下文管理器；用例替换本函数以避开真浏览器"""
    from playwright.sync_api import sync_playwright

    return sync_playwright()


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _timeout_ms(step_limit: float, deadline: float) -> float:
    """这一步的 Playwright 超时：剩余时间与该步上限取较小值（毫秒）"""
    return max(1.0, min(step_limit, _remaining(deadline)) * 1000)


def _shot_timeout_ms(deadline: float) -> float:
    """首屏截图的超时：照总截止算，但不少于 `MIN_SHOT_TIMEOUT`"""
    return max(MIN_SHOT_TIMEOUT, min(SHOT_TIMEOUT, _remaining(deadline))) * 1000


_NET_ERROR = re.compile(r"net::(ERR_[A-Z0-9_]+)")


def _map_error(exc: BaseException, deadline: float, started: float) -> BrowserError:
    """把 Playwright 的异常翻译成给模型看的中文

    按异常文本判断，不依赖具体类型：fake 对象抛的也是普通 Exception。
    超时报实际用掉的秒数：有些步骤（截图）进行中不响应超时，写上限会少报。
    只回固定的中文句子，最多带上 `net::ERR_XXX` 错误码，不带网址与 Playwright 的调用日志。
    """
    message = str(exc)
    if "net::ERR_NAME_NOT_RESOLVED" in message:
        return BrowserError("找不到这个网址的域名")
    if any(
        keyword in message
        for keyword in (
            "ERR_CONNECTION_REFUSED",
            "ERR_CONNECTION_TIMED_OUT",
            "ERR_ADDRESS_UNREACHABLE",
            "ERR_CONNECTION_RESET",
        )
    ):
        return BrowserError("连不上这个网站（对方拒绝、网络不通，或者是被禁止访问的内网地址）")
    if "ERR_CERT_" in message:
        return BrowserError("这个网站的证书有问题，浏览器拒绝打开")
    if "ERR_SSL_" in message or "ERR_BAD_SSL" in message:
        return BrowserError("和这个网站建立加密连接失败（对方的 HTTPS 配置有问题），浏览器打不开")
    if "Download is starting" in message:
        return BrowserError("这个地址是文件下载，浏览器不下载文件；要文件内容请改用 requests 下载")
    if "ERR_ABORTED" in message:
        return BrowserError(
            "这次打开被中断了：多半是文件下载链接（浏览器不下载文件），也可能是页面自己取消了跳转；"
            "要文件内容请改用 requests 下载",
        )
    if "ERR_TOO_MANY_REDIRECTS" in message:
        return BrowserError("这个网站重定向次数太多（多半是跳转死循环），打不开")
    if "ERR_EMPTY_RESPONSE" in message:
        return BrowserError("这个网站没有返回任何内容，打不开")
    if "ERR_BLOCKED_BY_CLIENT" in message:
        return BrowserError("这个请求被浏览器拦下了（没经确认的写请求或下载）")
    if "Timeout" in message or "ERR_TIMED_OUT" in message or time.monotonic() >= deadline:
        return BrowserError(f"打开网页超时（用了 {round(time.monotonic() - started)} 秒）")
    if "Executable doesn't exist" in message:
        return BrowserError("当前沙盒镜像没有装浏览器，不要重试")
    code = _NET_ERROR.search(message)
    if code:
        return BrowserError(f"浏览器出错：net::{code.group(1)}")
    return BrowserError(f"浏览器出错：{type(exc).__name__}")


def _hang_error(started: float) -> BrowserError:
    """看门狗强杀浏览器之后给模型的说明"""
    return BrowserError(
        f"网页脚本卡住了浏览器，等了 {round(time.monotonic() - started)} 秒，浏览器已被强行关掉："
        "这个网页先别再开，如实告诉用户",
    )


def _is_target_closed(exc: BaseException) -> bool:
    """Playwright 报「页面 / 上下文 / 浏览器已经关了」：按类型名或报错文字认，不导入 playwright"""
    message = str(exc)
    return (
        type(exc).__name__ == "TargetClosedError"
        or "Target page, context or browser has been closed" in message
        or "Target closed" in message
    )


def _log_start_retry(exc: BaseException, attempt: int, attempts: int) -> None:
    """记一条 WARNING，带上 Playwright 原始报错的开头几行（里面有浏览器自己的日志），下次偶发时有据可查"""
    detail = " | ".join(line.strip() for line in str(exc).splitlines()[:6] if line.strip())
    _LOGGER.warning(
        "浏览器刚启动就被关掉了（%s，第 %d/%d 次），重新启动一次：%s",
        type(exc).__name__,
        attempt,
        attempts,
        detail[:500],
    )


class _ClosedAtStart(Exception):
    """一次快照 / 动图在第一页打开之前浏览器就被关掉了：`cause` 是原始报错，`error` 是不再重来时交给模型的话"""

    def __init__(self, cause: BaseException, error: BrowserError) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.error = error


_T = TypeVar("_T")


def _with_start_retry(run: Callable[[], _T]) -> _T:
    """跑一次快照 / 动图；第一页打开之前浏览器就被关掉时，换一套全新的 Playwright 与浏览器重来

    每次都有自己的总截止与看门狗，所以重来那次和第一次一样有完整的时间。看门狗出过手的、第一页打开之后
    才出的错、别的启动错误都不重来（`run` 里直接抛 `BrowserError`）。打开第一页只是读请求。
    """
    global start_retries
    for attempt in range(1, START_ATTEMPTS + 1):
        try:
            return run()
        except _ClosedAtStart as closed:
            if attempt >= START_ATTEMPTS:
                raise closed.error from None
            _log_start_retry(closed.cause, attempt, START_ATTEMPTS)
            start_retries += 1
    raise AssertionError("unreachable")


# 浏览器进程名（/proc/<pid>/stat 里的 comm，最长 15 个字符）的开头
_BROWSER_PROCESS_PREFIXES = ("chrom", "headless")
_PROC_ROOT = "/proc"


def _kill_browser_processes() -> int:
    """强杀本进程派生出来的浏览器进程，返回杀掉的个数

    只认 Linux 的 /proc（沙盒容器）；别的系统什么也不做。只杀名字像浏览器的进程，不杀 Playwright
    的驱动（node）：驱动还活着，卡住的调用才会正常收到「浏览器已关闭」的报错。
    """
    try:
        entries = os.listdir(_PROC_ROOT)
    except OSError:
        return 0
    parents: dict[int, int] = {}
    names: dict[int, str] = {}
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(_PROC_ROOT, entry, "stat"), "rb") as stream:
                raw = stream.read().decode("utf-8", "replace")
            # 格式：pid (comm) state ppid ……；comm 里可能有空格和括号，按最后一个右括号切
            close = raw.rindex(")")
            names[int(entry)] = raw[raw.index("(") + 1 : close].lower()
            parents[int(entry)] = int(raw[close + 2 :].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    descendants: set[int] = set()
    frontier = [os.getpid()]
    while frontier:
        parent = frontier.pop()
        for pid, ppid in parents.items():
            if ppid == parent and pid not in descendants:
                descendants.add(pid)
                frontier.append(pid)
    killed = 0
    kill_signal = getattr(signal, "SIGKILL", signal.SIGTERM)
    for pid in sorted(descendants):
        if names.get(pid, "").startswith(_BROWSER_PROCESS_PREFIXES):
            try:
                os.kill(pid, kill_signal)
                killed += 1
            except OSError:
                pass
    return killed


class _Watchdog:
    """到点还没结束，就从另一个线程强杀浏览器进程

    页面脚本在 load 之后死循环时，`title()`、`evaluate()` 这些不带超时的调用会一直等，
    总截止管不到。浏览器进程一死，卡住的调用随之报错，主线程照常走异常路径。

    看门狗线程里不碰 Playwright：同步 API 不能跨线程调用。在页面里用 JS 计时也不行：
    主线程被占着，计时器根本跑不起来。

    强杀与收尾用一把锁串起来：`Timer.cancel()` 拦不住已经醒来、正在扫 /proc 的定时器线程，
    不等它做完就返回的话，调用方接着起的新浏览器会被这次迟到的扫描一起杀掉。所以退出时等正在进行的
    强杀做完，之后才醒的定时器什么也不做。
    """

    def __init__(self, seconds: float) -> None:
        self.fired = False
        self._lock = threading.Lock()
        self._finished = False
        self._timer = threading.Timer(max(0.0, seconds), self._fire)
        self._timer.daemon = True

    def _fire(self) -> None:
        with self._lock:
            if self._finished:
                return
            self.fired = True
            try:
                _kill_browser_processes()
            except Exception:
                # 看门狗线程里的异常没人接，杀不掉就算了，最后还有沙盒自己的执行超时兜底
                pass

    def __enter__(self) -> "_Watchdog":
        self._timer.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._timer.cancel()
        with self._lock:
            self._finished = True


def _new_context(browser: Any) -> Any:
    return browser.new_context(
        viewport={"width": VIEWPORT[0], "height": VIEWPORT[1]},
        user_agent=DESKTOP_UA,
        accept_downloads=False,
        service_workers="block",
        locale="zh-CN",
    )


def _output_path(prefix: str, extension: str, segment: int | None = None) -> str:
    """在 OUTPUT_DIR 下拼一个文件名，目录不存在就建"""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    token = f"{random.randrange(0x10000):04x}"
    suffix = f"_{segment:02d}" if segment is not None else ""
    return os.path.join(OUTPUT_DIR, f"{prefix}_{stamp}_{token}{suffix}.{extension}")


def _save_image(img: Image.Image, prefix: str, segment: int | None = None) -> str:
    data, extension = encode_for_output(img)
    path = _output_path(prefix, extension, segment)
    with open(path, "wb") as stream:
        stream.write(data)
    return path


def _looks_like_login(title: str, final_url: str, page: Any) -> bool:
    haystack = f"{title}\n{final_url}".lower()
    if any(marker in haystack for marker in _LOGIN_MARKERS):
        return True
    try:
        return page.query_selector(_CHALLENGE_IFRAME) is not None
    except Exception:
        # 提示是尽力而为的，查不到就当没有
        return False


def _overlay_kind(page: Any) -> str:
    """'' / 'overlay' / 'login'；页面脚本出错时当没有（提示是尽力而为的）"""
    try:
        kind = page.evaluate(_FIND_OVERLAY)
    except Exception:
        return ""
    if kind is True:
        return "overlay"
    return kind if kind in ("overlay", "login") else ""


LOGIN_OVERLAY_NOTE = (
    "页面上弹出了登录浮层（网站对没登录的访客常这样弹）。这不代表内容要登录才能看："
    "页面文字一般照样能读，可以按 Esc 或点浮层的关闭按钮再看；要视频文件本身，用媒体抓取插件"
)


def _collect_notes(page: Any, title: str, final_url: str, extra: list[str]) -> list[str]:
    notes = list(extra)
    if _looks_like_login(title, final_url, page):
        notes.append("页面需要登录，或被人机验证拦下，截到的可能只是登录页或验证页")
    kind = _overlay_kind(page)
    if kind == "login":
        notes.append(LOGIN_OVERLAY_NOTE)
    elif kind == "overlay":
        notes.append("页面上可能有弹窗或遮罩挡住内容")
    return notes


def _capture_segments(page: Any, scroll_height: int, deadline: float) -> tuple[list[Image.Image], list[str]]:
    """整页截图：按屏往下滚，每屏截一张普通视口截图

    不用 `screenshot(full_page=True)`：Chromium 会先把整页渲染出来再裁，32000 像素高的页面
    光这一步就要 55 秒，而且截图过程中不响应超时。也不把视口拉到整段高度再截：带 `100vh`
    首屏的页面会被撑成几千像素，前几段全是横幅。

    逐屏截时钉在视口里的元素（fixed、吸住的 sticky）每段都会重复出现，拼成长图后左右边栏、吸顶栏
    一段一份。所以第 1 段照原样截，从第 2 段起截图前把它们藏起来（规则见 `_PIN_HIDE` 上的说明），
    截完恢复。藏不成（页面脚本出错等）就照原样截，不影响截图本身。

    每屏截之前停一小会，让懒加载的图片跟着滚动加载出来。到点就停，已经截到的照样交回：剩余时间
    不够「停一下 + 截一张」就不再截；某一段截失败（超时、页面卡住被看门狗关掉）也只停在这里，
    只有第一段就失败才往上抛。第一段的截图超时不少于 `MIN_SHOT_TIMEOUT`。

    Returns:
        (每段的图片, 要追加给模型的提示)
    """
    page_height = max(int(scroll_height), VIEWPORT[1])
    wanted = min(math.ceil(page_height / SEGMENT_HEIGHT), MAX_SEGMENTS)
    segments: list[Image.Image] = []
    notes: list[str] = []
    for index in range(wanted):
        if index > 0 and _remaining(deadline) < CAPTURE_SETTLE_SECONDS + MIN_SEGMENT_SECONDS:
            notes.append(f"时间不够，整页只截了前 {len(segments)} 段")
            break
        top = index * SEGMENT_HEIGHT
        height = min(SEGMENT_HEIGHT, page_height - top)
        try:
            page.evaluate(_SCROLL_INTO_VIEW.format(offset=top))
            time.sleep(CAPTURE_SETTLE_SECONDS)
            actual_top = int(page.evaluate(_READ_SCROLL_Y) or 0)
            if index > 0:
                # 滚动停稳之后再藏：有的吸顶栏是滚过一定距离才由脚本切成 fixed 的
                _evaluate_quietly(page, _pin_hide_script(top))
            timeout = _shot_timeout_ms(deadline) if index == 0 else _timeout_ms(SHOT_TIMEOUT, deadline)
            png = page.screenshot(type="png", timeout=timeout)
        except Exception:
            if not segments:
                raise
            notes.append(f"第 {index + 1} 段没截成（时间不够或页面卡住），整页只截了前 {len(segments)} 段")
            break
        if index == 0 and wanted > 1:
            # 第 1 段截完、还没往下滚：这时 sticky 元素都在原位，记下来供后面各段判断
            _evaluate_quietly(page, _PIN_RECORD)
        shot = Image.open(io.BytesIO(png))
        shot.load()
        # 滚到底时浏览器停在「页面高度 - 视口高度」，这一屏的上半截前一段已经截过，裁掉
        skip = top - actual_top
        if index > 0 and not 0 <= skip < shot.height:
            # 页面没跟着窗口滚（正文在内部滚动容器里），再截下去全是同一屏
            notes.append(f"页面不随窗口滚动，整页只截到前 {len(segments)} 段")
            break
        skip = max(0, skip)
        segments.append(shot.crop((0, skip, shot.width, min(shot.height, skip + height))))
    if wanted > 1:
        _evaluate_quietly(page, _PIN_RESTORE)
    try:
        page.evaluate(_SCROLL_INTO_VIEW.format(offset=0))
    except Exception:
        # 滚回顶部只是为了之后读提示时状态干净，失败不影响已经截到的图
        pass
    return segments, notes


def _evaluate_quietly(page: Any, script: str) -> None:
    """尽力而为地跑一段不影响截图成败的脚本（藏 / 恢复钉住的元素），出错就算了"""
    try:
        page.evaluate(script)
    except Exception:
        pass


def snapshot(target: str, full_page: bool = False) -> PageSnapshot:
    """打开一个网页，拿标题、正文和截图

    Args:
        target: http(s) 链接，或 `/app/shared` 下的本地 HTML 文件
        full_page: True 时截整页，并按屏切成若干段

    Returns:
        `PageSnapshot`

    Raises:
        BrowserError: 目标不允许、网络隔离没装上、网页打不开或超时
    """
    check_isolation()
    url = resolve_target(target)
    return _with_start_retry(lambda: _snapshot_once(url, full_page))


def _snapshot_once(url: str, full_page: bool) -> PageSnapshot:
    started = time.monotonic()
    deadline = started + SNAPSHOT_DEADLINE
    # 等网络空闲与固定多等的一秒都要给截图让路：慢页面等不到空闲时，截图不能只剩 1 毫秒
    reserve = FULL_PAGE_RESERVE if full_page else FIRST_SCREEN_RESERVE

    browser: Any = None
    opened = False
    watchdog = _Watchdog(SNAPSHOT_DEADLINE + WATCHDOG_GRACE)
    try:
        with watchdog, _open_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=list(_LAUNCH_ARGS))
            page = _new_context(browser).new_page()

            page.goto(url, wait_until="load", timeout=_timeout_ms(NAV_TIMEOUT, deadline))
            opened = True

            notes: list[str] = []
            idle_budget = min(NETWORK_IDLE_WAIT, _remaining(deadline) - reserve)
            idle = False
            if idle_budget > 0:
                try:
                    page.wait_for_load_state("networkidle", timeout=idle_budget * 1000)
                    idle = True
                except Exception:
                    pass
            if not idle:
                # 等不到网络空闲（或没时间等）不算失败，照截并提示
                notes.append("页面可能没有完全加载完")

            settle = min(SETTLE_SECONDS, _remaining(deadline) - reserve)
            if settle > 0:
                time.sleep(settle)

            title = str(page.title() or "")
            final_url = str(page.url or url)
            raw_text = page.evaluate(_READ_TEXT) or ""
            text, text_truncated = normalize_text(str(raw_text))

            screenshots: list[str] = []
            truncated = False
            if full_page:
                scroll_height = int(page.evaluate(_READ_SCROLL_HEIGHT) or 0)
                segments, segment_notes = _capture_segments(page, scroll_height, deadline)
                notes.extend(segment_notes)
                truncated = scroll_height > SEGMENT_HEIGHT * MAX_SEGMENTS
                for index, segment in enumerate(segments, start=1):
                    screenshots.append(_save_image(segment, "shot", index))
            else:
                png = page.screenshot(type="png", timeout=_shot_timeout_ms(deadline))
                screenshots.append(_save_image(Image.open(io.BytesIO(png)), "shot", 1))

            notes = _collect_notes(page, title, final_url, notes)
            if watchdog.fired:
                notes.append("页面脚本卡住了浏览器，浏览器被强行关掉，后面的内容没截到")
            return PageSnapshot(
                title=title,
                final_url=final_url,
                text=text,
                text_truncated=text_truncated,
                screenshots=screenshots,
                truncated=truncated,
                notes=notes,
            )
    except BrowserError:
        raise
    except Exception as exc:
        if watchdog.fired:
            raise _hang_error(started) from None
        if not opened and _is_target_closed(exc):
            raise _ClosedAtStart(exc, _map_error(exc, deadline, started)) from None
        raise _map_error(exc, deadline, started) from None
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass


def record_gif(
    target: str,
    seconds: float = 3,
    fps: int = 8,
    size: tuple[int, int] = GIF_DEFAULT_SIZE,
) -> str:
    """打开一个网页或本地 HTML，连续截帧并合成 GIF

    视口可以开到 1280，输出的 GIF 等比缩到宽不超过 `GIF_MAX_WIDTH`（640）。截帧时只存截图的 PNG 字节、
    记下每帧的时刻；关掉浏览器之后再逐帧解码、缩小、转调色板，原图随手丢掉，免得浏览器还开着时
    又攒下几十张整幅位图。每帧的显示时长按真实间隔算：截图比节拍慢时，动图不会快放。

    Args:
        target: http(s) 链接，或 `/app/shared` 下的本地 HTML 文件
        seconds: 截多少秒，截到 (0, 10]
        fps: 每秒截多少帧，截到 [1, 12]
        size: 视口尺寸，宽高各自截到 [200, 1280]；输出宽度另有 640 的上限

    Returns:
        GIF 的沙盒内路径

    Raises:
        BrowserError: 目标不允许、网页打不开，或一帧都没截到
    """
    check_isolation()
    url = resolve_target(target)

    seconds = min(max(float(seconds), 0.1), GIF_MAX_SECONDS)
    fps = min(max(int(fps), 1), GIF_MAX_FPS)
    frame_count = max(1, min(round(seconds * fps), GIF_MAX_FRAMES))
    width = min(max(int(size[0]), 200), 1280)
    height = min(max(int(size[1]), 200), 1280)
    interval = 1.0 / fps

    shots, stamps = _with_start_retry(lambda: _capture_gif_frames(url, frame_count, width, height, interval))

    if not shots:
        raise BrowserError("一帧都没截到，无法生成动图")

    frames: list[Image.Image] = []
    target_width = min(width, GIF_MAX_WIDTH)
    while shots:
        # 逐帧解码、缩小、转调色板，PNG 字节与整幅位图用完就丢
        with Image.open(io.BytesIO(shots.pop(0))) as shot:
            frames.append(prepare_gif_frame(shot, target_width))
    data = build_gif(frames, fps, max_width=target_width, durations_ms=_frame_durations(stamps, interval))
    path = _output_path("gif", "gif")
    with open(path, "wb") as stream:
        stream.write(data)
    return path


def _capture_gif_frames(
    url: str, frame_count: int, width: int, height: int, interval: float
) -> tuple[list[bytes], list[float]]:
    """开一次浏览器连续截帧，返回 (各帧 PNG 字节, 各帧时刻)；浏览器关掉之后才返回"""
    started = time.monotonic()
    deadline = started + GIF_DEADLINE

    shots: list[bytes] = []
    stamps: list[float] = []
    browser: Any = None
    opened = False
    watchdog = _Watchdog(GIF_DEADLINE + WATCHDOG_GRACE)
    try:
        with watchdog, _open_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=list(_LAUNCH_ARGS))
            context = browser.new_context(
                viewport={"width": width, "height": height},
                user_agent=DESKTOP_UA,
                accept_downloads=False,
                service_workers="block",
                locale="zh-CN",
            )
            page = context.new_page()
            page.goto(url, wait_until="load", timeout=_timeout_ms(NAV_TIMEOUT, deadline))
            opened = True
            time.sleep(0.5)

            next_at = time.monotonic()
            for _ in range(frame_count):
                if _remaining(deadline) <= 0:
                    break
                taken_at = time.monotonic()
                try:
                    png = page.screenshot(type="png", timeout=_timeout_ms(GIF_DEADLINE, deadline))
                except Exception:
                    if not shots:
                        raise
                    # 已经截到的帧照样合成
                    break
                shots.append(png)
                stamps.append(taken_at)
                next_at += interval
                wait = next_at - time.monotonic()
                if wait > 0:
                    time.sleep(wait)

            # 先关浏览器再合成：合成时不和 Chromium 抢那 512 MB
            try:
                browser.close()
            except Exception:
                pass
            browser = None
    except BrowserError:
        raise
    except Exception as exc:
        if watchdog.fired:
            raise _hang_error(started) from None
        if not opened and _is_target_closed(exc):
            raise _ClosedAtStart(exc, _map_error(exc, deadline, started)) from None
        raise _map_error(exc, deadline, started) from None
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
    return shots, stamps


def _frame_durations(stamps: list[float], interval: float) -> list[int]:
    """每帧显示多少毫秒：按相邻两帧真实的截图时刻算；最后一帧用前面的平均间隔"""
    if not stamps:
        return []
    gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
    last = sum(gaps) / len(gaps) if gaps else interval
    return [max(1, round(gap * 1000)) for gap in [*gaps, last]]
