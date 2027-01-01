import json
from collections import Counter
from datetime import timedelta
from typing import Any, Literal

import mistralai.workflows as workflows
from pydantic import BaseModel, ConfigDict, Field

from .config import DATA_SOURCES, EVENT_VERSION_PATTERN, TARGET_DATABASES
from .notion import NotionClient, normalize_id, page_database
from .processor import CreditProcessor, backfill_event_id
from .sources import SourceClient
from .webpages import WebPageClient, webpage_input_from_notion_page


class BackfillBatchInput(BaseModel):
    database: str
    cursor: str | None = None
    limit: int = Field(default=10, ge=1, le=25)
    dry_run: bool = True
    event_version: str = Field(default="v1", pattern=EVENT_VERSION_PATTERN)


class SinglePageInput(BaseModel):
    page_id: str
    database: str
    event_id: str
    dry_run: bool = True


class SourceCheckInput(BaseModel):
    mode: Literal["read_only"] = "read_only"


class WebpageCheckInput(BaseModel):
    mode: Literal["read_only"] = "read_only"
    title: str
    media_type: str
    url: str
    year_constraint: str = ""
    event_date: str = ""
    venue: str = ""
    channel: str = ""


class NotionWebpageCheckInput(BaseModel):
    mode: Literal["read_only"] = "read_only"
    page_id: str
    database: str


class WebhookInput(BaseModel):
    model_config = ConfigDict(extra="allow")
    method: str = "POST"
    path: str = ""
    headers: dict[str, Any] = Field(default_factory=dict)
    query_params: dict[str, Any] = Field(default_factory=dict)
    body: Any = None
    raw_body: Any = None


def _counts(results: list[dict]) -> dict:
    counts = Counter(item.get("status", "Unknown") for item in results)
    return dict(sorted(counts.items()))


def _public_lookup(result: dict) -> dict:
    return {
        "source": result.get("source"),
        "status": result.get("status"),
        "confidence": result.get("confidence"),
        "source_url": result.get("source_url"),
        "source_id": result.get("source_id"),
        "matched_title": result.get("matched_title"),
        "matched_year": result.get("matched_year"),
        "credits": [
            {
                "name": credit.get("name"),
                "roles": credit.get("roles"),
                "external_id": credit.get("external_id"),
                "auto_link": credit.get("auto_link", True),
                "review_reason": credit.get("review_reason", ""),
            }
            for credit in result.get("credits", [])
        ],
        "external_ids": result.get("external_ids"),
        "notes": result.get("notes"),
        "partial": result.get("partial"),
        "candidates": result.get("candidates", [])[:10],
    }


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=20),
    retry_policy_max_attempts=2,
)
async def process_backfill_batch(input: BackfillBatchInput) -> dict:
    if input.database not in TARGET_DATABASES:
        raise ValueError(f"Unsupported backfill database: {input.database}")
    async with NotionClient() as notion, SourceClient() as sources, WebPageClient() as webpages:
        processor = CreditProcessor(notion, sources, dry_run=input.dry_run, webpages=webpages)
        payload = await notion.query(input.database, input.limit, input.cursor)
        results = []
        for page in payload.get("results", []):
            page_id = normalize_id(page.get("id"))
            event_id = backfill_event_id(page_id, input.event_version)
            results.append(await processor.process_page(page_id, input.database, event_id))
        return {
            "database": input.database,
            "dry_run": input.dry_run,
            "event_version": input.event_version,
            "processed": len(results),
            "counts": _counts(results),
            "has_more": bool(payload.get("has_more")),
            "next_cursor": payload.get("next_cursor"),
            "results": results,
        }


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=10),
    retry_policy_max_attempts=2,
)
async def process_single_page(input: SinglePageInput) -> dict:
    if input.database not in TARGET_DATABASES:
        raise ValueError(f"Unsupported database: {input.database}")
    async with NotionClient() as notion, SourceClient() as sources, WebPageClient() as webpages:
        processor = CreditProcessor(notion, sources, dry_run=input.dry_run, webpages=webpages)
        return await processor.process_page(
            input.page_id, input.database, input.event_id
        )


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=8),
    retry_policy_max_attempts=1,
)
async def check_online_sources(input: SourceCheckInput) -> dict:
    checks = {}
    async with NotionClient() as notion, SourceClient() as sources:
        notion_schema = {}
        for database, data_source_id in DATA_SOURCES.items():
            try:
                schema = await notion.schema(database)
                sample = await notion.query(database, 1)
                notion_schema[database] = {
                    "ok": True,
                    "data_source_id": data_source_id,
                    "properties": {
                        name: (value or {}).get("type")
                        for name, value in (schema.get("properties") or {}).items()
                    },
                    "sample_returned": len(sample.get("results", [])),
                }
            except Exception as error:
                notion_schema[database] = {"ok": False, "error": str(error)[:500]}

        calls = {
            "TMDB movie": (sources.lookup_tmdb, ("Alien", "movie", "1979"), "Ridley Scott"),
            "TMDB TV": (sources.lookup_tmdb, ("Doctor Who", "tv", "2005"), "Jodie Whittaker"),
            "TMDB TV created_by": (sources.lookup_tmdb, ("Sherlock", "tv", "2010"), "Steven Moffat"),
            "Open Library": (sources.lookup_open_library, ("Educated", "2018"), "Tara Westover"),
            "MusicBrainz": (sources.lookup_musicbrainz, ("OK Computer", "1997", "Album"), "Radiohead"),
            "Wikidata": (sources.lookup_wikidata, ("Alien", "movie", "1979"), "Ridley Scott"),
            "Crossref": (sources.lookup_crossref, ("Deep Residual Learning for Image Recognition", "2016", "article"), "Kaiming He"),
        }
        for name, (function, args, expected_text) in calls.items():
            try:
                result = await function(*args)
                public = _public_lookup(result)
                haystack = json.dumps(public, ensure_ascii=False).lower()
                public["expected_credit_found"] = expected_text.lower() in haystack
                public["ok"] = result.get("status") == "matched" and public["expected_credit_found"]
                checks[name] = public
            except Exception as error:
                checks[name] = {"ok": False, "error": str(error)[:800]}

    return {
        "ok": all(item.get("ok") for item in notion_schema.values()) and all(item.get("ok") for item in checks.values()),
        "mode": "read_only",
        "notion": notion_schema,
        "sources": checks,
    }


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=8),
    retry_policy_max_attempts=1,
)
async def check_webpage_credits(input: WebpageCheckInput) -> dict:
    """Fetch one explicit allowlisted page; never reads or writes Notion."""
    async with WebPageClient() as client:
        result = await client.lookup(
            input.title,
            input.media_type,
            input.url,
            year_constraint=input.year_constraint,
            event_date=input.event_date,
            venue=input.venue,
            channel=input.channel,
        )
    return {
        "ok": result.get("status") != "error",
        "matched": result.get("status") == "matched",
        "mode": "read_only",
        "dry_run": True,
        "notion_writes": 0,
        "input": input.model_dump(),
        "lookup": _public_lookup(result),
    }


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=8),
    retry_policy_max_attempts=1,
)
async def check_notion_webpage_credits(input: NotionWebpageCheckInput) -> dict:
    """Read one Notion page and its explicit source page; never write Notion."""
    if input.database not in TARGET_DATABASES:
        raise ValueError(f"Unsupported database: {input.database}")
    async with NotionClient() as notion:
        page = await notion.retrieve(input.page_id)
        actual_database = page_database(page)
        if actual_database != input.database:
            return {
                "ok": False,
                "matched": False,
                "mode": "read_only",
                "dry_run": True,
                "notion_writes": 0,
                "error": f"Page is in {actual_database}, not {input.database}.",
            }
        constraints = webpage_input_from_notion_page(page, input.database)
    if not constraints["url"]:
        return {
            "ok": False,
            "matched": False,
            "mode": "read_only",
            "dry_run": True,
            "notion_writes": 0,
            "page_id": normalize_id(input.page_id),
            "database": input.database,
            "constraints": constraints,
            "error": "Source URL is blank. Add an explicit allowlisted webpage URL before checking.",
        }
    async with WebPageClient() as client:
        result = await client.lookup(
            constraints["title"],
            constraints["media_type"],
            constraints["url"],
            year_constraint=constraints["year_constraint"],
            event_date=constraints["event_date"],
            venue=constraints["venue"],
            channel=constraints["channel"],
        )
    return {
        "ok": result.get("status") != "error",
        "matched": result.get("status") == "matched",
        "mode": "read_only",
        "dry_run": True,
        "notion_writes": 0,
        "page_id": normalize_id(input.page_id),
        "database": input.database,
        "constraints": constraints,
        "lookup": _public_lookup(result),
    }


def _body_dict(input: WebhookInput) -> dict:
    body = input.body
    if isinstance(body, dict):
        return body
    if isinstance(body, str) and body:
        return json.loads(body)
    raw = input.raw_body
    if isinstance(raw, str) and raw:
        return json.loads(raw)
    if isinstance(raw, dict):
        return raw
    return {}


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=10),
    retry_policy_max_attempts=2,
)
async def handle_notion_webhook(input: WebhookInput) -> dict:
    body = _body_dict(input)
    if body.get("verification_token"):
        # Mistral's native Notion webhook service stores this token and validates
        # subsequent signatures before an event reaches this workflow.
        return {"ok": True, "ignored": True, "reason": "Notion URL verification is handled by the Mistral webhook service."}

    event_type = body.get("type")
    if event_type != "page.created":
        return {"ok": True, "ignored": True, "reason": f"Unsupported event type: {event_type}"}
    entity = body.get("entity") or body.get("data") or {}
    page_id = normalize_id(entity.get("id") or body.get("page_id"))
    if not page_id:
        return {"ok": False, "ignored": True, "error": "No page ID in webhook event."}

    async with NotionClient() as notion, SourceClient() as sources, WebPageClient() as webpages:
        page = await notion.retrieve(page_id)
        database = page_database(page)
        if database not in TARGET_DATABASES:
            return {"ok": True, "ignored": True, "reason": f"Page parent is not a target database: {database}"}
        event_id = str(body.get("id") or f"notion:{event_type}:{page_id}:{body.get('timestamp') or ''}")
        processor = CreditProcessor(notion, sources, dry_run=False, webpages=webpages)
        result = await processor.process_page(page_id, database, event_id)
        return {"ok": True, "ignored": False, "event_type": event_type, "result": result}
