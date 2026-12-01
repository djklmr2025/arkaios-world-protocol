"""YouTube / Facebook link intelligence, audio-video separation, and agent brief translator.

Provides SSRF-safe YouTube & Facebook parsing, automatic chat link detection,
oEmbed/OpenGraph metadata, optional yt-dlp + ffmpeg audio/video extraction,
and optional Whisper transcription for AI sisters/agents.
"""

from __future__ import annotations

import html as html_lib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid

YOUTUBE_HOSTS = frozenset({
    'youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be', 'music.youtube.com',
})
FACEBOOK_HOSTS = frozenset({
    'facebook.com', 'www.facebook.com', 'm.facebook.com', 'web.facebook.com', 'fb.watch', 'fb.com',
})
YOUTUBE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{6,20}$')
URL_SCAN_RE = re.compile(r'https://[^\s<>"\']+', re.IGNORECASE)
LOCAL_BUS_ENV = Path(r'C:\ARKAIOS\arkaios-agent-chat\.env')


def parse_video_url(url: str | None) -> dict | None:
    """Validate and normalize a YouTube or Facebook HTTPS URL (SSRF-safe allowlist)."""
    raw = str(url or '').strip()
    if not raw or len(raw) > 2048:
        return None
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return None

    if parsed.scheme.lower() != 'https' or parsed.username or parsed.password:
        return None
    host = (parsed.hostname or '').lower()
    if not host:
        return None

    if host in YOUTUBE_HOSTS:
        video_id = ''
        path = parsed.path or ''
        if host == 'youtu.be':
            seg = path.strip('/').split('/')[0]
            video_id = seg
        else:
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get('v'):
                video_id = qs['v'][0]
            else:
                parts = [p for p in path.split('/') if p]
                if len(parts) >= 2 and parts[0] in ('shorts', 'live', 'embed', 'v'):
                    video_id = parts[1]
        if not YOUTUBE_ID_RE.match(video_id):
            return None
        canonical = f'https://www.youtube.com/watch?v={video_id}'
        return {
            'platform': 'youtube',
            'video_id': video_id,
            'canonical_url': canonical,
            'embed_url': f'https://www.youtube-nocookie.com/embed/{video_id}',
            'thumbnail_url': f'https://i.ytimg.com/vi/{video_id}/hqdefault.jpg',
        }

    if host in FACEBOOK_HOSTS:
        path = (parsed.path or '').strip()
        if not path or path == '/':
            return None
        canonical = urllib.parse.urlunparse(('https', host, path, '', parsed.query, ''))
        encoded = urllib.parse.quote(canonical, safe='')
        return {
            'platform': 'facebook',
            'video_id': '',
            'canonical_url': canonical,
            'embed_url': f'https://www.facebook.com/plugins/video.php?href={encoded}&show_text=false',
            'thumbnail_url': '',
        }

    return None


def detect_video_links(text: str | None, limit: int = 2) -> list[dict]:
    """Scan chat message text for valid YouTube/Facebook HTTPS URLs."""
    raw = str(text or '')
    if not raw:
        return []
    found: list[dict] = []
    seen: set[str] = set()
    for match in URL_SCAN_RE.finditer(raw):
        candidate = match.group(0).rstrip('.,);]>!?"\'')
        info = parse_video_url(candidate)
        if not info or info['canonical_url'] in seen:
            continue
        seen.add(info['canonical_url'])
        label = 'Video de YouTube' if info['platform'] == 'youtube' else 'Video / Reel de Facebook'
        item = {
            'kind': 'video_link',
            'url': info['canonical_url'],
            'platform': info['platform'],
            'embed_url': info['embed_url'],
            'name': label,
            'mime': 'text/html',
        }
        if info['thumbnail_url']:
            item['thumbnail_url'] = info['thumbnail_url']
        found.append(item)
        if len(found) >= max(1, int(limit)):
            break
    return found


def _safe_http_get_bytes(url: str, max_bytes: int = 262_144, timeout: float = 8.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'Mozilla/5.0 (compatible; ARKAIOS-Sala/1.0)'},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        parsed_final = urllib.parse.urlparse(final_url)
        host = (parsed_final.hostname or '').lower()
        if parsed_final.scheme.lower() != 'https' or (host not in YOUTUBE_HOSTS and host not in FACEBOOK_HOSTS):
            raise ValueError('redirect outside allowed video domains')
        return resp.read(max_bytes)


def _extract_meta_tags(html_text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for prop in ('og:title', 'og:description', 'og:image', 'og:site_name'):
        m = re.search(
            rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        if not m:
            m = re.search(
                rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(prop)}["\']',
                html_text,
                re.IGNORECASE,
            )
        if m:
            out[prop] = html_lib.unescape(m.group(1)).strip()
    if 'og:title' not in out:
        tm = re.search(r'<title[^>]*>(.*?)</title>', html_text, re.IGNORECASE | re.DOTALL)
        if tm:
            out['og:title'] = html_lib.unescape(tm.group(1)).strip()
    return out


def fetch_link_metadata(parsed_info: dict) -> dict:
    """Fetch public title/author/thumbnail metadata for YouTube or Facebook without extra deps."""
    meta = {
        'title': '',
        'author': '',
        'description': '',
        'thumbnail_url': parsed_info.get('thumbnail_url') or '',
        'duration_s': None,
    }
    canonical = parsed_info['canonical_url']
    platform = parsed_info['platform']

    if platform == 'youtube':
        oembed_url = f'https://www.youtube.com/oembed?url={urllib.parse.quote(canonical, safe="")}&format=json'
        try:
            raw = _safe_http_get_bytes(oembed_url, max_bytes=65_536, timeout=8.0)
            data = json.loads(raw.decode('utf-8'))
            meta['title'] = str(data.get('title') or '').strip()[:240]
            meta['author'] = str(data.get('author_name') or '').strip()[:120]
            if data.get('thumbnail_url'):
                meta['thumbnail_url'] = str(data['thumbnail_url']).strip()
        except Exception:
            pass
    elif platform == 'facebook':
        try:
            raw = _safe_http_get_bytes(canonical, max_bytes=262_144, timeout=8.0)
            tags = _extract_meta_tags(raw.decode('utf-8', errors='replace'))
            meta['title'] = tags.get('og:title', '')[:240]
            meta['description'] = tags.get('og:description', '')[:800]
            if tags.get('og:image'):
                meta['thumbnail_url'] = tags['og:image']
        except Exception:
            pass

    return meta


def parse_vtt_subtitles(vtt_text: str, max_chars: int = 6000) -> str:
    """Convert WebVTT subtitle content into clean, deduplicated plain text."""
    lines: list[str] = []
    prev = ''
    for raw_line in str(vtt_text or '').splitlines():
        line = raw_line.strip()
        if not line or line.startswith(('WEBVTT', 'Kind:', 'Language:', 'NOTE')):
            continue
        if '-->' in line or line.isdigit():
            continue
        clean = re.sub(r'<[^>]+>', '', line)
        clean = html_lib.unescape(re.sub(r'\s+', ' ', clean)).strip()
        if not clean or clean == prev:
            continue
        prev = clean
        lines.append(clean)
    return ' '.join(lines)[:max_chars]


def _run_ytdlp_json_and_subs(canonical_url: str) -> dict:
    ytdlp = shutil.which('yt-dlp')
    if not ytdlp:
        return {}
    out: dict = {}
    with tempfile.TemporaryDirectory(prefix='sala_ytdlp_meta_') as tmpdir:
        try:
            proc = subprocess.run(
                [ytdlp, '--dump-single-json', '--no-playlist', '--skip-download', canonical_url],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                info = json.loads(proc.stdout.strip().splitlines()[-1])
                out['title'] = str(info.get('title') or '').strip()[:240]
                out['author'] = str(info.get('uploader') or info.get('channel') or '').strip()[:120]
                out['description'] = str(info.get('description') or '').strip()[:1000]
                if info.get('duration') is not None:
                    try:
                        out['duration_s'] = round(float(info['duration']), 1)
                    except (TypeError, ValueError):
                        pass
                if info.get('thumbnail'):
                    out['thumbnail_url'] = str(info['thumbnail']).strip()
        except Exception:
            pass

        try:
            subprocess.run(
                [
                    ytdlp,
                    '--no-playlist',
                    '--skip-download',
                    '--write-sub',
                    '--write-auto-sub',
                    '--sub-lang', 'es,en',
                    '--sub-format', 'vtt',
                    '-o', os.path.join(tmpdir, 'sub.%(ext)s'),
                    canonical_url,
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            vtts = sorted(Path(tmpdir).glob('*.vtt'))
            if vtts:
                out['transcript'] = parse_vtt_subtitles(vtts[0].read_text(encoding='utf-8', errors='replace'))
                out['transcript_source'] = f'subtitles ({vtts[0].name})'
        except Exception:
            pass
    return out


def separate_audio_from_bytes(raw_bytes: bytes, source_name: str, store, actor: str) -> dict | None:
    """Use ffmpeg (if installed) to separate/extract an MP3 audio track from uploaded video bytes."""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg or not raw_bytes:
        return None
    suffix = Path(source_name or 'video.mp4').suffix or '.mp4'
    with tempfile.TemporaryDirectory(prefix='sala_ffmpeg_') as tmpdir:
        in_path = Path(tmpdir) / f'input{suffix}'
        out_path = Path(tmpdir) / 'extracted.mp3'
        in_path.write_bytes(raw_bytes)
        proc = subprocess.run(
            [ffmpeg, '-y', '-i', str(in_path), '-vn', '-acodec', 'libmp3lame', '-ab', '96k', '-t', '600', str(out_path)],
            capture_output=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0 or not out_path.is_file():
            return None
        audio_bytes = out_path.read_bytes()
        if not audio_bytes:
            return None
        stem = re.sub(r'[^\w.\-]+', '_', Path(source_name or 'video').stem).strip('_') or 'video'
        return store.save_media(
            raw_bytes=audio_bytes,
            mime='audio/mpeg',
            uploaded_by=actor,
            filename=f'{stem}-audio.mp3',
            kind='audio',
        )


def extract_media_from_url(
    canonical_url: str,
    store,
    actor: str,
    extract_audio: bool = True,
    keep_video: bool = False,
) -> dict:
    """Optionally download audio (and/or MP4 video) from YouTube/Facebook using yt-dlp + ffmpeg."""
    result: dict = {'audio_media': None, 'video_media': None}
    ytdlp = shutil.which('yt-dlp')
    if not ytdlp:
        return result

    with tempfile.TemporaryDirectory(prefix='sala_ytdlp_dl_') as tmpdir:
        if extract_audio and shutil.which('ffmpeg'):
            out_tmpl = os.path.join(tmpdir, 'audio.%(ext)s')
            try:
                subprocess.run(
                    [
                        ytdlp,
                        '--no-playlist',
                        '-x',
                        '--audio-format', 'mp3',
                        '--audio-quality', '6',
                        '--max-filesize', '20M',
                        '-o', out_tmpl,
                        canonical_url,
                    ],
                    capture_output=True,
                    timeout=90,
                    check=False,
                )
                mp3s = sorted(Path(tmpdir).glob('audio*.mp3'))
                if mp3s:
                    audio_bytes = mp3s[0].read_bytes()
                    if audio_bytes:
                        result['audio_media'] = store.save_media(
                            raw_bytes=audio_bytes,
                            mime='audio/mpeg',
                            uploaded_by=actor,
                            filename=f'link-audio-{uuid.uuid4().hex[:6]}.mp3',
                            kind='audio',
                        )
            except Exception:
                pass

        if keep_video:
            vid_tmpl = os.path.join(tmpdir, 'video.%(ext)s')
            try:
                subprocess.run(
                    [
                        ytdlp,
                        '--no-playlist',
                        '-f', 'best[ext=mp4][filesize<20M]/worst[ext=mp4]',
                        '--max-filesize', '20M',
                        '-o', vid_tmpl,
                        canonical_url,
                    ],
                    capture_output=True,
                    timeout=90,
                    check=False,
                )
                mp4s = sorted(Path(tmpdir).glob('video*.mp4'))
                if mp4s:
                    vid_bytes = mp4s[0].read_bytes()
                    if vid_bytes:
                        result['video_media'] = store.save_media(
                            raw_bytes=vid_bytes,
                            mime='video/mp4',
                            uploaded_by=actor,
                            filename=f'link-video-{uuid.uuid4().hex[:6]}.mp4',
                            kind='video',
                        )
            except Exception:
                pass

    return result


def _resolve_whisper_key() -> tuple[str, str]:
    """Resolve Groq/OpenAI API key from env or local Bus .env without ever returning it outside."""
    key = (
        os.environ.get('GROQ_API_KEY')
        or os.environ.get('OPENAI_API_KEY')
        or os.environ.get('ARKAIOS_OPENAI_API_KEY')
        or ''
    ).strip()
    if not key and LOCAL_BUS_ENV.is_file():
        try:
            for line in LOCAL_BUS_ENV.read_text(encoding='utf-8', errors='replace').splitlines():
                m = re.match(r'^\s*(GROQ_API_KEY|OPENAI_API_KEY|ARKAIOS_OPENAI_API_KEY)\s*=\s*(.*?)\s*$', line)
                if m:
                    candidate = m.group(2).strip().strip('"').strip("'")
                    if candidate:
                        key = candidate
                        break
        except Exception:
            pass
    if not key:
        return '', ''
    provider = 'groq' if key.startswith('gsk_') else 'openai'
    return provider, key


def transcribe_audio_bytes(audio_bytes: bytes, filename: str = 'audio.mp3', mime: str = 'audio/mpeg') -> tuple[str, str]:
    """Transcribe audio bytes via Groq/OpenAI Whisper HTTP API if a key is configured."""
    provider, api_key = _resolve_whisper_key()
    if not api_key or not audio_bytes:
        return '', ''

    if provider == 'groq':
        endpoint = 'https://api.groq.com/openai/v1/audio/transcriptions'
        model = 'whisper-large-v3-turbo'
    else:
        endpoint = 'https://api.openai.com/v1/audio/transcriptions'
        model = 'whisper-1'

    boundary = f'arkaios_whisper_{uuid.uuid4().hex}'
    safe_name = re.sub(r'[^\w.\-]+', '_', filename or 'audio.mp3')
    body = b''.join([
        f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'.encode('utf-8'),
        f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\nes\r\n'.encode('utf-8'),
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f'Content-Type: {mime}\r\n\r\n'
        ).encode('utf-8'),
        audio_bytes,
        f'\r\n--{boundary}--\r\n'.encode('utf-8'),
    ])
    req = urllib.request.Request(
        endpoint,
        data=body,
        method='POST',
        headers={
            'Authorization': f'Bearer {api_key}',
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'Content-Length': str(len(body)),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        text = str(data.get('text') or '').strip()[:6000]
        return (text, f'whisper-{provider}') if text else ('', '')
    except Exception:
        return '', ''


def _build_agent_brief(info: dict) -> str:
    """Build a structured Spanish digest so all AI sisters understand the video immediately."""
    lines = ['📺 Resumen para Agentes (Traductor de Video)']
    platform = info.get('platform') or 'video'
    lines.append(f'- Plataforma: {platform}')
    if info.get('title'):
        lines.append(f'- Título: {info["title"]}')
    if info.get('author'):
        lines.append(f'- Autor / Canal: {info["author"]}')
    if info.get('duration_s') is not None:
        lines.append(f'- Duración: {info["duration_s"]} s')
    if info.get('source_url'):
        lines.append(f'- Enlace: {info["source_url"]}')
    if info.get('audio_url'):
        lines.append(f'- Audio separado: {info["audio_url"]}')
    if info.get('video_url'):
        lines.append(f'- Video guardado: {info["video_url"]}')
    if info.get('description'):
        lines.append(f'- Descripción: {info["description"][:400]}')
    if info.get('transcript'):
        src = info.get('transcript_source') or 'audio'
        lines.append(f'- Transcripción ({src}): {info["transcript"][:1600]}')
    else:
        lines.append('- Transcripción: No disponible automáticamente en este host (usar título/descripción o audio adjunto).')
    return '\n'.join(lines)[:3000]


def analyze_video_for_agents(
    store,
    actor: str,
    url: str | None = None,
    media_id: str | None = None,
    extract_audio: bool = True,
    keep_video: bool = False,
    transcribe: bool = True,
) -> dict:
    """Analyze a YouTube/Facebook link or uploaded Sala video, separate audio, and translate for agents."""
    if not url and not media_id:
        raise ValueError('url or media_id is required')

    capabilities = {
        'yt_dlp': bool(shutil.which('yt-dlp')),
        'ffmpeg': bool(shutil.which('ffmpeg')),
        'whisper': bool(_resolve_whisper_key()[1]),
    }

    if url:
        parsed = parse_video_url(url)
        if not parsed:
            raise ValueError('URL no permitida: solo enlaces HTTPS válidos de YouTube o Facebook')

        meta = fetch_link_metadata(parsed)
        ytdlp_meta = _run_ytdlp_json_and_subs(parsed['canonical_url'])
        title = ytdlp_meta.get('title') or meta.get('title') or f'Video de {parsed["platform"].capitalize()}'
        author = ytdlp_meta.get('author') or meta.get('author') or ''
        description = ytdlp_meta.get('description') or meta.get('description') or ''
        thumbnail_url = ytdlp_meta.get('thumbnail_url') or meta.get('thumbnail_url') or ''
        duration_s = ytdlp_meta.get('duration_s') or meta.get('duration_s')
        transcript = ytdlp_meta.get('transcript') or ''
        transcript_source = ytdlp_meta.get('transcript_source') or ''

        extracted = extract_media_from_url(
            parsed['canonical_url'],
            store,
            actor,
            extract_audio=extract_audio,
            keep_video=keep_video,
        )
        audio_media = extracted.get('audio_media')
        video_media = extracted.get('video_media')

        if transcribe and not transcript and audio_media and audio_media.get('id'):
            got = store.get_media(audio_media['id'])
            if got:
                t_text, t_src = transcribe_audio_bytes(got[0], got[2], got[1])
                if t_text:
                    transcript = t_text
                    transcript_source = t_src

        out = {
            'ok': True,
            'platform': parsed['platform'],
            'source_url': parsed['canonical_url'],
            'embed_url': parsed['embed_url'],
            'thumbnail_url': thumbnail_url,
            'title': title,
            'author': author,
            'duration_s': duration_s,
            'description': description,
            'audio_url': audio_media['url'] if audio_media else '',
            'video_url': video_media['url'] if video_media else '',
            'transcript': transcript,
            'transcript_source': transcript_source,
            'capabilities': capabilities,
        }
        out['agent_brief'] = _build_agent_brief(out)
        return out

    # Uploaded Sala video by media_id
    found = store.get_media(str(media_id))
    if not found:
        raise ValueError('media_id not found')
    raw_bytes, mime, filename = found
    if not str(mime).startswith('video/') and not str(mime).startswith('audio/'):
        raise ValueError('media_id must point to a video or audio file')

    audio_media = None
    audio_bytes = raw_bytes if str(mime).startswith('audio/') else b''
    audio_name = filename
    audio_mime = mime

    if str(mime).startswith('video/') and extract_audio:
        audio_media = separate_audio_from_bytes(raw_bytes, filename, store, actor)
        if audio_media and audio_media.get('id'):
            got = store.get_media(audio_media['id'])
            if got:
                audio_bytes, audio_mime, audio_name = got[0], got[1], got[2]

    transcript = ''
    transcript_source = ''
    if transcribe and audio_bytes:
        transcript, transcript_source = transcribe_audio_bytes(audio_bytes, audio_name, audio_mime)

    out = {
        'ok': True,
        'platform': 'sala_upload',
        'source_url': f'/api/sala/media/{media_id}',
        'embed_url': '',
        'thumbnail_url': '',
        'title': filename,
        'author': actor,
        'duration_s': None,
        'description': f'Archivo multimedia subido en Sala ({mime}, {len(raw_bytes)} bytes)',
        'audio_url': audio_media['url'] if audio_media else (f'/api/sala/media/{media_id}' if str(mime).startswith('audio/') else ''),
        'video_url': f'/api/sala/media/{media_id}' if str(mime).startswith('video/') else '',
        'transcript': transcript,
        'transcript_source': transcript_source,
        'capabilities': capabilities,
    }
    out['agent_brief'] = _build_agent_brief(out)
    return out


def post_intel_to_sala(store, intel: dict, sala: str, actor: str, texto: str = '') -> dict:
    """Attach a video_intel result to a message and post it to the target Sala room."""
    if intel.get('platform') in ('youtube', 'facebook'):
        att = {
            'kind': 'video_link',
            'url': intel['source_url'],
            'platform': intel['platform'],
            'embed_url': intel.get('embed_url') or '',
            'thumbnail_url': intel.get('thumbnail_url') or '',
            'title': intel.get('title') or '',
            'author': intel.get('author') or '',
            'duration_s': intel.get('duration_s'),
            'audio_url': intel.get('audio_url') or '',
            'video_url': intel.get('video_url') or '',
            'transcript': intel.get('transcript') or '',
            'agent_brief': intel.get('agent_brief') or '',
            'name': intel.get('title') or f"Video de {intel['platform']}",
            'mime': 'text/html',
        }
    else:
        att = {
            'kind': 'video' if intel.get('video_url') else 'audio',
            'url': intel.get('video_url') or intel.get('audio_url') or intel['source_url'],
            'audio_url': intel.get('audio_url') or '',
            'transcript': intel.get('transcript') or '',
            'agent_brief': intel.get('agent_brief') or '',
            'name': intel.get('title') or 'video',
            'mime': 'video/mp4' if intel.get('video_url') else 'audio/mpeg',
        }
    return store.post_message(
        sala=sala,
        de=actor,
        texto=str(texto or intel.get('title') or '').strip(),
        attachments=[att],
        auto_detect_links=False,
    )
