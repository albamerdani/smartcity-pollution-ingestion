"""Hardware/DB-free tests for the readiness endpoint and bridge users."""
import os
from unittest.mock import MagicMock, patch

from django.db import DatabaseError
from django.test import SimpleTestCase, override_settings

from monitoring.services import bridge_usernames


def _cursor_returning(rows):
    cur = MagicMock()
    cur.fetchall.return_value = rows
    ctx = MagicMock()
    ctx.__enter__.return_value = cur
    return ctx


ALL = [('environmental_measurements', 'gateway_id'), ('environmental_measurements', 'measured_at'),
       ('ingest_events', 'raw_payload_json'), ('api_users', 'token_hash'), ('nodes', 'node_name')]


@override_settings(ALLOWED_HOSTS=['testserver'])
class ReadinessTests(SimpleTestCase):
    def test_ready_when_schema_complete(self):
        with patch('monitoring.views.connection') as conn:
            conn.cursor.return_value = _cursor_returning(ALL)
            r = self.client.get('/health/ready/')
        self.assertEqual(r.status_code, 200)

    def test_missing_gateway_id_points_to_fix(self):
        with patch('monitoring.views.connection') as conn:
            conn.cursor.return_value = _cursor_returning(ALL[1:])
            r = self.client.get('/health/ready/')
        self.assertEqual(r.status_code, 503)
        self.assertIn('fix-gateway-id.sql', r.json()['hint'])

    def test_database_down(self):
        with patch('monitoring.views.connection') as conn:
            conn.cursor.side_effect = DatabaseError('down')
            r = self.client.get('/health/ready/')
        self.assertEqual(r.status_code, 503)


class BridgeTests(SimpleTestCase):
    def test_bridge_usernames_parsing(self):
        with patch.dict(os.environ, {'INGEST_BRIDGE_USERNAMES': ' mqtt-bridge, relay2 ,'}):
            self.assertEqual(bridge_usernames(), {'mqtt-bridge', 'relay2'})
        with patch.dict(os.environ, {'INGEST_BRIDGE_USERNAMES': ''}):
            self.assertEqual(bridge_usernames(), set())
