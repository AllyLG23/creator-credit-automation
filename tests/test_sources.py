import sys
import types
import unittest

try:
    import httpx  # noqa: F401
except ModuleNotFoundError:
    httpx = types.ModuleType("httpx")
    httpx.AsyncClient = object
    httpx.TimeoutException = TimeoutError
    httpx.NetworkError = OSError
    sys.modules["httpx"] = httpx

from credit_worker.sources import SourceClient, lookup_result


class FakeSourceClient(SourceClient):
    def __init__(self, responses):
        self.responses = responses
        self.tmdb_api_key = "test-key"
        self.calls = []

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = self.responses[url]
        if isinstance(response, list):
            return response.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_ambiguous_type_does_not_call_sources(self):
        client = FakeSourceClient({})
        result = await client.lookup("Waiting for Godot", "ambiguous")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(client.calls, [])

    async def test_unknown_type_never_auto_links_a_unique_title_match(self):
        client = FakeSourceClient({})
        async def no_match(*args):
            return lookup_result("None", "no_match")
        async def unique_book(*args):
            return lookup_result(
                "Open Library", "matched", source_url="https://openlibrary.org/works/OL1W",
                source_id="OL1W", matched_title="Trans Pride", matched_year=2024,
                credits=[{"name": "Unrelated Author", "roles": ["Author"], "external_id": "Open Library:OL1A"}],
            )
        client.lookup_tmdb = no_match
        client.lookup_open_library = unique_book
        client.lookup_musicbrainz = no_match
        client.lookup_wikidata = no_match
        client.lookup_crossref = no_match
        result = await client.lookup("Trans Pride", "unknown")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["credits"], [])
        self.assertIn("no compatible media type", result["notes"])
        self.assertEqual(result["candidates"][0]["title"], "Trans Pride")

    async def test_tmdb_movie_credits_and_authentication(self):
        search_url = "https://api.themoviedb.org/3/search/movie"
        detail_url = "https://api.themoviedb.org/3/movie/348"
        client = FakeSourceClient({
            search_url: {"results": [{
                "id": 348, "title": "Alien", "original_title": "Alien",
                "release_date": "1979-05-25",
            }]},
            detail_url: {
                "id": 348, "title": "Alien", "release_date": "1979-05-25",
                "external_ids": {"imdb_id": "tt0078748"},
                "credits": {
                    "cast": [{"id": index, "name": f"Actor {index}", "order": index} for index in range(1, 8)],
                    "crew": [
                        {"id": 10, "name": "Ridley Scott", "job": "Director", "department": "Directing"},
                        {"id": 11, "name": "Dan O'Bannon", "job": "Screenplay", "department": "Writing"},
                        {"id": 12, "name": "Producer", "job": "Producer", "department": "Production"},
                    ],
                },
                "aggregate_credits": {"crew": [
                    {"id": 13, "name": "Episode Director", "department": "Directing", "jobs": [{"job": "Director"}]}
                ]},
            },
        })
        result = await client.lookup_tmdb("Alien", "movie", "1979")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["matched_year"], 1979)
        self.assertEqual(len([c for c in result["credits"] if c["roles"] == ["Lead actor"]]), 5)
        self.assertTrue(any(c["name"] == "Ridley Scott" and c["roles"] == ["Director"] for c in result["credits"]))
        self.assertTrue(any(c["name"] == "Dan O'Bannon" and c["roles"] == ["Writer"] for c in result["credits"]))
        self.assertFalse(any(c["name"] == "Producer" for c in result["credits"]))
        self.assertTrue(any(c["name"] == "Episode Director" for c in result["credits"]))
        self.assertIn("IMDb:tt0078748", result["external_ids"])
        detail_call = [call for call in client.calls if call[1] == detail_url][0]
        self.assertEqual(detail_call[2]["params"]["api_key"], "test-key")

    async def test_tmdb_tv_priority_keeps_creators_and_writers_before_mass_episode_crew(self):
        search_url = "https://api.themoviedb.org/3/search/tv"
        detail_url = "https://api.themoviedb.org/3/tv/999"
        crew = [{"id": 1000 + i, "name": f"Director {i}", "department": "Directing", "jobs": [{"job": "Director"}]} for i in range(35)]
        crew.append({"id": 2000, "name": "Lead Writer", "department": "Writing", "jobs": [{"job": "Writer"}]})
        client = FakeSourceClient({
            search_url: {"results": [{"id": 999, "name": "Long Series", "first_air_date": "2020-01-01"}]},
            detail_url: {
                "id": 999, "name": "Long Series", "first_air_date": "2020-01-01",
                "created_by": [{"id": 3000, "name": "Series Creator"}],
                "credits": {"cast": [], "crew": []}, "aggregate_credits": {"crew": crew},
            },
        })
        result = await client.lookup_tmdb("Long Series", "tv", "2020")
        self.assertTrue(result["partial"])
        self.assertEqual(len(result["credits"]), 30)
        self.assertTrue(any(c["name"] == "Series Creator" for c in result["credits"]))
        self.assertTrue(any(c["name"] == "Lead Writer" for c in result["credits"]))

    async def test_tmdb_multiple_exact_matches_are_ambiguous(self):
        url = "https://api.themoviedb.org/3/search/movie"
        client = FakeSourceClient({url: {"results": [
            {"id": 1, "title": "Alien", "release_date": "1979-01-01"},
            {"id": 2, "title": "Alien", "release_date": "1979-02-01"},
        ]}})
        result = await client.lookup_tmdb("Alien", "movie", "1979")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(len(result["candidates"]), 2)

    async def test_open_library_deduplicates_editions_of_one_work(self):
        url = "https://openlibrary.org/search.json"
        row = {
            "key": "/works/OL1W", "title": "Educated", "first_publish_year": 2018,
            "author_name": ["Tara Westover", "Orah Danḳner"], "author_key": ["OL1A", "OL2A"],
        }
        client = FakeSourceClient({url: {"docs": [row, row, {"key": "/works/OL2W", "title": "Other", "first_publish_year": 2018}]}})
        result = await client.lookup_open_library("Educated", "2018")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["credits"][0]["name"], "Tara Westover")
        self.assertEqual(result["credits"][0]["external_id"], "Open Library:OL1A")
        self.assertEqual(len(result["credits"]), 2)
        self.assertTrue(result["partial"])

    async def test_open_library_hint_limits_automatic_links(self):
        url = "https://openlibrary.org/search.json"
        client = FakeSourceClient({url: {"docs": [{
            "key": "/works/OL1W", "title": "Educated", "first_publish_year": 2018,
            "author_name": ["Tara Westover", "Orah Danḳner"], "author_key": ["OL1A", "OL2A"],
        }]}})
        result = await client.lookup_open_library("Educated", "2018", "Also appears as: Educated (Tara Westover)")
        tara = next(c for c in result["credits"] if c["name"] == "Tara Westover")
        orah = next(c for c in result["credits"] if c["name"] == "Orah Danḳner")
        self.assertTrue(tara["auto_link"])
        self.assertFalse(orah["auto_link"])
        self.assertTrue(result["partial"])

    async def test_musicbrainz_release_group_artist_credit(self):
        url = "https://musicbrainz.org/ws/2/release-group/"
        client = FakeSourceClient({url: {"release-groups": [{
            "id": "rg1", "title": "Ambiguous Desire", "first-release-date": "2025-01-01",
            "primary-type": "Album",
            "artist-credit": [{"name": "Test Artist", "artist": {"id": "a1", "name": "Test Artist"}}],
        }]}})
        result = await client.lookup_musicbrainz("Ambiguous Desire", "2025", "Album")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["credits"][0]["external_id"], "MusicBrainz:artist:a1")
        self.assertEqual(result["external_ids"], ["MusicBrainz:release-group:rg1"])

    async def test_crossref_exact_doi_and_orcid(self):
        url = "https://api.crossref.org/works"
        client = FakeSourceClient({url: {"message": {"items": [{
            "DOI": "10.1000/test", "title": ["A Test Article"], "type": "journal-article",
            "issued": {"date-parts": [[2020, 1, 1]]},
            "author": [{"given": "Ada", "family": "Lovelace", "ORCID": "https://orcid.org/0000-0000-0000-0001"}],
            "URL": "https://doi.org/10.1000/test",
        }]}}})
        result = await client.lookup_crossref("A Test Article", "2020", "article")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["credits"][0]["external_id"], "ORCID:0000-0000-0000-0001")
        self.assertEqual(result["external_ids"], ["DOI:10.1000/test"])

    async def test_wikidata_entity_and_creator_claims(self):
        client = FakeWikidataClient()
        result = await client.lookup_wikidata("Alien", "movie", "1979")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["source_id"], "Q1")
        self.assertTrue(any(c["name"] == "Ridley Scott" and c["roles"] == ["Director"] for c in result["credits"]))
        self.assertTrue(any(c["name"] == "Sigourney Weaver" and c["roles"] == ["Cast member"] for c in result["credits"]))
        self.assertIn("IMDb:tt0078748", result["external_ids"])
        director = next(c for c in result["credits"] if c["name"] == "Ridley Scott")
        self.assertIn("IMDb:nm0000001", director["additional_external_ids"])

    async def test_wikidata_mixed_adaptations_are_ambiguous(self):
        client = FakeWikidataClient(ambiguous=True)
        result = await client.lookup_wikidata("Waiting for Godot", "unknown", "")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(len(result["candidates"]), 2)

    async def test_wikidata_missing_label_is_not_used_as_a_name(self):
        client = FakeWikidataClient(missing_label=True)
        result = await client.lookup_wikidata("Alien", "movie", "1979")
        self.assertEqual(result["status"], "matched")
        self.assertTrue(result["partial"])
        self.assertFalse(any(c["name"] == "Q4" for c in result["credits"]))
        self.assertIn("Q4", result["notes"])

    async def test_source_outage_fallback_is_matched_but_requires_review(self):
        client = FakeSourceClient({})
        async def primary():
            raise RuntimeError("temporary outage")
        async def fallback():
            return lookup_result("Wikidata", "matched", matched_title="Test", credits=[])
        result = await client._with_wikidata_fallback(primary, fallback, "MusicBrainz")
        self.assertEqual(result["status"], "matched")
        self.assertTrue(result["partial"])
        self.assertEqual(result["confidence"], "low")
        self.assertIn("unavailable", result["notes"])


class FakeWikidataClient(FakeSourceClient):
    def __init__(self, ambiguous=False, missing_label=False):
        super().__init__({})
        self.ambiguous = ambiguous
        self.missing_label = missing_label

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        params = kwargs.get("params") or {}
        if params.get("action") == "wbsearchentities":
            if self.ambiguous:
                return {"search": [
                    {"id": "Q10", "label": "Waiting for Godot", "description": "play by Samuel Beckett"},
                    {"id": "Q11", "label": "Waiting for Godot", "description": "television film"},
                ]}
            return {"search": [{"id": "Q1", "label": "Alien", "description": "1979 science fiction film"}]}
        ids = (params.get("ids") or "").split("|")
        if self.ambiguous:
            return {"entities": {
                qid: {"id": qid, "labels": {"en": {"value": "Waiting for Godot"}}, "claims": {}}
                for qid in ids
            }}
        if "Q1" in ids:
            claims = {
                "P577": [{"mainsnak": {"datavalue": {"value": {"time": "+1979-05-25T00:00:00Z"}}}}],
                "P57": [{"mainsnak": {"datavalue": {"value": {"id": "Q2"}}}}],
                "P161": [{"mainsnak": {"datavalue": {"value": {"id": "Q3"}}}}],
                "P345": [{"mainsnak": {"datavalue": {"value": "tt0078748"}}}],
            }
            if self.missing_label:
                claims["P170"] = [{"mainsnak": {"datavalue": {"value": {"id": "Q4"}}}}]
            return {"entities": {"Q1": {
                "id": "Q1", "labels": {"en": {"value": "Alien"}}, "claims": claims,
            }}}
        entities = {}
        for qid in ids:
            if qid == "Q4":
                entities[qid] = {"id": qid, "labels": {}, "claims": {}}
                continue
            name = "Ridley Scott" if qid == "Q2" else "Sigourney Weaver"
            entities[qid] = {
                "id": qid, "labels": {"en": {"value": name}},
                "claims": {"P345": [{"mainsnak": {"datavalue": {"value": "nm0000001" if qid == "Q2" else "nm0000002"}}}]},
            }
        return {"entities": entities}


if __name__ == "__main__":
    unittest.main()
