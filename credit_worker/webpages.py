import asyncio
import html as html_lib
import json
import re
import time
from datetime import date
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import DATE_PROPERTY, TYPE_PROPERTY, YEAR_PROPERTY
from .matching import (
    candidate_year,
    clean_lookup_title,
    clean_text,
    dedupe_credits,
    normalize_credit,
    normalize_title,
    year_matches,
)
from .notion import page_title as notion_page_title, property_value
from .sources import lookup_result

MAX_CAST_CREDITS = 10
MAX_TOTAL_CREDITS = 30

HOST_RULES = {
    "www.bbc.co.uk": {"adapter": "bbc", "interval": 0.5},
    "www.oldvictheatre.com": {"adapter": "old_vic", "interval": 1.05},
    # https://southwarkplayhouse.co.uk/robots.txt specifies Crawl-delay: 10.
    "southwarkplayhouse.co.uk": {"adapter": "southwark", "interval": 10.0},
}

TITLE_DESCRIPTORS = {
    "audio drama",
    "cabaret",
    "comedy",
    "improv",
    "improv comedy",
    "musical",
    "opera",
    "play",
    "radio drama",
    "radio play",
    "stage comedy",
    "stage play",
    "stage show",
    "stand up comedy",
    "theatre",
    "theater",
}

STAGE_WORDS = {
    "cabaret",
    "comedy",
    "improv",
    "musical",
    "opera",
    "play",
    "stage",
    "stand",
    "theatre",
    "theater",
}

MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


def clean_webpage_title(value: Any) -> tuple[str, str | None]:
    """Strip only explicit trailing format descriptors such as (Radio 4 Drama)."""
    text = clean_text(value)
    pattern = re.compile(r"\s*\(([^()]+)\)\s*$")
    while True:
        match = pattern.search(text)
        if not match:
            break
        normalized = normalize_title(match.group(1))
        radio_descriptor = re.fullmatch(r"radio(?: \d+)? (?:drama|play)", normalized)
        if normalized not in TITLE_DESCRIPTORS and not radio_descriptor:
            break
        text = text[: match.start()].strip()
    return clean_lookup_title(text)


def webpage_kind(value: Any) -> str:
    normalized = normalize_title(value)
    if not normalized:
        return ""
    if re.search(r"\bradio\b|\baudio drama\b", normalized):
        return "radio"
    words = set(normalized.split())
    if words & STAGE_WORDS or "cabaret" in words or "stand up comedy" in normalized:
        return "stage"
    return ""


def _notion_text(value: Any) -> str:
    if isinstance(value, dict):
        return clean_text(value.get("start") or value.get("end"))
    if isinstance(value, list):
        return ", ".join(clean_text(item) for item in value if clean_text(item))
    return clean_text(value)


def webpage_input_from_notion_page(page: dict, database: str) -> dict:
    """Build conservative webpage constraints from a Notion page without writing."""
    properties = page.get("properties") or {}
    title = notion_page_title(page, database)
    type_text = _notion_text(property_value(properties.get(TYPE_PROPERTY.get(database, ""))))
    descriptor_match = re.search(r"\(([^()]+)\)\s*$", title)
    if descriptor_match:
        descriptor = clean_text(descriptor_match.group(1))
        normalized_descriptor = normalize_title(descriptor)
        radio_descriptor = re.fullmatch(r"radio(?: \d+)? (?:drama|play)", normalized_descriptor)
        if normalized_descriptor in TITLE_DESCRIPTORS or radio_descriptor:
            type_text = ", ".join(item for item in (type_text, descriptor) if item)
    date_value = property_value(properties.get(DATE_PROPERTY.get(database, ""))) or {}
    date_start = clean_text(date_value.get("start") if isinstance(date_value, dict) else "")
    year_constraint = ""
    if database in YEAR_PROPERTY:
        year_constraint = _notion_text(property_value(properties.get(YEAR_PROPERTY[database])))
    if not year_constraint and re.match(r"^(?:18|19|20)\d{2}", date_start):
        year_constraint = date_start[:4]
    channel = ""
    radio_match = re.search(r"\bradio\s*(\d+)(?:\s+(extra))?\b", normalize_title(type_text))
    if radio_match:
        channel = f"BBC Radio {radio_match.group(1)}{' Extra' if radio_match.group(2) else ''}"
    venue = _notion_text(property_value(properties.get("Venue")))
    tags = normalize_title(_notion_text(property_value(properties.get("Tags"))))
    if not venue and re.search(r"\bold vic\b", tags):
        venue = "Old Vic Theatre"
    elif not venue and "southwark playhouse" in tags:
        venue = "Southwark Playhouse"
    return {
        "title": title,
        "media_type": type_text,
        "url": _notion_text(property_value(properties.get("Source URL"))),
        "year_constraint": year_constraint,
        # Media dates can be reflection dates, so only Events uses an exact date constraint.
        "event_date": date_start[:10] if database == "Events to attend" else "",
        "venue": venue,
        "channel": channel,
    }


def roles_from_label(value: Any) -> list[str]:
    """Map only explicit credit labels; unknown production roles are ignored."""
    normalized = normalize_title(value)
    if not normalized:
        return []
    roles = []
    if any(word in normalized for word in ("author", "book", "lyrics", "writer", "written", "dramatised", "dramatized", "playwright")):
        if "author" in normalized and not any(word in normalized for word in ("book", "lyrics", "writer", "written", "dramatised", "dramatized", "playwright")):
            roles.append("Author")
        else:
            roles.append("Writer")
    if "lyrics" in normalized or "lyricist" in normalized:
        roles.append("Lyricist")
    if "librett" in normalized:
        roles.append("Librettist")
    music_exclusions = ("musical director", "musical supervisor", "orchestrat", "arranger", "music manager")
    if "music" in normalized and not any(item in normalized for item in music_exclusions):
        roles.append("Composer")
    director_exclusions = ("assistant director", "associate director", "casting director", "musical director")
    if "director" in normalized and not any(item in normalized for item in director_exclusions):
        roles.append("Director")
    if "producer" in normalized:
        roles.append("Producer")
    if "performer" in normalized:
        roles.append("Performer")
    return list(dict.fromkeys(roles))


def split_people(value: Any) -> list[str]:
    text = clean_text(value)
    text = re.sub(r"\s+and\s+", ",", text, flags=re.I)
    return [clean_text(item) for item in text.split(",") if clean_text(item)]


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "svg", "iframe"}:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if re.fullmatch(r"h[1-6]", tag):
            self.parts.append(f"\n{'#' * int(tag[1])} ")
        elif tag in {"br", "p", "div", "section", "article", "li", "tr", "table", "header", "footer", "main"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "svg", "iframe"}:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if re.fullmatch(r"h[1-6]", tag) or tag in {"p", "div", "section", "article", "li", "tr", "table", "header", "footer", "main"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            self.parts.append(data)


def page_lines(content: str) -> list[dict]:
    """Convert HTML or extracted Markdown text into normalized heading/text lines."""
    if re.search(r"<(?:html|body|div|p|h[1-6]|title|script|style)(?:\s|>)", content, flags=re.I):
        parser = _TextExtractor()
        parser.feed(content)
        content = "".join(parser.parts)
    lines = []
    for raw in content.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)$", raw)
        level = len(heading.group(1)) if heading else 0
        text = heading.group(2) if heading else raw
        text = clean_text(text.replace("**", "").replace("__", ""))
        if text:
            lines.append({"level": level, "text": text})
    return lines


def page_title(html: str) -> str:
    match = re.search(r"<title[^>]*>([\s\S]*?)</title>", html, flags=re.I)
    return clean_text(match.group(1)) if match else ""


def _line_text(lines: list[dict]) -> str:
    return "\n".join(item["text"] for item in lines)


def _title_matches(lines: list[dict], html: str, expected_title: str) -> tuple[bool, str]:
    expected = normalize_title(expected_title)
    candidates = []
    for item in lines:
        if item["level"] and normalize_title(item["text"]) == expected:
            candidates.append(item["text"])
    title_text = page_title(html)
    if title_text:
        first_part = re.split(r"\s+[-|]\s+", title_text, maxsplit=1)[0]
        if normalize_title(first_part) == expected or normalize_title(title_text) == expected:
            candidates.append(first_part)
    unique = list(dict.fromkeys(candidates))
    return bool(unique), (unique[0] if unique else "")


def _venue_matches(lines: list[dict], html: str, expected_venue: str) -> bool:
    if not clean_text(expected_venue):
        return True
    expected = normalize_title(expected_venue)
    haystack = normalize_title(_line_text(lines) + " " + page_title(html))
    return bool(expected and expected in haystack)


def _channel_matches(service: dict, expected_channel: str) -> bool:
    if not clean_text(expected_channel):
        return True
    expected = normalize_title(expected_channel)
    candidates = {
        normalize_title(service.get("title")),
        normalize_title(service.get("key")),
        normalize_title(service.get("id")),
    }
    candidates.discard("")
    return any(expected == item or expected in item or item in expected for item in candidates)


def _parse_date_range(value: Any) -> tuple[date, date, str] | None:
    text = clean_text(value).replace("–", "-").replace("—", "-")
    match = re.search(
        r"\b(\d{1,2})\s+([A-Za-z]+)\s*-\s*(\d{1,2})\s+([A-Za-z]+)\s+((?:18|19|20)\d{2})\b",
        text,
        flags=re.I,
    )
    if not match:
        same_month = re.search(
            r"\b(\d{1,2})\s*-\s*(\d{1,2})\s+([A-Za-z]+)\s+((?:18|19|20)\d{2})\b",
            text,
            flags=re.I,
        )
        if same_month:
            start_day, end_day, month, year_text = same_month.groups()
            month_number = MONTHS.get(month.lower())
            if month_number:
                try:
                    year = int(year_text)
                    return (
                        date(year, month_number, int(start_day)),
                        date(year, month_number, int(end_day)),
                        same_month.group(0),
                    )
                except ValueError:
                    return None
        two_years = re.search(
            r"\b(\d{1,2})\s+([A-Za-z]+)\s+((?:18|19|20)\d{2})\s*-\s*(\d{1,2})\s+([A-Za-z]+)\s+((?:18|19|20)\d{2})\b",
            text,
            flags=re.I,
        )
        if not two_years:
            return None
        start_day, start_month, start_year, end_day, end_month, end_year = two_years.groups()
        start_month_number = MONTHS.get(start_month.lower())
        end_month_number = MONTHS.get(end_month.lower())
        if not start_month_number or not end_month_number:
            return None
        try:
            return (
                date(int(start_year), start_month_number, int(start_day)),
                date(int(end_year), end_month_number, int(end_day)),
                two_years.group(0),
            )
        except ValueError:
            return None
    start_day, start_month, end_day, end_month, year_text = match.groups()
    start_month_number = MONTHS.get(start_month.lower())
    end_month_number = MONTHS.get(end_month.lower())
    if not start_month_number or not end_month_number:
        return None
    end_year = int(year_text)
    start_year = end_year - 1 if start_month_number > end_month_number else end_year
    try:
        start = date(start_year, start_month_number, int(start_day))
        end = date(end_year, end_month_number, int(end_day))
    except ValueError:
        return None
    return start, end, match.group(0)


def _production_dates(lines: list[dict], html: str = "") -> list[tuple[date, date, str]]:
    found = []
    for item in lines:
        parsed = _parse_date_range(item["text"])
        if parsed and parsed not in found:
            found.append(parsed)
        iso_range = re.search(r"\b((?:18|19|20)\d{2}-\d{2}-\d{2})\s*(?:-|–|—|\bto\b)\s*((?:18|19|20)\d{2}-\d{2}-\d{2})\b", item["text"])
        if iso_range:
            try:
                parsed_iso = (date.fromisoformat(iso_range.group(1)), date.fromisoformat(iso_range.group(2)), iso_range.group(0))
            except ValueError:
                parsed_iso = None
            if parsed_iso and parsed_iso not in found:
                found.append(parsed_iso)
    if html:
        normalized_html = html_lib.unescape(html).replace('\\"', '"')
        starts = re.findall(r"[\"']?startDate[\"']?\s*:\s*[\"']?((?:18|19|20)\d{2}-\d{2}-\d{2})", normalized_html, flags=re.I)
        ends = re.findall(r"[\"']?endDate[\"']?\s*:\s*[\"']?((?:18|19|20)\d{2}-\d{2}-\d{2})", normalized_html, flags=re.I)
        if starts and len(starts) == len(ends):
            for start_text, end_text in zip(starts, ends):
                try:
                    parsed_structured = (date.fromisoformat(start_text), date.fromisoformat(end_text), f"{start_text} to {end_text}")
                except ValueError:
                    continue
                if parsed_structured not in found:
                    found.append(parsed_structured)
    return found


def _date_check(
    dates: list[tuple[date, date, str]],
    year_constraint: str,
    event_date: str,
) -> tuple[bool, str]:
    if not dates:
        return False, "No unambiguous production date range was found on the page."
    if len(dates) > 1:
        return False, "Conflicting production date ranges were found; review is required."
    start, end, raw = dates[0]
    if year_constraint and not (year_matches(start.isoformat(), year_constraint) or year_matches(end.isoformat(), year_constraint)):
        return False, f"Production date {raw} does not match the requested year {year_constraint}."
    if event_date:
        try:
            requested = date.fromisoformat(clean_text(event_date)[:10])
        except ValueError:
            return False, f"Invalid production/attendance date: {event_date}."
        if not start <= requested <= end:
            return False, f"Date {requested.isoformat()} falls outside the production run {raw}."
    return True, f"Production run verified: {raw}."


def _credit(name: Any, roles: list[str]) -> dict | None:
    cleaned = clean_text(name)
    if not cleaned or not roles:
        return None
    # No person-level external ID is invented when the page does not supply one.
    return normalize_credit(cleaned, roles, None)


def _limited_credits(credits: list[dict]) -> tuple[list[dict], bool, int]:
    """Keep every extracted credit visible, but disable automatic links beyond caps."""
    cast = [item for item in credits if any(role in {"Cast member", "Lead actor"} for role in item.get("roles", []))]
    other = [item for item in credits if item not in cast]
    limited, _ = dedupe_credits(other + cast, limit=100)
    cast_seen = 0
    truncated = False
    for index, credit in enumerate(limited):
        is_cast = any(role in {"Cast member", "Lead actor"} for role in credit.get("roles", []))
        if is_cast:
            cast_seen += 1
        over_cast_cap = is_cast and cast_seen > MAX_CAST_CREDITS
        over_total_cap = index >= MAX_TOTAL_CREDITS
        if over_cast_cap or over_total_cap:
            credit["auto_link"] = False
            credit["review_reason"] = "Credit exceeds the automatic import cap; review it before linking."
            truncated = True
    omitted_cast = max(0, cast_seen - MAX_CAST_CREDITS)
    return limited, truncated, omitted_cast


def parse_bbc_credits(synopsis: str) -> tuple[list[dict], bool]:
    credits = []
    cast_count = 0
    in_production_team = False
    credits_finished = False
    for raw in str(synopsis or "").splitlines():
        line = clean_text(raw)
        if not line:
            continue
        if credits_finished:
            continue
        if line.lower() == "production team:":
            in_production_team = True
            continue
        if line.startswith("A BBC Studios Production"):
            in_production_team = False
            credits_finished = True
            continue
        if not in_production_team and (line.startswith("Written by ") or line.startswith("Dramatised by ") or line.startswith("Dramatized by ")):
            role_text, name = line.split(" by ", 1)
            credit = _credit(name, roles_from_label(role_text))
            if credit:
                credits.append(credit)
            continue
        if in_production_team and ":" in line:
            label, names = line.split(":", 1)
            roles = roles_from_label(label)
            for name in split_people(names):
                credit = _credit(name, roles)
                if credit:
                    credits.append(credit)
            continue
        if in_production_team:
            # Any non-credit line after the production team ends the credit block.
            in_production_team = False
            credits_finished = True
            continue
        if line.startswith("With "):
            names = split_people(line[5:])
            cast_count += len(names)
            for name in names:
                credit = _credit(name, ["Cast member"])
                if credit:
                    credits.append(credit)
            continue
        cast_match = re.match(r"^(.+?)\s*(?:\.{3,}|…+(?:\.\s*)*)\s*(.+)$", line)
        if cast_match and not re.search(r"\b(?:written|dramatised|produced|directed)\b", line, flags=re.I):
            character, name = cast_match.groups()
            if len(character) <= 100:
                cast_count += 1
                credit = _credit(name, ["Cast member"])
                if credit:
                    credits.append(credit)
    limited, truncated, omitted_cast = _limited_credits(credits)
    return limited, truncated or omitted_cast > 0 or cast_count > MAX_CAST_CREDITS


def _heading_pairs(lines: list[dict], start: int, end: int, minimum_level: int) -> list[tuple[str, str]]:
    pairs = []
    index = start
    while index + 1 < end:
        current = lines[index]
        following = lines[index + 1]
        if current["level"] >= minimum_level and following["level"] >= minimum_level:
            pairs.append((current["text"], following["text"]))
            index += 2
            continue
        index += 1
    return pairs


def parse_company_credits(lines: list[dict]) -> tuple[list[dict], bool]:
    start = next((index for index, item in enumerate(lines) if normalize_title(item["text"]) == "the company"), None)
    if start is None:
        return [], True
    end = next((index for index in range(start + 1, len(lines)) if normalize_title(lines[index]["text"]) in {"how to find us", "food drink"}), len(lines))
    pairs = _heading_pairs(lines, start + 1, end, minimum_level=5)
    credits = []
    cast_count = 0
    creative_started = False
    for name, role_label in pairs:
        roles = roles_from_label(role_label)
        if roles:
            creative_started = True
            credit = _credit(name, roles)
            if credit:
                credits.append(credit)
        elif not creative_started:
            cast_count += 1
            credit = _credit(name, ["Cast member"])
            if credit:
                credits.append(credit)
    # Repeat the explicit header credits, then deduplicate against The Company.
    for item in lines[:start]:
        if not item["level"] or len(item["text"]) > 140:
            continue
        match = re.match(r"^(.+?)\s+by\s+(.+)$", item["text"], flags=re.I)
        if not match:
            continue
        label, name = match.groups()
        if len(label) > 60 or len(name) > 80 or re.search(r"[.!?;]", name) or " by " in name.lower():
            continue
        roles = roles_from_label(label)
        credit = _credit(name, roles)
        if credit:
            credits.append(credit)
    limited, truncated, omitted_cast = _limited_credits(credits)
    return limited, truncated or omitted_cast > 0 or cast_count > MAX_CAST_CREDITS


def parse_old_vic_credits(lines: list[dict]) -> tuple[list[dict], bool]:
    pairs = []
    for index in range(len(lines) - 2):
        name = lines[index]
        role = lines[index + 1]
        biography = lines[index + 2]["text"]
        if name["level"] < 3 or role["level"] != 0 or len(role["text"]) > 100:
            continue
        if not biography.startswith(("Theatre includes", "Theatre as", "Film includes", "Television includes", "Other work includes", "Training includes")):
            continue
        pairs.append((name["text"], role["text"]))
    credits = []
    cast_count = 0
    creative_started = False
    for name, role_label in pairs:
        roles = roles_from_label(role_label)
        if roles:
            creative_started = True
            credit = _credit(name, roles)
            if credit:
                credits.append(credit)
        elif not creative_started:
            cast_count += 1
            credit = _credit(name, ["Cast member"])
            if credit:
                credits.append(credit)
    limited, truncated, omitted_cast = _limited_credits(credits)
    return limited, truncated or omitted_cast > 0 or cast_count > MAX_CAST_CREDITS


class WebPageClient:
    def __init__(self):
        self.client = httpx.AsyncClient(
            timeout=35.0,
            headers={
                "User-Agent": "creator-credit-automation/1.0 (https://github.com/AllyLG23/creator-credit-automation)",
                "Accept": "text/html,application/json;q=0.9",
            },
            follow_redirects=True,
        )
        self._last_request: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.client.aclose()

    def _rule(self, url: str) -> dict:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or host not in HOST_RULES or parts.username or parts.password:
            raise ValueError(f"Unsupported webpage URL host or scheme: {host or parts.scheme}")
        return HOST_RULES[host]

    async def _throttle(self, url: str):
        host = (urlsplit(url).hostname or "").lower()
        interval = float(HOST_RULES[host]["interval"])
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = interval - (time.monotonic() - self._last_request.get(host, 0.0))
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request[host] = time.monotonic()

    async def _fetch_text(self, url: str) -> tuple[str, str]:
        self._rule(url)
        last_error = None
        for attempt in range(4):
            await self._throttle(url)
            try:
                response = await self.client.get(url)
            except (httpx.TimeoutException, httpx.NetworkError) as error:
                last_error = error
                await asyncio.sleep(0.6 * (2**attempt))
                continue
            self._rule(str(response.url))
            if response.status_code == 429 or response.status_code >= 500:
                last_error = RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
                await asyncio.sleep(min(0.6 * (2**attempt), 15.0))
                continue
            if response.status_code >= 400:
                raise RuntimeError(f"{urlsplit(url).hostname} HTTP {response.status_code}: {response.text[:400]}")
            return response.text, str(response.url)
        raise RuntimeError(f"Webpage request failed after retries: {last_error}")

    async def _fetch_json(self, url: str) -> dict:
        text, _ = await self._fetch_text(url)
        return json.loads(text)

    async def lookup(
        self,
        title_value: str,
        media_type: str,
        source_url: str,
        year_constraint: str = "",
        event_date: str = "",
        venue: str = "",
        channel: str = "",
    ) -> dict:
        title, embedded_year = clean_webpage_title(title_value)
        constraint = year_constraint or (embedded_year or "")
        kind = webpage_kind(media_type)
        if not title:
            return lookup_result("Webpage", "no_match", notes="No usable title.")
        if not kind:
            return lookup_result("Webpage", "ambiguous", notes="The webpage adapter requires an explicit stage or radio type.")
        if not constraint and not event_date:
            return lookup_result("Webpage", "ambiguous", notes="A production/broadcast year or exact date is required for a webpage match.")
        try:
            rule = self._rule(source_url)
        except ValueError as error:
            return lookup_result("Webpage", "ambiguous", notes=str(error))
        adapter = rule["adapter"]
        if (adapter == "bbc" and kind != "radio") or (adapter != "bbc" and kind != "stage"):
            return lookup_result("Webpage", "ambiguous", notes=f"The entry type {media_type!r} is incompatible with this {adapter} webpage source.")
        try:
            if adapter == "bbc":
                return await self._lookup_bbc(title, media_type, source_url, constraint, event_date, channel)
            if adapter == "southwark":
                return await self._lookup_southwark(title, source_url, constraint, event_date, venue)
            return await self._lookup_old_vic(title, source_url, constraint, event_date, venue)
        except Exception as error:
            return lookup_result("Webpage", "error", notes=f"Webpage lookup failed: {error}"[:1500])

    async def _lookup_bbc(self, title: str, media_type: str, source_url: str, constraint: str, event_date: str, channel: str) -> dict:
        parts = urlsplit(source_url)
        match = re.fullmatch(r"/programmes/([a-z0-9]+)(?:\.json)?", parts.path, flags=re.I)
        if not match:
            return lookup_result("BBC Programmes", "ambiguous", notes="Only explicit BBC /programmes/PID episode or series URLs are supported.")
        pid = match.group(1).lower()
        payload = await self._fetch_json(f"https://www.bbc.co.uk/programmes/{pid}.json")
        programme = payload.get("programme") or {}
        parent = (programme.get("parent") or {}).get("programme") or {}
        service = (programme.get("ownership") or {}).get("service") or (parent.get("ownership") or {}).get("service") or {}
        if service.get("type") != "radio":
            return lookup_result("BBC Programmes", "ambiguous", notes="The BBC programme is not identified as radio.")
        if not _channel_matches(service, channel):
            return lookup_result("BBC Programmes", "ambiguous", notes=f"BBC channel {service.get('title')} does not match {channel}.")
        display = programme.get("display_title") or {}
        parent_display = parent.get("display_title") or {}
        raw_titles = [
            programme.get("title"), display.get("title"), display.get("subtitle"),
            parent.get("title"), parent_display.get("title"), parent_display.get("subtitle"),
        ]
        normalized_titles = set()
        matched_title = ""
        for raw in raw_titles:
            cleaned = re.sub(r",\s*Episode\s+\d+.*$", "", clean_text(raw), flags=re.I)
            normalized = normalize_title(cleaned)
            if normalized:
                normalized_titles.add(normalized)
            if normalize_title(cleaned) == normalize_title(title) and not matched_title:
                matched_title = cleaned
        if normalize_title(title) not in normalized_titles:
            return lookup_result("BBC Programmes", "ambiguous", notes="The BBC programme/series title does not exactly match the entry title.")
        broadcast = programme.get("first_broadcast_date") or parent.get("first_broadcast_date") or ""
        if constraint and not year_matches(broadcast, constraint):
            return lookup_result("BBC Programmes", "ambiguous", notes=f"BBC broadcast date {broadcast} does not match {constraint}.")
        if event_date and clean_text(event_date)[:10] != clean_text(broadcast)[:10]:
            return lookup_result("BBC Programmes", "ambiguous", notes=f"Requested date {event_date} does not match BBC first broadcast {broadcast}.")
        if not broadcast:
            return lookup_result("BBC Programmes", "ambiguous", notes="The BBC page did not expose a first broadcast date.")
        synopsis = programme.get("long_synopsis") or programme.get("medium_synopsis") or ""
        credits, truncated = parse_bbc_credits(synopsis)
        source_pid = parent.get("pid") if normalize_title(parent.get("title")) == normalize_title(title) and parent.get("pid") else pid
        external_ids = [f"BBC:programme:{pid}"]
        if parent.get("pid"):
            external_ids.append(f"BBC:programme:{parent['pid']}")
        notes = f"BBC title, radio service and first broadcast {broadcast} verified. Explicit cast and production credits only."
        if truncated:
            notes += " Cast or total credits exceeded the automatic import cap; omitted credits require review."
        return lookup_result(
            "BBC Programmes", "matched",
            source_url=f"https://www.bbc.co.uk/programmes/{pid}", source_id=source_pid,
            matched_title=matched_title or title, matched_year=candidate_year(broadcast),
            credits=credits, external_ids=external_ids, notes=notes, partial=truncated,
        )

    async def _lookup_southwark(self, title: str, source_url: str, constraint: str, event_date: str, venue: str) -> dict:
        parts = urlsplit(source_url)
        match = re.fullmatch(r"/productions/([a-z0-9-]+)/?", parts.path, flags=re.I)
        if not match:
            return lookup_result("Southwark Playhouse", "ambiguous", notes="Only explicit Southwark /productions/SLUG URLs are supported.")
        slug = match.group(1).lower()
        html, _ = await self._fetch_text(source_url)
        lines = page_lines(html)
        title_ok, matched_title = _title_matches(lines, html, title)
        if not title_ok:
            return lookup_result("Southwark Playhouse", "ambiguous", notes="The Southwark production title does not exactly match the entry title.")
        if not _venue_matches(lines, html, venue):
            return lookup_result("Southwark Playhouse", "ambiguous", notes=f"Venue {venue} was not verified on the Southwark page.")
        credits, truncated = parse_company_credits(lines)
        date_ok, date_note = _date_check(_production_dates(lines, html), constraint, event_date)
        external_ids = [f"Southwark Playhouse:production:{slug}"]
        if not date_ok:
            return lookup_result(
                "Southwark Playhouse", "ambiguous", source_url=source_url, source_id=slug,
                matched_title=matched_title or title, credits=credits, external_ids=external_ids,
                notes=date_note + " Extracted credits are review-only.", partial=True,
            )
        notes = f"Southwark title, venue and production run verified. {date_note} Explicit company credits only."
        if truncated:
            notes += " Cast or total credits exceeded the automatic import cap; omitted credits require review."
        return lookup_result(
            "Southwark Playhouse", "matched", source_url=source_url, source_id=slug,
            matched_title=matched_title or title,
            matched_year=candidate_year(_production_dates(lines, html)[0][2]), credits=credits,
            external_ids=external_ids, notes=notes, partial=truncated,
        )

    async def _lookup_old_vic(self, title: str, source_url: str, constraint: str, event_date: str, venue: str) -> dict:
        parts = urlsplit(source_url)
        match = re.fullmatch(r"/stage/([a-z0-9-]+)/?", parts.path, flags=re.I)
        if not match:
            return lookup_result("Old Vic Theatre", "ambiguous", notes="Only explicit Old Vic /stage/SLUG URLs are supported.")
        slug = match.group(1).lower()
        html, _ = await self._fetch_text(source_url)
        lines = page_lines(html)
        title_ok, matched_title = _title_matches(lines, html, title)
        if not title_ok:
            return lookup_result("Old Vic Theatre", "ambiguous", notes="The Old Vic production title does not exactly match the entry title.")
        if not _venue_matches(lines, html, venue):
            return lookup_result("Old Vic Theatre", "ambiguous", notes=f"Venue {venue} was not verified on the Old Vic page.")
        credits, truncated = parse_old_vic_credits(lines)
        date_ok, date_note = _date_check(_production_dates(lines, html), constraint, event_date)
        external_ids = [f"Old Vic Theatre:production:{slug}"]
        if not date_ok:
            return lookup_result(
                "Old Vic Theatre", "ambiguous", source_url=source_url, source_id=slug,
                matched_title=matched_title or title, credits=credits, external_ids=external_ids,
                notes=date_note + " Extracted credits are review-only.", partial=True,
            )
        notes = f"Old Vic title, venue and production run verified. {date_note} Explicit cast and primary creative credits only."
        if truncated:
            notes += " Cast or total credits exceeded the automatic import cap; omitted credits require review."
        return lookup_result(
            "Old Vic Theatre", "matched", source_url=source_url, source_id=slug,
            matched_title=matched_title or title,
            matched_year=candidate_year(_production_dates(lines, html)[0][2]), credits=credits,
            external_ids=external_ids, notes=notes, partial=truncated,
        )
