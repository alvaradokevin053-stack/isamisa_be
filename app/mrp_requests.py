"""MRP · Bandeja de requerimientos y bandeja de procesamiento."""
from collections import defaultdict
from datetime import date, timedelta

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import models
from . import mrp_models as m
from . import mrp_rq_link as link
from .database import get_db
from .mrp_core import (
    EPS, RQ_OPEN, STATUS_LABELS, Params, PRIORITY_RANK, actor, allocate, allow, begin, catalog, current_bases, day_of, get_settings, iso,
    key, log, match_place, next_number, norm_text, now, params_map, places, r4, read_sheet, record_import, sheet_date,
    sheet_number, stock, today, unit_factor, units_map, valid_qty, whole, workbook_response, cell_text, norm_key,
)

router = APIRouter(prefix="/api/mrp")


class LineIn(BaseModel):
    code: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=250)
    unit: str = Field(default="", max_length=20)
    qty: float
    observations: str = Field(default="", max_length=500)


class RequestIn(BaseModel):
    number: str = Field(default="", max_length=40)
    issue_date: date
    required_date: date | None = None
    site: str = Field(default="", max_length=120)
    dest_name: str = Field(min_length=1, max_length=120)
    dest_subname: str = Field(default="", max_length=120)
    source_warehouse_id: int | None = None
    requester: str = Field(default="", max_length=120)
    cost_center: str = Field(default="", max_length=60)
    priority: str = "NORMAL"
    observations: str = Field(default="", max_length=1000)
    lines: list[LineIn] = Field(min_length=1, max_length=500)


class IdsIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=2000)


class ApproveIn(IdsIn):
    quantities: dict[int, float] = {}  # {línea: cantidad aprobada}; sin dato se aprueba lo solicitado


class ReasonIdsIn(IdsIn):
    reason: str = Field(min_length=3, max_length=500)


class ReasonIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class PatchIn(BaseModel):
    priority: str | None = None
    required_date: date | None = None
    source_warehouse_id: int | None = None
    reason: str = Field(min_length=3, max_length=500)


class ProcessIn(IdsIn):
    # Motivo para atender parcialmente aunque el producto no esté autorizado (requiere permiso de aprobación).
    partial_reason: str = Field(default="", max_length=500)


# ------------------------------------------------------------------ cálculo por línea y por RQ

def pending_of(line: m.MrpRequestLine) -> float:
    """Cantidad pendiente = aprobada − atendida (menos el saldo anulado)."""
    return max(0.0, r4((line.approved_qty or 0) - line.attended_qty - line.cancelled_qty))


def reserved_by_line(db: Session, line_ids=None) -> dict[int, float]:
    R = m.MrpReservation
    statement = select(R.request_line_id, func.sum(R.qty)).where(R.status.in_(link.HELD), R.request_line_id.is_not(None))
    if line_ids is not None:
        statement = statement.where(R.request_line_id.in_(line_ids))
    return {line_id: r4(qty) for line_id, qty in db.execute(statement.group_by(R.request_line_id))}


def default_source(db: Session, settings: dict, whs: dict) -> int | None:
    """Almacén que atiende por defecto: el configurado o, si solo uno tiene existencias, ese."""
    chosen = whs.get(settings["source_warehouse_id"])
    if chosen is not None and chosen.active:
        return chosen.id
    with_stock = {base.warehouse_id for base, _ in current_bases(db)}
    return next(iter(with_stock)) if len(with_stock) == 1 else None


def due_date(rq: m.MrpRequest, settings: dict) -> date:
    return rq.required_date or rq.issue_date + timedelta(days=settings["attention_days"])


def refresh(db: Session, rq: m.MrpRequest, user, reason=""):
    """El estado del RQ siempre se deduce de sus productos."""
    db.flush()
    if rq.status in ("ANULADO", "PENDIENTE"):
        return
    lines = db.scalars(select(m.MrpRequestLine).where(m.MrpRequestLine.request_id == rq.id)).all()
    if all(pending_of(line) <= EPS for line in lines):
        status = "ATENDIDO"
    elif any(line.attended_qty > EPS for line in lines):
        status = "PARCIAL"
    else:
        status = "EN_PROCESAMIENTO" if rq.processed_at else "APROBADO"
    rq.attended_at = (rq.attended_at or now()) if status == "ATENDIDO" else None
    if status != rq.status:
        log(db, user, "CAMBIO_ESTADO", rq.number, old=rq.status, new=status, reason=reason)
        rq.status = status


def coverage_of(lines: list[dict]) -> str:
    """TOTAL, PARCIAL o NINGUNA según lo reservado y lo que hay disponible para cada producto pendiente."""
    pending = [line for line in lines if line["pending"] > EPS]
    if not pending:
        return "TOTAL"
    covered = [min(line["pending"], line["reserved"] + line["usable"]) for line in pending]
    if all(c >= line["pending"] - EPS for c, line in zip(covered, pending)):
        return "TOTAL"
    return "PARCIAL" if any(c > EPS for c in covered) else "NINGUNA"


def request_rows(db: Session, rqs: list[m.MrpRequest]) -> list[dict]:
    if not rqs:
        return []
    settings, (whs, _), day = get_settings(db), places(db), today()
    ids = [rq.id for rq in rqs]
    lines_by, codes = defaultdict(list), set()
    for start in range(0, len(ids), 800):
        for line in db.scalars(select(m.MrpRequestLine).where(m.MrpRequestLine.request_id.in_(ids[start:start + 800])).order_by(m.MrpRequestLine.id)):
            lines_by[line.request_id].append(line)
            codes.add(line.code)
    items, reserved = stock(db, codes), reserved_by_line(db)
    params, units, fallback = Params(params_map(db), settings), units_map(db), default_source(db, settings, whs)
    out = []
    for rq in rqs:
        source = rq.source_warehouse_id or fallback
        rows = []
        for line in lines_by[rq.id]:
            item = items.get((source, key(line.code)))
            free = item.available(day) if item else 0.0
            approved = line.approved_qty if line.approved_qty is not None else 0.0
            held = reserved.get(line.id, 0.0)
            pending = pending_of(line)
            demand = pending if rq.status != "PENDIENTE" else line.requested_qty
            matched = item is None or unit_factor(units, line.code, line.unit, item.unit) is not None
            usable = max(0.0, free) if matched else 0.0
            uncovered = max(0.0, r4(demand - held - usable)) if rq.status != "ANULADO" else 0.0
            rows.append({
                "id": line.id, "code": line.code, "description": line.description, "line": line.line, "family": line.family,
                "unit": line.unit, "requested": line.requested_qty, "approved": approved if rq.status != "PENDIENTE" else None,
                "reserved": held, "attended": line.attended_qty, "cancelled": line.cancelled_qty, "pending": pending,
                "available": free, "usable": usable, "uncovered": uncovered, "unit_cost": line.unit_cost,
                "value": r4((approved if rq.status != "PENDIENTE" else line.requested_qty) * line.unit_cost),
                "coverage": round(100 * (demand - uncovered) / demand, 1) if demand > EPS else None,
                "partial_ok": params.partial_ok(line.code, line.line, line.family, line.description),
                "issue": "SKU sin registro en existencias" if item is None else
                         f"Unidad {line.unit} sin equivalencia con {item.unit}" if not matched else "",
                "stock_unit": item.unit if item else "", "observations": line.observations,
            })
        due = due_date(rq, settings)
        late = (day_of(rq.attended_at) if rq.attended_at else day) > due and rq.status != "ANULADO"
        out.append({
            "id": rq.id, "number": rq.number, "issue_date": rq.issue_date.isoformat(),
            "required_date": rq.required_date.isoformat() if rq.required_date else None, "due_date": due.isoformat(),
            "site": rq.site, "dest": rq.dest_name, "dest_sub": rq.dest_subname, "dest_warehouse_id": rq.dest_warehouse_id,
            "source_id": source, "source": whs[source].name if source in whs else "", "requester": rq.requester,
            "cost_center": rq.cost_center, "priority": rq.priority, "status": rq.status, "late": late,
            "observations": rq.observations, "origin": rq.origin, "created_by": rq.created_by, "created_at": iso(rq.created_at),
            "approved_by": rq.approved_by, "approved_at": iso(rq.approved_at), "processed_at": iso(rq.processed_at),
            "processed_by": rq.processed_by, "attended_at": iso(rq.attended_at), "annul_reason": rq.annul_reason,
            "partial_authorized_by": rq.partial_authorized_by,
            "coverage": coverage_of(rows) if rq.status in RQ_OPEN else None,
            "value": r4(sum(r["value"] for r in rows)), "pending_value": r4(sum(r["pending"] * r["unit_cost"] for r in rows)),
            "lines": rows,
        })
    return out


def load_requests(db: Session, ids, *, lock=True) -> list[m.MrpRequest]:
    statement = select(m.MrpRequest).where(m.MrpRequest.id.in_(set(ids)))
    rqs = db.scalars(statement.with_for_update() if lock else statement).all()
    if len(rqs) != len(set(ids)):
        raise HTTPException(404, "Alguno de los RQ seleccionados ya no existe. Actualiza la bandeja.")
    return sorted(rqs, key=lambda rq: (PRIORITY_RANK.get(rq.priority, 9), rq.required_date or date.max, rq.id))


def priority_of(value) -> str:
    text = norm_key(value).upper()
    text = {"CRITICO": "CRITICA", "URGENTE": "ALTA", "MEDIA": "NORMAL", "ALTO": "ALTA", "BAJO": "BAJA", "MEDIO": "NORMAL", "": "NORMAL"}.get(text, text)
    if text not in PRIORITY_RANK:
        raise ValueError(f"Prioridad no válida: {value}. Usa Crítica, Alta, Normal o Baja.")
    return text


# ------------------------------------------------------------------ consulta y registro

@router.get("/requests")
def list_requests(request: Request, status: str = "", limit: int = 1500, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    statement = select(m.MrpRequest)
    if status:
        statement = statement.where(m.MrpRequest.status.in_(status.split(",")))
    total = db.scalar(select(func.count()).select_from(statement.subquery()))
    rqs = db.scalars(statement.order_by(m.MrpRequest.id.desc()).limit(min(max(limit, 1), 5000))).all()
    return {"total": total, "rows": request_rows(db, rqs)}


RQ_HEADERS = {
    "number": ("nrq", "rq", "norq", "numerorq", "numrq", "numeroderq", "requerimiento", "nrequerimiento"),
    "issue_date": ("fechadeemision", "fechaemision", "fecha", "emision"),
    "required_date": ("fecharequerida", "fechaderequerimiento", "fechanecesidad"),
    "site": ("sede",), "dest": ("almacendestino", "almacen", "destino"), "dest_sub": ("subalmacen", "subalmacendestino"),
    "source": ("almacenqueatiende", "almacenorigen", "almacenabastecedor"),
    "requester": ("usuariosolicitante", "solicitante", "usuario"), "cost_center": ("centrodecosto", "centrocosto", "ceco"),
    "code": ("codigosku", "sku", "codigo", "codigoproducto"), "line": ("linea",), "family": ("familia",),
    "description": ("descripciondelproducto", "descripcion", "producto"), "unit": ("um", "unidad", "unidaddemedida"),
    "qty": ("cantidadsolicitada", "cantidad", "cant"), "unit_cost": ("costounitario", "costo"),
    "priority": ("prioridad",), "observations": ("observaciones", "observacion"),
}
RQ_REQUIRED = {"number": "N° RQ", "issue_date": "Fecha de emisión", "dest": "Almacén destino", "code": "Código SKU", "qty": "Cantidad solicitada"}
RQ_TEMPLATE = ["N° RQ", "Fecha de emisión", "Fecha requerida", "Sede", "Almacén destino", "Subalmacén", "Almacén que atiende",
               "Usuario solicitante", "Centro de costo", "Código SKU", "Línea", "Familia", "Descripción del producto", "U.M.",
               "Cantidad solicitada", "Costo unitario", "Prioridad", "Observaciones"]


@router.get("/requests/template")
def request_template(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "REGISTRAR")
    return workbook_response("plantilla_rq_mrp.xlsx", RQ_TEMPLATE, notes=[
        "Una fila por producto. Repite los datos del RQ en cada una de sus filas.",
        "Obligatorios: N° RQ, Fecha de emisión, Almacén destino, Código SKU y Cantidad solicitada.",
        "Fechas en formato DD/MM/AAAA. Prioridad: Crítica, Alta, Normal o Baja (vacío = Normal).",
        "Un mismo SKU no puede repetirse dentro del mismo RQ.",
        "Si el RQ ya existe y sigue pendiente de aprobación, sus cantidades se actualizan. Si ya fue aprobado, no se modifica.",
        "Descripción, línea, U.M. y costo se completan con el maestro de productos cuando quedan vacíos.",
    ])


def fill_line(line: m.MrpRequestLine, product, units: dict, data: dict):
    """Completa la línea con el maestro y lleva la cantidad a la unidad de almacén si hay equivalencia."""
    line.description = norm_text(data.get("description")) or (product.description if product else "")
    line.line = (product.family if product else "") or norm_text(data.get("line"))[:100]
    line.family = (product.category if product else "") or norm_text(data.get("family"))[:100]
    given = norm_text(data.get("unit")).upper()[:20] or (product.unit if product else "UND")
    line.unit, line.requested_qty = given, data["qty"]
    line.unit_cost = data.get("unit_cost") or (product.unit_cost if product else 0) or 0
    line.observations = norm_text(data.get("observations"))
    if product:
        convert_unit(line, product.unit, units)


def convert_unit(line: m.MrpRequestLine, stock_unit: str, units: dict) -> bool:
    factor = unit_factor(units, line.code, line.unit, stock_unit)
    if factor is None:
        return False
    if factor != 1:
        note = f"Convertido de {line.requested_qty:g} {line.unit} a {stock_unit} (×{factor:g})."
        line.requested_qty = r4(line.requested_qty * factor)
        if line.approved_qty is not None:
            line.approved_qty = r4(line.approved_qty * factor)
        line.observations = f"{line.observations} {note}".strip()
    line.unit = stock_unit
    return True


@router.post("/requests", status_code=201)
def create_request(payload: RequestIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "REGISTRAR")
    number = norm_text(payload.number).upper() or next_number(db, m.MrpRequest, "MRP")
    if db.scalar(select(m.MrpRequest.id).where(m.MrpRequest.number == number)):
        raise HTTPException(409, f"El RQ {number} ya está registrado.")
    codes = [key(line.code) for line in payload.lines]
    if len(set(codes)) != len(codes):
        raise HTTPException(422, "Un mismo SKU está repetido en el RQ. Junta sus cantidades en una sola línea.")
    if payload.required_date and payload.required_date < payload.issue_date:
        raise HTTPException(422, "La fecha requerida no puede ser anterior a la fecha de emisión.")
    whs, _ = places(db)
    if payload.source_warehouse_id is not None and not (whs.get(payload.source_warehouse_id) and whs[payload.source_warehouse_id].active):
        raise HTTPException(422, "Selecciona un almacén activo para atender el RQ.")
    products, units = catalog(db, codes), units_map(db)
    unknown = [code for code in codes if code not in products]
    if unknown:
        raise HTTPException(422, f"SKU no registrado en el maestro de productos: {', '.join(unknown[:5])}.")
    dest = match_place(payload.dest_name, whs.values())
    try:
        priority = priority_of(payload.priority)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    rq = m.MrpRequest(number=number, issue_date=payload.issue_date, required_date=payload.required_date, site=norm_text(payload.site),
                      dest_name=dest.name if dest else norm_text(payload.dest_name), dest_warehouse_id=dest.id if dest else None,
                      dest_subname=norm_text(payload.dest_subname), source_warehouse_id=payload.source_warehouse_id,
                      requester=norm_text(payload.requester) or actor(user), cost_center=norm_text(payload.cost_center), priority=priority,
                      observations=norm_text(payload.observations), created_by=actor(user))
    db.add(rq)
    db.flush()
    for code, data in zip(codes, payload.lines):
        line = m.MrpRequestLine(request_id=rq.id, code=products[code].code)
        fill_line(line, products[code], units, {**data.model_dump(), "qty": valid_qty(data.qty, data.unit or products[code].unit, code)})
        db.add(line)
    log(db, user, "REGISTRO_RQ", rq.number, new="PENDIENTE", after=len(codes), reason="Registro manual")
    db.commit()
    return request_rows(db, [rq])[0]


@router.post("/requests/import")
def import_requests(request: Request, file: UploadFile = File(...), confirm: bool = False, db: Session = Depends(get_db)):
    """Valida (confirm=false) o registra el Excel. Un RQ con alguna fila errónea se rechaza completo, para no cargarlo incompleto."""
    user = begin(request, db, "REGISTRAR")
    rows = read_sheet(file, RQ_HEADERS, RQ_REQUIRED)
    whs, _ = places(db)
    groups, errors, warnings, bad = {}, [], [], set()
    for row in rows:
        number = cell_text(row["number"]).upper()
        try:
            if not number:
                raise ValueError("Falta el N° de RQ.")
            code = key(cell_text(row["code"]))
            if not code or len(code) > 60 or len(number) > 40:
                raise ValueError("Falta el código SKU." if not code else "El N° de RQ o el SKU es demasiado largo.")
            qty = sheet_number(row["qty"], "Cantidad solicitada")
            if qty is None or qty <= 0:
                raise ValueError("La cantidad solicitada debe ser mayor que cero.")
            unit = norm_text(row["unit"])
            if whole(unit) and abs(qty - round(qty)) > EPS:
                raise ValueError(f"La unidad {unit} solo admite cantidades enteras.")
            issue, required = sheet_date(row["issue_date"], "Fecha de emisión"), sheet_date(row["required_date"], "Fecha requerida")
            if issue is None:
                raise ValueError("Falta la fecha de emisión.")
            if required and required < issue:
                raise ValueError("La fecha requerida es anterior a la de emisión.")
            dest_text = cell_text(row["dest"])
            if not dest_text:
                raise ValueError("Falta el almacén destino.")
            source = None
            if cell_text(row["source"]):
                source = match_place(cell_text(row["source"]), whs.values())
                if source is None or not source.active:
                    raise ValueError(f"El almacén que atiende «{cell_text(row['source'])}» no existe o está inactivo.")
            head = {"issue_date": issue, "required_date": required, "site": cell_text(row["site"])[:120], "dest": dest_text[:120],
                    "dest_sub": cell_text(row["dest_sub"])[:120], "source": source.id if source else None,
                    "requester": cell_text(row["requester"])[:120], "cost_center": cell_text(row["cost_center"])[:60],
                    "priority": priority_of(row["priority"])}
            group = groups.setdefault(number, {"head": head, "lines": {}})
            different = [k for k, v in head.items() if v != group["head"][k]]
            if different:
                raise ValueError("Los datos del RQ no coinciden con su primera fila (fecha, destino, prioridad u otros).")
            if code in group["lines"]:
                raise ValueError(f"El SKU {code} está repetido en el RQ {number}.")
            group["lines"][code] = {**row, "qty": r4(qty), "unit_cost": sheet_number(row["unit_cost"], "Costo unitario"),
                                    "line": cell_text(row["line"]), "family": cell_text(row["family"])}
        except ValueError as exc:
            errors.append({"row": row["_row"], "rq": number, "message": str(exc)})
            bad.add(number)
    for number in bad:
        groups.pop(number, None)

    codes = {code for group in groups.values() for code in group["lines"]}
    products, units = catalog(db, codes), units_map(db)
    missing = sorted(code for code in codes if code not in products)
    if missing:
        warnings.append(f"{len(missing)} SKU no están en el maestro de productos (se cargan, pero no tendrán stock hasta registrarlos): {', '.join(missing[:8])}{'…' if len(missing) > 8 else ''}")
    unmatched = sorted({g["head"]["dest"] for g in groups.values() if match_place(g["head"]["dest"], whs.values()) is None})
    if unmatched:
        warnings.append(f"Destinos que no son un almacén registrado (se conservan como texto): {', '.join(unmatched[:8])}{'…' if len(unmatched) > 8 else ''}")
    numbers, existing = list(groups), {}
    for start in range(0, len(numbers), 800):
        existing.update({rq.number.upper(): rq for rq in db.scalars(select(m.MrpRequest).where(m.MrpRequest.number.in_(numbers[start:start + 800])))})
    counts = {"new": 0, "updated": 0, "same": 0, "locked": 0, "lines": 0}
    entry = record_import(db, user, "RQ", file, rows=len(rows), errors=errors) if confirm else None
    results = []
    for number, group in groups.items():
        rq, head = existing.get(number), group["head"]
        if rq is not None and rq.status != "PENDIENTE":
            counts["locked"] += 1
            results.append({"rq": number, "result": "Sin cambios", "detail": f"Ya existe y está {STATUS_LABELS[rq.status].lower()}."})
            continue
        dest = match_place(head["dest"], whs.values())
        values = {"issue_date": head["issue_date"], "required_date": head["required_date"], "site": head["site"],
                  "dest_name": dest.name if dest else head["dest"], "dest_warehouse_id": dest.id if dest else None,
                  "dest_subname": head["dest_sub"], "source_warehouse_id": head["source"], "requester": head["requester"],
                  "cost_center": head["cost_center"], "priority": head["priority"]}
        current = {key(l.code): l for l in db.scalars(select(m.MrpRequestLine).where(m.MrpRequestLine.request_id == rq.id))} if rq else {}
        fresh, changes = rq is None, []
        if fresh:
            rq = m.MrpRequest(number=number, origin="EXCEL", import_id=entry.id if entry else None, created_by=actor(user), **values)
            if confirm:
                db.add(rq)
                db.flush()
        else:
            changes += [name for name, value in values.items() if getattr(rq, name) != value]
            if confirm:
                for name, value in values.items():
                    setattr(rq, name, value)
        for code, data in group["lines"].items():
            product = products.get(code)
            draft = m.MrpRequestLine(request_id=rq.id, code=product.code if product else code)
            fill_line(draft, product, units, data)
            old = current.get(code)
            if old is None:
                counts["lines"] += 1
                if not fresh:
                    changes.append(f"nuevo SKU {code}")
                if confirm:
                    db.add(draft)
            elif abs(old.requested_qty - draft.requested_qty) > EPS:
                changes.append(f"{code}: {old.requested_qty:g} → {draft.requested_qty:g}")
                if confirm:
                    log(db, user, "MODIFICACION_RQ", number, code=code, before=old.requested_qty, after=draft.requested_qty, reason="Actualizado por carga de Excel")
                    old.requested_qty, old.unit, old.unit_cost = draft.requested_qty, draft.unit, draft.unit_cost
        outcome = "new" if fresh else "updated" if changes else "same"
        counts[outcome] += 1
        results.append({"rq": number, "result": {"new": "Nuevo", "updated": "Actualizado", "same": "Sin cambios"}[outcome],
                        "detail": f"{len(group['lines'])} productos" if fresh else "; ".join(changes[:6]) or "Idéntico al registrado."})
        if confirm and fresh:
            log(db, user, "REGISTRO_RQ", number, new="PENDIENTE", after=len(group["lines"]), reason=f"Carga de Excel {entry.filename}")
    if confirm:
        entry.created, entry.updated, entry.skipped = counts["new"], counts["updated"], counts["same"] + counts["locked"] + len(bad)
        entry.summary = f"{counts['new']} RQ nuevos, {counts['updated']} actualizados, {entry.skipped} sin cargar"
        db.commit()
    else:
        db.rollback()
    return {"confirmed": confirm, "rows": len(rows), "counts": counts, "rejected": len(bad), "errors": errors[:200], "error_count": len(errors),
            "warnings": warnings, "results": results[:500]}


@router.get("/requests/{rq_id}")
def request_detail(rq_id: int, request: Request, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    rq = db.get(m.MrpRequest, rq_id)
    if rq is None:
        raise HTTPException(404, "El RQ no existe.")
    out = request_rows(db, [rq])[0]
    line_ids = [line["id"] for line in out["lines"]]
    out["pickings"] = picking_rows(db, db.scalars(select(m.MrpPicking).where(m.MrpPicking.request_id == rq.id).order_by(m.MrpPicking.id)).all())
    out["movements"] = [{"id": v.id, "code": v.code, "qty": v.qty, "lot": v.lot, "kind": v.kind, "reference": v.reference, "reversed": v.reversed,
                         "user": v.user_name, "at": iso(v.created_at)} for v in db.scalars(select(m.MrpMovement).where(m.MrpMovement.request_line_id.in_(line_ids)))]
    codes = {line["id"]: line["code"] for line in out["lines"]}
    out["purchases"] = [{"number": p.number, "code": p.code, "status": p.status, "po_number": p.po_number, "eta": p.eta.isoformat() if p.eta else None,
                         "qty": link.qty} for link, p in db.execute(select(m.MrpPurchaseRequest, m.MrpPurchase).join(
                             m.MrpPurchase, m.MrpPurchase.id == m.MrpPurchaseRequest.purchase_id).where(m.MrpPurchaseRequest.request_line_id.in_(codes)))]
    out["log"] = [{"at": iso(l.created_at), "user": l.user_name, "action": l.action, "code": l.code, "before": l.qty_before, "after": l.qty_after,
                   "old": l.from_status, "new": l.to_status, "reason": l.reason} for l in db.scalars(
                       select(m.MrpLog).where(m.MrpLog.reference == rq.number).order_by(m.MrpLog.id))]
    return out


@router.patch("/requests/{rq_id}")
def patch_request(rq_id: int, payload: PatchIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "APROBAR")
    rq = load_requests(db, [rq_id])[0]
    if rq.status in ("ATENDIDO", "ANULADO"):
        raise HTTPException(409, f"El RQ {rq.number} está {STATUS_LABELS[rq.status].lower()} y ya no admite cambios.")
    if payload.priority:
        try:
            value = priority_of(payload.priority)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        log(db, user, "PRIORIDAD", rq.number, old=rq.priority, new=value, reason=payload.reason)
        rq.priority = value
    if payload.required_date:
        if payload.required_date < rq.issue_date:
            raise HTTPException(422, "La fecha requerida no puede ser anterior a la fecha de emisión.")
        log(db, user, "FECHA_REQUERIDA", rq.number, old=str(rq.required_date or ""), new=str(payload.required_date), reason=payload.reason)
        rq.required_date = payload.required_date
    link.sync_header(db, user, rq, payload.reason)
    if payload.source_warehouse_id and payload.source_warehouse_id != rq.source_warehouse_id:
        warehouse = db.get(models.Warehouse, payload.source_warehouse_id)
        if warehouse is None or not warehouse.active:
            raise HTTPException(422, "Selecciona un almacén activo.")
        if rq.origin == link.FROM_RQ:
            raise HTTPException(409, "El almacén que atiende lo fija la guía o nota registrada en el módulo RQ.")
        if reserved_by_line(db, select(m.MrpRequestLine.id).where(m.MrpRequestLine.request_id == rq.id)):
            raise HTTPException(409, "El RQ tiene existencias reservadas. Libera la reserva antes de cambiar el almacén que atiende.")
        log(db, user, "ALMACEN_QUE_ATIENDE", rq.number, warehouse_id=warehouse.id, new=warehouse.name[:30], reason=payload.reason)
        rq.source_warehouse_id = warehouse.id
    db.commit()
    return request_rows(db, [rq])[0]


# ------------------------------------------------------------------ aprobación y anulación

@router.post("/requests/approve")
def approve(payload: ApproveIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "APROBAR")
    rqs = load_requests(db, payload.ids)
    wrong = [rq.number for rq in rqs if rq.status != "PENDIENTE"]
    if wrong:
        raise HTTPException(409, f"Ya no están pendientes de aprobación: {', '.join(wrong[:5])}. Actualiza la bandeja.")
    for rq in rqs:
        lines = db.scalars(select(m.MrpRequestLine).where(m.MrpRequestLine.request_id == rq.id)).all()
        for line in lines:
            qty = valid_qty(payload.quantities.get(line.id, line.requested_qty), line.unit, f"{rq.number} · {line.code}", zero=True)
            if qty > line.requested_qty + EPS:
                raise HTTPException(422, f"{rq.number} · {line.code}: no puedes aprobar más de lo solicitado ({line.requested_qty:g} {line.unit}).")
            line.approved_qty = qty
            if abs(qty - line.requested_qty) > EPS:
                log(db, user, "CANTIDAD_APROBADA", rq.number, code=line.code, before=line.requested_qty, after=qty)
        if not any(line.approved_qty > EPS for line in lines):
            raise HTTPException(422, f"{rq.number}: aprueba al menos un producto o anula el RQ.")
        rq.status, rq.approved_by, rq.approved_at = "APROBADO", actor(user), now()
        log(db, user, "APROBACION", rq.number, old="PENDIENTE", new="APROBADO")
    db.commit()
    return {"approved": len(rqs)}


def release(db: Session, user, reservations, reference: str, reason: str) -> float:
    total = 0.0
    for res in reservations:
        res.status, res.closed_by, res.closed_at = "LIBERADA", actor(user), now()
        total += res.qty
        log(db, user, "RESERVA_LIBERADA", reference, code=res.code, warehouse_id=res.warehouse_id, before=res.qty, after=0, reason=reason)
    return r4(total)


@router.post("/requests/annul")
def annul(payload: ReasonIdsIn, request: Request, db: Session = Depends(get_db)):
    """Anula el RQ y libera sus reservas. Si ya tuvo atenciones, solo se anula el saldo pendiente."""
    user = begin(request, db, "APROBAR")
    released = balance = 0
    for rq in load_requests(db, payload.ids):
        if rq.status in ("ANULADO", "ATENDIDO"):
            raise HTTPException(409, f"{rq.number} está {STATUS_LABELS[rq.status].lower()} y no se puede anular.")
        link.withdraw(db, user, rq, payload.reason)
        lines = db.scalars(select(m.MrpRequestLine).where(m.MrpRequestLine.request_id == rq.id)).all()
        active = db.scalars(select(m.MrpReservation).where(m.MrpReservation.request_line_id.in_([l.id for l in lines]), m.MrpReservation.status == "ACTIVA")).all()
        released += release(db, user, active, rq.number, payload.reason)
        for picking in db.scalars(select(m.MrpPicking).where(m.MrpPicking.request_id == rq.id, m.MrpPicking.status == "PENDIENTE")):
            picking.status, picking.closed_by, picking.closed_at = "ANULADO", actor(user), now()
        if any(line.attended_qty > EPS for line in lines):
            balance += 1
            for line in lines:
                pending = pending_of(line)
                if pending > EPS:
                    log(db, user, "SALDO_ANULADO", rq.number, code=line.code, before=pending, after=0, reason=payload.reason)
                    line.cancelled_qty = r4(line.cancelled_qty + pending)
            refresh(db, rq, user, payload.reason)
        else:
            log(db, user, "ANULACION", rq.number, old=rq.status, new="ANULADO", reason=payload.reason)
            rq.status, rq.annulled_by, rq.annulled_at, rq.annul_reason = "ANULADO", actor(user), now(), payload.reason
    db.commit()
    return {"annulled": len(payload.ids) - balance, "balances": balance, "released": released}


# ------------------------------------------------------------------ procesamiento y reservas

def process_request(db: Session, user, rq: m.MrpRequest, *, partial=False, automatic=False) -> dict:
    """Concilia con existencias, reserva lo que corresponde y genera la orden de picking.

    Regla: el RQ se atiende completo. Solo los productos autorizados (o un RQ con autorización puntual) aceptan
    atención parcial. Lo que no se reserva queda como demanda sin cobertura y aparece solo en Planificación.
    """
    settings, (whs, _), day = get_settings(db), places(db), today()
    sub = link.origin_sub(db, rq)
    source = rq.source_warehouse_id or default_source(db, settings, whs)
    if source is None or source not in whs or not whs[source].active:
        raise HTTPException(409, f"{rq.number}: indica qué almacén atiende este RQ (en su ficha o en Configuración).")
    lines = db.scalars(select(m.MrpRequestLine).where(m.MrpRequestLine.request_id == rq.id).order_by(m.MrpRequestLine.id)).all()
    picking = None

    def new_picking():
        nonlocal picking
        picking = m.MrpPicking(number=next_number(db, m.MrpPicking, "PK"), request_id=rq.id, warehouse_id=source,
                               created_by=actor(user) if user else "SISTEMA")
        db.add(picking)
        db.flush()
        return picking

    link.already_in_erp(db, user, rq, lines, new_picking)
    held = reserved_by_line(db, [line.id for line in lines])
    items = stock(db, {line.code for line in lines}, [source])
    params, units = Params(params_map(db), settings), units_map(db)
    needs, issues = [], []
    for line in lines:
        need = r4(pending_of(line) - held.get(line.id, 0))
        if need <= EPS:
            continue
        item = items.get((source, key(line.code)))
        plan = []
        if item is None:
            issues.append(f"{line.code}: sin registro en existencias")
        elif line.attended_qty > EPS or line.id in held or line.unit == item.unit:
            # Con atenciones o reservas la línea ya está en la unidad de almacén.
            plan = allocate(item, need, day, sub)
        elif convert_unit(line, item.unit, units):
            need = r4(pending_of(line))
            plan = allocate(item, need, day, sub)
        else:
            issues.append(f"{line.code}: la unidad {line.unit} no tiene equivalencia con {item.unit}")
        got = r4(sum(qty for _, qty in plan))
        flexible = partial or bool(rq.partial_authorized_by) or params.partial_ok(line.code, line.line, line.family, line.description)
        needs.append((line, need, plan, got, flexible))
    # Productos que exigen atención completa: en modo RQ basta que falte uno para que ninguno se reserve.
    strict_full = all(got >= need - EPS for _, need, _, got, flexible in needs if not flexible)
    chosen = [n for n in needs if n[3] > EPS and (
        n[4] or (strict_full if settings["partial_scope"] == "RQ" else n[3] >= n[1] - EPS))]
    if partial and not rq.partial_authorized_by:
        rq.partial_authorized_by = actor(user)
    if rq.processed_at is None:
        rq.processed_at, rq.processed_by = now(), actor(user) if user else "SISTEMA"
    if chosen:
        new_picking()
        for line, need, plan, got, _ in chosen:
            for lot, qty in plan:
                db.add(m.MrpReservation(request_line_id=line.id, picking_id=picking.id, warehouse_id=source, subwarehouse_id=lot.subwarehouse_id,
                                        code=items[source, key(line.code)].code, lot=lot.lot, qty=qty, created_by=picking.created_by))
            log(db, user, "RESERVA", rq.number, code=line.code, warehouse_id=source, before=need, after=got, reason=picking.number)
        link.create_order(db, user, rq, picking)
    picked = {n[0].id: n[3] for n in chosen}
    missing = [(line, r4(need - picked.get(line.id, 0))) for line, need, *_ in needs if need - picked.get(line.id, 0) > EPS]
    if not automatic or chosen:
        log(db, user, "PROCESAMIENTO", rq.number, before=len(needs), after=len(chosen),
            reason=f"{len(chosen)} de {len(needs)} productos reservados; {len(missing)} derivados a planificación"
                   + (" (automático)" if automatic else ""))
    refresh(db, rq, user)
    waiting = [n[0].code for n in needs if n[3] > EPS and n[0].id not in picked]
    return {"rq": rq.number, "id": rq.id, "picking": picking.number if picking else None, "reserved": len(chosen), "missing": len(missing),
            "waiting": waiting[:20], "issues": issues,
            "result": "Sin productos por reservar" if not needs else "Completo" if not missing else "Parcial" if chosen else "Sin reserva"}


@router.post("/process")
def process(payload: ProcessIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "PROCESAR")
    if payload.partial_reason:
        allow(request, db, "APROBAR")
    results = []
    for rq in load_requests(db, payload.ids):
        if rq.status not in RQ_OPEN:
            raise HTTPException(409, f"{rq.number} está {STATUS_LABELS[rq.status].lower()} y no se puede procesar.")
        if payload.partial_reason:
            log(db, user, "AUTORIZACION_PARCIAL", rq.number, reason=payload.partial_reason)
        results.append(process_request(db, user, rq, partial=bool(payload.partial_reason)))
    db.commit()
    return {"results": results}


def reprocess_waiting(db: Session, user, codes) -> list[dict]:
    """Tras un ingreso de stock, vuelve a evaluar los RQ ya procesados que esperan esos productos."""
    if not get_settings(db)["auto_reserve_on_receipt"]:
        return []
    db.flush()
    R, L = m.MrpRequest, m.MrpRequestLine
    ids = db.scalars(select(R.id).join(L, L.request_id == R.id).where(
        R.status.in_(RQ_OPEN), R.processed_at.is_not(None), L.code.in_(set(codes)),
        L.approved_qty - L.attended_qty - L.cancelled_qty > EPS).distinct()).all()
    results = [process_request(db, user, rq, automatic=True) for rq in load_requests(db, ids)] if ids else []
    return [r for r in results if r["reserved"]]


# ------------------------------------------------------------------ picking (la preparación y la salida ocurren en el módulo RQ)

def picking_rows(db: Session, pickings: list[m.MrpPicking]) -> list[dict]:
    if not pickings:
        return []
    whs, subs = places(db)
    ids = [p.id for p in pickings]
    lines = defaultdict(list)
    for res, line in db.execute(select(m.MrpReservation, m.MrpRequestLine).join(
            m.MrpRequestLine, m.MrpRequestLine.id == m.MrpReservation.request_line_id).where(m.MrpReservation.picking_id.in_(ids))):
        lines[res.picking_id].append({"line_id": line.id, "code": line.code, "description": line.description, "unit": line.unit, "qty": res.qty,
                                      "lot": res.lot, "sub": subs[res.subwarehouse_id].name if res.subwarehouse_id in subs else "", "status": res.status})
    rqs = {rq.id: rq for rq in db.scalars(select(m.MrpRequest).where(m.MrpRequest.id.in_({p.request_id for p in pickings})))}
    orders = link.orders(db, pickings)
    return [{"id": p.id, "number": p.number, "status": p.status, "order": orders.get(p.id), "request_id": p.request_id, "rq": rqs[p.request_id].number,
             "dest": rqs[p.request_id].dest_name, "priority": rqs[p.request_id].priority, "warehouse": whs[p.warehouse_id].name,
             "created_by": p.created_by, "created_at": iso(p.created_at), "closed_by": p.closed_by, "closed_at": iso(p.closed_at),
             "lines": lines[p.id]} for p in pickings]


@router.get("/pickings")
def list_pickings(request: Request, status: str = "PENDIENTE", db: Session = Depends(get_db)):
    allow(request, db, "VER")
    return picking_rows(db, db.scalars(select(m.MrpPicking).where(m.MrpPicking.status == status).order_by(m.MrpPicking.id.desc()).limit(500)).all())


def pending_picking(db: Session, picking_id: int) -> tuple[m.MrpPicking, m.MrpRequest, list[m.MrpReservation]]:
    picking = db.scalar(select(m.MrpPicking).where(m.MrpPicking.id == picking_id).with_for_update())
    if picking is None:
        raise HTTPException(404, "La orden de picking no existe.")
    if picking.status != "PENDIENTE":
        raise HTTPException(409, f"La orden {picking.number} ya está {picking.status.lower()}.")
    active = db.scalars(select(m.MrpReservation).where(m.MrpReservation.picking_id == picking.id, m.MrpReservation.status == "ACTIVA").order_by(m.MrpReservation.id)).all()
    return picking, load_requests(db, [picking.request_id])[0], active


@router.post("/pickings/{picking_id}/release")
def release_picking(picking_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "PROCESAR")
    picking, rq, active = pending_picking(db, picking_id)
    link.withdraw(db, user, rq, payload.reason, picking)
    freed = release(db, user, active, rq.number, payload.reason)
    picking.status, picking.closed_by, picking.closed_at = "ANULADO", actor(user), now()
    refresh(db, rq, user, payload.reason)
    db.commit()
    return {"released": freed}
