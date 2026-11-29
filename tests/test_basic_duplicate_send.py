"""重复的文件 / 图文消息被拦下时，模型必须知道「这次没发出去」

现场：用户说「再发一次截图」，模型重发同一张图被查重拦下。原来不开严格模式时是静默跳过
（只往库里塞一条不触发的系统消息），模型这一轮照样对用户说「再发你一次」，用户收到的只有这句话。

契约：
- 命中查重一律抛错，错误里写明 NOT sent，且说明再调一次就能发出去；
- 拦下时缓存里那一条已经摘掉，紧接着再调一次确实会发出去；
- 不开查重时同一个文件可以连续发。
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pytest

import plugins.builtin.basic as basic

# 1x1 透明 PNG，让 libmagic 真的识别出 image/png
_PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082",
)

CHAT_KEY = "onebot_v11-inst1-group_123456"


class _Ctx:
    chat_key = CHAT_KEY
    container_key = "container_test"
    adapter_key = "onebot_v11"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> List[Any]:
    """把发送、频道校验与路径映射都换成替身，返回真正发出去的记录"""
    records: List[Any] = []

    async def same_chat(_ctx: Any, chat_key: str) -> str:
        return chat_key

    async def fake_send_image(chat_key: str, path: str, _ctx: Any, ref_msg_id: Any = None) -> bool:
        records.append(("image", path))
        return True

    monkeypatch.setattr("nekro_agent.core.os_env.USER_UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(basic, "require_same_tenant_chat_key", same_chat)
    monkeypatch.setattr(
        basic,
        "convert_to_host_path",
        lambda sandbox_path, chat_key, container_key=None: tmp_path / Path(sandbox_path).name,
    )
    monkeypatch.setattr(basic.plugin, "send_image", fake_send_image)
    monkeypatch.setattr(basic, "SEND_FILE_CACHE", {})
    monkeypatch.setattr(basic, "SEND_MIXED_CACHE", {})
    (tmp_path / "shot.png").write_bytes(_PNG_BYTES)
    return records


def _filter(monkeypatch: pytest.MonkeyPatch, *, on: bool, strict: bool = False) -> None:
    monkeypatch.setattr(
        basic,
        "config",
        SimpleNamespace(SIMILARITY_MESSAGE_FILTER=on, STRICT_MESSAGE_FILTER=strict, ALLOW_AT_ALL=False),
    )


@pytest.mark.parametrize("strict", [False, True])
async def test_a_duplicate_file_says_it_was_not_sent_and_a_retry_goes_through(
    monkeypatch: pytest.MonkeyPatch, sent: List[Any], strict: bool
) -> None:
    _filter(monkeypatch, on=True, strict=strict)

    await basic.send_msg_file(_Ctx(), CHAT_KEY, "./shared/shot.png")
    assert len(sent) == 1

    with pytest.raises(Exception, match="NOT sent") as caught:
        await basic.send_msg_file(_Ctx(), CHAT_KEY, "./shared/shot.png")
    assert "call send_msg_file again" in str(caught.value)
    assert len(sent) == 1, "被拦下的那次不能真的发出去"

    await basic.send_msg_file(_Ctx(), CHAT_KEY, "./shared/shot.png")
    assert len(sent) == 2, "模型确认要重发时，紧接着再调一次必须发得出去"


async def test_without_the_filter_the_same_file_can_be_sent_twice(
    monkeypatch: pytest.MonkeyPatch, sent: List[Any]
) -> None:
    _filter(monkeypatch, on=False)

    await basic.send_msg_file(_Ctx(), CHAT_KEY, "./shared/shot.png")
    await basic.send_msg_file(_Ctx(), CHAT_KEY, "./shared/shot.png")

    assert len(sent) == 2


async def test_a_duplicate_mixed_message_says_nothing_was_sent(
    monkeypatch: pytest.MonkeyPatch, sent: List[Any]
) -> None:
    _filter(monkeypatch, on=True)
    monkeypatch.setattr(basic.plugin, "support_adapter", ["onebot_v11"])
    payload = [{"type": "text", "content": "再发你一次"}, {"type": "image", "content": "./shared/shot.png"}]

    # 模拟「刚刚发过」：把同一条消息的指纹放进缓存，指纹用原实现算
    _, fingerprint = await basic.resolve_mixed_segments(_Ctx(), CHAT_KEY, payload)
    basic.SEND_MIXED_CACHE[CHAT_KEY] = [fingerprint]

    with pytest.raises(Exception, match="NOTHING of it was sent") as caught:
        await basic.send_msg_mixed(_Ctx(), CHAT_KEY, payload)
    assert "call send_msg_mixed again" in str(caught.value)
    assert sent == [], "被拦下的整条消息一个段都不能发"
    assert basic.SEND_MIXED_CACHE[CHAT_KEY] == [], "拦下时缓存已清，紧接着重发不会再被拦"
