"""Send finished offline (cloud) downloads on to the NAS through the browser.

The watch list lives in the profile volume so it survives container rebuilds.
115 offline task status: -1 failed, 0 stopped, 1 downloading, 2 finished.
"""
import json
import os
from pathlib import Path
import threading
import time

WAITING, SENT, FAILED = "等待云下载完成", "已开始下载到 NAS", "云下载失败"
MAX_PAGES = 5
KEEP_SECONDS = 7 * 86400
# 115 finishes files it already has within seconds, so new tasks are checked often for a while.
FAST_INTERVAL, FAST_SECONDS = 10, 600


def _env_bool(name, default=True):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


class Watcher:
    def __init__(self, cloud, path, interval=60, clock=time.time, log=print, auto_single=None):
        self.cloud, self.path, self.interval, self.clock, self.log = cloud, Path(path), interval, clock, log
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.wake = threading.Event()
        self.recent = None
        self._auto_single = _env_bool("AUTO_DOWNLOAD_SINGLE", True) if auto_single is None else bool(auto_single)
        self.items = self._load(override_auto_single=auto_single)

    def _load(self, override_auto_single=None):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, AttributeError):
            return {}
        if not isinstance(data, dict):
            return {}
        settings = data.get("settings")
        if override_auto_single is None and isinstance(settings, dict) and isinstance(settings.get("auto_single"), bool):
            self._auto_single = settings["auto_single"]
        tasks = data.get("tasks") or {}
        if not isinstance(tasks, dict):
            return {}
        return {key: value for key, value in tasks.items() if isinstance(value, dict) and "status" in value}

    def _save(self):
        payload = {"settings": {"auto_single": self._auto_single}, "tasks": self.items}
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(self.path)

    @property
    def auto_single(self):
        with self.lock:
            return self._auto_single

    def set_auto_single(self, enabled):
        enabled = bool(enabled)
        with self.lock:
            self._auto_single = enabled
            if not enabled:
                for key in [k for k, v in self.items.items()
                            if v.get("status") == WAITING and v.get("mode") == "single"]:
                    del self.items[key]
            self._save()
        return enabled

    def watch(self, added, mode="all"):
        """added: offline add results with info_hash; mode is 'all' or 'single'."""
        if mode not in ("all", "single"):
            raise ValueError("未知的自动下载模式")
        now = int(self.clock())
        with self.lock:
            for task in added:
                info_hash = task.get("info_hash")
                if not info_hash:
                    continue
                existing = self.items.get(info_hash)
                keep_all = mode == "all" or (existing and existing.get("status") == WAITING and existing.get("mode", "all") == "all")
                entry = {"name": task.get("name") or task.get("url", ""),
                         "url": task.get("url", ""), "added": now, "status": WAITING}
                if not keep_all:
                    entry["mode"] = "single"
                self.items[info_hash] = entry
            self._save()
        self.recent = now
        self.wake.set()

    def forget(self, hashes):
        """Stop watching tasks that were deleted; returns how many were being watched."""
        with self.lock:
            removed = [key for key in hashes if self.items.pop(key, None) is not None]
            if removed:
                self._save()
        return len(removed)

    def delay(self):
        recent = self.recent is not None and self.clock() - self.recent < FAST_SECONDS
        return FAST_INTERVAL if recent else self.interval

    def snapshot(self):
        with self.lock:
            return [{"hash": key, **value} for key, value in
                    sorted(self.items.items(), key=lambda pair: -pair[1].get("added", 0))]

    def _resolve_targets(self, task, target, mode):
        if mode != "single":
            return [target]
        if not target["is_dir"]:
            return [target]
        file_id = str(task.get("file_id") or "")
        if file_id and hasattr(self.cloud, "browse_drive"):
            listing = self.cloud.browse_drive(file_id)
            items = listing.get("items") or []
            if not listing.get("truncated") and len(items) == 1 and not items[0].get("is_dir") and items[0].get("pc"):
                return [{"n": items[0]["name"], "pc": items[0]["pc"], "is_dir": False}]
        return None

    def tick(self):
        now = self.clock()
        with self.lock:
            auto_single = self._auto_single
            waiting = {key: dict(value) for key, value in self.items.items() if value["status"] == WAITING}
            expired = [key for key, value in self.items.items()
                       if value["status"] != WAITING and now - value.get("added", now) > KEEP_SECONDS]
            for key in expired:
                del self.items[key]
            if expired:
                self._save()
        if not waiting:
            return
        found = self.cloud.offline_find(set(waiting), MAX_PAGES)
        updates = {}
        dropped = set()
        for key, item in waiting.items():
            mode = item.get("mode") or "all"
            if mode == "single" and not auto_single:
                dropped.add(key)
                continue
            task = found.get(key)
            if task is None:
                if now - item["added"] > KEEP_SECONDS:
                    if mode == "single":
                        dropped.add(key)
                    else:
                        updates[key] = dict(item, status=FAILED, message="云下载列表里已找不到这个任务")
                continue
            item["name"] = task.get("name") or item["name"]
            status = int(task.get("status") or 0)
            if status == -1:
                if mode == "single":
                    dropped.add(key)
                else:
                    updates[key] = dict(item, status=FAILED)
            elif status == 2 and str(task.get("move")) == "-1":
                if mode == "single":
                    dropped.add(key)
                else:
                    updates[key] = dict(item, status=FAILED, message="文件转存到网盘失败")
            elif status == 2:
                # Finished tasks may still be moving into the drive; retry until the file appears.
                target = self.cloud.offline_result(task)
                if target:
                    chosen = self._resolve_targets(task, target, mode)
                    if chosen is None:
                        dropped.add(key)
                    else:
                        self.cloud.download(chosen)
                        if hasattr(self.cloud, "ensure_transfer_page"):
                            try:
                                self.cloud.ensure_transfer_page()
                            except Exception:
                                pass
                        updates[key] = dict(item, status=SENT, sent=int(now))
                        self.log(f"Offline task finished; NAS download started: {chosen[0]['n']}", flush=True)
        if updates or dropped:
            with self.lock:
                for key in dropped:
                    if self.items.get(key, {}).get("status") == WAITING:
                        del self.items[key]
                for key, value in updates.items():
                    if key in self.items:
                        self.items[key] = value
                self._save()

    def run_forever(self):
        while not self.stopped.is_set():
            self.wake.wait(self.delay())
            self.wake.clear()
            if self.stopped.is_set():
                return
            try:
                self.tick()
            except Exception as error:  # A failed poll must not stop later polls.
                self.log(f"Offline watcher: {type(error).__name__}: {error}", flush=True)
