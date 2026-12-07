"""pytest 公共夹具：每个测试用独立临时 SQLite 库。"""
from __future__ import annotations

import os
import tempfile

import pytest

_tmp = tempfile.mkdtemp(prefix="viewcov-test-")
_db_path = os.path.join(_tmp, "test.db")
os.environ["VIEW_DB_PATH"] = _db_path
os.environ["VIEW_DB_URL"] = f"sqlite:///{_db_path}"

from fastapi.testclient import TestClient  # noqa: E402

from app.db import SessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _prepared_db():
    init_db()
    yield


@pytest.fixture()
def client():
    # 每个测试清空业务表，保持用例独立
    from app.models import Base
    from app.db import engine

    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def session():
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()
