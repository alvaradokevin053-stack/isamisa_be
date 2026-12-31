"""Dashboard 360 y alertas del módulo RQ. Todo se calcula con registros reales; sin denominador se informa N/D (None).

Cohorte: RQ registrados en el rango de fechas (zona America/Lima). Estados actuales: a la fecha de corte (ahora).
Flujos (tiempos, productividad): con las fechas reales de cada evento de las operaciones de esa cohorte.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models
from . import rq_models as m
from .database import get_db
from .mrp_core import key as sku_key
from .mrp_rq_link import holds
from .rq import ReasonIn, stock_snapshot, summarize
from .rq_common import (
    EPS, INCIDENT_CODES, STATUS_LABELS, actor, as_utc, current_user, get_settings, iso, loads, now,
    pause_seconds, seconds_between,
)

router = APIRouter(prefix="/api/rq")
LIMA = timezone(timedelta(hours=-5))
OPEN = ("EMITIDO", "EN_PICKING", "PICKING_PAUSADO", "PICKING_FINALIZADO", "EN_PACKING", "PACKING_PAUSADO", "EMBALADO",
        "DESPACHO_PROGRAMADO", "EN_RUTA", "ENTREGADO", "OBSERVADO")
STAGE_GROUPS = {
    "En cola": ("EMITIDO",), "Picking": ("EN_PICKING", "PICKING_PAUSADO"),
    "Por embalar": ("PICKING_FINALIZADO",), "Packing": ("EN_PACKING", "PACKING_PAUSADO"), "Embalado": ("EMBALADO",),
    "Programado": ("DESPACHO_PROGRAMADO",), "En ruta": ("EN_RUTA",), "Observado": ("OBSERVADO",),
}


def ratio(numerator, denominator, scale=1.0):
    return None if not denominator else numerator / denominator * scale


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def lima(value: datetime | None) -> datetime | None:
    value = as_utc(value)
    return value.astimezone(LIMA) if value else None


def day_start(text: str) -> datetime:
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").replace(tzinfo=LIMA).astimezone(timezone.utc)
    except ValueError:
        raise HTTPException(422, "Fecha no válida; usa AAAA-MM-DD.")


def operating_days(start: datetime, end: datetime, weekdays) -> int:
    start_day, end_day = lima(start).date(), lima(end).date()
    days, current = 0, start_day
    while current <= end_day:
        if current.weekday() in weekdays:
            days += 1
        current += timedelta(days=1)
    return days


@router.get("/dashboard")
def dashboard(date_from: str = "", date_to: str = "", origin_id: int | None = None, dest_id: int | None = None,
              subwarehouse_id: int | None = None, priority: str = "", status: str = "", user_name: str = "",
              family: str = "", product: str = "", incident: str = "", db: Session = Depends(get_db)):
    settings = get_settings(db)
    cut = now()
    start = day_start(date_from) if date_from else None
    end = day_start(date_to) + timedelta(days=1) if date_to else None
    statement = select(m.Rq).where(m.Rq.status != "ANULADO" if status != "ANULADO" else m.Rq.status == "ANULADO")
    if start:
        statement = statement.where(m.Rq.created_at >= start)
    if end:
        statement = statement.where(m.Rq.created_at < end)
    if origin_id:
        statement = statement.where(m.Rq.origin_warehouse_id == origin_id)
    if dest_id:
        statement = statement.where(m.Rq.dest_warehouse_id == dest_id)
    if subwarehouse_id:
        statement = statement.where((m.Rq.origin_subwarehouse_id == subwarehouse_id) | (m.Rq.dest_subwarehouse_id == subwarehouse_id))
    if priority:
        statement = statement.where(m.Rq.priority.in_(priority.split(",")))
    if status and status != "ANULADO":
        statement = statement.where(m.Rq.status.in_(status.split(",")))
    if family or product:
        lines = select(m.RqLine.rq_id)
        if family:
            lines = lines.where(m.RqLine.family == family)
        if product:
            lines = lines.where(m.RqLine.code == product)
        statement = statement.where(m.Rq.id.in_(lines))
    if incident:
        statement = statement.where(m.Rq.id.in_(select(m.RqIncident.rq_id).where(m.RqIncident.code == incident)))
    if user_name:
        statement = statement.where(m.Rq.id.in_(
            select(m.RqPicking.rq_id).where(m.RqPicking.user_name == user_name).union(
                select(m.RqPacking.rq_id).where(m.RqPacking.user_name == user_name))))
    rqs = db.scalars(statement).all()
    ids = [rq.id for rq in rqs] or [0]
    by_id = {rq.id: rq for rq in rqs}
    lines = db.scalars(select(m.RqLine).where(m.RqLine.rq_id.in_(ids))).all()
    pickings = db.scalars(select(m.RqPicking).where(m.RqPicking.rq_id.in_(ids))).all()
    packings = db.scalars(select(m.RqPacking).where(m.RqPacking.rq_id.in_(ids))).all()
    packages = db.scalars(select(m.RqPackage).where(m.RqPackage.rq_id.in_(ids), m.RqPackage.status != "INVALIDADO")).all()
    pendings = db.scalars(select(m.RqPending).where(m.RqPending.rq_id.in_(ids))).all()
    incidents = db.scalars(select(m.RqIncident).where(m.RqIncident.rq_id.in_(ids))).all()
    deliveries = db.scalars(select(m.RqDelivery).where(m.RqDelivery.rq_id.in_(ids))).all()
    items = db.scalars(select(m.RqScheduleItem).where(m.RqScheduleItem.rq_id.in_(ids))).all()
    schedules = {s.id: s for s in db.scalars(select(m.RqSchedule).where(m.RqSchedule.id.in_({i.schedule_id for i in items} or {0})))}
    picking_rows = db.scalars(select(m.RqPickingLine).where(m.RqPickingLine.picking_id.in_([p.id for p in pickings] or [0]))).all()
    warehouses = {w.id: w for w in db.scalars(select(models.Warehouse))}
    period_start = start or min((as_utc(rq.created_at) for rq in rqs), default=cut)
    period_end = min(end, cut) if end else cut

    # ---------------- volumen
    status_counts = Counter(rq.status for rq in rqs)
    today = lima(cut).date()
    emitted_today = sum(1 for rq in rqs if lima(rq.created_at).date() == today)
    emitted_month = sum(1 for rq in rqs if lima(rq.created_at).strftime("%Y-%m") == today.strftime("%Y-%m"))
    open_pending_rq = {p.rq_id for p in pendings if p.status in ("ABIERTO", "EN_PREPARACION")}
    sla_hours = settings["sla_hours"]

    lines_by_rq = defaultdict(list)
    for line in lines:
        lines_by_rq[line.rq_id].append(line)
    deliveries_by_rq = defaultdict(list)
    for delivery in deliveries:
        deliveries_by_rq[delivery.rq_id].append(delivery)

    def completion(rq):
        """Fecha-hora de entrega completa (todas las líneas entregadas o anuladas), o None."""
        rq_lines = lines_by_rq[rq.id]
        if not rq_lines or any(l.delivered_qty + l.annulled_qty < l.requested_qty - EPS for l in rq_lines):
            return None
        stamps = [as_utc(d.received_at) for d in deliveries_by_rq[rq.id]]
        return max(stamps) if stamps else (as_utc(rq.closed_at) if rq.closed_at else None)

    completed = {rq.id: completion(rq) for rq in rqs}
    attended = [rq for rq in rqs if completed[rq.id]]
    lead_times = {rq.id: seconds_between(rq.created_at, completed[rq.id]) for rq in attended}

    def over_sla(rq):
        limit = sla_hours.get(rq.priority, 48) * 3600
        if completed[rq.id]:
            return lead_times[rq.id] > limit
        if rq.status in ("CERRADO", "ANULADO"):
            return False
        return (seconds_between(rq.created_at, cut) or 0) > limit

    out_of_sla = [rq for rq in rqs if over_sla(rq)]
    sla_evaluated = attended
    sla_ok = [rq for rq in attended if not over_sla(rq)]

    # Backlog por almacén de origen y etapa
    backlog = defaultdict(lambda: Counter())
    for rq in rqs:
        for group, statuses in STAGE_GROUPS.items():
            if rq.status in statuses:
                backlog[rq.origin_warehouse_id][group] += 1
    backlog_rows = [{"warehouse": warehouses[wid].name if wid in warehouses else "N/D", "warehouse_id": wid,
                     "stages": dict(counter), "total": sum(counter.values())}
                    for wid, counter in backlog.items()]
    backlog_rows.sort(key=lambda row: -row["total"])

    # ---------------- tiempos por operación
    def op_effective(stage, op):
        if not op.finished_at:
            return None
        elapsed = seconds_between(op.started_at, op.finished_at) or 0
        return max(0.0, elapsed - (op.paused_seconds or 0))

    finished_pickings = [p for p in pickings if p.status in ("FINALIZADO", "OBSERVADO") and p.finished_at]
    finished_packings = [p for p in packings if p.status == "FINALIZADO" and p.finished_at]
    pick_minutes = [op_effective("PICKING", p) / 60 for p in finished_pickings]
    pack_minutes = [op_effective("PACKING", p) / 60 for p in finished_packings]
    base_pickings = [p for p in pickings if p.sequence == 1]
    queue_minutes = [(p.queue_seconds or 0) / 60 for p in base_pickings if p.queue_seconds is not None]
    packing_by_picking = {p.picking_id: p for p in packings}
    between_pick_pack = [seconds_between(p.finished_at, packing_by_picking[p.id].started_at) / 60
                         for p in finished_pickings if p.id in packing_by_picking]
    prep_lead = []
    for rq in rqs:
        first_pack = min((p.finished_at for p in finished_packings if p.rq_id == rq.id), default=None)
        if first_pack:
            prep_lead.append(seconds_between(rq.created_at, first_pack) / 3600)
    departures, distribution = [], []
    for item in items:
        schedule = schedules[item.schedule_id]
        packing = next((p for p in packings if p.id == item.packing_id), None)
        if schedule.departed_at and packing and packing.finished_at:
            departures.append(seconds_between(packing.finished_at, schedule.departed_at) / 60)
        delivery = next((d for d in deliveries if d.schedule_item_id == item.id), None)
        if delivery and schedule.departed_at:
            distribution.append(seconds_between(schedule.departed_at, delivery.received_at) / 60)
    total_paused = sum(p.paused_seconds or 0 for p in finished_pickings + finished_packings)
    total_elapsed = sum(seconds_between(p.started_at, p.finished_at) or 0 for p in finished_pickings + finished_packings)

    # ---------------- productividad por gestor
    prepared_lines = Counter()
    for row in picking_rows:
        if (row.prepared_qty or 0) > EPS:
            prepared_lines[row.picking_id] += 1
    package_count = Counter(p.packing_id for p in packages)
    gestores = defaultdict(lambda: {"operations": 0, "seconds": 0.0, "picking_ops": 0, "packing_ops": 0,
                                    "lines": 0, "packages": 0, "picking_seconds": 0.0, "packing_seconds": 0.0})
    for p in finished_pickings:
        g = gestores[p.user_name]
        effective = op_effective("PICKING", p)
        g["operations"] += 1; g["picking_ops"] += 1; g["seconds"] += effective; g["picking_seconds"] += effective
        g["lines"] += prepared_lines[p.id]
    for p in finished_packings:
        g = gestores[p.user_name]
        effective = op_effective("PACKING", p)
        g["operations"] += 1; g["packing_ops"] += 1; g["seconds"] += effective; g["packing_seconds"] += effective
        g["packages"] += package_count[p.id]
    gestor_rows = [{
        "user": name, **data, "hours": data["seconds"] / 3600,
        "ops_per_hour": ratio(data["operations"], data["seconds"] / 3600),
        "lines_per_hour": ratio(data["lines"], data["picking_seconds"] / 3600),
        "packages_per_hour": ratio(data["packages"], data["packing_seconds"] / 3600),
        "avg_picking_min": ratio(data["picking_seconds"] / 60, data["picking_ops"]),
        "avg_packing_min": ratio(data["packing_seconds"] / 60, data["packing_ops"]),
    } for name, data in gestores.items()]
    gestor_rows.sort(key=lambda row: -row["operations"])
    pick_hours = sum(op_effective("PICKING", p) for p in finished_pickings) / 3600
    pack_hours = sum(op_effective("PACKING", p) for p in finished_packings) / 3600

    # ---------------- calidad
    managed = {p.rq_id for p in pickings}
    rq_with_incidents = {i.rq_id for i in incidents}
    evaluated_lines = [l for l in lines if l.rq_id in {p.rq_id for p in finished_pickings}]
    full_lines = [l for l in evaluated_lines if l.prepared_qty >= l.requested_qty - EPS]
    rq_finished = {p.rq_id for p in finished_pickings if p.status == "FINALIZADO"}
    rq_partial = {p.rq_id for p in finished_pickings if p.partial or (p.status == "OBSERVADO")}
    departed = [s for s in schedules.values() if s.departed_at]
    on_time_departures = [s for s in departed if as_utc(s.departed_at) <= as_utc(s.scheduled_departure) + timedelta(minutes=15)]
    days = operating_days(period_start, period_end, settings["operating_days"])
    months = max(1, (lima(period_end).year - lima(period_start).year) * 12 + lima(period_end).month - lima(period_start).month + 1)

    # ---------------- tendencias
    daily = defaultdict(lambda: {"registered": 0, "attended": 0, "incidents": 0, "picking_min": [], "packing_min": []})
    for rq in rqs:
        daily[lima(rq.created_at).strftime("%Y-%m-%d")]["registered"] += 1
    for rq in attended:
        daily[lima(completed[rq.id]).strftime("%Y-%m-%d")]["attended"] += 1
    for inc in incidents:
        daily[lima(inc.created_at).strftime("%Y-%m-%d")]["incidents"] += 1
    for p in finished_pickings:
        daily[lima(p.finished_at).strftime("%Y-%m-%d")]["picking_min"].append(op_effective("PICKING", p) / 60)
    for p in finished_packings:
        daily[lima(p.finished_at).strftime("%Y-%m-%d")]["packing_min"].append(op_effective("PACKING", p) / 60)
    trend = [{"date": key, "registered": value["registered"], "attended": value["attended"], "incidents": value["incidents"],
              "picking_min": mean(value["picking_min"]), "packing_min": mean(value["packing_min"])}
             for key, value in sorted(daily.items())]
    monthly = defaultdict(lambda: {"registered": 0, "attended": 0, "packing_min": []})
    for rq in rqs:
        monthly[lima(rq.created_at).strftime("%Y-%m")]["registered"] += 1
    for rq in attended:
        monthly[lima(completed[rq.id]).strftime("%Y-%m")]["attended"] += 1
    for p in finished_packings:
        monthly[lima(p.finished_at).strftime("%Y-%m")]["packing_min"].append(op_effective("PACKING", p) / 60)
    monthly_rows = [{"month": key, "registered": v["registered"], "attended": v["attended"], "packing_min": mean(v["packing_min"])}
                    for key, v in sorted(monthly.items())]

    heat = Counter()
    for rq in rqs:
        local = lima(rq.created_at)
        heat[(local.weekday(), local.hour)] += 1

    warehouse_rank = defaultdict(lambda: {"rq": 0, "attended": 0, "lead": [], "lines": 0, "incidents": 0, "sla_ok": 0})
    for rq in rqs:
        row = warehouse_rank[rq.origin_warehouse_id]
        row["rq"] += 1
        row["lines"] += len(lines_by_rq[rq.id])
        if completed[rq.id]:
            row["attended"] += 1
            row["lead"].append(lead_times[rq.id] / 3600)
            row["sla_ok"] += 0 if over_sla(rq) else 1
    for inc in incidents:
        warehouse_rank[by_id[inc.rq_id].origin_warehouse_id]["incidents"] += 1
    warehouse_rows = [{"warehouse_id": wid, "warehouse": warehouses[wid].name if wid in warehouses else "N/D",
                       "rq": v["rq"], "attended": v["attended"], "lines": v["lines"], "incidents": v["incidents"],
                       "avg_lead_hours": mean(v["lead"]), "sla_pct": ratio(v["sla_ok"], v["attended"], 100),
                       # Complejidad: líneas por RQ; permite comparar almacenes con cargas distintas.
                       "lines_per_rq": ratio(v["lines"], v["rq"])}
                      for wid, v in warehouse_rank.items()]
    warehouse_rows.sort(key=lambda row: -row["rq"])

    incident_pareto = Counter(i.code for i in incidents)
    pending_products = Counter()
    line_by_id = {line.id: line for line in lines}
    for p in pendings:
        if p.status in ("ABIERTO", "EN_PREPARACION") and p.rq_line_id in line_by_id:
            line = line_by_id[p.rq_line_id]
            pending_products[f"{line.code} · {line.description[:40]}"] += 1

    # ---------------- excepciones
    exceptions = []
    for rq in out_of_sla:
        if rq.status not in ("CERRADO", "ANULADO") and not completed[rq.id]:
            exceptions.append({"type": "RQ vencido", "rq_id": rq.id, "number": rq.number, "priority": rq.priority,
                               "status": rq.status, "since": iso(rq.created_at),
                               "detail": f"Supera el SLA de {sla_hours.get(rq.priority, 48)} h ({STATUS_LABELS.get(rq.status)})."})
    for p in pendings:
        if p.status in ("ABIERTO", "EN_PREPARACION"):
            rq = by_id[p.rq_id]
            exceptions.append({"type": "Pendiente", "rq_id": rq.id, "number": p.code, "priority": rq.priority,
                               "status": p.status, "since": iso(p.created_at),
                               "detail": f"{line_by_id[p.rq_line_id].code}: saldo {round(p.qty - p.attended_qty - p.annulled_qty, 3)} {line_by_id[p.rq_line_id].unit}."})
    for schedule in schedules.values():
        if schedule.status == "PROGRAMADO" and as_utc(schedule.scheduled_departure) < cut:
            exceptions.append({"type": "Despacho no ejecutado", "rq_id": None, "number": schedule.number, "priority": "",
                               "status": schedule.status, "since": iso(schedule.scheduled_departure),
                               "detail": f"Salida programada vencida ({schedule.vehicle or 'sin unidad'})."})
    exceptions.sort(key=lambda row: row["since"] or "")

    gestor_names = sorted({p.user_name for p in pickings} | {p.user_name for p in packings})
    families = sorted({line.family for line in lines if line.family})
    return {
        "cut_at": iso(cut), "period": {"from": iso(period_start), "to": iso(period_end), "operating_days": days, "months": months},
        "denominators": {
            "rq": len(rqs), "attended": len(attended), "managed": len(managed), "lines_evaluated": len(evaluated_lines),
            "pickings_finished": len(finished_pickings), "packings_finished": len(finished_packings),
            "departures": len(departed), "sla_evaluated": len(sla_evaluated),
        },
        "volume": {
            "registered": len(rqs), "today": emitted_today, "month": emitted_month,
            "queue": status_counts["EMITIDO"], "picking": status_counts["EN_PICKING"] + status_counts["PICKING_PAUSADO"],
            "to_pack": status_counts["PICKING_FINALIZADO"],
            "packing": status_counts["EN_PACKING"] + status_counts["PACKING_PAUSADO"],
            "packed": status_counts["EMBALADO"], "scheduled": status_counts["DESPACHO_PROGRAMADO"],
            "in_route": status_counts["EN_RUTA"], "delivered": status_counts["ENTREGADO"], "closed": status_counts["CERRADO"],
            "observed": status_counts["OBSERVADO"], "with_pendings": len(open_pending_rq),
            "out_of_sla": len([rq for rq in out_of_sla if not completed[rq.id] and rq.status not in ("CERRADO",)]),
            "packages": len(packages),
            "weight_dispatched": round(sum((p.gross_weight or 0) for p in packings if any(
                pk.packing_id == p.id and pk.status in ("DESPACHADO", "ENTREGADO") for pk in packages)), 2),
            "open_backlog": sum(status_counts[s] for s in OPEN if s not in ("ENTREGADO",)),
        },
        "productivity": {
            "avg_picking_min": mean(pick_minutes), "avg_packing_min": mean(pack_minutes),
            "avg_attention_hours": mean([lead_times[rq.id] / 3600 for rq in attended]),
            "daily_attention": ratio(len(attended), days), "monthly_attention": ratio(len(attended), months),
            "ops_per_hour": ratio(len(finished_pickings) + len(finished_packings), pick_hours + pack_hours),
            "picking_lines_per_hour": ratio(sum(prepared_lines[p.id] for p in finished_pickings), pick_hours),
            "packing_packages_per_hour": ratio(sum(package_count[p.id] for p in finished_packings), pack_hours),
            "avg_queue_min": mean(queue_minutes), "prep_lead_hours": mean(prep_lead),
            "lead_time_hours": mean([lead_times[rq.id] / 3600 for rq in attended]),
            "sla_pct": ratio(len(sla_ok), len(sla_evaluated), 100),
            "incident_pct": ratio(len(rq_with_incidents & managed), len(managed), 100),
            "fill_rate_pct": ratio(len(full_lines), len(evaluated_lines), 100),
            "dispatch_pct": ratio(len(on_time_departures), len(departed), 100),
            "partial_pct": ratio(len(rq_partial), len(rq_finished | rq_partial), 100),
            "pause_pct": ratio(total_paused, total_elapsed, 100),
            "effective_pct": ratio(total_elapsed - total_paused, total_elapsed, 100),
        },
        "stage_times": [
            {"stage": "Cola", "minutes": mean(queue_minutes)},
            {"stage": "Picking", "minutes": mean(pick_minutes)},
            {"stage": "Espera a packing", "minutes": mean(between_pick_pack)},
            {"stage": "Packing", "minutes": mean(pack_minutes)},
            {"stage": "Espera de salida", "minutes": mean(departures)},
            {"stage": "Distribución", "minutes": mean(distribution)},
        ],
        "status": [{"status": key, "label": STATUS_LABELS.get(key, key), "count": value} for key, value in status_counts.most_common()],
        "backlog": backlog_rows, "trend": trend, "monthly": monthly_rows,
        "heatmap": [{"weekday": d, "hour": h, "count": c} for (d, h), c in heat.items()],
        "warehouses": warehouse_rows, "gestores": gestor_rows,
        "incidents": [{"code": code, "label": INCIDENT_CODES.get(code, code), "count": count} for code, count in incident_pareto.most_common()],
        "pending_products": [{"product": name, "count": count} for name, count in pending_products.most_common(12)],
        "exceptions": exceptions[:200],
        "options": {"gestores": gestor_names, "families": families},
        "sla_hours": sla_hours,
    }


# ================================================================ alertas

def _compute_alerts(db: Session) -> list[dict]:
    settings = get_settings(db)
    cut = now()
    alerts = []
    open_rqs = db.scalars(select(m.Rq).where(m.Rq.status.in_(OPEN))).all()
    warehouses = {w.id: w for w in db.scalars(select(models.Warehouse))}
    for rq in open_rqs:
        age_h = (seconds_between(rq.created_at, cut) or 0) / 3600
        if rq.status == "EMITIDO" and rq.priority == "CRITICA" and age_h > settings["queue_alert_hours"].get("CRITICA", 0.5):
            alerts.append(("CRITICO_SIN_ATENDER:%d" % rq.id, "RQ_CRITICO", "ALTA", rq.id, rq.number,
                           f"{rq.number} es crítico y lleva {age_h:.1f} h en cola.", rq.created_by))
        elif rq.status == "EMITIDO" and age_h > settings["queue_alert_hours"].get(rq.priority, 8):
            alerts.append(("COLA:%d" % rq.id, "RQ_EN_COLA", "MEDIA", rq.id, rq.number,
                           f"{rq.number} ({rq.priority}) lleva {age_h:.1f} h en cola.", rq.created_by))
        if rq.status != "ENTREGADO" and age_h > settings["sla_hours"].get(rq.priority, 48):
            alerts.append(("SLA:%d" % rq.id, "FUERA_SLA", "ALTA", rq.id, rq.number,
                           f"{rq.number} supera el SLA de {settings['sla_hours'].get(rq.priority)} h.", rq.created_by))
    for picking in db.scalars(select(m.RqPicking).where(m.RqPicking.status.in_(("EN_PICKING", "PICKING_PAUSADO")))):
        minutes = ((seconds_between(picking.started_at, cut) or 0) - pause_seconds(db, "PICKING", picking.id)) / 60
        rq = db.get(m.Rq, picking.rq_id)
        if minutes > settings["picking_max_minutes"]:
            alerts.append(("PICKING_LARGO:%d" % picking.id, "PICKING_PROLONGADO", "MEDIA", rq.id, rq.number,
                           f"Picking de {rq.number} lleva {minutes:.0f} min efectivos.", picking.user_name))
        codes = {db.get(m.RqLine, row.rq_line_id).code for row in db.scalars(
            select(m.RqPickingLine).where(m.RqPickingLine.picking_id == picking.id))}
        stock = stock_snapshot(db, rq.origin_warehouse_id, rq.origin_subwarehouse_id, codes)
        for code, info in stock["items"].items():
            if info["system"] is not None and not any(loc["location_code"] for loc in info["locations"]):
                alerts.append((f"SIN_UBICACION:{picking.id}:{code}", "SIN_UBICACION", "MEDIA", rq.id, f"{rq.number} · {code}",
                               f"{code} no tiene ubicación registrada en {warehouses.get(rq.origin_warehouse_id).name if rq.origin_warehouse_id in warehouses else 'el origen'}.",
                               picking.user_name))
    for packing in db.scalars(select(m.RqPacking).where(m.RqPacking.status.in_(("EN_PACKING", "PACKING_PAUSADO")))):
        minutes = ((seconds_between(packing.started_at, cut) or 0) - pause_seconds(db, "PACKING", packing.id)) / 60
        rq = db.get(m.Rq, packing.rq_id)
        if minutes > settings["packing_max_minutes"]:
            alerts.append(("PACKING_LARGO:%d" % packing.id, "PACKING_PROLONGADO", "MEDIA", rq.id, rq.number,
                           f"Packing de {rq.number} lleva {minutes:.0f} min efectivos.", packing.user_name))
        if settings["packing_evidence_required"] and not db.scalar(select(m.RqEvidence.id).where(
                m.RqEvidence.stage == "PACKING", m.RqEvidence.operation_id == packing.id).limit(1)):
            alerts.append(("EVIDENCIA:%d" % packing.id, "EVIDENCIA_PENDIENTE", "BAJA", rq.id, rq.number,
                           f"Packing de {rq.number} sin evidencia fotográfica.", packing.user_name))
    unlabeled = db.execute(select(m.RqPackage, m.RqLabel).join(m.RqLabel, m.RqLabel.package_id == m.RqPackage.id).join(
        m.RqPacking, m.RqPacking.id == m.RqPackage.packing_id).where(
        m.RqPackage.status == "VIGENTE", m.RqLabel.status == "VIGENTE", m.RqLabel.print_count == 0,
        m.RqPacking.status == "FINALIZADO")).all()
    by_rq = defaultdict(list)
    for package, _ in unlabeled:
        by_rq[package.rq_id].append(package.code)
    for rq_id, codes in by_rq.items():
        rq = db.get(m.Rq, rq_id)
        alerts.append((f"ETIQUETAS:{rq_id}:{len(codes)}", "ETIQUETAS_PENDIENTES", "MEDIA", rq_id, rq.number,
                       f"{len(codes)} bulto(s) de {rq.number} sin etiqueta impresa.", ""))
    for schedule in db.scalars(select(m.RqSchedule).where(m.RqSchedule.status == "PROGRAMADO")):
        if as_utc(schedule.scheduled_departure) < cut:
            alerts.append(("DESPACHO_VENCIDO:%d" % schedule.id, "DESPACHO_VENCIDO", "ALTA", None, schedule.number,
                           f"{schedule.number} no salió en la fecha programada.", schedule.created_by))
    pendings = db.scalars(select(m.RqPending).where(m.RqPending.status == "ABIERTO")).all()
    by_origin = defaultdict(list)
    for pending in pendings:
        rq = db.get(m.Rq, pending.rq_id)
        by_origin[(rq.origin_warehouse_id, rq.origin_subwarehouse_id)].append((pending, rq))
        if pending.reason_code in ("INC-001", "INC-002"):
            alerts.append(("DIFERENCIA:%d" % pending.id, "DIFERENCIA_INVENTARIO", "MEDIA", rq.id, pending.code,
                           f"{pending.code}: {INCIDENT_CODES[pending.reason_code]} Saldo {pending.qty - pending.attended_qty:g}.",
                           pending.responsible))
    for (wid, sid), group in by_origin.items():
        codes = {db.get(m.RqLine, p.rq_line_id).code for p, _ in group}
        stock, own = stock_snapshot(db, wid, sid, codes), holds(db, {rq.id for _, rq in group})
        for pending, rq in group:
            code = db.get(m.RqLine, pending.rq_line_id).code
            free = stock["items"].get(code, {}).get("free")
            available = None if free is None else max(0.0, free + own.get((rq.id, sku_key(code)), (0, 0))[0])
            balance = pending.qty - pending.attended_qty - pending.annulled_qty
            if available is not None and balance > EPS and available >= balance:
                alerts.append(("STOCK:%d" % pending.id, "STOCK_DISPONIBLE", "BAJA", rq.id, pending.code,
                               f"Hay stock ({available:g}) para regularizar {pending.code} ({balance:g}).", pending.responsible))
    backlog = Counter(rq.origin_warehouse_id for rq in open_rqs if rq.status not in ("ENTREGADO", "EN_RUTA"))
    for wid, count in backlog.items():
        if count > settings["backlog_capacity"]:
            name = warehouses[wid].name if wid in warehouses else "N/D"
            alerts.append(("SOBRECARGA:%s" % wid, "SOBRECARGA", "ALTA", None, name,
                           f"{name}: {count} RQ abiertos superan la capacidad de {settings['backlog_capacity']}.", ""))
    return alerts


@router.get("/alerts")
def list_alerts(status: str = "ABIERTA", db: Session = Depends(get_db)):
    """Sincroniza las alertas calculadas con la tabla (sin repetir la misma alerta) y resuelve las que ya no aplican."""
    computed = _compute_alerts(db)
    keys = set()
    for key, kind, severity, rq_id, entity, message, responsible in computed:
        keys.add(key)
        alert = db.scalar(select(m.RqAlert).where(m.RqAlert.alert_key == key))
        if alert is None:
            db.add(m.RqAlert(alert_key=key, kind=kind, severity=severity, rq_id=rq_id, entity=entity,
                             message=message, responsible=responsible))
        else:
            alert.message = message
    for alert in db.scalars(select(m.RqAlert).where(m.RqAlert.status != "RESUELTA", m.RqAlert.kind != "BULTO_INCORRECTO")):
        if alert.alert_key not in keys:
            alert.status, alert.resolved_at, alert.resolved_by = "RESUELTA", now(), "SISTEMA"
    db.commit()
    statement = select(m.RqAlert).order_by(m.RqAlert.created_at.desc()).limit(500)
    if status:
        statement = statement.where(m.RqAlert.status.in_(status.split(",")))
    rows = db.scalars(statement).all()
    severity_rank = {"ALTA": 0, "MEDIA": 1, "BAJA": 2}
    rows = sorted(rows, key=lambda a: (severity_rank.get(a.severity, 3), -(as_utc(a.created_at).timestamp())))
    return [{"id": a.id, "kind": a.kind, "severity": a.severity, "rq_id": a.rq_id, "entity": a.entity, "message": a.message,
             "responsible": a.responsible, "status": a.status, "created_at": iso(a.created_at),
             "resolved_at": iso(a.resolved_at), "resolved_by": a.resolved_by} for a in rows]


@router.post("/alerts/{alert_id}/resolve")
def resolve_alert(alert_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    alert = db.get(m.RqAlert, alert_id)
    if alert is None:
        raise HTTPException(404, "La alerta no existe.")
    alert.status, alert.resolved_at, alert.resolved_by = "ATENDIDA", now(), f"{actor(user)}: {payload.reason}"
    db.commit()
    return {"ok": True}
