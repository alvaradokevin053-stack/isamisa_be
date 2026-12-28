"""Evaluación de almacenes: submódulo aparte de la toma, solo con inventarios cerrados y criterios editables."""
import json
from concurrent.futures import ThreadPoolExecutor

from tests.test_inventory_plans import (  # noqa: F401  (clean_database se aplica sola en este archivo)
    clean_database, close_tramo, count_all, create_plan, get_plan, load_stock, login, start)
from app import evaluations, models
from app.database import SessionLocal
from app.main import retire_evaluation_stage

URL = "/api/warehouse-evaluations"


def open_audit(client, warehouse_id):
    response = client.post("/api/audits", json={"warehouse_id": warehouse_id, "period": "2026-12", "responsible": "Kevin"})
    assert response.status_code == 201, response.text
    return response.json()


def closed_audit(client):
    audit = open_audit(client, load_stock())
    close_tramo(client, audit["id"], exact=False)
    return audit


def begin(client, **owner):
    response = client.post(URL, json=owner)
    assert response.status_code == 201, response.text
    return response.json()


def rate(client, evaluation, score=4, complete=True, **extra):
    return client.put(f"{URL}/{evaluation['id']}", json={
        "scores": [{"key": row["key"], "score": score} for row in evaluation["scores"]], "complete": complete, **extra})


def history(audit_id):
    with SessionLocal() as db:
        return [row.action for row in db.query(models.AuditLog).filter_by(audit_id=audit_id).order_by(models.AuditLog.id)]


def test_an_inventory_closes_without_evaluation_and_is_evaluated_afterwards():
    client = login()
    audit = open_audit(client, load_stock())
    assert client.get(f"{URL}/inventories").json()["items"] == []
    assert client.post(URL, json={"audit_id": audit["id"]}).status_code == 409
    assert count_all(client, audit["id"], exact=False)["status"] == "CONCILIACION"
    assert client.post(URL, json={"audit_id": audit["id"]}).status_code == 409
    assert client.post(f"/api/audits/{audit['id']}/prepare-close").status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/close").status_code == 200

    [row] = client.get(f"{URL}/inventories").json()["items"]
    assert (row["kind"], row["number"], row["evaluation"]) == ("AUDIT", audit["number"], None)
    assert (row["facts"]["counted"], row["facts"]["exact"], row["facts"]["surplus"], row["facts"]["eri"]) == (5, 4, 1, 80)

    evaluation = begin(client, audit_id=audit["id"])
    assert evaluation["status"] == "EN_PROCESO" and evaluation["total"] == 20 and evaluation["answered"] == 0
    assert evaluation["auditor"] == "Planadmin"
    assert begin(client, audit_id=audit["id"])["id"] == evaluation["id"]  # iniciarla otra vez abre la misma

    # Avance parcial: no cuenta como resultado de la toma y no deja finalizar.
    first, second, *_ = evaluation["scores"]
    saved = client.put(f"{URL}/{evaluation['id']}", json={"scores": [{"key": first["key"], "score": 5}]}).json()
    assert (saved["answered"], saved["score_percent"]) == (1, 100)
    saved = client.put(f"{URL}/{evaluation['id']}", json={"scores": [{"key": second["key"], "score": 3}]}).json()
    assert (saved["answered"], saved["score_percent"]) == (2, 80)  # solo cambia lo enviado
    assert client.get(f"/api/audits/{audit['id']}/summary").json()["evaluation"] is None
    unfinished = client.put(f"{URL}/{evaluation['id']}", json={"complete": True})
    assert unfinished.status_code == 400 and "18 criterios" in unfinished.json()["detail"]
    assert client.get(f"{URL}/{evaluation['id']}").json()["status"] == "EN_PROCESO"
    assert client.put(f"{URL}/{evaluation['id']}", json={"scores": [{"key": first["key"], "score": 6}]}).status_code == 422
    assert client.put(f"{URL}/{evaluation['id']}", json={"scores": [{"key": "otro", "score": 3}]}).status_code == 409
    assert client.put(f"{URL}/{evaluation['id']}", json={"auditor": "  "}).status_code == 400

    done = rate(client, evaluation, observations=" Almacén ordenado ", auditor="Ana  Ruiz").json()
    assert (done["status"], done["score_percent"], done["observations"], done["auditor"]) == ("FINALIZADA", 80, "Almacén ordenado", "Ana Ruiz")
    assert client.get(f"/api/audits/{audit['id']}/summary").json()["evaluation"]["score_percent"] == 80
    assert rate(client, evaluation, 5).status_code == 409
    assert history(audit["id"])[-2:] == ["EVALUACION_INICIADA", "EVALUACION_FINALIZADA"]


def test_only_supervisors_reopen_delete_and_change_criteria():
    admin, user = login(), login("PLANUSER")
    audit = closed_audit(admin)
    evaluation = begin(user, audit_id=audit["id"])
    assert rate(user, evaluation).status_code == 200  # evaluar puede cualquiera con acceso a la toma
    item = f"{URL}/{evaluation['id']}"
    assert user.post(f"{item}/reopen").status_code == 403
    assert user.delete(item).status_code == 403
    criteria = user.get(f"{URL}/criteria").json()
    assert user.put(f"{URL}/criteria", json=criteria).status_code == 403

    reopened = admin.post(f"{item}/reopen").json()
    assert reopened["status"] == "EN_PROCESO" and reopened["answered"] == 20
    assert user.put(item, json={"scores": [{"key": evaluation["scores"][0]["key"], "score": 5}], "complete": True}).json()["score_percent"] == 81
    assert admin.delete(item).status_code == 200
    assert admin.get(item).status_code == 404
    assert admin.get(f"{URL}/inventories").json()["items"][0]["evaluation"] is None
    assert history(audit["id"])[-3:] == ["EVALUACION_REABIERTA", "EVALUACION_FINALIZADA", "EVALUACION_ELIMINADA"]
    assert begin(admin, audit_id=audit["id"])["answered"] == 0


def test_criteria_can_be_added_removed_and_edited_without_touching_finished_evaluations():
    client = login()
    audit = closed_audit(client)
    finished = begin(client, audit_id=audit["id"])
    assert rate(client, finished).status_code == 200

    criteria = client.get(f"{URL}/criteria").json()
    assert criteria["version"] == 0 and len(criteria["groups"]) == 5
    groups = [{"name": "Documentos", "items": [{"key": "0-0", "text": "Texto corregido"}, {"text": "Criterio nuevo"}]},
              {"name": "Seguridad", "items": [{"key": "4-0", "text": "Uso de EPP"}]}]
    saved = client.put(f"{URL}/criteria", json={"version": 0, "groups": groups})
    assert saved.status_code == 200, saved.text
    saved = saved.json()
    keys = [item["key"] for group in saved["groups"] for item in group["items"]]
    assert keys[0] == "0-0" and keys[2] == "4-0" and keys[1] not in ("", "0-1")
    assert saved["updated_by"] == "Planadmin"

    # Otra persona con la lista anterior no la pisa, y guardar lo mismo no crea otra versión.
    assert client.put(f"{URL}/criteria", json={"version": 0, "groups": groups}).status_code == 409
    assert client.put(f"{URL}/criteria", json=saved).json()["version"] == saved["version"]

    kept = client.get(f"{URL}/{finished['id']}").json()
    assert kept["total"] == 20 and kept["score_percent"] == 80 and kept["criteria_outdated"] is False

    # Al reabrirla se avisa que hay criterios nuevos; aplicarlos conserva lo calificado que sigue en la lista.
    reopened = client.post(f"{URL}/{finished['id']}/reopen").json()
    assert reopened["criteria_outdated"] is True and reopened["total"] == 20
    synced = client.post(f"{URL}/{finished['id']}/sync-criteria").json()
    assert [(row["item"], row["score"]) for row in synced["scores"]] == [("Texto corregido", 4), ("Criterio nuevo", None), ("Uso de EPP", 4)]
    assert synced["criteria_outdated"] is False
    assert client.put(f"{URL}/{finished['id']}", json={"complete": True}).status_code == 400


def test_invalid_criteria_are_rejected():
    client = login()

    def attempt(groups):
        return client.put(f"{URL}/criteria", json={"version": 0, "groups": groups}).status_code
    item = {"text": "Criterio"}
    assert attempt([]) == 400
    assert attempt([{"name": " ", "items": [item]}]) == 400
    assert attempt([{"name": "Vacío", "items": []}]) == 400
    assert attempt([{"name": "Uno", "items": [{"text": "  "}]}]) == 400
    assert attempt([{"name": "Uno", "items": [item, {"text": "criterio"}]}]) == 400
    assert attempt([{"name": "Uno", "items": [item]}, {"name": "uno", "items": [item]}]) == 400
    assert attempt([{"name": "Uno", "items": [{"text": "x" * 501}]}]) == 422
    assert client.get(f"{URL}/criteria").json()["version"] == 0
    # Dos puntos con la misma clave no comparten calificación.
    repeated = client.put(f"{URL}/criteria", json={"version": 0, "groups": [
        {"name": "Uno", "items": [{"key": "0-0", "text": "A"}, {"key": "0-0", "text": "B"}]}]}).json()
    assert len({row["key"] for row in repeated["groups"][0]["items"]}) == 2


def test_a_plan_is_evaluated_once_after_closing():
    client = login()
    plan = create_plan(client, load_stock())
    audit = start(client, plan)["audit"]
    close_tramo(client, audit["id"])
    inventories = client.get(f"{URL}/inventories").json()
    assert inventories["items"] == [] and inventories["waiting_plans"] == [
        {"id": plan["id"], "number": plan["number"], "closed_lines": 1}]
    assert client.post(URL, json={"audit_id": audit["id"]}).status_code == 409
    assert client.post(URL, json={"plan_id": plan["id"]}).status_code == 409
    for _ in range(2):
        close_tramo(client, start(client, plan)["audit"]["id"])
    assert client.post(f"/api/inventory-plans/{plan['id']}/close", json={"reason": ""}).json()["status"] == "CERRADO"

    [row] = client.get(f"{URL}/inventories").json()["items"]
    assert (row["kind"], row["plan_id"], row["facts"]["lines"], row["facts"]["eri"]) == ("PLAN", plan["id"], 5, 100)
    evaluation = begin(client, plan_id=plan["id"])
    assert get_plan(client, plan)["evaluation"] is None  # en proceso todavía no es resultado
    assert rate(client, evaluation, 5).status_code == 200
    assert get_plan(client, plan)["evaluation"]["score_percent"] == 100
    assert client.get(f"{URL}/inventories").json()["waiting_plans"] == []


def test_two_people_starting_at_once_share_one_evaluation():
    client = login()
    audit = closed_audit(client)
    with ThreadPoolExecutor(max_workers=4) as pool:
        started = list(pool.map(lambda _: client.post(URL, json={"audit_id": audit["id"]}), range(4)))
    assert {response.status_code for response in started} == {201}
    assert len({response.json()["id"] for response in started}) == 1


def test_annulled_inventory_leaves_the_list_and_its_evaluation_is_locked():
    client = login()
    audit = closed_audit(client)
    evaluation = begin(client, audit_id=audit["id"])
    assert client.post(f"/api/audits/{audit['id']}/cancel", json={"reason": "Creada por error en pruebas"}).status_code == 200
    assert client.get(f"{URL}/inventories").json()["items"] == []
    assert rate(client, evaluation).status_code == 409


def test_previous_data_keeps_working():
    client = login()
    audit = closed_audit(client)
    old_scores = [{"criterion": "Control", "item": "Orden", "score": 3, "max": 5, "key": "0-0"}]
    with SessionLocal() as db:
        closed = db.get(models.Audit, audit["id"])
        db.add(models.WarehouseEvaluation(audit_id=closed.id, warehouse_id=closed.warehouse_id, period="2026-12",
                                          auditor="Kevin", scores_json=json.dumps(old_scores), score_percent=60, status="REGISTRADA"))
        waiting = models.Audit(number="AUD-ANTERIOR", warehouse_id=closed.warehouse_id, period="2026-12",
                               responsible="Kevin", status="EVALUACION")
        db.add(waiting)
        db.commit()
        waiting_id = waiting.id
    [row] = client.get(f"{URL}/inventories").json()["items"]
    assert row["evaluation"]["status"] == "FINALIZADA" and row["evaluation"]["score_percent"] == 60
    assert client.get(f"/api/audits/{audit['id']}/summary").json()["evaluation"]["score_percent"] == 60

    with SessionLocal() as db:
        assert retire_evaluation_stage(db) == 1
        assert retire_evaluation_stage(db) == 0
        assert db.get(models.Audit, waiting_id).status == "CONCILIACION"
    assert history(waiting_id) == ["ETAPA_ACTUALIZADA"]
    assert evaluations.default_groups()[0]["items"][0]["key"] == "0-0"
