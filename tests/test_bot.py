import json
import unittest
from pathlib import Path

from bot import (
    canonical_url,
    classify_category,
    is_duplicate,
    is_low_quality,
    news_label,
    render_post,
)


class EditorialFilterTests(unittest.TestCase):
    def test_rejects_live_broadcast_card(self):
        item = {
            "title": "Team news: Panathinaikos and Brighton LIVE!",
            "summary": "Follow the match live.",
        }
        self.assertTrue(is_low_quality(item))

    def test_rejects_russian_live_broadcast(self):
        item = {
            "title": "Новости команд «Панатинаикос» и «Брайтон» в прямом эфире",
            "summary": "Текстовая трансляция матча.",
        }
        self.assertTrue(is_low_quality(item))

    def test_keeps_substantive_transfer_news(self):
        item = {
            "title": "Manchester United consider move for midfielder this January",
            "summary": "The club are assessing several options.",
        }
        self.assertFalse(is_low_quality(item))

    def test_keeps_substantive_russian_news(self):
        item = {
            "title": "Дешам опроверг слухи о напряжённых отношениях с Зиданом",
            "summary": "Тренер сборной Франции прокомментировал сообщения СМИ.",
        }
        self.assertFalse(is_low_quality(item))

    def test_summary_live_word_does_not_remove_real_news(self):
        item = {
            "title": "Manchester United appoint new sporting director after review",
            "summary": "The announcement was made during a live press conference.",
        }
        self.assertFalse(is_low_quality(item))


class CategorizationTests(unittest.TestCase):
    def test_detects_transfers(self):
        self.assertEqual(
            classify_category("Chelsea open talks over a permanent transfer for winger"),
            "Трансферы",
        )

    def test_detects_injuries(self):
        self.assertEqual(
            classify_category("Нападающий пропустит матч из-за травмы"),
            "Травмы",
        )

    def test_detects_coach_news(self):
        self.assertEqual(
            classify_category("Клуб объявил об отставке главного тренера"),
            "Тренеры",
        )

    def test_detects_national_teams(self):
        self.assertEqual(
            classify_category("Сборная Франции объявила состав на чемпионат мира"),
            "Сборные",
        )


class AttributionTests(unittest.TestCase):
    def test_explicit_rumor_gets_warning(self):
        item = {"title": "Club linked with striker amid transfer rumours", "summary": ""}
        self.assertIn("СЛУХ", news_label(item))

    def test_official_club_feed_is_not_confused_with_media_report(self):
        item = {
            "title": "Liverpool confirm new contract for academy player",
            "summary": "",
            "source_type": "club",
        }
        self.assertIn("ОФИЦИАЛЬНЫЙ САЙТ КЛУБА", news_label(item))

    def test_post_escapes_html_and_shows_category(self):
        item = {
            "title": "Клуб объявил о трансфере игрока <новость>",
            "summary": "Клуб подтвердил сделку.",
            "source": "Источник & СМИ",
            "source_type": "media",
        }
        post = render_post(item)
        self.assertIn("&lt;новость&gt;", post)
        self.assertIn("Источник &amp; СМИ", post)
        self.assertIn("#Трансферы", post)


class DeduplicationTests(unittest.TestCase):
    def test_canonical_url_removes_tracking_parameters(self):
        self.assertEqual(
            canonical_url("https://www.example.com/story/?utm_source=test&fbclid=123&id=4"),
            "https://example.com/story?id=4",
        )

    def test_seen_url_is_duplicate(self):
        state = {"seen_urls": ["https://example.com/story"], "seen_titles": []}
        self.assertTrue(is_duplicate("https://example.com/story", "A meaningful football headline", state))


class SourceConfigurationTests(unittest.TestCase):
    def test_has_at_least_ten_unique_sources(self):
        path = Path(__file__).resolve().parents[1] / "config" / "sources.json"
        sources = json.loads(path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(sources), 10)
        urls = [source["url"] for source in sources]
        self.assertEqual(len(urls), len(set(urls)))

    def test_each_source_has_required_fields(self):
        path = Path(__file__).resolve().parents[1] / "config" / "sources.json"
        sources = json.loads(path.read_text(encoding="utf-8"))
        for source in sources:
            self.assertTrue(source.get("name"))
            self.assertTrue(source.get("url", "").startswith("https://"))
            self.assertIn(source.get("language"), {"ru", "en"})
            self.assertIn(source.get("source_type"), {"media", "club"})
            self.assertIsInstance(source.get("priority"), (int, float))


if __name__ == "__main__":
    unittest.main()
