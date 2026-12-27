import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import or_, select

from ..auth import DB, Admin
from ..db import begin_write
from ..models import Answer, Comment, Persona, PersonaHub, Question, User
from ..services.community import delete_thread, remove_answers, remove_hub, remove_question
from ..web import ID, SIZE, Page, Search, redirect, render

router = APIRouter(prefix="/admin")
# Model, display name, headings, visible columns, searchable columns, deletion path.
TABS: dict[str, tuple[Any, str, str, str, str, str]] = {
    "users": (
        User,
        "用户",
        "ID 用户名 管理员 创建时间",
        "id username is_admin created_at",
        "username",
        "",
    ),
    "questions": (
        Question,
        "问题",
        "ID 标题 内容 创建时间",
        "id title content created_at",
        "title content",
        "question",
    ),
    "answers": (
        Answer,
        "答案",
        "ID 问题 人格 质量 内容",
        "id question_id persona quality_score content",
        "persona content",
        "answer",
    ),
    "comments": (
        Comment,
        "评论",
        "ID 类型 目标 父级 内容",
        "id target_type target_id parent_id content",
        "content",
        "comment",
    ),
    "personas": (
        Persona,
        "我的人格",
        "ID 用户 名称 启用 提示词",
        "id user_id name is_active prompt",
        "name prompt",
        "persona",
    ),
    "hub": (
        PersonaHub,
        "人格广场",
        "ID 作者 名称 使用 提示词",
        "id source_user_id name uses_count prompt",
        "name prompt",
        "hub",
    ),
}


@router.get("")
def index(
    request: Request, user: Admin, db: DB, tab: str = "questions", q: Search = "", page: Page = 1
) -> Response:
    if tab not in TABS:
        raise HTTPException(404)
    model, _, headers, columns, fields, action = TABS[tab]
    stmt = select(model)
    if q:
        stmt = stmt.where(
            or_(*(getattr(model, name).contains(q, autoescape=True) for name in fields.split()))
        )
    objects = db.scalars(
        stmt.order_by(model.id.desc()).offset((page - 1) * SIZE).limit(SIZE + 1)
    ).all()
    rows = [
        (obj.id, [str(getattr(obj, name))[:120] for name in columns.split()])
        for obj in objects[:SIZE]
    ]
    return render(
        request,
        "admin_index",
        user,
        tab=tab,
        tabs=TABS,
        headers=headers.split(),
        action=action,
        rows=rows,
        page=page,
        more=len(objects) > SIZE,
        q=q,
    )


@router.post("/delete/{kind}/{item_id}")
def remove(request: Request, user: Admin, db: DB, kind: str, item_id: ID) -> Response:
    tab = next((name for name, info in TABS.items() if info[-1] == kind), None)
    if not tab:
        raise HTTPException(404)
    begin_write(db)
    obj = db.get(TABS[tab][0], item_id)
    if not obj:
        raise HTTPException(404)
    match kind:
        case "answer":
            remove_answers(db, [item_id])
        case "question":
            remove_question(db, item_id)
        case "hub":
            remove_hub(db, item_id)
        case "comment":
            delete_thread(db, item_id)
        case "persona":
            db.delete(obj)
    db.commit()
    logging.warning(
        "admin_delete actor=%d type=%s id=%d ip=%s",
        user.id,
        kind,
        item_id,
        request.client.host if request.client else "-",
    )
    return redirect(f"/admin?tab={tab}")
