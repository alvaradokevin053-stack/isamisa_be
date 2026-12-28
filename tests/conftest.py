"""Configuración común de las pruebas: los archivos del módulo RQ y las fotos de catálogo van a carpetas
temporales, no a rq_uploads/ ni a product_photos/."""
import os
import tempfile

_rq_uploads = tempfile.TemporaryDirectory(prefix="gi_isamisa_rq_uploads_")
os.environ.setdefault("RQ_UPLOADS_DIR", _rq_uploads.name)
_product_photos = tempfile.TemporaryDirectory(prefix="gi_isamisa_product_photos_")
os.environ.setdefault("PRODUCT_PHOTOS_DIR", _product_photos.name)
