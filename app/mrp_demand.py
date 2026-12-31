"""MRP · Historial de demanda y cálculos que se apoyan en él (consumo promedio, ABC, planificación)."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from functools import cached_property

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import models, rq_models
from . import mrp_models as m
from .mrp_core import EPS, LIMA, PRIORITY_RANK, RQ_OPEN, Params, as_utc, catalog, day_of, get_settings, key, params_map, places, r4, rate, round_up, stock, today, whole
from .mrp_requests import default_source, due_date, pending_of, reserved_by_line

PURCHASE_PIPE = ("PENDIENTE_DERIVACION", "DERIVADO", "EN_GESTION")
PURCHASE_ORDERED = ("OC_EMITIDA", "PENDIENTE_RECEPCION", "RECEPCION_PARCIAL")
TRANSFER_OPEN = ("SOLICITADA", "APROBADA", "EN_TRANSITO")


@dataclass(slots=True)
class Out:
    day: date
    code: str
    qty: float
    source_id: int | None
    dest: str
    real: bool  # True: consumo real en destino; False: despacho (consumo estimado)


class Demand:
    """Salidas históricas: atenciones del MRP + historial cargado + (opcional) entregas del módulo RQ."""

    def __init__(self, db: Session, settings=None):
        self.db, self.settings, self.today = db, settings or get_settings(db), today()
        self.whs, _ = places(db)
        self.default = default_source(db, self.settings, self.whs)
        self.rows: list[Out] = [
            Out(r.day, key(r.code), r.qty, r.source_warehouse_id or self.default, r.dest_name, r.kind == "CONSUMO")
            for r in db.execute(select(m.MrpHistory.day, m.MrpHistory.code, m.MrpHistory.qty, m.MrpHistory.source_warehouse_id, m.MrpHistory.dest_name, m.MrpHistory.kind))]
        V = m.MrpMovement
        self.rows += [Out(day_of(v.created_at), key(v.code), -v.qty, v.warehouse_id, v.dest_name, False) for v in db.execute(
            select(V.created_at, V.code, V.qty, V.warehouse_id, V.dest_name).where(V.kind.in_(("ATENCION", "DEVOLUCION")), V.reversed.is_(False)))]
        if self.settings["use_rq_history"]:
            D, L, Q = rq_models.RqDelivery, rq_models.RqLine, rq_models.Rq
            for r in db.execute(select(D.received_at, L.code, rq_models.RqDeliveryLine.received_qty, Q.origin_warehouse_id, Q.dest_warehouse_id).join(
                    D, D.id == rq_models.RqDeliveryLine.delivery_id).join(L, L.id == rq_models.RqDeliveryLine.rq_line_id).join(Q, Q.id == D.rq_id).where(
                    Q.id.not_in(select(m.MrpRqLink.rq_id)))):  # los enlazados ya están como ATENCION
                if r.received_qty > EPS:
                    dest = self.whs.get(r.dest_warehouse_id)
                    self.rows.append(Out(day_of(r.received_at), key(r.code), r.received_qty, r.origin_warehouse_id, dest.name if dest else "", False))
        self.first = min((r.day for r in self.rows), default=None)
        # Donde hay consumo real, los despachos al mismo destino no se suman: serían las mismas unidades dos veces.
        self._real = {(r.dest.upper(), r.code) for r in self.rows if r.real}

    def days(self, window: int | None = None) -> int | None:
        """Días con historial dentro del período; None si no alcanza para un promedio confiable."""
        if self.first is None:
            return None
        days = min(window or self.settings["analysis_days"], (self.today - self.first).days + 1)
        return days if days >= min(self.settings["min_history_days"], window or 10**6) else None

    def company(self, start: date | None = None, end: date | None = None):
        for r in self.rows:
            if (start is None or r.day >= start) and (end is None or r.day <= end) and (r.real or (r.dest.upper(), r.code) not in self._real):
                yield r

    def of_warehouse(self, warehouse_id: int | None, start: date | None = None, end: date | None = None):
        """Lo que sale de un almacén (despachos) más lo que él mismo consume. None = toda la empresa."""
        if warehouse_id is None:
            yield from self.company(start, end)
            return
        name = self.whs[warehouse_id].name.upper() if warehouse_id in self.whs else ""
        for r in self.rows:
            if (start is None or r.day >= start) and (end is None or r.day <= end) and (
                    r.dest.upper() == name if r.real else r.source_id == warehouse_id):
                yield r

    def window_start(self, window=None) -> date:
        return self.today - timedelta(days=(self.days(window) or 1) - 1)

    def totals(self, warehouse_id: int | None, window=None) -> dict[str, float]:
        out = defaultdict(float)
        for r in self.of_warehouse(warehouse_id, self.window_start(window)):
            out[r.code] += r.qty
        return out

    @cached_property
    def _daily(self):
        return {}

    def daily(self, warehouse_id: int | None, code: str) -> float | None:
        """Consumo promedio diario = consumo del período / días. None si no hay historial suficiente."""
        days = self.days()
        if days is None:
            return None
        if warehouse_id not in self._daily:
            self._daily[warehouse_id] = self.totals(warehouse_id)
        return self._daily[warehouse_id].get(key(code), 0.0) / days


def costs(db: Session, settings, items=None) -> dict[str, float]:
    """Costo unitario en soles por SKU. Las monedas sin tipo de cambio quedan en 0 (se informan aparte)."""
    out = {code: p.unit_cost * (rate(settings, p.currency) or 0) for code, p in catalog(db).items()}
    for (_, code), item in (items or {}).items():
        if item.unit_cost:
            out[code] = item.unit_cost * (rate(settings, item.currency) or 0)
    return out


def abc(consumption: dict[str, float], cost: dict[str, float], settings: dict) -> list[dict]:
    """Clasifica por valor de consumo acumulado. Sin consumo valorizado no hay clase."""
    values = sorted(((code, qty, qty * cost.get(code, 0)) for code, qty in consumption.items()), key=lambda r: -r[2])
    total = sum(v for *_, v in values if v > 0)
    out, running = [], 0.0
    for code, qty, value in values:
        if value <= 0 or total <= 0:
            continue
        before = 100 * running / total
        running += value
        out.append({"code": code, "qty": r4(qty), "value": round(value, 2), "share": round(100 * value / total, 3), "cumulative": round(100 * running / total, 2),
                    "abc": "A" if before < settings["abc_a"] - EPS else "B" if before < settings["abc_b"] - EPS else "C"})
    return out


# ------------------------------------------------------------------ planificación

def open_demand(db: Session, settings, whs, exclude_reserved=True) -> dict[tuple[int | None, str], list[dict]]:
    """Demanda aprobada pendiente por (almacén que atiende, SKU), con el detalle de cada RQ."""
    held, fallback = reserved_by_line(db), default_source(db, settings, whs)
    out = defaultdict(list)
    for line, rq in db.execute(select(m.MrpRequestLine, m.MrpRequest).join(m.MrpRequest, m.MrpRequest.id == m.MrpRequestLine.request_id).where(m.MrpRequest.status.in_(RQ_OPEN))):
        pending = pending_of(line)
        if pending <= EPS:
            continue
        reserved = held.get(line.id, 0.0)
        out[rq.source_warehouse_id or fallback, key(line.code)].append({
            "line_id": line.id, "rq_id": rq.id, "rq": rq.number, "dest": rq.dest_name, "priority": rq.priority, "due": due_date(rq, settings),
            "approved": line.approved_qty, "pending": pending, "reserved": reserved, "free": max(0.0, r4(pending - reserved)),
            "line": line.line, "description": line.description, "unit": line.unit, "cost": line.unit_cost, "family": line.family})
    return out


def coverage_class(settings, line: str, days: float | None) -> str | None:
    if days is None:
        return None
    critical, warning, high = (settings["coverage_by_line"] or {}).get(line) or (settings["coverage_critical"], settings["coverage_warning"], settings["coverage_high"])
    return "CRITICO" if days <= critical else "PREVENTIVO" if days <= warning else "ALTA" if days > high else "ADECUADO"


class Planner:
    """Fotografía completa para planificar: existencias, demanda, consumo, compras y transferencias en curso."""

    def __init__(self, db: Session, codes=None):
        self.db, self.settings, self.today = db, get_settings(db), today()
        self.whs, _ = places(db)
        self.items = stock(db, codes)
        self.demand = open_demand(db, self.settings, self.whs)
        self.history = Demand(db, self.settings)
        self.params = Params(params_map(db), self.settings)
        self.cost = costs(db, self.settings, self.items)
        self.incoming = defaultdict(list)       # (almacén, SKU) → [{qty, eta, kind, ref}]
        self.outgoing = defaultdict(float)      # transferencias solicitadas que aún no reservan
        P, T, TL = m.MrpPurchase, m.MrpTransfer, m.MrpTransferLine
        for p in db.scalars(select(P).where(P.status.in_(PURCHASE_PIPE + PURCHASE_ORDERED))):
            ordered = p.status in PURCHASE_ORDERED
            qty = (p.purchased_qty if ordered else p.qty) - p.received_qty
            if qty > EPS:
                self.incoming[p.warehouse_id, key(p.code)].append({"qty": r4(qty), "eta": p.eta, "kind": "OC" if ordered else "COMPRA", "ref": p.po_number or p.number})
        for t, line in db.execute(select(T, TL).join(TL, TL.transfer_id == T.id).where(T.status.in_(TRANSFER_OPEN))):
            self.incoming[t.to_warehouse_id, key(line.code)].append({"qty": line.qty, "eta": t.eta, "kind": "TRANSITO" if t.status == "EN_TRANSITO" else "TRANSFERENCIA", "ref": t.number})
            if t.status == "SOLICITADA":
                self.outgoing[t.from_warehouse_id, key(line.code)] += line.qty

    @cached_property
    def abc_of(self) -> dict[str, str]:
        return {r["code"]: r["abc"] for r in abc(self.history.totals(None), self.cost, self.settings)} if self.history.days() else {}

    @cached_property
    def stocked(self) -> dict[str, list[int]]:
        out = defaultdict(list)
        for warehouse_id, code in self.items:
            out[code].append(warehouse_id)
        return out

    def levels(self, warehouse_id, code) -> dict:
        """Parámetros efectivos. Los que no fueron configurados se estiman con el consumo, si hay historial."""
        daily = self.history.daily(warehouse_id, code)
        lead = float(self.params.get(code, warehouse_id, "lead_time_days"))
        safety, reorder = self.params.get(code, warehouse_id, "safety_stock"), self.params.get(code, warehouse_id, "reorder_point")
        if safety is None and daily is not None:
            safety = daily * self.settings["safety_days"]
        if reorder is None and daily is not None:
            reorder = daily * lead + (safety or 0)
        return {"daily": daily, "lead": lead, "review": float(self.params.get(code, warehouse_id, "review_days")), "safety": r4(safety or 0), "reorder": None if reorder is None else r4(reorder),
                "min": self.params.get(code, warehouse_id, "stock_min"), "max": self.params.get(code, warehouse_id, "stock_max")}

    def transferable(self, warehouse_id, code, credit=0.0) -> float:
        """Excedente real de un almacén: no toca su demanda, sus reservas, su stock de seguridad ni su punto de reposición."""
        item = self.items.get((warehouse_id, code))
        if item is None:
            return 0.0
        own = sum(d["free"] for d in self.demand.get((warehouse_id, code), ()))
        lv = self.levels(warehouse_id, code)
        keep = max(lv["safety"], lv["reorder"] or 0, lv["min"] or 0)
        spare = item.available(self.today) - own - keep - self.outgoing.get((warehouse_id, code), 0) + credit
        return max(0.0, float(int(spare + EPS)) if whole(item.unit) else r4(spare))

    def row(self, warehouse_id, code) -> dict:
        item, demand, lv = self.items.get((warehouse_id, code)), self.demand.get((warehouse_id, code), []), self.levels(warehouse_id, code)
        sample = demand[0] if demand else None
        unit = item.unit if item else sample["unit"]
        line = (item.line if item else "") or (sample["line"] if sample else "")
        available = item.available(self.today) if item else 0.0
        usable = max(0.0, available)
        pending, reserved, free = (r4(sum(d[k] for d in demand)) for k in ("pending", "reserved", "free"))
        deficit = max(0.0, r4(free - usable))
        others = [{"warehouse_id": w, "warehouse": self.whs[w].name, "available": max(0.0, self.items[w, code].available(self.today)), "transferable": self.transferable(w, code)}
                  for w in self.stocked.get(code, ()) if w != warehouse_id]
        origins = sorted((o for o in others if o["transferable"] > EPS), key=lambda o: -o["transferable"])
        transferable = r4(sum(o["transferable"] for o in origins))
        horizon = self.today + timedelta(days=lv["lead"] + lv["review"])
        need_date = min((d["due"] for d in demand if d["free"] > EPS), default=None)
        incoming = self.incoming.get((warehouse_id, code), [])
        on_way = r4(sum(i["qty"] for i in incoming if i["kind"] in ("OC", "TRANSITO")))
        in_process = r4(sum(i["qty"] for i in incoming if i["kind"] not in ("OC", "TRANSITO")))
        timely = r4(sum(i["qty"] for i in incoming if i["eta"] is None or i["eta"] <= horizon))
        daily = lv["daily"]
        # Los RQ pendientes ya son parte de la demanda proyectada: solo se suma lo que la excede.
        future = max(0.0, (daily or 0) * (lv["lead"] + lv["review"]) - free)
        total = max(0.0, r4(free + future + lv["safety"] - usable - timely))
        net = max(0.0, r4(total - transferable))
        position = usable + timely - free
        floor = max(lv["reorder"] or 0, lv["min"] or 0)
        low = floor > EPS and position <= floor + EPS
        coverage = None if not daily else round(usable / daily, 1)
        gap = max(0.0, r4(deficit - timely))
        # Primero se redistribuye: lo que otro almacén puede ceder para cubrir el faltante o, si toca reponer, la necesidad completa.
        move = min(round_up(max(gap, total if low else 0.0), unit), transferable)
        suggested = 0.0
        if gap - move > EPS or low:
            suggested = max(round_up(max(0.0, total - move), unit), round_up(max(0.0, gap - move), unit))
            if lv["max"] is not None:  # no comprar por encima del máximo, salvo lo que la demanda actual exige
                suggested = max(round_up(max(0.0, gap - move), unit), min(suggested, max(0.0, float(int(lv["max"] - position - move)) if whole(unit) else r4(lv["max"] - position - move))))
        excess = (lv["max"] is not None and available > lv["max"] + EPS) or (coverage is not None and coverage_class(self.settings, line, coverage) == "ALTA")
        if deficit > EPS:
            action = "ESPERAR" if gap <= EPS else "TRANSFERIR" if move >= gap - EPS else "COMPRAR"
        elif free > EPS:
            action = "ATENDER"
        elif low and suggested + move > EPS:
            action = "REPONER" if suggested > EPS else "TRANSFERIR"
        elif excess:
            action = "SOBRESTOCK"
        else:
            action = ""
        level = self.params.get(code, warehouse_id, "criticality") or ""
        priority = min((d["priority"] for d in demand), key=lambda p: PRIORITY_RANK.get(p, 9), default="ALTA" if level == "ALTA" and action == "REPONER" else "NORMAL")
        return {
            "id": f"{warehouse_id or 0}|{code}", "warehouse_id": warehouse_id, "warehouse": self.whs[warehouse_id].name if warehouse_id in self.whs else "Sin asignar",
            "code": code, "description": item.description if item else sample["description"], "line": line, "family": sample["family"] if sample else "", "unit": unit,
            "abc": self.abc_of.get(code, ""), "criticality": level, "rq_count": len({d["rq_id"] for d in demand}), "demand": r4(sum(d["approved"] for d in demand)), "pending": pending,
            "reserved": reserved, "unreserved": free, "available": available, "others": r4(sum(o["available"] for o in others)), "transferable": transferable, "transit": on_way,
            "in_process": in_process, "missing": deficit, "daily": None if daily is None else round(daily, 3), "monthly": None if daily is None else round(daily * 30, 2),
            "coverage": coverage, "coverage_class": coverage_class(self.settings, line, coverage), "safety": lv["safety"], "reorder": lv["reorder"], "lead": lv["lead"], "stock_max": lv["max"],
            "net": net, "transfer_qty": r4(move), "suggested": r4(suggested), "suggested_value": round(suggested * self.cost.get(code, 0), 2),
            "need_date": need_date.isoformat() if need_date else None,
            "depletion": (self.today + timedelta(days=int(min(coverage, 3650)))).isoformat() if coverage is not None else None,
            "priority": priority, "action": action, "origins": origins,
            "requests": [{"rq": d["rq"], "rq_id": d["rq_id"], "line_id": d["line_id"], "dest": d["dest"], "pending": d["pending"], "reserved": d["reserved"], "priority": d["priority"], "due": d["due"].isoformat()} for d in demand],
            "incoming": [{**i, "eta": i["eta"].isoformat() if i["eta"] else None} for i in incoming],
        }

    def rows(self) -> list[dict]:
        """Todo SKU con demanda pendiente o con una acción por tomar."""
        wanted = set(self.demand)
        if self.history.days():
            wanted |= set(self.items)
        else:  # sin historial solo hay algo que decir de los SKU con niveles configurados
            tuned = {code for code, _ in self.params.rows}
            wanted |= {k for k in self.items if k[1] in tuned}
        out = [self.row(*k) for k in wanted]
        rank = {"COMPRAR": 0, "TRANSFERIR": 1, "ESPERAR": 2, "REPONER": 3, "ATENDER": 4, "SOBRESTOCK": 5}
        return sorted((r for r in out if r["action"] or r["pending"] > EPS), key=lambda r: (rank.get(r["action"], 9), PRIORITY_RANK.get(r["priority"], 9), r["need_date"] or "9", r["code"]))
