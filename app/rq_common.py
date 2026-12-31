"""Reglas compartidas del módulo RQ: usuarios, estados, cantidades, bitácora y configuración."""
from datetime import date, datetime, timezone
import json
import math
import re
import unicodedata
from pathlib import Path

from fastapi import HTTPException, Request
import os

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import models
from . import rq_models as m

# Carpeta de archivos del módulo RQ. RQ_UPLOADS_DIR la cambia (las pruebas usan una carpeta temporal).
UPLOADS = Path(os.environ.get("RQ_UPLOADS_DIR") or Path(__file__).resolve().parent.parent / "rq_uploads")
EPS = 1e-6

PRIORITIES = ("CRITICA", "ALTA", "NORMAL", "BAJA")
PRIORITY_RANK = {name: index for index, name in enumerate(PRIORITIES)}

# Orden del flujo principal: el estado consolidado del RQ es la etapa menos avanzada de sus operaciones activas.
STAGE_ORDER = (
    "EMITIDO", "EN_PICKING", "PICKING_PAUSADO", "PICKING_FINALIZADO", "EN_PACKING", "PACKING_PAUSADO",
    "EMBALADO", "DESPACHO_PROGRAMADO", "EN_RUTA", "ENTREGADO", "OBSERVADO", "CERRADO", "ANULADO",
)
STATUS_LABELS = {
    "EMITIDO": "Emitido", "EN_PICKING": "En picking", "PICKING_PAUSADO": "Picking pausado",
    "PICKING_FINALIZADO": "Picking finalizado", "EN_PACKING": "En packing", "PACKING_PAUSADO": "Packing pausado",
    "EMBALADO": "Embalado", "DESPACHO_PROGRAMADO": "Despacho programado", "EN_RUTA": "En ruta",
    "ENTREGADO": "Entregado", "OBSERVADO": "Observado", "CERRADO": "Cerrado", "ANULADO": "Anulado",
}

INCIDENT_CODES = {
    "INC-001": "Sin stock físico.",
    "INC-002": "Diferencia de inventario.",
    "INC-003": "Producto no ubicado.",
    "INC-004": "Producto deteriorado.",
    "INC-005": "Producto vencido.",
    "INC-006": "Producto bloqueado.",
    "INC-007": "Error documentario.",
    "INC-008": "Unidad de medida incorrecta.",
    "INC-009": "Producto sin ubicación registrada.",
    "INC-010": "Otros (detalle obligatorio).",
    "INC-011": "Diferencia en recepción.",
}
PAUSE_REASONS = (
    "PROBLEMAS DEL SISTEMA", "EQUIPOS", "BÚSQUEDA DE PRODUCTOS", "FALTA DE DISPONIBILIDAD",
    "ATENCIÓN PRIORITARIA", "REFRIGERIO", "OTROS",
)
PACKAGE_TYPES = ("CAJA", "SACO", "PALLET", "MIXTO", "OTRO")
# Unidades que no admiten decimales.
INTEGER_UNITS = {"UND", "UNID", "UNIDAD", "PAR", "PZA", "PIEZA", "CJA", "CAJA", "JGO", "JUEGO", "KIT", "BOL",
                 "BOLSA", "PQT", "PAQUETE", "ROL", "ROLLO", "SET", "BLS", "DOC", "CIENTO", "MILLAR", "PLG"}

DEFAULT_SETTINGS = {
    # Horas de atención (registro → entrega) por prioridad.
    "sla_hours": {"CRITICA": 4, "ALTA": 12, "NORMAL": 48, "BAJA": 96},
    # Horas máximas en cola antes de alertar, por prioridad.
    "queue_alert_hours": {"CRITICA": 0.5, "ALTA": 2, "NORMAL": 8, "BAJA": 24},
    "picking_max_minutes": 60,
    "packing_max_minutes": 45,
    "backlog_capacity": 50,
    # Meta diaria de RQ preparados (packing finalizado). 0 = promedio real de los últimos 30 días.
    "daily_target_packed": 0,
    "workday_start_hour": 8,
    "workday_end_hour": 18,
    "partial_requires_authorization": True,
    "packing_evidence_required": False,
    "package_content_required": False,
    "operators_can_reprint": False,
    "operators_can_schedule": True,
    "supervisors_can_annul": False,
    "auto_close_on_full_delivery": False,
    "label_width_mm": 100,
    "label_height_mm": 70,
    "label_printer": "Navegador (PDF)",
    "operating_days": [0, 1, 2, 3, 4, 5],  # lunes a sábado
}


def now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def iso(value: datetime | None) -> str | None:
    value = as_utc(value)
    return value.isoformat() if value else None


def seconds_between(start, end) -> float | None:
    start, end = as_utc(start), as_utc(end)
    if not start or not end:
        return None
    return max(0.0, (end - start).total_seconds())


def loads(value, default):
    try:
        parsed = json.loads(value or "")
        return parsed if parsed is not None else default
    except (TypeError, json.JSONDecodeError):
        return default


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def norm_text(value) -> str:
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip()


def norm_key(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", text)


def cell_text(value) -> str:
    """Texto de una celda o campo conservando ceros iniciales cuando vienen como texto."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "SI" if value else "NO"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    return norm_text(value)


def parse_date(value) -> str:
    """Normaliza fechas a AAAA-MM-DD; acepta DD/MM/AAAA. Devuelve '' si no hay fecha y lanza ValueError si es inválida."""
    if value in (None, ""):
        return ""
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    text = norm_text(value)
    for pattern in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], pattern).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"Fecha no válida: {text}")


def unit_decimals(unit: str) -> int:
    return 0 if norm_text(unit).upper() in INTEGER_UNITS else 3


def check_qty(value, unit: str, label: str, *, allow_zero=False) -> float:
    try:
        qty = float(value)
    except (TypeError, ValueError):
        raise HTTPException(422, f"{label}: ingresa una cantidad numérica.")
    if not math.isfinite(qty) or qty < 0 or (qty == 0 and not allow_zero):
        raise HTTPException(422, f"{label}: la cantidad debe ser {'cero o ' if allow_zero else ''}mayor que cero.")
    decimals = unit_decimals(unit)
    if abs(round(qty, decimals) - qty) > EPS:
        raise HTTPException(422, f"{label}: la unidad {unit} admite {decimals} decimales." if decimals else
                            f"{label}: la unidad {unit} solo admite cantidades enteras.")
    return round(qty, decimals)


def qty_round(value: float) -> float:
    return round(float(value or 0), 3)


def doc_key(doc_type: str, series: str, number: str) -> str:
    """Clave documentaria estable: tipo|serie|correlativo sin ceros a la izquierda (la serie conserva su forma)."""
    clean_number = norm_text(number).upper().lstrip("0") or "0"
    return f"{norm_text(doc_type).upper()}|{norm_text(series).upper()}|{clean_number}"


def doc_label(rq: m.Rq) -> str:
    if rq.doc_type == "NT":
        return f"NT {rq.nt_number or rq.doc_number}"
    if rq.doc_type == "MRP":
        return f"MRP {rq.related_documents} · {rq.doc_number}"
    return f"GR {rq.doc_series}-{rq.doc_number}".replace(" -", " ")


# ---------------------------------------------------------------- usuarios y permisos

def current_user(request: Request) -> models.User:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "Inicia sesión para continuar.")
    return user


def is_admin(user: models.User) -> bool:
    return user.role == "ADMIN"


def is_supervisor(user: models.User) -> bool:
    return user.role in ("ADMIN", "SUPERVISOR")


def role_label(user: models.User) -> str:
    return {"ADMIN": "Administrador", "SUPERVISOR": "Supervisor"}.get(user.role, "Operario")


def require_supervisor(user: models.User, action: str):
    if not is_supervisor(user):
        raise HTTPException(403, f"Solo un supervisor o administrador puede {action}.")


def actor(user: models.User) -> str:
    return user.display_name or user.username


# ---------------------------------------------------------------- configuración

def get_settings(db: Session) -> dict:
    values = dict(DEFAULT_SETTINGS)
    for row in db.scalars(select(m.RqSetting)):
        if row.key in DEFAULT_SETTINGS:
            values[row.key] = loads(row.value_json, DEFAULT_SETTINGS[row.key])
    return values


def can(user: models.User, settings: dict, action: str) -> bool:
    if is_admin(user):
        return True
    if action == "reprint":
        return is_supervisor(user) or bool(settings["operators_can_reprint"])
    if action == "schedule":
        return is_supervisor(user) or bool(settings["operators_can_schedule"])
    if action == "annul":
        return user.role == "SUPERVISOR" and bool(settings["supervisors_can_annul"])
    if action in ("priority", "authorize_partial", "reopen", "reassign", "annul_pending", "partial_departure"):
        return is_supervisor(user)
    if action == "configure":
        return False
    return True


def begin_write(db: Session):
    # SQLite ignora FOR UPDATE: reserva la transacción de escritura antes de leer.
    if db.get_bind().dialect.name == "sqlite":
        connection = db.connection()
        if not connection.connection.dbapi_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")


def lock_rq(db: Session, rq_id: int) -> m.Rq:
    begin_write(db)
    rq = db.scalar(select(m.Rq).where(m.Rq.id == rq_id).with_for_update())
    if rq is None:
        raise HTTPException(404, "El RQ no existe.")
    return rq


def ensure_open(rq: m.Rq):
    if rq.status in ("ANULADO", "CERRADO"):
        raise HTTPException(409, f"{rq.number} está {STATUS_LABELS[rq.status].lower()}: no admite cambios.")


def log(db: Session, rq_id, event: str, user: models.User | None, *, entity="RQ", entity_id=None,
        from_status="", to_status="", details="", at: datetime | None = None):
    db.add(m.RqEvent(
        rq_id=rq_id, entity=entity, entity_id=entity_id, event=event, from_status=from_status or "",
        to_status=to_status or "", details=details or "", user_name=actor(user) if user else "SISTEMA",
        user_id=user.id if user else None, created_at=at or now(),
    ))


# ---------------------------------------------------------------- estado consolidado

def operation_stage(db: Session, picking: m.RqPicking) -> str | None:
    """Etapa de una operación (picking → packing → bultos → programación). None si ya no está activa."""
    if picking.status in ("EN_PICKING", "PICKING_PAUSADO"):
        return picking.status
    if picking.status in ("OBSERVADO", "REABIERTO"):
        return None
    packing = db.scalar(select(m.RqPacking).where(m.RqPacking.picking_id == picking.id))
    if packing is None:
        return "PICKING_FINALIZADO"
    if packing.status in ("EN_PACKING", "PACKING_PAUSADO"):
        return packing.status
    packages = db.scalars(select(m.RqPackage).where(
        m.RqPackage.packing_id == packing.id, m.RqPackage.status != "INVALIDADO")).all()
    if any(package.schedule_id is None and package.status == "VIGENTE" for package in packages):
        return "EMBALADO"
    items = db.scalars(select(m.RqScheduleItem).where(
        m.RqScheduleItem.packing_id == packing.id, m.RqScheduleItem.status != "RETIRADO")).all()
    if any(item.status == "PROGRAMADO" for item in items):
        return "DESPACHO_PROGRAMADO"
    if any(item.status == "EN_RUTA" for item in items):
        return "EN_RUTA"
    return None


def refresh_rq(db: Session, rq: m.Rq, user: models.User | None, *, reason=""):
    """Recalcula condición de atención y estado consolidado; registra la transición si cambia."""
    db.flush()
    lines = db.scalars(select(m.RqLine).where(m.RqLine.rq_id == rq.id)).all()
    requested = sum(line.requested_qty for line in lines)
    prepared = sum(line.prepared_qty for line in lines)
    annulled = sum(line.annulled_qty for line in lines)
    if prepared <= EPS:
        attention = "SALDO_ANULADO" if annulled >= requested - EPS and annulled > 0 else "SIN_ATENDER"
    elif all(line.prepared_qty >= line.requested_qty - EPS for line in lines):
        attention = "COMPLETA"
    elif all(line.prepared_qty + line.annulled_qty >= line.requested_qty - EPS for line in lines):
        attention = "SALDO_ANULADO"
    else:
        attention = "PARCIAL"
    rq.attention = attention
    if rq.status in ("ANULADO", "CERRADO"):
        return
    pickings = db.scalars(select(m.RqPicking).where(m.RqPicking.rq_id == rq.id)).all()
    stages = [stage for stage in (operation_stage(db, picking) for picking in pickings) if stage]
    open_pendings = db.scalar(select(func.count()).select_from(m.RqPending).where(
        m.RqPending.rq_id == rq.id, m.RqPending.status.in_(("ABIERTO", "EN_PREPARACION")))) or 0
    observed_delivery = db.scalar(select(func.count()).select_from(m.RqDelivery).where(
        m.RqDelivery.rq_id == rq.id, m.RqDelivery.status == "OBSERVADA")) or 0
    delivered_any = any(line.delivered_qty > EPS for line in lines)
    if stages:
        status = min(stages, key=STAGE_ORDER.index)
    elif not pickings:
        status = "EMITIDO"
    elif not delivered_any:
        status = "OBSERVADO" if open_pendings or prepared <= EPS else "EMITIDO"
    elif observed_delivery and open_pendings:
        status = "OBSERVADO"
    else:
        status = "ENTREGADO"
    if status != rq.status:
        log(db, rq.id, "CAMBIO_ESTADO", user, from_status=rq.status, to_status=status, details=reason)
        rq.status = status
    if status == "ENTREGADO" and get_settings(db)["auto_close_on_full_delivery"] and closable(db, rq)[0]:
        close_rq(db, rq, user, "Cierre automático por entrega completa.")


def closable(db: Session, rq: m.Rq) -> tuple[bool, str]:
    lines = db.scalars(select(m.RqLine).where(m.RqLine.rq_id == rq.id)).all()
    if any(line.delivered_qty + line.annulled_qty < line.requested_qty - EPS for line in lines):
        return False, "Hay saldos sin entregar ni anular formalmente."
    open_pendings = db.scalar(select(func.count()).select_from(m.RqPending).where(
        m.RqPending.rq_id == rq.id, m.RqPending.status.in_(("ABIERTO", "EN_PREPARACION")))) or 0
    if open_pendings:
        return False, "Hay pendientes abiertos o en preparación."
    pickings = db.scalars(select(m.RqPicking).where(m.RqPicking.rq_id == rq.id)).all()
    if any(operation_stage(db, picking) for picking in pickings):
        return False, "Hay operaciones en curso."
    return True, ""


def close_rq(db: Session, rq: m.Rq, user, reason: str):
    lines = db.scalars(select(m.RqLine).where(m.RqLine.rq_id == rq.id)).all()
    rq.close_kind = "ADMINISTRATIVO" if any(line.annulled_qty > EPS for line in lines) else "ENTREGA_COMPLETA"
    log(db, rq.id, "CIERRE", user, from_status=rq.status, to_status="CERRADO", details=reason)
    rq.status = "CERRADO"
    rq.closed_at = now()


def next_pending_code(db: Session, rq: m.Rq) -> str:
    codes = db.scalars(select(m.RqPending.code).where(m.RqPending.rq_id == rq.id)).all()
    used = [int(match.group(1)) for code in codes if (match := re.search(r"-P(\d+)$", code or ""))]
    return f"{rq.number}-P{(max(used) if used else 0) + 1:02d}"


def pause_seconds(db: Session, stage: str, operation_id: int, until: datetime | None = None) -> float:
    """Segundos en pausa de una operación, incluida la pausa en curso."""
    total = 0.0
    for pause in db.scalars(select(m.RqPause).where(m.RqPause.stage == stage, m.RqPause.operation_id == operation_id)):
        total += seconds_between(pause.started_at, pause.ended_at or until or now()) or 0
    return total


def open_pause(db: Session, stage: str, operation_id: int) -> m.RqPause | None:
    return db.scalar(select(m.RqPause).where(
        m.RqPause.stage == stage, m.RqPause.operation_id == operation_id, m.RqPause.ended_at.is_(None)))
