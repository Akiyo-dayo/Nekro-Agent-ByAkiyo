import asyncio
import json
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional

import aiofiles

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.core.os_env import TIMER_ONE_SHOT_PERSIST_PATH
from nekro_agent.services.message_service import message_service
from nekro_agent.services.ops_agent.triggers import TRIGGER_KIND_TIMER, RoundTrigger
from nekro_agent.services.plugin.scope import plugin_effective_in_chat
from nekro_agent.services.timer.constants import TIMER_PLUGIN_KEY
from nekro_agent.services.timer.reminder_message import build_reminder_result

logger = get_sub_logger("timer")
class TimerTask:
    """定时任务类"""

    def __init__(self, chat_key: str, trigger_time: int, event_desc: str, task_id: Optional[str] = None):
        self.task_id = task_id or secrets.token_hex(6)
        self.chat_key = chat_key
        self.trigger_time = trigger_time
        self.event_desc = event_desc
        self.task: Optional[asyncio.Task] = None
        self.temporary: bool = False  # 是否为临时定时器
        self.callback: Optional[Callable[[], Awaitable[None]]] = None  # 回调函数


class TimerService:
    """定时器服务类"""

    _PERSIST_VERSION = 2
    _MISFIRE_GRACE_SECONDS = 300
    _MAX_TIMER_FUTURE_SECONDS = 10 * 365 * 24 * 60 * 60

    def __init__(self):
        self.tasks: Dict[str, List[TimerTask]] = {}  # chat_key -> [TimerTask]
        self.running = False
        self._persist_lock = asyncio.Lock()

    def _persist_path(self) -> Path:
        path = Path(TIMER_ONE_SHOT_PERSIST_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _validate_trigger_time(self, trigger_time: int, *, now: Optional[int] = None) -> datetime:
        """校验并转换定时器触发时间。

        trigger_time 必须是 Unix 秒级时间戳，且不能超过合理的未来范围。
        这可以避免模型或插件把 `20260430106805` 这类日期拼接值误传为时间戳，
        导致 datetime.fromtimestamp() 溢出并污染内存/持久化数据。
        """
        if not isinstance(trigger_time, int):
            raise ValueError(
                f"trigger_time must be an integer Unix timestamp, got {type(trigger_time).__name__}",
            )

        now = int(time.time()) if now is None else now
        max_trigger_time = now + self._MAX_TIMER_FUTURE_SECONDS
        if trigger_time > max_trigger_time:
            raise ValueError(f"trigger_time is too far in the future: {trigger_time}")

        try:
            return datetime.fromtimestamp(trigger_time)
        except (OverflowError, OSError, ValueError) as e:
            raise ValueError(f"invalid trigger_time: {trigger_time}") from e

    async def _load_persisted_tasks(self) -> None:
        """从数据目录恢复一次性/临时定时器。

        仅恢复 callback 为空的任务（即普通提醒/自唤醒），避免把“节日提醒”等带回调的系统任务写死到磁盘里，
        从而保证用户更新预设节日配置后，重启即可按新逻辑重新计算并同步。
        """
        path = self._persist_path()
        if not path.exists():
            return
        try:
            async with aiofiles.open(path, "r", encoding="utf-8") as f:
                raw = await f.read()
            data = json.loads(raw)
        except Exception:
            logger.exception(f"加载持久化定时器失败: path={path}")
            return

        if not isinstance(data, dict) or data.get("version") != self._PERSIST_VERSION:
            logger.error(f"加载持久化定时器失败: version 不匹配: {data!r}")
            return

        items = data.get("tasks")
        if not isinstance(items, list):
            return

        now = int(time.time())
        restored = 0
        dropped = 0
        triggered = 0
        skipped = 0
        # 宽限期内要补发的条目：先落盘把它们从文件里去掉，再逐条补发（见下方说明）
        misfires: List[TimerTask] = []

        for item in items:
            if not isinstance(item, dict):
                continue
            chat_key = item.get("chat_key")
            trigger_time = item.get("trigger_time")
            event_desc = item.get("event_desc")
            temporary = item.get("temporary", False)
            task_id = item.get("task_id") if isinstance(item.get("task_id"), str) else None

            if not isinstance(chat_key, str) or not isinstance(trigger_time, int) or not isinstance(event_desc, str):
                continue

            try:
                self._validate_trigger_time(trigger_time, now=now)
            except ValueError:
                logger.warning(
                    "丢弃非法持久化定时器: "
                    f"task_id={task_id}, chat_key={chat_key}, trigger_time={trigger_time}",
                )
                dropped += 1
                continue

            # 已过期：在宽限期内补发一次，否则丢弃
            if trigger_time <= now:
                lag = now - trigger_time
                if 0 <= lag <= self._MISFIRE_GRACE_SECONDS and event_desc:
                    misfires.append(TimerTask(chat_key, trigger_time, event_desc, task_id=task_id))
                else:
                    dropped += 1
                continue

            task = TimerTask(chat_key, trigger_time, event_desc, task_id=task_id)
            task.temporary = bool(temporary)
            task.callback = None
            self.tasks.setdefault(chat_key, []).append(task)
            restored += 1

        # 过期条目（要补发的、丢弃的）都不进内存队列：先按内存队列重写文件把它们去掉，再补发。
        # 以前只在有丢弃时才重写，补发过的条目还留在文件里，宽限期内再重启一次会再补发一次；
        # 先落盘再补发，补发中途进程退出也不会在下次启动时重复补发。
        if dropped or misfires:
            await self._persist_tasks()

        for task in misfires:
            # 与到点触发走同一个出口：timer 插件在这个频道已不生效时同样跳过，不推送、不开一轮
            try:
                if await self._execute_task(task, is_misfire=True):
                    triggered += 1
                else:
                    skipped += 1
            except Exception:
                logger.exception(f"补发持久化定时器失败: chat_key={task.chat_key} task_id={task.task_id}")

        logger.info(
            "持久化定时器恢复完成: "
            f"restored={restored}, triggered={triggered}, skipped={skipped}, dropped={dropped}",
        )

    async def _persist_tasks(self) -> None:
        """将当前一次性/临时定时器持久化到数据目录。

        仅持久化 callback 为空的任务，避免把系统回调任务写死到磁盘。
        """
        async with self._persist_lock:
            tasks_dump: list[dict] = []
            for chat_key, tasks in self.tasks.items():
                for t in tasks:
                    if t.callback is not None:
                        continue
                    tasks_dump.append(
                        {
                            "task_id": t.task_id,
                            "chat_key": chat_key,
                            "trigger_time": int(t.trigger_time),
                            "event_desc": t.event_desc,
                            "temporary": bool(t.temporary),
                        },
                    )

            payload = {"version": self._PERSIST_VERSION, "tasks": tasks_dump}
            path = self._persist_path()
            tmp = path.with_suffix(path.suffix + ".tmp")
            try:
                async with aiofiles.open(tmp, "w", encoding="utf-8") as f:
                    await f.write(json.dumps(payload, ensure_ascii=False))
                tmp.replace(path)
            except Exception:
                logger.exception(f"持久化定时器写入失败: path={path}")

    async def start(self):
        """启动定时器服务"""
        if self.running:
            return
        self.running = True
        await self._load_persisted_tasks()
        asyncio.create_task(self._timer_loop())
        logger.info("Timer service started")

    async def stop(self):
        """停止定时器服务"""
        self.running = False
        # 取消所有任务
        for tasks in self.tasks.values():
            for task in tasks:
                if task.task and not task.task.done():
                    task.task.cancel()
        self.tasks.clear()
        logger.info("Timer service stopped")

    async def set_timer(
        self,
        chat_key: str,
        trigger_time: int,
        event_desc: str,
        silent: bool = False,
        override: bool = False,
        temporary: Optional[bool] = None,
        callback: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> bool:
        """设置定时器

        Args:
            chat_key (str): 聊天频道标识
            trigger_time (int): 触发时间戳。如果为0则立即触发频道;如果小于0则清空当前频道的定时器。
            event_desc (str): 详细事件描述
            silent (bool, optional): 是否静默设置. Defaults to False.
            override (bool): 是否为临时定时器，每个频道只能存在一个临时定时器，新设置的临时定时器会自动覆盖同一频道中已存在的临时定时器。
            temporary (Optional[bool], optional): 清除定时器时的类型筛选。None表示清除所有定时器，True只清除临时定时器，False只清除非临时定时器。仅在 trigger_time < 0 时生效。
            callback (Optional[Callable[[], Awaitable[None]]], optional): 定时器触发时执行的回调函数. Defaults to None.

        Returns:
            bool: 是否设置成功
        """
        # 如果触发时间小于0，清空当前频道的定时器
        if trigger_time < 0:
            if chat_key in self.tasks:
                if temporary is None:
                    # 清空所有定时器
                    del self.tasks[chat_key]
                else:
                    # 根据 temporary 参数筛选要保留的定时器
                    self.tasks[chat_key] = [task for task in self.tasks[chat_key] if task.temporary != temporary]
                    if not self.tasks[chat_key]:
                        del self.tasks[chat_key]
                if not silent:
                    logger.info(
                        f"已清空频道 {chat_key} 的{'所有' if temporary is None else '临时' if temporary else '非临时'}定时器",
                    )
                # 清理后同步到磁盘（只影响 callback 为空的任务）
                await self._persist_tasks()
            return True

        # 如果触发时间为0，立即触发频道
        if trigger_time == 0:
            await message_service.schedule_agent_task(chat_key, trigger=RoundTrigger(kind=TRIGGER_KIND_TIMER))
            return True

        now = int(time.time())
        # 检查触发时间是否已过
        if trigger_time <= now:
            return False

        try:
            trigger_dt = self._validate_trigger_time(trigger_time, now=now)
        except ValueError as e:
            logger.warning(f"设置定时器失败: chat_key={chat_key}, trigger_time={trigger_time}, error={e}")
            return False

        if chat_key not in self.tasks:
            self.tasks[chat_key] = []
        elif override:
            # 如果是临时定时器，移除之前的临时定时器
            self.tasks[chat_key] = [task for task in self.tasks[chat_key] if not task.temporary]

        # 创建定时任务
        task = TimerTask(chat_key, trigger_time, event_desc)
        task.temporary = override
        task.callback = callback
        self.tasks[chat_key].append(task)
        if not silent:
            logger.info(f"定时器设置成功: {chat_key} | 触发时间: {trigger_dt}")

        # 仅普通/临时定时器持久化；带 callback 的系统定时器不写磁盘
        if callback is None:
            await self._persist_tasks()
        return True

    async def migrate_chat_key(self, old_chat_key: str, new_chat_key: str) -> int:
        """把某个频道的一次性定时器改挂到新的 chat_key 下

        频道标识升级（多账号化）后，内存索引与 `one_shot_timers.json` 里仍按旧 chat_key 归档，
        触发时会推送到一个已经不存在的频道。改写后立即重新落盘，保证重启也不回退。

        Args:
            old_chat_key: 升级前的频道标识
            new_chat_key: 升级后的频道标识

        Returns:
            改写的定时器数量；旧标识下没有定时器时返回 0
        """
        if old_chat_key == new_chat_key:
            return 0

        tasks = self.tasks.pop(old_chat_key, None)
        if not tasks:
            return 0

        for task in tasks:
            task.chat_key = new_chat_key
        self.tasks.setdefault(new_chat_key, []).extend(tasks)
        await self._persist_tasks()
        logger.info(f"一次性定时器已迁移: {old_chat_key} -> {new_chat_key}, count={len(tasks)}")
        return len(tasks)

    def get_timers(self, chat_key: str) -> List[TimerTask]:
        """获取指定频道的所有未触发定时器

        Args:
            chat_key (str): 聊天频道标识

        Returns:
            List[TimerTask]: 定时器任务列表
        """
        return self.tasks.get(chat_key, [])

    def get_all_timers(self, *, include_callbacks: bool = False) -> List[TimerTask]:
        items: List[TimerTask] = []
        for tasks in self.tasks.values():
            for task in tasks:
                if include_callbacks or task.callback is None:
                    items.append(task)
        return items

    def get_timer_by_id(self, task_id: str) -> Optional[TimerTask]:
        for tasks in self.tasks.values():
            for task in tasks:
                if task.task_id == task_id:
                    return task
        return None

    async def delete_timer_by_id(self, task_id: str) -> bool:
        removed = False
        for chat_key, tasks in list(self.tasks.items()):
            remaining = [task for task in tasks if task.task_id != task_id]
            if len(remaining) != len(tasks):
                removed = True
                if remaining:
                    self.tasks[chat_key] = remaining
                else:
                    del self.tasks[chat_key]
                break

        if removed:
            await self._persist_tasks()
        return removed

    async def trigger_timer_now(self, task_id: str) -> bool:
        task = self.get_timer_by_id(task_id)
        if task is None:
            return False

        await self._execute_task(task)
        await self.delete_timer_by_id(task_id)
        return True

    async def _execute_task(self, task: TimerTask, *, is_misfire: bool = False) -> bool:
        """执行一个到点的定时任务；`is_misfire` 为真表示重启后在宽限期内补发

        Returns:
            是否真的执行了（推送 / 调度 / 回调）；timer 插件在该频道不生效而跳过时返回 False。
        """
        if task.callback:
            # 带回调的是系统定时器（例如节日祝福自己的），它没有普通定时任务的频道语义，
            # 由回调自己判全局开关与按频道生效，核心不替它判 timer 插件。
            await task.callback()
            return True

        # 普通提醒 / 自唤醒都是 `timer` 插件经 `nekro_agent/api/timer.py` 排的：
        # 该插件在这个频道已不生效时跳过这一次。任务照常从队列与磁盘移除，
        # 下一次循环不会重试，也不调度 Agent。重启补发同样走这里。
        if not await plugin_effective_in_chat(TIMER_PLUGIN_KEY, task.chat_key):
            logger.info(
                "timer 插件在该频道未生效，跳过本次定时任务: "
                f"chat_key={task.chat_key} task_id={task.task_id} misfire={is_misfire}",
            )
            return False

        if task.event_desc:
            # `event_desc` 是设置提醒时写下的字符串，可能被注入过：走不可信通道，
            # 让模型看到的是"一段数据"，而不是"系统下的指令"。可信摘要由构造器写死。
            await message_service.push_untrusted_message(
                chat_key=task.chat_key,
                result=build_reminder_result(
                    description=task.event_desc,
                    task_id=task.task_id,
                    is_misfire=is_misfire,
                ),
                trigger_agent=True,
            )
        else:
            await message_service.schedule_agent_task(task.chat_key, trigger=RoundTrigger(kind=TRIGGER_KIND_TIMER))
        return True

    async def _timer_loop(self):
        """定时器循环"""
        while self.running:
            current_time = int(time.time())

            # 检查所有任务
            for chat_key, tasks in list(self.tasks.items()):
                triggered_tasks = []
                for task in tasks:
                    if task.trigger_time <= current_time:
                        triggered_tasks.append(task)
                        # 执行回调函数或发送系统消息
                        try:
                            await self._execute_task(task)
                        except Exception:
                            logger.exception(f"定时器触发失败: chat_key={task.chat_key}")

                # 移除已触发的任务
                self.tasks[chat_key] = [t for t in tasks if t not in triggered_tasks]
                if not self.tasks[chat_key]:
                    del self.tasks[chat_key]

                if triggered_tasks:
                    await self._persist_tasks()

            await asyncio.sleep(1)  # 每秒检查一次


# 全局定时器服务实例
timer_service = TimerService()
