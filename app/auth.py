import base64
import hashlib
import hmac
import os
import re
import secrets
from typing import Annotated

import bcrypt
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from .db import get_session
from .models import User

ROUNDS = 600_000
DB = Annotated[Session, Depends(get_session)]


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ROUNDS)
    return f"pbkdf2_sha256${ROUNDS}${salt.hex()}${digest.hex()}"


def _decode_legacy(s: str) -> bytes:
    return base64.b64decode(s.replace(".", "+") + "=" * (-len(s) % 4), validate=True)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        if password_hash.startswith(("$2b$", "$2a$", "$2y$")):
            return bcrypt.checkpw(password.encode(), password_hash.encode())
        algorithm, count, salt, expected = password_hash.lstrip("$").split("$")
        if algorithm == "pbkdf2-sha256":
            raw, check = _decode_legacy(salt), _decode_legacy(expected)
        elif algorithm == "pbkdf2_sha256":
            raw, check = bytes.fromhex(salt), bytes.fromhex(expected)
        else:
            return False
        if not 1 <= int(count) <= 2_000_000:
            return False
        return hmac.compare_digest(
            hashlib.pbkdf2_hmac("sha256", password.encode(), raw, int(count)), check
        )
    except ValueError:
        return False


def valid_credentials(username: str, password: str) -> bool:
    return bool(
        re.fullmatch(r"[a-zA-Z0-9_.-]{3,32}", username)
        and 8 <= len(password) <= 128
        and any(c.isalpha() for c in password)
        and any(c.isdigit() for c in password)
        and username.casefold() != password.casefold()
    )


def valid_signup(username: str, password: str) -> bool:
    reserved = {
        "root",
        "admin",
        "system",
        *(n.strip().lower() for n in os.getenv("SYNO_ADMIN_USERS", "").split(",")),
    }
    return username.lower() not in reserved and valid_credentials(username, password)


def current_user(request: Request, db: DB) -> User | None:
    uid = request.session.get("user_id")
    return db.get(User, uid) if isinstance(uid, int) else None


Viewer = Annotated[User | None, Depends(current_user)]


def require_user(user: Viewer) -> User:
    if not user:
        raise HTTPException(401, "请先登录")
    return user


def require_admin(user: Viewer) -> User:
    if not user or not user.is_admin:
        raise HTTPException(403, "仅限管理员")
    return user


Member = Annotated[User, Depends(require_user)]
Admin = Annotated[User, Depends(require_admin)]
