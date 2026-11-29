"""后台「重建频道记忆」：`/memory/maintenance/channel-rebuild*`

把一个频道在聊天里沉淀的记忆清掉、从聊天记录重新沉淀一遍。每一批是一次模型调用，而且第一步
就把旧记忆删了，所以这里钉：

1. 频道归属：租户够不到别人的频道，响应与频道不存在相同，并且先于功能开关判；
2. 同一个频道同一时间只跑一个，再点一次拿到的是正在跑的那个；同时在跑的总数有上限；
3. 正随工作区重建（或运维命令）在跑的频道，这里不能再起一个；
4. 取消是「请求」：当前这一批跑完才停，停下后实时游标不动；
5. 进度、结果、失败原因都落在记录上；记录里不带是谁发起的；
6. 频道聊天记忆关着时发起就拒，估算里带上这个开关；部分批次被跳过、试调失败都随进度出去。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Optional

import pytest

from nekro_agent.core.config import config
from nekro_agent.routers import memory_admin
from nekro_agent.schemas.errors import NotFoundError, ValidationError
from nekro_agent.services.memory import channel_rebuild_jobs as jobs
from nekro_agent.services.memory import rebuild as rebuild_module
from nekro_agent.services.memory.rebuild import MemoryRebuildResult
from tests.test_memory_admin_workspace_scope import (  # noqa: F401 - `world` 是固件，按名字注入
    ACME,
    ADAPTER,
    World,
    _platform,
    _tenant,
    world,
)

ACME_CHAT = f"{ADAPTER}-acme1-group_acme_acme1"
ACME_SHARED_CHAT = f"{ADAPTER}-acme1-group_shared_acme1"
RIVAL_CHAT = f"{ADAPTER}-rival1-group_rival_rival1"
MISSING_CHAT = f"{ADAPTER}-acme1-group_nowhere"

ENDPOINTS = (
    memory_admin.estimate_channel_memory_rebuild,
    memory_admin.start_channel_memory_rebuild,
    memory_admin.get_channel_memory_rebuild_status,
    memory_admin.cancel_channel_memory_rebuild,
)


class _FakeRebuild:
    """替身：记下每次调用，放行之前一直停在「正在跑」"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.release = asyncio.Event()
        self.cancel_checks: dict[str, Callable[[], bool]] = {}
        self.progress: dict[str, Callable[[Any, int], None]] = {}
        self.fail_with: Optional[BaseException] = None
        self.result = MemoryRebuildResult(
            paragraphs_deleted=7,
            messages_processed=40,
            episodic_paragraphs_created=5,
            channels_total=1,
            channels_completed=1,
        )

    async def __call__(
        self,
        chat_key: str,
        *,
        is_cancelled: Callable[[], bool],
        on_progress: Callable[[Any, int], None],
    ) -> MemoryRebuildResult:
        self.calls.append(chat_key)
        self.cancel_checks[chat_key] = is_cancelled
        self.progress[chat_key] = on_progress
        await self.release.wait()
        if self.fail_with is not None:
            raise self.fail_with
        result = self.result.model_copy()
        result.cancelled = is_cancelled()
        return result


@pytest.fixture
async def fake_rebuild(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_FakeRebuild]:
    fake = _FakeRebuild()
    monkeypatch.setattr(rebuild_module, "rebuild_domain_channel", fake)
    # 发起接口先看频道聊天记忆开没开（关着直接拒），这里默认开着；关着的情形另有用例
    monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", True)
    jobs.reset_channel_rebuilds()
    try:
        yield fake
    finally:
        fake.release.set()
        await asyncio.sleep(0)
        jobs.reset_channel_rebuilds()


async def _settle(chat_key: str) -> None:
    job = jobs.get_channel_rebuild(chat_key)
    assert job is not None and job.task is not None
    await job.task


class TestOwnership:
    @pytest.mark.parametrize("endpoint", ENDPOINTS, ids=lambda endpoint: endpoint.__name__)
    async def test_a_tenant_cannot_reach_someone_elses_channel(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,
        endpoint: Any,
    ) -> None:
        with pytest.raises(NotFoundError) as foreign:
            await endpoint(chat_key=RIVAL_CHAT, _current_user=_tenant(ACME))
        with pytest.raises(NotFoundError) as absent:
            await endpoint(chat_key=MISSING_CHAT, _current_user=_tenant(ACME))

        # 不是自己的与不存在逐字相同
        assert str(foreign.value) == str(absent.value)
        assert fake_rebuild.calls == []
        assert jobs.get_channel_rebuild(RIVAL_CHAT) is None

    @pytest.mark.parametrize("endpoint", ENDPOINTS, ids=lambda endpoint: endpoint.__name__)
    async def test_ownership_comes_before_the_feature_switches(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,  # noqa: ARG002
        monkeypatch: pytest.MonkeyPatch,
        endpoint: Any,
    ) -> None:
        monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", False)
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)

        with pytest.raises(NotFoundError):
            await endpoint(chat_key=RIVAL_CHAT, _current_user=_tenant(ACME))

    async def test_the_platform_reaches_any_channel(self, world: World, fake_rebuild: _FakeRebuild) -> None:  # noqa: ARG002, F811
        status = await memory_admin.start_channel_memory_rebuild(chat_key=RIVAL_CHAT, _current_user=_platform())

        assert status.is_running is True
        fake_rebuild.release.set()
        await _settle(RIVAL_CHAT)


class TestEstimate:
    async def test_it_only_counts(self, world: World, fake_rebuild: _FakeRebuild) -> None:  # noqa: ARG002, F811
        estimate = await memory_admin.estimate_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=_tenant(ACME))

        assert (estimate.chat_key, estimate.message_count, estimate.estimated_calls) == (ACME_CHAT, 0, 0)
        assert estimate.domain_scope_enabled is True
        assert fake_rebuild.calls == []

    async def test_it_says_when_domains_are_off(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,  # noqa: ARG002
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)

        estimate = await memory_admin.estimate_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=_tenant(ACME))

        assert estimate.domain_scope_enabled is False

    async def test_it_says_whether_chat_memory_is_on(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """对话框要在点「开始重建」之前就知道做不了：估算里带上频道聊天记忆的开关"""
        opened = await memory_admin.estimate_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=_tenant(ACME))
        assert opened.chat_memory_enabled is True

        monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", False)
        closed = await memory_admin.estimate_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=_tenant(ACME))

        assert closed.chat_memory_enabled is False
        assert closed.model_dump(mode="json")["chat_memory_enabled"] is False
        assert fake_rebuild.calls == []


class TestStart:
    async def test_chat_memory_off_is_refused_up_front(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """关着时重建只删不写：发起就拒（4xx），不先回「已开始」再让任务以失败收尾"""
        monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", False)

        with pytest.raises(ValidationError) as refused:
            await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=_tenant(ACME))

        assert ValidationError.http_status == 400
        assert "聊天记忆已关闭" in str(refused.value)
        assert "打开这个频道的聊天记忆" in str(refused.value), "报错要说清下一步"
        await asyncio.sleep(0)
        assert fake_rebuild.calls == []
        assert jobs.get_channel_rebuild(ACME_CHAT) is None

    async def test_a_running_job_is_still_returned_after_chat_memory_is_turned_off(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """已经在跑的那个照旧返回：页面要能点开看进度、取消，而不是被开关挡在外面"""
        user = _tenant(ACME)
        first = await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)
        await asyncio.sleep(0)
        monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", False)

        again = await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)

        assert again.is_running is True
        assert again.started_at == first.started_at
        assert fake_rebuild.calls == [ACME_CHAT]

    async def test_partial_skips_are_reported_as_a_warning_on_a_completed_job(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,
    ) -> None:
        """部分批次被沉淀跳过仍算完成，但跳过数与原因要随进度出去，界面才能提示"""
        user = _tenant(ACME)
        fake_rebuild.result = MemoryRebuildResult(
            paragraphs_deleted=7,
            messages_processed=40,
            episodic_paragraphs_created=3,
            channels_total=1,
            channels_completed=1,
            skipped_batches=2,
            last_skip_reason="parse_failed",
        )
        await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)
        await asyncio.sleep(0)
        fake_rebuild.progress[ACME_CHAT](
            SimpleNamespace(
                message_count_total=40,
                message_count_processed=20,
                last_error=None,
                skipped_batches=1,
                last_skip_reason="parse_failed",
            ),
            7,
        )
        running = await memory_admin.get_channel_memory_rebuild_status(chat_key=ACME_CHAT, _current_user=user)
        assert (running.skipped_batches, running.last_skip_reason) == (1, "parse_failed")

        fake_rebuild.release.set()
        await _settle(ACME_CHAT)
        done = await memory_admin.get_channel_memory_rebuild_status(chat_key=ACME_CHAT, _current_user=user)

        assert done.status == "completed"
        assert (done.skipped_batches, done.last_skip_reason, done.probe_failed) == (2, "parse_failed", False)
        assert done.last_error is not None
        assert "2 批被沉淀跳过" in done.last_error
        assert rebuild_module.describe_skip_reason("parse_failed") in done.last_error

    async def test_a_probe_failure_is_reported(self, world: World, fake_rebuild: _FakeRebuild) -> None:  # noqa: ARG002, F811
        user = _tenant(ACME)
        fake_rebuild.result = MemoryRebuildResult(
            channels_total=1,
            channels_failed=1,
            failed_channels=[ACME_CHAT],
            last_error="沉淀模型试调失败",
            probe_failed=True,
        )
        await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)
        fake_rebuild.release.set()
        await _settle(ACME_CHAT)

        status = await memory_admin.get_channel_memory_rebuild_status(chat_key=ACME_CHAT, _current_user=user)

        assert (status.status, status.probe_failed, status.paragraphs_deleted) == ("failed", True, 0)
        assert status.last_error == "沉淀模型试调失败"
        assert status.skipped_batches == 0

    async def test_a_job_runs_in_the_background_and_reports_progress(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,
    ) -> None:
        user = _tenant(ACME)

        started = await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)
        await asyncio.sleep(0)

        assert (started.status, started.is_running) == ("running", True)
        assert fake_rebuild.calls == [ACME_CHAT]

        fake_rebuild.progress[ACME_CHAT](SimpleNamespace(message_count_total=40, message_count_processed=10, last_error=None), 7)
        running = await memory_admin.get_channel_memory_rebuild_status(chat_key=ACME_CHAT, _current_user=user)
        assert (running.message_count_total, running.messages_processed, running.paragraphs_deleted) == (40, 10, 7)
        assert running.progress_percent == 25.0

        fake_rebuild.release.set()
        await _settle(ACME_CHAT)
        done = await memory_admin.get_channel_memory_rebuild_status(chat_key=ACME_CHAT, _current_user=user)

        assert (done.status, done.is_running, done.progress_percent) == ("completed", False, 100.0)
        assert (done.paragraphs_deleted, done.messages_processed, done.paragraphs_created) == (7, 40, 5)
        assert done.finished_at is not None
        # 记录里不带是谁发起的：平台方发起的任务，租户来看也只看到进度
        assert user.username not in done.model_dump_json()

    async def test_asking_again_returns_the_running_one(self, world: World, fake_rebuild: _FakeRebuild) -> None:  # noqa: ARG002, F811
        user = _tenant(ACME)
        first = await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)
        await asyncio.sleep(0)

        second = await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=_platform())
        await asyncio.sleep(0)

        assert fake_rebuild.calls == [ACME_CHAT]
        assert second.started_at == first.started_at

    async def test_only_so_many_run_at_once(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(jobs, "MAX_RUNNING_CHANNEL_REBUILDS", 2)
        platform = _platform()
        await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=platform)
        await memory_admin.start_channel_memory_rebuild(chat_key=RIVAL_CHAT, _current_user=platform)

        with pytest.raises(ValidationError):
            await memory_admin.start_channel_memory_rebuild(chat_key=ACME_SHARED_CHAT, _current_user=platform)
        await asyncio.sleep(0)

        assert sorted(fake_rebuild.calls) == sorted([ACME_CHAT, RIVAL_CHAT])
        assert jobs.get_channel_rebuild(ACME_SHARED_CHAT) is None

        # 有一个结束了，位置就空出来
        fake_rebuild.release.set()
        await _settle(ACME_CHAT)
        await _settle(RIVAL_CHAT)
        fake_rebuild.release.clear()
        later = await memory_admin.start_channel_memory_rebuild(chat_key=ACME_SHARED_CHAT, _current_user=platform)
        assert later.is_running is True

    async def test_a_channel_being_rebuilt_with_its_workspace_is_refused(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(rebuild_module, "_domain_channel_rebuilds", {ACME_CHAT})

        with pytest.raises(ValidationError):
            await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=_tenant(ACME))

        assert fake_rebuild.calls == []
        assert jobs.get_channel_rebuild(ACME_CHAT) is None

    @pytest.mark.parametrize("switch", ["MEMORY_ENABLE_SYSTEM", "MEMORY_DOMAIN_SCOPE_ENABLED"])
    async def test_it_needs_memory_and_domains_on(
        self,
        world: World,  # noqa: ARG002, F811
        fake_rebuild: _FakeRebuild,
        monkeypatch: pytest.MonkeyPatch,
        switch: str,
    ) -> None:
        monkeypatch.setattr(config, switch, False)

        with pytest.raises(Exception) as refused:  # noqa: PT011 - 具体类型由功能开关那一层决定
            await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=_tenant(ACME))

        assert not isinstance(refused.value, NotFoundError)
        assert fake_rebuild.calls == []
        assert jobs.get_channel_rebuild(ACME_CHAT) is None

    async def test_a_failure_lands_on_the_record(self, world: World, fake_rebuild: _FakeRebuild) -> None:  # noqa: ARG002, F811
        user = _tenant(ACME)
        fake_rebuild.fail_with = RuntimeError("沉淀模型不可用")
        await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)
        fake_rebuild.release.set()
        await _settle(ACME_CHAT)

        status = await memory_admin.get_channel_memory_rebuild_status(chat_key=ACME_CHAT, _current_user=user)

        assert (status.status, status.is_running) == ("failed", False)
        assert status.last_error == "沉淀模型不可用"

        # 失败之后可以再来一次
        fake_rebuild.fail_with = None
        fake_rebuild.release.clear()
        again = await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)
        await asyncio.sleep(0)
        assert again.is_running is True
        assert fake_rebuild.calls == [ACME_CHAT, ACME_CHAT]

    async def test_a_channel_without_a_record_is_idle(self, world: World, fake_rebuild: _FakeRebuild) -> None:  # noqa: ARG002, F811
        status = await memory_admin.get_channel_memory_rebuild_status(chat_key=ACME_CHAT, _current_user=_tenant(ACME))

        assert (status.status, status.is_running, status.started_at) == ("idle", False, None)


class TestCancel:
    async def test_cancel_is_a_request_the_job_picks_up(self, world: World, fake_rebuild: _FakeRebuild) -> None:  # noqa: ARG002, F811
        user = _tenant(ACME)
        await memory_admin.start_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)
        await asyncio.sleep(0)
        assert fake_rebuild.cancel_checks[ACME_CHAT]() is False

        asked = await memory_admin.cancel_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=user)

        # 还在跑：当前这一批没完
        assert (asked.status, asked.is_running, asked.cancel_requested) == ("running", True, True)
        assert fake_rebuild.cancel_checks[ACME_CHAT]() is True

        fake_rebuild.release.set()
        await _settle(ACME_CHAT)
        final = await memory_admin.get_channel_memory_rebuild_status(chat_key=ACME_CHAT, _current_user=user)
        assert (final.status, final.is_running) == ("cancelled", False)

    async def test_cancelling_nothing_changes_nothing(self, world: World, fake_rebuild: _FakeRebuild) -> None:  # noqa: ARG002, F811
        status = await memory_admin.cancel_channel_memory_rebuild(chat_key=ACME_CHAT, _current_user=_tenant(ACME))

        assert status.status == "idle"
        assert fake_rebuild.calls == []


class TestTheRebuildItself:
    """`rebuild_domain_channel` 这一层：两个调用方（运维命令、后台任务）共用"""

    @pytest.fixture
    def stubs(self, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
        record = SimpleNamespace(reset=[], advanced=[], batches=[], outcome=(12, 3, False))

        async def fake_reset(chat_key: str) -> int:
            record.reset.append(chat_key)
            return 4

        async def fake_batches(chat_key: str, channel_state: Any, **kwargs: Any) -> tuple[int, int, bool]:
            record.batches.append((chat_key, kwargs["is_cancelled"]()))
            processed, created, cancelled = record.outcome
            if not cancelled:
                channel_state.status = rebuild_module.RebuildChannelStatus.COMPLETED
            kwargs["on_state_change"]()
            return processed, created, cancelled

        async def fake_advance(chat_key: str, upper_bound: int) -> None:
            record.advanced.append((chat_key, upper_bound))

        monkeypatch.setattr(rebuild_module, "reset_domain_channel_memory", fake_reset)
        monkeypatch.setattr(rebuild_module, "_run_channel_batches", fake_batches)
        monkeypatch.setattr(rebuild_module, "_advance_live_cursor_after_rebuild", fake_advance)
        # 删旧域行之前的检查（频道开关、在途实时沉淀、试调模型）另有用例；这里让它们都通过
        monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", True)

        async def probe_ok(*_args: Any, **_kwargs: Any) -> rebuild_module.RebuildProbeOutcome:
            return rebuild_module.RebuildProbeOutcome(ok=True)

        monkeypatch.setattr(rebuild_module, "probe_rebuild_model", probe_ok)
        return record

    async def test_a_second_run_on_the_same_channel_is_refused(
        self,
        world: World,  # noqa: ARG002, F811
        stubs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(rebuild_module, "_domain_channel_rebuilds", {ACME_CHAT})

        with pytest.raises(ValidationError):
            await rebuild_module.rebuild_domain_channel(ACME_CHAT)

        # 被拒绝的那一次什么都没动，也没有把正在跑的那个的登记摘掉
        assert stubs.reset == []
        assert ACME_CHAT in rebuild_module._domain_channel_rebuilds  # noqa: SLF001

    async def test_a_finished_run_advances_the_live_cursor_and_frees_the_channel(
        self,
        world: World,  # noqa: ARG002, F811
        stubs: SimpleNamespace,
    ) -> None:
        seen: list[tuple[int, int]] = []

        result = await rebuild_module.rebuild_domain_channel(
            ACME_CHAT,
            on_progress=lambda state, deleted: seen.append((state.message_count_total, deleted)),
        )

        assert (result.cancelled, result.paragraphs_deleted, result.messages_processed) == (False, 4, 12)
        assert [chat_key for chat_key, _ in stubs.advanced] == [ACME_CHAT]
        # 进度回调拿得到「开始时删了多少」
        assert seen and all(deleted == 4 for _, deleted in seen)
        assert not rebuild_module.is_domain_channel_rebuild_running(ACME_CHAT)

    async def test_a_cancelled_run_leaves_the_live_cursor_alone(
        self,
        world: World,  # noqa: ARG002, F811
        stubs: SimpleNamespace,
    ) -> None:
        stubs.outcome = (5, 1, True)

        # 取消在删完旧域行之后才到（删之前就到的话整次什么都不动，见 test_memory_rebuild_domain）
        result = await rebuild_module.rebuild_domain_channel(ACME_CHAT, is_cancelled=lambda: bool(stubs.reset))

        assert result.cancelled is True
        assert stubs.reset == [ACME_CHAT]
        assert stubs.batches == [(ACME_CHAT, True)]
        # 只回放了一部分：游标推过去的话，没回放到的那段消息就再也不会被沉淀
        assert stubs.advanced == []
        assert not rebuild_module.is_domain_channel_rebuild_running(ACME_CHAT)

    async def test_the_channel_is_freed_when_the_run_blows_up(
        self,
        world: World,  # noqa: ARG002, F811
        stubs: SimpleNamespace,  # noqa: ARG002 - 只为删之前的检查都通过；删除本身下面换成会炸的
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def broken(_chat_key: str) -> int:
            raise RuntimeError("库挂了")

        monkeypatch.setattr(rebuild_module, "reset_domain_channel_memory", broken)

        with pytest.raises(RuntimeError):
            await rebuild_module.rebuild_domain_channel(ACME_CHAT)

        assert not rebuild_module.is_domain_channel_rebuild_running(ACME_CHAT)
