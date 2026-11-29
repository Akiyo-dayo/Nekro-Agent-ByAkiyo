import hashlib
import os
import re
import stat
import sys
import uuid
from enum import Enum
from pathlib import Path
from typing import Optional, Sequence, Tuple

from nekro_agent.core import os_env
from nekro_agent.core.logger import logger
from nekro_agent.core.os_env import SANDBOX_SHARED_HOST_DIR, USER_UPLOAD_DIR


def sanitize_chat_key_for_path(chat_key: str) -> str:
    """将 chat_key 规整为文件系统 / Docker 卷路径安全的目录名。

    多数适配器的 chat_key 仅含 ``[a-zA-Z0-9_.-]``，此函数对其为恒等变换；
    但部分适配器（如 wechat_ilink_multi）的 chat_key 含 ``:`` 等字符，直接作为
    Docker 卷 ``源:目标:模式`` 的路径片段会破坏挂载语义，且与已做清洗的挂载源不一致，
    导致写入目录与沙盒挂载目录错位、入站文件在沙盒内不可见。

    注意：此处的正则必须与 ``services/sandbox/runner.py:_sanitize_docker_name_part``
    保持一致，否则上传写入路径与沙盒挂载源会再次错位。
    """
    sanitized = re.sub(r"[^a-zA-Z0-9_.-]", "_", chat_key)
    return sanitized or "unknown"


class PathLocation(Enum):
    """路径位置枚举"""

    UPLOADS = "uploads"
    SHARED = "shared"


def assert_path_within(base_dir: Path, target_path: Path) -> Path:
    """确认宿主机路径确实落在允许的根目录内，否则拒绝

    沙盒路径由模型生成的代码提供，`/app/shared/../../configs/nekro-agent.yaml`
    这类写法在纯词法拼接下会指向 NekroAgent 自己的配置文件——里面是平台方全部模型组的
    `API_KEY`。`Path.is_relative_to()` 只做词法比较、`Path(*parts)` 也不消解 `..`，
    因此必须在拼接完成后统一 `resolve()` 再做归属校验：`resolve()` 同时消解 `..`
    与符号链接，能一并挡住「在共享目录里放一个指向宿主机任意位置的软链」这条绕过。

    Args:
        base_dir: 允许访问的根目录
        target_path: 拼接得到的宿主机路径

    Returns:
        校验通过的宿主机路径（保持传入形态，不替换为 resolve 结果，避免影响既有的路径比较）

    Raises:
        ValueError: 目标路径逃出了根目录
    """
    resolved_base = base_dir.resolve()
    resolved_target = target_path.resolve()
    if not resolved_target.is_relative_to(resolved_base):
        logger.warning(f"拒绝越界路径访问: {target_path} 不在 {base_dir} 内")
        raise ValueError(f'路径 "{target_path}" 越出了允许访问的目录范围')
    return target_path


class UnsafeUploadPathError(ValueError):
    """落盘目标不在上传目录里"""


# Windows 上有特殊含义的字符：`:` 是盘符与 NTFS 备用数据流，其余是保留字符
_UPLOAD_NAME_FORBIDDEN_CHARS = frozenset('<>:"|?*')

# Windows 的保留设备名：不管有没有后缀（`NUL.txt`）都会被当成设备，写入「成功」但没有文件。
# `COM¹` 这类上标数字在较新的 Windows 上同样保留；`CONIN$` / `CONOUT$` 是控制台设备
_WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{device}{digit}" for device in ("COM", "LPT") for digit in "123456789¹²³"},
)


def _is_reserved_device_name(name: str) -> bool:
    """文件名（第一个点之前的部分，去掉尾部空格）是不是 Windows 保留设备名，不分大小写"""
    return name.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_DEVICE_NAMES


def safe_upload_file_name(file_name: str) -> str:
    """把调用方给的文件名收成上传目录里的「一个文件名」

    文件名常常来自外部：协议端上报的附件名、聊天平台里发件人自己起的文件名。原样拼进
    `USER_UPLOAD_DIR/<会话>/` 的话，`../../x` 或一个绝对路径就能把文件写到上传目录之外
    （`Path("a") / "/etc/x"` 直接得到 `/etc/x`）。这里只留最后一段（`/` 与 `\\` 都算分隔符），
    去掉控制字符与 Windows 保留字符；收完是空串时返回空串，调用方照旧退回按内容哈希命名。

    同时收掉末尾的点和空格，并把 Windows 的保留设备名按空串处理：这两条与平台无关，在所有平台
    上一视同仁，好让同一个文件名在 Linux 容器与 Windows 宿主上落成同一个名字。
    """
    name = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if char >= " " and char != "\x7f" and char not in _UPLOAD_NAME_FORBIDDEN_CHARS)
    # 按 UTF-8 字节截：文件系统的上限是 255 字节，按字符截时中文名可以超过它，写盘报错
    name = name.strip().encode("utf-8")[:200].decode("utf-8", "ignore")
    # Windows 会静默去掉文件名末尾的点和空格，名字与磁盘上的对不上；截断也可能留下尾部空格，所以放在截断之后，反复收到稳定
    while True:
        trimmed = name.strip().rstrip(". ")
        if trimmed == name:
            break
        name = trimmed
    if not name or _is_reserved_device_name(name):
        return ""
    return name


# Linux 上已打开 fd 的符号链接目录
PROC_FD_DIR = "/proc/self/fd"


class LocalFileRefused(ValueError):
    """`open_regular_file_within` 拒绝打开；`kind` 是 unreadable / not_regular / swapped / outside 之一"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def _windows_final_path(fd: int) -> Optional[Path]:
    """Windows：按已打开文件的句柄取它的真实路径（`GetFinalPathNameByHandleW`），取不到返回 None"""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    get_final_path = getattr(ctypes, "windll").kernel32.GetFinalPathNameByHandleW
    get_final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_final_path.restype = wintypes.DWORD
    handle = msvcrt.get_osfhandle(fd)
    size = 512
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        length = get_final_path(handle, buffer, size, 0)  # FILE_NAME_NORMALIZED | VOLUME_NAME_DOS
        if length == 0:
            return None
        if length < size:
            break
        size = length + 1
    text = buffer.value
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[len("\\\\?\\UNC\\") :]
    elif text.startswith("\\\\?\\"):
        text = text[len("\\\\?\\") :]
    return Path(text)


def _darwin_fd_path(fd: int) -> Optional[Path]:
    """macOS：`fcntl(F_GETPATH)` 取已打开文件的路径"""
    import fcntl

    command = getattr(fcntl, "F_GETPATH", None)
    if command is None:
        return None
    raw = fcntl.fcntl(fd, command, bytes(4096))
    return Path(os.fsdecode(raw.split(b"\0", 1)[0]))


def opened_real_path(fd: int) -> Optional[Path]:
    """已打开 fd 的真实路径；取不到返回 None，调用方改用 (dev, ino) 核对

    按平台分支，**不看 `/proc` 存不存在**：Windows 上 `/proc/self/fd/N` 会被当成当前盘的 `\\proc\\self\\fd\\N`，
    而盘根目录普通用户就能建子目录，在那里放一个文件或链接就能让读到的“真实路径”由别人决定。

    - Linux：`/proc/self/fd/N`，内核给的，读不出来（没有挂 /proc 的容器）返回 None；
    - Windows：按文件句柄问 `GetFinalPathNameByHandleW`；
    - macOS：`fcntl(F_GETPATH)`。
    """
    try:
        if sys.platform.startswith("linux"):
            return Path(os.readlink(f"{PROC_FD_DIR}/{fd}"))
        if sys.platform == "win32":
            return _windows_final_path(fd)
        if sys.platform == "darwin":
            return _darwin_fd_path(fd)
    except (OSError, AttributeError, ValueError):
        return None
    return None


def open_regular_file_within(path: Path, roots: Sequence[Path], *, resolve_roots: bool = True) -> Tuple[int, int]:
    """打开一个普通文件，并确认**打开的那个**文件在 `roots` 之内；返回 (fd, 大小)，失败抛 `LocalFileRefused`

    路径校验与打开之间，能写这个目录的一方可以把文件或上级目录换成符号链接，所以判据落在已打开的 fd 上：

    - 不跟随最后一级符号链接（`O_NOFOLLOW`，Windows 没有）；带 `O_NONBLOCK`，换成 FIFO 时不至于把线程永久占住；
    - `fstat` 必须是普通文件；
    - 真实路径取自 fd 本身（`opened_real_path`）；取不到时先 `resolve(strict=True)` 拿真实路径，
      再要求那个位置上的文件（不跟随链接）与 fd 是同一个（dev, ino）；
    - 真实路径必须落在某个根目录里。

    `resolve_roots=False` 时根目录按原样比较：调用方给的已经是先前核对过的真实路径，再 `resolve()` 一次
    反而会跟着“核对之后被换成链接”的根目录走出去。
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    allowed = [root.resolve() for root in roots] if resolve_roots else list(roots)
    try:
        fd = os.open(path, flags)
    except OSError as e:
        raise LocalFileRefused("unreadable", "文件打不开") from e
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise LocalFileRefused("not_regular", "不是普通文件")
        real_path = opened_real_path(fd)
        if real_path is None:
            try:
                real_path = path.resolve(strict=True)
                # 不跟随链接：resolve 之后这个位置又被换成链接时，看的是链接本身，对不上 fd
                current = os.stat(real_path, follow_symlinks=False)
            except OSError as e:
                raise LocalFileRefused("swapped", "打开之后文件不见了") from e
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise LocalFileRefused("swapped", "打开的文件与路径上的文件不是同一个")
        if not any(real_path.is_relative_to(root) for root in allowed):
            logger.warning("打开的文件不在允许的目录里，已拒绝")
            raise LocalFileRefused("outside", "文件不在允许的目录里")
    except BaseException:
        os.close(fd)
        raise
    return fd, info.st_size


def _detect_path_location(path: Path) -> Optional[PathLocation]:
    """
    检测路径所属位置

    Args:
        path (Path): 需要检测的路径

    Returns:
        Optional[PathLocation]: 路径位置，如果不匹配则返回 None
    """
    try:
        path_parts = path.parts

        for part in path_parts:
            if part == PathLocation.UPLOADS.value:
                return PathLocation.UPLOADS
            if part == PathLocation.SHARED.value:
                return PathLocation.SHARED
        else:
            return None
    except Exception as e:
        logger.error(f"Path location detection error: {e}")
        return None


def convert_to_host_path(
    sandbox_path: Path,
    chat_key: str,
    container_key: Optional[str] = None,
    uploads_dir: Path = Path(USER_UPLOAD_DIR),
    shared_dir: Path = Path(SANDBOX_SHARED_HOST_DIR),
) -> Path:
    """
    将沙盒内的路径转换为宿主机路径

    Args:
        sandbox_path (Path): 沙盒内的路径
        chat_key (str): 聊天标识
        container_key (Optional[str]): 容器标识，shared 路径必需
        uploads_dir (Path): 上传文件根目录，默认使用 USER_UPLOAD_DIR
        shared_dir (Path): 共享文件根目录，默认使用 SANDBOX_SHARED_HOST_DIR

    Returns:
        Optional[Path]: 转换后的宿主机路径，如果转换失败返回 None

    Raises:
        ValueError: 当 shared 路径没有提供 container_key 时

    Examples:
        >>> # 转换绝对路径
        >>> convert_to_host_path(Path("/app/uploads/test.txt"), chat_key)
        Path("/data/uploads/nonebot-group_123456/test.txt")

        >>> # 转换相对路径
        >>> convert_to_host_path(Path("./uploads/test.txt"), chat_key)
        Path("/data/uploads/nonebot-group_123456/test.txt")

        >>> # 转换 shared 路径
        >>> convert_to_host_path(
        ...     Path("/app/shared/test.txt"),
        ...     chat_key,
        ...     container_key="container_789"
        ... )
        Path("/data/shared/container_789/test.txt")
    """

    def _validate_shared_path(key: Optional[str]) -> None:
        if not key:
            raise ValueError("Container key is required for shared paths")

    # 设置默认工作目录为 /app
    base_path = Path("/app")

    # 如果是相对路径，将其转换为绝对路径
    if not sandbox_path.is_absolute():
        sandbox_path = base_path / sandbox_path

    # 标准化路径
    clean_path = Path(*sandbox_path.parts)

    # 检测路径位置
    location = _detect_path_location(clean_path)
    if not location:
        logger.warning(f"Unable to detect path location for: {sandbox_path}")
        raise ValueError(
            f"Unable to detect path location for: {sandbox_path}, make sure your path is valid shared path or upload path",
        )

    # 获取相对路径部分
    try:
        relative_path = Path(*clean_path.parts[clean_path.parts.index(location.value) + 1 :])
        logger.debug(f"Converting path: {sandbox_path}, detected location: {location}, relative path: {relative_path}")
    except ValueError as e:
        logger.warning(f"Unable to extract relative path from: {sandbox_path}")
        raise ValueError(f"Unable to extract relative path from: {sandbox_path}") from e

    # 根据位置类型构建宿主机路径
    if location == PathLocation.UPLOADS:
        base_dir = uploads_dir / sanitize_chat_key_for_path(chat_key)
        return assert_path_within(base_dir, base_dir / relative_path)
    if location == PathLocation.SHARED:
        _validate_shared_path(container_key)
        base_dir = shared_dir / str(container_key)
        return assert_path_within(base_dir, base_dir / relative_path)
    raise ValueError(f"Invalid path location: {location}, make sure your path is valid shared path or upload path")


def resolve_channel_upload_host_path(
    host_path: str | Path,
    chat_key: str,
    uploads_dir: Optional[Path] = None,
) -> Optional[Path]:
    """宿主绝对路径落在**这个频道自己的**上传目录里时返回它的真实路径，否则返回 None

    命令输出（`CommandOutputSegment.file_path`）与插件直接调 `nekro_agent.api.message.send_image` /
    `send_file` 时，交来的常是宿主上的绝对路径（例如插件把图写到 `<上传目录>/<频道>/<插件名>/x.png`，
    命令输出物化后也落在 `<上传目录>/<频道>/` 下）。发送链路原先一律按沙盒路径换算，这类路径会被
    拼成 `<上传目录>/<频道>/<频道>/...`，必然找不到，用户收到「Invalid file path」。

    只认这个频道的上传目录：它本来就以只读方式挂进这个频道的沙盒（`/app/uploads`），沙盒代码经
    沙盒路径能发出的也就是这些文件，认它的宿主写法不会多给沙盒任何东西。别的频道的上传目录、
    上传目录之外、带 `..` 段的、经符号链接解析到本频道上传目录之外的，一律返回 None，
    调用方照旧按沙盒路径换算（`convert_to_host_path`）。

    判据：
    - 必须是绝对路径，且不带 `..` 段（`..` 前面那一级若是链接，字面规整与系统打开走的不是同一处）；
    - 字面写法（`abspath`）落在本频道上传目录的字面写法或真实路径之下；
    - `resolve(strict=True)` 之后的真实路径落在本频道上传目录的真实路径之下（挡住指向外面的链接）。

    Args:
        host_path: 调用方给的路径
        chat_key: 要发往的频道
        uploads_dir: 上传根目录；不传时调用时读 `os_env.USER_UPLOAD_DIR`

    Returns:
        Optional[Path]: 解析后的真实路径；不满足以上任一条时返回 None
    """
    raw = str(host_path)
    candidate = Path(raw)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    uploads_root = str(uploads_dir) if uploads_dir is not None else str(os_env.USER_UPLOAD_DIR)
    root_raw = str(Path(uploads_root) / sanitize_chat_key_for_path(chat_key))
    literal_root = Path(os.path.abspath(root_raw))
    real_root = Path(os.path.realpath(root_raw))
    literal = Path(os.path.abspath(raw))
    if not (literal.is_relative_to(literal_root) or literal.is_relative_to(real_root)):
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if resolved == real_root or not resolved.is_relative_to(real_root):
        logger.warning(f"拒绝按宿主路径发送: {raw} 解析后不在本频道的上传目录里")
        return None
    return resolved


def is_url_path(path: str) -> bool:
    """
    检查路径是否为URL

    Args:
        path (str): 要检查的路径

    Returns:
        bool: 是否为URL
    """
    return path.startswith(("http://", "https://"))


def convert_filename_to_sandbox_upload_path(filename: str | Path) -> Path:
    """将文件名转换为沙盒内上传文件路径

    注意：不支持多级路径

    Args:
        filename (Union[str, Path]): 文件名

    Returns:
        Path: 沙盒内路径
    """
    return Path("/app/uploads") / Path(filename).name


def convert_filename_to_sandbox_shared_path(filename: str | Path) -> Path:
    """将文件名转换为沙盒内共享文件路径

    Args:
        filename (Union[str, Path]): 文件名

    Returns:
        Path: 沙盒内路径
    """
    return Path("/app/shared") / Path(filename).name


def convert_filepath_to_sandbox_shared_path(filepath: str | Path) -> Path:
    """将文件路径转换为沙盒内共享文件路径

    Args:
        filename (Union[str, Path]): 文件名

    Returns:
        Path: 沙盒内路径
    """
    return Path("/app/shared") / filepath


def convert_filepath_to_sandbox_upload_path(filepath: str | Path) -> Path:
    """将文件路径转换为沙盒内上传文件路径

    Args:
        filepath (Union[str, Path]): 文件路径

    Returns:
        Path: 沙盒内路径
    """
    return Path("/app/uploads") / filepath


def convert_filename_to_access_path(filename: str | Path, chat_key: str) -> Path:
    """将文件名转换为访问路径

    Args:
        filename (Union[str, Path]): 文件名
        chat_key (str): 聊天频道键名

    Returns:
        Path: 访问路径
    """
    return Path(USER_UPLOAD_DIR) / sanitize_chat_key_for_path(chat_key) / Path(filename).name


def get_upload_file_path(from_chat_key: str, file_name: str = "", use_suffix: str = "", seed: str = "") -> str:
    """生成一个可用的上传文件路径

    文件名会先经 `safe_upload_file_name` 清洗；落盘目标越出上传目录时抛 `UnsafeUploadPathError`。

    Args:
        from_chat_key (str): 聊天频道ID
        file_name (str): 文件名
        use_suffix (str): 文件后缀
    """
    file_name = safe_upload_file_name(file_name)
    if not file_name:
        if not seed:
            seed = str(uuid.uuid4())
        file_name = f"{hashlib.md5(seed.encode()).hexdigest()}{use_suffix}"
    base = Path(USER_UPLOAD_DIR)
    save_path = base / sanitize_chat_key_for_path(from_chat_key) / file_name
    # 文件名清洗管不到会话目录本身：会话目录是符号链接之类的情况要在这里兜底，异常类型与
    # common_util 的四个落盘函数保持一致
    if not save_path.resolve().is_relative_to(base.resolve()):
        raise UnsafeUploadPathError("落盘目标不在上传目录里")
    save_path.parent.mkdir(parents=True, exist_ok=True)
    return str(save_path)
