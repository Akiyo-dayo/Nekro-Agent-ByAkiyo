"""插件对象与配置

上限类字段都标 `tenant_may_only_lower`，运行时取「全局值与实例值里小的那个」（`methods._capped`），
与信息摄入同一个口径：租户只能把上限调得更严，调不松。每小时次数的 0 表示关闭下载（不是不限）。

没有单独的代理开关：yt-dlp 用系统设置里的默认代理（配了就用，没配就按进程环境变量），
B 站快路径与直链下载走下载防护的传输层（只认环境变量里的 HTTP(S) 代理）。
"""

from typing import Any, cast

from pydantic import Field

from nekro_agent.api import i18n
from nekro_agent.api.plugin import ConfigBase, ExtraField, NekroPlugin

plugin = NekroPlugin(
    name="媒体抓取",
    module_name="media_fetch",
    description="搜 B 站 / YouTube 视频、查 UP 主最新投稿，把网页上的公开视频下载下来发到聊天里（都不登录）",
    version="0.1.0",
    author="Akiyo_dayo",
    url="https://github.com/Akiyo-dayo/Nekro-Agent-ByAkiyo",
    i18n_name=i18n.i18n_text(zh_CN="媒体抓取", en_US="Media Fetch"),
    i18n_description=i18n.i18n_text(
        zh_CN="搜 B 站 / YouTube 视频、查 UP 主最新投稿，把网页上的公开视频下载下来发到聊天里（都不登录）",
        en_US="Search Bilibili / YouTube videos, list an uploader's latest uploads, and download public videos "
        "from web pages into the chat (no login)",
    ),
    allow_sleep=True,
    sleep_brief="用户要找视频、看某个 UP 主 / 频道的最新投稿，或者要你把一个视频链接里的视频发出来时激活。",
)


@plugin.mount_config()
class MediaFetchConfig(ConfigBase):
    """媒体抓取插件配置"""

    MAX_VIDEO_SIZE_MB: int = Field(
        default=100,
        ge=1,
        le=2048,
        title="单个视频大小上限(MB)",
        description="超过这个大小的视频不下载，告诉模型可以改发链接。实例上只能调低",
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(zh_CN="单个视频大小上限(MB)", en_US="Max video size (MB)"),
            i18n_description=i18n.i18n_text(
                zh_CN="超过这个大小的视频不下载，告诉模型可以改发链接。实例上只能调低",
                en_US="Videos larger than this are not downloaded; the model is told to send the link instead. "
                "Instances can only lower it",
            ),
        ).model_dump(),
    )
    MAX_VIDEO_DURATION_MINUTES: int = Field(
        default=30,
        ge=1,
        le=600,
        title="单个视频时长上限(分钟)",
        description="先取元数据判时长，超过的不下载。实例上只能调低",
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(zh_CN="单个视频时长上限(分钟)", en_US="Max video duration (minutes)"),
            i18n_description=i18n.i18n_text(
                zh_CN="先取元数据判时长，超过的不下载。实例上只能调低",
                en_US="Duration is checked from metadata first; longer videos are not downloaded. "
                "Instances can only lower it",
            ),
        ).model_dump(),
    )
    DOWNLOAD_TIMEOUT_SECONDS: int = Field(
        default=300,
        ge=30,
        le=3600,
        title="下载总时限(秒)",
        description=(
            "一次下载（含取元数据、下载、合并）的总时限。发视频在后台跑，用满这个时限；"
            "`download_video` 要把路径交回沙盒，时限另受沙盒超时限制。实例上只能调低"
        ),
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(zh_CN="下载总时限(秒)", en_US="Download timeout (seconds)"),
            i18n_description=i18n.i18n_text(
                zh_CN=(
                    "一次下载（含取元数据、下载、合并）的总时限。发视频在后台跑，用满这个时限；"
                    "`download_video` 要把路径交回沙盒，时限另受沙盒超时限制。实例上只能调低"
                ),
                en_US=(
                    "Total time for one download (metadata, download, merge). Sending runs in the background and "
                    "uses the full limit; `download_video` hands a path back to the sandbox, so it is also bounded "
                    "by the sandbox timeout. Instances can only lower it"
                ),
            ),
        ).model_dump(),
    )
    VIDEOS_PER_HOUR: int = Field(
        default=10,
        ge=0,
        title="每个频道每小时最多下载几个视频",
        description="`send_video` 与 `download_video` 共用这个次数；填 0 表示关闭下载（搜索与查投稿照常可用）",
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(
                zh_CN="每个频道每小时最多下载几个视频", en_US="Max video downloads per channel per hour"
            ),
            i18n_description=i18n.i18n_text(
                zh_CN="`send_video` 与 `download_video` 共用这个次数；填 0 表示关闭下载（搜索与查投稿照常可用）",
                en_US="Shared by `send_video` and `download_video`; 0 turns downloading off "
                "(search and listing still work)",
            ),
        ).model_dump(),
    )


class GlobalConfigView:
    """只读全局层的配置视图：读字段时不经实例覆盖"""

    def __init__(self, owner: NekroPlugin) -> None:
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._owner.get_global_config(), name)


# 按当前实例解析的配置
config: MediaFetchConfig = plugin.get_config(MediaFetchConfig)
# 各项上限的平台值：只读全局层，实例覆盖到不了
platform_config: MediaFetchConfig = cast(MediaFetchConfig, GlobalConfigView(plugin))
