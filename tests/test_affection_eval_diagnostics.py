"""好感评估失败时的定位信息、JSON 模式被拒的记忆、模型组归属兜底与编辑印象清称呼

- 评估失败告警要写明组名、模型、接口格式、是否租户出站、状态码与底层原因；openai 层那条 ERROR
  首行要写明场景、频道、模型组。不然多个频道、多个后台场景同时失败时只能靠时间戳对号。
- 上游不收 `response_format`：摘掉重试成功后记住这个组，之后的评估直接不带，不再每轮先吃一个 400。
- 客串退场那次评估自己重新取生效配置，同样要过模型组归属的运行时兜底（放在 `evaluate_channel` 里）。
- 后台「编辑印象」把称呼清空时，流水里的旧称呼与「只清印象 / 重置」一样一起清。

网络一律换成 `httpx.MockTransport`，真的走 `gen_openai_chat_response`，不出网。
"""

import json
import time
from typing import Any, Dict, List, Tuple

import httpx
import pytest

from nekro_agent.core.config import ModelConfigGroup
from nekro_agent.models.db_adapter_instance import DBAdapterInstance
from nekro_agent.models.db_model_group import DBModelGroup
from nekro_agent.models.db_preset import DBPreset
from nekro_agent.services.affection import evaluator as evaluator_module
from nekro_agent.services.affection.evaluator import _run_evaluation, evaluate_channel, reset_evaluation_throttle
from nekro_agent.services.affection.stage import AffectionEventSource
from nekro_agent.services.affection.store import (
    apply_delta,
    edit_narrative,
    list_events,
    load_snapshot,
    set_call_name,
)
from nekro_agent.services.agent import openai as openai_module
from tests.test_affection_system import (
    ADAPTER_KEY,
    CHAT_KEY_A,
    INSTANCE_A,
    KEY_A,
    USER_ID,
    _StubChannel,
    add_message,
    affection_db,  # noqa: F401  # pytest 固件靠导入生效
    make_config,
)

GROUP = "relay-eval"
MODEL = "eval-flash"
# 上游报错里回显的 Key：只用来断言日志里遮掉了它
SENTINEL_KEY = "kq-not-a-real-key-7f3e9a51"


class _Rec:
    """日志替身：按级别记下每一行"""

    def __init__(self) -> None:
        self.lines: List[Tuple[str, str]] = []

    def __getattr__(self, level: str) -> Any:
        def _log(message: Any, *args: Any, **kwargs: Any) -> None:
            self.lines.append((level, str(message)))

        return _log

    def at(self, level: str) -> List[str]:
        return [text for lv, text in self.lines if lv == level]


def _group(**overrides: Any) -> ModelConfigGroup:
    fields: Dict[str, Any] = {
        "GROUP_NAME": GROUP,
        "CHAT_MODEL": MODEL,
        "BASE_URL": "http://relay.example.invalid/v1",
        "API_KEY": SENTINEL_KEY,
        "API_FORMAT": "openai",
    }
    fields.update(overrides)
    return ModelConfigGroup(**fields)


def _cfg(**group_overrides: Any) -> Any:
    return make_config(MODEL_GROUPS={GROUP: _group(**group_overrides)}, USE_MODEL_GROUP=GROUP, AFFECTION_MODEL_GROUP="")


def _completion(content: str) -> Dict[str, Any]:
    return {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": MODEL,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


def _verdict_response() -> httpx.Response:
    verdict = {"users": [{"user_id": USER_ID, "delta": 1, "reason": "打了招呼", "feeling": "挺有礼貌"}]}
    return httpx.Response(200, json=_completion(json.dumps(verdict, ensure_ascii=False)))


def _install(monkeypatch: pytest.MonkeyPatch, handler: Any) -> Tuple[List[Dict[str, Any]], _Rec, _Rec]:
    """真的走 `gen_openai_chat_response`，只把网络层换成本地 MockTransport（不出网）"""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(openai_module, "_get_http_client", lambda **_kwargs: client)
    usage: List[Dict[str, Any]] = []
    monkeypatch.setattr(openai_module, "record_llm_usage", lambda **kwargs: usage.append(kwargs))
    llm_log = _Rec()
    monkeypatch.setattr(openai_module, "logger", llm_log)
    eval_log = _Rec()
    monkeypatch.setattr(evaluator_module, "logger", eval_log)
    return usage, llm_log, eval_log


async def _evaluate_rounds(rounds: int, cfg_factory: Any = _cfg) -> None:
    """连跑几轮评估；每轮只清本频道的节流（相当于过了评估间隔），日志抑制表与 JSON 模式记忆保留"""
    for _ in range(rounds):
        reset_evaluation_throttle(CHAT_KEY_A)
        await _run_evaluation(_StubChannel(CHAT_KEY_A, INSTANCE_A), cfg_factory())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 一、失败日志的定位信息
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("affection_db")
class TestEvaluationFailureIsLocatable:
    async def test_connection_failure_names_group_model_and_root_cause(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """连不上上游：SDK 文案固定是 'Connection error.'，真实原因要从异常链带进告警"""
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("[Errno 111] Connection refused", request=request)

        usage, llm_log, eval_log = _install(monkeypatch, handler)
        reset_evaluation_throttle()
        await _run_evaluation(_StubChannel(CHAT_KEY_A, INSTANCE_A), _cfg())  # type: ignore[arg-type]

        assert len(usage) == 1 and usage[0]["error_type"] == "APIConnectionError"
        (warning,) = eval_log.at("warning")
        assert CHAT_KEY_A in warning
        assert f"模型组={GROUP}" in warning and f"模型={MODEL}" in warning
        assert "接口格式=openai" in warning and "租户出站=" in warning
        assert "APIConnectionError" in warning
        assert "Connection refused" in warning

        (error,) = llm_log.at("error")
        first_line = error.splitlines()[0]
        assert "OpenAI请求失败[APIConnectionError]" in first_line
        assert "场景=affection_eval" in first_line
        assert f"频道={CHAT_KEY_A}" in first_line
        assert f"模型组={GROUP}" in first_line and f"模型={MODEL}" in first_line

    async def test_status_error_carries_status_code_and_is_redacted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """401 一类：告警带状态码；上游回显的 Key 在告警与 ERROR 里都被遮掉"""
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"message": f"Incorrect API key provided: {SENTINEL_KEY}"}})

        _usage, llm_log, eval_log = _install(monkeypatch, handler)
        reset_evaluation_throttle()
        await _run_evaluation(_StubChannel(CHAT_KEY_A, INSTANCE_A), _cfg())  # type: ignore[arg-type]

        (warning,) = eval_log.at("warning")
        assert "状态码=401" in warning and f"模型组={GROUP}" in warning
        assert SENTINEL_KEY not in warning
        assert all(SENTINEL_KEY not in text for _level, text in llm_log.lines)

    @pytest.mark.parametrize(
        ("base_url", "api_key"),
        [
            # 两个 Key 换行粘进一格：请求头放不下，原生分支在发请求之前就抛 ValueError
            ("https://gemini.example.invalid/v1beta", "key-one\nkey-two"),
            # 接口地址带查询串：原生分支拒绝拼端点
            ("https://gemini.example.invalid/v1beta?key=x", "test-key-not-real"),
        ],
    )
    async def test_config_error_without_request_still_names_the_group(
        self, monkeypatch: pytest.MonkeyPatch, base_url: str, api_key: str
    ) -> None:
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)
        sent: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(500)

        _usage, _llm_log, eval_log = _install(monkeypatch, handler)
        reset_evaluation_throttle()
        await _run_evaluation(
            _StubChannel(CHAT_KEY_A, INSTANCE_A),  # type: ignore[arg-type]
            _cfg(BASE_URL=base_url, API_KEY=api_key, API_FORMAT="gemini"),
        )

        assert sent == []
        (warning,) = eval_log.at("warning")
        assert f"模型组={GROUP}" in warning and "接口格式=gemini" in warning
        assert "ValueError" in warning

    async def test_missing_group_is_named_as_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """组名在配置里根本不存在：告警直说「不存在」，不在整理详情时再抛一次"""
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)
        _usage, _llm_log, eval_log = _install(monkeypatch, lambda request: httpx.Response(500))
        reset_evaluation_throttle()
        cfg = make_config(MODEL_GROUPS={GROUP: _group()}, USE_MODEL_GROUP=GROUP, AFFECTION_MODEL_GROUP="gone-group")
        await _run_evaluation(_StubChannel(CHAT_KEY_A, INSTANCE_A), cfg)  # type: ignore[arg-type]

        (warning,) = eval_log.at("warning")
        assert "模型组=gone-group（不存在）" in warning and "KeyError" in warning


# ---------------------------------------------------------------------------
# 二、上游不收 response_format
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("affection_db")
class TestJsonModeRejectionIsRemembered:
    async def test_rejected_once_then_sent_without_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """第一次带着被拒、摘掉成功后记住；之后几轮直接不带，账本只有一行失败、日志只有一条 ERROR"""
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)
        bodies: List[Dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            bodies.append(body)
            if "response_format" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Invalid parameter: response_format is not supported"}},
                )
            return _verdict_response()

        usage, llm_log, eval_log = _install(monkeypatch, handler)
        reset_evaluation_throttle()
        await _evaluate_rounds(3)

        assert ["response_format" in body for body in bodies] == [True, False, False, False]
        assert [row["status"].value for row in usage] == ["failed", "success", "success", "success"]
        assert len([line for line in llm_log.at("error") if "OpenAI请求失败[BadRequestError]" in line]) == 1
        notices = [line for line in eval_log.at("warning") if "response_format" in line]
        assert len(notices) == 1
        assert GROUP in notices[0] and MODEL in notices[0]
        assert (await load_snapshot(KEY_A, ttl_seconds=0)).score > 0

    async def test_generic_400_without_the_parameter_name_also_falls_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """中转站只回一句笼统的 400（不点名 response_format）：同样摘掉重试，评估照常落库"""
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)
        bodies: List[Dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            bodies.append(body)
            if "response_format" in body:
                return httpx.Response(400, json={"error": {"message": "Invalid JSON payload received."}})
            return _verdict_response()

        _install(monkeypatch, handler)
        reset_evaluation_throttle()
        await _evaluate_rounds(2)

        assert ["response_format" in body for body in bodies] == [True, False, False]
        assert (await load_snapshot(KEY_A, ttl_seconds=0)).score > 0

    async def test_400_for_another_reason_is_not_remembered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """摘掉之后照样 400：不是 JSON 模式的问题，只重试一次就放弃，也不把这个组记成不支持"""
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)
        bodies: List[Dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(400, json={"error": {"message": "context length exceeded"}})

        _usage, _llm_log, eval_log = _install(monkeypatch, handler)
        reset_evaluation_throttle()
        await _evaluate_rounds(2)

        assert ["response_format" in body for body in bodies] == [True, False, True, False]
        assert not [line for line in eval_log.at("warning") if "不支持 response_format" in line]

    async def test_memory_expires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """记忆有时限：过期后重新试一次 JSON 模式（中转站可能已经换了上游）"""
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)
        bodies: List[Dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            bodies.append(body)
            if "response_format" in body:
                return httpx.Response(400, json={"error": {"message": "response_format is not supported"}})
            return _verdict_response()

        _install(monkeypatch, handler)
        reset_evaluation_throttle()
        await _evaluate_rounds(1)
        for key in list(evaluator_module._json_mode_unsupported):  # noqa: SLF001
            evaluator_module._json_mode_unsupported[key] = time.time() - 1  # noqa: SLF001
        await _evaluate_rounds(1)

        assert ["response_format" in body for body in bodies] == [True, False, True, False]

    async def test_content_block_is_not_treated_as_a_parameter_problem(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """被内容审核拦下不走「摘掉 response_format」那一支，交给 `evaluate_channel` 自己的重试"""
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)
        seen: List[Dict[str, Any]] = []

        async def blocked(**kwargs: Any) -> Any:
            seen.append(dict(kwargs.get("extra_body") or {}))
            raise openai_module.LLMContentBlockedError("content_filter", stream_mode=False)

        monkeypatch.setattr(openai_module, "gen_openai_chat_response", blocked)
        reset_evaluation_throttle()
        applied = await evaluate_channel(_StubChannel(CHAT_KEY_A, INSTANCE_A), _cfg())  # type: ignore[arg-type]

        assert applied == 0
        assert ["response_format" in body for body in seen] == [True]
        assert evaluator_module._json_mode_unsupported == {}  # noqa: SLF001


# ---------------------------------------------------------------------------
# 三、模型组归属的运行时兜底
# ---------------------------------------------------------------------------

TENANT_ID = 7
PRIVATE_GROUP = "platform-private-group"
TENANT_GROUP = "tenant-own-group"


async def _tenant_world() -> Any:
    """实例归租户；平台方私有组对它不可见，租户自己的组可见。返回一份引用了越权组的生效配置"""
    await DBAdapterInstance.create(
        adapter_key=ADAPTER_KEY,
        instance_key=INSTANCE_A,
        display_name=INSTANCE_A,
        status="online",
        provider="remote_onebot",
        tenant_id=TENANT_ID,
        metadata_json="",
    )
    for name, ownership, owner, visibility in (
        (PRIVATE_GROUP, "platform", None, "private"),
        (TENANT_GROUP, "tenant", TENANT_ID, "private"),
    ):
        await DBModelGroup.create(
            name=name,
            ownership=ownership,
            owner_tenant_id=owner,
            visibility=visibility,
            group_name=name,
            chat_model=f"model-of-{name}",
            base_url="https://api.example.invalid/v1",
            api_key=f"key-of-{name}",
            model_type="chat",
        )
    groups = {
        name: ModelConfigGroup(
            GROUP_NAME=name,
            CHAT_MODEL=f"model-of-{name}",
            BASE_URL="https://api.example.invalid/v1",
            API_KEY=f"key-of-{name}",
        )
        for name in (PRIVATE_GROUP, TENANT_GROUP)
    }
    return make_config(MODEL_GROUPS=groups, USE_MODEL_GROUP=TENANT_GROUP, AFFECTION_MODEL_GROUP=PRIVATE_GROUP)


def _capture_models(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    models: List[str] = []

    class _Response:
        response_content = json.dumps(
            {"users": [{"user_id": USER_ID, "delta": 1, "reason": "聊过", "feeling": "还行"}]}
        )

    async def fake_gen(**kwargs: Any) -> Any:
        models.append(str(kwargs.get("model")))
        return _Response()

    monkeypatch.setattr(openai_module, "gen_openai_chat_response", fake_gen)
    return models


@pytest.mark.usefixtures("affection_db")
class TestEvaluationEnforcesModelGroupScope:
    async def test_evaluate_channel_falls_back_from_an_invisible_group(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cfg = await _tenant_world()
        await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)
        models = _capture_models(monkeypatch)

        await evaluate_channel(_StubChannel(CHAT_KEY_A, INSTANCE_A), cfg)  # type: ignore[arg-type]

        assert models == [f"model-of-{TENANT_GROUP}"]
        assert cfg.AFFECTION_MODEL_GROUP == ""

    async def test_cameo_exit_evaluation_is_guarded_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """客串退场那次评估从库里重新取生效配置：越权的组名同样被回落，不用平台方私有组的 Key 跑"""
        cfg = await _tenant_world()
        cameo = await DBPreset.create(
            name="客串",
            title="客串",
            avatar="",
            content="你是客串。",
            description="",
            tags="",
            author="测试",
            owner_instance_key="",
        )
        first = await add_message(CHAT_KEY_A, INSTANCE_A, USER_ID, "在吗", timestamp=int(time.time()) - 30)
        models = _capture_models(monkeypatch)

        class _Channel(_StubChannel):
            async def get_effective_config(self) -> Any:
                return cfg

        class _Query:
            def order_by(self, *_args: Any) -> "_Query":
                return self

            async def first(self) -> Any:
                return _Channel(CHAT_KEY_A, INSTANCE_A)

        class _ChannelModel:
            @staticmethod
            def filter(**_kwargs: Any) -> _Query:
                return _Query()

        async def not_paused(_chat_key: str) -> bool:
            return False

        monkeypatch.setattr(evaluator_module, "DBChatChannel", _ChannelModel)
        monkeypatch.setattr(evaluator_module, "background_paused", not_paused)
        eval_log = _Rec()
        monkeypatch.setattr(evaluator_module, "logger", eval_log)

        await evaluator_module._run_cameo_evaluation(CHAT_KEY_A, cameo.id, first.id)  # noqa: SLF001

        assert eval_log.at("warning") == []
        assert models == [f"model-of-{TENANT_GROUP}"]


# ---------------------------------------------------------------------------
# 四、编辑印象里清空称呼
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("affection_db")
class TestEditDialogClearingCallName:
    async def _seed(self) -> None:
        await apply_delta(KEY_A, delta=3, reason="聊过", source=AffectionEventSource.LLM)
        await set_call_name(KEY_A, call_name="小笨蛋")
        await set_call_name(KEY_A, call_name="臭笨蛋")

    @pytest.mark.parametrize("cleared", ["", "   "])
    async def test_clearing_redacts_old_names_in_history(self, cleared: str) -> None:
        await self._seed()

        await edit_narrative(KEY_A, state_text="", last_event_text="", operator="admin", call_name=cleared)

        assert (await load_snapshot(KEY_A, ttl_seconds=0)).call_name == ""
        reasons = [event.reason for event in await list_events(KEY_A)]
        assert not any("笨蛋" in reason for reason in reasons)
        assert "聊过" in reasons

    async def test_renaming_keeps_the_rename_history(self) -> None:
        """改成另一个称呼是正常的改名，旧流水保留"""
        await self._seed()

        await edit_narrative(KEY_A, state_text="", last_event_text="", operator="admin", call_name="小明")

        assert (await load_snapshot(KEY_A, ttl_seconds=0)).call_name == "小明"
        reasons = [event.reason for event in await list_events(KEY_A)]
        assert any("臭笨蛋" in reason for reason in reasons)

    async def test_not_touching_the_call_name_keeps_history(self) -> None:
        """前端没改称呼一栏时不传（None）：称呼与流水都不动"""
        await self._seed()

        await edit_narrative(KEY_A, state_text="新印象", last_event_text="", operator="admin")

        assert (await load_snapshot(KEY_A, ttl_seconds=0)).call_name == "臭笨蛋"
        reasons = [event.reason for event in await list_events(KEY_A)]
        assert any("小笨蛋" in reason for reason in reasons)
