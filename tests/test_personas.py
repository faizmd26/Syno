from concurrent.futures import ThreadPoolExecutor

from app.db import SessionLocal
from app.models import Answer, Persona, PersonaHub, Vote

from .helpers import PASSWORD, count, post, register, token


def test_manage_and_select(member):
    for name in ("  ", "x" * 51):
        assert post(member, "/me/personas", name=name, prompt="提示").status_code == 400
    assert post(member, "/me/personas", name="style", prompt="a" * 4001).status_code == 400
    for name in ("停用人格", "分析师", "教师"):
        assert post(member, "/me/personas", name=name, prompt="提示").status_code == 303
    assert "分析师" in member.get("/me/personas").text
    post(member, "/me/personas/1/toggle")
    post(member, "/ask", title="提问")
    assert count(Answer) == 5
    page = member.get("/q/1").text
    assert "停用人格" not in page and "分析师" in page
    assert post(member, "/q/1/answer/mine", persona_ids=["1"]).status_code == 400
    assert post(member, "/q/1/answer/mine", persona_ids=["2"] * 6).status_code == 400
    assert post(member, "/q/1/answer/mine", persona_ids=["2", "default", "3"]).status_code == 303
    assert count(Answer) == 6
    assert post(member, "/me/personas/1/delete").status_code == 303
    assert count(Persona) == 2


def test_hub(member):
    assert member.get("/personas/share").status_code == 200
    term = "abc%_&#"
    post(member, "/me/personas", name=term, prompt="一句\n两句")
    assert post(member, "/personas/share", pid=1).status_code == 303
    assert post(member, "/personas/share", name="abcXY&#", prompt="other").status_code == 303
    assert post(member, "/personas/1/use").status_code == 403
    assert post(member, "/personas/1/like").status_code == 403
    page = member.get("/personas", params={"mine": 1, "q": term}).text
    assert "一句\n两句" in page and "other" not in page and "%25_%26%23" in page
    register(member, "bob")
    assert "一句" not in member.get("/personas?mine=1").text
    assert post(member, "/personas/share", pid=1).status_code == 404
    for action in ("toggle", "delete"):
        assert post(member, "/me/personas/1/" + action).status_code == 404
    assert post(member, "/personas/1/delete").status_code == 404
    assert post(member, "/personas/99/use").status_code == 404
    assert post(member, "/personas/99/like").status_code == 404
    csrf = token(member)

    def use(i):
        return member.post("/personas/1/use", data={"csrf_token": csrf}).status_code

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(use, range(6))) == [303] * 6
    assert count(Persona) == 2
    post(member, "/me/personas/2/delete")
    assert post(member, "/personas/1/use").status_code == 303
    assert count(Persona) == 2
    with SessionLocal() as db:
        assert db.get(PersonaHub, 1).uses_count == 1
    for _ in range(2):
        assert post(member, "/personas/1/like").headers["location"] == "/personas"
    assert count(Vote) == 1
    page = member.get("/personas").text
    assert "取消赞同" in page and page.index("一句") < page.index("other")
    assert post(member, "/personas/1/like", value=0).status_code == 303
    assert "取消赞同" not in member.get("/personas?sort=new").text
    post(member, "/login", username="alice", password=PASSWORD)
    assert post(member, "/personas/1/delete").status_code == 303
    assert count(PersonaHub) == 1 and count(Vote) == 0


def test_manual_share_and_edit(member):
    assert post(member, "/personas/share", pid="", name="public", prompt="first").status_code == 303
    assert post(member, "/personas/1/edit", name="changed", prompt="second").status_code == 303
    assert "changed" in member.get("/personas").text
    register(member, "bob")
    assert post(member, "/personas/1/edit", name="other", prompt="third").status_code == 404


def test_share_throttle(member):
    for _ in range(10):
        assert post(member, "/personas/share", prompt="分享").status_code == 303
    assert post(member, "/personas/share", prompt="超额").status_code == 429
    assert count(PersonaHub) == 10


def test_share_quota_is_atomic_and_per_user(member):
    with SessionLocal.begin() as db:
        db.add_all(PersonaHub(name=str(i), prompt="分享", source_user_id=1) for i in range(49))
    csrf = token(member)

    def share(name):
        return member.post(
            "/personas/share", data={"csrf_token": csrf, "name": name, "prompt": "分享"}
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(share, ["A", "B"])) == [303, 400]
    assert count(PersonaHub) == 50
    assert post(member, "/personas/1/delete").status_code == 303
    assert share("重新分享") == 303
    register(member, "bob")
    assert post(member, "/personas/share", prompt="另一用户").status_code == 303
    assert count(PersonaHub) == 51
