"""Disposable DHL/UI fixture. Credentials and tracking responses are fictitious."""
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
runtime = ROOT / 'qa/runtime'
runtime.mkdir(parents=True, exist_ok=True)
scratch = Path(tempfile.mkdtemp(prefix='wms-dhl-qa-', dir=runtime))
key = scratch / 'qa.secret'
key.write_text('fictitious-test-key-not-a-real-key', encoding='ascii')
os.environ.update(TRITON_AUTH_MODE='local', TRITON_DB_PATH=str(scratch / 'qa.sqlite'),
    TRITON_BOOTSTRAP_ADMIN_USERNAME='qa.reader', TRITON_BOOTSTRAP_ADMIN_PASSWORD='QA-password-only-123!',
    TRITON_COOKIE_SECURE='0', WMS_CLOUD_AUTO_SYNC='0', WMS_PURCHASE_ALERT_WORKER='0', WMS_TRANSFER_WORKER='0',
    WMS_DHL_ENABLED='1', DHL_API_KEY_FILE=str(key))

from backend import app, wsgi, password_policy
from backend.services import dhl_tracking as dhl
picker_fixture = len(sys.argv) > 2 and sys.argv[2] == 'picker'
progress_fixture = len(sys.argv) > 2 and sys.argv[2] in ('progress', 'picker')


def fake_tracking(awb, key, now):
    pieces = ['JD0000000000000000' + ('01' if awb == '1234567890' else '03'),
              'JD0000000000000000' + ('02' if awb == '1234567890' else '04')]
    if progress_fixture and awb == '1234567890':
        pieces = ['JD' + str(number).zfill(18) for number in range(101,111)]
    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
    events = [{'timestamp':stamp, 'statusCode':'transit', 'status':'WC', 'pieceIds':pieces[-2:]}] if progress_fixture else []
    return dhl.parse_response({'shipments': [{'id': awb, 'service': 'express',
        'status': {'statusCode': 'transit', 'timestamp': stamp}, 'events': events,
        'details': {'totalNumberOfPieces': len(pieces), 'pieceIds': pieces}}]}, awb, now)


dhl.fetch_tracking = fake_tracking
app.init_db()
with app.db() as connection:
    for username, role in [("qa.assistant", "ASISTENTE_RECEPCION"), ("qa.auxiliary", "AUXILIAR_RECEPCION")]:
        app.identity.save(connection, {"username": username, "display_name": username, "role": role,
            "password": "QA-password-only-123!"}, "qa.reader", app.ROLES)
    for awb in ('1234567890', '1234567891'):
        connection.execute("""INSERT INTO reception_shipments
            (bl_awb,transport_type,app_status,scheduled_date,created_at,updated_at,current_assistant,current_auxiliary)
            VALUES (?,'COURIER','PROGRAMADO',?,?,?,'qa.assistant','qa.auxiliary')""", (awb, app.local_now()[:10], app.local_now(), app.local_now()))
    for bl in ('QA-SEA-0001', 'QA-SEA-0002'):
        connection.execute("""INSERT INTO reception_shipments
            (bl_awb,transport_type,app_status,created_at,updated_at,current_assistant,current_auxiliary)
            VALUES (?,'MARITIMO','PROGRAMADO',?,?,'qa.assistant','qa.auxiliary')""", (bl, app.local_now(), app.local_now()))
    password_policy.init_schema(connection)
    if picker_fixture:
        for number in range(1, 55):
            connection.execute('''INSERT INTO reception_truck_guides
                (guide_code,guide_status,is_confirmed,scanner_enabled,source_type,created_by,created_at,updated_at)
                VALUES (?,'PENDIENTE',1,1,'ESCANEO','qa.reader',?,?)''',
                (f'SCAN-QA-{number:03}', app.local_now(), app.local_now()))
    if progress_fixture:
        connection.execute("UPDATE reception_shipments SET expected_packages=2 WHERE transport_type='MARITIMO'")
        for bl, brands in [('1234567890',['BOBCAT EUROPA','BOBCAT INDIA']),
                           ('1234567891',['CROWN','LIEBHERR']),
                           ('QA-SEA-0001',['HYUNDAI']),('QA-SEA-0002',['KALMAR'])]:
            shipment = connection.execute('SELECT id FROM reception_shipments WHERE bl_awb=?',(bl,)).fetchone()[0]
            for index, brand in enumerate(brands):
                connection.execute("INSERT INTO reception_lines(shipment_id,np_code,description,expected_qty,brand) VALUES (?,?,?,1,?)",
                                   (shipment,'QA-NP-'+str(index),'Repuesto de ejemplo',brand))
dhl.worker_cycle(app)
# Second fictitious result; no sleeping or real transport involved.
dhl.worker_cycle(app, time.time() + 6)
password_policy.prepare()
wsgi.application = password_policy.application
print('QA ONLY http://127.0.0.1:' + sys.argv[1], flush=True)
wsgi.serve('127.0.0.1', int(sys.argv[1]))
