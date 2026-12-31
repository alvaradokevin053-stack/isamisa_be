"""MRP · ABC, rotación, cobertura, pronóstico, alertas y dashboard."""
from collections import Counter, defaultdict
from datetime import date, timedelta
import math

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import models
from . import mrp_models as m
from .database import get_db
from .mrp_core import EPS, Params, allow, as_utc, catalog, current_bases, day_of, get_settings, iso, key, now, params_map, places, r4, rate, round_up, stock, to_utc, today
from .mrp_demand import PURCHASE_ORDERED, Demand, Planner, abc, costs, coverage_class
from .mrp_requests import request_rows

router = APIRouter(prefix="/api/mrp")
MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def month_start(day: date, back=0) -> date:
    index = day.year * 12 + day.month - 1 - back
    return date(index // 12, index % 12 + 1, 1)


def month_label(day: date) -> str:
    return f"{MONTHS[day.month - 1]} {day.year % 100:02d}"


def pct(a, b):
    return None if not b else round(100 * a / b, 1)


class Scope:
    """Filtro común (almacén que atiende, línea, familia, SKU) aplicado sobre el maestro."""

    def __init__(self, db, warehouse_id=None, line="", family="", code=""):
        self.warehouse_id, self.line, self.family, self.code = warehouse_id, line, family, key(code)
        self.products = catalog(db)

    def has(self, code) -> bool:
        if self.code and code != self.code:
            return False
        if not self.line and not self.family:
            return True
        p = self.products.get(code)
        return p is not None and (not self.line or p.family == self.line) and (not self.family or p.category == self.family)

    def info(self, code):
        p = self.products.get(code)
        return {"code": code, "description": p.description if p else "", "line": p.family if p else "", "family": p.category if p else "", "unit": p.unit if p else ""}


# ------------------------------------------------------------------ ABC

@router.get("/abc")
def abc_view(request: Request, warehouse_id: int | None = None, line: str = "", family: str = "", days: int | None = None, dest: str = "", db: Session = Depends(get_db)):
    allow(request, db, "VER")
    settings, scope = get_settings(db), Scope(db, warehouse_id, line, family)
    demand = Demand(db, settings)
    window = max(7, min(days or settings["analysis_days"], 1095))
    span = demand.days(window)
    out = {"days": span, "first": demand.first.isoformat() if demand.first else None, "min_days": settings["min_history_days"], "limits": [settings["abc_a"], settings["abc_b"]],
           "rows": [], "classes": [], "evolution": [], "warehouses": [], "without_cost": 0, "dests": sorted({r.dest for r in demand.rows if r.dest})}
    if span is None:
        return out
    items = stock(db)
    cost, params = costs(db, settings, items), Params(params_map(db), settings)

    def usage(start, end=None):
        total = defaultdict(float)
        for r in demand.of_warehouse(warehouse_id, start, end):
            if scope.has(r.code) and (not dest or r.dest == dest):
                total[r.code] += r.qty
        return total

    used = usage(demand.window_start(window))
    rows = abc(used, cost, settings)
    for r in rows:
        r.update(scope.info(r["code"]), criticality=params.get(r["code"], warehouse_id or 0, "criticality") or "",
                 stock_value=round(sum(i.total("registered") * cost.get(r["code"], 0) for (w, c), i in items.items() if c == r["code"] and (not warehouse_id or w == warehouse_id)), 2) if len(rows) <= 400 else None)
    if len(rows) > 400:
        value = defaultdict(float)
        for (w, c), i in items.items():
            if not warehouse_id or w == warehouse_id:
                value[c] += i.total("registered") * cost.get(c, 0)
        for r in rows:
            r["stock_value"] = round(value[r["code"]], 2)
    total = sum(r["value"] for r in rows)
    out["rows"], out["without_cost"] = rows, sum(1 for c, q in used.items() if q > 0 and not cost.get(c))
    out["classes"] = [{"abc": k, "skus": sum(r["abc"] == k for r in rows), "value": round(sum(r["value"] for r in rows if r["abc"] == k), 2),
                       "share": pct(sum(r["value"] for r in rows if r["abc"] == k), total), "stock_value": round(sum(r["stock_value"] or 0 for r in rows if r["abc"] == k), 2)} for k in "ABC"]
    for back in range(11, -1, -1):
        start = month_start(today(), back)
        end = min(today(), month_start(today(), back - 1) - timedelta(days=1)) if back else today()
        if end < demand.first:
            continue
        month = abc(usage(start, end), cost, settings)
        if month:
            out["evolution"].append({"month": month_label(start), **{k: sum(r["abc"] == k for r in month) for k in "ABC"}, "value": round(sum(r["value"] for r in month), 2)})
    for w in demand.whs.values():
        if w.active:
            own = defaultdict(float)
            for r in demand.of_warehouse(w.id, demand.window_start(window)):
                if scope.has(r.code):
                    own[r.code] += r.qty
            count = Counter(r["abc"] for r in abc(own, cost, settings))
            if count:
                out["warehouses"].append({"warehouse": w.name, **{k: count[k] for k in "ABC"}})
    return out


# ------------------------------------------------------------------ rotación y cobertura

def inventory_points(db: Session, start: date) -> dict:
    """Existencias por SKU en cada base cargada dentro del período, para el inventario promedio."""
    B, L = models.StockImport, models.StockLine
    points = defaultdict(list)
    current = {b.id for b, _ in current_bases(db)}
    for warehouse_id, code, qty in db.execute(select(B.warehouse_id, L.code, func.sum(L.quantity)).join(L, L.stock_import_id == B.id).where(
            B.deleted_at.is_(None), B.imported_at >= to_utc(start), B.id.not_in(current or {0}), L.deleted_at.is_(None)).group_by(B.id, B.warehouse_id, L.code)):
        points[warehouse_id, key(code)].append(max(0.0, qty))
    return points


def rotation_rows(db: Session, demand: Demand, scope: Scope, planner: Planner | None = None) -> list[dict]:
    settings, day = demand.settings, today()
    span = demand.days()
    planner = planner or Planner(db)
    points = inventory_points(db, demand.window_start()) if span else {}
    start = demand.window_start() if span else day
    sent = defaultdict(lambda: defaultdict(float))
    last = {}
    for r in (demand.of_warehouse(scope.warehouse_id) if scope.warehouse_id else demand.company()):
        if scope.has(r.code):
            last[r.code] = max(last.get(r.code, r.day), r.day)
            if r.day >= start:
                sent[r.code][r.day] += r.qty
    onhand = defaultdict(lambda: [0.0, 0.0, []])
    for (w, code), item in planner.items.items():
        if scope.has(code) and (not scope.warehouse_id or w == scope.warehouse_id):
            slot = onhand[code]
            slot[0] += item.total("registered")
            slot[1] += item.available(day)
            slot[2].append(points.get((w, code), []))
    rows = []
    for code in set(onhand) | set(sent):
        registered, available, history = onhand.get(code, (0.0, 0.0, []))
        moves = sent.get(code, {})
        if registered <= EPS and not moves:
            continue
        used = sum(moves.values())
        info = scope.info(code)
        levels = planner.levels(scope.warehouse_id, code)
        daily = None if span is None else used / span
        # Con una sola foto de inventario la rotación es una estimación; se marca como tal.
        previous = [sum(p[i] if i < len(p) else 0 for p in history) for i in range(max(map(len, history), default=0))]
        average = (max(0.0, registered) + sum(previous)) / (1 + len(previous))
        turns = None if not daily or average <= EPS else used / average * 365 / span
        idle = (day - last[code]).days if code in last else None
        if span is None:
            rotation = None
        elif (idle is None and span >= settings["idle_days"]) or (idle is not None and idle >= settings["idle_days"]):
            rotation = "SIN_MOVIMIENTO"
        elif idle is None:
            rotation = None
        else:
            rotation = None if turns is None else "ALTA" if turns >= settings["rotation_high"] else "MEDIA" if turns >= settings["rotation_medium"] else "BAJA"
        days = sorted(moves)
        gap = (days[-1] - days[0]).days / (len(days) - 1) if len(days) > 1 else None
        coverage = max(0.0, available) / daily if daily else None
        reorder = levels["reorder"]
        cost = planner.cost.get(code, 0)
        rows.append({**info, "registered": r4(registered), "available": r4(available), "value": round(registered * cost, 2), "used": r4(used), "used_value": round(used * cost, 2),
                     "daily": None if daily is None else round(daily, 3), "weekly": None if daily is None else round(daily * 7, 2), "monthly": None if daily is None else round(daily * 30, 2),
                     "turns": None if turns is None else round(turns, 2), "turns_estimated": not previous, "rotation": rotation, "dispatches": len(days),
                     "avg_dispatch": round(used / len(days), 2) if days else None, "gap": None if gap is None else round(gap, 1), "coverage": None if coverage is None else round(coverage, 1),
                     "coverage_class": coverage_class(settings, info["line"], coverage), "idle": idle, "last": last[code].isoformat() if code in last else None,
                     "depletion": (day + timedelta(days=int(min(coverage, 3650)))).isoformat() if coverage is not None else None,
                     "next_supply": (day + timedelta(days=int(min(3650, max(0.0, (max(0.0, available) - (reorder or 0)) / daily))))).isoformat() if daily else None})
    return rows


def supply_rows(demand: Demand, scope: Scope) -> list[dict]:
    """Cada cuánto se abastece a cada destino y para cuántos días le alcanza lo que se le envía."""
    window = max(demand.settings["analysis_days"], 180)
    start, day = today() - timedelta(days=window), today()
    sent, real = defaultdict(lambda: defaultdict(float)), defaultdict(float)
    real_days = {}
    for r in demand.rows:
        if r.day < start or not r.dest or not scope.has(r.code):
            continue
        if r.real:
            real[r.dest, r.code] += r.qty
            real_days[r.dest] = min(real_days.get(r.dest, r.day), r.day)
        elif not scope.warehouse_id or r.source_id == scope.warehouse_id:
            sent[r.dest, r.code][r.day] += r.qty
    rows = []
    for (dest, code), moves in sent.items():
        days = sorted(moves)
        gap = (days[-1] - days[0]).days / (len(days) - 1) if len(days) > 1 else None
        if real.get((dest, code)):
            daily, estimated = real[dest, code] / max(1, (day - real_days[dest]).days + 1), False
        elif gap:  # lo despachado hasta antes del último envío se consumió en ese tiempo
            daily, estimated = sum(moves[d] for d in days[:-1]) / (days[-1] - days[0]).days, True
        else:
            daily, estimated = None, True
        cover = moves[days[-1]] / daily if daily else None
        risk = None if cover is None or gap is None else round(gap - cover, 1)
        rows.append({**scope.info(code), "id": f"{dest}|{code}", "dest": dest, "dispatches": len(days), "avg_dispatch": round(sum(moves.values()) / len(days), 2), "last_qty": r4(moves[days[-1]]),
                     "last": days[-1].isoformat(), "gap": None if gap is None else round(gap, 1), "daily": None if daily is None else round(daily, 3), "estimated": estimated,
                     "cover": None if cover is None else round(cover, 1), "risk_days": risk, "status": None if risk is None else "RIESGO" if risk > 0.5 else "CUBIERTO",
                     "runs_out": (days[-1] + timedelta(days=int(min(cover, 3650)))).isoformat() if cover is not None else None})
    return sorted(rows, key=lambda r: -(r["risk_days"] if r["risk_days"] is not None else -1e9))


@router.get("/rotation")
def rotation_view(request: Request, warehouse_id: int | None = None, line: str = "", family: str = "", db: Session = Depends(get_db)):
    allow(request, db, "VER")
    demand, scope = Demand(db), Scope(db, warehouse_id, line, family)
    return {"days": demand.days(), "first": demand.first.isoformat() if demand.first else None, "min_days": demand.settings["min_history_days"],
            "rows": rotation_rows(db, demand, scope), "supply": supply_rows(demand, scope)}


# ------------------------------------------------------------------ pronóstico

def bucket(day: date, grain: str) -> date:
    return day - timedelta(days=day.weekday()) if grain == "week" else day.replace(day=1)


def following(start: date, grain: str) -> date:
    return start + timedelta(days=7) if grain == "week" else month_start(start, -1)


def build_series(moves: dict[date, float], first: date, grain: str, last_day: date):
    """Períodos completos desde que hay historial (los vacíos cuentan como cero). El período en curso no entra."""
    start = bucket(first, grain)
    if start < first:
        start = following(start, grain)
    totals = defaultdict(float)
    for day, qty in moves.items():
        totals[bucket(day, grain)] += qty
    out = []
    while following(start, grain) <= last_day:
        out.append((start, r4(totals.get(start, 0))))
        start = following(start, grain)
    return out


def moving(values, window, horizon):
    mean = sum(values[-window:]) / min(window, len(values))
    return [mean] * horizon


def weighted(values, window, horizon):
    tail = values[-window:]
    return [sum(v * (i + 1) for i, v in enumerate(tail)) / sum(range(1, len(tail) + 1))] * horizon


def smoothing(values, alpha, horizon):
    level = values[0]
    for v in values[1:]:
        level = alpha * v + (1 - alpha) * level
    return [level] * horizon


def trending(values, alpha, horizon):
    level, slope = values[0], values[1] - values[0] if len(values) > 1 else 0
    for v in values[1:]:
        before = level
        level = alpha * v + (1 - alpha) * (level + slope)
        slope = alpha * (level - before) + (1 - alpha) * slope
    return [max(0.0, level + slope * (i + 1)) for i in range(horizon)]


METHODS = {"PROMEDIO_MOVIL": "Promedio móvil", "PROMEDIO_PONDERADO": "Promedio ponderado", "SUAVIZACION": "Suavización exponencial", "TENDENCIA": "Tendencia histórica"}
MIN_PERIODS = 4


def predict(values, settings, horizon):
    """Prueba cada método prediciendo períodos ya conocidos y usa el que menos se equivocó."""
    if len(values) < MIN_PERIODS:
        return None
    window, alpha = settings["forecast_window"], settings["forecast_alpha"]
    run = {"PROMEDIO_MOVIL": lambda v, h: moving(v, window, h), "PROMEDIO_PONDERADO": lambda v, h: weighted(v, window, h),
           "SUAVIZACION": lambda v, h: smoothing(v, alpha, h), "TENDENCIA": lambda v, h: trending(v, alpha, h)}
    first = max(2, len(values) - 6)
    scores = {}
    for name, method in run.items():
        guesses = [method(values[:i], 1)[0] for i in range(first, len(values))]
        actual = values[first:]
        errors = [g - a for g, a in zip(guesses, actual)]
        mae = sum(map(abs, errors)) / len(errors)
        scores[name] = {"mae": mae, "wape": pct(sum(map(abs, errors)), sum(actual)), "bias": pct(sum(errors), sum(actual)), "fitted": guesses}
    best = min(scores, key=lambda n: scores[n]["mae"])
    half = len(values) // 2
    old, new = sum(values[:half]) / half, sum(values[-half:]) / half
    trend = pct(new - old, old)
    return {"method": best, "label": METHODS[best], "forecast": [r4(v) for v in run[best](values, horizon)], "tests": len(values) - first, "first_test": first,
            **{k: scores[best][k] for k in ("wape", "bias", "fitted")}, "mae": round(scores[best]["mae"], 2), "trend": trend,
            "direction": None if trend is None else "CRECE" if trend > 10 else "DISMINUYE" if trend < -10 else "ESTABLE",
            "comparison": [{"method": METHODS[n], "mae": round(s["mae"], 2), "wape": s["wape"], "best": n == best} for n, s in scores.items()]}


def seasonality(series):
    """Índice por mes. Exige dos años completos: con menos no se distingue estacionalidad de casualidad."""
    if len(series) < 24:
        return None
    by_month = defaultdict(list)
    for start, qty in series[-(len(series) // 12 * 12):]:
        by_month[start.month].append(qty)
    average = sum(map(sum, by_month.values())) / sum(map(len, by_month.values()))
    if average <= 0:
        return None
    index = {month: sum(v) / len(v) / average for month, v in by_month.items()}
    return {"seasonal": max(index.values()) >= 1.5 and min(index.values()) <= 0.75, "months": [{"month": MONTHS[k - 1], "index": round(index[k], 2)} for k in sorted(index)]}


def usage_by_day(demand: Demand, scope: Scope, dest=""):
    out = defaultdict(lambda: defaultdict(float))
    for r in demand.of_warehouse(scope.warehouse_id):
        if scope.has(r.code) and (not dest or r.dest == dest):
            out[r.code][r.day] += r.qty
    return out


def outlook(planner: Planner, scope: Scope, code: str, per_day: float | None):
    """Agotamiento y reposición con la demanda pronosticada (no con el promedio pasado)."""
    items = [i for (w, c), i in planner.items.items() if c == code and (not scope.warehouse_id or w == scope.warehouse_id)]
    available = max(0.0, sum(i.available(planner.today) for i in items))
    levels = planner.levels(scope.warehouse_id, code)
    coming = sum(i["qty"] for (w, c), rows in planner.incoming.items() if c == code and (not scope.warehouse_id or w == scope.warehouse_id) for i in rows if i["kind"] in ("OC", "COMPRA") or scope.warehouse_id)
    pending = sum(d["free"] for (w, c), rows in planner.demand.items() if c == code and (not scope.warehouse_id or w == scope.warehouse_id) for d in rows)
    if not per_day:
        return {"available": r4(available), "coming": r4(coming), "coverage": None, "depletion": None, "suggested": None, "alert": False, "lead": levels["lead"]}
    coverage = available / per_day
    need = max(per_day * (levels["lead"] + levels["review"]), pending) + levels["safety"] - available - coming
    unit = items[0].unit if items else scope.info(code)["unit"]
    return {"available": r4(available), "coming": r4(coming), "coverage": round(coverage, 1), "depletion": (planner.today + timedelta(days=int(min(coverage, 3650)))).isoformat(),
            "suggested": round_up(need, unit) if need > EPS else 0.0, "alert": (available + coming) / per_day <= levels["lead"], "lead": levels["lead"]}


@router.get("/forecast")
def forecast_list(request: Request, grain: str = "month", warehouse_id: int | None = None, line: str = "", family: str = "", db: Session = Depends(get_db)):
    allow(request, db, "VER")
    grain = "week" if grain == "week" else "month"
    demand, scope, planner = Demand(db), Scope(db, warehouse_id, line, family), Planner(db)
    rows, short, periods = [], 0, 0
    if demand.first:
        for code, moves in usage_by_day(demand, scope).items():
            series = build_series(moves, demand.first, grain, today())
            periods = max(periods, len(series))
            values = [q for _, q in series]
            result = predict(values, demand.settings, 3) if any(values) else None
            if result is None:
                short += 1
                continue
            season = seasonality(series) if grain == "month" else None
            rows.append({**scope.info(code), "last": values[-1], "next": result["forecast"][0], "next3": r4(sum(result["forecast"])), "method": result["label"], "wape": result["wape"], "bias": result["bias"],
                         "trend": result["trend"], "direction": result["direction"], "seasonal": None if season is None else season["seasonal"], "value": round(result["forecast"][0] * planner.cost.get(code, 0), 2),
                         **outlook(planner, scope, code, result["forecast"][0] / (7 if grain == "week" else 30.4))})
    return {"grain": grain, "periods": periods, "min_periods": MIN_PERIODS, "insufficient": short, "rows": sorted(rows, key=lambda r: (not r["alert"], -r["value"]))}


@router.get("/forecast/{code}")
def forecast_detail(code: str, request: Request, warehouse_id: int | None = None, dest: str = "", db: Session = Depends(get_db)):
    allow(request, db, "VER")
    demand, scope, planner = Demand(db), Scope(db, warehouse_id, code=code), Planner(db, [code])
    code = scope.code
    if code not in scope.products:
        raise HTTPException(404, "El SKU no está en el maestro de productos.")
    moves = usage_by_day(demand, scope, dest).get(code, {})
    out = {**scope.info(code), "min_periods": MIN_PERIODS, "grains": {}, "dests": sorted({r.dest for r in demand.rows if r.code == code and r.dest})}
    monthly = None
    for grain, horizon in (("week", 8), ("month", 6)):
        series = build_series(moves, demand.first, grain, today()) if demand.first else []
        result = predict([q for _, q in series], demand.settings, horizon) if moves else None
        if grain == "month":
            monthly = result
        labels, cursor = [], following(series[-1][0], grain) if series else bucket(today(), grain)
        for _ in range(horizon):
            labels.append(cursor.isoformat() if grain == "week" else month_label(cursor))
            cursor = following(cursor, grain)
        out["grains"][grain] = {"periods": len(series), "actual": [{"label": s.isoformat() if grain == "week" else month_label(s), "qty": q} for s, q in series],
                                "future": labels, "result": result, "season": seasonality(series) if grain == "month" else None}
    weekly = out["grains"]["week"]["result"]
    per_day = monthly["forecast"][0] / 30.4 if monthly else weekly["forecast"][0] / 7 if weekly else None
    out["quarter"] = r4(sum(monthly["forecast"][:3])) if monthly else None
    out["per_day"] = None if per_day is None else round(per_day, 3)
    out["outlook"] = outlook(planner, scope, code, per_day)
    return out


class SimulationIn(BaseModel):
    available: float = Field(ge=0)
    daily: float = Field(gt=0)
    demand_change: float = Field(default=0, ge=-100, le=1000)
    order_qty: float = Field(default=0, ge=0)
    arrival_days: int = Field(default=0, ge=0, le=365)
    days: int = Field(default=90, ge=7, le=365)
    safety: float = Field(default=0, ge=0)


@router.post("/simulate")
def simulate(payload: SimulationIn, request: Request, db: Session = Depends(get_db)):
    """Proyección día a día. Solo calcula: no registra compras ni movimientos."""
    allow(request, db, "VER")
    daily, balance, series, stockout, lost = payload.daily * (1 + payload.demand_change / 100), payload.available, [], None, 0.0
    for n in range(payload.days + 1):
        if n:
            lost += max(0.0, daily - balance)
            balance = max(0.0, balance - daily)
        if n == payload.arrival_days and payload.order_qty:
            balance += payload.order_qty
        if balance <= EPS and stockout is None and daily > 0:
            stockout = n
        series.append({"day": (today() + timedelta(days=n)).isoformat(), "stock": r4(balance)})
    return {"series": series, "stockout": (today() + timedelta(days=stockout)).isoformat() if stockout is not None else None, "stockout_days": stockout, "unserved": r4(lost),
            "below_safety": next((s["day"] for s in series if s["stock"] < payload.safety), None), "daily": round(daily, 3)}


# ------------------------------------------------------------------ alertas

def build_alerts(db: Session, planner: Planner | None = None) -> list[dict]:
    settings, day, out = get_settings(db), today(), []
    on, (whs, _) = settings["alerts"], places(db)
    planner = planner or Planner(db)

    def add(kind, level, title, detail, tab, code="", ref=""):
        out.append({"kind": kind, "level": level, "title": title, "detail": detail, "tab": tab, "code": code, "ref": ref})

    if on["overdue"]:
        for rq in db.scalars(select(m.MrpRequest).where(m.MrpRequest.status.in_(("PENDIENTE", "APROBADO", "EN_PROCESAMIENTO", "PARCIAL")))):
            due = rq.required_date or rq.issue_date + timedelta(days=settings["attention_days"])
            if due < day:
                add("overdue", "ALTA", f"{rq.number} fuera de tiempo", f"Venció hace {(day - due).days} día(s) · {rq.dest_name}", "requests" if rq.status == "PENDIENTE" else "process", ref=rq.number)
    for (w, code), item in planner.items.items():
        available = item.available(day)
        if on["negative"] and (item.total("registered") < -EPS or (available < -EPS and item.total("reserved") > EPS)):
            add("negative", "ALTA" if item.total("reserved") > EPS else "MEDIA", f"{code}: stock {'negativo' if item.total('registered') < 0 else 'comprometido de más'}",
                f"Registrado {item.total('registered'):g}, disponible {available:g} {item.unit} · {whs[w].name}", "stock", code)
        if on["expiry"]:
            for lot in item.lots.values():
                if lot.expiry and lot.registered > EPS and (lot.expiry - day).days <= settings["expiry_alert_days"]:
                    left = (lot.expiry - day).days
                    add("expiry", "ALTA" if left <= 15 else "MEDIA", f"{code}: lote {lot.lot} {'vencido' if left < 0 else f'vence en {left} día(s)'}", f"{lot.registered:g} {item.unit} · {whs[w].name}", "stock", code)
        if on["stockout"] and planner.history.days():
            lv = planner.levels(w, code)
            if lv["daily"]:
                left = max(0.0, available) / lv["daily"]
                coming = sum(i["qty"] for i in planner.incoming.get((w, code), []))
                if left <= lv["lead"] and (max(0.0, available) + coming) / lv["daily"] <= lv["lead"]:
                    add("stockout", "ALTA" if left <= settings["coverage_critical"] else "MEDIA", f"{code}: {'sin stock' if left < 1 else f'se agota en {int(left)} día(s)'}",
                        f"{item.description[:60]} · reponer demora {lv['lead']:g} días · {whs[w].name}", "planning", code)
    if on["purchase_late"]:
        for p in db.scalars(select(m.MrpPurchase).where(m.MrpPurchase.status.in_(PURCHASE_ORDERED), m.MrpPurchase.eta < day)):
            add("purchase_late", "ALTA", f"OC {p.po_number} con recepción vencida", f"{p.code}: faltan {r4(p.purchased_qty - p.received_qty):g} {p.unit}, debía llegar el {p.eta:%d/%m/%Y}", "purchases", p.code, p.number)
    if on["transfer_late"]:
        for t in db.scalars(select(m.MrpTransfer).where(m.MrpTransfer.status == "EN_TRANSITO", m.MrpTransfer.eta < day)):
            add("transfer_late", "MEDIA", f"{t.number} no llegó a tiempo", f"{whs[t.from_warehouse_id].name} → {whs[t.to_warehouse_id].name}, prevista el {t.eta:%d/%m/%Y}", "transfers", ref=t.number)
    if on["stale_stock"]:
        for base, cut in current_bases(db):
            age = (now() - cut).days
            if age >= settings["stale_stock_days"]:
                add("stale_stock", "MEDIA", f"Existencias de {whs[base.warehouse_id].name} con {age} días de antigüedad", "Carga el stock actualizado del ERP para planificar con datos reales.", "stock")
    if on["gap"]:
        for r in supply_rows(planner.history, Scope(db)):
            if r["status"] == "RIESGO":
                add("gap", "MEDIA", f"{r['dest']}: {r['code']} queda sin cobertura {r['risk_days']:g} día(s)",
                    f"Cada envío alcanza {r['cover']:g} días y se abastece cada {r['gap']:g}{' (consumo estimado)' if r['estimated'] else ''}", "rotation", r["code"])
    return sorted(out, key=lambda a: (a["level"] != "ALTA", a["kind"]))


@router.get("/alerts")
def alerts(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    rows = build_alerts(db)
    return {"total": len(rows), "high": sum(a["level"] == "ALTA" for a in rows), "by_kind": Counter(a["kind"] for a in rows), "rows": rows[:500]}


# ------------------------------------------------------------------ dashboard

def request_kpis(rows: list[dict], start: date, end: date) -> dict:
    """Indicadores de los RQ emitidos en el período. `rows` ya trae solo las líneas del filtro."""
    day = today()
    mine = [r for r in rows if start.isoformat() <= r["issue_date"] <= end.isoformat()]
    live = [r for r in mine if r["status"] != "ANULADO"]
    approved = [r for r in live if r["approved_at"]]
    lines = [line for r in approved for line in r["lines"]]
    full = [r for r in approved if all(l["attended"] >= l["approved"] - EPS for l in r["lines"])]
    done = [r for r in approved if r["attended_at"]]
    due = [r for r in approved if r["due_date"] < day.isoformat() or r in full]
    on_time = [r for r in full if not r["late"]]

    def hours(r, field):
        return (as_utc(_parse(r["attended_at"])) - as_utc(_parse(r[field]))).total_seconds() / 86400

    qty_ok, qty_all = sum(min(l["attended"], l["approved"]) for l in lines), sum(l["approved"] for l in lines)
    status = Counter(r["status"] for r in mine)
    return {
        "total": len(mine), "pending": status["PENDIENTE"], "approved": status["APROBADO"], "processing": status["EN_PROCESAMIENTO"], "attended": status["ATENDIDO"], "partial": status["PARCIAL"],
        "annulled": status["ANULADO"], "late": sum(r["late"] for r in live), "compliance": pct(len(full), len(approved)), "fill_rate": pct(qty_ok, qty_all), "otif": pct(len(on_time), len(due)),
        "attention_days": round(sum(hours(r, "approved_at") for r in done) / len(done), 1) if done else None,
        "lead_days": round(sum((day_of(_parse(r["attended_at"])) - date.fromisoformat(r["issue_date"])).days for r in done) / len(done), 1) if done else None,
        "skus": len({l["code"] for r in live for l in r["lines"]}), "skus_uncovered": len({l["code"] for r in live if r["status"] not in ("ATENDIDO",) for l in r["lines"] if l["uncovered"] > EPS}),
        "pending_value": round(sum((l["pending"] if r["status"] != "PENDIENTE" else l["requested"]) * l["unit_cost"] for r in live for l in r["lines"]), 2),
        "attended_value": round(sum(l["attended"] * l["unit_cost"] for r in live for l in r["lines"]), 2),
    }


def _parse(text):
    from datetime import datetime
    return datetime.fromisoformat(text)


@router.get("/dashboard")
def dashboard(request: Request, months: int = 1, warehouse_id: int | None = None, line: str = "", family: str = "", code: str = "", db: Session = Depends(get_db)):
    allow(request, db, "VER")
    day, months = today(), min(max(months, 1), 12)
    start = month_start(day, months - 1)
    previous = month_start(day, 2 * months - 1)
    # Se compara con el mismo tramo del período anterior, no con el período entero.
    previous_end = min(previous + (day - start), start - timedelta(days=1))
    scope, planner = Scope(db, warehouse_id, line, family, code), Planner(db)
    demand, settings, cost = planner.history, planner.settings, planner.cost
    oldest = min(previous, month_start(day, 11))
    rows = request_rows(db, db.scalars(select(m.MrpRequest).where(m.MrpRequest.issue_date >= oldest)).all())
    filtered = []
    for r in rows:
        if warehouse_id and r["source_id"] != warehouse_id:
            continue
        lines = [l for l in r["lines"] if scope.has(key(l["code"]))]
        if lines:
            filtered.append({**r, "lines": lines})
    items = {k: i for k, i in planner.items.items() if scope.has(k[1]) and (not warehouse_id or k[0] == warehouse_id)}
    plan = [r for r in planner.rows() if scope.has(r["code"]) and (not warehouse_id or r["warehouse_id"] == warehouse_id)]
    turning = rotation_rows(db, demand, scope, planner)
    span = demand.days()
    used = defaultdict(float)
    if span:
        for r in demand.of_warehouse(warehouse_id, demand.window_start()):
            if scope.has(r.code):
                used[r.code] += r.qty
    classes = abc(used, cost, settings)
    value = lambda c, q: q * cost.get(c, 0)

    monthly = []
    use_by_month, use_qty = defaultdict(float), defaultdict(float)
    for r in demand.of_warehouse(warehouse_id, month_start(day, 11)):
        if scope.has(r.code):
            use_by_month[r.day.replace(day=1)] += value(r.code, r.qty)
            use_qty[r.day.replace(day=1)] += r.qty
    for back in range(11, -1, -1):
        first = month_start(day, back)
        mine = [r for r in filtered if r["issue_date"][:7] == first.isoformat()[:7] and r["status"] != "ANULADO"]
        monthly.append({"month": month_label(first), "rq": len(mine), "attended": sum(r["status"] == "ATENDIDO" for r in mine),
                        "requested_value": round(sum(l["requested"] * l["unit_cost"] for r in mine for l in r["lines"]), 2), "attended_value": round(sum(l["attended"] * l["unit_cost"] for r in mine for l in r["lines"]), 2),
                        "consumption_value": round(use_by_month[first], 2) if demand.first and first >= demand.first.replace(day=1) else None, "consumption_qty": r4(use_qty[first])})

    by_wh = {}
    for (w, c), i in items.items():
        slot = by_wh.setdefault(w, {"warehouse_id": w, "warehouse": planner.whs[w].name, "available": 0.0, "reserved": 0.0, "blocked": 0.0, "total": 0.0, "skus": 0})
        total, reserved = max(0.0, i.total("registered")), i.total("reserved")
        slot["total"] += value(c, i.total("registered"))
        slot["reserved"] += value(c, reserved)
        slot["blocked"] += value(c, i.total("blocked") + i.expired(day))
        slot["available"] += value(c, max(0.0, i.available(day)))
        slot["skus"] += total > EPS
    heat, dest_trend = [], []
    if span:
        cells = defaultdict(lambda: [0.0, 0.0])
        for (w, c), i in items.items():
            cells[w, i.line or "Sin línea"][0] += value(c, max(0.0, i.available(day)))
        for w in {w for w, _ in items}:
            for c, qty in demand.totals(w).items():
                if scope.has(c):
                    cells[w, (scope.products[c].family if c in scope.products else "") or "Sin línea"][1] += value(c, qty / span)
        for (w, name), (have, use) in cells.items():
            days = round(have / use, 1) if use > EPS else None
            if days is not None:
                heat.append({"warehouse": planner.whs[w].name, "line": name, "days": days, "stock": round(have, 2), "daily": round(use, 2), "status": coverage_class(settings, name, days), "weight": use})
        heat.sort(key=lambda h: -h["weight"])
    sent = defaultdict(lambda: defaultdict(float))
    gaps = defaultdict(set)
    for r in demand.rows:
        if not r.real and r.dest and scope.has(r.code) and (not warehouse_id or r.source_id == warehouse_id) and r.day >= month_start(day, 5):
            sent[r.dest][month_label(r.day)] += value(r.code, r.qty)
            gaps[r.dest].add(r.day)
    for name, data in sorted(sent.items(), key=lambda kv: -sum(kv[1].values()))[:8]:
        days = sorted(gaps[name])
        dest_trend.append({"dest": name, "values": [round(data.get(month_label(month_start(day, b)), 0), 2) for b in range(5, -1, -1)], "dispatch_days": len(days),
                           "every": round((days[-1] - days[0]).days / (len(days) - 1), 1) if len(days) > 1 else None})
    month_values = [r["consumption_value"] for r in monthly[:-1] if r["consumption_value"] is not None]
    if demand.first and demand.first.day != 1 and month_values and len(month_values) < 11:
        month_values = month_values[1:]  # el primer mes del historial está incompleto
    guess = predict(month_values, settings, 3)
    buys = [r for r in plan if r["suggested"] > EPS]
    ordered = [p for p in db.scalars(select(m.MrpPurchase).where(m.MrpPurchase.eta.is_not(None), m.MrpPurchase.status.not_in(("ANULADO",)))) if scope.has(key(p.code)) and (not warehouse_id or p.warehouse_id == warehouse_id)]
    ended = {pid: day_of(at) for pid, at in db.execute(select(m.MrpMovement.purchase_id, func.max(m.MrpMovement.created_at)).where(m.MrpMovement.kind == "RECEPCION", m.MrpMovement.reversed.is_(False)).group_by(m.MrpMovement.purchase_id))}
    judged = [p for p in ordered if p.eta < day or p.received_qty >= p.purchased_qty - EPS]
    met = [p for p in judged if p.received_qty >= p.purchased_qty - EPS and ended.get(p.id, p.eta) <= p.eta]
    moving_rows = [r for r in turning if r["daily"]]
    counts = Counter(r["coverage_class"] for r in turning if r["coverage_class"])
    transit = sum(value(c, i["qty"]) for (w, c), rows_ in planner.incoming.items() if scope.has(c) and (not warehouse_id or w == warehouse_id) for i in rows_ if i["kind"] in ("OC", "TRANSITO"))
    return {
        "period": {"from": start.isoformat(), "to": day.isoformat(), "previous_from": previous.isoformat(), "previous_to": previous_end.isoformat()},
        "history": {"days": span, "first": demand.first.isoformat() if demand.first else None, "min_days": settings["min_history_days"]},
        "requests": request_kpis(filtered, start, day), "previous": request_kpis(filtered, previous, previous_end), "monthly": monthly,
        "status_now": Counter(r["status"] for r in filtered if r["status"] not in ("ATENDIDO", "ANULADO")),
        "inventory": {
            "value": round(sum(w["total"] for w in by_wh.values()), 2), "available": round(sum(w["available"] for w in by_wh.values()), 2), "reserved": round(sum(w["reserved"] for w in by_wh.values()), 2),
            "blocked": round(sum(w["blocked"] for w in by_wh.values()), 2), "transit": round(transit, 2), "skus": len({c for (_, c), i in items.items() if i.total("registered") > EPS}),
            "daily_value": round(sum(value(c, q) for c, q in used.items()) / span, 2) if span else None, "monthly_value": round(sum(value(c, q) for c, q in used.items()) / span * 30, 2) if span else None,
            "daily_qty": round(sum(used.values()) / span, 2) if span and scope.code else None,
            "coverage": round(sum(w["available"] for w in by_wh.values()) / (sum(value(c, q) for c, q in used.items()) / span), 1) if span and sum(value(c, q) for c, q in used.items()) > EPS else None,
            # Consumo valorizado entre stock promedio valorizado: un producto casi agotado no infla el total.
            "turns": round(sum(r["used_value"] for r in turning if r["turns"]) / sum(r["used_value"] / r["turns"] for r in turning if r["turns"]), 1) if any(r["turns"] and r["used_value"] for r in turning) else None,
            "near_stockout": sum(r["coverage_class"] == "CRITICO" for r in turning), "overstock": sum(r["action"] == "SOBRESTOCK" for r in plan),
            "idle": sum(r["rotation"] == "SIN_MOVIMIENTO" for r in turning) if span else None, "buy_count": len(buys), "buy_value": round(sum(r["suggested_value"] for r in buys), 2),
            "supply_compliance": pct(len(met), len(judged)),
        },
        "warehouses": sorted(by_wh.values(), key=lambda w: -w["total"]), "abc": {"classes": [{"abc": k, "skus": sum(r["abc"] == k for r in classes), "value": round(sum(r["value"] for r in classes if r["abc"] == k), 2)} for k in "ABC"],
                                                                               "pareto": [{**r, "description": scope.info(r["code"])["description"]} for r in classes[:40]], "total": len(classes)},
        "coverage": {k: counts.get(k, 0) for k in ("CRITICO", "PREVENTIVO", "ADECUADO", "ALTA")}, "heat": heat[:60],
        "scatter": [{k: r[k] for k in ("code", "description", "turns", "coverage", "used_value", "coverage_class")} for r in sorted(moving_rows, key=lambda r: -r["used_value"])[:300] if r["turns"] is not None],
        "top": [{k: r[k] for k in ("code", "description", "unit", "used", "used_value", "coverage")} for r in sorted(turning, key=lambda r: -r["used_value"])[:10] if r["used"] > EPS],
        "critical": [{k: r[k] for k in ("code", "description", "unit", "available", "daily", "coverage", "depletion")} for r in sorted((r for r in turning if r["coverage_class"] == "CRITICO"), key=lambda r: (r["coverage"], -r["used_value"]))[:10]],
        "dests": {"months": [month_label(month_start(day, b)) for b in range(5, -1, -1)], "rows": dest_trend},
        "forecast": {"history": month_values, "result": guess, "labels": [month_label(month_start(day, -i)) for i in range(0, 3)]},
        "actions": Counter(r["action"] for r in plan if r["action"]),
    }
