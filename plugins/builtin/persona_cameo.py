"""
# 客串留场 (Persona Cameo)

多角色同台：频道配了客串名单、客串被点名或被提到出来说话时，这个插件给她一个 `stay_on_stage`，
让她自己决定这一轮说完要不要留下来。

## 用法

不用手动调用。总开关 `PERSONA_CAMEO_ENABLED` 打开、频道配了客串名单之后，客串那一轮的模型会看到
这个方法；主演那一轮、没开客串的频道都看不到它，提示词里也没有这个插件的任何文字。

不启用这个插件时客串照样能出场，只是说完一轮就退场。

## 留多久

留不留由客串按剧情决定，上限由宿主管：一次在场最多 `PERSONA_CAMEO_MAX_STAY_ROUNDS` 轮（默认 3）、
`PERSONA_CAMEO_MAX_STAY_SECONDS` 秒（默认 600），到了就退场，下一轮回到主演。有人点名主演、
管理员发 `/cameo 下场` 时也会退场。

管理命令 `/cameo` 是内置命令，不在这个插件里。
"""

from typing import List

from nekro_agent.api import i18n
from nekro_agent.api.plugin import NekroPlugin, SandboxMethodType
from nekro_agent.api.schemas import AgentCtx
from nekro_agent.services import persona_stage

plugin = NekroPlugin(
    name="客串留场",
    module_name="persona_cameo",
    description="多角色同台：让客串自己决定说完要不要留下来",
    version="0.1.0",
    author="Akiyo_dayo",
    url="https://github.com/Akiyo-dayo/Nekro-Agent-ByAkiyo",
    i18n_name=i18n.i18n_text(zh_CN="客串留场", en_US="Persona Cameo"),
    i18n_description=i18n.i18n_text(
        zh_CN="多角色同台：让客串自己决定说完要不要留下来",
        en_US="Multi-persona stage: lets a cameo decide whether to stay after speaking",
    ),
)
# 只在客串那一轮交出方法；其余轮次整块不渲染，提示词与不装这个插件时相同
plugin.hide_without_methods = True

STAY_REFUSED = "你现在不是在客串，没有可以留下的舞台。"


@plugin.mount_sandbox_method(SandboxMethodType.TOOL, "客串留场")
async def stay_on_stage(_ctx: AgentCtx) -> str:
    """客串说完这一轮后留下来，下一次有人叫 Bot 时仍由你说

    只有你是客串（舞台说明里写着「你现在是 X，在这个频道客串」）时才有用。不调用的话，这一轮说完你会
    自动退场、回到主演。留场有上限：到了上限会被宿主请下场，返回值会告诉你还能留多久。

    Returns:
        str: 宿主的答复（留下了 / 已经到上限）

    Example:
        stay_on_stage()
    """
    code, speaker = persona_stage.request_stay(str(getattr(_ctx, "one_time_code", "") or ""))
    if code == persona_stage.STAY_NOT_CAMEO or speaker is None:
        raise ValueError(STAY_REFUSED)
    if code == persona_stage.STAY_AT_CAP:
        return "已经到留场上限了，这一轮说完你会退场，下一轮回到主演。"
    remaining = max(0, speaker.max_rounds - speaker.round_index)
    return f"好的，这一轮说完你会留下来；这次在场最多还能再说 {remaining} 轮。"


@plugin.mount_collect_methods()
async def collect_cameo_methods(_ctx: AgentCtx) -> List:
    """只在客串说话的那一轮交出 `stay_on_stage`"""
    return [stay_on_stage] if persona_stage.is_cameo_round(_ctx) else []


__all__ = ["STAY_REFUSED", "plugin", "stay_on_stage"]
