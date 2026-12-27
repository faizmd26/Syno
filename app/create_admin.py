"""Provision a new administrator locally. Never elevate an existing public account."""

import argparse
from getpass import getpass

from sqlalchemy.exc import IntegrityError

from .auth import hash_password, valid_credentials
from .db import SessionLocal, init_db
from .models import User


def main() -> None:
    parser = argparse.ArgumentParser(description="创建新的 Syno 管理员")
    parser.add_argument("username")
    name = parser.parse_args().username.strip()
    password = getpass("输入新密码：")
    if not valid_credentials(name, password) or password != getpass("再次输入："):
        parser.error("请检查用户名、密码强度和两次输入是否一致")
    init_db()
    try:
        with SessionLocal.begin() as db:
            db.add(User(username=name, is_admin=True, password_hash=hash_password(password)))
    except IntegrityError:
        parser.error("该名称已存在，未修改现有账号")


if __name__ == "__main__":
    main()
