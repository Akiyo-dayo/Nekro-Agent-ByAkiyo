"""编辑段落时「涉及的人」没改就不重新校验

「涉及的人」的校验是隐私边界：只能挂来源频道里发过言的非 Bot 账号。但它只该拦「新挂上
一个人」。频道被永久删除（来源频道置空、消息删光）或聊天记录被清空之后，原样带回来的名单
也过不了校验；旧客户端或别的调用方保存时把没改的名单一起发过来，只改个错字也会被整个拒绝。
"""

from __future__ import annotations

import pytest
from qdrant_client import AsyncQdrantClient

from nekro_agent.models.db_mem_paragraph_person import DBMemParagraphPerson
from nekro_agent.schemas.errors import ValidationError
from nekro_agent.services.memory.admin_service import edit_paragraph
from tests.test_memory_admin_service import (  # noqa: F401 - `env` 是固件，按名字注入
    _make_paragraph,
    _message,
    _seed_channel,
    _seed_instance,
    env,
)


async def _accounts(paragraph_id: int) -> list[str]:
    rows = await DBMemParagraphPerson.filter(paragraph_id=paragraph_id).values_list("account", flat=True)
    return sorted(str(account) for account in rows)


async def test_unchanged_persons_do_not_block_a_text_edit_after_the_channel_is_deleted(
    env: AsyncQdrantClient,  # noqa: F811
) -> None:
    await _seed_instance(bot_account="bot1")
    # 永久删除频道之后：段落还在，来源频道被置空，涉及的人还挂着
    paragraph = await _make_paragraph(persons=("u151",), origin_chat_key=None, content="旧正文")

    await edit_paragraph(
        paragraph,
        content="改错字之后的正文",
        summary="",
        person_accounts=["u151"],
        editor="admin",
    )

    await paragraph.refresh_from_db()
    assert paragraph.content == "改错字之后的正文"
    assert await _accounts(paragraph.id) == ["u151"]


async def test_unchanged_persons_do_not_block_a_text_edit_after_the_history_is_cleared(
    env: AsyncQdrantClient,  # noqa: F811
) -> None:
    await _seed_instance(bot_account="bot1")
    await _seed_channel()
    # 「清空聊天记录」之后：频道里只剩别人的消息，u151 的发言已经没了
    await _message(sender_id="uxw", platform_userid="uxw", nickname="乙", message_id="m2")
    paragraph = await _make_paragraph(persons=("u151", "uxw"), content="旧正文")

    # 顺序不同、带空白、有重复，规整之后仍是同一组人
    await edit_paragraph(
        paragraph,
        content="新正文",
        summary="新摘要",
        person_accounts=[" uxw ", "u151", "u151"],
        editor="admin",
    )

    await paragraph.refresh_from_db()
    assert paragraph.content == "新正文"
    assert paragraph.summary == "新摘要"
    assert await _accounts(paragraph.id) == ["u151", "uxw"]


async def test_adding_a_person_is_still_validated(env: AsyncQdrantClient) -> None:  # noqa: F811
    """隐私边界不变：名单里多出一个人，照旧要来源频道与发言记录"""
    await _seed_instance(bot_account="bot1")
    paragraph = await _make_paragraph(persons=("u151",), origin_chat_key=None, content="旧正文")

    with pytest.raises(ValidationError):
        await edit_paragraph(
            paragraph,
            content="改过的正文",
            summary="",
            person_accounts=["u151", "u_new"],
            editor="admin",
        )

    assert await _accounts(paragraph.id) == ["u151"]


async def test_removing_people_still_works_without_an_origin_channel(env: AsyncQdrantClient) -> None:  # noqa: F811
    await _seed_instance(bot_account="bot1")
    paragraph = await _make_paragraph(persons=("u151",), origin_chat_key=None, content="旧正文")

    await edit_paragraph(paragraph, content=None, summary=None, person_accounts=[], editor="admin")

    assert await _accounts(paragraph.id) == []
