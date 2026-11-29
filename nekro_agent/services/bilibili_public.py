"""B 站公开接口：不登录的搜索、UP 主投稿列表与可播放 MP4

视频分析（`plugins/builtin/video_analysis`）、媒体抓取（`plugins/builtin/media_fetch`）与订阅推送共用这一份。
全部**不登录**：B 站不登录也能搜视频、搜 UP 主、看投稿列表、拿公开视频 360P~720P 的 MP4，前提是请求像网页端
一样带 WBI 签名与匿名设备 cookie。沙盒里裸调这些接口会被 412 风控拦下，所以收在宿主这一侧。

## WBI 签名与风控

带 `wbi` 的接口按 B 站网页端的 WBI 规则签名（不登录也能算）：

1. `x/web-interface/nav` 不登录也会在 `data.wbi_img` 里给出 `img_url` / `sub_url`，取两个文件名（去掉扩展名）
   拼起来，按公开的 64 位重排表取前 32 个字符，得到 mixin_key。key 每天轮换，这里按北京时间的日期缓存；
2. 参数加上 `wts`（秒级时间戳），按 key 排序，值里去掉 `!'()*`，按 `encodeURIComponent` 的口径编码成查询串，
   接上 mixin_key 取 md5，作为 `w_rid` 附在最后。发出去的查询串就是签名用的那一串。

另外带上 `buvid3` / `buvid4` / `b_nut` 设备 cookie（从 `x/frontend/finger/spi` 取，进程内缓存）。这只是匿名的设备标识，
不是登录态；取不到也照样发请求。只发给 `api.bilibili.com`，短链与视频流都不带。

接口回 HTTP 412，或者 `code` 是 -352（签名 / 风控校验没过）、-412（请求被拦截）时，强制刷新 key 与 cookie 再试一次；
还不行就报 `UNAVAILABLE_MESSAGE`（异常类型是 `BiliRiskControlError`，调用方据此分清「被风控拦了」与别的失败）。

刷新不放大请求：

- nav / spi 的刷新串行（`asyncio.Lock` 单飞）。同时被风控的几个请求只刷新一次：等锁期间别人已经刷新过的，
  直接用新的；
- 强制刷新没取到时保留原来的 key 与 cookie，不清空（原来的可能还能用，清空了反而只能发不签名的请求）；
- 同一组接口连续 `_RISK_STREAK_LIMIT` 次风控后，这一组进入负缓存 `_RISK_BACKOFF_SECONDS`：期间不请求、不刷新，
  直接报 `UNAVAILABLE_MESSAGE`。中间有一次不是风控的回复就重新计数。分组是因为风控是按接口来的：投稿列表
  （`x/space/wbi/arc/search`）风控最严，它被拦不该连累取视频；视频信息、播放地址、播放器信息是一组，
  与原来视频分析的口径一样。

## 出站

每次请求前 `assert_download_url_safe`，建连接走 `download_http_transport`（解析一次、直连校验过的地址并核对对端），
不跟重定向，响应边读边计数。请求头是桌面浏览器 UA 与 Referer（B 站的视频流要求 Referer）；除上面的匿名设备
cookie 外不带任何凭据。

## 不可信内容

标题、简介、UP 主昵称都是外部文本：这里只做解析与去掉搜索高亮标签，交给模型之前由调用方过
`sanitize_inline_text` 并用不可信块包起来。
"""

import asyncio
import base64
import hashlib
import html
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.tools.common_util import (
    UnsafeDownloadUrlError,
    assert_download_url_safe,
    tenant_target_unavailable_message,
)
from nekro_agent.tools.tenant_egress import download_http_transport

logger = get_sub_logger("bilibili_public")

# 测试会把它换成本机假上游
API_ROOT = "https://api.bilibili.com"
REQUEST_HEADERS: Dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.86 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}

# WBI 重排表：B 站网页端脚本里的 mixinKeyEncTab，社区文档 bilibili-API-collect（docs/misc/sign/wbi.md）有收录
_MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)  # fmt: skip
_WBI_KEY_RE = re.compile(r"^[0-9A-Za-z]{32}$")
# 签名前从参数值里去掉的字符
_WBI_STRIPPED_CHARS = "!'()*"
# 风控：HTTP 412，或 code -352（签名 / 风控校验没过）、-412（请求被拦截）
_RISK_STATUS = 412
_RISK_CODES = frozenset({-352, -412})
# 投稿列表另外两种「被限流」的回复：-799 请求过于频繁、-509 请求过多。不重试，只在结果里说成被风控拦了
_SPACE_THROTTLE_CODES = frozenset({-799, -509})
# WBI key 按北京时间的日期轮换
_BEIJING_UTC_OFFSET_SECONDS = 8 * 3600
# nav / spi 没取到时，隔这么久再试；期间照样发请求（不签名或不带 cookie），由风控重试兜底
_SESSION_RETRY_AFTER_SECONDS = 300.0
# 同一组接口连续这么多次回风控（不论隔了多久、是不是重试）就进入负缓存
_RISK_STREAK_LIMIT = 3
# 负缓存时长：期间这一组接口不再请求、不强制刷新，直接报 `UNAVAILABLE_MESSAGE`
_RISK_BACKOFF_SECONDS = 600.0
# spi 给的设备标识只允许这些字符，防止拼进 Cookie 头时多出别的键
_COOKIE_VALUE_RE = re.compile(r"^[0-9A-Za-z._:%-]{1,128}$")
# 读接口用的超时；视频流的下载由调用方自己管
_READ_TIMEOUT_SECONDS = 20.0

# 风控分组（见模块说明）
RISK_GROUP_VIDEO = "video"
RISK_GROUP_SEARCH = "search"
RISK_GROUP_SPACE = "space"

_VIDEO_HOSTS = frozenset({"bilibili.com", "www.bilibili.com", "m.bilibili.com"})
_SHORT_HOSTS = frozenset({"b23.tv", "www.b23.tv"})
_SPACE_HOSTS = frozenset({"space.bilibili.com"})
_BV_PATH_RE = re.compile(r"^/video/(BV[0-9A-Za-z]{10})/?$")
_AV_PATH_RE = re.compile(r"^/video/av(\d{1,12})/?$", re.IGNORECASE)
_BARE_BV_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")
_SPACE_PATH_RE = re.compile(r"^/(\d{1,20})(?:/.*)?$")
# 接口的 JSON 响应上限
_MAX_JSON_BYTES = 4 * 1024 * 1024
# 搜索结果标题里的高亮标签 `<em class="keyword">…</em>`
_TAG_RE = re.compile(r"<[^>]{0,200}>")

# 取可播放 MP4 时依次试的清晰度：720P、480P、360P。`platform=html5` 不登录最高给到 720P
_MP4_QUALITIES = ("64", "32", "16")
_MAX_MP4_QUALITY = 64
QUALITY_LABELS: Dict[int, str] = {6: "240P", 16: "360P", 32: "480P", 64: "720P", 74: "720P60", 80: "1080P"}

# 投稿列表接口要的网页端指纹占位值：网页端上报的是 WebGL 版本与显卡名，取 base64 再去掉末尾两位。
# 这里是一份常见的匿名值（Chromium + Intel 核显），不是任何人的真实设备信息
_DM_IMG_STR = base64.b64encode(b"WebGL 1.0 (OpenGL ES 2.0 Chromium)").decode("ascii")[:-2]
_DM_COVER_IMG_STR = base64.b64encode(
    b"ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E9B) Direct3D11 vs_5_0 ps_5_0, D3D11)Google Inc. (Intel)"
).decode("ascii")[:-2]
_DM_IMG_INTER = '{"ds":[],"wh":[0,0,0],"of":[0,0,0]}'
# 投稿列表页的 web_location
_SPACE_WEB_LOCATION = "1550101"

UNAVAILABLE_MESSAGE = (
    "无法通过 B 站公开接口取得这个视频（可能需要登录、已下架、有地区限制或被风控拦下），可以换一个视频文件或直链"
)
RISK_BLOCKED_MESSAGE = (
    "B 站风控拦下了这次查询（这是接口的频率 / 指纹校验，不是登录问题），过几分钟再试，或者改用搜索视频按 UP 主昵称搜"
)
SPACE_UNAVAILABLE_MESSAGE = "B 站没有返回这个 UP 主的投稿列表：mid 可能不对，或者接口暂时出错"
SEARCH_UNAVAILABLE_MESSAGE = "B 站搜索暂时用不了（接口出错或被风控拦下），稍后再试"


class BiliPublicError(ValueError):
    """B 站公开接口失败；文案是宿主写的固定文字，可以原样交给模型

    `code` 是接口回的业务码（拿得到时），调用方据此细分原因。
    """

    def __init__(self, message: str, *, code: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code


class BiliRiskControlError(BiliPublicError):
    """被风控拦下（重试之后还是 412 / -352 / -412，或者这一组接口正在负缓存里）"""


@dataclass(frozen=True)
class BilibiliRef:
    bvid: Optional[str]
    aid: Optional[int]
    page: int


@dataclass(frozen=True)
class BiliVideoBrief:
    """一条视频的概要（搜索结果、投稿列表）

    `pubdate` 是秒级时间戳、`duration` 是秒，拿不到时为 0；`play` 拿不到时为 None。
    标题、简介、UP 主名都是外部文本。
    """

    bvid: str
    title: str
    author: str
    mid: int
    pubdate: int
    duration: int
    play: Optional[int]
    url: str
    cover: str
    description: str = ""


@dataclass(frozen=True)
class BiliUserBrief:
    """搜到的 UP 主"""

    mid: int
    name: str
    fans: int
    videos: int
    sign: str = ""

    @property
    def space_url(self) -> str:
        return f"https://space.bilibili.com/{self.mid}"


@dataclass(frozen=True)
class BiliUserVideos:
    """UP 主的总稿件数与最新几条

    被风控拦下时 `risk_blocked` 为真、`videos` 为空、`message` 是给模型的说法（**不是**「需要登录」）。
    """

    mid: int
    total: Optional[int]
    videos: List[BiliVideoBrief] = field(default_factory=list)
    risk_blocked: bool = False
    message: str = ""


@dataclass(frozen=True)
class BiliStream:
    """一个可直接下载的 MP4 直链；下载时要带 `headers`（B 站的视频流认 Referer）"""

    url: str
    size: int
    quality: int
    bvid: str
    title: str
    duration: int
    page_url: str
    headers: Dict[str, str] = field(default_factory=lambda: dict(REQUEST_HEADERS))

    @property
    def quality_label(self) -> str:
        return QUALITY_LABELS.get(self.quality, f"qn{self.quality}" if self.quality else "未知清晰度")


# ---------------------------------------------------------------------------
# 接口响应的解析模型（宽松：多出来的字段不管，缺的字段给默认值）
# ---------------------------------------------------------------------------


class _Page(BaseModel):
    cid: int = 0
    page: int = 0
    duration: float = 0


class _ViewData(BaseModel):
    bvid: str = ""
    aid: int = 0
    cid: int = 0
    title: str = ""
    duration: float = 0
    pages: List[_Page] = Field(default_factory=list)
    # 字幕列表单独宽松解析（视频分析用）：它的格式不对不该让整个视频拿不到
    subtitle: Optional[Dict[str, Any]] = None


class _Durl(BaseModel):
    url: str = ""
    size: int = 0


class _PlayData(BaseModel):
    quality: int = 0
    durl: List[_Durl] = Field(default_factory=list)


class _Envelope(BaseModel):
    code: int = -1
    data: Optional[Dict[str, Any]] = None


class _WbiImg(BaseModel):
    img_url: str = ""
    sub_url: str = ""


class _NavData(BaseModel):
    wbi_img: Optional[_WbiImg] = None


class _SpiData(BaseModel):
    b_3: str = ""
    b_4: str = ""


# ---------------------------------------------------------------------------
# 链接识别
# ---------------------------------------------------------------------------


def _page_number(query: str) -> int:
    raw = parse_qs(query).get("p", ["1"])[0]
    return int(raw) if raw.isdigit() and 0 < int(raw) <= 1000 else 1


def parse_video_url(url: str) -> Optional[BilibiliRef]:
    """B 站视频页链接 -> 视频标识；不是视频页返回 None（短链另判，见 `is_bilibili_link`）"""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or host not in _VIDEO_HOSTS:
        return None
    page = _page_number(parts.query)
    bv = _BV_PATH_RE.match(parts.path)
    if bv is not None:
        return BilibiliRef(bvid=bv.group(1), aid=None, page=page)
    av = _AV_PATH_RE.match(parts.path)
    if av is not None:
        return BilibiliRef(bvid=None, aid=int(av.group(1)), page=page)
    return None


def _is_short_link(url: str) -> bool:
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and host in _SHORT_HOSTS and len(parts.path) > 1


def is_bilibili_link(url: str) -> bool:
    return parse_video_url(url) is not None or _is_short_link(url)


def parse_space_mid(text: str) -> Optional[int]:
    """UP 主空间链接（`space.bilibili.com/<mid>`）或纯数字 mid -> mid；都不是返回 None"""
    raw = text.strip()
    if raw.isdigit() and 0 < len(raw) <= 20:
        return int(raw)
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or host not in _SPACE_HOSTS:
        return None
    matched = _SPACE_PATH_RE.match(parts.path)
    return int(matched.group(1)) if matched else None


def video_page_url(bvid: str) -> str:
    return f"https://www.bilibili.com/video/{bvid}"


# ---------------------------------------------------------------------------
# 请求
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Fetched:
    status: int
    location: str
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8", errors="replace"))


QueryParams = Union[Mapping[str, str], Sequence[Tuple[str, str]]]


def safe_url_for_log(url: str) -> str:
    """日志里只留协议、主机与路径：查询串里有签名"""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<invalid-url>"
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _refused(url: str, error: UnsafeDownloadUrlError) -> BiliPublicError:
    """被下载防护拒了：给模型的是固定文案，原因只进日志（「解析不到」与「指向内网」说成同一句）"""
    logger.warning(f"B 站请求被下载防护拒绝: {safe_url_for_log(url)}: {error}")
    return BiliPublicError(tenant_target_unavailable_message("视频链接"))


def guarded_client(headers: Optional[Mapping[str, str]] = None) -> httpx.AsyncClient:
    """请求 B 站用的客户端：不跟重定向，建连接那一步固定校验过的地址并核对对端（用例换成假传输层）

    环境代理由传输层处理，所以客户端自己 `trust_env=False`。每一跳的预检（`assert_download_url_safe`）由 `_get` 做。
    """
    return httpx.AsyncClient(
        timeout=httpx.Timeout(_READ_TIMEOUT_SECONDS),
        follow_redirects=False,
        transport=download_http_transport(),
        trust_env=False,
        headers=dict(REQUEST_HEADERS if headers is None else headers),
    )


def encode_query(params: Sequence[Tuple[str, str]]) -> str:
    """按给定顺序编码成查询串，口径同 `encodeURIComponent`（空格是 `%20` 不是 `+`），B 站网页端签名用的就是这种"""
    return urlencode(list(params), quote_via=quote)


async def _get(
    client: httpx.AsyncClient,
    url: str,
    params: Optional[QueryParams] = None,
    *,
    headers: Optional[Mapping[str, str]] = None,
) -> _Fetched:
    """预检后发一次 GET，把响应读进内存（有上限）；不跟重定向

    查询串由这里编码后原样发出，不交给 httpx 重排：签过名的参数顺序和编码都不能变。
    """
    items = list(params.items()) if isinstance(params, Mapping) else list(params or [])
    target = f"{url}?{encode_query(items)}" if items else url
    try:
        await assert_download_url_safe(target)
    except UnsafeDownloadUrlError as e:
        raise _refused(target, e) from e
    try:
        async with client.stream("GET", target, headers=dict(headers or {})) as response:
            received = bytearray()
            async for chunk in response.aiter_bytes():
                received.extend(chunk)
                if len(received) > _MAX_JSON_BYTES:
                    raise BiliPublicError("B 站接口的响应过大")
            return _Fetched(
                status=response.status_code, location=response.headers.get("location", ""), body=bytes(received)
            )
    except UnsafeDownloadUrlError as e:
        raise _refused(target, e) from e


# ---------------------------------------------------------------------------
# WBI 签名
# ---------------------------------------------------------------------------


def wbi_mixin_key(img_key: str, sub_key: str) -> str:
    """两段 key 拼起来，按重排表取字符，留前 32 个"""
    raw = img_key + sub_key
    if len(raw) < len(_MIXIN_KEY_ENC_TAB):
        raise ValueError("WBI key 长度不对")
    return "".join(raw[index] for index in _MIXIN_KEY_ENC_TAB)[:32]


def _strip_wbi_value(value: str) -> str:
    return "".join(char for char in value if char not in _WBI_STRIPPED_CHARS)


def sign_wbi(params: Mapping[str, str], mixin_key: str, wts: int) -> List[Tuple[str, str]]:
    """加上 `wts`，按 key 排序、值里去掉 `!'()*`，查询串接 mixin_key 取 md5 得 `w_rid`

    返回要原样发出去的参数序列，`w_rid` 在最后。
    """
    merged = {**params, "wts": str(wts)}
    ordered = [(key, _strip_wbi_value(str(merged[key]))) for key in sorted(merged)]
    digest = hashlib.md5((encode_query(ordered) + mixin_key).encode("utf-8"), usedforsecurity=False)
    return [*ordered, ("w_rid", digest.hexdigest())]


def wbi_key_from_url(url: str) -> str:
    """`https://i0.hdslb.com/bfs/wbi/<32 位>.png` -> `<32 位>`；不像 key 的返回空串"""
    try:
        name = urlsplit(url).path.rsplit("/", 1)[-1]
    except ValueError:
        return ""
    stem = name.split(".", 1)[0]
    return stem if _WBI_KEY_RE.match(stem) else ""


def _now() -> float:
    return time.time()


def _next_beijing_midnight(now: float) -> float:
    day = math.floor((now + _BEIJING_UTC_OFFSET_SECONDS) / 86400)
    return (day + 1) * 86400 - _BEIJING_UTC_OFFSET_SECONDS


class _SessionCache:
    """进程内缓存的 mixin_key 与设备 cookie；`*_until` 是失效时刻（秒级时间戳），没取到的记成空串

    `generation` 每刷新一次加一：强制刷新前先看它变没变，变了说明等锁期间别人已经刷新过。
    `risk_streaks` 是每组接口连续风控的次数，`backoff_until` 是每组负缓存的结束时刻。
    """

    def __init__(self) -> None:
        self.mixin_key = ""
        self.key_until = 0.0
        self.cookie = ""
        self.cookie_until = 0.0
        self.generation = 0
        self.risk_streaks: Dict[str, int] = {}
        self.backoff_until: Dict[str, float] = {}
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def clear(self) -> None:
        self.mixin_key, self.key_until = "", 0.0
        self.cookie, self.cookie_until = "", 0.0
        self.generation = 0
        self.risk_streaks, self.backoff_until = {}, {}
        self._lock, self._lock_loop = None, None

    def lock(self) -> asyncio.Lock:
        """刷新用的锁；换了事件循环（测试里每个用例一个）就换一把新的"""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock


_session = _SessionCache()


def reset_session_cache() -> None:
    """清掉缓存的 key、cookie、风控计数与负缓存（测试用）"""
    _session.clear()


def _api_headers(cookie: str) -> Dict[str, str]:
    return {"Cookie": cookie} if cookie else {}


async def _fetch_cookie(client: httpx.AsyncClient) -> str:
    """spi 接口取匿名设备标识，拼成 Cookie 头的值；取不到返回空串，调用方照样发请求"""
    status = 0
    spi: Optional[_SpiData] = None
    try:
        fetched = await _get(client, f"{API_ROOT}/x/frontend/finger/spi")
        status = fetched.status
        if status == 200:
            envelope = _Envelope.model_validate(fetched.json())
            if envelope.code == 0 and envelope.data:
                spi = _SpiData.model_validate(envelope.data)
    except (httpx.HTTPError, ValueError) as e:  # BiliPublicError 也是 ValueError
        logger.info(f"B 站设备 cookie 没取到，照样继续: {type(e).__name__}")
        return ""
    if spi is None or not _COOKIE_VALUE_RE.match(spi.b_3):
        logger.info(f"B 站设备 cookie 没取到，照样继续: HTTP {status}")
        return ""
    pairs = [f"buvid3={spi.b_3}"]
    if _COOKIE_VALUE_RE.match(spi.b_4):
        pairs.append(f"buvid4={spi.b_4}")
    pairs.append(f"b_nut={int(_now())}")
    return "; ".join(pairs)


async def _fetch_mixin_key(client: httpx.AsyncClient, cookie: str) -> str:
    """nav 接口取当天的两段 key 算出 mixin_key；取不到返回空串

    不登录时 nav 的 `code` 是 -101，但 `data.wbi_img` 照样给，所以这里不看 `code`。
    """
    status = 0
    nav: Optional[_NavData] = None
    try:
        fetched = await _get(client, f"{API_ROOT}/x/web-interface/nav", headers=_api_headers(cookie))
        status = fetched.status
        if status == 200:
            envelope = _Envelope.model_validate(fetched.json())
            if envelope.data:
                nav = _NavData.model_validate(envelope.data)
    except (httpx.HTTPError, ValueError) as e:
        logger.info(f"B 站 WBI key 没取到: {type(e).__name__}")
        return ""
    img_key = sub_key = ""
    if nav is not None and nav.wbi_img is not None:
        img_key, sub_key = wbi_key_from_url(nav.wbi_img.img_url), wbi_key_from_url(nav.wbi_img.sub_url)
    if not img_key or not sub_key:
        logger.info(f"B 站 WBI key 没取到: HTTP {status}")
        return ""
    return wbi_mixin_key(img_key, sub_key)


async def _prepare_session(
    client: httpx.AsyncClient, *, force: bool, seen_generation: Optional[int] = None
) -> Tuple[str, str, int]:
    """返回 (mixin_key, cookie, generation)。过期或 `force` 时重新取；没取到的过 `_SESSION_RETRY_AFTER_SECONDS` 再试

    key 按北京时间的日期缓存（B 站每天轮换），cookie 取到后一直用到风控要求刷新为止。

    刷新在锁里做（单飞）。`force` 时传上一次拿到的 `seen_generation`：等锁期间别人已经刷新过（代数变了），
    就直接用新的，不再刷第二遍。强制刷新没取到的那一样保留原值（key 还没过当天的期限时）。
    """
    async with _session.lock():
        now = _now()
        if force and seen_generation is not None and _session.generation != seen_generation:
            force = False
        refreshed = False
        if force or now >= _session.cookie_until:
            refreshed = True
            cookie = await _fetch_cookie(client)
            if cookie:
                _session.cookie, _session.cookie_until = cookie, math.inf
            elif not (force and _session.cookie):
                _session.cookie, _session.cookie_until = "", now + _SESSION_RETRY_AFTER_SECONDS
        if force or now >= _session.key_until:
            refreshed = True
            mixin_key = await _fetch_mixin_key(client, _session.cookie)
            if mixin_key:
                _session.mixin_key, _session.key_until = mixin_key, _next_beijing_midnight(now)
            elif not (force and _session.mixin_key and now < _session.key_until):
                _session.mixin_key, _session.key_until = "", now + _SESSION_RETRY_AFTER_SECONDS
        if refreshed:
            _session.generation += 1
        return _session.mixin_key, _session.cookie, _session.generation


def _note_risk_control(group: str) -> bool:
    """给这一组记一次风控；连续够数就进入负缓存，返回真"""
    streak = _session.risk_streaks.get(group, 0) + 1
    if streak < _RISK_STREAK_LIMIT:
        _session.risk_streaks[group] = streak
        return False
    _session.risk_streaks[group] = 0
    _session.backoff_until[group] = _now() + _RISK_BACKOFF_SECONDS
    return True


def _is_risk_control(status: int, envelope: Optional[_Envelope]) -> bool:
    """HTTP 412、风控业务码，或者 `code` 是 0 但 `data` 里只有一个 `v_voucher`

    最后一种是 B 站的「请先过验证」：实测服务器 IP 调搜索接口时 B 站回 `{"code": 0, "data": {"v_voucher": "..."}}`，
    一条结果都没有，热门词也一样。不认出来的话会被当成「搜索结果为空」，模型就告诉用户「没搜到这个 UP 主」。
    """
    if status == _RISK_STATUS:
        return True
    if envelope is None:
        return False
    if envelope.code in _RISK_CODES:
        return True
    data = envelope.data
    return envelope.code == 0 and isinstance(data, dict) and bool(data.get("v_voucher")) and not data.get("result")


async def _call_api(
    client: httpx.AsyncClient, path: str, params: Mapping[str, str], mixin_key: str, cookie: str
) -> Tuple[int, Optional[_Envelope]]:
    """发一次接口请求；有 mixin_key 就签名。响应不是合法 JSON（412 的风控页常常是 HTML）时信封为 None"""
    query = sign_wbi(params, mixin_key, int(_now())) if mixin_key else sorted(params.items())
    try:
        fetched = await _get(client, f"{API_ROOT}{path}", query, headers=_api_headers(cookie))
    except httpx.HTTPError as e:
        raise BiliPublicError(UNAVAILABLE_MESSAGE) from e
    try:
        return fetched.status, _Envelope.model_validate(fetched.json())
    except ValueError:
        return fetched.status, None


async def _get_data(
    client: httpx.AsyncClient,
    path: str,
    params: Mapping[str, str],
    *,
    risk_group: str = RISK_GROUP_VIDEO,
) -> Dict[str, Any]:
    """调一个要 WBI 签名的 `api.bilibili.com` 接口，返回 `data`

    遇到风控（HTTP 412，或 `code` 为 -352 / -412）时强制刷新 key 与 cookie 再试一次；重试之后还是风控、
    或者这一组接口正在负缓存里，抛 `BiliRiskControlError`；其他失败抛 `BiliPublicError`（带接口回的业务码）。
    两者的文案都是 `UNAVAILABLE_MESSAGE`。
    """
    if _now() < _session.backoff_until.get(risk_group, 0.0):
        logger.info(f"B 站接口连续被风控，负缓存期间不再请求: {path}")
        raise BiliRiskControlError(UNAVAILABLE_MESSAGE)
    status, envelope = 0, None
    generation: Optional[int] = None
    blocked = False
    for attempt in range(2):
        mixin_key, cookie, generation = await _prepare_session(client, force=attempt > 0, seen_generation=generation)
        status, envelope = await _call_api(client, path, params, mixin_key, cookie)
        blocked = _is_risk_control(status, envelope)
        if not blocked:
            _session.risk_streaks[risk_group] = 0
            break
        code = envelope.code if envelope is not None else "-"
        if _note_risk_control(risk_group):
            logger.info(
                f"B 站接口触发风控: {path}, HTTP {status}, code {code}；连续 {_RISK_STREAK_LIMIT} 次，"
                f"{int(_RISK_BACKOFF_SECONDS)} 秒内不再请求这一组接口"
            )
            break
        retry = "，刷新签名与 cookie 后重试一次" if attempt == 0 else ""
        logger.info(f"B 站接口触发风控: {path}, HTTP {status}, code {code}{retry}")
    if blocked:
        raise BiliRiskControlError(UNAVAILABLE_MESSAGE, code=envelope.code if envelope is not None else None)
    if status != 200 or envelope is None or envelope.code != 0 or envelope.data is None:
        code = envelope.code if envelope is not None else "-"
        logger.info(f"B 站接口未返回数据: {path}, HTTP {status}, code {code}")
        raise BiliPublicError(UNAVAILABLE_MESSAGE, code=envelope.code if envelope is not None else None)
    return envelope.data


async def _resolve_short_link(client: httpx.AsyncClient, url: str) -> BilibiliRef:
    """`b23.tv/xxx` 只跟一跳：落点必须是 B 站视频页"""
    try:
        fetched = await _get(client, url)
    except httpx.HTTPError as e:
        raise BiliPublicError(UNAVAILABLE_MESSAGE) from e
    location = fetched.location
    ref = parse_video_url(urljoin(url, location)) if location else None
    if ref is None:
        raise BiliPublicError("这个 b23.tv 短链接没有指向 B 站视频")
    return ref


def _ids(ref: BilibiliRef) -> Dict[str, str]:
    return {"bvid": ref.bvid} if ref.bvid else {"aid": str(ref.aid)}


def _pick_page(view: _ViewData, page: int) -> _Page:
    for item in view.pages:
        if item.page == page and item.cid:
            return item
    if page != 1:
        raise BiliPublicError(f"这个 B 站视频没有第 {page} P")
    if not view.cid:
        raise BiliPublicError(UNAVAILABLE_MESSAGE)
    return _Page(cid=view.cid, page=1, duration=view.duration)


# ---------------------------------------------------------------------------
# 搜索结果与投稿列表的字段整理
# ---------------------------------------------------------------------------


def _plain_text(raw: Any, limit: int = 500) -> str:
    """去掉搜索高亮标签、反转义 HTML 实体；只做形状整理，消毒由调用方做"""
    text = html.unescape(_TAG_RE.sub("", str(raw or "")))
    return text.strip()[:limit]


def _as_int(raw: Any) -> Optional[int]:
    """`12345`、`"12345"` -> 12345；`"--"`、空、负数之类 -> None"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, float) and math.isfinite(raw):
        return int(raw) if raw >= 0 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def parse_duration(raw: Any) -> int:
    """`"4:13"`、`"1:02:03"`、`253` -> 秒；认不出来给 0"""
    as_number = _as_int(raw)
    if as_number is not None:
        return as_number
    if not isinstance(raw, str):
        return 0
    parts = raw.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(part.strip().isdigit() for part in parts):
        return 0
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def _cover_url(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith("//"):
        return f"https:{text}"
    return text if text.lower().startswith(("http://", "https://")) else ""


def _brief(item: Mapping[str, Any], *, pubdate_key: str, duration_key: str) -> Optional[BiliVideoBrief]:
    bvid = str(item.get("bvid") or "").strip()
    if not _BARE_BV_RE.match(bvid):
        return None
    return BiliVideoBrief(
        bvid=bvid,
        title=_plain_text(item.get("title"), 200),
        author=_plain_text(item.get("author"), 100),
        mid=_as_int(item.get("mid")) or 0,
        pubdate=_as_int(item.get(pubdate_key)) or 0,
        duration=parse_duration(item.get(duration_key)),
        play=_as_int(item.get("play")),
        url=video_page_url(bvid),
        cover=_cover_url(item.get("pic")),
        description=_plain_text(item.get("description"), 300),
    )


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


# ---------------------------------------------------------------------------
# 对外的四个函数（订阅推送按这四个签名调用，名字与参数不要改）
# ---------------------------------------------------------------------------


async def search_videos(keyword: str, limit: int = 5) -> List[BiliVideoBrief]:
    """按关键词搜 B 站视频（`x/web-interface/wbi/search/type?search_type=video`），返回最多 `limit` 条

    Raises:
        BiliRiskControlError: 被风控拦下
        BiliPublicError: 其他失败
    """
    word = keyword.strip()
    if not word:
        raise BiliPublicError("搜索关键词不能为空")
    count = _clamp(limit, 1, 20)
    async with guarded_client() as client:
        data = await _get_data(
            client,
            "/x/web-interface/wbi/search/type",
            {"search_type": "video", "keyword": word, "page": "1"},
            risk_group=RISK_GROUP_SEARCH,
        )
    results = data.get("result")
    found: List[BiliVideoBrief] = []
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict):
            continue
        brief = _brief(item, pubdate_key="pubdate", duration_key="duration")
        if brief is not None:
            found.append(brief)
        if len(found) >= count:
            break
    return found


async def search_users(name: str, limit: int = 5) -> List[BiliUserBrief]:
    """按昵称搜 UP 主（`search_type=bili_user`），给 mid、昵称、粉丝数、投稿数；B 站按相关度排，第一个最匹配

    Raises:
        BiliRiskControlError: 被风控拦下
        BiliPublicError: 其他失败
    """
    word = name.strip()
    if not word:
        raise BiliPublicError("UP 主昵称不能为空")
    count = _clamp(limit, 1, 20)
    async with guarded_client() as client:
        data = await _get_data(
            client,
            "/x/web-interface/wbi/search/type",
            {"search_type": "bili_user", "keyword": word, "page": "1"},
            risk_group=RISK_GROUP_SEARCH,
        )
    results = data.get("result")
    found: List[BiliUserBrief] = []
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict):
            continue
        mid = _as_int(item.get("mid"))
        if not mid:
            continue
        found.append(
            BiliUserBrief(
                mid=mid,
                name=_plain_text(item.get("uname"), 100),
                fans=_as_int(item.get("fans")) or 0,
                videos=_as_int(item.get("videos")) or 0,
                sign=_plain_text(item.get("usign"), 200),
            )
        )
        if len(found) >= count:
            break
    return found


async def list_user_videos(mid: int, limit: int = 5) -> BiliUserVideos:
    """UP 主的总稿件数与最新 `limit` 条（`x/space/wbi/arc/search`，按发布时间倒序）

    这个接口风控最严（-352 常见）：参数照网页端补上指纹占位值与 `web_location`；重试之后还是被拦，
    返回 `risk_blocked=True` 的结果（说法是「被风控拦了」，**不是**「需要登录」），不抛异常。

    Raises:
        BiliPublicError: mid 不对，或接口回了别的错误
    """
    if not isinstance(mid, int) or isinstance(mid, bool) or mid <= 0:
        raise BiliPublicError("UP 主的 mid 应该是正整数")
    count = _clamp(limit, 1, 50)
    params = {
        "mid": str(mid),
        "ps": str(count),
        "pn": "1",
        "order": "pubdate",
        "tid": "0",
        "keyword": "",
        "platform": "web",
        "order_avoided": "true",
        "web_location": _SPACE_WEB_LOCATION,
        "dm_img_list": "[]",
        "dm_img_str": _DM_IMG_STR,
        "dm_cover_img_str": _DM_COVER_IMG_STR,
        "dm_img_inter": _DM_IMG_INTER,
    }
    try:
        async with guarded_client() as client:
            data = await _get_data(client, "/x/space/wbi/arc/search", params, risk_group=RISK_GROUP_SPACE)
    except BiliRiskControlError:
        return BiliUserVideos(mid=mid, total=None, risk_blocked=True, message=RISK_BLOCKED_MESSAGE)
    except BiliPublicError as e:
        if e.code in _SPACE_THROTTLE_CODES:
            return BiliUserVideos(mid=mid, total=None, risk_blocked=True, message=RISK_BLOCKED_MESSAGE)
        raise BiliPublicError(SPACE_UNAVAILABLE_MESSAGE, code=e.code) from e
    listing = data.get("list") if isinstance(data.get("list"), dict) else {}
    vlist = listing.get("vlist") if isinstance(listing, dict) else None
    page = data.get("page") if isinstance(data.get("page"), dict) else {}
    total = _as_int(page.get("count")) if isinstance(page, dict) else None
    videos: List[BiliVideoBrief] = []
    for item in vlist if isinstance(vlist, list) else []:
        if not isinstance(item, dict):
            continue
        brief = _brief(item, pubdate_key="created", duration_key="length")
        if brief is not None:
            videos.append(brief)
        if len(videos) >= count:
            break
    return BiliUserVideos(mid=mid, total=total, videos=videos)


async def _ref_of(client: httpx.AsyncClient, ref: Union[str, BilibiliRef]) -> BilibiliRef:
    if isinstance(ref, BilibiliRef):
        return ref
    text = str(ref).strip()
    if _BARE_BV_RE.match(text):
        return BilibiliRef(bvid=text, aid=None, page=1)
    parsed = parse_video_url(text)
    if parsed is not None:
        return parsed
    if _is_short_link(text):
        return await _resolve_short_link(client, text)
    raise BiliPublicError("这不是 B 站视频链接（应是 bilibili.com/video/BV… 或 b23.tv 短链）")


async def resolve_playable_mp4(ref: Union[str, BilibiliRef]) -> BiliStream:
    """B 站视频页链接、b23.tv 短链、BV 号或 `BilibiliRef` -> 一个可直接下载的 MP4 直链（不登录）

    走视频分析取流那一条（`wbi/playurl`，`platform=html5`、`fnval=1`），清晰度从 720P 往下试，
    拿到第一个不超过 720P 的就用。时长与预估大小随结果给出，调用方据此在下载之前判上限。

    Raises:
        BiliRiskControlError: 被风控拦下
        BiliPublicError: 不是 B 站链接、视频不存在 / 下架 / 要登录或付费、没有可用的 MP4
    """
    async with guarded_client() as client:
        target = await _ref_of(client, ref)
        try:
            view = _ViewData.model_validate(await _get_data(client, "/x/web-interface/wbi/view", _ids(target)))
        except ValidationError as e:
            raise BiliPublicError(UNAVAILABLE_MESSAGE) from e
        page = _pick_page(view, target.page)
        bvid = view.bvid or target.bvid or ""
        page_url = video_page_url(bvid) if bvid else f"https://www.bilibili.com/video/av{view.aid or target.aid}"
        if target.page > 1:
            page_url = f"{page_url}?p={target.page}"
        for qn in _MP4_QUALITIES:
            try:
                play = _PlayData.model_validate(
                    await _get_data(
                        client,
                        "/x/player/wbi/playurl",
                        {**_ids(target), "cid": str(page.cid), "qn": qn, "fnval": "1", "platform": "html5"},
                    ),
                )
            except ValidationError as e:
                raise BiliPublicError(UNAVAILABLE_MESSAGE) from e
            stream = next((item for item in play.durl if item.url), None)
            if stream is None or play.quality > _MAX_MP4_QUALITY:
                continue
            return BiliStream(
                url=stream.url,
                size=max(0, stream.size),
                quality=play.quality or int(qn),
                bvid=bvid,
                title=_plain_text(view.title, 200),
                duration=int(page.duration or view.duration),
                page_url=page_url,
            )
    raise BiliPublicError(UNAVAILABLE_MESSAGE)


__all__ = [
    "API_ROOT",
    "QUALITY_LABELS",
    "REQUEST_HEADERS",
    "RISK_BLOCKED_MESSAGE",
    "UNAVAILABLE_MESSAGE",
    "BiliPublicError",
    "BiliRiskControlError",
    "BiliStream",
    "BiliUserBrief",
    "BiliUserVideos",
    "BiliVideoBrief",
    "BilibiliRef",
    "encode_query",
    "guarded_client",
    "is_bilibili_link",
    "list_user_videos",
    "parse_duration",
    "parse_space_mid",
    "parse_video_url",
    "reset_session_cache",
    "resolve_playable_mp4",
    "search_users",
    "search_videos",
    "sign_wbi",
    "video_page_url",
    "wbi_key_from_url",
    "wbi_mixin_key",
]
