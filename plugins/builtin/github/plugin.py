from pydantic import Field

from nekro_agent.api import i18n
from nekro_agent.api.plugin import ConfigBase, ExtraField, NekroPlugin

# 创建插件实例
plugin = NekroPlugin(
    name="GitHub 消息推送",
    module_name="github",
    description="接收 GitHub Webhook 消息并处理，支持订阅仓库消息",
    version="0.1.0",
    author="KroMiose",
    url="https://github.com/KroMiose/nekro-agent",
    i18n_name=i18n.i18n_text(
        zh_CN="GitHub 消息推送",
        en_US="GitHub Push Notifications",
    ),
    i18n_description=i18n.i18n_text(
        zh_CN="接收 GitHub Webhook 消息并处理，支持订阅仓库消息",
        en_US="Receives and processes GitHub Webhook messages with repository subscription support",
    ),
    allow_sleep=True,
    sleep_brief="用于 GitHub 仓库订阅、Webhook 消息与订阅管理。只有在涉及 GitHub 仓库跟踪时再激活。",
)


@plugin.mount_config()
class GitHubConfig(ConfigBase):
    """GitHub配置"""

    WEBHOOK_SECRET: str = Field(
        default="",
        title="GitHub Webhook 密钥",
        json_schema_extra=ExtraField(
            is_secret=True,
            i18n_title=i18n.i18n_text(
                zh_CN="GitHub Webhook 密钥",
                en_US="GitHub Webhook Secret",
            ),
            i18n_description=i18n.i18n_text(
                zh_CN="必填。与 GitHub 仓库 Webhook 设置里的 Secret 填同一个值；没填时插件拒收所有推送，防止有人伪造事件",
                en_US=(
                    "Required. Use the same value as the Secret in the repository webhook settings; "
                    "while empty the plugin rejects every delivery so nobody can forge events"
                ),
            ),
        ).model_dump(),
        description="必填。与 GitHub 仓库 Webhook 设置里的 Secret 填同一个值；没填时插件拒收所有推送，防止有人伪造事件",
    )


# 获取配置和插件存储
config: GitHubConfig = plugin.get_config(GitHubConfig)
store = plugin.store
