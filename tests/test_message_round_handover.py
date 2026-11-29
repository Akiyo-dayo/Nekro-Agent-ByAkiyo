"""同一频道的回合必须串行：回合交接一步完成，交接期间到的消息只排队

一轮结束时要先把频道交给排队的消息（或让出登记），再去做取消处理表情这种要等网络的收尾。
以前顺序反过来：先删登记、再 await 收尾、最后才登记下一轮，空档里来的消息看到「没有在跑的回合」
就自己开防抖，同一频道于是两轮并发；先结束的那一轮还会删掉后开那一轮的登记。

「处理结束」广播则要排在交接之前：交接后下一轮可能先广播「处理开始」，上一轮的结束广播晚到会把它删掉。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import DBChatChannel
from nekro_agent.schemas.chat_message import ChatMessage
from nekro_agent.services.agent import round_trigger_accounts as rta
from nekro_agent.services.memory import recall_prefetch
from nekro_agent.services.ops_agent.triggers import TRIGGER_KIND_HUMAN, RoundTrigger

CHAT_KEY = "onebot_v11-handover-group_9"


def _msg(mid: str) -> ChatMessage:
    message = ChatMessage.create_empty(CHAT_KEY)
    return message.model_copy(update={"message_id": mid, "content_text": f"msg {mid}"})


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Any:
    from nekro_agent.adapters.utils import adapter_utils
    from nekro_agent.services import message_service as ms_module
    from nekro_agent.services.agent import run_agent as run_agent_module

    service = ms_module.MessageService()

    async def yes(*_a: Any, **_k: Any) -> bool:
        return True

    async def no(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(DBAdapterInstance, "is_chat_key_active", yes)
    monkeypatch.setattr(ms_module, "is_chat_key_marked_bot_not_in_group", no)

    channel_config = SimpleNamespace(
        AI_DEBOUNCE_WAIT_SECONDS=0.05,
        AI_GENERATE_TIMEOUT=30,
        AI_SCRIPT_MAX_RETRY_TIMES=1,
        SESSION_ENABLE_FAILED_LLM_FEEDBACK=False,
        SESSION_FAILED_FEEDBACK_COOLDOWN_SECONDS=0,
    )

    async def effective() -> Any:
        return channel_config

    async def preset() -> Any:
        return SimpleNamespace(id=1, name="主演")

    channel = SimpleNamespace(
        chat_key=CHAT_KEY,
        get_effective_config=effective,
        get_preset=preset,
        channel_name="g",
        channel_type="group",
    )

    async def get_channel(**_k: Any) -> Any:
        return channel

    monkeypatch.setattr(DBChatChannel, "get", get_channel)
    monkeypatch.setattr(DBChatChannel, "get_channel", get_channel)

    reaction_gate = asyncio.Event()

    class FakeAdapter:
        config = SimpleNamespace(SESSION_PROCESSING_WITH_EMOJI=True)

        async def set_message_reaction(self, _mid: str, on: bool, _ck: str) -> bool:
            if not on:
                # 取消表情要和协议端往返一次：卡住它，模拟收尾时的网络等待
                await reaction_gate.wait()
            return True

    async def get_adapter(_ck: str) -> Any:
        return FakeAdapter()

    monkeypatch.setattr(adapter_utils, "get_adapter_for_chat", get_adapter)

    active: List[str] = []
    ran: List[str] = []
    peak = [0]
    gates: Dict[str, asyncio.Event] = {"m1": asyncio.Event()}

    async def fake_run_agent(chat_key: str, chat_message: Any = None, ctx: Any = None) -> None:
        del chat_key, ctx
        mid = chat_message.message_id if chat_message else "?"
        active.append(mid)
        ran.append(mid)
        peak[0] = max(peak[0], len(active))
        try:
            if mid in gates:
                await gates[mid].wait()
            else:
                await asyncio.sleep(0.1)
        finally:
            active.remove(mid)

    monkeypatch.setattr(run_agent_module, "run_agent", fake_run_agent)
    trigger = RoundTrigger(kind=TRIGGER_KIND_HUMAN, sender_id="A")

    async def arrive(mid: str) -> None:
        await service.schedule_agent_task(message=_msg(mid), trigger=trigger, bypass_channel_quota=True)

    yield SimpleNamespace(
        service=service,
        arrive=arrive,
        active=active,
        ran=ran,
        peak=peak,
        gates=gates,
        reaction_gate=reaction_gate,
    )
    reaction_gate.set()
    for gate in gates.values():
        gate.set()
    recall_prefetch.reset_prefetches()
    if hasattr(rta, "reset_round_triggers"):
        rta.reset_round_triggers()


async def _settle(service: Any, timeout: float = 2.0) -> None:
    """等频道里所有回合跑完、排队清空"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        task = service.running_tasks.get(CHAT_KEY)
        if (task is None or task.done()) and CHAT_KEY not in service.pending_messages:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("频道里的回合没在时限内跑完")


async def test_message_arriving_during_handover_only_queues(env: Any) -> None:
    await env.arrive("m1")
    await asyncio.sleep(0.12)
    assert env.active == ["m1"]
    # 第 1 轮跑着时 B 发了一条：排队
    await env.arrive("m2")
    # 第 1 轮结束，卡在收尾的取消表情上
    env.gates["m1"].set()
    await asyncio.sleep(0.02)
    # 交接已经一步完成：槽位里是排队消息那一轮，没有空档
    holder = env.service.running_tasks.get(CHAT_KEY)
    assert holder is not None and not holder.done()
    # 收尾空档里 C 又来一条：只排队，不另开一轮
    await env.arrive("m3")
    await asyncio.sleep(0.15)
    env.reaction_gate.set()
    await _settle(env.service)

    assert env.peak[0] == 1, f"同一频道出现了 {env.peak[0]} 轮并发"
    # 排队的 m2 与收尾空档里来的 m3 都被处理到了，按先后串行
    assert env.ran == ["m1", "m2", "m3"]


async def test_debounce_does_not_start_a_round_while_one_is_running(env: Any) -> None:
    """兜底：防抖到点时已有活着的回合，消息留给那一轮收尾时接手"""
    blocker = asyncio.create_task(asyncio.Event().wait())
    try:
        # 防抖开始时频道空闲……
        await env.arrive("m1")
        # ……防抖期间别处登记了一个在跑的回合
        env.service.running_tasks[CHAT_KEY] = blocker
        await asyncio.sleep(0.15)
        assert env.ran == [], "已有回合在跑时，防抖到点不能另开一轮"
        assert env.service.pending_messages[CHAT_KEY].message_id == "m1"
    finally:
        blocker.cancel()
        env.service.running_tasks.pop(CHAT_KEY, None)
        env.service.pending_messages.pop(CHAT_KEY, None)
        env.service.debounce_timers.pop(CHAT_KEY, None)


async def test_finishing_round_does_not_drop_someone_elses_registration(env: Any) -> None:
    """被 `cancel_agent_task` 让出后槽位已经是别的回合：先结束的这一轮不删它、不抢它的排队消息"""
    await env.arrive("m1")
    await asyncio.sleep(0.12)
    assert env.active == ["m1"]
    first = env.service.running_tasks[CHAT_KEY]

    other = asyncio.create_task(asyncio.Event().wait())
    try:
        env.service.running_tasks[CHAT_KEY] = other
        env.service.pending_messages[CHAT_KEY] = _msg("m9")
        env.gates["m1"].set()
        env.reaction_gate.set()
        await asyncio.wait_for(first, timeout=1.0)

        assert env.service.running_tasks.get(CHAT_KEY) is other
        assert env.service.pending_messages[CHAT_KEY].message_id == "m9"
        assert env.ran == ["m1"]
    finally:
        other.cancel()
        env.service.running_tasks.pop(CHAT_KEY, None)
        env.service.pending_messages.pop(CHAT_KEY, None)


async def test_previous_round_end_broadcast_does_not_clear_the_next_round(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """交接后下一轮先开跑：上一轮的「处理结束」广播不能晚到、盖掉下一轮的「处理开始」

    快照与前端都按 chat_key 收到 active=False 就删条目，不比对 started_at。所以上一轮的两条结束广播
    要在交接之前发完，取消表情（要等协议端）才放到交接之后。
    """
    from nekro_agent.services import system_broadcast
    from nekro_agent.services.agent import run_agent as run_agent_module
    from nekro_agent.services.system_broadcast import AgentRuntimeStatusEvent

    inner = run_agent_module.run_agent

    async def with_runtime_status(chat_key: str, chat_message: Any = None, ctx: Any = None) -> None:
        # 真的 run_agent 每个阶段都广播一次运行状态
        await system_broadcast.publish_system_event(AgentRuntimeStatusEvent(chat_key=chat_key, active=True))
        await inner(chat_key=chat_key, chat_message=chat_message, ctx=ctx)

    monkeypatch.setattr(run_agent_module, "run_agent", with_runtime_status)

    events: List[Any] = []
    real_publish = system_broadcast.publish_system_event

    async def record(event: Any) -> None:
        if getattr(event, "chat_key", None) == CHAT_KEY:
            events.append(event)
        await real_publish(event)

    monkeypatch.setattr(system_broadcast, "publish_system_event", record)
    env.gates["m2"] = asyncio.Event()
    try:
        await env.arrive("m1")
        await asyncio.sleep(0.12)
        await env.arrive("m2")
        env.gates["m1"].set()  # 第 1 轮跑完，卡在取消表情（协议端往返）上
        await asyncio.sleep(0.05)
        assert env.active == ["m2"]
        env.reaction_gate.set()  # 第 1 轮的收尾全部做完
        await asyncio.sleep(0.02)
        assert env.active == ["m2"]

        snapshot = system_broadcast.get_state_snapshot()
        assert CHAT_KEY in snapshot.get("agent_active", {}), "第 2 轮还在跑，快照里不能没有它"
        assert CHAT_KEY in snapshot.get("agent_runtime_status", {})
        started = [e.started_at for e in events if type(e).__name__ == "AgentActiveEvent" and e.active]
        assert snapshot["agent_active"][CHAT_KEY]["started_at"] == started[-1]
        # 第 1 轮的两条结束广播都排在第 2 轮开始之前
        assert [(type(e).__name__, e.active) for e in events] == [
            ("AgentActiveEvent", True),
            ("AgentRuntimeStatusEvent", True),
            ("AgentActiveEvent", False),
            ("AgentRuntimeStatusEvent", False),
            ("AgentActiveEvent", True),
            ("AgentRuntimeStatusEvent", True),
        ]
    finally:
        env.gates["m2"].set()
        await _settle(env.service)
        for domain in ("agent_active", "agent_runtime_status"):
            system_broadcast._state_store.get(domain, {}).pop(CHAT_KEY, None)  # noqa: SLF001


async def test_handover_still_happens_when_the_end_broadcast_is_cancelled(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """结束广播排在交接之前；广播途中这一轮被取消，排队的消息照样交给下一轮，不会丢"""
    from nekro_agent.services import system_broadcast

    hold = asyncio.Event()
    stuck = asyncio.Event()
    real_publish = system_broadcast.publish_system_event

    async def slow_end(event: Any) -> None:
        if type(event).__name__ == "AgentActiveEvent" and not event.active and not hold.is_set():
            await stuck.wait()  # 卡在结束广播上，等着被取消
        await real_publish(event)

    monkeypatch.setattr(system_broadcast, "publish_system_event", slow_end)
    try:
        await env.arrive("m1")
        await asyncio.sleep(0.12)
        first = env.service.running_tasks[CHAT_KEY]
        await env.arrive("m2")
        env.gates["m1"].set()
        await asyncio.sleep(0.02)
        assert env.service.running_tasks[CHAT_KEY] is first, "广播没发完前槽位还是第 1 轮的"
        hold.set()
        first.cancel()
        await asyncio.sleep(0.02)
        assert first.done()
        holder = env.service.running_tasks.get(CHAT_KEY)
        assert holder is not None and holder is not first
        env.reaction_gate.set()
        await _settle(env.service)
        assert env.ran == ["m1", "m2"]
    finally:
        hold.set()
        stuck.set()
        env.reaction_gate.set()
        await _settle(env.service)
        for domain in ("agent_active", "agent_runtime_status"):
            system_broadcast._state_store.get(domain, {}).pop(CHAT_KEY, None)  # noqa: SLF001


async def test_idle_finish_releases_the_slot(env: Any) -> None:
    await env.arrive("m1")
    await asyncio.sleep(0.12)
    env.gates["m1"].set()
    env.reaction_gate.set()
    await _settle(env.service)

    assert CHAT_KEY not in env.service.running_tasks
    assert env.ran == ["m1"]
