"""SQLAlchemy 2.x PostgreSQL engine, session factory, and schema initialization."""

from collections.abc import Generator
import os

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

load_dotenv()


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy ORM models."""


def normalize_database_url(raw_url: str) -> str:
    """Validate and normalize a PostgreSQL URL (accepting postgres:// or postgresql://)."""
    url = raw_url.strip()
    if not url:
        raise RuntimeError(
            "Missing required environment variable: DATABASE_URL. "
            "Copy .env.example to .env and set your Neon PostgreSQL connection string."
        )
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://") or url.startswith("postgresql+"):
        return url
    raise ValueError(
        "Unsupported DATABASE_URL scheme. Only PostgreSQL URLs starting with "
        "'postgresql://' or 'postgres://' are supported."
    )


DATABASE_URL = normalize_database_url(os.getenv("DATABASE_URL", ""))

# pool_pre_ping=True and pool_recycle=300 handle Neon idle connection closures cleanly.
engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=300)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
)


def get_db() -> Generator[Session, None, None]:
    """Yield a database session and ensure it is closed after the request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Register all ORM models and create missing database tables."""
    import app.models  # noqa: F401 - ensure models are registered on Base.metadata

    Base.metadata.create_all(bind=engine)
