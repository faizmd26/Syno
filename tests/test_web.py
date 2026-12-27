import re
from pathlib import Path

import pytest
from fastapi import Request

from app.db import SessionLocal
from app.models import Question

from .helpers import PASSWORD, post, token

POSTS = [
    "/signup",
    "/login",
    "/logout",
    "/ai",
    "/ai/test",
    "/ask",
    "/vote",
    "/me/prompt",
    "/me/personas",
    "/me/personas/1/delete",
    "/me/personas/1/toggle",
    "/personas/share",
    "/personas/1/use",
    "/personas/1/like",
    "/personas/1/delete",
    "/personas/1/edit",
    "/q/1/regen",
    "/q/1/answer/mine",
    "/q/1/comment/ai",
    "/comment/1/reply/ai",
    *[
        "/admin/delete/" + name + "/1"
        for name in ["answer", "question", "comment", "persona", "hub"]
    ],
]


def test_all_csrf(client):
    valid = token(client)
    for path in POSTS:
        for data in ({}, {"csrf_token": "错误"}):
            assert client.post(path, data=data).status_code == 403, path
    assert (
        client.post(
            "/logout", headers={"X-CSRF-Token": valid, "Origin": "https://wrong.example"}
        ).status_code
        == 403
    )
    assert client.post("/logout", headers={"X-CSRF-Token": valid}).status_code == 303
    for template in Path("app/templates").glob("*.html"):
        for body in re.findall('<form [^>]*method="post".*?</form>', template.read_text(), re.S):
            assert "{{ csrf() }}" in body, template


def test_anonymous(client):
    assert client.get("/ask").headers["location"] == "/login"
    assert client.get("/ai").status_code == 401
    for path in (
        "/ai",
        "/ai/test",
        "/ask",
        "/q/1/regen",
        "/me/personas",
        "/vote",
        "/q/1/comment/ai",
    ):
        assert post(client, path).status_code == 401
    assert client.get("/admin").status_code == 403
    assert post(client, "/admin/delete/question/1").status_code == 403


def test_public_pages_without_session(client):
    with SessionLocal.begin() as db:
        db.add(Question(title="公开问题"))
    sessions = client.app.state.sessions
    for path in ("/", "/personas", "/q/1", "/q/404", "/missing"):
        response = client.get(path)
        assert response.status_code == (404 if path in ("/q/404", "/missing") else 200)
        assert "set-cookie" not in response.headers
        assert "csrf_token" not in response.text
    for value in ("", "invalid"):
        response = client.post("/logout", data={"csrf_token": value})
        assert response.status_code == 403
        assert "set-cookie" not in response.headers
    assert not sessions.anon_data and not sessions.auth_data
    token(client)
    assert len(sessions.anon_data) == 1
    assert "set-cookie" not in client.get("/signup").headers


def test_explicit_write_creates_anonymous_session(client):
    @client.app.get("/write-session")
    def write_session(request: Request):
        request.session["preference"] = "compact"
        return {}

    response = client.get("/write-session")
    assert "Max-Age=1800" in response.headers["set-cookie"]
    session = client.app.state.sessions.open(client.cookies["syno_session"])
    assert session["user_id"] is None
    assert session["preference"] == "compact"
    assert session["csrf_token"] == token(client)


def test_headers(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    r = client.get("https://testserver/signup")
    cookie = r.headers["set-cookie"].lower()
    assert all(k in cookie for k in ("httponly", "samesite=lax", "max-age=1800"))
    assert r.headers["strict-transport-security"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert "unsafe-inline" not in r.headers["content-security-policy"]
    assert r.headers["referrer-policy"]
    assert "cdn." not in r.text
    assert client.get("/static/styles.css").status_code == 200


def test_xss_and_search(member):
    term = "a%_&#"
    assert (
        post(member, "/ask", title=term + "<script>", content='<img onerror="x">').status_code
        == 303
    )
    post(member, "/ask", title="aXY&#")
    page = member.get("/", params={"q": term}).text
    assert "&lt;script&gt;" in page and "aXY" not in page and "%25_%26%23" in page
    assert "<img onerror" not in member.get("/q/1").text
    assert "/admin" not in page
    assert member.get("/?page=-1").status_code == 422


@pytest.mark.parametrize("url", ["https://external.example", "//evil.example", "/safe"])
def test_redirect(member, url):
    post(member, "/ask", title="sample")
    r = member.post(
        "/vote",
        data=dict(csrf_token=token(member), target_type="answer", target_id=1, value=1),
        headers={"Referer": url},
    )
    assert r.headers["location"] == "/q/1"


def test_large_body(member):
    assert post(member, "/ask", title="ok", content="a" * 140000).status_code == 413


def test_production_cookie(client, monkeypatch):
    import secrets
    import sys

    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.delenv("SYNO_DEV_MODE")
    monkeypatch.setenv("SYNO_SECRET_KEY", secrets.token_urlsafe(48))
    with TestClient(
        create_app(),
        base_url="https://testserver",
        follow_redirects=False,
        backend_options={"use_uvloop": sys.platform != "win32"},
    ) as secure:
        assert "Max-Age=1800" in secure.get("/signup").headers["set-cookie"]
        cookie = post(secure, "/signup", username="alice", password=PASSWORD).headers["set-cookie"]
        assert cookie.startswith("__Host-syno_session=")
        assert all(
            s in cookie for s in ("HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=86400")
        )
        assert "Domain=" not in cookie
