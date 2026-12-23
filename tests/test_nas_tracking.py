import base64
import http.client
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime/downloader"))
import auth  # noqa: E402
import client  # noqa: E402
import nas  # noqa: E402
import server  # noqa: E402
import session  # noqa: E402


class FakeNasCloud:
    def __init__(self, done_pages, folder_tops, listings=None):
        self.done_pages = done_pages
        self.folder_tops = folder_tops
        self.listings = listings or {}
        self.largest_calls = []
        self.transfer_opened = 0

    def offline_lists(self, pairs):
        out = []
        total = sum(len(p) for p in self.done_pages)
        for stat, page in pairs:
            if stat in (client.DONE, 0) and 1 <= page <= len(self.done_pages):
                tasks = self.done_pages[page - 1]
            else:
                tasks = []
            out.append({"state": True, "count": total, "page_count": len(self.done_pages), "tasks": tasks})
        return out

    def offline_tasks(self, page=1, stat=0):
        return self.offline_lists([(stat, page)])[0]

    def folder_largest(self, cids):
        self.largest_calls.append(list(cids))
        return {
            str(cid): {"ok": True, "count": 1 if self.folder_tops.get(str(cid)) else 0, "top": self.folder_tops.get(str(cid))}
            for cid in cids
        }

    def browse_drive(self, cid, offset=0, order=None):
        return json.loads(json.dumps(self.listings.get(str(cid), {"kind": "drive", "cid": str(cid), "items": []})))

    def delete_files(self, ids, pid=""):
        return {"state": True}

    def download(self, items):
        return None

    def ensure_transfer_page(self):
        self.transfer_opened += 1
        return self.transfer_opened == 1

    def find_offline(self, info_hash, pages=5):
        for page in self.done_pages[:pages]:
            for task in page:
                if task.get("info_hash") == info_hash:
                    return task
        return None

    def offline_content(self, task, order=None):
        return {
            "kind": "drive",
            "cid": str(task.get("file_id") or "0"),
            "items": [{"id": "1", "name": task["name"], "pc": task.get("pick_code") or "pcdeep", "is_dir": False, "size": 100, "time": 1, "cid": ""}],
            "result": {"n": task["name"], "pc": task.get("pick_code") or "pcdeep", "is_dir": False},
        }


class DummyWatcher:
    auto_single = True

    def snapshot(self):
        return []


class NasTrackingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile = Path(self.tmp.name) / "profile"
        self.downloads = Path(self.tmp.name) / "Downloads"
        (self.profile / "Default").mkdir(parents=True)
        self.downloads.mkdir(parents=True)

        # Populate NAS disk:
        # - pre_existing.mkv (5000 bytes) exists on disk without HistoryEx
        # - main_feature.mkv (9000 bytes) is the largest file of folder 101 and exists on disk
        # - promo.txt (20 bytes) is a tiny file of folder 102; folder 102's largest file (8000 bytes) is NOT on disk
        # - active.mkv.115chrome_88_0 is currently downloading to NAS
        (self.downloads / "pre_existing.mkv").write_bytes(b"a" * 5000)
        (self.downloads / "main_feature.mkv").write_bytes(b"b" * 9000)
        (self.downloads / "promo.txt").write_bytes(b"c" * 20)
        (self.downloads / "active.mkv.115chrome_88_0").write_bytes(b"d" * 100)
        by_pc_file = self.downloads / "renamed_on_disk.mp4"
        by_pc_file.write_bytes(b"e" * 3000)

        db = self.profile / "Default/HistoryEx"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE downloads (id INTEGER PRIMARY KEY, target_path TEXT, current_path TEXT, "
            "received_bytes INT, total_bytes INT, state INT, start_time INT, end_time INT)"
        )
        conn.execute("CREATE TABLE downloads_url_chains (id INT, chain_index INT, url TEXT)")
        conn.execute("INSERT INTO downloads VALUES (1, ?, ?, 3000, 3000, 1, 10, 20)", (str(by_pc_file), str(by_pc_file)))
        conn.execute("INSERT INTO downloads_url_chains VALUES (1, 0, 'https://115.com/file/pcexact123')")
        conn.execute(
            "INSERT INTO downloads VALUES (2, ?, ?, 100, 7000, 0, 30, 0)",
            (str(self.downloads / "running_by_pc.mkv"), str(self.downloads / "running_by_pc.mkv.crdownload")),
        )
        conn.execute("INSERT INTO downloads_url_chains VALUES (2, 0, 'https://115.com/file/pcrunning9')")
        conn.commit()
        conn.close()

    def test_single_file_and_folder_largest_file_rules_and_persistent_cache(self):
        done_pages = [[
            # 1. Single file matched by HistoryEx pick_code even with different filename
            {"info_hash": "h1" * 20, "name": "original.mp4", "status": 2, "pick_code": "pcexact123",
             "file_category": "1", "size": 3000, "add_time": 106},
            # 2. Single file matched by pre-existing NAS disk filename + size
            {"info_hash": "h2" * 20, "name": "pre_existing.mkv", "status": 2, "pick_code": "pcother1",
             "file_category": "1", "size": 5000, "add_time": 105},
            # 3. Single file not on NAS
            {"info_hash": "h3" * 20, "name": "missing_single.mkv", "status": 2, "pick_code": "pcmiss1",
             "file_category": "1", "size": 4000, "add_time": 104},
            # 4. Folder 101 whose largest file (main_feature.mkv, 9000B) IS on NAS -> treated as done
            {"info_hash": "h4" * 20, "name": "Folder-Done", "status": 2, "pick_code": "pcf101",
             "file_category": "0", "file_id": "101", "size": 9500, "add_time": 103},
            # 5. Folder 102 where only tiny promo.txt is on NAS, largest file (big_miss.mkv, 8000B) is NOT -> none
            {"info_hash": "h5" * 20, "name": "Folder-Missing", "status": 2, "pick_code": "pcf102",
             "file_category": "0", "file_id": "102", "size": 8020, "add_time": 102},
            # 6. Folder 103 whose largest file is currently downloading -> downloading
            {"info_hash": "h6" * 20, "name": "Folder-Running", "status": 2, "pick_code": "pcf103",
             "file_category": "0", "file_id": "103", "size": 7000, "add_time": 101},
        ]]
        folder_tops = {
            "101": {"pc": "pcfeat101", "n": "main_feature.mkv", "s": 9000},
            "102": {"pc": "pcbig102", "n": "big_miss.mkv", "s": 8000},
            "103": {"pc": "pcrunning9", "n": "running_by_pc.mkv", "s": 7000},
        }
        listings = {
            "500": {
                "kind": "drive",
                "cid": "500",
                "items": [
                    {"id": "101", "name": "Folder-Done", "pc": "pcf101", "is_dir": True, "size": 0, "time": 1, "cid": "101"},
                    {"id": "102", "name": "Folder-Missing", "pc": "pcf102", "is_dir": True, "size": 0, "time": 1, "cid": "102"},
                    {"id": "901", "name": "active.mkv", "pc": "pcact", "is_dir": False, "size": 2000, "time": 1, "cid": ""},
                ],
            }
        }
        cloud = FakeNasCloud(done_pages, folder_tops, listings)
        app = server.App(cloud, DummyWatcher(), "115", auth.encode("Check123"), str(self.profile), download_root=self.downloads)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.handler_for(app))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        hdr = {
            "Authorization": "Basic " + base64.b64encode(b"115:Check123").decode(),
            "Content-Type": "application/json",
        }

        def get(path):
            c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
            try:
                c.request("GET", path, headers=hdr)
                r = c.getresponse()
                return r.status, json.loads(r.read().decode())
            finally:
                c.close()

        def post(path, body):
            c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
            try:
                c.request("POST", path, json.dumps(body), headers=hdr)
                r = c.getresponse()
                return r.status, json.loads(r.read().decode())
            finally:
                c.close()

        status, all_done = get("/api/offline?state=done&page=1")
        self.assertEqual(status, 200)
        by_name = {t["name"]: t["nas"] for t in all_done["tasks"]}
        self.assertEqual(by_name, {
            "original.mp4": "done",
            "pre_existing.mkv": "done",
            "missing_single.mkv": "none",
            "Folder-Done": "done",
            "Folder-Missing": "none",
            "Folder-Running": "downloading",
        })
        self.assertEqual(len(cloud.largest_calls), 1, "resolved all 3 folders in one batch call")
        self.assertTrue((self.profile / "115-folder-max.json").is_file(), "folder largest files persisted to disk")

        # Server-side filtering: nas=missing returns non-done tasks (missing_single, Folder-Missing, Folder-Running)
        status, missing = get("/api/offline?state=done&nas=missing")
        self.assertEqual(status, 200)
        self.assertEqual([t["name"] for t in missing["tasks"]], ["missing_single.mkv", "Folder-Missing", "Folder-Running"])
        self.assertEqual(len(cloud.largest_calls), 1, "cached folder largest-file metadata reused with zero extra 115 calls")

        # Server-side filtering: nas=done + q=Folder returns only Folder-Done
        status, done_filtered = get("/api/offline?state=done&nas=done&q=Folder")
        self.assertEqual(status, 200)
        self.assertEqual([t["name"] for t in done_filtered["tasks"]], ["Folder-Done"])

        # Removing main_feature.mkv from NAS disk dynamically flips Folder-Done to 'none' without re-querying 115!
        (self.downloads / "main_feature.mkv").unlink()
        app.nas.invalidate()
        status, after_del = get("/api/offline?state=done&nas=done&q=Folder")
        self.assertEqual((status, after_del["tasks"]), (200, []))
        self.assertEqual(len(cloud.largest_calls), 1)

        # Drive browse annotates folders & active partial downloads, and POST /api/download opens transfer tab
        status, browsed = post("/api/browse", {"kind": "drive", "cid": "500"})
        self.assertEqual(status, 200)
        self.assertEqual({it["name"]: it["nas"] for it in browsed["items"]}, {
            "Folder-Done": "none",
            "Folder-Missing": "none",
            "active.mkv": "downloading",
        })
        status, batch_nas = post("/api/browse", {"kind": "nas", "folders": [{"cid": "102", "name": "Folder-Missing"}]})
        self.assertEqual((status, batch_nas), (200, {"kind": "nas", "folders": {"102": "none"}}))

        self.assertEqual(post("/api/download", {"items": [{"n": "a.mkv", "pc": "pca1", "is_dir": False}]})[0], 200)
        self.assertEqual(cloud.transfer_opened, 1)
        self.assertEqual(get("/api/offline?nas=invalid")[0], 400)

    def test_session_keeper_opens_transfer_page_on_startup_once_logged_in(self):
        pages = []
        created = []

        class StubCloud:
            def _pages(self):
                return pages

            def _json(self, path):
                return {"webSocketDebuggerUrl": "ws://b"}

            def connect(self, url):
                class Conn:
                    def call(self, method, params=None):
                        if method == "Storage.getCookies":
                            return {"cookies": [
                                {"name": k, "value": "v", "domain": ".115.com"} for k in ("CID", "SEID", "UID")
                            ]}
                        if method == "Target.createTarget":
                            created.append(params)
                            pages.append({"type": "page", "url": params["url"], "webSocketDebuggerUrl": "ws://tf"})
                            return {"targetId": "tf"}
                        return {}

                    def close(self):
                        pass

                return Conn()

            ensure_transfer_page = client.Cloud115.ensure_transfer_page

        keeper = session.SessionKeeper(StubCloud(), self.profile / "115-session.json", log=lambda *a, **k: None)
        keeper.tick()
        self.assertEqual(created, [{"url": client.TRANSFER_PAGE, "background": True}])
        keeper.tick()
        self.assertEqual(len(created), 1, "already open transfer page is not duplicated")

    def test_deep_offline_task_beyond_page_5_opens_content_via_cache_and_deep_scan(self):
        pages = [
            [{"info_hash": f"p{p:02d}" + "a" * 37, "name": f"file-{p}.mkv", "status": 2,
              "pick_code": f"pc{p}", "file_category": "1", "size": 100, "add_time": 1000 - p}]
            for p in range(1, 9)
        ]
        deep_hash = pages[7][0]["info_hash"]  # sits on page 8 (> default 5 pages)
        cloud = FakeNasCloud(pages, {})
        self.assertIsNone(cloud.find_offline(deep_hash), "5-page lookup does not reach page 8")
        app = server.App(cloud, DummyWatcher(), "115", auth.encode("Check123"), str(self.profile), download_root=self.downloads)

        # 1. Cold deep lookup scans DONE pages 6..8 and finds the task
        content = app.get("/api/offline/content", {"hash": [deep_hash]})
        self.assertEqual(content["task"]["hash"], deep_hash)
        self.assertEqual(content["items"][0]["name"], "file-8.mkv")

        # 2. Subsequent lookup hits app.known_tasks in memory without scanning again
        cloud.done_pages = []
        cached_content = app.get("/api/offline/content", {"hash": [deep_hash]})
        self.assertEqual(cached_content["task"]["hash"], deep_hash)

    def test_v1_poisoned_folder_cache_discarded_and_chromium_duplicate_filename_matches_size(self):
        # Legacy unversioned v1 cache holding a poisoned small promo file from aps limit=1
        cache_path = self.profile / "115-folder-max.json"
        cache_path.write_text(
            json.dumps({"101": {"pc": "pcsml", "n": "18+promo.mp4", "s": 2001226, "t": 1700000000}}),
            encoding="utf-8",
        )
        # Chromium duplicate download filename on disk: "dup_movie (1).mp4" (6000 bytes)
        (self.downloads / "dup_movie (1).mp4").write_bytes(b"f" * 6000)

        tracker = nas.NasTracker(self.profile, lambda: self.downloads)
        self.assertEqual(tracker.get_cached_folder("101"), (False, None), "unversioned v1 cache must be discarded")

        snap = tracker.snapshot()
        self.assertEqual(snap.file_state("pcunknown", "dup_movie.mp4", 6000), "done")
        self.assertEqual(snap.file_state("pcunknown", "dup_movie.mp4", 6001), "none")

        cloud = FakeNasCloud([], {"101": {"pc": "pcfeat101", "n": "main_feature.mkv", "s": 9000}})
        resolved = tracker.resolve_folders(cloud, ["101"])
        self.assertEqual(resolved["101"]["pc"], "pcfeat101")
        saved = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(saved.get("_v"), nas.FOLDER_CACHE_VERSION)
        self.assertEqual(saved["folders"]["101"]["pc"], "pcfeat101")

        # Reloading from v3 cache keeps the valid entry without hitting cloud again
        reloaded = nas.NasTracker(self.profile, lambda: self.downloads)
        hit, info = reloaded.get_cached_folder("101")
        self.assertTrue(hit)
        self.assertEqual(info["pc"], "pcfeat101")

    def test_v2_cache_invalidated_and_sanitized_nfd_dup_renamed_large_files_and_throttled_unknown(self):
        import unicodedata

        # Legacy v2 cache (built when FOLDER_LARGEST used show_dir=0 and missed nested subdirs) is discarded
        cache_path = self.profile / "115-folder-max.json"
        cache_path.write_text(
            json.dumps({"_v": 2, "folders": {"201": {"pc": "pcsml", "n": "cover.jpg", "s": 50000, "t": 1700000000}}}),
            encoding="utf-8",
        )
        tracker = nas.NasTracker(self.profile, lambda: self.downloads)
        self.assertEqual(tracker.get_cached_folder("201"), (False, None), "v2 cache must be invalidated by v3")

        # 1. Duplicate suffix without space ("movie(1).mp4")
        (self.downloads / "movie(1).mp4").write_bytes(b"x" * 7000)
        # 2. Sanitized Windows/SMB unsafe chars (':' and '?' -> '_') + NFD Japanese filename on disk
        nfd_name = unicodedata.normalize("NFD", "映画_タイトル_1.mkv")
        (self.downloads / nfd_name).write_bytes(b"y" * 8100)
        # 3. Large renamed/truncated video (>= 20 MiB) matched by exact byte size (use sparse file for speed)
        large_size = nas.LARGE_SIZE_MATCH_MIN + 123456
        large_path = self.downloads / "subdir" / "renamed_on_nas.mp4"
        large_path.parent.mkdir(parents=True, exist_ok=True)
        with open(large_path, "wb") as fp:
            fp.truncate(large_size)

        snap = tracker.snapshot()
        self.assertEqual(snap.file_state("pc1", "movie.mp4", 7000), "done")
        self.assertEqual(snap.file_state("pc1", "movie.mp4", 0), "done")
        nfc_cloud_name = unicodedata.normalize("NFC", "映画:タイトル?1.mkv")
        self.assertEqual(snap.file_state("pc2", nfc_cloud_name, 8100), "done")
        self.assertEqual(snap.file_state("pc3", "very_long_original_115_filename_truncated.mp4", large_size), "done")
        self.assertEqual(snap.file_state("pc3", "very_long_original_115_filename_truncated.mp4", large_size + 1), "none")
        # Nested directory name is recorded in non_empty_dirs
        self.assertEqual(snap.folder_state(None, "subdir"), "done")

        # 4. Throttled/unresolvable folder reports 'unknown' instead of falsely showing as 'none' (未下到 NAS)
        class ThrottledCloud(FakeNasCloud):
            def folder_largest(self, cids):
                return {str(cid): {"ok": False, "throttled": True} for cid in cids}

        done_pages = [[
            {"info_hash": "t1" * 20, "name": "Throttled-Folder", "status": 2, "pick_code": "pct1",
             "file_category": "0", "file_id": "301", "size": large_size, "add_time": 200},
        ]]
        app = server.App(ThrottledCloud(done_pages, {}), DummyWatcher(), "115", auth.encode("Check123"),
                         str(self.profile), download_root=self.downloads)
        res_all = app.get("/api/offline", {"state": ["done"], "page": ["1"]})
        self.assertEqual(res_all["tasks"][0]["nas"], "unknown")
        res_missing = app.get("/api/offline", {"state": ["done"], "nas": ["missing"]})
        self.assertEqual(res_missing["tasks"], [], "throttled/unknown folder must not appear under nas=missing")


if __name__ == "__main__":
    unittest.main()
