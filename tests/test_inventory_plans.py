"""Planes de inventario parcial: conteo por líneas (familias) en orden, plazos, evaluación al final y ciclos."""
import os
import tempfile
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

_db_temp = tempfile.TemporaryDirectory(prefix="gi_isamisa_plan_test_")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_db_temp.name}/test.db")

from app.main import app  # noqa: E402
from app.database import Base, engine, SessionLocal  # noqa: E402
from app import models, plans  # noqa: E402
from app.security import hash_password  # noqa: E402

PASSWORD = "PlanPrueba-2026"
SCORES = [{"key": str(index), "score": 4, "max": 5} for index in range(5)]
STOCK = [
    # código, familia, cantidad, costo, moneda
    ("A-1", "Aceros", 10, 50, "PEN"),
    ("A-2", "Aceros", 4, 80, "PEN"),
    ("B-1", "Bombas", 2, 30, "USD"),
    ("C-1", "Cables", 6, 5, "PEN"),
    ("C-2", "Cables", 3, 5, "PEN"),
    ("Z-0", "Cables", 0, 5, "PEN"),  # sin stock: no se cuenta
]


@pytest.fixture(autouse=True)
def clean_database(monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        for username, role in (("PLANADMIN", "ADMIN"), ("PLANUSER", "USUARIO")):
            db.add(models.User(username=username, display_name=username.title(), role=role,
                               password_hash=hash_password(PASSWORD), permissions_json='["audits","dashboard"]',
                               active=True, must_change_password=False))
        db.add(models.Warehouse(code="W1", name="Principal"))
        db.commit()
    monkeypatch.setattr(plans, "lima_today", lambda: TODAY[0])
    TODAY[0] = plans.datetime.now(plans.LIMA).date()
    yield
    engine.dispose()


TODAY = [None]


def set_today(value):
    TODAY[0] = value


def login(username="PLANADMIN"):
    client = TestClient(app)
    response = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return client


def load_stock(rows=STOCK):
    with SessionLocal() as db:
        warehouse = db.query(models.Warehouse).one()
        for base in db.query(models.StockImport).all():
            base.is_current = False
        base = models.StockImport(warehouse_id=warehouse.id, import_name="Base", is_current=True)
        db.add(base)
        db.flush()
        for code, family, quantity, cost, currency, *location in rows:
            db.add(models.StockLine(stock_import_id=base.id, code=code, family=family, description=code,
                                    quantity=quantity, unit_cost=cost, currency=currency,
                                    location_code=location[0] if location else ""))
            if not db.query(models.Product).filter_by(code=code).first():
                db.add(models.Product(code=code, family=family, description=code, unit_cost=cost, currency=currency))
                db.flush()
        db.commit()
        return warehouse.id


def create_plan(client, warehouse_id, **fields):
    payload = dict(warehouse_id=warehouse_id, modality="DIAS", days=10, responsible="Kevin") | fields
    response = client.post("/api/inventory-plans", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def start(client, plan):
    response = client.post(f"/api/inventory-plans/{plan['id']}/start")
    assert response.status_code == 200, response.text
    return response.json()


def count_all(client, audit_id, exact=True):
    lines = client.get(f"/api/audits/{audit_id}/lines").json()
    pending = [line for line in lines if line["physical_qty"] is None]
    batch = [dict(line_id=line["id"], physical_qty=line["system_qty"] if exact or index else line["system_qty"] + 1)
             for index, line in enumerate(pending)]
    response = client.post(f"/api/audits/{audit_id}/complete-count", json={"lines": batch})
    assert response.status_code == 200, response.text
    return response.json()


def close_tramo(client, audit_id, exact=True):
    assert count_all(client, audit_id, exact)["status"] == "CONCILIACION"
    assert client.post(f"/api/audits/{audit_id}/prepare-close").status_code == 200
    closed = client.post(f"/api/audits/{audit_id}/close")
    assert closed.status_code == 200, closed.text


def get_plan(client, plan):
    response = client.get(f"/api/inventory-plans/{plan['id']}")
    assert response.status_code == 200, response.text
    return response.json()


def statuses(plan):
    return [(line["family"], line["status"]) for line in plan["lines"]]


def test_plan_counts_lines_in_order_and_closes_after_the_warehouse_evaluation():
    client = login()
    warehouse_id = load_stock()
    preview = client.get("/api/inventory-plans/families", params={"warehouse_id": warehouse_id}).json()
    assert [row["family"] for row in preview["families"]] == ["Aceros", "Bombas", "Cables"]
    assert preview["families"][2]["sku_count"] == 2

    plan = create_plan(client, warehouse_id, families=["Cables"])
    assert plan["number"].startswith("PLN-")
    assert [line["family"] for line in plan["lines"]] == ["Cables", "Aceros", "Bombas"]
    assert plan["progress"]["lines_total"] == 3 and plan["progress"]["skus_total"] == 5
    assert client.post("/api/inventory-plans", json=dict(warehouse_id=warehouse_id, modality="DIAS", days=5,
                                                         responsible="Kevin")).status_code == 409

    first = start(client, plan)
    audit = first["audit"]
    assert audit["audit_type"] == "PARCIAL" and audit["plan_line_id"] == plan["lines"][0]["id"]
    assert sorted(line["snapshot_code"] for line in client.get(f"/api/audits/{audit['id']}/lines").json()) == ["C-1", "C-2"]
    # Una sola línea a la vez.
    assert client.post(f"/api/inventory-plans/{plan['id']}/start").status_code == 409
    # Un SKU de una línea que aún tiene turno se cuenta en su turno.
    steel = client.get("/api/products").json()
    steel_id = next(item["id"] for item in steel if item["code"] == "A-1")
    turn = client.post(f"/api/audits/{audit['id']}/lines", json={"product_id": steel_id, "physical_qty": 1})
    assert turn.status_code == 409 and "turno" in turn.json()["detail"]

    close_tramo(client, audit["id"])
    plan = get_plan(client, plan)
    assert statuses(plan)[0] == ("Cables", "CERRADA")
    assert plan["progress"]["lines_done"] == 1 and plan["progress"]["skus_pct"] == 40
    assert plan["progress"]["eri"] == 100
    pen = next(row for row in plan["progress"]["values"] if row["currency"] == "PEN")
    assert pen["total"] == 865 and pen["done"] == 45

    # Con el plan abierto no se crean tomas generales ni parciales; entre líneas, sí selectivas.
    general = client.post("/api/audits", json={"warehouse_id": warehouse_id, "period": "2026-12", "responsible": "K"})
    assert general.status_code == 409 and plan["number"] in general.json()["detail"]
    selective = client.post("/api/audits", json={"warehouse_id": warehouse_id, "period": "2026-12",
                                                 "responsible": "K", "audit_type": "SELECTIVA"})
    assert selective.status_code == 201, selective.text
    assert client.post(f"/api/inventory-plans/{plan['id']}/start").status_code == 409
    assert client.post(f"/api/audits/{selective.json()['id']}/cancel",
                       json={"reason": "Selectiva de prueba terminada"}).status_code == 200

    # Posponer: una sola vez, con motivo; la línea pasa al final.
    steel_line = plan["lines"][1]["id"]
    url = f"/api/inventory-plans/{plan['id']}/lines/{steel_line}/postpone"
    assert client.post(url, json={"reason": "corto"}).status_code == 422
    postponed = client.post(url, json={"reason": "Zona de aceros bloqueada por descarga"})
    assert postponed.status_code == 200
    assert [line["family"] for line in postponed.json()["lines"]] == ["Cables", "Bombas", "Aceros"]
    assert client.post(url, json={"reason": "Zona de aceros bloqueada otra vez"}).status_code == 409

    second = start(client, plan)["audit"]
    # SKU de una línea ya cerrada: entra como sobrante en la línea actual, sin stock de sistema.
    cable_id = next(item["id"] for item in steel if item["code"] == "C-1")
    surplus = client.post(f"/api/audits/{second['id']}/lines", json={"product_id": cable_id, "physical_qty": 2})
    assert surplus.status_code == 201, surplus.text
    assert surplus.json()["system_qty"] == 0
    close_tramo(client, second["id"])
    third = start(client, plan)["audit"]
    close_tramo(client, third["id"], exact=False)

    plan = get_plan(client, plan)
    assert plan["status"] == "EVALUACION"
    assert plan["progress"]["lines_pct"] == 100
    assert plan["progress"]["counted"] == 6 and plan["progress"]["exact"] == 4
    close_url = f"/api/inventory-plans/{plan['id']}/close"
    assert client.post(close_url, json={"reason": ""}).status_code == 400
    evaluation = client.post(f"/api/inventory-plans/{plan['id']}/evaluation", json={"scores": SCORES})
    assert evaluation.status_code == 200 and evaluation.json()["evaluation"]["score_percent"] == 80
    closed = client.post(close_url, json={"reason": ""})
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "CERRADO" and closed.json()["next_plan"] is None

    # Dashboard: la ubicación reúne el último conteo cerrado de cada familia.
    report = client.get("/api/dashboard/management", params={"warehouse_id": warehouse_id}).json()
    location = report["locations"][0]
    assert location["rolling"]["families"] == 3
    assert location["metrics"]["counted"] == 6
    assert report["current"]["counted"] == 6
    assert client.post("/api/audits", json={"warehouse_id": warehouse_id, "period": "2026-12",
                                            "responsible": "K"}).status_code == 201


def test_expired_plan_gives_grace_to_a_counted_line_and_closes_partially():
    client = login()
    warehouse_id = load_stock()
    today = plans.lima_today()
    plan = create_plan(client, warehouse_id, modality="RANGO", start_date=today.isoformat(),
                       end_date=(today + timedelta(days=2)).isoformat())
    audit = start(client, plan)["audit"]
    assert count_all(client, audit["id"])["status"] == "CONCILIACION"

    set_today(today + timedelta(days=3))
    plan = get_plan(client, plan)
    assert plan["status"] == "ABIERTO" and plan["expired"]
    assert any("gracia" in alert["text"] for alert in plan["alerts"])
    assert client.post(f"/api/inventory-plans/{plan['id']}/start").status_code == 409
    assert client.post(f"/api/audits/{audit['id']}/prepare-close").status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/close").status_code == 200

    plan = get_plan(client, plan)
    assert plan["status"] == "EVALUACION"
    assert client.post(f"/api/inventory-plans/{plan['id']}/evaluation", json={"scores": SCORES}).status_code == 200
    close_url = f"/api/inventory-plans/{plan['id']}/close"
    assert client.post(close_url, json={"reason": ""}).status_code == 422
    closed = client.post(close_url, json={"reason": "Inventario anual priorizado por auditoría externa"})
    assert closed.status_code == 200, closed.text
    result = closed.json()
    assert result["status"] == "CERRADO_PARCIAL"
    assert statuses(result) == [("Aceros", "CERRADA"), ("Bombas", "NO_CONTADA"), ("Cables", "NO_CONTADA")]
    assert result["progress"]["lines_pct"] == 33.33


def test_line_still_counting_when_the_grace_ends_becomes_inconclusive():
    client = login()
    warehouse_id = load_stock()
    today = plans.lima_today()
    plan = create_plan(client, warehouse_id, days=1)
    audit = start(client, plan)["audit"]

    set_today(today + timedelta(days=1))
    plan = get_plan(client, plan)
    assert plan["status"] == "EVALUACION"
    assert statuses(plan)[0] == ("Aceros", "INCONCLUSA")
    assert client.get(f"/api/audits/{audit['id']}/lines").status_code == 200
    with SessionLocal() as db:
        assert db.get(models.Audit, audit["id"]).status == "ANULADO"


def test_cyclic_plan_renews_with_carried_lines_first_and_appends_new_families():
    client = login()
    warehouse_id = load_stock()
    today = plans.lima_today()
    plan = create_plan(client, warehouse_id, modality="CICLICO", cycle_days=7, max_idle_days=30)
    assert plan["max_idle_days"] == 30 and plan["end_date"] == (today + timedelta(days=6)).isoformat()
    close_tramo(client, start(client, plan)["audit"]["id"])

    set_today(today + timedelta(days=7))
    assert get_plan(client, plan)["status"] == "EVALUACION"
    assert client.post(f"/api/inventory-plans/{plan['id']}/evaluation", json={"scores": SCORES}).status_code == 200
    closed = client.post(f"/api/inventory-plans/{plan['id']}/close",
                         json={"reason": "Ciclo corto por cierre contable"}).json()
    assert closed["status"] == "CERRADO_PARCIAL"
    following = get_plan(client, closed["next_plan"])
    assert following["cycle_number"] == 2 and following["series_id"] == plan["id"]
    assert [(line["family"], line["origin"]) for line in following["lines"]] == [
        ("Bombas", "ARRASTRE"), ("Cables", "ARRASTRE"), ("Aceros", "PLAN")]

    # Una familia nueva en la base se agrega al final al iniciar la siguiente línea.
    load_stock(STOCK + [("D-1", "Drenes", 5, 2, "PEN")])
    started = start(client, following)
    assert [(line["family"], line["origin"]) for line in started["plan"]["lines"]][-1] == ("Drenes", "AGREGADA")
    close_tramo(client, started["audit"]["id"])

    # Reconteo (solo administrador): la línea cerrada entra como la siguiente.
    bombas = started["plan"]["lines"][0]["id"]
    recount_url = f"/api/inventory-plans/{following['id']}/lines/{bombas}/recount"
    assert login("PLANUSER").post(recount_url, json={"reason": "Diferencia sospechosa en bombas"}).status_code == 403
    recount = client.post(recount_url, json={"reason": "Diferencia sospechosa en bombas"})
    assert recount.status_code == 200, recount.text
    assert statuses(recount.json())[:2] == [("Bombas", "PENDIENTE"), ("Cables", "PENDIENTE")]
    assert recount.json()["lines"][0]["recount"] is True


def test_admin_cancels_a_plan_and_its_open_line():
    client = login()
    warehouse_id = load_stock()
    plan = create_plan(client, warehouse_id)
    audit = start(client, plan)["audit"]
    url = f"/api/inventory-plans/{plan['id']}/cancel"
    assert login("PLANUSER").post(url, json={"reason": "Plan creado por error"}).status_code == 403
    cancelled = client.post(url, json={"reason": "Plan creado por error"})
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "ANULADO"
    with SessionLocal() as db:
        assert db.get(models.Audit, audit["id"]).status == "ANULADO"
    assert client.post("/api/audits", json={"warehouse_id": warehouse_id, "period": "2026-12",
                                            "responsible": "K"}).status_code == 201


def test_annulled_line_audit_returns_the_line_to_pending():
    client = login()
    warehouse_id = load_stock()
    plan = create_plan(client, warehouse_id)
    audit = start(client, plan)["audit"]
    assert client.post(f"/api/audits/{audit['id']}/cancel", json={"reason": "Conteo iniciado por error"}).status_code == 200
    plan = get_plan(client, plan)
    assert statuses(plan)[0] == ("Aceros", "PENDIENTE")
    assert start(client, plan)["plan"]["lines"][0]["status"] == "EN_CONTEO"


def test_plan_with_selected_lines_counts_only_those_lines_in_the_chosen_order():
    client = login()
    warehouse_id = load_stock()
    base = dict(warehouse_id=warehouse_id, modality="DIAS", days=5, responsible="Kevin", scope="SELECCION")
    assert client.post("/api/inventory-plans", json=base | {"families": []}).status_code == 422
    unknown = client.post("/api/inventory-plans", json=base | {"families": ["Cables", "Inexistente"]})
    assert unknown.status_code == 409 and "Inexistente" in unknown.json()["detail"]

    plan = create_plan(client, warehouse_id, scope="SELECCION", families=["cables", "Bombas"])
    assert plan["scope"] == "SELECCION"
    assert [line["family"] for line in plan["lines"]] == ["Cables", "Bombas"]
    assert plan["progress"]["skus_total"] == 3

    # Una familia nueva en la base no se agrega a un plan de líneas elegidas.
    load_stock(STOCK + [("D-1", "Drenes", 5, 2, "PEN")])
    started = start(client, plan)
    assert [line["family"] for line in started["plan"]["lines"]] == ["Cables", "Bombas"]
    close_tramo(client, started["audit"]["id"])
    close_tramo(client, start(client, plan)["audit"]["id"])
    assert get_plan(client, plan)["status"] == "EVALUACION"


def add_user(username, permissions='["audits","dashboard"]'):
    with SessionLocal() as db:
        user = models.User(username=username, display_name=username.title(), role="USUARIO",
                           password_hash=hash_password(PASSWORD), permissions_json=permissions,
                           active=True, must_change_password=False)
        db.add(user)
        db.commit()
        return user.id


def user_id(username):
    with SessionLocal() as db:
        return db.query(models.User).filter_by(username=username).one().id


def test_parallel_lines_each_with_its_own_gestor_and_no_crossings():
    admin = login()
    warehouse_id = load_stock()
    second_id = add_user("GESTOR2", '["audits","dashboard","master_data"]')
    first, second = login("PLANUSER"), login("GESTOR2")
    plan = create_plan(admin, warehouse_id, max_parallel=2)
    assert plan["max_parallel"] == 2 and plan["slots_free"] == 2

    # Cada usuario inicia su propia línea; solo un administrador asigna líneas a otros.
    url = f"/api/inventory-plans/{plan['id']}/start"
    assert first.post(url, json={"assignee_id": second_id}).status_code == 403
    mine = first.post(url, json={})
    assert mine.status_code == 200, mine.text
    first_audit = mine.json()["audit"]
    assert first_audit["assigned_user_id"] == user_id("PLANUSER") and first_audit["responsible"] == "Planuser"
    busy = first.post(url, json={})
    assert busy.status_code == 409 and first_audit["number"] in busy.json()["detail"]
    theirs = second.post(url, json={})
    assert theirs.status_code == 200, theirs.text
    second_audit = theirs.json()["audit"]
    plan = get_plan(admin, plan)
    assert [(line["family"], line["assignee_name"]) for line in plan["active_lines"]] == [
        ("Aceros", "Planuser"), ("Bombas", "Gestor2")]
    assert plan["slots_free"] == 0 and plan["next_line_id"] is None
    full = admin.post(url, json={})
    assert full.status_code == 409 and "máximo" in full.json()["detail"]
    gestores = {row["username"]: row for row in admin.get("/api/inventory-plans/gestores").json()}
    assert gestores["GESTOR2"]["open_audit"]["number"] == second_audit["number"]
    assert gestores["PLANADMIN"]["open_audit"] is None

    # Nadie modifica la toma de otro gestor; un SKU de otra línea en conteo se rechaza con su gestor.
    lines = first.get(f"/api/audits/{first_audit['id']}/lines").json()
    batch = {"lines": [{"line_id": line["id"], "physical_qty": line["system_qty"]} for line in lines]}
    denied = second.post(f"/api/audits/{first_audit['id']}/complete-count", json=batch)
    assert denied.status_code == 403 and "Planuser" in denied.json()["detail"]
    assert second.post(f"/api/audits/{first_audit['id']}/cancel", json={"reason": "Intento de anular ajena"}).status_code == 403
    steel_id = next(item["id"] for item in admin.get("/api/products").json() if item["code"] == "A-1")
    crossed = second.post(f"/api/audits/{second_audit['id']}/lines", json={"product_id": steel_id, "physical_qty": 1})
    assert crossed.status_code == 409 and "en conteo por Planuser" in crossed.json()["detail"]

    # Con líneas en conteo, la base de stock no cambia (salvo un administrador).
    with SessionLocal() as db:
        base_id = db.query(models.StockImport).filter_by(is_current=True).one().id
    locked = second.post(f"/api/stock-imports/{base_id}/activate")
    assert locked.status_code == 409 and plan["number"] in locked.json()["detail"]

    # El administrador puede hacerlo todo: cerrar la línea ajena, reasignar y cambiar el límite.
    close_tramo(admin, first_audit["id"])
    assign_url = f"/api/inventory-plans/{plan['id']}/lines/{plan['active_lines'][1]['id']}/assign"
    assert first.post(assign_url, json={"assignee_id": user_id("PLANUSER")}).status_code == 403
    reassigned = admin.post(assign_url, json={"assignee_id": user_id("PLANUSER")})
    assert reassigned.status_code == 200, reassigned.text
    assert reassigned.json()["active_lines"][0]["assignee_name"] == "Planuser"
    assert second.post(f"/api/audits/{second_audit['id']}/evaluation").status_code == 403
    close_tramo(first, second_audit["id"])
    parallel_url = f"/api/inventory-plans/{plan['id']}/parallel"
    assert first.post(parallel_url, json={"max_parallel": 3}).status_code == 403
    assert admin.post(parallel_url, json={"max_parallel": 9}).status_code == 422
    assert admin.post(parallel_url, json={"max_parallel": 3}).json()["max_parallel"] == 3

    # La línea se puede elegir fuera del orden; el administrador la asigna a cualquier gestor.
    cables = next(line for line in get_plan(admin, plan)["lines"] if line["family"] == "Cables")
    chosen = admin.post(url, json={"line_id": cables["id"], "assignee_id": second_id})
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["audit"]["responsible"] == "Gestor2"
    assert admin.post(url, json={"line_id": cables["id"]}).status_code == 409
    events = [event["action"] for event in get_plan(admin, plan)["events"]]
    assert {"LINEA_REASIGNADA", "LIMITE_PARALELO"} <= set(events)


def test_expiry_resolves_each_parallel_line_on_its_own():
    admin = login()
    warehouse_id = load_stock()
    today = plans.lima_today()
    plan = create_plan(admin, warehouse_id, days=2, max_parallel=2)
    counted = start(admin, plan)["audit"]
    url = f"/api/inventory-plans/{plan['id']}/start"
    pending = admin.post(url, json={"assignee_id": user_id("PLANUSER")})
    assert pending.status_code == 200, pending.text
    assert count_all(admin, counted["id"])["status"] == "CONCILIACION"

    set_today(today + timedelta(days=2))
    plan = get_plan(admin, plan)
    assert plan["status"] == "ABIERTO" and statuses(plan)[:2] == [("Aceros", "EN_CONTEO"), ("Bombas", "INCONCLUSA")]
    with SessionLocal() as db:
        assert db.get(models.Audit, pending.json()["audit"]["id"]).status == "ANULADO"
    assert admin.post(f"/api/audits/{counted['id']}/prepare-close").status_code == 200
    assert admin.post(f"/api/audits/{counted['id']}/close").status_code == 200
    assert get_plan(admin, plan)["status"] == "EVALUACION"


def test_lines_sharing_locations_are_not_counted_in_parallel_unless_an_admin_authorizes_it():
    admin = login()
    warehouse_id = load_stock([
        ("A-1", "Aceros", 10, 50, "PEN", "R-01"), ("A-2", "Aceros", 4, 80, "PEN", "R-02"),
        ("B-1", "Bombas", 2, 30, "USD", " r-02 "), ("B-1", "Bombas", 1, 30, "USD", "R-09"),
        ("C-1", "Cables", 6, 5, "PEN", "R-03"), ("C-2", "Cables", 3, 5, "PEN", ""),
    ])
    add_user("GESTOR2")
    add_user("GESTOR3")
    plan = create_plan(admin, warehouse_id, max_parallel=3)
    url = f"/api/inventory-plans/{plan['id']}/start"
    assert login("PLANUSER").post(url, json={}).json()["audit"]["responsible"] == "Planuser"

    # Bombas comparte R-02 con Aceros (en conteo): se sugiere y se inicia Cables, que no comparte nada.
    plan = get_plan(admin, plan)
    bombas, cables = (next(line for line in plan["lines"] if line["family"] == name) for name in ("Bombas", "Cables"))
    assert plan["locations_known"] is True and plan["suggested_line_id"] == cables["id"]
    crossing = plan["conflicts"][str(bombas["id"])][0]
    assert (crossing["family"], crossing["assignee_name"], crossing["locations"]) == ("Aceros", "Planuser", ["R-02"])
    assert str(cables["id"]) not in plan["conflicts"]
    second = login("GESTOR2").post(url, json={})
    assert second.status_code == 200, second.text
    assert next(line["family"] for line in second.json()["plan"]["lines"] if line["audit_id"] == second.json()["audit"]["id"]) == "Cables"

    # Un usuario no puede iniciar la línea con cruces; el administrador solo con motivo, y queda en la bitácora.
    denied = login("GESTOR3").post(url, json={"line_id": bombas["id"]})
    assert denied.status_code == 409 and "R-02" in denied.json()["detail"] and "Aceros (Planuser)" in denied.json()["detail"]
    assert login("GESTOR3").post(url, json={}).status_code == 409
    no_reason = admin.post(url, json={"line_id": bombas["id"], "force_reason": "corto"})
    assert no_reason.status_code == 409 and "motivo" in no_reason.json()["detail"]
    forced = admin.post(url, json={"line_id": bombas["id"], "assignee_id": user_id("GESTOR3"),
                                   "force_reason": "Aceros ya terminó de contar el rack R-02"})
    assert forced.status_code == 200, forced.text
    assert any("compartiendo ubicaciones" in warning for warning in forced.json()["warnings"])
    events = get_plan(admin, plan)["events"]
    assert any(event["action"] == "CRUCE_AUTORIZADO" and "Motivo: Aceros ya terminó de contar el rack R-02" in event["details"] for event in events)


def test_without_locations_in_the_stock_base_crossings_cannot_be_detected():
    admin = login()
    warehouse_id = load_stock()
    plan = create_plan(admin, warehouse_id, max_parallel=2)
    start(admin, plan)
    plan = get_plan(admin, plan)
    assert plan["locations_known"] is False and plan["conflicts"] == {}
    assert plan["suggested_line_id"] == plan["lines"][1]["id"]
