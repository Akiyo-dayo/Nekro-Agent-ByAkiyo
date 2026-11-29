"""B 站公开接口共享模块：搜视频、搜 UP 主、UP 主投稿列表、可播放 MP4

守的是这几条：

1. 四个对外函数都发带 WBI 签名与匿名设备 cookie 的请求，参数照网页端（投稿列表补了指纹占位值与 web_location）；
2. 投稿列表被风控拦下时给「被风控拦了」的结果，**不说成要登录**，也不抛异常；
3. 投稿列表的风控进负缓存时不连累取视频（分组负缓存）；
4. 取 MP4 时清晰度从 720P 往下试，不超过 720P；
5. 解析宽松：搜索高亮标签去掉、`"4:13"` 换成秒、`"--"` 播放量当没有。

上游是 `httpx.MockTransport` 扮演的假 B 站，不联网。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import httpx
import pytest

from nekro_agent.services import bilibili_public as bili

BVID = "BV1xx411c7mD"
OTHER_BVID = "BV1yy411c7mD"
IMG_KEY = "7cd084941338484aae1ad9425b84077c"
SUB_KEY = "4932caff0ff746eab6f01bf08b70ac45"
MIXIN_KEY = "ea1db124af3c7062474693fa704f4ff8"
BUVID3 = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE12345infoc"
NOW = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc).timestamp()
# 一天前发布
PUBDATE = int(NOW) - 86400


def _json(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(payload).encode(), headers={"content-type": "application/json"})


def _query(request: httpx.Request) -> Dict[str, str]:
    raw = request.url.query.decode("ascii")
    return {
        key: httpx.QueryParams(f"{key}={value}")[key] for key, value in (p.split("=", 1) for p in raw.split("&") if p)
    }


Handler = Callable[[httpx.Request], httpx.Response]


class FakeBili:
    """按路径分发；记录每次请求（路径、解码后的查询参数、Cookie）"""

    def __init__(self) -> None:
        self.requests: List[Tuple[str, Dict[str, str], Optional[str]]] = []
        self.routes: Dict[str, Handler] = {}
        self.checked: List[str] = []

    def paths(self, path: str) -> List[Dict[str, str]]:
        return [query for item_path, query, _ in self.requests if item_path == path]

    def handler(self, request: httpx.Request) -> httpx.Response:
        query = _query(request)
        self.requests.append((request.url.path, query, request.headers.get("cookie")))
        if request.url.path == "/x/frontend/finger/spi":
            return _json({"code": 0, "data": {"b_3": BUVID3, "b_4": ""}})
        if request.url.path == "/x/web-interface/nav":
            wbi = {
                "img_url": f"https://i0.hdslb.com/bfs/wbi/{IMG_KEY}.png",
                "sub_url": f"https://i0.hdslb.com/bfs/wbi/{SUB_KEY}.png",
            }
            return _json({"code": -101, "data": {"isLogin": False, "wbi_img": wbi}})
        route = self.routes.get(request.url.path)
        return route(request) if route else httpx.Response(404)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeBili]:
    server = FakeBili()

    async def record_guard(url: str) -> None:
        server.checked.append(url)

    def client(headers: Any = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(server.handler), headers=bili.REQUEST_HEADERS)

    monkeypatch.setattr(bili, "assert_download_url_safe", record_guard)
    monkeypatch.setattr(bili, "guarded_client", client)
    monkeypatch.setattr(bili, "_now", lambda: NOW)
    bili.reset_session_cache()
    yield server
    bili.reset_session_cache()


def _signed(query: Dict[str, str]) -> bool:
    """按收到的参数复算 w_rid（参数按 key 排序、值里去掉 !'()*）"""
    rest = {key: value for key, value in query.items() if key != "w_rid"}
    expected = bili.sign_wbi({k: v for k, v in rest.items() if k != "wts"}, MIXIN_KEY, int(rest["wts"]))
    return dict(expected)["w_rid"] == query.get("w_rid")


SEARCH_VIDEO_RESULT = {
    "code": 0,
    "data": {
        "result": [
            {
                "bvid": BVID,
                "title": '<em class="keyword">原神</em> 前瞻 &amp; 直播',
                "author": "某UP",
                "mid": 12345,
                "pubdate": PUBDATE,
                "duration": "4:13",
                "play": 98765,
                "pic": "//i0.hdslb.com/bfs/archive/x.jpg",
                "description": "简介",
            },
            {"bvid": "not-a-bv", "title": "坏条目"},
            {
                "bvid": OTHER_BVID,
                "title": "第二条",
                "author": "别人",
                "mid": "678",
                "pubdate": 0,
                "duration": "1:02:03",
                "play": "--",
            },
        ]
    },
}


class TestSearch:
    async def test_search_videos_is_signed_and_parsed(self, fake: FakeBili) -> None:
        fake.routes["/x/web-interface/wbi/search/type"] = lambda _r: _json(SEARCH_VIDEO_RESULT)

        found = await bili.search_videos("原神 前瞻", limit=5)

        (query,) = fake.paths("/x/web-interface/wbi/search/type")
        assert query["search_type"] == "video" and query["keyword"] == "原神 前瞻"
        assert _signed(query), "搜索请求带 WBI 签名"
        assert fake.requests[-1][2] and BUVID3 in fake.requests[-1][2], "带匿名设备 cookie"
        assert [video.bvid for video in found] == [BVID, OTHER_BVID]
        first, second = found
        assert first.title == "原神 前瞻 & 直播", "高亮标签去掉、实体反转义"
        assert (first.duration, first.play, first.mid) == (253, 98765, 12345)
        assert first.url == f"https://www.bilibili.com/video/{BVID}"
        assert first.cover == "https://i0.hdslb.com/bfs/archive/x.jpg"
        assert (second.duration, second.play, second.mid) == (3723, None, 678)

    async def test_search_videos_honours_the_limit(self, fake: FakeBili) -> None:
        fake.routes["/x/web-interface/wbi/search/type"] = lambda _r: _json(SEARCH_VIDEO_RESULT)
        assert len(await bili.search_videos("x", limit=1)) == 1

    async def test_search_users(self, fake: FakeBili) -> None:
        fake.routes["/x/web-interface/wbi/search/type"] = lambda _r: _json(
            {
                "code": 0,
                "data": {
                    "result": [
                        {"mid": 12345, "uname": "<em>某</em>UP", "fans": 1000, "videos": 321, "usign": "签名"},
                        {"mid": 0, "uname": "坏的"},
                    ]
                },
            }
        )

        users = await bili.search_users("某UP")

        (query,) = fake.paths("/x/web-interface/wbi/search/type")
        assert query["search_type"] == "bili_user" and _signed(query)
        assert len(users) == 1
        assert (users[0].mid, users[0].name, users[0].fans, users[0].videos) == (12345, "某UP", 1000, 321)
        assert users[0].space_url == "https://space.bilibili.com/12345"

    async def test_search_risk_control_is_its_own_error_type(self, fake: FakeBili) -> None:
        fake.routes["/x/web-interface/wbi/search/type"] = lambda _r: _json({"code": -412, "message": "请求被拦截"})
        with pytest.raises(bili.BiliRiskControlError):
            await bili.search_videos("x")

    @pytest.mark.parametrize("search", ["videos", "users"])
    async def test_a_verification_voucher_is_risk_control_not_an_empty_result(
        self, fake: FakeBili, search: str
    ) -> None:
        """实测：服务器 IP 调搜索时 B 站回 code 0、data 里只有 v_voucher（请先过验证），热门词也一样。
        当成空结果的话，模型会告诉用户「没搜到这个 UP 主」"""
        fake.routes["/x/web-interface/wbi/search/type"] = lambda _r: _json(
            {"code": 0, "message": "0", "data": {"v_voucher": "voucher_0123abcd"}}
        )
        with pytest.raises(bili.BiliRiskControlError):
            if search == "videos":
                await bili.search_videos("某UP")
            else:
                await bili.search_users("某UP")
        # 跟其它风控一样刷新签名与 cookie 后重试过一次
        assert len(fake.paths("/x/web-interface/wbi/search/type")) == 2

    async def test_a_voucher_alongside_real_results_is_not_risk_control(self, fake: FakeBili) -> None:
        payload = {"code": 0, "data": {**SEARCH_VIDEO_RESULT["data"], "v_voucher": "voucher_x"}}
        fake.routes["/x/web-interface/wbi/search/type"] = lambda _r: _json(payload)
        assert [video.bvid for video in await bili.search_videos("x")] == [BVID, OTHER_BVID]


ARC_RESULT = {
    "code": 0,
    "data": {
        "list": {
            "vlist": [
                {
                    "bvid": BVID,
                    "title": "最新一期",
                    "author": "某UP",
                    "mid": 12345,
                    "created": PUBDATE,
                    "length": "10:00",
                    "play": 42,
                    "pic": "https://i0.hdslb.com/a.jpg",
                }
            ]
        },
        "page": {"count": 321, "pn": 1, "ps": 1},
    },
}


class TestUserVideos:
    async def test_arc_search_sends_the_web_parameters(self, fake: FakeBili) -> None:
        fake.routes["/x/space/wbi/arc/search"] = lambda _r: _json(ARC_RESULT)

        listing = await bili.list_user_videos(12345, limit=1)

        (query,) = fake.paths("/x/space/wbi/arc/search")
        assert _signed(query)
        assert (query["mid"], query["ps"], query["pn"], query["order"]) == ("12345", "1", "1", "pubdate")
        assert query["web_location"] == "1550101"
        assert query["dm_img_list"] == "[]"
        assert query["dm_img_str"] and query["dm_cover_img_str"], "补上网页端的指纹占位值"
        assert listing.total == 321 and not listing.risk_blocked
        assert [(v.bvid, v.title, v.duration, v.pubdate) for v in listing.videos] == [(BVID, "最新一期", 600, PUBDATE)]

    @pytest.mark.parametrize(
        "reply",
        [
            lambda _r: _json({"code": -352, "message": "风控校验失败"}),
            lambda _r: httpx.Response(412, content=b"<html>blocked</html>"),
            lambda _r: _json({"code": -799, "message": "请求过于频繁，请稍后再试"}),
        ],
    )
    async def test_risk_control_is_a_result_not_a_login_wall(self, fake: FakeBili, reply: Handler) -> None:
        fake.routes["/x/space/wbi/arc/search"] = reply

        listing = await bili.list_user_videos(12345, limit=5)

        assert listing.risk_blocked and listing.videos == [] and listing.total is None
        assert "风控" in listing.message
        assert "需要登录" not in listing.message and "要登录" not in listing.message
        assert "不是登录问题" in listing.message

    async def test_other_errors_raise_without_mentioning_login(self, fake: FakeBili) -> None:
        fake.routes["/x/space/wbi/arc/search"] = lambda _r: _json({"code": -404, "message": "啥都木有"})
        with pytest.raises(bili.BiliPublicError) as raised:
            await bili.list_user_videos(99, limit=5)
        assert "登录" not in str(raised.value)
        assert raised.value.code == -404

    async def test_a_bad_mid_is_refused_without_a_request(self, fake: FakeBili) -> None:
        with pytest.raises(bili.BiliPublicError):
            await bili.list_user_videos(0)
        assert fake.requests == []

    async def test_space_backoff_does_not_block_video_requests(self, fake: FakeBili) -> None:
        fake.routes["/x/space/wbi/arc/search"] = lambda _r: _json({"code": -352})
        fake.routes["/x/web-interface/wbi/view"] = lambda _r: _json(
            {"code": 0, "data": {"bvid": BVID, "cid": 1, "duration": 60, "title": "t"}}
        )
        fake.routes["/x/player/wbi/playurl"] = lambda _r: _json(
            {"code": 0, "data": {"quality": 64, "durl": [{"url": "https://upos.example.com/v.mp4", "size": 10}]}}
        )
        for _ in range(3):
            await bili.list_user_videos(12345)
        calls = len(fake.paths("/x/space/wbi/arc/search"))
        assert (await bili.list_user_videos(12345)).risk_blocked
        assert len(fake.paths("/x/space/wbi/arc/search")) == calls, "投稿列表那一组进了负缓存，不再请求"

        stream = await bili.resolve_playable_mp4(BVID)
        assert stream.url == "https://upos.example.com/v.mp4", "取视频是另一组，照常请求"


class TestPlayableMp4:
    def _view(self, duration: int = 120) -> Handler:
        return lambda _r: _json(
            {
                "code": 0,
                "data": {
                    "bvid": BVID,
                    "aid": 170001,
                    "cid": 5550001,
                    "title": "<em>标题</em>",
                    "duration": duration,
                    "pages": [{"cid": 5550001, "page": 1, "duration": duration}],
                },
            }
        )

    async def test_falls_back_from_720p_when_it_is_not_given(self, fake: FakeBili) -> None:
        fake.routes["/x/web-interface/wbi/view"] = self._view()

        def playurl(request: httpx.Request) -> httpx.Response:
            qn = _query(request)["qn"]
            if qn == "64":
                return _json({"code": 0, "data": {"quality": 64, "durl": []}})
            return _json(
                {
                    "code": 0,
                    "data": {"quality": 32, "durl": [{"url": "https://upos.example.com/480.mp4", "size": 2048}]},
                }
            )

        fake.routes["/x/player/wbi/playurl"] = playurl

        stream = await bili.resolve_playable_mp4(f"https://www.bilibili.com/video/{BVID}?p=1")

        sent = fake.paths("/x/player/wbi/playurl")
        assert [query["qn"] for query in sent] == ["64", "32"]
        assert all(query["platform"] == "html5" and query["fnval"] == "1" and _signed(query) for query in sent)
        assert (stream.url, stream.size, stream.quality, stream.quality_label) == (
            "https://upos.example.com/480.mp4",
            2048,
            32,
            "480P",
        )
        assert (stream.bvid, stream.title, stream.duration) == (BVID, "标题", 120)
        assert stream.headers.get("Referer") == "https://www.bilibili.com/", "下载视频流要带 Referer"
        assert stream.page_url == f"https://www.bilibili.com/video/{BVID}"

    async def test_never_takes_more_than_720p(self, fake: FakeBili) -> None:
        fake.routes["/x/web-interface/wbi/view"] = self._view()

        def playurl(request: httpx.Request) -> httpx.Response:
            if _query(request)["qn"] == "64":
                return _json(
                    {"code": 0, "data": {"quality": 80, "durl": [{"url": "https://upos.example.com/1080.mp4"}]}}
                )
            return _json({"code": 0, "data": {"quality": 32, "durl": [{"url": "https://upos.example.com/480.mp4"}]}})

        fake.routes["/x/player/wbi/playurl"] = playurl
        assert (await bili.resolve_playable_mp4(BVID)).quality == 32

    async def test_no_stream_at_all_is_an_error(self, fake: FakeBili) -> None:
        fake.routes["/x/web-interface/wbi/view"] = self._view()
        fake.routes["/x/player/wbi/playurl"] = lambda _r: _json({"code": 0, "data": {"durl": []}})
        with pytest.raises(bili.BiliPublicError):
            await bili.resolve_playable_mp4(BVID)

    async def test_not_a_bilibili_link(self, fake: FakeBili) -> None:
        with pytest.raises(bili.BiliPublicError):
            await bili.resolve_playable_mp4("https://example.com/video/1")
        assert fake.requests == []


@pytest.mark.parametrize(
    ("text", "mid"),
    [
        ("12345", 12345),
        ("https://space.bilibili.com/12345", 12345),
        ("https://space.bilibili.com/12345/video?tid=0", 12345),
        ("https://space.bilibili.com.evil.example/12345", None),
        ("某UP", None),
        ("", None),
    ],
)
def test_parse_space_mid(text: str, mid: Optional[int]) -> None:
    assert bili.parse_space_mid(text) == mid


@pytest.mark.parametrize(
    ("raw", "seconds"), [("4:13", 253), ("1:02:03", 3723), (95, 95), ("--", 0), (None, 0), ("1:xx", 0)]
)
def test_parse_duration(raw: Any, seconds: int) -> None:
    assert bili.parse_duration(raw) == seconds
