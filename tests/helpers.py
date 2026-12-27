import re

from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import User

PASSWORD = "Sample1234"


def token(c):
    page = c.get("/login")
    assert page.status_code == 200
    return re.search('name="csrf_token" value="([^"]+)"', page.text)[1]


def post(c, path, **data):
    return c.post(path, data={"csrf_token": token(c), **data})


def register(c, name):
    response = post(c, "/signup", username=name, password=PASSWORD)
    assert response.status_code == 303, response.text


def count(model):
    with SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(model))


def promote(name="alice"):
    with SessionLocal.begin() as db:
        db.scalar(select(User).where(User.username == name)).is_admin = True
