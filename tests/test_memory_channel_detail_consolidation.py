"""频道详情里的沉淀跳过 / 失败计数（B）

这些数字一直只落在频道 data 的 `memory_state` 里：管理员只能从「怎么一直没新记忆」猜。
详情接口现在只读地把它们投影出来，字段与写入方同名；没有 `memory_state`、内容坏掉或
只有游标（还没沉淀出任何可展示的数字）时不给这个字段，界面上就不会多出一条空信息条。
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator

import pytest
from tortoise import Tortoise

from nekro_agent.core.config import config
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.routers import chat_channel
from tests.test_memory_admin_workspace_scope import _platform

CHANNEL = "test-adapter--group_consolidation"


@pytest.fixture
async def channel_env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DBChatChannel]:
    monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", True)
    monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    await DBAdapterInstance.create(
        adapter_key="",
        instance_key="",
        display_name="local",
        provider_account_id="bot",
    )
    try:
        yield await DBChatChannel.create(
            chat_key=CHANNEL,
            adapter_key="",
            instance_key="",
            channel_id="group_consolidation",
            channel_name="沉淀计数频道",
            channel_type="group",
            is_active=True,
            data="{}",
        )
    finally:
        await Tortoise.close_connections()


async def _detail(channel: DBChatChannel, state: dict[str, Any]) -> Any:
    channel.data = json.dumps({"memory_state": state}, ensure_ascii=False)
    await channel.save(update_fields=["data"])
    return await chat_channel._build_chat_channel_detail(channel)  # noqa: SLF001


class TestConsolidationInfo:
    async def test_the_counts_are_projected_with_the_writers_key_names(
        self,
        channel_env: DBChatChannel,
    ) -> None:
        state = {
            "last_consolidated_message_db_id": 42,
            "last_consolidated_at": "2026-11-23T08:00:00+00:00",
            "skipped_batches": 3,
            "skipped_messages": 17,
            "last_skip_at": "2026-11-23T07:00:00+00:00",
            "last_skip_reason": "provider_refusal",
            "consecutive_failures": 4,
            "last_failure_at": "2026-11-23T07:30:00+00:00",
            "last_failure_reason": "rate_limit",
            "consolidation_retry_after": "2026-11-23T10:00:00+00:00",
        }

        detail = await _detail(channel_env, state)

        info = detail.memory_consolidation
        assert info is not None
        assert info.last_consolidated_at == state["last_consolidated_at"]
        assert (info.skipped_batches, info.skipped_messages) == (3, 17)
        assert info.last_skip_at == state["last_skip_at"]
        assert info.last_skip_reason == "provider_refusal"
        assert info.consecutive_failures == 4
        assert info.last_failure_at == state["last_failure_at"]
        assert info.last_failure_reason == "rate_limit"
        # 写入方叫 consolidation_retry_after，接口叫 retry_after
        assert info.retry_after == "2026-11-23T10:00:00+00:00"

    async def test_no_memory_state_means_no_info(self, channel_env: DBChatChannel) -> None:
        channel_env.data = "{}"
        await channel_env.save(update_fields=["data"])
        detail = await chat_channel._build_chat_channel_detail(channel_env)  # noqa: SLF001
        assert detail.memory_consolidation is None

    async def test_a_cursor_only_state_is_still_empty(self, channel_env: DBChatChannel) -> None:
        detail = await _detail(channel_env, {"last_consolidated_message_db_id": 42})
        assert detail.memory_consolidation is None

    async def test_broken_json_does_not_break_the_detail(self, channel_env: DBChatChannel) -> None:
        channel_env.data = "{不是 json"
        await channel_env.save(update_fields=["data"])
        detail = await chat_channel._build_chat_channel_detail(channel_env)  # noqa: SLF001
        assert detail.memory_consolidation is None

    async def test_garbage_numbers_fall_back_to_zero(self, channel_env: DBChatChannel) -> None:
        detail = await _detail(
            channel_env,
            {
                "last_consolidated_at": "2026-11-23T08:00:00+00:00",
                "skipped_batches": "坏值",
                "skipped_messages": -5,
                "consecutive_failures": None,
            },
        )
        info = detail.memory_consolidation
        assert info is not None
        assert (info.skipped_batches, info.skipped_messages, info.consecutive_failures) == (0, 0, 0)

    async def test_the_detail_endpoint_carries_it(self, channel_env: DBChatChannel) -> None:
        channel_env.data = json.dumps(
            {
                "memory_state": {
                    "last_consolidated_at": "2026-11-23T08:00:00+00:00",
                    "skipped_batches": 1,
                    "skipped_messages": 2,
                    "last_skip_reason": "parse_failed",
                },
            },
        )
        await channel_env.save(update_fields=["data"])

        detail = await chat_channel.get_chat_channel_detail(
            chat_key=channel_env.chat_key,
            _current_user=_platform(),
        )

        assert detail.memory_consolidation is not None
        assert detail.memory_consolidation.skipped_batches == 1
        assert detail.memory_consolidation.last_skip_reason == "parse_failed"
