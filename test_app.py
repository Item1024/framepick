import hashlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

try:
    import app
except ModuleNotFoundError as error:
    if error.name != "app":
        raise
    app = None


class ApplicationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(app, "The local HTTP application is required")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.server = app.create_server(self.base / "state", 0)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:" + str(self.server.server_port)

    def api(self, route, data=None, **headers):
        req = Request(self.url + "/api/" + route,
                      json.dumps(data or {}).encode(),
                      {"Content-Type": "application/json", "X-Framepick-Client": "1", **headers})
        with urlopen(req, timeout=5) as response:
            return json.load(response)

    def test_framepick_identity(self):
        with urlopen(self.url + "/api/identity", timeout=5) as response:
            self.assertEqual(json.load(response), {"app": "framepick"})

    def test_compression_panel_and_service_are_available(self):
        with urlopen(self.url, timeout=5) as page:
            html = page.read().decode()
        self.assertIn('type="module" src="/app.js"', html)
        with urlopen(self.url + "/app.js", timeout=5) as script:
            bundle = script.read().decode()
            self.assertIn("compression/", bundle)
            self.assertIn("批量压缩", bundle)
        self.assertEqual(self.api("compression/status")["pending"], 0)

    def test_browse_merge_and_play_registered_file(self):
        root = self.base / "films"
        root.mkdir()
        video = root / "ABC-123.mp4"
        video.touch()
        self.api("roots/add", {"path": str(root)})
        state = self.api("state")
        self.assertEqual(state["count"], 1)
        self.assertEqual(len(self.api("local", {"q": "ABC"})["works"]), 1)
        work = dict(id="tpdb:jav:123", title="Example", original_title="",
                    kind="成人作品", source="tpdb", code="ABC-123", date="2020-01-01",
                    people=["Example Performer"], url="")
        matches = self.api("merge", {"works": [work], "include_local": False})["works"]
        self.assertEqual(len(matches), 1)
        file_id = matches[0]["files"][0]["id"]
        played = []
        self.server.library.player = played.append
        with patch("app.os.startfile", create=True) as launch:
            self.api("play", {"id": file_id, "path": str(self.base / "ignored.mp4")})
            launch.assert_not_called()
        self.assertEqual(played, [str(video)])
        self.api("roots/remove", {"id": state["roots"][0]["id"]})
        with self.assertRaises(HTTPError) as error:
            self.api("play", {"id": file_id})
        self.assertEqual(error.exception.code, 400)
        self.assertEqual(played, [str(video)])
        self.assertEqual(self.api("local")["works"], [])
        self.assertTrue(video.is_file())

    def test_resume_only_reads_indexed_file_watch_later_record(self):
        root = self.base / "movies"
        root.mkdir()
        clip = root / "合成视频.mp4"
        clip.touch()
        self.api("roots/add", {"path": str(root)})
        item = self.api("local")["works"][0]["files"][0]
        request = {"id": item["id"]}
        self.assertEqual(self.api("resume", request)["seconds"], 0)
        watch = self.base / "state" / "watch-later"
        watch.mkdir(exist_ok=True)
        key = hashlib.md5(str(clip.resolve()).encode(), usedforsecurity=False).hexdigest().upper()
        (watch / key).write_text("start=45.25\n", encoding="utf-8")
        self.assertEqual(self.api("resume", request)["seconds"], 45.25)
        self.assertFalse(self.api("local")["works"][0]["files"][0]["played"])
        with self.assertRaises(HTTPError):
            self.api("resume", {"id": -1, "path": str(clip)})

    def test_settings_merge_and_credential_visibility(self):
        with patch.dict("os.environ", {"TMDB_READ_TOKEN": "", "THEPORNDB_TOKEN": ""}):
            self.api("settings", {"tmdb": "example-private-value"})
            state = self.api("state")
            self.assertTrue(state["configured"]["tmdb"])
            self.assertNotIn("example-private-value", str(state))
            with patch("app.providers.query", return_value={"works": [], "people": [], "next_page": None}) as query:
                self.api("online", {"source": "tmdb", "q": "映画"})
                self.assertIn("example-private-value", query.call_args.args)
            self.api("settings", {"tmdb": ""})
            self.assertFalse(self.api("state")["configured"]["tmdb"])

    def test_library_card_metadata_and_actions(self):
        import struct
        def box(name, value):
            return struct.pack(">I4s", 8 + len(value), name) + value
        root = self.base / "movies"
        root.mkdir()
        movie = root / "一日_1234567890123.mp4"
        header = box(b"mvhd", bytes(12) + struct.pack(">II", 1000, 125000))
        track = box(b"tkhd", bytes(76) + struct.pack(">II", 1280 << 16, 720 << 16))
        movie.write_bytes(box(b"mdat", bytes(1234)) + box(b"moov", header + box(b"trak", track)))
        poster = movie.with_suffix(".png")
        poster.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.api("roots/add", {"path": str(root)})
        def info():
            return self.api("local")["works"][0]["files"][0]
        f = info()
        self.assertEqual(f.get("size"), movie.stat().st_size)
        self.assertEqual((f["duration"], f["width"], f["height"]), (125, 1280, 720))
        self.assertTrue(f["cover"])
        self.assertTrue(self.api("cover", {"id": f["id"]})["url"].startswith("data:image/png;base64,"))
        self.api("favorite", {"id": f["id"], "value": True})
        self.server.library.player = lambda path: None
        self.api("play", {"id": f["id"]})
        self.assertTrue(info()["played"])
        poster.unlink()
        movie.write_bytes(b"corrupted")
        self.api("roots/scan", {"id": self.api("state")["roots"][0]["id"]})
        self.assertFalse(info()["height"])
        self.assertFalse(info()["cover"])
        self.assertTrue(info()["favorite"])
        self.api("history/clear")
        self.assertFalse(info()["played"])
        self.api("favorite", {"id": f["id"], "value": False})
        self.assertFalse(info()["favorite"])
        with self.assertRaises(HTTPError):
            self.api("cover", {"id": 999, "path": str(movie)})

    def test_only_local_application_can_change_index(self):
        for headers in ({"Origin": "https://example.org"}, {"X-Framepick-Client": ""},
                        {"Host": "example.org"}):
            with self.assertRaises(HTTPError) as error:
                self.api("settings", {"tmdb": "x"}, **headers)
            self.assertEqual(error.exception.code, 403)

    def test_private_files_not_served(self):
        with self.assertRaises(HTTPError) as error:
            urlopen(self.url + "/library.sqlite3", timeout=5)
        self.assertEqual(error.exception.code, 404)

    def test_preview_is_local_range_limited_and_respects_privacy(self):
        (self.base / "sample.mp4").write_bytes(b"video-for-range-test")
        self.api("roots/add", {"path": str(self.base)})
        state = self.api("state")
        self.assertTrue(state.get("preview"))
        url = self.url + state["preview"] + "1"
        with urlopen(Request(url, headers={"Range":"bytes=6-8"})) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), b"for")
            self.assertEqual(response.getheader("Content-Range"), "bytes 6-8/20")
        for req in (url + "00", self.url + "/preview/wrong/1",
                    Request(url, headers={"Sec-Fetch-Site":"cross-site"}),
                    Request(url, headers={"Range":"bytes=999-"})):
            with self.assertRaises(HTTPError):
                urlopen(req)
        self.api("posters/privacy", {"hidden":True})
        self.assertTrue(app.Library(self.base/"state").dispatch("state", {})["hidden"])
        with self.assertRaises(HTTPError):
            urlopen(url)

    def test_cover_upload_override_reset_and_original(self):
        movie = self.base / "TEST-101.mp4"
        movie.write_bytes(b"unchanged")
        movie.with_suffix(".png").write_bytes(b"\x89PNG\r\n\x1a\n")
        self.api("roots/add", {"path":str(self.base)})
        self.assertIn("preview", self.api("state"))
        picture = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/aZkAAAAASUVORK5CYII="
        self.api("posters/upload", {"id":1,"image":picture})
        self.assertEqual(self.api("cover", {"id":1})["url"],picture)
        with self.assertRaises(HTTPError):
            self.api("posters/upload", {"id":1,"image":"data:image/png;base64,ZmFrZQ=="})
        self.api("posters/reset", {"id":1})
        self.assertNotEqual(self.api("cover", {"id":1})["url"],picture)
        self.assertEqual(movie.read_bytes(),b"unchanged")

    def test_poster_sources_and_hidden_mode(self):
        (self.base / "test.mp4").touch()
        self.api("roots/add", {"path":str(self.base)})
        with patch("providers.OPENER.open") as fetch:
            for url in ("file:///untitled.jpg", "http://image.tmdb.org/a",
                        "https://image.tmdb.org.example.com/a", "https://image.tmdb.org@localhost/a"):
                with self.assertRaises(HTTPError):
                    self.api("posters/preview", {"url":url})
            fetch.assert_not_called()
        work = dict(source="tmdb", poster="https://image.tmdb.org/t/p/w500/test.jpg",
                    title="Film", people=["Sample"], tags=["Test"])
        with patch("posters.download", return_value=b"\xff\xd8\xffsample") as fetch:
            self.api("posters/select", {"id":1, "work":work})
            self.assertEqual(self.api("local")["works"][0]["files"][0]["art"], "tmdb")
            self.api("posters/privacy", {"hidden":True})
            for route in ("cover", "posters/preview", "posters/select"):
                with self.assertRaises(HTTPError):
                    self.api(route, {"id":1, "work":work, "url":work["poster"]})
            fetch.assert_called_once()

    def test_batch_requires_one_exact_code_and_never_overwrites_custom(self):
        for name in ("TEST-101.mp4","TEST-102.mp4","TEST-102 part2.mp4","no code.mp4"):
            (self.base / name).touch()
        self.api("roots/add", {"path":str(self.base)})
        self.assertIn("preview",self.api("state"))
        plan = self.api("posters/plan")
        self.assertEqual(len(plan["eligible"]), 1)
        self.assertEqual(plan["duplicates"], 2)
        f = plan["eligible"][0]
        movie = dict(id="tpdb:jav:test",title="Sample",people=["Artist"],code="TEST-101",
                     source="tpdb",poster="https://cdn.theporndb.net/cover.jpg")
        data = {"works":[movie],"next_page":None}
        with patch.object(self.server.library, "token", return_value="test"), \
                patch("providers.query",return_value=data) as query, \
                patch("posters.download",return_value=b"\xff\xd8\xffphoto") as download:
            data["works"].append(dict(movie,id="tpdb:jav:second"))
            self.assertFalse(self.api("posters/auto",f)["saved"])
            data["works"].pop()
            movie["code"]="TEST-101-X"
            self.assertFalse(self.api("posters/auto",f)["saved"])
            download.assert_not_called()
            movie["code"]="TEST-101"
            self.assertTrue(self.api("posters/auto",f)["saved"])
            self.assertEqual(query.call_args.args[1],"TEST-101")
            self.assertFalse(self.api("posters/auto",f)["saved"])
            download.assert_called_once()
        self.assertTrue(self.api("cover",f)["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(len(self.api("local", {"q":"Artist"})["works"]),1)
        self.api("posters/reset", f)
        self.assertEqual(len(self.api("posters/plan")["eligible"]),1)

    def test_auto_poster_respects_previous_matches_and_manual_links(self):
        (self.base / "TEST-101.mp4").touch()
        self.api("roots/add", {"path":str(self.base)})
        f = self.api("posters/plan")["eligible"][0]
        work = dict(id="tpdb:jav:one", title="Example", source="tpdb", code="TEST-101",
                    poster="https://cdn.theporndb.net/cover.jpg")
        other = dict(work, id="tpdb:jav:two")
        self.api("merge", {"works":[work, other]})
        with patch.object(self.server.library, "token", return_value="test"), \
                patch("providers.query",return_value={"works":[work],"next_page":None}), \
                patch("posters.download", return_value=b"\xff\xd8\xffsample") as fetch:
            self.assertFalse(self.api("posters/auto",f)["saved"])
            self.api("link", {"file_id":f["id"], "work":other})
            self.assertFalse(self.api("posters/auto",f)["saved"])
            fetch.assert_not_called()

    def test_deep_scan_registers_new_files_and_reuses_cache(self):
        root = self.base / "films"
        root.mkdir()
        original = root / "影片.mp4"
        original.touch()
        self.api("roots/add", {"path": str(root)})
        duplicate = root / "另一个名字.mp4"
        duplicate.touch()
        groups = [{"Items": [{"Path": str(original), "Duration": "00:02:00"},
                              {"Path": str(duplicate), "Flags": "PartialClip, AiMatched",
                               "PartialClipOffset": "00:00:13", "Duration": "00:01:00.123"}]}]
        with patch("duplicates.run_engine", return_value=(groups, [])) as engine:
            for _ in range(2):
                self.api("duplicates/start")
                for _ in range(100):
                    result = self.api("duplicates/status")
                    if not result["running"]:
                        break
                    time.sleep(.02)
                self.assertFalse(result["running"])
                self.assertIsNone(result["error"])
                self.assertEqual(result["report"]["count"], 2)
                items = result["report"]["groups"][0]
                self.assertEqual({item["name"] for item in items}, {original.name, duplicate.name})
                self.assertEqual(items[1]["offset"], "00:00:13")
                self.assertEqual(items[1]["duration"], "00:01:00.123")
                self.assertIn("AiMatched", items[1]["flags"])
            first, second = (call.args for call in engine.call_args_list)
            self.assertEqual(first[0], second[0])
            self.assertEqual([r["path"] for r in first[1]], [r["path"] for r in second[1]])
        with patch("app.os.startfile", create=True), patch("subprocess.Popen") as launch:
            self.api("play", {"id": items[1]["id"]})
            self.assertEqual(launch.call_count, 1)
            command = launch.call_args.args[0]
            self.assertEqual(Path(command[0]).name.lower(), "mpv.exe")
            self.assertIn("--hwdec=auto", command)
            self.assertIn("--no-config", command)
            self.assertIn("--load-scripts=no", command)
            self.assertEqual(command[-2:], ["--", str(duplicate)])
        self.assertTrue(original.is_file())
        self.assertTrue(duplicate.is_file())

    def test_deep_scan_requires_a_connected_library_directory(self):
        with self.assertRaises(HTTPError) as error:
            self.api("duplicates/start")
        self.assertEqual(error.exception.code, 400)

    def test_deep_scan_keeps_previous_report_if_a_retry_fails(self):
        root = self.base / "films"
        root.mkdir()
        (root / "disc.iso").touch()
        self.api("roots/add", {"path": str(root)})

        def scan():
            self.api("duplicates/start")
            for _ in range(100):
                result = self.api("duplicates/status")
                if not result["running"]:
                    return result
                time.sleep(.02)
            self.fail("The duplicate scan did not finish.")

        with patch("duplicates.run_engine", side_effect=RuntimeError("Engine failed")) as engine:
            previous = scan()
            engine.assert_not_called()
            self.assertEqual(previous["report"]["unsupported"], 1)
            (root / "new.mp4").touch()
            failed = scan()
            engine.assert_called_once()
            self.assertEqual(failed["error"], "Engine failed")
            self.assertEqual(failed["report"], previous["report"])


if __name__ == "__main__":
    unittest.main()
