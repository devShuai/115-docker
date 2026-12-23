import base64
import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime/downloader"))
import auth  # noqa: E402
import apidocs  # noqa: E402
import cli  # noqa: E402
import client  # noqa: E402
import history  # noqa: E402
import jobs  # noqa: E402
import links  # noqa: E402
import play  # noqa: E402
import server  # noqa: E402
import session  # noqa: E402

MAGNET = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=test"


class LinkTests(unittest.TestCase):
    def test_offline_links_accept_115_offline_schemes_one_per_line(self):
        text = f" {MAGNET} \n\ned2k://|file|a.mkv|123|{'B' * 32}|/\nhttps://example.com/a.iso\nftp://h/x\n{MAGNET}\n"
        self.assertEqual(links.offline_links(text), [MAGNET, f"ed2k://|file|a.mkv|123|{'B' * 32}|/",
                                                     "https://example.com/a.iso", "ftp://h/x"])

    def test_offline_links_reject_other_input(self):
        for text in ("", "   \n", "javascript:alert(1)", "file:///etc/passwd", "magnet:?xt=urn:btih:short",
                     "https://a.example/x https://b.example/y", "随便写的字"):
            with self.assertRaises(ValueError, msg=text):
                links.offline_links(text)
        with self.assertRaisesRegex(ValueError, "最多"):
            links.offline_links("\n".join(f"https://example.com/{n}" for n in range(101)))

    def test_offline_links_escape_spaces_and_special_characters(self):
        http = "https://example.com/dir/my file (1).mkv?x=a b"
        ed2k = f"ed2k://|file|影片 名称(1).mkv|123|{'C' * 32}|/"
        magnet = "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=My Movie&tr=http://tracker.example/announce"
        self.assertEqual(links.offline_links("\n".join((http, ed2k, magnet, "https://example.com/a%20b.mkv"))), [
            "https://example.com/dir/my%20file%20%281%29.mkv?x=a%20b",
            f"ed2k://|file|{quote('影片 名称(1).mkv')}|123|{'C' * 32}|/",
            "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=My%20Movie&tr=http://tracker.example/announce",
            "https://example.com/a%20b.mkv",
        ])

    def test_offline_links_handle_tricky_special_chars_without_corruption(self):
        # Magnet with brackets, unencoded &, #, stray %, URL-like prefix in dn, and zero-width space
        tricky_magnet = (
            "\u200bmagnet:?xt=urn:btih:" + "e" * 40
            + "&dn=[HD https://site.example] Title (1080p) & Extra #1 100%26ok 50%.mp4"
            + "&tr=http://tracker.example/announce?pk=1&uid=2\u200b"
        )
        # ED2K with @, spaces, brackets, &, missing slash or glued comment suffix after |/
        ed2k_no_slash = f"ed2k://|file|site.com@CODE-001 [HD] (1) & 100%.mp4|456|{'F' * 32}|"
        ed2k_glued = f"ed2k://|file|CODE-002 中文.mp4|789|{'A' * 32}|/|/备注"
        # HTTP preserving %2F and %26 without decoding them
        http_pct = "https://example.com/a%2Fb/[tag] file.mkv?k=x%26y&m=1 2"
        parsed = links.offline_links("\n".join((tricky_magnet, ed2k_no_slash, ed2k_glued, http_pct)))
        self.assertEqual(parsed, [
            "magnet:?xt=urn:btih:" + "e" * 40
            + "&dn=%5BHD%20https%3A%2F%2Fsite.example%5D%20Title%20%281080p%29%20%26%20Extra%20%231%20100%26ok%2050%25.mp4"
            + "&tr=http://tracker.example/announce?pk=1%26uid=2",
            f"ed2k://|file|{quote('site.com@CODE-001 [HD] (1) & 100%.mp4')}|456|{'F' * 32}|/",
            f"ed2k://|file|{quote('CODE-002 中文.mp4')}|789|{'A' * 32}|/",
            "https://example.com/a%2Fb/%5Btag%5D%20file.mkv?k=x%26y&m=1%202",
        ])
        # Truncated ed2k or two separate links on one line are still rejected
        for bad in ("ed2k://|file|truncated_name_only",
                    f"{MAGNET} {MAGNET}",
                    f"{MAGNET} https://example.com/b.mkv",
                    f"ed2k://|file|a.mkv|123|{'B' * 32}|/ https://example.com/b.mkv"):
            with self.assertRaises(ValueError, msg=bad):
                links.offline_links(bad)

    def test_drive_path(self):
        self.assertEqual(links.drive_path(" /电影//2024\\合集/ "), ["电影", "2024", "合集"])
        for text in ("", "/", "/a/../b", "./x"):
            with self.assertRaises(ValueError, msg=text):
                links.drive_path(text)

    def test_share_links(self):
        self.assertEqual(links.share_link("https://115cdn.com/s/swabc123?password=x1y2#"),
                         ("swabc123", "x1y2", "https://115cdn.com/s/swabc123?password=x1y2"))
        self.assertEqual(links.share_link("链接：https://115.com/s/swabc123 访问码：q9w8 复制这段内容"),
                         ("swabc123", "q9w8", "https://115.com/s/swabc123?password=q9w8"))
        self.assertEqual(links.share_link("https://anxia.com/s/swabc123", "zz11")[1], "zz11")
        self.assertEqual(links.share_link("https://115cdn.com/s/swabc123")[1:], ("", "https://115cdn.com/s/swabc123"))
        for text, code in (("https://example.com/s/abc", ""), ("https://115.com/s/swabc123", "bad code")):
            with self.assertRaises(ValueError):
                links.share_link(text, code)

    def test_items_match_115_web_formats(self):
        self.assertEqual(links.drive_item({"n": "a.mkv", "pc": "pc1", "fid": "9", "cid": "3"}),
                         {"n": "a.mkv", "pc": "pc1", "is_dir": False})
        self.assertEqual(links.drive_item({"n": "dir", "pc": "pc2", "cid": "7"}), {"n": "dir", "pc": "pc2", "is_dir": True})
        self.assertEqual(links.share_item({"n": "dir", "p": 0, "cid": 5}), {"n": "dir", "pc": "", "is_dir": True, "sc": "5"})
        self.assertEqual(links.share_item({"n": "a.mkv", "p": 1, "fid": "8", "cid": "5"}),
                         {"n": "a.mkv", "pc": "", "is_dir": False, "sc": "8"})
        self.assertTrue(links.share_item({"n": "dir", "p": "0", "fid": "9", "cid": "5"})["is_dir"])
        self.assertTrue(links.share_item({"n": "dir", "cid": "5"})["is_dir"])

    def test_listings_from_115_pages(self):
        page = {"state": True, "cid": "7", "count": 3,
                "path": [{"name": "根目录", "cid": 0}, {"name": "电影", "cid": "7"}],
                "data": [{"n": "合集", "cid": "8", "pid": "7", "pc": "pcd", "tp": "1700000000"},
                         {"n": "a.mkv", "cid": "7", "fid": "9", "pc": "pcf", "s": "1024", "tp": "1700000100"}]}
        listing = links.drive_listing(page, links.drive_order("name", True))
        self.assertEqual(listing["path"], [{"cid": "0", "name": "网盘"}, {"cid": "7", "name": "电影"}])
        self.assertEqual(listing["items"], [
            {"id": "8", "name": "合集", "pc": "pcd", "is_dir": True, "size": 0, "time": 1700000000, "cid": "8"},
            {"id": "9", "name": "a.mkv", "pc": "pcf", "is_dir": False, "size": 1024, "time": 1700000100, "cid": ""}])
        self.assertEqual((listing["cid"], listing["count"], listing["truncated"]), ("7", 3, True))
        self.assertEqual((listing["sort"], listing["asc"]), ("name", True))
        snap = {"state": True, "data": {"count": 2, "shareinfo": {"share_title": "分享"},
                                        "list": [{"n": "d", "cid": "5", "p": 0, "t": "2023-11-15 06:13"},
                                                 {"n": "a.mkv", "fid": "6", "p": 1, "s": 9, "t": "1700000000"}]}}
        listing = links.share_listing(snap, "4")
        self.assertEqual(listing["items"], [{"id": "5", "name": "d", "sc": "5", "is_dir": True, "size": 0,
                                             "time": 1699999980, "cid": "5"},
                                            {"id": "6", "name": "a.mkv", "sc": "6", "is_dir": False, "size": 9,
                                             "time": 1700000000, "cid": ""}])
        self.assertEqual((listing["kind"], listing["cid"], listing["title"], listing["truncated"]), ("share", "4", "分享", False))

    def test_search_results_say_where_each_item_is(self):
        page = {"state": True, "count": 3, "offset": 0,
                "data": [{"n": "合集", "cid": "8", "pid": "7", "pc": "pcd", "tp": "1700000000", "dp": "电影"},
                         {"n": "a.mkv", "cid": "7", "fid": "9", "pc": "pcf", "s": "1024", "te": "1700000100", "dp": "电影"},
                         {"n": "b.mkv", "cid": 0, "fid": "10", "pc": "pcg", "s": 5}]}
        listing = links.search_listing(page, "a")
        self.assertEqual(listing["items"], [
            {"id": "8", "name": "合集", "pc": "pcd", "is_dir": True, "size": 0, "time": 1700000000, "cid": "8",
             "parent": "7", "parent_name": "电影"},
            {"id": "9", "name": "a.mkv", "pc": "pcf", "is_dir": False, "size": 1024, "time": 1700000100, "cid": "",
             "parent": "7", "parent_name": "电影"},
            {"id": "10", "name": "b.mkv", "pc": "pcg", "is_dir": False, "size": 5, "time": 0, "cid": "",
             "parent": "0", "parent_name": ""}])
        self.assertEqual((listing["kind"], listing["q"], listing["count"], listing["offset"], listing["truncated"]),
                         ("search", "a", 3, 0, False))
        # The same items download and delete as listed (n = name, pc, is_dir; ids = [id], pid = parent).
        picked = links.picked_items([{"n": item["name"], "pc": item["pc"], "is_dir": item["is_dir"]} for item in listing["items"]])
        self.assertEqual(picked[1], {"n": "a.mkv", "pc": "pcf", "is_dir": False})
        self.assertEqual(links.file_ids([item["id"] for item in listing["items"]]), ["8", "9", "10"])
        self.assertTrue(links.search_listing({"count": 250, "data": page["data"]}, "a", 100)["truncated"])
        self.assertEqual(links.search_listing({"count": 250, "data": page["data"]}, "a", 100)["offset"], 100)
        self.assertEqual(links.search_query("  电影 "), "电影")
        for bad in ("", "   ", None, 5, "x" * 101):
            with self.assertRaises(ValueError, msg=bad):
                links.search_query(bad)

    def test_picked_items_are_checked_before_reaching_the_browser(self):
        self.assertEqual(links.picked_items([{"n": "a.mkv", "pc": "abc1", "is_dir": False, "extra": 1}]),
                         [{"n": "a.mkv", "pc": "abc1", "is_dir": False}])
        self.assertEqual(links.picked_items([{"n": "d", "sc": "12", "is_dir": True}], share=True),
                         [{"n": "d", "pc": "", "is_dir": True, "sc": "12"}])
        for raw in ([], "x", [{"n": "a", "pc": "p"}], [{"n": "../a", "pc": "p", "is_dir": False}],
                    [{"n": "a/b", "pc": "p", "is_dir": False}], [{"n": "..", "pc": "p", "is_dir": True}],
                    [{"n": "a\nb", "pc": "p", "is_dir": False}], [{"n": "a", "pc": "p-1", "is_dir": False}],
                    [{"n": "a", "pc": 5, "is_dir": False}], [{"n": "", "pc": "p", "is_dir": False}],
                    [{"n": "a", "pc": "p", "is_dir": False}] * (links.MAX_ITEMS + 1)):
            with self.assertRaises(ValueError, msg=raw):
                links.picked_items(raw)
        with self.assertRaises(ValueError):
            links.picked_items([{"n": "a", "sc": "x1", "is_dir": False}], share=True)

    def test_sort_choices_map_to_115_list_parameters(self):
        self.assertEqual(links.drive_order(), {"sort": "time", "asc": False, "o": "user_ptime", "fc_mix": 1, "natsort": 0})
        self.assertEqual(links.drive_order("name"), {"sort": "name", "asc": True, "o": "file_name", "fc_mix": 0, "natsort": 1})
        self.assertEqual(links.drive_order("size", True)["o"], "file_size")
        for sort, asc in (("user_ptime", None), ("time", "1"), ("name", 1)):
            with self.assertRaises(ValueError):
                links.drive_order(sort, asc)

    def test_detect_and_ids(self):
        self.assertEqual(links.detect("链接：https://115.com/s/swabc 访问码：q9w8"), "share")
        self.assertEqual(links.detect(" /电影/合集"), "path")
        self.assertEqual(links.detect(MAGNET), "links")
        self.assertEqual(links.folder_id("123"), "123")
        self.assertEqual(links.folder_id("", share=True), "")
        self.assertEqual(links.task_hash("a" * 40), "a" * 40)
        self.assertEqual([links.offset(value) for value in (None, 0, "1150", 2300)], [0, 0, 1150, 2300])
        for bad in ("", "1 OR 1", "abc", None):
            with self.assertRaises(ValueError):
                links.folder_id(bad)
        with self.assertRaises(ValueError):
            links.task_hash("../x")


class DeleteInputTests(unittest.TestCase):
    def test_delete_inputs_are_checked_before_reaching_the_browser(self):
        self.assertEqual(links.file_ids(["42", 43, "42"]), ["42", "43"])
        for bad in ([], "42", ["0"], ["00"], [True], ["4a"], ["-1"], [None], ["1"] * (links.MAX_ITEMS + 1)):
            with self.assertRaises(ValueError):
                links.file_ids(bad)
        self.assertEqual(links.task_hashes("a" * 40), ["a" * 40])
        self.assertEqual(links.task_hashes(["a" * 40, "a" * 40, "b" * 40]), ["a" * 40, "b" * 40])
        for bad in ([], ["../x"], [42], ["a" * 40] * (links.MAX_TASKS + 1)):
            with self.assertRaises(ValueError):
                links.task_hashes(bad)
        self.assertEqual(links.download_ids([3, "4", 3]), [3, 4])
        for bad in ([], [0], ["-2"], [True], ["x"], [1.5], list(range(1, links.MAX_LOCAL + 2))):
            with self.assertRaises(ValueError):
                links.download_ids(bad)


class AuthTests(unittest.TestCase):
    def test_hash_round_trip_and_file_format(self):
        encoded = auth.encode("Check123")
        self.assertTrue(auth.verify("Check123", encoded))
        self.assertFalse(auth.verify("Check124", encoded))
        self.assertFalse(auth.verify("Check123", "garbage"))
        with tempfile.NamedTemporaryFile("w", delete=False) as handle:
            handle.write("115:" + encoded + "\n")
        self.addCleanup(Path(handle.name).unlink)
        self.assertEqual(auth.load(handle.name), ("115", encoded))


class HistoryTests(unittest.TestCase):
    def test_recent_downloads_from_115_history(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "Default/HistoryEx"
            database.parent.mkdir()
            connection = sqlite3.connect(database)
            connection.execute("CREATE TABLE downloads (id INTEGER PRIMARY KEY, target_path TEXT, current_path TEXT, "
                               "received_bytes INT, total_bytes INT, state INT, start_time INT, end_time INT)")
            start = (1_700_000_000 + 11644473600) * 1_000_000
            connection.executemany("INSERT INTO downloads (target_path,current_path,received_bytes,total_bytes,state,start_time,end_time) "
                                   "VALUES (?,?,?,?,?,?,?)", [
                ("/opt/Downloads/old.iso", "/opt/Downloads/old.iso", 5, 5, 1, start, start + 1_000_000),
                ("/opt/Downloads/new.mkv", "/opt/Downloads/new.mkv.crdownload", 2, 10, 0, start + 60_000_000, 0)])
            connection.commit()
            connection.close()
            rows = history.recent_downloads(directory)
        self.assertEqual([row["name"] for row in rows], ["new.mkv", "old.iso"])
        self.assertEqual((rows[0]["state"], rows[0]["received"], rows[0]["total"]), ("下载中", 2, 10))
        self.assertEqual(rows[0]["current_path"], "/opt/Downloads/new.mkv.crdownload")
        self.assertEqual((rows[1]["started"], rows[1]["finished"]), (1_700_000_000, 1_700_000_001))
        self.assertEqual(history.recent_downloads("/nonexistent"), [])


class FakeBrowser:
    """Stands in for the DevTools HTTP endpoint and its WebSocket connections."""
    def __init__(self, pages=(), results=(), up=True, cookies=()):
        self.pages, self.results, self.up, self.log = list(pages), list(results), up, []
        self.cookies = {(cookie["name"], cookie["domain"]): dict(cookie) for cookie in cookies}

    def opener(self, url, timeout=5):
        if not self.up:
            raise URLError("refused")
        if url.endswith("/json/version"):
            return io.BytesIO(json.dumps({"webSocketDebuggerUrl": "ws://browser"}).encode())
        return io.BytesIO(json.dumps(self.pages).encode())

    def connect(self, url):
        browser = self

        class Connection:
            def call(self, method, params=None, timeout=15):
                browser.log.append((url, method, params))
                if method == "Storage.getCookies":
                    return {"cookies": [dict(cookie) for cookie in browser.cookies.values()]}
                if method == "Storage.setCookies":
                    for cookie in params["cookies"]:
                        browser.cookies[(cookie["name"], cookie["domain"])] = dict(cookie, session="expires" not in cookie)
                    return {}
                if method == "Storage.clearCookies":
                    browser.cookies.clear()
                    return {}
                if method == "Page.reload":
                    return {}
                browser.pages.append({"id": "new", "type": "page", "url": params["url"], "webSocketDebuggerUrl": "ws://new"})
                return {"targetId": "new"}

            def evaluate(self, expression):
                return "complete"

            def run(self, declaration, argument=None, timeout=60):
                browser.log.append((url, declaration, argument))
                return browser.results.pop(0)

            def close(self):
                pass

        return Connection()

    def cloud(self):
        return client.Cloud115(port=9222, connect=self.connect, opener=self.opener)


DRIVE_TAB = {"id": "t1", "type": "page", "url": "https://115.com/?cid=0&offset=0&mode=wangpan", "webSocketDebuggerUrl": "ws://t1"}


class ClientTests(unittest.TestCase):
    def test_deletes_go_through_the_logged_in_page(self):
        browser = FakeBrowser([DRIVE_TAB], [{"state": True}, {"state": False, "error": "文件正在使用"},
                                            {"state": True, "errno": 0}, {"login": False}])
        cloud = browser.cloud()
        cloud.delete_files(["42", "43"], "5")
        self.assertIs(browser.log[-1][1], client.DELETE_FILES)
        self.assertEqual(browser.log[-1][2], {"ids": ["42", "43"], "pid": "5"})
        with self.assertRaisesRegex(RuntimeError, "文件正在使用"):
            cloud.delete_files(["42"])
        cloud.delete_offline(["a" * 40], files=True)
        self.assertIs(browser.log[-1][1], client.DELETE_OFFLINE)
        self.assertEqual(browser.log[-1][2], {"hashes": ["a" * 40], "files": True})
        with self.assertRaises(client.NotLoggedIn):
            cloud.delete_offline(["a" * 40])
        self.assertIn("rb/delete", client.DELETE_FILES)
        self.assertIn('lixian("task_del"', client.DELETE_OFFLINE)

    def test_search_runs_the_drive_search_in_the_page(self):
        browser = FakeBrowser([DRIVE_TAB], [{"state": True, "count": 1, "data": [
            {"n": "a.mkv", "cid": "7", "fid": "9", "pc": "pcf", "s": 1}]}, {"state": False, "error": "搜索太频繁"},
            {"login": False}])
        cloud = browser.cloud()
        listing = cloud.search_drive("a", 100, "7")
        self.assertIs(browser.log[-1][1], client.SEARCH_DRIVE)
        self.assertEqual(browser.log[-1][2], {"q": "a", "offset": 100, "cid": "7", "limit": client.SEARCH_LIMIT})
        self.assertEqual((listing["kind"], listing["offset"], listing["items"][0]["parent"]), ("search", 100, "7"))
        with self.assertRaisesRegex(RuntimeError, "搜索太频繁"):
            cloud.search_drive("a")
        with self.assertRaises(client.NotLoggedIn):
            cloud.search_drive("a")
        self.assertIn("webapi.115.com/files/search", client.SEARCH_DRIVE)

    def test_status_has_no_side_effects(self):
        self.assertEqual(FakeBrowser(up=False).cloud().status(), {"browser": False, "logged_in": False})
        browser = FakeBrowser(pages=[{"id": "x", "type": "page", "url": "file:///fixture.html"}])
        self.assertEqual(browser.cloud().status(), {"browser": True, "logged_in": None})
        self.assertEqual(browser.log, [])
        browser = FakeBrowser(pages=[DRIVE_TAB], results=[{"logged_in": True, "user_id": "42", "bridge": True}])
        self.assertEqual(browser.cloud().status(), {"browser": True, "logged_in": True, "user_id": "42"})

    def test_operations_open_a_background_tab_when_needed(self):
        browser = FakeBrowser(results=[{"state": True, "result": []}])
        browser.cloud().add_offline([MAGNET], "77")
        self.assertEqual(browser.log[0], ("ws://browser", "Target.createTarget", {"url": client.HOME, "background": True}))
        self.assertEqual(browser.log[1], ("ws://new", client.ADD_OFFLINE, {"urls": [MAGNET], "folder": "77"}))

    def test_errors_from_the_page_are_mapped(self):
        for result, error in (({"login": False}, client.NotLoggedIn), ({"state": False, "errcode": 911}, client.VerificationRequired),
                              ({"state": False, "errcode": "911"}, client.VerificationRequired),
                              ({"state": False, "error_msg": "任务已存在"}, RuntimeError), ({"bridge": False}, RuntimeError)):
            with self.assertRaises(error, msg=result):
                FakeBrowser(pages=[DRIVE_TAB], results=[result]).cloud().add_offline([MAGNET])
        with self.assertRaises(client.BrowserUnavailable):
            FakeBrowser(up=False).cloud().offline_tasks()

    def test_browse_resolve_download_and_share(self):
        page = {"state": True, "cid": "5", "count": 1, "path": [{"name": "根目录", "cid": "0"}, {"name": "合集", "cid": "5"}],
                "data": [{"n": "a.mkv", "cid": "5", "fid": "9", "pc": "pca", "s": 3}]}
        browser = FakeBrowser(pages=[DRIVE_TAB], results=[
            {"page": page, "folder": {"n": "合集", "pc": "pcx"}}, {"state": True},
            {"page": page, "folder": {"n": "合集", "pc": "pcx"}, "focus": "a.mkv"},
            {"missing": True},
            {"page": {"state": False, "error": "目录不存在"}, "folder": None},
            {"state": True, "data": {"list": [{"n": "a.mkv", "p": 1, "fid": "8", "cid": "5"}, {"n": "d", "p": 0, "cid": "6"}]}},
            {"state": True},
            {"state": True}])
        cloud = browser.cloud()
        item = cloud.resolve(["电影", "合集"])
        self.assertEqual(item, {"n": "合集", "pc": "pcx", "is_dir": True})
        self.assertEqual(browser.log[0][1:], (client.OPEN_PATH, {"parts": ["电影", "合集"], "order": None}))
        cloud.download([item])
        self.assertEqual(browser.log[1][2], {"items": [item]})
        self.assertEqual(cloud.resolve(["合集", "a.mkv"]), {"n": "a.mkv", "pc": "pca", "is_dir": False})
        with self.assertRaisesRegex(ValueError, "找不到"):
            cloud.resolve(["没有"])
        with self.assertRaisesRegex(RuntimeError, "目录不存在"):
            cloud.browse_drive("77")
        self.assertEqual(browser.log[-1][1:], (client.BROWSE_DRIVE, {"cid": "77", "offset": 0, "order": None}))
        self.assertEqual(cloud.share("swabc", "x1y2", "https://115cdn.com/s/swabc?password=x1y2"), ["a.mkv", "d"])
        self.assertEqual(browser.log[-1][1], client.SHARE_DOWNLOAD)
        self.assertEqual(browser.log[-1][2], {"items": [{"n": "a.mkv", "pc": "", "is_dir": False, "sc": "8"},
                                                        {"n": "d", "pc": "", "is_dir": True, "sc": "6"}],
                                              "share_code": "swabc", "receive_code": "x1y2",
                                              "ref_url": "https://115cdn.com/s/swabc?password=x1y2"})
        picked = [{"n": "d", "pc": "", "is_dir": True, "sc": "6"}]
        self.assertEqual(cloud.share("swabc", "", "https://115cdn.com/s/swabc", picked), ["d"])
        self.assertEqual(browser.log[-1][2]["items"], picked)

    def test_share_listing_and_errors(self):
        browser = FakeBrowser(pages=[DRIVE_TAB], results=[
            {"state": True, "data": {"count": 1, "list": [{"n": "e1.mkv", "p": 1, "fid": "10", "s": 5}]}},
            {"state": False, "error": "提取码错误"}])
        cloud = browser.cloud()
        listing = cloud.browse_share("swabc", "x1y2", "6", 1150)
        self.assertEqual(browser.log[0][2], {"share_code": "swabc", "receive_code": "x1y2", "cid": "6", "offset": 1150})
        self.assertEqual((listing["offset"], listing["truncated"]), (1150, False))
        self.assertEqual([item["sc"] for item in listing["items"]], ["10"])
        with self.assertRaisesRegex(ValueError, "提取码错误"):
            cloud.browse_share("swabc", "bad1")

    def test_offline_results_use_the_task_pick_code(self):
        cloud = FakeBrowser(pages=[DRIVE_TAB]).cloud()
        folder = {"status": 2, "move": 1, "name": "合集", "pick_code": "pcd", "file_category": 0, "file_id": "50"}
        self.assertEqual(cloud.offline_result(folder), {"n": "合集", "pc": "pcd", "is_dir": True})
        self.assertEqual(cloud.offline_result(dict(folder, file_category=1)), {"n": "合集", "pc": "pcd", "is_dir": False})
        for task in (dict(folder, status=1), dict(folder, move=0), dict(folder, move=-1)):
            self.assertIsNone(cloud.offline_result(task), task)
        # Older tasks without a pick code: look the result up in the drive.
        browser = FakeBrowser(pages=[DRIVE_TAB], results=[{"item": {"n": "合集", "pc": "pcz", "fid": "", "cid": "50"}}])
        self.assertEqual(browser.cloud().offline_result({"status": 2, "name": "合集", "file_id": "50"}),
                         {"n": "合集", "pc": "pcz", "is_dir": True})

    def test_offline_content_lists_folders_and_single_files(self):
        page = {"state": True, "cid": "50", "count": 1, "path": [], "data": [{"n": "e1.mkv", "cid": "50", "fid": "51", "pc": "pc1"}]}
        browser = FakeBrowser(pages=[DRIVE_TAB], results=[{"page": page, "folder": {"n": "合集", "pc": "pcd"}}])
        task = {"status": 2, "move": 1, "name": "合集", "pick_code": "pcd", "file_category": 0, "file_id": "50", "size": 7}
        listing = browser.cloud().offline_content(task)
        self.assertEqual(browser.log[0][1:], (client.BROWSE_DRIVE, {"cid": "50", "offset": 0, "order": None}))
        self.assertEqual((listing["folder"], listing["result"]), ({"n": "合集", "pc": "pcd", "is_dir": True},) * 2)
        self.assertEqual([item["name"] for item in listing["items"]], ["e1.mkv"])
        single = FakeBrowser(pages=[DRIVE_TAB]).cloud().offline_content(dict(task, file_category=1, name="a.iso"))
        self.assertEqual(single["items"], [{"id": "pcd", "name": "a.iso", "pc": "pcd", "is_dir": False, "size": 7, "time": 0,
                                            "cid": ""}])
        self.assertIsNone(single["folder"])
        with self.assertRaisesRegex(ValueError, "还没有完成"):
            FakeBrowser(pages=[DRIVE_TAB]).cloud().offline_content(dict(task, status=1))

    def test_sorted_listing_reaches_the_page_and_the_result(self):
        page = {"state": True, "cid": "5", "count": 0, "path": [], "data": []}
        browser = FakeBrowser(pages=[DRIVE_TAB], results=[{"page": page, "folder": None}])
        order = links.drive_order("size", False)
        listing = browser.cloud().browse_drive("5", 0, order)
        self.assertEqual(browser.log[0][2]["order"], order)
        self.assertEqual((listing["sort"], listing["asc"]), ("size", False))
        self.assertIn("custom_order=1", client.BROWSE_DRIVE, "without it 115 ignores the order")

    def test_offline_lookups_search_the_running_failed_and_finished_lists(self):
        def page(count, *hashes):
            return {"state": True, "page_count": count, "tasks": [{"info_hash": key} for key in hashes]}
        # A finished task can sit pages deep in the unfiltered list, behind every unfinished one.
        browser = FakeBrowser(pages=[DRIVE_TAB], results=[
            {"state": True, "lists": [page(1, "r1"), page(2, "f1"), page(3, "d1")]},
            {"state": True, "lists": [page(2, "f2"), page(3, "d2")]},
            {"state": True, "lists": [page(3, "d3")]}])
        found = browser.cloud().offline_find({"r1", "d2", "missing"})
        self.assertEqual(found, {"r1": {"info_hash": "r1"}, "d2": {"info_hash": "d2"}})
        running, failed, done = client.RUNNING, client.FAILED, client.DONE
        self.assertEqual([entry[2]["lists"] for entry in browser.log], [
            [{"stat": running, "page": 1}, {"stat": failed, "page": 1}, {"stat": done, "page": 1}],
            [{"stat": failed, "page": 2}, {"stat": done, "page": 2}],
            [{"stat": done, "page": 3}]])
        browser = FakeBrowser(pages=[DRIVE_TAB], results=[{"state": True, "lists": [page(9), page(9), page(9, "h1")]}])
        self.assertEqual(browser.cloud().find_offline("h1"), {"info_hash": "h1"})
        self.assertEqual(len(browser.log), 1, "stops once everything is found")
        browser = FakeBrowser(pages=[DRIVE_TAB], results=[{"state": True, "lists": [page(1, "h2")]}])
        self.assertEqual(browser.cloud().offline_tasks(2, client.DONE)["tasks"], [{"info_hash": "h2"}])
        self.assertEqual(browser.log[0][2], {"lists": [{"stat": client.DONE, "page": 2}]})
        with self.assertRaisesRegex(RuntimeError, "签名"):
            FakeBrowser(pages=[DRIVE_TAB], results=[{"state": False, "error": "无法获取云下载签名"}]).cloud().offline_tasks()

    def test_transfers_come_from_the_transfer_list_page(self):
        transfer_page = {"id": "tf", "type": "page", "url": "chrome://transfer-frame/", "webSocketDebuggerUrl": "ws://tf"}
        browser = FakeBrowser(pages=[DRIVE_TAB, transfer_page], results=[[{"id": "1", "status": 0}]])
        self.assertEqual(browser.cloud().transfers(), [{"id": "1", "status": 0}])
        self.assertEqual(browser.log, [("ws://tf", client.TRANSFERS, None)])
        self.assertIsNone(FakeBrowser(pages=[DRIVE_TAB]).cloud().transfers())

    def test_page_functions_take_input_only_as_arguments(self):
        for name in ("ADD_OFFLINE", "LIST_OFFLINE", "BROWSE_DRIVE", "OPEN_PATH", "FOLDER_RESULT", "DOWNLOAD",
                     "SHARE_LIST", "SHARE_DOWNLOAD"):
            declaration = getattr(client, name)
            self.assertTrue(declaration.startswith("async function (args) {"), name)
        self.assertIn("CreateDownloadTask(encodeURIComponent(JSON.stringify(payload)))", client.DOWNLOAD)
        self.assertIn("/web/lixian/?ct=lixian&ac=", client.ADD_OFFLINE)
        self.assertNotIn("AddRegisterCallBack", client.TRANSFERS, "reading the list must not take over its callbacks")

    def test_tab_matches_115life_storage_routes_and_drops_stale_targets(self):
        chat_tab = {"id": "chat", "type": "page", "url": "https://yun.115.com/chat", "webSocketDebuggerUrl": "ws://chat"}
        share_tab = {"id": "sh", "type": "page", "url": "https://115.com/s/swabc123", "webSocketDebuggerUrl": "ws://sh"}
        root_tab = {"id": "root", "type": "page", "url": "https://115.com/", "webSocketDebuggerUrl": "ws://root"}
        storage_tab = {"id": "st", "type": "page", "url": "https://115.com/storage/allfiles?cid=999", "webSocketDebuggerUrl": "ws://st"}

        # Neither yun.115.com/chat nor /s/ share links are drive tabs.
        self.assertEqual(FakeBrowser(pages=[chat_tab, share_tab]).cloud().status(), {"browser": True, "logged_in": None})

        # Before QR scan, 115.com/ root landing page can report logged_in: False; once /storage/ opens, it takes precedence.
        browser = FakeBrowser(pages=[chat_tab, root_tab], results=[
            {"logged_in": False, "user_id": "", "bridge": True},
            {"logged_in": True, "user_id": "99", "bridge": True},
            {"logged_in": True, "user_id": "100", "bridge": True},
        ])
        cloud = browser.cloud()
        self.assertEqual(cloud.status(), {"browser": True, "logged_in": False, "user_id": ""})
        self.assertEqual(browser.log[-1][0], "ws://root")

        browser.pages.append(storage_tab)
        self.assertEqual(cloud.status(), {"browser": True, "logged_in": True, "user_id": "99"})
        self.assertEqual(browser.log[-1][0], "ws://st")

        # If the cached target tab navigates away from 115.com drive (e.g. passportapi), _tab drops it.
        storage_tab["url"] = "https://passportapi.115.com/login"
        starred_tab = {"id": "star", "type": "page", "url": "https://115.com/storage/starred", "webSocketDebuggerUrl": "ws://star"}
        browser.pages.append(starred_tab)
        self.assertEqual(cloud.status(), {"browser": True, "logged_in": True, "user_id": "100"})
        self.assertEqual(browser.log[-1][0], "ws://star")

    def test_prelude_resolves_uid_without_window_user_id_in_115life_spa(self):
        self.assertIn("resolveUid()", client.STATUS)
        self.assertIn("webapi.115.com/files?aid=1&cid=0&offset=0&limit=1&format=json", client.STATUS)
        self.assertIn("my.115.com/?ct=ajax&ac=nav", client.STATUS)
        node = shutil.which("node")
        if not node:
            return
        script = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const STATUS_SRC = %s;
const ADD_SRC = %s;
const BROWSE_SRC = %s;
const LARGEST_SRC = %s;
const VIDEOS_SRC = %s;
const LIST_OFFLINE_SRC = %s;

(async () => {
  let mode = "logged_out";
  const calls = [];
  const win = { browserInterface: { CreateDownloadTask() {} } };
  const ctx = vm.createContext({
    window: win,
    browserInterface: win.browserInterface,
    URLSearchParams,
    Date,
    Object,
    Array,
    Number,
    String,
    JSON,
    Promise,
    setTimeout,
    encodeURIComponent,
    fetch: async (url, init) => {
      calls.push({ url, body: init && init.body ? String(init.body) : null });
      if (mode === "logged_out") {
        return { status: 200, text: async () => "<!doctype html><html>login</html>" };
      }
      if (mode === "webapi_405") {
        if (url.includes("webapi.115.com/files?")) {
          return { status: 405, text: async () => "<!doctypehtml><html>waf</html>" };
        }
        if (url.includes("my.115.com/?ct=ajax&ac=nav")) {
          return { status: 200, text: async () => JSON.stringify({ state: true, data: { user_id: 23312217 } }) };
        }
        if (url.includes("aps.115.com/natsort/files.php?")) {
          return { status: 200, text: async () => JSON.stringify({
            state: true, cid: "50", count: 2, path: [{ cid: "0", name: "根目录" }],
            // aps.115.com ignores o=file_size and returns natural-filename order ("18+..." promo before "4k@..." feature)
            data: [
              { fid: "98", cid: "50", n: "18+promo.mp4", pc: "pcsml", s: 2001226, te: "1750248514" },
              { fid: "99", cid: "50", n: "4k@feature.mkv", pc: "pcaps1", s: 2707784916, te: "1750248514" },
            ]
          }) };
        }
        if (url.includes("webapi.115.com/category/get")) {
          return { status: 200, text: async () => JSON.stringify({ state: true, file_name: "Dir", pick_code: "pcd1" }) };
        }
        if (url.startsWith("/web/lixian/?ct=lixian&ac=task_lists")) {
          return { status: 405, text: async () => "<!doctypehtml><html>waf</html>" };
        }
        if (url.startsWith("https://lixian.115.com/lixian/?ct=lixian&ac=task_lists")) {
          return { status: 200, text: async () => JSON.stringify({ state: true, count: 1, page_count: 1, tasks: [{ info_hash: "h1", name: "t1", status: 2 }] }) };
        }
      }
      if (mode === "captcha_on_files") {
        if (url.includes("webapi.115.com/files")) {
          return { text: async () => JSON.stringify({ state: false, errcode: 911 }) };
        }
        if (url.includes("my.115.com/?ct=ajax&ac=nav")) {
          return { text: async () => JSON.stringify({ state: true, data: { user_id: 888 } }) };
        }
      }
      if (url.includes("webapi.115.com/files")) {
        return { text: async () => JSON.stringify({ state: true, uid: 23312217 }) };
      }
      if (url.includes("ct=offline&ac=space")) {
        return { status: 200, text: async () => JSON.stringify({ state: true, sign: "sig1", time: 1700000000 }) };
      }
      if (url.includes("ct=lixian&ac=add_task_urls")) {
        return { status: 200, text: async () => JSON.stringify(mode === "expired_99" ? { state: false, errNo: 99 } : { state: true }) };
      }
      return { text: async () => JSON.stringify({ state: false }) };
    },
  });

  const statusFn = vm.runInContext("(" + STATUS_SRC + ")", ctx);
  const addFn = vm.runInContext("(" + ADD_SRC + ")", ctx);
  const browseFn = vm.runInContext("(" + BROWSE_SRC + ")", ctx);
  const largestFn = vm.runInContext("(" + LARGEST_SRC + ")", ctx);
  const videosFn = vm.runInContext("(" + VIDEOS_SRC + ")", ctx);
  const listOfflineFn = vm.runInContext("(" + LIST_OFFLINE_SRC + ")", ctx);

  // 1. Logged out -> logged_in: false, empty uid NOT cached
  const s0 = JSON.parse(JSON.stringify(await statusFn({})));
  assert.deepEqual(s0, { logged_in: false, user_id: "", bridge: true });
  assert.equal(win.__115dlAuth, undefined);

  // 2. Immediately after QR login -> resolves uid from webapi.115.com/files & caches for subsequent lixian calls
  mode = "logged_in";
  calls.length = 0;
  const s1 = JSON.parse(JSON.stringify(await statusFn({})));
  assert.deepEqual(s1, { logged_in: true, user_id: "23312217", bridge: true });
  assert.equal(calls.length, 1);

  const a1 = JSON.parse(JSON.stringify(await addFn({ urls: ["magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"], folder: "" })));
  assert.equal(a1.state, true);
  // Used cached uid (only space + add_task_urls called, no extra files?limit=1 probe!)
  assert.equal(calls.length, 3);
  assert.ok(calls[2].body.includes("uid=23312217"));

  // 3. errNo=99 immediately clears cached __115dlAuth
  mode = "expired_99";
  await addFn({ urls: ["magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"], folder: "" });
  assert.equal(win.__115dlAuth, undefined);

  // 4. Captcha 911 on files falls back to my.115.com/?ct=ajax&ac=nav so status stays logged_in: true
  mode = "captcha_on_files";
  const s2 = JSON.parse(JSON.stringify(await statusFn({})));
  assert.deepEqual(s2, { logged_in: true, user_id: "888", bridge: true });

  // 5. WAF HTTP 405 on webapi.115.com/files never claims login: false; trips circuit breaker & falls back to aps.115.com
  delete win.__115dlAuth;
  delete win.__115dlWebapiSkipUntil;
  delete win.__115dlWebLixianSkipUntil;
  mode = "webapi_405";
  calls.length = 0;
  const b1 = JSON.parse(JSON.stringify(await browseFn({ cid: "50", offset: 0, order: null })));
  assert.equal(b1.login, undefined, "WAF 405 must never falsely claim login: false");
  assert.equal(b1.page.state, true);
  assert.equal(b1.page.data.length, 2);
  assert.ok(win.__115dlWebapiSkipUntil > Date.now(), "webapi circuit breaker activated after HTTP 405");

  // Even when aps.115.com ignores o=file_size and returns small promo first, FOLDER_LARGEST & FOLDER_VIDEOS select true max size!
  calls.length = 0;
  const fl = JSON.parse(JSON.stringify(await largestFn({ cids: ["50"] })));
  assert.equal(fl.state, true);
  assert.deepEqual(fl.folders["50"].top, { pc: "pcaps1", n: "4k@feature.mkv", s: 2707784916 });
  assert.ok(calls[0].url.includes("limit=1150"), "FOLDER_LARGEST queries limit=1150 so aps fallback sees all files");
  assert.ok(calls[0].url.includes("show_dir=1"), "FOLDER_LARGEST uses show_dir=1 so nested subdirectories are discovered");
  assert.ok(!calls.some(c => c.url.includes("webapi.115.com/files?")), "circuit breaker skipped throttled webapi.115.com/files");

  // Nested subdirectory traversal: top-level has small promo + subdir 51, subdir 51 has subdir 52 with true 5GB video!
  const prevFetch = ctx.fetch;
  ctx.fetch = async (url, init) => {
    const s = String(url);
    if (s.includes("cid=60&")) {
      return { status: 200, text: async () => JSON.stringify({ state: true, count: 2, data: [
        { fid: "601", cid: "60", n: "promo.txt", pc: "pc601", s: 120 },
        { cid: "61", pid: "60", n: "BDMV", pc: "pc61" },
      ]}) };
    }
    if (s.includes("cid=61&")) {
      return { status: 200, text: async () => JSON.stringify({ state: true, count: 1, data: [
        { cid: "62", pid: "61", n: "STREAM", pc: "pc62" },
      ]}) };
    }
    if (s.includes("cid=62&")) {
      return { status: 200, text: async () => JSON.stringify({ state: true, count: 1, data: [
        { fid: "621", cid: "62", n: "00001.m2ts", pc: "pc621", s: 5123456789 },
      ]}) };
    }
    return prevFetch(url, init);
  };
  const nested = JSON.parse(JSON.stringify(await largestFn({ cids: ["60"] })));
  ctx.fetch = prevFetch;
  assert.equal(nested.state, true);
  assert.equal(nested.folders["60"].ok, true);
  assert.deepEqual(nested.folders["60"].top, { pc: "pc621", n: "00001.m2ts", s: 5123456789 });

  const fv = JSON.parse(JSON.stringify(await videosFn({ cid: "50" })));
  assert.equal(fv.state, true);
  assert.equal(fv.items[0].pc, "pcaps1");
  assert.equal(fv.items[1].pc, "pcsml");

  // 6. WAF HTTP 405 on /web/lixian/?ct=lixian&ac=task_lists trips circuit breaker & falls back to lixian.115.com
  calls.length = 0;
  const lo1 = JSON.parse(JSON.stringify(await listOfflineFn({ lists: [{ page: 1, stat: 11 }] })));
  assert.equal(lo1.state, true);
  assert.equal(lo1.lists[0].tasks[0].info_hash, "h1");
  assert.ok(win.__115dlWebLixianSkipUntil > Date.now(), "web/lixian circuit breaker activated after HTTP 405");

  calls.length = 0;
  const lo2 = JSON.parse(JSON.stringify(await listOfflineFn({ lists: [{ page: 2, stat: 11 }] })));
  assert.equal(lo2.state, true);
  assert.ok(!calls.some(c => c.url.startsWith("/web/lixian/")), "circuit breaker skipped throttled /web/lixian/");

  // add_task_urls still uses /web/lixian/ (never lixian.115.com)
  calls.length = 0;
  const a2 = JSON.parse(JSON.stringify(await addFn({ urls: ["magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"], folder: "" })));
  assert.equal(a2.state, true);
  assert.ok(calls.some(c => c.url.startsWith("/web/lixian/?ct=lixian&ac=add_task_urls")));
})().catch((err) => { console.error(err); process.exit(1); });
""" % (
            json.dumps(client.STATUS),
            json.dumps(client.ADD_OFFLINE),
            json.dumps(client.BROWSE_DRIVE),
            json.dumps(client.FOLDER_LARGEST),
            json.dumps(client.FOLDER_VIDEOS),
            json.dumps(client.LIST_OFFLINE),
        )
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class FakeCloud:
    def __init__(self, tasks=(), result=None, listings=None):
        self.tasks, self.result, self.downloads, self.calls = list(tasks), result, [], []
        self.listings = dict(listings or {})

    def offline_find(self, hashes, pages=5):
        self.calls.append(("find", set(hashes), pages))
        return {task["info_hash"]: task for task in self.tasks if task["info_hash"] in hashes}

    def offline_result(self, task):
        if isinstance(self.result, dict) and task["info_hash"] in self.result:
            return self.result[task["info_hash"]]
        return self.result

    def browse_drive(self, cid, offset=0, order=None):
        self.calls.append(("browse", cid))
        return self.listings.get(str(cid), {"items": [], "truncated": False})

    def download(self, items):
        self.downloads.append(items)


class WatcherTests(unittest.TestCase):
    def test_deleted_tasks_are_forgotten(self):
        watcher = self.watcher(FakeCloud())
        watcher.watch([{"info_hash": "h1", "name": "电影"}, {"info_hash": "h2", "name": "剧"}])
        self.assertEqual(watcher.forget(["h1", "h9"]), 1)
        self.assertEqual([task["hash"] for task in watcher.snapshot()], ["h2"])
        self.assertEqual([task["hash"] for task in self.watcher(FakeCloud()).snapshot()], ["h2"])   # 存下来了

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "state.json"
        self.now = 1000.0

    def watcher(self, cloud):
        return jobs.Watcher(cloud, self.path, clock=lambda: self.now, log=lambda *args, **kwargs: None)

    def test_finished_task_is_sent_to_the_nas_once(self):
        cloud = FakeCloud(tasks=[{"info_hash": "h1", "name": "电影", "status": 1}])
        watcher = self.watcher(cloud)
        watcher.watch([{"info_hash": "h1", "url": MAGNET, "state": True}, {"url": "no-hash"}])
        watcher.tick()
        self.assertEqual(watcher.snapshot()[0]["status"], jobs.WAITING)
        cloud.tasks[0]["status"] = 2
        watcher.tick()
        self.assertEqual(watcher.snapshot()[0]["status"], jobs.WAITING, "result not moved into the drive yet")
        cloud.result = {"n": "电影", "pc": "pc1", "is_dir": True}
        watcher.tick()
        watcher.tick()
        self.assertEqual(cloud.downloads, [[cloud.result]])
        reloaded = self.watcher(FakeCloud())
        self.assertEqual([(t["hash"], t["status"], t["name"]) for t in reloaded.snapshot()], [("h1", jobs.SENT, "电影")])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_failures_expiry_and_idle_ticks(self):
        cloud = FakeCloud(tasks=[{"info_hash": "bad", "status": -1}])
        watcher = self.watcher(cloud)
        watcher.tick()
        self.assertEqual(cloud.calls, [], "no pending tasks means no 115 requests")
        watcher.watch([{"info_hash": "bad", "url": "u1"}, {"info_hash": "gone", "url": "u2"}])
        watcher.tick()
        states = {task["hash"]: task["status"] for task in watcher.snapshot()}
        self.assertEqual(states, {"bad": jobs.FAILED, "gone": jobs.WAITING})
        self.now += jobs.KEEP_SECONDS + 1
        watcher.tick()
        states = {task["hash"]: task["status"] for task in watcher.snapshot()}
        self.assertEqual(states, {"gone": jobs.FAILED})

    def test_failed_move_into_the_drive_is_reported(self):
        cloud = FakeCloud(tasks=[{"info_hash": "h1", "name": "电影", "status": 2, "move": -1}],
                          result={"n": "电影", "pc": "pc1", "is_dir": True})
        watcher = self.watcher(cloud)
        watcher.watch([{"info_hash": "h1", "url": MAGNET}])
        watcher.tick()
        self.assertEqual(watcher.snapshot()[0]["status"], jobs.FAILED)
        self.assertEqual(cloud.downloads, [])

    def test_new_tasks_are_checked_often_for_a_while(self):
        watcher = self.watcher(FakeCloud())
        self.assertEqual(watcher.delay(), watcher.interval)
        watcher.watch([{"info_hash": "h1", "url": MAGNET}])
        self.assertTrue(watcher.wake.is_set())
        self.assertEqual(watcher.delay(), jobs.FAST_INTERVAL)
        self.now += jobs.FAST_SECONDS
        self.assertEqual(watcher.delay(), watcher.interval)

    def test_single_file_mode_downloads_single_files_and_skips_multi_file_folders(self):
        tasks = [
            {"info_hash": "single_file", "name": "solo.mp4", "status": 2, "file_id": "10"},
            {"info_hash": "one_in_dir", "name": "wrapper", "status": 2, "file_id": "20"},
            {"info_hash": "multi_dir", "name": "pack", "status": 2, "file_id": "30"},
        ]
        results = {
            "single_file": {"n": "solo.mp4", "pc": "pcs1", "is_dir": False},
            "one_in_dir": {"n": "wrapper", "pc": "pcd2", "is_dir": True},
            "multi_dir": {"n": "pack", "pc": "pcd3", "is_dir": True},
        }
        listings = {
            "20": {"truncated": False, "items": [{"name": "inner.mkv", "pc": "pci2", "is_dir": False}]},
            "30": {"truncated": False, "items": [
                {"name": "ep1.mkv", "pc": "pce1", "is_dir": False},
                {"name": "ep2.mkv", "pc": "pce2", "is_dir": False},
            ]},
        }
        cloud = FakeCloud(tasks=tasks, result=results, listings=listings)
        watcher = self.watcher(cloud)
        self.assertTrue(watcher.auto_single)
        watcher.watch([{"info_hash": t["info_hash"], "name": t["name"]} for t in tasks], mode="single")
        watcher.tick()
        self.assertEqual(cloud.downloads, [
            [{"n": "solo.mp4", "pc": "pcs1", "is_dir": False}],
            [{"n": "inner.mkv", "pc": "pci2", "is_dir": False}],
        ])
        states = {t["hash"]: t["status"] for t in watcher.snapshot()}
        self.assertEqual(states, {"single_file": jobs.SENT, "one_in_dir": jobs.SENT})
        # Toggling auto_single off persists and drops pending single-mode tasks while keeping whole-task watches.
        watcher.watch([{"info_hash": "pending_single", "name": "s"}, {"info_hash": "pending_all", "name": "a"}], mode="single")
        watcher.watch([{"info_hash": "pending_all", "name": "a"}], mode="all")
        watcher.set_auto_single(False)
        reloaded = self.watcher(FakeCloud())
        self.assertFalse(reloaded.auto_single)
        remaining = {t["hash"] for t in reloaded.snapshot() if t["status"] == jobs.WAITING}
        self.assertEqual(remaining, {"pending_all"})


class FakeWatcher:
    def __init__(self, auto_single=True):
        self.watched = []
        self.modes = []
        self.auto_single = auto_single

    def set_auto_single(self, enabled):
        self.auto_single = bool(enabled)
        return self.auto_single

    def watch(self, added, mode="all"):
        self.watched.extend(added)
        self.modes.append((mode, [item.get("info_hash") for item in added]))

    def snapshot(self):
        return [{"hash": "h1", "name": "n", "status": jobs.WAITING}]

    def forget(self, hashes):
        return sum(1 for value in hashes if value == "h1" * 4)


class ServerCloud:
    def __init__(self):
        self.calls, self.error, self.live = [], None, None
        self.paged = {}  # stat -> pages of tasks, for reading a whole list

    def _maybe_fail(self):
        if self.error:
            raise self.error

    def status(self):
        return {"browser": True, "logged_in": True, "user_id": "42"}

    def add_offline(self, urls, folder=""):
        self._maybe_fail()
        self.calls.append(("offline", urls))
        return {"state": True, "result": [{"state": True, "info_hash": "h1", "url": urls[0]},
                                          {"state": False, "url": "x", "error_msg": "任务已存在"}]}

    # 115's lists by stat: running, failed, finished, and 0 = unfiltered.
    OFFLINE = {client.RUNNING: [{"info_hash": "h1", "name": "电影", "status": 1, "percentDone": 50.5, "size": 9,
                                 "add_time": 20}],
               client.FAILED: [{"info_hash": "h3", "name": "坏", "status": -1, "add_time": 30}],
               client.DONE: [{"info_hash": "h2", "name": "剧", "status": 2, "move": 1, "pick_code": "pc2", "add_time": 10}],
               0: []}

    def offline_lists(self, lists):
        self.calls.append(("lists", lists))
        return [{"tasks": self.paged[stat][page - 1] if page <= len(self.paged[stat]) else [],
                 "count": sum(map(len, self.paged[stat])), "page_count": len(self.paged[stat])} if stat in self.paged
                else {"tasks": self.OFFLINE[stat] if page == 1 else [], "count": 10 + stat} for stat, page in lists]

    def search_drive(self, q, offset=0, cid="0"):
        self._maybe_fail()
        self.calls.append(("search", q, offset, cid))
        return links.search_listing({"count": 1, "data": [{"n": "a.mkv", "cid": "7", "fid": "9", "pc": "pcf", "s": 1}]},
                                    q, offset)

    def offline_tasks(self, page=1, stat=0):
        return self.offline_lists([(stat, page)])[0]

    def resolve(self, parts):
        self._maybe_fail()
        self.calls.append(("resolve", parts))
        return {"n": parts[-1], "pc": "pc1", "is_dir": True}

    def download(self, items):
        self._maybe_fail()
        self.calls.append(("download", items))

    def share(self, share_code, receive_code, page, items=None):
        self.calls.append(("share", share_code, receive_code, page, items))
        return [item["n"] for item in items] if items else ["a", "b"]

    def open_path(self, parts, order=None):
        self.calls.append(("open", parts, order))
        return {"kind": "drive", "cid": "5", "items": [], "focus": parts[-1]}

    def browse_drive(self, cid, offset=0, order=None):
        self.calls.append(("drive", cid, offset, order["sort"], order["asc"]))
        return {"kind": "drive", "cid": cid, "items": []}

    def browse_share(self, share_code, receive_code, cid="", offset=0):
        self.calls.append(("browse_share", share_code, receive_code, cid, offset))
        return {"kind": "share", "cid": cid, "items": []}

    def find_offline(self, info_hash):
        return {"info_hash": "h1", "name": "电影", "status": 2, "pick_code": "pc1", "file_category": 0} if info_hash == "h1" * 4 else None

    def offline_content(self, task, order=None):
        self.calls.append(("content", order["sort"], order["asc"]))
        return {"kind": "drive", "cid": "50", "items": [], "result": {"n": task["name"], "pc": "pc1", "is_dir": True}}

    def transfers(self):
        self._maybe_fail()
        return self.live

    def delete_files(self, ids, pid=""):
        self._maybe_fail()
        self.calls.append(("delete", ids, pid))

    def delete_offline(self, hashes, files=False):
        self._maybe_fail()
        self.calls.append(("remove", hashes, files))


class ServerTests(unittest.TestCase):
    def test_a_busy_history_does_not_break_live_progress(self):
        self.cloud.live = [{"id": "1", "name": "test.bin", "status": 2, "progress": 0}]
        with patch.object(history, "recent_downloads", side_effect=sqlite3.OperationalError("database is locked")):
            status, _, body = self.request("GET", "/api/transfers")
        self.assertEqual(status, 200)
        item = json.loads(body)["items"][0]
        self.assertEqual((item["state"], item["progress"]), ("done", 1))

    def test_drive_and_offline_deletes(self):
        self.assertEqual(self.post("/api/delete", {"ids": ["42", "43"], "pid": "5"}), (200, {"count": 2}))
        self.assertEqual(self.cloud.calls[-1], ("delete", ["42", "43"], "5"))
        self.assertEqual(self.post("/api/delete", {"ids": ["42"], "pid": "../x"})[1], {"count": 1})
        self.assertEqual(self.cloud.calls[-1], ("delete", ["42"], ""))                 # 不像目录 ID 的 pid 不传
        self.assertEqual(self.post("/api/delete", {"ids": ["0"]})[0], 400)
        self.assertEqual(self.post("/api/offline/delete", {"hashes": ["h1" * 4], "files": True}),
                         (200, {"count": 1, "files": True, "forgotten": 1}))
        self.assertEqual(self.cloud.calls[-1], ("remove", ["h1" * 4], True))
        self.assertEqual(self.post("/api/offline/delete", {"hashes": []})[0], 400)
        self.cloud.error = RuntimeError("115 失败")
        self.assertEqual(self.post("/api/delete", {"ids": ["42"]})[0], 502)

    def test_drive_search(self):
        status, _, body = self.request("GET", "/api/search?q=%20a%20&offset=100&cid=7")
        self.assertEqual((status, json.loads(body)["kind"], json.loads(body)["items"][0]["parent"]), (200, "search", "7"))
        self.assertEqual(self.cloud.calls[-1], ("search", "a", 100, "7"))
        self.request("GET", "/api/search?q=a")
        self.assertEqual(self.cloud.calls[-1], ("search", "a", 0, "0"))
        for query in ("", "q=", "q=%20", "q=a&offset=x", "q=a&cid=..%2F1", "q=" + "x" * 101):
            self.assertEqual(self.request("GET", "/api/search?" + query)[0], 400, query)

    def test_searching_cloud_tasks_reads_a_list_at_most_once_a_minute(self):
        now = [100.0]
        self.app.clock = lambda: now[0]
        tasks = [{"info_hash": f"{i:040x}", "name": f"Movie {i:03d}" if i % 3 else f"其他 {i}", "status": 2,
                  "add_time": 1000 + i} for i in range(1, 71)]
        self.cloud.paged = {0: [tasks[start:start + 30] for start in range(0, 70, 30)]}
        lists = lambda: [call[1] for call in self.cloud.calls if call[0] == "lists"]  # noqa: E731
        status, _, body = self.request("GET", "/api/offline?q=movie")
        data = json.loads(body)
        self.assertEqual((status, data["count"], data["q"], len(data["tasks"])), (200, 47, "movie", 30))
        self.assertEqual(data["tasks"][0]["name"], "Movie 070")                     # newest first
        self.assertEqual(lists(), [[(0, 1)], [(0, 2), (0, 3)]])                    # the rest in one round trip
        data = json.loads(self.request("GET", "/api/offline?q=MOVIE&page=2")[2])
        self.assertEqual((data["count"], len(data["tasks"])), (47, 17))
        data = json.loads(self.request("GET", f"/api/offline?state=all&q={3:040x}")[2])
        self.assertEqual([task["name"] for task in data["tasks"]], ["其他 3"])       # an info_hash matches too
        self.assertEqual(len(lists()), 2, "paging and typing reuse the read")
        self.post("/api/offline/delete", {"hashes": [tasks[0]["info_hash"]]})
        self.request("GET", "/api/offline?q=movie")
        self.assertEqual(len(lists()), 4, "deleting starts over")
        now[0] += 61
        self.request("GET", "/api/offline?q=movie")
        self.assertEqual(len(lists()), 6, "a minute later the list is read again")
        self.cloud.paged[client.DONE] = [[tasks[0], tasks[2]]]
        data = json.loads(self.request("GET", "/api/offline?state=done&q=movie")[2])
        self.assertEqual([task["name"] for task in data["tasks"]], ["Movie 001"])
        for query in ("q=" + "x" * 101, "state=bad&q=x"):
            self.assertEqual(self.request("GET", "/api/offline?" + query)[0], 400, query)
        self.assertIn("counts", json.loads(self.request("GET", "/api/offline?q=%20")[2]), "a blank q lists as before")

    def test_nas_files_are_deleted_only_inside_the_download_folder(self):
        root = Path(self.temporary.name) / "Downloads"
        (root / "剧集" / "第1季").mkdir(parents=True)
        outside = Path(self.temporary.name) / "outside.mkv"
        files = {"done": root / "电影.mkv", "nested": root / "剧集" / "第1季" / "01.mkv", "running": root / "新.mkv",
                 "keep": root / "剧集" / "说明.txt"}
        for path in (*files.values(), outside, root / "新.mkv.crdownload"):
            path.write_bytes(b"x")
        (root / "链接.mkv").symlink_to(outside)
        database = Path(self.temporary.name) / "Default/History"
        database.parent.mkdir()
        connection = sqlite3.connect(database)
        connection.execute("CREATE TABLE downloads (id INTEGER PRIMARY KEY, target_path TEXT, current_path TEXT, "
                           "received_bytes INT, total_bytes INT, state INT, start_time INT, end_time INT)")
        rows = [(1, files["done"], 1), (2, files["nested"], 1), (3, files["running"], 0), (4, outside, 1),
                (5, root / "链接.mkv", 1), (6, root / "早删了.mkv", 1), (7, root / ".." / "outside.mkv", 1)]
        connection.executemany("INSERT INTO downloads VALUES (?,?,?,1,1,?,?,1)",
                               [(i, str(p), str(p) + ".crdownload" if state == 0 else str(p), state, 1000 - i)
                                for i, p, state in rows])
        connection.commit()
        connection.close()
        self.app.download_root = root
        listed = json.loads(self.request("GET", "/api/local?limit=3")[2])["downloads"]
        self.assertEqual(len(listed), 3)
        status, result = self.post("/api/local/delete", {"ids": [1, 2, 3, 4, 5, 6, 7, 99]})
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in result["deleted"]], [1, 2])
        self.assertEqual([item["id"] for item in result["missing"]], [6])
        self.assertEqual({item["id"]: item["error"] for item in result["failed"]},     # 5 是指到目录外的符号链接
                         {3: "还在下载，先在 115 浏览器里取消", 4: "文件不在下载目录里", 5: "文件不在下载目录里",
                          7: "文件不在下载目录里", 99: "下载记录里没有它"})
        self.assertFalse(files["done"].exists())
        self.assertFalse((root / "剧集" / "第1季").exists())                           # 删空的文件夹一起删
        self.assertTrue(files["keep"].exists() and files["running"].exists() and outside.exists())
        self.assertTrue((root / "链接.mkv").is_symlink())
        exists = {row["id"]: row["exists"] for row in json.loads(self.request("GET", "/api/local?limit=50")[2])["downloads"]}
        self.assertEqual((exists[1], exists[3]), (False, True))
        self.assertEqual(self.post("/api/local/delete", {"ids": []})[0], 400)
        self.assertEqual(self.request("GET", "/api/local?limit=x")[0], 400)

    def setUp(self):
        self.cloud, self.watcher = ServerCloud(), FakeWatcher()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.app = app = server.App(self.cloud, self.watcher, "115", auth.encode("Check123"), self.temporary.name)
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.handler_for(app))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def request(self, method, path, body=None, headers=None, password="Check123"):
        headers = dict(headers or {})
        if password is not None:
            headers["Authorization"] = "Basic " + base64.b64encode(f"115:{password}".encode()).decode()
        connection = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read()
            return response.status, dict(response.getheaders()), data
        finally:
            connection.close()

    def post(self, path, payload, headers=None):
        status, _, data = self.request("POST", path, json.dumps(payload), {"Content-Type": "application/json", **(headers or {})})
        return status, json.loads(data)

    def test_endpoints_are_listed_for_the_cli(self):
        status, _, data = self.request("GET", "/api/endpoints")
        paths = {item["path"] for item in json.loads(data)["endpoints"]}
        self.assertEqual(status, 200)
        self.assertLessEqual({"/api/status", "/api/inspect", "/api/transfers", "/api/endpoints"}, paths)

    def test_complete_reference_and_openapi_cover_every_operation(self):
        spec = json.loads(self.request("GET", "/openapi.json")[2])
        docs = json.loads(self.request("GET", "/api/endpoints")[2])
        self.assertEqual(len(docs["endpoints"]), 18)
        self.assertEqual(spec["security"], [{"desktopBasic": []}])
        for item in docs["endpoints"]:
            operation = spec["paths"][item["path"]][item["method"].lower()]
            self.assertEqual(operation["operationId"], item["cmd"])
            self.assertEqual(operation["responses"]["200"]["content"]["application/json"]["example"], item["response_example"])
            self.assertTrue(item["notes"])
            self.assertTrue(item["response_fields"])
            for param in item["params"]:
                self.assertIn("schema", param)
        body = spec["paths"]["/api/download"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual(body["anyOf"], [{"required": ["path"]}, {"required": ["items"]}])
        self.assertEqual(body["properties"]["items"]["maxItems"], links.MAX_ITEMS)
        self.assertEqual({e["status"] for e in docs["errors"]}, {400, 401, 403, 404, 409, 413, 415, 429, 500, 502, 503})

    def test_agent_resources_require_auth_and_client_is_self_contained(self):
        for path in ("/115dl.py", "/agent.md", "/openapi.json"):
            self.assertEqual(self.request("GET", path, password=None)[0], 401)
            self.assertEqual(self.request("GET", path)[0], 200)
        code, headers, source = self.request("GET", "/115dl.py")
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertEqual(source, (ROOT / "runtime/downloader/cli.py").read_bytes())
        script = Path(self.temporary.name) / "115dl.py"
        script.write_bytes(source)
        env = dict(os.environ, DOWNLOAD_API_URL=f"http://127.0.0.1:{self.httpd.server_address[1]}",
                   DOWNLOAD_API_USER="115", DOWNLOAD_API_PASSWORD="Check123")
        env.pop("DOWNLOAD_API_PASSWORD_FILE", None)
        result = subprocess.run([sys.executable, "-I", str(script), "--no-input", "--json", "status"],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["logged_in"])
        guide = self.request("GET", "/agent.md")[2].decode()
        self.assertNotIn("Check123", guide)
        self.assertIn("--no-input --json", guide)
        for item in apidocs.ENDPOINTS:
            self.assertIn(item["method"] + " " + item["path"], guide)

    def test_authentication_and_security_headers(self):
        status, headers, _ = self.request("GET", "/", password=None)
        self.assertEqual(status, 401)
        self.assertIn("Basic", headers["WWW-Authenticate"])
        self.assertEqual(self.request("GET", "/", password="wrong")[0], 401)
        status, headers, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("<title>115 下载</title>", page.decode())
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(self.request("GET", "/app.js")[0], 200)
        status, headers, _ = self.request("GET", "/icon.svg")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/svg+xml"))

    def test_repeated_failures_are_rate_limited(self):
        for _ in range(server.FAILURE_LIMIT):
            self.assertEqual(self.request("GET", "/api/status", password="wrong")[0], 401)
        self.assertEqual(self.request("GET", "/api/status")[0], 429)

    def test_posts_must_be_same_origin_json(self):
        port = self.httpd.server_address[1]
        self.assertEqual(self.request("POST", "/api/offline", "links=x", {"Content-Type": "application/x-www-form-urlencoded"})[0], 415)
        self.assertEqual(self.post("/api/offline", {"links": MAGNET}, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.post("/api/offline", {"links": MAGNET}, {"Origin": f"http://127.0.0.1:{port}"})[0], 200)
        self.assertEqual(self.request("POST", "/api/offline", "[1]", {"Content-Type": "application/json"})[0], 400)
        # The size is refused from the header, before any body is read.
        oversized = {"Content-Type": "application/json", "Content-Length": str(server.MAX_BODY + 1)}
        self.assertEqual(self.request("POST", "/api/offline", "{}", oversized)[0], 413)

    def test_offline_download_and_share_endpoints(self):
        status, data = self.post("/api/offline", {"links": MAGNET + "\n", "to_nas": True})
        self.assertEqual((status, data["added"]), (200, 1))
        self.assertEqual(data["failed"], [{"url": "x", "error": "任务已存在", "hash": ""}])
        self.assertEqual(data["tasks"], [{"hash": "h1", "name": MAGNET}])
        self.assertEqual([task["info_hash"] for task in self.watcher.watched], ["h1"])
        status, data = self.post("/api/download", {"path": "/电影/合集"})
        self.assertEqual((status, data["name"], data["is_dir"], data["count"]), (200, "合集", True, 1))
        self.assertIn(("download", [{"n": "合集", "pc": "pc1", "is_dir": True}]), self.cloud.calls)
        status, data = self.post("/api/download", {"items": [{"n": "a.mkv", "pc": "pca", "is_dir": False},
                                                             {"n": "b", "pc": "pcb", "is_dir": True}]})
        self.assertEqual((status, data["count"], data["names"]), (200, 2, ["a.mkv", "b"]))
        self.assertEqual(self.post("/api/download", {"items": [{"n": "../a", "pc": "p", "is_dir": False}]})[0], 400)
        status, data = self.post("/api/share", {"url": "https://115cdn.com/s/swabc?password=x1y2"})
        self.assertEqual((status, data["count"]), (200, 2))
        self.assertIn(("share", "swabc", "x1y2", "https://115cdn.com/s/swabc?password=x1y2", None), self.cloud.calls)
        status, data = self.post("/api/share", {"url": "https://115cdn.com/s/swabc", "receive_code": "x1y2",
                                                "items": [{"n": "d", "sc": "6", "is_dir": True}]})
        self.assertEqual((status, data["names"]), (200, ["d"]))
        self.assertEqual(self.cloud.calls[-1][4], [{"n": "d", "pc": "", "is_dir": True, "sc": "6"}])
        status, data = self.post("/api/offline", {"links": "not a link"})
        self.assertEqual(status, 400)
        self.assertIn("无法识别", data["error"])
        # Settings toggle & single-file watch behavior on POST /api/offline
        self.assertEqual(json.loads(self.request("GET", "/api/settings")[2]), {"auto_single": True})
        self.assertTrue(json.loads(self.request("GET", "/api/status")[2])["auto_single"])
        status, data = self.post("/api/offline", {"links": MAGNET})
        self.assertEqual((status, data["to_nas"], data["auto_single"]), (200, False, True))
        self.assertEqual(self.watcher.modes[-1], ("single", ["h1"]))
        self.assertEqual(self.post("/api/settings", {"auto_single": False}), (200, {"auto_single": False}))
        status, data = self.post("/api/offline", {"links": MAGNET})
        self.assertEqual((status, data["auto_single"]), (200, False))
        self.assertEqual(self.post("/api/settings", {"auto_single": "yes"})[0], 400)
        self.assertEqual(self.post("/api/offline", {"links": MAGNET, "single_to_nas": "no"})[0], 400)

    def test_inspect_and_browse(self):
        status, data = self.post("/api/inspect", {"text": MAGNET})
        self.assertEqual((status, data), (200, {"kind": "links", "links": [MAGNET]}))
        self.assertFalse([call for call in self.cloud.calls if call[0] == "offline"], "inspecting adds nothing")
        status, data = self.post("/api/inspect", {"text": "/电影/a.mkv"})
        self.assertEqual((status, data["focus"]), (200, "a.mkv"))
        status, data = self.post("/api/inspect", {"text": "链接：https://115.com/s/swabc 访问码：q9w8"})
        self.assertEqual((status, data["share"]), (200, {"url": "https://115.com/s/swabc?password=q9w8", "receive_code": "q9w8"}))
        self.assertIn(("browse_share", "swabc", "q9w8", "", 0), self.cloud.calls)
        status, data = self.post("/api/browse", {"kind": "share", "url": "https://115.com/s/swabc", "receive_code": "q9w8", "cid": "6"})
        self.assertEqual((status, data["cid"]), (200, "6"))
        status, data = self.post("/api/browse", {"kind": "drive", "cid": "7"})
        self.assertEqual((status, data["cid"]), (200, "7"))
        self.assertEqual(self.post("/api/browse", {"kind": "drive"})[0], 200)
        self.assertEqual(self.cloud.calls[-1], ("drive", "0", 0, "time", False))
        self.assertEqual(self.post("/api/browse", {"kind": "drive", "cid": "7", "offset": 1150, "sort": "name", "asc": False})[0], 200)
        self.assertEqual(self.cloud.calls[-1], ("drive", "7", 1150, "name", False))
        self.assertEqual(self.post("/api/inspect", {"text": "/电影", "sort": "size"})[0], 200)
        self.assertEqual(self.cloud.calls[-1][2]["o"], "file_size")
        for body in ({"kind": "drive", "cid": "1 or 1"}, {"kind": "share", "url": "https://115.com/s/swabc", "cid": "x"},
                     {"kind": "drive", "offset": -1}, {"kind": "drive", "offset": "1e9"}, {"kind": "drive", "offset": True},
                     {"kind": "drive", "sort": "user_ptime"}, {"kind": "drive", "asc": "yes"}):
            self.assertEqual(self.post("/api/browse", body)[0], 400, body)
        self.assertEqual(self.post("/api/inspect", {"text": " "})[0], 400)

    def test_reads_and_errors(self):
        status, _, data = self.request("GET", "/api/offline")
        recent = json.loads(data)
        self.assertEqual([task["hash"] for task in recent["tasks"]], ["h3", "h1", "h2"], "newest first across the lists")
        self.assertEqual(recent["tasks"][1], {"hash": "h1", "name": "电影", "status": "下载中", "state": "downloading",
                                              "text": "下载中", "percent": 50.5, "size": 9, "speed": 0, "left": 0,
                                              "added": 20, "folder": False, "ready": False, "auto": jobs.WAITING})
        self.assertEqual((recent["tasks"][2]["state"], recent["tasks"][2]["ready"]), ("done", True))
        counts = {"running": 10 + client.RUNNING, "failed": 10 + client.FAILED, "done": 10 + client.DONE}
        self.assertEqual((recent["counts"], recent["count"]), (counts, sum(counts.values())))
        self.assertEqual(self.cloud.calls[-1], ("lists", [(client.RUNNING, 1), (client.FAILED, 1), (client.DONE, 1)]))
        listing = json.loads(self.request("GET", "/api/offline?state=done&page=2")[2])
        self.assertEqual((listing, self.cloud.calls[-1]), ({"tasks": [], "count": 10 + client.DONE},
                                                          ("lists", [(client.DONE, 2)])))
        self.request("GET", "/api/offline?page=2")
        self.assertEqual(self.cloud.calls[-1], ("lists", [(0, 2)]), "page alone keeps paging the unfiltered list")
        finished = dict(ServerCloud.OFFLINE[client.RUNNING][0], status=2, move=1, pick_code="pc1")
        with patch.dict(ServerCloud.OFFLINE, {client.DONE: [finished]}):
            tasks = json.loads(self.request("GET", "/api/offline")[2])["tasks"]
        self.assertEqual([(task["hash"], task["state"]) for task in tasks], [("h3", "failed"), ("h1", "done")],
                         "a task caught finishing between the requests is listed once, as finished")
        self.assertEqual(self.request("GET", "/api/offline?state=stuck")[0], 400)
        status, _, data = self.request("GET", "/api/offline/content?hash=" + "h1" * 4 + "&sort=name&asc=1")
        listing = json.loads(data)
        self.assertEqual((status, listing["result"]["pc"], listing["task"]["ready"]), (200, "pc1", True))
        self.assertEqual(self.cloud.calls[-1], ("content", "name", True))
        self.assertEqual(self.request("GET", "/api/offline/content?hash=" + "h1" * 4 + "&asc=up")[0], 400)
        self.assertEqual(self.request("GET", "/api/offline/content?hash=" + "h2" * 4)[0], 400)
        self.assertEqual(self.request("GET", "/api/offline/content?hash=../x")[0], 400)
        self.assertEqual(json.loads(self.request("GET", "/api/local")[2]), {"downloads": []})
        self.assertEqual(self.request("GET", "/api/unknown")[0], 404)
        for error, code in ((client.NotLoggedIn("请登录"), 409), (client.VerificationRequired("验证"), 409),
                            (client.BrowserUnavailable("未运行"), 503), (RuntimeError("115 失败"), 502),
                            (KeyError("bug"), 500)):
            self.cloud.error = error
            status, data = self.post("/api/download", {"path": "/a"})
            self.assertEqual(status, code, error)
            self.assertTrue(data["error"])

    def test_history_mode_reports_progress_from_the_partial_file(self):
        partial = Path(self.temporary.name) / "movie.mkv.crdownload"
        partial.write_bytes(b"x" * 4000)
        database = Path(self.temporary.name) / "Default/HistoryEx"
        database.parent.mkdir()
        connection = sqlite3.connect(database)
        connection.execute("CREATE TABLE downloads (id INTEGER PRIMARY KEY, target_path TEXT, current_path TEXT, "
                           "received_bytes INT, total_bytes INT, state INT, start_time INT, end_time INT)")
        connection.execute("INSERT INTO downloads VALUES (3, ?, ?, 0, 10000, 0, ?, 0)",
                           (str(Path(self.temporary.name) / "movie.mkv"), str(partial),
                            (1_700_000_000 + 11644473600) * 1_000_000))
        connection.commit()
        connection.close()
        self.cloud.error = client.BrowserUnavailable("传输列表没有打开")
        data = json.loads(self.request("GET", "/api/transfers")[2])
        self.assertEqual((data["live"], data["active"]), (False, 1))
        self.assertEqual((data["items"][0]["id"], data["items"][0]["state"], data["items"][0]["progress"]),
                         ("h3", "downloading", 0.4))
        self.assertEqual((data["items"][0]["local_id"], data["items"][0]["exists"]), (3, None))   # 还在下载：不说在不在

    def test_transfers_are_live_or_fall_back_to_history(self):
        self.cloud.live = [
            {"id": "7", "name": "a.mkv", "status": 0, "progress": 0.5, "speed": "2.00MB/s", "remain": 30,
             "received": "1.00GB", "total": "2.00GB"},
            {"id": "9", "name": "b.mkv", "status": 0, "progress": 0.25, "speed": "1.00MB/s", "remain": 90,
             "received": "0B", "total": "6.00GB"},
            {"id": "8", "name": "c.iso", "status": 2, "progress": 1, "received": "1.00GB", "total": "1.00GB",
             "ended": "2026-10-11 12:00:00"}]
        data = json.loads(self.request("GET", "/api/transfers")[2])
        self.assertEqual((data["live"], data["active"], data["speed"]), (True, 2, "3.0 MB/s"))
        self.assertEqual([item["name"] for item in data["items"]], ["b.mkv", "a.mkv", "c.iso"])
        self.assertAlmostEqual(data["progress"], (1 + 1.5) / 8)
        self.assertEqual((data["items"][0]["received"], data["items"][0]["total"]), ("", "6.0 GB"))
        self.cloud.error = client.BrowserUnavailable("未运行")
        data = json.loads(self.request("GET", "/api/transfers")[2])
        self.assertEqual((data["live"], data["items"], data["active"], data["progress"]), (False, [], 0, None))


class ViewTests(unittest.TestCase):
    def test_partial_file_size_is_the_running_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            partial = Path(directory) / "a.mkv.crdownload"
            partial.write_bytes(b"x" * 300)
            row = {"id": 9, "name": "a.mkv", "current_path": str(partial), "received": 0, "total": 1000,
                   "key": "downloading", "finished": None}
            self.assertEqual(server.disk_bytes(row), 300)
            item = server.history_transfer(row, 0, server.disk_bytes(row), 100.0)
            self.assertEqual((item["id"], item["progress"], item["speed"], item["remain"]), ("h9", 0.3, "100 B/s", 7))
            partial.write_bytes(b"x" * 1000)  # Grown to its final size up front: no progress evidence.
            self.assertIsNone(server.disk_bytes(row))
            self.assertIsNone(server.disk_bytes(dict(row, key="done")))
            self.assertIsNone(server.disk_bytes(dict(row, current_path=str(Path(directory) / "missing"))))

    def test_a_frozen_transfer_page_takes_progress_from_the_partial_file(self):
        live = {"id": 5, "name": "a.mkv", "status": 0, "progress": 0, "speed": "", "received": "", "total": ""}
        running = {"id": 5, "name": "a.mkv", "received": 0, "total": 2048, "key": "downloading"}
        item = server.live_transfers([live], [running], {"5": (1024, 512.0)})[0]
        self.assertEqual((item["state"], item["progress"], item["received"], item["total"]),
                         ("downloading", 0.5, "1.0 KB", "2.0 KB"))
        self.assertEqual((item["speed"], item["remain"]), ("512 B/s", 2))
        other = server.live_transfers([dict(live, id=6)], [running], {"5": (1024, 512.0)})[0]
        self.assertEqual(other["progress"], 0, "another task's file never moves this one")

    def test_uninitialized_115_transfer_sentinel_and_115chrome_partial_files(self):
        stalled = {"id": 2480, "name": "a.mp4", "status": 0, "progress": 0,
                   "speed": "0B/s", "remain": 100000000, "received": "0B", "total": "0B"}
        view = server.transfer_view(stalled)
        self.assertEqual((view["state"], view["speed"], view["remain"], view["received"], view["total"]),
                         ("downloading", "", 0, "", ""))
        # When 115's transfer page sits at 0B/s + 100000000 remain, measured disk progress still fills in speed & ETA.
        running = {"id": 2480, "name": "a.mp4", "received": 0, "total": 4096, "key": "downloading"}
        merged = server.live_transfers([stalled], [running], {"2480": (1024, 512.0)})[0]
        self.assertEqual((merged["progress"], merged["speed"], merged["remain"]), (0.25, "512 B/s", 6))

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "video.mp4"
            part = Path(f"{target}.115chrome_42_0")
            cfg = Path(f"{target}.115chrome_42_0.cfg")
            part.write_bytes(b"x" * 600)
            cfg.write_bytes(b"c" * 64)
            row = {"id": 42, "name": "video.mp4", "path": str(target), "current_path": str(target),
                   "received": 0, "total": 1000, "key": "downloading", "finished": None}
            self.assertEqual(server.disk_bytes(row), 600)
            self.assertEqual(server.disk_bytes(dict(row, current_path="")), 600)

            # Orphaned .115chrome_<id>_0 + .cfg files from an interrupted/failed transfer are cleaned by delete_local.
            profile = Path(directory) / "profile"
            database = profile / "Default/HistoryEx"
            database.parent.mkdir(parents=True)
            connection = sqlite3.connect(database)
            connection.execute("CREATE TABLE downloads (id INTEGER PRIMARY KEY, target_path TEXT, current_path TEXT, "
                               "received_bytes INT, total_bytes INT, state INT, start_time INT, end_time INT)")
            connection.execute("INSERT INTO downloads VALUES (42, ?, '', 0, 1000, 3, 1000, 1001)", (str(target),))
            connection.commit()
            connection.close()
            outcome = server.delete_local(profile, [42], directory)
            self.assertEqual(outcome["deleted"], [{"id": 42, "name": "video.mp4"}])
            self.assertFalse(part.exists())
            self.assertFalse(cfg.exists())

    def test_speed_comes_from_successive_polls(self):
        with tempfile.TemporaryDirectory() as directory:
            partial = Path(directory) / "a.crdownload"
            partial.write_bytes(b"x" * 100)
            now = [10.0]
            app = server.App(None, None, "115", "x", directory, clock=lambda: now[0])
            row = {"id": 1, "name": "a", "current_path": str(partial), "received": 0, "total": 10_000,
                   "key": "downloading"}
            self.assertEqual(app._measure([row]), {"1": (100, 0.0)})
            partial.write_bytes(b"x" * 300)
            now[0] = 12.0
            self.assertEqual(app._measure([row]), {"1": (300, 100.0)})
            self.assertEqual(app._measure([]), {})
            self.assertEqual(app.samples, {}, "finished downloads drop their samples")

    def test_completed_history_corrects_stale_native_state_without_matching_other_tasks(self):
        row = {"id": 5, "name": "test.bin", "received": 1024, "total": 1024,
               "key": "done", "finished": 1700000000}
        live = {"id": 5, "name": "test.bin", "status": 0, "progress": 0, "speed": "1MB/s"}
        item = server.live_transfers([live], [row])[0]
        self.assertEqual((item["state"], item["progress"], item["speed"]), ("done", 1, ""))
        self.assertEqual(server.transfers_view([item], True)["active"], 0)
        for other in (dict(live, id=6), dict(live, name="another.bin")):
            self.assertEqual(server.live_transfers([other], [row])[0]["state"], "downloading")
        for code, expected in ((2, "done"), (3, "failed")):
            self.assertEqual(server.live_transfers([dict(live, status=code)], [row])[0]["state"], expected)
        verifying = server.live_transfers([dict(live, hash=0.5)], [row])[0]
        self.assertEqual((verifying["state"], verifying["verify"]), ("verifying", 0.5))

    def test_completed_tasks_do_not_keep_zero_or_missing_progress(self):
        for progress in (0, None, 0.5):
            done = server.transfer_view({"id": 1, "status": 2, "progress": progress})
            self.assertEqual((done["state"], done["progress"]), ("done", 1))
            summary = server.transfers_view([done], True)
            self.assertEqual((summary["active"], summary["progress"]), (0, None))
        for task in ({"status": 2, "percentDone": 0}, {"status": 1, "display_status": "finished"}):
            self.assertEqual(server.offline_view(task)["percent"], 100)
        # Multi-file torrents that omit pick_code on the task row but provide file_id + name are still ready to pick.
        self.assertTrue(server.offline_view({"status": 2, "file_id": "998877", "name": "pack", "file_category": "0"})["ready"])
        self.assertFalse(server.offline_view({"status": 2, "file_id": "0", "name": "pack", "file_category": "0"})["ready"])
        self.assertFalse(server.offline_view({"status": 2, "file_id": "998877", "name": "pack", "move": "0"})["ready"])
        self.assertFalse(server.offline_view({"status": 2, "file_id": "998877", "name": "pack", "move": "-1"})["ready"])

    def test_running_progress_falls_back_to_bytes_without_claiming_completion(self):
        item = {"id": 1, "status": 0, "progress": 0, "received": "512MB", "total": "1GB"}
        self.assertEqual(server.transfer_view(item)["progress"], 0.5)
        same_size = server.transfer_view(dict(item, received="1GB"))
        self.assertEqual((same_size["state"], same_size["progress"]), ("downloading", 1))
        self.assertEqual(server.transfer_view(dict(item, total="unknown"))["progress"], 0)
        self.assertEqual(server.transfer_view(dict(item, progress=0.6))["progress"], 0.6)
        verifying = server.transfer_view(dict(item, hash=0.25))
        self.assertEqual((verifying["state"], verifying["progress"], verifying["verify"]), ("verifying", 1, 0.25))
        self.assertEqual(server.transfer_view(dict(item, status=3))["progress"], 0)

    def test_amounts(self):
        self.assertEqual(server.amount("1.5MB/s"), 1.5 * 1024 ** 2)
        self.assertEqual(server.amount("812.00KB"), 812 * 1024)
        self.assertEqual(server.amount("0B"), 0)
        self.assertIsNone(server.amount("大小未知"))
        self.assertEqual([server.human_size(value) for value in (0, 812, 2048, 5.3 * 1024 ** 3, 812 * 1024 ** 2)],
                         ["0 B", "812 B", "2.0 KB", "5.3 GB", "812 MB"])

    def test_transfer_states(self):
        base = {"id": 1, "name": "a", "progress": 1, "total": "unknown"}
        self.assertEqual(server.transfer_view(dict(base, status=0, paused=True))["state"], "paused")
        verifying = server.transfer_view(dict(base, status=0, hash=0.4))
        self.assertEqual((verifying["state"], verifying["verify"], verifying["total"]), ("verifying", 0.4, ""))
        # Folders keep downloading other files after one file is verified.
        self.assertEqual(server.transfer_view(dict(base, status=0, hash=1, folder=True))["state"], "downloading")
        self.assertEqual([server.transfer_view(dict(base, status=code))["state"] for code in (1, 2, 3, 4, 9)],
                         ["paused", "done", "failed", "waiting", "waiting"])

    def test_finished_transfers_carry_their_download_id_and_whether_the_file_is_still_there(self):
        with tempfile.TemporaryDirectory() as directory:
            kept = Path(directory) / "kept.mkv"
            kept.write_bytes(b"x")
            rows = [{"id": 5, "name": "kept.mkv", "path": str(kept), "received": 1, "total": 1, "key": "done", "finished": 1},
                    {"id": 6, "name": "gone.mkv", "path": str(Path(directory) / "gone.mkv"), "received": 1, "total": 1,
                     "key": "done", "finished": 1},
                    {"id": 7, "name": "run.mkv", "path": str(Path(directory) / "run.mkv"), "received": 0, "total": 9,
                     "key": "downloading", "finished": None}]
            live = [{"id": 5, "name": "kept.mkv", "status": 2}, {"id": 6, "name": "gone.mkv", "status": 2},
                    {"id": 7, "name": "run.mkv", "status": 0}, {"id": 8, "name": "new.mkv", "status": 2},
                    {"id": 5, "name": "renamed.mkv", "status": 2}]
            self.assertEqual([(item["local_id"], item["exists"]) for item in server.live_transfers(live, rows)],
                             [(5, True), (6, False), (7, None), (None, None), (None, None)])
            history_items = [server.history_transfer(row, index) for index, row in enumerate(rows)]
            self.assertEqual([(item["local_id"], item["exists"]) for item in history_items], [(5, True), (6, False), (7, None)])
            no_path = server.history_transfer({"name": "a", "received": 1, "total": 1, "key": "done", "finished": None}, 0)
            self.assertEqual((no_path["local_id"], no_path["exists"]), (None, None))
            self.assertEqual((server.transfer_view({"id": 1, "status": 2})["local_id"],
                              server.transfer_view({"id": 1, "status": 2})["exists"]), (None, None))

    def test_history_rows_become_transfers(self):
        row = {"name": "a.iso", "received": 512, "total": 1024, "key": "downloading", "finished": None}
        self.assertEqual(server.history_transfer(row, 3)["progress"], 0.5)
        self.assertEqual(server.history_transfer(row, 3)["id"], "h3")
        self.assertEqual(server.history_transfer(dict(row, key="done", total=0), 0)["progress"], 1.0)


LOGIN = [{"name": name, "value": "v" + name, "domain": ".115.com", "path": "/", "secure": True,
          "httpOnly": True, "sameSite": "None"} for name in ("CID", "SEID", "UID", "KID")]


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "115-session.json"
        self.now = 1000.0

    def keeper(self, browser, **kwargs):
        return session.SessionKeeper(browser.cloud(), self.path, clock=lambda: self.now,
                                     log=lambda *a, **k: None, **kwargs)

    def present(self, browser):
        return {cookie["name"]: cookie for cookie in session.login_cookies(browser.connect("ws://browser"))}

    def test_saves_login_cookies_and_restores_them_after_a_restart(self):
        # acw_tc is not a login cookie and must not be saved.
        browser = FakeBrowser(cookies=LOGIN + [{"name": "acw_tc", "value": "x", "domain": "115.com"}])
        keeper = self.keeper(browser)
        self.assertTrue(keeper.save())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        saved = json.loads(self.path.read_text())
        self.assertEqual({cookie["name"] for cookie in saved["cookies"]}, {"CID", "SEID", "UID", "KID"})
        unchanged = self.path.stat().st_mtime_ns
        self.assertTrue(keeper.save())  # No change, so the file is not rewritten.
        self.assertEqual(self.path.stat().st_mtime_ns, unchanged)
        browser.cookies.clear()  # A restart dropped the session cookies.
        self.assertFalse(self.present(browser))
        self.assertTrue(keeper.restore())
        restored = self.present(browser)
        self.assertEqual(set(restored), {"CID", "SEID", "UID", "KID"})
        self.assertTrue(all("expires" in cookie for cookie in restored.values()), "restored cookies must be persistent")
        self.assertFalse(keeper.restore(), "already logged in")

    def test_polls_fast_when_logged_out_and_survives_a_closed_browser(self):
        browser = FakeBrowser(cookies=LOGIN)
        keeper = self.keeper(browser)
        keeper.tick()
        self.assertTrue(keeper.logged_in)
        self.assertEqual(keeper._delay(), keeper.interval)
        browser.cookies.clear()
        keeper.tick()  # Logged out now; the next poll must be the fast one.
        self.assertFalse(keeper.logged_in)
        self.assertEqual(keeper._delay(), keeper.idle_interval)
        closed = session.SessionKeeper(FakeBrowser(up=False).cloud(), self.path,
                                       clock=lambda: self.now, log=lambda *a, **k: None)
        closed.tick()  # A closed browser must not raise.
        self.assertFalse(closed.logged_in)
        self.assertEqual(closed._delay(), closed.idle_interval)

    def test_save_needs_a_login_and_restore_needs_a_file(self):
        browser = FakeBrowser(cookies=[{"name": "CID", "value": "x", "domain": ".115.com"}])  # SEID/UID missing
        keeper = self.keeper(browser)
        self.assertFalse(keeper.save())
        self.assertFalse(self.path.exists())
        self.assertFalse(keeper.restore())

    def test_restore_stops_after_repeated_failures(self):
        browser = FakeBrowser(cookies=LOGIN)
        keeper = self.keeper(browser, retry=300)
        keeper.save()
        browser.cookies.clear()
        attempts = []
        keeper.restore = lambda: attempts.append(1)  # Pretends to inject; 115 keeps rejecting it.
        for _ in range(session.MAX_ATTEMPTS + 3):
            keeper.tick()
            self.now += 301  # Past the retry delay, so only the attempt cap stops it.
        self.assertEqual(len(attempts), session.MAX_ATTEMPTS)
        # A later tick that finds a login resets the counter, so a future loss retries.
        browser.cookies = {(c["name"], c["domain"]): dict(c) for c in LOGIN}
        keeper.tick()
        self.assertIsNone(keeper.attempt_mtime)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.cloud, self.watcher = ServerCloud(), FakeWatcher()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.app = app = server.App(self.cloud, self.watcher, "115", auth.encode("Check123"), self.temporary.name)
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.handler_for(app))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = ["--url", f"http://127.0.0.1:{self.httpd.server_address[1]}", "--user", "115", "--password", "Check123"]

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(self.base + list(args))
        return code, out.getvalue()

    def test_apis_status_and_download(self):
        code, out = self.run_cli("apis")
        self.assertEqual(code, 0)
        self.assertIn("/api/status", out)
        self.assertIn("inspect", out)
        with patch.object(server, "VERSION", "1.2.0"):
            self.assertEqual(self.run_cli("status")[1].splitlines(), ["115 已登录（user_id 42）", "服务端版本 1.2.0"])
            self.assertEqual(json.loads(self.run_cli("--json", "status")[1])["version"], "1.2.0")
        code, _ = self.run_cli("download", "--path", "/电影/合集")
        self.assertEqual(code, 0)
        self.assertIn(("download", [{"n": "合集", "pc": "pc1", "is_dir": True}]), self.cloud.calls)
        code, out = self.run_cli("--json", "offline")
        self.assertEqual([task["name"] for task in json.loads(out)["tasks"]], ["坏", "电影", "剧"])
        code, out = self.run_cli("offline")
        self.assertIn(f"进行中 {10 + client.RUNNING} · 失败 {10 + client.FAILED} · 已完成 {10 + client.DONE}", out)
        self.run_cli("offline", "--state", "done", "--page", "2")
        self.assertEqual(self.cloud.calls[-1], ("lists", [(client.DONE, 2)]))
        code, out = self.run_cli("settings", "--no-auto-single")
        self.assertEqual((code, out.strip()), (0, "单文件云下载完成后自动下载到 NAS：已关闭"))
        code, out = self.run_cli("--json", "settings", "--auto-single")
        self.assertEqual((code, json.loads(out)), (0, {"auto_single": True}))

    def test_search_and_task_search(self):
        code, out = self.run_cli("--json", "search", "a", "--offset", "100", "--cid", "7")
        self.assertEqual((code, json.loads(out)["kind"]), (0, "search"))
        self.assertEqual(self.cloud.calls[-1], ("search", "a", 100, "7"))
        code, out = self.run_cli("search", "a")
        self.assertIn("搜索「a」共 1 项", out)
        self.assertIn("a.mkv", out)
        code, out = self.run_cli("--json", "offline", "--q", "电影")
        self.assertEqual((code, json.loads(out)["q"], json.loads(out)["count"]), (0, "电影", 0))

    def test_wrong_password_reports_an_auth_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main([self.base[0], self.base[1], "--user", "115", "--password", "nope", "status"])
        self.assertEqual(code, 2)
        self.assertIn("认证", err.getvalue())

    def test_share_url_does_not_override_api_url(self):
        code, out = self.run_cli("--json", "share", "https://115cdn.com/s/abcd1234", "--code", "abcd")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["count"], 2)
        self.assertIn(("share", "abcd1234", "abcd", "https://115cdn.com/s/abcd1234?password=abcd", None), self.cloud.calls)

    def test_json_errors_include_http_status_and_local_errors_without_traceback(self):
        for args, expected in [(["--url", self.base[1], "--password", "wrong", "--json", "status"], 401),
                               (self.base + ["--json", "download", "--items", "bad-json"], None),
                               (["--json", "--invalid-flag"], None)]:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(args)
            self.assertEqual(code, 2)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(json.loads(err.getvalue())["status"], expected)
            self.assertNotIn("Traceback", err.getvalue())

    def test_password_file_and_no_input_mode(self):
        password_file = Path(self.temporary.name) / "password"
        password_file.write_text("Check123\n")
        with patch.dict(os.environ, {"DOWNLOAD_API_PASSWORD_FILE": str(password_file), "DOWNLOAD_API_PASSWORD": "wrong"}):
            code, _ = self.run_cli("--password", "", "--no-input", "status")
        self.assertEqual(code, 0)
        with patch.dict(os.environ, {}, clear=True), patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(cli.getpass, "getpass", side_effect=AssertionError("must not prompt")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = cli.main(["--no-input", "--json", "status"])
        self.assertEqual(code, 2)
        self.assertIn("缺少密码", json.loads(err.getvalue())["error"])


UA = "Mozilla/5.0 115Browser/27.0 (test)"


class Upstream115(BaseHTTPRequestHandler):
    """Stands in for 115's video CDN: everything is bound to the browser's User-Agent; Range works; a path listed in
    expired answers 403 (a signature that ran out)."""
    files = {"/sig1/ud.m3u8": b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nseg0.ts?t=1\n#EXTINF:10,\nseg1.ts?t=1\n#EXT-X-ENDLIST\n",
             "/sig2/ud.m3u8": b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nseg0.ts?t=2\n#EXTINF:10,\nseg1.ts?t=2\n#EXT-X-ENDLIST\n",
             "/sig1/seg1.ts": b"0123456789", "/sig2/seg1.ts": b"abcdefghij", "/origin.mkv": b"MKVDATA-0123456789"}
    expired = set()
    seen = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        type(self).seen.append((path, self.headers.get("User-Agent"), self.headers.get("Range")))
        if self.headers.get("User-Agent") != UA or path in type(self).expired or path not in self.files:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data, status = self.files[path], 200
        extra = {"Accept-Ranges": "bytes"}
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start, _, end = rng[6:].partition("-")
            start, end = int(start), int(end) if end else len(data) - 1
            extra["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
            data, status = data[start:end + 1], 206
        self.send_response(status)
        content_type = "application/vnd.apple.mpegurl" if path.endswith(".m3u8") else (
            "video/mp2t" if path.endswith(".ts") else "application/octet-stream")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)


class KeepAliveUpstream(Upstream115):
    """The same CDN, speaking HTTP/1.1 keep-alive like 115's does; counts the connections it was opened with."""
    protocol_version = "HTTP/1.1"
    connections = 0

    def setup(self):
        type(self).connections += 1
        super().setup()


class VideoCloud:
    """The parts of Cloud115 playback uses: the browser UA, files/video (the master playlist is read in the page,
    with cookies) and a folder's videos."""

    def __init__(self, base):
        self.base, self.calls, self.signature, self.media = base, [], "sig1", False

    def user_agent(self):
        return UA

    def video(self, pc):
        self.calls.append(("video", pc))
        if self.media:
            master = (f"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\n{self.base}/{self.signature}/seg0.ts?t=1\n"
                      f"#EXTINF:10,\n{self.base}/{self.signature}/seg1.ts?t=1\n#EXT-X-ENDLIST\n")
        else:
            master = (f'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=7500000,RESOLUTION=1920x1080,NAME="UD"\n'
                      f"{self.base}/{self.signature}/ud.m3u8\n")
        return {"state": True, "name": "ABC-123.mkv", "size": 18, "duration": 20, "width": 1920, "height": 1080,
                "transcoded": True, "master_url": "https://115.com/api/video/m3u8/x.m3u8", "master": master,
                "origin": f"{self.base}/origin.mkv"}

    def folder_videos(self, cid):
        self.calls.append(("folder", cid))
        return [{"pc": "pcbig", "name": "ABC-123.mkv", "size": 18, "duration": 20}]


class PlayTests(unittest.TestCase):
    def setUp(self):
        Upstream115.expired, Upstream115.seen = set(), []
        self.cdn = ThreadingHTTPServer(("127.0.0.1", 0), Upstream115)
        threading.Thread(target=self.cdn.serve_forever, daemon=True).start()
        self.addCleanup(self.cdn.server_close)
        self.addCleanup(self.cdn.shutdown)
        self.cloud = VideoCloud(f"http://127.0.0.1:{self.cdn.server_address[1]}")
        self.player = play.Player(self.cloud)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        app = server.App(self.cloud, FakeWatcher(), "115", auth.encode("Check123"), self.temporary.name, player=self.player)
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.handler_for(app))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def get(self, path, headers=None, password="Check123"):
        headers = dict(headers or {})
        if password:
            headers["Authorization"] = "Basic " + base64.b64encode(f"115:{password}".encode()).decode()
        connection = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_info_and_rewritten_playlists(self):
        info = self.player.info("pc1")
        self.assertEqual((info["hls"], info["file"], info["ext"], info["transcoded"]),
                         ("/api/play/pc1/master.m3u8", "/api/play/pc1/file", "mkv", True))
        self.assertEqual(info["variants"], [{"name": "UD", "resolution": "1920x1080", "bandwidth": 7500000}])
        master = self.player.master("pc1").decode()
        self.assertIn("\nv0.m3u8\n", master)
        self.assertNotIn("127.0.0.1", master)                                     # 带签名的地址留在服务端
        variant = self.player.variant("pc1", 0).decode()
        self.assertEqual([l for l in variant.splitlines() if not l.startswith("#")], ["v0/0.ts", "v0/1.ts"])
        self.assertEqual(self.cloud.calls, [("video", "pc1")])                   # 20 分钟内不重取

    def test_segments_and_file_use_the_browser_agent_and_ranges(self):
        seg = self.player.segment("pc1", 0, 1, "bytes=2-5")
        self.assertEqual((seg.status, b"".join(seg.chunks()), seg.headers["Content-Range"]), (206, b"2345", "bytes 2-5/10"))
        whole = self.player.file("pc1", "bytes=0-6")
        self.assertEqual((whole.status, b"".join(whole.chunks())), (206, b"MKVDATA"))
        self.assertEqual(whole.headers["Content-Type"], "video/x-matroska")      # 115 给的是 octet-stream
        self.assertTrue(all(ua == UA for _, ua, _ in Upstream115.seen))

    def test_expired_signatures_resolve_again(self):
        self.player.variant("pc1", 0)
        Upstream115.expired = {"/sig1/seg1.ts", "/sig1/ud.m3u8"}
        self.cloud.signature = "sig2"
        seg = self.player.segment("pc1", 0, 1)
        self.assertEqual((seg.status, b"".join(seg.chunks())), (200, b"abcdefghij"))
        self.assertEqual(self.cloud.calls, [("video", "pc1"), ("video", "pc1")])

    def test_media_playlist_from_the_page_is_variant_zero(self):
        self.cloud.media = True
        self.assertEqual(self.player.master("pc1").decode().splitlines()[-1], "v0.m3u8")
        variant = self.player.variant("pc1", 0).decode()
        self.assertIn("v0/1.ts", variant)
        seg = self.player.segment("pc1", 0, 1, "bytes=0-1")
        self.assertEqual(b"".join(seg.chunks()), b"01")

    def test_http_routes(self):
        self.assertEqual(self.get("/api/play/pc1/master.m3u8", password=None)[0], 401)
        status, _, body = self.get("/api/play?pc=pc1")
        self.assertEqual((status, json.loads(body)["hls"]), (200, "/api/play/pc1/master.m3u8"))
        status, headers, body = self.get("/api/play/pc1/master.m3u8")
        self.assertEqual((status, headers["Content-Type"]), (200, play.PLAYLIST_TYPE))
        self.assertEqual(self.get("/api/play/pc1/v0.m3u8")[0], 200)
        status, headers, body = self.get("/api/play/pc1/v0/1.ts", {"Range": "bytes=1-3"})
        self.assertEqual((status, body, headers["Content-Range"], headers["Content-Type"]), (206, b"123", "bytes 1-3/10", "video/mp2t"))
        status, headers, body = self.get("/api/play/pc1/file", {"Range": "bytes=8-"})
        self.assertEqual((status, body, headers["Accept-Ranges"]), (206, b"0123456789", "bytes"))
        self.assertEqual(self.get("/api/play/pc1/v5.m3u8")[0], 404)
        self.assertEqual(self.get("/api/play/pc1/v0/9.ts")[0], 404)
        self.assertEqual(self.get("/api/play/pc1/other")[0], 404)
        self.assertEqual(self.get("/api/play?pc=bad*pc")[0], 400)
        status, _, body = self.get("/api/play?cid=77")
        self.assertEqual((status, json.loads(body)["videos"][0]["pc"]), (200, "pcbig"))
        self.assertEqual(self.get("/api/play?cid=x")[0], 400)

    def test_one_resolve_for_requests_at_the_same_time(self):
        started, release, original = threading.Event(), threading.Event(), self.cloud.video

        def slow(pc):
            started.set()
            release.wait(5)
            return original(pc)
        self.cloud.video = slow
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.player.info("pc1"))) for _ in range(4)]
        for thread in threads:
            thread.start()
        started.wait(5)
        time.sleep(0.2)
        release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(len(results), 4)
        self.assertEqual(self.cloud.calls, [("video", "pc1")])                   # the 115 Browser ran one script

    def test_playback_keeps_its_urls_past_the_info_ttl(self):
        now = [1000.0]
        self.player = play.Player(self.cloud, clock=lambda: now[0])
        self.player.variant("pc1", 0)
        now[0] += play.TTL + 60
        self.assertEqual(b"".join(self.player.segment("pc1", 0, 1).chunks()), b"0123456789")
        self.assertEqual(b"".join(self.player.file("pc1", "bytes=0-6").chunks()), b"MKVDATA")
        self.assertEqual(self.cloud.calls, [("video", "pc1")])                   # no re-resolve mid-playback
        self.player.info("pc1")
        self.assertEqual(len(self.cloud.calls), 2)                               # opening it again reads fresh info

    def test_upstream_connections_are_reused(self):
        KeepAliveUpstream.connections = 0
        cdn = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveUpstream)
        threading.Thread(target=cdn.serve_forever, daemon=True).start()
        self.addCleanup(cdn.server_close)
        self.addCleanup(cdn.shutdown)
        player = play.Player(VideoCloud(f"http://127.0.0.1:{cdn.server_address[1]}"))
        player.variant("pc1", 0)
        for rng, body in (("bytes=0-3", b"0123"), ("bytes=4-9", b"456789"), (None, b"0123456789")):
            self.assertEqual(b"".join(player.segment("pc1", 0, 1, rng).chunks()), body)
        self.assertEqual(b"".join(player.file("pc1", "bytes=0-6").chunks()), b"MKVDATA")
        self.assertEqual(KeepAliveUpstream.connections, 1)
        dropped = player.segment("pc1", 0, 1)                                    # a seek: dropped half-way
        dropped.close()
        self.assertEqual(b"".join(player.segment("pc1", 0, 1, "bytes=0-1").chunks()), b"01")
        self.assertEqual(KeepAliveUpstream.connections, 2)

    def test_api_keeps_the_connection_open(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        headers = {"Authorization": "Basic " + base64.b64encode(b"115:Check123").decode()}
        for path in ("/api/play/pc1/master.m3u8", "/api/play/pc1/v0.m3u8", "/api/play/pc1/v0/1.ts", "/api/play?pc=pc1"):
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            response.read()
            self.assertEqual((response.status, response.will_close), (200, False))
        first = connection.sock
        connection.request("GET", "/api/play/pc1/v0/1.ts", headers={**headers, "Range": "bytes=0-1"})
        response = connection.getresponse()
        self.assertEqual((response.status, response.read(), connection.sock), (206, b"01", first))
        # A POST refused before its body is read: the leftover body must not be taken for the next request.
        connection.request("POST", "/api/offline", body=b'{"links": "magnet:?xt=urn:btih:x"}',
                           headers={**headers, "Content-Type": "text/plain"})
        response = connection.getresponse()
        response.read()
        self.assertEqual((response.status, response.will_close), (415, True))


if __name__ == "__main__":
    unittest.main()
