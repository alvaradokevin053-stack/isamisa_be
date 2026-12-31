"""Conexión MRP ↔ RQ. Una sola lógica: el MRP decide y reserva; el módulo RQ prepara, despacha y entrega.

* Cada orden de picking que genera el MRP entra sola a la cola del módulo RQ.
* Cada GR/NT registrada en el módulo RQ entra sola al MRP, ya aprobada: reserva lo que hay y lo que falta se planifica.
* El stock se descuenta una vez, cuando el RQ queda firme: una guía o nota, al registrarla (el ERP ya la descontó al
  emitirla); una orden del MRP, al iniciar su picking. Hasta entonces solo está reservada. La salida del despacho
  confirma la atención, pero ya no mueve stock.
* Una guía emitida antes del corte del stock cargado ya viene descontada en esa carga y no se descuenta otra vez.
* Lo anulado en RQ libera su reserva o devuelve el stock. Si el requerimiento nació en el MRP vuelve a quedar pendiente allí; si nació en RQ
  se anula en ambos lados.

Los RQ registrados antes de esta conexión, y los de almacenes inactivos, no tienen enlace y no tocan el MRP.
Orden de bloqueos: siempre primero el del MRP (`lock`) y después la fila del RQ.
"""
from collections import defaultdict
from datetime import date

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models
from . import mrp_models as m
from . import rq_models as q
from .mrp_core import EPS, allocate, catalog, current_bases, day_of, key, lock_mrp, log, r4, stock, today, unit_factor, units_map
from .rq_common import STATUS_LABELS, actor, log as rq_log, norm_text, now, qty_round
from .rq_register import blank_document, create_rq, doc_key

FROM_MRP, FROM_RQ = "MRP", "RQ"
HELD = ("ACTIVA", "DESCONTADA")  # apartado para un RQ: todavía en stock, o ya descontado y en preparación
CLOSED = ("ANULADO", "CERRADO")
ROUND = 0.001  # el módulo RQ trabaja con 3 decimales


def lock(db: Session):
    """Bloqueo previo de toda operación del módulo RQ que afecta existencias. Descarta la lectura anterior de la sesión
    para que en MySQL se vea lo último confirmado."""
    if not (db.new or db.dirty or db.deleted):
        db.rollback()
    lock_mrp(db)


def link_of(db: Session, rq_id: int) -> m.MrpRqLink | None:
    return db.scalar(select(m.MrpRqLink).where(m.MrpRqLink.rq_id == rq_id))


def links_of(db: Session, request_ids) -> list[tuple[m.MrpRqLink, q.Rq]]:
    return [tuple(row) for row in db.execute(select(m.MrpRqLink, q.Rq).join(q.Rq, q.Rq.id == m.MrpRqLink.rq_id)
                                             .where(m.MrpRqLink.request_id.in_(set(request_ids))).order_by(m.MrpRqLink.id))]


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return None


# ------------------------------------------------------------------ RQ → MRP

def register(db: Session, user, rq: q.Rq):
    """Refleja en el MRP un documento recién registrado en el módulo RQ y reserva su stock."""
    from .mrp_requests import fill_line, process_request
    origin = db.get(models.Warehouse, rq.origin_warehouse_id) if rq.origin_warehouse_id else None
    if origin is None or not origin.active:
        return
    db.flush()
    number = rq.number
    if db.scalar(select(m.MrpRequest.id).where(m.MrpRequest.number == number)):
        number = f"{rq.number} (GUÍA)"  # el MRP ya tenía otro requerimiento con ese número
    dest = db.get(models.Warehouse, rq.dest_warehouse_id) if rq.dest_warehouse_id else None
    sub = db.get(models.Subwarehouse, rq.dest_subwarehouse_id) if rq.dest_subwarehouse_id else None
    request = m.MrpRequest(
        number=number, origin=FROM_RQ, issue_date=_day(rq.issue_date) or today(), required_date=_day(rq.required_date),
        dest_name=(dest.name if dest else "")[:120], dest_subname=(sub.name if sub else "")[:120],
        dest_warehouse_id=rq.dest_warehouse_id, source_warehouse_id=origin.id, requester=rq.requester_user or actor(user),
        cost_center=rq.cost_center, priority=rq.priority, observations=rq.observations, status="APROBADO",
        created_by=actor(user), approved_by=actor(user), approved_at=now(),
        partial_authorized_by="Módulo RQ")  # el picking físico ya admite entregas parciales con su propia autorización
    db.add(request)
    db.flush()
    db.add(m.MrpRqLink(rq_id=rq.id, request_id=request.id, origin=FROM_RQ))
    lines = db.scalars(select(q.RqLine).where(q.RqLine.rq_id == rq.id).order_by(q.RqLine.item)).all()
    products, units = catalog(db, {line.code for line in lines}), units_map(db)
    groups = defaultdict(list)
    for line in lines:
        groups[key(line.code)].append(line)
    for code, rows in groups.items():  # el MRP lleva una línea por SKU
        product, unit = products.get(code), rows[0].unit
        target = product.unit if product else unit
        factors = [unit_factor(units, code, row.unit, target) for row in rows]
        if None not in factors:
            unit, qty = target, sum(row.requested_qty * factor for row, factor in zip(rows, factors))
        else:
            qty = sum(row.requested_qty for row in rows)
        line = m.MrpRequestLine(request_id=request.id, code=product.code if product else rows[0].code)
        fill_line(line, product, units, {"qty": r4(qty), "unit": unit, "description": rows[0].description,
                                         "line": rows[0].family, "family": rows[0].product_line})
        line.approved_qty = line.requested_qty
        db.add(line)
        db.flush()
        db.add_all(m.MrpRqLineLink(rq_line_id=row.id, request_line_id=line.id) for row in rows)
    log(db, user, "REGISTRO_RQ", request.number, new="APROBADO", after=len(groups), reason=f"Registrado en el módulo RQ: {rq.number}")
    process_request(db, user, request, automatic=True)


# ------------------------------------------------------------------ MRP → RQ

def create_order(db: Session, user, request: m.MrpRequest, picking: m.MrpPicking):
    """La orden de picking del MRP pasa a la cola del módulo RQ con las cantidades reservadas."""
    db.flush()
    if request.origin == FROM_RQ:  # su orden es el propio RQ, y la guía ya está emitida: se descuenta de una vez
        discount(db, user, request, db.scalars(select(m.MrpReservation).where(m.MrpReservation.picking_id == picking.id)).all(), "Guía registrada en el módulo RQ")
        return
    held, lots, subs = defaultdict(float), [], set()
    for res in db.scalars(select(m.MrpReservation).where(m.MrpReservation.picking_id == picking.id).order_by(m.MrpReservation.id)):
        held[res.request_line_id] += res.qty
        subs.add(res.subwarehouse_id)
        if res.lot:
            lots.append(f"{res.code}: {res.qty:g} del lote {res.lot}")
    rows = {line.id: line for line in db.scalars(select(m.MrpRequestLine).where(m.MrpRequestLine.id.in_(held)))}
    products = catalog(db, {line.code for line in rows.values()})
    origin = db.get(models.Warehouse, picking.warehouse_id)
    dest = db.get(models.Warehouse, request.dest_warehouse_id) if request.dest_warehouse_id else None
    sub = next(iter(subs)) if len(subs) == 1 else None
    place = db.get(models.Subwarehouse, sub) if sub else None
    doc = blank_document()
    doc.update(
        doc_type="MRP", doc_number=picking.number, doc_key=doc_key("MRP", "", picking.number), related_documents=request.number,
        issue_date=today().isoformat(), required_date=request.required_date.isoformat() if request.required_date else "",
        transfer_reason="Atención de requerimiento", requester_area=request.site, requester_user=request.requester,
        cost_center=request.cost_center, priority=request.priority,
        observations=" · ".join(filter(None, (request.observations, f"Preparar {'; '.join(lots)}" if lots else ""))),
        origin={"warehouse_code": origin.code, "warehouse_name": origin.name, "subwarehouse_code": place.code if place else "",
                "subwarehouse_name": place.name if place else ""},
        dest={"warehouse_code": dest.code if dest else "", "warehouse_name": dest.name if dest else request.dest_name,
              "subwarehouse_name": request.dest_subname},
        _ids={"origin": (origin.id, sub), "dest": (dest.id if dest else None, None)},
        lines=[])
    for item, (line_id, qty) in enumerate(held.items(), start=1):
        line = rows[line_id]
        product = products.get(key(line.code))
        doc["lines"].append({"item": item, "line_ref": str(item), "code": line.code, "description": line.description, "unit": line.unit,
                             "qty": qty_round(qty), "product_id": product.id if product else None, "family": line.line,
                             "product_line": line.family, "master_mismatch": ""})
    rq = create_rq(db, doc, user, "MRP")
    db.flush()
    db.add(m.MrpRqLink(rq_id=rq.id, request_id=request.id, picking_id=picking.id, origin=FROM_MRP))
    by_item = dict(db.execute(select(q.RqLine.item, q.RqLine.id).where(q.RqLine.rq_id == rq.id)).all())
    db.add_all(m.MrpRqLineLink(rq_line_id=by_item[item], request_line_id=line_id) for item, line_id in enumerate(held, start=1))
    log(db, user, "ORDEN_RQ", request.number, after=len(held), reason=f"{picking.number} → {rq.number} en la cola del módulo RQ")


def _movement(db, user, request, res, qty, kind, reason, unit_cost=0, in_erp=False):
    db.add(m.MrpMovement(kind=kind, warehouse_id=res.warehouse_id, subwarehouse_id=res.subwarehouse_id, code=res.code, lot=res.lot, qty=qty,
                         unit_cost=unit_cost, reference=request.number, dest_name=request.dest_name, request_line_id=res.request_line_id,
                         picking_id=res.picking_id, in_erp=in_erp, reason=reason, user_name=actor(user)))


def discount(db: Session, user, request: m.MrpRequest, reservations, reason: str):
    """Descuenta del stock lo reservado; queda apartado para el RQ hasta que salga."""
    db.flush()
    reservations = [res for res in reservations if res.status == "ACTIVA"]
    costs = dict(db.execute(select(m.MrpRequestLine.id, m.MrpRequestLine.unit_cost).where(m.MrpRequestLine.request_id == request.id)).all())
    for res in reservations:
        _movement(db, user, request, res, -res.qty, "ATENCION", reason, costs.get(res.request_line_id, 0))
        res.status = "DESCONTADA"
        log(db, user, "DESCUENTO", request.number, code=res.code, warehouse_id=res.warehouse_id, before=res.qty, after=0, reason=reason)
    db.flush()


def _give_back(db, user, request, res, qty, reason):
    """Libera (todo o parte de) lo apartado; si ya se había descontado, el stock vuelve."""
    log(db, user, "RESERVA_LIBERADA", request.number, code=res.code, warehouse_id=res.warehouse_id, before=res.qty, after=r4(res.qty - qty), reason=reason)
    if res.status == "DESCONTADA":
        _movement(db, user, request, res, qty, "DEVOLUCION", reason)
    if qty >= res.qty - EPS:
        res.status, res.closed_by, res.closed_at = "LIBERADA", actor(user), now()
    else:
        res.qty = r4(res.qty - qty)


def already_in_erp(db: Session, user, request: m.MrpRequest, lines, picking_of) -> bool:
    """Guía emitida antes del corte del stock cargado: el ERP ya la descontó, así que se aparta completa sin mover stock."""
    if request.origin != FROM_RQ:
        return False
    from .mrp_requests import pending_of, reserved_by_line
    sub = origin_sub(db, request)
    cuts = {base.subwarehouse_id: cut for base, cut in current_bases(db, [request.source_warehouse_id])}
    cut = cuts.get(sub) or (max(cuts.values()) if cuts and sub is None else None)
    if cut is None or request.issue_date >= day_of(cut):
        return False
    held = reserved_by_line(db, [line.id for line in lines])
    needs = [(line, r4(pending_of(line) - held.get(line.id, 0))) for line in lines]
    needs = [(line, need) for line, need in needs if need > EPS]
    if needs:
        picking = picking_of()
        for line, need in needs:
            res = m.MrpReservation(request_line_id=line.id, picking_id=picking.id, warehouse_id=request.source_warehouse_id, subwarehouse_id=sub,
                                   code=line.code, qty=need, status="DESCONTADA", created_by=picking.created_by)
            db.add(res)
            _movement(db, user, request, res, -need, "ATENCION", "Guía ya descontada en el stock cargado del ERP", line.unit_cost, in_erp=True)
            log(db, user, "DESCUENTO", request.number, code=line.code, warehouse_id=request.source_warehouse_id, before=need, after=0,
                reason=f"Emitida el {request.issue_date:%d/%m/%Y}, antes del corte del stock: ya venía descontada")
        db.flush()
    return True


def origin_sub(db: Session, request: m.MrpRequest) -> int | None:
    """Subalmacén del que debe salir un requerimiento nacido en RQ; None = cualquiera del almacén."""
    if request.origin != FROM_RQ:
        return None
    return db.scalar(select(q.Rq.origin_subwarehouse_id).join(m.MrpRqLink, m.MrpRqLink.rq_id == q.Rq.id).where(m.MrpRqLink.request_id == request.id))


def _annul_order(db: Session, user, rq: q.Rq, reason: str):
    rq_log(db, rq.id, "ANULACION", user, from_status=rq.status, to_status="ANULADO", details=f"Desde el MRP: {reason}")
    rq.status, rq.annulled_at, rq.annulled_by, rq.annul_reason = "ANULADO", now(), actor(user), f"Desde el MRP: {reason}"[:500]


def withdraw(db: Session, user, request: m.MrpRequest, reason: str, picking: m.MrpPicking | None = None):
    """Antes de liberar o anular en el MRP: retira de la cola las órdenes que nadie tomó y frena si ya se están preparando."""
    for link, _ in links_of(db, [request.id]):
        if picking is not None and link.picking_id not in (None, picking.id):
            continue
        if link.origin == FROM_RQ and picking is not None:
            raise HTTPException(409, f"{request.number} es una guía ya descontada del stock: anúlala en el módulo RQ y el stock volverá solo.")
        rq = db.scalar(select(q.Rq).where(q.Rq.id == link.rq_id).with_for_update().execution_options(populate_existing=True))
        if link.origin == FROM_RQ and picking is None:
            raise HTTPException(409, f"{request.number} se registró en el módulo RQ: anúlalo desde allí y el MRP se actualizará solo.")
        if rq.status in CLOSED:
            continue
        if rq.status == "EMITIDO":
            if link.origin == FROM_MRP:
                _annul_order(db, user, rq, reason)
            continue
        owed = db.scalars(select(q.RqLine).where(q.RqLine.rq_id == rq.id)).all()
        if any(_owed(line) > ROUND for line in owed):
            raise HTTPException(409, f"{rq.number} ya se está preparando en el módulo RQ ({STATUS_LABELS.get(rq.status, rq.status).lower()}). "
                                     "Anula allí la orden o su saldo: la reserva se liberará sola.")


def sync_header(db: Session, user, request: m.MrpRequest, reason: str):
    """Prioridad y fecha requerida son las mismas en los dos módulos."""
    required = request.required_date.isoformat() if request.required_date else ""
    for link, rq in links_of(db, [request.id]):
        if rq.status in CLOSED:
            continue
        if rq.priority != request.priority:
            rq_log(db, rq.id, "PRIORIDAD", user, details=f"{rq.priority} → {request.priority}. Motivo: {reason}")
            rq.priority = request.priority
        if required and rq.required_date != required:
            rq_log(db, rq.id, "FECHA_REQUERIDA", user, details=f"{rq.required_date or 'N/D'} → {required}. Motivo: {reason}")
            rq.required_date = required


# ------------------------------------------------------------------ avance del módulo RQ → existencias del MRP

def _owed(line: q.RqLine) -> float:
    """Lo que la línea del RQ todavía debe despachar."""
    return max(0.0, line.requested_qty - line.annulled_qty - line.dispatched_qty)


class _Scope:
    """Un RQ enlazado con su requerimiento del MRP, sus reservas y sus equivalencias de unidad."""

    def __init__(self, db: Session, user, rq: q.Rq, link: m.MrpRqLink):
        self.db, self.user, self.rq, self.link = db, user, rq, link
        db.flush()
        self.request = db.get(m.MrpRequest, link.request_id)
        self.lines = {line.id: line for line in db.scalars(select(m.MrpRequestLine).where(m.MrpRequestLine.request_id == link.request_id))}
        self.rq_lines = {line.id: line for line in db.scalars(select(q.RqLine).where(q.RqLine.rq_id == rq.id))}
        self.target = dict(db.execute(select(m.MrpRqLineLink.rq_line_id, m.MrpRqLineLink.request_line_id)
                                      .where(m.MrpRqLineLink.rq_line_id.in_(self.rq_lines))).all())
        self.units = units_map(db)

    def factor(self, rq_line: q.RqLine) -> float:
        line = self.lines[self.target[rq_line.id]]
        return unit_factor(self.units, line.code, rq_line.unit, line.unit) or 1.0

    def active(self, line_id: int | None = None) -> list[m.MrpReservation]:
        R = m.MrpReservation
        statement = select(R).where(R.status.in_(HELD), R.request_line_id.in_(self.lines if line_id is None else [line_id]))
        if self.link.picking_id:
            statement = statement.where(R.picking_id == self.link.picking_id)
        return self.db.scalars(statement.order_by(R.status.desc(), R.id)).all()  # primero lo ya descontado

    def trim(self, line_id: int, reason: str):
        """La reserva nunca supera lo que el RQ todavía debe despachar."""
        owed = r4(sum(_owed(row) * self.factor(row) for row in self.rq_lines.values() if self.target.get(row.id) == line_id))
        extra = r4(sum(res.qty for res in self.active(line_id)) - (owed if owed > ROUND else 0))
        for res in reversed(self.active(line_id)):
            if extra <= EPS:
                break
            cut = min(res.qty, extra)
            extra = r4(extra - cut)
            _give_back(self.db, self.user, self.request, res, cut, reason)
        self.db.flush()

    def close(self, reason: str):
        """Cierra las órdenes de picking sin reservas vivas y recalcula el estado del requerimiento."""
        from .mrp_requests import refresh
        self.db.flush()
        for picking in self.db.scalars(select(m.MrpPicking).where(m.MrpPicking.request_id == self.request.id, m.MrpPicking.status == "PENDIENTE")):
            states = set(self.db.scalars(select(m.MrpReservation.status).where(m.MrpReservation.picking_id == picking.id)))
            if not states & set(HELD):
                picking.status = "ATENDIDO" if "CONSUMIDA" in states else "ANULADO"
                picking.closed_by, picking.closed_at = actor(self.user), now()
        refresh(self.db, self.request, self.user, reason)


def _scope(db: Session, user, rq: q.Rq) -> _Scope | None:
    link = link_of(db, rq.id)
    return _Scope(db, user, rq, link) if link else None


def started(db: Session, user, rq: q.Rq, quantities: dict[int, float]):
    """Inicio de picking: descuenta lo que se va a preparar. `quantities` = {línea del RQ: cantidad autorizada}."""
    scope = _scope(db, user, rq)
    if scope is None:
        return
    needs = defaultdict(float)
    for rq_line_id, qty in quantities.items():
        needs[scope.target[rq_line_id]] += qty * scope.factor(scope.rq_lines[rq_line_id])
    reason = f"{rq.number} · Inicio de picking"
    warehouse = rq.origin_warehouse_id
    items = stock(db, {scope.lines[line_id].code for line_id in needs}, [warehouse])
    for line_id, need in needs.items():
        held = scope.active(line_id)
        missing = r4(need - sum(res.qty for res in held))
        if missing > EPS:  # sin reserva previa (p. ej., reponer lo que no llegó): toma lo disponible
            for lot, take in allocate(items.get((warehouse, key(scope.lines[line_id].code))), missing, today(), rq.origin_subwarehouse_id):
                res = m.MrpReservation(request_line_id=line_id, picking_id=scope.link.picking_id, warehouse_id=warehouse, subwarehouse_id=lot.subwarehouse_id,
                                       code=scope.lines[line_id].code, lot=lot.lot, qty=take, created_by=actor(user))
                db.add(res)
                held.append(res)
        discount(db, user, scope.request, held, reason)


def dispatched(db: Session, user, rq: q.Rq, quantities: dict[int, float], reference: str):
    """La mercancía salió: cierra lo apartado y registra la atención. Solo descuenta lo que no se había descontado.

    `quantities` = {línea del RQ: cantidad que acaba de salir}, ya sumada en `dispatched_qty`.
    """
    scope = _scope(db, user, rq)
    if scope is None or not quantities:
        return
    out, first = defaultdict(float), defaultdict(float)
    for rq_line_id, qty in quantities.items():
        row = scope.rq_lines[rq_line_id]
        line_id, factor = scope.target[rq_line_id], scope.factor(row)
        out[line_id] += qty * factor
        # Reponer lo que no llegó a destino vuelve a descontar stock, pero no es una atención nueva.
        due = row.requested_qty - row.annulled_qty
        first[line_id] += max(0.0, min(row.dispatched_qty, due) - min(row.dispatched_qty - qty, due)) * factor
    warehouse = rq.origin_warehouse_id
    items = stock(db, {scope.lines[line_id].code for line_id in out}, [warehouse])
    for line_id, total in out.items():
        line, left, plan = scope.lines[line_id], r4(total), []
        for res in scope.active(line_id):
            take = r4(min(res.qty, left))
            if take <= EPS:
                break
            left = r4(left - take)
            if res.status == "ACTIVA":
                plan.append((res.subwarehouse_id, res.lot, take, res.picking_id))
            if take < res.qty - EPS:  # salida parcial: el resto sigue reservado para esta orden
                db.add(m.MrpReservation(request_line_id=line_id, picking_id=res.picking_id, warehouse_id=res.warehouse_id, subwarehouse_id=res.subwarehouse_id,
                                        code=res.code, lot=res.lot, qty=take, status="CONSUMIDA", created_by=res.created_by, closed_by=actor(user), closed_at=now()))
                res.qty = r4(res.qty - take)
            else:
                res.status, res.closed_by, res.closed_at = "CONSUMIDA", actor(user), now()
        item, note = items.get((warehouse, key(line.code))), ""
        if left > EPS:
            for lot, take in allocate(item, left, today(), rq.origin_subwarehouse_id):
                plan.append((lot.subwarehouse_id, lot.lot, take, None))
                left = r4(left - take)
        if left > EPS:  # salió físicamente sin respaldo en el sistema: se descuenta igual y queda a la vista
            plan.append((rq.origin_subwarehouse_id, "", left, None))
            note = f" · {left:g} {line.unit} sin stock registrado que las respalde"
        for sub, lot, take, picking_id in plan:
            db.add(m.MrpMovement(kind="ATENCION", warehouse_id=warehouse, subwarehouse_id=sub, code=item.code if item else line.code, lot=lot, qty=-take,
                                 unit_cost=(item.unit_cost if item else 0) or line.unit_cost, reference=scope.request.number, dest_name=scope.request.dest_name,
                                 request_line_id=line_id, picking_id=picking_id, reason=f"{rq.number} · {reference}{note}", user_name=actor(user)))
        before, line.attended_qty = line.attended_qty, r4(line.attended_qty + first[line_id])
        log(db, user, "ATENCION", scope.request.number, code=line.code, warehouse_id=warehouse, before=before, after=line.attended_qty,
            reason=f"{rq.number} · {reference}{note}")
        db.flush()
        scope.trim(line_id, "La orden ya no debe esa cantidad")
    scope.close(reference)


def balance_annulled(db: Session, user, rq: q.Rq, rq_line: q.RqLine, qty: float, reason: str, *, left_warehouse=False):
    """Saldo anulado en RQ: lo que no salió vuelve al stock. Lo no entregado (`left_warehouse`) ya había salido."""
    from .mrp_requests import pending_of
    scope = _scope(db, user, rq)
    if scope is None:
        return
    line = scope.lines[scope.target[rq_line.id]]
    if scope.link.origin == FROM_RQ and not left_warehouse:
        cut = r4(min(pending_of(line), qty * scope.factor(rq_line)))
        if cut > EPS:
            log(db, user, "SALDO_ANULADO", scope.request.number, code=line.code, before=pending_of(line), after=r4(pending_of(line) - cut), reason=reason)
            line.cancelled_qty = r4(line.cancelled_qty + cut)
    scope.trim(line.id, reason)
    scope.close(reason)


def annulled(db: Session, user, rq: q.Rq, reason: str):
    """RQ anulado completo (solo es posible si nada salió)."""
    scope = _scope(db, user, rq)
    if scope is None:
        return
    for res in scope.active():
        _give_back(db, user, scope.request, res, res.qty, f"{rq.number} anulado: {reason}")
    request = scope.request
    if scope.link.origin == FROM_RQ and request.status != "ANULADO":
        log(db, user, "ANULACION", request.number, old=request.status, new="ANULADO", reason=reason)
        request.status, request.annulled_by, request.annulled_at, request.annul_reason = "ANULADO", actor(user), now(), reason
    scope.close(f"{rq.number} anulado")


def priority_changed(db: Session, user, rq: q.Rq, reason: str):
    link = link_of(db, rq.id)
    if link is None:
        return
    request = db.get(m.MrpRequest, link.request_id)
    if request.priority != rq.priority:
        log(db, user, "PRIORIDAD", request.number, old=request.priority, new=rq.priority, reason=reason)
        request.priority = rq.priority
        sync_header(db, user, request, reason)


# ------------------------------------------------------------------ consulta

def holds(db: Session, rq_ids) -> dict[tuple[int, str], tuple[float, float]]:
    """{(RQ, SKU): (todo lo apartado para él, la parte ya descontada del stock)}."""
    R, K = m.MrpReservation, m.MrpRqLink
    out = {}
    links = db.execute(select(K.rq_id, K.request_id, K.picking_id).where(K.rq_id.in_(set(rq_ids)))).all()
    if not links:
        return out
    rows = db.execute(select(m.MrpRequestLine.request_id, R.picking_id, R.code, R.qty, R.status).join(R, R.request_line_id == m.MrpRequestLine.id)
                      .where(R.status.in_(HELD), m.MrpRequestLine.request_id.in_({l.request_id for l in links}))).all()
    by_request = defaultdict(list)
    for row in rows:
        by_request[row.request_id].append(row)
    for link in links:
        for row in by_request[link.request_id]:
            if link.picking_id in (None, row.picking_id):
                total, taken = out.get((link.rq_id, key(row.code)), (0.0, 0.0))
                out[link.rq_id, key(row.code)] = (total + row.qty, taken + (row.qty if row.status == "DESCONTADA" else 0))
    return out


def references(db: Session, rq_ids) -> dict[int, dict]:
    """{RQ: requerimiento del MRP al que pertenece}, para mostrarlo en el módulo RQ."""
    rows = db.execute(select(m.MrpRqLink.rq_id, m.MrpRqLink.origin, m.MrpRequest.id, m.MrpRequest.number, m.MrpRequest.status, m.MrpPicking.number.label("picking"))
                      .join(m.MrpRequest, m.MrpRequest.id == m.MrpRqLink.request_id).outerjoin(m.MrpPicking, m.MrpPicking.id == m.MrpRqLink.picking_id)
                      .where(m.MrpRqLink.rq_id.in_(set(rq_ids)))).all()
    return {row.rq_id: {"id": row.id, "number": row.number, "status": row.status, "picking": row.picking or "", "origin": row.origin} for row in rows}


def orders(db: Session, pickings: list[m.MrpPicking]) -> dict[int, dict]:
    """{orden de picking: RQ que la ejecuta}, para mostrarlo en el MRP."""
    links = links_of(db, {p.request_id for p in pickings})
    ids = [rq.id for _, rq in links]
    users = dict(db.execute(select(q.RqPicking.rq_id, q.RqPicking.user_name).where(q.RqPicking.rq_id.in_(ids)).order_by(q.RqPicking.id)).all())
    out = {}
    for picking in pickings:
        for link, rq in links:
            if link.request_id == picking.request_id and link.picking_id in (None, picking.id):
                out[picking.id] = {"id": rq.id, "number": rq.number, "status": rq.status, "status_label": STATUS_LABELS.get(rq.status, rq.status),
                                   "user": users.get(rq.id, ""), "gr_number": rq.gr_number, "started": rq.status != "EMITIDO", "source": link.origin}
    return out
