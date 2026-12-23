"""Track which 115 files and folders are already on the NAS or downloading to it.

A single file counts as downloaded when its 115 pick_code is in HistoryEx with its
target file still on disk, or when a completed file in the NAS download directory
matches its name and byte size. A folder counts as downloaded when the largest file
inside its directory tree is on the NAS.
"""
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import unicodedata
from urllib.parse import urlsplit

SNAPSHOT_TTL = 5.0
NEGATIVE_FOLDER_TTL = 120.0
MAX_CACHED_FOLDERS = 10000
FOLDER_CACHE_VERSION = 3
LARGE_SIZE_MATCH_MIN = 20 * 1024 * 1024  # 20 MiB: exact byte-size fallback for truncated/renamed videos
_CHROME_PART = re.compile(r"^(.+)\.115chrome_\d+_\d+$", re.IGNORECASE)
_DUP_SUFFIX = re.compile(r"\s*\(\d+\)(?=\.[^./\\]+$)")
_FS_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_SPACES = re.compile(r"\s+")
_TEMP_SUFFIXES = (".crdownload", ".cfg", ".part", ".tmp")


def _normalize_name(name):
    return unicodedata.normalize("NFC", str(name or "")).strip().casefold()


def _canonical_name(name):
    norm = unicodedata.normalize("NFC", str(name or "")).strip()
    if not norm:
        return ""
    norm = _FS_UNSAFE.sub("_", norm)
    norm = _SPACES.sub(" ", norm).strip(" .")
    return norm.casefold()


def _extract_pick_code(url):
    if not url:
        return ""
    segments = [seg for seg in urlsplit(url).path.split("/") if seg]
    if len(segments) >= 2 and segments[0] == "file" and segments[1].isalnum():
        return segments[1]
    return ""


def _partial_target_name(filename):
    if filename.lower().endswith(".crdownload"):
        return filename[:-11]
    match = _CHROME_PART.match(filename)
    return match.group(1) if match else ""


def _is_temp_file(filename):
    lower = filename.lower()
    return ".115chrome_" in lower or lower.endswith(_TEMP_SUFFIXES)


class NasSnapshot:
    def __init__(
        self,
        done_pcs,
        downloading_pcs,
        done_name_sizes,
        done_names,
        downloading_names,
        non_empty_dirs,
        done_canon_sizes=None,
        done_large_sizes=None,
    ):
        self.done_pcs = done_pcs
        self.downloading_pcs = downloading_pcs
        self.done_name_sizes = done_name_sizes
        self.done_names = done_names
        self.downloading_names = downloading_names
        self.non_empty_dirs = non_empty_dirs
        self.done_canon_sizes = done_canon_sizes if done_canon_sizes is not None else set()
        self.done_large_sizes = done_large_sizes if done_large_sizes is not None else set()

    def file_state(self, pc="", name="", size=0):
        """Return 'done', 'downloading', or 'none' for a single 115 file."""
        clean_pc = (pc or "").strip()
        low_name = _normalize_name(name)
        canon_name = _canonical_name(name)
        try:
            byte_size = max(0, int(size or 0))
        except (TypeError, ValueError):
            byte_size = 0
        if clean_pc and clean_pc in self.done_pcs:
            return "done"
        if (clean_pc and clean_pc in self.downloading_pcs) or (low_name and low_name in self.downloading_names):
            return "downloading"
        if low_name:
            if byte_size > 0 and (low_name, byte_size) in self.done_name_sizes:
                return "done"
            if byte_size > 0 and canon_name and (canon_name, byte_size) in self.done_canon_sizes:
                return "done"
            if byte_size == 0 and low_name in self.done_names:
                return "done"
        if byte_size >= LARGE_SIZE_MATCH_MIN and byte_size in self.done_large_sizes:
            return "done"
        return "none"

    def folder_state(self, top, folder_name=""):
        """Return 'done', 'downloading', or 'none' for a folder given its largest file info."""
        if isinstance(top, dict) and (top.get("pc") or top.get("n")):
            return self.file_state(top.get("pc", ""), top.get("n", ""), top.get("s", 0))
        low_dir = _normalize_name(folder_name)
        canon_dir = _canonical_name(folder_name)
        if (low_dir and low_dir in self.non_empty_dirs) or (canon_dir and canon_dir in self.non_empty_dirs):
            return "done"
        return "none"


def build_snapshot(profile_dir, download_root):
    done_pcs = set()
    downloading_pcs = set()
    done_name_sizes = set()
    done_canon_sizes = set()
    done_large_sizes = set()
    done_names = set()
    downloading_names = set()
    downloading_paths = set()
    non_empty_dirs = set()
    disk_paths = set()

    history_rows = []
    if profile_dir:
        database = next((path for path in (Path(profile_dir) / "Default/HistoryEx",
                                           Path(profile_dir) / "Default/History") if path.is_file()), None)
        if database is not None:
            try:
                conn = sqlite3.connect(f"file:{database}?mode=ro&immutable=1", uri=True)
                try:
                    try:
                        history_rows = conn.execute(
                            "SELECT d.target_path, d.total_bytes, d.state, u.url "
                            "FROM downloads d LEFT JOIN downloads_url_chains u ON u.id = d.id "
                            "WHERE d.state IN (0, 1)"
                        ).fetchall()
                    except sqlite3.OperationalError:
                        history_rows = conn.execute(
                            "SELECT target_path, total_bytes, state, '' FROM downloads WHERE state IN (0, 1)"
                        ).fetchall()
                finally:
                    conn.close()
            except (sqlite3.Error, OSError):
                history_rows = []

    for target_path, _total_bytes, state, url in history_rows:
        if state != 0:
            continue
        pc = _extract_pick_code(url)
        target = target_path or ""
        name = Path(target).name if target else ""
        low = _normalize_name(name)
        if pc:
            downloading_pcs.add(pc)
        if low:
            downloading_names.add(low)
        if target:
            downloading_paths.add(target)

    root = Path(download_root) if download_root else None
    resolved_root = None
    if root is not None:
        try:
            if root.is_dir():
                resolved_root = root.resolve()
        except OSError:
            resolved_root = None

    if resolved_root is not None:
        for current_root, _dirs, files in os.walk(resolved_root):
            rel_parts = ()
            try:
                rel = Path(current_root).relative_to(resolved_root)
                rel_parts = rel.parts
            except ValueError:
                rel_parts = ()
            for fn in files:
                part_base = _partial_target_name(fn)
                if part_base:
                    downloading_names.add(_normalize_name(part_base))
                    continue
                if _is_temp_file(fn):
                    continue
                full_path = os.path.join(current_root, fn)
                if full_path in downloading_paths:
                    continue
                try:
                    if os.path.islink(full_path):
                        target = Path(full_path).resolve()
                        if target == resolved_root or not target.is_relative_to(resolved_root) or not target.is_file():
                            continue
                        sz = target.stat().st_size
                    else:
                        sz = os.stat(full_path).st_size
                except OSError:
                    continue
                if sz <= 0:
                    continue
                disk_paths.add(full_path)
                low = _normalize_name(fn)
                canon = _canonical_name(fn)
                done_name_sizes.add((low, sz))
                done_names.add(low)
                if canon:
                    done_canon_sizes.add((canon, sz))
                if sz >= LARGE_SIZE_MATCH_MIN:
                    done_large_sizes.add(sz)
                dedup_name = _DUP_SUFFIX.sub("", fn)
                if dedup_name != fn:
                    dedup_low = _normalize_name(dedup_name)
                    dedup_canon = _canonical_name(dedup_name)
                    done_name_sizes.add((dedup_low, sz))
                    done_names.add(dedup_low)
                    if dedup_canon:
                        done_canon_sizes.add((dedup_canon, sz))
                for part in rel_parts:
                    p_low = _normalize_name(part)
                    p_canon = _canonical_name(part)
                    if p_low:
                        non_empty_dirs.add(p_low)
                    if p_canon:
                        non_empty_dirs.add(p_canon)

    for target_path, total_bytes, state, url in history_rows:
        if state != 1 or not target_path:
            continue
        pc = _extract_pick_code(url)
        target = target_path
        name = Path(target).name
        low = _normalize_name(name)
        canon = _canonical_name(name)
        on_disk = target in disk_paths
        if not on_disk and resolved_root is not None:
            try:
                cand = Path(target)
                if not cand.is_symlink():
                    real = cand.resolve()
                    on_disk = real != resolved_root and real.is_relative_to(resolved_root) and real.is_file()
            except OSError:
                on_disk = False
        elif not on_disk and resolved_root is None:
            on_disk = os.path.isfile(target)
        if on_disk:
            if pc:
                done_pcs.add(pc)
            if low:
                done_names.add(low)
                try:
                    tb = int(total_bytes or 0)
                except (TypeError, ValueError):
                    tb = 0
                if tb > 0:
                    done_name_sizes.add((low, tb))
                    if canon:
                        done_canon_sizes.add((canon, tb))
                    if tb >= LARGE_SIZE_MATCH_MIN:
                        done_large_sizes.add(tb)

    return NasSnapshot(
        done_pcs,
        downloading_pcs,
        done_name_sizes,
        done_names,
        downloading_names,
        non_empty_dirs,
        done_canon_sizes=done_canon_sizes,
        done_large_sizes=done_large_sizes,
    )


class NasTracker:
    """Cached NAS snapshot + persistent folder-to-largest-file cache."""

    def __init__(self, profile_dir, root_getter, clock=time.monotonic):
        self.profile_dir = Path(profile_dir) if profile_dir else None
        self.cache_file = self.profile_dir / "115-folder-max.json" if self.profile_dir else None
        self.root_getter = root_getter
        self.clock = clock
        self.lock = threading.Lock()
        self._snapshot = None
        self._snapshot_at = 0.0
        self._folders = {}          # cid -> {"pc": str, "n": str, "s": int, "t": int}
        self._empty_folders = {}    # cid -> monotonic timestamp
        self._load_folders()

    def _load_folders(self):
        if not self.cache_file or not self.cache_file.is_file():
            return
        try:
            raw = json.loads(self.cache_file.read_text(encoding="utf-8"))
            # Ignore unversioned v1 cache files (which could hold alphabetical first files from aps limit=1).
            if isinstance(raw, dict) and raw.get("_v") == FOLDER_CACHE_VERSION and isinstance(raw.get("folders"), dict):
                for cid, info in raw["folders"].items():
                    if isinstance(cid, str) and cid.isdigit() and isinstance(info, dict) and (info.get("pc") or info.get("n")):
                        self._folders[cid] = {
                            "pc": str(info.get("pc") or ""),
                            "n": str(info.get("n") or ""),
                            "s": max(0, int(info.get("s") or 0)),
                            "t": int(info.get("t") or 0),
                        }
        except (OSError, ValueError, TypeError):
            self._folders = {}

    def _save_folders_unlocked(self):
        if not self.cache_file:
            return
        if len(self._folders) > MAX_CACHED_FOLDERS:
            kept = sorted(self._folders.items(), key=lambda pair: pair[1].get("t", 0), reverse=True)[:MAX_CACHED_FOLDERS]
            self._folders = dict(kept)
        payload = {"_v": FOLDER_CACHE_VERSION, "folders": self._folders}
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self.cache_file)
        except OSError:
            pass

    def invalidate(self):
        with self.lock:
            self._snapshot = None
            self._snapshot_at = 0.0

    def evict_folders(self, cids):
        cleaned = {str(cid) for cid in (cids or ()) if str(cid).isdigit()}
        if not cleaned:
            return
        with self.lock:
            removed = False
            for cid in cleaned:
                if self._folders.pop(cid, None) is not None:
                    removed = True
                self._empty_folders.pop(cid, None)
            if removed:
                self._save_folders_unlocked()

    def snapshot(self):
        now = self.clock()
        with self.lock:
            if self._snapshot is not None and now - self._snapshot_at < SNAPSHOT_TTL:
                return self._snapshot
        built = build_snapshot(self.profile_dir, self.root_getter())
        with self.lock:
            self._snapshot = built
            self._snapshot_at = self.clock()
        return built

    def get_cached_folder(self, cid):
        """Return (found_in_cache: bool, top_dict_or_None)."""
        cid = str(cid or "").strip()
        if not cid or cid == "0" or not cid.isdigit():
            return True, None
        now = self.clock()
        with self.lock:
            if cid in self._folders:
                return True, self._folders[cid]
            empty_at = self._empty_folders.get(cid)
            if empty_at is not None and now - empty_at < NEGATIVE_FOLDER_TTL:
                return True, None
        return False, None

    def resolve_folders(self, cloud, cids):
        """Return {cid: top_dict_or_None} for cids, querying cloud.folder_largest only for uncached ones."""
        unique = []
        result = {}
        seen = set()
        for raw in cids:
            cid = str(raw or "").strip()
            if not cid or cid == "0" or not cid.isdigit() or cid in seen:
                continue
            seen.add(cid)
            hit, info = self.get_cached_folder(cid)
            if hit:
                result[cid] = info
            else:
                unique.append(cid)
        if not unique or cloud is None or not hasattr(cloud, "folder_largest"):
            return result
        try:
            fetched = cloud.folder_largest(unique) or {}
        except Exception:
            return result
        now_mono = self.clock()
        now_epoch = int(time.time())
        changed = False
        with self.lock:
            for cid in unique:
                entry = fetched.get(cid)
                if not isinstance(entry, dict) or not entry.get("ok"):
                    continue
                top = entry.get("top")
                if isinstance(top, dict) and (top.get("pc") or top.get("n")):
                    clean = {
                        "pc": str(top.get("pc") or ""),
                        "n": str(top.get("n") or ""),
                        "s": max(0, int(top.get("s") or 0)),
                        "t": now_epoch,
                    }
                    self._folders[cid] = clean
                    self._empty_folders.pop(cid, None)
                    result[cid] = clean
                    changed = True
                else:
                    self._empty_folders[cid] = now_mono
                    result[cid] = None
            if changed:
                self._save_folders_unlocked()
        return result
