"""记忆召回预取

规划、检索与筛选提前到防抖 / 组装开头开跑，正式一轮直接取结果。用例钉住：

- 防抖期间来了新消息，旧的预取被取消、按新消息重开，每个频道最多一个；
- 正式一轮复用预取结果：规划、检索、筛选各只做一次，注入的记忆块与不预取时逐字相同；
- 冷却仍由正式一轮用本轮令牌做，预取按「下一轮」预估的候选池与之相同时直接复用筛选结论；
- 这一轮读到的消息与预取时不同就丢弃重算，结果与不预取时相同；
- 预取抛任何异常都回到原路径；
- 预览、增量渲染、少带内容重发、开关关、记忆总开关关、上一轮被拦时不预取或不取用；
- 频道重置、进程关闭、组装收尾时取消没用上的任务；
- 用量归属（筛选与检索的发起方、chat_key、归属上下文）与不预取时相同，计时器不串进后台任务。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Callable, List, Optional

import pytest
from tortoise import Tortoise

from nekro_agent.core.config import ModelConfigGroup, config
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.services.affection.suppression import reset_narrative_suppression, suppress_narrative
from nekro_agent.services.agent import round_prompt as round_prompt_module
from nekro_agent.services.agent import stage_clock
from nekro_agent.services.agent.templates import history as history_module
from nekro_agent.services.memory import instance_scope as instance_scope_module
from nekro_agent.services.memory import prompt_rounds, recall_prefetch
from nekro_agent.services.memory import recall_judge as judge_module
from nekro_agent.services.memory import retriever as retriever_module
from nekro_agent.services.memory.instance_scope import MemoryScope
from nekro_agent.services.memory.recall_contract import MemoryRecallPlan, MemoryRecallQuerySpec
from nekro_agent.services.memory.recall_cooldown import mark_injected, reset_recall_cooldown
from nekro_agent.services.memory.recall_judge import reset_judge_health
from nekro_agent.services.memory.retriever import RetrievedMemory
from nekro_agent.services.memory.round_recall import reset_round_recalls
from nekro_agent.services.usage import current_usage_context

CHAT_KEY = "onebot_v11-prefetch-group_41"
PRESET_ID = 7
CODE = "prefetch-code"
MODEL_GROUP = ModelConfigGroup(GROUP_NAME="prefetch-primary", CHAT_MODEL="prefetch-model")


def _memory(pid: int, similarity: float) -> RetrievedMemory:
    return RetrievedMemory(
        target_id=pid,
        source_type="paragraph",
        episode_id=None,
        paragraph_id=pid,
        relation_id=None,
        content=f"记忆内容 {pid}",
        summary=f"摘要 {pid}",
        cognitive_type="episodic",
        knowledge_type="conversation",
        similarity_score=similarity,
        effective_weight=1.0,
        event_time=None,
        origin_chat_key=CHAT_KEY,
    )


def _default_batch() -> List[RetrievedMemory]:
    return [_memory(1, 0.9), _memory(2, 0.8), _memory(3, 0.7)]


def _stub_channel(base: int) -> Any:
    class _Channel:
        chat_key = CHAT_KEY
        workspace_id = None
        adapter_key = "onebot_v11"
        instance_key = "prefetch"
        channel_type = "group"
        conversation_start_time = datetime.fromtimestamp(base)

        async def get_effective_config(self) -> Any:
            return config

    return _Channel()


async def _message(index: int, *, send_timestamp: int, sender_id: str = "ua", text: Optional[str] = None) -> None:
    await DBChatMessage.create(
        sender_id=sender_id,
        sender_name=f"用户{sender_id}",
        sender_nickname=f"用户{sender_id}",
        is_tome=0,
        is_recalled=False,
        adapter_key="onebot_v11",
        instance_key="prefetch",
        message_id=f"m{index}",
        chat_key=CHAT_KEY,
        chat_type="group",
        platform_userid=sender_id,
        content_text=text or f"消息 {index}",
        content_data="[]",
        raw_cq_code="",
        ext_data="{}",
        send_timestamp=send_timestamp,
    )


def _reset_round_state() -> None:
    reset_recall_cooldown()
    reset_round_recalls()
    reset_judge_health()
    prompt_rounds.reset_prompt_rounds()


@pytest.fixture(autouse=True)
def clean_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    _reset_round_state()
    recall_prefetch.reset_prefetches()
    reset_narrative_suppression()
    monkeypatch.setattr(config, "MEMORY_RECALL_PREFETCH", True)
    monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", True)
    monkeypatch.setattr(config, "MEMORY_DOMAIN_SCOPE_ENABLED", True)
    monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", True)
    monkeypatch.setattr(config, "MEMORY_ENABLE_ENHANCED_RETRIEVAL", False)
    monkeypatch.setattr(config, "MEMORY_RECALL_COOLDOWN_BYPASS_SIMILARITY", 0.95)
    monkeypatch.setattr(config, "MEMORY_RECALL_COOLDOWN_ROUNDS", 0)
    monkeypatch.setattr(config, "MEMORY_CONTEXT_MAX_ITEMS", 3)
    monkeypatch.setattr(config, "MEMORY_CONTEXT_MAX_LENGTH", 1200)
    monkeypatch.setattr(config, "MEMORY_RECALL_JUDGE_MODEL_GROUP", "judge")

    async def fake_scope(_channel: Any) -> MemoryScope:
        return MemoryScope(allowed_instance_keys=None, preset_id=PRESET_ID)

    monkeypatch.setattr(instance_scope_module, "resolve_memory_scope", fake_scope)
    try:
        yield
    finally:
        recall_prefetch.reset_prefetches()
        reset_narrative_suppression()
        _reset_round_state()


async def _paragraph(pid: int) -> None:
    """替身检索给出的记忆在库里也有一行：用预取结果编译前会按 ID 回库核对"""
    from nekro_agent.models.db_mem_paragraph import CognitiveType, DBMemParagraph, KnowledgeType, OriginKind

    await DBMemParagraph.create(
        id=pid,
        workspace_id=1,
        memory_source="na",
        cognitive_type=CognitiveType.EPISODIC,
        knowledge_type=KnowledgeType.CONVERSATION,
        content=f"记忆内容 {pid}",
        origin_kind=OriginKind.CONSOLIDATION,
    )


@pytest.fixture
async def db() -> Any:
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    for pid in (1, 2, 3):
        await _paragraph(pid)
    try:
        yield
    finally:
        recall_prefetch.reset_prefetches()
        await Tortoise.close_connections()


def _install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    batch: Callable[[], List[RetrievedMemory]] = _default_batch,
    verdicts: Optional[List[int]] = None,
) -> dict[str, Any]:
    """规划、检索、编排与筛选都换成确定的替身，并记下每次调用的入参"""
    state: dict[str, Any] = {
        "plans": [],
        "retrieves": [],
        "judges": [],
        "judge_usage": [],
        "judge_clock": [],
    }
    kept = [0, 1] if verdicts is None else verdicts

    async def fake_plan(messages: List[Any]) -> MemoryRecallPlan:
        texts = [message.content_text for message in messages]
        state["plans"].append(texts)
        focus = texts[-1] if texts else "空"
        return MemoryRecallPlan(
            queries=[MemoryRecallQuerySpec(query_text=focus, focus_text=focus, context_texts=list(reversed(texts)))],
        )

    async def fake_retrieve(workspace_id: int, requests: List[Any], **kwargs: Any) -> List[List[RetrievedMemory]]:
        state["retrieves"].append(
            {
                "workspace_id": workspace_id,
                "limits": [request.limit for request in requests],
                "scope": kwargs.get("scope"),
                "requester": kwargs.get("requester"),
            },
        )
        return [batch() for _ in requests]

    async def fake_compile(
        *,
        recall_query: Any,
        memories: List[RetrievedMemory],
        max_length: int,
        included: Any = None,
    ) -> str:
        del max_length
        if included is not None:
            included.extend((memory.source_type, memory.target_id, len(memory.content)) for memory in memories)
        return f"焦点={recall_query.focus_text}\n" + "\n".join(memory.content for memory in memories)

    async def fake_judge(
        *,
        model_group_name: str,
        conversation: List[str],
        candidates: List[str],
        requester: Any = None,
        chat_key: str = "",
    ) -> Optional[List[int]]:
        state["judges"].append(
            {
                "model_group": model_group_name,
                "conversation": list(conversation),
                "candidates": list(candidates),
                "requester": requester,
                "chat_key": chat_key,
            },
        )
        state["judge_usage"].append(current_usage_context())
        state["judge_clock"].append(stage_clock._current.get())  # noqa: SLF001
        return [index for index in kept if index < len(candidates)]

    async def empty_summary(_channel: Any, _code: str) -> str:
        return ""

    monkeypatch.setattr(history_module, "_build_memory_recall_plan", fake_plan)
    monkeypatch.setattr(retriever_module, "retrieve_memories_batch", fake_retrieve)
    monkeypatch.setattr(retriever_module, "compile_memories_for_context", fake_compile)
    monkeypatch.setattr(judge_module, "judge_candidates", fake_judge)
    monkeypatch.setattr(history_module, "_inject_channel_summary", empty_summary)
    return state


def _spy_memory(monkeypatch: pytest.MonkeyPatch) -> List[dict[str, Any]]:
    """记下每次 `_inject_memory_context` 的入参与返回的记忆块"""
    calls: List[dict[str, Any]] = []
    original = history_module._inject_memory_context  # noqa: SLF001

    async def spy(*args: Any, **kwargs: Any) -> str:
        record: dict[str, Any] = {"kwargs": dict(kwargs)}
        calls.append(record)
        record["result"] = await original(*args, **kwargs)
        return record["result"]

    monkeypatch.setattr(history_module, "_inject_memory_context", spy)
    return calls


async def _render(channel: Any, **kwargs: Any) -> Any:
    return await history_module.render_history_data(
        chat_key=CHAT_KEY,
        db_chat_channel=channel,
        one_time_code=CODE,
        config=config,
        model_group=MODEL_GROUP,
        **kwargs,
    )


async def _baseline(monkeypatch: pytest.MonkeyPatch, channel: Any, calls: List[dict[str, Any]]) -> str:
    """开关关着、状态清空后渲染一次，返回注入的记忆块"""
    monkeypatch.setattr(config, "MEMORY_RECALL_PREFETCH", False)
    _reset_round_state()
    await _render(channel)
    monkeypatch.setattr(config, "MEMORY_RECALL_PREFETCH", True)
    return calls[-1]["result"]


async def _slow_inputs(*_args: Any, **_kwargs: Any) -> Any:
    await asyncio.Event().wait()


@pytest.fixture
def debounce(monkeypatch: pytest.MonkeyPatch) -> Any:
    """真的防抖任务：防抖时长 0.2 秒（宽限 0.1 秒），回合本身不跑；记下每次开跑的预取"""
    from nekro_agent.models.db_adapter_instance import DBAdapterInstance
    from nekro_agent.schemas.chat_message import ChatMessage
    from nekro_agent.services.message_service import message_service
    from nekro_agent.services.ops_agent.triggers import TRIGGER_KIND_HUMAN, RoundTrigger

    async def active(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def no_round(*_args: Any, **_kwargs: Any) -> None:
        return None

    channel_config = SimpleNamespace(AI_DEBOUNCE_WAIT_SECONDS=0.2)

    async def get_channel(**_kwargs: Any) -> Any:
        async def effective() -> Any:
            return channel_config

        return SimpleNamespace(get_effective_config=effective)

    started: List[Any] = []
    real_start = recall_prefetch.start

    def spy_start(chat_key: str, **kwargs: Any) -> Any:
        handle = real_start(chat_key, **kwargs)
        started.append(handle)
        return handle

    monkeypatch.setattr(DBAdapterInstance, "is_chat_key_active", active)
    monkeypatch.setattr(DBChatChannel, "get", get_channel)
    monkeypatch.setattr(type(message_service), "_run_chat_agent_task", no_round)
    monkeypatch.setattr(recall_prefetch, "start", spy_start)
    monkeypatch.setattr(history_module, "load_prefetch_inputs", _slow_inputs)
    message_service.running_tasks.pop(CHAT_KEY, None)
    trigger = RoundTrigger(kind=TRIGGER_KIND_HUMAN, sender_id="10001")

    async def arrive() -> None:
        await message_service.schedule_agent_task(
            message=ChatMessage.create_empty(CHAT_KEY),
            trigger=trigger,
            bypass_channel_quota=True,
        )

    try:
        yield SimpleNamespace(arrive=arrive, started=started)
    finally:
        message_service.pending_messages.pop(CHAT_KEY, None)
        message_service.debounce_timers.pop(CHAT_KEY, None)
        message_service.running_tasks.pop(CHAT_KEY, None)


class TestDebounceStart:
    async def test_messages_within_the_grace_start_only_once(self, debounce: Any) -> None:
        """宽限内连来几条：只重置计时，不发任何请求；最后一条的宽限过完才开跑一次"""
        for _ in range(3):
            await debounce.arrive()
            await asyncio.sleep(0.03)
        assert debounce.started == [], "宽限内一个预取都不开"
        assert recall_prefetch.pending_count() == 0

        await asyncio.sleep(0.3)
        assert len(debounce.started) == 1
        assert debounce.started[0].origin == recall_prefetch.ORIGIN_DEBOUNCE

    async def test_new_message_after_the_grace_cancels_the_old_prefetch(self, debounce: Any) -> None:
        await debounce.arrive()
        await asyncio.sleep(0.15)
        assert len(debounce.started) == 1
        first = debounce.started[0]

        await debounce.arrive()
        await asyncio.sleep(0)
        assert first.task is not None and first.task.cancelled(), "宽限过后的新消息让旧预取当场作废"
        assert recall_prefetch.pending_count() == 0, "新的那个等宽限过完再开"

        await asyncio.sleep(0.15)
        assert len(debounce.started) == 2
        second = debounce.started[1]
        assert second is not first and second.task is not None and not second.task.done()
        assert recall_prefetch.pending_count() == 1, "每个频道最多一个"

    async def test_no_prefetch_while_a_round_is_running(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """已有回合在跑时调度直接返回：那一轮会写新消息，现在开跑注定对不上"""
        from nekro_agent.models.db_adapter_instance import DBAdapterInstance
        from nekro_agent.schemas.chat_message import ChatMessage
        from nekro_agent.services.message_service import message_service
        from nekro_agent.services.ops_agent.triggers import TRIGGER_KIND_HUMAN, RoundTrigger

        async def active(*_args: Any, **_kwargs: Any) -> bool:
            return True

        monkeypatch.setattr(DBAdapterInstance, "is_chat_key_active", active)
        monkeypatch.setattr(history_module, "load_prefetch_inputs", _slow_inputs)
        running = asyncio.get_running_loop().create_task(asyncio.Event().wait())
        message_service.running_tasks[CHAT_KEY] = running
        try:
            await message_service.schedule_agent_task(
                message=ChatMessage.create_empty(CHAT_KEY),
                trigger=RoundTrigger(kind=TRIGGER_KIND_HUMAN, sender_id="10001"),
                bypass_channel_quota=True,
            )
            assert recall_prefetch.pending_count() == 0
        finally:
            running.cancel()
            message_service.running_tasks.pop(CHAT_KEY, None)
            message_service.pending_messages.pop(CHAT_KEY, None)
            message_service.debounce_timers.pop(CHAT_KEY, None)


class TestReuse:
    async def test_round_reuses_the_prefetch_and_judges_once(self, db: None, monkeypatch: pytest.MonkeyPatch) -> None:
        del db
        state = _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)
        await _message(2, send_timestamp=base + 2, sender_id="ub")

        expected = await _baseline(monkeypatch, channel, calls)
        assert "记忆内容 1" in expected and "记忆内容 3" not in expected
        baseline_judge = state["judges"][-1]
        baseline_retrieve = state["retrieves"][-1]
        baseline_usage = state["judge_usage"][-1]
        _reset_round_state()
        for key in ("plans", "retrieves", "judges", "judge_usage", "judge_clock"):
            state[key].clear()

        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=channel)
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.task})
        assert len(state["judges"]) == 1, "预取时已经问过一次"

        clock = stage_clock.start()
        try:
            await _render(channel)
        finally:
            stage_clock.stop()

        assert calls[-1]["result"] == expected, "注入的记忆块与不预取时逐字相同"
        assert len(state["plans"]) == 1
        assert len(state["retrieves"]) == 1
        assert len(state["judges"]) == 1, "正式一轮直接用预取的筛选结论，不再问第二次"
        assert calls[-1]["kwargs"]["prefetch"] is handle
        assert recall_prefetch.pending_count() == 0, "取走后不留在表里"
        summary = clock.summary()
        assert "记忆（预取，等了" in summary, "再短也要写进日志"
        assert "；组装时开跑，预取共 " in summary, "写明结果出自哪一次预取、预取一共跑了多久"
        assert "记忆筛选" not in summary and "记忆规划" not in summary

        # 用量归属：发起方、chat_key、归属上下文与不预取时相同；计时器不串进后台任务
        assert state["judges"][0]["requester"] == baseline_judge["requester"] == ("onebot_v11", "prefetch")
        assert state["judges"][0]["chat_key"] == baseline_judge["chat_key"] == CHAT_KEY
        assert state["judges"][0]["candidates"] == baseline_judge["candidates"]
        assert state["judges"][0]["conversation"] == baseline_judge["conversation"]
        assert state["judge_usage"][0] == baseline_usage
        assert state["judge_clock"] == [None]
        assert state["retrieves"][0] == baseline_retrieve

    async def test_cooldown_stays_in_the_round_and_the_estimate_is_reused(
        self,
        db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """冷却由正式一轮用本轮令牌做；预取按下一轮预估的候选池相同时复用结论"""
        del db
        monkeypatch.setattr(config, "MEMORY_RECALL_COOLDOWN_ROUNDS", 3)
        state = _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)

        def seed_cooldown() -> None:
            mark_injected((CHAT_KEY, PRESET_ID), "earlier-round", [_memory(1, 0.9)])

        monkeypatch.setattr(config, "MEMORY_RECALL_PREFETCH", False)
        _reset_round_state()
        seed_cooldown()
        await _render(channel)
        expected = calls[-1]["result"]
        monkeypatch.setattr(config, "MEMORY_RECALL_PREFETCH", True)
        assert "记忆内容 1" not in expected, "被冷却的不进提示词"
        assert state["judges"][-1]["candidates"] == ["记忆内容 2", "记忆内容 3"]

        _reset_round_state()
        seed_cooldown()
        state["judges"].clear()
        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=channel)
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.task})
        await _render(channel)

        assert calls[-1]["result"] == expected
        assert len(state["judges"]) == 1
        assert state["judges"][0]["candidates"] == ["记忆内容 2", "记忆内容 3"]

    async def test_cooldown_changed_after_prefetch_asks_again(self, db: None, monkeypatch: pytest.MonkeyPatch) -> None:
        """预估的候选池与正式一轮不同（中间别的轮次改了冷却）：当场再问，结果仍与不预取时相同"""
        del db
        monkeypatch.setattr(config, "MEMORY_RECALL_COOLDOWN_ROUNDS", 3)
        state = _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)

        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=channel)
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.task})
        mark_injected((CHAT_KEY, PRESET_ID), "other-round", [_memory(2, 0.8)])
        await _render(channel)
        prefetched_result = calls[-1]["result"]
        assert len(state["judges"]) == 2
        assert state["judges"][1]["candidates"] == ["记忆内容 1", "记忆内容 3"]

        monkeypatch.setattr(config, "MEMORY_RECALL_PREFETCH", False)
        _reset_round_state()
        mark_injected((CHAT_KEY, PRESET_ID), "other-round", [_memory(2, 0.8)])
        await _render(channel)
        assert calls[-1]["result"] == prefetched_result


class TestDiscard:
    async def test_mismatched_messages_discard_and_recompute(self, db: None, monkeypatch: pytest.MonkeyPatch) -> None:
        del db
        state = _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)

        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE, channel=channel)
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.task})
        # 预取之后群里又有人说话（没有触发调度）：这一轮读到的消息与预取时不同
        await _message(2, send_timestamp=base + 2, sender_id="ub", text="后来的一句")

        clock = stage_clock.start()
        try:
            await _render(channel)
        finally:
            stage_clock.stop()
        assert "记忆（预取作废：消息与本轮不一致，等了" in clock.summary(), "丢弃写进分段日志"
        prefetched = calls[-1]["result"]
        assert len(state["plans"]) == 2, "对不上就当场重新规划"
        assert state["plans"][-1] == ["消息 1", "后来的一句"]
        assert len(state["judges"]) == 2
        assert "焦点=后来的一句" in prefetched

        expected = await _baseline(monkeypatch, channel, calls)
        assert prefetched == expected

    async def test_settings_change_discards_without_waiting_for_the_prefetch(
        self,
        db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """防抖与开回合之间记忆设置变了：签名在规划之前就发布，对不上立刻取消，不白等预取的筛选"""
        del db
        state = _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        judge_delay = 0.5
        fast_judge = judge_module.judge_candidates

        async def slow_judge(**kwargs: Any) -> Optional[List[int]]:
            await asyncio.sleep(judge_delay)
            return await fast_judge(**kwargs)

        monkeypatch.setattr(judge_module, "judge_candidates", slow_judge)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)

        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE, channel=channel)
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.signature})
        # 这一项设置（条数上限）变了：预取的签名与正式一轮的对不上
        monkeypatch.setattr(config, "MEMORY_CONTEXT_MAX_ITEMS", 2)

        clock = stage_clock.start()
        started = time.perf_counter()
        try:
            await _render(channel)
        finally:
            stage_clock.stop()
        elapsed = time.perf_counter() - started
        summary = clock.summary()

        assert handle.task.cancelled(), "对不上就取消预取，它的筛选不再跑完"
        assert len(state["judges"]) == 1, "只有正式一轮自己问了一次"
        assert elapsed < 2 * judge_delay - 0.1, f"不再串行等两跳筛选: elapsed={elapsed:.2f}"
        assert "记忆（预取作废：设置与本轮不一致，等了" in summary
        assert handle.discard_reason == recall_prefetch.DISCARD_SETTINGS

        expected = await _baseline(monkeypatch, channel, calls)
        assert calls[-2]["result"] == expected

    async def test_prefetch_failure_falls_back(self, db: None, monkeypatch: pytest.MonkeyPatch) -> None:
        del db
        state = _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)
        expected = await _baseline(monkeypatch, channel, calls)
        _reset_round_state()
        state["judges"].clear()

        async def broken(_inputs: Any) -> Any:
            raise RuntimeError("预取炸了")

        monkeypatch.setattr(history_module, "compute_prefetch", broken)
        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=channel)
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.task})
        assert handle.failed()

        clock = stage_clock.start()
        try:
            await _render(channel)
        finally:
            stage_clock.stop()
        assert calls[-1]["result"] == expected
        assert len(state["judges"]) == 1, "预取失败按没有预取处理，当场问一次"
        assert "记忆（预取作废：预取失败，等了" in clock.summary()

    async def test_failure_while_reading_inputs_falls_back(self, db: None, monkeypatch: pytest.MonkeyPatch) -> None:
        del db
        _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)
        expected = await _baseline(monkeypatch, channel, calls)
        _reset_round_state()

        async def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("读不到")

        monkeypatch.setattr(history_module, "load_prefetch_inputs", broken)
        recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=channel)
        await _render(channel)
        assert calls[-1]["result"] == expected

    async def test_round_start_adopts_a_matching_debounce_prefetch(
        self,
        db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """正式一轮开跑时消息没变：接着等防抖时那一个，不再重算"""
        del db
        state = _install(monkeypatch)
        _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)

        debounce = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE, channel=channel)
        round_handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=channel)
        assert debounce is not None and round_handle is not None and round_handle.task is not None
        await asyncio.wait({round_handle.task})

        assert debounce.task is not None and not debounce.task.cancelled()
        assert len(state["plans"]) == 1 and len(state["judges"]) == 1, "只算了一次"
        assert round_handle.result_origin == recall_prefetch.ORIGIN_DEBOUNCE
        assert round_handle.result_seconds == debounce.result_seconds is not None
        clock = stage_clock.start()
        try:
            await _render(channel)
        finally:
            stage_clock.stop()
        assert len(state["judges"]) == 1
        assert "；防抖时开跑，预取共 " in clock.summary(), "日志里看得出沿用的是防抖时那一份"

    async def test_round_start_replaces_a_stale_debounce_prefetch(
        self,
        db: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """防抖之后又来了没触发调度的消息：正式一轮开跑时取消旧的、自己算"""
        del db
        state = _install(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)
        debounce = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE, channel=channel)
        assert debounce is not None and debounce.task is not None
        await asyncio.wait({debounce.fingerprint})
        await _message(2, send_timestamp=base + 2, text="新的一句")

        round_handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=channel)
        assert round_handle is not None and round_handle.task is not None
        await asyncio.wait({round_handle.task})
        assert state["plans"][-1] == ["消息 1", "新的一句"]
        assert debounce.task.done()


class TestNotPrefetched:
    async def test_switch_off_starts_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config, "MEMORY_RECALL_PREFETCH", False)
        assert recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE) is None
        assert recall_prefetch.pending_count() == 0
        assert recall_prefetch.take(CHAT_KEY) is None

    async def test_memory_system_off_starts_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config, "MEMORY_ENABLE_SYSTEM", False)
        assert recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND) is None

    async def test_switch_off_keeps_the_old_call_shape(self, db: None, monkeypatch: pytest.MonkeyPatch) -> None:
        del db
        monkeypatch.setattr(config, "MEMORY_RECALL_PREFETCH", False)
        state = _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        await _message(1, send_timestamp=base + 1)
        await _render(_stub_channel(base))
        assert "prefetch" not in calls[-1]["kwargs"], "关掉时调用形状与改造前逐字相同"
        assert len(state["judges"]) == 1

    async def test_suppressed_channel_does_no_planning(self, db: None, monkeypatch: pytest.MonkeyPatch) -> None:
        del db
        state = _install(monkeypatch)
        base = int(time.time())
        await _message(1, send_timestamp=base + 1)
        suppress_narrative(CHAT_KEY)

        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=_stub_channel(base))
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.task})
        assert handle.task.result() is None
        assert state["plans"] == [] and state["retrieves"] == [] and state["judges"] == []

    async def test_channel_without_memory_does_no_planning(self, db: None, monkeypatch: pytest.MonkeyPatch) -> None:
        del db
        monkeypatch.setattr(config, "MEMORY_ENABLE_FOR_CHAT", False)
        state = _install(monkeypatch)
        base = int(time.time())
        await _message(1, send_timestamp=base + 1)
        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=_stub_channel(base))
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.task})
        assert handle.task.result() is None
        assert state["plans"] == []

    @pytest.mark.parametrize(
        "render_kwargs",
        [
            pytest.param({"dry_run": True}, id="dry_run"),
            pytest.param({"incremental": True, "inject_worldbook": False}, id="incremental"),
            pytest.param({"max_messages": 1}, id="lean"),
        ],
    )
    async def test_preview_incremental_and_lean_do_not_take(
        self,
        db: None,
        monkeypatch: pytest.MonkeyPatch,
        render_kwargs: dict[str, Any],
    ) -> None:
        del db
        _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        monkeypatch.setattr(history_module, "load_prefetch_inputs", _slow_inputs)
        base = int(time.time())
        await _message(1, send_timestamp=base + 1)
        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE)

        await _render(_stub_channel(base), **render_kwargs)

        assert recall_prefetch._handles.get(CHAT_KEY) is handle, "这几种渲染不取用预取"  # noqa: SLF001
        assert all("prefetch" not in call["kwargs"] for call in calls)

    @pytest.mark.parametrize(
        ("dry_run", "lean_history", "expect_start"),
        [(False, 0, True), (True, 0, False), (False, 2, False)],
    )
    async def test_build_round_prompt_starts_only_for_real_first_renders(
        self,
        monkeypatch: pytest.MonkeyPatch,
        dry_run: bool,
        lean_history: int,
        expect_start: bool,
    ) -> None:
        monkeypatch.setattr(history_module, "load_prefetch_inputs", _slow_inputs)
        seen: List[Any] = []

        async def fake_build(**_kwargs: Any) -> Any:
            seen.append(recall_prefetch._handles.get(CHAT_KEY))  # noqa: SLF001
            return SimpleNamespace()

        monkeypatch.setattr(round_prompt_module, "_build_round_prompt", fake_build)
        await round_prompt_module.build_round_prompt(
            chat_key=CHAT_KEY,
            db_chat_channel=SimpleNamespace(chat_key=CHAT_KEY),  # type: ignore[arg-type]
            ctx=SimpleNamespace(),  # type: ignore[arg-type]
            one_time_code=f"{CODE}-{dry_run}-{lean_history}",
            trigger_message=None,
            dry_run=dry_run,
            lean_history=lean_history,
        )

        if expect_start:
            assert seen[0] is not None and seen[0].origin == recall_prefetch.ORIGIN_ROUND
            await asyncio.sleep(0)
            assert seen[0].task.cancelled(), "组装收尾时没被取走的预取要取消"
        else:
            assert seen == [None]
        assert recall_prefetch.pending_count() == 0


CAMEO_PRESET_ID = 22


def _cameo_speaker() -> Any:
    from nekro_agent.services import persona_stage

    return persona_stage.StageSpeaker(
        chat_key=CHAT_KEY,
        role=persona_stage.ROLE_CAMEO,
        preset_id=CAMEO_PRESET_ID,
        name="客串",
        preset=SimpleNamespace(id=CAMEO_PRESET_ID, name="客串"),
        reason=persona_stage.REASON_NAMED,
        lead_preset_id=PRESET_ID,
        lead_name="主演",
        cast=(),
        max_rounds=3,
        max_seconds=600,
    )


@pytest.fixture
def cameo_round(monkeypatch: pytest.MonkeyPatch) -> Any:
    """这一轮（令牌 CODE）是客串在说话；记忆分区按传进来的人设给"""
    from nekro_agent.services import persona_stage

    async def scope_for(_channel: Any, *, preset_id: Optional[int] = None) -> MemoryScope:
        return MemoryScope(allowed_instance_keys=None, preset_id=preset_id if preset_id is not None else PRESET_ID)

    monkeypatch.setattr(instance_scope_module, "resolve_memory_scope", scope_for)
    monkeypatch.setattr(config, "PERSONA_CAMEO_ENABLED", True)
    persona_stage.reset_stage()
    persona_stage._round_speakers[CODE] = _cameo_speaker()  # noqa: SLF001
    try:
        yield
    finally:
        persona_stage.reset_stage()


class TestCameoRound:
    async def test_cameo_round_does_not_wait_for_the_leads_prefetch(
        self,
        db: None,
        monkeypatch: pytest.MonkeyPatch,
        cameo_round: None,
    ) -> None:
        """登记着的预取按主演分区算、还没算完：客串轮不等它，当场取消，按客串分区只筛一次"""
        del db, cameo_round
        state = _install(monkeypatch)
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)
        monkeypatch.setattr(history_module, "load_prefetch_inputs", _slow_inputs)
        lead_prefetch = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE, channel=channel)
        assert lead_prefetch is not None and lead_prefetch.task is not None

        await asyncio.wait_for(_render(channel), timeout=5)
        await asyncio.sleep(0)

        assert lead_prefetch.task.cancelled(), "客串轮当场取消主演分区的预取"
        assert recall_prefetch.pending_count() == 0
        assert "prefetch" not in calls[-1]["kwargs"]
        assert calls[-1]["kwargs"]["memory_preset_id"] == CAMEO_PRESET_ID
        assert len(state["judges"]) == 1, "筛选只调一次"
        assert [item["scope"].preset_id for item in state["retrieves"]] == [CAMEO_PRESET_ID], "按客串分区检索"

    async def test_build_round_prompt_cancels_the_debounce_prefetch_for_a_cameo(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(history_module, "load_prefetch_inputs", _slow_inputs)
        debounce = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE)
        assert debounce is not None and debounce.task is not None
        seen: List[Any] = []

        async def fake_build(**_kwargs: Any) -> Any:
            seen.append(recall_prefetch._handles.get(CHAT_KEY))  # noqa: SLF001
            return SimpleNamespace()

        monkeypatch.setattr(round_prompt_module, "_build_round_prompt", fake_build)
        await round_prompt_module.build_round_prompt(
            chat_key=CHAT_KEY,
            db_chat_channel=SimpleNamespace(chat_key=CHAT_KEY),  # type: ignore[arg-type]
            ctx=SimpleNamespace(),  # type: ignore[arg-type]
            one_time_code=CODE,
            trigger_message=None,
            speaker=_cameo_speaker(),
        )
        await asyncio.sleep(0)

        assert seen == [None], "组装一开始就取消，不开新的"
        assert debounce.task.cancelled()
        assert recall_prefetch.pending_count() == 0


class TestPrefetchedMemoriesAreRechecked:
    async def test_deleted_or_inactivated_after_the_prefetch_are_dropped(
        self, db: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """预取检索之后、编译之前被删除（行没了）或隔离 / 软删（失活）的记忆不注入"""
        from nekro_agent.models.db_mem_paragraph import DBMemParagraph

        del db
        state = _install(monkeypatch, verdicts=[0, 1, 2])
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)

        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=channel)
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.task})
        await DBMemParagraph.filter(id=1).delete()
        await DBMemParagraph.filter(id=2).update(is_inactive=True)

        await _render(channel)

        result = calls[-1]["result"]
        assert calls[-1]["kwargs"]["prefetch"] is handle
        assert "记忆内容 3" in result
        assert "记忆内容 1" not in result and "记忆内容 2" not in result
        assert len(state["judges"]) == 1, "回库核对不重新筛选"

    @pytest.mark.parametrize("judging", [False, True], ids=["similarity", "model_filter"])
    async def test_deleted_slot_is_backfilled_like_without_prefetch(
        self,
        db: None,
        monkeypatch: pytest.MonkeyPatch,
        judging: bool,
    ) -> None:
        """预取之后删掉排第一的那条：后面的候选顶上来，注入的与同一时刻不预取时逐字相同"""
        from nekro_agent.models.db_mem_paragraph import DBMemParagraph

        del db
        if not judging:
            monkeypatch.setattr(config, "MEMORY_RECALL_JUDGE_MODEL_GROUP", "")
        monkeypatch.setattr(config, "MEMORY_CONTEXT_MAX_ITEMS", 2)
        state = _install(monkeypatch, verdicts=[0, 1, 2])

        async def live_retrieve(workspace_id: int, requests: List[Any], **_kwargs: Any) -> List[List[RetrievedMemory]]:
            # 与真实检索出口一样：已删 / 失活的不出
            del workspace_id
            live = set(await DBMemParagraph.filter(id__in=[1, 2, 3], is_inactive=False).values_list("id", flat=True))
            return [[memory for memory in _default_batch() if memory.target_id in live] for _ in requests]

        monkeypatch.setattr(retriever_module, "retrieve_memories_batch", live_retrieve)
        calls = _spy_memory(monkeypatch)
        base = int(time.time())
        channel = _stub_channel(base)
        await _message(1, send_timestamp=base + 1)

        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_ROUND, channel=channel)
        assert handle is not None and handle.task is not None
        await asyncio.wait({handle.task})
        judges_after_prefetch = len(state["judges"])
        await DBMemParagraph.filter(id=1).delete()

        await _render(channel)
        with_prefetch = calls[-1]["result"]
        assert calls[-1]["kwargs"]["prefetch"] is handle
        assert len(state["judges"]) == judges_after_prefetch, "只剔掉了已删的：预取时的筛选结论照用，不再问"

        without_prefetch = await _baseline(monkeypatch, channel, calls)
        assert "记忆内容 1" not in with_prefetch
        assert "记忆内容 2" in with_prefetch and "记忆内容 3" in with_prefetch, "空出来的名额由第 3 条补上"
        assert with_prefetch == without_prefetch

    async def test_every_live_memory_survives_the_recheck(self, db: None) -> None:
        from nekro_agent.models.db_mem_paragraph import DBMemParagraph
        from nekro_agent.services.memory.retriever import filter_live_memories

        del db
        await DBMemParagraph.filter(id=3).update(is_inactive=True)
        memories = [_memory(2, 0.9), _memory(1, 0.8), _memory(3, 0.7), _memory(4, 0.6)]
        unknown = _memory(5, 0.5)
        unknown.source_type = "mystery"

        kept = await filter_live_memories([*memories, unknown])

        assert [memory.target_id for memory in kept] == [2, 1], "顺序不变，只留还在且没失活的"
        assert await filter_live_memories([]) == []


class TestCancellation:
    async def test_channel_reset_cancels_the_prefetch(self, db: None, monkeypatch: pytest.MonkeyPatch) -> None:
        del db
        from nekro_agent.schemas.agent_ctx import AgentCtx
        from nekro_agent.services.plugin.collector import plugin_collector

        async def noop(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(plugin_collector, "chat_channel_on_reset", noop)
        monkeypatch.setattr(AgentCtx, "create_by_chat_key", staticmethod(noop))
        monkeypatch.setattr(history_module, "load_prefetch_inputs", _slow_inputs)
        channel = await DBChatChannel.create(
            adapter_key="onebot_v11",
            instance_key="prefetch",
            channel_id="group_41",
            chat_key=CHAT_KEY,
            channel_type="group",
            channel_name="测试",
            data=json.dumps({}),
            is_active=True,
            observe_mode=False,
        )
        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE)
        assert handle is not None and handle.task is not None

        await channel.reset_channel()
        await asyncio.sleep(0)

        assert handle.task.cancelled()
        assert recall_prefetch.pending_count() == 0

    async def test_shutdown_cancels_everything(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(history_module, "load_prefetch_inputs", _slow_inputs)
        handles = [
            recall_prefetch.start(f"{CHAT_KEY}-{index}", origin=recall_prefetch.ORIGIN_DEBOUNCE) for index in range(3)
        ]
        recall_prefetch.cancel_all()
        await asyncio.sleep(0)
        assert all(handle is not None and handle.task is not None and handle.task.cancelled() for handle in handles)
        assert recall_prefetch.pending_count() == 0

    async def test_round_end_cancels_the_channel_prefetch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(history_module, "load_prefetch_inputs", _slow_inputs)
        handle = recall_prefetch.start(CHAT_KEY, origin=recall_prefetch.ORIGIN_DEBOUNCE)
        assert handle is not None and handle.task is not None
        recall_prefetch.cancel(CHAT_KEY)
        await asyncio.sleep(0)
        assert handle.task.cancelled()
        waited = await recall_prefetch.wait_result(handle, ())
        assert waited is None, "等一个被取消的预取不会挂住，按没有预取处理"


def test_stage_clock_always_shows_the_prefetch_segment() -> None:
    clock = stage_clock.StageClock()
    clock.mark("记忆（预取，等了 0.00s）", always_show=True)
    clock.mark("很快的一段")
    summary = clock.summary()
    assert "记忆（预取，等了 0.00s）" in summary
    assert "很快的一段" not in summary
