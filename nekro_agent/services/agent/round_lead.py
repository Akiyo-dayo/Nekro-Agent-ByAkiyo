"""本轮主演的快照：一轮开始时按哪个人设组装的提示词，这一轮发出去的话就按哪个人设处理

## 为什么要快照

提示词只在一轮开头组装一次（`round_prompt.build_round_prompt`），而发送路径（卡片清理规则、
`{{char}}`、聊天记录里的署名与 `speaker_preset_id`）原先每次都按频道**当下**的人设现查。
一轮中途频道人设被换掉时（模型调 `switch_preset`、后台改绑），同一轮里接下来发出去的话
就会按新人设清理、署名：旧人设的清理规则不再生效，状态栏之类的标记原样发进群里，
旧人设说的话在记录里署成新人设。

这里按本轮令牌记下组装提示词时用的那个人设，发回本轮所在频道的带 `ctx` 的发送优先用它；
新人设从下一轮开始生效。客串那一轮由 `persona_stage` 的本轮说话人负责，这里不记。

## 生命周期

`run_agent` 组装完提示词后 `remember`，回合收尾时 `forget`。纯内存，上限
`MAX_ROUNDS`，满了丢最早一半（与其他按令牌存的轮次缓存同一个做法）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

MAX_ROUNDS = 4096


@dataclass(frozen=True)
class RoundLead:
    """本轮主演（只读快照）

    Attributes:
        chat_key: 本轮所在频道；发往别的频道时不用这份快照。
        preset: 组装提示词时用的人设行（内置默认人设是 `DefaultPreset`）。
        preset_id: 人设行 ID；内置默认人设没有行 ID，记 0。
        name: 人设名，聊天记录署名用。
    """

    chat_key: str
    preset: Any
    preset_id: int
    name: str


_leads: Dict[str, RoundLead] = {}


def remember(one_time_code: str, chat_key: str, preset: Any) -> Optional[RoundLead]:
    """记下本轮主演；令牌或频道为空、人设为空时不记，返回 None"""
    if not one_time_code or not chat_key or preset is None:
        return None
    preset_id = getattr(preset, "id", None)
    lead = RoundLead(
        chat_key=chat_key,
        preset=preset,
        preset_id=preset_id if isinstance(preset_id, int) and preset_id > 0 else 0,
        name=str(getattr(preset, "name", "") or ""),
    )
    if one_time_code not in _leads and len(_leads) >= MAX_ROUNDS:
        for key in list(_leads)[: max(1, len(_leads) // 2)]:
            _leads.pop(key, None)
    _leads[one_time_code] = lead
    return lead


def lead_for_token(one_time_code: str) -> Optional[RoundLead]:
    """本轮主演；没有登记（预览、后台任务、不带令牌的发送、回合已收尾）时返回 None"""
    if not one_time_code:
        return None
    return _leads.get(one_time_code)


def lead_for_send(ctx: Any, chat_key: str) -> Optional[RoundLead]:
    """发送路径：这次带 `ctx` 的发送是不是发回本轮所在频道；是就返回本轮主演

    跨频道发送（`chat_key` 指向别的频道）按那个频道自己的人设处理，返回 None。
    """
    if ctx is None:
        return None
    try:
        code = str(getattr(ctx, "one_time_code", "") or "")
    except Exception:  # noqa: BLE001 - 取不到令牌就当没有本轮快照
        return None
    lead = lead_for_token(code)
    if lead is None or lead.chat_key != chat_key:
        return None
    return lead


def forget(one_time_code: str) -> None:
    """回合收尾时丢掉快照；绝不抛"""
    _leads.pop(one_time_code, None)


def reset_round_leads() -> None:
    """测试用：清空全部快照"""
    _leads.clear()


__all__ = [
    "MAX_ROUNDS",
    "RoundLead",
    "forget",
    "lead_for_send",
    "lead_for_token",
    "remember",
    "reset_round_leads",
]
