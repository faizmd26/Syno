import os
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event

for name in list(os.environ):
    if name.startswith(("SYNO_", "OPENAI_")):
        del os.environ[name]
os.environ.update(SYNO_DEV_MODE="1", SYNO_DB_URL="sqlite://", PYTHON_DOTENV_DISABLED="1")

from app import db  # noqa: E402
from app.main import create_app  # noqa: E402

from .helpers import register  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + str(tmp_path / "test.db"))
    event.listen(engine, "connect", db.configure_sqlite)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr("app.main.engine", engine)
    db.SessionLocal.configure(bind=engine)
    app = create_app()
    with TestClient(
        app, follow_redirects=False, backend_options={"use_uvloop": sys.platform != "win32"}
    ) as c:
        yield c
    db.SessionLocal.configure(bind=None)


@pytest.fixture
def member(client):
    register(client, "alice")
    return client
