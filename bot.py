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
COMPETITIONS_FILE = ROOT / "config" / "match_competitions.json"
STATE_FILE = ROOT / "data" / "seen.json"

USER_AGENT = "DUNEN-FOOTBALL/3.0 (+https://github.com/Lolokhoev/Dunen-football-bot)"
TRANSLATE_URL = "https://api.mymemory.translated.net/get"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
API_FOOTBALL_URL = "https://v3.football.api-sports.io"

DEFAULT_MAX_AGE_HOURS = 36
DEFAULT_MAX_NEWS_POSTS = 2
DEFAULT_MAX_MATCH_POSTS = 4
MAX_ITEMS_PER_FEED = 80
MAX_STATE_ITEMS = 3000
MAX_TELEGRAM_CHARS = 3900
TIMEZONE_NAME = "Europe/Amsterdam"
FINAL_STATUSES = {"FT", "AET", "PEN"}

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("dunen-football")

HTTP = requests.Session()
RETRY = Retry(
    total=2,
    connect=2,
    read=2,
    status=2,
    backoff_factor=0.6,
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


def clean_feed_summary(value: Any) -> tuple[str, bool]:
    raw = plain_text(value)
    if not raw:
        return "", True

    incomplete_markers = (
        "read more",
        "continue reading",
        "read the full story",
        "читать дальше",
        "читайте далее",
        "подробнее",
        "далее",
        "full story",
    )
    was_incomplete = any(marker in raw.lower() for marker in incomplete_markers)
    cleaned = re.sub(
        r"\s*(?:read more|continue reading|read the full story|читать дальше|читайте далее|подробнее|далее)\s*[»›→>]*\s*$",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    if cleaned.endswith(("…", "...")):
        was_incomplete = True
    return cleaned, was_incomplete


def looks_russian(text: str) -> bool:
    letters = [char for char in text if char.isalpha()]
    if not letters:
        return False
    cyrillic = sum("\u0400" <= char <= "\u04ff" for char in letters)
    return cyrillic / len(letters) >= 0.22


def translate_to_russian(title: str, summary: str) -> tuple[str, str] | None:
    original = title + ("\n" + summary if summary else "")
    try:
        response = HTTP.get(
            TRANSLATE_URL,
            params={"q": original[:4500], "langpair": "en|ru"},
            headers={"User-Agent": USER_AGENT},
            timeout=(8, 18),
        )
        response.raise_for_status()
        payload = response.json()
        if int(payload.get("responseStatus", 0)) != 200:
            log.warning("Сервис перевода вернул ошибку: %s", payload.get("responseDetails"))
            return None
        translated = html.unescape(
            str(payload.get("responseData", {}).get("translatedText", ""))
        ).strip()
        if not translated or not looks_russian(translated):
            log.warning("Перевод не распознан как русский; материал пропущен.")
            return None
        chunks = translated.split("\n", 1)
        translated_title = plain_text(chunks[0])
        translated_summary, _ = clean_feed_summary(chunks[1] if len(chunks) > 1 else "")
        if not translated_title:
            return None
        return translated_title, translated_summary
    except (requests.RequestException, ValueError, TypeError) as exc:
        log.warning("Перевод временно недоступен: %s", exc)
        return None


def canonical_url(value: str) -> str:
    if not value:
        return ""
    parts = urlsplit(value.strip())
    query = [
        (key, val)
        for key, val in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
        and key.lower() not in {"fbclid", "gclid", "ocid"}
    ]
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower() or "https", host, path, urlencode(query), ""))


def normalized_title(value: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]+", " ", value.lower()).strip()


EVENT_STOPWORDS = {
    "the", "a", "an", "and", "or", "to", "for", "of", "in", "on", "at", "by", "with",
    "from", "after", "before", "as", "is", "are", "was", "were", "be", "been", "being",
    "has", "have", "had", "will", "would", "could", "should", "may", "might", "can",
    "this", "that", "these", "those", "new", "news", "says", "said", "told", "report",
    "reports", "reportedly", "sources", "source", "according", "club", "team", "player",
    "football", "soccer", "transfer", "transfers", "window", "deal", "bid", "move",
    "interest", "interested", "talks", "wants", "want", "looking", "target", "signing", "open", "selling", "sell", "considering", "consider", "part", "ways",
    "sign", "signs", "signed", "million", "euros", "euro", "pounds", "pound", "munich",
    "и", "в", "во", "на", "к", "ко", "с", "со", "по", "из", "от", "для", "до",
    "за", "при", "над", "под", "о", "об", "обо", "а", "но", "или", "что", "как",
    "это", "этот", "эта", "эти", "его", "её", "их", "они", "он", "она", "мы",
    "клуб", "команда", "игрок", "футболист", "футбол", "новости", "сообщает",
    "сообщил", "сообщили", "пишет", "пишут", "по данным", "трансфер", "переход",
    "переговоры", "сделка", "может", "хочет", "готов", "готовы", "интерес",
    "предложение", "предложил", "предлагает", "подписал", "подписать", "купить",
    "продать", "аренда", "миллионов", "млн", "евро",
}


def event_tokens(title: str) -> set[str]:
    tokens = set(re.findall(r"[a-zа-яё0-9]{3,}", normalized_title(title)))
    return {token for token in tokens if token not in EVENT_STOPWORDS}


DENIAL_MARKERS = (
    "опроверг", "опроверга", "ложь", "вымысел", "не продаёт", "не продает", "не будет продавать", "не выставлен на продажу", "не ведёт переговор", "не ведет переговор",
    "нет переговор", "не заинтересован", "не заинтересована", "отрицает", "отверг",
    "denies", "deny", "denied", "refutes", "refuted", "false report", "no talks",
    "not interested", "not negotiating", "not for sale", "will not sell", "will not be sold", "no sale", "dismissed the report", "rejected the offer",
)
CONFIRMATION_MARKERS = (
    "официально", "подтвердил", "подтвержден", "подтверждает", "подтвердила", "confirm", "confirms", "подписал контракт", "согласовал",
    "завершил переход", "объявил о подписании", "officially", "confirmed", "completes move",
    "completed move", "signed a contract", "agreement reached", "announced the signing",
)


def is_material_update(title: str) -> bool:
    text = plain_text(title).lower()
    return any(marker in text for marker in DENIAL_MARKERS + CONFIRMATION_MARKERS)


def same_event(title: str, old_title: str, category: str) -> bool:
    left = event_tokens(title)
    right = event_tokens(old_title)
    if len(left) < 2 or len(right) < 2:
        return False
    overlap = len(left & right)
    if overlap < 2:
        return False
    containment = overlap / min(len(left), len(right))
    jaccard = overlap / len(left | right)
    if category == "Трансферы":
        return containment >= 0.60 and jaccard >= 0.28
    return overlap >= 3 and containment >= 0.55 and jaccard >= 0.35


def is_duplicate_item(item: dict[str, Any], state: dict[str, Any]) -> bool:
    url = item.get("url", "")
    title = plain_text(item.get("title", ""))
    if url and url in state.get("seen_urls", []):
        return True

    is_update = is_material_update(title)
    category = item.get("category", "Главное")
    official_transfer_update = item.get("source_type") == "club_official" and category == "Трансферы"

    for old_title in state.get("seen_titles", []):
        if SequenceMatcher(None, normalized_title(title), normalized_title(str(old_title))).ratio() >= 0.94:
            if not is_update and not official_transfer_update:
                return True

    for record in state.get("seen_events", []):
        old_title = str(record.get("title", ""))
        if not old_title or not same_event(title, old_title, category):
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


def normal_host(value: str) -> str:
    host = (urlsplit(value).hostname or "").lower().removeprefix("www.")
    return host


def host_allowed(host: str, allowed: list[str]) -> bool:
    host = host.lower().removeprefix("www.")
    return any(host == domain or host.endswith("." + domain) for domain in allowed)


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


def parse_telegram_channel_html(content: bytes, source: dict[str, Any]) -> list[dict[str, Any]]:
    soup = BeautifulSoup(content, "html.parser")
    rows: list[dict[str, Any]] = []
    keywords = [str(x).lower() for x in source.get("include_keywords", [])]
    for node in soup.select(".tgme_widget_message_wrap"):
        text_node = node.select_one(".tgme_widget_message_text")
        date_link = node.select_one("a.tgme_widget_message_date")
        time_node = date_link.select_one("time") if date_link else None
        if not text_node or not date_link or not time_node:
            continue

        published_raw = str(time_node.get("datetime", "")).strip()
        try:
            published = datetime.fromisoformat(published_raw.replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, TypeError):
            continue

        message = "\n".join(
            plain_text(part) for part in text_node.stripped_strings if plain_text(part)
        )
        message = re.sub(r"https?://\S+", "", message)
        message = re.sub(r"\n{3,}", "\n\n", message).strip()
        if len(message) < 70:
            continue

        searchable = message.lower()
        if keywords and not any(keyword in searchable for keyword in keywords):
            continue

        link = canonical_url(str(date_link.get("href", "")))
        if not link:
            post_id = node.get("data-post") or ""
            if post_id:
                link = canonical_url("https://t.me/" + str(post_id))
        if not link:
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
        if len(title) > 160:
            title = title[:157].rsplit(" ", 1)[0].strip() + "…"
        title = re.sub(r"^[^\wА-Яа-яЁё]+", "", title).strip()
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
        })
    log.info("%s: получено %d подходящих публикаций Telegram.", source.get("name"), len(rows))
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


def fetch_source(source: dict[str, Any]) -> list[dict[str, Any]]:
    if source.get("fetcher") == "telegram_public":
        return fetch_telegram_channel(source)

    name = str(source.get("name", "Неизвестный источник"))
    url = str(source.get("url", "")).strip()
    if not url.startswith(("https://", "http://")):
        log.warning("%s: некорректный URL ленты.", name)
        return []

    try:
        response = HTTP.get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            },
            timeout=(8, 20),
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

        for entry in parsed.entries[:MAX_ITEMS_PER_FEED]:
            title = plain_text(entry.get("title", ""))
            link = canonical_url(str(entry.get("link", "")))
            published = entry_datetime(entry)
            if not title or not link or not published:
                continue

            domain = source_domain_from_entry(entry, link)
            if allowed_domains and not host_allowed(domain, allowed_domains):
                rejected_domain += 1
                continue

            summary_raw = entry.get("summary", "") or entry.get("description", "")
            if not summary_raw and entry.get("content"):
                content_rows = entry.get("content", [])
                if content_rows:
                    summary_raw = content_rows[0].get("value", "")
            summary, summary_incomplete = clean_feed_summary(summary_raw)
            if include_keywords:
                searchable = (title + " " + summary).lower()
                if not any(keyword in searchable for keyword in include_keywords):
                    continue

            source_meta = entry.get("source", {}) or {}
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
                "source_type": str(source.get("source_type", "transfer_media")),
                "reporter_label": str(source.get("reporter_label", "")),
                "priority": float(source.get("priority", 1.0)),
                "allowed_domains": allowed_domains,
            })

        log.info(
            "%s: %d материалов; отклонено по домену: %d",
            name, len(rows), rejected_domain,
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
    r"\b(?:shop|store|merchandise|replica kit|training wear|buy now|tickets? on sale|fantasy premier league|fpl focus)\b",
    r"магазин|форма сезона|футболка клуба|билеты в продаже|фэнтези-премьер-лига",
    r"прямая трансляция|текстовая трансляция|смотреть онлайн",
    r"^составы команд|^стартовые составы|^расписание матчей",
    r"^календарь матчей|^результаты матчей за день|^обзор тура",
    r"^где смотреть матч|^как смотреть матч|^билеты на матч",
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
        r"трансфер|переход|аренд[аыуе]|подписал|переговоры|предложени[ея]|интересуется|покинет клуб|контракт|соглашение",
    ),
    (
        "Травмы",
        r"\binjur(?:y|ed|ies)\b|\bruled out\b|\bfitness\b|\breturn from injury\b|"
        r"травм[ауы]|повреждени[ея]|восстановлени[ея]|выбыл из строя|пропустит матч",
    ),
    (
        "Тренеры",
        r"\bmanager\b|\bhead coach\b|\bcoach\b|\bsacked\b|\bappointed\b|\bresigns?\b|"
        r"тренер|главный тренер|уволен|назначен на пост|отставк[аеи]",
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


def allowed_article_candidates(soup: BeautifulSoup, base_url: str, allowed: list[str]) -> list[str]:
    candidates: list[str] = []

    for node in soup.select('link[rel="canonical"], meta[property="og:url"], meta[name="twitter:url"]'):
        raw = node.get("href") or node.get("content") or ""
        absolute = urljoin(base_url, str(raw).strip())
        if absolute.startswith(("https://", "http://")) and host_allowed(normal_host(absolute), allowed):
            candidates.append(absolute)

    for node in soup.select("a[href]"):
        raw = str(node.get("href", "")).strip()
        absolute = urljoin(base_url, raw)
        if absolute.startswith(("https://", "http://")) and host_allowed(normal_host(absolute), allowed):
            candidates.append(absolute)

    # Keep order and avoid fetching the same candidate twice.
    return list(dict.fromkeys(candidates))


def resolve_article_url(item: dict[str, Any]) -> str:
    original_url = str(item.get("url", "")).strip()
    allowed = list(item.get("allowed_domains", []))
    if not original_url:
        return ""

    host = normal_host(original_url)
    if host == "news.google.com":
        try:
            decoded = gnewsdecoder(original_url, timeout=15.0)
        except Exception as exc:
            log.info("Не удалось декодировать ссылку Google News для «%s»: %s", item.get("title"), exc)
            return ""
        if not decoded or not decoded.get("success"):
            log.info("Google News не вернул исходную ссылку для «%s».", item.get("title"))
            return ""
        original_url = str(decoded.get("decoded_url", "")).strip()
        host = normal_host(original_url)

    if allowed and not host_allowed(host, allowed):
        log.info("Исходная статья вне разрешённого домена для «%s»: %s", item.get("title"), host)
        return ""
    return original_url


def extract_article_text(item: dict[str, Any]) -> str:
    try:
        article_url = resolve_article_url(item)
        if not article_url:
            return ""
        response = HTTP.get(
            article_url,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
            timeout=(8, 18),
            allow_redirects=True,
        )
        response.raise_for_status()
        soup = BeautifulSoup(response.content, "html.parser")
        allowed = list(item.get("allowed_domains", []))
        final_domain = normal_host(response.url)

        if allowed and not host_allowed(final_domain, allowed):
            candidates = allowed_article_candidates(soup, response.url, allowed)
            selected_response = None
            selected_soup = None

            for candidate_url in candidates[:8]:
                try:
                    candidate_response = HTTP.get(
                        candidate_url,
                        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
                        timeout=(8, 18),
                        allow_redirects=True,
                    )
                    candidate_response.raise_for_status()
                    if host_allowed(normal_host(candidate_response.url), allowed):
                        selected_response = candidate_response
                        selected_soup = BeautifulSoup(candidate_response.content, "html.parser")
                        break
                except requests.RequestException:
                    continue

            if selected_response is None or selected_soup is None:
                log.info(
                    "Статья не прошла проверку домена: %s (конечный домен: %s)",
                    item.get("title"),
                    final_domain,
                )
                return ""

            response = selected_response
            soup = selected_soup

        jsonld = extract_jsonld_article_body(soup)
        if jsonld:
            return jsonld

        for node in soup.select("script, style, nav, footer, aside, header, form, button, noscript"):
            node.decompose()

        article = soup.find("article")
        if article:
            paragraphs = [
                plain_text(p.get_text(" ", strip=True))
                for p in article.find_all("p")
            ]
        else:
            main = soup.find("main") or soup
            paragraphs = [
                plain_text(p.get_text(" ", strip=True))
                for p in main.find_all("p")
            ]

        blocked_phrases = (
            "accept all cookies", "manage cookies", "subscribe to read",
            "sign in to continue", "you are seeing this message",
            "подпишитесь, чтобы продолжить", "войдите, чтобы продолжить",
        )
        paragraphs = [
            p for p in paragraphs
            if len(p) >= 45
            and not any(marker in p.lower() for marker in blocked_phrases)
            and not re.search(r"^(?:read more|continue reading|читать дальше)\b", p, re.I)
        ]
        body = "\n\n".join(paragraphs).strip()
        if len(body) < 120:
            return ""
        return body
    except (requests.RequestException, ValueError, TypeError) as exc:
        log.info("Полный текст недоступен для материала «%s»: %s", item.get("title"), exc)
        return ""


def article_body_for_post(item: dict[str, Any]) -> str:
    if item.get("telegram_full_post"):
        return plain_text(item.get("summary", ""))
    full_text = extract_article_text(item)
    if full_text:
        return full_text

    # RSS-анонс разрешён только тогда, когда это законченный текст,
    # а не teaser с кнопкой «читать дальше» или оборванным предложением.
    summary = plain_text(item.get("summary", ""))
    if item.get("summary_incomplete") or len(summary) < 120:
        return ""
    if summary.endswith(("…", "...")):
        return ""
    return summary


def render_news_post(item: dict[str, Any], body: str) -> str:
    title_text = plain_text(item["title"])
    body_text = body.strip()
    if body_text.lower().startswith(title_text.lower()):
        body_text = body_text[len(title_text):].lstrip(" \n—–:;,.")
    title = html.escape(title_text)
    content = html.escape(body_text)
    source_type = item.get("source_type", "")
    source = html.escape(str(item.get("source", "")))

    lines = [f"<b>{title}</b>", "", content]
    if source_type == "transfer_insider" and item.get("reporter_label"):
        lines.extend(["", "По информации: <b>" + html.escape(item["reporter_label"]) + "</b>"])
    elif source:
        lines.extend(["", "Источник: <b>" + source + "</b>"])

    message = "\n".join(lines)
    return message if len(message) <= MAX_TELEGRAM_CHARS else ""


def send_telegram(token: str, chat_id: str, text: str) -> None:
    if len(text) > 4096:
        raise ValueError(f"Telegram сообщение превышает лимит ({len(text)} символов).")
    # POST намеренно не повторяется: это исключает двойную публикацию при неясном сетевом сбое.
    response = requests.post(
        TELEGRAM_URL.format(token=token),
        json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=(8, 25),
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError("Telegram API: " + str(payload.get("description", "неизвестная ошибка")))


def read_state() -> dict[str, Any]:
    empty = {
        "seen_urls": [],
        "seen_titles": [],
        "seen_events": [],
        "seen_fixture_ids": [],
    }
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key, value in empty.items():
                data.setdefault(key, value)
            data["seen_urls"] = list(dict.fromkeys(str(x) for x in data["seen_urls"] if x))[-MAX_STATE_ITEMS:]
            data["seen_titles"] = list(dict.fromkeys(str(x) for x in data["seen_titles"] if x))[-MAX_STATE_ITEMS:]
            data["seen_events"] = data["seen_events"][-MAX_STATE_ITEMS:]
            data["seen_fixture_ids"] = list(dict.fromkeys(str(x) for x in data["seen_fixture_ids"]))[-MAX_STATE_ITEMS:]
            return data
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return empty


def write_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    for key in ("seen_urls", "seen_titles", "seen_events", "seen_fixture_ids"):
        state[key] = state.get(key, [])[-MAX_STATE_ITEMS:]
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def remember_news_item(item: dict[str, Any], state: dict[str, Any]) -> None:
    state.setdefault("seen_urls", []).append(item.get("url", ""))
    state.setdefault("seen_titles", []).append(item["title"])
    state.setdefault("seen_events", []).append({
        "title": item["title"],
        "source_type": item.get("source_type", ""),
        "category": item.get("category", "Главное"),
        "published": item.get("published").isoformat() if item.get("published") else "",
    })
    write_state(state)


def prepare_item(item: dict[str, Any]) -> dict[str, Any] | None:
    title = item["title"]
    summary = item["summary"]
    if item.get("language") == "en" and not looks_russian(title + " " + summary):
        translated = translate_to_russian(title, summary)
        if not translated:
            return None
        title, summary = translated
    return {**item, "title": title, "summary": summary}


def interleave_by_source(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    priorities: dict[str, float] = {}
    for item in items:
        source = str(item.get("source", ""))
        grouped.setdefault(source, []).append(item)
        priorities[source] = max(priorities.get(source, 0.0), float(item.get("priority", 1.0)))

    for rows in grouped.values():
        rows.sort(key=lambda row: row["published"], reverse=True)

    source_order = sorted(grouped, key=lambda source: (-priorities[source], source.lower()))
    result: list[dict[str, Any]] = []
    while True:
        added = False
        for source in source_order:
            if grouped[source]:
                result.append(grouped[source].pop(0))
                added = True
        if not added:
            break
    return result


def publish_news(
    sources: list[dict[str, Any]],
    state: dict[str, Any],
    token: str,
    chat_id: str,
    dry_run: bool,
) -> int:
    all_items: list[dict[str, Any]] = []
    for source in sources:
        all_items.extend(fetch_source(source))

    now = datetime.now(timezone.utc)
    max_age = max(1, int(os.getenv("MAX_AGE_HOURS", DEFAULT_MAX_AGE_HOURS)))
    fresh_items = [
        item for item in all_items
        if timedelta(0) <= now - item["published"] <= timedelta(hours=max_age)
    ]
    fresh_items.sort(key=lambda item: item["published"], reverse=True)
    fresh_items = interleave_by_source(fresh_items)

    max_posts = max(0, int(os.getenv("MAX_NEWS_POSTS_PER_RUN", DEFAULT_MAX_NEWS_POSTS)))
    sent = 0
    article_fetches = 0
    seen_duplicate = 0
    rejected_incomplete = 0

    for raw_item in fresh_items:
        if sent >= max_posts or article_fetches >= 12:
            break
        if is_low_quality(raw_item):
            continue

        item = prepare_item(raw_item)
        if not item:
            continue
        item["category"] = classify_category(item["title"], item["summary"])
        if is_duplicate_item(item, state):
            seen_duplicate += 1
            continue

        article_fetches += 1
        body = article_body_for_post(item)
        if not body:
            rejected_incomplete += 1
            log.info("Пропущен неполный анонс: %s (%s)", item["title"], item["source"])
            continue

        post = render_news_post(item, body)
        if not post:
            log.info("Материал длиннее лимита Telegram, пропущен без обрезания: %s", item["title"])
            continue

        if dry_run:
            print("\n" + "=" * 50 + "\n" + post + "\n")
        else:
            try:
                send_telegram(token, chat_id, post)
            except requests.RequestException as exc:
                log.error("Не удалось подтвердить отправку новости «%s»: %s", item["title"], exc)
                break
            remember_news_item(item, state)
            log.info("Опубликована новость: %s (%s)", item["title"], item["source"])
            time.sleep(1)
        sent += 1

    log.info(
        "Новости: опубликовано %d; похожие повторы %d; неполные анонсы %d.",
        sent, seen_duplicate, rejected_incomplete,
    )
    return sent


TEAM_NAMES_RU = {
    "Real Madrid": "Реал Мадрид",
    "Barcelona": "Барселона",
    "FC Barcelona": "Барселона",
    "Bayern Munich": "Бавария",
    "Manchester City": "Манчестер Сити",
    "Manchester United": "Манчестер Юнайтед",
    "Liverpool": "Ливерпуль",
    "Arsenal": "Арсенал",
    "Paris Saint Germain": "ПСЖ",
    "Paris Saint-Germain": "ПСЖ",
    "Juventus": "Ювентус",
    "Inter": "Интер",
    "Inter Milan": "Интер",
    "AC Milan": "Милан",
    "Atletico Madrid": "Атлетико Мадрид",
    "Borussia Dortmund": "Боруссия Дортмунд",
    "Bayer Leverkusen": "Байер Леверкузен",
    "Tottenham": "Тоттенхэм",
    "Chelsea": "Челси",
    "Napoli": "Наполи",
    "Roma": "Рома",
    "Lazio": "Лацио",
    "Monaco": "Монако",
    "Marseille": "Марсель",
    "Newcastle": "Ньюкасл",
    "Aston Villa": "Астон Вилла",
    "Sporting CP": "Спортинг",
    "Benfica": "Бенфика",
    "Porto": "Порту",
    "PSV": "ПСВ",
    "Ajax": "Аякс",
    "Feyenoord": "Фейеноорд",
    "RB Leipzig": "РБ Лейпциг",
    "Eintracht Frankfurt": "Айнтрахт",
    "Bologna": "Болонья",
    "Fiorentina": "Фиорентина",
    "Como": "Комо",
    "Sassuolo": "Сассуоло",
    "Celtic": "Селтик",
    "Rangers": "Рейнджерс",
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
    "not in squad": "не попал в заявку",
}


def team_name_ru(name: str) -> str:
    return TEAM_NAMES_RU.get(name, name)


def minute_label(time_data: dict[str, Any]) -> str:
    elapsed = time_data.get("elapsed")
    extra = time_data.get("extra")
    if elapsed is None:
        return ""
    if extra:
        return f"{elapsed}+{extra}′"
    return f"{elapsed}′"


def render_goal_events(events: list[dict[str, Any]], expected_goals: int) -> list[str] | None:
    goal_events = [
        event for event in events
        if str(event.get("type", "")).lower() == "goal"
        and "missed penalty" not in str(event.get("detail", "")).lower()
        and "shootout" not in str(event.get("comments", "")).lower()
        and "shootout" not in str(event.get("detail", "")).lower()
    ]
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
        scorer = plain_text(player.get("name", ""))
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
            line += f" — голевая передача: {assist_name}"
        lines.append(line)
    return lines


def lineup_lines(lineups: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for lineup in lineups or []:
        team = team_name_ru(str((lineup.get("team") or {}).get("name", "Команда")))
        starters = [
            plain_text((row.get("player") or {}).get("name", ""))
            for row in lineup.get("startXI", [])
        ]
        substitutes = [
            plain_text((row.get("player") or {}).get("name", ""))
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


def injury_lines(injuries: list[dict[str, Any]]) -> list[str]:
    missing: list[str] = []
    doubtful: list[str] = []
    for row in injuries:
        player = row.get("player") or {}
        team = row.get("team") or {}
        name = plain_text(player.get("name", ""))
        team_name = team_name_ru(plain_text(team.get("name", "")))
        reason = plain_text(player.get("reason", "")).lower()
        reason_ru = INJURY_REASONS_RU.get(reason)
        suffix = f" ({reason_ru})" if reason_ru else ""
        entry = name + (f", {team_name}" if team_name else "") + suffix
        player_type = str(player.get("type", "")).lower()
        if "missing" in player_type:
            missing.append(entry)
        elif "questionable" in player_type:
            doubtful.append(entry)

    lines: list[str] = []
    if missing:
        lines.append("Не сыграют: " + "; ".join(missing[:8]))
    if doubtful:
        lines.append("Под вопросом: " + "; ".join(doubtful[:8]))
    return lines


def render_match_post(match: dict[str, Any], competition_names: dict[str, str], injuries: list[dict[str, Any]] | None = None) -> str | None:
    fixture = match.get("fixture") or {}
    teams = match.get("teams") or {}
    home = teams.get("home") or {}
    away = teams.get("away") or {}
    goals = match.get("goals") or {}
    home_score = goals.get("home")
    away_score = goals.get("away")
    if home_score is None or away_score is None or not home.get("name") or not away.get("name"):
        return None

    events = match.get("events") or []
    home_id = (home or {}).get("id")
    away_id = (away or {}).get("id")
    home_raw_name = str(home.get("name", ""))
    away_raw_name = str(away.get("name", ""))
    goal_events = [
        event for event in events
        if str(event.get("type", "")).lower() == "goal"
        and "missed penalty" not in str(event.get("detail", "")).lower()
        and "shootout" not in str(event.get("comments", "")).lower()
        and "shootout" not in str(event.get("detail", "")).lower()
    ]

    home_event_count = 0
    away_event_count = 0
    for event in goal_events:
        event_team = event.get("team") or {}
        event_team_id = event_team.get("id")
        event_team_name = str(event_team.get("name", ""))
        if home_id is not None and event_team_id is not None:
            if event_team_id == home_id:
                home_event_count += 1
            elif event_team_id == away_id:
                away_event_count += 1
            else:
                return None
        elif event_team_name:
            if event_team_name == home_raw_name:
                home_event_count += 1
            elif event_team_name == away_raw_name:
                away_event_count += 1
            else:
                return None
        else:
            return None

    if home_event_count != int(home_score) or away_event_count != int(away_score):
        return None

    expected_goals = int(home_score) + int(away_score)
    goal_lines = render_goal_events(events, expected_goals)
    if goal_lines is None:
        return None

    home_name = team_name_ru(str(home["name"]))
    away_name = team_name_ru(str(away["name"]))
    league = match.get("league") or {}
    competition = competition_names.get(str(league.get("id")), plain_text(league.get("name", "")))
    status = str((fixture.get("status") or {}).get("short", "FT"))
    status_label = {
        "FT": "Завершён",
        "AET": "Завершён после дополнительного времени",
        "PEN": "Завершён по пенальти",
    }.get(status, "Завершён")

    lines = [
        f"<b>{html.escape(home_name)} {home_score}-{away_score} {html.escape(away_name)}</b>",
        "",
        html.escape(competition + " · " + status_label),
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
            f"Серия пенальти: {home_name} {penalties['home']}:{penalties['away']} {away_name}"
        )

    explicit_motm = match.get("player_of_match") or match.get("playerOfMatch")
    if isinstance(explicit_motm, dict) and explicit_motm.get("name"):
        lines.extend(["", "Игрок матча: " + html.escape(str(explicit_motm["name"]))])
    elif isinstance(explicit_motm, str) and explicit_motm.strip():
        lines.extend(["", "Игрок матча: " + html.escape(explicit_motm.strip())])

    squads = lineup_lines(match.get("lineups") or [])
    if squads:
        lines.extend(["", "Составы:"])
        lines.extend(html.escape(line) for line in squads)

    absences = injury_lines(injuries or [])
    if absences:
        lines.extend(["", "Недоступные игроки:"])
        lines.extend(html.escape(line) for line in absences)

    message = "\n".join(lines)
    if len(message) > MAX_TELEGRAM_CHARS:
        # Keep the score, full goal list and starting XIs. Omit substitute lists first.
        compact = [
            f"<b>{html.escape(home_name)} {home_score}-{away_score} {html.escape(away_name)}</b>",
            "",
            html.escape(competition + " · " + status_label),
        ]
        if goal_lines:
            compact.extend(["", "Голы:"])
            compact.extend(html.escape(line) for line in goal_lines)
        for lineup in match.get("lineups") or []:
            team = team_name_ru(str((lineup.get("team") or {}).get("name", "Команда")))
            starters = [
                plain_text((row.get("player") or {}).get("name", ""))
                for row in lineup.get("startXI", [])
            ]
            starters = [name for name in starters if name]
            if starters:
                compact.extend(["", html.escape(team + ": " + ", ".join(starters))])
        compact.extend(html.escape(line) for line in absences)
        message = "\n".join(compact)

    return message if len(message) <= MAX_TELEGRAM_CHARS else None


def api_football_get(endpoint: str, params: dict[str, Any], api_key: str) -> list[dict[str, Any]] | None:
    try:
        response = HTTP.get(
            API_FOOTBALL_URL + endpoint,
            params=params,
            headers={"x-apisports-key": api_key, "User-Agent": USER_AGENT},
            timeout=(8, 20),
        )
        response.raise_for_status()
        payload = response.json()
        errors = payload.get("errors")
        if errors:
            log.warning("API-Football %s вернул ошибку: %s", endpoint, errors)
            return None
        remaining = response.headers.get("x-ratelimit-requests-remaining")
        if remaining is not None:
            log.info("API-Football: осталось запросов на сегодня: %s", remaining)
        rows = payload.get("response", [])
        return rows if isinstance(rows, list) else None
    except (requests.RequestException, ValueError, TypeError) as exc:
        log.warning("API-Football %s недоступен: %s", endpoint, exc)
        return None


def publish_match_results(
    state: dict[str, Any],
    token: str,
    chat_id: str,
    api_key: str,
    dry_run: bool,
) -> int:
    try:
        with COMPETITIONS_FILE.open("r", encoding="utf-8") as file:
            competitions = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        log.error("Не удалось открыть список турниров: %s", exc)
        return 0

    competition_names = {str(row["id"]): str(row["name"]) for row in competitions}
    today = datetime.now(ZoneInfo(TIMEZONE_NAME)).date().isoformat()
    fixtures = api_football_get(
        "/fixtures",
        {"date": today, "timezone": TIMEZONE_NAME},
        api_key,
    )
    if fixtures is None:
        return 0

    seen_ids = set(str(value) for value in state.get("seen_fixture_ids", []))
    allowed_ids = set(competition_names)
    candidates: list[dict[str, Any]] = []

    for row in fixtures:
        fixture = row.get("fixture") or {}
        league = row.get("league") or {}
        status = str((fixture.get("status") or {}).get("short", ""))
        fixture_id = str(fixture.get("id", ""))
        if (
            fixture_id
            and fixture_id not in seen_ids
            and str(league.get("id")) in allowed_ids
            and status in FINAL_STATUSES
        ):
            candidates.append(row)

    candidates.sort(key=lambda row: (row.get("fixture") or {}).get("timestamp", 0))
    max_posts = max(0, int(os.getenv("MAX_MATCH_POSTS_PER_RUN", DEFAULT_MAX_MATCH_POSTS)))
    selected = candidates[:max_posts]
    if not selected:
        log.info("Завершённых новых матчей для публикации нет.")
        return 0

    ids = [str((row.get("fixture") or {}).get("id")) for row in selected]
    details = api_football_get("/fixtures", {"ids": "-".join(ids)}, api_key)
    if details is None:
        return 0
    injuries_rows = api_football_get("/injuries", {"ids": "-".join(ids)}, api_key)
    injuries_by_fixture: dict[str, list[dict[str, Any]]] = {}
    for injury in injuries_rows or []:
        fixture_id = str((injury.get("fixture") or {}).get("id", ""))
        injuries_by_fixture.setdefault(fixture_id, []).append(injury)

    sent = 0
    for match in details:
        fixture_id = str((match.get("fixture") or {}).get("id", ""))
        if not fixture_id or fixture_id in seen_ids:
            continue
        post = render_match_post(
            match,
            competition_names,
            injuries_by_fixture.get(fixture_id, []),
        )
        if not post:
            log.warning(
                "Матч %s пропущен: данные о голах неполные или не прошли проверку.",
                fixture_id,
            )
            continue

        if dry_run:
            print("\n" + "=" * 50 + "\n" + post + "\n")
        else:
            try:
                send_telegram(token, chat_id, post)
            except requests.RequestException as exc:
                log.error("Не удалось подтвердить отправку результата %s: %s", fixture_id, exc)
                break
            state.setdefault("seen_fixture_ids", []).append(fixture_id)
            write_state(state)
            log.info("Опубликован итог матча: %s", fixture_id)
            time.sleep(1)
        seen_ids.add(fixture_id)
        sent += 1

    log.info("Результаты матчей: опубликовано %d.", sent)
    return sent


def run(dry_run: bool = False) -> int:
    with SOURCES_FILE.open("r", encoding="utf-8") as file:
        sources = json.load(file)
    if not isinstance(sources, list) or not sources:
        raise RuntimeError("config/sources.json должен содержать непустой список источников.")

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not dry_run and (not token or not chat_id):
        raise RuntimeError("Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID в GitHub Secrets.")

    state = read_state()
    news_sent = publish_news(sources, state, token, chat_id, dry_run)

    api_key = os.getenv("API_FOOTBALL_KEY", "").strip()
    match_sent = 0
    if api_key:
        match_sent = publish_match_results(state, token, chat_id, api_key, dry_run)
    else:
        log.warning(
            "Результаты матчей выключены: добавьте бесплатный API_FOOTBALL_KEY в GitHub Secrets."
        )

    log.info(
        "Итог запуска: новости %d; результаты матчей %d.",
        news_sent,
        match_sent,
    )
    return news_sent + match_sent


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="DUNEN FOOTBALL publisher")
    parser.add_argument("--dry-run", action="store_true", help="показать посты без отправки в Telegram")
    args = parser.parse_args()
    try:
        run(dry_run=args.dry_run)
    except Exception as exc:
        log.exception("Ошибка запуска: %s", exc)
        sys.exit(1)
