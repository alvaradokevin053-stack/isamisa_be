"""Pruebas de aceptación del módulo RQ (Recepciones) con una base temporal aislada."""
from io import BytesIO
import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

_db_temp = tempfile.TemporaryDirectory(prefix="gi_isamisa_rq_test_")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_db_temp.name}/test.db")

from app.main import app  # noqa: E402
from app.database import Base, engine, SessionLocal  # noqa: E402
from app import models  # noqa: E402
from app.security import hash_password  # noqa: E402

PASSWORD = "Clave-Segura-2026"


@pytest.fixture(autouse=True)
def clean_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        for username, role in (("ADMINRQ", "ADMIN"), ("SUPERRQ", "SUPERVISOR"), ("OPER1", "USUARIO"), ("OPER2", "USUARIO")):
            db.add(models.User(username=username, display_name=username.title(), role=role,
                               password_hash=hash_password(PASSWORD), permissions_json='["receipts"]',
                               active=True, must_change_password=False))
        origin = models.Warehouse(code="1001", name="Almacén Central")
        dest = models.Warehouse(code="1002", name="Almacén Obra Norte")
        other = models.Warehouse(code="1003", name="Almacén Sur")
        db.add_all([origin, dest, other])
        db.flush()
        db.add_all([
            models.Product(code="000125", description="Filtro de aceite", unit="UND", family="Repuestos"),
            models.Product(code="000342", description="Guantes", unit="PAR", family="EPP"),
            models.Product(code="000721", description="Lubricante", unit="GAL", family="Lubricantes"),
        ])
        base = models.StockImport(warehouse_id=origin.id, subwarehouse_id=None, import_name="Base", is_current=True)
        db.add(base)
        db.flush()
        db.add_all([
            models.StockLine(stock_import_id=base.id, code="000125", description="Filtro de aceite", unit="UND", quantity=40, location_code="A-01-02"),
            models.StockLine(stock_import_id=base.id, code="000342", description="Guantes", unit="PAR", quantity=12, location_code="B-02-01"),
            models.StockLine(stock_import_id=base.id, code="000721", description="Lubricante", unit="GAL", quantity=30, location_code=""),
        ])
        db.commit()
    yield
    engine.dispose()


def login(username):
    client = TestClient(app)
    response = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return client


def document(number="123", nt="", dest="1002", lines=None, doc_type="GR"):
    return {
        "doc_type": doc_type, "doc_series": "T001" if doc_type == "GR" else "", "doc_number": number, "nt_number": nt,
        "issue_date": "2026-12-17", "transfer_reason": "Traslado entre almacenes",
        "origin": {"warehouse_code": "1001", "address": "Av. Industrial 100"},
        "dest": {"warehouse_code": dest, "address": "Carretera Norte km 5", "responsible": "Ana Pérez", "phone": "999111222"},
        "priority": "ALTA", "required_date": "2026-12-20",
        "lines": lines or [
            {"item": 1, "code": "000125", "description": "Filtro de aceite", "unit": "UND", "qty": 20},
            {"item": 2, "code": "000342", "description": "Guantes", "unit": "PAR", "qty": 15},
        ],
    }


def register(client, **kwargs):
    response = client.post("/api/rq", json=document(**kwargs))
    assert response.status_code == 201, response.text
    return response.json()["rq"]


def test_duplicates_between_manual_qr_and_nt_links():
    client = login("OPER1")
    rq = register(client)
    assert rq["number"] == "RQ-000001" and rq["status"] == "EMITIDO"
    assert client.post("/api/rq", json=document(number="000123")).status_code == 409  # ceros a la izquierda: mismo documento
    scan = client.post("/api/rq/scan", json={"raw": "20100000001|09|T001|00000123"}).json()
    assert scan["duplicate"] and scan["rq"]["number"] == "RQ-000001"
    nt = register(client, number="NT-77", doc_type="NT")
    linked = client.post("/api/rq", json=document(number="999", nt="NT-77")).json()
    assert linked["linked"] and linked["rq"]["id"] == nt["id"]
    assert client.post("/api/rq/scan", json={"raw": "T001-999"}).json()["duplicate"]
    unknown = client.post("/api/rq/scan", json={"raw": "T001-555"}).json()
    assert unknown["found"] is False and unknown["parsed"]["doc_number"] == "555"


def test_excel_import_rejects_rows_with_errors():
    client = login("OPER1")
    book = Workbook()
    sheet = book.active
    sheet.append(["Tipo documento", "Serie", "Correlativo", "Almacén origen", "Almacén destino", "Prioridad",
                  "Ítem", "Código", "Descripción", "UM", "Cantidad"])
    sheet.append(["GR", "T002", "1", "1001", "1002", "NORMAL", 1, "000125", "Filtro de aceite", "UND", 5])
    sheet.append(["GR", "T002", "1", "1001", "1002", "NORMAL", 2, "000721", "Lubricante", "GAL", 2.5])
    sheet.append(["GR", "T002", "2", "1001", "1002", "NORMAL", 1, "000125", "Filtro de aceite", "UND", 0])
    sheet.append(["GR", "T002", "3", "1001", "9999", "NORMAL", 1, "000125", "Filtro de aceite", "UND", 1.5])
    content = BytesIO()
    book.save(content)
    preview = client.post("/api/rq/imports/preview", files={"file": ("rq.xlsx", content.getvalue())}).json()
    by_label = {doc["label"]: doc for doc in preview["documents"]}
    assert by_label["GR T002-1"]["status"] == "VALIDO" and by_label["GR T002-1"]["lines"] == 2
    assert by_label["GR T002-2"]["errors"][0]["row"] == 4
    assert {error["column"] for error in by_label["GR T002-3"]["errors"]} >= {"Almacén destino", "Cantidad"}
    result = client.post(f"/api/rq/imports/{preview['import_id']}/confirm", json={}).json()
    assert len(result["created"]) == 1 and len(result["rejected"]) == 2
    assert client.post(f"/api/rq/imports/{preview['import_id']}/confirm", json={}).status_code == 409


def test_full_flow_partial_picking_packing_labels_dispatch_and_close():
    oper, oper2, sup = login("OPER1"), login("OPER2"), login("SUPERRQ")
    rq = register(oper)
    # Concurrencia: solo una asignación válida.
    first = oper.post(f"/api/rq/{rq['id']}/process")
    second = oper2.post(f"/api/rq/{rq['id']}/process")
    assert first.status_code == 200 and second.status_code == 409
    picking_id = first.json()["picking_id"]
    picking = oper.get(f"/api/rq/pickings/{picking_id}").json()
    lines = {line["code"]: line for line in picking["lines"]}
    # Guía emitida antes de la carga: el ERP ya restó sus 20, que siguen en el estante junto a los 40 registrados.
    assert lines["000125"]["primary_location"] == "A-01-02" and lines["000125"]["stock_system"] == 60
    assert oper2.put(f"/api/rq/pickings/{picking_id}", json={"lines": []}).status_code == 403
    # Check de totalidad y cantidad parcial sin motivo.
    saved = oper.put(f"/api/rq/pickings/{picking_id}", json={"lines": [
        {"id": lines["000125"]["id"], "conform": True},
        {"id": lines["000342"]["id"], "prepared_qty": 12},
    ]}).json()
    assert {line["code"]: line["prepared_qty"] for line in saved["lines"]} == {"000125": 20, "000342": 12}
    assert oper.post(f"/api/rq/pickings/{picking_id}/finish").status_code == 422
    over = oper.put(f"/api/rq/pickings/{picking_id}", json={"lines": [{"id": lines["000342"]["id"], "prepared_qty": 16}]})
    assert over.status_code == 422
    pause = oper.post(f"/api/rq/pickings/{picking_id}/pause", json={"reason": "REFRIGERIO"})
    assert pause.json()["paused"]
    assert oper.post(f"/api/rq/pickings/{picking_id}/pause", json={"reason": "REFRIGERIO"}).status_code == 409
    assert oper.post(f"/api/rq/pickings/{picking_id}/resume").status_code == 200
    oper.put(f"/api/rq/pickings/{picking_id}", json={"lines": [
        {"id": lines["000342"]["id"], "prepared_qty": 12, "reason_code": "INC-001", "observation": "Solo 12 pares"}]})
    finished = oper.post(f"/api/rq/pickings/{picking_id}/finish").json()
    assert finished["status"] == "FINALIZADO" and finished["needs_authorization"]
    assert oper.post(f"/api/rq/pickings/{picking_id}/finish").status_code == 200  # reintento seguro
    detail = oper.get(f"/api/rq/{rq['id']}").json()
    assert detail["status"] == "PICKING_FINALIZADO" and detail["attention"] == "PARCIAL"
    assert [(p["code"], p["qty"]) for p in detail["pendings"]] == [("RQ-000001-P01", 3)]
    # Packing bloqueado hasta autorizar la atención parcial.
    assert oper.post(f"/api/rq/pickings/{picking_id}/packing").status_code == 409
    assert oper.post(f"/api/rq/pickings/{picking_id}/authorize-partial", json={"reason": "Urgente"}).status_code == 403
    assert sup.post(f"/api/rq/pickings/{picking_id}/authorize-partial", json={"reason": "Despacho parcial urgente"}).status_code == 200
    packing_id = oper2.post(f"/api/rq/pickings/{picking_id}/packing").json()["packing_id"]
    # Cuatro bultos, luego tres: etiquetas invalidadas y regeneradas, sin reutilizar identificadores.
    packing = oper2.put(f"/api/rq/packings/{packing_id}", json={"packages_count": 4, "gross_weight": 18.5, "package_type": "CAJA"}).json()
    assert [p["code"] for p in packing["packages"]] == [f"RQ-000001-B0{i}" for i in range(1, 5)]
    assert {label["visible_number"] for label in packing["labels_data"]} == {f"BULTO {i}/4" for i in range(1, 5)}
    packing = oper2.put(f"/api/rq/packings/{packing_id}", json={"packages_count": 3, "gross_weight": 18.5, "package_type": "CAJA"}).json()
    statuses = {p["code"]: p["status"] for p in packing["packages"]}
    assert statuses["RQ-000001-B04"] == "INVALIDADO" and len(packing["labels_data"]) == 3
    packing = oper2.put(f"/api/rq/packings/{packing_id}", json={"packages_count": 4, "gross_weight": 18.5, "package_type": "CAJA"}).json()
    assert "RQ-000001-B05" in {p["code"] for p in packing["packages"]}
    packing = oper2.put(f"/api/rq/packings/{packing_id}", json={"packages_count": 3, "gross_weight": 18.5, "package_type": "CAJA"}).json()
    finished = oper2.post(f"/api/rq/packings/{packing_id}/finish").json()
    assert finished["status"] == "FINALIZADO"
    assert oper.get(f"/api/rq/{rq['id']}").json()["status"] == "EMBALADO"
    labels = finished["labels_data"]
    printed = oper2.post("/api/rq/labels/print", json={"label_ids": [l["label_id"] for l in labels], "kind": "IMPRESION"})
    assert printed.status_code == 200
    # Reimpresión: operario sin permiso; supervisor con motivo conserva la identidad.
    assert oper2.post("/api/rq/labels/print", json={"label_ids": [labels[0]["label_id"]], "kind": "REIMPRESION", "reason": "Dañada"}).status_code == 403
    reprint = sup.post("/api/rq/labels/print", json={"label_ids": [labels[0]["label_id"]], "kind": "REIMPRESION", "reason": "Etiqueta dañada"}).json()
    assert reprint["labels"][0]["qr"] == labels[0]["qr"]
    # Otro RQ embalado hacia otro destino para probar el bloqueo de bultos ajenos.
    other = register(oper, number="900", dest="1003", lines=[{"item": 1, "code": "000125", "description": "Filtro de aceite", "unit": "UND", "qty": 2}])
    other_pick = oper.post(f"/api/rq/{other['id']}/process").json()["picking_id"]
    other_lines = oper.get(f"/api/rq/pickings/{other_pick}").json()["lines"]
    oper.post(f"/api/rq/pickings/{other_pick}/finish", json={"lines": [{"id": other_lines[0]["id"], "conform": True}]})
    other_pack = oper.post(f"/api/rq/pickings/{other_pick}/packing").json()["packing_id"]
    oper.put(f"/api/rq/packings/{other_pack}", json={"packages_count": 1, "gross_weight": 2, "package_type": "CAJA"})
    other_labels = oper.post(f"/api/rq/packings/{other_pack}/finish").json()["labels_data"]
    # Programación y salida.
    schedule = oper.post("/api/rq/schedules", json={"packing_ids": [packing_id], "scheduled_departure": "2026-12-18T10:00:00-05:00",
                                                    "vehicle": "ABC-123", "driver": "Luis Rojas"}).json()
    assert schedule["number"] == "PRG-000001" and schedule["totals"]["packages"] == 3
    assert oper.get(f"/api/rq/{rq['id']}").json()["status"] == "DESPACHO_PROGRAMADO"
    wrong = oper.post(f"/api/rq/schedules/{schedule['id']}/scan", json={"code": other_labels[0]["qr"]}).json()
    assert not wrong["ok"] and "otro destino" in wrong["message"]
    for label in labels:
        assert oper.post(f"/api/rq/schedules/{schedule['id']}/scan", json={"code": label["qr"]}).json()["ok"]
    duplicate = oper.post(f"/api/rq/schedules/{schedule['id']}/scan", json={"code": labels[0]["qr"]}).json()
    assert not duplicate["ok"] and "duplicado" in duplicate["message"]
    departed = oper.post(f"/api/rq/schedules/{schedule['id']}/depart", json={}).json()
    assert departed["status"] == "EN_RUTA"
    item = departed["items"][0]
    assert item["dispatched"] == {str(lines["000125"]["rq_line_id"]): 20, str(lines["000342"]["rq_line_id"]): 12}
    # Recepción con diferencia: pendiente de entrega e incidencia.
    delivered = oper.post(f"/api/rq/schedule-items/{item['id']}/deliver", json={
        "receiver": "Ana Pérez", "packages_received": 3,
        "lines": [{"rq_line_id": lines["000125"]["rq_line_id"], "received_qty": 19},
                  {"rq_line_id": lines["000342"]["rq_line_id"], "received_qty": 12}]}).json()
    assert delivered["status"] == "ENTREGADO"
    detail = oper.get(f"/api/rq/{rq['id']}").json()
    assert detail["status"] == "OBSERVADO"
    assert sorted((p["code"], p["kind"], p["balance"]) for p in detail["pendings"] if p["status"] == "ABIERTO") == [
        ("RQ-000001-P01", "NO_PREPARADO", 3), ("RQ-000001-P02", "NO_ENTREGADO", 1)]
    assert oper.post(f"/api/rq/{rq['id']}/close", json={}).status_code == 409
    # Regularización del saldo no preparado: segundo picking ligado al mismo RQ, sin crear otro RQ base.
    p01 = next(p for p in detail["pendings"] if p["code"] == "RQ-000001-P01")
    reg = oper.post(f"/api/rq/{rq['id']}/regularize", json={"pending_ids": [p01["id"]]}).json()
    assert oper2.post(f"/api/rq/{rq['id']}/regularize", json={"pending_ids": [p01["id"]]}).status_code == 409
    reg_lines = oper.get(f"/api/rq/pickings/{reg['picking_id']}").json()
    assert reg_lines["op_code"] == "P01" and reg_lines["lines"][0]["authorized_qty"] == 3
    oper.post(f"/api/rq/pickings/{reg['picking_id']}/finish", json={"lines": [{"id": reg_lines["lines"][0]["id"], "conform": True}]})
    reg_pack = oper.post(f"/api/rq/pickings/{reg['picking_id']}/packing").json()["packing_id"]
    packed = oper.put(f"/api/rq/packings/{reg_pack}", json={"packages_count": 1, "gross_weight": 1, "package_type": "SACO"}).json()
    assert packed["packages"][0]["code"] == "RQ-000001-P01-B01"
    oper.post(f"/api/rq/packings/{reg_pack}/finish")
    schedule2 = oper.post("/api/rq/schedules", json={"packing_ids": [reg_pack], "scheduled_departure": "2026-12-19T09:00:00-05:00"}).json()
    oper.post(f"/api/rq/schedules/{schedule2['id']}/scan", json={"code": "RQ-000001-P01-B01"})
    item2 = oper.post(f"/api/rq/schedules/{schedule2['id']}/depart", json={}).json()["items"][0]
    oper.post(f"/api/rq/schedule-items/{item2['id']}/deliver", json={"receiver": "Ana Pérez", "packages_received": 1,
              "lines": [{"rq_line_id": lines["000342"]["rq_line_id"], "received_qty": 3}]})
    detail = oper.get(f"/api/rq/{rq['id']}").json()
    line_342 = next(l for l in detail["detail"] if l["code"] == "000342")
    assert (line_342["prepared_qty"], line_342["delivered_qty"]) == (15, 15)
    # El saldo no entregado se anula formalmente (supervisor) y se permite el cierre administrativo.
    p02 = next(p for p in detail["pendings"] if p["code"] == "RQ-000001-P02")
    assert oper.post(f"/api/rq/pendings/{p02['id']}/annul", json={"reason": "Merma en tránsito"}).status_code == 403
    assert sup.post(f"/api/rq/pendings/{p02['id']}/annul", json={"reason": "Merma en tránsito aprobada"}).status_code == 200
    assert oper.post(f"/api/rq/{rq['id']}/close", json={}).status_code == 403
    closed = sup.post(f"/api/rq/{rq['id']}/close", json={}).json()
    assert closed["status"] == "CERRADO" and closed["close_kind"] == "ADMINISTRATIVO"
    assert oper.get("/api/rq/dashboard").status_code == 200
    assert oper.get("/api/rq/alerts").status_code == 200
    # Panel inteligente: estado en vivo (independiente del período), indicadores estables y lectura automática.
    waiting = register(oper, number="901")
    sup.patch(f"/api/rq/{waiting['id']}/priority", json={"priority": "CRITICA", "reason": "Paraliza obra"})
    live = oper.get("/api/rq/dashboard/live").json()
    stages = {stage["key"]: stage for stage in live["pipeline"]}
    assert stages["cola"]["count"] == 1 and stages["cola"]["critical"] == 1 and stages["embalado"]["count"] == 1
    assert live["backlog"]["open"] == 2 and live["attention"][0]["kind"] == "CRITICO_EN_COLA"
    # Producción del día: 3 packings y 3 pickings finalizados hoy (base, otro RQ y regularización P01).
    goal = live["goal"]
    assert goal["done"] == 3 and goal["picked"] == 3 and goal["target"] is None and goal["automatic"]
    assert sum(row["operations"] for row in live["team"]) == 6 and sum(h["packed"] for h in live["hourly"]) == 3
    admin = login("ADMINRQ")
    assert admin.put("/api/rq/settings", json={"values": {"daily_target_packed": 6}}).status_code == 200
    assert admin.put("/api/rq/settings", json={"values": {"workday_start_hour": 19}}).status_code == 422
    goal = oper.get("/api/rq/dashboard/live").json()["goal"]
    assert goal["target"] == 6 and goal["pct"] == 50 and not goal["automatic"]
    panel = oper.get("/api/rq/dashboard/panel").json()
    kpis = {kpi["key"]: kpi for kpi in panel["kpis"]}
    assert kpis["sla_pct"]["value"] == 100 and kpis["daily_attention"]["base"] == 1
    assert kpis["lead_time_hours"]["value"] is not None and kpis["sla_pct"]["previous"] is None
    assert kpis["fill_rate_pct"]["base"] == 3 and round(kpis["fill_rate_pct"]["value"], 1) == 66.7
    assert len(panel["flow"]) == 30 and panel["flow"][-1]["backlog"] == 2
    assert sum(day["registered"] for day in panel["flow"]) == 3 and sum(day["attended"] for day in panel["flow"]) == 1
    assert len(kpis["sla_pct"]["series"]) == 30 and kpis["sla_pct"]["series"][-1]["value"] == 100
    assert any("crítico" in insight["title"] for insight in panel["insights"])
    assert {stage["key"] for stage in panel["stages"]} >= {"queue", "picking", "packing", "distribution"}
    assert oper.get("/api/rq/dashboard/panel?origin_id=999").json()["flow"][-1]["backlog"] == 0
    assert oper.get("/api/rq/dashboard/panel?date_from=2026-12-10&date_to=2026-12-01").status_code == 422


def test_picking_without_prepared_goods_is_observed_and_can_reopen():
    oper, sup = login("OPER1"), login("SUPERRQ")
    rq = register(oper)
    picking_id = oper.post(f"/api/rq/{rq['id']}/process").json()["picking_id"]
    lines = oper.get(f"/api/rq/pickings/{picking_id}").json()["lines"]
    finished = oper.post(f"/api/rq/pickings/{picking_id}/finish", json={"lines": [
        {"id": line["id"], "prepared_qty": 0, "reason_code": "INC-001"} for line in lines]}).json()
    assert finished["status"] == "OBSERVADO"
    assert oper.post(f"/api/rq/pickings/{picking_id}/packing").status_code == 409
    assert oper.get(f"/api/rq/{rq['id']}").json()["status"] == "OBSERVADO"
    assert oper.post(f"/api/rq/pickings/{picking_id}/reopen", json={"reason": "Stock ubicado"}).status_code == 403
    reopened = sup.post(f"/api/rq/pickings/{picking_id}/reopen", json={"reason": "Stock ubicado en otra zona"}).json()
    assert reopened["status"] == "EN_PICKING"
    detail = oper.get(f"/api/rq/{rq['id']}").json()
    assert detail["status"] == "EN_PICKING" and all(p["status"] == "REVERTIDO" for p in detail["pendings"])


def test_annul_and_priority_require_permissions():
    oper, sup, admin = login("OPER1"), login("SUPERRQ"), login("ADMINRQ")
    rq = register(oper)
    assert oper.patch(f"/api/rq/{rq['id']}/priority", json={"priority": "CRITICA", "reason": "Paraliza obra"}).status_code == 403
    assert sup.patch(f"/api/rq/{rq['id']}/priority", json={"priority": "CRITICA", "reason": "Paraliza obra"}).json()["priority"] == "CRITICA"
    assert sup.post(f"/api/rq/{rq['id']}/annul", json={"reason": "Duplicado"}).status_code == 403
    assert admin.post(f"/api/rq/{rq['id']}/annul", json={"reason": "Documento emitido por error"}).json()["status"] == "ANULADO"
    assert oper.post(f"/api/rq/{rq['id']}/process").status_code == 409


def rq_workbook(number="1"):
    book = Workbook()
    sheet = book.active
    sheet.append(["Tipo documento", "Serie", "Correlativo", "Almacén origen", "Almacén destino", "Prioridad",
                  "Ítem", "Código", "Descripción", "UM", "Cantidad"])
    sheet.append(["GR", "T009", number, "1001", "1002", "NORMAL", 1, "000125", "Filtro de aceite", "UND", 5])
    content = BytesIO()
    book.save(content)
    return content.getvalue()


def uploaded(folder):
    from app.rq_common import UPLOADS
    path = UPLOADS / folder
    return sorted(item.name for item in path.iterdir()) if path.is_dir() else []


def test_excel_preview_is_temporary_and_only_a_confirmed_import_keeps_its_file():
    from app import rq_models
    from app.rq_common import UPLOADS
    assert "gi_isamisa_rq_uploads_" in str(UPLOADS)  # las pruebas no escriben en rq_uploads/
    client, other = login("OPER1"), login("OPER2")
    before = uploaded("imports")

    # Previsualizar varias veces no acumula archivos ni registros: queda solo la última vista previa del usuario.
    for _ in range(3):
        preview = client.post("/api/rq/imports/preview", files={"file": ("rq.xlsx", rq_workbook())})
        assert preview.status_code == 200, preview.text
    preview = preview.json()
    assert preview["expires_at"]
    theirs = other.post("/api/rq/imports/preview", files={"file": ("rq.xlsx", rq_workbook("2"))}).json()
    assert len(uploaded("tmp")) == 2 and uploaded("imports") == before
    with SessionLocal() as db:
        assert db.query(rq_models.RqImport).count() == 2
    assert client.get("/api/rq/imports").json() == []  # el historial no muestra vistas previas

    # Descartar borra el archivo temporal y su registro; descartar otra vez no falla.
    assert other.post(f"/api/rq/imports/{theirs['import_id']}/discard").json() == {"ok": True}
    assert other.post(f"/api/rq/imports/{theirs['import_id']}/discard").status_code == 200
    assert len(uploaded("tmp")) == 1

    # Confirmar guarda el Excel como respaldo de la carga y deja la carpeta temporal vacía.
    confirmed = client.post(f"/api/rq/imports/{preview['import_id']}/confirm", json={})
    assert confirmed.status_code == 200, confirmed.text
    assert len(confirmed.json()["created"]) == 1
    assert uploaded("tmp") == [] and len(uploaded("imports")) == len(before) + 1
    history = client.get("/api/rq/imports").json()
    assert [(row["id"], row["status"]) for row in history] == [(preview["import_id"], "CONFIRMADA")]
    assert client.get(f"/api/rq/imports/{preview['import_id']}/file").status_code == 200


def test_forgotten_excel_previews_expire():
    from app import rq_models
    from app.rq import PREVIEW_TTL
    client, other = login("OPER1"), login("OPER2")
    old = client.post("/api/rq/imports/preview", files={"file": ("rq.xlsx", rq_workbook())}).json()
    with SessionLocal() as db:
        record = db.get(rq_models.RqImport, old["import_id"])
        record.created_at = record.created_at - PREVIEW_TTL - PREVIEW_TTL
        db.commit()
    # Cualquier nueva vista previa limpia las vencidas, aunque sean de otro usuario.
    other.post("/api/rq/imports/preview", files={"file": ("rq.xlsx", rq_workbook("2"))})
    assert len(uploaded("tmp")) == 1
    expired = client.post(f"/api/rq/imports/{old['import_id']}/confirm", json={})
    assert expired.status_code == 404
