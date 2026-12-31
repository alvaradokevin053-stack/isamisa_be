"""Reglas compartidas del MRP: configuración, permisos, trazabilidad y cálculo único de existencias."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
from io import BytesIO
import math

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from . import models
from . import mrp_models as m
from .rq_common import INTEGER_UNITS, PRIORITY_RANK, actor, as_utc, begin_write, cell_text, current_user, dumps, iso, loads, norm_key, norm_text, now, parse_date
from .stock import _number, current_stock_ids

LIMA = timezone(timedelta(hours=-5))  # Perú no usa horario de verano
EPS = 1e-6
RQ_OPEN = ("APROBADO", "EN_PROCESAMIENTO", "PARCIAL")
STATUS_LABELS = {
    "PENDIENTE": "Pendiente de aprobación", "APROBADO": "Aprobado", "EN_PROCESAMIENTO": "En procesamiento",
    "PARCIAL": "Atendido parcial", "ATENDIDO": "Atendido", "ANULADO": "Anulado",
}
WHOLE_UNITS = INTEGER_UNITS | {"PARES", "ROLLOS", "CAJAS", "CAJITAS", "BOLSAS", "FRASCOS", "PIEZAS", "TALONARIO", "BALDE",
                               "BIDON", "BOTELLA", "SOBRE", "TIRAS", "CONO", "BALON", "CILINDRO", "DSS", "SCO", "CRT"}

ACTIONS = {
    "VER": "Ver el módulo", "REGISTRAR": "Cargar y registrar RQ", "APROBAR": "Aprobar y anular RQ",
    "PROCESAR": "Procesar y reservar", "EXISTENCIAS": "Cargar y ajustar existencias",
    "PLANIFICAR": "Planificar y gestionar compras", "TRANSFERIR": "Gestionar transferencias",
    "REVERTIR": "Revertir movimientos", "CONFIGURAR": "Configurar el MRP",
}
ROLE_ACTIONS = {
    "ADMIN": set(ACTIONS), "SUPERVISOR": set(ACTIONS) - {"CONFIGURAR"}, "USUARIO": {"VER", "REGISTRAR"},
}

DEFAULTS = {
    "source_warehouse_id": None,        # almacén que atiende cuando el RQ no lo indica
    "analysis_days": 90,                # período de análisis de consumo
    "min_history_days": 15,             # historial mínimo para calcular promedios
    "lead_time_days": 15,               # Lead Time general de abastecimiento
    "review_days": 30,                  # frecuencia general de reposición
    "safety_days": 7,                   # stock de seguridad general, en días de consumo
    "attention_days": 3,                # plazo de atención de un RQ sin fecha requerida
    "abc_a": 80, "abc_b": 95,
    "rotation_high": 12, "rotation_medium": 4,   # vueltas por año
    "idle_days": 90,                    # sin salidas en este plazo = sin movimiento
    "coverage_critical": 7, "coverage_warning": 15, "coverage_high": 90,
    "coverage_by_line": {},             # {línea: [crítico, preventivo, alta]}
    "partial_keywords": ["VACUNA", "ANTIBIOTIC", "AMINOACID", "GENETIC"],
    "partial_scope": "RQ",              # RQ: todo o nada; PRODUCTO: cada SKU completo se atiende por separado
    "auto_reserve_on_receipt": True,
    "use_rq_history": False,            # sumar al historial las entregas del módulo RQ
    "workdays": [0, 1, 2, 3, 4, 5],
    "alerts": {"stockout": True, "overdue": True, "negative": True, "expiry": True, "purchase_late": True,
               "transfer_late": True, "stale_stock": True, "gap": True},
    "expiry_alert_days": 60, "stale_stock_days": 7,
    "forecast_alpha": 0.3, "forecast_window": 3,
    "usd_rate": None, "eur_rate": None,
    "user_actions": {},                 # {id de usuario: [acciones]}
}


def today() -> date:
    return datetime.now(LIMA).date()


def day_of(value: datetime) -> date:
    return as_utc(value).astimezone(LIMA).date()


def to_utc(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=LIMA).astimezone(timezone.utc)


def key(code) -> str:
    return norm_text(code).upper()


def r4(value) -> float:
    value = round(float(value or 0), 4)
    return 0.0 if value == 0 else value


def whole(unit: str) -> bool:
    return norm_text(unit).upper() in WHOLE_UNITS


def round_up(qty: float, unit: str) -> float:
    return float(math.ceil(qty - EPS)) if whole(unit) else math.ceil(qty * 1000 - EPS) / 1000


def valid_qty(value, unit: str, label: str, *, zero=False) -> float:
    try:
        qty = float(value)
    except (TypeError, ValueError):
        raise HTTPException(422, f"{label}: ingresa una cantidad numérica.")
    if not math.isfinite(qty) or qty < 0 or (qty == 0 and not zero):
        raise HTTPException(422, f"{label}: la cantidad debe ser {'cero o ' if zero else ''}mayor que cero.")
    if whole(unit) and abs(qty - round(qty)) > EPS:
        raise HTTPException(422, f"{label}: la unidad {unit} solo admite cantidades enteras.")
    return r4(qty)


# ------------------------------------------------------------------ configuración, permisos y bitácora

def get_settings(db: Session) -> dict:
    values = dict(DEFAULTS)
    for row in db.scalars(select(m.MrpSetting)):
        if row.key in DEFAULTS:
            values[row.key] = loads(row.value_json, DEFAULTS[row.key])
    values["alerts"] = {**DEFAULTS["alerts"], **(values["alerts"] or {})}
    return values


def user_actions(user: models.User, settings: dict) -> set[str]:
    if user.role == "ADMIN":
        return set(ACTIONS)
    custom = (settings["user_actions"] or {}).get(str(user.id))
    return set(custom) & set(ACTIONS) if custom is not None else ROLE_ACTIONS.get(user.role, {"VER"})


def allow(request: Request, db: Session, action: str) -> models.User:
    user = current_user(request)
    actions = user_actions(user, get_settings(db))
    if "VER" not in actions or action not in actions:
        raise HTTPException(403, f"No tienes permiso en el MRP para: {ACTIONS[action].lower()}.")
    return user


def lock_mrp(db: Session):
    begin_write(db)
    if db.scalar(select(m.MrpSetting.key).where(m.MrpSetting.key == "__lock__").with_for_update()) is None:
        db.add(m.MrpSetting(key="__lock__"))
        db.flush()


def begin(request: Request, db: Session, action: str) -> models.User:
    """Autoriza y serializa las escrituras del MRP: dos usuarios no pueden comprometer el mismo stock.

    El bloqueo va antes de cualquier lectura para que en MySQL la transacción vea lo último confirmado.
    """
    current_user(request)
    lock_mrp(db)
    return allow(request, db, action)


def ensure_lock_row(db: Session):
    if db.get(m.MrpSetting, "__lock__") is None:
        db.add(m.MrpSetting(key="__lock__"))
        db.commit()


def log(db: Session, user, action: str, reference="", *, code="", warehouse_id=None, before=None, after=None,
        old="", new="", reason=""):
    db.add(m.MrpLog(user_name=actor(user) if user else "SISTEMA", action=action, reference=reference or "", code=code or "",
                    warehouse_id=warehouse_id, qty_before=before, qty_after=after, from_status=old or "",
                    to_status=new or "", reason=reason or ""))


def next_number(db: Session, model, prefix: str) -> str:
    return f"{prefix}-{(db.scalar(select(func.max(model.id))) or 0) + 1:06d}"


def places(db: Session):
    whs = {w.id: w for w in db.scalars(select(models.Warehouse))}
    subs = {s.id: s for s in db.scalars(select(models.Subwarehouse))}
    return whs, subs


def match_place(value, options):
    """Almacén o subalmacén por código, nombre o «código · nombre»."""
    wanted = norm_key(value)
    if not wanted:
        return None
    hits = [o for o in options if wanted in (norm_key(o.code), norm_key(o.name), norm_key(f"{o.code}{o.name}"))]
    return next((o for o in hits if o.active), hits[0] if hits else None)


def catalog(db: Session, codes=None) -> dict[str, models.Product]:
    statement = select(models.Product)
    if codes is not None:
        codes = list(codes)
        if not codes:
            return {}
        if len(codes) <= 800:
            statement = statement.where(models.Product.code.in_(codes))
    return {key(p.code): p for p in db.scalars(statement)}


# ------------------------------------------------------------------ existencias

@dataclass
class Lot:
    warehouse_id: int
    subwarehouse_id: int | None
    lot: str
    expiry: date | None = None
    registered: float = 0.0
    reserved: float = 0.0
    blocked: float = 0.0

    def expired(self, day: date) -> bool:
        return self.expiry is not None and self.expiry < day

    def free(self, day: date) -> float:
        return 0.0 if self.expired(day) else max(0.0, self.registered - self.reserved - self.blocked)


@dataclass
class Item:
    code: str
    warehouse_id: int
    description: str = ""
    line: str = ""
    unit: str = "UND"
    unit_cost: float = 0.0
    currency: str = "PEN"
    updated_at: datetime | None = None
    base_rows: int = 0
    lots: dict = field(default_factory=dict)

    def total(self, name: str, sub=...) -> float:
        return r4(sum(getattr(l, name) for l in self.lots.values() if sub is ... or l.subwarehouse_id == sub))

    def expired(self, day, sub=...) -> float:
        """Vencido y todavía no comprometido ni bloqueado: tampoco se puede usar."""
        return r4(sum(max(0.0, l.registered - l.reserved - l.blocked) for l in self.lots.values()
                      if l.expired(day) and (sub is ... or l.subwarehouse_id == sub)))

    def available(self, day, sub=...) -> float:
        """Registrado − reservado − bloqueado (el vencido cuenta como bloqueado). Puede ser negativo."""
        return r4(self.total("registered", sub) - self.total("reserved", sub) - self.total("blocked", sub) - self.expired(day, sub))


def current_bases(db: Session, warehouse_ids=None):
    """[(base, fecha de corte)] vigentes de los almacenes activos."""
    current = current_stock_ids()
    statement = (select(models.StockImport, m.MrpStockCut.cutoff_at)
                 .join(current, current.c.id == models.StockImport.id)
                 .join(models.Warehouse, models.Warehouse.id == models.StockImport.warehouse_id)
                 .outerjoin(models.Subwarehouse, models.Subwarehouse.id == models.StockImport.subwarehouse_id)
                 .outerjoin(m.MrpStockCut, m.MrpStockCut.stock_import_id == models.StockImport.id)
                 .where(models.Warehouse.active == 1,
                        or_(models.StockImport.subwarehouse_id.is_(None), models.Subwarehouse.active == 1)))
    if warehouse_ids is not None:
        statement = statement.where(models.StockImport.warehouse_id.in_(warehouse_ids))
    return [(base, as_utc(cut or base.imported_at)) for base, cut in db.execute(statement)]


def counts_on(movement, base, cutoff) -> bool:
    """¿El movimiento todavía no está incluido en la base del ERP?"""
    return not movement.in_erp and (base is None or as_utc(movement.created_at) > cutoff or movement.pending_base_id == base.id)


def stock(db: Session, codes=None, warehouse_ids=None) -> dict[tuple[int, str], Item]:
    """Única fuente de existencias del MRP: {(almacén, SKU): Item}. Todo indicador y toda reserva parten de aquí."""
    codes = None if codes is None else {key(c) for c in codes}
    if codes is not None and not codes:
        return {}
    few = codes is not None and len(codes) <= 800
    bases = current_bases(db, warehouse_ids)
    by_place = {(b.warehouse_id, b.subwarehouse_id): (b, cut) for b, cut in bases}
    by_id = {b.id: (b, cut) for b, cut in bases}
    items: dict[tuple[int, str], Item] = {}

    def lot_of(warehouse_id, sub, code, lot) -> Lot:
        code = key(code)
        item = items.get((warehouse_id, code))
        if item is None:
            item = items[warehouse_id, code] = Item(code, warehouse_id)
        slot = (sub, norm_text(lot))
        if slot not in item.lots:
            item.lots[slot] = Lot(warehouse_id, sub, norm_text(lot))
        return item.lots[slot]

    L = models.StockLine
    if by_id:
        statement = select(L.stock_import_id, L.code, L.family, L.description, L.unit, L.quantity, L.unit_cost, L.currency,
                           L.lot).where(L.stock_import_id.in_(by_id), L.deleted_at.is_(None))
        if few:
            statement = statement.where(L.code.in_(codes))
        for row in db.execute(statement):
            if codes is not None and key(row.code) not in codes:
                continue
            base, cut = by_id[row.stock_import_id]
            lot_of(base.warehouse_id, base.subwarehouse_id, row.code, row.lot).registered += row.quantity
            item = items[base.warehouse_id, key(row.code)]
            item.base_rows += 1
            item.description = item.description or row.description
            item.line, item.unit, item.currency = row.family or item.line, row.unit or item.unit, row.currency or item.currency
            item.unit_cost = row.unit_cost or item.unit_cost
            item.updated_at = max(filter(None, (item.updated_at, cut)))

    def scoped(statement, model):
        if few:
            statement = statement.where(model.code.in_(codes))
        if warehouse_ids is not None:
            statement = statement.where(model.warehouse_id.in_(warehouse_ids))
        return statement

    active = set(db.scalars(select(models.Warehouse.id).where(models.Warehouse.active == 1)))
    V = m.MrpMovement
    for row in db.execute(scoped(select(V.warehouse_id, V.subwarehouse_id, V.code, V.lot, V.qty, V.unit_cost, V.created_at,
                                        V.pending_base_id, V.in_erp), V)):
        base, cut = by_place.get((row.warehouse_id, row.subwarehouse_id), (None, None))
        if row.warehouse_id not in active or not counts_on(row, base, cut) or (codes is not None and key(row.code) not in codes):
            continue
        lot_of(row.warehouse_id, row.subwarehouse_id, row.code, row.lot).registered += row.qty
        item = items[row.warehouse_id, key(row.code)]
        item.unit_cost = item.unit_cost or row.unit_cost
        item.updated_at = max(filter(None, (item.updated_at, as_utc(row.created_at))))
    for model, name, state in ((m.MrpReservation, "reserved", m.MrpReservation.status == "ACTIVA"),
                               (m.MrpBlock, "blocked", m.MrpBlock.active.is_(True))):
        for row in db.execute(scoped(select(model.warehouse_id, model.subwarehouse_id, model.code, model.lot, model.qty)
                                     .where(state), model)):
            if row.warehouse_id in active and (codes is None or key(row.code) in codes):
                lot = lot_of(row.warehouse_id, row.subwarehouse_id, row.code, row.lot)
                setattr(lot, name, getattr(lot, name) + row.qty)

    expiries = {(key(l.code), l.lot): l.expiry for l in db.scalars(select(m.MrpLot))}
    orphans = [item.code for item in items.values() if not item.description]
    products = catalog(db, orphans)
    for item in items.values():
        product = products.get(item.code)
        if product is not None:
            item.description, item.line, item.unit = product.description, product.family, product.unit
            item.unit_cost, item.currency = item.unit_cost or product.unit_cost, product.currency
        for lot in item.lots.values():
            lot.expiry = expiries.get((item.code, lot.lot)) if lot.lot else None
            lot.registered, lot.reserved, lot.blocked = r4(lot.registered), r4(lot.reserved), r4(lot.blocked)
    return items


def allocate(item: Item | None, qty: float, day: date, sub: int | None = None) -> list[tuple[Lot, float]]:
    """Reparte una cantidad entre lotes: primero el que vence antes (FEFO). No reparte más de lo que hay disponible.

    Con `sub`, solo de ese subalmacén."""
    if item is None:
        return []
    left, out = min(qty, max(0.0, item.available(day))), []
    if sub is not None:
        left = min(left, max(0.0, item.available(day, sub)))
    for lot in sorted((l for l in item.lots.values() if sub is None or l.subwarehouse_id == sub), key=lambda l: (l.expiry or date.max, l.lot, l.subwarehouse_id or 0)):
        take = r4(min(left, lot.free(day)))
        if take > EPS:
            out.append((lot, take))
            left = r4(left - take)
    return out


def rate(settings: dict, currency: str) -> float | None:
    """Tipo de cambio a soles; None si la moneda no tiene uno configurado."""
    return {"PEN": 1.0, "USD": settings["usd_rate"], "EUR": settings["eur_rate"]}.get((currency or "PEN").upper())


def params_map(db: Session) -> dict[tuple[str, int], m.MrpParam]:
    return {(key(p.code), p.warehouse_id): p for p in db.scalars(select(m.MrpParam))}


class Params:
    """Parámetros de un SKU: primero los del almacén, luego los generales del SKU y al final la configuración."""
    def __init__(self, rows, settings):
        self.rows, self.settings = rows, settings

    def get(self, code, warehouse_id, name):
        for place in (warehouse_id, 0):
            row = self.rows.get((key(code), place or 0))
            value = getattr(row, name) if row is not None else None
            if value not in (None, ""):
                return value
        return self.settings.get(name)

    def partial_ok(self, code, line, family, description) -> bool:
        own = self.get(code, 0, "allow_partial")
        if own is not None:
            return bool(own)
        text = norm_key(f"{line} {family} {description}")
        return any(word and word in text for word in (norm_key(w) for w in self.settings["partial_keywords"]))


UNIT_ALIASES = {
    "UNID": "UND", "UNIDAD": "UND", "UNIDADE": "UND", "UN": "UND", "U": "UND", "KILO": "KG", "KILOGRAMO": "KG", "KGR": "KG",
    "GLN": "GL", "GAL": "GL", "GALON": "GL", "GALONE": "GL", "LT": "LITRO", "L": "LITRO", "LTR": "LITRO", "MT": "METRO", "M": "METRO",
    "CJA": "CAJA", "CJ": "CAJA", "PZA": "PIEZA", "PAQUETE": "PQT", "ROL": "ROLLO", "JGO": "JUEGO", "BLS": "BOLSA", "BOL": "BOLSA",
    "PARE": "PAR", "GR": "GRAMO", "G": "GRAMO", "ML": "MILILITRO", "FCO": "FRASCO",
}


def same_unit(unit: str) -> str:
    """UND/UNIDAD/UNIDADES o PAR/PARES son la misma unidad escrita distinto."""
    text = norm_text(unit).upper().rstrip(".")
    if len(text) > 3 or text in ("KGS", "LTS", "MTS"):
        text = text.removesuffix("S")
    return UNIT_ALIASES.get(text, text)


def unit_factor(units: dict, code: str, given: str, stock_unit: str) -> float | None:
    """Factor para llevar la unidad del RQ a la del stock; None si no hay equivalencia."""
    a, b = same_unit(given), same_unit(stock_unit)
    if a == b:
        return 1.0
    for scope in (key(code), ""):
        if (scope, a, b) in units:
            return units[scope, a, b]
        if units.get((scope, b, a)):
            return 1 / units[scope, b, a]
    return None


def units_map(db: Session) -> dict:
    return {(key(u.code), same_unit(u.from_unit), same_unit(u.to_unit)): u.factor for u in db.scalars(select(m.MrpUnit))}


# ------------------------------------------------------------------ Excel

def read_sheet(file, headers: dict[str, tuple[str, ...]], required: dict[str, str], limit=60000):
    """Filas del Excel como diccionarios {campo: valor}, con `_row`. Las cabeceras se reconocen sin tildes ni signos."""
    try:
        book = load_workbook(BytesIO(file.file.read()), read_only=True, data_only=True)
    except Exception as exc:
        raise HTTPException(400, "No se pudo leer el archivo. Selecciona un Excel .xlsx válido.") from exc
    try:
        rows = book.active.iter_rows(values_only=True)
        found = [norm_key(v) for v in next(rows, ())]
        columns = {name: next((i for i, h in enumerate(found) if h in options), None) for name, options in headers.items()}
        missing = [label for name, label in required.items() if columns[name] is None]
        if missing:
            raise HTTPException(400, f"Faltan columnas en el Excel: {', '.join(missing)}. Descarga la plantilla para ver el formato.")
        out = []
        for number, row in enumerate(rows, 2):
            data = {name: row[i] if i is not None and i < len(row) else None for name, i in columns.items()}
            if any(v is not None and str(v).strip() for v in data.values()):
                data["_row"] = number
                out.append(data)
            if len(out) > limit:
                raise HTTPException(400, f"El archivo supera {limit} filas. Divídelo en partes.")
        if not out:
            raise HTTPException(400, "El archivo no tiene filas con datos.")
        return out
    finally:
        book.close()


def sheet_number(value, label: str, *, blank=None):
    if value is None or not str(value).strip():
        return blank
    try:
        return _number(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} no es un número válido.")


def sheet_date(value, label: str) -> date | None:
    try:
        text = parse_date(value)
    except ValueError:
        raise ValueError(f"{label} no es una fecha válida (usa DD/MM/AAAA).")
    return date.fromisoformat(text) if text else None


def workbook_response(filename: str, headers: list[str], rows=(), notes=()) -> StreamingResponse:
    book = Workbook()
    sheet = book.active
    sheet.title = "Datos"
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0B2E4D")
        sheet.column_dimensions[cell.column_letter].width = max(14, len(str(cell.value)) + 4)
    for row in rows:
        sheet.append(row)
    sheet.freeze_panes = "A2"
    if notes:
        extra = book.create_sheet("Indicaciones")
        extra.column_dimensions["A"].width = 110
        for note in notes:
            extra.append([note])
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return StreamingResponse(buffer, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def digest(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def record_import(db, user, kind, file, *, rows=0, created=0, updated=0, skipped=0, errors=(), summary="", cutoff=None):
    entry = m.MrpImport(kind=kind, filename=(file.filename or "")[:255], rows=rows, created=created, updated=updated, skipped=skipped,
                        errors_json=dumps(list(errors)[:200]), summary=summary, cutoff_at=cutoff, created_by=actor(user))
    db.add(entry)
    db.flush()
    log(db, user, f"CARGA_{kind}", f"CARGA-{entry.id:05d}", after=created + updated, reason=f"{entry.filename}: {summary}")
    return entry
