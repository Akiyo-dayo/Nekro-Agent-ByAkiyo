"""B 站视频链接：公开接口取播放地址与字幕

B 站视频页（`www.bilibili.com/video/BV...`、`b23.tv/...` 短链）下回来是网页，不是视频文件。这里只用
**不登录**的公开接口把它换成两样东西：

1. 一份低清 MP4，落成工作目录里的私有副本，后面与普通链接走同一条探测、抽帧或直传的路；
2. 官方字幕或 AI 字幕（`ENABLE_BILIBILI_SUBTITLES` 开着时），代替音轨转写。拿不到就跳过，不影响分析。
   实测不登录时 B 站多半不给字幕（字幕列表为空），这时音轨照转写开关处理，转写关着就只看画面。

WBI 签名、设备 cookie、风控重试与负缓存、链接识别都在共享模块 `nekro_agent/services/bilibili_public.py`
（媒体抓取与订阅推送也用它）。这里只留视频分析自己的部分：取低清流落盘、取字幕。共享模块抛的
`BiliPublicError` 在这里换成 `VideoAnalysisError`，文案不变。

## 出站

接口、短链、字幕、视频流全部走插件现有的下载防护：每次请求前 `assert_download_url_safe`，建连接走
`download_http_transport`（`source.guarded_download_client`），不跟重定向，响应边读边计数。
请求头是桌面浏览器 UA 与 Referer（B 站的视频流要求 Referer）；除匿名设备 cookie 外不带任何凭据。

## 不可信内容

字幕是外部文本。这里只把它排成「[分:秒] 内容」的纯文本；进提示词之前由调用方过 `sanitize_block_text`
并用不可信块包起来（见 `inference.py`）。标题、简介、UP 主信息一概不用。
"""

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.services.bilibili_public import (
    REQUEST_HEADERS,
    UNAVAILABLE_MESSAGE,
    BilibiliRef,
    BiliPublicError,
    _Fetched,
    _get,
    _get_data,
    _ids,
    _pick_page,
    _PlayData,
    _resolve_short_link,
    _ViewData,
    is_bilibili_link,
    parse_video_url,
    reset_session_cache,
)

from .media import INPUT_NAME, VideoAnalysisError
from .source import download_video, guarded_download_client, safe_url_for_log

logger = get_sub_logger("video_analysis")

# 低清就够：抽帧会缩到 FRAME_MAX_EDGE，直传时上游也按每秒 1 帧采样；不登录本来也拿不到高清
_PLAY_QUALITY = "32"
# 优先的字幕语言：简体、繁体、其他中文
_PREFERRED_LANGS = ("zh-CN", "zh-Hans", "zh", "zh-Hant", "zh-TW", "zh-HK")

__all__ = [
    "REQUEST_HEADERS",
    "UNAVAILABLE_MESSAGE",
    "BilibiliRef",
    "Subtitles",
    "_Fetched",
    "choose_subtitle",
    "fetch_subtitles",
    "format_subtitles",
    "is_bilibili_link",
    "materialize_bilibili",
    "parse_video_url",
    "reset_session_cache",
    "subtitle_url",
]


@dataclass(frozen=True)
class Subtitles:
    """排好的字幕文本与来源；`ai` 为真时是 B 站自动生成的"""

    text: str
    ai: bool

    @property
    def note(self) -> str:
        kind = "AI 字幕" if self.ai else "官方字幕"
        return f"已使用 B 站{kind}代替音轨转写"


class _SubtitleItem(BaseModel):
    lan: str = ""
    subtitle_url: str = ""
    type: int = 0


class _SubtitleList(BaseModel):
    items: List[_SubtitleItem] = Field(default_factory=list, alias="list")
    subtitles: List[_SubtitleItem] = Field(default_factory=list)

    model_config = ConfigDict(populate_by_name=True)


class _PlayerData(BaseModel):
    subtitle: Optional[_SubtitleList] = None
    # 接口标明「要登录才能取字幕」；只用来让日志分清「这个视频没有字幕」与「不登录拿不到」
    need_login_subtitle: bool = False


class _SubtitleLine(BaseModel):
    start: float = Field(default=0, alias="from")
    content: str = ""

    model_config = ConfigDict(populate_by_name=True)


class _SubtitleFile(BaseModel):
    body: List[_SubtitleLine] = Field(default_factory=list)


def _is_ai(item: _SubtitleItem) -> bool:
    return item.lan.lower().startswith("ai-") or item.type == 1


def choose_subtitle(items: List[_SubtitleItem]) -> Optional[_SubtitleItem]:
    """官方字幕优先于 AI 字幕；同一档里中文优先，其次随便一条"""
    usable = [item for item in items if item.subtitle_url]
    if not usable:
        return None

    def rank(item: _SubtitleItem) -> tuple[int, int]:
        lang = item.lan[3:] if item.lan.lower().startswith("ai-") else item.lan
        lang_rank = _PREFERRED_LANGS.index(lang) if lang in _PREFERRED_LANGS else len(_PREFERRED_LANGS)
        return (1 if _is_ai(item) else 0, lang_rank)

    return min(usable, key=rank)


def subtitle_url(raw: str) -> str:
    """字幕地址常写成 `//host/path`，补上 https"""
    return f"https:{raw}" if raw.startswith("//") else raw


def format_subtitles(lines: List[_SubtitleLine]) -> str:
    rendered: List[str] = []
    for line in lines:
        content = line.content.strip()
        if not content:
            continue
        seconds = max(0, int(line.start))
        rendered.append(f"[{seconds // 60:02d}:{seconds % 60:02d}] {content}")
    return "\n".join(rendered)


async def fetch_subtitles(
    client: httpx.AsyncClient, ref: BilibiliRef, view: _ViewData, cid: int
) -> Optional[Subtitles]:
    """取官方字幕或 AI 字幕；任何一步拿不到都返回 None，只记日志

    日志只写这一步的事实：音轨之后怎么处理（转写、直传还是只看画面）由调用方决定，也由调用方记。
    不登录时 B 站多半不给字幕（字幕列表为空，有时标明要登录），这是常态。
    """
    candidates: List[_SubtitleItem] = []
    need_login = False
    player_failed = False
    try:
        if view.subtitle is not None:
            candidates.extend(_SubtitleList.model_validate(view.subtitle).items)
    except ValidationError as e:
        logger.info(f"B 站视频信息里的字幕列表格式不对: {type(e).__name__}")
    try:
        player = _PlayerData.model_validate(await _get_data(client, "/x/player/wbi/v2", {**_ids(ref), "cid": str(cid)}))
        need_login = player.need_login_subtitle
        if player.subtitle is not None:
            candidates.extend(player.subtitle.subtitles)
    except (BiliPublicError, ValidationError) as e:
        player_failed = True
        logger.info(f"B 站播放器接口没有给出字幕列表: {type(e).__name__}")
    chosen = choose_subtitle(candidates)
    if chosen is None:
        if player_failed:
            # 接口出错（例如风控 -352）时并不知道有没有字幕，不能写成「字幕列表为空」
            reason = "播放器接口出错，没拿到字幕列表"
        elif need_login:
            reason = "接口标明要登录才能取字幕"
        else:
            reason = "字幕列表为空"
        logger.info(f"B 站没有给出字幕（{reason}）")
        return None
    url = subtitle_url(chosen.subtitle_url)
    try:
        fetched = await _get(client, url)
        if fetched.status != 200:
            raise VideoAnalysisError(f"HTTP {fetched.status}")  # noqa: TRY301
        parsed = _SubtitleFile.model_validate(fetched.json())
    except (httpx.HTTPError, ValueError) as e:  # 含 VideoAnalysisError、BiliPublicError、ValidationError
        logger.info(f"B 站字幕下载失败: {safe_url_for_log(url)}, {type(e).__name__}")
        return None
    text = format_subtitles(parsed.body)
    if not text:
        return None
    return Subtitles(text=text, ai=_is_ai(chosen))


async def _resolve_stream(
    client: httpx.AsyncClient, source: str, *, max_bytes: int, max_duration: int, want_subtitles: bool
) -> tuple[str, Optional[Subtitles]]:
    """接口那一段：返回低清流地址与字幕。共享模块的错误原样往外抛，由调用方换类型"""
    ref = parse_video_url(source) or await _resolve_short_link(client, source)
    try:
        view = _ViewData.model_validate(await _get_data(client, "/x/web-interface/wbi/view", _ids(ref)))
    except ValidationError as e:
        raise VideoAnalysisError(UNAVAILABLE_MESSAGE) from e
    page = _pick_page(view, ref.page)
    if page.duration > max_duration:
        raise VideoAnalysisError(f"视频时长 {page.duration:.0f} 秒，超过上限 {max_duration} 秒")

    try:
        play = _PlayData.model_validate(
            await _get_data(
                client,
                "/x/player/wbi/playurl",
                {**_ids(ref), "cid": str(page.cid), "qn": _PLAY_QUALITY, "fnval": "1", "platform": "html5"},
            ),
        )
    except ValidationError as e:
        raise VideoAnalysisError(UNAVAILABLE_MESSAGE) from e
    stream = next((item for item in play.durl if item.url), None)
    if stream is None:
        raise VideoAnalysisError(UNAVAILABLE_MESSAGE)
    if stream.size > max_bytes:
        raise VideoAnalysisError(f"视频超过大小上限 {max_bytes // (1024 * 1024)} MB")

    subtitles = await fetch_subtitles(client, ref, view, page.cid) if want_subtitles else None
    return stream.url, subtitles


async def materialize_bilibili(
    source: str,
    workdir: Path,
    *,
    max_bytes: int,
    max_redirects: int,
    max_duration: int,
    want_subtitles: bool,
) -> Optional[Subtitles]:
    """把 B 站视频页落成 `<workdir>/input.video`，顺带返回字幕（没有或没开时为 None）

    时长在下载之前就按接口给的值判一次：超限的视频不该先下几十 MB 再报错。之后 ffprobe 照常再判。
    """
    async with guarded_download_client(REQUEST_HEADERS) as client:
        try:
            stream_url, subtitles = await _resolve_stream(
                client, source, max_bytes=max_bytes, max_duration=max_duration, want_subtitles=want_subtitles
            )
        except VideoAnalysisError:
            raise
        except BiliPublicError as e:
            raise VideoAnalysisError(str(e)) from e

    dest = workdir / INPUT_NAME
    logger.info(f"下载 B 站视频流: {safe_url_for_log(stream_url)}")
    await download_video(stream_url, dest, max_bytes=max_bytes, max_redirects=max_redirects, headers=REQUEST_HEADERS)
    if dest.stat().st_size == 0:
        raise VideoAnalysisError("视频文件是空的")
    return subtitles
