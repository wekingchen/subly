import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import config, main, models, security
from app.database import Base, get_db
from app.rate_limit import (
    SlidingWindowLimiter,
    login_limiter,
    register_limiter,
    verify_email_limiter,
)
from app.routers import auth
from app.seed import seed_all
from app.security import create_access_token, create_refresh_token, hash_password


@pytest.fixture
def auth_env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()

    main.app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setattr(auth.activity, "log", lambda *args, **kwargs: None)
    monkeypatch.setattr(security.settings, "jwt_secret", "test-secret-" * 4, raising=False)
    monkeypatch.setattr(auth.settings, "require_admin_approval", True, raising=False)
    monkeypatch.setattr(auth.settings, "auth_cookie_name", "subly_refresh", raising=False)
    monkeypatch.setattr(auth.settings, "auth_cookie_secure", False, raising=False)
    monkeypatch.setattr(auth.settings, "auth_cookie_samesite", "lax", raising=False)
    login_limiter.reset()
    register_limiter.reset()
    verify_email_limiter.reset()

    try:
        yield TestClient(main.app), db
    finally:
        main.app.dependency_overrides.pop(get_db, None)
        login_limiter.reset()
        register_limiter.reset()
        verify_email_limiter.reset()
        db.close()
        engine.dispose()


def add_user(db, username="alice", password="correct-password", **overrides):
    user = models.User(
        username=username,
        email=overrides.pop("email", f"{username}@example.com"),
        password_hash=hash_password(password),
        base_currency="CNY",
        is_active=overrides.pop("is_active", True),
        email_verified=overrides.pop("email_verified", True),
        is_approved=overrides.pop("is_approved", True),
        **overrides,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.mark.parametrize("field", ["email_verified", "is_approved", "is_active"])
def test_account_state_blocks_login_refresh_and_existing_access_token(auth_env, field):
    client, db = auth_env
    user = add_user(db)
    setattr(user, field, False)
    db.commit()

    login = client.post(
        "/api/auth/login",
        data={"username": user.username, "password": "correct-password"},
    )
    assert login.status_code == 403

    refresh = client.post(
        "/api/auth/refresh",
        json={"refresh_token": create_refresh_token(user.id)},
    )
    assert refresh.status_code == 403

    me = client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {create_access_token(user.id)}"},
    )
    assert me.status_code == 403


def test_refresh_rejects_missing_user_and_access_token(auth_env):
    client, _db = auth_env

    missing = client.post(
        "/api/auth/refresh",
        json={"refresh_token": create_refresh_token(99999)},
    )
    assert missing.status_code == 401

    wrong_type = client.post(
        "/api/auth/refresh",
        json={"refresh_token": create_access_token(99999)},
    )
    assert wrong_type.status_code == 401


def test_login_sets_http_only_cookie_and_cookie_refresh_rotates(auth_env):
    client, db = auth_env
    add_user(db)

    login = client.post(
        "/api/auth/login",
        data={"username": "alice", "password": "correct-password"},
    )
    assert login.status_code == 200
    set_cookie = login.headers["set-cookie"]
    assert "subly_refresh=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=lax" in set_cookie
    assert "Path=/api/auth" in set_cookie
    old_refresh_token = login.json()["refresh_token"]  # 兼容旧前端的一版迁移桥

    refreshed = client.post("/api/auth/refresh")
    assert refreshed.status_code == 200
    assert refreshed.json()["access_token"]
    assert refreshed.json()["refresh_token"] != old_refresh_token
    assert client.cookies.get("subly_refresh")
    assert "subly_refresh=" in refreshed.headers["set-cookie"]

    client.cookies.clear()
    replay = client.post("/api/auth/refresh", json={"refresh_token": old_refresh_token})
    assert replay.status_code == 401


def test_refresh_prefers_cookie_and_logout_clears_it(auth_env):
    client, db = auth_env
    add_user(db)
    login = client.post(
        "/api/auth/login",
        data={"username": "alice", "password": "correct-password"},
    )
    assert login.status_code == 200

    refreshed = client.post("/api/auth/refresh", json={"refresh_token": "invalid-body-token"})
    assert refreshed.status_code == 200
    current_refresh_token = refreshed.json()["refresh_token"]

    logged_out = client.post("/api/auth/logout")
    assert logged_out.status_code == 200
    assert client.cookies.get("subly_refresh") is None
    assert "Max-Age=0" in logged_out.headers["set-cookie"]

    replay = client.post("/api/auth/refresh", json={"refresh_token": current_refresh_token})
    assert replay.status_code == 401


def test_legacy_refresh_token_without_jti_can_migrate_only_once(auth_env):
    client, db = auth_env
    user = add_user(db)
    assert user.id == 1
    legacy_token = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxIiwiaWF0IjoxNzA0MDY3MjAwLCJleHAiOjQxMDI0NDQ4MDAsInR5cGUiOiJyZWZyZXNoIn0."
        "knRI8yySL6uM5-uSf51miBwbAV9uF-YmeDM3fKhqmN8"
    )

    migrated = client.post("/api/auth/refresh", json={"refresh_token": legacy_token})
    assert migrated.status_code == 200
    assert migrated.json()["refresh_token"] != legacy_token

    client.cookies.clear()
    replay = client.post("/api/auth/refresh", json={"refresh_token": legacy_token})
    assert replay.status_code == 401


def test_secure_cookie_flag_is_configurable(auth_env, monkeypatch):
    client, db = auth_env
    add_user(db)
    monkeypatch.setattr(auth.settings, "auth_cookie_secure", True, raising=False)

    login = client.post(
        "/api/auth/login",
        data={"username": "alice", "password": "correct-password"},
    )
    assert login.status_code == 200
    assert "Secure" in login.headers["set-cookie"]


def test_login_rate_limit_returns_retry_after_and_success_clears(auth_env, monkeypatch):
    client, db = auth_env
    add_user(db)
    limiter = SlidingWindowLimiter(limit=3, window_seconds=60)
    monkeypatch.setattr(auth, "login_limiter", limiter)

    for _ in range(2):
        resp = client.post(
            "/api/auth/login",
            data={"username": "alice", "password": "wrong"},
        )
        assert resp.status_code == 401

    success = client.post(
        "/api/auth/login",
        data={"username": "alice", "password": "correct-password"},
    )
    assert success.status_code == 200

    for _ in range(3):
        resp = client.post(
            "/api/auth/login",
            data={"username": "alice", "password": "wrong"},
        )
        assert resp.status_code == 401

    blocked = client.post(
        "/api/auth/login",
        data={"username": "alice", "password": "wrong"},
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_login_rate_limit_keys_are_isolated(auth_env, monkeypatch):
    client, _db = auth_env
    monkeypatch.setattr(auth, "login_limiter", SlidingWindowLimiter(limit=1, window_seconds=60))

    first = client.post("/api/auth/login", data={"username": "alice", "password": "wrong"})
    other = client.post("/api/auth/login", data={"username": "bob", "password": "wrong"})
    blocked = client.post("/api/auth/login", data={"username": "alice", "password": "wrong"})

    assert first.status_code == 401
    assert other.status_code == 401
    assert blocked.status_code == 429


def test_register_rate_limit_counts_successful_requests(auth_env, monkeypatch):
    client, _db = auth_env
    monkeypatch.setattr(auth, "register_limiter", SlidingWindowLimiter(limit=2, window_seconds=60))
    monkeypatch.setattr(auth.email_svc, "smtp_configured", lambda: False)

    for index in range(2):
        resp = client.post(
            "/api/auth/register",
            json={
                "username": f"user{index}",
                "email": f"user{index}@example.com",
                "password": "strong-password",
            },
        )
        assert resp.status_code == 200

    blocked = client.post(
        "/api/auth/register",
        json={"username": "user2", "email": "user2@example.com", "password": "strong-password"},
    )
    assert blocked.status_code == 429
    assert blocked.headers.get("Retry-After")


def test_verify_email_rate_limit_and_success_clear(auth_env, monkeypatch):
    client, db = auth_env
    user = add_user(db, email_verified=False, email_code="123456")
    limiter = SlidingWindowLimiter(limit=2, window_seconds=60)
    monkeypatch.setattr(auth, "verify_email_limiter", limiter)

    for _ in range(2):
        resp = client.post(
            "/api/auth/verify-email",
            json={"email": user.email, "code": "000000"},
        )
        assert resp.status_code == 400

    blocked = client.post(
        "/api/auth/verify-email",
        json={"email": user.email, "code": "123456"},
    )
    assert blocked.status_code == 429

    limiter.clear(f"testclient:{user.email.casefold()}")
    success = client.post(
        "/api/auth/verify-email",
        json={"email": user.email, "code": "123456"},
    )
    assert success.status_code == 200

    # 成功后窗口已清，后续无效请求不会立即被旧失败记录阻断。
    after = client.post(
        "/api/auth/verify-email",
        json={"email": user.email, "code": "000000"},
    )
    assert after.status_code == 400


def test_smtp_failure_does_not_create_or_reserve_user(auth_env, monkeypatch):
    client, db = auth_env
    add_user(db, username="admin", is_admin=True)
    monkeypatch.setattr(auth.email_svc, "smtp_configured", lambda: True)
    monkeypatch.setattr(auth.email_svc, "send_code", lambda *_args: (_ for _ in ()).throw(RuntimeError("smtp detail")))

    payload = {"username": "new-user", "email": "new@example.com", "password": "strong-password"}
    failed = client.post("/api/auth/register", json=payload)

    assert failed.status_code == 502
    assert failed.json()["detail"] == "验证码邮件发送失败，请稍后重试"
    assert "smtp detail" not in failed.text
    assert db.scalar(select(models.User).where(models.User.username == "new-user")) is None

    sent = {}
    monkeypatch.setattr(
        auth.email_svc,
        "send_code",
        lambda email, code: sent.update(email=email, code=code),
    )
    retried = client.post("/api/auth/register", json=payload)

    assert retried.status_code == 200
    assert retried.json()["status"] == "verify"
    created = db.scalar(select(models.User).where(models.User.username == "new-user"))
    assert created is not None
    assert sent == {"email": created.email, "code": created.email_code}


def test_expired_email_code_can_restart_registration_with_same_credentials(auth_env, monkeypatch):
    client, db = auth_env
    add_user(db, username="admin", is_admin=True)
    monkeypatch.setattr(auth.email_svc, "smtp_configured", lambda: True)
    monkeypatch.setattr(auth.email_svc, "send_code", lambda *_args: None)
    codes = iter(["111111", "222222"])
    monkeypatch.setattr(auth, "_gen_code", lambda: next(codes))
    payload = {"username": "pending", "email": "pending@example.com", "password": "same-password"}

    registered = client.post("/api/auth/register", json=payload)
    assert registered.status_code == 200
    pending = db.scalar(select(models.User).where(models.User.username == "pending"))
    original_id = pending.id
    pending.email_code_expires = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()

    expired = client.post(
        "/api/auth/verify-email",
        json={"email": pending.email, "code": "111111"},
    )
    assert expired.status_code == 400
    assert "重新注册" in expired.json()["detail"]

    wrong_password = client.post(
        "/api/auth/register",
        json={**payload, "password": "different-password"},
    )
    assert wrong_password.status_code == 400

    restarted = client.post("/api/auth/register", json=payload)
    assert restarted.status_code == 200
    assert restarted.json()["status"] == "verify"
    db.refresh(pending)
    assert pending.id == original_id
    assert pending.email_code == "222222"
    assert pending.email_code_expires > datetime.now(timezone.utc).replace(tzinfo=None)


def test_sliding_window_retry_after_uses_monotonic_clock():
    now = [100.0]
    limiter = SlidingWindowLimiter(limit=2, window_seconds=10, clock=lambda: now[0])

    assert limiter.consume("key") is None
    assert limiter.consume("key") is None
    assert limiter.consume("key") == 10
    now[0] = 105.2
    assert limiter.consume("key") == 5
    now[0] = 110.0
    assert limiter.consume("key") is None


def test_startup_rejects_unsafe_jwt_secret():
    unsafe = SimpleNamespace(jwt_secret="change-me", allow_insecure_defaults=False)
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        config.validate_startup_security(unsafe)

    short = SimpleNamespace(jwt_secret="too-short", allow_insecure_defaults=False)
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        config.validate_startup_security(short)

    safe = SimpleNamespace(jwt_secret="a" * 32, allow_insecure_defaults=False)
    config.validate_startup_security(safe)

    invalid_cookie = SimpleNamespace(
        jwt_secret="a" * 32,
        allow_insecure_defaults=False,
        auth_cookie_samesite="none",
        auth_cookie_secure=False,
    )
    with pytest.raises(RuntimeError, match="AUTH_COOKIE_SECURE"):
        config.validate_startup_security(invalid_cookie)

    bypass = SimpleNamespace(jwt_secret="change-me", allow_insecure_defaults=True)
    config.validate_startup_security(bypass)


def test_seed_rejects_weak_initial_admin_password(auth_env, monkeypatch):
    _client, db = auth_env
    monkeypatch.setattr(config.settings, "admin_username", "seed-admin", raising=False)
    monkeypatch.setattr(config.settings, "admin_email", "seed@example.com", raising=False)
    monkeypatch.setattr(config.settings, "admin_password", "admin123", raising=False)
    monkeypatch.setattr(config.settings, "allow_insecure_defaults", False, raising=False)

    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD"):
        seed_all(db)
    db.rollback()
    assert db.scalar(select(models.User).where(models.User.username == "seed-admin")) is None


def test_seed_existing_renamed_admin_ignores_old_environment_password(auth_env, monkeypatch):
    _client, db = auth_env
    existing = add_user(db, username="renamed-admin", password="already-changed", is_admin=True)
    original_hash = existing.password_hash
    monkeypatch.setattr(config.settings, "admin_username", "seed-admin", raising=False)
    monkeypatch.setattr(config.settings, "admin_email", "seed@example.com", raising=False)
    monkeypatch.setattr(config.settings, "admin_password", "admin123", raising=False)
    monkeypatch.setattr(config.settings, "allow_insecure_defaults", False, raising=False)

    seed_all(db)
    db.refresh(existing)

    assert existing.password_hash == original_hash


def _login_failed_records(caplog):
    """login_failed 的 LogRecord（不是消息字符串）——级别也是被验证的一部分。"""
    return [r for r in caplog.records if "event=login_failed" in r.getMessage()]


def test_login_failure_log_distinguishes_wrong_password_from_unknown_user(auth_env, caplog):
    """登录 401 时记一条 login_failed，区分「用户名存在但密码不匹配」与「当前库
    没有这个用户名」。

    排查宿主机重启后「密码明明没错却登录失败」时，这两种情况指向不同的原因：
    前者可能是读到了新建的空库（管理员密码被重置成环境变量里的值），后者是
    用户名确实不在当前库里。对使用者真正重要的是日志里凭据不能落盘。"""
    client, db = auth_env
    add_user(db, username="alice", password="correct-password")

    # 捕获级别压到 DEBUG：凭据泄露不只可能出现在 WARNING 日志里
    with caplog.at_level(logging.DEBUG, logger="app.routers.auth"):
        wrong_password = client.post(
            "/api/auth/login",
            data={"username": "alice", "password": "wrong-password-xyz"},
        )
        unknown_user = client.post(
            "/api/auth/login",
            data={"username": "nobody-here", "password": "wrong-password-xyz"},
        )

    assert wrong_password.status_code == 401
    assert unknown_user.status_code == 401
    records = _login_failed_records(caplog)
    assert len(records) == 2, f"每次 401 恰好一条 login_failed；实际：{[r.getMessage() for r in records]}"

    wrong_record, unknown_record = (r.getMessage() for r in records)
    assert "user_found=True" in wrong_record and "phase=bcrypt_ran" in wrong_record, wrong_record
    assert "user_found=False" in unknown_record and "phase=no_user_lookup_only" in unknown_record, unknown_record

    # 级别也是约定的一部分（文档写的是 WARNING）：降到 INFO 后，这条诊断会混进
    # 每个请求的访问日志里不再显眼，把 LOG_LEVEL 调到 WARNING 的部署则彻底看不到它。
    assert [r.levelno for r in records] == [logging.WARNING, logging.WARNING], [r.levelname for r in records]

    # request_id 与响应头一致，才能和同一请求的 request_done 日志配对
    assert f"request_id={wrong_password.headers['X-Request-ID']}" in wrong_record
    assert f"request_id={unknown_user.headers['X-Request-ID']}" in unknown_record

    # 凭据与用户名都不能出现在日志里。检查范围是登录失败期间这个 logger 的
    # 全部日志而不只是 login_failed 那几条——否则在失败分支里另起一条带凭据
    # 的日志不会被发现。
    secrets = ("alice", "nobody-here", "wrong-password-xyz", "correct-password")
    leaked = [r.getMessage() for r in caplog.records if any(s in r.getMessage() for s in secrets)]
    assert leaked == [], f"登录失败路径的日志泄露了用户名或密码：{leaked}"


@pytest.mark.parametrize("field", ["email_verified", "is_approved", "is_active"])
def test_login_blocked_by_account_state_is_not_logged_as_login_failed(auth_env, caplog, field):
    """账号未验证 / 未审核 / 已禁用时，正确密码得到的是 403，不属于
    「用户名或密码错误」——不能记 login_failed，否则会把账号状态问题误导成
    密码或数据目录问题。"""
    client, db = auth_env
    user = add_user(db)
    setattr(user, field, False)
    db.commit()

    # DEBUG 捕获：万一这些分支被加上 INFO 级别的 login_failed，也要能发现
    with caplog.at_level(logging.DEBUG, logger="app.routers.auth"):
        resp = client.post(
            "/api/auth/login",
            data={"username": "alice", "password": "correct-password"},
        )

    assert resp.status_code == 403
    assert _login_failed_records(caplog) == []


def test_login_rate_limited_is_not_logged_as_login_failed(auth_env, caplog, monkeypatch):
    """限流 429 在查用户之前就返回，同样不记 login_failed。"""
    client, db = auth_env
    add_user(db)
    monkeypatch.setattr(auth, "login_limiter", SlidingWindowLimiter(limit=2, window_seconds=60))

    with caplog.at_level(logging.DEBUG, logger="app.routers.auth"):
        for _ in range(2):
            client.post("/api/auth/login", data={"username": "alice", "password": "wrong"})
        blocked = client.post("/api/auth/login", data={"username": "alice", "password": "wrong"})

    assert blocked.status_code == 429
    # 两次真实的 401 各一条；被限流的那次没有查库，不应多出一条
    assert len(_login_failed_records(caplog)) == 2
