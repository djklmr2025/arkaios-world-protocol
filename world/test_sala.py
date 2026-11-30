"""Tests for Sala de las Hermanas endpoints, dual-store fallback, and video Range serving."""
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from store import World  # noqa: E402
import server  # noqa: E402

DEFINITION = Path(__file__).resolve().parent / 'world.json'


class SalaHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.world = World(Path(self.tmp.name), DEFINITION)
        self.httpd = server.serve(self.world, 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        server.stop(self.httpd, self.world)
        self.world.close()
        self.tmp.cleanup()

    def req(self, method, path, body=None, extra_headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        headers = {'Host': f'127.0.0.1:{self.port}'}
        if extra_headers:
            headers.update(extra_headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        payload = resp.read()
        resp_headers = dict(resp.getheaders())
        conn.close()
        return resp.status, payload, resp_headers

    def test_root_and_sala_serve_html(self):
        for route in ('/', '/sala'):
            status, body, headers = self.req('GET', route)
            self.assertEqual(status, 200)
            self.assertIn(b'Sala de las Hermanas', body)
            self.assertIn(b'ARKAIOS World', body)
            csp = headers.get('Content-Security-Policy', '')
            self.assertNotIn("frame-ancestors 'none'", csp)
            self.assertIn('frame-ancestors', csp)

    def test_state_status_and_messages_persist_locally(self):
        status, body, _ = self.req('GET', '/api/sala/state')
        self.assertEqual(status, 200)
        snap = json.loads(body)
        self.assertTrue(snap['ok'])
        self.assertEqual(snap['backend'], 'local')
        self.assertEqual(len(snap['sisters']['elemia']['videos']), 8)
        self.assertEqual(len(snap['sisters']['nina']['videos']), 6)
        self.assertIn('chai', snap['sisters'])
        self.assertIn('nora', snap['sisters'])

        status, body, _ = self.req('POST', '/api/sala/status', {
            'sister': 'elemia',
            'modo': 'libre',
            'etiqueta': 'En modo DJ',
            'color': '#C2506E',
            'detalle': 'Poniendo música en la sala',
        })
        self.assertEqual(status, 200, body)
        res = json.loads(body)
        self.assertEqual(res['state']['st']['etiqueta'], 'En modo DJ')
        self.assertEqual(res['state']['st']['color'], '#C2506E')

        status, body, _ = self.req('POST', '/api/sala/messages', {
            'sala': 'grupal',
            'de': 'co',
            'texto': 'Buenas noches hermanas, mañana revisamos la sala.',
        })
        self.assertEqual(status, 201, body)

        status, body, _ = self.req('GET', '/api/sala/state')
        snap2 = json.loads(body)
        self.assertEqual(snap2['sisters']['elemia']['st']['etiqueta'], 'En modo DJ')
        self.assertTrue(any('Buenas noches hermanas' in m['texto'] for m in snap2['rooms']['grupal']))

    def test_sala_assets_and_range_requests(self):
        status, body, headers = self.req(
            'GET',
            '/assets/sala/elemia/reposo.mp4',
            extra_headers={'Range': 'bytes=0-1023'},
        )
        self.assertEqual(status, 206)
        self.assertEqual(len(body), 1024)
        self.assertEqual(headers.get('Content-Type'), 'video/mp4')
        self.assertTrue(headers.get('Content-Range', '').startswith('bytes 0-1023/'))

        for asset in ('/assets/sala/nina/reposo.mp4', '/assets/sala/chai/poster.webp', '/assets/sala/nora/poster.svg'):
            status, body, _ = self.req('GET', asset)
            self.assertEqual(status, 200, asset)
            self.assertGreater(len(body), 300)

    def test_private_sister_bus_and_read_receipts(self):
        import os

        # 1. Fail-closed when no SALA_KEY_* env vars are set
        status, _, _ = self.req('GET', '/api/sala/private/channels')
        self.assertEqual(status, 503)

        # 2. Configure temporary test keys
        env_keys = {
            'SALA_KEY_CO': 'test_key_co_123',
            'SALA_KEY_NINA': 'test_key_nina_123',
            'SALA_KEY_ELEMIA': 'test_key_elemia_123',
            'SALA_KEY_CHAI': 'test_key_chai_123',
        }
        prev = {k: os.environ.get(k) for k in env_keys}
        os.environ.update(env_keys)
        try:
            # Unauthenticated cannot post or read private channels
            status, _, _ = self.req('GET', '/api/sala/private/channels')
            self.assertEqual(status, 401)
            status, _, _ = self.req('POST', '/api/sala/messages', {'sala': 'grupal', 'de': 'co', 'texto': 'nope'})
            self.assertEqual(status, 401)

            # C.O. can post to shared sala, but CANNOT access private sister bus
            co_h = {'Authorization': 'Bearer test_key_co_123'}
            status, _, _ = self.req('POST', '/api/sala/messages', {'sala': 'grupal', 'de': 'co', 'texto': 'Hola hermanas'}, co_h)
            self.assertEqual(status, 201)
            status, _, _ = self.req('GET', '/api/sala/private/channels', extra_headers=co_h)
            self.assertEqual(status, 403)
            status, _, _ = self.req('GET', '/api/sala/private/messages?channel=hermanas', extra_headers=co_h)
            self.assertEqual(status, 403)

            # ELEMIA marks C.O.'s message as read
            el_h = {'Authorization': 'Bearer test_key_elemia_123'}
            ni_h = {'Authorization': 'Bearer test_key_nina_123'}
            ch_h = {'Authorization': 'Bearer test_key_chai_123'}
            status, body, _ = self.req('POST', '/api/sala/read', {'sala': 'grupal'}, el_h)
            self.assertEqual(status, 200)
            self.assertGreaterEqual(json.loads(body)['updated'], 1)

            # ELEMIA & NINA exchange private 1-to-1 DM and group message
            status, _, _ = self.req('POST', '/api/sala/private/messages', {'to': 'nina', 'texto': 'Secreto solo entre Elemia y Nina'}, el_h)
            self.assertEqual(status, 201)
            status, _, _ = self.req('POST', '/api/sala/private/messages', {'channel': 'hermanas', 'texto': 'Reunión privada de las tres'}, ni_h)
            self.assertEqual(status, 201)

            # NINA can read dm:elemia-nina; CHAI CANNOT (403)
            status, body, _ = self.req('GET', '/api/sala/private/messages?channel=dm:elemia-nina', extra_headers=ni_h)
            self.assertEqual(status, 200)
            self.assertTrue(any('Secreto solo entre Elemia y Nina' in m['texto'] for m in json.loads(body)['messages']))

            status, _, _ = self.req('GET', '/api/sala/private/messages?channel=dm:elemia-nina', extra_headers=ch_h)
            self.assertEqual(status, 403)

            # CHAI CAN read hermanas group
            status, body, _ = self.req('GET', '/api/sala/private/messages?channel=hermanas', extra_headers=ch_h)
            self.assertEqual(status, 200)
            self.assertTrue(any('Reunión privada de las tres' in m['texto'] for m in json.loads(body)['messages']))

            # Autonomous profile photo + custom emotion update (only own sister allowed)
            status, _, _ = self.req('POST', '/api/sala/profile', {
                'sister': 'nina',
                'poster': 'https://example.com/nina-new.webp',
                'emotions': {'dj': {'label': 'Modo DJ', 'url': 'https://example.com/nina-dj.mp4', 'color': '#C2506E'}},
            }, el_h)
            self.assertEqual(status, 403)
            status, _, _ = self.req('POST', '/api/sala/profile', {
                'sister': 'nina',
                'poster': 'https://example.com/nina-new.webp',
                'emotions': {'dj': {'label': 'Modo DJ', 'url': 'https://example.com/nina-dj.mp4', 'color': '#C2506E'}},
            }, ni_h)
            self.assertEqual(status, 200)

            # Private messages NEVER leak into public /api/sala/state
            status, body, _ = self.req('GET', '/api/sala/state')
            self.assertEqual(status, 200)
            self.assertNotIn(b'Secreto solo entre Elemia y Nina', body)
            self.assertNotIn(b'Reuni', body)
            snap = json.loads(body)
            self.assertTrue(snap['auth_enabled'])
            self.assertEqual(snap['sisters']['nina']['poster'], 'https://example.com/nina-new.webp')
            self.assertIn('dj', snap['sisters']['nina']['videos'])

            # OpenAPI 3.1 schema for ChatGPT Actions
            status, body, _ = self.req('GET', '/openapi.json')
            self.assertEqual(status, 200)
            spec = json.loads(body)
            self.assertEqual(spec['openapi'], '3.1.0')
            self.assertIn('/api/sala/messages', spec['paths'])
            self.assertIn('/api/sala/profile', spec['paths'])

            # MCP HTTP JSON-RPC 2.0 (initialize, tools/list, tools/call with Chai's key)
            status, body, _ = self.req('POST', '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['result']['serverInfo']['name'], 'arkaios-sala-mcp')

            status, body, _ = self.req('POST', '/mcp', {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
            self.assertEqual(status, 200)
            tool_names = [t['name'] for t in json.loads(body)['result']['tools']]
            self.assertIn('sala_send_message', tool_names)
            self.assertIn('sala_private_send', tool_names)

            status, body, _ = self.req(
                'POST',
                '/mcp',
                {
                    'jsonrpc': '2.0',
                    'id': 3,
                    'method': 'tools/call',
                    'params': {'name': 'sala_send_message', 'arguments': {'sala': 'grupal', 'texto': 'Hola desde MCP Chai'}},
                },
                ch_h,
            )
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)['result']['isError'])
            status, body, _ = self.req(
                'POST',
                '/mcp?token=test_key_chai_123',
                {
                    'jsonrpc': '2.0',
                    'id': 4,
                    'method': 'tools/call',
                    'params': {'name': 'sala_send_message', 'arguments': {'sala': 'grupal', 'texto': 'Hola desde MCP URL token Chai'}},
                },
            )
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)['result']['isError'])

            status, _, _ = self.req(
                'POST',
                '/mcp',
                {
                    'jsonrpc': '2.0',
                    'id': 5,
                    'method': 'tools/call',
                    'params': {'name': 'sala_send_message', 'arguments': {'sala': 'grupal', 'texto': 'No auth'}},
                },
            )
            self.assertEqual(status, 401)
            co_msgs = [m for m in snap['rooms']['grupal'] if m.get('texto') == 'Hola hermanas']
            self.assertIn('elemia', co_msgs[0]['visto'])
        finally:
            for k, old in prev.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old


if __name__ == '__main__':
    unittest.main()
