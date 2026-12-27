from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request, Response
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, joinedload

from ..auth import DB, Member, Viewer
from ..db import begin_write
from ..models import HubUse, Persona, PersonaHub, User, Vote, VoteTarget
from ..security import throttle
from ..services.community import remove_hub, set_vote
from ..services.moderation import clean
from ..services.ranking import votes_for
from ..web import ID, SIZE, Page, Search, redirect, render

router = APIRouter()


def mine(db: Session, uid: int) -> list[Persona]:
    return list(
        db.scalars(select(Persona).where(Persona.user_id == uid).order_by(Persona.id.desc()))
    )


def owned(db: Session, pid: int, uid: int) -> Persona:
    item = db.get(Persona, pid)
    if not item or item.user_id != uid:
        raise HTTPException(404)
    return item


def add_persona(db: Session, uid: int, name: str, prompt: str) -> Persona:
    if (
        db.scalar(select(func.count()).select_from(Persona).where(Persona.user_id == uid)) or 0
    ) >= 20:
        raise HTTPException(400, "最多创建 20 个人格")
    p = Persona(user_id=uid, name=clean(name, 50), prompt=clean(prompt, 4000))
    db.add(p)
    db.flush()
    return p


@router.get("/me/prompt")
def prompt_get(request: Request, user: Member) -> Response:
    return render(request, "me_prompt", user)


@router.post("/me/prompt")
def prompt_save(request: Request, user: Member, db: DB, preset: str = Form("")) -> Response:
    user.prompt_preset = clean(preset, 4000, False)
    db.commit()
    return render(request, "me_prompt", user, saved=True)


@router.get("/me/personas")
def my_personas(request: Request, user: Member, db: DB) -> Response:
    return render(request, "me_personas", user, personas=mine(db, user.id))


@router.post("/me/personas")
def create(user: Member, db: DB, name: str = Form(), prompt: str = Form()) -> Response:
    begin_write(db)
    add_persona(db, user.id, name, prompt)
    db.commit()
    return redirect("/me/personas")


@router.post("/me/personas/{pid}/delete")
def delete_persona(pid: ID, user: Member, db: DB) -> Response:
    begin_write(db)
    db.delete(owned(db, pid, user.id))
    db.commit()
    return redirect("/me/personas")


@router.post("/me/personas/{pid}/toggle")
def toggle(pid: ID, user: Member, db: DB) -> Response:
    begin_write(db)
    item = owned(db, pid, user.id)
    item.is_active = not item.is_active
    db.commit()
    return redirect("/me/personas")


@router.get("/personas")
def index(
    request: Request,
    db: DB,
    user: Viewer,
    q: Search = "",
    sort: Literal["hot", "latest", "new"] = "hot",
    mine: bool = False,
    page: Page = 1,
) -> Response:
    votes = votes_for(VoteTarget.persona)
    likes = func.coalesce(votes.c.score, 0)
    stmt = (
        select(PersonaHub, likes)
        .options(joinedload(PersonaHub.owner))
        .outerjoin(votes, votes.c.target == PersonaHub.id)
    )
    if q:
        stmt = stmt.where(
            or_(
                PersonaHub.name.contains(q, autoescape=True),
                PersonaHub.prompt.contains(q, autoescape=True),
            )
        )
    if mine:
        stmt = stmt.where(PersonaHub.source_user_id == (user.id if user else -1))
    if sort == "hot":
        stmt = stmt.order_by((likes * 2 + PersonaHub.uses_count).desc())
    rows = db.execute(
        stmt.order_by(PersonaHub.id.desc()).offset((page - 1) * SIZE).limit(SIZE + 1)
    ).all()
    liked = (
        set(
            db.scalars(
                select(Vote.target_id).where(
                    Vote.target_type == VoteTarget.persona,
                    Vote.user_id == user.id,
                    Vote.value == 1,
                    Vote.target_id.in_([item.id for item, _ in rows]),
                )
            )
        )
        if user
        else set()
    )
    return render(
        request,
        "personas_index",
        user,
        items=rows[:SIZE],
        liked=liked,
        mine=mine,
        q=q,
        sort=sort,
        page=page,
        more=len(rows) > SIZE,
    )


@router.get("/personas/share")
def share_form(request: Request, db: DB, user: Member) -> Response:
    return render(request, "personas_share", user, personas=mine(db, user.id))


@router.post("/personas/share")
def share(
    request: Request,
    db: DB,
    user: Member,
    pid: int | None = Form(None, gt=0, le=2**63 - 1),
    name: str = Form(""),
    prompt: str = Form(""),
) -> Response:
    throttle(request, "share", 10, user.id)
    begin_write(db)
    active = db.scalar(
        select(func.count()).select_from(PersonaHub).where(PersonaHub.source_user_id == user.id)
    )
    if active is not None and active >= 50:
        raise HTTPException(400, "最多同时分享 50 个人格")
    src = owned(db, pid, user.id) if pid else None
    db.add(
        PersonaHub(
            source_user_id=user.id,
            name=clean(name or (src.name if src else "我的人格"), 50),
            prompt=clean(prompt or (src.prompt if src else user.prompt_preset or ""), 4000),
        )
    )
    db.commit()
    return redirect("/personas")


@router.post("/personas/{hid}/use")
def use(hid: ID, db: DB, user: Member) -> Response:
    begin_write(db)
    item = db.get(PersonaHub, hid)
    if not item:
        raise HTTPException(404)
    if item.source_user_id == user.id:
        raise HTTPException(403)
    usage = db.get(HubUse, (hid, user.id))
    if not usage or not usage.persona_id:
        p = add_persona(db, user.id, item.name, item.prompt)
        if not usage:
            usage = HubUse(hub_id=hid, user_id=user.id)
            db.add(usage)
            db.execute(
                update(PersonaHub)
                .where(PersonaHub.id == hid)
                .values(uses_count=PersonaHub.uses_count + 1)
            )
        usage.persona_id = p.id
    db.commit()
    return redirect("/me/personas")


@router.post("/personas/{hid}/like")
def like(hid: ID, user: Member, db: DB, value: int = Form(1)) -> Response:
    begin_write(db)
    set_vote(db, user.id, VoteTarget.persona, hid, value)
    db.commit()
    return redirect("/personas")


def shared_by(hid: int, user: User, db: Session) -> PersonaHub:
    begin_write(db)
    item = db.get(PersonaHub, hid)
    if not item or item.source_user_id != user.id:
        raise HTTPException(404)
    return item


@router.post("/personas/{hid}/edit")
def edit(hid: ID, user: Member, db: DB, name: str = Form(), prompt: str = Form()) -> Response:
    item = shared_by(hid, user, db)
    item.name = clean(name, 50)
    item.prompt = clean(prompt, 4000)
    db.commit()
    return redirect("/personas")


@router.post("/personas/{hid}/delete")
def unshare(hid: ID, user: Member, db: DB) -> Response:
    shared_by(hid, user, db)
    remove_hub(db, hid)
    db.commit()
    return redirect("/personas")
