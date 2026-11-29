"""可以用浏览器打开哪些东西：协议、路径与网络隔离的校验

这里只有纯逻辑，不依赖 Playwright，也不依赖 Pillow：本机没有装浏览器时也能跑。
"""

import os
from urllib.parse import unquote, urlparse

# 沙盒里模型看到的共享目录；用例会把它指到临时目录
SHARED_ROOT = "/app/shared"

_ISOLATION_ENV = "NEKRO_SANDBOX_ISOLATED"
_SELFCHECK_ENV = "NEKRO_BROWSER_SELFCHECK"

_ISOLATION_MISSING_MESSAGE = (
    "当前沙盒没有装上网络隔离，出于安全考虑不能使用浏览器。请如实告诉用户，由管理员检查沙盒网络隔离。"
)


class BrowserError(Exception):
    """浏览器相关的错误，消息一律是给模型看的中文说明"""


def check_isolation() -> None:
    """沙盒网络隔离没装上时拒绝启动浏览器

    这道检查防的是**误用**，不防恶意代码：沙盒里的代码本来就能直接调 Playwright 或
    requests，绕开这个模块。真正的边界是宿主的 iptables，它拦掉内网与元数据地址。
    这里只是让模型在隔离失效时拿到一句人话，而不是把网页里的 JS 放进一个能扫内网的环境。

    构建期自检例外：镜像构建时容器没有 NetworkMode，用自检变量单独放行。

    Raises:
        BrowserError: 环境变量不是 "1"，且不在构建期自检里
    """
    if os.environ.get(_ISOLATION_ENV) == "1":
        return
    if os.environ.get(_SELFCHECK_ENV) == "1":
        return
    raise BrowserError(_ISOLATION_MISSING_MESSAGE)


def resolve_target(target: str) -> str:
    """把模型给的目标翻译成可以交给浏览器的 URL

    Args:
        target: http(s) 链接、file:// URL，或以 `/`、`./` 开头的沙盒内路径

    Returns:
        交给浏览器的 URL；本地文件一律换成解析后的真实路径

    Raises:
        BrowserError: 协议不允许，或路径不在共享目录里、不是普通文件
    """
    raw = target if isinstance(target, str) else ""
    if not raw:
        raise BrowserError("要打开的地址是空的，请给出完整链接")

    lowered = raw.lower()
    if lowered.startswith(("http://", "https://")):
        return raw

    if lowered.startswith("file://") or raw.startswith(("/", "./")):
        path = _local_path(raw)
        real_root = os.path.realpath(SHARED_ROOT)
        # 先按系统口径解析链接，再判落在哪里：符号链接指到共享目录外面时必须被拒
        real_path = os.path.realpath(path)
        if not _is_within(real_path, real_root):
            raise BrowserError("只能打开 /app/shared 下的本地文件，这个路径不在共享目录里")
        if not os.path.isfile(real_path):
            raise BrowserError("这个本地文件不存在，或者不是普通文件")
        return f"file://{real_path}"

    raise BrowserError(
        "只能打开 http(s) 链接或 /app/shared 下的本地文件；data:、javascript:、"
        "chrome://、about:、ftp: 这类地址都不支持",
    )


def _local_path(raw: str) -> str:
    """从 file:// URL 或裸路径里取出本地路径"""
    if not raw.lower().startswith("file://"):
        return raw
    parsed = urlparse(raw)
    # file://host/path 只接受空主机或 localhost；别的写法拒绝，避免把远程主机当成路径
    if parsed.netloc not in ("", "localhost"):
        raise BrowserError("file:// 地址里不能带远程主机名，只能打开本机共享目录里的文件")
    path = unquote(parsed.path)
    # Windows 的 file:// URL 形如 file:///C:/x，取出来是 /C:/x，realpath 会把它当成盘符相对路径
    if os.name == "nt" and len(path) > 2 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return path


def _is_within(path: str, root: str) -> bool:
    """按解析后的真实路径判断 path 是否落在 root 之内

    用 normcase 比较，Windows 上大小写不同也算同一个路径；Linux 上不受影响。
    """
    normalized_path = os.path.normcase(os.path.normpath(path))
    normalized_root = os.path.normcase(os.path.normpath(root))
    try:
        return os.path.commonpath([normalized_path, normalized_root]) == normalized_root
    except ValueError:
        # 不同盘符 / 一个是相对一个是绝对，commonpath 会抛 ValueError
        return False
