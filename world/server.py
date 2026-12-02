"""ARKAIOS WORLD reference server v0.1 (loopback only, stdlib only).

  python world/server.py serve    --state DIR [--port 4300]
  python world/server.py register --state DIR --type agent --name Codex --alias codex \
                                  --owner "Operador ARKAIOS" --trust core [--capability coding]
  python world/server.py revoke   --state DIR --id ark:local-alpha:3 --reason "..."
  python world/server.py list     --state DIR

register/revoke/list need the server stopped (one writer per state dir).
The access key is printed once by `register`; only its SHA-256 is stored.
"""
import argparse
import hashlib
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from pathlib import Path
import sys
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mail import public_view  # noqa: E402
from state import Rejected  # noqa: E402
from store import World  # noqa: E402
from agents_autonomy import AgentsController  # noqa: E402
from chat_system import init_db as init_chat_db  # noqa: E402
from feedback_system import init_db as init_feedback_db  # noqa: E402
from sala_mcp import build_openapi_spec, handle_mcp_jsonrpc  # noqa: E402
from sala_media_intel import analyze_video_for_agents, post_intel_to_sala  # noqa: E402
from sala_store import (  # noqa: E402
    MEDIA_ID_RE,
    SalaStore,
    VALID_SISTERS,
    _normalize_voice_profile,
    auth_is_enabled,
    authenticate_sala_bearer,
    issue_sala_session_cookie,
    load_sala_keys,
    verify_sala_session_cookie,
)
from visitor_sessions import VisitorSessions  # noqa: E402

HERE = Path(__file__).resolve().parent
DEFAULT_DEFINITION = HERE / 'world.json'
CLIENT_HTML = HERE / 'client' / 'index.html'
SALA_HTML = HERE / 'client' / 'sala.html'
PAGES = {  # extra static files the client serves, with their content type
    '/sala': (SALA_HTML, 'text/html; charset=utf-8'),
    '/world': (CLIENT_HTML, 'text/html; charset=utf-8'),
    '/simulacion': (HERE / 'client' / 'simulacion.html', 'text/html; charset=utf-8'),
    '/sim/apartment-map.js': (HERE / 'client' / 'apartment-map.js', 'application/javascript; charset=utf-8'),
    '/ecosystem': (HERE / 'client' / 'ecosystem-viewer.html', 'text/html; charset=utf-8'),
    '/map': (HERE / 'client' / 'world-map.html', 'text/html; charset=utf-8'),
    '/character-creator': (HERE / 'client' / 'character-creator.html', 'text/html; charset=utf-8'),
}
ASSETS_DIR = HERE / 'client' / 'assets'
ASSET_RE = re.compile(r'^/assets/([a-z_]{1,24})\.(png|webp|mp4)$')
SALA_ASSET_RE = re.compile(r'^/assets/sala/(elemia|nina|chai|nora)/([a-z0-9_-]{1,40})\.(mp4|webp|png|jpg|svg)$')
SALA_MEDIA_RE = re.compile(r'^/api/sala/media/(med_[a-f0-9]{12,32})$')
LOOPBACK = '127.0.0.1'
MAX_BODY = 4096
MAX_SALA_BODY = 16384
MAX_SALA_MSG_BODY = 1024 * 1024
MAX_SALA_MEDIA_BODY = 36 * 1024 * 1024
RATE_WINDOW_S = 10.0
RATE_MAX_ACTIONS = 20
SSE_WAIT_S = 15.0
BOOT_ID = format(time.time_ns(), 'x')
agents_controller = None  # Global reference, set in main()


def client_version() -> str:
    """Changes when the page, any asset or the server process changes: open pages reload."""
    digest = hashlib.sha256(BOOT_ID.encode())
    for path in [CLIENT_HTML, *(page for page, _ in PAGES.values()), *sorted(ASSETS_DIR.glob('*.png'))]:
        if not path.is_file():
            continue
        st = path.stat()
        digest.update(f'{path.name}:{st.st_mtime_ns}:{st.st_size};'.encode())
    return digest.hexdigest()[:16]


class RateLimiter:
    def __init__(self, window: float, limit: int):
        self.window, self.limit = window, limit
        self.hits = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            recent = [t for t in self.hits.get(key, ()) if now - t < self.window]
            if len(recent) >= self.limit:
                self.hits[key] = recent
                return False
            self.hits[key] = recent + [now]
            return True


def _allow_external() -> bool:
    return (os.environ.get('ALLOW_EXTERNAL', '').lower() in ('1', 'true', 'yes')
            or os.environ.get('ENVIRONMENT', '').lower() == 'production'
            or os.environ.get('ARKAIOS_ALLOW_TAILSCALE', '0') == '1')


def make_handler(world: World, port: int, agents_controller: AgentsController = None, sala_store: SalaStore = None):
    allowed_hosts = {f'{LOOPBACK}:{port}', f'localhost:{port}', f'100.89.203.88:{port}', f'100.90.81.75:{port}'}
    allow_external = _allow_external()
    limiter = RateLimiter(RATE_WINDOW_S, RATE_MAX_ACTIONS)
    feedback_limiter = RateLimiter(60.0, 6)
    visitor_sessions = VisitorSessions()
    active_sala_store = sala_store if sala_store is not None else SalaStore(world.state_dir)

    class Handler(BaseHTTPRequestHandler):
        server_version = 'ArkaiosWorld/0.1'
        protocol_version = 'HTTP/1.1'

        def log_message(self, fmt, *args):
            msg = fmt % args
            msg = re.sub(r'([?&](?:token|key)=)[^&\s]+', r'\1***', msg)
            msg = re.sub(r'(/mcp/)[^\s?"]+', r'\1***', msg)
            sys.stderr.write('%s %s\n' % (self.log_date_time_string(), msg))

        def _send_json(self, status: int, body: dict, extra_headers: list[tuple[str, str]] = None) -> None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization, X-Arkaios-Visitor-Session, X-Requested-With')
            if extra_headers:
                for hk, hv in extra_headers:
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(data)

        def _is_local_co_autoauth(self) -> bool:
            if allow_external or os.environ.get('RENDER'):
                return False
            if os.environ.get('SALA_LOCAL_CO_AUTOAUTH', '0') != '1':
                return False
            if self.headers.get('X-Forwarded-For'):
                return False
            return self.client_address[0] in ('127.0.0.1', '::1')

        def _get_sala_cookie_identity(self) -> str | None:
            raw_cookie = self.headers.get('Cookie', '')
            if not raw_cookie:
                return None
            try:
                jar = SimpleCookie()
                jar.load(raw_cookie)
                morsel = jar.get('sala_session')
                if morsel is None:
                    return None
                return verify_sala_session_cookie(morsel.value)
            except Exception:
                return None

        def _authenticate_sala_request(self, allow_local_co: bool = True) -> tuple[str | None, str]:
            who = authenticate_sala_bearer(self.headers.get('Authorization'))
            if who is not None:
                return who, 'bearer'
            cookie_who = self._get_sala_cookie_identity()
            if cookie_who is not None:
                return cookie_who, 'cookie'
            if allow_local_co and self._is_local_co_autoauth():
                return 'co', 'local_auto'
            return None, 'none'

        def _is_https_request(self) -> bool:
            xfp = (self.headers.get('X-Forwarded-Proto') or '').strip().lower()
            if xfp == 'https':
                return True
            return bool(os.environ.get('RENDER'))

        def _error(self, status: int, code: str, message: str) -> None:
            self._send_json(status, {'ok': False, 'error': code, 'message': message})

        def _host_ok(self) -> bool:
            if allow_external:
                return True
            # Blocks DNS-rebinding while permitting loopback and Tailscale CGNAT IP ranges (100.x.x.x)
            host_header = self.headers.get('Host', '')
            host_only = host_header.split(':')[0].strip().lower()
            if (host_header in allowed_hosts or
                host_only in ('127.0.0.1', 'localhost', '100.89.203.88', '100.90.81.75') or
                host_only.startswith('100.')):
                return True
            self._error(HTTPStatus.FORBIDDEN, 'bad_host', 'loopback or tailscale host required')
            return False

        def _auth(self):
            header = self.headers.get('Authorization', '')
            key = header[7:].strip() if header.startswith('Bearer ') else ''
            entity = world.authenticate(key)
            if entity is None:
                self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer arkw_ key required')
            return entity

        def _visitor_auth(self):
            session = visitor_sessions.verify(self.headers.get('X-Arkaios-Visitor-Session', ''))
            if session is None:
                self._error(HTTPStatus.UNAUTHORIZED, 'visitor_login_required',
                            'sign in with Google before publishing public feedback')
            return session

        def do_OPTIONS(self):
            if not self._host_ok():
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization, X-Arkaios-Visitor-Session, X-Requested-With')
            self.send_header('Access-Control-Max-Age', '86400')
            self.send_header('Content-Length', '0')
            self.end_headers()

        def do_GET(self):
            if not self._host_ok():
                return
            url = urlparse(self.path)
            if url.path in ('/', '/index.html'):
                if SALA_HTML.is_file():
                    return self._serve_client(SALA_HTML, 'text/html; charset=utf-8')
                return self._serve_client()
            if url.path == '/login':
                return self._serve_client(HERE / 'client' / 'login.html', 'text/html; charset=utf-8')
            if url.path in PAGES:
                return self._serve_client(*PAGES[url.path])
            if SALA_MEDIA_RE.match(url.path):
                m = SALA_MEDIA_RE.match(url.path)
                return self._serve_sala_media(m.group(1))
            if SALA_ASSET_RE.match(url.path):
                m = SALA_ASSET_RE.match(url.path)
                return self._serve_sala_asset(m.group(1), m.group(2), m.group(3))
            if ASSET_RE.match(url.path):
                m = ASSET_RE.match(url.path)
                return self._serve_asset(m.group(1), m.group(2))
            if url.path == '/openapi.json':
                host = self.headers.get('Host', 'arkaios-world.onrender.com')
                scheme = 'https' if allow_external and not host.startswith(('127.0.0.1', 'localhost')) else 'http'
                return self._send_json(HTTPStatus.OK, build_openapi_spec(f'{scheme}://{host}'))
            if url.path == '/api/sala/state':
                who, _ = self._authenticate_sala_request(allow_local_co=False)
                if who is not None:
                    active_sala_store.touch_presence(who)
                return self._send_json(HTTPStatus.OK, active_sala_store.get_snapshot())
            if url.path == '/api/sala/whoami':
                return self._handle_sala_whoami()
            if url.path == '/api/sala/archives':
                return self._handle_sala_archives_get(parse_qs(url.query))
            if url.path == '/api/sala/private/channels':
                return self._handle_private_channels()
            if url.path == '/api/sala/private/messages':
                return self._handle_private_get(parse_qs(url.query))
            if url.path == '/api/version':
                return self._send_json(HTTPStatus.OK, {'ok': True, 'version': client_version()})
            if url.path == '/api/health':
                return self._send_json(HTTPStatus.OK, world.health())
            if url.path == '/api/world':
                return self._send_json(HTTPStatus.OK, {'ok': True, **world.snapshot()})
            if url.path == '/api/debug/agents':
                if agents_controller:
                    return self._send_json(HTTPStatus.OK, agents_controller.get_debug_state())
                return self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {'ok': False, 'error': 'agents_not_ready'})
            if url.path == '/api/me':
                entity = self._auth()
                if entity:
                    self._send_json(HTTPStatus.OK, {'ok': True, 'entity': entity})
                return
            if url.path == '/api/simulation':
                entity = self._auth()
                if entity:
                    session = world.simulation(entity['id'], parse_qs(url.query).get('session', [''])[0])
                    if session is None:
                        return self._error(HTTPStatus.FORBIDDEN, 'not_player',
                                           'only the two players of that session can read its story')
                    self._send_json(HTTPStatus.OK, {'ok': True, 'session': session})
                return
            if url.path == '/api/inbox':
                entity = self._auth()
                if entity:
                    try:
                        since = int(parse_qs(url.query).get('since', ['0'])[0])
                    except ValueError:
                        return self._error(HTTPStatus.BAD_REQUEST, 'bad_since', 'since must be an integer')
                    self._send_json(HTTPStatus.OK, {'ok': True, **world.inbox(entity['id'], since)})
                return
            if url.path == '/api/events':
                return self._stream(parse_qs(url.query))
            if url.path == '/api/chat/history':
                return self._get_chat_history()
            if url.path == '/api/feedback':
                return self._get_public_feedback()
            if url.path == '/api/feedback/summary':
                return self._get_feedback_summary()
            self._error(HTTPStatus.NOT_FOUND, 'not_found', 'no such route')

        def _handle_google_auth(self):
            try:
                content_len = int(self.headers.get('Content-Length', 0))
                if not 0 < content_len <= MAX_BODY:
                    return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'credential required')
                body = self.rfile.read(content_len).decode('utf-8')
                data = json.loads(body)
                id_token = data.get('id_token', '')
                if (not isinstance(id_token, str) or len(id_token) > 8192 or
                        id_token.count('.') != 2):
                    return self._error(HTTPStatus.BAD_REQUEST, 'invalid_credential', 'Google credential required')
                client_id = os.environ.get('GOOGLE_CLIENT_ID', '')
                if not client_id:
                    return self._error(HTTPStatus.SERVICE_UNAVAILABLE, 'login_unconfigured', 'Google login is not configured')
                try:
                    from google.auth.transport import requests as google_requests
                    from google.oauth2 import id_token as google_id_token
                    class TimedGoogleRequest(google_requests.Request):
                        def __call__(self, *args, **kwargs):
                            kwargs['timeout'] = min(float(kwargs.get('timeout', 5)), 5)
                            return super().__call__(*args, **kwargs)
                    claims = google_id_token.verify_oauth2_token(id_token, TimedGoogleRequest(), client_id)
                except ImportError:
                    return self._error(HTTPStatus.SERVICE_UNAVAILABLE, 'login_unavailable', 'Google verification dependency unavailable')
                except ValueError:
                    return self._error(HTTPStatus.UNAUTHORIZED, 'invalid_credential', 'Google credential could not be verified')
                if claims.get('iss') not in ('accounts.google.com', 'https://accounts.google.com') or not claims.get('sub'):
                    return self._error(HTTPStatus.UNAUTHORIZED, 'invalid_credential', 'unexpected Google identity')
                name = str(claims.get('name') or claims.get('given_name') or 'Visitante').strip()[:40] or 'Visitante'
                session = visitor_sessions.issue(claims['sub'], name)
                return self._send_json(HTTPStatus.OK, {
                    'ok': True,
                    'visitor_session': session,
                    'display_name': name,
                    'message': f'Bienvenido, {name}'
                })
            except Exception as e:
                sys.stderr.write(f'[ERROR] Google auth failed: {str(e)}\n')
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, 'auth_error', str(e))

        def do_POST(self):
            if not self._host_ok():
                return
            parsed_post = urlparse(self.path)
            path = parsed_post.path
            if path == '/api/auth/google':
                return self._handle_google_auth()
            if path == '/mcp' or path.startswith('/mcp/'):
                return self._handle_mcp(parsed_post)
            if path == '/api/sala/status':
                return self._handle_sala_status()
            if path == '/api/sala/profile':
                return self._handle_sala_profile()
            if path == '/api/sala/messages':
                return self._handle_sala_message()
            if path == '/api/sala/read':
                return self._handle_sala_read()
            if path == '/api/sala/typing':
                return self._handle_sala_typing()
            if path == '/api/sala/archive':
                return self._handle_sala_archive()
            if path == '/api/sala/session':
                return self._handle_sala_session_set()
            if path == '/api/sala/session/clear':
                return self._handle_sala_session_clear()
            if path == '/api/sala/media':
                return self._handle_sala_media_upload()
            if path == '/api/sala/video-intel':
                return self._handle_sala_video_intel()
            if path == '/api/sala/tts':
                return self._handle_sala_tts()
            if path == '/api/sala/private/messages':
                return self._handle_private_post()
            if path == '/api/chat/send':
                return self._handle_chat_message()
            if path == '/api/feedback':
                return self._handle_public_feedback()
            if path != '/api/actions':
                return self._error(HTTPStatus.NOT_FOUND, 'not_found', 'no such route')
            entity = self._auth()
            if entity is None:
                return
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body',
                                   f'JSON body of 1-{MAX_BODY} bytes required')
            try:
                action = json.loads(self.rfile.read(length))
                if not isinstance(action, dict):
                    raise ValueError
            except ValueError:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_json', 'body must be a JSON object')
            if not limiter.allow(entity['id']):
                return self._error(HTTPStatus.TOO_MANY_REQUESTS, 'rate_limited',
                                   f'max {RATE_MAX_ACTIONS} actions per {int(RATE_WINDOW_S)}s')
            try:
                events = world.act(entity['id'], action)
            except Rejected as exc:
                return self._error(HTTPStatus.CONFLICT, exc.code, exc.message)
            self._send_json(HTTPStatus.OK, {'ok': True, 'events': events})

        def _handle_mcp(self, parsed_url=None):
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_MEDIA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError('JSON-RPC object required')
                auth_header = self.headers.get('Authorization')
                if not auth_header:
                    api_key = (self.headers.get('X-API-Key') or '').strip()
                    if not api_key and parsed_url is not None:
                        qs = parse_qs(parsed_url.query)
                        api_key = ((qs.get('token') or qs.get('key') or [''])[0]).strip()
                        if not api_key and parsed_url.path.startswith('/mcp/'):
                            api_key = parsed_url.path[5:].strip('/').strip()
                    if api_key:
                        auth_header = 'Bearer ' + api_key
                status_code, resp = handle_mcp_jsonrpc(
                    payload,
                    auth_header,
                    active_sala_store,
                )
                return self._send_json(HTTPStatus(status_code), resp)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._send_json(HTTPStatus.BAD_REQUEST, {
                    'jsonrpc': '2.0',
                    'id': None,
                    'error': {'code': -32700, 'message': f'Parse error: {exc}'},
                })

        def _sala_sister_auth(self):
            if not auth_is_enabled():
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, 'private_bus_unconfigured',
                            'configure SALA_KEY_* environment variables to enable private sister bus')
                return None
            who = authenticate_sala_bearer(self.headers.get('Authorization'))
            if who is None:
                self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid sister Bearer key required')
                return None
            if who not in VALID_SISTERS:
                self._error(HTTPStatus.FORBIDDEN, 'sisters_only', 'private sister channels are for sisters only')
                return None
            return who

        def _handle_private_channels(self):
            who = self._sala_sister_auth()
            if who is None:
                return
            return self._send_json(HTTPStatus.OK, {
                'ok': True,
                'sister': who,
                'channels': active_sala_store.list_private_channels(who),
            })

        def _handle_private_get(self, query):
            who = self._sala_sister_auth()
            if who is None:
                return
            channel = (query.get('channel') or ['hermanas'])[0]
            try:
                limit = int((query.get('limit') or ['100'])[0])
            except ValueError:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_limit', 'limit must be an integer')
            try:
                return self._send_json(HTTPStatus.OK, active_sala_store.get_private_messages(who, channel, limit))
            except PermissionError as exc:
                return self._error(HTTPStatus.FORBIDDEN, 'not_a_member', str(exc))
            except ValueError as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_channel', str(exc))

        def _handle_private_post(self):
            who = self._sala_sister_auth()
            if who is None:
                return
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                res = active_sala_store.post_private_message(
                    sister_id=who,
                    texto=str(data.get('texto') or ''),
                    channel=data.get('channel'),
                    to_sister=data.get('to'),
                )
                return self._send_json(HTTPStatus.CREATED, res)
            except PermissionError as exc:
                return self._error(HTTPStatus.FORBIDDEN, 'not_a_member', str(exc))
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_private_message', str(exc))

        def _handle_sala_whoami(self):
            enabled = auth_is_enabled()
            if not enabled:
                return self._send_json(HTTPStatus.OK, {
                    'ok': True,
                    'auth_enabled': False,
                    'identity': 'co',
                    'is_co': True,
                    'can_archive': True,
                    'auth_mode': 'open',
                    'local_auto': self._is_local_co_autoauth(),
                })
            who, mode = self._authenticate_sala_request(allow_local_co=True)
            return self._send_json(HTTPStatus.OK, {
                'ok': True,
                'auth_enabled': True,
                'identity': who,
                'is_co': who == 'co',
                'can_archive': who == 'co' or who in VALID_SISTERS,
                'auth_mode': mode,
                'local_auto': mode == 'local_auto',
            })

        def _handle_sala_session_set(self):
            length = int(self.headers.get('Content-Length') or 0)
            if length > MAX_SALA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            raw_key = ''
            if length > 0:
                try:
                    data = json.loads(self.rfile.read(length))
                    if isinstance(data, dict):
                        raw_key = str(data.get('key') or '').strip()
                except (ValueError, json.JSONDecodeError) as exc:
                    return self._error(HTTPStatus.BAD_REQUEST, 'bad_json', str(exc))
            if not raw_key:
                auth_h = self.headers.get('Authorization') or ''
                if auth_h.startswith('Bearer '):
                    raw_key = auth_h[7:].strip()
            if not auth_is_enabled():
                return self._send_json(HTTPStatus.OK, {'ok': True, 'auth_enabled': False, 'identity': 'co', 'is_co': True})
            who = authenticate_sala_bearer(f'Bearer {raw_key}') if raw_key else None
            if who is None:
                return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key required')
            token_val = issue_sala_session_cookie(who, ttl_seconds=31536000)
            if self._is_https_request():
                cookie_hdr = f'sala_session={token_val}; Max-Age=31536000; Path=/; HttpOnly; Secure; SameSite=None; Partitioned'
            else:
                cookie_hdr = f'sala_session={token_val}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Lax'
            return self._send_json(
                HTTPStatus.OK,
                {'ok': True, 'auth_enabled': True, 'identity': who, 'is_co': who == 'co', 'cookie_set': True},
                extra_headers=[('Set-Cookie', cookie_hdr)],
            )

        def _handle_sala_session_clear(self):
            if self._is_https_request():
                cookie_hdr = 'sala_session=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=None; Partitioned'
            else:
                cookie_hdr = 'sala_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax'
            return self._send_json(HTTPStatus.OK, {'ok': True, 'cleared': True}, extra_headers=[('Set-Cookie', cookie_hdr)])

        def _handle_sala_media_upload(self):
            actor = 'co'
            if auth_is_enabled():
                who, _ = self._authenticate_sala_request(allow_local_co=True)
                if who is None:
                    return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key or session required')
                actor = who
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_MEDIA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'media payload too large')
            ct = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            try:
                if ct == 'application/json' or not ct:
                    data = json.loads(self.rfile.read(length))
                    if not isinstance(data, dict):
                        raise ValueError('JSON object required')
                    res = active_sala_store.save_media(
                        data_base64=str(data.get('data_base64') or data.get('data') or ''),
                        mime=str(data.get('mime') or ''),
                        uploaded_by=actor,
                        filename=data.get('filename') or data.get('name'),
                        kind=data.get('kind'),
                        duration_s=data.get('duration_s'),
                    )
                else:
                    raw_bytes = self.rfile.read(length)
                    raw_fn = unquote(self.headers.get('X-Filename') or '').strip()
                    kind_hdr = (self.headers.get('X-Kind') or '').strip() or None
                    dur_hdr = self.headers.get('X-Duration')
                    dur_val = float(dur_hdr) if dur_hdr else None
                    res = active_sala_store.save_media(
                        mime=ct,
                        uploaded_by=actor,
                        filename=raw_fn or None,
                        kind=kind_hdr,
                        duration_s=dur_val,
                        raw_bytes=raw_bytes,
                    )
                return self._send_json(HTTPStatus.CREATED, res)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_sala_media', str(exc))

        def _handle_sala_video_intel(self):
            actor = 'co'
            if auth_is_enabled():
                who, _ = self._authenticate_sala_request(allow_local_co=True)
                if who is None:
                    return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key or session required')
                actor = who
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                intel = analyze_video_for_agents(
                    active_sala_store,
                    actor=actor,
                    url=data.get('url'),
                    media_id=data.get('media_id'),
                    extract_audio=bool(data.get('extract_audio', True)),
                    keep_video=bool(data.get('keep_video', False)),
                    transcribe=bool(data.get('transcribe', True)),
                )
                post_sala = str(data.get('post_to_sala') or '').strip().lower()
                if post_sala:
                    msg_res = post_intel_to_sala(
                        active_sala_store,
                        intel,
                        sala=post_sala,
                        actor=actor,
                        texto=str(data.get('texto') or ''),
                    )
                    intel['posted_message'] = msg_res.get('message')
                return self._send_json(HTTPStatus.OK, intel)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_video_intel', str(exc))

        def _serve_sala_media(self, media_id: str):
            found = active_sala_store.get_media(media_id)
            if found is None:
                return self._error(HTTPStatus.NOT_FOUND, 'not_found', 'no such media')
            data, mime, filename = found
            total = len(data)
            safe_dl_name = re.sub(r'[^\w.\- ]+', '_', str(filename or media_id)).strip() or media_id
            is_inline_media = str(mime).startswith(('image/', 'audio/', 'video/'))
            range_hdr = self.headers.get('Range')
            if range_hdr and range_hdr.startswith('bytes='):
                try:
                    spec = range_hdr[6:].split(',', 1)[0].strip()
                    start_s, end_s = spec.split('-', 1)
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else total - 1
                    if start < 0 or end >= total or start > end:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header('Content-Range', f'bytes */{total}')
                        self.end_headers()
                        return
                    chunk = data[start:end + 1]
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self.send_header('Content-Type', mime)
                    self.send_header('Content-Range', f'bytes {start}-{end}/{total}')
                    self.send_header('Content-Length', str(len(chunk)))
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Cache-Control', 'public, max-age=31536000, immutable')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.send_header('X-Content-Type-Options', 'nosniff')
                    if not is_inline_media:
                        self.send_header('Content-Disposition', f'attachment; filename="{safe_dl_name}"')
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                except Exception:
                    pass

            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(total))
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Cache-Control', 'public, max-age=31536000, immutable')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if not is_inline_media:
                self.send_header('Content-Disposition', f'attachment; filename="{safe_dl_name}"')
            self.end_headers()
            self.wfile.write(data)

        def _handle_sala_tts(self):
            actor = 'nina'
            if auth_is_enabled():
                who, _ = self._authenticate_sala_request(allow_local_co=True)
                if who is None:
                    return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key or session required')
                actor = who
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                texto = str(data.get('texto') or '').strip()
                if not texto:
                    raise ValueError('texto is required')
                voice_for = str(data.get('voice_for') or data.get('sister') or actor).strip().lower()
                voice_override = data.get('voice') if isinstance(data.get('voice'), dict) else None
                profile = _normalize_voice_profile(
                    voice_override,
                    voice_for,
                    existing=active_sala_store.get_voice_profile(voice_for),
                )
                media = active_sala_store.synthesize_tts(texto, voice_for, voice_override=voice_override)
                if media is None:
                    return self._send_json(HTTPStatus.OK, {
                        'ok': False,
                        'fallback': 'browser_tts',
                        'voice_for': voice_for,
                        'voice_profile': profile,
                        'message': 'TTS neuronal no disponible en servidor; usar voz integrada del navegador.',
                    })
                return self._send_json(HTTPStatus.CREATED, {
                    'ok': True,
                    'media': media,
                    'voice_for': voice_for,
                    'voice_profile': profile,
                })
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_sala_tts', str(exc))

        def _handle_sala_archive(self):
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                actor = 'co'
                if auth_is_enabled():
                    who, _ = self._authenticate_sala_request(allow_local_co=True)
                    if who is None:
                        return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key required')
                    if who != 'co':
                        if who not in VALID_SISTERS:
                            return self._error(HTTPStatus.FORBIDDEN, 'forbidden', 'only C.O. or sisters under C.O. order can archive')
                        if not bool(data.get('orden_co')):
                            return self._error(
                                HTTPStatus.FORBIDDEN,
                                'orden_co_required',
                                'sisters can only archive under explicit C.O. order (orden_co: true)',
                            )
                    actor = who
                res = active_sala_store.archive_messages(
                    sala=str(data.get('sala') or 'grupal'),
                    archived_by=actor,
                    motivo=data.get('motivo'),
                )
                return self._send_json(HTTPStatus.OK, res)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_sala_archive', str(exc))

        def _handle_sala_archives_get(self, query):
            if auth_is_enabled():
                who, _ = self._authenticate_sala_request(allow_local_co=True)
                if who is None:
                    return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key required')
                if who != 'co' and who not in VALID_SISTERS:
                    return self._error(HTTPStatus.FORBIDDEN, 'forbidden', 'unauthorized identity')
            archive_id = ((query.get('id') or [''])[0]).strip()
            if archive_id:
                try:
                    doc = active_sala_store.get_archive(archive_id)
                except ValueError as exc:
                    return self._error(HTTPStatus.BAD_REQUEST, 'bad_archive_id', str(exc))
                if doc is None:
                    return self._error(HTTPStatus.NOT_FOUND, 'archive_not_found', 'archive not found')
                return self._send_json(HTTPStatus.OK, {'ok': True, 'backend': active_sala_store.backend, 'archive': doc})
            sala = ((query.get('sala') or [''])[0]).strip() or None
            try:
                limit = int((query.get('limit') or ['30'])[0])
            except ValueError:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_limit', 'limit must be an integer')
            try:
                return self._send_json(HTTPStatus.OK, active_sala_store.list_archives(sala=sala, limit=limit))
            except ValueError as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_sala', str(exc))

        def _handle_sala_read(self):
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                reader = str(data.get('reader') or '').strip().lower()
                if auth_is_enabled():
                    who, _ = self._authenticate_sala_request(allow_local_co=True)
                    if who is None:
                        return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key required')
                    if who not in VALID_SISTERS:
                        return self._error(HTTPStatus.FORBIDDEN, 'sisters_only', 'only sisters send read receipts')
                    if reader and reader != who:
                        return self._error(HTTPStatus.FORBIDDEN, 'identity_mismatch', 'cannot mark read as another sister')
                    reader = who
                res = active_sala_store.mark_read(
                    sala=str(data.get('sala') or 'grupal'),
                    reader=reader,
                )
                return self._send_json(HTTPStatus.OK, res)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_sala_read', str(exc))

        def _handle_sala_typing(self):
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                actor = str(data.get('actor') or data.get('de') or 'co').strip().lower()
                if auth_is_enabled():
                    who, _ = self._authenticate_sala_request(allow_local_co=True)
                    if who is None:
                        return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key required')
                    if who != 'co':
                        actor = who
                res = active_sala_store.set_typing(
                    sala=str(data.get('sala') or 'grupal'),
                    actor=actor,
                    typing=bool(data.get('typing', True)),
                    note=data.get('note'),
                )
                return self._send_json(HTTPStatus.OK, res)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_sala_typing', str(exc))

        def _handle_sala_profile(self):
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= 262144:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                sister = str(data.get('sister') or '').strip().lower()
                if auth_is_enabled():
                    who, _ = self._authenticate_sala_request(allow_local_co=True)
                    if who is None:
                        return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key required')
                    if who != 'co' and who != sister:
                        return self._error(HTTPStatus.FORBIDDEN, 'identity_mismatch', 'each sister updates her own profile')
                    if not sister and who in VALID_SISTERS:
                        sister = who
                res = active_sala_store.update_profile(
                    sister_id=sister,
                    poster=data.get('poster'),
                    rol=data.get('rol'),
                    color=data.get('color'),
                    emotions=data.get('emotions'),
                    remove_emotions=data.get('remove_emotions'),
                    voice=data.get('voice'),
                )
                return self._send_json(HTTPStatus.OK, res)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_sala_profile', str(exc))

        def _handle_sala_status(self):
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                sister = str(data.get('sister') or '').strip().lower()
                if auth_is_enabled():
                    who, _ = self._authenticate_sala_request(allow_local_co=True)
                    if who is None:
                        return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key required')
                    if who != 'co' and who != sister:
                        return self._error(HTTPStatus.FORBIDDEN, 'identity_mismatch', 'each sister updates her own status')
                res = active_sala_store.update_status(
                    sister_id=sister,
                    etiqueta=str(data.get('etiqueta') or ''),
                    color=data.get('color'),
                    modo=str(data.get('modo') or 'libre'),
                    detalle=data.get('detalle'),
                    video=data.get('video'),
                    announce=bool(data.get('announce', True)),
                )
                return self._send_json(HTTPStatus.OK, res)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_sala_status', str(exc))

        def _handle_sala_message(self):
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_SALA_MSG_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('JSON object required')
                sender = str(data.get('de') or '').strip().lower()
                if auth_is_enabled():
                    who, _ = self._authenticate_sala_request(allow_local_co=True)
                    if who is None:
                        return self._error(HTTPStatus.UNAUTHORIZED, 'unauthorized', 'valid Bearer key required')
                    if sender and sender != who:
                        return self._error(HTTPStatus.FORBIDDEN, 'identity_mismatch', 'cannot post as another identity')
                    sender = who
                res = active_sala_store.post_message(
                    sala=str(data.get('sala') or 'grupal'),
                    de=sender or 'co',
                    texto=str(data.get('texto') or ''),
                    nombre=data.get('nombre'),
                    attachments=data.get('attachments'),
                    image_url=data.get('image_url'),
                    audio_url=data.get('audio_url'),
                    video_url=data.get('video_url'),
                    file_url=data.get('file_url'),
                    generate_audio=bool(data.get('generate_audio', False)),
                    auto_detect_links=bool(data.get('auto_detect_links', True)),
                )
                return self._send_json(HTTPStatus.CREATED, res)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_sala_message', str(exc))

        def _handle_chat_message(self):
            entity = self._auth()
            if entity is None:
                return
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                data = json.loads(self.rfile.read(length))
                msg = data.get('message', '').strip()
                chat_type = data.get('type', 'chat')
                if not msg:
                    return self._error(HTTPStatus.BAD_REQUEST, 'empty_message', 'message required')
                from chat_system import ChatMessage, save_message
                chat_msg = ChatMessage(entity['id'], entity.get('display_name', 'Unknown'), msg, chat_type)
                save_message(chat_msg)
                self._send_json(HTTPStatus.OK, {'ok': True, 'msg_id': chat_msg.id})
            except Exception as e:
                return self._error(HTTPStatus.BAD_REQUEST, 'chat_error', str(e))

        def _handle_public_feedback(self):
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_BODY:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'bad_body', 'body too large')
            try:
                # Always consume the request body before returning an error.  The
                # HTTP/1.1 connection can otherwise misparse it as a new request.
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('invalid_payload')
                # Keep the public feedback surface local by default.  A deployment
                # must consciously opt in instead of becoming a spam endpoint.
                feedback_default = '1' if os.environ.get('ENVIRONMENT', '').lower() == 'production' else '0'
                if allow_external and os.environ.get('ARKAIOS_PUBLIC_FEEDBACK', feedback_default) != '1':
                    return self._error(HTTPStatus.FORBIDDEN, 'feedback_disabled',
                                       'public feedback is not enabled for this deployment')
                if not feedback_limiter.allow(self.client_address[0]):
                    return self._error(HTTPStatus.TOO_MANY_REQUESTS, 'rate_limited',
                                       'try again in a minute')
                visitor = self._visitor_auth()
                if visitor is None:
                    return
                from feedback_system import create_feedback
                record = create_feedback(visitor['name'], data.get('category'), data.get('message'))
                self._send_json(HTTPStatus.CREATED, {'ok': True, 'feedback': record})
            except (ValueError, json.JSONDecodeError):
                return self._error(HTTPStatus.BAD_REQUEST, 'invalid_feedback',
                                   'a visible name, category, and short message are required')

        def _get_public_feedback(self):
            try:
                from feedback_system import get_public_feedback
                self._send_json(HTTPStatus.OK, {'ok': True, 'feedback': get_public_feedback()})
            except Exception as exc:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, 'feedback_error', str(exc))

        def _get_feedback_summary(self):
            entity = self._auth()
            if entity is None:
                return
            if entity.get('type') != 'agent':
                return self._error(HTTPStatus.FORBIDDEN, 'agent_only',
                                   'only registered agents can request the feedback summary')
            from feedback_system import feedback_summary
            self._send_json(HTTPStatus.OK, {'ok': True, 'summary': feedback_summary()})

        def _serve_client(self, path=CLIENT_HTML, content_type='text/html; charset=utf-8'):
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            if path.name == 'login.html':
                csp = ("default-src 'self'; "
                       "style-src 'self' 'unsafe-inline' https://accounts.google.com; "
                       "script-src 'self' 'unsafe-inline' https://accounts.google.com; "
                       "frame-src https://accounts.google.com; "
                       "connect-src 'self' https://accounts.google.com; "
                       "frame-ancestors 'none'")
            elif path.name == 'sala.html':
                csp = ("default-src 'self'; img-src 'self' data: https:; media-src 'self' blob: https:; "
                       "frame-src https://www.youtube-nocookie.com https://www.youtube.com https://www.facebook.com https://web.facebook.com; "
                       "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                       "font-src 'self' https://fonts.gstatic.com; "
                       "script-src 'self' 'unsafe-inline'; "
                       "frame-ancestors *")
            else:
                csp = ("default-src 'self'; media-src 'self'; style-src 'self' 'unsafe-inline'; "
                       "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            self.send_header('Content-Security-Policy', csp)
            self.end_headers()
            self.wfile.write(data)

        def _serve_sala_asset(self, sister: str, name: str, ext: str):
            path = ASSETS_DIR / 'sala' / sister / f'{name}.{ext}'
            if not path.is_file():
                return self._error(HTTPStatus.NOT_FOUND, 'not_found', 'no such sala asset')
            st = path.stat()
            size = st.st_size
            etag = f'"{st.st_mtime_ns:x}-{size:x}"'
            mime = {
                'mp4': 'video/mp4',
                'webp': 'image/webp',
                'png': 'image/png',
                'jpg': 'image/jpeg',
                'svg': 'image/svg+xml',
            }.get(ext, 'application/octet-stream')

            range_header = self.headers.get('Range')
            if range_header and range_header.startswith('bytes='):
                try:
                    spec = range_header[6:].split(',')[0].strip()
                    start_s, end_s = spec.split('-', 1)
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else size - 1
                    start = max(0, min(start, size - 1))
                    end = max(start, min(end, size - 1))
                    length = end - start + 1
                    with path.open('rb') as fh:
                        fh.seek(start)
                        chunk = fh.read(length)
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self.send_header('Content-Type', mime)
                    self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
                    self.send_header('Content-Length', str(len(chunk)))
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Cache-Control', 'public, max-age=3600')
                    self.send_header('ETag', etag)
                    self.send_header('X-Content-Type-Options', 'nosniff')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                except Exception:
                    pass

            if self.headers.get('If-None-Match') == etag:
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header('ETag', etag)
                self.send_header('Cache-Control', 'public, max-age=3600')
                self.end_headers()
                return

            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Cache-Control', 'public, max-age=3600')
            self.send_header('ETag', etag)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(data)

        def _serve_asset(self, name, ext='png'):
            path = ASSETS_DIR / f'{name}.{ext}'
            if not path.is_file():
                return self._error(HTTPStatus.NOT_FOUND, 'not_found', 'no such asset')
            st = path.stat()
            etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
            if self.headers.get('If-None-Match') == etag:
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header('ETag', etag)
                self.send_header('Cache-Control', 'no-cache')
                self.end_headers()
                return
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            mime = {'webp': 'image/webp', 'mp4': 'video/mp4'}.get(ext, 'image/png')
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('ETag', etag)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(data)

        def _stream(self, query):
            try:
                seq = int(query.get('since', ['0'])[0])
            except ValueError:
                return self._error(HTTPStatus.BAD_REQUEST, 'bad_since', 'since must be an integer')
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            try:
                while not self.server.stopping:
                    batch = world.events_after(seq, SSE_WAIT_S)
                    if not batch:
                        self.wfile.write(b': keep-alive\n\n')
                    for event in batch:
                        payload = json.dumps(public_view(event), ensure_ascii=False)
                        self.wfile.write(f'id: {event["seq"]}\ndata: {payload}\n\n'.encode('utf-8'))
                        seq = event['seq']
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _get_chat_history(self):
            try:
                from chat_system import get_recent_messages
                messages = get_recent_messages(limit=50)
                self._send_json(HTTPStatus.OK, {'ok': True, 'messages': messages})
            except Exception as e:
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, 'chat_error', str(e))

    return Handler


def serve(world: World, port: int, host: str = None, agents_controller: AgentsController = None, sala_store: SalaStore = None) -> ThreadingHTTPServer:
    bind_host = host if host is not None else ('0.0.0.0' if _allow_external() else LOOPBACK)
    httpd = ThreadingHTTPServer((bind_host, port), make_handler(world, port, agents_controller, sala_store))
    httpd.daemon_threads = True
    httpd.stopping = False
    return httpd


def stop(httpd: ThreadingHTTPServer, world: World) -> None:
    httpd.stopping = True
    with world.cond:
        world.cond.notify_all()
    httpd.shutdown()
    httpd.server_close()


def ensure_base_citizens(world: World) -> None:
    """Ensure base 4 citizens exist (for Render cold-start)."""
    snapshot = world.snapshot()
    entities = snapshot.get('entities', {})

    base_citizens = {
        'Arkaios': {'type': 'human', 'owner': 'Arkaios', 'trust': 'core'},
        'Codex': {'type': 'agent', 'owner': 'Arkaios', 'trust': 'core', 'caps': ['coding', 'orchestration']},
        'ELEMIA': {'type': 'agent', 'owner': 'Arkaios', 'trust': 'core', 'caps': ['graphics']},
        'NINA': {'type': 'agent', 'owner': 'Arkaios', 'trust': 'core', 'caps': ['monitoring']},
        'Chai-Gati-Pet': {'type': 'agent', 'owner': 'Arkaios', 'trust': 'trusted',
                          'caps': ['orchestration', 'governance', 'custody', 'memory']},
    }

    for name, cfg in base_citizens.items():
        # Check if citizen exists
        entity_list = list(entities.values()) if isinstance(entities, dict) else (entities if isinstance(entities, list) else [])
        exists = any(e.get('display_name') == name for e in entity_list)
        if not exists:
            try:
                entity, key = world.register({
                    'type': cfg['type'],
                    'display_name': name,
                    'owner': cfg['owner'],
                    'aliases': [name.lower()],
                    'trust_level': cfg['trust'],
                    'capabilities': cfg.get('caps', [])
                })
                sys.stderr.write(f'[BOOT] Registered {name}: {entity["id"]}\n')
            except Exception as e:
                sys.stderr.write(f'[BOOT] Failed to register {name}: {e}\n')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='ARKAIOS WORLD reference server')
    sub = parser.add_subparsers(dest='cmd', required=True)
    for name in ('serve', 'register', 'revoke', 'list'):
        p = sub.add_parser(name)
        p.add_argument('--state', required=True, type=Path)
        p.add_argument('--world', type=Path, default=DEFAULT_DEFINITION)
        if name == 'serve':
            default_port = int(os.environ.get('PORT') or os.environ.get('WORLD_PORT') or 4300)
            p.add_argument('--port', type=int, default=default_port)
            p.add_argument('--host', default=None)
        if name == 'register':
            p.add_argument('--type', required=True, choices=['agent', 'human'])
            p.add_argument('--name', required=True)
            p.add_argument('--owner', required=True)
            p.add_argument('--alias', action='append', default=[])
            p.add_argument('--trust', default='sandboxed', choices=['sandboxed', 'trusted', 'core'])
            p.add_argument('--provider', default='')
            p.add_argument('--capability', action='append', default=[])
            p.add_argument('--memory-ref', default='')
            p.add_argument('--house', default='')
            p.add_argument('--lineage-root', default='')
            p.add_argument('--legacy-version', default='')
            p.add_argument('--recovery-ref', action='append', default=[])
        if name == 'revoke':
            p.add_argument('--id', required=True)
            p.add_argument('--reason', required=True)
    args = parser.parse_args(argv)

    world = World(args.state, args.world)
    try:
        if args.cmd == 'serve':
            ensure_base_citizens(world)
            init_chat_db()
            init_feedback_db()
            bind_host = args.host if args.host is not None else ('0.0.0.0' if _allow_external() else LOOPBACK)

            # Create and start agents controller
            global agents_controller
            agents_controller = AgentsController(
                world_state_getter=lambda: world.snapshot(),
                action_executor=lambda eid, act: world.act(eid, act)
            )
            agents_controller.start()

            httpd = serve(world, args.port, bind_host, agents_controller)
            sys.stderr.write(f'ARKAIOS WORLD on http://{bind_host}:{args.port} (seq {world.state.seq})\n')
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                agents_controller.stop()
                stop(httpd, world)
        elif args.cmd == 'register':
            entity, key = world.register({
                'type': args.type, 'display_name': args.name, 'owner': args.owner,
                'aliases': args.alias, 'trust_level': args.trust, 'provider': args.provider,
                'capabilities': args.capability, 'memory_ref': args.memory_ref,
                'house_id': args.house, 'lineage_root': args.lineage_root,
                'legacy_version': args.legacy_version, 'recovery_refs': args.recovery_ref})
            json.dump({'entity': entity, 'key': key,
                       'note': 'Key shown once. Store it in an environment variable.'},
                      sys.stdout, ensure_ascii=False, indent=1)
            sys.stdout.write('\n')
        elif args.cmd == 'revoke':
            world.revoke(args.id, args.reason)
            sys.stdout.write(f'revoked {args.id}\n')
        elif args.cmd == 'list':
            json.dump(world.snapshot()['entities'], sys.stdout, ensure_ascii=False, indent=1)
            sys.stdout.write('\n')
    except Rejected as exc:
        sys.stderr.write(f'rejected: {exc.code}: {exc.message}\n')
        return 2
    finally:
        world.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
