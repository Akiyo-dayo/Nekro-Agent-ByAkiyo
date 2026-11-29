from pydantic import BaseModel


class PlatformMessageExt(BaseModel):
    """平台消息扩展数据"""

    ref_chat_key: str = ""  # 引用聊天频道唯一标识
    ref_msg_id: str = ""  # 引用消息的平台消息 ID
    ref_sender_id: str = ""  # 引用消息的发送者平台 ID
    self_sent_source: str = ""  # 非空表示这条是同账号由其他程序发出的，见 SELF_SENT_SOURCE_EXTERNAL
    forwarded: bool = False  # 这条消息是从别处转发来的（内容不是发送者本人写的）
    # `is_tome` 只因为 @全体成员 而成立（没有同时 @Bot、回复 Bot、以昵称开头）：照旧开一轮，但不算明示叫 Bot
    at_all_only: bool = False
