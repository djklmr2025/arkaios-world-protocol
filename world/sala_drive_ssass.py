"""Google Drive SSASS Cloud Storage adapter for Sala de las Hermanas.

Zero extra pip dependencies beyond google-auth (already in world/requirements.txt).
NEVER prints, logs, or returns any credential, token, or private key values.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request
import uuid

DEFAULT_SSASS_FOLDER_ID = '1y6n-KnrE3jwzSPT4GBOwvVH2SUULxnqF'
DRIVE_SCOPES = ['https://www.googleapis.com/auth/drive']
DRIVE_FILE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{8,128}$')
FOLDER_ID_RE = re.compile(r'^[A-Za-z0-9_-]{8,128}$')

LOCAL_DEFAULT_TOKEN_FILE = Path(r'C:\Ruta\_PRIVADO\token_arkaios_drive.json')
LOCAL_DEFAULT_SA_FILE = Path(r'C:\Ruta\_PRIVADO\sunlit-amulet-508223-e4-a2ddb7954134.json')


class DriveSSASSError(RuntimeError):
    """Raised when Google Drive SSASS upload or download fails."""


class DriveSSASSClient:
    """Thread-safe Google Drive v3 client using OAuth refresh or Service Account credentials."""

    def __init__(self, folder_id: str | None = None):
        raw_folder = (
            folder_id
            or os.environ.get('SALA_DRIVE_FOLDER_ID')
            or os.environ.get('SSASS_DRIVE_FOLDER_ID')
            or DEFAULT_SSASS_FOLDER_ID
        ).strip()
        self.folder_id = raw_folder if FOLDER_ID_RE.match(raw_folder) else DEFAULT_SSASS_FOLDER_ID

    def _is_disabled(self) -> bool:
        val = (os.environ.get('SALA_DRIVE_ENABLED') or '').strip().lower()
        return val in ('0', 'false', 'off', 'no')

    def _detect_source(self) -> tuple[str, object]:
        if self._is_disabled():
            return 'disabled', None

        sa_raw = (os.environ.get('SALA_DRIVE_SA_JSON') or '').strip()
        if sa_raw:
            return 'env_sa_json', sa_raw

        cid = (os.environ.get('EDU_DRIVE_CLIENT_ID') or '').strip()
        csec = (os.environ.get('EDU_DRIVE_CLIENT_SECRET') or '').strip()
        rtok = (os.environ.get('EDU_DRIVE_REFRESH_TOKEN') or '').strip()
        if cid and csec and rtok:
            return 'env_oauth', {'client_id': cid, 'client_secret': csec, 'refresh_token': rtok}

        tok_env = (os.environ.get('SALA_DRIVE_TOKEN_FILE') or '').strip()
        if tok_env and Path(tok_env).is_file():
            return 'token_file', Path(tok_env)
        if LOCAL_DEFAULT_TOKEN_FILE.is_file():
            return 'local_token_file', LOCAL_DEFAULT_TOKEN_FILE

        sa_env = (os.environ.get('SALA_DRIVE_SA_FILE') or '').strip()
        if sa_env and Path(sa_env).is_file():
            return 'sa_file', Path(sa_env)
        if LOCAL_DEFAULT_SA_FILE.is_file():
            return 'local_sa_file', LOCAL_DEFAULT_SA_FILE

        return 'unconfigured', None

    def is_configured(self) -> bool:
        mode, _ = self._detect_source()
        return mode not in ('disabled', 'unconfigured')

    def status(self) -> dict:
        mode, _ = self._detect_source()
        return {
            'configured': mode not in ('disabled', 'unconfigured'),
            'mode': mode,
            'folder_id': self.folder_id,
        }

    def _get_access_token(self) -> str:
        mode, payload = self._detect_source()
        if mode in ('disabled', 'unconfigured'):
            raise DriveSSASSError('Google Drive SSASS is not configured or is disabled')

        try:
            from google.auth.transport.requests import Request  # type: ignore
            from google.oauth2.credentials import Credentials  # type: ignore
            from google.oauth2 import service_account  # type: ignore
        except ImportError as exc:
            raise DriveSSASSError('google-auth dependency is missing') from exc

        if mode == 'env_sa_json':
            raw = str(payload)
            if not raw.lstrip().startswith('{'):
                raw = base64.b64decode(raw).decode('utf-8')
            info = json.loads(raw)
            creds = service_account.Credentials.from_service_account_info(info, scopes=DRIVE_SCOPES)
        elif mode == 'env_oauth':
            cfg = dict(payload)  # type: ignore[arg-type]
            creds = Credentials(
                token=None,
                refresh_token=cfg['refresh_token'],
                token_uri='https://oauth2.googleapis.com/token',
                client_id=cfg['client_id'],
                client_secret=cfg['client_secret'],
                scopes=DRIVE_SCOPES,
            )
        elif mode in ('token_file', 'local_token_file'):
            creds = Credentials.from_authorized_user_file(str(payload), DRIVE_SCOPES)
        elif mode in ('sa_file', 'local_sa_file'):
            creds = service_account.Credentials.from_service_account_file(str(payload), scopes=DRIVE_SCOPES)
        else:
            raise DriveSSASSError('unsupported credential mode')

        if not creds.valid or not creds.token:
            creds.refresh(Request())
        if not creds.token:
            raise DriveSSASSError('failed to obtain Google Drive access token')
        return str(creds.token)

    def upload_bytes(
        self,
        data: bytes,
        filename: str,
        mime: str,
        folder_id: str | None = None,
    ) -> dict:
        if not data:
            raise DriveSSASSError('cannot upload empty bytes')
        target_folder = (folder_id or self.folder_id or '').strip()
        if not FOLDER_ID_RE.match(target_folder):
            raise DriveSSASSError('invalid Drive folder ID')

        token = self._get_access_token()
        boundary = f'arkaios_ssass_{uuid.uuid4().hex}'
        metadata = json.dumps({
            'name': str(filename or 'archivo')[:120],
            'parents': [target_folder],
        }, ensure_ascii=False).encode('utf-8')

        safe_mime = re.sub(r'[\r\n;]+', '', str(mime or 'application/octet-stream')).strip() or 'application/octet-stream'
        body = b''.join([
            f'--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n'.encode('utf-8'),
            metadata,
            f'\r\n--{boundary}\r\nContent-Type: {safe_mime}\r\n\r\n'.encode('utf-8'),
            data,
            f'\r\n--{boundary}--\r\n'.encode('utf-8'),
        ])

        url = (
            'https://www.googleapis.com/upload/drive/v3/files'
            '?uploadType=multipart&supportsAllDrives=true&fields=id,name,webViewLink,size'
        )
        req = urllib.request.Request(
            url,
            data=body,
            method='POST',
            headers={
                'Authorization': f'Bearer {token}',
                'Content-Type': f'multipart/related; boundary={boundary}',
                'Content-Length': str(len(body)),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                parsed = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            detail = exc.read(300).decode('utf-8', errors='replace')
            raise DriveSSASSError(f'Drive upload HTTP {exc.code}: {detail}') from exc
        except Exception as exc:
            raise DriveSSASSError(f'Drive upload error: {type(exc).__name__}') from exc

        file_id = str(parsed.get('id') or '').strip()
        if not file_id:
            raise DriveSSASSError('Drive upload succeeded without returning file id')

        return {
            'file_id': file_id,
            'name': str(parsed.get('name') or filename),
            'web_view_link': str(parsed.get('webViewLink') or f'https://drive.google.com/file/d/{file_id}/view'),
            'size': int(parsed.get('size') or len(data)),
        }

    def download_bytes(self, file_id: str) -> bytes:
        fid = str(file_id or '').strip()
        if not DRIVE_FILE_ID_RE.match(fid):
            raise DriveSSASSError('invalid Drive file_id')
        token = self._get_access_token()
        url = f'https://www.googleapis.com/drive/v3/files/{fid}?alt=media&supportsAllDrives=true'
        req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raise DriveSSASSError(f'Drive download HTTP {exc.code}') from exc
        except Exception as exc:
            raise DriveSSASSError(f'Drive download error: {type(exc).__name__}') from exc
