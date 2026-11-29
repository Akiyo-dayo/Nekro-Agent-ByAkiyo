"""三种来源的解析与拉取：B 站 UP 主、RSS / Atom、X 用户

- **B 站**：只调共享模块 `nekro_agent.services.bilibili_public`（签名、设备 cookie、风控重试都在那边），这里不自己
  发 B 站请求。整个进程同一时刻只跑一个 B 站请求，两次之间至少隔 `BILI_MIN_GAP_SECONDS` 秒：订阅多了以后
  一口气打过去最容易被风控。共享模块在调用时才导入，模块缺失只影响 B 站这一种来源。
- **RSS / Atom**：地址由模型给，等同外人可控。先过 `assert_download_url_safe`（拒内网、拒非 http(s)），
  真正拉取复用信息摄入「读网页」那一套租户出站（逐跳复检、代理、总时限，见 `info_intake.methods.fetch_document`），
  再加 2 MB 上限。解析只用标准库 `xml.etree`；带实体声明的文档直接拒（防实体膨胀）。给的是普通网页时，
  在页面里找一次 `<link rel="alternate" type="application/rss+xml">`，找到就改订那个源。
- **X**：复用信息摄入查 FxTwitter 公开动态的那段逻辑（`info_intake.methods.fetch_x_posts`），不登录。

信息摄入的模块也在调用时才导入：它是另一个内置插件，进程里本来就加载着，这里不在导入期绑死。

失败一律抛 `SourceError`，文案是宿主写的固定文字（外部字段只经 `echo_inline` 回显），可以原样记进
「最近一次错误」给模型看。
"""

import asyncio
import hashlib
import html
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.tools.common_util import UnsafeDownloadUrlError, assert_download_url_safe
from nekro_agent.tools.untrusted_content import echo_inline

logger = get_sub_logger("feed_watch")

SOURCE_BILIBILI = "bilibili_up"
SOURCE_RSS = "rss"
SOURCE_X = "x_user"
SOURCE_TYPES = (SOURCE_BILIBILI, SOURCE_RSS, SOURCE_X)
SOURCE_LABELS = {SOURCE_BILIBILI: "B 站 UP 主", SOURCE_RSS: "RSS / Atom", SOURCE_X: "X 用户"}
# 模型常写的别名
_SOURCE_ALIASES = {
    "bilibili_up": SOURCE_BILIBILI,
    "bilibili": SOURCE_BILIBILI,
    "bili": SOURCE_BILIBILI,
    "b站": SOURCE_BILIBILI,
    "b 站": SOURCE_BILIBILI,
    "up": SOURCE_BILIBILI,
    "up主": SOURCE_BILIBILI,
    "rss": SOURCE_RSS,
    "atom": SOURCE_RSS,
    "feed": SOURCE_RSS,
    "x_user": SOURCE_X,
    "x": SOURCE_X,
    "twitter": SOURCE_X,
    "推特": SOURCE_X,
}

# 每次拉多少条：够判断有没有新的，又不至于一次拉一大堆
FETCH_LIMIT = 10
# 一份 RSS / Atom 最多看这么多条（已见集合留 200 个，比它大，当前源里的条目总能全记住）
MAX_FEED_ITEMS = 100
FEED_MAX_BYTES = 2 * 1024 * 1024
# 拉订阅源的总时限。不跟信息摄入「读网页」的 15 秒：hnrss 这类按请求现生成的源冷启动时要好几秒、
# 偶尔超过 15 秒（实测订阅连着两次超时，单独再拉 3.45 秒能成），而订阅是后台慢慢拉的，不急
FEED_FETCH_TIMEOUT_SECONDS = 30.0
# 在网页里找订阅源链接时只看开头这么多字节（`<link>` 都在 `<head>` 里）
DISCOVERY_SCAN_BYTES = 256 * 1024
MAX_TARGET_CHARS = 500
MAX_NAME_CHARS = 100
MAX_TITLE_CHARS = 300
MAX_SUMMARY_CHARS = 300

# B 站请求之间至少隔几秒；整个进程只有一个 B 站请求在跑
BILI_MIN_GAP_SECONDS = 5.0


class SourceError(Exception):
    """拉取 / 解析失败；文案是宿主写的固定文字，可以原样给模型看"""


@dataclass(frozen=True)
class FeedItem:
    id: str
    title: str
    url: str = ""
    # 发布时间（UTC 时间戳）；来源没给就是 None
    published: Optional[float] = None
    summary: str = ""


@dataclass(frozen=True)
class FetchResult:
    # 来源的显示名（UP 主昵称、源标题、X 名字）：外部内容
    name: str
    # 按来源给的顺序（一般新的在前）
    items: List[FeedItem]


@dataclass(frozen=True)
class Baseline:
    """订阅时的第一次拉取：规范化后的目标（去重与之后轮询都用它）+ 当时的内容"""

    target: str
    result: FetchResult


def normalize_source_type(raw: object) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    return _SOURCE_ALIASES.get(raw.strip().lower())


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

_TAG = re.compile(r"<[^>]+>")
_SPACES = re.compile(r"\s+")


def plain_text(raw: Optional[str], limit: int) -> str:
    """HTML 片段 → 单行纯文字（去标签、反转义、压空白）并截断"""
    if not raw:
        return ""
    text = _SPACES.sub(" ", html.unescape(_TAG.sub(" ", raw))).strip()
    return text[:limit] + "…" if len(text) > limit else text


def parse_time(raw: Optional[str]) -> Optional[float]:
    """RFC 822（RSS）、ISO 8601（Atom）、X 的 `Wed Oct 05 20:00:00 +0000 2022` 都认；认不出返回 None"""
    text = (raw or "").strip()
    if not text:
        return None
    parsed: Optional[datetime] = None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
    if parsed is None:
        try:
            parsed = datetime.strptime(text, "%a %b %d %H:%M:%S %z %Y")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _time_value(value: Any) -> Optional[float]:
    """共享模块给的发布时间：时间戳、datetime 或字符串都认"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()
    if isinstance(value, str):
        if value.strip().isdigit():
            return float(value.strip()) or None
        return parse_time(value)
    return None


def _first_attr(obj: Any, names: Iterable[str], default: Any = None) -> Any:
    """共享模块的数据类按字段名取值；字段名以共享模块为准，这里多认几个常见写法，集成时不至于对不上"""
    for name in names:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if value not in (None, ""):
            return value
    return default


def _fallback_id(*parts: str) -> str:
    return "h:" + hashlib.sha1("\n".join(parts).encode("utf-8", errors="replace")).hexdigest()[:20]


# ---------------------------------------------------------------------------
# RSS / Atom 解析
# ---------------------------------------------------------------------------


class NotAFeed(SourceError):
    """拿到的不是 RSS / Atom"""


def _local(tag: Any) -> str:
    """去掉命名空间：`{http://www.w3.org/2005/Atom}entry` → `entry`"""
    text = tag if isinstance(tag, str) else ""
    return text.rsplit("}", 1)[-1].lower()


def _child(node: ET.Element, name: str) -> Optional[ET.Element]:
    for child in node:
        if _local(child.tag) == name:
            return child
    return None


def _children(node: ET.Element, name: str) -> List[ET.Element]:
    return [child for child in node if _local(child.tag) == name]


def _text(node: Optional[ET.Element]) -> str:
    if node is None:
        return ""
    return "".join(node.itertext()).strip()


def _descendant_text(node: ET.Element, name: str) -> str:
    """某个后代元素的文字（YouTube 的简介在 `media:group/media:description` 里）"""
    for child in node.iter():
        if child is not node and _local(child.tag) == name:
            return _text(child)
    return ""


def _rss_item(node: ET.Element) -> FeedItem:
    title = plain_text(_text(_child(node, "title")), MAX_TITLE_CHARS)
    link = _text(_child(node, "link"))
    guid = _text(_child(node, "guid"))
    published = parse_time(_text(_child(node, "pubdate")) or _text(_child(node, "date")))
    summary = plain_text(_text(_child(node, "description")) or _text(_child(node, "encoded")), MAX_SUMMARY_CHARS)
    item_id = guid or link or _fallback_id(title, str(published or ""), summary)
    return FeedItem(id=item_id, title=title, url=link, published=published, summary=summary)


def _atom_link(node: ET.Element) -> str:
    fallback = ""
    for link in _children(node, "link"):
        href = (link.get("href") or "").strip()
        rel = (link.get("rel") or "alternate").strip().lower()
        if href and rel == "alternate":
            return href
        fallback = fallback or href
    return fallback


def _atom_entry(node: ET.Element) -> FeedItem:
    title = plain_text(_text(_child(node, "title")), MAX_TITLE_CHARS)
    link = _atom_link(node)
    entry_id = _text(_child(node, "id"))
    published = parse_time(_text(_child(node, "published")) or _text(_child(node, "updated")))
    summary = plain_text(
        _text(_child(node, "summary")) or _text(_child(node, "content")) or _descendant_text(node, "description"),
        MAX_SUMMARY_CHARS,
    )
    item_id = entry_id or link or _fallback_id(title, str(published or ""), summary)
    return FeedItem(id=item_id, title=title, url=link, published=published, summary=summary)


def parse_feed(body: bytes) -> FetchResult:
    """解析 RSS 2.0 / RSS 1.0（RDF）/ Atom；返回源标题与条目（按文档顺序，最多 `MAX_FEED_ITEMS` 条）

    Raises:
        NotAFeed: 不是 XML，或根元素不是 rss / rdf / feed
        SourceError: 文档里带实体声明
    """
    if b"<!ENTITY" in body:
        # 标准库解析器会展开内部实体：几 KB 的声明能展开成几 GB。正常的订阅源用不到实体声明
        raise SourceError("订阅源里带有实体声明，不安全，不支持")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise NotAFeed("这个地址返回的不是 RSS / Atom 订阅源") from None
    kind = _local(root.tag)
    if kind == "rss":
        channel = _child(root, "channel")
        if channel is None:
            raise NotAFeed("这个 RSS 里没有 channel")
        name = plain_text(_text(_child(channel, "title")), MAX_NAME_CHARS)
        nodes = _children(channel, "item")
        items = [_rss_item(node) for node in nodes[:MAX_FEED_ITEMS]]
    elif kind == "rdf":
        channel = _child(root, "channel")
        name = plain_text(_text(_child(channel, "title")) if channel is not None else "", MAX_NAME_CHARS)
        items = [_rss_item(node) for node in _children(root, "item")[:MAX_FEED_ITEMS]]
    elif kind == "feed":
        name = plain_text(_text(_child(root, "title")), MAX_NAME_CHARS)
        items = [_atom_entry(node) for node in _children(root, "entry")[:MAX_FEED_ITEMS]]
    else:
        raise NotAFeed("这个地址返回的不是 RSS / Atom 订阅源")
    return FetchResult(name=name, items=items)


_LINK_TAG = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_ATTR = re.compile(r"""([a-zA-Z:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
_FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/rdf+xml")


def discover_feed_link(body: bytes, page_url: str) -> Optional[str]:
    """普通网页里声明的订阅源地址（`<link rel="alternate" type="application/rss+xml" href=...>`）"""
    text = body[:DISCOVERY_SCAN_BYTES].decode("utf-8", errors="replace")
    for tag in _LINK_TAG.findall(text):
        attrs = {
            m.group(1).lower(): html.unescape(m.group(2) or m.group(3) or m.group(4) or "") for m in _ATTR.finditer(tag)
        }
        rels = attrs.get("rel", "").lower().split()
        if "alternate" in rels and attrs.get("type", "").strip().lower() in _FEED_TYPES and attrs.get("href"):
            try:
                return urljoin(page_url, attrs["href"].strip())
            except ValueError:
                return None
    return None


# ---------------------------------------------------------------------------
# RSS / Atom 拉取
# ---------------------------------------------------------------------------


async def assert_feed_url_safe(url: str) -> str:
    """模型给的订阅源地址：去空白、限长、只放行 http(s) 公网地址

    Raises:
        SourceError: 不是 http(s)、太长、指向内网或解析不到
    """
    target = (url or "").strip()
    if not target.lower().startswith(("http://", "https://")):
        raise SourceError(f"订阅源地址要以 http:// 或 https:// 开头，收到的是 {echo_inline(target)}")
    if len(target) > MAX_TARGET_CHARS:
        raise SourceError(f"订阅源地址太长，最多 {MAX_TARGET_CHARS} 个字符")
    try:
        await assert_download_url_safe(target)
    except UnsafeDownloadUrlError as e:
        logger.warning(f"拒绝订阅不安全的地址: {e}")
        raise SourceError(
            "这个地址不能订阅：只支持公网上的 http(s) 地址（内网、本机地址或解析不到的主机名都不行）"
        ) from None
    return target


async def fetch_document(url: str) -> Tuple[str, str, bytes]:
    """按信息摄入「读网页」同一套租户出站拉一个地址：返回 `(最终地址, 内容类型, 正文)`

    Raises:
        SourceError: 连不上、被拒、超时、太大、不是文本
    """
    from ..info_intake import methods as intake
    from ..info_intake import net as intake_net

    try:
        page = await intake.fetch_document(url, FEED_MAX_BYTES, timeout=FEED_FETCH_TIMEOUT_SECONDS)
    except intake_net.FetchError as e:
        raise SourceError(f"拉取订阅源失败：{e}") from None
    if page.truncated:
        raise SourceError(f"订阅源太大（超过 {FEED_MAX_BYTES // (1024 * 1024)} MB），不支持")
    return page.final_url, page.content_type, page.body


def _feed_name(result: FetchResult, url: str) -> FetchResult:
    if result.name:
        return result
    return FetchResult(name=urlsplit(url).hostname or url, items=result.items)


async def fetch_rss(url: str) -> FetchResult:
    _final, _ctype, body = await fetch_document(url)
    result = await asyncio.to_thread(parse_feed, body)
    return _feed_name(result, url)


async def rss_baseline(raw_url: str) -> Baseline:
    """订阅 RSS 时的第一次拉取：给的是普通网页时，在页面里找一次声明的订阅源改订它"""
    url = await assert_feed_url_safe(raw_url)
    final_url, _ctype, body = await fetch_document(url)
    try:
        result = await asyncio.to_thread(parse_feed, body)
    except NotAFeed:
        discovered = discover_feed_link(body, final_url)
        if not discovered:
            raise SourceError(
                "这个地址不是 RSS / Atom 订阅源，页面里也没找到订阅源链接；可以找一下网站的 RSS 地址再订"
            ) from None
        url = await assert_feed_url_safe(discovered)
        _final, _ctype, body = await fetch_document(url)
        result = await asyncio.to_thread(parse_feed, body)
    return Baseline(target=url, result=_feed_name(result, url))


# ---------------------------------------------------------------------------
# B 站
# ---------------------------------------------------------------------------

_SPACE_LINK = re.compile(r"space\.bilibili\.com/(\d+)", re.IGNORECASE)
_MID = re.compile(r"^(?:uid[:：\s]*)?(\d{1,19})$", re.IGNORECASE)

# 同一个事件循环里共用一把锁（用例每条一个事件循环，锁不能跨循环用）
_bili_lock: Optional[Tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = None
_last_bili_at = 0.0
# 用例替换它们
_monotonic = time.monotonic
_sleep = asyncio.sleep


def _bili_guard() -> asyncio.Lock:
    global _bili_lock
    loop = asyncio.get_running_loop()
    if _bili_lock is None or _bili_lock[0] is not loop:
        _bili_lock = (loop, asyncio.Lock())
    return _bili_lock[1]


async def _bili_call(func: Any, *args: Any, **kwargs: Any) -> Any:
    """B 站请求排队：同一时刻只跑一个，两次之间至少隔 `BILI_MIN_GAP_SECONDS` 秒"""
    global _last_bili_at
    async with _bili_guard():
        wait = BILI_MIN_GAP_SECONDS - (_monotonic() - _last_bili_at)
        if wait > 0:
            await _sleep(wait)
        try:
            return await func(*args, **kwargs)
        finally:
            _last_bili_at = _monotonic()


def _bili_module() -> Any:
    try:
        from nekro_agent.services import bilibili_public
    except ImportError:
        raise SourceError("B 站公开接口模块不可用，暂时订阅不了 B 站") from None
    return bilibili_public


def parse_mid(raw: str) -> Optional[int]:
    """`12345`、`UID:12345`、`https://space.bilibili.com/12345` 都认成 mid"""
    text = (raw or "").strip()
    match = _SPACE_LINK.search(text)
    if match:
        return int(match.group(1))
    match = _MID.match(text)
    return int(match.group(1)) if match else None


async def resolve_bili_user(target: str) -> Tuple[int, str]:
    """target → (mid, 昵称)；昵称先搜用户，取名字完全一样的那个，没有就取第一个"""
    mid = parse_mid(target)
    if mid is not None:
        return mid, ""
    name = (target or "").strip()
    if not name or len(name) > 50:
        raise SourceError("B 站 UP 主要给 UID、空间链接或昵称（昵称最多 50 字）")
    module = _bili_module()
    try:
        users = await _bili_call(module.search_users, name, limit=5)
    except SourceError:
        raise
    except Exception as e:  # noqa: BLE001 - 共享模块的任何失败都说成同一句，原因进日志
        logger.warning(f"B 站搜用户失败: {type(e).__name__}: {e}")
        raise SourceError("B 站搜用户失败（可能被风控拦了），过一会儿再试，或直接给 UID / 空间链接") from None
    candidates = list(users or [])
    if not candidates:
        raise SourceError(f"B 站上没搜到叫 {echo_inline(name)} 的 UP 主；可以直接给 UID 或空间链接")
    chosen = next(
        (
            user
            for user in candidates
            if str(_first_attr(user, ("name", "uname", "nickname"), "")).strip().lower() == name.lower()
        ),
        candidates[0],
    )
    found_mid = _first_attr(chosen, ("mid", "uid"))
    try:
        mid = int(found_mid)
    except (TypeError, ValueError):
        raise SourceError("B 站搜用户返回的数据不对，过一会儿再试") from None
    return mid, plain_text(str(_first_attr(chosen, ("name", "uname", "nickname"), "")), MAX_NAME_CHARS)


def _bili_item(video: Any) -> Optional[FeedItem]:
    bvid = str(_first_attr(video, ("bvid",), "")).strip()
    title = plain_text(str(_first_attr(video, ("title",), "")), MAX_TITLE_CHARS)
    url = str(_first_attr(video, ("url", "page_url", "link"), "")).strip()
    if not url and bvid:
        url = f"https://www.bilibili.com/video/{bvid}"
    item_id = bvid or url
    if not item_id:
        return None
    extras = []
    duration = _first_attr(video, ("duration", "length"))
    if duration not in (None, ""):
        extras.append(f"时长 {duration}")
    play = _first_attr(video, ("play", "play_count", "views", "view"))
    if play not in (None, ""):
        extras.append(f"播放 {play}")
    published = _time_value(_first_attr(video, ("pubdate", "published_at", "published", "created", "pub_ts")))
    return FeedItem(id=item_id, title=title, url=url, published=published, summary=" · ".join(extras))


async def fetch_bilibili(target: str, name_hint: str = "") -> FetchResult:
    """target 是规范化后的 mid 字符串"""
    try:
        mid = int(target)
    except ValueError:
        raise SourceError("B 站订阅的 UID 不对") from None
    module = _bili_module()
    try:
        result = await _bili_call(module.list_user_videos, mid, limit=FETCH_LIMIT)
    except SourceError:
        raise
    except Exception as e:  # noqa: BLE001 - 同上
        logger.warning(f"B 站拉投稿失败: mid={mid}: {type(e).__name__}: {e}")
        raise SourceError("B 站拉投稿列表失败（可能被风控拦了），会自动过一阵再试") from None
    # 共享模块被风控时不抛异常，返回 `risk_blocked=True`；另两个名字是兜底
    if any(bool(_first_attr(result, (flag,), False)) for flag in ("risk_blocked", "risk_controlled", "blocked")):
        raise SourceError("B 站这次把请求拦了（风控），会自动过一阵再试")
    error = _first_attr(result, ("error",), "")
    if error:
        raise SourceError(f"B 站这次没给数据：{echo_inline(error)}")
    videos = _first_attr(result, ("videos", "items", "vlist"), []) or []
    items = [item for item in (_bili_item(video) for video in list(videos)[:FETCH_LIMIT]) if item is not None]
    name = name_hint
    if not name and videos:
        name = plain_text(
            str(_first_attr(videos[0], ("author", "owner_name", "uname", "up_name", "owner"), "")), MAX_NAME_CHARS
        )
    return FetchResult(name=name or f"UID {mid}", items=items)


async def bilibili_baseline(raw_target: str) -> Baseline:
    mid, name = await resolve_bili_user(raw_target)
    result = await fetch_bilibili(str(mid), name)
    return Baseline(target=str(mid), result=result)


# ---------------------------------------------------------------------------
# X
# ---------------------------------------------------------------------------


def normalize_x_handle(raw: str) -> Optional[str]:
    from ..info_intake.xpublic import normalize_handle

    return normalize_handle(raw)


async def fetch_x_posts(handle: str) -> List[Any]:
    from ..info_intake import methods as intake
    from ..info_intake import net as intake_net
    from ..info_intake import xpublic

    try:
        return await intake.fetch_x_posts(handle, FETCH_LIMIT)
    except xpublic.XUnavailable:
        raise SourceError("X 公开接口拿不到这个账号的推文（可能不存在、受保护，或需要登录才能看）") from None
    except intake_net.FetchError as e:
        raise SourceError(f"FxTwitter 暂时连不上（{e}）") from None


async def fetch_x_name(handle: str) -> str:
    """X 账号的显示名；拿不到就用 @用户名，不影响订阅"""
    from ..info_intake import methods as intake

    try:
        profile = await intake.fetch_x_profile(handle)
    except Exception as e:  # noqa: BLE001 - 名字只是显示用
        logger.debug(f"查 X 资料失败，按用户名显示: {type(e).__name__}")
        return f"@{handle}"
    name = plain_text(profile.name or "", MAX_NAME_CHARS)
    screen = plain_text(profile.screen_name or handle, 30)
    return f"{name} (@{screen})" if name else f"@{screen}"


def _x_item(post: Any) -> Optional[FeedItem]:
    text = plain_text(getattr(post, "text", "") or "", MAX_TITLE_CHARS)
    url = str(getattr(post, "url", "") or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        url = ""
    created = getattr(post, "created_at", "") or ""
    item_id = url or _fallback_id(text, created)
    if not text and not url:
        return None
    return FeedItem(id=item_id, title=text or "（只有图片 / 视频）", url=url, published=parse_time(created))


async def fetch_x(handle: str, name_hint: str = "") -> FetchResult:
    posts = await fetch_x_posts(handle)
    items = [item for item in (_x_item(post) for post in posts) if item is not None]
    return FetchResult(name=name_hint or f"@{handle}", items=items)


async def x_baseline(raw_target: str) -> Baseline:
    handle = normalize_x_handle(raw_target)
    if handle is None:
        raise SourceError(
            f"X 用户名不对：{echo_inline(raw_target)}；应是字母、数字、下划线组成（最多 15 位），可以带 @ 或给主页链接"
        )
    key = handle.lower()
    result = await fetch_x(key)
    return Baseline(target=key, result=FetchResult(name=await fetch_x_name(key), items=result.items))


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


async def baseline(source_type: str, raw_target: str) -> Baseline:
    """订阅时：解析目标、拉第一次（只当基线）"""
    if source_type == SOURCE_BILIBILI:
        return await bilibili_baseline(raw_target)
    if source_type == SOURCE_RSS:
        return await rss_baseline(raw_target)
    if source_type == SOURCE_X:
        return await x_baseline(raw_target)
    raise SourceError("不认识的来源类型")


async def fetch(source_type: str, target: str, name_hint: str = "") -> FetchResult:
    """轮询时：按订阅时规范化好的目标拉一次"""
    if source_type == SOURCE_BILIBILI:
        return await fetch_bilibili(target, name_hint)
    if source_type == SOURCE_RSS:
        # 订阅时已经过了检查；地址存在插件数据里，再过一遍不费事，也挡住被改过的旧数据
        return await fetch_rss(await assert_feed_url_safe(target))
    if source_type == SOURCE_X:
        return await fetch_x(target, name_hint)
    raise SourceError("不认识的来源类型")


def reset_state() -> None:
    """清掉 B 站排队状态（插件清理、用例用）"""
    global _bili_lock, _last_bili_at
    _bili_lock = None
    _last_bili_at = 0.0
