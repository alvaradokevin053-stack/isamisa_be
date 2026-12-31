"""Traslado de SKU entre líneas durante la toma: impacta la base de stock vigente, el maestro, el plan y las tomas en paralelo.

Hay una sola regla, sin decisiones para el gestor: la línea se corrige siempre en la base central y en el maestro, y el SKU
se cuenta una sola vez en el plan, sin perder lo ya contado.

- Línea destino en conteo: el SKU entra a su toma, con su conteo y observaciones si ya los tenía.
- Línea destino pendiente: se cuenta en su turno; lo ya contado espera en `CarriedCount` y aparece al iniciarla.
- Línea destino ya contada o fuera del plan (o pendiente, pero el SKU no tiene stock): se sigue contando en esta toma.
"""
import json
import math

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import models, plans
from .dashboard import record_initial_count
from .stock import current_stock_base

Audit, AuditLine, PlanLine, StockLine = models.Audit, models.AuditLine, models.InventoryPlanLine, models.StockLine
CHANGED = "La otra línea cambió de estado mientras tanto. Revisa el resumen y vuelve a confirmar."
EMPTY_LINE_NOTE = " La línea {family} quedó sin SKU: su toma se anuló y la línea quedó cerrada sin stock."


def has_stock(quantity) -> bool:
    return abs(float(quantity or 0)) > 1e-9


def automatic_reason(physical_qty, system_qty) -> str:
    if physical_qty is None:
        return ""
    difference = float(physical_qty) - float(system_qty)
    return "FALTANTE" if difference < 0 else "SOBRANTE" if difference > 0 else ""


# ---------- Bloqueo y lectura del plan ----------

def lock_plan_audits(db: Session, plan_id: int | None):
    """Bloquea en orden las tomas abiertas del plan: dos traslados cruzados esperan en vez de interbloquearse."""
    if plan_id:
        db.scalars(select(Audit).where(Audit.plan_id == plan_id, Audit.status.in_(plans.OPEN_AUDIT)).order_by(Audit.id)
                   .with_for_update().execution_options(populate_existing=True)).all()


def plan_context(db: Session, audit: models.Audit, *, lock=False):
    """Plan de la toma, sus líneas y la línea que se cuenta. Fuera de un plan: (None, [], None)."""
    if not audit.plan_id:
        return None, [], None
    plan = db.get(models.InventoryPlan, audit.plan_id, with_for_update=lock or None)
    query = select(PlanLine).where(PlanLine.plan_id == audit.plan_id).order_by(PlanLine.position, PlanLine.id)
    if lock:
        # Las lecturas con bloqueo ven lo confirmado mientras se esperaba (MySQL usa REPEATABLE READ).
        query = query.with_for_update().execution_options(populate_existing=True)
    lines = db.scalars(query).all()
    return plan, lines, next((line for line in lines if line.id == audit.plan_line_id), None)


def line_audit(db: Session, line, *, lock=False):
    return db.get(Audit, line.audit_id, with_for_update=lock or None) if line and line.audit_id else None


def destination(db: Session, lines, family, *, lock=False):
    """Situación de una línea en el plan: (FUERA | CONTEO | PENDIENTE | CONTADA, línea, toma)."""
    line = next((item for item in lines if plans.family_key(item.family) == plans.family_key(family)), None)
    if line is None:
        return "FUERA", None, None
    if line.status in ("PENDIENTE", "SIN_STOCK"):
        return "PENDIENTE", line, None
    audit = line_audit(db, line, lock=lock)
    return ("CONTEO" if line.status == "EN_CONTEO" and audit and audit.status == "EN_PROCESO" else "CONTADA"), line, audit


def moves_out(kind, system_qty) -> bool:
    """Si el SKU pasa a la línea destino; si no, nadie más lo contaría y se queda en esta toma con su nueva línea."""
    # Una línea pendiente arma su toma solo con SKU con stock.
    return kind == "CONTEO" or (kind == "PENDIENTE" and has_stock(system_qty))


def shift_plan_line(line, audit_line, sign: int):
    """Suma (+1) o resta (-1) el SKU a la cantidad de SKU y al valorizado de una línea del plan.

    Los SKU sin stock en sistema (hallazgos) no forman parte de lo programado."""
    if line is None or not has_stock(audit_line.system_qty):
        return
    line.sku_count = max(0, (line.sku_count or 0) + sign)
    cost = audit_line.snapshot_unit_cost
    if cost is None or not math.isfinite(cost):
        return
    values = plans.line_values(line)
    currency = (audit_line.snapshot_currency or "PEN").strip().upper() or "PEN"
    values[currency] = values.get(currency, 0.0) + sign * float(audit_line.system_qty or 0) * float(cost)
    line.values_json = json.dumps({key: round(value, 2) for key, value in sorted(values.items()) if abs(value) >= 0.005})


# ---------- Base central del almacén y maestro ----------

def stock_rows(db: Session, audit: models.Audit, code: str, *, lock=False):
    """Base vigente de la ubicación y los registros del SKU en ella."""
    base = current_stock_base(db, audit.warehouse_id, audit.subwarehouse_id, lock=lock)
    if not base:
        return None, []
    query = select(StockLine).where(StockLine.stock_import_id == base.id, StockLine.code == code,
                                    StockLine.deleted_at.is_(None)).order_by(StockLine.id)
    return base, db.scalars(query.with_for_update() if lock else query).all()


def set_central_family(db: Session, audit: models.Audit, product: models.Product | None, code: str, family: str) -> int:
    """Corrige la línea en la base vigente (sin crear otra versión) y en el maestro. Devuelve los registros cambiados."""
    _, rows = stock_rows(db, audit, code, lock=True)
    for row in rows:
        row.family = family
    if product:
        product.family = product.family_override = family
    return len(rows)


def register_stock_sku(db: Session, audit: models.Audit, line: models.AuditLine, family: str) -> bool:
    """Agrega a la base vigente un SKU que no figuraba, con el stock de sistema que tiene en la toma."""
    base, rows = stock_rows(db, audit, line.snapshot_code, lock=True)
    if not base or rows:
        return False
    db.add(StockLine(
        stock_import_id=base.id, code=line.snapshot_code, family=family, description=line.snapshot_description,
        unit=line.snapshot_unit, quantity=line.system_qty or 0, currency=line.snapshot_currency or "PEN",
        unit_cost=line.snapshot_unit_cost or 0, location_code=line.location_code or "", lot=line.lot or ""))
    return True


# ---------- Movimiento entre tomas ----------

def detach_history(db: Session, line: models.AuditLine):
    """La trazabilidad y las evidencias se quedan en la toma donde se registraron."""
    for table in (models.AuditLog, models.AuditEvidence):
        db.execute(update(table).where(table.audit_line_id == line.id).values(audit_line_id=None))


def set_count(db: Session, audit: models.Audit, line: models.AuditLine, quantity, actor: str, *, reason=""):
    line.physical_qty = quantity
    line.reason = (reason if quantity is not None else "") or automatic_reason(quantity, line.system_qty)
    line.count_confirmed = False
    if quantity is not None:
        record_initial_count(db, audit, line.id, quantity, actor)


def move_line(db: Session, line: models.AuditLine, target: models.Audit, family: str, *, actor: str):
    """Pasa el SKU a otra toma en conteo con su mismo stock de sistema y, si ya se contó, con su conteo."""
    detach_history(db, line)
    counted = line.physical_qty
    twin = db.scalar(select(AuditLine).where(AuditLine.audit_id == target.id, AuditLine.product_id == line.product_id)
                     .with_for_update())
    if twin:
        # Ya se había agregado allí como hallazgo: queda un solo registro, con el stock contado una vez.
        twin.system_qty = max(twin.system_qty or 0, line.system_qty or 0)
        twin.snapshot_family = family
        total = twin.physical_qty if counted is None else (twin.physical_qty or 0) + counted
        for field in ("notes", "location_code", "lot"):
            if not getattr(twin, field):
                setattr(twin, field, getattr(line, field))
        if line.condition == "FALLADO":
            twin.condition = "FALLADO"
        db.delete(line)
        set_count(db, target, twin, total, actor)
        return twin
    line.audit_id = target.id
    line.snapshot_family = family
    set_count(db, target, line, counted, actor, reason=line.reason)
    return line


CARRIED_FIELDS = ("physical_qty", "reason", "condition", "notes", "location_code", "lot")


def count_text(item) -> str:
    """Lo registrado de un SKU, para la trazabilidad y los avisos."""
    parts = ["por contar" if item.physical_qty is None else f"con conteo {item.physical_qty:g}"]
    if item.condition == "FALLADO":
        parts.append("fallado")
    if item.notes:
        parts.append(f"observación: {item.notes}")
    return "; ".join(parts)


def carried_count(db: Session, plan_id: int, product_id: int, *, take=False):
    """Conteo que espera el turno de una línea pendiente. Con `take` se retira para usarlo."""
    query = select(models.CarriedCount).where(models.CarriedCount.plan_id == plan_id, models.CarriedCount.product_id == product_id)
    found = db.scalars(query.with_for_update() if take else query).first()
    if found and take:
        db.delete(found)
    return found


def keep_for_turn(db: Session, plan, audit, line):
    carried_count(db, plan.id, line.product_id, take=True)
    if line.physical_qty is None and not line.notes:
        return
    db.add(models.CarriedCount(plan_id=plan.id, product_id=line.product_id, counted_by=audit.responsible, source=audit.number,
                               **{field: getattr(line, field) for field in CARRIED_FIELDS}))


def apply_carried(db: Session, plan, audit, actor: str) -> int:
    """Registra en la toma recién iniciada los conteos que llegaron con SKU de otras líneas."""
    db.flush()
    pairs = db.execute(select(models.CarriedCount, AuditLine).join(
        AuditLine, AuditLine.product_id == models.CarriedCount.product_id).where(
        models.CarriedCount.plan_id == plan.id, AuditLine.audit_id == audit.id)).all()
    for carried, line in pairs:
        line.condition, line.notes = carried.condition, carried.notes
        line.location_code = carried.location_code or line.location_code
        line.lot = carried.lot or line.lot
        set_count(db, audit, line, carried.physical_qty, actor, reason=carried.reason)
        db.add(models.AuditLog(audit_id=audit.id, audit_line_id=line.id, actor=actor, action="RECIBIR_SKU",
                               details=f"{line.snapshot_code}: llegó de la toma {carried.source} ({carried.counted_by}), {count_text(carried)}."))
        db.delete(carried)
    return len(pairs)


def close_if_empty(db: Session, audit, plan_line, plan, code, family, actor) -> bool:
    """Si la toma de la línea se quedó sin SKU, se anula y la línea queda cerrada sin stock (no hay nada que contar)."""
    db.flush()
    if db.scalars(select(AuditLine.id).where(AuditLine.audit_id == audit.id).limit(1).with_for_update()).first():
        return False
    plans.annul_audit(db, audit, f"La línea quedó sin SKU: su último SKU, {code}, pasó a la línea {family}.", actor=actor)
    if plan_line:
        plan_line.status, plan_line.closed_at = "SIN_STOCK", models.utcnow()
        plan_line.sku_count, plan_line.values_json = 0, "{}"
        plans.log(db, plan, "LINEA_SIN_STOCK", f"{plan_line.family}: sin SKU tras pasar {code} a la línea {family}; "
                  f"la toma {audit.number} se anuló.", actor=actor, line=plan_line)
        db.flush()
    plans.sync_plan(db, plan)
    return True


def receive(db: Session, kind, plan, line, source, target, audit_line, *, detail, actor) -> str:
    """Entrega el SKU a la línea destino (en conteo o pendiente) y devuelve dónde se contará."""
    if kind == "CONTEO":
        shift_plan_line(line, audit_line, 1)
        moved = move_line(db, audit_line, target, line.family, actor=actor)
        state = count_text(moved)
        db.add(models.AuditLog(audit_id=target.id, audit_line_id=moved.id, actor=actor, action="RECIBIR_SKU",
                               details=f"{detail} Entró a esta toma {state}."))
        return f"entró a la toma {target.number} ({target.responsible}), {state}"
    if line.status == "SIN_STOCK":
        line.status, line.closed_at = "PENDIENTE", None
        plans.log(db, plan, "LINEA_REABIERTA", f"{line.family}: vuelve a pendiente al recibir {audit_line.snapshot_code}.",
                  actor=actor, line=line)
    shift_plan_line(line, audit_line, 1)
    keep_for_turn(db, plan, source, audit_line)
    if audit_line.physical_qty is not None:
        return f"llegará {count_text(audit_line)} al turno de esa línea (posición {line.position})"
    return f"se contará en el turno de esa línea (posición {line.position})"


# ---------- Traer un SKU de otra línea ----------

def plan_audit_line(db: Session, audit: models.Audit, lines, product_id: int, *, lock=False):
    """El SKU en la toma vigente de otra línea del plan: (registro, toma, línea del plan), primero las tomas en conteo."""
    by_audit = {line.audit_id: line for line in lines if line.audit_id and line.audit_id != audit.id
                and line.status not in ("PENDIENTE", "SIN_STOCK")}
    if not by_audit:
        return None, None, None
    query = select(AuditLine).where(AuditLine.audit_id.in_(list(by_audit)), AuditLine.product_id == product_id)
    found = []
    for row in db.scalars(query.with_for_update() if lock else query):
        owner = db.get(Audit, row.audit_id)
        if owner.status != plans.ANNULLED:
            found.append((row, owner, by_audit[owner.id]))
    return min(found, key=lambda item: item[1].status != "EN_PROCESO", default=(None, None, None))


def bring_origin(db: Session, audit: models.Audit, product: models.Product, *, lock=False) -> dict:
    """De dónde saldría un SKU para contarlo en esta toma y con qué stock de sistema entraría."""
    plan, lines, own = plan_context(db, audit, lock=lock)
    base, rows = stock_rows(db, audit, product.code, lock=lock)
    stock = sum(row.quantity for row in rows)
    family = rows[0].family if rows else product.family
    result = dict(plan=plan, lines=lines, own=own, rows=rows, family=plans.family_name(family), system_qty=stock,
                  source=None, source_audit=None, source_line=None, kind="LIBRE", registered=None)
    if not own:
        return result
    row, owner, source_line = plan_audit_line(db, audit, lines, product.id, lock=lock)
    if row and owner.status == "EN_PROCESO":
        return result | dict(kind="CONTEO", source=row, source_audit=owner, source_line=source_line,
                             system_qty=row.system_qty, registered=row)
    situation, line, _ = destination(db, lines, family)
    foreign = plans.family_key(family) != plans.family_key(own.family)
    if row:
        # Su stock ya se contó allí: aquí entra sin stock de sistema y lo encontrado es sobrante.
        return result | dict(kind="CONTADA", source_audit=owner, source_line=source_line, system_qty=0, registered=row)
    if foreign and situation == "PENDIENTE" and line.status == "PENDIENTE":
        return result | dict(kind="PENDIENTE", source_line=line, registered=carried_count(db, plan.id, product.id))
    return result
