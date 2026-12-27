"""Adopt the pre-Alembic SQLite schema without dropping existing data."""

import sqlalchemy as sa
from alembic import op

from app.db import Base

revision = "0001"
down_revision = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if inspector.has_table("users"):
        op.add_column(
            "users", sa.Column("is_admin", sa.Boolean(), nullable=False, server_default="0")
        )
        op.create_index("uq_username_lower", "users", [sa.text("lower(username)")], unique=True)
        op.add_column("questions", sa.Column("generation_id", sa.String(64)))
        op.add_column(
            "questions",
            sa.Column("generation_status", sa.String(16), nullable=False, server_default="idle"),
        )
        # SQLite allows an inline REFERENCES clause on a nullable column.
        op.execute("ALTER TABLE answers ADD COLUMN author_id INTEGER REFERENCES users(id)")
        op.create_index("ix_votes_target", "votes", ["target_type", "target_id"])
        op.create_index(
            "ix_comments_target", "comments", ["target_type", "target_id", "created_at"]
        )
    Base.metadata.create_all(conn)
