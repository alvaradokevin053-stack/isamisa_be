import argparse
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Migra una base SQLite completa a MySQL/MariaDB."
    )
    parser.add_argument(
        "--source",
        default=str(Path(__file__).resolve().parents[1] / "gi_isamisa.db"),
    )
    parser.add_argument("--target", default=os.getenv("MYSQL_DATABASE_URL", ""))
    parser.add_argument("--clean", action="store_true")
    args = parser.parse_args()

    if not args.target:
        raise SystemExit("Indica --target o configura MYSQL_DATABASE_URL.")

    source_engine = create_engine(
        f"sqlite:///{args.source}",
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )
    target_engine = create_engine(
        args.target,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
        pool_recycle=3600,
    )

    from app.database import Base
    from app import models  # noqa: F401

    Base.metadata.create_all(bind=target_engine)

    if target_engine.dialect.name == "mysql":
        with target_engine.begin() as target:
            target.execute(text("ALTER TABLE products MODIFY description TEXT NOT NULL"))
            target.execute(text("ALTER TABLE stock_lines MODIFY description TEXT NOT NULL"))
            target.execute(text("ALTER TABLE audit_lines MODIFY snapshot_description TEXT NOT NULL"))

    with source_engine.connect() as source, target_engine.begin() as target:
        if args.clean:
            for table in reversed(Base.metadata.sorted_tables):
                target.execute(table.delete())

        transferred = 0
        for table in Base.metadata.sorted_tables:
            rows = source.execute(table.select()).mappings().all()
            if not rows:
                continue
            target.execute(table.insert(), [dict(row) for row in rows])
            transferred += len(rows)

    source_engine.dispose()
    target_engine.dispose()
    print(f"Migracion completada: {transferred} registros transferidos.")


if __name__ == "__main__":
    main()
