"""Panel inteligente del Dashboard 360 (módulo Recepciones / RQ).

- GET /dashboard/live: estado operativo en este momento. No depende del período: un RQ abierto se ve hasta que se atiende.
- GET /dashboard/panel: indicadores estables (ventana móvil de 7 días), comparación contra el período anterior de igual
  duración, progresión diaria del flujo (ingresos, atenciones y backlog), tiempo por etapa y lectura automática.

Convenciones: "atendido" = todas las líneas entregadas o con saldo anulado formalmente (fecha = última recepción o cierre).
Sin denominador el indicador es None (N/D). Días y fechas en America/Lima.
"""
from collections import Counter, defaultdict
from datetime import timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import rq_models as m
from .database import get_db
from .rq_common import EPS, INCIDENT_CODES, STATUS_LABELS, as_utc, get_settings, iso, now, open_pause, seconds_between
from .rq_dashboard import day_start, lima, mean, operating_days, ratio

router = APIRouter(prefix="/api/rq")

LIVE_STAGES = (
    ("cola", "En cola", ("EMITIDO",), "cola"),
    ("picking", "Picking", ("EN_PICKING", "PICKING_PAUSADO"), "picking"),
    ("packing", "Packing", ("PICKING_FINALIZADO", "EN_PACKING", "PACKING_PAUSADO"), "packing"),
    ("embalado", "Embalado", ("EMBALADO",), "programacion"),
    ("programado", "Programado", ("DESPACHO_PROGRAMADO",), "distribucion"),
    ("ruta", "En ruta", ("EN_RUTA",), "distribucion"),
)
ACTIVE = tuple(status for _, _, statuses, _ in LIVE_STAGES for status in statuses) + ("OBSERVADO",)
SEVERITY = {"danger": 0, "warning": 1, "info": 2, "success": 3}
KPI_DEFS = (
    # clave, nombre, unidad, sentido favorable, umbral de cambio relevante (pp o % relativo)
    ("sla_pct", "Cumplimiento SLA", "%", "up", 5),
    ("fill_rate_pct", "Fill rate (1.ª atención)", "%", "up", 5),
    ("lead_time_hours", "Lead time", "h", "down", 15),
    ("daily_attention", "RQ atendidos por día", "rq/día", "up", 15),
    ("dispatch_pct", "Despachos a tiempo", "%", "up", 10),
)
STAGE_TABS = {"queue": "cola", "picking": "picking", "wait_pack": "packing", "packing": "packing",
              "wait_departure": "programacion", "distribution": "distribucion"}
MIN_BASE = 5  # mínimo de casos para comparar o sacar conclusiones


def _scope(statement, origin_id, priority):
    if origin_id:
        statement = statement.where(m.Rq.origin_warehouse_id == origin_id)
    if priority:
        statement = statement.where(m.Rq.priority.in_(priority.split(",")))
    return statement


def _today_start(cut):
    return lima(cut).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def human(seconds) -> str:
    seconds = int(seconds or 0)
    if seconds < 3600:
        return f"{max(1, seconds // 60)} min"
    if seconds < 86400:
        return f"{seconds // 3600} h {seconds % 3600 // 60:02d} min"
    return f"{seconds // 86400} d {seconds % 86400 // 3600} h"


# ================================================================ en vivo

@router.get("/dashboard/live")
def dashboard_live(origin_id: int | None = None, priority: str = "", db: Session = Depends(get_db)):
    return live_state(db, origin_id, priority)


def live_state(db: Session, origin_id=None, priority="") -> dict:
    settings, cut = get_settings(db), now()
    sla = settings["sla_hours"]
    rqs = db.scalars(_scope(select(m.Rq).where(m.Rq.status.in_(ACTIVE + ("ENTREGADO",))), origin_id, priority)).all()
    ids = [rq.id for rq in rqs] or [0]
    by_id = {rq.id: rq for rq in rqs}
    # Ingreso a la etapa actual = último cambio de estado registrado (o el registro, si nunca cambió).
    entered = {rq_id: as_utc(at) for rq_id, at in db.execute(
        select(m.RqEvent.rq_id, func.max(m.RqEvent.created_at)).where(
            m.RqEvent.rq_id.in_(ids), m.RqEvent.event == "CAMBIO_ESTADO").group_by(m.RqEvent.rq_id))}

    def age(rq):
        return seconds_between(rq.created_at, cut) or 0

    def in_stage(rq):
        return seconds_between(entered.get(rq.id) or rq.created_at, cut) or 0

    def late(rq):
        return age(rq) > sla.get(rq.priority, 48) * 3600

    pipeline = []
    for key, label, statuses, tab in LIVE_STAGES:
        group = [rq for rq in rqs if rq.status in statuses]
        pipeline.append({"key": key, "label": label, "tab": tab, "count": len(group),
                         "over_sla": sum(1 for rq in group if late(rq)),
                         "critical": sum(1 for rq in group if rq.priority == "CRITICA"),
                         "oldest_seconds": max((in_stage(rq) for rq in group), default=None)})
    open_rqs = [rq for rq in rqs if rq.status != "ENTREGADO"]
    late_rqs = sorted((rq for rq in open_rqs if late(rq)), key=age, reverse=True)

    today = _today_start(cut)
    scoped_ids = _scope(select(m.Rq.id), origin_id, priority)
    registered_today = db.scalar(_scope(select(func.count()).select_from(m.Rq).where(
        m.Rq.created_at >= today, m.Rq.status != "ANULADO"), origin_id, priority)) or 0
    delivered_today = db.scalar(select(func.count(func.distinct(m.RqDelivery.rq_id))).where(
        m.RqDelivery.received_at >= today, m.RqDelivery.rq_id.in_(scoped_ids))) or 0
    dispatched_today = db.scalar(select(func.count()).select_from(m.RqPackage).where(
        m.RqPackage.dispatched_at >= today, m.RqPackage.rq_id.in_(scoped_ids))) or 0

    operations = []
    for stage, model, statuses in (("PICKING", m.RqPicking, ("EN_PICKING", "PICKING_PAUSADO")),
                                   ("PACKING", m.RqPacking, ("EN_PACKING", "PACKING_PAUSADO"))):
        for op in db.scalars(select(model).where(model.status.in_(statuses), model.rq_id.in_(ids))):
            pause = open_pause(db, stage, op.id) if op.status.endswith("PAUSADO") else None
            operations.append({
                "stage": stage, "id": op.id, "user": op.user_name, "rq_id": op.rq_id,
                "rq": by_id[op.rq_id].number if op.rq_id in by_id else "", "paused": pause is not None,
                "pause_reason": pause.reason if pause else "", "pause_seconds": seconds_between(pause.started_at, cut) if pause else None,
                "elapsed_seconds": seconds_between(op.started_at, cut),
            })
    operations.sort(key=lambda op: (op["paused"], -(op["elapsed_seconds"] or 0)))

    attention = []
    for rq in open_rqs:
        if rq.priority == "CRITICA" and rq.status == "EMITIDO":
            attention.append(("danger", in_stage(rq), {"kind": "CRITICO_EN_COLA", "rq_id": rq.id, "tab": "cola",
                                                       "title": f"{rq.number}: crítico sin atender",
                                                       "detail": f"En cola hace {human(in_stage(rq))}."}))
    for rq in late_rqs[:12]:
        limit = sla.get(rq.priority, 48)
        attention.append(("danger", age(rq), {"kind": "FUERA_SLA", "rq_id": rq.id, "title": f"{rq.number}: fuera de SLA",
                                              "detail": f"{STATUS_LABELS.get(rq.status, rq.status)} · {human(age(rq))} desde el registro "
                                                        f"(SLA {limit:g} h)."}))
    for op in operations:
        if op["paused"] and (op["pause_seconds"] or 0) > 30 * 60:
            attention.append(("warning", op["pause_seconds"], {
                "kind": "PAUSA", "rq_id": op["rq_id"], "tab": op["stage"].lower(),
                "title": f"{op['rq']}: {op['stage'].lower()} en pausa",
                "detail": f"{op['user']} · {op['pause_reason'] or 'sin motivo'} · {human(op['pause_seconds'])}."}))
    for rq in open_rqs:
        if rq.status == "EMBALADO" and in_stage(rq) > 24 * 3600:
            attention.append(("warning", in_stage(rq), {"kind": "SIN_PROGRAMAR", "rq_id": rq.id, "tab": "programacion",
                                                        "title": f"{rq.number}: embalado sin programar",
                                                        "detail": f"Espera despacho hace {human(in_stage(rq))}."}))
    overdue = db.scalars(select(m.RqSchedule).where(m.RqSchedule.status == "PROGRAMADO", m.RqSchedule.scheduled_departure < cut,
                                                    m.RqSchedule.id.in_(select(m.RqScheduleItem.schedule_id).where(
                                                        m.RqScheduleItem.rq_id.in_(scoped_ids))))).all()
    for schedule in overdue:
        attention.append(("danger", seconds_between(schedule.scheduled_departure, cut) or 0, {
            "kind": "DESPACHO_VENCIDO", "rq_id": None, "tab": "distribucion", "title": f"{schedule.number}: salida vencida",
            "detail": f"Programada {lima(schedule.scheduled_departure).strftime('%d/%m %H:%M')} · {schedule.vehicle or 'sin unidad'}."}))
    attention.sort(key=lambda row: (SEVERITY[row[0]], -row[1]))
    seen, items = set(), []
    for level, seconds, item in attention:
        if item["rq_id"] and item["rq_id"] in seen:
            continue
        seen.add(item["rq_id"])
        items.append({"level": level, "seconds": seconds, **item})

    capacity = settings["backlog_capacity"]
    production = _production(db, settings, cut, today, scoped_ids)
    return {
        **production,
        "cut_at": iso(cut), "pipeline": pipeline,
        "today": {"registered": registered_today, "delivered": delivered_today, "dispatched_packages": dispatched_today,
                  "to_close": sum(1 for rq in rqs if rq.status == "ENTREGADO"),
                  "observed": sum(1 for rq in rqs if rq.status == "OBSERVADO")},
        "backlog": {"open": len(open_rqs), "capacity": capacity, "pct": ratio(len(open_rqs), capacity, 100)},
        "late": {"count": len(late_rqs), "oldest_seconds": age(late_rqs[0]) if late_rqs else None,
                 "oldest_rq": late_rqs[0].number if late_rqs else None},
        "critical_open": sum(1 for rq in open_rqs if rq.priority == "CRITICA"),
        "operations": operations, "active_users": sorted({op["user"] for op in operations}),
        "attention": items[:8], "attention_total": len(items),
    }


def _production(db: Session, settings: dict, cut, today, scoped_ids) -> dict:
    """Producción del día: meta de RQ preparados, ritmo esperado a la hora actual, avance por hora y aporte del equipo."""
    start_h, end_h = settings["workday_start_hour"], settings["workday_end_hour"]
    packings = db.scalars(select(m.RqPacking).where(m.RqPacking.status == "FINALIZADO", m.RqPacking.finished_at >= today,
                                                    m.RqPacking.rq_id.in_(scoped_ids))).all()
    pickings = db.scalars(select(m.RqPicking).where(m.RqPicking.status.in_(("FINALIZADO", "OBSERVADO")), m.RqPicking.finished_at >= today,
                                                    m.RqPicking.rq_id.in_(scoped_ids))).all()
    deliveries = db.execute(select(m.RqDelivery.rq_id, m.RqDelivery.received_at).where(
        m.RqDelivery.received_at >= today, m.RqDelivery.rq_id.in_(scoped_ids))).all()

    # Meta: configurada o promedio real de RQ preparados por día operativo en los últimos 30 días.
    target, automatic = settings["daily_target_packed"] or None, False
    if not target:
        since = today - timedelta(days=30)
        history = db.scalar(select(func.count()).select_from(m.RqPacking).where(
            m.RqPacking.status == "FINALIZADO", m.RqPacking.finished_at >= since, m.RqPacking.finished_at < today,
            m.RqPacking.rq_id.in_(scoped_ids))) or 0
        days = operating_days(since, today - timedelta(seconds=1), settings["operating_days"])
        target, automatic = (max(1, round(history / days)) if history and days else None), True
    local = lima(cut)
    working_day = local.weekday() in settings["operating_days"]
    progress = min(1.0, max(0.0, (local.hour + local.minute / 60 - start_h) / (end_h - start_h)))
    done = len(packings)
    expected = target * progress if target and working_day else None
    status = None
    if expected is not None:
        status = "ahead" if done - expected >= 1 else "behind" if expected - done >= 1 else "on_track"

    hours_seen = [lima(p.finished_at).hour for p in packings] + [lima(p.finished_at).hour for p in pickings] + \
                 [lima(at).hour for _, at in deliveries]
    first = min([start_h, *hours_seen])
    last = max([end_h - 1, local.hour if local.hour < 24 else 23, *hours_seen])
    packed_h = Counter(lima(p.finished_at).hour for p in packings)
    picked_h = Counter(lima(p.finished_at).hour for p in pickings)
    delivered_h = Counter()
    for hour, rq_ids in _group_hours(deliveries).items():
        delivered_h[hour] = len(rq_ids)
    hourly = [{"hour": hour, "packed": packed_h[hour], "picked": picked_h[hour], "delivered": delivered_h[hour],
               "elapsed": hour <= local.hour} for hour in range(first, last + 1)]

    team = defaultdict(lambda: {"pickings": 0, "packings": 0, "lines": 0, "packages": 0, "seconds": 0.0})
    prepared = Counter(db.scalars(select(m.RqPickingLine.picking_id).where(
        m.RqPickingLine.picking_id.in_([p.id for p in pickings] or [0]), m.RqPickingLine.prepared_qty > EPS)))
    packages = Counter(db.scalars(select(m.RqPackage.packing_id).where(
        m.RqPackage.packing_id.in_([p.id for p in packings] or [0]), m.RqPackage.status != "INVALIDADO")))
    for p in pickings:
        row = team[p.user_name]
        row["pickings"] += 1; row["lines"] += prepared[p.id]
        row["seconds"] += max(0.0, (seconds_between(p.started_at, p.finished_at) or 0) - (p.paused_seconds or 0))
    for p in packings:
        row = team[p.user_name]
        row["packings"] += 1; row["packages"] += packages[p.id]
        row["seconds"] += max(0.0, (seconds_between(p.started_at, p.finished_at) or 0) - (p.paused_seconds or 0))
    team_rows = sorted(({"user": name, **row, "operations": row["pickings"] + row["packings"],
                         "ops_per_hour": ratio(row["pickings"] + row["packings"], row["seconds"] / 3600)} for name, row in team.items()),
                       key=lambda row: (-row["operations"], -row["lines"]))
    return {
        "goal": {"target": target, "automatic": automatic, "done": done, "expected_now": expected, "status": status,
                 "pct": ratio(done, target, 100), "working_day": working_day,
                 "picked": len(pickings), "delivered": len({rq_id for rq_id, _ in deliveries}),
                 "workday": [start_h, end_h]},
        "hourly": hourly, "team": team_rows,
    }


def _group_hours(rows):
    groups = defaultdict(set)
    for rq_id, at in rows:
        groups[lima(at).hour].add(rq_id)
    return groups


# ================================================================ indicadores estables y progresión

@router.get("/dashboard/panel")
def dashboard_panel(date_from: str = "", date_to: str = "", origin_id: int | None = None, priority: str = "",
                    db: Session = Depends(get_db)):
    settings, cut = get_settings(db), now()
    sla, weekdays = settings["sla_hours"], settings["operating_days"]
    end = min(day_start(date_to) + timedelta(days=1), cut) if date_to else cut
    start = day_start(date_from) if date_from else _today_start(cut) - timedelta(days=29)
    if start >= end:
        raise HTTPException(422, "El rango de fechas no es válido.")
    if end - start > timedelta(days=370):
        raise HTTPException(422, "El período máximo del panel es de un año.")
    span = end - start
    prev_start = start - span
    fetch_from = min(prev_start, start - timedelta(days=6))
    scoped_ids = _scope(select(m.Rq.id), origin_id, priority)

    # ---- RQ que pudieron estar abiertos o atenderse entre fetch_from y el corte
    rqs = db.scalars(_scope(select(m.Rq).where(
        m.Rq.created_at < end,
        or_(m.Rq.closed_at.is_(None), m.Rq.closed_at >= fetch_from),
        or_(m.Rq.annulled_at.is_(None), m.Rq.annulled_at >= fetch_from)), origin_id, priority)).all()
    ids = [rq.id for rq in rqs] or [0]
    with_lines = set(db.scalars(select(m.RqLine.rq_id).where(m.RqLine.rq_id.in_(ids)).distinct()))
    incomplete = set(db.scalars(select(m.RqLine.rq_id).where(
        m.RqLine.rq_id.in_(ids), m.RqLine.delivered_qty + m.RqLine.annulled_qty < m.RqLine.requested_qty - EPS).distinct()))
    last_delivery = {rq_id: as_utc(at) for rq_id, at in db.execute(select(m.RqDelivery.rq_id, func.max(m.RqDelivery.received_at)).where(
        m.RqDelivery.rq_id.in_(ids)).group_by(m.RqDelivery.rq_id))}

    completions, registrations, sweep = [], [], []
    for rq in rqs:
        created = as_utc(rq.created_at)
        done = None
        if rq.status != "ANULADO" and rq.id in with_lines and rq.id not in incomplete:
            done = last_delivery.get(rq.id) or as_utc(rq.closed_at)
        stop = done or as_utc(rq.annulled_at) or as_utc(rq.closed_at)
        sweep.append((created, 1))
        if stop:
            sweep.append((stop, -1))
        if rq.status != "ANULADO" and created >= fetch_from:
            registrations.append(created)
        if done and done >= fetch_from:
            lead = (done - created).total_seconds()
            completions.append((done, lead / 3600, lead <= sla.get(rq.priority, 48) * 3600))

    # ---- operaciones y despachos
    pickings = db.scalars(select(m.RqPicking).where(
        m.RqPicking.finished_at >= fetch_from, m.RqPicking.finished_at < end,
        m.RqPicking.status.in_(("FINALIZADO", "OBSERVADO")), m.RqPicking.rq_id.in_(scoped_ids))).all()
    base_ids = [p.id for p in pickings if p.sequence == 1] or [0]
    line_stats = defaultdict(lambda: [0, 0])
    for picking_id, authorized, prepared in db.execute(select(
            m.RqPickingLine.picking_id, m.RqPickingLine.authorized_qty, m.RqPickingLine.prepared_qty).where(
            m.RqPickingLine.picking_id.in_(base_ids))):
        line_stats[picking_id][0] += 1
        line_stats[picking_id][1] += 1 if (prepared or 0) >= (authorized or 0) - EPS and (authorized or 0) > 0 else 0
    first_picks = [(as_utc(p.finished_at), *line_stats[p.id]) for p in pickings if p.sequence == 1]

    departures = []
    departed = db.scalars(select(m.RqSchedule).where(
        m.RqSchedule.departed_at >= fetch_from, m.RqSchedule.departed_at < end,
        m.RqSchedule.id.in_(select(m.RqScheduleItem.schedule_id).where(m.RqScheduleItem.rq_id.in_(scoped_ids))))).all()
    for schedule in departed:
        on_time = as_utc(schedule.departed_at) <= as_utc(schedule.scheduled_departure) + timedelta(minutes=15)
        departures.append((as_utc(schedule.departed_at), on_time))

    def within(rows, a, b):
        return [row for row in rows if a <= row[0] < b]

    def metrics(a, b):
        done, picks, deps = within(completions, a, b), within(first_picks, a, b), within(departures, a, b)
        days = operating_days(a, b - timedelta(seconds=1), weekdays)
        lines, full = sum(p[1] for p in picks), sum(p[2] for p in picks)
        values = {
            "sla_pct": ratio(sum(1 for d in done if d[2]), len(done), 100),
            "fill_rate_pct": ratio(full, lines, 100),
            "lead_time_hours": mean([d[1] for d in done]),
            "daily_attention": ratio(len(done), days),
            "dispatch_pct": ratio(sum(1 for d in deps if d[1]), len(deps), 100),
        }
        bases = {"sla_pct": len(done), "fill_rate_pct": lines, "lead_time_hours": len(done),
                 "daily_attention": len(done), "dispatch_pct": len(deps)}
        return values, bases

    current, current_base = metrics(start, end)
    previous, previous_base = metrics(prev_start, start)

    # ---- serie diaria: ventana móvil de 7 días (estable) y flujo del día
    days, cursor = [], lima(start).date()
    while cursor <= lima(end - timedelta(seconds=1)).date():
        days.append(cursor)
        cursor += timedelta(days=1)
    sweep.sort(key=lambda row: row[0])
    flow, rolling, pointer, open_count = [], defaultdict(list), 0, 0
    reg_by_day = Counter(lima(t).date() for t in registrations)
    done_by_day = Counter(lima(c[0]).date() for c in completions)
    for day in days:
        day_end = min(_lima_midnight(day) + timedelta(days=1), end)
        while pointer < len(sweep) and sweep[pointer][0] < day_end:
            open_count += sweep[pointer][1]
            pointer += 1
        flow.append({"date": day.isoformat(), "registered": reg_by_day[day], "attended": done_by_day[day], "backlog": open_count})
        values, bases = metrics(day_end - timedelta(days=7), day_end)
        for key, *_ in KPI_DEFS:
            rolling[key].append({"date": day.isoformat(), "value": values[key], "base": bases[key]})

    kpis = []
    for key, label, unit, better, threshold in KPI_DEFS:
        value, before = current[key], previous[key]
        change = None
        if value is not None and before is not None:
            change = value - before if unit == "%" else ratio(value - before, before, 100)
        comparable = change is not None and current_base[key] >= MIN_BASE and previous_base[key] >= MIN_BASE
        trend = None
        if comparable and abs(change) >= threshold:
            trend = "better" if (change > 0) == (better == "up") else "worse"
        elif comparable:
            trend = "stable"
        kpis.append({"key": key, "label": label, "unit": unit, "better": better, "value": value, "previous": before,
                     "change": change, "change_unit": "pp" if unit == "%" else "%", "trend": trend,
                     "base": current_base[key], "previous_base": previous_base[key], "series": rolling[key]})

    stages = _stage_times(db, start, end, scoped_ids)
    incidents = Counter(dict(db.execute(select(m.RqIncident.code, func.count()).where(
        m.RqIncident.created_at >= start, m.RqIncident.created_at < end, m.RqIncident.rq_id.in_(scoped_ids)).group_by(m.RqIncident.code)).all()))
    live = live_state(db, origin_id, priority)
    return {
        "cut_at": iso(cut),
        "period": {"from": iso(start), "to": iso(end), "previous_from": iso(prev_start), "previous_to": iso(start),
                   "days": len(days), "operating_days": operating_days(start, end - timedelta(seconds=1), weekdays)},
        "kpis": kpis, "flow": flow, "stages": stages,
        "insights": _insights(live, kpis, flow, stages, incidents),
    }


def _lima_midnight(day):
    return day_start(day.isoformat())


def _stage_times(db: Session, start, end, scoped_ids) -> list[dict]:
    """Horas promedio por etapa con las operaciones ocurridas en el período: muestra dónde se va el tiempo."""
    def effective(op):
        return max(0.0, (seconds_between(op.started_at, op.finished_at) or 0) - (op.paused_seconds or 0)) / 3600

    started = db.scalars(select(m.RqPicking).where(m.RqPicking.sequence == 1, m.RqPicking.started_at >= start,
                                                   m.RqPicking.started_at < end, m.RqPicking.rq_id.in_(scoped_ids))).all()
    finished = db.scalars(select(m.RqPicking).where(m.RqPicking.finished_at >= start, m.RqPicking.finished_at < end,
                                                    m.RqPicking.status.in_(("FINALIZADO", "OBSERVADO")),
                                                    m.RqPicking.rq_id.in_(scoped_ids))).all()
    packings = db.scalars(select(m.RqPacking).where(m.RqPacking.rq_id.in_(scoped_ids), or_(
        (m.RqPacking.started_at >= start) & (m.RqPacking.started_at < end),
        (m.RqPacking.finished_at >= start) & (m.RqPacking.finished_at < end)))).all()
    picking_end = {p.id: as_utc(p.finished_at) for p in db.scalars(select(m.RqPicking).where(
        m.RqPicking.id.in_([p.picking_id for p in packings] or [0])))}
    wait_pack = [seconds_between(picking_end[p.picking_id], p.started_at) / 3600 for p in packings
                 if picking_end.get(p.picking_id) and start <= as_utc(p.started_at) < end]
    packing_hours = [effective(p) for p in packings if p.status == "FINALIZADO" and p.finished_at and start <= as_utc(p.finished_at) < end]
    items = db.execute(select(m.RqScheduleItem, m.RqSchedule).join(m.RqSchedule, m.RqSchedule.id == m.RqScheduleItem.schedule_id).where(
        m.RqScheduleItem.rq_id.in_(scoped_ids), m.RqSchedule.departed_at.is_not(None))).all()
    pack_end = {p.id: as_utc(p.finished_at) for p in db.scalars(select(m.RqPacking).where(
        m.RqPacking.id.in_([item.packing_id for item, _ in items] or [0])))}
    deliveries = {d.schedule_item_id: as_utc(d.received_at) for d in db.scalars(select(m.RqDelivery).where(
        m.RqDelivery.schedule_item_id.in_([item.id for item, _ in items] or [0])))}
    wait_departure, distribution = [], []
    for item, schedule in items:
        departed = as_utc(schedule.departed_at)
        if start <= departed < end and pack_end.get(item.packing_id):
            wait_departure.append((departed - pack_end[item.packing_id]).total_seconds() / 3600)
        received = deliveries.get(item.id)
        if received and start <= received < end:
            distribution.append((received - departed).total_seconds() / 3600)
    rows = [
        ("queue", "Espera en cola", mean([(p.queue_seconds or 0) / 3600 for p in started if p.queue_seconds is not None]), len(started)),
        ("picking", "Picking", mean([effective(p) for p in finished]), len(finished)),
        ("wait_pack", "Espera a packing", mean(wait_pack), len(wait_pack)),
        ("packing", "Packing", mean(packing_hours), len(packing_hours)),
        ("wait_departure", "Espera de salida", mean(wait_departure), len(wait_departure)),
        ("distribution", "Distribución", mean(distribution), len(distribution)),
    ]
    total = sum(hours for _, _, hours, _ in rows if hours)
    return [{"key": key, "label": label, "hours": hours, "base": base, "tab": STAGE_TABS[key],
             "share": ratio(hours or 0, total, 100) if hours is not None else None} for key, label, hours, base in rows]


def _insights(live: dict, kpis: list[dict], flow: list[dict], stages: list[dict], incidents: Counter) -> list[dict]:
    """Lectura automática: reglas simples y explicables sobre el estado en vivo y la tendencia del período."""
    out = []

    def add(level, title, detail, action=None):
        out.append({"level": level, "title": title, "detail": detail, "action": action})

    late = live["late"]
    if late["count"]:
        add("danger", f"{late['count']} RQ abiertos fuera de SLA",
            f"El más antiguo es {late['oldest_rq']}, con {human(late['oldest_seconds'])} desde su registro.",
            {"tab": "cola", "label": "Ver cola"})
    queue = next(stage for stage in live["pipeline"] if stage["key"] == "cola")
    if queue["critical"]:
        add("danger", f"{queue['critical']} RQ crítico(s) esperando en cola", "Prioriza su atención: riesgo de paralizar operaciones.",
            {"tab": "cola", "label": "Atender"})
    backlog = live["backlog"]
    if backlog["pct"] is not None and backlog["pct"] >= 80:
        add("danger" if backlog["pct"] >= 100 else "warning", f"Backlog al {backlog['pct']:.0f} % de la capacidad",
            f"{backlog['open']} RQ abiertos frente a una capacidad de {backlog['capacity']}.", {"tab": "cola", "label": "Ver cola"})

    last = flow[-7:]
    registered, attended = sum(d["registered"] for d in last), sum(d["attended"] for d in last)
    if registered + attended >= MIN_BASE:
        if registered > attended * 1.15:
            add("warning", "Ingresan más RQ de los que se atienden",
                f"Últimos 7 días: {registered} registrados y {attended} atendidos. El backlog crece en {registered - attended}.")
        elif attended > registered * 1.15:
            add("success", "El backlog se está reduciendo",
                f"Últimos 7 días: {attended} atendidos frente a {registered} registrados.")

    measured = [stage for stage in stages if stage["share"] is not None and stage["base"] >= 3]
    if measured:
        worst = max(measured, key=lambda stage: stage["share"])
        if worst["share"] >= 35:
            add("warning", f"Cuello de botella: {worst['label'].lower()}",
                f"Concentra el {worst['share']:.0f} % del tiempo de atención (promedio {_hours_text(worst['hours'])}).",
                {"tab": worst["tab"], "label": "Ir a la etapa"})

    worse = [k for k in kpis if k["trend"] == "worse"]
    better = [k for k in kpis if k["trend"] == "better"]
    if worse:
        k = max(worse, key=lambda item: abs(item["change"]))
        add("warning", f"{k['label']}: empeora frente al período anterior", _change_text(k))
    if better:
        k = max(better, key=lambda item: abs(item["change"]))
        add("success", f"{k['label']}: mejora frente al período anterior", _change_text(k))

    total = sum(incidents.values())
    if total >= MIN_BASE:
        code, count = incidents.most_common(1)[0]
        if count / total >= 0.4:
            add("info", f"{code} explica el {count / total * 100:.0f} % de las incidencias",
                f"{INCIDENT_CODES.get(code, code)} ({count} de {total} en el período). Atacar esta causa reduce más incidencias.")
    if not out and not any(day["registered"] or day["attended"] for day in flow) and not live["backlog"]["open"]:
        add("info", "Sin actividad en el período", "Aún no hay RQ registrados ni atendidos con los filtros seleccionados.",
            {"tab": "registro", "label": "Registrar RQ"})
    elif not out:
        add("success", "Operación estable", "No hay desviaciones relevantes en el estado actual ni en la tendencia del período.")
    out.sort(key=lambda row: SEVERITY[row["level"]])
    return out[:5]


def _hours_text(hours):
    return human((hours or 0) * 3600)


def _change_text(kpi):
    def value(v):
        if kpi["unit"] == "%":
            return f"{v:.1f} %"
        if kpi["unit"] == "h":
            return _hours_text(v)
        return f"{v:.1f} {kpi['unit']}"
    sign = "+" if kpi["change"] > 0 else "−"
    return (f"Pasó de {value(kpi['previous'])} a {value(kpi['value'])} "
            f"({sign}{abs(kpi['change']):.1f} {kpi['change_unit']}; base {kpi['base']} casos).")
