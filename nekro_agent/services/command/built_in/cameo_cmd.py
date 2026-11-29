"""内置命令 - 多角色同台: cameo

- `/cameo`：看本频道的客串名单、在场情况、本小时出场次数与冷却
- `/cameo 名字或编号`：请这位客串下一轮出场（不过冷却与每小时上限）
- `/cameo 下场`：请在场的客串退场

权限与 `/preset`、`/reset` 同一档（频道管理员与超级用户），命令体里再判一次：后台能改命令权限，
改低了也不能让普通成员指挥客串。舞台状态只经 `services/persona_stage.py` 的公开函数读写。
"""

import math
import re
from typing import Annotated, Optional

from nekro_agent.schemas.i18n import i18n_text, t
from nekro_agent.services.command.base import BaseCommand, CommandMetadata, CommandPermission
from nekro_agent.services.command.ctl import CmdCtl
from nekro_agent.services.command.schemas import Arg, CommandExecutionContext, CommandResponse

USAGE = "cameo [名字或编号 | 下场]"
_DISMISS_WORDS = frozenset({"下场", "下台", "退场", "off", "leave", "dismiss"})
_ID = re.compile(r"#?(\d{1,9})")
_CQ = re.compile(r"\[(?=\s*cq\s*:)", re.IGNORECASE)


def _safe(text: str) -> str:
    """命令回复里的人设名：`@` 与 `[CQ:` 换成全角，名字里的字不会变成 @ 人或协议码"""
    return _CQ.sub("［", str(text or "").replace("@", "＠")).replace("\n", " ").strip()


class CameoCommand(BaseCommand):
    """多角色同台：查看客串、请客串出场或退场"""

    @property
    def metadata(self) -> CommandMetadata:
        return CommandMetadata(
            name="cameo",
            aliases=["客串"],
            description="查看客串名单，请客串出场或退场",
            i18n_description=i18n_text(
                zh_CN="查看客串名单，请客串出场或退场",
                en_US="View cameo personas, bring one on stage or send her off",
            ),
            usage=USAGE,
            permission=CommandPermission.ADVANCED,
            category="会话",
            i18n_category=i18n_text(zh_CN="会话", en_US="Session"),
            params_schema=self._auto_params_schema(),
        )

    async def execute(
        self,
        context: CommandExecutionContext,
        target: Annotated[str, Arg("客串的名字或编号；「下场」请在场客串退场；留空查看", positional=True)] = "",
    ) -> CommandResponse:
        from nekro_agent.models.db_chat_channel import DBChatChannel
        from nekro_agent.services import persona_stage

        if not (context.is_advanced_user or context.is_super_user):
            return CmdCtl.failed(
                t(zh_CN="只有这个频道的管理员能指挥客串", en_US="Only channel admins can direct cameos")
            )
        if not persona_stage.is_enabled():
            return CmdCtl.failed(t(zh_CN="客串功能没有开启（总开关关着）", en_US="Persona cameos are turned off"))
        channel = await DBChatChannel.filter(chat_key=context.chat_key).order_by("id").first()
        if channel is None:
            return CmdCtl.failed(t(zh_CN="找不到这个频道", en_US="Channel not found"))
        if not persona_stage.is_group_channel(channel):
            # K12：一期只做群聊
            return CmdCtl.failed(t(zh_CN="客串只在群聊里可用。", en_US="Cameos are only available in group chats."))

        effective = await channel.get_effective_config()
        lead = await channel.get_preset()
        lead_id = getattr(lead, "id", None)
        cast = await persona_stage.resolve_cast(
            channel,
            effective,
            lead_preset_id=lead_id if isinstance(lead_id, int) and lead_id > 0 else 0,
        )
        wanted = str(target or "").strip()

        if wanted.casefold() in _DISMISS_WORDS:
            name = persona_stage.dismiss(context.chat_key)
            if name is None:
                return CmdCtl.success(t(zh_CN="现在没有客串在场。", en_US="No cameo is on stage."))
            return CmdCtl.success(t(zh_CN=f"已请「{_safe(name)}」退场。", en_US=f"{_safe(name)} has left the stage."))

        if not wanted:
            return CmdCtl.success(self._listing(context.chat_key, lead, cast, effective))

        if not cast:
            return CmdCtl.failed(
                t(zh_CN="这个频道没有可用的客串。", en_US="This channel has no usable cameo personas.")
            )
        member = self._find(cast, wanted)
        if member is None:
            return CmdCtl.failed(
                t(
                    zh_CN="名单上没有这个客串。发 /cameo 看本频道的客串名单。",
                    en_US="No such cameo. Send /cameo to list them.",
                )
            )
        persona_stage.request_entry(context.chat_key, member.preset_id)
        return CmdCtl.success(
            t(
                zh_CN=f"好的，下一次有人叫 Bot 时由「{_safe(member.name)}」出场。",
                en_US=f"OK, {_safe(member.name)} will take the next turn.",
            )
        )

    @staticmethod
    def _find(cast: tuple, wanted: str) -> Optional[object]:
        id_match = _ID.fullmatch(wanted)
        if id_match:
            wanted_id = int(id_match.group(1))
            return next((member for member in cast if member.preset_id == wanted_id), None)
        folded = wanted.casefold()
        return next(
            (member for member in cast if any(alias.casefold() == folded for alias in (member.name, *member.aliases))),
            None,
        )

    @staticmethod
    def _listing(chat_key: str, lead: object, cast: tuple, channel_config: object) -> str:
        from nekro_agent.services import persona_stage

        lines = [f"主演：{_safe(getattr(lead, 'name', '') or '内置默认人设')}"]
        if cast:
            lines.append("客串名单：" + "、".join(f"#{member.preset_id} {_safe(member.name)}" for member in cast))
        else:
            lines.append("客串名单：（空）")
        status = persona_stage.on_stage_status(chat_key)
        if status is None:
            lines.append("在场：没有客串在场")
        else:
            _preset_id, name, rounds, seconds = status
            lines.append(f"在场：{_safe(name)}（已说 {rounds} 轮，{int(seconds)} 秒）")
        # 叫她没反应时先看这里：冷却、频道每小时上限（每人上限按人算，这里只列上限值）
        gates = persona_stage.gate_status(chat_key, channel_config)
        lines.append(
            f"本小时出场：{gates.hourly_used}/{gates.hourly_limit} 次（每人每小时最多引出 {gates.per_user_limit} 次）"
        )
        names = {member.preset_id: member.name for member in cast}
        for preset_id, named_left, mentioned_left in gates.cooldowns:
            if preset_id not in names:
                continue
            named_text = f"点名还要等 {math.ceil(named_left)} 秒" if named_left > 0 else "点名可以出场"
            lines.append(
                f"冷却中：{_safe(names[preset_id])}（{named_text}，被提到还要等 {math.ceil(mentioned_left)} 秒）"
            )
        lines.append(f"用法：/{USAGE}")
        return "\n".join(lines)
