"""列周期任务时错误原文也要脱敏、截断

`list_recurring_timers` 把 `last_error` 交给模型。它是上游异常原文，经常原样回显
`Authorization: Bearer ...` 与内网地址；交给模型之前必须走与自动暂停通知同一套
`safe_last_error`，否则模型上下文里会多出一份凭据原文。
"""

import pytest
from tortoise import Tortoise

from nekro_agent.models.db_recurring_timer_job import DBRecurringTimerJob
from nekro_agent.schemas.agent_ctx import AgentCtx
from nekro_agent.services.timer.reminder_message import MAX_LAST_ERROR_CHARS, safe_last_error
from nekro_agent.tools.redaction import REDACTED_CREDENTIAL
from plugins.builtin import timer as timer_plugin

CHAT_KEY = "onebot_v11-inst1-group_1"
BEARER_SECRET = "Bearer sk-live-0123456789abcdef"


@pytest.fixture
async def db():
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def make_job(job_id: str, last_error: str) -> DBRecurringTimerJob:
    return await DBRecurringTimerJob.create(
        job_id=job_id,
        chat_key=CHAT_KEY,
        title="每日报表",
        event_desc="报表正文",
        cron_expr="0 9 * * *",
        timezone="Asia/Shanghai",
        workday_mode="none",
        status="paused",
        last_error=last_error,
    )


async def listed_error() -> str:
    listed = await timer_plugin.list_recurring_timers(AgentCtx(from_chat_key=CHAT_KEY), CHAT_KEY)
    assert listed["count"] == 1
    return listed["jobs"][0]["last_error"]


class TestSafeLastError:
    def test_empty_values_are_empty_strings(self) -> None:
        assert safe_last_error(None) == ""
        assert safe_last_error("") == ""


class TestListRecurringTimers:
    async def test_credentials_are_redacted(self, db) -> None:
        await make_job("e1e1", f"请求失败: {BEARER_SECRET}")

        error = await listed_error()

        assert "sk-live-0123456789abcdef" not in error
        assert REDACTED_CREDENTIAL in error

    async def test_a_long_error_is_truncated(self, db) -> None:
        await make_job("e2e2", "x" * 5_000)

        error = await listed_error()

        assert len(error) <= MAX_LAST_ERROR_CHARS + 1
