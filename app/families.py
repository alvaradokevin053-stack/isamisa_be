"""Líneas de producto (Data Maestras): listado, líneas nuevas, cambio de línea en bloque, historial y Excel.

Un cambio hecho aquí impacta el maestro y las bases de stock vigentes de todas las ubicaciones, y queda fijo
(`family_override`): ninguna carga posterior lo revierte. Las bases históricas no se tocan.

No se cambia un SKU si eso alteraría un inventario en curso: los que están en una toma abierta se corrigen desde la toma, y
los de un plan abierto solo pasan entre líneas pendientes, para que ninguno quede sin contar ni se cuente dos veces.
"""
from collections import defaultdict
from io import BytesIO
import unicodedata

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import models, plans
from .database import get_db
from .stock import _code_key, _header, _lock_warehouses, current_stock_ids, load_products

router = APIRouter(prefix="/api/families")
Product, StockLine, Family, Change = models.Product, models.StockLine, models.ProductFamily, models.ProductFamilyChange
CHUNK = 500
SAMPLE = 100


class FamilyIn(BaseModel):
    name: str = Field(max_length=100)


class ChangeIn(BaseModel):
    """Los SKU elegidos (`ids`) o, con `all_filtered`, todos los que cumplen la búsqueda y la línea."""
    ids: list[int] = Field(default=[], max_length=5000)
    all_filtered: bool = False
    q: str = Field(default="", max_length=120)
    source: str | None = Field(default=None, max_length=100)
    family: str = Field(max_length=100)
    new_line: bool = False
    reason: str = Field(default="", max_length=300)
    dry_run: bool = False


def chunks(values):
    values = list(values)
    return (values[index:index + CHUNK] for index in range(0, len(values), CHUNK))


# ---------- Nombres ----------

def plain_family(value) -> str:
    """Nombre de línea sin mayúsculas ni tildes, para no registrar dos veces la misma línea."""
    text = unicodedata.normalize("NFD", plans.family_key(value))
    return "".join(char for char in text if not unicodedata.combining(char))


def valid_new_family(requested: str, registered) -> str:
    name = " ".join(requested.split()).upper()  # Como las líneas que llegan del ERP.
    if len(name) < 2 or not any(char.isalnum() for char in name) or plain_family(name) == plain_family(plans.NO_FAMILY):
        raise HTTPException(422, "Escribe un nombre válido para la línea nueva (al menos 2 caracteres).")
    existing = next((family for family in registered if plain_family(family) == plain_family(name)), None)
    if existing:
        raise HTTPException(409, f"La línea {existing} ya está registrada. Elígela de la lista.")
    return name


def registered_families(db: Session) -> dict[str, str]:
    """Líneas del maestro y las creadas aquí que todavía no tienen SKU."""
    names = {}
    for source in (select(Product.family).distinct(), select(Family.name)):
        for family in db.scalars(source):
            if plans.family_key(family) != plans.family_key(""):
                names.setdefault(plans.family_key(family), plans.family_name(family))
    return names


def raw_names(db: Session, family: str) -> list[str]:
    """Formas en que está escrita una línea en el maestro (espacios o mayúsculas distintas)."""
    wanted = plans.family_key(family)
    return [name for name in db.scalars(select(Product.family).distinct()) if plans.family_key(name) == wanted]


# ---------- Consultas ----------

def current_lines(*columns):
    current = current_stock_ids()
    return select(*columns).join(current, current.c.id == StockLine.stock_import_id).where(StockLine.deleted_at.is_(None))


def family_rows(db: Session) -> list[dict]:
    names = registered_families(db)
    rows = {key: {"family": name, "skus": 0, "with_stock": 0, "values": {}} for key, name in names.items()}
    family_of = {}
    for code, family in db.execute(select(Product.code, Product.family)):
        key = plans.family_key(family)
        family_of[_code_key(code)] = key
        rows.setdefault(key, {"family": plans.family_name(family), "skus": 0, "with_stock": 0, "values": {}})["skus"] += 1
    quantities, values = defaultdict(float), defaultdict(lambda: defaultdict(float))
    for code, currency, quantity, total in db.execute(current_lines(
            StockLine.code, StockLine.currency, func.sum(StockLine.quantity),
            func.sum(StockLine.quantity * StockLine.unit_cost)).group_by(StockLine.code, StockLine.currency)):
        key = family_of.get(_code_key(code))
        if key is not None:
            quantities[_code_key(code)] += quantity or 0
            values[key][currency or "PEN"] += total or 0
    for code, quantity in quantities.items():
        rows[family_of[code]]["with_stock"] += abs(quantity) > 1e-9
    for key, totals in values.items():
        rows[key]["values"] = {currency: round(total, 2) for currency, total in totals.items() if abs(total) >= 0.005}
    return sorted(rows.values(), key=lambda row: (row["family"] != plans.NO_FAMILY, row["family"].casefold()))


def product_filter(db: Session, q: str, source: str | None):
    statement = select(Product)
    if source is not None and source.strip():
        statement = statement.where(Product.family.in_(raw_names(db, source)))
    for word in q.split():
        term = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        statement = statement.where(or_(*(column.ilike(term, escape="\\") for column in (
            Product.code, Product.description, Product.family, Product.brand, Product.alternate_code))))
    return statement


def change_out(row) -> dict:
    return {"id": row.id, "code": row.code, "description": row.description, "from_family": plans.family_name(row.from_family),
            "to_family": row.to_family, "reason": row.reason, "origin": row.origin, "created_by": row.created_by,
            "created_at": plans.iso(row.created_at)}


@router.get("")
def list_families(db: Session = Depends(get_db)):
    return {"families": family_rows(db)}


@router.get("/products")
def family_products(q: str = "", family: str | None = None, page: int = 1, page_size: int = 10, db: Session = Depends(get_db)):
    page, page_size = max(1, page), min(max(1, page_size), 100)
    statement = product_filter(db, q, family)
    total = db.scalar(select(func.count()).select_from(statement.subquery()))
    products = db.scalars(statement.order_by(Product.description, Product.id).offset((page - 1) * page_size).limit(page_size)).all()
    stock = defaultdict(float)
    for code, quantity in db.execute(current_lines(StockLine.code, func.sum(StockLine.quantity)).where(
            StockLine.code.in_([product.code for product in products])).group_by(StockLine.code)):
        stock[_code_key(code)] += quantity or 0
    return {"total": total, "rows": [{
        "id": product.id, "code": product.code, "description": product.description, "family": plans.family_name(product.family),
        "unit": product.unit, "stock": stock.get(_code_key(product.code), 0), "active": product.active} for product in products]}


@router.get("/changes")
def list_changes(q: str = "", page: int = 1, page_size: int = 10, db: Session = Depends(get_db)):
    page, page_size = max(1, page), min(max(1, page_size), 100)
    statement = select(Change)
    for word in q.split():
        statement = statement.where(or_(*(column.icontains(word, autoescape=True) for column in (
            Change.code, Change.description, Change.from_family, Change.to_family, Change.created_by))))
    total = db.scalar(select(func.count()).select_from(statement.subquery()))
    rows = db.scalars(statement.order_by(Change.id.desc()).offset((page - 1) * page_size).limit(page_size))
    return {"total": total, "rows": [change_out(row) for row in rows]}


# ---------- Líneas nuevas ----------

@router.post("", status_code=201)
def create_family(payload: FamilyIn, request: Request, db: Session = Depends(get_db)):
    plans.begin_write(db)
    name = valid_new_family(payload.name, registered_families(db).values())
    db.add(Family(name=name, created_by=request.state.user.username))
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, f"La línea {name} ya está registrada.") from exc
    return {"family": name}


@router.post("/delete", status_code=204)
def delete_family(payload: FamilyIn, db: Session = Depends(get_db)):
    """Quita una línea creada por error. Una línea con SKU no se elimina: primero se cambian sus SKU."""
    plans.begin_write(db)
    if raw_names(db, payload.name):
        raise HTTPException(409, "La línea tiene SKU. Pásalos a otra línea antes de eliminarla.")
    row = next((item for item in db.scalars(select(Family)) if plans.family_key(item.name) == plans.family_key(payload.name)), None)
    if row is None:
        raise HTTPException(404, "Línea no encontrada.")
    db.delete(row)
    db.commit()


# ---------- Cambio de línea ----------

def inventory_blocks(db: Session, moves) -> dict[int, str]:
    """SKU que no pueden cambiar ahora porque alterarían un inventario en curso, con el motivo.

    `moves` son pares (producto, línea destino): cada SKU puede ir a una línea distinta.
    """
    blocked, wanted = {}, {product.id for product, _ in moves}
    for product_id, number in db.execute(select(models.AuditLine.product_id, models.Audit.number).join(
            models.Audit, models.Audit.id == models.AuditLine.audit_id).where(models.Audit.status.in_(plans.OPEN_AUDIT))):
        if product_id in wanted:
            blocked.setdefault(product_id, f"Está en la toma {number}: cambia su línea desde la toma.")
    by_code = {_code_key(product.code): (product, family) for product, family in moves}
    for plan in db.scalars(select(models.InventoryPlan).where(models.InventoryPlan.status.in_(plans.OPEN_PLAN))):
        status = {plans.family_key(line.family): line.status for line in plans.plan_lines(db, plan.id)}
        _, stocked = plans.stock_universe(db, plan.warehouse_id, plan.subwarehouse_id)
        for key, entry in stocked.items():
            origin = status.get(key)
            if not origin:
                continue
            for code in entry["skus"]:
                product, family = by_code.get(_code_key(code), (None, None))
                if product is None:
                    continue
                pending = status.get(plans.family_key(family)) == "PENDIENTE"
                if origin == "PENDIENTE" and not pending:
                    blocked.setdefault(product.id, f"Falta contarlo en el plan {plan.number} y la línea {family} no está pendiente en ese plan: quedaría sin contar.")
                elif origin != "PENDIENTE" and pending:
                    blocked.setdefault(product.id, f"Su línea ya pasó en el plan {plan.number}: en {family} se contaría otra vez.")
    return blocked


def refresh_pending_lines(db: Session, codes):
    """Las líneas por contar de los planes abiertos muestran los SKU y el valorizado de su línea ya corregida."""
    for plan in db.scalars(select(models.InventoryPlan).where(models.InventoryPlan.status.in_(plans.OPEN_PLAN))):
        _, stocked = plans.stock_universe(db, plan.warehouse_id, plan.subwarehouse_id)
        if not any(_code_key(code) in codes for entry in stocked.values() for code in entry["skus"]):
            continue
        for line in plans.plan_lines(db, plan.id):
            if line.status == "PENDIENTE":
                entry = stocked.get(plans.family_key(line.family))
                line.sku_count = len(entry["skus"]) if entry else 0
                line.values_json = plans.values_json(entry) if entry else "{}"


def record_change(db: Session, product, family: str, reason: str, origin: str, user: str, *, previous=None):
    db.add(Change(product_id=product.id, code=product.code, description=(product.description or "")[:250],
                  from_family=product.family if previous is None else previous, to_family=family, reason=reason[:300], origin=origin,
                  created_by=user))


def lock_for_change(db: Session):
    """Planes y luego almacenes, en ese orden: nadie inicia una línea ni carga stock mientras se cambian los SKU."""
    plans.begin_write(db)
    db.scalars(select(models.InventoryPlan).where(models.InventoryPlan.status.in_(plans.OPEN_PLAN))
               .order_by(models.InventoryPlan.id).with_for_update()).all()
    _lock_warehouses(db, db.scalars(select(models.Warehouse.id)).all())


def apply_changes(db: Session, moves, reason: str, origin: str, user: str) -> int:
    """Cambia la línea en el maestro y en las bases vigentes de todas las ubicaciones. Devuelve los registros de stock."""
    groups = defaultdict(list)
    for product, family in moves:
        record_change(db, product, family, reason, origin, user)
        groups[family].append((product.id, product.code))
    db.flush()
    current = db.scalars(select(current_stock_ids().c.id)).all()
    # Sin sincronizar los objetos ya leídos en cada actualización: con miles de SKU tomaría varios segundos.
    rows, direct = 0, {"synchronize_session": False}
    for family, members in groups.items():
        for chunk in chunks(members):
            db.execute(update(Product).where(Product.id.in_([key for key, _ in chunk])).values(family=family, family_override=family),
                       execution_options=direct)
            rows += db.execute(update(StockLine).where(
                StockLine.stock_import_id.in_(current), StockLine.code.in_([code for _, code in chunk]), StockLine.deleted_at.is_(None),
            ).values(family=family), execution_options=direct).rowcount
    db.expire_all()  # Lo ya leído se vuelve a consultar con la línea nueva.
    refresh_pending_lines(db, {_code_key(code) for members in groups.values() for _, code in members})
    return rows


@router.post("/change")
def change_family(payload: ChangeIn, request: Request, db: Session = Depends(get_db)):
    if payload.dry_run:
        reason = ""
    else:
        reason = plans.clean_reason(payload.reason, 5, "el motivo del cambio de línea")
        lock_for_change(db)
    names = registered_families(db)
    if payload.new_line:
        family = valid_new_family(payload.family, names.values())
    else:
        family = names.get(plans.family_key(payload.family))
        if not family:
            raise HTTPException(404, "Elige una de las líneas registradas o crea una nueva.")
    if payload.all_filtered:
        if not payload.q.strip() and not (payload.source or "").strip():
            raise HTTPException(422, "Filtra por línea o por texto antes de elegir todos los SKU.")
        products = db.scalars(product_filter(db, payload.q, payload.source).order_by(Product.id)).all()
    else:
        products = [product for ids in chunks(dict.fromkeys(payload.ids))
                    for product in db.scalars(select(Product).where(Product.id.in_(ids)))]
    if not products:
        raise HTTPException(422, "Elige al menos un SKU.")
    moving = [product for product in products if plans.family_key(product.family) != plans.family_key(family)]
    blocked = inventory_blocks(db, [(product, family) for product in moving]) if moving else {}
    allowed = [product for product in moving if product.id not in blocked]
    result = {"family": family, "selected": len(products), "changed": len(allowed), "same": len(products) - len(moving),
              "blocked_count": len(blocked), "blocked": [
                  {"code": product.code, "description": product.description, "reason": blocked[product.id]}
                  for product in moving if product.id in blocked][:SAMPLE], "stock_rows": 0}
    if payload.dry_run:
        return result
    if not allowed:
        raise HTTPException(409, "Ningún SKU se puede cambiar ahora. " + (
            result["blocked"][0]["reason"] if blocked else f"Ya pertenecen a la línea {family}."))
    if payload.new_line:
        db.add(Family(name=family, created_by=request.state.user.username))
    result["stock_rows"] = apply_changes(db, [(product, family) for product in allowed], reason, "Data Maestras", request.state.user.username)
    db.commit()
    return result


def change_product_family(db: Session, product, requested: str, user: str):
    """Cambio de línea al editar un producto: misma regla que el cambio en bloque. Quien llama ya bloqueó y confirma."""
    family = registered_families(db).get(plans.family_key(requested))
    if not family:
        raise HTTPException(404, "La línea no está registrada. Créala en la pestaña Líneas.")
    reason = inventory_blocks(db, [(product, family)]).get(product.id)
    if reason:
        raise HTTPException(409, reason)
    apply_changes(db, [(product, family)], "Edición del producto", "Catálogo", user)


# ---------- Cambio con Excel ----------

SHEET_COLUMNS = {"code": ("codigo", "codigosku", "sku", "code"), "new": ("lineanueva", "nuevalinea"), "family": ("linea", "familia")}


def read_changes(file: UploadFile) -> list[tuple[int, str, str]]:
    """Filas (número, código, línea) con línea indicada. Las que la dejan vacía no cambian nada."""
    try:
        book = load_workbook(BytesIO(file.file.read()), read_only=True, data_only=True)
        try:
            rows = list(book.worksheets[0].iter_rows(values_only=True))
        finally:
            book.close()
    except Exception as exc:
        raise HTTPException(400, "No se pudo leer el archivo. Sube un Excel .xlsx.") from exc
    headers = [_header(value) for value in (rows[0] if rows else ())]
    found = {key: next((headers.index(name) for name in names if name in headers), None) for key, names in SHEET_COLUMNS.items()}
    target = found["new"] if found["new"] is not None else found["family"]
    if found["code"] is None or target is None:
        raise HTTPException(400, "El Excel debe tener las columnas CODIGO y LINEA NUEVA. Descarga la plantilla.")
    result = []
    for number, row in enumerate(rows[1:], 2):
        code, family = (row[index] if index < len(row) else None for index in (found["code"], target))
        code = int(code) if isinstance(code, float) and code.is_integer() else code
        family = " ".join(str(family if family is not None else "").split())
        if family:
            result.append((number, str(code if code is not None else "").strip(), family))
    return result


@router.post("/import")
def import_changes(request: Request, file: UploadFile = File(...), reason: str = Form(""), confirm: bool = Form(False),
                   allow_new: bool = Form(False), db: Session = Depends(get_db)):
    """Cambio de línea masivo desde un Excel. Sin `confirm` solo muestra qué pasaría; no guarda nada."""
    rows = read_changes(file)
    if not rows:
        raise HTTPException(422, "No hay cambios en el archivo: escribe la línea en la columna LINEA NUEVA.")
    if confirm:
        reason = plans.clean_reason(reason, 5, "el motivo del cambio de línea")
        lock_for_change(db)
    products = load_products(db)
    names = {plain_family(name): name for name in registered_families(db).values()}
    new_names, targets, repeated, errors = {}, {}, set(), []
    for number, code, requested in rows:
        key, plain = _code_key(code), plain_family(requested)
        product = products.get(key)
        if product is None:
            errors.append({"row": number, "message": f"El SKU {code} no existe en el maestro." if code else "Falta el código."})
            continue
        family = names.get(plain) or new_names.get(plain)
        if not family:
            try:
                if len(requested) > 100:
                    raise HTTPException(422, "El nombre de la línea supera los 100 caracteres.")
                family = new_names[plain] = valid_new_family(requested, ())
            except HTTPException as exc:
                errors.append({"row": number, "message": f"{code}: {exc.detail}"})
                continue
        if key in targets and targets[key][1] != family:
            repeated.add(key)
            errors.append({"row": number, "message": f"{product.code} está repetido con líneas distintas: no se cambia."})
        targets.setdefault(key, (product, family))
    moves = [move for key, move in targets.items() if key not in repeated]
    moving = [(product, family) for product, family in moves if plans.family_key(product.family) != plans.family_key(family)]
    same = len(moves) - len(moving)
    blocked = inventory_blocks(db, moving) if moving else {}
    allowed = [(product, family) for product, family in moving if product.id not in blocked]
    totals = defaultdict(int)
    for _, family in allowed:
        totals[family] += 1
    created = sorted(name for name in new_names.values() if totals[name])
    result = {"changed": len(allowed), "same": same,
              "families": [{"family": family, "skus": count, "new": family in created}
                           for family, count in sorted(totals.items(), key=lambda item: -item[1]) if count],
              "new_families": created, "error_count": len(errors), "errors": errors[:SAMPLE], "blocked_count": len(blocked),
              "blocked": [{"code": product.code, "description": product.description, "reason": blocked[product.id]}
                          for product, _ in moving if product.id in blocked][:SAMPLE], "stock_rows": 0}
    if not confirm:
        return result
    if not allowed:
        raise HTTPException(409, "Ningún SKU del archivo se puede cambiar ahora.")
    if created and not allow_new:
        raise HTTPException(409, f"El archivo crea líneas nuevas: {', '.join(created[:5])}. Revísalas y confírmalas.")
    db.add_all([Family(name=name, created_by=request.state.user.username) for name in created])
    result["stock_rows"] = apply_changes(db, allowed, reason, "Excel de líneas", request.state.user.username)
    db.commit()
    return result


@router.get("/template")
def changes_template(q: str = "", family: str | None = None, db: Session = Depends(get_db)):
    """Plantilla llena con los productos del filtro: solo se escribe la columna LINEA NUEVA."""
    products = db.execute(product_filter(db, q, family).with_only_columns(Product.code, Product.description, Product.family)
                          .order_by(Product.family, Product.description)).all()
    names = sorted(registered_families(db).values(), key=str.casefold)
    book = Workbook(write_only=True)
    # Lista desplegable con las líneas registradas; también admite escribir una nueva.
    options = DataValidation(type="list", formula1=f"Líneas!$A$2:$A${len(names) + 1}", allow_blank=True, showErrorMessage=False)
    options.add(f"D2:D{len(products) + 1}")
    add_sheet(book, "Cambios", [("CODIGO", 16), ("DESCRIPCIÓN", 56), ("LINEA ACTUAL", 30), ("LINEA NUEVA", 30)],
              ((code, description, plans.family_name(current), None) for code, description, current in products),
              validation=options if names and products else None)
    add_sheet(book, "Líneas", [("LINEAS REGISTRADAS", 36)], ([name] for name in names))
    return excel_response(book, "Cambio_de_Lineas_ISAMISA.xlsx")


# ---------- Excel ----------

def excel_response(book, filename: str) -> StreamingResponse:
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return StreamingResponse(buffer, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def add_sheet(book, title, columns, rows, validation=None):
    sheet = book.create_sheet(title)
    if validation:
        sheet.data_validations.append(validation)
    for index, (_, width) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A2"
    header = []
    for label, _ in columns:
        cell = WriteOnlyCell(sheet, value=label)
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0B2E4D")
        header.append(cell)
    sheet.append(header)
    count = 1
    for row in rows:
        values = []
        for value in row:
            if isinstance(value, str) and value.startswith("="):  # Texto, nunca fórmula.
                cell = WriteOnlyCell(sheet, value=value)
                cell.data_type = "s"
                value = cell
            values.append(value)
        sheet.append(values)
        count += 1
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{count}"


@router.get("/export")
def export_families(db: Session = Depends(get_db)):
    """Excel con todo el maestro (sin límite de filas), el resumen por línea y el historial de cambios."""
    stock = defaultdict(float)
    for code, quantity in db.execute(current_lines(StockLine.code, func.sum(StockLine.quantity)).group_by(StockLine.code)):
        stock[_code_key(code)] += quantity or 0
    book = Workbook(write_only=True)
    add_sheet(book, "Productos", [("CODIGO", 16), ("DESCRIPCIÓN", 56), ("LINEA", 30), ("U.M", 9), ("STOCK VIGENTE", 16),
                                  ("COSTO", 13), ("MONEDA", 10), ("ESTADO", 11)],
              ((code, description, plans.family_name(family), unit, stock.get(_code_key(code), 0), cost or 0, currency or "PEN",
                "Inactivo" if active == 0 else "Activo") for code, description, family, unit, cost, currency, active in db.execute(
                  select(Product.code, Product.description, Product.family, Product.unit, Product.unit_cost, Product.currency,
                         Product.active).order_by(Product.family, Product.description))))
    add_sheet(book, "Líneas", [("LINEA", 34), ("SKU", 10), ("SKU CON STOCK", 16), ("VALORIZADO PEN", 18), ("VALORIZADO USD", 18),
                               ("VALORIZADO EUR", 18)],
              ((row["family"], row["skus"], row["with_stock"], *(row["values"].get(currency, 0) for currency in ("PEN", "USD", "EUR")))
               for row in family_rows(db)))
    add_sheet(book, "Cambios de línea", [("FECHA", 18), ("CODIGO", 16), ("DESCRIPCIÓN", 50), ("LINEA ANTERIOR", 28), ("LINEA NUEVA", 28),
                                         ("MOTIVO", 44), ("ORIGEN", 20), ("USUARIO", 18)],
              ((plans.as_utc(row.created_at).astimezone(plans.LIMA).strftime("%d/%m/%Y %H:%M"), row.code, row.description,
                plans.family_name(row.from_family), row.to_family, row.reason, row.origin, row.created_by)
               for row in db.scalars(select(Change).order_by(Change.id.desc()))))
    return excel_response(book, "Lineas_y_Productos_ISAMISA.xlsx")
