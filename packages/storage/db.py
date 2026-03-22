"""SQLite setup for the local desktop app."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from storage.models import Base


@dataclass(frozen=True)
class DatabaseRuntime:
    engine: Engine
    session_factory: sessionmaker[Session]
    url: str
    path: Path


def build_sqlite_runtime(db_path: Path) -> DatabaseRuntime:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    url = f"sqlite:///{db_path.as_posix()}"
    engine = create_engine(url, future=True)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    return DatabaseRuntime(engine=engine, session_factory=session_factory, url=url, path=db_path)


def initialize_database(runtime: DatabaseRuntime) -> None:
    Base.metadata.create_all(runtime.engine)
    with runtime.engine.begin() as connection:
        connection.execute(text("SELECT 1"))
