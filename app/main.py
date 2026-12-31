from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import select, func, delete, update, case, and_, or_, inspect
from sqlalchemy.exc import DBAPIError, IntegrityError
from io import BytesIO
from collections import Counter, defaultdict
from pathlib import Path, PureWindowsPath
from datetime import date, datetime, time, timedelta, timezone
import math
import json
import re
import uuid
import secrets
from openpyxl import load_workbook
from .config import settings
from .database import Base, engine, get_db, SessionLocal
from .file_storage import product_photo_storage
from .dashboard import ANNULLED, router as dashboard_router, record_initial_count
from . import models, schemas, rq_models, mrp_core, mrp_models  # noqa: F401  (rq_models registra las tablas del módulo RQ)
from .rq import router as rq_router
from . import evaluations, families, plans, sku_transfer
from .families import valid_new_family
from .plans import router as plans_router
from .plan_report import router as plan_report_router
from .mrp_requests import router as mrp_requests_router
from .mrp_stock import router as mrp_stock_router
from .mrp_supply import router as mrp_supply_router
from .mrp_analytics import router as mrp_analytics_router
from .rq_dashboard import router as rq_dashboard_router
from .rq_panel import router as rq_panel_router
from .security import MODULES, hash_password, hash_session_token, serialize_permissions, verify_password
from .sku_transfer import automatic_reason, has_stock
from .stock import available_stock_lines, current_stock_base, current_stock_data, load_products, merge_with_master, system_family, router as stock_router, warehouse_stock_summary


def ensure_compatibility_columns(table, definitions):
    columns = {column["name"] for column in inspect(engine).get_columns(table)}
    for name, definition in definitions.items():
        if name not in columns:
            try:
                with engine.begin() as conn:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            except DBAPIError:
                # Another API instance may have added the column during startup.
                if not any(column["name"] == name for column in inspect(engine).get_columns(table)):
                    raise


def ensure_user_deletion_column():
    ensure_compatibility_columns("users", {"deleted_at": "DATETIME"})


def ensure_account_activity_columns():
    # Último ingreso de cada cuenta y navegador de cada sesión, para Configuración.
    ensure_compatibility_columns("users", {"last_login_at": "DATETIME"})
    ensure_compatibility_columns("user_sessions", {"user_agent": "VARCHAR(255) DEFAULT ''"})



def ensure_audit_label_columns():
    # Etiquetas impresas durante la toma para productos sin etiqueta o con etiqueta dañada.
    ensure_compatibility_columns("audit_lines", {
        "labels_printed": "INTEGER NOT NULL DEFAULT 0", "label_reason": "VARCHAR(30) DEFAULT ''",
    })


def ensure_audit_cancellation_columns():
    # Motivo, responsable y fecha de la anulación de una toma creada por error.
    ensure_compatibility_columns("audits", {
        "cancelled_at": "DATETIME", "cancelled_by": "VARCHAR(120) DEFAULT ''", "cancel_reason": "TEXT",
    })

def ensure_inventory_plan_columns():
    # Tomas por línea de un plan de inventario parcial y la evaluación única del plan.
    ensure_compatibility_columns("audits", {"plan_id": "INTEGER", "plan_line_id": "INTEGER", "assigned_user_id": "INTEGER"})
    ensure_compatibility_columns("warehouse_evaluations", {"plan_id": "INTEGER", "updated_at": "DATETIME",
                                                           "completed_at": "DATETIME", "completed_by": "VARCHAR(120) DEFAULT ''"})
    ensure_compatibility_columns("inventory_plans", {"scope": "VARCHAR(10) NOT NULL DEFAULT 'TODAS'",
                                                     "max_parallel": "INTEGER NOT NULL DEFAULT 1"})


LINE_CHANGE = re.compile(r"^(?P<code>.+?): línea .*? → (?P<family>.+?)(?: \(línea nueva\))?\. Motivo: ")


def restore_family_overrides(db: Session) -> int:
    """Reconoce los cambios de línea hechos antes de guardar `family_override`, desde la trazabilidad de las tomas.

    Solo completa los productos que no lo tienen, así que puede ejecutarse en cada arranque.
    """
    latest = {}
    for details in db.scalars(select(models.AuditLog.details).where(
            models.AuditLog.action == "CAMBIAR_LINEA").order_by(models.AuditLog.id)):
        match = LINE_CHANGE.match(details or "")
        if match:
            latest[match["code"]] = match["family"]
    if not latest:
        return 0
    products = db.scalars(select(models.Product).where(models.Product.code.in_(list(latest)),
                                                       models.Product.family_override.is_(None))).all()
    restored = 0
    for product in products:
        family = latest.get(product.code)
        if family:
            product.family_override = family
            restored += 1
    db.commit()
    return restored


def retire_evaluation_stage(db: Session) -> int:
    """La evaluación dejó de ser una etapa de la toma: las que esperaban en ella continúan en conciliación."""
    waiting = db.scalars(select(models.Audit).where(models.Audit.status == "EVALUACION")).all()
    for audit in waiting:
        audit.status = "CONCILIACION"
        db.add(models.AuditLog(audit_id=audit.id, actor="SISTEMA", action="ETAPA_ACTUALIZADA",
            details="La evaluación de almacenes ahora se realiza con el inventario cerrado; la toma continúa en conciliación"))
    db.commit()
    return len(waiting)


Base.metadata.create_all(bind=engine)
ensure_compatibility_columns("products", {"family_override": "VARCHAR(100)"})
ensure_inventory_plan_columns()
ensure_user_deletion_column()
ensure_account_activity_columns()
ensure_audit_cancellation_columns()
ensure_audit_label_columns()
ensure_compatibility_columns("audits", {
    "second_count_status": "VARCHAR(10) DEFAULT ''", "second_count_by": "VARCHAR(120) DEFAULT ''", "second_count_at": "DATETIME",
})
ensure_compatibility_columns("audit_lines", {
    "first_count_qty": "FLOAT", "second_count_qty": "FLOAT", "second_count_notes": "TEXT",
})
ensure_compatibility_columns("stock_imports", {
    "is_current": "BOOLEAN", "deleted_at": "DATETIME", "deleted_by": "VARCHAR(40)",
})
ensure_compatibility_columns("stock_lines", {"deleted_at": "DATETIME"})
# Las fotos de catálogo pasan a archivos: la fila guarda solo su clave de almacenamiento.
ensure_compatibility_columns("product_photos", {"stored_path": "VARCHAR(255)"})
# Compatibility migration for existing local SQLite installations.
if engine.dialect.name == "sqlite":
    with engine.begin() as conn:
        columns = {
            table: {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()}
            for table in ("audit_lines", "products", "subwarehouses", "stock_imports", "stock_lines", "audits", "audit_logs", "audit_evidence", "warehouse_evaluations")
        }
        additions = {
            "stock_imports": [("subwarehouse_id", "INTEGER REFERENCES subwarehouses(id)")],
            "stock_lines": [
                ("location_code", "VARCHAR(80) DEFAULT ''"),
                ("lot", "VARCHAR(80) DEFAULT ''"),
            ],
            "subwarehouses": [("active", "INTEGER DEFAULT 1")],
            "products": [
                ("brand", "VARCHAR(100) DEFAULT ''"), ("model", "VARCHAR(100) DEFAULT ''"),
                ("serial", "VARCHAR(100) DEFAULT ''"), ("category", "VARCHAR(100) DEFAULT ''"),
                ("alternate_code", "VARCHAR(100) DEFAULT ''"), ("currency", "VARCHAR(10) DEFAULT 'PEN'"),
                ("observations", "TEXT DEFAULT ''"),
            ],
            "audit_lines": [
                ("snapshot_code", "VARCHAR(60) DEFAULT ''"), ("snapshot_description", "VARCHAR(250) DEFAULT ''"),
                ("snapshot_family", "VARCHAR(100) DEFAULT ''"), ("snapshot_unit", "VARCHAR(20) DEFAULT 'UND'"),
                ("snapshot_unit_cost", "FLOAT"), ("snapshot_currency", "VARCHAR(10) DEFAULT 'PEN'"),
                ("condition", "VARCHAR(30) DEFAULT 'NORMAL'"),
                ("count_confirmed", "BOOLEAN DEFAULT 0"),
                ("location_code", "VARCHAR(80) DEFAULT ''"), ("aisle", "VARCHAR(80) DEFAULT ''"),
                ("shelf", "VARCHAR(80) DEFAULT ''"),
                ("lot", "VARCHAR(80) DEFAULT ''"),
            ],
            "audits": [
                ("audit_type", "VARCHAR(20) DEFAULT 'GENERAL'"), ("observations", "TEXT DEFAULT ''"),
                ("snapshot_at", "DATETIME"), ("closed_at", "DATETIME"),
                ("closed_valuation_json", "TEXT DEFAULT ''"),
            ],
            "audit_logs": [
                ("audit_line_id", "INTEGER REFERENCES audit_lines(id)"), ("actor", "VARCHAR(120) DEFAULT ''"),
            ],
            "audit_evidence": [
                ("audit_id", "INTEGER REFERENCES audits(id)"),
                ("audit_line_id", "INTEGER REFERENCES audit_lines(id)"),
            ],
            "warehouse_evaluations": [
                ("audit_id", "INTEGER REFERENCES audits(id)"),
            ],
        }
        for table, fields in additions.items():
            for name, definition in fields:
                if name not in columns[table]:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        conn.exec_driver_sql("UPDATE audits SET status = 'CERRADO' WHERE status = 'CERRADA'")

with SessionLocal() as startup_db:
    restore_family_overrides(startup_db)
    retire_evaluation_stage(startup_db)
    mrp_core.ensure_lock_row(startup_db)

app = FastAPI(
    title=settings.app_name,
    version="2.3.3.3",
    description="API de G.I. ISAMISA",
    openapi_url=None if settings.production else "/openapi.json",
)
app.include_router(stock_router)
app.include_router(families.router)
app.include_router(dashboard_router)
app.include_router(rq_dashboard_router)
app.include_router(rq_panel_router)
app.include_router(rq_router)
app.include_router(plans_router)
app.include_router(evaluations.router)
app.include_router(plan_report_router)
app.include_router(mrp_requests_router)
app.include_router(mrp_stock_router)
app.include_router(mrp_supply_router)
app.include_router(mrp_analytics_router)

SESSION_COOKIE = "isamisa_session"
SESSION_HOURS = 8
# La sesión vence tras este tiempo sin actividad; cada solicitud la renueva hasta el máximo de SESSION_HOURS.
SESSION_IDLE = timedelta(minutes=max(1, settings.session_idle_minutes))
SESSION_TOUCH_INTERVAL = timedelta(seconds=30)


def as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def session_deadline(created_at: datetime, now: datetime) -> datetime:
    return min(as_utc(created_at) + timedelta(hours=SESSION_HOURS), now + SESSION_IDLE)


def limit_open_sessions_to_idle_window():
    # Sesiones creadas con la regla anterior (8 horas fijas) pasan a vencer por inactividad.
    limit = datetime.now(timezone.utc) + SESSION_IDLE
    with SessionLocal() as db:
        db.execute(update(models.UserSession).where(models.UserSession.expires_at > limit).values(expires_at=limit))
        db.commit()


limit_open_sessions_to_idle_window()
INITIAL_ADMIN_PASSWORD = "ADMIN2026"


def public_user(user: models.User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "job_title": user.job_title,
        "role": user.role,
        "active": user.active,
        "must_change_password": user.must_change_password,
        "permissions": list(MODULES) if user.role == "ADMIN" else serialize_permissions(user.permissions_json),
        "created_at": user.created_at,
        "last_login_at": user.last_login_at,
    }


def initialize_admin():
    with SessionLocal() as db:
        if db.scalar(select(models.User.id).limit(1)) is None:
            password = (
                settings.initial_admin_password.get_secret_value()
                if settings.initial_admin_password is not None else ""
            )
            if settings.production and (len(password.strip()) < 16 or len(password) > 128):
                raise RuntimeError("Configura INITIAL_ADMIN_PASSWORD con 16 a 128 caracteres para iniciar una base nueva.")
            db.add(models.User(
                username="ADMIN",
                display_name="KEVIN ALVARADO",
                job_title="DESARROLLADOR",
                role="ADMIN",
                password_hash=hash_password(password or INITIAL_ADMIN_PASSWORD),
                permissions_json=json.dumps(list(MODULES)),
                active=True,
                must_change_password=True,
            ))
            db.commit()
        elif settings.production:
            admin = db.scalar(select(models.User).where(models.User.username == "ADMIN"))
            if admin and admin.active and verify_password(INITIAL_ADMIN_PASSWORD, admin.password_hash):
                raise RuntimeError("Cambia la contraseña predeterminada de ADMIN antes de iniciar en producción.")


initialize_admin()


def required_modules(path: str, method: str) -> tuple[str, ...] | None:
    if path in ("/api/dashboard", "/api/dashboard/management"):
        return ("dashboard",)
    if path == "/api/dashboard/analysis":
        return ("dashboard", "reports")
    if path in ("/api/warehouses", "/api/subwarehouses") or path.startswith(("/api/warehouses/", "/api/subwarehouses/")):
        if method == "GET" and path in ("/api/warehouses", "/api/subwarehouses"):
            return ("dashboard", "master_data", "warehouses", "audits", "labels", "reports", "receipts")
        return ("warehouses",)
    if path.startswith("/api/product-photos/"):
        return ("master_data", "audits") if method == "GET" else ("master_data",)
    if path.startswith("/api/products/") and path.endswith("/photos"):
        return ("master_data", "audits") if method == "GET" else ("master_data",)
    if path == "/api/products" or path.startswith("/api/products/"):
        if method == "GET":
            return ("master_data", "audits", "labels", "receipts")
        return ("master_data",)
    if path == "/api/stock-imports/current":
        return ("master_data", "audits", "labels")
    if path == "/api/stock-imports" or path.startswith("/api/stock-imports/"):
        return ("master_data",)
    if path == "/api/families" or path.startswith("/api/families/"):
        return ("master_data",)
    if path == "/api/audits":
        return ("audits", "dashboard") if method == "GET" else ("audits",)
    if path == "/api/audits/dashboard":
        return ("audits", "dashboard")
    if path == "/api/audits/summaries":
        return ("audits", "dashboard")
    if path.startswith("/api/audits/"):
        if path.endswith("/summary") or path.endswith("/history"):
            return ("audits", "dashboard")
        return ("audits",)
    if path == "/api/inventory-plans" or path.startswith("/api/inventory-plans/"):
        return ("audits", "dashboard") if method == "GET" else ("audits",)
    if path == "/api/rq" or path.startswith("/api/rq/"):
        # Recepciones: gestión integral de requerimientos (RQ). Las acciones de supervisor se validan en cada endpoint.
        return ("receipts",)
    if path.startswith("/api/mrp/"):
        # MRP: cada acción (aprobar, procesar, comprar…) se valida además con los permisos propios del módulo.
        return ("receipts",)
    if path.startswith((
        "/api/warehouse-evaluations",
        "/api/audit-lines",
        "/api/audit-findings",
        "/api/audit-action-plans",
        "/api/audit-evidence",
    )):
        return ("audits",)
    return None


@app.middleware("http")
async def authenticate_api_request(request: Request, call_next):
    path = request.url.path
    if not path.startswith("/api/") or request.method == "OPTIONS" or path in ("/api/health", "/api/auth/login"):
        return await call_next(request)

    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return JSONResponse(status_code=401, content={"detail": "Inicia sesión para continuar."})

    with SessionLocal() as db:
        session = db.scalar(select(models.UserSession).where(
            models.UserSession.token_hash == hash_session_token(token),
            models.UserSession.expires_at > datetime.now(timezone.utc),
        ))
        user = db.get(models.User, session.user_id) if session else None
        if not session or not user or not user.active or user.deleted_at is not None:
            response = JSONResponse(status_code=401, content={"detail": "La sesión no es válida. Inicia sesión nuevamente."})
            response.delete_cookie(SESSION_COOKIE, httponly=True, samesite="lax")
            return response

        request.state.user = user
        request.state.session_id = session.id
        now = datetime.now(timezone.utc)
        deadline = session_deadline(session.created_at, now)
        if path != "/api/auth/logout" and deadline - as_utc(session.expires_at) >= SESSION_TOUCH_INTERVAL:
            try:
                # Conexión aparte: confirmar en `db` expiraría el usuario que usan los endpoints.
                with engine.begin() as connection:
                    connection.execute(update(models.UserSession).where(
                        models.UserSession.id == session.id,
                    ).values(expires_at=deadline))
            except DBAPIError:
                pass  # Renovar es oportunista: la siguiente solicitud lo vuelve a intentar.
        if user.must_change_password and path not in (
            "/api/auth/me", "/api/auth/password", "/api/auth/logout", "/api/auth/keepalive"
        ):
            return JSONResponse(status_code=403, content={"detail": "Debes cambiar tu contraseña para continuar."})

        if path.startswith("/api/users"):
            if user.role != "ADMIN":
                return JSONResponse(status_code=403, content={"detail": "Solo un administrador puede gestionar usuarios."})
        elif path.startswith("/api/auth/"):
            if path not in ("/api/auth/me", "/api/auth/logout", "/api/auth/password", "/api/auth/profile", "/api/auth/keepalive") \
                    and path != "/api/auth/sessions" and not path.startswith("/api/auth/sessions/"):
                return JSONResponse(status_code=404, content={"detail": "Ruta no encontrada."})
        else:
            permitted = required_modules(path, request.method)
            if not permitted:
                return JSONResponse(status_code=403, content={"detail": "Este recurso no está asignado a un módulo autorizado."})
            user_permissions = set(MODULES if user.role == "ADMIN" else serialize_permissions(user.permissions_json))
            if not user_permissions.intersection(permitted):
                return JSONResponse(status_code=403, content={"detail": "No tienes permiso para acceder a este módulo."})

    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_origin_regex=None if settings.production else r"^http://(?:localhost|127\.0\.0\.1|10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?::\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def require_current_user(request: Request) -> models.User:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "Inicia sesión para continuar.")
    return user


def require_admin(request: Request) -> models.User:
    user = require_current_user(request)
    if user.role != "ADMIN":
        raise HTTPException(403, "Solo un administrador puede gestionar usuarios.")
    return user


def begin_sqlite_write(db: Session):
    # SQLite ignores FOR UPDATE, so reserve the write transaction before reading.
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")


def lock_managed_user(db: Session, admin_id: int, user_id: int) -> models.User | None:
    begin_sqlite_write(db)
    users = db.scalars(select(models.User).where(
        models.User.id.in_((admin_id, user_id)),
    ).order_by(models.User.id).with_for_update())
    accounts = {user.id: user for user in users}
    # Keep the acting administrator active throughout the change to another account.
    admin = accounts.get(admin_id)
    if not admin or admin.deleted_at is not None or not admin.active or admin.role != "ADMIN":
        raise HTTPException(403, "Solo un administrador activo puede gestionar usuarios.")
    if admin.must_change_password:
        raise HTTPException(403, "Debes cambiar tu contraseña para continuar.")
    return accounts.get(user_id)


def normalized_permissions(permissions: list[str], role: str) -> list[str]:
    invalid = set(permissions) - set(MODULES)
    if invalid:
        raise HTTPException(422, f"Módulos no válidos: {', '.join(sorted(invalid))}.")
    return list(MODULES) if role == "ADMIN" else sorted(set(permissions))


@app.post("/api/auth/login")
def login(payload: schemas.LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    username = payload.username.strip().upper()
    user = db.scalar(select(models.User).where(models.User.username == username))
    if not user or not user.active or user.deleted_at is not None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(401, "Usuario o contraseña incorrectos.")

    verified_hash = user.password_hash
    begin_sqlite_write(db)
    user = db.get(models.User, user.id, populate_existing=True, with_for_update=True)
    if not user or not user.active or user.deleted_at is not None or user.password_hash != verified_hash:
        raise HTTPException(401, "Usuario o contraseña incorrectos.")

    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires_at = session_deadline(now, now)
    db.add(models.UserSession(
        user_id=user.id,
        token_hash=hash_session_token(token),
        expires_at=expires_at,
        user_agent=(request.headers.get("user-agent") or "")[:255],
    ))
    user.last_login_at = now
    db.commit()
    # Cookie de sesión (sin max_age): el navegador la descarta al cerrarse.
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
        path="/",
    )
    return session_user(user)


def session_user(user: models.User) -> dict:
    return {**public_user(user), "session_idle_minutes": int(SESSION_IDLE.total_seconds() // 60)}


@app.get("/api/auth/me")
def current_user(user: models.User = Depends(require_current_user)):
    return session_user(user)


@app.post("/api/auth/keepalive", status_code=204)
def keep_session_alive(_user: models.User = Depends(require_current_user)):
    # El middleware ya renovó el vencimiento; la app lo llama mientras la persona trabaja sin guardar.
    return Response(status_code=204)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    session_id = getattr(request.state, "session_id", None)
    if session_id is not None:
        db.execute(delete(models.UserSession).where(models.UserSession.id == session_id))
        db.commit()
    response.delete_cookie(SESSION_COOKIE, httponly=True, samesite="lax", path="/")
    return {"ok": True}


@app.post("/api/auth/password")
def change_password(
    payload: schemas.PasswordChangeIn,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    authenticated_user: models.User = Depends(require_current_user),
):
    begin_sqlite_write(db)
    user = db.get(models.User, authenticated_user.id, with_for_update=True)
    if not user or not user.active or user.deleted_at is not None:
        raise HTTPException(401, "La sesión ya no es válida.")
    if not user.must_change_password and not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(400, "La contraseña actual no es correcta.")
    if verify_password(payload.new_password, user.password_hash):
        raise HTTPException(400, "La nueva contraseña debe ser diferente.")
    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = False
    db.execute(delete(models.UserSession).where(
        models.UserSession.user_id == user.id,
        models.UserSession.id != request.state.session_id,
    ))
    db.commit()
    db.refresh(user)
    return public_user(user)


@app.put("/api/auth/profile")
def update_profile(
    payload: schemas.ProfileUpdateIn,
    db: Session = Depends(get_db),
    authenticated_user: models.User = Depends(require_current_user),
):
    display_name = payload.display_name.strip()
    if not display_name:
        raise HTTPException(422, "Ingresa tu nombre completo.")
    begin_sqlite_write(db)
    user = db.get(models.User, authenticated_user.id, with_for_update=True)
    if not user or not user.active or user.deleted_at is not None:
        raise HTTPException(401, "La sesión ya no es válida.")
    user.display_name = display_name
    user.job_title = payload.job_title.strip()
    db.commit()
    db.refresh(user)
    return public_user(user)


def live_sessions(user_id: int):
    return select(models.UserSession).where(
        models.UserSession.user_id == user_id,
        models.UserSession.expires_at > datetime.now(timezone.utc),
    )


@app.get("/api/auth/sessions")
def list_my_sessions(
    request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_current_user),
):
    sessions = db.scalars(live_sessions(user.id).order_by(models.UserSession.created_at.desc())).all()
    return [{
        "id": session.id,
        "created_at": session.created_at,
        "expires_at": session.expires_at,
        "user_agent": session.user_agent or "",
        "current": session.id == request.state.session_id,
    } for session in sessions]


@app.delete("/api/auth/sessions/{session_id}", status_code=204)
def close_my_session(
    session_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_current_user),
):
    if session_id == request.state.session_id:
        raise HTTPException(409, "Para cerrar esta sesión usa «Cerrar sesión».")
    closed = db.execute(delete(models.UserSession).where(
        models.UserSession.id == session_id,
        models.UserSession.user_id == user.id,
    )).rowcount
    if not closed:
        raise HTTPException(404, "La sesión ya no está activa.")
    db.commit()


@app.post("/api/auth/sessions/close-others")
def close_my_other_sessions(
    request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_current_user),
):
    closed = db.execute(delete(models.UserSession).where(
        models.UserSession.user_id == user.id,
        models.UserSession.id != request.state.session_id,
    )).rowcount
    db.commit()
    return {"closed": closed}


@app.get("/api/users")
def list_users(db: Session = Depends(get_db), _admin: models.User = Depends(require_admin)):
    users = db.scalars(select(models.User).where(
        models.User.deleted_at.is_(None),
    ).order_by(models.User.display_name)).all()
    open_sessions = dict(db.execute(select(models.UserSession.user_id, func.count()).where(
        models.UserSession.expires_at > datetime.now(timezone.utc),
    ).group_by(models.UserSession.user_id)).all())
    return [{**public_user(user), "active_sessions": open_sessions.get(user.id, 0)} for user in users]


@app.post("/api/users", status_code=201)
def create_user(payload: schemas.UserCreateIn, db: Session = Depends(get_db), _admin: models.User = Depends(require_admin)):
    username = payload.username.strip().upper()
    if db.scalar(select(models.User.id).where(models.User.username == username)):
        raise HTTPException(409, "Ese nombre de usuario ya existe.")
    permissions = normalized_permissions(payload.permissions, payload.role)
    user = models.User(
        username=username,
        display_name=payload.display_name.strip(),
        job_title=payload.job_title.strip(),
        role=payload.role,
        password_hash=hash_password(payload.password),
        permissions_json=json.dumps(permissions),
        active=True,
        must_change_password=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return public_user(user)


@app.put("/api/users/{user_id}")
def update_user(
    user_id: int,
    payload: schemas.UserUpdateIn,
    db: Session = Depends(get_db),
    admin: models.User = Depends(require_admin),
):
    user = lock_managed_user(db, admin.id, user_id)
    if not user or user.deleted_at is not None:
        raise HTTPException(404, "Usuario no encontrado.")
    if admin.id == user.id and (payload.role != "ADMIN" or not payload.active):
        raise HTTPException(409, "No puedes desactivar ni quitar el rol de tu propia cuenta.")
    permissions = normalized_permissions(payload.permissions, payload.role)
    user.display_name = payload.display_name.strip()
    user.job_title = payload.job_title.strip()
    user.role = payload.role
    user.permissions_json = json.dumps(permissions)
    user.active = payload.active
    if not user.active:
        db.execute(delete(models.UserSession).where(models.UserSession.user_id == user.id))
    db.commit()
    db.refresh(user)
    return public_user(user)


@app.delete("/api/users/{user_id}", status_code=204)
def delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    admin: models.User = Depends(require_admin),
):
    if admin.id == user_id:
        raise HTTPException(409, "No puedes eliminar tu propia cuenta.")
    user = lock_managed_user(db, admin.id, user_id)
    if not user:
        raise HTTPException(404, "Usuario no encontrado.")
    if user.deleted_at is None:
        user.deleted_at = datetime.now(timezone.utc)
        user.active = False
        db.execute(delete(models.UserSession).where(models.UserSession.user_id == user.id))
        db.commit()


@app.post("/api/users/{user_id}/sessions/close")
def close_user_sessions(
    user_id: int,
    db: Session = Depends(get_db),
    admin: models.User = Depends(require_admin),
):
    if admin.id == user_id:
        raise HTTPException(409, "Para tus propias sesiones usa la sección «Seguridad».")
    user = lock_managed_user(db, admin.id, user_id)
    if not user or user.deleted_at is not None:
        raise HTTPException(404, "Usuario no encontrado.")
    closed = db.execute(delete(models.UserSession).where(models.UserSession.user_id == user.id)).rowcount
    db.commit()
    return {"closed": closed}


@app.post("/api/users/{user_id}/reset-password")
def reset_user_password(
    user_id: int,
    payload: schemas.AdminPasswordResetIn,
    db: Session = Depends(get_db),
    admin: models.User = Depends(require_admin),
):
    user = lock_managed_user(db, admin.id, user_id)
    if not user or user.deleted_at is not None:
        raise HTTPException(404, "Usuario no encontrado.")
    if admin.id == user.id:
        raise HTTPException(409, "Usa la opción «Mi cuenta» para cambiar tu propia contraseña.")
    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = True
    db.execute(delete(models.UserSession).where(models.UserSession.user_id == user.id))
    db.commit()
    return {"ok": True}

@app.get("/api/health")
def health():
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
        return {
            "status": "ok",
            "application": "G.I. ISAMISA",
            "version": app.version,
            "database": engine.dialect.name,
        }
    except Exception as ex:
        raise HTTPException(503, "La base de datos no está disponible.") from ex

@app.get("/api/dashboard")
def dashboard(db: Session = Depends(get_db)):
    warehouses = db.scalar(select(func.count()).select_from(models.Warehouse)) or 0
    products = db.scalar(select(func.count()).select_from(models.Product)) or 0
    audits = db.scalar(select(func.count()).select_from(models.Audit).where(models.Audit.status != ANNULLED)) or 0
    active = db.scalar(select(func.count()).select_from(models.Audit).where(
        models.Audit.status.in_(("EN_PROCESO", "CONCILIACION", "CIERRE"))
    )) or 0
    return {"warehouses": warehouses, "products": products, "audits": audits, "active_audits": active}

@app.get("/api/warehouses/stock-summary")
def list_warehouse_stock(db: Session = Depends(get_db)):
    return warehouse_stock_summary(db)


@app.get("/api/warehouses/{warehouse_id}/stock")
def warehouse_stock_detail(warehouse_id: int, subwarehouse_id: int | None = None, db: Session = Depends(get_db)):
    stock = current_stock_data(db, warehouse_id, subwarehouse_id, with_line_ids=True)
    if not stock["exists"]:
        raise HTTPException(404, "Esta ubicación no tiene una base de stock vigente.")
    lines = stock.pop("lines")
    return {"base": {**stock, "is_current": True, "status": "current", "lines": len(lines)}, "lines": lines}


@app.get("/api/warehouses", response_model=list[schemas.WarehouseOut])
def list_warehouses(db: Session = Depends(get_db)):
    return db.scalars(select(models.Warehouse).order_by(models.Warehouse.name)).all()

@app.post("/api/warehouses", response_model=schemas.WarehouseOut, status_code=201)
def create_warehouse(payload: schemas.WarehouseIn, db: Session = Depends(get_db)):
    existing_codes=[w.code for w in db.scalars(select(models.Warehouse)).all()]
    nums=[]
    for code in existing_codes:
        try: nums.append(int(code))
        except (ValueError, TypeError): pass
    generated_code=str(max(nums, default=1000)+1) if nums else "1001"
    item = models.Warehouse(code=generated_code, name=payload.name.strip())
    db.add(item)
    try:
        db.commit(); db.refresh(item); return item
    except IntegrityError:
        db.rollback(); raise HTTPException(409, "El código de almacén ya existe.")

@app.put("/api/warehouses/{warehouse_id}", response_model=schemas.WarehouseOut)
def update_warehouse(warehouse_id: int, payload: schemas.WarehouseIn, db: Session = Depends(get_db)):
    item=db.get(models.Warehouse,warehouse_id)
    if not item: raise HTTPException(404,"Almacén no encontrado.")
    item.code=payload.code.strip().upper(); item.name=payload.name.strip()
    try: db.commit(); db.refresh(item); return item
    except IntegrityError: db.rollback(); raise HTTPException(409,"El código de almacén ya existe.")

@app.get("/api/subwarehouses", response_model=list[schemas.SubwarehouseOut])
def list_subwarehouses(db: Session = Depends(get_db)):
    return db.scalars(select(models.Subwarehouse).order_by(models.Subwarehouse.code)).all()

@app.post("/api/subwarehouses", response_model=schemas.SubwarehouseOut, status_code=201)
def create_subwarehouse(payload: schemas.SubwarehouseIn, db: Session = Depends(get_db)):
    parent = db.get(models.Warehouse, payload.warehouse_id)
    if not parent: raise HTTPException(404, "Almacén no encontrado.")
    if not parent.active: raise HTTPException(409, "El almacén central está desactivado.")
    existing_subs=db.scalars(select(models.Subwarehouse).where(models.Subwarehouse.warehouse_id==parent.id)).all()
    nums=[]
    for x in existing_subs:
        try: nums.append(int(x.code.split("-",1)[1]))
        except (ValueError, IndexError, TypeError): pass
    generated_code=f"{parent.code}-{max(nums, default=0)+1}"
    item=models.Subwarehouse(warehouse_id=payload.warehouse_id,code=generated_code,name=payload.name.strip())
    db.add(item); db.commit(); db.refresh(item); return item

@app.put("/api/subwarehouses/{subwarehouse_id}", response_model=schemas.SubwarehouseOut)
def update_subwarehouse(subwarehouse_id: int, payload: schemas.SubwarehouseIn, db: Session = Depends(get_db)):
    item=db.get(models.Subwarehouse,subwarehouse_id)
    if not item: raise HTTPException(404,"Subalmacén no encontrado.")
    parent=db.get(models.Warehouse,payload.warehouse_id)
    if not parent: raise HTTPException(404,"Almacén central no encontrado.")
    item.warehouse_id=payload.warehouse_id; item.name=payload.name.strip()
    db.commit(); db.refresh(item); return item

@app.patch("/api/warehouses/{warehouse_id}/status")
def toggle_warehouse_status(warehouse_id: int, db: Session = Depends(get_db)):
    item=db.get(models.Warehouse,warehouse_id)
    if not item: raise HTTPException(404,"Almacén no encontrado.")
    item.active=0 if item.active else 1
    # When a central is disabled, disable its subwarehouses; reactivate them only as a group if explicitly desired.
    if not item.active:
        for sub in item.subwarehouses: sub.active=0
    db.commit()
    return {"id":item.id,"active":item.active}

@app.patch("/api/subwarehouses/{subwarehouse_id}/status")
def toggle_subwarehouse_status(subwarehouse_id: int, db: Session = Depends(get_db)):
    item=db.get(models.Subwarehouse,subwarehouse_id)
    if not item: raise HTTPException(404,"Subalmacén no encontrado.")
    parent=db.get(models.Warehouse,item.warehouse_id)
    if not parent or not parent.active: raise HTTPException(409,"Active primero el almacén central vinculado.")
    item.active=0 if item.active else 1
    db.commit()
    return {"id":item.id,"active":item.active}

def product_query(q: str, include_inactive: bool):
    stmt = select(models.Product)
    if not include_inactive: stmt = stmt.where(models.Product.active == 1)
    if q:
        term=f"%{q}%"
        stmt = stmt.where((models.Product.code.ilike(term)) | (models.Product.description.ilike(term)) | (models.Product.brand.ilike(term)) | (models.Product.model.ilike(term)) | (models.Product.family.ilike(term)) | (models.Product.category.ilike(term)) | (models.Product.alternate_code.ilike(term)))
    return stmt


@app.get("/api/products", response_model=list[schemas.ProductOut])
def list_products(q: str = "", include_inactive: bool = False, db: Session = Depends(get_db)):
    return db.scalars(product_query(q, include_inactive).order_by(models.Product.description).limit(2000)).all()


@app.get("/api/products/page", response_model=schemas.ProductPage)
def product_page(q: str = "", include_inactive: bool = False, page: int = 1, page_size: int = 10, db: Session = Depends(get_db)):
    """Catálogo por páginas, sobre el maestro completo. `page_size=0` devuelve todas las filas, para exportar."""
    stmt = product_query(q.strip(), include_inactive)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    stmt = stmt.order_by(models.Product.description, models.Product.id)
    if page_size > 0:
        stmt = stmt.offset((max(1, page) - 1) * min(page_size, 100)).limit(min(page_size, 100))
    return {"total": total, "rows": db.scalars(stmt).all()}


@app.post("/api/products", response_model=schemas.ProductOut, status_code=201)
def create_product(payload: schemas.ProductIn, db: Session = Depends(get_db)):
    item = models.Product(**payload.model_dump())
    item.family = families.registered_families(db).get(plans.family_key(item.family), " ".join(item.family.split()))
    db.add(item)
    try:
        db.commit()
        db.refresh(item)
        return item
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "El código de producto ya existe.")


@app.get("/api/products/{product_id}/photos")
def list_product_photos(product_id: int, db: Session = Depends(get_db)):
    photos = db.execute(select(models.ProductPhoto.id, models.ProductPhoto.note, models.ProductPhoto.is_primary,
                               models.ProductPhoto.created_at).where(models.ProductPhoto.product_id == product_id)
                        .order_by(models.ProductPhoto.is_primary.desc(), models.ProductPhoto.id.desc())).all()
    return [{"id": photo.id, "note": photo.note, "is_primary": photo.is_primary,
             "created_at": photo.created_at, "url": f"/api/product-photos/{photo.id}/file"} for photo in photos]


PHOTO_STORAGE = product_photo_storage()
PHOTO_CACHE = {"Cache-Control": "private, max-age=3600"}


def add_product_photo(db: Session, product_id: int, file: UploadFile, note: str):
    """Guarda el archivo y agrega la fila sin confirmar. Si la transacción no se confirma,
    quien llama debe borrar el archivo con PHOTO_STORAGE.delete(photo.stored_path)."""
    image = file.file.read(2 * 1024 * 1024 + 1)
    if len(image) > 2 * 1024 * 1024:
        raise HTTPException(413, "La foto de catálogo supera el límite de 2 MB.")
    if not image.startswith(b"\xff\xd8\xff") or not image.endswith(b"\xff\xd9"):
        raise HTTPException(422, "Prepara la foto de catálogo en formato JPEG antes de guardarla.")
    if db.get(models.Product, product_id, with_for_update=True) is None:
        raise HTTPException(404, "Producto no encontrado.")
    existing = db.scalar(select(models.ProductPhoto.id).where(models.ProductPhoto.product_id == product_id)
                         .limit(1).with_for_update())
    stored_path = PHOTO_STORAGE.save(image, "jpg")
    photo = models.ProductPhoto(product_id=product_id, stored_path=stored_path, note=note, is_primary=existing is None)
    db.add(photo)
    return photo


@app.post("/api/products/{product_id}/photos", status_code=201)
def create_product_photo(product_id: int, file: UploadFile = File(...), observation: str = Form(default=""),
                         db: Session = Depends(get_db)):
    note = observation.strip()
    if len(note) > 1000:
        raise HTTPException(422, "La observación puede tener hasta 1000 caracteres.")
    begin_sqlite_write(db)
    photo = add_product_photo(db, product_id, file, note)
    try:
        db.commit()
    except Exception:
        db.rollback()
        PHOTO_STORAGE.delete(photo.stored_path)
        raise
    return {"id": photo.id}


@app.get("/api/product-photos/{photo_id}/file")
def product_photo_file(photo_id: int, db: Session = Depends(get_db)):
    stored_path = db.execute(select(models.ProductPhoto.stored_path).where(models.ProductPhoto.id == photo_id)).first()
    if stored_path is None:
        raise HTTPException(404, "Foto de catálogo no encontrada.")
    if stored_path[0]:
        return PHOTO_STORAGE.response(stored_path[0], "image/jpeg", PHOTO_CACHE)
    # Foto antigua aún no movida por `python -m app.migrate_product_photos`.
    image = db.scalar(select(models.ProductPhoto.image).where(models.ProductPhoto.id == photo_id))
    if not image:
        raise HTTPException(404, "Foto de catálogo no encontrada.")
    return Response(image, media_type="image/jpeg", headers=PHOTO_CACHE)


def lock_product_photo(photo_id: int, db: Session):
    begin_sqlite_write(db)
    product_id = db.scalar(select(models.ProductPhoto.product_id).where(models.ProductPhoto.id == photo_id))
    if product_id is None:
        raise HTTPException(404, "Foto de catálogo no encontrada.")
    db.get(models.Product, product_id, with_for_update=True)
    photo = db.get(models.ProductPhoto, photo_id, with_for_update=True)
    if photo is None:
        raise HTTPException(404, "Foto de catálogo no encontrada.")
    return photo


@app.post("/api/product-photos/{photo_id}/primary", status_code=204)
def make_product_photo_primary(photo_id: int, db: Session = Depends(get_db)):
    photo = lock_product_photo(photo_id, db)
    current = db.scalars(select(models.ProductPhoto).where(models.ProductPhoto.product_id == photo.product_id,
                                                        models.ProductPhoto.is_primary.is_(True)).with_for_update()).all()
    for item in current:
        item.is_primary = False
    photo.is_primary = True
    db.commit()


@app.delete("/api/product-photos/{photo_id}", status_code=204)
def delete_product_photo(photo_id: int, db: Session = Depends(get_db)):
    photo = lock_product_photo(photo_id, db)
    if photo.is_primary:
        replacement = db.scalar(select(models.ProductPhoto).where(models.ProductPhoto.product_id == photo.product_id,
                                  models.ProductPhoto.id != photo_id).order_by(models.ProductPhoto.id.desc()).limit(1).with_for_update())
        if replacement is not None:
            replacement.is_primary = True
    stored_path = photo.stored_path
    db.delete(photo)
    db.commit()
    # El archivo se borra solo cuando la fila ya no existe: nunca queda una foto apuntando a nada.
    PHOTO_STORAGE.delete(stored_path)

@app.put("/api/products/{product_id}", response_model=schemas.ProductOut)
def update_product(product_id: int, payload: schemas.ProductIn, db: Session = Depends(get_db),
                   user: models.User = Depends(require_current_user)):
    item=db.get(models.Product,product_id)
    if not item: raise HTTPException(404,"Producto no encontrado.")
    # La línea sigue la misma regla que el cambio en bloque: maestro, bases vigentes e historial.
    if plans.family_key(payload.family) != plans.family_key(item.family):
        db.rollback()  # Se bloquea antes de volver a leer.
        families.lock_for_change(db)
        item=db.get(models.Product,product_id,with_for_update=True)
        if not item: raise HTTPException(404,"Producto no encontrado.")
        families.change_product_family(db, item, payload.family, user.username)
        db.refresh(item)
    for k,v in payload.model_dump(exclude={"family"}).items(): setattr(item,k,v)
    try:
        db.commit(); db.refresh(item); return item
    except IntegrityError:
        db.rollback(); raise HTTPException(409,"El código de producto ya existe.")

@app.patch("/api/products/{product_id}/status", response_model=schemas.ProductOut)
def toggle_product_status(product_id: int, active: int, db: Session = Depends(get_db)):
    item=db.get(models.Product,product_id)
    if not item: raise HTTPException(404,"Producto no encontrado.")
    item.active=1 if active else 0; db.commit(); db.refresh(item); return item

@app.get("/api/audits", response_model=list[schemas.AuditOut])
def list_audits(db: Session = Depends(get_db)):
    return db.scalars(select(models.Audit).order_by(models.Audit.created_at.desc())).all()

@app.post("/api/audits", response_model=schemas.AuditOut, status_code=201)
def create_audit(payload: schemas.AuditIn, db: Session = Depends(get_db),
                 user: models.User = Depends(require_current_user)):
    # Lock the warehouse so concurrent requests cannot open two audits for the same location.
    begin_sqlite_write(db)
    parent = db.get(models.Warehouse, payload.warehouse_id, with_for_update=True)
    if not parent:
        raise HTTPException(404, "Almacén no encontrado.")
    if not parent.active:
        raise HTTPException(409, "El almacén central está desactivado.")
    if payload.subwarehouse_id:
        sub=db.get(models.Subwarehouse, payload.subwarehouse_id)
        if not sub:
            raise HTTPException(404, "Subalmacén no encontrado.")
        if sub.warehouse_id != parent.id:
            raise HTTPException(400, "El subalmacén no corresponde al almacén seleccionado.")
        if not sub.active:
            raise HTTPException(409, "El subalmacén está desactivado.")
    open_audit = db.scalar(select(models.Audit).where(
        models.Audit.warehouse_id == payload.warehouse_id,
        models.Audit.subwarehouse_id == payload.subwarehouse_id,
        models.Audit.status.in_(("EN_PROCESO", "CONCILIACION", "CIERRE")),
    ).limit(1))
    if open_audit:
        raise HTTPException(409, f"Ya existe una auditoría abierta para esta ubicación: {open_audit.number}.")
    open_plan = plans.open_plan_for(db, payload.warehouse_id, payload.subwarehouse_id or None)
    if open_plan and payload.audit_type != "SELECTIVA":
        raise HTTPException(409, f"La ubicación tiene un plan de inventario abierto ({open_plan.number}). "
                                 "Continúa el plan o, entre líneas, haz solo tomas selectivas.")
    last_import = current_stock_base(db, payload.warehouse_id, payload.subwarehouse_id)
    if payload.audit_type == "GENERAL" and not last_import:
        raise HTTPException(409, "No hay una base de stock cargada para esta ubicación. Carga la data maestra antes de crear la auditoría.")
    stock_lines = available_stock_lines(db, last_import.id) if last_import and payload.audit_type == "GENERAL" else []
    if payload.audit_type == "GENERAL" and not stock_lines:
        raise HTTPException(409, "La base de stock vigente está vacía. Agrega SKUs antes de crear la auditoría.")
    grouped = defaultdict(lambda: {"quantity": 0.0, "line": None})
    for stock_line in stock_lines:
        key = stock_line.code.strip()
        if not key:
            continue
        grouped[key]["quantity"] += stock_line.quantity
        grouped[key]["line"] = stock_line
    # Solo se cuentan los SKU con stock en sistema. Los de stock 0 se omiten: si aparecen
    # físicamente, se agregan durante el conteo y quedan como sobrante.
    with_stock = {code for code, aggregate in grouped.items() if has_stock(aggregate["quantity"])}
    if payload.audit_type == "GENERAL" and not with_stock:
        raise HTTPException(409, "La base de stock vigente no tiene SKUs con stock. "
                                 "Los SKUs con stock 0 no se incluyen en la toma.")
    item = models.Audit(**payload.model_dump(exclude={"number"}), number=f"PENDING-{uuid.uuid4().hex}")
    db.add(item)
    try:
        db.flush()
        item.number = f"AUD-{item.created_at.year}-{item.id:06d}"
        item.snapshot_at = last_import.imported_at if last_import else models.utcnow()
        if last_import and item.audit_type == "GENERAL":
            for code, aggregate in grouped.items():
                stock_line = aggregate["line"]
                # El SKU queda en el maestro aunque no tenga stock, para poder agregarlo si aparece.
                product = db.scalar(select(models.Product).where(models.Product.code == code))
                if product is None:
                    product = models.Product(code=code, description=stock_line.description,
                        family=stock_line.family, unit=stock_line.unit,
                        unit_cost=stock_line.unit_cost, currency=stock_line.currency)
                    db.add(product)
                    db.flush()
                if code not in with_stock:
                    continue
                db.add(models.AuditLine(audit_id=item.id, product_id=product.id,
                    system_qty=aggregate["quantity"], snapshot_code=code,
                    snapshot_description=stock_line.description,
                    snapshot_family=stock_line.family, snapshot_unit=stock_line.unit,
                    snapshot_unit_cost=stock_line.unit_cost, snapshot_currency=stock_line.currency,
                    location_code=stock_line.location_code or "",
                    lot=stock_line.lot or "",
                ))
        base_detail = "Auditoría sin base automática"
        if last_import and item.audit_type == "GENERAL":
            skipped = len(grouped) - len(with_stock)
            base_detail = (f"Base automática: carga #{last_import.id}; {len(with_stock)} SKU con stock"
                           + (f"; {skipped} SKU con stock 0 omitidos" if skipped else ""))
        db.add(models.AuditLog(audit_id=item.id, action="CREAR_AUDITORIA",
            actor=user.username, details=f"{base_detail}; tipo {item.audit_type}; corte {item.snapshot_at.isoformat()}"))
        db.commit()
        db.refresh(item)
        return item
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "El número de auditoría ya existe.")

OPEN_AUDIT_STATUSES = ("EN_PROCESO", "CONCILIACION", "CIERRE")
AUDIT_STATUS_LABELS = {
    "EN_PROCESO": "conteo", "CONCILIACION": "conciliación",
    "CIERRE": "pendiente de cierre", "CERRADO": "cerrada", "CERRADA": "cerrada",
}


@app.post("/api/audits/{audit_id}/cancel", response_model=schemas.AuditOut)
def cancel_audit(audit_id: int, payload: schemas.AuditCancelIn, db: Session = Depends(get_db),
                 user: models.User = Depends(require_current_user)):
    """Anula una toma creada por error. Es definitivo: la toma queda en solo lectura y fuera de los indicadores."""
    reason = " ".join(payload.reason.split())
    if len(reason) < 10:
        raise HTTPException(422, "Describe el motivo de la anulación (al menos 10 caracteres).")
    begin_sqlite_write(db)
    audit = db.get(models.Audit, audit_id, with_for_update=True)
    if not audit:
        raise HTTPException(404, "Auditoría no encontrada.")
    if audit.status == ANNULLED:
        raise HTTPException(409, "La auditoría ya está anulada.")
    if audit.status not in OPEN_AUDIT_STATUSES and user.role != "ADMIN":
        raise HTTPException(403, "Solo un administrador puede anular una auditoría cerrada.")
    ensure_audit_gestor(audit, user)
    previous = audit.status
    audit.status = ANNULLED
    audit.cancelled_at = models.utcnow()
    audit.cancelled_by = user.display_name or user.username
    audit.cancel_reason = reason
    db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action="ANULAR_AUDITORIA",
                           details=f"Anulada en etapa {AUDIT_STATUS_LABELS.get(previous, previous)}. Motivo: {reason}"))
    plans.on_tramo_annulled(db, audit, user.display_name or user.username)
    db.commit()
    db.refresh(audit)
    return audit


@app.get("/api/audits/{audit_id}/lines", response_model=list[schemas.AuditLineOut])
def list_audit_lines(audit_id: int, db: Session = Depends(get_db)):
    audit = db.get(models.Audit, audit_id)
    if not audit:
        raise HTTPException(404, "Auditoría no encontrada.")
    rows = db.scalars(select(models.AuditLine).where(models.AuditLine.audit_id == audit_id)).all()
    return [
        schemas.AuditLineOut.model_validate(row).model_copy(update={
            "difference": None if row.physical_qty is None else row.physical_qty - row.system_qty,
            "eri": None if row.physical_qty is None else (100 if row.physical_qty == row.system_qty else 0),
        })
        for row in rows
    ]

def checked_audit(audit: models.Audit | None, statuses: tuple[str, ...], message: str) -> models.Audit:
    if not audit:
        raise HTTPException(404, "Auditoría no encontrada.")
    if audit.status not in statuses:
        raise HTTPException(409, message)
    return audit


def ensure_audit_gestor(audit: models.Audit | None, user: models.User) -> models.Audit | None:
    """La toma de una línea de plan solo la modifica su gestor asignado o un administrador."""
    if audit is None or user.role == "ADMIN" or not audit.assigned_user_id or audit.assigned_user_id == user.id:
        return audit
    raise HTTPException(403, f"La toma {audit.number} está asignada a {audit.responsible}. "
                             "Solo ese gestor o un administrador puede modificarla.")


def lock_audit(audit_id: int, db: Session, statuses: tuple[str, ...], message: str, *, user: models.User,
               plan_wide=False) -> models.Audit:
    # Every stage change and line edit locks the audit row first, so concurrent requests apply one at a time.
    begin_sqlite_write(db)
    if plan_wide:
        sku_transfer.lock_plan_audits(db, db.scalar(select(models.Audit.plan_id).where(models.Audit.id == audit_id)))
    audit = checked_audit(db.get(models.Audit, audit_id, with_for_update=True), statuses, message)
    return ensure_audit_gestor(audit, user)


def lock_audit_line(line_id: int, db: Session, statuses: tuple[str, ...], message: str, *, user: models.User,
                    plan_wide=False):
    begin_sqlite_write(db)
    audit_id = db.scalar(select(models.AuditLine.audit_id).where(models.AuditLine.id == line_id))
    if audit_id is None:
        raise HTTPException(404, "Línea no encontrada")
    if plan_wide:
        sku_transfer.lock_plan_audits(db, db.scalar(select(models.Audit.plan_id).where(models.Audit.id == audit_id)))
    audit = checked_audit(db.get(models.Audit, audit_id, with_for_update=True), statuses, message)
    ensure_audit_gestor(audit, user)
    # Read the line after the audit lock so it includes edits committed while this request waited.
    line = db.get(models.AuditLine, line_id, with_for_update=True)
    if line is None or line.audit_id != audit_id:
        raise HTTPException(409, "El SKU ya no está en esta toma: pasó a otra línea. Actualiza la toma.")
    return audit, line


def lock_counting_audit(audit_id: int, db: Session, *, user: models.User):
    return lock_audit(audit_id, db, ("EN_PROCESO",), "La auditoría no está abierta para conteo.", user=user)


def append_count_line(db, audit, product, payload, system_qty, actor, *, action="AGREGAR_PRODUCTO"):
    row = models.AuditLine(audit_id=audit.id, product_id=product.id, system_qty=system_qty,
        snapshot_code=product.code, snapshot_description=product.description,
        snapshot_family=product.family, snapshot_unit=product.unit,
        snapshot_unit_cost=product.unit_cost, snapshot_currency=product.currency,
        physical_qty=payload.physical_qty,
        location_code=payload.location_code, lot=payload.lot,
        reason=payload.reason or automatic_reason(payload.physical_qty, system_qty), notes=payload.notes)
    db.add(row)
    db.flush()
    detail = f"Producto {product.code} agregado a la auditoría"
    if not has_stock(system_qty):
        detail += " sin stock en sistema"
    if row.physical_qty is not None:
        detail += f"; conteo físico {row.physical_qty:g}"
    db.add(models.AuditLog(audit_id=audit.id, audit_line_id=row.id, actor=actor,
        action=action, details=detail))
    if row.physical_qty is not None:
        record_initial_count(db, audit, row.id, row.physical_qty, actor)
    return row


@app.post("/api/audits/{audit_id}/lines", response_model=schemas.AuditLineOut, status_code=201)
def add_audit_line(audit_id: int, payload: schemas.AuditLineIn, db: Session = Depends(get_db),
                   user: models.User = Depends(require_current_user)):
    audit = lock_counting_audit(audit_id, db, user=user)
    product = db.get(models.Product, payload.product_id)
    if not product:
        raise HTTPException(404, "Producto no encontrado.")
    existing = db.scalar(select(models.AuditLine).where(models.AuditLine.audit_id == audit_id, models.AuditLine.product_id == payload.product_id))
    if existing:
        raise HTTPException(409, "El producto ya tiene una línea en esta auditoría.")
    system_qty = payload.system_qty
    if audit.plan_id:
        _, plan_rows, _ = sku_transfer.plan_context(db, audit)
        elsewhere, owner, _ = sku_transfer.plan_audit_line(db, audit, plan_rows, product.id)
        if elsewhere and owner.status == "EN_PROCESO":
            raise HTTPException(409, f"El SKU está en conteo por {owner.responsible} ({owner.number}). Tráelo a esta línea para contarlo aquí.")
        if elsewhere:
            system_qty = 0  # Su stock ya se contó en esa toma.
    if plans.check_family_turn(db, audit, product.family):
        # SKU de una línea ya cerrada del plan: su stock se contó en esa línea; aquí entra como sobrante.
        system_qty = 0
    if system_qty is None:
        latest_import = current_stock_base(db, audit.warehouse_id, audit.subwarehouse_id)
        system_qty = 0
        if latest_import:
            system_qty = sum(
                stock_line.quantity for stock_line in available_stock_lines(db, latest_import.id)
                if stock_line.code.strip() == product.code
            )
    row = append_count_line(db, audit, product, payload, system_qty, user.username)
    db.commit()
    db.refresh(row)
    result = schemas.AuditLineOut.model_validate(row).model_dump()
    result["difference"] = None if row.physical_qty is None else row.physical_qty-row.system_qty
    return result


@app.post("/api/audits/{audit_id}/products", response_model=schemas.AuditLineOut, status_code=201)
def register_audit_product(audit_id: int, payload: schemas.AuditProductIn, db: Session = Depends(get_db),
                           user: models.User = Depends(require_current_user)):
    audit = lock_counting_audit(audit_id, db, user=user)
    own = db.get(models.InventoryPlanLine, audit.plan_line_id) if audit.plan_line_id else None
    if own and not payload.family:
        payload.family = own.family  # En el inventario por línea, el producto pertenece a la línea que se cuenta.
    elif payload.family:
        payload.family = database_families(db, audit).get(plans.family_key(payload.family), payload.family)
    plans.check_family_turn(db, audit, payload.family)
    duplicate_message = "El SKU ya está registrado en el maestro de productos."
    if db.scalar(select(models.Product.id).where(func.lower(models.Product.code) == payload.code.lower()).limit(1)):
        raise HTTPException(409, duplicate_message)
    count_fields = {"physical_qty", "location_code", "lot", "notes"}
    product = models.Product(**payload.model_dump(exclude={"unit_cost", *count_fields}), unit_cost=payload.unit_cost or 0)
    db.add(product)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, duplicate_message) from exc
    row = append_count_line(db, audit, product,
                            schemas.AuditLineIn(product_id=product.id, **payload.model_dump(include=count_fields)), 0,
                            user.username, action="REGISTRAR_PRODUCTO")
    row.snapshot_unit_cost = payload.unit_cost
    # La base central del almacén lo recibe con stock 0: lo encontrado es un sobrante hasta que se regularice.
    if sku_transfer.register_stock_sku(db, audit, row, product.family):
        db.add(models.AuditLog(audit_id=audit.id, audit_line_id=row.id, actor=user.username, action="REGISTRAR_EN_BASE",
                               details=f"{product.code} registrado en la base de stock vigente con stock 0"))
    db.commit()
    db.refresh(row)
    return row


PRODUCT_FIELDS = {
    'code':['code','codigo','código'], 'description':['description','descripcion','descripción'], 'family':['family','familia','linea','línea'],
    'unit':['unit','unidad'], 'unit_cost':['unit_cost','costo','cost','costo unitario'], 'brand':['brand','marca'], 'model':['model','modelo'],
    'serial':['serial','serie'], 'category':['category','categoria','categoría'],
    'alternate_code':['alternate_code','codigo alternativo','código alternativo'], 'currency':['currency','moneda'],
    'observations':['observations','observaciones']}


@app.post("/api/products/import")
def import_products(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """Misma regla que la carga de stock: crea los SKU nuevos; en los que ya existen solo actualiza el precio y completa vacíos."""
    try:
        ws = load_workbook(BytesIO(file.file.read()), data_only=True).active
        headers = [str(c.value or '').strip().lower() for c in ws[1]]
        idx = {key: next((headers.index(a) for a in names if a in headers),None) for key,names in PRODUCT_FIELDS.items()}
        if idx['code'] is None or idx['description'] is None: raise ValueError('El Excel debe incluir columnas Código y Descripción.')
        begin_sqlite_write(db)
        products, names = load_products(db), families.registered_families(db)
        added=updated=unchanged=0; errors=[]; seen=set()
        for rownum,row in enumerate(ws.iter_rows(min_row=2,values_only=True),2):
            get=lambda k: row[idx[k]] if idx[k] is not None and row[idx[k]] is not None else ''
            code=get('code')
            code=str(int(code) if isinstance(code,float) and code.is_integer() else code).strip()
            if not code or not str(get('description')).strip(): continue
            try:
                if code.casefold() in seen: raise ValueError("Código duplicado en el archivo")
                seen.add(code.casefold())
                data={k: str(get(k)).strip() for k in PRODUCT_FIELDS if k not in ('code','unit_cost')}
                data.update(code=code, unit_cost=float(get('unit_cost') or 0), currency=data['currency'].upper(), quantity=0, location_code='')
                if not math.isfinite(data['unit_cost']): raise ValueError("Costo no finito")
                if data['currency'] not in ('','PEN','USD','EUR'): raise ValueError("Moneda inválida")
                item=products.get(code.casefold())
                extra={k: data[k] for k in ('brand','model','serial','category','alternate_code','observations')}
                merge_with_master({code.casefold(): item} if item else {}, [data])
                values={k: data[k] for k in ('family','description','unit','unit_cost','currency')}
                if item is None:
                    if values['family']: values['family']=names.setdefault(plans.family_key(values['family']), values['family'])
                    db.add(models.Product(code=code,**values,**extra)); added+=1
                    continue
                values.update({k: getattr(item,k) or v for k,v in extra.items()})
                changed={k: v for k,v in values.items() if (getattr(item,k) or type(v)()) != v}
                for k,v in changed.items(): setattr(item,k,v)
                updated+=bool(changed); unchanged+=not changed
            except Exception as ex: errors.append(f'Fila {rownum}: {ex}')
        db.commit()
        return {'added':added,'updated':updated,'unchanged':unchanged,'errors':errors}
    except Exception as ex:
        db.rollback(); raise HTTPException(400, f'No se pudo procesar el archivo: {ex}')


LABEL_REASONS = {"SIN_ETIQUETA": "sin etiqueta", "DETERIORADA": "etiqueta dañada o ilegible",
                 "DATOS_INCORRECTOS": "etiqueta con datos incorrectos"}


@app.post("/api/audits/{audit_id}/labels")
def record_audit_labels(audit_id: int, payload: schemas.AuditLabelBatch, db: Session = Depends(get_db),
                        user: models.User = Depends(require_current_user)):
    """Registra las etiquetas impresas en la toma: cuántas por producto y por qué (sin etiqueta, dañada, errónea)."""
    audit = lock_audit(audit_id, db, ("EN_PROCESO", "CONCILIACION"),
                       "Las etiquetas se registran durante el conteo o la conciliación.", user=user)
    ids = {item.line_id for item in payload.items}
    lines = {line.id: line for line in db.scalars(select(models.AuditLine).where(
        models.AuditLine.audit_id == audit.id, models.AuditLine.id.in_(ids)).with_for_update())}
    if len(lines) != len(ids):
        raise HTTPException(404, "Algún producto no pertenece a esta toma.")
    for item in payload.items:
        line = lines[item.line_id]
        line.labels_printed = (line.labels_printed or 0) + item.copies
        line.label_reason = item.reason
        location = " ".join((item.location_code or "").split())
        # La ubicación impresa queda como la ubicación del producto en la toma: etiqueta y conteo dicen lo mismo.
        if location and audit.status == "EN_PROCESO" and location != (line.location_code or ""):
            db.add(models.AuditLog(audit_id=audit.id, audit_line_id=line.id, actor=user.username, action="ACTUALIZAR_UBICACION",
                                   details=f"{line.snapshot_code}: ubicación {line.location_code or 'sin registrar'} → {location} "
                                           "(al imprimir su etiqueta)"))
            line.location_code = location
        db.add(models.AuditLog(audit_id=audit.id, audit_line_id=line.id, actor=user.username, action="ETIQUETA_IMPRESA",
                               details=f"{line.snapshot_code}: {item.copies} {'etiqueta impresa' if item.copies == 1 else 'etiquetas impresas'} "
                                       f"en la toma; motivo: {LABEL_REASONS[item.reason]}"
                                       f"{f'; ubicación {location}' if location else ''}"))
    db.commit()
    return {"copies": sum(item.copies for item in payload.items),
            "lines": [{"id": line.id, "labels_printed": line.labels_printed, "label_reason": line.label_reason,
                       "location_code": line.location_code} for line in lines.values()]}


# ---------- Cambio de línea (familia) de un SKU mal clasificado ----------

def line_out(line: models.AuditLine) -> dict:
    result = schemas.AuditLineOut.model_validate(line).model_dump()
    result["difference"] = None if line.physical_qty is None else line.physical_qty - line.system_qty
    result["eri"] = None if line.physical_qty is None else (100 if line.physical_qty == line.system_qty else 0)
    return result


def database_families(db: Session, audit: models.Audit) -> dict[str, str]:
    """Todas las líneas registradas: maestro de productos, base de stock vigente de la ubicación, plan y toma."""
    base = current_stock_base(db, audit.warehouse_id, audit.subwarehouse_id)
    sources = [select(models.Product.family).distinct(), select(models.ProductFamily.name),
               select(models.AuditLine.snapshot_family).where(models.AuditLine.audit_id == audit.id).distinct()]
    if base:
        sources.append(select(models.StockLine.family).where(models.StockLine.stock_import_id == base.id,
                                                             models.StockLine.deleted_at.is_(None)).distinct())
    if audit.plan_id:
        sources.append(select(models.InventoryPlanLine.family).where(models.InventoryPlanLine.plan_id == audit.plan_id))
    names = {}
    for source in sources:
        for family in db.scalars(source):
            name = " ".join(str(family or "").split())
            if name:
                names.setdefault(plans.family_key(name), name)
    return names


@app.get("/api/audits/{audit_id}/families")
def audit_families(audit_id: int, db: Session = Depends(get_db)):
    """Líneas para registrar un producto: la de la toma, si es de una línea de plan, y todas las registradas."""
    audit = db.get(models.Audit, audit_id)
    if not audit:
        raise HTTPException(404, "Auditoría no encontrada")
    own = db.get(models.InventoryPlanLine, audit.plan_line_id) if audit.plan_line_id else None
    return {"line": own.family if own else None, "families": sorted(database_families(db, audit).values(), key=str.casefold)}


def family_options(db: Session, audit: models.Audit, line: models.AuditLine) -> list[dict]:
    """Líneas a las que puede pasar un SKU de la toma, y dónde se contará en cada caso.

    En una toma general o selectiva el SKU se queda en la toma con su nueva línea. En la toma de una línea de plan se
    aplica la regla única de `sku_transfer`, según si la línea elegida está en conteo, pendiente, contada o fuera del plan.
    """
    current_key = plans.family_key(line.snapshot_family)
    _, plan_rows, own = sku_transfer.plan_context(db, audit)
    counts = Counter(plans.family_key(family) for family in db.scalars(
        select(models.AuditLine.snapshot_family).where(models.AuditLine.audit_id == audit.id)))
    options = []
    for key, name in sorted(database_families(db, audit).items(), key=lambda item: item[1].casefold()):
        if key == current_key:
            continue
        if not audit.plan_id or (own and key == plans.family_key(own.family)):
            options.append(dict(family=name, effect="RECLASIFICAR", kind="TOMA", skus=counts.get(key, 0)))
        else:
            options.append(plan_option(db, plan_rows, name, line))
    return options


def plan_option(db: Session, plan_rows, family: str, line: models.AuditLine) -> dict:
    kind, target_line, target = sku_transfer.destination(db, plan_rows, family)
    return dict(family=family, effect="TRANSFERIR" if sku_transfer.moves_out(kind, line.system_qty) else "RECLASIFICAR", kind=kind,
                skus=0, position=target_line.position if target_line else None,
                audit_number=target.number if target else None, responsible=target.responsible if target else None)


@app.get("/api/audit-lines/{line_id}/families")
def audit_line_families(line_id: int, db: Session = Depends(get_db)):
    line = db.get(models.AuditLine, line_id)
    if not line:
        raise HTTPException(404, "Línea no encontrada")
    audit = db.get(models.Audit, line.audit_id)
    base, rows = sku_transfer.stock_rows(db, audit, line.snapshot_code)
    return {"plan": bool(audit.plan_id), "current": line.snapshot_family or "",
            "has_base": base is not None, "stock_rows": len(rows),
            "new_line": {"kind": "FUERA" if audit.plan_id else "TOMA", "effect": "RECLASIFICAR"},
            "options": family_options(db, audit, line)}


@app.post("/api/audit-lines/{line_id}/family")
def change_audit_line_family(line_id: int, payload: schemas.AuditLineFamilyChange, db: Session = Depends(get_db),
                             user: models.User = Depends(require_current_user)):
    """Pasa un SKU mal clasificado a otra línea registrada o, con `new_line`, a una línea nueva.

    La línea se corrige en la base de stock vigente del almacén (en la misma base) y en el maestro de productos. En la
    toma de una línea de plan, el SKU además se cuenta donde corresponde según la regla única de `sku_transfer`.
    """
    audit, line = lock_audit_line(line_id, db, ("EN_PROCESO",), "El SKU solo cambia de línea durante el conteo.", user=user,
                                  plan_wide=True)
    reason = plans.clean_reason(payload.reason, 5, "el motivo del cambio de línea")
    requested = plans.family_key(payload.family)
    current = line.snapshot_family or ""
    if requested == plans.family_key(current):
        raise HTTPException(400, f"El SKU ya pertenece a la línea {plans.family_name(current)}.")
    plan, plan_rows, own = sku_transfer.plan_context(db, audit, lock=True)
    if payload.new_line:
        option = dict(family=valid_new_family(payload.family, database_families(db, audit).values()), effect="RECLASIFICAR")
    else:
        option = next((item for item in family_options(db, audit, line)
                       if plans.family_key(item["family"]) == requested), None)
    if not option:
        raise HTTPException(404, "Elige una de las líneas registradas en la base de datos.")
    family, code, effect = option["family"], line.snapshot_code, option["effect"]

    # Base central: la misma base de stock del almacén y el maestro de productos.
    product = db.get(models.Product, line.product_id)
    if product:
        families.record_change(db, product, family, reason, f"Toma {audit.number}", user.username, previous=current)
    stock_rows = sku_transfer.set_central_family(db, audit, product, code, family)
    # Si el SKU no estaba en la base, se registra allí con su línea.
    registered = not stock_rows and sku_transfer.register_stock_sku(db, audit, line, family)
    trace = (f"{code}: línea {plans.family_name(current)} → {family}{' (línea nueva)' if payload.new_line else ''}. Motivo: {reason}. "
             + (f"Base de stock vigente actualizada ({stock_rows} {'registro' if stock_rows == 1 else 'registros'})."
                if stock_rows else "SKU registrado en la base de stock vigente." if registered
                else "La ubicación no tiene base de stock vigente."))
    moved = f"{code} pasó a la línea {'nueva ' if payload.new_line else ''}{family}"
    if registered and not has_stock(line.system_qty):
        warning = " Quedó en la base del almacén sin stock: el inventario lo tomará cuando tenga stock."
    elif not stock_rows and not registered:
        warning = " Esta ubicación no tiene base de stock vigente: la línea solo quedó en el maestro de productos."
    else:
        warning = ""
    result = {"effect": effect, "stock_rows": stock_rows, "registered": registered, "audit_annulled": False}

    if effect == "RECLASIFICAR":
        line.snapshot_family = family
        db.add(models.AuditLog(audit_id=audit.id, audit_line_id=line.id, actor=user.username, action="CAMBIAR_LINEA",
                               details=trace + (" Se sigue contando en esta toma." if plan else "")))
        if plan:
            plans.log(db, plan, "SKU_RECLASIFICADO", f"{trace} Se cuenta en la toma {audit.number}.", actor=user.username, line=own)
        db.commit()
        db.refresh(line)
        return result | {"line": line_out(line),
                         "message": f"{moved}{' y se cuenta en esta toma' if plan else ''}.{warning}"}

    # El SKU deja esta toma: la línea que se cuenta descuenta su SKU y su valorizado.
    for field, value in (("physical_qty", payload.physical_qty), ("reason", payload.count_reason), ("condition", payload.condition),
                         ("notes", payload.notes), ("location_code", payload.location_code), ("lot", payload.lot)):
        if value is not None:
            setattr(line, field, value.strip() if isinstance(value, str) else value)
    sku_transfer.shift_plan_line(own, line, -1)
    kind, target_line, target = sku_transfer.destination(db, plan_rows, family, lock=True)
    outcome = sku_transfer.receive(db, kind, plan, target_line, audit, target, line, actor=user.username,
                                   detail=f"{trace} Viene de la toma {audit.number}.")
    if kind != "CONTEO":
        sku_transfer.detach_history(db, line)
        db.delete(line)
    db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action="CAMBIAR_LINEA",
                           details=f"{trace} Salió de la toma: {outcome}."))
    plans.log(db, plan, "SKU_RECLASIFICADO", f"{trace} Salió de la toma {audit.number}: {outcome}.", actor=user.username, line=own)
    annulled = sku_transfer.close_if_empty(db, audit, own, plan, code, family, user.username)
    db.commit()
    return result | {"line": None, "audit_annulled": annulled,
                     "message": f"{moved}: {outcome}.{warning}"
                     + (sku_transfer.EMPTY_LINE_NOTE.format(family=own.family) if annulled and own else "")}


# ---------- Traer un SKU de otra línea a la toma ----------

@app.get("/api/audits/{audit_id}/products/{product_id}/origin")
def product_origin(audit_id: int, product_id: int, db: Session = Depends(get_db)):
    """Qué pasará al agregar un SKU del maestro a la toma: de qué línea sale, y si alguien ya lo cuenta."""
    audit, product = db.get(models.Audit, audit_id), db.get(models.Product, product_id)
    if not audit or not product:
        raise HTTPException(404, "Auditoría o producto no encontrado.")
    origin = sku_transfer.bring_origin(db, audit, product)
    own, source, owner = origin["own"], origin["source"], origin["source_audit"]
    foreign = bool(own) and plans.family_key(origin["family"]) != plans.family_key(own.family)
    last = bool(source) and db.scalar(select(func.count()).select_from(models.AuditLine)
                                      .where(models.AuditLine.audit_id == owner.id)) == 1
    registered = origin["registered"]
    return {"line": own.family if own else None, "family": origin["family"], "kind": origin["kind"],
            "can_bring": foreign or source is not None, "system_qty": origin["system_qty"],
            "in_base": bool(origin["rows"]), "last_sku": last,
            # Lo registrado en la otra línea, para contrastarlo antes de traerlo.
            "registered": {field: getattr(registered, field) for field in sku_transfer.CARRIED_FIELDS}
            | {"by": owner.responsible if owner else registered.counted_by} if registered else None,
            "stock_location": origin["rows"][-1].location_code if origin["rows"] else "",
            "stock_lot": origin["rows"][-1].lot if origin["rows"] else "",
            "source_line": origin["source_line"].family if origin["source_line"] else None,
            "audit_number": owner.number if owner else None, "responsible": owner.responsible if owner else None}


@app.post("/api/audits/{audit_id}/bring", status_code=201)
def bring_product(audit_id: int, payload: schemas.AuditBringIn, db: Session = Depends(get_db),
                  user: models.User = Depends(require_current_user)):
    """Trae un SKU de otra línea a la que se está contando: cambia su línea en la base central y en el maestro, y sale de
    la toma o de la línea pendiente donde estaba. Si su stock ya se contó en otra toma, aquí entra sin stock de sistema."""
    audit = lock_audit(audit_id, db, ("EN_PROCESO",), "La auditoría no está abierta para conteo.", user=user, plan_wide=True)
    reason = plans.clean_reason(payload.reason, 5, "el motivo para traer el SKU")
    product = db.get(models.Product, payload.product_id, with_for_update=True)
    if not product:
        raise HTTPException(404, "Producto no encontrado.")
    if db.scalars(select(models.AuditLine.id).where(models.AuditLine.audit_id == audit_id,
                                                    models.AuditLine.product_id == product.id).with_for_update()).first():
        raise HTTPException(409, "El producto ya tiene una línea en esta auditoría.")
    origin = sku_transfer.bring_origin(db, audit, product, lock=True)
    plan, own, source, owner = origin["plan"], origin["own"], origin["source"], origin["source_audit"]
    if not own:
        raise HTTPException(409, "Solo se traen SKU de otra línea en el inventario por líneas. En esta toma agrégalo directamente.")
    if payload.kind and payload.kind != origin["kind"]:
        raise HTTPException(409, sku_transfer.CHANGED)
    if source is None and plans.family_key(origin["family"]) == plans.family_key(own.family):
        raise HTTPException(409, f"El SKU ya pertenece a la línea {own.family}: agrégalo directamente.")

    code, family, rows, source_line = product.code, own.family, origin["rows"], origin["source_line"]
    stock_rows = sku_transfer.set_central_family(db, audit, product, code, family)
    trace = f"{code}: línea {origin['family']} → {family}. Motivo: {reason}."
    annulled = False
    if source is not None:
        previous = source.physical_qty
        sku_transfer.shift_plan_line(source_line, source, -1)
        # Viene con lo registrado en la otra toma; lo contrastado aquí lo reemplaza.
        row = sku_transfer.move_line(db, source, audit, family, actor=user.username)
        if payload.physical_qty is not None and payload.physical_qty != previous:
            sku_transfer.set_count(db, audit, row, payload.physical_qty, user.username)
        for field in ("location_code", "lot", "notes"):
            value = getattr(payload, field)
            if value is not None:
                setattr(row, field, value.strip())
        fate = "" if previous is None else f" Su conteo de {previous:g} pasó con el SKU."
        db.add(models.AuditLog(audit_id=owner.id, actor=user.username, action="SKU_EXTRAIDO",
                               details=f"{trace} Salió de esta toma hacia {audit.number} ({audit.responsible}).{fate}"))
        came = f"salió de la toma {owner.number} ({owner.responsible})"
        annulled = sku_transfer.close_if_empty(db, owner, source_line, plan, code, family, user.username)
    else:
        carried = sku_transfer.carried_count(db, plan.id, product.id, take=True) if origin["kind"] == "PENDIENTE" else None
        previous = carried.physical_qty if carried else None

        def value_of(field):
            value = getattr(payload, field)
            return (value if value is not None else getattr(carried, field) if carried else "").strip()

        quantity = previous if payload.physical_qty is None else payload.physical_qty
        extras = schemas.AuditLineIn(product_id=product.id, physical_qty=quantity, notes=value_of("notes"),
                                     location_code=value_of("location_code"), lot=value_of("lot"),
                                     reason=carried.reason if carried and quantity == previous else "")
        row = append_count_line(db, audit, product, extras, origin["system_qty"], user.username)
        if carried:
            row.condition = carried.condition
        if rows:
            stock_line = rows[-1]
            row.snapshot_unit, row.snapshot_unit_cost = stock_line.unit, stock_line.unit_cost
            row.snapshot_currency = stock_line.currency
            row.location_code = row.location_code or stock_line.location_code or ""
            row.lot = row.lot or stock_line.lot or ""
        if origin["kind"] == "PENDIENTE":
            sku_transfer.shift_plan_line(source_line, row, -1)
            came = f"ya no se contará en la línea {source_line.family}"
        elif origin["kind"] == "CONTADA":
            came = f"su stock ya se contó en {owner.number}: aquí entra como sobrante"
        else:
            came = "no estaba en otra toma del plan"
    if not stock_rows:
        sku_transfer.register_stock_sku(db, audit, row, family)
    sku_transfer.shift_plan_line(own, row, 1)
    contrast = "" if previous is None else f" Conteo recibido {previous:g}, contrastado {row.physical_qty:g}."
    db.add(models.AuditLog(audit_id=audit.id, audit_line_id=row.id, actor=user.username, action="TRAER_SKU",
                           details=f"{trace} Entró a esta toma: {came}. Stock de sistema {row.system_qty:g}.{contrast}"))
    plans.log(db, plan, "SKU_RECLASIFICADO", f"{trace} Entró a la toma {audit.number}: {came}.", actor=user.username, line=own)
    db.commit()
    db.refresh(row)
    return {"line": line_out(row), "kind": origin["kind"], "stock_rows": stock_rows, "source_annulled": annulled,
            "message": f"{code} pasó a la línea {family} y está en esta toma: {came}."
            + (sku_transfer.EMPTY_LINE_NOTE.format(family=source_line.family) if annulled else "")}


@app.get("/api/audits/{audit_id}/changes")
def audit_transfer_changes(audit_id: int, after: int | None = None, db: Session = Depends(get_db)):
    """SKU que otra toma envió a esta o se llevó de ella desde el evento `after`. Sin `after`, solo el último evento."""
    audit = db.get(models.Audit, audit_id)
    if not audit:
        raise HTTPException(404, "Auditoría no encontrada.")
    last = db.scalar(select(func.max(models.AuditLog.id)).where(models.AuditLog.audit_id == audit_id)) or 0
    events = [] if after is None or last <= after else db.scalars(select(models.AuditLog).where(
        models.AuditLog.audit_id == audit_id, models.AuditLog.id > after, models.AuditLog.id <= last,
        models.AuditLog.action.in_(("RECIBIR_SKU", "SKU_EXTRAIDO"))).order_by(models.AuditLog.id)).all()
    counted = dict(db.execute(select(models.AuditLine.id, models.AuditLine.physical_qty).where(
        models.AuditLine.id.in_([event.audit_line_id for event in events if event.audit_line_id]))).all()) if events else {}
    return {"last": last, "status": audit.status,
            "events": [{"id": event.id, "action": event.action, "code": event.details.split(":", 1)[0],
                        "counted_qty": counted.get(event.audit_line_id)} for event in events]}


@app.post("/api/audits/{audit_id}/import-base")
def import_audit_base(audit_id: int, file: UploadFile = File(...), db: Session = Depends(get_db),
                      user: models.User = Depends(require_current_user)):
    try:
        ws=load_workbook(BytesIO(file.file.read()),data_only=True).active
    except Exception as ex: raise HTTPException(400,f'Error en base de auditoría: {ex}')
    lock_audit(audit_id,db,("EN_PROCESO",),'La auditoría no está abierta',user=user)
    try:
        headers=[str(c.value or '').strip().lower() for c in ws[1]]
        aliases={'code':['code','codigo','código'],'description':['description','descripcion','descripción'],'family':['family','familia','linea','línea'],'unit':['unit','unidad'],'qty':['system_qty','cantidad sistema','cantidad','stock'],'cost':['unit_cost','costo','cost','costo unitario']}
        idx={k:next((headers.index(a) for a in v if a in headers),None) for k,v in aliases.items()}
        if idx['code'] is None or idx['qty'] is None: raise ValueError('La base debe incluir Código y Cantidad sistema; Descripción, Unidad y Línea son recomendadas.')
        added=skipped=errors=0; new_codes=set()
        for rownum,row in enumerate(ws.iter_rows(min_row=2,values_only=True),2):
            code=str(row[idx['code']] or '').strip(); qty=row[idx['qty']]
            if not code or qty is None: continue
            try:
                qty=float(qty)
                if not math.isfinite(qty): raise ValueError('Cantidad inválida')
                if not has_stock(qty): skipped+=1; continue  # Solo se cuentan los SKU con stock.
                product=db.scalar(select(models.Product).where(models.Product.code==code))
                desc=str((row[idx['description']] if idx['description'] is not None else None) or (product.description if product else '')).strip()
                if not product and not desc: skipped+=1; continue
                if code in new_codes: skipped+=1; continue
                family=str(row[idx['family']] or (product.family if product else '') if idx['family'] is not None else (product.family if product else '')).strip()
                if product and system_family(product): family=system_family(product)  # la línea del sistema manda
                unit=str(row[idx['unit']] or (product.unit if product else 'UND') if idx['unit'] is not None else (product.unit if product else 'UND')).strip()
                cost=None
                if idx['cost'] is not None and row[idx['cost']] not in (None,''):
                    cost=float(row[idx['cost']])
                elif product and product.unit_cost not in (None,0): cost=float(product.unit_cost)
                if cost is not None and not math.isfinite(cost): raise ValueError("Costo no finito")
                if product is None:
                    product=models.Product(code=code,description=desc,family=family,unit=unit,unit_cost=cost or 0)
                    db.add(product); db.flush()
                exists=db.scalar(select(models.AuditLine).where(models.AuditLine.audit_id==audit_id,models.AuditLine.product_id==product.id))
                if exists: skipped+=1; continue
                db.add(models.AuditLine(audit_id=audit_id,product_id=product.id,system_qty=float(qty),snapshot_code=code,snapshot_description=desc,snapshot_family=family,snapshot_unit=unit,snapshot_unit_cost=cost,snapshot_currency=product.currency or "PEN"))
                db.flush()
                new_codes.add(code)
                added+=1
            except Exception:
                errors+=1
        db.add(models.AuditLog(audit_id=audit_id,actor=user.username,action='IMPORTAR_BASE',details=f'{added} líneas agregadas; {skipped} omitidas; {errors} filas con error')); db.commit()
        return {'added':added,'skipped':skipped,'errors':errors,'costs_included':idx['cost'] is not None}
    except Exception as ex: db.rollback(); raise HTTPException(400,f'Error en base de auditoría: {ex}')

@app.post("/api/audits/{audit_id}/import-costs")
def import_audit_costs(audit_id: int, file: UploadFile = File(...), db: Session = Depends(get_db),
                       user: models.User = Depends(require_current_user)):
    try:
        ws=load_workbook(BytesIO(file.file.read()),data_only=True).active
    except Exception as ex: raise HTTPException(400,f'Error al importar costos: {ex}')
    audit=lock_audit(audit_id,db,('EN_PROCESO','CIERRE'),'Solo se pueden completar costos antes del cierre',user=user)
    try:
        headers=[str(c.value or '').strip().lower() for c in ws[1]]
        codeidx=next((headers.index(x) for x in ['code','codigo','código'] if x in headers),None)
        costidx=next((headers.index(x) for x in ['unit_cost','costo','cost','costo unitario','valor unitario'] if x in headers),None)
        if codeidx is None or costidx is None: raise ValueError('El archivo de costos debe incluir Código y Costo unitario.')
        updated=missing=skipped=0
        lines=db.scalars(select(models.AuditLine).where(models.AuditLine.audit_id==audit_id)).all()
        bycode={l.snapshot_code or db.get(models.Product,l.product_id).code:l for l in lines}
        for row in ws.iter_rows(min_row=2,values_only=True):
            code=str(row[codeidx] or '').strip(); cost=row[costidx]
            if not code or cost in (None,''): continue
            line=bycode.get(code)
            cost=float(cost)
            if not math.isfinite(cost): raise ValueError(f"Costo no finito para {code}")
            if not line:
                missing+=1
            elif audit.status == 'CIERRE' and line.snapshot_unit_cost is not None:
                skipped+=1
            else:
                line.snapshot_unit_cost=cost; updated+=1
        db.add(models.AuditLog(audit_id=audit_id,actor=user.username,action='IMPORTAR_COSTOS',details=f'{updated} líneas valorizadas; {missing} códigos no encontrados en la base de auditoría'))
        db.commit(); return {'updated':updated,'not_found':missing,'skipped':skipped}
    except Exception as ex: db.rollback(); raise HTTPException(400,f'Error al importar costos: {ex}')

@app.put("/api/audit-lines/{line_id}")
def update_audit_line(line_id:int,payload:schemas.AuditLineUpdate,db:Session=Depends(get_db),
                      user:models.User=Depends(require_current_user)):
    audit,line=lock_audit_line(line_id,db,("EN_PROCESO",),'Auditoría cerrada',user=user)
    if payload.count_confirmed and payload.physical_qty != line.system_qty:
        raise HTTPException(400, "La conformidad solo se puede marcar si el conteo coincide con el sistema.")
    reason = "" if payload.count_confirmed else payload.reason.strip()
    if payload.physical_qty < line.system_qty and not reason:
        reason="FALTANTE"
    elif payload.physical_qty > line.system_qty and not reason:
        reason="SOBRANTE"
    previous_qty = line.physical_qty
    line.physical_qty=payload.physical_qty; line.reason=reason; line.notes=payload.notes
    line.condition=payload.condition
    line.count_confirmed = payload.count_confirmed if payload.count_confirmed is not None else (
        line.count_confirmed and payload.physical_qty == line.system_qty
    )
    for field in ("location_code", "lot", "aisle", "shelf"):
        value = getattr(payload, field)
        if value is not None:
            setattr(line, field, value.strip())
    db.add(models.AuditLog(audit_id=audit.id, audit_line_id=line.id, actor=user.username,
        action='ACTUALIZAR_CONTEO',
        details=f'{line.snapshot_code}: conteo {previous_qty if previous_qty is not None else "pendiente"} → {payload.physical_qty}; condición {payload.condition}; motivo {reason}; conformidad {"sí" if line.count_confirmed else "no"}'))
    db.commit(); db.refresh(line)
    result=schemas.AuditLineOut.model_validate(line).model_dump(); result['difference']=line.physical_qty-line.system_qty
    result['eri']=100 if line.physical_qty == line.system_qty else 0
    return result

@app.put("/api/audit-lines/{line_id}/reconciliation")
def update_audit_line_reconciliation(line_id: int, payload: schemas.AuditLineReconciliationUpdate,
                                     db: Session = Depends(get_db),
                                     user: models.User = Depends(require_current_user)):
    audit, line = lock_audit_line(line_id, db, ("CONCILIACION",),
                                  "La decisión solo se puede editar durante la conciliación", user=user)
    ensure_second_count_done(audit)
    if line.physical_qty is None:
        raise HTTPException(409, "No se puede conciliar un producto sin conteo físico")

    reason = payload.reason.strip()
    if payload.physical_qty is not None:
        line.physical_qty = payload.physical_qty
    if payload.lot is not None:
        line.lot = payload.lot.strip()
    if line.physical_qty != line.system_qty and not reason:
        raise HTTPException(400, "Selecciona un resultado para la diferencia antes de guardar")
    condition = "FALLADO" if reason.upper() in ("FALLA DE FABRICA", "FALLA DE FÁBRICA") else payload.condition
    previous_reason = line.reason or "sin clasificación"
    previous_condition = line.condition or "NORMAL"
    line.reason = reason
    line.condition = condition
    line.notes = payload.notes
    db.add(models.AuditLog(
        audit_id=audit.id,
        audit_line_id=line.id,
        actor=user.username,
        action="CONCILIAR_LINEA",
        details=f"{line.snapshot_code}: resultado {previous_reason} → {reason or 'sin clasificación'}; condición {previous_condition} → {condition}; observación actualizada",
    ))
    db.commit()
    db.refresh(line)
    result = schemas.AuditLineOut.model_validate(line).model_dump()
    result["difference"] = line.physical_qty - line.system_qty
    result["eri"] = 100 if line.physical_qty == line.system_qty else 0
    return result

@app.post("/api/audits/{audit_id}/complete-count")
def complete_audit_count(audit_id: int, payload: schemas.AuditCountBatch, db: Session = Depends(get_db),
                         user: models.User = Depends(require_current_user)):
    audit = lock_counting_audit(audit_id, db, user=user)

    lines = db.scalars(select(models.AuditLine).where(models.AuditLine.audit_id == audit_id)).all()
    if not lines:
        raise HTTPException(400, "La auditoría no contiene productos.")

    submitted_ids = [item.line_id for item in payload.lines]
    if len(submitted_ids) != len(set(submitted_ids)):
        raise HTTPException(400, "El conteo contiene líneas duplicadas.")
    lines_by_id = {line.id: line for line in lines}
    if any(line_id not in lines_by_id for line_id in submitted_ids):
        raise HTTPException(400, "Una o más líneas no pertenecen a esta auditoría.")
    for item in payload.lines:
        line = lines_by_id[item.line_id]
        if item.count_confirmed and item.physical_qty != line.system_qty:
            raise HTTPException(400, f"La conformidad de {line.snapshot_code} requiere que el conteo coincida con el sistema.")

    for item in payload.lines:
        line = lines_by_id[item.line_id]
        if item.physical_qty is None:
            line.physical_qty = None
            line.count_confirmed = False
            line.reason = ""
            line.condition = item.condition
            line.notes = item.notes
            for field in ("location_code", "lot", "aisle", "shelf"):
                value = getattr(item, field)
                if value is not None:
                    setattr(line, field, value.strip())
            continue
        reason = "" if item.count_confirmed else item.reason.strip()
        if item.physical_qty < line.system_qty and not reason:
            reason = "FALTANTE"
        elif item.physical_qty > line.system_qty and not reason:
            reason = "SOBRANTE"
        if line.physical_qty is None:
            record_initial_count(db, audit, line.id, item.physical_qty, user.username)
        line.physical_qty = item.physical_qty
        line.count_confirmed = item.count_confirmed if item.count_confirmed is not None else (
            line.count_confirmed and item.physical_qty == line.system_qty
        )
        line.reason = reason
        line.condition = item.condition
        line.notes = item.notes
        for field in ("location_code", "lot", "aisle", "shelf"):
            value = getattr(item, field)
            if value is not None:
                setattr(line, field, value.strip())

    counted = sum(line.physical_qty is not None for line in lines)
    pending = len(lines) - counted
    if payload.lines:
        confirmed = sum(lines_by_id[item.line_id].count_confirmed for item in payload.lines)
        db.add(models.AuditLog(audit_id=audit.id, actor=user.username,
            action="GUARDAR_CONTEO",
            details=f"Se procesaron {len(payload.lines)} líneas; {confirmed} conformidades registradas; {pending} productos pendientes"))
    if pending:
        db.commit()
        return {"status": audit.status, "complete": False, "lines": len(lines), "counted": counted, "pending": pending}

    audit.status = "CONCILIACION"
    db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action="CONTEO_COMPLETADO",
        details=count_done_detail(len(lines))))
    db.commit()
    return {"status": audit.status, "complete": True, "lines": len(lines), "counted": counted, "pending": 0,
            "differences": sum(line.physical_qty != line.system_qty for line in lines)}

def count_done_detail(lines: int) -> str:
    return f"Conteo completo; {lines} productos pasan a conciliación"


# ---------- Segundo conteo: verificación cruzada de las diferencias antes de conciliar ----------
#
# Al completar el primer conteo se puede volver a contar solo lo que no cuadró. Mientras está abierto, `physical_qty`
# conserva el primer conteo; al guardarlo, la segunda cantidad pasa a ser la física y la primera queda en
# `first_count_qty` para contrastarlas. Es opcional y se hace una sola vez por toma.


def ensure_second_count_done(audit: models.Audit):
    if audit.second_count_status == "ABIERTO":
        raise HTTPException(409, "Hay un segundo conteo en curso. Guárdalo o cancélalo antes de continuar.")


def second_count_summary(db: Session, audit: models.Audit, lines) -> dict:
    """Estado del segundo conteo: DISPONIBLE, ABIERTO, CERRADO o vacío si no corresponde."""
    status = audit.second_count_status or ""
    differences = sum(line.physical_qty is not None and line.physical_qty != line.system_qty for line in lines)
    if not status and differences and audit.status == "CONCILIACION" and not reconciliation_started(db, audit.id):
        status = "DISPONIBLE"
    verified = [line for line in lines if line.first_count_qty is not None]
    first = db.execute(select(models.AuditLog.actor, models.AuditLog.created_at).where(
        models.AuditLog.audit_id == audit.id, models.AuditLog.action == "CONTEO_COMPLETADO")
        .order_by(models.AuditLog.id.desc()).limit(1)).first() if status else None
    return {
        "status": status, "differences": differences, "lines": len(verified),
        "counted": sum(line.second_count_qty is not None for line in verified),
        "by": audit.second_count_by or "", "at": as_utc(audit.second_count_at).isoformat() if audit.second_count_at else None,
        "first_by": first.actor if first else "", "first_at": as_utc(first.created_at).isoformat() if first else None,
    }


def reconciliation_started(db: Session, audit_id: int) -> bool:
    return db.scalar(select(models.AuditLog.id).where(
        models.AuditLog.audit_id == audit_id, models.AuditLog.action == "CONCILIAR_LINEA").limit(1)) is not None


def lock_second_count(audit_id: int, db: Session, *, user: models.User):
    audit = lock_audit(audit_id, db, ("CONCILIACION",),
                       "El segundo conteo se realiza después del primer conteo y antes de conciliar.", user=user)
    if audit.second_count_status != "ABIERTO":
        raise HTTPException(409, "No hay un segundo conteo en curso en esta toma.")
    lines = db.scalars(select(models.AuditLine).where(models.AuditLine.audit_id == audit_id,
                                                      models.AuditLine.first_count_qty.is_not(None))).all()
    return audit, lines


def store_second_count(lines, payload: schemas.SecondCountBatch):
    by_id = {line.id: line for line in lines}
    ids = [item.line_id for item in payload.lines]
    if len(ids) != len(set(ids)):
        raise HTTPException(400, "El segundo conteo contiene productos repetidos.")
    if any(line_id not in by_id for line_id in ids):
        raise HTTPException(400, "Algún producto no forma parte del segundo conteo.")
    for item in payload.lines:
        by_id[item.line_id].second_count_qty = item.quantity
        by_id[item.line_id].second_count_notes = item.notes.strip()


@app.post("/api/audits/{audit_id}/second-count")
def start_second_count(audit_id: int, db: Session = Depends(get_db),
                       user: models.User = Depends(require_current_user)):
    audit = lock_audit(audit_id, db, ("CONCILIACION",),
                       "El segundo conteo se realiza después del primer conteo y antes de conciliar.", user=user)
    if audit.second_count_status:
        raise HTTPException(409, "El segundo conteo ya está en curso." if audit.second_count_status == "ABIERTO"
                            else "Esta toma ya tiene su segundo conteo.")
    if reconciliation_started(db, audit.id):
        raise HTTPException(409, "La conciliación ya tiene decisiones registradas: el segundo conteo se realiza antes de conciliar.")
    lines = db.scalars(select(models.AuditLine).where(models.AuditLine.audit_id == audit_id)).all()
    differences = [line for line in lines if line.physical_qty is not None and line.physical_qty != line.system_qty]
    if not differences:
        raise HTTPException(409, "No hay productos con diferencia para un segundo conteo.")
    for line in differences:
        line.first_count_qty, line.second_count_qty, line.second_count_notes = line.physical_qty, None, ""
    audit.second_count_status = "ABIERTO"
    audit.second_count_by, audit.second_count_at = user.display_name or user.username, models.utcnow()
    db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action="SEGUNDO_CONTEO_INICIADO",
                           details=f"Segundo conteo de {len(differences)} productos con diferencia"))
    db.commit()
    return {"status": "ABIERTO", "lines": len(differences)}


@app.put("/api/audits/{audit_id}/second-count")
def save_second_count(audit_id: int, payload: schemas.SecondCountBatch, db: Session = Depends(get_db),
                      user: models.User = Depends(require_current_user)):
    """Guarda el avance sin tocar todavía las cantidades físicas de la toma."""
    _, lines = lock_second_count(audit_id, db, user=user)
    store_second_count(lines, payload)
    db.commit()
    return {"lines": len(lines), "counted": sum(line.second_count_qty is not None for line in lines)}


@app.post("/api/audits/{audit_id}/second-count/complete")
def complete_second_count(audit_id: int, payload: schemas.SecondCountBatch, db: Session = Depends(get_db),
                          user: models.User = Depends(require_current_user)):
    """Cierra el segundo conteo: su cantidad pasa a ser la física de cada producto verificado."""
    audit, lines = lock_second_count(audit_id, db, user=user)
    store_second_count(lines, payload)
    pending = sum(line.second_count_qty is None for line in lines)
    if pending:
        raise HTTPException(400, f"Faltan {pending} productos por contar en el segundo conteo.")
    result = {"lines": len(lines), "matched": 0, "confirmed": 0, "changed": 0}
    for line in lines:
        first, second = line.first_count_qty, line.second_count_qty
        result["matched" if second == line.system_qty else "confirmed" if second == first else "changed"] += 1
        # El motivo elegido en el primer conteo se conserva solo si la diferencia sigue siendo del mismo tipo.
        reason = automatic_reason(second, line.system_qty)
        if not (reason and reason == automatic_reason(first, line.system_qty) and (line.reason or "").strip()):
            line.reason = reason
        line.physical_qty = second
        note = (line.second_count_notes or "").strip()
        if note:
            line.notes = "\n".join(filter(None, [(line.notes or "").strip(), f"2.º conteo: {note}"]))
        db.add(models.AuditLog(audit_id=audit.id, audit_line_id=line.id, actor=user.username, action="SEGUNDO_CONTEO",
                               details=f"{line.snapshot_code}: primer conteo {first:g} → segundo conteo {second:g}; "
                                       f"sistema {line.system_qty:g}{f'; {note}' if note else ''}"))
    audit.second_count_status = "CERRADO"
    audit.second_count_by, audit.second_count_at = user.display_name or user.username, models.utcnow()
    db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action="SEGUNDO_CONTEO_COMPLETADO",
                           details=f"{len(lines)} productos verificados: {result['matched']} cuadran con el sistema, "
                                   f"{result['confirmed']} confirman la diferencia y {result['changed']} cambian de cantidad"))
    db.commit()
    return {"status": "CERRADO", **result}


@app.post("/api/audits/{audit_id}/second-count/cancel")
def cancel_second_count(audit_id: int, db: Session = Depends(get_db),
                        user: models.User = Depends(require_current_user)):
    """Descarta el segundo conteo en curso; la toma sigue con las cantidades del primero."""
    audit, lines = lock_second_count(audit_id, db, user=user)
    counted = sum(line.second_count_qty is not None for line in lines)
    for line in lines:
        line.first_count_qty = line.second_count_qty = None
        line.second_count_notes = ""
    audit.second_count_status, audit.second_count_by, audit.second_count_at = "", "", None
    db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action="SEGUNDO_CONTEO_CANCELADO",
                           details=f"Se descartó con {counted} de {len(lines)} productos contados; se mantiene el primer conteo"))
    db.commit()
    return {"status": ""}


def build_audit_valuation(lines):
    currencies = defaultdict(lambda: {
        "currency": "",
        "system_value": 0.0,
        "physical_value": 0.0,
        "difference_value": 0.0,
        "shortage_value": 0.0,
        "surplus_value": 0.0,
        "lines": 0,
    })
    unvalued = []
    for line in lines:
        cost = line.snapshot_unit_cost
        if cost is None or not math.isfinite(cost):
            unvalued.append({"code": line.snapshot_code or str(line.product_id), "description": line.snapshot_description})
            continue
        currency = (line.snapshot_currency or "PEN").upper()
        row = currencies[currency]
        row["currency"] = currency
        row["lines"] += 1
        system_value = line.system_qty * cost
        row["system_value"] += system_value
        if line.physical_qty is not None:
            physical_value = line.physical_qty * cost
            row["physical_value"] += physical_value
            row["difference_value"] += physical_value - system_value
            if line.physical_qty < line.system_qty:
                row["shortage_value"] += system_value - physical_value
            elif line.physical_qty > line.system_qty:
                row["surplus_value"] += physical_value - system_value
    by_currency = [
        {key: round(value, 2) if isinstance(value, float) else value for key, value in row.items()}
        for _, row in sorted(currencies.items())
    ]
    return {
        "complete": not unvalued,
        "unvalued_lines": unvalued,
        "by_currency": by_currency,
    }


@app.post("/api/audits/{audit_id}/prepare-close")
def prepare_audit_close(audit_id: int, db: Session = Depends(get_db),
                        user: models.User = Depends(require_current_user)):
    audit = lock_audit(audit_id, db, ("CONCILIACION",), "La auditoría debe estar en conciliación para preparar el cierre", user=user)
    ensure_second_count_done(audit)
    lines = db.scalars(select(models.AuditLine).where(models.AuditLine.audit_id == audit_id)).all()
    if not lines:
        raise HTTPException(400, "La auditoría no contiene productos")
    if any(line.physical_qty is None for line in lines):
        raise HTTPException(400, "Completa todos los conteos antes del cierre")
    if any(line.physical_qty != line.system_qty and not (line.reason or "").strip() for line in lines):
        raise HTTPException(400, "Todas las diferencias deben tener un motivo")
    audit.status = "CIERRE"
    db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action="CONCILIACION_COMPLETADA",
        details=f"Conciliación aprobada; {len(lines)} productos pasan a cierre"))
    db.commit()
    return {"status": audit.status, "valuation": build_audit_valuation(lines)}


@app.post("/api/audits/{audit_id}/close")
def close_audit(audit_id:int,db:Session=Depends(get_db),user:models.User=Depends(require_current_user)):
    audit=lock_audit(audit_id,db,('CIERRE',),'La auditoría debe completar la conciliación y preparar su cierre',user=user)
    lines=db.scalars(select(models.AuditLine).where(models.AuditLine.audit_id==audit_id)).all()
    if not lines: raise HTTPException(400,'La auditoría no contiene líneas')
    if any(x.physical_qty is None for x in lines): raise HTTPException(400,'Completa todos los conteos antes del cierre')
    if any(x.physical_qty != x.system_qty and not (x.reason or '').strip() for x in lines):
        raise HTTPException(400,'Todas las diferencias deben tener un motivo')
    valuation=build_audit_valuation(lines)
    if not valuation["complete"]:
        raise HTTPException(409,f"Completa los costos unitarios de {len(valuation['unvalued_lines'])} productos para cerrar con valorizado.")
    audit.status='CERRADO'; audit.closed_at=models.utcnow()
    audit.closed_valuation_json=json.dumps(valuation,ensure_ascii=False)
    db.add(models.AuditLog(audit_id=audit_id,actor=user.username,action='CIERRE',
        details=f"Cierre con {len(lines)} líneas; valorizado por moneda: {json.dumps(valuation['by_currency'],ensure_ascii=False)}"))
    plans.on_tramo_closed(db, audit, user.display_name or user.username)
    db.commit()
    return {'status':'CERRADO','lines':len(lines),'valuation':valuation}

@app.get('/api/audits/{audit_id}/history')
def audit_history(audit_id: int, db: Session = Depends(get_db)):
    if not db.get(models.Audit, audit_id): raise HTTPException(404,'Auditoría no encontrada')
    logs=db.scalars(select(models.AuditLog).where(models.AuditLog.audit_id==audit_id).order_by(models.AuditLog.created_at.desc())).all()
    return [{'id':r.id,'audit_line_id':r.audit_line_id,'actor':r.actor,'action':r.action,'details':r.details,'created_at':as_utc(r.created_at).isoformat()} for r in logs]

@app.get("/api/audits/{audit_id}/summary")
def audit_summary(audit_id:int,db:Session=Depends(get_db)):
    audit=db.get(models.Audit,audit_id)
    if not audit: raise HTTPException(404,'Auditoría no encontrada')
    lines=db.scalars(select(models.AuditLine).where(models.AuditLine.audit_id==audit_id)).all()
    counted=[x for x in lines if x.physical_qty is not None]
    perfect=sum(1 for x in counted if x.physical_qty==x.system_qty)
    shortage_lines=[x for x in counted if x.physical_qty < x.system_qty]
    surplus_lines=[x for x in counted if x.physical_qty > x.system_qty]
    factory_lines=[x for x in counted if x.condition == "FALLADO" or (x.reason or '').strip().upper() in ('FALLA DE FABRICA','FALLA DE FÁBRICA')]
    valuation=json.loads(audit.closed_valuation_json) if audit.closed_valuation_json else build_audit_valuation(lines)
    evaluation=evaluations.finished_evaluation(db, audit_id=audit_id)
    evaluation_summary={"id":evaluation.id,"score_percent":evaluation.score_percent,"observations":evaluation.observations} if evaluation else None
    return {'second_count':second_count_summary(db,audit,lines),'lines':len(lines),'counted':len(counted),'perfect_lines':perfect,'eri':(perfect/len(counted)*100 if counted else 0),'surplus':sum(max(0,x.physical_qty-x.system_qty) for x in counted),'shortage':sum(max(0,x.system_qty-x.physical_qty) for x in counted),'pending':len(lines)-len(counted),'valuation':valuation,'evaluation':evaluation_summary,'closed_at':audit.closed_at.isoformat() if audit.closed_at else None,'shortage_pct':(len(shortage_lines)/len(counted)*100 if counted else 0),'surplus_pct':(len(surplus_lines)/len(counted)*100 if counted else 0),'factory_failure_pct':(len(factory_lines)/len(counted)*100 if counted else 0),'factory_failure_lines':len(factory_lines),'shortage_lines':len(shortage_lines),'surplus_lines':len(surplus_lines)}

@app.get("/api/audits/summaries")
def audit_summaries(db: Session = Depends(get_db)):
    counted = models.AuditLine.physical_qty.is_not(None)
    shortage = and_(counted, models.AuditLine.physical_qty < models.AuditLine.system_qty)
    surplus = and_(counted, models.AuditLine.physical_qty > models.AuditLine.system_qty)
    reason = func.upper(func.trim(func.coalesce(models.AuditLine.reason, "")))
    factory_failure = and_(
        counted,
        or_(
            models.AuditLine.condition == "FALLADO",
            reason.in_(("FALLA DE FABRICA", "FALLA DE FÁBRICA")),
        ),
    )
    rows = db.execute(select(
        models.AuditLine.audit_id,
        func.count().label("lines"),
        func.sum(case((counted, 1), else_=0)).label("counted"),
        func.sum(case((and_(counted, models.AuditLine.physical_qty == models.AuditLine.system_qty), 1), else_=0)).label("perfect_lines"),
        func.sum(case((shortage, 1), else_=0)).label("shortage_lines"),
        func.sum(case((surplus, 1), else_=0)).label("surplus_lines"),
        func.sum(case((factory_failure, 1), else_=0)).label("factory_failure_lines"),
    ).group_by(models.AuditLine.audit_id)).all()
    return [{
        "audit_id": row.audit_id,
        "lines": row.lines,
        "counted": row.counted or 0,
        "perfect_lines": row.perfect_lines or 0,
        "pending": row.lines - (row.counted or 0),
        "eri": (row.perfect_lines or 0) / row.counted * 100 if row.counted else 0,
        "shortage_lines": row.shortage_lines or 0,
        "surplus_lines": row.surplus_lines or 0,
        "factory_failure_lines": row.factory_failure_lines or 0,
    } for row in rows]

@app.get("/api/audits/dashboard")
def audits_dashboard(warehouse_id: int | None = None, subwarehouse_id: int | None = None,
                    period: str | None = None, responsible: str | None = None,
                    date_from: date | None = None, date_to: date | None = None,
                    db: Session = Depends(get_db)):
    audit_stmt = select(models.Audit).where(models.Audit.status != ANNULLED)
    if warehouse_id is not None:
        audit_stmt = audit_stmt.where(models.Audit.warehouse_id == warehouse_id)
    if subwarehouse_id is not None:
        audit_stmt = audit_stmt.where(models.Audit.subwarehouse_id == subwarehouse_id)
    if period:
        audit_stmt = audit_stmt.where(models.Audit.period == period)
    if responsible:
        audit_stmt = audit_stmt.where(models.Audit.responsible == responsible)
    if date_from:
        audit_stmt = audit_stmt.where(models.Audit.created_at >= datetime.combine(date_from, time.min, timezone.utc))
    if date_to:
        audit_stmt = audit_stmt.where(models.Audit.created_at < datetime.combine(date_to + timedelta(days=1), time.min, timezone.utc))
    audits = db.scalars(audit_stmt.order_by(models.Audit.created_at.desc())).all()
    audit_by_id = {audit.id: audit for audit in audits}
    lines = db.scalars(select(models.AuditLine).where(
        models.AuditLine.audit_id.in_(audit_by_id)
    )).all() if audit_by_id else []

    states = {"EN_PROCESO": 0, "CONCILIACION": 0, "CIERRE": 0, "CERRADO": 0}
    for audit in audits:
        state = "CERRADO" if audit.status in ("CERRADO", "CERRADA") else audit.status
        states[state] = states.get(state, 0) + 1

    counted = [line for line in lines if line.physical_qty is not None]
    exact = [line for line in counted if line.physical_qty == line.system_qty]
    shortages = [line for line in counted if line.physical_qty < line.system_qty]
    surpluses = [line for line in counted if line.physical_qty > line.system_qty]
    failed = [line for line in counted if line.condition == "FALLADO"]
    values_by_currency = defaultdict(float)
    reasons = defaultdict(int)
    families = defaultdict(lambda: {"family": "Sin línea", "counted": 0, "exact": 0, "shortages": 0, "surpluses": 0, "failed": 0})
    products_with_differences = defaultdict(lambda: {"code": "", "description": "", "audits": set(), "units": 0.0})
    warehouse_metrics = defaultdict(lambda: {"warehouse_id": 0, "audits": 0, "counted": 0, "exact": 0, "shortages": 0, "surpluses": 0})
    auditor_metrics = defaultdict(lambda: {"auditor": "", "counted": 0, "exact": 0})
    period_metrics = defaultdict(lambda: {"period": "", "counted": 0, "exact": 0})
    subwarehouse_metrics = defaultdict(lambda: {"subwarehouse_id": None, "subwarehouse_name": "Almacén principal", "counted": 0, "exact": 0})
    warehouse_names = {w.id: w.name for w in db.scalars(select(models.Warehouse)).all()}
    subwarehouse_names = {sub.id: sub.name for sub in db.scalars(select(models.Subwarehouse)).all()}
    for audit in audits:
        warehouse_metrics[audit.warehouse_id]["warehouse_id"] = audit.warehouse_id
        warehouse_metrics[audit.warehouse_id]["audits"] += 1
        sub_metric = subwarehouse_metrics[audit.subwarehouse_id or 0]
        sub_metric["subwarehouse_id"] = audit.subwarehouse_id
        if audit.subwarehouse_id:
            sub_metric["subwarehouse_name"] = subwarehouse_names.get(audit.subwarehouse_id, "Subalmacén")
    for line in lines:
        audit = audit_by_id[line.audit_id]
        if line.physical_qty is None:
            continue
        diff = line.physical_qty - line.system_qty
        family = line.snapshot_family or "Sin línea"
        family_metric = families[family]
        family_metric["family"] = family
        family_metric["counted"] += 1
        warehouse_metric = warehouse_metrics[audit.warehouse_id]
        warehouse_metric["counted"] += 1
        auditor_metric = auditor_metrics[audit.responsible]
        auditor_metric["auditor"] = audit.responsible
        auditor_metric["counted"] += 1
        sub_metric = subwarehouse_metrics[audit.subwarehouse_id or 0]
        sub_metric["counted"] += 1
        period_metric = period_metrics[audit.period]
        period_metric["period"] = audit.period
        period_metric["counted"] += 1
        if diff == 0:
            family_metric["exact"] += 1
            warehouse_metric["exact"] += 1
            auditor_metric["exact"] += 1
            period_metric["exact"] += 1
            sub_metric["exact"] += 1
        else:
            code = line.snapshot_code or str(line.product_id)
            product_metric = products_with_differences[code]
            product_metric["code"] = code
            product_metric["description"] = line.snapshot_description
            product_metric["audits"].add(audit.id)
            product_metric["units"] += abs(diff)
            reason = (line.reason or "Sin motivo").strip() or "Sin motivo"
            reasons[reason] += 1
            currency = line.snapshot_currency or "PEN"
            difference_value = abs(diff) * (line.snapshot_unit_cost or 0)
            values_by_currency[currency] += difference_value
            warehouse_values = warehouse_metric.setdefault("difference_value_by_currency", {})
            warehouse_values[currency] = warehouse_values.get(currency, 0) + difference_value
            if diff < 0:
                family_metric["shortages"] += 1
                warehouse_metric["shortages"] += 1
            else:
                family_metric["surpluses"] += 1
                warehouse_metric["surpluses"] += 1
        if line.condition == "FALLADO":
            family_metric["failed"] += 1

    def add_eri(rows):
        for row in rows:
            row["eri"] = round(row["exact"] / row["counted"] * 100, 2) if row["counted"] else 0
        return rows

    warehouse_rows = add_eri(list(warehouse_metrics.values()))
    for row in warehouse_rows:
        row["warehouse_name"] = warehouse_names.get(row["warehouse_id"], "")
    auditor_rows = add_eri(list(auditor_metrics.values()))
    period_rows = add_eri(list(period_metrics.values()))
    subwarehouse_rows = add_eri(list(subwarehouse_metrics.values()))
    family_rows = add_eri(list(families.values()))
    return {
        "audits": len(audits),
        "states": states,
        "lines": len(lines),
        "counted": len(counted),
        "pending": len(lines) - len(counted),
        "exact": len(exact),
        "shortage_lines": len(shortages),
        "surplus_lines": len(surpluses),
        "failed_lines": len(failed),
        "eri": round(len(exact) / len(counted) * 100, 2) if counted else 0,
        "difference_value_by_currency": dict(values_by_currency),
        "by_warehouse": sorted(warehouse_rows, key=lambda row: row["eri"]),
        "by_auditor": sorted(auditor_rows, key=lambda row: row["eri"]),
        "by_subwarehouse": sorted(subwarehouse_rows, key=lambda row: row["eri"]),
        "by_period": sorted(period_rows, key=lambda row: row["period"]),
        "by_family": sorted(family_rows, key=lambda row: row["counted"], reverse=True),
        "top_reasons": [{"reason": key, "count": value} for key, value in sorted(reasons.items(), key=lambda item: item[1], reverse=True)[:10]],
        "recurring_products": [
            {"code": item["code"], "description": item["description"], "audits": len(item["audits"]), "units": item["units"]}
            for item in sorted(products_with_differences.values(), key=lambda item: (len(item["audits"]), item["units"]), reverse=True)[:10]
        ],
    }

@app.get("/api/dashboard/analysis")
def dashboard_analysis(warehouse_id: int | None = None, period: str | None = None, db: Session = Depends(get_db)):
    """Economic and operational analysis for the 360 dashboard, scoped by warehouse."""
    audit_stmt = select(models.Audit).where(models.Audit.status != ANNULLED)
    if warehouse_id is not None:
        audit_stmt = audit_stmt.where(models.Audit.warehouse_id == warehouse_id)
    if period is not None:
        audit_stmt = audit_stmt.where(models.Audit.period == period)
    audits = db.scalars(audit_stmt).all()
    audit_ids = [a.id for a in audits]
    if not audit_ids:
        return {"warehouse_id": warehouse_id, "period": period, "top_shortages": [], "top_surpluses": [], "family_summary": [], "factory_failures": [], "valuation_by_currency": [], "counted_lines": 0, "eri_by_quantity": [], "eri_by_location": [], "eri_by_lot": []}
    lines = db.execute(select(models.AuditLine, models.Product)
                       .outerjoin(models.Product, models.Product.id == models.AuditLine.product_id)
                       .where(models.AuditLine.audit_id.in_(audit_ids))).all()
    shortage_items, surplus_items, family_map, factory_map = {}, {}, {}, {}
    quantity_map, location_map, lot_map = {}, {}, {}
    valuation_map = {}
    counted_lines = 0
    for line, product in lines:
        currency = (line.snapshot_currency or "PEN").upper()
        valuation = valuation_map.setdefault(currency, {
            "currency": currency, "system_value": 0, "physical_value": 0,
            "difference_value": 0, "shortage_value": 0, "surplus_value": 0,
            "lines": 0, "counted_lines": 0, "unvalued_lines": 0,
        })
        valuation["lines"] += 1
        cost = line.snapshot_unit_cost
        if cost is None or not math.isfinite(cost):
            valuation["unvalued_lines"] += 1
            cost = 0
        valuation["system_value"] += line.system_qty * cost
        if line.physical_qty is None:
            continue

        counted_lines += 1
        valuation["counted_lines"] += 1
        physical_value = line.physical_qty * cost
        valuation["physical_value"] += physical_value
        valuation["difference_value"] += physical_value - line.system_qty * cost
        diff = line.physical_qty - line.system_qty
        exact = diff == 0
        system_qty = abs(line.system_qty)
        if system_qty == 0:
            quantity_bucket = "0 unidades"
        elif system_qty <= 10:
            quantity_bucket = "1-10 unidades"
        elif system_qty <= 100:
            quantity_bucket = "11-100 unidades"
        else:
            quantity_bucket = "Más de 100 unidades"
        quantity_row = quantity_map.setdefault(quantity_bucket, {"bucket":quantity_bucket,"counted":0,"exact":0})
        location_row = location_map.setdefault(line.location_code or "Sin ubicación", {"location":line.location_code or "Sin ubicación","counted":0,"exact":0})
        lot_row = lot_map.setdefault(line.lot or "Sin lote", {"lot":line.lot or "Sin lote","counted":0,"exact":0})
        for row in (quantity_row, location_row, lot_row):
            row["counted"] += 1
            if exact:
                row["exact"] += 1
        code = line.snapshot_code or (product.code if product else str(line.product_id))
        desc = line.snapshot_description or (product.description if product else "Producto")
        family = line.snapshot_family or (product.family if product else "Sin línea") or "Sin línea"
        if diff < 0:
            valuation["shortage_value"] += -diff * cost
            key = (currency, code)
            item = shortage_items.setdefault(key, {"code":code,"description":desc,"family":family,"currency":currency,"units":0,"value":0})
            item["units"] += abs(diff); item["value"] += abs(diff)*cost
        elif diff > 0:
            valuation["surplus_value"] += diff * cost
            key = (currency, code)
            item = surplus_items.setdefault(key, {"code":code,"description":desc,"family":family,"currency":currency,"units":0,"value":0})
            item["units"] += diff; item["value"] += diff*cost
        fam = family_map.setdefault((currency, family),{"family":family,"currency":currency,"shortage_units":0,"shortage_value":0,"surplus_units":0,"surplus_value":0,"factory_lines":0,"counted_lines":0})
        fam["counted_lines"] += 1
        if diff < 0: fam["shortage_units"] += abs(diff); fam["shortage_value"] += abs(diff)*cost
        elif diff > 0: fam["surplus_units"] += diff; fam["surplus_value"] += diff*cost
        if (line.reason or "").strip().upper() in ("FALLA DE FABRICA","FALLA DE FÁBRICA"):
            fam["factory_lines"] += 1
            item = factory_map.setdefault((currency, code),{"code":code,"description":desc,"family":family,"currency":currency,"lines":0,"value":0})
            item["lines"] += 1; item["value"] += (line.physical_qty or 0)*cost
    for row in valuation_map.values():
        for field in ("system_value", "physical_value", "difference_value", "shortage_value", "surplus_value"):
            row[field] = round(row[field], 2)
    sortval=lambda x: x["value"]
    return {"warehouse_id":warehouse_id,"period":period,"counted_lines":counted_lines,
        "top_shortages":sorted(shortage_items.values(),key=sortval,reverse=True)[:10],
        "top_surpluses":sorted(surplus_items.values(),key=sortval,reverse=True)[:10],
        "family_summary":sorted(family_map.values(),key=lambda x:x["shortage_value"]+x["surplus_value"],reverse=True)[:10],
        "factory_failures":sorted(factory_map.values(),key=lambda x:x["lines"],reverse=True)[:10],
        "valuation_by_currency":sorted(valuation_map.values(),key=lambda x:x["currency"]),
        "eri_by_quantity":[{**row,"eri":round(row["exact"]/row["counted"]*100,2) if row["counted"] else 0} for row in quantity_map.values()],
        "eri_by_location":[{**row,"eri":round(row["exact"]/row["counted"]*100,2) if row["counted"] else 0} for row in sorted(location_map.values(),key=lambda x:x["location"])],
        "eri_by_lot":[{**row,"eri":round(row["exact"]/row["counted"]*100,2) if row["counted"] else 0} for row in sorted(lot_map.values(),key=lambda x:x["lot"])],
    }


# Auditoria: hallazgos, planes de acción y evidencias persistentes
AUDIT_UPLOADS = Path(__file__).resolve().parent.parent / "audit_uploads"
AUDIT_UPLOADS.mkdir(parents=True, exist_ok=True)

@app.get("/api/audit-findings")
def list_findings(db: Session = Depends(get_db)):
    rows=db.scalars(select(models.AuditFinding).order_by(models.AuditFinding.created_at.desc())).all()
    return [{"id":r.id,"warehouse_id":r.warehouse_id,"audit_id":r.audit_id,"evaluation_id":r.evaluation_id,"period":r.period,"title":r.title,"description":r.description,"severity":r.severity,"status":r.status,"owner":r.owner,"due_date":r.due_date,"created_at":r.created_at.isoformat()} for r in rows]

@app.post("/api/audit-findings",status_code=201)
def create_finding(payload:schemas.AuditFindingIn,db:Session=Depends(get_db)):
    if not db.get(models.Warehouse,payload.warehouse_id): raise HTTPException(404,"Almacén no encontrado")
    finding_audit = db.get(models.Audit,payload.audit_id) if payload.audit_id is not None else None
    if payload.audit_id is not None and not finding_audit: raise HTTPException(404,"Auditoría no encontrada")
    if finding_audit and finding_audit.status == ANNULLED: raise HTTPException(409,"La auditoría está anulada")
    if payload.evaluation_id is not None and not db.get(models.WarehouseEvaluation,payload.evaluation_id):
        raise HTTPException(404,"Evaluación no encontrada")
    r=models.AuditFinding(**payload.model_dump())
    db.add(r);db.commit();db.refresh(r);return {"id":r.id,"status":r.status}

@app.patch("/api/audit-findings/{fid}")
def update_finding(fid:int,payload:schemas.AuditFindingUpdate,db:Session=Depends(get_db)):
    r=db.get(models.AuditFinding,fid)
    if not r: raise HTTPException(404,"Hallazgo no encontrado")
    for k,v in payload.model_dump(exclude_unset=True,exclude_none=True).items(): setattr(r,k,v)
    db.commit();return {"id":r.id,"status":r.status}

@app.get("/api/audit-action-plans")
def list_action_plans(db:Session=Depends(get_db)):
    rows=db.scalars(select(models.AuditActionPlan).order_by(models.AuditActionPlan.created_at.desc())).all()
    return [{"id":r.id,"finding_id":r.finding_id,"action":r.action,"owner":r.owner,"due_date":r.due_date,"status":r.status,"progress":r.progress,"notes":r.notes} for r in rows]

@app.post("/api/audit-action-plans",status_code=201)
def create_action_plan(payload:schemas.AuditActionPlanIn,db:Session=Depends(get_db)):
    if not db.get(models.AuditFinding,payload.finding_id): raise HTTPException(404,"Hallazgo asociado no encontrado")
    r=models.AuditActionPlan(**payload.model_dump())
    db.add(r);db.commit();db.refresh(r);return {"id":r.id}

@app.patch("/api/audit-action-plans/{pid}")
def update_action_plan(pid:int,payload:schemas.AuditActionPlanUpdate,db:Session=Depends(get_db)):
    r=db.get(models.AuditActionPlan,pid)
    if not r: raise HTTPException(404,"Plan no encontrado")
    for k,v in payload.model_dump(exclude_unset=True,exclude_none=True).items(): setattr(r,k,v)
    db.commit();return {"id":r.id,"status":r.status}

@app.get("/api/audit-evidence")
def list_evidence(db:Session=Depends(get_db)):
    rows=db.scalars(select(models.AuditEvidence).order_by(models.AuditEvidence.created_at.desc())).all()
    return [{"id":r.id,"finding_id":r.finding_id,"audit_id":r.audit_id,"audit_line_id":r.audit_line_id,"warehouse_id":r.warehouse_id,"filename":r.filename,"note":r.note,"created_at":r.created_at.isoformat(),"download_url":f"/api/audit-evidence/{r.id}/file"} for r in rows]

@app.post("/api/audit-evidence",status_code=201)
def upload_evidence(warehouse_id:int|None=None, finding_id:int|None=None, audit_id:int|None=None,
                    audit_line_id:int|None=None, note:str="", file:UploadFile | None=File(default=None),
                    catalog_photo: UploadFile | None = File(default=None),
                    observation: str | None = Form(default=None), db:Session=Depends(get_db),
                    user:models.User=Depends(require_current_user)):
    if file is None and catalog_photo is None:
        raise HTTPException(422, "Selecciona un archivo de evidencia o una foto de catálogo.")
    note = (observation if observation is not None else note).strip()
    if file is not None and audit_line_id is not None and not note:
        raise HTTPException(422, "Escribe una observación para adjuntar la evidencia al producto.")
    if (observation is not None or audit_line_id is not None) and len(note) > 1000:
        raise HTTPException(422, "La observación puede tener hasta 1000 caracteres.")
    if audit_id or audit_line_id:
        begin_sqlite_write(db)
    line = db.get(models.AuditLine, audit_line_id) if audit_line_id else None
    if audit_line_id and not line: raise HTTPException(404,"Línea de auditoría no encontrada")
    if catalog_photo is not None and line is None:
        raise HTTPException(422, "Selecciona el producto de la toma para guardar su foto de catálogo.")
    audit = db.get(models.Audit, audit_id, with_for_update=True) if audit_id else None
    if audit_id and not audit: raise HTTPException(404,"Auditoría no encontrada")
    if line and audit_id and line.audit_id != audit.id: raise HTTPException(400,"La línea no pertenece a la auditoría")
    if line and not audit: audit = db.get(models.Audit, line.audit_id, with_for_update=True)
    if audit and audit.status not in ("EN_PROCESO", "CONCILIACION"): raise HTTPException(409,"La auditoría está cerrada")
    ensure_audit_gestor(audit, user)
    if audit:
        if warehouse_id is not None and warehouse_id != audit.warehouse_id: raise HTTPException(400,"El almacén no coincide con la auditoría")
        warehouse_id = audit.warehouse_id
    if warehouse_id is None or not db.get(models.Warehouse,warehouse_id): raise HTTPException(404,"Almacén no encontrado")
    if finding_id and not db.get(models.AuditFinding,finding_id): raise HTTPException(404,"Hallazgo no encontrado")
    photo = dest = evidence = None
    try:
        if catalog_photo is not None:
            photo = add_product_photo(db, line.product_id, catalog_photo, note)
            db.add(models.AuditLog(audit_id=audit.id, audit_line_id=line.id, actor=user.username,
                                  action="AGREGAR_FOTO_CATALOGO", details=f"Foto de catálogo guardada para {line.snapshot_code}"))
        if file is not None:
            safe = PureWindowsPath(file.filename or "evidence").name
            if not safe.lower().endswith(('.jpg','.jpeg','.png','.webp','.pdf','.doc','.docx','.xlsx')):
                raise HTTPException(400, 'Formato de evidencia no permitido')
            contents = file.file.read(10 * 1024 * 1024 + 1)
            if len(contents) > 10 * 1024 * 1024:
                raise HTTPException(413, 'El archivo supera el límite de 10 MB')
            if not contents:
                raise HTTPException(400, 'El archivo está vacío')
            dest = AUDIT_UPLOADS / f"{uuid.uuid4().hex}_{safe}"
            dest.write_bytes(contents)
            evidence = models.AuditEvidence(warehouse_id=warehouse_id, finding_id=finding_id,
                audit_id=audit.id if audit else None, audit_line_id=line.id if line else None,
                filename=safe, stored_path=dest.name, note=note)
            db.add(evidence)
            if audit:
                db.add(models.AuditLog(audit_id=audit.id, audit_line_id=line.id if line else None,
                    actor=user.username, action="ADJUNTAR_EVIDENCIA", details=f"Evidencia adjunta: {safe}"))
        db.commit()
    except Exception:
        db.rollback()
        if dest is not None:
            dest.unlink(missing_ok=True)
        if photo is not None:
            PHOTO_STORAGE.delete(photo.stored_path)
        raise
    return {"id": evidence.id if evidence else None, "catalog_photo_id": photo.id if photo else None}

@app.get("/api/audit-evidence/{eid}/file")
def download_evidence(eid:int,db:Session=Depends(get_db)):
    from fastapi.responses import FileResponse
    r=db.get(models.AuditEvidence,eid)
    if not r:
        raise HTTPException(404, "Archivo no encontrado")
    # Older deployments recorded absolute Windows or Linux paths.
    stored_name = PureWindowsPath(r.stored_path).name
    if stored_name in ("", ".", ".."):
        raise HTTPException(404, "Archivo no encontrado")
    path = AUDIT_UPLOADS / stored_name
    if not path.is_file():
        raise HTTPException(404, "Archivo no encontrado")
    return FileResponse(path, filename=r.filename)
