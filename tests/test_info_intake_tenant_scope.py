"""信息摄入的配置在多租户下的边界：租户写实例覆盖与运行时读法

插件实例覆盖的写入闸门只认 `ExtraField.platform_only` / `tenant_may_only_lower`（不看 `overridable`）：

- 平台方地址、代理开关、搜索冷却：租户改不了（403），运行时也只读全局层——
  磁盘上已经存在的旧实例覆盖到不了出站请求（不然租户能把 FxTwitter 地址指向内网）。
- 搜索配置（后端、SearXNG 地址、Tavily Key）：租户可以写在自己实例上，运行时按整套判；
  实例填的 SearXNG 地址走租户出站，指向内网的发不出去。
- 次数、条数与资源上限：租户只能调低；每小时次数的 0 表示关闭，平台方填 0 以后租户开不回来。
  运行时取全局值与实例值里小的那个。
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import httpx
import pytest
from tortoise import Tortoise

from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_user import DBUser
from nekro_agent.routers.plugins import SavePluginConfigRequest, save_plugin_instance_config_handler
from nekro_agent.schemas.agent_ctx import AgentCtx
from nekro_agent.schemas.errors import PermissionDeniedError
from nekro_agent.schemas.tenant import TenantRole
from nekro_agent.services.plugin import scope as scope_mod
from nekro_agent.services.plugin.base import NekroPlugin
from nekro_agent.services.plugin.collector import plugin_collector
from nekro_agent.services.user.role import Role
from plugins.builtin.info_intake import methods, net
from plugins.builtin.info_intake.plugin import GlobalConfigView, InfoIntakeConfig

TENANT_ID = 41
INSTANCE = "ii_a"
CHAT = "onebot_v11-ii_a-group_1"
GLOBAL_SEARXNG = "http://searx.example.test:8080"
GLOBAL_FX = "https://api.fxtwitter.com"
TENANT_SEARXNG = "http://8.8.8.8:8080"
TENANT_KEY = "tvly-tenant-placeholder"


class InfoIntakeProbeConfig(InfoIntakeConfig):
    """复用真实字段定义（含标记），只换插件键"""


def _tenant_admin() -> DBUser:
    return DBUser(
        username="ii-tenant-admin",
        password="",
        adapter_key="webui",
        platform_userid="0",
        perm_level=Role.Admin,
        login_time=datetime.datetime.now(datetime.timezone.utc),
        tenant_id=TENANT_ID,
        tenant_role=TenantRole.TENANT_ADMIN.value,
    )


@pytest.fixture
async def db() -> Any:
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        await DBAdapterInstance.create(
            adapter_key="onebot_v11",
            instance_key=INSTANCE,
            display_name=INSTANCE,
            status="online",
            provider="remote_onebot",
            tenant_id=TENANT_ID,
            metadata_json="",
        )
        yield
    finally:
        await Tortoise.close_connections()


@pytest.fixture
def probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[NekroPlugin]:
    data_dir = tmp_path / "plugin_data"
    monkeypatch.setattr(scope_mod, "PLUGIN_DATA_DIR", data_dir)
    monkeypatch.setattr(scope_mod, "SCOPE_OVERRIDE_DIR", data_dir / "_overrides")
    scope_mod._scope_override_cache.clear()  # noqa: SLF001
    scope_mod._scoped_config_cache.clear()  # noqa: SLF001
    plugin = NekroPlugin(
        name="信息摄入探针",
        module_name="info_intake_probe",
        description="用例",
        version="0.1.0",
        author="Probe",
        url="",
    )
    plugin._plugin_path = data_dir / plugin.key  # noqa: SLF001
    plugin._plugin_config_path = plugin._plugin_path / "config.yaml"  # noqa: SLF001
    plugin.mount_config()(InfoIntakeProbeConfig)
    plugin_collector.loaded_plugins[plugin.key] = plugin
    shared = plugin.get_global_config(InfoIntakeProbeConfig)
    shared.SEARCH_BACKEND = "searxng"
    shared.SEARXNG_URL = GLOBAL_SEARXNG
    shared.SEARCH_THROTTLE_SECONDS = 0
    shared.USE_PROXY = False
    try:
        yield plugin
    finally:
        plugin_collector.loaded_plugins.pop(plugin.key, None)
        scope_mod._scope_override_cache.clear()  # noqa: SLF001
        scope_mod._scoped_config_cache.clear()  # noqa: SLF001


async def _tenant_writes(plugin: NekroPlugin, configs: Dict[str, str]) -> Any:
    user = _tenant_admin()
    await user.save()
    return await save_plugin_instance_config_handler(
        plugin.key,
        INSTANCE,
        SavePluginConfigRequest(configs=configs),
        _current_user=user,
    )


class TestTenantWrites:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("SEARXNG_USE_PROXY", "true"),
            ("BING_BASE_URL", "https://cn.bing.com"),
            ("FXTWITTER_API_BASE", "http://metadata.example.test/latest?x="),
            ("USE_PROXY", "true"),
            ("SEARCH_THROTTLE_SECONDS", "100"),
        ],
    )
    async def test_platform_side_fields_are_refused(self, db: Any, probe: NekroPlugin, field: str, value: str) -> None:
        with pytest.raises(PermissionDeniedError):
            await _tenant_writes(probe, {field: value})
        assert scope_mod.load_instance_config_overrides(probe.key, INSTANCE) == {}

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("SEARCH_CALLS_PER_HOUR", "1000000"),
            ("READ_PAGE_CALLS_PER_HOUR", "1000000"),
            ("HOT_LIST_CALLS_PER_HOUR", "1000"),
            ("X_CALLS_PER_HOUR", "1000"),
            ("PAGE_MAX_BYTES", str(16 * 1024 * 1024)),
            ("PAGE_MAX_CHARS", "50000"),
            ("REQUEST_TIMEOUT", "60"),
            ("SEARCH_MAX_RESULTS", "10"),
            ("HOT_LIST_LIMIT", "50"),
        ],
    )
    async def test_limits_cannot_be_raised(self, db: Any, probe: NekroPlugin, field: str, value: str) -> None:
        with pytest.raises(PermissionDeniedError) as denied:
            await _tenant_writes(probe, {field: value})
        assert "只能调低" in str(denied.value.detail)

    async def test_the_search_setup_is_the_tenants_to_fill(self, db: Any, probe: NekroPlugin) -> None:
        response = await _tenant_writes(
            probe,
            {"SEARCH_BACKEND": "tavily", "TAVILY_API_KEY": TENANT_KEY, "SEARXNG_URL": TENANT_SEARXNG},
        )
        assert response.ok is True
        overrides = scope_mod.load_instance_config_overrides(probe.key, INSTANCE)
        assert overrides == {"SEARCH_BACKEND": "tavily", "TAVILY_API_KEY": TENANT_KEY, "SEARXNG_URL": TENANT_SEARXNG}

    async def test_limits_can_be_lowered(self, db: Any, probe: NekroPlugin) -> None:
        response = await _tenant_writes(probe, {"SEARCH_CALLS_PER_HOUR": "5", "REQUEST_TIMEOUT": "5"})
        assert response.ok is True
        overrides = scope_mod.load_instance_config_overrides(probe.key, INSTANCE)
        assert overrides == {"SEARCH_CALLS_PER_HOUR": 5, "REQUEST_TIMEOUT": 5}

    async def test_a_method_the_platform_turned_off_stays_off(self, db: Any, probe: NekroPlugin) -> None:
        """每小时次数的 0 是关闭，不是不限：平台方填 0 以后租户写任何正数都算调高"""
        probe.get_global_config(InfoIntakeProbeConfig).SEARCH_CALLS_PER_HOUR = 0
        scope_mod.invalidate_scoped_config(probe.key)
        with pytest.raises(PermissionDeniedError) as denied:
            await _tenant_writes(probe, {"SEARCH_CALLS_PER_HOUR": "30"})
        assert "只能调低" in str(denied.value.detail)


class _Recorder:
    def __init__(self) -> None:
        self.requests: List[httpx.Request] = []

    @property
    def urls(self) -> List[str]:
        return [str(request.url) for request in self.requests]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.dumps({"results": [{"title": "t", "url": "https://news.example.com/1", "content": "c"}]})
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=httpx.ByteStream(body.encode()))


class _Wire:
    """平台方口径（`build_api_client`）与租户口径（`build_page_client`）各一个记录器"""

    def __init__(self) -> None:
        self.api = _Recorder()
        self.tenant = _Recorder()


@pytest.fixture
def wire(probe: NekroPlugin, monkeypatch: pytest.MonkeyPatch) -> _Wire:
    """按真实的实例解析读配置；网络换成两个记录器（租户口径的逐跳预检照常跑，地址全用 IP 字面量，不查 DNS）"""
    recorded = _Wire()

    def api_factory(*, proxy: Optional[str], timeout: float, trust_env: bool = True) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(recorded.api.handle), timeout=timeout)

    def page_factory(*, proxy: Optional[str], timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(recorded.tenant.handle), timeout=timeout)

    monkeypatch.setattr(net, "build_api_client", api_factory)
    monkeypatch.setattr(net, "build_page_client", page_factory)
    monkeypatch.setattr(methods, "config", probe.get_config(InfoIntakeProbeConfig))
    monkeypatch.setattr(methods, "platform_config", GlobalConfigView(probe))
    monkeypatch.setattr(methods, "_recent_searches", {})
    monkeypatch.setattr(methods, "_call_log", {})
    monkeypatch.setattr(methods, "_hot_cache", {})
    shared = probe.get_global_config(InfoIntakeProbeConfig)
    shared.BING_BASE_URL = "http://1.1.1.1"
    shared.TAVILY_API_KEY = PLATFORM_KEY
    scope_mod.invalidate_scoped_config(probe.key)
    return recorded


@pytest.fixture
def stale_overrides(probe: NekroPlugin, wire: _Wire) -> _Recorder:
    """修好之前就落了盘的实例覆盖（写入闸门拦不到已经存在的数据）：平台方专用的项运行时要当它们不存在"""
    scope_mod.save_instance_config_overrides(
        probe.key,
        INSTANCE,
        {
            # 与全局值相同：不算实例自己填了搜索配置
            "SEARCH_BACKEND": "searxng",
            "FXTWITTER_API_BASE": "http://169.254.169.254/latest?x=",
            "USE_PROXY": True,
            "SEARCH_CALLS_PER_HOUR": 1_000_000,
            "REQUEST_TIMEOUT": 60,
            "HOT_SOURCES": ["weibo", "toutiao", "bilibili", "baidu"],
        },
    )
    return wire.api


PLATFORM_KEY = "tvly-platform-placeholder"


def _own_search(probe: NekroPlugin, overrides: Dict[str, Any]) -> None:
    scope_mod.save_instance_config_overrides(probe.key, INSTANCE, overrides)


async def _search(word: str = "anything") -> Any:
    with scope_mod.instance_scope(INSTANCE):
        return await methods.web_search(AgentCtx(from_chat_key=CHAT), word)


class TestStaleInstanceOverrides:
    async def test_platform_addresses_come_from_the_global_layer(
        self, probe: NekroPlugin, stale_overrides: _Recorder, wire: _Wire
    ) -> None:
        with scope_mod.instance_scope(INSTANCE):
            # 覆盖确实在：按实例解析的配置读得到
            assert methods.config.FXTWITTER_API_BASE.startswith("http://169.254.169.254")
            await methods.web_search(AgentCtx(from_chat_key=CHAT), "anything")
            try:
                await methods.get_x_user(AgentCtx(from_chat_key=CHAT), "someone")
            except RuntimeError:
                pass  # 只关心请求发到了哪
        # 实例没填搜索配置：整套用平台方的 SearXNG，按平台方口径
        assert stale_overrides.urls[0].startswith(GLOBAL_SEARXNG + "/search")
        assert stale_overrides.urls[1].startswith(GLOBAL_FX + "/2/profile/someone")
        assert not any("169.254.169.254" in url for url in stale_overrides.urls)
        assert wire.tenant.requests == []
        # 代理开关也只认全局层
        with scope_mod.instance_scope(INSTANCE):
            assert methods._external_proxy() is None  # noqa: SLF001


class TestOwnSearchSetupAtRuntime:
    async def test_the_tenants_searxng_goes_through_tenant_egress(self, probe: NekroPlugin, wire: _Wire) -> None:
        _own_search(probe, {"SEARXNG_URL": TENANT_SEARXNG})
        await _search()
        assert [url.split("?")[0] for url in wire.tenant.urls] == [TENANT_SEARXNG + "/search"]
        assert wire.api.requests == []

    @pytest.mark.parametrize("url", ["http://10.0.0.5:8021", "http://169.254.169.254/latest", "http://127.0.0.1:8021"])
    async def test_the_tenants_searxng_pointing_inside_never_leaves(
        self, probe: NekroPlugin, wire: _Wire, url: str
    ) -> None:
        _own_search(probe, {"SEARCH_BACKEND": "searxng", "SEARXNG_URL": url})
        with pytest.raises(RuntimeError, match="SearXNG 地址不可用"):
            await _search()
        # 不回落到平台方的 SearXNG，也不发出任何请求
        assert wire.api.requests == [] and wire.tenant.requests == []

    async def test_the_tenants_key_is_used_with_the_tenants_backend(self, probe: NekroPlugin, wire: _Wire) -> None:
        _own_search(probe, {"SEARCH_BACKEND": "tavily", "TAVILY_API_KEY": TENANT_KEY})
        await _search()
        assert [request.headers["authorization"] for request in wire.api.requests] == [f"Bearer {TENANT_KEY}"]

    async def test_a_tenant_backend_without_a_key_does_not_borrow_the_platforms(
        self, probe: NekroPlugin, wire: _Wire
    ) -> None:
        _own_search(probe, {"SEARCH_BACKEND": "tavily"})
        with pytest.raises(RuntimeError):
            await _search()  # 改用必应；记录器回的不是结果页，失败无所谓，只看请求发到了哪
        assert wire.api.requests == []
        assert [url.split("?")[0] for url in wire.tenant.urls] == ["http://1.1.1.1/search"]

    async def test_without_own_values_the_platform_key_is_used(self, probe: NekroPlugin, wire: _Wire) -> None:
        probe.get_global_config(InfoIntakeProbeConfig).SEARCH_BACKEND = "tavily"
        scope_mod.invalidate_scoped_config(probe.key)
        _own_search(probe, {"SEARCH_CALLS_PER_HOUR": 5})
        await _search()
        assert [request.headers["authorization"] for request in wire.api.requests] == [f"Bearer {PLATFORM_KEY}"]

    async def test_limits_take_the_lower_of_global_and_instance(
        self, probe: NekroPlugin, stale_overrides: _Recorder
    ) -> None:
        shared = probe.get_global_config(InfoIntakeProbeConfig)
        shared.SEARCH_CALLS_PER_HOUR = 1
        shared.HOT_SOURCES = ["weibo"]
        scope_mod.invalidate_scoped_config(probe.key)
        with scope_mod.instance_scope(INSTANCE):
            assert methods._timeout() == float(shared.REQUEST_TIMEOUT)  # noqa: SLF001
            await methods.web_search(AgentCtx(from_chat_key=CHAT), "一")
            with pytest.raises(RuntimeError, match="已经用了 1 次"):
                await methods.web_search(AgentCtx(from_chat_key=CHAT), "二")
            with pytest.raises(ValueError, match="没启用的热榜源"):
                await methods.get_hot_list(AgentCtx(from_chat_key=CHAT), "baidu")

        shared.SEARCH_CALLS_PER_HOUR = 0
        scope_mod.invalidate_scoped_config(probe.key)
        with scope_mod.instance_scope(INSTANCE), pytest.raises(RuntimeError, match="管理员关闭了联网搜索"):
            await methods.web_search(AgentCtx(from_chat_key=CHAT), "三")
