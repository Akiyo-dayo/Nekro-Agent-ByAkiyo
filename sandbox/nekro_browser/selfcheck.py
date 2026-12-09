"""镜像构建期自检：真起一次浏览器，截图、录 GIF，并走一遍多步交互的表单流程

只在 `NEKRO_BROWSER_SELFCHECK=1` 时运行：`python -m nekro_browser.selfcheck`。
任何一项失败都以退出码 1 结束，让镜像构建失败——装不上浏览器的镜像不该发出去。

**墙钟时限只在原生 x86_64 上卡。** 发版工作流按 linux/amd64,linux/arm64 构建沙盒镜像，arm64 走 QEMU
用户态模拟，浏览器在里面慢好几倍到十几倍：长页整页「15 秒内截完」这种性能判据在模拟环境里量的是模拟器
而不是代码，会让发版构建无故失败。所以非 x86_64 时只查功能（段数、截断标记、GIF 帧数、表单流程），
不比耗时，并把浏览器层各步的时限按倍数放宽，免得正常页面在功能判据上被时限截短（段数不够、首屏超时）。
耗时照样打印。`NEKRO_BROWSER_SELFCHECK_STRICT_TIMING=1/0` 可以强制开 / 关时限判据。
"""

import http.server
import os
import platform
import shutil
import socketserver
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>自检页面</title>
  <style>
    /* body 不留外边距、内边距：页面总高必须正好等于那个 2400 像素的长 div，
       整页截图才会恰好切成 3 段（2400 / 800）。overflow: hidden 挡住子元素
       外边距折叠，否则标题的默认边距会把页面撑高几十像素、多切一段 */
    body { font-family: "Noto Sans CJK SC", sans-serif; margin: 0; padding: 0; }
    h1, p { margin: 0 0 8px 0; }
    #tall {
      position: relative;
      overflow: hidden;
      height: 2400px;
      background: linear-gradient(#eef, #99f);
    }
    #box {
      position: absolute;
      top: 200px;
      left: 0;
      width: 120px;
      height: 120px;
      background: #e33;
      animation: slide 2s linear infinite alternate;
    }
    @keyframes slide { from { left: 0; } to { left: 400px; } }
  </style>
</head>
<body>
  <div id="tall">
    <h1>自检页面 中文字体</h1>
    <p>这一行用来确认中日韩字体确实装上了，截图里不该是方块。</p>
    <div id="box"></div>
  </div>
</body>
</html>
"""

# 3 万像素高的长页：整页截图曾在这种页面上一步卡 55 秒，自检要挡住这类回退
_TALL_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>长页自检</title>
<style>body { margin: 0; } #tall { height: 30000px; background: repeating-linear-gradient(#fff 0 400px, #ccf 400px 800px); }</style>
</head>
<body><div id="tall"></div></body>
</html>
"""
_TALL_PAGE_LIMIT_SECONDS = 15.0

# 非原生构建（QEMU 模拟的 arm64 等）时，浏览器层各步时限放宽的倍数
_RELAXED_TIME_FACTOR = 8.0
# 放宽的只有「等多久算超时」的上限；固定的落定等待（SETTLE_*）不动，那是给页面用的，与 CPU 快慢无关
_BROWSER_TIME_LIMITS = ("SNAPSHOT_DEADLINE", "NAV_TIMEOUT", "NETWORK_IDLE_WAIT", "SHOT_TIMEOUT", "GIF_DEADLINE")
# 会话层看门狗（STEP_WATCHDOG / RESUME_WATCHDOG）要同比放宽：一步里的导航、动作、提交等待都乘了倍数，
# 看门狗不跟着放宽，就会在这些放宽后的合法耗时之内先把浏览器强杀。构建期不经过沙盒 120 秒的执行超时，放宽是安全的
_INTERACT_TIME_LIMITS = (
    "NAV_TIMEOUT",
    "ACTION_TIMEOUT",
    "IDLE_WAIT",
    "SUBMIT_WAIT",
    "STEP_WATCHDOG",
    "RESUME_WATCHDOG",
)
_STRICT_TIMING_ENV = "NEKRO_BROWSER_SELFCHECK_STRICT_TIMING"


def _strict_timing() -> bool:
    """是否卡墙钟时限：默认只在原生 x86_64 上卡，环境变量可以强制开 / 关"""
    override = os.environ.get(_STRICT_TIMING_ENV, "").strip()
    if override in ("0", "1"):
        return override == "1"
    return _native()


def _native() -> bool:
    return platform.machine().lower() in ("x86_64", "amd64")


def _emulated_launch_skip(native: bool, checks_done: int) -> bool:
    """模拟架构上一项都没跑成就抛错时，按「起不了浏览器」跳过，不让构建失败

    QEMU 用户态模拟里 Chromium 常常一启动就被关掉（TargetClosedError，重来一次也一样；公开 v0.4.8 发版时
    arm64 两次构建都卡在这里），量的是模拟器而不是代码。原生 arm64 主机上浏览器照常运行，自检管不到它，
    只能靠 x86_64 那一份的功能判据兜底。已经跑成过一项以后再出错，说明浏览器能起来，照常算失败。
    """
    return not native and checks_done == 0


def _relax_time_limits(modules: list[tuple[Any, tuple[str, ...]]], factor: float) -> None:
    for module, names in modules:
        for name in names:
            setattr(module, name, getattr(module, name) * factor)


def _tall_page_verdict(
    segments: int, truncated: bool, elapsed: float, strict: bool, max_segments: int, restarted: bool = False
) -> tuple[bool, str]:
    """长页整页的判据：段数截满、标了截断；只在 strict 时再要求在时限内截完

    `restarted`：浏览器刚启动就被关掉、重来过一次（耗时里含了失败的那次启动），这时也只查功能
    """
    ok = segments == max_segments and truncated
    detail = f"{segments} 段，truncated={truncated}"
    if strict and not restarted:
        ok = ok and elapsed < _TALL_PAGE_LIMIT_SECONDS
        detail += f"，上限 {_TALL_PAGE_LIMIT_SECONDS:.0f}s"
    elif restarted:
        detail += "，不比耗时（浏览器启动时被关掉、重来过一次）"
    else:
        detail += f"，不比耗时（{platform.machine() or '未知架构'} 上只查功能）"
    return ok, detail

# 多步交互自检用的表单：表单外有一个按钮会偷偷 POST（必须被拦下），表单本身提交到 /submit
_FORM_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>表单自检</title></head>
<body>
  <button id="beacon" type="button" onclick="fetch('/beacon', {method: 'POST', body: 'x'})">记一下</button>
  <form method="post" action="/submit">
    <p><label for="nick">昵称</label> <input id="nick" name="nick" type="text"></p>
    <p><select id="city" name="city"><option value="bj">北京</option><option value="sh">上海</option></select></p>
    <p><button id="go" type="submit">提交</button></p>
  </form>
</body>
</html>
"""

_LOGIN_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>登录自检</title></head>
<body>
  <form method="post" action="/login">
    <p><label for="user">账号</label> <input id="user" name="user" type="text"></p>
    <p><label for="pw">密码</label> <input id="pw" name="pw" type="password"></p>
    <p><button type="submit">登录</button></p>
  </form>
</body>
</html>
"""

# 本地服务收到的写请求：(路径, 请求体)
_POSTS: list[tuple[str, str]] = []


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - 与基类签名一致
        return None

    def do_POST(self) -> None:  # noqa: N802 - 与基类的方法名约定一致
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        _POSTS.append((self.path, body))
        page = "<!DOCTYPE html><html><head><meta charset='utf-8'><title>已收到</title></head><body>已收到</body></html>"
        data = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _serve(directory: str) -> tuple[socketserver.TCPServer, str]:
    """在 127.0.0.1 的随机端口上起一个只服务该目录的 HTTP 服务"""

    def handler(*args: object, **kwargs: object) -> _QuietHandler:
        return _QuietHandler(*args, directory=directory, **kwargs)  # type: ignore[arg-type]

    server = socketserver.TCPServer(("127.0.0.1", 0), handler)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}/index.html"


_REPORTED: list[str] = []


def _report(name: str, ok: bool, detail: str, elapsed: float) -> bool:
    _REPORTED.append(name)
    print(f"[{'通过' if ok else '失败'}] {name}（{elapsed:.2f}s）：{detail}")
    return ok


def main() -> int:
    if os.environ.get("NEKRO_BROWSER_SELFCHECK") != "1":
        print("仅供镜像构建自检：请设置 NEKRO_BROWSER_SELFCHECK=1 再运行")
        return 0

    # 延迟到确认放行之后再导入，避免自检以外的调用方误触发浏览器层
    from . import _browser, _interact, _policy

    strict = _strict_timing()
    if not strict:
        _relax_time_limits(
            [(_browser, _BROWSER_TIME_LIMITS), (_interact, _INTERACT_TIME_LIMITS)], _RELAXED_TIME_FACTOR
        )
        print(
            f"构建架构 {platform.machine() or '未知'} 不是原生 x86_64（多半是 QEMU 模拟）："
            f"只查功能、不比耗时，浏览器各步时限放宽到 {_RELAXED_TIME_FACTOR:.0f} 倍"
        )

    temp_dir = tempfile.mkdtemp(prefix="nekro-browser-selfcheck-")
    shared_dir = Path(temp_dir) / "shared"
    output_dir = shared_dir / "browser"
    shared_dir.mkdir(parents=True, exist_ok=True)
    page_path = shared_dir / "index.html"
    page_path.write_text(_PAGE, encoding="utf-8")
    (shared_dir / "tall.html").write_text(_TALL_PAGE, encoding="utf-8")
    (shared_dir / "form.html").write_text(_FORM_PAGE, encoding="utf-8")
    (shared_dir / "login.html").write_text(_LOGIN_PAGE, encoding="utf-8")

    _policy.SHARED_ROOT = str(shared_dir)
    _browser.OUTPUT_DIR = str(output_dir)

    server, url = _serve(str(shared_dir))
    failures = 0
    try:
        started = time.monotonic()
        first = _browser.snapshot(url)
        failures += not _report(
            "snapshot 首屏",
            len(first.screenshots) == 1,
            f"{len(first.screenshots)} 张图，标题 {first.title!r}",
            time.monotonic() - started,
        )

        started = time.monotonic()
        full = _browser.snapshot(url, full_page=True)
        failures += not _report(
            "snapshot 整页",
            len(full.screenshots) == 3,
            f"{len(full.screenshots)} 段，truncated={full.truncated}",
            time.monotonic() - started,
        )

        started = time.monotonic()
        retries_before = _browser.start_retries
        tall = _browser.snapshot(url.replace("index.html", "tall.html"), full_page=True)
        elapsed = time.monotonic() - started
        # 重来本身另有 WARNING（带浏览器日志），这里只是不把失败那次启动的耗时算进时限
        restarted = _browser.start_retries > retries_before
        ok, detail = _tall_page_verdict(
            len(tall.screenshots), tall.truncated, elapsed, strict, _browser.MAX_SEGMENTS, restarted
        )
        failures += not _report("snapshot 长页整页", ok, detail, elapsed)

        started = time.monotonic()
        gif_path = _browser.record_gif(str(page_path), seconds=1, fps=4)
        frame_count = _gif_frames(gif_path)
        failures += not _report(
            "record_gif",
            frame_count == 4,
            f"{frame_count} 帧，{gif_path}",
            time.monotonic() - started,
        )

        started = time.monotonic()
        ok, detail = _check_form_flow(url.replace("index.html", "form.html"))
        failures += not _report(
            "多步交互：填写、跨执行恢复、拦写请求、确认后提交", ok, detail, time.monotonic() - started
        )

        started = time.monotonic()
        ok, detail = _check_password_refused(url.replace("index.html", "login.html"))
        failures += not _report("多步交互：密码框拒绝", ok, detail, time.monotonic() - started)
    except Exception as exc:
        if _emulated_launch_skip(_native(), len(_REPORTED)):
            print(
                f"[跳过] 构建架构 {platform.machine() or '未知'} 是模拟环境，浏览器起不来"
                f"（{type(exc).__name__}: {exc}）；浏览器已装进镜像，功能由 x86_64 那一份自检兜底"
            )
        else:
            failures += 1
            print(f"[失败] 自检抛出异常：{type(exc).__name__}: {exc}")
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(temp_dir, ignore_errors=True)

    return 1 if failures else 0


def _new_run() -> None:
    """模拟下一次沙盒执行：关掉浏览器、清零本进程计数，只留共享目录里的会话状态"""
    from . import _interact

    _interact._shutdown_active()
    _interact._run.update({"actions": 0, "looks": 0, "last_action": 0.0})


def _numbers(view: Any) -> dict[tuple[str, str], int]:
    """(文字, 种类) -> 编号；`<label for>` 本身也会被编号，所以要连种类一起认"""
    return {(mark.label, mark.kind): mark.number for mark in view.marks}


def _check_form_flow(form_url: str) -> tuple[bool, str]:
    """打编号 → 填写 → 表单外的 POST 被拦 → 换一次执行恢复 → 确认后提交，服务端收到填的值"""
    from . import _interact

    _POSTS.clear()
    session = _interact.open_session(form_url)
    numbers = _numbers(session.look())
    beacon, nick, city, go = ("记一下", "button"), ("昵称", "input"), ("北京", "select"), ("提交", "submit")
    if not all(key in numbers for key in (beacon, nick, city, go)):
        return False, f"编号里缺元素：{sorted(numbers)}"
    session.click(numbers[beacon])
    session.type(numbers[nick], "自检用户")
    session.select(numbers[city], "上海")
    if _POSTS:
        return False, f"没经确认的写请求漏出去了：{_POSTS}"
    try:
        session.click(numbers[go])
        return False, "提交按钮被直接点下去了"
    except _interact.BrowserError:
        pass

    _new_run()
    session = _interact.resume_session()
    restored = session._live_page.evaluate(
        "() => [document.querySelector('#nick').value, document.querySelector('#city').value]"
    )
    if restored != ["自检用户", "sh"]:
        return False, f"跨执行恢复后的值不对：{restored}"
    plan = session.prepare_submit(numbers[go])
    shown = {field["name"]: field["value"] for field in plan.fields}
    if shown.get("nick") != "自检用户" or shown.get("city") != "上海":
        return False, f"提交计划不对：{shown}"

    # 构建期没有宿主：核销换成直接放行，其余流程（摘要比对、只放行目标网站）照真的走
    original = _interact._host_consume
    _interact._host_consume = lambda _digest: None
    try:
        after = session.submit()
    finally:
        _interact._host_consume = original
    session.close()

    submitted = [parse_qs(body) for path, body in _POSTS if path == "/submit"]
    if len(_POSTS) != 1 or not submitted:
        return False, f"服务端收到的写请求不对：{_POSTS}"
    if submitted[0].get("nick") != ["自检用户"] or submitted[0].get("city") != ["sh"]:
        return False, f"服务端收到的值不对：{submitted[0]}"
    return True, f"提交后到了 {after.url}，服务端收到 1 个写请求"


def _check_password_refused(login_url: str) -> tuple[bool, str]:
    from . import _interact

    _new_run()
    session = _interact.open_session(login_url)
    view = session.look()
    password = [mark.number for mark in view.marks if mark.kind == "password"]
    try:
        if not password:
            return False, "没有认出密码框"
        try:
            session.type(password[0], "not-a-password")
        except _interact.BrowserError as error:
            return True, str(error)
        return False, "密码框被填了"
    finally:
        session.close()


def _gif_frames(path: str) -> int:
    from PIL import Image

    with Image.open(path) as gif:
        return int(getattr(gif, "n_frames", 1))


if __name__ == "__main__":
    sys.exit(main())
