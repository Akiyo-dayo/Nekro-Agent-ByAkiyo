"""推送开回合之前也要判插件在频道是否生效

到点触发的一次性提醒、插件自己的 `push_*` 都已经先判「插件在这个频道是否生效」。
这里钉两条曾经漏判的出口：

1. 重启后在宽限期内补发的一次性提醒：timer 插件在该频道已被关掉（后台按频道关，
   或频道管理员在聊天里关）时同样跳过，不推送、不开一轮；补发过 / 跳过的条目都要从
   持久化文件里去掉，宽限期内再重启一次不会再补发一次。
2. 插件异步任务句柄的 `AsyncTaskHandle.notify_agent`：任务跑到一半插件在频道被关掉，
   或频道已被标成 Bot 不在群，结果不投递、不开一轮，返回 False。
"""

import importlib
import json
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
from tortoise import Tortoise

from nekro_agent.core.config import config as core_config
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import (
    CHANNEL_DATA_BOT_MEMBERSHIP_KEY,
    BotMembershipSource,
    BotMembershipStatus,
    DBChatChannel,
)
from nekro_agent.schemas.chat_message import ChatType
from nekro_agent.services.message_service import message_service
from nekro_agent.services.plugin import scope as scope_mod
from nekro_agent.services.plugin.base import NekroPlugin
from nekro_agent.services.plugin.scope import OverrideScope, set_scope_override
from nekro_agent.services.plugin.task import AsyncTaskHandle
from nekro_agent.services.timer.constants import TIMER_PLUGIN_KEY
from nekro_agent.tools.untrusted_content import UntrustedToolResult

# 包 `nekro_agent.services.timer` 把同名实例导到了包属性上：按模块名取模块对象
timer_module = importlib.import_module("nekro_agent.services.timer.timer_service")

ADAPTER = "onebot_v11"
INSTANCE = "inst1"
CHAT = f"{ADAPTER}-{INSTANCE}-group_1"
OTHER_CHAT = f"{ADAPTER}-{INSTANCE}-group_2"


@pytest.fixture
async def db():
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["nekro_agent.models"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.fixture
def scope_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """插件作用域覆盖文件改道到临时目录，避免写进开发机的真实数据目录"""
    data_dir = tmp_path / "plugin_data"
    monkeypatch.setattr(scope_mod, "PLUGIN_DATA_DIR", data_dir)
    monkeypatch.setattr(scope_mod, "SCOPE_OVERRIDE_DIR", data_dir / "_overrides")
    scope_mod._scope_override_cache.clear()  # noqa: SLF001
    scope_mod._scoped_config_cache.clear()  # noqa: SLF001
    try:
        yield
    finally:
        scope_mod._scope_override_cache.clear()  # noqa: SLF001
        scope_mod._scoped_config_cache.clear()  # noqa: SLF001


def _membership(status: BotMembershipStatus) -> str:
    return json.dumps(
        {
            CHANNEL_DATA_BOT_MEMBERSHIP_KEY: {
                "status": status.value,
                "checked_at": int(time.time()),
                "source": BotMembershipSource.CHECK.value,
                "account_id": "",
            },
        },
    )


async def _seed(*, chat_data: str = "{}") -> None:
    await DBAdapterInstance.create(adapter_key=ADAPTER, instance_key=INSTANCE, display_name=INSTANCE, status="online")
    for chat_key, data in ((CHAT, chat_data), (OTHER_CHAT, "{}")):
        await DBChatChannel.create(
            adapter_key=ADAPTER,
            instance_key=INSTANCE,
            channel_id=chat_key.rsplit("-", 1)[-1],
            chat_key=chat_key,
            channel_type=ChatType.GROUP.value,
            data=data,
        )


def _enable_globally(monkeypatch: pytest.MonkeyPatch, *keys: str) -> None:
    monkeypatch.setattr(core_config, "PLUGIN_ENABLED", [*core_config.PLUGIN_ENABLED, *keys])


class _Recorder:
    def __init__(self) -> None:
        self.untrusted: List[Dict[str, Any]] = []
        self.system: List[Dict[str, Any]] = []
        self.scheduled: List[Any] = []

    async def push_untrusted(self, **kwargs: Any) -> None:
        self.untrusted.append(kwargs)

    async def push_system(self, **kwargs: Any) -> None:
        self.system.append(kwargs)

    async def schedule(self, *args: Any, **kwargs: Any) -> None:
        self.scheduled.append((args, kwargs))


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    made = _Recorder()
    monkeypatch.setattr(message_service, "push_untrusted_message", made.push_untrusted)
    monkeypatch.setattr(message_service, "push_system_message", made.push_system)
    monkeypatch.setattr(message_service, "schedule_agent_task", made.schedule)
    return made


# ---------------------------------------------------------------------------
# 1. 重启补发的一次性提醒
# ---------------------------------------------------------------------------


@pytest.fixture
def persist_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "one_shot_timers.json"
    monkeypatch.setattr(timer_module, "TIMER_ONE_SHOT_PERSIST_PATH", str(path))
    return path


def _write_tasks(path: Path, tasks: List[Dict[str, Any]]) -> None:
    payload = {"version": timer_module.TimerService._PERSIST_VERSION, "tasks": tasks}  # noqa: SLF001
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _task_ids_on_disk(path: Path) -> List[str]:
    return [item["task_id"] for item in json.loads(path.read_text(encoding="utf-8"))["tasks"]]


def _due(task_id: str, chat_key: str, *, lag: int = 30) -> Dict[str, Any]:
    return {"task_id": task_id, "chat_key": chat_key, "trigger_time": int(time.time()) - lag, "event_desc": "提醒喝水"}


class TestMisfireOnRestart:
    async def test_a_chat_that_turned_timer_off_gets_no_misfire(
        self,
        db,
        scope_env,
        persist_path: Path,
        recorder: _Recorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """频道管理员在聊天里关掉 timer（会话层 False）后重启：宽限期内的提醒不推、不开一轮"""
        del db, scope_env
        await _seed()
        _enable_globally(monkeypatch, TIMER_PLUGIN_KEY)
        set_scope_override(OverrideScope.SESSION, CHAT, TIMER_PLUGIN_KEY, False)
        _write_tasks(persist_path, [_due("off1", CHAT), _due("on1", OTHER_CHAT)])

        service = timer_module.TimerService()
        await service._load_persisted_tasks()  # noqa: SLF001

        # 关掉的频道一条都没有；没关的频道照常补发，且措辞说明是补发
        assert [item["chat_key"] for item in recorder.untrusted] == [OTHER_CHAT]
        assert recorder.untrusted[0]["trigger_agent"] is True
        assert "补发" in recorder.untrusted[0]["result"].summary
        assert recorder.scheduled == []
        # 跳过的与补发过的都已从文件里去掉，不会留到下次启动
        assert _task_ids_on_disk(persist_path) == []
        assert service.tasks == {}

    async def test_a_second_restart_does_not_fire_again(
        self,
        db,
        scope_env,
        persist_path: Path,
        recorder: _Recorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """宽限期内连着重启两次：只补发一次；还没到点的那条照常恢复、留在文件里"""
        del db, scope_env
        await _seed()
        _enable_globally(monkeypatch, TIMER_PLUGIN_KEY)
        future = {
            "task_id": "later",
            "chat_key": CHAT,
            "trigger_time": int(time.time()) + 3600,
            "event_desc": "一小时后",
        }
        _write_tasks(persist_path, [_due("due1", CHAT), future])

        await timer_module.TimerService()._load_persisted_tasks()  # noqa: SLF001
        assert len(recorder.untrusted) == 1
        assert _task_ids_on_disk(persist_path) == ["later"]

        second = timer_module.TimerService()
        await second._load_persisted_tasks()  # noqa: SLF001
        assert len(recorder.untrusted) == 1
        assert [t.task_id for t in second.tasks[CHAT]] == ["later"]

    async def test_the_file_is_rewritten_before_the_push(
        self,
        persist_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """先落盘再补发：推送中途进程退出，下次启动也不会再补发同一条"""

        async def effective(_key: str, _chat_key: str) -> bool:
            return True

        on_disk_at_push: List[List[str]] = []

        async def push(**_kwargs: Any) -> None:
            on_disk_at_push.append(_task_ids_on_disk(persist_path))

        monkeypatch.setattr(timer_module, "plugin_effective_in_chat", effective)
        monkeypatch.setattr(timer_module.message_service, "push_untrusted_message", push)
        _write_tasks(persist_path, [_due("due1", CHAT)])

        await timer_module.TimerService()._load_persisted_tasks()  # noqa: SLF001

        assert on_disk_at_push == [[]]

    async def test_a_failed_check_does_not_push_and_does_not_retry(
        self,
        persist_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """判据本身出错时只记日志：不推送，也不留在文件里反复补发"""
        checked: List[Any] = []

        async def broken(key: str, chat_key: str) -> bool:
            checked.append((key, chat_key))
            raise RuntimeError("db not ready")

        pushed: List[Any] = []

        async def push(**kwargs: Any) -> None:
            pushed.append(kwargs)

        monkeypatch.setattr(timer_module, "plugin_effective_in_chat", broken)
        monkeypatch.setattr(timer_module.message_service, "push_untrusted_message", push)
        _write_tasks(persist_path, [_due("due1", CHAT)])

        await timer_module.TimerService()._load_persisted_tasks()  # noqa: SLF001

        assert checked == [(TIMER_PLUGIN_KEY, CHAT)]
        assert pushed == []
        assert _task_ids_on_disk(persist_path) == []


# ---------------------------------------------------------------------------
# 2. 插件异步任务句柄的通知出口
# ---------------------------------------------------------------------------


def _plugin() -> NekroPlugin:
    return NekroPlugin(
        name="任务通知探针",
        module_name="task_notify_probe",
        description="测试用插件",
        version="1.0.0",
        author="Probe",
        url="",
    )


def _untrusted() -> UntrustedToolResult:
    return UntrustedToolResult(kind="Probe", body="下载完成的外部正文", summary="后台任务结束")


class TestTaskNotifyAgent:
    async def test_a_plugin_turned_off_in_the_chat_gets_nothing_delivered(
        self,
        db,
        scope_env,
        recorder: _Recorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del db, scope_env
        await _seed()
        plugin = _plugin()
        _enable_globally(monkeypatch, plugin.key)
        set_scope_override(OverrideScope.SESSION, CHAT, plugin.key, False)
        handle = AsyncTaskHandle(task_id="t1", chat_key=CHAT, plugin=plugin)

        assert await handle.notify_agent(_untrusted(), trigger=True) is False
        assert await handle.notify_agent("任务完成", trigger=True) is False

        assert recorder.untrusted == []
        assert recorder.system == []
        assert recorder.scheduled == []

    async def test_a_chat_marked_bot_not_in_group_gets_nothing_delivered(
        self,
        db,
        scope_env,
        recorder: _Recorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del db, scope_env
        await _seed(chat_data=_membership(BotMembershipStatus.NOT_IN_GROUP))
        plugin = _plugin()
        _enable_globally(monkeypatch, plugin.key)
        handle = AsyncTaskHandle(task_id="t1", chat_key=CHAT, plugin=plugin)

        assert await handle.notify_agent(_untrusted(), trigger=True) is False
        assert recorder.untrusted == []

    async def test_an_effective_plugin_delivers_as_before(
        self,
        db,
        scope_env,
        recorder: _Recorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """对照：插件在频道生效时，不可信结果与固定文案照旧投递，`trigger` 原样传下去"""
        del db, scope_env
        await _seed()
        plugin = _plugin()
        _enable_globally(monkeypatch, plugin.key)
        handle = AsyncTaskHandle(task_id="t1", chat_key=CHAT, plugin=plugin)
        result = _untrusted()

        assert await handle.notify_agent(result, trigger=True) is True
        assert await handle.notify_agent("任务完成", trigger=False) is True

        assert len(recorder.untrusted) == 1
        assert recorder.untrusted[0]["chat_key"] == CHAT
        assert recorder.untrusted[0]["result"] is result
        assert recorder.untrusted[0]["trigger_agent"] is True
        assert len(recorder.system) == 1
        assert recorder.system[0]["agent_messages"] == "任务完成"
        assert recorder.system[0]["trigger_agent"] is False
