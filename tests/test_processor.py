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

from credit_worker.config import DATA_SOURCES
from credit_worker.notion import normalize_id
from credit_worker.processor import CreditProcessor, backfill_event_id
from credit_worker.sources import lookup_result


def rich(value):
    return {"type": "rich_text", "rich_text": [{"plain_text": str(value or "")}]}


def title(value):
    return {"type": "title", "title": [{"plain_text": str(value or "")}]}


def select(value):
    return {"type": "select", "select": {"name": str(value or "")} if value else None}


def relation(values):
    return {"type": "relation", "relation": [{"id": value} for value in values or []]}


def date(value):
    return {"type": "date", "date": {"start": value} if value else None}


def make_page(page_id, database, values):
    properties = {}
    for name, value in values.items():
        if name in {"Title", "Event", "Quote", "Name", "Entry"}:
            properties[name] = title(value)
        elif name in {"Creators", "Creator", "Work", "Source work", "Works"}:
            properties[name] = relation(value)
        elif name in {"Credit status", "Status", "Database", "Confidence", "Source"}:
            properties[name] = select(value)
        elif name in {"Credit checked", "Checked at", "Date", "Start date", "End date"}:
            properties[name] = date(value)
        else:
            properties[name] = rich(value)
    return {
        "id": normalize_id(page_id),
        "parent": {"data_source_id": DATA_SOURCES[database]},
        "properties": properties,
        "url": f"https://app.notion.com/p/{normalize_id(page_id).replace('-', '')}",
    }


class FakeNotion:
    def __init__(self, pages=()):
        self.pages = {normalize_id(page["id"]): page for page in pages}
        self.creates = []
        self.updates = []
        self.logs = []
        self.counter = 0

    async def find_by_property(self, database, property_name, value):
        assert database == "Creator Credit Log"
        assert property_name == "Event ID"
        return [page for event_id, status, page in self.logs if event_id == value and status != "Failed"]

    async def retrieve(self, page_id):
        return self.pages[normalize_id(page_id)]

    async def query_all(self, database):
        assert database == "Creators"
        return [page for page in self.pages.values() if page["parent"]["data_source_id"] == DATA_SOURCES["Creators"]]

    async def schema(self, database):
        assert database == "Creator Credit Log"
        names = ["Entry", "Target page", "Target page ID", "Database", "Status", "Confidence", "Source", "Source URL", "Source ID", "Matched title", "Creators", "Cache key", "Event ID", "Notes", "Checked at"]
        types = {name: "rich_text" for name in names}
        types.update({"Entry": "title", "Target page": "url", "Database": "select", "Status": "select", "Confidence": "select", "Source": "select", "Checked at": "date"})
        return {"properties": {name: {"type": kind} for name, kind in types.items()}}

    async def create_page(self, database, values):
        self.creates.append((database, values))
        self.counter += 1
        page_id = f"00000000-0000-4000-8000-{self.counter:012d}"
        page = make_page(page_id, database, values)
        self.pages[page_id] = page
        if database == "Creator Credit Log":
            self.logs.append((values.get("Event ID"), values.get("Status"), page))
        return page

    async def update_page(self, page_id, database, values):
        self.updates.append((normalize_id(page_id), database, values))
        page = self.pages[normalize_id(page_id)]
        updated = make_page(page_id, database, {**{
            name: self._plain(page["properties"].get(name)) for name in page["properties"]
        }, **values})
        page["properties"].update(updated["properties"])
        return page

    def _plain(self, prop):
        if not prop:
            return ""
        kind = prop["type"]
        if kind in {"rich_text", "title"}:
            return "".join(item.get("plain_text", "") for item in prop.get(kind, []))
        if kind == "select":
            return (prop.get("select") or {}).get("name", "")
        if kind == "relation":
            return [item["id"] for item in prop.get("relation", [])]
        if kind == "date":
            return (prop.get("date") or {}).get("start", "")
        return ""


class FakeSources:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def lookup(self, *args):
        self.calls.append(args)
        return self.result


class FakeWebpages:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def lookup(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


def matched_result(name="Ridley Scott", external_id="TMDB:person:1"):
    return lookup_result(
        "TMDB", "matched", source_url="https://www.themoviedb.org/movie/348",
        source_id="movie:348", matched_title="Alien", matched_year=1979,
        credits=[{"name": name, "roles": ["Director"], "external_id": external_id, "additional_external_ids": []}],
        external_ids=["TMDB:movie:348"], notes="Test credit.",
    )


class ProcessorTests(unittest.IsolatedAsyncioTestCase):
    def test_backfill_event_id_is_versioned_and_stable(self):
        page_id = "11111111-1111-4111-8111-111111111111"
        self.assertEqual(backfill_event_id(page_id), f"backfill:v1:{page_id}")
        self.assertEqual(backfill_event_id(page_id, "v2"), f"backfill:v2:{page_id}")
        self.assertEqual(backfill_event_id(page_id.upper(), "audit-2027.01"), f"backfill:audit-2027.01:{page_id}")
        with self.assertRaises(ValueError):
            backfill_event_id(page_id, "bad version")

    async def test_dry_run_plan_makes_no_writes(self):
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Alien", "Type": "Film", "Year": "1979", "Creators": []})
        notion = FakeNotion([work])
        processor = CreditProcessor(notion, FakeSources(matched_result()), dry_run=True)
        result = await processor.process_page(work["id"], "Works", "event-1")
        self.assertEqual(result["status"], "Linked")
        self.assertIn("DRY RUN", result["notes"])
        self.assertIn("Ridley Scott", result["notes"])
        self.assertEqual(notion.creates, [])
        self.assertEqual(notion.updates, [])
        self.assertEqual(notion.logs, [])

    async def test_live_run_preserves_relations_and_writes_log(self):
        existing_creator = make_page("22222222-2222-4222-8222-222222222222", "Creators", {"Name": "Existing Person", "Role(s)": "Actor", "External IDs": ""})
        existing_id = existing_creator["id"]
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Alien", "Type": "Film", "Year": "1979", "Creators": [existing_id], "External IDs": "IMDb:tt0078748"})
        notion = FakeNotion([work, existing_creator])
        processor = CreditProcessor(notion, FakeSources(matched_result()), dry_run=False)
        result = await processor.process_page(work["id"], "Works", "event-2")
        self.assertEqual(result["status"], "Linked")
        work_update = [item for item in notion.updates if item[0] == work["id"]][-1][2]
        self.assertIn(existing_id, work_update["Creators"])
        self.assertEqual(len(work_update["Creators"]), 2)
        self.assertIn("IMDb:tt0078748", work_update["External IDs"])
        self.assertIn("TMDB:movie:348", work_update["External IDs"])
        self.assertEqual(work_update["Credit status"], "Linked")
        self.assertEqual(len(notion.logs), 1)

    async def test_same_name_unrelated_creator_goes_to_review(self):
        creator = make_page("22222222-2222-4222-8222-222222222222", "Creators", {"Name": "Ridley Scott", "Role(s)": "Director", "External IDs": "TMDB:person:999"})
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Alien", "Type": "Film", "Year": "1979", "Creators": []})
        notion = FakeNotion([work, creator])
        processor = CreditProcessor(notion, FakeSources(matched_result()), dry_run=True)
        result = await processor.process_page(work["id"], "Works", "event-3")
        self.assertEqual(result["status"], "Review")
        self.assertIn("Unresolved", result["notes"])
        self.assertEqual(result["creator_ids"], [])

    async def test_uncertain_contributor_role_is_not_auto_linked(self):
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Educated", "Type": "Book", "Year": "2018", "Creators": []})
        notion = FakeNotion([work])
        lookup = matched_result("Orah Danḳner", "Open Library:OL2A")
        lookup["credits"][0]["auto_link"] = False
        lookup["credits"][0]["review_reason"] = "Contributor role is uncertain."
        lookup["partial"] = True
        processor = CreditProcessor(notion, FakeSources(lookup), dry_run=True)
        result = await processor.process_page(work["id"], "Works", "event-review-credit")
        self.assertEqual(result["status"], "Review")
        self.assertEqual(result["creator_ids"], [])
        self.assertIn("Contributor role is uncertain", result["notes"])

    async def test_rich_text_external_ids_match_existing_related_creator(self):
        creator = make_page("22222222-2222-4222-8222-222222222222", "Creators", {
            "Name": "Arlo Parks", "Role(s)": "Artist / Performer",
            "External IDs": "Wikidata:Q79097672<br />MusicBrainz\\:artist\\:abc<br />IMDb:nm12079530",
        })
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Ambiguous Desire", "Type": "Album", "Creators": [creator["id"]]})
        notion = FakeNotion([work, creator])
        lookup = matched_result("Arlo Parks", "Wikidata:Q79097672")
        processor = CreditProcessor(notion, FakeSources(lookup), dry_run=True)
        result = await processor.process_page(work["id"], "Works", "event-rich-ids")
        self.assertEqual(result["status"], "Linked")
        self.assertEqual(result["creator_ids"], [creator["id"]])
        self.assertEqual(result["creator_names"], ["Arlo Parks (Artist / Performer)"])

    async def test_unique_external_id_overrides_same_name_duplicate(self):
        first = make_page("22222222-2222-4222-8222-222222222222", "Creators", {"Name": "Ridley Scott", "External IDs": "TMDB:person:1"})
        second = make_page("33333333-3333-4333-8333-333333333333", "Creators", {"Name": "Ridley Scott", "External IDs": "TMDB:person:999"})
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Alien", "Type": "Film", "Year": "1979", "Creators": []})
        notion = FakeNotion([work, first, second])
        processor = CreditProcessor(notion, FakeSources(matched_result()), dry_run=True)
        result = await processor.process_page(work["id"], "Works", "event-4")
        self.assertEqual(result["status"], "Linked")
        self.assertIn(first["id"], result["creator_ids"])
        self.assertNotIn(second["id"], result["creator_ids"])

    async def test_linked_entry_inherits_work_creators(self):
        creator = make_page("22222222-2222-4222-8222-222222222222", "Creators", {"Name": "Ridley Scott", "External IDs": "TMDB:person:1"})
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Alien", "Credit status": "Linked", "Creators": [creator["id"]]})
        entry = make_page("44444444-4444-4444-8444-444444444444", "Watchlist", {"Title": "Alien", "Work": [work["id"]], "Creators": []})
        notion = FakeNotion([creator, work, entry])
        processor = CreditProcessor(notion, FakeSources(matched_result()), dry_run=True)
        result = await processor.process_page(entry["id"], "Watchlist", "event-5")
        self.assertEqual(result["status"], "Linked")
        self.assertEqual(result["source"], "Notion")
        self.assertIn(creator["id"], result["creator_ids"])
        self.assertEqual(notion.updates, [])

    async def test_explicit_webpage_url_overrides_work_inheritance(self):
        work_creator = make_page("22222222-2222-4222-8222-222222222222", "Creators", {"Name": "Work Creator", "External IDs": "Wikidata:Q1"})
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Nero", "Credit status": "Linked", "Creators": [work_creator["id"]]})
        entry = make_page("44444444-4444-4444-8444-444444444444", "Media & Events log", {
            "Title": "Nero", "Activity type": "Play", "Work": [work["id"]], "Creators": [],
            "Date": "2026-11-22", "Tags": "Southwark Playhouse, musical",
            "Source URL": "https://southwarkplayhouse.co.uk/productions/nero/",
        })
        notion = FakeNotion([work_creator, work, entry])
        sources = FakeSources(matched_result("Wrong Source"))
        lookup = lookup_result(
            "Southwark Playhouse", "matched", source_url="https://southwarkplayhouse.co.uk/productions/nero/",
            source_id="nero", matched_title="Nero", matched_year=2026,
            credits=[{"name": "Steven Sater", "roles": ["Writer"], "external_id": None}],
            external_ids=["Southwark Playhouse:production:nero"], notes="Production verified.",
        )
        webpages = FakeWebpages(lookup)
        processor = CreditProcessor(notion, sources, dry_run=True, webpages=webpages)
        result = await processor.process_page(entry["id"], "Media & Events log", "event-webpage-precedence")
        self.assertEqual(result["status"], "Linked")
        self.assertEqual(result["source"], "Southwark Playhouse")
        self.assertNotIn(work_creator["id"], result["creator_ids"])
        self.assertEqual(sources.calls, [])
        self.assertEqual(webpages.calls[0][1]["venue"], "Southwark Playhouse")
        self.assertEqual(webpages.calls[0][1]["year_constraint"], "2026")

    async def test_live_webpage_run_preserves_relations_and_leaves_capped_credit_unresolved(self):
        existing = make_page("22222222-2222-4222-8222-222222222222", "Creators", {"Name": "Existing Person", "Role(s)": "Actor"})
        entry = make_page("44444444-4444-4444-8444-444444444444", "Media & Events log", {
            "Title": "Les Miserables (Radio 4 Drama)", "Activity type": "", "Work": [],
            "Creators": [existing["id"]], "Date": "2026-12-13", "Summary": "Keep this text",
            "Source URL": "https://www.bbc.co.uk/programmes/m0034lxc",
        })
        notion = FakeNotion([existing, entry])
        lookup = lookup_result(
            "BBC Programmes", "matched", source_url="https://www.bbc.co.uk/programmes/m0034lxc",
            source_id="m0034lxd", matched_title="Les Miserables", matched_year=2026,
            credits=[
                {"name": "New Person", "roles": ["Writer"], "external_id": None, "auto_link": True},
                {"name": "Over Cap", "roles": ["Cast member"], "external_id": None, "auto_link": False, "review_reason": "Credit exceeds the automatic import cap."},
            ],
            external_ids=["BBC:programme:m0034lxd"], notes="Broadcast verified.", partial=True,
        )
        processor = CreditProcessor(notion, FakeSources(matched_result()), dry_run=False, webpages=FakeWebpages(lookup))
        result = await processor.process_page(entry["id"], "Media & Events log", "event-webpage-live")
        self.assertEqual(result["status"], "Review")
        self.assertIn(existing["id"], result["creator_ids"])
        self.assertIn("Over Cap", result["notes"])
        created_creators = [values for database, values in notion.creates if database == "Creators"]
        self.assertEqual([values["Name"] for values in created_creators], ["New Person"])
        entry_updates = [values for page_id, database, values in notion.updates if page_id == entry["id"]]
        self.assertEqual(len(entry_updates), 1)
        self.assertEqual(set(entry_updates[0]), {"Creators"})
        self.assertIn(existing["id"], entry_updates[0]["Creators"])
        self.assertEqual(len(notion.logs), 1)

    async def test_unlinked_quote_and_personal_media_are_skipped(self):
        quote = make_page("55555555-5555-4555-8555-555555555555", "Quotes", {"Quote": "A quotation", "Source work": []})
        media = make_page("66666666-6666-4666-8666-666666666666", "Media & Events log", {"Title": "Dinner with Sam", "Activity type": "Dinner", "Work": []})
        notion = FakeNotion([quote, media])
        sources = FakeSources(matched_result())
        processor = CreditProcessor(notion, sources, dry_run=True)
        quote_result = await processor.process_page(quote["id"], "Quotes", "event-6")
        media_result = await processor.process_page(media["id"], "Media & Events log", "event-7")
        self.assertEqual(quote_result["status"], "Skipped")
        self.assertEqual(media_result["status"], "Skipped")
        self.assertEqual(sources.calls, [])

    async def test_unlinked_generic_personal_media_is_skipped_without_lookup(self):
        pages = [
            make_page("66666666-6666-4666-8666-666666666661", "Media & Events log", {"Title": "Battenburg cake", "Activity type": "Activity", "Work": []}),
            make_page("66666666-6666-4666-8666-666666666662", "Media & Events log", {"Title": "Ice skating", "Activity type": "New experience", "Work": []}),
            make_page("66666666-6666-4666-8666-666666666663", "Media & Events log", {"Title": "House viewing", "Activity type": "", "Work": []}),
        ]
        notion = FakeNotion(pages)
        sources = FakeSources(matched_result())
        processor = CreditProcessor(notion, sources, dry_run=True)
        for index, page in enumerate(pages):
            result = await processor.process_page(page["id"], "Media & Events log", f"event-generic-{index}")
            self.assertEqual(result["status"], "Skipped")
            self.assertIn("generic Activity/New experience", result["notes"])
        self.assertEqual(sources.calls, [])

    async def test_unlinked_specific_creative_media_uses_lookup_but_unknown_type_does_not_auto_link(self):
        book = make_page("66666666-6666-4666-8666-666666666664", "Media & Events log", {"Title": "Educated", "Activity type": "Book", "Work": []})
        generic_media = make_page("66666666-6666-4666-8666-666666666665", "Media & Events log", {"Title": "Alien", "Activity type": "Media", "Work": []})
        notion = FakeNotion([book, generic_media])
        sources = FakeSources(matched_result())
        processor = CreditProcessor(notion, sources, dry_run=False)
        book_result = await processor.process_page(book["id"], "Media & Events log", "event-book")
        media_result = await processor.process_page(generic_media["id"], "Media & Events log", "event-media")
        self.assertEqual(book_result["status"], "Linked")
        self.assertEqual(media_result["status"], "Review")
        self.assertEqual(media_result["creator_ids"], [])
        self.assertEqual(len(sources.calls), 2)

    async def test_temporary_outage_review_is_retryable_but_ambiguity_is_not(self):
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Alien", "Type": "Film"})
        temporary_log = make_page("77777777-7777-4777-8777-777777777777", "Creator Credit Log", {"Entry": "Alien", "Status": "Review", "Event ID": "event-retry", "Notes": "MusicBrainz was unavailable; fallback requires review."})
        permanent_log = make_page("88888888-8888-4888-8888-888888888888", "Creator Credit Log", {"Entry": "Alien", "Status": "Review", "Event ID": "event-permanent", "Notes": "Ambiguous adaptation."})
        notion = FakeNotion([work])
        notion.logs.extend([("event-retry", "Review", temporary_log), ("event-permanent", "Review", permanent_log)])
        processor = CreditProcessor(notion, FakeSources(matched_result()), dry_run=True)
        retry = await processor.process_page(work["id"], "Works", "event-retry")
        permanent = await processor.process_page(work["id"], "Works", "event-permanent")
        self.assertFalse(retry["duplicate"])
        self.assertTrue(permanent["duplicate"])

    async def test_completed_event_is_idempotent(self):
        work = make_page("11111111-1111-4111-8111-111111111111", "Works", {"Title": "Alien", "Type": "Film"})
        log = make_page("77777777-7777-4777-8777-777777777777", "Creator Credit Log", {"Entry": "Alien", "Status": "Linked", "Event ID": "event-8"})
        notion = FakeNotion([work])
        notion.logs.append(("event-8", "Linked", log))
        processor = CreditProcessor(notion, FakeSources(matched_result()), dry_run=False)
        result = await processor.process_page(work["id"], "Works", "event-8")
        self.assertTrue(result["duplicate"])
        self.assertEqual(notion.creates, [])
        self.assertEqual(notion.updates, [])


if __name__ == "__main__":
    unittest.main()
