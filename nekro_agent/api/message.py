
"""消息相关 API

此模块提供了与消息发送相关的 API 接口。
"""

from typing import List, Optional

from nekro_agent.adapters.utils import adapter_utils
from nekro_agent.api.schemas import AgentCtx
from nekro_agent.core.logger import get_sub_logger
from nekro_agent.schemas.agent_message import (
    AgentMessageSegment,
    AgentMessageSegmentType,
)
from nekro_agent.schemas.chat_message import ChatMessage
from nekro_agent.services.chat.universal_chat_service import universal_chat_service
from nekro_agent.services.message_service import message_service
from nekro_agent.tools.common_util import (
    download_file,
)
from nekro_agent.tools.path_convertor import convert_filename_to_sandbox_upload_path

logger = get_sub_logger("api_bridge")
__all__ = [
    "ChatMessage",
    "download_from_url",
    "send_file",
    "send_image",
    "send_segments",
    "send_text",
    "send_video",
    "supports_forward",
]


async def send_text(
    chat_key: str,
    message: str,
    ctx: AgentCtx,
    *,
    record: bool = True,
    ref_msg_id: Optional[str] = None,
) -> None:
    """发送文本消息

    Args:
        chat_key (str): 聊天标识，格式为 "{adapter_key}-{type}_{id}"，例如 "platform-group_123456"
        message (str): 要发送的文本消息
        ctx (AgentCtx): 上下文对象
        record (bool, optional): 是否记录到上下文。默认为 True

    Example:
        ```python
        from nekro_agent.api.message import send_text

        # 发送文本消息到群组（记录到上下文）
        send_text(chat_key, "你好，世界！", ctx)

        # 发送文本消息到群组（不记录到上下文）
        send_text(chat_key, "这是一条临时消息", ctx, record=False)
        ```
    """
    message_ = [AgentMessageSegment(content=message)]
    try:
        adapter = await adapter_utils.get_adapter_for_ctx(ctx)
        await universal_chat_service.send_agent_message(chat_key, message_, adapter, ctx, record=record, ref_msg_id=ref_msg_id)
    except Exception as e:
        logger.exception(f"发送文本消息失败: {e}")
        raise Exception("发送文本消息失败: 请确保聊天标识正确且内容不为空或过长") from e


async def send_file(
    chat_key: str,
    file_path: str,
    ctx: AgentCtx,
    *,
    record: bool = True,
    ref_msg_id: Optional[str] = None,
) -> None:
    """发送文件消息

    Args:
        chat_key (str): 聊天标识，格式为 "{adapter_key}-{type}_{id}"，例如 "platform-group_123456"
        file_path (str): 文件路径或URL
        ctx (AgentCtx): 上下文对象
        record (bool, optional): 是否记录到上下文。默认为 True

    Example:
        ```python
        from nekro_agent.api.message import send_file

        # 发送文件（记录到上下文）
        send_file(chat_key, "/path/to/file.pdf", ctx)

        # 发送文件（不记录到上下文）
        send_file(chat_key, "/path/to/temp.pdf", ctx, record=False)
        ```
    """
    message_ = [AgentMessageSegment(type=AgentMessageSegmentType.FILE, content=file_path)]
    try:
        adapter = await adapter_utils.get_adapter_for_ctx(ctx)
        await universal_chat_service.send_agent_message(
            chat_key,
            message_,
            adapter,
            ctx,
            file_mode=True,
            record=record,
            ref_msg_id=ref_msg_id,
        )
    except Exception as e:
        logger.exception(f"发送文件消息失败: {e}")
        raise Exception(f"发送文件消息失败: {e}") from e


async def send_image(
    chat_key: str,
    image_path: str,
    ctx: AgentCtx,
    *,
    record: bool = True,
    ref_msg_id: Optional[str] = None,
) -> None:
    """发送图片消息

    Args:
        chat_key (str): 聊天标识，格式为 "{adapter_key}-{type}_{id}"，例如 "platform-group_123456"
        image_path (str): 图片路径或URL
        ctx (AgentCtx): 上下文对象
        record (bool, optional): 是否记录到上下文。默认为 True

    Example:
        ```python
        from nekro_agent.api.message import send_image

        # 发送图片（记录到上下文）
        send_image(chat_key, "/path/to/image.jpg", ctx)

        # 发送图片（不记录到上下文）
        send_image(chat_key, "/path/to/temp.jpg", ctx, record=False)
        ```
    """
    message_ = [AgentMessageSegment(type=AgentMessageSegmentType.IMAGE, content=image_path)]
    try:
        adapter = await adapter_utils.get_adapter_for_ctx(ctx)
        await universal_chat_service.send_agent_message(chat_key, message_, adapter, ctx, record=record, ref_msg_id=ref_msg_id)
    except Exception as e:
        logger.exception(f"发送图片消息失败: {e}")
        raise Exception(f"发送图片消息失败: {e}") from e


async def send_video(
    chat_key: str,
    video_path: str,
    ctx: AgentCtx,
    *,
    caption: str = "",
    record: bool = True,
) -> None:
    """发送视频：适配器支持视频消息时发成可直接播放的视频（OneBot），否则作为文件发

    Args:
        chat_key (str): 聊天标识，格式为 "{adapter_key}-{type}_{id}"，例如 "platform-group_123456"
        video_path (str): 视频文件路径（宿主上本频道上传目录里的路径，或沙盒路径）
        ctx (AgentCtx): 上下文对象
        caption (str, optional): 非空时紧跟一条文字
        record (bool, optional): 是否记录到上下文。默认为 True

    Example:
        ```python
        from nekro_agent.api.message import send_video

        await send_video(chat_key, "/app/uploads/clip.mp4", ctx, caption="最新一期")
        ```
    """
    try:
        adapter = await adapter_utils.get_adapter_for_ctx(ctx)
        await universal_chat_service.send_video_message(
            chat_key,
            video_path,
            adapter,
            ctx,
            caption=caption,
            record=record,
        )
    except Exception as e:
        logger.exception(f"发送视频失败: {e}")
        raise Exception(f"发送视频失败: {e}") from e


async def send_segments(
    chat_key: str,
    segments: List[AgentMessageSegment],
    ctx: AgentCtx,
    *,
    record: bool = True,
    ref_msg_id: Optional[str] = None,
    as_forward: bool = False,
) -> None:
    """发送图文混合消息（多个消息段合并为一条消息投递）

    与逐个调用 `send_text` / `send_image` 不同，这里的所有消息段会作为**同一条消息**
    交给适配器，因此文字与图片能出现在一条消息里。文件段受协议限制通常仍会单独投递。

    Args:
        chat_key (str): 聊天标识，格式为 "{adapter_key}-{type}_{id}"，例如 "platform-group_123456"
        segments (List[AgentMessageSegment]): 按顺序拼成一条消息的消息段
        ctx (AgentCtx): 上下文对象
        record (bool, optional): 是否记录到上下文。默认为 True
        ref_msg_id (Optional[str], optional): 引用消息 ID
        as_forward (bool, optional): 为真时把整条消息打包成一条合并转发（聊天记录）发出，
            需要适配器 `supports_forward_segments()`；此时引用会被忽略。默认为 False

    Raises:
        ValueError: 消息段列表为空；`as_forward=True` 而适配器不支持合并转发（可先调
            `supports_forward(ctx)` 判断，或接住它退回逐条发送）；频道不存在等参数类错误。
            原始异常保留在 `__cause__` 里。
        Exception: 其他发送失败。

    Example:
        ```python
        from nekro_agent.api.message import send_segments
        from nekro_agent.schemas.agent_message import AgentMessageSegment, AgentMessageSegmentType

        await send_segments(
            chat_key,
            [
                AgentMessageSegment(type=AgentMessageSegmentType.TEXT, content="画好啦～"),
                AgentMessageSegment(type=AgentMessageSegmentType.IMAGE, content="/app/shared/heart.png"),
            ],
            ctx,
        )
        ```
    """
    if not segments:
        raise ValueError("发送图文混合消息失败: 消息段列表为空")
    try:
        adapter = await adapter_utils.get_adapter_for_ctx(ctx)
        await universal_chat_service.send_agent_message(
            chat_key,
            segments,
            adapter,
            ctx,
            file_mode=True,
            record=record,
            ref_msg_id=ref_msg_id,
            as_forward=as_forward,
        )
    except ValueError as e:
        # 保留 ValueError 类型：插件照 `NekroPlugin.send_segments` 的文档写 `except ValueError`
        # 退回逐条发送（适配器不支持合并转发时），包成裸 Exception 就接不住了
        logger.exception(f"发送图文混合消息失败: {e}")
        raise ValueError(f"发送图文混合消息失败: {e}") from e
    except Exception as e:
        logger.exception(f"发送图文混合消息失败: {e}")
        raise Exception(f"发送图文混合消息失败: {e}") from e


async def supports_forward(ctx: AgentCtx) -> bool:
    """这个频道所用的适配器能不能把多段图文打包成一条合并转发发出

    Args:
        ctx (AgentCtx): 上下文对象

    Returns:
        bool: 适配器支持合并转发时为 True

    Example:
        ```python
        from nekro_agent.api.message import supports_forward

        if await supports_forward(ctx):
            ...
        ```
    """
    adapter = await adapter_utils.get_adapter_for_ctx(ctx)
    return adapter.supports_forward_segments()


async def push_system(
    chat_key: str,
    message: str,
    ctx: Optional[AgentCtx] = None,
    trigger_agent: bool = False,
) -> None:
    """推送系统消息

    Args:
        chat_key (str): 聊天标识，格式为 "{adapter_key}-{channel_id}"，例如 "platform-group_123456"
        message (str): 要推送的系统消息内容。
        ctx (AgentCtx): 上下文对象
        trigger_agent (bool, optional): 是否触发 AI 响应。默认为 False。

    Example:
        ```python
        from nekro_agent.api.message import push_system

        # 推送系统消息并触发 AI 响应
        push_system(chat_key, "Search result of 'xxx' is: xxx. Please check the result.", trigger_agent=True)
    """
    if not ctx:
        ctx = await AgentCtx.create_by_chat_key(chat_key)

    try:
        await message_service.push_system_message(
            chat_key=chat_key,
            agent_messages=message,
            trigger_agent=trigger_agent,
            db_chat_channel=ctx.db_chat_channel,
        )
    except Exception as e:
        logger.exception(f"发送系统消息失败: {e}")
        raise Exception(f"发送系统消息失败: {e}") from e


async def download_from_url(url: str, ctx: AgentCtx) -> str:
    """从URL下载文件

    Args:
        url (str): 文件URL
        ctx (AgentCtx): 上下文对象

    Returns:
        str: 下载后的文件路径

    Example:
        ```python
        from nekro_agent.api.message import download_from_url

        # 下载文件
        file_path = download_from_url("https://example.com/file.jpg", ctx)
        ```
    """
    try:
        file_path, file_name = await download_file(url, from_chat_key=ctx.chat_key)
        return str(convert_filename_to_sandbox_upload_path(file_name))
    except Exception as e:
        logger.exception(f"下载文件失败: {e}")
        raise Exception(f"下载文件失败: {e}") from e
