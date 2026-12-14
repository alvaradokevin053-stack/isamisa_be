"""Pruebas de regresión de stock y auditorías con una base temporal aislada."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from pydantic import SecretStr
from sqlalchemy import create_engine

_db_temp = tempfile.TemporaryDirectory(prefix="gi_isamisa_test_")
os.environ["DATABASE_URL"] = f"sqlite:///{_db_temp.name}/test.db"

from app.main import app, initialize_admin  # noqa: E402
from app import main as api_module  # noqa: E402
from app.database import Base, engine, SessionLocal  # noqa: E402
from app import models  # noqa: E402
from app.security import MODULES, hash_password, verify_password  # noqa: E402


@pytest.fixture(autouse=True)
def clean_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        db.add(models.User(
            username="TESTADMIN",
            display_name="Test Admin",
            role="ADMIN",
            password_hash=hash_password("TestAdmin2026"),
            permissions_json="[]",
            active=True,
            must_change_password=False,
        ))
        db.commit()
    yield
    engine.dispose()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        response = test_client.post("/api/auth/login", json={
            "username": "TESTADMIN",
            "password": "TestAdmin2026",
        })
        assert response.status_code == 200, response.text
        yield test_client


def test_production_admin_requires_a_configured_password(monkeypatch):
    monkeypatch.setattr(api_module.settings, "production", True)
    monkeypatch.setattr(api_module.settings, "initial_admin_password", None)
    with SessionLocal() as db:
        db.query(models.User).delete()
        db.commit()

    with pytest.raises(RuntimeError, match="INITIAL_ADMIN_PASSWORD"):
        initialize_admin()

    password = "TemporaryTestOnlyPassword"
    monkeypatch.setattr(api_module.settings, "initial_admin_password", SecretStr(password))
    initialize_admin()
    with SessionLocal() as db:
        admin = db.query(models.User).filter_by(username="ADMIN").one()
        assert admin.must_change_password
        assert verify_password(password, admin.password_hash)
        admin.password_hash = hash_password(api_module.INITIAL_ADMIN_PASSWORD)
        db.commit()

    with pytest.raises(RuntimeError, match="contraseña predeterminada"):
        initialize_admin()


def test_evidence_download_resolves_a_legacy_windows_path(client, monkeypatch, tmp_path):
    monkeypatch.setattr(api_module, "AUDIT_UPLOADS", tmp_path)
    warehouse = client.post("/api/warehouses", json={"code": "TEST", "name": "Pruebas"})
    assert warehouse.status_code == 201, warehouse.text
    upload = client.post(
        f"/api/audit-evidence?warehouse_id={warehouse.json()['id']}",
        files={"file": ("informe.pdf", b"test attachment", "application/pdf")},
    )
    assert upload.status_code == 201, upload.text

    evidence_id = upload.json()["id"]
    with SessionLocal() as db:
        evidence = db.get(models.AuditEvidence, evidence_id)
        assert evidence.stored_path == next(tmp_path.iterdir()).name
        evidence.stored_path = "C:\\old\\audit_uploads\\" + evidence.stored_path
        db.commit()

    download = client.get(f"/api/audit-evidence/{evidence_id}/file")
    assert download.status_code == 200, download.text
    assert download.content == b"test attachment"


def excel(headers, rows):
    book = Workbook()
    sheet = book.active
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    buffer = BytesIO()
    book.save(buffer)
    return ("inventario.xlsx", buffer.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def test_api_requires_login_and_logout_revokes_the_session():
    with TestClient(app) as anonymous:
        assert anonymous.get("/api/health").status_code == 200
        denied = anonymous.get("/api/dashboard", headers={"Origin": "http://localhost:5173"})
        assert denied.status_code == 401
        assert denied.headers["access-control-allow-origin"] == "http://localhost:5173"
        assert anonymous.post("/api/auth/login", json={
            "username": "TESTADMIN",
            "password": "incorrecta",
        }).status_code == 401
        assert anonymous.post("/api/auth/login", json={
            "username": "TESTADMIN",
            "password": "TestAdmin2026",
        }).status_code == 200
        assert anonymous.get("/api/dashboard").status_code == 200
        assert anonymous.post("/api/auth/logout").status_code == 200
        assert anonymous.get("/api/dashboard").status_code == 401


def test_module_permissions_and_forced_password_change(client):
    created = client.post("/api/users", json={
        "username": "etiquetas",
        "display_name": "Operador Etiquetas",
        "job_title": "Operador",
        "role": "USUARIO",
        "password": "Temporal2026",
        "permissions": ["labels"],
    })
    assert created.status_code == 201, created.text
    assert created.json()["must_change_password"] is True
    assert created.json()["permissions"] == ["labels"]

    with TestClient(app) as restricted:
        logged_in = restricted.post("/api/auth/login", json={
            "username": "ETIQUETAS",
            "password": "Temporal2026",
        })
        assert logged_in.status_code == 200
        assert restricted.get("/api/products").status_code == 403
        changed = restricted.post("/api/auth/password", json={
            "new_password": "NuevaClave2026",
        })
        assert changed.status_code == 200, changed.text
        assert changed.json()["must_change_password"] is False
        assert restricted.get("/api/products").status_code == 200
        assert restricted.get("/api/dashboard").status_code == 403
        assert restricted.get("/api/users").status_code == 403
        assert restricted.post("/api/products", json={
            "code": "DENEGADO",
            "description": "No permitido",
        }).status_code == 403


def test_user_deletion_migrates_existing_accounts(monkeypatch, tmp_path):
    legacy_engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    try:
        with legacy_engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, active BOOLEAN NOT NULL)")
            conn.exec_driver_sql("INSERT INTO users (id, active) VALUES (1, 1), (2, 0)")
        monkeypatch.setattr(api_module, "engine", legacy_engine)
        api_module.ensure_user_deletion_column()
        api_module.ensure_user_deletion_column()
        with legacy_engine.connect() as conn:
            rows = conn.exec_driver_sql("SELECT id, active, deleted_at FROM users ORDER BY id").all()
        assert rows == [(1, 1, None), (2, 0, None)]
    finally:
        legacy_engine.dispose()


def test_user_deletion_revokes_access_and_preserves_account(client):
    user = {
        "username": "operador",
        "display_name": "Operador",
        "password": "Temporal2026",
        "role": "USUARIO",
    }
    created = client.post("/api/users", json=user)
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]
    url = f"/api/users/{user_id}"
    admin_id = client.get("/api/auth/me").json()["id"]
    assert client.delete(f"/api/users/{admin_id}").status_code == 409
    assert client.delete("/api/users/99999").status_code == 404

    # Disabling an account keeps it in the list and allows an administrator to reactivate it.
    update = {"display_name": user["display_name"], "role": user["role"], "active": False}
    assert client.put(url, json=update).status_code == 200
    assert any(account["id"] == user_id for account in client.get("/api/users").json())
    update["active"] = True
    assert client.put(url, json=update).status_code == 200

    with TestClient(app) as operator:
        credentials = {"username": user["username"], "password": user["password"]}
        assert operator.post("/api/auth/login", json=credentials).status_code == 200
        assert operator.post("/api/auth/password", json={"new_password": "Personal2026"}).status_code == 200
        credentials["password"] = "Personal2026"
        assert operator.delete(f"/api/users/{admin_id}").status_code == 403

        response = client.delete(url)
        assert response.status_code == 204, response.text
        assert not response.content
        assert operator.get("/api/auth/me").status_code == 401
        assert operator.post("/api/auth/login", json=credentials).status_code == 401

    assert client.delete(url).status_code == 204
    assert all(account["id"] != user_id for account in client.get("/api/users").json())
    assert client.put(url, json=update).status_code == 404
    assert client.post(f"{url}/reset-password", json={"new_password": "Temporal2026"}).status_code == 404
    assert client.post("/api/users", json=user).status_code == 409
    with SessionLocal() as db:
        deleted = db.get(models.User, user_id)
        assert deleted.username == "OPERADOR"
        assert deleted.deleted_at is not None
        assert not deleted.active
        assert db.query(models.UserSession).filter_by(user_id=user_id).count() == 0


def test_administrators_cannot_delete_each_other_concurrently(client):
    with SessionLocal() as db:
        second = models.User(
            username="SECONDADMIN",
            display_name="Second Admin",
            role="ADMIN",
            password_hash=hash_password("SecondAdmin2026"),
            must_change_password=False,
        )
        db.add(second)
        db.commit()
        second_id = second.id

    first_id = client.get("/api/auth/me").json()["id"]
    with TestClient(app) as second_client, ThreadPoolExecutor(max_workers=2) as pool:
        login = second_client.post("/api/auth/login", json={
            "username": "SECONDADMIN", "password": "SecondAdmin2026",
        })
        assert login.status_code == 200, login.text
        first_request = pool.submit(client.delete, f"/api/users/{second_id}")
        second_request = pool.submit(second_client.delete, f"/api/users/{first_id}")
        statuses = sorted([first_request.result().status_code, second_request.result().status_code])
        assert statuses in ([204, 401], [204, 403])

    with SessionLocal() as db:
        assert db.query(models.User).filter_by(role="ADMIN", active=True, deleted_at=None).count() == 1


def test_initial_admin_is_created_with_a_hashed_temporary_password(client):
    with SessionLocal() as db:
        db.query(models.UserSession).delete()
        db.query(models.User).delete()
        db.commit()

    initialize_admin()

    with SessionLocal() as db:
        user = db.query(models.User).filter_by(username="ADMIN").one()
        assert user.display_name == "KEVIN ALVARADO"
        assert user.job_title == "DESARROLLADOR"
        assert user.role == "ADMIN"
        assert user.must_change_password is True
        assert user.password_hash != "ADMIN2026"
        assert verify_password("ADMIN2026", user.password_hash)
        assert set(json.loads(user.permissions_json)) == set(MODULES)


def complete_warehouse_evaluation(client, audit):
    response = client.post('/api/warehouse-evaluations', json={
        'audit_id': audit['id'],
        'warehouse_id': audit['warehouse_id'],
        'subwarehouse_id': audit['subwarehouse_id'],
        'period': audit['period'],
        'auditor': audit['responsible'],
        'scores': [{'key': str(index), 'score': 4, 'max': 5} for index in range(20)]
    })
    assert response.status_code == 201, response.text


def test_audit_summaries_aggregate_all_audit_lines_in_one_response(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    imported = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [
            ['EXACT-1', 'A', 'Exacto', 'UND', 2, 'PEN', 1],
            ['SHORT-1', 'A', 'Faltante', 'UND', 5, 'PEN', 1],
            ['PENDING-1', 'A', 'Pendiente', 'UND', 7, 'PEN', 1],
        ])})
    assert imported.status_code == 200, imported.text
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'
    }).json()
    lines = client.get(f"/api/audits/{audit['id']}/lines").json()
    by_code = {line['snapshot_code']: line for line in lines}
    assert client.put(f"/api/audit-lines/{by_code['EXACT-1']['id']}", json={
        'physical_qty': 2
    }).status_code == 200
    assert client.put(f"/api/audit-lines/{by_code['SHORT-1']['id']}", json={
        'physical_qty': 3, 'reason': 'FALLA DE FABRICA'
    }).status_code == 200

    response = client.get('/api/audits/summaries')

    assert response.status_code == 200, response.text
    summary = next(row for row in response.json() if row['audit_id'] == audit['id'])
    assert summary == {
        'audit_id': audit['id'],
        'lines': 3,
        'counted': 2,
        'perfect_lines': 1,
        'pending': 1,
        'eri': 50,
        'shortage_lines': 1,
        'surplus_lines': 0,
        'factory_failure_lines': 1,
    }


def test_audit_links_latest_warehouse_stock_and_closes_once(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    product = client.post('/api/products', json={'code': 'A-1', 'description': 'Producto A', 'unit_cost': 5}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    response = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['A-1', 'Línea', 'Producto A', 'UND', 8, 'PEN', 5],
                                ['A-1', 'Línea', 'Producto A', 'UND', 2, 'PEN', 5]])})
    assert response.status_code == 200, response.text
    created = client.post('/api/audits', json={'number': 'MANUAL-NUMBER', 'warehouse_id': warehouse['id'],
        'period': '2026-12', 'responsible': 'Kevin'})
    assert created.status_code == 201, created.text
    audit = created.json()
    assert audit['number'].startswith('AUD-')
    assert audit['number'] != 'MANUAL-NUMBER'
    lines = client.get(f"/api/audits/{audit['id']}/lines").json()
    assert len(lines) == 1
    assert lines[0]['product_id'] == product['id']
    assert lines[0]['system_qty'] == 10
    assert lines[0]['snapshot_unit_cost'] == 5
    assert client.post(f"/api/audits/{audit['id']}/close").status_code == 409
    line = lines[0]
    automatic_count = client.put(f"/api/audit-lines/{line['id']}", json={'physical_qty': 9})
    assert automatic_count.status_code == 200
    assert automatic_count.json()['reason'] == 'FALTANTE'
    assert client.put(f"/api/audit-lines/{line['id']}", json={
        'physical_qty': 9, 'reason': 'FALTANTE'}).status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/reconcile").status_code == 409
    transition = client.post(f"/api/audits/{audit['id']}/evaluation")
    assert transition.status_code == 200
    assert transition.json()['status'] == 'EVALUACION'
    assert client.post(f"/api/audits/{audit['id']}/reconcile").status_code == 400
    complete_warehouse_evaluation(client, audit)
    transition = client.post(f"/api/audits/{audit['id']}/reconcile")
    assert transition.status_code == 200
    assert transition.json()['status'] == 'CONCILIACION'
    assert client.post(f"/api/audits/{audit['id']}/close").status_code == 409
    assert client.post(f"/api/audits/{audit['id']}/prepare-close").status_code == 200
    closed = client.post(f"/api/audits/{audit['id']}/close")
    assert closed.status_code == 200
    assert closed.json()['valuation']['complete'] is True
    assert closed.json()['valuation']['by_currency'][0]['currency'] == 'PEN'
    assert closed.json()['valuation']['by_currency'][0]['shortage_value'] == 5
    assert client.post(f"/api/audits/{audit['id']}/close").status_code == 409
    assert client.put(f"/api/audit-lines/{line['id']}", json={
        'physical_qty': 10, 'reason': ''}).status_code == 409
    history = client.get(f"/api/audits/{audit['id']}/history").json()
    assert {entry['action'] for entry in history} >= {
        'CREAR_AUDITORIA', 'ACTUALIZAR_CONTEO', 'CONTEO_COMPLETADO',
        'EVALUACION_GUARDADA', 'EVALUACION_COMPLETADA', 'CONCILIACION_COMPLETADA', 'CIERRE'
    }


def test_vite_loopback_origin_is_allowed_by_cors(client):
    response = client.options('/api/audits', headers={
        'Origin': 'http://127.0.0.1:5173',
        'Access-Control-Request-Method': 'GET'
    })
    assert response.status_code == 200
    assert response.headers['access-control-allow-origin'] == 'http://127.0.0.1:5173'


def test_private_lan_origin_is_allowed_by_cors(client):
    response = client.options('/api/audits', headers={
        'Origin': 'http://192.168.1.23:5173',
        'Access-Control-Request-Method': 'GET'
    })
    assert response.status_code == 200
    assert response.headers['access-control-allow-origin'] == 'http://192.168.1.23:5173'


def test_public_origin_is_not_allowed_by_cors(client):
    response = client.options('/api/audits', headers={
        'Origin': 'http://203.0.113.23:5173',
        'Access-Control-Request-Method': 'GET'
    })
    assert 'access-control-allow-origin' not in response.headers


def test_eri_excludes_pending_lines_and_partial_audit_uses_selected_stock_lines(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    assert client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['A-1', 'F', 'Producto A', 'UND', 5, 'PEN', 10],
                                ['B-1', 'F', 'Producto B', 'UND', 7, 'USD', 2]])}).status_code == 200
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin',
        'audit_type': 'PARCIAL'
    })
    assert audit.status_code == 201, audit.text
    assert audit.json()['number'].startswith('AUD-')
    assert audit.json()['audit_type'] == 'PARCIAL'
    assert client.post(f"/api/audits/{audit.json()['id']}/lines", json={
        'product_id': client.get('/api/products').json()[0]['id']
    }).status_code == 201
    lines = client.get(f"/api/audits/{audit.json()['id']}/lines").json()
    assert len(lines) == 1
    assert lines[0]['system_qty'] in (5, 7)
    assert client.get(f"/api/audits/{audit.json()['id']}/summary").json()['eri'] == 0


def test_active_audit_prevents_duplicate_scope_and_counts_exact_only(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    assert client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['A-1', 'F', 'Producto A', 'UND', 5, 'PEN', 10],
                                ['B-1', 'F', 'Producto B', 'UND', 7, 'PEN', 10]])}).status_code == 200
    audit = client.post('/api/audits', json={
        'number': 'AUD-ERI', 'warehouse_id': warehouse['id'], 'period': '2026-12'
    }).json()
    duplicate = client.post('/api/audits', json={
        'number': 'AUD-DUP', 'warehouse_id': warehouse['id'], 'period': '2026-12'
    })
    assert duplicate.status_code == 409
    lines = client.get(f"/api/audits/{audit['id']}/lines").json()
    assert client.put(f"/api/audit-lines/{lines[0]['id']}", json={'physical_qty': 5}).status_code == 200
    summary = client.get(f"/api/audits/{audit['id']}/summary").json()
    assert summary['counted'] == 1
    assert summary['pending'] == 1
    assert summary['eri'] == 100


def test_general_audit_requires_a_loaded_stock_base(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    response = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'
    })

    assert response.status_code == 409
    assert 'base de stock' in response.json()['detail']
    assert client.get('/api/audits').json() == []


def test_complete_count_saves_drafts_and_auto_classifies_differences(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    imported = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['SHORT-1', 'A', 'Faltante', 'UND', 5, 'PEN', 10],
                                ['OVER-1', 'A', 'Excedente', 'UND', 2, 'PEN', 10]])})
    assert imported.status_code == 200, imported.text
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'
    }).json()
    lines = client.get(f"/api/audits/{audit['id']}/lines").json()
    by_code = {line['snapshot_code']: line for line in lines}

    partial = client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': [{
        'line_id': by_code['OVER-1']['id'], 'physical_qty': 4
    }]})
    assert partial.status_code == 200, partial.text
    assert partial.json() == {
        'status': 'EN_PROCESO', 'complete': False, 'lines': 2, 'counted': 1, 'pending': 1
    }

    cleared = client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': [{
        'line_id': by_code['OVER-1']['id'], 'physical_qty': None
    }]})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()['counted'] == 0
    assert cleared.json()['pending'] == 2

    completed = client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': [{
        'line_id': by_code['SHORT-1']['id'], 'physical_qty': 3
    }, {
        'line_id': by_code['OVER-1']['id'], 'physical_qty': 4
    }]})
    assert completed.status_code == 200, completed.text
    assert completed.json()['complete'] is True
    assert completed.json()['status'] == 'EVALUACION'
    saved = {line['snapshot_code']: line for line in client.get(f"/api/audits/{audit['id']}/lines").json()}
    assert saved['SHORT-1']['reason'] == 'FALTANTE'
    assert saved['OVER-1']['reason'] == 'SOBRANTE'


def test_count_locations_persist_individually_and_in_batch(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    imported = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['LOC-1', 'A', 'Producto uno', 'UND', 5, 'PEN', 10],
                                ['LOC-2', 'A', 'Producto dos', 'UND', 3, 'PEN', 10]])})
    assert imported.status_code == 200, imported.text
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'
    }).json()
    lines = client.get(f"/api/audits/{audit['id']}/lines").json()
    by_code = {line['snapshot_code']: line for line in lines}
    assert by_code['LOC-2']['location_code'] == ''
    assert by_code['LOC-2']['aisle'] == ''
    assert by_code['LOC-2']['shelf'] == ''
    assert by_code['LOC-2']['count_confirmed'] is False

    mismatched_confirmation = client.put(f"/api/audit-lines/{by_code['LOC-1']['id']}", json={
        'physical_qty': 4, 'count_confirmed': True
    })
    assert mismatched_confirmation.status_code == 400

    individual = client.put(f"/api/audit-lines/{by_code['LOC-1']['id']}", json={
        'physical_qty': 5, 'location_code': 'UB-01', 'aisle': 'P-2', 'shelf': 'E-4',
        'count_confirmed': True
    })
    assert individual.status_code == 200, individual.text
    assert individual.json()['count_confirmed'] is True
    legacy_update = client.put(f"/api/audit-lines/{by_code['LOC-1']['id']}", json={
        'physical_qty': 5
    })
    assert legacy_update.status_code == 200, legacy_update.text
    assert legacy_update.json()['count_confirmed'] is True
    assert legacy_update.json()['location_code'] == 'UB-01'
    assert legacy_update.json()['aisle'] == 'P-2'
    assert legacy_update.json()['shelf'] == 'E-4'

    invalid_batch = client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': [{
        'line_id': by_code['LOC-2']['id'], 'physical_qty': 2, 'count_confirmed': True
    }]})
    assert invalid_batch.status_code == 400

    batch = client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': [{
        'line_id': by_code['LOC-2']['id'], 'physical_qty': 3,
        'location_code': 'UB-02', 'aisle': 'P-5', 'shelf': 'E-8',
        'count_confirmed': True
    }]})
    assert batch.status_code == 200, batch.text
    assert batch.json()['complete'] is True
    saved = {line['snapshot_code']: line for line in client.get(
        f"/api/audits/{audit['id']}/lines"
    ).json()}
    assert (saved['LOC-1']['location_code'], saved['LOC-1']['aisle'], saved['LOC-1']['shelf']) == (
        'UB-01', 'P-2', 'E-4'
    )
    assert (saved['LOC-2']['location_code'], saved['LOC-2']['aisle'], saved['LOC-2']['shelf']) == (
        'UB-02', 'P-5', 'E-8'
    )
    assert saved['LOC-1']['count_confirmed'] is True
    assert saved['LOC-2']['count_confirmed'] is True


def test_audit_dashboard_reports_currency_values_per_warehouse_and_failed_products(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    imported = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['PEN-1', 'A', 'Producto PEN', 'UND', 5, 'PEN', 10],
                                ['USD-1', 'B', 'Producto USD', 'UND', 3, 'USD', 4]])})
    assert imported.status_code == 200, imported.text
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'
    }).json()
    lines = client.get(f"/api/audits/{audit['id']}/lines").json()
    for line in lines:
        quantity = line['system_qty'] - 1 if line['snapshot_currency'] == 'PEN' else line['system_qty'] + 2
        response = client.put(f"/api/audit-lines/{line['id']}", json={
            'physical_qty': quantity, 'reason': 'FALTANTE' if quantity < line['system_qty'] else 'SOBRANTE',
            'condition': 'FALLADO' if line['snapshot_currency'] == 'USD' else 'NORMAL'
        })
        assert response.status_code == 200, response.text

    dashboard = client.get('/api/audits/dashboard', params={
        'warehouse_id': warehouse['id'], 'period': '2026-12'
    })
    assert dashboard.status_code == 200, dashboard.text
    result = dashboard.json()
    assert result['failed_lines'] == 1
    assert result['difference_value_by_currency'] == {'PEN': 10, 'USD': 8}
    warehouse_row = result['by_warehouse'][0]
    assert warehouse_row['warehouse_id'] == warehouse['id']
    assert warehouse_row['difference_value_by_currency'] == {'PEN': 10, 'USD': 8}


def test_reconciliation_edits_line_decision_without_changing_physical_count(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    imported = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['A-1', 'A', 'Producto A', 'UND', 5, 'PEN', 10]])})
    assert imported.status_code == 200, imported.text
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'
    }).json()
    line = client.get(f"/api/audits/{audit['id']}/lines").json()[0]

    before_reconciliation = client.put(f"/api/audit-lines/{line['id']}/reconciliation", json={
        'reason': 'CRUCE DE STOCK', 'notes': 'Verificar movimiento entre ubicaciones'
    })
    assert before_reconciliation.status_code == 409
    assert client.put(f"/api/audit-lines/{line['id']}", json={
        'physical_qty': 4, 'reason': 'FALTANTE'
    }).status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/evaluation").status_code == 200
    complete_warehouse_evaluation(client, audit)
    assert client.post(f"/api/audits/{audit['id']}/reconcile").status_code == 200

    crossed = client.put(f"/api/audit-lines/{line['id']}/reconciliation", json={
        'reason': 'CRUCE DE STOCK', 'notes': 'Verificar movimiento entre ubicaciones',
        'physical_qty': 3, 'lot': 'LOTE-001'
    })
    assert crossed.status_code == 200, crossed.text
    assert crossed.json()['reason'] == 'CRUCE DE STOCK'
    assert crossed.json()['physical_qty'] == 3
    assert crossed.json()['lot'] == 'LOTE-001'
    assert crossed.json()['notes'] == 'Verificar movimiento entre ubicaciones'

    factory_failure = client.put(f"/api/audit-lines/{line['id']}/reconciliation", json={
        'reason': 'FALLA DE FABRICA', 'notes': 'Defecto reportado por el auditor'
    })
    assert factory_failure.status_code == 200, factory_failure.text
    assert factory_failure.json()['condition'] == 'FALLADO'
    assert factory_failure.json()['physical_qty'] == 3

    missing_decision = client.put(f"/api/audit-lines/{line['id']}/reconciliation", json={
        'reason': '', 'notes': ''
    })
    assert missing_decision.status_code == 400
    assert client.put(f"/api/audit-lines/{line['id']}", json={
        'physical_qty': 5, 'reason': ''
    }).status_code == 409
    history = client.get(f"/api/audits/{audit['id']}/history").json()
    assert sum(entry['action'] == 'CONCILIAR_LINEA' for entry in history) == 2
    assert client.post(f"/api/audits/{audit['id']}/prepare-close").status_code == 200


def test_dashboard_360_returns_inventory_and_differences_by_currency(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    imported = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['PEN-1', 'A', 'Producto PEN', 'UND', 5, 'PEN', 10],
                                ['USD-1', 'B', 'Producto USD', 'UND', 3, 'USD', 4],
                                ['EUR-1', 'C', 'Producto EUR pendiente', 'UND', 2, 'EUR', 7]])})
    assert imported.status_code == 200, imported.text
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'
    }).json()
    lines = client.get(f"/api/audits/{audit['id']}/lines").json()
    pen_line = next(line for line in lines if line['snapshot_currency'] == 'PEN')
    usd_line = next(line for line in lines if line['snapshot_currency'] == 'USD')
    assert client.put(f"/api/audit-lines/{pen_line['id']}", json={
        'physical_qty': 4, 'reason': 'FALTANTE'
    }).status_code == 200
    assert client.put(f"/api/audit-lines/{usd_line['id']}", json={
        'physical_qty': 3
    }).status_code == 200

    response = client.get('/api/dashboard/analysis', params={
        'warehouse_id': warehouse['id'], 'period': '2026-12'
    })
    assert response.status_code == 200, response.text
    rows = {row['currency']: row for row in response.json()['valuation_by_currency']}
    assert rows['PEN']['system_value'] == 50
    assert rows['PEN']['shortage_value'] == 10
    assert rows['USD']['system_value'] == 12
    assert rows['EUR']['system_value'] == 14
    assert rows['EUR']['counted_lines'] == 0


def test_audit_close_requires_complete_valuation_and_saves_it(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin',
        'audit_type': 'PARCIAL'
    }).json()
    base = client.post(f"/api/audits/{audit['id']}/import-base", files={
        'file': excel(['Codigo', 'Descripcion', 'Cantidad'], [['COST-1', 'Producto por valorizar', 2]])})
    assert base.status_code == 200, base.text
    line = client.get(f"/api/audits/{audit['id']}/lines").json()[0]
    assert line['snapshot_unit_cost'] is None
    assert client.put(f"/api/audit-lines/{line['id']}", json={'physical_qty': 2}).status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/evaluation").status_code == 200
    complete_warehouse_evaluation(client, audit)
    assert client.post(f"/api/audits/{audit['id']}/reconcile").status_code == 200
    prepared = client.post(f"/api/audits/{audit['id']}/prepare-close")
    assert prepared.status_code == 200
    assert prepared.json()['valuation']['complete'] is False
    assert client.post(f"/api/audits/{audit['id']}/close").status_code == 409

    costs = client.post(f"/api/audits/{audit['id']}/import-costs", files={
        'file': excel(['Codigo', 'Costo'], [['COST-1', 7]])})
    assert costs.status_code == 200, costs.text
    closed = client.post(f"/api/audits/{audit['id']}/close")
    assert closed.status_code == 200, closed.text
    assert closed.json()['valuation']['complete'] is True
    assert closed.json()['valuation']['by_currency'][0]['system_value'] == 14
    assert client.get(f"/api/audits/{audit['id']}/summary").json()['valuation'] == closed.json()['valuation']


def test_stock_import_rejects_inactive_warehouse(client):
    wh = client.post('/api/warehouses', json={'name': 'Anexo', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    assert client.patch(f"/api/warehouses/{wh['id']}/status").status_code == 200
    response = client.post(f"/api/stock-imports?warehouse_id={wh['id']}", files={
        'file': excel(headers, [['X-1', 'Prueba', 'Correcto', 'UND', 2, 'PEN', 3]])})
    assert response.status_code == 400


def test_stock_import_versions_and_current_base_are_scoped_to_location(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    subwarehouse = client.post('/api/subwarehouses', json={
        'warehouse_id': warehouse['id'], 'code': '', 'name': 'Sub A'
    }).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    first = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['A-1', 'A', 'Producto original', 'UND', 5, 'PEN', 10]])})
    second = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['A-1', 'A', 'Producto actualizado', 'UND', 8, 'PEN', 12],
                                ['B-1', 'B', 'Código nuevo', 'CAJ', 2, 'USD', 4]])})
    sub_import = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}&subwarehouse_id={subwarehouse['id']}", files={
        'file': excel(headers, [['SUB-1', 'S', 'Stock del subalmacén', 'UND', 3, 'PEN', 7]])})
    assert first.status_code == second.status_code == sub_import.status_code == 200

    current = client.get('/api/stock-imports/current', params={'warehouse_id': warehouse['id']})
    assert current.status_code == 200, current.text
    assert current.json()['version'] == 2
    assert [line['code'] for line in current.json()['lines']] == ['A-1', 'B-1']
    assert current.json()['lines'][0]['description'] == 'Producto actualizado'
    assert current.json()['lines'][1]['currency'] == 'USD'

    sub_current = client.get('/api/stock-imports/current', params={
        'warehouse_id': warehouse['id'], 'subwarehouse_id': subwarehouse['id']
    })
    assert sub_current.json()['version'] == 1
    assert [line['code'] for line in sub_current.json()['lines']] == ['SUB-1']

    old_lines = client.get(f"/api/stock-imports/{first.json()['import_id']}/lines")
    assert old_lines.json()[0]['description'] == 'Producto original'
    history = client.get('/api/stock-imports').json()
    assert len(history) == 3
    assert {row['version'] for row in history if row['warehouse_id'] == warehouse['id'] and row['subwarehouse_id'] is None} == {1, 2}


def test_stock_import_accepts_the_exact_master_headers(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['CODIGO', 'FAMILIA', 'DESCRIPCIÓN', 'U.M', 'CANTIDAD', 'MONEDA', 'COSTO']
    response = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['DM-001', 'ABARROTES', 'Arroz', 'KG', 12.5, 'PEN', 4.25]])})

    assert response.status_code == 200, response.text
    current = client.get('/api/stock-imports/current', params={'warehouse_id': warehouse['id']})
    assert current.status_code == 200, current.text
    assert current.json()['lines'] == [{
        'code': 'DM-001', 'family': 'ABARROTES', 'description': 'Arroz', 'unit': 'KG',
        'quantity': 12.5, 'currency': 'PEN', 'unit_cost': 4.25,
        'location': '', 'lot': '', 'total': 53.125
    }]


def test_stock_import_rejects_mixed_valid_and_invalid_rows_without_partial_version(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['CODIGO', 'FAMILIA', 'DESCRIPCIÓN', 'U.M.', 'CANTIDAD', 'MONEDA', 'COSTO']
    response = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['OK-1', 'A', 'Válido', 'UND', '1,5', 'PEN', '2,25'],
                                ['BAD-1', 'B', 'Inválido', 'UND', 'sin número', 'PEN', 3]])})

    assert response.status_code == 400
    assert 'Fila 3' in response.json()['detail']
    assert client.get('/api/stock-imports').json() == []
    assert client.get('/api/products').json() == []


def test_stock_import_preserves_negative_stock_balance_in_audit_snapshot(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['CODIGO', 'FAMILIA', 'DESCRIPCIÓN', 'U.M', 'CANTIDAD', 'MONEDA', 'COSTO']
    imported = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['NEG-1', 'A', 'Saldo negativo', 'UND', -3344.837, 'PEN', 3.8644]])})
    assert imported.status_code == 200, imported.text

    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'
    })
    assert audit.status_code == 201, audit.text
    lines = client.get(f"/api/audits/{audit.json()['id']}/lines").json()
    assert len(lines) == 1
    assert lines[0]['system_qty'] == -3344.837


def test_stock_import_preserves_negative_unit_cost_and_signed_valuation(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['CODIGO', 'FAMILIA', 'DESCRIPCIÓN', 'U.M', 'CANTIDAD', 'MONEDA', 'COSTO']
    response = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['NEG-COST', 'A', 'Costo negativo', 'UND', 3, 'PEN', -3.8644]])})

    assert response.status_code == 200, response.text
    assert client.get('/api/products').json()[0]['unit_cost'] == -3.8644
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'
    }).json()
    line = client.get(f"/api/audits/{audit['id']}/lines").json()[0]
    assert line['snapshot_unit_cost'] == -3.8644
    assert client.put(f"/api/audit-lines/{line['id']}", json={
        'physical_qty': 2, 'reason': 'FALTANTE'
    }).status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/evaluation").status_code == 200
    complete_warehouse_evaluation(client, audit)
    assert client.post(f"/api/audits/{audit['id']}/reconcile").status_code == 200
    prepared = client.post(f"/api/audits/{audit['id']}/prepare-close")
    assert prepared.status_code == 200, prepared.text
    valuation = prepared.json()['valuation']['by_currency'][0]
    assert valuation['system_value'] == -11.59
    assert valuation['physical_value'] == -7.73
    assert valuation['difference_value'] == 3.86
    assert valuation['shortage_value'] == -3.86


def test_subwarehouse_audit_does_not_use_parent_stock(client):
    wh = client.post('/api/warehouses', json={'name': 'Principal', 'code': ''}).json()
    sub = client.post('/api/subwarehouses', json={
        'warehouse_id': wh['id'], 'code': '', 'name': 'Sub A'}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    assert client.post(f"/api/stock-imports?warehouse_id={wh['id']}", files={
        'file': excel(headers, [['PARENT', 'F', 'Principal', 'UND', 7, 'PEN', 1]])}).status_code == 200
    assert client.post(f"/api/stock-imports?warehouse_id={wh['id']}&subwarehouse_id={sub['id']}", files={
        'file': excel(headers, [['SUB', 'F', 'Anexo', 'UND', 4, 'PEN', 1]])}).status_code == 200
    audit = client.post('/api/audits', json={'number': 'SUB-01', 'warehouse_id': wh['id'],
        'subwarehouse_id': sub['id'], 'period': '2026-12'}).json()
    lines = client.get(f"/api/audits/{audit['id']}/lines").json()
    assert len(lines) == 1
    assert lines[0]['snapshot_code'] == 'SUB'
