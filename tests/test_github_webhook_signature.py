"""github 插件按 GitHub 规范校验 X-Hub-Signature-256

改前有两处让验签永远过不了：
1. 核心 webhook 路由交给插件的头名全是小写，插件却按 `"X-Hub-Signature-256"` 取，恒为 None；
2. HMAC 对 `json.dumps(body)` 重新序列化的字节算，和 GitHub 签名时的原始字节对不上。
结果是配了 WEBHOOK_SECRET 后真实投递全部被拒，能用的配置只剩不设 Secret。

这里走真实的 `/api/webhook/github` 路由（含全局异常处理器），只把插件收集器
换成直接返回 github 插件的处理函数，再把事件分发函数换成记录器。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Dict, Iterator, List, Optional

import pytest

from nekro_agent.schemas.agent_ctx import WebhookRequest
from plugins.builtin.github import handlers as gh

SECRET = "unit-test-webhook-secret"

# 紧凑分隔符 + 非 ASCII 字符：`json.dumps(json.loads(raw))` 得到的字节与之不同，
# 只有对原始字节算 HMAC 才对得上
RAW_PAYLOAD = json.dumps(
    {"action": "opened", "repository": {"full_name": "octo/repo"}, "issue": {"title": "标题"}},
    separators=(",", ":"),
    ensure_ascii=False,
).encode("utf-8")


def _sign(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


@pytest.fixture()
def dispatched(monkeypatch: pytest.MonkeyPatch) -> Iterator[List[str]]:
    seen: List[str] = []

    async def _record(repo_full_name: str, body: Dict[str, Any]) -> None:
        seen.append(repo_full_name)

    monkeypatch.setattr(gh, "_handle_issues_event", _record)

    from nekro_agent.routers import webhook as webhook_router_mod

    monkeypatch.setattr(
        webhook_router_mod.plugin_collector,
        "get_webhook_methods_by_endpoint",
        lambda endpoint: [("KroMiose.github", gh.handle_github_webhook)] if endpoint == "github" else [],
    )
    yield seen


@pytest.fixture()
def client() -> Any:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from nekro_agent.core.exception_handlers import register_exception_handlers
    from nekro_agent.routers.webhook import router as webhook_router

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(webhook_router, prefix="/api")
    return TestClient(app, raise_server_exceptions=False)


def _post(client: Any, raw: bytes, signature: Optional[str]) -> Any:
    # 刻意用 GitHub 实际发送的大小写写头名：ASGI 会把它们转成小写再交给插件
    headers = {"Content-Type": "application/json", "X-GitHub-Event": "issues"}
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return client.post("/api/webhook/github", content=raw, headers=headers)


def _set_secret(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    monkeypatch.setattr(gh.config, "WEBHOOK_SECRET", secret)


class TestWithSecretConfigured:
    def test_valid_signature_over_raw_bytes_is_accepted(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, dispatched: List[str]
    ) -> None:
        _set_secret(monkeypatch, SECRET)
        # 前提：重新序列化的字节确实与原始字节不同，否则这条用例证明不了什么
        assert json.dumps(json.loads(RAW_PAYLOAD)).encode("utf-8") != RAW_PAYLOAD

        resp = _post(client, RAW_PAYLOAD, _sign(RAW_PAYLOAD))
        assert resp.status_code == 200
        assert dispatched == ["octo/repo"]

    def test_missing_signature_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, dispatched: List[str]
    ) -> None:
        _set_secret(monkeypatch, SECRET)
        resp = _post(client, RAW_PAYLOAD, None)
        assert resp.status_code == 401
        assert dispatched == []

    def test_wrong_secret_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, dispatched: List[str]
    ) -> None:
        _set_secret(monkeypatch, SECRET)
        resp = _post(client, RAW_PAYLOAD, _sign(RAW_PAYLOAD, secret="another-secret"))
        assert resp.status_code == 401
        assert dispatched == []

    def test_tampered_body_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, dispatched: List[str]
    ) -> None:
        _set_secret(monkeypatch, SECRET)
        tampered = RAW_PAYLOAD.replace(b"octo/repo", b"octo/repx")
        assert len(tampered) == len(RAW_PAYLOAD)
        resp = _post(client, tampered, _sign(RAW_PAYLOAD))
        assert resp.status_code == 401
        assert dispatched == []

    def test_signature_of_reserialized_body_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, dispatched: List[str]
    ) -> None:
        """改前插件对 json.dumps(body) 算签名；按那个口径签的请求现在不能再通过"""
        _set_secret(monkeypatch, SECRET)
        reserialized = json.dumps(json.loads(RAW_PAYLOAD)).encode("utf-8")
        resp = _post(client, RAW_PAYLOAD, _sign(reserialized))
        assert resp.status_code == 401
        assert dispatched == []

    def test_garbage_signature_header_is_rejected_not_500(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, dispatched: List[str]
    ) -> None:
        _set_secret(monkeypatch, SECRET)
        for bad in ("sha256=", "sha1=" + "0" * 40, "not-a-signature"):
            resp = _post(client, RAW_PAYLOAD, bad)
            assert resp.status_code == 401, bad
        assert dispatched == []


class TestWithoutSecret:
    """没配 WEBHOOK_SECRET 时一律拒收：分不清推送是不是 GitHub 发的，知道地址的人就能伪造事件"""

    def test_unsigned_request_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, dispatched: List[str]
    ) -> None:
        _set_secret(monkeypatch, "")
        resp = _post(client, RAW_PAYLOAD, None)
        assert resp.status_code == 403
        assert dispatched == []

    def test_a_signed_request_is_rejected_too(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, dispatched: List[str]
    ) -> None:
        """带了签名也没用：没有密钥就没法验"""
        _set_secret(monkeypatch, "")
        resp = _post(client, RAW_PAYLOAD, _sign(RAW_PAYLOAD))
        assert resp.status_code == 403
        assert dispatched == []

    def test_repeated_rejections_log_one_warning(
        self, monkeypatch: pytest.MonkeyPatch, client: Any, dispatched: List[str]
    ) -> None:
        _set_secret(monkeypatch, "")
        warnings: List[str] = []
        monkeypatch.setattr(gh.core.logger, "warning", lambda msg, *a, **k: warnings.append(str(msg)))
        monkeypatch.setattr(gh, "_missing_secret_logged_at", None)
        for _ in range(3):
            assert _post(client, RAW_PAYLOAD, None).status_code == 403
        assert sum("WEBHOOK_SECRET" in w for w in warnings) == 1
        assert dispatched == []


class TestVerifyGithubSignature:
    def test_github_documentation_example(self) -> None:
        """GitHub 文档「Validating webhook deliveries」里的示例 secret / payload / 签名"""
        assert gh.verify_github_signature(
            "It's a Secret to Everybody",
            b"Hello, World!",
            "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
        )

    def test_one_byte_change_fails(self) -> None:
        assert not gh.verify_github_signature(
            "It's a Secret to Everybody",
            b"Hello, World?",
            "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
        )

    def test_empty_secret_or_header_never_verifies(self) -> None:
        assert not gh.verify_github_signature("", RAW_PAYLOAD, _sign(RAW_PAYLOAD, secret=""))
        assert not gh.verify_github_signature(SECRET, RAW_PAYLOAD, None)
        assert not gh.verify_github_signature(SECRET, RAW_PAYLOAD, "")

    def test_non_ascii_header_returns_false_instead_of_raising(self) -> None:
        assert not gh.verify_github_signature(SECRET, RAW_PAYLOAD, "sha256=签名")


def test_route_hands_raw_body_and_lowercase_headers(monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
    """路由交给插件的 WebhookRequest 带原始字节，头名为小写"""
    captured: List[WebhookRequest] = []

    async def _capture(ctx: Any) -> None:
        captured.append(ctx.webhook_request)

    from nekro_agent.routers import webhook as webhook_router_mod

    monkeypatch.setattr(
        webhook_router_mod.plugin_collector,
        "get_webhook_methods_by_endpoint",
        lambda endpoint: [("test.capture", _capture)],
    )
    resp = _post(client, RAW_PAYLOAD, "sha256=abc")
    assert resp.status_code == 200
    req = captured[0]
    assert req.raw_body == RAW_PAYLOAD
    assert req.body == json.loads(RAW_PAYLOAD)
    assert req.headers["x-hub-signature-256"] == "sha256=abc"


def test_raw_body_is_optional_and_not_serialized() -> None:
    """新字段只加不改：旧调用方不传也能构造，序列化结果与改前一致"""
    req = WebhookRequest(headers={"a": "b"}, body={"k": "v"})
    assert req.raw_body == b""
    with_raw = WebhookRequest(headers={"a": "b"}, body={"k": "v"}, raw_body=b"{}")
    assert with_raw.model_dump() == {"headers": {"a": "b"}, "body": {"k": "v"}}
