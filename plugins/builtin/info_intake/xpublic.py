"""X（推特）公开资料：经 FxTwitter 的公开接口查用户资料与最近推文

- 资料：`GET <接口>/2/profile/{handle}`；
- 推文：`GET <接口>/2/profile/{handle}/statuses?count=N`。

查不到（404、账号冻结、受保护、接口不给时间线）统一当「公开接口拿不到，可能需要登录才能看」，
由调用方如实转告；不找任何绕过登录的办法。只有 FxTwitter 自己连不上（超时、5xx）才算错误。
"""

import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, List, Optional

from pydantic import BaseModel, ConfigDict, ValidationError

from .net import FetchError, UpstreamStatusError

# 用户名：字母、数字、下划线，最多 15 位（X 的规则）
_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_PROFILE_LINK = re.compile(
    r"^(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})(?:[/?#].*)?$",
    re.IGNORECASE,
)
# 这几个状态码当「公开接口拿不到」：不存在 / 冻结 / 受保护 / 要登录
_UNAVAILABLE_STATUS = frozenset({401, 403, 404, 410})


# get_json(url)：调用方给的取数函数（带代理、时限与响应上限）
XJsonGetter = Callable[[str], Awaitable[Any]]


class XUnavailable(Exception):
    """公开接口拿不到这个账号（或它的推文）"""


def normalize_handle(raw: str) -> Optional[str]:
    """`@name`、`name`、`https://x.com/name` 都认成 `name`；不合规返回 None"""
    text = (raw or "").strip()
    match = _PROFILE_LINK.match(text)
    if match:
        text = match.group(1)
    text = text.lstrip("@")
    return text if _HANDLE.match(text) else None


class _Loose(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Website(_Loose):
    url: Optional[str] = None
    display_url: Optional[str] = None


class _Verification(_Loose):
    verified: Optional[bool] = None


class XProfile(_Loose):
    name: Optional[str] = None
    screen_name: Optional[str] = None
    description: Optional[str] = None
    location: Optional[str] = None
    protected: Optional[bool] = None
    followers: Optional[int] = None
    following: Optional[int] = None
    statuses: Optional[int] = None
    likes: Optional[int] = None
    joined: Optional[str] = None
    website: Optional[_Website] = None
    verification: Optional[_Verification] = None


class _ProfileResponse(_Loose):
    code: Any = None
    user: Optional[XProfile] = None


class _Media(_Loose):
    photos: List[Any] = []
    videos: List[Any] = []


class _Quote(_Loose):
    text: Optional[str] = None
    url: Optional[str] = None


class XPost(_Loose):
    url: Optional[str] = None
    text: Optional[str] = None
    created_at: Optional[str] = None
    likes: Optional[int] = None
    reposts: Optional[int] = None
    replies: Optional[int] = None
    views: Optional[int] = None
    media: Optional[_Media] = None
    quote: Optional[_Quote] = None


class _StatusesResponse(_Loose):
    code: Any = None
    results: List[Any] = []


@dataclass(frozen=True)
class XLookup:
    profile: XProfile
    posts: List[XPost]
    # 推文那一半的情况：ok / protected / unavailable / failed
    posts_state: str


def _api_base(base: str) -> str:
    return (base or "").strip().rstrip("/")


async def _get(get_json: XJsonGetter, url: str) -> Any:
    try:
        return await get_json(url)
    except UpstreamStatusError as e:
        if e.status in _UNAVAILABLE_STATUS:
            raise XUnavailable from None
        raise


async def fetch_profile(api_base: str, handle: str, get_json: XJsonGetter) -> XProfile:
    """Raises: XUnavailable（公开接口拿不到）、FetchError（FxTwitter 自己出问题）"""
    data = await _get(get_json, f"{_api_base(api_base)}/2/profile/{handle}")
    try:
        payload = _ProfileResponse.model_validate(data)
    except ValidationError:
        raise FetchError("FxTwitter 返回的格式不对") from None
    if payload.user is None or payload.code not in (None, 200, "200"):
        raise XUnavailable
    return payload.user


async def fetch_posts(api_base: str, handle: str, count: int, get_json: XJsonGetter) -> List[XPost]:
    """Raises: XUnavailable、FetchError（同上）"""
    data = await _get(get_json, f"{_api_base(api_base)}/2/profile/{handle}/statuses?count={int(count)}")
    try:
        payload = _StatusesResponse.model_validate(data)
    except ValidationError:
        raise FetchError("FxTwitter 返回的格式不对") from None
    if payload.code not in (None, 200, "200"):
        raise XUnavailable
    posts: List[XPost] = []
    for raw in payload.results:
        if isinstance(raw, dict) and raw.get("type") not in (None, "status"):
            continue  # 墓碑（已删除 / 受保护）之类
        try:
            post = XPost.model_validate(raw)
        except ValidationError:
            continue
        if post.text or post.media:
            posts.append(post)
        if len(posts) >= count:
            break
    if not posts:
        raise XUnavailable
    return posts


async def lookup_user(api_base: str, handle: str, count: int, get_json: XJsonGetter) -> XLookup:
    """资料拿不到抛 `XUnavailable`；资料拿到了、推文拿不到时照样返回，`posts_state` 写明原因"""
    profile = await fetch_profile(api_base, handle, get_json)
    if profile.protected:
        return XLookup(profile=profile, posts=[], posts_state="protected")
    try:
        posts = await fetch_posts(api_base, handle, count, get_json)
    except XUnavailable:
        return XLookup(profile=profile, posts=[], posts_state="unavailable")
    except FetchError:
        return XLookup(profile=profile, posts=[], posts_state="failed")
    return XLookup(profile=profile, posts=posts, posts_state="ok")
