"""Tests for Sala de las Hermanas endpoints, dual-store fallback, and video Range serving."""
import base64
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from store import World  # noqa: E402
import server  # noqa: E402

DEFINITION = Path(__file__).resolve().parent / 'world.json'


class SalaHTTPTests(unittest.TestCase):
    def setUp(self):
        self._prev_drive_enabled = os.environ.get('SALA_DRIVE_ENABLED')
        os.environ['SALA_DRIVE_ENABLED'] = '0'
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
        if self._prev_drive_enabled is None:
            os.environ.pop('SALA_DRIVE_ENABLED', None)
        else:
            os.environ['SALA_DRIVE_ENABLED'] = self._prev_drive_enabled

    def req_raw(self, method, path, raw_bytes=b'', headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        hdrs = {'Host': f'127.0.0.1:{self.port}'}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=raw_bytes, headers=hdrs)
        resp = conn.getresponse()
        payload = resp.read()
        resp_headers = dict(resp.getheaders())
        conn.close()
        return resp.status, payload, resp_headers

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
            self.assertIn('frame-ancestors *', csp)
        opt_status, _, opt_headers = self.req('OPTIONS', '/api/sala/messages')
        self.assertEqual(opt_status, 204)
        self.assertEqual(opt_headers.get('Access-Control-Allow-Origin'), '*')
        self.assertIn('Authorization', opt_headers.get('Access-Control-Allow-Headers', ''))

    def test_sala_html_works_in_sandboxed_iframe(self):
        status, body, _ = self.req('GET', '/sala')
        self.assertEqual(status, 200)
        html = body.decode('utf-8')
        self.assertIn('id="btnEnviar"', html)
        self.assertIn('id="btnAuthSave"', html)
        self.assertIn('id="composerNotice"', html)
        self.assertIn('sanitizeKey', html)
        self.assertNotIn('requestSubmit(', html)
        self.assertNotIn('alert(', html)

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

    def test_archive_to_cache_and_permissions(self):
        import os
        from sala_store import SalaStore

        env_keys = {
            'SALA_KEY_CO': 'test_key_co_arch',
            'SALA_KEY_ELEMIA': 'test_key_elemia_arch',
            'SALA_KEY_NINA': 'test_key_nina_arch',
        }
        prev = {k: os.environ.get(k) for k in env_keys}
        os.environ.update(env_keys)
        try:
            co_h = {'Authorization': 'Bearer test_key_co_arch'}
            el_h = {'Authorization': 'Bearer test_key_elemia_arch'}

            # 1. whoami distinguishes public vs sister vs C.O.
            status, body, _ = self.req('GET', '/api/sala/whoami')
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)['is_co'])

            status, body, _ = self.req('GET', '/api/sala/whoami', extra_headers=el_h)
            self.assertEqual(status, 200)
            info_el = json.loads(body)
            self.assertEqual(info_el['identity'], 'elemia')
            self.assertFalse(info_el['is_co'])

            status, body, _ = self.req('GET', '/api/sala/whoami', extra_headers=co_h)
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)['is_co'])

            # 2. Post a task message in grupal
            status, _, _ = self.req('POST', '/api/sala/messages', {
                'sala': 'grupal',
                'de': 'co',
                'texto': 'Contexto importante de tarea Alpha-99',
            }, co_h)
            self.assertEqual(status, 201)

            # 3. Unauthenticated cannot archive or read archives
            status, _, _ = self.req('POST', '/api/sala/archive', {'sala': 'grupal'})
            self.assertEqual(status, 401)
            status, _, _ = self.req('GET', '/api/sala/archives')
            self.assertEqual(status, 401)

            # 4. Sister WITHOUT orden_co=true is forbidden (403)
            status, _, _ = self.req('POST', '/api/sala/archive', {'sala': 'grupal'}, el_h)
            self.assertEqual(status, 403)

            # 5. Sister WITH orden_co=true archives grupal cleanly
            status, body, _ = self.req('POST', '/api/sala/archive', {
                'sala': 'grupal',
                'orden_co': True,
                'motivo': 'Orden directa de C.O.',
            }, el_h)
            self.assertEqual(status, 200, body)
            arch_res = json.loads(body)
            self.assertTrue(arch_res['ok'])
            self.assertGreaterEqual(arch_res['archived_count'], 1)
            arch_id = arch_res['archive_id']
            self.assertTrue(arch_id.startswith('arch_'))

            # 6. Public snapshot now has grupal completely blank (context hidden from view)
            status, body, _ = self.req('GET', '/api/sala/state')
            self.assertEqual(status, 200)
            snap = json.loads(body)
            self.assertEqual(snap['rooms']['grupal'], [])
            self.assertNotIn(b'Alpha-99', body)

            # 7. Task context is preserved in cache_archives and readable by C.O. & sisters
            status, body, _ = self.req('GET', '/api/sala/archives?sala=grupal', extra_headers=el_h)
            self.assertEqual(status, 200)
            listed = json.loads(body)['archives']
            self.assertEqual(listed[0]['id'], arch_id)
            self.assertEqual(listed[0]['archived_by'], 'elemia')

            status, body, _ = self.req('GET', f'/api/sala/archives?id={arch_id}', extra_headers=co_h)
            self.assertEqual(status, 200)
            full_arch = json.loads(body)['archive']
            self.assertTrue(any('Alpha-99' in m['texto'] for m in full_arch['messages']))

            # Path traversal rejected
            status, _, _ = self.req('GET', '/api/sala/archives?id=../sala_states', extra_headers=co_h)
            self.assertEqual(status, 400)

            # 8. C.O. can archive ALL remaining rooms directly without orden_co flag
            status, body, _ = self.req('POST', '/api/sala/archive', {'sala': 'all'}, co_h)
            self.assertEqual(status, 200)
            self.assertGreaterEqual(json.loads(body)['archived_count'], 1)

            status, body, _ = self.req('GET', '/api/sala/state')
            snap_all = json.loads(body)
            for r in ('grupal', 'nina', 'elemia', 'chai', 'nora'):
                self.assertEqual(snap_all['rooms'][r], [])

            # 9. Re-instantiating SalaStore does NOT re-seed after archival
            reopened = SalaStore(Path(self.tmp.name))
            try:
                snap_reopened = reopened.get_snapshot()
                self.assertEqual(snap_reopened['rooms']['grupal'], [])
            finally:
                reopened.close()

            # 10. MCP tools work for listing & reading archived context
            status, body, _ = self.req(
                'POST',
                '/mcp',
                {
                    'jsonrpc': '2.0',
                    'id': 10,
                    'method': 'tools/call',
                    'params': {'name': 'sala_get_archive', 'arguments': {'archive_id': arch_id}},
                },
                el_h,
            )
            self.assertEqual(status, 200)
            mcp_res = json.loads(body)['result']
            self.assertFalse(mcp_res['isError'])
            self.assertIn('Alpha-99', mcp_res['content'][0]['text'])
        finally:
            for k, old in prev.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

    def test_sala_multimedia_and_persistent_session(self):
        env_keys = ('SALA_KEY_CO', 'SALA_KEY_ELEMIA', 'SALA_KEY_NINA', 'SALA_KEY_CHAI', 'SALA_LOCAL_CO_AUTOAUTH')
        prev = {k: os.environ.get(k) for k in env_keys}
        try:
            os.environ['SALA_KEY_CO'] = 'co-secret-test-99'
            os.environ['SALA_KEY_ELEMIA'] = 'el-secret-test-99'
            os.environ['SALA_KEY_NINA'] = 'ni-secret-test-99'
            os.environ['SALA_KEY_CHAI'] = 'ch-secret-test-99'
            os.environ['SALA_LOCAL_CO_AUTOAUTH'] = '0'

            # 1. Cookie session flow via POST /api/sala/session
            status, body, resp_h = self.req('POST', '/api/sala/session', {'key': 'co-secret-test-99'})
            self.assertEqual(status, 200, body)
            low_h = {k.lower(): v for k, v in resp_h.items()}
            set_cookie = low_h.get('set-cookie', '')
            self.assertIn('sala_session=', set_cookie)
            cookie_pair = set_cookie.split(';', 1)[0]

            # Cookie authenticates whoami & messages without Bearer header
            status, body, _ = self.req('GET', '/api/sala/whoami', extra_headers={'Cookie': cookie_pair})
            self.assertEqual(status, 200)
            info = json.loads(body)
            self.assertTrue(info['is_co'])
            self.assertEqual(info['auth_mode'], 'cookie')

            # 2. Upload image & audio via POST /api/sala/media
            tiny_png = base64.b64encode(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR').decode('ascii')
            status, body, _ = self.req(
                'POST',
                '/api/sala/media',
                {'mime': 'image/png', 'filename': 'captura.png', 'data_base64': tiny_png},
                {'Cookie': cookie_pair},
            )
            self.assertEqual(status, 201, body)
            img_res = json.loads(body)
            self.assertTrue(img_res['url'].startswith('/api/sala/media/med_'))

            fake_mp3 = base64.b64encode(b'ID3\x03\x00\x00\x00\x00\x00\x10' + b'\xff\xfb\x90' * 16).decode('ascii')
            status, body, _ = self.req(
                'POST',
                '/api/sala/media',
                {'mime': 'audio/mpeg', 'filename': 'saludo.mp3', 'data_base64': fake_mp3, 'duration_s': 2.5},
                {'Authorization': 'Bearer ni-secret-test-99'},
            )
            self.assertEqual(status, 201, body)
            aud_res = json.loads(body)
            self.assertEqual(aud_res['kind'], 'audio')

            # 3. GET /api/sala/media/<id> supports 200 and Range 206
            status, raw_img, _ = self.req('GET', img_res['url'])
            self.assertEqual(status, 200)
            self.assertTrue(raw_img.startswith(b'\x89PNG'))

            status, part_aud, _ = self.req('GET', aud_res['url'], extra_headers={'Range': 'bytes=0-9'})
            self.assertEqual(status, 206)
            self.assertEqual(len(part_aud), 10)

            # 4. Attachment-only message + MCP media tools
            status, body, _ = self.req(
                'POST',
                '/api/sala/messages',
                {'sala': 'grupal', 'attachments': [{'kind': 'image', 'url': img_res['url'], 'mime': 'image/png'}]},
                {'Cookie': cookie_pair},
            )
            self.assertEqual(status, 201, body)
            msg_doc = json.loads(body)['message']
            self.assertEqual(msg_doc['attachments'][0]['url'], img_res['url'])

            status, body, _ = self.req(
                'POST',
                '/mcp',
                {
                    'jsonrpc': '2.0',
                    'id': 20,
                    'method': 'tools/call',
                    'params': {
                        'name': 'sala_upload_media',
                        'arguments': {'mime': 'audio/mpeg', 'data_base64': fake_mp3, 'filename': 'mcp.mp3'},
                    },
                },
                {'Authorization': 'Bearer ni-secret-test-99'},
            )
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)['result']['isError'])

            # 5. Rotating SALA_KEY_CO invalidates old cookie
            os.environ['SALA_KEY_CO'] = 'co-rotated-key-100'
            status, body, _ = self.req('GET', '/api/sala/whoami', extra_headers={'Cookie': cookie_pair})
            self.assertIsNone(json.loads(body)['identity'])

            # 6. Local C.O. auto-auth on loopback works while private sister bus stays 401
            os.environ['SALA_LOCAL_CO_AUTOAUTH'] = '1'
            status, body, _ = self.req('GET', '/api/sala/whoami')
            self.assertEqual(json.loads(body)['identity'], 'co')
            self.assertEqual(json.loads(body)['auth_mode'], 'local_auto')

            status, _, _ = self.req('GET', '/api/sala/private/channels')
            self.assertEqual(status, 401)

            # 7. UI checks for multimedia & persistent session
            status, html_bytes, resp_h = self.req('GET', '/sala')
            html = html_bytes.decode('utf-8')
            for marker in ('MediaRecorder', 'speechSynthesis', 'mediaLightbox', 'pendingMediaBar', 'credentials: "same-origin"', '/api/sala/media', '/api/sala/session'):
                self.assertIn(marker, html)
            csp = {k.lower(): v for k, v in resp_h.items()}.get('content-security-policy', '')
            self.assertIn('https://www.youtube-nocookie.com', csp)
            self.assertIn('https://www.facebook.com', csp)
        finally:
            for k, old in prev.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

    def test_general_files_videos_drive_ssass_and_video_intel(self):
        from sala_store import SalaStore
        import sala_media_intel

        # 1. Raw binary upload of video/mp4 + Range 206 streaming
        fake_mp4 = b'\x00\x00\x00\x18ftypmp42' + b'\x01\x02\x03\x04' * 16
        status, body, _ = self.req_raw(
            'POST',
            '/api/sala/media',
            fake_mp4,
            {'Content-Type': 'video/mp4', 'X-Filename': 'demo%20video.mp4', 'X-Kind': 'video'},
        )
        self.assertEqual(status, 201, body)
        vid_res = json.loads(body)
        self.assertEqual(vid_res['kind'], 'video')

        status, vid_chunk, _ = self.req('GET', vid_res['url'], extra_headers={'Range': 'bytes=0-15'})
        self.assertEqual(status, 206)
        self.assertEqual(len(vid_chunk), 16)

        # 2. General files (.md with text_preview, .pdf with Content-Disposition attachment), block .exe/.ps1
        md_bytes = b'# Bitacora ARKAIOS\nContenido legible para agentes.\n'
        status, body, _ = self.req_raw(
            'POST',
            '/api/sala/media',
            md_bytes,
            {'Content-Type': 'application/octet-stream', 'X-Filename': 'guia.md'},
        )
        self.assertEqual(status, 201, body)
        md_res = json.loads(body)
        self.assertEqual(md_res['kind'], 'file')
        self.assertIn('Contenido legible para agentes', md_res.get('text_preview', ''))

        status, dl_bytes, dl_h = self.req('GET', md_res['url'])
        self.assertEqual(status, 200)
        self.assertEqual(dl_bytes, md_bytes)
        cd = {k.lower(): v for k, v in dl_h.items()}.get('content-disposition', '')
        self.assertIn('attachment; filename="guia.md"', cd)

        status, body, _ = self.req_raw(
            'POST',
            '/api/sala/media',
            b'%PDF-1.4\n%fake\n',
            {'Content-Type': 'application/pdf', 'X-Filename': 'spec.pdf'},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(json.loads(body)['kind'], 'file')

        for bad_name in ('virus.exe', 'script.ps1'):
            status, _, _ = self.req_raw(
                'POST',
                '/api/sala/media',
                b'MZtest',
                {'Content-Type': 'application/octet-stream', 'X-Filename': bad_name},
            )
            self.assertEqual(status, 400, bad_name)

        # 3. Mocked Google Drive SSASS upload + on-demand download fallback when local cache is purged
        store = SalaStore(Path(self.tmp.name) / 'drive_test')
        try:
            drive_blob = b'Archivo respaldado en Google Drive SSASS'
            os.environ['SALA_DRIVE_ENABLED'] = '1'
            with mock.patch.object(store.drive_ssass, 'is_configured', return_value=True), \
                 mock.patch.object(
                     store.drive_ssass,
                     'upload_bytes',
                     return_value={
                         'file_id': 'drive_ssass_123456',
                         'name': 'plan.txt',
                         'web_view_link': 'https://drive.google.com/file/d/drive_ssass_123456/view',
                         'size': len(drive_blob),
                     },
                 ), \
                 mock.patch.object(store.drive_ssass, 'download_bytes', return_value=drive_blob):
                saved = store.save_media(raw_bytes=drive_blob, mime='text/plain', uploaded_by='co', filename='plan.txt')
                self.assertEqual(saved['storage'], 'gdrive_ssass')
                self.assertEqual(saved['drive_url'], 'https://drive.google.com/file/d/drive_ssass_123456/view')
                # Delete local .bin cache and verify transparent re-download from Drive SSASS
                (store.media_dir / f"{saved['id']}.bin").unlink()
                got = store.get_media(saved['id'])
                self.assertIsNotNone(got)
                self.assertEqual(got[0], drive_blob)
        finally:
            os.environ['SALA_DRIVE_ENABLED'] = '0'
            store.close()

        # 4. Auto-detection of YouTube & Facebook links in chat messages + SSRF rejection on video-intel
        status, body, _ = self.req('POST', '/api/sala/messages', {
            'sala': 'grupal',
            'de': 'co',
            'texto': 'Revisen https://youtu.be/dQw4w9WgXcQ y https://www.facebook.com/reel/123456789/',
        })
        self.assertEqual(status, 201, body)
        atts = json.loads(body)['message']['attachments']
        self.assertEqual(len(atts), 2)
        self.assertEqual(atts[0]['platform'], 'youtube')
        self.assertTrue(atts[0]['embed_url'].startswith('https://www.youtube-nocookie.com/embed/'))
        self.assertEqual(atts[1]['platform'], 'facebook')
        self.assertTrue(atts[1]['embed_url'].startswith('https://www.facebook.com/plugins/video.php'))

        for bad_url in ('http://127.0.0.1:8790/secret', 'https://evil.example/video.mp4'):
            status, _, _ = self.req('POST', '/api/sala/video-intel', {'url': bad_url})
            self.assertEqual(status, 400, bad_url)

        # 5. Mocked video-intel & MCP sala_analyze_video
        with mock.patch.object(
            sala_media_intel,
            'fetch_link_metadata',
            return_value={'title': 'Video Demo ARKAIOS', 'author': 'Canal ARKAIOS', 'description': 'Guía rápida', 'thumbnail_url': 'https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg', 'duration_s': 42.0},
        ), mock.patch.object(
            sala_media_intel,
            '_run_ytdlp_json_and_subs',
            return_value={'transcript': 'Hola hermanas, esta es la transcripción del video.', 'transcript_source': 'subtitles (test.es.vtt)'},
        ), mock.patch.object(
            sala_media_intel,
            'extract_media_from_url',
            return_value={'audio_media': {'id': 'med_0123456789abcdef', 'url': '/api/sala/media/med_0123456789abcdef'}, 'video_media': None},
        ):
            status, body, _ = self.req('POST', '/api/sala/video-intel', {
                'url': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
                'extract_audio': True,
                'transcribe': True,
                'post_to_sala': 'grupal',
            })
            self.assertEqual(status, 200, body)
            intel = json.loads(body)
            self.assertEqual(intel['title'], 'Video Demo ARKAIOS')
            self.assertIn('transcripción del video', intel['agent_brief'])
            self.assertEqual(intel['posted_message']['attachments'][0]['kind'], 'video_link')

            status, body, _ = self.req('POST', '/mcp', {
                'jsonrpc': '2.0',
                'id': 30,
                'method': 'tools/call',
                'params': {
                    'name': 'sala_analyze_video',
                    'arguments': {'url': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'},
                },
            })
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)['result']['isError'])

        # 6. UI contains new video/file/YT-FB controls and voice tuner with zero forbidden dialogs
        status, html_bytes, _ = self.req('GET', '/sala')
        html = html_bytes.decode('utf-8')
        for marker in (
            'btnAttachVideo', 'btnAttachFile', 'btnVideoLink', 'videoLinkBar',
            'analizarVideoEnSala', '/api/sala/video-intel',
            'voice-tuner', 'playSisterVoice', '/api/sala/tts',
        ):
            self.assertIn(marker, html)
        for forbidden in ('prompt(', 'confirm(', 'alert(', 'requestSubmit('):
            self.assertNotIn(forbidden, html)

    def test_custom_sister_voice_profile_and_gemini_tts(self):
        import base64
        import os
        from unittest import mock
        import sala_store

        # 1. Public snapshot exposes distinct default voices + Gemini voice catalog
        status, body, _ = self.req('GET', '/api/sala/state')
        self.assertEqual(status, 200, body)
        snap = json.loads(body)
        self.assertIn('voice_catalog', snap)
        self.assertIn('Leda', snap['voice_catalog']['gemini_voices'])
        self.assertNotEqual(
            snap['sisters']['nina']['voice']['gemini_voice'],
            snap['sisters']['chai']['voice']['gemini_voice'],
        )
        self.assertNotEqual(
            snap['sisters']['elemia']['voice']['gemini_voice'],
            snap['sisters']['nora']['voice']['gemini_voice'],
        )

        env_keys = {
            'SALA_KEY_CHAI': 'test_key_chai_voice',
            'SALA_KEY_NINA': 'test_key_nina_voice',
            'GEMINI_API_KEY': 'test-dummy-gemini-key-never-real',
        }
        prev = {k: os.environ.get(k) for k in env_keys}
        os.environ.update(env_keys)
        try:
            chai_h = {'Authorization': 'Bearer test_key_chai_voice'}
            nina_h = {'Authorization': 'Bearer test_key_nina_voice'}

            # 2. Chai customizes her own voice profile; Nina cannot overwrite Chai's profile
            status, body, _ = self.req('POST', '/api/sala/profile', {
                'sister': 'chai',
                'voice': {
                    'provider': 'gemini',
                    'gemini_voice': 'Leda',
                    'style_prompt': 'Voz dulce, creativa y musical de Chai-Gati-Pet',
                    'pitch': 1.2,
                    'rate': 1.08,
                },
            }, chai_h)
            self.assertEqual(status, 200, body)
            prof_res = json.loads(body)
            self.assertEqual(prof_res['profile']['voice']['gemini_voice'], 'Leda')
            self.assertEqual(prof_res['profile']['voice']['pitch'], 1.2)

            status, _, _ = self.req('POST', '/api/sala/profile', {
                'sister': 'chai',
                'voice': {'gemini_voice': 'Puck'},
            }, nina_h)
            self.assertEqual(status, 403)

            # Persists in /api/sala/state
            status, body, _ = self.req('GET', '/api/sala/state')
            self.assertEqual(status, 200)
            snap2 = json.loads(body)
            self.assertEqual(snap2['sisters']['chai']['voice']['style_prompt'], 'Voz dulce, creativa y musical de Chai-Gati-Pet')

            # 3. Mocked Gemini TTS API returns PCM16 -> wrapped into RIFF WAVE media
            pcm_b64 = base64.b64encode(b'\x00\x00' * 400).decode('ascii')
            fake_payload = json.dumps({
                'candidates': [{
                    'content': {
                        'parts': [{
                            'inlineData': {
                                'mimeType': 'audio/L16;codec=pcm;rate=24000',
                                'data': pcm_b64,
                            }
                        }]
                    }
                }]
            }).encode('utf-8')

            class _FakeResp:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self):
                    return fake_payload

            with mock.patch.object(sala_store, 'urlopen', return_value=_FakeResp()) as mocked_open:
                status, body, _ = self.req('POST', '/api/sala/tts', {
                    'texto': 'Hola hermanas, probando mi voz propia en la Sala.',
                    'voice_for': 'chai',
                }, chai_h)
                self.assertEqual(status, 201, body)
                tts_res = json.loads(body)
                self.assertTrue(tts_res['ok'])
                self.assertEqual(tts_res['voice_for'], 'chai')
                self.assertEqual(tts_res['media']['mime'], 'audio/wav')
                self.assertEqual(tts_res['media']['voice_engine'], 'gemini')
                self.assertEqual(tts_res['media']['voice_name'], 'Leda')
                self.assertTrue(mocked_open.called)

                status, wav_bytes, _ = self.req('GET', tts_res['media']['url'])
                self.assertEqual(status, 200)
                self.assertTrue(wav_bytes.startswith(b'RIFF'))
                self.assertIn(b'WAVE', wav_bytes[:16])

                # 4. MCP sala_tts works with the same Gemini voice profile
                status, body, _ = self.req('POST', '/mcp', {
                    'jsonrpc': '2.0',
                    'id': 41,
                    'method': 'tools/call',
                    'params': {
                        'name': 'sala_tts',
                        'arguments': {'texto': 'Saludo MCP de Chai'},
                    },
                }, chai_h)
                self.assertEqual(status, 200, body)
                mcp_res = json.loads(json.loads(body)['result']['content'][0]['text'])
                self.assertTrue(mcp_res['ok'])
                self.assertEqual(mcp_res['media']['voice_name'], 'Leda')
        finally:
            for k, old in prev.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

    def test_presence_typing_reply_ms_and_whatsapp_ui_markers(self):
        prev = {k: os.environ.get(k) for k in ('SALA_KEY_CO', 'SALA_KEY_ELEMIA', 'SALA_KEY_NINA', 'SALA_KEY_CHAI', 'SALA_KEY_NORA')}
        try:
            os.environ['SALA_KEY_CO'] = 'test_key_co_pres'
            os.environ['SALA_KEY_ELEMIA'] = 'test_key_elemia_pres'
            os.environ['SALA_KEY_NINA'] = 'test_key_nina_pres'
            os.environ['SALA_KEY_CHAI'] = 'test_key_chai_pres'
            os.environ['SALA_KEY_NORA'] = 'test_key_nora_pres'
            co_h = {'Authorization': 'Bearer test_key_co_pres'}
            el_h = {'Authorization': 'Bearer test_key_elemia_pres'}

            # 1. C.O. sends a message -> presence.elemia.waiting_since becomes populated
            status, body, _ = self.req('POST', '/api/sala/messages', {
                'sala': 'grupal',
                'de': 'co',
                'texto': 'Hola hermanas, probando espera y palomitas',
            }, co_h)
            self.assertEqual(status, 201, body)

            status, body, _ = self.req('GET', '/api/sala/state')
            self.assertEqual(status, 200)
            snap = json.loads(body)
            self.assertIn('presence', snap)
            self.assertIn('typing', snap)
            self.assertIsNotNone(snap['presence']['elemia']['waiting_since'])
            self.assertFalse(snap['presence']['elemia']['has_seen_last'])
            self.assertEqual(snap['presence']['chai']['mode'], 'on_demand')

            # 2. ELEMIA sets typing=True -> visible in typing['grupal'] and clears when she replies
            status, body, _ = self.req('POST', '/api/sala/typing', {
                'sala': 'grupal',
                'typing': True,
            }, el_h)
            self.assertEqual(status, 200, body)
            status, body, _ = self.req('GET', '/api/sala/state')
            snap2 = json.loads(body)
            self.assertTrue(any(t['actor'] == 'elemia' for t in snap2['typing']['grupal']))
            self.assertTrue(snap2['presence']['elemia']['online'])
            self.assertTrue(snap2['presence']['elemia']['typing'])

            # 3. ELEMIA marks read and replies -> reply_ms measured, typing cleared, waiting_since cleared
            status, _, _ = self.req('POST', '/api/sala/read', {'sala': 'grupal'}, el_h)
            self.assertEqual(status, 200)
            status, body, _ = self.req('POST', '/api/sala/messages', {
                'sala': 'grupal',
                'texto': 'Presente, C.O.',
            }, el_h)
            self.assertEqual(status, 201, body)
            msg_el = json.loads(body)['message']
            self.assertIn('reply_ms', msg_el)
            self.assertGreaterEqual(msg_el['reply_ms'], 0)

            status, body, _ = self.req('GET', '/api/sala/state')
            snap3 = json.loads(body)
            self.assertEqual(snap3['typing']['grupal'], [])
            self.assertIsNone(snap3['presence']['elemia']['waiting_since'])
            self.assertIsNotNone(snap3['presence']['elemia']['last_reply_ms'])

            # 4. Verify UI markers in sala.html without forbidden calls
            html_path = Path(__file__).resolve().parent / 'client' / 'sala.html'
            html = html_path.read_text(encoding='utf-8')
            for marker in ('meetingBar', 'typingBar', 'msg-checks', 'btnChaiTurn', '/api/sala/typing', 'reply-latency'):
                self.assertIn(marker, html)
            for forbidden in ('prompt(', 'confirm(', 'alert(', 'requestSubmit('):
                self.assertNotIn(forbidden, html)
        finally:
            for k, old in prev.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old

    def test_whatsapp_outbound_bridge_forwarding_and_loop_guard(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        recorded = []

        class MockReplyHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                if self.path != '/reply':
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length)
                recorded.append({
                    'auth': self.headers.get('Authorization'),
                    'body': json.loads(raw.decode('utf-8')),
                })
                resp = json.dumps({'ok': True, 'status': 200}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        mock_server = ThreadingHTTPServer(('127.0.0.1', 0), MockReplyHandler)
        mock_port = mock_server.server_address[1]
        mock_thread = threading.Thread(target=mock_server.serve_forever, daemon=True)
        mock_thread.start()

        env_keys = (
            'SALA_KEY_CO',
            'SALA_KEY_ELEMIA',
            'SALA_KEY_NORA',
            'SALA_WA_WEBHOOK_URL',
            'SALA_WA_INBOX_TOKEN',
            'SALA_WA_TO',
            'SALA_WA_SYNC',
        )
        prev = {k: os.environ.get(k) for k in env_keys}
        try:
            os.environ['SALA_KEY_CO'] = 'test_key_co_wa'
            os.environ['SALA_KEY_ELEMIA'] = 'test_key_elemia_wa'
            os.environ['SALA_KEY_NORA'] = 'test_key_nora_wa'
            os.environ['SALA_WA_WEBHOOK_URL'] = f'http://127.0.0.1:{mock_port}'
            os.environ['SALA_WA_INBOX_TOKEN'] = 'test_wa_inbox_secret'
            os.environ['SALA_WA_TO'] = '5215516469310'
            os.environ['SALA_WA_SYNC'] = '1'

            co_h = {'Authorization': 'Bearer test_key_co_wa'}
            el_h = {'Authorization': 'Bearer test_key_elemia_wa'}
            no_h = {'Authorization': 'Bearer test_key_nora_wa'}

            # 1. State exposes whatsapp_bridge summary without leaking secrets or phone numbers
            status, body, _ = self.req('GET', '/api/sala/state')
            self.assertEqual(status, 200)
            body_text = body.decode('utf-8')
            self.assertNotIn('test_wa_inbox_secret', body_text)
            self.assertNotIn('5215516469310', body_text)
            snap = json.loads(body_text)
            self.assertEqual(snap['whatsapp_bridge'], {
                'configured': True,
                'rooms': ['grupal', 'nora'],
                'senders': ['chai', 'elemia', 'nina'],
            })

            # 2. Sister message in grupal -> forwarded once with Bearer token & [Sala ...] prefix
            status, body, _ = self.req('POST', '/api/sala/messages', {
                'sala': 'grupal',
                'de': 'elemia',
                'texto': 'Hola C.O., mensaje saliente de prueba.',
            }, el_h)
            self.assertEqual(status, 201, body)
            self.assertEqual(len(recorded), 1)
            self.assertEqual(recorded[0]['auth'], 'Bearer test_wa_inbox_secret')
            self.assertEqual(recorded[0]['body']['to'], '5215516469310')
            self.assertTrue(recorded[0]['body']['text'].startswith('[Sala · grupal · ELEMIA]\n'))
            self.assertIn('Hola C.O., mensaje saliente de prueba.', recorded[0]['body']['text'])

            # 3. Nora message in grupal -> filtered (anti-loop guard)
            status, body, _ = self.req('POST', '/api/sala/messages', {
                'sala': 'grupal',
                'de': 'nora',
                'texto': 'Mensaje entrante desde WhatsApp',
            }, no_h)
            self.assertEqual(status, 201, body)
            self.assertEqual(len(recorded), 1)

            # 4. C.O. message in grupal -> filtered
            status, body, _ = self.req('POST', '/api/sala/messages', {
                'sala': 'grupal',
                'de': 'co',
                'texto': 'Mensaje desde navegador C.O.',
            }, co_h)
            self.assertEqual(status, 201, body)
            self.assertEqual(len(recorded), 1)

            # 5. Sister message in private room outside SALA_WA_ROOMS -> filtered
            status, body, _ = self.req('POST', '/api/sala/messages', {
                'sala': 'elemia',
                'de': 'elemia',
                'texto': 'Nota interna en mi sala',
            }, el_h)
            self.assertEqual(status, 201, body)
            self.assertEqual(len(recorded), 1)
        finally:
            mock_server.shutdown()
            mock_server.server_close()
            for k, old in prev.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old


if __name__ == '__main__':
    unittest.main()
