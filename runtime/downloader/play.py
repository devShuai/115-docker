"""Plays a drive video through this server: 115's transcoded HLS, and the original file.

115 signs the variant playlists, segments and the original file for the User-Agent of the browser that asked for
the video, so every upstream request here sends the 115 Browser's own UA. Playlists are rewritten to paths relative
to /api/play/<pc>/ (v0.m3u8, v0/12.ts …): the signed upstream URLs stay on this server, and a proxy in front of it
can pass the playlists through as they are.

Upstream connections to 115's CDN are kept alive and reused (a TLS handshake per segment or seek is the slowest part
of starting and seeking). Resolving a video runs a script in the 115 Browser, so it happens once per video at a time;
segments and the original file keep using the signed URLs they have until 115 refuses one (403/404/410), instead of
re-resolving on a timer in the middle of playback.
"""
import http.client
import itertools
import re
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit

TTL = 20 * 60                  # video info and the master playlist are re-read after this long
CHUNK = 256 * 1024
TIMEOUT = 30
MAX_PLAYLIST = 4 * 1024 * 1024
MAX_ENTRIES = 64
MAX_REDIRECTS = 5
IDLE_PER_HOST = 8
REFERER = "https://115.com/"
PLAYLIST_TYPE = "application/vnd.apple.mpegurl"
PASS_HEADERS = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag")
# 115 serves the original file as application/octet-stream; players want the real type.
MEDIA_TYPES = {"mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime", "mkv": "video/x-matroska",
               "webm": "video/webm", "ts": "video/mp2t", "avi": "video/x-msvideo", "wmv": "video/x-ms-wmv"}
_URI = re.compile(r'URI="([^"]+)"')
_ATTRS = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_EXPIRED = (403, 404, 410)


class Missing(Exception):
    """The asked-for playlist, segment or file does not exist (HTTP 404)."""


def extension(name):
    return name.rsplit(".", 1)[-1].lower() if "." in (name or "") else ""


def rewrite_master(text, base, variants):
    """115's master playlist with each variant (and alternative rendition) as v<n>.m3u8; their absolute URLs go
    into variants in that order."""
    def swap(match):
        variants.append(urljoin(base, match.group(1)))
        return f'URI="v{len(variants) - 1}.m3u8"'
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            out.append(_URI.sub(swap, line) if line.startswith(("#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF")) else line)
            continue
        variants.append(urljoin(base, line))
        out.append(f"v{len(variants) - 1}.m3u8")
    return "\n".join(out) + "\n"


def rewrite_variant(text, base, index, uris):
    """A variant playlist with segments as v<index>/<n>.ts (keys and init sections as v<index>/<n>.bin); their
    absolute URLs go into uris in that order."""
    def swap(match):
        uris.append(urljoin(base, match.group(1)))
        return f'URI="v{index}/{len(uris) - 1}.bin"'
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            out.append(_URI.sub(swap, line) if line.startswith(("#EXT-X-KEY", "#EXT-X-MAP", "#EXT-X-SESSION-KEY")) else line)
            continue
        uris.append(urljoin(base, line))
        out.append(f"v{index}/{len(uris) - 1}.ts")
    return "\n".join(out) + "\n"


def variant_views(master):
    """Name, resolution and bandwidth of each variant in a (rewritten) master playlist."""
    views, pending = [], None
    for line in master.splitlines():
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = {key: value.strip('"') for key, value in _ATTRS.findall(line.split(":", 1)[1])}
            pending = {"name": attrs.get("NAME", ""), "resolution": attrs.get("RESOLUTION", ""),
                       "bandwidth": int(attrs["BANDWIDTH"]) if attrs.get("BANDWIDTH", "").isdigit() else 0}
        elif pending is not None and line and not line.startswith("#"):
            views.append(pending)
            pending = None
    return views


class Pooled:
    """A response from Pool: back into the pool once read to the end, closed if dropped half-way (a seek)."""

    def __init__(self, pool, key, conn, response):
        self.pool, self.key, self.conn, self.response = pool, key, conn, response
        self.status, self.headers = response.status, response.headers

    def _complete(self):
        # Older http.client leaves a response open after read1() has taken the last byte (length down to 0).
        return self.response.isclosed() or self.response.length == 0

    def _done(self):
        if self.conn is not None and self._complete():
            self.response.close()
            self.pool.release(self.key, self.conn, self.response)
            self.conn = None

    def read(self, amount=None):
        data = self.response.read(amount)
        self._done()
        return data

    def read1(self, amount=-1):
        data = self.response.read1(amount)
        self._done()
        return data

    def close(self):
        if self.conn is None:
            return
        conn, self.conn = self.conn, None
        if self._complete():
            self.response.close()
            self.pool.release(self.key, conn, self.response)
        else:
            self.response.close()
            conn.close()


class Pool:
    """Keep-alive HTTP/1.1 connections to 115, a few idle ones per host."""

    def __init__(self, timeout=TIMEOUT, idle_per_host=IDLE_PER_HOST):
        self.timeout, self.idle_per_host = timeout, idle_per_host
        self.lock = threading.Lock()
        self.idle = {}
        self.context = ssl.create_default_context()

    def _connect(self, key):
        scheme, host, port = key
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self.context)
        return http.client.HTTPConnection(host, port, timeout=self.timeout)

    def _take(self, key):
        with self.lock:
            idle = self.idle.get(key) or []
            while idle:
                conn = idle.pop()
                if conn.sock is not None:
                    return conn, True
        return self._connect(key), False

    def release(self, key, conn, response):
        if response.will_close or conn.sock is None:
            conn.close()
            return
        with self.lock:
            idle = self.idle.setdefault(key, [])
            if len(idle) < self.idle_per_host:
                idle.append(conn)
                return
        conn.close()

    def _send(self, key, target, headers):
        conn, reused = self._take(key)
        try:
            conn.request("GET", target, headers=headers)
            return conn, conn.getresponse()
        except (OSError, http.client.HTTPException):
            conn.close()
            if not reused:
                raise
        conn = self._connect(key)          # 115 had closed the idle connection: one try on a new one
        try:
            conn.request("GET", target, headers=headers)
            return conn, conn.getresponse()
        except (OSError, http.client.HTTPException):
            conn.close()
            raise

    def open(self, url, headers):
        for _ in range(MAX_REDIRECTS + 1):
            parts = urlsplit(url)
            scheme = parts.scheme.lower()
            if scheme not in ("http", "https") or not parts.hostname:
                raise OSError(f"invalid URL scheme or host: {scheme or '-'}")
            key = (scheme, parts.hostname, parts.port or (443 if scheme == "https" else 80))
            conn, response = self._send(key, (parts.path or "/") + ("?" + parts.query if parts.query else ""), headers)
            location = response.getheader("Location")
            if response.status in (301, 302, 303, 307, 308) and location:
                response.read(64 * 1024)
                if response.isclosed():
                    self.release(key, conn, response)
                else:
                    response.close()
                    conn.close()
                url = urljoin(url, location)
                continue
            return Pooled(self, key, conn, response)
        raise OSError("too many redirects")


class Upstream:
    """An open upstream response: its status, the headers worth passing on, and the body in chunks."""

    def __init__(self, response, status, content_type=""):
        self.response, self.status = response, status
        self.headers = {name: response.headers[name] for name in PASS_HEADERS if response.headers.get(name)}
        if content_type and self.headers.get("Content-Type", "application/octet-stream") == "application/octet-stream":
            self.headers["Content-Type"] = content_type

    def chunks(self):
        # read1 hands on whatever has arrived (up to CHUNK) instead of waiting for a full chunk: the player gets the
        # first bytes of a segment sooner, and a slow upstream doesn't arrive in bursts.
        read = getattr(self.response, "read1", None) or self.response.read
        try:
            while True:
                chunk = read(CHUNK)
                if not chunk:
                    break
                yield chunk
        finally:
            self.response.close()

    def close(self):
        self.response.close()


class Player:
    def __init__(self, cloud, pool=None, clock=time.monotonic):
        self.cloud, self.clock = cloud, clock
        self.pool = pool or Pool()
        self.lock = threading.Lock()
        # pc -> {at, serial, info, master, variants: [url], media (text when 115 gave a media playlist), lists}
        self.entries = {}
        self.resolving = {}            # pc -> lock held while that video is being resolved
        self.serials = itertools.count(1)
        self.agent = None

    def _agent(self):
        if not self.agent:
            self.agent = self.cloud.user_agent()
        return self.agent

    def _entry(self, pc, fresh=False, max_age=TTL):
        """The resolved video. fresh: resolve again (115 refused a URL). max_age=None: any age will do (segments and
        the original file use their signed URLs until 115 refuses one). Requests that need a resolve at the same time
        share one: the 115 Browser runs one script at a time, so each extra resolve would add a full round trip."""
        with self.lock:
            entry = self.entries.get(pc)
            if entry is not None and not fresh and (max_age is None or self.clock() - entry["at"] < max_age):
                return entry
            seen = entry["serial"] if entry is not None else None
            gate = self.resolving.setdefault(pc, threading.Lock())
        with gate:
            with self.lock:
                entry = self.entries.get(pc)
                if entry is not None and entry["serial"] != seen:
                    return entry               # resolved by another request while this one waited
            info = self.cloud.video(pc)
            text, base, variants = info.get("master") or "", info.get("master_url") or "", []
            entry = {"at": self.clock(), "serial": next(self.serials), "info": info, "variants": variants,
                     "media": None, "lists": {}}
            if "#EXTINF" in text:
                # A media playlist straight away: keep the text (it was read with the login cookies) as variant 0.
                entry["media"] = text
                entry["master"] = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=0\nv0.m3u8\n"
            else:
                entry["master"] = rewrite_master(text, base, variants) if text.startswith("#EXTM3U") else ""
            with self.lock:
                if len(self.entries) >= MAX_ENTRIES and pc not in self.entries:
                    oldest = min(self.entries, key=lambda key: self.entries[key]["at"])
                    self.entries.pop(oldest)
                    stale = self.resolving.get(oldest)
                    if stale is not None and not stale.locked():
                        self.resolving.pop(oldest, None)
                self.entries[pc] = entry
        return entry

    def _open(self, url, range_header=None, content_type=""):
        headers = {"User-Agent": self._agent(), "Referer": REFERER}
        if range_header:
            headers["Range"] = range_header
        try:
            response = self.pool.open(url, headers)
        except (OSError, http.client.HTTPException) as error:
            raise RuntimeError(f"连不上 115：{error}") from error
        return Upstream(response, response.status, content_type if response.status < 300 else "")

    def info(self, pc):
        entry = self._entry(pc)
        info = entry["info"]
        name = info.get("name") or ""
        return {"pc": pc, "name": name, "ext": extension(name), "size": info.get("size") or 0,
                "duration": info.get("duration") or 0, "width": info.get("width") or 0, "height": info.get("height") or 0,
                "transcoded": bool(info.get("transcoded")), "variants": variant_views(entry["master"]),
                "hls": f"/api/play/{pc}/master.m3u8" if entry["master"] else "",
                "file": f"/api/play/{pc}/file" if info.get("origin") else "",
                "error": "" if entry["master"] else info.get("master_error") or "115 还没有转好码"}

    def master(self, pc):
        entry = self._entry(pc)
        if not entry["master"]:
            raise Missing("115 还没有给这个视频转好码，只能播原文件")
        return entry["master"].encode()

    def variant(self, pc, index):
        for retry in (False, True):
            entry = self._entry(pc, fresh=retry, max_age=None)
            if entry["media"] is not None and index == 0:
                text, base = entry["media"], entry["info"].get("master_url") or ""
            elif index < len(entry["variants"]):
                base = entry["variants"][index]
                upstream = self._open(base)
                if upstream.status in _EXPIRED and not retry:
                    upstream.close()
                    continue
                if upstream.status != 200:
                    upstream.close()
                    raise RuntimeError(f"115 返回了 HTTP {upstream.status}")
                try:
                    text = upstream.response.read(MAX_PLAYLIST).decode("utf-8", "replace")
                finally:
                    upstream.close()
            else:
                raise Missing("没有这个清晰度")
            uris = []
            body = rewrite_variant(text, base, index, uris)
            with self.lock:
                entry["lists"][index] = uris
            return body.encode()
        raise RuntimeError("115 的播放地址过期了，重新取也没成")

    def _uris(self, pc, index, fresh):
        entry = self._entry(pc, fresh=fresh, max_age=None)
        if index not in entry["lists"]:
            self.variant(pc, index)
            entry = self._entry(pc, max_age=None)      # variant() may have resolved the video again
        return entry["lists"].get(index) or []

    def segment(self, pc, index, number, range_header=None):
        for retry in (False, True):
            uris = self._uris(pc, index, retry)
            if number >= len(uris):
                raise Missing("没有这一段")
            upstream = self._open(uris[number], range_header)
            if upstream.status in _EXPIRED and not retry:
                upstream.close()
                continue
            return upstream
        raise RuntimeError("115 的播放地址过期了，重新取也没成")

    def file(self, pc, range_header=None):
        for retry in (False, True):
            info = self._entry(pc, fresh=retry, max_age=None)["info"]
            if not info.get("origin"):
                raise Missing("115 没有给出这个视频的原文件地址")
            upstream = self._open(info["origin"], range_header, MEDIA_TYPES.get(extension(info.get("name") or ""), ""))
            if upstream.status in _EXPIRED and not retry:
                upstream.close()
                continue
            return upstream
        raise RuntimeError("115 的播放地址过期了，重新取也没成")
