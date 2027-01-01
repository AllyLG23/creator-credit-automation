NOTION_VERSION = "2025-09-03"
EVENT_VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"

DATA_SOURCES = {
    "Works": "447edb02-c460-81a2-a7f4-000bf3c26774",
    "Creators": "447edb02-c460-81a3-99bd-000b08097003",
    "Watchlist": "445edb02-c460-8070-a681-000ba3af0cd3",
    "Events to attend": "445edb02-c460-807d-84a7-000b8f65727b",
    "Quotes": "445edb02-c460-8089-85a5-000b843edf1b",
    "Media & Events log": "442edb02-c460-80a6-8204-000ba8a06e4d",
    "Creator Credit Log": "447edb02-c460-8165-86fb-000b59321516",
}

TARGET_DATABASES = ("Works", "Watchlist", "Events to attend", "Quotes", "Media & Events log")
DATABASE_BY_DATA_SOURCE = {value: key for key, value in DATA_SOURCES.items()}

TITLE_PROPERTY = {
    "Works": "Title",
    "Watchlist": "Title",
    "Events to attend": "Event",
    "Quotes": "Quote",
    "Media & Events log": "Title",
    "Creators": "Name",
    "Creator Credit Log": "Entry",
}

WORK_RELATION_PROPERTY = {
    "Works": None,
    "Watchlist": "Work",
    "Events to attend": "Work",
    "Quotes": "Source work",
    "Media & Events log": "Work",
}

CREATOR_RELATION_PROPERTY = {
    "Works": "Creators",
    "Watchlist": "Creators",
    "Events to attend": "Creators",
    "Quotes": "Creator",
    "Media & Events log": "Creators",
}

TYPE_PROPERTY = {
    "Works": "Type",
    "Watchlist": "Media",
    "Events to attend": "Genre",
    "Media & Events log": "Activity type",
}

YEAR_PROPERTY = {
    "Works": "Year",
    "Watchlist": "Year",
}

DATE_PROPERTY = {
    "Events to attend": "Start date",
    "Media & Events log": "Date",
}

SPACE_URL = "https://app.notion.com/p/442edb02c460800aa989f0209c1b22a4"
