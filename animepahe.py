#!/usr/bin/env python3
"""Download anime episodes from animepahe using its direct download links."""
import argparse
import itertools
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from pathlib import Path
from urllib.parse import quote

from curl_cffi import requests
from yt_dlp import YoutubeDL
from yt_dlp.cookies import extract_cookies_from_browser
from yt_dlp.networking.impersonate import ImpersonateTarget

HOST = 'https://animepahe.pw'
COOKIE_DOMAINS = ('animepahe', 'kwik', 'pahe.win')
CONFIG = Path(__file__).resolve().parent / 'config.json'

log = logging.getLogger('animepahe')


class Fatal(Exception):
    """Stops the whole run."""


# ---------- pure helpers (covered by test_animepahe.py) ----------

def parse_browser(spec):
    """Split a yt-dlp style BROWSER[+KEYRING][:PROFILE] spec."""
    m = re.fullmatch(r'(?P<name>[^+:]+)(?:\+(?P<keyring>[^:]+))?(?::(?P<profile>.+))?', spec.strip())
    if not m:
        raise Fatal(f'bad "browser" in config.json: {spec!r}')
    profile = m['profile'] and os.path.expanduser(m['profile'])
    return m['name'].lower(), profile, m['keyring'] and m['keyring'].upper()


def parse_links(play_html):
    """Direct download links on a play page, as dicts with url, fansub, resolution, audio."""
    links = []
    for url, body in re.findall(r'<a href="(https://pahe\.win/\w+)"[^>]*>(.*?)</a>', play_html, re.S):
        res = re.search(r'(\d+)p', body)
        audio = re.search(r'text-capitalize">\s*(\w+)\s*<', body)
        text = unescape(re.sub(r'<[^>]+>', ' ', body))
        links.append({
            'url': url,
            'fansub': text.split('·')[0].strip(),
            'resolution': int(res[1]) if res else 0,
            'audio': audio[1].lower() if audio else 'jpn',
        })
    return links


def parse_streams(play_html):
    """Stream buttons on a play page (non-AV1), in the same shape as parse_links."""
    streams = []
    for tag in re.findall(r'<button[^>]*data-src="https://kwik\.\w+/e/[^>]*>', play_html):
        attr = dict(re.findall(r'data-([\w-]+)="([^"]*)"', tag))
        if attr.get('av1') == '1':
            continue
        streams.append({
            'url': attr['src'],
            'fansub': attr.get('fansub', ''),
            'resolution': int(attr['resolution']) if attr.get('resolution', '').isdigit() else 0,
            'audio': attr.get('audio', 'jpn').lower(),
        })
    return streams


def unpack_packer(html):
    """Decode Dean Edwards' p.a.c.k.e.r. JS by word substitution, without running it."""
    m = re.search(r"\}\('(.*)',(\d+),(\d+),'(.*?)'\.split\('\|'\)", html, re.S)
    if not m:
        raise ValueError('page has no packed script')
    payload, base, count, words = m[1], int(m[2]), int(m[3]), m[4].split('|')
    digits = '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'

    def encode(n):
        return (encode(n // base) if n >= base else '') + digits[n % base]
    table = {encode(i): words[i] or encode(i) for i in range(count)}
    return re.sub(r'\b\w+\b', lambda w: table.get(w[0], w[0]), payload)


def original_audio(links):
    """Audio to use when none was asked for: jpn if offered, else the first non-English audio (e.g. chi
    for Chinese shows), else None. English is a dub, so it is only used when asked for."""
    audios = [l['audio'] for l in links]
    if 'jpn' in audios:
        return 'jpn'
    return next((a for a in audios if a != 'eng'), None)


def pick_link(links, audio, max_resolution=None):
    """Highest resolution not above max_resolution in the wanted audio. Ties keep page order (first fansub)."""
    ok = [l for l in links if l['audio'] == audio and (max_resolution is None or l['resolution'] <= max_resolution)]
    return max(ok, key=lambda l: l['resolution'], default=None)


def decode_kwik(html):
    """Decode the obfuscated script on a kwik /f/ page into (form action, _token)."""
    m = re.search(r'\}\("(\w+)",\d+,"(\w+)",(\d+),(\d+),\d+\)\)', html)
    if not m:
        raise ValueError('kwik page has no encoded form')
    h, alphabet, offset, base = m[1], m[2], int(m[3]), int(m[4])
    chars = [chr(int(''.join(str(alphabet.index(c)) for c in part), base) - offset)
             for part in h.split(alphabet[base])[:-1]]
    form = ''.join(chars).encode('latin1').decode('utf8')
    action = re.search(r'action="([^"]+)"', form)
    token = re.search(r'name="_token" value="([^"]+)"', form)
    if not (action and token):
        raise ValueError('decoded kwik form has no action or _token')
    return action[1], token[1]


def parse_episodes(spec, available):
    """Pick episode numbers from `available` using "1,3-5,*" syntax. Returns (picked, unknown)."""
    have = sorted(set(available))
    picked, unknown = set(), []
    for part in filter(None, (p.strip() for p in spec.split(','))):
        if part == '*':
            picked.update(have)
        elif '-' in part:
            lo, hi = (float(x) for x in part.split('-', 1))
            picked.update(e for e in have if lo <= e <= hi)
        elif float(part) in have:
            picked.add(float(part))
        else:
            unknown.append(part)
    return sorted(picked), unknown


def episode_label(num, width):
    """Zero-padded episode number: 1 -> "01", 12.5 -> "12.5"."""
    whole, _, frac = f'{num:g}'.partition('.')
    return whole.zfill(width) + (f'.{frac}' if frac else '')


def folder_name(title):
    """Title as a folder name that also works on NTFS/exFAT drives: whitespace and \\/:*?"<>| become _,
    and trailing dots (which Windows filesystems reject) are dropped."""
    return re.sub(r'[\s\\/:*?"<>|]', '_', title).rstrip('.')


def is_challenge(r):
    return r.status_code in (403, 503) and (
        r.headers.get('cf-mitigated') == 'challenge' or 'Just a moment' in r.text)


# ---------- network ----------

class _YtdlpLogger:
    """Routes yt-dlp output into our log. yt-dlp warns once per undecryptable cookie (hundreds), and
    reports retries it recovers from as errors, so warnings go to debug and errors to warning. Real
    failures are logged by the caller."""

    def __init__(self, stage):
        self.stage = stage

    def debug(self, msg, *_, **__):
        log.debug('stage=%s %s', self.stage, msg)
    info = warning = debug

    def error(self, msg, *_, **__):
        log.warning('stage=%s %s', self.stage, msg)


class Client:
    """HTTP with browser cookies. One curl session per thread, since curl handles are not thread safe."""

    def __init__(self, ua, browser, request_interval=0.0):
        self.ua, self.browser = ua, browser
        # Minimum gap between page requests across all threads. Bursts of page requests get an IP
        # rate limited (and flagged) by animepahe. MP4 and stream transfers are not paced.
        self.request_interval, self.pace_lock, self.next_slot = request_interval, threading.Lock(), 0.0
        self.local = threading.local()
        self.lock = threading.Lock()
        # ponytail: one stream download at a time globally, the stream CDN answers 429 to concurrency.
        self.stream_lock = threading.Lock()
        self.gen = 0
        self.dead = False
        self.load_cookies()

    def load_cookies(self, level=logging.INFO):
        name, profile, keyring = parse_browser(self.browser)
        log.log(level, 'stage=cookies target=%s', self.browser)
        try:
            jar = extract_cookies_from_browser(name, profile, logger=_YtdlpLogger('cookies'), keyring=keyring)
        except Exception as e:
            raise Fatal(f'stage=cookies browser={self.browser} error={e}') from e
        self.cookies = [(c.domain, c.name, c.value) for c in jar if any(d in c.domain for d in COOKIE_DOMAINS)]
        log.log(level, 'stage=cookies status=loaded count=%d', len(self.cookies))
        if not any(n == 'cf_clearance' and 'animepahe' in d for d, n, _ in self.cookies):
            # yt-dlp skips cookies it cannot decrypt (e.g. keyring unavailable) without failing.
            log.warning('stage=cookies status=no_cf_clearance target=%s hint="open %s in that browser, '
                        'or check its keyring with -d"', self.browser, HOST)

    def _session(self):
        if getattr(self.local, 'gen', None) != self.gen:
            s = requests.Session(impersonate='chrome', headers={'User-Agent': self.ua})
            for domain, name, value in self.cookies:
                s.cookies.set(name, value, domain=domain)
            self.local.session, self.local.gen = s, self.gen
        return self.local.session

    # ponytail: fixed backoff, about 2 min in total. Cloudflare's 429 here sends no Retry-After.
    RATE_LIMIT_WAITS = (5, 15, 30, 60)

    def request(self, method, url, stage, **kw):
        for attempt in (1, 2):
            gen = self.gen
            r = self._rate_limited(method, url, stage, **kw)
            if not is_challenge(r):
                if r.status_code >= 400:
                    raise RuntimeError(f'stage={stage} target={url} api_status={r.status_code}')
                return r
            if attempt == 2:
                raise Fatal(f'stage={stage} target={url} status=still_blocked_by_cloudflare')
            self._solve(url, gen)

    def _rate_limited(self, method, url, stage, **kw):
        """Send a request, waiting and retrying while the server answers 429 Too Many Requests."""
        for wait in (*self.RATE_LIMIT_WAITS, None):
            self._pace()
            log.info('stage=%s method=%s target=%s', stage, method, url)
            r = self._session().request(method, url, **kw)
            if r.status_code != 429 or wait is None:
                return r
            retry_after = r.headers.get('retry-after', '')
            wait = int(retry_after) if retry_after.isdigit() else wait
            log.warning('stage=%s target=%s api_status=429 status=rate_limited retry_in=%ds', stage, url, wait)
            time.sleep(wait)

    def _pace(self):
        """Wait for this thread's turn: each page request reserves the next free slot, request_interval apart."""
        with self.pace_lock:
            now = time.monotonic()
            slot = max(now, self.next_slot)
            self.next_slot = slot + self.request_interval
        if slot > now:
            time.sleep(slot - now)

    def _solve(self, url, gen):
        """Ask the user to pass the Cloudflare check in their browser, then reload cookies once for all threads."""
        with self.lock:
            if self.dead:
                raise Fatal('stage=cloudflare status=aborted')
            if self.gen != gen:
                return  # another thread already refreshed cookies
            if not sys.stdin.isatty():
                self.dead = True
                raise Fatal(f'stage=cloudflare target={url} status=blocked, open it in your browser and re-run')
            msg = (f'\nCloudflare blocked: {url}\n'
                   f'Open that link in your browser ({self.browser}) until the page loads, then press Enter.\n'
                   f'(The browser can take about 30 s to save the new cookie, the script waits for it.)\n'
                   f'If this keeps happening, set "ua" in {CONFIG} to that browser\'s user agent.')
            print(f'\033[1;33m{msg}\033[0m' if use_color(sys.stderr) else msg, file=sys.stderr)
            try:
                input()
            except EOFError:
                self.dead = True
                raise Fatal('stage=cloudflare status=aborted')
            # Chromium writes cookies to disk in batches (about 20-30 s after the page loads), so poll.
            old, deadline = set(self.cookies), time.monotonic() + 60
            log.info('stage=cloudflare status=waiting_for_new_cookies timeout=60s')
            self.load_cookies(logging.DEBUG)
            while set(self.cookies) == old and time.monotonic() < deadline:
                time.sleep(3)
                self.load_cookies(logging.DEBUG)
            log.info('stage=cloudflare status=%s', 'cookies_changed' if set(self.cookies) != old else 'timeout')
            self.gen += 1

    def get_json(self, url, stage):
        r = self.request('GET', url, stage)
        try:
            return r.json()
        except ValueError as e:
            raise RuntimeError(f'stage={stage} target={url} error=not_json') from e

    def search(self, query):
        return self.get_json(f'{HOST}/api?m=search&q={quote(query)}', 'search').get('data', [])

    def title(self, anime_id):
        html = self.request('GET', f'{HOST}/anime/{anime_id}', 'anime_page').text
        m = re.search(r'<h1[^>]*>\s*<span[^>]*>(.*?)</span>', html, re.S)
        if not m:
            raise Fatal(f'stage=anime_page target={anime_id} error=title_not_found')
        return unescape(m[1]).strip()

    def episodes(self, anime_id):
        eps, page, last = [], 1, 1
        while page <= last:
            d = self.get_json(f'{HOST}/api?m=release&id={anime_id}&sort=episode_asc&page={page}', 'release')
            eps += d.get('data', [])
            last, page = d.get('last_page', 1), page + 1
        return eps

    def resolve(self, pahe_url):
        """pahe.win link -> direct MP4 URL."""
        r = self.request('GET', pahe_url, 'pahe')
        m = re.search(r'https://kwik\.\w+/f/\w+', r.text)
        if not m:
            raise RuntimeError(f'stage=pahe target={pahe_url} error=no_kwik_link')
        kwik = m[0]
        action, token = decode_kwik(self.request('GET', kwik, 'kwik_page', headers={'Referer': pahe_url}).text)
        r = self.request('POST', action, 'kwik_post', data={'_token': token},
                         headers={'Referer': kwik}, allow_redirects=False)
        if r.status_code != 302 or 'location' not in r.headers:
            raise RuntimeError(f'stage=kwik_post target={action} api_status={r.status_code} error=no_redirect')
        return r.headers['location'], kwik

    def stream_playlist(self, kwik_embed):
        """kwik /e/ embed link -> HLS playlist URL."""
        html = self.request('GET', kwik_embed, 'kwik_embed', headers={'Referer': f'{HOST}/'}).text
        m = re.search(r"https://[^'\"\\\s]+\.m3u8", unpack_packer(html))
        if not m:
            raise RuntimeError(f'stage=kwik_embed target={kwik_embed} error=no_m3u8')
        return m[0]

    def download_stream(self, playlist, dest, progress):
        """Fetch an HLS playlist into dest with yt-dlp. Slow, and serialized across threads."""
        seen = {'bytes': 0}

        def hook(d):
            now = d.get('downloaded_bytes') or 0
            progress.add(max(now - seen['bytes'], 0))
            seen['bytes'] = now

        opts = {
            'outtmpl': str(dest), 'quiet': True, 'noprogress': True, 'logger': _YtdlpLogger('stream_download'),
            'http_headers': {'Referer': 'https://kwik.cx/', 'User-Agent': self.ua},
            'impersonate': ImpersonateTarget.from_str('chrome'), 'progress_hooks': [hook],
        }
        with self.stream_lock:
            log.info('stage=stream_download method=GET target=%s', playlist)
            with YoutubeDL(opts) as ydl:
                if ydl.download([playlist]):
                    raise RuntimeError(f'stage=stream_download target={playlist} error=yt-dlp_failed')
        return seen['bytes']

    def download(self, url, referer, dest, progress):
        """Stream url into dest, resuming dest.part if present. Returns bytes written this run."""
        part = dest.with_name(dest.name + '.part')
        have = part.stat().st_size if part.exists() else 0
        headers = {'Referer': referer}
        if have:
            headers['Range'] = f'bytes={have}-'
        log.info('stage=download method=GET target=%s resume_from=%d', url.split('?')[0], have)
        with self._session().stream('GET', url, headers=headers) as r:
            if r.status_code == 416:  # nothing left to fetch
                part.rename(dest)
                return 0
            if r.status_code not in (200, 206):
                raise RuntimeError(f'stage=download api_status={r.status_code}')
            if r.status_code == 200:
                have = 0
            total = have + int(r.headers.get('content-length', 0))
            chunks = r.iter_content()
            head = b''
            for chunk in chunks:
                head += chunk
                if len(head) >= 8:
                    break
            # A flagged IP can get a redirect to an ad page instead of the CDN. Check before writing,
            # so a bogus page never becomes NN.mp4 (which later runs would skip as finished).
            if not have and head[4:8] != b'ftyp':
                ctype = r.headers.get('content-type', '')
                raise RuntimeError(f'stage=download error=not_mp4 content_type={ctype!r} '
                                   f'target={url.split("?")[0]} hint="redirect went somewhere other than '
                                   f'the CDN, your IP may be flagged, try a VPN"')
            written = 0
            with open(part, 'ab' if have else 'wb') as f:
                for chunk in itertools.chain([head], chunks):
                    f.write(chunk)
                    written += len(chunk)
                    progress.add(len(chunk))
        if total and part.stat().st_size != total:
            raise RuntimeError(f'stage=download error=short_file got={part.stat().st_size} want={total}')
        part.rename(dest)
        return written


class Progress:
    """Combined download speed, logged every few seconds while anything downloads."""

    def __init__(self, every=5):
        self.lock, self.bytes, self.active, self.every = threading.Lock(), 0, 0, every
        self.stop = threading.Event()
        threading.Thread(target=self._report, daemon=True).start()

    def add(self, n):
        with self.lock:
            self.bytes += n

    def _report(self):
        last = 0
        while not self.stop.wait(self.every):
            with self.lock:
                done, active = self.bytes, self.active
            if active:
                log.info('stage=progress active=%d speed=%.0fMbit/s total=%.0fMB',
                         active, (done - last) * 8 / 1e6 / self.every, done / 1e6)
            last = done


# ---------- CLI ----------

def use_color(stream):
    """ANSI colors only on a terminal, and never when NO_COLOR is set (https://no-color.org)."""
    return stream.isatty() and not os.environ.get('NO_COLOR')


class ColorFormatter(logging.Formatter):
    """Dim timestamp and a colored level name. The message stays plain."""
    LEVELS = {'DEBUG': '2', 'INFO': '32', 'WARNING': '33', 'ERROR': '1;31', 'CRITICAL': '1;31'}

    def formatMessage(self, record):
        code = self.LEVELS.get(record.levelname, '0')
        return f'\033[2m{self.formatTime(record, self.datefmt)}\033[0m \033[{code}m{record.levelname}\033[0m {record.message}'


def choose(titles):
    """Indices of the user's picks among titles: fzf --multi (Tab marks) if installed, else a "1,3-5" prompt."""
    if len(titles) == 1:
        return [0]
    if shutil.which('fzf'):
        lines = '\n'.join(f'{i}\t{t}' for i, t in enumerate(titles))
        r = subprocess.run(['fzf', '--multi', '--delimiter=\t', '--with-nth=2..'],
                           input=lines, capture_output=True, text=True)
        if r.returncode != 0:
            raise Fatal('no anime selected')
        return [int(line.split('\t', 1)[0]) for line in r.stdout.splitlines()]
    for i, t in enumerate(titles, 1):
        print(f'{i:3}) {t}', file=sys.stderr)
    while True:
        try:
            picked, unknown = parse_episodes(input('Pick numbers (e.g. 1,3-5 or *): '), range(1, len(titles) + 1))
        except ValueError:
            continue
        if picked and not unknown:
            return [int(n) - 1 for n in picked]


def load_config():
    try:
        cfg = json.loads(CONFIG.read_text())
    except (OSError, ValueError) as e:
        raise Fatal(f'stage=config target={CONFIG} error={e}. See README for the format.') from e
    if not cfg.get('ua'):
        raise Fatal(f'stage=config target={CONFIG} error="ua" is missing')
    return cfg


def _timed(label, method, link, dest, progress, fetch):
    """Run fetch() with start and done log lines and the active-download count."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    log.info('episode=%s status=start method=%s audio=%s resolution=%dp fansub=%s',
             label, method, link['audio'], link['resolution'], link['fansub'])
    with progress.lock:
        progress.active += 1
    t0 = time.monotonic()
    try:
        n = fetch()
    finally:
        with progress.lock:
            progress.active -= 1
    dt = max(time.monotonic() - t0, 1e-6)
    log.info('episode=%s status=done method=%s size=%.0fMB time=%.1fs speed=%.0fMbit/s target=%s',
             label, method, dest.stat().st_size / 1e6, dt, n * 8 / 1e6 / dt, dest)


def run_episode(client, ep, anime_id, out_dir, width, args, progress):
    """Direct download first. Stream when no direct link matches or the direct path fails (not Cloudflare)."""
    label = episode_label(float(ep['episode']), width)
    dest = out_dir / f'{label}.mp4'
    if dest.exists() and not args.links:
        log.info('episode=%s status=skipped reason=exists target=%s', label, dest)
        return True
    stage = 'mkdir'
    try:
        if not args.links:
            # Before any download attempt, so a local error (e.g. a name the filesystem rejects) is not
            # mistaken for a direct download failure and retried through the stream.
            out_dir.mkdir(parents=True, exist_ok=True)
        stage = 'play'
        play = client.request('GET', f'{HOST}/play/{anime_id}/{ep["session"]}', stage).text
        stage = 'select'
        links, streams = parse_links(play), parse_streams(play)
        audio = args.audio or original_audio(links + streams)
        link = pick_link(links, audio, args.resolution)
        if link:
            try:
                stage = 'resolve'
                url, referer = client.resolve(link['url'])
                if args.links:
                    print(url, flush=True)
                    return True
                stage = 'download'
                _timed(label, 'direct', link, dest, progress, lambda: client.download(url, referer, dest, progress))
                return True
            except Fatal:
                raise
            except Exception as e:
                log.warning('episode=%s stage=%s status=direct_failed error=%s fallback=stream', label, stage, e)

        stage = 'select'
        stream = pick_link(streams, audio, args.resolution)
        if not stream:
            have = sorted({f'{l["audio"]}/{l["resolution"]}p' for l in links + streams})
            log.warning('episode=%s stage=select status=no_match audio=%s resolution=%s available=%s',
                        label, audio or 'original', args.resolution or 'highest', ','.join(have) or 'none')
            return False
        if not link:
            log.warning('episode=%s stage=select status=no_direct_link fallback=stream', label)
        stage = 'stream_resolve'
        playlist = client.stream_playlist(stream['url'])
        if args.links:
            print(playlist, flush=True)
            return True
        stage = 'stream_download'
        # Own file name: yt-dlp's partial files must not mix with a direct download's .part.
        tmp = dest.with_name(f'{label}.stream.mp4')

        def fetch():
            n = client.download_stream(playlist, tmp, progress)
            tmp.rename(dest)
            return n
        _timed(label, 'stream', stream, dest, progress, fetch)
        return True
    except Fatal:
        raise
    except Exception as e:
        log.error('episode=%s stage=%s status=failed error=%s', label, stage, e)
        return False


def main(argv=None):
    p = argparse.ArgumentParser(description='Download anime from animepahe.')
    p.add_argument('query', nargs='?', help='anime title to search for')
    p.add_argument('--id', action='append', default=[], help='Anime ID (skips search), repeatable')
    p.add_argument('-e', '--episodes', help='episodes, e.g. "1,3-5" or "*" (asks if omitted)')
    p.add_argument('-a', '--audio', type=str.lower,
                   help='audio code such as jpn, eng or chi (default: original language, jpn if offered)')
    p.add_argument('-r', '--resolution', type=int, help='max resolution, e.g. 720 (default: highest)')
    p.add_argument('-j', '--jobs', type=int, help='episodes downloaded at once (default: "jobs" in config.json, else 4)')
    p.add_argument('-o', '--out', help='output directory (default: "out_dir" in config.json, else .)')
    p.add_argument('--links', action='store_true', help='print direct MP4 links instead of downloading')
    p.add_argument('-d', '--debug', action='store_true', help='debug logging')
    args = p.parse_args(argv)
    if not (args.query or args.id):
        p.error('give a search query or --id')

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(ColorFormatter(datefmt='%H:%M:%S') if use_color(sys.stderr) else
                         logging.Formatter('%(asctime)s %(levelname)s %(message)s', datefmt='%H:%M:%S'))
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO, handlers=[handler])
    try:
        cfg = load_config()
        interval = cfg.get('request_interval', 1.0)
        if not isinstance(interval, (int, float)) or isinstance(interval, bool) or interval < 0:
            raise Fatal(f'stage=config target={CONFIG} error="request_interval" must be a number >= 0, got {interval!r}')
        client = Client(cfg['ua'], cfg.get('browser', 'chrome'), float(interval))
        anime = {i: client.title(i) for i in dict.fromkeys(args.id)}  # Anime ID -> title, in order, no repeats
        if args.query:
            results = client.search(args.query)
            if not results:
                raise Fatal(f'stage=search query={args.query!r} status=no_results')
            for i in choose([r['title'] for r in results]):
                anime.setdefault(results[i]['session'], results[i]['title'])

        # Every prompt happens here, before any download starts.
        root = Path(args.out or cfg.get('out_dir') or '.').expanduser()
        plan = []  # (title, [(episode, anime_id, out_dir, width)])
        for anime_id, title in anime.items():
            log.info('stage=anime id=%s title=%s', anime_id, title)
            eps = client.episodes(anime_id)
            if not eps:
                log.warning('stage=release id=%s title=%s status=no_episodes', anime_id, title)
                continue
            by_num = {float(e['episode']): e for e in eps}
            spec = args.episodes
            if not spec:
                print(f'\n{title}', file=sys.stderr)
                for e in eps:
                    print(f'E{e["episode"]:<5} {e.get("created_at", "")}', file=sys.stderr)
                spec = input('Episodes to download (e.g. 1,3-5 or *): ')
            picked, unknown = parse_episodes(spec, by_num)
            for u in unknown:
                log.warning('stage=episodes title=%s episode=%s status=not_found', title, u)
            if not picked:
                log.warning('stage=episodes title=%s status=nothing_selected', title)
                continue
            width = max(2, len(str(int(max(by_num)))))
            plan.append((title, [(by_num[n], anime_id, root / folder_name(title), width) for n in picked]))
        if not plan:
            raise Fatal('stage=episodes status=nothing_selected')

        progress = Progress()
        jobs = args.jobs if args.jobs is not None else cfg.get('jobs', 4)
        if not isinstance(jobs, int) or isinstance(jobs, bool) or jobs < 1:
            raise Fatal(f'stage=config target={CONFIG} error="jobs" must be a positive integer, got {jobs!r}')
        log.info('stage=config jobs=%d request_interval=%gs out_dir=%s', jobs, client.request_interval, root)
        with ThreadPoolExecutor(jobs) as pool:
            try:
                # One pool for all anime, so jobs caps the total. --links waits per anime to keep output grouped.
                futures = []
                for title, eps in plan:
                    if args.links:
                        print(f'# {title}', flush=True)
                    fs = [pool.submit(run_episode, client, *ep, args, progress) for ep in eps]
                    if args.links:
                        for f in fs:
                            f.result()
                    futures.append((title, fs))
                results = [(title, [f.result() for f in fs]) for title, fs in futures]
            except Fatal:
                client.dead = True
                pool.shutdown(cancel_futures=True)
                raise
            except KeyboardInterrupt:
                # Worker threads can't be interrupted. Exiting now is safe because .part files resume.
                log.warning('stage=summary status=interrupted')
                os._exit(130)
        progress.stop.set()
        ok = []
        for title, r in results:
            log.info('stage=summary title=%s episodes=%d ok=%d failed=%d', title, len(r), r.count(True), r.count(False))
            ok += r
        failed = ok.count(False)
        log.info('stage=summary total episodes=%d ok=%d failed=%d', len(ok), len(ok) - failed, failed)
        return 1 if failed else 0
    except Fatal as e:
        log.error('%s', e)
        return 1
    except Exception as e:
        hint = ' hint="rate limited by animepahe, wait a few minutes or lower jobs"' if 'api_status=429' in str(e) else ''
        log.error('stage=main status=failed error=%s%s', e, hint)
        log.debug('traceback', exc_info=True)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
