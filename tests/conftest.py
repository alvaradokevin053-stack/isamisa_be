"""Configuración común de las pruebas: los archivos del módulo RQ van a una carpeta temporal, no a rq_uploads/."""
import os
import tempfile

_rq_uploads = tempfile.TemporaryDirectory(prefix="gi_isamisa_rq_uploads_")
os.environ.setdefault("RQ_UPLOADS_DIR", _rq_uploads.name)
