import asyncio
import json
import random
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Union

import magic

from nekro_agent.adapters.interface.schemas.extra import PlatformMessageExt
from nekro_agent.adapters.interface.schemas.platform import PlatformSendResponse
from nekro_agent.adapters.utils import adapter_utils
from nekro_agent.core.logger import get_sub_logger
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_chat_channel import DBChatChannel, is_chat_key_marked_bot_not_in_group
from nekro_agent.models.db_chat_message import DBChatMessage
from nekro_agent.models.db_user import DBUser
from nekro_agent.schemas.agent_ctx import AgentCtx
from nekro_agent.schemas.agent_message import (
    AgentMessageSegment,
    AgentMessageSegmentType,
    convert_agent_message_to_prompt,
)
from nekro_agent.schemas.chat_message import (
    HOST_ORIGIN_BOT_NOTICE,
    HOST_ORIGIN_BOT_REPLY,
    HOST_ORIGIN_EXT_KEY,
    HOST_ORIGIN_SANDBOX_RESULT,
    TOOL_RESULT_SENDER_ID,
    TOOL_RESULT_SENDER_NAME,
    ChatMessage,
    ChatMessageSegmentType,
    ChatMessageSegmentUntrusted,
    ChatType,
    merge_video_placeholders,
    segments_from_list,
)
from nekro_agent.schemas.errors import AdapterUnavailableError
from nekro_agent.schemas.signal import MsgSignal
from nekro_agent.services import channel_quota, persona_stage
from nekro_agent.services.agent.round_trigger_accounts import note_pending_trigger
from nekro_agent.services.channel_broadcaster import channel_broadcaster
from nekro_agent.services.channel_delivery import ChannelUndeliverableError, channel_delivery_blocks
from nekro_agent.services.memory import recall_prefetch
from nekro_agent.services.memory.feature_flags import (
    is_domain_scope_enabled,
    is_memory_enabled_for_channel,
    is_memory_system_enabled,
)
from nekro_agent.services.message_broadcaster import message_broadcaster
from nekro_agent.services.ops_agent.policy import OpsAgentPolicy, is_operator
from nekro_agent.services.ops_agent.triggers import (
    TRIGGER_KIND_HUMAN,
    TRIGGER_KIND_OTHER,
    TRIGGER_KIND_SYSTEM_PUSH,
    TRIGGER_KIND_UNTRUSTED_PUSH,
    RoundTrigger,
    round_trigger_book,
)
from nekro_agent.services.plugin.collector import plugin_collector
from nekro_agent.services.user.super_users import (
    is_super_user,
    is_trusted_listed_user,
    is_trusted_super_user_source,
    matches_super_users,
)
from nekro_agent.tools.at_markup import AT_MARKUP_PATTERN, normalize_malformed_at_markup
from nekro_agent.tools.common_util import (
    check_content_trigger,
    check_forbidden_message,
    copy_to_upload_dir,
    random_chat_check,
)
from nekro_agent.tools.text_sanitize import strip_nul
from nekro_agent.tools.untrusted_content import MAX_TOOL_RESULT_BODY_CHARS, TRUNCATION_MARK, UntrustedToolResult

logger = get_sub_logger("message_pipeline")

# push_bot_message 是否写聊天记录；默认写，`bot_message_not_persisted()` 期间不写
_BOT_MESSAGE_PERSIST: ContextVar[bool] = ContextVar("bot_message_persist", default=True)


@contextmanager
def bot_message_not_persisted() -> Iterator[None]:
    """期间调用的 `push_bot_message` 只推给前端、不落聊天记录（见其说明）"""
    token = _BOT_MESSAGE_PERSIST.set(False)
    try:
        yield
    finally:
        _BOT_MESSAGE_PERSIST.reset(token)


def _without_nul(message: ChatMessage) -> ChatMessage:
    """把入站消息里的 NUL 先剔掉，落库、触发判断、广播看到同一份数据

    只在确有字段变化时才复制：绝大多数消息不带 NUL，白复制一次会让下游拿到的对象
    与调用方手里的不是同一个，插件按对象身份做的记录（若有）也会错位。

    `chat_key` / `sender_id` / `platform_userid` / `message_id` 刻意不在这里动：
    `chat_key` 用来查频道，改了会查不到；这几个字段本身也是协议端的标识，
    该不该清洗属于协议层的判断，库这一侧由 `nul_guard` 的 `pre_save` 兜底。

    `content_data` 先转成字典再清洗，不是在 `json.dumps` 之后的字符串上替换：
    `json.dumps` 会把 NUL 转义成字面的 `\\u0000`（不是真 NUL），字符上替换不掉；
    而它读回来又会变回真 NUL，流进提示词。
    """
    changed: Dict[str, Any] = {}
    for field_name in ("content_text", "sender_name", "sender_nickname", "raw_cq_code", "ext_data"):
        original = getattr(message, field_name)
        cleaned = strip_nul(original)
        if cleaned != original:
            changed[field_name] = cleaned

    dumped = [segment.model_dump() for segment in message.content_data]
    cleaned_segments = strip_nul(dumped)
    if cleaned_segments != dumped:
        changed["content_data"] = segments_from_list(cleaned_segments)

    return message.model_copy(update=changed) if changed else message


async def _notify_memory_scheduler(channel: DBChatChannel, content_length: int) -> None:
    """通知记忆调度器有新消息（非阻塞）

    调度器需要频道对象本身：闸开后判据是频道自己的 `MEMORY_ENABLE_FOR_CHAT`，
    分区取 `channel.workspace_id or 0`，不再要求频道绑了工作区。闸关时这里仍按旧规则
    提前挡掉未绑工作区的频道，让调用链与改造前逐字一致。
    """
    if not is_domain_scope_enabled():
        if channel.workspace_id is None or not is_memory_system_enabled():
            return
        try:
            from nekro_agent.services.memory.scheduler import memory_scheduler

            await memory_scheduler.on_new_message(
                chat_key=channel.chat_key,
                workspace_id=channel.workspace_id,
                content_length=content_length,
            )
        except Exception as e:
            logger.debug(f"记忆调度器通知失败（可忽略）: {e}")
        return

    if not await is_memory_enabled_for_channel(channel):
        return
    try:
        from nekro_agent.services.memory.scheduler import memory_scheduler

        await memory_scheduler.on_new_message(
            chat_key=channel.chat_key,
            workspace_id=0,
            content_length=content_length,
            adapter_key=channel.adapter_key,
            instance_key=channel.instance_key,
        )
    except Exception as e:
        logger.debug(f"记忆调度器通知失败（可忽略）: {e}")


async def is_quota_exempt(message: ChatMessage, config: Any) -> bool:
    """这条消息的发送者是否免配额：配额白名单，或（开了豁免时）超级用户

    两份名单都按聊天命令的超级用户同一套判定（名单匹配 ∧ 来源可信，名单格式也相同：纯号码只当 OneBot 的
    QQ 号，其他平台写 `适配器标识:用户ID`）。只比 `sender_id` 的话，别的平台恰好同号的人，邮件的 `From`、
    SSE 的 `from_id`、租户自运行协议端上报的号码，都能填成名单里的值，白用平台的配额。
    """
    if await is_trusted_listed_user(
        message.adapter_key,
        message.instance_key,
        message.sender_id,
        config.AI_CHAT_QUOTA_WHITELIST_USERS,
    ):
        return True
    return bool(config.AI_CHAT_QUOTA_SUPER_USERS_EXEMPT) and await is_super_user(
        message.adapter_key,
        message.instance_key,
        message.sender_id,
    )


class MessageService:
    """消息服务类，处理所有类型的消息推送"""

    def __init__(self):
        # 全局状态追踪
        self.running_tasks: Dict[str, asyncio.Task] = {}  # 记录每个频道正在执行的agent任务
        self.debounce_timers: Dict[str, float] = {}  # 记录每个频道的防抖计时器
        self.pending_messages: Dict[str, ChatMessage] = {}  # 记录每个频道待处理的最新消息

    async def cancel_agent_task(self, chat_key: str) -> bool:
        """取消指定频道正在执行的 agent 任务

        Args:
            chat_key: 频道标识

        Returns:
            bool: 是否成功取消了任务
        """
        cancelled = False

        # 仅取消正在执行的任务，不清理待处理消息队列
        # 这样排队中尚未触发的 @ 消息仍会正常处理
        if chat_key in self.running_tasks and not self.running_tasks[chat_key].done():
            self.running_tasks[chat_key].cancel()
            cancelled = True
        self.running_tasks.pop(chat_key, None)

        return cancelled

    async def _message_validation_check(self, message: ChatMessage) -> bool:
        """消息校验"""
        plaint_text = message.content_text.strip().replace(" ", "").lower()
        is_fake_message = False

        # 检查伪造消息
        if re.match(r"<.{4,12}\|messageseparator>", plaint_text):
            is_fake_message = True
        if re.match(r"<.{4,12}\|messageseperator>", plaint_text):
            is_fake_message = True

        if "message" in plaint_text and "(id:" in plaint_text:
            is_fake_message = True
        if "from_id:" in plaint_text:  # noqa: SIM103
            is_fake_message = True

        if is_fake_message:
            logger.warning(f"检测到伪造消息: {message.content_text} | 跳过本次处理...")
            return False

        return True

    async def schedule_agent_task(
        self,
        chat_key: Optional[str] = None,
        message: Optional[ChatMessage] = None,
        ctx: Optional[AgentCtx] = None,
        *,
        bypass_channel_quota: bool = False,
        trigger: Optional[RoundTrigger] = None,
    ):
        """调度 agent 任务，实现防抖和任务控制

        Args:
            bypass_channel_quota: 调用方**自己已经判过**频道额度时置真。
                入站消息那条路径判完才调度，它要放行（包括豁免的人——豁免的人不受频道
                额度约束，用量照常计入）；其余调用方留默认值，让闸门在这里生效。
            trigger: 这次调度由什么触发。运维工具要靠它判「这一轮是不是运维人员要求的」，
                而防抖会让多条触发并进一轮、`AgentCtx` 上记的那个人未必是本轮的人，
                所以触发必须在**到达时**记进 `services/ops_agent/triggers.py`。
                没传的调用记成 `other`（将来新增的调度入口至少不会冒充人类消息）。
        """
        if not message:
            if not chat_key:
                logger.error("调度 Agent 执行失败，目标 chat_key 为空")
                return
            message = ChatMessage.create_empty(chat_key)
        chat_key = message.chat_key

        # Agent 触发闸门。入站的两道闸门（`collect_message` 与 `push_human_message` /
        # `push_system_message`）都覆盖不到直接调进本方法的定时任务
        # （`services/timer/timer_service.py`）。只靠出站闸门的话，被停用的实例仍会为这些
        # 触发跑完整个 Agent 回合、烧掉平台方的额度，只是最后一步发不出去。这里挡在跑之前。
        if not await DBAdapterInstance.is_chat_key_active(chat_key):
            logger.debug(f"实例或其所属租户已停用，跳过 Agent 调度: chat_key={chat_key}")
            return

        # Bot 不在群闸门。定时提醒、插件推送、CC 结果投递这类宿主替插件发起的回合，落到 Bot
        # 已经被移出的群里，只会调一轮模型、再被 QQ 以「你已被移出该群」拒绝。这里只读定期核对
        # 打的标记，不停用频道。人类消息不受影响：群里有人说话本身就说明 Bot 还在，入站那一步
        # 已经把标记改回了「在群」。
        trigger_kind = trigger.kind if trigger is not None else TRIGGER_KIND_OTHER
        if trigger_kind != TRIGGER_KIND_HUMAN and await is_chat_key_marked_bot_not_in_group(chat_key):
            logger.debug(f"频道已标记 Bot 不在群，跳过 Agent 调度: chat_key={chat_key}, trigger={trigger_kind}")
            return

        # 频道每日额度暂停闸门。定时提醒、插件推送、CC 结果投递等带 `trigger_agent` 的
        # 推送直接走到这里，不经过 `push_human_message` 的入站判定；暂停（含租户自限）时
        # 内容照常落库、但不开回合——否则一个被暂停的频道照样能为每条定时提醒烧一轮模型。
        if not bypass_channel_quota:
            try:
                paused = await channel_quota.is_paused(chat_key)
            except Exception as e:  # noqa: BLE001 - 判定失败一律放行，不能让闸门自己变成故障点
                logger.warning(f"频道额度暂停判定失败，按未暂停处理: chat_key={chat_key} | {e}")
                paused = False
            if paused:
                logger.debug(f"频道 {chat_key} 今日额度已用完（暂停中），跳过 Agent 调度")
                return

        current_time = time.time()

        # 触发记账。位置在上面几道闸门**之后**：被挡下的调度不会跑任何回合，记下它反而会让
        # 「这一批触发全是运维人员」这个判据失真（一条被拦下的系统推送会把批次降级成不可用）。
        # 两家共用一本：D6 或 SSH 网关任一开着都记。两个都关着时不记——`open_round` 关着时
        # 也不取，记下的条目只会在本子里放到过期，开关一打开，每个频道的第一轮都会因为
        # 「批次里有过期条目」被拒一次。
        # 函数内导入：本模块里 `config` 这个名字到处是局部的频道配置，模块级导入全局配置会被遮蔽
        from nekro_agent.core.config import config as _global_config

        if _global_config.OPS_AGENT_TOOLS_ENABLED or _global_config.SSH_GATEWAY_ENABLED:
            round_trigger_book.record(chat_key, trigger or RoundTrigger(kind=TRIGGER_KIND_OTHER))

        # 插件日志用的「这一轮是谁叫的 Bot」另记一份，不受运维工具开关影响（见
        # `services/agent/round_trigger_accounts.py`）。只记账号或触发种类，纯内存，失败不影响调度
        try:
            note_pending_trigger(chat_key, trigger or RoundTrigger(kind=TRIGGER_KIND_OTHER))
        except Exception as e:  # noqa: BLE001
            logger.debug(f"记录触发者失败（已忽略）: chat_key={chat_key} | {e}")

        # 更新待处理消息和防抖计时器
        self.pending_messages[chat_key] = message
        self.debounce_timers[chat_key] = current_time

        # 如果已有正在执行的任务，直接返回
        if chat_key in self.running_tasks and not self.running_tasks[chat_key].done():
            return

        # 新消息让已经开跑的防抖预取作废（消息指纹必然对不上）：立刻取消，省下它后面的模型调用。
        # 新的那个由防抖任务在宽限过后再开，见 `_debounce_task`。
        recall_prefetch.cancel(chat_key)

        # 创建防抖任务
        asyncio.create_task(self._debounce_task(chat_key, current_time, ctx))

    async def _debounce_task(self, chat_key: str, start_time: float, ctx: Optional[AgentCtx] = None):
        """防抖任务处理

        Args:
            chat_key (str): 频道标识
            start_time (float): 任务开始时间
        """
        db_chat_channel = await DBChatChannel.get(chat_key=chat_key)
        config = await db_chat_channel.get_effective_config()
        wait_seconds = max(0.0, float(config.AI_DEBOUNCE_WAIT_SECONDS))
        grace_seconds = wait_seconds * recall_prefetch.DEBOUNCE_GRACE_RATIO
        # 记忆召回预取的投机开跑点：防抖开始后先等一小段宽限。宽限内来了新消息，这个任务就此作罢、
        # 一个请求都不发（新消息自己的防抖任务接着计时）；宽限过完仍是最新的一条才开跑。
        # 正式一轮按消息指纹核对，对不上就不用。
        await asyncio.sleep(grace_seconds)
        if start_time != self.debounce_timers.get(chat_key):
            return
        running = self.running_tasks.get(chat_key)
        if running is None or running.done():
            # 已有回合在跑时不开：那一轮会写新消息，现在开跑注定对不上
            recall_prefetch.start(chat_key, origin=recall_prefetch.ORIGIN_DEBOUNCE)

        # 等完剩下的防抖时间
        await asyncio.sleep(max(0.0, wait_seconds - grace_seconds))

        # 检查是否在防抖期间有新消息（计时器可能已被上一轮的收尾取走，所以用 get）
        if start_time != self.debounce_timers.get(chat_key):
            return

        # 已有回合在跑就只排队：消息留在 `pending_messages` 里，由那一轮收尾时接手。
        # 同一频道的回合必须串行——发言人、插话起点、记忆预取、客串舞台都按 chat_key 存，
        # 两轮同时跑会互相覆盖、互相清掉。交接本身已经是一步完成的，这里是兜底。
        running = self.running_tasks.get(chat_key)
        if running is not None and not running.done():
            return

        # 获取最终要处理的消息
        final_message = self.pending_messages.pop(chat_key, None)
        if not final_message:
            # 这次防抖不开回合：为它开跑的记忆预取没人会用
            recall_prefetch.cancel(chat_key)
            return

        # 创建新的agent任务
        task = asyncio.create_task(
            self._run_chat_agent_task(
                chat_key=chat_key,
                message=final_message if not final_message.is_empty() else None,
                ctx=ctx,
            ),
        )
        self.running_tasks[chat_key] = task

    async def _run_chat_agent_task(self, chat_key: str, message: Optional[ChatMessage] = None, ctx: Optional[AgentCtx] = None):
        """执行agent任务"""
        from nekro_agent.services import instance_concurrency
        from nekro_agent.services.agent import run_journal
        from nekro_agent.services.agent.failure_feedback import (
            NOTICE_ROUND_ERROR,
            NOTICE_ROUND_NO_CODE,
            NOTICE_ROUND_PROVIDER_REFUSAL,
            NOTICE_ROUND_STALLED,
            NOTICE_ROUND_TIMEOUT,
            NOTICE_ROUND_UNFINISHED,
            describe_llm_failure,
            failure_notice_throttle,
        )
        from nekro_agent.services.agent.run_agent import (
            AgentNoExecutableCodeError,
            AgentProviderRefusalError,
            AgentRoundStalledError,
            AgentRoundUnfinishedError,
            AllLLMRequestsFailedError,
            run_agent,
        )
        from nekro_agent.services.chat.universal_chat_service import universal_chat_service
        from nekro_agent.services.instance_concurrency import InstanceConcurrencyRejected
        from nekro_agent.services.sandbox.credential_guard import redact_sandbox_text
        from nekro_agent.services.system_broadcast import (
            AgentActiveEvent,
            AgentRuntimeStatusEvent,
            publish_system_event,
        )

        db_channel = await DBChatChannel.get_channel(chat_key=chat_key)
        preset = await db_channel.get_preset()
        config = await db_channel.get_effective_config()
        preset_id: Optional[int] = preset.id if hasattr(preset, "id") else None  # type: ignore[union-attr]
        preset_name: Optional[str] = preset.name if hasattr(preset, "name") else None  # type: ignore[union-attr]
        adapter = None
        # 广播「开始处理」时才赋值；finally 据此判断要不要广播结束
        started_at: Optional[int] = None

        try:
            try:
                adapter = await adapter_utils.get_adapter_for_chat(chat_key)
            except AdapterUnavailableError as e:
                logger.warning(f"[message_service] 频道 {chat_key} 适配器不可用，跳过 Agent 任务: {e}")
                return

            logger.info(f"Message From {chat_key} is ToMe, Running Chat Agent...")

            # 计算单次 Agent 任务的兜底总超时，防止底层 httpx/网络层超时失效时任务永久挂起占用频道锁
            _per_round_timeout = (config.AI_GENERATE_TIMEOUT or 180) + 60  # 每轮预算（含 sandbox 执行缓冲）
            _max_total_timeout = _per_round_timeout * (config.AI_SCRIPT_MAX_RETRY_TIMES + 1) + 120
            started_at = int(time.time() * 1000)

            # 广播 Agent 开始处理
            try:
                await publish_system_event(
                    AgentActiveEvent(
                        chat_key=chat_key,
                        active=True,
                        channel_name=db_channel.channel_name,
                        chat_type=db_channel.channel_type,
                        preset_id=preset_id,
                        preset_name=preset_name,
                        started_at=started_at,
                    )
                )
            except Exception as _e:
                logger.warning(f"[message_service] 广播 AgentActive 开始事件失败: {_e}")

            # 设置处理emoji；chat_key 用于让多账号适配器定位消息归属的账号连接。
            # 原先这里按异常文案 "No OneBot V11 bot instance found" 做兜底，该异常已随
            # onebot_v11 多实例改造删除（现为 BotInstanceOfflineError，且适配器内部已自行吞掉），
            # 文案匹配不再有任何意义。设置表情只是可选的视觉反馈，失败不应中断 Agent 任务，
            # 故统一降级为记录日志。
            if message and adapter.config.SESSION_PROCESSING_WITH_EMOJI and message.message_id:
                try:
                    await adapter.set_message_reaction(message.message_id, True, chat_key)
                except Exception as _e:
                    logger.warning(f"[message_service] 设置 emoji 失败: {_e}")

            async def _notify_round_failure(notice: str) -> bool:
                """给用户一条可见回执

                四个前提缺一不可：开关开着、这个频道不是确定发不出去、冷却窗口过了、
                发送本身不能把 Agent 的失败变成第二个异常（适配器此刻很可能也不可用）。

                Returns:
                    这一条真的发出去了才返回 True。被任何一道闸门挡住、或发送本身抛错都是
                    False —— 下一轮的自省块要说清「有没有告诉过用户」，猜出来的会说谎。
                """
                if not config.SESSION_ENABLE_FAILED_LLM_FEEDBACK:
                    return False
                blocked = channel_delivery_blocks.get(chat_key)
                if blocked is not None:
                    # 放在冷却闸门之前：注定发不出去的这条不该白占掉冷却窗口，
                    # 否则频道恢复后的第一次真实失败会被静默压掉
                    logger.info(
                        f"[message_service] 频道 {chat_key} 当前确定发不出去（{blocked.value}），不发失败回执",
                    )
                    return False
                if not failure_notice_throttle.should_send(chat_key, config.SESSION_FAILED_FEEDBACK_COOLDOWN_SECONDS):
                    logger.info(f"[message_service] 频道 {chat_key} 的失败回执处于冷却窗口内，本次只记日志不发送")
                    return False
                try:
                    await universal_chat_service.send_operation_message(chat_key, notice)
                except Exception as _e:
                    logger.warning(f"[message_service] 频道 {chat_key} 的失败回执发送失败: {_e}")
                    return False
                return True

            def _record_round_failure(
                stage: str,
                *,
                notice_sent: Optional[bool] = None,
                attempts: Optional[List[Any]] = None,
                extra: str = "",
            ) -> None:
                """把这一轮失败记进自省簿

                记的是给**下一轮**用的事实，所以只写宿主自己的结论（阶段、次数、状态码）。
                `extra` 里可能出现沙盒输出或异常原文，先过沙盒出口的脱敏再落账；
                任何一步出错都只丢这一条记录——回执已经发完，别在收尾路径上再生一个异常。
                """
                try:
                    safe_extra = redact_sandbox_text(extra) if extra else ""
                except Exception as _e:  # noqa: BLE001
                    logger.warning(f"[message_service] 频道 {chat_key} 的失败记录脱敏失败，这一条不带补充信息: {_e}")
                    safe_extra = ""
                run_journal.record(
                    chat_key,
                    stage,
                    attempts=list(attempts or []),
                    notice_sent=notice_sent,
                    extra=safe_extra,
                )

            try:
                async with asyncio.timeout(_max_total_timeout):
                    try:
                        await run_agent(chat_key=chat_key, chat_message=message, ctx=ctx)
                    except InstanceConcurrencyRejected as e:
                        # 实例并发配额耗尽。这里必须给出可见结果：静默返回在聊天里的表现是
                        # "机器人偶尔就是不理人"，排查时既没有日志线索也没有用户反馈。
                        # 提示本身按实例做冷却，避免过载时把提示刷成新的洪水。
                        logger.warning(f"[message_service] 频道 {chat_key} 的执行被实例并发配额拒绝: {e.detail}")
                        # 这条分支不走 `_notify_round_failure`（提示是独立的、按实例冷却），
                        # 所以「有没有发出去」只能在这里单独判一次
                        rejection_notified = False
                        if instance_concurrency.scheduler.should_notify_rejection(e.instance_key):
                            await universal_chat_service.send_operation_message(
                                chat_key,
                                "当前实例同时处理的请求太多啦，这条先跳过了，稍后再说一次吧~ QwQ",
                            )
                            rejection_notified = True
                        _record_round_failure("concurrency_rejected", notice_sent=rejection_notified)
                    except Exception as e:
                        logger.exception(f"执行失败: {e}")
                        logger.error("Failed to Run Chat Agent.")
                        # 实例离线时 Agent 在取自身信息那一步就抛，根本没走到适配器的发送，
                        # 所以要在这里补记一次，紧接着的失败回执才会被挡住
                        undeliverable = isinstance(e, ChannelUndeliverableError)
                        if undeliverable:
                            channel_delivery_blocks.mark(chat_key, e.undeliverable_reason, str(e))
                        # 改造前只有 `AllLLMRequestsFailedError` 会有回执，其余异常（沙盒侧、
                        # 多模态结果解析 ValueError 等）一律只留一行 ERROR —— 对用户就是装死。
                        # 现在每一类都有回执，文案按类别区分，并统一过会话冷却闸门。
                        # 两条**提前收尾**的路径各有各的回执：「模型没给代码」与「同一个错重复到底」
                        # 对用户意味着不同的下一步，都退回 `NOTICE_ROUND_UNFINISHED`（潜台词是
                        # 「再说一次也许就好」）会把用户往错的方向引。三条异常互不继承，
                        # 所以这条 isinstance 链的顺序不影响判定结果。
                        if undeliverable:
                            # 这一类的回执文案沿用通用那条：频道本身发不出去，说什么都一样
                            notice_sent = await _notify_round_failure(NOTICE_ROUND_ERROR)
                            _record_round_failure("undeliverable", notice_sent=notice_sent)
                        elif isinstance(e, AllLLMRequestsFailedError):
                            notice_sent = await _notify_round_failure(describe_llm_failure(e.kinds))
                            _record_round_failure(
                                "llm_failed",
                                notice_sent=notice_sent,
                                attempts=getattr(e, "attempts", []),
                            )
                        elif isinstance(e, AgentNoExecutableCodeError):
                            notice_sent = await _notify_round_failure(NOTICE_ROUND_NO_CODE)
                            _record_round_failure(
                                "no_code",
                                notice_sent=notice_sent,
                                extra=f"{e.attempts} attempts",
                            )
                        elif isinstance(e, AgentProviderRefusalError):
                            # 渠道把「拒绝受理」当正文返回。不能退回 `NOTICE_ROUND_NO_CODE`：
                            # 那条的潜台词是「模型没写代码」，而这一类请求压根没到模型那儿，
                            # 用户需要知道的是「换个说法」而不是「再说一次」。
                            notice_sent = await _notify_round_failure(NOTICE_ROUND_PROVIDER_REFUSAL)
                            _record_round_failure("provider_refusal", notice_sent=notice_sent)
                        elif isinstance(e, AgentRoundStalledError):
                            notice_sent = await _notify_round_failure(NOTICE_ROUND_STALLED)
                            _record_round_failure(
                                "stalled",
                                notice_sent=notice_sent,
                                extra=e.signature,
                            )
                        elif isinstance(e, AgentRoundUnfinishedError):
                            notice_sent = await _notify_round_failure(NOTICE_ROUND_UNFINISHED)
                            _record_round_failure("unfinished", notice_sent=notice_sent)
                        else:
                            # 兜底分支只记异常类型名：这一类的文案里全是本地路径与
                            # 上游/沙盒原文，进模型上下文没有边际收益，风险却是实打实的
                            notice_sent = await _notify_round_failure(NOTICE_ROUND_ERROR)
                            _record_round_failure(
                                "error",
                                notice_sent=notice_sent,
                                extra=type(e).__name__,
                            )
            except TimeoutError:
                logger.error(
                    f"[message_service] 频道 {chat_key} Agent 任务超过兜底超时 {_max_total_timeout}s，强制终止以释放频道锁"
                )
                # 兜底超时同样不能静默：这条分支改造前只有一行 ERROR
                notice_sent = await _notify_round_failure(NOTICE_ROUND_TIMEOUT)
                _record_round_failure("round_timeout", notice_sent=notice_sent)
        finally:
            # 顺序是「广播结束 → 交接 → 取消表情」：
            # - 结束广播必须排在交接之前。快照与前端都按 chat_key 收到 active=False 就删条目、不比对 started_at，
            #   交接后下一轮可能先开跑、先广播 active=True，上一轮的结束广播晚到就会把它删掉。
            #   广播不经网络、不让出事件循环；这时槽位仍是本轮的登记，期间到的消息照样只排队。
            # - 交接本身是同步的一步，中间没有 await，新消息看不到「没有在跑的回合」的空档。
            #   放在 finally 里：广播被取消或出错也照样交接，排队的消息不会丢。
            # - 取消表情要和协议端往返一次，留在交接之后，不拖慢下一轮开跑。
            try:
                # 没走到「开始处理」广播的（适配器不可用提前返回）也就没有要结束的条目
                if started_at is not None:
                    try:
                        await publish_system_event(
                            AgentActiveEvent(
                                chat_key=chat_key,
                                active=False,
                                channel_name=db_channel.channel_name,
                                chat_type=db_channel.channel_type,
                                preset_id=preset_id,
                                preset_name=preset_name,
                                started_at=started_at,
                            )
                        )
                    except Exception as _e:
                        logger.warning(f"[message_service] 广播 AgentActive 结束事件失败: {_e}")
                    try:
                        await publish_system_event(
                            AgentRuntimeStatusEvent(
                                chat_key=chat_key,
                                active=False,
                                channel_name=db_channel.channel_name,
                                chat_type=db_channel.channel_type,
                                preset_id=preset_id,
                                preset_name=preset_name,
                                started_at=started_at,
                                updated_at=int(time.time() * 1000),
                            )
                        )
                    except Exception as _e:
                        logger.warning(f"[message_service] 广播 AgentRuntime 结束事件失败: {_e}")
            finally:
                self._hand_over_round(chat_key, ctx)

            # 取消处理emoji（如果设置过）；这里处于 finally 清理路径，任何失败都不能影响后续清理。
            # 同上：旧的 "No OneBot V11 bot instance found" 文案匹配分支已随多实例改造失效，删除。
            if adapter and adapter.config.SESSION_PROCESSING_WITH_EMOJI and message and message.message_id:
                try:
                    await adapter.set_message_reaction(message.message_id, False, chat_key)
                except Exception as _e:
                    logger.warning(f"[message_service] 取消 emoji 失败: {_e}")

    def _hand_over_round(self, chat_key: str, ctx: Optional[AgentCtx]) -> None:
        """一轮结束时把频道交给排队的消息，或者让出登记

        必须是同步的一步：以前先删登记、再 await 取消处理表情和广播、最后才登记下一轮，
        空档里来的消息看到「没有在跑的回合」就自己开防抖，同一频道于是两轮并发。

        只动属于自己的登记：被 `cancel_agent_task` 让出后槽位可能已经是别的回合，
        这时排队消息和记忆预取都是那一轮的，留给它的收尾去接。
        """
        holder = self.running_tasks.get(chat_key)
        if holder is not None and holder is not asyncio.current_task() and not holder.done():
            return

        # 这一轮没用上的记忆预取（组装前就失败、被并发配额拒绝等）在这里取消。
        # 排在登记下一轮之前：下一轮会自己开跑新的预取，不能误伤它。
        recall_prefetch.cancel(chat_key)

        final_message = self.pending_messages.pop(chat_key, None)
        self.debounce_timers.pop(chat_key, None)
        if final_message:
            # 直接覆盖自己的登记，不先删：交接前后槽位里始终有一个活着的回合
            self.running_tasks[chat_key] = asyncio.create_task(
                self._run_chat_agent_task(chat_key=chat_key, message=final_message, ctx=ctx),
            )
        else:
            self.running_tasks.pop(chat_key, None)

    async def push_human_message(
        self,
        message: ChatMessage,
        user: Optional[DBUser] = None,
        trigger_agent: bool = False,
        db_chat_channel: Optional[DBChatChannel] = None,
        self_sent: bool = False,
        from_notice: bool = False,
    ):
        """推送人类用户消息

        `self_sent` 为真表示这条是 Bot 账号自己由其他程序发出的（OneBot 的 `message_sent`）：
        只落库、广播，不调 `on_user_message`，也不进后面任何触发判断。两边都接在同一账号上时，
        这里只要漏出一条触发，NA 回话会让对方再回话，就是死循环；好感、配额、随机搭话、关键词
        也都在这条返回之后，一并绕开。

        `from_notice` 为真表示这条是适配器把通知事件（戳一戳、禁言、入群等）包装成的人类消息：
        触发规则照旧，但它触发的回合不算「明示叫 Bot」（`RoundTrigger.explicit`）——禁言通知会把
        操作人当作发送者，管理员禁言了某人不等于他在要求 Bot 做事。
        """
        # 清洗必须排在最前面：下面要用 `message.chat_key` 查频道，而触发判断、落库、
        # 广播都应当基于同一份数据——否则落库的那行（被 pre_save 清洗过）与广播出去的
        # 那份（还带 NUL）不一致
        message = _without_nul(message)
        db_chat_channel = db_chat_channel or await DBChatChannel.get_channel(chat_key=message.chat_key)

        # 闸门必须排在本函数最前面，不能只挡 `schedule_agent_task`：
        # **本函数自己就会把消息发出去**。配额用尽时（下方 `should_notify_quota_exhausted` 分支）
        # 它直接调 `adapter.forward_message` 通报"今日回复配额已用完"，那条路径既不经过
        # `collect_message` 的入站闸门，也不经过 `send_agent_message` 的出站闸门——
        # 于是一个被停用的实例被戳一戳时仍会当着群里的面说话。
        # 通知事件（戳一戳、群成员增减）正是这样绕开 collector 直接调进来的
        # （`adapters/onebot_v11/matchers/notice.py`、`adapters/minecraft/matchers/notice.py`）。
        # 顺带一并挡住的还有插件的 `on_user_message` 挂载点与消息落库：被停用的实例不该再
        # 触发任何插件回调，也不该继续往会话里堆记录。
        if not await DBAdapterInstance.is_instance_active(db_chat_channel.adapter_key, db_chat_channel.instance_key):
            logger.debug(f"实例或其所属租户已停用，丢弃入站消息: chat_key={message.chat_key}")
            return

        config = await db_chat_channel.get_effective_config()
        preset = await db_chat_channel.get_preset()

        if not await self._message_validation_check(message):
            logger.warning("消息校验失败，跳过本次处理...")
            return

        if check_forbidden_message(message.content_text, config):
            logger.info(f"消息 {message.content_text} 被禁止，跳过本次处理...")
            return

        signal = MsgSignal.CONTINUE
        ctx: Optional[AgentCtx] = None
        if not self_sent:
            ctx = await AgentCtx.create_by_chat_key(chat_key=message.chat_key)
            ctx._trigger_db_user = user  # noqa: SLF001

            signal = await plugin_collector.handle_on_user_message(ctx, message)
            if signal == MsgSignal.BLOCK_ALL:
                logger.info(f"用户消息 {message.content_text} 被插件阻止响应，跳过本次处理...")
                return

        # 落库的文本补上 OneBot 视频占位；上面的伪造检查、禁词与下面的触发判断都用不带占位的原文
        await self._persist_human_message(message, db_chat_channel)

        if self_sent or ctx is None:
            return

        should_ignore = (user and user.is_prevent_trigger) or (user and not user.is_active)

        # 客串进场判断（`services/persona_stage.py`）：被点名必定、被提到按概率，过冷却与上限。
        # 命中按明示触发处理（与喊主演名字同一档，不过好感软门）；请求等确定开回合时才登记。
        # 闸关时 `is_enabled()` 为假，这里一次查询都不做；被设为不触发 / 停用的用户不能引出客串。
        cameo_match: Optional[persona_stage.CameoMatch] = None
        if not should_ignore and persona_stage.is_enabled():
            try:
                cameo_match = await persona_stage.match_cameo(message, db_chat_channel, config, lead_preset=preset)
            except Exception as e:  # noqa: BLE001 - 客串判断出错就当没命中，主演照常
                logger.warning(f"客串进场判断失败，按没命中处理: chat_key={message.chat_key} | {type(e).__name__}: {e}")
                cameo_match = None

        # 检查是否需要触发回复
        explicit_triggered = (
            trigger_agent
            or signal == MsgSignal.FORCE_TRIGGER
            or preset.name in message.content_text
            or message.is_tome
            or cameo_match is not None
        )
        # 给管理类动作用的「明示叫 Bot」比上面的 `explicit_triggered` 窄（见 `RoundTrigger.explicit`）：
        # 通知事件不算；名字要在句首被叫到才算（只是提到不算）；客串只有被点名才算（被提到按概率出场不算）；
        # 调用方传的 `trigger_agent` 也不算——那是代码要求开一轮，不是这个人在叫 Bot。
        # 适配器标了 `ext_data.forwarded` 的（Telegram 转发、WeChatPad 的引用 / 合并转发等非文本类型）也不算：
        # 正文是别人写的，开头的名字、里面的 @ 都不是转发的人在叫 Bot。与聊天登记跳过转发行同一口径。
        forwarded = isinstance(message.ext_data, dict) and bool(message.ext_data.get("forwarded"))
        # 适配器标了 `ext_data.at_all_only` 的（OneBot 的 @全体成员，且没有同时 @Bot / 回复 Bot / 以昵称开头）：
        # `is_tome` 照旧为真、照旧开一轮，但那是发给全群的公告，不是这个人在叫 Bot
        at_all_only = isinstance(message.ext_data, dict) and bool(message.ext_data.get("at_all_only"))
        addressed = (
            not from_notice
            and not forwarded
            and (
                (bool(message.is_tome) and not at_all_only)
                or db_chat_channel.chat_type == ChatType.PRIVATE
                or signal == MsgSignal.FORCE_TRIGGER
                or persona_stage.addressed_at_start(message.content_text, preset.name)
                or persona_stage.is_named_match(cameo_match)
            )
        )
        random_triggered = random_chat_check(config)
        content_triggered = check_content_trigger(message.content_text, config)
        should_trigger = explicit_triggered or random_triggered or content_triggered
        should_notify_quota_exhausted = explicit_triggered or content_triggered

        # 私聊纯媒体消息（无文本内容）不触发 AI 回复，仅记录；群聊仍允许直接触发
        _MEDIA_TYPES = {"file", "image", "voice", "video"}
        _MEDIA_OR_AT_TYPES = _MEDIA_TYPES | {"at"}
        is_media_only_message = all(seg.type in _MEDIA_OR_AT_TYPES for seg in message.content_data)
        if should_trigger and db_chat_channel.chat_type == ChatType.PRIVATE and is_media_only_message:
            if any(seg.type in _MEDIA_TYPES for seg in message.content_data):
                logger.info(f"私聊纯媒体消息，仅记录不触发: {message.content_text[:32]}...")
                should_trigger = False

        # 好感度软门：只作用于非明示触发（随机搭话 / 关键词命中）——@、私聊、喊名字、
        # trigger_agent、FORCE_TRIGGER 这类直接召唤永远放行；被降的是环境里的自发参与。
        # `affection_score_of` 自身 fail-open（读不到按 0 分 → 意愿 100%，不拦），
        # 好感度服务整层挂掉时本判断等价于不启用。
        if (
            should_trigger
            and not explicit_triggered
            and config.AFFECTION_ENABLE_SYSTEM
            and config.AFFECTION_ENABLE_REPLY_GATE
        ):
            from nekro_agent.services.affection.prompt import affection_score_of
            from nekro_agent.services.affection.stage import reply_eagerness

            score = await affection_score_of(db_chat_channel, message.platform_userid, config)
            eagerness = reply_eagerness(score)
            if random.random() * 100 >= eagerness:
                logger.info(
                    f"好感度软门拦下自发触发: {message.platform_userid} score={score} eagerness={eagerness}%"
                )
                should_trigger = False

        if not should_ignore and should_trigger:
            if not db_chat_channel.is_active:
                logger.info(f"聊天频道 {message.chat_key} 已被禁用，跳过本次处理...")
                return

            if db_chat_channel.observe_mode:
                logger.info(f"聊天频道 {message.chat_key} 处于旁观模式，跳过 Agent 触发...")
                return

            if signal not in [MsgSignal.CONTINUE, MsgSignal.FORCE_TRIGGER]:
                logger.info(f"用户消息 {message.content_text} 被插件阻止触发，跳过本次处理...")
                return

            # 配额豁免检查（用户白名单/管理员）
            _is_quota_exempt = await is_quota_exempt(message, config)

            # 统一闸门：平台方频道额度先判，再判租户自限（AI_CHAT_DAILY_REPLY_LIMIT，
            # 按回复回合数）。两层都按 CHANNEL_QUOTA_TIMEZONE 的零点换天；豁免的人
            # （白名单 / 超级用户）不受约束，但用量照常计入。
            if not _is_quota_exempt:
                result = await channel_quota.gate(db_chat_channel)
                if result.blocked:
                    if result.reason == "platform" and result.status is not None:
                        detail = f"{result.status.used}/{result.status.allowed} {result.status.unit}"
                    elif result.reason == "self_hourly" and result.self_status is not None:
                        detail = f"{result.self_status.hourly_used}/{result.self_status.hourly_limit}"
                    elif result.self_status is not None:
                        detail = f"{result.self_status.used}/{result.self_status.allowed}"
                    else:
                        detail = "-"
                    logger.info(
                        f"频道 {message.chat_key} 配额已用完 (reason={result.reason}, {detail})，跳过回复",
                    )
                    if should_notify_quota_exhausted:
                        if result.reason == "platform":
                            if result.status is not None:
                                await channel_quota.send_pause_notice_once(db_chat_channel, result.status)
                        elif result.self_status is not None:
                            await channel_quota.send_self_limit_notice_once(
                                db_chat_channel,
                                result.self_status,
                                result.reason,
                            )
                    return

            # 确定要开回合了才登记客串请求：被频道停用、旁观、插件、额度挡下的消息不留下请求
            if cameo_match is not None:
                persona_stage.register_pending(message.chat_key, cameo_match)

            # 本函数已经判过统一闸门（平台额度 + 租户自限），豁免的人也要能过，
            # 所以让调度跳过它自己的闸门
            await self.schedule_agent_task(
                message=message,
                ctx=ctx,
                bypass_channel_quota=True,
                trigger=await self._human_trigger(message, db_chat_channel, explicit=addressed),
            )

    async def _human_trigger(
        self,
        message: ChatMessage,
        db_chat_channel: DBChatChannel,
        *,
        explicit: bool = False,
    ) -> RoundTrigger:
        """入站人类消息的触发记录

        `explicit` 由调用方判好传进来（这条消息是不是明示在叫 Bot），原样记进触发。

        `operator_trusted` 必须在这里算：来源可信与否要读**当前事件所在连接**的握手记录，
        离开这个入站任务就算不出来了（见 `services/user/super_users.py: is_trusted_super_user_source`
        的调用约束）。`source_trusted` 是同一个来源判定的原值，只是不要求命中运维名单——
        网关有自己的所有者名单与用户白名单。

        来源只查一次：D6 开着且命中运维名单，或网关开着且命中「所有者 ∪ 用户白名单」，
        任一成立才查。两边都命中时也共用这一次结果；都不命中就一次都不查，存量部署
        不为没人用的功能每条消息多付一次查库、多一个故障点。
        """
        sender_id = str(message.platform_userid or "") or str(message.sender_id or "")
        adapter_key = str(db_chat_channel.adapter_key or "")
        instance_key = str(db_chat_channel.instance_key or "")

        # 函数内导入配置：`core.config` 在导入期会读环境与配置目录，模块级导入会拖慢并搅乱
        # 只 import 这个模块的测试
        from nekro_agent.core.config import config as _config

        operator_matched = False
        if sender_id and bool(_config.OPS_AGENT_TOOLS_ENABLED):
            policy = OpsAgentPolicy.from_config(_config)
            operator_matched = is_operator(policy, adapter_key, sender_id)

        gateway_matched = False
        if sender_id and bool(_config.SSH_GATEWAY_ENABLED):
            entries = [*_config.SSH_GATEWAY_OWNER_ACCOUNTS, *_config.SSH_GATEWAY_USER_ACCOUNTS]
            gateway_matched = matches_super_users(adapter_key, sender_id, entries)

        source_checked = operator_matched or gateway_matched
        source_trusted = False
        if source_checked:
            source_trusted = await is_trusted_super_user_source(adapter_key, instance_key)

        # 超级用户同样只能在这里判（同一条调用约束）：回合里的工具要认「这一轮是超级用户发起的」
        # 时读这个标志，不能到时候再查。只有名单里的账号才多查一次来源；上面查过就共用那个结果。
        # `source_trusted` 的取值不因此改变：它仍然只在运维 / 网关名单命中时才为真。
        super_user = False
        if sender_id and matches_super_users(adapter_key, sender_id):
            super_user = (
                source_trusted if source_checked else await is_trusted_super_user_source(adapter_key, instance_key)
            )

        return RoundTrigger(
            kind=TRIGGER_KIND_HUMAN,
            adapter_key=adapter_key,
            instance_key=instance_key,
            sender_id=sender_id,
            operator_trusted=operator_matched and source_trusted,
            source_trusted=source_trusted,
            super_user=super_user,
            explicit=explicit,
        )

    async def record_human_message(
        self,
        message: ChatMessage,
        db_chat_channel: Optional[DBChatChannel] = None,
    ) -> None:
        """只记录并广播人类用户消息，不触发插件和 Agent。

        命令消息会在适配器收集阶段被命令系统消费，不能复用
        `push_human_message()` 的完整流程，否则 Web 私聊命令会因为
        `is_tome=True` 被再次调度给 Agent。

        实例闸门与 `push_human_message` 同一处：被停用的实例不该继续往会话里堆记录，
        也不该把消息广播给实时流。NUL 清洗也与它同一处、同一个位置（理由见 `_without_nul`）。
        """
        message = _without_nul(message)
        db_chat_channel = db_chat_channel or await DBChatChannel.get_channel(chat_key=message.chat_key)

        if not await DBAdapterInstance.is_instance_active(db_chat_channel.adapter_key, db_chat_channel.instance_key):
            logger.debug(f"实例或其所属租户已停用，丢弃入站消息记录: chat_key={message.chat_key}")
            return

        if not await self._message_validation_check(message):
            logger.warning("消息校验失败，跳过本次处理...")
            return

        await self._persist_human_message(message, db_chat_channel)

    async def _persist_human_message(
        self,
        message: ChatMessage,
        db_chat_channel: DBChatChannel,
    ) -> None:
        """持久化并广播人类用户消息"""
        # 落库的文本补上 OneBot 视频占位；上面的伪造检查、禁词与下面的触发判断都用不带占位的原文
        stored_text = merge_video_placeholders(message.content_text, message.content_data)
        stored_message = message if stored_text == message.content_text else message.model_copy(update={"content_text": stored_text})

        content_data = [o.model_dump() for o in message.content_data]

        # 添加聊天记录
        await DBChatMessage.create(
            message_id=message.message_id,
            sender_id=message.sender_id,
            sender_name=message.sender_name,
            sender_nickname=message.sender_nickname,
            adapter_key=message.adapter_key,
            instance_key=message.instance_key,
            platform_userid=message.platform_userid,
            is_tome=message.is_tome,
            is_recalled=message.is_recalled,
            chat_key=message.chat_key,
            chat_type=message.chat_type,
            content_text=stored_text,
            content_data=json.dumps(content_data, ensure_ascii=False),
            raw_cq_code=message.raw_cq_code,
            ext_data=json.dumps(message.ext_data, ensure_ascii=False),
            send_timestamp=int(time.time()),  # 使用处理后的时间戳
        )

        # 通知记忆调度器（非阻塞）
        asyncio.create_task(
            _notify_memory_scheduler(
                channel=db_chat_channel,
                content_length=len(stored_text),
            ),
        )

        # 广播消息到所有订阅者：与库里的那一行一致
        await message_broadcaster.publish(message.chat_key, stored_message)

        # 同时广播频道更新事件，使频道列表实时更新（新消息会将频道移到最上面）
        await channel_broadcaster.publish_update(
            event_type="updated",
            chat_key=message.chat_key,
            channel_name=db_chat_channel.channel_name,
            is_active=db_chat_channel.is_active,
            status=db_chat_channel.channel_status,
        )

    async def push_bot_message(
        self,
        chat_key: str,
        agent_messages: Union[str, List[AgentMessageSegment]],
        plt_response: Optional[PlatformSendResponse] = None,
        db_chat_channel: Optional[DBChatChannel] = None,
        ref_msg_id: Optional[str] = None,
        normalize_at_markup: bool = True,
    ):
        """推送机器人消息

        在 `bot_message_not_persisted()` 里调用时只实时推给前端，不写进聊天记录、不通知记忆调度。
        网页适配器发 `record=False` 的消息（一次性确认码、宿主的临时通知）时用：它们不该进后续轮次的
        上下文与记忆，但网页会话里用户得当场看到。不做成参数，是因为插件会替换这个函数，
        按旧签名写的包装接不住新参数。
        """
        persist = _BOT_MESSAGE_PERSIST.get()
        logger.info(f"Pushing Bot Message To Chat {chat_key}")
        db_chat_channel = db_chat_channel or await DBChatChannel.get_channel(chat_key=chat_key)
        preset = await db_chat_channel.get_preset()
        # 说这句话的人设：带本轮令牌的发送由 `universal_chat_service` 在发送期间记下（见
        # `persona_stage.sending_as`，适配器自己落库的也走这里）——客串那一轮记客串，主演轮记本轮开头
        # 的主演（一轮中途换了人设时仍记旧的）；其余（不带 ctx 的手发、公告、命令输出）都是当时的主演。
        # 内置默认人设没有行 ID，记 NULL。
        sending = persona_stage.current_send_speaker()
        if sending is not None:
            speaker_preset_id: Optional[int] = sending.preset_id if sending.preset_id > 0 else None
            speaker_name = sending.name or preset.name
        else:
            lead_id = getattr(preset, "id", None)
            speaker_preset_id = lead_id if isinstance(lead_id, int) and lead_id > 0 else None
            speaker_name = preset.name

        if isinstance(agent_messages, str):
            agent_messages = [AgentMessageSegment(type=AgentMessageSegmentType.TEXT, content=agent_messages)]

        if normalize_at_markup:
            for msg in agent_messages:
                if msg.type == AgentMessageSegmentType.TEXT:
                    msg.content = normalize_malformed_at_markup(msg.content)

        content_text = convert_agent_message_to_prompt(agent_messages)

        content_data = []
        for msg in agent_messages:
            if msg.type in (AgentMessageSegmentType.FILE, AgentMessageSegmentType.IMAGE):
                # 使用magic库检测文件MIME类型
                file_path = Path(msg.content)
                if file_path.exists():
                    mime_type = magic.from_file(str(file_path), mime=True)
                    # 复制文件到uploads目录
                    local_path, file_name = await copy_to_upload_dir(
                        str(file_path),
                        file_name=file_path.name,
                        from_chat_key=chat_key,
                    )

                    if msg.type == AgentMessageSegmentType.IMAGE or mime_type.startswith("image/"):
                        content_data.append(
                            {
                                "type": "image",
                                "text": "",
                                "file_name": file_name,
                                "local_path": local_path,
                                "remote_url": "",
                            },
                        )
                    else:
                        content_data.append(
                            {
                                "type": "file",
                                "text": f"[File: {file_name}]",
                                "file_name": file_name,
                                "local_path": local_path,
                                "remote_url": "",
                            },
                        )
            elif msg.type == AgentMessageSegmentType.TEXT:
                # 处理 AI 生成的 @提及 [@id:qq_id@]
                text = msg.content
                matches = list(AT_MARKUP_PATTERN.finditer(text))

                if matches:
                    # 有 AI 标记，需要解析并替换
                    last_end = 0
                    for match in matches:
                        # 添加标记前的文本
                        if match.start() > last_end:
                            text_before = text[last_end : match.start()]
                            if text_before.strip():
                                content_data.append(
                                    {
                                        "type": "text",
                                        "text": text_before,
                                    }
                                )

                        # 从用户管理里查询昵称
                        qq_id = match.group("uid")
                        marked_nickname = match.group("nickname")
                        user = await DBUser.get_by_union_id(
                            adapter_key=db_chat_channel.adapter_key,
                            platform_userid=qq_id,
                        )

                        nickname = marked_nickname or (user.username if user else f"User_{qq_id}")
                        content_data.append(
                            {
                                "type": "at",
                                "text": f"@{nickname}",
                                "target_platform_userid": qq_id,
                                "target_nickname": nickname,
                            }
                        )

                        last_end = match.end()

                    # 添加最后的文本
                    if last_end < len(text):
                        text_after = text[last_end:]
                        if text_after.strip():
                            content_data.append(
                                {
                                    "type": "text",
                                    "text": text_after,
                                }
                            )
                else:
                    # 没有 AI 标记，直接添加
                    content_data.append(
                        {
                            "type": "text",
                            "text": text,
                        },
                    )

        platform_userid = ""
        try:
            adapter = adapter_utils.get_adapter(db_chat_channel.adapter_key)
        except AdapterUnavailableError as e:
            logger.warning(f"[message_service] 写入 bot 消息时适配器不可用，使用空 platform_userid: {e}")
        else:
            platform_userid = (await adapter.get_self_info(chat_key)).user_id

        if persist:
            await DBChatMessage.create(
                message_id=plt_response.message_id if plt_response and plt_response.message_id else "",
                sender_id=-1,
                sender_name=speaker_name,
                sender_nickname=speaker_name,
                adapter_key=db_chat_channel.adapter_key,
                instance_key=db_chat_channel.instance_key,
                platform_userid=platform_userid,
                is_tome=0,
                is_recalled=False,
                chat_key=chat_key,
                chat_type=db_chat_channel.chat_type,
                content_text=content_text,
                content_data=json.dumps(content_data, ensure_ascii=False),
                raw_cq_code="",
                # 来源标记：管理类动作的插话检查据此认出 Bot 自己的发言（见 `round_admin`）
                ext_data=json.dumps(
                    {
                        **PlatformMessageExt(ref_msg_id=ref_msg_id or "").model_dump(),
                        HOST_ORIGIN_EXT_KEY: HOST_ORIGIN_BOT_REPLY,
                    },
                    ensure_ascii=False,
                ),
                send_timestamp=int(time.time()),
                speaker_preset_id=speaker_preset_id,
            )

            # 通知记忆调度器（非阻塞）
            asyncio.create_task(
                _notify_memory_scheduler(
                    channel=db_chat_channel,
                    content_length=len(content_text),
                ),
            )

        # 广播消息到所有订阅者 - 构建 ChatMessage 对象用于广播
        broadcast_message = ChatMessage(
            message_id=plt_response.message_id if plt_response and plt_response.message_id else "",
            sender_id="-1",
            sender_name=speaker_name,
            sender_nickname=speaker_name,
            adapter_key=db_chat_channel.adapter_key,
            instance_key=db_chat_channel.instance_key,
            platform_userid=platform_userid,
            is_tome=0,
            is_recalled=False,
            chat_key=chat_key,
            chat_type=ChatType(db_chat_channel.chat_type),
            content_text=content_text,
            content_data=content_data,
            raw_cq_code="",
            ext_data={},
            send_timestamp=int(time.time()),
        )
        await message_broadcaster.publish(chat_key, broadcast_message)

        # 同时广播频道更新事件，使频道列表实时更新
        await channel_broadcaster.publish_update(
            event_type="updated",
            chat_key=chat_key,
            channel_name=db_chat_channel.channel_name,
            is_active=db_chat_channel.is_active,
            status=db_chat_channel.channel_status,
        )

    async def push_system_message(
        self,
        chat_key: str,
        agent_messages: Union[str, List[AgentMessageSegment]],
        trigger_agent: bool = False,
        db_chat_channel: Optional[DBChatChannel] = None,
        *,
        from_round_sandbox: bool = False,
        bot_notice: bool = False,
    ):
        """推送系统消息

        Args:
            from_round_sandbox: 只有 RPC 落回合沙盒调插件方法的普通返回值时置真（`routers/rpc.py`）。
                置真的行带 `HOST_ORIGIN_SANDBOX_RESULT` 标记，管理类动作的插话检查不把它算作别人说的；
                插件、定时任务、通知事件推来的系统消息不带标记，算插话。
            bot_notice: Bot 发消息时内置插件同步推的固定提示（basic 的重复 / 相似提醒）置真，
                落库带 `HOST_ORIGIN_BOT_NOTICE` 标记，同样不算插话。正文必须是写死的文案。
        """
        logger.info(f"Pushing System Message To Chat {chat_key}")
        db_chat_channel = db_chat_channel or await DBChatChannel.get_channel(chat_key=chat_key)

        # 与 `push_human_message` 同层同理由：定时任务、通知事件、沙盒方法回执都从这里进来，
        # 都绕开 collector。挡在最前面才能同时挡住插件的 `on_system_message` 挂载点与消息落库，
        # 只挡 `schedule_agent_task` 的话这两样对被停用的实例照样发生。
        if not await DBAdapterInstance.is_instance_active(db_chat_channel.adapter_key, db_chat_channel.instance_key):
            logger.debug(f"实例或其所属租户已停用，丢弃系统消息: chat_key={chat_key}")
            return

        if isinstance(agent_messages, str):
            agent_messages = [AgentMessageSegment(type=AgentMessageSegmentType.TEXT, content=agent_messages)]

        content_text = convert_agent_message_to_prompt(agent_messages)

        ctx: AgentCtx = await AgentCtx.create_by_chat_key(chat_key=chat_key)

        signal = await plugin_collector.handle_on_system_message(ctx, content_text)
        if signal == MsgSignal.BLOCK_ALL:
            logger.info(f"系统消息 {content_text} 被插件阻止响应，跳过本次处理...")
            return

        host_origin_ext: Dict[str, Any] = {}
        if from_round_sandbox:
            host_origin_ext = {HOST_ORIGIN_EXT_KEY: HOST_ORIGIN_SANDBOX_RESULT}
        elif bot_notice:
            host_origin_ext = {HOST_ORIGIN_EXT_KEY: HOST_ORIGIN_BOT_NOTICE}
        await DBChatMessage.create(
            message_id="",
            sender_id=-1,
            sender_name="SYSTEM",
            sender_nickname="SYSTEM",
            adapter_key=db_chat_channel.adapter_key,
            instance_key=db_chat_channel.instance_key,
            platform_userid="0",
            is_tome=1 if trigger_agent else 0,
            is_recalled=False,
            chat_key=chat_key,
            chat_type=db_chat_channel.chat_type,
            content_text=content_text,
            content_data=json.dumps([], ensure_ascii=False),
            raw_cq_code="",
            ext_data=json.dumps(host_origin_ext, ensure_ascii=False),
            send_timestamp=int(time.time()),
        )

        # 广播消息到所有订阅者 - 构建 ChatMessage 对象用于广播
        broadcast_message = ChatMessage(
            message_id="",
            sender_id="-1",
            sender_name="SYSTEM",
            sender_nickname="SYSTEM",
            adapter_key=db_chat_channel.adapter_key,
            instance_key=db_chat_channel.instance_key,
            platform_userid="0",
            is_tome=1 if trigger_agent else 0,
            is_recalled=False,
            chat_key=chat_key,
            chat_type=ChatType(db_chat_channel.chat_type),
            content_text=content_text,
            content_data=[],
            raw_cq_code="",
            ext_data={},
            send_timestamp=int(time.time()),
        )
        await message_broadcaster.publish(chat_key, broadcast_message)

        # 同时广播频道更新事件，使频道列表实时更新
        await channel_broadcaster.publish_update(
            event_type="updated",
            chat_key=chat_key,
            channel_name=db_chat_channel.channel_name,
            is_active=db_chat_channel.is_active,
            status=db_chat_channel.channel_status,
        )

        if trigger_agent or signal == MsgSignal.FORCE_TRIGGER:
            await self._trigger_after_push(
                chat_key,
                db_chat_channel,
                ctx,
                signal,
                f"系统消息 {content_text}",
                trigger_kind=TRIGGER_KIND_SYSTEM_PUSH,
            )

    async def _trigger_after_push(
        self,
        chat_key: str,
        db_chat_channel: DBChatChannel,
        ctx: AgentCtx,
        signal: MsgSignal,
        label: str,
        *,
        trigger_kind: str,
    ) -> None:
        """插件推送之后触发 Agent 的闸门：频道禁用、旁观模式、插件阻止触发时都不触发

        `trigger_kind` 区分「系统消息推来的」与「外部内容推来的」：两者都不是人类说的，
        运维工具因此都不可用，但审计与排查时要分得清是哪一种。
        """
        if not db_chat_channel.is_active:
            logger.info(f"聊天频道 {chat_key} 已被禁用，跳过本次处理...")
            return

        if db_chat_channel.observe_mode:
            logger.info(f"聊天频道 {chat_key} 处于旁观模式，跳过 Agent 触发...")
            return
        if signal not in [MsgSignal.CONTINUE, MsgSignal.FORCE_TRIGGER]:
            logger.info(f"{label} 被插件阻止触发，跳过本次处理...")
            return
        await self.schedule_agent_task(
            chat_key=chat_key,
            ctx=ctx,
            trigger=RoundTrigger(
                kind=trigger_kind,
                adapter_key=str(db_chat_channel.adapter_key or ""),
                instance_key=str(db_chat_channel.instance_key or ""),
            ),
        )

    async def push_untrusted_message(
        self,
        chat_key: str,
        result: UntrustedToolResult,
        trigger_agent: bool = False,
        db_chat_channel: Optional[DBChatChannel] = None,
    ) -> None:
        """插件主动推送外部内容（CC 的执行结果、GitHub 事件……），可选触发 Agent

        `push_system_message` 落的是 SYSTEM 消息，而提示词要求模型信任 SYSTEM 消息，外部内容不能走那条路。
        这里落库与 `push_tool_result` 相同：身份不是 SYSTEM，正文只进不可信块、渲染时用当轮令牌包裹，
        `content_text` 只放可信摘要。插件自己写的引导语放 `summary`，外部正文放 `body`。

        其余与 `push_system_message` 一致：实例停用即丢弃，经过 `on_system_message` 挂载点（挂载点只看得到
        可信摘要），触发时同样受频道禁用、旁观模式、插件阻止的约束。
        """
        db_chat_channel = db_chat_channel or await DBChatChannel.get_channel(chat_key=chat_key)
        if not await DBAdapterInstance.is_instance_active(db_chat_channel.adapter_key, db_chat_channel.instance_key):
            logger.debug(f"实例或其所属租户已停用，丢弃推送的外部内容: chat_key={chat_key}")
            return

        if len(result.body) > MAX_TOOL_RESULT_BODY_CHARS:
            # 与 RPC 出口同一条硬底线，见 `MAX_TOOL_RESULT_BODY_CHARS`
            result = replace(result, body=result.body[:MAX_TOOL_RESULT_BODY_CHARS] + TRUNCATION_MARK)
        if result.history_body is not None and len(result.history_body) > MAX_TOOL_RESULT_BODY_CHARS:
            result = replace(result, history_body=result.history_body[:MAX_TOOL_RESULT_BODY_CHARS] + TRUNCATION_MARK)

        ctx: AgentCtx = await AgentCtx.create_by_chat_key(chat_key=chat_key)
        signal = await plugin_collector.handle_on_system_message(ctx, result.summary)
        if signal == MsgSignal.BLOCK_ALL:
            logger.info(f"推送的 {result.kind} 被插件阻止响应，跳过本次处理...")
            return

        await self._record_untrusted_result(chat_key, db_chat_channel, result)
        await channel_broadcaster.publish_update(
            event_type="updated",
            chat_key=chat_key,
            channel_name=db_chat_channel.channel_name,
            is_active=db_chat_channel.is_active,
            status=db_chat_channel.channel_status,
        )

        if trigger_agent or signal == MsgSignal.FORCE_TRIGGER:
            await self._trigger_after_push(
                chat_key,
                db_chat_channel,
                ctx,
                signal,
                f"推送的 {result.kind}",
                trigger_kind=TRIGGER_KIND_UNTRUSTED_PUSH,
            )

    async def push_tool_result(self, chat_key: str, result: UntrustedToolResult) -> None:
        """落一条不可信的工具结果

        身份既不是 SYSTEM（提示词要求模型信任它）也不是 Bot（会占回复配额）。正文存在消息段里，
        不带令牌，渲染时才包裹；`content_text` 只放可信摘要，记忆整理与好感评估读的是它。
        """
        db_chat_channel = await DBChatChannel.get_channel(chat_key=chat_key)
        if not await DBAdapterInstance.is_instance_active(db_chat_channel.adapter_key, db_chat_channel.instance_key):
            logger.debug(f"实例或其所属租户已停用，丢弃工具结果: chat_key={chat_key}")
            return
        # 只有 RPC 调这里（回合沙盒调插件方法的返回值）：带来源标记，说明它是本轮沙盒拿回来的。
        # 正文是外部内容，管理类动作的执行前检查不因这个标记放过它（见 `round_admin`）
        await self._record_untrusted_result(
            chat_key,
            db_chat_channel,
            result,
            ext_data={HOST_ORIGIN_EXT_KEY: HOST_ORIGIN_SANDBOX_RESULT},
        )

    async def _record_untrusted_result(
        self,
        chat_key: str,
        db_chat_channel: DBChatChannel,
        result: UntrustedToolResult,
        *,
        ext_data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """落库并广播一条不可信结果行（`push_tool_result` 与 `push_untrusted_message` 共用）

        落库与广播的都是 `stored_body`：插件设了 `history_body` 时，完整正文只在本轮交给模型，
        聊天记录、消息接口与之后轮次的历史里看不到它。

        `ext_data` 只有 `push_tool_result` 传（来源标记）；插件主动推送的外部内容不带标记，
        管理类动作的插话检查把它算作插话。
        """
        ext = dict(ext_data or {})
        segment = ChatMessageSegmentUntrusted(
            type=ChatMessageSegmentType.UNTRUSTED,
            text=result.stored_body,
            kind=result.kind,
            summary=result.summary,
            attrs=result.attrs,
        )
        identity = {
            "message_id": "",
            "sender_name": TOOL_RESULT_SENDER_NAME,
            "sender_nickname": TOOL_RESULT_SENDER_NAME,
            "adapter_key": db_chat_channel.adapter_key,
            "instance_key": db_chat_channel.instance_key,
            "platform_userid": TOOL_RESULT_SENDER_ID,
            "is_tome": 0,
            "is_recalled": False,
            "chat_key": chat_key,
            "content_text": result.summary,
            "raw_cq_code": "",
            "send_timestamp": int(time.time()),
        }
        await DBChatMessage.create(
            sender_id=TOOL_RESULT_SENDER_ID,
            chat_type=db_chat_channel.chat_type,
            content_data=json.dumps([segment.model_dump()], ensure_ascii=False),
            ext_data=json.dumps(ext, ensure_ascii=False),
            **identity,
        )
        await message_broadcaster.publish(
            chat_key,
            ChatMessage(
                sender_id=TOOL_RESULT_SENDER_ID,
                chat_type=ChatType(db_chat_channel.chat_type),
                content_data=[segment],
                ext_data=ext,
                **identity,
            ),
        )


# 全局消息服务实例
message_service = MessageService()
