"""Pruebas de regresión de stock y auditorías con una base temporal aislada."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from datetime import datetime, timedelta, timezone
import json
import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from pydantic import SecretStr
from sqlalchemy import create_engine, select

_db_temp = tempfile.TemporaryDirectory(prefix="gi_isamisa_test_")
os.environ["DATABASE_URL"] = f"sqlite:///{_db_temp.name}/test.db"

from app.main import app, initialize_admin  # noqa: E402
from app import main as api_module  # noqa: E402
from app.database import Base, engine, SessionLocal  # noqa: E402
from app import models, plans  # noqa: E402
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


def test_management_dashboard_keeps_history_and_current_stock_separate(client):
    with SessionLocal() as db:
        first = models.Warehouse(code="A", name="Almacén A")
        second = models.Warehouse(code="B", name="Almacén B")
        product = models.Product(code="P-1", description="Producto 1", family="Familia", category="Accesorios")
        other = models.Product(code="P-2", description="Producto 2")
        db.add_all([first, second, product, other])
        db.flush()
        sub = models.Subwarehouse(code="A-1", name="Subalmacén A", warehouse_id=first.id)
        db.add(sub)
        db.flush()
        old = models.Audit(number="AUD-1", warehouse_id=first.id, subwarehouse_id=sub.id, period="2026-01",
                           status="CERRADO", responsible="Auditor A")
        latest = models.Audit(number="AUD-2", warehouse_id=first.id, subwarehouse_id=sub.id, period="2026-02",
                              status="CONCILIACION", responsible="Auditor A")
        another = models.Audit(number="AUD-3", warehouse_id=second.id, period="2026-02",
                               status="CERRADO", responsible="Auditor B")
        inactive_base = models.StockImport(warehouse_id=first.id, subwarehouse_id=sub.id, is_current=False)
        live_base = models.StockImport(warehouse_id=first.id, subwarehouse_id=sub.id, is_current=True)
        db.add_all([old, latest, another, inactive_base, live_base])
        db.flush()
        def line(audit, item, expected, actual, cost=10, currency="PEN"):
            return models.AuditLine(audit_id=audit.id, product_id=item.id, snapshot_code=item.code, snapshot_family=item.family,
                                    system_qty=expected, physical_qty=actual, snapshot_unit_cost=cost,
                                    snapshot_currency=currency)
        old_item = line(old, product, 10, 10)
        latest_item = line(latest, product, 10, 6)
        db.add_all([old_item, latest_item, line(latest, other, 9, None), line(another, product, 3, 3),
                    line(another, other, 2, 3, 5, "USD"),
                    models.StockLine(stock_import_id=inactive_base.id, code="P-1", description="Anterior", quantity=500, unit_cost=10),
                    models.StockLine(stock_import_id=live_base.id, code="P-1", description="Actual", quantity=20, unit_cost=10)])
        db.flush()
        db.add(models.AuditLog(audit_id=latest.id, audit_line_id=latest_item.id, action="REGISTRAR_CONTEO_INICIAL", details="10"))
        first_id, sub_id, latest_id = first.id, sub.id, latest.id
        db.commit()

    response = client.get("/api/dashboard/management")
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["current"]["planned"] == 4
    assert report["current"]["counted"] == 3
    assert report["current"]["eri"] == 33.33
    assert report["current"]["audited_skus"] == 2
    assert report["current"]["initial_eri"] is None
    assert report["stock"]["money"] == [{"currency": "PEN", "value": 200}]
    assert len(report["history"]) == 3
    pen, usd = report["current"]["money"]
    assert (pen["system"], pen["physical"], pen["shortage"], pen["surplus"], pen["absolute"], pen["net"]) == (130, 90, 40, 0, 40, -40)
    assert pen["coverage"] == 59.09
    assert (usd["shortage"], usd["surplus"], usd["absolute"], usd["net"]) == (0, 5, 5, 5)

    response = client.get("/api/dashboard/management", params={"warehouse_id": first_id, "subwarehouse_id": sub_id, "audit_id": latest_id, "sku": "p-1"})
    assert response.status_code == 200, response.text
    scoped = response.json()
    assert scoped["current"]["eri"] == 0
    assert scoped["current"]["initial_eri"] == 100
    assert scoped["previous"]["eri"] == 100
    assert scoped["current"]["counted"] == 1
    assert scoped["history"][0]["id"] == latest_id
    assert len(scoped["history"]) == 1
    assert not scoped["products"]


def test_dashboard_management_uses_dashboard_permission(client):
    assert TestClient(app).get("/api/dashboard/management").status_code == 401
    with SessionLocal() as db:
        db.add_all(models.User(username=role.upper(), display_name=role, role="OPERADOR",
                              password_hash=hash_password("Dashboard2026!"), active=True, must_change_password=False,
                              permissions_json=json.dumps([role])) for role in ["dashboard", "reports"])
        db.commit()
    for module, expected in [("dashboard", 200), ("reports", 403)]:
        with TestClient(app) as viewer:
            assert viewer.post("/api/auth/login", json={"username": module.upper(), "password": "Dashboard2026!"}).status_code == 200
            assert viewer.get("/api/dashboard/management").status_code == expected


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


def test_general_audit_skips_zero_stock_skus_and_counts_them_when_found(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    assert client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['A-1', 'F', 'Con stock', 'UND', 5, 'PEN', 10],
                                ['Z-0', 'F', 'Sin stock', 'UND', 0, 'PEN', 4],
                                ['N-1', 'F', 'Stock negativo', 'UND', -2, 'PEN', 3]])}).status_code == 200
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()

    lines = client.get(f"/api/audits/{audit['id']}/lines").json()
    assert sorted(line['snapshot_code'] for line in lines) == ['A-1', 'N-1']
    created = client.get(f"/api/audits/{audit['id']}/history").json()
    assert any('1 SKU con stock 0 omitidos' in event['details'] for event in created)

    # El SKU sin stock sigue en el maestro y se agrega al encontrarlo físicamente.
    zero = next(product for product in client.get('/api/products').json() if product['code'] == 'Z-0')
    added = client.post(f"/api/audits/{audit['id']}/lines", json={
        'product_id': zero['id'], 'physical_qty': 3, 'location_code': 'R-2', 'notes': 'Encontrado en pasillo'})
    assert added.status_code == 201, added.text
    assert added.json()['system_qty'] == 0
    assert added.json()['physical_qty'] == 3
    assert added.json()['difference'] == 3
    assert added.json()['reason'] == 'SOBRANTE'
    assert client.post(f"/api/audits/{audit['id']}/lines", json={'product_id': zero['id']}).status_code == 409
    history = client.get(f"/api/audits/{audit['id']}/history").json()
    assert any('Z-0 agregado a la auditoría sin stock en sistema; conteo físico 3' in event['details'] for event in history)


def test_general_audit_requires_skus_with_stock(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    assert client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['Z-0', 'F', 'Sin stock', 'UND', 0, 'PEN', 4]])}).status_code == 200
    response = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'})
    assert response.status_code == 409
    assert 'stock 0' in response.json()['detail']
    assert client.get('/api/audits').json() == []


def test_registered_product_can_include_its_physical_count(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'audit_type': 'SELECTIVA'}).json()
    line = client.post(f"/api/audits/{audit['id']}/products", json={
        'code': 'NUEVO-1', 'description': 'Producto nuevo', 'physical_qty': 4, 'lot': 'L-9'})
    assert line.status_code == 201, line.text
    assert line.json()['system_qty'] == 0
    assert line.json()['physical_qty'] == 4
    assert line.json()['lot'] == 'L-9'
    assert line.json()['reason'] == 'SOBRANTE'
    product = next(item for item in client.get('/api/products').json() if item['code'] == 'NUEVO-1')
    assert product['description'] == 'Producto nuevo'
    assert client.post(f"/api/audits/{audit['id']}/products", json={
        'code': 'NUEVO-2', 'description': 'Otro', 'physical_qty': -1}).status_code == 422


def test_count_evidence_requires_and_preserves_observation(client, monkeypatch, tmp_path):
    monkeypatch.setattr(api_module, "AUDIT_UPLOADS", tmp_path)
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'audit_type': 'SELECTIVA',
    }).json()
    line = client.post(f"/api/audits/{audit['id']}/products", json={'code': 'SKU-FOTO', 'description': 'Producto'}).json()
    params = {'audit_id': audit['id'], 'audit_line_id': line['id']}
    payload = {'file': ('conteo.jpg', b'bytes de prueba', 'image/jpeg')}
    rejected = client.post('/api/audit-evidence', params=params, files=payload, data={'observation': '  '})
    assert rejected.status_code == 422
    assert not list(tmp_path.iterdir())
    response = client.post('/api/audit-evidence', params=params, files=payload,
                           data={'observation': '  Se observó una caja abierta.  '})
    assert response.status_code == 201, response.text
    item = client.get('/api/audit-evidence').json()[0]
    assert item['audit_line_id'] == line['id']
    assert item['note'] == 'Se observó una caja abierta.'
    assert client.get(item['download_url']).content == b'bytes de prueba'


def test_catalog_photos_and_evidence_are_stored_and_managed_independently(client, monkeypatch, tmp_path):
    monkeypatch.setattr(api_module, 'AUDIT_UPLOADS', tmp_path)
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'audit_type': 'SELECTIVA',
    }).json()
    line = client.post(f"/api/audits/{audit['id']}/products", json={'code': 'SKU-CAT', 'description': 'Producto'}).json()
    params = {'audit_id': audit['id'], 'audit_line_id': line['id']}
    catalog_image = b'\xff\xd8\xffcontenido de catalogo\xff\xd9'
    catalog = {'catalog_photo': ('catalogo.jpg', catalog_image, 'image/jpeg')}
    first = client.post('/api/audit-evidence', params=params, files=catalog)
    assert first.status_code == 201, first.text
    assert first.json()['id'] is None
    assert client.get('/api/audit-evidence').json() == []
    first_photo = first.json()['catalog_photo_id']

    original = b'foto original de prueba'
    both = client.post('/api/audit-evidence', params=params,
                       files={**catalog, 'file': ('original.jpg', original, 'image/jpeg')},
                       data={'observation': 'Caja abierta'})
    assert both.status_code == 201, both.text
    second_photo = both.json()['catalog_photo_id']
    gallery_url = f"/api/products/{line['product_id']}/photos"
    gallery = client.get(gallery_url).json()
    assert gallery[0]['id'] == first_photo and gallery[0]['is_primary']
    assert client.get(gallery[0]['url']).content == catalog_image
    assert client.post(f'/api/product-photos/{second_photo}/primary').status_code == 204
    assert client.get(gallery_url).json()[0]['id'] == second_photo
    assert client.delete(f'/api/product-photos/{second_photo}').status_code == 204
    assert client.get(gallery_url).json()[0]['is_primary']
    evidence = client.get('/api/audit-evidence').json()
    assert len(evidence) == 1 and evidence[0]['note'] == 'Caja abierta'
    assert client.get(evidence[0]['download_url']).content == original

    master_upload = client.post(gallery_url, files={'file': ('referencia.jpg', catalog_image, 'image/jpeg')},
                                data={'observation': 'Vista frontal'})
    assert master_upload.status_code == 201, master_upload.text
    master_id = master_upload.json()['id']
    assert client.post(f'/api/product-photos/{master_id}/primary').status_code == 204
    with SessionLocal() as db:
        db.add(models.User(username='FOTOAUDIT', display_name='Auditor de prueba', role='USUARIO',
                          permissions_json='["audits"]', password_hash=hash_password('PruebaFoto2026'),
                          must_change_password=False))
        db.commit()
    with TestClient(app) as auditor:
        assert auditor.post('/api/auth/login', json={'username': 'FOTOAUDIT', 'password': 'PruebaFoto2026'}).status_code == 200
        visible = auditor.get(gallery_url).json()[0]
        assert visible['id'] == master_id and visible['note'] == 'Vista frontal'
        assert auditor.get(visible['url']).content == catalog_image
        assert auditor.post(gallery_url, files={'file': ('otra.jpg', catalog_image, 'image/jpeg')}).status_code == 403


def photo_files(root):
    return sorted(path.relative_to(root).as_posix() for path in root.rglob('*') if path.is_file())


def test_catalog_photos_live_on_disk_and_the_database_keeps_only_their_path(client, monkeypatch, tmp_path):
    from app.file_storage import LocalFileStorage
    storage = LocalFileStorage(tmp_path / 'photos')
    monkeypatch.setattr(api_module, 'PHOTO_STORAGE', storage)
    monkeypatch.setattr(api_module, 'AUDIT_UPLOADS', tmp_path)
    with SessionLocal() as db:
        product = models.Product(code='SKU-FOTO', description='Producto con foto')
        db.add(product)
        db.commit()
        product_id = product.id
    image = b'\xff\xd8\xff' + b'x' * 5000 + b'\xff\xd9'
    gallery_url = f'/api/products/{product_id}/photos'

    created = client.post(gallery_url, files={'file': ('foto.jpg', image, 'image/jpeg')})
    assert created.status_code == 201, created.text
    with SessionLocal() as db:
        row = db.execute(select(models.ProductPhoto.stored_path, models.ProductPhoto.image)).one()
    assert row.image == b'' and photo_files(storage.root) == [row.stored_path]
    assert (storage.root / row.stored_path).read_bytes() == image
    served = client.get(client.get(gallery_url).json()[0]['url'])
    assert served.content == image and served.headers['content-type'] == 'image/jpeg'
    assert 'max-age=3600' in served.headers['cache-control']

    # Una foto rechazada no deja archivo, y si la transacción falla después de guardarla, se borra.
    assert client.post(gallery_url, files={'file': ('foto.png', b'no es jpeg', 'image/png')}).status_code == 422
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'audit_type': 'SELECTIVA',
    }).json()
    line = client.post(f"/api/audits/{audit['id']}/products", json={'code': 'SKU-TOMA', 'description': 'x'}).json()
    rejected = client.post('/api/audit-evidence', params={'audit_id': audit['id'], 'audit_line_id': line['id']},
                           files={'catalog_photo': ('c.jpg', image, 'image/jpeg'), 'file': ('virus.exe', b'x', 'x')},
                           data={'observation': 'Caja abierta'})
    assert rejected.status_code == 400
    assert client.get(f"/api/products/{line['product_id']}/photos").json() == []
    assert photo_files(storage.root) == [row.stored_path]

    assert client.delete(f"/api/product-photos/{created.json()['id']}").status_code == 204
    assert client.get(gallery_url).json() == [] and photo_files(storage.root) == []


def test_legacy_catalog_photos_are_served_and_moved_out_of_the_database(client, monkeypatch, tmp_path, capsys):
    from app import migrate_product_photos
    from app.file_storage import LocalFileStorage
    storage = LocalFileStorage(tmp_path / 'photos')
    monkeypatch.setattr(api_module, 'PHOTO_STORAGE', storage)
    monkeypatch.setattr(migrate_product_photos, 'product_photo_storage', lambda: storage)
    legacy = [b'\xff\xd8\xff' + bytes([n]) * 300 + b'\xff\xd9' for n in range(3)]
    with SessionLocal() as db:
        product = models.Product(code='SKU-OLD', description='Producto antiguo')
        db.add(product)
        db.flush()
        photos = [models.ProductPhoto(product_id=product.id, image=blob, is_primary=n == 0) for n, blob in enumerate(legacy)]
        db.add_all(photos + [models.ProductPhoto(product_id=product.id, image=b'')])
        db.commit()
        ids = [photo.id for photo in photos]
    assert [client.get(f'/api/product-photos/{pid}/file').content for pid in ids] == legacy

    assert migrate_product_photos.main([]) == 0  # solo informa
    assert 'Pendientes en la base: 4' in capsys.readouterr().out and photo_files(storage.root) == []

    assert migrate_product_photos.main(['--apply']) == 1  # la fila vacía se informa y se deja igual
    with SessionLocal() as db:
        rows = db.execute(select(models.ProductPhoto.id, models.ProductPhoto.stored_path, models.ProductPhoto.image)
                          .where(models.ProductPhoto.id.in_(ids)).order_by(models.ProductPhoto.id)).all()
    assert all(row.image == b'' for row in rows)
    assert photo_files(storage.root) == sorted(row.stored_path for row in rows)
    assert [client.get(f'/api/product-photos/{pid}/file').content for pid in ids] == legacy

    assert migrate_product_photos.main(['--apply']) == 1  # repetirlo no duplica archivos
    assert len(photo_files(storage.root)) == 3


def test_catalog_photo_paths_cannot_leave_the_photo_folder(client, monkeypatch, tmp_path):
    from app.file_storage import LocalFileStorage
    (tmp_path / 'secreto.jpg').write_bytes(b'no')
    monkeypatch.setattr(api_module, 'PHOTO_STORAGE', LocalFileStorage(tmp_path / 'photos'))
    with SessionLocal() as db:
        product = models.Product(code='SKU-X', description='x')
        db.add(product)
        db.flush()
        photo = models.ProductPhoto(product_id=product.id, stored_path='../secreto.jpg')
        db.add(photo)
        db.commit()
        photo_id = photo.id
    assert client.get(f'/api/product-photos/{photo_id}/file').status_code == 404
    assert client.delete(f'/api/product-photos/{photo_id}').status_code == 204
    assert (tmp_path / 'secreto.jpg').exists()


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


def test_login_records_last_access_and_sessions_can_be_closed(client):
    me = client.get("/api/auth/me").json()
    assert me["last_login_at"] is not None and me["created_at"] is not None

    with TestClient(app) as phone:
        assert phone.post("/api/auth/login", json={"username": "TESTADMIN", "password": "TestAdmin2026"},
                          headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome/131.0 Mobile"}).status_code == 200
        sessions = client.get("/api/auth/sessions").json()
        assert len(sessions) == 2
        current = [item for item in sessions if item["current"]]
        other = [item for item in sessions if not item["current"]]
        assert len(current) == 1 and len(other) == 1
        assert "Android" in other[0]["user_agent"]

        assert client.delete(f"/api/auth/sessions/{current[0]['id']}").status_code == 409
        assert client.delete(f"/api/auth/sessions/{other[0]['id']}").status_code == 204
        assert phone.get("/api/auth/me").status_code == 401
        assert client.delete(f"/api/auth/sessions/{other[0]['id']}").status_code == 404

        assert phone.post("/api/auth/login", json={"username": "TESTADMIN", "password": "TestAdmin2026"}).status_code == 200
        closed = client.post("/api/auth/sessions/close-others")
        assert closed.status_code == 200 and closed.json() == {"closed": 1}
        assert phone.get("/api/auth/me").status_code == 401
        assert client.get("/api/auth/me").status_code == 200
        assert [item["current"] for item in client.get("/api/auth/sessions").json()] == [True]


def _move_session(**fields):
    with SessionLocal() as db:
        session = db.scalars(select(models.UserSession)).one()
        for name, value in fields.items():
            setattr(session, name, value)
        db.commit()


def _session_expiry():
    with SessionLocal() as db:
        return api_module.as_utc(db.scalars(select(models.UserSession)).one().expires_at)


def test_sessions_close_after_idle_minutes_and_activity_renews_them():
    with TestClient(app) as browser:
        login = browser.post("/api/auth/login", json={"username": "TESTADMIN", "password": "TestAdmin2026"})
        assert login.status_code == 200
        assert login.json()["session_idle_minutes"] == 10
        cookie = login.headers["set-cookie"].lower()
        assert "max-age" not in cookie and "expires" not in cookie  # el navegador la descarta al cerrarse
        now = datetime.now(timezone.utc)
        assert timedelta(minutes=9) < _session_expiry() - now <= timedelta(minutes=10, seconds=5)

        # Con actividad, el vencimiento se corre a 10 minutos desde la última solicitud.
        _move_session(expires_at=now + timedelta(minutes=4))
        assert browser.post("/api/auth/keepalive").status_code == 204
        assert _session_expiry() - datetime.now(timezone.utc) > timedelta(minutes=9)

        # Nunca supera las 8 horas desde el ingreso.
        _move_session(created_at=now - timedelta(hours=8) + timedelta(minutes=3), expires_at=now + timedelta(minutes=1))
        assert browser.get("/api/auth/me").json()["session_idle_minutes"] == 10
        assert _session_expiry() <= now + timedelta(minutes=3, seconds=5)

        # Sin actividad durante el plazo, la sesión deja de valer.
        _move_session(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        assert browser.get("/api/auth/me").status_code == 401
        assert browser.post("/api/auth/keepalive").status_code == 401


def test_keepalive_is_allowed_before_the_forced_password_change(client):
    created = client.post("/api/users", json={
        "username": "nuevo.ingreso", "display_name": "Nuevo Ingreso", "role": "USUARIO",
        "password": "Temporal2026", "permissions": ["audits"],
    })
    assert created.status_code == 201, created.text
    with TestClient(app) as newcomer:
        assert newcomer.post("/api/auth/login", json={"username": "NUEVO.INGRESO", "password": "Temporal2026"}).status_code == 200
        assert newcomer.post("/api/auth/keepalive").status_code == 204
        assert newcomer.get("/api/audits").status_code == 403


def test_sessions_from_the_previous_eight_hour_rule_are_limited_on_startup():
    with SessionLocal() as db:
        user = db.scalars(select(models.User)).one()
        db.add(models.UserSession(user_id=user.id, token_hash="x" * 64,
                                  expires_at=datetime.now(timezone.utc) + timedelta(hours=7)))
        db.commit()
    api_module.limit_open_sessions_to_idle_window()
    assert _session_expiry() - datetime.now(timezone.utc) <= timedelta(minutes=10, seconds=5)


def test_users_update_their_own_profile(client):
    updated = client.put("/api/auth/profile", json={"display_name": "  Ana Torres  ", "job_title": " Jefa de almacén "})
    assert updated.status_code == 200, updated.text
    assert updated.json()["display_name"] == "Ana Torres"
    assert updated.json()["job_title"] == "Jefa de almacén"
    assert updated.json()["role"] == "ADMIN"
    assert client.get("/api/auth/me").json()["display_name"] == "Ana Torres"
    assert client.put("/api/auth/profile", json={"display_name": "   ", "job_title": ""}).status_code == 422
    assert client.put("/api/auth/profile", json={"display_name": "", "job_title": ""}).status_code == 422
    assert client.get("/api/auth/unknown").status_code == 404


def test_admin_sees_open_sessions_and_can_close_them(client):
    created = client.post("/api/users", json={
        "username": "conteo", "display_name": "Operador Conteo", "role": "USUARIO",
        "password": "Temporal2026", "permissions": ["audits"],
    })
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]
    with TestClient(app) as operator:
        assert operator.post("/api/auth/login", json={"username": "CONTEO", "password": "Temporal2026"}).status_code == 200
        assert operator.post("/api/auth/password", json={"new_password": "NuevaClave2026"}).status_code == 200
        listed = {user["username"]: user for user in client.get("/api/users").json()}
        assert listed["CONTEO"]["active_sessions"] == 1
        assert listed["CONTEO"]["last_login_at"] is not None
        assert listed["TESTADMIN"]["active_sessions"] == 1

        assert operator.post(f"/api/users/{user_id}/sessions/close").status_code == 403
        assert operator.put("/api/auth/profile", json={"display_name": "Operador", "job_title": ""}).status_code == 200
        admin_id = listed["TESTADMIN"]["id"]
        assert client.post(f"/api/users/{admin_id}/sessions/close").status_code == 409
        assert client.post("/api/users/99999/sessions/close").status_code == 404
        closed = client.post(f"/api/users/{user_id}/sessions/close")
        assert closed.status_code == 200 and closed.json() == {"closed": 1}
        assert operator.get("/api/auth/me").status_code == 401
        assert {user["username"]: user for user in client.get("/api/users").json()}["CONTEO"]["active_sessions"] == 0


def test_account_activity_columns_migrate_existing_databases(monkeypatch, tmp_path):
    legacy_engine = create_engine(f"sqlite:///{tmp_path / 'legacy-activity.db'}")
    try:
        with legacy_engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, active BOOLEAN NOT NULL)")
            conn.exec_driver_sql("CREATE TABLE user_sessions (id INTEGER PRIMARY KEY, user_id INTEGER)")
            conn.exec_driver_sql("INSERT INTO users (id, active) VALUES (1, 1)")
            conn.exec_driver_sql("INSERT INTO user_sessions (id, user_id) VALUES (5, 1)")
        monkeypatch.setattr(api_module, "engine", legacy_engine)
        api_module.ensure_account_activity_columns()
        api_module.ensure_account_activity_columns()
        with legacy_engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT id, last_login_at FROM users").all() == [(1, None)]
            assert conn.exec_driver_sql("SELECT id, user_agent FROM user_sessions").all() == [(5, "")]
    finally:
        legacy_engine.dispose()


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
    assert client.post(f"/api/audits/{audit['id']}/prepare-close").status_code == 409
    transition = client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': []})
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
        'CONCILIACION_COMPLETADA', 'CIERRE'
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
    assert completed.json()['status'] == 'CONCILIACION'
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
    assert client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': []}).json()['status'] == 'CONCILIACION'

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
    assert client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': []}).json()['status'] == 'CONCILIACION'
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
    assert current.json()['lines'][0]['description'] == 'Producto original'  # la descripción del sistema se conserva
    assert current.json()['lines'][0]['unit_cost'] == 12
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


def test_stock_preview_is_read_only_and_confirms_the_reviewed_version(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    params = {'warehouse_id': warehouse['id']}
    headers = ['Código', 'Familia', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo', 'Lote']
    rows = [['SKU-1', 'A', 'Arroz', 'KG', 4, 'PEN', 2, 'L1'], ['SKU-1', 'A', 'Arroz', 'KG', 2, 'PEN', 2, 'L2']]
    bad = client.post('/api/stock-imports/preview', params=params, files={
        'file': excel(headers, rows + [['SKU-2', 'A', 'Azúcar', 'KG', 'inválido', 'PEN', 1, 'L3']])})
    assert bad.status_code == 200, bad.text
    assert bad.json()['error_count'] == 1
    assert 'Fila 4' in bad.json()['errors'][0]
    preview = client.post('/api/stock-imports/preview', params=params, files={'file': excel(headers, rows)}).json()
    assert preview['error_count'] == 0
    assert (preview['skus'], preview['lines'], preview['next_version']) == (1, 2, 1)
    assert preview['current_base'] is None
    assert client.get('/api/stock-imports').json() == []
    assert client.get('/api/products').json() == []

    confirmed_params = {**params, 'expected_current_id': 0, 'expected_version': 1}
    confirmed = client.post('/api/stock-imports', params=confirmed_params, files={'file': excel(headers, rows)})
    assert confirmed.status_code == 200, confirmed.text
    stale = client.post('/api/stock-imports', params=confirmed_params, files={'file': excel(headers, rows)})
    assert stale.status_code == 409
    assert len(client.get('/api/stock-imports').json()) == 1


def test_stock_line_changes_preserve_products_and_existing_audit_snapshots(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    headers = ['Código', 'Familia', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo', 'Lote']
    rows = [['SKU-1', 'A', 'Arroz', 'KG', 4, 'PEN', 2, 'L1'], ['SKU-1', 'A', 'Arroz', 'KG', 2, 'PEN', 2, 'L2']]
    created = client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(headers, rows)})
    assert created.status_code == 200, created.text
    base_id = created.json()['import_id']
    url = f'/api/stock-imports/{base_id}'
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12'})
    assert audit.status_code == 201, audit.text
    audit_lines = f"/api/audits/{audit.json()['id']}/lines"

    line_id = client.get(url).json()['lines'][0]['id']
    assert client.delete(f'{url}/lines/{line_id}').status_code == 204
    assert len(client.get(url).json()['lines']) == 1
    product = client.get('/api/products').json()[0]
    line = {'product_id': product['id'], 'unit': 'KG', 'quantity': 7, 'unit_cost': 3, 'currency': 'USD', 'lot': 'L1'}
    added = client.post(f'{url}/lines', json=line)
    assert added.status_code == 201, added.text
    assert client.post(f'{url}/lines', json=line).status_code == 409
    removed = client.delete(f"{url}/lines/{added.json()['id']}/sku")
    assert removed.json() == {'deleted': 2}
    assert client.get(url).json()['lines'] == []
    assert client.get('/api/products').json()[0]['id'] == product['id']
    assert client.get(audit_lines).json()[0]['system_qty'] == 6


def test_register_product_from_an_open_count_creates_master_and_pending_line(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'audit_type': 'SELECTIVA',
    })
    assert audit.status_code == 201, audit.text
    audit_id = audit.json()['id']
    products_url = f'/api/audits/{audit_id}/products'
    item = {'code': ' NUEVO-01 ', 'description': ' Artículo hallado ', 'unit': 'UND', 'currency': 'PEN'}
    created = client.post(products_url, json=item)
    assert created.status_code == 201, created.text
    line = created.json()
    assert (line['snapshot_code'], line['system_qty'], line['physical_qty'], line['snapshot_unit_cost']) == ('NUEVO-01', 0, None, None)
    assert client.get('/api/products').json()[0]['id'] == line['product_id']
    assert client.get(f'/api/audits/{audit_id}/summary').json()['pending'] == 1
    assert client.get(f'/api/audits/{audit_id}/history').json()[0]['actor'] == 'TESTADMIN'
    assert client.post(products_url, json={**item, 'code': 'nuevo-01'}).status_code == 409
    closed_count = client.post(f'/api/audits/{audit_id}/complete-count', json={
        'lines': [{'line_id': line['id'], 'physical_qty': 3}],
    })
    assert closed_count.status_code == 200, closed_count.text
    assert closed_count.json()['complete'] is True
    assert client.post(products_url, json={**item, 'code': 'NUEVO-02'}).status_code == 409
    assert len(client.get('/api/products').json()) == 1


def test_stock_overview_bulk_deletion_and_explicit_reactivation(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    sub = client.post('/api/subwarehouses', json={'warehouse_id': warehouse['id'], 'name': 'Este'}).json()
    headers = ['Código', 'Familia', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo']
    params = {'warehouse_id': warehouse['id']}
    sub_params = {**params, 'subwarehouse_id': sub['id']}

    def upload(location, quantity):
        response = client.post('/api/stock-imports', params=location, files={
            'file': excel(headers, [['SKU-1', 'A', 'Arroz', 'KG', quantity, 'PEN', 2]])})
        assert response.status_code == 200, response.text
        return response.json()['import_id']

    old_id, current_id, sub_id = upload(params, 1), upload(params, 2), upload(sub_params, 3)
    product_id = client.get('/api/products').json()[0]['id']
    assert client.patch(f'/api/products/{product_id}/status?active=0').status_code == 200
    overview = '/api/stock-imports/overview'
    assert client.get(overview).json()['summary'] == {'bases': 3, 'current': 2, 'historical': 1, 'skus': 1, 'inactive': 1}
    assert client.get(overview, params=sub_params).json()['summary'] == {'bases': 1, 'current': 1, 'historical': 0, 'skus': 1, 'inactive': 1}

    target = '/api/stock-imports/delete'
    assert client.post(target, json={'ids': [current_id, 99999]}).status_code == 404
    assert client.post(target, json={'ids': [current_id], 'current_ids': []}).status_code == 409
    removed = client.post(target, json={'ids': [current_id, sub_id], 'current_ids': [current_id, sub_id]})
    assert removed.status_code == 200, removed.text
    assert removed.json() == {'deleted': 2}
    assert client.post(target, json={'ids': [current_id, sub_id]}).json() == {'deleted': 0}
    assert not client.get('/api/stock-imports/current', params=params).json()['exists']
    assert not client.get('/api/stock-imports/current', params=sub_params).json()['exists']
    assert client.post('/api/audits', json={**params, 'period': '2026-12'}).status_code == 409
    deleted = client.get(f'/api/stock-imports/{current_id}').json()
    assert deleted['base']['status'] == 'deleted'
    assert deleted['base']['deleted_by'] == 'TESTADMIN'
    assert deleted['base']['deleted_at']
    assert deleted['lines'][0]['quantity'] == 2
    assert client.post(f'/api/stock-imports/{current_id}/activate').status_code == 409
    assert client.post(f'/api/stock-imports/{old_id}/activate').status_code == 200
    assert client.get('/api/stock-imports/current', params=params).json()['id'] == old_id
    assert not client.get('/api/stock-imports/current', params=sub_params).json()['exists']
    latest_id = upload(params, 4)
    assert client.get(f'/api/stock-imports/{latest_id}').json()['base']['version'] == 3


def test_stock_import_accepts_linea_header(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    headers = ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo']
    response = client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={
        'file': excel(headers, [['SKU-1', 'Abarrotes', 'Arroz', 'KG', 1, 'PEN', 2]])})
    assert response.status_code == 200, response.text
    detail = client.get(f"/api/stock-imports/{response.json()['import_id']}").json()
    assert detail['lines'][0]['family'] == 'Abarrotes'

    missing = client.post('/api/stock-imports/preview', params={'warehouse_id': warehouse['id']}, files={
        'file': excel(['Código', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo'], [['SKU-2', 'Azúcar', 'KG', 1, 'PEN', 2]])})
    assert 'Línea' in missing.text


def test_stock_overview_hides_inactive_locations(client):
    central = client.post('/api/warehouses', json={'name': 'Central'}).json()
    sub = client.post('/api/subwarehouses', json={'warehouse_id': central['id'], 'name': 'Este'}).json()
    other = client.post('/api/warehouses', json={'name': 'Otro'}).json()
    headers = ['Código', 'Familia', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo']
    for location in ({'warehouse_id': central['id']}, {'warehouse_id': central['id'], 'subwarehouse_id': sub['id']},
                     {'warehouse_id': other['id']}):
        response = client.post('/api/stock-imports', params=location, files={
            'file': excel(headers, [['SKU-1', 'A', 'Arroz', 'KG', 1, 'PEN', 2]])})
        assert response.status_code == 200, response.text
    overview = '/api/stock-imports/overview'
    locations = lambda data: {(base['warehouse_id'], base['subwarehouse_id']) for base in data['bases']}

    assert client.patch(f"/api/subwarehouses/{sub['id']}/status").status_code == 200
    data = client.get(overview).json()
    assert locations(data) == {(central['id'], None), (other['id'], None)}
    assert data['summary']['current'] == 2

    assert client.patch(f"/api/warehouses/{other['id']}/status").status_code == 200
    assert locations(client.get(overview).json()) == {(central['id'], None)}
    assert len(client.get(overview, params={'include_inactive': True}).json()['bases']) == 3

    assert client.patch(f"/api/warehouses/{other['id']}/status").status_code == 200
    assert locations(client.get(overview).json()) == {(central['id'], None), (other['id'], None)}


def test_warehouse_stock_summary_deduplicates_skus_and_keeps_currencies_and_locations(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    other = client.post('/api/warehouses', json={'name': 'Independiente'}).json()
    sub = client.post('/api/subwarehouses', json={'warehouse_id': warehouse['id'], 'name': 'Este'}).json()
    empty = client.post('/api/subwarehouses', json={'warehouse_id': warehouse['id'], 'name': 'Oeste'}).json()
    headers = ['Código', 'Familia', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo', 'Lote']

    def upload(rows, sub_id=None):
        params = {'warehouse_id': warehouse['id']}
        if sub_id is not None:
            params['subwarehouse_id'] = sub_id
        response = client.post('/api/stock-imports', params=params, files={'file': excel(headers, rows)})
        assert response.status_code == 200, response.text
        return response.json()['import_id']

    upload([['ANTIGUO', 'A', 'Base anterior', 'UND', 100, 'EUR', 10, '']])
    primary_id = upload([['SKU-1', 'A', 'Arroz', 'KG', 4, 'PEN', 3, 'L1'],
                         ['SKU-1', 'A', 'Arroz', 'KG', 2, 'PEN', 3, 'L2'],
                         ['SKU-2', 'A', 'Azúcar', 'KG', 0, 'USD', 10, '']])
    sub_id = upload([['SKU-1', 'A', 'Arroz', 'KG', -1, 'PEN', 3, ''],
                     ['SKU-3', 'A', 'Avena', 'KG', 2, 'USD', 5, '']], sub['id'])
    archive_id = upload([['RETIRADO', 'A', 'Otra base', 'UND', 100, 'EUR', 10, '']], empty['id'])
    assert client.post('/api/stock-imports/delete', json={'ids': [archive_id]}).status_code == 200

    summary = client.get('/api/warehouses/stock-summary')
    assert summary.status_code == 200, summary.text
    groups = {group['warehouse_id']: group for group in summary.json()}
    central = groups[warehouse['id']]
    assert central['total_locations'] == 3
    assert central['skus'] == 3
    assert central['valuation'] == {'PEN': 15, 'USD': 10}
    assert groups[other['id']]['locations'] == []
    assert groups[other['id']]['total_locations'] == 1
    locations = {row['subwarehouse_id']: row for row in central['locations']}
    assert set(locations) == {None, sub['id']}
    assert (locations[None]['base_id'], locations[None]['version'], locations[None]['skus']) == (primary_id, 2, 2)
    assert locations[None]['valuation'] == {'PEN': 18, 'USD': 0}
    assert locations[sub['id']]['valuation'] == {'PEN': -3, 'USD': 10}

    with SessionLocal() as db:
        db.add(models.User(username='ALMACENERO', display_name='Almacenero', role='USUARIO',
                           permissions_json='["warehouses"]', password_hash=hash_password('Almacenero2026'),
                           must_change_password=False))
        db.commit()
    with TestClient(app) as warehouse_client:
        assert warehouse_client.post('/api/auth/login', json={
            'username': 'ALMACENERO', 'password': 'Almacenero2026'}).status_code == 200
        assert warehouse_client.get('/api/warehouses/stock-summary').status_code == 200
        detail_url = f"/api/warehouses/{warehouse['id']}/stock"
        detail = warehouse_client.get(detail_url, params={'subwarehouse_id': sub['id']})
        assert detail.status_code == 200, detail.text
        assert detail.json()['base']['id'] == sub_id
        assert all(line['id'] for line in detail.json()['lines'])
        assert warehouse_client.get(detail_url, params={'subwarehouse_id': empty['id']}).status_code == 404
        assert warehouse_client.get(f"/api/warehouses/{other['id']}/stock", params={'subwarehouse_id': sub['id']}).status_code == 400
        assert warehouse_client.get(f'/api/stock-imports/{sub_id}').status_code == 403


def test_legacy_stock_location_retains_versions_without_reactivating_on_deletion(client):
    warehouse_id = client.post('/api/warehouses', json={'name': 'Central'}).json()['id']
    with SessionLocal() as db:
        old = models.StockImport(warehouse_id=warehouse_id, import_name='Anterior')
        latest = models.StockImport(warehouse_id=warehouse_id, import_name='Vigente')
        db.add_all([old, latest])
        db.commit()
        old_id, latest_id = old.id, latest.id

    current_url = '/api/stock-imports/current'
    assert client.get(current_url, params={'warehouse_id': warehouse_id}).json()['id'] == latest_id
    assert client.post('/api/stock-imports/delete', json={'ids': [latest_id]}).status_code == 200
    assert not client.get(current_url, params={'warehouse_id': warehouse_id}).json()['exists']
    earlier = client.get(f'/api/stock-imports/{old_id}').json()['base']
    assert (earlier['status'], earlier['version']) == ('historical', 1)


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
    assert client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': []}).json()['status'] == 'CONCILIACION'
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


def test_audit_dashboard_names_subwarehouses_with_counted_lines(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    sub = client.post('/api/subwarehouses', json={'warehouse_id': warehouse['id'], 'name': 'Anexo Norte'}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    imported = client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}&subwarehouse_id={sub['id']}", files={
        'file': excel(headers, [['SUB-1', 'A', 'Producto anexo', 'UND', 4, 'PEN', 2]])})
    assert imported.status_code == 200, imported.text
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'subwarehouse_id': sub['id'], 'period': '2026-12'
    }).json()
    line = client.get(f"/api/audits/{audit['id']}/lines").json()[0]
    assert client.put(f"/api/audit-lines/{line['id']}", json={'physical_qty': 4}).status_code == 200

    response = client.get('/api/audits/dashboard', params={'warehouse_id': warehouse['id']})

    assert response.status_code == 200, response.text
    assert response.json()['by_subwarehouse'] == [{
        'subwarehouse_id': sub['id'], 'subwarehouse_name': 'Anexo Norte', 'counted': 1, 'exact': 1, 'eri': 100,
    }]


def test_findings_and_action_plans_reject_invalid_data(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    finding = {'warehouse_id': warehouse['id'], 'title': 'Productos sin rotular', 'severity': 'ALTA'}
    assert client.post('/api/audit-findings', json={'warehouse_id': warehouse['id']}).status_code == 422
    assert client.post('/api/audit-findings', json={**finding, 'title': '   '}).status_code == 422
    assert client.post('/api/audit-findings', json={**finding, 'audit_id': 999}).status_code == 404
    assert client.post('/api/audit-findings', json={**finding, 'evaluation_id': 999}).status_code == 404
    created = client.post('/api/audit-findings', json=finding)
    assert created.status_code == 201, created.text
    assert created.json()['status'] == 'ABIERTO'
    finding_url = f"/api/audit-findings/{created.json()['id']}"

    assert client.patch(finding_url, json={'title': ''}).status_code == 422
    assert client.patch(finding_url, json={'status': 'CERRADO', 'title': None}).status_code == 200
    saved = client.get('/api/audit-findings').json()[0]
    assert (saved['title'], saved['severity'], saved['status']) == ('Productos sin rotular', 'ALTA', 'CERRADO')

    assert client.post('/api/audit-action-plans', json={'finding_id': 999, 'action': 'Rotular'}).status_code == 404
    assert client.post('/api/audit-action-plans', json={'finding_id': created.json()['id']}).status_code == 422
    plan = client.post('/api/audit-action-plans', json={'finding_id': created.json()['id'], 'action': 'Rotular el pasillo 3'})
    assert plan.status_code == 201, plan.text
    plan_url = f"/api/audit-action-plans/{plan.json()['id']}"
    assert client.patch(plan_url, json={'progress': 150}).status_code == 422
    assert client.patch(plan_url, json={'progress': 'mucho'}).status_code == 422
    assert client.patch(plan_url, json={'progress': 60, 'status': 'EN_CURSO'}).status_code == 200
    saved_plan = client.get('/api/audit-action-plans').json()[0]
    assert (saved_plan['action'], saved_plan['progress'], saved_plan['status']) == ('Rotular el pasillo 3', 60, 'EN_CURSO')


def test_audit_history_records_the_signed_in_user_at_every_stage(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    assert client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [['A-1', 'A', 'Producto A', 'UND', 5, 'PEN', 10],
                                ['B-1', 'B', 'Producto B', 'UND', 2, 'PEN', 3]])}).status_code == 200
    audit = client.post('/api/audits', json={
        'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Responsable asignado'
    }).json()
    lines = {line['snapshot_code']: line for line in client.get(f"/api/audits/{audit['id']}/lines").json()}
    assert client.put(f"/api/audit-lines/{lines['A-1']['id']}", json={'physical_qty': 4}).status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/complete-count", json={
        'lines': [{'line_id': lines['B-1']['id'], 'physical_qty': 2}]}).json()['complete'] is True
    assert client.put(f"/api/audit-lines/{lines['A-1']['id']}/reconciliation", json={
        'reason': 'ERROR DE REGISTRO'}).status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/prepare-close").status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/close").status_code == 200

    history = client.get(f"/api/audits/{audit['id']}/history").json()
    assert {entry['action'] for entry in history} == {
        'CREAR_AUDITORIA', 'ACTUALIZAR_CONTEO', 'REGISTRAR_CONTEO_INICIAL', 'GUARDAR_CONTEO',
        'CONTEO_COMPLETADO', 'CONCILIAR_LINEA',
        'CONCILIACION_COMPLETADA', 'CIERRE',
    }
    assert {entry['actor'] for entry in history} == {'TESTADMIN'}
    assert client.get('/api/audits').json()[0]['responsible'] == 'Responsable asignado'


def _audit_with_stock(client, code='A-1'):
    warehouse = client.post('/api/warehouses', json={'name': f'Almacén {code}', 'code': ''}).json()
    headers = ['Codigo', 'Familia', 'Descripcion', 'Unidad', 'Cantidad', 'Moneda', 'Costo']
    assert client.post(f"/api/stock-imports?warehouse_id={warehouse['id']}", files={
        'file': excel(headers, [[code, 'A', 'Producto A', 'UND', 5, 'PEN', 10]])}).status_code == 200
    created = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'})
    assert created.status_code == 201, created.text
    return warehouse, created.json()


def _close_audit(client, audit):
    line = client.get(f"/api/audits/{audit['id']}/lines").json()[0]
    assert client.post(f"/api/audits/{audit['id']}/complete-count", json={
        'lines': [{'line_id': line['id'], 'physical_qty': line['system_qty']}]}).json()['complete'] is True
    assert client.post(f"/api/audits/{audit['id']}/prepare-close").status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/close").status_code == 200


def test_audit_created_by_mistake_is_annulled_and_frees_its_location(client):
    warehouse, audit = _audit_with_stock(client)
    line = client.get(f"/api/audits/{audit['id']}/lines").json()[0]
    assert client.put(f"/api/audit-lines/{line['id']}", json={'physical_qty': 4}).status_code == 200
    assert client.get('/api/dashboard').json()['audits'] == 1

    assert client.post(f"/api/audits/{audit['id']}/cancel", json={'reason': '   '}).status_code == 422
    assert client.post(f"/api/audits/{audit['id']}/cancel", json={'reason': 'error'}).status_code == 422
    cancelled = client.post(f"/api/audits/{audit['id']}/cancel", json={'reason': '  Creada  con el almacén equivocado '})
    assert cancelled.status_code == 200, cancelled.text
    body = cancelled.json()
    assert body['status'] == 'ANULADO'
    assert body['cancel_reason'] == 'Creada con el almacén equivocado'
    assert body['cancelled_by'] == 'Test Admin'
    assert body['cancelled_at'].endswith('+00:00') and body['created_at'].endswith('+00:00')
    assert client.post(f"/api/audits/{audit['id']}/cancel", json={'reason': 'Creada con el almacén equivocado'}).status_code == 409
    assert client.post('/api/audits/999999/cancel', json={'reason': 'Creada con el almacén equivocado'}).status_code == 404

    # Queda en solo lectura.
    assert client.put(f"/api/audit-lines/{line['id']}", json={'physical_qty': 5}).status_code == 409
    assert client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': []}).status_code == 409
    assert client.post('/api/audit-findings', json={
        'warehouse_id': warehouse['id'], 'audit_id': audit['id'], 'period': '2026-12', 'title': 'Hallazgo',
    }).status_code == 409
    history = client.get(f"/api/audits/{audit['id']}/history").json()
    assert history[0]['action'] == 'ANULAR_AUDITORIA' and history[0]['actor'] == 'TESTADMIN'
    assert history[0]['created_at'].endswith('+00:00')
    assert 'etapa conteo' in history[0]['details'] and 'almacén equivocado' in history[0]['details']

    # Se conserva en el listado, pero no en indicadores.
    assert [item['status'] for item in client.get('/api/audits').json()] == ['ANULADO']
    assert client.get('/api/dashboard').json()['audits'] == 0
    management = client.get('/api/dashboard/management')
    assert management.status_code == 200 and audit['number'] not in management.text
    assert audit['number'] not in client.get('/api/audits/dashboard').text

    # La ubicación queda libre para crear la toma correcta.
    again = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'})
    assert again.status_code == 201, again.text
    assert again.json()['number'] != audit['number']


def test_only_admins_annul_closed_audits(client):
    _, open_audit = _audit_with_stock(client, 'A-1')
    _, closed_audit = _audit_with_stock(client, 'B-1')
    _close_audit(client, closed_audit)
    created = client.post('/api/users', json={
        'username': 'auditor', 'display_name': 'Auditor Campo', 'role': 'USUARIO',
        'password': 'Temporal2026', 'permissions': ['audits'],
    })
    assert created.status_code == 201, created.text
    with SessionLocal() as db:
        db.get(models.User, created.json()['id']).must_change_password = False
        db.commit()
    with TestClient(app) as auditor:
        assert auditor.post('/api/auth/login', json={'username': 'AUDITOR', 'password': 'Temporal2026'}).status_code == 200
        denied = auditor.post(f"/api/audits/{closed_audit['id']}/cancel", json={'reason': 'Cerrada por error en otro periodo'})
        assert denied.status_code == 403
        allowed = auditor.post(f"/api/audits/{open_audit['id']}/cancel", json={'reason': 'Duplicada con otra toma abierta'})
        assert allowed.status_code == 200 and allowed.json()['cancelled_by'] == 'Auditor Campo'
    admin = client.post(f"/api/audits/{closed_audit['id']}/cancel", json={'reason': 'Cerrada por error en otro periodo'})
    assert admin.status_code == 200
    assert 'etapa cerrada' in client.get(f"/api/audits/{closed_audit['id']}/history").json()[0]['details']


def test_audit_cancellation_columns_migrate_existing_databases(monkeypatch, tmp_path):
    legacy_engine = create_engine(f"sqlite:///{tmp_path / 'legacy-audits.db'}")
    try:
        with legacy_engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE audits (id INTEGER PRIMARY KEY, status VARCHAR(30))")
            conn.exec_driver_sql("INSERT INTO audits (id, status) VALUES (3, 'CERRADO')")
        monkeypatch.setattr(api_module, "engine", legacy_engine)
        api_module.ensure_audit_cancellation_columns()
        api_module.ensure_audit_cancellation_columns()
        with legacy_engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT id, cancelled_at, cancelled_by, cancel_reason FROM audits").all() == [(3, None, "", None)]
    finally:
        legacy_engine.dispose()


def test_concurrent_requests_open_and_close_an_audit_only_once(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central', 'code': ''}).json()
    request = {'warehouse_id': warehouse['id'], 'period': '2026-12', 'audit_type': 'SELECTIVA'}
    with ThreadPoolExecutor(max_workers=2) as pool:
        created = list(pool.map(lambda _: client.post('/api/audits', json=request), range(2)))
    assert sorted(response.status_code for response in created) == [201, 409]
    audit = next(response.json() for response in created if response.status_code == 201)

    product = client.post('/api/products', json={'code': 'C-1', 'description': 'Producto C', 'unit_cost': 4}).json()
    assert client.post(f"/api/audits/{audit['id']}/lines", json={
        'product_id': product['id'], 'system_qty': 2, 'physical_qty': 2}).status_code == 201
    assert client.post(f"/api/audits/{audit['id']}/complete-count", json={'lines': []}).json()['status'] == 'CONCILIACION'
    assert client.post(f"/api/audits/{audit['id']}/prepare-close").status_code == 200
    with ThreadPoolExecutor(max_workers=2) as pool:
        closed = list(pool.map(lambda _: client.post(f"/api/audits/{audit['id']}/close"), range(2)))

    assert sorted(response.status_code for response in closed) == [200, 409]
    history = client.get(f"/api/audits/{audit['id']}/history").json()
    assert sum(entry['action'] == 'CIERRE' for entry in history) == 1


def test_management_dashboard_splits_deviation_and_reports_last_activity(client):
    from datetime import datetime, timezone

    with SessionLocal() as db:
        first = models.Warehouse(code="A", name="Almacén A")
        second = models.Warehouse(code="B", name="Almacén B")
        drill = models.Product(code="P-1", description="Taladro", family="Herramientas")
        gloves = models.Product(code="P-2", description="Guantes de nitrilo", family="Seguridad")
        tape = models.Product(code="P-3", description="Cinta aislante", family="Eléctricos")
        db.add_all([first, second, drill, gloves, tape])
        db.flush()
        annex = models.Subwarehouse(code="B-1", name="Anexo B", warehouse_id=second.id)
        db.add(annex)
        db.flush()
        old = models.Audit(number="AUD-1", warehouse_id=first.id, period="2026-01", status="CERRADO")
        latest = models.Audit(number="AUD-2", warehouse_id=first.id, period="2026-02", status="CERRADO")
        running = models.Audit(number="AUD-3", warehouse_id=second.id, subwarehouse_id=annex.id, period="2026-02",
                               status="EN_PROCESO")
        db.add_all([old, latest, running])
        db.flush()

        def line(audit, item, expected, actual, cost=10, currency="PEN", description=""):
            return models.AuditLine(audit_id=audit.id, product_id=item.id, snapshot_code=item.code,
                                    snapshot_family=item.family, snapshot_description=description,
                                    system_qty=expected, physical_qty=actual, snapshot_unit_cost=cost,
                                    snapshot_currency=currency)
        snapshot = "Taladro percutor 800 W"
        db.add_all([
            line(old, drill, 10, 8, description=snapshot), line(old, gloves, 5, 5),
            # The same SKU counted in two places of the latest audit: one short, one over.
            line(latest, drill, 10, 7, description=snapshot), line(latest, drill, 4, 5, description=snapshot),
            line(latest, gloves, 5, 7, cost=4), line(latest, tape, 2, None),
            line(running, drill, 3, 1, description=snapshot), line(running, gloves, 1, 2, cost=5, currency="USD"),
            # Inserted out of order: the newest log must win, not the last one written.
            models.AuditLog(audit_id=latest.id, action="GUARDAR_CONTEO",
                            created_at=datetime(2026, 2, 12, 9, 30, tzinfo=timezone.utc)),
            models.AuditLog(audit_id=latest.id, action="CREAR_AUDITORIA",
                            created_at=datetime(2026, 2, 10, 15, 0, tzinfo=timezone.utc)),
            models.AuditLog(audit_id=running.id, action="CREAR_AUDITORIA"),
        ])
        first_id, second_id, annex_id = first.id, second.id, annex.id
        db.commit()

    response = client.get("/api/dashboard/management")
    assert response.status_code == 200, response.text
    report = response.json()

    # Concentration keeps shortage and surplus apart, from the latest audit of each location only.
    entries = {(c["warehouse_id"], c["subwarehouse_id"], c["code"], c["currency"]): c for c in report["concentration"]}
    assert all(c["value"] == c["shortage"] + c["surplus"] for c in entries.values())
    assert {key: (c["family"], c["description"], c["shortage"], c["surplus"], c["value"]) for key, c in entries.items()} == {
        (first_id, None, "P-1", "PEN"): ("Herramientas", snapshot, 30, 10, 40),
        (first_id, None, "P-2", "PEN"): ("Seguridad", "Guantes de nitrilo", 0, 8, 8),
        (second_id, annex_id, "P-1", "PEN"): ("Herramientas", snapshot, 20, 0, 20),
        (second_id, annex_id, "P-2", "USD"): ("Seguridad", "Guantes de nitrilo", 0, 5, 5),
    }
    pen = next(m for m in report["current"]["money"] if m["currency"] == "PEN")
    assert sum(c["shortage"] for c in entries.values() if c["currency"] == "PEN") == pen["shortage"] == 50
    assert sum(c["surplus"] for c in entries.values() if c["currency"] == "PEN") == pen["surplus"] == 18

    # differences counts the closed audits with any difference, whichever its direction.
    products = {p["code"]: (p["audits"], p["shortages"], p["surpluses"], p["differences"]) for p in report["products"]}
    assert products == {"P-1": (2, 2, 1, 2), "P-2": (2, 0, 1, 1)}

    history = {entry["number"]: entry for entry in report["history"]}
    assert history["AUD-1"]["last_activity"] is None
    assert datetime.fromisoformat(history["AUD-2"]["last_activity"]) == datetime(2026, 2, 12, 9, 30, tzinfo=timezone.utc)
    assert datetime.fromisoformat(history["AUD-3"]["last_activity"]).tzinfo is not None
    assert all("last_activity" not in row for row in report["locations"] + report["options"]["audits"])


def test_management_dashboard_lists_every_subwarehouse_while_a_warehouse_is_selected(client):
    with SessionLocal() as db:
        first = models.Warehouse(code="A", name="Almacén A")
        second = models.Warehouse(code="B", name="Almacén B")
        product = models.Product(code="P-1", description="Producto 1")
        db.add_all([first, second, product])
        db.flush()
        zone = models.Subwarehouse(code="A-1", name="Zona A", warehouse_id=first.id)
        annex = models.Subwarehouse(code="B-1", name="Anexo B", warehouse_id=second.id)
        db.add_all([zone, annex])
        db.flush()
        audits = [models.Audit(number="AUD-A", warehouse_id=first.id, subwarehouse_id=zone.id, period="2026-02"),
                  models.Audit(number="AUD-B", warehouse_id=second.id, subwarehouse_id=annex.id, period="2026-02")]
        db.add_all(audits)
        db.flush()
        db.add_all(models.AuditLine(audit_id=audit.id, product_id=product.id, snapshot_code="P-1", system_qty=2,
                                    physical_qty=2, snapshot_unit_cost=1) for audit in audits)
        first_id, second_id, zone_id, annex_id = first.id, second.id, zone.id, annex.id
        db.commit()

    expected = [{"id": annex_id, "warehouse_id": second_id, "name": "Anexo B", "active": True},
                {"id": zone_id, "warehouse_id": first_id, "name": "Zona A", "active": True}]
    for params, numbers in [({}, {"AUD-A", "AUD-B"}), ({"warehouse_id": first_id}, {"AUD-A"})]:
        response = client.get("/api/dashboard/management", params=params)
        assert response.status_code == 200, response.text
        report = response.json()
        assert report["options"]["subwarehouses"] == expected
        assert {entry["number"] for entry in report["history"]} == numbers


def test_labels_printed_during_the_count_are_recorded_per_product(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    headers = ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo', 'Ubicación']
    assert client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(headers, [
        ['SKU-1', 'Abarrotes', 'Arroz', 'KG', 5, 'PEN', 2, 'R-01'],
        ['SKU-2', 'Abarrotes', 'Azúcar', 'KG', 3, 'PEN', 3, 'R-02']])}).status_code == 200
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()
    lines = {line['snapshot_code']: line for line in client.get(f"/api/audits/{audit['id']}/lines").json()}
    assert lines['SKU-1']['labels_printed'] == 0 and lines['SKU-1']['label_reason'] == ''
    url = f"/api/audits/{audit['id']}/labels"

    assert client.post(url, json={'items': [{'line_id': lines['SKU-1']['id'], 'copies': 1, 'reason': 'OTRO'}]}).status_code == 422
    assert client.post(url, json={'items': [{'line_id': 99999, 'copies': 1}]}).status_code == 404
    recorded = client.post(url, json={'items': [{'line_id': lines['SKU-1']['id'], 'copies': 5},
                                                {'line_id': lines['SKU-2']['id'], 'copies': 1, 'reason': 'DETERIORADA'}]})
    assert recorded.status_code == 200, recorded.text
    assert recorded.json()['copies'] == 6
    assert client.post(url, json={'items': [{'line_id': lines['SKU-1']['id'], 'copies': 2}]}).status_code == 200

    lines = {line['snapshot_code']: line for line in client.get(f"/api/audits/{audit['id']}/lines").json()}
    assert (lines['SKU-1']['labels_printed'], lines['SKU-1']['label_reason']) == (7, 'SIN_ETIQUETA')
    assert (lines['SKU-2']['labels_printed'], lines['SKU-2']['label_reason']) == (1, 'DETERIORADA')
    history = client.get(f"/api/audits/{audit['id']}/history").json()
    details = [event['details'] for event in history if event['action'] == 'ETIQUETA_IMPRESA']
    assert len(details) == 3 and any('SKU-2: 1 etiqueta impresa en la toma; motivo: etiqueta dañada o ilegible' in item for item in details)

    assert client.post(f"/api/audits/{audit['id']}/cancel", json={'reason': 'Toma de prueba de etiquetas'}).status_code == 200
    assert client.post(url, json={'items': [{'line_id': lines['SKU-1']['id'], 'copies': 1}]}).status_code == 409


def test_label_prints_the_location_typed_in_the_count_and_records_it_on_the_line(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    headers = ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo', 'Ubicación']
    assert client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(headers, [
        ['SKU-1', 'Abarrotes', 'Arroz', 'KG', 5, 'PEN', 2, ''],
        ['SKU-2', 'Abarrotes', 'Azúcar', 'KG', 3, 'PEN', 3, 'R-02']])}).status_code == 200
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()
    lines = {line['snapshot_code']: line for line in client.get(f"/api/audits/{audit['id']}/lines").json()}
    url = f"/api/audits/{audit['id']}/labels"

    # La ubicación escrita en el conteo va en la etiqueta y queda como la ubicación del producto, sin pulsar Guardar.
    printed = client.post(url, json={'items': [{'line_id': lines['SKU-1']['id'], 'copies': 2, 'location_code': '  A-01   N2 '},
                                               {'line_id': lines['SKU-2']['id'], 'copies': 1}]})
    assert printed.status_code == 200, printed.text
    assert {line['id']: line['location_code'] for line in printed.json()['lines']} == {
        lines['SKU-1']['id']: 'A-01 N2', lines['SKU-2']['id']: 'R-02'}
    lines = {line['snapshot_code']: line for line in client.get(f"/api/audits/{audit['id']}/lines").json()}
    assert lines['SKU-1']['location_code'] == 'A-01 N2' and lines['SKU-2']['location_code'] == 'R-02'
    history = client.get(f"/api/audits/{audit['id']}/history").json()
    assert any(event['action'] == 'ACTUALIZAR_UBICACION' and 'sin registrar → A-01 N2' in event['details'] for event in history)
    assert any(event['action'] == 'ETIQUETA_IMPRESA' and event['details'].endswith('; ubicación A-01 N2') for event in history)
    long_location = client.post(url, json={'items': [{'line_id': lines['SKU-1']['id'], 'copies': 1, 'location_code': 'X' * 81}]})
    assert long_location.status_code == 422


def test_sku_changes_line_in_the_same_stock_base_and_lists_every_line_of_the_database(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    headers = ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo', 'Ubicación']
    rows = [['SKU-1', 'Abarrotes', 'Gaseosa', 'UND', 5, 'PEN', 2, 'R-01'],
            ['SKU-1', 'Abarrotes', 'Gaseosa', 'UND', 2, 'PEN', 2, 'R-09'],
            ['SKU-2', 'Abarrotes', 'Azúcar', 'KG', 3, 'PEN', 3, 'R-02'],
            ['SKU-3', 'Bebidas', 'Agua', 'UND', 4, 'PEN', 1, 'R-03']]
    imported = client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(headers, rows)})
    assert imported.status_code == 200, imported.text
    base_id = imported.json()['import_id']
    # Una línea que solo está en el maestro de productos también es una línea registrada.
    assert client.post('/api/products', json={'code': 'JUG-1', 'description': 'Pelota', 'family': 'Juguetes'}).status_code == 201
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()
    soda = next(line for line in client.get(f"/api/audits/{audit['id']}/lines").json() if line['snapshot_code'] == 'SKU-1')

    options = client.get(f"/api/audit-lines/{soda['id']}/families").json()
    assert options['plan'] is False and options['current'] == 'Abarrotes'
    assert [(item['family'], item['skus'], item['effect']) for item in options['options']] == [
        ('Bebidas', 1, 'RECLASIFICAR'), ('Juguetes', 0, 'RECLASIFICAR')]

    url = f"/api/audit-lines/{soda['id']}/family"
    assert client.post(url, json={'family': 'Abarrotes', 'reason': 'Prueba de motivo'}).status_code == 400
    assert client.post(url, json={'family': 'Inexistente', 'reason': 'Línea que no existe'}).status_code == 404
    assert client.post(url, json={'family': 'Bebidas', 'reason': 'mal'}).status_code == 422
    changed = client.post(url, json={'family': ' bebidas ', 'reason': 'Gaseosa clasificada como abarrote en el ERP'})
    assert changed.status_code == 200, changed.text
    assert changed.json()['effect'] == 'RECLASIFICAR' and changed.json()['stock_rows'] == 2
    assert changed.json()['line']['snapshot_family'] == 'Bebidas'

    # La línea cambia en la misma base de stock del almacén: no se crea otra versión.
    assert [base['id'] for base in client.get('/api/stock-imports').json()] == [base_id]
    stock = client.get(f'/api/stock-imports/{base_id}/lines').json()
    stock = stock['lines'] if isinstance(stock, dict) else stock
    assert sorted((line['code'], line['family']) for line in stock) == [
        ('SKU-1', 'Bebidas'), ('SKU-1', 'Bebidas'), ('SKU-2', 'Abarrotes'), ('SKU-3', 'Bebidas')]
    product = next(item for item in client.get('/api/products').json() if item['code'] == 'SKU-1')
    assert product['family'] == 'Bebidas'
    history = client.get(f"/api/audits/{audit['id']}/history").json()
    assert any(event['action'] == 'CAMBIAR_LINEA' and 'SKU-1: línea Abarrotes → Bebidas. Motivo: Gaseosa clasificada' in event['details']
               and 'Base de stock vigente actualizada (2 registros)' in event['details'] for event in history)


def test_new_line_is_registered_with_the_sku_in_the_warehouse_stock_base(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    headers = ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo', 'Ubicación']
    imported = client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(headers, [
        ['SKU-1', 'Abarrotes', 'Impulsor', 'UND', 5, 'PEN', 2, 'R-01'], ['SKU-2', 'Abarrotes', 'Azúcar', 'KG', 3, 'PEN', 3, 'R-02'],
        ['SKU-3', 'Fajas', 'Faja', 'UND', 3, 'PEN', 3, 'R-02']])})
    base_id = imported.json()['import_id']
    assert client.post('/api/products', json={'code': 'EXTRA', 'description': 'Hallado', 'family': 'Fajas'}).status_code == 201
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()
    lines = {line['snapshot_code']: line for line in client.get(f"/api/audits/{audit['id']}/lines").json()}
    url = f"/api/audit-lines/{lines['SKU-1']['id']}/family"
    reason = 'No existía su línea'

    info = client.get(f"/api/audit-lines/{lines['SKU-1']['id']}/families").json()
    assert info['has_base'] is True and info['stock_rows'] == 1
    assert client.post(url, json={'family': 'Bombas', 'reason': reason}).status_code == 404  # sin pedir línea nueva
    for repeated in ('fajas', ' FÁJAS ', 'abarrotes'):
        assert client.post(url, json={'family': repeated, 'reason': reason, 'new_line': True}).status_code in (400, 409)
    for invalid in (' x ', '--', 'sin linea', 'sin familia'):
        assert client.post(url, json={'family': invalid, 'reason': reason, 'new_line': True}).status_code == 422
    created = client.post(url, json={'family': ' Repuestos  de bomba ', 'reason': reason, 'new_line': True})
    assert created.status_code == 200, created.text
    assert created.json()['line']['snapshot_family'] == 'REPUESTOS DE BOMBA' and created.json()['stock_rows'] == 1

    # Ya registrada, otro SKU la elige de la lista.
    options = client.get(f"/api/audit-lines/{lines['SKU-2']['id']}/families").json()['options']
    assert 'REPUESTOS DE BOMBA' in [item['family'] for item in options]

    # Un SKU hallado que no estaba en la base se agrega a ella; con stock 0 se avisa que aún no se cuenta.
    product = next(item for item in client.get('/api/products').json() if item['code'] == 'EXTRA')
    extra = client.post(f"/api/audits/{audit['id']}/lines", json={'product_id': product['id'], 'system_qty': 0}).json()
    found = client.post(f"/api/audit-lines/{extra['id']}/family", json={'family': 'Hallazgos', 'reason': reason, 'new_line': True})
    assert found.status_code == 200, found.text
    assert found.json()['registered'] is True and 'sin stock' in found.json()['message']
    stock = client.get(f'/api/stock-imports/{base_id}/lines').json()
    stock = stock['lines'] if isinstance(stock, dict) else stock
    assert {(line['code'], line['family'], line['quantity']) for line in stock} >= {
        ('SKU-1', 'REPUESTOS DE BOMBA', 5), ('EXTRA', 'HALLAZGOS', 0)}
    assert len(client.get('/api/stock-imports').json()) == 1

    # El inventario por líneas ofrece la línea nueva y trae su SKU desde la base.
    assert client.post(f"/api/audits/{audit['id']}/cancel", json={'reason': 'Fin de la prueba de línea'}).status_code == 200
    families = client.get('/api/inventory-plans/families', params={'warehouse_id': warehouse['id']}).json()['families']
    assert {item['family']: item['sku_count'] for item in families} == {'REPUESTOS DE BOMBA': 1, 'Abarrotes': 1, 'Fajas': 1}


def test_line_corrected_in_an_inventory_wins_over_later_stock_files(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    where = {'warehouse_id': warehouse['id']}
    headers = ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo']
    rows = [['SKU-1', 'ACEROS', 'Impulsor', 'UND', 5, 'PEN', 2], ['SKU-2', 'ACEROS', 'Platina', 'UND', 3, 'PEN', 3]]
    load = lambda data, path='': client.post(f'/api/stock-imports{path}', params=where, files={'file': excel(headers, data)})

    def families(base_id):
        return {line['code']: (line['family'], line['quantity']) for line in client.get(f'/api/stock-imports/{base_id}/lines').json()}

    old = load(rows).json()['import_id']
    first = load(rows).json()['import_id']
    audit = client.post('/api/audits', json={**where, 'period': '2026-12', 'responsible': 'Kevin'}).json()
    line = next(item for item in client.get(f"/api/audits/{audit['id']}/lines").json() if item['snapshot_code'] == 'SKU-1')
    assert client.post(f"/api/audit-lines/{line['id']}/family", json={
        'family': 'Bombas', 'reason': 'Es una bomba', 'new_line': True}).status_code == 200
    assert client.post(f"/api/audits/{audit['id']}/cancel", json={'reason': 'Fin de la prueba de línea'}).status_code == 200

    # El archivo nuevo trae la línea antigua: la vista previa lo avisa y la carga conserva la corregida.
    newer = [['sku-1', 'ACEROS', 'Impulsor', 'UND', 9, 'PEN', 4], ['SKU-2', 'PERFILES', 'Platina', 'UND', 1, 'PEN', 3]]
    preview = load(newer, '/preview').json()
    assert preview['kept_count'] == 2
    assert preview['kept_families'] == [{'code': 'SKU-1', 'file_family': 'ACEROS', 'family': 'BOMBAS'},
                                        {'code': 'SKU-2', 'file_family': 'PERFILES', 'family': 'ACEROS'}]
    second = load(newer).json()
    assert second['kept_count'] == 2
    # La línea del sistema manda siempre, corregida o no; el stock sale del archivo.
    assert families(second['import_id']) == {'SKU-1': ('BOMBAS', 9), 'SKU-2': ('ACEROS', 1)}
    assert families(old)['SKU-1'] == ('ACEROS', 5)
    assert client.post(f'/api/stock-imports/{old}/activate').status_code == 200
    assert families(old)['SKU-1'] == ('BOMBAS', 5)

    master = client.post('/api/products/import', files={'file': excel(['Código', 'Descripción', 'Línea'], [
        ['SKU-1', 'Impulsor', 'ACEROS'], ['SKU-2', 'Platina', 'ACEROS']])})
    assert master.status_code == 200, master.text
    products = {item['code']: item['family'] for item in client.get('/api/products').json()}
    assert products == {'SKU-1': 'BOMBAS', 'SKU-2': 'ACEROS'}
    # Si el archivo ya coincide, no hay nada que avisar.
    assert load([['SKU-1', 'Bombas', 'Impulsor', 'UND', 9, 'PEN', 4]], '/preview').json()['kept_count'] == 0
    assert first != old


def test_line_changes_made_before_the_override_are_recovered_from_the_history(client):
    with SessionLocal() as db:
        warehouse = models.Warehouse(code='H', name='Historial')
        db.add_all([warehouse, models.Product(code='10', description='A', family='ABARROTES'),
                    models.Product(code='11', description='B', family='X', family_override='FIJA')])
        db.flush()
        audit = models.Audit(number='H-1', warehouse_id=warehouse.id, period='2026-12', status='CERRADO')
        db.add(audit)
        db.flush()
        for code, before, after in (('10', 'LIMPIEZA', 'ABARROTES'), ('10', 'ABARROTES', 'ACC. INCUBADORA'), ('11', 'X', 'Y')):
            db.add(models.AuditLog(audit_id=audit.id, action='CAMBIAR_LINEA',
                                   details=f'{code}: línea {before} → {after}. Motivo: Error en el ERP. Base de stock vigente actualizada (1 registro).'))
        db.commit()
        assert api_module.restore_family_overrides(db) == 1
        assert api_module.restore_family_overrides(db) == 0
        values = {product.code: product.family_override for product in db.scalars(select(models.Product))}
        assert values == {'10': 'ACC. INCUBADORA', '11': 'FIJA'}


def test_general_audit_lists_every_line_to_register_a_product(client):
    warehouse = client.post('/api/warehouses', json={'name': 'Central'}).json()
    for code, family in (('P-1', 'FAJAS'), ('P-2', 'ACEROS'), ('P-3', '')):
        assert client.post('/api/products', json={'code': code, 'description': code, 'family': family}).status_code == 201
    assert client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(
        ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo'],
        [['P-1', 'FAJAS', 'Faja', 'UND', 5, 'PEN', 2]])}).status_code == 200
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()
    assert client.get(f"/api/audits/{audit['id']}/families").json() == {'line': None, 'families': ['ACEROS', 'FAJAS']}
    line = client.post(f"/api/audits/{audit['id']}/products", json={'code': 'P-4', 'description': 'Hallado', 'family': 'fajas'})
    assert line.status_code == 201, line.text
    assert line.json()['snapshot_family'] == 'FAJAS'


def test_unnamed_line_reads_sin_linea_and_audit_base_accepts_linea(client):
    warehouse = client.post('/api/warehouses', json={'code': 'SL', 'name': 'Sin línea'}).json()
    headers = ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo']
    client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(headers, [
        ['SL-1', '', 'Sin clasificar', 'UND', 5, 'PEN', 2], ['SL-2', 'Fajas', 'Faja', 'UND', 3, 'PEN', 3]])})
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()

    # El nombre que devuelve el tablero es el mismo valor con el que se filtra.
    board = client.get('/api/dashboard/management').json()
    assert 'Sin línea' in board['options']['families'] and 'Sin familia' not in str(board)
    assert client.get('/api/dashboard/management', params={'family': 'Sin línea'}).json()['current']['planned'] == 1

    # La base de la toma acepta la columna con el nombre nuevo.
    added = client.post(f"/api/audits/{audit['id']}/import-base", files={
        'file': excel(['Código', 'Descripción', 'Línea', 'Unidad', 'Cantidad'], [['SL-3', 'Nuevo', 'Bombas', 'UND', 4]])})
    assert added.status_code == 200, added.text
    lines = {line['snapshot_code']: line for line in client.get(f"/api/audits/{audit['id']}/lines").json()}
    assert lines['SL-3']['snapshot_family'] == 'Bombas'
    assert plans.family_key('Sin familia') == plans.family_key('') == plans.family_key('Sin línea')


def test_second_count_verifies_only_differences_before_reconciling(client):
    warehouse = client.post('/api/warehouses', json={'code': 'SC', 'name': 'Segundo conteo'}).json()
    headers = ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo']
    client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(headers, [
        [f'SC-{n}', 'Fajas', f'Faja {n}', 'UND', 10, 'PEN', 2] for n in range(1, 6)])})
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()
    url = f"/api/audits/{audit['id']}"

    def lines():
        return {line['snapshot_code']: line for line in client.get(f'{url}/lines').json()}

    def state():
        return client.get(f'{url}/summary').json()['second_count']

    ids = {code: line['id'] for code, line in lines().items()}
    assert client.post(f'{url}/second-count').status_code == 409  # el primer conteo sigue abierto
    first = {'SC-1': 10, 'SC-2': 8, 'SC-3': 7, 'SC-4': 12, 'SC-5': 9}
    done = client.post(f'{url}/complete-count', json={'lines': [
        {'line_id': ids[code], 'physical_qty': qty, 'reason': 'ERROR DE DESPACHO' if code == 'SC-3' else '', 'notes': 'Rack alto' if code == 'SC-3' else ''}
        for code, qty in first.items()]})
    assert done.json()['status'] == 'CONCILIACION'
    assert state()['status'] == 'DISPONIBLE' and state()['differences'] == 4

    # Cancelar devuelve la toma al primer conteo, sin rastro de cantidades.
    assert client.post(f'{url}/second-count').json() == {'status': 'ABIERTO', 'lines': 4}
    assert client.put(f'{url}/second-count', json={'lines': [{'line_id': ids['SC-2'], 'quantity': 1}]}).status_code == 200
    assert client.post(f'{url}/second-count/cancel').status_code == 200
    assert state()['status'] == 'DISPONIBLE' and lines()['SC-2']['physical_qty'] == 8 and lines()['SC-2']['second_count_qty'] is None

    assert client.post(f'{url}/second-count').status_code == 200
    assert client.post(f'{url}/second-count').status_code == 409
    assert lines()['SC-1']['first_count_qty'] is None  # lo exacto no se vuelve a contar
    outside = client.put(f'{url}/second-count', json={'lines': [{'line_id': ids['SC-1'], 'quantity': 10}]})
    assert outside.status_code == 400
    assert client.put(f'{url}/second-count', json={'lines': [{'line_id': ids['SC-2'], 'quantity': -1}]}).status_code == 422
    saved = client.put(f'{url}/second-count', json={'lines': [{'line_id': ids['SC-2'], 'quantity': 10}]})
    assert saved.json() == {'lines': 4, 'counted': 1}
    assert lines()['SC-2']['physical_qty'] == 8  # el avance no cambia la cantidad física

    # Con el segundo conteo abierto no se completa la conciliación.
    assert client.post(f'{url}/prepare-close').status_code == 409
    assert client.post(f'{url}/second-count/complete', json={'lines': []}).status_code == 400

    result = client.post(f'{url}/second-count/complete', json={'lines': [
        {'line_id': ids['SC-3'], 'quantity': 7}, {'line_id': ids['SC-4'], 'quantity': 6},
        {'line_id': ids['SC-5'], 'quantity': 8, 'notes': 'Caja abierta'}]})
    assert result.json() == {'status': 'CERRADO', 'lines': 4, 'matched': 1, 'confirmed': 1, 'changed': 2}
    after = lines()
    assert {code: line['physical_qty'] for code, line in after.items()} == {'SC-1': 10, 'SC-2': 10, 'SC-3': 7, 'SC-4': 6, 'SC-5': 8}
    assert after['SC-2']['first_count_qty'] == 8 and after['SC-2']['reason'] == ''
    assert after['SC-3']['reason'] == 'ERROR DE DESPACHO' and after['SC-3']['notes'] == 'Rack alto'
    assert after['SC-4']['reason'] == 'FALTANTE'  # pasó de sobrante a faltante
    assert after['SC-5']['notes'] == '2.º conteo: Caja abierta'
    assert client.post(f'{url}/second-count').status_code == 409  # una sola vez por toma
    assert client.put(f'{url}/second-count', json={'lines': []}).status_code == 409

    summary = client.get(f'{url}/summary').json()
    assert summary['eri'] == 40 and summary['second_count']['status'] == 'CERRADO'
    # El ERI inicial del tablero sigue siendo el del primer conteo.
    board = client.get('/api/dashboard/management', params={'audit_id': audit['id']}).json()
    assert board['current']['initial_eri'] == 20 and board['current']['eri'] == 40


def test_second_count_is_not_offered_once_reconciliation_has_decisions(client):
    warehouse = client.post('/api/warehouses', json={'code': 'SD', 'name': 'Conciliada'}).json()
    client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(
        ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo'], [['SD-1', 'Fajas', 'Faja', 'UND', 5, 'PEN', 2]])})
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()
    url = f"/api/audits/{audit['id']}"
    line = client.get(f'{url}/lines').json()[0]
    client.post(f'{url}/complete-count', json={'lines': [{'line_id': line['id'], 'physical_qty': 3}]})
    decision = {'reason': 'FALTANTE', 'condition': 'NORMAL', 'notes': ''}
    decide = f"/api/audit-lines/{line['id']}/reconciliation"

    # En conciliación, sin decisiones todavía, se puede abrir; mientras tanto no se concilia.
    assert client.post(f'{url}/second-count').status_code == 200
    assert client.put(decide, json=decision).status_code == 409
    assert client.post(f'{url}/prepare-close').status_code == 409
    assert client.post(f'{url}/second-count/cancel').status_code == 200
    assert client.put(decide, json=decision).status_code == 200
    assert client.get(f'{url}/summary').json()['second_count']['status'] == ''
    assert client.post(f'{url}/second-count').status_code == 409


def second_count_audit(client, code, counts, system=10):
    """Toma general con el primer conteo completo; `counts` es la cantidad contada de cada SKU."""
    warehouse = client.post('/api/warehouses', json={'code': code, 'name': f'Almacén {code}'}).json()
    client.post('/api/stock-imports', params={'warehouse_id': warehouse['id']}, files={'file': excel(
        ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo'],
        [[f'{code}-{n}', 'Fajas', f'Faja {n}', 'UND', system, 'PEN', 2] for n in range(len(counts))])})
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()
    url = f"/api/audits/{audit['id']}"
    ids = [line['id'] for line in sorted(client.get(f'{url}/lines').json(), key=lambda line: line['snapshot_code'])]
    done = client.post(f'{url}/complete-count', json={'lines': [
        {'line_id': line_id, 'physical_qty': qty} for line_id, qty in zip(ids, counts)]})
    assert done.json()['differences'] == sum(qty != system for qty in counts)
    return audit, url, ids


def test_second_count_accepts_zero_decimals_and_cleared_quantities(client):
    _, url, ids = second_count_audit(client, 'SE', [8, 9.3, 12], system=10.1)
    assert client.post(f'{url}/second-count').status_code == 200
    put = lambda qty: client.put(f'{url}/second-count', json={'lines': [{'line_id': ids[0], 'quantity': qty}]})
    assert put(0).json()['counted'] == 1  # cero es una cantidad contada
    assert put(None).json()['counted'] == 0  # borrar la deja pendiente
    for invalid in ('NaN', 'Infinity', 'x'):
        assert put(invalid).status_code == 422
    twice = {'line_id': ids[0], 'quantity': 1}
    assert client.put(f'{url}/second-count', json={'lines': [twice, twice]}).status_code == 400
    result = client.post(f'{url}/second-count/complete', json={'lines': [
        {'line_id': ids[0], 'quantity': 0}, {'line_id': ids[1], 'quantity': 10.1}, {'line_id': ids[2], 'quantity': 12}]})
    assert result.json() == {'status': 'CERRADO', 'lines': 3, 'matched': 1, 'confirmed': 1, 'changed': 1}
    after = {line['id']: line for line in client.get(f'{url}/lines').json()}
    assert after[ids[0]]['physical_qty'] == 0 and after[ids[1]]['difference'] == 0


def test_second_count_with_everything_exact_is_not_offered(client):
    _, url, _ = second_count_audit(client, 'SF', [10, 10])
    assert client.get(f'{url}/summary').json()['second_count']['status'] == ''
    assert client.post(f'{url}/second-count').status_code == 409


def test_second_count_is_applied_once_when_requests_race(client):
    audit, url, ids = second_count_audit(client, 'SG', [8, 9])
    with ThreadPoolExecutor(max_workers=4) as pool:
        starts = [r.status_code for r in pool.map(lambda _: client.post(f'{url}/second-count'), range(4))]
    assert sorted(starts) == [200, 409, 409, 409]
    payload = {'lines': [{'line_id': line_id, 'quantity': 7, 'notes': 'Revisado'} for line_id in ids]}
    with ThreadPoolExecutor(max_workers=4) as pool:
        ends = [r.status_code for r in pool.map(lambda _: client.post(f'{url}/second-count/complete', json=payload), range(4))]
    assert sorted(ends) == [200, 409, 409, 409]
    assert {line['notes'] for line in client.get(f'{url}/lines').json()} == {'2.º conteo: Revisado'}
    actions = [event['action'] for event in client.get(f'{url}/history').json()]
    assert actions.count('SEGUNDO_CONTEO_INICIADO') == 1 and actions.count('SEGUNDO_CONTEO') == 2


def test_second_count_respects_permissions_and_annulment(client):
    audit, url, ids = second_count_audit(client, 'SH', [8])
    with SessionLocal() as db:
        for name, modules in (('GESTORA', ['audits']), ('LECTORA', ['reports'])):
            db.add(models.User(username=name, display_name=name, role='USER', password_hash=hash_password('Conteo2026!'), active=True,
                               must_change_password=False, permissions_json=json.dumps(modules)))
        db.commit()
        owner = db.scalar(select(models.User.id).where(models.User.username == 'TESTADMIN'))
        db.get(models.Audit, audit['id']).assigned_user_id = owner
        db.commit()
    assert TestClient(app).post(f'{url}/second-count').status_code == 401
    for name in ('GESTORA', 'LECTORA'):  # la toma es de otro gestor; sin permiso del módulo
        with TestClient(app) as other:
            assert other.post('/api/auth/login', json={'username': name, 'password': 'Conteo2026!'}).status_code == 200
            assert other.post(f'{url}/second-count').status_code == 403
    assert client.post(f'{url}/second-count').status_code == 200
    assert client.post(f'{url}/cancel', json={'reason': 'Creada por error de prueba'}).status_code == 200
    assert client.put(f'{url}/second-count', json={'lines': [{'line_id': ids[0], 'quantity': 10}]}).status_code == 409
    assert client.post(f'{url}/second-count/complete', json={'lines': []}).status_code == 409
    assert client.get(f'{url}/lines').json()[0]['physical_qty'] == 8
