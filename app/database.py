import ssl

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from .config import settings

is_sqlite = settings.database_url.startswith("sqlite")
if settings.production:
    if make_url(settings.database_url).drivername != "mysql+pymysql":
        raise RuntimeError("Producción requiere DATABASE_URL con mysql+pymysql.")
    if not settings.auth_cookie_secure:
        raise RuntimeError("Producción requiere AUTH_COOKIE_SECURE=true.")

connect_args = {"check_same_thread": False} if is_sqlite else {}
if not is_sqlite and settings.database_ssl:
    connect_args["ssl"] = ssl.create_default_context() if settings.production else {"check_hostname": False}
engine_kwargs = {
    "connect_args": connect_args,
    "pool_pre_ping": True,
}
if not is_sqlite:
    engine_kwargs.update({
        "pool_size": settings.database_pool_size,
        "max_overflow": settings.database_max_overflow,
        "pool_recycle": settings.database_pool_recycle,
    })
engine = create_engine(settings.database_url, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

class Base(DeclarativeBase):
    pass

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
