"""MRP · Planificación de abastecimiento, necesidades de compra y transferencias internas."""
from collections import defaultdict
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import mrp_models as m
from .database import get_db
from .mrp_core import EPS, actor, allocate, allow, begin, catalog, iso, key, log, next_number, norm_text, now, places, r4, stock, today, valid_qty
from .mrp_demand import PURCHASE_ORDERED, PURCHASE_PIPE, Planner
from .mrp_requests import IdsIn, ReasonIn, reprocess_waiting
from .mrp_stock import save_lot

router = APIRouter(prefix="/api/mrp")
PURCHASE_LABELS = {
    "PENDIENTE_DERIVACION": "Pendiente de derivación", "DERIVADO": "Derivado a Compras", "EN_GESTION": "En gestión de compra", "OC_EMITIDA": "OC emitida",
    "PENDIENTE_RECEPCION": "Pendiente de recepción", "RECEPCION_PARCIAL": "Recepción parcial", "RECEPCION_TOTAL": "Recepción total", "CERRADO": "Cerrado", "ANULADO": "Anulado",
}


class NeedIn(BaseModel):
    warehouse_id: int
    code: str
    qty: float


class PurchaseIn(BaseModel):
    items: list[NeedIn] = Field(min_length=1, max_length=1000)
    derive: bool = False


class OrderIn(IdsIn):
    po_number: str = Field(min_length=1, max_length=40)
    po_date: date
    eta: date | None = None
    quantities: dict[int, float] = {}


class ReceiveIn(BaseModel):
    qty: float
    subwarehouse_id: int | None = None
    lot: str = Field(default="", max_length=80)
    expiry: date | None = None
    document: str = Field(default="", max_length=60)
    in_erp: bool = False


class TransferLineIn(BaseModel):
    code: str
    qty: float


class TransferIn(BaseModel):
    from_warehouse_id: int
    to_warehouse_id: int
    eta: date | None = None
    reason: str = Field(default="", max_length=500)
    lines: list[TransferLineIn] = Field(min_length=1, max_length=300)


class TransferReceiveIn(BaseModel):
    subwarehouse_id: int | None = None
    quantities: dict[int, float] = {}
    reason: str = Field(default="", max_length=500)


@router.get("/planning")
def planning(request: Request, db: Session = Depends(get_db)):
    allow(request, db, "VER")
    planner = Planner(db)
    return {"rows": planner.rows(), "history_days": planner.history.days(), "analysis_days": planner.settings["analysis_days"], "min_history_days": planner.settings["min_history_days"]}


# ------------------------------------------------------------------ compras

def purchase_rows(db: Session, purchases) -> list[dict]:
    (whs, _), links = places(db), defaultdict(list)
    for link, line, rq in db.execute(select(m.MrpPurchaseRequest, m.MrpRequestLine, m.MrpRequest).join(m.MrpRequestLine, m.MrpRequestLine.id == m.MrpPurchaseRequest.request_line_id).join(
            m.MrpRequest, m.MrpRequest.id == m.MrpRequestLine.request_id)):
        links[link.purchase_id].append({"rq": rq.number, "rq_id": rq.id, "dest": rq.dest_name, "qty": link.qty, "status": rq.status})
    day = today()
    return [{
        "id": p.id, "number": p.number, "warehouse_id": p.warehouse_id, "warehouse": whs[p.warehouse_id].name, "code": p.code, "description": p.description, "unit": p.unit, "line": p.line,
        "family": p.family, "demand": p.demand_qty, "available": p.available_qty, "missing": p.missing_qty, "suggested": p.suggested_qty, "qty": p.qty, "abc": p.abc, "daily": p.daily_avg,
        "coverage": p.coverage_days, "priority": p.priority, "due_date": p.due_date.isoformat() if p.due_date else None, "po_number": p.po_number,
        "po_date": p.po_date.isoformat() if p.po_date else None, "eta": p.eta.isoformat() if p.eta else None, "purchased": p.purchased_qty, "received": p.received_qty,
        "pending": max(0.0, r4((p.purchased_qty or p.qty) - p.received_qty)) if p.status not in ("CERRADO", "ANULADO") else 0.0, "status": p.status,
        "value": round((p.purchased_qty or p.qty) * p.unit_cost, 2), "late": p.status in PURCHASE_ORDERED and p.eta is not None and p.eta < day, "requests": links[p.id],
        "dests": sorted({r["dest"] for r in links[p.id]}), "observations": p.observations, "created_by": p.created_by, "created_at": iso(p.created_at)} for p in purchases]


@router.get("/purchases")
def list_purchases(request: Request, db: Session = Depends(get_db)):
    """Necesidades registradas y, aparte, las que la planificación identificó y nadie ha enviado todavía."""
    allow(request, db, "VER")
    identified = [r for r in Planner(db).rows() if r["suggested"] > EPS and r["warehouse_id"]]
    return {"rows": purchase_rows(db, db.scalars(select(m.MrpPurchase).order_by(m.MrpPurchase.id.desc()).limit(3000))), "identified": identified, "statuses": PURCHASE_LABELS}


@router.post("/purchases", status_code=201)
def create_purchases(payload: PurchaseIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "PLANIFICAR")
    slots = [(i.warehouse_id, key(i.code)) for i in payload.items]
    if len(set(slots)) != len(slots):
        raise HTTPException(422, "Hay productos repetidos en la selección.")
    planner, made = Planner(db), []
    for slot, data in zip(slots, payload.items):
        if slot not in planner.items and slot not in planner.demand:
            raise HTTPException(404, f"{slot[1]}: no hay demanda ni existencias de ese producto en el almacén.")
        row = planner.row(*slot)
        if row["suggested"] <= EPS:
            raise HTTPException(409, f"{row['code']}: la necesidad ya está cubierta con stock, transferencias o compras en curso. Actualiza la planificación.")
        qty = valid_qty(data.qty, row["unit"], row["code"])
        purchase = m.MrpPurchase(
            number=next_number(db, m.MrpPurchase, "NC"), warehouse_id=slot[0], code=planner.items[slot].code if slot in planner.items else row["code"], description=row["description"],
            unit=row["unit"], line=row["line"], family=row["family"], unit_cost=planner.cost.get(row["code"], 0), demand_qty=row["unreserved"], available_qty=row["available"],
            missing_qty=row["missing"], suggested_qty=row["suggested"], abc=row["abc"], daily_avg=row["daily"], coverage_days=row["coverage"], qty=qty, priority=row["priority"],
            due_date=date.fromisoformat(row["need_date"] or row["depletion"]) if row["need_date"] or row["depletion"] else None, status="PENDIENTE_DERIVACION", created_by=actor(user))
        db.add(purchase)
        db.flush()
        for d in planner.demand.get(slot, []):
            if d["free"] > EPS:
                db.add(m.MrpPurchaseRequest(purchase_id=purchase.id, request_line_id=d["line_id"], qty=d["free"]))
                log(db, user, "NECESIDAD_DE_COMPRA", d["rq"], code=purchase.code, warehouse_id=slot[0], after=d["free"], reason=purchase.number)
        log(db, user, "CAMBIO_ESTADO", purchase.number, code=purchase.code, warehouse_id=slot[0], before=row["suggested"], after=qty, old="NECESIDAD_IDENTIFICADA", new="PENDIENTE_DERIVACION",
            reason="Análisis de planificación")
        made.append(purchase)
    if payload.derive:
        for purchase in made:
            advance(db, user, purchase, "DERIVADO")
    db.commit()
    return {"numbers": [p.number for p in made]}


def advance(db: Session, user, purchase: m.MrpPurchase, status: str, reason="", **amounts):
    log(db, user, "CAMBIO_ESTADO", purchase.number, code=purchase.code, warehouse_id=purchase.warehouse_id, old=purchase.status, new=status, reason=reason, **amounts)
    purchase.status = status
    if status == "DERIVADO":
        purchase.derived_at = now()
    if status in ("CERRADO", "ANULADO"):
        purchase.closed_at = now()


def pick_purchases(db: Session, ids, allowed: tuple, verb: str) -> list[m.MrpPurchase]:
    rows = db.scalars(select(m.MrpPurchase).where(m.MrpPurchase.id.in_(set(ids))).order_by(m.MrpPurchase.id).with_for_update()).all()
    if len(rows) != len(set(ids)):
        raise HTTPException(404, "Alguna necesidad seleccionada ya no existe.")
    wrong = next((p for p in rows if p.status not in allowed), None)
    if wrong:
        raise HTTPException(409, f"{wrong.number} está en «{PURCHASE_LABELS[wrong.status]}» y no se puede {verb}.")
    return rows


@router.post("/purchases/derive")
def derive(payload: IdsIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "PLANIFICAR")
    rows = pick_purchases(db, payload.ids, ("PENDIENTE_DERIVACION",), "derivar")
    for p in rows:
        advance(db, user, p, "DERIVADO")
    db.commit()
    return {"changed": len(rows)}


@router.post("/purchases/manage")
def manage(payload: IdsIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "PLANIFICAR")
    rows = pick_purchases(db, payload.ids, ("DERIVADO",), "poner en gestión")
    for p in rows:
        advance(db, user, p, "EN_GESTION")
    db.commit()
    return {"changed": len(rows)}


@router.post("/purchases/order")
def register_order(payload: OrderIn, request: Request, db: Session = Depends(get_db)):
    """Registra la OC de una o varias necesidades. Volver a usarlo corrige la fecha o la cantidad mientras no se complete la recepción."""
    user = begin(request, db, "PLANIFICAR")
    if payload.eta and payload.eta < payload.po_date:
        raise HTTPException(422, "La recepción programada no puede ser anterior a la emisión de la OC.")
    rows = pick_purchases(db, payload.ids, ("DERIVADO", "EN_GESTION") + PURCHASE_ORDERED, "registrar la OC")
    for p in rows:
        qty = valid_qty(payload.quantities.get(p.id, p.purchased_qty or p.qty), p.unit, p.code)
        if qty < p.received_qty - EPS:
            raise HTTPException(422, f"{p.code}: la cantidad comprada no puede ser menor que lo ya recibido ({p.received_qty:g}).")
        before = p.purchased_qty
        p.po_number, p.po_date, p.eta, p.purchased_qty = norm_text(payload.po_number).upper(), payload.po_date, payload.eta, qty
        status = "RECEPCION_TOTAL" if p.received_qty >= qty - EPS else "RECEPCION_PARCIAL" if p.received_qty > EPS else "PENDIENTE_RECEPCION" if payload.eta else "OC_EMITIDA"
        advance(db, user, p, status, reason=f"OC {p.po_number}" + (f", recepción {payload.eta:%d/%m/%Y}" if payload.eta else ""), before=before, after=qty)
    db.commit()
    return {"changed": len(rows)}


def check_sub(db, warehouse_id, sub_id):
    _, subs = places(db)
    if sub_id is not None and (sub_id not in subs or subs[sub_id].warehouse_id != warehouse_id):
        raise HTTPException(422, "El subalmacén no pertenece al almacén que recibe.")


@router.post("/purchases/{purchase_id}/receive")
def receive_purchase(purchase_id: int, payload: ReceiveIn, request: Request, db: Session = Depends(get_db)):
    """Ingresa la mercadería, actualiza existencias y vuelve a evaluar los RQ que la esperaban."""
    user = begin(request, db, "PLANIFICAR")
    p = pick_purchases(db, [purchase_id], PURCHASE_ORDERED, "recibir (primero registra la OC)")[0]
    qty = valid_qty(payload.qty, p.unit, p.code)
    if qty > p.purchased_qty - p.received_qty + EPS:
        raise HTTPException(422, f"Solo quedan {r4(p.purchased_qty - p.received_qty):g} {p.unit} por recibir. Si llegó más, corrige primero la cantidad de la OC.")
    if payload.expiry and not norm_text(payload.lot):
        raise HTTPException(422, "Indica el lote de la fecha de vencimiento.")
    check_sub(db, p.warehouse_id, payload.subwarehouse_id)
    if catalog(db, [key(p.code)]).get(key(p.code)) is None:
        raise HTTPException(409, f"Registra {p.code} en el maestro de productos antes de recibirlo.")
    db.add(m.MrpMovement(kind="RECEPCION", warehouse_id=p.warehouse_id, subwarehouse_id=payload.subwarehouse_id, code=p.code, lot=norm_text(payload.lot), qty=qty, unit_cost=p.unit_cost,
                         reference=p.po_number, purchase_id=p.id, reason=norm_text(payload.document), in_erp=payload.in_erp, user_name=actor(user)))
    if payload.expiry:
        save_lot(db, p.code, norm_text(payload.lot), payload.expiry)
    before, p.received_qty = p.received_qty, r4(p.received_qty + qty)
    advance(db, user, p, "RECEPCION_TOTAL" if p.received_qty >= p.purchased_qty - EPS else "RECEPCION_PARCIAL", reason=norm_text(payload.document), before=before, after=p.received_qty)
    served = reprocess_waiting(db, user, [p.code])
    db.commit()
    return {"status": p.status, "served": [r["rq"] for r in served]}


@router.post("/purchases/{purchase_id}/close")
def close_purchase(purchase_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    """Cierra una necesidad recibida. Si faltó mercadería, el saldo vuelve a aparecer en Planificación mientras haya demanda."""
    user = begin(request, db, "PLANIFICAR")
    p = pick_purchases(db, [purchase_id], ("RECEPCION_PARCIAL", "RECEPCION_TOTAL"), "cerrar")[0]
    advance(db, user, p, "CERRADO", payload.reason, before=p.purchased_qty, after=p.received_qty)
    db.commit()
    return {"status": p.status}


@router.post("/purchases/{purchase_id}/annul")
def annul_purchase(purchase_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "PLANIFICAR")
    p = pick_purchases(db, [purchase_id], PURCHASE_PIPE + ("OC_EMITIDA", "PENDIENTE_RECEPCION"), "anular; si ya recibió mercadería, ciérrala")[0]
    advance(db, user, p, "ANULADO", payload.reason)
    db.commit()
    return {"status": p.status}


# ------------------------------------------------------------------ transferencias

def transfer_rows(db: Session, transfers) -> list[dict]:
    transfers = list(transfers)
    (whs, _), lines = places(db), defaultdict(list)
    ids = [t.id for t in transfers]
    details = db.scalars(select(m.MrpTransferLine).where(m.MrpTransferLine.transfer_id.in_(ids))).all() if ids else []
    products = catalog(db, {d.code for d in details})
    for d in details:
        p = products.get(key(d.code))
        lines[d.transfer_id].append({"id": d.id, "code": d.code, "description": p.description if p else "", "unit": p.unit if p else "", "qty": d.qty, "received": d.received_qty})
    return [{"id": t.id, "number": t.number, "from_id": t.from_warehouse_id, "from": whs[t.from_warehouse_id].name, "to_id": t.to_warehouse_id, "to": whs[t.to_warehouse_id].name, "status": t.status,
             "eta": t.eta.isoformat() if t.eta else None, "late": t.status == "EN_TRANSITO" and t.eta is not None and t.eta < today(), "reason": t.reason, "created_by": t.created_by,
             "created_at": iso(t.created_at), "approved_by": t.approved_by, "approved_at": iso(t.approved_at), "sent_by": t.sent_by, "sent_at": iso(t.sent_at), "received_by": t.received_by,
             "received_at": iso(t.received_at), "annul_reason": t.annul_reason, "lines": lines[t.id]} for t in transfers]


@router.get("/transfers")
def list_transfers(request: Request, db: Session = Depends(get_db)):
    """Transferencias registradas y sugerencias: faltantes que otro almacén puede cubrir sin afectarse."""
    allow(request, db, "VER")
    suggestions = [r for r in Planner(db).rows() if r["transfer_qty"] > EPS and r["warehouse_id"]]
    return {"rows": transfer_rows(db, db.scalars(select(m.MrpTransfer).order_by(m.MrpTransfer.id.desc()).limit(1000))), "suggestions": suggestions}


def check_spare(planner: Planner, warehouse_id: int, code: str, qty: float, own_request=0.0):
    spare = planner.transferable(warehouse_id, key(code), own_request)
    if qty > spare + EPS:
        raise HTTPException(409, f"{code}: {planner.whs[warehouse_id].name} solo puede ceder {r4(spare):g} sin afectar su demanda, sus reservas y su stock de seguridad.")


@router.post("/transfers", status_code=201)
def create_transfer(payload: TransferIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "TRANSFERIR")
    whs, _ = places(db)
    origin, target = whs.get(payload.from_warehouse_id), whs.get(payload.to_warehouse_id)
    if not origin or not target or not origin.active or not target.active or origin.id == target.id:
        raise HTTPException(422, "Selecciona dos almacenes activos y distintos.")
    if payload.eta and payload.eta < today():
        raise HTTPException(422, "La fecha de llegada no puede ser anterior a hoy.")
    codes = [key(l.code) for l in payload.lines]
    if len(set(codes)) != len(codes):
        raise HTTPException(422, "Hay productos repetidos en la transferencia.")
    planner, products = Planner(db, codes), catalog(db, codes)
    transfer = m.MrpTransfer(number=next_number(db, m.MrpTransfer, "TR"), from_warehouse_id=origin.id, to_warehouse_id=target.id, eta=payload.eta, reason=norm_text(payload.reason), created_by=actor(user))
    db.add(transfer)
    db.flush()
    for code, line in zip(codes, payload.lines):
        if code not in products:
            raise HTTPException(404, f"El SKU {code} no está en el maestro de productos.")
        qty = valid_qty(line.qty, products[code].unit, code)
        check_spare(planner, origin.id, code, qty)
        db.add(m.MrpTransferLine(transfer_id=transfer.id, code=products[code].code, qty=qty))
        log(db, user, "TRANSFERENCIA_SOLICITADA", transfer.number, code=products[code].code, warehouse_id=origin.id, after=qty, new="SOLICITADA", reason=f"{origin.name} → {target.name}. {transfer.reason}")
    db.commit()
    return transfer_rows(db, [transfer])[0]


def pick_transfer(db: Session, transfer_id: int, status: str | tuple, verb: str):
    transfer = db.scalar(select(m.MrpTransfer).where(m.MrpTransfer.id == transfer_id).with_for_update())
    if transfer is None:
        raise HTTPException(404, "La transferencia no existe.")
    if transfer.status not in ((status,) if isinstance(status, str) else status):
        raise HTTPException(409, f"{transfer.number} está {transfer.status.replace('_', ' ').lower()} y no se puede {verb}.")
    lines = db.scalars(select(m.MrpTransferLine).where(m.MrpTransferLine.transfer_id == transfer.id).order_by(m.MrpTransferLine.id)).all()
    reserved = db.scalars(select(m.MrpReservation).where(m.MrpReservation.transfer_line_id.in_([l.id for l in lines]), m.MrpReservation.status == "ACTIVA")).all()
    return transfer, lines, reserved


def move_transfer(db, user, transfer, status, reason=""):
    log(db, user, "CAMBIO_ESTADO", transfer.number, old=transfer.status, new=status, reason=reason)
    transfer.status = status


@router.post("/transfers/{transfer_id}/approve")
def approve_transfer(transfer_id: int, request: Request, db: Session = Depends(get_db)):
    """Aprobar compromete el stock del origen: queda reservado hasta el despacho."""
    user = begin(request, db, "TRANSFERIR")
    transfer, lines, _ = pick_transfer(db, transfer_id, "SOLICITADA", "aprobar")
    planner = Planner(db, [l.code for l in lines])
    for line in lines:
        check_spare(planner, transfer.from_warehouse_id, line.code, line.qty, own_request=line.qty)
        item = planner.items.get((transfer.from_warehouse_id, key(line.code)))
        plan = allocate(item, line.qty, today())
        if sum(q for _, q in plan) < line.qty - EPS:
            raise HTTPException(409, f"{line.code}: ya no hay stock disponible suficiente en el almacén de origen.")
        for lot, qty in plan:
            db.add(m.MrpReservation(transfer_line_id=line.id, warehouse_id=transfer.from_warehouse_id, subwarehouse_id=lot.subwarehouse_id, code=line.code, lot=lot.lot, qty=qty, created_by=actor(user)))
        log(db, user, "RESERVA", transfer.number, code=line.code, warehouse_id=transfer.from_warehouse_id, before=0, after=line.qty)
    transfer.approved_by, transfer.approved_at = actor(user), now()
    move_transfer(db, user, transfer, "APROBADA")
    db.commit()
    return {"status": transfer.status}


@router.post("/transfers/{transfer_id}/dispatch")
def dispatch_transfer(transfer_id: int, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "TRANSFERIR")
    transfer, lines, reserved = pick_transfer(db, transfer_id, "APROBADA", "despachar")
    items = stock(db, {r.code for r in reserved}, [transfer.from_warehouse_id])
    need = defaultdict(float)
    for r in reserved:
        need[key(r.code)] += r.qty
    for code, qty in need.items():
        if qty > items[transfer.from_warehouse_id, code].total("registered") + EPS:
            raise HTTPException(409, f"{code}: el stock registrado del origen ya no alcanza para despachar {r4(qty):g}.")
    for r in reserved:
        r.status, r.closed_by, r.closed_at = "CONSUMIDA", actor(user), now()
        db.add(m.MrpMovement(kind="TRANSFER_SALIDA", warehouse_id=r.warehouse_id, subwarehouse_id=r.subwarehouse_id, code=r.code, lot=r.lot, qty=-r.qty,
                             unit_cost=items[r.warehouse_id, key(r.code)].unit_cost, reference=transfer.number, transfer_id=transfer.id, user_name=actor(user)))
        log(db, user, "TRANSFER_SALIDA", transfer.number, code=r.code, warehouse_id=r.warehouse_id, before=r.qty, after=0)
    transfer.sent_by, transfer.sent_at = actor(user), now()
    move_transfer(db, user, transfer, "EN_TRANSITO")
    db.commit()
    return {"status": transfer.status}


@router.post("/transfers/{transfer_id}/receive")
def receive_transfer(transfer_id: int, payload: TransferReceiveIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "TRANSFERIR")
    transfer, lines, _ = pick_transfer(db, transfer_id, "EN_TRANSITO", "recibir")
    check_sub(db, transfer.to_warehouse_id, payload.subwarehouse_id)
    sent = defaultdict(list)
    for v in db.scalars(select(m.MrpMovement).where(m.MrpMovement.transfer_id == transfer.id, m.MrpMovement.kind == "TRANSFER_SALIDA").order_by(m.MrpMovement.id)):
        sent[key(v.code)].append(v)
    products = catalog(db, {l.code for l in lines})
    for line in lines:
        qty = valid_qty(payload.quantities.get(line.id, line.qty), products[key(line.code)].unit, line.code, zero=True)
        if qty > line.qty + EPS:
            raise HTTPException(422, f"{line.code}: no puedes recibir más de lo despachado ({line.qty:g}).")
        if qty < line.qty - EPS and len(payload.reason.strip()) < 3:
            raise HTTPException(422, "Indica el motivo de la diferencia en la recepción.")
        line.received_qty, left = qty, qty
        for v in sent[key(line.code)]:  # conserva el lote con el que salió
            take = r4(min(left, -v.qty))
            if take > EPS:
                db.add(m.MrpMovement(kind="TRANSFER_ENTRADA", warehouse_id=transfer.to_warehouse_id, subwarehouse_id=payload.subwarehouse_id, code=line.code, lot=v.lot, qty=take,
                                     unit_cost=v.unit_cost, reference=transfer.number, transfer_id=transfer.id, reason=payload.reason, user_name=actor(user)))
                left = r4(left - take)
        log(db, user, "TRANSFER_ENTRADA" if qty >= line.qty - EPS else "TRANSFER_DIFERENCIA", transfer.number, code=line.code, warehouse_id=transfer.to_warehouse_id, before=line.qty, after=qty, reason=payload.reason)
    transfer.received_by, transfer.received_at = actor(user), now()
    move_transfer(db, user, transfer, "RECIBIDA", payload.reason)
    served = reprocess_waiting(db, user, [l.code for l in lines])
    db.commit()
    return {"status": transfer.status, "served": [r["rq"] for r in served]}


@router.post("/transfers/{transfer_id}/annul")
def annul_transfer(transfer_id: int, payload: ReasonIn, request: Request, db: Session = Depends(get_db)):
    user = begin(request, db, "TRANSFERIR")
    transfer, _, reserved = pick_transfer(db, transfer_id, ("SOLICITADA", "APROBADA"), "anular porque ya salió del almacén")
    for r in reserved:
        r.status, r.closed_by, r.closed_at = "LIBERADA", actor(user), now()
        log(db, user, "RESERVA_LIBERADA", transfer.number, code=r.code, warehouse_id=r.warehouse_id, before=r.qty, after=0, reason=payload.reason)
    transfer.annul_reason = payload.reason
    move_transfer(db, user, transfer, "ANULADA", payload.reason)
    db.commit()
    return {"status": transfer.status}
