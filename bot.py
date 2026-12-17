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

ROOT = Path(__file__).resolve().parent
SOURCES_FILE = ROOT / "config" / "sources.json"
STATE_FILE = ROOT / "data" / "seen.json"
USER_AGENT = "DUNEN-FOOTBALL-Bot/1.0 (+https://github.com/Lolokhoev/Dunen-football-bot)"
TRANSLATE_URL = "https://api.mymemory.translated.net/get"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
DEFAULT_MAX_AGE_HOURS = 36
DEFAULT_MAX_POSTS = 3

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("dunen-football")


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
    text = re.sub(r"\s+", " ", text).strip()
    return text


def clip_summary(value: str, limit: int = 320) -> str:
    text = plain_text(value)
    if not text:
        return ""
    # RSS-анонс, а не полный текст статьи: оставляем максимум две фразы.
    parts = re.split(r"(?<=[.!?…])\s+", text)
    text = " ".join(parts[:2]).strip()
    if len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")
        text = cut + "…"
    return text


def looks_russian(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    cyrillic = sum("\u0400" <= c <= "\u04ff" for c in letters)
    return cyrillic / len(letters) >= 0.22


def translate_to_russian(title: str, summary: str) -> tuple[str, str] | None:
    original = title + ("\n" + summary if summary else "")
    try:
        response = requests.get(
            TRANSLATE_URL,
            params={"q": original[:900], "langpair": "en|ru"},
            headers={"User-Agent": USER_AGENT},
            timeout=18,
        )
        response.raise_for_status()
        payload = response.json()
        if int(payload.get("responseStatus", 0)) != 200:
            log.warning("Сервис перевода вернул ошибку: %s", payload.get("responseDetails"))
            return None
        translated = html.unescape(str(payload.get("responseData", {}).get("translatedText", ""))).strip()
        if not translated or not looks_russian(translated):
            log.warning("Перевод не распознан как русский; новость пропущена.")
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
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid", "ocid"}]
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
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"seen_urls": [], "seen_titles": []}


def write_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state["seen_urls"] = state.get("seen_urls", [])[-1500:]
    state["seen_titles"] = state.get("seen_titles", [])[-1500:]
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def fetch_source(source: dict[str, str]) -> list[dict[str, Any]]:
    name = source["name"]
    url = source["url"]
    try:
        response = requests.get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml, */*"},
            timeout=22,
        )
        response.raise_for_status()
        parsed = feedparser.parse(response.content)
        if parsed.bozo and not parsed.entries:
            log.warning("%s: RSS не удалось разобрать: %s", name, parsed.bozo_exception)
            return []
        rows: list[dict[str, Any]] = []
        for entry in parsed.entries[:30]:
            title = plain_text(entry.get("title", ""))
            link = canonical_url(str(entry.get("link", "")))
            published = entry_datetime(entry)
            summary = clip_summary(entry.get("summary", "") or entry.get("description", ""))
            if not title or not link or not published:
                continue
            rows.append({
                "title": title,
                "summary": summary,
                "url": link,
                "published": published,
                "source": name,
                "language": source.get("language", "ru"),
            })
        log.info("%s: получено %d записей", name, len(rows))
        return rows
    except requests.RequestException as exc:
        log.warning("%s: RSS временно недоступен: %s", name, exc)
        return []


def news_label(title: str, summary: str) -> str:
    text = (title + " " + summary).lower()
    if re.search(r"\b(rumou?r|rumoured|слух|слухи)\b", text):
        return "⚠️ СЛУХ"
    if re.search(r"\b(reportedly|according to|sources say|reports that)\b", text) or \
       any(marker in text for marker in ("по данным", "как сообщает", "сообщает издание")):
        return "📰 ПО ДАННЫМ СМИ"
    return ""


LOW_QUALITY_PATTERNS = [
    r"\blive(?: stream| coverage| updates?)?\b",
    r"\bwatch (?:live|now|the )",
    r"\bmatch (?:centre|center|tracker)\b",
    r"\bteam news\b",
    r"\bconfirmed line[- ]?ups?\b",
    r"\bline[- ]?ups?\b",
    r"\bfixtures?\b",
    r"\bhighlights?\b",
    r"\bpress conference live\b",
    r"в прямом эфире|прямая трансляция|смотреть онлайн|текстовая трансляция",
    r"составы команд|стартовые составы|предматчевый расклад|расписание матчей",
    r"календарь матчей|результаты матчей за день|обзор тура",
]


def is_low_quality(item: dict[str, Any]) -> bool:
    title = plain_text(item.get("title", ""))
    summary = plain_text(item.get("summary", ""))
    combined = (title + " " + summary).lower()
    if len(title) < 18 or len(title.split()) < 4:
        return True
    if re.search(r"[📺▶️🔴]", title):
        return True
    if any(re.search(pattern, combined, flags=re.IGNORECASE) for pattern in LOW_QUALITY_PATTERNS):
        return True
    if re.match(r"^(?:новости команд|team news|live blog|live updates)\b", title, flags=re.IGNORECASE):
        return True
    return False


def render_post(item: dict[str, Any]) -> str:
    label = news_label(item["title"], item["summary"])
    lines: list[str] = []
    if label:
        lines.append(f"<b>{label}</b>")
    lines.append("⚽ <b>" + html.escape(item["title"]) + "</b>")
    if item["summary"]:
        lines.append(html.escape(item["summary"]))
    lines.append("")
    lines.append("Источник: <b>" + html.escape(item["source"]) + "</b>")
    lines.append("#DUNENFOOTBALL #Футбол")
    return "\n".join(lines)


def send_telegram(token: str, chat_id: str, text: str) -> None:
    response = requests.post(
        TELEGRAM_URL.format(token=token),
        json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=25,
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

    all_items: list[dict[str, Any]] = []
    for source in sources:
        all_items.extend(fetch_source(source))

    if not all_items:
        raise RuntimeError("Не удалось получить новости ни из одной RSS-ленты.")

    now = datetime.now(timezone.utc)
    max_age = int(os.getenv("MAX_AGE_HOURS", DEFAULT_MAX_AGE_HOURS))
    all_items = [
        item for item in all_items
        if timedelta(0) <= now - item["published"] <= timedelta(hours=max_age)
    ]
    all_items.sort(key=lambda item: item["published"], reverse=True)

    state = read_state()
    max_posts = max(1, int(os.getenv("MAX_POSTS_PER_RUN", DEFAULT_MAX_POSTS)))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not dry_run and (not token or not chat_id):
        raise RuntimeError("Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID в GitHub Secrets.")

    sent = 0
    filtered_count = 0
    for raw_item in all_items:
        if sent >= max_posts:
            break
        if is_low_quality(raw_item):
            filtered_count += 1
            log.info("Пропущен неинформативный материал: %s (%s)", raw_item["title"], raw_item["source"])
            continue
        item = prepare_item(raw_item)
        if not item:
            continue
        if is_duplicate(item["url"], item["title"], state):
            continue

        post = render_post(item)
        if dry_run:
            print("\n" + "=" * 50 + "\n" + post + "\n")
        else:
            send_telegram(token, chat_id, post)
            log.info("Опубликовано: %s (%s)", item["title"], item["source"])
            # Сохраняем после каждой успешной отправки, чтобы не повторить её при сбое.
            state.setdefault("seen_urls", []).append(item["url"])
            state.setdefault("seen_titles", []).append(item["title"])
            write_state(state)
            time.sleep(1)
        sent += 1

    log.info("Фильтр качества: пропущено %d материалов.", filtered_count)
    log.info("%s: %d новостей.", "Тестовый просмотр" if dry_run else "Готово", sent)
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
