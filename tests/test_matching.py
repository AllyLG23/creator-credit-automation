import unittest

from credit_worker.matching import (
    chunk_text,
    clean_lookup_title,
    clean_text,
    creator_hints,
    creator_resolution_decision,
    dedupe_credits,
    description_compatible,
    infer_type_from_notes,
    merge_external_ids,
    merge_roles,
    normalize_media_type,
    normalize_title,
    parse_year_constraint,
    split_external_ids,
    year_matches,
)


class MatchingTests(unittest.TestCase):
    def test_clean_text_and_titles(self):
        self.assertEqual(clean_text("A [title](https://example.com)<br>next"), "A title next")
        self.assertEqual(normalize_title("  L’été, & [MUSIC]! "), "lete and music")
        self.assertEqual(clean_lookup_title("Alien (Film)"), ("Alien", None))
        self.assertEqual(clean_lookup_title("Alien (1979)"), ("Alien", "1979"))
        self.assertEqual(clean_lookup_title("Music of the 1970s"), ("Music of the 1970s", None))
        self.assertEqual(clean_lookup_title("Title (Director's cut)"), ("Title (Director's cut)", None))

    def test_year_constraints(self):
        self.assertEqual(parse_year_constraint("1979"), {"kind": "exact", "year": 1979, "raw": "1979"})
        self.assertEqual(parse_year_constraint("1970s")["kind"], "range")
        self.assertEqual(parse_year_constraint("1999-2001")["kind"], "range")
        self.assertEqual(parse_year_constraint("around 2000")["kind"], "exact")
        self.assertEqual(parse_year_constraint("unknown")["kind"], "unparsed")
        self.assertTrue(year_matches("1979-05-25", "1979"))
        self.assertFalse(year_matches("1980", "1979"))
        self.assertTrue(year_matches("1975", "1970s"))
        self.assertFalse(year_matches("1980", "1970s"))
        self.assertFalse(year_matches(None, "1979"))
        self.assertTrue(year_matches(None, ""))

    def test_media_types_are_conservative(self):
        self.assertEqual(normalize_media_type("Film"), "movie")
        self.assertEqual(normalize_media_type("Event, Media, TV Show"), "tv")
        self.assertEqual(normalize_media_type("Music / Comedy"), "music")
        self.assertEqual(normalize_media_type("Book"), "book")
        self.assertEqual(normalize_media_type("Album"), "music")
        self.assertEqual(normalize_media_type("Radio play"), "play")
        self.assertEqual(normalize_media_type("Novella, Play, Film"), "ambiguous")
        self.assertEqual(normalize_media_type("Media"), "unknown")
        self.assertEqual(infer_type_from_notes("Also appears as: Oppenheimer (Film)"), "movie")
        self.assertEqual(infer_type_from_notes("I watched a film adaptation"), "unknown")

    def test_explicit_creator_hints(self):
        self.assertEqual(creator_hints("Also appears as: Educated (Tara Westover)"), ["Tara Westover"])
        self.assertEqual(creator_hints("Also appears as: Ambiguous desire - Arlo Parks"), ["Arlo Parks"])
        self.assertEqual(creator_hints("Also appears as: Oppenheimer (Film)"), [])
        self.assertEqual(creator_hints("I watched a film with Tara Westover"), [])

    def test_description_compatibility(self):
        self.assertTrue(description_compatible("1979 science fiction film", "movie"))
        self.assertFalse(description_compatible("British television series", "movie"))
        self.assertTrue(description_compatible("British television series", "tv"))
        self.assertTrue(description_compatible("2018 memoir", "book"))
        self.assertFalse(description_compatible("", "book"))
        self.assertTrue(description_compatible("anything", "unknown"))

    def test_merging_and_deduplication(self):
        self.assertEqual(merge_external_ids("TMDB:1\nWikidata:Q2", ["TMDB:1", "IMDb:tt1"]), "TMDB:1\nWikidata:Q2\nIMDb:tt1")
        self.assertEqual(
            split_external_ids("Wikidata:Q2<br />MusicBrainz\\:artist\\:abc<br />IMDb:nm1"),
            ["Wikidata:Q2", "MusicBrainz:artist:abc", "IMDb:nm1"],
        )
        self.assertEqual(merge_roles("Director / Writer", ["director", "Producer"]), "Director / Writer / Producer")
        credits, truncated = dedupe_credits([
            {"name": "Ridley Scott", "roles": ["Director"], "external_id": "TMDB:1"},
            {"name": "Ridley Scott", "roles": ["Producer"], "external_id": "TMDB:1"},
            {"name": "Ridley Scott", "roles": ["Director"], "external_id": "TMDB:2"},
        ])
        self.assertEqual(len(credits), 2)
        self.assertEqual(credits[0]["roles"], ["Director", "Producer"])
        self.assertFalse(truncated)

    def test_creator_identity_resolution(self):
        credit = {"name": "Ridley Scott"}
        external = [{"id": "A", "external_ids": "TMDB:1"}]
        self.assertEqual(creator_resolution_decision(external, [], set(), credit)["action"], "use")
        unrelated = [{"id": "B", "external_ids": ""}]
        decision = creator_resolution_decision([], unrelated, set(), credit)
        self.assertEqual(decision["action"], "review")
        related = creator_resolution_decision([], unrelated, {"b"}, credit)
        self.assertEqual(related["action"], "use_and_stamp")
        stamped = [{"id": "B", "external_ids": "TMDB:9"}]
        stamped_related = creator_resolution_decision([], stamped, {"b"}, credit)
        self.assertEqual(stamped_related["action"], "review")
        self.assertIn("already linked Creator has external IDs", stamped_related["reason"])
        self.assertNotIn("not already linked", stamped_related["reason"])
        stamped_unrelated = creator_resolution_decision([], stamped, set(), credit)
        self.assertEqual(stamped_unrelated["action"], "review")
        self.assertIn("with external IDs", stamped_unrelated["reason"])
        self.assertEqual(creator_resolution_decision([], [], set(), credit)["action"], "create")
        self.assertEqual(creator_resolution_decision([], unrelated + unrelated, set(), credit)["action"], "review")

    def test_chunking(self):
        self.assertEqual(chunk_text("abcdef", 2), ["ab", "cd", "ef"])
        self.assertEqual(chunk_text(""), [])


if __name__ == "__main__":
    unittest.main()
