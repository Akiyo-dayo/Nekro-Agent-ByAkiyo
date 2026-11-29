"""用口令换令牌的两个入口共用同一套失败计数与限速

两层限制（规则与取值理由见 `routers.user` 模块顶部）：

- (来源 IP, 用户名) 连续失败 `MAX_LOGIN_ATTEMPTS` 次锁 `LOCKOUT_DURATION`。以前只按用户名
  计数，任何人故意输错 5 次就能把 admin 锁在门外；现在攻击者只锁得住自己 IP 上的这个用户名。
- 来源 IP 在 `IP_FAILURE_WINDOW` 内累计失败 `IP_MAX_FAILURES` 次（不分用户名），暂停这个 IP 的所有登录。

`/api/token`（OpenAPI OAuth2 表单登录）曾经直接调 `services.user.util.user_login()`，
既不检查锁定也不记失败。现在两个入口都走 `routers.user.guarded_login`。

这里用 `mount_api_routes` 挂出的真实路由走 HTTP，证明的是接线，而不只是函数本身；
来源 IP 用 TestClient 的 `client=` 指定（就是 ASGI scope 里的 `client`）。
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
from typing import Any, Callable, Iterator, List

import pytest

from nekro_agent.routers import user as user_router_mod
from nekro_agent.schemas.errors import InvalidCredentialsError, TooManyAttemptsError
from nekro_agent.schemas.user import UserLogin, UserToken

RIGHT_PASSWORD = "right-password"
WRONG_PASSWORD = "wrong-password"

ATTACKER_IP = "8.8.8.8"
OWNER_IP = "1.1.1.1"
THIRD_IP = "93.184.216.34"


def _reset_tables() -> None:
    user_router_mod.login_attempts.clear()
    user_router_mod.ip_login_failures.clear()
    user_router_mod._last_attempt_sweep = datetime.min


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[List[str]]:
    """把底层 `user_login` 换成只认 RIGHT_PASSWORD 的假实现，并清空计数"""
    seen: List[str] = []

    async def _fake_user_login(data: UserLogin) -> UserToken:
        seen.append(data.username)
        await asyncio.sleep(0)  # 真实现要查库，这里也让出一次事件循环
        if data.password != RIGHT_PASSWORD:
            raise InvalidCredentialsError
        return UserToken(access_token="a", refresh_token="r", token_type="bearer")

    monkeypatch.setattr(user_router_mod, "user_login", _fake_user_login)
    _reset_tables()
    yield seen
    _reset_tables()


def _make_app() -> Any:
    from fastapi import FastAPI

    from nekro_agent.core.exception_handlers import register_exception_handlers
    from nekro_agent.routers import mount_api_routes

    app = FastAPI()
    register_exception_handlers(app)
    mount_api_routes(app)
    return app


@pytest.fixture()
def client_from() -> Callable[[str], Any]:
    """`client_from(ip)` 给出一个以 `ip` 为来源地址发请求的客户端"""
    from fastapi.testclient import TestClient

    app = _make_app()
    return lambda ip: TestClient(app, raise_server_exceptions=False, client=(ip, 50000))


def _token(client: Any, username: str, password: str) -> Any:
    return client.post("/api/token", data={"username": username, "password": password})


def _login(client: Any, username: str, password: str) -> Any:
    return client.post("/api/user/login", json={"username": username, "password": password})


# ---------------------------------------------------------------------------
# 第一层：(来源 IP, 用户名)
# ---------------------------------------------------------------------------


def test_same_ip_same_username_locks_after_max_failures(client_from: Any, calls: List[str]) -> None:
    attacker = client_from(ATTACKER_IP)
    for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS):
        assert _token(attacker, "admin", WRONG_PASSWORD).status_code == 401
    record = user_router_mod.login_attempts[(ATTACKER_IP, "admin")]
    assert record["attempts"] == user_router_mod.MAX_LOGIN_ATTEMPTS

    # 锁定后连正确口令也不放行，且根本不再去比对口令
    before = len(calls)
    assert _token(attacker, "admin", WRONG_PASSWORD).status_code == 429
    resp = _token(attacker, "admin", RIGHT_PASSWORD)
    assert resp.status_code == 429
    assert len(calls) == before

    body = resp.json()
    assert body["error"] == "LoginLockedError"
    assert "30 分钟后再试" in body["message"]


def test_other_ip_is_not_affected_by_a_lock(client_from: Any, calls: List[str]) -> None:
    """攻击者把 admin 锁在自己 IP 上，所有者从别的 IP 照常登录"""
    attacker = client_from(ATTACKER_IP)
    for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS):
        _login(attacker, "admin", WRONG_PASSWORD)
    assert _login(attacker, "admin", RIGHT_PASSWORD).status_code == 429

    owner = client_from(OWNER_IP)
    assert _login(owner, "admin", RIGHT_PASSWORD).status_code == 200
    assert _token(owner, "admin", RIGHT_PASSWORD).status_code == 200
    # 所有者登录成功不会顺手解开攻击者那一对
    assert _login(attacker, "admin", RIGHT_PASSWORD).status_code == 429


def test_lock_is_per_username_on_the_same_ip(client_from: Any, calls: List[str]) -> None:
    attacker = client_from(ATTACKER_IP)
    for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS):
        _token(attacker, "admin", WRONG_PASSWORD)
    assert _token(attacker, "someone-else", RIGHT_PASSWORD).status_code == 200


def test_lock_message_does_not_reveal_whether_username_exists(client_from: Any, calls: List[str]) -> None:
    """不存在的用户名同样计数、同样锁、同样的提示"""
    attacker = client_from(ATTACKER_IP)
    for name in ("admin", "no-such-user"):
        for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS):
            assert _login(attacker, name, WRONG_PASSWORD).status_code == 401
    a = _login(attacker, "admin", WRONG_PASSWORD)
    b = _login(attacker, "no-such-user", WRONG_PASSWORD)
    assert a.status_code == b.status_code == 429
    assert a.json() == b.json()


def test_expired_lock_is_released(client_from: Any, calls: List[str]) -> None:
    attacker = client_from(ATTACKER_IP)
    for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS):
        _token(attacker, "admin", WRONG_PASSWORD)
    record = user_router_mod.login_attempts[(ATTACKER_IP, "admin")]
    record["last_attempt"] = record["last_attempt"] - user_router_mod.LOCKOUT_DURATION
    assert _token(attacker, "admin", RIGHT_PASSWORD).status_code == 200


# ---------------------------------------------------------------------------
# 两个入口共用
# ---------------------------------------------------------------------------


def test_both_entrypoints_share_one_counter(client_from: Any, calls: List[str]) -> None:
    """失败次数跨入口累加：两边轮流试也逃不出锁定"""
    attacker = client_from(ATTACKER_IP)
    for i in range(user_router_mod.MAX_LOGIN_ATTEMPTS):
        resp = _token(attacker, "admin", WRONG_PASSWORD) if i % 2 == 0 else _login(attacker, "admin", WRONG_PASSWORD)
        assert resp.status_code == 401

    assert _login(attacker, "admin", RIGHT_PASSWORD).status_code == 429
    assert _token(attacker, "admin", RIGHT_PASSWORD).status_code == 429


def test_lock_set_by_user_login_applies_to_token(client_from: Any, calls: List[str]) -> None:
    attacker = client_from(ATTACKER_IP)
    for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS):
        assert _login(attacker, "admin", WRONG_PASSWORD).status_code == 401
    assert _token(attacker, "admin", RIGHT_PASSWORD).status_code == 429


def test_ip_limit_is_shared_by_both_entrypoints(client_from: Any, calls: List[str]) -> None:
    attacker = client_from(ATTACKER_IP)
    for i in range(user_router_mod.IP_MAX_FAILURES):
        send = _token if i % 2 == 0 else _login
        assert send(attacker, f"user-{i}", WRONG_PASSWORD).status_code == 401
    assert _token(attacker, "fresh-a", RIGHT_PASSWORD).status_code == 429
    assert _login(attacker, "fresh-b", RIGHT_PASSWORD).status_code == 429


# ---------------------------------------------------------------------------
# 成功清零
# ---------------------------------------------------------------------------


def test_success_clears_only_this_ip_and_username(client_from: Any, calls: List[str]) -> None:
    attacker, owner = client_from(ATTACKER_IP), client_from(OWNER_IP)
    for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS - 1):
        assert _token(owner, "admin", WRONG_PASSWORD).status_code == 401
        assert _token(attacker, "admin", WRONG_PASSWORD).status_code == 401
        assert _token(owner, "other", WRONG_PASSWORD).status_code == 401

    resp = _token(owner, "admin", RIGHT_PASSWORD)
    assert resp.status_code == 200
    assert resp.json()["access_token"] == "a"

    assert (OWNER_IP, "admin") not in user_router_mod.login_attempts
    # 别的 IP 上的同一用户名、同一 IP 上的别的用户名都不动
    assert user_router_mod.login_attempts[(ATTACKER_IP, "admin")]["attempts"] == user_router_mod.MAX_LOGIN_ATTEMPTS - 1
    assert user_router_mod.login_attempts[(OWNER_IP, "other")]["attempts"] == user_router_mod.MAX_LOGIN_ATTEMPTS - 1
    # 成功的那一次不算进 IP 总数，之前的失败照算
    assert len(user_router_mod.ip_login_failures[OWNER_IP]) == 2 * (user_router_mod.MAX_LOGIN_ATTEMPTS - 1)


def test_success_after_failures_starts_a_fresh_count(client_from: Any, calls: List[str]) -> None:
    owner = client_from(OWNER_IP)
    for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS - 1):
        _login(owner, "admin", WRONG_PASSWORD)
    assert _login(owner, "admin", RIGHT_PASSWORD).status_code == 200
    # 清零后又能完整地错 MAX-1 次而不被锁
    for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS - 1):
        assert _login(owner, "admin", WRONG_PASSWORD).status_code == 401
    assert _login(owner, "admin", RIGHT_PASSWORD).status_code == 200


# ---------------------------------------------------------------------------
# 第二层：按来源 IP 的总限速
# ---------------------------------------------------------------------------


def test_ip_total_limit_blocks_spraying_across_usernames(client_from: Any, calls: List[str]) -> None:
    """一个 IP 换着用户名猜，每个用户名都碰不到单对上限，也会被总限速拦下"""
    attacker = client_from(ATTACKER_IP)
    per_user = user_router_mod.MAX_LOGIN_ATTEMPTS - 1
    sent = 0
    n = 0
    while sent < user_router_mod.IP_MAX_FAILURES:
        for _ in range(min(per_user, user_router_mod.IP_MAX_FAILURES - sent)):
            assert _login(attacker, f"guess-{n}", WRONG_PASSWORD).status_code == 401
            sent += 1
        n += 1

    before = len(calls)
    resp = _login(attacker, "never-tried", RIGHT_PASSWORD)
    assert resp.status_code == 429
    assert resp.json()["error"] == "LoginIpThrottledError"
    assert "10 分钟后再试" in resp.json()["message"]
    assert _token(attacker, "admin", RIGHT_PASSWORD).status_code == 429
    assert len(calls) == before  # 被拦时不去比对口令

    # 别的 IP 不受影响
    assert _login(client_from(OWNER_IP), "admin", RIGHT_PASSWORD).status_code == 200


def test_ip_limit_lifts_when_failures_leave_the_window(client_from: Any, calls: List[str]) -> None:
    attacker = client_from(ATTACKER_IP)
    for i in range(user_router_mod.IP_MAX_FAILURES):
        _login(attacker, f"guess-{i}", WRONG_PASSWORD)
    assert _login(attacker, "admin", RIGHT_PASSWORD).status_code == 429

    window = user_router_mod.IP_FAILURE_WINDOW
    old = user_router_mod.ip_login_failures[ATTACKER_IP]
    user_router_mod.ip_login_failures[ATTACKER_IP] = deque(t - window for t in old)
    assert _login(attacker, "admin", RIGHT_PASSWORD).status_code == 200


def test_ip_limit_counts_failures_not_successes(client_from: Any, calls: List[str]) -> None:
    """同一出口很多人正常登录，不会凑出限速"""
    shared_exit = client_from(THIRD_IP)
    for i in range(user_router_mod.IP_MAX_FAILURES * 2):
        assert _login(shared_exit, f"member-{i}", RIGHT_PASSWORD).status_code == 200
    assert THIRD_IP not in user_router_mod.ip_login_failures


# ---------------------------------------------------------------------------
# 并发与异常
# ---------------------------------------------------------------------------


async def test_concurrent_attempts_cannot_overshoot_the_limit(calls: List[str]) -> None:
    """同时发出的一批请求不能都在计数增加前通过检查"""
    data = UserLogin(username="admin", password=WRONG_PASSWORD)
    results = await asyncio.gather(
        *(user_router_mod.guarded_login(data, ATTACKER_IP) for _ in range(30)),
        return_exceptions=True,
    )
    assert len(calls) == user_router_mod.MAX_LOGIN_ATTEMPTS
    assert sum(isinstance(r, InvalidCredentialsError) for r in results) == user_router_mod.MAX_LOGIN_ATTEMPTS
    assert all(isinstance(r, (InvalidCredentialsError, TooManyAttemptsError)) for r in results)


async def test_non_credential_errors_are_not_counted(monkeypatch: pytest.MonkeyPatch, calls: List[str]) -> None:
    async def _db_down(data: UserLogin) -> UserToken:
        raise ConnectionError("db down")

    monkeypatch.setattr(user_router_mod, "user_login", _db_down)
    data = UserLogin(username="admin", password=RIGHT_PASSWORD)
    for _ in range(user_router_mod.MAX_LOGIN_ATTEMPTS + 1):
        with pytest.raises(ConnectionError):
            await user_router_mod.guarded_login(data, OWNER_IP)
    assert (OWNER_IP, "admin") not in user_router_mod.login_attempts
    assert OWNER_IP not in user_router_mod.ip_login_failures


# ---------------------------------------------------------------------------
# 计数表不会无限增长
# ---------------------------------------------------------------------------


async def test_tables_are_capped_under_random_ips_and_usernames(
    monkeypatch: pytest.MonkeyPatch, calls: List[str]
) -> None:
    monkeypatch.setattr(user_router_mod, "MAX_TRACKED_LOGIN_PAIRS", 50)
    monkeypatch.setattr(user_router_mod, "MAX_TRACKED_LOGIN_IPS", 30)
    for i in range(500):
        with pytest.raises(InvalidCredentialsError):
            await user_router_mod.guarded_login(UserLogin(username=f"u{i}", password=WRONG_PASSWORD), f"ip-{i % 200}")
        assert len(user_router_mod.login_attempts) <= 50
        assert len(user_router_mod.ip_login_failures) <= 30
    # 淘汰的是最久没更新的，最新的还在
    assert ("ip-99", "u499") in user_router_mod.login_attempts
    assert "ip-99" in user_router_mod.ip_login_failures


async def test_periodic_sweep_drops_expired_records(calls: List[str]) -> None:
    for i in range(20):
        with pytest.raises(InvalidCredentialsError):
            await user_router_mod.guarded_login(UserLogin(username=f"u{i}", password=WRONG_PASSWORD), f"ip-{i}")
    assert len(user_router_mod.login_attempts) == 20

    # 全部挪到过期，再让清理周期到点
    long_ago = user_router_mod.LOCKOUT_DURATION + user_router_mod.IP_FAILURE_WINDOW
    for record in user_router_mod.login_attempts.values():
        record["last_attempt"] -= long_ago
    for ip, failures in list(user_router_mod.ip_login_failures.items()):
        user_router_mod.ip_login_failures[ip] = deque(t - long_ago for t in failures)
    user_router_mod._last_attempt_sweep -= user_router_mod.ATTEMPT_SWEEP_INTERVAL

    with pytest.raises(InvalidCredentialsError):
        await user_router_mod.guarded_login(UserLogin(username="late", password=WRONG_PASSWORD), "ip-late")
    assert list(user_router_mod.login_attempts) == [("ip-late", "late")]
    assert list(user_router_mod.ip_login_failures) == ["ip-late"]


# ---------------------------------------------------------------------------
# 来源 IP：只认可信代理改写过的 client，不认请求里随手写的 X-Forwarded-For
# ---------------------------------------------------------------------------


def test_forwarded_header_is_trusted_only_from_configured_proxy(calls: List[str]) -> None:
    """路由只读 `request.client`；X-Forwarded-For 由 ASGI 服务器的代理头中间件按白名单决定信不信

    这里按 uvicorn 默认配置（只信 127.0.0.1）包一层：外部客户端自己写的头不起作用，
    换着头猜也甩不掉锁定；同机反代转发过来的才按头里的真实 IP 计数。
    """
    from fastapi.testclient import TestClient
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    app = ProxyHeadersMiddleware(_make_app(), trusted_hosts="127.0.0.1")
    direct = TestClient(app, raise_server_exceptions=False, client=(ATTACKER_IP, 50000))
    for i in range(user_router_mod.MAX_LOGIN_ATTEMPTS):
        spoofed = {"X-Forwarded-For": OWNER_IP if i % 2 else THIRD_IP}
        resp = direct.post("/api/user/login", json={"username": "admin", "password": WRONG_PASSWORD}, headers=spoofed)
        assert resp.status_code == 401
    assert user_router_mod.login_attempts[(ATTACKER_IP, "admin")]["attempts"] == user_router_mod.MAX_LOGIN_ATTEMPTS
    assert (OWNER_IP, "admin") not in user_router_mod.login_attempts
    resp = direct.post(
        "/api/user/login",
        json={"username": "admin", "password": RIGHT_PASSWORD},
        headers={"X-Forwarded-For": OWNER_IP},
    )
    assert resp.status_code == 429

    via_proxy = TestClient(app, raise_server_exceptions=False, client=("127.0.0.1", 50000))
    resp = via_proxy.post(
        "/api/user/login",
        json={"username": "admin", "password": WRONG_PASSWORD},
        headers={"X-Forwarded-For": OWNER_IP},
    )
    assert resp.status_code == 401
    assert user_router_mod.login_attempts[(OWNER_IP, "admin")]["attempts"] == 1
