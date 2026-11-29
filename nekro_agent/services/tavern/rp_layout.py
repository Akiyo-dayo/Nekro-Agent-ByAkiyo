"""按导入的酒馆预设排布这一轮的系统块、聊天记录之后的段与深度段（纯函数）

输入是已经规范化好的段落、人设卡字段、已经渲染好的世界书块与后置指令槽位，以及这一轮
的宏展开函数；输出是一整块替换人设节的系统文本、聊天记录之后的文本、按深度插入的
块，以及给预览用的明细。这里不查库、不拼消息、不加任何标题或说明——NA 不往里添一个字。

## 世界书只放一处

预设里启用的 `worldInfoAfter` 优先，否则 `worldInfoBefore`；两个都没启用时接在最后
一个人设类占位段之后，连人设类占位段都没有就接在系统块末尾。另一个世界书占位段给空。
这里只看聊天记录之前的段：排在聊天记录之后的世界书占位段给空，世界书仍落在系统块里。

## 聊天记录之后的段

人设类与示例对话占位段（`charDescription` / `charPersonality` / `scenario` /
`dialogueExamples`）排在聊天记录之后时，和酒馆一样在那个位置填卡片的对应字段，与其它
后置段一样成消息；不会因为挪到了后面就不发。

后置段按角色成消息：system 与 user 都按 user 发（有的接口只认 user / assistant 两种
角色，有的会把后出现的 system 挪到最前面），assistant 按 assistant 发。相邻同角色的段
用空行并成一条，顺序不变——连续同角色的消息有的接口直接拒收。

聊天记录本身是一条 user 消息，所以开头那一串 user 段并进它的末尾（`tail_text`），其后
的才是独立消息（`tail_messages`）。排在最后的 assistant 段就是酒馆里的「预填」：这里
不让模型续写它（NA 要求模型按固定格式输出，续写一段散文会解析不出来），而是把它当成
一条已经说过的 assistant 消息，由调用方在后面补一句 :data:`CONTINUE_NUDGE` 让模型另起
一条回复。

`jailbreak` 段由后置指令槽位覆盖，槽位或段里的 `{{original}}` 换成预设原文；预设里没有
启用的 `jailbreak` 时，槽位文本追加在后置段末尾——但排在结尾那串 assistant 段之前，
预填始终是最后一条。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .rp_preset import RpSegment

_ORIGINAL = re.compile(r"\{\{\s*original\s*\}\}", re.IGNORECASE)

_WORLD_INFO_IDS = frozenset({"worldInfoBefore", "worldInfoAfter"})
# 世界书没有占位段可落时，接在这些占位段之后。
_PERSONA_IDS = frozenset({"charDescription", "charPersonality", "scenario"})

# 排布以 assistant 消息结尾时，调用方在后面补的那条 user 消息的正文。宿主写的固定文字。
CONTINUE_NUDGE = "Continue from here and write your reply in the required response format."

_FIELD_BY_PLACEHOLDER = {
    "charDescription": "description",
    "charPersonality": "personality",
    "scenario": "scenario",
    "dialogueExamples": "mes_example",
}


@dataclass(frozen=True)
class RpLayout:
    """一轮排布的结果

    `system_block` 原样替换人设节（世界书块已经在里面）；`tail_text` 拼在聊天记录那条
    user 消息的末尾；`tail_messages` 是其后的独立消息 `(角色, 正文)`，角色只有 `user` /
    `assistant`，相邻两条角色必不相同，第一条（若有）必是 assistant；`depth_blocks` 按
    `injection_order` 升序给深度注入；`prefill_text` 是结尾那条 assistant 消息的正文
    （没有则为空），只给预览说明用，发送看 `tail_messages`。`used` 是真正产出文字的段，
    `where` 取 `system` / `tail` / `message:user` / `message:assistant` / `depth:<n>`。
    `post_history_sent` 说的是后置指令槽位的文字有没有进排布：不管它落在 `tail_text`
    还是 `tail_messages` 里、是原地替换 `jailbreak` 还是追加。调用方据此回写提示词明细，
    不从「`tail_text` 非空」去猜——那一段也可能只是预设自己的 user 段。
    """

    system_block: str
    tail_text: str
    depth_blocks: tuple[tuple[int, str], ...]
    prefill_text: str
    used: tuple[dict[str, Any], ...]
    tail_messages: tuple[tuple[str, str], ...] = ()
    post_history_sent: bool = False


def wrap_post_history(code: str, text: str) -> str:
    """把一段宿主写的后置指令包进带当轮令牌的标签

    聊天记录那条消息末尾的后置指令与其后独立成条的 user 段用同一种包法：模型据此分辨
    「这是提示词自带的指令」而不是聊天里的人说的话。
    """
    return f"<{code} | PostHistoryInstructions source:host>\n{text}\n<{code} | /PostHistoryInstructions>"


def _expand_text(expand: Callable[[str], str], text: str) -> str:
    """展开一段文字并去掉首尾换行；只有空白时返回空串"""
    expanded = expand(text).strip("\n")
    return "" if not expanded.strip() else expanded


def _fill_placeholder(segment: RpSegment, fields: Mapping[str, str]) -> str:
    """占位段填哪一份文字（未展开）"""
    field_name = _FIELD_BY_PLACEHOLDER.get(segment.identifier)
    if field_name is not None:
        return str(fields.get(field_name, "") or "")
    # personaDescription 与其它 marker 段这一版没有来源，留空。
    return ""


def _substitute_original(template: str, original: str) -> str:
    return _ORIGINAL.sub(lambda _match: original, template)


def _with_piece(
    pieces: list[tuple[str, str, str]],
    segment: RpSegment,
    text: str,
) -> None:
    """非空文字才成为一块；`text` 已经 strip 过换行"""
    if text:
        pieces.append((segment.identifier, segment.name, text))


def build_layout(
    segments: Sequence[RpSegment],
    *,
    fields: Mapping[str, str],
    worldbook_block: str,
    post_history_slot: str,
    expand: Callable[[str], str],
) -> RpLayout:
    """按预设顺序排布一轮的文字

    Args:
        segments: 规范化后的段落（含停用的段），顺序就是发送顺序。
        fields: 人设卡字段 `system / description / personality / scenario / mes_example`；
            没有卡时 `description` 是人设正文，其余为空。
        worldbook_block: 已经渲染好的「人设后」世界书块，含它自己的不可信包裹；可能为空。
        post_history_slot: 现有后置指令槽位解析出的文本；可能为空。
        expand: 这一轮的宏展开函数。

    Returns:
        见 :class:`RpLayout`。
    """
    enabled = [segment for segment in segments if segment.enabled]
    depth_segments = [segment for segment in enabled if segment.position == "in_chat"]
    boundary = next(
        (index for index, segment in enumerate(enabled) if segment.identifier == "chatHistory"),
        len(enabled),
    )
    pre_segments = [
        segment
        for segment in enabled[:boundary]
        if segment.position != "in_chat" and segment.identifier != "chatHistory"
    ]
    post_segments = [
        segment
        for segment in enabled[boundary + 1 :]
        if segment.position != "in_chat" and segment.identifier != "chatHistory"
    ]

    used: list[dict[str, Any]] = []
    pre_pieces: list[tuple[str, str, str]] = []
    # 世界书只放一处：worldInfoAfter 优先，否则 worldInfoBefore；两个占位段都没有时，
    # 接在最后一个人设类占位段之后，连人设类占位段都没有就接在系统块末尾。
    worldbook_target = (
        "worldInfoAfter"
        if any(segment.identifier == "worldInfoAfter" for segment in pre_segments)
        else "worldInfoBefore"
        if any(segment.identifier == "worldInfoBefore" for segment in pre_segments)
        else ""
    )
    persona_anchor = next(
        (
            index
            for index in range(len(pre_segments) - 1, -1, -1)
            if pre_segments[index].identifier in _PERSONA_IDS
        ),
        None,
    )

    def append_worldbook(identifier: str, name: str) -> None:
        if not worldbook_block:
            return
        pre_pieces.append((identifier, name, worldbook_block))
        used.append(
            {
                "identifier": identifier,
                "name": name,
                "where": "system",
                "chars": len(worldbook_block),
            },
        )

    for index, segment in enumerate(pre_segments):
        original = segment.content
        text = ""
        if segment.identifier in _WORLD_INFO_IDS:
            text = worldbook_block if segment.identifier == worldbook_target else ""
        elif segment.identifier == "main" and str(fields.get("system", "") or "") and not segment.forbid_overrides:
            text = _expand_text(expand, _substitute_original(str(fields.get("system", "") or ""), original))
        elif segment.marker:
            text = _expand_text(expand, _fill_placeholder(segment, fields))
        else:
            text = _expand_text(expand, original)
        _with_piece(pre_pieces, segment, text)
        if text:
            used.append(
                {
                    "identifier": segment.identifier,
                    "name": segment.name,
                    "where": "system",
                    "chars": len(text),
                },
            )
        if not worldbook_target and worldbook_block and index == persona_anchor:
            append_worldbook(
                "worldInfoAfter"
                if any(item.identifier == "worldInfoAfter" for item in pre_segments)
                else "worldInfoBefore",
                "World Info",
            )

    if not worldbook_target and worldbook_block and persona_anchor is None:
        append_worldbook(
            "worldInfoAfter"
            if any(item.identifier == "worldInfoAfter" for item in pre_segments)
            else "worldInfoBefore",
            "World Info",
        )

    system_block = "\n".join(text for _identifier, _name, text in pre_pieces if text)

    depth_pieces: list[tuple[int, str]] = []
    for segment in sorted(depth_segments, key=lambda item: item.injection_order):
        text = _expand_text(expand, segment.content)
        if not text:
            continue
        depth = max(0, int(segment.depth))
        depth_pieces.append((depth, text))
        used.append(
            {
                "identifier": segment.identifier,
                "name": segment.name,
                "where": f"depth:{depth}",
                "chars": len(text),
            },
        )

    # (标识, 名字, 角色, 正文)；角色已经折成 user / assistant 两种。
    tail_pieces: list[tuple[str, str, str, str]] = []
    slot_used_in_place = False
    slot_append = False
    # 槽位文字真的进了排布（原地替换 jailbreak 且结果非空，或追加了一块）：明细据此记「已发出」。
    slot_emitted = False
    has_jailbreak = any(segment.identifier == "jailbreak" for segment in post_segments)
    for segment in post_segments:
        role = "assistant" if segment.role == "assistant" else "user"
        if segment.identifier == "jailbreak":
            if post_history_slot:
                if segment.forbid_overrides:
                    slot_append = True
                    text = _expand_text(expand, segment.content)
                else:
                    text = _expand_text(expand, _substitute_original(post_history_slot, segment.content))
                    slot_used_in_place = True
                    slot_emitted = slot_emitted or bool(text)
            else:
                text = _expand_text(expand, segment.content)
        elif segment.marker:
            # 人设类与示例对话占位段排在聊天记录之后：和酒馆一样，在这个位置发卡片的对应字段，
            # 与其它后置段一样按角色成消息。世界书只放系统块一处，这里的世界书占位段给空。
            text = _expand_text(expand, _fill_placeholder(segment, fields))
        else:
            text = _expand_text(expand, segment.content)
        if text:
            tail_pieces.append((segment.identifier, segment.name, role, text))

    if post_history_slot and (not has_jailbreak or slot_append or not slot_used_in_place):
        text = post_history_slot.strip("\n")
        if text:
            # 槽位文本接在后置段末尾，但排在结尾那串 assistant 段之前：预填始终是最后一条。
            insert_at = len(tail_pieces)
            while insert_at > 0 and tail_pieces[insert_at - 1][2] == "assistant":
                insert_at -= 1
            tail_pieces.insert(insert_at, ("post_history", "后置指令", "user", text))
            slot_emitted = True

    # 相邻同角色的段并成一条；开头那一串 user 段并进聊天记录那条消息的末尾。
    runs: list[tuple[str, list[str]]] = []
    in_history = True
    for identifier, name, role, text in tail_pieces:
        if in_history and role != "user":
            in_history = False
        if runs and runs[-1][0] == role:
            runs[-1][1].append(text)
        else:
            runs.append((role, [text]))
        used.append(
            {
                "identifier": identifier,
                "name": name,
                "where": "tail" if in_history else f"message:{role}",
                "chars": len(text),
            },
        )

    merged = [(role, "\n\n".join(texts)) for role, texts in runs]
    tail_text = ""
    if merged and merged[0][0] == "user":
        tail_text = merged[0][1]
        merged = merged[1:]
    prefill_text = merged[-1][1] if merged and merged[-1][0] == "assistant" else ""
    return RpLayout(
        system_block=system_block,
        tail_text=tail_text,
        depth_blocks=tuple(depth_pieces),
        prefill_text=prefill_text,
        used=tuple(used),
        tail_messages=tuple(merged),
        post_history_sent=slot_emitted,
    )


__all__ = ["CONTINUE_NUDGE", "RpLayout", "build_layout", "wrap_post_history"]
