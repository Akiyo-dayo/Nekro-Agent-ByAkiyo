"""运行自省的「带上游报错摘要」开关由平台方决定，租户只能关

`run_journal._attempt_lines` 的约定：平台方模型组的组名与上游报错摘要一律受这个开关约束，
只有租户自己的组才不看开关。所以开关必须是平台方说了算——租户的会话可能跑在平台方的组上，
组名与中转站写的报错是平台方的信息。本模块钉住两层：

1. 写入闸门：租户在自己的实例上把它从关改成开被拒（403），平台方全局打开后租户可以关掉；
2. 读取：工具以全局值为上限。闸门加上之前已经落盘的租户覆盖，读的时候也不生效。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from test_plugin_config_tenant_limits import (  # noqa: F401 - 夹具按名字注入
    INSTANCE,
    build_plugin,
    db,
    platform_owner,
    save,
    set_global,
    tenant_admin,
)

from nekro_agent.schemas.errors import PermissionDeniedError
from nekro_agent.services.agent import run_journal
from nekro_agent.services.plugin import scope as scope_mod
from plugins.builtin import run_self_check
from plugins.builtin.run_self_check import RunSelfCheckConfig

CHAT_KEY = f"onebot_v11-{INSTANCE}-group_1"
PLATFORM_GROUP = "platform-premium-relay"
UPSTREAM_DETAIL = "Error code: 502 - relay channel #7 upstream bad gateway"


class RunSelfCheckProbeConfig(RunSelfCheckConfig):
    """真实字段定义，只换插件键"""


def test_the_switch_is_marked_tenant_may_only_lower() -> None:
    extra = RunSelfCheckConfig.model_fields["SHOW_UPSTREAM_DETAIL"].json_schema_extra
    assert isinstance(extra, dict)
    assert extra["tenant_may_only_lower"] is True


@pytest.mark.asyncio
async def test_tenant_cannot_turn_the_switch_on(db, build_plugin) -> None:  # noqa: F811
    plugin = build_plugin(RunSelfCheckProbeConfig, "run_self_check_probe")

    with pytest.raises(PermissionDeniedError) as excinfo:
        await save(plugin.key, {"SHOW_UPSTREAM_DETAIL": "true"}, tenant_admin())

    assert "SHOW_UPSTREAM_DETAIL" in (excinfo.value.detail or "")
    assert "SHOW_UPSTREAM_DETAIL" not in scope_mod.load_instance_config_overrides(plugin.key, INSTANCE)


@pytest.mark.asyncio
async def test_tenant_can_turn_it_off_after_the_platform_turned_it_on(db, build_plugin) -> None:  # noqa: F811
    plugin = build_plugin(RunSelfCheckProbeConfig, "run_self_check_probe_lower")
    set_global(plugin, SHOW_UPSTREAM_DETAIL=True)

    response = await save(plugin.key, {"SHOW_UPSTREAM_DETAIL": "false"}, tenant_admin())

    assert response.ok is True
    assert scope_mod.load_instance_config_overrides(plugin.key, INSTANCE)["SHOW_UPSTREAM_DETAIL"] is False


@pytest.mark.asyncio
async def test_the_platform_can_still_change_it(db, build_plugin) -> None:  # noqa: F811
    plugin = build_plugin(RunSelfCheckProbeConfig, "run_self_check_probe_platform")

    response = await save(plugin.key, {"SHOW_UPSTREAM_DETAIL": "true"}, platform_owner())

    assert response.ok is True


class TestToolReadsTheGlobalCap:
    @pytest.fixture(autouse=True)
    def _clean_journal(self):
        run_journal._reset()  # noqa: SLF001
        yield
        run_journal._reset()  # noqa: SLF001

    @staticmethod
    def _record_platform_failure() -> None:
        run_journal.record(
            CHAT_KEY,
            "llm_failed",
            attempts=[
                run_journal.AttemptNote(
                    category="upstream_error",
                    status=502,
                    model_group=PLATFORM_GROUP,
                    tenant_owned=False,
                    detail=UPSTREAM_DETAIL,
                ),
            ],
        )

    @staticmethod
    def _switch(monkeypatch: pytest.MonkeyPatch, *, global_value: bool, effective_value: bool) -> None:
        monkeypatch.setattr(run_self_check, "config", SimpleNamespace(SHOW_UPSTREAM_DETAIL=effective_value))
        monkeypatch.setattr(
            run_self_check.plugin,
            "get_global_config",
            lambda *_args, **_kwargs: SimpleNamespace(SHOW_UPSTREAM_DETAIL=global_value),
        )

    async def _body(self) -> str:
        ctx: Any = SimpleNamespace(chat_key=CHAT_KEY, from_chat_key=CHAT_KEY, adapter_key="onebot_v11")
        result = await run_self_check.get_recent_run_failures(ctx)
        return result.body

    async def test_a_stale_tenant_override_does_not_reveal_platform_detail(self, monkeypatch) -> None:
        """闸门之前落盘的租户覆盖（实例值 True、全局 False）读的时候不生效"""
        self._record_platform_failure()
        self._switch(monkeypatch, global_value=False, effective_value=True)

        body = await self._body()

        assert PLATFORM_GROUP not in body
        assert "relay channel #7" not in body

    async def test_the_platform_switch_on_shows_the_detail(self, monkeypatch) -> None:
        self._record_platform_failure()
        self._switch(monkeypatch, global_value=True, effective_value=True)

        body = await self._body()

        assert PLATFORM_GROUP in body
        assert "relay channel #7" in body

    async def test_a_tenant_can_switch_it_off_for_its_own_instance(self, monkeypatch) -> None:
        self._record_platform_failure()
        self._switch(monkeypatch, global_value=True, effective_value=False)

        body = await self._body()

        assert PLATFORM_GROUP not in body
