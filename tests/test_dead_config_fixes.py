"""几个界面上有、代码里却不生效的配置项

- 「全局命令开关」`COMMAND_ENABLED`：之前没有任何地方读，关了照样处理命令；
- 「AI 响应预处理丢弃正则」`AI_RESPONSE_PRE_DROP_REGEX`：上游重构时实现丢了，填了不生效；
- 「命令输出前缀」`AI_COMMAND_OUTPUT_PREFIX` 可以按频道覆盖，但 OneBot 收消息时判忽略前缀读的是全局值。
"""

from types import SimpleNamespace
from typing import Any, List

import pytest

from nekro_agent.core.config import config
from nekro_agent.services.agent import resolver


class _Finished(Exception):
    pass


class TestGlobalCommandSwitch:
    @pytest.fixture
    def adapter(self) -> Any:
        from nekro_agent.adapters.web.adapter import WebAdapter

        return WebAdapter()

    async def _run(self, adapter: Any) -> Any:
        from nekro_agent.adapters.interface.base import BaseAdapter

        return await BaseAdapter.execute_command(
            adapter,
            chat_key="web-session_x",
            user_id="u1",
            username="u1",
            command_name="help",
            raw_args="",
        )

    async def test_global_switch_off_stops_commands(self, adapter: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config, "COMMAND_ENABLED", False)
        assert await self._run(adapter) is None

    async def test_adapter_switch_off_still_stops_commands(self, adapter: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config, "COMMAND_ENABLED", True)
        monkeypatch.setattr(adapter.config, "COMMAND_ENABLED", False)
        assert await self._run(adapter) is None

    async def test_both_on_goes_past_the_gate(self, adapter: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.services.command import wait_manager as wait_module

        monkeypatch.setattr(config, "COMMAND_ENABLED", True)
        monkeypatch.setattr(adapter.config, "COMMAND_ENABLED", True)

        def reached(*_args: Any, **_kwargs: Any) -> None:
            raise _Finished

        monkeypatch.setattr(wait_module.wait_manager, "cancel", reached)
        with pytest.raises(_Finished):
            await self._run(adapter)

    @pytest.mark.parametrize("guard", ["command_guard", "reset_command_guard"])
    async def test_legacy_plugin_commands_stop_too(self, guard: str, monkeypatch: pytest.MonkeyPatch) -> None:
        from nekro_agent.adapters.onebot_v11.matchers import command as command_module

        monkeypatch.setattr(config, "COMMAND_ENABLED", False)

        class Matcher:
            async def finish(self, *_args: Any, **_kwargs: Any) -> None:
                raise _Finished

        with pytest.raises(_Finished):
            await getattr(command_module, guard)(SimpleNamespace(), None, SimpleNamespace(), Matcher())


class TestPreDropRegex:
    def test_matches_are_dropped_before_parsing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config, "AI_RESPONSE_PRE_DROP_REGEX", [r"<noise>[\s\S]*?</noise>"])
        raw = "<noise>print('不该执行')</noise>\n```python\nsend_msg_text(_ck, '你好')\n```"
        parsed = resolver.parse_chat_response(raw)
        assert "不该执行" not in parsed.code_content
        assert "send_msg_text" in parsed.code_content

    def test_empty_setting_leaves_text_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config, "AI_RESPONSE_PRE_DROP_REGEX", [])
        assert resolver.apply_pre_drop("原样<noise>x</noise>") == "原样<noise>x</noise>"

    def test_a_broken_pattern_is_skipped_and_the_rest_still_apply(self) -> None:
        resolver._compile_pre_drop.cache_clear()  # noqa: SLF001
        assert resolver.apply_pre_drop("a[b]c", ["(", r"\[b\]"]) == "ac"

    def test_a_timed_out_pattern_is_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Slow:
            pattern = "slow"

            def sub(self, *_args: Any, **_kwargs: Any) -> str:
                raise TimeoutError

        class Fast:
            pattern = "x"

            def sub(self, _repl: str, text: str, **_kwargs: Any) -> str:
                return text.replace("x", "")

        monkeypatch.setattr(resolver, "_compile_pre_drop", lambda _patterns: (Slow(), Fast()))
        assert resolver.apply_pre_drop("axb", ["slow", "x"]) == "ab"


class TestIgnoredPrefixUsesTheChannelValue:
    async def test_overridden_output_prefix_is_recognised(self) -> None:
        from nekro_agent.adapters.onebot_v11.matchers import message as matcher_module

        calls: List[str] = []

        class Channel:
            async def get_effective_config(self) -> Any:
                calls.append("effective")
                return SimpleNamespace(AI_COMMAND_OUTPUT_PREFIX="【回执】", AI_IGNORED_PREFIXES=["#"])

        channel = Channel()
        assert await matcher_module._is_ignored_text("【回执】已开启", channel)  # type: ignore[arg-type]  # noqa: SLF001
        assert await matcher_module._is_ignored_text("#不理我", channel)  # type: ignore[arg-type]  # noqa: SLF001
        assert not await matcher_module._is_ignored_text("正常说话", channel)  # type: ignore[arg-type]  # noqa: SLF001
        assert calls, "按频道生效值取，不读全局"
