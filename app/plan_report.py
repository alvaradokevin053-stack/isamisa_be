"""Inventario general de un plan por líneas.

Consolida las tomas de las líneas de un plan en un solo inventario de la ubicación. Solo las líneas cerradas
forman parte del resultado oficial (ERI, faltantes, sobrantes y valorizado); las líneas en conteo se muestran con
su avance y las que no se contaron restan cobertura. Cada línea conserva su propio corte de stock (la base vigente
cuando se inició), por eso el detalle por línea indica la fecha de corte.
"""

from collections import Counter

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from . import models
from .dashboard import NON_INVENTORY, audit_metrics, first_counts, valid_cost
from .database import get_db
from .plans import as_utc, iso, line_values, lima_today, plan_lines, serialize, sync_plan


router = APIRouter(prefix="/api/inventory-plans")
TOP_DIFFERENCES = 25  # por moneda
UNCOUNTED = ("PENDIENTE", "NO_CONTADA", "INCONCLUSA")


def audit_rows(db, audit_ids):
    """Filas de conteo de las tomas, con los mismos criterios del Dashboard 360° (sin servicios ni no inventariables)."""
    if not audit_ids:
        return []
    snapshot = func.nullif(models.AuditLine.snapshot_code, "").is_not(None)
    unit_col = func.coalesce(case((snapshot, models.AuditLine.snapshot_unit), else_=models.Product.unit), "")
    category_col = func.coalesce(func.nullif(models.Product.category, ""), "Sin categoría")
    query = (select(models.AuditLine.id, models.AuditLine.audit_id, models.AuditLine.product_id,
                    models.AuditLine.system_qty, models.AuditLine.physical_qty, models.AuditLine.snapshot_unit_cost,
                    func.coalesce(func.nullif(models.AuditLine.snapshot_code, ""), models.Product.code).label("code"),
                    func.coalesce(func.nullif(models.AuditLine.snapshot_description, ""),
                                  models.Product.description).label("description"),
                    func.coalesce(func.nullif(models.AuditLine.snapshot_family, ""), models.Product.family,
                                  "Sin familia").label("family"),
                    models.AuditLine.location_code, models.AuditLine.reason, models.AuditLine.condition,
                    func.upper(func.trim(models.AuditLine.snapshot_currency)).label("currency"), unit_col.label("unit"))
             .join(models.Product, models.Product.id == models.AuditLine.product_id)
             .where(models.AuditLine.audit_id.in_(audit_ids),
                    ~func.upper(func.trim(category_col)).in_(NON_INVENTORY),
                    ~func.upper(func.trim(unit_col)).in_(NON_INVENTORY))
             .order_by(models.AuditLine.audit_id, models.AuditLine.id))
    return db.execute(query).all()


def differences_by_currency(differences, order=()):
    """Diferencias agrupadas por moneda, de mayor a menor valor absoluto; los montos de monedas distintas no se
    comparan entre sí. Los SKU sin costo van en su propio grupo, ordenados por cantidad."""
    groups = {}
    for item in differences:
        groups.setdefault(item["currency"] if item["value"] is not None else None, []).append(item)
    result = []
    for currency, items in groups.items():
        if currency is None:
            items.sort(key=lambda item: -abs(item["difference"]))
        else:
            items.sort(key=lambda item: (-abs(item["value"]), -abs(item["difference"])))
        shortage = sum(-item["value"] for item in items if currency and item["value"] < 0)
        surplus = sum(item["value"] for item in items if currency and item["value"] > 0)
        result.append(dict(currency=currency, total=len(items), shortages=sum(item["difference"] < 0 for item in items),
                           surpluses=sum(item["difference"] > 0 for item in items),
                           shortage=round(shortage, 2) if currency else None, surplus=round(surplus, 2) if currency else None,
                           net=round(surplus - shortage, 2) if currency else None, items=items[:TOP_DIFFERENCES]))
    # En el orden de las monedas del plan (el del valorizado), sin comparar montos entre monedas; sin costo al final.
    rank = {currency: index for index, currency in enumerate(order)}
    result.sort(key=lambda group: (group["currency"] is None, rank.get(group["currency"], len(rank)), group["currency"] or ""))
    return result


def difference_item(row, line):
    difference = row.physical_qty - row.system_qty
    cost = row.snapshot_unit_cost if valid_cost(row.snapshot_unit_cost, row.currency) else None
    return dict(code=row.code, description=row.description or "", family=row.family, line_position=line.position,
                line_family=line.family, unit=row.unit, location=row.location_code or "", system=row.system_qty,
                physical=row.physical_qty, difference=difference, currency=row.currency, unit_cost=cost,
                value=round(difference * cost, 2) if cost is not None else None, reason=row.reason or "",
                condition=row.condition or "NORMAL")


@router.get("/{plan_id}/consolidated")
def consolidated_inventory(plan_id: int, items: bool = False, db: Session = Depends(get_db)):
    """Inventario general del plan: resultado consolidado de las líneas cerradas, con el detalle por línea."""
    plan = db.get(models.InventoryPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Plan no encontrado.")
    today = lima_today()
    if sync_plan(db, plan, today):
        db.commit()
    lines = plan_lines(db, plan.id)
    audit_ids = [line.audit_id for line in lines if line.audit_id and line.status in ("CERRADA", "EN_CONTEO")]
    audits = {audit.id: audit for audit in db.scalars(select(models.Audit).where(models.Audit.id.in_(audit_ids)))} \
        if audit_ids else {}
    rows_by_audit = {}
    for row in audit_rows(db, list(audits)):
        rows_by_audit.setdefault(row.audit_id, []).append(row)
    initial = first_counts(db, list(audits)) if audits else {}

    closed_lines = [line for line in lines if line.status == "CERRADA" and line.audit_id in audits]
    closed_ids = {line.id for line in closed_lines}
    official = [row for line in closed_lines for row in rows_by_audit.get(line.audit_id, [])]
    totals = audit_metrics(official, initial)

    detail, differences, cutoffs = [], [], []
    for line in lines:
        audit = audits.get(line.audit_id) if line.audit_id else None
        rows = rows_by_audit.get(audit.id, []) if audit else []
        if audit and audit.snapshot_at:
            cutoffs.append(as_utc(audit.snapshot_at))
        detail.append(dict(
            id=line.id, position=line.position, family=line.family, status=line.status, origin=line.origin,
            recount=line.recount, sku_count=line.sku_count, values=line_values(line),
            audit_id=audit.id if audit else None, audit_number=audit.number if audit else None,
            gestor=audit.responsible if audit else "", cutoff=iso(audit.snapshot_at) if audit else None,
            started_at=iso(line.started_at), closed_at=iso(line.closed_at),
            official=line.id in closed_ids, metrics=audit_metrics(rows, initial) if audit else None))
        if line.id in closed_ids:
            differences.extend(difference_item(row, line) for row in rows
                               if row.physical_qty is not None and row.physical_qty != row.system_qty)

    planned_values, closed_values = Counter(), Counter()
    for line in lines:
        planned_values.update(line_values(line))
        if line.id in closed_ids:
            closed_values.update(line_values(line))
    sku_planned = sum(line.sku_count for line in lines if line.status != "SIN_STOCK")
    sku_closed = sum(line.sku_count for line in closed_lines)
    countable = [line for line in lines if line.status != "SIN_STOCK"]
    summary = serialize(db, plan, today, detail=False)
    result = dict(
        plan={key: summary[key] for key in (
            "id", "number", "warehouse_id", "subwarehouse_id", "modality", "modality_label", "scope", "start_date",
            "end_date", "cycle_number", "responsible", "status", "expired", "close_reason", "created_at", "closed_at",
            "closed_by", "evaluation", "progress")},
        scope=dict(
            lines_total=len(countable), lines_closed=len(closed_lines),
            lines_counting=sum(line.status == "EN_CONTEO" for line in lines),
            lines_missing=sum(line.status in UNCOUNTED for line in lines),
            lines_without_stock=sum(line.status == "SIN_STOCK" for line in lines),
            complete=bool(countable) and len(closed_lines) == len(countable),
            sku_planned=sku_planned, sku_closed=sku_closed,
            sku_pct=round(sku_closed / sku_planned * 100, 2) if sku_planned else None,
            values=[dict(currency=currency, planned=round(total, 2), closed=round(closed_values[currency], 2),
                         pct=round(closed_values[currency] / total * 100, 2) if total else None)
                    for currency, total in planned_values.most_common()],
            first_cutoff=min(cutoffs).isoformat() if cutoffs else None,
            last_cutoff=max(cutoffs).isoformat() if cutoffs else None,
        ),
        totals=totals,
        lines=detail,
        differences=differences_by_currency(differences, [currency for currency, _ in planned_values.most_common()]),
        differences_total=len(differences),
        generated_at=models.utcnow().isoformat(),
    )
    if items:
        line_by_audit = {line.audit_id: line for line in closed_lines}
        result["items"] = [dict(difference_item(row, line_by_audit[row.audit_id]) if row.physical_qty is not None else dict(
            code=row.code, description=row.description or "", family=row.family,
            line_position=line_by_audit[row.audit_id].position, line_family=line_by_audit[row.audit_id].family,
            unit=row.unit, location=row.location_code or "", system=row.system_qty, physical=None, difference=None,
            currency=row.currency, unit_cost=row.snapshot_unit_cost, value=None, reason="", condition=""),
            audit_number=audits[row.audit_id].number) for row in official]
    return result
