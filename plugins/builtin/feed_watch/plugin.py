"""插件对象与配置

三个配置项，默认开着就能用：

- `POLL_INTERVAL_MINUTES`：多久查一次。数越小越频繁、出站越多，和「租户只能调低」的方向相反，所以归平台方
  （`platform_only`），运行时只读全局层（`platform_config`）。
- `MAX_SUBSCRIPTIONS_PER_CHANNEL` / `MAX_SUBSCRIPTIONS_TOTAL`：标 `tenant_may_only_lower`，运行时取「全局值与
  当前实例生效值里小的那个」（`methods._capped`），磁盘上残留的旧覆盖也到不了更大的值。
"""

from typing import Any, cast

from pydantic import Field

from nekro_agent.api import i18n
from nekro_agent.api.plugin import ConfigBase, ExtraField, NekroPlugin

plugin = NekroPlugin(
    name="订阅推送",
    module_name="feed_watch",
    description="盯着 B 站 UP 主、RSS / Atom 源、X 用户，有新内容就告诉 AI，由它决定怎么在群里说",
    version="0.1.0",
    author="Akiyo_dayo",
    url="https://github.com/Akiyo-dayo/Nekro-Agent-ByAkiyo",
    i18n_name=i18n.i18n_text(
        zh_CN="订阅推送",
        en_US="Feed Watch",
    ),
    i18n_description=i18n.i18n_text(
        zh_CN="盯着 B 站 UP 主、RSS / Atom 源、X 用户，有新内容就告诉 AI，由它决定怎么在群里说",
        en_US="Watch Bilibili uploaders, RSS / Atom feeds and X users; new posts are handed to the AI to share",
    ),
    allow_sleep=True,
    sleep_brief=(
        "用户想让你盯着某个 B 站 UP 主、博客 / RSS 源、YouTube 频道或 X 账号，「更新了告诉我们」时激活；"
        "查看、取消已有的订阅也用它。"
    ),
)


_INTERVAL_DESC_ZH = (
    "每条订阅隔多久检查一次（最少 5 分钟），实际时间会随机前后错开一点，免得同一时刻一起去拉；"
    "连续失败时按指数退避，最长 6 小时查一次"
)
_PER_CHANNEL_DESC_ZH = "一个频道最多能有几条订阅；实例上只能调得更小"
_TOTAL_DESC_ZH = "订阅总数上限：平台方的值管整个系统，实例上调小的值只管这个实例名下所有频道的订阅加起来"


@plugin.mount_config()
class FeedWatchConfig(ConfigBase):
    """订阅推送插件配置"""

    POLL_INTERVAL_MINUTES: int = Field(
        default=15,
        ge=5,
        le=1440,
        title="检查间隔(分钟)",
        description=_INTERVAL_DESC_ZH,
        json_schema_extra=ExtraField(
            platform_only=True,
            i18n_title=i18n.i18n_text(zh_CN="检查间隔(分钟)", en_US="Check interval (minutes)"),
            i18n_description=i18n.i18n_text(
                zh_CN=_INTERVAL_DESC_ZH,
                en_US=(
                    "How often each subscription is checked (at least 5 minutes), with a little random jitter so "
                    "checks do not all fire at once; repeated failures back off exponentially, up to every 6 hours"
                ),
            ),
        ).model_dump(),
    )
    MAX_SUBSCRIPTIONS_PER_CHANNEL: int = Field(
        default=20,
        ge=1,
        le=200,
        title="每个频道最多几条订阅",
        description=_PER_CHANNEL_DESC_ZH,
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(zh_CN="每个频道最多几条订阅", en_US="Max subscriptions per channel"),
            i18n_description=i18n.i18n_text(
                zh_CN=_PER_CHANNEL_DESC_ZH,
                en_US="How many subscriptions one channel may have; an instance can only lower it",
            ),
        ).model_dump(),
    )
    MAX_SUBSCRIPTIONS_TOTAL: int = Field(
        default=500,
        ge=1,
        le=100000,
        title="订阅总数上限",
        description=_TOTAL_DESC_ZH,
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(zh_CN="订阅总数上限", en_US="Max subscriptions in total"),
            i18n_description=i18n.i18n_text(
                zh_CN=_TOTAL_DESC_ZH,
                en_US=(
                    "Upper bound on subscriptions: the platform value covers the whole system; a lower value set on "
                    "an instance covers all channels of that instance together"
                ),
            ),
        ).model_dump(),
    )


class GlobalConfigView:
    """只读全局层的配置视图：读字段时不经实例覆盖"""

    def __init__(self, owner: NekroPlugin) -> None:
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._owner.get_global_config(), name)


# 按当前实例解析的配置：只用来读租户可以调低的两个上限
config: FeedWatchConfig = plugin.get_config(FeedWatchConfig)
# 全局层：检查间隔与两个上限的平台值
platform_config: FeedWatchConfig = cast(FeedWatchConfig, GlobalConfigView(plugin))
