import unittest
from unittest.mock import patch
from urllib.error import HTTPError

try:
    import providers
except ModuleNotFoundError as error:
    if error.name != "providers":
        raise
    providers = None


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(providers, "The provider module must be available")

    def test_tmdb_people_and_works_can_be_searched_together(self):
        payload = {"results": [
            {"id": 17, "media_type": "person", "name": "测试演员", "known_for_department": "Acting"},
            {"id": 23, "media_type": "tv", "name": "测试剧集", "original_name": "テストドラマ",
             "first_air_date": "2020-01-01"},
            {"id": 24, "media_type": "movie", "title": "Filtered", "adult": True},
        ], "total_pages": 3}
        with patch.object(providers, "get_json", return_value=payload) as request:
            result = providers.query("tmdb", "测试", "test", page=2)
        self.assertEqual(request.call_args.args[:2], ("tmdb", "/search/multi"))
        self.assertEqual(result["next_page"], 3)
        self.assertEqual(result["people"], [{"id": "17", "name": "测试演员", "source": "tmdb"}])
        self.assertEqual([work["id"] for work in result["works"]], ["tmdb:tv:23"])
        self.assertEqual(result["works"][0]["original_title"], "テストドラマ")

    def test_tmdb_actor_credits_keep_the_actor_name_for_local_search(self):
        payload = {"cast": [
            {"id": 11, "media_type": "movie", "title": "测试电影", "release_date": "2021-07-01"},
            {"id": 11, "media_type": "movie", "title": "测试电影", "release_date": "2021-07-01"},
        ], "crew": [{"id": 30, "media_type": "movie", "title": "Crew credit"}]}
        with patch.object(providers, "get_json", return_value=payload) as request:
            result = providers.query("tmdb", "测试演员", "test", person_id="17")
        self.assertEqual(request.call_args.args[1], "/person/17/combined_credits")
        self.assertEqual(len(result["works"]), 1)
        self.assertEqual(result["works"][0]["people"], ["测试演员"])

    def test_tpdb_work_number_and_distinct_actor_filmography_endpoint(self):
        film = {"id": "abc-123", "title": "测试作品", "sku": "TEST-101", "date": "2021-01-01",
                "performers": [{"name": "测试艺名"}]}
        with patch.object(providers, "get_json", return_value={"data": [film], "meta": {"last": 2}}) as request:
            number = providers.query("tpdb", "ＴＥＳＴ－１０１", "test")
            credits = providers.query("tpdb", "测试艺名", "test", person_id="test-person", page=2)
        self.assertEqual(request.call_args_list[0].args[1], "/jav")
        self.assertEqual(request.call_args_list[0].args[3]["sku"], "TEST-101")
        self.assertEqual(request.call_args_list[1].args[1], "/performers/test-person/jav")
        self.assertEqual(number["works"][0]["id"], "tpdb:jav:abc-123")
        self.assertEqual(number["works"][0]["people"], ["测试艺名"])
        self.assertEqual(number["next_page"], 2)
        self.assertIsNone(credits["next_page"])

    def test_tpdb_offers_more_results_when_either_search_has_more_pages(self):
        with patch.object(providers, "get_json", side_effect=[
            {"data": [], "meta": {"last": 4}},
            {"data": [{"id": "person-1", "name": "测试艺名", "full_name": "测试艺名 (标注)"}],
             "meta": {"last": 1}},
        ]) as request:
            result = providers.query("tpdb", "测试", "test")
        self.assertEqual([entry.args[1] for entry in request.call_args_list], ["/jav", "/performers"])
        self.assertEqual(result["next_page"], 2)
        self.assertEqual(result["people"][0]["name"], "测试艺名 (标注)")

    def test_bad_credentials_show_clear_error_with_no_token(self):
        rejected = HTTPError("https://example.org", 401, "secret", {}, None)
        with patch("providers.OPENER.open", side_effect=rejected):
            with self.assertRaisesRegex(RuntimeError, "拒绝了访问令牌") as error:
                providers.query("tmdb", "映画", "secret")
        self.assertNotIn("secret", str(error.exception))

    def test_provider_poster_paths_and_metadata(self):
        poster = "https://cdn.theporndb.net/a.jpg"
        with patch("providers.get_json", return_value={"data":[dict(id="id1", title="Film", sku="TEST-101",
                posters={"medium":poster},site={"name":"Studio"},tags=[{"name":"Drama"}])]}):
            item = providers.query("tpdb","TEST-101","t")["works"][0]
            self.assertEqual(item.get("poster"),poster)
            self.assertEqual((item["studio"],item["tags"]),("Studio",["Drama"]))
        with patch("providers.get_json", return_value={"results":[dict(id=9, media_type="movie", title="Film",
                poster_path="/film.jpg")]}):
            film = providers.query("tmdb","Film","t")["works"][0]
            self.assertEqual(film["poster"],"https://image.tmdb.org/t/p/w500/film.jpg")


if __name__ == "__main__":
    unittest.main()
