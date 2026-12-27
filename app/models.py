from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utc_now() -> datetime:
    return datetime.now(UTC)


class VoteTarget(StrEnum):
    question = "question"
    answer = "answer"
    persona = "persona"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    password_hash: Mapped[str] = mapped_column(String(255))
    prompt_preset: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

    questions: Mapped[list[Question]] = relationship("Question", back_populates="author")
    comments: Mapped[list[Comment]] = relationship("Comment", back_populates="author")
    personas: Mapped[list[Persona]] = relationship(
        "Persona", back_populates="owner", cascade="all, delete-orphan"
    )


Index("uq_username_lower", func.lower(User.username), unique=True)


class Question(Base):
    __tablename__ = "questions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    generation_id: Mapped[str | None] = mapped_column(String(64))
    generation_status: Mapped[str] = mapped_column(
        String(16), default="idle", server_default="idle"
    )
    title: Mapped[str] = mapped_column(String(200), index=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    author_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)

    author: Mapped[User | None] = relationship("User", back_populates="questions")
    answers: Mapped[list[Answer]] = relationship(
        "Answer", back_populates="question", cascade="all, delete-orphan"
    )


class Answer(Base):
    __tablename__ = "answers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    question_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("questions.id", ondelete="CASCADE"), index=True
    )
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    persona: Mapped[str] = mapped_column(String(120), index=True)
    content: Mapped[str] = mapped_column(Text)
    quality_score: Mapped[int] = mapped_column(Integer, default=0)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

    question: Mapped[Question] = relationship("Question", back_populates="answers")


class Vote(Base):
    __tablename__ = "votes"
    __table_args__ = (
        Index("ix_votes_target", "target_type", "target_id"),
        UniqueConstraint("user_id", "target_type", "target_id", name="uq_vote_once"),
        CheckConstraint("value in (-1, 0, 1)", name="ck_vote_value"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"))
    target_type: Mapped[VoteTarget] = mapped_column(SAEnum(VoteTarget))
    target_id: Mapped[int] = mapped_column(Integer)
    value: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class Comment(Base):
    __tablename__ = "comments"
    __table_args__ = (Index("ix_comments_target", "target_type", "target_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"))
    target_type: Mapped[VoteTarget] = mapped_column(SAEnum(VoteTarget))
    target_id: Mapped[int] = mapped_column(Integer)
    parent_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("comments.id", ondelete="CASCADE"), nullable=True
    )
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

    author: Mapped[User] = relationship("User", back_populates="comments")
    parent: Mapped[Comment | None] = relationship("Comment", remote_side="Comment.id")


class Persona(Base):
    __tablename__ = "personas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(50))
    prompt: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

    owner: Mapped[User] = relationship("User", back_populates="personas")


class PersonaHub(Base):
    __tablename__ = "persona_hub"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(50))
    prompt: Mapped[str] = mapped_column(Text)
    uses_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)

    owner: Mapped[User] = relationship("User")


class HubUse(Base):
    __tablename__ = "hub_uses"
    hub_id: Mapped[int] = mapped_column(
        ForeignKey("persona_hub.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    persona_id: Mapped[int | None] = mapped_column(ForeignKey("personas.id", ondelete="SET NULL"))
