"""Registro de RQ: validación documentaria, cruce con maestros, duplicidad, lectura de QR y carga Excel."""
from io import BytesIO
import json
import re
import uuid
from urllib.parse import parse_qs, urlparse

from fastapi import HTTPException
from openpyxl import load_workbook
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from . import models
from . import rq_models as m
from .rq_common import (
    PRIORITIES, UPLOADS, actor, cell_text, doc_key, dumps, log, norm_key, norm_text, now, parse_date,
    unit_decimals,
)

PLACE_FIELDS = ("warehouse_code", "subwarehouse_code", "sede", "address", "department", "province", "district",
                "responsible", "phone", "area", "cost_center")

# Encabezados reconocidos en la plantilla Excel (se comparan sin tildes, espacios ni símbolos).
EXCEL_COLUMNS = {
    "doc_type": ("tipodocumento", "tipodoc", "tipo"),
    "doc_series": ("serie", "seriegr"),
    "doc_number": ("correlativo", "numero", "numerodocumento", "nrodocumento"),
    "issuer_ruc": ("rucemisor", "emisor"),
    "nt_number": ("nt", "numeront", "notatransferencia", "notadetransferencia"),
    "issue_date": ("fechaemision", "emision"),
    "transfer_start_date": ("fechainiciotraslado", "iniciotraslado"),
    "transfer_reason": ("motivotraslado", "motivo"),
    "related_documents": ("documentosrelacionados", "docsrelacionados"),
    "origin.warehouse_code": ("almacenorigen", "codalmacenorigen", "origen"),
    "origin.subwarehouse_code": ("subalmacenorigen", "codsubalmacenorigen"),
    "origin.sede": ("sedeorigen",),
    "origin.address": ("direccionorigen", "puntopartida", "direccionpartida", "dirpartida"),
    "origin.department": ("departamentoorigen",), "origin.province": ("provinciaorigen",),
    "origin.district": ("distritoorigen",), "origin.responsible": ("responsableorigen",),
    "origin.phone": ("telefonoorigen",),
    "dest.warehouse_code": ("almacendestino", "codalmacendestino", "destino"),
    "dest.subwarehouse_code": ("subalmacendestino", "codsubalmacendestino"),
    "dest.sede": ("sededestino",),
    "dest.address": ("direcciondestino", "puntollegada", "direccionllegada", "dirllegada"),
    "dest.department": ("departamentodestino",), "dest.province": ("provinciadestino",),
    "dest.district": ("distritodestino",), "dest.responsible": ("responsabledestino",),
    "dest.phone": ("telefonodestino",), "dest.area": ("areadestino",), "dest.cost_center": ("centrocostosdestino",),
    "sender.name": ("remitente", "razonsocialremitente"), "sender.ruc": ("rucremitente",),
    "sender.address": ("direccionremitente",),
    "recipient.name": ("destinatario", "razonsocialdestinatario"), "recipient.ruc": ("rucdestinatario",),
    "recipient.address": ("direcciondestinatario",),
    "transport.modality": ("modalidad", "modalidadtransporte"), "transport.carrier": ("transportista",),
    "transport.carrier_ruc": ("ructransportista",), "transport.driver": ("conductor",),
    "transport.license": ("licencia", "licenciaconducir"), "transport.plate": ("placa",),
    "cargo.weight": ("peso", "pesobruto", "pesodocumentario"), "cargo.description": ("descripcioncarga",),
    "requester_area": ("area", "areasolicitante"), "requester_user": ("solicitante", "usuariosolicitante"),
    "cost_center": ("centrocostos", "centrodecostos", "ceco"),
    "priority": ("prioridad",), "required_date": ("fecharequerida",), "observations": ("observaciones",),
    "line.item": ("item", "itemlinea", "nroitem"), "line.line_ref": ("idlinea", "identificadorlinea"),
    "line.code": ("codigo", "codigoproducto", "sku"), "line.description": ("descripcion", "descripcionproducto"),
    "line.unit": ("um", "unidad", "unidadmedida"), "line.qty": ("cantidad", "cantidadsolicitada"),
}
REQUIRED_COLUMNS = ("doc_type", "doc_number", "origin.warehouse_code", "dest.warehouse_code",
                    "line.code", "line.description", "line.unit", "line.qty")
COLUMN_LABELS = {
    "doc_type": "Tipo documento", "doc_series": "Serie", "doc_number": "Correlativo", "nt_number": "NT",
    "origin.warehouse_code": "Almacén origen", "dest.warehouse_code": "Almacén destino",
    "origin.subwarehouse_code": "Subalmacén origen", "dest.subwarehouse_code": "Subalmacén destino",
    "line.code": "Código", "line.description": "Descripción", "line.unit": "UM", "line.qty": "Cantidad",
    "line.item": "Ítem", "priority": "Prioridad", "issue_date": "Fecha emisión", "required_date": "Fecha requerida",
    "transfer_start_date": "Fecha inicio traslado",
}


def blank_document() -> dict:
    return {
        "doc_type": "GR", "doc_series": "", "doc_number": "", "issuer_ruc": "", "nt_number": "", "issue_date": "",
        "transfer_start_date": "", "transfer_reason": "", "related_documents": "",
        "origin": {}, "dest": {}, "sender": {}, "recipient": {}, "transport": {}, "cargo": {},
        "requester_area": "", "requester_user": "", "cost_center": "", "priority": "NORMAL", "required_date": "",
        "observations": "", "lines": [],
    }


def _resolve_place(db: Session, place: dict, label: str, errors: list):
    code = norm_text(place.get("warehouse_code"))
    warehouse = sub = None
    if not code:
        errors.append({"field": f"{label}.warehouse_code", "message": f"Indica el almacén de {label_name(label)}."})
        return None, None
    warehouse = db.scalar(select(models.Warehouse).where(models.Warehouse.code == code))
    if warehouse is None:
        errors.append({"field": f"{label}.warehouse_code",
                       "message": f"El almacén {code} de {label_name(label)} no existe en el maestro."})
        return None, None
    sub_code = norm_text(place.get("subwarehouse_code"))
    if sub_code:
        sub = db.scalar(select(models.Subwarehouse).where(
            models.Subwarehouse.warehouse_id == warehouse.id,
            or_(models.Subwarehouse.code == sub_code, models.Subwarehouse.name == sub_code)))
        if sub is None:
            errors.append({"field": f"{label}.subwarehouse_code",
                           "message": f"El subalmacén {sub_code} no pertenece al almacén {code}."})
    return warehouse, sub


def label_name(label: str) -> str:
    return "origen" if label == "origin" else "destino"


def _snapshot(place: dict, warehouse, sub) -> dict:
    data = {key: norm_text(place.get(key)) for key in PLACE_FIELDS}
    if warehouse:
        data.update(warehouse_code=warehouse.code, warehouse_name=warehouse.name)
    if sub:
        data.update(subwarehouse_code=sub.code, subwarehouse_name=sub.name)
    return data


def validate_document(db: Session, raw: dict) -> tuple[dict, list[dict]]:
    """Valida un documento GR/NT y devuelve (documento normalizado, errores). No inventa datos ausentes."""
    doc = blank_document()
    doc.update({key: value for key, value in raw.items() if key in doc})
    errors: list[dict] = []
    doc_type = norm_text(doc["doc_type"]).upper()
    doc_type = {"09": "GR", "GUIA": "GR", "GUIAREMISION": "GR", "NOTA": "NT", "NOTATRANSFERENCIA": "NT"}.get(
        norm_key(doc_type).upper(), doc_type)
    doc["doc_type"] = doc_type
    if doc_type not in ("GR", "NT"):
        errors.append({"field": "doc_type", "message": "El tipo de documento debe ser GR o NT."})
    for key in ("doc_series", "doc_number", "issuer_ruc", "nt_number", "transfer_reason", "related_documents",
                "requester_area", "requester_user", "cost_center", "observations"):
        doc[key] = norm_text(doc.get(key))
    doc["doc_series"] = doc["doc_series"].upper()
    if doc_type == "NT":
        doc["nt_number"] = doc["nt_number"] or doc["doc_number"]
        doc["doc_number"] = doc["doc_number"] or doc["nt_number"]
    if not doc["doc_number"]:
        errors.append({"field": "doc_number", "message": "Indica el correlativo o número del documento."})
    if doc_type == "GR" and not doc["doc_series"]:
        errors.append({"field": "doc_series", "message": "La guía de remisión requiere serie."})
    for key in ("issue_date", "transfer_start_date", "required_date"):
        try:
            doc[key] = parse_date(doc.get(key))
        except ValueError as error:
            errors.append({"field": key, "message": str(error)})
            doc[key] = ""
    priority = norm_key(doc.get("priority") or "NORMAL").upper()
    doc["priority"] = priority if priority in PRIORITIES else ""
    if not doc["priority"]:
        errors.append({"field": "priority", "message": "Prioridad no válida: usa CRÍTICA, ALTA, NORMAL o BAJA."})
    for group in ("sender", "recipient", "transport", "cargo"):
        doc[group] = {key: norm_text(value) for key, value in (doc.get(group) or {}).items() if norm_text(value)}
    origin_wh, origin_sub = _resolve_place(db, doc.get("origin") or {}, "origin", errors)
    dest_wh, dest_sub = _resolve_place(db, doc.get("dest") or {}, "dest", errors)
    if origin_wh and dest_wh and origin_wh.id == dest_wh.id and (origin_sub.id if origin_sub else None) == (dest_sub.id if dest_sub else None):
        errors.append({"field": "dest.warehouse_code", "message": "El origen y el destino no pueden ser la misma ubicación."})
    doc["origin"] = _snapshot(doc.get("origin") or {}, origin_wh, origin_sub)
    doc["dest"] = _snapshot(doc.get("dest") or {}, dest_wh, dest_sub)
    doc["_ids"] = {"origin": (origin_wh.id if origin_wh else None, origin_sub.id if origin_sub else None),
                   "dest": (dest_wh.id if dest_wh else None, dest_sub.id if dest_sub else None)}
    lines = []
    seen_items = set()
    raw_lines = doc.get("lines") or []
    if not raw_lines:
        errors.append({"field": "lines", "message": "El documento no tiene líneas de productos."})
    codes = {norm_text(line.get("code")) for line in raw_lines}
    products = {product.code: product for product in db.scalars(select(models.Product).where(
        models.Product.code.in_([code for code in codes if code])))}
    for index, line in enumerate(raw_lines, start=1):
        row = line.get("row")
        where = {"row": row} if row else {"line": index}
        code = norm_text(line.get("code"))
        unit = norm_text(line.get("unit")).upper()
        description = norm_text(line.get("description"))
        item_text = cell_text(line.get("item"))
        try:
            item = int(float(item_text)) if item_text else index
        except ValueError:
            errors.append({**where, "field": "line.item", "message": f"Ítem no válido: {item_text}."})
            item = index
        if item in seen_items:
            errors.append({**where, "field": "line.item", "message": f"El ítem {item} está repetido en el documento."})
        seen_items.add(item)
        if not code:
            errors.append({**where, "field": "line.code", "message": "Falta el código del producto."})
        if not unit:
            errors.append({**where, "field": "line.unit", "message": "Falta la unidad de medida."})
        try:
            qty = float(str(line.get("qty")).replace(",", ".")) if line.get("qty") not in (None, "") else None
        except ValueError:
            qty = None
        if qty is None or qty <= 0:
            errors.append({**where, "field": "line.qty", "message": "La cantidad debe ser un número mayor que cero."})
            qty = 0
        elif unit and abs(round(qty, unit_decimals(unit)) - qty) > 1e-9:
            errors.append({**where, "field": "line.qty",
                           "message": f"La unidad {unit} no admite {'decimales' if not unit_decimals(unit) else 'más de 3 decimales'}."})
        product = products.get(code)
        mismatch = []
        if code and product is None:
            mismatch.append("Producto no registrado en el maestro.")
        elif product:
            if not description:
                description = product.description
            elif norm_key(description) != norm_key(product.description):
                mismatch.append(f"Descripción distinta al maestro: {product.description}.")
            if unit and product.unit and unit != product.unit.upper():
                mismatch.append(f"UM del maestro: {product.unit}.")
        if not description:
            errors.append({**where, "field": "line.description", "message": "Falta la descripción del producto."})
        lines.append({
            "item": item, "line_ref": norm_text(line.get("line_ref")) or str(item), "code": code,
            "description": description, "unit": unit, "qty": qty, "product_id": product.id if product else None,
            "family": product.family if product else "", "product_line": product.category if product else "",
            "master_mismatch": " ".join(mismatch), "row": row,
        })
    doc["lines"] = lines
    doc["doc_key"] = doc_key(doc_type, doc["doc_series"], doc["doc_number"]) if doc["doc_number"] else ""
    return doc, errors


def find_existing(db: Session, doc: dict) -> tuple[m.Rq | None, str]:
    """Busca un RQ ya registrado para el documento. Devuelve (rq, 'DUPLICADO' | 'VINCULABLE')."""
    key = doc.get("doc_key")
    if key:
        rq = db.scalar(select(m.Rq).where(m.Rq.doc_key == key))
        if rq:
            return rq, "DUPLICADO"
        linked = db.scalar(select(m.RqDocument).where(m.RqDocument.reference == key))
        if linked:
            return db.get(m.Rq, linked.rq_id), "DUPLICADO"
    nt = norm_text(doc.get("nt_number"))
    if nt:
        # Una orden generada por el MRP se reconoce por su número de RQ o de picking.
        rq = db.scalar(select(m.Rq).where(or_(m.Rq.nt_number == nt, and_(m.Rq.doc_type == "MRP", or_(m.Rq.number == nt, m.Rq.doc_number == nt))),
                                          m.Rq.status != "ANULADO"))
        if rq:
            return rq, "VINCULABLE" if doc.get("doc_type") == "GR" else "DUPLICADO"
    return None, ""


def link_document(db: Session, rq: m.Rq, doc: dict, user, source: str, raw_value=""):
    """Vincula una GR a un RQ existente (registrado por su NT) sin crear un segundo RQ."""
    gr = f"{doc['doc_series']}-{doc['doc_number']}"
    if not rq.gr_number:
        rq.gr_number = gr
        rq.doc_series = rq.doc_series or doc["doc_series"]
    db.add(m.RqDocument(rq_id=rq.id, kind=doc["doc_type"], reference=doc["doc_key"], raw_value=raw_value,
                        filename="", created_by=actor(user)))
    log(db, rq.id, "VINCULO_DOCUMENTO", user, details=f"{doc['doc_type']} {gr} vinculada desde {source}.")


def create_rq(db: Session, doc: dict, user, source: str, *, import_id=None, raw_value="") -> m.Rq:
    origin_ids, dest_ids = doc["_ids"]["origin"], doc["_ids"]["dest"]
    rq = m.Rq(
        number=f"TMP-{uuid.uuid4().hex[:20]}", doc_key=doc["doc_key"], doc_type=doc["doc_type"],
        doc_series=doc["doc_series"], doc_number=doc["doc_number"], issuer_ruc=doc["issuer_ruc"],
        nt_number=doc["nt_number"], gr_number=f"{doc['doc_series']}-{doc['doc_number']}" if doc["doc_type"] == "GR" else "",
        issue_date=doc["issue_date"], transfer_start_date=doc["transfer_start_date"],
        transfer_reason=doc["transfer_reason"], related_documents=doc["related_documents"],
        origin_warehouse_id=origin_ids[0], origin_subwarehouse_id=origin_ids[1],
        dest_warehouse_id=dest_ids[0], dest_subwarehouse_id=dest_ids[1],
        origin_json=dumps(doc["origin"]), dest_json=dumps(doc["dest"]), sender_json=dumps(doc["sender"]),
        recipient_json=dumps(doc["recipient"]), transport_json=dumps(doc["transport"]), cargo_json=dumps(doc["cargo"]),
        document_json=dumps({key: value for key, value in doc.items() if not key.startswith("_")}),
        requester_area=doc["requester_area"], requester_user=doc["requester_user"], cost_center=doc["cost_center"],
        priority=doc["priority"], required_date=doc["required_date"], observations=doc["observations"],
        source=source, import_id=import_id, status="EMITIDO", attention="SIN_ATENDER",
        created_by=actor(user), created_by_id=user.id, created_at=now(),
    )
    db.add(rq)
    db.flush()
    rq.number = f"RQ-{rq.id:06d}"
    for line in doc["lines"]:
        db.add(m.RqLine(
            rq_id=rq.id, item=line["item"], line_ref=line["line_ref"], product_id=line["product_id"],
            code=line["code"], description=line["description"], family=line["family"],
            product_line=line["product_line"], unit=line["unit"], requested_qty=line["qty"],
            master_mismatch=line["master_mismatch"],
        ))
    if raw_value:
        db.add(m.RqDocument(rq_id=rq.id, kind="QR", reference="", raw_value=raw_value, created_by=actor(user)))
    log(db, rq.id, "REGISTRO", user, to_status="EMITIDO",
        details=f"Registro por {source.lower()}: {len(doc['lines'])} líneas.")
    return rq


# ---------------------------------------------------------------- QR

def parse_qr(raw: str) -> dict:
    """Interpreta el QR de una GR o NT. Solo devuelve lo que el código contiene; nunca completa datos ausentes."""
    text = (raw or "").strip()
    if not text:
        raise HTTPException(422, "El QR está vacío.")
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise HTTPException(422, "El QR tiene un formato JSON no válido.")
        if not isinstance(data, dict):
            raise HTTPException(422, "El QR no contiene un documento.")
        return {"format": "JSON", "document": data if data.get("lines") else None,
                "doc_type": norm_text(data.get("doc_type") or data.get("tipo") or "GR").upper(),
                "doc_series": norm_text(data.get("doc_series") or data.get("serie")),
                "doc_number": norm_text(data.get("doc_number") or data.get("numero") or data.get("correlativo")),
                "issuer_ruc": norm_text(data.get("issuer_ruc") or data.get("ruc")),
                "nt_number": norm_text(data.get("nt_number") or data.get("nt"))}
    if re.match(r"^https?://", text, re.I):
        query = {key.lower(): values[0] for key, values in parse_qs(urlparse(text).query).items()}
        series, number = query.get("serie", ""), query.get("numero") or query.get("correlativo", "")
        if series and number:
            return {"format": "URL", "doc_type": "GR", "doc_series": series.upper(), "doc_number": number,
                    "issuer_ruc": query.get("ruc", ""), "nt_number": "", "document": None}
        return {"format": "URL_OPACA", "document": None, "url": text}
    parts = [part.strip() for part in text.split("|")]
    if len(parts) >= 4 and re.fullmatch(r"\d{11}", parts[0]) and parts[1] in ("09", "31"):
        return {"format": "SUNAT", "doc_type": "GR", "issuer_ruc": parts[0], "doc_series": parts[2].upper(),
                "doc_number": parts[3], "nt_number": "", "document": None}
    match = re.fullmatch(r"(?i)NT[\s:\-_#]*([A-Z0-9\-]+)", text)
    if match:
        return {"format": "NT", "doc_type": "NT", "doc_series": "", "doc_number": match.group(1),
                "nt_number": match.group(1), "issuer_ruc": "", "document": None}
    match = re.fullmatch(r"(?i)(?:GR[\s:\-_#]*)?([A-Z]{1,2}[A-Z0-9]{2,3})[\s\-]+(\d{1,10})", text)
    if match:
        return {"format": "SERIE", "doc_type": "GR", "doc_series": match.group(1).upper(),
                "doc_number": match.group(2), "nt_number": "", "issuer_ruc": "", "document": None}
    return {"format": "DESCONOCIDO", "document": None}


# ---------------------------------------------------------------- Excel

def _column_map(header_row) -> tuple[dict, list]:
    aliases = {alias: field for field, names in EXCEL_COLUMNS.items() for alias in names}
    mapping, unknown = {}, []
    for index, value in enumerate(header_row):
        key = norm_key(value)
        if not key:
            continue
        field = aliases.get(key)
        if field and field not in mapping:
            mapping[field] = index
        elif not field:
            unknown.append(cell_text(value))
    return mapping, unknown


def _set(target: dict, field: str, value):
    if "." in field:
        group, key = field.split(".", 1)
        target.setdefault(group, {})[key] = value
    else:
        target[field] = value


def read_workbook(content: bytes) -> tuple[list[dict], list[dict], int]:
    """Agrupa las filas por documento. Devuelve (documentos crudos, errores de estructura, total de filas)."""
    try:
        workbook = load_workbook(BytesIO(content), data_only=True, read_only=True)
    except Exception:
        raise HTTPException(422, "No se pudo leer el archivo. Usa la plantilla .xlsx del módulo.")
    sheet = workbook.worksheets[0]
    rows = sheet.iter_rows(values_only=True)
    header = next(rows, None)
    if not header:
        raise HTTPException(422, "El archivo está vacío.")
    mapping, unknown = _column_map(header)
    missing = [COLUMN_LABELS.get(field, field) for field in REQUIRED_COLUMNS if field not in mapping]
    if missing:
        raise HTTPException(422, f"Faltan columnas obligatorias: {', '.join(missing)}.")
    documents: dict[str, dict] = {}
    structure_errors = []
    total = 0
    for row_number, values in enumerate(rows, start=2):
        if not values or all(value in (None, "") for value in values):
            continue
        total += 1
        header_data, line = {}, {"row": row_number}
        for field, index in mapping.items():
            value = values[index] if index < len(values) else None
            if field.startswith("line."):
                line[field[5:]] = value if field == "line.qty" else cell_text(value)
            elif field in ("issue_date", "transfer_start_date", "required_date"):
                _set(header_data, field, value)
            else:
                _set(header_data, field, cell_text(value))
        doc_type = norm_text(header_data.get("doc_type")).upper()
        key = "|".join([doc_type, norm_text(header_data.get("doc_series")).upper(),
                        norm_text(header_data.get("doc_number")).lstrip("0")])
        document = documents.get(key)
        if document is None:
            document = {"header": header_data, "lines": [], "rows": [], "conflicts": []}
            documents[key] = document
        else:
            for field, value in _flatten(header_data).items():
                previous = _flatten(document["header"]).get(field)
                if value not in (None, "") and previous not in (None, "") and str(previous) != str(value):
                    document["conflicts"].append({"row": row_number, "field": field,
                                                  "message": f"Valor distinto al de la primera fila del documento ({previous})."})
                elif value not in (None, "") and previous in (None, ""):
                    _set(document["header"], field, value)
        document["lines"].append(line)
        document["rows"].append(row_number)
    workbook.close()
    if unknown:
        structure_errors.append({"row": 1, "field": "", "message": f"Columnas no reconocidas (se ignoran): {', '.join(unknown[:8])}."})
    return list(documents.values()), structure_errors, total


def _flatten(data: dict) -> dict:
    flat = {}
    for key, value in data.items():
        if isinstance(value, dict):
            for sub, sub_value in value.items():
                flat[f"{key}.{sub}"] = sub_value
        else:
            flat[key] = value
    return flat


def evaluate_workbook(db: Session, content: bytes) -> dict:
    raw_documents, structure_errors, total = read_workbook(content)
    seen_keys = {}
    results = []
    for raw in raw_documents:
        doc, errors = validate_document(db, {**raw["header"], "lines": raw["lines"]})
        errors = raw["conflicts"] + errors
        for error in errors:
            error.setdefault("row", raw["rows"][0])
            error["column"] = COLUMN_LABELS.get(error.get("field", ""), error.get("field", ""))
        existing, kind = find_existing(db, doc) if doc["doc_key"] else (None, "")
        if existing and kind == "DUPLICADO":
            errors.append({"row": raw["rows"][0], "field": "doc_number", "column": "Correlativo",
                           "message": f"Documento ya registrado en {existing.number}."})
        if doc["doc_key"] in seen_keys:
            errors.append({"row": raw["rows"][0], "field": "doc_number", "column": "Correlativo",
                           "message": "El documento se repite en el archivo con otra agrupación."})
        seen_keys[doc["doc_key"]] = True
        label = f"NT {doc['doc_number']}" if doc["doc_type"] == "NT" else f"GR {doc['doc_series']}-{doc['doc_number']}"
        results.append({
            "doc_key": doc["doc_key"], "label": label, "doc_type": doc["doc_type"], "nt_number": doc["nt_number"],
            "origin": doc["origin"], "dest": doc["dest"], "priority": doc["priority"],
            "lines": len(doc["lines"]), "rows": raw["rows"], "errors": errors,
            "warnings": [f"Ítem {line['item']}: {line['master_mismatch']}" for line in doc["lines"] if line["master_mismatch"]],
            "link_to": existing.number if existing and kind == "VINCULABLE" else None,
            "status": "OBSERVADO" if errors else ("VINCULAR" if existing else "VALIDO"),
            "_doc": doc,
        })
    return {"documents": results, "structure_errors": structure_errors, "total_rows": total}


def store_upload(content: bytes, filename: str, folder="imports") -> str:
    target = UPLOADS / folder
    target.mkdir(parents=True, exist_ok=True)
    suffix = (filename.rsplit(".", 1)[-1] if "." in filename else "bin").lower()[:8]
    path = target / f"{uuid.uuid4().hex}.{re.sub(r'[^a-z0-9]', '', suffix) or 'bin'}"
    path.write_bytes(content)
    return str(path.relative_to(UPLOADS))
