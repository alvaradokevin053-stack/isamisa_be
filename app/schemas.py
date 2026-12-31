from pydantic import BaseModel, Field, ConfigDict, field_serializer, field_validator
from typing import Literal, Optional
from datetime import datetime, timezone

class WarehouseIn(BaseModel):
    code: str = Field(default="", max_length=30)
    name: str = Field(min_length=1, max_length=120)

class WarehouseOut(WarehouseIn):
    id: int
    active: int
    model_config = ConfigDict(from_attributes=True)

class SubwarehouseIn(BaseModel):
    warehouse_id: int
    code: str = ""
    name: str

class SubwarehouseOut(SubwarehouseIn):
    id: int
    active: int
    model_config = ConfigDict(from_attributes=True)

class ProductIn(BaseModel):
    code: str = Field(min_length=1, max_length=60)
    family: str = ""
    description: str = Field(min_length=1, max_length=250)
    unit: str = "UND"
    unit_cost: float = Field(default=0, allow_inf_nan=False)
    brand: str = ""
    model: str = ""
    serial: str = ""
    category: str = ""
    alternate_code: str = ""
    currency: str = "PEN"
    observations: str = ""

class ProductOut(ProductIn):
    id: int
    active: int
    model_config = ConfigDict(from_attributes=True)


class ProductPage(BaseModel):
    total: int
    rows: list[ProductOut]


class AuditProductIn(BaseModel):
    code: str = Field(min_length=1, max_length=60)
    description: str = Field(min_length=1, max_length=250)
    family: str = Field(default="", max_length=100)
    unit: str = Field(default="UND", min_length=1, max_length=20)
    unit_cost: float | None = Field(default=None, allow_inf_nan=False)
    currency: Literal["PEN", "USD", "EUR"] = "PEN"
    # Conteo opcional registrado junto con el producto encontrado físicamente.
    physical_qty: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    location_code: str = Field(default="", max_length=80)
    lot: str = Field(default="", max_length=80)
    notes: str = Field(default="", max_length=2000)

    @field_validator("code", "description", "family", "unit", mode="before")
    @classmethod
    def strip_text(cls, value):
        return value.strip() if isinstance(value, str) else value


class StockLineIn(BaseModel):
    product_id: int = Field(gt=0)
    unit: str = Field(min_length=1, max_length=20)
    quantity: float = Field(allow_inf_nan=False)
    unit_cost: float = Field(allow_inf_nan=False)
    currency: Literal["PEN", "USD", "EUR"]
    location: str = Field(default="", max_length=80)
    lot: str = Field(default="", max_length=80)


class StockBaseDeletionIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)
    current_ids: list[int] | None = Field(default=None, max_length=500)

class AuditIn(BaseModel):
    number: str = ""
    warehouse_id: int
    subwarehouse_id: Optional[int] = None
    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    responsible: str = "Pendiente de asignación"
    audit_type: str = Field(default="GENERAL", pattern=r"^(GENERAL|PARCIAL|SELECTIVA)$")
    observations: str = ""

class AuditOut(BaseModel):
    id: int
    number: str
    warehouse_id: int
    subwarehouse_id: Optional[int]
    period: str
    status: str
    responsible: str
    audit_type: str = "GENERAL"
    observations: str = ""
    created_at: datetime
    snapshot_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    # Las tomas anteriores a la anulación tienen estos campos vacíos (NULL) en la base.
    cancelled_by: Optional[str] = None
    cancel_reason: Optional[str] = None
    # Toma de una línea de un plan de inventario parcial.
    plan_id: Optional[int] = None
    plan_line_id: Optional[int] = None
    # Gestor de la toma de una línea del plan; las demás tomas no tienen gestor asignado.
    assigned_user_id: Optional[int] = None
    second_count_status: Optional[str] = None
    model_config = ConfigDict(from_attributes=True)

    @field_serializer("created_at", "snapshot_at", "closed_at", "cancelled_at")
    def _utc(self, value: Optional[datetime]):
        # SQLite y MySQL devuelven la fecha sin zona, pero se guardó en UTC: se marca para que el navegador la convierta.
        if value is None:
            return None
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()

class AuditCancelIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)

class AuditLineIn(BaseModel):
    product_id: int
    system_qty: Optional[float] = Field(default=None, ge=0)
    physical_qty: Optional[float] = Field(default=None, ge=0)
    location_code: str = Field(default="", max_length=80)
    lot: str = Field(default="", max_length=80)
    aisle: str = Field(default="", max_length=80)
    shelf: str = Field(default="", max_length=80)
    reason: str = ""
    notes: str = ""

class AuditLineOut(AuditLineIn):
    id: int
    audit_id: int
    system_qty: float
    count_confirmed: bool = False
    difference: Optional[float] = None
    snapshot_code: str = ""
    snapshot_description: str = ""
    snapshot_family: str = ""
    snapshot_unit: str = "UND"
    snapshot_unit_cost: Optional[float] = None
    snapshot_currency: str = "PEN"
    condition: str = "NORMAL"
    eri: Optional[float] = None
    labels_printed: int = 0
    label_reason: str = ""
    # Segundo conteo: cantidad del primero y del segundo, solo en los productos que se verificaron.
    first_count_qty: Optional[float] = None
    second_count_qty: Optional[float] = None
    second_count_notes: Optional[str] = None
    model_config = ConfigDict(from_attributes=True)

    @field_validator("labels_printed", mode="before")
    @classmethod
    def _labels(cls, value):
        return value or 0

    @field_validator("label_reason", mode="before")
    @classmethod
    def _label_reason(cls, value):
        return value or ""


class AuditLabelItem(BaseModel):
    line_id: int
    copies: int = Field(ge=1, le=999)
    reason: Literal["SIN_ETIQUETA", "DETERIORADA", "DATOS_INCORRECTOS"] = "SIN_ETIQUETA"
    # Ubicación impresa en la etiqueta, tomada del campo Ubicación del producto. Sin ella la etiqueta lleva
    # el código del almacén y la línea conserva su ubicación.
    location_code: Optional[str] = Field(default=None, max_length=80)


class AuditLineFamilyChange(BaseModel):
    """Cambio de línea (familia) de un SKU mal clasificado durante el conteo."""
    family: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=300)
    # La línea no existe todavía: se registra con este SKU.
    new_line: bool = False
    # Conteo escrito en la toma, aunque no se haya guardado: va con el SKU a la otra línea. Lo que no se envía no cambia.
    physical_qty: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    count_reason: Optional[str] = Field(default=None, max_length=80)
    condition: Optional[Literal["NORMAL", "FALLADO"]] = None
    notes: Optional[str] = Field(default=None, max_length=2000)
    location_code: Optional[str] = Field(default=None, max_length=80)
    lot: Optional[str] = Field(default=None, max_length=80)


class AuditBringIn(BaseModel):
    """SKU de otra línea que se trae a la línea que se está contando."""
    product_id: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=300)
    # Conteo definitivo tras contrastarlo; lo que no se envía conserva lo registrado en la otra línea.
    physical_qty: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    location_code: Optional[str] = Field(default=None, max_length=80)
    lot: Optional[str] = Field(default=None, max_length=80)
    notes: Optional[str] = Field(default=None, max_length=2000)
    # Situación mostrada al confirmar; si cambió, se pide confirmar de nuevo.
    kind: Optional[Literal["CONTEO", "PENDIENTE", "CONTADA", "LIBRE"]] = None


class AuditLabelBatch(BaseModel):
    items: list[AuditLabelItem] = Field(min_length=1, max_length=500)

class AuditLineUpdate(BaseModel):
    physical_qty: float = Field(ge=0)
    reason: str = ""
    condition: str = Field(default="NORMAL", pattern=r"^(NORMAL|FALLADO)$")
    notes: str = ""
    location_code: Optional[str] = Field(default=None, max_length=80)
    lot: Optional[str] = Field(default=None, max_length=80)
    aisle: Optional[str] = Field(default=None, max_length=80)
    shelf: Optional[str] = Field(default=None, max_length=80)
    count_confirmed: Optional[bool] = None

class AuditLineReconciliationUpdate(BaseModel):
    reason: str = Field(default="", max_length=80)
    condition: str = Field(default="NORMAL", pattern=r"^(NORMAL|FALLADO)$")
    notes: str = ""
    physical_qty: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    lot: Optional[str] = Field(default=None, max_length=80)

class AuditCountItem(BaseModel):
    line_id: int
    physical_qty: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    reason: str = ""
    condition: str = Field(default="NORMAL", pattern=r"^(NORMAL|FALLADO)$")
    notes: str = ""
    location_code: Optional[str] = Field(default=None, max_length=80)
    lot: Optional[str] = Field(default=None, max_length=80)
    aisle: Optional[str] = Field(default=None, max_length=80)
    shelf: Optional[str] = Field(default=None, max_length=80)
    count_confirmed: Optional[bool] = None

class AuditCountBatch(BaseModel):
    lines: list[AuditCountItem] = Field(default_factory=list)


class SecondCountItem(BaseModel):
    line_id: int
    quantity: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    notes: str = Field(default="", max_length=500)


class SecondCountBatch(BaseModel):
    lines: list[SecondCountItem] = Field(default_factory=list)


class AuditFindingIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    warehouse_id: int
    audit_id: Optional[int] = None
    evaluation_id: Optional[int] = None
    period: str = Field(default="", max_length=7)
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    severity: str = Field(default="MEDIA", min_length=1, max_length=30)
    status: str = Field(default="ABIERTO", min_length=1, max_length=30)
    owner: str = Field(default="", max_length=120)
    due_date: str = Field(default="", max_length=20)


class AuditFindingUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = None
    severity: Optional[str] = Field(default=None, min_length=1, max_length=30)
    status: Optional[str] = Field(default=None, min_length=1, max_length=30)
    owner: Optional[str] = Field(default=None, max_length=120)
    due_date: Optional[str] = Field(default=None, max_length=20)


class AuditActionPlanIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    finding_id: int
    action: str = Field(min_length=1)
    owner: str = Field(default="", max_length=120)
    due_date: str = Field(default="", max_length=20)
    notes: str = ""


class AuditActionPlanUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    status: Optional[str] = Field(default=None, min_length=1, max_length=30)
    progress: Optional[int] = Field(default=None, ge=0, le=100)
    owner: Optional[str] = Field(default=None, max_length=120)
    due_date: Optional[str] = Field(default=None, max_length=20)
    notes: Optional[str] = None


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=128)


class PasswordChangeIn(BaseModel):
    current_password: str = Field(default="", max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class UserCreateIn(BaseModel):
    username: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9._-]+$")
    display_name: str = Field(min_length=1, max_length=120)
    job_title: str = Field(default="", max_length=80)
    role: str = Field(default="USUARIO", pattern=r"^(ADMIN|SUPERVISOR|USUARIO)$")
    password: str = Field(min_length=8, max_length=128)
    permissions: list[str] = Field(default_factory=list)


class UserUpdateIn(BaseModel):
    display_name: str = Field(min_length=1, max_length=120)
    job_title: str = Field(default="", max_length=80)
    role: str = Field(pattern=r"^(ADMIN|SUPERVISOR|USUARIO)$")
    active: bool
    permissions: list[str] = Field(default_factory=list)


class ProfileUpdateIn(BaseModel):
    display_name: str = Field(min_length=1, max_length=120)
    job_title: str = Field(default="", max_length=80)


class AdminPasswordResetIn(BaseModel):
    new_password: str = Field(min_length=8, max_length=128)
