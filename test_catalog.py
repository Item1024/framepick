import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from catalog import Catalog


def work(id="tpdb:jav:demo", title="Example", code="ABP-123", people=None):
    return dict(id=id, title=title, original_title=title, code=code, kind="jav",
                date="2024-01-01", source="tpdb", url="", people=people or [])


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.media = self.base / "media"
        self.media.mkdir()
        self.db = self.base / "library.sqlite"
        self.library = Catalog(self.db)

    def test_scan_rescan_remove_and_play(self):
        clip = self.media / "長い一日.mkv"
        clip.touch()
        (self.media / "長い一日.srt").touch()
        rid = self.library.add_root(self.media)
        fid = self.library.local("長い")[0]["files"][0]["id"]
        self.assertEqual(Path(self.library.file_path(fid)), clip)
        self.assertEqual(self.library.add_root(self.media), rid)
        self.assertEqual(self.library.roots()[0]["count"], 1)
        self.library.rescan(rid)
        self.assertEqual(self.library.local()[0]["files"][0]["id"], fid)
        clip.unlink()
        self.library.rescan(rid)
        self.assertEqual(self.library.local(), [])
        with self.assertRaises(ValueError):
            self.library.file_path(fid)
        (self.media / "Keep.mp4").touch()
        self.library.rescan(rid)
        self.library.remove_root(rid)
        self.assertTrue((self.media / "Keep.mp4").is_file())
        self.assertEqual(self.library.roots(), [])

    def test_root_selection_and_overlap(self):
        nested = self.media / "Child"
        nested.mkdir()
        root1 = self.library.add_root(nested)
        with self.assertRaises(ValueError):
            self.library.add_root(self.media)
        (self.base / "Other").mkdir()
        (self.base / "Other" / "Other.mp4").touch()
        self.library.add_root(self.base / "Other")
        self.assertEqual(self.library.local(root_id=root1), [])
        with self.assertRaises(ValueError):
            self.library.add_root(nested / "unknown")

    def test_offline_root_preserves_index(self):
        (self.media / "ABP-123.mp4").touch()
        rid = self.library.add_root(self.media)
        self.media.rename(self.base / "unmounted")
        self.library.rescan(rid)
        self.assertFalse(self.library.roots()[0]["online"])
        file = self.library.merge([work()], include_local=False)[0]["files"][0]
        self.assertFalse(file["online"])
        with self.assertRaises(ValueError):
            self.library.file_path(file["id"])

    def test_code_matches_across_index_and_survives_restart(self):
        for name in ("abp123-CD1.mp4", "ABP-123-CD2.mkv", "Unrelated.mov"):
            (self.media / name).touch()
        self.library.add_root(self.media)
        actress = "架空名"
        online = work(people=[actress])
        other = work(id="tpdb:jav:another", title="Another", code="ABC-123")
        rows = self.library.merge([other, online, online], q=actress, include_local=False)
        self.assertEqual([row["id"] for row in rows], [online["id"], other["id"]])
        self.assertEqual(len(rows[0]["files"]), 2)
        self.assertEqual(rows[1]["files"], [])
        self.assertEqual(Catalog(self.db).local(actress)[0]["title"], "Example")
        self.assertEqual(len(self.library.merge([online], q="ABP-123")), 1)

    def test_similar_titles_require_explicit_persistent_confirmation(self):
        (self.media / "海街diary.2015.1080p.mkv").touch()
        self.library.add_root(self.media)
        online = work(id="tmdb:movie:1", title="海街diary", code="", people=["出演者"])
        row = self.library.merge([online], include_local=False)[0]
        self.assertEqual(row["files"], [])
        candidate = row["candidates"][0]
        self.library.link(candidate["id"], online)
        self.assertEqual(Catalog(self.db).local("出演者")[0]["files"][0]["id"], candidate["id"])
        similar = dict(online, id="tmdb:movie:2")
        self.assertEqual(self.library.merge([similar], include_local=False)[0]["files"], [])

    def test_typed_tmdb_identifier_respects_movie_and_tv_namespaces(self):
        (self.media / "作品 [tmdb-movie-42].mkv").touch()
        self.library.add_root(self.media)
        movie = work(id="tmdb:movie:42", title="作品", code="")
        series = dict(movie, id="tmdb:tv:42")
        rows = self.library.merge([series, movie], include_local=False)
        self.assertEqual([len(row["files"]) for row in rows], [1, 0])
        self.assertEqual(rows[0]["id"], movie["id"])

    def test_years_and_codec_labels_are_not_work_codes(self):
        for name in ("Summer 2020.mkv", "Another Summer 2020.mp4", "Tokyo.2020.mkv", "Film HDR10.mkv"):
            (self.media / name).touch()
        self.library.add_root(self.media)
        local = self.library.local()
        self.assertEqual(len(local), 4)
        self.assertTrue(all(not item["code"] for item in local))

    def test_unrecognized_code_does_not_hide_a_title_candidate(self):
        (self.media / "ABC-123 Summer.mkv").touch()
        self.library.add_root(self.media)
        row = self.library.merge([work(id="tmdb:movie:3", title="Summer", code="")],
                                 include_local=False)[0]
        self.assertFalse(row["files"])
        self.assertEqual(len(row["candidates"]), 1)

    def test_conflicting_code_claims_require_confirmation_even_across_requests(self):
        (self.media / "ABP-123.mkv").touch()
        self.library.add_root(self.media)
        one, two = work(), work(id="tpdb:jav:second")
        self.library.merge([one])
        for page in ([two, one], [two], [one]):
            rows = self.library.merge(page, include_local=False)
            self.assertTrue(all(not r["files"] and len(r["candidates"]) == 1 for r in rows))
        self.library.link(rows[0]["candidates"][0]["id"], two)
        rows = self.library.merge([one, two], include_local=False)
        self.assertEqual(rows[0]["id"], two["id"])
        self.assertTrue(rows[0]["files"])
        self.assertFalse(rows[1]["candidates"])

    def test_first_scan_failure_can_be_retried(self):
        with patch("catalog.scan_files", return_value=([], [self.media])):
            with self.assertRaises(ValueError):
                self.library.add_root(self.media)
        self.assertEqual(self.library.roots(), [])
        (self.media / "Summer.mp4").touch()
        self.library.add_root(self.media)
        self.assertEqual(len(self.library.local()), 1)


if __name__ == "__main__":
    unittest.main()
