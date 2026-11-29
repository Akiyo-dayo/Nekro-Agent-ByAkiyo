"""统一错误类型系统

设计原则:
1. 通过继承定义具体错误类型，类名即错误标识
2. 每个错误类自包含国际化消息模板
3. 支持参数化消息，如 "配置项 '{key}' 不存在"
4. HTTP 状态码由错误类决定，非路由决定

使用示例:
    # 定义错误
    class ConfigNotFoundError(AppError):
        http_status = 404
        i18n_message = i18n_text(
            zh_CN="配置项 '{key}' 不存在",
            en_US="Configuration '{key}' not found",
        )
        def __init__(self, key: str, **kwargs):
            super().__init__(key=key, **kwargs)

    # 抛出错误
    raise ConfigNotFoundError(key="USE_MODEL_GROUP")
"""

from typing import Any, ClassVar, Dict, List, Optional

from .i18n import I18nDict, SupportedLang, i18n_text


class AppError(Exception):
    """应用基础异常类

    所有业务错误都应继承此类，并定义:
    - http_status: HTTP 状态码
    - i18n_message: 国际化消息模板（支持 {param} 插值）

    Attributes:
        detail: 技术细节，用于日志和调试，不暴露给用户
        data: 附加数据，可选返回给前端
        params: 消息模板插值参数
    """

    http_status: ClassVar[int] = 500
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="服务器内部错误",
        en_US="Internal server error",
    )

    def __init__(
        self,
        detail: Optional[str] = None,
        data: Any = None,
        **params: Any,
    ):
        self.detail = detail
        self.data = data
        self.params = params
        super().__init__(self.get_message(SupportedLang.ZH_CN))

    @classmethod
    def get_error_name(cls) -> str:
        """获取错误名称（类名）"""
        return cls.__name__

    def get_message(self, lang: SupportedLang) -> str:
        """获取本地化错误消息"""
        # 使用枚举的字符串值作为键来查找
        template = self.i18n_message.get(lang.value) or self.i18n_message.get(
            SupportedLang.ZH_CN.value,
            "Unknown error",
        )
        try:
            return template.format(**self.params) if self.params else template
        except KeyError:
            return template

    def to_response(self, lang: SupportedLang) -> Dict[str, Any]:
        """转换为 API 响应格式"""
        return {
            "error": self.get_error_name(),
            "message": self.get_message(lang),
            "detail": self.detail,
            "data": self.data,
        }


# ============================================================
# 通用错误
# ============================================================


class ValidationError(AppError):
    """请求参数验证失败"""

    http_status: ClassVar[int] = 400
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="请求参数无效: {reason}",
        en_US="Invalid request parameters: {reason}",
    )

    def __init__(self, reason: str, **kwargs: Any):
        super().__init__(reason=reason, **kwargs)


class NotFoundError(AppError):
    """资源不存在"""

    http_status: ClassVar[int] = 404
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="{resource}不存在",
        en_US="{resource} not found",
    )

    def __init__(self, resource: str, **kwargs: Any):
        super().__init__(resource=resource, **kwargs)


class ConflictError(AppError):
    """资源冲突"""

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="{resource}已存在",
        en_US="{resource} already exists",
    )

    def __init__(self, resource: str, **kwargs: Any):
        super().__init__(resource=resource, **kwargs)


class ConcurrentWriteConflictError(AppError):
    """并发写入撞车：整笔操作已回滚、没有留下半成品，稍后重试即可"""

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="{operation}与另一次并发写入撞车，整笔操作已回滚、没有留下半成品，请稍后重试",
        en_US="{operation} collided with a concurrent write and was rolled back in full; please retry shortly",
    )

    def __init__(self, operation: str, **kwargs: Any):
        super().__init__(operation=operation, **kwargs)


class RemoteWorldbookBusyError(AppError):
    """同一个租户已有一个远程世界书在下载：直接拒绝，不排队"""

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="已有一本远程世界书正在下载，等它完成后再试",
        en_US="Another remote worldbook is still downloading; try again when it finishes",
    )


class RemoteWorldbookImportedError(AppError):
    """这个来源已经导成了一本书；要换成新版本得明确要求替换"""

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="这个来源已经导入成《{book_name}》；要换成新版本，请先检查更新，再选「更新到新版本」",
        en_US='This source is already imported as "{book_name}"; check for updates and choose to update instead',
    )

    def __init__(self, book_name: str, **kwargs: Any):
        super().__init__(book_name=book_name, **kwargs)


class RemoteWorldbookDownloadError(AppError):
    """远程世界书下载或转换失败；`reason` 逐个地址写明原因（只写主机名）"""

    http_status: ClassVar[int] = 422
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="{reason}",
        en_US="{reason}",
    )

    def __init__(self, reason: str, **kwargs: Any):
        super().__init__(reason=reason, **kwargs)


class WorldbookAnalysisBusyError(AppError):
    """同一个租户已有一个世界书导入（或卡片检查）在分析：直接拒绝，不排队"""

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="已有一个导入或卡片检查正在分析，等它完成后再试",
        en_US="Another import or card check is still being analysed; try again when it finishes",
    )


class OperationFailedError(AppError):
    """操作失败（通用）"""

    http_status: ClassVar[int] = 500
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="{operation}失败",
        en_US="{operation} failed",
    )

    def __init__(self, operation: str, **kwargs: Any):
        super().__init__(operation=operation, **kwargs)


class NapCatOperationError(AppError):
    """内置 NapCat 的操作没做成，原因要原样带给用户

    `OperationFailedError` 只带一个操作名，英文界面上还会拼出「快速登录 failed」这种半中半英的提示，
    而原因藏在不给用户看的 `detail` 里。这里操作名与原因各给中英两份，两种界面都能看到完整的一句话。
    """

    http_status: ClassVar[int] = 502
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="{operation_zh}失败：{reason_zh}",
        en_US="{operation_en} failed: {reason_en}",
    )

    def __init__(self, operation_zh: str, operation_en: str, reason_zh: str, reason_en: str, **kwargs: Any):
        super().__init__(
            operation_zh=operation_zh,
            operation_en=operation_en,
            reason_zh=reason_zh,
            reason_en=reason_en,
            **kwargs,
        )


class NapCatStateError(NapCatOperationError):
    """同上，但原因是容器 / 登录此刻的状态不允许（容器没在跑、还没有可用的登录缓存……），用户改了状态再试即可"""

    http_status: ClassVar[int] = 409


# ============================================================
# 世界书语义校准与图谱门槛
# ============================================================


class SemanticProbeTimeoutError(AppError):
    """阈值校准超时：逐句算嵌入太慢，等下去只是让页面一直转圈

    归到 504 而不是 500：慢不是故障，句子少一点、晚一点再试就能成。
    """

    http_status: ClassVar[int] = 504
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="嵌入或向量库响应太慢，稍后再试",
        en_US="The embedding model or vector store is responding too slowly; try again later",
    )


class SemanticProbeUnavailableError(AppError):
    """阈值校准拿不到分数（嵌入模型或向量库出错）

    响应体只给一句「去检查嵌入模型组」，**不带**原始异常：校准页是管理员日常会点的地方，
    异常里可能带着上游地址、密钥片段或模型名，这些不该出现在浏览器里；原始内容只进日志。
    """

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="嵌入模型或向量库暂时不可用，先在系统设置里检查记忆的嵌入模型组",
        en_US="The embedding model or vector store is unavailable; check the memory embedding model group in settings",
    )


class NeighborMinScoreRangeError(AppError):
    """图谱的「相近门槛」值越界

    回 422 而不是 400：它是查询参数取值不对，与请求体校验失败不是同一类问题。
    """

    http_status: ClassVar[int] = 422
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="相近门槛要在 0.3 ~ 0.95 之间",
        en_US="The similarity threshold must be between 0.3 and 0.95",
    )


class DeploymentCapabilityError(AppError):
    """这件事在当前部署形态下做不到（不是失败，是没有这个能力）

    与 `OperationFailedError` 的分界是**有没有人能兜底**：重启系统要求进程退出后有监管者
    把它拉回来（Docker daemon 或配了 `Restart=always` 的 systemd），裸机 `uv run bot`
    两者都不是。这种情况回 500「重启系统失败」会让管理员去日志里找一个不存在的 bug ——
    它甚至会带一整条 `logger.exception` 堆栈（处理器对 >=500 就是这么记的）。

    因此归到 4xx 的能力边界一侧（与租户碰到跨租户共享作用域时的 403 同源），
    日志只留一条 WARNING，响应体里带上机器可读的 `data.reason_code` 供前端做 i18n 与禁用按钮。
    """

    http_status: ClassVar[int] = 403
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="当前部署形态不支持{operation}：{reason}",
        en_US="This deployment cannot {operation}: {reason}",
    )

    def __init__(self, operation: str, reason: str, **kwargs: Any):
        super().__init__(operation=operation, reason=reason, **kwargs)


class InstanceDisabledError(AppError):
    """实例已被停用（或其所属租户已被停用），不允许收发消息

    出站闸门用它**显式失败**而不是静默丢弃，是与入站相反的取舍：入站丢一条消息没有观察者，
    出站的调用方都有人在等结果——WebUI 主动发消息要给操作者一个说法，公告投递要把这条会话
    计入失败明细，运维告警要据此回落到邮件 / Webhook。静默成功会让这三处都以为消息发出去了。
    """

    http_status: ClassVar[int] = 503
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="实例 '{instance_key}' 已停用，消息未发送",
        en_US="Instance '{instance_key}' is disabled; the message was not sent",
    )

    def __init__(self, instance_key: str, **kwargs: Any):
        super().__init__(instance_key=instance_key, **kwargs)


class MessageVideoGoneError(AppError):
    """视频已被撤回或链接已失效，不会再恢复"""

    http_status: ClassVar[int] = 410
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="这个视频已无法播放",
        en_US="This video can no longer be played",
    )


class MessageVideoUnavailableError(AppError):
    """暂时取不到视频（协议端离线、上游失败），稍后可能恢复"""

    http_status: ClassVar[int] = 503
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="视频暂时无法播放",
        en_US="The video is temporarily unavailable",
    )


class MessageVideoBusyError(AppError):
    """同时在转发的视频太多（按用户或全局），关掉几个再试"""

    http_status: ClassVar[int] = 429
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="同时播放的视频太多，请关掉一些再试",
        en_US="Too many videos are playing at once; close some and try again",
    )


class AdapterUnavailableError(AppError):
    """适配器不可用"""

    http_status: ClassVar[int] = 503
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="适配器 '{adapter_key}' 当前不可用: {reason}",
        en_US="Adapter '{adapter_key}' is unavailable: {reason}",
    )

    def __init__(self, adapter_key: str, reason: str, **kwargs: Any):
        super().__init__(adapter_key=adapter_key, reason=reason, **kwargs)


# ============================================================
# 认证授权错误
# ============================================================


class UnauthorizedError(AppError):
    """未授权访问"""

    http_status: ClassVar[int] = 401
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="未授权访问",
        en_US="Unauthorized access",
    )


class TokenExpiredError(AppError):
    """Token 已过期"""

    http_status: ClassVar[int] = 401
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="登录已过期，请重新登录",
        en_US="Login expired, please login again",
    )


class PermissionDeniedError(AppError):
    """权限不足"""

    http_status: ClassVar[int] = 403
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="无权限执行此操作",
        en_US="Permission denied",
    )


class InvalidCredentialsError(AppError):
    """凭证无效"""

    http_status: ClassVar[int] = 401
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="用户名或密码错误",
        en_US="Invalid username or password",
    )


class TooManyAttemptsError(AppError):
    """尝试次数过多"""

    http_status: ClassVar[int] = 429
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="尝试次数过多，账户已被临时锁定",
        en_US="Too many attempts, account is temporarily locked",
    )


# ============================================================
# 配置相关错误
# ============================================================


class ConfigNotFoundError(AppError):
    """配置不存在"""

    http_status: ClassVar[int] = 404
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="配置项 '{key}' 不存在",
        en_US="Configuration '{key}' not found",
    )

    def __init__(self, key: str, **kwargs: Any):
        super().__init__(key=key, **kwargs)


class ConfigInvalidError(AppError):
    """配置值无效"""

    http_status: ClassVar[int] = 400
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="配置项 '{key}' 的值无效: {reason}",
        en_US="Invalid value for configuration '{key}': {reason}",
    )

    def __init__(self, key: str, reason: str, **kwargs: Any):
        super().__init__(key=key, reason=reason, **kwargs)


class ConfigStaleWriteError(AppError):
    """保存的配置项在读取之后被别处改过：整批没有写入（见 `services/config_write_guard.py`）

    `data["keys"]` 列出是哪几项，前端据此刷新这几项、保留其余改动。
    """

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="这些配置项在你打开页面之后被别处改过，这次保存没有生效：{keys}。请刷新后在最新值上重新修改",
        en_US="These settings were changed elsewhere after you opened the page, so nothing was saved: {keys}. Reload and make your change on the current values",
    )

    def __init__(self, keys: List[str], **kwargs: Any):
        super().__init__(data={"keys": list(keys)}, keys=", ".join(keys), **kwargs)


class ModelGroupNotFoundError(AppError):
    """模型组不存在"""

    http_status: ClassVar[int] = 404
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="模型组 '{name}' 不存在，请确认配置正确",
        en_US="Model group '{name}' not found, please check configuration",
    )

    def __init__(self, name: str, **kwargs: Any):
        super().__init__(name=name, **kwargs)


class DefaultModelGroupDeleteError(AppError):
    """默认模型组不能删除"""

    http_status: ClassVar[int] = 400
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="默认模型组不能删除",
        en_US="Default model group cannot be deleted",
    )


# ============================================================
# 插件相关错误
# ============================================================


class PluginNotFoundError(AppError):
    """插件不存在"""

    http_status: ClassVar[int] = 404
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="插件 '{plugin_id}' 不存在",
        en_US="Plugin '{plugin_id}' not found",
    )

    def __init__(self, plugin_id: str, **kwargs: Any):
        super().__init__(plugin_id=plugin_id, **kwargs)


class PluginLoadError(AppError):
    """插件加载失败"""

    http_status: ClassVar[int] = 500
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="插件 '{plugin_id}' 加载失败",
        en_US="Failed to load plugin '{plugin_id}'",
    )

    def __init__(self, plugin_id: str, **kwargs: Any):
        super().__init__(plugin_id=plugin_id, **kwargs)


class PluginConfigError(AppError):
    """插件配置错误"""

    http_status: ClassVar[int] = 400
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="插件 '{plugin_id}' 配置错误: {reason}",
        en_US="Plugin '{plugin_id}' configuration error: {reason}",
    )

    def __init__(self, plugin_id: str, reason: str, **kwargs: Any):
        super().__init__(plugin_id=plugin_id, reason=reason, **kwargs)


# ============================================================
# 空间清理相关错误
# ============================================================


class ScanNotStartedError(AppError):
    """扫描未启动"""

    http_status: ClassVar[int] = 400
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="暂无扫描结果，请先启动扫描",
        en_US="No scan result available, please start a scan first",
    )


class ScanInProgressError(AppError):
    """扫描进行中"""

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="扫描任务已在运行中",
        en_US="Scan task is already running",
    )


class ScanFailedError(AppError):
    """扫描失败"""

    http_status: ClassVar[int] = 500
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="扫描失败",
        en_US="Scan failed",
    )


class CleanupTaskNotFoundError(AppError):
    """清理任务不存在"""

    http_status: ClassVar[int] = 404
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="清理任务不存在或未完成",
        en_US="Cleanup task not found or not completed",
    )


class CleanupFailedError(AppError):
    """清理失败"""

    http_status: ClassVar[int] = 500
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="清理失败",
        en_US="Cleanup failed",
    )


# ============================================================
# 聊天频道相关错误
# ============================================================


class ChannelNotFoundError(AppError):
    """聊天频道不存在"""

    http_status: ClassVar[int] = 404
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="聊天频道 '{chat_key}' 不存在",
        en_US="Chat channel '{chat_key}' not found",
    )

    def __init__(self, chat_key: str, **kwargs: Any):
        super().__init__(chat_key=chat_key, **kwargs)


# ============================================================
# 文件操作相关错误
# ============================================================


class AppFileNotFoundError(AppError):
    """文件不存在（避免与内置 FileNotFoundError 冲突）"""

    http_status: ClassVar[int] = 404
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="文件 '{filename}' 不存在",
        en_US="File '{filename}' not found",
    )

    def __init__(self, filename: str, **kwargs: Any):
        super().__init__(filename=filename, **kwargs)


class FileTooLargeError(AppError):
    """文件过大"""

    http_status: ClassVar[int] = 413
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="文件大小超过限制 ({limit}MB)",
        en_US="File size exceeds limit ({limit}MB)",
    )

    def __init__(self, limit: int, **kwargs: Any):
        super().__init__(limit=limit, **kwargs)


class InvalidFileTypeError(AppError):
    """文件类型无效"""

    http_status: ClassVar[int] = 400
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="不支持的文件类型: {file_type}",
        en_US="Unsupported file type: {file_type}",
    )

    def __init__(self, file_type: str, **kwargs: Any):
        super().__init__(file_type=file_type, **kwargs)


# ============================================================
# 人设相关错误
# ============================================================


class PresetNotFoundError(AppError):
    """人设不存在"""

    http_status: ClassVar[int] = 404
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="人设 '{preset_id}' 不存在",
        en_US="Preset '{preset_id}' not found",
    )

    def __init__(self, preset_id: str, **kwargs: Any):
        super().__init__(preset_id=preset_id, **kwargs)


class PresetInUseError(AppError):
    """人设正在使用中"""

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="人设 '{preset_id}' 正在被使用，无法删除",
        en_US="Preset '{preset_id}' is in use and cannot be deleted",
    )

    def __init__(self, preset_id: str, **kwargs: Any):
        super().__init__(preset_id=preset_id, **kwargs)


# ============================================================
# 用户相关错误
# ============================================================


class UserNotFoundError(AppError):
    """用户不存在"""

    http_status: ClassVar[int] = 404
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="用户 '{user_id}' 不存在",
        en_US="User '{user_id}' not found",
    )

    def __init__(self, user_id: str, **kwargs: Any):
        super().__init__(user_id=user_id, **kwargs)


class UserExistsError(AppError):
    """用户已存在"""

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="用户名 '{username}' 已存在",
        en_US="Username '{username}' already exists",
    )

    def __init__(self, username: str, **kwargs: Any):
        super().__init__(username=username, **kwargs)


# ============================================================
# 云端服务相关错误
# ============================================================


class CloudServiceError(AppError):
    """云端服务错误"""

    http_status: ClassVar[int] = 502
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="云端服务请求失败: {reason}",
        en_US="Cloud service request failed: {reason}",
    )

    def __init__(self, reason: str, **kwargs: Any):
        super().__init__(reason=reason, **kwargs)


class CloudAuthError(AppError):
    """云端认证失败"""

    http_status: ClassVar[int] = 401
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="云端认证失败，请重新登录",
        en_US="Cloud authentication failed, please login again",
    )


# ============================================================
# 高级功能错误
# ============================================================


class AdvancedCommandDisabledError(AppError):
    """高级命令未启用"""

    http_status: ClassVar[int] = 403
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="高级管理命令未启用，请在配置文件中启用",
        en_US="Advanced commands are disabled, please enable in configuration",
    )


# ============================================================
# 记忆维护错误
# ============================================================


class VectorStoreUnavailableError(AppError):
    """向量库暂时不可用

    「这次查不了」与「没有重复」必须分开：近重复扫描如果把它吞成空结果，预览少几条
    看不出来，管理员点了清理就真的漏了；反过来报成 200 也会让人以为已经扫完。
    对外只给一句可重试的提示，异常原文只记日志——里面常带内部地址与集合名。
    """

    http_status: ClassVar[int] = 409
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="向量库暂时不可用，稍后再试",
        en_US="The vector store is temporarily unavailable, please try again later",
    )


class DedupWorkspaceScopeForbiddenError(AppError):
    """按工作区授权的范围里不能清理近重复

    这种范围是「整个工作区归当前身份」，行上的实例可能不属于它；隔离一条段落要删它的
    向量点、改它的敏感标记，都是按实例才有权做的写操作。只读地看一眼可以，动手不行。
    """

    http_status: ClassVar[int] = 403
    i18n_message: ClassVar[I18nDict] = i18n_text(
        zh_CN="按工作区查看时不能清理近重复",
        en_US="Near-duplicate cleanup is unavailable when viewing by workspace",
    )
