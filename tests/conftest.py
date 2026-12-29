import os

import pytest

from app import db


@pytest.fixture
def conn(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    assert "test" in url, "refusing to wipe a database that is not named as a test database"
    monkeypatch.setenv("DATABASE_URL", url)
    with db.connect() as c:
        c.execute("truncate companies, signals, verdicts")
        yield c
