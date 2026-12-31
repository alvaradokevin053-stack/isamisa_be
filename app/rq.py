"""API del módulo RQ (Recepciones: gestión integral de requerimientos).

Flujo: REGISTRO → EMITIDO → EN PICKING → PICKING FINALIZADO → EN PACKING → EMBALADO → DESPACHO PROGRAMADO
→ EN RUTA → ENTREGADO → CERRADO. Las diferencias de picking generan pendientes vinculados al RQ base.
Cada transición valida permisos y estado en el servidor, con bloqueo de fila para evitar procesamiento concurrente.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import mimetypes
import re
import secrets

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import distinct, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import models
from . import rq_models as m
from . import mrp_core, mrp_rq_link as mrp
from .database import get_db
from .rq_common import (
    EPS, INCIDENT_CODES, PACKAGE_TYPES, PAUSE_REASONS, PRIORITIES, PRIORITY_RANK, STATUS_LABELS, UPLOADS,
    actor, as_utc, begin_write, can, doc_key, parse_date, check_qty, close_rq, closable, current_user, doc_label, dumps,
    ensure_open, get_settings, is_admin, is_supervisor, iso, loads, lock_rq, log, next_pending_code, norm_text,
    now, open_pause, pause_seconds, qty_round, refresh_rq, require_supervisor, role_label, seconds_between,
    unit_decimals, DEFAULT_SETTINGS,
)
from .rq_register import create_rq, evaluate_workbook, find_existing, link_document, parse_qr, store_upload, validate_document
from .security import serialize_permissions
from .stock import available_stock_lines, current_stock_base

router = APIRouter(prefix="/api/rq")
QR_PREFIX = "ISAMISA-RQB:"
EVIDENCE_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
MAX_EVIDENCE_BYTES = 8 * 1024 * 1024
ACTIVE_PICKING = ("EN_PICKING", "PICKING_PAUSADO")
UNDISPATCHED_RQ = ("EN_PICKING", "PICKING_PAUSADO", "PICKING_FINALIZADO", "EN_PACKING", "PACKING_PAUSADO",
                   "EMBALADO", "DESPACHO_PROGRAMADO")


# ================================================================ esquemas

class ReasonIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class PriorityIn(ReasonIn):
    priority: str


class RankIn(ReasonIn):
    rank: int | None = Field(default=None, ge=1, le=9999)


class ScanIn(BaseModel):
    raw: str = Field(min_length=1, max_length=4000)


class LocationIn(BaseModel):
    location_code: str = ""
    lot: str = ""
    expiry: str = ""
    qty: float = 0


class PickingLineIn(BaseModel):
    id: int
    prepared_qty: float | None = None
    conform: bool = False
    reason_code: str = ""
    observation: str = ""
    locations: list[LocationIn] | None = None


class PickingSaveIn(BaseModel):
    lines: list[PickingLineIn]


class PauseIn(BaseModel):
    reason: str
    detail: str = ""


class AssignIn(ReasonIn):
    user_id: int


class IncidentIn(BaseModel):
    rq_id: int
    rq_line_id: int | None = None
    stage: str = "PICKING"
    operation_id: int | None = None
    code: str
    detail: str = ""


class PackageContentIn(BaseModel):
    rq_line_id: int
    qty: float


class PackageIn(BaseModel):
    seq: int
    weight: float | None = None
    contents: list[PackageContentIn] = []


class PackingSaveIn(BaseModel):
    packages_count: int = Field(ge=0, le=500)
    gross_weight: float | None = None
    package_type: str = ""
    temp_location: str = ""
    observations: str = ""
    packages: list[PackageIn] | None = None


class PrintIn(BaseModel):
    label_ids: list[int] = Field(min_length=1)
    kind: str = "IMPRESION"
    reason: str = ""


class RegularizeIn(BaseModel):
    pending_ids: list[int] = Field(min_length=1)


class PendingPatchIn(BaseModel):
    responsible: str = ""
    estimated_date: str = ""


class ScheduleIn(BaseModel):
    packing_ids: list[int] = Field(min_length=1)
    scheduled_departure: datetime
    estimated_delivery: str = ""
    modality: str = "PROPIO"
    vehicle: str = ""
    driver: str = ""
    carrier: str = ""
    observations: str = ""


class RescheduleIn(ReasonIn):
    scheduled_departure: datetime
    estimated_delivery: str = ""
    vehicle: str | None = None
    driver: str | None = None


class LoadScanIn(BaseModel):
    code: str = Field(min_length=1, max_length=300)


class DepartIn(BaseModel):
    partial_reason: str = ""


class DeliveryLineIn(BaseModel):
    rq_line_id: int
    received_qty: float


class DeliveryIn(BaseModel):
    receiver: str = Field(min_length=2, max_length=120)
    packages_received: int = Field(ge=0)
    lines: list[DeliveryLineIn]
    observations: str = ""


class SettingsIn(BaseModel):
    values: dict


# ================================================================ serialización

def _places(db: Session):
    return ({w.id: w for w in db.scalars(select(models.Warehouse))},
            {s.id: s for s in db.scalars(select(models.Subwarehouse))})


def place(rq: m.Rq, which: str, whs: dict, subs: dict) -> dict:
    snap = loads(rq.origin_json if which == "origin" else rq.dest_json, {})
    wid = rq.origin_warehouse_id if which == "origin" else rq.dest_warehouse_id
    sid = rq.origin_subwarehouse_id if which == "origin" else rq.dest_subwarehouse_id
    warehouse, sub = whs.get(wid), subs.get(sid)
    name = snap.get("warehouse_name") or (warehouse.name if warehouse else "")
    sub_name = snap.get("subwarehouse_name") or (sub.name if sub else "")
    return {**snap, "warehouse_id": wid, "subwarehouse_id": sid,
            "warehouse_code": snap.get("warehouse_code") or (warehouse.code if warehouse else ""),
            "warehouse_name": name, "subwarehouse_name": sub_name,
            "subwarehouse_code": snap.get("subwarehouse_code") or (sub.code if sub else ""),
            "label": f"{name}{' · ' + sub_name if sub_name else ''}",
            # Valor actual del maestro, para distinguirlo de la copia documentaria.
            "master_name": warehouse.name if warehouse else "", "master_sub_name": sub.name if sub else ""}


def summarize(db: Session, rqs: list[m.Rq]) -> list[dict]:
    if not rqs:
        return []
    ids = [rq.id for rq in rqs]
    whs, subs = _places(db)
    stats = {row.rq_id: row for row in db.execute(select(
        m.RqLine.rq_id, func.count().label("lines"), func.count(distinct(m.RqLine.code)).label("skus"),
        func.sum(m.RqLine.requested_qty).label("requested"), func.sum(m.RqLine.prepared_qty).label("prepared"),
        func.sum(m.RqLine.delivered_qty).label("delivered"),
    ).where(m.RqLine.rq_id.in_(ids)).group_by(m.RqLine.rq_id))}
    pickings = defaultdict(list)
    for picking in db.scalars(select(m.RqPicking).where(m.RqPicking.rq_id.in_(ids)).order_by(m.RqPicking.id)):
        pickings[picking.rq_id].append(picking)
    packings = defaultdict(list)
    for packing in db.scalars(select(m.RqPacking).where(m.RqPacking.rq_id.in_(ids)).order_by(m.RqPacking.id)):
        packings[packing.rq_id].append(packing)
    pendings = dict(db.execute(select(m.RqPending.rq_id, func.count()).where(
        m.RqPending.rq_id.in_(ids), m.RqPending.status.in_(("ABIERTO", "EN_PREPARACION"))).group_by(m.RqPending.rq_id)).all())
    packages = dict(db.execute(select(m.RqPackage.rq_id, func.count()).where(
        m.RqPackage.rq_id.in_(ids), m.RqPackage.status != "INVALIDADO").group_by(m.RqPackage.rq_id)).all())
    incidents = dict(db.execute(select(m.RqIncident.rq_id, func.count()).where(
        m.RqIncident.rq_id.in_(ids)).group_by(m.RqIncident.rq_id)).all())
    requests = mrp.references(db, ids)
    current = now()
    result = []
    for rq in rqs:
        stat = stats.get(rq.id)
        ops = pickings.get(rq.id, [])
        first = ops[0] if ops else None
        last = ops[-1] if ops else None
        packs = packings.get(rq.id, [])
        last_pack = packs[-1] if packs else None
        weight = sum(pack.gross_weight or 0 for pack in packs if pack.status == "FINALIZADO")
        result.append({
            "id": rq.id, "number": rq.number, "doc_type": rq.doc_type, "doc_label": doc_label(rq),
            "gr_number": rq.gr_number, "nt_number": rq.nt_number, "doc_series": rq.doc_series, "doc_number": rq.doc_number,
            "issue_date": rq.issue_date, "created_at": iso(rq.created_at), "created_by": rq.created_by,
            "origin": place(rq, "origin", whs, subs), "dest": place(rq, "dest", whs, subs),
            "priority": rq.priority, "required_date": rq.required_date, "status": rq.status,
            "status_label": STATUS_LABELS.get(rq.status, rq.status), "attention": rq.attention,
            "source": rq.source, "mrp": requests.get(rq.id), "queue_rank": rq.queue_rank, "requester_area": rq.requester_area,
            "requester_user": rq.requester_user, "observations": rq.observations,
            "lines": stat.lines if stat else 0, "skus": stat.skus if stat else 0,
            "requested_qty": qty_round(stat.requested if stat else 0), "prepared_qty": qty_round(stat.prepared if stat else 0),
            "delivered_qty": qty_round(stat.delivered if stat else 0),
            "queue_seconds": seconds_between(rq.created_at, first.started_at if first else current) if rq.status != "ANULADO" else None,
            "picking": {"id": last.id, "status": last.status, "user": last.user_name, "user_id": last.user_id,
                        "started_at": iso(last.started_at), "op_code": last.op_code,
                        "needs_authorization": bool(last.partial and not last.partial_authorized_at)} if last else None,
            "packing": {"id": last_pack.id, "status": last_pack.status, "user": last_pack.user_name,
                        "started_at": iso(last_pack.started_at)} if last_pack else None,
            "open_pendings": pendings.get(rq.id, 0), "packages": packages.get(rq.id, 0),
            "incidents": incidents.get(rq.id, 0), "weight": qty_round(weight),
            "closed_at": iso(rq.closed_at), "close_kind": rq.close_kind,
        })
    return result


def operation_times(db: Session, stage: str, operation) -> dict:
    end = operation.finished_at or now()
    elapsed = seconds_between(operation.started_at, end) or 0
    paused = operation.paused_seconds if operation.finished_at else pause_seconds(db, stage, operation.id)
    current_pause = open_pause(db, stage, operation.id)
    return {"started_at": iso(operation.started_at), "finished_at": iso(operation.finished_at),
            "elapsed_seconds": elapsed, "paused_seconds": paused, "effective_seconds": max(0, elapsed - paused),
            "paused": bool(current_pause), "pause_reason": current_pause.reason if current_pause else "",
            "pause_started_at": iso(current_pause.started_at) if current_pause else None}


def evidence_out(evidence: m.RqEvidence) -> dict:
    return {"id": evidence.id, "stage": evidence.stage, "operation_id": evidence.operation_id,
            "rq_line_id": evidence.rq_line_id, "package_id": evidence.package_id, "incident_id": evidence.incident_id,
            "filename": evidence.filename, "mime": evidence.mime, "size": evidence.size,
            "description": evidence.description, "user": evidence.user_name, "created_at": iso(evidence.created_at),
            "url": f"/api/rq/evidences/{evidence.id}/file"}


def label_payload(db: Session, rq: m.Rq, packing: m.RqPacking, package: m.RqPackage, label: m.RqLabel, whs, subs) -> dict:
    dest, origin = place(rq, "dest", whs, subs), place(rq, "origin", whs, subs)
    return {
        "label_id": label.id, "version": label.version, "status": label.status, "print_count": label.print_count,
        "qr": f"{QR_PREFIX}{label.token}", "package_id": package.id, "package_code": package.code,
        "visible_number": label.visible_number, "rq": rq.number, "gr": rq.gr_number, "nt": rq.nt_number,
        "dest_warehouse": dest["warehouse_name"], "dest_sub": dest["subwarehouse_name"], "dest_sede": dest.get("sede", ""),
        "dest_address": dest.get("address", ""), "dest_responsible": dest.get("responsible", ""),
        "dest_phone": dest.get("phone", ""), "origin_warehouse": origin["label"],
        "prepared_at": iso(packing.finished_at or packing.started_at), "weight": package.weight,
        "priority": rq.priority, "handling": packing.observations, "package_type": packing.package_type,
    }


# ================================================================ meta y configuración

@router.get("/meta")
def meta(request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    settings = get_settings(db)
    users = []
    if is_supervisor(user):
        for account in db.scalars(select(models.User).where(models.User.active.is_(True), models.User.deleted_at.is_(None))):
            if account.role == "ADMIN" or "receipts" in serialize_permissions(account.permissions_json):
                users.append({"id": account.id, "name": account.display_name, "role": account.role})
    return {
        "user": {"id": user.id, "name": actor(user), "role": user.role, "role_label": role_label(user),
                 "supervisor": is_supervisor(user), "admin": is_admin(user),
                 "can": {action: can(user, settings, action) for action in (
                     "reprint", "schedule", "annul", "priority", "authorize_partial", "reopen", "reassign",
                     "annul_pending", "partial_departure", "configure")}},
        "settings": settings, "incident_codes": INCIDENT_CODES, "pause_reasons": PAUSE_REASONS,
        "package_types": PACKAGE_TYPES, "priorities": PRIORITIES, "statuses": STATUS_LABELS, "users": users,
        "server_time": iso(now()),
    }


@router.get("/settings")
def read_settings(db: Session = Depends(get_db)):
    return get_settings(db)


@router.put("/settings")
def save_settings(payload: SettingsIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    if not is_admin(user):
        raise HTTPException(403, "Solo un administrador puede configurar SLA y parámetros.")
    previous = get_settings(db)
    changes = []
    for key, value in payload.values.items():
        if key not in DEFAULT_SETTINGS:
            raise HTTPException(422, f"Parámetro desconocido: {key}.")
        default = DEFAULT_SETTINGS[key]
        if isinstance(default, bool) and not isinstance(value, bool):
            raise HTTPException(422, f"{key} debe ser sí o no.")
        if isinstance(default, (int, float)) and not isinstance(default, bool):
            if not isinstance(value, (int, float)) or value < 0:
                raise HTTPException(422, f"{key} debe ser un número positivo.")
        if isinstance(default, dict):
            if not isinstance(value, dict) or any(not isinstance(v, (int, float)) or v <= 0 for v in value.values()):
                raise HTTPException(422, f"{key} requiere horas positivas por prioridad.")
        row = db.get(m.RqSetting, key)
        if row is None:
            row = m.RqSetting(key=key)
            db.add(row)
        row.value_json, row.updated_by, row.updated_at = dumps(value), actor(user), now()
        if previous.get(key) != value:
            changes.append(f"{key}: {previous.get(key)} → {value}")
    merged = {**previous, **payload.values}
    if not 0 <= merged["workday_start_hour"] < merged["workday_end_hour"] <= 24:
        raise HTTPException(422, "La jornada debe iniciar antes de terminar (horas entre 0 y 24).")
    if changes:
        log(db, None, "CONFIGURACION", user, entity="CONFIG", details="; ".join(changes))
    db.commit()
    return get_settings(db)


# ================================================================ registro

def _register(db: Session, payload: dict, user, source: str, raw_value="") -> dict:
    doc, errors = validate_document(db, payload)
    if errors:
        raise HTTPException(422, {"message": "El documento tiene datos observados.", "errors": errors})
    mrp.lock(db)
    existing, kind = find_existing(db, doc)
    if existing and kind == "DUPLICADO":
        raise HTTPException(409, {"message": f"El documento ya está registrado en {existing.number}.", "rq_id": existing.id,
                                  "number": existing.number})
    if existing and kind == "VINCULABLE":
        rq = db.scalar(select(m.Rq).where(m.Rq.id == existing.id).with_for_update())
        link_document(db, rq, doc, user, source, raw_value)
        db.commit()
        return {"linked": True, "rq": summarize(db, [rq])[0],
                "message": f"La GR se vinculó a {rq.number} ({f"registrado por la NT {rq.nt_number}" if rq.nt_number else "orden del MRP"}). No se creó un nuevo RQ."}
    try:
        rq = create_rq(db, doc, user, source, raw_value=raw_value)
        mrp.register(db, user, rq)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing, _ = find_existing(db, doc)
        raise HTTPException(409, {"message": f"El documento ya está registrado{f' en {existing.number}' if existing else ''}.",
                                  "rq_id": existing.id if existing else None})
    warnings = [f"Ítem {line['item']}: {line['master_mismatch']}" for line in doc["lines"] if line["master_mismatch"]]
    return {"linked": False, "rq": summarize(db, [rq])[0], "warnings": warnings,
            "message": f"{rq.number} registrado y en cola de atención."}


@router.post("", status_code=201)
def register_rq(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    user = current_user(request)
    raw = norm_text(payload.pop("raw_qr", ""))
    return _register(db, payload, user, "QR" if raw else "MANUAL", raw)


@router.post("/scan")
def scan_document(payload: ScanIn, request: Request, db: Session = Depends(get_db)):
    """Lee el QR de una GR/NT. Si trae el documento completo lo registra; si solo trae el identificador,
    busca un RQ ya registrado y, si no existe, devuelve los identificadores para completar el registro."""
    user = current_user(request)
    parsed = parse_qr(payload.raw)
    if parsed["format"] == "URL_OPACA":
        return {"found": False, "parsed": parsed, "message": (
            "El QR solo contiene un enlace de consulta (p. ej., SUNAT). Sin integración con el ERP no se puede "
            "recuperar el detalle: completa el registro manual o importa la GR por Excel.")}
    if parsed["format"] == "DESCONOCIDO":
        raise HTTPException(422, "No se reconoce el contenido del QR como una GR o NT.")
    if parsed.get("document"):
        result = _register(db, dict(parsed["document"]), user, "QR", payload.raw)
        return {"found": True, "created": not result["linked"], **result}
    probe = {"doc_type": parsed["doc_type"], "doc_series": parsed["doc_series"], "doc_number": parsed["doc_number"],
             "nt_number": parsed.get("nt_number", "")}
    probe["doc_key"] = doc_key(probe["doc_type"], probe["doc_series"], probe["doc_number"])
    existing, kind = find_existing(db, probe)
    if existing and kind == "DUPLICADO":
        return {"found": True, "duplicate": True, "rq": summarize(db, [existing])[0],
                "message": f"Documento ya registrado en {existing.number}. No se crea otro RQ."}
    return {"found": False, "parsed": parsed, "link_to": existing.number if existing else None,
            "message": "El QR solo contiene el identificador y el documento no está en la base importada. "
                       "Completa los datos del documento para registrarlo (no se infieren datos ausentes)."}


# La vista previa es temporal: el Excel va a una carpeta temporal y solo pasa a imports/ al confirmar. Previsualizar
# varias veces no acumula archivos: cada usuario tiene a lo sumo una vista previa abierta y las olvidadas se borran.
PREVIEW_FOLDER = "tmp"
PREVIEW_TTL = timedelta(hours=2)


def _remove_upload(stored_path: str):
    path = (UPLOADS / stored_path).resolve() if stored_path else None
    if path and str(path).startswith(str(UPLOADS.resolve())) and path.is_file():
        path.unlink(missing_ok=True)


def _drop_preview(db: Session, record: m.RqImport):
    """Borra una vista previa sin confirmar: su archivo temporal y su registro (no la referencia ningún RQ)."""
    _remove_upload(record.stored_path)
    db.delete(record)


def purge_previews(db: Session, *, owner: str | None = None):
    """Borra las vistas previas del usuario `owner` y las de cualquiera con más de PREVIEW_TTL, y los temporales huérfanos."""
    limit = now() - PREVIEW_TTL
    for record in db.scalars(select(m.RqImport).where(m.RqImport.status == "VISTA_PREVIA",
                                                     m.RqImport.stored_path.like(f"{PREVIEW_FOLDER}%"))):
        created = record.created_at if record.created_at.tzinfo else record.created_at.replace(tzinfo=timezone.utc)
        if record.created_by == owner or created < limit:
            _drop_preview(db, record)
    folder = UPLOADS / PREVIEW_FOLDER
    if folder.is_dir():
        known = {path.replace("\\", "/") for path in db.scalars(select(m.RqImport.stored_path).where(
            m.RqImport.stored_path.like(f"{PREVIEW_FOLDER}%")))}
        for path in folder.iterdir():
            relative = f"{PREVIEW_FOLDER}/{path.name}"
            age = now() - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            if path.is_file() and relative not in known and age > PREVIEW_TTL:
                path.unlink(missing_ok=True)


@router.post("/imports/preview")
async def import_preview(request: Request, file: UploadFile = File(...), db: Session = Depends(get_db)):
    user = current_user(request)
    if not (file.filename or "").lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(422, "Sube un archivo Excel .xlsx.")
    content = await file.read()
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(422, "El archivo supera 15 MB.")
    evaluation = evaluate_workbook(db, content)
    # Una nueva vista previa reemplaza a la anterior del mismo usuario.
    purge_previews(db, owner=actor(user))
    stored = store_upload(content, file.filename or "carga.xlsx", folder=PREVIEW_FOLDER)
    record = m.RqImport(filename=file.filename or "", stored_path=stored, total_rows=evaluation["total_rows"],
                        documents_ok=sum(1 for doc in evaluation["documents"] if not doc["errors"]),
                        documents_rejected=sum(1 for doc in evaluation["documents"] if doc["errors"]),
                        errors_json=dumps([{"document": doc["label"], **error} for doc in evaluation["documents"]
                                           for error in doc["errors"]] + evaluation["structure_errors"]),
                        created_by=actor(user))
    db.add(record)
    try:
        db.commit()
    except Exception:
        _remove_upload(stored)
        raise
    return {"import_id": record.id, "filename": record.filename, "total_rows": evaluation["total_rows"],
            "expires_at": iso(record.created_at + PREVIEW_TTL if record.created_at.tzinfo
                              else record.created_at.replace(tzinfo=timezone.utc) + PREVIEW_TTL),
            "structure_errors": evaluation["structure_errors"],
            "documents": [{key: value for key, value in doc.items() if key != "_doc"} for doc in evaluation["documents"]]}


@router.post("/imports/{import_id}/confirm")
def import_confirm(import_id: int, request: Request, payload: dict = Body(default={}), db: Session = Depends(get_db)):
    """Registra cada documento válido en su propia transacción; los observados o excluidos no se guardan."""
    user = current_user(request)
    record = db.get(m.RqImport, import_id)
    if record is None:
        raise HTTPException(404, "La carga no existe.")
    if record.status != "VISTA_PREVIA":
        raise HTTPException(409, "Esta carga ya fue confirmada o descartada.")
    excluded = set(payload.get("exclude") or [])
    preview_path = UPLOADS / record.stored_path
    if not preview_path.is_file():
        raise HTTPException(410, "La vista previa expiró. Vuelve a subir el Excel.")
    content = preview_path.read_bytes()
    evaluation = evaluate_workbook(db, content)
    created, linked, rejected = [], [], []
    for item in evaluation["documents"]:
        if item["doc_key"] in excluded:
            rejected.append({"document": item["label"], "message": "Excluido por el usuario."})
            continue
        if item["errors"]:
            rejected.append({"document": item["label"], "message": item["errors"][0]["message"]})
            continue
        doc = item["_doc"]
        try:
            mrp.lock(db)
            existing, kind = find_existing(db, doc)
            if existing and kind == "DUPLICADO":
                rejected.append({"document": item["label"], "message": f"Ya registrado en {existing.number}."})
                db.rollback()
                continue
            if existing:
                rq = db.scalar(select(m.Rq).where(m.Rq.id == existing.id).with_for_update())
                link_document(db, rq, doc, user, "Excel")
                linked.append(rq.number)
            else:
                rq = create_rq(db, doc, user, "EXCEL", import_id=record.id)
                mrp.register(db, user, rq)
                created.append(rq.number)
            db.commit()
        except IntegrityError:
            db.rollback()
            rejected.append({"document": item["label"], "message": "Registrado por otro usuario durante la carga."})
    record = db.get(m.RqImport, import_id)
    # Al confirmar, el Excel deja de ser temporal y se guarda como respaldo de la carga.
    if record.stored_path.replace("\\", "/").startswith(f"{PREVIEW_FOLDER}/"):
        record.stored_path = store_upload(content, record.filename or "carga.xlsx")
        _remove_upload(str(preview_path.relative_to(UPLOADS)))
    record.status, record.confirmed_at = "CONFIRMADA", now()
    record.documents_ok, record.documents_rejected = len(created) + len(linked), len(rejected)
    record.errors_json = dumps(rejected + loads(record.errors_json, []))
    db.commit()
    return {"created": created, "linked": linked, "rejected": rejected,
            "message": f"{len(created)} RQ creados, {len(linked)} documentos vinculados y {len(rejected)} no registrados."}


@router.post("/imports/{import_id}/discard")
def import_discard(import_id: int, request: Request, db: Session = Depends(get_db)):
    current_user(request)
    record = db.get(m.RqImport, import_id)
    if record is None:
        return {"ok": True}  # Ya se había descartado o expiró.
    if record.status != "VISTA_PREVIA":
        raise HTTPException(409, "La carga no está en vista previa.")
    _drop_preview(db, record)
    db.commit()
    return {"ok": True}


@router.get("/imports")
def list_imports(db: Session = Depends(get_db)):
    # El historial muestra las cargas confirmadas: las vistas previas son temporales.
    rows = db.scalars(select(m.RqImport).where(m.RqImport.status != "VISTA_PREVIA").order_by(m.RqImport.id.desc()).limit(50))
    return [{"id": row.id, "filename": row.filename, "status": row.status, "total_rows": row.total_rows,
             "documents_ok": row.documents_ok, "documents_rejected": row.documents_rejected,
             "errors": loads(row.errors_json, [])[:200], "created_by": row.created_by,
             "created_at": iso(row.created_at), "confirmed_at": iso(row.confirmed_at)} for row in rows]


@router.get("/imports/{import_id}/file")
def import_file(import_id: int, db: Session = Depends(get_db)):
    record = db.get(m.RqImport, import_id)
    if record is None:
        raise HTTPException(404, "La carga no existe.")
    path = UPLOADS / record.stored_path
    if not record.stored_path or not path.is_file():
        raise HTTPException(404, "El archivo de esta carga no se conserva.")
    return FileResponse(path, filename=record.filename or "carga.xlsx")


# ================================================================ consulta

@router.get("")
def list_rq(status: str = "", stage: str = "", q: str = "", priority: str = "", origin_id: int | None = None,
            dest_id: int | None = None, date_from: str = "", date_to: str = "", user_name: str = "",
            limit: int = 500, db: Session = Depends(get_db)):
    statement = select(m.Rq)
    stages = {
        "cola": ("EMITIDO",), "picking": ("EN_PICKING", "PICKING_PAUSADO"),
        "packing": ("PICKING_FINALIZADO", "EN_PACKING", "PACKING_PAUSADO"),
        "abiertos": tuple(s for s in STATUS_LABELS if s not in ("CERRADO", "ANULADO")),
    }
    if stage in stages:
        statement = statement.where(m.Rq.status.in_(stages[stage]))
    if status:
        statement = statement.where(m.Rq.status.in_(status.split(",")))
    if priority:
        statement = statement.where(m.Rq.priority.in_(priority.split(",")))
    if origin_id:
        statement = statement.where(m.Rq.origin_warehouse_id == origin_id)
    if dest_id:
        statement = statement.where(m.Rq.dest_warehouse_id == dest_id)
    if date_from:
        statement = statement.where(m.Rq.created_at >= _lima_day_start(date_from))
    if date_to:
        statement = statement.where(m.Rq.created_at < _lima_day_start(date_to) + timedelta(days=1))
    if user_name:
        statement = statement.where(m.Rq.id.in_(select(m.RqPicking.rq_id).where(m.RqPicking.user_name == user_name)))
    term = norm_text(q)
    if term:
        like = f"%{term}%"
        statement = statement.where(or_(
            m.Rq.number.ilike(like), m.Rq.gr_number.ilike(like), m.Rq.nt_number.ilike(like),
            m.Rq.doc_number.ilike(like), m.Rq.requester_user.ilike(like), m.Rq.requester_area.ilike(like),
            m.Rq.origin_json.ilike(like), m.Rq.dest_json.ilike(like),
            m.Rq.id.in_(select(m.RqLine.rq_id).where(or_(m.RqLine.code.ilike(like), m.RqLine.description.ilike(like)))),
        ))
    rqs = db.scalars(statement.order_by(m.Rq.id.desc()).limit(max(1, min(limit, 2000)))).all()
    return summarize(db, rqs)


def _lima_day_start(value: str) -> datetime:
    try:
        day = datetime.strptime(value[:10], "%Y-%m-%d")
    except ValueError:
        raise HTTPException(422, "Fecha no válida; usa AAAA-MM-DD.")
    return day.replace(tzinfo=timezone(timedelta(hours=-5))).astimezone(timezone.utc)


@router.get("/queue")
def queue(db: Session = Depends(get_db)):
    """Bandeja de RQ emitidos sin iniciar picking: prioridad, fecha requerida y antigüedad (o el orden del supervisor)."""
    rqs = db.scalars(select(m.Rq).where(m.Rq.status == "EMITIDO")).all()
    rows = summarize(db, rqs)
    rows.sort(key=lambda row: (row["queue_rank"] is None, row["queue_rank"] or 0, PRIORITY_RANK.get(row["priority"], 9),
                               row["required_date"] or "9999-99-99", row["created_at"]))
    return rows


@router.get("/{rq_id:int}")
def rq_detail(rq_id: int, db: Session = Depends(get_db)):
    rq = db.get(m.Rq, rq_id)
    if rq is None:
        raise HTTPException(404, "El RQ no existe.")
    whs, subs = _places(db)
    base = summarize(db, [rq])[0]
    lines = db.scalars(select(m.RqLine).where(m.RqLine.rq_id == rq.id).order_by(m.RqLine.item)).all()
    pickings = db.scalars(select(m.RqPicking).where(m.RqPicking.rq_id == rq.id).order_by(m.RqPicking.id)).all()
    packings = db.scalars(select(m.RqPacking).where(m.RqPacking.rq_id == rq.id).order_by(m.RqPacking.id)).all()
    packages = db.scalars(select(m.RqPackage).where(m.RqPackage.rq_id == rq.id).order_by(m.RqPackage.packing_id, m.RqPackage.seq)).all()
    labels = defaultdict(list)
    for label in db.scalars(select(m.RqLabel).where(m.RqLabel.package_id.in_([p.id for p in packages] or [0])).order_by(m.RqLabel.version)):
        labels[label.package_id].append(label)
    prints = defaultdict(list)
    all_label_ids = [label.id for group in labels.values() for label in group]
    for row in db.scalars(select(m.RqPrint).where(m.RqPrint.label_id.in_(all_label_ids or [0])).order_by(m.RqPrint.id)):
        prints[row.label_id].append({"kind": row.kind, "reason": row.reason, "user": row.user_name,
                                     "status": row.status, "created_at": iso(row.created_at)})
    items = db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.rq_id == rq.id)).all()
    schedules = {s.id: s for s in db.scalars(select(m.RqSchedule).where(m.RqSchedule.id.in_([i.schedule_id for i in items] or [0])))}
    deliveries = db.scalars(select(m.RqDelivery).where(m.RqDelivery.rq_id == rq.id)).all()
    delivery_lines = defaultdict(list)
    for row in db.scalars(select(m.RqDeliveryLine).where(m.RqDeliveryLine.delivery_id.in_([d.id for d in deliveries] or [0]))):
        delivery_lines[row.delivery_id].append({"rq_line_id": row.rq_line_id, "dispatched_qty": row.dispatched_qty,
                                                "received_qty": row.received_qty})
    picking_lines = defaultdict(list)
    for row in db.scalars(select(m.RqPickingLine).where(m.RqPickingLine.picking_id.in_([p.id for p in pickings] or [0]))):
        picking_lines[row.picking_id].append(row)
    line_by_id = {line.id: line for line in lines}
    pendings = db.scalars(select(m.RqPending).where(m.RqPending.rq_id == rq.id).order_by(m.RqPending.id)).all()
    return {
        **base,
        "doc_key": rq.doc_key, "issuer_ruc": rq.issuer_ruc, "transfer_start_date": rq.transfer_start_date,
        "transfer_reason": rq.transfer_reason, "related_documents": rq.related_documents,
        "sender": loads(rq.sender_json, {}), "recipient": loads(rq.recipient_json, {}),
        "transport": loads(rq.transport_json, {}), "cargo": loads(rq.cargo_json, {}),
        "cost_center": rq.cost_center, "queue_rank_reason": rq.queue_rank_reason,
        "annulled_at": iso(rq.annulled_at), "annulled_by": rq.annulled_by, "annul_reason": rq.annul_reason,
        "closable": closable(db, rq)[0] if rq.status == "ENTREGADO" else False,
        "detail": [{
            "id": line.id, "item": line.item, "line_ref": line.line_ref, "code": line.code,
            "description": line.description, "family": line.family, "product_line": line.product_line,
            "unit": line.unit, "requested_qty": line.requested_qty, "prepared_qty": line.prepared_qty,
            "dispatched_qty": line.dispatched_qty, "delivered_qty": line.delivered_qty, "annulled_qty": line.annulled_qty,
            # Saldos separados: no preparado, pendiente de despacho y pendiente de entrega.
            "not_prepared_qty": qty_round(max(0, line.requested_qty - line.prepared_qty - line.annulled_qty)),
            "pending_dispatch_qty": qty_round(max(0, line.prepared_qty - line.dispatched_qty)),
            "pending_delivery_qty": qty_round(max(0, line.dispatched_qty - line.delivered_qty)),
            "master_mismatch": line.master_mismatch, "product_id": line.product_id,
        } for line in lines],
        "documents": [{"id": doc.id, "kind": doc.kind, "reference": doc.reference, "filename": doc.filename,
                       "raw_value": doc.raw_value, "has_file": bool(doc.stored_path), "created_by": doc.created_by,
                       "created_at": iso(doc.created_at), "url": f"/api/rq/documents/{doc.id}/file" if doc.stored_path else None}
                      for doc in db.scalars(select(m.RqDocument).where(m.RqDocument.rq_id == rq.id).order_by(m.RqDocument.id))],
        "pickings": [{
            "id": picking.id, "op_code": picking.op_code, "sequence": picking.sequence, "status": picking.status,
            "user": picking.user_name, "partial": picking.partial, "queue_seconds": picking.queue_seconds,
            "partial_authorized_by": picking.partial_authorized_by, "partial_authorized_at": iso(picking.partial_authorized_at),
            **operation_times(db, "PICKING", picking),
            "lines": [{"rq_line_id": row.rq_line_id, "item": line_by_id[row.rq_line_id].item,
                       "code": line_by_id[row.rq_line_id].code, "authorized_qty": row.authorized_qty,
                       "prepared_qty": row.prepared_qty, "state": row.state, "reason_code": row.reason_code,
                       "observation": row.observation} for row in picking_lines[picking.id]],
        } for picking in pickings],
        "packings": [{
            "id": packing.id, "picking_id": packing.picking_id, "op_code": packing.op_code, "status": packing.status,
            "user": packing.user_name, "packages_count": packing.packages_count, "gross_weight": packing.gross_weight,
            "package_type": packing.package_type, "temp_location": packing.temp_location,
            "observations": packing.observations, **operation_times(db, "PACKING", packing),
        } for packing in packings],
        "packages": [{
            "id": package.id, "packing_id": package.packing_id, "code": package.code, "seq": package.seq,
            "weight": package.weight, "status": package.status, "schedule_id": package.schedule_id,
            "dispatched_at": iso(package.dispatched_at), "received_at": iso(package.received_at),
            "labels": [{"id": label.id, "version": label.version, "status": label.status,
                        "visible_number": label.visible_number, "print_count": label.print_count,
                        "created_at": iso(label.created_at), "invalidated_reason": label.invalidated_reason,
                        "prints": prints.get(label.id, [])} for label in labels.get(package.id, [])],
        } for package in packages],
        "pendings": [pending_out(pending, line_by_id.get(pending.rq_line_id)) for pending in pendings],
        "incidents": [{"id": inc.id, "code": inc.code, "label": INCIDENT_CODES.get(inc.code, inc.code),
                       "detail": inc.detail, "stage": inc.stage, "rq_line_id": inc.rq_line_id,
                       "item": line_by_id[inc.rq_line_id].item if inc.rq_line_id in line_by_id else None,
                       "user": inc.user_name, "status": inc.status, "created_at": iso(inc.created_at)}
                      for inc in db.scalars(select(m.RqIncident).where(m.RqIncident.rq_id == rq.id).order_by(m.RqIncident.id))],
        "evidences": [evidence_out(ev) for ev in db.scalars(select(m.RqEvidence).where(m.RqEvidence.rq_id == rq.id).order_by(m.RqEvidence.id))],
        "schedules": [{"item_id": item.id, "schedule_id": item.schedule_id, "packing_id": item.packing_id,
                       "status": item.status, "number": schedules[item.schedule_id].number,
                       "scheduled_departure": iso(schedules[item.schedule_id].scheduled_departure),
                       "departed_at": iso(schedules[item.schedule_id].departed_at),
                       "vehicle": schedules[item.schedule_id].vehicle, "driver": schedules[item.schedule_id].driver,
                       "dispatched_packages": item.dispatched_packages,
                       "history": loads(schedules[item.schedule_id].history_json, [])} for item in items],
        "deliveries": [{"id": d.id, "schedule_item_id": d.schedule_item_id, "received_at": iso(d.received_at),
                        "receiver": d.receiver, "packages_received": d.packages_received, "status": d.status,
                        "observations": d.observations, "user": d.user_name, "lines": delivery_lines.get(d.id, [])}
                       for d in deliveries],
        "events": [{"id": ev.id, "event": ev.event, "entity": ev.entity, "entity_id": ev.entity_id,
                    "from_status": ev.from_status, "to_status": ev.to_status, "details": ev.details,
                    "user": ev.user_name, "created_at": iso(ev.created_at)}
                   for ev in db.scalars(select(m.RqEvent).where(m.RqEvent.rq_id == rq.id).order_by(m.RqEvent.created_at, m.RqEvent.id))],
        "labels_data": [label_payload(db, rq, next(p for p in packings if p.id == package.packing_id), package, label, whs, subs)
                        for package in packages for label in labels.get(package.id, []) if label.status == "VIGENTE"],
    }


def pending_out(pending: m.RqPending, line: m.RqLine | None) -> dict:
    return {"id": pending.id, "code": pending.code, "kind": pending.kind, "rq_id": pending.rq_id,
            "rq_line_id": pending.rq_line_id, "item": line.item if line else None, "line_ref": line.line_ref if line else "",
            "product_code": line.code if line else "", "description": line.description if line else "",
            "unit": line.unit if line else "", "requested_qty": line.requested_qty if line else 0,
            "prepared_qty": line.prepared_qty if line else 0, "dispatched_qty": line.dispatched_qty if line else 0,
            "delivered_qty": line.delivered_qty if line else 0,
            "qty": pending.qty, "attended_qty": pending.attended_qty, "annulled_qty": pending.annulled_qty,
            "balance": qty_round(max(0, pending.qty - pending.attended_qty - pending.annulled_qty)),
            "reason_code": pending.reason_code, "reason": pending.reason, "status": pending.status,
            "responsible": pending.responsible, "estimated_date": pending.estimated_date,
            "annul_reason": pending.annul_reason, "annulled_by": pending.annulled_by,
            "created_at": iso(pending.created_at), "closed_at": iso(pending.closed_at),
            "age_seconds": seconds_between(pending.created_at, pending.closed_at or now())}


# ================================================================ documentos y evidencias

def _save_file(file: UploadFile, content: bytes, folder: str) -> tuple[str, str]:
    mime = file.content_type or mimetypes.guess_type(file.filename or "")[0] or ""
    if mime not in EVIDENCE_TYPES:
        raise HTTPException(422, "Formato no permitido: usa JPG, PNG, WEBP o PDF.")
    if not content:
        raise HTTPException(422, "El archivo está vacío.")
    if len(content) > MAX_EVIDENCE_BYTES:
        raise HTTPException(422, "El archivo supera 8 MB.")
    return store_upload(content, file.filename or "archivo", folder), mime


def _file_response(stored_path: str, filename: str, mime: str):
    path = (UPLOADS / stored_path).resolve()
    if not str(path).startswith(str(UPLOADS.resolve())) or not path.exists():
        raise HTTPException(404, "El archivo no está disponible.")
    return FileResponse(path, media_type=mime or None, filename=filename or path.name,
                        content_disposition_type="inline")


@router.post("/{rq_id:int}/documents", status_code=201)
async def upload_document(rq_id: int, request: Request, kind: str = Form("ARCHIVO"), reference: str = Form(""),
                          file: UploadFile = File(...), db: Session = Depends(get_db)):
    user = current_user(request)
    if db.get(m.Rq, rq_id) is None:
        raise HTTPException(404, "El RQ no existe.")
    content = await file.read()
    stored, mime = _save_file(file, content, "documentos")
    doc = m.RqDocument(rq_id=rq_id, kind=(kind or "ARCHIVO").upper()[:20], reference=norm_text(reference)[:200],
                       filename=file.filename or "", stored_path=stored, mime=mime, created_by=actor(user))
    db.add(doc)
    log(db, rq_id, "DOCUMENTO", user, details=f"Archivo {doc.kind} adjuntado: {doc.filename}.")
    db.commit()
    return {"id": doc.id}


@router.get("/documents/{document_id}/file")
def document_file(document_id: int, db: Session = Depends(get_db)):
    doc = db.get(m.RqDocument, document_id)
    if doc is None or not doc.stored_path:
        raise HTTPException(404, "El documento no tiene archivo.")
    return _file_response(doc.stored_path, doc.filename, doc.mime)


@router.post("/evidences", status_code=201)
async def upload_evidence(request: Request, rq_id: int = Form(...), stage: str = Form("PICKING"),
                          operation_id: int | None = Form(None), rq_line_id: int | None = Form(None),
                          package_id: int | None = Form(None), incident_id: int | None = Form(None),
                          description: str = Form(""), file: UploadFile = File(...), db: Session = Depends(get_db)):
    user = current_user(request)
    rq = db.get(m.Rq, rq_id)
    if rq is None:
        raise HTTPException(404, "El RQ no existe.")
    if rq_line_id and (line := db.get(m.RqLine, rq_line_id)) is not None and line.rq_id != rq_id:
        raise HTTPException(422, "La línea no pertenece al RQ.")
    content = await file.read()
    stored, mime = _save_file(file, content, "evidencias")
    evidence = m.RqEvidence(rq_id=rq_id, stage=(stage or "PICKING").upper()[:20], operation_id=operation_id,
                            rq_line_id=rq_line_id, package_id=package_id, incident_id=incident_id,
                            filename=file.filename or "", stored_path=stored, mime=mime, size=len(content),
                            description=norm_text(description)[:500], user_name=actor(user))
    db.add(evidence)
    db.flush()
    log(db, rq_id, "EVIDENCIA", user, entity=evidence.stage, entity_id=operation_id,
        details=f"Evidencia de {evidence.stage.lower()}: {evidence.filename}.")
    db.commit()
    return evidence_out(evidence)


@router.get("/evidences/{evidence_id}/file")
def evidence_file(evidence_id: int, db: Session = Depends(get_db)):
    evidence = db.get(m.RqEvidence, evidence_id)
    if evidence is None:
        raise HTTPException(404, "La evidencia no existe.")
    return _file_response(evidence.stored_path, evidence.filename, evidence.mime)


@router.get("/evidences")
def list_evidences(rq_id: int | None = None, stage: str = "", db: Session = Depends(get_db)):
    statement = select(m.RqEvidence).order_by(m.RqEvidence.id.desc()).limit(300)
    if rq_id:
        statement = statement.where(m.RqEvidence.rq_id == rq_id)
    if stage:
        statement = statement.where(m.RqEvidence.stage == stage.upper())
    rows = db.scalars(statement).all()
    numbers = dict(db.execute(select(m.Rq.id, m.Rq.number).where(m.Rq.id.in_({row.rq_id for row in rows} or {0}))).all())
    return [{**evidence_out(row), "rq_number": numbers.get(row.rq_id, "")} for row in rows]


# ================================================================ cola, prioridad y anulación

@router.patch("/{rq_id:int}/priority")
def change_priority(rq_id: int, payload: PriorityIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    require_supervisor(user, "modificar la prioridad")
    if payload.priority not in PRIORITIES:
        raise HTTPException(422, "Prioridad no válida.")
    mrp.lock(db)
    rq = lock_rq(db, rq_id)
    ensure_open(rq)
    if rq.priority != payload.priority:
        log(db, rq.id, "PRIORIDAD", user, details=f"{rq.priority} → {payload.priority}. Motivo: {payload.reason}")
        rq.priority = payload.priority
        mrp.priority_changed(db, user, rq, payload.reason)
    db.commit()
    return summarize(db, [rq])[0]


@router.patch("/{rq_id:int}/queue-rank")
def change_rank(rq_id: int, payload: RankIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    require_supervisor(user, "modificar el orden de la cola")
    rq = lock_rq(db, rq_id)
    if rq.status != "EMITIDO":
        raise HTTPException(409, "Solo se reordenan RQ en cola.")
    log(db, rq.id, "ORDEN_COLA", user, details=f"Posición {rq.queue_rank or 'automática'} → {payload.rank or 'automática'}. Motivo: {payload.reason}")
    rq.queue_rank, rq.queue_rank_reason = payload.rank, payload.reason
    db.commit()
    return summarize(db, [rq])[0]


@router.post("/{rq_id:int}/annul")
def annul_rq(rq_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    if not can(user, get_settings(db), "annul"):
        raise HTTPException(403, "No tienes autorización para anular RQ.")
    mrp.lock(db)
    rq = lock_rq(db, rq_id)
    ensure_open(rq)
    if db.scalar(select(func.count()).select_from(m.RqPackage).where(
            m.RqPackage.rq_id == rq.id, m.RqPackage.status.in_(("DESPACHADO", "ENTREGADO")))):
        raise HTTPException(409, "El RQ tiene bultos despachados: regulariza sus saldos en lugar de anularlo.")
    stamp = now()
    for picking in db.scalars(select(m.RqPicking).where(m.RqPicking.rq_id == rq.id, m.RqPicking.status.in_(ACTIVE_PICKING))):
        _close_pause(db, "PICKING", picking.id, stamp)
        picking.status, picking.finished_at = "ANULADO", stamp
    for packing in db.scalars(select(m.RqPacking).where(m.RqPacking.rq_id == rq.id, m.RqPacking.status.in_(("EN_PACKING", "PACKING_PAUSADO")))):
        _close_pause(db, "PACKING", packing.id, stamp)
        packing.status, packing.finished_at = "ANULADO", stamp
    for package in db.scalars(select(m.RqPackage).where(m.RqPackage.rq_id == rq.id, m.RqPackage.status == "VIGENTE")):
        _invalidate_package(db, package, "Anulación del RQ.")
    for item in db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.rq_id == rq.id, m.RqScheduleItem.status == "PROGRAMADO")):
        item.status = "RETIRADO"
    for pending in db.scalars(select(m.RqPending).where(m.RqPending.rq_id == rq.id, m.RqPending.status.in_(("ABIERTO", "EN_PREPARACION")))):
        pending.status, pending.annul_reason, pending.annulled_by, pending.closed_at = "ANULADO", "Anulación del RQ.", actor(user), stamp
    log(db, rq.id, "ANULACION", user, from_status=rq.status, to_status="ANULADO", details=payload.reason)
    rq.status, rq.annulled_at, rq.annulled_by, rq.annul_reason = "ANULADO", stamp, actor(user), payload.reason
    mrp.annulled(db, user, rq, payload.reason)
    db.commit()
    return summarize(db, [rq])[0]


@router.post("/{rq_id:int}/close")
def close_requirement(rq_id: int, request: Request, payload: dict = Body(default={}), db: Session = Depends(get_db)):
    """Cierre definitivo del RQ base: solo con todos los saldos entregados o anulados formalmente."""
    user = current_user(request)
    rq = lock_rq(db, rq_id)
    ensure_open(rq)
    ok, message = closable(db, rq)
    if not ok:
        raise HTTPException(409, message)
    lines = db.scalars(select(m.RqLine).where(m.RqLine.rq_id == rq.id)).all()
    if any(line.annulled_qty > EPS for line in lines) and not is_supervisor(user):
        raise HTTPException(403, "El cierre administrativo (con saldos anulados) requiere un supervisor.")
    close_rq(db, rq, user, norm_text(payload.get("reason")) or "Cierre definitivo.")
    db.commit()
    return summarize(db, [rq])[0]


# ================================================================ picking

def _close_pause(db: Session, stage: str, operation_id: int, stamp: datetime):
    pause = open_pause(db, stage, operation_id)
    if pause:
        pause.ended_at = stamp


def _lock_picking(db: Session, picking_id: int) -> tuple[m.RqPicking, m.Rq]:
    begin_write(db)
    picking = db.scalar(select(m.RqPicking).where(m.RqPicking.id == picking_id).with_for_update())
    if picking is None:
        raise HTTPException(404, "La operación de picking no existe.")
    rq = db.scalar(select(m.Rq).where(m.Rq.id == picking.rq_id).with_for_update())
    return picking, rq


def _owner_or_supervisor(user, operation, label: str):
    if operation.user_id != user.id and not is_supervisor(user):
        raise HTTPException(403, f"El {label} está asignado a {operation.user_name}. Solo un supervisor puede intervenir.")


@router.post("/{rq_id:int}/process")
def process_rq(rq_id: int, request: Request, db: Session = Depends(get_db)):
    """PROCESAR: EMITIDO → EN PICKING en una transacción. Asigna al usuario autenticado y bloquea la concurrencia."""
    user = current_user(request)
    mrp.lock(db)
    rq = lock_rq(db, rq_id)
    if rq.status != "EMITIDO":
        active = db.scalar(select(m.RqPicking).where(m.RqPicking.rq_id == rq.id).order_by(m.RqPicking.id.desc()))
        if active and active.user_id == user.id and active.status in ACTIVE_PICKING:
            return {"picking_id": active.id, "resumed": True}  # reintento seguro del mismo usuario
        who = f" por {active.user_name}" if active else ""
        raise HTTPException(409, f"{rq.number} ya fue tomado{who} ({STATUS_LABELS.get(rq.status, rq.status).lower()}).")
    stamp = now()
    lines = db.scalars(select(m.RqLine).where(m.RqLine.rq_id == rq.id).order_by(m.RqLine.item)).all()
    sequence = (db.scalar(select(func.max(m.RqPicking.sequence)).where(m.RqPicking.rq_id == rq.id)) or 0) + 1
    picking = m.RqPicking(rq_id=rq.id, sequence=sequence, op_code="", status="EN_PICKING", user_id=user.id,
                          user_name=actor(user), started_at=stamp, queue_seconds=seconds_between(rq.created_at, stamp))
    db.add(picking)
    db.flush()
    starting = {}
    for line in lines:
        authorized = qty_round(max(0, line.requested_qty - line.prepared_qty - line.annulled_qty))
        if authorized > EPS:
            db.add(m.RqPickingLine(picking_id=picking.id, rq_line_id=line.id, authorized_qty=authorized))
            starting[line.id] = authorized
    mrp.started(db, user, rq, starting)
    log(db, rq.id, "PICKING_INICIO", user, entity="PICKING", entity_id=picking.id, at=stamp,
        details=f"Inicio de picking por {actor(user)}.")
    refresh_rq(db, rq, user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, f"{rq.number} fue tomado por otro usuario.")
    return {"picking_id": picking.id, "resumed": False}


def stock_snapshot(db: Session, warehouse_id, subwarehouse_id, codes: set[str], exclude_picking: int | None = None) -> dict:
    """Existencias por código en el origen, con el mismo cálculo del MRP: base del ERP más lo movido desde entonces, menos lo
    reservado y bloqueado, menos lo preparado y no despachado por RQ sin reserva en el MRP.

    `free` es lo que queda para todos; quien tiene una reserva propia (`mrp.holds`) la suma a ese valor."""
    result = {code: {"system": None, "reserved": 0.0, "locations": []} for code in codes}
    base = current_stock_base(db, warehouse_id, subwarehouse_id) if warehouse_id else None
    if base is not None:
        for code in codes:
            result[code]["system"] = 0.0
        for line in available_stock_lines(db, base.id):
            if line.code in result:
                result[line.code]["system"] += float(line.quantity or 0)
                result[line.code]["locations"].append({"location_code": line.location_code or "", "lot": line.lot or "",
                                                       "qty": float(line.quantity or 0)})
    warehouse = db.get(models.Warehouse, warehouse_id) if warehouse_id else None
    if warehouse is not None and warehouse.active:
        day, sub = mrp_core.today(), ... if subwarehouse_id is None else subwarehouse_id
        items = mrp_core.stock(db, codes, [warehouse_id])
        for code, data in result.items():
            item = items.get((warehouse_id, mrp_core.key(code)))
            if item is not None:
                data["system"] = item.total("registered", sub)
                data["reserved"] = qty_round(data["system"] - item.available(day, sub))
    reserved = db.execute(select(m.RqLine.code, func.sum(func.coalesce(m.RqPickingLine.prepared_qty, 0)))
                          .join(m.RqPicking, m.RqPicking.id == m.RqPickingLine.picking_id)
                          .join(m.RqLine, m.RqLine.id == m.RqPickingLine.rq_line_id)
                          .join(m.Rq, m.Rq.id == m.RqPicking.rq_id)
                          .where(m.Rq.origin_warehouse_id == warehouse_id,
                                 m.Rq.origin_subwarehouse_id.is_(None) if subwarehouse_id is None else m.Rq.origin_subwarehouse_id == subwarehouse_id,
                                 m.Rq.status.in_(UNDISPATCHED_RQ), m.RqPicking.status.in_(("EN_PICKING", "PICKING_PAUSADO", "FINALIZADO")),
                                 m.Rq.id.not_in(select(mrp.m.MrpRqLink.rq_id)),
                                 m.RqPicking.id != (exclude_picking or 0), m.RqLine.code.in_(codes or {""}))
                          .group_by(m.RqLine.code)).all()
    for code, qty in reserved:
        result[code]["reserved"] += float(qty or 0)
    for code, data in result.items():
        data["locations"].sort(key=lambda loc: _location_key(loc["location_code"]))
        data["free"] = None if data["system"] is None else qty_round(data["system"] - data["reserved"])
        data["available"] = None if data["free"] is None else max(0.0, data["free"])
    return {"base_at": iso(base.imported_at) if base else None, "base_name": base.import_name if base else "", "items": result}


def _location_key(code: str):
    # Secuencia física: almacén → zona → pasillo → rack → nivel → posición. Sin ubicación al final.
    if not code:
        return (1, [])
    return (0, [(0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"[-_./\s]+", code.upper()) if part])


def picking_out(db: Session, picking: m.RqPicking) -> dict:
    rq = db.get(m.Rq, picking.rq_id)
    detail = rq_detail(rq.id, db)
    rows = db.scalars(select(m.RqPickingLine).where(m.RqPickingLine.picking_id == picking.id).order_by(m.RqPickingLine.id)).all()
    lines = {line["id"]: line for line in detail["detail"]}
    stock = stock_snapshot(db, rq.origin_warehouse_id, rq.origin_subwarehouse_id,
                           {lines[row.rq_line_id]["code"] for row in rows}, exclude_picking=picking.id)
    own = mrp.holds(db, [rq.id])
    for code, info in stock["items"].items():
        mine, taken = own.get((rq.id, mrp_core.key(code)), (0, 0))
        if mine and info["free"] is not None:  # lo apartado para este RQ está disponible para él, aunque ya se haya descontado
            info.update(system=qty_round(info["system"] + taken), reserved=max(0.0, qty_round(info["reserved"] - (mine - taken))),
                        available=max(0.0, qty_round(info["free"] + mine)))
    picked = defaultdict(list)
    for loc in db.scalars(select(m.RqPickingLocation).where(m.RqPickingLocation.picking_line_id.in_([row.id for row in rows] or [0]))):
        picked[loc.picking_line_id].append({"location_code": loc.location_code, "lot": loc.lot, "expiry": loc.expiry, "qty": loc.qty})
    pending_codes = dict(db.execute(select(m.RqPending.id, m.RqPending.code).where(
        m.RqPending.id.in_([row.pending_id for row in rows if row.pending_id] or [0]))).all())
    table = []
    for row in rows:
        line = lines[row.rq_line_id]
        info = stock["items"].get(line["code"], {"system": None, "available": None, "locations": [], "reserved": 0})
        table.append({
            "id": row.id, "rq_line_id": row.rq_line_id, "item": line["item"], "line_ref": line["line_ref"],
            "code": line["code"], "description": line["description"], "family": line["family"],
            "product_line": line["product_line"], "unit": line["unit"], "decimals": unit_decimals(line["unit"]),
            "requested_qty": line["requested_qty"], "authorized_qty": row.authorized_qty,
            "prepared_qty": row.prepared_qty,
            "pending_qty": None if row.prepared_qty is None else qty_round(row.authorized_qty - row.prepared_qty),
            "state": row.state, "reason_code": row.reason_code, "observation": row.observation,
            "validated_at": iso(row.validated_at), "validated_by": row.validated_by,
            "pending_code": pending_codes.get(row.pending_id, ""), "master_mismatch": line["master_mismatch"],
            "stock_system": info["system"], "stock_available": info["available"], "stock_reserved": info["reserved"],
            "locations": info["locations"], "primary_location": info["locations"][0]["location_code"] if info["locations"] else "",
            "secondary_locations": [loc["location_code"] for loc in info["locations"][1:4]],
            "picked_locations": picked.get(row.id, []), "product_id": line["product_id"],
        })
    table.sort(key=lambda row: (_location_key(row["primary_location"]), row["item"]))
    validated = sum(1 for row in table if row["state"] != "SIN_VALIDAR")
    authorized = sum(row["authorized_qty"] for row in table)
    prepared = sum(row["prepared_qty"] or 0 for row in table)
    return {
        "id": picking.id, "op_code": picking.op_code, "sequence": picking.sequence, "status": picking.status,
        "user": picking.user_name, "user_id": picking.user_id, "partial": picking.partial,
        "needs_authorization": bool(picking.partial and not picking.partial_authorized_at),
        "partial_authorized_by": picking.partial_authorized_by, **operation_times(db, "PICKING", picking),
        "stock_base_at": stock["base_at"], "stock_base_name": stock["base_name"], "stock_checked_at": iso(now()),
        "lines": table, "progress": {"lines": len(table), "validated": validated,
                                     "lines_pct": validated / len(table) * 100 if table else 0,
                                     "authorized_qty": qty_round(authorized), "prepared_qty": qty_round(prepared),
                                     "physical_pct": prepared / authorized * 100 if authorized else 0},
        "rq": detail,
        "incidents": [inc for inc in detail["incidents"] if inc["stage"] == "PICKING"],
        "evidences": [ev for ev in detail["evidences"] if ev["operation_id"] == picking.id and ev["stage"] in ("PICKING", "INCIDENCIA")],
    }


@router.get("/pickings")
def list_pickings(request: Request, scope: str = "activos", db: Session = Depends(get_db)):
    user = current_user(request)
    statement = select(m.RqPicking).order_by(m.RqPicking.id.desc()).limit(300)
    if scope == "activos":
        statement = statement.where(m.RqPicking.status.in_(ACTIVE_PICKING))
    elif scope == "mios":
        statement = statement.where(m.RqPicking.user_id == user.id, m.RqPicking.status.in_(ACTIVE_PICKING))
    elif scope == "finalizados":
        statement = statement.where(m.RqPicking.status.in_(("FINALIZADO", "OBSERVADO")))
    pickings = db.scalars(statement).all()
    rqs = {rq["id"]: rq for rq in summarize(db, db.scalars(select(m.Rq).where(m.Rq.id.in_({p.rq_id for p in pickings} or {0}))).all())}
    counts = {row[0]: row for row in db.execute(select(
        m.RqPickingLine.picking_id, func.count(), func.count(m.RqPickingLine.validated_at),
    ).where(m.RqPickingLine.picking_id.in_([p.id for p in pickings] or [0])).group_by(m.RqPickingLine.picking_id)).all()}
    packing_ids = set(db.scalars(select(m.RqPacking.picking_id).where(m.RqPacking.picking_id.in_([p.id for p in pickings] or [0]))))
    return [{"id": p.id, "rq": rqs.get(p.rq_id), "op_code": p.op_code, "status": p.status, "user": p.user_name,
             "user_id": p.user_id, "partial": p.partial, "needs_authorization": bool(p.partial and not p.partial_authorized_at),
             "has_packing": p.id in packing_ids, "lines": counts[p.id][1] if p.id in counts else 0,
             "validated": counts[p.id][2] if p.id in counts else 0, **operation_times(db, "PICKING", p)} for p in pickings]


@router.get("/pickings/{picking_id}")
def get_picking(picking_id: int, db: Session = Depends(get_db)):
    picking = db.get(m.RqPicking, picking_id)
    if picking is None:
        raise HTTPException(404, "La operación de picking no existe.")
    return picking_out(db, picking)


def _apply_picking_lines(db: Session, picking: m.RqPicking, payload: PickingSaveIn, user, stamp):
    rows = {row.id: row for row in db.scalars(select(m.RqPickingLine).where(m.RqPickingLine.picking_id == picking.id))}
    for item in payload.lines:
        row = rows.get(item.id)
        if row is None:
            raise HTTPException(422, "Una de las líneas no pertenece a esta operación.")
        line = db.get(m.RqLine, row.rq_line_id)
        label = f"Ítem {line.item} ({line.code})"
        if item.conform:
            qty = row.authorized_qty  # check de conformidad: completa la cantidad requerida
        elif item.prepared_qty is None:
            qty = None
        else:
            qty = check_qty(item.prepared_qty, line.unit, label, allow_zero=True)
        if qty is not None and qty > row.authorized_qty + EPS:
            raise HTTPException(422, f"{label}: no puedes preparar más de lo autorizado ({row.authorized_qty} {line.unit}).")
        reason = norm_text(item.reason_code).upper()
        if reason and reason not in INCIDENT_CODES:
            raise HTTPException(422, f"{label}: motivo de diferencia no válido.")
        if reason == "INC-010" and not norm_text(item.observation):
            raise HTTPException(422, f"{label}: el motivo «Otros» requiere detalle en la observación.")
        row.prepared_qty = qty
        row.reason_code = reason if qty is not None and qty < row.authorized_qty - EPS else ""
        row.observation = norm_text(item.observation)[:1000]
        if qty is None:
            row.state, row.validated_at, row.validated_by = "SIN_VALIDAR", None, ""
        else:
            row.state = "CONFORME" if qty >= row.authorized_qty - EPS else ("FALTANTE" if qty <= EPS else "PARCIAL")
            row.validated_at, row.validated_by = stamp, actor(user)
        if item.locations is not None:
            for old in db.scalars(select(m.RqPickingLocation).where(m.RqPickingLocation.picking_line_id == row.id)):
                db.delete(old)
            total = 0.0
            for loc in item.locations:
                if loc.qty <= 0:
                    continue
                total += loc.qty
                db.add(m.RqPickingLocation(picking_line_id=row.id, location_code=norm_text(loc.location_code)[:80],
                                           lot=norm_text(loc.lot)[:80], expiry=norm_text(loc.expiry)[:20], qty=loc.qty))
            if qty is not None and total > qty + EPS:
                raise HTTPException(422, f"{label}: la suma por ubicación ({total}) supera la cantidad preparada.")


@router.put("/pickings/{picking_id}")
def save_picking(picking_id: int, payload: PickingSaveIn, request: Request, db: Session = Depends(get_db)):
    """GUARDAR AVANCE: conserva cantidades y validaciones sin reiniciar el tiempo."""
    user = current_user(request)
    picking, rq = _lock_picking(db, picking_id)
    if picking.status not in ACTIVE_PICKING:
        raise HTTPException(409, "El picking está cerrado: la edición requiere reapertura autorizada.")
    _owner_or_supervisor(user, picking, "picking")
    _apply_picking_lines(db, picking, payload, user, now())
    log(db, rq.id, "PICKING_AVANCE", user, entity="PICKING", entity_id=picking.id,
        details=f"Avance guardado ({len(payload.lines)} líneas).")
    db.commit()
    return picking_out(db, picking)


@router.post("/pickings/{picking_id}/pause")
def pause_picking(picking_id: int, payload: PauseIn, request: Request, db: Session = Depends(get_db)):
    return _pause("PICKING", picking_id, payload, request, db)


@router.post("/pickings/{picking_id}/resume")
def resume_picking(picking_id: int, request: Request, db: Session = Depends(get_db)):
    return _resume("PICKING", picking_id, request, db)


def _pause(stage: str, operation_id: int, payload: PauseIn, request: Request, db: Session):
    user = current_user(request)
    if payload.reason not in PAUSE_REASONS:
        raise HTTPException(422, "Selecciona un motivo de pausa válido.")
    if payload.reason == "OTROS" and not norm_text(payload.detail):
        raise HTTPException(422, "El motivo «Otros» requiere detalle.")
    operation, rq = _lock_operation(db, stage, operation_id)
    running = "EN_PICKING" if stage == "PICKING" else "EN_PACKING"
    paused = "PICKING_PAUSADO" if stage == "PICKING" else "PACKING_PAUSADO"
    if operation.status == paused:
        raise HTTPException(409, "La operación ya está en pausa.")
    if operation.status != running:
        raise HTTPException(409, "Solo se pausa una operación en ejecución.")
    _owner_or_supervisor(user, operation, stage.lower())
    stamp = now()
    db.add(m.RqPause(stage=stage, operation_id=operation.id, reason=payload.reason, detail=norm_text(payload.detail)[:500],
                     started_at=stamp, user_name=actor(user)))
    operation.status = paused
    log(db, rq.id, f"{stage}_PAUSA", user, entity=stage, entity_id=operation.id, at=stamp,
        details=f"{payload.reason}{': ' + payload.detail if payload.detail else ''}")
    refresh_rq(db, rq, user)
    db.commit()
    return {"status": operation.status, **operation_times(db, stage, operation)}


def _resume(stage: str, operation_id: int, request: Request, db: Session):
    user = current_user(request)
    operation, rq = _lock_operation(db, stage, operation_id)
    paused = "PICKING_PAUSADO" if stage == "PICKING" else "PACKING_PAUSADO"
    if operation.status != paused:
        raise HTTPException(409, "La operación no está en pausa.")
    _owner_or_supervisor(user, operation, stage.lower())
    stamp = now()
    pause = open_pause(db, stage, operation.id)
    if pause:
        pause.ended_at = stamp
    operation.status = "EN_PICKING" if stage == "PICKING" else "EN_PACKING"
    log(db, rq.id, f"{stage}_REANUDACION", user, entity=stage, entity_id=operation.id, at=stamp,
        details=f"Pausa de {round((seconds_between(pause.started_at, stamp) or 0) / 60, 1) if pause else 0} min.")
    refresh_rq(db, rq, user)
    db.commit()
    return {"status": operation.status, **operation_times(db, stage, operation)}


def _lock_operation(db: Session, stage: str, operation_id: int):
    if stage == "PICKING":
        return _lock_picking(db, operation_id)
    return _lock_packing(db, operation_id)


@router.post("/pickings/{picking_id}/assign")
def reassign_picking(picking_id: int, payload: AssignIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    require_supervisor(user, "reasignar el gestor")
    picking, rq = _lock_picking(db, picking_id)
    if picking.status not in ACTIVE_PICKING:
        raise HTTPException(409, "Solo se reasigna un picking en curso.")
    target = db.get(models.User, payload.user_id)
    if target is None or not target.active or target.deleted_at is not None:
        raise HTTPException(422, "El usuario no está disponible.")
    log(db, rq.id, "REASIGNACION", user, entity="PICKING", entity_id=picking.id,
        details=f"{picking.user_name} → {target.display_name}. Motivo: {payload.reason}")
    picking.user_id, picking.user_name = target.id, target.display_name
    db.commit()
    return {"ok": True}


@router.post("/pickings/{picking_id}/finish")
def finish_picking(picking_id: int, request: Request, payload: PickingSaveIn | None = None, db: Session = Depends(get_db)):
    """FINALIZAR PICKING: valida líneas, genera pendientes por diferencias y transfiere solo lo preparado a packing."""
    user = current_user(request)
    settings = get_settings(db)
    picking, rq = _lock_picking(db, picking_id)
    if picking.status in ("FINALIZADO", "OBSERVADO"):
        return picking_out(db, picking)  # reintento seguro tras un fallo de red
    if picking.status == "PICKING_PAUSADO":
        raise HTTPException(409, "Reanuda el picking antes de finalizarlo.")
    if picking.status != "EN_PICKING":
        raise HTTPException(409, "El picking no está en ejecución.")
    _owner_or_supervisor(user, picking, "picking")
    stamp = now()
    if payload and payload.lines:
        _apply_picking_lines(db, picking, payload, user, stamp)
        db.flush()
    rows = db.scalars(select(m.RqPickingLine).where(m.RqPickingLine.picking_id == picking.id)).all()
    lines = {line.id: line for line in db.scalars(select(m.RqLine).where(m.RqLine.rq_id == rq.id))}
    missing = [lines[row.rq_line_id].item for row in rows if row.state == "SIN_VALIDAR"]
    if missing:
        raise HTTPException(422, f"Valida todas las líneas antes de finalizar. Sin validar: ítem {', '.join(map(str, sorted(missing)))}.")
    no_reason = [lines[row.rq_line_id].item for row in rows if (row.prepared_qty or 0) < row.authorized_qty - EPS and not row.reason_code]
    if no_reason:
        raise HTTPException(422, f"Indica el motivo de la diferencia en el ítem {', '.join(map(str, sorted(no_reason)))}.")
    pending_code = None
    total = 0.0
    for row in rows:
        line = lines[row.rq_line_id]
        prepared = row.prepared_qty or 0
        total += prepared
        line.prepared_qty = qty_round(line.prepared_qty + prepared)
        difference = qty_round(row.authorized_qty - prepared)
        if row.pending_id:
            pending = db.get(m.RqPending, row.pending_id)
            if prepared <= EPS:
                pending.status = "ABIERTO"  # sin avance: el saldo vuelve a quedar disponible
                continue
            pending.attended_qty = qty_round(pending.attended_qty + prepared)
            pending.status, pending.closed_at = "ATENDIDO", stamp
        if difference > EPS:
            pending_code = pending_code or next_pending_code(db, rq)
            incident = INCIDENT_CODES.get(row.reason_code, "")
            db.add(m.RqPending(rq_id=rq.id, rq_line_id=line.id, code=pending_code, kind="NO_PREPARADO",
                               origin_picking_id=picking.id, qty=difference, reason_code=row.reason_code,
                               reason=f"{incident} {row.observation}".strip(), status="ABIERTO", created_at=stamp))
    picking.finished_at = stamp
    _close_pause(db, "PICKING", picking.id, stamp)
    db.flush()
    picking.paused_seconds = pause_seconds(db, "PICKING", picking.id, stamp)
    partial = any((row.prepared_qty or 0) < row.authorized_qty - EPS for row in rows)
    picking.partial = partial and total > EPS
    elapsed = seconds_between(picking.started_at, stamp) or 0
    if total <= EPS:
        picking.status = "OBSERVADO"  # sin mercancía preparada: no se crea packing vacío
    else:
        picking.status = "FINALIZADO"
        if picking.partial and (not settings["partial_requires_authorization"] or can(user, settings, "authorize_partial")):
            picking.partial_authorized_by, picking.partial_authorized_at = actor(user), stamp
    log(db, rq.id, "PICKING_FIN", user, entity="PICKING", entity_id=picking.id, at=stamp,
        details=(f"Fin de picking: {round(elapsed / 60, 1)} min transcurridos, "
                 f"{round((elapsed - picking.paused_seconds) / 60, 1)} min efectivos. "
                 f"{'Atención parcial' if picking.partial else 'Sin mercancía preparada' if total <= EPS else 'Atención completa'}"
                 f"{f'; pendiente {pending_code}' if pending_code else ''}."))
    if picking.partial and not picking.partial_authorized_at:
        log(db, rq.id, "AUTORIZACION_SOLICITADA", user, entity="PICKING", entity_id=picking.id, at=stamp,
            details="Atención parcial pendiente de autorización del supervisor.")
    refresh_rq(db, rq, user, reason="Fin de picking")
    db.commit()
    return picking_out(db, picking)


@router.post("/pickings/{picking_id}/authorize-partial")
def authorize_partial(picking_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    require_supervisor(user, "autorizar la atención parcial")
    picking, rq = _lock_picking(db, picking_id)
    if not picking.partial or picking.partial_authorized_at:
        raise HTTPException(409, "Este picking no requiere autorización.")
    picking.partial_authorized_by, picking.partial_authorized_at = actor(user), now()
    log(db, rq.id, "AUTORIZACION_PARCIAL", user, entity="PICKING", entity_id=picking.id, details=payload.reason)
    db.commit()
    return {"ok": True}


@router.post("/pickings/{picking_id}/reopen")
def reopen_picking(picking_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    """Reapertura autorizada: revierte cantidades y pendientes del cierre, siempre que no haya packing."""
    user = current_user(request)
    require_supervisor(user, "reabrir operaciones")
    picking, rq = _lock_picking(db, picking_id)
    ensure_open(rq)
    if picking.status not in ("FINALIZADO", "OBSERVADO"):
        raise HTTPException(409, "Solo se reabre un picking finalizado.")
    if db.scalar(select(m.RqPacking.id).where(m.RqPacking.picking_id == picking.id)):
        raise HTTPException(409, "El picking ya pasó a packing: no puede reabrirse.")
    for row in db.scalars(select(m.RqPickingLine).where(m.RqPickingLine.picking_id == picking.id)):
        line = db.get(m.RqLine, row.rq_line_id)
        line.prepared_qty = qty_round(max(0, line.prepared_qty - (row.prepared_qty or 0)))
        if row.pending_id:
            pending = db.get(m.RqPending, row.pending_id)
            pending.attended_qty = qty_round(max(0, pending.attended_qty - (row.prepared_qty or 0)))
            pending.status, pending.closed_at = "EN_PREPARACION", None
    for pending in db.scalars(select(m.RqPending).where(m.RqPending.origin_picking_id == picking.id,
                                                       m.RqPending.status == "ABIERTO")):
        pending.status, pending.annul_reason, pending.closed_at = "REVERTIDO", f"Reapertura del picking: {payload.reason}", now()
    log(db, rq.id, "REAPERTURA", user, entity="PICKING", entity_id=picking.id, from_status=picking.status,
        to_status="EN_PICKING", details=payload.reason)
    picking.status, picking.finished_at, picking.partial = "EN_PICKING", None, False
    picking.partial_authorized_by, picking.partial_authorized_at = "", None
    refresh_rq(db, rq, user, reason="Reapertura")
    db.commit()
    return picking_out(db, picking)


# ================================================================ incidencias

@router.post("/incidents", status_code=201)
def create_incident(payload: IncidentIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    code = payload.code.upper()
    if code not in INCIDENT_CODES:
        raise HTTPException(422, "Código de incidencia no válido.")
    if code == "INC-010" and not norm_text(payload.detail):
        raise HTTPException(422, "La incidencia «Otros» requiere detalle.")
    rq = db.get(m.Rq, payload.rq_id)
    if rq is None:
        raise HTTPException(404, "El RQ no existe.")
    if payload.rq_line_id and (line := db.get(m.RqLine, payload.rq_line_id)) is not None and line.rq_id != rq.id:
        raise HTTPException(422, "La línea no pertenece al RQ.")
    incident = m.RqIncident(rq_id=rq.id, rq_line_id=payload.rq_line_id, stage=payload.stage.upper()[:20],
                            operation_id=payload.operation_id, code=code, detail=norm_text(payload.detail)[:1000],
                            warehouse_id=rq.origin_warehouse_id, user_name=actor(user))
    db.add(incident)
    db.flush()
    log(db, rq.id, "INCIDENCIA", user, entity=incident.stage, entity_id=payload.operation_id,
        details=f"{code} {INCIDENT_CODES[code]} {incident.detail}".strip())
    db.commit()
    return {"id": incident.id}


@router.get("/incidents")
def list_incidents(db: Session = Depends(get_db)):
    rows = db.scalars(select(m.RqIncident).order_by(m.RqIncident.id.desc()).limit(500)).all()
    numbers = dict(db.execute(select(m.Rq.id, m.Rq.number).where(m.Rq.id.in_({r.rq_id for r in rows} or {0}))).all())
    return [{"id": r.id, "rq_id": r.rq_id, "rq_number": numbers.get(r.rq_id), "code": r.code,
             "label": INCIDENT_CODES.get(r.code, r.code), "detail": r.detail, "stage": r.stage,
             "user": r.user_name, "status": r.status, "created_at": iso(r.created_at)} for r in rows]


# ================================================================ packing

def _lock_packing(db: Session, packing_id: int) -> tuple[m.RqPacking, m.Rq]:
    begin_write(db)
    packing = db.scalar(select(m.RqPacking).where(m.RqPacking.id == packing_id).with_for_update())
    if packing is None:
        raise HTTPException(404, "La operación de packing no existe.")
    rq = db.scalar(select(m.Rq).where(m.Rq.id == packing.rq_id).with_for_update())
    return packing, rq


@router.get("/packing-tray")
def packing_tray(db: Session = Depends(get_db)):
    """Pickings finalizados con mercancía preparada y operaciones de packing en curso."""
    packed = select(m.RqPacking.picking_id)
    pickings = db.scalars(select(m.RqPicking).where(m.RqPicking.status == "FINALIZADO", m.RqPicking.id.not_in(packed))
                          .order_by(m.RqPicking.finished_at)).all()
    packings = db.scalars(select(m.RqPacking).where(m.RqPacking.status.in_(("EN_PACKING", "PACKING_PAUSADO")))
                          .order_by(m.RqPacking.started_at)).all()
    rq_ids = {p.rq_id for p in pickings} | {p.rq_id for p in packings}
    rqs = {rq["id"]: rq for rq in summarize(db, db.scalars(select(m.Rq).where(m.Rq.id.in_(rq_ids or {0}))).all())}
    prepared = dict(db.execute(select(m.RqPickingLine.picking_id, func.sum(m.RqPickingLine.prepared_qty)).where(
        m.RqPickingLine.picking_id.in_([p.id for p in pickings] or [0])).group_by(m.RqPickingLine.picking_id)).all())
    return {
        "ready": [{"picking_id": p.id, "op_code": p.op_code, "rq": rqs[p.rq_id], "picker": p.user_name,
                   "finished_at": iso(p.finished_at), "partial": p.partial, "prepared_qty": qty_round(prepared.get(p.id) or 0),
                   "needs_authorization": bool(p.partial and not p.partial_authorized_at),
                   "wait_seconds": seconds_between(p.finished_at, now())} for p in pickings],
        "active": [{"id": p.id, "op_code": p.op_code, "rq": rqs[p.rq_id], "status": p.status, "user": p.user_name,
                    "user_id": p.user_id, **operation_times(db, "PACKING", p)} for p in packings],
    }


@router.post("/pickings/{picking_id}/packing")
def start_packing(picking_id: int, request: Request, db: Session = Depends(get_db)):
    """INICIAR PACKING: hereda documentación, destino y cantidades efectivamente preparadas."""
    user = current_user(request)
    picking, rq = _lock_picking(db, picking_id)
    ensure_open(rq)
    existing = db.scalar(select(m.RqPacking).where(m.RqPacking.picking_id == picking.id))
    if existing:
        if existing.user_id == user.id and existing.status in ("EN_PACKING", "PACKING_PAUSADO"):
            return {"packing_id": existing.id, "resumed": True}
        raise HTTPException(409, f"El packing ya fue iniciado por {existing.user_name}.")
    if picking.status != "FINALIZADO":
        raise HTTPException(409, "No hay cantidades preparadas para embalar.")
    if picking.partial and not picking.partial_authorized_at:
        raise HTTPException(409, "La atención parcial espera la autorización de un supervisor.")
    stamp = now()
    packing = m.RqPacking(rq_id=rq.id, picking_id=picking.id, op_code=picking.op_code, status="EN_PACKING",
                          user_id=user.id, user_name=actor(user), started_at=stamp)
    db.add(packing)
    db.flush()
    log(db, rq.id, "PACKING_INICIO", user, entity="PACKING", entity_id=packing.id, at=stamp,
        details=f"Inicio de packing por {actor(user)}.")
    refresh_rq(db, rq, user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Otro usuario inició el packing de esta operación.")
    return {"packing_id": packing.id, "resumed": False}


def _prepared_by_line(db: Session, picking_id: int) -> dict[int, float]:
    return {row.rq_line_id: row.prepared_qty or 0 for row in db.scalars(
        select(m.RqPickingLine).where(m.RqPickingLine.picking_id == picking_id)) if (row.prepared_qty or 0) > EPS}


def packing_out(db: Session, packing: m.RqPacking) -> dict:
    rq = db.get(m.Rq, packing.rq_id)
    detail = rq_detail(rq.id, db)
    lines = {line["id"]: line for line in detail["detail"]}
    prepared = _prepared_by_line(db, packing.picking_id)
    packages = db.scalars(select(m.RqPackage).where(m.RqPackage.packing_id == packing.id).order_by(m.RqPackage.seq)).all()
    contents = defaultdict(list)
    for row in db.scalars(select(m.RqPackageLine).where(m.RqPackageLine.package_id.in_([p.id for p in packages] or [0]))):
        contents[row.package_id].append({"rq_line_id": row.rq_line_id, "qty": row.qty})
    labels = {p["id"]: p["labels"] for p in detail["packages"]}
    return {
        "id": packing.id, "picking_id": packing.picking_id, "op_code": packing.op_code, "status": packing.status,
        "user": packing.user_name, "user_id": packing.user_id, "packages_count": packing.packages_count,
        "gross_weight": packing.gross_weight, "package_type": packing.package_type,
        "temp_location": packing.temp_location, "observations": packing.observations,
        **operation_times(db, "PACKING", packing),
        "prepared": [{**lines[line_id], "prepared_in_operation": qty} for line_id, qty in prepared.items()],
        "packages": [{"id": p.id, "code": p.code, "seq": p.seq, "weight": p.weight, "status": p.status,
                      "schedule_id": p.schedule_id, "contents": contents.get(p.id, []),
                      "labels": labels.get(p.id, [])} for p in packages],
        "labels_data": [label for label in detail["labels_data"] if any(p.id == label["package_id"] for p in packages)],
        "rq": detail,
        "evidences": [ev for ev in detail["evidences"] if ev["stage"] in ("PACKING", "ETIQUETADO") and ev["operation_id"] == packing.id],
    }


@router.get("/packings/{packing_id}")
def get_packing(packing_id: int, db: Session = Depends(get_db)):
    packing = db.get(m.RqPacking, packing_id)
    if packing is None:
        raise HTTPException(404, "La operación de packing no existe.")
    return packing_out(db, packing)


def _invalidate_package(db: Session, package: m.RqPackage, reason: str):
    package.status = "INVALIDADO"
    for label in db.scalars(select(m.RqLabel).where(m.RqLabel.package_id == package.id, m.RqLabel.status == "VIGENTE")):
        label.status, label.invalidated_at, label.invalidated_reason = "INVALIDADA", now(), reason


def _new_label(db: Session, package: m.RqPackage, visible: str, user):
    version = (db.scalar(select(func.max(m.RqLabel.version)).where(m.RqLabel.package_id == package.id)) or 0) + 1
    db.add(m.RqLabel(package_id=package.id, version=version, token=secrets.token_urlsafe(12), visible_number=visible,
                     status="VIGENTE", created_by=actor(user)))


def _sync_packages(db: Session, packing: m.RqPacking, rq: m.Rq, count: int, user) -> bool:
    """Ajusta los bultos al número registrado. Si cambia el total, invalida las etiquetas afectadas y las regenera.
    Nunca reutiliza identificadores invalidados."""
    active = db.scalars(select(m.RqPackage).where(m.RqPackage.packing_id == packing.id, m.RqPackage.status == "VIGENTE")
                        .order_by(m.RqPackage.seq)).all()
    if count == len(active):
        return False
    if any(p.schedule_id for p in active):
        raise HTTPException(409, "Hay bultos ya programados: retíralos de la programación antes de cambiar la cantidad.")
    reason = f"Cambio de bultos: {len(active)} → {count}."
    for package in active[count:]:
        _invalidate_package(db, package, reason)
    kept = active[:count]
    max_seq = db.scalar(select(func.max(m.RqPackage.seq)).where(m.RqPackage.packing_id == packing.id)) or 0
    prefix = f"{rq.number}-{packing.op_code + '-' if packing.op_code else ''}"
    for _ in range(count - len(kept)):
        max_seq += 1
        package = m.RqPackage(packing_id=packing.id, rq_id=rq.id, code=f"{prefix}B{max_seq:02d}", seq=max_seq)
        db.add(package)
        kept.append(package)
    db.flush()
    for index, package in enumerate(kept, start=1):
        for label in db.scalars(select(m.RqLabel).where(m.RqLabel.package_id == package.id, m.RqLabel.status == "VIGENTE")):
            label.status, label.invalidated_at, label.invalidated_reason = "INVALIDADA", now(), reason
        _new_label(db, package, f"BULTO {index}/{count}", user)
    log(db, rq.id, "ETIQUETAS_GENERADAS", user, entity="PACKING", entity_id=packing.id,
        details=f"{count} etiqueta(s) vigente(s). {reason if active else ''}".strip())
    return True


@router.put("/packings/{packing_id}")
def save_packing(packing_id: int, payload: PackingSaveIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    packing, rq = _lock_packing(db, packing_id)
    if packing.status not in ("EN_PACKING", "PACKING_PAUSADO"):
        raise HTTPException(409, "El packing está cerrado: la edición requiere reapertura autorizada.")
    _owner_or_supervisor(user, packing, "packing")
    if payload.gross_weight is not None and payload.gross_weight <= 0:
        raise HTTPException(422, "El peso bruto debe ser mayor que cero.")
    if payload.package_type and payload.package_type not in PACKAGE_TYPES:
        raise HTTPException(422, "Tipo de embalaje no válido.")
    packing.gross_weight = payload.gross_weight
    packing.package_type = payload.package_type
    packing.temp_location = norm_text(payload.temp_location)[:80]
    packing.observations = norm_text(payload.observations)[:1000]
    _sync_packages(db, packing, rq, payload.packages_count, user)
    packing.packages_count = payload.packages_count
    db.flush()
    if payload.packages is not None:
        prepared = _prepared_by_line(db, packing.picking_id)
        packages = {p.seq: p for p in db.scalars(select(m.RqPackage).where(
            m.RqPackage.packing_id == packing.id, m.RqPackage.status == "VIGENTE"))}
        totals = defaultdict(float)
        for item in payload.packages:
            package = packages.get(item.seq)
            if package is None:
                continue
            if item.weight is not None and item.weight <= 0:
                raise HTTPException(422, f"{package.code}: el peso debe ser mayor que cero.")
            package.weight = item.weight
            for old in db.scalars(select(m.RqPackageLine).where(m.RqPackageLine.package_id == package.id)):
                db.delete(old)
            for content in item.contents:
                if content.qty <= 0:
                    continue
                if content.rq_line_id not in prepared:
                    raise HTTPException(422, f"{package.code}: la línea no forma parte de lo preparado.")
                totals[content.rq_line_id] += content.qty
                db.add(m.RqPackageLine(package_id=package.id, rq_line_id=content.rq_line_id, qty=content.qty))
        over = [line_id for line_id, total in totals.items() if total > prepared[line_id] + EPS]
        if over:
            raise HTTPException(422, "El contenido de los bultos supera la cantidad preparada de una línea.")
    log(db, rq.id, "PACKING_AVANCE", user, entity="PACKING", entity_id=packing.id,
        details=f"{packing.packages_count} bulto(s), {packing.gross_weight or 'sin'} kg.")
    db.commit()
    return packing_out(db, packing)


@router.post("/packings/{packing_id}/pause")
def pause_packing(packing_id: int, payload: PauseIn, request: Request, db: Session = Depends(get_db)):
    return _pause("PACKING", packing_id, payload, request, db)


@router.post("/packings/{packing_id}/resume")
def resume_packing(packing_id: int, request: Request, db: Session = Depends(get_db)):
    return _resume("PACKING", packing_id, request, db)


@router.post("/packings/{packing_id}/finish")
def finish_packing(packing_id: int, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    settings = get_settings(db)
    packing, rq = _lock_packing(db, packing_id)
    if packing.status == "FINALIZADO":
        return packing_out(db, packing)
    if packing.status == "PACKING_PAUSADO":
        raise HTTPException(409, "Reanuda el packing antes de finalizarlo.")
    if packing.status != "EN_PACKING":
        raise HTTPException(409, "El packing no está en ejecución.")
    _owner_or_supervisor(user, packing, "packing")
    problems = []
    packages = db.scalars(select(m.RqPackage).where(m.RqPackage.packing_id == packing.id, m.RqPackage.status == "VIGENTE")).all()
    if packing.packages_count < 1 or not packages:
        problems.append("registra al menos un bulto")
    if not packing.gross_weight or packing.gross_weight <= 0:
        problems.append("registra el peso bruto total")
    if not packing.package_type:
        problems.append("indica el tipo de embalaje")
    if settings["packing_evidence_required"] and not db.scalar(select(func.count()).select_from(m.RqEvidence).where(
            m.RqEvidence.stage == "PACKING", m.RqEvidence.operation_id == packing.id)):
        problems.append("adjunta la evidencia fotográfica")
    weights = [p.weight for p in packages]
    if all(w is not None for w in weights) and packages and sum(weights) > (packing.gross_weight or 0) * 1.02 + EPS:
        problems.append("la suma de pesos por bulto supera el peso bruto")
    prepared = _prepared_by_line(db, packing.picking_id)
    contents = db.execute(select(m.RqPackageLine.rq_line_id, func.sum(m.RqPackageLine.qty)).where(
        m.RqPackageLine.package_id.in_([p.id for p in packages] or [0])).group_by(m.RqPackageLine.rq_line_id)).all()
    if settings["package_content_required"] or contents:
        packed = dict(contents)
        if any(abs(packed.get(line_id, 0) - qty) > EPS for line_id, qty in prepared.items()):
            problems.append("el contenido por bulto debe coincidir con lo preparado en cada línea")
    if problems:
        raise HTTPException(422, "No se puede finalizar: " + "; ".join(problems) + ".")
    stamp = now()
    _close_pause(db, "PACKING", packing.id, stamp)
    db.flush()
    packing.paused_seconds = pause_seconds(db, "PACKING", packing.id, stamp)
    packing.status, packing.finished_at = "FINALIZADO", stamp
    elapsed = seconds_between(packing.started_at, stamp) or 0
    log(db, rq.id, "PACKING_FIN", user, entity="PACKING", entity_id=packing.id, at=stamp,
        details=f"Fin de packing: {round(elapsed / 60, 1)} min, {len(packages)} bulto(s), {packing.gross_weight} kg.")
    refresh_rq(db, rq, user, reason="Fin de packing")
    db.commit()
    return packing_out(db, packing)


@router.post("/packings/{packing_id}/reopen")
def reopen_packing(packing_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    require_supervisor(user, "reabrir operaciones")
    packing, rq = _lock_packing(db, packing_id)
    ensure_open(rq)
    if packing.status != "FINALIZADO":
        raise HTTPException(409, "Solo se reabre un packing finalizado.")
    if db.scalar(select(func.count()).select_from(m.RqPackage).where(
            m.RqPackage.packing_id == packing.id, or_(m.RqPackage.schedule_id.is_not(None), m.RqPackage.status != "VIGENTE"),
            m.RqPackage.status != "INVALIDADO")):
        raise HTTPException(409, "Hay bultos programados o despachados: no se puede reabrir el packing.")
    log(db, rq.id, "REAPERTURA", user, entity="PACKING", entity_id=packing.id, from_status="FINALIZADO",
        to_status="EN_PACKING", details=payload.reason)
    packing.status, packing.finished_at = "EN_PACKING", None
    refresh_rq(db, rq, user, reason="Reapertura de packing")
    db.commit()
    return packing_out(db, packing)


# ================================================================ etiquetas

@router.post("/labels/print")
def print_labels(payload: PrintIn, request: Request, db: Session = Depends(get_db)):
    """Registra la solicitud de impresión. No afirma la impresión física: solo la solicitud."""
    user = current_user(request)
    kind = payload.kind.upper()
    if kind not in ("IMPRESION", "REIMPRESION", "PDF"):
        raise HTTPException(422, "Tipo de impresión no válido.")
    labels = db.scalars(select(m.RqLabel).where(m.RqLabel.id.in_(payload.label_ids))).all()
    if len(labels) != len(set(payload.label_ids)):
        raise HTTPException(404, "Alguna etiqueta no existe.")
    if any(label.status != "VIGENTE" for label in labels):
        raise HTTPException(409, "Solo se imprimen etiquetas vigentes.")
    reprint = kind == "REIMPRESION" or any(label.print_count > 0 for label in labels)
    if reprint:
        if not can(user, get_settings(db), "reprint"):
            raise HTTPException(403, "No tienes permiso para reimprimir etiquetas.")
        if len(norm_text(payload.reason)) < 3:
            raise HTTPException(422, "Indica el motivo de la reimpresión.")
    whs, subs = _places(db)
    result = []
    for label in labels:
        package = db.get(m.RqPackage, label.package_id)
        packing = db.get(m.RqPacking, package.packing_id)
        rq = db.get(m.Rq, package.rq_id)
        label.print_count += 1
        db.add(m.RqPrint(label_id=label.id, kind="REIMPRESION" if reprint else kind, reason=norm_text(payload.reason)[:500],
                         status="SOLICITADA", user_name=actor(user)))
        log(db, rq.id, "ETIQUETA_REIMPRESION" if reprint else "ETIQUETA_IMPRESION", user, entity="BULTO", entity_id=package.id,
            details=f"{package.code} v{label.version}{': ' + payload.reason if reprint else ''} (solicitud registrada).")
        result.append(label_payload(db, rq, packing, package, label, whs, subs))
    db.commit()
    return {"labels": result, "message": f"Solicitud de {'reimpresión' if reprint else 'impresión'} registrada para {len(result)} etiqueta(s)."}


@router.get("/labels/lookup")
def lookup_label(code: str, db: Session = Depends(get_db)):
    """Consulta por QR de etiqueta (identificador opaco) o código de bulto; valida que la etiqueta esté vigente."""
    label, package = _resolve_package(db, code)
    rq = db.get(m.Rq, package.rq_id)
    whs, subs = _places(db)
    packing = db.get(m.RqPacking, package.packing_id)
    current = db.scalar(select(m.RqLabel).where(m.RqLabel.package_id == package.id, m.RqLabel.status == "VIGENTE"))
    return {"valid": bool(label and label.status == "VIGENTE" and package.status != "INVALIDADO"),
            "label_status": label.status if label else "SIN_ETIQUETA", "package": {
                "code": package.code, "status": package.status, "weight": package.weight},
            "label": label_payload(db, rq, packing, package, current, whs, subs) if current else None,
            "rq": summarize(db, [rq])[0],
            "events": [{"event": ev.event, "details": ev.details, "user": ev.user_name, "created_at": iso(ev.created_at)}
                       for ev in db.scalars(select(m.RqEvent).where(m.RqEvent.rq_id == rq.id).order_by(m.RqEvent.id.desc()).limit(15))]}


def _resolve_package(db: Session, code: str) -> tuple[m.RqLabel | None, m.RqPackage]:
    text = norm_text(code)
    if text.upper().startswith(QR_PREFIX.upper()):
        label = db.scalar(select(m.RqLabel).where(m.RqLabel.token == text[len(QR_PREFIX):]))
        if label is None:
            raise HTTPException(404, "La etiqueta no existe.")
        return label, db.get(m.RqPackage, label.package_id)
    package = db.scalar(select(m.RqPackage).where(m.RqPackage.code == text.upper()))
    if package is None:
        raise HTTPException(404, "No se encontró un bulto con ese código.")
    label = db.scalar(select(m.RqLabel).where(m.RqLabel.package_id == package.id).order_by(m.RqLabel.version.desc()))
    return label, package


# ================================================================ pendientes

@router.get("/pendings")
def list_pendings(status: str = "abiertos", db: Session = Depends(get_db)):
    statement = select(m.RqPending).order_by(m.RqPending.created_at)
    if status == "abiertos":
        statement = statement.where(m.RqPending.status.in_(("ABIERTO", "EN_PREPARACION")))
    elif status:
        statement = statement.where(m.RqPending.status == status.upper())
    rows = db.scalars(statement.limit(1000)).all()
    lines = {line.id: line for line in db.scalars(select(m.RqLine).where(m.RqLine.id.in_({r.rq_line_id for r in rows} or {0})))}
    rqs = {rq.id: rq for rq in db.scalars(select(m.Rq).where(m.Rq.id.in_({r.rq_id for r in rows} or {0})))}
    summaries = {row["id"]: row for row in summarize(db, list(rqs.values()))}
    stock_cache, own = {}, mrp.holds(db, rqs)
    result = []
    for row in rows:
        rq = rqs[row.rq_id]
        line = lines.get(row.rq_line_id)
        key = (rq.origin_warehouse_id, rq.origin_subwarehouse_id)
        if key not in stock_cache:
            codes = {lines[r.rq_line_id].code for r in rows if r.rq_line_id in lines and
                     (rqs[r.rq_id].origin_warehouse_id, rqs[r.rq_id].origin_subwarehouse_id) == key}
            stock_cache[key] = stock_snapshot(db, key[0], key[1], codes)
        info = stock_cache[key]["items"].get(line.code if line else "", {})
        out = pending_out(row, line)
        free = info.get("free")
        available = None if free is None else max(0.0, qty_round(free + own.get((rq.id, mrp_core.key(line.code)), (0, 0))[0]))
        out.update(rq=summaries[rq.id], stock_available=available,
                   stock_ready=available is not None and out["balance"] > 0 and available >= out["balance"])
        result.append(out)
    return result


@router.patch("/pendings/{pending_id}")
def update_pending(pending_id: int, payload: PendingPatchIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    pending = db.get(m.RqPending, pending_id)
    if pending is None:
        raise HTTPException(404, "El pendiente no existe.")
    try:
        estimated = parse_date(payload.estimated_date)
    except ValueError as error:
        raise HTTPException(422, str(error))
    pending.responsible, pending.estimated_date = norm_text(payload.responsible)[:120], estimated
    log(db, pending.rq_id, "PENDIENTE_PLAN", user, entity="PENDIENTE", entity_id=pending.id,
        details=f"{pending.code}: responsable {pending.responsible or 'N/D'}, fecha estimada {estimated or 'N/D'}.")
    db.commit()
    return {"ok": True}


@router.post("/pendings/{pending_id}/annul")
def annul_pending(pending_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    if not can(user, get_settings(db), "annul_pending"):
        raise HTTPException(403, "La anulación de saldos requiere aprobación de un supervisor.")
    mrp.lock(db)
    pending = db.get(m.RqPending, pending_id)
    if pending is None:
        raise HTTPException(404, "El pendiente no existe.")
    rq = lock_rq(db, pending.rq_id)
    pending = db.get(m.RqPending, pending_id)
    if pending.status != "ABIERTO":
        raise HTTPException(409, "Solo se anula un pendiente abierto (no en preparación).")
    balance = qty_round(pending.qty - pending.attended_qty - pending.annulled_qty)
    line = db.get(m.RqLine, pending.rq_line_id)
    pending.annulled_qty = qty_round(pending.annulled_qty + balance)
    pending.status, pending.annul_reason, pending.annulled_by, pending.closed_at = "ANULADO", payload.reason, actor(user), now()
    line.annulled_qty = qty_round(line.annulled_qty + balance)
    if pending.kind == "NO_ENTREGADO":
        # Mercancía despachada no recibida: el saldo anulado deja de exigir entrega.
        line.dispatched_qty = qty_round(max(line.delivered_qty, line.dispatched_qty - balance))
    log(db, rq.id, "SALDO_ANULADO", user, entity="PENDIENTE", entity_id=pending.id,
        details=f"{pending.code}: {balance} {line.unit} del ítem {line.item}. Motivo: {payload.reason}")
    mrp.balance_annulled(db, user, rq, line, balance, payload.reason, left_warehouse=pending.kind == "NO_ENTREGADO")
    refresh_rq(db, rq, user, reason="Anulación de saldo")
    db.commit()
    return {"ok": True}


@router.post("/{rq_id:int}/regularize")
def regularize(rq_id: int, payload: RegularizeIn, request: Request, db: Session = Depends(get_db)):
    """Nueva orden de picking por el saldo autorizado. Reserva los pendientes para que otra orden no los prepare."""
    user = current_user(request)
    mrp.lock(db)
    rq = lock_rq(db, rq_id)
    ensure_open(rq)
    if db.scalar(select(func.count()).select_from(m.RqPicking).where(m.RqPicking.rq_id == rq.id,
                                                                     m.RqPicking.status.in_(ACTIVE_PICKING))):
        raise HTTPException(409, "El RQ ya tiene un picking en curso.")
    pendings = db.scalars(select(m.RqPending).where(m.RqPending.id.in_(payload.pending_ids)).with_for_update()).all()
    if len(pendings) != len(set(payload.pending_ids)) or any(p.rq_id != rq.id for p in pendings):
        raise HTTPException(422, "Los pendientes no pertenecen a este RQ.")
    if any(p.status != "ABIERTO" for p in pendings):
        raise HTTPException(409, "Algún pendiente ya está en preparación, atendido o anulado.")
    if len({p.rq_line_id for p in pendings}) != len(pendings):
        raise HTTPException(422, "Selecciona un solo pendiente por línea en cada regularización.")
    stamp = now()
    sequence = (db.scalar(select(func.max(m.RqPicking.sequence)).where(m.RqPicking.rq_id == rq.id)) or 0) + 1
    op_code = sorted(p.code for p in pendings)[0].rsplit("-", 1)[-1]
    if db.scalar(select(func.count()).select_from(m.RqPicking).where(m.RqPicking.rq_id == rq.id, m.RqPicking.op_code == op_code)):
        op_code = f"{op_code}R{sequence}"
    picking = m.RqPicking(rq_id=rq.id, sequence=sequence, op_code=op_code, status="EN_PICKING", user_id=user.id,
                          user_name=actor(user), started_at=stamp,
                          queue_seconds=seconds_between(min(p.created_at for p in pendings), stamp))
    db.add(picking)
    db.flush()
    for pending in pendings:
        balance = qty_round(pending.qty - pending.attended_qty - pending.annulled_qty)
        db.add(m.RqPickingLine(picking_id=picking.id, rq_line_id=pending.rq_line_id, pending_id=pending.id, authorized_qty=balance))
        pending.status = "EN_PREPARACION"
    mrp.started(db, user, rq, {p.rq_line_id: qty_round(p.qty - p.attended_qty - p.annulled_qty) for p in pendings})
    log(db, rq.id, "REGULARIZACION_INICIO", user, entity="PICKING", entity_id=picking.id, at=stamp,
        details=f"Picking de regularización {op_code}: {len(pendings)} línea(s).")
    refresh_rq(db, rq, user, reason="Regularización de pendiente")
    db.commit()
    return {"picking_id": picking.id}


# ================================================================ programación

@router.get("/schedules/candidates")
def schedule_candidates(db: Session = Depends(get_db)):
    """RQ embalados con bultos vigentes aún no programados."""
    packings = db.scalars(select(m.RqPacking).where(m.RqPacking.status == "FINALIZADO", m.RqPacking.id.in_(
        select(m.RqPackage.packing_id).where(m.RqPackage.status == "VIGENTE", m.RqPackage.schedule_id.is_(None))))).all()
    rqs = {rq["id"]: rq for rq in summarize(db, db.scalars(select(m.Rq).where(m.Rq.id.in_({p.rq_id for p in packings} or {0}),
                                                                            m.Rq.status != "ANULADO")).all())}
    counts = dict(db.execute(select(m.RqPackage.packing_id, func.count()).where(
        m.RqPackage.packing_id.in_([p.id for p in packings] or [0]), m.RqPackage.status == "VIGENTE",
        m.RqPackage.schedule_id.is_(None)).group_by(m.RqPackage.packing_id)).all())
    return [{"packing_id": p.id, "op_code": p.op_code, "rq": rqs[p.rq_id], "packages": counts.get(p.id, 0),
             "gross_weight": p.gross_weight, "package_type": p.package_type, "temp_location": p.temp_location,
             "packed_at": iso(p.finished_at), "wait_seconds": seconds_between(p.finished_at, now())}
            for p in packings if p.rq_id in rqs]


def schedule_out(db: Session, schedule: m.RqSchedule) -> dict:
    items = db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.schedule_id == schedule.id)).all()
    rqs = {rq["id"]: rq for rq in summarize(db, db.scalars(select(m.Rq).where(m.Rq.id.in_({i.rq_id for i in items} or {0}))).all())}
    packages = db.scalars(select(m.RqPackage).where(m.RqPackage.schedule_id == schedule.id).order_by(m.RqPackage.code)).all()
    packings = {p.id: p for p in db.scalars(select(m.RqPacking).where(m.RqPacking.id.in_([i.packing_id for i in items] or [0])))}
    deliveries = {d.schedule_item_id: d for d in db.scalars(select(m.RqDelivery).where(
        m.RqDelivery.schedule_item_id.in_([i.id for i in items] or [0])))}
    overdue = schedule.status == "PROGRAMADO" and as_utc(schedule.scheduled_departure) < now()
    all_packages = packages
    return {
        "id": schedule.id, "number": schedule.number, "status": schedule.status, "overdue": overdue,
        "scheduled_departure": iso(schedule.scheduled_departure), "estimated_delivery": schedule.estimated_delivery,
        "modality": schedule.modality, "vehicle": schedule.vehicle, "driver": schedule.driver, "carrier": schedule.carrier,
        "observations": schedule.observations, "history": loads(schedule.history_json, []),
        "created_by": schedule.created_by, "created_at": iso(schedule.created_at), "departed_at": iso(schedule.departed_at),
        "departed_by": schedule.departed_by, "partial_departure_reason": schedule.partial_departure_reason,
        "items": [{"id": item.id, "rq": rqs.get(item.rq_id), "packing_id": item.packing_id, "status": item.status,
                   "op_code": packings[item.packing_id].op_code if item.packing_id in packings else "",
                   "gross_weight": packings[item.packing_id].gross_weight if item.packing_id in packings else None,
                   "dispatched": {int(k): v for k, v in loads(item.dispatched_json, {}).items()},
                   "dispatched_packages": item.dispatched_packages,
                   "delivery": {"received_at": iso(deliveries[item.id].received_at), "receiver": deliveries[item.id].receiver,
                                "status": deliveries[item.id].status, "packages_received": deliveries[item.id].packages_received,
                                "observations": deliveries[item.id].observations} if item.id in deliveries else None}
                  for item in items],
        "packages": [{"id": p.id, "code": p.code, "rq_id": p.rq_id, "packing_id": p.packing_id, "status": p.status,
                      "weight": p.weight, "loaded": p.loaded_at is not None, "loaded_at": iso(p.loaded_at),
                      "dispatched_at": iso(p.dispatched_at), "received_at": iso(p.received_at)} for p in all_packages],
        "totals": {"rq": len({i.rq_id for i in items if i.status != "RETIRADO"}),
                   "packages": len([p for p in all_packages if p.status != "INVALIDADO"]),
                   "loaded": len([p for p in packages if p.loaded_at]),
                   "weight": qty_round(sum((packings[i.packing_id].gross_weight or 0) for i in items
                                           if i.packing_id in packings and i.status != "RETIRADO"))},
    }


@router.get("/schedules")
def list_schedules(status: str = "", db: Session = Depends(get_db)):
    statement = select(m.RqSchedule).order_by(m.RqSchedule.scheduled_departure.desc()).limit(300)
    if status:
        statement = statement.where(m.RqSchedule.status.in_(status.split(",")))
    return [schedule_out(db, schedule) for schedule in db.scalars(statement)]


@router.get("/schedules/{schedule_id}")
def get_schedule(schedule_id: int, db: Session = Depends(get_db)):
    schedule = db.get(m.RqSchedule, schedule_id)
    if schedule is None:
        raise HTTPException(404, "La programación no existe.")
    return schedule_out(db, schedule)


def _lock_schedule(db: Session, schedule_id: int) -> m.RqSchedule:
    begin_write(db)
    schedule = db.scalar(select(m.RqSchedule).where(m.RqSchedule.id == schedule_id).with_for_update())
    if schedule is None:
        raise HTTPException(404, "La programación no existe.")
    return schedule


@router.post("/schedules", status_code=201)
def create_schedule(payload: ScheduleIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    if not can(user, get_settings(db), "schedule"):
        raise HTTPException(403, "No tienes permiso para programar despachos.")
    begin_write(db)
    packings = db.scalars(select(m.RqPacking).where(m.RqPacking.id.in_(payload.packing_ids)).with_for_update()).all()
    if len(packings) != len(set(payload.packing_ids)):
        raise HTTPException(404, "Alguna operación embalada no existe.")
    stamp = now()
    schedule = m.RqSchedule(number=f"TMP-{secrets.token_hex(8)}", status="PROGRAMADO",
                            scheduled_departure=as_utc(payload.scheduled_departure),
                            estimated_delivery=payload.estimated_delivery[:20], modality=norm_text(payload.modality)[:30] or "PROPIO",
                            vehicle=norm_text(payload.vehicle)[:40], driver=norm_text(payload.driver)[:120],
                            carrier=norm_text(payload.carrier)[:160], observations=norm_text(payload.observations)[:1000],
                            created_by=actor(user), created_at=stamp)
    db.add(schedule)
    db.flush()
    schedule.number = f"PRG-{schedule.id:06d}"
    touched = {}
    for packing in packings:
        rq = db.scalar(select(m.Rq).where(m.Rq.id == packing.rq_id).with_for_update())
        ensure_open(rq)
        if packing.status != "FINALIZADO":
            raise HTTPException(409, f"{rq.number}: el packing no está finalizado.")
        free = db.scalars(select(m.RqPackage).where(m.RqPackage.packing_id == packing.id, m.RqPackage.status == "VIGENTE",
                                                    m.RqPackage.schedule_id.is_(None))).all()
        if not free:
            raise HTTPException(409, f"{rq.number}: no tiene bultos pendientes de programar.")
        for package in free:
            package.schedule_id, package.loaded_at = schedule.id, None
        db.add(m.RqScheduleItem(schedule_id=schedule.id, rq_id=rq.id, packing_id=packing.id, status="PROGRAMADO"))
        log(db, rq.id, "PROGRAMACION", user, entity="PROGRAMACION", entity_id=schedule.id, at=stamp,
            details=f"{schedule.number}: salida {payload.scheduled_departure.isoformat()}, {len(free)} bulto(s).")
        touched[rq.id] = rq
    db.flush()
    for rq in touched.values():
        refresh_rq(db, rq, user, reason=f"Programación {schedule.number}")
    db.commit()
    return schedule_out(db, schedule)


@router.post("/schedules/{schedule_id}/reschedule")
def reschedule(schedule_id: int, payload: RescheduleIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    if not can(user, get_settings(db), "schedule"):
        raise HTTPException(403, "No tienes permiso para programar despachos.")
    schedule = _lock_schedule(db, schedule_id)
    if schedule.status != "PROGRAMADO":
        raise HTTPException(409, "Solo se reprograma un despacho que no ha salido.")
    history = loads(schedule.history_json, [])
    history.append({"previous": iso(schedule.scheduled_departure), "new": iso(as_utc(payload.scheduled_departure)),
                    "reason": payload.reason, "user": actor(user), "at": iso(now()),
                    "vehicle": schedule.vehicle, "driver": schedule.driver})
    schedule.history_json = dumps(history)
    schedule.scheduled_departure = as_utc(payload.scheduled_departure)
    if payload.estimated_delivery:
        schedule.estimated_delivery = payload.estimated_delivery[:20]
    if payload.vehicle is not None:
        schedule.vehicle = norm_text(payload.vehicle)[:40]
    if payload.driver is not None:
        schedule.driver = norm_text(payload.driver)[:120]
    for item in db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.schedule_id == schedule.id)):
        log(db, item.rq_id, "REPROGRAMACION", user, entity="PROGRAMACION", entity_id=schedule.id,
            details=f"{schedule.number}: nueva salida {payload.scheduled_departure.isoformat()}. Motivo: {payload.reason}")
    db.commit()
    return schedule_out(db, schedule)


@router.post("/schedules/{schedule_id}/cancel")
def cancel_schedule(schedule_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    if not can(user, get_settings(db), "schedule"):
        raise HTTPException(403, "No tienes permiso para programar despachos.")
    schedule = _lock_schedule(db, schedule_id)
    if schedule.status != "PROGRAMADO":
        raise HTTPException(409, "Solo se anula una programación que no ha salido.")
    for package in db.scalars(select(m.RqPackage).where(m.RqPackage.schedule_id == schedule.id)):
        package.schedule_id, package.loaded_at = None, None
    rqs = []
    for item in db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.schedule_id == schedule.id)):
        item.status = "RETIRADO"
        rqs.append(db.get(m.Rq, item.rq_id))
        log(db, item.rq_id, "PROGRAMACION_ANULADA", user, entity="PROGRAMACION", entity_id=schedule.id, details=payload.reason)
    schedule.status = "ANULADO"
    db.flush()
    for rq in rqs:
        refresh_rq(db, rq, user, reason="Programación anulada")
    db.commit()
    return schedule_out(db, schedule)


# ================================================================ distribución

@router.post("/schedules/{schedule_id}/scan")
def scan_package(schedule_id: int, payload: LoadScanIn, request: Request, db: Session = Depends(get_db)):
    """Valida un bulto en la carga: etiqueta vigente, pertenencia a la programación y destino. Bloquea duplicados."""
    user = current_user(request)
    schedule = _lock_schedule(db, schedule_id)
    if schedule.status != "PROGRAMADO":
        raise HTTPException(409, "La programación ya salió o fue anulada.")
    try:
        label, package = _resolve_package(db, payload.code)
    except HTTPException as error:
        return {"ok": False, "level": "error", "message": error.detail}
    if label is None or label.status != "VIGENTE" or package.status == "INVALIDADO":
        return {"ok": False, "level": "error", "message": f"{package.code}: etiqueta invalidada (versión anterior). Usa la etiqueta vigente."}
    if package.schedule_id != schedule.id:
        rq = db.get(m.Rq, package.rq_id)
        dests = {item.rq_id for item in db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.schedule_id == schedule.id))}
        dest_ids = {db.get(m.Rq, rq_id).dest_warehouse_id for rq_id in dests}
        other_dest = rq.dest_warehouse_id not in dest_ids
        _raise_alert(db, f"BULTO_INCORRECTO:{schedule.id}:{package.id}", "BULTO_INCORRECTO", "ALTA", rq.id, package.code,
                     f"{package.code} no corresponde a {schedule.number}{' (otro destino)' if other_dest else ''}.", actor(user))
        db.commit()
        return {"ok": False, "level": "error",
                "message": f"{package.code} no pertenece a {schedule.number}{': es de otro destino' if other_dest else ''}. Bulto bloqueado."}
    if package.loaded_at is not None:
        return {"ok": False, "level": "warning", "message": f"{package.code} ya fue validado: bulto duplicado."}
    package.loaded_at = now()
    log(db, package.rq_id, "BULTO_VALIDADO", user, entity="BULTO", entity_id=package.id, details=f"{package.code} cargado en {schedule.number}.")
    db.commit()
    return {"ok": True, "level": "success", "message": f"{package.code} validado.", "schedule": schedule_out(db, schedule)}


@router.post("/schedules/{schedule_id}/depart")
def depart(schedule_id: int, payload: DepartIn, request: Request, db: Session = Depends(get_db)):
    """Confirma la salida real. Si faltan bultos exige autorización de salida parcial; los no cargados vuelven a programación."""
    user = current_user(request)
    mrp.lock(db)
    schedule = _lock_schedule(db, schedule_id)
    if schedule.status == "EN_RUTA":
        return schedule_out(db, schedule)
    if schedule.status != "PROGRAMADO":
        raise HTTPException(409, "La programación no está pendiente de salida.")
    packages = db.scalars(select(m.RqPackage).where(m.RqPackage.schedule_id == schedule.id)).all()
    loaded = [p for p in packages if p.loaded_at]
    missing = [p for p in packages if not p.loaded_at]
    if not loaded:
        raise HTTPException(422, "Escanea los bultos antes de confirmar la salida.")
    if missing:
        if not can(user, get_settings(db), "partial_departure"):
            raise HTTPException(403, f"Faltan {len(missing)} bulto(s). La salida parcial requiere autorización de un supervisor.")
        if len(norm_text(payload.partial_reason)) < 3:
            raise HTTPException(422, "Indica el motivo de la salida parcial.")
    stamp = now()
    for package in missing:
        package.schedule_id, package.loaded_at = None, None
    for package in loaded:
        package.status, package.dispatched_at = "DESPACHADO", stamp
    touched = {}
    for item in db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.schedule_id == schedule.id)):
        item_packages = [p for p in loaded if p.packing_id == item.packing_id]
        rq = db.scalar(select(m.Rq).where(m.Rq.id == item.rq_id).with_for_update())
        if not item_packages:
            item.status = "RETIRADO"
            touched[rq.id] = rq
            continue
        quantities = _dispatch_quantities(db, item, item_packages)
        for line_id, qty in quantities.items():
            line = db.get(m.RqLine, line_id)
            line.dispatched_qty = qty_round(line.dispatched_qty + qty)
        item.dispatched_json = dumps({str(k): v for k, v in quantities.items()})
        item.dispatched_packages = len(item_packages)
        item.status = "EN_RUTA"
        mrp.dispatched(db, user, rq, quantities, f"Salida {schedule.number}")
        log(db, rq.id, "SALIDA", user, entity="PROGRAMACION", entity_id=schedule.id, at=stamp,
            details=f"Salida {schedule.number}: {len(item_packages)} bulto(s) validados"
                    f"{f'; salida parcial: {payload.partial_reason}' if missing else ''}.")
        touched[rq.id] = rq
    schedule.status, schedule.departed_at, schedule.departed_by = "EN_RUTA", stamp, actor(user)
    schedule.partial_departure_reason = norm_text(payload.partial_reason) if missing else ""
    db.flush()
    for rq in touched.values():
        refresh_rq(db, rq, user, reason=f"Salida {schedule.number}")
    db.commit()
    return schedule_out(db, schedule)


def _dispatch_quantities(db: Session, item: m.RqScheduleItem, packages: list[m.RqPackage]) -> dict[int, float]:
    """Cantidades por línea que salen: por contenido de bulto si se registró; si no, lo preparado de la operación
    cuando salen todos sus bultos (sin contenido no se puede repartir una salida parcial)."""
    packing = db.get(m.RqPacking, item.packing_id)
    prepared = _prepared_by_line(db, packing.picking_id)
    contents = db.execute(select(m.RqPackageLine.rq_line_id, func.sum(m.RqPackageLine.qty)).where(
        m.RqPackageLine.package_id.in_([p.id for p in packages])).group_by(m.RqPackageLine.rq_line_id)).all()
    if contents:
        return {line_id: qty_round(qty) for line_id, qty in contents}
    pending = db.scalar(select(func.count()).select_from(m.RqPackage).where(
        m.RqPackage.packing_id == packing.id, m.RqPackage.status == "VIGENTE",
        m.RqPackage.id.not_in([p.id for p in packages]))) or 0
    if pending:
        return {}
    already = defaultdict(float)
    for other in db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.packing_id == packing.id, m.RqScheduleItem.id != item.id)):
        for key, value in loads(other.dispatched_json, {}).items():
            already[int(key)] += value
    return {line_id: qty_round(qty - already[line_id]) for line_id, qty in prepared.items() if qty - already[line_id] > EPS}


@router.post("/schedule-items/{item_id}/deliver")
def deliver(item_id: int, payload: DeliveryIn, request: Request, db: Session = Depends(get_db)):
    """Confirmación de recepción en destino. Diferencias generan pendiente de entrega e incidencia."""
    user = current_user(request)
    begin_write(db)
    item = db.scalar(select(m.RqScheduleItem).where(m.RqScheduleItem.id == item_id).with_for_update())
    if item is None:
        raise HTTPException(404, "El despacho no existe.")
    if item.status in ("ENTREGADO", "OBSERVADO"):
        raise HTTPException(409, "La recepción de este despacho ya fue registrada.")
    if item.status != "EN_RUTA":
        raise HTTPException(409, "El despacho aún no ha salido.")
    rq = db.scalar(select(m.Rq).where(m.Rq.id == item.rq_id).with_for_update())
    dispatched = {int(k): v for k, v in loads(item.dispatched_json, {}).items()}
    received = {}
    for row in payload.lines:
        if row.rq_line_id not in dispatched:
            raise HTTPException(422, "Una línea recibida no salió en este despacho.")
        line = db.get(m.RqLine, row.rq_line_id)
        qty = check_qty(row.received_qty, line.unit, f"Ítem {line.item}", allow_zero=True)
        if qty > dispatched[row.rq_line_id] + EPS:
            raise HTTPException(422, f"Ítem {line.item}: se recibe más de lo despachado.")
        received[row.rq_line_id] = qty
    if set(received) != set(dispatched):
        raise HTTPException(422, "Registra la cantidad recibida de todas las líneas despachadas.")
    if payload.packages_received > item.dispatched_packages:
        raise HTTPException(422, "Se reciben más bultos de los despachados.")
    stamp = now()
    shortfall = {line_id: qty_round(dispatched[line_id] - qty) for line_id, qty in received.items() if dispatched[line_id] - qty > EPS}
    observed = bool(shortfall) or payload.packages_received < item.dispatched_packages
    delivery = m.RqDelivery(schedule_item_id=item.id, rq_id=rq.id, received_at=stamp, receiver=norm_text(payload.receiver),
                            packages_received=payload.packages_received, status="OBSERVADA" if observed else "CONFORME",
                            observations=norm_text(payload.observations)[:1000], user_name=actor(user))
    db.add(delivery)
    db.flush()
    code = next_pending_code(db, rq) if shortfall else None
    for line_id, qty in received.items():
        line = db.get(m.RqLine, line_id)
        line.delivered_qty = qty_round(line.delivered_qty + qty)
        db.add(m.RqDeliveryLine(delivery_id=delivery.id, rq_line_id=line_id, dispatched_qty=dispatched[line_id], received_qty=qty))
        if line_id in shortfall:
            db.add(m.RqPending(rq_id=rq.id, rq_line_id=line_id, code=code, kind="NO_ENTREGADO", qty=shortfall[line_id],
                               reason_code="INC-011", reason=f"Diferencia en recepción. {payload.observations}".strip(),
                               status="ABIERTO", created_at=stamp))
            db.add(m.RqIncident(rq_id=rq.id, rq_line_id=line_id, stage="RECEPCION", operation_id=item.id, code="INC-011",
                                detail=f"Recibido {qty} de {dispatched[line_id]} {line.unit}.", warehouse_id=rq.dest_warehouse_id,
                                user_name=actor(user)))
    for package in db.scalars(select(m.RqPackage).where(m.RqPackage.packing_id == item.packing_id, m.RqPackage.status == "DESPACHADO",
                                                        m.RqPackage.schedule_id == item.schedule_id)):
        package.status, package.received_at = "ENTREGADO", stamp
    item.status = "OBSERVADO" if observed else "ENTREGADO"
    log(db, rq.id, "RECEPCION", user, entity="ENTREGA", entity_id=delivery.id, at=stamp,
        details=f"Recepción {'observada' if observed else 'conforme'} por {delivery.receiver}: {payload.packages_received} de "
                f"{item.dispatched_packages} bulto(s){f'; pendiente {code}' if code else ''}.")
    schedule = db.get(m.RqSchedule, item.schedule_id)
    if all(other.status in ("ENTREGADO", "OBSERVADO", "RETIRADO") for other in
           db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.schedule_id == schedule.id))):
        schedule.status = "ENTREGADO"
    refresh_rq(db, rq, user, reason="Recepción en destino")
    db.commit()
    return schedule_out(db, schedule)


# ================================================================ alertas (registro con deduplicación)

def _raise_alert(db: Session, key: str, kind: str, severity: str, rq_id, entity: str, message: str, responsible=""):
    alert = db.scalar(select(m.RqAlert).where(m.RqAlert.alert_key == key))
    if alert is None:
        db.add(m.RqAlert(alert_key=key, kind=kind, severity=severity, rq_id=rq_id, entity=entity, message=message,
                         responsible=responsible))
    elif alert.status == "RESUELTA":
        alert.status, alert.message, alert.resolved_at = "ABIERTA", message, None
