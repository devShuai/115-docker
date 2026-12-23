"""Authenticated page and JSON API that add downloads to the logged-in 115 Browser."""
import base64
import hashlib
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

# Sibling modules load even under python -I or PYTHONSAFEPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import auth  # noqa: E402
import apidocs  # noqa: E402
import client  # noqa: E402
import history  # noqa: E402
import jobs  # noqa: E402
import links  # noqa: E402
import nas  # noqa: E402
import play  # noqa: E402
import session  # noqa: E402

STATIC = Path(__file__).resolve().parent / "static"
# The image's version (X.Y.Z, or edge-<commit> for main), written by the Dockerfile.
VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"
FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/style.css": ("style.css", "text/css; charset=utf-8"), "/icon.svg": ("icon.svg", "image/svg+xml")}
MAX_BODY = 64 * 1024
FAILURE_LIMIT, FAILURE_WINDOW = 10, 600
OFFLINE_STATES = {-1: "失败", 0: "已停止", 1: "下载中", 2: "已完成"}
OFFLINE_KEYS = {-1: "failed", 0: "waiting", 1: "downloading", 2: "done"}
DISPLAY_KEYS = {"finished": "done", "downloading": "downloading", "waiting": "waiting", "failed": "failed",
                "forbidden": "failed"}
# GET /api/offline?state=: 115's own list filters; recent = the newest page of running, failed and done.
OFFLINE_LISTS = {"running": client.RUNNING, "failed": client.FAILED, "done": client.DONE, "all": 0}
RECENT = ("running", "failed", "done")
# Searching cloud tasks reads a whole list (115 has no task search): 30 tasks a page, five pages a round
# trip, at most 100 pages. Paging and typing reuse a scan for a minute; adding or deleting starts over.
OFFLINE_PAGE, SCAN_BATCH, SCAN_PAGES, SCAN_SECONDS = 30, 5, 250, 60
INLINE_FOLDER_PROBES, MAX_SCAN_FOLDER_PROBES, MAX_NAS_BATCH = 10, 20, 30
MAX_KNOWN_TASKS = 10000
TRANSFER_KEYS = {0: "downloading", 1: "paused", 2: "done", 3: "failed", 4: "waiting"}
# 115 Browser initializes _remain_time_sec to 100000000 (~1157 days) before HTTP transfer starts.
UNKNOWN_REMAIN = 100_000_000
ACTIVE = ("downloading", "verifying", "waiting")
_AMOUNT = re.compile(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]?)(?:i?B)?", re.IGNORECASE)
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
           "Referrer-Policy": "no-referrer",
           "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                                      "base-uri 'none'; form-action 'self'"}
ERRORS = ((ValueError, HTTPStatus.BAD_REQUEST), (client.NotLoggedIn, HTTPStatus.CONFLICT),
          (client.VerificationRequired, HTTPStatus.CONFLICT), (client.BrowserUnavailable, HTTPStatus.SERVICE_UNAVAILABLE),
          (RuntimeError, HTTPStatus.BAD_GATEWAY))

ENDPOINTS = apidocs.ENDPOINTS
# Where the 115 Browser saves to (compose mounts the NAS folder here); NAS deletes stay inside it.
DOWNLOAD_ROOT = Path(os.environ.get("DOWNLOAD_ROOT") or "/opt/Downloads")
# Playback resources under /api/play/<pc>/: 115's transcoded HLS (master, variants, segments) and the original file.
PLAY_PATH = re.compile(r"/api/play/([A-Za-z0-9]{1,64})/(?:(master)\.m3u8|v([0-9]{1,2})\.m3u8|v([0-9]{1,2})/([0-9]{1,6})\.(?:ts|bin)|(file))")


class NotFound(Exception):
    """Unknown API path."""


def app_version():
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip() or "dev"
    except OSError:
        return "dev"  # A source checkout, not an image.


VERSION = app_version()


def _number(value, kind=int):
    try:
        return kind(float(value or 0))
    except (TypeError, ValueError):
        return kind(0)


def human_size(value):
    """Same format as the page: 812 B, 5.3 GB, 812 MB."""
    units = ("B", "KB", "MB", "GB", "TB")
    value, index = float(value or 0), 0
    while value >= 1024 and index < len(units) - 1:
        value, index = value / 1024, index + 1
    return f"{value:.{1 if index and value < 100 else 0}f} {units[index]}"


def amount(text):
    """'1.25MB/s' or '3.4GB', as the transfer list writes them -> bytes."""
    match = _AMOUNT.match(text or "")
    return float(match.group(1)) * 1024 ** " KMGTP".index(match.group(2).upper() or " ") if match else None


def _tidy(text, suffix=""):
    value = amount(text)
    return (text or "") if value is None else human_size(value) + suffix


def _offline_state(task):
    status = _number(task.get("status"))
    return DISPLAY_KEYS.get(task.get("display_status")) or OFFLINE_KEYS.get(status, "waiting")


def offline_view(task, auto=None, nas_state=None):
    status = _number(task.get("status"))
    state = _offline_state(task)
    has_target = bool((task.get("pick_code") or "").strip()) or (
        bool(str(task.get("file_id") or "").strip().lstrip("0")) and bool((task.get("name") or "").strip())
    )
    view = {"hash": task.get("info_hash"), "name": task.get("name") or task.get("url") or "",
            "status": OFFLINE_STATES.get(status, str(status)),
            "state": state,
            "text": task.get("status_text") or OFFLINE_STATES.get(status, ""),
            "percent": 100.0 if state == "done" else min(100.0, max(0.0, _number(task.get("percentDone"), float))),
            "size": _number(task.get("size")),
            "speed": _number(task.get("rateDownload")), "left": _number(task.get("left_time")),
            "added": task.get("add_time"), "folder": str(task.get("file_category")) == "0",
            "ready": status == 2 and has_target and str(task.get("move", 1)) not in ("0", "-1")}
    if auto:
        view["auto"] = auto
    if state == "done" and nas_state:
        view["nas"] = nas_state
    return view


def transfer_view(item):
    """One entry of the browser's live transfer list."""
    state = TRANSFER_KEYS.get(item.get("status"), "waiting")
    hashed = _number(item.get("hash"), float)
    if state == "downloading" and item.get("paused"):
        state = "paused"
    elif state == "downloading" and hashed > 0.0001 and (not item.get("folder") or hashed < 1):
        # Downloaded; the browser is checking the file against 115's hash.
        state = "verifying"
    received, total = item.get("received") or "", item.get("total") or ""
    # The native list can retain zero/missing progress even after its status
    # changes. Completion is authoritative; byte counts can fill a missing
    # running percentage, but rounded display sizes never prove completion.
    progress = min(1.0, max(0.0, _number(item.get("progress"), float)))
    if state == "done":
        progress = 1.0
    elif progress == 0 and state in ("downloading", "verifying", "paused"):
        received_bytes, total_bytes = amount(received), amount(total)
        if received_bytes and total_bytes and total_bytes > 0:
            progress = min(1.0, received_bytes / total_bytes)
    if state == "verifying" and not item.get("folder"):
        progress = 1.0  # File download finished; verification is a separate stage.
    speed_raw = item.get("speed") or ""
    speed = "" if state != "downloading" or amount(speed_raw) == 0 else _tidy(speed_raw, "/s")
    remain = _number(item.get("remain")) if state == "downloading" else 0
    if remain <= 0 or remain >= UNKNOWN_REMAIN:
        remain = 0
    return {"id": str(item.get("id")), "name": item.get("name") or "", "state": state,
            "progress": progress,
            "verify": min(1.0, hashed) if state == "verifying" else None,
            "speed": speed,
            "remain": remain,
            "received": "" if amount(received) == 0 else _tidy(received),
            "total": "" if total in ("unknown", "大小未知") or amount(total) == 0 else _tidy(total),
            "folder": bool(item.get("folder")), "error": item.get("error") or "", "ended": item.get("ended") or "",
            "local_id": None, "exists": None}


def on_nas(row, state):
    """Whether a finished download's file is still on the NAS; None until it is done or without a path."""
    path = row.get("path")
    return os.path.isfile(path) if state == "done" and path else None


def delete_local(profile_dir, ids, root):
    """Delete NAS files the 115 Browser downloaded, picked by their download-history id.

    Only regular files inside the download folder are removed, never a running download or a
    symlink; folders that become empty are removed up to the download folder itself. The
    history entries stay (the browser holds that database), so GET /api/local shows exists=false.
    """
    root = Path(root).resolve()
    rows = {row["id"]: row for row in history.recent_downloads(profile_dir, limit=5000)}
    deleted, missing, failed = [], [], []
    for identity in ids:
        row = rows.get(identity)
        if row is None:
            failed.append({"id": identity, "name": "", "error": "下载记录里没有它"})
            continue
        name = row["name"]
        if row["key"] == "downloading":
            failed.append({"id": identity, "name": name, "error": "还在下载，先在 115 浏览器里取消"})
            continue
        removed, inside = False, True
        paths = [row["path"], row.get("current_path")]
        if row["path"] and row.get("id") is not None:
            chrome_part = f"{row['path']}.115chrome_{row['id']}_0"
            paths.extend((chrome_part, chrome_part + ".cfg"))
        for raw in dict.fromkeys(p for p in paths if p):
            path = Path(raw)
            real = path.resolve()
            if real == root or not real.is_relative_to(root):
                inside = False
                continue
            if path.is_symlink() or not real.is_file():
                continue
            try:
                real.unlink()
            except OSError as error:
                failed.append({"id": identity, "name": name, "error": error.strerror or str(error)})
                break
            removed = True
            parent = real.parent
            while parent != root and parent.is_relative_to(root):
                try:
                    parent.rmdir()          # only succeeds when empty
                except OSError:
                    break
                parent = parent.parent
        else:
            if removed:
                deleted.append({"id": identity, "name": name})
            elif not inside:
                failed.append({"id": identity, "name": name, "error": "文件不在下载目录里"})
            else:
                missing.append({"id": identity, "name": name})
    return {"deleted": deleted, "missing": missing, "failed": failed}


def _partial_candidates(row):
    current, target, identity = row.get("current_path") or "", row.get("path") or "", row.get("id")
    chrome_part = f"{target}.115chrome_{identity}_0" if target and identity is not None else ""
    ordered = (current, chrome_part) if current and current != target else (chrome_part, current)
    return list(dict.fromkeys(p for p in ordered if p))


def disk_bytes(row):
    """Bytes written so far by a running download, read from its partial file.

    The browser leaves received_bytes in its history at the starting value until the
    download changes state, so this is the only live figure when the transfer list
    page is closed. Returns None when it cannot tell.
    """
    total = row.get("total") or 0
    if row.get("key") != "downloading":
        return None
    info = None
    for path in _partial_candidates(row):
        try:
            info = os.stat(path)
            break
        except OSError:
            continue
    if info is None:
        return None
    written = info.st_size
    allocated = getattr(info, "st_blocks", 0) * 512
    if allocated and allocated < written:
        written = allocated  # Sparse file grown to full size up front: count written blocks.
    if total > 0 and written >= total:
        return None  # Preallocated to its final size; the length says nothing about progress.
    return written


def history_transfer(row, index, written=None, speed=0.0):
    """A download history row, used while the browser's transfer list page is closed."""
    received, total, state = row["received"] or 0, row["total"] or 0, row.get("key") or "failed"
    if state == "downloading" and written is not None:
        received = max(received, written)
    ended = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["finished"])) if row.get("finished") else ""
    running = state == "downloading" and speed > 0
    return {"id": f"h{row['id']}" if row.get("id") is not None else f"h{index}", "name": row["name"], "state": state,
            "progress": 1.0 if state == "done" else (min(1.0, received / total) if total > 0 else 0.0),
            "verify": None, "speed": human_size(speed) + "/s" if running else "",
            "remain": int((total - received) / speed) if running and total > received else 0,
            "received": human_size(received), "total": human_size(total) if total > 0 else "",
            "folder": False, "error": "", "ended": ended, "local_id": row.get("id"), "exists": on_nas(row, state)}


def live_transfers(live, recorded, written=None):
    """Correct lagging native rows only with the same committed download ID and filename."""
    written = written or {}
    completed = {(str(row["id"]), row["name"]): row for row in recorded
                 if row.get("id") is not None and row.get("key") == "done"}
    running = {str(row["id"]): row for row in recorded if row.get("id") is not None and row.get("key") == "downloading"}
    known = {(str(row["id"]), row["name"]): row for row in recorded if row.get("id") is not None}
    items = []
    for raw in live:
        item = transfer_view(raw)
        row = completed.get((item["id"], item["name"]))
        # Keep explicit hash verification and failures visible. A file on disk
        # or a similarly named historical download is not completion evidence.
        if row and item["state"] in ("downloading", "waiting", "paused"):
            item.update(state="done", progress=1.0, speed="", remain=0,
                        received=human_size(row["received"] or 0),
                        total=human_size(row["total"]) if row["total"] else "",
                        ended=history_transfer(row, 0)["ended"])
        elif item["state"] == "downloading" and item["id"] in written and item["id"] in running:
            # A hidden transfer page stops refreshing; the partial file keeps growing.
            got, speed = written[item["id"]]
            total = running[item["id"]]["total"] or 0
            if total > 0 and got / total > item["progress"]:
                item.update(progress=min(1.0, got / total), received=human_size(got), total=human_size(total))
                if not item["speed"] and speed > 0:
                    item.update(speed=human_size(speed) + "/s", remain=int((total - got) / speed))
        record = known.get((item["id"], item["name"]))
        if record:
            # The same download in the history: its id deletes the file (local-delete).
            item.update(local_id=record["id"], exists=on_nas(record, item["state"]))
        items.append(item)
    return items


def transfers_view(items, live):
    groups = {"downloading": 0, "verifying": 0, "waiting": 1, "paused": 2}
    if live:
        items = sorted(items, key=lambda item: -_number(item["id"]))
    items = sorted(items, key=lambda item: groups.get(item["state"], 3))[:50]
    active = [item for item in items if item["state"] in ACTIVE]
    speed = sum(amount(item["speed"]) or 0 for item in active)
    sized = [(amount(item["total"]), item["progress"]) for item in active if amount(item["total"])]
    if sized:
        progress = sum(size * done for size, done in sized) / sum(size for size, _ in sized)
    else:
        progress = sum(item["progress"] for item in active) / len(active) if active else None
    return {"live": live, "items": items, "active": len(active),
            "speed": human_size(speed) + "/s" if speed else "", "progress": progress}


def _text(value):
    if isinstance(value, str):
        return value
    return "\n".join(str(item) for item in value) if isinstance(value, list) else ""


def _query_order(query):
    asc = (query.get("asc") or [""])[0]
    if asc not in ("", "0", "1"):
        raise ValueError("排序方向无效")
    return links.drive_order((query.get("sort") or [None])[0], None if asc == "" else asc == "1")


class App:
    def __init__(self, cloud, watcher, user, encoded, profile_dir, clock=time.monotonic, download_root=None, player=None):
        self.cloud, self.watcher, self.user, self.encoded = cloud, watcher, user, encoded
        self.player = player or play.Player(cloud)
        self.profile_dir, self.clock = profile_dir, clock
        self.download_root = Path(download_root or DOWNLOAD_ROOT)
        self.nas = nas.NasTracker(profile_dir, lambda: self.download_root, clock=clock)
        self.accepted = set()
        self.failures = {}
        self.samples = {}  # download id -> (time, bytes on disk, smoothed bytes per second)
        self.lock = threading.Lock()
        self.scans = {}  # 115 list stat -> (time, every task in it), for searching cloud tasks
        self.page_scans = {}  # (stat, page) -> (time, tasks, total_pages)
        self.known_tasks = {}  # lower(info_hash) -> raw task dict seen in recent listings/scans
        self.scan_epoch = 0  # moves when tasks are added or deleted; a scan begun before that is not kept
        self.scanning = threading.Lock()  # one scan at a time; requests typed meanwhile reuse it

    def _measure(self, rows):
        """Bytes on disk and speed for running downloads, from successive polls."""
        measured = {}
        now = self.clock()
        with self.lock:
            for row in rows:
                if row.get("id") is None:
                    continue
                written = disk_bytes(row)
                if written is None:
                    continue
                key = str(row["id"])
                speed = 0.0
                if key in self.samples:
                    then, before, speed = self.samples[key]
                    if now > then and written >= before:
                        instant = (written - before) / (now - then)
                        speed = instant if not speed else speed * 0.6 + instant * 0.4
                self.samples[key] = (now, written, speed)
                measured[key] = (written, speed)
            for key in [key for key in self.samples if key not in measured]:
                del self.samples[key]
        return measured

    def _scan(self, stat):
        """Every task of one of 115's lists, newest first, read at most once a minute."""
        with self.scanning:
            with self.lock:
                kept, epoch = self.scans.get(stat), self.scan_epoch
            if kept and self.clock() - kept[0] < SCAN_SECONDS:
                return kept[1]
            first = self._cached_offline_batch(stat, 1, 1)
            tasks, pages = (list(first[0][0]), first[0][1]) if first else ([], 1)
            for start in range(2, pages + 1, SCAN_BATCH):
                for batch_tasks, _ in self._cached_offline_batch(stat, start, min(start + SCAN_BATCH - 1, pages)):
                    tasks.extend(batch_tasks)
            seen, unique = set(), []
            # Tasks added while reading shift the pages, so one can come twice.
            for task in sorted(tasks, key=lambda task: -_number(task.get("add_time"))):
                key = task.get("info_hash") or id(task)
                if key not in seen:
                    seen.add(key)
                    unique.append(task)
            with self.lock:
                if self.scan_epoch == epoch:
                    self.scans[stat] = (self.clock(), unique)
            self._remember_tasks(unique)
            return unique

    def _remember_tasks(self, tasks):
        if not tasks:
            return
        with self.lock:
            for task in tasks:
                h = (task.get("info_hash") or "").strip().casefold()
                if h:
                    self.known_tasks[h] = task
            if len(self.known_tasks) > MAX_KNOWN_TASKS:
                excess = len(self.known_tasks) - MAX_KNOWN_TASKS
                for k in list(self.known_tasks)[:excess]:
                    del self.known_tasks[k]

    def _find_offline_task(self, info_hash):
        """Find an offline task by info_hash: instant RAM hit for ready tasks, else newest 5 pages, else deep scan."""
        target = (info_hash or "").strip().casefold()
        if not target:
            return None
        with self.lock:
            cached = self.known_tasks.get(target)
        if cached is not None and _offline_state(cached) == "done" and offline_view(cached)["ready"]:
            return cached
        found = self.cloud.find_offline(info_hash)
        if found is not None:
            self._remember_tasks([found])
            return found
        if not hasattr(self.cloud, "offline_lists"):
            return None
        for stat in (client.DONE, client.FAILED):
            first = self._cached_offline_batch(stat, 1, 1)
            if not first:
                continue
            first_tasks, total_pages = first[0]
            for task in first_tasks:
                if (task.get("info_hash") or "").strip().casefold() == target:
                    return task
            for start in range(6, total_pages + 1, SCAN_BATCH):
                end = min(start + SCAN_BATCH - 1, total_pages)
                for p_tasks, _ in self._cached_offline_batch(stat, start, end):
                    for task in p_tasks:
                        if (task.get("info_hash") or "").strip().casefold() == target:
                            return task
        return None

    def forget_scans(self, deleted_hashes=()):
        lowered = {str(h).strip().casefold() for h in (deleted_hashes or ()) if h}
        with self.lock:
            self.scans.clear()
            self.page_scans.clear()
            for h in lowered:
                self.known_tasks.pop(h, None)
            self.scan_epoch += 1

    def _ensure_transfers(self):
        if hasattr(self.cloud, "ensure_transfer_page"):
            try:
                self.cloud.ensure_transfer_page()
            except (client.BrowserUnavailable, OSError):
                pass

    def _offline_nas_states(self, tasks):
        """Return {id(task): 'done' | 'downloading' | 'none' | 'unknown'} for finished tasks in tasks."""
        done_tasks = [task for task in tasks if _offline_state(task) == "done"]
        if not done_tasks:
            return {}
        snap = self.nas.snapshot()
        folder_cids = [
            str(task.get("file_id") or "").strip()
            for task in done_tasks
            if str(task.get("file_category")) == "0" and str(task.get("file_id") or "").strip().lstrip("0").isdigit()
        ]
        resolved = self.nas.resolve_folders(self.cloud, folder_cids) if folder_cids else {}
        states = {}
        for task in done_tasks:
            if str(task.get("file_category")) == "0":
                cid = str(task.get("file_id") or "").strip()
                if cid and cid != "0" and cid.isdigit():
                    if cid in resolved or self.nas.get_cached_folder(cid)[0]:
                        states[id(task)] = snap.folder_state(resolved.get(cid), task.get("name") or "")
                    else:
                        fallback = snap.folder_state(None, task.get("name") or "")
                        states[id(task)] = fallback if fallback == "done" else "unknown"
                else:
                    states[id(task)] = snap.folder_state(None, task.get("name") or "")
            else:
                states[id(task)] = snap.file_state(
                    task.get("pick_code") or "", task.get("name") or "", _number(task.get("size"))
                )
        return states

    def _matches_nas_filter(self, nas_state, nas_filter):
        if nas_filter == "done":
            return nas_state == "done"
        if nas_filter == "missing":
            return nas_state not in ("done", "unknown")
        return True

    def _cached_offline_batch(self, stat, start_page, end_page):
        """Read pages [start_page..end_page] of stat, caching each page for SCAN_SECONDS."""
        now = self.clock()
        with self.lock:
            epoch = self.scan_epoch
            cached = {}
            missing = []
            for p in range(start_page, end_page + 1):
                entry = self.page_scans.get((stat, p))
                if entry and now - entry[0] < SCAN_SECONDS:
                    cached[p] = (entry[1], entry[2])
                else:
                    missing.append(p)
        if missing:
            results = self.cloud.offline_lists([(stat, p) for p in missing])
            fetched_at = self.clock()
            all_fetched = []
            with self.lock:
                for p, res in zip(missing, results):
                    items = list(res.get("tasks") or [])
                    all_fetched.extend(items)
                    pages = int(res.get("page_count") or 0) or -(-int(res.get("count") or 0) // OFFLINE_PAGE)
                    pages = min(max(pages, 1), SCAN_PAGES)
                    cached[p] = (items, pages)
                    if self.scan_epoch == epoch:
                        self.page_scans[(stat, p)] = (fetched_at, items, pages)
            self._remember_tasks(all_fetched)
        return [cached[p] for p in range(start_page, end_page + 1) if p in cached]

    def _filter_offline_by_nas(self, state, nas_filter, page, words=""):
        """Filter finished cloud tasks by NAS status ('missing' or 'done'), composable with q and page."""
        stat = OFFLINE_LISTS.get(state, client.DONE) if state in ("done", "all") else client.DONE
        if words.strip():
            q = links.search_query(words)
            raw = [t for t in self.search_offline(OFFLINE_LISTS.get(state, 0), q) if _offline_state(t) == "done"]
            matched = []
            nas_map = {}
            for idx in range(0, len(raw), OFFLINE_PAGE):
                chunk = raw[idx:idx + OFFLINE_PAGE]
                chunk_states = self._offline_nas_states(chunk)
                for task in chunk:
                    st = chunk_states.get(id(task), "none")
                    if self._matches_nas_filter(st, nas_filter):
                        matched.append(task)
                        nas_map[id(task)] = st
            shown = matched[(page - 1) * OFFLINE_PAGE:page * OFFLINE_PAGE]
            return shown, nas_map, {
                "count": len(matched),
                "q": q,
                "nas": nas_filter,
                "has_more": page * OFFLINE_PAGE < len(matched),
            }

        need = page * OFFLINE_PAGE + 1
        matched = []
        nas_map = {}
        seen_hashes = set()
        uncached_probes = 0
        current_page = 1
        total_pages = 1
        exhausted = True

        first_batch = self._cached_offline_batch(stat, 1, 1)
        if first_batch:
            first_tasks, total_pages = first_batch[0]
            pages_to_process = [(1, first_tasks)]
        else:
            pages_to_process = []

        while current_page <= total_pages:
            if not pages_to_process:
                batch_end = min(current_page + SCAN_BATCH - 1, total_pages)
                fetched = self._cached_offline_batch(stat, current_page, batch_end)
                pages_to_process = list(zip(range(current_page, current_page + len(fetched)), (pair[0] for pair in fetched)))
                if not pages_to_process:
                    break
            p_num, p_tasks = pages_to_process.pop(0)
            current_page = p_num + 1
            unique_tasks = []
            for task in p_tasks:
                if _offline_state(task) != "done":
                    continue
                key = task.get("info_hash") or id(task)
                if key in seen_hashes:
                    continue
                seen_hashes.add(key)
                unique_tasks.append(task)
                if str(task.get("file_category")) == "0":
                    cid = str(task.get("file_id") or "").strip()
                    if cid and cid != "0" and cid.isdigit() and not self.nas.get_cached_folder(cid)[0]:
                        uncached_probes += 1
            chunk_states = self._offline_nas_states(unique_tasks)
            for task in unique_tasks:
                st = chunk_states.get(id(task), "none")
                if self._matches_nas_filter(st, nas_filter):
                    matched.append(task)
                    nas_map[id(task)] = st
            if current_page <= total_pages:
                if len(matched) >= need:
                    exhausted = False
                    break
                if uncached_probes >= MAX_SCAN_FOLDER_PROBES and len(matched) > 0:
                    exhausted = False
                    break

        shown = matched[(page - 1) * OFFLINE_PAGE:page * OFFLINE_PAGE]
        has_more = len(matched) > page * OFFLINE_PAGE or not exhausted
        extra = {"count": len(matched), "nas": nas_filter, "has_more": has_more}
        if not exhausted:
            extra["partial"] = True
        return shown, nas_map, extra

    def _annotate_listing(self, listing):
        """Attach items[].nas ('done', 'downloading', 'none', or 'unknown') to drive/search/share listings."""
        items = listing.get("items") if isinstance(listing, dict) else None
        if not items:
            return listing
        snap = self.nas.snapshot()
        is_share = listing.get("kind") == "share"
        uncached = []
        for item in items:
            if not item.get("is_dir"):
                item["nas"] = snap.file_state("" if is_share else (item.get("pc") or ""),
                                              item.get("name") or "", _number(item.get("size")))
            elif is_share:
                item["nas"] = snap.folder_state(None, item.get("name") or "")
            else:
                cid = str(item.get("cid") or "").strip()
                hit, top = self.nas.get_cached_folder(cid)
                if hit:
                    item["nas"] = snap.folder_state(top, item.get("name") or "")
                else:
                    uncached.append(item)
        if uncached:
            inline = uncached[:INLINE_FOLDER_PROBES]
            rest = uncached[INLINE_FOLDER_PROBES:]
            resolved = self.nas.resolve_folders(self.cloud, [it.get("cid") for it in inline])
            for item in inline:
                cid = str(item.get("cid") or "").strip()
                if cid in resolved or self.nas.get_cached_folder(cid)[0]:
                    item["nas"] = snap.folder_state(resolved.get(cid), item.get("name") or "")
                else:
                    item["nas"] = "unknown"
            for item in rest:
                item["nas"] = "unknown"
        return listing

    def search_offline(self, stat, q):
        """Tasks whose name contains q, ignoring case, or whose info_hash is q."""
        words = q.casefold()
        return [task for task in self._scan(stat)
                if words in (task.get("name") or "").casefold() or words == (task.get("info_hash") or "").casefold()]

    def check_login(self, header, address):
        """Return None when authorized, else the HTTP status to send."""
        now = self.clock()
        with self.lock:
            recent = [moment for moment in self.failures.get(address, []) if now - moment < FAILURE_WINDOW]
            self.failures[address] = recent
            if len(recent) >= FAILURE_LIMIT:
                return HTTPStatus.TOO_MANY_REQUESTS
            # Verified headers are cached as digests so polling does not rerun PBKDF2.
            digest = hashlib.sha256((header or "").encode()).hexdigest()
            if digest in self.accepted:
                return None
        user, password = "", ""
        if (header or "").startswith("Basic "):
            try:
                user, _, password = base64.b64decode(header[6:], validate=True).decode().partition(":")
            except (ValueError, UnicodeDecodeError):
                pass
        valid = hmac.compare_digest(user.encode(), self.user.encode()) & auth.verify(password, self.encoded)
        with self.lock:
            if valid:
                if len(self.accepted) > 32:
                    self.accepted.clear()
                self.accepted.add(digest)
                return None
            self.failures[address].append(now)
        return HTTPStatus.UNAUTHORIZED

    def get(self, path, query):
        if path == "/api/status":
            return {**self.cloud.status(), "version": VERSION,
                    "auto_single": bool(getattr(self.watcher, "auto_single", True))}
        if path == "/api/settings":
            return {"auto_single": bool(getattr(self.watcher, "auto_single", True))}
        if path == "/api/endpoints":
            return apidocs.reference()
        if path == "/openapi.json":
            return apidocs.openapi()
        if path == "/api/offline":
            page = max(1, min(int((query.get("page") or ["1"])[0]), SCAN_PAGES))
            words = (query.get("q") or [""])[0]
            nas_filter = (query.get("nas") or [""])[0].strip()
            if nas_filter not in ("", "all", "missing", "done"):
                raise ValueError("nas 只能是 all、missing 或 done")
            # page on its own keeps paging the unfiltered list, as older clients do.
            default_state = "done" if nas_filter in ("missing", "done") else ("all" if page > 1 or words.strip() else "recent")
            state = (query.get("state") or [default_state])[0]
            if state not in OFFLINE_LISTS and state != "recent":
                raise ValueError("state 只能是 recent、running、failed、done 或 all")
            if nas_filter in ("missing", "done"):
                tasks, nas_states, extra = self._filter_offline_by_nas(state, nas_filter, page, words)
            elif words.strip():
                q = links.search_query(words)
                matches = self.search_offline(OFFLINE_LISTS.get(state, 0), q)  # recent searches every task
                tasks = matches[(page - 1) * OFFLINE_PAGE:page * OFFLINE_PAGE]
                nas_states = self._offline_nas_states(tasks)
                extra = {"count": len(matches), "q": q}
                if nas_filter == "all":
                    extra["nas"] = "all"
            elif state == "recent":
                results = self.cloud.offline_lists([(OFFLINE_LISTS[name], 1) for name in RECENT])
                # A task that finishes between the requests keeps its later state.
                latest = {task.get("info_hash") or id(task): task for result in results for task in result.get("tasks") or []}
                tasks = sorted(latest.values(), key=lambda task: -_number(task.get("add_time")))
                nas_states = self._offline_nas_states(tasks)
                counts = {name: int(result.get("count") or 0) for name, result in zip(RECENT, results)}
                extra = {"count": sum(counts.values()), "counts": counts}
            else:
                result = self.cloud.offline_tasks(page, OFFLINE_LISTS[state])
                tasks, extra = result.get("tasks") or [], {"count": int(result.get("count") or 0)}
                nas_states = self._offline_nas_states(tasks)
                if nas_filter == "all":
                    extra["nas"] = "all"
            self._remember_tasks(tasks)
            watched = {task["hash"]: task["status"] for task in self.watcher.snapshot()}
            return {"tasks": [offline_view(task, watched.get(task.get("info_hash")), nas_states.get(id(task)))
                              for task in tasks], **extra}
        if path == "/api/offline/content":
            order = _query_order(query)
            task = self._find_offline_task(links.task_hash((query.get("hash") or [""])[0]))
            if task is None:
                raise ValueError("最近的云下载任务里找不到它")
            listing = self._annotate_listing(self.cloud.offline_content(task, order))
            nas_states = self._offline_nas_states([task])
            listing["task"] = offline_view(task, nas_state=nas_states.get(id(task)))
            return listing
        if path == "/api/transfers":
            try:
                live = self.cloud.transfers()
            except (client.BrowserUnavailable, RuntimeError, OSError):
                live = None
            try:
                rows = history.recent_downloads(self.profile_dir, limit=100)
            except (sqlite3.Error, OSError):
                rows = []  # Rotating history must not break a working native list.
            written = self._measure(rows)
            if live is not None:
                return transfers_view(live_transfers(live, rows, written), True)
            return transfers_view([history_transfer(row, index, *written.get(str(row.get("id")), (None, 0.0)))
                                   for index, row in enumerate(rows)], False)
        if path == "/api/local":
            limit = max(1, min(int((query.get("limit") or ["30"])[0]), 500))
            rows = history.recent_downloads(self.profile_dir, limit=limit)
            return {"downloads": [{**row, "exists": os.path.isfile(row["path"])} for row in rows]}
        if path == "/api/watch":
            return {"tasks": self.watcher.snapshot()}
        if path == "/api/search":
            q = links.search_query((query.get("q") or [""])[0])
            return self._annotate_listing(self.cloud.search_drive(q, links.offset((query.get("offset") or ["0"])[0]),
                                                                  links.folder_id((query.get("cid") or ["0"])[0])))
        if path == "/api/play":
            cid = (query.get("cid") or [""])[0]
            if cid:
                cid = links.folder_id(cid)
                return {"cid": cid, "videos": self.cloud.folder_videos(cid)}
            return self.player.info(links.pick_code((query.get("pc") or [""])[0]))
        raise NotFound

    def stream(self, path, range_header=None):
        """A playback resource: ("playlist", bytes) or ("upstream", play.Upstream)."""
        match = PLAY_PATH.fullmatch(path)
        if not match:
            raise NotFound
        pc, master, variant, segment_variant, segment, whole = match.groups()
        if master:
            return "playlist", self.player.master(pc)
        if variant is not None:
            return "playlist", self.player.variant(pc, int(variant))
        if segment is not None:
            return "upstream", self.player.segment(pc, int(segment_variant), int(segment), range_header)
        return "upstream", self.player.file(pc, range_header)

    def _share(self, body, cid="", offset=0):
        code = body.get("receive_code")
        share_code, receive_code, page = links.share_link(_text(body.get("url") or body.get("text")),
                                                          code if isinstance(code, str) else "")
        listing = self.cloud.browse_share(share_code, receive_code, cid, offset)
        listing["share"] = {"url": page, "receive_code": receive_code}
        return listing

    def post(self, path, body):
        if path == "/api/settings":
            if "auto_single" in body:
                if not isinstance(body["auto_single"], bool):
                    raise ValueError("auto_single 必须是布尔值")
                self.watcher.set_auto_single(body["auto_single"])
            return {"auto_single": bool(getattr(self.watcher, "auto_single", True))}
        if path == "/api/offline":
            urls = links.offline_links(_text(body.get("links")))
            to_nas = bool(body.get("to_nas"))
            single_opt = body.get("single_to_nas")
            if single_opt is not None and not isinstance(single_opt, bool):
                raise ValueError("single_to_nas 必须是布尔值")
            default_single = bool(getattr(self.watcher, "auto_single", True))
            auto_single = False if to_nas else (default_single if single_opt is None else single_opt)
            result = self.cloud.add_offline(urls)
            added = [item for item in result.get("result") or [] if item.get("state")]
            failed = [{"url": item.get("url", ""), "error": item.get("error_msg") or item.get("error") or "失败",
                       "hash": item.get("info_hash") or ""}
                      for item in result.get("result") or [] if not item.get("state")]
            if to_nas:
                self.watcher.watch(added)
            elif auto_single and added:
                self.watcher.watch(added, mode="single")
            self.forget_scans()
            return {"added": len(added) if result.get("result") else len(urls), "failed": failed,
                    "to_nas": to_nas, "auto_single": auto_single,
                    "tasks": [{"hash": item["info_hash"], "name": item.get("name") or item.get("url", "")}
                              for item in added if item.get("info_hash")]}
        if path == "/api/inspect":
            text = _text(body.get("text")).strip()
            if not text:
                raise ValueError("请粘贴链接，或填写网盘路径")
            kind = links.detect(text)
            if kind == "links":
                return {"kind": "links", "links": links.offline_links(text)}
            if kind == "path":
                return self._annotate_listing(
                    self.cloud.open_path(links.drive_path(text), links.drive_order(body.get("sort"), body.get("asc")))
                )
            return self._annotate_listing(self._share({"url": text, "receive_code": body.get("receive_code")}))
        if path == "/api/browse":
            if body.get("kind") == "nas":
                raw_folders = body.get("folders")
                if not isinstance(raw_folders, list) or not (0 < len(raw_folders) <= MAX_NAS_BATCH):
                    raise ValueError(f"folders 必须是 1–{MAX_NAS_BATCH} 项的列表")
                cids = []
                names = {}
                for entry in raw_folders:
                    if isinstance(entry, dict):
                        cid = links.folder_id(entry.get("cid"))
                        name = str(entry.get("name") or "")
                    else:
                        cid = links.folder_id(entry)
                        name = ""
                    if cid == "0":
                        raise ValueError("目录 ID 无效")
                    cids.append(cid)
                    names[cid] = name
                snap = self.nas.snapshot()
                resolved = self.nas.resolve_folders(self.cloud, cids)
                return {
                    "kind": "nas",
                    "folders": {cid: snap.folder_state(resolved.get(cid), names.get(cid, "")) for cid in dict.fromkeys(cids)},
                }
            start = links.offset(body.get("offset"))
            if body.get("kind") == "share":
                return self._annotate_listing(self._share(body, links.folder_id(body.get("cid"), share=True), start))
            return self._annotate_listing(
                self.cloud.browse_drive(links.folder_id(body.get("cid", "0")), start,
                                        links.drive_order(body.get("sort"), body.get("asc")))
            )
        if path == "/api/download":
            if "items" in body:
                items = links.picked_items(body["items"])
            else:
                items = [self.cloud.resolve(links.drive_path(_text(body.get("path"))))]
            self.cloud.download(items)
            self.nas.invalidate()
            self._ensure_transfers()
            return {"count": len(items), "names": [item["n"] for item in items][:20],
                    "name": items[0]["n"], "is_dir": items[0]["is_dir"]}
        if path == "/api/delete":
            ids = links.file_ids(body.get("ids"))
            pid = body.get("pid")
            pid = pid if isinstance(pid, str) and pid.isdigit() else ""
            self.cloud.delete_files(ids, pid)
            self.nas.evict_folders([*ids, pid] if pid else ids)
            return {"count": len(ids)}
        if path == "/api/offline/delete":
            hashes = links.task_hashes(body.get("hashes"))
            self.cloud.delete_offline(hashes, bool(body.get("files")))
            self.forget_scans(hashes)
            return {"count": len(hashes), "files": bool(body.get("files")), "forgotten": self.watcher.forget(hashes)}
        if path == "/api/local/delete":
            result = delete_local(self.profile_dir, links.download_ids(body.get("ids")), self.download_root)
            self.nas.invalidate()
            return result
        if path == "/api/share":
            code = body.get("receive_code")
            share_code, receive_code, page = links.share_link(_text(body.get("url")), code if isinstance(code, str) else "")
            items = links.picked_items(body["items"], share=True) if "items" in body else None
            names = self.cloud.share(share_code, receive_code, page, items)
            self.nas.invalidate()
            self._ensure_transfers()
            return {"count": len(names), "names": names[:20]}
        raise NotFound


def handler_for(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "115-download-api"
        sys_version = ""
        # Keep-alive: a player (or PMC's connection pool) fetches segment after segment over one connection instead of
        # opening a new one each time. Every response has a Content-Length, or closes the connection when it can't.
        protocol_version = "HTTP/1.1"
        timeout = 300                  # idle keep-alive connections (and stalled sends) give up after this long

        def log_message(self, format, *args):
            pass

        def send(self, status, body, content_type="application/json; charset=utf-8", extra=None):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            for name, value in {**HEADERS, **(extra or {}), "Content-Type": content_type}.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            if self.close_connection and self.request_version == "HTTP/1.1":
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def authorized(self):
            status = app.check_login(self.headers.get("Authorization"), self.client_address[0])
            if status is None:
                return True
            self.send(status, {"error": "需要登录" if status == HTTPStatus.UNAUTHORIZED else "失败次数过多，请稍后再试"},
                      extra={"WWW-Authenticate": 'Basic realm="115 downloads", charset="UTF-8"'})
            return False

        def dispatch(self, action):
            try:
                self.send(HTTPStatus.OK, action())
            except Exception as error:
                self.fail(error)

        def fail(self, error):
            if isinstance(error, NotFound):
                self.send(HTTPStatus.NOT_FOUND, {"error": "不存在的接口"})
                return
            if isinstance(error, play.Missing):
                self.send(HTTPStatus.NOT_FOUND, {"error": str(error)})
                return
            for kind, status in ERRORS:
                if isinstance(error, kind):
                    self.send(status, {"error": str(error)})
                    return
            print(f"Download API error: {type(error).__name__}: {error}", flush=True)
            self.send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "内部错误"})

        def play(self, path):
            try:
                kind, result = app.stream(path, self.headers.get("Range"))
            except Exception as error:
                self.fail(error)
                return
            if kind == "playlist":
                self.send(HTTPStatus.OK, result, play.PLAYLIST_TYPE)
                return
            self.send_response(result.status)
            for name, value in {**HEADERS, **result.headers}.items():
                self.send_header(name, value)
            if "Content-Length" not in result.headers:
                self.close_connection = True       # the body ends where the connection does
                self.send_header("Connection", "close")
            self.end_headers()
            try:
                for chunk in result.chunks():
                    self.wfile.write(chunk)
            except OSError:
                # The player seeked or closed (or stopped reading for too long); chunks() closes the upstream response.
                self.close_connection = True

        def do_GET(self):
            if not self.authorized():
                return
            url = urlsplit(self.path)
            if url.path == "/115dl.py":
                self.send(HTTPStatus.OK, (STATIC.parent / "cli.py").read_bytes(), "text/x-python; charset=utf-8",
                          {"Content-Disposition": 'attachment; filename="115dl.py"'})
                return
            if url.path == "/agent.md":
                self.send(HTTPStatus.OK, apidocs.agent_guide().encode(), "text/markdown; charset=utf-8")
                return
            if url.path in FILES:
                name, content_type = FILES[url.path]
                self.send(HTTPStatus.OK, (STATIC / name).read_bytes(), content_type)
                return
            if url.path.startswith("/api/play/"):
                self.play(url.path)
                return
            self.dispatch(lambda: app.get(url.path, parse_qs(url.query)))

        def do_POST(self):
            # Until the body has been read, the rest of it would be taken for the next request on this connection.
            keep_alive = not self.close_connection
            self.close_connection = True
            if not self.authorized():
                return
            # A browser can attach cached Basic credentials to cross-site form posts.
            # JSON bodies and an Origin check keep other sites from adding downloads.
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                self.send(HTTPStatus.FORBIDDEN, {"error": "拒绝跨站请求"})
                return
            if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                self.send(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "请求体必须是 JSON"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = MAX_BODY + 1
            if length > MAX_BODY:
                self.send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "请求内容过大"})
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                self.send(HTTPStatus.BAD_REQUEST, {"error": "无效的 JSON"})
                return
            self.close_connection = not keep_alive or bool(self.headers.get("Transfer-Encoding"))
            self.dispatch(lambda: app.post(urlsplit(self.path).path, body))

    return Handler


def main():
    user, encoded = auth.load(Path(os.environ.get("RUNTIME_DIR", "/run/115")) / "api-auth")
    profile = os.environ.get("PROFILE_DIR_IN_CONTAINER", "/etc/115")
    cloud = client.Cloud115(port=int(os.environ.get("BROWSER_DEBUG_PORT", "9222")))
    watcher = jobs.Watcher(cloud, Path(profile) / "115-downloads.json")
    threading.Thread(target=watcher.run_forever, name="offline-watcher", daemon=True).start()
    if os.environ.get("KEEP_115_LOGIN", "true") == "true":
        keeper = session.SessionKeeper(cloud, Path(profile) / "115-session.json")
        threading.Thread(target=keeper.run_forever, name="session-keeper", daemon=True).start()
    port = int(os.environ.get("DOWNLOAD_API_PORT", "1151"))
    server = ThreadingHTTPServer(("0.0.0.0", port), handler_for(App(cloud, watcher, user, encoded, profile)))
    server.daemon_threads = True
    print(f"Download API listening on port {port}.", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
