"""管理类工具的第一个动作：在本频道开关插件

## 只改当前频道这一层

只写会话层覆盖（`OverrideScope.SESSION`，键是当前会话的 `chat_key`），不碰实例层与全局开关。
写入走 `services/plugin/manager.set_plugin_scope_override`，与后台的会话层覆盖接口
（`PUT /plugins/scope/{instance_key}/{plugin_key}?chat_key=...`）同一个底层入口。

## 「开」只撤销聊天里关掉的

「开」从来不写 `True`，只清掉本频道这一层由聊天关掉的覆盖，让它回到上一层的状态，所以永远不会
把上一层没开的东西打开。在此之上明确拒绝：

- 插件不存在、没加载、当前适配器不支持（`not_found`）；
- 不在全局 `PLUGIN_ENABLED` 里——平台方全局关掉的，即使租户在自己实例上单独打开过（`platform_disabled`）；
- 实例层显式关掉（`instance_disabled`）：实例所有者在后台定的，频道这一层不能翻盘；
- 本频道这一层是后台关掉的（`backend_disabled`）：后台定的事聊天里不改。

哪些是聊天里关掉的：每次聊天里关掉一个插件，就在管理类工具插件自己的存储里给这个频道记一笔
（`CHAT_DISABLED_STORE_KEY`，值是插件键的 JSON 列表）。会话层是 `False` 但没有记录的，按后台关掉的处理。
「开」先看实际覆盖再看记录：后台把覆盖清掉之后留下的过期记录不会造成误开，并在下一次「开」时顺手清掉。
后台对本频道这个插件的会话层覆盖做任何一次写入（开、关、清掉），都先调 `forget_chat_disabled` 把记录删掉
（`routers/plugins.py`）：后台表过态，这一格就归后台管，后台再关上时聊天里开不了。

## 「关」只收窄

「关」写会话层 `False`，只在会话层原本没有覆盖、插件在本频道当前生效时允许——这样「开」把它清回
`None` 一定能还原原状。例外：

- 保护名单 `PROTECTED_PLUGIN_MODULES`；
- 平台方全局没开的插件：它在本频道生效只可能是实例层或后台的会话层打开的，聊天里关掉以后「开」
  会因为全局没开被拒，后台原来的设置也被覆盖了。这类插件「关」与「开」都回「没有这个插件可用」，
  回显用户写的原文——不生效时回「本来就关着」会说出它在进程里加载着（可能是别的租户在用），
  借这句话就能探测别人开了哪些插件。清单里也不列；
- 会话层已经是 `True`（`backend_enabled`）：只可能是后台在本频道单独打开的（聊天里的「开」从不写 `True`）。
  聊天里关掉会覆盖后台那笔设置；实例层关着时「开」又会因为实例层被拒，关了就开不回来。所以拒绝，
  请找有后台权限的人，清单里也不列。
写覆盖在前、记录在后：记录写失败时这个覆盖会被当成后台关掉的，聊天里开不回来——是收紧的方向。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, List, Optional, Protocol, Set

from nekro_agent.services.plugin.scope import (
    OverrideScope,
    PluginScopeState,
    get_scope_overrides,
    resolve_plugin_scope_state,
)
from nekro_agent.tools.untrusted_content import echo_inline

from .framework import AdminActor, AdminResult

if TYPE_CHECKING:
    from nekro_agent.services.plugin.base import NekroPlugin

# 保护名单（按 module_name）：聊天里既关不掉也不能开，也不出现在可开关清单里。后台照常能动
PROTECTED_PLUGIN_MODULES = frozenset(
    {
        "admin_tools",  # 管理类工具自己：关掉以后聊天里就再也开不回来
        "basic",  # 发消息、发图的基础能力：关掉 Bot 就哑了
        "plugin_activation",  # 提示词披露的调度器：关掉整个频道退回全量披露
        "message_recall",  # 撤回误发的密码、私钥等敏感信息
        "judgement",  # 群管理（临时禁言）
    },
)

# 「本频道哪些插件是聊天里关掉的」在插件存储里的键
CHAT_DISABLED_STORE_KEY = "chat_disabled"

REFUSE_NOT_FOUND = "not_found"
REFUSE_PLATFORM_DISABLED = "platform_disabled"
REFUSE_INSTANCE_DISABLED = "instance_disabled"
REFUSE_BACKEND_DISABLED = "backend_disabled"
REFUSE_BACKEND_ENABLED = "backend_enabled"
REFUSE_PROTECTED = "protected"

# 管理类工具插件的键：`chat_disabled` 记录存在它的插件存储里（`plugins/builtin/admin_tools.py`）。
# 后台路由要在插件没加载时也能清记录，所以按键直接查存储表，不经插件对象
ADMIN_TOOLS_PLUGIN_KEY = "Akiyo_dayo.admin_tools"

NOT_AVAILABLE_TEXT = (
    "没有执行：本频道没有 {name} 这个插件可用（不存在，或平台方没有开放）。可以先查看可开关的插件清单。"
)
INSTANCE_DISABLED_TEXT = "没有执行：{name} 是在本实例这一层关掉的，频道里不能单独打开。请联系实例管理员。"
BACKEND_DISABLED_TEXT = "没有执行：{name} 是在后台关掉的，聊天里不能打开。请联系有后台权限的人。"
BACKEND_ENABLED_TEXT = (
    "没有执行：{name} 是后台为本频道单独打开的，聊天里关掉会覆盖后台的设置、之后也不一定开得回来，"
    "所以聊天里不能关。请联系有后台权限的人。"
)
PROTECTED_TEXT = "没有执行：{name} 是受保护的插件，不能在聊天里开关。"

LIST_LIMIT = 60


class ChatStore(Protocol):
    """插件存储里本动作用到的三个方法（`PluginStore` 满足它）"""

    async def get(self, chat_key: str = "", user_key: str = "", store_key: str = "") -> Optional[str]: ...

    async def set(self, chat_key: str = "", user_key: str = "", store_key: str = "", value: str = "") -> Any: ...

    async def delete(self, chat_key: str = "", user_key: str = "", store_key: str = "") -> Any: ...


def _globally_enabled(plugin_key: str) -> bool:
    from nekro_agent.core.config import config

    return plugin_key in config.PLUGIN_ENABLED


def _find_plugin(wanted: str) -> Optional["NekroPlugin"]:
    """按 module_name 或插件键找已加载的插件"""
    from nekro_agent.services.plugin.collector import plugin_collector

    text = str(wanted or "").strip()
    if not text:
        return None
    return plugin_collector.get_plugin(text) or plugin_collector.get_plugin_by_module_name(text)


def _usable_here(plugin: "NekroPlugin", adapter_key: str) -> bool:
    """进程里活着，且当前适配器能用"""
    if not plugin.is_enabled:
        return False
    return not (plugin.support_adapter and adapter_key not in plugin.support_adapter)


def _state(plugin: "NekroPlugin", actor: AdminActor) -> PluginScopeState:
    return resolve_plugin_scope_state(
        plugin.key,
        _globally_enabled(plugin.key),
        get_scope_overrides(OverrideScope.INSTANCE, actor.instance_key),
        get_scope_overrides(OverrideScope.SESSION, actor.chat_key),
    )


async def _chat_disabled(store: ChatStore, chat_key: str) -> Set[str]:
    raw = await store.get(chat_key=chat_key, store_key=CHAT_DISABLED_STORE_KEY)
    if not raw:
        return set()
    try:
        value = json.loads(raw)
    except ValueError:
        return set()
    return {str(item) for item in value} if isinstance(value, list) else set()


async def _save_chat_disabled(store: ChatStore, chat_key: str, keys: Set[str]) -> None:
    if keys:
        await store.set(chat_key=chat_key, store_key=CHAT_DISABLED_STORE_KEY, value=json.dumps(sorted(keys)))
    else:
        await store.delete(chat_key=chat_key, store_key=CHAT_DISABLED_STORE_KEY)


def _label(plugin: "NekroPlugin") -> str:
    return f"{plugin.module_name}（{echo_inline(plugin.name, 40)}）"


async def _write_override(actor: AdminActor, plugin_key: str, enabled: Optional[bool]) -> None:
    from nekro_agent.services.plugin.manager import set_plugin_scope_override

    ok, error = await set_plugin_scope_override(OverrideScope.SESSION, actor.chat_key, plugin_key, enabled)
    if not ok:
        raise RuntimeError(error or "插件作用域覆盖写入失败")


async def list_toggleable(actor: AdminActor, store: ChatStore) -> str:
    """本频道能在聊天里开关的插件与当前状态

    列出：当前生效、会话层没有覆盖的（可以关），以及聊天里关掉、现在能开回来的。保护名单、平台方没开放的、
    后台或实例层关掉的、后台在本频道单独打开的不列。
    """
    from nekro_agent.services.plugin.collector import plugin_collector

    marked = await _chat_disabled(store, actor.chat_key)
    lines: List[str] = []
    for plugin in sorted(plugin_collector.get_all_plugins(), key=lambda item: item.module_name):
        if plugin.module_name in PROTECTED_PLUGIN_MODULES or not _usable_here(plugin, actor.adapter_key):
            continue
        if not _globally_enabled(plugin.key):
            # 平台方全局没开的，聊天里开也开不了、关也不让关，不列
            continue
        state = _state(plugin, actor)
        if state.enabled:
            if state.session_override is not True:
                # 后台在本频道单独打开的聊天里关不了，不列
                lines.append(f"- {_label(plugin)}：开")
        elif (
            state.session_override is False
            and plugin.key in marked
            and state.global_enabled
            and state.instance_override is not False
        ):
            lines.append(f"- {_label(plugin)}：关")
    if not lines:
        return "本频道现在没有能在聊天里开关的插件。"
    shown = lines[:LIST_LIMIT]
    more = f"\n……还有 {len(lines) - len(shown)} 个没列出" if len(lines) > len(shown) else ""
    return "本频道可在聊天里开关的插件（module_name：状态）：\n" + "\n".join(shown) + more


async def enable_in_chat(actor: AdminActor, wanted: str, store: ChatStore) -> AdminResult:
    """在本频道打开一个插件：只撤销聊天里关掉的那一笔覆盖"""
    shown = echo_inline(wanted, 64)
    plugin = _find_plugin(wanted)
    if plugin is None or not _usable_here(plugin, actor.adapter_key):
        return AdminResult(NOT_AVAILABLE_TEXT.format(name=shown), f"没有找到可用的插件 {shown}", REFUSE_NOT_FOUND)
    name = _label(plugin)
    if plugin.module_name in PROTECTED_PLUGIN_MODULES:
        return AdminResult(PROTECTED_TEXT.format(name=name), f"{plugin.key} 在保护名单里", REFUSE_PROTECTED)
    if not _globally_enabled(plugin.key):
        return AdminResult(
            NOT_AVAILABLE_TEXT.format(name=shown), f"{plugin.key} 平台方全局关闭", REFUSE_PLATFORM_DISABLED
        )

    state = _state(plugin, actor)
    if state.instance_override is False:
        return AdminResult(
            INSTANCE_DISABLED_TEXT.format(name=name), f"{plugin.key} 实例层关闭", REFUSE_INSTANCE_DISABLED
        )

    marked = await _chat_disabled(store, actor.chat_key)
    if state.enabled:
        if plugin.key in marked:
            # 后台把覆盖清掉之后留下的过期记录，顺手清掉
            await _save_chat_disabled(store, actor.chat_key, marked - {plugin.key})
        return AdminResult(f"{name} 在本频道本来就是开着的，没有改动。", f"{plugin.key} 本来就开着，没有改动")
    if plugin.key not in marked:
        return AdminResult(
            BACKEND_DISABLED_TEXT.format(name=name), f"{plugin.key} 是后台关掉的", REFUSE_BACKEND_DISABLED
        )

    await _write_override(actor, plugin.key, None)
    await _save_chat_disabled(store, actor.chat_key, marked - {plugin.key})
    return AdminResult(f"已在本频道打开 {name}，从下一轮开始生效。", f"已在本频道打开 {plugin.key}")


async def disable_in_chat(actor: AdminActor, wanted: str, store: ChatStore) -> AdminResult:
    """在本频道关闭一个插件：写会话层 `False`，并记下这是聊天里关的"""
    shown = echo_inline(wanted, 64)
    plugin = _find_plugin(wanted)
    if plugin is None or not _usable_here(plugin, actor.adapter_key):
        return AdminResult(NOT_AVAILABLE_TEXT.format(name=shown), f"没有找到可用的插件 {shown}", REFUSE_NOT_FOUND)
    name = _label(plugin)
    if plugin.module_name in PROTECTED_PLUGIN_MODULES:
        return AdminResult(PROTECTED_TEXT.format(name=name), f"{plugin.key} 在保护名单里", REFUSE_PROTECTED)
    if not _globally_enabled(plugin.key):
        # 平台方全局没开的插件聊天里不碰：它在本频道生效只可能是实例层或后台的会话层打开的，
        # 关掉以后「开」会因为全局没开被拒、后台原来的设置也被覆盖了；它在本频道不生效时，
        # 「本来就关着」又会说出这个插件在进程里加载着（可能是别的租户在用）。两种都回「没有可用」，
        # 回显用户写的原文，与插件不存在逐字相同
        return AdminResult(
            NOT_AVAILABLE_TEXT.format(name=shown), f"{plugin.key} 平台方全局关闭", REFUSE_PLATFORM_DISABLED
        )

    state = _state(plugin, actor)
    if not state.enabled:
        return AdminResult(f"{name} 在本频道本来就是关着的，没有改动。", f"{plugin.key} 本来就关着，没有改动")
    if state.session_override is True:
        # 聊天里的「开」从不写 True：会话层的 True 只可能是后台写的。关掉会覆盖它，
        # 实例层关着时「开」还会被实例层拦住——关了就开不回来
        return AdminResult(
            BACKEND_ENABLED_TEXT.format(name=name), f"{plugin.key} 是后台在本频道单独打开的", REFUSE_BACKEND_ENABLED
        )

    await _write_override(actor, plugin.key, False)
    marked = await _chat_disabled(store, actor.chat_key)
    await _save_chat_disabled(store, actor.chat_key, marked | {plugin.key})
    return AdminResult(
        f"已在本频道关闭 {name}，从下一轮开始生效。想开回来，管理员再说一声就行。",
        f"已在本频道关闭 {plugin.key}",
    )


async def forget_chat_disabled(chat_key: str, plugin_key: str) -> None:
    """后台写了本频道这个插件的会话层覆盖：从「聊天里关掉的」记录里删掉它

    后台的任何一次写入（开、关、清掉）都调：后台对这一格表过态，这一格就归后台管。不删的话，
    「聊天里关 → 后台开 → 后台再关」之后，聊天里的「开」会看到旧记录，把后台定的「关」清掉。

    在写覆盖**之前**调：删记录成功、写覆盖失败时，这个插件只是从「聊天里能开回来」变成「后台关的」，
    是收紧的方向；反过来就可能留下一条能翻掉后台决定的记录。按键直接查存储表，管理类工具插件没加载时也清得掉。
    出错照常抛出，由调用方让这次后台写入失败。
    """
    from nekro_agent.models.db_plugin_data import DBPluginData

    if not chat_key or not plugin_key:
        return
    rows = await DBPluginData.filter(
        plugin_key=ADMIN_TOOLS_PLUGIN_KEY,
        target_chat_key=chat_key,
        target_user_id="",
        data_key=CHAT_DISABLED_STORE_KEY,
    )
    for row in rows:
        try:
            value = json.loads(row.data_value or "")
        except ValueError:
            continue
        if not isinstance(value, list) or plugin_key not in {str(item) for item in value}:
            continue
        kept = sorted({str(item) for item in value} - {plugin_key})
        if kept:
            await DBPluginData.filter(id=row.id).update(data_value=json.dumps(kept))
        else:
            await row.delete()


__all__ = [
    "ADMIN_TOOLS_PLUGIN_KEY",
    "CHAT_DISABLED_STORE_KEY",
    "PROTECTED_PLUGIN_MODULES",
    "REFUSE_BACKEND_DISABLED",
    "REFUSE_BACKEND_ENABLED",
    "REFUSE_INSTANCE_DISABLED",
    "REFUSE_NOT_FOUND",
    "REFUSE_PLATFORM_DISABLED",
    "REFUSE_PROTECTED",
    "ChatStore",
    "disable_in_chat",
    "enable_in_chat",
    "forget_chat_disabled",
    "list_toggleable",
]
