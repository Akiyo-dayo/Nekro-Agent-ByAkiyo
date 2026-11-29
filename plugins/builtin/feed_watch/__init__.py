"""
# 订阅推送 (feed_watch)

群友常说「这个 UP 主更新了告诉我们」「盯一下这个博客 / 频道」：AI 可以在当前频道订阅一个来源，
后台定时检查，有新内容就以外部资料的形式通知 AI，由它决定怎么在群里说。插件自己不往群里发文字。

## 来源

- `bilibili_up`：B 站 UP 主（UID、空间链接或昵称），经 B 站公开接口取最新投稿，不登录
- `rss`：任意 RSS / Atom 地址；给博客首页也行，会在页面里找它声明的订阅源。YouTube 频道用
  `https://www.youtube.com/feeds/videos.xml?channel_id=<频道 ID>`
- `x_user`：X（推特）用户，经信息摄入插件同一个 FxTwitter 公开接口取最近推文，不登录

## 沙盒方法

- `subscribe(source_type, target, note="")`：订阅；现有内容只记作基线，不推历史
- `list_subscriptions()`：当前频道的订阅（编号、类型、名称、上次检查、最近一次错误）
- `unsubscribe(subscription_id)`：取消

## 配置

默认开着就能用。`POLL_INTERVAL_MINUTES`（默认 15，最少 5，归平台方）、`MAX_SUBSCRIPTIONS_PER_CHANNEL`
（默认 20）、`MAX_SUBSCRIPTIONS_TOTAL`（默认 500）；后两项实例上只能调小。
连续失败按指数退避（最长 6 小时）；B 站请求全进程排队、两次之间隔几秒。
订阅存在插件数据里，频道或实例被删除时一起删掉。
"""

from . import methods
from .plugin import plugin

__all__ = ["methods", "plugin"]
