"""
# 管理类工具 (Admin Tools)

频道管理员直接跟 Bot 说「把本群的某某插件关了 / 打开」，Bot 照做。

## 谁能用

只看宿主记下的事实：**这一轮恰好由一个人的消息发起，这个人明示在叫 Bot（@、私聊、句首喊名字等），
并且他是本频道的管理员（群主 / 群管理、被授权的人）或超级用户**。与人设切换插件的模型工具同一条判据。
模型说什么都不算数；一轮里有两个人说话、或混着定时器与系统推送时，分不清是谁的要求，一律不执行；
随机搭话、关键词、通知事件、@全体成员 开的轮次也不执行。开关插件之前还会再查一次：这一批触发到达以后
频道里有别人发过消息、有系统或插件推来的消息，或者这一轮 Bot 已经读过外部内容（网页、搜索结果、
插件拿回来的文字，里面可能夹着冒充管理员的要求），就不执行，请管理员重新单独说一次。

授权不成立的那一轮，这几个方法根本不交给模型：方法清单与提示词都与插件未启用时一样。

## 能做什么

- 列出本频道能在聊天里开关的插件与当前状态；
- 在本频道打开 / 关闭一个插件。

只改本频道这一层（与后台频道插件页的会话层覆盖是同一份），不碰实例与全局开关。
平台方全局关掉的、实例层或后台关掉的插件，聊天里打不开；基础交互、插件激活调度器、消息撤回、
群管理和本插件自己在保护名单里，聊天里不能开关。

## 留痕

每次开关（包括被拒绝的）都记进总后台「运维审计」页，来源是「管理类工具」。

## 启用

本插件默认不启用：平台方在插件管理里全局打开后才生效。平台方没有全局打开时，租户在自己实例上单独打开
也拿不到这几个方法。
"""

from typing import List

from nekro_agent.api import i18n
from nekro_agent.api.plugin import NekroPlugin, SandboxMethodType
from nekro_agent.api.schemas import AgentCtx
from nekro_agent.services.admin_tools.framework import admin_round_open, require_admin, run_admin_action
from nekro_agent.services.admin_tools.plugin_toggle import disable_in_chat, enable_in_chat, list_toggleable
from nekro_agent.services.agent.round_admin import mark_host_fact_method

plugin = NekroPlugin(
    name="管理类工具",
    module_name="admin_tools",
    description="频道管理员可以让 Bot 开关本频道的插件",
    version="0.1.0",
    author="Akiyo_dayo",
    url="https://github.com/Akiyo-dayo/Nekro-Agent-ByAkiyo",
    i18n_name=i18n.i18n_text(zh_CN="管理类工具", en_US="Admin Tools"),
    i18n_description=i18n.i18n_text(
        zh_CN="频道管理员可以让 Bot 开关本频道的插件",
        en_US="Channel admins can ask the bot to turn this chat's plugins on or off",
    ),
    # 不可休眠：休眠的插件会以简介露出，而授权不成立的那一轮这里什么都不该露
    allow_sleep=False,
)
# 全量披露模式下，本轮一个方法都没交出来时整块不渲染（与激活调度器开着时一致）
plugin.hide_without_methods = True

TOOL_PLATFORM_OFF = "没有执行：管理类工具没有被平台方开放。"
TOOL_ON = "admin_tools:plugin_on"
TOOL_OFF = "admin_tools:plugin_off"


def _platform_enabled() -> bool:
    """平台方全局打开了本插件：租户在实例上单独打开不算（「全局关掉的插件不能开」对自己同样成立）"""
    from nekro_agent.core.config import config

    return plugin.key in config.PLUGIN_ENABLED


@plugin.mount_sandbox_method(SandboxMethodType.AGENT, "列出本频道可开关的插件")
# 清单是宿主按开关状态算出来的：回到模型眼前不算「读过外部内容」，列完接着开关是正常流程
@mark_host_fact_method
async def admin_list_plugins(_ctx: AgentCtx) -> str:
    """列出本频道能在聊天里开关的插件及当前状态

    只在这一轮向你说话的那个人要求查看或开关插件时调用。

    Returns:
        str: 插件清单，每行是 module_name、名字和开/关
    """
    if not _platform_enabled():
        raise ValueError(TOOL_PLATFORM_OFF)
    actor = await require_admin(_ctx)
    return await list_toggleable(actor, plugin.store)


@plugin.mount_sandbox_method(SandboxMethodType.BEHAVIOR, "在本频道打开插件")
async def admin_enable_plugin(_ctx: AgentCtx, plugin_name: str) -> str:
    """在本频道打开一个插件（只在本频道管理员本人这一轮明确要求时调用）

    宿主会核对提出要求的人是不是本频道管理员；不是、或插件被平台方/后台关掉时会报错且不改动，
    请如实转告，不要假装已经做了。改动从下一轮开始生效。

    Args:
        plugin_name (str): 插件的 module_name（见 admin_list_plugins）

    Returns:
        str: 结果说明
    """
    if not _platform_enabled():
        raise ValueError(TOOL_PLATFORM_OFF)
    return await run_admin_action(
        _ctx,
        tool=TOOL_ON,
        args={"plugin": plugin_name},
        action=lambda actor: enable_in_chat(actor, plugin_name, plugin.store),
    )


@plugin.mount_sandbox_method(SandboxMethodType.BEHAVIOR, "在本频道关闭插件")
async def admin_disable_plugin(_ctx: AgentCtx, plugin_name: str) -> str:
    """在本频道关闭一个插件（只在本频道管理员本人这一轮明确要求时调用）

    宿主会核对提出要求的人是不是本频道管理员；不是、或插件受保护时会报错且不改动，
    请如实转告，不要假装已经做了。改动从下一轮开始生效。

    Args:
        plugin_name (str): 插件的 module_name（见 admin_list_plugins）

    Returns:
        str: 结果说明
    """
    if not _platform_enabled():
        raise ValueError(TOOL_PLATFORM_OFF)
    return await run_admin_action(
        _ctx,
        tool=TOOL_OFF,
        args={"plugin": plugin_name},
        action=lambda actor: disable_in_chat(actor, plugin_name, plugin.store),
    )


@plugin.mount_collect_methods()
async def collect_admin_methods(_ctx: AgentCtx) -> List:
    """只在授权成立的那一轮交出方法；否则空表，插件块整块不渲染"""
    if not _platform_enabled():
        return []
    if not await admin_round_open(_ctx):
        return []
    return [admin_list_plugins, admin_enable_plugin, admin_disable_plugin]


__all__ = [
    "TOOL_OFF",
    "TOOL_ON",
    "TOOL_PLATFORM_OFF",
    "admin_disable_plugin",
    "admin_enable_plugin",
    "admin_list_plugins",
    "collect_admin_methods",
    "plugin",
]
