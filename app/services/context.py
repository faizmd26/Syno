import os
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Answer


class Context(BaseModel):
    answer_ctx: Literal["none", "topk"] = "topk"
    comment_ctx: Literal["none", "topk"] = "topk"
    ctx_topk: int = Field(2, ge=1, le=5)
    ctx_snippet: int = Field(200, ge=80, le=400)


def context_config(data: dict[str, Any] | None) -> Context:
    return Context.model_validate(
        data
        or {
            "answer_ctx": os.getenv("SYNO_ANSWER_CONTEXT", "topk"),
            "comment_ctx": os.getenv("SYNO_COMMENT_CONTEXT", "topk"),
            "ctx_topk": os.getenv("SYNO_CONTEXT_TOPK", "2"),
            "ctx_snippet": os.getenv("SYNO_CONTEXT_SNIPPET", "200"),
        }
    )


def _snip(text: str, limit: int) -> str:
    limit = max(1, limit)
    t = text.strip()
    return t if len(t) <= limit else t[: limit - 1] + "…"


def background(db: Session, qid: int, cfg: Context, comment: bool) -> list[str]:
    if (cfg.comment_ctx if comment else cfg.answer_ctx) == "none":
        return []
    answers = db.scalars(
        select(Answer.content)
        .where(Answer.question_id == qid)
        .order_by(Answer.quality_score.desc(), Answer.id)
        .limit(cfg.ctx_topk)
    )
    return [_snip(body, cfg.ctx_snippet) for body in answers]
