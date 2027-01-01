import html
import re
import unicodedata
from typing import Any

TYPE_DESCRIPTORS = {
    "film",
    "movie",
    "documentary",
    "tv",
    "tv show",
    "television",
    "series",
    "book",
    "novel",
    "novella",
    "play",
    "musical",
    "album",
    "game",
    "exhibition",
    "poem",
    "radio play",
}

MOVIE_WORDS = {"film", "movie", "documentary", "cinema", "animated film"}
TV_WORDS = {"tv", "tv show", "television", "series", "tv series", "miniseries", "mini series"}
BOOK_WORDS = {
    "book",
    "novel",
    "novella",
    "memoir",
    "biography",
    "non-fiction",
    "nonfiction",
    "poem",
    "poetry",
    "epic poem",
    "comic",
    "graphic novel",
    "written work",
}
MUSIC_WORDS = {
    "music",
    "album",
    "song",
    "single",
    "ep",
    "soundtrack",
    "artist",
    "band",
    "musician",
    "concert",
    "music event",
}
PLAY_WORDS = {
    "play",
    "theatre",
    "theater",
    "stage",
    "musical",
    "opera",
    "radio play",
    "radio drama",
    "audio drama",
    "stage show",
}
ARTICLE_WORDS = {"article", "essay", "paper", "journal article", "scholarly article"}
GAME_WORDS = {"game", "video game", "videogame", "board game"}
EXHIBITION_WORDS = {"exhibition", "art", "gallery", "installation"}
OTHER_WORDS = {"talk", "lecture", "podcast", "performance", "live show"}

DESCRIPTION_KEYWORDS = {
    "movie": MOVIE_WORDS,
    "tv": TV_WORDS,
    "book": BOOK_WORDS,
    "music": MUSIC_WORDS,
    "play": PLAY_WORDS,
    "article": ARTICLE_WORDS,
    "game": GAME_WORDS,
    "exhibition": EXHIBITION_WORDS,
    "other": OTHER_WORDS,
}

ROLE_CATEGORY = {
    "actor": "actor",
    "actress": "actor",
    "cast": "actor",
    "writer": "writer",
    "screenplay": "writer",
    "author": "author",
    "playwright": "writer",
    "poet": "author",
    "director": "director",
    "artist": "artist",
    "performer": "performer",
    "composer": "composer",
    "creator": "creator",
    "producer": "producer",
}


def clean_text(value: Any) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = (
        text.replace("\\|", "|")
        .replace("\\*", "*")
        .replace("\\_", "_")
        .replace("\\$", "$")
        .replace("\\[", "[")
        .replace("\\]", "]")
    )
    return " ".join(text.split()).strip()


def normalize_title(value: Any) -> str:
    text = clean_text(value)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def clean_lookup_title(value: Any) -> tuple[str, str | None]:
    """Remove only explicit trailing type/year descriptors; return title and embedded year."""
    text = clean_text(value)
    embedded_year = None
    pattern = re.compile(r"\s*\(([^()]+)\)\s*$")
    while True:
        match = pattern.search(text)
        if not match:
            break
        descriptor = clean_text(match.group(1)).strip()
        normalized = normalize_title(descriptor)
        year_match = re.search(r"(?<!\d)(18\d{2}|19\d{2}|20\d{2})(?!\d)", descriptor)
        if year_match and re.fullmatch(r"[\d\s\-–—c.\/]+", descriptor, flags=re.I):
            embedded_year = embedded_year or year_match.group(1)
            text = text[: match.start()].strip()
            continue
        if normalized in TYPE_DESCRIPTORS:
            text = text[: match.start()].strip()
            continue
        break
    return text, embedded_year


def parse_year_constraint(value: Any) -> dict[str, Any]:
    text = clean_text(value)
    if not text:
        return {"kind": "none"}
    exact = re.search(r"(?<!\d)(18\d{2}|19\d{2}|20\d{2})(?!\d)", text)
    if not exact:
        return {"kind": "unparsed", "raw": text}
    year = int(exact.group(1))
    decade = re.search(r"(?<!\d)(18\d0|19\d0|20\d0)\s*s\b", text, flags=re.I)
    if decade:
        start = int(decade.group(1))
        return {"kind": "range", "start": start, "end": start + 9, "raw": text}
    years = [int(item) for item in re.findall(r"(?<!\d)(?:18\d{2}|19\d{2}|20\d{2})(?!\d)", text)]
    if len(years) >= 2 and re.search(r"[-–—/]", text):
        return {"kind": "range", "start": min(years[:2]), "end": max(years[:2]), "raw": text}
    return {"kind": "exact", "year": year, "raw": text}


def candidate_year(value: Any) -> int | None:
    match = re.search(r"(?<!\d)(18\d{2}|19\d{2}|20\d{2})(?!\d)", clean_text(value))
    return int(match.group(1)) if match else None


def year_matches(candidate: Any, constraint_value: Any) -> bool:
    constraint = parse_year_constraint(constraint_value)
    if constraint["kind"] in {"none", "unparsed"}:
        return True
    year = candidate_year(candidate)
    if year is None:
        return False
    if constraint["kind"] == "exact":
        return year == constraint["year"]
    return constraint["start"] <= year <= constraint["end"]


def _words(value: Any) -> set[str]:
    normalized = normalize_title(value)
    return set(normalized.split()) if normalized else set()


def normalize_media_type(*values: Any) -> str:
    """Return one source category, unknown, or ambiguous when adaptations are mixed."""
    categories = set()
    for value in values:
        for part in re.split(r"[,;/|]+", clean_text(value)):
            normalized = normalize_title(part)
            if not normalized:
                continue
            words = set(normalized.split())
            phrase = normalized
            if phrase in MOVIE_WORDS or words & {"film", "movie", "documentary"}:
                categories.add("movie")
            elif phrase in TV_WORDS or words & {"tv", "television", "series", "miniseries"}:
                categories.add("tv")
            elif phrase in BOOK_WORDS or words & {"book", "novel", "novella", "memoir", "biography", "poem", "poetry"}:
                categories.add("book")
            elif phrase in MUSIC_WORDS or words & {"music", "album", "song", "single", "soundtrack", "artist", "band", "musician", "concert"}:
                categories.add("music")
            elif phrase in PLAY_WORDS or words & {"play", "theatre", "theater", "musical", "opera", "drama"}:
                categories.add("play")
            elif phrase in ARTICLE_WORDS or words & {"article", "essay", "paper"}:
                categories.add("article")
            elif phrase in GAME_WORDS or words & {"game", "videogame"}:
                categories.add("game")
            elif phrase in EXHIBITION_WORDS or words & {"exhibition", "gallery", "installation"}:
                categories.add("exhibition")
            elif phrase in OTHER_WORDS or words & {"talk", "lecture", "podcast"}:
                categories.add("other")
    if len(categories) > 1:
        return "ambiguous"
    return next(iter(categories)) if categories else "unknown"


def infer_type_from_notes(notes: Any) -> str:
    """Use only explicit parenthetical type aliases, not free-form note keywords."""
    text = clean_text(notes)
    descriptors = re.findall(r"\(([^()]+)\)", text)
    return normalize_media_type(*descriptors) if descriptors else "unknown"


def creator_hints(notes: Any) -> list[str]:
    """Extract only explicit creator hints from curated 'Also appears as' aliases."""
    text = clean_text(notes)
    if not text or "also appears as:" not in text.lower():
        return []
    alias_text = re.split(r"also appears as:", text, flags=re.I, maxsplit=1)[1]
    hints = []
    for alias in re.split(r"[|;]", alias_text):
        alias = clean_text(alias)
        parenthetical = re.search(r"\(([^()]+)\)\s*$", alias)
        if parenthetical:
            candidate = clean_text(parenthetical.group(1))
            if normalize_media_type(candidate) == "unknown" and not candidate_year(candidate):
                hints.append(candidate)
            continue
        if " - " in alias:
            candidate = clean_text(alias.rsplit(" - ", 1)[1])
            if candidate and normalize_media_type(candidate) == "unknown" and not candidate_year(candidate):
                hints.append(candidate)
    return list(dict.fromkeys(hint for hint in hints if hint))


def description_compatible(description: Any, media_type: str) -> bool:
    if media_type in {"unknown", "ambiguous", ""}:
        return True
    text = normalize_title(description)
    if not text:
        return False
    keywords = DESCRIPTION_KEYWORDS.get(media_type, set())
    normalized_keywords = {normalize_title(keyword) for keyword in keywords}
    return any(keyword and keyword in text for keyword in normalized_keywords)


def split_external_ids(value: Any) -> list[str]:
    text = re.sub(r"<br\s*/?>", "\n", str(value or ""), flags=re.I)
    text = text.replace("\\:", ":")
    values = []
    for item in re.split(r"[\n,]+", text):
        cleaned = clean_text(item).replace("\\:", ":")
        if cleaned:
            values.append(cleaned)
    return values


def merge_external_ids(existing: Any, new_ids: list[str]) -> str:
    merged = []
    for value in split_external_ids(existing) + new_ids:
        cleaned = clean_text(value).replace("\\:", ":")
        if cleaned and cleaned not in merged:
            merged.append(cleaned)
    return "\n".join(merged)


def merge_roles(existing: Any, new_roles: list[str]) -> str:
    values = re.split(r"[/;,]+", str(existing or ""))
    merged = []
    for value in values + new_roles:
        cleaned = clean_text(value)
        if cleaned and cleaned.lower() not in {item.lower() for item in merged}:
            merged.append(cleaned)
    return " / ".join(merged)


def normalize_credit(name: Any, roles: list[str] | None = None, external_id: str | None = None) -> dict:
    cleaned_name = clean_text(name)
    cleaned_roles = []
    for role in roles or ["Creator"]:
        cleaned = clean_text(role)
        if cleaned and cleaned.lower() not in {item.lower() for item in cleaned_roles}:
            cleaned_roles.append(cleaned)
    return {
        "name": cleaned_name,
        "roles": cleaned_roles or ["Creator"],
        "external_id": clean_text(external_id) or None,
        "additional_external_ids": [],
        "auto_link": True,
        "review_reason": "",
    }


def dedupe_credits(credits: list[dict], limit: int = 30) -> tuple[list[dict], bool]:
    merged: dict[str, dict] = {}
    order = []
    for credit in credits:
        normalized = normalize_credit(
            credit.get("name"), credit.get("roles"), credit.get("external_id")
        )
        normalized["additional_external_ids"] = [
            clean_text(item) for item in (credit.get("additional_external_ids") or []) if clean_text(item)
        ]
        normalized["auto_link"] = credit.get("auto_link", True) is not False
        normalized["review_reason"] = clean_text(credit.get("review_reason"))
        if not normalized["name"]:
            continue
        key = normalized["external_id"] or f"name:{normalize_title(normalized['name'])}"
        if key not in merged:
            merged[key] = normalized
            order.append(key)
        else:
            merged[key]["roles"] = merge_roles(
                " / ".join(merged[key]["roles"]), normalized["roles"]
            ).split(" / ")
            merged[key]["additional_external_ids"] = merge_external_ids(
                "\n".join(merged[key].get("additional_external_ids") or []),
                normalized.get("additional_external_ids") or [],
            ).split("\n") if merged[key].get("additional_external_ids") or normalized.get("additional_external_ids") else []
            merged[key]["auto_link"] = merged[key].get("auto_link", True) and normalized.get("auto_link", True)
            if normalized.get("review_reason"):
                merged[key]["review_reason"] = normalized["review_reason"]
    truncated = len(order) > limit
    return [merged[key] for key in order[:limit]], truncated


def creator_resolution_decision(
    external_id_matches: list[dict],
    name_matches: list[dict],
    target_creator_ids: set[str],
    credit: dict,
) -> dict:
    """Conservative identity resolution; same-name alone never auto-links a new target."""
    if len(external_id_matches) > 1:
        return {"action": "review", "reason": "Multiple existing Creators match this external identity."}
    if external_id_matches:
        return {"action": "use", "creator": external_id_matches[0]}
    if len(name_matches) > 1:
        return {"action": "review", "reason": "Multiple existing Creators share this name."}
    if name_matches:
        creator = name_matches[0]
        creator_id = str(creator.get("id", "")).lower()
        has_external_ids = bool(clean_text(creator.get("external_ids")))
        already_linked = creator_id in {item.lower() for item in target_creator_ids}
        if not has_external_ids and already_linked:
            return {"action": "use_and_stamp", "creator": creator}
        if has_external_ids and already_linked:
            reason = "The already linked Creator has external IDs, but this credit has no matching external ID; identity and role merging need review."
        elif has_external_ids:
            reason = "An existing Creator with external IDs has this name but is not already linked to this target; identity needs review."
        else:
            reason = "An existing Creator has this name but is not already linked to this target; identity needs review."
        return {"action": "review", "reason": reason}
    return {"action": "create"}


def chunk_text(value: Any, size: int = 1800) -> list[str]:
    text = str(value or "")
    if not text:
        return []
    return [text[index : index + size] for index in range(0, len(text), size)]
