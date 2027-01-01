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

from credit_worker.webpages import (
    HOST_RULES,
    WebPageClient,
    clean_webpage_title,
    parse_bbc_credits,
    webpage_input_from_notion_page,
    webpage_kind,
)


class FakeWebPageClient(WebPageClient):
    def __init__(self, json_responses=None, text_responses=None):
        self.json_responses = json_responses or {}
        self.text_responses = text_responses or {}
        self.calls = []

    async def _fetch_json(self, url):
        self.calls.append(("json", url))
        response = self.json_responses[url]
        if isinstance(response, Exception):
            raise response
        return response

    async def _fetch_text(self, url):
        self.calls.append(("text", url))
        response = self.text_responses[url]
        if isinstance(response, Exception):
            raise response
        return response, url


def bbc_payload(cast_names=None):
    cast_names = cast_names or ["Danny Sapani", "Robert Glenister"]
    cast_lines = [f"Character {index + 1} ….. {name}" for index, name in enumerate(cast_names)]
    synopsis = "\n".join(
        cast_lines
        + [
            "",
            "Written by Victor Hugo",
            "Dramatised by Mike Walker",
            "",
            "Production Team:",
            "Producer & Director: Tracey Neale",
            "Technical Producers: Keith Graham, Peter Ringrose, Andrew Garrett and Sam Dickinson",
            "Assistant Producer: Ben Hollands",
            "A BBC Studios Production for Radio 4",
            "With economies struggling, countries re-arming and a harder edge to political discourse, this is not a cast list.",
            "Narrative character ….. not a person",
        ]
    )
    return {
        "programme": {
            "type": "episode",
            "pid": "m0034lxc",
            "title": "Episode 1",
            "long_synopsis": synopsis,
            "first_broadcast_date": "2026-11-22T15:00:00Z",
            "display_title": {"title": "Drama on 4", "subtitle": "Les Miserables, Episode 1"},
            "ownership": {"service": {"type": "radio", "id": "bbc_radio_four", "key": "radio4", "title": "BBC Radio 4"}},
            "parent": {
                "programme": {
                    "type": "series",
                    "pid": "m0034lxd",
                    "title": "Les Miserables",
                    "first_broadcast_date": "2026-11-22T15:00:00Z",
                    "ownership": {"service": {"type": "radio", "id": "bbc_radio_four", "key": "radio4", "title": "BBC Radio 4"}},
                }
            },
        }
    }


def southwark_html(cast_count=12, include_dates=True):
    names = ["Andrew Barth Feldman", "Stephen Carlile"] + [f"Cast Member {index}" for index in range(3, cast_count + 1)]
    company = []
    for index, name in enumerate(names):
        company.extend([f"<h6>{name}</h6>", f"<h6>Character {index + 1}</h6>"])
    company.extend(
        [
            "<h6>Steven Sater</h6><h6>Book and Lyrics</h6>",
            "<h6>Duncan Sheik</h6><h6>Music</h6>",
            "<h6>Lindsay Posner</h6><h6>Director</h6>",
            "<h6>Robbie Butler</h6><h6>Lighting Designer</h6>",
            "<h6>Park Myung-Sung</h6><h6>Producer</h6>",
        ]
    )
    dates = "<h5>2 Nov - 5 Dec 2026</h5>" if include_dates else ""
    return f"""
    <html><head><title>NERO - Southwark Playhouse Elephant</title></head><body>
      <h2>Nero</h2>
      <h5>Book and Lyrics by Steven Sater</h5>
      <p>Music by Duncan Sheik</p>
      {dates}
      <p>Andrew Barth Feldman will star with book and lyrics by Tony Award® winner Steven Sater, music by Tony Award® winner Duncan Sheik, and directed by acclaimed director Lindsay Posner.</p>
      <h2>The Company</h2>
      {''.join(company)}
      <h2>How to find us</h2>
      <p>Southwark Playhouse Elephant, 1 Dante Place, London</p>
    </body></html>
    """


def old_vic_html(include_dates=True):
    people = [
        ("Liv Andrusier", "Bertrande"),
        ("Alex James-Hatton", "Martin"),
        ("Shane O’Riordan", "Martin"),
        ("Alain Boublil", "Lyrics & Book"),
        ("Claude-Michel Schönberg", "Music & Book"),
        ("Matthew Warchus", "Developer & Director"),
        ("Annabel Mutale Reed", "New Lyrics"),
        ("Rob Howell", "Set & Costume"),
        ("Lizzi Gee", "Choreography"),
    ]
    blocks = "".join(
        f"<h3>{name}</h3><p>{role}</p><p>Theatre includes: Example production.</p>"
        for name, role in people
    )
    dates = "<p>In Person 01–31 Oct 2026</p>" if include_dates else ""
    return f"""
    <html><head><title>Martin Guerre - Old Vic Theatre</title></head><body>
      <h1>Martin Guerre</h1>{dates}<p>The Old Vic Theatre, London</p>
      {blocks}
    </body></html>
    """


class WebpageTests(unittest.IsolatedAsyncioTestCase):
    async def test_bbc_exact_series_title_year_and_channel(self):
        url = "https://www.bbc.co.uk/programmes/m0034lxc"
        client = FakeWebPageClient(json_responses={"https://www.bbc.co.uk/programmes/m0034lxc.json": bbc_payload()})
        result = await client.lookup(
            "Les Miserables (Radio 4 Drama)", "Radio 4 Drama", url,
            year_constraint="2026", channel="BBC Radio 4",
        )
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["matched_title"], "Les Miserables")
        self.assertEqual(result["matched_year"], 2026)
        self.assertEqual(result["source_id"], "m0034lxd")
        self.assertFalse(result["partial"])
        credits = {credit["name"]: credit["roles"] for credit in result["credits"]}
        self.assertEqual(credits["Victor Hugo"], ["Writer"])
        self.assertEqual(credits["Mike Walker"], ["Writer"])
        self.assertEqual(credits["Danny Sapani"], ["Cast member"])
        self.assertCountEqual(credits["Tracey Neale"], ["Producer", "Director"])
        self.assertIn("BBC:programme:m0034lxc", result["external_ids"])
        self.assertIn("BBC:programme:m0034lxd", result["external_ids"])
        self.assertFalse(any("economies struggling" in name for name in credits))
        self.assertNotIn("not a person", credits)

    async def test_bbc_wrong_year_and_channel_are_review_only(self):
        url = "https://www.bbc.co.uk/programmes/m0034lxc"
        json_url = "https://www.bbc.co.uk/programmes/m0034lxc.json"
        for kwargs in ({"year_constraint": "2025"}, {"year_constraint": "2026", "channel": "BBC Radio 3"}):
            client = FakeWebPageClient(json_responses={json_url: bbc_payload()})
            result = await client.lookup("Les Miserables", "Radio Drama", url, **kwargs)
            self.assertEqual(result["status"], "ambiguous")
            self.assertEqual(result["credits"], [])

    async def test_bbc_cast_cap_marks_partial(self):
        names = [f"Actor {index}" for index in range(1, 13)]
        credits, truncated = parse_bbc_credits("\n".join(f"Role {index} ….. {name}" for index, name in enumerate(names)))
        cast = [credit for credit in credits if credit["roles"] == ["Cast member"]]
        self.assertTrue(truncated)
        self.assertEqual(len(cast), 12)
        self.assertEqual(len([credit for credit in cast if credit["auto_link"]]), 10)
        self.assertEqual(len([credit for credit in cast if not credit["auto_link"]]), 2)
        self.assertTrue(all(credit["review_reason"] for credit in cast if not credit["auto_link"]))

    async def test_southwark_company_credits_and_attendance_date(self):
        url = "https://southwarkplayhouse.co.uk/productions/nero/"
        client = FakeWebPageClient(text_responses={url: southwark_html()})
        result = await client.lookup(
            "Nero", "Musical", url, year_constraint="2026",
            event_date="2026-11-15", venue="Southwark Playhouse Elephant",
        )
        self.assertEqual(result["status"], "matched")
        self.assertTrue(result["partial"])  # Twelve cast members exceed the automatic cap of ten.
        credits = {credit["name"]: credit["roles"] for credit in result["credits"]}
        self.assertEqual(credits["Andrew Barth Feldman"], ["Cast member"])
        self.assertEqual(credits["Stephen Carlile"], ["Cast member"])
        self.assertEqual(credits["Steven Sater"], ["Writer", "Lyricist"])
        self.assertEqual(credits["Duncan Sheik"], ["Composer"])
        self.assertEqual(credits["Lindsay Posner"], ["Director"])
        self.assertNotIn("Robbie Butler", credits)
        self.assertFalse(any(name.startswith("Tony Award") for name in credits))
        self.assertEqual(result["source_id"], "nero")

    async def test_southwark_outside_production_run_is_review_only(self):
        url = "https://southwarkplayhouse.co.uk/productions/nero/"
        client = FakeWebPageClient(text_responses={url: southwark_html(cast_count=2)})
        result = await client.lookup(
            "Nero", "Musical", url, year_constraint="2026",
            event_date="2027-01-01", venue="Southwark Playhouse Elephant",
        )
        self.assertEqual(result["status"], "ambiguous")
        self.assertIn("outside the production run", result["notes"])

    async def test_old_vic_primary_credits_exclude_design_and_choreography(self):
        url = "https://www.oldvictheatre.com/stage/martin-guerre/"
        client = FakeWebPageClient(text_responses={url: old_vic_html()})
        result = await client.lookup(
            "Martin Guerre", "Musical", url, year_constraint="2026",
            event_date="2026-10-15", venue="Old Vic",
        )
        self.assertEqual(result["status"], "matched")
        self.assertFalse(result["partial"])
        credits = {credit["name"]: credit["roles"] for credit in result["credits"]}
        self.assertEqual(credits["Liv Andrusier"], ["Cast member"])
        self.assertEqual(credits["Alex James-Hatton"], ["Cast member"])
        self.assertEqual(credits["Shane O’Riordan"], ["Cast member"])
        self.assertEqual(credits["Alain Boublil"], ["Writer", "Lyricist"])
        self.assertEqual(credits["Claude-Michel Schönberg"], ["Writer", "Composer"])
        self.assertEqual(credits["Matthew Warchus"], ["Director"])
        self.assertNotIn("Rob Howell", credits)
        self.assertNotIn("Lizzi Gee", credits)

    async def test_old_vic_repeated_month_date_range_is_accepted(self):
        url = "https://www.oldvictheatre.com/stage/martin-guerre/"
        html = old_vic_html().replace("01–31 Oct 2026", "1 Oct - 31 Oct 2026")
        client = FakeWebPageClient(text_responses={url: html})
        result = await client.lookup(
            "Martin Guerre", "Musical", url, year_constraint="2026", venue="Old Vic"
        )
        self.assertEqual(result["status"], "matched")
        self.assertIn("1 Oct - 31 Oct 2026", result["notes"])

    async def test_old_vic_missing_date_keeps_extracted_credits_review_only(self):
        url = "https://www.oldvictheatre.com/stage/martin-guerre/"
        client = FakeWebPageClient(text_responses={url: old_vic_html(include_dates=False)})
        result = await client.lookup("Martin Guerre", "Musical", url, year_constraint="2026", venue="Old Vic")
        self.assertEqual(result["status"], "ambiguous")
        self.assertTrue(result["credits"])
        self.assertIn("review-only", result["notes"])

    async def test_structured_iso_production_dates_are_accepted(self):
        url = "https://www.oldvictheatre.com/stage/martin-guerre/"
        html = old_vic_html(include_dates=False).replace(
            "<body>",
            '<body><script type="application/ld+json">{"startDate":"2026-10-01","endDate":"2026-10-31"}</script>',
        )
        client = FakeWebPageClient(text_responses={url: html})
        result = await client.lookup("Martin Guerre", "Musical", url, year_constraint="2026", venue="Old Vic")
        self.assertEqual(result["status"], "matched")
        self.assertIn("2026-10-01 to 2026-10-31", result["notes"])

    async def test_fullhouse_is_not_fetched_without_a_dedicated_adapter(self):
        client = FakeWebPageClient()
        result = await client.lookup(
            "Nero", "Musical", "https://fullhouse.me/production/nero-2026", year_constraint="2026"
        )
        self.assertEqual(result["status"], "ambiguous")
        self.assertIn("Unsupported webpage URL", result["notes"])
        self.assertEqual(client.calls, [])

    async def test_date_constraint_is_required(self):
        client = FakeWebPageClient()
        result = await client.lookup(
            "Les Miserables", "Radio Drama", "https://www.bbc.co.uk/programmes/m0034lxc"
        )
        self.assertEqual(result["status"], "ambiguous")
        self.assertIn("year or exact date is required", result["notes"])
        self.assertEqual(client.calls, [])

    def test_notion_media_page_builds_radio_constraints_without_exact_date(self):
        page = {
            "properties": {
                "Title": {"type": "title", "title": [{"plain_text": "Les Miserables (Radio 4 Drama)"}]},
                "Activity type": {"type": "rich_text", "rich_text": []},
                "Date": {"type": "date", "date": {"start": "2026-11-22", "end": None}},
                "Source URL": {"type": "url", "url": "https://www.bbc.co.uk/programmes/m0034lxc"},
            }
        }
        constraints = webpage_input_from_notion_page(page, "Media & Events log")
        self.assertEqual(constraints["title"], "Les Miserables (Radio 4 Drama)")
        self.assertEqual(constraints["media_type"], "Radio 4 Drama")
        self.assertEqual(constraints["year_constraint"], "2026")
        self.assertEqual(constraints["event_date"], "")
        self.assertEqual(constraints["channel"], "BBC Radio 4")
        self.assertEqual(constraints["url"], "https://www.bbc.co.uk/programmes/m0034lxc")

    def test_notion_media_page_uses_only_allowlisted_venue_tags(self):
        page = {
            "properties": {
                "Title": {"type": "title", "title": [{"plain_text": "Nero"}]},
                "Activity type": {"type": "rich_text", "rich_text": [{"plain_text": "Play"}]},
                "Tags": {"type": "rich_text", "rich_text": [{"plain_text": "Southwark Playhouse, musical"}]},
                "Date": {"type": "date", "date": {"start": "2026-11-22", "end": None}},
            }
        }
        constraints = webpage_input_from_notion_page(page, "Media & Events log")
        self.assertEqual(constraints["venue"], "Southwark Playhouse")
        self.assertEqual(constraints["year_constraint"], "2026")

    def test_notion_event_page_uses_exact_date_and_venue(self):
        page = {
            "properties": {
                "Event": {"type": "title", "title": [{"plain_text": "Martin Guerre"}]},
                "Genre": {"type": "rich_text", "rich_text": [{"plain_text": "Musical"}]},
                "Start date": {"type": "date", "date": {"start": "2026-10-15T19:30:00+01:00", "end": None}},
                "Venue": {"type": "rich_text", "rich_text": [{"plain_text": "Old Vic Theatre"}]},
                "Source URL": {"type": "url", "url": "https://www.oldvictheatre.com/stage/martin-guerre/"},
            }
        }
        constraints = webpage_input_from_notion_page(page, "Events to attend")
        self.assertEqual(constraints["year_constraint"], "2026")
        self.assertEqual(constraints["event_date"], "2026-10-15")
        self.assertEqual(constraints["venue"], "Old Vic Theatre")
        self.assertEqual(constraints["media_type"], "Musical")

    def test_title_descriptors_and_source_rate_limits(self):
        self.assertEqual(clean_webpage_title("Les Miserables (Radio 4 Drama)"), ("Les Miserables", None))
        self.assertEqual(clean_webpage_title("A Show (Stage Comedy)"), ("A Show", None))
        self.assertEqual(webpage_kind("Radio 4 Drama"), "radio")
        self.assertEqual(webpage_kind("Cabaret"), "stage")
        self.assertEqual(webpage_kind("Film"), "")
        self.assertEqual(HOST_RULES["southwarkplayhouse.co.uk"]["interval"], 10.0)
        self.assertGreaterEqual(HOST_RULES["www.oldvictheatre.com"]["interval"], 1.0)


if __name__ == "__main__":
    unittest.main()
