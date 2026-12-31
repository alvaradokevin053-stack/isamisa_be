"""Conexión MRP ↔ RQ: un mismo requerimiento se ve, se reserva y se descuenta una sola vez en ambos módulos."""
from test_mrp_flow import (  # noqa: F401  (mismo juego de datos y ayudas)
    SessionLocal, attend, clean_database, confirm, fails, get, login, m, make, models, ok, process, ship, stock_of, day,
)


def guide(client, number="1", lines=None, **extra):
    lines = lines or {"FIL1": 20}
    issue = extra.pop("issue_date", day())
    rows = lines if isinstance(lines, list) else [{"item": i, "code": code, "unit": {"VAC1": "DSS", "ACE1": "GL", "GUA1": "PAR"}.get(code, "UND"), "qty": qty}
                                                  for i, (code, qty) in enumerate(lines.items(), start=1)]
    for row in rows:
        row.setdefault("description", "Producto")
    out = ok(client.post("/api/rq", json={"doc_type": "GR", "doc_series": "T001", "doc_number": number, "issue_date": issue, "priority": "ALTA",
                                          "origin": {"warehouse_code": "1001"}, "dest": {"warehouse_code": "1002"}, "lines": rows, **extra}), 201)
    return out["rq"]


def order_of(client, rq):
    return next(p for p in get(client, rq)["pickings"] if p["status"] == "PENDIENTE")["order"]


def rq_of(client, rq_id):
    return ok(client.get(f"/api/rq/{rq_id}"))


def mirror(client, rq):
    return get(client, rq["mrp"])


def test_mrp_order_reaches_the_rq_queue_and_departure_discounts_once():
    c = login()
    rq = make(c, "PED-9", {"FIL1": 30, "ACE1": 4}, priority="CRITICA", required_date=day(3))
    assert ok(c.get("/api/rq")) == []  # sin procesar no hay orden
    process(c, rq)
    order = order_of(c, rq)
    detail = rq_of(c, order["id"])
    assert (detail["status"], detail["priority"], detail["required_date"], detail["dest"]["label"]) == ("EMITIDO", "CRITICA", day(3), "TINAJAS II")
    assert detail["mrp"]["number"] == "PED-9" and detail["doc_label"] == "MRP PED-9 · PK-000001" and detail["source"] == "MRP"
    assert {l["code"]: l["requested_qty"] for l in detail["detail"]} == {"FIL1": 30, "ACE1": 4}
    picking = attend(c, order["id"], until="picking")
    seen = {l["code"]: (l["stock_system"], l["stock_available"]) for l in ok(c.get(f"/api/rq/pickings/{picking}"))["lines"]}
    assert seen["FIL1"] == (100, 100)  # lo reservado para esta orden cuenta como disponible para ella
    assert stock_of(c, "FIL1") == (70, 0, 70)  # descontado desde el inicio del picking
    assert get(c, rq)["status"] == "EN_PROCESAMIENTO" and get(c, rq)["lines"][0]["reserved"] == 30  # pero aún no atendido
    ship(c, picking)
    assert stock_of(c, "FIL1") == (70, 0, 70) and stock_of(c, "ACE1") == (26, 0, 26)
    out = get(c, rq)
    assert out["status"] == "ATENDIDO" and out["pickings"][0]["status"] == "ATENDIDO" and out["pickings"][0]["order"]["status"] == "EN_RUTA"
    assert len(ok(c.get("/api/mrp/requests"))["rows"]) == 1  # la orden no vuelve al MRP como otro requerimiento


def test_guide_registered_in_rq_reserves_and_plans_its_shortage():
    c = login("OPE")
    rq = guide(c, lines={"FIL1": 20, "GUA1": 15})
    admin = login()
    out = mirror(admin, rq)
    assert (out["number"], out["origin"], out["status"], out["priority"]) == (rq["number"], "RQ", "EN_PROCESAMIENTO", "ALTA")
    assert {l["code"]: (l["approved"], l["reserved"], l["uncovered"]) for l in out["lines"]} == {"FIL1": (20, 20, 0), "GUA1": (15, 12, 3)}
    assert stock_of(admin, "FIL1") == (80, 0, 80) and stock_of(admin, "GUA1") == (0, 0, 0)  # la guía descuenta al registrarse
    plan = next(r for r in ok(admin.get("/api/mrp/planning"))["rows"] if r["code"] == "GUA1")
    assert plan["missing"] == 3 and plan["action"] == "COMPRAR"
    assert len(ok(admin.get("/api/rq"))) == 1  # procesar en el MRP no crea otra orden
    process(admin, {"id": rq["mrp"]["id"]})
    assert len(ok(admin.get("/api/rq"))) == 1
    # Otro requerimiento ya no puede comprometer lo que esta guía reservó.
    other = make(admin, "PED-1", {"FIL1": 90})
    assert process(admin, other)[0]["result"] == "Sin reserva"
    attend(admin, rq["id"], {"GUA1": 12})
    assert stock_of(admin, "FIL1") == (80, 0, 80) and stock_of(admin, "GUA1") == (0, 0, 0)
    assert mirror(admin, rq)["status"] == "PARCIAL"
    # Llega stock: el saldo se reserva solo para la guía y se regulariza en RQ.
    ok(admin.post("/api/mrp/stock/adjust", json={"warehouse_id": 1, "code": "GUA1", "qty": 10, "reason": "Ingreso"}), 201)
    process(admin, {"id": rq["mrp"]["id"]})
    assert stock_of(admin, "GUA1") == (7, 0, 7)
    pending = ok(admin.get("/api/rq/pendings"))[0]
    assert pending["stock_ready"] and pending["stock_available"] == 10
    again = ok(admin.post(f"/api/rq/{rq['id']}/regularize", json={"pending_ids": [pending["id"]]}))["picking_id"]
    line = ok(admin.get(f"/api/rq/pickings/{again}"))["lines"][0]
    ok(admin.post(f"/api/rq/pickings/{again}/finish", json={"lines": [{"id": line["id"], "conform": True}]}))
    ship(admin, again)
    assert stock_of(admin, "GUA1") == (7, 0, 7) and mirror(admin, rq)["status"] == "ATENDIDO"


def test_annulments_travel_between_modules():
    c = login()
    # Nació en RQ: se anula allí y en ambos lados.
    rq = guide(c)
    fails(c.post("/api/mrp/requests/annul", json={"ids": [rq["mrp"]["id"]], "reason": "No va"}), 409, "módulo RQ")
    ok(c.post(f"/api/rq/{rq['id']}/annul", json={"reason": "Guía anulada"}))
    assert mirror(c, rq)["status"] == "ANULADO" and stock_of(c, "FIL1") == (100, 0, 100)
    # Nació en MRP: anular la orden en RQ devuelve la necesidad al MRP.
    a = make(c, "PED-1", {"FIL1": 10})
    process(c, a)
    first = order_of(c, a)
    ok(c.post(f"/api/rq/{first['id']}/annul", json={"reason": "Mal armado"}))
    out = get(c, a)
    assert out["status"] == "EN_PROCESAMIENTO" and out["lines"][0]["pending"] == 10 and stock_of(c, "FIL1") == (100, 0, 100)
    process(c, a)
    second = order_of(c, a)
    assert second["id"] != first["id"]
    # Liberar en el MRP retira la orden de la cola; una orden en preparación ya no se puede retirar desde el MRP.
    ok(c.post(f"/api/mrp/pickings/{get(c, a)['pickings'][-1]['id']}/release", json={"reason": "Reprogramado"}))
    assert rq_of(c, second["id"])["status"] == "ANULADO"
    process(c, a)
    third = order_of(c, a)
    attend(c, third["id"], until="picking")
    fails(c.post("/api/mrp/requests/annul", json={"ids": [a["id"]], "reason": "Tarde"}), 409, "ya se está preparando")
    fails(c.post(f"/api/mrp/pickings/{get(c, a)['pickings'][-1]['id']}/release", json={"reason": "Tarde"}), 409, "ya se está preparando")
    ok(c.post(f"/api/rq/{third['id']}/annul", json={"reason": "Tarde"}))
    ok(c.post("/api/mrp/requests/annul", json={"ids": [a["id"]], "reason": "Ya no va"}))
    assert get(c, a)["status"] == "ANULADO" and stock_of(c, "FIL1") == (100, 0, 100)


def test_annulled_balance_releases_its_reservation():
    c = login()
    a, b = make(c, "PED-1", {"FIL1": 40}), guide(c, lines={"ACE1": 10})
    process(c, a)
    confirm(c, a, {"FIL1": 25})
    attend(c, b["id"], {"ACE1": 6})
    assert stock_of(c, "FIL1") == (60, 0, 60) and stock_of(c, "ACE1") == (20, 0, 20)
    for pending in ok(c.get("/api/rq/pendings")):
        ok(c.post(f"/api/rq/pendings/{pending['id']}/annul", json={"reason": "No se ubicó"}))
    assert stock_of(c, "FIL1") == (75, 0, 75) and stock_of(c, "ACE1") == (24, 0, 24)
    line = get(c, a)["lines"][0]
    assert (line["pending"], get(c, a)["status"]) == (15, "PARCIAL")  # la necesidad sigue en el MRP
    assert mirror(c, b)["status"] == "ATENDIDO" and mirror(c, b)["lines"][0]["cancelled"] == 4
    process(c, a)
    assert rq_of(c, order_of(c, a)["id"])["detail"][0]["requested_qty"] == 15


def test_guide_already_in_the_loaded_stock_is_not_discounted_again():
    c = login()
    # La base se cortó ayer y la guía es de hace tres días: el ERP ya la había descontado.
    rq = guide(c, lines={"FIL1": 20, "GUA1": 15}, issue_date=day(-3))
    assert stock_of(c, "FIL1") == (100, 0, 100) and stock_of(c, "GUA1") == (12, 0, 12)
    assert {l["code"]: (l["reserved"], l["uncovered"]) for l in mirror(c, rq)["lines"]} == {"FIL1": (20, 0), "GUA1": (15, 0)}
    attend(c, rq["id"], {"GUA1": 14})
    assert stock_of(c, "FIL1") == (100, 0, 100)
    ok(c.post(f"/api/rq/pendings/{ok(c.get('/api/rq/pendings'))[0]['id']}/annul", json={"reason": "No va"}))
    assert stock_of(c, "GUA1") == (13, 0, 13) and mirror(c, rq)["status"] == "ATENDIDO"  # lo que no salió vuelve


def test_stock_load_between_guide_and_departure_does_not_discount_twice():
    from test_mrp_flow import load, local
    c = login()
    rq = guide(c)
    assert stock_of(c, "FIL1") == (80, 0, 80)
    ok(load(c, [["FIL1", "REPUESTOS", "Filtro", "UND", "1001", 80, 10, None, None, None]], local()))
    assert stock_of(c, "FIL1") == (80, 0, 80)
    attend(c, rq["id"])
    assert stock_of(c, "FIL1") == (80, 0, 80) and mirror(c, rq)["status"] == "ATENDIDO"
    other = guide(c, number="2")
    fails(c.post(f"/api/mrp/pickings/{mirror(c, other)['pickings'][0]['id']}/release", json={"reason": "No va"}), 409, "guía ya descontada")
    ok(c.post(f"/api/rq/{other['id']}/annul", json={"reason": "Guía anulada"}))
    assert stock_of(c, "FIL1") == (80, 0, 80)


def test_priority_and_date_are_shared():
    c = login()
    a = make(c, "PED-1", {"FIL1": 10})
    process(c, a)
    order = order_of(c, a)
    ok(c.patch(f"/api/mrp/requests/{a['id']}", json={"priority": "CRITICA", "required_date": day(5), "reason": "Urgente"}))
    assert (rq_of(c, order["id"])["priority"], rq_of(c, order["id"])["required_date"]) == ("CRITICA", day(5))
    ok(c.patch(f"/api/rq/{order['id']}/priority", json={"priority": "BAJA", "reason": "Ya no urge"}))
    assert get(c, a)["priority"] == "BAJA"
    rq = guide(c)
    fails(c.patch(f"/api/mrp/requests/{rq['mrp']['id']}", json={"source_warehouse_id": 2, "reason": "Otro"}), 409, "guía")


def test_undelivered_goods_discount_again_but_are_not_a_new_attention():
    c = login()
    a = make(c, "PED-1", {"FIL1": 10})
    process(c, a)
    trip = confirm(c, a)
    item = trip["items"][0]
    line = rq_of(c, item["rq"]["id"])["detail"][0]
    ok(c.post(f"/api/rq/schedule-items/{item['id']}/deliver", json={"receiver": "Ana", "packages_received": 1, "lines": [{"rq_line_id": line["id"], "received_qty": 8}]}))
    assert stock_of(c, "FIL1") == (90, 0, 90) and get(c, a)["status"] == "ATENDIDO"
    pending = ok(c.get("/api/rq/pendings"))[0]
    picking = ok(c.post(f"/api/rq/{item['rq']['id']}/regularize", json={"pending_ids": [pending["id"]]}))["picking_id"]
    row = ok(c.get(f"/api/rq/pickings/{picking}"))["lines"][0]
    ok(c.post(f"/api/rq/pickings/{picking}/finish", json={"lines": [{"id": row["id"], "conform": True}]}))
    ship(c, picking)
    assert stock_of(c, "FIL1") == (88, 0, 88) and len([p for p in get(c, a)["pickings"] if p["status"] == "PENDIENTE"]) == 0 and get(c, a)["lines"][0]["attended"] == 10


def test_guide_of_an_mrp_order_is_linked_not_duplicated():
    c = login()
    a = make(c, "PED-1", {"FIL1": 10})
    process(c, a)
    order = order_of(c, a)
    out = ok(c.post("/api/rq", json={"doc_type": "GR", "doc_series": "T001", "doc_number": "55", "nt_number": order["number"], "origin": {"warehouse_code": "1001"},
                                     "dest": {"warehouse_code": "1002"}, "lines": [{"item": 1, "code": "FIL1", "description": "Filtro", "unit": "UND", "qty": 10}]}), 201)
    assert out["linked"] and out["rq"]["id"] == order["id"] and out["rq"]["gr_number"] == "T001-55"
    assert stock_of(c, "FIL1") == (100, 10, 90) and order_of(c, a)["gr_number"] == "T001-55"


def test_repeated_sku_units_and_goods_without_registered_stock():
    c = login()
    ok(c.post("/api/mrp/units", json={"code": "ACE1", "from_unit": "BALDE", "to_unit": "GL", "factor": 5}), 201)
    rq = guide(c, lines=[{"item": 1, "code": "ACE1", "unit": "BALDE", "qty": 2}, {"item": 2, "code": "ACE1", "unit": "GL", "qty": 3},
                         {"item": 3, "code": "GUA1", "unit": "PAR", "qty": 15}, {"item": 4, "code": "NUEVO", "unit": "UND", "qty": 1}])
    out = {l["code"]: l for l in mirror(c, rq)["lines"]}
    assert (out["ACE1"]["approved"], out["ACE1"]["unit"], out["ACE1"]["reserved"]) == (13, "GL", 13)
    attend(c, rq["id"])
    assert stock_of(c, "ACE1") == (17, 0, 17)
    assert stock_of(c, "GUA1") == (-3, 0, -3)  # salió físicamente más de lo registrado: queda a la vista
    assert mirror(c, rq)["status"] == "ATENDIDO"


def test_old_and_inactive_warehouse_rqs_do_not_touch_the_mrp():
    c = login()
    old = guide(c)
    with SessionLocal() as db:  # un RQ anterior a la conexión no tiene enlace
        db.query(m.MrpRqLineLink).delete()
        db.query(m.MrpRqLink).delete()
        db.query(m.MrpReservation).delete()
        db.query(m.MrpMovement).delete()
        db.commit()
    attend(c, old["id"])
    assert stock_of(c, "FIL1") == (100, 0, 100)
    with SessionLocal() as db:
        db.get(models.Warehouse, 1).active = 0
        db.commit()
    response = c.post("/api/rq", json={"doc_type": "GR", "doc_series": "T001", "doc_number": "2", "origin": {"warehouse_code": "1001"}, "dest": {"warehouse_code": "1002"},
                                       "lines": [{"item": 1, "code": "FIL1", "description": "Filtro", "unit": "UND", "qty": 1}]})
    assert response.status_code == 422 or response.json()["rq"]["mrp"] is None
