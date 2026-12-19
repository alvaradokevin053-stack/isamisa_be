"""Modelo relacional del módulo RQ (Recepciones: gestión integral de requerimientos).

El RQ base (rq_cabecera) se separa de cada operación (picking, packing), bulto, etiqueta,
programación y entrega. Los datos documentarios se guardan como copia histórica (snapshot)
para que un cambio posterior en los maestros no altere el documento original.
Todas las fechas se almacenan en UTC; la interfaz las muestra en America/Lima.
"""
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utcnow():
    return datetime.now(timezone.utc)


class RqImport(Base):
    __tablename__ = "rq_importaciones"
    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), default="")
    stored_path: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(20), default="VISTA_PREVIA")  # VISTA_PREVIA, CONFIRMADA, DESCARTADA
    total_rows: Mapped[int] = mapped_column(Integer, default=0)
    documents_ok: Mapped[int] = mapped_column(Integer, default=0)
    documents_rejected: Mapped[int] = mapped_column(Integer, default=0)
    errors_json: Mapped[str] = mapped_column(Text, default="[]")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Rq(Base):
    __tablename__ = "rq_cabecera"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    # Clave documentaria estable (emisor|tipo|serie|correlativo): evita duplicados entre QR, Excel y registro manual.
    doc_key: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    doc_type: Mapped[str] = mapped_column(String(10), default="GR")  # GR o NT
    doc_series: Mapped[str] = mapped_column(String(20), default="")
    doc_number: Mapped[str] = mapped_column(String(30), default="")
    issuer_ruc: Mapped[str] = mapped_column(String(20), default="")
    nt_number: Mapped[str] = mapped_column(String(40), default="", index=True)
    gr_number: Mapped[str] = mapped_column(String(40), default="", index=True)
    issue_date: Mapped[str] = mapped_column(String(20), default="")
    transfer_start_date: Mapped[str] = mapped_column(String(20), default="")
    transfer_reason: Mapped[str] = mapped_column(String(160), default="")
    related_documents: Mapped[str] = mapped_column(Text, default="")
    origin_warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id"), nullable=True, index=True)
    origin_subwarehouse_id: Mapped[int | None] = mapped_column(ForeignKey("subwarehouses.id"), nullable=True)
    dest_warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id"), nullable=True, index=True)
    dest_subwarehouse_id: Mapped[int | None] = mapped_column(ForeignKey("subwarehouses.id"), nullable=True)
    # Copias documentarias: origen, destino, remitente, destinatario, transporte, carga y datos extra.
    origin_json: Mapped[str] = mapped_column(Text, default="{}")
    dest_json: Mapped[str] = mapped_column(Text, default="{}")
    sender_json: Mapped[str] = mapped_column(Text, default="{}")
    recipient_json: Mapped[str] = mapped_column(Text, default="{}")
    transport_json: Mapped[str] = mapped_column(Text, default="{}")
    cargo_json: Mapped[str] = mapped_column(Text, default="{}")
    document_json: Mapped[str] = mapped_column(Text, default="{}")
    requester_area: Mapped[str] = mapped_column(String(120), default="")
    requester_user: Mapped[str] = mapped_column(String(120), default="")
    cost_center: Mapped[str] = mapped_column(String(60), default="")
    priority: Mapped[str] = mapped_column(String(10), default="NORMAL", index=True)
    required_date: Mapped[str] = mapped_column(String(20), default="")
    observations: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(10), default="MANUAL")  # QR, EXCEL, MANUAL
    import_id: Mapped[int | None] = mapped_column(ForeignKey("rq_importaciones.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="EMITIDO", index=True)
    attention: Mapped[str] = mapped_column(String(20), default="SIN_ATENDER")
    queue_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    queue_rank_reason: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    close_kind: Mapped[str] = mapped_column(String(20), default="")  # ENTREGA_COMPLETA o ADMINISTRATIVO
    annulled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    annulled_by: Mapped[str] = mapped_column(String(120), default="")
    annul_reason: Mapped[str] = mapped_column(Text, default="")
    lines: Mapped[list["RqLine"]] = relationship(back_populates="rq", order_by="RqLine.item")


class RqLine(Base):
    __tablename__ = "rq_detalle"
    __table_args__ = (UniqueConstraint("rq_id", "item", name="uq_rq_detalle_item"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    item: Mapped[int] = mapped_column(Integer)
    line_ref: Mapped[str] = mapped_column(String(40), default="")
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True, index=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    family: Mapped[str] = mapped_column(String(100), default="")
    product_line: Mapped[str] = mapped_column(String(100), default="")
    unit: Mapped[str] = mapped_column(String(20), default="UND")
    requested_qty: Mapped[float] = mapped_column(Float, default=0)
    prepared_qty: Mapped[float] = mapped_column(Float, default=0)
    dispatched_qty: Mapped[float] = mapped_column(Float, default=0)
    delivered_qty: Mapped[float] = mapped_column(Float, default=0)
    annulled_qty: Mapped[float] = mapped_column(Float, default=0)
    master_mismatch: Mapped[str] = mapped_column(Text, default="")
    rq: Mapped["Rq"] = relationship(back_populates="lines")


class RqDocument(Base):
    __tablename__ = "rq_documentos"
    id: Mapped[int] = mapped_column(primary_key=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="ARCHIVO")  # GR, NT, QR, EXCEL, ARCHIVO
    reference: Mapped[str] = mapped_column(String(200), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    stored_path: Mapped[str] = mapped_column(String(500), default="")
    mime: Mapped[str] = mapped_column(String(100), default="")
    raw_value: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RqPicking(Base):
    __tablename__ = "rq_picking"
    __table_args__ = (UniqueConstraint("rq_id", "sequence", name="uq_rq_picking_seq"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    sequence: Mapped[int] = mapped_column(Integer, default=1)
    op_code: Mapped[str] = mapped_column(String(10), default="")  # "" atención base; P01, P02… regularizaciones
    status: Mapped[str] = mapped_column(String(20), default="EN_PICKING", index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    user_name: Mapped[str] = mapped_column(String(120), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_seconds: Mapped[float] = mapped_column(Float, default=0)
    queue_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    partial: Mapped[bool] = mapped_column(Boolean, default=False)
    partial_authorized_by: Mapped[str] = mapped_column(String(120), default="")
    partial_authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stock_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lines: Mapped[list["RqPickingLine"]] = relationship(back_populates="picking", order_by="RqPickingLine.id")


class RqPickingLine(Base):
    __tablename__ = "rq_picking_detalle"
    __table_args__ = (UniqueConstraint("picking_id", "rq_line_id", name="uq_rq_picking_line"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    picking_id: Mapped[int] = mapped_column(ForeignKey("rq_picking.id"), index=True)
    rq_line_id: Mapped[int] = mapped_column(ForeignKey("rq_detalle.id"), index=True)
    pending_id: Mapped[int | None] = mapped_column(ForeignKey("rq_pendientes.id"), nullable=True)
    authorized_qty: Mapped[float] = mapped_column(Float, default=0)
    prepared_qty: Mapped[float | None] = mapped_column(Float, nullable=True)
    state: Mapped[str] = mapped_column(String(20), default="SIN_VALIDAR")  # SIN_VALIDAR, CONFORME, PARCIAL, FALTANTE
    reason_code: Mapped[str] = mapped_column(String(20), default="")
    observation: Mapped[str] = mapped_column(Text, default="")
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    validated_by: Mapped[str] = mapped_column(String(120), default="")
    picking: Mapped["RqPicking"] = relationship(back_populates="lines")


class RqPickingLocation(Base):
    __tablename__ = "rq_picking_ubicaciones"
    id: Mapped[int] = mapped_column(primary_key=True)
    picking_line_id: Mapped[int] = mapped_column(ForeignKey("rq_picking_detalle.id"), index=True)
    location_code: Mapped[str] = mapped_column(String(80), default="")
    lot: Mapped[str] = mapped_column(String(80), default="")
    expiry: Mapped[str] = mapped_column(String(20), default="")
    qty: Mapped[float] = mapped_column(Float, default=0)


class RqPacking(Base):
    __tablename__ = "rq_packing"
    id: Mapped[int] = mapped_column(primary_key=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    picking_id: Mapped[int] = mapped_column(ForeignKey("rq_picking.id"), unique=True)
    op_code: Mapped[str] = mapped_column(String(10), default="")
    status: Mapped[str] = mapped_column(String(20), default="EN_PACKING", index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    user_name: Mapped[str] = mapped_column(String(120), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_seconds: Mapped[float] = mapped_column(Float, default=0)
    packages_count: Mapped[int] = mapped_column(Integer, default=0)
    gross_weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    package_type: Mapped[str] = mapped_column(String(20), default="")
    temp_location: Mapped[str] = mapped_column(String(80), default="")
    observations: Mapped[str] = mapped_column(Text, default="")


class RqPackage(Base):
    __tablename__ = "rq_bultos"
    id: Mapped[int] = mapped_column(primary_key=True)
    packing_id: Mapped[int] = mapped_column(ForeignKey("rq_packing.id"), index=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    code: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    seq: Mapped[int] = mapped_column(Integer)
    weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="VIGENTE")  # VIGENTE, INVALIDADO, DESPACHADO, ENTREGADO
    schedule_id: Mapped[int | None] = mapped_column(ForeignKey("rq_programacion.id"), nullable=True, index=True)
    loaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RqPackageLine(Base):
    __tablename__ = "rq_bultos_detalle"
    id: Mapped[int] = mapped_column(primary_key=True)
    package_id: Mapped[int] = mapped_column(ForeignKey("rq_bultos.id"), index=True)
    rq_line_id: Mapped[int] = mapped_column(ForeignKey("rq_detalle.id"))
    qty: Mapped[float] = mapped_column(Float, default=0)


class RqLabel(Base):
    __tablename__ = "rq_etiquetas"
    __table_args__ = (UniqueConstraint("package_id", "version", name="uq_rq_etiqueta_version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    package_id: Mapped[int] = mapped_column(ForeignKey("rq_bultos.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    token: Mapped[str] = mapped_column(String(40), unique=True, index=True)  # identificador opaco del QR
    visible_number: Mapped[str] = mapped_column(String(20), default="")
    status: Mapped[str] = mapped_column(String(20), default="VIGENTE")  # VIGENTE, INVALIDADA
    print_count: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    invalidated_reason: Mapped[str] = mapped_column(Text, default="")


class RqPrint(Base):
    __tablename__ = "rq_impresiones"
    id: Mapped[int] = mapped_column(primary_key=True)
    label_id: Mapped[int] = mapped_column(ForeignKey("rq_etiquetas.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="IMPRESION")  # IMPRESION, REIMPRESION, PDF
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="SOLICITADA")
    user_name: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RqPending(Base):
    __tablename__ = "rq_pendientes"
    id: Mapped[int] = mapped_column(primary_key=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    rq_line_id: Mapped[int] = mapped_column(ForeignKey("rq_detalle.id"), index=True)
    code: Mapped[str] = mapped_column(String(40), index=True)  # RQ-000125-P01
    kind: Mapped[str] = mapped_column(String(20), default="NO_PREPARADO")  # NO_PREPARADO, NO_ENTREGADO
    origin_picking_id: Mapped[int | None] = mapped_column(ForeignKey("rq_picking.id"), nullable=True)
    qty: Mapped[float] = mapped_column(Float, default=0)
    attended_qty: Mapped[float] = mapped_column(Float, default=0)
    annulled_qty: Mapped[float] = mapped_column(Float, default=0)
    reason_code: Mapped[str] = mapped_column(String(20), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="ABIERTO", index=True)  # ABIERTO, EN_PREPARACION, ATENDIDO, ANULADO
    responsible: Mapped[str] = mapped_column(String(120), default="")
    estimated_date: Mapped[str] = mapped_column(String(20), default="")
    annul_reason: Mapped[str] = mapped_column(Text, default="")
    annulled_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RqIncident(Base):
    __tablename__ = "rq_incidencias"
    id: Mapped[int] = mapped_column(primary_key=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    rq_line_id: Mapped[int | None] = mapped_column(ForeignKey("rq_detalle.id"), nullable=True)
    stage: Mapped[str] = mapped_column(String(20), default="PICKING")
    operation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    code: Mapped[str] = mapped_column(String(10), index=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouses.id"), nullable=True)
    user_name: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(20), default="ABIERTA")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RqEvidence(Base):
    __tablename__ = "rq_evidencias"
    id: Mapped[int] = mapped_column(primary_key=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    stage: Mapped[str] = mapped_column(String(20), default="PICKING")  # PICKING, INCIDENCIA, PACKING, ETIQUETADO, DESPACHO, RECEPCION
    operation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rq_line_id: Mapped[int | None] = mapped_column(ForeignKey("rq_detalle.id"), nullable=True)
    package_id: Mapped[int | None] = mapped_column(ForeignKey("rq_bultos.id"), nullable=True)
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("rq_incidencias.id"), nullable=True)
    filename: Mapped[str] = mapped_column(String(255), default="")
    stored_path: Mapped[str] = mapped_column(String(500), default="")
    mime: Mapped[str] = mapped_column(String(100), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    description: Mapped[str] = mapped_column(Text, default="")
    user_name: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RqSchedule(Base):
    __tablename__ = "rq_programacion"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="PROGRAMADO", index=True)  # PROGRAMADO, EN_RUTA, ENTREGADO, ANULADO
    scheduled_departure: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    estimated_delivery: Mapped[str] = mapped_column(String(20), default="")
    modality: Mapped[str] = mapped_column(String(30), default="PROPIO")
    vehicle: Mapped[str] = mapped_column(String(40), default="")
    driver: Mapped[str] = mapped_column(String(120), default="")
    carrier: Mapped[str] = mapped_column(String(160), default="")
    observations: Mapped[str] = mapped_column(Text, default="")
    history_json: Mapped[str] = mapped_column(Text, default="[]")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    departed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    departed_by: Mapped[str] = mapped_column(String(120), default="")
    partial_departure_reason: Mapped[str] = mapped_column(Text, default="")


class RqScheduleItem(Base):
    __tablename__ = "rq_programacion_detalle"
    __table_args__ = (UniqueConstraint("schedule_id", "packing_id", name="uq_rq_prog_packing"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey("rq_programacion.id"), index=True)
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    packing_id: Mapped[int] = mapped_column(ForeignKey("rq_packing.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="PROGRAMADO")  # PROGRAMADO, EN_RUTA, ENTREGADO, OBSERVADO, RETIRADO
    # Cantidades por línea que salieron en este despacho: {rq_line_id: cantidad}.
    dispatched_json: Mapped[str] = mapped_column(Text, default="{}")
    dispatched_packages: Mapped[int] = mapped_column(Integer, default=0)


class RqDelivery(Base):
    __tablename__ = "rq_entregas"
    __table_args__ = (UniqueConstraint("schedule_item_id", name="uq_rq_entrega_item"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_item_id: Mapped[int] = mapped_column(ForeignKey("rq_programacion_detalle.id"))
    rq_id: Mapped[int] = mapped_column(ForeignKey("rq_cabecera.id"), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    receiver: Mapped[str] = mapped_column(String(120), default="")
    packages_received: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="CONFORME")  # CONFORME, OBSERVADA
    observations: Mapped[str] = mapped_column(Text, default="")
    user_name: Mapped[str] = mapped_column(String(120), default="")


class RqDeliveryLine(Base):
    __tablename__ = "rq_entregas_detalle"
    id: Mapped[int] = mapped_column(primary_key=True)
    delivery_id: Mapped[int] = mapped_column(ForeignKey("rq_entregas.id"), index=True)
    rq_line_id: Mapped[int] = mapped_column(ForeignKey("rq_detalle.id"))
    dispatched_qty: Mapped[float] = mapped_column(Float, default=0)
    received_qty: Mapped[float] = mapped_column(Float, default=0)


class RqEvent(Base):
    """Bitácora única: eventos de tiempo, transiciones de estado y correcciones auditadas."""
    __tablename__ = "rq_tiempos"
    id: Mapped[int] = mapped_column(primary_key=True)
    rq_id: Mapped[int | None] = mapped_column(ForeignKey("rq_cabecera.id"), nullable=True, index=True)
    entity: Mapped[str] = mapped_column(String(20), default="RQ")
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    event: Mapped[str] = mapped_column(String(40), index=True)
    from_status: Mapped[str] = mapped_column(String(30), default="")
    to_status: Mapped[str] = mapped_column(String(30), default="")
    details: Mapped[str] = mapped_column(Text, default="")
    user_name: Mapped[str] = mapped_column(String(120), default="")
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class RqPause(Base):
    __tablename__ = "rq_pausas"
    id: Mapped[int] = mapped_column(primary_key=True)
    stage: Mapped[str] = mapped_column(String(10))  # PICKING, PACKING
    operation_id: Mapped[int] = mapped_column(Integer, index=True)
    reason: Mapped[str] = mapped_column(String(60), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    user_name: Mapped[str] = mapped_column(String(120), default="")


class RqSetting(Base):
    __tablename__ = "rq_configuracion_sla"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, default="null")
    updated_by: Mapped[str] = mapped_column(String(120), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RqAlert(Base):
    __tablename__ = "rq_alertas"
    id: Mapped[int] = mapped_column(primary_key=True)
    alert_key: Mapped[str] = mapped_column(String(120), unique=True, index=True)  # evita repetir la misma alerta
    kind: Mapped[str] = mapped_column(String(40))
    severity: Mapped[str] = mapped_column(String(10), default="MEDIA")
    rq_id: Mapped[int | None] = mapped_column(ForeignKey("rq_cabecera.id"), nullable=True)
    entity: Mapped[str] = mapped_column(String(120), default="")
    message: Mapped[str] = mapped_column(Text, default="")
    responsible: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(20), default="ABIERTA")  # ABIERTA, ATENDIDA, RESUELTA
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str] = mapped_column(String(120), default="")
