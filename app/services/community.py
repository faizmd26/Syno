from fastapi import HTTPException
from sqlalchemy import delete, inspect, select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from ..models import Answer, Comment, PersonaHub, Question, Vote, VoteTarget


def set_vote(db: Session, user_id: int, kind: VoteTarget, target_id: int, value: int) -> None:
    if value not in {-1, 0, 1} or (kind == VoteTarget.persona and value < 0):
        raise HTTPException(400, "无效票值")
    if kind == VoteTarget.persona:
        item = db.get(PersonaHub, target_id)
        owner = item.source_user_id if item else None
        exists = item is not None
    else:
        target = (
            db.get(Question, target_id)
            if kind == VoteTarget.question
            else db.get(Answer, target_id)
        )
        owner = target.author_id if target else None
        exists = target is not None
    if not exists:
        raise HTTPException(404)
    if owner == user_id:
        raise HTTPException(403, "不能给自己投票")
    stmt = insert(Vote).values(user_id=user_id, target_type=kind, target_id=target_id, value=value)
    db.execute(
        stmt.on_conflict_do_update(
            index_elements=["user_id", "target_type", "target_id"], set_={"value": value}
        )
    )


def delete_thread(db: Session, cid: int) -> None:
    tree = select(Comment.id).where(Comment.id == cid).cte(recursive=True)
    tree = tree.union(select(Comment.id).where(Comment.parent_id == tree.c.id))
    db.execute(
        delete(Comment)
        .where(Comment.id.in_(select(tree.c.id)))
        .execution_options(synchronize_session=False)
    )


def remove_related(db: Session, kind: VoteTarget, ids: list[int]) -> None:
    db.execute(delete(Vote).where(Vote.target_type == kind, Vote.target_id.in_(ids)))
    db.execute(delete(Comment).where(Comment.target_type == kind, Comment.target_id.in_(ids)))


def remove_answers(db: Session, ids: list[int]) -> None:
    if ids:
        remove_related(db, VoteTarget.answer, ids)
        db.execute(delete(Answer).where(Answer.id.in_(ids)))


def remove_legacy(db: Session, qid: int) -> None:
    if inspect(db.connection()).has_table("consensus"):
        db.execute(text("DELETE FROM consensus WHERE question_id=:qid"), {"qid": qid})


def remove_question(db: Session, qid: int) -> None:
    remove_legacy(db, qid)
    remove_answers(db, list(db.scalars(select(Answer.id).where(Answer.question_id == qid))))
    remove_related(db, VoteTarget.question, [qid])
    db.execute(delete(Question).where(Question.id == qid))


def remove_hub(db: Session, hid: int) -> None:
    remove_related(db, VoteTarget.persona, [hid])
    db.execute(delete(PersonaHub).where(PersonaHub.id == hid))
