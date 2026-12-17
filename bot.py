from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup
from googlenewsdecoder import gnewsdecoder
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parent
SOURCES_FILE = ROOT / "config" / "sources.json"
PEOPLE_FILE = ROOT / "config" / "bayern_people.json"
COMPETITIONS_FILE = ROOT / "config" / "match_competitions.json"
CHANNEL_FILE = ROOT / "config" / "channel.json"
STATE_FILE = ROOT / "data" / "bayern_state.json"

USER_AGENT = "BAYERN-MIA-SAN-MIA/4.0 (+https://github.com/Lolokhoev/Dunen-football-bot)"
TRANSLATE_URL = "https://api.mymemory.translated.net/get"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/{method}"
API_FOOTBALL_URL = "https://v3.football.api-sports.io"

DEFAULT_MAX_AGE_HOURS = 8
DEFAULT_MAX_NEWS_POSTS = 5
DEFAULT_MAX_NEWS_POSTS_PER_DAY = 20
DEFAULT_MAX_MATCH_POSTS = 1
DEFAULT_MAX_TRANSLATION_CHARS_PER_DAY = 4500
MAX_ITEMS_PER_FEED = 60
MAX_STATE_ITEMS = 2500
MAX_TELEGRAM_CHARS = 3800
MAX_SOURCE_BODY_CHARS = 750
MAX_TRANSLATION_CHUNK_BYTES = 440
TIMEZONE_NAME = "Europe/Berlin"
FINAL_STATUSES = {"FT", "AET", "PEN"}
BAYERN_TEAM_ID = 157

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("bayern-mia-san-mia")

HTTP = requests.Session()
RETRY = Retry(
    total=1,
    connect=1,
    read=0,
    status=1,
    backoff_factor=0.25,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset({"GET"}),
)
HTTP.mount("https://", HTTPAdapter(max_retries=RETRY))
HTTP.mount("http://", HTTPAdapter(max_retries=RETRY))


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        return " ".join(self.parts)


def load_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except (OSError, json.JSONDecodeError):
        return default


def plain_text(value: Any) -> str:
    if not value:
        return ""
    parser = TextExtractor()
    try:
        parser.feed(str(value))
        text = parser.text()
    except Exception:
        text = str(value)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def html_to_paragraphs(value: str) -> list[str]:
    soup = BeautifulSoup(value or "", "html.parser")
    for node in soup.select("script, style, nav, footer, aside, header, form, button, noscript"):
        node.decompose()
    paragraphs: list[str] = []
    for node in soup.select("p, h2, h3, li, blockquote"):
        text = plain_text(node.get_text(" ", strip=True))
        if text and (not paragraphs or text != paragraphs[-1]):
            paragraphs.append(text)
    if not paragraphs:
        fallback = plain_text(soup.get_text(" ", strip=True))
        if fallback:
            paragraphs = [fallback]
    return paragraphs


def clean_feed_summary(value: Any) -> tuple[str, bool]:
    raw = plain_text(value)
    if not raw:
        return "", True
    markers = (
        "read more", "continue reading", "read the full story",
        "читать дальше", "читайте далее", "подробнее", "далее", "full story",
    )
    incomplete = any(marker in raw.lower() for marker in markers)
    cleaned = re.sub(
        r"\s*(?:read more|continue reading|read the full story|читать дальше|читайте далее|подробнее|далее)\s*[»›→>]*\s*$",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    if cleaned.endswith(("…", "...")):
        incomplete = True
    return cleaned, incomplete


def looks_russian(text: str) -> bool:
    letters = [char for char in text if char.isalpha()]
    if len(letters) < 12:
        return False
    cyrillic = sum("\u0400" <= char <= "\u04ff" for char in letters)
    return cyrillic / len(letters) >= 0.30


def source_language_code(language: str) -> str | None:
    mapping = {"de": "de", "en": "en", "ru": "ru"}
    return mapping.get(str(language).lower())


def split_text_by_bytes(value: str, max_bytes: int = MAX_TRANSLATION_CHUNK_BYTES) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", value) if part.strip()]
    chunks: list[str] = []

    for paragraph in paragraphs:
        words = paragraph.split()
        current = ""
        for word in words:
            candidate = word if not current else current + " " + word
            if len(candidate.encode("utf-8")) <= max_bytes:
                current = candidate
                continue
            if current:
                chunks.append(current)
                current = ""
            # Split exceptionally long tokens without breaking UTF-8 characters.
            if len(word.encode("utf-8")) > max_bytes:
                piece = ""
                for char in word:
                    if len((piece + char).encode("utf-8")) > max_bytes:
                        chunks.append(piece)
                        piece = char
                    else:
                        piece += char
                current = piece
            else:
                current = word
        if current:
            chunks.append(current)

    return chunks


def translate_text_to_russian(
    value: str,
    language: str,
    state: dict[str, Any],
    contact_email: str = "",
) -> str | None:
    text_value = value.strip()
    if not text_value:
        return ""
    if looks_russian(text_value) or language == "ru":
        return text_value

    lang_code = source_language_code(language)
    if not lang_code:
        log.warning("Неизвестный язык материала: %s", language)
        return None

    today = datetime.now(timezone.utc).date().isoformat()
    if state.get("translation_date") != today:
        state["translation_date"] = today
        state["translation_chars"] = 0

    limit = max(
        500,
        int(os.getenv("MAX_TRANSLATION_CHARS_PER_DAY", DEFAULT_MAX_TRANSLATION_CHARS_PER_DAY)),
    )
    chunks = split_text_by_bytes(text_value)
    translated_chunks: list[str] = []

    for chunk in chunks:
        cost = len(chunk.encode("utf-8"))
        used = int(state.get("translation_chars", 0))
        if used + cost > limit:
            log.warning(
                "Достигнут внутренний лимит перевода MyMemory (%d/%d символов); материал пропущен.",
                used,
                limit,
            )
            return None

        params = {"q": chunk, "langpair": f"{lang_code}|ru", "mt": "1"}
        if contact_email:
            params["de"] = contact_email

        try:
            response = HTTP.get(
                TRANSLATE_URL,
                params=params,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=(8, 18),
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError, TypeError) as exc:
            log.warning("MyMemory временно недоступен: %s", exc)
            return None

        if int(payload.get("responseStatus", 0)) != 200:
            log.warning("MyMemory отказал в переводе: %s", payload.get("responseDetails"))
            return None

        translated = html.unescape(
            str(payload.get("responseData", {}).get("translatedText", ""))
        ).strip()
        if not translated:
            return None
        translated_chunks.append(plain_text(translated))
        state["translation_chars"] = used + cost
        time.sleep(0.35)

    result = "\n\n".join(chunk for chunk in translated_chunks if chunk).strip()
    if not result or not looks_russian(result):
        log.warning("Перевод MyMemory не прошёл проверку русского текста.")
        return None
    return result


def translate_story(
    item: dict[str, Any],
    body: str,
    state: dict[str, Any],
) -> tuple[str, str] | None:
    language = str(item.get("language", "en")).lower()
    if language == "ru":
        return plain_text(item["title"]), body.strip()

    email = os.getenv("MYMEMORY_CONTACT_EMAIL", "").strip()
    title_ru = translate_text_to_russian(plain_text(item["title"]), language, state, email)
    if not title_ru:
        return None
    body_ru = translate_text_to_russian(body, language, state, email)
    if not body_ru:
        return None
    return title_ru, body_ru


def canonical_url(value: str) -> str:
    if not value:
        return ""
    parts = urlsplit(value.strip())
    query = [
        (key, val)
        for key, val in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
        and key.lower() not in {"fbclid", "gclid", "ocid", "ref"}
    ]
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower() or "https", host, path, urlencode(query), ""))


def normalized_text(value: str) -> str:
    text = plain_text(value).lower().translate(str.maketrans({"ä": "a", "ö": "o", "ü": "u", "ß": "ss"}))
    return re.sub(r"[^a-zа-яё0-9]+", " ", text).strip()


def normal_host(value: str) -> str:
    return (urlsplit(value).hostname or "").lower().removeprefix("www.")


def host_allowed(host: str, allowed: list[str]) -> bool:
    host = host.lower().removeprefix("www.")
    return any(host == domain or host.endswith("." + domain) for domain in allowed)


def valid_image_url(value: str, base_url: str = "", allowed_domains: list[str] | None = None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    candidate = urljoin(base_url, raw)
    parts = urlsplit(candidate)
    if parts.scheme.lower() not in {"https", "http"} or not parts.hostname:
        return ""
    if parts.username or parts.password:
        return ""
    host = parts.hostname.lower().removeprefix("www.")
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        return ""
    if allowed_domains and not host_allowed(host, allowed_domains):
        return ""
    if parts.scheme.lower() == "http":
        candidate = urlunsplit(("https", parts.netloc, parts.path, parts.query, ""))
    else:
        candidate = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    return candidate


def extract_feed_image(
    entry: Any,
    base_url: str,
    allowed_domains: list[str],
    image_allowed_domains: list[str] | None = None,
) -> str:
    image_domains = image_allowed_domains or allowed_domains
    candidates: list[str] = []

    for key in ("media_content", "media_thumbnail", "enclosures"):
        value = entry.get(key, []) or []
        if isinstance(value, dict):
            value = [value]
        for row in value:
            if not isinstance(row, dict):
                continue
            media_type = str(row.get("type", "")).lower()
            media_url = row.get("url") or row.get("href")
            if media_url and (not media_type or media_type.startswith("image/")):
                candidates.append(str(media_url))

    for link in entry.get("links", []) or []:
        if not isinstance(link, dict):
            continue
        rel = str(link.get("rel", "")).lower()
        media_type = str(link.get("type", "")).lower()
        if rel == "enclosure" and media_type.startswith("image/") and link.get("href"):
            candidates.append(str(link["href"]))

    for content_key in ("summary", "description", "content"):
        raw_values = entry.get(content_key, "") or ""
        if isinstance(raw_values, dict):
            raw_values = [raw_values]
        elif not isinstance(raw_values, (list, tuple)):
            raw_values = [raw_values]

        for raw in raw_values:
            if isinstance(raw, dict):
                markup = raw.get("value") or raw.get("content") or raw.get("summary") or ""
            else:
                markup = raw
            if not markup:
                continue
            soup = BeautifulSoup(str(markup), "html.parser")
            for image in soup.find_all("img"):
                source = (
                    image.get("src")
                    or image.get("data-src")
                    or image.get("data-original")
                    or image.get("data-lazy-src")
                    or image.get("data-original-src")
                )
                if source:
                    candidates.append(str(source))
                srcset = str(image.get("srcset") or "").strip()
                if srcset:
                    first_candidate = srcset.split(",")[0].strip().split(" ")[0]
                    if first_candidate:
                        candidates.append(first_candidate)

    for candidate in candidates:
        resolved = valid_image_url(candidate, base_url, image_domains)
        if resolved:
            return resolved
    return ""


def get_bayern_people() -> dict[str, Any]:
    return load_json(PEOPLE_FILE, {"club_terms": ["FC Bayern","Bayern München"], "people": [], "exclude_terms": []})


def matches_any_term(text: str, terms: list[str]) -> bool:
    lower = plain_text(text).lower()
    for term in sorted((str(x) for x in terms if x), key=len, reverse=True):
        pattern = r"(?<![a-zа-яё0-9])" + re.escape(term.lower()) + r"(?![a-zа-яё0-9])"
        if re.search(pattern, lower, flags=re.IGNORECASE):
            return True
    return False


def is_bayern_relevant(text: str, people: dict[str, Any] | None = None) -> bool:
    profile = people or get_bayern_people()
    combined = plain_text(text)
    return (
        matches_any_term(combined, profile.get("club_terms", []))
        or matches_any_term(combined, profile.get("people", []))
    )


NON_FOOTBALL_PATTERNS = [
    r"\bviagogo\b",
    r"\bticket(?:s|ing)?\b.{0,90}\b(?:resale|reselling|trading|scalping|court|lawsuit|legal dispute|ruling)\b",
    r"\b(?:resale|reselling|trading|scalping|court|lawsuit|legal dispute|ruling)\b.{0,90}\bticket(?:s|ing)?\b",
    r"\b(?:police|polizei|polizeieinsatz|sek(?:-einsatz)?|special forces|fire brigade|feuerwehr)\b",
    r"\b(?:arson|set (?:himself|herself|themselves) on fire|threatens? to set .* on fire|threatens? to burn)\b",
    r"\b(?:unknown man|unidentified man|masked man|unbekannter|vermummter)\b",
    r"\b(?:criminal case|crime scene|criminal investigation|security incident|police operation)\b",
    r"\b(?:anzünden|brandstiftung|sich anzünden|feuer legen)\b",
]


def is_out_of_scope(text: str, people: dict[str, Any] | None = None) -> bool:
    profile = people or get_bayern_people()
    candidate = plain_text(text)
    if matches_any_term(candidate, profile.get("exclude_terms", [])):
        return True
    lower = candidate.lower()
    return any(re.search(pattern, lower, flags=re.IGNORECASE) for pattern in NON_FOOTBALL_PATTERNS)


def is_bayern_item(item: dict[str, Any], people: dict[str, Any] | None = None) -> bool:
    profile = people or get_bayern_people()
    if is_out_of_scope(item.get("title", "") + " " + item.get("summary", ""), profile):
        return False
    if item.get("source_type") == "club_official":
        return is_bayern_relevant(item.get("title", "") + " " + item.get("summary", ""), profile)
    if item.get("source_type") == "club_media" and item.get("bayern_dedicated"):
        return is_bayern_relevant(item.get("title", "") + " " + item.get("summary", ""), profile)
    # For transfer reporters and general transfer outlets, the Bayern connection
    # must appear in the headline or in a named first-team player.
    return is_bayern_relevant(item.get("title", ""), profile)


def extract_known_people(text: str, people: dict[str, Any] | None = None) -> set[str]:
    profile = people or get_bayern_people()
    lower = plain_text(text).lower()
    matches: set[str] = set()
    for person in profile.get("people", []):
        name = str(person).lower()
        if len(name) < 5:
            continue
        if re.search(r"(?<![a-zа-яё])" + re.escape(name) + r"(?![a-zа-яё])", lower):
            matches.add(normalized_text(name))
    return matches


EVENT_STOPWORDS = {
    "the","a","an","and","or","to","for","of","in","on","at","by","with","from","after",
    "before","as","is","are","was","were","be","been","being","has","have","had","will",
    "would","could","should","may","might","can","this","that","these","those","new","news",
    "says","said","told","report","reports","reportedly","sources","source","according",
    "club","team","player","football","soccer","transfer","transfers","window","deal","bid",
    "move","interest","interested","talks","wants","want","looking","target","signing","sign",
    "signs","signed","million","euros","euro","pounds","pound","bayern","munich","muenchen",
    "münchen","fc","fcb","и","в","во","на","к","ко","с","со","по","из","от","для","до",
    "за","при","над","под","о","об","обо","а","но","или","что","как","это","этот","эта",
    "эти","его","её","их","они","он","она","мы","клуб","команда","игрок","футболист",
    "футбол","новости","сообщает","сообщил","сообщили","пишет","пишут","трансфер",
    "переход","переговоры","сделка","может","хочет","готов","готовы","интерес",
    "предложение","предложил","предлагает","подписал","подписать","купить","продать",
    "аренда","миллионов","млн","евро","бавария",
}


def event_tokens(title: str) -> set[str]:
    tokens = set(re.findall(r"[a-zа-яё0-9]{3,}", normalized_text(title)))
    return {token for token in tokens if token not in EVENT_STOPWORDS}


DENIAL_MARKERS = (
    "опроверг","опроверга","ложь","вымысел","не продаёт","не продает",
    "не будет продавать","не выставлен на продажу","нет переговоров",
    "отрицает","отверг","denies","deny","denied","refutes","refuted",
    "false report","no talks","not interested","not negotiating","not for sale",
    "will not sell","will not be sold","dismissed the report","rejected the offer",
)
CONFIRMATION_MARKERS = (
    "официально","подтвердил","подтвержден","подтверждает","подтвердила",
    "officially","confirmed","completes move","completed move","signed a contract",
    "agreement reached","announced the signing","club statement",
)


def is_material_update(title: str) -> bool:
    text = plain_text(title).lower()
    return any(marker in text for marker in DENIAL_MARKERS + CONFIRMATION_MARKERS)


def same_event(
    title: str,
    old_title: str,
    category: str,
    people: dict[str, Any] | None = None,
) -> bool:
    if normalized_text(title) == normalized_text(old_title):
        return True

    left_people = extract_known_people(title, people)
    right_people = extract_known_people(old_title, people)
    left_tokens = event_tokens(title)
    right_tokens = event_tokens(old_title)
    overlap = len(left_tokens & right_tokens)

    if category == "Трансферы":
        shared_people = left_people & right_people
        if shared_people and overlap >= 1:
            return True
        similarity = SequenceMatcher(
            None, normalized_text(title), normalized_text(old_title)
        ).ratio()
        return similarity >= 0.92

    if overlap >= 3:
        containment = overlap / max(1, min(len(left_tokens), len(right_tokens)))
        jaccard = overlap / max(1, len(left_tokens | right_tokens))
        return containment >= 0.55 and jaccard >= 0.35

    return SequenceMatcher(
        None, normalized_text(title), normalized_text(old_title)
    ).ratio() >= 0.92


def is_duplicate_item(
    item: dict[str, Any],
    state: dict[str, Any],
    people: dict[str, Any] | None = None,
) -> bool:
    url = item.get("url", "")
    title = plain_text(item.get("title", ""))
    source_title = plain_text(item.get("source_title") or item.get("original_title") or title)
    candidate_titles = list(dict.fromkeys(value for value in (title, source_title) if value))
    if url and url in state.get("seen_urls", []):
        return True

    is_update = any(is_material_update(value) for value in candidate_titles)
    category = item.get("category", "Главное")
    official_transfer_update = item.get("source_type") == "club_official" and category == "Трансферы"

    for old_title in state.get("seen_titles", []):
        old_value = plain_text(old_title)
        if not old_value:
            continue
        if any(
            SequenceMatcher(None, normalized_text(candidate), normalized_text(old_value)).ratio() >= 0.95
            for candidate in candidate_titles
        ):
            if not is_update and not official_transfer_update:
                return True

    current_summary = plain_text(item.get("summary", ""))
    for record in state.get("seen_events", []):
        if not isinstance(record, dict):
            continue
        old_titles = list(dict.fromkeys(
            plain_text(value)
            for value in (
                record.get("title", ""),
                record.get("source_title", ""),
                record.get("original_title", ""),
            )
            if value
        ))
        old_category = str(record.get("category", category))
        event_category = "Трансферы" if "Трансферы" in {category, old_category} else category

        matched = any(
            same_event(candidate, old_title, event_category, people)
            for candidate in candidate_titles
            for old_title in old_titles
        )
        if not matched and current_summary:
            old_summary = plain_text(record.get("summary", ""))
            matched = (
                len(current_summary) >= 120
                and len(old_summary) >= 120
                and SequenceMatcher(
                    None,
                    normalized_text(current_summary),
                    normalized_text(old_summary),
                ).ratio() >= 0.90
            )
        if not matched:
            continue
        if is_update:
            continue
        if official_transfer_update and record.get("source_type") != "club_official":
            continue
        return True
    return False


def entry_datetime(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(key)
        if parsed:
            try:
                return datetime(*parsed[:6], tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
    return None


def source_domain_from_entry(entry: Any, link: str) -> str:
    source_data = entry.get("source", {}) or {}
    source_url = source_data.get("href") or source_data.get("url") or ""
    if source_url:
        return normal_host(str(source_url))
    return normal_host(link)


def source_display_name(source: dict[str, Any], domain: str) -> str:
    labels = source.get("domain_labels", {})
    if domain in labels:
        return str(labels[domain])
    for parent_domain, label in sorted(labels.items(), key=lambda row: len(row[0]), reverse=True):
        if host_allowed(domain, [parent_domain]):
            return str(label)
    return str(source.get("name", domain))


def resolve_google_news_url(value: str, title: str = "") -> str:
    if normal_host(value) != "news.google.com":
        return value
    try:
        decoded = gnewsdecoder(value, timeout=4.5)
    except Exception as exc:
        log.info("Не удалось декодировать Google News ссылку «%s»: %s", title, exc)
        return ""
    if not decoded or not decoded.get("success"):
        log.info("Google News не вернул исходную ссылку для «%s».", title)
        return ""
    return str(decoded.get("decoded_url", "")).strip()


def extract_telegram_message_image(node: Any, source: dict[str, Any]) -> str:
    allowed = list(source.get("image_allowed_domains", []))
    candidates: list[str] = []
    for image in node.select("img"):
        image_url = image.get("src") or image.get("data-src")
        if image_url:
            candidates.append(str(image_url))
    for selector in (
        ".tgme_widget_message_photo_wrap",
        ".tgme_widget_message_video_thumb",
        ".tgme_widget_message_document_thumb",
    ):
        for media in node.select(selector):
            style = str(media.get("style", ""))
            matches = re.findall(
                r"url\((?:['\"])?(https?://[^'\")]+)(?:['\"])?\)",
                style,
                flags=re.IGNORECASE,
            )
            candidates.extend(matches)
            for attr in ("data-src", "src"):
                if media.get(attr):
                    candidates.append(str(media.get(attr)))
    for candidate in candidates:
        resolved = valid_image_url(candidate, "https://t.me/", allowed)
        if resolved:
            return resolved
    return ""


def parse_telegram_channel_html(content: bytes, source: dict[str, Any]) -> list[dict[str, Any]]:
    soup = BeautifulSoup(content, "html.parser")
    rows: list[dict[str, Any]] = []
    keywords = [str(x).lower() for x in source.get("include_keywords", [])]
    people = get_bayern_people()

    for node in soup.select(".tgme_widget_message_wrap"):
        text_node = node.select_one(".tgme_widget_message_text")
        date_link = node.select_one("a.tgme_widget_message_date")
        time_node = date_link.select_one("time") if date_link else None
        if not text_node or not date_link or not time_node:
            continue

        published_raw = str(time_node.get("datetime", "")).strip()
        try:
            published = datetime.fromisoformat(
                published_raw.replace("Z", "+00:00")
            ).astimezone(timezone.utc)
        except (ValueError, TypeError):
            continue

        message = "\n".join(
            plain_text(part) for part in text_node.stripped_strings if plain_text(part)
        )
        message = re.sub(r"https?://\S+", "", message)
        message = re.sub(r"\n{3,}", "\n\n", message).strip()
        if len(message) < 70:
            continue
        if keywords and not any(keyword in message.lower() for keyword in keywords):
            continue

        parts = [part.strip() for part in message.splitlines() if part.strip()]
        title = parts[0] if parts else message
        body = "\n".join(parts[1:]).strip()
        if not body:
            sentences = re.split(r"(?<=[.!?])\s+", message, maxsplit=1)
            if len(sentences) > 1:
                title, body = sentences[0].strip(), sentences[1].strip()
            else:
                body = message

        if len(title) > 180:
            title = title[:177].rsplit(" ", 1)[0].strip() + "…"
        title = re.sub(r"^[^\wА-Яа-яЁё]+", "", title).strip()

        candidate = {"title": title, "summary": body, "source_type": "transfer_insider"}
        if not is_bayern_item(candidate, people):
            continue

        link = canonical_url(str(date_link.get("href", "")))
        if not link:
            post_id = node.get("data-post") or ""
            if post_id:
                link = canonical_url("https://t.me/" + str(post_id))
        if not link:
            continue

        image_url = extract_telegram_message_image(node, source)
        rows.append({
            "title": title,
            "summary": body,
            "summary_incomplete": False,
            "url": link,
            "published": published,
            "source": str(source.get("name", "Telegram")),
            "source_domain": "t.me",
            "author": "",
            "language": str(source.get("language", "en")),
            "source_type": "transfer_insider",
            "reporter_label": str(source.get("reporter_label", "")),
            "priority": float(source.get("priority", 1.0)),
            "allowed_domains": ["t.me"],
            "telegram_full_post": True,
            "bayern_dedicated": False,
            "image_url": image_url,
            "image_credit": str(source.get("image_credit") or source.get("reporter_label") or source.get("name", "Telegram")),
            "image_allowed_domains": list(source.get("image_allowed_domains", [])),
        })

    log.info("%s: %d публикаций о «Баварии».", source.get("name"), len(rows))
    return rows


def fetch_telegram_channel(source: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        response = HTTP.get(
            str(source["url"]),
            headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
            timeout=(8, 20),
        )
        response.raise_for_status()
        return parse_telegram_channel_html(response.content, source)
    except (requests.RequestException, ValueError, TypeError) as exc:
        log.warning("%s: публичный Telegram-канал недоступен: %s", source.get("name"), exc)
        return []


def fetch_source(source: dict[str, Any], people: dict[str, Any]) -> list[dict[str, Any]]:
    if source.get("fetcher") == "telegram_public":
        return fetch_telegram_channel(source)

    name = str(source.get("name", "Неизвестный источник"))
    url = str(source.get("url", "")).strip()
    if not url.startswith(("https://", "http://")):
        log.warning("%s: некорректный URL ленты.", name)
        return []

    try:
        feed_client = requests if source.get("source_type") == "club_official" else HTTP
        feed_timeout = (4, 8)
        response = feed_client.get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            },
            timeout=feed_timeout,
        )
        response.raise_for_status()
        parsed = feedparser.parse(response.content)
        if parsed.bozo and not parsed.entries:
            log.warning("%s: RSS не удалось разобрать: %s", name, parsed.bozo_exception)
            return []

        allowed_domains = list(source.get("allowed_domains", []))
        include_keywords = [str(x).lower() for x in source.get("include_keywords", [])]
        rows: list[dict[str, Any]] = []
        rejected_domain = 0
        rejected_bayern = 0
        rejected_scope = 0

        for entry in parsed.entries[:MAX_ITEMS_PER_FEED]:
            title = plain_text(entry.get("title", ""))
            link = canonical_url(str(entry.get("link", "")))
            published = entry_datetime(entry)
            if not title or not link or not published:
                continue

            domain = source_domain_from_entry(entry, link)
            google_news_link = normal_host(link) == "news.google.com"

            # Google News links are decoded only for a selected post during article extraction.
            # At feed-ingest time, use the RSS publisher metadata when it exists; otherwise
            # defer the strict allowed-domain validation until the original URL is decoded.
            if allowed_domains and not google_news_link and not host_allowed(domain, allowed_domains):
                rejected_domain += 1
                continue
            if google_news_link and host_allowed(domain, allowed_domains):
                pass
            elif google_news_link:
                domain = "news.google.com"

            summary_raw = entry.get("summary", "") or entry.get("description", "")
            image_url = extract_feed_image(
                entry,
                link,
                allowed_domains,
                list(source.get("image_allowed_domains", [])) or allowed_domains,
            )
            if not summary_raw and entry.get("content"):
                content_rows = entry.get("content", [])
                if content_rows:
                    summary_raw = content_rows[0].get("value", "")
            summary, summary_incomplete = clean_feed_summary(summary_raw)

            if include_keywords:
                searchable = (title + " " + summary).lower()
                if not any(keyword in searchable for keyword in include_keywords):
                    continue

            item_type = str(source.get("source_type", "transfer_media"))
            candidate = {"title": title, "summary": summary, "source_type": item_type}
            if is_out_of_scope(title + " " + summary, people):
                rejected_scope += 1
                continue
            if not is_bayern_item(
                {
                    **candidate,
                    "bayern_dedicated": bool(source.get("bayern_dedicated", False)),
                },
                people,
            ):
                rejected_bayern += 1
                continue

            author = plain_text(entry.get("author", ""))
            rows.append({
                "title": title,
                "summary": summary,
                "summary_incomplete": summary_incomplete,
                "url": link,
                "published": published,
                "source": source_display_name(source, domain),
                "source_domain": domain,
                "author": author,
                "language": str(source.get("language", "en")),
                "source_type": item_type,
                "reporter_label": str(source.get("reporter_label", "")),
                "priority": float(source.get("priority", 1.0)),
                "allowed_domains": allowed_domains,
                "bayern_dedicated": bool(source.get("bayern_dedicated", False)),
                "image_url": image_url,
                "image_credit": str(source.get("image_credit") or source_display_name(source, domain)),
                "image_allowed_domains": list(source.get("image_allowed_domains", [])) or allowed_domains,
            })

        log.info(
            "%s: %d материалов о «Баварии»; вне домена %d; посторонние темы %d; не про Bayern %d.",
            name, len(rows), rejected_domain, rejected_scope, rejected_bayern,
        )
        if parsed.bozo:
            log.warning("%s: RSS содержит предупреждение формата: %s", name, parsed.bozo_exception)
        return rows
    except (requests.RequestException, ValueError, TypeError) as exc:
        log.warning("%s: RSS временно недоступен: %s", name, exc)
        return []


LOW_QUALITY_PATTERNS = [
    r"\blive(?: blog| coverage| updates?)?\b",
    r"\bwatch (?:live|now|the match)\b",
    r"\bmatch (?:centre|center|tracker)\b",
    r"\bconfirmed line[- ]?ups?\b",
    r"\bfull fixture list\b",
    r"\bmatch schedule\b",
    r"\bhow to watch\b",
    r"\bticket information\b",
    r"\bpress conference live\b",
    r"\b(?:shop|store|merchandise|replica kit|training wear|buy now|tickets? on sale)\b",
    r"магазин|форма сезона|футболка клуба|билеты в продаже",
    r"\b(?:aufstellung|liveticker|live-ticker|ticker)\b",
    r"\b(?:trikot|trikotrahmen|fanartikel|fanshop|limited edition|poster|rahmen)\b",
    r"прямая трансляция|текстовая трансляция|смотреть онлайн",
    r"^составы команд|^стартовые составы|^расписание матчей",
    r"^календарь матчей|^результаты матчей за день|^обзор тура",
    r"^где смотреть матч|^как смотреть матч|^билеты на матч",
    r"\bquestion of the day\b|\bdaily schmankerl\b|\bpoll:|\bopinion:",
    r"вопрос дня|опрос болельщиков|мнение болельщика",
]


def is_low_quality(item: dict[str, Any]) -> bool:
    title = plain_text(item.get("title", ""))
    if len(title) < 14 or len(title.split()) < 3:
        return True
    if re.search(r"[📺▶️🔴]", title):
        return True
    return any(re.search(pattern, title, flags=re.IGNORECASE) for pattern in LOW_QUALITY_PATTERNS)


CATEGORY_RULES: list[tuple[str, str]] = [
    (
        "Трансферы",
        r"\btransfer(?:s| window)?\b|\bsign(?:s|ed|ing)?\b|\bcontract\b|\bagreement\b|\bloan\b|\bbid\b|\bmove for\b|\bdeal\b|"
        r"трансфер|переход|аренд[аыуе]|подписал|переговоры|предложени[ея]|интересуется|покинет клуб|контракт|соглашение|verlänger|wechsel|verpflichtet|leihe",
    ),
    (
        "Состав и травмы",
        r"\binjur(?:y|ed|ies)\b|\bruled out\b|\bfitness\b|\breturn from injury\b|"
        r"травм[ауы]|повреждени[ея]|восстановлени[ея]|выбыл из строя|пропустит матч|verletzung|fällt aus|training zurück",
    ),
    (
        "Тренерский штаб",
        r"\bmanager\b|\bhead coach\b|\bcoach\b|\bsacked\b|\bappointed\b|\bresigns?\b|"
        r"тренер|главный тренер|уволен|назначен на пост|отставк[аеи]|kompany|trainer",
    ),
    (
        "Матчи",
        r"\b(defeats?|beat|beats|wins?|draws?|scored|goal|hat-trick|final score)\b|"
        r"победил|обыграл|разгромил|проиграл|ничья|забил|гол[ауы]?|сч[её]т матча|матч завершился|spielbericht|spiel",
    ),
]


def classify_category(title: str, summary: str = "") -> str:
    text = (plain_text(title) + " " + plain_text(summary)).lower()
    for category, pattern in CATEGORY_RULES:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return category
    return "Главное"


def extract_jsonld_article_body(soup: BeautifulSoup) -> str:
    def walk(value: Any) -> str:
        if isinstance(value, dict):
            body = value.get("articleBody")
            if isinstance(body, str) and len(plain_text(body)) > 120:
                return plain_text(body)
            for child in value.values():
                found = walk(child)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = walk(child)
                if found:
                    return found
        return ""

    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or script.get_text())
        except (json.JSONDecodeError, TypeError):
            continue
        found = walk(data)
        if found:
            return found
    return ""


def extract_jsonld_article_image(soup: BeautifulSoup) -> str:
    def walk(value: Any) -> str:
        if isinstance(value, dict):
            image = value.get("image")
            if isinstance(image, str) and image.strip():
                return image.strip()
            if isinstance(image, dict):
                candidate = image.get("url") or image.get("contentUrl")
                if candidate:
                    return str(candidate).strip()
            if isinstance(image, list):
                for candidate in image:
                    found = walk({"image": candidate})
                    if found:
                        return found
            for child in value.values():
                found = walk(child)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = walk(child)
                if found:
                    return found
        return ""

    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or script.get_text())
        except (json.JSONDecodeError, TypeError):
            continue
        found = walk(data)
        if found:
            return found
    return ""


def extract_article_image(
    soup: BeautifulSoup,
    base_url: str,
    allowed_domains: list[str],
) -> str:
    candidates: list[str] = []
    for selector in (
        'meta[property="og:image"]',
        'meta[property="og:image:secure_url"]',
        'meta[name="twitter:image"]',
        'meta[name="twitter:image:src"]',
    ):
        node = soup.select_one(selector)
        if node and node.get("content"):
            candidates.append(str(node.get("content")))

    jsonld_image = extract_jsonld_article_image(soup)
    if jsonld_image:
        candidates.append(jsonld_image)

    for candidate in candidates:
        resolved = valid_image_url(candidate, base_url, allowed_domains)
        if resolved:
            return resolved
    return ""


def editorial_excerpt(value: str, max_chars: int = 650) -> str:
    raw = html.unescape(str(value or "")).strip()
    if not raw:
        return ""

    if re.search(r"</?(?:p|div|h[1-6]|li|br)\b", raw, flags=re.IGNORECASE):
        paragraphs = html_to_paragraphs(raw)
    else:
        paragraphs = [
            re.sub(r"\s+", " ", plain_text(part)).strip()
            for part in re.split(r"\n\s*\n|\r?\n", raw)
            if plain_text(part)
        ]
    paragraphs = [paragraph for paragraph in paragraphs if paragraph]
    if not paragraphs:
        paragraphs = [plain_text(raw)]
    if not paragraphs:
        return ""

    selected: list[str] = []
    remaining = max(1, max_chars)
    truncated = False

    for paragraph in paragraphs:
        sentences = re.split(r"(?<=[.!?])\s+", paragraph)
        picked: list[str] = []
        for sentence in sentences:
            sentence = sentence.strip()
            if not sentence:
                continue
            extra = len(sentence) + (1 if picked else 0)
            if extra > remaining:
                if not selected and not picked:
                    clipped = sentence[:remaining].rsplit(" ", 1)[0].strip()
                    if clipped:
                        picked.append(clipped.rstrip(" ,;:"))
                        remaining -= len(picked[-1])
                truncated = True
                break
            picked.append(sentence)
            remaining -= extra
        if picked:
            selected.append(" ".join(picked))
        if truncated or remaining <= 0:
            break

    if not selected:
        clipped = paragraphs[0][:max_chars].rsplit(" ", 1)[0].strip()
        return clipped.rstrip(" ,;:") + "…" if clipped else ""

    if truncated or sum(len(part) for part in selected) < sum(len(part) for part in paragraphs):
        selected[-1] = selected[-1].rstrip(" .") + "…"
    return "\n\n".join(selected)


def extract_article_text(item: dict[str, Any]) -> str:
    try:
        article_url = str(item.get("url", "")).strip()
        allowed = list(item.get("allowed_domains", []))
        if not article_url:
            return ""
        if normal_host(article_url) == "news.google.com":
            article_url = resolve_google_news_url(article_url, str(item.get("title", "")))
        if not article_url:
            return ""
        if allowed and not host_allowed(normal_host(article_url), allowed):
            log.info("Декодированная статья вне разрешённого домена для «%s».", item.get("title"))
            return ""

        response = HTTP.get(
            article_url,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
            timeout=(5, 12),
            allow_redirects=True,
        )
        response.raise_for_status()
        final_domain = normal_host(response.url)
        if allowed and not host_allowed(final_domain, allowed):
            log.info("Статья не прошла проверку разрешённого домена: %s (%s)", item.get("title"), final_domain)
            return ""

        soup = BeautifulSoup(response.content, "html.parser")
        if not item.get("image_url"):
            image_domains = list(item.get("image_allowed_domains", [])) or allowed
            item["image_url"] = extract_article_image(soup, response.url, image_domains)
        if not item.get("image_credit"):
            item["image_credit"] = str(item.get("source", ""))
        jsonld = extract_jsonld_article_body(soup)
        if jsonld:
            return jsonld

        paragraphs = html_to_paragraphs(response.text)
        blocked = (
            "accept all cookies","manage cookies","subscribe to read","sign in to continue",
            "you are seeing this message","подпишитесь, чтобы продолжить","войдите, чтобы продолжить",
        )
        paragraphs = [
            p for p in paragraphs
            if len(p) >= 45
            and not any(marker in p.lower() for marker in blocked)
            and not re.search(r"^(?:read more|continue reading|читать дальше)\b", p, re.I)
        ]
        body = "\n\n".join(paragraphs).strip()
        if len(body) < 120:
            return ""
        return body
    except (requests.RequestException, ValueError, TypeError) as exc:
        log.info("Полный текст недоступен для «%s»: %s", item.get("title"), exc)
        return ""


def article_body_for_post(item: dict[str, Any]) -> str:
    max_chars = max(250, int(os.getenv("MAX_NEWS_BODY_CHARS", "600")))
    if item.get("telegram_full_post"):
        return editorial_excerpt(str(item.get("summary", "")), max_chars)

    title = plain_text(item.get("title", ""))
    if (
        item.get("source_type") == "club_official"
        and item.get("image_url")
        and re.search(r"\b(?:galerie|bilder|impressionen|gallery|photos?)\b", title, re.IGNORECASE)
    ):
        item["gallery_post"] = True
        if re.search(r"\b(?:abschlusstraining|training|training session)\b", title, re.IGNORECASE):
            return "Fotogalerie vom Abschlusstraining der Mannschaft vor dem nächsten Spiel."
        return "Fotogalerie mit aktuellen Bildern der ersten Mannschaft."

    full_text = extract_article_text(item)
    if full_text:
        return editorial_excerpt(full_text, max_chars)

    # Complete shorter official excerpts can still be useful as breaking news.
    summary = plain_text(item.get("summary", ""))
    min_chars = 80 if item.get("source_type") == "club_official" else 120
    if item.get("summary_incomplete") or len(summary) < min_chars:
        return ""
    if summary.endswith(("…", "...")):
        return ""
    return editorial_excerpt(summary, max_chars)


def minimum_news_body_chars(item: dict[str, Any]) -> int:
    if item.get("gallery_post"):
        return 40
    if item.get("source_type") == "club_official":
        return 80
    return 120


def make_source_line(item: dict[str, Any], category: str) -> str:
    source_type = item.get("source_type", "")
    if source_type == "club_official":
        return "Официальный источник: <b>FC Bayern</b>"

    reporter = item.get("reporter_label") or item.get("author")
    source = str(reporter or item.get("source", ""))
    source_html = html.escape(source)

    if category == "Трансферы" and source_type in {"transfer_insider", "transfer_media"}:
        if is_material_update(item.get("title", "")):
            return "Источник: <b>" + source_html + "</b>"
        return "По информации: <b>" + source_html + "</b>\nСтатус: официального подтверждения клуба нет."

    return "Источник: <b>" + source_html + "</b>"


def render_news_post(item: dict[str, Any], body: str) -> str:
    title_text = plain_text(item["title"])
    body_text = body.strip()
    if body_text.lower().startswith(title_text.lower()):
        body_text = body_text[len(title_text):].lstrip(" \n—–:;,.")
    title = html.escape(title_text)
    content = html.escape(body_text)
    category = item.get("category", "Главное")
    category_prefix = {
        "Трансферы": "🔄 ТРАНСФЕРЫ",
        "Состав и травмы": "🏥 КОМАНДА",
        "Тренерский штаб": "🎙 ТРЕНЕРСКИЙ ШТАБ",
        "Матчи": "🏟 МАТЧИ",
        "Главное": "🔴 BAYERN",
    }.get(category, "🔴 BAYERN")

    lines = [f"<b>{category_prefix}</b>", "", f"<b>{title}</b>", "", content]
    source_line = make_source_line(item, category)
    if source_line:
        lines.extend(["", source_line])
    lines.extend(["", "@DUNENFOOTBALL ❤️🤍"])

    message = "\n".join(lines)
    return message if len(message) <= MAX_TELEGRAM_CHARS else ""


def render_news_photo_caption(item: dict[str, Any], body: str) -> str:
    title_text = plain_text(item.get("title", ""))
    category = str(item.get("category", "Главное"))
    category_prefix = {
        "Трансферы": "🔄 ТРАНСФЕРЫ",
        "Состав и травмы": "🏥 КОМАНДА",
        "Тренерский штаб": "🎙 ТРЕНЕР",
        "Матчи": "🏟 МАТЧ",
        "Главное": "🔴 BAYERN",
    }.get(category, "🔴 BAYERN")

    body_text = str(body or "").strip()
    if body_text.lower().startswith(title_text.lower()):
        body_text = body_text[len(title_text):].lstrip(" \n—–:;,.")
    source_line = make_source_line(item, category)
    credit = html.escape(str(item.get("image_credit") or item.get("source") or ""))
    photo_line = f"Фото: <b>{credit}</b>" if credit else ""
    signature = "@DUNENFOOTBALL ❤️🤍"
    max_caption = 980

    for excerpt_limit in (420, 360, 300, 240, 180):
        excerpt = editorial_excerpt(body_text, excerpt_limit)
        lines = [
            f"<b>{category_prefix}</b>",
            "",
            f"<b>{html.escape(title_text)}</b>",
            "",
            html.escape(excerpt),
        ]
        if source_line:
            lines.extend(["", source_line])
        if photo_line:
            lines.extend(["", photo_line])
        lines.extend(["", signature])
        caption = "\n".join(lines)
        if len(caption) <= max_caption:
            return caption

    title = html.escape(title_text[:180])
    lines = [f"<b>{category_prefix}</b>", "", f"<b>{title}</b>"]
    if source_line:
        lines.extend(["", source_line])
    if photo_line:
        lines.extend(["", photo_line])
    lines.extend(["", signature])
    caption = "\n".join(lines)
    return caption if len(caption) <= 1024 else ""


def telegram_api(token: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    response = requests.post(
        TELEGRAM_URL.format(token=token, method=method),
        json=payload,
        timeout=(8, 25),
    )
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.ok or not data.get("ok"):
        description = str(data.get("description", response.text or "неизвестная ошибка"))
        raise RuntimeError(f"Telegram {method} ({response.status_code}): {description}")
    return data


def configure_channel(token: str, chat_id: str, state: dict[str, Any]) -> None:
    if os.getenv("AUTO_REBRAND_CHANNEL", "true").lower() != "true":
        return
    if int(state.get("channel_branding_version", 0) or 0) >= 2:
        return

    title = "BAYERN MÜNCHEN | MIA SAN MIA"
    description = (
        "Независимое русскоязычное фан-медиа о «Баварии». "
        "Срочные новости, трансферы, фото, матчи и составы. "
        "Слухи отделяем от подтверждённых фактов. Не является официальным каналом FC Bayern."
    )
    try:
        for method, payload in (
            ("setChatTitle", {"chat_id": chat_id, "title": title}),
            ("setChatDescription", {"chat_id": chat_id, "description": description}),
        ):
            try:
                telegram_api(token, method, payload)
            except RuntimeError as exc:
                # Telegram returns 400 when the requested title/description is already set.
                if "not modified" in str(exc).lower():
                    log.info("Telegram: %s уже установлено.", method)
                    continue
                raise

        state["channel_branding_applied"] = True
        state["channel_branding_version"] = 2
        write_state(state)
        log.info("Название и описание фан-канала установлены (версия оформления 2).")
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        log.warning("Не удалось автоматически обновить название/описание канала: %s", exc)


def send_telegram(token: str, chat_id: str, text: str) -> None:
    if len(text) > 4096:
        raise ValueError(f"Telegram сообщение превышает лимит ({len(text)} символов).")
    # The POST is not retried automatically: uncertain delivery must not create duplicates.
    telegram_api(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )


def send_telegram_photo(token: str, chat_id: str, photo_url: str, caption: str) -> None:
    if not caption or len(caption) > 1024:
        raise ValueError("Подпись к фото должна быть не длиннее 1024 символов.")
    if not valid_image_url(photo_url):
        raise ValueError("Некорректный URL фотографии.")
    telegram_api(
        token,
        "sendPhoto",
        {
            "chat_id": chat_id,
            "photo": photo_url,
            "caption": caption,
            "parse_mode": "HTML",
        },
    )


def read_state() -> dict[str, Any]:
    empty = {
        "seen_urls": [],
        "seen_titles": [],
        "seen_events": [],
        "seen_fixture_ids": [],
        "seen_preview_fixture_ids": [],
        "seen_lineup_fixture_ids": [],
        "translation_date": "",
        "translation_chars": 0,
        "news_date": "",
        "news_posts_today": 0,
        "last_news_published_at": "",
        "last_injury_check_date": "",
        "cached_lineups": {},
        "cached_bayern_fixtures": [],
        "last_match_list_poll_at": "",
        "match_detail_poll_at_by_fixture": {},
        "lineup_poll_at_by_fixture": {},
        "active_bayern_fixture_id": "",
        "highlightly_team_id": None,
        "highlightly_date": "",
        "highlightly_requests": 0,
        "channel_branding_applied": False,
        "channel_branding_version": 0,
    }
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key, value in empty.items():
                data.setdefault(key, value)
            for key in (
                "seen_urls","seen_titles","seen_events","seen_fixture_ids",
                "seen_preview_fixture_ids","seen_lineup_fixture_ids",
            ):
                if isinstance(data.get(key), list):
                    data[key] = data[key][-MAX_STATE_ITEMS:]
                else:
                    data[key] = value if (value := empty[key]) is not None else []
            return data
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return empty


def write_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    for key in (
        "seen_urls","seen_titles","seen_events","seen_fixture_ids",
        "seen_preview_fixture_ids","seen_lineup_fixture_ids",
    ):
        state[key] = state.get(key, [])[-MAX_STATE_ITEMS:]
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def reset_daily_counters(state: dict[str, Any]) -> None:
    today = datetime.now(ZoneInfo(TIMEZONE_NAME)).date().isoformat()
    if state.get("news_date") != today:
        state["news_date"] = today
        state["news_posts_today"] = 0
    if state.get("translation_date") != datetime.now(timezone.utc).date().isoformat():
        state["translation_date"] = datetime.now(timezone.utc).date().isoformat()
        state["translation_chars"] = 0


def remember_news_item(item: dict[str, Any], state: dict[str, Any]) -> None:
    url = str(item.get("url", "") or "")
    title = plain_text(item.get("title", ""))
    source_title = plain_text(item.get("source_title") or item.get("original_title") or title)
    summary = plain_text(item.get("summary", ""))
    source_summary = plain_text(item.get("source_summary") or summary)

    state.setdefault("seen_urls", [])
    if url and url not in state["seen_urls"]:
        state["seen_urls"].append(url)

    state.setdefault("seen_titles", [])
    for value in dict.fromkeys((title, source_title)):
        if value and value not in state["seen_titles"]:
            state["seen_titles"].append(value)

    state.setdefault("seen_events", []).append({
        "title": title,
        "source_title": source_title,
        "summary": summary[:500],
        "source_summary": source_summary[:500],
        "source_language": item.get("language", ""),
        "source_type": item.get("source_type", ""),
        "category": item.get("category", "Главное"),
        "people": sorted(extract_known_people(
            " ".join((title, source_title, summary, source_summary))
        )),
        "published": item.get("published").isoformat() if item.get("published") else "",
    })
    state["news_posts_today"] = int(state.get("news_posts_today", 0)) + 1
    state["last_news_published_at"] = datetime.now(timezone.utc).isoformat()
    write_state(state)


def interleave_by_source(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # For a breaking-news channel, recency beats source rotation.
    # Source priority is only a tie-breaker when publication times are equal.
    return sorted(
        items,
        key=lambda item: (
            item.get("published") or datetime.min.replace(tzinfo=timezone.utc),
            float(item.get("priority", 1.0)),
            str(item.get("source", "")).lower(),
        ),
        reverse=True,
    )


def publish_news(
    sources: list[dict[str, Any]],
    state: dict[str, Any],
    token: str,
    chat_id: str,
    people: dict[str, Any],
    dry_run: bool,
) -> int:
    reset_daily_counters(state)
    max_per_day = max(0, int(os.getenv("MAX_NEWS_POSTS_PER_DAY", DEFAULT_MAX_NEWS_POSTS_PER_DAY)))
    if int(state.get("news_posts_today", 0)) >= max_per_day:
        log.info("Достигнут дневной лимит новостных постов.")
        return 0

    last_published = state.get("last_news_published_at", "")
    if last_published:
        try:
            last_dt = datetime.fromisoformat(last_published)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            min_interval = max(0, int(os.getenv("MIN_NEWS_INTERVAL_HOURS", "0")))
            if datetime.now(timezone.utc) - last_dt < timedelta(hours=min_interval):
                log.info("Соблюдается интервал между публикациями; новостной пост пока не нужен.")
                return 0
        except ValueError:
            pass

    all_items: list[dict[str, Any]] = []
    for source in sources:
        all_items.extend(fetch_source(source, people))

    now = datetime.now(timezone.utc)
    max_age = max(1, int(os.getenv("MAX_AGE_HOURS", DEFAULT_MAX_AGE_HOURS)))
    fresh_items = [
        item for item in all_items
        if timedelta(0) <= now - item["published"] <= timedelta(hours=max_age)
        and is_bayern_item(item, people)
    ]
    fresh_items.sort(key=lambda item: item["published"], reverse=True)
    fresh_items = interleave_by_source(fresh_items)

    max_posts = max(0, int(os.getenv("MAX_NEWS_POSTS_PER_RUN", DEFAULT_MAX_NEWS_POSTS)))
    sent = 0
    article_fetches = 0
    duplicate_count = 0
    incomplete_count = 0
    translation_count = 0

    for raw_item in fresh_items:
        if sent >= max_posts or article_fetches >= 10:
            break
        if is_low_quality(raw_item):
            continue

        item = {**raw_item}
        item["category"] = classify_category(item["title"], item.get("summary", ""))
        if is_duplicate_item(item, state, people):
            duplicate_count += 1
            continue

        # Keep the publisher's original text: the translated title is what readers
        # see, but the original headline is essential for cross-source deduplication.
        item["source_title"] = plain_text(item.get("title", ""))
        item["source_summary"] = plain_text(item.get("summary", ""))
        article_fetches += 1
        body = article_body_for_post(item)
        if not body or len(body) < minimum_news_body_chars(item):
            incomplete_count += 1
            log.info("Пропущен неполный материал: %s (%s)", item["title"], item["source"])
            continue
        if len(body) > MAX_SOURCE_BODY_CHARS:
            body = editorial_excerpt(body, MAX_SOURCE_BODY_CHARS)

        translated = translate_story(item, body, state)
        if not translated:
            translation_count += 1
            continue
        item["title"], body_ru = translated
        item["summary"] = body_ru

        # Run a second event-level check after translation. This catches the same
        # story when different outlets use different URLs or languages.
        if is_duplicate_item(item, state, people):
            duplicate_count += 1
            log.info("Повтор инфоповода после перевода пропущен: %s (%s)", item["title"], item["source"])
            continue

        post = render_news_post(item, body_ru)
        if not post:
            log.info("Готовый пост превышает лимит Telegram, пропущен без обрезания: %s", item["title"])
            continue

        photo_caption = render_news_photo_caption(item, body_ru) if item.get("image_url") else ""
        if dry_run:
            print("\n" + "=" * 50 + "\n" + (photo_caption or post) + "\n")
            if item.get("image_url"):
                print("PHOTO: " + str(item["image_url"]))
        else:
            try:
                if item.get("image_url") and photo_caption:
                    try:
                        send_telegram_photo(token, chat_id, str(item["image_url"]), photo_caption)
                        log.info("Новость опубликована с фотографией (%s): %s", item.get("image_credit"), item["title"])
                    except RuntimeError as photo_error:
                        log.warning("Фото не принято Telegram, отправляю текст без изображения: %s", photo_error)
                        send_telegram(token, chat_id, post)
                else:
                    send_telegram(token, chat_id, post)
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                log.error("Не удалось подтвердить отправку новости «%s»: %s", item["title"], exc)
                break
            remember_news_item(item, state)
            log.info("Опубликована новость о «Баварии»: %s (%s)", item["title"], item["source"])
            time.sleep(0.5)
        sent += 1

    log.info(
        "Новости Bayern: опубликовано %d; повторы %d; неполные материалы %d; перевод пропущен %d.",
        sent, duplicate_count, incomplete_count, translation_count,
    )
    if not dry_run:
        write_state(state)
    return sent


TEAM_NAMES_RU = {
    "Bayern Munich": "Бавария",
    "Bayern München": "Бавария",
    "FC Bayern München": "Бавария",
    "FC Bayern": "Бавария",
    "Borussia Dortmund": "Боруссия Дортмунд",
    "Bayer Leverkusen": "Байер Леверкузен",
    "RB Leipzig": "РБ Лейпциг",
    "Eintracht Frankfurt": "Айнтрахт Франкфурт",
    "VfB Stuttgart": "Штутгарт",
    "SC Freiburg": "Фрайбург",
    "Werder Bremen": "Вердер",
    "VfL Wolfsburg": "Вольфсбург",
    "Mainz 05": "Майнц",
    "TSG Hoffenheim": "Хоффенхайм",
    "FC Augsburg": "Аугсбург",
    "Union Berlin": "Унион Берлин",
    "Heidenheim": "Хайденхайм",
    "Hamburger SV": "Гамбург",
    "St. Pauli": "Санкт-Паули",
    "Hertha BSC": "Герта",
    "Real Madrid": "Реал Мадрид",
    "Barcelona": "Барселона",
    "Paris Saint Germain": "ПСЖ",
    "Paris Saint-Germain": "ПСЖ",
    "Manchester City": "Манчестер Сити",
    "Arsenal": "Арсенал",
    "Liverpool": "Ливерпуль",
    "Inter": "Интер",
    "Juventus": "Ювентус",
    "AC Milan": "Милан",
    "Atletico Madrid": "Атлетико Мадрид",
    "Chelsea": "Челси",
}


BAYERN_PLAYER_NAMES_RU = {
    "Manuel Neuer": "Мануэль Нойер",
    "Sven Ulreich": "Свен Ульрайх",
    "Jonas Urbig": "Йонас Урбиг",
    "Dayot Upamecano": "Дайо Упамекано",
    "Minjae Kim": "Ким Мин Джэ",
    "Kim Min-jae": "Ким Мин Джэ",
    "Jonathan Tah": "Джонатан Та",
    "Nathaniel Brown": "Натаниэль Браун",
    "Alphonso Davies": "Альфонсо Дэвис",
    "Hiroki Ito": "Хироки Ито",
    "Sacha Boey": "Саша Боэ",
    "Josip Stanisic": "Йосип Станишич",
    "Josip Stanišić": "Йосип Станишич",
    "Joshua Kimmich": "Йозуа Киммих",
    "Tom Bischof": "Том Бишоф",
    "Jamal Musiala": "Джамал Мусиала",
    "Konrad Laimer": "Конрад Лаймер",
    "Bara Sapoko Ndiaye": "Бара Сапоко Ндиайе",
    "Lennart Karl": "Леннарт Карл",
    "Aleksandar Pavlovic": "Александар Павлович",
    "Aleksandar Pavlović": "Александар Павлович",
    "David Santos Daiber": "Давид Сантос Дайбер",
    "Serge Gnabry": "Серж Гнабри",
    "Harry Kane": "Харри Кейн",
    "Luis Diaz": "Луис Диас",
    "Luis Díaz": "Луис Диас",
    "Michael Olise": "Майкл Олисе",
    "Ismael Saibari": "Исмаэль Сайбари",
    "Bastian Assomo": "Бастиан Ассомо",
    "Noah Codjo-Evora": "Ноа Коджо-Эвора",
    "Tim Binder": "Тим Биндер",
    "Maycon Cardozo": "Майкон Кардозо",
    "Vincent Kompany": "Венсан Компани",
    "H. Kane": "Харри Кейн",
    "M. Olise": "Майкл Олисе",
    "J. Kimmich": "Йозуа Киммих",
    "J. Musiala": "Джамал Мусиала",
    "S. Gnabry": "Серж Гнабри",
    "L. Diaz": "Луис Диас",
    "D. Upamecano": "Дайо Упамекано",
    "A. Davies": "Альфонсо Дэвис",
    "K. Laimer": "Конрад Лаймер",
}


INJURY_REASONS_RU = {
    "injury": "травма",
    "knee injury": "травма колена",
    "ankle injury": "травма голеностопа",
    "hamstring injury": "повреждение задней поверхности бедра",
    "muscle injury": "мышечная травма",
    "calf injury": "травма икроножной мышцы",
    "groin injury": "травма паха",
    "foot injury": "травма стопы",
    "back injury": "травма спины",
    "shoulder injury": "травма плеча",
    "thigh injury": "травма бедра",
    "illness": "болезнь",
    "suspended": "дисквалификация",
    "red card": "дисквалификация",
    "yellow cards": "перебор жёлтых карточек",
}


def team_name_ru(name: str) -> str:
    return TEAM_NAMES_RU.get(name, name)


def player_name_ru(name: str) -> str:
    return BAYERN_PLAYER_NAMES_RU.get(name, name)


def minute_label(time_data: dict[str, Any]) -> str:
    elapsed = time_data.get("elapsed")
    extra = time_data.get("extra")
    if elapsed is None:
        return ""
    return f"{elapsed}+{extra}′" if extra else f"{elapsed}′"


def get_goal_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        event for event in events
        if str(event.get("type", "")).lower() in {"goal", "own goal", "penalty"}
        and "missed penalty" not in str(event.get("detail", "")).lower()
        and "shootout" not in str(event.get("comments", "")).lower()
        and "shootout" not in str(event.get("detail", "")).lower()
    ]


def render_goal_events(events: list[dict[str, Any]], expected_goals: int) -> list[str] | None:
    goal_events = get_goal_events(events)
    if len(goal_events) != expected_goals:
        return None

    lines: list[str] = []
    for event in sorted(
        goal_events,
        key=lambda row: (
            row.get("time", {}).get("elapsed") or 0,
            row.get("time", {}).get("extra") or 0,
        ),
    ):
        player = event.get("player") or {}
        assist = event.get("assist") or {}
        detail = str(event.get("detail", "")).lower()
        scorer = player_name_ru(plain_text(player.get("name", "")))
        if not scorer:
            return None
        minute = minute_label(event.get("time") or {})
        if not minute:
            return None
        if "own goal" in detail:
            scorer = "Автогол: " + scorer
        if "penalty" in detail and "missed" not in detail:
            scorer += " (пенальти)"
        line = f"{minute} {scorer}"
        assist_name = plain_text(assist.get("name", ""))
        if assist_name and assist_name != "-":
            line += f" — ассист: {player_name_ru(assist_name)}"
        lines.append(line)
    return lines


def lineup_lines(lineups: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for lineup in lineups or []:
        team = team_name_ru(str((lineup.get("team") or {}).get("name", "Команда")))
        starters = [
            player_name_ru(plain_text((row.get("player") or {}).get("name", "")))
            for row in lineup.get("startXI", [])
        ]
        substitutes = [
            player_name_ru(plain_text((row.get("player") or {}).get("name", "")))
            for row in lineup.get("substitutes", [])
        ]
        starters = [name for name in starters if name]
        substitutes = [name for name in substitutes if name]
        if starters:
            formation = plain_text(lineup.get("formation", ""))
            suffix = f" ({formation})" if formation else ""
            lines.append(f"{team}{suffix}: " + ", ".join(starters))
        if substitutes:
            lines.append(f"Запасные «{team}»: " + ", ".join(substitutes))
    return lines


def injury_lines(
    injuries: list[dict[str, Any]],
    team_id: int = BAYERN_TEAM_ID,
) -> list[str]:
    missing: list[str] = []
    doubtful: list[str] = []
    for row in injuries:
        team = row.get("team") or {}
        if team.get("id") is not None and int(team["id"]) != team_id:
            continue
        player = row.get("player") or {}
        name = player_name_ru(plain_text(player.get("name", "")))
        if not name:
            continue
        reason = plain_text(player.get("reason", "")).lower()
        reason_ru = INJURY_REASONS_RU.get(reason)
        suffix = f" — {reason_ru}" if reason_ru else ""
        player_type = str(player.get("type", "")).lower()
        if "missing" in player_type:
            missing.append(name + suffix)
        elif "questionable" in player_type:
            doubtful.append(name + suffix)

    lines: list[str] = []
    if missing:
        lines.append("Не сыграют: " + "; ".join(missing[:10]))
    if doubtful:
        lines.append("Под вопросом: " + "; ".join(doubtful[:10]))
    return lines


def match_team_ids(match: dict[str, Any]) -> tuple[int | None, int | None]:
    teams = match.get("teams") or {}
    home_id = (teams.get("home") or {}).get("id")
    away_id = (teams.get("away") or {}).get("id")
    return home_id, away_id


def is_bayern_fixture(match: dict[str, Any], allowed_competitions: set[str] | None = None) -> bool:
    home_id, away_id = match_team_ids(match)
    if BAYERN_TEAM_ID not in {home_id, away_id}:
        return False
    if allowed_competitions is not None:
        league_id = str((match.get("league") or {}).get("id", ""))
        if league_id not in allowed_competitions:
            return False
    return True


def render_match_post(
    match: dict[str, Any],
    competition_names: dict[str, str],
    injuries: list[dict[str, Any]] | None = None,
) -> str | None:
    fixture = match.get("fixture") or {}
    teams = match.get("teams") or {}
    home = teams.get("home") or {}
    away = teams.get("away") or {}
    if BAYERN_TEAM_ID not in {home.get("id"), away.get("id")}:
        return None

    goals = match.get("goals") or {}
    home_score = goals.get("home")
    away_score = goals.get("away")
    if home_score is None or away_score is None or not home.get("name") or not away.get("name"):
        return None

    events = match.get("events") or []
    goal_events = get_goal_events(events)
    home_id = home.get("id")
    away_id = away.get("id")
    home_count = 0
    away_count = 0

    for event in goal_events:
        event_team = event.get("team") or {}
        event_team_id = event_team.get("id")
        if event_team_id == home_id:
            home_count += 1
        elif event_team_id == away_id:
            away_count += 1
        else:
            return None

    if home_count != int(home_score) or away_count != int(away_score):
        return None

    goal_lines = render_goal_events(events, int(home_score) + int(away_score))
    if goal_lines is None:
        return None

    home_name = team_name_ru(str(home["name"]))
    away_name = team_name_ru(str(away["name"]))
    league = match.get("league") or {}
    competition = competition_names.get(str(league.get("id")), plain_text(league.get("name", "")))
    status = str((fixture.get("status") or {}).get("short", "FT"))
    status_label = {
        "FT": "Матч завершён",
        "AET": "Матч завершён после дополнительного времени",
        "PEN": "Матч завершён по пенальти",
    }.get(status, "Матч завершён")

    kickoff = fixture.get("date")
    date_label = ""
    if kickoff:
        try:
            date_label = datetime.fromisoformat(str(kickoff).replace("Z", "+00:00")).astimezone(
                ZoneInfo(TIMEZONE_NAME)
            ).strftime("%d.%m.%Y")
        except ValueError:
            date_label = ""

    subline = competition + " · " + status_label
    if date_label:
        subline += " · " + date_label

    lines = [
        f"<b>{html.escape(home_name)} {home_score}-{away_score} {html.escape(away_name)}</b>",
        "",
        html.escape(subline),
    ]

    if goal_lines:
        lines.extend(["", "Голы:"])
        lines.extend(html.escape(line) for line in goal_lines)
    else:
        lines.extend(["", "Голы: нет"])

    score_data = match.get("score") or {}
    penalties = score_data.get("penalty") or {}
    if penalties.get("home") is not None and penalties.get("away") is not None:
        lines.append(
            f"Серия пенальти: {home_name} {penalties['home']}-{penalties['away']} {away_name}"
        )

    explicit_motm = match.get("player_of_match") or match.get("playerOfMatch")
    if isinstance(explicit_motm, dict) and explicit_motm.get("name"):
        lines.extend(["", "Игрок матча: " + html.escape(player_name_ru(str(explicit_motm["name"])))])
    elif isinstance(explicit_motm, str) and explicit_motm.strip():
        lines.extend(["", "Игрок матча: " + html.escape(player_name_ru(explicit_motm.strip()))])

    squads = lineup_lines(match.get("lineups") or [])
    if squads:
        lines.extend(["", "Составы:"])
        lines.extend(html.escape(line) for line in squads)

    absences = injury_lines(injuries or [])
    if absences:
        lines.extend(["", "Недоступные игроки «Баварии»:"])
        lines.extend(html.escape(line) for line in absences)

    post = "\n".join(lines)
    return post if len(post) <= MAX_TELEGRAM_CHARS else None


def render_match_preview(
    match: dict[str, Any],
    competition_names: dict[str, str],
    injuries: list[dict[str, Any]] | None = None,
) -> str | None:
    fixture = match.get("fixture") or {}
    teams = match.get("teams") or {}
    home = teams.get("home") or {}
    away = teams.get("away") or {}
    if BAYERN_TEAM_ID not in {home.get("id"), away.get("id")}:
        return None

    home_name = team_name_ru(str(home.get("name", "")))
    away_name = team_name_ru(str(away.get("name", "")))
    league = match.get("league") or {}
    competition = competition_names.get(str(league.get("id")), plain_text(league.get("name", "")))

    kickoff = fixture.get("date")
    kickoff_label = "Время уточняется"
    if kickoff:
        try:
            kickoff_label = datetime.fromisoformat(str(kickoff).replace("Z", "+00:00")).astimezone(
                ZoneInfo(TIMEZONE_NAME)
            ).strftime("%d.%m.%Y, %H:%M")
        except ValueError:
            pass

    venue = plain_text((fixture.get("venue") or {}).get("name", ""))
    lines = [
        f"<b>{html.escape(home_name)} — {html.escape(away_name)}</b>",
        "",
        html.escape(competition + " · " + kickoff_label),
    ]
    if venue:
        lines.append(html.escape("Стадион: " + venue))

    post = "\n".join(lines)
    return post if len(post) <= MAX_TELEGRAM_CHARS else None


def render_bayern_lineup_update(match: dict[str, Any]) -> str | None:
    fixture = match.get("fixture") or {}
    teams = match.get("teams") or {}
    bayern_side = None
    opponent = None
    for side in ("home", "away"):
        row = teams.get(side) or {}
        other = teams.get("away" if side == "home" else "home") or {}
        if row.get("id") == BAYERN_TEAM_ID:
            bayern_side = side
            opponent = team_name_ru(str(other.get("name", "")))
            break
    if bayern_side is None:
        return None

    lineup = next(
        (
            row for row in match.get("lineups") or []
            if (row.get("team") or {}).get("id") == BAYERN_TEAM_ID
        ),
        None,
    )
    if not lineup:
        return None

    starters = [
        row.get("player") or {}
        for row in lineup.get("startXI", [])
        if plain_text((row.get("player") or {}).get("name", ""))
    ]
    substitutes = [
        row.get("player") or {}
        for row in lineup.get("substitutes", [])
        if plain_text((row.get("player") or {}).get("name", ""))
    ]
    if not starters:
        return None

    position_labels = {
        "goalkeeper": "Вратарь",
        "defender": "Защита",
        "midfielder": "Полузащита",
        "forward": "Атака",
        "g": "Вратарь",
        "gk": "Вратарь",
        "goalie": "Вратарь",
        "d": "Защита",
        "def": "Защита",
        "defender": "Защита",
        "m": "Полузащита",
        "mid": "Полузащита",
        "mf": "Полузащита",
        "f": "Атака",
        "fw": "Атака",
        "att": "Атака",
    }

    def player_label(player: dict[str, Any]) -> str:
        name = player_name_ru(plain_text(player.get("name", "")))
        number = player.get("number")
        return f"{number}. {name}" if number is not None else name

    lines = [
        f"<b>Стартовый состав «Баварии» на матч с {html.escape(opponent or 'соперником')}</b>",
        "",
    ]
    formation = plain_text(lineup.get("formation", ""))
    if formation:
        lines.append("Схема: " + html.escape(formation))

    grouped: dict[str, list[str]] = {label: [] for label in position_labels.values()}
    unclassified: list[str] = []
    for player in starters:
        position = str(player.get("position", "")).lower()
        label = position_labels.get(position)
        if label:
            grouped[label].append(player_label(player))
        else:
            unclassified.append(player_label(player))

    for label in ("Вратарь", "Защита", "Полузащита", "Атака"):
        if grouped[label]:
            lines.extend(["", label + ":"])
            lines.append(html.escape(", ".join(grouped[label])))

    if unclassified:
        lines.extend(["", "Стартовый состав:"])
        lines.append(html.escape(", ".join(unclassified)))

    if substitutes:
        lines.extend(["", "Запасные:"])
        lines.append(html.escape(", ".join(player_label(player) for player in substitutes)))

    post = "\n".join(lines)
    return post if len(post) <= MAX_TELEGRAM_CHARS else None


HIGHLIGHTLY_BASE_URL = "https://soccer.highlightly.net"
HIGHLIGHTLY_MAX_REQUESTS_PER_DAY = 90
HIGHLIGHTLY_BAYERN_NAME = "Bayern München"


def highlightly_get(
    endpoint: str,
    params: dict[str, Any],
    api_key: str,
    state: dict[str, Any],
) -> Any:
    today = datetime.now(ZoneInfo(TIMEZONE_NAME)).date().isoformat()
    if state.get("highlightly_date") != today:
        state["highlightly_date"] = today
        state["highlightly_requests"] = 0

    limit = max(
        10,
        int(os.getenv("HIGHLIGHTLY_MAX_REQUESTS_PER_DAY", HIGHLIGHTLY_MAX_REQUESTS_PER_DAY)),
    )
    used = int(state.get("highlightly_requests", 0))
    if used >= limit:
        log.warning("Достигнут внутренний лимит Highlightly: %d/%d запросов за сутки.", used, limit)
        return None

    try:
        response = HTTP.get(
            HIGHLIGHTLY_BASE_URL + endpoint,
            params=params,
            headers={
                "x-rapidapi-key": api_key,
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            },
            timeout=(8, 20),
        )
        state["highlightly_requests"] = used + 1
        remaining = response.headers.get("x-ratelimit-requests-remaining")
        if remaining is not None:
            log.info("Highlightly: осталось запросов в окне провайдера: %s", remaining)

        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and payload.get("error"):
            log.warning("Highlightly %s вернул ошибку: %s", endpoint, payload.get("error"))
            return None

        if isinstance(payload, dict) and "data" in payload:
            plan = payload.get("plan") or {}
            message = str(plan.get("message", "")).strip()
            if message:
                log.info("Highlightly plan: %s", message)
            data = payload.get("data")
            return data if isinstance(data, list) else data

        return payload
    except (requests.RequestException, ValueError, TypeError) as exc:
        log.warning("Highlightly %s недоступен: %s", endpoint, exc)
        return None


def parse_highlightly_score(value: Any) -> tuple[int, int] | None:
    if value is None:
        return None
    match = re.search(r"^\s*(\d+)\s*[-:]\s*(\d+)\s*$", str(value))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def parse_highlightly_minute(value: Any) -> dict[str, int] | None:
    if value is None:
        return None
    match = re.search(r"^\s*(\d+)(?:\s*\+\s*(\d+))?\s*['′]?\s*$", str(value))
    if not match:
        return None
    return {
        "elapsed": int(match.group(1)),
        "extra": int(match.group(2)) if match.group(2) else 0,
    }


def highlightly_status_code(value: str) -> str:
    return {
        "Finished": "FT",
        "Finished after penalties": "PEN",
        "Finished after extra time": "AET",
        "Not started": "NS",
        "To be announced": "TBD",
        "First half": "LIVE",
        "Half time": "HT",
        "Second half": "LIVE",
        "Extra time": "ET",
        "Break time": "ET",
        "Penalties": "PEN_LIVE",
        "In progress": "LIVE",
        "Suspended": "SUSP",
        "Interrupted": "INT",
        "Postponed": "PST",
        "Cancelled": "CANC",
        "Abandoned": "ABD",
        "Awarded": "AWD",
    }.get(str(value), "UNK")


def normalize_highlightly_team(team: dict[str, Any]) -> dict[str, Any]:
    original_name = plain_text(team.get("name", ""))
    normalized = normalized_text(original_name)
    bayern_names = {
        "bayern munchen", "bayern münchen", "bayern munich",
        "fc bayern", "fc bayern munchen", "fc bayern münchen",
    }
    team_id = BAYERN_TEAM_ID if normalized in bayern_names else team.get("id")
    return {"id": team_id, "name": original_name}


def normalize_highlightly_lineups(
    lineup_payload: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not isinstance(lineup_payload, dict):
        return []

    result: list[dict[str, Any]] = []
    for side in ("homeTeam", "awayTeam"):
        team = lineup_payload.get(side) or {}
        if not team:
            continue
        normalized_team = normalize_highlightly_team(team)
        initial = team.get("initialLineup") or []
        flattened = [
            player
            for row in initial
            for player in (row if isinstance(row, list) else [row])
            if isinstance(player, dict) and player.get("name")
        ]
        starters = [
            {"player": {
                "name": plain_text(player.get("name", "")),
                "number": player.get("number", player.get("shirtNumber", player.get("jerseyNumber"))),
                "position": plain_text(player.get("position", player.get("positionName", ""))),
            }}
            for player in flattened
        ]
        substitutes = [
            {"player": {
                "name": plain_text(player.get("name", "")),
                "number": player.get("number"),
                "position": plain_text(player.get("position", "")),
            }}
            for player in (team.get("substitutes") or [])
            if isinstance(player, dict) and player.get("name")
        ]
        result.append({
            "team": normalized_team,
            "formation": plain_text(team.get("formation", "")),
            "startXI": starters,
            "substitutes": substitutes,
        })
    return result


def normalize_highlightly_match(
    summary: dict[str, Any],
    detail: dict[str, Any] | None = None,
    lineup_payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    raw = detail if isinstance(detail, dict) and detail else summary
    home_raw = raw.get("homeTeam") or summary.get("homeTeam") or {}
    away_raw = raw.get("awayTeam") or summary.get("awayTeam") or {}
    home = normalize_highlightly_team(home_raw)
    away = normalize_highlightly_team(away_raw)

    if BAYERN_TEAM_ID not in {home.get("id"), away.get("id")}:
        return None

    state = raw.get("state") or summary.get("state") or {}
    scores = state.get("score") or {}
    current_score = parse_highlightly_score(scores.get("current"))
    status_description = plain_text(state.get("description", "Unknown"))
    if current_score is None:
        if status_description not in {"Not started", "To be announced"}:
            return None
        current_score = (0, 0)

    home_score, away_score = current_score
    events: list[dict[str, Any]] = []
    for event in raw.get("events") or []:
        if not isinstance(event, dict):
            continue
        event_type = str(event.get("type", "")).strip()
        type_lower = event_type.lower()
        if type_lower in {"goal", "own goal", "penalty"}:
            normalized_type = "Goal"
        else:
            normalized_type = event_type

        event_team = normalize_highlightly_team(event.get("team") or {})
        minute = parse_highlightly_minute(event.get("time"))
        player = plain_text(event.get("player", ""))
        assist = plain_text(event.get("assist", ""))
        if not minute:
            minute = {}

        detail_label = ""
        if type_lower == "own goal":
            detail_label = "Own Goal"
        elif type_lower == "penalty":
            detail_label = "Penalty"

        events.append({
            "time": minute,
            "type": normalized_type,
            "detail": detail_label,
            "comments": "",
            "team": event_team,
            "player": {"name": player},
            "assist": {"name": assist},
        })

    league_raw = raw.get("league") or summary.get("league") or {}
    league_name = plain_text(league_raw.get("name", ""))
    competition_names = {
        "Bundesliga": "Бундеслига",
        "DFB Pokal": "Кубок Германии",
        "DFB-Pokal": "Кубок Германии",
        "German Cup": "Кубок Германии",
        "UEFA Champions League": "Лига чемпионов УЕФА",
        "Champions League": "Лига чемпионов УЕФА",
        "DFL-Supercup": "Суперкубок Германии",
        "Supercup": "Суперкубок Германии",
    }
    competition = competition_names.get(league_name, league_name or "Футбол")

    date_value = raw.get("date") or summary.get("date") or ""
    try:
        kickoff_dt = datetime.fromisoformat(str(date_value).replace("Z", "+00:00"))
        timestamp = int(kickoff_dt.timestamp())
        iso_date = kickoff_dt.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        kickoff_dt = None
        timestamp = 0
        iso_date = ""

    penalty_score = parse_highlightly_score(scores.get("penalties"))
    penalties = {
        "home": penalty_score[0] if penalty_score else None,
        "away": penalty_score[1] if penalty_score else None,
    }

    normalized_lineups = normalize_highlightly_lineups(lineup_payload)
    venue = raw.get("venue") or {}
    return {
        "fixture": {
            "id": raw.get("id", summary.get("id")),
            "date": iso_date,
            "timestamp": timestamp,
            "status": {"short": highlightly_status_code(status_description)},
            "venue": {"name": plain_text(venue.get("name", ""))},
        },
        "teams": {"home": home, "away": away},
        "goals": {"home": home_score, "away": away_score},
        "score": {"penalty": penalties},
        "league": {"id": str(league_raw.get("id", "")), "name": competition},
        "events": events,
        "lineups": normalized_lineups,
        "state_description": status_description,
    }


def is_highlightly_bayern_match(match: dict[str, Any]) -> bool:
    names = {
        normalized_text((match.get("homeTeam") or {}).get("name", "")),
        normalized_text((match.get("awayTeam") or {}).get("name", "")),
    }
    return bool(names & {
        "bayern munchen",
        "bayern münchen",
        "bayern munich",
        "fc bayern",
        "fc bayern munchen",
        "fc bayern münchen",
    })


def is_allowed_highlightly_competition(
    match: dict[str, Any],
    competitions: list[dict[str, Any]],
) -> bool:
    league_name = normalized_text((match.get("league") or {}).get("name", ""))
    aliases = set()
    for row in competitions:
        aliases.add(normalized_text(row.get("name", "")))
        for alias in row.get("aliases", []):
            aliases.add(normalized_text(alias))
    return league_name in aliases


def get_highlightly_bayern_team_id(
    api_key: str,
    state: dict[str, Any],
) -> int | None:
    cached = state.get("highlightly_team_id")
    if cached:
        try:
            return int(cached)
        except (TypeError, ValueError):
            state.pop("highlightly_team_id", None)

    for name in ("Bayern München", "Bayern Munich", "FC Bayern München"):
        rows = highlightly_get(
            "/teams",
            {"name": name, "type": "club", "limit": 10, "offset": 0},
            api_key,
            state,
        )
        if not isinstance(rows, list):
            continue
        candidates = [
            row for row in rows
            if isinstance(row, dict)
            and normalized_text(row.get("name", "")) in {
                "bayern munchen", "bayern munich", "fc bayern munchen", "fc bayern",
            }
        ]
        if candidates:
            team_id = candidates[0].get("id")
            if team_id is not None:
                state["highlightly_team_id"] = int(team_id)
                write_state(state)
                log.info(
                    "Highlightly: команда «Бавария» найдена, provider team ID=%s.",
                    team_id,
                )
                return int(team_id)

    log.warning("Highlightly не нашёл первую команду «Баварии» в справочнике teams.")
    return None


def highlightly_matches_for_date(
    date_value: str,
    team_id: int,
    api_key: str,
    state: dict[str, Any],
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for side in ("homeTeamId", "awayTeamId"):
        rows = highlightly_get(
            "/matches",
            {
                "date": date_value,
                side: team_id,
                "timezone": TIMEZONE_NAME,
                "limit": 20,
                "offset": 0,
            },
            api_key,
            state,
        )
        if isinstance(rows, list):
            matches.extend(row for row in rows if isinstance(row, dict))
    return matches


def publish_bayern_matches_highlightly(
    state: dict[str, Any],
    token: str,
    chat_id: str,
    api_key: str,
    competitions: list[dict[str, Any]],
    dry_run: bool,
) -> int:
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(ZoneInfo(TIMEZONE_NAME))
    list_interval = max(1, int(os.getenv("MATCH_REFRESH_INTERVAL_HOURS", "4")))
    last_list_poll = state.get("last_match_list_poll_at", "")
    cached_rows = state.get("cached_bayern_fixtures", [])
    refresh_list = not isinstance(cached_rows, list) or not last_list_poll

    if last_list_poll:
        try:
            last_list_dt = datetime.fromisoformat(str(last_list_poll))
            if last_list_dt.tzinfo is None:
                last_list_dt = last_list_dt.replace(tzinfo=timezone.utc)
            refresh_list = refresh_list or now_utc - last_list_dt >= timedelta(hours=list_interval)
        except ValueError:
            refresh_list = True

    if refresh_list:
        provider_team_id = get_highlightly_bayern_team_id(api_key, state)
        if provider_team_id is None:
            return 0

        today = now_local.date()
        dates = [
            (today - timedelta(days=1)).isoformat(),
            today.isoformat(),
            (today + timedelta(days=1)).isoformat(),
        ]

        summaries: dict[str, dict[str, Any]] = {}
        for date_value in dates:
            rows = highlightly_matches_for_date(date_value, provider_team_id, api_key, state)
            for row in rows:
                match_id = str(row.get("id", ""))
                if not match_id:
                    continue
                if not is_highlightly_bayern_match(row):
                    continue
                if not is_allowed_highlightly_competition(row, competitions):
                    continue
                summaries[match_id] = row

        cached_rows = list(summaries.values())
        state["cached_bayern_fixtures"] = cached_rows
        state["last_match_list_poll_at"] = now_utc.isoformat()
        write_state(state)
        log.info("Highlightly: обновлён календарь Bayern, найдено матчей: %d.", len(cached_rows))

    if not cached_rows:
        log.info("Highlightly: в кэше нет матчей Bayern на ближайшие даты.")
        return 0

    seen_results = set(str(x) for x in state.get("seen_fixture_ids", []))
    seen_previews = set(str(x) for x in state.get("seen_preview_fixture_ids", []))
    seen_lineups = set(str(x) for x in state.get("seen_lineup_fixture_ids", []))
    cached_lineups = state.get("cached_lineups", {})
    detail_poll_times = state.get("match_detail_poll_at_by_fixture", {})
    lineup_poll_times = state.get("lineup_poll_at_by_fixture", {})
    detail_interval = max(5, int(os.getenv("MATCH_DETAIL_INTERVAL_MINUTES", "10")))
    max_posts = max(0, int(os.getenv("MAX_MATCH_POSTS_PER_RUN", DEFAULT_MAX_MATCH_POSTS)))
    sent = 0

    def publish(post: str, fixture_id: str, kind: str) -> bool:
        nonlocal sent
        if dry_run:
            print("\n" + "=" * 50 + "\n" + post + "\n")
        else:
            try:
                send_telegram(token, chat_id, post)
            except (requests.RequestException, RuntimeError) as exc:
                log.error("Не подтверждена отправка Bayern %s %s: %s", kind, fixture_id, exc)
                return False
            if kind == "итог":
                state.setdefault("seen_fixture_ids", []).append(fixture_id)
                seen_results.add(fixture_id)
                if state.get("active_bayern_fixture_id") == fixture_id:
                    state["active_bayern_fixture_id"] = ""
            elif kind == "превью":
                state.setdefault("seen_preview_fixture_ids", []).append(fixture_id)
                seen_previews.add(fixture_id)
            elif kind == "состав":
                state.setdefault("seen_lineup_fixture_ids", []).append(fixture_id)
                seen_lineups.add(fixture_id)
            write_state(state)
            log.info("Опубликовано обновление Bayern (%s): %s", kind, fixture_id)
            time.sleep(0.5)
        sent += 1
        return True

    ordered = sorted(
        cached_rows,
        key=lambda row: str(row.get("date", "")),
    )

    for summary in ordered:
        if sent >= max_posts:
            break

        fixture_id = str(summary.get("id", ""))
        if not fixture_id:
            continue

        status = plain_text((summary.get("state") or {}).get("description", "Unknown"))
        date_value = str(summary.get("date", ""))
        try:
            kickoff = datetime.fromisoformat(date_value.replace("Z", "+00:00")).astimezone(
                ZoneInfo(TIMEZONE_NAME)
            )
        except (ValueError, TypeError):
            kickoff = None

        hours_until = (kickoff - now_local).total_seconds() / 3600 if kickoff else 9999
        finished = status in {
            "Finished", "Finished after penalties", "Finished after extra time",
        }
        live_states = {
            "First half", "Half time", "Second half", "Extra time",
            "Break time", "Penalties", "In progress",
        }
        not_started = status in {"Not started", "To be announced"}

        if not_started and kickoff and 0 <= hours_until <= 36 and fixture_id not in seen_previews:
            normalized_preview = normalize_highlightly_match(summary)
            if normalized_preview:
                preview = render_match_preview(normalized_preview, {})
                if preview:
                    if not publish(preview, fixture_id, "превью"):
                        break
                    continue

        # A match close to kickoff becomes active. Its detail endpoint is polled
        # on a separate 10-minute clock; the team schedule itself is only refreshed
        # every four hours to protect the free API quota.
        near_kickoff = kickoff is not None and -3.0 <= hours_until <= 3.0
        active_id = str(state.get("active_bayern_fixture_id", "") or "")
        should_poll_detail = (
            near_kickoff
            or active_id == fixture_id
            or status in live_states
            or (finished and fixture_id not in seen_results)
        )
        if not should_poll_detail:
            continue

        previous_detail_poll = detail_poll_times.get(fixture_id, "")
        if previous_detail_poll:
            try:
                previous_dt = datetime.fromisoformat(str(previous_detail_poll))
                if previous_dt.tzinfo is None:
                    previous_dt = previous_dt.replace(tzinfo=timezone.utc)
                if now_utc - previous_dt < timedelta(minutes=detail_interval):
                    continue
            except ValueError:
                pass

        detail_poll_times[fixture_id] = now_utc.isoformat()
        state["match_detail_poll_at_by_fixture"] = detail_poll_times
        state["active_bayern_fixture_id"] = fixture_id
        detail = highlightly_get(f"/matches/{fixture_id}", {}, api_key, state)
        write_state(state)

        if not isinstance(detail, dict):
            log.warning("Highlightly не вернул подробности Bayern матча %s.", fixture_id)
            continue

        detail_state = plain_text((detail.get("state") or {}).get("description", status))
        summary_for_detail = dict(summary)
        if detail_state:
            summary_for_detail["state"] = detail.get("state") or {"description": detail_state}

        # Keep the cached fixture's state in sync so a completed match is not polled
        # as an upcoming fixture again after its final report has been sent.
        for cached_fixture in state.get("cached_bayern_fixtures", []) or []:
            if str(cached_fixture.get("id", "")) == fixture_id:
                cached_fixture["state"] = detail.get("state") or cached_fixture.get("state", {})
                cached_fixture["homeTeam"] = detail.get("homeTeam") or cached_fixture.get("homeTeam", {})
                cached_fixture["awayTeam"] = detail.get("awayTeam") or cached_fixture.get("awayTeam", {})
                cached_fixture["league"] = detail.get("league") or cached_fixture.get("league", {})
                cached_fixture["date"] = detail.get("date") or cached_fixture.get("date", "")
                break

        normalized_detail = normalize_highlightly_match(summary_for_detail, detail)
        if not normalized_detail:
            continue

        if detail_state in {
            "Finished", "Finished after penalties", "Finished after extra time",
        } and fixture_id not in seen_results:
            lineup_payload = cached_lineups.get(fixture_id)
            if not lineup_payload:
                lineup_payload = highlightly_get(f"/lineups/{fixture_id}", {}, api_key, state)
                if isinstance(lineup_payload, dict):
                    cached_lineups[fixture_id] = lineup_payload
                    state["cached_lineups"] = cached_lineups

            normalized_final = normalize_highlightly_match(
                summary_for_detail,
                detail,
                lineup_payload if isinstance(lineup_payload, dict) else None,
            )
            if not normalized_final:
                continue
            post = render_match_post(normalized_final, {})
            if not post:
                log.warning(
                    "Финальный отчёт Bayern %s пропущен: события голов не совпали со счётом.",
                    fixture_id,
                )
                continue
            if not publish(post, fixture_id, "итог"):
                break
            continue

        if detail_state in live_states:
            state["active_bayern_fixture_id"] = fixture_id
            continue

        if near_kickoff and fixture_id not in seen_lineups:
            previous_lineup_poll = lineup_poll_times.get(fixture_id, "")
            lineup_due = True
            if previous_lineup_poll:
                try:
                    previous_lineup_dt = datetime.fromisoformat(str(previous_lineup_poll))
                    if previous_lineup_dt.tzinfo is None:
                        previous_lineup_dt = previous_lineup_dt.replace(tzinfo=timezone.utc)
                    lineup_due = now_utc - previous_lineup_dt >= timedelta(minutes=detail_interval)
                except ValueError:
                    lineup_due = True

            if lineup_due:
                lineup_poll_times[fixture_id] = now_utc.isoformat()
                state["lineup_poll_at_by_fixture"] = lineup_poll_times
                lineup_payload = highlightly_get(
                    f"/lineups/{fixture_id}", {}, api_key, state
                )
                if isinstance(lineup_payload, dict):
                    cached_lineups[fixture_id] = lineup_payload
                    state["cached_lineups"] = cached_lineups
                    normalized_lineup = normalize_highlightly_match(
                        summary_for_detail,
                        detail,
                        lineup_payload,
                    )
                    if normalized_lineup:
                        lineup_post = render_bayern_lineup_update(normalized_lineup)
                        if lineup_post:
                            if not publish(lineup_post, fixture_id, "состав"):
                                break

        write_state(state)

    log.info(
        "Highlightly Bayern: опубликовано %d обновлений; запросов сегодня %d/%d; расписание обновлялось каждые %d ч.",
        sent,
        int(state.get("highlightly_requests", 0)),
        HIGHLIGHTLY_MAX_REQUESTS_PER_DAY,
        list_interval,
    )
    write_state(state)
    return sent


def run(dry_run: bool = False) -> int:
    sources = load_json(SOURCES_FILE, [])
    people = get_bayern_people()
    competitions = load_json(COMPETITIONS_FILE, [])

    if not isinstance(sources, list) or not sources:
        raise RuntimeError("config/sources.json должен содержать источники «Баварии».")
    if any(not source.get("bayern_only", False) for source in sources):
        raise RuntimeError("Обнаружен источник без обязательного флага bayern_only.")
    if not people.get("people") or int(people.get("team_id", 0)) != BAYERN_TEAM_ID:
        raise RuntimeError("Профиль состава и ID «Баварии» не прошёл проверку.")
    if not competitions:
        raise RuntimeError("Не задан список турниров «Баварии».")

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not dry_run and (not token or not chat_id):
        raise RuntimeError("Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID в GitHub Secrets.")

    state = read_state()
    reset_daily_counters(state)

    if not dry_run:
        configure_channel(token, chat_id, state)

    news_sent = publish_news(sources, state, token, chat_id, people, dry_run)

    highlightly_key = os.getenv("HIGHLIGHTLY_API_KEY", "").strip()
    match_sent = 0
    if highlightly_key:
        match_sent = publish_bayern_matches_highlightly(
            state, token, chat_id, highlightly_key, competitions, dry_run
        )
    else:
        log.warning(
            "Матчевые отчёты пока выключены: добавь бесплатный HIGHLIGHTLY_API_KEY в GitHub Secrets."
        )

    if not dry_run:
        write_state(state)

    log.info(
        "Итог BAYERN: новости %d; матчи и составы %d.",
        news_sent, match_sent,
    )
    return news_sent + match_sent


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Bayern Munich Telegram publisher")
    parser.add_argument("--dry-run", action="store_true", help="показать посты без отправки в Telegram")
    args = parser.parse_args()
    try:
        run(dry_run=args.dry_run)
    except Exception as exc:
        log.exception("Ошибка запуска: %s", exc)
        sys.exit(1)
