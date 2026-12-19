"""Datos de simulación del módulo RQ para pruebas y demostración.

Simula varias semanas de operación ejecutando la lógica real del módulo (registro, picking, packing, etiquetas,
programación, salida, recepción, pendientes, regularización y cierre) con un reloj simulado. Así cada estado,
tiempo, pendiente e incidencia se calcula igual que en el uso normal: no se escriben indicadores a mano.

Los datos simulados quedan marcados y se pueden retirar sin tocar la información real:
  - RQ con centro de costo SIMULACION y documentos de serie SIM (GR SIM1-…, NT SIM-NT-…).
  - Usuarios sim.* inactivos (no pueden iniciar sesión): solo dan nombre a los operarios del equipo.

Uso (desde la carpeta backend):
  .venv/Scripts/python.exe scripts/simular_rq.py                     # muestra qué haría, sin escribir
  .venv/Scripts/python.exe scripts/simular_rq.py --confirmar         # genera la simulación
  .venv/Scripts/python.exe scripts/simular_rq.py --reemplazar --confirmar   # borra la simulación anterior y genera otra
  .venv/Scripts/python.exe scripts/simular_rq.py --limpiar --confirmar      # solo retira los datos simulados
Opciones: --dias 65 (historia simulada), --volumen 7 (RQ promedio por día operativo), --semilla 2026.
"""
from __future__ import annotations

import argparse
import heapq
import itertools
import math
import random
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import delete, event, func, or_, select  # noqa: E402

from app import models, rq_common  # noqa: E402
from app import rq as api  # noqa: E402
from app import rq_models as m  # noqa: E402
from app import rq_register  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.security import hash_password  # noqa: E402

UTC = timezone.utc
LIMA = timezone(timedelta(hours=-5))
MARK = "SIMULACION"
DAY_START, DAY_END = 8, 18

OPERATORS = [
    ("sim.lparedes", "Luis Paredes"), ("sim.mquispe", "María Quispe"), ("sim.jhuaman", "Jorge Huamán"),
    ("sim.rchavez", "Rosa Chávez"), ("sim.dtorres", "Diego Torres"), ("sim.aflores", "Ana Flores"),
]
SUPERVISOR = ("sim.cvela", "Carmen Vela")
DISPATCHER = ("sim.projas", "Pedro Rojas")
AREAS = [("Producción", "CC-PRD"), ("Mantenimiento", "CC-MNT"), ("Calidad", "CC-CAL"), ("Logística", "CC-LOG"),
         ("Sanidad", "CC-SAN"), ("Administración", "CC-ADM")]
REQUESTERS = ["Julio Ramos", "Patricia León", "Óscar Medina", "Lucía Salazar", "Raúl Espinoza", "Silvia Cárdenas"]
VEHICLES = [("BXR-712", "Walter Gómez"), ("C4K-305", "Iván Castro"), ("AHT-918", "Marco Ríos"), ("D2F-441", "Hugo Vargas")]
SHORT_REASONS = [("INC-001", 46), ("INC-002", 20), ("INC-003", 14), ("INC-004", 10), ("INC-009", 10)]
PRIORITY_MIX = [("CRITICA", 5), ("ALTA", 20), ("NORMAL", 60), ("BAJA", 15)]
QUEUE_MINUTES = {"CRITICA": (8, 50), "ALTA": (20, 240), "NORMAL": (60, 900), "BAJA": (180, 1800)}
# Factor de rapidez de las esperas posteriores (packing, salida y transporte) según la prioridad.
URGENCY = {"CRITICA": 0.2, "ALTA": 0.45, "NORMAL": 1.0, "BAJA": 1.3}


class SimError(Exception):
    pass


class Clock:
    value: datetime = datetime.now(UTC)


clock = Clock()
rng = random.Random()
db = None
USERS: dict[str, models.User] = {}


# ---------------------------------------------------------------- reloj simulado

def sim_now() -> datetime:
    return clock.value


def install_clock():
    """La lógica del módulo toma la hora de now(): se reemplaza por el reloj simulado mientras corre el script."""
    for module in (rq_common, api, rq_register):
        if getattr(module, "now", None) is not None:
            module.now = sim_now

    @event.listens_for(Base, "before_insert", propagate=True)
    def _stamp(mapper, connection, target):  # valores por omisión (created_at…) con la hora simulada
        if type(target).__module__ == m.__name__:
            for attr in ("created_at",):
                if hasattr(target, attr) and getattr(target, attr) is None:
                    setattr(target, attr, clock.value)


def to_work(t: datetime) -> datetime:
    """Lleva una hora al horario operativo (lunes a sábado, 08:00-18:00 Lima)."""
    local = t.astimezone(LIMA)
    for _ in range(14):
        if local.weekday() == 6:
            local = (local + timedelta(days=1)).replace(hour=DAY_START, minute=rng.randint(0, 25), second=0)
        elif local.hour < DAY_START:
            local = local.replace(hour=DAY_START, minute=rng.randint(0, 25), second=0)
        elif local.hour >= DAY_END:
            local = (local + timedelta(days=1)).replace(hour=DAY_START, minute=rng.randint(0, 25), second=0)
        else:
            break
    return local.astimezone(UTC)


def after(minutes: float, base: datetime | None = None) -> datetime:
    return to_work((base or clock.value) + timedelta(minutes=minutes))


def plus(minutes: float, base: datetime | None = None) -> datetime:
    return (base or clock.value) + timedelta(minutes=minutes)


def weighted(pairs):
    return rng.choices([value for value, _ in pairs], weights=[weight for _, weight in pairs])[0]


# ---------------------------------------------------------------- llamadas a la lógica real

def req(user):
    return SimpleNamespace(state=SimpleNamespace(user=user))


def call(fn, **kwargs):
    try:
        return fn(db=db, **kwargs)
    except HTTPException as error:
        db.rollback()
        raise SimError(f"{fn.__name__}: {error.detail}") from None


def op():
    return USERS[rng.choice(OPERATORS)[0]]


def sup():
    return USERS[SUPERVISOR[0]]


def dispatcher():
    return USERS[DISPATCHER[0]]


def register(plan) -> int:
    payload = {
        "doc_type": plan["doc_type"], "doc_series": "SIM1" if plan["doc_type"] == "GR" else "",
        "doc_number": str(plan["seq"]), "nt_number": f"SIM-NT-{plan['seq']:06d}" if plan["doc_type"] == "NT" else "",
        "issuer_ruc": "20100000001",
        "issue_date": clock.value.astimezone(LIMA).strftime("%Y-%m-%d"),
        "transfer_start_date": clock.value.astimezone(LIMA).strftime("%Y-%m-%d"),
        "transfer_reason": "TRASLADO ENTRE ESTABLECIMIENTOS DE LA MISMA EMPRESA",
        "origin": {"warehouse_code": plan["origin"]}, "dest": {"warehouse_code": plan["dest"]},
        "requester_area": plan["area"][0], "requester_user": plan["requester"], "cost_center": MARK,
        "priority": plan["priority"],
        "required_date": (clock.value + timedelta(days=rng.randint(1, 4))).astimezone(LIMA).strftime("%Y-%m-%d"),
        "observations": f"Dato de simulación · {plan['area'][1]}",
        "lines": [{"item": index, "code": product.code, "description": product.description, "unit": product.unit,
                   "qty": qty} for index, (product, qty) in enumerate(plan["lines"], start=1)],
    }
    result = call(api._register, payload=payload, user=sup(), source=plan["source"])
    return result["rq"]["id"]


def start_picking(rq_id, user, pending_ids=None) -> int:
    if pending_ids:
        return call(api.regularize, rq_id=rq_id, payload=api.RegularizeIn(pending_ids=pending_ids), request=req(user))["picking_id"]
    return call(api.process_rq, rq_id=rq_id, request=req(user))["picking_id"]


def pause(stage, op_id, user, reason):
    fn = api.pause_picking if stage == "PICKING" else api.pause_packing
    key = "picking_id" if stage == "PICKING" else "packing_id"
    call(fn, **{key: op_id}, payload=api.PauseIn(reason=reason, detail="Simulación" if reason == "OTROS" else ""), request=req(user))


def resume(stage, op_id, user):
    fn = api.resume_picking if stage == "PICKING" else api.resume_packing
    key = "picking_id" if stage == "PICKING" else "packing_id"
    call(fn, **{key: op_id}, request=req(user))


def finish_picking(pid, user, short_ratio: float) -> m.RqPicking:
    """Valida las líneas: la mayoría conformes; con short_ratio > 0 una línea queda corta con su motivo e incidencia."""
    rows = db.scalars(select(m.RqPickingLine).where(m.RqPickingLine.picking_id == pid).order_by(m.RqPickingLine.id)).all()
    short_row = rng.choice(rows) if short_ratio > 0 and rows else None
    lines, incident = [], None
    for row in rows:
        if row is short_row:
            line = db.get(m.RqLine, row.rq_line_id)
            prepared = math.floor(row.authorized_qty * short_ratio)
            reason = weighted(SHORT_REASONS)
            lines.append(api.PickingLineIn(id=row.id, prepared_qty=prepared, reason_code=reason,
                                           observation=f"Se preparan {prepared:g} de {row.authorized_qty:g} {line.unit}."))
            incident = (row.rq_line_id, reason, f"Ítem {line.item}: preparado {prepared:g} de {row.authorized_qty:g} {line.unit}.")
        else:
            lines.append(api.PickingLineIn(id=row.id, conform=True,
                                           locations=[api.LocationIn(location_code=f"P{rng.randint(1, 9)}-R{rng.randint(1, 14):02d}-N{rng.randint(1, 4)}",
                                                                     qty=row.authorized_qty)]))
    call(api.finish_picking, picking_id=pid, request=req(user), payload=api.PickingSaveIn(lines=lines))
    picking = db.get(m.RqPicking, pid)
    if incident:
        call(api.create_incident, payload=api.IncidentIn(rq_id=picking.rq_id, rq_line_id=incident[0], stage="PICKING",
                                                         operation_id=pid, code=incident[1], detail=incident[2]), request=req(user))
    db.refresh(picking)
    return picking


def authorize(pid):
    call(api.authorize_partial, picking_id=pid, request=req(sup()),
         payload=api.ReasonIn(reason="Se autoriza despachar lo disponible; el saldo queda como pendiente."))


def start_packing(pid, user) -> int:
    return call(api.start_packing, picking_id=pid, request=req(user))["packing_id"]


def save_packing(kid, user, packages: int):
    weights = [round(rng.uniform(2.5, 28), 1) for _ in range(packages)]
    call(api.save_packing, packing_id=kid, request=req(user), payload=api.PackingSaveIn(
        packages_count=packages, gross_weight=round(sum(weights) + rng.uniform(0, 1.5), 1),
        package_type=weighted([("CAJA", 60), ("SACO", 15), ("PALLET", 10), ("MIXTO", 15)]),
        temp_location=f"ZONA DESPACHO {rng.randint(1, 3)}",
        packages=[api.PackageIn(seq=index, weight=weight) for index, weight in enumerate(weights, start=1)]))


def finish_packing(kid, user):
    call(api.finish_packing, packing_id=kid, request=req(user))
    labels = db.scalars(select(m.RqLabel.id).join(m.RqPackage, m.RqPackage.id == m.RqLabel.package_id).where(
        m.RqPackage.packing_id == kid, m.RqLabel.status == "VIGENTE")).all()
    if labels:
        call(api.print_labels, payload=api.PrintIn(label_ids=list(labels)), request=req(user))


def create_schedule(kid, departure: datetime) -> int:
    vehicle, driver = rng.choice(VEHICLES)
    eta = (departure + timedelta(days=1)).astimezone(LIMA).strftime("%Y-%m-%d")
    result = call(api.create_schedule, request=req(dispatcher()), payload=api.ScheduleIn(
        packing_ids=[kid], scheduled_departure=departure, estimated_delivery=eta, modality="PROPIO",
        vehicle=vehicle, driver=driver, observations="Despacho de simulación."))
    return result["id"]


def load_and_depart(sid):
    for code in db.scalars(select(m.RqPackage.code).where(m.RqPackage.schedule_id == sid)).all():
        call(api.scan_package, schedule_id=sid, payload=api.LoadScanIn(code=code), request=req(dispatcher()))
    call(api.depart, schedule_id=sid, payload=api.DepartIn(), request=req(dispatcher()))


def deliver(rq_id, sid, shortfall: bool):
    item = db.scalar(select(m.RqScheduleItem).where(m.RqScheduleItem.schedule_id == sid, m.RqScheduleItem.rq_id == rq_id))
    dispatched = {int(k): v for k, v in rq_common.loads(item.dispatched_json, {}).items()}
    short_line = rng.choice(list(dispatched)) if shortfall and dispatched else None
    lines = []
    for line_id, qty in dispatched.items():
        received = math.floor(qty * rng.uniform(0.5, 0.9)) if line_id == short_line else qty
        lines.append(api.DeliveryLineIn(rq_line_id=line_id, received_qty=received))
    call(api.deliver, item_id=item.id, request=req(sup()), payload=api.DeliveryIn(
        receiver=rng.choice(REQUESTERS), packages_received=item.dispatched_packages, lines=lines,
        observations="Bulto con faltante al abrir en destino." if short_line else ""))


def open_pendings(rq_id):
    return db.scalars(select(m.RqPending).where(m.RqPending.rq_id == rq_id, m.RqPending.status == "ABIERTO")
                      .order_by(m.RqPending.id)).all()


def annul_pendings(rq_id):
    for pending in open_pendings(rq_id):
        call(api.annul_pending, pending_id=pending.id, request=req(sup()),
             payload=api.ReasonIn(reason="Sin stock disponible: el área solicitante acepta anular el saldo."))


def close(rq_id):
    call(api.close_requirement, rq_id=rq_id, request=req(sup()), payload={"reason": "Cierre definitivo."})


# ---------------------------------------------------------------- ciclos de vida

def picking_and_packing(rq_id, profile, pending_ids=None):
    """Picking (con pausa ocasional y faltantes según el perfil) y packing. Devuelve el packing o None."""
    picker = op()
    pid = start_picking(rq_id, picker, pending_ids)
    started, minutes, paused = clock.value, rng.uniform(14, 62), 0.0
    if rng.random() < 0.15:
        yield plus(minutes * 0.45, started)
        pause("PICKING", pid, picker, weighted([("BÚSQUEDA DE PRODUCTOS", 4), ("EQUIPOS", 2), ("REFRIGERIO", 2),
                                                 ("FALTA DE DISPONIBILIDAD", 2), ("ATENCIÓN PRIORITARIA", 1)]))
        paused = rng.uniform(5, 28)
        yield plus(paused)
        resume("PICKING", pid, picker)
    yield plus(minutes + paused, started)
    short = rng.uniform(0.2, 0.8) if not pending_ids and rng.random() < profile["partial_rate"] else 0
    picking = finish_picking(pid, picker, short)
    if picking.status != "FINALIZADO":
        return None
    if picking.partial and not picking.partial_authorized_at:
        yield plus(rng.uniform(5, 40))
        authorize(pid)
    yield after(rng.uniform(5, 75) * profile["urgency"])
    packer = op()
    kid = start_packing(pid, packer)
    started, minutes, paused = clock.value, rng.uniform(9, 42), 0.0
    if rng.random() < 0.08:
        yield plus(minutes * 0.5, started)
        pause("PACKING", kid, packer, weighted([("EQUIPOS", 2), ("REFRIGERIO", 1), ("OTROS", 1)]))
        paused = rng.uniform(4, 18)
        yield plus(paused)
        resume("PACKING", kid, packer)
    yield plus(minutes * 0.6 + paused, started)
    save_packing(kid, packer, weighted([(1, 40), (2, 30), (3, 18), (4, 12)]))
    yield plus(minutes + paused, started)
    finish_packing(kid, packer)
    return kid


def dispatch(rq_id, kid, profile):
    pace = profile["urgency"] * profile["flow_factor"]
    yield after(rng.uniform(15, 150) * pace)
    departure = after(rng.uniform(45, 420) * pace)
    sid = create_schedule(kid, departure)
    late = rng.random() < profile["late_departure"]
    actual = departure + timedelta(minutes=rng.uniform(20, 150) if late else rng.uniform(-10, 12))
    yield max(clock.value, actual - timedelta(minutes=rng.uniform(15, 35)))
    yield max(clock.value, actual)
    load_and_depart(sid)
    yield after(max(30.0, rng.uniform(60, 420) * pace))
    deliver(rq_id, sid, rng.random() < profile["delivery_issue"])


def lifecycle(plan):
    """Ciclo completo de un RQ. Se detiene donde lo alcance la hora real: así quedan RQ en todas las etapas."""
    yield plan["created"]
    rq_id = register(plan)
    profile = plan["profile"]
    low, high = QUEUE_MINUTES[plan["priority"]]
    yield after(rng.uniform(low, high) * profile["queue_factor"])
    kid = yield from picking_and_packing(rq_id, profile)
    if kid:
        yield from dispatch(rq_id, kid, profile)
    for attempt in range(2):
        pendings = open_pendings(rq_id)
        if not pendings:
            break
        yield after(rng.uniform(60, 1500))
        if attempt == 0 and rng.random() < 0.6:
            by_line = {}
            for pending in open_pendings(rq_id):
                by_line.setdefault(pending.rq_line_id, pending.id)
            kid = yield from picking_and_packing(rq_id, profile, list(by_line.values()))
            if kid:
                yield from dispatch(rq_id, kid, profile)
        else:
            annul_pendings(rq_id)
    if open_pendings(rq_id):
        annul_pendings(rq_id)
    yield after(rng.uniform(60, 2400))
    close(rq_id)


def scenario(plan, stop: str, times: dict):
    """Escenarios fijos respecto de la hora actual, para que el panel en vivo siempre tenga casos que mostrar."""
    yield times["created"]
    rq_id = register(plan)
    if stop == "cola":
        return
    picker = op()
    yield times["pick"]
    pid = start_picking(rq_id, picker)
    if stop == "picking":
        return
    if stop == "pausa":
        yield times["pause"]
        pause("PICKING", pid, picker, "BÚSQUEDA DE PRODUCTOS")
        return
    yield times["pick_end"]
    finish_picking(pid, picker, 0)
    if stop == "picking_fin":
        return
    packer = op()
    yield times["pack"]
    kid = start_packing(pid, packer)
    save_packing(kid, packer, rng.randint(1, 3))
    if stop == "packing":
        return
    yield times["pack_end"]
    finish_packing(kid, packer)
    if stop == "embalado":
        return
    yield times["schedule"]
    sid = create_schedule(kid, times["departure"])
    if stop == "programado":
        return
    yield times["departure"]
    load_and_depart(sid)


# ---------------------------------------------------------------- planificación

def product_pool():
    rows = db.scalars(select(models.Product).where(
        models.Product.active == 1, models.Product.family != "", models.Product.family != "GASTOS VARIOS",
        models.Product.unit.in_(("UND", "KG", "PQT", "ROLLOS", "PARES", "BALDE", "GL", "CAJITAS", "BOTELLA")),
        ~models.Product.code.like("SV%"), ~models.Product.code.like("GTV%")).limit(3000)).all()
    if len(rows) < 20:
        raise SystemExit("No hay suficientes productos físicos en el maestro para simular.")
    return rng.sample(rows, min(120, len(rows)))


def warehouses():
    rows = db.scalars(select(models.Warehouse).where(models.Warehouse.active == 1).order_by(models.Warehouse.code)).all()
    if len(rows) < 2:
        raise SystemExit("Se necesitan al menos dos almacenes activos para simular traslados.")
    return rows


def make_plan(seq, created, products, whs, profile, priority=None):
    origin = whs[0] if rng.random() < 0.65 or len(whs) < 3 else rng.choice(whs[1:])
    dest = rng.choice([w for w in whs if w.id != origin.id])
    lines = []
    for product in rng.sample(products, weighted([(1, 18), (2, 26), (3, 24), (4, 16), (5, 10), (6, 6)])):
        qty = rng.choice([1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 20, 24, 30, 40, 50])
        lines.append((product, qty))
    priority = priority or weighted(PRIORITY_MIX)
    return {"seq": seq, "created": created, "priority": priority,
            "doc_type": "NT" if rng.random() < 0.3 else "GR", "source": weighted([("QR", 55), ("EXCEL", 25), ("MANUAL", 20)]),
            "origin": origin.code, "dest": dest.code, "area": rng.choice(AREAS), "requester": rng.choice(REQUESTERS),
            "lines": lines, "profile": {**profile, "urgency": URGENCY[priority]}}


def build(horizon: datetime, days: int, volume: float):
    products, whs = product_pool(), warehouses()
    next_seq = (db.scalar(select(func.count()).select_from(m.Rq).where(m.Rq.cost_center == MARK)) or 0) + 1
    seq = itertools.count(next_seq)
    jobs = []
    today = horizon.astimezone(LIMA).date()
    for offset in range(days, -1, -1):
        day = today - timedelta(days=offset)
        weekday = day.weekday()
        if weekday == 6:
            continue
        recent = offset <= 30
        # Período anterior algo más lento y con más incidencias: el panel muestra una mejora medible.
        profile = {"queue_factor": 1.0 if recent else 1.6, "flow_factor": 1.0 if recent else 1.5,
                   "partial_rate": 0.12 if recent else 0.2, "late_departure": 0.1 if recent else 0.24,
                   "delivery_issue": 0.02 if recent else 0.04}
        mean = volume * (0.6 if weekday == 5 else 1.0) * (1.12 if offset <= 7 else 1.0)
        count = max(0, round(rng.gauss(mean, mean * 0.25)))
        for _ in range(count):
            hour = rng.uniform(DAY_START - 0.5, DAY_END - 0.5)
            created = datetime(day.year, day.month, day.day, tzinfo=LIMA) + timedelta(hours=hour)
            created = created.astimezone(UTC)
            if created < horizon - timedelta(minutes=5):
                jobs.append(lifecycle(make_plan(next(seq), created, products, whs, profile)))

    current = {"queue_factor": 1.0, "flow_factor": 1.0, "partial_rate": 0, "late_departure": 0, "delivery_issue": 0}
    h = horizon
    fixed = [
        ("CRITICA", "cola", {"created": plus(-52, h)}),
        ("ALTA", "cola", {"created": plus(-27 * 60, h)}),
        ("NORMAL", "pausa", {"created": plus(-5 * 60, h), "pick": plus(-80, h), "pause": plus(-43, h)}),
        ("ALTA", "picking", {"created": plus(-90, h), "pick": plus(-17, h)}),
        ("NORMAL", "picking_fin", {"created": plus(-4 * 60, h), "pick": plus(-70, h), "pick_end": plus(-24, h)}),
        ("NORMAL", "packing", {"created": plus(-6 * 60, h), "pick": plus(-110, h), "pick_end": plus(-60, h),
                               "pack": plus(-13, h)}),
        ("BAJA", "embalado", {"created": plus(-34 * 60, h), "pick": plus(-33 * 60, h), "pick_end": plus(-32.5 * 60, h),
                              "pack": plus(-31.5 * 60, h), "pack_end": plus(-31 * 60, h)}),
        ("NORMAL", "programado", {"created": plus(-26 * 60, h), "pick": plus(-25 * 60, h), "pick_end": plus(-24.4 * 60, h),
                                  "pack": plus(-24 * 60, h), "pack_end": plus(-23.5 * 60, h), "schedule": plus(-20 * 60, h),
                                  "departure": plus(-125, h)}),
        ("ALTA", "ruta", {"created": plus(-9 * 60, h), "pick": plus(-8.5 * 60, h), "pick_end": plus(-8 * 60, h),
                          "pack": plus(-7.6 * 60, h), "pack_end": plus(-7.2 * 60, h), "schedule": plus(-6 * 60, h),
                          "departure": plus(-190, h)}),
    ]
    for priority, stop, times in fixed:
        jobs.append(scenario(make_plan(next(seq), times["created"], products, whs, current, priority), stop, times))
    return jobs


def run(jobs, horizon: datetime):
    heap, counter, errors, steps = [], itertools.count(), [], 0
    for job in jobs:
        try:
            heapq.heappush(heap, (next(job), next(counter), job))
        except StopIteration:
            pass
    started = time.time()
    while heap:
        at, _, job = heapq.heappop(heap)
        if at > horizon:
            continue  # lo que aún no ocurre queda en su etapa actual
        clock.value = at
        try:
            following = job.send(None)
        except StopIteration:
            continue
        except SimError as error:
            errors.append(str(error))
            continue
        steps += 1
        if steps % 500 == 0:
            print(f"  … {steps} pasos simulados ({clock.value.astimezone(LIMA):%d/%m %H:%M}), {time.time() - started:.0f} s", flush=True)
        heapq.heappush(heap, (max(following, at), next(counter), job))
    return steps, errors


# ---------------------------------------------------------------- usuarios y limpieza

def ensure_users():
    stamp = datetime.now(UTC)
    for username, name, role in [*[(u, n, "USUARIO") for u, n in OPERATORS], (*SUPERVISOR, "SUPERVISOR"), (*DISPATCHER, "USUARIO")]:
        user = db.scalar(select(models.User).where(models.User.username == username))
        if user is None:
            user = models.User(username=username, display_name=name, job_title="Usuario de simulación", role=role,
                               password_hash=hash_password(secrets.token_urlsafe(24)), permissions_json="[]",
                               active=False, deleted_at=stamp, must_change_password=True)
            db.add(user)
            db.flush()
        USERS[username] = user
    db.commit()


def purge():
    """Retira solo lo simulado (RQ con centro de costo SIMULACION y usuarios sim.*)."""
    rq_ids = select(m.Rq.id).where(m.Rq.cost_center == MARK)
    picking_ids = select(m.RqPicking.id).where(m.RqPicking.rq_id.in_(rq_ids))
    packing_ids = select(m.RqPacking.id).where(m.RqPacking.rq_id.in_(rq_ids))
    package_ids = select(m.RqPackage.id).where(m.RqPackage.rq_id.in_(rq_ids))
    label_ids = select(m.RqLabel.id).where(m.RqLabel.package_id.in_(package_ids))
    delivery_ids = select(m.RqDelivery.id).where(m.RqDelivery.rq_id.in_(rq_ids))
    schedule_ids = list(db.scalars(select(m.RqScheduleItem.schedule_id).where(m.RqScheduleItem.rq_id.in_(rq_ids)).distinct()))
    schedule_numbers = list(db.scalars(select(m.RqSchedule.number).where(m.RqSchedule.id.in_(schedule_ids or [0]))))
    total = db.scalar(select(func.count()).select_from(m.Rq).where(m.Rq.cost_center == MARK)) or 0
    statements = [
        delete(m.RqDeliveryLine).where(m.RqDeliveryLine.delivery_id.in_(delivery_ids)),
        delete(m.RqDelivery).where(m.RqDelivery.rq_id.in_(rq_ids)),
        delete(m.RqPrint).where(m.RqPrint.label_id.in_(label_ids)),
        delete(m.RqLabel).where(m.RqLabel.package_id.in_(package_ids)),
        delete(m.RqPackageLine).where(m.RqPackageLine.package_id.in_(package_ids)),
        delete(m.RqEvidence).where(m.RqEvidence.rq_id.in_(rq_ids)),
        delete(m.RqScheduleItem).where(m.RqScheduleItem.rq_id.in_(rq_ids)),
        delete(m.RqPackage).where(m.RqPackage.rq_id.in_(rq_ids)),
        delete(m.RqSchedule).where(m.RqSchedule.id.in_(schedule_ids or [0])),
        delete(m.RqPause).where(or_((m.RqPause.stage == "PICKING") & m.RqPause.operation_id.in_(picking_ids),
                                    (m.RqPause.stage == "PACKING") & m.RqPause.operation_id.in_(packing_ids))),
        delete(m.RqPickingLocation).where(m.RqPickingLocation.picking_line_id.in_(
            select(m.RqPickingLine.id).where(m.RqPickingLine.picking_id.in_(picking_ids)))),
        delete(m.RqPickingLine).where(m.RqPickingLine.picking_id.in_(picking_ids)),
        delete(m.RqPending).where(m.RqPending.rq_id.in_(rq_ids)),
        delete(m.RqPacking).where(m.RqPacking.rq_id.in_(rq_ids)),
        delete(m.RqPicking).where(m.RqPicking.rq_id.in_(rq_ids)),
        delete(m.RqAlert).where(or_(m.RqAlert.rq_id.in_(rq_ids), m.RqAlert.entity.in_(schedule_numbers or ["-"]))),
        delete(m.RqIncident).where(m.RqIncident.rq_id.in_(rq_ids)),
        delete(m.RqEvent).where(m.RqEvent.rq_id.in_(rq_ids)),
        delete(m.RqDocument).where(m.RqDocument.rq_id.in_(rq_ids)),
        delete(m.RqLine).where(m.RqLine.rq_id.in_(rq_ids)),
    ]
    for statement in statements:
        db.execute(statement, execution_options={"synchronize_session": False})
    # MySQL no admite borrar de una tabla usando una subconsulta sobre la misma tabla: se resuelven los id primero.
    ids = list(db.scalars(select(m.Rq.id).where(m.Rq.cost_center == MARK)))
    if ids:
        db.execute(delete(m.Rq).where(m.Rq.id.in_(ids)), execution_options={"synchronize_session": False})
    db.execute(delete(models.User).where(models.User.username.like("sim.%"), models.User.job_title == "Usuario de simulación"),
               execution_options={"synchronize_session": False})
    db.commit()
    return total


# ---------------------------------------------------------------- principal

def main():
    global db
    parser = argparse.ArgumentParser(description="Datos de simulación del módulo RQ.")
    parser.add_argument("--dias", type=int, default=65, help="días de historia simulada (por defecto 65)")
    parser.add_argument("--volumen", type=float, default=7, help="RQ promedio por día operativo (por defecto 7)")
    parser.add_argument("--semilla", type=int, default=2026)
    parser.add_argument("--limpiar", action="store_true", help="solo retira los datos simulados")
    parser.add_argument("--reemplazar", action="store_true", help="retira la simulación anterior y genera otra")
    parser.add_argument("--confirmar", action="store_true", help="necesario para escribir en la base de datos")
    args = parser.parse_args()

    url = engine.url
    print(f"Base de datos: {url.get_backend_name()} · {url.host or ''}{':' + str(url.port) if url.port else ''} · {url.database}")
    db = SessionLocal()
    existing = db.scalar(select(func.count()).select_from(m.Rq).where(m.Rq.cost_center == MARK)) or 0
    real = db.scalar(select(func.count()).select_from(m.Rq).where(m.Rq.cost_center != MARK)) or 0
    print(f"RQ simulados existentes: {existing} · RQ reales: {real} (no se modifican)")
    if not args.confirmar:
        action = "retirar los datos simulados" if args.limpiar else f"simular {args.dias} días (~{args.volumen:g} RQ por día operativo)"
        print(f"Vista previa: se va a {action}. Agrega --confirmar para ejecutarlo.")
        return
    if args.limpiar or args.reemplazar:
        print(f"Retirados {purge()} RQ simulados y sus operaciones.")
        if args.limpiar:
            return
    elif existing:
        raise SystemExit("Ya hay datos simulados. Usa --reemplazar para regenerarlos o --limpiar para retirarlos.")

    rng.seed(args.semilla)
    install_clock()
    ensure_users()
    horizon = datetime.now(UTC).replace(microsecond=0)
    jobs = build(horizon, args.dias, args.volumen)
    print(f"Simulando {len(jobs)} RQ hasta {horizon.astimezone(LIMA):%d/%m/%Y %H:%M} (Lima)…", flush=True)
    steps, errors = run(jobs, horizon)
    clock.value = datetime.now(UTC)

    by_status = dict(db.execute(select(m.Rq.status, func.count()).where(m.Rq.cost_center == MARK).group_by(m.Rq.status)).all())
    print(f"\nListo: {steps} pasos simulados.")
    print("RQ por estado: " + ", ".join(f"{rq_common.STATUS_LABELS.get(k, k)} {v}" for k, v in sorted(
        by_status.items(), key=lambda kv: rq_common.STAGE_ORDER.index(kv[0]) if kv[0] in rq_common.STAGE_ORDER else 99)))
    counts = {
        "pickings": db.scalar(select(func.count()).select_from(m.RqPicking).where(m.RqPicking.rq_id.in_(select(m.Rq.id).where(m.Rq.cost_center == MARK)))),
        "bultos": db.scalar(select(func.count()).select_from(m.RqPackage).where(m.RqPackage.rq_id.in_(select(m.Rq.id).where(m.Rq.cost_center == MARK)))),
        "despachos": db.scalar(select(func.count()).select_from(m.RqScheduleItem).where(m.RqScheduleItem.rq_id.in_(select(m.Rq.id).where(m.Rq.cost_center == MARK)))),
        "pendientes": db.scalar(select(func.count()).select_from(m.RqPending).where(m.RqPending.rq_id.in_(select(m.Rq.id).where(m.Rq.cost_center == MARK)))),
        "incidencias": db.scalar(select(func.count()).select_from(m.RqIncident).where(m.RqIncident.rq_id.in_(select(m.Rq.id).where(m.Rq.cost_center == MARK)))),
    }
    print(" · ".join(f"{k} {v}" for k, v in counts.items()))
    if errors:
        print(f"\n{len(errors)} paso(s) rechazados por las validaciones del módulo (se omitieron):")
        for line in errors[:10]:
            print(f"  - {line}")
    db.close()


if __name__ == "__main__":
    main()
