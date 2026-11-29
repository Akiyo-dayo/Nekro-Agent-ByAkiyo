"""可替换的搜索后端：必应网页搜索、自建 SearXNG 与 Tavily

三个后端都把结果收成同一个形状（标题、链接、摘要），由调用方统一清洗、放进不可信块。
必应不用密钥：像浏览器一样打开搜索结果页，从页面里取出每条结果。
"""

import asyncio
import base64
import binascii
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlsplit

from pydantic import BaseModel, ConfigDict, ValidationError

from .extract import decode_body
from .net import FetchError, fetch_page, request_json, request_tenant_json

TAVILY_ENDPOINT = "https://api.tavily.com/search"
# 实例上自填的 SearXNG 被租户出站判据拒绝时，报错以它开头
SEARXNG_SUBJECT = "SearXNG 地址"
BING_DEFAULT_BASE = "https://www.bing.com"
# 必应结果页的 HTML 一般一两百 KB；多留一些余量，超出部分截掉（结果都在页面前半段）
BING_MAX_BYTES = 1024 * 1024
# 单条标题、摘要在解析阶段先截一刀，后面还会再按展示上限清洗
_BING_TEXT_CAP = 2000


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    snippet: str


class _Hit(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: Optional[str] = None
    url: Optional[str] = None
    content: Optional[str] = None


class _HitList(BaseModel):
    """SearXNG（`format=json`）与 Tavily 的响应都是 `{"results": [{title, url, content}, ...]}`"""

    model_config = ConfigDict(extra="ignore")

    results: List[Any] = []


def _parse_hits(data: Any, limit: int) -> List[SearchHit]:
    try:
        payload = _HitList.model_validate(data)
    except ValidationError:
        raise FetchError("搜索服务返回的格式不对") from None
    hits: List[SearchHit] = []
    for raw in payload.results:
        try:
            item = _Hit.model_validate(raw)
        except ValidationError:
            continue
        url = (item.url or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            continue
        hits.append(SearchHit(title=item.title or "", url=url, snippet=item.content or ""))
        if len(hits) >= limit:
            break
    return hits


async def search_searxng(
    base_url: str, query: str, limit: int, *, proxy: Optional[str], timeout: float, tenant: bool = False
) -> List[SearchHit]:
    """自建 SearXNG：`GET <根地址>/search?q=...&format=json`（实例要在 settings.yml 里开启 json 格式）

    - 平台方的地址（`tenant=False`）：不读进程环境变量里的代理，不走系统代理时就是直连（自建实例一般在本机或内网），
      走时用显式给的 `proxy`。
    - 实例上自填的地址（`tenant=True`）：按租户出站（`request_tenant_json`）——只许公网，跳转逐跳复检。
    """
    url = base_url.rstrip("/") + "/search"
    params: Dict[str, Any] = {"q": query, "format": "json", "safesearch": 1}
    if tenant:
        data = await request_tenant_json(url, subject=SEARXNG_SUBJECT, proxy=proxy, timeout=timeout, params=params)
    else:
        data = await request_json("GET", url, proxy=proxy, timeout=timeout, params=params, trust_env=False)
    return _parse_hits(data, limit)


async def search_tavily(
    api_key: str, query: str, limit: int, *, proxy: Optional[str], timeout: float
) -> List[SearchHit]:
    """Tavily：`POST /search`，密钥放 `Authorization: Bearer` 头"""
    data = await request_json(
        "POST",
        TAVILY_ENDPOINT,
        proxy=proxy,
        timeout=timeout,
        json_body={"query": query, "max_results": limit, "search_depth": "basic", "include_answer": False},
        headers={"Authorization": f"Bearer {api_key}"},
    )
    return _parse_hits(data, limit)


def decode_bing_link(href: str) -> str:
    """必应结果链接一般包在 `/ck/a?...&u=a1<base64url>` 跳转里：解出真实地址；解不出返回空串

    直接给的 http(s) 链接原样返回。必应自己的跳转页要跑脚本才跳，拿去读正文没用，所以解不出就丢掉。
    """
    link = (href or "").strip()
    try:
        parts = urlsplit(link)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https"):
        return ""
    host = (parts.hostname or "").lower()
    if not (host == "bing.com" or host.endswith(".bing.com")):
        return link
    if parts.path != "/ck/a":
        return ""
    encoded = (parse_qs(parts.query).get("u") or [""])[0]
    if not encoded.startswith("a1"):
        return ""
    payload = encoded[2:]
    try:
        target = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return ""
    return target if target.lower().startswith(("http://", "https://")) else ""


class _BingResultParser(HTMLParser):
    """从必应结果页里取 `li.b_algo`：`h2 > a` 是标题和链接，之后第一个 `p` 是摘要"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: List[Tuple[str, str, str]] = []
        self.captcha = False
        self.results_page = False  # 页面里有没有结果列表 `#b_results`（搜不到时也有，只是空的）
        self.depth = 0  # 当前在第几层 li 里（0 表示不在结果里）
        self._href = ""
        self._title: List[str] = []
        self._snippet: List[str] = []
        self._in_h2 = False
        self._in_title = False
        self._in_snippet = False
        self._snippet_done = False

    def _start_item(self) -> None:
        self.depth = 1
        self._href = ""
        self._title = []
        self._snippet = []
        self._in_h2 = self._in_title = self._in_snippet = self._snippet_done = False

    def finish_item(self) -> None:
        self.depth = 0
        title = " ".join("".join(self._title).split())[:_BING_TEXT_CAP]
        snippet = " ".join("".join(self._snippet).split())[:_BING_TEXT_CAP]
        if self._href and title:
            self.items.append((title, self._href, snippet))

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr: Dict[str, str] = {key: value or "" for key, value in attrs}
        if tag == "form" and "captcha" in attr.get("action", "").lower():
            self.captcha = True
        if attr.get("id") == "b_results":
            self.results_page = True
        if self.depth == 0:
            if tag == "li" and "b_algo" in attr.get("class", "").split():
                self._start_item()
            return
        if tag == "li":
            self.depth += 1
        elif tag == "h2" and not self._href:
            self._in_h2 = True
        elif tag == "a" and self._in_h2 and not self._href:
            self._href = attr.get("href", "")
            self._in_title = True
        elif tag == "p" and self._href and not self._in_h2 and not self._snippet_done:
            self._in_snippet = True

    def handle_endtag(self, tag: str) -> None:
        if self.depth == 0:
            return
        if tag == "li":
            self.depth -= 1
            if self.depth == 0:
                self.finish_item()
        elif tag == "a":
            self._in_title = False
        elif tag == "h2":
            self._in_h2 = self._in_title = False
        elif tag == "p" and self._in_snippet:
            self._in_snippet = False
            self._snippet_done = True

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
        elif self._in_snippet:
            self._snippet.append(data)


def parse_bing_results(html: str, limit: int) -> List[SearchHit]:
    """解析必应结果页；页面是人机验证时抛 `FetchError`，没有结果返回空列表"""
    parser = _BingResultParser()
    parser.feed(html)
    parser.close()
    if parser.depth:
        # 页面被截断在某条结果中间：已经读到的标题和链接照样收下
        parser.finish_item()
    hits: List[SearchHit] = []
    seen = set()
    for title, href, snippet in parser.items:
        url = decode_bing_link(href)
        if not url or url in seen:
            continue
        seen.add(url)
        hits.append(SearchHit(title=title, url=url, snippet=snippet))
        if len(hits) >= limit:
            break
    if not hits and parser.captcha:
        raise FetchError("必应要求人机验证，暂时搜不了")
    if not hits and not parser.results_page:
        # 例如 cn.bing.com 在境外会 301 到 www.bing.com 首页，搜索词丢了：别当成「没搜到」
        raise FetchError("必应没有返回搜索结果页（可能被跳到了首页），请管理员检查信息摄入插件的必应地址")
    return hits


def _decode_and_parse_bing(body: bytes, charset: str, limit: int) -> List[SearchHit]:
    return parse_bing_results(decode_body(body, charset), limit)


def bing_search_url(base_url: str, query: str) -> str:
    """必应结果页地址；`base_url` 是平台方配置的根地址（例如 https://cn.bing.com）"""
    return base_url.rstrip("/") + "/search?" + urlencode({"q": query})


async def search_bing(
    base_url: str, query: str, limit: int, *, proxy: Optional[str], timeout: float
) -> List[SearchHit]:
    """必应网页搜索：像浏览器一样打开结果页再解析，不需要密钥。解码与解析是纯 Python 的活，放进线程跑"""
    page = await fetch_page(bing_search_url(base_url, query), proxy=proxy, timeout=timeout, max_bytes=BING_MAX_BYTES)
    return await asyncio.to_thread(_decode_and_parse_bing, page.body, page.charset, limit)
