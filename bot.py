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
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parent
SOURCES_FILE = ROOT / "config" / "sources.json"
STATE_FILE = ROOT / "data" / "seen.json"
USER_AGENT = "DUNEN-FOOTBALL-Bot/2.0 (+https://github.com/Lolokhoev/Dunen-football-bot)"
TRANSLATE_URL = "https://api.mymemory.translated.net/get"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"

DEFAULT_MAX_AGE_HOURS = 24
DEFAULT_MAX_POSTS = 4
MAX_ITEMS_PER_FEED = 40
MAX_STATE_ITEMS = 2000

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
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def clip_summary(value: str, limit: int = 320) -> str:
    text = plain_text(value)
    if not text:
        return ""
    parts = re.split(r"(?<=[.!?…])\s+", text)
    text = " ".join(parts[:2]).strip()
    if len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")
        text = cut + "…"
    return text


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
            params={"q": original[:900], "langpair": "en|ru"},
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
            log.warning("Перевод не распознан как русский; запись пропущена.")
            return None
        chunks = translated.split("\n", 1)
        translated_title = plain_text(chunks[0]).strip()
        translated_summary = plain_text(chunks[1]).strip() if len(chunks) > 1 else ""
        if not translated_title:
            return None
        return translated_title, clip_summary(translated_summary)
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
    host = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower() or "https", host, path, urlencode(query), ""))


def normalized_title(value: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]+", " ", value.lower()).strip()


def is_duplicate(url: str, title: str, state: dict[str, Any]) -> bool:
    if url and url in state.get("seen_urls", []):
        return True
    candidate = normalized_title(title)
    if not candidate:
        return True
    for old in state.get("seen_titles", []):
        old_norm = normalized_title(str(old))
        if old_norm and SequenceMatcher(None, candidate, old_norm).ratio() >= 0.91:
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


def read_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("seen_urls", [])
            data.setdefault("seen_titles", [])
            data["seen_urls"] = list(dict.fromkeys(str(x) for x in data["seen_urls"] if x))[-MAX_STATE_ITEMS:]
            data["seen_titles"] = list(dict.fromkeys(str(x) for x in data["seen_titles"] if x))[-MAX_STATE_ITEMS:]
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"seen_urls": [], "seen_titles": []}


def write_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state["seen_urls"] = state.get("seen_urls", [])[-MAX_STATE_ITEMS:]
    state["seen_titles"] = state.get("seen_titles", [])[-MAX_STATE_ITEMS:]
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def fetch_source(source: dict[str, Any]) -> list[dict[str, Any]]:
    name = str(source.get("name", "Неизвестный источник"))
    url = str(source.get("url", "")).strip()
    if not url.startswith(("https://", "http://")):
        log.warning("%s: пропуск — некорректный URL ленты.", name)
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

        rows: list[dict[str, Any]] = []
        for entry in parsed.entries[:MAX_ITEMS_PER_FEED]:
            title = plain_text(entry.get("title", ""))
            link = canonical_url(str(entry.get("link", "")))
            published = entry_datetime(entry)
            summary_raw = entry.get("summary", "") or entry.get("description", "")
            if not summary_raw and entry.get("content"):
                content_rows = entry.get("content", [])
                if content_rows:
                    summary_raw = content_rows[0].get("value", "")
            summary = clip_summary(summary_raw)
            if not title or not link or not published:
                continue

            author = plain_text(entry.get("author", ""))
            rows.append({
                "title": title,
                "summary": summary,
                "url": link,
                "published": published,
                "source": name,
                "author": author,
                "language": str(source.get("language", "ru")),
                "source_type": str(source.get("source_type", "media")),
                "region": str(source.get("region", "Мировой футбол")),
                "priority": float(source.get("priority", 1.0)),
            })

        log.info("%s: получено %d записей", name, len(rows))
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
    r"\bline[- ]?ups?\b",
    r"\bfull fixture list\b",
    r"\bmatch schedule\b",
    r"\bhighlights?\b",
    r"\bhow to watch\b",
    r"\bticket information\b",
    r"\bpress conference live\b",
    r"прямая трансляция|текстовая трансляция|смотреть онлайн",
    r"^составы команд|^стартовые составы|^расписание матчей",
    r"^календарь матчей|^результаты матчей за день|^обзор тура",
    r"^где смотреть матч|^как смотреть матч|^билеты на матч",
]


def is_low_quality(item: dict[str, Any]) -> bool:
    # Фильтруем по заголовку: слова в аннотации могут описывать контекст
    # полноценной новости и не должны сами по себе удалять материал.
    title = plain_text(item.get("title", ""))
    if len(title) < 14 or len(title.split()) < 3:
        return True
    if re.search(r"[📺▶️🔴]", title):
        return True
    if any(re.search(pattern, title, flags=re.IGNORECASE) for pattern in LOW_QUALITY_PATTERNS):
        return True
    if re.match(
        r"^(?:новости команд|team news|live blog|live updates|match centre)\b",
        title,
        flags=re.IGNORECASE,
    ):
        return True
    return False


CATEGORY_RULES: list[tuple[str, str]] = [
    (
        "Трансферы",
        r"\btransfer(?:s| window)?\b|\bsign(?:s|ed|ing)?\b|\bloan\b|\bbid\b|\bmove for\b|\bdeal\b|"
        r"трансфер|переход|аренд[аыуе]|подписал|переговоры|предложени[ея]|интересуется|покинет клуб",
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
    (
        "Сборные",
        r"\binternational duty\b|\bnational team\b|\bworld cup\b|\beuro 20\d\d\b|"
        r"сборн[аяыу]|национальн[аяыу] команд|чемпионат мира|евро-?20\d\d",
    ),
    (
        "Матчи",
        r"\b(defeats?|beat|beats|wins?|draws?|scored|goal|hat-trick|final score)\b|"
        r"победил|обыграл|разгромил|проиграл|ничья|забил|гол[ауы]?|сч[её]т матча|матч завершился",
    ),
]


def classify_category(title: str, summary: str = "") -> str:
    text = (plain_text(title) + " " + plain_text(summary)).lower()
    for category, pattern in CATEGORY_RULES:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return category
    return "Главное"


def news_label(item: dict[str, Any]) -> str:
    if item.get("source_type") == "club":
        return "🏟 ОФИЦИАЛЬНЫЙ САЙТ КЛУБА"

    text = (plain_text(item.get("title", "")) + " " + plain_text(item.get("summary", ""))).lower()
    if re.search(r"\b(?:rumou?rs?|rumou?red|speculation|speculative)\b|слухи?|неподтвержд[её]н", text):
        return "⚠️ СЛУХ — НЕ ПОДТВЕРЖДЕНО"
    if re.search(
        r"\b(reportedly|according to|sources say|reports? that|report:)\b|"
        r"по данным|как сообщает|сообщает издание|источники сообщают",
        text,
    ):
        return "📰 ПО ДАННЫМ СМИ"
    return ""


def render_post(item: dict[str, Any]) -> str:
    label = news_label(item)
    category = classify_category(item["title"], item.get("summary", ""))
    lines: list[str] = []
    if label:
        lines.append("<b>" + html.escape(label) + "</b>")
    lines.append("⚽ <b>" + html.escape(item["title"]) + "</b>")
    if item.get("summary"):
        lines.append(html.escape(item["summary"]))
    lines.append("")
    source_label = "Официальный сайт" if item.get("source_type") == "club" else "Источник"
    lines.append(source_label + ": <b>" + html.escape(item["source"]) + "</b>")
    if item.get("author"):
        lines.append("Автор: <b>" + html.escape(item["author"]) + "</b>")
    category_tag = {
        "Трансферы": "#Трансферы",
        "Травмы": "#Травмы",
        "Тренеры": "#Тренеры",
        "Сборные": "#Сборные",
        "Матчи": "#Матчи",
        "Главное": "#Новости",
    }.get(category, "#Новости")
    lines.append("#DUNENFOOTBALL #Футбол " + category_tag)
    return "\n".join(lines)


def send_telegram(token: str, chat_id: str, text: str) -> None:
    # POST намеренно не повторяется автоматически: это защищает от двойной публикации.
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


def prepare_item(item: dict[str, Any]) -> dict[str, Any] | None:
    title = item["title"]
    summary = item["summary"]
    if item.get("language") == "en" and not looks_russian(title + " " + summary):
        translated = translate_to_russian(title, summary)
        if not translated:
            return None
        title, summary = translated
    return {**item, "title": title, "summary": summary}


def run(dry_run: bool = False) -> int:
    with SOURCES_FILE.open("r", encoding="utf-8") as file:
        sources = json.load(file)
    if not isinstance(sources, list) or not sources:
        raise RuntimeError("config/sources.json должен содержать непустой список RSS-источников.")

    all_items: list[dict[str, Any]] = []
    feeds_with_items = 0
    for source in sources:
        rows = fetch_source(source)
        if rows:
            feeds_with_items += 1
            all_items.extend(rows)

    log.info("Источники с материалами: %d из %d.", feeds_with_items, len(sources))
    if not all_items:
        log.warning("В этот запуск RSS-ленты не вернули материалов. Публикаций нет.")
        return 0

    now = datetime.now(timezone.utc)
    max_age = max(1, int(os.getenv("MAX_AGE_HOURS", DEFAULT_MAX_AGE_HOURS)))
    fresh_items = [
        item for item in all_items
        if timedelta(0) <= now - item["published"] <= timedelta(hours=max_age)
    ]
    fresh_items.sort(
        key=lambda item: (
            item["published"],
            float(item.get("priority", 1.0)),
            len(item.get("summary", "")),
        ),
        reverse=True,
    )

    state = read_state()
    max_posts = max(1, int(os.getenv("MAX_POSTS_PER_RUN", DEFAULT_MAX_POSTS)))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not dry_run and (not token or not chat_id):
        raise RuntimeError("Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID в GitHub Secrets.")

    sent = 0
    filtered_count = 0
    duplicate_count = 0
    translation_count = 0

    for raw_item in fresh_items:
        if sent >= max_posts:
            break
        if is_low_quality(raw_item):
            filtered_count += 1
            log.info("Пропущен служебный материал: %s (%s)", raw_item["title"], raw_item["source"])
            continue

        item = prepare_item(raw_item)
        if not item:
            translation_count += 1
            continue
        if is_duplicate(item["url"], item["title"], state):
            duplicate_count += 1
            continue

        post = render_post(item)
        if dry_run:
            print("\n" + "=" * 50 + "\n" + post + "\n")
        else:
            send_telegram(token, chat_id, post)
            log.info("Опубликовано: %s (%s)", item["title"], item["source"])
            state.setdefault("seen_urls", []).append(item["url"])
            state.setdefault("seen_titles", []).append(item["title"])
            write_state(state)
            time.sleep(1)
        sent += 1

    log.info(
        "Итог: опубликовано %d; фильтр качества %d; дубликаты %d; ошибки перевода %d.",
        sent,
        filtered_count,
        duplicate_count,
        translation_count,
    )
    if not dry_run and sent == 0:
        log.info("Новых публикаций нет.")
    return sent


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="DUNEN FOOTBALL RSS publisher")
    parser.add_argument("--dry-run", action="store_true", help="показать посты без отправки в Telegram")
    args = parser.parse_args()
    try:
        run(dry_run=args.dry_run)
    except Exception as exc:
        log.exception("Ошибка запуска: %s", exc)
        sys.exit(1)
