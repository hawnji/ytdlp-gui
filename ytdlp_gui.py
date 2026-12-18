#!/usr/bin/env python3
"""
Grabbit — a desktop downloader built on yt-dlp (videos, music, Suno, clips).

Drop this file into the root of the yt-dlp source folder (next to the
`yt_dlp` package) and run it with Python 3.10+:

    python ytdlp_gui.py          (or double-click Grabbit.bat on Windows)

It also works if yt-dlp is installed with pip.
FFmpeg is needed for merging best video+audio, audio conversion and embedding.
"""

from contextlib import ExitStack
import json
import os
import queue
import shlex
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
from tkinter import filedialog, messagebox, ttk
from grabbit_media import CoverGrid, Player

FROZEN = getattr(sys, 'frozen', False)
HERE = os.path.dirname(sys.executable if FROZEN else os.path.abspath(__file__))
if not FROZEN and HERE not in sys.path:
    sys.path.insert(0, HERE)

# Let yt-dlp find ffmpeg/ffprobe/deno placed next to the app (or in a "bin" folder)
for _d in (os.path.join(HERE, 'bin'), HERE):
    if os.path.isdir(_d):
        os.environ['PATH'] = _d + os.pathsep + os.environ.get('PATH', '')

# A windowed .exe has no console; give stray prints somewhere harmless to go
if sys.stdout is None:
    sys.stdout = open(os.devnull, 'w')
if sys.stderr is None:
    sys.stderr = open(os.devnull, 'w')

try:
    import yt_dlp
    from yt_dlp.utils import DownloadCancelled
    try:
        from yt_dlp.version import __version__ as YTDLP_VERSION
    except Exception:
        YTDLP_VERSION = '?'
except ImportError:
    _r = tk.Tk()
    _r.withdraw()
    messagebox.showerror(
        'yt-dlp not found',
        'Could not import yt_dlp.\n\nPut ytdlp_gui.py in the yt-dlp source folder '
        '(next to the "yt_dlp" folder), or install it with:\n\npip install yt-dlp')
    sys.exit(1)

import re
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import (ExtractorError, float_or_none, int_or_none, make_archive_id, parse_count,
                          parse_duration, parse_iso8601, str_or_none, traverse_obj, url_or_none)


_SUNO_CLERK = ('https://auth.suno.com', 'https://clerk.suno.com')  # Suno's login service (Clerk)
_SUNO_CLERK_JS = '5.117.0'
_SUNO_HEADERS = {'Origin': 'https://suno.com', 'Referer': 'https://suno.com/'}
SUNO_LOGIN_HELP = ('To get songs from your own Suno library (including unpublished ones), log in to suno.com in your '
                   'browser, then pick that browser under "Cookies from browser" in Grabbit and try again. '
                   'Firefox works best — Chrome and Edge often lock their cookies while they are open.')


def _suno_client_cookie(ydl):
    """The browser's Suno login cookie (Clerk's __client), or None if Grabbit wasn't given one."""
    best = None
    for c in ydl.cookiejar:
        if c.name == '__client' and c.domain.lstrip('.') in ('suno.com', 'auth.suno.com', 'clerk.suno.com') and c.value:
            if best is None or 'auth.' in c.domain:
                best = c.value
    return best


def suno_login_problem(ie):
    """A plain explanation of why we have no Suno login, for error messages."""
    ydl = ie._downloader
    browser = (ydl.params.get('cookiesfrombrowser') or [None])[0]
    if not _suno_client_cookie(ydl):
        if ydl.params.get('cookiefile'):
            return 'The selected cookies file has no Suno login. ' + SUNO_LOGIN_HELP
        if not browser:
            return 'Sign in at suno.com, then select that browser under Options → Cookies from and retry.'
        return (f'Grabbit read the cookies from {browser.title()} but found no Suno login in them. Make sure you are '
                f'logged in to suno.com in {browser.title()} (not another browser or profile). If it is Chrome or '
                'Edge, close it completely and try again, or use Firefox.')
    trail = getattr(ydl, '_suno_trail', [])
    if not any(t.startswith(('login', 'logged in')) for t in trail) and not getattr(ydl, '_suno_token', None):
        trail = trail + ['the login was not tried']
    what = (' What Grabbit tried: ' + '; '.join(trail[-10:]) + '.') if trail else ''
    if getattr(ydl, '_suno_token', None):
        return 'Your Suno login worked, but Suno still did not hand over this song.' + what
    return ('Your Suno login was found, but Suno refused it (it may have expired). Log out of suno.com and back '
            'in, then try again.' + what)


def _suno_json(ie, url, note, step, query=None, data=None, headers=None):
    """Fetch JSON from Suno like a browser would, noting what happened (for error messages). None on failure."""
    ydl = ie._downloader
    trail = ydl.__dict__.setdefault('_suno_trail', [])
    host = urllib.parse.urlparse(url).netloc.split('.')[0]
    try:
        body, urlh = ie._download_webpage_handle(url, None, note, query=query, data=data, headers=headers,
                                                 expected_status=lambda _: True, impersonate=True)
        status = urlh.status
    except Exception as e:
        trail.append(f'{step} ({host}): {str(e).split(": ", 1)[-1][:80]}')
        return None
    try:
        res = json.loads(body)
    except ValueError:
        trail.append(f'{step} ({host}): HTTP {status}, not JSON' + (' (blocked?)' if '<html' in body[:500].lower()
                                                                    else ''))
        return None
    if status >= 400:
        detail = res.get('detail') or res.get('errors') if isinstance(res, dict) else None
        trail.append(f'{step} ({host}): HTTP {status}' + (f' {str(detail)[:80]}' if detail else ''))
        return None
    return res


def suno_token(ie):
    """A short-lived login token for the Suno account in the browser cookies Grabbit was given, or None.
    Suno uses Clerk for logins: the long-lived __client cookie is swapped for a token that lasts about a minute."""
    ydl = ie._downloader
    cached = getattr(ydl, '_suno_token', None)
    if cached and time.time() - cached[1] < 40:
        return cached[0]
    client = _suno_client_cookie(ydl)
    if not client:
        return None
    q = {'__clerk_api_version': '2025-11-10', '_clerk_js_version': _SUNO_CLERK_JS}
    h = {**_SUNO_HEADERS, 'Authorization': client}
    trail = ydl.__dict__.setdefault('_suno_trail', [])
    for base in _SUNO_CLERK:
        data = _suno_json(ie, f'{base}/v1/client', 'Checking your Suno login', 'login check', query=q,
                          headers=h) or {}
        resp = data.get('response') or {}
        sid = resp.get('last_active_session_id') or traverse_obj(resp, ('sessions', 0, 'id'))
        if not sid:
            if data:
                trail.append(f'login check ({base[8:].split(".")[0]}): no active session')
            continue
        tok = _suno_json(ie, f'{base}/v1/client/sessions/{sid}/tokens', 'Getting a Suno login token',
                         'login token', query=q, data=b'',
                         headers={**h, 'Content-Type': 'application/x-www-form-urlencoded'}) or {}
        jwt = tok.get('jwt') or traverse_obj(resp, ('sessions', 0, 'last_active_token', 'jwt'))
        if jwt:
            trail.append('logged in')
            ydl._suno_token = (jwt, time.time())
            return jwt
    ie.report_warning('Suno did not accept the login from your browser cookies')
    return None


_SUNO_STUDIO = ('https://studio-api.prod.suno.com', 'https://studio-api-prod.suno.com')


def _suno_headers(ydl, token=None):
    import base64
    import uuid
    h = dict(_SUNO_HEADERS)
    if token:
        if not getattr(ydl, '_suno_device', None):
            jar = {c.name: c.value for c in ydl.cookiejar if 'suno' in c.domain and c.value}
            ydl._suno_device = jar.get('suno_device_id') or jar.get('ajs_anonymous_id') or str(uuid.uuid4())
        stamp = base64.b64encode(json.dumps({'timestamp': int(time.time() * 1000)}).encode()).decode()
        h.update({'Authorization': f'Bearer {token}', 'device-id': urllib.parse.unquote(ydl._suno_device).strip('"'),
                  'browser-token': json.dumps({'token': stamp})})
    return h


def suno_api(ie, path, vid, note, token=None, query=None, json_body=None, hosts=None, accept=None):
    """Call Suno's studio API (logged in if token is given), trying each of its host names until one gives an
    answer (that `accept` likes, if given). None on failure."""
    h = _suno_headers(ie._downloader, token)
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode()
        h['Content-Type'] = 'application/json'
    step = path.strip('/').split('/')[1] + (' (logged in)' if token else '')
    ie._suno_rejected = None  # an answer `accept` turned down, in case the caller still wants it
    for host in hosts or _SUNO_STUDIO:
        res = _suno_json(ie, f'{host}{path}', note, step, query=query, data=data, headers=h)
        if res and not (isinstance(res, dict) and res.get('detail') and len(res) == 1):
            if accept is None or accept(res):
                return res
            ie._suno_rejected = ie._suno_rejected or res
    return None


def _http_urls(obj):
    """Every http(s) link anywhere inside a JSON answer."""
    stack = [obj]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, str) and cur.startswith('http'):
            yield cur


def _suno_downloads_left(ie, token):
    """How many downloads the Suno plan has left, as text for error messages, or ''."""
    info = suno_api(ie, '/api/billing/info/', 'billing', 'Checking your Suno downloads left', token) or {}
    u = info.get('download_usage') or {}
    if not u:
        return ''
    left = (max(0, (int_or_none(u.get('current_period_downloads_limit')) or 0)
                - (int_or_none(u.get('current_period_downloads_used')) or 0))
            + (int_or_none(u.get('additional_download_remaining')) or 0))
    return f' (your Suno plan has {left} download{"" if left == 1 else "s"} left this period)'


def suno_download_link(ie, song_id, token, fmt='mp3', clip=None):
    """Get the song the way suno.com's Download button does: unlock it for download (the first download of a
    song uses one download from the Suno plan; songs already unlocked don't), then wait while Suno prepares
    the file and hands over a link. (url, extra headers) or (None, None)."""
    ydl = ie._downloader
    trail = ydl.__dict__.setdefault('_suno_trail', [])
    clip = clip or {}
    if clip.get('download_disabled_reason'):
        trail.append(f'download button: Suno has downloads turned off for this song '
                     f'({str(clip["download_disabled_reason"])[:60]})')
        return None, None
    unlocked = clip.get('is_download_unlocked') is True
    for host in reversed(_SUNO_STUDIO):
        name = host[8:].split('.')[0]
        url = f'{host}/api/download/clip/{song_id}'
        deadline = time.time() + 90
        tries = 0
        while True:
            tries += 1
            token = suno_token(ie) or token  # login tokens only last about a minute, so refresh while waiting
            h = _suno_headers(ydl, token)
            note = ('Asking Suno for a download link' if tries == 1
                    else 'Waiting for Suno to prepare the file') + f' ({fmt})'
            try:
                urlh = ie._request_webpage(url, song_id, note, query={'format': fmt}, headers=h,
                                           expected_status=lambda _: True, impersonate=True)
            except Exception as e:
                trail.append(f'download button ({name}): {str(e).split(": ", 1)[-1][:60]}')
                break
            ctype = (urlh.headers.get('Content-Type') or '').lower()
            if urlh.status < 400 and ('audio' in ctype or 'octet-stream' in ctype or 'video' in ctype):
                final = urlh.url
                urlh.close()
                # if Suno streamed the file itself, the download needs the same login headers
                return final, (h if final.split('?')[0] == url else {})
            body = urlh.read(200_000).decode('utf-8', 'replace')
            urlh.close()
            try:
                res = json.loads(body)
            except ValueError:
                res = None
            res = res if isinstance(res, dict) else {}
            status = str(res.get('status') or '').lower()
            link = url_or_none(res.get('download_url'))
            if urlh.status < 400 and link and (status in ('', 'ready', 'complete') or res.get('ok') is True):
                if 'forbidden' not in link:
                    return link, {}
            if urlh.status < 400 and status not in ('ready', 'error') and res.get('ok') is not False \
                    and unlocked and time.time() < deadline:
                time.sleep(3)  # Suno is still preparing the file
                continue
            if urlh.status < 500 and not unlocked:
                # not unlocked for download yet: press "Download" the way suno.com does, then ask again
                unlocked = True
                auth = suno_api(ie, '/api/download/authorize', song_id, 'Unlocking the song for download',
                                token, json_body={'item_id': song_id, 'item_type': 'clip'}, hosts=[host])
                if auth and auth.get('ok') is True:
                    trail.append('unlocked the song for download')
                    continue
                why = (auth or {}).get('detail') or (auth or {}).get('message') or (auth or {}).get('reason')
                trail.append(f'download button ({name}): Suno would not unlock the song for download'
                             + (f' ({str(why)[:80]})' if why else '') + _suno_downloads_left(ie, token))
                return None, None
            trail.append(f'download button ({name}): HTTP {urlh.status}'
                         + (f' {status}' if status else '')
                         + (' (timed out while Suno prepared the file)' if time.time() >= deadline else '')
                         + (f' {str(res.get("detail"))[:60]}' if res.get('detail') else ''))
            break
    return None, None


def suno_player_audio(song_id, duration, speed, cancel, report):
    """Play one song in a disposable browser context. Only the audio stream leaves the player."""
    import base64
    if cancel.is_set():
        raise DownloadCancelled()
    try:
        from playwright.sync_api import sync_playwright, Error as PlayerError
    except ImportError:
        raise ExtractorError('Suno playback requires Playwright. Install it with pip install playwright.', expected=True)
    if not re.fullmatch(SunoIE._UUID_RE, song_id):
        raise ExtractorError('Invalid Suno song ID', expected=True)
    with sync_playwright() as p:
        for channel in ('msedge', 'chrome'):
            try:
                browser = p.chromium.launch(channel=channel, headless=True, args=['--mute-audio'])
                break
            except PlayerError:
                continue
        else:
            raise ExtractorError('Grabbit could not start Edge or Chrome. Check that one is installed.', expected=True)
        try:
            page = browser.new_page()
            page.add_init_script(path=os.path.join(RES_DIR, 'assets', 'suno-player.js'))
            page.goto(f'https://suno.com/song/{song_id}', wait_until='domcontentloaded', timeout=30000)
            play = page.locator('button[aria-label="Play"]:visible').first
            play.wait_for(timeout=15000)
            page.wait_for_timeout(1000)  # allow the song page to attach its controls
            play.click(timeout=5000)
            last, announced, stalled = 0, -1, time.monotonic()
            while True:
                if cancel.wait(0.4):
                    raise DownloadCancelled()
                state = page.evaluate('speed => grabbitStatus(speed)', speed)
                length = duration or state['duration']
                if not duration and length:
                    duration = length
                if song_id not in urllib.parse.urlparse(page.url).path or state['tracks'] > 1:
                    raise ExtractorError('Suno changed tracks during playback. Please retry this song.', expected=True)
                if length and state['seconds'] > last:
                    last, stalled = state['seconds'], time.monotonic()
                    percent = min(99, int(100 * last / length))
                    if percent > announced:
                        announced = percent
                        report(percent)
                    if last >= length - 0.08:
                        break
                if time.monotonic() - stalled > 30:
                    raise ExtractorError('Suno playback stalled. Check that the song plays while signed out.', expected=True)
            data = bytearray()
            while len(data) < state['total']:
                if cancel.is_set():
                    raise DownloadCancelled()
                chunk = page.evaluate('offset => grabbitRead(offset)', len(data))
                if not chunk:
                    raise ExtractorError('Suno returned incomplete audio.', expected=True)
                data.extend(base64.b64decode(chunk))
            return bytes(data), duration
        except PlayerError as exc:
            raise ExtractorError('Could not play this song in the built-in Suno player. '
                                 'Check that the song is public and playable.', expected=True, cause=exc)
        finally:
            browser.close()


def check_suno_audio(data, duration):
    """Validate the actual packet timeline, since the header may describe a longer song."""
    ff = shutil.which('ffprobe')
    if not ff:
        raise ExtractorError('Suno playback needs ffprobe next to FFmpeg.', expected=True)
    result = subprocess.run([ff, '-v', 'error', '-protocol_whitelist', 'pipe', '-f', 'mov', '-i', 'pipe:0',
                             '-select_streams', 'a:0', '-show_entries', 'stream=codec_name:packet=pts_time,duration_time',
                             '-of', 'json'], input=data, capture_output=True, creationflags=_NO_WINDOW, timeout=60)
    info = json.loads(result.stdout or b'{}')
    end = 0
    for packet in info.get('packets', []):
        start = float_or_none(packet.get('pts_time'))
        if start is None or abs(start - end) > 0.15:
            raise ExtractorError('Suno playback has a gap. Retry at normal speed.', expected=True)
        end = start + (float_or_none(packet.get('duration_time')) or 0)
    if result.returncode or result.stderr or not end or abs(end - duration) > 0.3:
        raise ExtractorError('Suno playback was incomplete. Retry at normal speed.', expected=True)
    return info['streams'][0]['codec_name']


class SunoPlayback:
    """Each download thread serves its own validated M4A to yt-dlp."""
    SPEEDS = (16, 8, 4, 1)
    MAX_PARALLEL = 5

    def __init__(self, speed=SPEEDS[0], output='Original M4A'):
        self.speed = speed
        self.output = output
        self._local = threading.local()

    def settings(self, settings):
        fmt = 'Best (no convert)' if self.output == 'Original M4A' else self.output.split()[0]
        return dict(settings, mode='audio', cookies_browser='None', audio_format=fmt)

    def capture(self, song_id, duration, cancel, report):
        import secrets
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.close()
        data, duration = suno_player_audio(song_id, duration, self.speed, cancel, report)
        codec = check_suno_audio(data, duration)
        route = '/' + secrets.token_hex(24) + '.m4a'

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                if self.path != route:
                    self.send_error(404)
                    return False
                self.send_response(200)
                self.send_header('Content-Type', 'audio/mp4')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return True

            def do_GET(self):
                if self.do_HEAD():
                    self.wfile.write(data)

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True).start()
        self._local.server = server
        return {'format_id': 'playback', 'url': f'http://127.0.0.1:{server.server_port}{route}',
                'ext': 'm4a', 'vcodec': 'none', 'acodec': codec, 'filesize': len(data)}

    def close(self):
        server = getattr(self._local, 'server', None)
        if server:
            server.shutdown()
            server.server_close()
            del self._local.server



class SunoIE(InfoExtractor):
    """Suno songs. yt-dlp deliberately ships without Suno support, so the GUI adds it."""
    IE_NAME = 'suno'
    _VALID_URL = r'https?://(?:www\.|app\.)?suno\.com/(?:song|s|embed)/(?P<id>[\w-]+)'
    _UUID_RE = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'

    def _real_extract(self, url):
        song_id = self._match_id(url)
        webpage = None
        if not re.fullmatch(self._UUID_RE, song_id):  # short share link: suno.com/s/XXXX
            webpage, urlh = self._download_webpage_handle(url, song_id, 'Resolving share link')
            m = (re.search(self._UUID_RE, urlh.url)
                 or re.search(rf'/song/({self._UUID_RE})', webpage)
                 or re.search(rf'image_large_({self._UUID_RE})', webpage))
            if not m:
                raise ExtractorError('Could not find a song in this Suno link', expected=True)
            song_id = m.group(m.lastindex or 0)

        self._downloader._suno_trail = []  # what happened, for this song's error message
        clip = suno_api(self, f'/api/clip/{song_id}', song_id, 'Downloading song info') or {}
        def playable(c):
            a = c.get('audio_url') or ''
            return a.startswith('http') and 'forbidden' not in a  # private songs get a fake '…/forbidden' link

        capture = self._downloader.params.get('suno_capture')
        if capture:
            duration = float_or_none((clip.get('metadata') or {}).get('duration'))
            def report(percent):
                self._downloader.params['suno_progress'](song_id, clip, percent)

            report(0)
            audio = capture.capture(song_id, duration, self._downloader.params['suno_cancel'], report)
            return self._song_info(song_id, clip, [audio], webpage)

        private = not clip.get('title') or not playable(clip)
        if private:
            # unpublished songs only show their details to the owner: ask again logged in, if we can
            token = suno_token(self)
            if token:
                def pick(res):
                    items = [res] if isinstance(res, dict) and res.get('id') else (
                        (res.get('clips') if isinstance(res, dict) else res) or [])
                    return next((c for c in items if isinstance(c, dict) and c.get('id') == song_id), None)

                got, found = None, None
                for path, note, query in ((f'/api/clip/{song_id}', 'Downloading song info (logged in)', None),
                                          ('/api/feed/v2', 'Looking the song up in your library', {'ids': song_id}),
                                          ('/api/feed/', 'Looking the song up in your library', {'ids': song_id})):
                    res = suno_api(self, path, song_id, note, token, query=query,
                                   accept=lambda r: bool(pick(r) and playable(pick(r))))
                    got = pick(res) if res else None
                    if got:
                        break
                    if not found and self._suno_rejected:  # keep the details even without audio (title, artist…)
                        found = pick(self._suno_rejected)
                if not got and found:
                    self._downloader._suno_trail.append(
                        f'found the song ({found.get("status") or "no status"}) but its audio link was '
                        + (('blocked' if 'forbidden' in found['audio_url'] else 'unusable') if found.get('audio_url')
                           else 'missing'))
                got = got or found or {}
                if not playable(got):
                    link, link_headers = suno_download_link(self, song_id, token, clip=got)
                    if link:
                        got = {**got, 'audio_url': link, '_headers': link_headers}
                clip = got if got.get('title') or playable(got) else clip
        formats = []
        audio = url_or_none(clip.get('audio_url'))
        if audio and 'forbidden' in audio:
            audio = None
        for a in dict.fromkeys(filter(None, (audio, f'https://cdn1.suno.ai/{song_id}.mp3'))):
            if (private and a == audio) or self._is_valid_url(a, song_id, 'MP3 audio'):
                formats.append({'format_id': 'mp3', 'url': a, 'ext': 'mp3', 'vcodec': 'none', 'acodec': 'mp3',
                                'quality': 1, 'http_headers': clip.get('_headers') or {}})
                break
            self._downloader.__dict__.setdefault('_suno_trail', []).append(
                f'audio file {a.split("/")[2]}: not available')
        video = url_or_none(clip.get('video_url')) or f'https://cdn1.suno.ai/{song_id}.mp4'
        if self._is_valid_url(video, song_id, 'MP4 video'):
            formats.append({'format_id': 'mp4', 'url': video, 'ext': 'mp4',
                            'vcodec': 'h264', 'acodec': 'aac', 'quality': 0})
        if not formats:
            raise ExtractorError('Suno did not offer a direct file. Try Suno playback for a playable song. '
                                 + suno_login_problem(self),
                                 expected=True)
        return self._song_info(song_id, clip, formats, webpage)

    def _song_info(self, song_id, clip, formats, webpage):
        meta = clip.get('metadata') or {}
        title = clip.get('title')
        if not title:
            webpage = webpage or self._download_webpage(f'https://suno.com/song/{song_id}', song_id, fatal=False)
            title = (webpage and self._og_search_title(webpage, default=None)) or song_id
        handle = clip.get('handle')
        artist = clip.get('display_name') or handle
        return {
            'id': song_id,
            'title': title,
            'track': title,
            'formats': formats,
            'thumbnail': (url_or_none(clip.get('image_large_url'))
                          or f'https://cdn2.suno.ai/image_large_{song_id}.jpeg'),
            'uploader': artist,
            'uploader_id': handle,
            'uploader_url': f'https://suno.com/@{handle}' if handle else None,
            'artists': [artist] if artist else None,
            'duration': float_or_none(meta.get('duration')),
            'timestamp': parse_iso8601(clip.get('created_at')),
            'description': meta.get('tags'),
            'webpage_url': f'https://suno.com/song/{song_id}',
            # Suno songs often share titles; file names can include this short ID to tell versions apart
            'suno_tag': f' [{song_id[:8]}]',
        }


class SunoPlaylistIE(InfoExtractor):
    """Suno playlists and albums: suno.com/playlist/<id>, suno.com/album/<id> (albums are playlists on Suno's
    side) — each song is handed to SunoIE."""
    IE_NAME = 'suno:playlist'
    _VALID_URL = r'https?://(?:www\.|app\.)?suno\.com/(?P<kind>playlist|album)/(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
    _API = 'https://studio-api.prod.suno.com/api/playlist/'

    def _real_extract(self, url):
        playlist_id = self._match_id(url)
        info, entries, seen = {}, [], set()
        for page in range(1, 101):
            data = self._download_json(f'{self._API}{playlist_id}/', playlist_id,
                                       f'Downloading playlist page {page}', query={'page': page})
            if page == 1:
                info = data
            clips = [(item or {}).get('clip') or {} for item in data.get('playlist_clips') or []]
            new = [c for c in clips if c.get('id') and c['id'] not in seen]
            for c in new:
                seen.add(c['id'])
                entries.append(self.url_result(
                    f'https://suno.com/song/{c["id"]}', SunoIE, c['id'], c.get('title'),
                    duration=float_or_none((c.get('metadata') or {}).get('duration')),
                    uploader=c.get('display_name')))
            total = data.get('num_total_results')
            if not new or (total and len(entries) >= total):
                break
        kind = self._match_valid_url(url).group('kind')
        if not entries:
            raise ExtractorError(f'This Suno {kind} is empty, private or deleted', expected=True)
        handle = info.get('user_handle')
        return self.playlist_result(
            entries, playlist_id, info.get('name'), info.get('description') or None,
            thumbnail=url_or_none(info.get('image_url')),
            uploader=info.get('user_display_name') or handle, uploader_id=handle,
            uploader_url=f'https://suno.com/@{handle}' if handle else None,
            webpage_url=f'https://suno.com/{kind}/{playlist_id}')


class SunoProfileIE(InfoExtractor):
    """Suno profiles: suno.com/@handle — every published song, newest first."""
    IE_NAME = 'suno:profile'
    _VALID_URL = r'https?://(?:www\.|app\.)?suno\.com/@(?P<id>[\w.-]+)'
    _API = 'https://studio-api.prod.suno.com/api/profiles/'

    def _real_extract(self, url):
        handle = self._match_id(url)
        info, entries, seen = {}, [], set()
        for page in range(1, 201):
            data = self._download_json(
                f'{self._API}{handle}', handle, f'Downloading song list page {page}',
                query={'page': page, 'playlists_sort_by': 'created_at', 'clips_sort_by': 'created_at'})
            if page == 1:
                info = data
            new = [c for c in data.get('clips') or [] if c.get('id') and c['id'] not in seen]
            for c in new:
                seen.add(c['id'])
                entries.append(self.url_result(
                    f'https://suno.com/song/{c["id"]}', SunoIE, c['id'], c.get('title'),
                    duration=float_or_none((c.get('metadata') or {}).get('duration')),
                    uploader=c.get('display_name')))
            total = data.get('num_total_clips')
            if not new or (total and len(entries) >= total):
                break
        if not entries:
            raise ExtractorError('No public songs found on this Suno profile', expected=True)
        name = info.get('display_name') or handle
        return self.playlist_result(
            entries, info.get('handle') or handle, name, info.get('profile_description') or None,
            thumbnail=url_or_none(info.get('avatar_image_url')),
            uploader=name, uploader_id=info.get('handle') or handle,
            uploader_url=f'https://suno.com/@{handle}', webpage_url=f'https://suno.com/@{handle}')


class SunoLibraryIE(InfoExtractor):
    """Your own Suno library — published and unpublished songs, newest first. Needs browser cookies.
    Links: suno.com/me, suno.com/library, suno.com/create (the pages Suno shows your songs on)."""
    IE_NAME = 'suno:library'
    _VALID_URL = r'https?://(?:www\.|app\.)?suno\.com/(?P<id>me|library|create)/?(?:[?#].*)?$'

    def _real_extract(self, url):
        entries, seen, total = [], set(), None
        for page in range(0, 500):
            token = suno_token(self)  # tokens only last about a minute, so refresh as we go
            if not token:
                if page == 0:
                    raise ExtractorError(suno_login_problem(self), expected=True)
                break
            note = f'Downloading your song list, page {page + 1}'
            data = (suno_api(self, '/api/feed/v3', 'library', note, token, json_body={'page': page})
                    or suno_api(self, '/api/feed/v2', 'library', note, token, query={'page': page}))
            if data is None:
                if page == 0:
                    raise ExtractorError('Suno would not send your song list. ' + suno_login_problem(self),
                                         expected=True)
                break
            clips = data.get('clips') if isinstance(data, dict) else data
            new = [c for c in clips or [] if isinstance(c, dict) and c.get('id') and c['id'] not in seen]
            for c in new:
                seen.add(c['id'])
                if c.get('is_trashed') or c.get('status') not in (None, 'complete', 'streaming'):
                    continue  # in the bin, failed, or still generating
                entries.append(self.url_result(
                    f'https://suno.com/song/{c["id"]}', SunoIE, c['id'], c.get('title'),
                    duration=float_or_none((c.get('metadata') or {}).get('duration')),
                    uploader=c.get('display_name')))
            if isinstance(data, dict):
                total = data.get('num_total_results') or total
                if data.get('has_more') is False:
                    break
            if not new or (total and len(seen) >= total):
                break
        if not entries:
            raise ExtractorError('No songs found in your Suno library', expected=True)
        return self.playlist_result(entries, 'suno-library', 'My Suno songs',
                                    webpage_url='https://suno.com/me')


def _walk(obj, key):
    """Every value stored under `key` anywhere inside nested dicts/lists, in order."""
    stack = [obj]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, dict):
            for k, v in cur.items():
                if k == key:
                    yield v
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)


try:
    from yt_dlp.extractor.youtube import YoutubeIE, YoutubeTabIE
    from yt_dlp.extractor.youtube._base import YoutubeBaseInfoExtractor

    class YouTubeMusicRadioIE(YoutubeBaseInfoExtractor):
        """YouTube Music radios/mixes (watch?v=…&list=RD…). yt-dlp opens these on regular YouTube, where music
        radios often don't exist, and then downloads only the first song. This asks YouTube Music for the queue."""
        IE_NAME = 'youtube:music:radio'
        _VALID_URL = r'https?://music\.youtube\.com/watch\?(?=[^#]*\blist=(?P<id>RD[\w-]+))(?=[^#]*\bv=(?P<vid>[\w-]{11}))'
        DEFAULT_LIMIT = 50

        def _real_extract(self, url):
            m = self._match_valid_url(url)
            list_id, video_id = m.group('id'), m.group('vid')
            if list_id.startswith('RDCLAK'):  # albums are normal playlists: yt-dlp handles those itself
                return self.url_result(url, YoutubeTabIE)
            if self.get_param('noplaylist'):
                self.to_screen(f'Downloading just the song {video_id} (playlist links are set to single video)')
                return self.url_result(f'https://www.youtube.com/watch?v={video_id}', YoutubeIE, video_id)

            limit = max(self.DEFAULT_LIMIT, self.get_param('playlistend') or 0)
            base = {'videoId': video_id, 'playlistId': list_id, 'isAudioOnly': True,
                    'enablePersistentPlaylistPanel': True, 'tunerSettingValue': 'AUTOMIX_SETTING_NORMAL'}
            entries, seen, title, token = [], set(), None, None
            for page in range(1, 21):
                query = {**base, 'continuation': token} if token else base
                data = self._call_api('next', query, list_id, fatal=page == 1, default_client='web_music',
                                      note=f'Downloading YouTube Music radio page {page}')
                if not data:
                    break
                if title is None:
                    panel = next((t for t in _walk(data, 'playlistPanelRenderer') if isinstance(t, dict)), {})
                    raw = panel.get('title')
                    title = (raw if isinstance(raw, str)
                             else traverse_obj(raw, ('simpleText', {str}))
                             or ''.join(traverse_obj(raw, ('runs', ..., 'text', {str})) or []) or None)
                new = 0
                for r in _walk(data, 'playlistPanelVideoRenderer'):
                    vid = isinstance(r, dict) and r.get('videoId')
                    if not vid or vid in seen:
                        continue
                    seen.add(vid)
                    new += 1
                    entries.append(self.url_result(
                        f'https://www.youtube.com/watch?v={vid}', YoutubeIE, vid,
                        traverse_obj(r, ('title', 'runs', ..., 'text'), get_all=False),
                        uploader=traverse_obj(r, ('shortBylineText', 'runs', 0, 'text'))))
                if len(entries) >= limit or not new:
                    break
                token = next((c for key in ('nextRadioContinuationData', 'nextContinuationData')
                              for d in _walk(data, key) if isinstance(d, dict) and (c := d.get('continuation'))),
                             None)
                if not token:
                    break
            if not entries:
                self.report_warning('YouTube Music did not return the radio\'s songs; trying the regular way')
                return self.url_result(url, YoutubeTabIE)
            entries = entries[:limit]
            self.to_screen(f'YouTube Music radio: {len(entries)} songs'
                           + (' (radios are endless; the first 50 are used — set a playlist range in Extra '
                              'arguments, e.g. --playlist-end 100, for more)' if len(entries) >= self.DEFAULT_LIMIT
                              and not self.get_param('playlistend') else ''))
            return self.playlist_result(entries, list_id, title or 'YouTube Music radio')

    _YTM_EXTRACTORS = (YouTubeMusicRadioIE,)

    from yt_dlp.extractor.youtube import YoutubeMusicSearchURLIE

    def ytm_song_details(renderer):
        """Artist(s), album, length, plays, explicit and cover art from a YouTube Music search result row.
        (yt-dlp keeps only the title; the rest is in the row's text, e.g. "Artist • Album • 3:45".)"""
        out = {}
        cols = traverse_obj(renderer, ('flexColumns', ..., 'musicResponsiveListItemFlexColumnRenderer', 'text',
                                       'runs')) or []
        artists = []
        for runs in cols[1:]:
            for r in runs or []:
                text = (r.get('text') or '').strip()
                kind = traverse_obj(r, ('navigationEndpoint', 'browseEndpoint', 'browseEndpointContextSupportedConfigs',
                                        'browseEndpointContextMusicConfig', 'pageType')) or ''
                if not text or text == '•':
                    continue
                if 'ARTIST' in kind or 'USER_CHANNEL' in kind:
                    artists.append(text)
                elif 'ALBUM' in kind:
                    out['album'] = text
                elif re.fullmatch(r'\d{1,2}(?::\d{2}){1,2}', text):
                    out['duration'] = parse_duration(text)
                elif re.search(r'\b(?:plays?|views?)$', text, re.I):
                    out['view_count'] = parse_count(re.sub(r'\s*(?:plays?|views?)$', '', text, flags=re.I))
        if not artists:  # older layout: plain text "Artist • Album • 3:45"
            plain = [t.strip() for t in ''.join(r.get('text') or '' for r in (cols[1] if len(cols) > 1 else [])
                                                ).split('•') if t.strip()]
            rest = []
            for t in plain:
                if t.lower() in ('song', 'video', 'single', 'ep', 'album'):
                    continue
                if re.fullmatch(r'\d{1,2}(?::\d{2}){1,2}', t):
                    out.setdefault('duration', parse_duration(t))
                elif re.search(r'\b(?:plays?|views?)$', t, re.I):
                    out.setdefault('view_count', parse_count(re.sub(r'\s*(?:plays?|views?)$', '', t, flags=re.I)))
                else:
                    rest.append(t)
            if rest:
                artists = [rest[0]]
                if len(rest) > 1:
                    out.setdefault('album', rest[1])
        if artists:
            out['artists'] = list(dict.fromkeys(a for a in artists if a.lower() != 'song'))
        badges = traverse_obj(renderer, (('badges', 'subtitleBadges'), ..., 'musicInlineBadgeRenderer', 'icon',
                                         'iconType')) or []
        if 'MUSIC_EXPLICIT_BADGE' in badges:
            out['explicit'] = True
        thumbs = traverse_obj(renderer, ('thumbnail', 'musicThumbnailRenderer', 'thumbnail', 'thumbnails',
                                         lambda _, v: v.get('url'))) or []
        if thumbs:
            # square cover art; ask for a size that looks sharp in the results list
            url = re.sub(r'=w\d+-h\d+', '=w240-h240', thumbs[-1]['url'])
            out['thumbnails'] = [{'url': url, 'width': 240, 'height': 240}]
        return out

    class YouTubeMusicSearchIE(YoutubeMusicSearchURLIE):
        """YouTube Music search, keeping each song's artist, album, length, plays and cover art."""
        IE_NAME = 'youtube:music:search_url+'

        def _music_reponsive_list_entry(self, renderer):
            entry = super()._music_reponsive_list_entry(renderer)
            if entry and entry.get('ie_key') == YoutubeIE.ie_key():
                try:
                    entry.update(ytm_song_details(renderer))
                except Exception:
                    pass  # the extras are nice to have; the song itself still works
            return entry

    _YTM_EXTRACTORS += (YouTubeMusicSearchIE,)
except Exception:  # a future yt-dlp may move these internals; then simply do without this extra
    _YTM_EXTRACTORS = ()


# ----- Subscriber-only / otherwise access-restricted Twitch VODs -----
# Twitch only gates the manifest request, not the stored files. The video playlist and segments live on a
# public CDN at a path embedded in the VOD's seek-preview (storyboard) URL, which Twitch hands out freely.
# So for a VOD the normal way can't reach, Grabbit rebuilds that CDN playlist and downloads straight from it.
# (Same approach as the open-source TwitchNoSub project.)
_TWITCH_GQL = 'https://gql.twitch.tv/gql'
_TWITCH_CLIENT_ID = 'kimne78kx3ncx6brgo4mv6wki5h1ko'  # Twitch's own public web client id
_TWITCH_QUALITIES = (  # (folder, width, height, fps); 'chunked' is the original source
    ('chunked', 1920, 1080, 60), ('1080p60', 1920, 1080, 60), ('720p60', 1280, 720, 60),
    ('480p30', 854, 480, 30), ('360p30', 640, 360, 30), ('160p30', 284, 160, 30))


def _twitch_vod_meta(ie, video_id):
    body = json.dumps({'query': 'query { video(id: "%s") { title, lengthSeconds, broadcastType, '
                       'createdAt, seekPreviewsURL, owner { login, displayName } } }' % video_id}).encode()
    data = ie._download_json(_TWITCH_GQL, video_id, 'Looking up the VOD on Twitch', data=body,
                             headers={'Client-Id': _TWITCH_CLIENT_ID, 'Content-Type': 'application/json'},
                             fatal=False)
    return traverse_obj(data, ('data', 'video', {dict}))


def _twitch_playlist_url(domain, special_id, folder, meta, video_id):
    kind = (meta.get('broadcastType') or '').lower()
    if kind == 'highlight':
        return f'https://{domain}/{special_id}/{folder}/highlight-{video_id}.m3u8'
    if kind == 'upload':  # only old uploads are reachable this way; put the login in the path
        login = traverse_obj(meta, ('owner', 'login')) or ''
        return f'https://{domain}/{login}/{video_id}/{special_id}/{folder}/index-dvr.m3u8'
    return f'https://{domain}/{special_id}/{folder}/index-dvr.m3u8'


def _twitch_recover_format(ie, url, folder, w, h, fps, video_id):
    """If this quality exists on the CDN, a yt-dlp format for it (fragments made absolute, muted segments
    fixed up). None if it isn't there."""
    doc = ie._download_webpage(url, video_id, f'Checking the {folder} copy', fatal=False)
    if not doc or '#EXTM3U' not in doc:
        return None
    base = url.rsplit('/', 1)[0] + '/'

    def fix(name):  # copyright-muted VODs list "-unmuted" segments but only "-muted" exist on the CDN
        return urllib.parse.urljoin(base, name.strip().replace('-unmuted', '-muted'))

    fragments, duration, init, is_mp4 = [], 0.0, None, False
    pending = None
    for line in doc.splitlines():
        line = line.strip()
        if line.startswith('#EXT-X-MAP:'):
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                init = fix(m.group(1))
        elif line.startswith('#EXTINF:'):
            pending = float_or_none(line[len('#EXTINF:'):].split(',')[0]) or 0.0
        elif line and not line.startswith('#'):
            is_mp4 = is_mp4 or line.split('?')[0].endswith('.mp4')
            fragments.append({'url': fix(line), 'duration': pending or 0.0})
            duration += pending or 0.0
            pending = None
    if not fragments:
        return None
    if init:
        fragments.insert(0, {'url': init})
    vcodec = 'avc1.4D001E'
    if is_mp4:  # mp4 segments are usually HEVC, sometimes H.264 — peek at the init to tell
        head = ie._download_webpage(init or urllib.parse.urljoin(base, 'init-0.mp4'), video_id,
                                    'Checking the video codec', fatal=False) or ''
        vcodec = 'hev1.1.6.L93.B0' if 'hev1' in head else 'avc1.4D001E'
    return {
        'format_id': folder, 'url': url, 'protocol': 'http_dash_segments', 'fragments': fragments,
        'ext': 'mp4', 'vcodec': vcodec, 'acodec': 'mp4a.40.2', 'width': w, 'height': h, 'fps': fps,
        'duration': duration or None,
    }


try:
    from yt_dlp.extractor.twitch import TwitchVodIE

    class TwitchVodRecoverIE(InfoExtractor):
        """Download a Twitch VOD the normal way can't reach (subscriber-only, sub-and-follower, etc.) by rebuilding
        its public CDN playlist. Falls back to yt-dlp's own Twitch extractor whenever that works."""
        IE_NAME = 'twitch:vod:recover'
        _VALID_URL = TwitchVodIE._VALID_URL

        @staticmethod
        def _has_video(info):
            fmts = info.get('formats') or ([info] if info.get('url') else [])
            return any((f.get('vcodec') or 'none') != 'none' for f in fmts)

        def _real_extract(self, url):
            video_id = self._match_id(url)
            builtin = self._downloader.get_info_extractor(TwitchVodIE.ie_key())
            normal = None
            try:
                normal = builtin.extract(url)
            except ExtractorError as e:
                if 'subscriber-only' not in str(e).lower() and 'login' not in str(e).lower():
                    raise
            if normal and self._has_video(normal):
                return normal
            # No video the normal way: either Twitch blocked it, or (for some restricted VODs) it quietly served
            # only the audio-only track. Rebuild the real video from the public CDN.
            self.to_screen('Twitch did not serve the video normally — rebuilding it from the public CDN')

            def give_up(msg):
                if normal:  # at least hand back the audio-only stream Twitch did give us
                    self.report_warning(msg + ' — falling back to the audio-only stream Twitch served')
                    return normal
                raise ExtractorError(msg, expected=True)

            meta = _twitch_vod_meta(self, video_id)
            previews = meta and meta.get('seekPreviewsURL')
            if not previews:
                return give_up('Could not rebuild this VOD — Twitch gave no preview URL (it may be deleted, '
                               'or too old to recover)')
            parsed = urllib.parse.urlparse(previews)
            parts = parsed.path.split('/')
            try:
                special_id = parts[next(i for i, x in enumerate(parts) if 'storyboards' in x) - 1]
            except StopIteration:
                return give_up('Could not rebuild this VOD (unexpected preview URL from Twitch)')

            formats = []
            for folder, w, h, fps in _TWITCH_QUALITIES:
                purl = _twitch_playlist_url(parsed.netloc, special_id, folder, meta, video_id)
                fmt = _twitch_recover_format(self, purl, folder, w, h, fps, video_id)
                if fmt:
                    if folder == 'chunked':
                        fmt['format_note'] = 'Source'
                        fmt['quality'] = 10
                    formats.append(fmt)
            if not formats:
                return give_up('Found the VOD on Twitch but none of its video files were reachable on the CDN '
                               '(Twitch may have changed how it stores them)')
            return {
                'id': video_id,
                'title': meta.get('title') or f'Twitch VOD {video_id}',
                'uploader': traverse_obj(meta, ('owner', 'displayName')) or traverse_obj(meta, ('owner', 'login')),
                'uploader_id': traverse_obj(meta, ('owner', 'login')),
                'timestamp': parse_iso8601(meta.get('createdAt')),
                'duration': int_or_none(meta.get('lengthSeconds')),
                'formats': formats,
            }


    _TWITCH_EXTRACTORS = (TwitchVodRecoverIE,)
except Exception:  # a future yt-dlp may move TwitchVodIE; then skip the recover feature
    _TWITCH_EXTRACTORS = ()


# ----- Subscriber-only Kick VODs -----
# Like Twitch, Kick only gates the API response (it withholds the VOD's m3u8 URL from non-subscribers). The
# video itself sits on a public CDN (AWS IVS), and its storage path leaks through the VOD's public thumbnail
# URL (session + segment ids) plus the stream's start time. So for a VOD the normal way can't reach, Grabbit
# rebuilds that CDN URL. (Same approach as the open-source kickvod-extractor tool.)
KICK_CDN = 'https://stream.kick.com'
KICK_AWS_ID = '196233775518'
KICK_PREFIXES = ('', '3c81249a5ce0', '0f3cb0ebce7')   # path prefixes Kick sometimes puts before the IVS path
KICK_HEADERS = {'Referer': 'https://kick.com/', 'Origin': 'https://kick.com'}


def _kick_thumb_ids(thumb):
    m = re.search(r'video_thumbnails/([^/]+)/([^/]+)/', thumb or '')
    return (m.group(1), m.group(2)) if m else (None, None)


def _kick_first_url(srcset):
    return srcset.split(',')[0].strip().split(' ')[0] if srcset else ''


def _kick_date_paths(ts):
    """Candidate '/yyyy/m/d/h/min' folder paths for the IVS URL (unpadded first, as the reference tool uses,
    then zero-padded), from the stream start time in UTC."""
    import datetime
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    p = (dt.year, dt.month, dt.day, dt.hour, dt.minute)
    out = ['/'.join(str(x) for x in p), '/'.join([str(p[0])] + ['%02d' % x for x in p[1:]])]
    seen = []
    for f in out:
        if f not in seen:
            seen.append(f)
            yield f


try:
    from yt_dlp.extractor.kick import KickVODIE

    class KickVODRecoverIE(KickVODIE):
        """Download a subscriber-only Kick VOD by rebuilding its public CDN (AWS IVS) URL. Falls back to
        yt-dlp's own Kick extractor whenever that works."""
        IE_NAME = 'kick:vod:recover'
        _VALID_URL = KickVODIE._VALID_URL

        @staticmethod
        def _has_video(info):
            fmts = info.get('formats') or ([info] if info.get('url') else [])
            return any((f.get('vcodec') or 'none') != 'none' for f in fmts)

        def _real_extract(self, url):
            video_id = self._match_id(url)
            try:
                info = super()._real_extract(url)
                if self._has_video(info):
                    return info
            except ExtractorError as e:
                low = str(e).lower()
                if 'subscri' not in low and 'login' not in low and 'log in' not in low:
                    raise
            self.to_screen('Kick did not serve the video normally — rebuilding it from the public CDN')

            playback = self._call_api(
                f'v1/stream/{video_id}/playback', video_id, headers={'Content-Type': 'application/json'},
                data=json.dumps({'video_player': {'player': {}}, 'video_session': {},
                                 'user_session': {'non_personalised_ads': True}}).encode(),
                expected_status=404)
            creator_id = traverse_obj(playback, ('video_session', 'creator_id', {str_or_none}))
            if not creator_id:
                raise ExtractorError('Could not rebuild this Kick VOD (Kick gave no channel id)', expected=True)
            videos = self._call_api(f'v1/channels/{creator_id}/videos', creator_id)
            vdata = traverse_obj(videos, ('data', lambda _, v: str(v.get('id')) == video_id, {dict}, any)) or {}
            thumb = (_kick_first_url(traverse_obj(vdata, ('thumbnail', 'srcSet')))
                     or traverse_obj(vdata, ('thumbnail', 'src')) or traverse_obj(vdata, ('thumbnail', 'url')) or '')
            session, segment = _kick_thumb_ids(thumb)
            ts = (traverse_obj(vdata, ('start_time', {parse_iso8601}))
                  or traverse_obj(vdata, ('created_at', {parse_iso8601})))
            if not (session and segment and ts):
                raise ExtractorError('Could not rebuild this Kick VOD from public data (it may be deleted, or Kick '
                                     'changed how it stores VODs)', expected=True)
            master = None
            for datepath in _kick_date_paths(ts):
                ivs = f'ivs/v1/{KICK_AWS_ID}/{session}/{datepath}/{segment}/media/hls/master.m3u8'
                for prefix in KICK_PREFIXES:
                    cand = f'{KICK_CDN}/{prefix + "/" if prefix else ""}{ivs}'
                    doc = self._download_webpage(cand, video_id, note=False, errnote=False, headers=KICK_HEADERS,
                                                 fatal=False, expected_status=lambda _: True)
                    if doc and '#EXTM3U' in doc:
                        master = cand
                        break
                if master:
                    break
            if not master:
                raise ExtractorError('Found the Kick VOD but could not reach its video on the CDN (Kick may have '
                                     'changed how it stores VODs)', expected=True)
            formats = self._extract_m3u8_formats(master, video_id, 'mp4', headers=KICK_HEADERS)
            for f in formats:
                f.setdefault('http_headers', {}).update(KICK_HEADERS)
            return {'id': video_id, 'formats': formats, **self._extract_vod_metadata(vdata)}

    _KICK_EXTRACTORS = (KickVODRecoverIE,)
except Exception:  # a future yt-dlp may move KickVODIE; then skip the Kick recover feature
    _KICK_EXTRACTORS = ()


# ----- Kick: keep following the VOD Kick is saving while the stream is live -----
# Kick serves the in-progress VOD as a playlist that ends where the recording is right now, so ffmpeg read it as a
# finished video and stopped there: only the part already streamed was saved. KickFollowFD records that VOD from
# its first segment, then keeps asking Kick for the playlist again and adds each new segment until the stream
# ends. If Kick doesn't add to the VOD while the stream is live, it carries on from the live feed instead.
KICK_FOLLOW_PROTOCOL = 'm3u8_kick_follow'  # starts with m3u8 so yt-dlp remuxes the result to a proper mp4
_KICK_MAP_RE = re.compile(r'URI="([^"]+)"')


def kick_parse_playlist(doc, base):
    """(segment URLs in order, has #EXT-X-ENDLIST, init-segment URL or None, encrypted?) of an HLS media
    playlist."""
    segs, init, ended, encrypted = [], None, False, False
    for line in doc.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith('#'):
            if line.startswith('#EXT-X-ENDLIST'):
                ended = True
            elif line.startswith('#EXT-X-MAP') and init is None:
                m = _KICK_MAP_RE.search(line)
                init = m and urllib.parse.urljoin(base, m.group(1))
            elif line.startswith('#EXT-X-KEY') and 'METHOD=NONE' not in line:
                encrypted = True
            continue
        segs.append(urllib.parse.urljoin(base, line))
    return segs, ended, init, encrypted


def _kick_seg_id(url):
    """A segment's identity across playlist reloads: its path (the query holds tokens that can change)."""
    return urllib.parse.urlsplit(url).path


try:
    import yt_dlp.downloader as _yd_downloader
    from concurrent.futures import ThreadPoolExecutor
    from yt_dlp.downloader.common import FileDownloader
    from yt_dlp.networking import Request as _YdRequest

    class KickFollowFD(FileDownloader):
        FD_NAME = 'kickfollow'
        POLL = 5               # seconds between playlist checks once caught up
        OFFLINE_CHECK = 45     # nothing new for this long: ask Kick whether the channel is still live
        STALE_NEW = 60         # the VOD never grew: switch to the live feed after this long
        STALE_GROWING = 300    # the VOD grew before: wait this long for more before switching / ending

        def real_download(self, filename, info_dict):
            opts = info_dict.get('downloader_options') or {}
            self._headers = {**KICK_HEADERS, **(info_dict.get('http_headers') or {})}
            self._worker = getattr(_LIVE_TL, 'worker', None)
            self._key, self._info, self._filename = info_dict.get('id'), info_dict, filename
            self._tmp = self.temp_name(filename)
            self._start = self._last_t = time.time()
            self._bytes = self._last_b = 0
            self._seen = set()
            self.to_screen('[kick] Recording from the start of the stream, then following it live')
            with open(self._tmp, 'wb') as out:
                self._out = out
                result = self._follow(info_dict['url'], opts, vod=True)
                if result == 'switch':
                    if opts.get('kick_live_url'):
                        self.report_warning('Kick is not adding to this VOD while the stream is live, so the rest '
                                            'is recorded from the live feed (a few seconds at the switch may be '
                                            'missing)')
                        self._follow(opts['kick_live_url'], opts, vod=False)
                    else:
                        self.report_warning('Kick stopped adding to this VOD; keeping what was recorded')
            if not self._bytes:
                os.remove(self._tmp)
                self.report_error('Nothing could be recorded from Kick')
                return False
            self.try_rename(self._tmp, filename)
            self._hook_progress({'status': 'finished', 'downloaded_bytes': self._bytes, 'total_bytes': self._bytes,
                                 'filename': filename, 'elapsed': time.time() - self._start}, info_dict)
            return True

        # -- the follow loop --
        def _follow(self, url, opts, vod):
            """Write every new segment of the playlist at url, again and again. Returns 'stopped' (the user
            stopped it), 'ended' (the stream is over) or 'switch' (the VOD stopped growing but the channel is
            still live)."""
            last_new = last_check = time.time()
            grew, first, last_call = False, True, False
            while True:
                if self._stop_asked():
                    return 'stopped'
                doc = self._get_text(url)
                ended = False
                if doc is not None:
                    segs, ended, init, encrypted = kick_parse_playlist(doc, url)
                    if encrypted:
                        self.report_warning('This Kick video is encrypted; it cannot be followed live')
                        return 'ended'
                    if init and not self._bytes and not self._write_segments([init]):
                        return 'stopped'
                    new = [s for s in segs if _kick_seg_id(s) not in self._seen]
                    if new:
                        grew = grew or not first
                        if not self._write_segments(new):
                            return 'stopped'
                        last_new = time.time()
                    first = False
                if last_call or (ended and not vod):
                    return 'ended'
                now = time.time()
                idle = now - last_new
                if idle >= self.OFFLINE_CHECK and now - last_check >= self.OFFLINE_CHECK:
                    last_check = now
                    if not self._channel_live(opts.get('kick_slug')):
                        last_call = True  # one more look for the last segments, then done
                        continue
                if idle >= (self.STALE_NEW if vod and not grew else self.STALE_GROWING):
                    return 'switch' if vod else 'ended'
                for _ in range(self.POLL):
                    if self._stop_asked():
                        return 'stopped'
                    self._progress()
                    time.sleep(1)

        def _write_segments(self, urls):
            """Download urls (a few at a time) and append them in order. False if the user stopped it."""
            n = max(1, min(int(self.params.get('concurrent_fragment_downloads') or 1), 8)) * 2
            with ThreadPoolExecutor(max_workers=max(1, n // 2)) as pool:
                for i in range(0, len(urls), n):
                    if self._stop_asked():
                        return False
                    batch = urls[i:i + n]
                    for url, data in zip(batch, pool.map(self._get_bytes, batch)):
                        self._seen.add(_kick_seg_id(url))
                        if data is None:
                            self.report_warning(f'Skipped a piece of the Kick video that would not download: {url}')
                            continue
                        self._out.write(data)
                        self._bytes += len(data)
                    self._out.flush()
                    self._progress()
            return True

        # -- helpers --
        def _stop_asked(self):
            return bool(self._worker and self._worker.live_should_stop(self._key))

        def _progress(self):
            now = time.time()
            speed = max(0, self._bytes - self._last_b) / max(0.001, now - self._last_t)
            self._last_b, self._last_t = self._bytes, now
            try:
                self._hook_progress({'status': 'downloading', 'downloaded_bytes': self._bytes,
                                     'elapsed': now - self._start, 'speed': speed, 'tmpfilename': self._tmp,
                                     'filename': self._filename}, self._info)
            except Exception:
                pass

        def _get(self, url, tries=3):
            for attempt in range(tries):
                try:
                    with self.ydl.urlopen(_YdRequest(url, headers=self._headers)) as resp:
                        return resp.read()
                except Exception as e:
                    if attempt == tries - 1:
                        self.to_screen(f'[kick] {e}')
                    else:
                        time.sleep(1 + attempt)
            return None

        def _get_bytes(self, url):
            return self._get(url)

        def _get_text(self, url):
            data = self._get(url, tries=2)
            return None if data is None else data.decode('utf-8', 'replace')

        def _channel_live(self, slug):
            """False only when Kick says the channel is no longer live (unknown counts as live)."""
            if not slug:
                return True
            try:
                ie = self.ydl.get_info_extractor('KickLiveFromStart')
                data = ie._call_api(f'v2/channels/{slug}', slug, note=False, fatal=False)
            except Exception:
                return True
            if not isinstance(data, dict):
                return True
            return bool(traverse_obj(data, ('livestream', {dict})))

    _yd_downloader.PROTOCOL_MAP[KICK_FOLLOW_PROTOCOL] = KickFollowFD
except Exception:  # a future yt-dlp may reshape its downloaders: Kick then can't follow the VOD live
    KickFollowFD = None


# ----- Kick: record a live stream from the start -----
# yt-dlp can only rewind a Kick live feed a few seconds. But while a channel is live, Kick is already saving the
# stream as a VOD (listed on the channel's Videos page and marked live). With "Record live from start" on, Grabbit
# finds that in-progress VOD, records it from its first segment, then keeps following it until the stream ends
# (KickFollowFD above). No such VOD (the streamer turned VODs off) -> recorded from now.
try:
    from yt_dlp.extractor.kick import KickIE

    class KickLiveFromStartIE(KickIE):
        IE_NAME = 'kick:live:fromstart'
        _VALID_URL = KickIE._VALID_URL

        def _real_extract(self, url):
            live = super()._real_extract(url)
            if not self.get_param('live_from_start'):
                return live
            self.to_screen(f'{live.get("uploader_id")}: Looking for the VOD Kick is saving, to record from the start')
            try:
                vod = self._live_vod(live)
            except ExtractorError as e:
                self.report_warning(f'Could not get the VOD of this live stream: {e.orig_msg}')
                vod = None
            if not vod:
                return live
            live_fmts = [f for f in live.get('formats') or [] if f.get('url')]
            for f in vod['formats']:
                f['is_from_start'] = True
                if KickFollowFD is None:  # can't follow it ourselves: let ffmpeg read it
                    f.setdefault('downloader_options', {}).update({'ffmpeg_args': ['-live_start_index', '0']})
                    continue
                same = [lf for lf in live_fmts if lf.get('height') and lf.get('height') == f.get('height')]
                biggest = max(live_fmts, key=lambda lf: lf.get('height') or 0, default={})
                f['protocol'] = KICK_FOLLOW_PROTOCOL
                f.setdefault('downloader_options', {}).update({
                    'kick_slug': live.get('uploader_id'),
                    'kick_live_url': (same[0] if same else biggest).get('url')})
            return {**live, 'formats': vod['formats'], 'is_live': True}

        def _live_vod(self, live):
            creator_id, slug = live.get('channel_id'), live.get('uploader_id')
            if not creator_id:
                return None
            videos = self._call_api(f'v1/channels/{creator_id}/videos', slug, note='Downloading channel VOD list')
            started = live.get('release_timestamp') or live.get('timestamp')
            pick = kick_pick_live_vod(traverse_obj(videos, ('data', ..., {dict})) or [], started)
            if not pick:
                return None
            vod_url = f'{self._BASE_URL}/{slug}/videos/{pick}'
            key = KickVODRecoverIE.ie_key() if _KICK_EXTRACTORS else KickVODIE.ie_key()
            info = self._downloader.get_info_extractor(key).extract(vod_url)
            return info if info and info.get('formats') else None

    _KICK_EXTRACTORS = (KickLiveFromStartIE, *_KICK_EXTRACTORS)
except Exception:  # a future yt-dlp may move KickIE; then Kick records live from now only
    pass


def kick_pick_live_vod(videos, started=None):
    """The id of the VOD Kick is saving for the stream that is live now: one marked live, or (if Kick doesn't
    mark it) the newest one that began within 10 minutes of the stream's start time."""
    best = None
    for v in videos:
        vid = str_or_none(v.get('id'))
        if not vid:
            continue
        ts = parse_iso8601(v.get('start_time')) or parse_iso8601(v.get('created_at'))
        close = bool(started and ts and abs(ts - started) <= 600)
        if v.get('is_live') is True or close:
            if best is None or (ts or 0) > best[0]:
                best = (ts or 0, vid)
    return best[1] if best else None


# ----- Chaturbate: fetch the stream the way a browser does -----
# Since 11 Dec 2026 Chaturbate's stream servers (live.mmcdn.com) answer 403 Forbidden to anything that doesn't
# connect like a real browser (its TLS fingerprint): yt-dlp's plain m3u8 request and FFmpeg are both refused. So
# Grabbit fetches the playlists through curl_cffi's browser impersonation and records the stream itself: the
# video and the (separate) audio playlist are followed side by side, and FFmpeg only joins the two files at the end.
CB_FOLLOW_PROTOCOL = 'm3u8_cb_follow'  # starts with m3u8 so yt-dlp treats the result like a recorded HLS stream
CB_HEADERS = {'Origin': 'https://chaturbate.com', 'Referer': 'https://chaturbate.com/'}
CB_BLOCKED_HELP = ('Chaturbate refused the stream (403 Forbidden) even when Grabbit connected like a browser. '
                   'Chaturbate blocks some countries and US states, so a VPN to another region may help. If the room '
                   'plays in your browser, try again in a minute, or update Grabbit when a newer build is out.')


def cb_pair_formats(formats):
    """Chaturbate keeps the audio in its own playlist. Give each video-only format the best audio playlist (in
    downloader_options), so one format records both; formats that already have audio stay as they are."""
    audio = max((f for f in formats if f.get('vcodec') == 'none' and f.get('url')),
                key=lambda f: f.get('tbr') or f.get('abr') or 0, default=None)
    out = []
    for f in formats:
        if f.get('vcodec') == 'none':
            continue
        f = dict(f)
        if f.get('acodec') == 'none' and audio:
            f['acodec'] = audio.get('acodec') or 'aac'
            f['tbr'] = (f.get('tbr') or 0) + (audio.get('tbr') or audio.get('abr') or 0) or None
            f.setdefault('downloader_options', {})['cb_audio_url'] = audio['url']
        out.append(f)
    return out or formats


try:
    from yt_dlp.extractor.chaturbate import ChaturbateIE
    from yt_dlp.networking.impersonate import ImpersonateTarget

    class ChaturbateImpersonateIE(ChaturbateIE):
        IE_NAME = 'chaturbate:browser'
        _VALID_URL = ChaturbateIE._VALID_URL

        def _extract_m3u8_formats(self, m3u8_url, video_id, *args, **kwargs):
            # yt-dlp's Chaturbate code asks for the playlist without impersonation, which Chaturbate now refuses
            headers = {**CB_HEADERS, **(kwargs.pop('headers', None) or {})}
            fatal = kwargs.get('fatal', True)
            try:
                res = self._request_webpage(m3u8_url, video_id, note='Downloading m3u8 information (as a browser)',
                                            headers=headers, impersonate=True)
            except ExtractorError as e:
                status = getattr(e.cause, 'status', None)
                if status == 403:
                    if fatal:
                        raise ExtractorError(CB_BLOCKED_HELP, expected=True)
                    self.report_warning(CB_BLOCKED_HELP)
                    return []
                if fatal:
                    raise
                self.report_warning(f'Failed to download m3u8 information: {e.orig_msg}')
                return []
            doc = res.read().decode('utf-8', 'replace')
            kwargs.pop('fatal', None)
            kwargs.pop('note', None)
            kwargs.pop('errnote', None)
            kwargs.pop('live', None)
            m3u8_id = kwargs.pop('m3u8_id', None)
            ext = args[0] if args else kwargs.pop('ext', 'mp4')
            fmts, _ = self._parse_m3u8_formats_and_subtitles(doc, res.url, ext=ext, video_id=video_id,
                                                             m3u8_id=m3u8_id, preference=kwargs.get('preference'))
            if not fmts:
                return []
            for f in fmts:
                f['http_headers'] = {**CB_HEADERS, **(f.get('http_headers') or {})}
            if ChaturbateFollowFD is None:  # can't record it ourselves: leave it to FFmpeg (which may get 403)
                return fmts
            fmts = cb_pair_formats(fmts)
            for f in fmts:
                f['protocol'] = CB_FOLLOW_PROTOCOL
                f['impersonate'] = True  # also keeps an external downloader (aria2c etc.) from taking it
            return fmts

    _CB_EXTRACTORS = (ChaturbateImpersonateIE,)
except Exception:  # a future yt-dlp may move ChaturbateIE or impersonation: then yt-dlp's own extractor is used
    _CB_EXTRACTORS = ()
    ImpersonateTarget = None


try:
    if KickFollowFD is None or ImpersonateTarget is None:
        raise ImportError

    class _CbTrack(KickFollowFD):
        """One playlist (video or audio) of a Chaturbate stream, followed live into its own file."""
        OFFLINE_CHECK = 10 ** 9  # no channel check: the room ending stops the playlist
        STALE_GROWING = 60       # nothing new for a minute: the show is over (or went private)
        GIVE_UP = 4              # playlist fetches that fail in a row before anything was recorded

        def __init__(self, fd, label, headers):
            super().__init__(fd.ydl, fd.params)
            self._fd, self._label, self._headers = fd, label, headers
            self._seen, self._bytes, self._fails = set(), 0, 0
            self.result = None

        def run(self, url, path):
            try:
                with open(path, 'wb') as out:
                    self._out = out
                    self.result = self._follow(url, {}, vod=False)
            except Exception as e:
                self.result = 'error'
                self._fd.report_warning(f'Chaturbate {self._label}: {e}')

        def _stop_asked(self):
            return self._fd._stop_asked() or (not self._bytes and self._fails >= self.GIVE_UP)

        def _progress(self):
            self._fd._progress()

        def _get(self, url, tries=3):
            for attempt in range(tries):
                try:
                    req = _YdRequest(url, headers=self._headers, extensions={'impersonate': ImpersonateTarget()})
                    with self.ydl.urlopen(req) as resp:
                        return resp.read()
                except Exception as e:
                    if attempt == tries - 1:
                        self.to_screen(f'[chaturbate] {self._label}: {e}')
                    else:
                        time.sleep(1 + attempt)
            return None

        def _get_text(self, url):
            doc = super()._get_text(url)
            self._fails = 0 if doc is not None else self._fails + 1
            return doc

    class ChaturbateFollowFD(KickFollowFD):
        FD_NAME = 'cbfollow'

        def real_download(self, filename, info_dict):
            opts = info_dict.get('downloader_options') or {}
            headers = {**CB_HEADERS, **(info_dict.get('http_headers') or {})}
            for h in ('User-Agent', 'Accept', 'Accept-Language', 'Sec-Fetch-Mode'):  # let curl_cffi set these
                headers.pop(h, None)
            self._worker = getattr(_LIVE_TL, 'worker', None)
            self._key, self._info, self._filename = info_dict.get('id'), info_dict, filename
            self._tmp = self.temp_name(filename)
            self._start = self._last_t = time.time()
            self._last_b = 0
            self._lock = threading.Lock()
            jobs = [('video', info_dict['url'])]
            if opts.get('cb_audio_url'):
                jobs.append(('audio', opts['cb_audio_url']))
            self.to_screen('[chaturbate] Recording the stream through a browser-like connection')
            self._tracks = [(_CbTrack(self, label, headers), url, f'{self._tmp}.{label}') for label, url in jobs]
            threads = [threading.Thread(target=t.run, args=(url, path), daemon=True) for t, url, path in self._tracks]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            paths = [path for t, url, path in self._tracks if t._bytes]
            if not self._tracks[0][0]._bytes:
                for _, _, path in self._tracks:
                    if os.path.exists(path):
                        os.remove(path)
                self.report_error(CB_BLOCKED_HELP if self._tracks[0][0]._fails else 'Nothing could be recorded '
                                  'from Chaturbate')
                return False
            if not self._join(paths):
                return False
            for _, _, path in self._tracks:
                if os.path.exists(path):
                    os.remove(path)
            self.try_rename(self._tmp, filename)
            size = os.path.getsize(filename)
            self._hook_progress({'status': 'finished', 'downloaded_bytes': size, 'total_bytes': size,
                                 'filename': filename, 'elapsed': time.time() - self._start}, info_dict)
            return True

        def _join(self, paths):
            """Put the recorded video (and audio) into one file at self._tmp."""
            if len(paths) == 1:
                os.replace(paths[0], self._tmp)
                return True
            from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
            exe = FFmpegPostProcessor(self.ydl).executable
            if not exe:
                self.report_warning('FFmpeg is missing, so only the video (without sound) was kept')
                os.replace(paths[0], self._tmp)
                return True
            self.to_screen('[chaturbate] Joining the recorded video and audio')
            args = [exe, '-y', '-loglevel', 'error', '-copyts', '-i', paths[0], '-i', paths[1],
                    '-map', '0:v:0', '-map', '1:a:0', '-c', 'copy', '-avoid_negative_ts', 'make_zero',
                    '-movflags', '+faststart', '-f', 'mp4', self._tmp]
            r = subprocess.run(args, capture_output=True, text=True,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if r.returncode != 0:
                self.report_warning(f'Could not join the video and audio ({(r.stderr or "").strip()[-300:]}); '
                                    'kept the video without sound')
                os.replace(paths[0], self._tmp)
            return True

        def _progress(self):
            with self._lock:
                now = time.time()
                done = sum(t._bytes for t, _, _ in self._tracks)
                speed = max(0, done - self._last_b) / max(0.001, now - self._last_t)
                self._last_b, self._last_t = done, now
                try:
                    self._hook_progress({'status': 'downloading', 'downloaded_bytes': done,
                                         'elapsed': now - self._start, 'speed': speed,
                                         'tmpfilename': self._tmp, 'filename': self._filename}, self._info)
                except Exception:
                    pass

    _yd_downloader.PROTOCOL_MAP[CB_FOLLOW_PROTOCOL] = ChaturbateFollowFD
except Exception:  # no impersonation or a reshaped yt-dlp: Chaturbate is left to yt-dlp and FFmpeg
    ChaturbateFollowFD = None


EXTRA_EXTRACTORS = (SunoIE, SunoPlaylistIE, SunoProfileIE, SunoLibraryIE, *_TWITCH_EXTRACTORS,
                    *_KICK_EXTRACTORS, *_CB_EXTRACTORS, *_YTM_EXTRACTORS)


def make_ydl(opts):
    """A YoutubeDL with the GUI's own extractors placed ahead of yt-dlp's (and its block list)."""
    ydl = yt_dlp.YoutubeDL(opts)
    for cls in reversed(EXTRA_EXTRACTORS):
        ie = cls()
        ydl.add_info_extractor(ie)
        key = ie.ie_key()
        ydl._ies = {key: ydl._ies.pop(key), **ydl._ies}
    _fallback_from_now(ydl)
    ydl.add_post_processor(RelayClipsPP(ydl), when='before_dl')
    ydl.add_post_processor(PlanSizesPP(ydl), when='before_dl')
    ydl.add_post_processor(DupeNamePP(ydl), when='video')
    return ydl


def _fallback_from_now(ydl):
    """With "Record live from start" on, a live stream on a site that can't rewind (most sites) would fail with
    "no formats that can be downloaded from the start". Record it from now instead, and say so."""
    plain = ydl.process_video_result

    def process_video_result(info_dict, download=True):
        fmts = info_dict.get('formats') or []
        if not (ydl.params.get('live_from_start') and info_dict.get('is_live') and fmts
                and not any(f.get('is_from_start') for f in fmts)):
            return plain(info_dict, download)
        site = info_dict.get('extractor_key') or info_dict.get('extractor') or 'This site'
        ydl.report_warning(f'{site} can\'t record this live stream from the start — recording from now instead')
        ydl.params['live_from_start'] = False
        try:
            return plain(info_dict, download)
        finally:
            ydl.params['live_from_start'] = True

    ydl.process_video_result = process_video_result


# ---------- live streams ----------
# A live recording has no end, so "Cancel" on one means "stop here and keep what was recorded".
# yt-dlp only stops a live recording cleanly on Ctrl+C, which a GUI can't send to a worker thread, so the two
# ways it records live are taught to stop when the Worker asks:
#   * ffmpeg (a plain live stream): told to finish ('q'), which closes the file properly;
#   * fragments (YouTube "from the start"): no more fragments are fetched, and the pieces are merged as usual.
# ffmpeg reports no progress while it records, so the size so far is read from its file once a second.
_LIVE_TL = threading.local()  # .worker: the Worker downloading on this thread; .ffmpeg: a live ffmpeg recording
_NOT_LIVE_RE = re.compile(r'not currently live|is offline|is not live|not live now', re.I)


def _clock(sec):
    """Elapsed time as 12:34 or 1:02:03."""
    return human_eta(max(0, int(sec or 0))) or '0:00'


try:
    import yt_dlp.downloader.dash as _yd_dash
    import yt_dlp.downloader.external as _yd_ext

    class _LivePopen(_yd_ext.Popen):
        def wait(self, timeout=None):
            live = getattr(_LIVE_TL, 'ffmpeg', None)
            if timeout is not None or live is None or live.get('proc') not in (None, self) or not self.stdin:
                return super().wait(timeout)
            live['proc'] = self
            fd, tmp, info, worker = live['fd'], live['tmp'], live['info'], live['worker']
            start = last_t = time.time()
            last_size, asked = 0, None
            while True:
                try:
                    return super().wait(1)
                except subprocess.TimeoutExpired:
                    pass
                now = time.time()
                if asked is not None:
                    if now - asked > 30:  # ffmpeg didn't finish up: stop it the hard way
                        self.kill()
                    continue
                try:
                    size = os.path.getsize(tmp)
                except OSError:
                    size = 0
                speed = max(0, size - last_size) / max(0.001, now - last_t)
                last_size, last_t = size, now
                try:
                    fd._hook_progress({'status': 'downloading', 'downloaded_bytes': size, 'elapsed': now - start,
                                       'speed': speed, 'tmpfilename': tmp,
                                       'filename': tmp[:-5] if tmp.endswith('.part') else tmp}, info)
                except Exception:
                    pass
                if worker.live_should_stop(info.get('id')):
                    asked, live['stopped'] = now, True
                    try:
                        self.stdin.write(b'q')
                        self.stdin.flush()
                    except OSError:
                        self.terminate()

    _yd_ext.Popen = _LivePopen
    _ff_call_orig = _yd_ext.FFmpegFD._call_downloader

    def _ff_call(self, tmpfilename, info_dict):
        worker = getattr(_LIVE_TL, 'worker', None)
        if worker is None or not info_dict.get('is_live') or tmpfilename == '-':
            return _ff_call_orig(self, tmpfilename, info_dict)
        live = _LIVE_TL.ffmpeg = {'fd': self, 'tmp': tmpfilename, 'info': info_dict, 'worker': worker,
                                  'stopped': False, 'proc': None}
        try:
            ret = _ff_call_orig(self, tmpfilename, info_dict)
        finally:
            _LIVE_TL.ffmpeg = None
        if ret and live['stopped'] and os.path.isfile(tmpfilename) and os.path.getsize(tmpfilename):
            return 0  # stopped on purpose: what was recorded is the result
        return ret

    _yd_ext.FFmpegFD._call_downloader = _ff_call
    _dash_frags_orig = _yd_dash.DashSegmentsFD._get_fragments

    def _dash_frags(self, fmt, ctx, extra_query):
        frags = _dash_frags_orig(self, fmt, ctx, extra_query)
        worker = getattr(_LIVE_TL, 'worker', None)
        if worker is None or not ctx.get('live'):
            return frags
        key = fmt.get('id')

        def until_stopped():
            for f in frags:
                if worker.live_should_stop(key):
                    return
                yield f
        return until_stopped()

    _yd_dash.DashSegmentsFD._get_fragments = _dash_frags
except Exception:  # a future yt-dlp may reshape its downloaders: live recordings then stop the plain way
    pass


class _HeldLogger:
    """Passes normal messages through but holds warnings and errors, so a check for whether a stream is live
    yet doesn't count as a failure. replay() sends what was held on, as if it had never been held."""

    def __init__(self, real, show_info=True):
        self.real, self.show_info, self.held = real, show_info, []

    def debug(self, msg):
        if self.show_info:
            self.real.debug(msg)

    def info(self, msg):
        if self.show_info:
            self.real.info(msg)

    def warning(self, msg):
        self.held.append(('warning', msg))

    def error(self, msg):
        self.held.append(('error', msg))

    @property
    def errors(self):
        return [m for k, m in self.held if k == 'error']

    def replay(self):
        for kind, msg in self.held:
            getattr(self.real, kind)(msg)


def _distribute_widths(specs, avail):
    """Column widths that fill `avail` px. specs: list of (col, ideal, minwidth, stretch).
    When there's room, slack goes to the stretch columns; when it's tight, columns shrink toward their
    minimums in proportion to the room each has to give."""
    widths = {c: ideal for c, ideal, _m, _st in specs}
    ideal_total = sum(ideal for _c, ideal, _m, _st in specs)
    if ideal_total <= 0:
        return widths
    if avail >= ideal_total:
        stretch = [c for c, _i, _m, st in specs if st] or [specs[0][0]]
        slack = avail - ideal_total
        per = slack // len(stretch)
        for i, c in enumerate(stretch):
            widths[c] += per + (slack - per * len(stretch) if i == 0 else 0)
    else:
        deficit = ideal_total - avail
        room = {c: max(0, ideal - m) for c, ideal, m, _st in specs}
        total_room = sum(room.values())
        if total_room > 0:
            removed = 0
            for k, (c, ideal, _m, _st) in enumerate(specs):
                cut = deficit - removed if k == len(specs) - 1 else int(deficit * room[c] / total_room)
                cut = min(cut, room[c])
                widths[c] = ideal - cut
                removed += cut
    return widths


def fit_tree_columns(tree, specs, padding=4):
    """Resize a Treeview's columns to fit its current width (bound to the tree's <Configure>)."""
    try:
        avail = int(tree.winfo_width()) - padding
    except (tk.TclError, TypeError, ValueError):
        return
    if avail < 60 or avail == getattr(tree, '_last_fit_w', None):
        return
    tree._last_fit_w = avail
    for c, w in _distribute_widths(specs, avail).items():
        try:
            tree.column(c, width=max(1, int(w)))
        except tk.TclError:
            pass


_PCT_RE = re.compile(r'(\d+(?:\.\d+)?)\s*%')
LIVE_RED = '#d93025'  # the bar of a live recording, in both themes


class TreeProgressBars:
    """Draws a progress bar, with its percentage on top, in one column of a Treeview.

    A Treeview can't hold widgets, so each visible row gets a small Canvas laid over its cell.
    The cell keeps its plain text ("45.2%"), which is what the bar is drawn from, so nothing else has to
    change. The canvases follow scrolling, resizing and column drags, and pass clicks through to the list.
    """
    PAD_X, PAD_Y = 4, 4

    def __init__(self, tree, column, palette, on_double=None, on_menu=None):
        self.tree, self.column = tree, column
        self.palette = palette          # callable returning the current colours
        self.on_double, self.on_menu = on_double, on_menu
        self.shown = {}                 # iid -> [outer canvas, inner canvas, signature]
        self.spare = []
        self._pending = False
        self._animating = False
        for seq in ('<Configure>', '<B1-Motion>', '<ButtonRelease-1>', '<<TreeviewSelect>>', '<Map>'):
            tree.bind(seq, lambda e: self.schedule(), add='+')
        for opt in ('yscrollcommand', 'xscrollcommand'):
            old = tree.cget(opt)
            if old:
                def cmd(*a, _old=str(old)):
                    tree.tk.call(_old, *a)
                    self.schedule()
                tree.configure(**{opt: cmd})

    def schedule(self):
        if not self._pending:
            self._pending = True
            self.tree.after_idle(self.refresh)

    # -- clicks on a bar act as clicks on its row
    def _fwd(self, e, seq):
        x = e.x_root - self.tree.winfo_rootx()
        y = e.y_root - self.tree.winfo_rooty()
        self.tree.event_generate(seq, x=x, y=y, rootx=e.x_root, rooty=e.y_root, state=e.state)
        return 'break'

    def _menu(self, e):
        if self.on_menu:
            ev = type('E', (), {})()
            ev.x = e.x_root - self.tree.winfo_rootx()
            ev.y = e.y_root - self.tree.winfo_rooty()
            ev.x_root, ev.y_root, ev.widget = e.x_root, e.y_root, self.tree
            self.on_menu(ev)
        return 'break'

    def _wheel(self, e, step=None):
        if step is None:
            step = -1 if e.delta > 0 else 1
            if abs(e.delta) >= 120:
                step *= abs(e.delta) // 120
        self.tree.yview_scroll(step, 'units')
        return 'break'

    def _make(self):
        if self.spare:
            return self.spare.pop()
        pair = []
        for master in (self.tree, None):
            c = tk.Canvas(master or pair[0], highlightthickness=0, borderwidth=0, cursor='')
            c.bind('<ButtonPress-1>', lambda e: self._fwd(e, '<ButtonPress-1>'))
            c.bind('<ButtonRelease-1>', lambda e: self._fwd(e, '<ButtonRelease-1>'))
            c.bind('<Double-Button-1>', lambda e: (self.on_double and self.on_double(e), 'break')[1])
            c.bind('<Button-3>', self._menu)
            c.bind('<Button-2>' if sys.platform == 'darwin' else '<Control-Button-1>', self._menu)
            c.bind('<MouseWheel>', self._wheel)
            c.bind('<Button-4>', lambda e: self._wheel(e, -1))
            c.bind('<Button-5>', lambda e: self._wheel(e, 1))
            pair.append(c)
        return [pair[0], pair[1], None]

    def _hide(self, iid):
        w = self.shown.pop(iid)
        w[0].place_forget()
        w[2] = None
        self.spare.append(w)

    def _visible_rows(self):
        kids = self.tree.get_children()
        if not kids:
            return
        try:
            start = max(0, int(float(self.tree.yview()[0]) * len(kids)) - 1)
        except (tk.TclError, ValueError):
            start = 0
        seen = False
        for iid in kids[start:]:
            box = self.tree.bbox(iid, self.column)
            if box:
                seen = True
                yield iid, box
            elif seen:
                break

    def refresh(self):
        self._pending = False
        try:
            if not self.tree.winfo_exists():
                return
            p = self.palette()
            sel = set(self.tree.selection())
            want = {}
            for iid, box in self._visible_rows():
                text = str(self.tree.set(iid, self.column) or '').strip()
                if text:
                    want[iid] = (box, text)
            for iid in [i for i in self.shown if i not in want]:
                self._hide(iid)
            for iid, (box, text) in want.items():
                tags = self.tree.item(iid, 'tags') or ()
                self._draw(iid, box, text, p, iid in sel, any(t in ('err', 'skip') for t in tags), 'done' in tags)
        except tk.TclError:
            pass

    def _text_width(self, text, font):
        if not hasattr(self, '_fonts'):
            self._fonts = {}
        f = self._fonts.get(font)
        if f is None:
            import tkinter.font as tkfont
            f = self._fonts[font] = tkfont.Font(root=self.tree, font=font)
        return f.measure(text)

    def _draw(self, iid, box, text, p, selected, faded, done=False):
        x, y, w, h = (int(v) for v in box)
        live = text.startswith('● LIVE')
        m = None if live else _PCT_RE.search(text)
        frac = 1.0 if live else min(1.0, max(0.0, float(m.group(1)) / 100)) if m else 0.0
        label = m.group(0).replace(' ', '') if m else text  # "…" while the size is still unknown, or "Waiting"
        bx = self.PAD_X
        bh = max(1, min(h - 2 * self.PAD_Y, 22))  # a slim bar, centred in tall rows
        by = max(0, (h - bh) // 2)
        bw = max(1, w - 2 * bx)
        fw = int(round(bw * frac))
        font = ('Segoe UI', 8, 'bold')
        if live:  # "● LIVE 1:02:03" in a narrow column: drop the dot, then the word, so the time always shows
            for cand in (label, label[2:], label[7:]):
                if self._text_width(cand, font) <= bw - 4:
                    break
            label = cand
        row_bg = p['select'] if selected else p.get('list_bg', p['field'])
        fill = p['disabled'] if faded else LIVE_RED if live else p['ok'] if done else p['accent']
        on_fill = p['fg'] if faded else '#ffffff' if live or done else p['on_accent']
        sig = (x, y, w, h, label, fw, row_bg, fill, on_fill, p['hover'], p['fg'])
        if iid not in self.shown:
            self.shown[iid] = self._make()
        outer, inner, old = self.shown[iid]
        if old == sig:
            return
        if old and old[:4] == sig[:4] and not (faded or done or live) and old[5] + 1 < fw < bw:
            # Ease the fill between network updates. Keep the actual percentage on the label.
            fw = old[5] + max(1, (fw - old[5] + 2) // 3)
            sig = (*sig[:5], fw, *sig[6:])
            if not self._animating:
                self._animating = True
                def advance():
                    self._animating = False
                    self.schedule()
                self.tree.after(24, advance)
        if not old or old[:4] != sig[:4]:
            outer.place(in_=self.tree, x=x, y=y, width=w, height=h)
        outer.configure(background=row_bg)
        outer.delete('all')
        outer.create_rectangle(bx, by, bx + bw - 1, by + bh - 1, fill=p['hover'], outline=p['hover'])
        outer.create_text(w / 2, h / 2, text=label, fill=p['fg'], font=font)
        # The filled part is its own canvas, so the label is clipped there and drawn in the contrasting colour
        if fw > 0:
            inner.configure(background=fill)
            inner.delete('all')
            inner.create_text(w / 2 - bx, h / 2 - by, text=label, fill=on_fill, font=font)
            inner.place(x=bx, y=by, width=fw, height=bh)
        else:
            inner.place_forget()
        self.shown[iid][2] = sig


_URL_RE = re.compile(r'https?://[^\s<>"\'{}|\\^`\[\]]+', re.I)
_SKIP_IES = {'Generic', 'KnownDRM', 'KnownPiracy', 'KnownLiability'}
_IE_CLASSES = None


def find_urls(text):
    """All http(s) links in a piece of text, in order, without duplicates."""
    out = []
    for m in _URL_RE.finditer(text or ''):
        u = m.group(0).rstrip('.,;:!?)\'"')
        if u not in out:
            out.append(u)
    return out


def is_supported_url(url):
    """True if a specific site handler (not the catch-all) recognises the link."""
    global _IE_CLASSES
    if _IE_CLASSES is None:
        from yt_dlp.extractor import gen_extractor_classes
        _IE_CLASSES = list(EXTRA_EXTRACTORS) + [c for c in gen_extractor_classes() if c.ie_key() not in _SKIP_IES]
    for c in _IE_CLASSES:
        try:
            if c.suitable(url):
                return True
        except Exception:
            pass
    return False


def urls_from_drop(paths_or_text, splitlist=None):
    """Links from something dropped on the window: text, browser links, .url shortcuts or .txt lists."""
    items = []
    if splitlist:
        try:
            items = list(splitlist(paths_or_text))
        except Exception:
            items = []
    if items and all(os.path.isfile(i) for i in items):
        urls = []
        for path in items:
            ext = os.path.splitext(path)[1].lower()
            try:
                with open(path, encoding='utf-8', errors='replace') as f:
                    text = f.read(2_000_000)
            except OSError:
                continue
            if ext in ('.url', '.website'):  # Windows internet shortcut
                m = re.search(r'^URL=(\S+)', text, re.M)
                text = m.group(1) if m else ''
            elif ext not in ('.txt', '.text', '.list', '.csv', '.md', '.html', '.htm', ''):
                continue
            urls += [u for u in find_urls(text) if u not in urls]
        return urls
    return find_urls(paths_or_text)


APP_NAME = 'Grabbit'
EXE_NAME = 'Grabbit.exe'
LEGACY_EXE = 'yt-dlp GUI.exe'  # the app's name before it became Grabbit; still handled for old installs
UPDATE_REPO = 'hawnji/ytdlp-gui'
UPDATE_ASSETS = ('Grabbit-windows.zip', 'yt-dlp-GUI-windows.zip')  # new name first, old one as a fallback
RES_DIR = getattr(sys, '_MEIPASS', HERE)  # where bundled files (the icon) live
try:
    from _build_info import BUILD, BUILT_YTDLP  # written by the GitHub build
except ImportError:
    BUILD, BUILT_YTDLP = 0, None


def _https_context():
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _release_info(rel):
    """Turn one GitHub release into the updater's dict, or None if it isn't a usable Grabbit build."""
    if rel.get('draft') or rel.get('prerelease'):
        return None
    m = re.fullmatch(r'build-(\d+)', rel.get('tag_name') or '')
    assets = {a.get('name'): a for a in rel.get('assets') or []}
    asset = next((assets[n] for n in UPDATE_ASSETS if n in assets), None)
    if not m or not asset:
        return None
    ver = re.search(r'yt-dlp:\s*(\S+)', rel.get('body') or '')
    return {'build': int(m.group(1)), 'ytdlp': ver.group(1) if ver else None,
            'url': asset['browser_download_url'], 'size': asset.get('size') or 0, 'name': asset['name'],
            'page': rel.get('html_url')}


def fetch_latest_release(timeout=15):
    """The newest Grabbit build on GitHub: {'build', 'ytdlp', 'url', 'page', 'size'} or None.
    Picks the highest build number from the releases list rather than trusting GitHub's "latest" marker,
    which can lag behind the newest release."""
    import urllib.request
    req = urllib.request.Request(
        f'https://api.github.com/repos/{UPDATE_REPO}/releases?per_page=30',
        headers={'Accept': 'application/vnd.github+json', 'User-Agent': APP_NAME})
    with urllib.request.urlopen(req, timeout=timeout, context=_https_context()) as r:
        rels = json.load(r)
    best = None
    for rel in rels if isinstance(rels, list) else []:
        info = _release_info(rel)
        if info and (best is None or info['build'] > best['build']):
            best = info
    return best


def download_update(info, workdir, progress=None, cancel=None):
    """Download and unpack an update into workdir/new; returns that folder."""
    import urllib.request
    import zipfile
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir)
    zpath = os.path.join(workdir, info.get('name') or UPDATE_ASSETS[0])
    req = urllib.request.Request(info['url'], headers={'User-Agent': APP_NAME})
    with urllib.request.urlopen(req, timeout=60, context=_https_context()) as r, open(zpath, 'wb') as f:
        total = int(r.headers.get('Content-Length') or info.get('size') or 0)
        done = 0
        while True:
            if cancel and cancel.is_set():
                raise DownloadCancelled('Update cancelled')
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    new = os.path.join(workdir, 'new')
    with zipfile.ZipFile(zpath) as z:
        z.extractall(new)
    # the zip holds the app's files at its root (or inside one folder)
    def has_app(d):
        return any(os.path.exists(os.path.join(d, n)) for n in (EXE_NAME, LEGACY_EXE))
    if not has_app(new):
        subs = [os.path.join(new, d) for d in os.listdir(new) if os.path.isdir(os.path.join(new, d))]
        if len(subs) == 1 and has_app(subs[0]):
            new = subs[0]
        else:
            raise RuntimeError(f'The update package does not contain {EXE_NAME}')
    return new


def write_updater_script(src, dst, exe_name, pids, workdir):
    """Batch file that waits for the app to close, copies the new files over it and restarts it."""
    # wait up to ~30 s for the app to close by itself, then make sure it's gone so its files can be replaced
    waits = '\r\n'.join(
        f'set /a n{i}=0\r\n'
        f':wait{i}\r\ntasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul\r\n'
        f'if errorlevel 1 goto done{i}\r\n'
        f'set /a n{i}+=1\r\n'
        f'if %n{i}% GEQ 30 ( taskkill /PID {pid} /F >nul 2>&1 & ping -n 3 127.0.0.1 >nul & goto done{i} )\r\n'
        f'ping -n 2 127.0.0.1 >nul & goto wait{i}\r\n'
        f':done{i}'
        for i, pid in enumerate(pids))
    script = (
        '@echo off\r\n'
        f'title Updating {APP_NAME}...\r\n'
        f'{waits}\r\n'
        'ping -n 2 127.0.0.1 >nul\r\n'
        f'robocopy "{src}" "{dst}" /E /R:15 /W:1 /NFL /NDL /NJH /NJS /NP >nul\r\n'
        # without this the new one-file .exe tries to reuse the old copy's deleted temp folder
        'set "PYINSTALLER_RESET_ENVIRONMENT=1"\r\n'
        f'start "" "{os.path.join(dst, exe_name)}"\r\n'
        f'rmdir /s /q "{workdir}" >nul 2>&1\r\n'
        '(goto) 2>nul & del "%~f0"\r\n')
    path = os.path.join(os.path.dirname(workdir), 'ytdlp_gui_update.bat')
    with open(path, 'w', encoding='mbcs' if sys.platform.startswith('win') else 'utf-8') as f:
        f.write(script)
    return path


SETTINGS_PATH = os.path.join(os.path.expanduser('~'), '.ytdlp_gui.json')
ARCHIVE_PATH = os.path.join(os.path.expanduser('~'), '.ytdlp_gui_history.txt')
LIBRARY_PATH = os.path.join(os.path.expanduser('~'), '.grabbit_library.jsonl')   # everything downloaded
PENDING_PATH = os.path.join(os.path.expanduser('~'), '.grabbit_pending.json')    # links not finished yet

VIDEO_QUALITIES = ['Best', '2160p (4K)', '1440p', '1080p', '720p', '480p', '360p', '240p']
CONTAINERS = ['mp4', 'mkv', 'webm', 'Any']
AUDIO_FORMATS = ['mp3', 'm4a', 'opus', 'flac', 'wav', 'Best (no convert)']
AUDIO_QUALITIES = ['Best (0)', '320k', '256k', '192k', '128k', '96k']
BROWSERS = ['None', 'chrome', 'firefox', 'edge', 'brave', 'opera', 'vivaldi', 'safari', 'chromium']
PLAYLIST_MODES = ['Whole playlist', 'Single video only']

DEFAULTS = {
    'outdir': os.path.join(os.path.expanduser('~'), 'Downloads'),   # video folder
    'outdir_audio': '',  # audio folder ('' = same as the video folder; filled in on first run)
    'template': '%(title)s [%(id)s].%(ext)s',
    'mode': 'video',
    'quality': 'Best',
    'container': 'mp4',
    'audio_format': 'mp3',
    'audio_quality': 'Best (0)',
    'subs': False,
    'sub_langs': 'en.*',
    'embed_thumb': True,
    'metadata': True,
    'chapters': True,
    'sponsorblock': False,
    'playlist': 'Whole playlist',
    'cookies_browser': 'None',
    'rate_limit': '',
    'extra_args': '',
    'skip_existing': True,
    'parallel': 3,
    'only_new': False,
    'live_from_start': False,
    'wait_live': True,
    'watch_clipboard': False,
    'clear_done': True,
    'clean_on_cancel': True,
    'go_easy_youtube': True,
    'notify_done': True,
    'notify_sound': False,
    'tray_on_minimize': False,
    'pick_playlist_items': True,
    'suno_id': True,
    'preview_volume': 50.0,
    'clip_precise': True,
    'dark': True,
    'accent_choice': 'Classic',
}

# Colours: a light main area beside a navy settings sidebar, or graphite greys with an orange accent in dark mode.
# The side_* colours are for the settings sidebar on the left.
ACCENTS = {'Mint': ('#55dbb2', '#32bb95', '#04735b', '#065642', '#1e403b', '#cef5e8'),
           'Iris': ('#b6a1ff', '#9884ec', '#6745c4', '#483095', '#373051', '#e8e2fa'),
           'Sky': ('#70c8ff', '#49a8ec', '#086aa4', '#095589', '#203c54', '#dceffe'),
           'Rose': ('#ff94b5', '#ed719a', '#ac2858', '#881541', '#512a3a', '#ffe1ed')}

PALETTES = {
    'dark': {
        'bg': '#1a1b1d', 'surface': '#222427', 'hover': '#2e3034', 'field': '#1d1e21',
        'border': '#36393e', 'fg': '#ececee', 'muted': '#989da5', 'disabled': '#62666d',
        'accent': '#f28c28', 'accent_hover': '#db7612', 'on_accent': '#1d1206',  # 8.9:1
        'accent_text': '#f28c28',  # accent used as text colour (7.4:1 on bg)
        'select': '#3b2d20', 'ok': '#47be88', 'err': '#ff8a7a', 'warn': '#e3b341',
        'side_bg': '#26282c', 'side_field': '#303338', 'side_hover': '#3a3d42', 'side_border': '#3f4248',
        'side_fg': '#ececee', 'side_muted': '#a2a7af', 'side_accent': '#f28c28', 'side_on_accent': '#1d1206',
        'chip_on': '#4a3520',
    },
    'light': {
        'bg': '#f3f5f8', 'surface': '#ffffff', 'hover': '#e8edf3', 'field': '#ffffff',
        'border': '#d6dde6', 'fg': '#152233', 'muted': '#5f6e82', 'disabled': '#a3adba',
        # Blue accent in light mode: orange reads poorly on the pale background
        'accent': '#0a66c2', 'accent_hover': '#0550ae', 'on_accent': '#ffffff',  # white on accent 5.7:1
        'accent_text': '#0a66c2',  # 5.2:1 on bg, 5.7:1 on white (WCAG AA)
        'select': '#dbe8f7', 'ok': '#1a7f37', 'err': '#cf222e', 'warn': '#9a6700',
        'side_bg': '#0f2740', 'side_field': '#173656', 'side_hover': '#1f4268', 'side_border': '#2a4d72',
        'side_fg': '#e8eff7', 'side_muted': '#9fb3c9', 'side_accent': '#4c9deb', 'side_on_accent': '#08192b',
        'chip_on': '#1d4a78',
    },
}

# Options that make no sense inside the GUI
PICKER_SKIP = {'--help', '--version', '--update', '--no-update', '--update-to',
               '--newline', '--no-newline', '--color', '--no-colors', '--quiet', '--no-quiet',
               '--progress', '--no-progress', '--console-title', '--progress-template',
               '--progress-delta', '--simulate', '--no-simulate', '--dump-json',
               '--dump-single-json', '--list-extractors', '--extractor-descriptions'}


def split_args(s):
    """Split an argument string like a shell, but keep backslashes (Windows paths)."""
    lex = shlex.shlex(s, posix=True)
    lex.whitespace_split = True
    lex.escape = ''
    lex.commenters = ''
    return list(lex)


def quote_arg(a):
    if a and not any(c.isspace() or c in '"\'' for c in a):
        return a
    return "'" + a + "'" if '"' in a else '"' + a + '"'


_CLI_OPTIONS = None


def get_cli_options():
    """Every yt-dlp command-line option, read from yt-dlp's own parser."""
    global _CLI_OPTIONS
    if _CLI_OPTIONS is None:
        import optparse
        from yt_dlp.options import create_parser
        p = create_parser()
        p.formatter.parser = p
        groups = []
        for g in p.option_groups:
            opts = []
            for o in g.option_list:
                if o.help == optparse.SUPPRESS_HELP or not o._long_opts:
                    continue
                name = o._long_opts[0]
                if name in PICKER_SKIP:
                    continue
                try:
                    text = p.formatter.expand_default(o)
                except Exception:
                    text = o.help or ''
                opts.append({
                    'name': name,
                    'aliases': o._short_opts + o._long_opts,
                    'takes_value': o.takes_value(),
                    'nargs': o.nargs or 1,
                    'metavar': o.metavar or 'VALUE',
                    'help': ' '.join((text or '').split()),
                })
            if opts:
                groups.append((g.title, opts))
        _CLI_OPTIONS = groups
    return _CLI_OPTIONS


def human_bytes(n):
    if not n:
        return ''
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if n < 1024:
            return f'{n:.1f} {unit}' if unit != 'B' else f'{int(n)} B'
        n /= 1024
    return f'{n:.1f} PiB'


def human_eta(s):
    if s is None:
        return ''
    s = int(s)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f'{h}:{m:02d}:{sec:02d}' if h else f'{m}:{sec:02d}'


class RateMeter:
    """Steady download speed and ETA for one item.

    yt-dlp's own numbers are instantaneous: they swing with every fragment, come back empty between fragments
    and reset when the video part ends and the audio part starts. This measures bytes over the last few seconds
    instead, carries the count across parts, eases the result in, and keeps the last value rather than going blank.
    """

    WINDOW = 5.0     # seconds of samples the speed is measured over
    EASE = 2.0       # time constant (s) for easing a new reading in
    REFRESH = 0.5    # how often the shown text may change

    def __init__(self):
        self.samples = []          # (time, bytes counted across all parts)
        self.part = None
        self.part_done = 0         # bytes so far in the current part
        self.offset = 0            # bytes from earlier parts
        self.speed = None          # eased bytes/s
        self.speed_t = None
        self.shown = ('', '')
        self.shown_t = 0.0

    def update(self, part, done, total=None, hint_speed=None, hint_eta=None, now=None):
        """Feed one progress report; returns the (speed, eta) text to show."""
        now = time.time() if now is None else now
        done = done or 0
        if part != self.part:
            self.offset += self.part_done  # the next part (audio after video) adds on, it doesn't start over
            self.part, self.part_done = part, 0
        elif done < self.part_done:        # the part restarted: don't count it as going backwards
            self.offset += self.part_done - done
        self.part_done = done
        count = self.offset + done
        if not self.samples or now > self.samples[-1][0] or count != self.samples[-1][1]:
            self.samples.append((now, count))
        # keep one sample at or before the window's start so the span covers the whole window
        while len(self.samples) > 2 and self.samples[1][0] <= now - self.WINDOW:
            self.samples.pop(0)
        (t0, b0), (t1, b1) = self.samples[0], self.samples[-1]
        raw = (b1 - b0) / (t1 - t0) if t1 - t0 >= 1.0 else hint_speed
        if raw is not None:
            if self.speed is None:
                self.speed = raw
            else:
                a = 1 - 2.718281828 ** (-max(0.0, now - self.speed_t) / self.EASE)
                self.speed += a * (raw - self.speed)
            self.speed_t = now
        if now - self.shown_t < self.REFRESH and self.shown[0]:
            return self.shown
        speed_txt = f'{human_bytes(self.speed)}/s' if self.speed and self.speed >= 1 else self.shown[0]
        if total and self.speed and self.speed >= 1:
            eta_txt = human_eta(max(0, total - done) / self.speed)
        elif hint_eta is not None:
            eta_txt = human_eta(hint_eta)
        else:
            eta_txt = self.shown[1]
        self.shown, self.shown_t = (speed_txt, eta_txt), now
        return self.shown


class SizeTracker:
    """A steady total size for one item.

    yt-dlp reports a size for each part on its own, so the shown size dropped when the audio part followed the
    video part. For streams that come in fragments it only guesses (from the fragments so far), and the guess
    changes with every fragment. This adds the parts up front (from the sizes the site lists for the chosen
    formats), uses the exact size of a part as soon as it is known, and only lets a guess move the shown
    size when it changes by more than a few percent. Guesses are shown with a "~".
    """

    STEADY = 0.05   # near the end a guess has to move the total by more than this (5%) to change what is shown,
    EARLY = 0.20    # and at the start by this much more (25% in all)
    WARMUP = 0.15   # trust yt-dlp's guess over the site's once this much of the part is in

    def __init__(self, planned=None):
        # part -> {'done': bytes so far, 'total': size or None, 'exact': bool, 'finished': bool}
        self.plan = planned
        self.parts = {}
        for p in planned or ():
            size, approx = p.get('size'), p.get('approx')
            self.parts[p['id']] = {'done': 0, 'total': size or approx or None, 'exact': bool(size),
                                   'finished': False}
        self.shown = None

    def update(self, part, done, total=None, estimate=None, finished=False):
        """Feed one progress report for a part; returns (done, total, exact, all_finished) for the whole item."""
        p = self.parts.setdefault(part, {'done': 0, 'total': None, 'exact': False, 'finished': False})
        p['done'] = done or 0
        if finished:
            p['finished'] = True
            p['total'], p['exact'] = (total or p['done'] or p['total']), True
        elif total:
            p['total'], p['exact'] = total, True
        elif not p['exact'] and estimate and (not p['total'] or p['done'] >= self.WARMUP * estimate):
            p['total'] = estimate  # early guesses from the first few fragments are wild: keep the site's guess
        if p['total'] and p['total'] < p['done']:
            p['total'] = p['done']
        all_done = sum(q['done'] for q in self.parts.values())
        known = [q['total'] for q in self.parts.values() if q['total']]
        whole = sum(known) if known else None  # a part not yet sized (often the small audio) is left out
        exact = whole is not None and all(q['exact'] and q['total'] for q in self.parts.values())
        if whole is None:
            self.shown = None
        else:
            # guesses get better as more comes in, so early on only a big change moves the shown size
            steady = self.STEADY + self.EARLY * max(0.0, 1 - all_done / whole)
            if exact or self.shown is None or self.shown < all_done or abs(whole - self.shown) > steady * self.shown:
                self.shown = whole
        shown = max(self.shown, all_done) if self.shown else None
        return all_done, shown, exact, all(q['finished'] for q in self.parts.values())

    @staticmethod
    def text(total, exact):
        if not total:
            return ''
        return human_bytes(total) if exact else f'~{human_bytes(total)}'


def open_path(path):
    try:
        if sys.platform.startswith('win'):
            os.startfile(path)  # noqa
        elif sys.platform == 'darwin':
            subprocess.Popen(['open', path])
        else:
            subprocess.Popen(['xdg-open', path])
    except Exception as e:
        messagebox.showerror(APP_NAME, f'Could not open:\n{path}\n\n{e}')


_YT_RE = re.compile(r'(?:^|//|\.)(?:youtube\.com|youtu\.be|youtube-nocookie\.com)(?:/|$)', re.I)


def has_youtube(jobs):
    """True if any link (or queued item) in a batch is YouTube / YouTube Music."""
    for j in jobs:
        if isinstance(j, str):
            url = j
        else:
            item = j[1]
            url = item if isinstance(item, str) else (item.get('url') or '') + ' ' + (item.get('ie_key') or '')
        if _YT_RE.search(url) or 'Youtube' in url or url.startswith('ytsearch'):
            return True
    return False


GO_EASY_ARGS = ['--sleep-interval', '3', '--max-sleep-interval', '8', '--sleep-requests', '0.5']
GO_EASY_MAX_PARALLEL = 2


def out_folder(s):
    """The download folder for the current mode."""
    if s.get('mode') == 'audio' and s.get('outdir_audio'):
        return s['outdir_audio']
    return s['outdir']


class SettingsError(ValueError):
    """A setting the user needs to fix (shown as-is)."""


def clip_range(s):
    """(start, end) in seconds from the clip boxes, or None for the whole thing. end may be None."""
    from yt_dlp.utils import parse_duration
    a, b = (s.get('clip_start') or '').strip(), (s.get('clip_end') or '').strip()
    if not a and not b:
        return None
    start = parse_duration(a) if a else 0
    end = parse_duration(b) if b else None
    if start is None:
        raise SettingsError(f'Clip start "{a}" is not a time. Use something like 1:30, 90 or 1:02:03.')
    if b and end is None:
        raise SettingsError(f'Clip end "{b}" is not a time. Use something like 2:45, 165 or 1:05:00.')
    if end is not None and end <= start:
        raise SettingsError('The clip end time must be after the start time.')
    return start, end


def _before_ext(template, extra):
    return (template[:-len('.%(ext)s')] + extra + '.%(ext)s'
            if template.endswith('.%(ext)s') else template + extra)


def output_template(s, clip=None):
    """The file-name pattern actually used: the user's pattern plus the Suno ID and clip labels."""
    template = s['template'] or DEFAULTS['template']
    if s.get('suno_id', True) and '%(id)s' not in template:
        template = _before_ext(template, '%(suno_tag|)s')  # Suno only: " [4f85f050]"; empty for other sites
    # only set when another song already has this name: " (Artist)" (see DupeNamePP)
    template = _before_ext(template, '%(grabbit_dupe|)s')
    if clip:
        # keep clips from overwriting (or being skipped because of) the full download
        template = _before_ext(template, ' [clip %(section_start).1f-%(section_end).1fs]' if clip[1] is not None
                               else ' [from %(section_start).1fs]')
    return template


def example_filename(s):
    """What a downloaded file would be called with these settings (for the preview under File name)."""
    try:
        clip = clip_range(s)
    except SettingsError:
        clip = None
    template = output_template(s, clip)
    if s.get('mode') == 'audio':
        fmt = s.get('audio_format') or 'mp3'
        ext = 'opus' if fmt.startswith('Best') else fmt
    else:
        ext = {'Any': 'webm'}.get(s.get('container'), s.get('container') or 'mp4')
    sample = {'id': 'dQw4w9WgXcQ', 'title': 'Example Video', 'ext': ext, 'uploader': 'Example Channel',
              'channel': 'Example Channel', 'upload_date': '20260115', 'timestamp': 1768471200,
              'extractor': 'youtube', 'extractor_key': 'Youtube', 'duration': 245}
    if 'playlist' in template:
        sample.update(playlist='Example Playlist', playlist_title='Example Playlist', playlist_index=3,
                      playlist_count=12, playlist_autonumber=3)
    if clip:
        sample.update(section_start=clip[0], section_end=clip[1] if clip[1] is not None else 245)
    try:
        with yt_dlp.YoutubeDL({'outtmpl': template, 'paths': {'home': out_folder(s) or ''}, 'quiet': True,
                               'no_warnings': True, 'logger': GuiLogger(queue.Queue())}) as y:
            name = y.prepare_filename(sample)
    except Exception as e:
        return f'(this pattern has a problem: {e})'
    return name


def build_args(s):
    """Turn GUI settings into yt-dlp command-line arguments."""
    args = ['--newline', '--no-colors']
    clip = clip_range(s)
    template = output_template(s, clip)
    if clip:
        start, end = clip
        args += ['--download-sections', f'*{start:g}-{end:g}' if end is not None else f'*{start:g}-inf']
        if s.get('clip_precise'):
            args += ['--force-keyframes-at-cuts']
    args += ['-P', out_folder(s), '-o', template]

    if s['mode'] == 'audio':
        args += ['-f', 'bestaudio/best', '-x']
        fmt = s['audio_format']
        args += ['--audio-format', 'best' if fmt.startswith('Best') else fmt]
        q = s['audio_quality']
        args += ['--audio-quality', '0' if q.startswith('Best') else q.upper()[:-1] + 'K']
    else:
        q = s['quality']
        height = None if q == 'Best' else q.split('p')[0]
        cont = s['container']
        if cont == 'mp4':
            # Prefer H.264/AAC streams so the result plays everywhere
            h = f'[height<={height}]' if height else ''
            fmt = (f'bv*{h}[ext=mp4]+ba[ext=m4a]/bv*{h}+ba/b{h}[ext=mp4]/b{h}/b')
        else:
            h = f'[height<={height}]' if height else ''
            fmt = f'bv*{h}+ba/b{h}/b'
        args += ['-f', fmt]
        if cont != 'Any':
            args += ['--merge-output-format', cont]
        if s['subs']:
            args += ['--write-subs', '--sub-langs', s['sub_langs'] or 'en.*', '--embed-subs']

    # WAV has no standard place for cover art; yt-dlp would report an error
    wav = s['mode'] == 'audio' and s['audio_format'] == 'wav'
    if s['embed_thumb'] and not wav:
        args += ['--embed-thumbnail']
    if s['metadata']:
        args += ['--embed-metadata']
    if s['chapters'] and s['mode'] != 'audio':
        args += ['--embed-chapters']
    if s['sponsorblock']:
        args += ['--sponsorblock-remove', 'sponsor,selfpromo,interaction']
    args += ['--yes-playlist' if s['playlist'] == 'Whole playlist' else '--no-playlist']
    if s['cookies_browser'] != 'None':
        args += ['--cookies-from-browser', s['cookies_browser']]
    if s['rate_limit'].strip():
        args += ['-r', s['rate_limit'].strip()]
    if s.get('only_new'):
        args += ['--download-archive', ARCHIVE_PATH]
    if s.get('live_from_start'):
        args += ['--live-from-start']
    if not s['skip_existing']:
        args += ['--force-overwrites']
    if s['extra_args'].strip():
        args += split_args(s['extra_args'])
    return args


_SKIP_HISTORY_RE = re.compile(r'^\[download\] (?:(?P<id>[^\s:]+): )?(?P<title>.*?)\s*has already been recorded in the archive')
_SKIP_EXISTS_RE = re.compile(r'^\[download\] (?P<path>.+?) has already been downloaded$')


class ItemCancelled(DownloadCancelled):
    """One item was cancelled from its right-click menu; the rest of the batch carries on."""

    def __init__(self, msg=None, key=None):
        super().__init__(msg)
        self.key = key


class GuiLogger:
    def __init__(self, q, on_error=None, on_exists=None):
        self.q = q
        self.on_error = on_error
        self.on_exists = on_exists

    def _skip(self, msg):
        m = _SKIP_HISTORY_RE.match(msg)
        if m:
            title = m.group('title') or m.group('id') or 'item'
            self.q.put(('skipped', {'key': m.group('id'), 'title': title, 'reason': 'history'}))
            self.q.put(('log', f'Skipped (already in your download history): {title}'))
            return True
        m = _SKIP_EXISTS_RE.match(msg)
        if m:
            if self.on_exists:
                self.on_exists(m.group('path'))
            self.q.put(('log', f'Skipped (file already in the folder): {os.path.basename(m.group("path"))}'))
            return True
        return False

    def debug(self, msg):
        # yt-dlp routes normal [info] messages through debug(); hide true debug noise
        if msg.startswith('[debug] '):
            return
        if msg.startswith('[download]') and '%' in msg:
            return  # progress lines are shown in the table instead
        if self._skip(msg):
            return
        self.q.put(('log', msg))

    def info(self, msg):
        if self._skip(msg):
            return
        self.q.put(('log', msg))

    def warning(self, msg):
        self.q.put(('log', 'WARNING: ' + msg))

    def error(self, msg):
        if self.on_error:
            self.on_error()
        low = msg.lower()
        if 'confirm you' in low and 'not a bot' in low:
            self.q.put(('bot_check', None))
        self.q.put(('log', msg))


class Worker(threading.Thread):
    """Runs downloads. `jobs` is a list of URLs, or of ('url', url, None) / ('entry', entry, extra) tuples
    (the latter is how failed playlist items are retried with their playlist numbering intact)."""

    LIVE_RECHECK = (300, 20, 60)  # seconds between checks: scheduled later, due now, channel not live

    def __init__(self, jobs, args, q, parallel=1, args_whole=None, clip_confirmed=False, clean_on_cancel=True,
                 format_overrides=None, item_picks=None, wait_live=False, playback=None, suno_settings=None):
        super().__init__(daemon=True)
        self.playback = playback
        self.suno_settings = suno_settings
        self._auto_player = None
        if suno_settings and not playback:
            fmt = suno_settings['audio_format']
            self._auto_player = SunoPlayback(output=fmt if suno_settings['mode'] == 'audio'
                                            and not fmt.startswith('Best') else 'Original M4A')
        self.wait_live = wait_live  # wait for scheduled streams and premieres instead of failing on them
        self._live_keys = set()     # items being recorded live: Cancel stops them and keeps the recording
        self._live_stopping = set()
        self._live_sizes = {}       # item -> {format: bytes}: "from the start" records video and audio side by side
        self._meters = {}           # item -> RateMeter: steady speed and ETA across fragments and parts
        self._sizes = {}            # item -> SizeTracker: steady total size across fragments and parts
        # links added with Download while the batch runs go into the same queue (see add_jobs)
        self._queue = queue.Queue()
        self._jobs_lock = threading.Lock()
        self._closed = False
        self._add_total = None
        # a live recording or a wait can last hours, so it doesn't hold one of the concurrent slots:
        # a thread that takes one on gets a stand-in, and the extra thread leaves once things free up
        self._threads = []
        self._freed = set()         # threads busy with a live recording or a wait
        self._spawn = None
        self.item_picks = dict(item_picks or {})  # playlist link -> ids of the only items to download
        self._name_claims = ({}, threading.Lock())  # file name -> id, so two songs never share a name
        self.format_overrides = dict(format_overrides or {})  # link -> exact format for that link only
        self.clean_on_cancel = clean_on_cancel
        self._started_at = time.time()
        self._touched = {}       # item id -> files yt-dlp wrote for it (partial downloads, pieces, temp files)
        self._finished = set()   # item ids whose file reached its final place
        self.cancel_keys = set() # items cancelled one by one from the list
        # args_whole: the same settings without the clip, used if the user chooses to download a playlist whole
        self.args_whole = args_whole
        self._clip_choice = 'clip' if clip_confirmed else None
        self._ask_lock = threading.Lock()
        self.jobs = [('url', j, None) if isinstance(j, str) else tuple(j) for j in jobs]
        self.args, self.q = args, q
        self.parallel = max(1, int(parallel or 1))
        player_limit = min(self.parallel, SunoPlayback.MAX_PARALLEL)
        self._player_slots = threading.BoundedSemaphore(player_limit)
        if playback:
            self.parallel = player_limit
        self.cancel = threading.Event()
        self.errors = 0
        self._lock = threading.Lock()
        self._tl = threading.local()
        self._root = {}          # id(playlist item) -> the link it came from
        self._failed_roots = set()
        self._key_roots = {}     # (site, video id) -> every pasted link that contains that video
        self._existing = set()   # files yt-dlp found already in the folder (skipped, not downloaded)

    @property
    def urls(self):
        return [j[1] for j in self.jobs if j[0] == 'url']

    def _on_exists(self, path):
        with self._lock:
            self._existing.add(os.path.normcase(os.path.abspath(path)))

    def _on_error(self):
        with self._lock:
            self.errors += 1
        self._tl.errors = getattr(self._tl, 'errors', 0) + 1

    def cancel_item(self, key):
        with self._lock:
            self.cancel_keys.add(key)

    def add_jobs(self, urls, format_overrides=None, item_picks=None):
        """Add links to the running batch. False if it is already finishing (start a new one instead)."""
        with self._jobs_lock:
            if self._closed or self.cancel.is_set() or self._add_total is None:
                return False
            self.format_overrides.update(format_overrides or {})
            self.item_picks.update(item_picks or {})
            for u in urls:
                job = ('url', u, None)
                self.jobs.append(job)
                self._queue.put(job)
            self._add_total(len(urls))
        self._fill_slots()
        return True

    def _free_slot(self):
        """This thread will be busy for a long time (live recording or waiting): let another thread in."""
        with self._lock:
            self._freed.add(threading.get_ident())
        self._fill_slots()

    def _fill_slots(self):
        with self._lock:
            alive = [t for t in self._threads if t.is_alive()]
            need = self.parallel + len(self._freed) - len(alive)
            if self._spawn is None or need <= 0 or self._closed:
                return
            for _ in range(need):
                t = threading.Thread(target=self._spawn, daemon=True)
                self._threads.append(t)
                t.start()

    def _thread_should_leave(self):
        """After a job: True if this thread is an extra one that is no longer needed."""
        with self._lock:
            self._freed.discard(threading.get_ident())
            alive = [t for t in self._threads if t.is_alive() and not getattr(t, '_leaving', False)]
            if len(alive) > self.parallel + len(self._freed):
                threading.current_thread()._leaving = True
                return True
            return False

    def live_should_stop(self, key):
        """Called while a live stream records: True once the user has cancelled it (or the whole batch)."""
        stop = self.cancel.is_set() or key in self.cancel_keys
        if stop and key not in self._live_stopping:
            with self._lock:
                self._live_stopping.add(key)
            self.q.put(('log', 'Stopping the live recording and keeping what was recorded so far…'))
            self.q.put(('live_stopping', {'key': key}))
        return stop

    def _track(self, key, *paths):
        paths = [p for p in paths if p]
        if paths:
            with self._lock:
                self._touched.setdefault(key, set()).update(paths)

    def _suno_progress(self, key, clip, percent):
        if key in self.cancel_keys:
            raise ItemCancelled('Cancelled during Suno playback', key)
        title = clip.get('title') or key
        self._tl.song = {'id': key, 'title': title}
        self.q.put(('progress', {
            'key': key, 'title': title, 'url': f'https://suno.com/song/{key}',
            'thumb': clip.get('image_large_url') or clip.get('image_url'),
            'status': 'downloading', 'pct': percent, 'format_id': 'playback',
            'size': '', 'speed': '', 'eta': '', 'fragment': (None, None),
        }))

    def _hook(self, d):
        info = d.get('info_dict') or {}
        key = info.get('id') or d.get('filename') or '?'
        # note every file this item writes, so a cancel can tidy them up
        self._track(key, d.get('tmpfilename'), d.get('filename'), info.get('_filename'), info.get('filepath'))
        live = bool(info.get('is_live'))
        if live:  # a cancelled live recording stops cleanly instead (see live_should_stop)
            with self._lock:
                self._live_keys.add(key)
        else:
            if self.cancel.is_set():
                raise DownloadCancelled('Cancelled by user')
            if key in self.cancel_keys:
                raise ItemCancelled(f'Cancelled {info.get("title") or key}', key)
        # The loopback copy happens after playback. Don't reset the progress bar to zero.
        if getattr(self._tl, 'song', None) and info.get('format_id') == 'playback' and d.get('status') == 'downloading':
            return
        total = None if live else d.get('total_bytes') or d.get('total_bytes_estimate')
        done = d.get('downloaded_bytes') or 0
        if live:
            with self._lock:
                sizes = self._live_sizes.setdefault(key, {})
                sizes[info.get('format_id') or d.get('tmpfilename') or '?'] = done
                done = sum(sizes.values())
                speed, _ = self._meters.setdefault(key, RateMeter()).update('live', done, hint_speed=d.get('speed'))
            self.q.put(('progress', {
                'key': key, 'live': True,
                'title': info.get('title') or os.path.basename(d.get('filename') or ''),
                'url': info.get('webpage_url') or info.get('original_url'),
                'status': d.get('status'),
                'elapsed': d.get('elapsed'),
                'size': human_bytes(done) if done else '',
                'speed': speed,
                'stopping': key in self._live_stopping,
                'pct': None, 'eta': '', 'fragment': (None, None), 'format_id': info.get('format_id'),
                'thumb': info.get('thumbnail') or _pick_thumb(info.get('thumbnails')),
            }))
            return
        status = d.get('status')
        with self._lock:
            sizes, plan = self._sizes.get(key), info.get('grabbit_parts')
            if sizes is None or (plan is not None and sizes.plan is not plan):  # a new try starts afresh
                sizes = self._sizes[key] = SizeTracker(plan)
            done, total, exact, all_finished = sizes.update(
                info.get('format_id') or d.get('tmpfilename') or '?', done, d.get('total_bytes'),
                d.get('total_bytes_estimate'), finished=status == 'finished')
            speed, eta = self._meters.setdefault(key, RateMeter()).update(
                'item', done, total, hint_speed=d.get('speed'), hint_eta=d.get('eta'))
        if status == 'finished' and not all_finished:
            status = 'downloading'  # the video part is done but the audio part is still to come
        self.q.put(('progress', {
            'key': key,
            'title': info.get('title') or os.path.basename(d.get('filename') or ''),
            'url': info.get('webpage_url') or info.get('original_url'),
            'status': status,
            'pct': min(100.0, done / total * 100) if total else None,
            'size': SizeTracker.text(total, exact),
            'speed': speed,
            'eta': eta,
            'fragment': (d.get('fragment_index'), d.get('fragment_count')),
            'format_id': info.get('format_id'),
            'thumb': info.get('thumbnail') or _pick_thumb(info.get('thumbnails')),
        }))

    def _pp_hook(self, d):
        info = d.get('info_dict') or {}
        key = info.get('id') or '?'
        if d.get('status') == 'finished' and d.get('postprocessor') == 'MoveFiles':
            with self._lock:
                self._finished.add(key)
        else:
            self._track(key, info.get('filepath'), info.get('_filename'))
        if key in self._live_keys:
            pass  # a stopped live recording is finished like any other download, so it is kept
        elif self.cancel.is_set():
            raise DownloadCancelled('Cancelled by user')
        elif key in self.cancel_keys and not (d.get('status') == 'finished' and d.get('postprocessor') == 'MoveFiles'):
            raise ItemCancelled(f'Cancelled {info.get("title") or key}', key)
        if d.get('status') == 'started':
            self.q.put(('pp', {'key': key, 'title': info.get('title'), 'pp': d.get('postprocessor')}))
        elif d.get('status') == 'finished' and d.get('postprocessor') == 'MoveFiles':
            ie = info.get('extractor_key') or info.get('ie_key')
            self.q.put(('done_item', {'key': key, 'path': info.get('filepath'),
                                      'url': info.get('webpage_url') or info.get('original_url'),
                                      'title': info.get('title'),
                                      'site': info.get('extractor_key') or info.get('extractor') or '',
                                      'archive': make_archive_id(ie, info['id']) if ie and info.get('id') else None,
                                      'skipped': bool(info.get('filepath')) and os.path.normcase(
                                          os.path.abspath(info['filepath'])) in self._existing}))

    def _clip_decision(self, n, title):
        """A clip is set and a playlist turned out to have n items: ask the user once per run."""
        if not self.args_whole:
            return 'clip'
        with self._ask_lock:
            if self._clip_choice is None:
                answer = threading.Event()
                box = {}
                self.q.put(('ask_clip', {'n': n, 'title': title, 'event': answer, 'box': box}))
                while not answer.wait(0.2):
                    if self.cancel.is_set():
                        return 'cancel'
                self._clip_choice = box.get('answer') or 'cancel'
            return self._clip_choice

    def _opts(self, args=None, player=None):
        opts = dict(yt_dlp.parse_options(args or self.args).ydl_opts)
        player = player or self.playback
        if player:
            opts.update(suno_capture=player, suno_cancel=self.cancel, suno_progress=self._suno_progress)
            if player.output == 'Original M4A':
                # Suno's Opus-in-MP4 requires the MP4 muxer. FFmpeg guesses iPod from .m4a.
                pp_args = opts.get('postprocessor_args') or {}
                for name in ('metadata', 'embedthumbnail'):
                    pp_args[name + '+ffmpeg_o'] = ['-f', 'mp4']
                opts['postprocessor_args'] = pp_args
        opts['logger'] = GuiLogger(self.q, self._on_error, self._on_exists)
        opts['progress_hooks'] = [self._hook]
        opts['postprocessor_hooks'] = [self._pp_hook]
        opts['noprogress'] = True
        opts['quiet'] = False
        return opts

    def _expand(self, ydl, url):
        """Return (entries, info): playlist items as jobs, or info to process directly."""
        wait = self.wait_live and not ydl.params.get('suno_capture')
        info = self._resolve_or_wait(ydl, url) if wait else self._resolve(ydl, url)
        if not info:
            return [], None
        if info.get('_type') not in ('playlist', 'multi_video') or ydl.params.get('lazy_playlist'):
            return None, info
        ydl.params['extract_flat'] = 'in_playlist'
        try:
            res = ydl.process_ie_result(info, download=False)
        finally:
            ydl.params.pop('extract_flat', None)
        if not res:
            return [], None
        entries = list(res.get('entries') or [])
        if any((e or {}).get('_type') not in ('url', 'url_transparent') for e in entries):
            return None, None  # unusual playlist: let yt-dlp download it in one go
        indices = res.get('requested_entries') or list(range(1, len(entries) + 1))
        common = yt_dlp.YoutubeDL._playlist_infodict(res, n_entries=len(entries))
        if res.get('playlist_count') and len(entries) < res['playlist_count'] and ydl.params.get('download_archive'):
            skipped = res['playlist_count'] - len(entries)
            self.q.put(('log', f'{skipped} item(s) already downloaded earlier — skipping them'))
        jobs = []
        for n, (idx, entry) in enumerate(zip(indices, entries), 1):
            jobs.append((dict(entry), {**common, 'playlist_index': idx, 'playlist_autonumber': n}))
        return jobs, None

    @staticmethod
    def _resolve(ydl, url):
        info = ydl.extract_info(url, download=False, process=False)
        for _ in range(10):  # follow redirect-style results (short links, channel -> videos tab)
            if not info or info.get('_type') not in ('url', 'url_transparent'):
                break
            info = ydl.extract_info(info['url'], download=False, process=False, ie_key=info.get('ie_key'))
        return info

    def _resolve_or_wait(self, ydl, url):
        """Like _resolve, but a stream or premiere that hasn't started yet (or a channel that isn't live) is
        waited for: the row shows a countdown, and the link is checked again until it goes live."""
        key, title, release, tries = url, None, None, 0
        while True:
            real = ydl.params.get('logger')
            held = _HeldLogger(real, show_info=tries == 0)
            saved = ydl.params.get('ignore_no_formats_error')
            ydl.params.update(logger=held, ignore_no_formats_error=True)  # "starts in 2 hours" is not an error
            try:
                info, err = self._resolve(ydl, url), None
            except Exception as e:
                info, err = None, e
            finally:
                ydl.params['logger'] = real
                ydl.params['ignore_no_formats_error'] = saved
            tries += 1
            upcoming = bool(info) and info.get('live_status') == 'is_upcoming' and not info.get('formats')
            not_live = not info and any(_NOT_LIVE_RE.search(m) for m in held.errors + [str(err or '')])
            if not (upcoming or not_live):
                if tries > 1 and info:
                    if key != url or info.get('id'):
                        self.q.put(('live_now', {'old': key, 'key': info.get('id') or key,
                                                 'title': info.get('title') or title}))
                    self.q.put(('log', f'{info.get("title") or title or url} is live now — recording'))
                if err is None and not held.errors and (not info or info.get('formats') or info.get('url')
                                                        or info.get('_type') not in (None, 'video')):
                    held.replay()
                    return info
                return self._resolve(ydl, url)  # an ordinary failure: let it fail and report the normal way
            if info:
                key = info.get('id') or key
                title = info.get('title') or title
                release = info.get('release_timestamp') or release
            now = time.time()
            far, soon, offline = self.LIVE_RECHECK
            if upcoming and release and release > now + soon:
                delay = min(release - now, far)  # look again at least every 5 minutes: schedules move
            elif upcoming:
                delay = soon                     # due any moment
            else:
                delay = offline                  # a channel that isn't live: check every minute
            if tries == 1:
                self._free_slot()
                when = (f'starts {time.strftime("%a %H:%M", time.localtime(release))}' if release and release > now
                        else 'not live yet')
                self.q.put(('log', f'Waiting for {title or url} to go live ({when}). '
                                   'Cancel it from its right-click menu to stop waiting.'))
            end = now + delay
            while True:
                if self.cancel.is_set():
                    raise DownloadCancelled('Cancelled by user')
                if key in self.cancel_keys or url in self.cancel_keys:
                    raise ItemCancelled(f'Stopped waiting for {title or url}', key)
                left = end - time.time()
                if left <= 0:
                    break
                self.q.put(('waiting', {'key': key, 'old': url, 'title': title or url, 'url': url,
                                        'starts_in': (release - time.time()) if release else None,
                                        'check_in': left}))
                self.cancel.wait(min(1, left))

    def _run_jobs(self, base_opts):
        jobs = self._queue
        stop = threading.Event()
        counts = {'total': 0, 'done': 0}

        def add_total(n):
            with self._lock:
                counts['total'] += n
            self.q.put(('overall', dict(counts)))

        def finish_one():
            with self._lock:
                counts['done'] += 1
            self.q.put(('overall', dict(counts)))

        for job in self.jobs:
            jobs.put(job)
        add_total(len(self.jobs))
        self._add_total = add_total

        def video_key(kind, item, info=None):
            if kind == 'url':
                return (info.get('extractor_key') or info.get('ie_key'), info.get('id')) if info and info.get('id') else None
            return (item.get('ie_key'), item.get('id') or item.get('url'))

        def claim(key, root):
            """True if this video should be downloaded now; False if it's already part of this batch."""
            if not key:
                return True
            with self._lock:
                roots = self._key_roots.setdefault(key, set())
                first = not roots
                if root:
                    roots.add(root)
                return first

        def failed(kind, item, extra, info=None):
            info = info or self._tl.song
            root = item if kind == 'url' else self._root.get(id(item))
            with self._lock:
                if root:
                    self._failed_roots.add(root)
                # every pasted link that shares this video failed too
                self._failed_roots.update(self._key_roots.get(video_key(kind, item, info), ()))
            if kind in ('entry', 'entry_whole'):
                key = item.get('id') or item.get('url')
                title, url = item.get('title') or item.get('url'), item.get('url')
            else:
                key = (info or {}).get('id') or item
                title, url = (info or {}).get('title') or item, item
            self.q.put(('item_failed', {'key': key, 'title': title, 'url': url, 'job': (kind, item, extra)}))

        def worker():
            _LIVE_TL.worker = self
            try:
                ydl = make_ydl(dict(base_opts))
                ydl._grabbit_claims = self._name_claims
            except Exception as e:
                self._on_error()
                self.q.put(('log', f'ERROR: could not start yt-dlp: {e}'))
                return
            # Keep the audio folder, format and sign-in isolated from other sites in a mixed batch.
            clients = {(False, False): ydl}
            with ExitStack() as stack:
                stack.enter_context(ydl)

                def client_for(suno, whole):
                    key = (suno, whole)
                    if key not in clients:
                        if suno:
                            settings = self._auto_player.settings(self.suno_settings)
                            if whole:
                                settings.update(clip_start='', clip_end='')
                            opts = self._opts(build_args(settings), self._auto_player)
                        else:
                            opts = self._opts(self.args_whole)
                        client = stack.enter_context(make_ydl(opts))
                        client._grabbit_claims = self._name_claims
                        clients[key] = client
                    return clients[key]

                while not stop.is_set():
                    try:
                        kind, item, extra = jobs.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    info = None
                    self._tl.song = None
                    player = None
                    before = getattr(self._tl, 'errors', 0)
                    try:
                        if self.cancel.is_set():
                            continue
                        if kind != 'url' and isinstance(item, dict) and item.get('id') in self.cancel_keys:
                            raise ItemCancelled('cancelled before it started')
                        url = item if kind == 'url' else item.get('url') or ''
                        root = self._root.get(id(item)) or (extra or {}).get('playlist_webpage_url') or ''
                        auto = bool(self._auto_player and not SunoLibraryIE.suitable(root)
                                    and any(ie.suitable(url) for ie in (SunoIE, SunoPlaylistIE, SunoProfileIE)))
                        if auto or self.playback:
                            self._player_slots.acquire()
                            player = self._auto_player if auto else self.playback
                            if self.cancel.is_set():
                                continue
                            if kind != 'url' and item.get('id') in self.cancel_keys:
                                raise ItemCancelled('cancelled while waiting for Suno playback')
                        ydl = client_for(auto, kind == 'entry_whole')
                        if kind == 'url':
                            self.q.put(('log', f'=== {item}'))
                            entries, info = self._expand(ydl, item)
                            if entries is None and info and (info.get('is_live')
                                                             or info.get('live_status') == 'is_live'):
                                self._free_slot()
                            if entries is None:
                                if info is not None and not claim(video_key('url', item, info), item):
                                    self.q.put(('log', f'Skipping {info.get("title") or item}: '
                                                       'already being downloaded in this batch'))
                                elif info is not None:
                                    spec = None if auto else self.format_overrides.get(item)
                                    if spec:  # this link has an exact quality chosen in the Formats window
                                        saved = ydl.format_selector, ydl.params.get('format')
                                        ydl.format_selector = ydl.build_format_selector(spec)
                                        ydl.params['format'] = spec
                                    try:
                                        ydl.process_ie_result(info, download=True)
                                    finally:
                                        if spec:
                                            ydl.format_selector, ydl.params['format'] = saved
                                else:
                                    ydl.download([item])
                            if entries and item in self.item_picks:
                                picks = self.item_picks[item]
                                total = len(entries)
                                entries = [(e, ex) for e, ex in entries if e.get('id') in picks]
                                self.q.put(('log', f'Only the {len(entries)} item(s) you picked, of {total}'))
                            if entries:
                                pl = entries[0][1].get('playlist') or item
                                entry_kind = 'entry'
                                if self.args_whole and len(entries) > 1:
                                    choice = self._clip_decision(len(entries), pl)
                                    if choice == 'cancel':
                                        self.cancel.set()
                                        continue
                                    if choice == 'whole':
                                        entry_kind = 'entry_whole'
                                self.q.put(('log', f'Playlist "{pl}": {len(entries)} item(s), '
                                                   f'{self.parallel} at a time'
                                                   + (' — downloading whole, no clip' if entry_kind == 'entry_whole'
                                                      else ' — clipping each' if self.args_whole else '')))
                                for entry, ex in entries:
                                    if entry.get('id'):
                                        self.q.put(('queued', {'key': entry['id'], 'url': entry.get('url'),
                                                               'title': entry.get('title') or entry.get('url'),
                                                               'thumb': entry.get('thumbnail')
                                                               or _pick_thumb(entry.get('thumbnails'))}))
                                    self._root[id(entry)] = item
                                    jobs.put((entry_kind, entry, ex))
                                add_total(len(entries) - 1)  # the playlist itself was a placeholder
                                continue
                        elif not claim(video_key(kind, item), self._root.get(id(item))):
                            self.q.put(('log', f'Skipping {item.get("title") or item.get("url")}: '
                                               'already being downloaded in this batch'))
                            if item.get('id'):
                                self.q.put(('item_dup', {'key': item['id']}))
                        else:
                            if item.get('live_status') == 'is_live':
                                self._free_slot()
                            ydl.process_ie_result(dict(item), download=True, extra_info=extra)
                        if getattr(self._tl, 'errors', 0) > before:
                            failed(kind, item, extra, info)
                        finish_one()
                    except ItemCancelled as e:
                        key = getattr(e, 'key', None) or ((info or {}).get('id') if kind == 'url' else item.get('id'))
                        root = item if kind == 'url' else self._root.get(id(item))
                        with self._lock:
                            if root:
                                self._failed_roots.add(root)  # not finished, so its link stays in the box
                        if self.clean_on_cancel and key:
                            self._clean_up_unfinished({key})
                        self.q.put(('item_cancelled', {'key': key, 'job': (kind, item, extra)}))
                        finish_one()
                    except DownloadCancelled:
                        self.cancel.set()
                    except Exception as e:
                        if not str(e).startswith('ERROR'):  # yt-dlp errors were already logged
                            self._on_error()
                            self.q.put(('log', f'ERROR: {e}'))
                        if not self.cancel.is_set():
                            failed(kind, item, extra, info)
                        finish_one()
                    finally:
                        if player:
                            try:
                                player.close()
                            finally:
                                self._player_slots.release()
                        jobs.task_done()
                    if self._thread_should_leave():
                        break

        self._spawn = worker
        self._fill_slots()
        # wait until every job is done, or every thread has died (never hang)
        while True:
            with self._jobs_lock:
                with self._lock:
                    threads = list(self._threads)
                if not (jobs.unfinished_tasks and any(t.is_alive() for t in threads)):
                    self._closed = True  # from here on, Download starts a new batch instead
                    break
            time.sleep(0.2)
        stop.set()
        for t in threads:
            t.join()

    def _leftovers(self, keys=None):
        """Files belonging to items that didn't finish: partial downloads, separate video/audio pieces,
        fragments, half-merged temp files and resume markers. Only files changed during this run."""
        import glob
        from yt_dlp.utils import prepend_extension
        with self._lock:
            unfinished = {k: set(v) for k, v in self._touched.items()
                          if k not in self._finished and (keys is None or k in keys)}
            protected = set(self._existing)
        found = set()
        for paths in unfinished.values():
            for p in paths:
                cands = {p, p + '.part', p + '.ytdl', p + '.part.ytdl', prepend_extension(p, 'temp')}
                if p.endswith('.part'):
                    cands |= {p[:-5], p[:-5] + '.ytdl'}
                for base in (p, p[:-5] if p.endswith('.part') else p):
                    cands.update(glob.glob(glob.escape(base) + '.part-Frag*'))
                    cands.update(glob.glob(glob.escape(base) + '-Frag*'))
                for c in cands:
                    try:
                        full = os.path.normcase(os.path.abspath(c))
                        if (full not in protected and os.path.isfile(c)
                                and os.path.getmtime(c) >= self._started_at - 2):
                            found.add(c)
                    except OSError:
                        pass
        return sorted(found)

    def _clean_up_unfinished(self, keys=None):
        files = self._leftovers(keys)
        removed, stuck = [], []
        for f in files:
            for attempt in range(6):  # FFmpeg may still be letting go of a file for a moment
                try:
                    os.remove(f)
                    removed.append(f)
                    break
                except FileNotFoundError:
                    break
                except OSError:
                    time.sleep(0.5)
            else:
                stuck.append(f)
        if removed:
            self.q.put(('log', f'Cleaned up {len(removed)} unfinished file(s): '
                               + ', '.join(os.path.basename(f) for f in removed[:5])
                               + (' …' if len(removed) > 5 else '')))
        if stuck:
            self.q.put(('log', f'WARNING: could not delete {len(stuck)} unfinished file(s) (still in use): '
                               + ', '.join(os.path.basename(f) for f in stuck[:5])))

    def run(self):
        try:
            self._run_jobs(self._opts())
            if self.cancel.is_set():
                raise DownloadCancelled('Cancelled by user')
            roots = self.urls
            self.q.put(('urls_done', {'done': [u for u in roots if u not in self._failed_roots],
                                      'failed': [u for u in roots if u in self._failed_roots]}))
            ok = self.errors == 0
        except DownloadCancelled:
            self.q.put(('log', 'Download cancelled.'))
            if self.clean_on_cancel:
                self._clean_up_unfinished()
            ok = None
        except SystemExit as e:
            ok = False
            self.q.put(('log', f'Invalid options (exit {e.code}). Check "Extra arguments".'))
        except Exception as e:
            ok = False
            self.q.put(('log', f'ERROR: {e}'))
        self.q.put(('finished', ok))


def fmt_time(sec):
    """90.5 -> '1:30.5', 3723 -> '1:02:03'."""
    if sec is None:
        return ''
    sec = max(0.0, float(sec))
    whole = int(sec)
    tenths = int(round((sec - whole) * 10))
    if tenths == 10:
        whole, tenths = whole + 1, 0
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    out = f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'
    return out + (f'.{tenths}' if tenths else '')


_NO_WINDOW = 0x08000000 if sys.platform.startswith('win') else 0


def _run_ffmpeg(args, timeout=60):
    ff = shutil.which('ffmpeg')
    if not ff:
        raise RuntimeError('FFmpeg was not found, so previews are not available.')
    r = subprocess.run([ff, '-hide_banner', '-loglevel', 'error', '-nostdin', *args],
                       capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)
    if r.returncode != 0:
        msg = (r.stderr or b'').decode('utf-8', 'replace').strip().splitlines()
        raise RuntimeError(msg[-1] if msg else f'FFmpeg failed ({r.returncode})')
    return r.stdout


def _ff_input(src, seek=None):
    url, headers = src
    args = []
    if seek:
        args += ['-ss', f'{seek:.3f}']
    if headers:
        args += ['-headers', ''.join(f'{k}: {v}\r\n' for k, v in headers.items())]
    return args + ['-i', url]


def _pick_stream(formats, want_video):
    ok_proto = ('https', 'http', 'm3u8', 'm3u8_native')
    cands = []
    for f in formats or []:
        if not f.get('url') or (f.get('protocol') or 'https') not in ok_proto:
            continue
        has_v = f.get('vcodec') != 'none'
        has_a = f.get('acodec') != 'none'
        if want_video and has_v:
            # small and over plain HTTP(S) seeks fastest
            cands.append(((f.get('protocol') or 'https').startswith('m3u8'), abs((f.get('height') or 360) - 360), f))
        elif not want_video and has_a:
            cands.append((has_v, (f.get('protocol') or 'https').startswith('m3u8'), -(f.get('abr') or f.get('tbr') or 0), f))
    if not cands:
        return None
    cands.sort(key=lambda c: c[:-1])
    return cands[0][-1]


class _RangeRelay:
    """Local HTTP relay for previews. FFmpeg asks for "bytes=N-" (everything from N on); hosts such as
    YouTube refuse that with 403 and only serve bounded pieces. The relay fetches bounded pieces, as
    yt-dlp's own downloader does, and streams them to FFmpeg, so seeking works normally."""
    CHUNK = 2 << 20  # small pieces: a preview frame only needs a little data

    def __init__(self):
        self.streams = {}
        self.server = None
        self.lock = threading.Lock()

    def register(self, url, headers, size=None, chunk=None):
        import secrets
        with self.lock:
            if not self.server:
                from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
                relay = self

                class Handler(BaseHTTPRequestHandler):
                    protocol_version = 'HTTP/1.1'

                    def log_message(self, *a):
                        pass

                    def do_HEAD(self):
                        relay._serve(self, head=True)

                    def do_GET(self):
                        relay._serve(self)

                self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
                self.server.daemon_threads = True
                threading.Thread(target=self.server.serve_forever, daemon=True).start()
            token = secrets.token_hex(8)
            self.streams[token] = {'url': url, 'headers': dict(headers or {}), 'size': size,
                                   'chunk': chunk or self.CHUNK,
                                   'slots': threading.BoundedSemaphore(3)}  # hosts dislike many at once
            return f'http://127.0.0.1:{self.server.server_address[1]}/s/{token}'

    def owns(self, url):
        return bool(self.server) and url.startswith(f'http://127.0.0.1:{self.server.server_address[1]}/s/')

    def _open(self, st, a, b):
        import urllib.request
        req = urllib.request.Request(st['url'], headers={**st['headers'], 'Range': f'bytes={a}-{b}'})
        return urllib.request.urlopen(req, timeout=30, context=_https_context())

    def _size(self, st):
        for attempt in range(3):
            if st['size']:
                break
            try:
                with st['slots'], self._open(st, 0, 0) as r:
                    m = re.search(r'/(\d+)', r.headers.get('Content-Range') or '')
                    st['size'] = int(m.group(1)) if m else None
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(0.6 * (attempt + 1))
        return st['size']

    def _serve(self, h, head=False):
        m = re.fullmatch(r'/s/(\w+)', h.path)
        st = self.streams.get(m.group(1)) if m else None
        if not st:
            return h.send_error(404)
        try:
            size = self._size(st)
        except Exception as e:
            return h.send_error(502, str(e)[:200])
        if not size:
            return h.send_error(502, 'The video host did not report a size')
        a, b, partial = 0, size - 1, False
        rm = re.match(r'bytes=(\d*)-(\d*)', h.headers.get('Range') or '')
        if rm and (rm.group(1) or rm.group(2)):
            partial = True
            if rm.group(1):
                a = int(rm.group(1))
                if rm.group(2):
                    b = min(int(rm.group(2)), size - 1)
            else:  # "bytes=-N": the last N bytes
                a = max(0, size - int(rm.group(2)))
        if a >= size:
            h.send_response(416)
            h.send_header('Content-Range', f'bytes */{size}')
            h.send_header('Content-Length', '0')
            h.end_headers()
            return
        h.send_response(206 if partial else 200)
        h.send_header('Content-Type', 'application/octet-stream')
        h.send_header('Accept-Ranges', 'bytes')
        h.send_header('Content-Length', str(b - a + 1))
        if partial:
            h.send_header('Content-Range', f'bytes {a}-{b}/{size}')
        h.end_headers()
        if head:
            return
        pos, failures = a, 0
        while pos <= b:
            end = min(b, pos + st['chunk'] - 1)
            got = 0
            try:
                with st['slots'], self._open(st, pos, end) as r:
                    while pos <= end:
                        data = r.read(min(65536, end - pos + 1))
                        if not data:
                            break
                        try:
                            h.wfile.write(data)
                        except OSError:
                            return  # FFmpeg hung up: it has what it needed
                        pos += len(data)
                        got += len(data)
                if pos <= end:
                    raise OSError('the host sent less than asked')
                failures = 0
            except Exception:
                # the host refused or dropped this piece: try again from where we got to
                failures = 0 if got else failures + 1
                if failures > 3:
                    return
                time.sleep(0.5 * failures)


_RANGE_RELAY = _RangeRelay()


def _needs_relay(f):
    """Streams whose host requires bounded range requests (yt-dlp marks these with a chunk size)."""
    return bool((f.get('downloader_options') or {}).get('http_chunk_size')
                and re.match(r'https?://', f.get('url') or ''))


from yt_dlp.postprocessor.common import PostProcessor  # noqa: E402


def _same_name_files(path):
    """Media files that already have this name (any extension: the song may have become an .mp3)."""
    folder = os.path.dirname(path) or '.'
    base = os.path.basename(os.path.splitext(path)[0])
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    out = []
    for n in names:
        stem, ext = os.path.splitext(n)
        if stem == base and ext.lstrip('.').lower() in MEDIA_EXTS:
            out.append(os.path.join(folder, n))
    return out


def _file_tags(path):
    """A media file's tags (lower-case keys), via ffprobe. {} if unreadable."""
    probe = shutil.which('ffprobe')
    if not probe:
        return {}
    try:
        r = subprocess.run([probe, '-v', 'error', '-show_entries', 'format_tags', '-of', 'json', path],
                           capture_output=True, timeout=20, creationflags=_NO_WINDOW)
        tags = (json.loads(r.stdout or b'{}').get('format') or {}).get('tags') or {}
        return {str(k).lower(): str(v) for k, v in tags.items()}
    except Exception:
        return {}


def _people(info):
    names = [info.get(k) for k in ('artist', 'creator', 'uploader', 'channel', 'album_artist')]
    names += [a for a in info.get('artists') or [] if isinstance(a, str)]
    return {n.strip().casefold() for n in names if isinstance(n, str) and n.strip()}


def belongs_to_another(path, info):
    """True when the file at `path` is clearly a different video/song than `info` (same name, other artist)."""
    vid = str(info.get('id') or '')
    tags = _file_tags(path)
    blob = ' '.join(tags.values())
    if vid and vid in blob:
        return False  # it's this very song
    if re.search(r'\b[a-z][a-z0-9+.-]*://', blob, re.I):
        return True   # tagged with the link of something else
    theirs = (tags.get('artist') or tags.get('album_artist') or '').strip().casefold()
    mine = _people(info)
    if theirs and mine and not any(theirs == m or theirs in m or m in theirs for m in mine):
        return True
    ie = info.get('extractor_key') or info.get('ie_key')
    if ie and vid:  # what the library says was saved there
        here = os.path.normcase(os.path.abspath(path))
        for e in library_load():
            if os.path.normcase(e.get('path') or '') == here and e.get('archive'):
                return e['archive'] != make_archive_id(ie, vid)
    return False


class DupeNamePP(PostProcessor):
    """Two different songs with the same title (e.g. by different bands) would get the same file name, and the
    second would be skipped as "already downloaded" — then have its tags written over the first one's file.
    Before the name is decided, spot that and give the newcomer its own name: "Title (Artist).mp3"."""

    def run(self, info):
        ydl = self._downloader
        try:
            fn = ydl.prepare_filename(info)
        except Exception:
            return [], info
        if not fn:
            return [], info
        vid = info.get('id')
        claims, lock = getattr(ydl, '_grabbit_claims', None) or ({}, threading.Lock())

        def taken(name):
            key = os.path.normcase(os.path.splitext(os.path.abspath(name))[0])
            with lock:
                owner = claims.get(key)
                if owner is None:
                    if not any(belongs_to_another(p, info) for p in _same_name_files(name)):
                        claims[key] = vid
                        return False
                    return True
                return owner != vid

        if not taken(fn):
            return [], info
        who = next((info.get(k) for k in ('artist', 'creator', 'uploader', 'channel') if info.get(k)), None)
        for extra in ([f' ({who})'] if who else []) + [f' [{vid}]', f' [{vid}] (2)']:
            info['grabbit_dupe'] = extra
            new = ydl.prepare_filename(info)
            if not taken(new):
                self.to_screen(f'"{os.path.basename(fn)}" is already used by a different song — saving this one as '
                               f'"{os.path.basename(new)}"')
                break
        return [], info


class PlanSizesPP(PostProcessor):
    """Right before a download, note the size of every part it will fetch (video and audio are separate
    downloads), so the downloads list can show the whole size from the start instead of one part at a time."""

    def run(self, info):
        parts = info.get('requested_formats') or [info]
        info['grabbit_parts'] = [{'id': f.get('format_id') or '?', 'size': f.get('filesize'),
                                  'approx': f.get('filesize_approx')} for f in parts]
        return [], info


class RelayClipsPP(PostProcessor):
    """Clipped downloads are fetched by FFmpeg, whose open-ended requests YouTube refuses with 403.
    Right before such a download, point FFmpeg at the relay instead (same bounded pieces as yt-dlp)."""

    def run(self, info):
        if info.get('section_start') is None and not info.get('section_end'):
            return [], info
        for f in [info, *(info.get('requested_formats') or [])]:
            if _needs_relay(f) and not _RANGE_RELAY.owns(f['url']):
                headers = dict(f.get('http_headers') or info.get('http_headers') or {})
                try:
                    cookie = self._downloader.cookiejar.get_cookie_header(f['url'])
                    if cookie:
                        headers['Cookie'] = cookie
                except Exception:
                    pass
                chunk = (f.get('downloader_options') or {}).get('http_chunk_size')
                f['url'] = _RANGE_RELAY.register(f['url'], headers, f.get('filesize'), chunk=chunk)
        return [], info


def preview_source(url, settings):
    """Look up one video/song and pick streams for previewing (no download)."""
    opts = dict(yt_dlp.parse_options(build_args({**settings, 'clip_start': '', 'clip_end': ''})).ydl_opts)
    opts.update(noplaylist=True, playlistend=1, quiet=True, no_warnings=True, noprogress=True,
                format='bv*+ba/b/bv*/ba', postprocessors=[], logger=GuiLogger(queue.Queue()))
    for k in ('download_ranges', 'force_keyframes_at_cuts', 'download_archive'):
        opts.pop(k, None)
    with make_ydl(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if info and info.get('_type') in ('playlist', 'multi_video'):
            entries = [e for e in (info.get('entries') or []) if e]
            if not entries:
                raise RuntimeError('That playlist is empty.')
            info = entries[0]
        if not info:
            raise RuntimeError('Could not read that link.')

        def src(f):
            if not f:
                return None
            headers = dict(f.get('http_headers') or {})
            try:
                cookie = ydl.cookiejar.get_cookie_header(f['url'])
                if cookie:
                    headers['Cookie'] = cookie
            except Exception:
                pass
            if _needs_relay(f):  # e.g. YouTube: FFmpeg's own requests would get 403 Forbidden
                return _RANGE_RELAY.register(f['url'], headers, f.get('filesize')), {}
            return f['url'], headers

        formats = info.get('formats') or ([info] if info.get('url') else [])
        return {
            'title': info.get('title') or url,
            'duration': float_or_none(info.get('duration')),
            'video': src(_pick_stream(formats, True)),
            'audio': src(_pick_stream(formats, False)),
            'url': info.get('webpage_url') or url,
            'live': bool(info.get('is_live')),
        }


def probe_duration(src):
    """Length in seconds via ffprobe, for sources that don't report one."""
    ff = shutil.which('ffprobe')
    if not ff:
        return None
    url, headers = src
    hdr = ['-headers', ''.join(f'{k}: {v}\r\n' for k, v in headers.items())] if headers else []
    try:
        r = subprocess.run([ff, '-v', 'error', *hdr, '-show_entries', 'format=duration', '-of', 'csv=p=0', url],
                           capture_output=True, timeout=30, creationflags=_NO_WINDOW)
        return float_or_none(r.stdout.decode().strip())
    except Exception:
        return None


def grab_frame(src, t, width=640, height=None):
    """PNG bytes of the frame at t seconds."""
    vf = (f'scale={width}:{height}:force_original_aspect_ratio=decrease,'
          f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black' if height else f'scale={width}:-2')
    return _run_ffmpeg([*_ff_input(src, t), '-frames:v', '1', '-vf', vf,
                        '-f', 'image2pipe', '-vcodec', 'png', '-'], timeout=45)


def render_waveform(src, width, height, color='#d97757'):
    """PNG bytes of the whole track's waveform."""
    return _run_ffmpeg([*_ff_input(src), '-filter_complex',
                        f'aformat=channel_layouts=mono,showwavespic=s={width}x{height}:colors={color}:scale=sqrt',
                        '-frames:v', '1', '-f', 'image2pipe', '-vcodec', 'png', '-'], timeout=180)


def audio_snippet(src, t, seconds, path, volume=1.0):
    """Write `seconds` of audio starting at t to a WAV file, at `volume` (0..1, perceptual)."""
    gain = max(0.0, min(1.0, volume)) ** 2  # squared so the slider feels even to the ear
    _run_ffmpeg(['-y', *_ff_input(src, t), '-t', f'{seconds:.2f}', '-vn', '-af', f'volume={gain:.4f}',
                 '-ac', '2', '-ar', '44100', '-c:a', 'pcm_s16le', path], timeout=60)
    return path


class PreviewWindow(tk.Toplevel):
    """Scrub through a video (frames) or song (waveform), listen, and pick clip start/end."""
    PV_W, PV_H = 640, 360          # frame preview
    TL_W, TL_H, THUMBS = 800, 56, 8  # timeline strip

    def __init__(self, app, url):
        super().__init__(app)
        import base64
        import tempfile
        self._b64 = base64.b64encode
        self.app, self.url = app, url
        p = self.p = app.palette
        self.title('Preview & clip')
        self.configure(bg=p['bg'])
        self.transient(app)
        self.minsize(900, 560)
        self._resize_job = None
        self._frame_job = None
        self._strip_gen = 0
        self.q = queue.Queue()
        self.src = None
        self.duration = None
        self.t = 0.0
        self.start = self.end = None
        self._req = 0
        self._inflight = self._want = False
        self._debounce = None
        self._frame_img = None
        self._strip_imgs = []
        self._closed = False
        self._snip_n = 0
        self._tmp = tempfile.mkdtemp(prefix='ytdlp_gui_preview_')
        try:
            import winsound
            self._winsound = winsound
        except ImportError:
            self._winsound = None
        try:
            cr = clip_range(app._collect())
        except SettingsError:
            cr = None
        if cr:
            self.start, self.end = cr

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill='both', expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)  # the frame preview takes any extra room
        self.lbl_title = ttk.Label(outer, text='Loading…', style='Head.TLabel', wraplength=self.TL_W)
        self.lbl_title.grid(row=0, column=0, sticky='w')

        self.pv = tk.Canvas(outer, width=self.PV_W, height=self.PV_H, bg='#000000', highlightthickness=0)
        self.pv.grid(row=1, column=0, sticky='nsew', pady=(8, 8))
        self.pv.bind('<Configure>', self._on_pv_resize)
        self.pv_img = self.pv.create_image(self.PV_W // 2, self.PV_H // 2)
        self.pv_text = self.pv.create_text(self.PV_W // 2, self.PV_H // 2, text='Looking up the video…',
                                           fill='#cccccc', font=('Segoe UI', 11), width=self.PV_W - 60,
                                           justify='center')

        self.tl = tk.Canvas(outer, width=self.TL_W, height=self.TL_H + 18, bg=p['field'],
                            highlightthickness=1, highlightbackground=p['border'], cursor='hand2')
        self.tl.grid(row=2, column=0, sticky='ew')
        self.tl.bind('<Configure>', self._on_tl_resize)
        self._drag = None
        self.tl.bind('<Button-1>', self._tl_press)
        self.tl.bind('<B1-Motion>', self._tl_motion)
        self.tl.bind('<ButtonRelease-1>', self._tl_release)
        self.tl.bind('<Motion>', self._tl_hover)
        self.pos = tk.DoubleVar(value=0.0)
        self._syncing = False
        self.scale = ttk.Scale(outer, from_=0, to=1, orient='horizontal', length=self.TL_W, takefocus=False,
                               variable=self.pos, command=self._on_scale, style='Seek.Horizontal.TScale')
        self.scale.bind('<ButtonRelease-1>', lambda e: self.focus_set(), add='+')
        self.scale.grid(row=3, column=0, sticky='ew', pady=(6, 0))

        ctl = ttk.Frame(outer)
        ctl.grid(row=4, column=0, sticky='ew', pady=(8, 0))
        for text, d in (('−5s', -5), ('−1s', -1), ('−0.1s', -0.1)):
            ttk.Button(ctl, text=text, width=5, command=lambda d=d: self._nudge(d)).pack(side='left', padx=(0, 3))
        self.lbl_time = ttk.Label(ctl, text='0:00', style='Head.TLabel', width=10, anchor='center')
        self.lbl_time.pack(side='left', padx=4)
        for text, d in (('+0.1s', 0.1), ('+1s', 1), ('+5s', 5)):
            ttk.Button(ctl, text=text, width=5, command=lambda d=d: self._nudge(d)).pack(side='left', padx=(3, 0))
        ttk.Button(ctl, text='Set start  [', command=self._set_start).pack(side='left', padx=(16, 3))
        ttk.Button(ctl, text='Set end  ]', command=self._set_end).pack(side='left', padx=3)
        self.btn_stop = ttk.Button(ctl, text='■ Stop', width=7, command=self._stop_sound)
        self.btn_hear = ttk.Button(ctl, text='Hear 5 s', command=self._hear)
        self.btn_play = ttk.Button(ctl, text='▶ Play', width=8, style='Accent.TButton', command=self._toggle_play)
        self._play = None      # while playing: {'gen', 't0', 'wall0', 'end', 'next', 'path'}
        self._play_gen = 0
        if self._winsound:
            self.btn_stop.pack(side='right')
            self.btn_play.pack(side='right', padx=(0, 3))
            self.btn_hear.pack(side='right', padx=(0, 8))
            vol = app.preview_volume
            self.lbl_vol = ttk.Label(ctl, width=5, anchor='e')
            vs = ttk.Scale(ctl, from_=0, to=100, orient='horizontal', length=110, variable=vol, takefocus=False,
                           command=self._on_volume, style='Seek.Horizontal.TScale')
            vs.pack(side='right', padx=(0, 10))
            # give the keyboard back to the timeline, so arrows/Home/End never move the volume
            vs.bind('<ButtonRelease-1>', lambda e: self.focus_set(), add='+')
            self.lbl_vol.pack(side='right')
            ttk.Label(ctl, text='Volume').pack(side='right', padx=(10, 4))
            self._vol_job = None
            self._playing_from = None
            self._show_volume()

        bot = ttk.Frame(outer)
        bot.grid(row=5, column=0, sticky='ew', pady=(10, 0))
        self.lbl_sel = ttk.Label(bot, text='')
        self.lbl_sel.pack(side='left')
        ttk.Button(bot, text='Apply', style='Accent.TButton', command=self._apply).pack(side='right')
        ttk.Button(bot, text='Cancel', command=self._close).pack(side='right', padx=6)
        ttk.Button(bot, text='Clear', command=self._clear).pack(side='right')
        self.lbl_hint = ttk.Label(outer, style='Hint.TLabel',
                                  text='Click or drag on the timeline · ←/→ 1 s · Shift 5 s · Ctrl 0.1 s · '
                                       'Home/End go to clip start/end · [ ] set start/end'
                                       + (' · Space to play/pause' if self._winsound else '')
                                       + ' · Make the window bigger for a finer timeline')
        self.lbl_hint.grid(row=6, column=0, sticky='w', pady=(6, 0))

        self.bind('<Left>', lambda e: self._nudge(-1))
        self.bind('<Right>', lambda e: self._nudge(1))
        self.bind('<Shift-Left>', lambda e: self._nudge(-5))
        self.bind('<Shift-Right>', lambda e: self._nudge(5))
        self.bind('<Control-Left>', lambda e: self._nudge(-0.1))
        self.bind('<Control-Right>', lambda e: self._nudge(0.1))
        self.bind('<Home>', lambda e: self._seek(self.start or 0, now=True))
        self.bind('<End>', lambda e: self._seek(self.end if self.end is not None else (self.duration or 0), now=True))
        self.bind('[', lambda e: self._set_start())
        self.bind(']', lambda e: self._set_end())
        self.bind('<space>', lambda e: self._toggle_play())
        self.bind('<Escape>', lambda e: self._close())
        self.protocol('WM_DELETE_WINDOW', self._close)

        # buttons and sliders don't hold the keyboard: keys always drive the timeline
        for frame in (ctl, bot):
            for w in frame.winfo_children():
                try:
                    w.configure(takefocus=False)
                except tk.TclError:
                    pass
        self._update_labels()
        app._set_titlebar(self)
        self.focus_set()
        self._bg(lambda: ('src', self._load()))
        self.after(40, self._pump)

    # ---- background work ----
    def _bg(self, fn, on_error='error'):
        def run():
            try:
                self.q.put(fn())
            except Exception as e:
                self.q.put((on_error, str(e).replace('ERROR: ', '')))
        threading.Thread(target=run, daemon=True).start()

    def _load(self):
        src = preview_source(self.url, self.app._collect())
        if not src['duration'] and not src['live']:
            s = src['video'] or src['audio']
            src['duration'] = probe_duration(s) if s else None
        return src

    def _pump(self):
        if self._closed:
            return
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == 'src':
                    self._on_src(item[1])
                elif kind == 'frame':
                    _, rid, png = item
                    self._inflight = False
                    self._frame_retry = 0
                    if rid == self._req and png:
                        self._frame_img = tk.PhotoImage(data=self._b64(png).decode())
                        self.pv.itemconfigure(self.pv_img, image=self._frame_img)
                        self.pv.itemconfigure(self.pv_text, text='')
                    if self._want:
                        self._want = False
                        self._fetch_frame()
                    self._start_strip_once()
                elif kind == 'frame_error':
                    self._inflight = False
                    if self._want:
                        self._want = False
                        self._fetch_frame()
                    elif getattr(self, '_frame_retry', 0) < 2:  # hosts sometimes refuse once; try again
                        self._frame_retry = getattr(self, '_frame_retry', 0) + 1
                        self.pv.itemconfigure(self.pv_text, text='Loading frame… (retrying)')
                        self._debounce = self.after(800 * self._frame_retry, self._fetch_frame)
                    else:
                        self._frame_retry = 0
                        self._frame_img = None
                        self.pv.itemconfigure(self.pv_img, image='')
                        self.pv.itemconfigure(self.pv_text, text=f"Couldn't load this frame:\n{item[1]}\n\n"
                                                                 'Move the slider to try another spot.')
                    self._start_strip_once()
                elif kind == 'strip_error':
                    self._strip_failed = getattr(self, '_strip_failed', 0) + 1
                    if self._strip_failed == 1:
                        self.lbl_hint.configure(text="Some timeline thumbnails couldn't load — the timeline "
                                                     'and frame preview still work.')
                elif kind == 'thumb':
                    _, gen, x, png = item
                    if gen == self._strip_gen:  # ignore thumbnails made for an older window size
                        img = tk.PhotoImage(data=self._b64(png).decode())
                        self._strip_imgs.append(img)
                        self.tl.create_image(x, 0, image=img, anchor='nw', tags='bgimg')
                        self.tl.tag_raise('ov')
                elif kind == 'wave':
                    _, gen, png = item
                    if gen == self._strip_gen:
                        img = tk.PhotoImage(data=self._b64(png).decode())
                        self._strip_imgs.append(img)
                        self.tl.create_image(0, 0, image=img, anchor='nw', tags='bgimg')
                        self.tl.tag_raise('ov')
                elif kind == 'chunk':
                    self._on_chunk(*item[1:])
                elif kind == 'chunk_error':
                    if item[1] == self._play_gen:
                        self._stop_sound()
                        self.lbl_sel.configure(text=f"Couldn't get audio here: {item[2]}")
                elif kind == 'snip':
                    self.btn_hear.configure(text='Hear 5 s')
                    try:
                        w = self._winsound
                        w.PlaySound(item[1], w.SND_FILENAME | w.SND_ASYNC | w.SND_NODEFAULT)
                        self._playing_from, self._playing_until = item[2], time.time() + 5
                    except Exception as e:
                        self.lbl_sel.configure(text=f'Could not play audio: {e}')
                elif kind == 'snip_error':
                    self.btn_hear.configure(text='Hear 5 s')
                    self.lbl_sel.configure(text=f"Couldn't get audio here: {item[1]}")
                elif kind == 'error':
                    self.lbl_title.configure(text='Preview not available')
                    self.pv.itemconfigure(self.pv_text, text=item[1])
        except queue.Empty:
            pass
        self.after(40, self._pump)

    def _on_src(self, src):
        self.src = src
        self.duration = src['duration']
        self.lbl_title.configure(text=src['title'])
        if src['live'] or not self.duration:
            self.pv.itemconfigure(self.pv_text, text="This can't be previewed: live streams and links without a "
                                                     'known length have no timeline.')
            return
        if self.end is not None and self.end > self.duration:
            self.end = None
        self.scale.configure(to=self.duration)
        self._draw_ticks()
        if src['video']:
            self.pv.itemconfigure(self.pv_text, text='Loading frame…')
            self._strip_started = False  # thumbnails start once the first frame is in (or failed)
            self.after(4000, self._start_strip_once)  # ...or after a few seconds regardless
        else:
            self.pv.itemconfigure(self.pv_text, text='♪  Audio only\n\nUse the waveform below to find your spot'
                                  + (', and ▶ Hear to listen.' if self._winsound else '.'))
            self._strip_started = True
            self._rebuild_strip()
        if not (src['audio'] or src['video']):
            self.btn_hear.state(['disabled'])
        self._seek(self.start or 0, now=True)

    # ---- resizing ----
    _thumb_slots = threading.Semaphore(4)  # don't start dozens of FFmpegs at once

    def _start_strip_once(self):
        if not getattr(self, '_strip_started', True) and not self._closed:
            self._strip_started = True
            self._rebuild_strip()

    def _rebuild_strip(self):
        """(Re)make the thumbnail strip or waveform for the current timeline width."""
        self._resize_job = None
        src = self.src
        if not src or not self.duration:
            return
        self._strip_gen += 1
        gen, width = self._strip_gen, self.TL_W
        self.tl.delete('bgimg')
        self._strip_imgs = []
        if src['video']:
            n = max(4, round(width / 100))  # about one thumbnail per 100 px
            for i in range(n):
                x0, x1 = round(i * width / n), round((i + 1) * width / n)
                t = self.duration * (i + 0.5) / n

                def job(x0=x0, w=x1 - x0, t=t):
                    with self._thumb_slots:
                        if gen != self._strip_gen or self._closed:
                            return ('thumb', -1, 0, b'')
                        return ('thumb', gen, x0, grab_frame(src['video'], t, w, self.TL_H))
                self._bg(job, on_error='strip_error')
        elif src['audio']:
            self._bg(lambda: ('wave', gen, render_waveform(src['audio'], width, self.TL_H, self.p['accent'])),
                     on_error='strip_error')

    def _on_tl_resize(self, e):
        if abs(e.width - self.TL_W) < 2:
            return
        self.TL_W = e.width
        self.lbl_title.configure(wraplength=max(200, e.width))
        self.lbl_hint.configure(wraplength=max(200, e.width))
        if self.duration:
            self._draw_ticks()
            self._draw_overlay()
        if self._resize_job:
            self.after_cancel(self._resize_job)
        if getattr(self, '_strip_started', True):
            self._resize_job = self.after(350, self._rebuild_strip)  # once the user stops dragging the edge

    def _on_pv_resize(self, e):
        if (e.width, e.height) == (self.PV_W, self.PV_H):
            return
        self.PV_W, self.PV_H = e.width, e.height
        self.pv.coords(self.pv_img, e.width // 2, e.height // 2)
        self.pv.coords(self.pv_text, e.width // 2, e.height // 2)
        self.pv.itemconfigure(self.pv_text, width=max(100, e.width - 60))
        if self.src and self.src['video']:
            if self._frame_job:
                self.after_cancel(self._frame_job)
            self._frame_job = self.after(350, self._refetch_frame)

    def _refetch_frame(self):
        self._frame_job = None
        self._fetch_frame()

    # ---- timeline ----
    def _x(self, t):
        return 0 if not self.duration else max(0, min(self.TL_W, t / self.duration * self.TL_W))

    def _draw_ticks(self):
        self.tl.delete('tick')
        for f in (0, 0.25, 0.5, 0.75, 1):
            x = f * self.TL_W
            anchor = 'nw' if f == 0 else 'ne' if f == 1 else 'n'
            self.tl.create_text(x + (2 if f == 0 else -2 if f == 1 else 0), self.TL_H + 2,
                                text=fmt_time(f * self.duration), anchor=anchor, fill=self.p['muted'],
                                font=('Segoe UI', 8), tags='tick')

    def _draw_overlay(self):
        self.tl.delete('ov')
        a = self.p['accent']
        if self.duration and (self.start is not None or self.end is not None):
            x1, x2 = self._x(self.start or 0), self._x(self.end if self.end is not None else self.duration)
            self.tl.create_rectangle(x1, 1, x2, self.TL_H - 1, outline=a, width=3, tags='ov')
            self.tl.create_rectangle(x1, self.TL_H - 5, x2, self.TL_H, fill=a, outline='', tags='ov')
            for xe in (x1, x2):  # grab tabs for dragging the edges
                self.tl.create_rectangle(xe - 4, self.TL_H // 2 - 12, xe + 4, self.TL_H // 2 + 12,
                                         fill=a, outline='#ffffff', width=1, tags='ov')
        x = self._x(self.t)
        self.tl.create_line(x, 0, x, self.TL_H, fill='#ffffff', width=3, tags='ov')
        self.tl.create_line(x, 0, x, self.TL_H, fill='#000000', width=1, tags='ov')
        self.tl.create_polygon(x - 7, 0, x + 7, 0, x, 10, fill='#ffffff', outline='#000000', tags='ov')

    def _update_labels(self):
        self.lbl_time.configure(text=fmt_time(self.t))
        self._syncing = True
        try:
            self.pos.set(self.t)
        finally:
            self._syncing = False
        if self.start is None and self.end is None:
            self.lbl_sel.configure(text='No section chosen — the whole thing will download')
        else:
            s = self.start or 0
            e = self.end if self.end is not None else self.duration
            length = f' · Length {fmt_time(e - s)}' if e is not None else ''
            self.lbl_sel.configure(text=f'Start {fmt_time(s)} · End {fmt_time(self.end) if self.end is not None else "end"}'
                                        + length)
        self._draw_overlay()

    # ---- moving around ----
    def _seek(self, t, now=False, live=False):
        if not self.duration:
            return
        self.t = max(0.0, min(float(t), max(0.0, self.duration - 0.05)))
        self._update_labels()
        if self._play is not None:  # moved while playing: carry on playing from the new spot
            if getattr(self, '_replay_job', None):
                self.after_cancel(self._replay_job)
            self._replay_job = self.after(250, self._replay_here)
        if self.src and self.src['video']:
            if self._debounce:
                self.after_cancel(self._debounce)
                self._debounce = None
            if live:
                self._fetch_frame()  # while dragging: keep frames coming, newest position wins
            else:
                self._debounce = self.after(1 if now else 120, self._fetch_frame)

    def _edge_xs(self):
        if not self.duration or (self.start is None and self.end is None):
            return None
        return self._x(self.start or 0), self._x(self.end if self.end is not None else self.duration)

    def _edge_at(self, x):
        xs = self._edge_xs()
        if not xs:
            return None
        ds, de = abs(x - xs[0]), abs(x - xs[1])
        if min(ds, de) > 7:
            return None
        return 'start' if ds <= de else 'end'

    def _tl_hover(self, e):
        self.tl.configure(cursor='sb_h_double_arrow' if self._edge_at(e.x) else 'hand2')

    def _tl_press(self, e):
        self._drag = self._edge_at(e.x) or 'play'
        self._tl_motion(e)

    def _tl_motion(self, e):
        if not self.duration or not self._drag:
            return
        t = max(0.0, min(self.duration, e.x / self.TL_W * self.duration))
        if self._drag == 'start':
            end = self.end if self.end is not None else self.duration
            self.start = min(t, end - 0.1)
            self._seek(self.start, live=True)
        elif self._drag == 'end':
            self.end = max(t, (self.start or 0) + 0.1)
            self._seek(self.end, live=True)
        else:
            self._seek(t, live=True)

    def _tl_release(self, _e):
        self._drag = None

    def _on_scale(self, value):
        if not self._syncing:
            self._seek(float(value), live=True)

    def _nudge(self, d):
        self._seek(round(self.t + d, 2), now=True)

    def _fetch_frame(self):
        self._debounce = None
        if self._inflight:
            self._want = True
            return
        self._inflight = True
        self._req += 1
        rid, t, src = self._req, self.t, self.src['video']

        def work():
            try:
                return ('frame', rid, grab_frame(src, t, self.PV_W, self.PV_H))
            except Exception as e:
                return ('frame_error', str(e))
        self._bg(work)

    def _set_start(self):
        self.start = self.t
        if self.end is not None and self.end <= self.start:
            self.end = None
        self._update_labels()

    def _set_end(self):
        if self.t <= (self.start or 0):
            self.lbl_sel.configure(text='The end has to be after the start — move right first')
            return
        self.end = self.t
        self._update_labels()

    def _clear(self):
        self.start = self.end = None
        self._update_labels()

    # ---- listening ----
    def _volume(self):
        try:
            return max(0.0, min(100.0, float(self.app.preview_volume.get()))) / 100
        except (tk.TclError, ValueError):
            return 0.5

    def _show_volume(self):
        self.lbl_vol.configure(text=f'{round(self._volume() * 100)}%')

    def _on_volume(self, _value=None):
        self._show_volume()
        # if a snippet is playing, replay it from the same spot at the new volume (once the slider settles)
        if self._play is not None:
            if self._vol_job:
                self.after_cancel(self._vol_job)
            self._vol_job = self.after(300, lambda: self._play_from(self.t))
        elif self._playing_from is not None and time.time() < self._playing_until:
            if self._vol_job:
                self.after_cancel(self._vol_job)
            self._vol_job = self.after(300, lambda: self._hear(start=self._playing_from))

    def _hear(self, start=None):
        if not self._winsound or not self.src or not self.duration:
            return
        s = self.src['audio'] or self.src['video']
        if not s:
            return
        self._vol_job = None
        self._stop_sound()
        vol = self._volume()
        if vol <= 0:
            self.lbl_sel.configure(text='Volume is at 0% — turn it up to hear the audio')
            return
        self.btn_hear.configure(text='…')
        self._snip_n += 1
        path = os.path.join(self._tmp, f'snip{self._snip_n}.wav')
        t = self.t if start is None else start

        def work():
            try:
                return ('snip', audio_snippet(s, t, 5, path, vol), t)
            except Exception as e:
                return ('snip_error', str(e))
        self._bg(work)

    # ---- playing (as long as you like) ----
    # winsound can only play whole WAV files, so the audio is cut into pieces that are fetched one ahead:
    # a short first piece so it starts quickly, then a minute at a time.
    FIRST_CHUNK, CHUNK = 8.0, 60.0

    def _toggle_play(self):
        if self._play is not None:
            self._stop_sound()  # pause: the playhead stays where it got to
        else:
            self._play_from(self.t)

    def _play_from(self, t):
        if not self._winsound or not self.src or not self.duration:
            return
        s = self.src['audio'] or self.src['video']
        if not s:
            return
        self._vol_job = None
        self._stop_sound()
        vol = self._volume()
        if vol <= 0:
            self.lbl_sel.configure(text='Volume is at 0% — turn it up to hear the audio')
            return
        if t >= self.duration - 0.2:
            t = self.start or 0.0  # at the very end: play from the clip start / the beginning
            self._seek(t, now=True)
        self._play_gen += 1
        gen = self._play_gen
        self._play = {'gen': gen, 't0': t, 'wall0': None, 'end': t, 'path': None, 'next': None,
                      'vol': vol, 'src': s, 'last_frame': 0.0}
        self.btn_play.configure(text='⏸ Pause')
        self._fetch_chunk(gen, t, self.FIRST_CHUNK)
        self.after(100, self._play_tick)

    def _replay_here(self):
        self._replay_job = None
        if self._play is not None:
            self._play_from(self.t)

    def _fetch_chunk(self, gen, t, length):
        length = min(length, self.duration - t)
        if length <= 0.05:
            return
        pl = self._play
        self._snip_n += 1
        path = os.path.join(self._tmp, f'play{self._snip_n}.wav')
        s, vol = pl['src'], pl['vol']
        pl['fetching'] = True

        def work():
            try:
                return ('chunk', gen, path, t, length, audio_snippet(s, t, length, path, vol))
            except Exception as e:
                return ('chunk_error', gen, str(e))
        self._bg(work)

    def _on_chunk(self, gen, path, t, length, _done):
        pl = self._play
        if pl is None or gen != pl['gen']:
            try:
                os.remove(path)
            except OSError:
                pass
            return
        pl['fetching'] = False
        pl['next'] = (path, t, length)
        if pl['wall0'] is None:  # the first piece: start playing
            self._start_chunk()

    def _start_chunk(self):
        pl = self._play
        path, t, length = pl.pop('next')
        pl['next'] = None
        w = self._winsound
        try:
            w.PlaySound(path, w.SND_FILENAME | w.SND_ASYNC | w.SND_NODEFAULT)
        except Exception as e:
            self._stop_sound()
            self.lbl_sel.configure(text=f'Could not play audio: {e}')
            return
        old, pl['path'] = pl['path'], path
        if old:
            try:
                os.remove(old)
            except OSError:
                pass
        pl['t0'], pl['wall0'], pl['end'] = t, time.time(), t + length
        if pl['end'] < self.duration - 0.05:
            self._fetch_chunk(pl['gen'], pl['end'], self.CHUNK)  # get the next piece while this one plays

    def _play_tick(self):
        pl = self._play
        if self._closed or pl is None:
            return
        if pl['wall0'] is not None:
            pos = pl['t0'] + (time.time() - pl['wall0'])
            if pos >= pl['end'] - 0.03:
                if pl['next']:
                    self._start_chunk()
                    pos = pl['t0']
                elif pl['end'] >= self.duration - 0.05:
                    self._stop_sound()
                    self.t = max(0.0, self.duration - 0.05)
                    self._update_labels()
                    return
                else:
                    pos = pl['end']  # waiting for the next piece to arrive
                    self.lbl_time.configure(text='loading…')
            self.t = max(0.0, min(pos, self.duration - 0.05))
            self._update_labels()
            # keep the picture roughly in step, without asking for a frame more than once a second
            if self.src and self.src['video'] and time.time() - pl['last_frame'] >= 1.0:
                pl['last_frame'] = time.time()
                self._fetch_frame()
        self.after(100, self._play_tick)

    def _stop_sound(self):
        self._playing_from = None
        if self._play is not None:
            old = self._play.get('path')
            self._play = None
            self._play_gen += 1
            try:
                self.btn_play.configure(text='▶ Play')
            except tk.TclError:
                pass
            if old:
                def tidy(path=old):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                self.after(500, tidy)
        if self._winsound:
            try:
                self._winsound.PlaySound(None, 0)
            except Exception:
                pass

    # ---- finish ----
    def _apply(self):
        s, e = self.start, self.end
        if self.duration and e is not None and e >= self.duration - 0.05:
            e = None  # "to the end"
        self.app.clip_start.set(fmt_time(s) if s else '')
        self.app.clip_end.set(fmt_time(e) if e is not None else '')
        if s or e is not None:
            self.app.status.set('Clip set from preview — it applies to every link in this batch')
        self._close()

    def _close(self):
        self._closed = True
        for job in (self._resize_job, self._frame_job, self._debounce, getattr(self, '_vol_job', None),
                    getattr(self, '_replay_job', None)):
            if job:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
        self._stop_sound()
        shutil.rmtree(self._tmp, ignore_errors=True)
        try:
            self.app._save_settings()
        except Exception:
            pass
        self.destroy()


def describe_formats(info):
    """Rows for the Formats window: [{'id', 'kind', 'quality', 'fps', 'codec', 'ext', 'size', 'bytes', 'note'}]."""
    rows = []
    for f in info.get('formats') or []:
        if not f.get('format_id') or f.get('ext') == 'mhtml':  # storyboards are not real formats
            continue
        v, a = f.get('vcodec') not in (None, 'none'), f.get('acodec') not in (None, 'none')
        if f.get('vcodec') is None and f.get('acodec') is None:
            v = a = True  # unknown: treat as a complete file
        kind = 'video + audio' if v and a else 'video only' if v else 'audio only' if a else '?'
        if v:
            quality = (f'{f["height"]}p' if f.get('height') else f.get('resolution') or f.get('format_note') or '?')
        else:
            quality = f'{round(f["abr"])} kbps' if f.get('abr') else (f.get('format_note') or '?')
        size = f.get('filesize') or f.get('filesize_approx')
        codec = ' / '.join(c.split('.')[0] for c in (f.get('vcodec'), f.get('acodec'))
                           if c and c != 'none')
        rows.append({
            'id': f['format_id'], 'kind': kind, 'quality': quality,
            'fps': str(round(f['fps'])) if v and f.get('fps') else '',
            'codec': codec, 'ext': f.get('ext') or '', 'bytes': size or 0,
            'size': ('≈ ' if not f.get('filesize') and size else '') + (human_bytes(size) if size else '?'),
            'note': f.get('format_note') or '', 'height': f.get('height') or 0, 'abr': f.get('abr') or 0,
            'tbr': f.get('tbr') or 0, 'v': v, 'a': a,
        })
    order = {'video + audio': 0, 'video only': 1, 'audio only': 2}
    rows.sort(key=lambda r: (order.get(r['kind'], 3), -r['height'], -r['abr'], -r['tbr']))
    return rows


def format_spec(selected):
    """yt-dlp format string for the chosen rows: one complete file, or 'video+audio'."""
    vids = [r for r in selected if r['v']]
    auds = [r for r in selected if r['a'] and not r['v']]
    if len(selected) == 1:
        return selected[0]['id']
    if len(vids) == 1 and len(auds) == 1 and not vids[0]['a']:
        return f"{vids[0]['id']}+{auds[0]['id']}"
    return None


class FormatsWindow(tk.Toplevel):
    """Every quality a link offers, with sizes; the choice applies to that link only."""

    def __init__(self, app, url):
        super().__init__(app)
        self.app, self.url = app, url
        p = app.palette
        self.title('Choose an exact quality')
        self.configure(bg=p['bg'])
        self.geometry('900x560')
        self.minsize(700, 400)
        self.transient(app)
        self.q = queue.Queue()
        self.rows = []
        outer = ttk.Frame(self, padding=10)
        outer.pack(fill='both', expand=True)
        self.lbl_title = ttk.Label(outer, text='Looking up the available qualities…', style='Head.TLabel',
                                   wraplength=860)
        self.lbl_title.pack(anchor='w')
        ttk.Label(outer, style='Hint.TLabel',
                  text='Pick one row, or a "video only" row plus an "audio only" row (Ctrl+click). '
                       'This choice applies to this link only.').pack(anchor='w', pady=(2, 6))
        mid = ttk.Frame(outer)
        mid.pack(fill='both', expand=True)
        cols = ('kind', 'quality', 'fps', 'ext', 'codec', 'size', 'note', 'id')
        self.tree = ttk.Treeview(mid, columns=cols, show='headings', selectmode='extended')
        for c, w, a in (('kind', 110, 'w'), ('quality', 90, 'w'), ('fps', 45, 'e'), ('ext', 55, 'w'),
                        ('codec', 140, 'w'), ('size', 95, 'e'), ('note', 170, 'w'), ('id', 70, 'w')):
            self.tree.heading(c, text={'kind': 'Type', 'fps': 'FPS', 'ext': 'File', 'id': 'Format ID'}.get(
                c, c.capitalize()))
            self.tree.column(c, width=w, anchor=a, stretch=(c == 'note'))
        sb = ttk.Scrollbar(mid, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self.tree.bind('<<TreeviewSelect>>', lambda e: self._on_select())
        self.tree.bind('<Double-1>', lambda e: self._apply())
        bot = ttk.Frame(outer)
        bot.pack(fill='x', pady=(8, 0))
        self.lbl_sel = ttk.Label(bot, text='')
        self.lbl_sel.pack(side='left')
        self.btn_use = ttk.Button(bot, text='Use this quality', style='Accent.TButton', command=self._apply,
                                  state='disabled')
        self.btn_use.pack(side='right')
        ttk.Button(bot, text='Cancel', command=self.destroy).pack(side='right', padx=6)
        ttk.Button(bot, text='Back to automatic', command=self._clear).pack(side='right')
        app._set_titlebar(self)
        self._bg()
        self.after(50, self._pump)

    def _bg(self):
        settings = self.app._collect()

        def work():
            try:
                opts = dict(yt_dlp.parse_options(build_args({**settings, 'clip_start': '', 'clip_end': ''})).ydl_opts)
                opts.update(noplaylist=True, quiet=True, no_warnings=True, logger=GuiLogger(queue.Queue()),
                            format='best/bestvideo+bestaudio/bestvideo/bestaudio', postprocessors=[])
                for k in ('download_ranges', 'download_archive'):
                    opts.pop(k, None)
                with make_ydl(opts) as ydl:
                    info = ydl.extract_info(self.url, download=False, process=False)
                    if info and info.get('_type') in ('playlist', 'multi_video'):
                        self.q.put(('playlist', info.get('title')))
                        return
                    info = ydl.process_ie_result(info, download=False)
                self.q.put(('info', info))
            except Exception as e:
                self.q.put(('error', str(e).replace('ERROR: ', '')))
        threading.Thread(target=work, daemon=True).start()

    def _pump(self):
        try:
            kind, data = self.q.get_nowait()
        except queue.Empty:
            if self.winfo_exists():
                self.after(80, self._pump)
            return
        if kind == 'error':
            self.lbl_title.configure(text=f"Couldn't read the qualities: {data}")
        elif kind == 'playlist':
            self.lbl_title.configure(text=f'"{data}" is a playlist. Exact qualities differ from video to video, '
                                          'so use Max quality / Audio quality for playlists instead.')
        else:
            self.lbl_title.configure(text=f"{data.get('title') or self.url}"
                                          + (f"  ({human_eta(data['duration'])})" if data.get('duration') else ''))
            self.rows = describe_formats(data)
            current = self.app.format_overrides.get(self.url, '')
            chosen = set(current.split('+')) if current else set()
            for i, r in enumerate(self.rows):
                self.tree.insert('', 'end', iid=str(i), values=(r['kind'], r['quality'], r['fps'], r['ext'],
                                                                r['codec'], r['size'], r['note'], r['id']))
                if r['id'] in chosen:
                    self.tree.selection_add(str(i))
            if not self.rows:
                self.lbl_sel.configure(text='This link reports no separate qualities.')

    def _selected(self):
        return [self.rows[int(i)] for i in self.tree.selection()]

    def _on_select(self):
        sel = self._selected()
        spec = format_spec(sel)
        if not sel:
            self.lbl_sel.configure(text='')
        elif spec is None:
            self.lbl_sel.configure(text='Choose one row, or one "video only" plus one "audio only".')
        else:
            total = sum(r['bytes'] for r in sel)
            parts = ' + '.join(f"{r['quality']} {r['kind'].split()[0]}" for r in sel)
            warn = ''
            if self.app.mode.get() == 'audio' and not any(r['a'] for r in sel):
                warn = '   (Audio-only mode needs a row with audio)'
            elif len(sel) == 1 and sel[0]['kind'] == 'video only':
                warn = '   (no sound — add an "audio only" row with Ctrl+click)'
            self.lbl_sel.configure(text=f'{parts}' + (f'  ≈ {human_bytes(total)}' if total else '') + warn)
        ok = spec is not None and not (self.app.mode.get() == 'audio' and not any(r['a'] for r in sel))
        self.btn_use.configure(state='normal' if ok else 'disabled')

    def _apply(self):
        spec = format_spec(self._selected())
        if not spec:
            return
        self.app.format_overrides[self.url] = spec
        self.app._show_overrides()
        self.app._log(f'Exact quality for {self.url}: format {spec}')
        self.destroy()

    def _clear(self):
        self.app.format_overrides.pop(self.url, None)
        self.app._show_overrides()
        self.destroy()


class ArgPicker(tk.Toplevel):
    """Checkbox list of every yt-dlp option, written back into 'Extra arguments'."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title('Pick yt-dlp options')
        self.geometry('900x640')
        self.minsize(640, 460)
        self.transient(app)
        pal = app.palette
        self.configure(bg=pal['bg'])

        self.groups = get_cli_options()
        self.by_alias = {}
        self.state = {}
        for _title, opts in self.groups:
            for o in opts:
                self.state[o['name']] = {'on': False, 'value': ''}
                for a in o['aliases']:
                    self.by_alias[a] = o
        self.leftover = self._load(app.extra_args.get())
        self.current = None

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill='both', expand=True)

        top = ttk.Frame(outer)
        top.pack(fill='x')
        ttk.Label(top, text='Search').pack(side='left')
        self.query = tk.StringVar()
        self.query.trace_add('write', lambda *_: self._fill())
        ent = ttk.Entry(top, textvariable=self.query)
        ent.pack(side='left', fill='x', expand=True, padx=8)
        self.only_on = tk.BooleanVar()
        ttk.Checkbutton(top, text='Show selected only', variable=self.only_on,
                        command=self._fill).pack(side='left')

        mid = ttk.Frame(outer)
        mid.pack(fill='both', expand=True, pady=8)
        self.tree = ttk.Treeview(mid, columns=('value', 'desc'), selectmode='browse')
        self.tree.heading('#0', text='Option')
        self.tree.heading('value', text='Value')
        self.tree.heading('desc', text='Description')
        self.tree.column('#0', width=260, stretch=False)
        self.tree.column('value', width=150, stretch=False)
        self.tree.column('desc', width=420)
        sb = ttk.Scrollbar(mid, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self.tree.tag_configure('group', foreground=pal['accent_text'])
        self.tree.tag_configure('on', foreground=pal['fg'])
        self.tree.bind('<<TreeviewSelect>>', self._on_select)
        self.tree.bind('<Button-1>', self._on_click)
        self.tree.bind('<space>', lambda e: (self._toggle(self.current), 'break')[1])

        det = ttk.LabelFrame(outer, text='Details', padding=8)
        det.pack(fill='x')
        det.columnconfigure(1, weight=1)
        self.d_name = ttk.Label(det, text='Click an option to see what it does.', style='Head.TLabel')
        self.d_name.grid(row=0, column=0, columnspan=3, sticky='w')
        self.d_help = ttk.Label(det, text='', wraplength=840, justify='left')
        self.d_help.grid(row=1, column=0, columnspan=3, sticky='w', pady=(4, 6))
        self.d_vlabel = ttk.Label(det, text='Value')
        self.d_vlabel.grid(row=2, column=0, sticky='w')
        self.value = tk.StringVar()
        self.value.trace_add('write', self._on_value)
        self.d_value = ttk.Entry(det, textvariable=self.value, state='disabled')
        self.d_value.grid(row=2, column=1, sticky='ew', padx=8)
        self.d_hint = ttk.Label(det, text='', foreground=pal['muted'])
        self.d_hint.grid(row=2, column=2, sticky='w')

        bot = ttk.Frame(outer)
        bot.pack(fill='x', pady=(8, 0))
        self.count = tk.StringVar()
        ttk.Label(bot, textvariable=self.count).pack(side='left')
        ttk.Button(bot, text='Apply', style='Accent.TButton', command=self._apply).pack(side='right')
        ttk.Button(bot, text='Cancel', command=self.destroy).pack(side='right', padx=6)
        ttk.Button(bot, text='Clear all', command=self._clear).pack(side='right')

        self._fill()
        app._set_titlebar(self)
        ent.focus_set()
        self.grab_set()

    # parse the current "Extra arguments" so already-used options start ticked
    def _load(self, text):
        try:
            toks = split_args(text)
        except ValueError:
            return text.strip()
        left, i = [], 0
        while i < len(toks):
            t = toks[i]
            key, val = (t.split('=', 1) + [None])[:2] if t.startswith('--') else (t, None)
            o = self.by_alias.get(key)
            if o is None:
                left.append(t)
                i += 1
                continue
            st = self.state[o['name']]
            st['on'] = True
            if o['takes_value']:
                if val is not None:
                    st['value'] = val
                else:
                    vals = toks[i + 1:i + 1 + o['nargs']]
                    if o['nargs'] == 1:
                        st['value'] = vals[0] if vals else ''
                    else:
                        st['value'] = ' '.join(quote_arg(v) for v in vals)
                    i += len(vals)
            i += 1
        return ' '.join(quote_arg(t) for t in left)

    def _label(self, o):
        return ('☑  ' if self.state[o['name']]['on'] else '☐  ') + o['name']

    def _fill(self):
        q = self.query.get().strip().lower()
        only = self.only_on.get()
        self.tree.delete(*self.tree.get_children())
        self.iid_to_opt = {}
        for title, opts in self.groups:
            shown = [o for o in opts
                     if (not only or self.state[o['name']]['on'])
                     and (not q or q in o['name'].lower() or q in o['help'].lower()
                          or any(q in a.lower() for a in o['aliases']))]
            if not shown:
                continue
            gid = self.tree.insert('', 'end', text=title, open=True, tags=('group',))
            for o in shown:
                st = self.state[o['name']]
                desc = o['help'].split('. ')[0]
                iid = self.tree.insert(gid, 'end', text=self._label(o),
                                       values=(st['value'], desc), tags=('on',) if st['on'] else ())
                self.iid_to_opt[iid] = o
        self._update_count()

    def _update_count(self):
        n = sum(1 for s in self.state.values() if s['on'])
        self.count.set(f'{n} option(s) selected')

    def _refresh_row(self, iid):
        o = self.iid_to_opt[iid]
        st = self.state[o['name']]
        self.tree.item(iid, text=self._label(o), tags=('on',) if st['on'] else ())
        self.tree.set(iid, 'value', st['value'])
        self._update_count()

    def _on_click(self, e):
        iid = self.tree.identify_row(e.y)
        if iid in self.iid_to_opt and self.tree.identify_column(e.x) == '#0':
            el = self.tree.identify_element(e.x, e.y)
            if 'indicator' not in el:
                self.tree.selection_set(iid)
                self._toggle(iid)
                return 'break'

    def _toggle(self, iid):
        if iid not in self.iid_to_opt:
            return
        o = self.iid_to_opt[iid]
        st = self.state[o['name']]
        st['on'] = not st['on']
        self._refresh_row(iid)
        if st['on'] and o['takes_value'] and not st['value']:
            self.d_value.focus_set()

    def _on_select(self, _e=None):
        sel = self.tree.selection()
        iid = sel[0] if sel else None
        self.current = iid
        o = self.iid_to_opt.get(iid)
        if not o:
            return
        self.d_name.configure(text='  '.join(o['aliases']) +
                              (f'  {o["metavar"]}' if o['takes_value'] else ''))
        self.d_help.configure(text=o['help'] or '(no description)')
        self._loading = True
        self.value.set(self.state[o['name']]['value'])
        self._loading = False
        if o['takes_value']:
            self.d_value.configure(state='normal')
            hint = f'{o["nargs"]} values, separated by spaces' if o['nargs'] > 1 else o['metavar']
            self.d_hint.configure(text=hint)
        else:
            self.d_value.configure(state='disabled')
            self.d_hint.configure(text='on/off option — no value needed')

    def _on_value(self, *_):
        if getattr(self, '_loading', False):
            return
        o = self.iid_to_opt.get(self.current)
        if not o or not o['takes_value']:
            return
        st = self.state[o['name']]
        st['value'] = self.value.get()
        if st['value'].strip():
            st['on'] = True
        self._refresh_row(self.current)

    def _clear(self):
        for st in self.state.values():
            st['on'] = False
            st['value'] = ''
        self.leftover = ''
        self._fill()

    def _apply(self):
        parts, missing = [], []
        for _title, opts in self.groups:
            for o in opts:
                st = self.state[o['name']]
                if not st['on']:
                    continue
                if not o['takes_value']:
                    parts.append(o['name'])
                    continue
                try:
                    vals = split_args(st['value'])
                except ValueError:
                    vals = [st['value']]
                if len(vals) < o['nargs'] or not st['value'].strip():
                    missing.append(o['name'])
                    continue
                if o['nargs'] == 1:
                    vals = [st['value'].strip()]
                parts.append(o['name'] + ' ' + ' '.join(quote_arg(v) for v in vals[:o['nargs']]))
        if missing:
            messagebox.showwarning('Missing values', 'These options need a value:\n\n' + '\n'.join(missing),
                                   parent=self)
            return
        if self.leftover:
            parts.append(self.leftover)
        self.app.extra_args.set(' '.join(parts))
        self.destroy()


SEARCH_SITES = {
    'YouTube': lambda q, n: f'ytsearch{n}:{q}',
    'YouTube — newest first': lambda q, n: 'https://www.youtube.com/results?search_query='
                                           f'{urllib.parse.quote_plus(q)}&sp=CAISAhAB',
    'YouTube Music (songs)': lambda q, n: f'https://music.youtube.com/search?q={urllib.parse.quote_plus(q)}#songs',
    'SoundCloud': lambda q, n: f'scsearch{n}:{q}',
}


def _pick_thumb(thumbs):
    """The thumbnail closest to 300px wide (small enough to fetch fast, big enough to look sharp)."""
    thumbs = [t for t in thumbs or [] if t.get('url')]
    if not thumbs:
        return None
    sized = [t for t in thumbs if t.get('width')]
    return (min(sized, key=lambda t: abs(t['width'] - 300)) if sized else thumbs[-1])['url']


def _entry_date(e):
    """When a result was uploaded, as YYYY-MM-DD ('' if the site doesn't say)."""
    d = e.get('upload_date') or e.get('release_date')
    if d and len(str(d)) == 8:
        d = str(d)
        return f'{d[:4]}-{d[4:6]}-{d[6:]}'
    ts = e.get('timestamp') or e.get('release_timestamp')
    if ts:
        try:
            return time.strftime('%Y-%m-%d', time.gmtime(ts))
        except (ValueError, OverflowError, OSError):
            pass
    return ''


def _flat_opts(settings, **extra):
    """yt-dlp options for quickly listing what's behind a link (titles only, nothing downloaded)."""
    opts = dict(yt_dlp.parse_options(build_args({**settings, 'clip_start': '', 'clip_end': ''})).ydl_opts)
    # approximate_date: YouTube only says "3 weeks ago" in lists; this turns that into a date
    opts['extractor_args'] = {**(opts.get('extractor_args') or {}), 'youtubetab': {'approximate_date': ['']}}
    opts.update(extract_flat='in_playlist', quiet=True, no_warnings=True, skip_download=True,
                noplaylist=False, logger=GuiLogger(queue.Queue()), postprocessors=[], **extra)
    for k in ('download_ranges', 'download_archive', 'sleep_interval', 'max_sleep_interval', 'playlist_items'):
        opts.pop(k, None)
    return opts


def _is_list_entry(e):
    """A playlist entry that is itself a list (a channel tab, a playlist), not a single video/song."""
    ie = e.get('ie_key') or ''
    return e.get('_type') in ('url', 'url_transparent') and (
        ie in ('YoutubeTab', 'SoundcloudSet', 'SoundcloudUser', 'SunoPlaylist', 'SunoProfile')
        or bool(re.search(r'youtube\.com/(?:playlist\?|channel/|@[^/]+/?(?:videos|shorts|streams)?$)', e.get('url') or '')))


def normalize_entries(entries, n=None):
    """Flat playlist/search entries -> [{'url', 'id', 'ie', 'title', 'channel', 'duration', 'views', 'thumb',
    'date'}]. Entries that are lists themselves (channels, playlists) are left out."""
    results = []
    for e in entries or []:
        if not e or _is_list_entry(e):
            continue
        vid = e.get('id')
        ie = e.get('ie_key') or e.get('extractor_key') or ''
        youtube = ie.startswith('Youtube') or 'youtube' in (e.get('url') or '')
        url = f'https://www.youtube.com/watch?v={vid}' if youtube and vid else (e.get('webpage_url') or e.get('url'))
        if not url:
            continue
        cover = e.get('thumbnail') or _pick_thumb(e.get('thumbnails'))
        thumb = (cover if youtube and cover and 'googleusercontent' in cover  # YouTube Music album art
                 else f'https://i.ytimg.com/vi/{vid}/mqdefault.jpg' if youtube and vid else cover)
        artists = [a for a in e.get('artists') or [] if isinstance(a, str)]
        results.append({
            'url': url, 'id': vid, 'ie': ie or ('Youtube' if youtube else ''), 'title': e.get('title') or url,
            'channel': e.get('channel') or e.get('uploader') or ', '.join(artists) or '',
            'duration': e.get('duration'), 'views': e.get('view_count'), 'thumb': thumb,
            'date': _entry_date(e), 'album': e.get('album') or '', 'explicit': bool(e.get('explicit')),
        })
        if n and len(results) >= n:
            break
    return results


def run_search(site, query, n, settings):
    """Up to n results for a search: [{'url', 'id', 'title', 'channel', 'duration', 'views', 'thumb', …}]."""
    with make_ydl(_flat_opts(settings, playlistend=n)) as ydl:
        info = ydl.extract_info(SEARCH_SITES[site](query, n), download=False)
    return normalize_entries((info or {}).get('entries'), n)


_PLAYLIST_URL_RE = re.compile(
    r'(?:youtube\.com/(?:playlist\?|channel/|c/|user/|@[^/?#]+/?(?:videos|shorts|streams|releases)?/?(?:[?#]|$))'
    r'|music\.youtube\.com/(?:playlist\?|browse/)'
    r'|soundcloud\.com/[^/]+/sets/'
    r'|suno\.com/(?:playlist/|album/|@|me/?(?:[?#]|$)|create/?(?:[?#]|$)|library/?(?:[?#]|$)))', re.I)


def looks_like_playlist(url):
    """True for links that are clearly a list of things (playlist, album, channel, set) rather than one video."""
    return bool(_PLAYLIST_URL_RE.search(url or ''))


def read_history_ids():
    """The 'site id' lines of the download history (things downloaded before)."""
    try:
        with open(ARCHIVE_PATH, encoding='utf-8') as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


def list_playlist(url, settings):
    """What's in a playlist/album/channel link: (title, items, number of sub-lists skipped)."""
    with make_ydl(_flat_opts(settings)) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        return None, [], 0
    if info.get('_type') not in ('playlist', 'multi_video'):
        return info.get('title'), None, 0  # a single video, not a list
    entries = [e for e in info.get('entries') or [] if e]
    lists = sum(1 for e in entries if _is_list_entry(e))
    return info.get('title') or url, normalize_entries(entries), lists


def fetch_thumbnail(url, width=120, height=68):
    """A thumbnail as PNG bytes (Tk can't show JPEG/WebP), letterboxed to width x height. None if unavailable."""
    try:
        from PIL import Image
    except ImportError:
        return None
    import io
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15, context=_https_context()) as r:
            data = r.read(3_000_000)
        im = Image.open(io.BytesIO(data)).convert('RGB')
        im.thumbnail((width, height))
        canvas = Image.new('RGB', (width, height), (0, 0, 0))
        canvas.paste(im, ((width - im.width) // 2, (height - im.height) // 2))
        out = io.BytesIO()
        canvas.save(out, 'PNG')
        return out.getvalue()
    except Exception:
        return None


def human_count(n):
    if not n:
        return ''
    for div, unit in ((1e9, 'B'), (1e6, 'M'), (1e3, 'K')):
        if n >= div:
            return f'{n / div:.1f}'.rstrip('0').rstrip('.') + unit
    return str(n)


class SearchWindow(tk.Toplevel):
    """Search a site, tick results and add them to the download list."""
    STEP, MAX = 50, 300

    def _make_window(self, app, title):
        """Window, shared state and the outer frame (also used by the playlist picker)."""
        import base64
        self._b64 = base64.b64encode
        self.app = app
        self.title(title)
        self.configure(bg=app.palette['bg'])
        self.geometry(f'1000x{min(660, self.winfo_screenheight() - 120)}')
        self.minsize(760, 360)
        self.q = queue.Queue()
        self.results, self.images, self.n = [], {}, self.STEP
        self._gen = 0
        self._thumb_slots = threading.Semaphore(6)
        outer = ttk.Frame(self, padding=10)
        outer.pack(fill='both', expand=True)
        return outer

    def __init__(self, app, query='', site='YouTube'):
        super().__init__(app)
        outer = self._make_window(app, 'Search')
        top = ttk.Frame(outer)
        top.pack(fill='x')
        self.query = tk.StringVar(value=query)
        ent = ttk.Entry(top, textvariable=self.query, font=('Segoe UI', 11))
        ent.pack(side='left', fill='x', expand=True)
        ent.bind('<Return>', lambda e: self.search())
        self.site = tk.StringVar(value=site if site in SEARCH_SITES else 'YouTube')
        ttk.Combobox(top, textvariable=self.site, values=list(SEARCH_SITES), state='readonly', width=22).pack(
            side='left', padx=6)
        ttk.Button(top, text='Search', style='Accent.TButton', command=self.search).pack(side='left')

        # the buttons are packed first so they always stay visible; the result list gets the space left over
        bot = ttk.Frame(outer)
        self.status = tk.StringVar(value='Type something and press Enter.')
        ttk.Label(bot, textvariable=self.status).pack(side='left')
        self.btn_now = ttk.Button(bot, text='Download checked', style='Accent.TButton',
                                  command=lambda: self._add(True), state='disabled')
        self.btn_now.pack(side='right')
        self.btn_add = ttk.Button(bot, text='Add checked to list', command=lambda: self._add(False),
                                  state='disabled')
        self.btn_add.pack(side='right', padx=6)
        self.btn_more = ttk.Button(bot, text='Load more', command=self.more, state='disabled')
        self.btn_more.pack(side='right', padx=(0, 12))
        self.btn_all = ttk.Button(bot, text='Check all', width=11, command=self._toggle_all)
        self.btn_all.pack(side='right')
        ttk.Label(outer, style='Hint.TLabel',
                  text='Click a result to tick it (Shift-click ticks everything in between) · '
                       'right-click to preview, check formats or open in your browser').pack(
            side='bottom', anchor='w', pady=(6, 0))
        bot.pack(side='bottom', fill='x')
        self._make_list(outer)
        app._set_titlebar(self)
        ent.focus_set()
        self.after(60, self._pump)
        if query.strip():
            self.search()

    def _make_list(self, outer):
        p = self.app.palette
        mid = ttk.Frame(outer)
        mid.pack(fill='both', expand=True, pady=8)
        ttk.Style(self).configure('Search.Treeview', rowheight=74)
        self.tree = ttk.Treeview(mid, columns=('pick', 'title', 'channel', 'album', 'added', 'length', 'views'),
                                 show='tree headings',
                                 selectmode='none', style='Search.Treeview', height=5)
        self.tree.heading('#0', text='')
        self.tree.column('#0', width=136, stretch=False)
        self.tree.heading('pick', text='☐', command=self._toggle_all)
        self.tree.column('pick', width=36, anchor='center', stretch=False)
        self.tree.tag_configure('checked', background=p['select'])
        self.tree.tag_configure('added', foreground=p['muted'])
        self.checked, self.added, self._anchor = set(), set(), None
        self._sort = (None, False)  # (column, descending); None = the site's own order
        self._labels = dict(self.LABELS)
        for c, w, a in (('title', 360, 'w'), ('channel', 150, 'w'), ('album', 150, 'w'), ('added', 90, 'center'),
                        ('length', 70, 'e'), ('views', 70, 'e')):
            self.tree.heading(c, text=self._labels[c], command=lambda c=c: self._sort_by(c))
            self.tree.column(c, width=w, anchor=a, stretch=(c == 'title'))
        sb = ttk.Scrollbar(mid, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self.tree.bind('<Button-1>', self._click)
        self.tree.bind('<Shift-Button-1>', lambda e: self._click(e, shift=True))
        self.tree.bind('<Button-3>', self._menu)
        self.tree.bind('<Configure>', lambda e: self._fit_columns(), add='+')
        self._set_columns('')

    LABELS = {'title': 'Title', 'channel': 'Channel', 'album': 'Album', 'added': 'Added', 'length': 'Length',
              'views': 'Views'}

    def _fit_columns(self):
        try:
            shown = self.tree['displaycolumns']
        except Exception:
            return
        specs = [('#0', 136, 136, False), ('pick', 36, 36, False), ('title', 360, 140, True),
                 ('channel', 150, 90, False)]
        specs += [('album', 150, 90, False)] if 'album' in shown else [('added', 90, 70, False)]
        specs += [('length', 70, 60, False), ('views', 70, 60, False)]
        fit_tree_columns(self.tree, specs)

    def _set_columns(self, site):
        """YouTube Music: Artist / Album / Plays (it has no upload dates). Everything else: Channel / Added / Views."""
        music = site.startswith('YouTube Music')
        self.tree.configure(displaycolumns=('pick', 'title', 'channel', 'album', 'length', 'views') if music
                            else ('pick', 'title', 'channel', 'added', 'length', 'views'))
        self._labels = {**self.LABELS, **({'channel': 'Artist', 'views': 'Plays'} if music else {})}
        if (music and self._sort[0] == 'added') or (not music and self._sort[0] == 'album'):
            self._sort = (None, False)
        for c, label in self._labels.items():
            arrow = (' ▼' if self._sort[1] else ' ▲') if c == self._sort[0] else ''
            self.tree.heading(c, text=label + arrow)
        self.tree._last_fit_w = None
        self._fit_columns()

    def search(self, more=False):
        q = self.query.get().strip()
        if not q:
            return
        if not more:
            self.n = self.STEP
            self.tree.delete(*self.tree.get_children())
            self.results, self.images = [], {}
            self.checked, self.added, self._anchor = set(), set(), None
        self._gen += 1
        gen, site, n, settings = self._gen, self.site.get(), self.n, self.app._collect()
        if not more:
            self._set_columns(site)
        self.status.set(f'Searching {site} for "{q}"…')
        self.btn_more.configure(state='disabled')

        def work():
            try:
                self.q.put(('results', gen, run_search(site, q, n, settings)))
            except Exception as e:
                self.q.put(('error', gen, str(e).replace('ERROR: ', '')))
        threading.Thread(target=work, daemon=True).start()

    def more(self):
        if self.n < self.MAX:
            self.n = min(self.MAX, self.n + self.STEP)
            self.search(more=True)

    def _pump(self):
        try:
            while True:
                kind, gen, data = self.q.get_nowait()
                if gen != self._gen:
                    continue  # from an older search
                if kind == 'error':
                    self.status.set(f'Search failed: {data}')
                elif kind == 'results':
                    have = {r['url'] for r in self.results}
                    new = [r for r in data if r['url'] not in have]
                    for r in new:
                        i = str(len(self.results))
                        self.results.append(r)
                        self.tree.insert('', 'end', iid=i, text='', values=(
                            '☐', ('[E] ' if r.get('explicit') else '') + r['title'], r['channel'],
                            r.get('album', ''), r.get('date', ''),
                            human_eta(r['duration']) if r['duration'] else '',
                            human_count(r['views'])))
                        if r['thumb']:
                            self._load_thumb(gen, i, r['thumb'])
                    shown = len(self.results)
                    self.status.set(f'{shown} result{"s" if shown != 1 else ""}' if shown else 'No results.')
                    can_more = shown >= self.n and self.n < self.MAX
                    self.btn_more.configure(state='normal' if can_more else 'disabled')
                    if new and self._sort[0]:
                        self._apply_sort()  # keep "Load more" results in the chosen order
                    self._update_count()
                elif kind == 'thumb':
                    iid, png = data
                    if png and self.tree.exists(iid):
                        img = tk.PhotoImage(data=self._b64(png).decode())
                        self.images[iid] = img
                        self.tree.item(iid, image=img)
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(60, self._pump)

    def _load_thumb(self, gen, iid, url):
        def work():
            with self._thumb_slots:
                if gen == self._gen:
                    self.q.put(('thumb', gen, (iid, fetch_thumbnail(url))))
        threading.Thread(target=work, daemon=True).start()

    def _selected(self):
        return [self.results[int(i)] for i in sorted(self.checked, key=int)]

    _SORT_KEYS = {
        'title': lambda r: (r['title'] or '').casefold(),
        'channel': lambda r: (r['channel'] or '').casefold(),
        'album': lambda r: (r.get('album') or '').casefold(),
        'added': lambda r: r.get('date') or '',
        'length': lambda r: r['duration'] or 0,
        'views': lambda r: r['views'] or 0,
    }

    def _sort_by(self, col):
        """Click a heading: sort by it; click again to flip; a third time goes back to the site's order.
        Numbers start biggest-first (most views, longest), text starts A→Z."""
        cur, desc = self._sort
        first_desc = col in ('added', 'length', 'views')  # newest / longest / most viewed first
        if cur != col:
            self._sort = (col, first_desc)
        elif desc == first_desc:
            self._sort = (col, not desc)
        else:
            self._sort = (None, False)
        self._apply_sort()

    def _apply_sort(self):
        col, desc = self._sort
        rows = list(self.tree.get_children())
        if col:
            key = self._SORT_KEYS[col]
            # results without a value (no view count etc.) always go last
            have = [i for i in rows if key(self.results[int(i)]) not in ('', 0)]
            missing = sorted((i for i in rows if i not in set(have)), key=int)
            rows = sorted(sorted(have, key=int), key=lambda i: key(self.results[int(i)]), reverse=desc) + missing
        else:
            rows.sort(key=int)
        for n, iid in enumerate(rows):
            self.tree.move(iid, '', n)
        for c in self._SORT_KEYS:
            arrow = (' ▼' if desc else ' ▲') if c == col else ''
            self.tree.heading(c, text=self._labels[c] + arrow)
        self._anchor = None  # Shift-click ranges follow what's on screen

    def _set_checked(self, iid, on):
        if on:
            self.checked.add(iid)
        else:
            self.checked.discard(iid)
        self.tree.set(iid, 'pick', '☑' if on else ('✓' if iid in self.added else '☐'))
        self.tree.item(iid, tags=('checked',) if on else (('added',) if iid in self.added else ()))

    def _click(self, e, shift=False):
        if self.tree.identify_region(e.x, e.y) == 'heading':
            return  # let the ☐ header (check all) and column headings work
        iid = self.tree.identify_row(e.y)
        if not iid:
            return 'break'
        if shift and self._anchor is not None and self.tree.exists(self._anchor):
            rows = list(self.tree.get_children())
            a, b = sorted((rows.index(self._anchor), rows.index(iid)))
            on = self._anchor in self.checked
            for r in rows[a:b + 1]:
                self._set_checked(r, on)
        else:
            self._set_checked(iid, iid not in self.checked)
            self._anchor = iid
        self._update_count()
        return 'break'

    def _toggle_all(self):
        rows = self.tree.get_children()
        on = len(self.checked) < len(rows)
        for r in rows:
            self._set_checked(r, on)
        self._update_count()

    def _update_count(self):
        n, total = len(self.checked), len(self.tree.get_children())
        for b in (self.btn_add, self.btn_now):
            b.configure(state='normal' if n else 'disabled')
        self.btn_now.configure(text=f'Download {n} checked' if n else 'Download checked')
        self.btn_add.configure(text=f'Add {n} to list' if n else 'Add checked to list')
        everything = bool(total) and n == total
        self.btn_all.configure(text='Uncheck all' if everything else 'Check all')
        self.tree.heading('pick', text='☑' if everything else '☐')

    def _add(self, start):
        picked = sorted(self.checked, key=int)
        urls = [self.results[int(i)]['url'] for i in picked]
        if not urls:
            return
        added = self.app._add_urls(urls, 'search')
        self.added.update(picked)
        for i in picked:  # untick them, and mark them as already added
            self._set_checked(i, False)
        self._update_count()
        what = f'{added} link{"s" if added != 1 else ""}'
        if start and not self.app._busy():
            self.app._start()
            self.status.set(f'Downloading {what} — progress is in the main window' if added
                            else 'Already in the list — downloading it now')
        elif start:
            self.status.set(f'Added {what} — downloads are already running; press Download when they finish')
        else:
            self.status.set(f'Added {what} to the list' if added else 'Already in the list')

    def _menu(self, e):
        iid = self.tree.identify_row(e.y)
        if not iid:
            return
        r = self.results[int(iid)]
        p = self.app.palette
        m = tk.Menu(self, tearoff=0, background=p['surface'], foreground=p['fg'],
                    activebackground=p['accent'], activeforeground=p['on_accent'])
        m.add_command(label='Preview & clip…', command=lambda: PreviewWindow(self.app, r['url']))
        m.add_command(label='Choose exact quality…', command=lambda: FormatsWindow(self.app, r['url']))
        m.add_separator()
        m.add_command(label='Open in browser', command=lambda: __import__('webbrowser').open(r['url']))
        m.add_command(label='Copy link', command=lambda: self.app._copy(r['url']))
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()


class PlaylistPicker(SearchWindow):
    """Tick which items of a playlist / album / channel to download. Only the ticked ones are downloaded
    when that link runs (things you downloaded before start unticked)."""
    MAX_THUMBS = 400

    def __init__(self, app, url):
        tk.Toplevel.__init__(self, app)
        outer = self._make_window(app, 'Pick items')
        self.url = url
        self.n = 0
        top = ttk.Frame(outer)
        top.pack(fill='x')
        self.lbl_title = ttk.Label(top, text='Loading the list…', font=('Segoe UI', 12, 'bold'))
        self.lbl_title.pack(anchor='w')
        ttk.Label(top, text=url, style='Hint.TLabel').pack(anchor='w')

        bot = ttk.Frame(outer)
        self.status = tk.StringVar(value='Getting the list of items…')
        ttk.Label(bot, textvariable=self.status).pack(side='left')
        self.btn_now = ttk.Button(bot, text='Use these', style='Accent.TButton', command=self._use, state='disabled')
        self.btn_now.pack(side='right')
        ttk.Button(bot, text='Cancel', command=self.destroy).pack(side='right', padx=6)
        self.btn_all = ttk.Button(bot, text='Check all', width=11, command=self._toggle_all)
        self.btn_all.pack(side='right', padx=(0, 12))
        self.btn_add = self.btn_more = None
        ttk.Label(outer, style='Hint.TLabel',
                  text='Only the ticked items are downloaded when this link runs · Shift-click ticks a range · '
                       'click a column title to sort · right-click to preview').pack(
            side='bottom', anchor='w', pady=(6, 0))
        bot.pack(side='bottom', fill='x')
        self._make_list(outer)
        app._set_titlebar(self)
        self.after(60, self._pump)
        self._load()

    def _load(self):
        self._gen += 1
        gen, settings = self._gen, self.app._collect()

        def work():
            try:
                self.q.put(('list', gen, list_playlist(self.url, settings)))
            except Exception as e:
                self.q.put(('error', gen, str(e).replace('ERROR: ', '')))
        threading.Thread(target=work, daemon=True).start()

    def _pump(self):
        try:
            while True:
                kind, gen, data = self.q.get_nowait()
                if gen != self._gen:
                    continue
                if kind == 'error':
                    self.lbl_title.configure(text='Could not get the list')
                    self.status.set(data)
                elif kind == 'list':
                    self._fill(*data)
                elif kind == 'thumb':
                    iid, png = data
                    if png and self.tree.exists(iid):
                        img = tk.PhotoImage(data=self._b64(png).decode())
                        self.images[iid] = img
                        self.tree.item(iid, image=img)
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(60, self._pump)

    def _fill(self, title, items, lists):
        self.lbl_title.configure(text=title or self.url)
        if items is None:
            self.status.set('This link is a single item, not a playlist — there is nothing to pick.')
            return
        if not items:
            self.status.set('This link contains several lists (for example a channel\'s Videos and Shorts). '
                            'Paste the one you want, like …/videos, and pick from that.' if lists
                            else 'The list is empty.')
            return
        history = read_history_ids()
        earlier = self.app.item_picks.get(self.url)
        had = 0
        for i, r in enumerate(items):
            iid = str(i)
            self.results.append(r)
            self.tree.insert('', 'end', iid=iid, text='', values=(
                '☐', r['title'], r['channel'], r.get('album', ''), r.get('date', ''),
                human_eta(r['duration']) if r['duration'] else '', human_count(r['views'])))
            before = r['id'] and r['ie'] and f"{r['ie'].lower()} {r['id']}" in history
            if before:
                self.added.add(iid)  # greyed: downloaded before
                had += 1
            on = (r['id'] in earlier) if earlier is not None else not before
            self._set_checked(iid, on)
            if r['thumb'] and i < self.MAX_THUMBS:
                self._load_thumb(self._gen, iid, r['thumb'])
        self._had = had
        self._update_count()

    def _update_count(self):
        n, total = len(self.checked), len(self.tree.get_children())
        self.btn_now.configure(state='normal' if n else 'disabled',
                               text=f'Use these {n}' if n and n < total else 'Use all')
        everything = bool(total) and n == total
        self.btn_all.configure(text='Uncheck all' if everything else 'Check all')
        self.tree.heading('pick', text='☑' if everything else '☐')
        if total:
            had = getattr(self, '_had', 0)
            self.status.set(f'{n} of {total} ticked' + (f' · {had} greyed out = downloaded before' if had else ''))

    def _use(self):
        ids = [self.results[int(i)]['id'] for i in self.checked]
        if len(self.checked) == len(self.results) or not all(ids):
            self.app.item_picks.pop(self.url, None)  # everything: no need to remember a selection
        else:
            self.app.item_picks[self.url] = set(ids)
        self.app._add_urls([self.url], 'the playlist picker')
        self.app._show_overrides()
        self.destroy()


AUDIO_EXTS = {'mp3', 'm4a', 'aac', 'opus', 'ogg', 'oga', 'wav', 'flac', 'alac', 'wma', 'aiff', 'aif', 'mka'}


def save_pending(kind, urls, format_overrides=None, item_picks=None):
    """Remember links that aren't finished, so they come back after Grabbit closes or crashes.
    kind: 'batch' (they were downloading) or 'list' (they were just waiting in the box)."""
    try:
        if not urls:
            if os.path.exists(PENDING_PATH):
                os.remove(PENDING_PATH)
            return
        urls = list(dict.fromkeys(urls))
        data = {'kind': kind, 'urls': urls, 't': int(time.time()),
                'format_overrides': {u: f for u, f in (format_overrides or {}).items() if u in urls},
                'item_picks': {u: sorted(i for i in ids if i) for u, ids in (item_picks or {}).items() if u in urls}}
        tmp = PENDING_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        os.replace(tmp, PENDING_PATH)
    except OSError:
        pass


def load_pending():
    try:
        with open(PENDING_PATH, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get('urls') else None
    except (OSError, ValueError):
        return None


def library_add(entry):
    """Note a finished download in the library (one JSON object per line, oldest first)."""
    try:
        with open(LIBRARY_PATH, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError:
        pass


def library_load():
    """Everything in the library, newest first."""
    items = []
    try:
        with open(LIBRARY_PATH, encoding='utf-8') as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get('path'):
                    items.append(e)
    except OSError:
        pass
    items.reverse()
    return items


def library_save(items_newest_first):
    tmp = LIBRARY_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        for e in reversed(items_newest_first):
            f.write(json.dumps(e, ensure_ascii=False) + '\n')
    os.replace(tmp, LIBRARY_PATH)


def forget_in_history(archive_ids):
    """Take these items out of the download history, so they can be downloaded again. Returns how many."""
    gone = {a.strip().lower() for a in archive_ids if a}
    if not gone:
        return 0
    try:
        with open(ARCHIVE_PATH, encoding='utf-8') as f:
            lines = f.readlines()
    except OSError:
        return 0
    keep = [l for l in lines if l.strip().lower() not in gone]
    if len(keep) != len(lines):
        with open(ARCHIVE_PATH, 'w', encoding='utf-8') as f:
            f.writelines(keep)
    return len(lines) - len(keep)


class HistoryWindow(tk.Toplevel):
    """What "Only get new items" remembers: tick items and forget them (so they download again), or forget all."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        p = app.palette
        self.title('Remembered downloads')
        self.configure(bg=p['bg'])
        self.geometry(f'820x{min(520, self.winfo_screenheight() - 120)}')
        self.minsize(560, 300)
        outer = ttk.Frame(self, padding=10)
        outer.pack(fill='both', expand=True)

        top = ttk.Frame(outer)
        top.pack(fill='x')
        ttk.Label(top, text='Search').pack(side='left')
        self.query = tk.StringVar()
        ent = ttk.Entry(top, textvariable=self.query)
        ent.pack(side='left', fill='x', expand=True, padx=(6, 0))
        self.query.trace_add('write', lambda *_: self._fill())

        bot = ttk.Frame(outer)
        self.status = tk.StringVar()
        ttk.Label(bot, textvariable=self.status).pack(side='left')
        ttk.Button(bot, text='Close', command=self.destroy).pack(side='right')
        ttk.Button(bot, text='Forget All', command=self._forget_all).pack(side='right', padx=6)
        self.btn_sel = ttk.Button(bot, text='Forget Selected', style='Accent.TButton', command=self._forget_sel,
                                  state='disabled')
        self.btn_sel.pack(side='right')
        self.btn_all = ttk.Button(bot, text='Check all', width=11, command=self._toggle_all)
        self.btn_all.pack(side='right', padx=(0, 12))
        ttk.Label(outer, style='Hint.TLabel',
                  text='Click an item to tick it (Shift-click ticks everything in between) · forgotten items are '
                       'downloaded again next time').pack(side='bottom', anchor='w', pady=(6, 0))
        bot.pack(side='bottom', fill='x')

        mid = ttk.Frame(outer)
        mid.pack(fill='both', expand=True, pady=8)
        self.tree = ttk.Treeview(mid, columns=('pick', 'title', 'site', 'when'), show='headings', selectmode='none')
        self.tree.heading('pick', text='☐', command=self._toggle_all)
        self.tree.column('pick', width=36, anchor='center', stretch=False)
        for c, label, w, a in (('title', 'Title', 440, 'w'), ('site', 'Site', 110, 'w'),
                               ('when', 'Downloaded', 130, 'w')):
            self.tree.heading(c, text=label)
            self.tree.column(c, width=w, anchor=a, stretch=(c == 'title'))
        self.tree.tag_configure('checked', background=p['select'])
        self.tree.tag_configure('unknown', foreground=p['muted'])
        specs = [('pick', 36, 36, False), ('title', 440, 160, True), ('site', 110, 80, False),
                 ('when', 130, 100, False)]
        self.tree.bind('<Configure>', lambda e: fit_tree_columns(self.tree, specs), add='+')
        sb = ttk.Scrollbar(mid, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self.tree.bind('<Button-1>', self._click)
        self.tree.bind('<Shift-Button-1>', lambda e: self._click(e, shift=True))

        self.checked, self._anchor = set(), None
        self._load()
        app._set_titlebar(self)
        ent.focus_set()

    def _load(self):
        """Read the history file and put names to the ids, using the library where it knows them."""
        try:
            with open(ARCHIVE_PATH, encoding='utf-8') as f:
                ids = [line.strip() for line in f if line.strip()]
        except OSError:
            ids = []
        known = {}
        for e in library_load():  # newest first, so the latest download of an item wins
            a = (e.get('archive') or '').strip().lower()
            if a and a not in known:
                known[a] = e
        self.items = []
        seen = set()
        for a in reversed(ids):  # newest first
            if a.lower() in seen:
                continue
            seen.add(a.lower())
            site, _, vid = a.partition(' ')
            e = known.get(a.lower())
            title = (e.get('title') if e else '') or ''
            when = time.strftime('%Y-%m-%d %H:%M', time.localtime(e['t'])) if e and e.get('t') else ''
            self.items.append({'archive': a, 'title': title or f'(name not known) {vid or a}',
                               'site': (e.get('site') if e else '') or site.capitalize(), 'when': when,
                               'unknown': not title})
        self.checked = {i for i in self.checked if i < len(self.items)}
        self._fill()

    def _fill(self):
        q = self.query.get().strip().lower()
        self.tree.delete(*self.tree.get_children())
        for i, it in enumerate(self.items):
            if q and q not in f"{it['title']} {it['site']} {it['archive']}".lower():
                continue
            on = i in self.checked
            self.tree.insert('', 'end', iid=str(i), values=('☑' if on else '☐', it['title'], it['site'], it['when']),
                             tags=('checked',) if on else (('unknown',) if it['unknown'] else ()))
        self._update_count()

    def _set_checked(self, iid, on):
        i = int(iid)
        if on:
            self.checked.add(i)
        else:
            self.checked.discard(i)
        self.tree.set(iid, 'pick', '☑' if on else '☐')
        self.tree.item(iid, tags=('checked',) if on else (('unknown',) if self.items[i]['unknown'] else ()))

    def _click(self, e, shift=False):
        if self.tree.identify_region(e.x, e.y) == 'heading':
            return
        iid = self.tree.identify_row(e.y)
        if not iid:
            return 'break'
        if shift and self._anchor is not None and self.tree.exists(self._anchor):
            rows = list(self.tree.get_children())
            a, b = sorted((rows.index(self._anchor), rows.index(iid)))
            on = int(self._anchor) in self.checked
            for r in rows[a:b + 1]:
                self._set_checked(r, on)
        else:
            self._set_checked(iid, int(iid) not in self.checked)
            self._anchor = iid
        self._update_count()
        return 'break'

    def _toggle_all(self):
        rows = self.tree.get_children()
        on = any(int(r) not in self.checked for r in rows)
        for r in rows:
            self._set_checked(r, on)
        self._update_count()

    def _update_count(self):
        n = len(self.checked)
        rows = self.tree.get_children()
        self.btn_sel.configure(state='normal' if n else 'disabled',
                               text=f'Forget Selected ({n})' if n else 'Forget Selected')
        everything = bool(rows) and all(int(r) in self.checked for r in rows)
        self.btn_all.configure(text='Uncheck all' if everything else 'Check all')
        self.tree.heading('pick', text='☑' if everything else '☐')
        total = len(self.items)
        self.status.set(f'{total} item(s) remembered' if total else 'Nothing remembered yet.')

    def _forget_sel(self):
        ids = [self.items[i]['archive'] for i in self.checked]
        n = forget_in_history(ids)
        self.app._log(f'Forgot {n} item(s) from the download history.')
        self.checked = set()
        self._load()

    def _forget_all(self):
        if not self.items:
            return
        if not messagebox.askyesno(APP_NAME, f'Forget all {len(self.items)} remembered item(s)?\n\n'
                                   'Next time, everything will be downloaded again '
                                   '(files already in the folder are still skipped).', parent=self):
            return
        try:
            os.remove(ARCHIVE_PATH)
            self.app._log(f'Download history cleared ({len(self.items)} items).')
        except OSError as e:
            messagebox.showerror(APP_NAME, f'Could not clear the history:\n{e}', parent=self)
        self.checked = set()
        self._load()


class LibraryWindow(tk.Toplevel):
    """Everything Grabbit has downloaded: search it, open files, find them, or download them again."""
    COLS = (('when', 'Downloaded', 130, 'w'), ('title', 'Title', 420, 'w'), ('site', 'Site', 110, 'w'),
            ('type', 'Type', 70, 'center'), ('size', 'Size', 80, 'e'))

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        p = app.palette
        self.title('Grabbit  ·  Media library')
        self.configure(bg=p['bg'])
        self.geometry(f'1040x{min(740, self.winfo_screenheight() - 100)}')
        self.minsize(780, 460)
        self.items, self.shown = [], []
        self._sort = ('when', True)

        outer = ttk.Frame(self, padding=(20, 14))
        outer.pack(fill='both', expand=True)
        heading = ttk.Frame(outer)
        heading.pack(fill='x', pady=(0, 12))
        ttk.Label(heading, text='Media library', style='Title.TLabel').pack(side='left')
        self.status = tk.StringVar()
        ttk.Label(heading, textvariable=self.status, style='Hint.TLabel').pack(side='left', padx=14)
        ttk.Button(heading, text='+  Add files', command=self._import_files).pack(side='right')
        ttk.Button(heading, text='▶  Play all', style='Accent.TButton', command=self._play_all).pack(side='right', padx=8)
        top = ttk.Frame(outer)
        top.pack(fill='x')
        ttk.Label(top, text='Search').pack(side='left', padx=(0, 6))
        self.query = tk.StringVar()
        ent = ttk.Entry(top, textvariable=self.query)
        ent.pack(side='left', fill='x', expand=True)
        self.kind = tk.StringVar(value='Everything')
        ttk.Combobox(top, textvariable=self.kind, values=('Everything', 'Audio', 'Video', 'Missing files'),
                     state='readonly', width=14).pack(side='left', padx=6)
        self.query.trace_add('write', lambda *_: self._fill())
        self.kind.trace_add('write', lambda *_: self._fill())
        self.view = ttk.Button(top, text='List view', command=self._toggle_view)
        self.view.pack(side='right')
        app.player.bar(outer).pack(side='bottom', fill='x')

        bot = ttk.Frame(outer)
        ttk.Button(bot, text='Clear library…', command=self._clear_all).pack(side='right')
        ttk.Button(bot, text='Remove', command=self._remove).pack(side='right', padx=6)
        ttk.Button(bot, text='Download again', command=self._again).pack(side='right', padx=(0, 12))
        ttk.Button(bot, text='Show in folder', command=self._show).pack(side='right', padx=6)
        ttk.Button(bot, text='Play', style='Accent.TButton', command=self._play).pack(side='left')
        ttk.Button(bot, text='Open externally', command=self._open).pack(side='left', padx=6)
        bot.pack(side='bottom', fill='x')

        self.content = ttk.Frame(outer)
        self.content.pack(fill='both', expand=True, pady=10)
        self.list_view = mid = ttk.Frame(self.content)
        self.tree = ttk.Treeview(mid, columns=[c[0] for c in self.COLS], show='headings', selectmode='extended',
                                 height=5)
        for c, label, w, a in self.COLS:
            self.tree.heading(c, text=label, command=lambda c=c: self._sort_by(c))
            self.tree.column(c, width=w, anchor=a, stretch=(c == 'title'))
        self.tree.tag_configure('missing', foreground=p['muted'])
        lib_specs = [('when', 130, 110, False), ('title', 420, 160, True), ('site', 110, 80, False),
                     ('type', 70, 60, False), ('size', 80, 70, False)]
        self.tree.bind('<Configure>', lambda e: fit_tree_columns(self.tree, lib_specs), add='+')
        sb = ttk.Scrollbar(mid, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self.tree.bind('<Double-1>', lambda e: self._play() if self.tree.identify_row(e.y) else None)
        self.tree.bind('<Button-3>', self._menu)
        self.tree.bind('<Return>', lambda e: self._play())
        self.tree.bind('<Delete>', lambda e: self._remove())
        self.gallery = CoverGrid(self)
        self.gallery.pack(fill='both', expand=True)
        self.empty = ttk.Label(self.content, text='Add audio or video files to start your library', style='Head.TLabel')
        app._set_titlebar(self)
        ent.focus_set()
        self.reload()

    def _toggle_view(self):
        grid = bool(self.gallery.winfo_manager())
        (self.gallery if grid else self.list_view).pack_forget()
        (self.list_view if grid else self.gallery).pack(fill='both', expand=True)
        self.view.configure(text='Grid view' if grid else 'List view')
        self.empty.lift()

    def _import_files(self):
        paths = filedialog.askopenfilenames(parent=self, title='Add files to library',
                                            filetypes=[('Media', ' '.join('*.' + ext for ext in sorted(MEDIA_EXTS)))])
        if not paths:
            return
        known = {os.path.normcase(os.path.normpath(e['path'])) for e in self.items}
        for path in paths:
            path = os.path.abspath(path)
            if os.path.normcase(path) not in known:
                library_add({'path': path, 'title': os.path.splitext(os.path.basename(path))[0],
                             'site': 'Local', 't': int(time.time())})
                known.add(os.path.normcase(path))
        self.query.set('')
        self.kind.set('Everything')
        self.reload()

    def _play_all(self):
        items = [e for e in self.shown if not e['_missing']]
        if items:
            self.app.player.play(items[0], items)
        else:
            self.status.set('No playable files in this view')

    def _play(self):
        selected = self._sel()
        if not selected:
            return self._play_all()
        if selected[0]['_missing']:
            self.status.set('File moved or deleted')
            return
        self.app.player.play(selected[0], selected if len(selected) > 1 else self.shown)

    def reload(self):
        self.items = library_load()
        for e in self.items:
            try:
                e['_size'] = os.path.getsize(e['path'])
                e['_missing'] = False
            except OSError:
                e['_size'], e['_missing'] = None, True
            ext = os.path.splitext(e['path'])[1].lstrip('.').lower()
            e['_type'] = ext.upper()
            e['_audio'] = ext in AUDIO_EXTS
        self._fill()

    def _fill(self):
        q = self.query.get().strip().casefold()
        kind = self.kind.get()
        rows = [e for e in self.items
                if (not q or q in f"{e.get('title', '')} {e.get('site', '')} {os.path.basename(e['path'])}".casefold())
                and (kind == 'Everything' or (kind == 'Audio' and e['_audio'])
                     or (kind == 'Video' and not e['_audio']) or (kind == 'Missing files' and e['_missing']))]
        col, desc = self._sort
        keys = {'when': lambda e: e.get('t') or 0, 'title': lambda e: (e.get('title') or '').casefold(),
                'site': lambda e: (e.get('site') or '').casefold(), 'type': lambda e: e['_type'],
                'size': lambda e: e['_size'] or 0}
        rows.sort(key=keys[col], reverse=desc)
        self.shown = rows
        self.tree.delete(*self.tree.get_children())
        for i, e in enumerate(rows):
            when = time.strftime('%Y-%m-%d %H:%M', time.localtime(e['t'])) if e.get('t') else ''
            title = (e.get('title') or os.path.basename(e['path'])) + ('   (file moved or deleted)' if e['_missing'] else '')
            self.tree.insert('', 'end', iid=str(i), values=(when, title, e.get('site') or '', e['_type'],
                                                          human_bytes(e['_size']) if e['_size'] else ''),
                             tags=('missing',) if e['_missing'] else ())
        for c, label, *_ in self.COLS:
            self.tree.heading(c, text=label + ((' ▼' if desc else ' ▲') if c == col else ''))
        total, missing = len(self.items), sum(e['_missing'] for e in self.items)
        self.status.set((f'{len(rows)} of {total}' if len(rows) != total else f'{total} file{"s" if total != 1 else ""}')
                        + (f' · {missing} file{"s" if missing != 1 else ""} moved or deleted' if missing else '')
                        if total else 'No files yet')
        self.gallery.canvas.yview_moveto(0)
        self.gallery.layout()
        if rows:
            self.empty.place_forget()
        else:
            self.empty.configure(text='No matches' if total else 'Add audio or video files to start your library')
            self.empty.place(relx=0.5, rely=0.5, anchor='center')
            self.empty.lift()

    def _sort_by(self, col):
        cur, desc = self._sort
        self._sort = (col, not desc if cur == col else col in ('when', 'size'))
        self._fill()

    def _sel(self):
        return [self.shown[int(i)] for i in self.tree.selection()]

    def _open(self):
        sel = self._sel()
        for e in sel[:5]:
            if e['_missing']:
                self.status.set(f'"{e.get("title")}" is no longer where it was saved — try Download again')
            else:
                open_path(e['path'])

    def _show(self):
        sel = self._sel()
        if sel:
            e = sel[0]
            if e['_missing'] and os.path.isdir(os.path.dirname(e['path'])):
                open_path(os.path.dirname(e['path']))
            elif not e['_missing']:
                self.app._show_in_folder(e['path'])

    def _again(self):
        sel = [e for e in self._sel() if e.get('url')]
        if not sel:
            self.status.set('Select what you want to download again first')
            return
        forget_in_history(e.get('archive') for e in sel)
        added = self.app._add_urls(list(dict.fromkeys(e['url'] for e in sel)), 'the library')
        still = sum(1 for e in sel if not e['_missing'])
        msg = f'Added {added} link{"s" if added != 1 else ""} to the download list'
        if still:
            msg += (f' · {still} still exist{"s" if still == 1 else ""} in your folder — move or delete '
                    f'{"it" if still == 1 else "them"} first, or Grabbit will skip {"it" if still == 1 else "them"}')
        self.status.set(msg)

    def _remove(self):
        sel = self._sel()
        if not sel:
            return
        drop = {id(e) for e in sel}
        self.items = [e for e in self.items if id(e) not in drop]
        self._save()

    def _clear_all(self):
        if self.items and messagebox.askyesno(
                APP_NAME, f'Clear all {len(self.items)} entries from the library?\n\nYour files are not deleted — '
                'only this list is emptied.', parent=self):
            self.items = []
            self._save()

    def _save(self):
        try:
            library_save([{k: v for k, v in e.items() if not k.startswith('_')} for e in self.items])
        except OSError as e:
            messagebox.showerror(APP_NAME, f'Could not update the library:\n{e}', parent=self)
        self.reload()

    def _menu(self, ev, iid=None):
        if iid is None:
            iid = self.tree.identify_row(ev.y)
        if not iid:
            return
        if iid not in self.tree.selection():
            self.tree.selection_set(iid)
        e = self.shown[int(iid)]
        p = self.app.palette
        m = tk.Menu(self, tearoff=0, background=p['surface'], foreground=p['fg'],
                    activebackground=p['accent'], activeforeground=p['on_accent'])
        m.add_command(label='Play', command=self._play, state='disabled' if e['_missing'] else 'normal')
        m.add_command(label='Open externally', command=self._open, state='disabled' if e['_missing'] else 'normal')
        m.add_command(label='Show in folder', command=self._show)
        m.add_command(label='Download again', command=self._again, state='normal' if e.get('url') else 'disabled')
        m.add_separator()
        if e.get('url'):
            m.add_command(label='Open page in browser', command=lambda: __import__('webbrowser').open(e['url']))
            m.add_command(label='Copy link', command=lambda: self.app._copy(e['url']))
        m.add_command(label='Remove from library', command=self._remove)
        try:
            m.tk_popup(ev.x_root, ev.y_root)
        finally:
            m.grab_release()


VIDEO_EXTS = {'mp4', 'mkv', 'webm', 'mov', 'avi', 'flv', 'wmv', 'm4v', 'ts', 'mts', 'm2ts', '3gp', 'mpg', 'mpeg',
              'ogv'}
MEDIA_EXTS = AUDIO_EXTS | VIDEO_EXTS | {'webm'}

# name -> (extension, is_audio, lossy, ffmpeg arguments builder taking a quality like '192k' or 'Best')
def _abr(q, best):
    return best if q.startswith('Best') else q


CONVERT_PRESETS = {
    'MP3 audio': ('mp3', True, True, lambda q: ['-vn', '-c:a', 'libmp3lame'] + (
        ['-q:a', '0'] if q.startswith('Best') else ['-b:a', q])),
    'M4A audio (AAC)': ('m4a', True, True, lambda q: ['-vn', '-c:a', 'aac', '-b:a', _abr(q, '256k')]),
    'Opus audio': ('opus', True, True, lambda q: ['-vn', '-c:a', 'libopus', '-b:a', _abr(q, '192k')]),
    'FLAC audio (lossless)': ('flac', True, False, lambda q: ['-vn', '-c:a', 'flac']),
    'WAV audio (lossless)': ('wav', True, False, lambda q: ['-vn', '-c:a', 'pcm_s16le']),
    'MP4 video (plays everywhere)': ('mp4', False, False, lambda q: [
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-pix_fmt', 'yuv420p',
        '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart']),
    'MKV video (same quality, fast)': ('mkv', False, False, lambda q: ['-map', '0', '-c', 'copy']),
}
CONVERT_QUALITIES = ['Best', '320k', '256k', '192k', '128k', '96k']


def convert_target(src, ext, folder=None):
    """Where a converted file goes: next to the original (or in folder), never overwriting anything."""
    folder = folder or os.path.dirname(os.path.abspath(src))
    stem = os.path.splitext(os.path.basename(src))[0]
    cand = os.path.join(folder, f'{stem}.{ext}')
    if os.path.normcase(os.path.abspath(cand)) == os.path.normcase(os.path.abspath(src)):
        cand = os.path.join(folder, f'{stem} (converted).{ext}')
    n = 2
    base = os.path.splitext(cand)[0]
    while os.path.exists(cand):
        cand = f'{base} ({n}).{ext}'
        n += 1
    return cand


def convert_file(src, dst, args, progress=None, stop=None):
    """Convert one file with FFmpeg. progress(fraction or None) is called as it goes. Raises on failure."""
    ff = shutil.which('ffmpeg')
    if not ff:
        raise RuntimeError('FFmpeg was not found (it should be next to Grabbit.exe)')
    dur = probe_duration((src, None))
    proc = subprocess.Popen([ff, '-hide_banner', '-nostdin', '-loglevel', 'error', '-y', '-i', src, *args,
                             '-progress', 'pipe:1', '-nostats', dst],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
    err = []
    t = threading.Thread(target=lambda: err.extend(proc.stderr.read().decode('utf-8', 'replace').splitlines()),
                         daemon=True)
    t.start()
    try:
        for raw in proc.stdout:
            if stop is not None and stop.is_set():
                proc.terminate()
                break
            line = raw.decode('ascii', 'replace').strip()
            if line.startswith('out_time_us=') and dur and progress:
                try:
                    progress(min(1.0, int(line.split('=', 1)[1]) / 1e6 / dur))
                except ValueError:
                    pass
        proc.wait()
        t.join(5)
    except BaseException:
        proc.kill()
        raise
    if stop is not None and stop.is_set():
        try:
            os.remove(dst)
        except OSError:
            pass
        raise DownloadCancelled('stopped')
    if proc.returncode != 0:
        try:
            os.remove(dst)
        except OSError:
            pass
        raise RuntimeError(err[-1] if err else f'FFmpeg failed ({proc.returncode})')
    return dst


class ConvertWindow(tk.Toplevel):
    """Convert files on your computer: pull the audio out of a video, or change the format."""

    def __init__(self, app, files=()):
        super().__init__(app)
        self.app = app
        p = app.palette
        self.title('Convert files')
        self.configure(bg=p['bg'])
        self.geometry(f'900x{min(560, self.winfo_screenheight() - 120)}')
        self.minsize(680, 340)
        self.q = queue.Queue()
        self.files = {}   # iid -> {'src', 'dst', 'state'}
        self._n = 0
        self.stop = threading.Event()
        self.running = False

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill='both', expand=True)
        top = ttk.Frame(outer)
        top.pack(fill='x')
        ttk.Label(top, text='Convert to').pack(side='left')
        self.preset = tk.StringVar(value=app.settings.get('convert_preset') or 'MP3 audio')
        if self.preset.get() not in CONVERT_PRESETS:
            self.preset.set('MP3 audio')
        ttk.Combobox(top, textvariable=self.preset, values=list(CONVERT_PRESETS), state='readonly', width=30).pack(
            side='left', padx=6)
        ttk.Label(top, text='Quality').pack(side='left', padx=(10, 0))
        self.quality = tk.StringVar(value=app.settings.get('convert_quality') or 'Best')
        self.cb_q = ttk.Combobox(top, textvariable=self.quality, values=CONVERT_QUALITIES, state='readonly', width=8)
        self.cb_q.pack(side='left', padx=6)
        self.preset.trace_add('write', lambda *_: self._on_preset())

        dest = ttk.Frame(outer)
        dest.pack(fill='x', pady=(8, 0))
        self.same_folder = tk.BooleanVar(value=app.settings.get('convert_same_folder', True))
        self.folder = tk.StringVar(value=app.settings.get('convert_folder') or '')
        ttk.Radiobutton(dest, text='Save next to each original', value=True, variable=self.same_folder,
                        command=self._on_dest).pack(side='left')
        ttk.Radiobutton(dest, text='Save in', value=False, variable=self.same_folder,
                        command=self._on_dest).pack(side='left', padx=(14, 4))
        self.ent_folder = ttk.Entry(dest, textvariable=self.folder)
        self.ent_folder.pack(side='left', fill='x', expand=True)
        self.btn_folder = ttk.Button(dest, text='Browse…', command=self._browse)
        self.btn_folder.pack(side='left', padx=(6, 0))

        bot = ttk.Frame(outer)
        self.status = tk.StringVar(value='Add files, or drag them onto this window.')
        ttk.Label(bot, textvariable=self.status).pack(side='left')
        self.btn_go = ttk.Button(bot, text='Convert', style='Accent.TButton', command=self._go)
        self.btn_go.pack(side='right')
        self.btn_stop = ttk.Button(bot, text='Stop', command=self.stop.set, state='disabled')
        self.btn_stop.pack(side='right', padx=6)
        ttk.Button(bot, text='Clear', command=self._clear).pack(side='right', padx=(0, 12))
        ttk.Button(bot, text='Remove', command=self._remove).pack(side='right', padx=6)
        ttk.Button(bot, text='Add files…', command=self._pick).pack(side='right')
        ttk.Label(outer, style='Hint.TLabel', text='The originals are never changed · double-click a finished file '
                  'to play it · right-click to show it in its folder').pack(side='bottom', anchor='w', pady=(6, 0))
        bot.pack(side='bottom', fill='x')

        mid = ttk.Frame(outer)
        mid.pack(fill='both', expand=True, pady=8)
        self.tree = ttk.Treeview(mid, columns=('file', 'size', 'status'), show='headings', selectmode='extended',
                                 height=5)
        for c, label, w, a in (('file', 'File', 520, 'w'), ('size', 'Size', 80, 'e'), ('status', 'Status', 200, 'w')):
            self.tree.heading(c, text=label)
            self.tree.column(c, width=w, anchor=a, stretch=(c == 'file'))
        conv_specs = [('file', 520, 160, True), ('size', 80, 70, False), ('status', 200, 120, True)]
        self.tree.bind('<Configure>', lambda e: fit_tree_columns(self.tree, conv_specs), add='+')
        self.tree.tag_configure('done', foreground='#1a7f37')
        self.tree.tag_configure('err', foreground='#cf222e')
        sb = ttk.Scrollbar(mid, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self.tree.bind('<Double-1>', lambda e: self._open())
        self.tree.bind('<Button-3>', self._menu)
        self.tree.bind('<Delete>', lambda e: self._remove())
        self._enable_drop()
        self._on_preset()
        self._on_dest()
        app._set_titlebar(self)
        self.protocol('WM_DELETE_WINDOW', self._close)
        self.add_files(files)
        self.after(80, self._pump)

    # ----- files -----
    def add_files(self, paths):
        have = {os.path.normcase(f['src']) for f in self.files.values()}
        added = 0
        for path in paths:
            path = os.path.abspath(path)
            if not os.path.isfile(path) or os.path.normcase(path) in have:
                continue
            iid = f'f{self._n}'
            self._n += 1
            self.files[iid] = {'src': path, 'dst': None, 'state': 'ready'}
            have.add(os.path.normcase(path))
            try:
                size = human_bytes(os.path.getsize(path))
            except OSError:
                size = ''
            self.tree.insert('', 'end', iid=iid, values=(path, size, 'Ready'))
            added += 1
        if added:
            self.status.set(f'{len(self.files)} file{"s" if len(self.files) != 1 else ""} — choose what to '
                            'convert to, then press Convert')
        return added

    def _pick(self):
        exts = ' '.join(f'*.{e}' for e in sorted(MEDIA_EXTS))
        paths = filedialog.askopenfilenames(parent=self, title='Files to convert',
                                            filetypes=[('Audio and video', exts), ('All files', '*.*')])
        self.add_files(paths)

    def _enable_drop(self):
        try:
            cmd = self.register(lambda data: (self.add_files(
                [p for p in self.tk.splitlist(data) if os.path.isfile(p)]), 'copy')[1])
            self.tk.call('tkdnd::drop_target', 'register', self.tree._w, ('DND_Files',))
            self.tk.call('bind', self.tree._w, '<<Drop>>', cmd + ' %D')
        except tk.TclError:
            pass

    def _remove(self):
        for iid in self.tree.selection():
            if self.files.get(iid, {}).get('state') != 'working':
                self.tree.delete(iid)
                self.files.pop(iid, None)

    def _clear(self):
        for iid in list(self.files):
            if self.files[iid]['state'] != 'working':
                self.tree.delete(iid)
                self.files.pop(iid)

    # ----- options -----
    def _on_preset(self):
        lossy = CONVERT_PRESETS[self.preset.get()][2]
        self.cb_q.configure(state='readonly' if lossy else 'disabled')

    def _on_dest(self):
        st = 'disabled' if self.same_folder.get() else 'normal'
        self.ent_folder.configure(state=st)
        self.btn_folder.configure(state=st)

    def _browse(self):
        d = filedialog.askdirectory(parent=self, initialdir=self.folder.get() or None)
        if d:
            self.folder.set(d)

    # ----- converting -----
    def _go(self):
        if self.running:
            return
        rows = self.tree.get_children()
        todo = [iid for iid in rows if self.files[iid]['state'] in ('ready', 'error', 'stopped')]
        if not todo:  # everything is converted already: convert it all again (e.g. to another format)
            todo = [iid for iid in rows if self.files[iid]['state'] == 'done']
        if not todo:
            self.status.set('Nothing to convert — add some files first')
            return
        folder = None
        if not self.same_folder.get():
            folder = self.folder.get().strip()
            if not folder:
                messagebox.showinfo(APP_NAME, 'Choose a folder to save the converted files in.', parent=self)
                return
            os.makedirs(folder, exist_ok=True)
        name = self.preset.get()
        ext, _audio, _lossy, build = CONVERT_PRESETS[name]
        args = build(self.quality.get())
        self.app.settings.update(convert_preset=name, convert_quality=self.quality.get(),
                                 convert_same_folder=self.same_folder.get(), convert_folder=self.folder.get())
        self.stop.clear()
        self.running = True
        self.btn_go.configure(state='disabled')
        self.btn_stop.configure(state='normal')
        for iid in todo:
            self.files[iid]['state'] = 'queued'
            self.tree.set(iid, 'status', 'Waiting…')
            self.tree.item(iid, tags=())

        def work():
            done = failed = 0
            for iid in todo:
                if self.stop.is_set():
                    self.q.put(('state', iid, 'stopped', 'Stopped'))
                    continue
                src = self.files[iid]['src']
                dst = convert_target(src, ext, folder)
                self.q.put(('state', iid, 'working', 'Converting…'))
                try:
                    convert_file(src, dst, args, lambda f, iid=iid: self.q.put(('pct', iid, f, None)), self.stop)
                    self.files[iid]['dst'] = dst
                    self.q.put(('state', iid, 'done', f'✔ {os.path.basename(dst)}'))
                    done += 1
                except DownloadCancelled:
                    self.q.put(('state', iid, 'stopped', 'Stopped'))
                except Exception as e:
                    self.q.put(('state', iid, 'error', f'Failed: {e}'))
                    failed += 1
            self.q.put(('finished', None, (done, failed), None))
        threading.Thread(target=work, daemon=True).start()

    def _pump(self):
        try:
            while True:
                kind, iid, a, b = self.q.get_nowait()
                if kind == 'pct' and self.tree.exists(iid):
                    self.tree.set(iid, 'status', f'Converting… {a * 100:.0f}%')
                elif kind == 'state' and iid in self.files:
                    self.files[iid]['state'] = a
                    if self.tree.exists(iid):
                        self.tree.set(iid, 'status', b)
                        self.tree.item(iid, tags=('done',) if a == 'done' else ('err',) if a == 'error' else ())
                elif kind == 'finished':
                    done, failed = a
                    self.running = False
                    self.btn_go.configure(state='normal')
                    self.btn_stop.configure(state='disabled')
                    self.status.set(f'Converted {done} file{"s" if done != 1 else ""}'
                                    + (f', {failed} failed (see the Status column)' if failed else '')
                                    + (' — stopped' if self.stop.is_set() else ''))
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(80, self._pump)

    # ----- after -----
    def _result(self, iid):
        f = self.files.get(iid) or {}
        return f.get('dst') if f.get('state') == 'done' and f.get('dst') and os.path.exists(f['dst']) else None

    def _open(self):
        sel = self.tree.selection()
        if sel:
            open_path(self._result(sel[0]) or self.files[sel[0]]['src'])

    def _menu(self, ev):
        iid = self.tree.identify_row(ev.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        res, src = self._result(iid), self.files[iid]['src']
        p = self.app.palette
        m = tk.Menu(self, tearoff=0, background=p['surface'], foreground=p['fg'],
                    activebackground=p['accent'], activeforeground=p['on_accent'])
        if res:
            m.add_command(label='Play / open the converted file', command=lambda: open_path(res))
            m.add_command(label='Show the converted file in its folder', command=lambda: self.app._show_in_folder(res))
            m.add_separator()
        m.add_command(label='Open the original', command=lambda: open_path(src))
        m.add_command(label='Remove from this list', command=self._remove)
        try:
            m.tk_popup(ev.x_root, ev.y_root)
        finally:
            m.grab_release()

    def _close(self):
        if self.running:
            if not messagebox.askyesno(APP_NAME, 'Files are still converting. Stop and close?', parent=self):
                return
            self.stop.set()
        self.destroy()


class Tray:
    """System-tray icon (pystray): 'downloads finished' notifications and a place to minimize to.
    Quietly does nothing if pystray isn't available (e.g. running from source without it)."""

    def __init__(self, app):
        self.app = app
        self.icon = None
        self._ready = 0.0

    def _image(self):
        from PIL import Image
        for d in (RES_DIR, HERE):
            path = os.path.join(d, 'assets', 'grabbit_64.png')
            if os.path.exists(path):
                return Image.open(path)
        return Image.new('RGBA', (64, 64), (217, 119, 87, 255))

    def ensure(self):
        if self.icon is not None:
            return True
        try:
            import pystray
            q = self.app.q
            menu = pystray.Menu(
                pystray.MenuItem(f'Show {APP_NAME}', lambda: q.put(('tray', 'show')), default=True),
                pystray.MenuItem('Quit', lambda: q.put(('tray', 'quit'))))
            self.icon = pystray.Icon(APP_NAME, self._image(), APP_NAME, menu)
            self.icon.run_detached()
            self._ready = time.time() + 0.6  # Windows needs a moment before the icon can show balloons
            return True
        except Exception:
            self.icon = None
            return False

    def notify(self, title, message):
        if not self.ensure():
            return False

        def show():
            try:
                self.icon.notify(message, title)
            except Exception:
                pass
        delay = max(0.0, self._ready - time.time())
        threading.Timer(delay, show).start() if delay else show()
        return True

    def stop(self):
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
            self.icon = None


def play_done_sound():
    try:
        import winsound
        winsound.PlaySound('SystemAsterisk', winsound.SND_ALIAS | winsound.SND_ASYNC)
    except Exception:
        try:
            print('\a', end='', flush=True)
        except Exception:
            pass


def _icon_png(name, color, size=18):
    """A small line icon (as PNG bytes) for the toolbar buttons, drawn in `color`. None without Pillow."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    import io
    k = size * 4 / 24  # drawn 4x larger on a 24-unit grid, then scaled down smoothly
    im = Image.new('RGBA', (size * 4, size * 4), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    w = max(1, round(1.9 * k))

    def P(*pts):
        return [(x * k, y * k) for x, y in pts]

    def line(*pts):
        d.line(P(*pts), fill=color, width=w, joint='curve')
        for x, y in P(pts[0], pts[-1]):  # round the ends
            d.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=color)
    if name == 'library':
        d.rounded_rectangle(P((4, 4), (20, 20)), radius=3 * k, outline=color, width=w)
        line((4, 10), (20, 10))
        line((10, 10), (10, 20))
    elif name == 'convert':
        line((4, 8), (17, 8))
        line((13.5, 4.5), (17, 8), (13.5, 11.5))
        line((20, 16), (7, 16))
        line((10.5, 12.5), (7, 16), (10.5, 19.5))
    elif name == 'updates':
        d.arc(P((3, 3), (21, 21)), start=0, end=270, fill=color, width=w)
        line((21, 3), (21, 9), (15, 9))
    elif name == 'moon':
        d.ellipse(P((3.5, 3.5), (20.5, 20.5)), fill=color)
        d.ellipse(P((9, 0), (25, 16)), fill=(0, 0, 0, 0))
    elif name == 'sun':
        d.ellipse(P((8, 8), (16, 16)), outline=color, width=w)
        for a, b in (((12, 1.5), (12, 4)), ((12, 20), (12, 22.5)), ((1.5, 12), (4, 12)), ((20, 12), (22.5, 12)),
                     ((4.6, 4.6), (6.3, 6.3)), ((17.7, 17.7), (19.4, 19.4)), ((4.6, 19.4), (6.3, 17.7)),
                     ((17.7, 6.3), (19.4, 4.6))):
            line(a, b)
    elif name == 'folder':
        line((3, 6), (9, 6), (11, 8.5), (21, 8.5), (21, 19), (3, 19), (3, 6))
    elif name == 'open':
        line((14, 4), (20, 4), (20, 10))
        line((20, 4), (11, 13))
        line((18, 14), (18, 19), (5, 19), (5, 6), (10, 6))
    elif name == 'search':
        d.ellipse(P((4, 4), (17, 17)), outline=color, width=w)
        line((15.5, 15.5), (20.5, 20.5))
    elif name == 'download':
        line((12, 3.5), (12, 15))
        line((7, 10), (12, 15), (17, 10))
        line((5, 20), (19, 20))
    elif name == 'stop':
        d.rounded_rectangle(P((6, 6), (18, 18)), radius=2 * k, outline=color, width=w)
    elif name == 'retry':
        d.arc(P((3.5, 3.5), (20.5, 20.5)), start=0, end=270, fill=color, width=w)
        line((20.5, 3), (20.5, 9), (14.5, 9))
    im = im.resize((size, size), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, 'PNG')
    return out.getvalue()


def _switch_png(on, track, knob='#ffffff', w=32, h=18):
    """An on/off switch (as PNG bytes) for the settings sidebar. None without Pillow."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    import io
    k = 4
    im = Image.new('RGBA', (w * k, h * k), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, w * k - 1, h * k - 1), radius=h * k / 2, fill=track)
    r = (h - 4) * k / 2
    cx = (w - h / 2) * k if on else h / 2 * k
    d.ellipse((cx - r, h * k / 2 - r, cx + r, h * k / 2 + r), fill=knob)
    im = im.resize((w, h), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, 'PNG')
    return out.getvalue()


def _png_image(data, master=None):
    import base64
    return tk.PhotoImage(master=master, data=base64.b64encode(data).decode('ascii'))


class Tip:
    """A small tooltip that shows `text` when the pointer rests on `widget`, in the app's theme colours
    with a border, so it stands out from whatever is behind it."""

    def __init__(self, widget, text):
        self.widget, self.text, self.win, self.job = widget, text, None, None
        widget._tip = self
        widget.bind('<Enter>', self._enter, add='+')
        widget.bind('<Leave>', self._leave, add='+')
        widget.bind('<ButtonPress>', self._leave, add='+')

    def _enter(self, _e):
        self._leave()
        self.job = self.widget.after(450, self._show)

    def _colours(self):
        p = getattr(self.widget._root(), 'palette', None) or PALETTES['dark']
        return p['surface'], p['fg'], p['muted']

    def _show(self):
        self.job = None
        try:
            bg, fg, edge = self._colours()
            self.win = tw = tk.Toplevel(self.widget)
            tw.wm_overrideredirect(True)
            try:
                tw.wm_attributes('-topmost', True)
            except tk.TclError:
                pass
            frame = tk.Frame(tw, background=edge, padx=1, pady=1)  # the 1px border
            frame.pack()
            tk.Label(frame, text=self.text, bg=bg, fg=fg, padx=9, pady=5, justify='left',
                     wraplength=340, font=('Segoe UI', 9)).pack()
            tw.update_idletasks()
            # below the widget, kept on screen
            x = self.widget.winfo_rootx() + 4
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            sw, sh = tw.winfo_screenwidth(), tw.winfo_screenheight()
            w, h = tw.winfo_reqwidth(), tw.winfo_reqheight()
            x = max(0, min(x, sw - w - 4))
            if y + h > sh - 4:
                y = self.widget.winfo_rooty() - h - 4
            tw.wm_geometry(f'+{x}+{y}')
        except tk.TclError:
            self.win = None

    def _leave(self, _e=None):
        if self.job:
            self.widget.after_cancel(self.job)
            self.job = None
        if self.win is not None:
            try:
                self.win.destroy()
            except tk.TclError:
                pass
            self.win = None


# Tooltips for the main window's buttons, checkboxes and fields, by their label
MAIN_TIPS = {
    'Search': 'Search the site picked beside it and pick results to download',
    'Paste': 'Paste the links on your clipboard into the box',
    'Clear': 'Empty the links box',
    'From file…': 'Load links from a text file, one per line',
    'Formats…': 'See every format of the link your cursor is on, and pick an exact one',
    'Pick items…': 'Choose which videos to download from the playlist or channel link your cursor is on',
    'Download': 'Download every link in the box (Ctrl+Enter). While downloads run, new links join them',
    '⬇  Download': 'Download every link in the box (Ctrl+Enter). While downloads run, new links join them',
    'Cancel': 'Stop all downloads',
    '■  Stop & save selected': 'Stop the live recordings you selected in the list and keep what was recorded',
    'Clear list': 'Remove everything from the downloads list (the files stay)',
    '↻  Retry failed': 'Try the downloads that failed again',
    'Forget…': 'Choose items to forget, so "Only get new items" downloads them again',
    'Only get new items': 'Skip anything you have downloaded before (useful for channels and playlists)',
    'Notify when done': 'Show a notification when the downloads finish',
    'with sound': 'Play a sound with the notification',
    'Embed subtitles, languages': 'Put subtitles inside the video, in the languages typed beside it (e.g. en.* or en,fr)',
    'Add song ID to Suno names': "Add the song's ID to Suno file names, so songs with the same title don't overwrite each other",
    'Preview…': 'Watch or listen to the link your cursor is on, and mark the part to keep',
    'Precise cut': 'Cut exactly at the times you set (slower). Off: faster, but may start a few seconds early',
    'Pick…': 'Browse every yt-dlp option and add one to Extra arguments',
    'Show command': 'Show the yt-dlp command these settings make',
    'Video': 'Download video (with its sound)',
    'Audio only': 'Download just the sound, converted to the audio format below',
    '✕': 'Clear the clip times',
}

SIDEBAR_WIDTH = 430
THUMB_W, THUMB_H = 64, 36


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f'{APP_NAME}' + (f'  (build {BUILD})' if BUILD else '') + f'  —  yt-dlp {YTDLP_VERSION}')
        self._set_icon()
        self._updating = False
        self.geometry('980x720')
        self.minsize(820, 420)
        self.q = queue.Queue()
        self.worker = None
        self.rows = {}
        self.settings = dict(DEFAULTS)
        self.format_overrides = {}  # link -> exact yt-dlp format chosen in the Formats window
        self.item_picks = {}        # playlist link -> ids of the items ticked in the playlist picker
        self._col_widths = {}
        self._skipped = 0
        self.tray = Tray(self)
        self.player = Player(self)
        self._load_settings()
        self.palette = PALETTES['dark' if self.settings.get('dark', True) else 'light']
        self._style()
        self._build()
        self._apply_settings()
        self._apply_theme()
        self._on_mode()
        self._example_job = None
        for v in (self.template, self.mode, self.outdir, self.outdir_audio, self.audio_format, self.container,
                  self.suno_id, self.clip_start, self.clip_end):
            v.trace_add('write', lambda *_: self._schedule_example())
        self._update_example()
        self._fit_window()
        self.after(100, self._poll)
        self.after(2000, lambda: self._check_updates(quiet=True))
        self.after(8000, remove_old_name_copy)
        self.after(400, self._restore_pending)
        self._clip_last = self._read_clipboard()
        self.after(700, self._poll_clipboard)
        self._enable_drag_and_drop()
        self.protocol('WM_DELETE_WINDOW', self._on_close)
        self.bind('<Unmap>', self._on_unmap)
        if not shutil.which('ffmpeg'):
            self._log('WARNING: FFmpeg was not found on PATH. Merging best video+audio, '
                      'audio conversion and embedding need it. Get it from https://ffmpeg.org '
                      'or https://github.com/yt-dlp/FFmpeg-Builds')
        if not any(shutil.which(x) for x in ('deno', 'node', 'bun', 'qjs')):
            self._log('WARNING: No JavaScript runtime (Deno) found. YouTube downloads may be '
                      'limited or fail. Install Deno from https://deno.land')

    # ---------- look ----------
    def _set_icon(self):
        # PNGs in several sizes: Windows picks a sharp one for the title bar (16 px) and the taskbar (32-48 px).
        # (Not the .ico: Tk reads .ico files itself and can't handle the PNG images inside, leaving it blank.)
        for d in (RES_DIR, HERE):
            folder = os.path.join(d, 'assets')
            if not os.path.exists(os.path.join(folder, 'grabbit.png')):
                continue
            imgs = []
            for name in ('grabbit.png', 'grabbit_64.png', 'grabbit_48.png', 'grabbit_32.png',
                         'grabbit_24.png', 'grabbit_16.png'):
                path = os.path.join(folder, name)
                if os.path.exists(path):
                    try:
                        imgs.append(tk.PhotoImage(file=path))
                    except tk.TclError:
                        pass
            if imgs:
                self._icon_imgs = imgs  # keep them alive
                try:
                    self.iconphoto(True, *imgs)  # True: also for every other window
                except tk.TclError:
                    pass
            return

    def _style(self):
        st = ttk.Style(self)
        st.theme_use('clam')  # the only built-in theme that can be fully recoloured
        st.configure('Accent.TButton', font=('Segoe UI', 10, 'bold'), padding=(16, 6))
        st.configure('Treeview', rowheight=24)
        st.configure('Queue.Treeview', rowheight=max(40, THUMB_H + 8), font=('Segoe UI', 10))
        st.configure('Head.TLabel', font=('Segoe UI', 10, 'bold'))
        # how much bigger than 96 dpi the screen is (Windows display scaling), for sizes given in pixels
        try:
            self._ui_scale = max(1.0, float(self.tk.call('tk', 'scaling')) / (96 / 72))
        except (tk.TclError, ValueError):
            self._ui_scale = 1.0
        # on/off switches in the sidebar (images recoloured with the theme); plain checkboxes without Pillow
        self._switch_imgs = None
        if _switch_png(True, '#000000'):
            sw, sh = round(32 * self._ui_scale), round(18 * self._ui_scale)
            self._switch_imgs = {k: tk.PhotoImage(master=self, width=sw, height=sh)
                                 for k in ('off', 'on', 'off_dis', 'on_dis')}
            try:
                st.element_create('Switch.indicator', 'image', self._switch_imgs['off'],
                                  ('disabled', 'selected', self._switch_imgs['on_dis']),
                                  ('disabled', self._switch_imgs['off_dis']),
                                  ('selected', self._switch_imgs['on']), padding=0, sticky='')
                st.layout('Switch.TCheckbutton', [('Checkbutton.padding', {'sticky': 'nswe', 'children': [
                    ('Switch.indicator', {'side': 'right', 'sticky': ''}),
                    ('Checkbutton.focus', {'side': 'left', 'sticky': 'w', 'children': [
                        ('Checkbutton.label', {'sticky': 'nswe'})]})]})])
            except tk.TclError:
                self._switch_imgs = None
        self._icons = {}

    def _icon(self, name, color):
        """A line icon as a Tk image (cached per colour), or None without Pillow."""
        key = (name, color)
        if key not in self._icons:
            data = _icon_png(name, color, round(18 * self._ui_scale))
            self._icons[key] = _png_image(data, self) if data else None
        return self._icons[key]

    def _apply_theme(self):
        p = self.palette = PALETTES['dark' if self.dark.get() else 'light'].copy()
        choice = self.accent_choice.get()
        if choice in ACCENTS:
            bright, hover, deep, dark_hover, tint, light_tint = ACCENTS[choice]
            color = bright if self.dark.get() else deep
            p.update(accent=color, accent_text=color, side_accent=bright, chip_on=tint,
                     accent_hover=hover if self.dark.get() else dark_hover, select=tint if self.dark.get() else light_tint)
        st = ttk.Style(self)
        st.configure('.', background=p['bg'], foreground=p['fg'], fieldbackground=p['field'],
                     bordercolor=p['border'], darkcolor=p['bg'], lightcolor=p['bg'],
                     troughcolor=p['field'], selectbackground=p['accent'],
                     selectforeground=p['on_accent'], insertcolor=p['fg'], focuscolor=p['accent'],
                     arrowcolor=p['muted'], font=('Segoe UI', 9))
        st.map('.', foreground=[('disabled', p['disabled'])])
        st.configure('TFrame', background=p['bg'])
        st.configure('TLabel', background=p['bg'], foreground=p['fg'])
        st.configure('Head.TLabel', background=p['bg'], foreground=p['fg'])
        st.configure('Title.TLabel', background=p['bg'], foreground=p['fg'], font=('Segoe UI', 15, 'bold'))
        st.configure('Active.TLabel', background=p['bg'], foreground=p['accent_text'])
        st.configure('Bad.TLabel', background=p['bg'], foreground=p['err'])
        st.configure('Hint.TLabel', background=p['bg'], foreground=p['muted'])
        st.configure('TLabelframe', background=p['bg'], bordercolor=p['border'])
        st.configure('TLabelframe.Label', background=p['bg'], foreground=p['muted'])
        st.configure('TButton', background=p['surface'], foreground=p['fg'], bordercolor=p['border'],
                     lightcolor=p['surface'], darkcolor=p['surface'], padding=(10, 4))
        st.map('TButton', background=[('disabled', p['bg']), ('pressed', p['hover']), ('active', p['hover'])],
               lightcolor=[('active', p['hover'])], darkcolor=[('active', p['hover'])])
        st.configure('Danger.TButton', foreground=p['err'])
        st.map('Danger.TButton', foreground=[('disabled', p['disabled'])])
        st.configure('Accent.TButton', background=p['accent'], foreground=p['on_accent'],
                     bordercolor=p['accent'], lightcolor=p['accent'], darkcolor=p['accent'])
        st.map('Accent.TButton',
               background=[('disabled', p['surface']), ('pressed', p['accent_hover']), ('active', p['accent_hover'])],
               foreground=[('disabled', p['disabled'])],
               lightcolor=[('active', p['accent_hover'])], darkcolor=[('active', p['accent_hover'])])
        for w in ('TEntry', 'TCombobox', 'TSpinbox'):
            st.configure(w, fieldbackground=p['field'], foreground=p['fg'], bordercolor=p['border'],
                         lightcolor=p['field'], darkcolor=p['field'], background=p['surface'])
            st.map(w, fieldbackground=[('disabled', p['bg']), ('readonly', p['field'])],
                   foreground=[('disabled', p['disabled'])],
                   bordercolor=[('focus', p['accent'])], lightcolor=[('focus', p['accent'])],
                   selectbackground=[('readonly', p['field'])], selectforeground=[('readonly', p['fg'])],
                   background=[('active', p['hover'])])
        for w in ('TCheckbutton', 'TRadiobutton'):
            st.configure(w, background=p['bg'], foreground=p['fg'], indicatorbackground=p['field'],
                         indicatorforeground=p['accent'], upperbordercolor=p['border'],
                         lowerbordercolor=p['border'])
            st.map(w, background=[('active', p['bg'])],
                   indicatorbackground=[('disabled', p['bg']), ('pressed', p['hover']), ('selected', p['field'])])
        # the links card in the main area
        st.configure('Card.TFrame', background=p['surface'])
        st.configure('Card.TLabel', background=p['surface'], foreground=p['fg'])
        st.configure('CardHint.TLabel', background=p['surface'], foreground=p['muted'])
        st.configure('CardActive.TLabel', background=p['surface'], foreground=p['accent_text'])
        st.configure('Card.TCheckbutton', background=p['surface'], indicatorbackground=p['field'])
        st.map('Card.TCheckbutton', background=[('active', p['surface'])])
        # the settings sidebar
        sb, sf, sfg, smu, sbo = p['side_bg'], p['side_field'], p['side_fg'], p['side_muted'], p['side_border']
        st.configure('Side.TFrame', background=sb)
        st.configure('Side.TLabel', background=sb, foreground=sfg)
        st.configure('SideHead.TLabel', background=sb, foreground=smu, font=('Segoe UI', 9, 'bold'))
        st.configure('SideHint.TLabel', background=sb, foreground=smu)
        st.configure('SideActive.TLabel', background=sb, foreground=p['side_accent'], font=('Segoe UI', 9, 'bold'))
        st.configure('SideBad.TLabel', background=sb, foreground=p['err'])
        st.configure('Brand.TLabel', background=sb, foreground=sfg, font=('Segoe UI', 15, 'bold'))
        st.configure('Side.TSeparator', background=sbo)
        st.configure('Side.TButton', background=sf, foreground=sfg, bordercolor=sbo, lightcolor=sf, darkcolor=sf,
                     padding=(10, 3))
        st.map('Side.TButton', background=[('disabled', sb), ('pressed', p['side_hover']), ('active', p['side_hover'])],
               foreground=[('disabled', smu)],
               lightcolor=[('active', p['side_hover'])], darkcolor=[('active', p['side_hover'])])
        st.configure('Icon.Side.TButton', padding=(6, 5))
        for w in ('Side.TEntry', 'Side.TCombobox', 'Side.TSpinbox'):
            st.configure(w, fieldbackground=sf, foreground=sfg, bordercolor=sbo, lightcolor=sf, darkcolor=sf,
                         background=sf, arrowcolor=smu, insertcolor=sfg, selectbackground=p['side_accent'],
                         selectforeground=p['side_on_accent'])
            st.map(w, fieldbackground=[('disabled', sb), ('readonly', sf)], foreground=[('disabled', smu)],
                   bordercolor=[('focus', p['side_accent'])], lightcolor=[('focus', p['side_accent'])],
                   selectbackground=[('readonly', sf)], selectforeground=[('readonly', sfg)],
                   background=[('active', p['side_hover'])], arrowcolor=[('disabled', sbo)])
        for w in ('Side.TCheckbutton', 'Switch.TCheckbutton'):
            st.configure(w, background=sb, foreground=sfg, indicatorbackground=sf,
                         indicatorforeground=p['side_accent'], upperbordercolor=sbo, lowerbordercolor=sbo,
                         focuscolor=sb, padding=(0, 2))
            st.map(w, background=[('active', sb)], foreground=[('disabled', smu)],
                   indicatorbackground=[('disabled', sb), ('pressed', p['side_hover']), ('selected', sf)])
        if self._switch_imgs:
            for key, (on, track) in {'off': (False, sbo), 'on': (True, p['side_accent']),
                                     'off_dis': (False, sf), 'on_dis': (True, sbo)}.items():
                img = self._switch_imgs[key]
                img.configure(data=__import__('base64').b64encode(
                    _switch_png(on, track, '#ffffff', img.width(), img.height())).decode('ascii'))
        st.configure('Treeview', background=p['field'], fieldbackground=p['field'], foreground=p['fg'],
                     bordercolor=p['border'], lightcolor=p['field'], darkcolor=p['field'])
        st.map('Treeview', background=[('selected', p['select'])], foreground=[('selected', p['fg'])])
        st.configure('Treeview.Heading', background=p['surface'], foreground=p['muted'],
                     bordercolor=p['border'], lightcolor=p['surface'], darkcolor=p['surface'],
                     font=('Segoe UI', 9, 'bold'))
        st.map('Treeview.Heading', background=[('active', p['hover'])])
        st.configure('Queue.Treeview', background=p['surface'], fieldbackground=p['surface'],
                     lightcolor=p['surface'], darkcolor=p['surface'])
        st.map('Queue.Treeview', background=[('selected', p['select'])], foreground=[('selected', p['fg'])])
        st.configure('Queue.Treeview.Heading', background=p['surface'], foreground=p['muted'],
                     bordercolor=p['border'], lightcolor=p['surface'], darkcolor=p['surface'],
                     font=('Segoe UI', 9, 'bold'), padding=(6, 6))
        st.map('Queue.Treeview.Heading', background=[('active', p['hover'])])
        st.configure('Seek.Horizontal.TScale', background=p['accent'], troughcolor=p['field'],
                     bordercolor=p['border'], lightcolor=p['accent'], darkcolor=p['accent'])
        st.map('Seek.Horizontal.TScale', background=[('active', p['accent_hover'])])
        st.configure('TProgressbar', background=p['accent'], troughcolor=p['hover'],
                     bordercolor=p['bg'], lightcolor=p['accent'], darkcolor=p['accent'])
        st.configure('TScrollbar', background=p['surface'], troughcolor=p['bg'], bordercolor=p['bg'],
                     arrowcolor=p['muted'], lightcolor=p['surface'], darkcolor=p['surface'])
        st.map('TScrollbar', background=[('active', p['hover'])])
        st.configure('Side.Vertical.TScrollbar', background=sf, troughcolor=sb, bordercolor=sb, arrowcolor=smu,
                     lightcolor=sf, darkcolor=sf)
        st.configure('TPanedwindow', background=p['bg'])
        st.configure('Sash', sashthickness=8, gripcount=0, background=p['bg'])

        self.configure(bg=p['bg'])
        if getattr(self, '_canvas', None) is not None:
            self._canvas.configure(background=p['side_bg'])
        # Combobox drop-down lists are plain Tk listboxes
        for opt, val in (('background', p['field']), ('foreground', p['fg']),
                         ('selectBackground', p['accent']), ('selectForeground', p['on_accent'])):
            self.option_add(f'*TCombobox*Listbox.{opt}', val)
        for cb in self._all_widgets(self, ttk.Combobox):
            try:
                lb = self.tk.call('ttk::combobox::PopdownWindow', cb) + '.f.l'
                self.tk.call(lb, 'configure', '-background', p['field'], '-foreground', p['fg'],
                             '-selectbackground', p['accent'], '-selectforeground', p['on_accent'])
            except tk.TclError:
                pass
        self.url_text.configure(background=p['surface'], foreground=p['fg'], insertbackground=p['fg'],
                                selectbackground=p['select'], selectforeground=p['fg'],
                                highlightthickness=0, relief='flat', borderwidth=2)
        self._links_card.configure(background=p['surface'], highlightbackground=p['accent'],
                                   highlightcolor=p['accent'])
        self.links_pane.configure(background=p['border'])
        self._list_card.configure(background=p['border'])
        self.log.configure(background=p['field'], foreground=p['fg'], insertbackground=p['fg'],
                           selectbackground=p['select'], selectforeground=p['fg'],
                           highlightthickness=1, highlightbackground=p['border'],
                           highlightcolor=p['accent'], relief='flat', borderwidth=4)
        self.log.tag_configure('warn', foreground=p['warn'])
        self.log.tag_configure('err', foreground=p['err'])
        self.url_text.tag_configure('duplicate', foreground=p['warn'], background=p['select'])
        self.tree.tag_configure('done', foreground=p['fg'])
        self.tree.tag_configure('queued', foreground=p['muted'])
        self.tree.tag_configure('processing', foreground=p['accent_text'])
        library = getattr(self, '_library_win', None)
        if library is not None and library.winfo_exists():
            library.configure(bg=p['bg'])
            library.tree.tag_configure('missing', foreground=p['muted'])
            library.gallery.schedule()
            self._set_titlebar(library)
        self.tree.tag_configure('skip', foreground=p['muted'])
        self.tree.tag_configure('err', foreground=p['err'])
        # icons in the current colours
        for btn, name, where in self._icon_buttons:
            img = self._icon(name, p['side_fg'] if where == 'side' else p['on_accent'] if where == 'accent'
                             else p['muted'] if where == 'muted' else p['fg'])
            if img is not None:
                btn.configure(image=img)
        img = self._icon('sun' if self.dark.get() else 'moon', p['side_fg'])
        if img is not None:
            self.btn_theme.configure(image=img)
        self._paint_choices()
        if self._thumb_blank is not None:
            self._thumb_blank.put(p['hover'], to=(0, 0, THUMB_W, THUMB_H))
        if getattr(self, '_banner_info', None) and self.banner.winfo_manager():
            self._show_update_banner(self._banner_info)  # plain Tk widgets, so rebuild them in the new colours
        self.bars.schedule()
        self._set_titlebar(self)

    def _paint_choices(self):
        """Colour the Video / Audio only switch and the Embed chips (plain Tk buttons) for their state."""
        p = getattr(self, 'palette', None)
        if not p or not getattr(self, '_seg_buttons', None):
            return
        self._seg_frame.configure(background=p['side_bg'])
        self._chip_frame.configure(background=p['side_bg'])
        for value, b in self._seg_buttons.items():
            on = self.mode.get() == value
            b.configure(background=p['side_accent'] if on else p['side_field'],
                        selectcolor=p['side_accent'],
                        foreground=p['side_on_accent'] if on else p['side_muted'],
                        activebackground=p['side_accent'] if on else p['side_hover'],
                        activeforeground=p['side_on_accent'] if on else p['side_fg'])
        for var, b in self._chips:
            on = bool(var.get())
            b.configure(background=p['chip_on'] if on else p['side_bg'], selectcolor=p['chip_on'],
                        foreground=p['side_fg'] if on else p['side_muted'],
                        activebackground=p['side_hover'], activeforeground=p['side_fg'],
                        disabledforeground=p['side_border'],
                        highlightbackground=p['side_accent'] if on else p['side_border'],
                        highlightcolor=p['side_accent'] if on else p['side_border'])

    def _relayout(self):
        """Fit the settings sidebar to the window: stretch it when there's room, scroll it when there isn't."""
        c = self._canvas
        h = c.winfo_height()
        if h < 50:
            return
        need = self._root_frame.winfo_reqheight()
        w = max(round(SIDEBAR_WIDTH * self._ui_scale), self._root_frame.winfo_reqwidth())
        if int(c.cget('width')) != w:
            c.configure(width=w)
        height = max(h, need)
        c.itemconfigure(self._canvas_win, width=w, height=height)
        c.configure(scrollregion=(0, 0, w, height))
        want = need > h + 1
        if want != self._vsb_shown:
            self._vsb_shown = want
            if want:
                self._vsb.pack(side='right', fill='y', before=c)
            else:
                self._vsb.pack_forget()
                c.yview_moveto(0)

    def _on_wheel(self, e):
        """Mouse wheel over the sidebar scrolls it (when it's taller than the window) — unless the pointer is
        over something that scrolls itself."""
        if not self._vsb_shown:
            return
        w = e.widget
        try:
            if not isinstance(w, tk.Misc) or w.winfo_toplevel() is not self:
                return
            if not str(w).startswith(str(self._side_holder)):
                return
            if w.winfo_class() in ('Treeview', 'Text', 'Listbox', 'TCombobox', 'TScale', 'Scale', 'TSpinbox'):
                return
        except (tk.TclError, KeyError, AttributeError):
            return
        self._canvas.yview_scroll(-1 if e.delta > 0 else 1, 'units')

    def _fit_window(self):
        """Open at the last size used, or else big enough to show everything (as far as the screen allows)."""
        self.update_idletasks()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        side_w = max(round(SIDEBAR_WIDTH * self._ui_scale), self._root_frame.winfo_reqwidth())
        # never so narrow that the downloads list has no room beside the sidebar
        self.minsize(min(side_w + round(720 * self._ui_scale), sw - 40), 460)
        geo = self.settings.get('_window') or ''
        m = re.match(r'^(\d+)x(\d+)\+(-?\d+)\+(-?\d+)$', geo)
        if m:
            w, h, x, y = map(int, m.groups())
            if 400 <= w <= sw + 20 and 300 <= h <= sh + 20 and -50 <= x < sw - 100 and -10 <= y < sh - 100:
                self.geometry(geo)
                if self.settings.get('_zoomed'):
                    try:
                        self.state('zoomed')
                    except tk.TclError:
                        pass
                return
        need_w = max(round(1200 * self._ui_scale), side_w + round(780 * self._ui_scale))
        need_h = max(round(780 * self._ui_scale), self._root_frame.winfo_reqheight() + 4)
        w, h = min(need_w, sw - 40), min(need_h, sh - 90)  # leave room for the taskbar and title bar
        self.geometry(f'{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h - 60) // 2)}')

    def _all_widgets(self, root, cls):
        out = []
        for w in root.winfo_children():
            if isinstance(w, cls):
                out.append(w)
            out += self._all_widgets(w, cls)
        return out

    def _set_titlebar(self, win):
        """Dark window title bar on Windows 10/11."""
        if not sys.platform.startswith('win'):
            return
        try:
            import ctypes
            win.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
            val = ctypes.c_int(1 if self.dark.get() else 0)
            for attr in (20, 19):
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), 4) == 0:
                    break
            # nudge Windows to repaint the title bar
            win.withdraw()
            win.deiconify()
        except Exception:
            pass

    def _toggle_theme(self):
        self._apply_theme()
        self._save_settings()

    def _flip_theme(self):
        self.dark.set(not self.dark.get())
        self._toggle_theme()

    # ---------- layout ----------
    def _build(self):
        self._icon_buttons = []   # (button, icon name, 'side' / 'main' / 'accent' / 'danger')
        self._thumb_blank = None
        outer = ttk.Frame(self)
        outer.pack(fill='both', expand=True)

        # ===== Settings sidebar (left). It scrolls on its own when the window is too short for it. =====
        holder = ttk.Frame(outer, style='Side.TFrame')
        holder.pack(side='left', fill='y')
        self._side_holder = holder
        self._canvas = tk.Canvas(holder, highlightthickness=0, borderwidth=0, background=self.palette['side_bg'],
                                 width=round(SIDEBAR_WIDTH * self._ui_scale))
        self._vsb = ttk.Scrollbar(holder, orient='vertical', command=self._canvas.yview,
                                  style='Side.Vertical.TScrollbar')
        self._canvas.configure(yscrollcommand=self._vsb.set)
        self._canvas.pack(side='left', fill='y', expand=True)
        self._vsb_shown = False
        side = ttk.Frame(self._canvas, style='Side.TFrame', padding=(18, 14, 18, 16))
        self._root_frame = side
        self._canvas_win = self._canvas.create_window(0, 0, window=side, anchor='nw')
        self._canvas.bind('<Configure>', lambda e: self._relayout())
        side.bind('<Configure>', lambda e: self.after_idle(self._relayout))
        self.bind_all('<MouseWheel>', self._on_wheel, add='+')

        def section(title):
            ttk.Separator(side, orient='horizontal', style='Side.TSeparator').pack(fill='x', pady=(10, 8))
            ttk.Label(side, text=title, style='SideHead.TLabel').pack(anchor='w', pady=(0, 6))
            f = ttk.Frame(side, style='Side.TFrame')
            f.pack(fill='x')
            return f

        def field(parent, label, widget_factory, row, col, padx=(0, 0), tip=None):
            box = ttk.Frame(parent, style='Side.TFrame')
            box.grid(row=row, column=col, sticky='ew', padx=padx, pady=(0, 6))
            lbl = ttk.Label(box, text=label, style='SideHint.TLabel')
            lbl.pack(anchor='w', pady=(0, 2))
            w = widget_factory(box)
            w.pack(fill='x')
            if tip:
                Tip(w, tip)
            return w

        def icon_button(parent, name, text, tip, command, where='side', style='Icon.Side.TButton'):
            b = ttk.Button(parent, text=text, command=command, style=style)
            if _icon_png(name, '#000000', 8) is not None:  # Pillow is there: show the icon instead of the word
                b.configure(text='', compound='image')
                self._icon_buttons.append((b, name, where))
            Tip(b, tip)
            return b

        # -- brand and tools
        brand = ttk.Frame(side, style='Side.TFrame')
        brand.pack(fill='x')
        logo = getattr(self, '_icon_imgs', None)
        small = None
        for d in (RES_DIR, HERE):
            path = os.path.join(d, 'assets', 'grabbit_32.png')
            if os.path.exists(path):
                try:
                    small = self._logo_img = tk.PhotoImage(master=self, file=path)
                except tk.TclError:
                    pass
                break
        ttk.Label(brand, text=APP_NAME, image=small or '', compound='left' if small else 'none',
                  style='Brand.TLabel').pack(side='left')
        del logo
        self.dark = tk.BooleanVar()
        self.accent_choice = tk.StringVar()
        self.btn_theme = icon_button(brand, 'moon', 'Dark mode', 'Dark mode on or off', self._flip_theme)
        self.btn_theme.pack(side='right')
        if self.btn_theme in [b for b, _, _ in self._icon_buttons]:  # its icon follows the theme, not a list entry
            self._icon_buttons = [t for t in self._icon_buttons if t[0] is not self.btn_theme]
        else:
            self.btn_theme.configure(text='Dark mode')
        icon_button(brand, 'updates', 'Updates', 'Check for updates',
                    lambda: self._check_updates(quiet=False)).pack(side='right', padx=(0, 4))
        icon_button(brand, 'convert', 'Convert…', 'Convert files to another format…',
                    self._open_convert).pack(side='right', padx=(0, 4))
        icon_button(brand, 'library', 'Library', 'Library: everything you have downloaded',
                    self._open_library).pack(side='right', padx=(0, 4))

        # -- Format
        fmt = section('Format')
        fmt.columnconfigure(0, weight=1, uniform='f')
        fmt.columnconfigure(1, weight=1, uniform='f')
        self.mode = tk.StringVar()
        seg = tk.Frame(fmt, borderwidth=0, highlightthickness=0)
        seg.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 8))
        self._seg_frame = seg
        self._seg_buttons = {}
        for i, (value, text) in enumerate((('video', 'Video'), ('audio', 'Audio only'))):
            seg.columnconfigure(i, weight=1, uniform='s')
            b = tk.Radiobutton(seg, text=text, value=value, variable=self.mode, command=self._on_mode,
                               indicatoron=False, relief='flat', borderwidth=0, overrelief='flat', offrelief='flat',
                               highlightthickness=0, font=('Segoe UI', 10, 'bold'), pady=4, cursor='hand2')
            b.grid(row=0, column=i, sticky='ew', padx=(0 if i == 0 else 3, 0))
            self._seg_buttons[value] = b
        self.mode.trace_add('write', lambda *_: self._paint_choices())

        self.quality = tk.StringVar()
        self.container = tk.StringVar()
        self.audio_format = tk.StringVar()
        self.audio_quality = tk.StringVar()
        self.cb_quality = field(fmt, 'Max quality', lambda m: ttk.Combobox(
            m, textvariable=self.quality, values=VIDEO_QUALITIES, state='readonly', width=12, style='Side.TCombobox'),
            1, 0, (0, 6))
        self.cb_container = field(fmt, 'Container', lambda m: ttk.Combobox(
            m, textvariable=self.container, values=CONTAINERS, state='readonly', width=12, style='Side.TCombobox'),
            1, 1, (6, 0))
        self.cb_afmt = field(fmt, 'Audio format', lambda m: ttk.Combobox(
            m, textvariable=self.audio_format, values=AUDIO_FORMATS, state='readonly', width=12,
            style='Side.TCombobox'), 2, 0, (0, 6))
        self.cb_aq = field(fmt, 'Audio quality', lambda m: ttk.Combobox(
            m, textvariable=self.audio_quality, values=AUDIO_QUALITIES, state='readonly', width=12,
            style='Side.TCombobox'), 2, 1, (6, 0))

        self._make_option_vars()
        chips = tk.Frame(fmt, borderwidth=0, highlightthickness=0)
        chips.grid(row=3, column=0, columnspan=2, sticky='w', pady=(2, 6))
        self._chip_frame = chips
        self._chips = []
        for var, text, tip in ((self.embed_thumb, 'Embed thumbnail', 'Put the thumbnail inside the file as its cover'),
                               (self.metadata, 'Embed metadata', 'Put the title, artist, date and so on inside the file'),
                               (self.chapters, 'Embed chapters', 'Embed chapters (video): mark the chapters inside the file')):
            b = tk.Checkbutton(chips, text=text, variable=var, indicatoron=False, relief='flat', borderwidth=0,
                               offrelief='flat', overrelief='flat', highlightthickness=1, padx=9, pady=2,
                               font=('Segoe UI', 9, 'bold'), cursor='hand2', command=self._paint_choices)
            b.pack(side='left', padx=(0, 6))
            Tip(b, tip)
            self._chips.append((var, b))
            var.trace_add('write', lambda *_: self._paint_choices())
            if var is self.chapters:
                self.chk_chapters = b
        self.subs = tk.BooleanVar()
        self.sub_langs = tk.StringVar()
        sf = ttk.Frame(fmt, style='Side.TFrame')
        sf.grid(row=4, column=0, columnspan=2, sticky='ew')
        self.chk_subs = ttk.Checkbutton(sf, text='Embed subtitles, languages', variable=self.subs,
                                        style='Side.TCheckbutton')
        self.chk_subs.pack(side='left')
        self.ent_langs = ttk.Entry(sf, textvariable=self.sub_langs, width=10, style='Side.TEntry')
        self.ent_langs.pack(side='left', fill='x', expand=True, padx=(8, 0))

        # -- Options
        ext = section('Options')
        ext.columnconfigure(0, weight=1, uniform='o')
        ext.columnconfigure(1, weight=1, uniform='o')
        sw_style = 'Switch.TCheckbutton' if self._switch_imgs else 'Side.TCheckbutton'
        for i, (var, text, tip) in enumerate((
                (self.sponsorblock, 'Remove sponsors', 'Remove sponsors (SponsorBlock): cut sponsored segments out'),
                (self.skip_existing, 'Skip existing files', 'Skip files that already exist in the folder'),
                (self.clean_on_cancel, 'Delete unfinished on cancel', 'Delete unfinished files on cancel'),
                (self.go_easy_youtube, 'Go easy on YouTube',
                 'Go easy on YouTube: pause a little between downloads so YouTube is less likely to block you'),
                (self.pick_playlist_items, 'Pick playlist items', 'Pick items when adding a playlist'),
                (self.tray_on_minimize, 'Minimize to the tray', 'Minimize to the tray instead of the taskbar'),
                (self.live_from_start, 'Record live from start',
                 'Record live streams from the start (YouTube, Twitch, Kick). Other sites record from now'),
                (self.wait_live, 'Wait for live streams', "Wait for streams that haven't started yet"))):
            c = ttk.Checkbutton(ext, text=text, variable=var, style=sw_style)
            c.grid(row=i // 2, column=i % 2, sticky='ew', padx=(0, 10) if i % 2 == 0 else (10, 0), pady=1)
            Tip(c, tip)
        nums = ttk.Frame(ext, style='Side.TFrame')
        nums.grid(row=4, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        nums.columnconfigure(0, weight=1, uniform='n')
        nums.columnconfigure(1, weight=1, uniform='n')
        field(nums, 'Concurrent Download Limit', lambda m: ttk.Spinbox(
            m, from_=1, to=10, textvariable=self.parallel, width=4, state='readonly', wrap=False,
            style='Side.TSpinbox'), 0, 0, (0, 6), 'How many downloads run at the same time (1 to 10, up to 5 for Suno playback)')
        field(nums, 'Speed limit, e.g. 2M', lambda m: ttk.Entry(m, textvariable=self.rate_limit, width=8,
                                                                 style='Side.TEntry'), 0, 1, (6, 0),
              'Most bytes per second for each download, e.g. 500K or 2M. Leave empty for no limit')
        field(nums, 'Playlist links', lambda m: ttk.Combobox(
            m, textvariable=self.playlist, values=PLAYLIST_MODES, state='readonly', width=12,
            style='Side.TCombobox'), 1, 0, (0, 6), 'What to download when a link is a video inside a playlist')
        field(nums, 'Cookies from', lambda m: ttk.Combobox(
            m, textvariable=self.cookies_browser, values=BROWSERS, state='readonly', width=12,
            style='Side.TCombobox'), 1, 1, (6, 0),
              'Use the sign-in from this browser, for private, age-restricted or members-only videos')
        nf = ttk.Frame(ext, style='Side.TFrame')
        nf.grid(row=5, column=0, columnspan=2, sticky='ew', pady=(2, 0))
        ttk.Checkbutton(nf, text='Only get new items', variable=self.only_new, style='Side.TCheckbutton').pack(
            side='left')
        ttk.Button(nf, text='Forget…', command=self._forget_history, style='Side.TButton').pack(
            side='left', padx=(10, 0))
        nt = ttk.Frame(ext, style='Side.TFrame')
        nt.grid(row=6, column=0, columnspan=2, sticky='ew', pady=(6, 0))
        ttk.Checkbutton(nt, text='Notify when done', variable=self.notify_done, style='Side.TCheckbutton').pack(
            side='left')
        ttk.Checkbutton(nt, text='with sound', variable=self.notify_sound, style='Side.TCheckbutton').pack(
            side='left', padx=(16, 0))

        # -- Output
        out = section('Output')
        out.columnconfigure(1, weight=1)
        self.outdir = tk.StringVar()
        self.outdir_audio = tk.StringVar()
        self.template = tk.StringVar()
        self.extra_args = tk.StringVar()
        self.lbl_dirs = {}
        for r, (mode, label, var) in enumerate((('video', 'Video folder', self.outdir),
                                                 ('audio', 'Audio folder', self.outdir_audio))):
            self.lbl_dirs[mode] = ttk.Label(out, text=label, style='Side.TLabel')
            self.lbl_dirs[mode].grid(row=r, column=0, sticky='w', pady=(0, 5), padx=(0, 8))
            ttk.Entry(out, textvariable=var, style='Side.TEntry').grid(row=r, column=1, sticky='ew', pady=(0, 5))
            icon_button(out, 'folder', 'Browse…', 'Choose a folder…', lambda v=var: self._browse(v)).grid(
                row=r, column=2, padx=(6, 0), pady=(0, 5))
            icon_button(out, 'open', 'Open', 'Open this folder', lambda v=var: self._open_outdir(v)).grid(
                row=r, column=3, padx=(4, 0), pady=(0, 5))
        ttk.Label(out, text='File name', style='Side.TLabel').grid(row=2, column=0, sticky='w', padx=(0, 8))
        ttk.Combobox(out, textvariable=self.template, style='Side.TCombobox', values=[
            '%(title)s [%(id)s].%(ext)s',
            '%(title)s.%(ext)s',
            '%(uploader)s - %(title)s.%(ext)s',
            '%(playlist_title|Singles)s/%(playlist_index|)s%(playlist_index& - |)s%(title)s.%(ext)s',
            '%(uploader)s/%(upload_date>%Y-%m-%d)s - %(title)s.%(ext)s',
        ]).grid(row=2, column=1, columnspan=3, sticky='ew')
        self.lbl_example = ttk.Label(out, text='', style='SideHint.TLabel',
                                     wraplength=round((SIDEBAR_WIDTH - 130) * self._ui_scale))
        self.lbl_example.grid(row=3, column=1, columnspan=3, sticky='w', pady=(3, 2))
        self.suno_id = tk.BooleanVar()
        ttk.Checkbutton(out, text='Add song ID to Suno names', variable=self.suno_id, style='Side.TCheckbutton').grid(
            row=4, column=1, columnspan=3, sticky='w')

        # -- Clip and extras
        clip = section('Clip and extras')
        self.clip_start = tk.StringVar()
        self.clip_end = tk.StringVar()
        self.clip_precise = tk.BooleanVar()
        cf = ttk.Frame(clip, style='Side.TFrame')
        cf.pack(fill='x')
        self.lbl_clip = ttk.Label(cf, text='Clip', style='Side.TLabel')
        self.lbl_clip.pack(side='left', padx=(0, 8))
        ttk.Button(cf, text='Preview…', command=self._open_preview, style='Side.TButton').pack(side='left', padx=(0, 8))
        ttk.Label(cf, text='Start', style='SideHint.TLabel').pack(side='left')
        ttk.Entry(cf, textvariable=self.clip_start, width=7, style='Side.TEntry').pack(side='left', padx=(4, 8))
        ttk.Label(cf, text='End', style='SideHint.TLabel').pack(side='left')
        ttk.Entry(cf, textvariable=self.clip_end, width=7, style='Side.TEntry').pack(side='left', padx=(4, 6))
        x = ttk.Button(cf, text='✕', width=3, style='Side.TButton',
                       command=lambda: (self.clip_start.set(''), self.clip_end.set('')))
        x.pack(side='left')
        Tip(x, 'Clear the clip times')
        cp = ttk.Frame(clip, style='Side.TFrame')
        cp.pack(fill='x', pady=(6, 0))
        ttk.Checkbutton(cp, text='Precise cut', variable=self.clip_precise, style='Side.TCheckbutton').pack(
            side='left', anchor='n')
        self.lbl_clip_hint = ttk.Label(cp, text='e.g. 1:30 to 2:45 — leave blank for the whole thing',
                                       style='SideHint.TLabel', wraplength=round((SIDEBAR_WIDTH - 150) * self._ui_scale))
        self.lbl_clip_hint.pack(side='left', padx=(12, 0), anchor='n')
        self.clip_precise.trace_add('write', lambda *_: self._on_clip_change())
        for v in (self.clip_start, self.clip_end):
            v.trace_add('write', lambda *_: self._on_clip_change())
        xa = ttk.Frame(clip, style='Side.TFrame')
        xa.pack(fill='x', pady=(8, 0))
        ttk.Label(xa, text='Extra arguments', style='SideHint.TLabel').pack(anchor='w', pady=(0, 2))
        xr = ttk.Frame(xa, style='Side.TFrame')
        xr.pack(fill='x')
        ttk.Entry(xr, textvariable=self.extra_args, style='Side.TEntry').pack(side='left', fill='x', expand=True)
        ttk.Button(xr, text='Pick…', command=self._pick_args, style='Side.TButton').pack(side='left', padx=(6, 0))
        ttk.Button(xr, text='Show command', command=self._show_cmd, style='Side.TButton').pack(
            side='left', padx=(4, 0))

        # ===== Main area (right): search, links, downloads =====
        main = ttk.Frame(outer, padding=(18, 14, 18, 12))
        self.main = main
        main.pack(side='left', fill='both', expand=True)
        self.player_bar = self.player.bar(main)
        self.banner = tk.Frame(main)  # 'update available' strip, shown when needed
        sbar = ttk.Frame(main)
        self._first_section = sbar
        sbar.pack(fill='x', pady=(0, 10))
        self.sidebar_button = ttk.Button(sbar, text='☰', width=3, command=self._sidebar)
        self.sidebar_button.pack(side='left', padx=(0, 10))
        Tip(self.sidebar_button, 'Show or hide the settings sidebar')
        ttk.Button(sbar, text='Library', command=self._open_library).pack(side='right', padx=(8, 0))
        self.view_button = ttk.Menubutton(sbar, text='View')
        view = tk.Menu(self.view_button, tearoff=False)
        view.add_command(label='Toggle settings sidebar', command=self._sidebar)
        view.add_checkbutton(label='Dark mode', variable=self.dark, command=self._toggle_theme)
        view.add_separator()
        for color in ('Classic', *ACCENTS):
            view.add_radiobutton(label=color, value=color, variable=self.accent_choice, command=self._toggle_theme)
        self.view_button.configure(menu=view)
        self.view_button.pack(side='right', padx=(8, 0))
        self.search_query = tk.StringVar()
        sico = ttk.Label(sbar, text='Search')
        sico.pack(side='left', padx=(0, 6))
        self._search_icon_label = sico
        ent = ttk.Entry(sbar, textvariable=self.search_query, font=('Segoe UI', 10))
        ent.pack(side='left', fill='x', expand=True, ipady=3)
        ent.bind('<Return>', lambda e: self._open_search())
        self.search_site = tk.StringVar(value='YouTube')
        ttk.Combobox(sbar, textvariable=self.search_site, values=list(SEARCH_SITES), state='readonly',
                     width=18).pack(side='left', padx=8, ipady=3)
        ttk.Button(sbar, text='Search', command=self._open_search).pack(side='left', ipady=1)
        self._search_win = None

        # -- Links card
        self.links_pane = tk.PanedWindow(main, orient='vertical', sashwidth=8, sashrelief='flat',
                                        borderwidth=0, opaqueresize=True)
        self.links_pane.pack(fill='both', expand=True)
        card = tk.Frame(self.links_pane, highlightthickness=1, borderwidth=0)
        self.links_pane.add(card, stretch='never')
        self._links_card = card
        inner = ttk.Frame(card, style='Card.TFrame', padding=(10, 8, 10, 8))
        self.url_text = tk.Text(inner, height=4, wrap='none', font=('Consolas', 10), undo=True)
        link_scroll = ttk.Scrollbar(card, orient='vertical', command=self.url_text.yview)
        link_scroll.pack(side='right', fill='y')
        inner.pack(side='left', fill='both', expand=True)
        self.url_text.configure(yscrollcommand=link_scroll.set)
        self.watch_clipboard = tk.BooleanVar()
        self.preview_volume = tk.DoubleVar()  # used by the Preview & clip window
        self.clear_done = tk.BooleanVar()
        hint = ttk.Frame(inner, style='Card.TFrame')
        self._url_section = ttk.Label(hint, text='One link per line',
                                      style='CardHint.TLabel')
        self.lbl_overrides = ttk.Label(hint, text='', style='CardActive.TLabel', cursor='hand2')
        self.lbl_overrides.pack(side='right')
        self._url_section.pack(side='left')
        self.link_summary = ttk.Label(hint, style='CardActive.TLabel')
        self.link_summary.pack(side='left', padx=10)
        self.url_text.bind('<<Modified>>', self._count_links)
        self.lbl_overrides.bind('<Button-1>', lambda e: self._clear_overrides())
        row = ttk.Frame(inner, style='Card.TFrame')
        row.pack(side='bottom', fill='x', pady=(8, 0))
        hint.pack(side='bottom', fill='x', pady=(4, 0))
        self.url_text.pack(fill='both', expand=True)
        btns = ttk.Frame(row, style='Card.TFrame')
        ttk.Button(btns, text='Paste', width=6, command=self._paste).pack(side='left')
        ttk.Button(btns, text='Clear', width=6, command=lambda: self.url_text.delete('1.0', 'end')).pack(side='left', padx=(6, 0))
        ttk.Button(btns, text='From file…', width=-7, command=self._load_urls).pack(side='left', padx=(6, 0))
        ttk.Button(btns, text='Formats…', width=-7, command=self._open_formats).pack(side='left', padx=(6, 0))
        ttk.Button(btns, text='Pick items…', width=-7, command=self._open_picker).pack(side='left', padx=(6, 0))
        suno = ttk.Button(btns, text='Suno playback…', width=-7, command=self._suno_playback)
        suno.pack(side='left', padx=(6, 0))
        Tip(suno, 'Choose the audio format and playback speed for Suno links')
        self.expand_links = ttk.Button(btns, text='Expand', command=self._expand_links, width=9)
        self.expand_links.pack(side='left', padx=(6, 0))
        Tip(self.expand_links, 'Resize the links box or drag the divider below it')
        for button in btns.winfo_children():
            button.configure(padding=(5, 5))
        checks = ttk.Frame(row, style='Card.TFrame')
        c = ttk.Checkbutton(checks, text='Watch clipboard', variable=self.watch_clipboard,
                            command=self._on_watch_toggle, style='Card.TCheckbutton')
        c.pack(side='left')
        Tip(c, 'Watch clipboard: links you copy are added automatically')
        c = ttk.Checkbutton(checks, text='Clear links when finished', variable=self.clear_done,
                            style='Card.TCheckbutton')
        c.pack(side='left', padx=(16, 0))
        Tip(c, 'Clear links when finished (failed ones stay)')
        self._wrap_row(row, btns, checks)

        # -- Downloads header and buttons
        downloads = ttk.Frame(self.links_pane)
        self.links_pane.add(downloads, stretch='always', minsize=round(230 * self._ui_scale))
        bar = ttk.Frame(downloads)
        bar.pack(fill='x', pady=(6, 8))
        ttl = ttk.Frame(bar)
        ttk.Label(ttl, text='Downloads', style='Title.TLabel').pack(side='left')
        self.status = tk.StringVar(value='Ready')
        ttk.Label(ttl, textvariable=self.status, style='Hint.TLabel').pack(side='left', padx=(12, 0), pady=(4, 0))
        acts = ttk.Frame(bar)
        self.btn_cancel = ttk.Button(acts, text='Cancel', command=self._cancel, state='disabled')
        self.btn_cancel.pack(side='left')
        self.btn_stop_live = ttk.Button(acts, text='■  Stop & save selected', command=self._stop_selected_live,
                                        state='disabled', style='Danger.TButton')
        self.btn_stop_live.pack(side='left', padx=(6, 0))
        ttk.Button(acts, text='Clear list', command=self._clear_list).pack(side='left', padx=(6, 0))
        self.btn_retry = ttk.Button(acts, text='↻  Retry failed', command=self._retry_failed, state='disabled')
        self.btn_retry.pack(side='left', padx=(6, 0))
        self.btn_go = ttk.Button(acts, text='⬇  Download', style='Accent.TButton', command=self._start)
        self.btn_go.pack(side='left', padx=(8, 0))
        if _icon_png('download', '#000000', 8) is not None:
            self.btn_go.configure(text='Download', compound='left')
            self._icon_buttons.append((self.btn_go, 'download', 'accent'))
        self._wrap_row(bar, ttl, acts)

        # -- Queue + log
        pane = ttk.PanedWindow(downloads, orient='vertical')
        pane.pack(fill='both', expand=True)

        lc = tk.Frame(pane, borderwidth=0, highlightthickness=0, padx=1, pady=1)  # 1px border around the list
        self._list_card = lc
        tf = ttk.Frame(lc)
        tf.pack(fill='both', expand=True)
        cols = ('title', 'progress', 'size', 'speed', 'eta', 'status')
        self.tree = ttk.Treeview(tf, columns=cols, show='tree headings', height=6, style='Queue.Treeview')
        self.tree.heading('#0', text='')
        self.tree.column('#0', width=THUMB_W + 16, minwidth=THUMB_W + 16, stretch=False, anchor='center')
        for c, w, anchor in (('title', 420, 'w'), ('progress', 80, 'e'), ('size', 90, 'e'),
                             ('speed', 100, 'e'), ('eta', 60, 'e'), ('status', 150, 'w')):
            self.tree.heading(c, text=c.capitalize() if c != 'eta' else 'ETA', anchor=anchor)
            try:
                w = max(40, int(self._col_widths.get(c, w)))
            except (TypeError, ValueError):
                pass
            # only the last column soaks up spare room, so every other column keeps the width you drag it to
            self.tree.column(c, width=w, minwidth=40, anchor=anchor, stretch=(c == 'status'))
        if _switch_png(True, '#000000'):  # Pillow is there: thumbnails can be shown
            self._thumb_blank = tk.PhotoImage(master=self, width=THUMB_W, height=THUMB_H)
        else:
            self.tree.column('#0', width=0, minwidth=0)
        vs = ttk.Scrollbar(tf, orient='vertical', command=self.tree.yview)
        hs = ttk.Scrollbar(tf, orient='horizontal', command=self.tree.xview)
        self.tree.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        hs.pack(side='bottom', fill='x')
        self.tree.pack(side='left', fill='both', expand=True)
        self._list_specs = [('title', 420, 120, True), ('progress', 150, 90, False), ('size', 90, 60, False),
                            ('speed', 100, 70, False), ('eta', 64, 50, False), ('status', 190, 80, True)]
        thumb_w = int(self.tree.column('#0', 'width'))
        self.tree.bind('<Configure>', lambda e: fit_tree_columns(self.tree, self._list_specs, padding=4 + thumb_w),
                       add='+')
        vs.pack(side='right', fill='y')
        self.tree.bind('<Double-1>', self._open_row)
        self.tree.bind('<Button-3>', self._row_menu)
        self.tree.bind('<Button-2>' if sys.platform == 'darwin' else '<Control-Button-1>', self._row_menu)
        self.bars = TreeProgressBars(self.tree, 'progress', lambda: dict(self.palette, list_bg=self.palette['surface']),
                                     on_double=self._open_row, on_menu=self._row_menu)
        self.row_paths = {}   # iid -> downloaded file
        self.row_urls = {}    # iid -> page link
        self.row_jobs = {}    # iid -> job to re-run if it failed
        self.row_imgs = {}    # iid -> its thumbnail (kept alive here)
        self._thumb_asked = set()
        self._thumb_jobs = None
        pane.add(lc, weight=4)

        lf = ttk.Frame(pane)
        self.progress = ttk.Progressbar(lf, mode='determinate', maximum=100)
        self.progress.pack(fill='x', pady=(8, 6))
        self.log = tk.Text(lf, height=4, wrap='word', font=('Consolas', 9), state='disabled')
        ls = ttk.Scrollbar(lf, orient='vertical', command=self.log.yview)
        self.log.configure(yscrollcommand=ls.set)
        self.log.pack(side='left', fill='both', expand=True)
        ls.pack(side='right', fill='y')
        pane.add(lf, weight=1)
        self._links_normal = None
        card.bind('<Configure>', self._sync_links_height)
        row.bind('<Configure>', self._sync_links_height, add='+')
        if _icon_png('search', '#000000', 8) is not None:
            self._search_icon_label.configure(text='', compound='image')
            self._icon_buttons.append((self._search_icon_label, 'search', 'muted'))

        self.bind('<Control-Return>', lambda e: self._start())
        self._add_tips()

    def show_player(self):
        if not self.player_bar.winfo_manager():
            self.player_bar.pack(side='bottom', fill='x', before=self.links_pane)

    def hide_player(self):
        self.player_bar.pack_forget()

    def _sidebar(self):
        if self._side_holder.winfo_manager():
            self._side_holder.pack_forget()
        else:
            self._side_holder.pack(side='left', fill='y', before=self.main)

    def _sync_links_height(self, event):
        # Leave room for the toolbar even when the checkboxes wrap to a second line.
        card = self._links_card
        normal = card.winfo_reqheight()
        if normal != self._links_normal:
            extra = card.winfo_height() - self._links_normal if self._links_normal else 0
            self._links_normal = normal
            minimum = normal - self.url_text.winfo_reqheight() // 2
            self.links_pane.paneconfigure(card, minsize=minimum)
            self.links_pane.sash_place(0, 0, normal + extra)
        expanded = card.winfo_height() > normal + 4
        self.expand_links.configure(text='Collapse' if expanded else 'Expand')

    def _expand_links(self):
        height = self._links_card.winfo_reqheight()
        if self._links_card.winfo_height() <= height + 4:
            height = max(height + self.url_text.winfo_reqheight(), self.links_pane.winfo_height() // 2)
        self.links_pane.sash_place(0, 0, height)

    def _count_links(self, event=None):
        box = self.url_text
        if not box.edit_modified():
            return
        box.edit_modified(False)
        box.tag_remove('duplicate', '1.0', 'end')
        seen, duplicates = set(), 0
        for index, line in enumerate(box.get('1.0', 'end-1c').splitlines(), 1):
            url = line.strip()
            if not url or url.startswith('#'):
                continue
            if url in seen:
                duplicates += 1
                box.tag_add('duplicate', f'{index}.0', f'{index}.end')
            seen.add(url)
        self.link_summary.configure(text=(f'{len(seen)} unique · {duplicates} repeated' if duplicates else
                                          f'{len(seen)} link{"s" if len(seen) != 1 else ""}') if seen else '')

    def _add_tips(self):
        """Give every button, checkbox and switch in the main window a tooltip (the ones made above keep theirs)."""
        for w in self._all_widgets(self, (ttk.Button, ttk.Checkbutton, tk.Radiobutton, tk.Checkbutton)):
            if getattr(w, '_tip', None) is not None:
                continue
            try:
                text = str(w.cget('text'))
            except tk.TclError:
                continue
            if text in MAIN_TIPS:
                Tip(w, MAIN_TIPS[text])
        fields = ((self.cb_quality, 'The highest video quality to get (lower if the video has no such size)'),
                  (self.cb_container, 'The video file type'),
                  (self.cb_afmt, 'The audio file type, for Audio only'),
                  (self.cb_aq, 'Audio quality for Audio only: Best keeps the original quality'),
                  (self.ent_langs, 'Subtitle languages, e.g. en.* or en,fr'))
        for w, text in fields:
            Tip(w, text)

    def _wrap_row(self, bar, left, right):
        """Keep `left` and `right` side by side in `bar`, or put `right` on a row of its own below `left`
        when the window is too narrow for both (so no button gets squeezed or cut off)."""
        state = {'wide': None}

        def fit(first=False):
            need = left.winfo_reqwidth() + right.winfo_reqwidth() + 24
            wide = True if first else bar.winfo_width() >= need
            if wide == state['wide']:
                return
            state['wide'] = wide
            left.pack_forget()
            right.pack_forget()
            if wide:
                left.pack(side='left')
                right.pack(side='right')
            else:
                left.pack(side='top', anchor='w')
                right.pack(side='top', anchor='e', pady=(8, 0))
        bar.bind('<Configure>', lambda e: fit(), add='+')
        fit(True)

    # ---------- thumbnails in the downloads list ----------
    def _want_thumb(self, iid, url, page=None):
        """Fetch a row's thumbnail in the background (once per row); it shows up when it arrives."""
        if page and iid not in self.row_imgs and self._thumb_blank is not None:
            try:
                from PIL import Image, ImageDraw, ImageFont, ImageTk
                host = urllib.parse.urlsplit(page).hostname or ''
                site = host.removeprefix('www.').split('.')[0].upper()
                if site:
                    labels = {'YOUTUBE': 'YT', 'YOUTU': 'YT', 'SOUNDCLOUD': 'SC', 'TWITCH': 'TW'}
                    label = labels.get(site, site[:2])
                    color = {'YT': '#b52b3d', 'SC': '#af5016', 'TW': '#6444bc'}.get(label, '#305875')
                    badge = Image.new('RGB', (THUMB_W, THUMB_H), color)
                    ImageDraw.Draw(badge).text((THUMB_W//2, THUMB_H//2), label, fill='white', anchor='mm',
                                               font=ImageFont.load_default(size=14))
                    self.row_imgs[iid] = ImageTk.PhotoImage(badge, master=self)
                    self.tree.item(iid, image=self.row_imgs[iid])
            except (ValueError, TypeError, ImportError, OSError):
                pass
        if not url or self._thumb_blank is None or iid in self._thumb_asked or not str(url).startswith('http'):
            return
        self._thumb_asked.add(iid)
        if self._thumb_jobs is None:
            self._thumb_jobs = queue.Queue()

            def work():
                while True:
                    row, link = self._thumb_jobs.get()
                    self.q.put(('row_thumb', (row, fetch_thumbnail(link, THUMB_W, THUMB_H))))
            threading.Thread(target=work, daemon=True).start()
        self._thumb_jobs.put((iid, url))

    def _set_row_thumb(self, iid, png):
        if not png:
            return
        try:
            if not self.tree.exists(iid):
                return
            img = _png_image(png, self)
            self.row_imgs[iid] = img
            self.tree.item(iid, image=img)
        except tk.TclError:
            pass

    # ---------- settings ----------
    def _vars(self):
        return {k: getattr(self, k) for k in DEFAULTS}

    def _load_settings(self):
        try:
            with open(SETTINGS_PATH, encoding='utf-8') as f:
                data = json.load(f)
            self.settings.update({k: v for k, v in data.items() if k in DEFAULTS})
            self._col_widths = data.get('col_widths') or {}
            self.settings.update({k: v for k, v in (data.get('convert') or {}).items() if k.startswith('convert_')})
            self.settings['_window'], self.settings['_zoomed'] = data.get('window'), data.get('zoomed')
        except Exception:
            pass
        if not self.settings.get('outdir_audio'):
            self.settings['outdir_audio'] = self.settings['outdir']

    def _apply_settings(self):
        for k, var in self._vars().items():
            var.set(self.settings[k])

    def _collect(self):
        s = {k: var.get() for k, var in self._vars().items()}
        # clip times apply to this run only, so they are not saved with the settings
        s.update(clip_start=self.clip_start.get(), clip_end=self.clip_end.get())
        return s

    def _on_clip_change(self):
        try:
            clip = clip_range(self._collect())
        except SettingsError:
            self.lbl_clip.configure(style='SideBad.TLabel')
            self.lbl_clip_hint.configure(text='not a valid time yet', style='SideBad.TLabel')
            return
        self.lbl_clip.configure(style='SideActive.TLabel' if clip else 'Side.TLabel')
        if clip:
            start, end = clip
            text = f'clipping {human_eta(start)} → {human_eta(end) if end is not None else "end"}'
            self.lbl_clip_hint.configure(text=text, style='SideActive.TLabel')
        else:
            self.lbl_clip_hint.configure(text='e.g. 1:30 to 2:45 — leave blank for the whole thing',
                                         style='SideHint.TLabel')
        if clip and not self.clip_precise.get():
            self.lbl_clip_hint.configure(text=self.lbl_clip_hint.cget('text')
                                         + '  (fast cut: may start a few seconds early in some players)')

    def _save_settings(self):
        try:
            data = self._collect()
            try:
                data['col_widths'] = {c: int(self.tree.column(c, 'width')) for c in self.tree['columns']}
            except Exception:
                pass
            data['convert'] = {k: v for k, v in self.settings.items() if k.startswith('convert_')}
            try:  # window size and place, so it opens the same way next time
                state = self.state()
                if state == 'normal':
                    self.settings['_window'], self.settings['_zoomed'] = self.geometry(), False
                elif state == 'zoomed':
                    self.settings['_zoomed'] = True
            except Exception:
                pass
            data['window'], data['zoomed'] = self.settings.get('_window'), bool(self.settings.get('_zoomed'))
            with open(SETTINGS_PATH, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    # ---------- actions ----------
    def _schedule_example(self):
        if self._example_job:
            self.after_cancel(self._example_job)
        self._example_job = self.after(250, self._update_example)  # once typing pauses

    def _update_example(self):
        self._example_job = None
        s = self._collect()
        name = example_filename(s)
        note = ''
        if s.get('suno_id', True) and '%(id)s' not in (s['template'] or ''):
            note = '   ·   Suno songs also get their ID, e.g. [4f85f050]'
        self.lbl_example.configure(text=f'Example: {name}{note}')

    def _on_mode(self):
        video = self.mode.get() == 'video'
        for w in (self.cb_quality, self.cb_container):
            w.configure(state='readonly' if video else 'disabled')
        for w in (self.cb_afmt, self.cb_aq):
            w.configure(state='disabled' if video else 'readonly')
        for w in (self.chk_subs, self.ent_langs, self.chk_chapters):
            w.configure(state='normal' if video else 'disabled')
        # show which folder this download will go to
        for mode, lbl in self.lbl_dirs.items():
            lbl.configure(style='SideActive.TLabel' if mode == self.mode.get() else 'Side.TLabel')
        self._paint_choices()

    def _paste(self):
        try:
            text = self.clipboard_get().strip()
        except tk.TclError:
            return
        if text:
            had = set(self._urls())
            cur = self.url_text.get('1.0', 'end').strip()
            self.url_text.insert('end', ('\n' if cur else '') + text)
            self.url_text.yview_moveto(1)
            self._maybe_pick([u for u in self._urls() if u not in had])

    def _load_urls(self):
        p = filedialog.askopenfilename(filetypes=[('Text files', '*.txt'), ('All files', '*.*')])
        if p:
            with open(p, encoding='utf-8', errors='replace') as f:
                self.url_text.insert('end', '\n' + f.read())

    def _browse(self, var):
        d = filedialog.askdirectory(initialdir=var.get() or os.path.expanduser('~'), parent=self)
        if d:
            var.set(d)

    def _open_outdir(self, var=None):
        d = (var.get() if var is not None else out_folder(self._collect())) or os.path.expanduser('~')
        os.makedirs(d, exist_ok=True)
        open_path(d)

    def _remove_urls(self, urls):
        """Take these links out of the URL box, leaving everything else (and anything added meanwhile)."""
        gone = set(urls)
        for u in gone:
            self.format_overrides.pop(u, None)
            self.item_picks.pop(u, None)
        lines = self.url_text.get('1.0', 'end-1c').splitlines()
        keep = [l for l in lines if l.strip() not in gone]
        removed = len(lines) - len(keep)
        if removed:
            while keep and not keep[-1].strip():
                keep.pop()
            self.url_text.delete('1.0', 'end')
            self.url_text.insert('1.0', '\n'.join(keep))
        self._show_overrides()
        return removed

    def _urls(self):
        lines = self.url_text.get('1.0', 'end').splitlines()
        return [u.strip() for u in lines if u.strip() and not u.strip().startswith('#')]

    def _pick_args(self):
        try:
            ArgPicker(self)
        except Exception as e:
            messagebox.showerror(APP_NAME, f'Could not load the yt-dlp option list:\n{e}')

    def _show_cmd(self):
        try:
            args = build_args(self._collect())
        except ValueError as e:
            messagebox.showerror(APP_NAME, str(e) if isinstance(e, SettingsError)
                                 else f'Extra arguments could not be parsed:\n{e}')
            return
        cmd = 'yt-dlp ' + ' '.join(quote_arg(a) for a in args) + ' ' + ' '.join(self._urls() or ['<URL>'])
        p = self.palette
        win = tk.Toplevel(self, bg=p['bg'])
        win.title('Equivalent command')
        t = tk.Text(win, wrap='word', height=8, width=100, font=('Consolas', 9), background=p['field'],
                    foreground=p['fg'], insertbackground=p['fg'], relief='flat', borderwidth=6,
                    selectbackground=p['select'], selectforeground=p['fg'])
        t.insert('1.0', cmd)
        t.pack(fill='both', expand=True, padx=8, pady=8)
        ttk.Button(win, text='Copy', command=lambda: (self.clipboard_clear(), self.clipboard_append(cmd))).pack(pady=(0, 8))

    def _busy(self):
        return bool(self.worker and self.worker.is_alive())

    def _suno_playback(self):
        urls = self._urls()
        if self._busy():
            messagebox.showinfo(APP_NAME, 'Wait for the current downloads to finish first.', parent=self)
            return
        if not urls or not all(any(ie.suitable(u) for ie in (SunoIE, SunoPlaylistIE, SunoProfileIE)) for u in urls):
            messagebox.showinfo(APP_NAME, 'Paste only Suno songs, share links, playlists, albums or public profiles.',
                                parent=self)
            return
        if not all(shutil.which(tool) for tool in ('ffmpeg', 'ffprobe')):
            messagebox.showerror(APP_NAME, 'Place ffmpeg.exe and ffprobe.exe next to Grabbit.', parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.title('Suno playback')
        dialog.transient(self)
        dialog.resizable(False, False)
        panel = ttk.Frame(dialog, padding=18)
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text='Save Suno audio', font=('Segoe UI', 13, 'bold')).pack(anchor='w')
        ttk.Label(panel, text='Grabbit plays up to five public songs at once.\n'
                  'No extension or browser login needed.', justify='left').pack(anchor='w', pady=(4, 14))
        output = tk.StringVar(dialog, 'Original M4A')
        speeds = [f'{rate}×' for rate in SunoPlayback.SPEEDS]
        speed = tk.StringVar(dialog, speeds[0])
        for label, var, choices in (('Format', output, ['Original M4A', 'mp3', 'm4a (AAC)', 'wav', 'flac', 'opus']),
                                    ('Playback speed', speed, speeds)):
            row = ttk.Frame(panel)
            row.pack(fill='x', pady=4)
            ttk.Label(row, text=label).pack(side='left')
            ttk.Combobox(row, textvariable=var, values=choices, state='readonly', width=19).pack(side='right')
        ttk.Label(panel, text='Original M4A keeps the stream codec. Choose MP3 for wider compatibility.',
                  wraplength=340).pack(anchor='w', pady=8)
        ttk.Label(panel, text='Save to ' + out_folder(dict(self._collect(), mode='audio')),
                  wraplength=340).pack(anchor='w', pady=(0, 14))
        actions = ttk.Frame(panel)
        actions.pack(fill='x')

        def start():
            playback = SunoPlayback(int(speed.get().removesuffix('×')), output.get())
            dialog.destroy()
            self._start(playback=playback)

        ttk.Button(actions, text='Save audio', command=start).pack(side='right')
        ttk.Button(actions, text='Cancel', command=dialog.destroy).pack(side='right', padx=8)
        dialog.bind('<Escape>', lambda _: dialog.destroy())
        dialog.grab_set()

    def _start(self, jobs=None, playback=None):
        if self._updating:
            return
        if self._busy():
            if not jobs:
                self._add_to_batch()
            return
        urls = jobs or list(dict.fromkeys(self._urls()))  # the same link twice only downloads once
        if not urls:
            messagebox.showinfo(APP_NAME, 'Paste at least one URL first.')
            return
        s = self._collect()
        if playback:
            s = playback.settings(s)
        if not out_folder(s):
            messagebox.showinfo(APP_NAME, f"Choose a {'n audio' if s['mode'] == 'audio' else ' video'} folder first.")
            return
        try:
            args = build_args(s)
            clip = clip_range(s)
            args_whole = build_args({**s, 'clip_start': '', 'clip_end': ''}) if clip else None
        except ValueError as e:
            messagebox.showerror(APP_NAME, str(e) if isinstance(e, SettingsError)
                                 else f'Extra arguments could not be parsed:\n{e}')
            return
        clip_confirmed = bool(jobs)  # retries keep whatever was decided before
        if clip and not jobs and len(urls) > 1:
            choice = self._ask_clip_many(f'You have {len(urls)} links', clip)
            if choice is None:
                return
            if choice:
                clip_confirmed = True
            else:
                args, args_whole = args_whole, None  # download everything whole this time
        os.makedirs(out_folder(s), exist_ok=True)
        self._save_settings()
        self.progress['value'] = 0
        self.btn_cancel.configure(state='normal')
        self.btn_retry.configure(state='disabled')
        self.status.set(f'Retrying {len(urls)} item(s)…' if jobs else f'Downloading {len(urls)} link(s)…')
        self._started = time.time()
        try:
            n = max(1, min(10, int(self.parallel.get())))
        except (tk.TclError, ValueError):
            n = 1
        self._overall_total = 0
        self._skipped = 0
        self._bot_hits = 0
        if s.get('go_easy_youtube', True) and has_youtube(urls):
            args = args + GO_EASY_ARGS
            if args_whole:
                args_whole = args_whole + GO_EASY_ARGS
            if n > GO_EASY_MAX_PARALLEL:
                n = GO_EASY_MAX_PARALLEL
            self._log(f'Go easy on YouTube: pausing 3–8 s between YouTube downloads, at most '
                      f'{GO_EASY_MAX_PARALLEL} at a time (turn off under Options)')
        self.worker = Worker(urls, args, self.q, parallel=n, args_whole=args_whole, clip_confirmed=clip_confirmed,
                             clean_on_cancel=s.get('clean_on_cancel', True),
                             format_overrides={} if playback else {u: f for u, f in self.format_overrides.items() if u in urls},
                             item_picks={u: set(ids) for u, ids in self.item_picks.items() if u in urls},
                             wait_live=not playback and bool(s.get('wait_live', True)), playback=playback,
                             suno_settings=s)
        if playback:
            self.status.set('Starting Suno playback…')
        self.worker.start()
        if not jobs:  # a new batch (retries are re-runs of this one): remember it until it finishes
            save_pending('list' if playback else 'batch', urls, self.format_overrides, self.item_picks)

    def _add_to_batch(self):
        """Download pressed while a batch runs (say, a live stream is recording): add the new links to it."""
        w = self.worker
        if w.playback:
            self.status.set('Finish or cancel Suno playback before adding downloads.')
            return
        urls = [u for u in dict.fromkeys(self._urls()) if u not in set(w.urls)]
        if not urls:
            self.status.set('Those links are already downloading — paste new ones to add them')
            return
        if w.cancel.is_set():
            messagebox.showinfo(APP_NAME, 'The current downloads are still cancelling. Try again in a moment.')
            return
        picks = {u: set(ids) for u, ids in self.item_picks.items() if u in urls}
        overrides = {u: f for u, f in self.format_overrides.items() if u in urls}
        if not w.add_jobs(urls, overrides, picks):
            self.after(500, self._start)  # the batch is just finishing: start these as a new one
            return
        note = ''
        try:
            if build_args(self._collect()) != w.args[:len(build_args(self._collect()))]:
                note = ' — they use the settings the running downloads started with'
        except ValueError:
            pass
        self._log(f'Added {len(urls)} link(s) to the downloads already running{note}')
        self.status.set(f'Added {len(urls)} link(s)')
        save_pending('batch', w.urls, self.format_overrides, self.item_picks)

    def _live_rows(self, iids):
        return [i for i in iids if self.tree.exists(i) and self.tree.set(i, 'status') == 'Recording live']

    def _stop_selected_live(self):
        self._cancel_rows(self._live_rows(self.tree.selection()))

    def _update_stop_button(self):
        live = self._busy() and self._live_rows(self.tree.selection())
        state = 'normal' if live else 'disabled'
        if str(self.btn_stop_live.cget('state')) != state:
            self.btn_stop_live.configure(state=state)

    def _ask_clip_many(self, what, clip):
        """True = clip every item, False = download them whole, None = cancel."""
        start, end = clip
        section = f'{fmt_time(start)} → {fmt_time(end) if end is not None else "the end"}'
        return messagebox.askyesnocancel(
            'Clip every item?',
            f'{what}, and a clip section is set ({section}).\n\n'
            f'Yes  —  clip every item to {section}\n'
            'No  —  download every item whole (ignore the clip this time)\n'
            'Cancel  —  stop and change the settings',
            icon='warning', default='no', parent=self)

    def _explain_bot_check(self):
        n, self._bot_hits = self._bot_hits, 0
        retry = bool(self.row_jobs)
        if self.cookies_browser.get() == 'firefox':
            messagebox.showwarning(
                'YouTube wants a sign-in', f'YouTube blocked {n} download(s) with its "confirm you\'re not a bot" '
                'check, even though Grabbit is already using Firefox\'s sign-in.\n\n'
                '• Open Firefox and make sure you are signed in to YouTube (visit youtube.com once)\n'
                '• Keep "Go easy on YouTube" on, and try fewer at a time\n'
                '• Then use Retry failed', parent=self)
            return
        answer = messagebox.askyesno(
            'YouTube wants a sign-in',
            f'YouTube blocked {n} download(s) with its "confirm you\'re not a bot" check.\n\n'
            'The fix is to let Grabbit use your YouTube sign-in from Firefox (Chrome and Edge lock their '
            'sign-ins away from other programs). You need Firefox installed and signed in to YouTube.\n\n'
            f'Switch "Cookies from browser" to Firefox{" and retry the blocked items now" if retry else ""}?',
            parent=self)
        if answer:
            self.cookies_browser.set('firefox')
            self.go_easy_youtube.set(True)
            self._save_settings()
            self._log('Switched "Cookies from browser" to firefox and turned on "Go easy on YouTube".')
            if retry:
                self._retry_failed()

    def _cancel(self):
        if self.worker and self.worker.is_alive():
            self.worker.cancel.set()
            self.status.set('Cancelling…')

    def _clear_list(self):
        if self._busy():
            return
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.row_paths.clear()
        self.row_urls.clear()
        self.row_jobs.clear()
        self.row_imgs.clear()
        self.btn_retry.configure(state='disabled')

    def _retry(self, iids):
        iids = [i for i in iids if i in self.row_jobs]
        if not iids or self._busy():
            return
        jobs = []
        for iid in iids:
            jobs.append(self.row_jobs.pop(iid))
            self.tree.set(iid, 'status', 'Queued')
            for col in ('progress', 'speed', 'eta'):
                self.tree.set(iid, col, '')
            self.tree.item(iid, tags=())
        self._start(jobs)

    def _forget_history(self):
        w = getattr(self, '_history_win', None)
        if w is not None and w.winfo_exists():
            w.deiconify()
            w.lift()
            w._load()
            return
        self._history_win = HistoryWindow(self)

    def _failed_rows(self):
        """Rows that failed (not ones you cancelled yourself)."""
        return [i for i in self.row_jobs if self.tree.exists(i) and self.tree.set(i, 'status') == 'Error']

    def _retry_failed(self):
        self._retry(self._failed_rows())

    def _cancel_rows(self, iids):
        if not self._busy():
            return
        keys = {v: k for k, v in self.rows.items()}
        for iid in iids:
            key = keys.get(iid)
            if key:
                self.worker.cancel_item(key)
                self.tree.set(iid, 'status', 'Cancelling…')

    def _remove_rows(self, iids):
        busy = self._busy()
        for iid in iids:
            st = self.tree.set(iid, 'status')
            if busy and st not in ('✔ Done', 'Error', 'Skipped', 'Cancelled'):
                continue  # don't remove items that are still being worked on
            self.tree.delete(iid)
            for d in (self.row_paths, self.row_urls, self.row_jobs, self.row_imgs):
                d.pop(iid, None)
            for k, v in list(self.rows.items()):
                if v == iid:
                    del self.rows[k]
        self.btn_retry.configure(state='normal' if self._failed_rows() and not busy else 'disabled')

    def _show_in_folder(self, path):
        if sys.platform.startswith('win'):
            subprocess.Popen(['explorer', '/select,', os.path.normpath(path)])
        else:
            open_path(os.path.dirname(path))

    def _copy(self, text):
        self._clip_last = text  # don't let the clipboard watcher re-add links copied from the list
        self.clipboard_clear()
        self.clipboard_append(text)

    def _row_menu(self, e):
        iid = self.tree.identify_row(e.y)
        if not iid:
            return
        sel = self.tree.selection()
        if iid not in sel:
            self.tree.selection_set(iid)
            sel = (iid,)
        p = self.palette
        m = tk.Menu(self, tearoff=0, background=p['surface'], foreground=p['fg'],
                    activebackground=p['accent'], activeforeground=p['on_accent'],
                    disabledforeground=p['disabled'], borderwidth=1, relief='flat')
        path = self.row_paths.get(iid)
        has_file = bool(path and os.path.exists(path))
        urls = [self.row_urls[i] for i in sel if self.row_urls.get(i)]
        failed = [i for i in sel if i in self.row_jobs]
        many = len(sel) > 1
        if has_file and not many and os.path.splitext(path)[1][1:].lower() in MEDIA_EXTS:
            m.add_command(label='Play in Grabbit', command=lambda: self._play_path(path))
        m.add_command(label='Open file', command=lambda: open_path(path),
                      state='normal' if has_file and not many else 'disabled')
        m.add_command(label='Show in folder', command=lambda: self._show_in_folder(path),
                      state='normal' if has_file and not many else 'disabled')
        m.add_separator()
        m.add_command(label='Open link in browser', command=lambda: __import__('webbrowser').open(urls[0]),
                      state='normal' if urls and not many else 'disabled')
        m.add_command(label='Copy links' if len(urls) > 1 else 'Copy link',
                      command=lambda: self._copy('\n'.join(urls)), state='normal' if urls else 'disabled')
        m.add_separator()
        m.add_command(label=f'Retry ({len(failed)})' if many else 'Retry', command=lambda: self._retry(failed),
                      state='normal' if failed and not self._busy() else 'disabled')
        active = [i for i in sel if self._busy() and (self.tree.set(i, 'status') in
                  ('Queued', 'Starting', 'Downloading', 'Downloaded', 'Recording live')
                  or self.tree.set(i, 'status').startswith(('Processing', 'Waiting')))]
        st = self.tree.set(iid, 'status')
        cancel_label = ('Stop recording and keep it' if st == 'Recording live' else
                        'Stop waiting' if st.startswith('Waiting') else 'Cancel download')
        m.add_command(label=f'Cancel download ({len(active)})' if many else cancel_label,
                      command=lambda: self._cancel_rows(active), state='normal' if active else 'disabled')
        m.add_command(label='Remove from list', command=lambda: self._remove_rows(sel))
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    def _play_path(self, path):
        entry = {'path': path, '_audio': os.path.splitext(path)[1][1:].lower() in AUDIO_EXTS}
        self.player.play(entry, [entry])

    def _open_row(self, _e):
        sel = self.tree.selection()
        if sel and sel[0] in self.row_paths:
            p = self.row_paths[sel[0]]
            if p and os.path.exists(p):
                self._show_in_folder(p)

    def _on_close(self):
        self._save_settings()
        busy = bool(self.worker and self.worker.is_alive())
        if busy:
            if self.state() == 'withdrawn':
                self._show_from_tray()
            if not messagebox.askyesno(APP_NAME, 'A download is running. Stop it and quit?\n\n'
                                       'The unfinished links will be back next time you open Grabbit.'):
                return
            self.worker.cancel.set()
        # links still in the box (and an interrupted batch) come back next time
        was = load_pending() or {}
        urls = self._urls() + (was.get('urls', []) if busy else [])
        save_pending('batch' if busy else 'list', urls, self.format_overrides, self.item_picks)
        self.player.stop()
        self.tray.stop()
        self.destroy()

    # ---------- tray and notifications ----------
    def _on_unmap(self, e):
        if e.widget is self and self.tray_on_minimize.get():
            self.after(50, self._maybe_hide_to_tray)

    def _maybe_hide_to_tray(self):
        if self.state() == 'iconic' and self.tray.ensure():
            self.withdraw()
            if not getattr(self, '_tray_tip_shown', False):
                self._tray_tip_shown = True
                self.tray.notify(APP_NAME, f'{APP_NAME} is still here — click the bunny in the tray to bring it back.')

    def _show_from_tray(self):
        self.deiconify()
        self.state('normal')
        self.lift()
        try:
            self.focus_force()
        except tk.TclError:
            pass

    def _away(self):
        """True when the user isn't looking at Grabbit (minimized, in the tray, or another app in front)."""
        try:
            return self.state() in ('iconic', 'withdrawn') or self.focus_displayed() is None
        except (tk.TclError, KeyError):
            return True

    def _notify_finished(self, ok):
        if ok is None or not self.notify_done.get():
            return
        if self.notify_sound.get():
            play_done_sound()
        if not self._away():
            return
        done = sum(1 for iid in self.rows.values() if self.tree.set(iid, 'status') == '✔ Done')
        failed = len(self._failed_rows())
        if failed:
            msg = f'{done} downloaded, {failed} failed — open {APP_NAME} to retry.'
        elif done:
            msg = f'{done} download{"s" if done != 1 else ""} finished.'
        else:
            msg = 'Nothing new to download.' if self._skipped else 'Finished.'
        if self._skipped:
            msg += f' {self._skipped} skipped.'
        self.tray.notify(f'{APP_NAME} — done', msg)

    def _link_at_cursor(self):
        urls = self._urls()
        if not urls:
            return None
        try:  # prefer the line the text cursor is on
            line = self.url_text.get('insert linestart', 'insert lineend').strip()
            if line in urls:
                return line
        except tk.TclError:
            pass
        return urls[0]

    def _open_formats(self):
        url = self._link_at_cursor()
        if not url:
            messagebox.showinfo(APP_NAME, 'Paste a link first (click on its line to pick it), then click Formats.',
                                parent=self)
            return
        FormatsWindow(self, url)

    def _show_overrides(self):
        have = set(self._urls())
        n = len([u for u in self.format_overrides if u in have])
        k = len([u for u in self.item_picks if u in have])
        parts = ([f'Exact quality for {n} link{"s" if n != 1 else ""}'] if n else []) + (
            [f'Picked items in {k} playlist{"s" if k != 1 else ""}'] if k else [])
        self.lbl_overrides.configure(text='  ·  '.join(parts) + '  ✕' if parts else '')

    def _clear_overrides(self):
        if (self.format_overrides or self.item_picks) and messagebox.askyesno(
                APP_NAME, 'Go back to automatic quality, and to every item in each playlist?', parent=self):
            self.format_overrides.clear()
            self.item_picks.clear()
            self._show_overrides()

    def _open_picker(self, url=None):
        url = url or self._link_at_cursor()
        if not url:
            messagebox.showinfo(APP_NAME, 'Paste a playlist, album or channel link first (click on its line to '
                                'pick it), then click Pick items.', parent=self)
            return
        PlaylistPicker(self, url)

    def _maybe_pick(self, urls):
        """New links were added: open the picker for the ones that are clearly playlists (a few at most)."""
        if not self.pick_playlist_items.get():
            return
        lists = [u for u in urls if looks_like_playlist(u) and u not in self.item_picks]
        for u in lists[:3]:
            PlaylistPicker(self, u)
        if len(lists) > 3:
            self._log(f'{len(lists) - 3} more playlist link(s) added — use "Pick items…" to choose from them')

    def _open_preview(self):
        urls = self._urls()
        if not urls:
            messagebox.showinfo(APP_NAME, 'Paste a link first, then click Preview.', parent=self)
            return
        url = urls[0]
        try:  # prefer the line the text cursor is on
            line = self.url_text.get('insert linestart', 'insert lineend').strip()
            if line in urls:
                url = line
        except tk.TclError:
            pass
        if not shutil.which('ffmpeg'):
            messagebox.showerror(APP_NAME, 'Previews need FFmpeg, which was not found next to the app.', parent=self)
            return
        PreviewWindow(self, url)

    def _restore_pending(self):
        """Put back links from last time: ones left in the box, or a batch that never finished."""
        data = load_pending()
        if not data:
            return
        save_pending('list', [])
        urls = [u for u in data.get('urls', []) if isinstance(u, str) and u.strip()]
        if not urls:
            return
        self.format_overrides.update({u: f for u, f in (data.get('format_overrides') or {}).items() if u in urls})
        self.item_picks.update({u: set(ids) for u, ids in (data.get('item_picks') or {}).items() if u in urls})
        n = self._add_urls(urls, 'last time')
        self._show_overrides()
        if data.get('kind') == 'batch' and n:
            self.status.set(f'{n} unfinished link(s) from last time are back in the list')
            if messagebox.askyesno(APP_NAME, f'Grabbit closed before it finished downloading {n} link'
                                   f'{"s" if n != 1 else ""} last time.\n\nPick up where it left off now? '
                                   'Things that already finished are skipped.\n\n(Choose No to just keep them in '
                                   'the list.)', parent=self):
                self._start()

    def _open_convert(self, files=()):
        w = getattr(self, '_convert_win', None)
        if w is not None and w.winfo_exists():
            w.add_files(files)
            w.deiconify()
            w.lift()
            return
        self._convert_win = ConvertWindow(self, files)

    def _make_option_vars(self):
        """The download options shown in the Options box beside Format."""
        self.embed_thumb = tk.BooleanVar()
        self.metadata = tk.BooleanVar()
        self.chapters = tk.BooleanVar()
        self.sponsorblock = tk.BooleanVar()
        self.skip_existing = tk.BooleanVar()
        self.playlist = tk.StringVar()
        self.cookies_browser = tk.StringVar()
        self.rate_limit = tk.StringVar()
        self.parallel = tk.IntVar()
        self.only_new = tk.BooleanVar()
        self.live_from_start = tk.BooleanVar()
        self.wait_live = tk.BooleanVar()
        self.clean_on_cancel = tk.BooleanVar()
        self.go_easy_youtube = tk.BooleanVar()
        self.pick_playlist_items = tk.BooleanVar()
        self.notify_done = tk.BooleanVar()
        self.notify_sound = tk.BooleanVar()
        self.tray_on_minimize = tk.BooleanVar()

    def _open_library(self):
        w = getattr(self, '_library_win', None)
        if w is not None and w.winfo_exists():
            w.reload()
            w.deiconify()
            w.lift()
            return
        self._library_win = LibraryWindow(self)

    def _open_search(self):
        q, site = self.search_query.get().strip(), self.search_site.get()
        w = self._search_win
        if w is not None and w.winfo_exists():
            w.deiconify()
            w.lift()
            if q:
                w.query.set(q)
                w.site.set(site)
                w.search()
            return
        self._search_win = SearchWindow(self, q, site)

    # ---------- adding links: clipboard watching and drag-and-drop ----------
    def _add_urls(self, urls, source):
        have = set(self._urls())
        new = [u for u in urls if u not in have]
        if not new:
            return 0
        cur = self.url_text.get('1.0', 'end').strip()
        self.url_text.insert('end', ('\n' if cur else '') + '\n'.join(new))
        self.url_text.see('end')
        what = f'{len(new)} link' + ('s' if len(new) != 1 else '')
        self.status.set(f'Added {what} from {source}')
        self._log(f'Added {what} from {source}: ' + ', '.join(new[:3]) + (' …' if len(new) > 3 else ''))
        if source not in ('the playlist picker', 'last time'):
            self._maybe_pick(new)
        return len(new)

    def _read_clipboard(self):
        try:
            return self.clipboard_get()
        except tk.TclError:
            return None

    def _on_watch_toggle(self):
        # don't grab whatever was already on the clipboard when the box is ticked
        self._clip_last = self._read_clipboard()
        if self.watch_clipboard.get():
            self.status.set('Watching the clipboard — copy a link and it will appear here')

    def _poll_clipboard(self):
        try:
            if self.watch_clipboard.get():
                text = self._read_clipboard()
                if text is not None and text != self._clip_last:
                    self._clip_last = text
                    if len(text) < 200_000:
                        urls = [u for u in find_urls(text) if is_supported_url(u)]
                        if urls:
                            self._add_urls(urls, 'the clipboard')
        finally:
            self.after(700, self._poll_clipboard)

    def _enable_drag_and_drop(self):
        """Accept links, .url shortcuts and .txt lists dropped on the window (needs tkdnd)."""
        try:
            from tkinterdnd2 import TkinterDnD
            TkinterDnD._require(self)
        except Exception:
            return False
        cmd = self.register(self._on_drop)
        ok = False
        for w in (self.url_text, self.tree, self.log):
            try:
                self.tk.call('tkdnd::drop_target', 'register', w._w, ('DND_Text', 'DND_Files'))
                self.tk.call('bind', w._w, '<<Drop>>', cmd + ' %D')
                ok = True
            except tk.TclError:
                pass
        if ok:
            self._url_section.configure(
                text='Paste or drag links here, one per line.')
        return ok

    def _on_drop(self, data):
        try:
            items = list(self.tk.splitlist(data))
        except tk.TclError:
            items = []
        media = [i for i in items if os.path.isfile(i) and os.path.splitext(i)[1].lstrip('.').lower() in MEDIA_EXTS]
        if media:  # audio/video files from this computer: offer to convert them
            self._open_convert(media)
            if len(media) == len(items):
                return 'copy'
            data = ' '.join('{%s}' % i for i in items if i not in media)
        urls = urls_from_drop(data, self.tk.splitlist)
        if urls:
            if not self._add_urls(urls, 'drag and drop'):
                self.status.set('Those links are already in the list')
        else:
            self.status.set('No links found in what was dropped')
        return 'copy'

    # ---------- updates ----------
    def _check_updates(self, quiet=True):
        if not FROZEN or not BUILD:
            if not quiet:
                messagebox.showinfo(APP_NAME, 'Automatic updates work in the downloaded .exe version.\n'
                                              'You are running the app from source.', parent=self)
            return
        if not quiet:
            self.status.set('Checking for updates…')

        def work():
            try:
                info = fetch_latest_release()
            except Exception as e:
                info = e
            self.q.put(('update_check', {'info': info, 'quiet': quiet}))
        threading.Thread(target=work, daemon=True).start()

    def _on_update_check(self, info, quiet):
        if isinstance(info, Exception):
            if not quiet:
                self.status.set('Ready')
                messagebox.showerror(APP_NAME, f'Could not check for updates:\n{info}', parent=self)
            return
        if info and info['build'] > BUILD:
            self._show_update_banner(info)
        elif not quiet:
            self.status.set('Ready')
            messagebox.showinfo(APP_NAME, f'You have the latest version (build {BUILD}, yt-dlp {YTDLP_VERSION}).',
                                parent=self)

    def _show_update_banner(self, info):
        self._banner_info = info
        p = self.palette
        b = self.banner
        for w in b.winfo_children():
            w.destroy()
        b.configure(bg=p['accent'])
        text = f"A new version is available — build {info['build']}"
        if info.get('ytdlp') and info['ytdlp'] != YTDLP_VERSION:
            text += f"  (yt-dlp {YTDLP_VERSION} → {info['ytdlp']})"
        tk.Label(b, text=text, bg=p['accent'], fg=p['on_accent'],
                 font=('Segoe UI', 10, 'bold')).pack(side='left', padx=10, pady=6)
        mk = dict(bg=p['on_accent'], fg=p['accent_text'], activebackground=p['bg'], activeforeground=p['fg'],
                  relief='flat', borderwidth=0, padx=10, pady=2, font=('Segoe UI', 9, 'bold'), cursor='hand2')
        tk.Button(b, text='Later', command=b.pack_forget, **mk).pack(side='right', padx=(4, 8))
        if info.get('page'):
            tk.Button(b, text="What's new", command=lambda: __import__('webbrowser').open(info['page']),
                      **mk).pack(side='right', padx=4)
        tk.Button(b, text='Update now', command=lambda: self._install_update(info), **mk).pack(side='right', padx=4)
        b.pack(fill='x', before=self._first_section, pady=(0, 8))
        self.after_idle(self._relayout)

    def _install_update(self, info):
        if self._busy():
            messagebox.showinfo(APP_NAME, 'Let the current downloads finish (or cancel them) before updating.',
                                parent=self)
            return
        try:
            probe = os.path.join(HERE, '.write_test')
            with open(probe, 'w'):
                pass
            os.remove(probe)
        except OSError:
            if messagebox.askyesno(APP_NAME, "The app's folder can't be written to, so it can't update itself.\n\n"
                                   'Open the download page instead?', parent=self) and info.get('page'):
                __import__('webbrowser').open(info['page'])
            return
        size = human_bytes(info.get('size')) or 'about 200 MB'
        if not messagebox.askyesno(APP_NAME, f"Download build {info['build']} ({size}) and restart the app?",
                                   parent=self):
            return
        import tempfile
        workdir = os.path.join(tempfile.gettempdir(), 'ytdlp_gui_update')
        self._updating = True
        self.btn_go.configure(state='disabled')
        self.banner.pack_forget()
        self.status.set('Downloading update…')

        def work():
            try:
                new = download_update(info, workdir,
                                      progress=lambda d, t: self.q.put(('update_progress', (d, t))))
                self.q.put(('update_ready', {'new': new, 'workdir': workdir}))
            except Exception as e:
                self.q.put(('update_failed', str(e)))
        threading.Thread(target=work, daemon=True).start()

    def _finish_update(self, new, workdir):
        pids = [os.getpid()]
        meipass = getattr(sys, '_MEIPASS', None)
        if meipass and os.path.normcase(meipass) != os.path.normcase(HERE):
            pids.append(os.getppid())  # one-file .exe: the launcher process holds the .exe open too
        bat = write_updater_script(new, HERE, os.path.basename(sys.executable), pids, workdir)
        try:
            env = {k: v for k, v in os.environ.items() if not k.startswith(('_PYI_', '_MEIPASS'))}
            env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
            subprocess.Popen(['cmd', '/c', bat], close_fds=True, env=env,
                             creationflags=0x08000000 | 0x00000200)  # no window, own process group
        except Exception as e:
            self._updating = False
            self.btn_go.configure(state='normal')
            messagebox.showerror(APP_NAME, f'Could not start the updater:\n{e}', parent=self)
            return
        self._save_settings()
        self.player.stop()
        self.tray.stop()  # a tray icon left running would keep Grabbit open, and the update could not finish
        self.destroy()

    # ---------- queue pump ----------
    def _row(self, key, title=None):
        iid = self.rows.get(key)
        if iid is None:
            iid = self.tree.insert('', 'end', values=(title or key, '', '', '', '', 'Starting'),
                                   image=self._thumb_blank or '')
            self.rows[key] = iid
            self.tree.see(iid)
        elif title:
            self.tree.set(iid, 'title', title)
        return iid

    def _log(self, msg):
        tag = 'err' if msg.startswith('ERROR') else 'warn' if msg.startswith('WARNING') else None
        self.log.configure(state='normal')
        self.log.insert('end', msg + '\n', tag)
        self.log.see('end')
        self.log.configure(state='disabled')

    def _poll(self):
        try:
            for _ in range(300):
                kind, data = self.q.get_nowait()
                if kind == 'log':
                    self._log(data)
                elif kind == 'row_thumb':
                    self._set_row_thumb(*data)
                elif kind == 'queued':
                    iid = self._row(data['key'], data['title'])
                    self.tree.item(iid, tags=('queued',))
                    self.tree.set(iid, 'progress', '')
                    self._want_thumb(iid, data.get('thumb'), data.get('url'))
                    self.tree.set(iid, 'status', 'Queued')
                    if data.get('url'):
                        self.row_urls.setdefault(iid, data['url'])
                elif kind == 'item_failed':
                    iid = self._row(data['key'], data['title'])
                    self.tree.set(iid, 'status', 'Error')
                    self.tree.set(iid, 'speed', '')
                    self.tree.set(iid, 'eta', '')
                    self.tree.item(iid, tags=('err',))
                    self.row_jobs[iid] = data['job']
                    if data.get('url'):
                        self.row_urls.setdefault(iid, data['url'])
                elif kind == 'overall':
                    self._overall_total = data['total']
                    if data['total'] > 1 or data['done']:
                        self.progress['value'] = data['done'] / max(1, data['total']) * 100
                        self.status.set(f"Downloading… {data['done']} of {data['total']} done")
                elif kind == 'waiting':
                    old, key = data['old'], data['key']
                    if key != old and old in self.rows and key not in self.rows:
                        self.rows[key] = self.rows.pop(old)
                    iid = self._row(key, data['title'])
                    if data.get('url'):
                        self.row_urls.setdefault(iid, data['url'])
                    starts = data.get('starts_in')
                    self.tree.set(iid, 'progress', 'Waiting')
                    self.tree.set(iid, 'size', '')
                    self.tree.set(iid, 'speed', '')
                    self.tree.set(iid, 'eta', _clock(starts) if starts and starts > 0 else '')
                    if self.tree.set(iid, 'status') != 'Cancelling…':
                        self.tree.set(iid, 'status', f'Waiting – starts in {_clock(starts)}' if starts and starts > 0
                                      else f'Waiting – checking again in {_clock(data["check_in"])}')
                elif kind == 'live_now':
                    old, key = data['old'], data['key']
                    if key != old and old in self.rows and key not in self.rows:
                        self.rows[key] = self.rows.pop(old)
                    iid = self._row(key, data.get('title'))
                    self.tree.set(iid, 'progress', '')
                    self.tree.set(iid, 'eta', '')
                    self.tree.set(iid, 'status', 'Starting')
                elif kind == 'live_stopping':
                    iid = self.rows.get(data['key'])
                    if iid:
                        self.tree.set(iid, 'status', 'Stopping – keeping the recording')
                elif kind == 'progress' and data.get('live') and data['status'] == 'downloading':
                    iid = self._row(data['key'], data['title'])
                    self._want_thumb(iid, data.get('thumb'), data.get('url'))
                    if data.get('url'):
                        self.row_urls[iid] = data['url']
                    self.tree.set(iid, 'progress', f'● LIVE {_clock(data.get("elapsed"))}')
                    self.tree.set(iid, 'size', data['size'])
                    self.tree.set(iid, 'speed', data['speed'])
                    self.tree.set(iid, 'eta', '')
                    self.tree.set(iid, 'status', 'Stopping – keeping the recording' if data.get('stopping')
                                  else 'Recording live')
                elif kind == 'progress':
                    iid = self._row(data['key'], data['title'])
                    self._want_thumb(iid, data.get('thumb'), data.get('url'))
                    if data.get('url'):
                        self.row_urls[iid] = data['url']
                    st = data['status']
                    if st == 'downloading':
                        self.tree.item(iid, tags=())
                        pct = data['pct']
                        if pct is None and data['fragment'][1]:
                            fi, fc = data['fragment']
                            pct = (fi or 0) / fc * 100
                        self.tree.set(iid, 'progress', f'{pct:.1f}%' if pct is not None else '…')
                        self.tree.set(iid, 'size', data['size'])
                        self.tree.set(iid, 'speed', data['speed'])
                        self.tree.set(iid, 'eta', data['eta'])
                        self.tree.set(iid, 'status', 'Downloading')
                        if pct is not None and self._overall_total <= 1:
                            self.progress['value'] = pct
                    elif st == 'finished':
                        # keep the speed showing: the audio part often follows the video part straight away
                        self.tree.set(iid, 'progress', '100%')
                        if data['size']:
                            self.tree.set(iid, 'size', data['size'])
                        self.tree.set(iid, 'eta', '')
                        self.tree.set(iid, 'status', 'Downloaded')
                    elif st == 'error':
                        self.tree.set(iid, 'status', 'Error')
                        self.tree.item(iid, tags=('err',))
                elif kind == 'pp':
                    iid = self._row(data['key'], data['title'])
                    name = (data['pp'] or '').replace('FFmpeg', '').replace('PP', '') or 'Processing'
                    if data['pp'] != 'MoveFiles':
                        self.tree.set(iid, 'status', f'Processing ({name})')
                        self.tree.item(iid, tags=('processing',))
                    self.tree.set(iid, 'speed', '')
                    self.tree.set(iid, 'eta', '')
                elif kind == 'skipped':
                    iid = self.rows.get(data['key']) if data.get('key') else None
                    if iid is None:
                        iid = self._row(data.get('key') or f"skip-{len(self.rows)}", data['title'])
                    self.tree.set(iid, 'status', 'Skipped – in history')
                    self.tree.set(iid, 'progress', '')
                    self.tree.item(iid, tags=('skip',))
                    self._skipped += 1
                elif kind == 'done_item' and data.get('skipped'):
                    iid = self._row(data['key'], data.get('title'))
                    self.tree.set(iid, 'status', 'Skipped – file exists')
                    self.tree.set(iid, 'progress', '')
                    self.tree.item(iid, tags=('skip',))
                    self.row_paths[iid] = data['path']
                    self.row_jobs.pop(iid, None)
                    self._skipped += 1
                elif kind == 'done_item':
                    if data.get('path'):
                        library_add({'t': int(time.time()), 'title': data.get('title') or
                                     os.path.splitext(os.path.basename(data['path']))[0], 'url': data.get('url'),
                                     'path': os.path.abspath(data['path']), 'site': data.get('site') or '',
                                     'archive': data.get('archive')})
                        w = getattr(self, '_library_win', None)
                        if w is not None and w.winfo_exists():
                            w.reload()
                    iid = self._row(data['key'])
                    self.tree.set(iid, 'status', '✔ Done')
                    self.tree.set(iid, 'progress', '100%')
                    self.tree.set(iid, 'speed', '')
                    self.tree.set(iid, 'eta', '')
                    self.tree.item(iid, tags=('done',))
                    self.row_paths[iid] = data['path']
                    self.row_jobs.pop(iid, None)
                    if data.get('url'):
                        self.row_urls[iid] = data['url']
                elif kind == 'update_check':
                    self._on_update_check(data['info'], data['quiet'])
                elif kind == 'update_progress':
                    d, t = data
                    if t:
                        self.progress['value'] = d / t * 100
                    self.status.set(f'Downloading update… {human_bytes(d)}' + (f' of {human_bytes(t)}' if t else ''))
                elif kind == 'update_ready':
                    self.status.set('Installing update — the app will restart…')
                    self._finish_update(data['new'], data['workdir'])
                    return
                elif kind == 'update_failed':
                    self._updating = False
                    self.btn_go.configure(state='normal')
                    self.progress['value'] = 0
                    self.status.set('Update failed')
                    messagebox.showerror(APP_NAME, f'The update could not be downloaded:\n{data}', parent=self)
                elif kind == 'ask_clip':
                    try:
                        clip = clip_range(self._collect()) or (0, None)
                    except SettingsError:
                        clip = (0, None)
                    choice = self._ask_clip_many(f'"{data["title"]}" has {data["n"]} items', clip)
                    data['box']['answer'] = 'clip' if choice else 'whole' if choice is False else 'cancel'
                    data['event'].set()
                elif kind == 'item_dup':
                    iid = self.rows.get(data['key'])
                    if iid and self.tree.set(iid, 'status') == 'Queued':
                        self.tree.set(iid, 'status', 'In batch already')
                elif kind == 'item_cancelled':
                    iid = self.rows.get(data['key']) if data.get('key') else None
                    if iid:
                        self.tree.set(iid, 'status', 'Cancelled')
                        for col in ('speed', 'eta'):
                            self.tree.set(iid, col, '')
                        self.tree.item(iid, tags=('skip',))
                        self.row_jobs[iid] = data['job']  # can be brought back with Retry
                elif kind == 'bot_check':
                    self._bot_hits += 1
                elif kind == 'urls_done':
                    if self.clear_done.get() and data['done']:
                        n = self._remove_urls(data['done'])
                        if n:
                            self._log(f'Cleared {n} finished link(s) from the list'
                                      + (f"; {len(data['failed'])} with failures kept" if data['failed'] else ''))
                elif kind == 'tray':
                    if data == 'show':
                        self._show_from_tray()
                    elif data == 'quit':
                        self._on_close()
                elif kind == 'finished':
                    save_pending('list', [])  # the batch ran to the end (or was cancelled on purpose)
                    self.btn_go.configure(state='normal')
                    self.btn_cancel.configure(state='disabled')
                    self.btn_retry.configure(state='normal' if self._failed_rows() else 'disabled')
                    secs = int(time.time() - getattr(self, '_started', time.time()))
                    if data is None:
                        self.status.set('Cancelled')
                    elif data:
                        self.status.set(f'Finished in {human_eta(secs)}'
                                        + (f' — {self._skipped} skipped (see log)' if self._skipped else ''))
                        self.progress['value'] = 100
                    elif self._failed_rows():
                        self.status.set(f'Finished — {len(self._failed_rows())} failed (right-click or Retry failed)')
                    else:
                        self.status.set('Finished with errors — see log')
                    if self._bot_hits and data is not None:
                        self.after(300, self._explain_bot_check)
                    self.after(200, lambda ok=data: self._notify_finished(ok))
                    if self._skipped:
                        self._log(f'{self._skipped} item(s) were skipped because you already have them '
                                  '(file in the folder, or in your download history).')
                    for key, iid in self.rows.items():
                        if self.tree.set(iid, 'status') not in ('✔ Done', 'Error') and \
                                not self.tree.set(iid, 'status').startswith('Skipped'):
                            if data is None:
                                self.tree.set(iid, 'status', 'Cancelled')
                            elif self.tree.set(iid, 'status') == 'Queued':
                                self.tree.set(iid, 'status', 'Skipped')
                            elif self.tree.set(iid, 'status') == 'Downloaded':
                                self.tree.set(iid, 'status', '✔ Done')
                                self.tree.item(iid, tags=('done',))
        except queue.Empty:
            pass
        self._update_stop_button()
        self.bars.schedule()  # redraw the progress bars that changed (cheap: only visible rows, only if changed)
        try:  # parts of the window can appear/disappear (update banner, options): keep the fit right
            need = self._root_frame.winfo_reqheight()
            if need != getattr(self, '_last_need', None):
                self._last_need = need
                self._relayout()
        except tk.TclError:
            pass
        self.after(100, self._poll)


def remove_old_name_copy():
    """Delete the leftover 'yt-dlp GUI.exe' next to Grabbit.exe (it only existed to hand old installs over)."""
    if not FROZEN or os.path.basename(sys.executable).lower() != EXE_NAME.lower():
        return False
    old = os.path.join(HERE, LEGACY_EXE)
    try:
        if os.path.isfile(old):
            os.remove(old)
            return True
    except OSError:
        pass  # still running (it is handing over right now) — try again next time
    return False


def _hand_over_to_new_name():
    """Started as the old 'yt-dlp GUI.exe' (old shortcuts, old updaters)? Open Grabbit.exe instead."""
    if not FROZEN or os.path.basename(sys.executable).lower() != LEGACY_EXE.lower():
        return False
    target = os.path.join(HERE, EXE_NAME)
    if not os.path.exists(target):
        return False
    env = {k: v for k, v in os.environ.items() if not k.startswith(('_PYI_', '_MEIPASS'))}
    env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    try:
        subprocess.Popen([target], cwd=HERE, env=env, close_fds=True, creationflags=0x00000200)
        return True
    except Exception:
        return False


if __name__ == '__main__':
    if _hand_over_to_new_name():
        sys.exit(0)
    if sys.platform.startswith('win'):
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            # own taskbar identity, so Windows shows Grabbit's icon rather than Python's
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('Hawnji.Grabbit')
        except Exception:
            pass
    app = App()
    try:
        app.mainloop()
    finally:
        try:
            app.tray.stop()
        except Exception:
            pass
    # leave right away: nothing (a tray icon, a stuck download thread) may keep the process — and the .exe — alive
    os._exit(0)
