"""Mueve las fotos de catálogo guardadas dentro de la base (product_photos.image) a archivos.

Por defecto solo informa cuántas fotos y cuántos MB faltan mover; no cambia nada.

    python -m app.migrate_product_photos            # informe
    python -m app.migrate_product_photos --apply    # mueve las fotos
    python -m app.migrate_product_photos --apply --optimize   # y además devuelve el espacio al disco (MySQL)

En Docker:  docker compose exec api python -m app.migrate_product_photos --apply

Se puede ejecutar con la API en marcha y repetir sin riesgo: cada foto se mueve en su propia transacción
(archivo escrito y verificado → fila actualizada → confirmación) y las ya movidas se saltan.
"""
import argparse
import sys

from sqlalchemy import func, inspect, select

from .database import SessionLocal, engine
from .file_storage import product_photo_storage
from . import models

Photo = models.ProductPhoto
PENDING = Photo.stored_path.is_(None) | (Photo.stored_path == "")


def ensure_stored_path_column():
    if "stored_path" not in {column["name"] for column in inspect(engine).get_columns("product_photos")}:
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE product_photos ADD COLUMN stored_path VARCHAR(255)")


def report(db):
    count, size = db.execute(select(func.count(Photo.id), func.coalesce(func.sum(func.length(Photo.image)), 0))
                             .where(PENDING)).one()
    moved = db.scalar(select(func.count(Photo.id)).where(~PENDING))
    print(f"Fotos ya en archivos: {moved}. Pendientes en la base: {count} ({size / 1024 / 1024:.1f} MB).")
    return count


def migrate(storage):
    moved = failed = 0
    with SessionLocal() as db:
        ids = db.scalars(select(Photo.id).where(PENDING).order_by(Photo.id)).all()
    for photo_id in ids:
        with SessionLocal() as db:
            photo = db.get(Photo, photo_id, with_for_update=True)
            if photo is None or photo.stored_path:
                continue  # borrada o movida mientras tanto
            image = db.scalar(select(Photo.image).where(Photo.id == photo_id))
            if not image:
                print(f"  foto {photo_id}: sin contenido en la base, se deja igual", file=sys.stderr)
                failed += 1
                continue
            key = storage.save(image, "jpg")
            try:
                if (storage.root / key).read_bytes() != image:
                    raise OSError("el archivo escrito no coincide con la foto")
                photo.stored_path = key
                photo.image = b""
                db.commit()
            except Exception as exc:
                db.rollback()
                storage.delete(key)
                print(f"  foto {photo_id}: no se movió ({exc})", file=sys.stderr)
                failed += 1
                continue
            moved += 1
            if moved % 200 == 0:
                print(f"  {moved} de {len(ids)} movidas…")
    print(f"Movidas: {moved}. Con problemas: {failed}.")
    return failed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="mover las fotos (sin esto solo informa)")
    parser.add_argument("--optimize", action="store_true",
                        help="al terminar, OPTIMIZE TABLE para que MySQL libere el espacio en disco")
    args = parser.parse_args(argv)
    storage = product_photo_storage()
    print(f"Carpeta de fotos: {storage.root}")
    ensure_stored_path_column()
    with SessionLocal() as db:
        count = report(db)
    if not args.apply:
        if count:
            print("Nada cambió. Ejecuta con --apply para mover las fotos.")
        return 0
    failed = migrate(storage) if count else 0
    if args.optimize and engine.dialect.name == "mysql":
        print("Liberando espacio (OPTIMIZE TABLE product_photos)…")
        with engine.connect() as conn:
            conn.exec_driver_sql("OPTIMIZE TABLE product_photos").all()
    with SessionLocal() as db:
        report(db)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
