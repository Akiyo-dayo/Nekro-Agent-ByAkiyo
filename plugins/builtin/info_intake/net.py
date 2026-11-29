"""出站：平台方接口的 JSON 请求，与模型给的网页地址、实例上自填的接口地址的抓取

两类地址口径不同：

- **平台方接口**（平台方的 SearXNG、Tavily、FxTwitter、热榜）：地址是写死的公开接口或平台方在全局配置里填的
  （调用方只从全局层读，见 `plugin.py`），按平台方出站处理（自建 SearXNG 多半在内网）。不跟随跳转；
  响应按解压后的字节数设上限，超了算失败。
- **租户口径的地址**：网页（地址由模型给，等同外人可控）与实例上自填的 SearXNG 地址（`request_tenant_json`）。
  按租户出站判据，比聊天素材下载更严——不认 `ALLOW_PRIVATE_NETWORK_DOWNLOAD`。每一跳先
  `assert_tenant_endpoint_url_safe`，建连接走 `download_http_transport(tenant=True)`（解析一次、校验全部结果、
  直连校验过的地址并核对对端，DNS 重绑无效）。跳转手动跟、逐跳复检；网页正文超过上限就截断，不报错，
  接口响应超过上限算失败。

两类请求都只收 gzip / identity，gzip 按剩余额度有界解压（`Content-Encoding: gzip` 的几十 KB 能展开成几十 GB，
交给 httpx 解压的话等不到计数就把进程撑爆）。整次请求（含跳转、读正文）共用一个总时限。

报错一律用宿主自己的固定文案（`FetchError`）：异常会回到沙盒、被模型读到，httpx 的原文里有完整链接。
"""

import asyncio
import json
import zlib
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.tools.common_util import (
    UnsafeDownloadUrlError,
    assert_tenant_endpoint_url_safe,
    tenant_target_unavailable_message,
)
from nekro_agent.tools.tenant_egress import download_http_transport

logger = get_sub_logger("info_intake")

# 平台方接口的响应上限（解压后）：热榜、搜索结果、推文列表都远小于这个数
API_MAX_BYTES = 2 * 1024 * 1024
# 网页最多跟几次跳转（http→https→www→落地页常见两三跳）
MAX_PAGE_REDIRECTS = 5
PAGE_SUBJECT = "网页地址"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
_ACCEPT_ENCODING = "gzip, identity"
_PAGE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": _ACCEPT_ENCODING,
}
_JSON_HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": _ACCEPT_ENCODING}
# 读网页只收文本类内容；图片、PDF、压缩包之类交给别的工具
_TEXT_CONTENT_TYPES = (
    "text/",
    "application/xhtml+xml",
    "application/xml",
    "application/json",
    "application/ld+json",
    "application/rss+xml",
    "application/atom+xml",
)


class FetchError(RuntimeError):
    """外部请求失败；文案是宿主写的固定文字，可以原样交给模型"""


class UpstreamStatusError(FetchError):
    """对方回了非 2xx（或不跟随的跳转）"""

    def __init__(self, status: int):
        super().__init__(f"对方返回 HTTP {status}")
        self.status = status


def normalize_proxy(proxy: Optional[str]) -> Optional[str]:
    """`127.0.0.1:7890` 这种不带协议的写法按 http:// 补上；空串当没配"""
    text = (proxy or "").strip()
    if not text:
        return None
    return text if "://" in text else f"http://{text}"


def safe_url_for_log(url: str) -> str:
    """日志里只留协议、主机、端口与路径：查询串里可能有签名，userinfo 里可能有口令"""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<invalid-url>"
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _content_decoder(content_encoding: str) -> Callable[[bytes, int], bytes]:
    """返回 `decode(原始块, 最多产出多少字节)`；只认 identity 与单层 gzip"""
    encoding = content_encoding.strip().lower()
    if encoding in ("", "identity"):
        return lambda chunk, limit: chunk[:limit]
    if encoding in ("gzip", "x-gzip"):
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)

        def inflate(chunk: bytes, limit: int) -> bytes:
            # max_length 封顶：产出不到 limit 时这一块的输入已经全部吃掉；到了 limit 调用方就截断收工
            try:
                return inflater.decompress(chunk, limit)
            except zlib.error:
                raise FetchError("压缩数据已损坏") from None

        return inflate
    raise FetchError("对方用了不支持的压缩格式")


async def read_capped(response: httpx.Response, limit: int) -> Tuple[bytes, bool]:
    """边读边按解压后的字节数计数，超过 `limit` 就停：返回 `(正文, 是否截断)`"""
    decode = _content_decoder(response.headers.get("content-encoding", ""))
    buffer = bytearray()
    async for chunk in response.aiter_raw():
        # 多要 1 个字节，用来分辨「正好读满」与「还有更多」
        buffer += decode(chunk, limit - len(buffer) + 1)
        if len(buffer) > limit:
            del buffer[limit:]
            return bytes(buffer), True
    return bytes(buffer), False


# ---------------------------------------------------------------------------
# 平台方接口
# ---------------------------------------------------------------------------


def build_api_client(*, proxy: Optional[str], timeout: float, trust_env: bool = True) -> httpx.AsyncClient:
    """平台方接口用的客户端（用例换成假传输层）

    `trust_env=False` 给本机 / 内网的自建服务（SearXNG）用：进程环境变量里的出网代理会把发往内网主机名的请求
    也送去外网代理。外网接口保持 `True`，只靠环境变量代理出网的部署要靠它。
    """
    return httpx.AsyncClient(proxy=proxy, timeout=timeout, follow_redirects=False, trust_env=trust_env)


async def request_json(
    method: str,
    url: str,
    *,
    proxy: Optional[str],
    timeout: float,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    max_bytes: int = API_MAX_BYTES,
    trust_env: bool = True,
) -> Any:
    """请求平台方接口并解析 JSON；`trust_env` 见 :func:`build_api_client`

    Raises:
        UpstreamStatusError: 对方回了非 2xx（跳转不跟随，也算在这里）
        FetchError: 超时、网络错误、响应超过上限、不是 JSON
    """
    request_headers = dict(_JSON_HEADERS)
    request_headers.update(headers or {})
    try:
        async with asyncio.timeout(timeout):
            async with build_api_client(proxy=proxy, timeout=timeout, trust_env=trust_env) as client:
                async with client.stream(
                    method, url, params=params, json=json_body, headers=request_headers
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raise UpstreamStatusError(response.status_code)
                    raw, truncated = await read_capped(response, max_bytes)
    except FetchError:
        raise
    except TimeoutError:
        raise FetchError("请求超时") from None
    except httpx.HTTPError as e:
        logger.warning(f"请求外部接口失败: {safe_url_for_log(url)}: {type(e).__name__}")
        raise FetchError(f"网络错误（{type(e).__name__}）") from None
    if truncated:
        raise FetchError("响应太大")
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        raise FetchError("返回的不是 JSON") from None


# ---------------------------------------------------------------------------
# 网页
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchedPage:
    final_url: str
    content_type: str
    charset: str
    body: bytes
    truncated: bool


def build_page_client(*, proxy: Optional[str], timeout: float) -> httpx.AsyncClient:
    """读网页用的客户端：租户口径的建连接办法，跳转由 `fetch_page` 自己跟（用例换成假传输层）

    环境代理由传输层按租户出站的规矩处理（经 HTTP(S) 代理时让它 `CONNECT` 校验过的地址），
    所以客户端自己 `trust_env=False`。
    """
    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        transport=download_http_transport(proxy=proxy, tenant=True),
        trust_env=False,
    )


PAGE_TIMEOUT_MESSAGE = "读网页超时"
# 宿主 DNS 不响应时（实测本机解析器时好时坏，一次卡 20 多秒），总时限多半在「解析域名」这一步到点，
# 以前一律说「读网页超时」，分不出是网站慢还是本机 DNS 的问题
DNS_TIMEOUT_MESSAGE = "解析网站域名超时（NA 这边的 DNS 没有响应，不是网站慢），稍后再试"


@dataclass
class _HopProgress:
    """抓网页走到哪一步：总时限到点时，分清是卡在解析域名（每一跳发请求前的判据要先解析）还是卡在之后"""

    resolving: bool = False


def _timeout_message(progress: _HopProgress, generic: str) -> str:
    return DNS_TIMEOUT_MESSAGE if progress.resolving else generic


def _is_resolve_timeout(error: httpx.ConnectTimeout) -> bool:
    """建连接时传输层自己解析域名超时（`tenant_egress` 报「主机名解析超时」）"""
    return "解析超时" in str(error)


async def _check_hop(url: str, subject: str) -> None:
    """每一跳发请求之前过租户判据；被拒与解析不到说成同一句，原因只进日志"""
    try:
        await assert_tenant_endpoint_url_safe(url, subject=subject)
    except UnsafeDownloadUrlError as e:
        logger.warning(f"租户口径出站被拒（{subject}）: {safe_url_for_log(url)}: {e}")
        raise FetchError(tenant_target_unavailable_message(subject)) from None


def _parse_content_type(value: str) -> Tuple[str, str]:
    media_type, _sep, rest = value.partition(";")
    charset = ""
    for param in rest.split(";"):
        key, _eq, val = param.partition("=")
        if key.strip().lower() == "charset":
            charset = val.strip().strip("\"'")
    return media_type.strip().lower(), charset


async def _fetch_page_hops(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int,
    *,
    headers: Dict[str, str] = _PAGE_HEADERS,
    subject: str = PAGE_SUBJECT,
    progress: Optional[_HopProgress] = None,
) -> FetchedPage:
    current = url
    progress = progress if progress is not None else _HopProgress()
    for _hop in range(MAX_PAGE_REDIRECTS + 1):
        progress.resolving = True
        await _check_hop(current, subject)
        progress.resolving = False
        try:
            request = client.build_request("GET", current, headers=headers)
            response = await client.send(request, stream=True)
        except httpx.InvalidURL:
            raise FetchError("网址或跳转目标不是合法的 URL") from None
        except UnsafeDownloadUrlError as e:
            # 传输层按判据拒（两次解析之间改口等）：与预检同一句
            logger.warning(f"租户口径出站在建连接时被拒（{subject}）: {safe_url_for_log(current)}: {e}")
            raise FetchError(tenant_target_unavailable_message(subject)) from None
        location = ""
        try:
            if response.status_code in _REDIRECT_STATUS:
                location = response.headers.get("location", "")
            else:
                if not 200 <= response.status_code < 300:
                    raise UpstreamStatusError(response.status_code)
                media_type, charset = _parse_content_type(response.headers.get("content-type", ""))
                if media_type and not media_type.startswith(_TEXT_CONTENT_TYPES):
                    raise FetchError("这个地址返回的不是网页（可能是图片、PDF 或下载文件）")
                body, truncated = await read_capped(response, max_bytes)
                return FetchedPage(
                    final_url=current,
                    content_type=media_type,
                    charset=charset,
                    body=body,
                    truncated=truncated,
                )
        finally:
            await response.aclose()
        if not location:
            raise FetchError("网页返回了跳转，但没有目标地址")
        try:
            current = urljoin(current, location)
        except ValueError:
            raise FetchError("网页的跳转目标不是合法的 URL") from None
    raise FetchError(f"网页跳转超过 {MAX_PAGE_REDIRECTS} 次")


async def fetch_page(url: str, *, proxy: Optional[str], timeout: float, max_bytes: int) -> FetchedPage:
    """抓一个网页：逐跳过租户出站判据，整次共用 `timeout` 秒，正文超过 `max_bytes` 截断

    Raises:
        FetchError: 地址被拒、连不上、超时、非 2xx、不是文本类内容、跳转太多
    """
    progress = _HopProgress()
    try:
        async with asyncio.timeout(timeout):
            async with build_page_client(proxy=proxy, timeout=timeout) as client:
                return await _fetch_page_hops(client, url, max_bytes, progress=progress)
    except FetchError:
        raise
    except TimeoutError:
        raise FetchError(_timeout_message(progress, PAGE_TIMEOUT_MESSAGE)) from None
    except httpx.ConnectTimeout as e:
        if _is_resolve_timeout(e):
            raise FetchError(DNS_TIMEOUT_MESSAGE) from None
        logger.warning(f"读网页连接超时: {safe_url_for_log(url)}")
        raise FetchError(PAGE_TIMEOUT_MESSAGE) from None
    except httpx.ConnectError:
        # 连不上与「建连接那一步按判据拒了」（`TenantEgressRejected`）说成同一句
        logger.warning(f"读网页连不上: {safe_url_for_log(url)}")
        raise FetchError("连不上这个网页：网络不通，或它指向不允许访问的地址") from None
    except httpx.HTTPError as e:
        logger.warning(f"读网页失败: {safe_url_for_log(url)}: {type(e).__name__}")
        raise FetchError(f"读网页失败（{type(e).__name__}）") from None


async def request_tenant_json(
    url: str,
    *,
    subject: str,
    proxy: Optional[str],
    timeout: float,
    params: Optional[Dict[str, Any]] = None,
    max_bytes: int = API_MAX_BYTES,
) -> Any:
    """GET 实例上自填的接口地址并解析 JSON：与读网页同一套租户出站

    逐跳 `assert_tenant_endpoint_url_safe`（私网、回环、链路本地、元数据地址都拒，DNS 解析后再判），
    建连接走租户传输层，跳转手动跟、每一跳复检。被拒与解析不到说成同一句（`subject` 开头），地址只进日志。

    Raises:
        UpstreamStatusError: 对方回了非 2xx
        FetchError: 地址被拒、超时、网络错误、跳转太多、响应超过上限、不是 JSON
    """
    try:
        target = str(httpx.URL(url).copy_merge_params(params)) if params else url
    except (httpx.InvalidURL, ValueError, TypeError):
        raise FetchError(f"{subject}不是合法的 URL") from None
    progress = _HopProgress()
    try:
        async with asyncio.timeout(timeout):
            async with build_page_client(proxy=proxy, timeout=timeout) as client:
                page = await _fetch_page_hops(
                    client, target, max_bytes, headers=_JSON_HEADERS, subject=subject, progress=progress
                )
    except FetchError:
        raise
    except TimeoutError:
        raise FetchError(_timeout_message(progress, "请求超时")) from None
    except httpx.ConnectTimeout as e:
        if _is_resolve_timeout(e):
            raise FetchError(DNS_TIMEOUT_MESSAGE) from None
        logger.warning(f"租户口径接口连接超时（{subject}）: {safe_url_for_log(url)}")
        raise FetchError("请求超时") from None
    except httpx.ConnectError:
        # 连不上与「建连接那一步按判据拒了」（`TenantEgressRejected`）说成同一句
        logger.warning(f"租户口径接口连不上（{subject}）: {safe_url_for_log(url)}")
        raise FetchError(f"连不上{subject}：网络不通，或它指向不允许访问的地址") from None
    except httpx.HTTPError as e:
        logger.warning(f"租户口径接口请求失败（{subject}）: {safe_url_for_log(url)}: {type(e).__name__}")
        raise FetchError(f"网络错误（{type(e).__name__}）") from None
    if page.truncated:
        raise FetchError("响应太大")
    try:
        return json.loads(page.body.decode("utf-8", errors="replace"))
    except ValueError:
        raise FetchError("返回的不是 JSON") from None
