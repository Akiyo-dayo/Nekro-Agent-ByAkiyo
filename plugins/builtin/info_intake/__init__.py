"""
# 信息摄入 (info_intake)

让 AI 能「网上冲浪」：联网搜索、读网页正文、看国内热榜、查 X（推特）用户的公开动态。全部不登录。

## 沙盒方法

- `web_search(query, max_results=0)`：搜索，后端可在配置里换（自建 SearXNG / Tavily）
- `read_webpage(url)`：抓网页、提取正文；只放行 http(s) 公网地址，内网与跳转到内网的一律拒绝
- `get_hot_list(source="all")`：微博热搜、今日头条热榜、B 站热门、百度热搜；某个源挂了只少那一段
- `get_x_user(username, count=5)`：经 FxTwitter 公开接口查资料与最近推文；查不到就如实说需要登录才能看

结果全部作为不可信内容交回模型，不进 SYSTEM 消息。

## 配置

默认关闭，由平台方在插件管理里打开。搜索后端选 `searxng` 时填 `SEARXNG_URL`（SearXNG 需开启 json 输出），
选 `tavily` 时填 `TAVILY_API_KEY`。其余项（下载上限、正文字数、总时限、热榜源、代理）有默认值。
实例上可以自带这三项搜索配置：填了任何一项就整套用实例的（缺的不借平台方的），一项都没填才用平台方的；
实例自填的 SearXNG 地址只许公网。
"""

from . import methods
from .plugin import plugin

__all__ = ["methods", "plugin"]
