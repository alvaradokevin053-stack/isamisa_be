"""Planes de inventario parcial: conteo por líneas (familias) en orden, plazos, cierre y ciclos."""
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


def test_plan_counts_lines_in_order_and_closes_without_a_warehouse_evaluation():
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


def add_user(username, permissions='["audits","dashboard"]', role="USUARIO"):
    with SessionLocal() as db:
        user = models.User(username=username, display_name=username.title(), role=role,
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

    # Un usuario inicia su propia línea; solo un administrador o supervisor delega líneas a otros.
    url = f"/api/inventory-plans/{plan['id']}/start"
    assert first.post(url, json={"assignee_id": second_id}).status_code == 403
    mine = first.post(url, json={})
    assert mine.status_code == 200, mine.text
    first_audit = mine.json()["audit"]
    assert first_audit["assigned_user_id"] == user_id("PLANUSER") and first_audit["responsible"] == "Planuser"
    # Con una línea en conteo, otra en paralelo solo la abre un administrador o supervisor, aunque haya cupo.
    for client in (first, second):
        busy = client.post(url, json={})
        assert busy.status_code == 403 and "supervisor" in busy.json()["detail"]
    theirs = admin.post(url, json={"assignee_id": second_id})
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
    assert second.post(f"/api/audits/{second_audit['id']}/complete-count", json={"lines": []}).status_code == 403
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
    assert {"LINEA_REASIGNADA", "LIMITE_PARALELO", "LINEA_PARALELA"} <= set(events)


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
    second = admin.post(url, json={"assignee_id": user_id("GESTOR2")})
    assert second.status_code == 200, second.text
    assert next(line["family"] for line in second.json()["plan"]["lines"] if line["audit_id"] == second.json()["audit"]["id"]) == "Cables"

    # Un usuario no abre líneas en paralelo; un supervisor o administrador abre la línea con cruces solo con motivo,
    # y queda en la bitácora.
    assert login("GESTOR3").post(url, json={"line_id": bombas["id"]}).status_code == 403
    add_user("SUPER1", role="SUPERVISOR")
    denied = login("SUPER1").post(url, json={"line_id": bombas["id"], "assignee_id": user_id("GESTOR3")})
    assert denied.status_code == 409 and "R-02" in denied.json()["detail"] and "Aceros (Planuser)" in denied.json()["detail"]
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


def base_families():
    with SessionLocal() as db:
        base = db.query(models.StockImport).filter_by(is_current=True).one()
        return base.id, {line.code: line.family for line in db.query(models.StockLine).filter_by(stock_import_id=base.id)}


def line_totals(client, plan):
    return {line["family"]: (line["status"], line["sku_count"], line["values"]) for line in get_plan(client, plan)["lines"]}


def toma(client, audit):
    return {line["snapshot_code"]: line for line in client.get(f"/api/audits/{audit['id']}/lines").json()}


def actions(client, audit):
    return [event["action"] for event in client.get(f"/api/audits/{audit['id']}/history").json()]


def count(client, line, quantity):
    response = client.put(f"/api/audit-lines/{line['id']}", json={"physical_qty": quantity, "condition": "NORMAL"})
    assert response.status_code == 200, response.text


def parallel_plan(rows=STOCK, **fields):
    """Aceros (administrador) y Bombas (PLANUSER) en conteo a la vez; Cables pendiente."""
    admin, warehouse_id = login(), load_stock(rows)
    second = login("PLANUSER")
    plan = create_plan(admin, warehouse_id, **{"max_parallel": 2, **fields})
    steel = start(admin, plan)["audit"]
    pumps = admin.post(f"/api/inventory-plans/{plan['id']}/start", json={"assignee_id": user_id("PLANUSER")})
    assert pumps.status_code == 200, pumps.text
    return admin, second, plan, steel, pumps.json()["audit"]


def change(client, line, family, **fields):
    return client.post(f"/api/audit-lines/{line['id']}/family", json={"family": family, "reason": "Mal clasificado en el ERP", **fields})


def product_id(code):
    with SessionLocal() as db:
        return db.query(models.Product).filter_by(code=code).one().id


def test_sku_sent_to_a_line_in_count_enters_its_toma_and_the_central_base():
    admin, second, plan, steel, pumps = parallel_plan(STOCK + [("A-3", "Aceros", 5, 10, "PEN")])
    base_id, _ = base_families()
    lines = toma(admin, steel)
    options = {item["family"]: item for item in admin.get(f"/api/audit-lines/{lines['A-2']['id']}/families").json()["options"]}
    assert (options["Bombas"]["kind"], options["Bombas"]["effect"], options["Bombas"]["audit_number"]) == ("CONTEO", "TRANSFERIR", pumps["number"])
    assert (options["Cables"]["kind"], options["Cables"]["effect"]) == ("PENDIENTE", "TRANSFERIR")
    feed = second.get(f"/api/audits/{pumps['id']}/changes").json()
    assert feed["events"] == []

    # Sin contar, llega por contar; ya contado, llega con su cantidad y su diferencia.
    moved = change(admin, lines["A-2"], "Bombas")
    assert moved.status_code == 200, moved.text
    assert moved.json()["effect"] == "TRANSFERIR" and pumps["number"] in moved.json()["message"]
    received = toma(second, pumps)["A-2"]
    assert (received["system_qty"], received["physical_qty"], received["snapshot_family"]) == (4, None, "Bombas")
    assert change(admin, lines["A-3"], "Bombas", physical_qty=4).status_code == 200  # escrito sin guardar
    received = toma(second, pumps)["A-3"]
    assert (received["physical_qty"], received["difference"], received["reason"]) == (4, -1, "FALTANTE")
    note = dict(notes="Caja abierta", count_reason="OTROS: caja abierta", condition="FALLADO", location_code="R-9", lot="L1")
    back = change(second, received, "Aceros", physical_qty=4, **note)
    assert back.status_code == 200, back.text
    kept = toma(admin, steel)["A-3"]
    assert (kept["physical_qty"], kept["notes"], kept["reason"], kept["condition"], kept["location_code"], kept["lot"]) == (
        4, "Caja abierta", "OTROS: caja abierta", "FALLADO", "R-9", "L1")
    assert change(admin, kept, "Bombas").status_code == 200
    received = toma(second, pumps)["A-3"]
    assert (received["physical_qty"], received["notes"], received["condition"]) == (4, "Caja abierta", "FALLADO")

    assert set(toma(admin, steel)) == {"A-1"}
    assert line_totals(admin, plan) == {"Aceros": ("EN_CONTEO", 1, {"PEN": 500.0}),
                                        "Bombas": ("EN_CONTEO", 3, {"PEN": 370.0, "USD": 60.0}), "Cables": ("PENDIENTE", 2, {"PEN": 45.0})}
    assert base_families() == (base_id, {"A-1": "Aceros", "A-2": "Bombas", "A-3": "Bombas", "B-1": "Bombas",
                                         "C-1": "Cables", "C-2": "Cables", "Z-0": "Cables"})
    changes = second.get(f"/api/audits/{pumps['id']}/changes", params={"after": feed["last"]}).json()
    assert [(event["action"], event["code"], event["counted_qty"]) for event in changes["events"]][:1] == [("RECIBIR_SKU", "A-2", None)]
    assert changes["events"][-1]["code"] == "A-3" and changes["events"][-1]["counted_qty"] == 4
    # La toma receptora se cierra con el SKU incluido y el registro antiguo ya no se edita desde la de origen.
    assert change(admin, lines["A-2"], "Cables").status_code == 200  # el administrador sí edita la otra toma
    close_tramo(second, pumps["id"])
    assert change(admin, received, "Cables").status_code == 409


def test_sku_sent_to_a_pending_line_is_counted_in_its_turn_and_the_last_one_closes_the_toma():
    admin, second, plan, steel, pumps = parallel_plan()
    sent = change(second, toma(second, pumps)["B-1"], "Cables")
    assert sent.status_code == 200, sent.text
    assert sent.json()["audit_annulled"] is True
    assert line_totals(admin, plan) == {"Aceros": ("EN_CONTEO", 2, {"PEN": 820.0}), "Bombas": ("SIN_STOCK", 0, {}),
                                        "Cables": ("PENDIENTE", 3, {"PEN": 45.0, "USD": 60.0})}
    # Una línea que se quedó sin stock vuelve a pendiente al recibir un SKU.
    assert change(admin, toma(admin, steel)["A-2"], "Bombas").status_code == 200
    assert line_totals(admin, plan)["Bombas"] == ("PENDIENTE", 1, {"PEN": 320.0})
    close_tramo(admin, steel["id"])
    seen = {}
    for _ in range(2):
        audit = start(admin, plan)["audit"]
        seen |= {code: line["snapshot_family"] for code, line in toma(admin, audit).items()}
        close_tramo(admin, audit["id"])
    assert seen == {"A-2": "Bombas", "B-1": "Cables", "C-1": "Cables", "C-2": "Cables"}


def test_count_sent_to_a_pending_line_waits_for_its_turn_or_is_brought_back():
    admin, second, plan, steel, pumps = parallel_plan()
    sent = dict(physical_qty=3, notes="Etiqueta rota", condition="FALLADO", location_code="R-7")
    lines = toma(admin, steel)
    assert "con conteo 3" in change(admin, lines["A-2"], "Cables", **sent).json()["message"]
    # Otra línea lo trae antes del turno: ve lo registrado y lo conserva si no lo cambia.
    url = f"/api/audits/{pumps['id']}"
    origin = second.get(f"{url}/products/{product_id('A-2')}/origin").json()
    assert origin["kind"] == "PENDIENTE" and origin["registered"]["by"] == steel["responsible"]
    assert (origin["registered"]["physical_qty"], origin["registered"]["notes"]) == (3, "Etiqueta rota")
    brought = second.post(f"{url}/bring", json={"product_id": product_id("A-2"), "reason": "Es una bomba"}).json()["line"]
    assert (brought["physical_qty"], brought["notes"], brought["condition"], brought["location_code"], brought["reason"]) == (
        3, "Etiqueta rota", "FALLADO", "R-7", "FALTANTE")
    # Devuelto a la línea pendiente, su toma se inicia con el conteo puesto y lo demás por contar.
    assert change(second, brought, "Cables").status_code == 200
    close_tramo(second, pumps["id"])
    started = admin.post(f"/api/inventory-plans/{plan['id']}/start", json={"assignee_id": user_id("PLANUSER")}).json()
    assert any("contrástalo" in text for text in started["warnings"])
    cables = toma(second, started["audit"])
    assert (cables["A-2"]["physical_qty"], cables["A-2"]["notes"], cables["A-2"]["condition"]) == (3, "Etiqueta rota", "FALLADO")
    assert cables["C-1"]["physical_qty"] is None
    with SessionLocal() as db:
        assert db.query(models.CarriedCount).count() == 0
    close_tramo(second, started["audit"]["id"])


def test_sku_sent_to_a_line_outside_the_plan_is_still_counted_once():
    admin, second, plan, steel, pumps = parallel_plan(STOCK + [("B-2", "Bombas", 1, 5, "PEN"), ("D-2", "Drones", 3, 5, "PEN")],
                                                      scope="SELECCION", families=["Aceros", "Bombas", "Cables"])
    lines, pump_lines = toma(admin, steel), toma(second, pumps)
    here = change(second, pump_lines["B-2"], "Drones")
    assert here.status_code == 200, here.text
    assert here.json()["effect"] == "RECLASIFICAR" and here.json()["line"]["snapshot_family"] == "Drones"
    created = change(admin, lines["A-2"], "Repuestos", new_line=True)
    assert created.json()["line"]["snapshot_family"] == "REPUESTOS" and set(toma(admin, steel)) == {"A-1", "A-2"}
    assert (base_families()[1]["B-2"], base_families()[1]["A-2"]) == ("Drones", "REPUESTOS")
    assert set(line_totals(admin, plan)) == {"Aceros", "Bombas", "Cables"}  # el plan no crece solo
    # Si un supervisor agrega después la línea, no vuelve a contar el SKU que ya se cuenta en Bombas.
    added = admin.post(f"/api/inventory-plans/{plan['id']}/lines", json={"family": "Drones", "reason": "Se decidió incluir drones"})
    assert added.status_code in (200, 201), added.text
    drones = admin.post(f"/api/inventory-plans/{plan['id']}/start", json={
        "line_id": get_plan(admin, plan)["lines"][-1]["id"], "extend": True})
    assert drones.status_code == 200, drones.text
    assert set(toma(admin, drones.json()["audit"])) == {"D-2"}


def test_sku_is_brought_from_a_line_in_count_or_pending():
    admin, second, plan, steel, pumps = parallel_plan()
    url = f"/api/audits/{pumps['id']}"
    count(admin, toma(admin, steel)["A-2"], 3)
    origin = second.get(f"{url}/products/{product_id('A-2')}/origin").json()
    assert (origin["kind"], origin["family"], origin["line"], origin["registered"]["physical_qty"], origin["system_qty"], origin["can_bring"],
            origin["audit_number"]) == ("CONTEO", "Aceros", "Bombas", 3, 4, True, steel["number"])
    payload = {"product_id": product_id("A-2"), "reason": "Es una bomba", "physical_qty": 5}
    assert second.post(f"{url}/lines", json={"product_id": product_id("A-2")}).status_code == 409
    assert second.post(f"{url}/bring", json={**payload, "kind": "PENDIENTE"}).status_code == 409  # cambió la situación
    assert second.post(f"{url}/bring", json={**payload, "reason": "x"}).status_code == 422
    brought = second.post(f"{url}/bring", json={**payload, "kind": "CONTEO"})
    assert brought.status_code == 201, brought.text
    assert (brought.json()["line"]["system_qty"], brought.json()["line"]["physical_qty"], brought.json()["line"]["reason"]) == (4, 5, "SOBRANTE")  # lo contrastado reemplaza
    assert set(toma(admin, steel)) == {"A-1"} and "SKU_EXTRAIDO" in actions(admin, steel)
    assert second.post(f"{url}/bring", json=payload).status_code == 409

    # De una línea pendiente: ya no se contará en su turno.
    pending = second.post(f"{url}/bring", json={"product_id": product_id("C-1"), "reason": "Cable de bomba"})
    assert pending.status_code == 201, pending.text
    assert (pending.json()["kind"], pending.json()["line"]["system_qty"]) == ("PENDIENTE", 6)
    assert line_totals(admin, plan) == {"Aceros": ("EN_CONTEO", 1, {"PEN": 500.0}),
                                        "Bombas": ("EN_CONTEO", 3, {"PEN": 350.0, "USD": 60.0}), "Cables": ("PENDIENTE", 1, {"PEN": 15.0})}
    # El último SKU de la otra toma: se anula y su línea queda sin stock.
    last = second.post(f"{url}/bring", json={"product_id": product_id("A-1"), "reason": "También es bomba"})
    assert last.json()["source_annulled"] is True and line_totals(admin, plan)["Aceros"][0] == "SIN_STOCK"
    assert base_families()[1] == {"A-1": "Bombas", "A-2": "Bombas", "B-1": "Bombas", "C-1": "Bombas", "C-2": "Cables", "Z-0": "Cables"}
    with SessionLocal() as db:
        assert {item.family for item in db.query(models.Product).filter(models.Product.code.in_(["A-1", "A-2", "C-1"]))} == {"Bombas"}
    close_tramo(second, pumps["id"])
    cables = start(second, plan)["audit"]
    assert set(toma(second, cables)) == {"C-2"}


def test_sku_already_counted_in_another_toma_is_brought_without_system_stock():
    admin, second, plan, steel, pumps = parallel_plan()
    count_all(admin, steel["id"])  # Aceros terminó su conteo: su stock ya está contado
    lines = toma(second, pumps)
    options = {item["family"]: item for item in second.get(f"/api/audit-lines/{lines['B-1']['id']}/families").json()["options"]}
    assert (options["Aceros"]["kind"], options["Aceros"]["effect"]) == ("CONTADA", "RECLASIFICAR")
    brought = second.post(f"/api/audits/{pumps['id']}/bring", json={
        "product_id": product_id("A-2"), "reason": "Es una bomba", "physical_qty": 2})
    assert brought.status_code == 201, brought.text
    line = brought.json()["line"]
    assert (brought.json()["kind"], line["system_qty"], line["difference"], line["reason"]) == ("CONTADA", 0, 2, "SOBRANTE")
    assert toma(admin, steel)["A-2"]["system_qty"] == 4  # lo ya contado no se toca
    assert line_totals(admin, plan)["Bombas"] == ("EN_CONTEO", 1, {"USD": 60.0})
    assert base_families()[1]["A-2"] == "Bombas"


def test_products_registered_or_brought_enter_the_central_base():
    admin, second, plan, steel, pumps = parallel_plan()
    created = second.post(f"/api/audits/{pumps['id']}/products", json={"code": "N-1", "description": "Hallado", "physical_qty": 7, "unit_cost": 9})
    assert created.status_code == 201, created.text
    with SessionLocal() as db:
        db.add(models.Product(code="M-1", family="Aceros", description="Solo en el maestro"))
        db.commit()
        row = db.query(models.StockLine).filter_by(code="N-1").one()
        # Lo contado es un sobrante: la base conserva stock 0 hasta regularizarlo.
        assert (row.family, row.quantity, row.unit_cost) == ("Bombas", 0, 9)
    origin = second.get(f"/api/audits/{pumps['id']}/products/{product_id('M-1')}/origin").json()
    assert (origin["in_base"], origin["can_bring"], origin["kind"]) == (False, True, "LIBRE")
    brought = second.post(f"/api/audits/{pumps['id']}/bring", json={"product_id": product_id("M-1"), "reason": "Es una bomba"})
    assert brought.status_code == 201, brought.text
    assert base_families()[1]["M-1"] == "Bombas"
    assert line_totals(admin, plan)["Bombas"][1] == 1  # los hallazgos sin stock no cambian lo programado


def test_only_the_gestor_of_the_toma_moves_skus_into_it():
    admin, second, plan, steel, pumps = parallel_plan()
    assert second.post(f"/api/audits/{steel['id']}/bring", json={"product_id": product_id("B-1"), "reason": "Es acero"}).status_code == 403
    assert change(second, toma(admin, steel)["A-1"], "Bombas").status_code == 403


def test_progress_counts_every_line_and_a_supervisor_opens_and_delegates_parallel_lines():
    admin = login()
    warehouse_id = load_stock()
    add_user("SUPER1", role="SUPERVISOR")
    supervisor, user = login("SUPER1"), login("PLANUSER")
    base = dict(warehouse_id=warehouse_id, modality="DIAS", days=5, responsible="Kevin")
    assert user.post("/api/inventory-plans", json=base | {"max_parallel": 2}).status_code == 403
    plan = create_plan(user, warehouse_id)
    progress = plan["progress"]
    assert [segment["family"] for segment in progress["segments"]] == ["Aceros", "Bombas", "Cables"]
    assert (progress["lines_pending"], progress["lines_touched"], progress["lines_counting"]) == (3, 0, 0)

    url = f"/api/inventory-plans/{plan['id']}/start"
    first = user.post(url, json={})
    assert first.status_code == 200, first.text
    # El límite es una línea: el supervisor la amplía al abrir otra en paralelo y la delega a un gestor.
    assert supervisor.post(url, json={}).status_code == 409
    opened = supervisor.post(url, json={"extend": True, "assignee_id": user_id("PLANADMIN")})
    assert opened.status_code == 200, opened.text
    result = opened.json()["plan"]
    assert result["max_parallel"] == 2 and opened.json()["audit"]["responsible"] == "Planadmin"
    progress = result["progress"]
    assert [segment["status"] for segment in progress["segments"]] == ["EN_CONTEO", "EN_CONTEO", "PENDIENTE"]
    assert (progress["lines_counting"], progress["lines_touched"], progress["lines_pending"]) == (2, 2, 1)
    reassign = f"/api/inventory-plans/{plan['id']}/lines/{result['active_lines'][1]['id']}/assign"
    assert supervisor.post(reassign, json={"assignee_id": user_id("SUPER1")}).status_code == 200
    assert supervisor.post(f"/api/inventory-plans/{plan['id']}/parallel", json={"max_parallel": 3}).status_code == 200

    # Al cerrar su línea, el gestor no abre otra mientras siga una en conteo; al cerrarse todas, continúa.
    close_tramo(user, first.json()["audit"]["id"])
    assert user.post(url, json={}).status_code == 403
    close_tramo(supervisor, opened.json()["audit"]["id"])
    progress = get_plan(user, plan)["progress"]
    assert (progress["lines_closed"], progress["lines_touched"], progress["lines_pending"]) == (2, 2, 1)
    assert user.post(url, json={}).status_code == 200
    events = [event["action"] for event in get_plan(admin, plan)["events"]]
    assert events.count("LIMITE_PARALELO") == 2 and "LINEA_PARALELA" in events


def test_supervisor_adds_a_base_line_to_a_running_plan_at_the_end_or_as_the_next_one():
    admin = login()
    warehouse_id = load_stock(STOCK + [("D-1", "Drenes", 5, 2, "PEN"), ("E-1", "Ejes", 1, 100, "USD")])
    add_user("SUPER1", role="SUPERVISOR")
    supervisor = login("SUPER1")
    plan = create_plan(admin, warehouse_id, scope="SELECCION", families=["Cables", "Bombas"])
    url = f"/api/inventory-plans/{plan['id']}/lines"
    body = {"family": "drenes", "reason": "Faltaba en el plan del almacén"}
    assert login("PLANUSER").post(url, json=body).status_code == 403
    assert supervisor.post(url, json=body | {"reason": "corto"}).status_code == 422
    assert supervisor.post(url, json=body | {"family": "Cables"}).status_code == 409
    assert supervisor.post(url, json=body | {"family": "Inexistente"}).status_code == 409

    added = supervisor.post(url, json=body)
    assert added.status_code == 200, added.text
    lines = added.json()["lines"]
    assert [(line["family"], line["origin"]) for line in lines] == [
        ("Cables", "PLAN"), ("Bombas", "PLAN"), ("Drenes", "AGREGADA")]
    assert added.json()["progress"]["lines_total"] == 3 and added.json()["progress"]["skus_total"] == 4

    # Con Cables en conteo, «como la siguiente» queda antes de la primera pendiente.
    cables = start(admin, plan)["audit"]
    nxt = supervisor.post(url, json={"family": "Ejes", "placement": "SIGUIENTE", "reason": "Prioridad por auditoría externa"})
    assert nxt.status_code == 200, nxt.text
    assert [line["family"] for line in nxt.json()["lines"]] == ["Cables", "Ejes", "Bombas", "Drenes"]
    close_tramo(admin, cables["id"])
    assert next(line["family"] for line in start(admin, plan)["plan"]["lines"] if line["status"] == "EN_CONTEO") == "Ejes"
    events = [event for event in get_plan(admin, plan)["events"] if event["action"] == "LINEA_AGREGADA"]
    assert len(events) == 2 and "Motivo: Prioridad por auditoría externa" in events[0]["details"]


def test_adding_a_line_reopens_a_plan_waiting_to_be_closed():
    admin = login()
    warehouse_id = load_stock()
    plan = create_plan(admin, warehouse_id, scope="SELECCION", families=["Bombas"])
    close_tramo(admin, start(admin, plan)["audit"]["id"])
    assert get_plan(admin, plan)["status"] == "EVALUACION"
    added = admin.post(f"/api/inventory-plans/{plan['id']}/lines", json={"family": "Cables", "reason": "Se decidió incluir cables"})
    assert added.status_code == 200, added.text
    assert added.json()["status"] == "ABIERTO" and statuses(added.json())[-1] == ("Cables", "PENDIENTE")
    assert "vuelve a estar en curso" in added.json()["events"][0]["details"]


def test_general_inventory_consolidates_closed_lines_progressively():
    admin = login()
    warehouse_id = load_stock()
    plan = create_plan(admin, warehouse_id)
    url = f"/api/inventory-plans/{plan['id']}/consolidated"
    empty = admin.get(url).json()
    assert empty["totals"]["counted"] == 0 and empty["scope"]["lines_closed"] == 0 and not empty["scope"]["complete"]

    # Aceros se cierra con un sobrante de 1 unidad de A-1 (costo 50); Bombas queda en conteo; Cables, pendiente.
    steel = start(admin, plan)["audit"]
    close_tramo(admin, steel["id"], exact=False)
    start(admin, plan)
    report = admin.get(url).json()
    assert report["plan"]["number"] == plan["number"]
    assert (report["totals"]["counted"], report["totals"]["exact"], report["totals"]["over"]) == (2, 1, 1)
    assert report["totals"]["eri"] == 50
    pen = next(row for row in report["totals"]["money"] if row["currency"] == "PEN")
    assert pen["surplus"] == 50 and pen["shortage"] == 0 and pen["net"] == 50
    scope = report["scope"]
    assert (scope["lines_total"], scope["lines_closed"], scope["lines_counting"], scope["lines_missing"]) == (3, 1, 1, 1)
    assert scope["sku_closed"] == 2 and scope["sku_planned"] == 5 and scope["sku_pct"] == 40
    assert scope["first_cutoff"] and not scope["complete"]
    by_family = {line["family"]: line for line in report["lines"]}
    assert by_family["Aceros"]["official"] and by_family["Aceros"]["metrics"]["eri"] == 50
    assert by_family["Aceros"]["cutoff"] and by_family["Aceros"]["audit_number"] == steel["number"]
    assert not by_family["Bombas"]["official"] and by_family["Bombas"]["metrics"]["counted"] == 0
    assert by_family["Cables"]["metrics"] is None
    assert [group["currency"] for group in report["differences"]] == ["PEN"] and report["differences_total"] == 1
    pen_group = report["differences"][0]
    assert (pen_group["total"], pen_group["surpluses"], pen_group["surplus"], pen_group["net"]) == (1, 1, 50, 50)
    top = pen_group["items"][0]
    assert (top["code"], top["difference"], top["value"], top["line_family"]) == ("A-1", 1, 50, "Aceros")
    items = admin.get(url, params={"items": True}).json()["items"]
    assert sorted(item["code"] for item in items) == ["A-1", "A-2"] and items[0]["audit_number"] == steel["number"]

    # El Dashboard 360° suma la ubicación por líneas e indica el avance del plan.
    location = admin.get("/api/dashboard/management", params={"warehouse_id": warehouse_id}).json()["locations"][0]
    assert location["plan"]["number"] == plan["number"]
    assert (location["plan"]["lines_total"], location["plan"]["lines_closed"], location["plan"]["lines_counting"]) == (3, 1, 1)


def test_a_line_left_without_stock_adds_no_value_to_the_plan_or_the_general_inventory():
    admin = login()
    warehouse_id = load_stock()
    plan = create_plan(admin, warehouse_id)
    assert [line["family"] for line in plan["lines"]] == ["Aceros", "Bombas", "Cables"]
    # Bombas (la única línea en USD) se queda sin stock antes de su turno.
    load_stock([row for row in STOCK if row[1] != "Bombas"])
    close_tramo(admin, start(admin, plan)["audit"]["id"])
    started = start(admin, plan)
    assert statuses(started["plan"])[1] == ("Bombas", "SIN_STOCK")
    close_tramo(admin, started["audit"]["id"])

    progress = get_plan(admin, plan)["progress"]
    assert [row["currency"] for row in progress["values"]] == ["PEN"] and progress["values"][0]["pct"] == 100
    report = admin.get(f"/api/inventory-plans/{plan['id']}/consolidated").json()
    assert report["scope"]["complete"] and report["scope"]["sku_pct"] == 100
    assert [(row["currency"], row["pct"]) for row in report["scope"]["values"]] == [("PEN", 100)]


def test_differences_are_listed_per_currency_without_mixing_amounts():
    from app.plan_report import differences_by_currency
    item = lambda code, currency, difference, value: dict(code=code, currency=currency, difference=difference, value=value)
    groups = differences_by_currency([
        item("P-1", "PEN", -2, -349.4), item("U-1", "USD", 3, 979.17), item("P-2", "PEN", 1, 1200.0),
        item("P-3", "PEN", -1, -280.29), item("N-1", "PEN", -7, None), item("N-2", "USD", 2, None)], ["PEN", "USD"])
    # Las monedas siguen el orden del plan, sin comparar montos entre ellas; los SKU sin costo, al final y por cantidad.
    assert [group["currency"] for group in groups] == ["PEN", "USD", None]
    pen, usd, no_cost = groups
    assert [row["code"] for row in pen["items"]] == ["P-2", "P-1", "P-3"]
    assert (pen["shortages"], pen["surpluses"], pen["shortage"], pen["surplus"], pen["net"]) == (2, 1, 629.69, 1200.0, 570.31)
    assert (usd["total"], usd["net"]) == (1, 979.17)
    assert [row["code"] for row in no_cost["items"]] == ["N-1", "N-2"] and no_cost["net"] is None
    # Aunque USD tenga más valor en diferencias, el orden lo da el plan; sin orden, alfabético.
    assert [group["currency"] for group in differences_by_currency([item("U", "USD", 1, 9999.0), item("P", "PEN", 1, 1.0)], ["PEN", "USD"])] == ["PEN", "USD"]
    assert [group["currency"] for group in differences_by_currency([item("U", "USD", 1, 9999.0), item("P", "PEN", 1, 1.0)])] == ["PEN", "USD"]


def test_new_line_from_a_plan_toma_is_counted_by_the_next_plan():
    admin = login()
    warehouse_id = load_stock()
    plan = create_plan(admin, warehouse_id)
    steel = start(admin, plan)["audit"]
    lines = {line["snapshot_code"]: line for line in admin.get(f"/api/audits/{steel['id']}/lines").json()}
    moved = admin.post(f"/api/audit-lines/{lines['A-2']['id']}/family",
                       json={"family": "Perfiles", "reason": "Merece su propia línea", "new_line": True})
    assert moved.status_code == 200, moved.text
    assert moved.json()["effect"] == "RECLASIFICAR" and base_families()[1]["A-2"] == "PERFILES"
    assert "PERFILES" not in line_totals(admin, plan)  # el plan en curso no cambia solo
    assert admin.post(f"/api/inventory-plans/{plan['id']}/cancel", json={"reason": "Se reemplaza por otro plan"}).status_code == 200
    renewed = create_plan(admin, warehouse_id)
    assert line_totals(admin, renewed)["PERFILES"] == ("PENDIENTE", 1, {"PEN": 320.0})


def test_registered_product_takes_the_line_of_the_toma():
    admin = login()
    warehouse_id = load_stock()
    steel = start(admin, create_plan(admin, warehouse_id))["audit"]
    info = admin.get(f"/api/audits/{steel['id']}/families").json()
    assert info == {"line": "Aceros", "families": ["Aceros", "Bombas", "Cables"]}
    url = f"/api/audits/{steel['id']}/products"
    for code, family in (("N-1", ""), ("N-2", " aceros ")):
        created = admin.post(url, json={"code": code, "description": "Hallado", "family": family})
        assert created.status_code == 201, created.text
        assert created.json()["snapshot_family"] == "Aceros"
    with SessionLocal() as db:
        assert {db.query(models.Product).filter_by(code=code).one().family for code in ("N-1", "N-2")} == {"Aceros"}
    assert admin.get("/api/audits/9999/families").status_code == 404
