import asyncio
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.db import SessionLocal
from app.models import Answer, Comment, Question, Vote
from app.routers import questions
from app.services import generate
from app.services.context import Context, _snip, background
from app.services.dedupe import content_hash, is_duplicate
from app.services.llm import LLMClient
from app.services.ranking import quality_score

from .helpers import count, post, register, token


def test_default_and_context(member):
    assert member.get("/ask").status_code == 200
    assert member.get("/me/prompt").status_code == 200
    assert post(member, "/me/prompt", preset="简短").status_code == 200
    assert post(member, "/ask", title="测试", content="正文").headers["location"] == "/q/1"
    assert count(Answer) == 4
    assert post(member, "/q/1/answer/mine", persona_ids="default").status_code == 303
    assert count(Answer) == 4
    with SessionLocal.begin() as db:
        assert len(background(db, 1, Context(), False)) == 2
        assert background(db, 1, Context(comment_ctx="none"), True) == []
        a = db.get(Answer, 1)
        a.content = "x" * 500
        a.quality_score = 100
        assert background(db, 1, Context(ctx_snippet=80, ctx_topk=1), True) == ["x" * 79 + "…"]
    assert _snip("abcdef", -1) == "…"
    assert member.get("/q/404").status_code == 404


def test_dedupe_and_score():
    assert content_hash(" One \n TWO ") == content_hash("one two")
    assert len(content_hash("Test")) == 64
    assert is_duplicate("abcdefgh" * 100, ["abcdefgh" * 100 + "i"])
    assert not is_duplicate("不同内容", ["原始文本"])
    assert quality_score("") == 0
    assert quality_score("结论" * 500) < 100
    assert quality_score("方法\n- 结论\n* 步骤\n建议\n依据\n风险\n" * 30) == 100


def test_partial_and_concurrent(member, monkeypatch):
    started = []

    async def answer(self, name, *args):
        started.append(name)
        await asyncio.sleep(0)
        if len(started) < 4 or name == "学者":
            raise TimeoutError
        return "来自" + name + "的回答"

    monkeypatch.setattr(LLMClient, "generate_answer", answer)
    monkeypatch.setattr(LLMClient, "evaluate_quality", AsyncMock(side_effect=ValueError))
    post(member, "/ask", title="并发测试")
    assert len(started) == 4
    assert count(Answer) == 3
    assert "部分人格生成失败" in member.get("/q/1").text
    monkeypatch.setattr(LLMClient, "generate_answer", AsyncMock(return_value="出售银行卡"))
    assert post(member, "/q/1/regen").status_code == 303
    assert count(Answer) == 3
    assert "生成失败" in member.get("/q/1").text


def test_regen_and_permissions(member, monkeypatch):
    post(member, "/ask", title="轮换回答")
    post(member, "/vote", target_type="answer", target_id=1, value=1)
    assert count(Vote) == 1
    register(member, "bob")
    lock = Mock(wraps=questions.begin_write)
    monkeypatch.setattr(questions, "begin_write", lock)
    assert post(member, "/q/1/regen").status_code == 403
    lock.assert_not_called()
    assert "/regen" not in member.get("/q/1").text
    assert count(Answer) == 4
    post(member, "/login", username="alice", password="Sample1234")
    with SessionLocal.begin() as db:
        db.get(Question, 1).generation_status = "running"
    assert post(member, "/q/1/regen").status_code == 409
    lock.assert_not_called()
    with SessionLocal.begin() as db:
        db.get(Question, 1).generation_status = "done"
    assert post(member, "/q/1/regen").status_code == 303
    assert count(Answer) == 4 and count(Vote) == 0
    assert post(member, "/q/1/regen").status_code == 429


def test_regen_rechecks_after_lock(member, monkeypatch):
    post(member, "/ask", title="竞争")
    begin_write = questions.begin_write

    def concurrent_start(db):
        with SessionLocal.begin() as other:
            other.get(Question, 1).generation_status = "running"
        begin_write(db)

    monkeypatch.setattr(questions, "begin_write", concurrent_start)
    assert post(member, "/q/1/regen").status_code == 409
    assert "regen:1" not in member.app.state.window.events


def test_generation_save_error_allows_retry(member, monkeypatch):
    error = OperationalError("write", {}, RuntimeError("locked"))
    with monkeypatch.context() as patch:
        patch.setattr(generate, "save_answers", Mock(side_effect=error))
        assert post(member, "/ask", title="保存失败").status_code == 303
    with SessionLocal() as db:
        assert db.get(Question, 1).generation_status == "failed"
    assert post(member, "/q/1/regen").status_code == 303
    assert count(Answer) == 4


def test_cancelled_generation_only_fails_own_job(member, monkeypatch):
    capture = AsyncMock()
    monkeypatch.setattr(questions, "generate_for_question", capture)
    post(member, "/ask", title="取消")
    job = capture.await_args.args[0]

    async def cancel():
        started = asyncio.Event()

        async def wait(*args):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(generate, "run_batch", wait)
        task = asyncio.create_task(generate.generate_for_question(job))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    member.portal.call(cancel)
    with SessionLocal.begin() as db:
        q = db.get(Question, 1)
        assert q.generation_status == "failed"
        q.generation_id = "new"
        q.generation_status = "running"
    generate.mark_failed(job)
    with SessionLocal() as db:
        assert db.get(Question, 1).generation_status == "running"


def test_comment_and_reply_release_session_before_generation(member, monkeypatch):
    post(member, "/ask", title="讨论")
    prepare_job = questions.comment_job
    closes = []

    def track(request, db, *args, **kwargs):
        job = prepare_job(request, db, *args, **kwargs)
        db.close = Mock(wraps=db.close)
        closes.append(db.close)
        return job

    async def check_closed(job):
        closes[-1].assert_called_once()
        await generate.generate_comments_for_question(job)

    monkeypatch.setattr(questions, "comment_job", track)
    monkeypatch.setattr(questions, "generate_comments_for_question", check_closed)
    assert post(member, "/q/1/comment/ai").status_code == 303
    assert post(member, "/comment/1/reply/ai").status_code == 303
    assert len(closes) == 2


def test_comment_depth(member, monkeypatch):
    post(member, "/ask", title="话题")
    assert post(member, "/q/1/comment/ai", persona_id="default").status_code == 303
    assert post(member, "/comment/1/reply/ai").status_code == 303
    assert post(member, "/comment/2/reply/ai").status_code == 400
    assert post(member, "/comment/999/reply/ai").status_code == 404
    assert count(Comment) == 2
    page = member.get("/q/1").text
    assert "回复：" in page and "简评：" in page
    assert "（默认人格）（默认人格）" not in page
    monkeypatch.setattr(LLMClient, "generate_comment", AsyncMock(side_effect=TimeoutError))
    assert post(member, "/q/1/comment/ai").status_code == 502
    monkeypatch.setattr(LLMClient, "generate_comment", AsyncMock(return_value="出售银行卡"))
    assert post(member, "/q/1/comment/ai").status_code == 502
    assert count(Comment) == 2


def test_vote_race_and_order(member):
    post(member, "/ask", title="投票排序")
    payload = dict(target_type="question", target_id=1, value=1)
    assert post(member, "/vote", **payload).status_code == 403
    assert post(member, "/vote", target_type="answer", target_id=4, value=1).status_code == 403
    register(member, "bob")
    csrf = token(member)

    def vote(i):
        return member.post("/vote", data={**payload, "csrf_token": csrf}).status_code

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(vote, range(6))) == [303] * 6
    assert count(Vote) == 1
    payload["value"] = -1
    post(member, "/vote", **payload)
    assert "净赞同 -1" in member.get("/q/1").text
    payload["value"] = 0
    post(member, "/vote", **payload)
    assert count(Vote) == 1
    assert "净赞同 0" in member.get("/q/1").text
    assert post(member, "/vote", target_type="question", target_id=1, value=2).status_code == 400
    assert post(member, "/vote", target_type="answer", target_id=999, value=1).status_code == 404
    with SessionLocal.begin() as db:
        db.get(Answer, 1).quality_score = 95
        db.get(Answer, 2).quality_score = 93
    page = member.get("/q/1").text
    assert page.index("学者") < page.index("工程师")
    post(member, "/vote", target_type="answer", target_id=2, value=1)
    page = member.get("/q/1").text
    assert page.index("学者") > page.index("工程师")


@pytest.mark.parametrize(
    "data",
    [
        dict(title="  "),
        dict(title="x" * 201),
        dict(title="ok", content="a" * 10001),
        dict(title="出售银行卡"),
    ],
)
def test_invalid_question(member, data):
    assert post(member, "/ask", **data).status_code == 400
    assert count(Question) == 0


def test_high_cost_limits(member):
    for i in range(5):
        assert post(member, "/ask", title=str(i)).status_code == 303
    assert post(member, "/ask", title="six").status_code == 429
    for path, limit in [("/q/1/answer/mine", 6), ("/q/1/comment/ai", 10)]:
        for _ in range(limit):
            assert post(member, path).status_code == 303
        assert post(member, path).status_code == 429
    with SessionLocal() as db:
        assert len(db.scalars(select(Question)).all()) == 5


def test_batch_setup_failure(member, monkeypatch):
    post(member, "/ask", title="保留旧答案")
    monkeypatch.setattr(LLMClient, "__aenter__", AsyncMock(side_effect=TimeoutError))
    assert post(member, "/q/1/regen").status_code == 303
    assert count(Answer) == 4
    assert "生成失败" in member.get("/q/1").text


def test_busy_and_deleted(member, monkeypatch):
    post(member, "/ask", title="并发")
    with SessionLocal.begin() as db:
        db.get(Question, 1).generation_status = "running"
    assert post(member, "/q/1/answer/mine").status_code == 409

    async def remove(self, *args):
        with SessionLocal.begin() as db:
            db.delete(db.get(Question, 1))
        return "生成时已删除"

    monkeypatch.setattr(LLMClient, "generate_comment", remove)
    assert post(member, "/q/1/comment/ai").status_code == 409
    assert count(Comment) == 0
