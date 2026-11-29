"""按实例重建聊天记忆（C）：频道逐个重建、该跳过的跳过、单点失败不拖垮整次

「记忆」页原本只能按频道重建。这里补的是按实例：取这个实例下的全部频道，逐个串行地走
单频道重建那一条路。钉住的点：

1. 只重建「开着聊天记忆、没有被别处重建占用、回看范围内有消息」的频道，跳过的记原因；
2. 跳过发生在删除旧记忆之前：没开记忆或没有消息的频道，旧记忆不能被清掉；
3. 单个频道失败只记失败数、继续下一个；全部试过的频道都失败才算整体失败；
4. 取消在频道之间生效：当前频道可以停在批次之间，后面的频道不再开始；
5. 同一实例重复发起拿回正在跑的那个；全局只允许一个实例在重建；
6. 租户对别家实例一律 404；发起时功能开关与域分区闸都在归属判之后；
7. 估算与真正的执行走同一套跳过规则，数字对得上。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from tortoise import Tortoise

from nekro_agent.core.config import config
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.routers import memory_admin
from nekro_agent.schemas.errors import NotFoundError, ValidationError
from nekro_agent.services.memory import channel_rebuild_jobs
from nekro_agent.services.memory import instance_rebuild_jobs as jobs
from nekro_agent.services.memory import rebuild as rebuild_module
from nekro_agent.services.memory.rebuild import MemoryRebuildResult
from tests.test_memory_admin_workspace_scope import ACME, ADAPTER, _platform, _tenant

INSTANCE = "acme1"
RIVAL_INSTANCE = "rival1"


@dataclass
class InstanceWorld:
    channels: dict[str, DBChatChannel]


async def _channel(name: str, *, instance_key: str = INSTANCE) -> DBChatChannel:
    return await DBChatChannel.create(
        chat_key=f"{ADAPTER}-{instance_key}-group_{name}",
        adapter_key=ADAPTER,
        instance_key=instance_key,
        channel_id=f"group_{name}",
        channel_name=name,
        channel_type="group",
        is_active=True,
        data="{}",
    )


@pytest.fixture
async def instance_world(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", True)
    monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
    monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", True)
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    for instance_key, tenant_id in ((INSTANCE, ACME), (RIVAL_INSTANCE, 2)):
        await DBAdapterInstance.create(
            adapter_key=ADAPTER,
            instance_key=instance_key,
            display_name=instance_key,
            tenant_id=tenant_id,
            provider_account_id=f"bot_{instance_key}",
        )
    channels = {
        "normal": await _channel("normal"),
        "disabled": await _channel("disabled"),
        "workspace_running": await _channel("workspace_running"),
        "channel_running": await _channel("channel_running"),
        "no_messages": await _channel("no_messages"),
        "rival": await _channel("rival", instance_key=RIVAL_INSTANCE),
    }
    jobs.reset_instance_rebuilds()
    channel_rebuild_jobs.reset_channel_rebuilds()
    try:
        yield InstanceWorld(channels=channels)
    finally:
        jobs.reset_instance_rebuilds()
        channel_rebuild_jobs.reset_channel_rebuilds()
        rebuild_module._domain_channel_rebuilds.clear()  # noqa: SLF001
        await Tortoise.close_connections()


class _FakeRebuild:
    """替身：每次调用都停在 `release` 上，便于在「一个频道正在跑」的时刻做判断"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        # 第一次被调用时置上：测试靠它知道后台任务已经走到某个频道，不靠数事件循环的轮数
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.fail_with: dict[str, BaseException] = {}
        self.cancel_checks: dict[str, Callable[[], bool]] = {}
        self.progress: dict[str, Callable[[Any, int], None]] = {}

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
        self.started.set()
        await self.release.wait()
        failure = self.fail_with.get(chat_key)
        if failure is not None:
            raise failure
        result = MemoryRebuildResult(
            paragraphs_deleted=10,
            messages_processed=12,
            episodic_paragraphs_created=3,
            channels_total=1,
            channels_completed=1,
        )
        result.cancelled = is_cancelled()
        return result


@dataclass
class Stubs:
    rebuild: _FakeRebuild
    estimate_calls: list[str]

    def message_count(self, chat_key: str) -> int:
        return 0 if chat_key.endswith("group_no_messages") else 12


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch) -> Stubs:
    fake = _FakeRebuild()
    estimate_calls: list[str] = []

    async def fake_estimate(chat_key: str) -> Any:
        estimate_calls.append(chat_key)
        return SimpleNamespace(
            chat_key=chat_key,
            message_count=0 if chat_key.endswith("group_no_messages") else 12,
            estimated_calls=1,
            cutoff=None,
        )

    monkeypatch.setattr(rebuild_module, "rebuild_domain_channel", fake)
    monkeypatch.setattr(rebuild_module, "estimate_domain_channel_rebuild", fake_estimate)
    return Stubs(rebuild=fake, estimate_calls=estimate_calls)


def _classify_skips(
    world: InstanceWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """把三条跳过规则分别打到一个频道上：没开记忆 / 随工作区重建 / 正在按频道重建"""

    disabled_key = world.channels["disabled"].chat_key
    workspace_key = world.channels["workspace_running"].chat_key
    channel_key = world.channels["channel_running"].chat_key

    async def fake_memory_enabled(channel: DBChatChannel) -> bool:
        return channel.chat_key != disabled_key

    monkeypatch.setattr(jobs, "is_memory_enabled_for_channel", fake_memory_enabled)
    rebuild_module._domain_channel_rebuilds.add(workspace_key)  # noqa: SLF001

    real_get_channel_rebuild = channel_rebuild_jobs.get_channel_rebuild

    def fake_get_channel_rebuild(chat_key: str) -> Any:
        if chat_key == channel_key:
            return SimpleNamespace(is_running=True, status="running")
        return real_get_channel_rebuild(chat_key)

    monkeypatch.setattr(channel_rebuild_jobs, "get_channel_rebuild", fake_get_channel_rebuild)


async def _await_job() -> jobs.InstanceRebuildJob:
    job = jobs.get_instance_rebuild(ADAPTER, INSTANCE)
    assert job is not None and job.task is not None
    await job.task
    return job


async def _wait_for_call(stubs: Stubs) -> None:
    """等后台任务真正调到第一个频道的重建

    后台任务在那之前要查几次库（取频道、判跳过、数消息），aiosqlite 的每次查询都在线程里
    跑，要多少轮事件循环才回来没有定数；所以等替身置上的事件，超时只兜底防挂死。
    """
    try:
        await asyncio.wait_for(stubs.rebuild.started.wait(), timeout=10)
    except asyncio.TimeoutError:
        raise AssertionError("重建任务没有开始第一个频道") from None


class TestSkipRules:
    async def test_four_channels_are_skipped_with_reasons_and_only_one_is_rebuilt(
        self,
        instance_world: InstanceWorld,
        stubs: Stubs,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _classify_skips(instance_world, monkeypatch)
        stubs.rebuild.release.set()

        response = await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        job = await _await_job()
        refreshed = memory_admin.get_instance_memory_rebuild_status(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        result = await refreshed

        assert response.is_running is True
        assert job.status == jobs.STATUS_COMPLETED
        assert (job.channels_total, job.channels_done, job.channels_skipped, job.channels_failed) == (
            5,
            1,
            4,
            0,
        )
        assert stubs.rebuild.calls == [instance_world.channels["normal"].chat_key]
        reasons = {item.chat_key: item.reason for item in job.skipped_detail}
        assert reasons == {
            instance_world.channels["disabled"].chat_key: jobs.SKIP_MEMORY_DISABLED,
            instance_world.channels["workspace_running"].chat_key: jobs.SKIP_REBUILD_RUNNING,
            instance_world.channels["channel_running"].chat_key: jobs.SKIP_CHANNEL_REBUILD_RUNNING,
            instance_world.channels["no_messages"].chat_key: jobs.SKIP_NO_MESSAGES,
        }
        assert result.status == "completed"
        assert result.progress_percent == 100.0
        assert (result.paragraphs_deleted, result.paragraphs_created, result.messages_processed) == (
            10,
            3,
            12,
        )

    async def test_the_estimate_uses_the_same_rules_as_the_run(
        self,
        instance_world: InstanceWorld,
        stubs: Stubs,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _classify_skips(instance_world, monkeypatch)
        stubs.rebuild.release.set()

        estimate = await memory_admin.estimate_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        job = await _await_job()

        assert (estimate.channels_total, estimate.channels_to_rebuild, estimate.channels_to_skip) == (
            5,
            1,
            4,
        )
        assert estimate.channels_to_rebuild == job.channels_done + job.channels_failed
        assert estimate.channels_to_skip == job.channels_skipped
        assert estimate.message_count == job.messages_processed == 12
        assert estimate.estimated_calls == 1
        # 跳过的频道也查过回看范围（「没有消息」只有查了才知道），但没开记忆 / 被占用的不查
        assert instance_world.channels["no_messages"].chat_key in stubs.estimate_calls
        assert instance_world.channels["disabled"].chat_key not in stubs.estimate_calls

    async def test_a_skipped_channel_is_not_deleted_first(
        self,
        instance_world: InstanceWorld,
        stubs: Stubs,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """没有消息的频道一旦进了重建就会先被删光旧记忆：它必须停在进入之前"""
        _classify_skips(instance_world, monkeypatch)
        stubs.rebuild.release.set()

        await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        await _await_job()

        assert instance_world.channels["no_messages"].chat_key not in stubs.rebuild.calls
        assert instance_world.channels["disabled"].chat_key not in stubs.rebuild.calls


class TestFailures:
    async def test_one_failing_channel_does_not_stop_the_others(
        self,
        instance_world: InstanceWorld,
        stubs: Stubs,
    ) -> None:
        stubs.rebuild.fail_with[instance_world.channels["normal"].chat_key] = RuntimeError("模型挂了")
        stubs.rebuild.release.set()

        await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        job = await _await_job()

        assert len(stubs.rebuild.calls) == 4
        assert job.channels_failed == 1
        assert job.channels_done == 3
        assert job.status == jobs.STATUS_COMPLETED
        assert job.last_error == "模型挂了"

    async def test_every_attempted_channel_failing_is_overall_failed(
        self,
        instance_world: InstanceWorld,
        stubs: Stubs,
    ) -> None:
        for channel in instance_world.channels.values():
            if channel.instance_key == INSTANCE:
                stubs.rebuild.fail_with[channel.chat_key] = RuntimeError("全挂了")
        stubs.rebuild.release.set()

        await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        job = await _await_job()

        assert job.channels_failed == 4
        assert job.channels_done == 0
        assert job.channels_skipped == 1
        assert job.status == jobs.STATUS_FAILED
        assert job.last_error == "全挂了"

    async def test_an_unavailable_model_stops_the_run_and_says_so(
        self,
        instance_world: InstanceWorld,
        stubs: Stubs,  # noqa: ARG002 - 估计要走桩
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """第一个频道试调就失败：整次停下，「模型不可用」与没轮到的频道数随进度出去"""
        calls: list[str] = []

        async def probe_fails(chat_key: str, **_kwargs: Any) -> MemoryRebuildResult:
            calls.append(chat_key)
            return MemoryRebuildResult(
                channels_total=1,
                channels_failed=1,
                failed_channels=[chat_key],
                last_error="沉淀模型试调失败",
                probe_failed=True,
            )

        monkeypatch.setattr(rebuild_module, "rebuild_domain_channel", probe_fails)

        await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        await _await_job()
        response = await memory_admin.get_instance_memory_rebuild_status(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )

        assert calls == [instance_world.channels["normal"].chat_key]
        assert response.status == jobs.STATUS_FAILED
        assert response.aborted_model_unavailable is True
        # 这个实例下一共 5 个频道，第一个就停了：剩下 4 个没有开始
        assert response.channels_not_started == 4
        assert response.last_error is not None and "没有开始" in response.last_error

    async def test_a_retry_note_on_a_channel_that_then_succeeds_is_not_a_failure(
        self,
        instance_world: InstanceWorld,
        stubs: Stubs,  # noqa: ARG002 - 估计要走桩
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """频道途中报过试调重试、随后成功：整次完成且失败数为 0

        进度回调会把频道途中的 last_error（重试提示）带到任务上，成功后也不清；界面据此只在
        channels_failed > 0 时才把 last_error 当警告显示。这里钉住「全部成功时失败数为 0」，
        界面那条判断才靠得住。
        """
        retry_note = "试调沉淀模型失败，30 秒后重试（timeout）"

        async def succeeds_after_retry(
            chat_key: str,
            *,
            is_cancelled: Callable[[], bool],  # noqa: ARG001 - 签名要与真实重建一致
            on_progress: Callable[[Any, int], None],
        ) -> MemoryRebuildResult:
            on_progress(SimpleNamespace(last_error=retry_note, message_count_processed=0), 0)
            return MemoryRebuildResult(
                paragraphs_deleted=1,
                messages_processed=12,
                episodic_paragraphs_created=1,
                channels_total=1,
                channels_completed=1,
            )

        monkeypatch.setattr(rebuild_module, "rebuild_domain_channel", succeeds_after_retry)

        await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        await _await_job()
        response = await memory_admin.get_instance_memory_rebuild_status(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )

        assert response.status == jobs.STATUS_COMPLETED
        assert response.channels_failed == 0
        assert response.aborted_model_unavailable is False
        # 重试提示还挂在 last_error 上：界面不能只凭它就显示警告
        assert response.last_error == retry_note


class TestCancelAndReuse:
    async def test_cancel_stops_at_the_next_channel_and_keeps_the_current_one(
        self,
        instance_world: InstanceWorld,
        stubs: Stubs,
    ) -> None:
        await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        await _wait_for_call(stubs)
        first_key = stubs.rebuild.calls[0]

        waiting = await memory_admin.cancel_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        assert waiting.cancel_requested is True
        assert waiting.is_running is True
        # 取消是「请求」：只置标志、不打断当前频道，它在下一次批次检查时才看到并停下
        assert stubs.rebuild.cancel_checks[first_key]() is True

        stubs.rebuild.release.set()
        job = await _await_job()

        assert stubs.rebuild.calls == [first_key]
        assert job.status == jobs.STATUS_CANCELLED
        assert job.current_chat_key is None
        assert job.channels_done == 0

    async def test_the_same_instance_reuses_the_running_job(
        self,
        instance_world: InstanceWorld,  # noqa: ARG002 - 固件建库建频道
        stubs: Stubs,
    ) -> None:
        first = await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        second = await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )

        assert second.started_at == first.started_at
        stubs.rebuild.release.set()
        await _await_job()
        assert len(stubs.rebuild.calls) == 4

    async def test_another_instance_is_rejected_while_one_is_running(
        self,
        instance_world: InstanceWorld,
        stubs: Stubs,
    ) -> None:
        await memory_admin.start_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        with pytest.raises(ValidationError) as error:
            await memory_admin.start_instance_memory_rebuild(
                instance_key=RIVAL_INSTANCE,
                adapter_key=ADAPTER,
                _current_user=_platform(),
            )
        assert "已经有一个实例在重建记忆" in str(error.value)

        stubs.rebuild.release.set()
        await _await_job()
        assert jobs.get_instance_rebuild(ADAPTER, RIVAL_INSTANCE) is None


class TestAccessAndGates:
    @pytest.mark.parametrize(
        "endpoint",
        [
            memory_admin.estimate_instance_memory_rebuild,
            memory_admin.start_instance_memory_rebuild,
            memory_admin.get_instance_memory_rebuild_status,
            memory_admin.cancel_instance_memory_rebuild,
        ],
        ids=lambda endpoint: endpoint.__name__,
    )
    async def test_a_tenant_cannot_reach_another_tenants_instance(
        self,
        instance_world: InstanceWorld,  # noqa: ARG002 - 固件建库建实例
        endpoint: Any,
    ) -> None:
        with pytest.raises(NotFoundError):
            await endpoint(
                instance_key=RIVAL_INSTANCE,
                adapter_key=ADAPTER,
                _current_user=_tenant(ACME),
            )

    async def test_the_domain_scope_gate_is_checked_before_anything_starts(
        self,
        instance_world: InstanceWorld,  # noqa: ARG002 - 固件建库建频道
        stubs: Stubs,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)
        with pytest.raises(ValidationError) as error:
            await memory_admin.start_instance_memory_rebuild(
                instance_key=INSTANCE,
                adapter_key=ADAPTER,
                _current_user=_platform(),
            )
        assert "记忆域分区没有开启" in str(error.value)
        assert "启用记忆域分区" in str(error.value), "报错要说清下一步去哪儿打开"
        assert jobs.get_instance_rebuild(ADAPTER, INSTANCE) is None
        assert stubs.rebuild.calls == []

    async def test_the_estimate_tells_whether_the_domain_scope_gate_is_open(
        self,
        instance_world: InstanceWorld,  # noqa: ARG002 - 固件建库建频道
        stubs: Stubs,  # noqa: ARG002 - 估计也走回看范围，桩要在
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """闸关时对话框要在点「开始重建」之前就知道做不了：估计里带上闸的状态"""
        opened = await memory_admin.estimate_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        assert opened.domain_scope_enabled is True

        monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", False)
        closed = await memory_admin.estimate_instance_memory_rebuild(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        assert closed.domain_scope_enabled is False
        assert closed.model_dump(mode="json")["domain_scope_enabled"] is False
        # 估计本身只读，闸关时照常给数字，不发起任何任务
        assert jobs.get_instance_rebuild(ADAPTER, INSTANCE) is None

    async def test_the_memory_system_gate_is_checked_too(
        self,
        instance_world: InstanceWorld,  # noqa: ARG002 - 固件建库建频道
        stubs: Stubs,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", False)
        with pytest.raises(ValidationError):
            await memory_admin.start_instance_memory_rebuild(
                instance_key=INSTANCE,
                adapter_key=ADAPTER,
                _current_user=_platform(),
            )
        assert jobs.get_instance_rebuild(ADAPTER, INSTANCE) is None
        assert stubs.rebuild.calls == []

    async def test_never_started_is_idle(
        self,
        instance_world: InstanceWorld,  # noqa: ARG002 - 固件建库建实例
    ) -> None:
        response = await memory_admin.get_instance_memory_rebuild_status(
            instance_key=INSTANCE,
            adapter_key=ADAPTER,
            _current_user=_platform(),
        )
        assert response.status == jobs.STATUS_IDLE
        assert response.is_running is False
        assert response.channels_total == 0
        assert response.skipped_detail == []
