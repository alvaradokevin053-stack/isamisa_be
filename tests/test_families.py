"""Carga inteligente de stock y módulo de líneas de Data Maestras."""
from io import BytesIO

from openpyxl import load_workbook

from test_inventory_flow import clean_database, client, excel  # noqa: F401

HEADERS = ['Código', 'Línea', 'Descripción', 'U.M.', 'Cantidad', 'Moneda', 'Costo', 'Ubicación']


def warehouse_with(client, rows, name='Central'):
    warehouse = client.post('/api/warehouses', json={'name': name}).json()
    load(client, warehouse, rows)
    return warehouse


def load(client, warehouse, rows, path=''):
    response = client.post(f'/api/stock-imports{path}', params={'warehouse_id': warehouse['id']}, files={'file': excel(HEADERS, rows)})
    assert response.status_code == 200, response.text
    return response.json()


def products(client):
    return {item['code']: item for item in client.get('/api/products').json()}


def base(client, warehouse):
    lines = client.get('/api/stock-imports/current', params={'warehouse_id': warehouse['id']}).json()['lines']
    return {line['code']: line for line in lines}


def change(client, codes, family, **extra):
    ids = [products(client)[code]['id'] for code in codes]
    return client.post('/api/families/change', json={'ids': ids, 'family': family, 'reason': 'Mal clasificado', **extra})


ROWS = [['A-1', 'ACEROS', 'Platina', 'UND', 5, 'PEN', 10, 'R1'], ['A-2', 'ACEROS', 'Ángulo', 'UND', 3, 'PEN', 4, 'R2'],
        ['B-1', 'BOMBAS', 'Impulsor', 'UND', 2, 'USD', 7, 'R3'], ['C-1', '', 'Sin clasificar', 'UND', 1, 'PEN', 1, '']]


def test_stock_load_only_adds_new_skus_and_updates_stock_and_price(client):
    warehouse = warehouse_with(client, ROWS)
    newer = [['a-1', 'OTRA', 'Texto distinto', 'CAJ', 9, 'PEN', 25, ''],   # stock y precio; lo demás no
             ['A-2', '', '', '', 3, '', 0, ''],                              # sin cambios: el cero no borra el precio
             ['C-1', 'FAJAS', '', '', 1, '', None, ''],                      # completa la línea que faltaba
             ['N-1', 'aceros', 'Nuevo', '', 4, '', 2, 'R9']]
    preview = load(client, warehouse, newer, '/preview')
    counts = {key: preview[key] for key in ('new_count', 'stock_count', 'price_count', 'same_count', 'kept_count', 'unit_count',
                                            'price_jumps', 'missing_count', 'missing_with_stock')}
    assert counts == {'new_count': 1, 'stock_count': 1, 'price_count': 1, 'same_count': 2, 'kept_count': 1, 'unit_count': 1,
                      'price_jumps': 1, 'missing_count': 1, 'missing_with_stock': 1}
    assert preview['stock'] == [{'code': 'A-1', 'description': 'Platina', 'before': 5, 'after': 9}]
    assert preview['missing'][0]['code'] == 'B-1'
    assert products(client)['A-1']['unit_cost'] == 10  # la vista previa no guarda nada

    result = load(client, warehouse, newer)
    assert (result['new_count'], result['stock_count'], result['price_count']) == (1, 1, 1)
    master, stock = products(client), base(client, warehouse)
    assert (master['A-1']['family'], master['A-1']['description'], master['A-1']['unit'], master['A-1']['unit_cost']) == ('ACEROS', 'Platina', 'UND', 25)
    assert (master['A-2']['unit_cost'], master['C-1']['family'], master['N-1']['family'], master['N-1']['unit']) == (4, 'FAJAS', 'ACEROS', 'UND')
    assert (stock['A-1']['quantity'], stock['A-1']['family'], stock['A-1']['location'], stock['A-2']['unit_cost']) == (9, 'ACEROS', 'R1', 4)
    assert 'B-1' not in stock and master['B-1']['unit_cost'] == 7
    assert len(master) == 5


def test_numeric_codes_and_several_rows_of_a_new_sku(client):
    warehouse = warehouse_with(client, [[300001, 'ACEROS', 'Platina', 'UND', 5, 'PEN', 10, '']])
    rows = [[300001.0, 'ACEROS', 'Platina', 'UND', 6, 'PEN', 10, ''], ['X', 'NUEVA', 'Equis', 'UND', 1, 'PEN', 1, 'R1'],
            ['x', 'OTRA', 'Otra', 'UND', 2, 'PEN', 1, 'R2']]
    assert load(client, warehouse, rows, '/preview')['new_count'] == 1
    load(client, warehouse, rows)
    assert set(products(client)) == {'300001', 'X'} and products(client)['X']['family'] == 'NUEVA'


def test_product_import_follows_the_same_rule(client):
    warehouse_with(client, ROWS)
    response = client.post('/api/products/import', files={'file': excel(['Código', 'Descripción', 'Línea', 'Costo', 'Marca'], [
        ['A-1', 'Otro texto', 'OTRA', 12, 'SKF'], ['A-2', 'Ángulo', 'ACEROS', 0, ''], ['Z-1', 'Zeta', 'bombas', 3, '']])}).json()
    assert (response['added'], response['updated'], response['unchanged'], response['errors']) == (1, 1, 1, [])
    master = products(client)
    assert (master['A-1']['description'], master['A-1']['family'], master['A-1']['unit_cost'], master['A-1']['brand']) == ('Platina', 'ACEROS', 12, 'SKF')
    assert master['A-2']['unit_cost'] == 4 and master['Z-1']['family'] == 'BOMBAS'


def test_line_change_reaches_every_current_base_and_survives_later_loads(client):
    central = warehouse_with(client, ROWS)
    other = warehouse_with(client, ROWS[:1], 'Norte')
    old = client.get('/api/stock-imports/current', params={'warehouse_id': central['id']}).json()['id']
    load(client, central, ROWS)

    preview = change(client, ['A-1', 'A-2', 'B-1'], 'bombas', dry_run=True).json()
    assert (preview['family'], preview['changed'], preview['same'], preview['blocked_count']) == ('BOMBAS', 2, 1, 0)
    assert products(client)['A-1']['family'] == 'ACEROS'
    result = change(client, ['A-1', 'A-2', 'B-1'], 'BOMBAS').json()
    assert (result['changed'], result['stock_rows']) == (2, 3)
    assert base(client, central)['A-1']['family'] == base(client, other)['A-1']['family'] == 'BOMBAS'
    assert {line['family'] for line in client.get(f'/api/stock-imports/{old}/lines').json() if line['code'] == 'A-1'} == {'ACEROS'}
    load(client, central, ROWS)
    assert base(client, central)['A-1']['family'] == products(client)['A-1']['family'] == 'BOMBAS'

    history = client.get('/api/families/changes', params={'q': 'platina'}).json()
    assert history['total'] == 1
    assert (history['rows'][0]['from_family'], history['rows'][0]['to_family'], history['rows'][0]['reason']) == ('ACEROS', 'BOMBAS', 'Mal clasificado')
    assert change(client, ['A-1'], 'BOMBAS').status_code == 409
    assert change(client, ['A-1'], 'NO EXISTE').status_code == 404
    assert change(client, ['A-1'], 'ACEROS').status_code == 404  # ya no queda ningún SKU en ACEROS


def test_new_lines_filters_and_selecting_everything_filtered(client):
    warehouse_with(client, ROWS)
    assert client.post('/api/families', json={'name': ' válvulas  '}).json() == {'family': 'VÁLVULAS'}
    assert client.post('/api/families', json={'name': 'valvulas'}).status_code == 409
    assert client.post('/api/families', json={'name': '-'}).status_code == 422
    rows = {row['family']: row for row in client.get('/api/families').json()['families']}
    assert (rows['VÁLVULAS']['skus'], rows['ACEROS']['skus'], rows['ACEROS']['values'], rows['Sin línea']['skus']) == (0, 2, {'PEN': 62}, 1)

    found = client.get('/api/families/products', params={'q': 'a-', 'family': 'aceros', 'page_size': 1}).json()
    assert found['total'] == 2 and len(found['rows']) == 1 and found['rows'][0]['stock'] in (3, 5)
    assert client.get('/api/families/products', params={'q': '%'}).json()['total'] == 0
    body = {'all_filtered': True, 'family': 'VÁLVULAS', 'reason': 'Reordenamiento'}
    assert client.post('/api/families/change', json=body).status_code == 422
    assert client.post('/api/families/change', json={**body, 'source': 'ACEROS'}).json()['changed'] == 2
    unclassified = client.post('/api/families/change', json={**body, 'source': 'Sin línea', 'family': 'Fajas', 'new_line': True})
    assert unclassified.json()['changed'] == 1 and products(client)['C-1']['family'] == 'FAJAS'
    assert client.post('/api/families/delete', json={'name': 'VÁLVULAS'}).status_code == 409
    client.post('/api/families', json={'name': 'ERROR'})
    assert client.post('/api/families/delete', json={'name': 'ERROR'}).status_code == 204


def test_skus_in_an_open_count_are_skipped_and_reported(client):
    warehouse = warehouse_with(client, ROWS[:2])
    warehouse_with(client, ROWS[2:3], 'Norte')
    audit = client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'}).json()
    result = change(client, ['A-1', 'B-1'], 'Prueba', new_line=True).json()
    assert (result['changed'], result['blocked_count']) == (1, 1)
    assert result['blocked'][0]['code'] == 'A-1' and audit['number'] in result['blocked'][0]['reason']
    item = products(client)['A-1']
    assert client.put(f"/api/products/{item['id']}", json={**item, 'family': 'PRUEBA'}).status_code == 409
    assert client.put(f"/api/products/{item['id']}", json={**item, 'brand': 'SKF'}).json()['brand'] == 'SKF'

    # El cambio hecho desde la toma queda en el mismo historial.
    line = next(row for row in client.get(f"/api/audits/{audit['id']}/lines").json() if row['snapshot_code'] == 'A-1')
    assert client.post(f"/api/audit-lines/{line['id']}/family", json={'family': 'PRUEBA', 'reason': 'Va en prueba'}).status_code == 200
    first = client.get('/api/families/changes').json()['rows'][0]
    assert (first['code'], first['from_family'], first['to_family'], first['origin']) == ('A-1', 'ACEROS', 'PRUEBA', f"Toma {audit['number']}")


def test_open_plans_only_allow_changes_between_pending_lines(client):
    warehouse = warehouse_with(client, ROWS[:3] + [['F-1', 'FAJAS', 'Faja', 'UND', 1, 'PEN', 2, 'R8']])
    plan = client.post('/api/inventory-plans', json={'warehouse_id': warehouse['id'], 'modality': 'DIAS', 'days': 10, 'responsible': 'Kevin'})
    assert plan.status_code in (200, 201), plan.text
    plan = plan.json()
    client.post('/api/families', json={'name': 'FUERA'})
    blocked = change(client, ['A-1'], 'FUERA', dry_run=True).json()
    assert blocked['changed'] == 0 and 'sin contar' in blocked['blocked'][0]['reason']
    assert change(client, ['A-1'], 'BOMBAS').json()['changed'] == 1
    counts = {line['family']: line['sku_count'] for line in client.get(f"/api/inventory-plans/{plan['id']}").json()['lines']}
    assert counts == {'ACEROS': 1, 'BOMBAS': 2, 'FAJAS': 1}


def test_editing_a_product_line_and_excel_download(client):
    warehouse = warehouse_with(client, ROWS)
    client.post('/api/products', json={'code': '=1+1', 'description': '=SUMA', 'family': 'aceros'})
    assert products(client)['=1+1']['family'] == 'ACEROS'
    item = products(client)['A-1']
    assert client.put(f"/api/products/{item['id']}", json={**item, 'family': 'BOMBAS', 'model': 'M'}).json()['family'] == 'BOMBAS'
    assert base(client, warehouse)['A-1']['family'] == 'BOMBAS'
    page = client.get('/api/products/page', params={'q': 'bombas', 'page_size': 1}).json()
    assert page['total'] == 2 and len(page['rows']) == 1
    assert len(client.get('/api/products/page', params={'page_size': 0}).json()['rows']) == 5

    book = load_workbook(BytesIO(client.get('/api/families/export').content))
    assert book.sheetnames == ['Productos', 'Líneas', 'Cambios de línea']
    cells = [cell for row in book['Productos'].iter_rows(min_row=2) for cell in row]
    assert book['Productos'].max_row == 6 and all(cell.data_type != 'f' for cell in cells)
    assert book['Cambios de línea'].max_row == 2


def test_bulk_line_change_with_excel(client):
    warehouse = warehouse_with(client, ROWS)
    client.post('/api/families', json={'name': 'VÁLVULAS'})
    template = client.get('/api/families/template', params={'family': 'ACEROS'})
    book = load_workbook(BytesIO(template.content))
    sheet = book['Cambios']
    assert [cell.value for cell in sheet[1]] == ['CODIGO', 'DESCRIPCIÓN', 'LINEA ACTUAL', 'LINEA NUEVA'] and sheet.max_row == 3
    assert len(sheet.data_validations.dataValidation) == 1

    def send(rows, headers=('CODIGO', 'LINEA NUEVA'), **data):
        return client.post('/api/families/import', files={'file': excel(list(headers), rows)}, data=data)

    # La plantilla sin llenar no cambia nada.
    assert client.post('/api/families/import', files={'file': template.content}).status_code == 422
    assert send([['A-1', 'X']], headers=('CODIGO', 'OTRA')).status_code == 400
    rows = [['a-1', 'valvulas'], ['A-2', 'Pernos'], ['B-1', 'BOMBAS'], ['C-1', ''], ['NO', 'BOMBAS'], ['A-2', 'PERNOS'], [None, 'BOMBAS']]
    preview = send(rows).json()
    assert (preview['changed'], preview['same'], preview['new_families'], preview['error_count']) == (2, 1, ['PERNOS'], 2)
    assert products(client)['A-1']['family'] == 'ACEROS'
    assert send(rows, confirm='true').status_code == 422
    assert send(rows, confirm='true', reason='Reordenamiento').status_code == 409  # la línea nueva se confirma aparte
    result = send(rows, confirm='true', reason='Reordenamiento', allow_new='true')
    assert result.status_code == 200 and result.json()['stock_rows'] == 2
    master, stock = products(client), base(client, warehouse)
    assert (master['A-1']['family'], master['A-2']['family'], master['C-1']['family']) == ('VÁLVULAS', 'PERNOS', '')
    assert stock['A-1']['family'] == 'VÁLVULAS'
    assert client.get('/api/families/changes').json()['rows'][0]['origin'] == 'Excel de líneas'

    # Un SKU repetido con líneas distintas no se adivina, y el de una toma abierta se informa.
    clash = send([['B-1', 'PERNOS'], ['B-1', 'VÁLVULAS'], ['C-1', 'Sin línea']]).json()
    assert clash['changed'] == 0 and clash['error_count'] == 2
    client.post('/api/audits', json={'warehouse_id': warehouse['id'], 'period': '2026-12', 'responsible': 'Kevin'})
    assert send([['B-1', 'PERNOS']]).json()['blocked_count'] == 1
    # También sirve el Excel que se descarga, editando su columna LINEA.
    exported = client.get('/api/families/export').content
    assert client.post('/api/families/import', files={'file': exported}).json()['changed'] == 0
