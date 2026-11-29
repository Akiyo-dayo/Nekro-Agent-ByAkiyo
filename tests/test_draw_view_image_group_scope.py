"""内置插件「绘图」「查看图片」：按频道所属租户再判一次模型组能不能用

两个插件的模型组都来自插件配置（能按实例覆盖，也会沿用平台方的全局值），插件配置不走对话链路上的
模型组闸门。不判的话，租户频道一调就花平台方私有组的 Key；租户自己的组也没过出站校验。

这里守的几条：

1. 平台方频道直接放行，一次可见性查询都不做，行为与改造前一致；
2. 找不到当前频道时报错，不当成平台方放行（平台方能用的组更多）；
3. 租户看得到的平台共享组照常能用；
4. 租户看不到的组与不存在的组同一句话，且不带组名，并且一次请求都不发；
5. 租户自己的组接口地址被出站防护拒绝时单独说明，同样一次请求都不发。

判定本身在 `model_group_service.assert_runtime_group_allowed`，这里把它依赖的
`get_visible_group` / `assert_outbound_urls_allowed` 换成替身，测的是插件有没有在发请求前接上它。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from nekro_agent.core.config import ModelConfigGroup
from nekro_agent.schemas.errors import ChannelNotFoundError, ModelGroupNotFoundError, ValidationError
from nekro_agent.services import model_group_service
from plugins.builtin import view_image
from plugins.builtin.draw import handlers

CHAT_KEY = "onebot_v11-inst1-group_123456"
PRIVATE_GROUP = "platform-private-group"
TENANT_ID = 7
REFERENCE_IMAGES = [{"image_path": "shared/a.png", "description": "style"}]
IMAGE_URL = "https://example.com/a.png"


class _NullScope:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: Any) -> None:
        return None


def _ctx(channel: Any = None) -> Any:
    async def forward(_url: str) -> str:
        return "/app/shared/a.png"

    return SimpleNamespace(
        chat_key=CHAT_KEY,
        container_key="c",
        db_chat_channel=channel,
        fs=SimpleNamespace(mixed_forward_file=forward),
    )


PLATFORM_CHANNEL = SimpleNamespace(adapter_key="onebot_v11", instance_key="")
TENANT_CHANNEL = SimpleNamespace(adapter_key="onebot_v11", instance_key="inst1")


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """可见性查询与实例反查的替身；`row` 为 None 表示这个租户看不到（或根本没有）这个组"""
    recorded: Dict[str, Any] = {"looked_up": [], "row": None, "requests": [], "outbound": []}

    async def get_visible_group(name: str, identity: Any) -> Any:
        recorded["looked_up"].append((name, identity.tenant_id))
        if recorded["row"] is None:
            raise ModelGroupNotFoundError(name)
        return recorded["row"]

    class _Query:
        async def first(self) -> Any:
            return SimpleNamespace(tenant_id=TENANT_ID)

    monkeypatch.setattr(model_group_service, "get_visible_group", get_visible_group)
    monkeypatch.setattr(
        "nekro_agent.models.db_adapter_instance.DBAdapterInstance",
        SimpleNamespace(filter=lambda **_kwargs: _Query()),
    )
    return recorded


def _refuse_outbound(monkeypatch: pytest.MonkeyPatch, state: Dict[str, Any]) -> None:
    async def refuse(identity: Any, *urls: Any) -> None:
        state["outbound"].append((identity.tenant_id, urls))
        raise ValidationError("内网地址")

    monkeypatch.setattr(model_group_service, "assert_outbound_urls_allowed", refuse)


def _allow_outbound(monkeypatch: pytest.MonkeyPatch, state: Dict[str, Any]) -> None:
    async def allow(identity: Any, *urls: Any) -> None:
        state["outbound"].append((identity.tenant_id, urls))

    monkeypatch.setattr(model_group_service, "assert_outbound_urls_allowed", allow)


TENANT_OWNED_ROW = SimpleNamespace(is_platform_owned=False, base_url="https://llm.example.com/v1", chat_proxy="")


# ---------------------------------------------------------------------------
# 公共反查：频道 -> 实例 -> 租户
# ---------------------------------------------------------------------------


async def test_the_ctx_tenant_comes_from_the_channel_instance(state: Dict[str, Any]) -> None:
    assert await model_group_service.resolve_ctx_tenant_id(_ctx(TENANT_CHANNEL)) == TENANT_ID
    # 没绑实例的频道属于平台方
    assert await model_group_service.resolve_ctx_tenant_id(_ctx(PLATFORM_CHANNEL)) is None


async def test_a_missing_channel_raises_instead_of_counting_as_the_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("nekro_agent.models.db_chat_channel.DBChatChannel", SimpleNamespace(get_or_none=none))

    with pytest.raises(ChannelNotFoundError):
        await model_group_service.resolve_ctx_tenant_id(_ctx(None))


# ---------------------------------------------------------------------------
# 绘图
# ---------------------------------------------------------------------------


@pytest.fixture
def draw(monkeypatch: pytest.MonkeyPatch, state: Dict[str, Any]) -> Dict[str, Any]:
    """绘图插件：组名沿用平台方的私有组；生成函数换成记账替身（它们就是「真正发请求」的那一步）"""

    async def fake_generate(**kwargs: Any) -> str:
        state["requests"].append(kwargs.get("model_group_name", "multi"))
        return "https://img.invalid/a.png"

    monkeypatch.setattr(
        handlers,
        "config",
        SimpleNamespace(USE_DRAW_MODEL_GROUP=PRIVATE_GROUP, ENABLE_MULTI_IMAGE=True),
    )
    monkeypatch.setattr(handlers, "generate_image", fake_generate)
    monkeypatch.setattr(handlers, "generate_multi_image", fake_generate)
    monkeypatch.setattr(handlers, "_supports_multi_image_draw", lambda: True)
    return state


async def _draw_both(ctx: Any) -> List[str]:
    return [
        await handlers.draw(ctx, "a cat"),
        await handlers.draw_with_multiple_images(ctx, REFERENCE_IMAGES, "a cat"),
    ]


async def test_draw_on_a_platform_channel_skips_the_check(draw: Dict[str, Any]) -> None:
    assert await _draw_both(_ctx(PLATFORM_CHANNEL)) == ["/app/shared/a.png"] * 2
    assert draw["looked_up"] == []
    assert draw["requests"] == [PRIVATE_GROUP, "multi"]


async def test_draw_without_a_channel_is_refused(monkeypatch: pytest.MonkeyPatch, draw: Dict[str, Any]) -> None:
    async def none(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("nekro_agent.models.db_chat_channel.DBChatChannel", SimpleNamespace(get_or_none=none))

    with pytest.raises(ValueError, match="找不到当前聊天频道"):
        await handlers.draw(_ctx(None), "a cat")
    with pytest.raises(ValueError, match="找不到当前聊天频道"):
        await handlers.draw_with_multiple_images(_ctx(None), REFERENCE_IMAGES, "a cat")
    assert draw["requests"] == []


async def test_draw_with_a_shared_platform_group_still_works_for_a_tenant(draw: Dict[str, Any]) -> None:
    draw["row"] = SimpleNamespace(is_platform_owned=True)

    assert await _draw_both(_ctx(TENANT_CHANNEL)) == ["/app/shared/a.png"] * 2
    assert draw["looked_up"] == [(PRIVATE_GROUP, TENANT_ID)] * 2
    assert draw["requests"] == [PRIVATE_GROUP, "multi"]


async def test_draw_with_a_group_the_tenant_cannot_see_sends_nothing(draw: Dict[str, Any]) -> None:
    messages: List[str] = []
    for call in (
        handlers.draw(_ctx(TENANT_CHANNEL), "a cat"),
        handlers.draw_with_multiple_images(_ctx(TENANT_CHANNEL), REFERENCE_IMAGES, "a cat"),
    ):
        with pytest.raises(ValueError) as caught:
            await call
        messages.append(str(caught.value))

    # 看不到与不存在同一句话（替身对两者都抛 ModelGroupNotFoundError，与真实判定一致），且不带组名
    assert messages == [handlers.UNAVAILABLE_DRAW_GROUP] * 2
    assert all(PRIVATE_GROUP not in message for message in messages)
    assert draw["looked_up"] == [(PRIVATE_GROUP, TENANT_ID)] * 2
    assert draw["requests"] == []


async def test_draw_with_a_tenant_group_whose_endpoint_is_refused_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, draw: Dict[str, Any]
) -> None:
    draw["row"] = TENANT_OWNED_ROW
    _refuse_outbound(monkeypatch, draw)

    with pytest.raises(ValueError, match="出站防护") as caught:
        await handlers.draw(_ctx(TENANT_CHANNEL), "a cat")
    assert PRIVATE_GROUP not in str(caught.value)
    with pytest.raises(ValueError, match="出站防护"):
        await handlers.draw_with_multiple_images(_ctx(TENANT_CHANNEL), REFERENCE_IMAGES, "a cat")
    assert draw["outbound"] == [(TENANT_ID, ("https://llm.example.com/v1", ""))] * 2
    assert draw["requests"] == []


async def test_draw_with_a_tenant_group_that_passes_the_outbound_check_works(
    monkeypatch: pytest.MonkeyPatch, draw: Dict[str, Any]
) -> None:
    draw["row"] = TENANT_OWNED_ROW
    _allow_outbound(monkeypatch, draw)

    assert await _draw_both(_ctx(TENANT_CHANNEL)) == ["/app/shared/a.png"] * 2
    assert len(draw["outbound"]) == 2
    assert draw["requests"] == [PRIVATE_GROUP, "multi"]


# ---------------------------------------------------------------------------
# 查看图片
# ---------------------------------------------------------------------------


@pytest.fixture
def look(monkeypatch: pytest.MonkeyPatch, state: Dict[str, Any]) -> Dict[str, Any]:
    """查看图片插件：`VISION_MODEL` 沿用平台方的私有视觉组；记下有没有真的发请求"""

    async def fake_chat(**kwargs: Any) -> Any:
        state["requests"].append(kwargs.get("model"))
        return SimpleNamespace(response_content="一只猫")

    monkeypatch.setattr(view_image, "get_view_image_config", lambda: SimpleNamespace(VISION_MODEL=PRIVATE_GROUP))
    monkeypatch.setattr(
        view_image.core_config,
        "MODEL_GROUPS",
        {PRIVATE_GROUP: ModelConfigGroup(CHAT_MODEL="vision-model", ENABLE_VISION=True)},
    )
    monkeypatch.setattr(view_image, "gen_openai_chat_response", fake_chat)
    monkeypatch.setattr(view_image, "usage_scope", lambda _ctx: _NullScope())
    monkeypatch.setattr(view_image, "is_tenant_owned_group", lambda _group: False)
    return state


async def _view(ctx: Any) -> Optional[str]:
    result = await view_image.view_image(ctx, [IMAGE_URL])
    return getattr(result, "body", None)


async def test_view_image_on_a_platform_channel_skips_the_check(look: Dict[str, Any]) -> None:
    assert await _view(_ctx(PLATFORM_CHANNEL)) == "一只猫"
    assert look["looked_up"] == []
    assert look["requests"] == ["vision-model"]


async def test_view_image_without_a_channel_is_refused(monkeypatch: pytest.MonkeyPatch, look: Dict[str, Any]) -> None:
    async def none(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("nekro_agent.models.db_chat_channel.DBChatChannel", SimpleNamespace(get_or_none=none))

    with pytest.raises(ValueError, match="找不到当前聊天频道"):
        await _view(_ctx(None))
    assert look["requests"] == []


async def test_view_image_with_a_shared_platform_group_still_works_for_a_tenant(look: Dict[str, Any]) -> None:
    look["row"] = SimpleNamespace(is_platform_owned=True)

    assert await _view(_ctx(TENANT_CHANNEL)) == "一只猫"
    assert look["looked_up"] == [(PRIVATE_GROUP, TENANT_ID)]
    assert look["requests"] == ["vision-model"]


async def test_view_image_with_a_group_the_tenant_cannot_see_sends_nothing(look: Dict[str, Any]) -> None:
    with pytest.raises(ValueError) as caught:
        await _view(_ctx(TENANT_CHANNEL))

    assert str(caught.value) == view_image.UNAVAILABLE_VISION_GROUP
    assert PRIVATE_GROUP not in str(caught.value)
    assert look["looked_up"] == [(PRIVATE_GROUP, TENANT_ID)]
    assert look["requests"] == []


async def test_view_image_with_a_tenant_group_whose_endpoint_is_refused_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, look: Dict[str, Any]
) -> None:
    look["row"] = TENANT_OWNED_ROW
    _refuse_outbound(monkeypatch, look)

    with pytest.raises(ValueError, match="出站防护") as caught:
        await _view(_ctx(TENANT_CHANNEL))
    assert PRIVATE_GROUP not in str(caught.value)
    assert look["outbound"] == [(TENANT_ID, ("https://llm.example.com/v1", ""))]
    assert look["requests"] == []
