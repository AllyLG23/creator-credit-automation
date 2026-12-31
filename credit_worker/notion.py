import asyncio
import os
import time
from typing import Any

import httpx

from .config import DATA_SOURCES, DATABASE_BY_DATA_SOURCE, NOTION_VERSION, TITLE_PROPERTY
from .matching import chunk_text, clean_text


def normalize_id(value: Any) -> str:
    raw = str(value or "").replace("-", "").lower()
    if len(raw) != 32:
        return str(value or "")
    return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"


def rich_text(plain: str) -> list[dict]:
    return [
        {"type": "text", "text": {"content": part}}
        for part in chunk_text(str(plain or "").strip(), 1900)
    ]


def property_value(prop: dict | None) -> Any:
    if not prop:
        return None
    kind = prop.get("type")
    if kind == "title":
        return clean_text("".join(item.get("plain_text", "") for item in prop.get(kind, [])))
    if kind == "rich_text":
        return "".join(item.get("plain_text", "") for item in prop.get(kind, [])).strip()
    if kind in {"select", "status"}:
        value = prop.get(kind) or {}
        return value.get("name") or ""
    if kind == "multi_select":
        return [item.get("name", "") for item in prop.get(kind, [])]
    if kind == "relation":
        return [normalize_id(item.get("id")) for item in prop.get(kind, [])]
    if kind == "date":
        value = prop.get("date") or {}
        return {"start": value.get("start"), "end": value.get("end")}
    if kind in {"number", "checkbox", "url", "email", "phone_number"}:
        return prop.get(kind)
    if kind == "files":
        return [item.get("name", "") for item in prop.get("files", [])]
    return prop.get(kind)


def page_parent_id(page: dict) -> str:
    parent = page.get("parent") or {}
    return normalize_id(parent.get("data_source_id") or parent.get("database_id") or parent.get("page_id"))


def page_database(page: dict) -> str:
    return DATABASE_BY_DATA_SOURCE.get(page_parent_id(page), "Unknown")


def page_title(page: dict, database: str | None = None) -> str:
    database = database or page_database(page)
    properties = page.get("properties") or {}
    prop = properties.get(TITLE_PROPERTY.get(database, "Title"))
    value = property_value(prop)
    if value:
        return str(value)
    for name, candidate in properties.items():
        if candidate.get("type") == "title":
            return str(property_value(candidate) or "")
    return ""


def page_url(page_id: str) -> str:
    return f"https://app.notion.com/p/{normalize_id(page_id).replace('-', '')}"


def _property_filter(schema: dict, property_name: str, value: str) -> dict:
    prop_schema = (schema.get("properties") or {}).get(property_name) or {}
    kind = prop_schema.get("type")
    if kind == "title":
        return {"property": property_name, "title": {"equals": value}}
    if kind == "rich_text":
        return {"property": property_name, "rich_text": {"equals": value}}
    if kind in {"select", "status"}:
        return {"property": property_name, kind: {"equals": value}}
    return {"property": property_name, "rich_text": {"equals": value}}


class NotionError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"Notion HTTP {status}: {message[:500]}")
        self.status = status


class NotionClient:
    def __init__(self, token: str | None = None, min_interval: float = 0.12):
        self.token = token or os.environ.get("NOTION_TOKEN", "")
        if not self.token:
            raise RuntimeError("NOTION_TOKEN is not configured")
        self.min_interval = min_interval
        self._last_request = 0.0
        self._throttle_lock = asyncio.Lock()
        self._schemas: dict[str, dict] = {}
        self.client = httpx.AsyncClient(
            base_url="https://api.notion.com/v1",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
                "User-Agent": "creator-credit-automation/1.0",
            },
            timeout=30.0,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.client.aclose()

    async def _throttle(self):
        async with self._throttle_lock:
            wait = self.min_interval - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request = time.monotonic()

    async def request(self, method: str, path: str, **kwargs) -> dict:
        last_error = None
        for attempt in range(5):
            await self._throttle()
            try:
                response = await self.client.request(method, path, **kwargs)
            except (httpx.TimeoutException, httpx.NetworkError) as error:
                last_error = error
                await asyncio.sleep(0.5 * (2**attempt))
                continue
            if response.status_code == 429 or response.status_code >= 500:
                last_error = NotionError(response.status_code, response.text)
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else 0.5 * (2**attempt)
                except ValueError:
                    delay = 0.5 * (2**attempt)
                await asyncio.sleep(min(max(delay, 0.5), 30.0))
                continue
            if response.status_code >= 400:
                raise NotionError(response.status_code, response.text)
            if not response.content:
                return {}
            return response.json()
        raise RuntimeError(f"Notion request failed after retries: {last_error}")

    async def schema(self, database: str) -> dict:
        data_source_id = DATA_SOURCES[database]
        if data_source_id not in self._schemas:
            self._schemas[data_source_id] = await self.request(
                "GET", f"/data_sources/{data_source_id}"
            )
        return self._schemas[data_source_id]

    def property_payload(self, schema: dict, name: str, value: Any) -> dict:
        prop_schema = (schema.get("properties") or {}).get(name)
        if not prop_schema:
            raise RuntimeError(f"Unknown Notion property {name!r}")
        kind = prop_schema.get("type")
        if kind in {"title", "rich_text"}:
            return {kind: rich_text(str(value or ""))}
        if kind in {"select", "status"}:
            return {kind: {"name": str(value)} if value else None}
        if kind == "multi_select":
            return {"multi_select": [{"name": str(item)} for item in (value or [])]}
        if kind == "relation":
            ids = []
            for item in value or []:
                normalized = normalize_id(item)
                if normalized and normalized not in ids:
                    ids.append(normalized)
            return {"relation": [{"id": item} for item in ids]}
        if kind == "date":
            if isinstance(value, dict):
                date_value = {key: item for key, item in value.items() if item}
            else:
                date_value = {"start": value} if value else None
            return {"date": date_value}
        if kind in {"url", "email", "phone_number"}:
            return {kind: value or None}
        if kind in {"number", "checkbox"}:
            return {kind: value}
        raise RuntimeError(f"Unsupported Notion property type {kind!r} for {name!r}")

    def properties_payload(self, database: str, values: dict[str, Any], schema: dict | None = None) -> dict:
        schema = schema or self._schemas.get(DATA_SOURCES[database])
        if schema is None:
            raise RuntimeError("Schema must be loaded before building properties")
        return {
            name: self.property_payload(schema, name, value)
            for name, value in values.items()
        }

    async def query(
        self,
        database: str,
        page_size: int = 100,
        cursor: str | None = None,
        filter_value: dict | None = None,
    ) -> dict:
        payload: dict[str, Any] = {
            "page_size": min(max(page_size, 1), 100),
            "sorts": [{"timestamp": "created_time", "direction": "ascending"}],
        }
        if cursor:
            payload["start_cursor"] = cursor
        if filter_value:
            payload["filter"] = filter_value
        return await self.request(
            "POST", f"/data_sources/{DATA_SOURCES[database]}/query", json=payload
        )

    async def query_all(self, database: str, filter_value: dict | None = None) -> list[dict]:
        rows = []
        cursor = None
        while True:
            payload = await self.query(database, 100, cursor, filter_value)
            rows.extend(payload.get("results", []))
            if not payload.get("has_more"):
                return rows
            cursor = payload.get("next_cursor")
            if not cursor:
                return rows

    async def retrieve(self, page_id: str) -> dict:
        return await self.request("GET", f"/pages/{normalize_id(page_id)}")

    async def create_page(self, database: str, values: dict[str, Any]) -> dict:
        schema = await self.schema(database)
        return await self.request(
            "POST",
            "/pages",
            json={
                "parent": {"type": "data_source_id", "data_source_id": DATA_SOURCES[database]},
                "properties": self.properties_payload(database, values, schema),
            },
        )

    async def update_page(self, page_id: str, database: str, values: dict[str, Any]) -> dict:
        schema = await self.schema(database)
        return await self.request(
            "PATCH",
            f"/pages/{normalize_id(page_id)}",
            json={"properties": self.properties_payload(database, values, schema)},
        )

    async def find_by_property(self, database: str, property_name: str, value: str) -> list[dict]:
        schema = await self.schema(database)
        return await self.query_all(
            database, _property_filter(schema, property_name, value)
        )
