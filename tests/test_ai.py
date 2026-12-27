import asyncio
import json
import socket
from unittest.mock import AsyncMock, MagicMock

import httpx2 as httpx
import pytest

from app.services import llm
from app.services.llm import LLMClient, LLMConfig, config_from_dict, parse_score
from app.services.outbound import PinnedTransport, resolve, validate_url

from .helpers import post

BAD = [
    "http://public.example/v1",
    "https://user@public.example",
    "https://127.0.0.1",
    "https://[::1]",
    "https://10.1.1.1",
    "https://169.254.169.254/latest",
    "https://localhost",
    "https://[fe80::1]",
    "https://[fc00::1]",
    "https://192.168.0.1",
    "https://metadata.google.internal",
    "https://[::ffff:127.0.0.1]",
    "https://224.0.0.1",
    "https://0.0.0.0",
    "https://100.64.0.1",
    "https://example.com:0",
    "https://example.com?query",
    "https://example.com/../path",
    "https://2130706433",
    "https://127.1",
    "https://example.com#fragment",
    "https://a.localhost",
    "https://a..example.com/v1",
    "https://.example.com/v1",
    "https://example.com./v1",
    "https://-api.example.com/v1",
    "https://api.example-.com/v1",
    "https://api.-example.com/v1",
]


@pytest.mark.parametrize("url", BAD)
def test_deny(url):
    with pytest.raises(ValueError):
        validate_url(url)


def test_local(monkeypatch):
    monkeypatch.setenv("SYNO_ALLOW_LOCAL_LLM", "1")
    assert asyncio.run(resolve(llm.PRESET_BASE_URLS["ollama"])) == "127.0.0.1"
    with pytest.raises(ValueError):
        validate_url("http://localhost:8000/v1")
    for name, url in llm.PRESET_BASE_URLS.items():
        cfg = config_from_dict(dict(provider="compat", api_key="local-test", compat_name=name))
        assert cfg.base_url == url


def test_ollama_preset_requires_opt_in(member, monkeypatch):
    assert 'value="ollama"' not in member.get("/ai").text
    monkeypatch.setenv("SYNO_ALLOW_LOCAL_LLM", "1")
    assert 'value="ollama"' in member.get("/ai").text
    monkeypatch.setenv("SYNO_ALLOW_LOCAL_LLM", "0")
    page = post(member, "/ai", provider="fake").text
    assert 'value="ollama"' not in page and 'value="groq"' in page


@pytest.mark.parametrize("extra", [False, True])
def test_response_limit_across_chunks(monkeypatch, extra):
    class Body(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"a" * (512 * 1024)
            yield b"b" * (512 * 1024)
            if extra:
                yield b"c"
                pytest.fail("read beyond the first oversized chunk")

        async def aclose(self):
            self.closed = True

    body = Body()

    async def respond(self, request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, stream=body)

    async def run():
        url = "https://example.com/v1"
        async with PinnedTransport(url, "8.8.8.8") as transport:
            response = await transport.handle_async_request(httpx.Request("GET", url))
            if extra:
                with pytest.raises(ValueError, match="response too large"):
                    await response.aread()
            else:
                assert len(await response.aread()) == 1024 * 1024
            assert body.closed

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    asyncio.run(run())


def test_response_rejects_unrequested_compression(monkeypatch):
    async def respond(self, request):
        return httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"")
        )

    async def run():
        url = "https://example.com/v1"
        async with PinnedTransport(url, "8.8.8.8") as transport:
            with pytest.raises(ValueError, match="encoded response"):
                await transport.handle_async_request(httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    asyncio.run(run())


def test_dns(monkeypatch):
    async def run():
        loop = asyncio.get_running_loop()
        lookup = AsyncMock()
        monkeypatch.setattr(loop, "getaddrinfo", lookup)
        for addresses in ([], ["8.8.8.8", "192.168.1.1"], ["::1"], ["8.8.8.8", "fe80::1"]):
            lookup.return_value = [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 443)) for host in addresses
            ]
            with pytest.raises(ValueError):
                await resolve("https://example.com")

    asyncio.run(run())


def test_sdk_transport(member, monkeypatch):
    calls = []

    async def handle(self, request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "http://localhost/"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    monkeypatch.setattr("app.routers.ai.resolve", AsyncMock(return_value="8.8.8.8"))
    monkeypatch.setattr(llm, "resolve", AsyncMock(return_value="8.8.8.8"))
    monkeypatch.setenv("OPENAI_ORG_ID", "private-org")
    monkeypatch.setenv("OPENAI_API_KEY", "server-secret")
    cfg = dict(provider="compat", api_key="user-token", base_url="https://example.com/v1")
    assert post(member, "/ai", **cfg).status_code == 200
    response = post(member, "/ai/test")
    assert "上游服务不可用" in response.text
    assert len(calls) == 1
    assert calls[0].url.host == "8.8.8.8"
    assert calls[0].headers["host"] == "example.com"
    assert calls[0].extensions["sni_hostname"] == "example.com"
    assert calls[0].headers["authorization"] == "Bearer user-token"
    assert "openai-organization" not in calls[0].headers


def test_key_isolation(member, monkeypatch):
    constructor = MagicMock()
    monkeypatch.setattr(llm, "AsyncOpenAI", constructor)
    monkeypatch.setenv("OPENAI_API_KEY", "server-secret")
    monkeypatch.setenv("SYNO_LLM_API_KEY", "operator-key")
    monkeypatch.setenv("SYNO_LLM_PROVIDER", "openai")
    assert config_from_dict(None).api_key == "operator-key"
    assert (
        post(member, "/ai", provider="compat", base_url="https://example.com/v1").status_code == 400
    )
    assert (
        post(
            member, "/ai", provider="openai", base_url="https://example.com", api_key="test"
        ).status_code
        == 400
    )
    assert post(member, "/ai", provider="openai", api_key="").status_code == 400
    assert "测试成功" in post(member, "/ai/test").text
    constructor.assert_not_called()
    assert (
        post(member, "/ai", provider="compat", api_key="old-key", compat_name="groq").status_code
        == 200
    )
    assert post(member, "/ai", provider="compat", compat_name="deepseek").status_code == 400
    state = member.app.state.sessions.open(member.cookies["syno_session"])["llm_cfg"]
    assert state["base_url"] == llm.PRESET_BASE_URLS["groq"]
    assert post(member, "/ai", provider="fake").status_code == 200
    assert "已设置密钥" not in member.get("/ai").text


def test_ai_bounds(member):
    page = member.get("/ai").text
    assert 'role="status"' not in page
    assert page.count('value="topk" selected') == 2
    for bad in (
        dict(ctx_topk=-1),
        dict(ctx_topk=6),
        dict(ctx_snippet=1),
        dict(ctx_snippet=401),
        dict(temperature="NaN"),
        dict(temperature="inf"),
        dict(temperature=2),
        dict(answer_ctx="both"),
        dict(comment_ctx="consensus"),
        dict(provider="unknown"),
        dict(provider="compat", api_key="test", base_url="https://127.0.0.1"),
    ):
        assert post(member, "/ai", **bad).status_code == 400


@pytest.mark.parametrize(
    "raw",
    [
        "1. 总分 85",
        '{"score":101}',
        '{"score":-1}',
        '{"score":true}',
        '{"score":20.5}',
        '{"score":"85"}',
        '{"score":1,"other":2}',
        '{"score":1,"score":2}',
        '[["score", 99]]',
        "{}",
    ],
)
def test_bad_score(raw):
    with pytest.raises(ValueError):
        parse_score(raw)


def test_instructions_and_limits(monkeypatch):
    mock = MagicMock()
    mock.close = AsyncMock()
    create = AsyncMock()
    mock.chat.completions.create = create
    create.return_value.choices[0].message.content = '{"score":82}'
    constructor = MagicMock(return_value=mock)
    monkeypatch.setattr(llm, "AsyncOpenAI", constructor)
    monkeypatch.setattr(llm, "resolve", AsyncMock(return_value="8.8.8.8"))

    async def run():
        async with LLMClient(
            LLMConfig(provider="openai", api_key="unit"), llm.CallLimits(), 1
        ) as c:
            await c.generate_answer(
                "untrusted", "untrusted", user_preset="x" * 5000, context=["a" * 500] * 7
            )
            await c.generate_comment("untrusted", "t", "q", "style", ["x"], "untrusted" * 500)
            assert await c.evaluate_quality("t", "untrusted") == 82
        await constructor.call_args.kwargs["http_client"].aclose()

    asyncio.run(run())
    assert constructor.call_count == 1
    assert constructor.call_args.kwargs["timeout"].connect == 5
    assert constructor.call_args.kwargs["max_retries"] == 0
    assert not constructor.call_args.kwargs["http_client"].follow_redirects
    mock.close.assert_awaited_once()
    assert [call.kwargs["max_tokens"] for call in create.await_args_list] == [1200, 200, 32]
    for call in create.await_args_list:
        system, user = call.kwargs["messages"]
        assert "untrusted" not in system["content"]
        assert user["role"] == "user"
        payload = json.loads(user["content"])
        if "style" in payload:
            assert len(payload["style"]) <= 4000 and len(payload["context"]) <= 5
            assert len(payload["context"][0]) <= 400


@pytest.mark.parametrize(
    ("error", "message"), [(TimeoutError, "连接超时"), (RuntimeError, "上游服务不可用")]
)
def test_test_failure(member, monkeypatch, error, message):
    monkeypatch.setattr(
        LLMClient, "generate_answer", AsyncMock(side_effect=error("sensitive upstream response"))
    )
    for _ in range(5):
        r = post(member, "/ai/test")
        assert message in r.text and "sensitive upstream" not in r.text
    assert post(member, "/ai/test").status_code == 429


def test_inline_invalid(member):
    assert (
        post(
            member, "/ai/test", provider="compat", api_key="unit", base_url="http://localhost"
        ).status_code
        == 400
    )
    assert post(member, "/ai/test", provider="openai", api_key="").status_code == 400


def test_call_limits():
    async def run():
        limits = llm.CallLimits()
        current = [0] * 4
        peaks = [0] * 4
        peak_total = 0

        async def complete(idx, **kwargs):
            nonlocal peak_total
            current[idx] += 1
            peaks[idx] = max(peaks[idx], current[idx])
            peak_total = max(peak_total, sum(current))
            await asyncio.sleep(0)
            current[idx] -= 1
            result = MagicMock()
            result.choices[0].message.content = "ok"
            return result

        async def send(idx):
            client = LLMClient(LLMConfig(provider="openai", api_key="unit"), limits, idx)
            client.client = MagicMock()
            client.client.chat.completions.create = lambda **kw: complete(idx, **kw)
            return await client.generate_answer("a", "b")

        await asyncio.gather(*(send(i) for i in range(4) for _ in range(4)))
        assert peak_total == 4 and peaks == [2] * 4

    asyncio.run(run())


@pytest.mark.parametrize(
    ("code", "expected"), [(200, "测试成功"), (401, "鉴权失败"), (503, "上游服务不可用")]
)
def test_sdk_response(member, monkeypatch, code, expected):
    async def respond(self, request):
        if code != 200:
            return httpx.Response(code, json={"error": {"message": "private detail"}})
        return httpx.Response(
            200,
            json={
                "id": "unit",
                "model": "unit",
                "object": "chat.completion",
                "created": 10,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "private detail"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    monkeypatch.setattr(llm, "resolve", AsyncMock(return_value="8.8.8.8"))
    page = post(member, "/ai/test", provider="openai", api_key="unit").text
    assert expected in page and "private detail" not in page
