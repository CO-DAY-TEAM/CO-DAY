import os

import pytest
from alembic import command
from alembic.config import Config
from coday_core.config import get_settings
from coday_core.db import engine
from coday_core.db.models import Base
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


@pytest.fixture(scope="session")
def database():
    url = make_url(get_settings().database_url)
    # 다른 서버에 테스트 DB를 만들거나 삭제하지 않도록 로컬 DB에서만 실행
    assert url.host in {"localhost", "127.0.0.1"}, "DB 테스트는 로컬 DB에서만 실행할 수 있습니다."
    test_url = url.set(database=f"{url.database}_test")

    admin_engine = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin_engine.connect() as connection:
        connection.execute(text(f'DROP DATABASE IF EXISTS "{test_url.database}"'))
        connection.execute(text(f'CREATE DATABASE "{test_url.database}"'))

    os.environ["DATABASE_URL"] = test_url.render_as_string(hide_password=False)
    get_settings.cache_clear()
    engine.cache_clear()
    try:
        command.upgrade(Config("alembic.ini"), "head")
        yield
    finally:
        engine().dispose()
        with admin_engine.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{test_url.database}"'))
        admin_engine.dispose()


@pytest.fixture
def db(database):
    yield
    with engine().begin() as connection:
        tables = ", ".join(f'"{table}"' for table in Base.metadata.tables)
        connection.execute(text(f"TRUNCATE {tables} CASCADE"))
