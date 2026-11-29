"""
# 视频读取与分析 (video_analysis)

让 AI 读取并分析视频：抽帧交给视觉模型，可选转写音轨，结果在后台跑完后自动发回会话。

## 沙盒方法

- `analyze_video(source, question)`: `source` 是聊天里 OneBot 视频的 `message:<编号>`、
  收到的文件路径（`/app/uploads/...`）、沙盒共享目录路径（`/app/shared/...`）或 http(s) 链接。
  方法立即返回，只说明已经开始；分析在后台进行，完成后把结果推回本会话并触发主 Agent 再回一轮。

## 处理流程

1. 把来源落成隔离工作目录里的一份私有副本（链接走现有出站防护，每一跳重定向都校验，边下边计数）。
   B 站视频页用公开接口换成低清 MP4，顺带取官方字幕或 AI 字幕（`bilibili.py`）。
2. `ffprobe` 读元数据，查时长与分辨率限额。
3. 分析模型组是 Gemini 原生接口、且视频在直传限额以内时，原视频直接交给模型（`native.py`），成功即结束；
   失败或超时落回下面的抽帧。
4. 默认均匀采样并含首尾帧，可选场景切分。逐个时间点 seek 抽帧，不解码全片。
5. 有 B 站字幕时用字幕；否则可选抽音轨，走配置的转写模型组（OpenAI 兼容 `/audio/transcriptions`）。
6. 分批发给视觉模型，多于一批或有转写时再汇总一次。
7. 工作目录在 `finally` 里删除，异常路径同样删除。

## 配置

全部在插件配置里，见 `plugin.py`。限额都有保守默认值与不可越过的硬上限，实例覆盖只能收紧；
`MAX_CONCURRENT_JOBS` 与 `MAX_JOBS_PER_INSTANCE` 是进程级的，不可覆盖。
分析不再跑在沙盒容器里，总超时不受沙盒超时约束。

## 依赖

需要 PATH 上有 `ffmpeg` 与 `ffprobe`，官方镜像已内置。缺失时插件在调用时报错，不影响启动。

## 原视频直传

分析模型组是 Gemini 原生接口、开关开着、容器 Gemini 认得、时长与大小都在直传限额以内时才直传（见 `native.py`）。
14 MB 以内随请求内联，更大的先传到 Gemini 文件接口、用完删除；任何失败或超出时间份额都落回抽帧。
`generateContent` 与抽帧同一记账场景（插件）。
"""

from . import main
from .plugin import plugin

__all__ = ["main", "plugin"]
