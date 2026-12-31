"""Pruebas del módulo MRP con una base temporal aislada, fase por fase."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

_db_temp = tempfile.TemporaryDirectory(prefix="gi_isamisa_mrp_test_")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_db_temp.name}/test.db")

from app.main import app  # noqa: E402
from app.database import Base, engine, SessionLocal  # noqa: E402
from app import models, mrp_models as m  # noqa: E402
from app.mrp_core import today  # noqa: E402
from app.security import hash_password  # noqa: E402

PASSWORD = "Clave-Segura-2026"
HASH = hash_password(PASSWORD)
TODAY = today()


def day(offset=0):
    return (TODAY + timedelta(days=offset)).isoformat()


@pytest.fixture(autouse=True)
def clean_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        for username, role, perms in (("ADM", "ADMIN", '["receipts"]'), ("SUP", "SUPERVISOR", '["receipts"]'), ("OPE", "USUARIO", '["receipts"]'), ("OUT", "USUARIO", '["audits"]')):
            db.add(models.User(username=username, display_name=username.title(), role=role, password_hash=HASH, permissions_json=perms, active=True, must_change_password=False))
        central = models.Warehouse(code="1001", name="Almacén Central")
        south = models.Warehouse(code="1002", name="Almacén Sur")
        db.add_all([central, south])
        db.flush()
        products = [("FIL1", "Filtro", "UND", "REPUESTOS", 10), ("VAC1", "Vacuna aviar", "DSS", "VETERINARIA", 2), ("ACE1", "Aceite", "GL", "LUBRICANTES", 20), ("GUA1", "Guantes", "PAR", "EPPS", 5)]
        for code, name, unit, line, cost in products:
            db.add(models.Product(code=code, description=name, unit=unit, family=line, unit_cost=cost))
        for warehouse, quantities in ((central, {"FIL1": 100, "VAC1": 40, "ACE1": 30, "GUA1": 12}), (south, {"FIL1": 500, "ACE1": 5})):
            base = models.StockImport(warehouse_id=warehouse.id, import_name="Base ERP", is_current=True, imported_at=datetime.now(timezone.utc) - timedelta(days=1))
            db.add(base)
            db.flush()
            for code, name, unit, line, cost in products:
                if code in quantities:
                    db.add(models.StockLine(stock_import_id=base.id, code=code, family=line, description=name, unit=unit, quantity=quantities[code], unit_cost=cost))
        db.add(m.MrpSetting(key="source_warehouse_id", value_json=str(central.id)))
        db.commit()
    yield
    engine.dispose()


def login(username="ADM"):
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"username": username, "password": PASSWORD}).status_code == 200
    return client


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def fails(response, status, text=""):
    assert response.status_code == status, response.text
    assert text.lower() in response.json()["detail"].lower(), response.text


def excel(headers, rows):
    book = Workbook()
    book.active.append(headers)
    for row in rows:
        book.active.append(row)
    buffer = BytesIO()
    book.save(buffer)
    return {"file": ("datos.xlsx", buffer.getvalue())}


def make(client, number, lines, approve=True, **extra):
    rq = ok(client.post("/api/mrp/requests", json={"number": number, "issue_date": day(-1), "dest_name": "TINAJAS II", "lines": [
        {"code": code, "qty": qty} for code, qty in lines.items()], **extra}), 201)
    if approve:
        ok(client.post("/api/mrp/requests/approve", json={"ids": [rq["id"]]}))
    return rq


def process(client, *rqs, **extra):
    return ok(client.post("/api/mrp/process", json={"ids": [rq["id"] for rq in rqs], **extra}))["results"]


def get(client, rq):
    return ok(client.get(f"/api/mrp/requests/{rq['id']}"))


def stock_of(client, code, warehouse=1):
    row = next((r for r in ok(client.get("/api/mrp/stock?include_zero=true"))["rows"] if r["code"] == code and r["warehouse_id"] == warehouse), None)
    return row and (row["registered"], row["reserved"], row["available"])


def attend(client, order, quantities=None, until="depart"):
    """Lleva una orden por el módulo RQ hasta su salida. quantities = {SKU: preparado}; sin dato, todo."""
    picking = ok(client.post(f"/api/rq/{order}/process"))["picking_id"]
    lines = ok(client.get(f"/api/rq/pickings/{picking}"))["lines"]
    body = []
    for line in lines:
        qty = (quantities or {}).get(line["code"], line["authorized_qty"])
        body.append({"id": line["id"], "prepared_qty": qty, **({"reason_code": "INC-001"} if qty < line["authorized_qty"] else {})})
    ok(client.post(f"/api/rq/pickings/{picking}/finish", json={"lines": body}))
    return ship(client, picking) if until == "depart" else picking


def ship(client, picking):
    packing = ok(client.post(f"/api/rq/pickings/{picking}/packing"))["packing_id"]
    ok(client.put(f"/api/rq/packings/{packing}", json={"packages_count": 1, "gross_weight": 2, "package_type": "CAJA"}))
    label = ok(client.post(f"/api/rq/packings/{packing}/finish"))["labels_data"][0]["qr"]
    schedule = client.post("/api/rq/schedules", json={"packing_ids": [packing], "scheduled_departure": day(1) + "T10:00:00-05:00", "vehicle": "ABC-123", "driver": "Luis"}).json()
    assert ok(client.post(f"/api/rq/schedules/{schedule['id']}/scan", json={"code": label}))["ok"]
    return ok(client.post(f"/api/rq/schedules/{schedule['id']}/depart", json={}))


def confirm(client, rq, quantities=None):
    """Atiende la primera orden de picking pendiente: pasa por el módulo RQ, que es donde sale la mercancía."""
    picking = next(p for p in get(client, rq)["pickings"] if p["status"] == "PENDIENTE")
    return attend(client, picking["order"]["id"], quantities)


# ------------------------------------------------------------------ fase 1

RQ_HEAD = ["N° RQ", "Fecha de emisión", "Fecha requerida", "Almacén destino", "Código SKU", "U.M.", "Cantidad solicitada", "Prioridad"]


def test_import_validates_updates_and_avoids_duplicates():
    c = login("OPE")
    rows = [["RQ-1", "20/12/2026", "25/12/2026", "TINAJAS II", "FIL1", "UND", 10, "Alta"], ["RQ-1", "20/12/2026", "25/12/2026", "TINAJAS II", "VAC1", "DSS", 5, "Alta"],
            ["RQ-2", "20/12/2026", None, "1002", "FIL1", "UND", 0, ""], ["RQ-3", "20/12/2026", None, "1002", "NOEXISTE", "UND", 4, ""]]
    preview = ok(c.post("/api/mrp/requests/import", files=excel(RQ_HEAD, rows)))
    assert preview["counts"]["new"] == 2 and preview["error_count"] == 1 and preview["rejected"] == 1
    assert ok(c.get("/api/mrp/requests"))["total"] == 0  # validar no registra
    ok(c.post("/api/mrp/requests/import?confirm=true", files=excel(RQ_HEAD, rows)))
    data = {r["number"]: r for r in ok(c.get("/api/mrp/requests"))["rows"]}
    assert set(data) == {"RQ-1", "RQ-3"} and data["RQ-3"]["dest"] == "Almacén Sur" and data["RQ-1"]["priority"] == "ALTA"
    assert data["RQ-3"]["lines"][0]["issue"].startswith("SKU sin registro")
    again = ok(c.post("/api/mrp/requests/import?confirm=true", files=excel(RQ_HEAD, rows)))
    assert again["counts"]["same"] == 2 and again["counts"]["lines"] == 0
    rows[0][6] = 12
    assert ok(c.post("/api/mrp/requests/import?confirm=true", files=excel(RQ_HEAD, rows)))["counts"]["updated"] == 1
    admin = login()
    ok(admin.post("/api/mrp/requests/approve", json={"ids": [data["RQ-1"]["id"]]}))
    rows[0][6] = 99
    assert ok(c.post("/api/mrp/requests/import?confirm=true", files=excel(RQ_HEAD, rows)))["counts"]["locked"] == 1
    assert get(admin, data["RQ-1"])["lines"][0]["approved"] == 12
    assert len(ok(admin.get("/api/mrp/imports"))) == 4


def test_import_rejects_repeated_sku_and_missing_columns():
    c = login()
    row = ["RQ-1", "20/12/2026", None, "TINAJAS II", "FIL1", "UND", 10, ""]
    out = ok(c.post("/api/mrp/requests/import", files=excel(RQ_HEAD, [row, row])))
    assert "repetido" in out["errors"][0]["message"] and out["counts"]["new"] == 0
    fails(c.post("/api/mrp/requests/import", files=excel(["N° RQ"], [["1"]])), 400, "faltan columnas")


def test_approval_quantities_permissions_and_duplicates():
    c = login()
    rq = make(c, "RQ-1", {"FIL1": 10, "ACE1": 5}, approve=False)
    fails(c.post("/api/mrp/requests", json={"number": "rq-1", "issue_date": day(), "dest_name": "X", "lines": [{"code": "FIL1", "qty": 1}]}), 409, "ya está")
    line = get(c, rq)["lines"][0]["id"]
    fails(login("OPE").post("/api/mrp/requests/approve", json={"ids": [rq["id"]]}), 403, "aprobar")
    assert login("OUT").get("/api/mrp/requests").status_code == 403
    fails(c.post("/api/mrp/requests/approve", json={"ids": [rq["id"]], "quantities": {line: 11}}), 422, "más de lo solicitado")
    ok(c.post("/api/mrp/requests/approve", json={"ids": [rq["id"]], "quantities": {line: 6}}))
    fails(c.post("/api/mrp/requests/approve", json={"ids": [rq["id"]]}), 409)
    out = get(c, rq)
    assert out["status"] == "APROBADO" and out["lines"][0]["pending"] == 6 and out["coverage"] == "TOTAL"
    assert any(e["action"] == "CANTIDAD_APROBADA" and (e["before"], e["after"]) == (10, 6) for e in out["log"])


STOCK_HEAD = ["Código SKU", "Línea", "Descripción", "U.M.", "Almacén", "Cantidad", "Costo unitario", "Lote", "Fecha de vencimiento", "Stock bloqueado"]


def load(client, rows, cutoff, confirm=True, **data):
    return client.post("/api/mrp/stock/import", files=excel(STOCK_HEAD, rows), data={"cutoff": cutoff, "confirm": str(confirm).lower(), **data})


def local(minutes=0):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def test_stock_import_does_not_discount_twice():
    c = login()
    rq = make(c, "RQ-1", {"FIL1": 30})
    process(c, rq)
    confirm(c, rq)
    assert stock_of(c, "FIL1") == (70, 0, 70)
    # El ERP ya trae la salida: el movimiento anterior al corte deja de restar.
    rows = [["FIL1", "REPUESTOS", "Filtro", "UND", "1001", 70, 10, None, None, None]]
    preview = ok(load(c, rows, local(), confirm=False))
    assert [a["qty"] for a in preview["absorbed"]] == [-30] and stock_of(c, "FIL1") == (70, 0, 70)
    ok(load(c, rows, local()))
    assert stock_of(c, "FIL1") == (70, 0, 70) and stock_of(c, "VAC1") is None
    # Si el ERP aún no registró la salida, el usuario la conserva y sigue restando.
    rows[0][5] = 100
    keep = ok(load(c, rows, local(), confirm=False))["absorbed"]
    assert keep == []
    rq2 = make(c, "RQ-2", {"FIL1": 20})
    process(c, rq2)
    confirm(c, rq2)
    pending = ok(load(c, rows, local(), confirm=False))["absorbed"]
    ok(load(c, rows, local(), keep_ids=str(pending[0]["id"])))
    assert stock_of(c, "FIL1") == (80, 0, 80)
    fails(load(c, rows, local(-60)), 409, "corte posterior")
    fails(load(c, rows, local(60)), 422, "futura")
    # Data Maestra ve la misma base: no hay dos existencias distintas.
    with SessionLocal() as db:
        assert db.query(models.StockLine).filter_by(code="FIL1", quantity=100).count() >= 1


def test_stock_import_lots_expiry_blocks_and_duplicates():
    c = login()
    rows = [["VAC1", "VETERINARIA", "Vacuna", "DSS", "1001", 10, 2, "L-NEW", day(90), None], ["VAC1", "VETERINARIA", "Vacuna", "DSS", "1001", 6, 2, "L-OLD", day(10), 1],
            ["VAC1", "VETERINARIA", "Vacuna", "DSS", "1001", 8, 2, "L-EXP", day(-1), None], ["FIL1", "REPUESTOS", "Filtro", "UND", "1001", 5, 10, None, None, None],
            ["FIL1", "REPUESTOS", "Filtro", "UND", "1001", 5, 10, None, None, None], ["ACE1", "LUBRICANTES", "Aceite", "GL", "1001", -4, 10, None, None, None]]
    preview = ok(load(c, rows, local()))
    assert preview["duplicate_count"] == 1 and preview["places"][0]["negative"] == 1
    assert stock_of(c, "VAC1") == (24, 0, 15) and stock_of(c, "FIL1") == (10, 0, 10) and stock_of(c, "ACE1") == (-4, 0, -4)
    rq = make(c, "RQ-1", {"VAC1": 7})
    process(c, rq)
    lots = {l["lot"]: l["qty"] for l in get(c, rq)["pickings"][0]["lines"]}
    assert lots == {"L-OLD": 5, "L-NEW": 2}  # primero lo que vence antes, sin tocar lo bloqueado ni lo vencido


# ------------------------------------------------------------------ fase 2

def test_reserve_then_confirm_and_no_double_commitment():
    c = login()
    a, b = make(c, "RQ-A", {"FIL1": 30}), make(c, "RQ-B", {"FIL1": 80})
    assert process(c, a)[0]["result"] == "Completo"
    assert stock_of(c, "FIL1") == (100, 30, 70)
    assert process(c, b)[0]["result"] == "Sin reserva" and stock_of(c, "FIL1") == (100, 30, 70)
    assert get(c, b)["lines"][0]["uncovered"] == 10 and get(c, b)["coverage"] == "PARCIAL"
    process(c, a)
    assert stock_of(c, "FIL1") == (100, 30, 70)  # procesar otra vez no duplica la reserva
    confirm(c, a)
    assert stock_of(c, "FIL1") == (70, 0, 70) and get(c, a)["status"] == "ATENDIDO"
    move = get(c, a)["movements"][0]
    fails(c.post(f"/api/mrp/movements/{move['id']}/revert", json={"reason": "Error de digitación"}), 409, "módulo RQ")


def test_partial_policy_and_authorization():
    c = login()
    rq = make(c, "RQ-1", {"FIL1": 10, "GUA1": 20, "VAC1": 50})
    out = process(c, rq)[0]
    detail = {l["code"]: l for l in get(c, rq)["lines"]}
    assert out["result"] == "Parcial" and out["waiting"] == ["FIL1", "GUA1"]
    assert (detail["VAC1"]["reserved"], detail["FIL1"]["reserved"], detail["GUA1"]["reserved"]) == (40, 0, 0)
    fails(login("OPE").post("/api/mrp/process", json={"ids": [rq["id"]]}), 403)
    process(c, rq, partial_reason="Urgencia de planta")
    detail = {l["code"]: l for l in get(c, rq)["lines"]}
    assert (detail["FIL1"]["reserved"], detail["GUA1"]["reserved"]) == (10, 12)
    for _ in range(2):
        confirm(c, rq)
    out = get(c, rq)
    assert out["status"] == "PARCIAL" and {l["code"]: l["pending"] for l in out["lines"]} == {"FIL1": 0, "GUA1": 8, "VAC1": 10}
    ok(c.post("/api/mrp/requests/annul", json={"ids": [rq["id"]], "reason": "Ya no se necesita"}))
    assert get(c, rq)["status"] == "ATENDIDO"


def test_product_scope_reserves_each_complete_sku():
    c = login()
    ok(c.put("/api/mrp/settings", json={"partial_scope": "PRODUCTO"}))
    rq = make(c, "RQ-1", {"FIL1": 10, "GUA1": 20})
    process(c, rq)
    assert {l["code"]: l["reserved"] for l in get(c, rq)["lines"]} == {"FIL1": 10, "GUA1": 0}


def test_short_delivery_release_and_annul_free_stock():
    c = login()
    rq = make(c, "RQ-1", {"FIL1": 40})
    process(c, rq)
    confirm(c, rq, quantities={"FIL1": 25})
    # Lo que faltó preparar sigue apartado y descontado hasta regularizar o anular su saldo en RQ.
    assert stock_of(c, "FIL1") == (60, 0, 60) and get(c, rq)["lines"][0]["pending"] == 15 and get(c, rq)["status"] == "PARCIAL"
    other = make(c, "RQ-2", {"FIL1": 50})
    process(c, other)
    picking = get(c, other)["pickings"][0]["id"]
    ok(c.post(f"/api/mrp/pickings/{picking}/release", json={"reason": "Reprogramado"}))
    assert stock_of(c, "FIL1") == (60, 0, 60)
    process(c, other)
    ok(c.post("/api/mrp/requests/annul", json={"ids": [other["id"]], "reason": "Duplicado"}))
    assert stock_of(c, "FIL1") == (60, 0, 60) and get(c, other)["status"] == "ANULADO"


def test_priority_order_and_units():
    c = login()
    low = make(c, "RQ-LOW", {"GUA1": 10}, priority="BAJA")
    high = make(c, "RQ-HIGH", {"GUA1": 10}, priority="CRITICA")
    assert [r["rq"] for r in process(c, low, high) if r["reserved"]] == ["RQ-HIGH"]
    ok(c.post("/api/mrp/units", json={"code": "ACE1", "from_unit": "BALDE", "to_unit": "GL", "factor": 5}), 201)
    rq = ok(c.post("/api/mrp/requests", json={"number": "RQ-U", "issue_date": day(), "dest_name": "X", "lines": [
        {"code": "ACE1", "qty": 2, "unit": "BALDE"}, {"code": "FIL1", "qty": 3, "unit": "CAJA"}, {"code": "GUA1", "qty": 1, "unit": "PARES"}]}), 201)
    lines = {l["code"]: l for l in rq["lines"]}
    assert (lines["ACE1"]["requested"], lines["ACE1"]["unit"]) == (10, "GL") and "sin equivalencia" in lines["FIL1"]["issue"] and lines["GUA1"]["unit"] == "PAR"
    ok(c.post("/api/mrp/requests/approve", json={"ids": [rq["id"]]}))
    assert any("equivalencia" in issue for issue in process(c, rq)[0]["issues"])


def test_adjust_block_and_kardex():
    c = login()
    body = {"warehouse_id": 1, "code": "FIL1", "reason": "Conteo físico"}
    ok(c.post("/api/mrp/stock/adjust", json={**body, "qty": -10}), 201)
    ok(c.post("/api/mrp/stock/block", json={**body, "qty": 80}), 201)
    assert stock_of(c, "FIL1") == (90, 0, 10)
    fails(c.post("/api/mrp/stock/adjust", json={**body, "qty": -11}), 409)
    rq = make(c, "RQ-1", {"FIL1": 10})
    process(c, rq)
    confirm(c, rq)
    assert stock_of(c, "FIL1") == (80, 0, 0)
    detail = ok(c.get("/api/mrp/stock/FIL1"))
    assert [k["balance"] for k in detail["kardex"] if k["counts"] and k["warehouse_id"] == 1] == [80, 90, 100]
    ok(c.post(f"/api/mrp/blocks/{detail['blocks'][0]['id']}/release", json={"reason": "Liberado"}))
    assert stock_of(c, "FIL1") == (80, 0, 80)
    adjust = next(k for k in detail["kardex"] if k["reversible"])
    ok(c.post(f"/api/mrp/movements/{adjust['id']}/revert", json={"reason": "Conteo errado"}))
    assert stock_of(c, "FIL1") == (90, 0, 90)
    fails(c.post(f"/api/mrp/movements/{adjust['id']}/revert", json={"reason": "Otra vez"}), 409, "ya fue revertido")


def test_settings_validation_and_user_actions():
    c = login()
    fails(c.put("/api/mrp/settings", json={"abc_a": 96}), 422)
    fails(c.put("/api/mrp/settings", json={"otro": 1}), 422)
    fails(login("SUP").put("/api/mrp/settings", json={"abc_a": 70}), 403)
    users = {u["name"]: u["id"] for u in ok(c.get("/api/mrp/settings"))["users"]}
    ok(c.put("/api/mrp/settings", json={"user_actions": {str(users["Ope"]): ["VER", "APROBAR"]}}))
    rq = make(c, "RQ-1", {"FIL1": 1}, approve=False)
    ok(login("OPE").post("/api/mrp/requests/approve", json={"ids": [rq["id"]]}))
    assert any(row["action"] == "CONFIGURACION" for row in ok(c.get("/api/mrp/log"))["rows"])


# ------------------------------------------------------------------ fase 3

def plan_of(client, code, warehouse=1):
    return next((r for r in ok(client.get("/api/mrp/planning"))["rows"] if r["code"] == code and r["warehouse_id"] == warehouse), None)


def test_planning_consolidates_demand_and_suggests_transfer():
    c = login()
    for number, qty in (("RQ-001", 50), ("RQ-002", 100), ("RQ-003", 150)):
        make(c, number, {"FIL1": qty})
    row = plan_of(c, "FIL1")
    assert (row["pending"], row["rq_count"], row["available"], row["missing"]) == (300, 3, 100, 200)
    assert row["action"] == "TRANSFERIR" and row["transfer_qty"] == 200 and row["suggested"] == 0
    assert row["daily"] is None and row["coverage"] is None  # sin historial no se inventan promedios
    fails(c.post("/api/mrp/purchases", json={"items": [{"warehouse_id": 1, "code": "FIL1", "qty": 200}]}), 409, "ya está cubierta")


def test_transfer_moves_both_warehouses_and_serves_waiting_requests():
    c = login()
    rq = make(c, "RQ-1", {"FIL1": 300})
    process(c, rq)
    make(c, "RQ-S", {"FIL1": 250}, source_warehouse_id=2)
    body = {"from_warehouse_id": 2, "to_warehouse_id": 1, "eta": day(2)}
    fails(c.post("/api/mrp/transfers", json={**body, "lines": [{"code": "FIL1", "qty": 251}]}), 409, "solo puede ceder 250")
    transfer = ok(c.post("/api/mrp/transfers", json={**body, "lines": [{"code": "FIL1", "qty": 200}]}), 201)
    assert plan_of(c, "FIL1")["action"] == "ESPERAR"
    fails(c.post("/api/mrp/transfers", json={**body, "lines": [{"code": "FIL1", "qty": 100}]}), 409, "solo puede ceder 50")
    url = f"/api/mrp/transfers/{transfer['id']}"
    ok(c.post(f"{url}/approve"))
    assert stock_of(c, "FIL1", 2) == (500, 200, 300)
    ok(c.post(f"{url}/dispatch"))
    assert stock_of(c, "FIL1", 2) == (300, 0, 300) and stock_of(c, "FIL1") == (100, 0, 100)
    fails(c.post(f"{url}/annul", json={"reason": "Tarde"}), 409, "ya salió")
    fails(c.post(f"{url}/receive", json={"quantities": {transfer["lines"][0]["id"]: 190}}), 422, "motivo")
    assert ok(c.post(f"{url}/receive", json={}))["served"] == ["RQ-1"]
    assert stock_of(c, "FIL1") == (300, 300, 0)
    confirm(c, rq)
    assert stock_of(c, "FIL1") == (0, 0, 0) and get(c, rq)["status"] == "ATENDIDO"


def test_purchase_flow_until_attention():
    c = login()
    rq = make(c, "RQ-1", {"GUA1": 50})
    process(c, rq)
    row = plan_of(c, "GUA1")
    assert (row["action"], row["suggested"], row["missing"]) == ("COMPRAR", 38, 38)
    assert [r["code"] for r in ok(c.get("/api/mrp/purchases"))["identified"]] == ["GUA1"]
    ok(c.post("/api/mrp/purchases", json={"items": [{"warehouse_id": 1, "code": "GUA1", "qty": 40}]}), 201)
    fails(c.post("/api/mrp/purchases", json={"items": [{"warehouse_id": 1, "code": "GUA1", "qty": 40}]}), 409)  # no se duplica
    buy = ok(c.get("/api/mrp/purchases"))["rows"][0]
    assert buy["status"] == "PENDIENTE_DERIVACION" and buy["requests"][0]["rq"] == "RQ-1"
    ids = {"ids": [buy["id"]]}
    fails(c.post(f"/api/mrp/purchases/{buy['id']}/receive", json={"qty": 1}), 409, "OC")
    ok(c.post("/api/mrp/purchases/derive", json=ids))
    ok(c.post("/api/mrp/purchases/manage", json=ids))
    ok(c.post("/api/mrp/purchases/order", json={**ids, "po_number": "OC-77", "po_date": day(), "eta": day(5)}))
    assert plan_of(c, "GUA1")["action"] == "ESPERAR" and plan_of(c, "GUA1")["transit"] == 40
    out = ok(c.post(f"/api/mrp/purchases/{buy['id']}/receive", json={"qty": 20, "document": "GR-1"}))
    assert out == {"status": "RECEPCION_PARCIAL", "served": []} and stock_of(c, "GUA1") == (32, 0, 32)  # el RQ exige atención completa
    fails(c.post(f"/api/mrp/purchases/{buy['id']}/receive", json={"qty": 21}), 422, "por recibir")
    out = ok(c.post(f"/api/mrp/purchases/{buy['id']}/receive", json={"qty": 20}))
    assert out == {"status": "RECEPCION_TOTAL", "served": ["RQ-1"]} and stock_of(c, "GUA1") == (52, 50, 2)
    confirm(c, rq)
    assert get(c, rq)["status"] == "ATENDIDO" and get(c, rq)["purchases"][0]["po_number"] == "OC-77"
    ok(c.post(f"/api/mrp/purchases/{buy['id']}/close", json={"reason": "Completa"}))


# ------------------------------------------------------------------ fases 4 y 5

HIST = ["Fecha", "Tipo", "Almacén origen", "Almacén destino", "Código SKU", "Cantidad", "Documento"]


def history(client, rows, confirm=True):
    return ok(client.post(f"/api/mrp/history/import?confirm={str(confirm).lower()}", files=excel(HIST, rows)))


def test_history_import_is_idempotent_and_feeds_abc():
    c = login()
    assert ok(c.get("/api/mrp/abc"))["days"] is None
    rows = [[day(-60 + i * 10), "DESPACHO", "1001", "TINAJAS II", code, qty, f"G{i}"] for i in range(6) for code, qty in (("ACE1", 40), ("FIL1", 16), ("GUA1", 8))]
    assert history(c, rows)["new"] == 18 and history(c, rows)["new"] == 0
    out = ok(c.get("/api/mrp/abc?days=90"))
    # Valor: ACE1 4800, FIL1 960, GUA1 240 → 80 %, 96 %, 100 %
    assert [(r["code"], r["abc"], r["cumulative"]) for r in out["rows"]] == [("ACE1", "A", 80), ("FIL1", "B", 96), ("GUA1", "C", 100)]
    assert [x["skus"] for x in out["classes"]] == [1, 1, 1] and out["days"] == 61
    plan = plan_of(c, "ACE1")
    assert plan["daily"] == round(240 / 61, 3) and plan["coverage_class"] in ("CRITICO", "PREVENTIVO") and plan["action"] == "REPONER"
    # Punto de reposición = consumo diario × Lead Time + seguridad
    assert plan["reorder"] == pytest.approx(240 / 61 * 15 + 240 / 61 * 7, abs=.01)
    assert plan["suggested"] == pytest.approx(240 / 61 * 45 + 240 / 61 * 7 - 30 - 5, abs=1)
    assert plan["transfer_qty"] == 5  # lo que sobra en el otro almacén se traslada antes de comprar


def test_supply_gap_example_from_the_brief():
    c = login()
    rows = [[day(-n), "DESPACHO", "1001", "TINAJAS II", "FIL1", 300, f"G{n}"] for n in (72, 54, 36, 18)]
    rows += [[day(-n), "CONSUMO", None, "TINAJAS II", "FIL1", 20, f"C{n}"] for n in range(0, 72)]
    history(c, rows)
    supply = ok(c.get("/api/mrp/rotation"))["supply"][0]
    assert (supply["cover"], supply["gap"], supply["risk_days"], supply["status"], supply["estimated"]) == (15, 18, 3, "RIESGO", False)
    assert any(a["kind"] == "gap" for a in ok(c.get("/api/mrp/alerts"))["rows"])
    # Consumo real y despacho al mismo destino no se suman dos veces.
    row = next(r for r in ok(c.get("/api/mrp/rotation"))["rows"] if r["code"] == "FIL1")
    assert row["daily"] == pytest.approx(20 * 72 / 73, abs=.3)


def test_forecast_methods_errors_and_simulation():
    c = login()
    rows = []
    month = TODAY.replace(day=1)
    for n in range(8, 0, -1):
        index = month.year * 12 + month.month - 1 - n
        rows.append([f"{index // 12}-{index % 12 + 1:02d}-01", "", "1001", "SUR", "FIL1", 100 + (8 - n) * 10, f"M{n}"])
    history(c, rows)
    out = ok(c.get("/api/mrp/forecast/FIL1"))
    result = out["grains"]["month"]["result"]
    assert out["grains"]["month"]["periods"] == 8 and result["method"] == "TENDENCIA" and result["direction"] == "CRECE"
    assert result["forecast"][0] == pytest.approx(180, abs=1) and result["wape"] < 2 and out["grains"]["month"]["season"] is None
    assert ok(c.get("/api/mrp/forecast/GUA1"))["grains"]["month"]["result"] is None
    listed = ok(c.get("/api/mrp/forecast"))
    assert listed["rows"][0]["code"] == "FIL1" and listed["rows"][0]["suggested"] == 0 and listed["rows"][0]["coverage"] > 90
    sim = ok(c.post("/api/mrp/simulate", json={"available": 100, "daily": 10, "days": 30, "order_qty": 50, "arrival_days": 12}))
    assert sim["stockout_days"] == 10 and sim["unserved"] == 150
    assert ok(c.get("/api/mrp/purchases"))["rows"] == []  # proyectar no genera compras


def test_dashboard_filters_and_empty_indicators():
    c = login()
    empty = ok(c.get("/api/mrp/dashboard"))
    assert empty["requests"]["fill_rate"] is None and empty["inventory"]["coverage"] is None and empty["inventory"]["value"] == 100 * 10 + 40 * 2 + 30 * 20 + 12 * 5 + 500 * 10 + 5 * 20
    a, b = make(c, "RQ-1", {"FIL1": 10}, issue_date=day()), make(c, "RQ-2", {"GUA1": 20}, issue_date=day())
    process(c, a, b)
    confirm(c, a)
    out = ok(c.get("/api/mrp/dashboard"))["requests"]
    assert (out["total"], out["attended"], out["processing"], out["compliance"], out["fill_rate"], out["skus_uncovered"]) == (2, 1, 1, 50, 33.3, 1)
    assert out["otif"] == 100 and out["attended_value"] == 100
    only = ok(c.get("/api/mrp/dashboard?line=EPPS"))
    assert only["requests"]["total"] == 1 and only["inventory"]["value"] == 60
    assert ok(c.get("/api/mrp/dashboard?warehouse_id=2"))["requests"]["total"] == 0


def test_max_stock_limits_purchase_but_never_the_real_deficit():
    c = login()
    ok(c.put("/api/mrp/params", json={"code": "GUA1", "stock_min": 10, "stock_max": 20, "safety_stock": 5}))
    assert plan_of(c, "GUA1")["action"] == ""if plan_of(c, "GUA1") else True
    rq = make(c, "RQ-1", {"GUA1": 60})
    row = plan_of(c, "GUA1")
    assert row["action"] == "COMPRAR" and row["suggested"] == 53  # 60 + 5 de seguridad − 12 disponibles
    fails(c.put("/api/mrp/params", json={"code": "GUA1", "stock_min": 30, "stock_max": 20}), 422)
    ok(c.post("/api/mrp/requests/annul", json={"ids": [rq["id"]], "reason": "Prueba"}))
    ok(c.put("/api/mrp/params", json={"code": "FIL1", "warehouse_id": 1, "stock_max": 50}))
    assert plan_of(c, "FIL1")["action"] == "SOBRESTOCK"
