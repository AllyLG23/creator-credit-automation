import asyncio
import os
import time
from typing import Any

import httpx

from .matching import (
    candidate_year,
    clean_lookup_title,
    clean_text,
    creator_hints,
    dedupe_credits,
    description_compatible,
    infer_type_from_notes,
    normalize_credit,
    normalize_media_type,
    normalize_title,
    parse_year_constraint,
    year_matches,
)


def lookup_result(
    source: str,
    status: str,
    *,
    source_url: str = "",
    source_id: str = "",
    matched_title: str = "",
    matched_year: int | None = None,
    credits: list[dict] | None = None,
    external_ids: list[str] | None = None,
    notes: str = "",
    partial: bool = False,
    candidates: list[dict] | None = None,
) -> dict:
    return {
        "source": source,
        "status": status,
        "confidence": "high" if status == "matched" and not partial else "low",
        "source_url": source_url,
        "source_id": str(source_id or ""),
        "matched_title": matched_title,
        "matched_year": matched_year,
        "credits": credits or [],
        "external_ids": external_ids or [],
        "notes": notes,
        "partial": partial,
        "candidates": candidates or [],
    }


def _candidate(row: dict, *, id_key: str = "id", title_key: str = "title", year_key: str = "year") -> dict:
    return {
        "id": str(row.get(id_key) or ""),
        "title": clean_text(row.get(title_key)),
        "year": row.get(year_key),
        "description": clean_text(row.get("description")),
        "url": clean_text(row.get("url")),
    }


def _claim_values(entity: dict, property_id: str) -> list[dict]:
    values = []
    for claim in (entity.get("claims") or {}).get(property_id, []):
        snak = claim.get("mainsnak") or {}
        datavalue = snak.get("datavalue") or {}
        value = datavalue.get("value")
        if value is not None:
            values.append(value)
    return values


def _entity_id(value: Any) -> str:
    if isinstance(value, dict):
        return clean_text(value.get("id"))
    return ""


def _time_value(value: Any) -> str:
    if isinstance(value, dict):
        return clean_text(value.get("time"))
    return ""


def _external_id(property_id: str, prefix: str, value: Any) -> str:
    text = clean_text(value)
    return f"{prefix}:{text}" if text else ""


class SourceClient:
    def __init__(self, tmdb_api_key: str | None = None):
        self.tmdb_api_key = tmdb_api_key or os.environ.get("TMDB_API_KEY", "")
        if not self.tmdb_api_key:
            raise RuntimeError("TMDB_API_KEY is not configured")
        self.client = httpx.AsyncClient(
            timeout=35.0,
            headers={
                "User-Agent": "creator-credit-automation/1.0 (https://github.com/AllyLG23/creator-credit-automation)",
                "Accept": "application/json",
            },
            follow_redirects=True,
        )
        self._last_request: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.client.aclose()

    def _host_key(self, url: str) -> str:
        return url.split("/")[2]

    async def _throttle(self, url: str):
        host = self._host_key(url)
        lock = self._locks.setdefault(host, asyncio.Lock())
        interval = 1.05 if "musicbrainz.org" in host else 0.16
        async with lock:
            wait = interval - (time.monotonic() - self._last_request.get(host, 0.0))
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request[host] = time.monotonic()

    async def request(self, method: str, url: str, **kwargs) -> dict:
        last_error = None
        for attempt in range(6):
            await self._throttle(url)
            try:
                response = await self.client.request(method, url, **kwargs)
            except (httpx.TimeoutException, httpx.NetworkError) as error:
                last_error = error
                await asyncio.sleep(0.6 * (2**attempt))
                continue
            if response.status_code == 429 or response.status_code >= 500:
                last_error = RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else 0.6 * (2**attempt)
                except ValueError:
                    delay = 0.6 * (2**attempt)
                await asyncio.sleep(min(max(delay, 0.5), 30.0))
                continue
            if response.status_code >= 400:
                raise RuntimeError(f"{self._host_key(url)} HTTP {response.status_code}: {response.text[:400]}")
            return response.json()
        raise RuntimeError(f"Source request failed after retries: {last_error}")

    async def lookup(
        self,
        title_value: str,
        media_type: str,
        year_constraint: str = "",
        notes: str = "",
        type_text: str = "",
    ) -> dict:
        title, embedded_year = clean_lookup_title(title_value)
        constraint = year_constraint or (embedded_year or "")
        raw_type = clean_text(media_type).lower()
        valid_types = {"movie", "tv", "book", "music", "play", "article", "game", "exhibition", "other", "unknown", "ambiguous"}
        media_type = raw_type if raw_type in valid_types else normalize_media_type(raw_type)
        if media_type == "unknown":
            media_type = infer_type_from_notes(notes)
        if not title:
            return lookup_result("None", "no_match", notes="No usable title.")
        if media_type == "ambiguous":
            return lookup_result(
                "None",
                "ambiguous",
                notes="The entry combines multiple creative media types; choose the intended adaptation before linking credits.",
            )
        try:
            if media_type in {"movie", "tv"}:
                return await self._with_wikidata_fallback(
                    lambda: self.lookup_tmdb(title, media_type, constraint),
                    lambda: self.lookup_wikidata(title, media_type, constraint), "TMDB",
                )
            if media_type == "book":
                return await self._with_wikidata_fallback(
                    lambda: self.lookup_open_library(title, constraint, notes),
                    lambda: self.lookup_wikidata(title, media_type, constraint), "Open Library",
                )
            if media_type == "article":
                return await self._with_wikidata_fallback(
                    lambda: self.lookup_crossref(title, constraint, media_type),
                    lambda: self.lookup_wikidata(title, media_type, constraint), "Crossref",
                )
            if media_type == "music":
                return await self._with_wikidata_fallback(
                    lambda: self.lookup_musicbrainz(title, constraint, type_text, notes),
                    lambda: self.lookup_wikidata(title, media_type, constraint), "MusicBrainz",
                )
            if media_type == "unknown":
                return await self._lookup_unknown(title, constraint, type_text, notes)
            return await self.lookup_wikidata(title, media_type, constraint)
        except Exception as error:
            return lookup_result("None", "error", notes=f"Online lookup failed: {error}"[:1500])

    async def _with_wikidata_fallback(self, primary_call, fallback_call, primary_source: str) -> dict:
        try:
            primary = await primary_call()
        except Exception as primary_error:
            try:
                fallback = await fallback_call()
            except Exception as fallback_error:
                return lookup_result(
                    primary_source, "error",
                    notes=f"{primary_source} failed: {primary_error}; Wikidata fallback failed: {fallback_error}"[:1500],
                )
            if fallback["status"] == "matched":
                fallback["partial"] = True
                fallback["confidence"] = "low"
                fallback["notes"] = f"{primary_source} was unavailable ({primary_error}); a unique Wikidata fallback match was found and requires review. " + fallback.get("notes", "")
                return fallback
            return lookup_result(
                primary_source, "error",
                notes=f"{primary_source} failed: {primary_error}; Wikidata fallback status: {fallback['status']} {fallback.get('notes', '')}"[:1500],
            )
        if primary["status"] == "no_match":
            try:
                fallback = await fallback_call()
            except Exception as fallback_error:
                return lookup_result(
                    primary_source, "error",
                    notes=f"{primary_source} found no match; Wikidata fallback failed: {fallback_error}"[:1500],
                )
            return self._fallback_result(primary, fallback)
        return primary

    def _fallback_result(self, primary: dict, fallback: dict) -> dict:
        if fallback["status"] == "matched":
            fallback["notes"] = "; ".join(
                filter(None, [f"{primary['source']} found no exact match", fallback.get("notes", "")])
            )
            return fallback
        if fallback["status"] in {"ambiguous", "error"}:
            return fallback
        primary["notes"] = "; ".join(
            filter(None, [primary.get("notes", ""), f"{fallback['source']} also found no exact match"])
        )
        return primary

    async def _lookup_unknown(self, title: str, constraint: str, type_text: str, notes: str = "") -> dict:
        calls = [
            self.lookup_tmdb(title, "movie", constraint),
            self.lookup_tmdb(title, "tv", constraint),
            self.lookup_open_library(title, constraint, notes),
            self.lookup_musicbrainz(title, constraint, type_text, notes),
            self.lookup_wikidata(title, "unknown", constraint),
            self.lookup_crossref(title, constraint, "unknown"),
        ]
        results = await asyncio.gather(*calls, return_exceptions=True)
        normalized = [
            item if isinstance(item, dict) else lookup_result("None", "error", notes=str(item))
            for item in results
        ]
        matched = [item for item in normalized if item["status"] == "matched"]
        problematic = [item for item in normalized if item["status"] in {"ambiguous", "error"}]
        if len(matched) == 1 and not problematic:
            match = matched[0]
            return lookup_result(
                match["source"], "ambiguous",
                source_url=match.get("source_url", ""),
                source_id=match.get("source_id", ""),
                matched_title=match.get("matched_title", ""),
                matched_year=match.get("matched_year"),
                notes=(
                    "One exact title match was found, but the entry has no compatible media type. "
                    "Confirm the intended type before any creator credits can be linked."
                ),
                candidates=[{
                    "id": match.get("source_id", ""),
                    "title": match.get("matched_title", ""),
                    "year": match.get("matched_year"),
                    "url": match.get("source_url", ""),
                    "description": match.get("source", ""),
                }],
            )
        candidates = []
        for item in normalized:
            candidates.extend(item.get("candidates", []))
            if item["status"] == "matched":
                candidates.append({
                    "id": item["source_id"], "title": item["matched_title"],
                    "year": item["matched_year"], "url": item["source_url"],
                    "description": item["source"],
                })
        notes = "No unique cross-source match; intended media type or adaptation needs review."
        if problematic:
            notes += " " + " | ".join(
                f"{item['source']}: {item['status']} {item.get('notes', '')}" for item in problematic
            )[:1200]
        return lookup_result("None", "ambiguous", notes=notes[:1800], candidates=candidates[:20])

    async def lookup_tmdb(self, title: str, media_type: str, constraint: str) -> dict:
        if media_type not in {"movie", "tv"}:
            return lookup_result("TMDB", "no_match")
        endpoint = "movie" if media_type == "movie" else "tv"
        params: dict[str, Any] = {
            "query": title,
            "include_adult": "false",
            "language": "en-US",
            "page": 1,
        }
        headers = {}
        if self.tmdb_api_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {self.tmdb_api_key}"
        else:
            params["api_key"] = self.tmdb_api_key
        exact_constraint = parse_year_constraint(constraint)
        if exact_constraint.get("kind") == "exact":
            params["year" if media_type == "movie" else "first_air_date_year"] = exact_constraint["year"]
        payload = await self.request(
            "GET", f"https://api.themoviedb.org/3/search/{endpoint}", params=params, headers=headers
        )
        matches = []
        for row in payload.get("results", []):
            row_title = row.get("title") or row.get("name") or ""
            original_title = row.get("original_title") or row.get("original_name") or ""
            if normalize_title(title) not in {normalize_title(row_title), normalize_title(original_title)}:
                continue
            date = row.get("release_date") or row.get("first_air_date") or ""
            if not year_matches(date, constraint):
                continue
            matches.append(row)
        if not matches:
            return lookup_result("TMDB", "no_match", notes=f"No exact {media_type} title/year match.")
        if len(matches) > 1:
            return lookup_result(
                "TMDB", "ambiguous", notes="More than one exact TMDB title/year match.",
                candidates=[_candidate({
                    "id": row.get("id"), "title": row.get("title") or row.get("name"),
                    "year": row.get("release_date") or row.get("first_air_date"),
                    "description": row.get("overview", "")[:180],
                    "url": f"https://www.themoviedb.org/{endpoint}/{row.get('id')}",
                }) for row in matches[:10]],
            )
        row = matches[0]
        tmdb_id = row["id"]
        detail_params = {"append_to_response": "credits,aggregate_credits,external_ids", "language": "en-US"}
        if not self.tmdb_api_key.startswith("eyJ"):
            detail_params["api_key"] = self.tmdb_api_key
        details = await self.request(
            "GET",
            f"https://api.themoviedb.org/3/{endpoint}/{tmdb_id}",
            params=detail_params,
            headers=headers,
        )
        credits = []
        cast = (details.get("credits") or {}).get("cast") or []
        for person in sorted(cast, key=lambda item: item.get("order", 999))[:5]:
            credits.append(normalize_credit(
                person.get("name") or person.get("original_name"), ["Lead actor"],
                f"TMDB:person:{person.get('id')}" if person.get("id") else None,
            ))
        crew = list((details.get("credits") or {}).get("crew") or [])
        crew += list((details.get("aggregate_credits") or {}).get("crew") or [])
        crew_credits = []
        series_creators = []
        for person in crew:
            department = clean_text(person.get("department"))
            jobs = person.get("jobs") or [{"job": person.get("job")}]
            for job_item in jobs:
                job = clean_text(job_item.get("job"))
                role = None
                if job == "Director":
                    role = "Director"
                elif job in {"Writer", "Screenplay", "Story", "Teleplay"} or department == "Writing":
                    role = "Writer"
                if role:
                    crew_credits.append(normalize_credit(
                        person.get("name") or person.get("original_name"), [role],
                        f"TMDB:person:{person.get('id')}" if person.get("id") else None,
                    ))
        for person in details.get("created_by") or []:
            series_creators.append(normalize_credit(
                person.get("name") or person.get("original_name"), ["Creator"],
                f"TMDB:person:{person.get('id')}" if person.get("id") else None,
            ))
        crew_credits.sort(key=lambda credit: 0 if "Writer" in (credit.get("roles") or []) else 1)
        credits += series_creators + crew_credits
        credits, truncated = dedupe_credits(credits)
        matched_title = details.get("title") or details.get("name") or row_title
        date = details.get("release_date") or details.get("first_air_date") or date
        external_ids = [f"TMDB:{endpoint}:{tmdb_id}"]
        external = details.get("external_ids") or {}
        if details.get("imdb_id") or external.get("imdb_id"):
            external_ids.append(f"IMDb:{details.get('imdb_id') or external.get('imdb_id')}")
        if external.get("tvdb_id"):
            external_ids.append(f"TVDB:{external.get('tvdb_id')}")
        return lookup_result(
            "TMDB", "matched", source_url=f"https://www.themoviedb.org/{endpoint}/{tmdb_id}",
            source_id=f"{endpoint}:{tmdb_id}", matched_title=matched_title,
            matched_year=candidate_year(date), credits=credits, external_ids=external_ids,
            notes="Top five billed cast, directors, writers" + (" and available TV series/episode creators" if media_type == "tv" else "") + " included.",
            partial=truncated,
        )

    async def lookup_open_library(self, title: str, constraint: str, notes: str = "") -> dict:
        payload = await self.request(
            "GET", "https://openlibrary.org/search.json",
            params={
                "title": title, "limit": 30,
                "fields": "key,title,author_name,author_key,first_publish_year,type",
            },
        )
        by_work = {}
        for row in payload.get("docs", []):
            if normalize_title(row.get("title")) != normalize_title(title):
                continue
            if not year_matches(row.get("first_publish_year"), constraint):
                continue
            key = clean_text(row.get("key"))
            if key and key not in by_work:
                by_work[key] = row
        matches = list(by_work.values())
        if not matches:
            return lookup_result("Open Library", "no_match", notes="No exact Open Library title/year match.")
        if len(matches) > 1:
            return lookup_result(
                "Open Library", "ambiguous", notes="More than one exact Open Library work match.",
                candidates=[_candidate({
                    "id": row.get("key"), "title": row.get("title"), "year": row.get("first_publish_year"),
                    "url": f"https://openlibrary.org{row.get('key')}",
                }) for row in matches[:10]],
            )
        row = matches[0]
        names = row.get("author_name") or []
        keys = row.get("author_key") or []
        credits = []
        for index, name in enumerate(names):
            key = keys[index] if index < len(keys) else None
            credits.append(normalize_credit(
                name, ["Author"], f"Open Library:{key}" if key else None
            ))
        key = clean_text(row.get("key"))
        multiple_contributors = len(credits) > 1
        hints = {normalize_title(hint) for hint in creator_hints(notes)}
        for credit in credits:
            if hints or multiple_contributors:
                hinted = normalize_title(credit.get("name")) in hints
                credit["auto_link"] = hinted if hints else False
                if not credit["auto_link"]:
                    credit["review_reason"] = "Open Library contributor role is uncertain; an explicit creator hint is required."
        notes = "Authors and available Open Library author keys included."
        if multiple_contributors:
            notes += " Multiple contributor names were returned; verify author, editor and translator roles before treating the set as complete."
        if hints:
            notes += " Explicit creator hints from Notes were used to limit automatic links."
        needs_review = any(credit.get("auto_link") is False for credit in credits)
        return lookup_result(
            "Open Library", "matched", source_url=f"https://openlibrary.org{key}",
            source_id=key, matched_title=row.get("title"), matched_year=row.get("first_publish_year"),
            credits=credits, external_ids=[f"Open Library:{key}"],
            notes=notes, partial=needs_review,
        )

    async def lookup_musicbrainz(self, title: str, constraint: str, type_text: str = "", notes: str = "") -> dict:
        normalized_type = normalize_title(type_text)
        artist_lookup = any(word in normalized_type.split() for word in {"artist", "band", "musician"})
        if artist_lookup:
            return await self._musicbrainz_artist(title, constraint)
        hints = creator_hints(notes)
        query = f'releasegroup:"{title.replace(chr(34), "")}"'
        if hints:
            query += f' AND artist:"{hints[0].replace(chr(34), "")}"'
        payload = await self.request(
            "GET", "https://musicbrainz.org/ws/2/release-group/",
            params={"query": query, "fmt": "json", "limit": 25},
        )
        matches = []
        for row in payload.get("release-groups", []):
            if normalize_title(row.get("title")) != normalize_title(title):
                continue
            if not year_matches(row.get("first-release-date"), constraint):
                continue
            primary_type = normalize_title(row.get("primary-type"))
            if "album" in normalized_type.split() and primary_type and primary_type != "album":
                continue
            if "single" in normalized_type.split() and primary_type and primary_type != "single":
                continue
            if "ep" in normalized_type.split() and primary_type and primary_type != "ep":
                continue
            matches.append(row)
        if not matches:
            return lookup_result("MusicBrainz", "no_match", notes="No exact MusicBrainz release-group title/year match.")
        if len(matches) > 1:
            return lookup_result(
                "MusicBrainz", "ambiguous", notes="More than one exact MusicBrainz release-group match.",
                candidates=[_candidate({
                    "id": row.get("id"), "title": row.get("title"), "year": row.get("first-release-date"),
                    "description": row.get("primary-type"), "url": f"https://musicbrainz.org/release-group/{row.get('id')}",
                }) for row in matches[:10]],
            )
        row = matches[0]
        credits = []
        for item in row.get("artist-credit") or []:
            artist = item.get("artist") or {}
            credits.append(normalize_credit(
                item.get("name") or artist.get("name"), ["Artist"],
                f"MusicBrainz:artist:{artist.get('id')}" if artist.get("id") else None,
            ))
        release_id = row["id"]
        hint_names = {normalize_title(hint) for hint in hints}
        for credit in credits:
            if hint_names:
                credit["auto_link"] = normalize_title(credit.get("name")) in hint_names
                if not credit["auto_link"]:
                    credit["review_reason"] = "MusicBrainz artist credit does not match the explicit creator hint in Notes."
        notes_text = "Release-group artist credits included."
        if hint_names:
            notes_text += " Explicit creator hints from Notes were used in the lookup and to limit automatic links."
        return lookup_result(
            "MusicBrainz", "matched", source_url=f"https://musicbrainz.org/release-group/{release_id}",
            source_id=f"release-group:{release_id}", matched_title=row.get("title"),
            matched_year=candidate_year(row.get("first-release-date")), credits=credits,
            external_ids=[f"MusicBrainz:release-group:{release_id}"],
            notes=notes_text,
            partial=any(credit.get("auto_link") is False for credit in credits),
        )

    async def _musicbrainz_artist(self, title: str, constraint: str) -> dict:
        payload = await self.request(
            "GET", "https://musicbrainz.org/ws/2/artist/",
            params={"query": f'artist:"{title.replace(chr(34), "")}"', "fmt": "json", "limit": 25},
        )
        matches = []
        for row in payload.get("artists", []):
            names = [row.get("name"), row.get("sort-name")]
            names.extend(alias.get("name") for alias in row.get("aliases") or [])
            if normalize_title(title) not in {normalize_title(name) for name in names if name}:
                continue
            date = (row.get("life-span") or {}).get("begin")
            if not year_matches(date, constraint):
                continue
            matches.append(row)
        if not matches:
            return lookup_result("MusicBrainz", "no_match", notes="No exact MusicBrainz artist match.")
        if len(matches) > 1:
            return lookup_result("MusicBrainz", "ambiguous", notes="More than one exact MusicBrainz artist match.")
        row = matches[0]
        artist_id = row["id"]
        credit = normalize_credit(row.get("name"), ["Artist"], f"MusicBrainz:artist:{artist_id}")
        return lookup_result(
            "MusicBrainz", "matched", source_url=f"https://musicbrainz.org/artist/{artist_id}",
            source_id=f"artist:{artist_id}", matched_title=row.get("name"),
            matched_year=candidate_year((row.get("life-span") or {}).get("begin")),
            credits=[credit], external_ids=[f"MusicBrainz:artist:{artist_id}"],
            notes="Exact artist identity matched.",
        )

    async def lookup_crossref(self, title: str, constraint: str, media_type: str = "article") -> dict:
        payload = await self.request(
            "GET", "https://api.crossref.org/works",
            params={
                "query.title": title, "rows": 30,
                "select": "DOI,title,author,published,issued,type,URL",
            },
        )
        matches = []
        for row in (payload.get("message") or {}).get("items", []):
            titles = row.get("title") or []
            if normalize_title(title) not in {normalize_title(item) for item in titles}:
                continue
            date_parts = (row.get("issued") or row.get("published") or {}).get("date-parts") or []
            year = date_parts[0][0] if date_parts and date_parts[0] else None
            if not year_matches(year, constraint):
                continue
            crossref_type = clean_text(row.get("type"))
            if media_type == "article" and crossref_type not in {"journal-article", "proceedings-article", "report", "posted-content"}:
                continue
            if media_type == "book" and crossref_type not in {"book", "monograph", "edited-book", "reference-book", "book-chapter"}:
                continue
            matches.append(row)
        if not matches:
            return lookup_result("Crossref", "no_match", notes="No exact Crossref title/year/type match.")
        if len(matches) > 1:
            return lookup_result(
                "Crossref", "ambiguous", notes="More than one exact Crossref DOI match.",
                candidates=[_candidate({
                    "id": row.get("DOI"), "title": (row.get("title") or [""])[0],
                    "year": ((row.get("issued") or {}).get("date-parts") or [[None]])[0][0],
                    "description": row.get("type"), "url": row.get("URL"),
                }) for row in matches[:10]],
            )
        row = matches[0]
        credits = []
        for author in row.get("author") or []:
            name = clean_text(" ".join(filter(None, [author.get("given"), author.get("family")]))) or clean_text(author.get("name"))
            orcid = clean_text(author.get("ORCID")).rstrip("/")
            orcid = orcid.split("/")[-1] if orcid else None
            credits.append(normalize_credit(
                name, ["Author"], f"ORCID:{orcid}" if orcid else None
            ))
        doi = clean_text(row.get("DOI"))
        date_parts = (row.get("issued") or row.get("published") or {}).get("date-parts") or []
        year = date_parts[0][0] if date_parts and date_parts[0] else None
        return lookup_result(
            "Crossref", "matched", source_url=f"https://doi.org/{doi}" if doi else clean_text(row.get("URL")),
            source_id=doi, matched_title=(row.get("title") or [""])[0], matched_year=year,
            credits=credits, external_ids=[f"DOI:{doi}"] if doi else [],
            notes="Authors included; ORCID identifiers used where available.",
        )

    async def lookup_wikidata(self, title: str, media_type: str, constraint: str) -> dict:
        search = await self.request(
            "GET", "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbsearchentities", "search": title, "language": "en",
                "format": "json", "limit": 30, "type": "item",
            },
        )
        candidates = []
        for row in search.get("search", []):
            labels = [row.get("label"), row.get("match")]
            if normalize_title(title) not in {normalize_title(item) for item in labels if item}:
                continue
            if not description_compatible(row.get("description"), media_type):
                continue
            candidates.append(row)
        if not candidates:
            return lookup_result("Wikidata", "no_match", notes="No exact Wikidata label/alias with compatible description.")
        candidates = candidates[:10]
        ids = [row["id"] for row in candidates if row.get("id")]
        entities = await self._wikidata_entities(ids, props="claims|labels|descriptions")
        matches = []
        for row in candidates:
            entity = entities.get(row.get("id"))
            if not entity:
                continue
            dates = []
            for prop in ("P577", "P580", "P585", "P1191"): 
                dates.extend(_time_value(value) for value in _claim_values(entity, prop))
            date_required = parse_year_constraint(constraint)["kind"] in {"exact", "range"}
            if date_required and not any(year_matches(date, constraint) for date in dates):
                continue
            matches.append((row, entity))
        if not matches:
            return lookup_result("Wikidata", "no_match", notes="No exact Wikidata match with a compatible date.")
        if len(matches) > 1:
            return lookup_result(
                "Wikidata", "ambiguous", notes="More than one exact Wikidata entity matches the title, description and date.",
                candidates=[_candidate({
                    "id": entity.get("id"), "title": (entity.get("labels") or {}).get("en", {}).get("value") or row.get("label"),
                    "year": next((candidate_year(_time_value(value)) for prop in ("P577", "P580", "P585", "P1191") for value in _claim_values(entity, prop) if candidate_year(_time_value(value))), None),
                    "description": row.get("description"), "url": f"https://www.wikidata.org/wiki/{entity.get('id')}",
                }) for row, entity in matches], 
            )
        row, entity = matches[0]
        qid = entity["id"]
        role_properties = {
            "P50": "Author", "P58": "Writer", "P57": "Director", "P161": "Cast member",
            "P175": "Performer", "P170": "Creator", "P86": "Composer",
            "P87": "Librettist", "P162": "Producer",
        }
        creator_ids = []
        credit_refs = []
        truncated = False
        for prop, role in role_properties.items():
            values = _claim_values(entity, prop)
            if prop == "P161" and len(values) > 10:
                values = values[:10]
                truncated = True
            for value in values:
                creator_qid = _entity_id(value)
                if creator_qid:
                    creator_ids.append(creator_qid)
                    credit_refs.append((creator_qid, role))
        creator_entities = await self._wikidata_entities(sorted(set(creator_ids)), props="labels|claims")
        credits = []
        missing_labels = []
        for creator_qid, role in credit_refs:
            creator = creator_entities.get(creator_qid) or {}
            name = (creator.get("labels") or {}).get("en", {}).get("value") or ""
            if not name:
                missing_labels.append(creator_qid)
                continue
            external_ids = [f"Wikidata:{creator_qid}"]
            for prop, prefix in (("P345", "IMDb"), ("P496", "ORCID"), ("P434", "MusicBrainz:artist"), ("P214", "VIAF")):
                for value in _claim_values(creator, prop):
                    external_ids.append(_external_id(prop, prefix, value))
            credits.append(normalize_credit(name, [role], external_ids[0]))
            credits[-1]["additional_external_ids"] = [item for item in external_ids[1:] if item]
        credits, deduped_truncated = dedupe_credits(credits)
        external_ids = [f"Wikidata:{qid}"]
        for prop, prefix in (("P345", "IMDb"), ("P356", "DOI"), ("P212", "ISBN"), ("P957", "ISBN"), ("P436", "MusicBrainz:release-group"), ("P648", "Open Library")):
            for value in _claim_values(entity, prop):
                external_ids.append(_external_id(prop, prefix, value))
        dates = [_time_value(value) for prop in ("P577", "P580", "P585", "P1191") for value in _claim_values(entity, prop)]
        matched_year = next((candidate_year(date) for date in dates if candidate_year(date)), None)
        label = (entity.get("labels") or {}).get("en", {}).get("value") or row.get("label")
        notes = "Wikidata creator claims included."
        if missing_labels:
            truncated = True
            notes += " Credits without English labels were left unresolved: " + ", ".join(missing_labels[:10]) + "."
        if truncated or deduped_truncated:
            notes += " Some credits were truncated or unresolved and require review."
        return lookup_result(
            "Wikidata", "matched", source_url=f"https://www.wikidata.org/wiki/{qid}",
            source_id=qid, matched_title=label, matched_year=matched_year,
            credits=credits, external_ids=[item for item in external_ids if item],
            notes=notes, partial=truncated or deduped_truncated,
        )

    async def _wikidata_entities(self, ids: list[str], props: str) -> dict:
        entities = {}
        for index in range(0, len(ids), 50):
            batch = ids[index : index + 50]
            if not batch:
                continue
            payload = await self.request(
                "GET", "https://www.wikidata.org/w/api.php",
                params={
                    "action": "wbgetentities", "ids": "|".join(batch), "props": props,
                    "languages": "en", "format": "json",
                },
            )
            entities.update(payload.get("entities") or {})
        return entities
