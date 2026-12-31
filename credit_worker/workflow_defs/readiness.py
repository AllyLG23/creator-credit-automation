import os
from datetime import timedelta
from typing import Literal

import mistralai.workflows as workflows
from pydantic import BaseModel

# httpx has import-time side effects that Temporal's workflow sandbox restricts.
# Only the import is passed through; all network I/O remains inside the activity.
with workflows.workflow.unsafe.imports_passed_through():
    import httpx

NOTION_VERSION = "2025-09-03"
DATA_SOURCES = {
    "Works": "447edb02-c460-81a2-a7f4-000bf3c26774",
    "Creators": "447edb02-c460-81a3-99bd-000b08097003",
    "Watchlist": "445edb02-c460-8070-a681-000ba3af0cd3",
    "Events to attend": "445edb02-c460-807d-84a7-000b8f65727b",
    "Quotes": "445edb02-c460-8089-85a5-000b843edf1b",
    "Media & Events log": "442edb02-c460-80a6-8204-000ba8a06e4d",
    "Creator Credit Log": "447edb02-c460-8165-86fb-000b59321516",
}


class ReadinessInput(BaseModel):
    mode: Literal["read_only"] = "read_only"


def _short_error(response: httpx.Response) -> str:
    return response.text.replace("\n", " ")[:500]


@workflows.activity(
    start_to_close_timeout=timedelta(seconds=60),
    retry_policy_max_attempts=2,
)
async def check_readiness(input: ReadinessInput) -> dict:
    notion_token = os.environ.get("NOTION_TOKEN", "")
    tmdb_key = os.environ.get("TMDB_API_KEY", "")
    if not notion_token or not tmdb_key:
        return {
            "ok": False,
            "step": "secret_presence",
            "notion_token_present": bool(notion_token),
            "tmdb_api_key_present": bool(tmdb_key),
        }

    notion_headers = {
        "Authorization": f"Bearer {notion_token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    notion_results = {}
    async with httpx.AsyncClient(timeout=20.0) as client:
        for name, data_source_id in DATA_SOURCES.items():
            response = await client.post(
                f"https://api.notion.com/v1/data_sources/{data_source_id}/query",
                headers=notion_headers,
                json={"page_size": 1},
            )
            item = {
                "status_code": response.status_code,
                "ok": response.status_code == 200,
            }
            if response.status_code == 200:
                payload = response.json()
                rows = payload.get("results", [])
                item.update(
                    {
                        "rows_returned": len(rows),
                        "has_more": payload.get("has_more"),
                        "first_page_id": rows[0].get("id") if rows else None,
                        "first_page_property_names": sorted(
                            rows[0].get("properties", {}).keys()
                        )
                        if rows
                        else [],
                    }
                )
            else:
                item["error"] = _short_error(response)
            notion_results[name] = item

        if tmdb_key.startswith("eyJ"):
            tmdb_headers = {"Authorization": f"Bearer {tmdb_key}"}
            tmdb_params = {"query": "Alien", "year": 1979, "include_adult": "false"}
        else:
            tmdb_headers = {}
            tmdb_params = {
                "api_key": tmdb_key,
                "query": "Alien",
                "year": 1979,
                "include_adult": "false",
            }
        tmdb_response = await client.get(
            "https://api.themoviedb.org/3/search/movie",
            headers=tmdb_headers,
            params=tmdb_params,
        )

    tmdb_result = {
        "status_code": tmdb_response.status_code,
        "ok": tmdb_response.status_code == 200,
    }
    if tmdb_response.status_code == 200:
        payload = tmdb_response.json()
        tmdb_result["matches"] = [
            {
                "id": row.get("id"),
                "title": row.get("title"),
                "release_date": row.get("release_date"),
            }
            for row in payload.get("results", [])[:3]
        ]
    else:
        tmdb_result["error"] = _short_error(tmdb_response)

    return {
        "ok": all(item["ok"] for item in notion_results.values())
        and tmdb_result["ok"],
        "notion_api_version": NOTION_VERSION,
        "notion": notion_results,
        "tmdb": tmdb_result,
    }


@workflows.workflow.define(name="creator-credit-readiness")
class CreatorCreditReadiness:
    @workflows.workflow.entrypoint
    async def run(self, input: ReadinessInput) -> dict:
        return await check_readiness(input)
