import asyncio
from collections import defaultdict
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Form, HTTPException, Request, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from ..auth import DB, Member, Viewer
from ..db import begin_write
from ..models import Answer, Comment, Persona, Question, User, Vote, VoteTarget
from ..security import throttle
from ..services.community import set_vote
from ..services.generate import Job, generate_comments_for_question, generate_for_question, prepare
from ..services.moderation import clean
from ..services.ranking import votes_for
from ..web import ID, SIZE, Page, Search, redirect, render

router = APIRouter()


def question(db: Session, qid: int, *, refresh: bool = False) -> Question:
    item = db.get(Question, qid, populate_existing=refresh)
    if not item:
        raise HTTPException(404)
    return item


@router.get("/")
def home(
    request: Request,
    user: Viewer,
    db: DB,
    q: Search = "",
    sort: Literal["hot", "new", "latest"] = "hot",
    page: Page = 1,
) -> Response:
    stmt = select(Question)
    if q:
        stmt = stmt.where(
            or_(
                Question.title.contains(q, autoescape=True),
                Question.content.contains(q, autoescape=True),
            )
        )
    if sort == "hot":
        av = votes_for(VoteTarget.answer)
        qv = votes_for(VoteTarget.question)
        answers = (
            select(
                Answer.question_id,
                (func.count() + func.coalesce(func.sum(av.c.score), 0)).label("points"),
            )
            .outerjoin(av, av.c.target == Answer.id)
            .group_by(Answer.question_id)
            .subquery()
        )
        age = func.max(0, (func.julianday("now") - func.julianday(Question.created_at)) * 24)
        heat = (func.coalesce(qv.c.score, 0) + func.coalesce(answers.c.points, 0)) / (age + 2.0)
        stmt = (
            stmt.outerjoin(qv, qv.c.target == Question.id)
            .outerjoin(answers, answers.c.question_id == Question.id)
            .order_by(heat.desc())
        )
    rows = db.scalars(
        stmt.order_by(Question.id.desc()).offset((page - 1) * SIZE).limit(SIZE + 1)
    ).all()
    return render(
        request,
        "index",
        user,
        questions=rows[:SIZE],
        q=q,
        sort=sort,
        page=page,
        more=len(rows) > SIZE,
    )


@router.get("/ask")
def ask_form(request: Request, user: Viewer) -> Response:
    if not user:
        return redirect("/login")
    return render(request, "ask", user)


@router.post("/ask")
def ask(
    request: Request,
    user: Member,
    db: DB,
    tasks: BackgroundTasks,
    title: str = Form(),
    content: str = Form(""),
) -> Response:
    throttle(request, "ask", 5, user.id)
    q = Question(title=clean(title, 200), content=clean(content, 10000, False), author_id=user.id)
    db.add(q)
    db.flush()
    tasks.add_task(generate_for_question, prepare(request, db, q, user, builtin=True))
    return redirect(f"/q/{q.id}")


@router.get("/q/{qid}")
def detail(
    qid: ID, request: Request, db: DB, user: Viewer, page: Page = 1, cp: Page = 1
) -> Response:
    q = question(db, qid)
    score = (
        db.scalar(
            select(func.sum(Vote.value)).where(
                Vote.target_type == VoteTarget.question, Vote.target_id == qid
            )
        )
        or 0
    )
    av = votes_for(VoteTarget.answer)
    points = func.coalesce(av.c.score, 0)
    answers = db.execute(
        select(Answer, points)
        .outerjoin(av, av.c.target == Answer.id)
        .where(Answer.question_id == qid)
        .order_by((Answer.quality_score + points * 5).desc(), Answer.id)
        .offset((page - 1) * SIZE)
        .limit(SIZE + 1)
    ).all()
    comments = (
        select(Comment)
        .options(joinedload(Comment.author))
        .where(Comment.target_type == VoteTarget.question, Comment.target_id == qid)
        .order_by(Comment.id)
    )
    top = db.scalars(
        comments.where(Comment.parent_id.is_(None)).offset((cp - 1) * SIZE).limit(SIZE + 1)
    ).all()
    children: dict[int, list[Comment]] = defaultdict(list)
    for c in db.scalars(comments.where(Comment.parent_id.in_([p.id for p in top[:SIZE]]))):
        if c.parent_id:
            children[c.parent_id].append(c)
    personas = (
        db.scalars(
            select(Persona).where(Persona.user_id == user.id, Persona.is_active.is_(True))
        ).all()
        if user
        else []
    )
    return render(
        request,
        "question_detail",
        user,
        question=q,
        q_score=score,
        answers=answers[:SIZE],
        my_personas=personas,
        comments_top=top[:SIZE],
        comments_children=children,
        cp=cp,
        more_comments=len(top) > SIZE,
        page=page,
        more=len(answers) > SIZE,
    )


@router.post("/q/{qid}/regen")
def regen(qid: ID, request: Request, user: Member, db: DB, tasks: BackgroundTasks) -> Response:
    def check_target(*, locked: bool) -> Question:
        q = question(db, qid, refresh=locked)
        if not user.is_admin and user.id != q.author_id:
            raise HTTPException(403)
        if not locked:
            throttle(request, "generate", 6, user.id)
        if q.generation_status == "running":
            raise HTTPException(409, "正在生成中")
        return q

    check_target(locked=False)
    begin_write(db)
    # Another writer may have started generation while we waited for the lock.
    q = check_target(locked=True)
    request.app.state.window.check(f"regen:{qid}", 1)
    tasks.add_task(generate_for_question, prepare(request, db, q, user, builtin=True, replace=True))
    return redirect(f"/q/{qid}")


@router.post("/q/{qid}/answer/mine")
def answer(
    qid: ID,
    request: Request,
    user: Member,
    db: DB,
    tasks: BackgroundTasks,
    persona_ids: list[str] | None = Form(None),
) -> Response:
    throttle(request, "generate", 6, user.id)
    begin_write(db)
    job = prepare(request, db, question(db, qid), user, ids=persona_ids)
    tasks.add_task(generate_for_question, job)
    return redirect(f"/q/{qid}")


@router.post("/vote")
def vote(
    db: DB,
    user: Member,
    target_type: VoteTarget = Form(),
    target_id: int = Form(gt=0, le=2**63 - 1),
    value: int = Form(),
) -> Response:
    begin_write(db)
    set_vote(db, user.id, target_type, target_id, value)
    path = "/personas"
    if target_type == VoteTarget.question:
        path = f"/q/{target_id}"
    elif target_type == VoteTarget.answer:
        path = f"/q/{db.scalar(select(Answer.question_id).where(Answer.id == target_id))}"
    db.commit()
    return redirect(path)


def comment_job(
    request: Request,
    db: Session,
    user: User,
    persona_id: str | None,
    *,
    qid: int | None = None,
    cid: int | None = None,
) -> Job:
    throttle(request, "comment", 10, user.id)
    parent = None
    if cid is not None:
        parent = db.get(Comment, cid)
        if not parent:
            raise HTTPException(404)
        if parent.parent_id or parent.target_type != VoteTarget.question:
            raise HTTPException(400, "仅允许回复一级评论")
        qid = parent.target_id
    assert qid is not None
    return prepare(
        request,
        db,
        question(db, qid),
        user,
        ids=[persona_id] if persona_id else None,
        comment=True,
        parent=parent,
    )


@router.post("/q/{qid}/comment/ai")
async def comment(
    qid: ID, request: Request, user: Member, db: DB, persona_id: str | None = Form(None)
) -> Response:
    job = await asyncio.to_thread(comment_job, request, db, user, persona_id, qid=qid)
    db.close()
    await generate_comments_for_question(job)
    return redirect(f"/q/{qid}")


@router.post("/comment/{cid}/reply/ai")
async def reply(
    cid: ID, request: Request, user: Member, db: DB, persona_id: str | None = Form(None)
) -> Response:
    job = await asyncio.to_thread(comment_job, request, db, user, persona_id, cid=cid)
    db.close()
    await generate_comments_for_question(job)
    return redirect(f"/q/{job.qid}")
