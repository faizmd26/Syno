import asyncio
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime

from fastapi import HTTPException, Request
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..db import SessionLocal, begin_write
from ..models import Answer, Comment, Persona, Question, User, VoteTarget
from .community import remove_answers, remove_legacy
from .context import background, context_config
from .dedupe import content_hash, is_duplicate
from .llm import CallLimits, LLMClient, LLMConfig, config_from_dict
from .moderation import allowed
from .ranking import quality_score


@dataclass(frozen=True)
class Voice:
    name: str
    prompt: str = ""
    owner: int | None = None


@dataclass(frozen=True)
class Parent:
    id: int
    created_at: datetime
    content: str


@dataclass(frozen=True)
class Job:
    qid: int
    title: str
    content: str
    voices: list[Voice]
    context: list[str]
    cfg: LLMConfig
    limits: CallLimits
    uid: int
    generation_id: str
    replace: bool
    parent: Parent | None
    created: datetime


def select_voices(
    db: Session, user: User, ids: list[str] | None, include_builtin: bool, comment: bool
) -> list[Voice]:
    if ids and len(ids) > 5:
        raise HTTPException(400, "每次最多选择五个人格")
    active = db.scalars(
        select(Persona)
        .where(Persona.user_id == user.id, Persona.is_active.is_(True))
        .order_by(Persona.id)
    )
    choices = {str(p.id): (p.name, p.prompt) for p in active}
    keys = list(dict.fromkeys(ids)) if ids else list(choices)[:5] or ["default"]
    if comment:
        keys = keys[: max(1, min(5, int(os.getenv("SYNO_COMMENT_PERSONAS_MAX", "1"))))]
    choices["default"] = (
        "默认人格",
        user.prompt_preset or os.getenv("SYNO_DEFAULT_PERSONA_PROMPT", "友善、简洁、注重事实"),
    )
    voices = [Voice(name) for name in ("学者", "工程师", "创作者")] if include_builtin else []
    for key in keys:
        if key not in choices:
            raise HTTPException(400, "人格不可用")
        name, prompt = choices[key]
        voices.append(Voice(f"{name}（@{user.username}）"[:120], prompt, user.id))
    return voices


def prepare(
    request: Request,
    db: Session,
    q: Question,
    user: User,
    *,
    ids: list[str] | None = None,
    builtin: bool = False,
    replace: bool = False,
    comment: bool = False,
    parent: Comment | None = None,
) -> Job:
    if parent and (
        parent.parent_id is not None
        or parent.target_type != VoteTarget.question
        or parent.target_id != q.id
    ):
        raise HTTPException(400, "仅允许回复一级评论")
    voices = select_voices(db, user, ids, builtin, comment)
    data = request.session.get("llm_cfg")
    context = background(db, q.id, context_config(data), comment)
    token = secrets.token_hex(16)
    if not comment:
        if q.generation_status == "running":
            raise HTTPException(409, "正在生成中")
        q.generation_status = "running"
        q.generation_id = token
    job = Job(
        q.id,
        q.title,
        q.content or "",
        voices,
        context,
        config_from_dict(data),
        request.app.state.limits,
        user.id,
        token,
        replace,
        Parent(parent.id, parent.created_at, parent.content) if parent else None,
        q.created_at,
    )
    db.commit()
    return job


@dataclass(frozen=True)
class Output:
    voice: Voice
    body: str
    score: int = 0


async def produce(client: LLMClient, job: Job, voice: Voice, comment: bool) -> Output:
    args = (voice.name, job.title, job.content, voice.prompt, job.context)
    if comment:
        body = await client.generate_comment(*args, job.parent.content if job.parent else "")
        if not body.strip() or len(body) > 1500 or not allowed(body):
            raise ValueError("invalid comment")
        return Output(voice, body)
    body = await client.generate_answer(*args)
    if not body.strip() or not allowed(body):
        raise ValueError("invalid answer")
    try:
        score = await client.evaluate_quality(job.title, body)
    except Exception:
        logging.warning("评分不可用，使用本地评分 qid=%s", job.qid)
        score = quality_score(body)
    return Output(voice, body, score)


async def run_batch(job: Job, comment: bool) -> list[Output]:
    try:
        async with LLMClient(job.cfg, job.limits, job.uid) as client:
            results = await asyncio.gather(
                *(produce(client, job, v, comment) for v in job.voices), return_exceptions=True
            )
    except Exception:
        logging.warning("模型连接失败 qid=%s", job.qid)
        return []
    outputs = [r for r in results if isinstance(r, Output)]
    if len(outputs) != len(results):
        logging.warning("部分生成失败 qid=%s failures=%s", job.qid, len(results) - len(outputs))
    return outputs


def save_answers(job: Job, outputs: list[Output]) -> None:
    with SessionLocal() as db:
        begin_write(db)
        q = db.get(Question, job.qid)
        if not q or q.generation_id != job.generation_id or q.generation_status != "running":
            return
        q.generation_status = "failed"
        if outputs:
            old = (
                list(db.scalars(select(Answer.id).where(Answer.question_id == q.id)))
                if job.replace
                else []
            )
            recent = (
                []
                if job.replace
                else list(
                    db.scalars(
                        select(Answer.content)
                        .where(Answer.question_id == q.id)
                        .order_by(Answer.id.desc())
                        .limit(100)
                    )
                )
            )
            candidates = {content_hash(r.body) for r in outputs}
            seen = (
                set()
                if job.replace
                else set(
                    db.scalars(
                        select(Answer.content_hash).where(
                            Answer.question_id == q.id, Answer.content_hash.in_(candidates)
                        )
                    )
                )
            )
            for result in outputs:
                digest = content_hash(result.body)
                if digest in seen or is_duplicate(result.body, recent):
                    continue
                db.add(
                    Answer(
                        question_id=q.id,
                        author_id=result.voice.owner,
                        persona=result.voice.name,
                        content=result.body,
                        content_hash=digest,
                        quality_score=result.score,
                    )
                )
                seen.add(digest)
                recent.append(result.body)
            # Insert replacements first so failure rolls back the entire swap.
            db.flush()
            if job.replace:
                remove_answers(db, old)
                remove_legacy(db, q.id)
            q.generation_status = "done" if len(outputs) == len(job.voices) else "partial"
        db.commit()


def mark_failed(job: Job) -> None:
    with SessionLocal.begin() as db:
        db.execute(
            update(Question)
            .where(
                Question.id == job.qid,
                Question.generation_id == job.generation_id,
                Question.generation_status == "running",
            )
            .values(generation_status="failed")
        )


async def generate_for_question(job: Job) -> None:
    try:
        outputs = await run_batch(job, False)
        await asyncio.to_thread(save_answers, job, outputs)
    except (Exception, asyncio.CancelledError) as exc:
        logging.error("回答生成中断 qid=%s error=%s", job.qid, type(exc).__name__)
        try:
            await asyncio.to_thread(mark_failed, job)
        except Exception:
            logging.error("更新生成失败状态失败 qid=%s", job.qid)
        if isinstance(exc, asyncio.CancelledError):
            raise


def save_comments(job: Job, outputs: list[Output]) -> bool:
    with SessionLocal() as db:
        begin_write(db)
        q = db.get(Question, job.qid)
        if not q or q.created_at != job.created:
            return False
        if job.parent:
            parent = db.get(Comment, job.parent.id)
            if (
                not parent
                or parent.created_at != job.parent.created_at
                or parent.parent_id is not None
            ):
                return False
        for r in outputs:
            db.add(
                Comment(
                    user_id=r.voice.owner,
                    target_type=VoteTarget.question,
                    target_id=q.id,
                    parent_id=job.parent.id if job.parent else None,
                    content=f"（{r.voice.name}）{r.body}",
                )
            )
        db.commit()
        return True


async def generate_comments_for_question(job: Job) -> None:
    outputs = await run_batch(job, True)
    if not outputs:
        raise HTTPException(502, "评论生成失败，请稍后重试")
    if not await asyncio.to_thread(save_comments, job, outputs):
        raise HTTPException(409, "讨论已变更")
