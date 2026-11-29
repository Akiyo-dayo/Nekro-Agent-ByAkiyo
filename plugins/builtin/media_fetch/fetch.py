"""把一个视频页链接下载成 MP4，落进当前频道的上传目录

三条路，按链接分：

1. **B 站视频页 / b23.tv 短链**：先走共享模块的 `resolve_playable_mp4` 拿 MP4 直链再直接下载（快、稳，不登录 720P 以内）；
   接口拿不到（风控、要登录的会员视频……）或者下载失败，再交给 yt-dlp。超上限就直接停，不再试 yt-dlp。
2. **视频文件直链**（路径以 .mp4 / .webm 之类结尾）：用带下载防护的客户端直接下载。yt-dlp 的通用解析器关掉了
   （见 `ytdl.py`），直链靠这条路。
3. **其它网站**：yt-dlp（站点专用解析器），先取元数据判时长与预估大小，没超才下载。

## 出站

模型给的链接等同外人可控：先过租户出站判据（`assert_tenant_endpoint_url_safe`，拒内网、拒非 http(s)，
不认 `ALLOW_PRIVATE_NETWORK_DOWNLOAD`），与信息摄入读网页同一个口径。直链下载每一跳都复检、建连接走
`download_http_transport(tenant=True)`；B 站接口给的视频流地址按下载素材的判据（`assert_download_url_safe`）。
被拒时「解析不到」与「指向内网」说成同一句，原因只进日志。

## 文件

先写进临时目录，下完、核对过大小再挪进频道的上传目录（沙盒里是 `/app/uploads/<文件名>`）。临时目录随即删掉；
yt-dlp 的线程在超时后取消不掉，那份临时目录等线程自己结束再删。
"""

import asyncio
import hashlib
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Optional, TypeVar
from urllib.parse import urljoin, urlsplit

import aiofiles
import httpx

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.services import bilibili_public
from nekro_agent.tools.common_util import (
    UnsafeDownloadUrlError,
    assert_download_url_safe,
    assert_tenant_endpoint_url_safe,
    tenant_target_unavailable_message,
)
from nekro_agent.tools.path_convertor import safe_upload_file_name
from nekro_agent.tools.tenant_egress import download_http_transport
from nekro_agent.tools.untrusted_content import echo_inline

from . import ytdl
from .ytdl import DownloadLimits, MediaFetchError, too_large, too_long

logger = get_sub_logger("media_fetch")

T = TypeVar("T")

MAX_URL_CHARS = 2048
URL_SUBJECT = "视频链接"
DIRECT_SUFFIXES = (".mp4", ".webm", ".mov", ".m4v", ".mkv")
MAX_REDIRECTS = 5
_READ_TIMEOUT_SECONDS = 30.0
_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
_DIRECT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
}


@dataclass(frozen=True)
class FetchLimits:
    max_bytes: int
    max_duration: int
    timeout: float
    proxy: Optional[str] = None


@dataclass(frozen=True)
class FetchedVideo:
    """下载好的视频；`path` 已经在频道的上传目录里。`duration` 拿不到时为 0，标题是外部文本"""

    path: Path
    title: str
    duration: int
    size: int
    quality: str
    source: str
    page_url: str


def safe_url_for_log(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<invalid-url>"
    return f"{parts.scheme}://{host}{port}{parts.path}"


def normalize_url(url: Any) -> str:
    """只做形状检查（不联网）：http(s)、长度。不合格抛 ValueError，回显经 `echo_inline`"""
    target = url.strip() if isinstance(url, str) else ""
    if not target.lower().startswith(("http://", "https://")):
        raise ValueError(f"只能给 http:// 或 https:// 开头的视频页链接，收到的是 {echo_inline(target)}")
    if len(target) > MAX_URL_CHARS:
        raise ValueError(f"链接太长，最多 {MAX_URL_CHARS} 个字符")
    return target


async def check_url(url: str) -> None:
    """模型给的链接按租户出站判据预检；被拒与解析不到说成同一句"""
    try:
        await assert_tenant_endpoint_url_safe(url, subject=URL_SUBJECT)
    except UnsafeDownloadUrlError as e:
        logger.warning(f"视频链接被出站防护拒绝: {safe_url_for_log(url)}: {e}")
        raise MediaFetchError("refused", tenant_target_unavailable_message(URL_SUBJECT)) from None


def is_direct_file(url: str) -> bool:
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    return PurePosixPath(path).suffix.lower() in DIRECT_SUFFIXES


def stream_client(headers: Mapping[str, str], *, tenant: bool) -> httpx.AsyncClient:
    """下载视频流用的客户端：不跟重定向（逐跳复检由调用方做），建连接固定校验过的地址（用例换成假传输层）"""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(_READ_TIMEOUT_SECONDS),
        follow_redirects=False,
        transport=download_http_transport(tenant=tenant),
        trust_env=False,
        headers=dict(headers),
    )


async def _check_hop(url: str, *, tenant: bool) -> None:
    try:
        if tenant:
            await assert_tenant_endpoint_url_safe(url, subject=URL_SUBJECT)
        else:
            await assert_download_url_safe(url)
    except UnsafeDownloadUrlError as e:
        logger.warning(f"视频下载被出站防护拒绝: {safe_url_for_log(url)}: {e}")
        raise MediaFetchError("refused", tenant_target_unavailable_message(URL_SUBJECT)) from None


async def download_stream(
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    headers: Mapping[str, str],
    tenant: bool,
    expect_video: bool = False,
) -> int:
    """流式下载到 dest，边下边计数，超限立刻中止；返回字节数

    `expect_video` 时对方回的是网页（`text/html`）就报「不是视频文件」。错误文案不带 URL（查询串里常有签名）。
    """
    current = url
    async with stream_client(headers, tenant=tenant) as client:
        for _hop in range(MAX_REDIRECTS + 1):
            await _check_hop(current, tenant=tenant)
            try:
                async with client.stream("GET", current) as response:
                    if response.status_code in _REDIRECT_STATUS:
                        location = response.headers.get("location", "")
                        if not location:
                            raise MediaFetchError("network", "视频链接返回了跳转，但没有目标地址")
                        current = urljoin(current, location)
                        continue
                    if response.status_code != 200:
                        raise MediaFetchError("network", f"下载视频失败，对方返回 HTTP {response.status_code}")
                    content_type = response.headers.get("content-type", "").lower()
                    if expect_video and content_type.startswith(("text/html", "application/xhtml")):
                        raise MediaFetchError("unsupported", "这个链接返回的是网页，不是视频文件")
                    declared = response.headers.get("content-length", "")
                    if declared.isdigit() and int(declared) > max_bytes:
                        raise too_large(int(declared), max_bytes)
                    received = 0
                    async with aiofiles.open(dest, "wb") as output:
                        async for chunk in response.aiter_bytes():
                            received += len(chunk)
                            if received > max_bytes:
                                raise too_large(0, max_bytes)
                            await output.write(chunk)
                    if received == 0:
                        raise MediaFetchError("unavailable", "下载到的视频文件是空的")
                    return received
            except UnsafeDownloadUrlError as e:
                # 建连接那一步按判据拒了（两次解析之间改口等）：与预检同一句
                logger.warning(f"视频下载在建连接时被拒: {safe_url_for_log(current)}: {e}")
                raise MediaFetchError("refused", tenant_target_unavailable_message(URL_SUBJECT)) from None
            except httpx.HTTPError as e:
                raise MediaFetchError("network", f"下载视频失败（{type(e).__name__}）") from None
    raise MediaFetchError("network", f"视频链接跳转超过 {MAX_REDIRECTS} 次")


def _quality_label(height: int) -> str:
    return f"{height}P" if height > 0 else "未知清晰度"


async def _bilibili_fast(url: str, workdir: Path, limits: FetchLimits) -> Optional[FetchedVideo]:
    """B 站快路径；接口拿不到或下载失败返回 None（交给 yt-dlp），超上限直接抛"""
    try:
        stream = await bilibili_public.resolve_playable_mp4(url)
    except bilibili_public.BiliPublicError as e:
        logger.info(f"B 站公开接口没拿到可播放的 MP4，改用 yt-dlp: {type(e).__name__}")
        return None
    if stream.duration > limits.max_duration:
        raise too_long(stream.duration, limits.max_duration)
    if stream.size > limits.max_bytes:
        raise too_large(stream.size, limits.max_bytes)
    dest = workdir / f"{stream.bvid or 'bilibili'}.mp4"
    try:
        size = await download_stream(stream.url, dest, max_bytes=limits.max_bytes, headers=stream.headers, tenant=False)
    except MediaFetchError as e:
        if e.kind == "limit":
            raise
        logger.info(f"B 站视频流下载失败，改用 yt-dlp: {e.kind}")
        return None
    return FetchedVideo(
        path=dest,
        title=stream.title,
        duration=stream.duration,
        size=size,
        quality=stream.quality_label,
        source="bilibili",
        page_url=stream.page_url,
    )


async def _direct(url: str, workdir: Path, limits: FetchLimits) -> FetchedVideo:
    suffix = PurePosixPath(urlsplit(url).path).suffix.lower() or ".mp4"
    dest = workdir / f"video{suffix}"
    size = await download_stream(
        url, dest, max_bytes=limits.max_bytes, headers=_DIRECT_HEADERS, tenant=True, expect_video=True
    )
    name = PurePosixPath(urlsplit(url).path).name
    return FetchedVideo(
        path=dest, title=name, duration=0, size=size, quality=_quality_label(0), source="direct", page_url=url
    )


class _Workdir:
    """临时目录；yt-dlp 线程超时后还在跑时由线程结束的回调来删"""

    def __init__(self) -> None:
        self.path = Path(tempfile.mkdtemp(prefix="na-media-"))
        self.handed_to_thread = False

    def remove(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)


async def _in_thread(func: Callable[..., T], *args: Any, cancel: threading.Event, workdir: _Workdir) -> T:
    """放进线程跑；外层超时取消时置位 `cancel`，并把临时目录交给线程结束时删"""
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, func, *args)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        cancel.set()
        workdir.handed_to_thread = True

        def _finished(done: "asyncio.Future[T]") -> None:
            if not done.cancelled():
                done.exception()  # 取走异常，免得事件循环报「异常没人取」
            workdir.remove()

        future.add_done_callback(_finished)
        raise


async def _ytdlp(url: str, workdir: _Workdir, limits: FetchLimits) -> FetchedVideo:
    download_limits = DownloadLimits(
        max_bytes=limits.max_bytes,
        max_duration=limits.max_duration,
        proxy=limits.proxy,
        ffmpeg=ytdl.find_ffmpeg(),
    )
    video = await _in_thread(
        ytdl.download_sync, url, workdir.path, download_limits, cancel=download_limits.cancel, workdir=workdir
    )
    size = video.path.stat().st_size
    if size > limits.max_bytes:
        raise too_large(size, limits.max_bytes)
    return FetchedVideo(
        path=video.path,
        title=video.title,
        duration=video.duration,
        size=size,
        quality=_quality_label(video.height),
        source="yt-dlp",
        page_url=video.webpage_url,
    )


def _target_name(url: str, suffix: str) -> str:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:10]
    return safe_upload_file_name(f"video_{int(time.time())}_{digest}{suffix}") or f"video_{digest}.mp4"


async def fetch_video(url: str, dest_dir: Path, limits: FetchLimits) -> FetchedVideo:
    """下载 `url` 里的视频，落进 `dest_dir`（频道的上传目录）

    `url` 应已经过 `normalize_url` 与 `check_url`。整次（取元数据、下载、合并、挪文件）共用 `limits.timeout`。

    Raises:
        MediaFetchError: 超上限、被拒、超时、下载失败（已分好类，文案可以原样交给模型）
    """
    workdir = _Workdir()
    try:
        try:
            async with asyncio.timeout(limits.timeout):
                video: Optional[FetchedVideo] = None
                if bilibili_public.is_bilibili_link(url):
                    video = await _bilibili_fast(url, workdir.path, limits)
                if video is None and is_direct_file(url) and not bilibili_public.is_bilibili_link(url):
                    video = await _direct(url, workdir.path, limits)
                if video is None:
                    video = await _ytdlp(url, workdir, limits)
        except TimeoutError:
            raise MediaFetchError("timeout", f"下载超过 {int(limits.timeout)} 秒，已中止；可以改发视频链接") from None
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = dest_dir / _target_name(url, video.path.suffix.lower() or ".mp4")
        await asyncio.to_thread(shutil.move, str(video.path), str(target))
        logger.info(f"视频已下载: {safe_url_for_log(url)} -> {target.name}（{video.source}，{video.size} 字节）")
        return FetchedVideo(
            path=target,
            title=video.title,
            duration=video.duration,
            size=video.size,
            quality=video.quality,
            source=video.source,
            page_url=video.page_url,
        )
    finally:
        if not workdir.handed_to_thread:
            workdir.remove()
