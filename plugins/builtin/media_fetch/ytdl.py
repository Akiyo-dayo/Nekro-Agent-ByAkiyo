"""yt-dlp 的薄封装：搜 YouTube、列频道投稿、下载单个视频，以及把它的异常分成人话

yt-dlp 是同步库，这里的函数都是同步的，由调用方放进 `asyncio.to_thread`。整体时限由调用方的
`asyncio.timeout` 管；线程取消不掉，所以下载另有一道 `cancel` 事件，进度回调看到它就中止下载。

## 出站与安全

- 只跑站点专用的解析器，**关掉通用解析器（generic）**：通用解析器会抓模型给的任意网页、跟着里面的嵌入地址走，
  是最直接的「借 NA 打内网」的路。直链视频文件不经 yt-dlp，由 `fetch.py` 用带下载防护的客户端下载。
- 不读任何 cookie、不登录、不读用户配置文件、不写缓存目录。
- 代理只用系统设置里的默认代理（调用方传进来）；没配就按进程环境变量。

## 文件

格式优先 720P 以内的单文件 MP4；没有的话取 720P 以内的视频流 + 音频流，用 ffmpeg 合并成 MP4。找不到 ffmpeg 时只取
单文件格式（不合并）。只写到调用方给的临时目录。
"""

import re
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadCancelled, GeoRestrictedError, UnsupportedError

from nekro_agent.core.logger import get_sub_logger

logger = get_sub_logger("media_fetch")

# 有 ffmpeg 时：720P 以内的单文件 MP4 → 720P 以内的视频流 + 音频流合并 → 720P 以内的任意单文件 → 兜底最好的单文件
FORMAT_WITH_FFMPEG = "best[ext=mp4][height<=720]/bv*[height<=720]+ba/b[height<=720]/b"
# 没有 ffmpeg 时只取单文件（音视频在同一个文件里），不合并
FORMAT_WITHOUT_FFMPEG = "best[ext=mp4][height<=720]/b[height<=720]/b"
SOCKET_TIMEOUT_SECONDS = 20
_VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".flv")
_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com"})
_YOUTUBE_TABS = ("videos", "shorts", "streams", "featured", "playlists", "community", "about")


class MediaFetchError(RuntimeError):
    """抓取失败；`message` 是宿主写的固定文字，可以原样交给模型。`kind` 给日志与用例分类用"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass
class DownloadLimits:
    max_bytes: int
    max_duration: int
    proxy: Optional[str] = None
    ffmpeg: Optional[str] = None
    # 调用方超时后置位：进度回调看到就中止下载
    cancel: threading.Event = field(default_factory=threading.Event)
    # 进度回调发现超过大小上限时置位，好把中止说成「太大」而不是「超时」
    too_large: bool = False


@dataclass(frozen=True)
class YtdlVideo:
    """下载好的文件与元数据"""

    path: Path
    title: str
    duration: int
    height: int
    webpage_url: str


@dataclass(frozen=True)
class YtdlEntry:
    """搜索结果或频道列表里的一条（只取元数据，`extract_flat`）"""

    title: str
    url: str
    uploader: str
    duration: int
    views: Optional[int]
    upload_date: str


class _QuietLogger:
    """yt-dlp 的输出只进调试日志：它的报错文本里有完整链接，正式报错由 `classify` 换成固定文案"""

    def debug(self, msg: str) -> None:
        if not msg.startswith("[debug] "):
            logger.debug(f"yt-dlp: {msg[:300]}")

    def info(self, msg: str) -> None:
        logger.debug(f"yt-dlp: {msg[:300]}")

    def warning(self, msg: str) -> None:
        logger.debug(f"yt-dlp 警告: {msg[:300]}")

    def error(self, msg: str) -> None:
        logger.debug(f"yt-dlp 错误: {msg[:300]}")


def find_ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg")


def base_options(proxy: Optional[str]) -> Dict[str, Any]:
    """所有调用共用的参数：不登录、不读 cookie、不写缓存、只用站点专用解析器"""
    options: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "no_color": True,
        "logger": _QuietLogger(),
        "noplaylist": True,
        "cachedir": False,
        "cookiefile": None,
        "allowed_extractors": ["default", "-generic"],
        "socket_timeout": SOCKET_TIMEOUT_SECONDS,
        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 1,
    }
    if proxy:
        options["proxy"] = proxy
    return options


def _first_entry(info: Dict[str, Any]) -> Dict[str, Any]:
    """`noplaylist` 之后个别站点仍回一个只含一条的列表：取第一条"""
    entries = info.get("entries")
    if entries:
        for entry in entries:
            if isinstance(entry, dict):
                return entry
    return info


def estimated_size(info: Dict[str, Any]) -> int:
    """选中格式的预估大小（字节）；拿不到返回 0"""
    formats = info.get("requested_formats") or [info]
    total = 0
    for item in formats:
        if not isinstance(item, dict):
            continue
        size = item.get("filesize") or item.get("filesize_approx")
        if isinstance(size, (int, float)) and size > 0:
            total += int(size)
    return total


def _output_file(workdir: Path) -> Optional[Path]:
    """临时目录里最大的那个视频文件（下载中途的 .part 之类不算）"""
    candidates = [
        path
        for path in workdir.iterdir()
        if path.is_file() and path.suffix.lower() in _VIDEO_SUFFIXES and path.stat().st_size > 0
    ]
    return max(candidates, key=lambda path: path.stat().st_size) if candidates else None


def _progress_hook(limits: DownloadLimits) -> Callable[[Dict[str, Any]], None]:
    def hook(status: Dict[str, Any]) -> None:
        if limits.cancel.is_set():
            raise DownloadCancelled("下载超时")
        downloaded = status.get("downloaded_bytes") or 0
        if isinstance(downloaded, (int, float)) and downloaded > limits.max_bytes:
            limits.too_large = True
            raise DownloadCancelled("超过大小上限")

    return hook


def too_long(duration: int, max_duration: int) -> MediaFetchError:
    return MediaFetchError(
        "limit",
        f"视频时长 {duration // 60} 分 {duration % 60} 秒，超过上限 {max_duration // 60} 分钟，没有下载；可以改发视频链接",
    )


def too_large(size: int, max_bytes: int) -> MediaFetchError:
    shown = f"约 {size / 1024 / 1024:.0f} MB，" if size else ""
    return MediaFetchError(
        "limit", f"视频{shown}超过大小上限 {max_bytes // (1024 * 1024)} MB，没有下载；可以改发视频链接"
    )


def download_sync(url: str, workdir: Path, limits: DownloadLimits) -> YtdlVideo:
    """先取元数据判时长与预估大小，没超才下载；文件只写进 `workdir`

    Raises:
        MediaFetchError: 超上限、直播、或 yt-dlp 失败（已分好类）
    """
    options = base_options(limits.proxy)
    options.update(
        {
            "format": FORMAT_WITH_FFMPEG if limits.ffmpeg else FORMAT_WITHOUT_FFMPEG,
            "outtmpl": "%(id).60B.%(ext)s",
            "paths": {"home": str(workdir), "temp": str(workdir)},
            "restrictfilenames": True,
            "max_filesize": limits.max_bytes,
            "progress_hooks": [_progress_hook(limits)],
            "overwrites": True,
        }
    )
    if limits.ffmpeg:
        options["ffmpeg_location"] = limits.ffmpeg
        options["merge_output_format"] = "mp4"
    try:
        with YoutubeDL(options) as ydl:
            raw = ydl.extract_info(url, download=False)
            if not isinstance(raw, dict):
                raise MediaFetchError("unavailable", "这个链接里没有找到视频")
            info = _first_entry(raw)
            if info.get("is_live"):
                raise MediaFetchError("live", "这是正在进行的直播，不能下载；可以改发直播间链接")
            duration = int(info.get("duration") or 0)
            if duration > limits.max_duration:
                raise too_long(duration, limits.max_duration)
            size = estimated_size(info)
            if size > limits.max_bytes:
                raise too_large(size, limits.max_bytes)
            ydl.process_ie_result(info, download=True)
    except MediaFetchError:
        raise
    except Exception as e:  # noqa: BLE001 - yt-dlp 的异常种类很多，统一分类成人话
        raise classify(e, limits) from None
    output = _output_file(workdir)
    if output is None:
        # `max_filesize` 在知道大小时不下载、也不报错，只会什么都不留
        raise too_large(0, limits.max_bytes)
    return YtdlVideo(
        path=output,
        title=str(info.get("title") or ""),
        duration=duration,
        height=int(info.get("height") or 0),
        webpage_url=str(info.get("webpage_url") or url),
    )


def _flat_entries(info: Any, count: int) -> List[YtdlEntry]:
    entries: List[YtdlEntry] = []
    for entry in (info.get("entries") or []) if isinstance(info, dict) else []:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("webpage_url") or entry.get("url") or "")
        video_id = str(entry.get("id") or "")
        if not url.lower().startswith(("http://", "https://")) and video_id:
            url = f"https://www.youtube.com/watch?v={video_id}"
        views = entry.get("view_count")
        entries.append(
            YtdlEntry(
                title=str(entry.get("title") or ""),
                url=url,
                uploader=str(entry.get("channel") or entry.get("uploader") or ""),
                duration=int(entry.get("duration") or 0),
                views=int(views) if isinstance(views, (int, float)) else None,
                upload_date=str(entry.get("upload_date") or ""),
            )
        )
        if len(entries) >= count:
            break
    return entries


def search_youtube_sync(keyword: str, count: int, proxy: Optional[str]) -> List[YtdlEntry]:
    """`ytsearchN:关键词`，只取元数据"""
    options = base_options(proxy)
    options.update({"extract_flat": "in_playlist", "skip_download": True, "noplaylist": False})
    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(f"ytsearch{count}:{keyword}", download=False)
    except Exception as e:  # noqa: BLE001
        raise classify(e) from None
    return _flat_entries(info, count)


def youtube_channel_url(uploader: str) -> Optional[str]:
    """`@handle`、频道链接 -> 频道「视频」页；认不出来返回 None"""
    text = uploader.strip()
    if text.startswith("@") and 1 < len(text) <= 101 and all(c.isalnum() or c in "._-" for c in text[1:]):
        return f"https://www.youtube.com/{text}/videos"
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or host not in _YOUTUBE_HOSTS:
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    if not segments:
        return None
    if segments[0].startswith("@"):
        base = segments[:1]
    elif segments[0] in ("channel", "c", "user") and len(segments) >= 2:
        base = segments[:2]
    else:
        return None
    return "https://www.youtube.com/" + "/".join(base) + "/videos"


def list_youtube_channel_sync(
    channel_url: str, count: int, proxy: Optional[str]
) -> Tuple[List[YtdlEntry], Optional[int], str]:
    """频道「视频」页的前 N 条，返回 (条目, 总数（拿得到时）, 频道名)"""
    options = base_options(proxy)
    options.update({"extract_flat": "in_playlist", "skip_download": True, "noplaylist": False, "playlistend": count})
    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(channel_url, download=False)
    except Exception as e:  # noqa: BLE001
        raise classify(e) from None
    if not isinstance(info, dict):
        raise MediaFetchError("unavailable", "这个频道没有返回视频列表")
    total = info.get("playlist_count")
    name = str(info.get("channel") or info.get("uploader") or info.get("title") or "")
    return _flat_entries(info, count), int(total) if isinstance(total, int) else None, name


# 报错文本里的关键词 -> (分类, 给模型的话)。按顺序匹配，先到先得：「确认不是机器人」虽然也有 sign in，
# 但它是风控，必须排在登录之前
_CLASSIFY_RULES: Tuple[Tuple[Tuple[str, ...], str, str], ...] = (
    (
        (
            "not a bot",
            "not a robot",
            "http error 412",
            "http error 429",
            "too many requests",
            "rate-limit",
            "rate limit",
        ),
        "risk",
        "视频网站的风控 / 限流拦下了这次请求（不是登录问题），过一会儿再试，或者改发视频链接",
    ),
    (
        ("available in your country", "geo restrict", "geo-restrict", "地区"),
        "geo",
        "这个视频有地区限制，NA 所在网络看不了；可以改发视频链接",
    ),
    (
        ("private video", "video is private", "私密"),
        "private",
        "这是私密视频，公开途径拿不到",
    ),
    (
        ("members-only", "members only", "join this channel", "premium", "大会员", "付费", "paid", "purchase"),
        "paywall",
        "这是会员 / 付费内容，需要登录且有相应会员才能看，NA 不登录拿不到；可以改发视频链接",
    ),
    (
        (
            "confirm your age",
            "age-restricted",
            "age restricted",
            "sign in",
            "log in",
            "login",
            "registered users",
            "authentication",
            "cookies",
        ),
        "login",
        "这个视频确实要登录才能看（例如年龄限制），NA 不登录拿不到；可以改发视频链接",
    ),
    (
        ("unsupported url", "no suitable extractor"),
        "unsupported",
        "这个链接不是支持的视频页（或网站不在支持列表里）；如果是视频文件直链，链接要以 .mp4 / .webm 之类结尾",
    ),
    (
        # 「Requested format is not available」是选不到格式，不是视频没了：要排在下面那条之前
        ("requested format",),
        "format",
        "这个视频没有能下载的合适格式；可以改发视频链接",
    ),
    (
        # YouTube 对不存在的 ID 报「This video is unavailable」，新版页面写「This content isn't available」
        (
            "video unavailable",
            "is unavailable",
            "is not available",
            "isn't available",
            "isn’t available",
            "no longer available",
            "has been removed",
            "removed by",
            "has been terminated",
            "http error 404",
            "does not exist",
            "deleted",
            "已删除",
            "不存在",
        ),
        "unavailable",
        "视频不存在或已下架",
    ),
    (
        ("timed out", "timeout"),
        "network",
        "连视频网站超时了，稍后再试",
    ),
)


_URL_IN_TEXT = re.compile(r"https?://\S+", re.IGNORECASE)


def classify(error: BaseException, limits: Optional[DownloadLimits] = None) -> MediaFetchError:
    """yt-dlp 的异常 -> 分好类的 `MediaFetchError`；只有确实是登录墙才说要登录"""
    if limits is not None and isinstance(error, DownloadCancelled):
        if limits.too_large:
            return too_large(0, limits.max_bytes)
        return MediaFetchError("timeout", "下载超时，已中止；可以改发视频链接")
    cause = getattr(error, "exc_info", None)
    inner = cause[1] if isinstance(cause, tuple) and len(cause) >= 2 else None
    for candidate in (error, inner):
        if isinstance(candidate, GeoRestrictedError):
            return MediaFetchError("geo", _CLASSIFY_RULES[1][2])
        if isinstance(candidate, UnsupportedError):
            return MediaFetchError("unsupported", _CLASSIFY_RULES[5][2])
    text = f"{error} {inner or ''}".lower()
    for keywords, kind, message in _CLASSIFY_RULES:
        if any(keyword in text for keyword in keywords):
            return MediaFetchError(kind, message)
    # 记下去掉链接的报错原文，下次认不出来时看日志就能补规则（给模型的话仍是固定文案）
    excerpt = _URL_IN_TEXT.sub("<链接>", str(inner or error))[:200]
    logger.info(f"yt-dlp 失败，没认出原因: {type(error).__name__}: {excerpt}")
    return MediaFetchError("failed", f"下载失败（{type(inner or error).__name__}）；可以改发视频链接")
