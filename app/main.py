import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import update

from .db import SessionLocal, engine, init_db
from .models import Question
from .routers import admin, ai, auth, personas, questions
from .security import SecurityMiddleware, Sessions, Window, csrf, secret_key
from .services.context import context_config
from .services.llm import CallLimits, config_from_dict


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    init_db()
    with SessionLocal.begin() as db:
        db.execute(
            update(Question)
            .where(Question.generation_status == "running")
            .values(generation_status="failed")
        )
    app.state.limits = CallLimits()
    try:
        yield
    finally:
        engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title="Syno",
        lifespan=lifespan,
        dependencies=[Depends(csrf)],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.sessions = Sessions(secret_key())
    app.state.window = Window()
    try:
        config_from_dict(None)
        context_config(None)
        int(os.getenv("SYNO_COMMENT_PERSONAS_MAX", "1"))
    except ValueError:
        raise RuntimeError("请检查 SYNO 模型和上下文配置") from None
    secure = (
        os.getenv("SYNO_COOKIE_SECURE", "0" if os.getenv("SYNO_DEV_MODE") == "1" else "1") != "0"
    )
    app.add_middleware(SecurityMiddleware, secure=secure)
    app.mount("/static", StaticFiles(directory=Path(__file__).with_name("static")), name="static")

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "请检查输入格式和取值范围"}, 422)

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    for module in (auth, ai, questions, personas, admin):
        app.include_router(module.router)
    return app


app = create_app()
