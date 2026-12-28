"""Archivos binarios de la app (fotos de catálogo) fuera de la base de datos.

La base guarda solo la clave del archivo (p. ej. ``ab/ab12…ef.jpg``), nunca los bytes ni una URL completa: así el
backend de almacenamiento se puede cambiar (disco local hoy, OVH Object Storage o S3 después) sin reescribir filas.
Para pasar a un bucket basta otra clase con los mismos métodos (``save``, ``delete``, ``response``) cuyo ``response``
redirija a una URL firmada, y copiar los archivos con la misma clave como nombre de objeto.
"""
import logging
import os
import re
import uuid
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse

logger = logging.getLogger(__name__)

# Clave = 2 primeros caracteres del nombre como carpeta (evita miles de archivos en un solo directorio) + nombre.
KEY_PATTERN = re.compile(r"^[0-9a-f]{2}/[0-9a-f]{32}\.[a-z0-9]{1,5}$")


class LocalFileStorage:
    def __init__(self, root: Path):
        self.root = root

    def _path(self, key: str) -> Path:
        if not KEY_PATTERN.fullmatch(key or ""):
            raise HTTPException(404, "Archivo no encontrado.")
        return self.root / key

    def save(self, data: bytes, extension: str) -> str:
        name = uuid.uuid4().hex
        key = f"{name[:2]}/{name}.{extension}"
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        # Se escribe aparte y se renombra: nunca queda un archivo a medias con el nombre definitivo.
        partial = path.with_name(f".{path.name}.part")
        try:
            partial.write_bytes(data)
            os.replace(partial, path)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return key

    def delete(self, key: str | None) -> None:
        if not key:
            return
        try:
            self._path(key).unlink(missing_ok=True)
        except (HTTPException, OSError):
            # La fila ya no existe: un archivo huérfano no debe romper la operación del usuario.
            logger.warning("No se pudo borrar el archivo %s", key, exc_info=True)

    def response(self, key: str, media_type: str, headers: dict | None = None):
        path = self._path(key)
        if not path.is_file():
            raise HTTPException(404, "Archivo no encontrado.")
        return FileResponse(path, media_type=media_type, headers=headers)


def product_photo_storage() -> LocalFileStorage:
    from .config import settings
    default = Path(__file__).resolve().parent.parent / "product_photos"
    return LocalFileStorage(Path(settings.product_photos_dir) if settings.product_photos_dir else default)
