import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from openai import APITimeoutError, AuthenticationError

from ..auth import DB, Member
from ..models import User
from ..security import throttle
from ..services.context import context_config
from ..services.llm import PRESET_BASE_URLS, LLMClient, LLMConfig, preset_base_url
from ..services.outbound import resolve
from ..web import render

router = APIRouter()


def settings(request: Request, user: User, **extra: Any) -> Response:
    current = request.session.get("llm_cfg")
    cfg = LLMConfig.model_validate(current or context_config(None).model_dump())
    public = cfg.model_dump(exclude={"api_key"}, exclude_none=True)
    if cfg.provider == "openai" or cfg.base_url == preset_base_url(cfg.compat_name):
        public.pop("base_url", None)
    return render(
        request,
        "ai_settings",
        user,
        cfg=public,
        has_key=bool(cfg.api_key),
        presets=[
            name
            for name in PRESET_BASE_URLS
            if name != "ollama" or os.getenv("SYNO_ALLOW_LOCAL_LLM") == "1"
        ],
        **extra,
    )


@router.get("/ai")
def ai_get(request: Request, user: Member) -> Response:
    return settings(request, user)


@router.post("/ai")
async def ai_save(request: Request, user: Member, db: DB) -> Response:
    throttle(request, "settings", 12, user.id)
    db.close()
    cfg = await submitted_config(request)
    request.session["llm_cfg"] = cfg.model_dump()
    return settings(request, user, saved=True)


async def submitted_config(request: Request, testing: bool = False) -> LLMConfig:
    form = await request.form()
    if testing and not any(k in form for k in LLMConfig.model_fields):
        return LLMConfig.model_validate(request.session.get("llm_cfg", {}))
    data = {k: v for k, v in form.items() if k in LLMConfig.model_fields and v != ""}
    try:
        cfg = LLMConfig.model_validate(data)
        if (
            cfg.base_url
            and cfg.provider == "compat"
            and cfg.base_url != preset_base_url(cfg.compat_name)
        ):
            await resolve(cfg.base_url)
    except ValueError, OSError:
        raise HTTPException(400, "请检查模型、地址、密钥和上下文参数") from None
    return cfg


@router.post("/ai/test")
async def ai_test(request: Request, user: Member, db: DB) -> Response:
    throttle(request, "test", 5, user.id)
    db.close()
    cfg = await submitted_config(request, testing=True)
    try:
        async with LLMClient(cfg, request.app.state.limits, user.id) as client:
            await client.generate_answer("测试员", "Syno 连通性测试", "请回复一句问候。")
    except TimeoutError, APITimeoutError:
        result = "连接超时"
    except AuthenticationError:
        result = "鉴权失败"
    except Exception:
        result = "上游服务不可用"
    else:
        result = "测试成功"
    return settings(request, user, test_result=result)
