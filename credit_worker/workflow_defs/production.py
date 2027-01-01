from collections import Counter
from typing import Any

import mistralai.workflows as workflows
from pydantic import BaseModel, Field

from ..config import EVENT_VERSION_PATTERN, TARGET_DATABASES

# Activity modules perform all network and Notion I/O outside the deterministic
# workflow sandbox. Only their function calls are made from workflow code.
with workflows.workflow.unsafe.imports_passed_through():
    from ..activities import (
        BackfillBatchInput,
        NotionWebpageCheckInput,
        SinglePageInput,
        SourceCheckInput,
        WebhookInput,
        WebpageCheckInput,
        check_notion_webpage_credits,
        check_online_sources,
        check_webpage_credits,
        handle_notion_webhook,
        process_backfill_batch,
        process_single_page,
    )


class BackfillInput(BaseModel):
    databases: list[str] = Field(default_factory=lambda: list(TARGET_DATABASES))
    batch_size: int = Field(default=10, ge=1, le=25)
    max_batches_per_database: int = Field(default=100, ge=1, le=500)
    dry_run: bool = True
    event_version: str = Field(default="v1", pattern=EVENT_VERSION_PATTERN)
    cursors: dict[str, str | None] = Field(default_factory=dict)


class SinglePageWorkflowInput(BaseModel):
    page_id: str
    database: str
    event_id: str = "manual:v1"
    dry_run: bool = True


@workflows.workflow.define(name="creator-credit-source-check")
class CreatorCreditSourceCheck:
    @workflows.workflow.entrypoint
    async def run(self, input: SourceCheckInput) -> dict:
        return await check_online_sources(input)


@workflows.workflow.define(name="creator-credit-webpage-check")
class CreatorCreditWebpageCheck:
    @workflows.workflow.entrypoint
    async def run(self, input: WebpageCheckInput) -> dict:
        return await check_webpage_credits(input)


@workflows.workflow.define(name="creator-credit-notion-webpage-check")
class CreatorCreditNotionWebpageCheck:
    @workflows.workflow.entrypoint
    async def run(self, input: NotionWebpageCheckInput) -> dict:
        return await check_notion_webpage_credits(input)


@workflows.workflow.define(name="creator-credit-process-page")
class CreatorCreditProcessPage:
    @workflows.workflow.entrypoint
    async def run(self, input: SinglePageWorkflowInput) -> dict:
        if input.database not in TARGET_DATABASES:
            raise ValueError(f"Unsupported database: {input.database}")
        return await process_single_page(SinglePageInput(**input.model_dump()))


@workflows.workflow.define(name="creator-credit-backfill")
class CreatorCreditBackfill:
    @workflows.workflow.entrypoint
    async def run(self, input: BackfillInput) -> dict:
        unsupported = set(input.databases) - set(TARGET_DATABASES)
        if unsupported:
            raise ValueError(f"Unsupported databases: {sorted(unsupported)}")
        summary = {}
        total_counts = Counter()
        total_processed = 0
        for database in input.databases:
            cursor = input.cursors.get(database)
            counts = Counter()
            processed = 0
            batches = 0
            has_more = True
            results = []
            while has_more and batches < input.max_batches_per_database:
                batch = await process_backfill_batch(BackfillBatchInput(
                    database=database,
                    cursor=cursor,
                    limit=input.batch_size,
                    dry_run=input.dry_run,
                    event_version=input.event_version,
                ))
                batches += 1
                processed += batch["processed"]
                counts.update(batch["counts"])
                total_counts.update(batch["counts"])
                total_processed += batch["processed"]
                cursor = batch.get("next_cursor")
                has_more = bool(batch.get("has_more"))
                if input.dry_run:
                    results.extend(batch.get("results", []))
                if batch["processed"] == 0 and has_more and not cursor:
                    raise RuntimeError(f"Pagination stalled for {database}")
            summary[database] = {
                "processed": processed,
                "batches": batches,
                "counts": dict(sorted(counts.items())),
                "done": not has_more,
                "next_cursor": cursor,
                "results": results,
            }
        return {
            "dry_run": input.dry_run,
            "event_version": input.event_version,
            "processed": total_processed,
            "counts": dict(sorted(total_counts.items())),
            "databases": summary,
        }


@workflows.workflow.define(name="creator-credit-notion-webhook")
class CreatorCreditNotionWebhook:
    @workflows.workflow.entrypoint
    async def run(self, input: WebhookInput) -> dict:
        return await handle_notion_webhook(input)
