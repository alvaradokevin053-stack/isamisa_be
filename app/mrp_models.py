"""Tablas del módulo MRP (planificación de requerimientos de materiales).

El MRP no duplica maestros: usa `products`, `warehouses`, `subwarehouses` y la base de stock vigente
(`stock_imports`/`stock_lines`). Esa base es la foto del ERP a una fecha de corte y nunca se modifica desde
aquí; lo que ocurre después del corte vive en `mrp_movimientos`:

    stock registrado = base vigente + movimientos MRP posteriores al corte

Por eso una carga nueva del ERP no vuelve a descontar lo que el ERP ya descontó.
"""
from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base
from .rq_models import utcnow


class MrpSetting(Base):
    __tablename__ = "mrp_configuracion"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, default="null")
    updated_by: Mapped[str] = mapped_column(String(120), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MrpImport(Base):
    """Histórico de cargas masivas de Excel."""
    __tablename__ = "mrp_cargas"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)  # RQ, EXISTENCIAS, CONSUMOS, PARAMETROS
    filename: Mapped[str] = mapped_column(String(255), default="")
    rows: Mapped[int] = mapped_column(Integer, default=0)
    created: Mapped[int] = mapped_column(Integer, default=0)
    updated: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    errors_json: Mapped[str] = mapped_column(Text, default="[]")
    summary: Mapped[str] = mapped_column(Text, default="")
    cutoff_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MrpRequest(Base):
    __tablename__ = "mrp_requerimientos"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    issue_date: Mapped[date] = mapped_column(Date, index=True)
    required_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    site: Mapped[str] = mapped_column(String(120), default="")
    # Destino como texto: muchas sedes no están registradas como almacén. Si lo están, se enlazan.
    dest_name: Mapped[str] = mapped_column(String(120), default="")
    dest_subname: Mapped[str] = mapped_column(String(120), default="")
    dest_warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id"), nullable=True, index=True)
    source_warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id"), nullable=True, index=True)
    requester: Mapped[str] = mapped_column(String(120), default="")
    cost_center: Mapped[str] = mapped_column(String(60), default="")
    priority: Mapped[str] = mapped_column(String(10), default="NORMAL")
    status: Mapped[str] = mapped_column(String(20), default="PENDIENTE", index=True)
    observations: Mapped[str] = mapped_column(Text, default="")
    origin: Mapped[str] = mapped_column(String(10), default="MANUAL")
    import_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_cargas.id"), nullable=True)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    approved_by: Mapped[str] = mapped_column(String(120), default="")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_by: Mapped[str] = mapped_column(String(120), default="")
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Autorización puntual para atender este RQ de forma parcial.
    partial_authorized_by: Mapped[str] = mapped_column(String(120), default="")
    annulled_by: Mapped[str] = mapped_column(String(120), default="")
    annulled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    annul_reason: Mapped[str] = mapped_column(Text, default="")


class MrpRequestLine(Base):
    __tablename__ = "mrp_requerimientos_detalle"
    __table_args__ = (UniqueConstraint("request_id", "code", name="uq_mrp_rq_sku"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("mrp_requerimientos.id"), index=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    line: Mapped[str] = mapped_column(String(100), default="")
    family: Mapped[str] = mapped_column(String(100), default="")
    unit: Mapped[str] = mapped_column(String(20), default="UND")
    requested_qty: Mapped[float] = mapped_column(Float, default=0)
    approved_qty: Mapped[float | None] = mapped_column(Float, nullable=True)
    attended_qty: Mapped[float] = mapped_column(Float, default=0)
    cancelled_qty: Mapped[float] = mapped_column(Float, default=0)  # saldo aprobado que se anuló sin atender
    unit_cost: Mapped[float] = mapped_column(Float, default=0)
    observations: Mapped[str] = mapped_column(Text, default="")


class MrpPicking(Base):
    __tablename__ = "mrp_picking"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("mrp_requerimientos.id"), index=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"))
    status: Mapped[str] = mapped_column(String(12), default="PENDIENTE", index=True)  # PENDIENTE, ATENDIDO, ANULADO
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_by: Mapped[str] = mapped_column(String(120), default="")
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MrpRqLink(Base):
    """Enlace entre un requerimiento del MRP y el RQ que lo prepara y despacha."""
    __tablename__ = "mrp_rq_enlace"
    id: Mapped[int] = mapped_column(primary_key=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), unique=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("mrp_requerimientos.id"), index=True)
    picking_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_picking.id"), nullable=True, unique=True)  # solo si nació en el MRP
    origin: Mapped[str] = mapped_column(String(3))  # dónde nació el requerimiento: MRP o RQ
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MrpRqLineLink(Base):
    __tablename__ = "mrp_rq_enlace_detalle"
    rq_line_id: Mapped[int] = mapped_column(ForeignKey("rq_detalle.id"), primary_key=True, autoincrement=False)
    request_line_id: Mapped[int] = mapped_column(ForeignKey("mrp_requerimientos_detalle.id"), index=True)


class MrpTransfer(Base):
    __tablename__ = "mrp_transferencias"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    from_warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    to_warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    status: Mapped[str] = mapped_column(String(12), default="SOLICITADA", index=True)  # SOLICITADA, APROBADA, EN_TRANSITO, RECIBIDA, ANULADA
    eta: Mapped[date | None] = mapped_column(Date, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    approved_by: Mapped[str] = mapped_column(String(120), default="")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_by: Mapped[str] = mapped_column(String(120), default="")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    received_by: Mapped[str] = mapped_column(String(120), default="")
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    annul_reason: Mapped[str] = mapped_column(Text, default="")


class MrpTransferLine(Base):
    __tablename__ = "mrp_transferencias_detalle"
    __table_args__ = (UniqueConstraint("transfer_id", "code", name="uq_mrp_transfer_sku"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    transfer_id: Mapped[int] = mapped_column(ForeignKey("mrp_transferencias.id"), index=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    qty: Mapped[float] = mapped_column(Float, default=0)
    received_qty: Mapped[float | None] = mapped_column(Float, nullable=True)


class MrpReservation(Base):
    """Existencias comprometidas para un RQ o una transferencia, por ubicación y lote."""
    __tablename__ = "mrp_reservas"
    id: Mapped[int] = mapped_column(primary_key=True)
    request_line_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_requerimientos_detalle.id"), nullable=True, index=True)
    picking_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_picking.id"), nullable=True, index=True)
    transfer_line_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_transferencias_detalle.id"), nullable=True, index=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    subwarehouse_id: Mapped[int | None] = mapped_column(ForeignKey("subwarehouses.id"), nullable=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    lot: Mapped[str] = mapped_column(String(80), default="")
    qty: Mapped[float] = mapped_column(Float, default=0)
    status: Mapped[str] = mapped_column(String(10), default="ACTIVA", index=True)  # ACTIVA, DESCONTADA (ya restada del stock, en preparación), CONSUMIDA, LIBERADA
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_by: Mapped[str] = mapped_column(String(120), default="")
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MrpPurchase(Base):
    __tablename__ = "mrp_compras"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    unit: Mapped[str] = mapped_column(String(20), default="UND")
    line: Mapped[str] = mapped_column(String(100), default="")
    family: Mapped[str] = mapped_column(String(100), default="")
    unit_cost: Mapped[float] = mapped_column(Float, default=0)
    # Foto del análisis con el que se autorizó la compra.
    demand_qty: Mapped[float] = mapped_column(Float, default=0)
    available_qty: Mapped[float] = mapped_column(Float, default=0)
    missing_qty: Mapped[float] = mapped_column(Float, default=0)
    suggested_qty: Mapped[float] = mapped_column(Float, default=0)
    abc: Mapped[str] = mapped_column(String(4), default="")
    daily_avg: Mapped[float | None] = mapped_column(Float, nullable=True)
    coverage_days: Mapped[float | None] = mapped_column(Float, nullable=True)
    qty: Mapped[float] = mapped_column(Float, default=0)
    priority: Mapped[str] = mapped_column(String(10), default="NORMAL")
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="PENDIENTE_DERIVACION", index=True)
    po_number: Mapped[str] = mapped_column(String(40), default="", index=True)
    po_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    eta: Mapped[date | None] = mapped_column(Date, nullable=True)
    purchased_qty: Mapped[float] = mapped_column(Float, default=0)
    received_qty: Mapped[float] = mapped_column(Float, default=0)
    observations: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    derived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MrpPurchaseRequest(Base):
    """RQ que originaron una necesidad de compra (trazabilidad de la consolidación)."""
    __tablename__ = "mrp_compras_rq"
    id: Mapped[int] = mapped_column(primary_key=True)
    purchase_id: Mapped[int] = mapped_column(ForeignKey("mrp_compras.id"), index=True)
    request_line_id: Mapped[int] = mapped_column(ForeignKey("mrp_requerimientos_detalle.id"), index=True)
    qty: Mapped[float] = mapped_column(Float, default=0)


class MrpMovement(Base):
    """Kardex. Un movimiento confirmado no se borra: se revierte con otro de signo contrario."""
    __tablename__ = "mrp_movimientos"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)  # ATENCION, DEVOLUCION, RECEPCION, TRANSFER_SALIDA, TRANSFER_ENTRADA, AJUSTE, REVERSION
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    subwarehouse_id: Mapped[int | None] = mapped_column(ForeignKey("subwarehouses.id"), nullable=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    lot: Mapped[str] = mapped_column(String(80), default="")
    qty: Mapped[float] = mapped_column(Float, default=0)  # con signo: + entra, − sale
    unit_cost: Mapped[float] = mapped_column(Float, default=0)
    reference: Mapped[str] = mapped_column(String(80), default="")
    dest_name: Mapped[str] = mapped_column(String(120), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    request_line_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_requerimientos_detalle.id"), nullable=True, index=True)
    picking_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_picking.id"), nullable=True, index=True)
    purchase_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_compras.id"), nullable=True, index=True)
    transfer_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_transferencias.id"), nullable=True, index=True)
    reversal_of: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    reversed: Mapped[bool] = mapped_column(Boolean, default=False)
    # Base del ERP cargada después del movimiento pero que todavía no lo incluía: sigue contando sobre ella.
    pending_base_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    in_erp: Mapped[bool] = mapped_column(Boolean, default=False)  # la base vigente ya lo traía descontado
    user_name: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class MrpStockCut(Base):
    """Fecha de corte de una base de stock. Sin registro, el corte es la hora de carga."""
    __tablename__ = "mrp_cortes_stock"
    stock_import_id: Mapped[int] = mapped_column(ForeignKey("stock_imports.id"), primary_key=True, autoincrement=False)
    cutoff_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MrpLot(Base):
    __tablename__ = "mrp_lotes"
    __table_args__ = (UniqueConstraint("code", "lot", name="uq_mrp_lote"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    lot: Mapped[str] = mapped_column(String(80))
    expiry: Mapped[date] = mapped_column(Date)


class MrpBlock(Base):
    __tablename__ = "mrp_bloqueos"
    id: Mapped[int] = mapped_column(primary_key=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    subwarehouse_id: Mapped[int | None] = mapped_column(ForeignKey("subwarehouses.id"), nullable=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    lot: Mapped[str] = mapped_column(String(80), default="")
    qty: Mapped[float] = mapped_column(Float, default=0)
    reason: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    released_by: Mapped[str] = mapped_column(String(120), default="")
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MrpParam(Base):
    """Parámetros de planificación por SKU; warehouse_id = 0 aplica a todos los almacenes."""
    __tablename__ = "mrp_parametros"
    __table_args__ = (UniqueConstraint("code", "warehouse_id", name="uq_mrp_param"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    warehouse_id: Mapped[int] = mapped_column(Integer, default=0)
    stock_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    stock_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    safety_stock: Mapped[float | None] = mapped_column(Float, nullable=True)
    reorder_point: Mapped[float | None] = mapped_column(Float, nullable=True)
    lead_time_days: Mapped[float | None] = mapped_column(Float, nullable=True)
    review_days: Mapped[float | None] = mapped_column(Float, nullable=True)
    criticality: Mapped[str] = mapped_column(String(10), default="")  # ALTA, MEDIA, BAJA
    allow_partial: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class MrpUnit(Base):
    """1 `from_unit` = `factor` `to_unit`. code vacío = aplica a todos los SKU."""
    __tablename__ = "mrp_equivalencias"
    __table_args__ = (UniqueConstraint("code", "from_unit", "to_unit", name="uq_mrp_equivalencia"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(60), default="")
    from_unit: Mapped[str] = mapped_column(String(20))
    to_unit: Mapped[str] = mapped_column(String(20))
    factor: Mapped[float] = mapped_column(Float)


class MrpHistory(Base):
    """Historial cargado: consumo real de un almacén o despacho hacia él."""
    __tablename__ = "mrp_consumos"
    id: Mapped[int] = mapped_column(primary_key=True)
    row_key: Mapped[str] = mapped_column(String(64), unique=True)  # evita cargar dos veces la misma fila
    day: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(10), default="DESPACHO")  # DESPACHO, CONSUMO
    source_warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id"), nullable=True)
    dest_name: Mapped[str] = mapped_column(String(120), default="")
    code: Mapped[str] = mapped_column(String(60), index=True)
    qty: Mapped[float] = mapped_column(Float, default=0)
    document: Mapped[str] = mapped_column(String(60), default="")
    import_id: Mapped[int | None] = mapped_column(ForeignKey("mrp_cargas.id"), nullable=True, index=True)


class MrpLog(Base):
    """Trazabilidad: quién, cuándo, qué cambió y por qué."""
    __tablename__ = "mrp_historial"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    user_name: Mapped[str] = mapped_column(String(120), default="")
    action: Mapped[str] = mapped_column(String(40), index=True)
    reference: Mapped[str] = mapped_column(String(80), default="", index=True)
    code: Mapped[str] = mapped_column(String(60), default="", index=True)
    warehouse_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    qty_before: Mapped[float | None] = mapped_column(Float, nullable=True)
    qty_after: Mapped[float | None] = mapped_column(Float, nullable=True)
    from_status: Mapped[str] = mapped_column(String(30), default="")
    to_status: Mapped[str] = mapped_column(String(30), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
