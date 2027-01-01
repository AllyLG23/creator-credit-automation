from datetime import datetime, timezone
import re
from typing import Any

from .config import (
    CREATOR_RELATION_PROPERTY,
    DATA_SOURCES,
    DATE_PROPERTY,
    EVENT_VERSION_PATTERN,
    TITLE_PROPERTY,
    TYPE_PROPERTY,
    WORK_RELATION_PROPERTY,
    YEAR_PROPERTY,
)
from .matching import (
    clean_text,
    creator_resolution_decision,
    infer_type_from_notes,
    merge_external_ids,
    merge_roles,
    normalize_media_type,
    normalize_title,
    split_external_ids,
)
from .notion import NotionClient, normalize_id, page_database, page_title, page_url, property_value
from .sources import SourceClient, lookup_result
from .webpages import WebPageClient, webpage_input_from_notion_page

GENERIC_PERSONAL_MEDIA_TYPES = {"", "activity", "new experience"}

NON_CREATIVE_WORDS = {
    "admin",
    "appointment",
    "breakfast",
    "chore",
    "chores",
    "coffee",
    "dinner",
    "drink",
    "drinks",
    "exercise",
    "family",
    "grocery",
    "groceries",
    "home",
    "housework",
    "lunch",
    "meal",
    "meals",
    "personal",
    "shopping",
    "social",
    "sport",
    "sports",
    "travel",
    "trip",
    "walking",
}


def backfill_event_id(page_id: str, event_version: str = "v1") -> str:
    """Build a stable, versioned idempotency key for one backfilled page."""
    if not re.fullmatch(EVENT_VERSION_PATTERN, event_version):
        raise ValueError("event_version must be 1-64 letters, digits, dots, underscores, or hyphens")
    return f"backfill:{event_version}:{normalize_id(page_id)}"


def text_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, dict):
        return clean_text(value.get("start") or value.get("end"))
    if isinstance(value, list):
        return ", ".join(clean_text(item) for item in value if clean_text(item))
    return clean_text(value)


def external_id_set(value: Any) -> set[str]:
    return set(split_external_ids(value))


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class CreditProcessor:
    def __init__(
        self,
        notion: NotionClient,
        sources: SourceClient,
        dry_run: bool = False,
        webpages: WebPageClient | None = None,
    ):
        self.notion = notion
        self.sources = sources
        self.dry_run = dry_run
        self.webpages = webpages
        self._creators: list[dict] | None = None

    async def creators(self, refresh: bool = False) -> list[dict]:
        if self._creators is None or refresh:
            rows = await self.notion.query_all("Creators")
            self._creators = [self._creator_summary(row) for row in rows]
        return self._creators

    def _creator_summary(self, page: dict) -> dict:
        properties = page.get("properties") or {}
        return {
            "id": normalize_id(page.get("id")),
            "name": page_title(page, "Creators"),
            "external_ids": "\n".join(split_external_ids(property_value(properties.get("External IDs")))), 
            "roles": text_value(property_value(properties.get("Role(s)"))),
            "raw": page,
        }

    async def creator_by_id(self, page_id: str) -> dict:
        creators = await self.creators()
        normalized = normalize_id(page_id)
        for creator in creators:
            if creator["id"] == normalized:
                return creator
        page = await self.notion.retrieve(page_id)
        summary = self._creator_summary(page)
        creators.append(summary)
        return summary

    async def process_page(
        self,
        page_id: str,
        database: str,
        event_id: str,
        seen: set[str] | None = None,
    ) -> dict:
        seen = seen if seen is not None else set()
        page_key = normalize_id(page_id)
        if page_key in seen:
            return self._result(page_id, database, "", "Review", notes="Circular Work relation detected.")
        seen.add(page_key)
        try:
            existing_logs = await self.notion.find_by_property("Creator Credit Log", "Event ID", event_id)
            completed = []
            for row in existing_logs:
                properties = row.get("properties") or {}
                status = text_value(property_value(properties.get("Status")))
                notes = text_value(property_value(properties.get("Notes"))).lower()
                temporary_review = status == "Review" and any(marker in notes for marker in (
                    "was unavailable", "fallback failed", "processing failed", "source request failed", "online lookup failed",
                ))
                if status != "Failed" and not temporary_review:
                    completed.append((row, status))
            if completed:
                row, status = completed[0]
                status = status or "Review"
                return self._result(
                    page_id, database, page_title(row, "Creator Credit Log"), status,
                    notes="Event already processed; no duplicate writes.", duplicate=True,
                )

            page = await self.notion.retrieve(page_id)
            actual_database = page_database(page)
            if actual_database != database:
                return self._result(page_id, actual_database, page_title(page), "Skipped", notes="Page is not in the expected target database.")
            title = page_title(page, database)
            if not title:
                return await self._finish(page, database, "Skipped", "None", notes="No title is available for a credit lookup.", event_id=event_id)

            source_url = text_value(property_value((page.get("properties") or {}).get("Source URL")))
            if database != "Works":
                work_ids = property_value((page.get("properties") or {}).get(WORK_RELATION_PROPERTY[database])) or []
                if len(work_ids) > 1:
                    return await self._finish(page, database, "Review", "Notion", notes="Multiple Works are linked; choose one intended Work before inheriting credits.", event_id=event_id)
                # A production-specific URL is stronger evidence than general Work inheritance.
                if len(work_ids) == 1 and not source_url:
                    return await self._inherit_work(page, database, work_ids[0], event_id, seen)
                if database == "Quotes" and not work_ids:
                    return await self._finish(page, database, "Skipped", "None", notes="Quote has no linked Source work; diary and real-world sources remain text.", event_id=event_id)

            return await self._lookup_and_apply(page, database, event_id)
        except Exception as error:
            try:
                page = await self.notion.retrieve(page_id)
            except Exception:
                page = {"id": page_id, "properties": {}}
            return await self._finish(
                page, database, "Failed", "None", notes=f"Processing failed: {error}"[:1800],
                event_id=event_id, confidence="Low",
            )

    async def _inherit_work(self, page: dict, database: str, work_id: str, event_id: str, seen: set[str]) -> dict:
        work = await self.notion.retrieve(work_id)
        work_properties = work.get("properties") or {}
        work_status = text_value(property_value(work_properties.get("Credit status")))
        if not work_status or work_status == "Pending":
            work_result = await self.process_page(work_id, "Works", f"{event_id}:work:{normalize_id(work_id)}", seen)
            work_status = work_result["status"]
            creator_ids = work_result.get("creator_ids") or []
            creator_names = work_result.get("creator_names") or []
            work = await self.notion.retrieve(work_id) if not self.dry_run else work
        else:
            creator_ids = property_value(work_properties.get("Creators")) or []
            creator_names = [(await self.creator_by_id(item))["name"] for item in creator_ids]
        work_title = page_title(work, "Works")
        existing_ids = property_value((page.get("properties") or {}).get(CREATOR_RELATION_PROPERTY[database])) or []
        merged_ids = list(dict.fromkeys([normalize_id(item) for item in existing_ids + creator_ids if item]))
        notes = f"Inherited from Work: {work_title}. Work credit status: {work_status}."
        if work_status == "Review":
            notes += " Some Work credits remain unresolved; inherited links are partial."
        if not self.dry_run and merged_ids != [normalize_id(item) for item in existing_ids]:
            await self.notion.update_page(page["id"], database, {CREATOR_RELATION_PROPERTY[database]: merged_ids})
        result = self._result(
            page["id"], database, page_title(page, database), work_status,
            source="Notion", source_url=page_url(work_id), source_id=normalize_id(work_id),
            matched_title=work_title, creator_ids=merged_ids, creator_names=creator_names,
            notes=notes, confidence="High" if work_status == "Linked" else "Low",
        )
        return await self._log_result(result, event_id)

    async def _lookup_and_apply(self, page: dict, database: str, event_id: str) -> dict:
        properties = page.get("properties") or {}
        title = page_title(page, database)
        source_url = text_value(property_value(properties.get("Source URL")))
        type_text = text_value(property_value(properties.get(TYPE_PROPERTY.get(database, "")))) if database in TYPE_PROPERTY else ""
        media_type = normalize_media_type(type_text) if type_text else "unknown"
        normalized_type = normalize_title(type_text)
        if not source_url and database == "Media & Events log" and normalized_type in GENERIC_PERSONAL_MEDIA_TYPES:
            return await self._finish(
                page, database, "Skipped", "None",
                notes=(
                    "No linked Work and the generic Activity/New experience type does not establish a creative work. "
                    "Online creator lookup skipped; add a Work relation or a specific creative type to enable it."
                ),
                event_id=event_id,
            )
        if not source_url and media_type == "unknown" and database in {"Media & Events log", "Events to attend"}:
            words = set(normalized_type.split())
            if words & NON_CREATIVE_WORDS:
                return await self._finish(page, database, "Skipped", "None", notes=f"Non-creative activity type: {type_text}.", event_id=event_id)
        if source_url:
            if self.webpages is None:
                return await self._finish(
                    page, database, "Review", "Webpage",
                    notes="Source URL is present but the webpage client is not configured.", event_id=event_id,
                )
            constraints = webpage_input_from_notion_page(page, database)
            lookup = await self.webpages.lookup(
                constraints["title"], constraints["media_type"], constraints["url"],
                year_constraint=constraints["year_constraint"],
                event_date=constraints["event_date"],
                venue=constraints["venue"],
                channel=constraints["channel"],
            )
            effective_media_type = normalize_media_type(constraints["media_type"])
        else:
            year_constraint = ""
            if database in YEAR_PROPERTY:
                year_constraint = text_value(property_value(properties.get(YEAR_PROPERTY[database])))
            notes = text_value(property_value(properties.get("Notes"))) if database == "Works" else ""
            effective_media_type = media_type if media_type != "unknown" else infer_type_from_notes(notes)
            lookup = await self.sources.lookup(title, media_type, year_constraint, notes, type_text)
        if lookup["status"] == "error":
            return await self._finish(page, database, "Failed", lookup["source"], notes=lookup["notes"], event_id=event_id, confidence="Low")
        if lookup["status"] in {"no_match", "ambiguous"}:
            note = lookup["notes"] or "No unique exact online match."
            if lookup.get("candidates"):
                note += " Candidates: " + " | ".join(
                    f"{item.get('title', '')} ({item.get('year') or 'year unknown'}; {item.get('description') or item.get('id')})"
                    for item in lookup["candidates"][:5]
                )
            return await self._finish(page, database, "Review", lookup["source"], notes=note[:1800], event_id=event_id, confidence="Low")
        if effective_media_type in {"unknown", "ambiguous"}:
            return await self._finish(
                page, database, "Review", lookup["source"],
                notes=(
                    f"Online match '{lookup.get('matched_title') or title}' requires a compatible media type "
                    f"before creator credits can be linked. Source: {lookup.get('source_url') or lookup['source']}"
                )[:1800],
                event_id=event_id, confidence="Low",
            )
        return await self._apply_matched(page, database, lookup, event_id)

    async def _apply_matched(self, page: dict, database: str, lookup: dict, event_id: str) -> dict:
        properties = page.get("properties") or {}
        relation_name = CREATOR_RELATION_PROPERTY[database]
        existing_ids = [normalize_id(item) for item in (property_value(properties.get(relation_name)) or [])]
        target_ids = set(existing_ids)
        creators = await self.creators()
        creators_by_id = {creator["id"]: creator for creator in creators}
        resolved_ids = list(existing_ids)
        initial_ids = set(existing_ids)
        resolved_names = []
        for creator_id in existing_ids:
            creator = creators_by_id.get(creator_id)
            if creator:
                roles = creator.get("roles") or "Creator"
                resolved_names.append(f"{creator.get('name')} ({roles})")
        unresolved = []
        planned_creates = []
        creator_updates = []

        for credit in lookup.get("credits") or []:
            if credit.get("auto_link") is False:
                unresolved.append(f"{credit.get('name')}: {credit.get('review_reason') or 'Creator role or identity needs review'}")
                continue
            credit_ids = [item for item in [credit.get("external_id")] + list(credit.get("additional_external_ids") or []) if item]
            external_matches = [
                creator for creator in creators
                if credit_ids and external_id_set(creator.get("external_ids")) & set(credit_ids)
            ]
            name_matches = [
                creator for creator in creators
                if normalize_title(creator.get("name")) == normalize_title(credit.get("name"))
            ]
            decision = creator_resolution_decision(external_matches, name_matches, target_ids, credit)
            action = decision["action"]
            if action == "review":
                unresolved.append(f"{credit.get('name')}: {decision.get('reason', 'Identity needs review')}")
                continue
            if action == "create":
                planned_creates.append(credit.get("name"))
                if self.dry_run:
                    creator_id = f"dry-run:{normalize_title(credit.get('name'))}"
                    summary = {
                        "id": creator_id, "name": credit.get("name"),
                        "external_ids": "\n".join(credit_ids), "roles": " / ".join(credit.get("roles") or []), "raw": {},
                    }
                    creators.append(summary)
                else:
                    created = await self.notion.create_page("Creators", {
                        "Name": credit.get("name"),
                        "Role(s)": " / ".join(credit.get("roles") or ["Creator"]),
                        "External IDs": "\n".join(credit_ids),
                    })
                    summary = self._creator_summary(created)
                    creators.append(summary)
                    creator_id = summary["id"]
            else:
                summary = decision["creator"]
                creator_id = summary["id"]
                merged_ids = merge_external_ids(summary.get("external_ids"), credit_ids)
                merged_roles = merge_roles(summary.get("roles"), credit.get("roles") or [])
                if merged_ids != summary.get("external_ids") or merged_roles != summary.get("roles"):
                    creator_updates.append((summary, merged_ids, merged_roles))
                    summary["external_ids"] = merged_ids
                    summary["roles"] = merged_roles
            if creator_id not in resolved_ids:
                resolved_ids.append(creator_id)
            target_ids.add(creator_id)
            if creator_id not in initial_ids:
                display = f"{credit.get('name')} ({' / '.join(credit.get('roles') or ['Creator'])})"
                if display not in resolved_names:
                    resolved_names.append(display)

        if not self.dry_run:
            for summary, merged_ids, merged_roles in creator_updates:
                await self.notion.update_page(summary["id"], "Creators", {
                    "External IDs": merged_ids,
                    "Role(s)": merged_roles,
                })

        status = "Linked"
        notes = lookup.get("notes") or "Exact online match."
        if unresolved or lookup.get("partial") or not lookup.get("credits"):
            status = "Review"
        if unresolved:
            notes += " Unresolved: " + " | ".join(unresolved)
        if lookup.get("partial"):
            notes += " The source result was truncated or only partially resolved."
        if not lookup.get("credits"):
            notes += " The matched source returned no usable creator credits."
        if planned_creates and self.dry_run:
            notes += " Dry run planned new Creators: " + ", ".join(planned_creates) + "."
        if self.dry_run:
            notes = "DRY RUN: no Notion writes performed. " + notes

        if not self.dry_run:
            target_values = {relation_name: resolved_ids}
            if database == "Works":
                target_values.update({
                    "External IDs": merge_external_ids(property_value(properties.get("External IDs")), lookup.get("external_ids") or []),
                    "Credit status": status,
                    "Credit checked": utc_now(),
                })
            await self.notion.update_page(page["id"], database, target_values)
        elif database == "Works":
            notes += f" Planned Work status: {status}."

        result = self._result(
            page["id"], database, page_title(page, database), status,
            source=lookup["source"], source_url=lookup.get("source_url"),
            source_id=lookup.get("source_id"), matched_title=lookup.get("matched_title"),
            creator_ids=resolved_ids, creator_names=resolved_names,
            notes=notes[:1800], confidence="High" if status == "Linked" else "Low",
            cache_key=f"{lookup['source']}:{lookup.get('source_id')}",
        )
        return await self._log_result(result, event_id)

    async def _finish(
        self,
        page: dict,
        database: str,
        status: str,
        source: str,
        *,
        notes: str,
        event_id: str,
        confidence: str = "Low",
    ) -> dict:
        if not self.dry_run and database == "Works":
            properties = page.get("properties") or {}
            await self.notion.update_page(page["id"], "Works", {
                "Credit status": status,
                "Credit checked": utc_now(),
            })
        if self.dry_run:
            notes = "DRY RUN: no Notion writes performed. " + notes
        result = self._result(
            page.get("id"), database, page_title(page, database), status,
            source=source, notes=notes, confidence=confidence,
        )
        return await self._log_result(result, event_id)

    def _result(self, page_id: Any, database: str, title: str, status: str, **kwargs) -> dict:
        result = {
            "page_id": normalize_id(page_id),
            "database": database,
            "title": title,
            "status": status,
            "source": kwargs.get("source") or "None",
            "source_url": kwargs.get("source_url") or "",
            "source_id": kwargs.get("source_id") or "",
            "matched_title": kwargs.get("matched_title") or "",
            "creator_ids": kwargs.get("creator_ids") or [],
            "creator_names": kwargs.get("creator_names") or [],
            "confidence": kwargs.get("confidence") or ("High" if status == "Linked" else "Low"),
            "cache_key": kwargs.get("cache_key") or "",
            "notes": kwargs.get("notes") or "",
            "duplicate": kwargs.get("duplicate") or False,
            "dry_run": self.dry_run,
        }
        return result

    async def _log_result(self, result: dict, event_id: str) -> dict:
        if not self.dry_run:
            schema = await self.notion.schema("Creator Credit Log")
            prop_types = {
                name: (value or {}).get("type")
                for name, value in (schema.get("properties") or {}).items()
            }
            target_page_value: Any = page_url(result["page_id"])
            if prop_types.get("Target page") == "relation":
                target_page_value = [result["page_id"]]
            values = {
                "Entry": result["title"],
                "Target page": target_page_value,
                "Target page ID": result["page_id"],
                "Database": result["database"],
                "Status": result["status"],
                "Confidence": result["confidence"],
                "Source": result["source"],
                "Source URL": result["source_url"],
                "Source ID": result["source_id"],
                "Matched title": result["matched_title"],
                "Creators": "\n".join(result["creator_names"]),
                "Cache key": result["cache_key"],
                "Event ID": event_id,
                "Notes": result["notes"],
                "Checked at": utc_now(),
            }
            values = {name: value for name, value in values.items() if name in prop_types}
            log = await self.notion.create_page("Creator Credit Log", values)
            result["log_id"] = normalize_id(log.get("id"))
        return result
