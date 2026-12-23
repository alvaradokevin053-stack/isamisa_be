"""Planes de inventario parcial.

Una ubicación se cuenta línea por línea (familia de producto) siguiendo un orden sugerido. Hasta
`max_parallel` líneas pueden estar en conteo a la vez, cada una asignada a un gestor distinto: solo ese gestor
(o un administrador) modifica su toma, y cada gestor tiene una sola línea abierta. Un gestor continúa el plan
abriendo la siguiente línea cuando no queda ninguna en conteo; abrir otra línea en paralelo, delegar o reasignar
líneas y cambiar el límite es solo de administradores y supervisores. Cada línea se cuenta con una
toma propia (tipo PARCIAL) que sigue el flujo conteo → conciliación → cierre; la evaluación del almacén se
registra una sola vez, al final del plan.

Para evitar cruces, mientras haya líneas en conteo no se cambia la base de stock de la ubicación (ver
stock.py), un SKU de otra línea en conteo se rechaza indicando su gestor y no se inicia una línea que comparte
ubicaciones (racks, pasillos) con otra en conteo: un administrador o supervisor puede forzarlo escribiendo el motivo. El administrador puede realizar
cualquier acción: contar o cerrar cualquier línea, asignar o reasignar gestores y cambiar el límite.

Modalidades de plazo: todas son un ciclo con fecha de inicio y fin.
  MES      del primer al último día del mes elegido.
  DIAS     inicio + N días.
  RANGO    inicio y fin elegidos.
  CICLICO  inicio + duración del ciclo; al cerrar se crea el siguiente ciclo de la misma serie.
"""

import calendar
import json
import math
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import models
from .database import get_db
from .security import serialize_permissions
from .stock import available_stock_lines, current_stock_base


router = APIRouter(prefix="/api/inventory-plans")
LIMA = timezone(timedelta(hours=-5))
OPEN_AUDIT = ("EN_PROCESO", "EVALUACION", "CONCILIACION", "CIERRE")
COUNTED_AUDIT = ("CONCILIACION", "CIERRE")  # conteo completo: solo falta conciliar o cerrar
ANNULLED = "ANULADO"
OPEN_PLAN = ("ABIERTO", "EVALUACION")
DONE_LINE = ("CERRADA", "SIN_STOCK")
GRACE_DAYS = 2          # días tras el vencimiento para conciliar y cerrar una línea ya contada
STALE_LINE_DAYS = 2     # una línea abierta más tiempo acumula movimientos de stock
STALE_BASE_HOURS = 24   # antigüedad máxima recomendada de la base de stock al iniciar una línea
MAX_SPAN_DAYS = 366
MAX_PARALLEL = 5        # líneas en conteo a la vez como máximo en un plan
NO_FAMILY = "Sin familia"
SYSTEM = "SISTEMA"
MODALITY_LABELS = {"MES": "Mes calendario", "DIAS": "Plazo en días", "RANGO": "Rango de fechas", "CICLICO": "Cíclico continuo"}


def lima_today() -> date:
    return datetime.now(LIMA).date()


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def iso(value: datetime | None) -> str | None:
    value = as_utc(value)
    return value.isoformat() if value else None


def current_user(request: Request) -> models.User:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "Inicia sesión para continuar.")
    return user


def supervises(user: models.User) -> bool:
    """Administradores y supervisores: abren líneas en paralelo, delegan líneas y cambian el límite."""
    return user.role in ("ADMIN", "SUPERVISOR")


def actor_name(user: models.User) -> str:
    return user.display_name or user.username


def begin_write(db: Session):
    # SQLite ignora FOR UPDATE: se reserva la transacción de escritura antes de leer.
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")


def family_name(value) -> str:
    return " ".join(str(value or "").split()) or NO_FAMILY


def family_key(value) -> str:
    return family_name(value).casefold()


def clean_reason(text: str, minimum: int = 10, what: str = "el motivo") -> str:
    reason = " ".join((text or "").split())
    if len(reason) < minimum:
        raise HTTPException(422, f"Describe {what} (al menos {minimum} caracteres).")
    return reason


def log(db, plan, action, details="", actor=SYSTEM, line=None):
    db.add(models.InventoryPlanLog(plan_id=plan.id, plan_line_id=line.id if line else None,
                                   actor=actor, action=action, details=details))


# ---------- Universo: familias con SKU con stock en la base vigente ----------


def stock_universe(db: Session, warehouse_id: int, subwarehouse_id: int | None):
    """Familias de la base de stock vigente con sus SKU con stock y su valor por moneda."""
    base = current_stock_base(db, warehouse_id, subwarehouse_id)
    if not base:
        return None, {}
    grouped = {}
    for stock_line in available_stock_lines(db, base.id):
        code = stock_line.code.strip()
        if not code:
            continue
        item = grouped.setdefault(code, {"quantity": 0.0, "line": stock_line, "locations": {}})
        item["quantity"] += stock_line.quantity
        item["line"] = stock_line
        key = location_key(stock_line.location_code)
        if key:
            item["locations"][key] = stock_line.location_code.strip()
    families = {}
    for code, item in grouped.items():
        if abs(float(item["quantity"] or 0)) <= 1e-9:
            continue  # Los SKU con stock 0 no se cuentan (si aparecen, se agregan como sobrante).
        stock_line = item["line"]
        name = family_name(stock_line.family)
        entry = families.setdefault(family_key(name), {"family": name, "skus": {}, "values": defaultdict(float), "locations": {}})
        entry["skus"][code] = item
        entry["locations"].update(item["locations"])
        cost = stock_line.unit_cost
        if cost is not None and math.isfinite(cost):
            entry["values"][(stock_line.currency or "PEN").strip().upper() or "PEN"] += item["quantity"] * cost
    return base, families


def location_key(value) -> str:
    return " ".join(str(value or "").split()).casefold()


def universe_value(entry) -> float:
    return sum(entry["values"].values())


def values_json(entry) -> str:
    return json.dumps({currency: round(value, 2) for currency, value in sorted(entry["values"].items())})


def base_age_hours(base) -> float | None:
    imported = as_utc(getattr(base, "imported_at", None))
    if not imported:
        return None
    return (datetime.now(timezone.utc) - imported).total_seconds() / 3600


# ---------- Plazos ----------

def plan_dates(payload, today: date) -> tuple[date, date]:
    modality = payload.modality
    if modality == "MES":
        if not payload.month:
            raise HTTPException(422, "Elige el mes del plan.")
        year, month = map(int, payload.month.split("-"))
        if not 1 <= month <= 12:
            raise HTTPException(422, "El mes elegido no es válido.")
        start, end = date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    elif modality == "DIAS":
        if not payload.days:
            raise HTTPException(422, "Indica el plazo en días.")
        start = payload.start_date or today
        end = start + timedelta(days=payload.days - 1)
    elif modality == "RANGO":
        if not payload.start_date or not payload.end_date:
            raise HTTPException(422, "Indica la fecha de inicio y la fecha de fin.")
        start, end = payload.start_date, payload.end_date
        if end < start:
            raise HTTPException(422, "La fecha de fin debe ser igual o posterior a la de inicio.")
    else:
        if not payload.cycle_days:
            raise HTTPException(422, "Indica la duración del ciclo en días.")
        start = payload.start_date or today
        end = start + timedelta(days=payload.cycle_days - 1)
    if (end - start).days + 1 > MAX_SPAN_DAYS:
        raise HTTPException(422, f"El plazo no puede superar {MAX_SPAN_DAYS} días.")
    if end < today:
        raise HTTPException(422, "El plazo elegido ya terminó.")
    return start, end


# ---------- Consultas ----------

def plan_lines(db, plan_id):
    return db.scalars(select(models.InventoryPlanLine).where(models.InventoryPlanLine.plan_id == plan_id)
                      .order_by(models.InventoryPlanLine.position, models.InventoryPlanLine.id)).all()


def open_plan_for(db, warehouse_id, subwarehouse_id, *, exclude=None):
    query = select(models.InventoryPlan).where(
        models.InventoryPlan.warehouse_id == warehouse_id,
        models.InventoryPlan.subwarehouse_id.is_(None) if subwarehouse_id is None
        else models.InventoryPlan.subwarehouse_id == subwarehouse_id,
        models.InventoryPlan.status.in_(OPEN_PLAN))
    if exclude:
        query = query.where(models.InventoryPlan.id != exclude)
    return db.scalar(query.limit(1))


def open_audit_for(db, warehouse_id, subwarehouse_id, *, exclude_plan=None):
    """Toma abierta en la ubicación. Con exclude_plan no cuenta las tomas de las líneas de ese plan."""
    query = select(models.Audit).where(
        models.Audit.warehouse_id == warehouse_id,
        models.Audit.subwarehouse_id.is_(None) if subwarehouse_id is None
        else models.Audit.subwarehouse_id == subwarehouse_id,
        models.Audit.status.in_(OPEN_AUDIT))
    if exclude_plan:
        query = query.where(or_(models.Audit.plan_id.is_(None), models.Audit.plan_id != exclude_plan))
    return db.scalar(query.limit(1))


def counting_lines(lines):
    return [line for line in lines if line.status == "EN_CONTEO"]


def active_locations(db, lines) -> dict:
    """Ubicaciones de cada línea en conteo, según las líneas de su toma: {id de línea: {clave: código}}."""
    by_audit = {line.audit_id: line.id for line in counting_lines(lines) if line.audit_id}
    result = defaultdict(dict)
    if by_audit:
        for audit_id, code in db.execute(select(models.AuditLine.audit_id, models.AuditLine.location_code)
                                         .where(models.AuditLine.audit_id.in_(list(by_audit)))):
            key = location_key(code)
            if key:
                result[by_audit[audit_id]][key] = code.strip()
    return result


def location_conflicts(locations, active, lines, audits) -> list[dict]:
    """Líneas en conteo que comparten alguna ubicación con `locations` (las de una línea por iniciar)."""
    names = {line.id: line for line in lines}
    conflicts = []
    for line_id, taken in active.items():
        shared = sorted((taken[key] for key in locations.keys() & taken.keys()), key=str.casefold)
        if shared:
            line = names[line_id]
            audit = audits.get(line.audit_id)
            conflicts.append(dict(line_id=line_id, family=line.family, assignee_name=audit.responsible if audit else "",
                                  locations=shared[:6], count=len(shared)))
    return conflicts


def conflict_text(family, conflicts) -> str:
    total = sum(item["count"] for item in conflicts)
    sample = ", ".join(conflicts[0]["locations"][:3]) + ("…" if total > 3 else "")
    owners = ", ".join(f"{item['family']} ({item['assignee_name']})" for item in conflicts)
    return (f"La línea {family} comparte {total} {'ubicación' if total == 1 else 'ubicaciones'} ({sample}) "
            f"con {owners}, en conteo.")


def can_count(user: models.User) -> bool:
    """Usuario activo con acceso a Toma de inventario: puede ser gestor de una línea."""
    return bool(user and user.active and user.deleted_at is None
                and (user.role == "ADMIN" or "audits" in serialize_permissions(user.permissions_json)))


def gestor_or_error(db, user_id) -> models.User:
    gestor = db.get(models.User, user_id)
    if not can_count(gestor):
        raise HTTPException(422, "El gestor elegido no está activo o no tiene acceso a Toma de inventario.")
    return gestor


def gestor_open_audit(db, user_id):
    """Toma de una línea de plan que el gestor aún tiene abierta (en cualquier plan)."""
    return db.scalar(select(models.Audit).where(
        models.Audit.assigned_user_id == user_id, models.Audit.plan_id.is_not(None),
        models.Audit.status.in_(OPEN_AUDIT)).order_by(models.Audit.id).limit(1))


def locked_plan(db, plan_id) -> models.InventoryPlan:
    begin_write(db)
    plan = db.get(models.InventoryPlan, plan_id, with_for_update=True)
    if not plan:
        raise HTTPException(404, "Plan no encontrado.")
    return plan


def renumber(lines):
    for index, line in enumerate(lines, start=1):
        line.position = index


def annul_audit(db, audit, reason, actor=SYSTEM):
    if audit is None or audit.status == ANNULLED:
        return
    audit.status = ANNULLED
    audit.cancelled_at = models.utcnow()
    audit.cancelled_by = actor
    audit.cancel_reason = reason
    db.add(models.AuditLog(audit_id=audit.id, actor=actor, action="ANULAR_AUDITORIA", details=reason))


# ---------- Ciclo de vida ----------

def sync_plan(db, plan, today=None) -> bool:
    """Aplica el vencimiento y el paso a evaluación. Devuelve True si cambió algo."""
    if plan.status != "ABIERTO":
        return False
    today = today or lima_today()
    lines = plan_lines(db, plan.id)
    changed = False
    current = []
    for line in counting_lines(lines):
        audit = db.get(models.Audit, line.audit_id) if line.audit_id else None
        if audit is None or audit.status == ANNULLED:
            line.status, line.started_at = "PENDIENTE", None
            changed = True
        else:
            current.append((line, audit))
    if today > plan.end_date:
        # Cada línea en conteo se resuelve por separado: la ya contada tiene días de gracia para cerrarse.
        in_grace = False
        for line, audit in current:
            if audit.status in COUNTED_AUDIT and today <= plan.end_date + timedelta(days=GRACE_DAYS):
                in_grace = True
                continue
            annul_audit(db, audit, f"Plazo del plan {plan.number} vencido con la línea {line.family} sin cerrar.")
            line.status = "INCONCLUSA"
            log(db, plan, "LINEA_INCONCLUSA", f"{line.family}: el plazo venció antes de cerrar la línea.", line=line)
            changed = True
        if in_grace:
            return changed
        plan.status = "EVALUACION"
        pending = sum(line.status == "PENDIENTE" for line in lines)
        log(db, plan, "PLAZO_VENCIDO", f"Plazo vencido el {plan.end_date.isoformat()}; {pending} líneas sin contar.")
        return True
    if lines and all(line.status in DONE_LINE for line in lines):
        plan.status = "EVALUACION"
        log(db, plan, "LINEAS_COMPLETAS", f"{len(lines)} líneas cerradas; pasa a la evaluación del almacén.")
        return True
    return changed


def on_tramo_closed(db, audit, actor):
    """La toma de una línea se cerró: la línea queda cerrada y, si era la última, el plan pasa a evaluación."""
    if not audit.plan_line_id:
        return
    line = db.get(models.InventoryPlanLine, audit.plan_line_id)
    plan = db.get(models.InventoryPlan, audit.plan_id)
    if not line or not plan or line.audit_id != audit.id:
        return
    rows = db.scalars(select(models.AuditLine).where(models.AuditLine.audit_id == audit.id)).all()
    line.counted = sum(row.physical_qty is not None for row in rows)
    line.exact = sum(row.physical_qty is not None and row.physical_qty == row.system_qty for row in rows)
    line.status, line.closed_at = "CERRADA", models.utcnow()
    eri = round(line.exact / line.counted * 100, 2) if line.counted else None
    log(db, plan, "LINEA_CERRADA", f"{line.family}: {audit.number} cerrada; ERI {eri if eri is not None else '—'} %.",
        actor=actor, line=line)
    if plan.status == "ABIERTO":
        lines = plan_lines(db, plan.id)
        if all(item.status in DONE_LINE for item in lines):
            plan.status = "EVALUACION"
            log(db, plan, "LINEAS_COMPLETAS", f"{len(lines)} líneas cerradas; pasa a la evaluación del almacén.")


def on_tramo_annulled(db, audit, actor):
    """Anular la toma de una línea la devuelve a pendiente, en su mismo turno."""
    if not audit.plan_line_id:
        return
    line = db.get(models.InventoryPlanLine, audit.plan_line_id)
    plan = db.get(models.InventoryPlan, audit.plan_id)
    if not line or not plan or plan.status not in OPEN_PLAN or line.audit_id != audit.id:
        return
    if line.status not in ("EN_CONTEO", "CERRADA"):
        return
    line.status, line.started_at, line.closed_at, line.counted, line.exact = "PENDIENTE", None, None, 0, 0
    log(db, plan, "LINEA_REABIERTA", f"{line.family}: la toma {audit.number} se anuló; la línea vuelve a pendiente.",
        actor=actor, line=line)
    if plan.status == "EVALUACION" and lima_today() <= plan.end_date:
        plan.status = "ABIERTO"


def check_family_turn(db, audit, family) -> bool:
    """SKU de otra familia durante la toma de una línea.

    Si su línea aún tiene turno en el plan, se rechaza (se cuenta en su turno). Si su línea ya se cerró,
    devuelve True: entra como sobrante en la línea actual, sin stock de sistema (ya se contó en la suya).
    """
    if not audit.plan_id:
        return False
    key = family_key(family)
    own = db.get(models.InventoryPlanLine, audit.plan_line_id)
    if own and family_key(own.family) == key:
        return False
    lines = [line for line in plan_lines(db, audit.plan_id) if family_key(line.family) == key]
    other = next((line for line in lines if line.status in ("PENDIENTE", "EN_CONTEO")), None)
    if other and other.status == "EN_CONTEO":
        owner = db.get(models.Audit, other.audit_id) if other.audit_id else None
        raise HTTPException(409, f"El SKU pertenece a la línea {other.family}, en conteo por "
                                 f"{owner.responsible if owner else 'otro gestor'}. Entrégaselo o avísale para que lo cuente.")
    if other:
        raise HTTPException(409, f"El SKU pertenece a la línea {other.family}, que tiene su propio turno en el plan "
                                 f"(posición {other.position}). Cuéntalo cuando llegue esa línea.")
    return any(line.status == "CERRADA" for line in lines)


# ---------- Serialización ----------

def line_values(line) -> dict:
    """Valorizado de la línea por moneda. Una línea sin stock no tiene valor: ni programado ni cubierto."""
    if line.status == "SIN_STOCK":
        return {}
    try:
        return {key: float(value) for key, value in json.loads(line.values_json or "{}").items()}
    except (TypeError, ValueError):
        return {}


def series_last_counts(db, plan) -> dict:
    """Última fecha de cierre de cada familia en toda la serie (ciclos del plan)."""
    series = plan.series_id or plan.id
    rows = db.execute(select(models.InventoryPlanLine.family, func.max(models.InventoryPlanLine.closed_at))
                      .join(models.InventoryPlan, models.InventoryPlan.id == models.InventoryPlanLine.plan_id)
                      .where(func.coalesce(models.InventoryPlan.series_id, models.InventoryPlan.id) == series,
                             models.InventoryPlanLine.status == "CERRADA")
                      .group_by(models.InventoryPlanLine.family)).all()
    return {family_key(family): as_utc(closed) for family, closed in rows if closed}


def plan_alerts(db, plan, lines, today):
    alerts = []
    if plan.status != "ABIERTO":
        return alerts
    days_left = (plan.end_date - today).days
    pending = [line for line in lines if line.status in ("PENDIENTE", "EN_CONTEO")]
    if today > plan.end_date:
        alerts.append(dict(tone="serious", text=f"Plazo vencido: hay {GRACE_DAYS} días de gracia para conciliar y cerrar "
                                                 "las líneas ya contadas. No se pueden iniciar líneas nuevas."))
    elif pending and days_left <= 3:
        alerts.append(dict(tone="warning", text=f"Quedan {days_left + 1} días de plazo y {len(pending)} líneas por cerrar."))
    for current in counting_lines(lines):
        started = as_utc(current.started_at)
        if started and datetime.now(timezone.utc) - started >= timedelta(days=STALE_LINE_DAYS):
            alerts.append(dict(tone="warning", text=f"La línea {current.family} lleva más de {STALE_LINE_DAYS} días en conteo: "
                                                     "el stock de sistema se tomó al iniciarla."))
    if plan.modality == "CICLICO" and plan.max_idle_days:
        last = series_last_counts(db, plan)
        series_start = plan.start_date
        stale = []
        for line in lines:
            if line.status in DONE_LINE:
                continue
            counted = last.get(family_key(line.family))
            since = counted.astimezone(LIMA).date() if counted else series_start
            if (today - since).days > plan.max_idle_days:
                stale.append(line.family)
        if stale:
            names = ", ".join(stale[:3]) + (f" y {len(stale) - 3} más" if len(stale) > 3 else "")
            alerts.append(dict(tone="serious", text=f"{len(stale)} familias superan {plan.max_idle_days} días sin contarse: {names}."))
    return alerts


def serialize(db, plan, today=None, *, detail=True):
    today = today or lima_today()
    lines = plan_lines(db, plan.id)
    audits = {audit.id: audit for audit in db.scalars(select(models.Audit).where(models.Audit.plan_id == plan.id))}
    done = [line for line in lines if line.status in DONE_LINE]
    closed = [line for line in lines if line.status == "CERRADA"]
    totals, done_values = Counter(), Counter()
    for line in lines:
        values = line_values(line)
        totals.update(values)
        if line.status in DONE_LINE:
            done_values.update(values)
    counted = sum(line.counted for line in closed)
    exact = sum(line.exact for line in closed)
    sku_total = sum(line.sku_count for line in lines)
    sku_done = sum(line.sku_count for line in done)
    pct = lambda part, whole: round(part / whole * 100, 2) if whole else None  # noqa: E731
    counting = counting_lines(lines)
    current = counting[0] if counting else None
    parallel = plan.max_parallel or 1
    following = next((line for line in lines if line.status == "PENDIENTE"), None)
    progress_by_audit = dict((audit_id, (total, done)) for audit_id, total, done in db.execute(
        select(models.AuditLine.audit_id, func.count(), func.count(models.AuditLine.physical_qty))
        .where(models.AuditLine.audit_id.in_([line.audit_id for line in counting if line.audit_id]))
        .group_by(models.AuditLine.audit_id)).all()) if counting else {}

    def active(line):
        audit = audits.get(line.audit_id)
        total, done = progress_by_audit.get(line.audit_id, (0, 0))
        return dict(id=line.id, family=line.family, position=line.position, audit_id=line.audit_id,
                    audit_number=audit.number if audit else None, audit_status=audit.status if audit else None,
                    assignee_id=audit.assigned_user_id if audit else None,
                    assignee_name=audit.responsible if audit else "", started_at=iso(line.started_at),
                    skus_counted=done, skus_total=total)

    evaluation = db.scalar(select(models.WarehouseEvaluation).where(models.WarehouseEvaluation.plan_id == plan.id))
    result = dict(
        id=plan.id, number=plan.number, warehouse_id=plan.warehouse_id, subwarehouse_id=plan.subwarehouse_id,
        modality=plan.modality, modality_label=MODALITY_LABELS.get(plan.modality, plan.modality), scope=plan.scope,
        start_date=plan.start_date.isoformat(), end_date=plan.end_date.isoformat(),
        cycle_days=plan.cycle_days, max_idle_days=plan.max_idle_days,
        series_id=plan.series_id or plan.id, cycle_number=plan.cycle_number,
        responsible=plan.responsible, observations=plan.observations, status=plan.status,
        close_reason=plan.close_reason, created_by=plan.created_by, created_at=iso(plan.created_at),
        closed_at=iso(plan.closed_at), closed_by=plan.closed_by, cancelled_at=iso(plan.cancelled_at),
        cancelled_by=plan.cancelled_by, cancel_reason=plan.cancel_reason,
        days_left=(plan.end_date - today).days, expired=today > plan.end_date,
        not_started=today < plan.start_date,
        progress=dict(
            lines_total=len(lines), lines_done=len(done), lines_pct=pct(len(done), len(lines)),
            skus_total=sku_total, skus_done=sku_done, skus_pct=pct(sku_done, sku_total),
            values=[dict(currency=currency, total=round(total, 2), done=round(done_values[currency], 2),
                         pct=pct(done_values[currency], total)) for currency, total in totals.most_common()],
            counted=counted, exact=exact, eri=pct(exact, counted),
            lines_closed=len(closed), lines_counting=len(counting),
            lines_pending=sum(line.status == "PENDIENTE" for line in lines),
            lines_without_stock=sum(line.status == "SIN_STOCK" for line in lines),
            lines_uncounted=sum(line.status in ("INCONCLUSA", "NO_CONTADA") for line in lines),
            # Tocadas: líneas que ya se empezaron a contar (en conteo, cerradas o inconclusas).
            lines_touched=sum(line.status in ("EN_CONTEO", "CERRADA", "INCONCLUSA") for line in lines),
            segments=[dict(id=line.id, position=line.position, family=line.family, status=line.status)
                      for line in lines],
        ),
        max_parallel=parallel, slots_free=max(0, parallel - len(counting)),
        active_lines=[active(line) for line in counting],
        current_line_id=current.id if current else None,
        next_line_id=following.id if following and len(counting) < parallel else None,
        evaluation=dict(id=evaluation.id, score_percent=evaluation.score_percent, auditor=evaluation.auditor,
                        observations=evaluation.observations, scores=json.loads(evaluation.scores_json or "[]"))
        if evaluation else None,
    )
    if plan.status == "ABIERTO" and detail:
        # Cruces de cada línea pendiente con las líneas en conteo y la siguiente sugerida sin cruces.
        conflicts, suggested, known = {}, following, None
        if counting:
            base, families = stock_universe(db, plan.warehouse_id, plan.subwarehouse_id)
            active_map = active_locations(db, lines)
            known = bool(base) and any(entry["locations"] for entry in families.values())
            suggested = None
            for line in lines:
                entry = families.get(family_key(line.family)) if line.status == "PENDIENTE" else None
                if not entry:
                    continue
                found = location_conflicts(entry["locations"], active_map, lines, audits)
                if found:
                    conflicts[str(line.id)] = found
                elif suggested is None:
                    suggested = line
        result["conflicts"] = conflicts
        result["locations_known"] = known
        result["suggested_line_id"] = suggested.id if suggested and len(counting) < parallel else None
    if not detail:
        current_audit = audits.get(current.audit_id) if current else None
        result["current_line"] = dict(family=current.family, audit_id=current.audit_id,
                                      audit_number=current_audit.number if current_audit else None) if current else None
        return result
    result["alerts"] = plan_alerts(db, plan, lines, today)
    result["lines"] = []
    for line in lines:
        audit = audits.get(line.audit_id) if line.audit_id else None
        result["lines"].append(dict(
            id=line.id, family=line.family, position=line.position, origin=line.origin, sku_count=line.sku_count,
            values=line_values(line), status=line.status, postponed=line.postponed, postpone_reason=line.postpone_reason,
            recount=line.recount, recount_reason=line.recount_reason, audit_id=line.audit_id,
            audit_number=audit.number if audit else None, audit_status=audit.status if audit else None,
            assignee_id=audit.assigned_user_id if audit else None, assignee_name=audit.responsible if audit else "",
            started_at=iso(line.started_at), closed_at=iso(line.closed_at), counted=line.counted, exact=line.exact,
            eri=pct(line.exact, line.counted) if line.status == "CERRADA" else None))
    result["tramos"] = [dict(id=audit.id, number=audit.number, status=audit.status, plan_line_id=audit.plan_line_id,
                             created_at=iso(audit.created_at), closed_at=iso(audit.closed_at))
                        for audit in sorted(audits.values(), key=lambda item: item.id)]
    events = db.scalars(select(models.InventoryPlanLog).where(models.InventoryPlanLog.plan_id == plan.id)
                        .order_by(models.InventoryPlanLog.id.desc()).limit(200)).all()
    result["events"] = [dict(id=event.id, action=event.action, details=event.details, actor=event.actor,
                             plan_line_id=event.plan_line_id, created_at=iso(event.created_at)) for event in events]
    return result


def audit_payload(audit):
    return dict(id=audit.id, number=audit.number, warehouse_id=audit.warehouse_id, subwarehouse_id=audit.subwarehouse_id,
                period=audit.period, status=audit.status, responsible=audit.responsible, audit_type=audit.audit_type,
                assigned_user_id=audit.assigned_user_id,
                observations=audit.observations, created_at=iso(audit.created_at), snapshot_at=iso(audit.snapshot_at),
                closed_at=iso(audit.closed_at), cancelled_at=None, cancelled_by=None, cancel_reason=None,
                plan_id=audit.plan_id, plan_line_id=audit.plan_line_id)


# ---------- Esquemas ----------

class PlanIn(BaseModel):
    warehouse_id: int
    subwarehouse_id: Optional[int] = None
    modality: Literal["MES", "DIAS", "RANGO", "CICLICO"]
    month: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    days: Optional[int] = Field(default=None, ge=1, le=MAX_SPAN_DAYS)
    cycle_days: Optional[int] = Field(default=None, ge=7, le=365)
    max_idle_days: Optional[int] = Field(default=None, ge=1, le=730)
    responsible: str = Field(min_length=1, max_length=120)
    observations: str = Field(default="", max_length=2000)
    # TODAS: el plan cubre todas las familias con stock. SELECCION: solo las familias elegidas, en ese orden.
    scope: Literal["TODAS", "SELECCION"] = "TODAS"
    families: list[str] = Field(default_factory=list, max_length=5000)
    max_parallel: int = Field(default=1, ge=1, le=MAX_PARALLEL)


class StartIn(BaseModel):
    # Sin línea: la siguiente pendiente del orden. Sin gestor: quien inicia la línea.
    line_id: Optional[int] = None
    assignee_id: Optional[int] = None
    # Solo administrador o supervisor: inicia la línea aunque comparta ubicaciones con otra en conteo.
    force_reason: str = Field(default="", max_length=500)
    # Solo administrador o supervisor: con el límite lleno, lo amplía en uno para abrir otra línea en paralelo.
    extend: bool = False


class AssignIn(BaseModel):
    assignee_id: int


class ParallelIn(BaseModel):
    max_parallel: int = Field(ge=1, le=MAX_PARALLEL)


class AddLineIn(BaseModel):
    family: str = Field(min_length=1, max_length=200)
    # FINAL: al final del orden. SIGUIENTE: antes de la primera línea pendiente.
    placement: Literal["FINAL", "SIGUIENTE"] = "FINAL"
    reason: str = Field(default="", max_length=500)


class ReasonIn(BaseModel):
    reason: str = Field(default="", max_length=500)


class EvaluationIn(BaseModel):
    scores: list[dict] = Field(min_length=1, max_length=200)
    observations: str = Field(default="", max_length=4000)
    auditor: str = Field(default="", max_length=120)


# ---------- Endpoints ----------

@router.get("/families")
def plan_families(warehouse_id: int, subwarehouse_id: int | None = None, db: Session = Depends(get_db)):
    """Vista previa del universo del plan: familias con SKU con stock, ordenadas por valor."""
    base, families = stock_universe(db, warehouse_id, subwarehouse_id)
    rows = sorted(families.values(), key=lambda entry: (-universe_value(entry), entry["family"].casefold()))
    age = base_age_hours(base) if base else None
    return dict(
        base=dict(id=base.id, imported_at=iso(base.imported_at), age_hours=round(age, 1) if age is not None else None,
                  stale=age is not None and age > STALE_BASE_HOURS) if base else None,
        families=[dict(family=entry["family"], sku_count=len(entry["skus"]),
                       values={currency: round(value, 2) for currency, value in sorted(entry["values"].items())})
                  for entry in rows],
        open_plan=(lambda plan: dict(id=plan.id, number=plan.number) if plan else None)(
            open_plan_for(db, warehouse_id, subwarehouse_id)),
        open_audit=(lambda audit: dict(id=audit.id, number=audit.number) if audit else None)(
            open_audit_for(db, warehouse_id, subwarehouse_id)),
    )


@router.get("/gestores")
def list_gestores(db: Session = Depends(get_db)):
    """Usuarios que pueden contar una línea, con la toma de plan que tengan abierta."""
    users = [user for user in db.scalars(select(models.User).order_by(models.User.display_name)) if can_count(user)]
    busy = {audit.assigned_user_id: audit for audit in db.scalars(select(models.Audit).where(
        models.Audit.assigned_user_id.is_not(None), models.Audit.plan_id.is_not(None),
        models.Audit.status.in_(OPEN_AUDIT)).order_by(models.Audit.id.desc()))}
    return [dict(id=user.id, name=actor_name(user), username=user.username, role=user.role,
                 open_audit=dict(id=busy[user.id].id, number=busy[user.id].number) if user.id in busy else None)
            for user in users]


@router.get("")
def list_plans(warehouse_id: int | None = None, status: str = Query("", max_length=20), db: Session = Depends(get_db)):
    query = select(models.InventoryPlan)
    if warehouse_id is not None:
        query = query.where(models.InventoryPlan.warehouse_id == warehouse_id)
    if status:
        query = query.where(models.InventoryPlan.status == status)
    plans = db.scalars(query.order_by(models.InventoryPlan.id.desc()).limit(300)).all()
    today = lima_today()
    if any(sync_plan(db, plan, today) for plan in plans if plan.status == "ABIERTO"):
        db.commit()
    return [serialize(db, plan, today, detail=False) for plan in plans]


@router.get("/{plan_id}")
def get_plan(plan_id: int, db: Session = Depends(get_db)):
    plan = db.get(models.InventoryPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Plan no encontrado.")
    today = lima_today()
    if sync_plan(db, plan, today):
        db.commit()
    return serialize(db, plan, today)


@router.post("", status_code=201)
def create_plan(payload: PlanIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    begin_write(db)
    warehouse = db.get(models.Warehouse, payload.warehouse_id, with_for_update=True)
    if not warehouse:
        raise HTTPException(404, "Almacén no encontrado.")
    if not warehouse.active:
        raise HTTPException(409, "El almacén está desactivado.")
    if payload.subwarehouse_id:
        sub = db.get(models.Subwarehouse, payload.subwarehouse_id)
        if not sub or sub.warehouse_id != warehouse.id:
            raise HTTPException(400, "El subalmacén no corresponde al almacén seleccionado.")
        if not sub.active:
            raise HTTPException(409, "El subalmacén está desactivado.")
    sub_id = payload.subwarehouse_id or None
    if payload.max_parallel > 1 and not supervises(user):
        raise HTTPException(403, "Solo un administrador o supervisor puede crear un plan con líneas en paralelo.")
    existing = open_plan_for(db, warehouse.id, sub_id)
    if existing:
        raise HTTPException(409, f"Ya existe un plan abierto para esta ubicación: {existing.number}.")
    audit = open_audit_for(db, warehouse.id, sub_id)
    if audit:
        raise HTTPException(409, f"Hay una toma abierta en esta ubicación ({audit.number}). Ciérrala o anúlala antes de crear el plan.")
    base, families = stock_universe(db, warehouse.id, sub_id)
    if not base:
        raise HTTPException(409, "No hay una base de stock cargada para esta ubicación. Carga la data maestra antes de crear el plan.")
    if not families:
        raise HTTPException(409, "La base de stock vigente no tiene SKU con stock.")
    today = lima_today()
    start, end = plan_dates(payload, today)
    requested, order, unknown = set(), [], []
    for name in payload.families:
        key = family_key(name)
        if key not in families:
            unknown.append(family_name(name))
        elif key not in requested:
            requested.add(key)
            order.append(families[key])
    if payload.scope == "SELECCION":
        if unknown:
            raise HTTPException(409, f"Sin SKU con stock en la base vigente: {', '.join(unknown[:5])}"
                                     f"{f' y {len(unknown) - 5} más' if len(unknown) > 5 else ''}.")
        if not order:
            raise HTTPException(422, "Elige al menos una línea para inventariar.")
    else:
        order += sorted((entry for key, entry in families.items() if key not in requested),
                        key=lambda entry: (-universe_value(entry), entry["family"].casefold()))
    cycle = payload.cycle_days if payload.modality == "CICLICO" else None
    plan = models.InventoryPlan(
        number=f"PENDING-{uuid.uuid4().hex}", warehouse_id=warehouse.id, subwarehouse_id=sub_id,
        modality=payload.modality, scope=payload.scope, start_date=start, end_date=end, cycle_days=cycle,
        max_parallel=payload.max_parallel,
        max_idle_days=(payload.max_idle_days or cycle) if payload.modality == "CICLICO" else None,
        responsible=" ".join(payload.responsible.split()), observations=payload.observations.strip(),
        created_by=actor_name(user))
    db.add(plan)
    db.flush()
    plan.number = f"PLN-{as_utc(plan.created_at).year}-{plan.id:06d}"
    plan.series_id = plan.id
    for position, entry in enumerate(order, start=1):
        db.add(models.InventoryPlanLine(plan_id=plan.id, family=entry["family"], position=position,
                                        sku_count=len(entry["skus"]), values_json=values_json(entry)))
    log(db, plan, "CREAR_PLAN",
        f"{MODALITY_LABELS[plan.modality]} del {start.isoformat()} al {end.isoformat()}; {len(order)} líneas"
        f"{' elegidas' if plan.scope == 'SELECCION' else ''}; hasta {plan.max_parallel} en paralelo; base #{base.id}.",
        actor=actor_name(user))
    db.commit()
    return serialize(db, plan, today)


def ensure_product(db, code, stock_line):
    product = db.scalar(select(models.Product).where(models.Product.code == code))
    if product is None:
        product = models.Product(code=code, description=stock_line.description, family=stock_line.family,
                                 unit=stock_line.unit, unit_cost=stock_line.unit_cost, currency=stock_line.currency)
        db.add(product)
        db.flush()
    return product


@router.post("/{plan_id}/start")
def start_next_line(plan_id: int, request: Request, payload: Optional[StartIn] = None, db: Session = Depends(get_db)):
    """Inicia una línea con su gestor. Hasta `max_parallel` líneas en conteo a la vez, una por gestor.

    Sin `line_id` se inicia la siguiente pendiente del orden. Con una línea en conteo, solo un administrador o
    supervisor abre otra en paralelo; también son los únicos que delegan una línea a otro gestor. Con `extend`
    amplían en uno el límite de líneas en paralelo para abrirla.
    """
    user = current_user(request)
    payload = payload or StartIn()
    admin = supervises(user)
    plan = locked_plan(db, plan_id)
    today = lima_today()
    sync_plan(db, plan, today)
    if plan.status != "ABIERTO":
        db.commit()
        raise HTTPException(409, "El plan ya no admite conteos: está en evaluación o cerrado.")
    if today < plan.start_date:
        raise HTTPException(409, f"El plan inicia el {plan.start_date.strftime('%d/%m/%Y')}.")
    if today > plan.end_date:
        db.commit()
        raise HTTPException(409, "El plazo del plan venció: solo se pueden cerrar las líneas en curso.")
    lines = plan_lines(db, plan.id)
    counting = counting_lines(lines)
    parallel = plan.max_parallel or 1
    if counting and not admin:
        names = ", ".join(line.family for line in counting)
        raise HTTPException(403, f"{'La línea' if len(counting) == 1 else 'Las líneas'} {names} "
                                 f"{'está' if len(counting) == 1 else 'están'} en conteo. Al cerrarla podrás iniciar la "
                                 "siguiente; abrir otra en paralelo es de un administrador o supervisor.")
    extended = None
    if len(counting) >= parallel:
        if payload.extend and parallel < MAX_PARALLEL:
            extended = (parallel, parallel + 1)
            parallel += 1
        elif payload.extend:
            raise HTTPException(409, f"El plan ya cuenta {MAX_PARALLEL} líneas a la vez, el máximo permitido.")
        elif parallel == 1:
            raise HTTPException(409, f"La línea {counting[0].family} está en conteo. Ciérrala antes de iniciar la siguiente"
                                     " o abre otra línea en paralelo.")
        else:
            raise HTTPException(409, f"Ya hay {len(counting)} líneas en conteo, el máximo de este plan. "
                                     "Cierra una o amplía el límite.")
    assignee_id = payload.assignee_id or user.id
    if assignee_id != user.id and not admin:
        raise HTTPException(403, "Solo un administrador o supervisor puede delegar una línea a otro gestor.")
    gestor = gestor_or_error(db, assignee_id)
    busy = gestor_open_audit(db, gestor.id)
    if busy and not admin:
        raise HTTPException(409, f"Ya tienes la toma {busy.number} en curso. Ciérrala antes de iniciar otra línea.")
    audit = open_audit_for(db, plan.warehouse_id, plan.subwarehouse_id, exclude_plan=plan.id)
    if audit:
        raise HTTPException(409, f"Hay otra toma abierta en esta ubicación ({audit.number}). Ciérrala antes de continuar el plan.")
    base, families = stock_universe(db, plan.warehouse_id, plan.subwarehouse_id)
    if not base:
        raise HTTPException(409, "No hay una base de stock vigente para esta ubicación.")
    actor = actor_name(user)
    known = {family_key(line.family) for line in lines}
    # Solo una base de stock cargada después de crear el plan agrega familias nuevas. Con la misma base, una familia
    # desconocida solo puede venir de un cambio de línea de un SKU, que corrige la base y el maestro sin abrir líneas.
    fresh_base = as_utc(base.imported_at) > as_utc(plan.created_at)
    for key, entry in sorted(families.items(), key=lambda item: -universe_value(item[1])):
        if key not in known and plan.scope != "SELECCION" and fresh_base:
            line = models.InventoryPlanLine(plan_id=plan.id, family=entry["family"], position=len(lines) + 1,
                                            origin="AGREGADA", sku_count=len(entry["skus"]), values_json=values_json(entry))
            db.add(line)
            db.flush()
            lines.append(line)
            log(db, plan, "LINEA_AGREGADA", f"{entry['family']}: familia nueva en la base de stock; se agrega al final.",
                actor=actor, line=line)

    def without_stock(line):
        line.status, line.closed_at, line.sku_count, line.values_json = "SIN_STOCK", models.utcnow(), 0, "{}"
        log(db, plan, "LINEA_SIN_STOCK", f"{line.family}: sin SKU con stock al llegar su turno.", actor=actor, line=line)

    taken = active_locations(db, lines)
    plan_audits = {audit.id: audit for audit in db.scalars(
        select(models.Audit).where(models.Audit.id.in_([line.audit_id for line in counting if line.audit_id])))}

    def crossings(line, line_entry):
        return location_conflicts(line_entry["locations"], taken, lines, plan_audits)

    chosen, entry, conflicts, free = None, None, [], None
    if payload.line_id is not None:
        chosen = next((line for line in lines if line.id == payload.line_id), None)
        if not chosen:
            raise HTTPException(404, "Línea no encontrada en el plan.")
        if chosen.status != "PENDIENTE":
            raise HTTPException(409, f"La línea {chosen.family} no está pendiente.")
        entry = families.get(family_key(chosen.family))
        if not entry:
            without_stock(chosen)
            sync_plan(db, plan, today)
            db.commit()
            raise HTTPException(409, f"La línea {chosen.family} ya no tiene SKU con stock en la base vigente.")
        conflicts = crossings(chosen, entry)
        if conflicts:
            free = next((line for line in lines if line.status == "PENDIENTE" and line.id != chosen.id
                         and families.get(family_key(line.family))
                         and not crossings(line, families[family_key(line.family)])), None)
    else:
        # La siguiente del orden que no comparte ubicaciones; si todas las comparten, la primera con stock.
        first = None
        for line in lines:
            if line.status != "PENDIENTE":
                continue
            line_entry = families.get(family_key(line.family))
            if not line_entry:
                if first is None:
                    without_stock(line)
                continue
            if not crossings(line, line_entry):
                chosen, entry = line, line_entry
                break
            if first is None:
                first = (line, line_entry)
        if chosen is None and first:
            chosen, entry = first
            conflicts = crossings(chosen, entry)
    if conflicts:
        message = conflict_text(chosen.family, conflicts)
        if payload.line_id is None:
            message += " Todas las líneas pendientes comparten ubicaciones con las líneas en conteo."
        elif free:
            message += f" Siguiente línea sin cruces: {free.family}."
        reason = " ".join(payload.force_reason.split())
        if not admin:
            db.commit()
            raise HTTPException(409, message + " Espera a que se cierre esa línea o pide a un administrador o supervisor que autorice el inicio.")
        if len(reason) < 10:
            db.commit()
            raise HTTPException(409, message + " Puedes iniciarla igual indicando el motivo.")
    if not chosen:
        sync_plan(db, plan, today)
        db.commit()
        raise HTTPException(409, "No quedan líneas pendientes en el plan.")
    warnings = []
    # Todas las líneas en paralelo deben compararse contra el mismo corte de stock.
    if any(audit.snapshot_at and as_utc(audit.snapshot_at) != as_utc(base.imported_at) for audit in db.scalars(
            select(models.Audit).where(models.Audit.id.in_([line.audit_id for line in counting if line.audit_id])))):
        warnings.append("La base de stock cambió desde que se iniciaron las otras líneas en conteo: "
                        "esta línea usa un corte distinto.")
    age = base_age_hours(base)
    if age is not None and age > STALE_BASE_HOURS:
        warnings.append(f"La base de stock tiene {round(age)} horas. Actualízala para que el stock de sistema sea el del día.")
    audit = models.Audit(number=f"PENDING-{uuid.uuid4().hex}", warehouse_id=plan.warehouse_id,
                         subwarehouse_id=plan.subwarehouse_id, period=today.strftime("%Y-%m"), status="EN_PROCESO",
                         responsible=actor_name(gestor), audit_type="PARCIAL", assigned_user_id=gestor.id,
                         observations=f"{plan.number} · línea {chosen.position}: {chosen.family}",
                         plan_id=plan.id, plan_line_id=chosen.id)
    db.add(audit)
    db.flush()
    audit.number = f"AUD-{as_utc(audit.created_at).year}-{audit.id:06d}"
    audit.snapshot_at = base.imported_at
    for code, item in sorted(entry["skus"].items()):
        stock_line = item["line"]
        product = ensure_product(db, code, stock_line)
        db.add(models.AuditLine(audit_id=audit.id, product_id=product.id, system_qty=item["quantity"],
                                snapshot_code=code, snapshot_description=stock_line.description,
                                snapshot_family=stock_line.family, snapshot_unit=stock_line.unit,
                                snapshot_unit_cost=stock_line.unit_cost, snapshot_currency=stock_line.currency,
                                location_code=stock_line.location_code or "", lot=stock_line.lot or ""))
    if extended:
        plan.max_parallel = extended[1]
        log(db, plan, "LIMITE_PARALELO", f"Líneas en paralelo: {extended[0]} → {extended[1]}, para abrir {chosen.family}.",
            actor=actor)
    if counting:
        log(db, plan, "LINEA_PARALELA", f"{chosen.family} se abre en paralelo con "
            f"{', '.join(line.family for line in counting)}.", actor=actor, line=chosen)
    chosen.status, chosen.audit_id, chosen.started_at = "EN_CONTEO", audit.id, models.utcnow()
    chosen.closed_at, chosen.counted, chosen.exact = None, 0, 0
    chosen.sku_count, chosen.values_json = len(entry["skus"]), values_json(entry)
    db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action="CREAR_AUDITORIA",
                           details=f"Plan {plan.number}; línea {chosen.position}: {chosen.family}; base #{base.id}; "
                                   f"{len(entry['skus'])} SKU con stock; tipo PARCIAL; corte {iso(base.imported_at)}"))
    log(db, plan, "LINEA_INICIADA", f"{chosen.family}: toma {audit.number} con {len(entry['skus'])} SKU; "
        f"gestor {actor_name(gestor)}.", actor=actor, line=chosen)
    if conflicts:
        log(db, plan, "CRUCE_AUTORIZADO", f"{conflict_text(chosen.family, conflicts)} Motivo: "
            f"{' '.join(payload.force_reason.split())}", actor=actor, line=chosen)
        warnings.append("Línea iniciada compartiendo ubicaciones con otra en conteo: coordina a los gestores en esas ubicaciones.")
    db.commit()
    return dict(plan=serialize(db, plan, today), audit=audit_payload(audit), warnings=warnings)


@router.post("/{plan_id}/lines/{line_id}/assign")
def assign_line(plan_id: int, line_id: int, payload: AssignIn, request: Request, db: Session = Depends(get_db)):
    """Reasigna la toma de una línea en conteo a otro gestor (administrador o supervisor)."""
    user = current_user(request)
    if not supervises(user):
        raise HTTPException(403, "Solo un administrador o supervisor puede reasignar una línea.")
    plan = locked_plan(db, plan_id)
    line = next((item for item in plan_lines(db, plan.id) if item.id == line_id), None)
    if not line:
        raise HTTPException(404, "Línea no encontrada en el plan.")
    audit = db.get(models.Audit, line.audit_id, with_for_update=True) if line.audit_id else None
    if line.status != "EN_CONTEO" or audit is None or audit.status not in OPEN_AUDIT:
        raise HTTPException(409, "Solo se reasigna una línea en conteo.")
    gestor = gestor_or_error(db, payload.assignee_id)
    previous, name = audit.responsible, actor_name(gestor)
    audit.assigned_user_id, audit.responsible = gestor.id, name
    db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action="REASIGNAR_GESTOR",
                           details=f"Gestor: {previous} → {name}"))
    log(db, plan, "LINEA_REASIGNADA", f"{line.family}: gestor {previous} → {name}.", actor=actor_name(user), line=line)
    db.commit()
    return serialize(db, plan)


@router.post("/{plan_id}/parallel")
def set_parallel(plan_id: int, payload: ParallelIn, request: Request, db: Session = Depends(get_db)):
    """Cambia cuántas líneas pueden contarse a la vez (administrador o supervisor). Las líneas ya en conteo siguen."""
    user = current_user(request)
    if not supervises(user):
        raise HTTPException(403, "Solo un administrador o supervisor puede cambiar las líneas en paralelo.")
    plan = locked_plan(db, plan_id)
    if plan.status not in OPEN_PLAN:
        raise HTTPException(409, "El plan está cerrado o anulado.")
    previous = plan.max_parallel or 1
    plan.max_parallel = payload.max_parallel
    log(db, plan, "LIMITE_PARALELO", f"Líneas en paralelo: {previous} → {payload.max_parallel}.", actor=actor_name(user))
    db.commit()
    return serialize(db, plan)


@router.post("/{plan_id}/lines")
def add_line(plan_id: int, payload: AddLineIn, request: Request, db: Session = Depends(get_db)):
    """Agrega a un plan en curso una línea de la base de stock vigente que no estaba en el plan (administrador o
    supervisor), al final del orden o como la siguiente, con motivo. Un plan en evaluación vuelve a estar en curso."""
    user = current_user(request)
    if not supervises(user):
        raise HTTPException(403, "Solo un administrador o supervisor puede agregar líneas a un plan en curso.")
    plan = locked_plan(db, plan_id)
    today = lima_today()
    if sync_plan(db, plan, today):
        db.commit()
        plan = locked_plan(db, plan_id)
    if plan.status not in OPEN_PLAN:
        raise HTTPException(409, "El plan está cerrado o anulado.")
    if today > plan.end_date:
        raise HTTPException(409, "El plazo del plan venció: no se pueden agregar líneas.")
    reason = clean_reason(payload.reason, what="el motivo para agregar la línea")
    lines = plan_lines(db, plan.id)
    key = family_key(payload.family)
    existing = next((line for line in lines if family_key(line.family) == key), None)
    if existing:
        raise HTTPException(409, f"La línea {existing.family} ya está en el plan (posición {existing.position}).")
    base, families = stock_universe(db, plan.warehouse_id, plan.subwarehouse_id)
    entry = families.get(key)
    if not base or not entry:
        raise HTTPException(409, f"La línea {family_name(payload.family)} no tiene SKU con stock en la base vigente de esta ubicación.")
    line = models.InventoryPlanLine(plan_id=plan.id, family=entry["family"], position=len(lines) + 1, origin="AGREGADA",
                                    sku_count=len(entry["skus"]), values_json=values_json(entry))
    db.add(line)
    db.flush()
    slot = len(lines)
    if payload.placement == "SIGUIENTE":
        slot = next((index for index, item in enumerate(lines) if item.status == "PENDIENTE"), len(lines))
    lines.insert(slot, line)
    renumber(lines)
    reopened = plan.status == "EVALUACION"
    plan.status = "ABIERTO"
    where = "como la siguiente del orden" if payload.placement == "SIGUIENTE" else "al final del orden"
    log(db, plan, "LINEA_AGREGADA", f"{line.family}: {len(entry['skus'])} SKU con stock; se agrega {where}"
        f"{' y el plan vuelve a estar en curso' if reopened else ''}. Motivo: {reason}", actor=actor_name(user), line=line)
    db.commit()
    return serialize(db, plan, today)


@router.post("/{plan_id}/lines/{line_id}/postpone")
def postpone_line(plan_id: int, line_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    """Pospone una línea bloqueada: pasa al final del orden. Solo una vez por línea."""
    user = current_user(request)
    plan = locked_plan(db, plan_id)
    if sync_plan(db, plan):
        db.commit()
        plan = locked_plan(db, plan_id)
    if plan.status != "ABIERTO":
        raise HTTPException(409, "El plan no está abierto.")
    lines = plan_lines(db, plan.id)
    line = next((item for item in lines if item.id == line_id), None)
    if not line:
        raise HTTPException(404, "Línea no encontrada en el plan.")
    if line.status != "PENDIENTE":
        raise HTTPException(409, "Solo se puede posponer una línea pendiente. Si está en conteo, anula su toma primero.")
    if line.postponed:
        raise HTTPException(409, "Esta línea ya se pospuso una vez. Si sigue bloqueada, quedará pendiente al vencer el plazo.")
    reason = clean_reason(payload.reason, what="el motivo para posponer la línea")
    lines.remove(line)
    lines.append(line)
    renumber(lines)
    line.postponed, line.postpone_reason = True, reason
    log(db, plan, "LINEA_POSPUESTA", f"{line.family} pasa al final del orden. Motivo: {reason}", actor=actor_name(user), line=line)
    db.commit()
    return serialize(db, plan)


@router.post("/{plan_id}/lines/{line_id}/recount")
def recount_line(plan_id: int, line_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    """Reconteo de una línea cerrada (administrador): entra como la siguiente del orden y reemplaza el conteo."""
    user = current_user(request)
    if user.role != "ADMIN":
        raise HTTPException(403, "Solo un administrador puede ordenar el reconteo de una línea cerrada.")
    plan = locked_plan(db, plan_id)
    today = lima_today()
    if plan.status not in OPEN_PLAN:
        raise HTTPException(409, "El plan está cerrado o anulado.")
    if today > plan.end_date:
        raise HTTPException(409, "El plazo del plan venció: no se pueden programar reconteos.")
    lines = plan_lines(db, plan.id)
    line = next((item for item in lines if item.id == line_id), None)
    if not line:
        raise HTTPException(404, "Línea no encontrada en el plan.")
    if line.status != "CERRADA":
        raise HTTPException(409, "Solo se puede recontar una línea cerrada.")
    reason = clean_reason(payload.reason, what="el motivo del reconteo")
    lines.remove(line)
    slot = next((index for index, item in enumerate(lines) if item.status == "PENDIENTE"), len(lines))
    lines.insert(slot, line)
    renumber(lines)
    line.status, line.recount, line.recount_reason = "PENDIENTE", True, reason
    line.closed_at, line.counted, line.exact = None, 0, 0
    plan.status = "ABIERTO"
    log(db, plan, "RECONTEO_PROGRAMADO", f"{line.family} se recontará a continuación. Motivo: {reason}",
        actor=actor_name(user), line=line)
    db.commit()
    return serialize(db, plan, today)


def validated_scores(scores):
    try:
        values = [(float(row.get("score", 0)), float(row.get("max", 5))) for row in scores]
    except (AttributeError, TypeError, ValueError):
        raise HTTPException(400, "La evaluación contiene puntajes inválidos.")
    if any(not math.isfinite(score) or not math.isfinite(maximum) or maximum <= 0 or score < 1 or score > maximum
           for score, maximum in values):
        raise HTTPException(400, "La evaluación contiene puntajes inválidos.")
    total = sum(maximum for _, maximum in values)
    return round(sum(score for score, _ in values) / total * 100, 2) if total else 0


@router.post("/{plan_id}/evaluation")
def save_plan_evaluation(plan_id: int, payload: EvaluationIn, request: Request, db: Session = Depends(get_db)):
    """Evaluación del almacén: una sola por plan, cuando ya no quedan líneas por contar."""
    user = current_user(request)
    plan = locked_plan(db, plan_id)
    if sync_plan(db, plan):
        db.commit()
        plan = locked_plan(db, plan_id)
    if plan.status != "EVALUACION":
        raise HTTPException(409, "La evaluación del almacén se registra al final del plan, cuando no quedan líneas en conteo.")
    percent = validated_scores(payload.scores)
    item = db.scalar(select(models.WarehouseEvaluation).where(models.WarehouseEvaluation.plan_id == plan.id))
    if item is None:
        item = models.WarehouseEvaluation(plan_id=plan.id, audit_id=None, warehouse_id=plan.warehouse_id,
                                          subwarehouse_id=plan.subwarehouse_id, period=lima_today().strftime("%Y-%m"))
        db.add(item)
    item.scores_json = json.dumps(payload.scores, ensure_ascii=False)
    item.observations = payload.observations
    item.auditor = " ".join((payload.auditor or plan.responsible).split())
    item.score_percent = percent
    log(db, plan, "EVALUACION_GUARDADA", f"Evaluación del almacén {percent:.2f} %.", actor=actor_name(user))
    db.commit()
    return serialize(db, plan)


def next_cycle(db, plan, today, actor):
    """Crea el siguiente ciclo de un plan cíclico: primero lo que quedó sin contar, luego lo más antiguo."""
    base, families = stock_universe(db, plan.warehouse_id, plan.subwarehouse_id)
    previous = plan_lines(db, plan.id)
    carried = [line for line in previous if line.status in ("NO_CONTADA", "INCONCLUSA")]
    last = series_last_counts(db, plan)
    entries = {key: dict(family=entry["family"], sku_count=len(entry["skus"]), values=values_json(entry),
                         value=universe_value(entry)) for key, entry in families.items()}
    if entries and plan.scope == "SELECCION":  # el ciclo siguiente repite las líneas elegidas
        chosen = {family_key(line.family) for line in previous}
        entries = {key: entry for key, entry in entries.items() if key in chosen}
    if not entries:  # sin base: se repiten las familias del ciclo anterior
        entries = {family_key(line.family): dict(family=line.family, sku_count=line.sku_count, values=line.values_json,
                                                 value=sum(line_values(line).values())) for line in previous}
    order = []
    for line in carried:
        key = family_key(line.family)
        if key in entries:
            order.append((entries.pop(key), "ARRASTRE"))
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    rest = sorted(entries.items(), key=lambda item: (last.get(item[0]) or epoch, -item[1]["value"]))
    order += [(entry, "PLAN") for _, entry in rest]
    cycle = models.InventoryPlan(
        number=f"PENDING-{uuid.uuid4().hex}", warehouse_id=plan.warehouse_id, subwarehouse_id=plan.subwarehouse_id,
        modality="CICLICO", start_date=today, end_date=today + timedelta(days=plan.cycle_days - 1),
        cycle_days=plan.cycle_days, max_idle_days=plan.max_idle_days, series_id=plan.series_id or plan.id,
        cycle_number=plan.cycle_number + 1, scope=plan.scope, max_parallel=plan.max_parallel or 1,
        responsible=plan.responsible, observations=plan.observations,
        created_by=actor)
    db.add(cycle)
    db.flush()
    cycle.number = f"PLN-{as_utc(cycle.created_at).year}-{cycle.id:06d}"
    for position, (entry, origin) in enumerate(order, start=1):
        db.add(models.InventoryPlanLine(plan_id=cycle.id, family=entry["family"], position=position, origin=origin,
                                        sku_count=entry["sku_count"], values_json=entry["values"]))
    log(db, cycle, "CREAR_PLAN", f"Ciclo {cycle.cycle_number} de la serie de {plan.number}; {len(order)} líneas"
        f"{f', {len(carried)} arrastradas del ciclo anterior' if carried else ''}.", actor=actor)
    return cycle


@router.post("/{plan_id}/close")
def close_plan(plan_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    """Cierra el plan tras la evaluación. Con líneas sin contar queda como cierre parcial y exige un motivo."""
    user = current_user(request)
    plan = locked_plan(db, plan_id)
    today = lima_today()
    if sync_plan(db, plan, today):
        db.commit()
        plan = locked_plan(db, plan_id)
    if plan.status != "EVALUACION":
        raise HTTPException(409, "El plan se cierra cuando no quedan líneas por contar o vence su plazo.")
    if not db.scalar(select(models.WarehouseEvaluation.id).where(models.WarehouseEvaluation.plan_id == plan.id)):
        raise HTTPException(400, "Guarda la evaluación del almacén antes de cerrar el plan.")
    lines = plan_lines(db, plan.id)
    missing = [line for line in lines if line.status not in DONE_LINE]
    reason = clean_reason(payload.reason, what="el motivo del cierre parcial") if missing else " ".join(payload.reason.split())
    for line in missing:
        if line.status == "PENDIENTE":
            line.status = "NO_CONTADA"
    actor = actor_name(user)
    plan.status = "CERRADO_PARCIAL" if missing else "CERRADO"
    plan.closed_at, plan.closed_by, plan.close_reason = models.utcnow(), actor, reason
    done = len(lines) - len(missing)
    log(db, plan, "CERRAR_PLAN", f"{'Cierre parcial' if missing else 'Cierre'}: {done} de {len(lines)} líneas."
        + (f" Motivo: {reason}" if reason else ""), actor=actor)
    following = next_cycle(db, plan, today, actor) if plan.modality == "CICLICO" and plan.cycle_days else None
    db.commit()
    result = serialize(db, plan, today)
    result["next_plan"] = dict(id=following.id, number=following.number) if following else None
    return result


@router.post("/{plan_id}/cancel")
def cancel_plan(plan_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    """Anula el plan (administrador). Las líneas cerradas siguen siendo válidas; en cíclico se detiene la renovación."""
    user = current_user(request)
    if user.role != "ADMIN":
        raise HTTPException(403, "Solo un administrador puede anular un plan.")
    plan = locked_plan(db, plan_id)
    if plan.status not in OPEN_PLAN:
        raise HTTPException(409, "El plan ya está cerrado o anulado.")
    reason = clean_reason(payload.reason, what="el motivo de la anulación")
    actor = actor_name(user)
    for line in plan_lines(db, plan.id):
        if line.status == "EN_CONTEO":
            annul_audit(db, db.get(models.Audit, line.audit_id), f"Plan {plan.number} anulado: {reason}", actor)
            line.status = "INCONCLUSA"
    plan.status = ANNULLED
    plan.cancelled_at, plan.cancelled_by, plan.cancel_reason = models.utcnow(), actor, reason
    log(db, plan, "ANULAR_PLAN", f"Motivo: {reason}", actor=actor)
    db.commit()
    return serialize(db, plan)
