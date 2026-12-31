from datetime import date, datetime, timezone
from sqlalchemy import String, Integer, Float, Boolean, Date, DateTime, ForeignKey, Text, LargeBinary
from sqlalchemy.dialects.mysql import MEDIUMBLOB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .database import Base

def utcnow():
    return datetime.now(timezone.utc)

class Warehouse(Base):
    __tablename__ = "warehouses"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    active: Mapped[int] = mapped_column(Integer, default=1)
    subwarehouses: Mapped[list["Subwarehouse"]] = relationship(back_populates="warehouse", cascade="all, delete-orphan")

class Subwarehouse(Base):
    __tablename__ = "subwarehouses"
    id: Mapped[int] = mapped_column(primary_key=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"))
    code: Mapped[str] = mapped_column(String(30))
    name: Mapped[str] = mapped_column(String(120))
    active: Mapped[int] = mapped_column(Integer, default=1)
    warehouse: Mapped["Warehouse"] = relationship(back_populates="subwarehouses")

class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(60), unique=True, index=True)
    family: Mapped[str] = mapped_column(String(100), default="")
    description: Mapped[str] = mapped_column(Text)
    unit: Mapped[str] = mapped_column(String(20), default="UND")
    unit_cost: Mapped[float] = mapped_column(Float, default=0)
    active: Mapped[int] = mapped_column(Integer, default=1)
    brand: Mapped[str] = mapped_column(String(100), default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    serial: Mapped[str] = mapped_column(String(100), default="")
    category: Mapped[str] = mapped_column(String(100), default="")
    alternate_code: Mapped[str] = mapped_column(String(100), default="")
    currency: Mapped[str] = mapped_column(String(10), default="PEN")
    observations: Mapped[str] = mapped_column(Text, default="")
    # Línea corregida con «Cambiar línea» en un inventario: prevalece sobre la que traigan las cargas de Excel.
    family_override: Mapped[str | None] = mapped_column(String(100), nullable=True)

class ProductFamily(Base):
    """Línea creada en Data Maestras. Las demás existen por los SKU que las llevan (`Product.family`)."""
    __tablename__ = "product_families"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProductFamilyChange(Base):
    """Historial de cambios de línea: qué SKU, de qué línea a cuál, por qué, quién y desde dónde."""
    __tablename__ = "product_family_changes"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    description: Mapped[str] = mapped_column(String(250), default="")
    from_family: Mapped[str] = mapped_column(String(100), default="")
    to_family: Mapped[str] = mapped_column(String(100), default="")
    reason: Mapped[str] = mapped_column(String(300), default="")
    origin: Mapped[str] = mapped_column(String(60), default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ProductPhoto(Base):
    __tablename__ = "product_photos"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    # Clave del archivo en el almacenamiento de fotos (app/file_storage.py); la foto ya no vive en la base.
    stored_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Columna heredada: las fotos antiguas guardaban aquí sus bytes. Las nuevas la dejan vacía (b"", válido
    # también en bases donde la columna sigue siendo NOT NULL) y `python -m app.migrate_product_photos` mueve
    # las antiguas a archivos. Diferida: no se carga salvo que se pida.
    image: Mapped[bytes | None] = mapped_column(LargeBinary().with_variant(MEDIUMBLOB, "mysql"), nullable=True,
                                                default=b"", deferred=True)
    note: Mapped[str] = mapped_column(Text, default="")
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Audit(Base):
    __tablename__ = "audits"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"))
    subwarehouse_id: Mapped[int | None] = mapped_column(ForeignKey("subwarehouses.id"), nullable=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    status: Mapped[str] = mapped_column(String(30), default="EN_PROCESO")
    responsible: Mapped[str] = mapped_column(String(120), default="Pendiente de asignación")
    audit_type: Mapped[str] = mapped_column(String(20), default="GENERAL")
    observations: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    snapshot_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_valuation_json: Mapped[str] = mapped_column(Text, default="")
    # Anulación: la toma se conserva para trazabilidad, pero deja de contar en indicadores y reportes.
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_by: Mapped[str] = mapped_column(String(120), default="")
    cancel_reason: Mapped[str] = mapped_column(Text, default="")
    # Toma de una línea (familia) dentro de un plan de inventario parcial. Sin clave foránea declarada
    # para no crear un ciclo con inventory_plan_lines.audit_id.
    plan_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    plan_line_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # Gestor asignado a la toma de una línea del plan: solo él (o un administrador) puede modificarla.
    assigned_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Segundo conteo (verificación cruzada de las diferencias antes de conciliar): "" sin realizar, ABIERTO o CERRADO.
    second_count_status: Mapped[str] = mapped_column(String(10), default="")
    second_count_by: Mapped[str] = mapped_column(String(120), default="")
    second_count_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lines: Mapped[list["AuditLine"]] = relationship(back_populates="audit", cascade="all, delete-orphan")

class AuditLine(Base):
    __tablename__ = "audit_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    audit_id: Mapped[int] = mapped_column(ForeignKey("audits.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    system_qty: Mapped[float] = mapped_column(Float, default=0)
    snapshot_code: Mapped[str] = mapped_column(String(60), default="")
    snapshot_description: Mapped[str] = mapped_column(Text, default="")
    snapshot_family: Mapped[str] = mapped_column(String(100), default="")
    snapshot_unit: Mapped[str] = mapped_column(String(20), default="UND")
    snapshot_unit_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    snapshot_currency: Mapped[str] = mapped_column(String(10), default="PEN")
    physical_qty: Mapped[float | None] = mapped_column(Float, nullable=True)
    count_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    location_code: Mapped[str] = mapped_column(String(80), default="")
    lot: Mapped[str] = mapped_column(String(80), default="")
    aisle: Mapped[str] = mapped_column(String(80), default="")
    shelf: Mapped[str] = mapped_column(String(80), default="")
    reason: Mapped[str] = mapped_column(String(80), default="")
    condition: Mapped[str] = mapped_column(String(30), default="NORMAL")
    notes: Mapped[str] = mapped_column(Text, default="")
    # Etiquetas impresas durante la toma para el producto y el motivo (SIN_ETIQUETA, DETERIORADA, DATOS_INCORRECTOS).
    labels_printed: Mapped[int] = mapped_column(Integer, default=0)
    label_reason: Mapped[str] = mapped_column(String(30), default="")
    # Segundo conteo: `first_count_qty` tiene valor solo en los productos que entraron por tener diferencia.
    first_count_qty: Mapped[float | None] = mapped_column(Float, nullable=True)
    second_count_qty: Mapped[float | None] = mapped_column(Float, nullable=True)
    second_count_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    audit: Mapped["Audit"] = relationship(back_populates="lines")

class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    audit_id: Mapped[int] = mapped_column(ForeignKey("audits.id"), index=True)
    audit_line_id: Mapped[int | None] = mapped_column(ForeignKey("audit_lines.id"), nullable=True, index=True)
    actor: Mapped[str] = mapped_column(String(120), default="")
    action: Mapped[str] = mapped_column(String(60))
    details: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StockImport(Base):
    __tablename__ = "stock_imports"
    id: Mapped[int] = mapped_column(primary_key=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    subwarehouse_id: Mapped[int | None] = mapped_column(ForeignKey("subwarehouses.id"), nullable=True, index=True)
    import_name: Mapped[str] = mapped_column(String(150), default="")
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # NULL identifies a legacy version whose location has yet to be managed explicitly.
    is_current: Mapped[bool | None] = mapped_column(Boolean)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[str | None] = mapped_column(String(40))
    lines: Mapped[list["StockLine"]] = relationship(back_populates="stock_import", cascade="all, delete-orphan")

class StockLine(Base):
    __tablename__ = "stock_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    stock_import_id: Mapped[int] = mapped_column(ForeignKey("stock_imports.id"), index=True)
    code: Mapped[str] = mapped_column(String(60), index=True)
    family: Mapped[str] = mapped_column(String(100), default="")
    description: Mapped[str] = mapped_column(Text)
    unit: Mapped[str] = mapped_column(String(20), default="UND")
    quantity: Mapped[float] = mapped_column(Float, default=0)
    currency: Mapped[str] = mapped_column(String(10), default="PEN")
    unit_cost: Mapped[float] = mapped_column(Float, default=0)
    location_code: Mapped[str] = mapped_column(String(80), default="")
    lot: Mapped[str] = mapped_column(String(80), default="")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stock_import: Mapped["StockImport"] = relationship(back_populates="lines")


class WarehouseEvaluation(Base):
    __tablename__ = "warehouse_evaluations"
    id: Mapped[int] = mapped_column(primary_key=True)
    audit_id: Mapped[int | None] = mapped_column(ForeignKey("audits.id"), nullable=True, index=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    subwarehouse_id: Mapped[int | None] = mapped_column(ForeignKey("subwarehouses.id"), nullable=True)
    period: Mapped[str] = mapped_column(String(7), index=True)
    auditor: Mapped[str] = mapped_column(String(120), default="")
    scores_json: Mapped[str] = mapped_column(Text, default="[]")
    observations: Mapped[str] = mapped_column(Text, default="")
    score_percent: Mapped[float] = mapped_column(Float, default=0)
    status: Mapped[str] = mapped_column(String(30), default="REGISTRADA")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Evaluación única de un plan de inventario parcial (se registra después de cerrar el plan).
    plan_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_by: Mapped[str | None] = mapped_column(String(120), default="", nullable=True)


class EvaluationTemplate(Base):
    """Versión de la lista de criterios de evaluación; rige la más reciente."""
    __tablename__ = "evaluation_templates"
    id: Mapped[int] = mapped_column(primary_key=True)
    groups_json: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuditFinding(Base):
    __tablename__ = "audit_findings"
    id: Mapped[int] = mapped_column(primary_key=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    audit_id: Mapped[int | None] = mapped_column(ForeignKey("audits.id"), nullable=True)
    evaluation_id: Mapped[int | None] = mapped_column(ForeignKey("warehouse_evaluations.id"), nullable=True)
    period: Mapped[str] = mapped_column(String(7), default="")
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    severity: Mapped[str] = mapped_column(String(30), default="MEDIA")
    status: Mapped[str] = mapped_column(String(30), default="ABIERTO")
    owner: Mapped[str] = mapped_column(String(120), default="")
    due_date: Mapped[str] = mapped_column(String(20), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class AuditActionPlan(Base):
    __tablename__ = "audit_action_plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    finding_id: Mapped[int] = mapped_column(ForeignKey("audit_findings.id"), index=True)
    action: Mapped[str] = mapped_column(Text)
    owner: Mapped[str] = mapped_column(String(120), default="")
    due_date: Mapped[str] = mapped_column(String(20), default="")
    status: Mapped[str] = mapped_column(String(30), default="PENDIENTE")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class AuditEvidence(Base):
    __tablename__ = "audit_evidence"
    id: Mapped[int] = mapped_column(primary_key=True)
    finding_id: Mapped[int | None] = mapped_column(ForeignKey("audit_findings.id"), nullable=True, index=True)
    audit_id: Mapped[int | None] = mapped_column(ForeignKey("audits.id"), nullable=True, index=True)
    audit_line_id: Mapped[int | None] = mapped_column(ForeignKey("audit_lines.id"), nullable=True, index=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    stored_path: Mapped[str] = mapped_column(String(500))
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(120))
    job_title: Mapped[str] = mapped_column(String(80), default="")
    role: Mapped[str] = mapped_column(String(20), default="USUARIO")
    password_hash: Mapped[str] = mapped_column(String(255))
    permissions_json: Mapped[str] = mapped_column(Text, default="[]")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserSession(Base):
    __tablename__ = "user_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    user_agent: Mapped[str] = mapped_column(String(255), default="")


class InventoryPlan(Base):
    """Inventario parcial de una ubicación, contado línea por línea (familia) en el orden sugerido.

    Hasta `max_parallel` líneas pueden estar en conteo a la vez, cada una con su propio gestor.

    Modalidades de plazo: MES (mes calendario), DIAS (inicio + N días), RANGO (inicio y fin) y
    CICLICO (inicio + duración del ciclo; al cerrar se crea el siguiente ciclo de la misma serie)."""
    __tablename__ = "inventory_plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), index=True)
    subwarehouse_id: Mapped[int | None] = mapped_column(ForeignKey("subwarehouses.id"), nullable=True)
    modality: Mapped[str] = mapped_column(String(10), default="MES")
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    cycle_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_idle_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    series_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    cycle_number: Mapped[int] = mapped_column(Integer, default=1)
    # TODAS: todas las familias con stock (las nuevas se agregan al final). SELECCION: solo las líneas elegidas.
    scope: Mapped[str] = mapped_column(String(10), default="TODAS")
    # Líneas que pueden contarse a la vez, cada una con un gestor distinto. 1 = una por una.
    max_parallel: Mapped[int] = mapped_column(Integer, default=1)
    responsible: Mapped[str] = mapped_column(String(120), default="")
    observations: Mapped[str] = mapped_column(Text, default="")
    # ABIERTO -> EVALUACION (por cerrar) -> CERRADO | CERRADO_PARCIAL; ANULADO en cualquier momento (administrador).
    status: Mapped[str] = mapped_column(String(20), default="ABIERTO", index=True)
    close_reason: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_by: Mapped[str] = mapped_column(String(120), default="")
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_by: Mapped[str] = mapped_column(String(120), default="")
    cancel_reason: Mapped[str] = mapped_column(Text, default="")


class InventoryPlanLine(Base):
    """Una familia del plan. Se cuenta con una toma propia, asignada a un gestor."""
    __tablename__ = "inventory_plan_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("inventory_plans.id"), index=True)
    family: Mapped[str] = mapped_column(String(100))
    position: Mapped[int] = mapped_column(Integer, default=0)
    # PLAN (universo inicial), AGREGADA (familia nueva durante el plan), ARRASTRE (pendiente del ciclo anterior).
    origin: Mapped[str] = mapped_column(String(10), default="PLAN")
    sku_count: Mapped[int] = mapped_column(Integer, default=0)
    values_json: Mapped[str] = mapped_column(Text, default="{}")
    # PENDIENTE -> EN_CONTEO -> CERRADA; INCONCLUSA (venció a medio contar), NO_CONTADA (el plan cerró sin
    # llegar a ella) y SIN_STOCK (la familia ya no tenía SKU con stock al llegar su turno).
    status: Mapped[str] = mapped_column(String(12), default="PENDIENTE", index=True)
    postponed: Mapped[bool] = mapped_column(Boolean, default=False)
    postpone_reason: Mapped[str] = mapped_column(Text, default="")
    recount: Mapped[bool] = mapped_column(Boolean, default=False)
    recount_reason: Mapped[str] = mapped_column(Text, default="")
    audit_id: Mapped[int | None] = mapped_column(ForeignKey("audits.id"), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    counted: Mapped[int] = mapped_column(Integer, default=0)
    exact: Mapped[int] = mapped_column(Integer, default=0)


class CarriedCount(Base):
    """Conteo de un SKU que pasó a una línea pendiente del plan: se registra en la toma de esa línea al iniciarla."""
    __tablename__ = "inventory_carried_counts"
    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("inventory_plans.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    physical_qty: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str] = mapped_column(String(80), default="")
    condition: Mapped[str] = mapped_column(String(30), default="NORMAL")
    notes: Mapped[str] = mapped_column(Text, default="")
    location_code: Mapped[str] = mapped_column(String(80), default="")
    lot: Mapped[str] = mapped_column(String(80), default="")
    counted_by: Mapped[str] = mapped_column(String(120), default="")
    source: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InventoryPlanLog(Base):
    """Trazabilidad del plan: creación, inicio y cierre de líneas, posposiciones, reconteos, vencimiento y cierre."""
    __tablename__ = "inventory_plan_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("inventory_plans.id"), index=True)
    plan_line_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor: Mapped[str] = mapped_column(String(120), default="")
    action: Mapped[str] = mapped_column(String(40))
    details: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
