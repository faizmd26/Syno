import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.exc import IntegrityError

from app import db
from app.db import SessionLocal
from app.models import Answer, Comment, Persona, PersonaHub, Question, Vote, VoteTarget

from .helpers import count, post, promote, register


def test_sqlite(client):
    with SessionLocal() as session:
        for key, value in [("foreign_keys", 1), ("journal_mode", "wal"), ("busy_timeout", 5000)]:
            assert session.scalar(text(f"PRAGMA {key}")) == value
        session.add(Answer(question_id=100, persona="foo", content="invalid"))
        with pytest.raises(IntegrityError):
            session.commit()


def test_upgrade(monkeypatch, tmp_path):
    legacy = create_engine("sqlite:///" + str(tmp_path / "legacy.db"))
    monkeypatch.setattr(db, "engine", legacy)
    with legacy.begin() as conn:
        for stmt in (
            "CREATE TABLE users(id INTEGER PRIMARY KEY,username TEXT)",
            "CREATE TABLE questions(id INTEGER PRIMARY KEY)",
            "CREATE TABLE answers(id INTEGER PRIMARY KEY)",
            "CREATE TABLE votes(target_type TEXT,target_id INTEGER)",
            "CREATE TABLE comments(target_type TEXT,target_id INTEGER,created_at TEXT)",
            "CREATE TABLE consensus(question_id INTEGER REFERENCES questions(id))",
            "INSERT INTO users VALUES(1,'alice')",
            "INSERT INTO questions VALUES(1)",
            "INSERT INTO consensus VALUES(1)",
        ):
            conn.exec_driver_sql(stmt)
    db.init_db()
    db.init_db()
    with legacy.connect() as conn:
        assert conn.exec_driver_sql("SELECT is_admin FROM users").scalar() == 0
        assert conn.exec_driver_sql("SELECT question_id FROM consensus").scalar() == 1
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar() == "0001"
        assert inspect(conn).get_indexes("votes")[0]["name"] == "ix_votes_target"
        assert inspect(conn).get_foreign_keys("answers")[0]["referred_table"] == "users"
    legacy.dispose()


def test_admin(member, monkeypatch):
    monkeypatch.setenv("SYNO_ADMIN_USERS", "alice")
    assert member.get("/admin").status_code == 403
    assert post(member, "/admin/delete/answer/1").status_code == 403
    post(member, "/me/personas", name="测试人格", prompt="简明")
    post(member, "/personas/share", pid=1)
    post(member, "/ask", title="测试题")
    post(member, "/q/1/comment/ai")
    post(member, "/comment/1/reply/ai")
    register(member, "operator")
    promote("operator")
    assert "/admin" in member.get("/").text
    for tab, q in {
        "users": "alice",
        "questions": "测试题",
        "answers": "测试题",
        "comments": "测试题",
        "personas": "简明",
        "hub": "简明",
    }.items():
        page = member.get("/admin", params={"tab": tab, "q": q})
        assert page.status_code == 200 and "<td>" in page.text
        assert "<td>" not in member.get("/admin", params={"tab": tab, "q": "%"}).text
    assert member.get("/admin?tab=other").status_code == 404
    assert post(member, "/admin/delete/user/1").status_code == 404
    assert post(member, "/admin/delete/answer/99").status_code == 404
    assert post(member, "/admin/delete/comment/1").status_code == 303
    assert count(Comment) == 0
    assert post(member, "/admin/delete/persona/1").status_code == 303
    assert count(Persona) == 0
    post(member, "/personas/1/like")
    post(member, "/personas/1/use")
    assert post(member, "/admin/delete/hub/1").status_code == 303
    assert count(Vote) == count(PersonaHub) == 0
    post(member, "/vote", target_type="answer", target_id=1, value=-1)
    with SessionLocal.begin() as session:
        session.add(Comment(user_id=2, target_type=VoteTarget.answer, target_id=1, content="old"))
    assert post(member, "/admin/delete/answer/1").status_code == 303
    assert count(Vote) == count(Comment) == 0
    assert count(Answer) == 3
    assert post(member, "/q/1/regen").status_code == 303
    post(member, "/q/1/comment/ai")
    post(member, "/comment/1/reply/ai")
    with SessionLocal.begin() as session:
        aid = session.scalar(select(Answer.id).order_by(Answer.id))
        session.execute(
            text("CREATE TABLE consensus(question_id INTEGER REFERENCES questions(id))")
        )
        session.execute(text("INSERT INTO consensus VALUES (1)"))
    post(member, "/vote", target_type="answer", target_id=aid, value=1)
    post(member, "/vote", target_type="question", target_id=1, value=1)
    assert count(Vote) == count(Comment) == 2
    assert post(member, "/admin/delete/question/1").status_code == 303
    assert all(count(model) == 0 for model in [Answer, Question, Comment, Vote])
    with SessionLocal() as session:
        assert session.scalar(text("select count(*) from consensus")) == 0
        assert session.execute(text("pragma foreign_key_check")).all() == []


def test_page_queries(member):
    with SessionLocal.begin() as session:
        for i in range(30):
            session.add(Question(title=f"topic {i}", author_id=1))
            session.add(PersonaHub(name=f"voice {i}", source_user_id=1, prompt="abc"))
        session.flush()
        for _ in range(30):
            session.add(Answer(question_id=1, content="answer", persona="one"))
            session.add(
                Comment(target_type=VoteTarget.question, target_id=1, user_id=1, content="hi")
            )
    statements = []

    def track(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", track)
    try:
        for path in ["/", "/personas", "/q/1"]:
            statements.clear()
            page = member.get(path)
            assert "下一页" in page.text
            assert len(statements) <= 7, (path, len(statements))
            assert member.get(path + "?page=2").status_code == 200
        assert "topic 0</a>" in member.get("/?sort=new&page=2").text
    finally:
        event.remove(db.engine, "before_cursor_execute", track)
