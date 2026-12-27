import hmac
import logging
import os
import secrets
from collections import OrderedDict, deque
from threading import Lock
from time import monotonic
from typing import Any

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

TTL = 86400
ANON_TTL = 1800
CAPACITY = 10000


def secret_key() -> bytes:
    key = os.getenv("SYNO_SECRET_KEY", "").strip()
    if (
        len(key.encode()) >= 32
        and len(set(key)) >= 10
        and not any(
            weak in key.lower()
            for weak in ("change-me", "changeme", "dev-secret", "replace-me", "0123456789abcdef")
        )
    ):
        return key.encode()
    if os.getenv("SYNO_DEV_MODE") == "1":
        logging.warning("开发模式使用临时随机 SYNO_SECRET_KEY，重启后会话失效")
        return secrets.token_bytes(32)
    raise RuntimeError("SYNO_SECRET_KEY 必须为至少 32 字节的随机密钥")


class SessionStore(OrderedDict[bytes, dict[str, Any]]):
    def __init__(self) -> None:
        super().__init__()
        # Fixed expiry follows creation order, independently of LRU access order.
        self.expires: OrderedDict[bytes, float] = OrderedDict()

    def discard(self, key: bytes) -> None:
        self.pop(key, None)
        self.expires.pop(key, None)


class Sessions:
    def __init__(self, key: bytes) -> None:
        self.key = key
        self.auth_data = SessionStore()
        self.anon_data = SessionStore()
        self.lock = Lock()

    def digest(self, sid: str) -> bytes:
        return hmac.digest(self.key, sid.encode(), "sha256")

    @staticmethod
    def _prune(store: SessionStore, now: float) -> None:
        while store.expires:
            key, deadline = next(iter(store.expires.items()))
            if deadline > now:
                break
            store.discard(key)

    def open(self, sid: str) -> dict[str, Any] | None:
        if not sid:
            return None
        key = self.digest(sid)
        with self.lock:
            now = monotonic()
            for store in (self.auth_data, self.anon_data):
                self._prune(store, now)
                if key in store:
                    store.move_to_end(key)
                    return store[key]
        return None

    def rotate(
        self, request: Request, user_id: int | None = None, *, initial: dict[str, Any] | None = None
    ) -> None:
        sid = secrets.token_urlsafe(32)
        state = {**(initial or {}), "csrf_token": secrets.token_urlsafe(32), "user_id": user_id}
        old, key = self.digest(request.state.sid), self.digest(sid)
        store = self.anon_data if user_id is None else self.auth_data
        ttl = ANON_TTL if user_id is None else TTL
        with self.lock:
            self.auth_data.discard(old)
            self.anon_data.discard(old)
            now = monotonic()
            self._prune(store, now)
            if len(store) >= CAPACITY:
                store.discard(next(iter(store)))
            store[key] = state
            store.expires[key] = now + ttl
        request.state.sid = sid
        request.state.session_ttl = ttl
        request.scope["session"] = state


class Window:
    def __init__(self) -> None:
        self.events: OrderedDict[str, deque[float]] = OrderedDict()
        self.lock = Lock()

    def check(self, key: str, limit: int) -> None:
        with self.lock:
            now = monotonic()
            if key not in self.events and len(self.events) >= CAPACITY:
                self.events.popitem(last=False)
            times = self.events.setdefault(key, deque())
            self.events.move_to_end(key)
            while times and times[0] <= now - 60:
                times.popleft()
            if len(times) >= limit:
                raise HTTPException(429, "请求过于频繁，请稍后重试", headers={"Retry-After": "60"})
            times.append(now)


def throttle(request: Request, action: str, limit: int, identity: str | int) -> None:
    window: Window = request.app.state.window
    window.check(f"{action}:ip:{request.client.host if request.client else '-'}", limit * 3)
    window.check(f"{action}:actor:{identity}", limit)


def throttle_login(request: Request, name: str) -> None:
    window: Window = request.app.state.window
    ip = request.client.host if request.client else "-"
    window.check(f"login:ip:{ip}", 15)
    window.check(f"login:pair:{ip}:{name}", 5)
    window.check(f"login:actor:{name}", 30)


def csrf_token(request: Request) -> str:
    if "csrf_token" not in request.session:
        request.app.state.sessions.rotate(request, initial=request.session)
    return request.session["csrf_token"]


async def csrf(request: Request) -> None:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    origin = request.headers.get("origin")
    token = request.headers.get("x-csrf-token") or (await request.form()).get("csrf_token")
    if (
        request.headers.get("sec-fetch-site") in {"same-site", "cross-site"}
        or (origin and origin != str(request.base_url).rstrip("/"))
        or not isinstance(token, str)
        or "csrf_token" not in request.session
        or not hmac.compare_digest(token.encode(), request.session["csrf_token"].encode())
    ):
        raise HTTPException(403, "表单已失效，请刷新页面")


class SecurityMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, secure: bool) -> None:
        super().__init__(app)
        self.secure = secure
        self.cookie = "__Host-syno_session" if secure else "syno_session"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await super().__call__(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > 128 * 1024:
                response = Response(status_code=413)
                self.set_headers(Request(scope), response)
                await response(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        pending = True

        async def replay() -> Message:
            nonlocal pending
            if not pending:
                return await receive()
            pending = False
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await super().__call__(scope, replay, send)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        sessions: Sessions = request.app.state.sessions
        sid = request.cookies.get(self.cookie, "")
        request.state.sid = sid
        session = sessions.open(sid)
        request.scope["session"] = session or {}
        interactive = not request.url.path.startswith("/static/") and request.url.path != "/healthz"
        response = await call_next(request)
        if session is None and sid == request.state.sid and request.session:
            # Persist explicit writes even when the route did not render a form.
            sessions.rotate(request, initial=request.session)
        if sid != request.state.sid:
            response.set_cookie(
                self.cookie,
                request.state.sid,
                max_age=request.state.session_ttl,
                secure=self.secure,
                httponly=True,
                samesite="lax",
            )
        if interactive:
            response.headers["Cache-Control"] = "no-store"
        self.set_headers(request, response)
        return response

    @staticmethod
    def set_headers(request: Request, response: Response) -> None:
        response.headers.update(
            {
                "Content-Security-Policy": "default-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "strict-origin-when-cross-origin",
                "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            }
        )
        if request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
