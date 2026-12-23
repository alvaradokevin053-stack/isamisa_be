"""Read-only analytical views of audit snapshots and active stock bases."""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from math import isfinite
import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from .database import get_db
from .models import (Audit, AuditLine, AuditLog, InventoryPlan, InventoryPlanLine, Product, StockImport, StockLine,
                     Subwarehouse, Warehouse)
from .stock import current_stock_ids


router = APIRouter()
LIMA = timezone(timedelta(hours=-5))
INITIAL_ACTION = "REGISTRAR_CONTEO_INICIAL"
NON_INVENTORY = ("SERVICIO", "SERVICIOS", "NO INVENTARIABLE")
CLOSED = ("CERRADO", "CERRADA")
ANNULLED = "ANULADO"
MONEY_FIELDS = ("programmed", "system", "physical", "shortage", "surplus")


def record_initial_count(db, audit, line_id, quantity, actor):
    db.add(AuditLog(audit_id=audit.id, audit_line_id=line_id, actor=actor,
                    action=INITIAL_ACTION, details=str(quantity)))


def percent(top, bottom):
    return round(100 * top / bottom, 2) if bottom else None


def as_utc(value):
    """SQLite and MySQL return naive datetimes; they were written in UTC."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def audit_date(audit):
    return as_utc(audit.closed_at or audit.created_at).astimezone(LIMA).date()


def last_activity(db, audit_ids):
    """Latest audit-log timestamp of each audit as ISO-8601 in UTC; audits without logs are absent."""
    if not audit_ids:
        return {}
    rows = db.execute(select(AuditLog.audit_id, func.max(AuditLog.created_at))
                      .where(AuditLog.audit_id.in_(audit_ids)).group_by(AuditLog.audit_id))
    return {audit_id: as_utc(value).astimezone(timezone.utc).isoformat() for audit_id, value in rows if value}


def info(audit):
    return dict(id=audit.id, warehouse_id=audit.warehouse_id, subwarehouse_id=audit.subwarehouse_id,
                number=audit.number, period=audit.period, date=audit_date(audit).isoformat(),
                status=audit.status, responsible=audit.responsible, type=audit.audit_type)


def valid_cost(cost, currency):
    return cost is not None and isfinite(cost) and cost >= 0 and bool(currency)


def first_counts(db, audit_ids):
    initial = {}
    for line_id, action, details in db.execute(
        select(AuditLog.audit_line_id, AuditLog.action, AuditLog.details)
        .where(AuditLog.audit_id.in_(audit_ids), AuditLog.audit_line_id.is_not(None),
               AuditLog.action.in_((INITIAL_ACTION, "ACTUALIZAR_CONTEO")))
        .order_by(AuditLog.id)
    ):
        if line_id in initial:
            continue
        if action != INITIAL_ACTION:
            match = re.match(r".*?: conteo pendiente → ([^;]+);", details)
            if not match:
                continue
            details = match[1]
        try:
            value = float(details)
        except (ValueError, TypeError):
            continue
        if isfinite(value):
            initial[line_id] = value
    return initial


def audit_metrics(rows, initial):
    counts = Counter()
    skus, counted_skus = set(), set()
    money = defaultdict(Counter)
    units = defaultdict(Counter)
    for row in rows:
        counts["planned"] += 1
        skus.add(row.product_id)
        cost, currency = row.snapshot_unit_cost, row.currency
        valued = valid_cost(cost, currency)
        if valued:
            money[currency]["programmed"] += row.system_qty * cost
        else:
            counts["unvalued"] += 1
        if not row.unit:
            counts["unknown_unit"] += 1
        if row.id in initial:
            counts["initial_counted"] += 1
            counts["initial_exact"] += initial[row.id] == row.system_qty
        physical = row.physical_qty
        if physical is None:
            continue
        if row.unit:
            units[row.unit]["system"] += row.system_qty
            units[row.unit]["physical"] += physical
        counts["counted"] += 1
        counted_skus.add(row.product_id)
        difference = physical - row.system_qty
        counts["exact" if difference == 0 else "short" if difference < 0 else "over"] += 1
        if valued:
            value = money[currency]
            value["valued_counted"] += 1
            value["system"] += row.system_qty * cost
            value["physical"] += physical * cost
            value["shortage"] += max(-difference, 0) * cost
            value["surplus"] += max(difference, 0) * cost
    totals = []
    for currency, value in sorted(money.items()):
        record = {key: round(value[key], 2) if key == "programmed" or value["valued_counted"] else None
                  for key in MONEY_FIELDS}
        absolute = value["shortage"] + value["surplus"]
        record.update(currency=currency, valued_counted=value["valued_counted"],
                      absolute=round(absolute, 2) if value["valued_counted"] else None,
                      net=round(value["surplus"] - value["shortage"], 2) if value["valued_counted"] else None,
                      risk=percent(absolute, value["system"]),
                      coverage=percent(value["system"], value["programmed"]))
        totals.append(record)
    keys = ("planned", "counted", "exact", "short", "over", "unvalued", "unknown_unit", "initial_counted")
    comparable_initial = counts["initial_counted"] == counts["counted"]
    return dict({key: counts[key] for key in keys},
                sku_count=len(skus), audited_skus=len(counted_skus), pending_skus=len(skus - counted_skus),
                pending=counts["planned"] - counts["counted"], differences=counts["short"] + counts["over"],
                eri=percent(counts["exact"], counts["counted"]),
                initial_eri=percent(counts["initial_exact"], counts["initial_counted"]) if comparable_initial else None,
                progress=percent(counts["counted"], counts["planned"]), money=totals,
                units=[dict(unit=unit, **{key: round(value, 4) for key, value in values.items()})
                       for unit, values in sorted(units.items())])


def current_stock(db, warehouse_id, subwarehouse_id, family, sku, category):
    bases = current_stock_ids()
    query = (select(StockImport.warehouse_id, StockImport.subwarehouse_id, StockLine.code,
                    StockLine.family, StockLine.unit, StockLine.currency, StockLine.quantity,
                    StockLine.unit_cost, Product.category)
             .select_from(StockImport).join(bases, StockImport.id == bases.c.id)
             .join(StockLine, StockLine.stock_import_id == StockImport.id)
             .outerjoin(Product, Product.code == StockLine.code)
             .where(StockLine.deleted_at.is_(None)))
    if warehouse_id is not None:
        query = query.where(StockImport.warehouse_id == warehouse_id)
    if subwarehouse_id is not None:
        query = query.where(StockImport.subwarehouse_id == (subwarehouse_id or None))
    grouped = {}
    families, categories, skus = set(), set(), set()
    for warehouse, sub, code, stock_family, unit, currency, qty, cost, group in db.execute(query):
        if (group or "").strip().upper() in NON_INVENTORY or (unit or "").strip().upper() in NON_INVENTORY:
            continue
        if abs(float(qty or 0)) <= 1e-9:
            continue  # Un SKU con stock 0 no forma parte del inventario a contar.
        if not category or category == (group or "Sin categoría"):
            families.add(stock_family or "Sin familia")
        if not family or family == (stock_family or "Sin familia"):
            categories.add(group or "Sin categoría")
        if (family and family != (stock_family or "Sin familia")) or (category and category != (group or "Sin categoría")):
            continue
        skus.add(code)
        if sku and sku != code.casefold():
            continue
        item = grouped.setdefault((warehouse, sub), dict(skus=set(), money=Counter(), unvalued=0))
        item["skus"].add(code)
        currency = (currency or "").strip().upper()
        if valid_cost(cost, currency):
            item["money"][currency] += qty * cost
        else:
            item["unvalued"] += 1
    totals, warehouses, active_skus = Counter(), defaultdict(Counter), set()
    locations = []
    for (warehouse, sub), item in grouped.items():
        active_skus.update(item["skus"])
        for currency, value in item["money"].items():
            totals[currency] += value
            warehouses[warehouse][currency] += value
        locations.append(dict(warehouse_id=warehouse, subwarehouse_id=sub, sku_count=len(item["skus"]),
                              money=money_list(item["money"])))
    stock = dict(sku_count=len(active_skus) if grouped else None, money=money_list(totals), locations=locations,
                warehouses=[dict(warehouse_id=warehouse, money=money_list(money)) for warehouse, money in warehouses.items()],
                unvalued=sum(item["unvalued"] for item in grouped.values()))
    return stock, families, categories, skus


def plan_rolling(entries, lines, families):
    """ERI móvil de una ubicación contada por líneas (familias) en planes de inventario parcial.

    entries: tomas de la ubicación, de la más reciente a la más antigua. Se toman las tomas de línea desde la
    última toma general; por familia, la toma cerrada más reciente es la vigente y la cerrada anterior es la previa.
    Una familia sin cierre aporta su toma abierta más reciente. Devuelve (vigentes, previas) por familia.
    """
    tramos = []
    for audit in entries:
        if audit.id not in families:
            break
        tramos.append(audit)
    current, previous = {}, {}
    for audit in tramos:
        family = families[audit.id]
        closed = audit.status in CLOSED
        if family not in current:
            current[family] = audit
        elif closed and current[family].status not in CLOSED:
            current[family] = audit
        elif closed and family not in previous and current[family] is not audit:
            if any(r.physical_qty is not None for r in lines[audit.id]):
                previous[family] = audit
    return current, previous


def plan_coverage(db, plan_id):
    """Avance del plan de una ubicación contada por líneas: el Dashboard 360° la suma a medida que cierran."""
    plan = db.get(InventoryPlan, plan_id) if plan_id else None
    if not plan:
        return None
    statuses = list(db.scalars(select(InventoryPlanLine.status).where(InventoryPlanLine.plan_id == plan.id)))
    total = sum(status != "SIN_STOCK" for status in statuses)
    closed = statuses.count("CERRADA")
    return dict(id=plan.id, number=plan.number, status=plan.status, lines_total=total, lines_closed=closed,
                lines_counting=statuses.count("EN_CONTEO"), complete=bool(total) and closed == total)


def money_list(totals):
    return [dict(currency=currency, value=round(value, 2)) for currency, value in sorted(totals.items())]


def product_metrics(audits, lines):
    products = {}
    for audit in audits:
        for row in lines[audit.id]:
            if row.physical_qty is None:
                continue
            item = products.setdefault(row.product_id, dict(code=row.code, description=row.description,
                family=row.family, audits=set(), shortages=set(), surpluses=set(), differences=set(),
                affected=set(), shortage=Counter(), surplus=Counter()))
            item["audits"].add(audit.id)
            diff = row.physical_qty - row.system_qty
            if not diff:
                continue
            side = "shortage" if diff < 0 else "surplus"
            item["differences"].add(audit.id)
            item["shortages" if diff < 0 else "surpluses"].add(audit.id)
            item["affected"].add(audit.warehouse_id)
            if valid_cost(row.snapshot_unit_cost, row.currency):
                item[side][row.currency] += abs(diff) * row.snapshot_unit_cost
    return [dict(product_id=product_id, code=p["code"], description=p["description"], family=p["family"],
                 audits=len(p["audits"]), shortages=len(p["shortages"]), surpluses=len(p["surpluses"]),
                 differences=len(p["differences"]), recurrence=percent(len(p["differences"]), len(p["audits"])),
                 shortage=money_list(p["shortage"]), surplus=money_list(p["surplus"]),
                 affected=sorted(p["affected"])) for product_id, p in products.items() if p["differences"]]


@router.get("/api/dashboard/management")
def management_dashboard(
    warehouse_id: int | None = None,
    subwarehouse_id: int | None = None,
    audit_id: int | None = None,
    period: str = Query("", max_length=7),
    period_from: str = Query("", max_length=7),
    period_to: str = Query("", max_length=7),
    start: date | None = None,
    end: date | None = None,
    family: str = Query("", max_length=100),
    category: str = Query("", max_length=100),
    sku: str = Query("", max_length=60),
    responsible: str = Query("", max_length=120),
    status: str = Query("", max_length=30),
    outcome: Literal["", "exact", "short", "over", "pending"] = "",
    db: Session = Depends(get_db),
):
    if start and end and start > end:
        raise HTTPException(400, "La fecha inicial debe ser anterior o igual a la fecha final.")

    sku = sku.strip().casefold()
    warehouses = [dict(id=w.id, name=w.name, active=bool(w.active)) for w in db.scalars(select(Warehouse).order_by(Warehouse.name))]
    # Every subwarehouse, even with a warehouse selected: the location selector lists all of them.
    subs = [dict(id=s.id, warehouse_id=s.warehouse_id, name=s.name, active=bool(s.active))
            for s in db.scalars(select(Subwarehouse).order_by(Subwarehouse.name))]
    # Las tomas anuladas no forman parte de ningún indicador.
    query = select(Audit).where(Audit.status != ANNULLED)
    if warehouse_id is not None:
        query = query.where(Audit.warehouse_id == warehouse_id)
    if subwarehouse_id is not None:
        query = query.where(Audit.subwarehouse_id == (subwarehouse_id or None))
    audits = db.scalars(query.order_by(Audit.period.desc(), Audit.created_at.desc(), Audit.id.desc())).all()
    exact_date = {a.id: audit_date(a) for a in audits}
    matching = [a for a in audits if (not period or a.period == period)
                and (not period_from or a.period >= period_from) and (not period_to or a.period <= period_to)
                and (not responsible or a.responsible == responsible) and (not status or a.status == status)
                and (not start or exact_date[a.id] >= start) and (not end or exact_date[a.id] <= end)]
    audit_ids = [audit.id for audit in matching]
    lines = defaultdict(list)
    families, categories, skus = set(), set(), set()
    concentration = defaultdict(Counter)
    descriptions = {}
    if audit_ids:
        code_col = func.coalesce(func.nullif(AuditLine.snapshot_code, ""), Product.code)
        snapshot = func.nullif(AuditLine.snapshot_code, "").is_not(None)
        family_col = func.coalesce(
            func.nullif(case((snapshot, AuditLine.snapshot_family), else_=Product.family), ""), "Sin familia")
        unit_col = func.coalesce(case((snapshot, AuditLine.snapshot_unit), else_=Product.unit), "")
        category_col = func.coalesce(func.nullif(Product.category, ""), "Sin categoría")
        line_query = (select(AuditLine.id, AuditLine.audit_id, AuditLine.product_id, AuditLine.system_qty,
                             AuditLine.physical_qty, AuditLine.snapshot_unit_cost, code_col.label("code"),
                             family_col.label("family"), category_col.label("category"),
                             func.coalesce(func.nullif(AuditLine.snapshot_description, ""), Product.description).label("description"),
                             func.upper(func.trim(AuditLine.snapshot_currency)).label("currency"), unit_col.label("unit"))
                      .join(Product, Product.id == AuditLine.product_id)
                      .where(AuditLine.audit_id.in_(audit_ids),
                             ~func.upper(func.trim(category_col)).in_(NON_INVENTORY),
                             ~func.upper(func.trim(unit_col)).in_(NON_INVENTORY)))
        for row in db.execute(line_query):
            if not sku or row.code.casefold() == sku:
                if not category or row.category == category:
                    families.add(row.family)
                if not family or row.family == family:
                    categories.add(row.category)
            if (family and row.family != family) or (category and row.category != category):
                continue
            skus.add(row.code)
            if sku and row.code.casefold() != sku:
                continue
            result = "pending" if row.physical_qty is None else "exact" if row.physical_qty == row.system_qty else (
                "short" if row.physical_qty < row.system_qty else "over")
            if not outcome or outcome == result:
                lines[row.audit_id].append(row)
    initial = first_counts(db, audit_ids) if audit_ids else {}
    history_audits = [a for a in matching if lines[a.id] or not (family or category or sku or outcome)]
    selected = [a for a in history_audits if audit_id is None or a.id == audit_id]
    groups = defaultdict(list)
    for audit in selected:
        groups[(audit.warehouse_id, audit.subwarehouse_id)].append(audit)

    tramo_ids = [a.id for a in selected if a.plan_line_id]
    plan_families = dict(db.execute(
        select(Audit.id, InventoryPlanLine.family).join(InventoryPlanLine, InventoryPlanLine.id == Audit.plan_line_id)
        .where(Audit.id.in_(tramo_ids))).all()) if tramo_ids else {}

    current_audits, current_rows, paired_current, previous_rows, reconciled_rows = [], [], [], [], []
    location_rows = {}
    locations = []
    for location, entries in groups.items():
        latest = next((a for a in entries if lines[a.id]), entries[0])
        if audit_id is None and latest.id in plan_families:
            # Ubicación contada por líneas: el ERI vigente es el último conteo cerrado de cada familia.
            rolling, rolling_prev = plan_rolling(entries, lines, plan_families)
            latest_rows = [row for audit in rolling.values() for row in lines[audit.id]]
            prior_rows = [row for audit in rolling_prev.values() for row in lines[audit.id]]
            current_audits.append(latest)
            location_rows[latest.id] = latest_rows
            current_rows.extend(latest_rows)
            reconciled_rows.extend(row for audit in rolling.values() if audit.status in CLOSED for row in lines[audit.id])
            current = audit_metrics(latest_rows, initial)
            prior = audit_metrics(prior_rows, initial) if rolling_prev else None
            if prior and current["eri"] is not None:
                paired_current.extend(row for family, audit in rolling.items() if family in rolling_prev
                                      for row in lines[audit.id])
                previous_rows.extend(prior_rows)
            for audit in rolling.values():
                for row in lines[audit.id]:
                    if row.physical_qty is not None and row.physical_qty != row.system_qty and valid_cost(row.snapshot_unit_cost, row.currency):
                        key = (*location, row.family, row.code, row.currency)
                        difference = row.physical_qty - row.system_qty
                        concentration[key]["shortage" if difference < 0 else "surplus"] += abs(difference) * row.snapshot_unit_cost
                        if not descriptions.get(row.code):
                            descriptions[row.code] = row.description or ""
            locations.append(dict(**info(latest), metrics=current, previous=prior, previous_id=None,
                                  rolling=dict(families=len(rolling), audits=sorted(a.id for a in rolling.values())),
                                  plan=plan_coverage(db, latest.plan_id)))
            continue
        previous_candidates = history_audits[history_audits.index(latest) + 1:] if audit_id is not None else entries[entries.index(latest) + 1:]
        previous = next((a for a in previous_candidates if (a.warehouse_id, a.subwarehouse_id) == location
                         and a.audit_type == latest.audit_type and a.status in CLOSED
                         and any(r.physical_qty is not None for r in lines[a.id])), None)
        latest_rows = lines[latest.id]
        current_audits.append(latest)
        location_rows[latest.id] = latest_rows
        current_rows.extend(latest_rows)
        if latest.status in CLOSED:
            reconciled_rows.extend(latest_rows)
        current = audit_metrics(latest_rows, initial)
        prior = audit_metrics(lines[previous.id], initial) if previous else None
        if prior and current["eri"] is not None:
            paired_current.extend(latest_rows)
            previous_rows.extend(lines[previous.id])
        for row in latest_rows:
            if row.physical_qty is not None and row.physical_qty != row.system_qty and valid_cost(row.snapshot_unit_cost, row.currency):
                key = (*location, row.family, row.code, row.currency)
                difference = row.physical_qty - row.system_qty
                concentration[key]["shortage" if difference < 0 else "surplus"] += abs(difference) * row.snapshot_unit_cost
                if not descriptions.get(row.code):
                    descriptions[row.code] = row.description or ""
        locations.append(dict(**info(latest), metrics=current, previous=prior,
                              previous_id=previous.id if previous else None))
    activity = last_activity(db, [audit.id for audit in selected])
    history = [dict(**info(audit), metrics=audit_metrics(lines[audit.id], initial), last_activity=activity.get(audit.id))
               for audit in reversed(selected)]
    by_warehouse = defaultdict(list)
    for audit in current_audits:
        by_warehouse[audit.warehouse_id].extend(location_rows[audit.id])
    catalog_count = None
    if warehouse_id is None and subwarehouse_id is None and not any((audit_id, period, period_from, period_to, start, end, responsible, status, outcome)):
        catalog = select(func.count(Product.id)).where(
            ~func.upper(func.trim(func.coalesce(Product.category, ""))).in_(NON_INVENTORY),
            ~func.upper(func.trim(func.coalesce(Product.unit, ""))).in_(NON_INVENTORY))
        if family:
            catalog = catalog.where(func.coalesce(func.nullif(Product.family, ""), "Sin familia") == family)
        if category:
            catalog = catalog.where(func.coalesce(func.nullif(Product.category, ""), "Sin categoría") == category)
        if sku:
            catalog = catalog.where(func.lower(Product.code) == sku)
        catalog_count = db.scalar(catalog)
    stock, stock_families, stock_categories, stock_skus = current_stock(db, warehouse_id, subwarehouse_id, family, sku, category)
    if not any((audit_id, period, period_from, period_to, start, end, responsible, status, outcome)):
        families.update(stock_families)
        categories.update(stock_categories)
        skus.update(stock_skus)
    return dict(
        options=dict(warehouses=warehouses, subwarehouses=subs, periods=sorted({a.period for a in audits}, reverse=True),
                     audits=[info(audit) for audit in history_audits], families=sorted(families), categories=sorted(categories),
                     skus=sorted(skus), responsible=sorted({a.responsible for a in audits if a.responsible}),
                     statuses=sorted({a.status for a in audits})),
        current=audit_metrics(current_rows, initial), previous=audit_metrics(previous_rows, initial),
        comparable=audit_metrics(paired_current, initial), reconciled_eri=audit_metrics(reconciled_rows, initial)["eri"],
        stock=stock, catalog_count=catalog_count,
        locations=locations, history=history,
        warehouse_metrics=[dict(warehouse_id=key, metrics=audit_metrics(rows, initial)) for key, rows in by_warehouse.items()],
        audit_statuses=dict(Counter(a.status for a in selected)),
        products=product_metrics([a for a in selected if a.status in CLOSED], lines),
        # value stays the absolute deviation (shortage + surplus) for existing consumers.
        concentration=[dict(warehouse_id=w, subwarehouse_id=s, family=f, code=code, description=descriptions[code],
                            currency=c, shortage=round(v["shortage"], 2), surplus=round(v["surplus"], 2),
                            value=round(v["shortage"] + v["surplus"], 2))
                       for (w, s, f, code, c), v in concentration.items() if v["shortage"] + v["surplus"] > 0],
        no_audits=[w["id"] for w in warehouses if w["active"] and (warehouse_id is None or w["id"] == warehouse_id)
                   and subwarehouse_id is None
                   and w["id"] not in {a.warehouse_id for a in audits}],
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
