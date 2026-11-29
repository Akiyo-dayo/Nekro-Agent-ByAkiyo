"""国内热榜：微博热搜、今日头条热榜、B 站热门、百度热搜

都是网页自己在用的公开 JSON 接口，不登录、不带 Cookie。这些接口没有文档、随时可能改字段或加风控，
所以解析写得宽松（字段缺了就跳过那一条），某个源整个拿不到时由调用方降级成一行「暂时拿不到」。
"""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, ValidationError

from .net import FetchError

# `get_json(url, headers)`：调用方给的取数函数（带代理、时限与响应上限）
JsonGetter = Callable[[str, Dict[str, str]], Awaitable[Any]]


@dataclass(frozen=True)
class HotItem:
    title: str
    heat: str
    url: str


class _Loose(BaseModel):
    model_config = ConfigDict(extra="ignore")


def _heat_text(value: Any) -> str:
    """热度统一成短文字：数字按「万」显示，字符串原样（交给调用方清洗）"""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return f"{value / 10000:.1f}万" if value >= 10000 else str(int(value))
    text = str(value).strip()
    if text.isdigit():
        return _heat_text(int(text))
    return text


def _http_link(url: Optional[str]) -> str:
    text = (url or "").strip()
    return text if text.lower().startswith(("http://", "https://")) else ""


def _validate(model: type, data: Any) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError:
        raise FetchError("接口返回的格式变了") from None


# --- 微博 -------------------------------------------------------------------

WEIBO_URL = "https://weibo.com/ajax/side/hotSearch"


class _WeiboItem(_Loose):
    word: Optional[str] = None
    num: Any = None
    is_ad: Any = None


class _WeiboData(_Loose):
    realtime: List[Any] = []


class _WeiboResponse(_Loose):
    ok: Any = None
    data: Optional[_WeiboData] = None


def parse_weibo(data: Any) -> List[HotItem]:
    payload = _validate(_WeiboResponse, data)
    if payload.data is None:
        raise FetchError("接口没有返回数据")
    items: List[HotItem] = []
    for raw in payload.data.realtime:
        try:
            entry = _WeiboItem.model_validate(raw)
        except ValidationError:
            continue
        if not entry.word or entry.is_ad:
            continue
        items.append(
            HotItem(
                title=entry.word,
                heat=_heat_text(entry.num),
                url=f"https://s.weibo.com/weibo?q={quote('#' + entry.word + '#')}",
            ),
        )
    return items


# --- 今日头条 ---------------------------------------------------------------

TOUTIAO_URL = "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"


class _ToutiaoItem(_Loose):
    # 接口原样的大驼峰字段名；小写写法也认，防它哪天改
    Title: Optional[str] = None
    title: Optional[str] = None
    QueryWord: Optional[str] = None
    HotValue: Any = None
    hot_value: Any = None
    Url: Optional[str] = None
    url: Optional[str] = None


class _ToutiaoResponse(_Loose):
    # `fixed_top_data` 是置顶条目，和百度的置顶一样不算进热榜
    data: List[Any] = []


def parse_toutiao(data: Any) -> List[HotItem]:
    payload = _validate(_ToutiaoResponse, data)
    items: List[HotItem] = []
    for raw in payload.data:
        try:
            entry = _ToutiaoItem.model_validate(raw)
        except ValidationError:
            continue
        title = (entry.Title or entry.title or entry.QueryWord or "").strip()
        if not title:
            continue
        url = _http_link(entry.Url) or _http_link(entry.url) or f"https://so.toutiao.com/search?keyword={quote(title)}"
        heat = entry.HotValue if entry.HotValue is not None else entry.hot_value
        items.append(HotItem(title=title, heat=_heat_text(heat), url=url))
    return items


# --- B 站 -------------------------------------------------------------------

BILIBILI_URL = "https://api.bilibili.com/x/web-interface/ranking/v2?rid=0&type=all"


class _BiliStat(_Loose):
    view: Any = None


class _BiliVideo(_Loose):
    title: Optional[str] = None
    bvid: Optional[str] = None
    stat: Optional[_BiliStat] = None


class _BiliData(_Loose):
    list: List[Any] = []


class _BiliResponse(_Loose):
    code: Any = None
    data: Optional[_BiliData] = None


def parse_bilibili(data: Any) -> List[HotItem]:
    payload = _validate(_BiliResponse, data)
    if payload.code not in (0, "0") or payload.data is None:
        # -352 之类：风控拦了
        raise FetchError("接口返回了错误码")
    items: List[HotItem] = []
    for raw in payload.data.list:
        try:
            video = _BiliVideo.model_validate(raw)
        except ValidationError:
            continue
        if not video.title:
            continue
        bvid = (video.bvid or "").strip()
        url = f"https://www.bilibili.com/video/{quote(bvid)}" if bvid.isalnum() else ""
        heat = _heat_text(video.stat.view if video.stat else None)
        items.append(HotItem(title=video.title, heat=f"{heat}播放" if heat else "", url=url))
    return items


# --- 百度 -------------------------------------------------------------------

BAIDU_URL = "https://top.baidu.com/api/board?platform=wise&tab=realtime"


class _BaiduEntry(_Loose):
    word: Optional[str] = None
    query: Optional[str] = None
    hotScore: Any = None  # 接口原样的驼峰字段名
    url: Optional[str] = None
    rawUrl: Optional[str] = None  # 接口原样的驼峰字段名
    isTop: Any = None  # 接口原样的驼峰字段名


class _BaiduCard(_Loose):
    content: List[Any] = []


class _BaiduData(_Loose):
    cards: List[Any] = []


class _BaiduResponse(_Loose):
    success: Any = None
    data: Optional[_BaiduData] = None


def _baidu_entries(cards: List[Any]) -> List[Any]:
    """`cards[].content[]`；有的版本条目外面还套一层 `content`"""
    entries: List[Any] = []
    for raw_card in cards:
        try:
            card = _BaiduCard.model_validate(raw_card)
        except ValidationError:
            continue
        for raw in card.content:
            if isinstance(raw, dict) and "word" not in raw and isinstance(raw.get("content"), list):
                entries.extend(raw["content"])
            else:
                entries.append(raw)
    return entries


def parse_baidu(data: Any) -> List[HotItem]:
    payload = _validate(_BaiduResponse, data)
    if payload.data is None:
        raise FetchError("接口没有返回数据")
    items: List[HotItem] = []
    for raw in _baidu_entries(payload.data.cards):
        try:
            entry = _BaiduEntry.model_validate(raw)
        except ValidationError:
            continue
        word = entry.word or entry.query
        if not word or entry.isTop:
            continue
        url = _http_link(entry.rawUrl) or _http_link(entry.url) or f"https://www.baidu.com/s?wd={quote(word)}"
        items.append(HotItem(title=word, heat=_heat_text(entry.hotScore), url=url))
    return items


# --- 汇总 -------------------------------------------------------------------


@dataclass(frozen=True)
class HotSource:
    key: str
    name: str
    url: str
    headers: Tuple[Tuple[str, str], ...]
    parse: Callable[[Any], List[HotItem]]
    aliases: Tuple[str, ...]


HOT_SOURCES: Dict[str, HotSource] = {
    source.key: source
    for source in (
        HotSource("weibo", "微博热搜", WEIBO_URL, (("Referer", "https://weibo.com/"),), parse_weibo, ("微博",)),
        HotSource(
            "toutiao",
            "今日头条热榜",
            TOUTIAO_URL,
            (("Referer", "https://www.toutiao.com/"),),
            parse_toutiao,
            ("头条", "今日头条"),
        ),
        HotSource(
            "bilibili",
            "B 站热门",
            BILIBILI_URL,
            (("Referer", "https://www.bilibili.com/"),),
            parse_bilibili,
            ("b站", "B站", "哔哩哔哩", "bili"),
        ),
        HotSource("baidu", "百度热搜", BAIDU_URL, (), parse_baidu, ("百度",)),
    )
}


def resolve_source(name: str) -> Optional[str]:
    """把模型给的源名（英文键或中文名）认成源键；认不出返回 None"""
    text = name.strip()
    lowered = text.lower()
    for source in HOT_SOURCES.values():
        if lowered == source.key or text in source.aliases or lowered in (alias.lower() for alias in source.aliases):
            return source.key
    return None


# 要登录才能看、这里拿不到的热榜：模型点名要时给一句明确的话，免得它改去读页面撞上登录 / 安全验证页
_LOGIN_ONLY_SOURCE_NAMES = frozenset({"zhihu", "知乎", "知乎热榜"})


def is_login_only_source(name: str) -> bool:
    """模型要的是不是知乎这类要登录的热榜"""
    return name.strip().lower() in _LOGIN_ONLY_SOURCE_NAMES


async def fetch_source(key: str, get_json: JsonGetter, limit: int) -> List[HotItem]:
    """拉一个源；拿不到、格式变了、一条都没解析出来都抛 `FetchError`"""
    source = HOT_SOURCES[key]
    data = await get_json(source.url, dict(source.headers))
    items = source.parse(data)
    if not items:
        raise FetchError("接口没有返回可用的条目")
    return items[:limit]
