"""MRP · Gestión de existencias, kardex, configuración e histórico."""
from collections import defaultdict
from datetime import date, datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from . import models
from . import mrp_models as m
from . import stock as base_stock
from .database import get_db
from .mrp_core import (
    ACTIONS, DEFAULTS, EPS, LIMA, ROLE_ACTIONS, STATUS_LABELS, Params, actor, allow, as_utc, begin, catalog, cell_text, counts_on,
    current_bases, day_of, digest, dumps, get_settings, iso, key, loads, log, match_place, norm_text, now, params_map, places, r4, rate,
    read_sheet, record_import, sheet_date, sheet_number, stock, to_utc, today, user_actions, valid_qty, workbook_response,
)
from .mrp_requests import ReasonIn, pending_of, reprocess_waiting

router = APIRouter(prefix="/api/mrp")


# ------------------------------------------------------------------ datos generales

@router.get("/meta")
def meta(request: Request, db: Session = Depends(get_db)):
    user = allow(request, db, "VER")
    settings, (whs, subs) = get_settings(db), places(db)
    bases = current_bases(db)
    counts = dict(db.execute(select(m.MrpRequest.status, func.count()).group_by(m.MrpRequest.status)).all())
    return {
        "user": {"id": user.id, "name": actor(user), "role": user.role, "actions": sorted(user_actions(user, settings))},
        "actions": ACTIONS, "statuses": STATUS_LABELS, "today": today().isoformat(),
        "warehouses": [{"id": w.id, "code": w.code, "name": w.name, "has_stock": any(b.warehouse_id == w.id for b, _ in bases),
                        "subs": [{"id": s.id, "name": s.name} for s in subs.values() if s.warehouse_id == w.id and s.active]}
                       for w in whs.values() if w.active],
        "lines": sorted(filter(None, db.scalars(select(models.Product.family).distinct()))),
        "families": sorted(filter(None, db.scalars(select(models.Product.category).distinct()))),
        "counts": {
            "requests": counts.get("PENDIENTE", 0), "process": sum(counts.get(s, 0) for s in ("APROBADO", "EN_PROCESAMIENTO", "PARCIAL")),
            "pickings": db.scalar(select(func.count()).select_from(m.MrpPicking).where(m.MrpPicking.status == "PENDIENTE")),
            "purchases": db.scalar(select(func.count()).select_from(m.MrpPurchase).where(m.MrpPurchase.status.not_in(("CERRADO", "ANULADO", "RECEPCION_TOTAL")))),
            "transfers": db.scalar(select(func.count()).select_from(m.MrpTransfer).where(m.MrpTransfer.status.in_(("SOLICITADA", "APROBADA", "EN_TRANSITO")))),
        },
        "bases": [{"warehouse_id": b.warehouse_id, "subwarehouse_id": b.subwarehouse_id, "name": b.import_name, "cutoff": iso(cut)} for b, cut in bases],
        "settings": {k: settings[k] for k in ("analysis_days", "source_warehouse_id", "partial_scope", "min_history_days", "use_rq_history")},
        "has_history": bool(db.scalar(select(m.MrpHistory.id).limit(1)) or db.scalar(select(m.MrpMovement.id).where(m.MrpMovement.kind == "ATENCION").limit(1))),
    }


# ------------------------------------------------------------------ consulta de existencias

def transit_map(db: Session) -> dict[tuple[int, str], float]:
    """Unidades en camino a cada almacén: transferencias despachadas y saldos de OC emitidas."""
    out = defaultdict(float)
    for warehouse_id, code, qty in db.execute(select(m.MrpTransfer.to_warehouse_id, m.MrpTransferLine.code, m.MrpTransferLine.qty).join(
            m.MrpTransferLine, m.MrpTransferLine.transfer_id == m.MrpTransfer.id).where(m.MrpTransfer.status == "EN_TRANSITO")):
        out[warehouse_id, key(code)] += qty
    for p in db.scalars(select(m.MrpPurchase).where(m.MrpPurchase.status.in_(("OC_EMITIDA", "PENDIENTE_RECEPCION", "RECEPCION_PARCIAL")))):
        out[p.warehouse_id, key(p.code)] += max(0.0, p.purchased_qty - p.received_qty)
    return out


@router.get("/stock")
def list_stock(request: Request, warehouse_id: int | None = None, consolidated: bool = False, include_zero: bool = False,
               db: Session = Depends(get_db)):
    allow(request, db, "VER")
    settings, (whs, subs), day = get_settings(db), places(db), today()
    items = stock(db, warehouse_ids=[warehouse_id] if warehouse_id else None)
    transit, params = transit_map(db), Params(params_map(db), settings)
    categories = dict(db.execute(select(models.Product.code, models.Product.category).where(models.Product.category != "")).all())
    rows, no_rate = {}, set()
    for (wid, code), item in items.items():
        money = rate(settings, item.currency)
        if money is None:
            no_rate.add(item.currency)
        spots = [...] if consolidated else sorted({l.subwarehouse_id for l in item.lots.values()}, key=lambda s: s or 0)
        for sub in spots:
            slot = code if consolidated else (wid, sub, code)
            registered, reserved = item.total("registered", sub), item.total("reserved", sub)
            blocked = r4(item.total("blocked", sub) + item.expired(day, sub))
            row = rows.setdefault(slot, {
                "code": item.code, "line": item.line, "family": categories.get(item.code, ""), "description": item.description, "unit": item.unit,
                "warehouse_id": None if consolidated else wid, "warehouse": "Todos" if consolidated else whs[wid].name,
                "sub": "" if consolidated or sub is None else subs[sub].name, "sub_id": None if consolidated else sub,
                "registered": 0.0, "reserved": 0.0, "blocked": 0.0, "available": 0.0, "transit": 0.0, "warehouses": 0,
                "unit_cost": item.unit_cost, "currency": item.currency, "value": 0.0, "lots": 0, "expiry": None, "duplicated": item.base_rows > len(item.lots),
                "updated_at": None, "stock_min": params.get(code, wid, "stock_min"), "stock_max": params.get(code, wid, "stock_max"),
                "safety": params.get(code, wid, "safety_stock"),
            })
            row["registered"], row["reserved"], row["blocked"] = r4(row["registered"] + registered), r4(row["reserved"] + reserved), r4(row["blocked"] + blocked)
            row["available"] = r4(row["registered"] - row["reserved"] - row["blocked"])
            if sub is ... or sub == spots[0]:
                row["transit"] = r4(row["transit"] + transit.get((wid, code), 0))
            row["warehouses"] += registered > EPS
            row["value"] = r4(row["value"] + registered * item.unit_cost * (money or 0))
            named = [l for l in item.lots.values() if l.lot and l.registered > EPS and (sub is ... or l.subwarehouse_id == sub)]
            row["lots"] += len(named)
            row["expiry"] = min(filter(None, [row["expiry"], *(l.expiry.isoformat() for l in named if l.expiry)]), default=None)
            row["updated_at"] = max(filter(None, (row["updated_at"], iso(item.updated_at))), default=None)
    every = list(rows.values())
    shown = [r for r in every if include_zero or any(abs(r[k]) > EPS for k in ("registered", "reserved", "blocked", "transit"))]
    return {"rows": shown, "hidden_zero": len(every) - len(shown), "currencies_without_rate": sorted(no_rate),
            "totals": {"skus": len({r["code"] for r in shown}), "value": r4(sum(r["value"] for r in every)),
                       "negative": sum(r["registered"] < -EPS for r in every), "overcommitted": sum(r["registered"] > -EPS and r["available"] < -EPS for r in every),
                       "reserved": sum(r["reserved"] > EPS for r in every), "blocked": sum(r["blocked"] > EPS for r in every),
                       "duplicated": sum(r["duplicated"] for r in every)}}


def kardex_rows(db: Session, code: str, warehouse_id: int | None = None) -> list[dict]:
    """Saldo inicial de cada base vigente y movimientos posteriores, con saldo corrido por almacén."""
    whs, subs = places(db)
    V = m.MrpMovement
    bases = {(b.warehouse_id, b.subwarehouse_id): (b, cut) for b, cut in current_bases(db, [warehouse_id] if warehouse_id else None)}
    rows = []
    for (wid, sub), (base, cut) in bases.items():
        qty = db.scalar(select(func.sum(models.StockLine.quantity)).where(models.StockLine.stock_import_id == base.id, models.StockLine.code == code,
                                                                          models.StockLine.deleted_at.is_(None)))
        if qty is not None:
            rows.append({"id": None, "at": cut, "kind": "SALDO_BASE", "warehouse_id": wid, "sub": sub, "qty": qty, "lot": "", "reference": base.import_name,
                         "user": "", "reason": "Existencias del ERP a la fecha de corte", "counts": True, "reversed": False, "reversible": False})
    statement = select(V).where(V.code == code)
    if warehouse_id:
        statement = statement.where(V.warehouse_id == warehouse_id)
    for v in db.scalars(statement.order_by(V.id)):
        base, cut = bases.get((v.warehouse_id, v.subwarehouse_id), (None, None))
        rows.append({"id": v.id, "at": as_utc(v.created_at), "kind": v.kind, "warehouse_id": v.warehouse_id, "sub": v.subwarehouse_id, "qty": v.qty, "lot": v.lot,
                     "reference": v.reference, "user": v.user_name, "reason": v.reason, "counts": counts_on(v, base, cut), "reversed": v.reversed,
                     "reversible": v.kind in ("RECEPCION", "AJUSTE") and not v.reversed})
    balance = defaultdict(float)
    # Los movimientos ya incluidos en la base van antes de su saldo y no lo alteran.
    rows.sort(key=lambda r: (r["counts"], r["kind"] != "SALDO_BASE" and r["counts"], r["at"], r["id"] or 0))
    for row in rows:
        if row["counts"]:
            balance[row["warehouse_id"]] += row["qty"]
        row["balance"] = r4(balance[row["warehouse_id"]]) if row["counts"] else None
        row["at"], row["warehouse"], row["sub"] = iso(row["at"]), whs[row["warehouse_id"]].name, subs[row["sub"]].name if row["sub"] in subs else ""
    return list(reversed(rows))


@router.get("/stock/template")
def stock_template(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "EXISTENCIAS")
    return workbook_response("plantilla_existencias_mrp.xlsx", [
        "Código SKU", "Línea", "Familia", "Descripción", "U.M.", "Almacén", "Subalmacén", "Stock registrado", "Stock bloqueado", "Stock mínimo",
        "Stock máximo", "Stock de seguridad", "Costo unitario", "Moneda", "Lote", "Fecha de vencimiento"], notes=[
        "Obligatorios: Código SKU, Descripción y Stock registrado (o Cantidad).",
        "Almacén: código o nombre. Si queda vacío se usa el almacén elegido al cargar el archivo.",
        "La carga reemplaza la base vigente de cada almacén incluido. Debe ser el stock completo, no solo los cambios.",
        "Stock reservado, disponible y en tránsito no se cargan: el sistema los calcula.",
        "Si un SKU se repite en la misma ubicación y lote, sus cantidades se suman y se avisa.",
    ])


@router.get("/stock/{code}")
def stock_detail(code: str, request: Request, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    code, (whs, subs), day = key(code), places(db), today()
    items = stock(db, {code})
    if not items and code not in catalog(db, [code]):
        raise HTTPException(404, "El SKU no existe en el maestro ni en las existencias.")
    R, L, Q = m.MrpReservation, m.MrpRequestLine, m.MrpRequest
    product = catalog(db, [code]).get(code)
    any_item = next(iter(items.values()), None)
    reservations = [{"ref": q.number, "dest": q.dest_name, "qty": r.qty, "lot": r.lot, "warehouse": whs[r.warehouse_id].name, "by": r.created_by, "at": iso(r.created_at)}
                    for r, q in db.execute(select(R, Q).join(L, L.id == R.request_line_id).join(Q, Q.id == L.request_id).where(R.code == code, R.status == "ACTIVA"))]
    reservations += [{"ref": t.number, "dest": whs[t.to_warehouse_id].name, "qty": r.qty, "lot": r.lot, "warehouse": whs[r.warehouse_id].name, "by": r.created_by, "at": iso(r.created_at)}
                     for r, t in db.execute(select(R, m.MrpTransfer).join(m.MrpTransferLine, m.MrpTransferLine.id == R.transfer_line_id).join(
                         m.MrpTransfer, m.MrpTransfer.id == m.MrpTransferLine.transfer_id).where(R.code == code, R.status == "ACTIVA"))]
    return {
        "code": code, "description": product.description if product else any_item.description, "unit": product.unit if product else any_item.unit,
        "line": product.family if product else any_item.line,
        "warehouses": [{"warehouse_id": wid, "warehouse": whs[wid].name, "registered": i.total("registered"), "reserved": i.total("reserved"),
                        "blocked": r4(i.total("blocked") + i.expired(day)), "available": i.available(day), "lots": [
                            {"lot": l.lot, "sub_id": l.subwarehouse_id, "sub": subs[l.subwarehouse_id].name if l.subwarehouse_id in subs else "",
                             "expiry": l.expiry.isoformat() if l.expiry else None, "expired": l.expired(day), "registered": l.registered,
                             "reserved": l.reserved, "blocked": l.blocked} for l in i.lots.values()]} for (wid, _), i in items.items()],
        "reservations": reservations,
        "blocks": [{"id": b.id, "qty": b.qty, "lot": b.lot, "reason": b.reason, "warehouse": whs[b.warehouse_id].name, "by": b.created_by, "at": iso(b.created_at)}
                   for b in db.scalars(select(m.MrpBlock).where(m.MrpBlock.code == code, m.MrpBlock.active.is_(True)))],
        "kardex": kardex_rows(db, code),
    }


# ------------------------------------------------------------------ carga del ERP

STOCK_HEADERS = {
    "code": ("codigosku", "sku", "codigo", "code"), "line": ("linea",), "family": ("familia", "family"),
    "description": ("descripcion", "descripciondelproducto", "description", "producto"), "unit": ("um", "unidad", "unidaddemedida", "unit"),
    "warehouse": ("almacen",), "sub": ("subalmacen",), "qty": ("stockregistrado", "cantidad", "stock", "existencia", "qty"),
    "blocked": ("stockbloqueado", "bloqueado"), "stock_min": ("stockminimo", "minimo"), "stock_max": ("stockmaximo", "maximo"),
    "safety_stock": ("stockdeseguridad", "stockseguridad"), "unit_cost": ("costounitario", "costo", "unitcost"), "currency": ("moneda", "currency"),
    "lot": ("lote", "lot", "batch"), "expiry": ("fechadevencimiento", "vencimiento", "fechavencimiento"),
    "location": ("ubicacion", "nubicacion", "numeroubicacion"),
}


def parse_stock_rows(rows, db: Session, warehouse_id, subwarehouse_id):
    whs, subs = places(db)
    chosen = whs.get(warehouse_id)
    groups, errors, duplicates = defaultdict(dict), [], []
    for row in rows:
        try:
            place = match_place(cell_text(row["warehouse"]), whs.values()) if cell_text(row["warehouse"]) else chosen
            if place is None:
                raise ValueError(f"El almacén «{cell_text(row['warehouse'])}» no está registrado." if cell_text(row["warehouse"]) else "Falta el almacén.")
            if not place.active:
                raise ValueError(f"El almacén {place.name} está inactivo.")
            sub = subs.get(subwarehouse_id) if not cell_text(row["warehouse"]) or place is chosen else None
            if cell_text(row["sub"]):
                sub = match_place(cell_text(row["sub"]), [s for s in subs.values() if s.warehouse_id == place.id])
                if sub is None or not sub.active:
                    raise ValueError(f"El subalmacén «{cell_text(row['sub'])}» no existe en {place.name} o está inactivo.")
            # Mismas validaciones que la carga de Data Maestra: ambas escriben la misma base.
            data = base_stock._parse_stock_row({
                "code": cell_text(row["code"]), "family": cell_text(row["line"]) or cell_text(row["family"]), "description": row["description"], "unit": row["unit"],
                "quantity": row["qty"], "currency": row["currency"], "unit_cost": row["unit_cost"], "location_code": cell_text(row["location"]), "lot": cell_text(row["lot"])})
            data["category"] = cell_text(row["family"])[:100] if cell_text(row["line"]) else ""
            data["blocked"] = sheet_number(row["blocked"], "Stock bloqueado", blank=0)
            data["expiry"] = sheet_date(row["expiry"], "Fecha de vencimiento")
            for name, label in (("stock_min", "Stock mínimo"), ("stock_max", "Stock máximo"), ("safety_stock", "Stock de seguridad")):
                data[name] = sheet_number(row[name], label)
                if data[name] is not None and data[name] < 0:
                    raise ValueError(f"{label} no puede ser negativo.")
            if data["blocked"] < 0:
                raise ValueError("Stock bloqueado no puede ser negativo.")
            if data["expiry"] and not data["lot"]:
                raise ValueError("La fecha de vencimiento necesita un lote.")
            slot = (key(data["code"]), data["lot"], data["location_code"])
            group = groups[place.id, sub.id if sub else None]
            if slot in group:
                group[slot]["quantity"] = r4(group[slot]["quantity"] + data["quantity"])
                group[slot]["blocked"] = r4(group[slot]["blocked"] + data["blocked"])
                duplicates.append(data["code"])
            else:
                group[slot] = data
        except ValueError as exc:
            errors.append({"row": row["_row"], "message": str(exc)})
    return groups, errors, duplicates


@router.post("/stock/import")
def import_stock(request: Request, file: UploadFile = File(...), cutoff: str = Form(...), warehouse_id: int | None = Form(default=None),
                 subwarehouse_id: int | None = Form(default=None), confirm: bool = Form(default=False), keep_ids: str = Form(default=""),
                 expected: str = Form(default=""), db: Session = Depends(get_db)):
    """Carga las existencias del ERP a una fecha de corte.

    Lo que el MRP movió hasta el corte se considera ya incluido en el archivo y deja de restarse; `keep_ids` son los
    movimientos que el usuario indica que el ERP todavía no registró, y siguen contando.
    """
    user = begin(request, db, "EXISTENCIAS")
    try:
        cut = datetime.fromisoformat(cutoff)
    except ValueError:
        raise HTTPException(422, "Indica la fecha y hora de corte del stock.")
    cut = as_utc(cut if cut.tzinfo else cut.replace(tzinfo=LIMA))
    if cut > now():
        raise HTTPException(422, "La fecha de corte no puede ser futura.")
    rows = read_sheet(file, STOCK_HEADERS, {"code": "Código SKU", "description": "Descripción", "qty": "Stock registrado"})
    groups, errors, duplicates = parse_stock_rows(rows, db, warehouse_id, subwarehouse_id)
    whs, subs = places(db)
    current = {(b.warehouse_id, b.subwarehouse_id): (b, c) for b, c in current_bases(db)}
    version = ",".join(str(current[p][0].id) if p in current else "0" for p in sorted(groups, key=str))
    for place in groups:
        if place in current and cut < current[place][1]:
            raise HTTPException(409, f"{whs[place[0]].name}: la base vigente tiene un corte posterior ({as_utc(current[place][1]).astimezone(LIMA):%d/%m/%Y %H:%M}). Carga un stock más reciente.")
    keep = {int(v) for v in keep_ids.split(",") if v.strip().isdigit()}
    before = stock(db, warehouse_ids=[p[0] for p in groups]) if groups else {}
    absorbed, differences, summary = [], [], []
    V = m.MrpMovement
    for (wid, sub), lines in groups.items():
        base, base_cut = current.get((wid, sub), (None, None))
        scope = select(V).where(V.warehouse_id == wid, V.subwarehouse_id.is_(None) if sub is None else V.subwarehouse_id == sub)
        remaining = defaultdict(float)
        for v in db.scalars(scope.order_by(V.id)):
            if not counts_on(v, base, base_cut):
                continue
            if as_utc(v.created_at) <= cut:
                absorbed.append({"id": v.id, "warehouse": whs[wid].name, "code": v.code, "qty": v.qty, "kind": v.kind, "reference": v.reference, "at": iso(v.created_at),
                                 "place": (wid, sub)})
                if v.id not in keep:
                    continue
            remaining[key(v.code)] += v.qty
        new = defaultdict(float)
        for (code, _, _), data in lines.items():
            new[code] += data["quantity"]
        old = {code: item.total("registered", sub) for (w, code), item in before.items() if w == wid and any(l.subwarehouse_id == sub for l in item.lots.values())}
        changed = 0
        for code in set(new) | set(old):
            after = r4(new.get(code, 0) + remaining.get(code, 0))
            if abs(after - old.get(code, 0)) > EPS:
                changed += 1
                differences.append({"warehouse": whs[wid].name, "code": code, "before": old.get(code, 0), "after": after, "delta": r4(after - old.get(code, 0)), "missing": code not in new})
        summary.append({"warehouse": whs[wid].name, "sub": subs[sub].name if sub else "", "lines": len(lines), "changed": changed, "previous": base.import_name if base else None,
                        "negative": sum(d["quantity"] < 0 for d in lines.values()), "removed": sum(code not in new for code in old)})
    result = {"confirmed": confirm, "rows": len(rows), "errors": errors[:200], "error_count": len(errors), "duplicates": sorted(set(duplicates))[:50],
              "duplicate_count": len(duplicates), "places": summary, "expected": version,
              "absorbed": [{k: v for k, v in a.items() if k != "place"} for a in absorbed[:500]],
              "differences": sorted(differences, key=lambda d: -abs(d["delta"]))[:200], "difference_count": len(differences)}
    if not confirm:
        db.rollback()
        return result
    if errors:
        raise HTTPException(422, f"Corrige las {len(errors)} filas con error antes de cargar. Fila {errors[0]['row']}: {errors[0]['message']}")
    if expected and expected != version:
        raise HTTPException(409, "La base vigente cambió mientras revisabas el archivo. Valídalo otra vez.")
    base_stock._lock_warehouses(db, {p[0] for p in groups})
    entry = record_import(db, user, "EXISTENCIAS", file, rows=len(rows), cutoff=cut)
    products = base_stock.load_products(db)
    for (wid, sub), lines in groups.items():
        base_stock._ensure_no_plan_counting(db, request, wid, sub)
        # Misma regla que Data Maestras: lo nuevo se crea; a lo que ya existe solo le llegan stock y precio.
        previous = current.get((wid, sub), (None, None))[0]
        base_stock.merge_with_master(products, lines.values(), base_stock.available_stock_lines(db, previous.id) if previous else ())
        base_stock.save_products(db, products, lines.values())
        base = models.StockImport(warehouse_id=wid, subwarehouse_id=sub, import_name=(file.filename or "Carga MRP")[:150], is_current=False)
        db.add(base)
        db.flush()
        db.add(m.MrpStockCut(stock_import_id=base.id, cutoff_at=cut))
        # Los bloqueos que vinieron en la carga anterior se reemplazan por los de esta.
        for block in db.scalars(select(m.MrpBlock).where(m.MrpBlock.warehouse_id == wid, m.MrpBlock.active.is_(True), m.MrpBlock.reason == "Bloqueado en el ERP",
                                                         m.MrpBlock.subwarehouse_id.is_(None) if sub is None else m.MrpBlock.subwarehouse_id == sub)):
            block.active, block.released_by, block.released_at = False, actor(user), now()
        for (code, lot, _), data in lines.items():
            product = products[base_stock._code_key(data["code"])]
            product.category = product.category or data["category"]
            db.add(models.StockLine(stock_import_id=base.id, **{k: data[k] for k in ("code", "family", "description", "unit", "quantity", "currency", "unit_cost", "location_code", "lot")}))
            if data["blocked"]:
                db.add(m.MrpBlock(warehouse_id=wid, subwarehouse_id=sub, code=product.code, lot=lot, qty=data["blocked"], reason="Bloqueado en el ERP", created_by=actor(user)))
            if data["expiry"]:
                save_lot(db, product.code, lot, data["expiry"])
            levels = {k: data[k] for k in ("stock_min", "stock_max", "safety_stock") if data[k] is not None}
            if levels:
                save_param(db, product.code, wid, levels)
        base_stock._set_current(db, wid, sub, base.id)
        for a in absorbed:
            if a["place"] == (wid, sub) and a["id"] in keep:
                db.get(V, a["id"]).pending_base_id = base.id
    entry.created, entry.updated = sum(len(l) for l in groups.values()), len(differences)
    entry.summary = f"{entry.created} líneas en {len(groups)} ubicación(es); {len(differences)} SKU cambiaron; {len(absorbed) - len(keep & {a['id'] for a in absorbed})} movimientos ya incluidos en el ERP"
    db.commit()
    return result


def save_lot(db: Session, code: str, lot: str, expiry: date):
    db.flush()
    row = db.scalar(select(m.MrpLot).where(m.MrpLot.code == code, m.MrpLot.lot == lot))
    if row is None:
        db.add(m.MrpLot(code=code, lot=lot, expiry=expiry))
    else:
        row.expiry = expiry


# ------------------------------------------------------------------ ajustes, bloqueos y reversiones

class AdjustIn(BaseModel):
    warehouse_id: int
    subwarehouse_id: int | None = None
    code: str
    lot: str = Field(default="", max_length=80)
    qty: float
    reason: str = Field(min_length=3, max_length=500)


def stock_item(db: Session, payload):
    whs, subs = places(db)
    warehouse, code = whs.get(payload.warehouse_id), key(payload.code)
    if warehouse is None or not warehouse.active:
        raise HTTPException(422, "Selecciona un almacén activo.")
    if payload.subwarehouse_id is not None and (payload.subwarehouse_id not in subs or subs[payload.subwarehouse_id].warehouse_id != warehouse.id):
        raise HTTPException(422, "El subalmacén no pertenece al almacén seleccionado.")
    product = catalog(db, [code]).get(code)
    if product is None:
        raise HTTPException(404, "El SKU no está registrado en el maestro de productos.")
    return product, stock(db, {code}, [warehouse.id]).get((warehouse.id, code))


@router.post("/stock/adjust", status_code=201)
def adjust(payload: AdjustIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "EXISTENCIAS")
    product, item = stock_item(db, payload)
    qty = valid_qty(abs(payload.qty), product.unit, "Ajuste") * (1 if payload.qty > 0 else -1)
    before = item.total("registered") if item else 0.0
    if qty < 0 and (item is None or -qty > item.available(today()) + EPS):
        raise HTTPException(409, f"Solo hay {max(0, item.available(today())) if item else 0:g} {product.unit} disponibles: el ajuste dejaría reservas sin respaldo.")
    db.add(m.MrpMovement(kind="AJUSTE", warehouse_id=payload.warehouse_id, subwarehouse_id=payload.subwarehouse_id, code=product.code, lot=norm_text(payload.lot),
                         qty=qty, unit_cost=product.unit_cost, reference="AJUSTE", reason=payload.reason, user_name=actor(user)))
    log(db, user, "AJUSTE", "AJUSTE", code=product.code, warehouse_id=payload.warehouse_id, before=before, after=r4(before + qty), reason=payload.reason)
    db.commit()
    return {"registered": r4(before + qty)}


@router.post("/stock/block", status_code=201)
def block_stock(payload: AdjustIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "EXISTENCIAS")
    product, item = stock_item(db, payload)
    qty = valid_qty(payload.qty, product.unit, "Cantidad a bloquear")
    if item is None or qty > item.available(today()) + EPS:
        raise HTTPException(409, "No puedes bloquear más de lo disponible.")
    db.add(m.MrpBlock(warehouse_id=payload.warehouse_id, subwarehouse_id=payload.subwarehouse_id, code=product.code, lot=norm_text(payload.lot), qty=qty,
                      reason=payload.reason, created_by=actor(user)))
    log(db, user, "BLOQUEO", "BLOQUEO", code=product.code, warehouse_id=payload.warehouse_id, before=item.available(today()), after=r4(item.available(today()) - qty), reason=payload.reason)
    db.commit()
    return {"blocked": qty}


@router.post("/blocks/{block_id}/release")
def release_block(block_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "EXISTENCIAS")
    block = db.get(m.MrpBlock, block_id)
    if block is None or not block.active:
        raise HTTPException(409, "El bloqueo ya fue liberado.")
    block.active, block.released_by, block.released_at = False, actor(user), now()
    log(db, user, "BLOQUEO_LIBERADO", "BLOQUEO", code=block.code, warehouse_id=block.warehouse_id, before=block.qty, after=0, reason=payload.reason)
    db.commit()
    return {"released": block.qty}


@router.post("/movements/{movement_id}/revert")
def revert(movement_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    """Un movimiento confirmado no se borra: se compensa con otro de signo contrario."""
    user = begin(request, db, "REVERTIR")
    V = m.MrpMovement
    move = db.scalar(select(V).where(V.id == movement_id).with_for_update())
    if move is None:
        raise HTTPException(404, "El movimiento no existe.")
    if move.kind == "ATENCION":
        raise HTTPException(409, "Esta salida se confirmó en el módulo RQ. Registra allí lo que no se recibió; si la mercancía volvió al almacén, ingrésala con un ajuste.")
    if move.reversed or move.kind not in ("RECEPCION", "AJUSTE"):
        raise HTTPException(409, "Este movimiento ya fue revertido." if move.reversed else "Este tipo de movimiento no se revierte. Registra una transferencia en sentido contrario.")
    if move.qty > 0:
        item = stock(db, {move.code}, [move.warehouse_id]).get((move.warehouse_id, key(move.code)))
        if item is None or move.qty > item.available(today()) + EPS:
            raise HTTPException(409, "No se puede revertir: parte de esas unidades ya fue reservada o entregada.")
    db.add(V(kind="REVERSION", warehouse_id=move.warehouse_id, subwarehouse_id=move.subwarehouse_id, code=move.code, lot=move.lot, qty=-move.qty, unit_cost=move.unit_cost,
             reference=move.reference, dest_name=move.dest_name, reason=payload.reason, request_line_id=move.request_line_id, purchase_id=move.purchase_id,
             reversal_of=move.id, in_erp=move.in_erp, user_name=actor(user)))
    move.reversed = True
    log(db, user, "REVERSION", move.reference, code=move.code, warehouse_id=move.warehouse_id, before=move.qty, after=0, reason=payload.reason)
    if move.kind == "RECEPCION":
        purchase = db.get(m.MrpPurchase, move.purchase_id)
        purchase.received_qty = r4(purchase.received_qty - move.qty)
        old = purchase.status
        purchase.status, purchase.closed_at = "RECEPCION_PARCIAL" if purchase.received_qty > EPS else "PENDIENTE_RECEPCION", None
        log(db, user, "CAMBIO_ESTADO", purchase.number, code=purchase.code, old=old, new=purchase.status, reason=payload.reason)
    db.commit()
    return {"reverted": move.id}


# ------------------------------------------------------------------ historial de consumos

HISTORY_HEADERS = {
    "day": ("fecha", "fechadespacho", "fechadeconsumo"), "kind": ("tipo",), "source": ("almacenorigen", "almacenquedespacha"),
    "dest": ("almacendestino", "destino", "sede", "almacen"), "code": ("codigosku", "sku", "codigo"), "qty": ("cantidad", "cantidaddespachada", "consumo"),
    "document": ("documento", "nrq", "rq"),
}


@router.get("/history/template")
def history_template(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "EXISTENCIAS")
    return workbook_response("plantilla_consumos_mrp.xlsx", ["Fecha", "Tipo", "Almacén origen", "Almacén destino", "Código SKU", "Cantidad", "Documento"], notes=[
        "Sirve para cargar meses anteriores y así calcular ABC, rotación, cobertura y pronóstico.",
        "Tipo: DESPACHO (salida hacia una sede) o CONSUMO (uso real en la sede). Vacío = DESPACHO.",
        "Obligatorios: Fecha, Almacén destino, Código SKU y Cantidad.",
        "Si cargas dos veces el mismo archivo, las filas repetidas se omiten.",
    ])


@router.post("/history/import")
def import_history(request: Request, file: UploadFile = File(...), confirm: bool = False, db: Session = Depends(get_db)):
    user = begin(request, db, "EXISTENCIAS")
    rows = read_sheet(file, HISTORY_HEADERS, {"day": "Fecha", "dest": "Almacén destino", "code": "Código SKU", "qty": "Cantidad"}, limit=200000)
    whs, _ = places(db)
    seen, entries, errors = defaultdict(int), {}, []
    for row in rows:
        try:
            day = sheet_date(row["day"], "Fecha")
            code, qty = key(cell_text(row["code"])), sheet_number(row["qty"], "Cantidad")
            if day is None or not code or qty is None:
                raise ValueError("Falta la fecha, el SKU o la cantidad.")
            if qty <= 0 or day > today() or len(code) > 60:
                raise ValueError("La cantidad debe ser mayor que cero." if qty <= 0 else "La fecha es futura." if day > today() else "SKU demasiado largo.")
            kind = cell_text(row["kind"]).upper() or "DESPACHO"
            if kind not in ("DESPACHO", "CONSUMO"):
                raise ValueError("Tipo debe ser DESPACHO o CONSUMO.")
            source, dest = match_place(cell_text(row["source"]), whs.values()), match_place(cell_text(row["dest"]), whs.values())
            name = dest.name if dest else cell_text(row["dest"])[:120]
            if not name:
                raise ValueError("Falta el almacén destino.")
            document = cell_text(row["document"])[:60]
            parts = (day, kind, source.id if source else "", name.upper(), code, r4(qty), document.upper())
            seen[parts] += 1
            entries[digest(*parts, seen[parts])] = dict(day=day, kind=kind, source_warehouse_id=source.id if source else None, dest_name=name, code=code, qty=r4(qty), document=document)
        except ValueError as exc:
            errors.append({"row": row["_row"], "message": str(exc)})
    keys, known = list(entries), set()
    for start in range(0, len(keys), 800):
        known |= set(db.scalars(select(m.MrpHistory.row_key).where(m.MrpHistory.row_key.in_(keys[start:start + 800]))))
    fresh = {k: v for k, v in entries.items() if k not in known}
    if confirm:
        if errors:
            raise HTTPException(422, f"Corrige las {len(errors)} filas con error antes de cargar. Fila {errors[0]['row']}: {errors[0]['message']}")
        entry = record_import(db, user, "CONSUMOS", file, rows=len(rows), created=len(fresh), skipped=len(known), summary=f"{len(fresh)} registros nuevos, {len(known)} repetidos omitidos")
        db.add_all([m.MrpHistory(row_key=k, import_id=entry.id, **v) for k, v in fresh.items()])
        db.commit()
    else:
        db.rollback()
    days = [v["day"] for v in entries.values()]
    return {"confirmed": confirm, "rows": len(rows), "new": len(fresh), "repeated": len(known), "errors": errors[:200], "error_count": len(errors),
            "from": min(days).isoformat() if days else None, "to": max(days).isoformat() if days else None, "skus": len({v["code"] for v in entries.values()})}


# ------------------------------------------------------------------ parámetros, equivalencias y configuración

PARAM_FIELDS = ("stock_min", "stock_max", "safety_stock", "reorder_point", "lead_time_days", "review_days")


def save_param(db: Session, code: str, warehouse_id: int, values: dict) -> m.MrpParam:
    db.flush()
    row = db.scalar(select(m.MrpParam).where(m.MrpParam.code == code, m.MrpParam.warehouse_id == warehouse_id))
    if row is None:
        row = m.MrpParam(code=code, warehouse_id=warehouse_id)
        db.add(row)
    for name, value in values.items():
        setattr(row, name, value)
    if row.stock_min is not None and row.stock_max is not None and row.stock_min > row.stock_max:
        raise HTTPException(422, f"{code}: el stock mínimo no puede superar al máximo.")
    return row


class ParamIn(BaseModel):
    code: str
    warehouse_id: int = 0
    stock_min: float | None = Field(default=None, ge=0)
    stock_max: float | None = Field(default=None, ge=0)
    safety_stock: float | None = Field(default=None, ge=0)
    reorder_point: float | None = Field(default=None, ge=0)
    lead_time_days: float | None = Field(default=None, ge=0, le=730)
    review_days: float | None = Field(default=None, ge=0, le=730)
    criticality: str = ""
    allow_partial: bool | None = None


@router.get("/params")
def list_params(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    whs, _ = places(db)
    rows = db.scalars(select(m.MrpParam).order_by(m.MrpParam.code)).all()
    products = catalog(db, {r.code for r in rows})
    return [{"id": r.id, "code": r.code, "description": products[key(r.code)].description if key(r.code) in products else "", "warehouse_id": r.warehouse_id,
             "warehouse": whs[r.warehouse_id].name if r.warehouse_id in whs else "Todos", "criticality": r.criticality, "allow_partial": r.allow_partial,
             **{f: getattr(r, f) for f in PARAM_FIELDS}} for r in rows]


@router.put("/params")
def put_param(payload: ParamIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "CONFIGURAR")
    product = catalog(db, [key(payload.code)]).get(key(payload.code))
    if product is None:
        raise HTTPException(404, "El SKU no está registrado en el maestro de productos.")
    if payload.warehouse_id and db.get(models.Warehouse, payload.warehouse_id) is None:
        raise HTTPException(422, "El almacén no existe.")
    if payload.criticality not in ("", "ALTA", "MEDIA", "BAJA"):
        raise HTTPException(422, "Criticidad debe ser Alta, Media o Baja.")
    values = payload.model_dump(exclude={"code", "warehouse_id"})
    save_param(db, product.code, payload.warehouse_id, values)
    log(db, user, "PARAMETROS", "PARAMETROS", code=product.code, warehouse_id=payload.warehouse_id or None, reason=dumps({k: v for k, v in values.items() if v not in (None, "")}))
    db.commit()
    return {"code": product.code}


PARAM_HEADERS = {
    "code": ("codigosku", "sku", "codigo"), "warehouse": ("almacen",), "stock_min": ("stockminimo",), "stock_max": ("stockmaximo",), "safety_stock": ("stockdeseguridad",),
    "reorder_point": ("puntodereposicion",), "lead_time_days": ("leadtime", "leadtimedias"), "review_days": ("frecuenciadereposicion", "frecuenciadereposiciondias"),
    "criticality": ("criticidad",), "allow_partial": ("atencionparcial",),
}


@router.get("/params/template")
def param_template(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "CONFIGURAR")
    return workbook_response("plantilla_parametros_mrp.xlsx", ["Código SKU", "Almacén", "Stock mínimo", "Stock máximo", "Stock de seguridad", "Punto de reposición",
                                                               "Lead Time (días)", "Frecuencia de reposición (días)", "Criticidad", "Atención parcial"],
                             notes=["Almacén vacío = aplica a todos.", "Criticidad: Alta, Media o Baja. Atención parcial: SI, NO o vacío (según la política por familia).",
                                    "Las celdas vacías conservan el valor que ya estaba registrado."])


@router.post("/params/import")
def import_params(request: Request, file: UploadFile = File(...), confirm: bool = False, db: Session = Depends(get_db)):
    user = begin(request, db, "CONFIGURAR")
    rows = read_sheet(file, PARAM_HEADERS, {"code": "Código SKU"})
    (whs, _), products, errors, done = places(db), catalog(db), [], 0
    for row in rows:
        try:
            product = products.get(key(cell_text(row["code"])))
            if product is None:
                raise ValueError("El SKU no está en el maestro de productos.")
            place = match_place(cell_text(row["warehouse"]), whs.values())
            if cell_text(row["warehouse"]) and place is None:
                raise ValueError("El almacén no está registrado.")
            values = {f: sheet_number(row[f], f) for f in PARAM_FIELDS}
            if any(v is not None and v < 0 for v in values.values()):
                raise ValueError("Los valores no pueden ser negativos.")
            values["criticality"] = cell_text(row["criticality"]).upper() or None
            if values["criticality"] not in (None, "ALTA", "MEDIA", "BAJA"):
                raise ValueError("Criticidad debe ser Alta, Media o Baja.")
            partial = cell_text(row["allow_partial"]).upper().replace("Í", "I")
            values["allow_partial"] = {"SI": True, "NO": False}.get(partial)
            save_param(db, product.code, place.id if place else 0, {k: v for k, v in values.items() if v is not None})
            done += 1
        except ValueError as exc:
            errors.append({"row": row["_row"], "message": str(exc)})
        except HTTPException as exc:
            errors.append({"row": row["_row"], "message": exc.detail})
    if confirm:
        if errors:
            raise HTTPException(422, f"Corrige las {len(errors)} filas con error antes de cargar. Fila {errors[0]['row']}: {errors[0]['message']}")
        record_import(db, user, "PARAMETROS", file, rows=len(rows), updated=done, summary=f"{done} SKU parametrizados")
        db.commit()
    else:
        db.rollback()
    return {"confirmed": confirm, "rows": len(rows), "new": done, "errors": errors[:200], "error_count": len(errors)}


class UnitIn(BaseModel):
    code: str = Field(default="", max_length=60)
    from_unit: str = Field(min_length=1, max_length=20)
    to_unit: str = Field(min_length=1, max_length=20)
    factor: float = Field(gt=0, le=1_000_000)


@router.get("/units")
def list_units(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    return [{"id": u.id, "code": u.code, "from_unit": u.from_unit, "to_unit": u.to_unit, "factor": u.factor} for u in db.scalars(select(m.MrpUnit).order_by(m.MrpUnit.id))]


@router.post("/units", status_code=201)
def add_unit(payload: UnitIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "CONFIGURAR")
    code, a, b = key(payload.code), norm_text(payload.from_unit).upper(), norm_text(payload.to_unit).upper()
    if a == b or db.scalar(select(m.MrpUnit.id).where(m.MrpUnit.code == code, or_(
            (m.MrpUnit.from_unit == a) & (m.MrpUnit.to_unit == b), (m.MrpUnit.from_unit == b) & (m.MrpUnit.to_unit == a)))):
        raise HTTPException(409, "Esa equivalencia ya existe o las unidades son iguales.")
    db.add(m.MrpUnit(code=code, from_unit=a, to_unit=b, factor=payload.factor))
    log(db, user, "EQUIVALENCIA", "CONFIGURACION", code=code, reason=f"1 {a} = {payload.factor:g} {b}")
    db.commit()
    return {"ok": True}


@router.delete("/units/{unit_id}", status_code=204)
def delete_unit(unit_id: int, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "CONFIGURAR")
    unit = db.get(m.MrpUnit, unit_id)
    if unit is None:
        raise HTTPException(404, "La equivalencia no existe.")
    log(db, user, "EQUIVALENCIA_RETIRADA", "CONFIGURACION", code=unit.code, reason=f"1 {unit.from_unit} = {unit.factor:g} {unit.to_unit}")
    db.delete(unit)
    db.commit()


@router.get("/settings")
def read_settings(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    settings = get_settings(db)
    users = db.scalars(select(models.User).where(models.User.active.is_(True), models.User.deleted_at.is_(None)).order_by(models.User.display_name)).all()
    return {"values": settings, "users": [{"id": u.id, "name": u.display_name, "role": u.role, "actions": sorted(user_actions(u, settings)),
                                           "custom": str(u.id) in (settings["user_actions"] or {}), "has_module": u.role == "ADMIN" or "receipts" in loads(u.permissions_json, [])} for u in users]}


LIMITS = {"analysis_days": (7, 730), "min_history_days": (1, 365), "lead_time_days": (0, 365), "review_days": (1, 365), "safety_days": (0, 365), "attention_days": (0, 365),
          "abc_a": (1, 99), "abc_b": (2, 100), "rotation_high": (0.1, 1000), "rotation_medium": (0.01, 1000), "idle_days": (1, 1095), "coverage_critical": (0, 365),
          "coverage_warning": (0, 730), "coverage_high": (1, 1825), "expiry_alert_days": (1, 730), "stale_stock_days": (1, 90), "forecast_alpha": (0.05, 0.95), "forecast_window": (2, 12)}


@router.put("/settings")
def save_settings(payload: dict, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "CONFIGURAR")
    settings = get_settings(db)
    unknown = set(payload) - set(DEFAULTS)
    if unknown:
        raise HTTPException(422, f"Parámetros no reconocidos: {', '.join(sorted(unknown))}.")
    merged = {**settings, **payload}
    for name, (low, high) in LIMITS.items():
        value = merged[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise HTTPException(422, f"El valor de {name} debe estar entre {low} y {high}.")
    if not merged["abc_a"] < merged["abc_b"]:
        raise HTTPException(422, "El límite de la clase A debe ser menor que el acumulado de la clase B.")
    if not merged["rotation_medium"] < merged["rotation_high"]:
        raise HTTPException(422, "El rango de rotación media debe ser menor que el de alta.")
    ranges = {"General": [merged["coverage_critical"], merged["coverage_warning"], merged["coverage_high"]], **(merged["coverage_by_line"] or {})}
    for name, values in ranges.items():
        if not isinstance(values, list) or len(values) != 3 or not all(isinstance(v, (int, float)) for v in values) or not 0 <= values[0] < values[1] < values[2]:
            raise HTTPException(422, f"Cobertura {name}: los límites deben ir de menor a mayor (crítico, preventivo, alta).")
    for name in ("usd_rate", "eur_rate"):
        if merged[name] is not None and (not isinstance(merged[name], (int, float)) or merged[name] <= 0):
            raise HTTPException(422, "El tipo de cambio debe ser mayor que cero o quedar vacío.")
    if merged["partial_scope"] not in ("RQ", "PRODUCTO") or not isinstance(merged["partial_keywords"], list):
        raise HTTPException(422, "Revisa la política de atención parcial.")
    if not merged["workdays"] or not set(merged["workdays"]) <= set(range(7)):
        raise HTTPException(422, "Selecciona al menos un día laborable.")
    if merged["source_warehouse_id"] is not None:
        warehouse = db.get(models.Warehouse, merged["source_warehouse_id"])
        if warehouse is None or not warehouse.active:
            raise HTTPException(422, "Selecciona un almacén abastecedor activo.")
    if any(not set(actions) <= set(ACTIONS) for actions in (merged["user_actions"] or {}).values()):
        raise HTTPException(422, "Hay permisos no reconocidos.")
    changed = [name for name in payload if merged[name] != settings[name]]
    for name in changed:
        row = db.get(m.MrpSetting, name) or m.MrpSetting(key=name)
        row.value_json, row.updated_by, row.updated_at = dumps(merged[name]), actor(user), now()
        db.add(row)
        log(db, user, "CONFIGURACION", "CONFIGURACION", reason=f"{name}: {dumps(settings[name])} → {dumps(merged[name])}"[:2000])
    db.commit()
    return {"changed": changed}


# ------------------------------------------------------------------ histórico

@router.get("/log")
def read_log(request: Request, q: str = "", action: str = "", date_from: date | None = None, date_to: date | None = None, limit: int = 1000, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    whs, _ = places(db)
    L = m.MrpLog
    statement = select(L)
    if q.strip():
        text = f"%{q.strip()}%"
        statement = statement.where(or_(L.reference.like(text), L.code.like(text), L.user_name.like(text), L.reason.like(text)))
    if action:
        statement = statement.where(L.action == action)
    if date_from:
        statement = statement.where(L.created_at >= to_utc(date_from))
    if date_to:
        statement = statement.where(L.created_at < to_utc(date.fromordinal(date_to.toordinal() + 1)))
    return {"actions": db.scalars(select(L.action).distinct().order_by(L.action)).all(), "rows": [
        {"id": l.id, "at": iso(l.created_at), "user": l.user_name, "action": l.action, "reference": l.reference, "code": l.code,
         "warehouse": whs[l.warehouse_id].name if l.warehouse_id in whs else "", "before": l.qty_before, "after": l.qty_after,
         "old": l.from_status, "new": l.to_status, "reason": l.reason} for l in db.scalars(statement.order_by(L.id.desc()).limit(min(limit, 5000)))]}


@router.get("/imports")
def read_imports(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    return [{"id": i.id, "kind": i.kind, "filename": i.filename, "rows": i.rows, "created": i.created, "updated": i.updated, "skipped": i.skipped, "summary": i.summary,
             "errors": loads(i.errors_json, []), "cutoff": iso(i.cutoff_at), "user": i.created_by, "at": iso(i.created_at)}
            for i in db.scalars(select(m.MrpImport).order_by(m.MrpImport.id.desc()).limit(500))]
