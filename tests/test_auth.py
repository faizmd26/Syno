import base64
import hashlib
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy

import bcrypt
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth import hash_password, verify_password
from app.db import SessionLocal
from app.main import create_app
from app.models import User
from app.security import Window, secret_key, throttle_login

from .helpers import PASSWORD, count, post, promote, register, token


@pytest.mark.parametrize(
    "secret", ["", "dev-secret-change-me", "x" * 40, "replace-me-" + secrets.token_hex(24)]
)
def test_production(monkeypatch, secret):
    monkeypatch.delenv("SYNO_DEV_MODE")
    monkeypatch.setenv("SYNO_SECRET_KEY", secret)
    with pytest.raises(RuntimeError, match="SYNO_SECRET_KEY"):
        create_app()
    monkeypatch.setenv("SYNO_SECRET_KEY", secrets.token_urlsafe(40))
    assert create_app().user_middleware[0].kwargs["secure"]


def test_random_and_hash():
    assert secret_key() != secret_key()
    digest = hash_password(PASSWORD)
    assert verify_password(PASSWORD, digest)
    assert not verify_password("wrong", digest)
    for malformed in ("bad", "$2b$broken", "x$1$2$3", "pbkdf2_sha256$-1$aa$bb"):
        assert not verify_password(PASSWORD, malformed)


def test_session_rotation(client):
    first = token(client)
    sid = client.cookies["syno_session"]
    register(client, "alice")
    second = token(client)
    assert first != second
    assert client.cookies["syno_session"] != sid
    assert client.app.state.sessions.open(sid) is None
    data = dict(provider="openai", api_key="private-user-key")
    assert post(client, "/ai", **data).status_code == 200
    assert "private-user-key" not in str(client.cookies)
    assert "private-user-key" not in client.get("/ai").text
    old = client.cookies["syno_session"]
    register(client, "bob")
    assert "已设置密钥" not in client.get("/ai").text
    assert client.app.state.sessions.open(old) is None
    old = client.cookies["syno_session"]
    assert post(client, "/login", username="Alice", password=PASSWORD).status_code == 303
    assert client.app.state.sessions.open(old) is None
    logged = client.cookies["syno_session"]
    assert post(client, "/logout").status_code == 303
    assert client.app.state.sessions.open(logged) is None
    assert client.get("/ai").status_code == 401


def test_anonymous_capacity_isolated_from_members(client, monkeypatch):
    sessions = client.app.state.sessions
    saved = {}
    for name in ("alice", "bob"):
        client.cookies.clear()
        register(client, name)
        if name == "bob":
            promote(name)
        assert post(client, "/ai", provider="openai", api_key=f"test-{name}").status_code == 200
        sid = client.cookies["syno_session"]
        saved[name] = sid, deepcopy(sessions.open(sid))
    assert not sessions.anon_data
    monkeypatch.setattr("app.security.CAPACITY", 3)
    for _ in range(5):
        client.cookies.clear()
        token(client)
    assert len(sessions.anon_data) == 3
    assert len(sessions.auth_data) == 2
    for name, (sid, state) in saved.items():
        assert sessions.open(sid) == state
        assert state["llm_cfg"]["api_key"] == f"test-{name}"
        client.cookies.clear()
        client.cookies.set("syno_session", sid)
        assert "已设置密钥" in client.get("/ai").text
        assert client.get("/admin").status_code == (200 if name == "bob" else 403)


def test_session_prune_before_lru(client, monkeypatch):
    sessions = client.app.state.sessions
    monkeypatch.setattr("app.security.CAPACITY", 2)
    now = 0
    monkeypatch.setattr("app.security.monotonic", lambda: now)

    def create():
        client.cookies.clear()
        token(client)
        return client.cookies["syno_session"]

    first = create()
    now = 10
    second = create()
    assert sessions.open(first)
    now = 1800
    third = create()
    assert sessions.open(first) is None
    assert sessions.open(second)
    fourth = create()
    assert sessions.open(third) is None
    assert sessions.open(second) and sessions.open(fourth)


@pytest.mark.parametrize(
    ("name", "password"),
    [
        (" bad! ", PASSWORD),
        (" y ", PASSWORD),
        ("root", PASSWORD),
        (" ADMIN ", PASSWORD),
        ("ops", PASSWORD),
        ("alice", "short"),
        ("alice", "123456789"),
        ("alice", "allletters"),
    ],
)
def test_signup_validation(client, monkeypatch, name, password):
    monkeypatch.setenv("SYNO_ADMIN_USERS", "Ops")
    assert post(client, "/signup", username=name, password=password).status_code == 400
    assert count(User) == 0


def test_concurrent_signup(client):
    sessions = {}
    for name in ("Alice", "alice"):
        client.cookies.clear()
        csrf = token(client)
        sessions[name] = (client.cookies["syno_session"], csrf)

    def signup(name):
        sid, csrf = sessions[name]
        return client.post(
            "/signup",
            headers={"cookie": f"syno_session={sid}"},
            data=dict(username=name, password=PASSWORD, csrf_token=csrf),
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(signup, ["Alice", "alice"])) == [303, 400]
    assert count(User) == 1


@pytest.mark.parametrize("kind", ["bcrypt", "passlib"])
def test_legacy_upgrade(client, kind):
    def encode(raw):
        return base64.b64encode(raw).decode().replace("+", ".").rstrip("=")

    raw = PASSWORD.encode()
    salt = secrets.token_bytes(16)
    if kind == "bcrypt":
        digest = bcrypt.hashpw(raw, bcrypt.gensalt(rounds=4)).decode()
    else:
        digest = f"$pbkdf2-sha256$29000${encode(salt)}${encode(hashlib.pbkdf2_hmac('sha256', raw, salt, 29000))}"
    with SessionLocal.begin() as db:
        db.add(User(username="legacy", password_hash=digest))
    assert post(client, "/login", username="legacy", password=PASSWORD).status_code == 303
    with SessionLocal() as db:
        new = db.scalar(select(User.password_hash))
        assert new.startswith("pbkdf2_sha256$600000$")
        assert verify_password(PASSWORD, new)


def test_throttle(client, monkeypatch):
    for i in range(6):
        assert post(client, "/login", username="unknown", password="wrong").status_code == (
            429 if i == 5 else 400
        )
    window = Window()
    monkeypatch.setattr("app.security.monotonic", lambda: 0)
    window.check("actor", 1)
    monkeypatch.setattr("app.security.monotonic", lambda: 61)
    window.check("actor", 1)


def test_login_limit_is_per_ip_and_name(member):
    assert post(member, "/logout").status_code == 303
    other = TestClient(member.app, client=("192.0.2.1", 1234), **member.async_backend)
    with closing(other):
        for _ in range(5):
            assert post(other, "/login", username="Alice", password="wrong").status_code == 400
        assert post(other, "/login", username="alice", password="wrong").status_code == 429
    assert post(member, "/login", username="alice", password=PASSWORD).status_code == 303
    assert member.get("/ai").status_code == 200


def test_login_ip_and_account_limits(client):
    def attempt(ip, name):
        request = Request({"type": "http", "app": client.app, "client": (ip, 1234)})
        throttle_login(request, name)

    for i in range(15):
        attempt("192.0.2.1", f"user{i}")
    with pytest.raises(HTTPException) as limited:
        attempt("192.0.2.1", "another")
    assert limited.value.status_code == 429
    for i in range(30):
        attempt(f"192.0.2.{i + 2}", "alice")
    with pytest.raises(HTTPException) as limited:
        attempt("192.0.2.32", "alice")
    assert limited.value.status_code == 429


def test_admin_setup(client, monkeypatch):
    from app import create_admin

    monkeypatch.setattr("sys.argv", ["create_admin", "admin"])
    monkeypatch.setattr(create_admin, "getpass", lambda prompt: PASSWORD)
    create_admin.main()
    with pytest.raises(SystemExit):
        create_admin.main()
    assert post(client, "/login", username="admin", password=PASSWORD).status_code == 303
    assert client.get("/admin").status_code == 200


def test_expired_session(member, monkeypatch):
    monkeypatch.setattr("app.security.monotonic", lambda: 10**12)
    assert member.get("/ai").status_code == 401


def test_signup_limit(client):
    for _ in range(5):
        assert post(client, "/signup", username="test", password="weak").status_code == 400
    assert post(client, "/signup", username="test", password=PASSWORD).status_code == 429


def test_operator_config_error(monkeypatch):
    monkeypatch.setenv("SYNO_LLM_PROVIDER", "openai")
    with pytest.raises(RuntimeError, match="模型"):
        create_app()
