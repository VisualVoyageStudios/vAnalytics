import os
import re
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

_RAW = os.getenv("DATABASE_URL", "sqlite:///./voyager.db").strip()


def normalise_database_url(url: str) -> str:
    """Accept whatever the provider hands out and return a URL SQLAlchemy can use with psycopg2:
       postgres://…, postgresql://…, postgresql+psycopg://…  and Neon's copy-button form  psql 'postgresql://…'"""
    url = url.strip()
    m = re.match(r"""^psql\s+['"]?(.+?)['"]?$""", url)      # psql '…'
    if m:
        url = m.group(1)
    url = url.strip("'\"")
    for prefix in ("postgresql+psycopg2://", "postgresql+psycopg://", "postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


def mask(url: str) -> str:
    return re.sub(r"(://[^:/@]+:)[^@]+@", r"\1****@", url)


DATABASE_URL = normalise_database_url(_RAW)
IS_POSTGRES  = DATABASE_URL.startswith("postgresql")

if IS_POSTGRES:
    # Neon suspends idle databases and drops their connections. Without these settings the first request after
    # a quiet spell fails with "SSL connection has been closed unexpectedly".
    if "sslmode=" not in DATABASE_URL:
        DATABASE_URL += ("&" if "?" in DATABASE_URL else "?") + "sslmode=require"
    engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,       # test a connection before using it, replace it if dead
        pool_recycle=240,         # retire connections older than 4 min (Neon idles out at ~5)
        pool_size=5,
        max_overflow=5,
        pool_timeout=30,
    )
else:
    engine = create_engine(DATABASE_URL)

print(f"DB: {mask(DATABASE_URL)}", flush=True)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()