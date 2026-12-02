"""Integration test, opt-in via python manage.py test monitoring.tests.test_database_integration --keepdb.
Requires provisioned PostgreSQL+TimescaleDB schema and a DB login that can write tables.
"""
import os
import threading
import uuid
from unittest.mock import patch
from datetime import datetime, timezone
from django.test import TransactionTestCase
from django.db import connection, connections
from monitoring.services import ingest_payload

class IngestDatabaseTests(TransactionTestCase):
    databases={'default'}
    def setUp(self):
        if os.getenv('RUN_DB_INTEGRATION')!='1': self.skipTest('Set RUN_DB_INTEGRATION=1 and provision existing schema')
        self.node='test_pi_'+uuid.uuid4().hex[:10]
        with connection.cursor() as cur:
            cur.execute('INSERT INTO smart_city_schema.api_users (username,token_hash) VALUES (%s,%s) RETURNING id',[self.node,'integration-only'])
            self.user_id=cur.fetchone()[0]
    def tearDown(self):
        if not hasattr(self,'user_id'):return
        with connection.cursor() as cur:
            cur.execute('DELETE FROM smart_city_schema.environmental_measurements WHERE node_id IN (SELECT id FROM smart_city_schema.nodes WHERE node_name=%s)',[self.node])
            cur.execute('DELETE FROM smart_city_schema.ingest_events WHERE api_user_id=%s',[self.user_id])
            cur.execute('DELETE FROM smart_city_schema.nodes WHERE node_name=%s',[self.node])
            cur.execute('DELETE FROM smart_city_schema.api_users WHERE id=%s',[self.user_id])
    def test_ingest_replay_is_idempotent(self):
        time=datetime.now(timezone.utc).isoformat()
        payload={'event_id':str(uuid.uuid4()),'node':{'node_name':self.node},'event_time':time,'received_at':time,
                 'measurements':{'temperature_c':22.5,'pm25_ug_m3':None},'location':{'city_name':None,'location_name':None}}
        first=ingest_payload(payload,self.user_id)
        second=ingest_payload(payload,self.user_id)
        self.assertEqual(first['status'],'created')
        self.assertEqual(second['status'],'duplicate')
        with connection.cursor() as cur:
            cur.execute('SELECT count(*) FROM smart_city_schema.environmental_measurements WHERE node_id=(SELECT id FROM smart_city_schema.nodes WHERE node_name=%s)',[self.node])
            self.assertEqual(cur.fetchone()[0],1)

    def _payload(self, node=None):
        time = datetime.now(timezone.utc).isoformat()
        return {'event_id': str(uuid.uuid4()), 'node': {'node_name': node or self.node}, 'event_time': time,
                'received_at': time, 'measurements': {'temperature_c': 21.0, 'pm25_ug_m3': 7.5}}

    def test_concurrent_same_event_is_one_row_and_no_error(self):
        """HTTP POST and an MQTT relay of the same reading arriving together."""
        payload = self._payload()
        results, errors = [], []

        def send():
            try:
                results.append(ingest_payload(payload, self.user_id)['status'])
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(repr(exc))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=send) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), ['created', 'duplicate', 'duplicate', 'duplicate'])

    def test_node_key_cannot_post_for_another_node(self):
        from monitoring.services import IngestError
        with self.assertRaises(IngestError):
            ingest_payload(self._payload(node=self.node + '_other'), self.user_id)

    def test_bridge_user_can_post_for_any_node(self):
        other = self.node + '_x'
        with patch.dict(os.environ, {'INGEST_BRIDGE_USERNAMES': self.node}):
            result = ingest_payload(self._payload(node=other), self.user_id)
        self.assertEqual(result['status'], 'created')
        with connection.cursor() as cur:
            cur.execute('DELETE FROM smart_city_schema.environmental_measurements WHERE node_id IN (SELECT id FROM smart_city_schema.nodes WHERE node_name=%s)', [other])
            cur.execute('DELETE FROM smart_city_schema.ingest_events WHERE node_name=%s', [other])
            cur.execute('DELETE FROM smart_city_schema.nodes WHERE node_name=%s', [other])

    def test_gateway_is_stored_on_measurement(self):
        payload = self._payload()
        payload['gateway'] = {'gateway_name': 'gw_' + self.node}
        ingest_payload(payload, self.user_id)
        with connection.cursor() as cur:
            cur.execute('SELECT g.gateway_name FROM smart_city_schema.environmental_measurements m '
                        'JOIN smart_city_schema.gateways g ON g.id = m.gateway_id WHERE m.ingest_id = %s', [payload['event_id']])
            self.assertEqual(cur.fetchone()[0], 'gw_' + self.node)
            cur.execute('DELETE FROM smart_city_schema.environmental_measurements WHERE ingest_id=%s', [payload['event_id']])
            cur.execute('DELETE FROM smart_city_schema.ingest_events WHERE id=%s', [payload['event_id']])
            cur.execute('UPDATE smart_city_schema.nodes SET gateway_id=NULL WHERE node_name=%s', [self.node])
            cur.execute('DELETE FROM smart_city_schema.gateways WHERE gateway_name=%s', ['gw_' + self.node])
