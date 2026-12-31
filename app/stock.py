from collections import defaultdict
from datetime import timezone
from io import BytesIO
import math
import unicodedata

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from openpyxl import load_workbook
from sqlalchemy import and_, case, distinct, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import models, schemas
from .database import get_db


router = APIRouter(prefix="/api/stock-imports")
Base = models.StockImport
Line = models.StockLine
Product = models.Product
Warehouse = models.Warehouse
Subwarehouse = models.Subwarehouse

STOCK_HEADERS = {
    "code": {"codigo", "code"},
    "family": {"linea", "familia", "family"},
    "description": {"descripcion", "description"},
    "unit": {"um", "unidad", "unit"},
    "quantity": {"cantidad", "stock", "qty"},
    "currency": {"moneda", "currency"},
    "unit_cost": {"costo", "cost", "costounitario", "unitcost"},
    "location_code": {"ubicacion", "location", "nubicacion", "numeroubicacion"},
    "lot": {"lote", "lot", "batch"},
}
REQUIRED_HEADERS = {"code": "Código", "family": "Línea", "description": "Descripción", "unit": "U.M.",
                    "quantity": "Cantidad", "currency": "Moneda", "unit_cost": "Costo"}
PRICE_JUMP = 0.5     # un precio que varía más de 50 % se avisa antes de confirmar
PREVIEW_ROWS = 100   # filas de detalle por grupo en la vista previa


def _location_scope(warehouse_id, subwarehouse_id):
    return and_(Base.warehouse_id == warehouse_id, Base.subwarehouse_id == subwarehouse_id)


def _eligible_current_base():
    return and_(Base.deleted_at.is_(None), or_(Base.is_current.is_(True), Base.is_current.is_(None)))


def current_stock_ids():
    return (select(func.max(Base.id).label("id")).where(_eligible_current_base())
            .group_by(Base.warehouse_id, Base.subwarehouse_id).cte())


def current_stock_base(db: Session, warehouse_id: int, subwarehouse_id: int | None, *, lock=False):
    statement = select(Base).where(
        _location_scope(warehouse_id, subwarehouse_id),
        _eligible_current_base(),
    ).order_by(Base.id.desc()).limit(1)
    if lock:
        statement = statement.with_for_update()
    return db.scalar(statement)


def available_stock_lines(db: Session, base_id: int):
    return db.scalars(select(Line).where(
        Line.stock_import_id == base_id, Line.deleted_at.is_(None),
    ).order_by(Line.id)).all()


def _code_key(value):
    return str(value or "").strip().casefold()


def _family_key(value):
    return " ".join(str(value or "").split()).casefold()


def load_products(db: Session) -> dict[str, models.Product]:
    """Maestro completo por código, sin distinguir mayúsculas: una sola consulta en vez de una por fila."""
    return {_code_key(product.code): product for product in db.scalars(select(Product))}


def system_family(product) -> str:
    """Línea de un SKU en el sistema: es la que manda; las cargas de Excel nunca la cambian."""
    return " ".join((product.family_override or product.family or "").split()) if product else ""


def merge_with_master(products, lines, current_lines=()):
    """Regla única de carga: el SKU nuevo entra con los datos del archivo; al que ya existe solo le llegan stock y precio.

    Deja cada fila leída con los datos definitivos (línea, descripción y unidad del sistema; un precio vacío o en cero no
    borra el registrado) y devuelve lo que cambiaría frente al maestro y a la base vigente de la ubicación.
    """
    names, places = {}, defaultdict(set)
    for product in products.values():
        names.setdefault(_family_key(system_family(product)), system_family(product))
    before, rows_per_sku = defaultdict(float), defaultdict(int)
    for line in current_lines:
        before[_code_key(line.code)] += line.quantity
        places[_code_key(line.code)].add(line.location_code or "")
    for data in lines:
        rows_per_sku[_code_key(data["code"])] += 1

    after, fresh = defaultdict(float), {}
    new, prices, kept, units = [], {}, {}, {}
    for data in lines:
        key = _code_key(data["code"])
        product = products.get(key)
        after[key] += data["quantity"]
        if product is None:
            data["family"] = names.setdefault(_family_key(data["family"]), " ".join(data["family"].split()))
            data["unit"], data["currency"] = data["unit"] or "UND", data["currency"] or "PEN"
            first = fresh.get(key)
            if first is None:
                fresh[key] = data
                new.append(data)
            else:  # Otra fila (ubicación o lote) del mismo SKU nuevo.
                data.update({field: first[field] for field in ("code", "family", "description", "unit")})
        else:
            family = system_family(product)
            if family and _family_key(data["family"]) not in ("", _family_key(family)):
                kept.setdefault(key, {"code": product.code, "file_family": data["family"], "family": family})
            if data["unit"] and product.unit and data["unit"].casefold() != product.unit.casefold():
                units.setdefault(key, {"code": product.code, "description": product.description,
                                       "file_unit": data["unit"], "unit": product.unit})
            data["code"] = product.code
            data["family"] = family or " ".join(data["family"].split())
            data["description"] = product.description or data["description"]
            data["unit"] = product.unit or data["unit"] or "UND"
            if data["unit_cost"] > 0:
                data["currency"] = data["currency"] or product.currency or "PEN"
                old, currency = product.unit_cost or 0, product.currency or "PEN"
                if abs(data["unit_cost"] - old) > 0.00005 or data["currency"] != currency:
                    prices[key] = {"code": product.code, "description": product.description, "before": old,
                                   "after": data["unit_cost"], "currency_before": currency, "currency": data["currency"],
                                   "jump": old > 0 and (data["currency"] != currency
                                                        or abs(data["unit_cost"] - old) / old > PRICE_JUMP)}
                else:
                    prices.pop(key, None)
            else:
                data["unit_cost"], data["currency"] = product.unit_cost or 0, product.currency or "PEN"
        if not data["location_code"] and rows_per_sku[key] == 1 and len(places[key]) == 1:
            data["location_code"] = next(iter(places[key]))

    def described(key):
        product = products.get(key)
        return {"code": product.code, "description": product.description} if product else {"code": key.upper(), "description": ""}

    stock = [{**described(key), "before": before.get(key, 0), "after": quantity} for key, quantity in after.items()
             if key not in fresh and abs(quantity - before.get(key, 0)) > 1e-9]
    missing = [{**described(key), "before": quantity, "after": 0} for key, quantity in before.items() if key not in after]
    changed = {_code_key(item["code"]) for item in stock} | set(prices) | set(fresh)
    return {"new": new, "stock": stock, "prices": list(prices.values()), "kept": list(kept.values()),
            "units": list(units.values()), "missing": missing, "same": len(after) - len(changed)}


def save_products(db: Session, products, lines):
    """Guarda en el maestro lo que resolvió `merge_with_master`: crea los SKU nuevos y actualiza el precio del resto."""
    for data in lines:
        key = _code_key(data["code"])
        product = products.get(key)
        if product is None:
            product = products[key] = Product(code=data["code"])
            db.add(product)
        product.family, product.description, product.unit = data["family"], data["description"], data["unit"]
        product.unit_cost, product.currency = data["unit_cost"], data["currency"]


def merge_counts(changes) -> dict:
    return {"new_count": len(changes["new"]), "stock_count": len(changes["stock"]), "price_count": len(changes["prices"]),
            "same_count": changes["same"], "kept_count": len(changes["kept"])}


def _lock_warehouses(db, warehouse_ids):
    return {warehouse.id: warehouse for warehouse in db.scalars(select(Warehouse).where(
        Warehouse.id.in_(warehouse_ids),
    ).order_by(Warehouse.id).with_for_update())}


def _begin_stock_write(db):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")


def _set_current(db, warehouse_id, subwarehouse_id, base_id):
    # Resolve legacy versions in this location before recording the explicit selection.
    db.execute(update(Base).where(
        _location_scope(warehouse_id, subwarehouse_id),
        or_(Base.is_current.is_(True), Base.is_current.is_(None)),
    ).values(is_current=False))
    if base_id is not None:
        db.execute(update(Base).where(Base.id == base_id).values(is_current=True))


def _validate_location(db, warehouse_id, subwarehouse_id, *, writable=False, warehouse=None):
    warehouse = warehouse or db.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise HTTPException(400 if writable else 404, "Seleccione un almacén válido.")
    sub = db.get(Subwarehouse, subwarehouse_id, with_for_update=writable) if subwarehouse_id is not None else None
    if subwarehouse_id is not None and (sub is None or sub.warehouse_id != warehouse.id):
        raise HTTPException(400, "El subalmacén no pertenece al almacén seleccionado.")
    if writable and (not warehouse.active or (sub is not None and not sub.active)):
        raise HTTPException(400, "El almacén o subalmacén seleccionado está inactivo.")
    return warehouse, sub


def _location_label(warehouse, sub):
    label = f"{warehouse.code} · {warehouse.name}"
    return f"{label} / {sub.code} · {sub.name}" if sub else label


def _bases(db: Session, warehouse_id=None, subwarehouse_id=None):
    counts = select(Line.stock_import_id.label("base_id"), func.count().label("lines"),
                    func.count(distinct(Line.code)).label("products")).where(Line.deleted_at.is_(None))
    if warehouse_id is not None:
        counts = counts.where(Line.stock_import_id.in_(select(Base.id).where(_location_scope(warehouse_id, subwarehouse_id))))
    counts = counts.group_by(Line.stock_import_id).subquery()
    statement = select(Base, Warehouse, Subwarehouse, counts.c.lines, counts.c.products).join(
        Warehouse, Warehouse.id == Base.warehouse_id,
    ).outerjoin(Subwarehouse, Subwarehouse.id == Base.subwarehouse_id).outerjoin(counts, counts.c.base_id == Base.id)
    if warehouse_id is not None:
        statement = statement.where(_location_scope(warehouse_id, subwarehouse_id))
    rows = db.execute(statement.order_by(Base.id)).all()
    current_ids = {}
    for base, _, _, _, _ in rows:
        if base.deleted_at is None and base.is_current is not False:
            current_ids[base.warehouse_id, base.subwarehouse_id] = base.id

    versions = defaultdict(int)
    result = []
    for base, warehouse, sub, lines, products in rows:
        location = (base.warehouse_id, base.subwarehouse_id)
        versions[location] += 1
        is_current = current_ids.get(location) == base.id
        result.append({
            "id": base.id, "warehouse_id": base.warehouse_id, "subwarehouse_id": base.subwarehouse_id,
            "warehouse_name": warehouse.name, "subwarehouse_name": sub.name if sub else "",
            "warehouse_label": _location_label(warehouse, sub), "import_name": base.import_name,
            "imported_at": _utc_iso(base.imported_at), "version": versions[location],
            "lines": lines or 0, "products": products or 0, "is_current": is_current,
            "location_active": bool(warehouse.active and (sub is None or sub.active)),
            "status": "deleted" if base.deleted_at else "current" if is_current else "historical",
            "deleted_at": _utc_iso(base.deleted_at) if base.deleted_at else None, "deleted_by": base.deleted_by,
        })
    return list(reversed(result))


def _utc_iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value.tzinfo is None else value.isoformat()


def _version_count(db, warehouse_id, subwarehouse_id, *, through_id=None):
    statement = select(func.count()).select_from(Base).where(_location_scope(warehouse_id, subwarehouse_id))
    if through_id is not None:
        statement = statement.where(Base.id <= through_id)
    return db.scalar(statement)


def _line_data(line, *, with_id=False):
    data = {"code": line.code, "family": line.family, "description": line.description,
            "unit": line.unit, "quantity": line.quantity, "currency": line.currency,
            "unit_cost": line.unit_cost, "location": line.location_code, "lot": line.lot,
            "total": line.quantity * line.unit_cost}
    if with_id:
        data["id"] = line.id
    return data


def _number(value):
    if value is None or str(value).strip() == "":
        return 0.0
    text = str(value).strip().replace("\u00a0", "").replace(" ", "")
    if "," in text:
        if "." not in text:
            text = text.replace(",", ".")
        elif text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("el valor debe ser un número finito")
    return number


def _header(value):
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii").lower()
    return "".join(character for character in text if character.isalnum())


def _parse_stock_row(values):
    # Un código numérico guardado con decimales en Excel (300001.0) es el mismo SKU 300001.
    values = {key: int(value) if key == "code" and isinstance(value, float) and value.is_integer() else value
              for key, value in values.items()}
    data = {key: str(value).strip() if value is not None else "" for key, value in values.items()}
    if not data["code"]:
        raise ValueError("Falta el código SKU.")
    for field, limit in {"code": 60, "family": 100, "description": 250, "unit": 20,
                         "location_code": 80, "lot": 80}.items():
        if len(data[field]) > limit:
            label = REQUIRED_HEADERS.get(field, "Ubicación" if field == "location_code" else "Lote")
            raise ValueError(f"{label} supera los {limit} caracteres.")
    # Unidad y moneda vacías las completa `merge_with_master` con las del sistema.
    data["currency"] = data["currency"].upper()
    if data["currency"] and data["currency"] not in ("PEN", "USD", "EUR"):
        raise ValueError("Moneda debe ser PEN, USD o EUR.")
    for field in ("quantity", "unit_cost"):
        try:
            data[field] = _number(values[field])
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{REQUIRED_HEADERS[field]} inválido: {exc}.") from exc
    if not math.isfinite(data["quantity"] * data["unit_cost"]):
        raise ValueError("El total valorizado supera el rango permitido.")
    return data


def _read_stock_file(file):
    lines, errors = [], []
    try:
        workbook = load_workbook(BytesIO(file.file.read()), read_only=True, data_only=True)
        try:
            rows = workbook.active.iter_rows(values_only=True)
            headers = [_header(value) for value in next(rows, ())]
            indices = {key: next((i for i, header in enumerate(headers) if header in names), None)
                       for key, names in STOCK_HEADERS.items()}
            missing = [label for key, label in REQUIRED_HEADERS.items() if indices[key] is None]
            if missing:
                return lines, [f"Columnas faltantes: {', '.join(missing)}."]
            for row_number, row in enumerate(rows, 2):
                values = {key: row[i] if i is not None and i < len(row) else None for key, i in indices.items()}
                if not any(value is not None and str(value).strip() for value in values.values()):
                    continue
                try:
                    lines.append(_parse_stock_row(values))
                except ValueError as exc:
                    errors.append(f"Fila {row_number}: {exc}")
        finally:
            workbook.close()
    except Exception as exc:
        raise HTTPException(400, "No se pudo leer el archivo. Seleccione un Excel .xlsx válido.") from exc
    if not lines and not errors:
        errors.append("No se encontraron líneas válidas para importar.")
    return lines, errors


def _base_or_404(db, base_id, *, lock=False):
    base = db.get(Base, base_id, with_for_update=lock, populate_existing=lock)
    if base is None:
        raise HTTPException(404, "Base de stock no encontrada.")
    return base


def _lock_base(db, base_id):
    _begin_stock_write(db)
    warehouse_id = db.scalar(select(Base.warehouse_id).where(Base.id == base_id))
    if warehouse_id is None:
        raise HTTPException(404, "Base de stock no encontrada.")
    warehouses = _lock_warehouses(db, (warehouse_id,))
    base = _base_or_404(db, base_id, lock=True)
    if base.deleted_at is not None:
        raise HTTPException(409, "La base fue eliminada.")
    return base, warehouses[warehouse_id]


def _ensure_no_plan_counting(db, request, warehouse_id, subwarehouse_id):
    """Con líneas de un plan en conteo, la base de la ubicación no cambia: todas se comparan contra el mismo corte.

    El administrador puede cambiarla igualmente; al iniciar otra línea se avisa que el corte es distinto.
    """
    user = getattr(request.state, "user", None)
    if user is not None and user.role == "ADMIN":
        return
    Plan, PlanLine = models.InventoryPlan, models.InventoryPlanLine
    row = db.execute(select(Plan.number, func.count(PlanLine.id)).join(PlanLine, PlanLine.plan_id == Plan.id).where(
        Plan.warehouse_id == warehouse_id,
        Plan.subwarehouse_id.is_(None) if subwarehouse_id is None else Plan.subwarehouse_id == subwarehouse_id,
        Plan.status.in_(("ABIERTO", "EVALUACION")), PlanLine.status == "EN_CONTEO",
    ).group_by(Plan.number).limit(1)).first()
    if row:
        number, lines = row
        raise HTTPException(409, f"El plan {number} tiene {lines} {'línea' if lines == 1 else 'líneas'} en conteo en esta "
                                 "ubicación. La base de stock no se puede cambiar hasta cerrarlas, para que todas se "
                                 "comparen contra el mismo corte.")


def _editable_base(db, base_id, request):
    base, _ = _lock_base(db, base_id)
    _ensure_no_plan_counting(db, request, base.warehouse_id, base.subwarehouse_id)
    current = current_stock_base(db, base.warehouse_id, base.subwarehouse_id, lock=True)
    if current is None or current.id != base.id:
        raise HTTPException(409, "La edición de SKUs está disponible en la base vigente.")
    return base


@router.get("")
def list_stock_imports(db: Session = Depends(get_db)):
    return [base for base in _bases(db) if base["status"] != "deleted"]


@router.get("/overview")
def stock_overview(warehouse_id: int | None = None, subwarehouse_id: int | None = None,
                   include_inactive: bool = False, db: Session = Depends(get_db)):
    if warehouse_id is not None:
        _validate_location(db, warehouse_id, subwarehouse_id)
    elif subwarehouse_id is not None:
        raise HTTPException(400, "Seleccione el almacén del subalmacén.")
    bases = _bases(db, warehouse_id, subwarehouse_id)
    # Los almacenes y subalmacenes desactivados se ocultan de Data Maestra; sus bases se conservan.
    if not include_inactive:
        bases = [base for base in bases if base["location_active"]]
    current = [base["id"] for base in bases if base["is_current"]]
    totals, inactive = db.execute(select(
        func.count(distinct(Line.code)),
        func.count(distinct(case((Product.active == 0, Line.code)))),
    ).select_from(Line).outerjoin(Product, Product.code == Line.code).where(
        Line.stock_import_id.in_(current), Line.deleted_at.is_(None),
    )).one() if current else (0, 0)
    historical = sum(base["status"] == "historical" for base in bases)
    return {"bases": bases, "summary": {"bases": len(current) + historical, "current": len(current),
                                       "historical": historical, "skus": totals, "inactive": inactive}}


@router.get("/current")
def current_stock_import(warehouse_id: int, subwarehouse_id: int | None = None, db: Session = Depends(get_db)):
    return current_stock_data(db, warehouse_id, subwarehouse_id)


def current_stock_data(db: Session, warehouse_id: int, subwarehouse_id: int | None, *, with_line_ids=False):
    warehouse, sub = _validate_location(db, warehouse_id, subwarehouse_id)
    current = current_stock_base(db, warehouse_id, subwarehouse_id)
    result = {"exists": current is not None, "warehouse_id": warehouse_id, "subwarehouse_id": subwarehouse_id,
              "warehouse_name": warehouse.name, "subwarehouse_name": sub.name if sub else "",
              "warehouse_label": _location_label(warehouse, sub), "version": 0, "lines": []}
    if current is not None:
        lines = available_stock_lines(db, current.id)
        result.update({"id": current.id, "import_name": current.import_name, "imported_at": _utc_iso(current.imported_at),
                       "version": _version_count(db, warehouse_id, subwarehouse_id, through_id=current.id),
                       "products": len({line.code for line in lines}), "lines_count": len(lines),
                       "lines": [_line_data(line, with_id=with_line_ids) for line in lines]})
    return result


def warehouse_stock_summary(db: Session):
    # SQLite's legacy driver mode starts transactions only on writes by default.
    if db.get_bind().dialect.name == "sqlite" and not db.in_transaction():
        db.connection().exec_driver_sql("BEGIN")
    location = (Base.warehouse_id, Base.subwarehouse_id)
    current = current_stock_ids()
    versions = select(Base.id, Base.warehouse_id, Base.subwarehouse_id, Base.imported_at,
                      func.row_number().over(partition_by=location, order_by=Base.id).label("version")).subquery()
    live_lines = Line.__table__.join(current, current.c.id == Line.stock_import_id)
    sku_counts = dict(db.execute(select(Line.stock_import_id, func.count(distinct(Line.code)))
                         .select_from(live_lines).where(Line.deleted_at.is_(None))
                         .group_by(Line.stock_import_id)).all())
    warehouse_skus = dict(db.execute(select(Base.warehouse_id, func.count(distinct(Line.code)))
                             .select_from(live_lines).join(Base, Base.id == current.c.id)
                             .where(Line.deleted_at.is_(None)).group_by(Base.warehouse_id)).all())
    valuations = defaultdict(dict)
    for base_id, currency, total in db.execute(select(Line.stock_import_id, Line.currency, func.sum(Line.quantity * Line.unit_cost))
                                              .select_from(live_lines).where(Line.deleted_at.is_(None))
                                              .group_by(Line.stock_import_id, Line.currency)):
        valuations[base_id][currency] = total

    locations = defaultdict(list)
    for base in db.execute(select(versions).join(current, current.c.id == versions.c.id)):
        locations[base.warehouse_id].append({
            "subwarehouse_id": base.subwarehouse_id, "base_id": base.id, "version": base.version,
            "imported_at": _utc_iso(base.imported_at), "skus": sku_counts.get(base.id, 0),
            "valuation": valuations[base.id],
        })

    subwarehouse_counts = dict(db.execute(select(Subwarehouse.warehouse_id, func.count())
                                   .group_by(Subwarehouse.warehouse_id)).all())
    result = []
    for warehouse_id in db.scalars(select(Warehouse.id).order_by(Warehouse.id)):
        warehouse_locations = locations[warehouse_id]
        totals_by_currency = defaultdict(list)
        for stock in warehouse_locations:
            for currency, total in stock["valuation"].items():
                totals_by_currency[currency].append(total)
        result.append({"warehouse_id": warehouse_id, "locations": warehouse_locations,
                       "total_locations": 1 + subwarehouse_counts.get(warehouse_id, 0),
                       "skus": warehouse_skus.get(warehouse_id, 0),
                       "valuation": {currency: math.fsum(totals) for currency, totals in totals_by_currency.items()}})
    return result


@router.post("/preview")
def preview_stock_import(file: UploadFile = File(...), warehouse_id: int = 0, subwarehouse_id: int | None = None,
                         db: Session = Depends(get_db)):
    warehouse, sub = _validate_location(db, warehouse_id, subwarehouse_id)
    if not warehouse.active or (sub is not None and not sub.active):
        raise HTTPException(400, "El almacén o subalmacén seleccionado está inactivo.")
    lines, errors = _read_stock_file(file)
    current = current_stock_base(db, warehouse_id, subwarehouse_id)
    skus = len({_code_key(line["code"]) for line in lines})
    changes = merge_with_master(load_products(db), lines, available_stock_lines(db, current.id) if current else ())
    missing = sorted(changes["missing"], key=lambda item: -abs(item["before"]))
    current_version = {"id": current.id, "version": _version_count(db, warehouse_id, subwarehouse_id,
                                                                     through_id=current.id)} if current else None
    return {"lines": len(lines), "skus": skus,
            "error_count": len(errors), "errors": errors[:30],
            **merge_counts(changes), "kept_families": changes["kept"][:PREVIEW_ROWS],
            "new": [{field: line[field] for field in ("code", "description", "family", "quantity")}
                    for line in changes["new"][:PREVIEW_ROWS]],
            "stock": sorted(changes["stock"], key=lambda item: -abs(item["after"] - item["before"]))[:PREVIEW_ROWS],
            "prices": sorted(changes["prices"], key=lambda item: not item["jump"])[:PREVIEW_ROWS],
            "price_jumps": sum(item["jump"] for item in changes["prices"]),
            "unit_count": len(changes["units"]), "units": changes["units"][:PREVIEW_ROWS],
            "missing_count": len(missing), "missing_with_stock": sum(abs(item["before"]) > 1e-9 for item in missing),
            "missing": missing[:PREVIEW_ROWS],
            "current_base": current_version, "next_version": _version_count(db, warehouse_id, subwarehouse_id) + 1}


@router.post("")
def import_stock(request: Request, file: UploadFile = File(...), warehouse_id: int = 0, subwarehouse_id: int | None = None,
                 import_name: str = "", expected_current_id: int | None = None, expected_version: int | None = None,
                 db: Session = Depends(get_db)):
    lines, errors = _read_stock_file(file)
    if errors:
        raise HTTPException(400, f"No se pudo procesar el Excel: {'; '.join(errors[:10])}")
    _begin_stock_write(db)
    warehouses = _lock_warehouses(db, (warehouse_id,))
    warehouse, sub = _validate_location(db, warehouse_id, subwarehouse_id, writable=True, warehouse=warehouses.get(warehouse_id))
    _ensure_no_plan_counting(db, request, warehouse_id, subwarehouse_id)
    current = current_stock_base(db, warehouse_id, subwarehouse_id, lock=True)
    if expected_current_id is not None and expected_current_id != (current.id if current else 0):
        raise HTTPException(409, "Cambió la base vigente. Valida el archivo otra vez antes de confirmar.")
    if expected_version is not None:
        versions = _version_count(db, warehouse_id, subwarehouse_id)
        if expected_version != versions + 1:
            raise HTTPException(409, "Cambió el historial de la ubicación. Valida el archivo otra vez.")

    products = load_products(db)
    changes = merge_with_master(products, lines, available_stock_lines(db, current.id) if current else ())
    name = (import_name.strip() or file.filename or "Carga de stock")[:150]
    base = Base(warehouse_id=warehouse_id, subwarehouse_id=subwarehouse_id, import_name=name, is_current=False)
    db.add(base)
    try:
        db.flush()
        db.add_all([Line(stock_import_id=base.id, **data) for data in lines])
        save_products(db, products, lines)
        _set_current(db, warehouse_id, subwarehouse_id, base.id)
        base_id = base.id
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "La carga coincide con otro cambio de productos. Revisa los códigos y vuelve a validar el archivo.") from exc
    return {"import_id": base_id, "added": len(lines), "errors": [], **merge_counts(changes),
            "warehouse": f"{warehouse.name} / {sub.name}" if sub else warehouse.name}


@router.post("/delete")
def delete_stock_bases(payload: schemas.StockBaseDeletionIn, request: Request, db: Session = Depends(get_db)):
    _begin_stock_write(db)
    ids = set(payload.ids)
    warehouse_ids = db.scalars(select(distinct(Base.warehouse_id)).where(Base.id.in_(ids))).all()
    _lock_warehouses(db, warehouse_ids)
    bases = db.scalars(select(Base).where(Base.id.in_(ids)).order_by(Base.id).with_for_update()).all()
    if len(bases) != len(ids):
        raise HTTPException(404, "Alguna de las bases seleccionadas no existe.")
    active_bases = [base for base in bases if base.deleted_at is None]
    locations = {(base.warehouse_id, base.subwarehouse_id) for base in active_bases}
    current_bases = []
    for warehouse_id, subwarehouse_id in locations:
        current = current_stock_base(db, warehouse_id, subwarehouse_id, lock=True)
        if current is not None and current.id in ids:
            _ensure_no_plan_counting(db, request, warehouse_id, subwarehouse_id)
            current_bases.append(current)
    if payload.current_ids is not None:
        expected = set(payload.current_ids) & {base.id for base in active_bases}
        if expected != {base.id for base in current_bases}:
            raise HTTPException(409, "Cambió la vigencia de las bases seleccionadas. Revisa el historial y vuelve a confirmar.")
    for current in current_bases:
        _set_current(db, current.warehouse_id, current.subwarehouse_id, None)
    timestamp = models.utcnow()
    for base in active_bases:
        base.deleted_at = timestamp
        base.deleted_by = request.state.user.username
        base.is_current = False
    db.commit()
    return {"deleted": len(active_bases)}


@router.get("/{base_id}/lines")
def stock_import_lines(base_id: int, db: Session = Depends(get_db)):
    _base_or_404(db, base_id)
    return [_line_data(line, with_id=True) for line in available_stock_lines(db, base_id)]


@router.get("/{base_id}")
def stock_base_detail(base_id: int, db: Session = Depends(get_db)):
    base = _base_or_404(db, base_id)
    bases = _bases(db, base.warehouse_id, base.subwarehouse_id)
    return {"base": next(item for item in bases if item["id"] == base_id),
            "current_base": next((item for item in bases if item["is_current"]), None),
            "lines": [_line_data(line, with_id=True) for line in available_stock_lines(db, base_id)]}


@router.post("/{base_id}/activate")
def activate_stock_base(base_id: int, request: Request, db: Session = Depends(get_db)):
    base, warehouse = _lock_base(db, base_id)
    _validate_location(db, base.warehouse_id, base.subwarehouse_id, writable=True, warehouse=warehouse)
    _ensure_no_plan_counting(db, request, base.warehouse_id, base.subwarehouse_id)
    if not db.scalar(select(Line.id).where(Line.stock_import_id == base_id, Line.deleted_at.is_(None)).limit(1).with_for_update()):
        raise HTTPException(409, "La base debe tener al menos una línea para activarse.")
    # Una base antigua puede traer la línea que el SKU tenía entonces: vuelve con la del sistema.
    products = load_products(db)
    for line in available_stock_lines(db, base_id):
        family = system_family(products.get(_code_key(line.code)))
        if family and line.family != family:
            line.family = family
    _set_current(db, base.warehouse_id, base.subwarehouse_id, base_id)
    db.commit()
    return {"id": base_id}


@router.post("/{base_id}/lines", status_code=201)
def add_stock_line(base_id: int, payload: schemas.StockLineIn, request: Request, db: Session = Depends(get_db)):
    _editable_base(db, base_id, request)
    product = db.get(Product, payload.product_id)
    if product is None:
        raise HTTPException(404, "SKU no encontrado en el maestro de productos.")
    unit = payload.unit.strip()
    if not unit or not math.isfinite(payload.quantity * payload.unit_cost):
        raise HTTPException(422, "Indica una unidad y un total valorizado válidos.")
    location = payload.location.strip()
    lot = payload.lot.strip()
    if db.scalar(select(Line.id).where(Line.stock_import_id == base_id, Line.code == product.code,
                                        Line.location_code == location, Line.lot == lot,
                                        Line.deleted_at.is_(None)).limit(1).with_for_update()):
        raise HTTPException(409, "Ya existe ese SKU en la misma ubicación y lote.")
    line = Line(stock_import_id=base_id, code=product.code, family=product.family, description=product.description,
                unit=unit, quantity=payload.quantity, unit_cost=payload.unit_cost, currency=payload.currency,
                location_code=location, lot=lot)
    db.add(line)
    db.flush()
    result = _line_data(line, with_id=True)
    db.commit()
    return result


@router.delete("/{base_id}/lines/{line_id}", status_code=204)
def delete_stock_line(base_id: int, line_id: int, request: Request, db: Session = Depends(get_db)):
    _editable_base(db, base_id, request)
    line = db.get(Line, line_id, with_for_update=True)
    if line is None or line.stock_import_id != base_id:
        raise HTTPException(404, "Línea de stock no encontrada en esta base.")
    if line.deleted_at is None:
        line.deleted_at = models.utcnow()
        db.commit()


@router.delete("/{base_id}/lines/{line_id}/sku")
def remove_stock_sku(base_id: int, line_id: int, request: Request, db: Session = Depends(get_db)):
    _editable_base(db, base_id, request)
    line = db.get(Line, line_id, with_for_update=True)
    if line is None or line.stock_import_id != base_id:
        raise HTTPException(404, "SKU no encontrado en esta base.")
    result = db.execute(update(Line).where(Line.stock_import_id == base_id, Line.code == line.code,
                                           Line.deleted_at.is_(None)).values(deleted_at=models.utcnow()))
    db.commit()
    return {"deleted": result.rowcount}
