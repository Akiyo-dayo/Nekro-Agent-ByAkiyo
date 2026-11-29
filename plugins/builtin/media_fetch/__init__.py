"""
# 媒体抓取 (media_fetch)

让 AI 能「找视频、发视频」：搜 B 站 / YouTube、查 UP 主或频道的最新投稿、把网页上的公开视频下载成 MP4 发到聊天里。
全部不登录：B 站走共享模块 `nekro_agent/services/bilibili_public.py`（WBI 签名 + 匿名设备 cookie），
其它网站走 yt-dlp（只用站点专用解析器）。

## 沙盒方法

- `search_videos(site, keyword, count=5)`：B 站或 YouTube 按关键词搜视频
- `list_uploader_videos(site, uploader, count=5)`：UP 主（mid、空间链接或昵称）/ YouTube 频道（链接或 @handle）的总数与最新几条
- `send_video(url, caption="")`：后台下载并发到当前聊天；OneBot 发成可播放的视频，其它平台作为文件发
- `download_video(url)`：下载成 MP4，返回沙盒里的路径（不发送）

搜索结果与视频标题都作为不可信内容交回模型。

## 配置

单个视频的大小 / 时长上限、下载总时限、每个频道每小时下载次数（0 = 关闭下载），实例上都只能调低。
yt-dlp 用系统设置里的默认代理。ffmpeg 只在 NA 进程里用（合并音视频流），沙盒镜像不需要。
"""

from . import methods
from .plugin import plugin

__all__ = ["methods", "plugin"]
