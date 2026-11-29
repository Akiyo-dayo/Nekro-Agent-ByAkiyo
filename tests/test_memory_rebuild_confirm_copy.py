"""记忆页文案与实际行为一致

- 工作区「清空并重新沉淀」的说明与确认框：记忆域分区的代码默认值是关，文案不能把「开着」写成默认；
  开着域分区时，开启之前沉淀进工作区的旧聊天记忆照样会被清掉、这次不重新沉淀，文案要如实写出。
- 提示词明细里筛选熔断停用（`paused`）有自己的文案，与调用失败分开，两种语言都要有。
- 按频道 / 按实例重建的确认框按人设删除的真实语义写；跳过、试调失败等警告两种语言都要有。
"""

import json
from pathlib import Path
from typing import Any

from nekro_agent.core.config import CoreConfig

ROOT = Path(__file__).resolve().parent.parent


def _locale(name: str) -> dict[str, Any]:
    return json.loads((ROOT / "frontend" / "src" / "locales" / name / "memory.json").read_text(encoding="utf-8"))


ZH = _locale("zh-CN")
EN = _locale("en-US")


def _rebuild_texts(locale: dict[str, Any]) -> list[str]:
    panel = locale["workspacePanel"]
    return [panel["menu"]["rebuild"]["desc"], panel["confirm"]["rebuild"]["body"]]


def test_domain_scope_is_off_by_default() -> None:
    assert CoreConfig.model_fields["MEMORY_DOMAIN_SCOPE_ENABLED"].default is False


def test_rebuild_copy_does_not_call_domains_on_the_default() -> None:
    for text in _rebuild_texts(ZH):
        assert "（默认）" not in text
        assert "默认关闭" in text
    for text in _rebuild_texts(EN):
        assert "(the default)" not in text
        assert "off by default" in text


def test_rebuild_copy_says_legacy_chat_memory_is_cleared_with_domains_on() -> None:
    """开着域分区时，开启之前沉淀进工作区的旧聊天记忆也会清掉、不重新沉淀"""
    for text in _rebuild_texts(ZH):
        assert "开启之前" in text or "开启域分区之前" in text
        assert "不会重新沉淀" in text
    for text in _rebuild_texts(EN):
        assert "before domains were turned on" in text
        assert "not reconsolidate" in text or "not reconsolidated" in text
    # 没开域分区时绑定频道的聊天记忆会一起清掉，这一点仍要写明
    assert "会一起清掉" in ZH["workspacePanel"]["confirm"]["rebuild"]["body"]
    assert "cleared and reconsolidated" in EN["workspacePanel"]["confirm"]["rebuild"]["body"]


def test_channel_and_instance_rebuild_copy_says_only_the_current_preset_is_cleared() -> None:
    """按频道 / 按实例重建只删当前人设与「默认人设」名下的记忆，别的人设那份保留；
    换过人设的频道，旧人设时期的对话会按当前人设再沉淀一份。确认框要如实写出"""
    zh_texts = [ZH["channelRebuild"]["description"], ZH["instanceRebuild"]["description"]]
    en_texts = [EN["channelRebuild"]["description"], EN["instanceRebuild"]["description"]]
    for text in zh_texts:
        assert "当前人设" in text
        assert "「默认人设」" in text
        assert "别的人设名下的记忆保留" in text
        assert "再沉淀一份" in text
        # 不能再写成「清掉这个频道沉淀的记忆」这种全删的说法
        assert "清掉这个频道在聊天里沉淀的记忆" not in text
    for text in en_texts:
        assert "current preset" in text
        assert '"Default preset"' in text
        assert "other presets are kept" in text
        assert "consolidated once more" in text
    # 「默认人设」是界面上无人设档的叫法，两边要对得上
    assert ZH["preset"]["none"] == "默认人设"
    assert EN["preset"]["none"] == "Default preset"
    # 估算里的调用次数含删旧记忆之前那一次试调，确认框要说
    assert "试调" in ZH["channelRebuild"]["risk"]
    assert "trial call" in EN["channelRebuild"]["risk"]
    # 按实例重建的估算是各频道估算之和，同样含每个频道的那一次试调
    assert "试调" in ZH["instanceRebuild"]["risk"]
    assert "trial call" in EN["instanceRebuild"]["risk"]


def test_rebuild_warnings_have_copy_in_both_locales() -> None:
    """聊天记忆关着、部分批次被跳过、试调失败、模型不可用停下、进度取不到：两种语言都要有文案"""
    for locale in (ZH, EN):
        channel = locale["channelRebuild"]
        instance = locale["instanceRebuild"]
        for key in ("chatMemoryDisabled", "skippedWarning", "probeFailedKept", "statusUnavailableHint"):
            assert channel[key], key
        assert "{{count}}" in channel["skippedWarning"]
        assert "{{reason}}" in channel["skippedWarning"]
        assert "{{value}}" in channel["progress"]["skippedBatchesValue"]
        # 没开始的频道数放在进度表里一行（notStarted），提示句只说下一步，不和后端的
        # last_error 重复报数
        assert instance["modelUnavailable"]
        assert "{{count}}" not in instance["modelUnavailable"]
        assert instance["progress"]["notStarted"]
        assert instance["statusUnavailableHint"]


def test_rebuild_skip_reasons_cover_every_backend_code() -> None:
    """跳过原因代码由后端给，界面要认得全部（认不出的才原样显示）"""
    from nekro_agent.services.memory import rebuild

    codes = set(rebuild._SKIP_REASON_TEXT)  # noqa: SLF001 - 对照后端的代码表
    assert set(ZH["channelRebuild"]["skipReasons"]) == codes
    assert set(EN["channelRebuild"]["skipReasons"]) == codes


def test_paused_judge_has_its_own_copy_in_both_locales() -> None:
    zh_detail = ZH["promptRounds"]["detail"]
    en_detail = EN["promptRounds"]["detail"]
    assert "熔断" in zh_detail["memoryJudgePaused"]
    assert "circuit breaker" in en_detail["memoryJudgePaused"]
    assert zh_detail["memoryJudgePaused"] != zh_detail["memoryJudgeFallback"]
    assert en_detail["memoryJudgePaused"] != en_detail["memoryJudgeFallback"]
