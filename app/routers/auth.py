import secrets

from fastapi import APIRouter, Form, Request, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..auth import DB, ROUNDS, hash_password, valid_signup, verify_password
from ..models import User
from ..security import throttle, throttle_login
from ..web import redirect, render

router = APIRouter()
DUMMY = hash_password(secrets.token_urlsafe(32))


@router.get("/login")
def login_form(request: Request) -> Response:
    return render(request, "auth")


@router.get("/signup")
def signup_form(request: Request) -> Response:
    return render(request, "auth")


@router.post("/login")
def login(
    request: Request,
    db: DB,
    username: str = Form(max_length=50),
    password: str = Form(max_length=1024),
) -> Response:
    name = username.strip().lower()
    throttle_login(request, name)
    user = db.scalar(select(User).where(func.lower(User.username) == name))
    if not verify_password(password, user.password_hash if user else DUMMY) or not user:
        return render(request, "auth", status=400, error="用户名或密码错误")
    if not user.password_hash.startswith(f"pbkdf2_sha256${ROUNDS}$"):
        user.password_hash = hash_password(password)
    db.commit()
    request.app.state.sessions.rotate(request, user.id)
    return redirect("/")


@router.post("/signup")
def signup(
    request: Request,
    db: DB,
    username: str = Form(max_length=50),
    password: str = Form(max_length=128),
) -> Response:
    name = username.strip()
    throttle(request, "signup", 5, name.lower())
    if not valid_signup(name, password):
        return render(request, "auth", status=400, error="用户名不可用或密码强度不足")
    user = User(username=name, password_hash=hash_password(password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return render(request, "auth", status=400, error="用户名已存在")
    request.app.state.sessions.rotate(request, user.id)
    return redirect("/")


@router.post("/logout")
def logout(request: Request) -> Response:
    request.app.state.sessions.rotate(request)
    return redirect("/")
