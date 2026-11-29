"""视频分析：B 站接口的 WBI 签名、设备 cookie 与风控重试

守的是这几条：

1. mixin_key 与 `w_rid` 的算法：用公开文档里的示例向量核对，再用一份独立写的实现在随机参数上交叉验证；
2. 签名参数按 key 排序、值里去掉 `!'()*`，发出去的查询串就是签名用的那一串；
3. key 按北京时间的日期缓存，跨天重取；遇到风控（HTTP 412 / code -352）强制刷新 key 与 cookie 重试一次，
   还不行就报固定的错，不会无限重试；
4. 设备 cookie 取不到（spi 报错、连不上、回的东西不对）时照样发请求，不带 Cookie；
5. 每次请求都先过下载防护的预检。

上游是 `httpx.MockTransport` 扮演的假 B 站，不联网。

向量出处：社区文档 SocialSisterYi/bilibili-API-collect 的 `docs/misc/sign/wbi.md` 示例——
img_key `7cd084941338484aae1ad9425b84077c`、sub_key `4932caff0ff746eab6f01bf08b70ac45` 得 mixin_key
`ea1db124af3c7062474693fa704f4ff8`；参数 `foo=114, bar=514, zab=1919810`、`wts=1_702_204_169` 得
`w_rid=8f6f2b5b3d485fe1886cec6a0be8c5d4`。这几个值另用下面的独立实现复算过，结果一致。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import string
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import httpx
import pytest

from nekro_agent.services import bilibili_public as bilibili
from nekro_agent.services.bilibili_public import BiliPublicError

DOC_IMG_KEY = "7cd084941338484aae1ad9425b84077c"
DOC_SUB_KEY = "4932caff0ff746eab6f01bf08b70ac45"
DOC_MIXIN_KEY = "ea1db124af3c7062474693fa704f4ff8"
DOC_WTS = 1_702_204_169
# 普通用例用的固定时间戳
FIXED_WTS = 2_000_000_000
DOC_W_RID = "8f6f2b5b3d485fe1886cec6a0be8c5d4"

BUVID3 = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE12345infoc"
BUVID4 = "FFFFFFFF-0000-1111-2222-333333333333-abcdef-ghi%3D%3D"
# 2026-11-25 12:00 北京时间
NOON_BEIJING = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc).timestamp()

# ---------------------------------------------------------------------------
# 独立实现：不复用插件里的任何函数，编码按 encodeURIComponent 的规格逐字节写
# ---------------------------------------------------------------------------

_INDEPENDENT_TABLE = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]  # fmt: skip
_URI_UNRESERVED = set(string.ascii_letters + string.digits + "-_.!~*'()")


def _encode_uri_component(text: str) -> str:
    out: List[str] = []
    for char in text:
        if char in _URI_UNRESERVED:
            out.append(char)
        else:
            out.extend(f"%{byte:02X}" for byte in char.encode("utf-8"))
    return "".join(out)


def _independent_mixin(img_key: str, sub_key: str) -> str:
    joined = img_key + sub_key
    out = ""
    for index in _INDEPENDENT_TABLE:
        if len(out) == 32:
            break
        out += joined[index]
    return out


def _independent_w_rid(params: Dict[str, str], mixin_key: str, wts: int) -> str:
    full = dict(params)
    full["wts"] = str(wts)
    pieces = []
    for key in sorted(full):
        value = "".join(char for char in full[key] if char not in "!'()*")
        pieces.append(f"{_encode_uri_component(key)}={_encode_uri_component(value)}")
    return hashlib.md5(("&".join(pieces) + mixin_key).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 假 B 站
# ---------------------------------------------------------------------------


def _json(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(payload).encode(), headers={"content-type": "application/json"})


class FakeBili:
    """按路径分发；记录每次请求的路径、原始查询串与 Cookie 头"""

    def __init__(self) -> None:
        self.requests: List[Tuple[str, str, Optional[str]]] = []
        # 过了预检的地址；假时钟
        self.checked: List[str] = []
        self.clock: Dict[str, float] = {"now": NOON_BEIJING}
        self.spi: Callable[[], httpx.Response] = lambda: _json({"code": 0, "data": {"b_3": BUVID3, "b_4": BUVID4}})
        self.nav: Callable[[], httpx.Response] = lambda: _json(
            {
                "code": -101,
                "message": "账号未登录",
                "data": {
                    "isLogin": False,
                    "wbi_img": {
                        "img_url": f"https://i0.hdslb.com/bfs/wbi/{DOC_IMG_KEY}.png",
                        "sub_url": f"https://i0.hdslb.com/bfs/wbi/{DOC_SUB_KEY}.png",
                    },
                },
            }
        )
        # 依次给出接口的回复；用完之后一律成功
        self.api_replies: List[httpx.Response] = []

    def paths(self, prefix: str) -> List[str]:
        return [path for path, _, _ in self.requests if path.startswith(prefix)]

    def api_requests(self) -> List[Tuple[str, str, Optional[str]]]:
        return [item for item in self.requests if item[0] == "/x/web-interface/wbi/view"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        query = request.url.query.decode("ascii")
        self.requests.append((request.url.path, query, request.headers.get("cookie")))
        if request.url.path == "/x/frontend/finger/spi":
            return self.spi()
        if request.url.path == "/x/web-interface/nav":
            return self.nav()
        if request.url.path == "/x/web-interface/wbi/view":
            if self.api_replies:
                return self.api_replies.pop(0)
            return _json({"code": 0, "data": {"bvid": "BV1xx411c7mD", "cid": 1}})
        return httpx.Response(404)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeBili]:
    server = FakeBili()

    async def record_guard(url: str) -> None:
        server.checked.append(url)

    monkeypatch.setattr(bilibili, "assert_download_url_safe", record_guard)
    monkeypatch.setattr(bilibili, "_now", lambda: server.clock["now"])
    bilibili.reset_session_cache()
    yield server
    bilibili.reset_session_cache()


def _client(server: FakeBili) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(server.handler), headers=bilibili.REQUEST_HEADERS)


async def _view(server: FakeBili) -> Dict[str, Any]:
    async with _client(server) as client:
        return await bilibili._get_data(client, "/x/web-interface/wbi/view", {"bvid": "BV1xx411c7mD"})


def _query_dict(query: str) -> Dict[str, str]:
    return dict(pair.split("=", 1) for pair in query.split("&") if pair)


# ---------------------------------------------------------------------------
# 1. 算法
# ---------------------------------------------------------------------------


class TestAlgorithm:
    def test_the_table_is_a_permutation_of_64(self) -> None:
        assert sorted(bilibili._MIXIN_KEY_ENC_TAB) == list(range(64))
        assert list(bilibili._MIXIN_KEY_ENC_TAB) == _INDEPENDENT_TABLE

    def test_mixin_key_matches_the_documented_example(self) -> None:
        assert bilibili.wbi_mixin_key(DOC_IMG_KEY, DOC_SUB_KEY) == DOC_MIXIN_KEY
        assert _independent_mixin(DOC_IMG_KEY, DOC_SUB_KEY) == DOC_MIXIN_KEY

    def test_w_rid_matches_the_documented_example(self) -> None:
        signed = bilibili.sign_wbi({"foo": "114", "bar": "514", "zab": "1919810"}, DOC_MIXIN_KEY, DOC_WTS)
        assert signed == [
            ("bar", "514"),
            ("foo", "114"),
            ("wts", str(DOC_WTS)),
            ("zab", "1919810"),
            ("w_rid", DOC_W_RID),
        ]
        assert bilibili.encode_query(signed[:-1]) == f"bar=514&foo=114&wts={DOC_WTS}&zab=1919810"
        assert _independent_w_rid({"foo": "114", "bar": "514", "zab": "1919810"}, DOC_MIXIN_KEY, DOC_WTS) == DOC_W_RID

    def test_short_keys_are_refused(self) -> None:
        with pytest.raises(ValueError):
            bilibili.wbi_mixin_key("abc", "def")

    def test_random_inputs_agree_with_the_independent_implementation(self) -> None:
        rng = random.Random(235)
        alphabet = string.ascii_letters + string.digits + " !'()*~-_.&=+/?#%中文😀"
        for _ in range(200):
            img = "".join(rng.choice("0123456789abcdef") for _ in range(32))
            sub = "".join(rng.choice("0123456789abcdef") for _ in range(32))
            params = {
                "".join(rng.choice(string.ascii_lowercase + "_") for _ in range(rng.randint(1, 8))): "".join(
                    rng.choice(alphabet) for _ in range(rng.randint(0, 12))
                )
                for _ in range(rng.randint(1, 5))
            }
            params.pop("wts", None)
            params.pop("w_rid", None)
            wts = rng.randint(1_600_000_000, 1_900_000_000)
            mixin = bilibili.wbi_mixin_key(img, sub)
            assert mixin == _independent_mixin(img, sub)
            signed = bilibili.sign_wbi(params, mixin, wts)
            assert signed[-1] == ("w_rid", _independent_w_rid(params, mixin, wts))


class TestSortingAndFiltering:
    def test_keys_are_sorted_and_values_lose_the_reserved_characters(self) -> None:
        signed = bilibili.sign_wbi({"z": "a!b'c(d)e*f", "a": "x y", "m": "中"}, DOC_MIXIN_KEY, FIXED_WTS)
        assert [key for key, _ in signed] == ["a", "m", "wts", "z", "w_rid"]
        assert dict(signed)["z"] == "abcdef"
        assert bilibili.encode_query(signed[:-1]) == f"a=x%20y&m=%E4%B8%AD&wts={FIXED_WTS}&z=abcdef"

    def test_a_caller_supplied_wts_is_overridden(self) -> None:
        signed = bilibili.sign_wbi({"wts": "1", "bvid": "BV1"}, DOC_MIXIN_KEY, FIXED_WTS)
        assert dict(signed)["wts"] == str(FIXED_WTS)
        assert [key for key, _ in signed].count("wts") == 1

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (f"https://i0.hdslb.com/bfs/wbi/{DOC_IMG_KEY}.png", DOC_IMG_KEY),
            (f"https://i0.hdslb.com/bfs/wbi/{DOC_SUB_KEY}.png?x=1", DOC_SUB_KEY),
            (f"https://i0.hdslb.com/bfs/wbi/{DOC_IMG_KEY}", DOC_IMG_KEY),
            ("https://i0.hdslb.com/bfs/wbi/short.png", ""),
            ("https://i0.hdslb.com/bfs/wbi/" + "z" * 31 + "!.png", ""),
            ("", ""),
        ],
    )
    def test_keys_come_from_the_image_file_names(self, url: str, expected: str) -> None:
        assert bilibili.wbi_key_from_url(url) == expected

    async def test_the_query_on_the_wire_is_exactly_the_signed_one(self, fake: FakeBili) -> None:
        fake.clock["now"] = DOC_WTS
        async with _client(fake) as client:
            await bilibili._get_data(
                client, "/x/web-interface/wbi/view", {"foo": "114", "bar": "514", "zab": "1919810"}
            )
        (_, query, _) = fake.api_requests()[0]
        assert query == f"bar=514&foo=114&wts={DOC_WTS}&zab=1919810&w_rid={DOC_W_RID}"

    def test_beijing_midnight(self) -> None:
        # 2026-11-25 12:00 北京时间 -> 下一个北京零点是 2026-11-26 00:00 北京时间 = 2026-11-25 16:00 UTC
        assert bilibili._next_beijing_midnight(NOON_BEIJING) == NOON_BEIJING + 12 * 3600
        # 北京时间 23:59:59 还是当天
        assert bilibili._next_beijing_midnight(NOON_BEIJING + 12 * 3600 - 1) == NOON_BEIJING + 12 * 3600


# ---------------------------------------------------------------------------
# 2. 缓存、刷新与重试
# ---------------------------------------------------------------------------


class TestSession:
    async def test_every_request_is_signed_carries_the_device_cookie_and_passes_the_guard(self, fake: FakeBili) -> None:
        data = await _view(fake)

        assert data["cid"] == 1
        assert [path for path, _, _ in fake.requests] == [
            "/x/frontend/finger/spi",
            "/x/web-interface/nav",
            "/x/web-interface/wbi/view",
        ]
        (_, query, cookie) = fake.api_requests()[0]
        sent = _query_dict(query)
        assert sent["wts"] == str(int(NOON_BEIJING))
        assert sent["w_rid"] == _independent_w_rid({"bvid": "BV1xx411c7mD"}, DOC_MIXIN_KEY, int(NOON_BEIJING))
        assert cookie == f"buvid3={BUVID3}; buvid4={BUVID4}; b_nut={int(NOON_BEIJING)}"
        assert fake.requests[1][2] == cookie, "nav 也带上设备 cookie"
        assert fake.requests[0][2] is None, "取 cookie 那一次本身不带"
        checked = fake.checked
        assert [url.split("?")[0] for url in checked] == [
            "https://api.bilibili.com/x/frontend/finger/spi",
            "https://api.bilibili.com/x/web-interface/nav",
            "https://api.bilibili.com/x/web-interface/wbi/view",
        ], "每次请求之前都过了下载防护的预检"
        assert checked[2].endswith(query)

    async def test_keys_are_cached_for_the_day_and_refetched_after_beijing_midnight(self, fake: FakeBili) -> None:
        await _view(fake)
        fake.clock["now"] = NOON_BEIJING + 6 * 3600
        await _view(fake)
        assert len(fake.paths("/x/web-interface/nav")) == 1
        assert len(fake.paths("/x/frontend/finger/spi")) == 1

        fake.clock["now"] = NOON_BEIJING + 12 * 3600 + 1
        await _view(fake)
        assert len(fake.paths("/x/web-interface/nav")) == 2, "过了北京零点重取 key"
        assert len(fake.paths("/x/frontend/finger/spi")) == 1, "cookie 不跟着按天刷新"

    async def test_a_failed_signature_forces_a_refresh_and_one_retry(self, fake: FakeBili) -> None:
        await _view(fake)
        fake.api_replies = [_json({"code": -352, "message": "风控校验失败"})]

        data = await _view(fake)

        assert data["cid"] == 1
        assert len(fake.api_requests()) == 3
        assert len(fake.paths("/x/web-interface/nav")) == 2, "签名没过就强制刷新 key，不等到第二天"
        assert len(fake.paths("/x/frontend/finger/spi")) == 2

    async def test_http_412_refreshes_once_and_retries(self, fake: FakeBili) -> None:
        fake.api_replies = [httpx.Response(412, content=b"<html>blocked</html>")]

        data = await _view(fake)

        assert data["cid"] == 1
        assert [path for path, _, _ in fake.requests] == [
            "/x/frontend/finger/spi",
            "/x/web-interface/nav",
            "/x/web-interface/wbi/view",
            "/x/frontend/finger/spi",
            "/x/web-interface/nav",
            "/x/web-interface/wbi/view",
        ]

    @pytest.mark.parametrize(
        "reply",
        [
            lambda: httpx.Response(412, content=b"<html>blocked</html>"),
            lambda: _json({"code": -352, "message": "风控校验失败"}),
            lambda: _json({"code": -412, "message": "请求被拦截"}),
        ],
    )
    async def test_still_blocked_after_the_retry_gives_the_fixed_error(
        self, fake: FakeBili, reply: Callable[[], httpx.Response]
    ) -> None:
        fake.api_replies = [reply(), reply(), reply()]

        with pytest.raises(BiliPublicError) as raised:
            await _view(fake)

        assert str(raised.value) == bilibili.UNAVAILABLE_MESSAGE
        assert len(fake.api_requests()) == 2, "只重试一次"

    async def test_other_errors_are_not_retried(self, fake: FakeBili) -> None:
        fake.api_replies = [_json({"code": -404, "message": "啥都木有"})]

        with pytest.raises(BiliPublicError, match="无法通过 B 站公开接口"):
            await _view(fake)

        assert len(fake.api_requests()) == 1

    @pytest.mark.parametrize(
        "spi",
        [
            lambda: httpx.Response(500, content=b"oops"),
            lambda: httpx.Response(412, content=b"<html>blocked</html>"),
            lambda: httpx.Response(200, content=b"not json"),
            lambda: _json({"code": -400, "message": "bad"}),
            lambda: _json({"code": 0, "data": {"b_3": ""}}),
            lambda: _json({"code": 0, "data": {"b_3": "x; SESSDATA=stolen"}}),
            lambda: _json({"code": 0, "data": ["not", "a", "dict"]}),
        ],
    )
    async def test_without_a_device_cookie_it_still_tries(
        self, fake: FakeBili, spi: Callable[[], httpx.Response]
    ) -> None:
        fake.spi = spi

        data = await _view(fake)

        assert data["cid"] == 1
        (_, query, cookie) = fake.api_requests()[0]
        assert cookie is None
        assert "w_rid=" in query, "cookie 没取到不影响签名"

    async def test_a_cookie_connection_error_is_survived_and_retried_later(self, fake: FakeBili) -> None:
        def broken() -> httpx.Response:
            raise httpx.ConnectError("refused")

        fake.spi = broken
        await _view(fake)
        await _view(fake)
        assert len(fake.paths("/x/frontend/finger/spi")) == 1, "失败后一段时间内不反复去取"

        fake.spi = lambda: _json({"code": 0, "data": {"b_3": BUVID3}})
        fake.clock["now"] = NOON_BEIJING + bilibili._SESSION_RETRY_AFTER_SECONDS + 1
        await _view(fake)
        assert len(fake.paths("/x/frontend/finger/spi")) == 2
        assert fake.api_requests()[-1][2] == f"buvid3={BUVID3}; b_nut={int(fake.clock['now'])}"

    async def test_without_keys_the_request_still_goes_out_unsigned(self, fake: FakeBili) -> None:
        fake.nav = lambda: httpx.Response(412, content=b"<html>blocked</html>")

        data = await _view(fake)

        assert data["cid"] == 1
        (_, query, _) = fake.api_requests()[0]
        assert query == "bvid=BV1xx411c7mD"

    async def test_a_risk_control_retry_recovers_the_keys(self, fake: FakeBili) -> None:
        good_nav = fake.nav
        navs = [lambda: _json({"code": -101, "data": {"isLogin": False}}), good_nav]
        fake.nav = lambda: navs.pop(0)()
        fake.api_replies = [_json({"code": -352, "message": "风控校验失败"})]

        data = await _view(fake)

        assert data["cid"] == 1
        first, second = fake.api_requests()
        assert "w_rid=" not in first[1]
        assert "w_rid=" in second[1]

    async def test_concurrent_risk_control_refreshes_only_once(self, fake: FakeBili) -> None:
        """两个请求同时被风控：nav / spi 只强制刷新一次，后到的直接用刷新好的"""
        both_blocked = asyncio.Event()
        blocked: List[int] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/x/web-interface/wbi/view" and len(blocked) < 2:
                blocked.append(1)
                if len(blocked) == 2:
                    both_blocked.set()
                await both_blocked.wait()
                fake.requests.append(
                    (request.url.path, request.url.query.decode("ascii"), request.headers.get("cookie"))
                )
                return httpx.Response(412, content=b"<html>blocked</html>")
            return fake.handler(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), headers=bilibili.REQUEST_HEADERS
        ) as client:
            results = await asyncio.gather(
                bilibili._get_data(client, "/x/web-interface/wbi/view", {"bvid": "BV1xx411c7mD"}),
                bilibili._get_data(client, "/x/web-interface/wbi/view", {"bvid": "BV1xx411c7mD"}),
            )

        assert [data["cid"] for data in results] == [1, 1]
        assert len(fake.api_requests()) == 4
        assert len(fake.paths("/x/frontend/finger/spi")) == 2, "首次取一次、强制刷新一次"
        assert len(fake.paths("/x/web-interface/nav")) == 2

    async def test_a_failed_forced_refresh_keeps_the_old_key_and_cookie(self, fake: FakeBili) -> None:
        await _view(fake)
        old_cookie = fake.api_requests()[0][2]
        assert old_cookie is not None and "buvid3=" in old_cookie
        fake.spi = lambda: httpx.Response(500, content=b"oops")
        fake.nav = lambda: httpx.Response(412, content=b"<html>blocked</html>")
        fake.api_replies = [_json({"code": -352, "message": "风控校验失败"})]

        data = await _view(fake)

        assert data["cid"] == 1
        (_, retry_query, retry_cookie) = fake.api_requests()[-1]
        assert retry_cookie == old_cookie, "刷新没取到 cookie：保留原来的"
        assert "w_rid=" in retry_query, "刷新没取到 key：保留原来的，照样签名"
        assert len(fake.paths("/x/frontend/finger/spi")) == 2 and len(fake.paths("/x/web-interface/nav")) == 2

    async def test_repeated_risk_control_enters_the_negative_cache(self, fake: FakeBili) -> None:
        fake.api_replies = [httpx.Response(412, content=b"<html>blocked</html>") for _ in range(5)]

        with pytest.raises(BiliPublicError):
            await _view(fake)
        assert len(fake.api_requests()) == 2
        with pytest.raises(BiliPublicError) as raised:
            await _view(fake)
        assert str(raised.value) == bilibili.UNAVAILABLE_MESSAGE
        assert len(fake.api_requests()) == 3, "第三次风控就进负缓存：不再刷新、不重试"
        refreshes = len(fake.paths("/x/frontend/finger/spi")) + len(fake.paths("/x/web-interface/nav"))

        fake.clock["now"] += bilibili._RISK_BACKOFF_SECONDS - 1
        with pytest.raises(BiliPublicError) as raised:
            await _view(fake)
        assert str(raised.value) == bilibili.UNAVAILABLE_MESSAGE
        assert len(fake.api_requests()) == 3, "负缓存期间一个请求都不发"
        assert len(fake.paths("/x/frontend/finger/spi")) + len(fake.paths("/x/web-interface/nav")) == refreshes

        fake.api_replies = []
        fake.clock["now"] += 2
        assert (await _view(fake))["cid"] == 1, "过了负缓存照常请求"

    async def test_a_success_in_between_resets_the_streak(self, fake: FakeBili) -> None:
        def blocked() -> httpx.Response:
            return httpx.Response(412, content=b"<html>blocked</html>")

        fake.api_replies = [blocked(), blocked()]
        with pytest.raises(BiliPublicError):
            await _view(fake)
        assert (await _view(fake))["cid"] == 1
        fake.api_replies = [blocked()]
        assert (await _view(fake))["cid"] == 1, "中间成功过一次，重新计数：这次风控照常刷新重试"

    async def test_the_guard_still_refuses(self, fake: FakeBili, monkeypatch: pytest.MonkeyPatch) -> None:
        async def refuse(url: str) -> None:
            raise bilibili.UnsafeDownloadUrlError("blocked")

        monkeypatch.setattr(bilibili, "assert_download_url_safe", refuse)

        with pytest.raises(BiliPublicError) as raised:
            await _view(fake)

        assert fake.requests == [], "预检拒了就一个请求都不发"
        assert str(raised.value) != bilibili.UNAVAILABLE_MESSAGE
