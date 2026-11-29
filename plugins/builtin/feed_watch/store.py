"""订阅的存储：插件持久化存储里按频道一行

每个频道一行 `plugin_data`（`target_chat_key=频道`、`data_key=feed_subscriptions`），值是这个频道全部订阅的 JSON。
不新增表、不写迁移；频道永久删除（`routers/chat_channel.py` 按 chat_key 删插件数据）与实例彻底删除
（`instance_manager` 按 chat_key 前缀删插件数据）都会把这一行一起删掉，订阅跟着走。

后台轮询与模型的订阅 / 退订会同时改同一行：读改写都在频道锁里做；拉取很慢，不拿着锁拉，拉完再在锁里
按订阅编号重读一次、改完写回。
"""

import asyncio
import json
import secrets
import time
from typing import Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nekro_agent.core.logger import get_sub_logger
from nekro_agent.models.db_plugin_data import DBPluginData

from .plugin import plugin

logger = get_sub_logger("feed_watch")

STORE_KEY = "feed_subscriptions"
# 已见条目编号每条订阅只留最近这么多
MAX_SEEN_IDS = 200

# 墙上时钟：时间戳要落库、跨重启比较；用例替换它来模拟时间流逝
_clock = time.time


def now() -> float:
    return _clock()


class Subscription(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    source_type: str
    # 规范化后的目标：B 站 mid、订阅源地址、小写的 X 用户名
    target: str
    # 来源显示名（外部内容）
    name: str = ""
    # 订阅时模型给的备注
    note: str = ""
    created_at: float
    # 最近见过的条目编号，新的在前
    seen_ids: List[str] = Field(default_factory=list)
    last_checked_at: float = 0.0
    last_success_at: float = 0.0
    last_error: str = ""
    # 连续失败次数（退避用）
    fail_count: int = 0
    next_check_at: float = 0.0
    # 同一批新条目推送失败了几次
    push_failures: int = 0


class ChannelSubscriptions(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: List[Subscription] = Field(default_factory=list)

    def find(self, sub_id: str) -> Optional[Subscription]:
        wanted = (sub_id or "").strip().lower()
        return next((sub for sub in self.items if sub.id == wanted), None)

    def find_target(self, source_type: str, target: str) -> Optional[Subscription]:
        return next((sub for sub in self.items if sub.source_type == source_type and sub.target == target), None)

    def new_id(self) -> str:
        taken = {sub.id for sub in self.items}
        while True:
            candidate = secrets.token_hex(3)
            if candidate not in taken:
                return candidate


def merge_seen(current: List[str], previous: List[str]) -> List[str]:
    """当前拉到的编号排前面，再接上之前见过的；去重，只留 `MAX_SEEN_IDS` 个"""
    merged: List[str] = []
    seen = set()
    for item_id in [*current, *previous]:
        if item_id and item_id not in seen:
            seen.add(item_id)
            merged.append(item_id)
            if len(merged) >= MAX_SEEN_IDS:
                break
    return merged


# 频道锁：只在同一个事件循环里有意义（用例每条一个事件循环，换循环就换一套）
_locks: Dict[str, asyncio.Lock] = {}
_locks_loop: Optional[asyncio.AbstractEventLoop] = None


def channel_lock(chat_key: str) -> asyncio.Lock:
    global _locks_loop
    loop = asyncio.get_running_loop()
    if _locks_loop is not loop:
        _locks.clear()
        _locks_loop = loop
    lock = _locks.get(chat_key)
    if lock is None:
        lock = _locks[chat_key] = asyncio.Lock()
    return lock


def _parse(raw: Optional[str], chat_key: str) -> ChannelSubscriptions:
    if not raw:
        return ChannelSubscriptions()
    try:
        return ChannelSubscriptions.model_validate_json(raw)
    except (ValidationError, ValueError):
        # 坏数据不该让整个频道的订阅功能报错：记一行日志，按空的处理（写回时覆盖掉）
        logger.warning(f"频道订阅数据格式不对，按空处理: chat={chat_key}")
        return ChannelSubscriptions()


async def load(chat_key: str) -> ChannelSubscriptions:
    return _parse(await plugin.store.get(chat_key=chat_key, store_key=STORE_KEY), chat_key)


async def save(chat_key: str, subs: ChannelSubscriptions) -> None:
    if subs.items:
        await plugin.store.set(chat_key=chat_key, store_key=STORE_KEY, value=subs.model_dump_json())
    else:
        await plugin.store.delete(chat_key=chat_key, store_key=STORE_KEY)


async def delete_channel(chat_key: str) -> None:
    await plugin.store.delete(chat_key=chat_key, store_key=STORE_KEY)


async def all_channels() -> List[Tuple[str, ChannelSubscriptions]]:
    """所有有订阅的频道"""
    rows = await DBPluginData.filter(plugin_key=plugin.key, data_key=STORE_KEY, target_user_id="").values_list(
        "target_chat_key", "data_value"
    )
    return [(str(chat_key), _parse(value, str(chat_key))) for chat_key, value in rows if chat_key]


async def count_by_channel() -> Dict[str, int]:
    """每个频道的订阅条数（只解析 JSON 里的条目数，不建模型）"""
    counts: Dict[str, int] = {}
    rows = await DBPluginData.filter(plugin_key=plugin.key, data_key=STORE_KEY, target_user_id="").values_list(
        "target_chat_key", "data_value"
    )
    for chat_key, value in rows:
        try:
            items = json.loads(value or "{}").get("items", [])
        except (ValueError, AttributeError):
            continue
        if chat_key and isinstance(items, list) and items:
            counts[str(chat_key)] = len(items)
    return counts


def reset_state() -> None:
    global _locks_loop
    _locks.clear()
    _locks_loop = None
