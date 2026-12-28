"""Evaluación de almacenes: submódulo de Toma de inventario.

Se evalúan inventarios ya cerrados: cada toma general o selectiva por separado, y cada plan por líneas una sola vez,
al cerrarse el plan. Una evaluación se inicia, se califica por partes y se finaliza; un administrador o supervisor
puede reabrirla o eliminarla.

Los criterios son editables (administrador o supervisor). Cada cambio guarda una versión nueva de la lista completa y
cada evaluación conserva copia de los criterios con los que se hizo, así que cambiarlos no altera resultados anteriores.
"""

import json
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session

from . import models
from .database import get_db
from .plans import LIMA, actor_name, as_utc, begin_write, current_user, iso, log, supervises

router = APIRouter(prefix="/api/warehouse-evaluations")

IN_PROGRESS = "EN_PROCESO"
FINISHED = "FINALIZADA"  # «REGISTRADA» es el nombre anterior: toda evaluación que no está en proceso está terminada
CLOSED_AUDIT = ("CERRADO", "CERRADA")
CLOSED_PLAN = ("CERRADO", "CERRADO_PARCIAL")
MAX_SCORE = 5

# Lista inicial. La clave «grupo-punto» es la que usan las evaluaciones guardadas antes de que la lista fuera editable.
DEFAULT_CRITERIA = [
    ("Control documentario y registros", [
        "La toma de inventario se realizó sin retrasos o demoras, y el registro de entradas y salidas se encuentra actualizado y sin pendientes por regularizar.",
        "Coincidencia entre inventario físico y sistema.",
        "Se sustenta documentalmente los pendientes de ingreso, el stock en tránsito y el inventario físico valorizado.",
        "Los controles documentarios se encuentran debidamente archivados, organizados y con fácil acceso.",
    ]),
    ("Control de Inventarios y Layout", [
        "Inventarios físicos se realizan periódicamente, y las diferencias identificadas (faltantes y sobrantes) se documentan con ajustes debidamente justificados y aprobados.",
        "Se elaboran reportes y se realiza seguimiento a los ítems sin rotación, contando con sistemas de control automatizado para la gestión de inventarios.",
        "El ERI del período cumple de forma aceptable con el objetivo mensual.",
    ]),
    ("Limpieza, Orden y Organización (5S)", [
        "Superficies, estanterías y áreas de almacenamiento libres de polvo, residuos y suciedad, con registro de limpieza periódica actualizado.",
        "Herramientas y equipos de limpieza almacenados de forma adecuada, identificación y eliminación de residuos conforme a la normativa.",
        "Estructuras, equipos, pisos y paredes en condiciones óptimas, sin acumulación de humedad o contaminación cruzada.",
        "Identificación clara de cada área de almacenamiento, con uso de etiquetas y señalización para facilitar la identificación de productos.",
        "Los pasillos se encuentran en libre tránsito, sin obstáculos de ninguna clase, y el almacén se encuentra sin residuos de la operación previa.",
        "La zona de almacenamiento está libre de elementos innecesarios que ocupen espacio, y la mercancía observada, deteriorada, de segundo uso, consumida u otros se encuentra rotulada y separada.",
    ]),
    ("Condiciones Ambientales de Almacenamiento", [
        "Iluminación adecuada para facilitar la identificación y manipulación de productos, y la forma de almacenamiento facilita la toma de inventario.",
        "Los productos se encuentran almacenados respetando su capacidad de apilamiento (evitando deslizamientos y/o derrumbes), sobre estanterías o pallets sin contacto con el suelo.",
        "Correcta ventilación del almacén para evitar acumulación de humedad o gases, sin productos mezclados en la misma ubicación o pertenecientes a otra área.",
        "Los equipos de medición (Datalogger/Termohigrómetro) se encuentran en buenas condiciones (calibrados y activos), con registros de temperatura y humedad mantenidos y disponibles para auditoría.",
        "Equipos de refrigeración y climatización en óptimas condiciones de mantenimiento, y áreas refrigeradas limpias y con puertas selladas.",
    ]),
    ("Seguridad e Higiene", [
        "Uso de EPP obligatorio y controlado, y señalización de seguridad y evacuación visible.",
        "Botiquín accesible y completo, y zonas peligrosas identificadas y controladas.",
    ]),
]


def default_groups() -> list[dict]:
    return [{"name": name, "items": [{"key": f"{group}-{index}", "text": text} for index, text in enumerate(items)]}
            for group, (name, items) in enumerate(DEFAULT_CRITERIA)]


# ---------- Entradas ----------

class CriterionIn(BaseModel):
    key: str = Field(default="", max_length=40)
    text: str = Field(max_length=500)


class CriterionGroupIn(BaseModel):
    name: str = Field(max_length=120)
    items: list[CriterionIn] = Field(max_length=40)


class CriteriaIn(BaseModel):
    version: int = 0
    groups: list[CriterionGroupIn] = Field(max_length=25)


class StartIn(BaseModel):
    audit_id: Optional[int] = None
    plan_id: Optional[int] = None


class ScoreIn(BaseModel):
    key: str = Field(max_length=40)
    score: Optional[int] = Field(default=None, ge=1, le=MAX_SCORE)


class EvaluationIn(BaseModel):
    """Solo lo que cambió: así dos personas pueden calificar criterios distintos sin pisarse."""
    scores: list[ScoreIn] = Field(default=[], max_length=1000)
    observations: Optional[str] = Field(default=None, max_length=4000)
    auditor: Optional[str] = Field(default=None, max_length=120)
    complete: bool = False


# ---------- Criterios vigentes ----------

def current_template(db: Session, *, lock=False) -> models.EvaluationTemplate | None:
    statement = select(models.EvaluationTemplate).order_by(models.EvaluationTemplate.id.desc()).limit(1)
    return db.scalar(statement.with_for_update() if lock else statement)


def current_groups(db: Session) -> list[dict]:
    template = current_template(db)
    return json.loads(template.groups_json) if template else default_groups()


def criteria_out(template: models.EvaluationTemplate | None) -> dict:
    return {
        "version": template.id if template else 0,
        "groups": json.loads(template.groups_json) if template else default_groups(),
        "updated_by": template.created_by if template else "",
        "updated_at": iso(template.created_at) if template else None,
        "defaults": default_groups(),
    }


def clean_groups(groups: list[CriterionGroupIn], known: set[str]) -> list[dict]:
    result, names, keys = [], set(), set()
    if not groups:
        raise HTTPException(400, "Deja al menos un grupo con un criterio.")
    for position, group in enumerate(groups, start=1):
        name = " ".join(group.name.split())
        if not name:
            raise HTTPException(400, f"Escribe el nombre del grupo {position}.")
        if name.casefold() in names:
            raise HTTPException(400, f"El grupo «{name}» está repetido.")
        names.add(name.casefold())
        if not group.items:
            raise HTTPException(400, f"El grupo «{name}» no tiene criterios: agrega uno o quita el grupo.")
        items, texts = [], set()
        for item in group.items:
            text = " ".join(item.text.split())
            if not text:
                raise HTTPException(400, f"Hay un criterio sin texto en «{name}».")
            if text.casefold() in texts:
                raise HTTPException(400, f"Hay un criterio repetido en «{name}».")
            texts.add(text.casefold())
            # La clave se conserva al corregir un texto; un criterio nuevo recibe la suya aquí.
            key = item.key if item.key in known and item.key not in keys else uuid.uuid4().hex[:12]
            keys.add(key)
            items.append({"key": key, "text": text})
        result.append({"name": name, "items": items})
    return result


# ---------- Puntajes ----------

def snapshot(groups: list[dict], previous=()) -> list[dict]:
    """Copia de los criterios para una evaluación; conserva lo ya calificado de los que siguen en la lista."""
    scored = {row.get("key"): row.get("score") for row in previous}
    return [{"key": item["key"], "criterion": group["name"], "item": item["text"], "max": MAX_SCORE,
             "score": scored.get(item["key"])} for group in groups for item in group["items"]]


def load_scores(item: models.WarehouseEvaluation) -> list[dict]:
    return json.loads(item.scores_json or "[]")


def answered(scores) -> list[dict]:
    return [row for row in scores if row.get("score") is not None]


def percent(scores) -> float:
    rows = answered(scores)
    maximum = sum(float(row.get("max") or MAX_SCORE) for row in rows)
    return round(sum(float(row["score"]) for row in rows) / maximum * 100, 2) if maximum else 0


def store_scores(item: models.WarehouseEvaluation, scores: list[dict]):
    item.scores_json = json.dumps(scores, ensure_ascii=False)
    item.score_percent = percent(scores)
    item.updated_at = models.utcnow()


def is_finished(item: models.WarehouseEvaluation) -> bool:
    return item.status != IN_PROGRESS


def brief(item: models.WarehouseEvaluation) -> dict:
    scores = load_scores(item)
    return {
        "id": item.id, "audit_id": item.audit_id, "plan_id": item.plan_id, "warehouse_id": item.warehouse_id,
        "subwarehouse_id": item.subwarehouse_id, "period": item.period, "auditor": item.auditor,
        "observations": item.observations or "", "score_percent": item.score_percent,
        "status": FINISHED if is_finished(item) else IN_PROGRESS,
        "answered": len(answered(scores)), "total": len(scores),
        "created_at": iso(item.created_at), "updated_at": iso(item.updated_at or item.created_at),
        "completed_at": iso(item.completed_at or item.created_at) if is_finished(item) else None,
        "completed_by": item.completed_by or "",
    }


def finished_evaluation(db: Session, *, audit_id=None, plan_id=None) -> models.WarehouseEvaluation | None:
    """Evaluación terminada de una toma o de un plan, para sus resúmenes e informes."""
    owner = models.WarehouseEvaluation.audit_id == audit_id if plan_id is None else models.WarehouseEvaluation.plan_id == plan_id
    return db.scalar(select(models.WarehouseEvaluation).where(owner, models.WarehouseEvaluation.status != IN_PROGRESS)
                     .order_by(models.WarehouseEvaluation.id.desc()).limit(1))


# ---------- Inventarios cerrados ----------

def count_facts(db: Session, owner, audit_filter) -> dict:
    """Resultado del conteo agrupado por toma o por plan: sustenta la calificación."""
    line = models.AuditLine
    counted = line.physical_qty.is_not(None)
    total = lambda condition: func.sum(case((condition, 1), else_=0))
    rows = db.execute(select(
        owner, func.count(line.id), total(counted), total(and_(counted, line.physical_qty == line.system_qty)),
        total(and_(counted, line.physical_qty < line.system_qty)), total(and_(counted, line.physical_qty > line.system_qty)),
        total(line.labels_printed > 0),
    ).join(models.Audit, models.Audit.id == line.audit_id)
     .where(models.Audit.status.in_(CLOSED_AUDIT), audit_filter).group_by(owner)).all()
    return {row[0]: dict(zip(("lines", "counted", "exact", "shortage", "surplus", "labeled"),
                             (int(value or 0) for value in row[1:]))) for row in rows}


def with_eri(facts: dict | None) -> dict:
    facts = facts or dict(lines=0, counted=0, exact=0, shortage=0, surplus=0, labeled=0)
    return {**facts, "eri": round(facts["exact"] / facts["counted"] * 100, 2) if facts["counted"] else None}


def audit_row(audit: models.Audit, facts) -> dict:
    return {"kind": "AUDIT", "audit_id": audit.id, "plan_id": None, "number": audit.number,
            "type": audit.audit_type or "GENERAL", "warehouse_id": audit.warehouse_id,
            "subwarehouse_id": audit.subwarehouse_id, "period": audit.period, "responsible": audit.responsible,
            "closed_at": iso(audit.closed_at), "facts": with_eri(facts)}


def plan_row(plan: models.InventoryPlan, facts) -> dict:
    closed = as_utc(plan.closed_at)
    period = closed.astimezone(LIMA).strftime("%Y-%m") if closed else plan.end_date.strftime("%Y-%m")
    return {"kind": "PLAN", "audit_id": None, "plan_id": plan.id, "number": plan.number,
            "type": "PLAN_PARCIAL" if plan.status == "CERRADO_PARCIAL" else "PLAN", "warehouse_id": plan.warehouse_id,
            "subwarehouse_id": plan.subwarehouse_id, "period": period,
            "responsible": plan.responsible, "closed_at": iso(plan.closed_at), "facts": with_eri(facts)}


def ensure_evaluable(audit: models.Audit | None, plan: models.InventoryPlan | None):
    if audit is not None:
        if audit.plan_id:
            raise HTTPException(409, "Las líneas de un plan se evalúan juntas, al cerrar el plan.")
        if audit.status not in CLOSED_AUDIT:
            raise HTTPException(409, "Solo se evalúan inventarios cerrados.")
    elif plan is None:
        raise HTTPException(404, "Inventario no encontrado.")
    elif plan.status not in CLOSED_PLAN:
        raise HTTPException(409, "El plan se evalúa después de cerrarlo.")


def owner_of(db: Session, item: models.WarehouseEvaluation):
    audit = db.get(models.Audit, item.audit_id) if item.audit_id else None
    plan = db.get(models.InventoryPlan, item.plan_id) if item.plan_id else None
    return audit, plan


def detail(db: Session, item: models.WarehouseEvaluation) -> dict:
    audit, plan = owner_of(db, item)
    inventory = None
    if audit:
        inventory = audit_row(audit, count_facts(db, models.Audit.id, models.Audit.id == audit.id).get(audit.id))
    elif plan:
        inventory = plan_row(plan, count_facts(db, models.Audit.plan_id, models.Audit.plan_id == plan.id).get(plan.id))
    scores = load_scores(item)
    structure = lambda rows: [(row.get("key"), row.get("criterion"), row.get("item")) for row in rows]
    outdated = not is_finished(item) and structure(scores) != structure(snapshot(current_groups(db)))
    return {**brief(item), "scores": scores, "inventory": inventory, "criteria_outdated": outdated}


def record(db: Session, item: models.WarehouseEvaluation, user, action: str, details: str):
    audit, plan = owner_of(db, item)
    if audit:
        db.add(models.AuditLog(audit_id=audit.id, actor=user.username, action=action, details=details))
    elif plan:
        log(db, plan, action, details, actor=actor_name(user))


def locked_evaluation(db: Session, evaluation_id: int) -> models.WarehouseEvaluation:
    begin_write(db)
    item = db.get(models.WarehouseEvaluation, evaluation_id, with_for_update=True)
    if item is None:
        raise HTTPException(404, "La evaluación no existe o fue eliminada.")
    ensure_evaluable(*owner_of(db, item))
    return item


def require_supervisor(request: Request, action: str) -> models.User:
    user = current_user(request)
    if not supervises(user):
        raise HTTPException(403, f"Solo un administrador o supervisor puede {action}.")
    return user


# ---------- Endpoints ----------

@router.get("")
def list_evaluations(db: Session = Depends(get_db)):
    rows = db.scalars(select(models.WarehouseEvaluation).order_by(models.WarehouseEvaluation.created_at.desc())).all()
    return [{**brief(row), "scores": load_scores(row)} for row in rows]


@router.get("/inventories")
def closed_inventories(db: Session = Depends(get_db)):
    """Inventarios cerrados con su evaluación, y los planes en curso cuyas líneas cerradas se evaluarán al final."""
    evaluations = db.scalars(select(models.WarehouseEvaluation).order_by(models.WarehouseEvaluation.id)).all()
    by_audit = {row.audit_id: row for row in evaluations if row.audit_id}
    by_plan = {row.plan_id: row for row in evaluations if row.plan_id}
    audits = db.scalars(select(models.Audit).where(models.Audit.status.in_(CLOSED_AUDIT),
                                                   models.Audit.plan_id.is_(None))).all()
    plans = db.scalars(select(models.InventoryPlan).where(models.InventoryPlan.status.in_(CLOSED_PLAN))).all()
    audit_facts = count_facts(db, models.Audit.id, models.Audit.plan_id.is_(None))
    plan_facts = count_facts(db, models.Audit.plan_id, models.Audit.plan_id.is_not(None))
    rows = [(audit_row(audit, audit_facts.get(audit.id)), by_audit.get(audit.id)) for audit in audits]
    rows += [(plan_row(plan, plan_facts.get(plan.id)), by_plan.get(plan.id)) for plan in plans]
    items = [{**row, "evaluation": brief(evaluation) if evaluation else None} for row, evaluation in rows]
    items.sort(key=lambda row: row["closed_at"] or "", reverse=True)
    waiting = db.execute(select(models.InventoryPlan.id, models.InventoryPlan.number, func.count(models.InventoryPlanLine.id))
        .join(models.InventoryPlanLine, models.InventoryPlanLine.plan_id == models.InventoryPlan.id)
        .where(models.InventoryPlan.status.in_(("ABIERTO", "EVALUACION")), models.InventoryPlanLine.status == "CERRADA")
        .group_by(models.InventoryPlan.id, models.InventoryPlan.number)).all()
    return {"items": items, "waiting_plans": [dict(id=row[0], number=row[1], closed_lines=row[2]) for row in waiting]}


@router.get("/criteria")
def get_criteria(db: Session = Depends(get_db)):
    return criteria_out(current_template(db))


@router.put("/criteria")
def save_criteria(payload: CriteriaIn, request: Request, db: Session = Depends(get_db)):
    user = require_supervisor(request, "cambiar los criterios de evaluación")
    begin_write(db)
    template = current_template(db, lock=True)
    if payload.version != (template.id if template else 0):
        raise HTTPException(409, "Otra persona cambió los criterios mientras los editabas. Recarga la lista y vuelve a aplicar tus cambios.")
    previous = json.loads(template.groups_json) if template else default_groups()
    known = {item["key"] for group in previous + default_groups() for item in group["items"]}
    groups = clean_groups(payload.groups, known)
    if groups != previous:
        template = models.EvaluationTemplate(groups_json=json.dumps(groups, ensure_ascii=False), created_by=actor_name(user))
        db.add(template)
        db.commit()
        db.refresh(template)
    return criteria_out(template)


@router.post("", status_code=201)
def start_evaluation(payload: StartIn, request: Request, db: Session = Depends(get_db)):
    """Inicia la evaluación de un inventario cerrado. Si ya existe, devuelve la que está registrada."""
    user = current_user(request)
    if (payload.audit_id is None) == (payload.plan_id is None):
        raise HTTPException(400, "Indica el inventario que vas a evaluar.")
    begin_write(db)
    # Bloquear el inventario evita dos evaluaciones si dos personas la inician a la vez.
    audit = db.get(models.Audit, payload.audit_id, with_for_update=True) if payload.audit_id is not None else None
    plan = db.get(models.InventoryPlan, payload.plan_id, with_for_update=True) if payload.plan_id is not None else None
    ensure_evaluable(audit, plan)
    owner = models.WarehouseEvaluation.audit_id == audit.id if audit else models.WarehouseEvaluation.plan_id == plan.id
    item = db.scalar(select(models.WarehouseEvaluation).where(owner).order_by(models.WarehouseEvaluation.id.desc()).limit(1))
    if item is None:
        source = audit or plan
        item = models.WarehouseEvaluation(
            audit_id=audit.id if audit else None, plan_id=plan.id if plan else None, warehouse_id=source.warehouse_id,
            subwarehouse_id=source.subwarehouse_id, auditor=actor_name(user), status=IN_PROGRESS,
            period=audit.period if audit else plan_row(plan, None)["period"])
        store_scores(item, snapshot(current_groups(db)))
        db.add(item)
        db.flush()
        record(db, item, user, "EVALUACION_INICIADA", f"Evaluación de almacén iniciada; {len(load_scores(item))} criterios")
        db.commit()
    return detail(db, item)


@router.get("/{evaluation_id}")
def get_evaluation(evaluation_id: int, db: Session = Depends(get_db)):
    item = db.get(models.WarehouseEvaluation, evaluation_id)
    if item is None:
        raise HTTPException(404, "La evaluación no existe o fue eliminada.")
    return detail(db, item)


@router.put("/{evaluation_id}")
def save_evaluation(evaluation_id: int, payload: EvaluationIn, request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    item = locked_evaluation(db, evaluation_id)
    if is_finished(item):
        raise HTTPException(409, "La evaluación ya está finalizada. Un administrador o supervisor puede reabrirla.")
    scores = load_scores(item)
    by_key = {row["key"]: row for row in scores}
    for entry in payload.scores:
        if entry.key not in by_key:
            raise HTTPException(409, "Los criterios de esta evaluación cambiaron. Vuelve a abrirla para continuar.")
        by_key[entry.key]["score"] = entry.score
    store_scores(item, scores)
    if payload.observations is not None:
        item.observations = payload.observations.strip()
    if payload.auditor is not None:
        auditor = " ".join(payload.auditor.split())
        if not auditor:
            raise HTTPException(400, "Escribe el nombre del evaluador.")
        item.auditor = auditor
    if payload.complete:
        missing = len(scores) - len(answered(scores))
        if missing:
            raise HTTPException(400, f"Falta calificar {missing} {'criterio' if missing == 1 else 'criterios'} para finalizar.")
        item.status, item.completed_at, item.completed_by = FINISHED, models.utcnow(), actor_name(user)
        record(db, item, user, "EVALUACION_FINALIZADA", f"Evaluación de almacén finalizada: {item.score_percent:.2f} %")
    db.commit()
    return detail(db, item)


@router.post("/{evaluation_id}/sync-criteria")
def sync_criteria(evaluation_id: int, db: Session = Depends(get_db)):
    """Aplica los criterios vigentes a una evaluación en proceso, sin perder lo calificado que sigue en la lista."""
    item = locked_evaluation(db, evaluation_id)
    if is_finished(item):
        raise HTTPException(409, "La evaluación ya está finalizada y conserva sus criterios.")
    store_scores(item, snapshot(current_groups(db), load_scores(item)))
    db.commit()
    return detail(db, item)


@router.post("/{evaluation_id}/reopen")
def reopen_evaluation(evaluation_id: int, request: Request, db: Session = Depends(get_db)):
    user = require_supervisor(request, "reabrir una evaluación finalizada")
    item = locked_evaluation(db, evaluation_id)
    if is_finished(item):
        item.status, item.completed_at, item.completed_by = IN_PROGRESS, None, ""
        item.updated_at = models.utcnow()
        record(db, item, user, "EVALUACION_REABIERTA", f"Evaluación reabierta; tenía {item.score_percent:.2f} %")
        db.commit()
    return detail(db, item)


@router.delete("/{evaluation_id}")
def delete_evaluation(evaluation_id: int, request: Request, db: Session = Depends(get_db)):
    user = require_supervisor(request, "eliminar una evaluación")
    item = locked_evaluation(db, evaluation_id)
    if db.scalar(select(models.AuditFinding.id).where(models.AuditFinding.evaluation_id == item.id).limit(1)):
        raise HTTPException(409, "La evaluación tiene hallazgos vinculados y no se puede eliminar.")
    record(db, item, user, "EVALUACION_ELIMINADA", f"Evaluación de almacén eliminada; tenía {item.score_percent:.2f} %")
    db.delete(item)
    db.commit()
    return {"deleted": True}
