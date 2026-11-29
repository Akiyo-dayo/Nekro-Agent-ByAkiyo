"""插件对象与配置

插件配置的实例覆盖不看 `overridable`（那是核心配置的作用域规则）：租户写实例覆盖时，
只有标了 `platform_only` / `tenant_may_only_lower` 的字段会被拦（`routers/plugins.py` 的租户判据）。所以：

- 平台方地址与开关（必应 / FxTwitter 地址、两个代理开关、搜索冷却）标 `platform_only`，并且运行时一律经
  `platform_config` 只读全局层：磁盘上残留的旧实例覆盖、以后漏标的字段都到不了出站请求。
- 搜索配置（`TENANT_SEARCH_FIELDS`：搜索后端、SearXNG 地址、Tavily Key）实例上可以自带，按「整套」判
  （`methods._search_setup`）：实例填了任何一项，就整套用实例的，缺的项不拿平台方的补；一项都没填才整套用
  平台方全局层的。实例填的 SearXNG 地址按租户出站（只许公网、跳转逐跳复检）；平台方全局层的照旧按平台方出站。
- 次数、条数与资源上限标 `tenant_may_only_lower`，运行时取「全局值与实例值里小的那个」。
  每小时次数的 0 表示关闭（不是不限），不标 `zero_means_unlimited`：平台方填 0 关掉的方法，租户开不回来。
- 热榜源列表租户只能在平台方启用的源里再挑，运行时取两者的交集。
"""

from typing import Any, List, Literal, cast

from pydantic import Field, field_validator

from nekro_agent.api import i18n
from nekro_agent.api.plugin import ConfigBase, ExtraField, NekroPlugin

plugin = NekroPlugin(
    name="信息摄入",
    module_name="info_intake",
    description="联网搜索、读网页正文、看国内热榜、查 X 用户的公开动态（都不登录）",
    version="0.1.0",
    author="Akiyo_dayo",
    url="https://github.com/Akiyo-dayo/Nekro-Agent-ByAkiyo",
    i18n_name=i18n.i18n_text(
        zh_CN="信息摄入",
        en_US="Info Intake",
    ),
    i18n_description=i18n.i18n_text(
        zh_CN="联网搜索、读网页正文、看国内热榜、查 X 用户的公开动态（都不登录）",
        en_US="Web search, readable page text, Chinese trending lists and public X profiles (no login)",
    ),
    allow_sleep=True,
    sleep_brief="需要联网搜索、读某个网页的正文、看今天的热榜热点，或查 X（推特）用户的公开资料和最近推文时激活。",
)

HotSourceKey = Literal["weibo", "toutiao", "bilibili", "baidu"]

# 早先版本有过的源键 -> 现在顶替它的源键。旧配置里存着这些键时照换，免得整份配置校验失败、插件起不来。
# 知乎热榜接口改成要登录（返回 401），换成了今日头条。
_RETIRED_HOT_SOURCES = {"zhihu": "toutiao"}

# 实例上可以自带的搜索配置（不标 `platform_only`）：运行时按「整套」判，见 `methods._search_setup`
TENANT_SEARCH_FIELDS = ("SEARCH_BACKEND", "SEARXNG_URL", "TAVILY_API_KEY")

_BACKEND_DESC_ZH = (
    "`bing`：像浏览器一样打开必应搜索结果页（不用密钥）；`searxng`：自建 SearXNG；"
    "`tavily`：Tavily 商用搜索（需填 API Key）。选了 SearXNG / Tavily 却没填地址或密钥时自动改用必应。"
    "实例上可以自带搜索配置：后端、SearXNG 地址、Tavily Key 填了任何一项，就整套用实例自己的"
    "（缺的项不借平台方的），一项都没填才用平台方的"
)
_SEARXNG_DESC_ZH = (
    "自建 SearXNG 的根地址，例如 `http://searxng:8080`；需要在 SearXNG 的 settings.yml 里把 `json` 加进 "
    "`search.formats`。实例上自填的地址必须是公网地址：内网、本机、链路本地、云元数据地址以及跳转到这些地址的"
    "都会被拒，代理跟「外网请求走系统代理」"
)
_TAVILY_DESC_ZH = (
    "Tavily 搜索的密钥 <a href='https://app.tavily.com/' target='_blank' rel='noopener noreferrer'>获取地址</a>。"
    "实例上填了自己的 Key 就用自己的；实例填了搜索配置却没填 Key 时不会借用平台方的 Key"
)
_SEARXNG_PROXY_DESC_ZH = (
    "自建实例一般在本机或内网，默认直连：关闭时直接连 SearXNG，也不读进程环境变量里的代理（HTTP(S)_PROXY）；"
    "打开时走系统设置里的默认代理。只管平台方在全局配置里填的 SearXNG，实例自填的 SearXNG 跟「外网请求走系统代理」"
)


@plugin.mount_config()
class InfoIntakeConfig(ConfigBase):
    """信息摄入插件配置"""

    SEARCH_BACKEND: Literal["bing", "searxng", "tavily"] = Field(
        default="bing",
        title="搜索后端",
        description=_BACKEND_DESC_ZH,
        json_schema_extra=ExtraField(
            i18n_title=i18n.i18n_text(zh_CN="搜索后端", en_US="Search backend"),
            i18n_description=i18n.i18n_text(
                zh_CN=_BACKEND_DESC_ZH,
                en_US=(
                    "`bing`: open Bing's results page like a browser (no key needed); `searxng`: self-hosted SearXNG; "
                    "`tavily`: Tavily commercial search (API key required). SearXNG / Tavily without an address "
                    "or key falls back to Bing. An instance may bring its own search setup: once it fills in any of "
                    "the backend, SearXNG URL or Tavily key, the whole setup comes from the instance (missing items "
                    "are not borrowed from the platform); only when it fills in none is the platform's used"
                ),
            ),
        ).model_dump(),
    )
    BING_BASE_URL: str = Field(
        default="https://www.bing.com",
        title="必应地址",
        description="必应搜索的根地址；国内网络可以改成 `https://cn.bing.com`。走「外网请求走系统代理」那个开关",
        json_schema_extra=ExtraField(
            platform_only=True,
            placeholder="https://www.bing.com",
            i18n_title=i18n.i18n_text(zh_CN="必应地址", en_US="Bing base URL"),
            i18n_description=i18n.i18n_text(
                zh_CN="必应搜索的根地址；国内网络可以改成 `https://cn.bing.com`。走「外网请求走系统代理」那个开关",
                en_US="Root URL for Bing search; use `https://cn.bing.com` on mainland China networks. "
                "Follows the system proxy switch for external requests",
            ),
        ).model_dump(),
    )
    SEARXNG_URL: str = Field(
        default="",
        title="SearXNG 地址",
        description=_SEARXNG_DESC_ZH,
        json_schema_extra=ExtraField(
            placeholder="http://searxng:8080",
            i18n_title=i18n.i18n_text(zh_CN="SearXNG 地址", en_US="SearXNG URL"),
            i18n_description=i18n.i18n_text(
                zh_CN=_SEARXNG_DESC_ZH,
                en_US=(
                    "Root URL of your SearXNG instance, e.g. `http://searxng:8080`; `json` must be listed in "
                    "`search.formats` of its settings.yml. An address set on an instance must be public: private, "
                    "loopback, link-local and cloud metadata addresses, and redirects to them, are refused; it "
                    "follows the system proxy switch for external requests"
                ),
            ),
        ).model_dump(),
    )
    SEARXNG_USE_PROXY: bool = Field(
        default=False,
        title="访问 SearXNG 走系统代理",
        description=_SEARXNG_PROXY_DESC_ZH,
        json_schema_extra=ExtraField(
            platform_only=True,
            i18n_title=i18n.i18n_text(zh_CN="访问 SearXNG 走系统代理", en_US="Use system proxy for SearXNG"),
            i18n_description=i18n.i18n_text(
                zh_CN=_SEARXNG_PROXY_DESC_ZH,
                en_US=(
                    "Self-hosted instances usually live on the same host or LAN, so this defaults to a direct connection "
                    "that also ignores HTTP(S)_PROXY environment variables; when on, the system default proxy is used. "
                    "Applies only to the platform's SearXNG in the global config; a SearXNG set on an instance follows "
                    "the system proxy switch for external requests"
                ),
            ),
        ).model_dump(),
    )
    TAVILY_API_KEY: str = Field(
        default="",
        title="Tavily API Key",
        description=_TAVILY_DESC_ZH,
        json_schema_extra=ExtraField(
            is_secret=True,
            i18n_title=i18n.i18n_text(zh_CN="Tavily API Key", en_US="Tavily API Key"),
            i18n_description=i18n.i18n_text(
                zh_CN=_TAVILY_DESC_ZH,
                en_US=(
                    "Tavily search API key <a href='https://app.tavily.com/' target='_blank' "
                    "rel='noopener noreferrer'>Get one</a>. An instance that fills in its own key uses it; an instance "
                    "that set up its own search without a key never borrows the platform's key"
                ),
            ),
        ).model_dump(),
    )
    SEARCH_MAX_RESULTS: int = Field(
        default=5,
        ge=1,
        le=10,
        title="搜索默认条数",
        description="模型没指定条数时返回几条（1 ~ 10）",
        json_schema_extra=ExtraField(tenant_may_only_lower=True).model_dump(),
    )
    SEARCH_THROTTLE_SECONDS: int = Field(
        default=10,
        ge=0,
        title="同一关键词的搜索冷却(秒)",
        description="同一个频道在这段时间内重复搜同一个关键词会被拒绝；0 表示不限制",
        # 0 是「不限制」、数越大越严，和「只能调低」方向相反：直接归平台方
        json_schema_extra=ExtraField(platform_only=True).model_dump(),
    )
    PAGE_MAX_BYTES: int = Field(
        default=2 * 1024 * 1024,
        ge=16 * 1024,
        le=16 * 1024 * 1024,
        title="网页下载上限(字节)",
        description="读网页时最多下载这么多（解压后），超出部分直接截断",
        json_schema_extra=ExtraField(tenant_may_only_lower=True).model_dump(),
    )
    PAGE_MAX_CHARS: int = Field(
        default=6000,
        ge=500,
        le=50000,
        title="网页正文字数上限",
        description="交给模型的网页正文最多保留多少字",
        json_schema_extra=ExtraField(tenant_may_only_lower=True).model_dump(),
    )
    REQUEST_TIMEOUT: int = Field(
        default=15,
        ge=3,
        le=60,
        title="外部请求总时限(秒)",
        description="一次搜索、读网页（含跳转与读正文）、拉热榜或查 X 的总时限",
        json_schema_extra=ExtraField(tenant_may_only_lower=True).model_dump(),
    )
    HOT_SOURCES: List[HotSourceKey] = Field(
        default=["weibo", "toutiao", "bilibili", "baidu"],
        title="启用的热榜源",
        description=(
            "可选 weibo（微博热搜）、toutiao（今日头条热榜）、bilibili（B 站热门）、baidu（百度热搜）；"
            "实例上只能在平台方启用的源里再挑"
        ),
        json_schema_extra=ExtraField(
            i18n_title=i18n.i18n_text(zh_CN="启用的热榜源", en_US="Enabled trending sources"),
            i18n_description=i18n.i18n_text(
                zh_CN=(
                    "可选 weibo（微博热搜）、toutiao（今日头条热榜）、bilibili（B 站热门）、baidu（百度热搜）；"
                    "实例上只能在平台方启用的源里再挑"
                ),
                en_US=(
                    "Any of weibo (Weibo hot search), toutiao (Toutiao trending), bilibili (Bilibili popular), "
                    "baidu (Baidu hot search); an instance can only pick among the sources the platform enabled"
                ),
            ),
        ).model_dump(),
    )
    HOT_LIST_LIMIT: int = Field(
        default=15,
        ge=1,
        le=50,
        title="每个热榜源最多几条",
        description="每个源返回的条数上限",
        json_schema_extra=ExtraField(tenant_may_only_lower=True).model_dump(),
    )
    FXTWITTER_API_BASE: str = Field(
        default="https://api.fxtwitter.com",
        title="FxTwitter 接口地址",
        description="查 X 公开资料用的 FxTwitter 接口；自建 FxEmbed 时改成自己的地址",
        json_schema_extra=ExtraField(platform_only=True).model_dump(),
    )
    USE_PROXY: bool = Field(
        default=True,
        title="外网请求走系统代理",
        description=(
            "商用搜索、必应、读网页、热榜、FxTwitter 是否走系统设置里的默认代理（含单独填的代理用户名 / 密码）。"
            "关掉或没配默认代理时，照常按进程环境变量里的代理出网，没有就直连。"
            "读网页与必应搜索只支持直连或 HTTP(S) 代理：默认代理是 SOCKS 时请关掉此项，或把默认代理换成 HTTP 代理"
        ),
        json_schema_extra=ExtraField(platform_only=True).model_dump(),
    )
    SEARCH_CALLS_PER_HOUR: int = Field(
        default=30,
        ge=0,
        title="每个频道每小时最多搜索几次",
        description="`web_search` 每调用一次算一次；填 0 表示关闭联网搜索",
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(
                zh_CN="每个频道每小时最多搜索几次",
                en_US="Max web searches per channel per hour",
            ),
            i18n_description=i18n.i18n_text(
                zh_CN="`web_search` 每调用一次算一次；填 0 表示关闭联网搜索",
                en_US="Each `web_search` call counts once; 0 turns web search off",
            ),
        ).model_dump(),
    )
    READ_PAGE_CALLS_PER_HOUR: int = Field(
        default=60,
        ge=0,
        title="每个频道每小时最多读几次网页",
        description="`read_webpage` 每调用一次算一次；填 0 表示关闭读网页",
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(
                zh_CN="每个频道每小时最多读几次网页",
                en_US="Max page reads per channel per hour",
            ),
            i18n_description=i18n.i18n_text(
                zh_CN="`read_webpage` 每调用一次算一次；填 0 表示关闭读网页",
                en_US="Each `read_webpage` call counts once; 0 turns page reading off",
            ),
        ).model_dump(),
    )
    HOT_LIST_CALLS_PER_HOUR: int = Field(
        default=30,
        ge=0,
        title="每个频道每小时最多看几次热榜",
        description="`get_hot_list` 每调用一次算一次，各个源共用这个次数；填 0 表示关闭热榜",
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(
                zh_CN="每个频道每小时最多看几次热榜",
                en_US="Max trending list lookups per channel per hour",
            ),
            i18n_description=i18n.i18n_text(
                zh_CN="`get_hot_list` 每调用一次算一次，各个源共用这个次数；填 0 表示关闭热榜",
                en_US="Each `get_hot_list` call counts once, shared by all sources; 0 turns trending lists off",
            ),
        ).model_dump(),
    )
    X_CALLS_PER_HOUR: int = Field(
        default=30,
        ge=0,
        title="每个频道每小时最多查几次 X 用户",
        description="`get_x_user` 每调用一次算一次；填 0 表示关闭查 X 用户",
        json_schema_extra=ExtraField(
            tenant_may_only_lower=True,
            i18n_title=i18n.i18n_text(
                zh_CN="每个频道每小时最多查几次 X 用户",
                en_US="Max X profile lookups per channel per hour",
            ),
            i18n_description=i18n.i18n_text(
                zh_CN="`get_x_user` 每调用一次算一次；填 0 表示关闭查 X 用户",
                en_US="Each `get_x_user` call counts once; 0 turns X lookups off",
            ),
        ).model_dump(),
    )

    @field_validator("HOT_SOURCES", mode="before")
    @classmethod
    def _replace_retired_hot_sources(cls, value: Any) -> Any:
        """旧配置里的已下线源键换成顶替它的源，去重后保持原顺序；其他形状原样交给类型校验"""
        if not isinstance(value, list):
            return value
        replaced: List[Any] = []
        for item in value:
            key = _RETIRED_HOT_SOURCES.get(item, item) if isinstance(item, str) else item
            if key not in replaced:
                replaced.append(key)
        return replaced


class GlobalConfigView:
    """只读全局层的配置视图：读字段时不经实例覆盖（写入请走插件配置页）"""

    def __init__(self, owner: NekroPlugin) -> None:
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._owner.get_global_config(), name)


# 按当前实例解析的配置：只用来读租户可以调低的上限类字段与实例自带的搜索配置（`TENANT_SEARCH_FIELDS`）
config: InfoIntakeConfig = plugin.get_config(InfoIntakeConfig)
# 平台方地址、凭据、代理开关与各项上限的平台值：只读全局层，实例覆盖到不了
# （搜索配置的实例值另由 `methods._search_setup` 按整套判）
platform_config: InfoIntakeConfig = cast(InfoIntakeConfig, GlobalConfigView(plugin))
