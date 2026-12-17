import json
import unittest
from pathlib import Path

from bot import (
    clean_feed_summary,
    allowed_article_candidates,
    is_low_quality,
    host_allowed,
    parse_telegram_channel_html,
    source_display_name,
    is_duplicate_item,
    render_match_post,
    render_news_post,
    same_event,
    resolve_article_url,
    interleave_by_source,
)


class TelegramInsiderFeedTests(unittest.TestCase):
    def test_extracts_only_transfer_posts_without_urls(self):
        html = """
        <div class="tgme_widget_message_wrap" data-post="FabrizioRomanoTG/10">
          <div class="tgme_widget_message">
            <div class="tgme_widget_message_text" dir="auto">
              🚨 Club have reached an agreement with the player.<br>
              Medical tests are scheduled and the deal is now at final stages.
              https://example.com/story
            </div>
            <a class="tgme_widget_message_date" href="https://t.me/FabrizioRomanoTG/10">
              <time datetime="2026-12-17T18:00:00+00:00"></time>
            </a>
          </div>
        </div>
        <div class="tgme_widget_message_wrap" data-post="FabrizioRomanoTG/11">
          <div class="tgme_widget_message">
            <div class="tgme_widget_message_text" dir="auto">
              Good morning everyone. Enjoy your day and stay positive.
            </div>
            <a class="tgme_widget_message_date" href="https://t.me/FabrizioRomanoTG/11">
              <time datetime="2026-12-17T17:00:00+00:00"></time>
            </a>
          </div>
        </div>
        """.encode("utf-8")
        source = {
            "name": "Fabrizio Romano",
            "reporter_label": "Фабрицио Романо",
            "language": "en",
            "include_keywords": ["agreement", "transfer", "deal"],
        }
        rows = parse_telegram_channel_html(html, source)
        self.assertEqual(len(rows), 1)
        self.assertIn("agreement", rows[0]["title"])
        self.assertIn("deal", rows[0]["summary"])
        self.assertNotIn("https://", rows[0]["summary"])
        self.assertEqual(rows[0]["source_type"], "transfer_insider")
        self.assertTrue(rows[0]["telegram_full_post"])


class FeedCleaningTests(unittest.TestCase):
    def test_read_more_is_removed_and_marked_incomplete(self):
        text, incomplete = clean_feed_summary("The club announced a new deal. Read more →")
        self.assertEqual(text, "The club announced a new deal.")
        self.assertTrue(incomplete)

    def test_complete_summary_is_retained(self):
        text, incomplete = clean_feed_summary("The club confirmed a new contract. The player signed for three years.")
        self.assertFalse(incomplete)
        self.assertIn("three years", text)

    def test_ellipsis_is_marked_incomplete(self):
        _, incomplete = clean_feed_summary("The club announced that the player will...")
        self.assertTrue(incomplete)

    def test_rejects_merchandise_and_fantasy_club_posts(self):
        self.assertTrue(is_low_quality({"title": "Arsenal store launches new training wear for fans"}))
        self.assertTrue(is_low_quality({"title": "FPL Focus: How to plan the festive fixtures"}))


class SourceFilteringTests(unittest.TestCase):
    def test_domain_allowlist_accepts_official_subdomain(self):
        self.assertTrue(host_allowed("www.realmadrid.com", ["realmadrid.com"]))

    def test_domain_allowlist_rejects_unrelated_domain(self):
        self.assertFalse(host_allowed("example.com", ["realmadrid.com"]))


    def test_google_news_link_is_decoded_and_domain_checked(self):
        from unittest.mock import patch
        item = {
            "url": "https://news.google.com/rss/articles/CBMiTest?oc=5",
            "allowed_domains": ["realmadrid.com"],
            "title": "Official club story",
        }
        with patch("bot.gnewsdecoder", return_value={
            "success": True,
            "decoded_url": "https://www.realmadrid.com/news/story",
        }) as decoder:
            self.assertEqual(
                resolve_article_url(item),
                "https://www.realmadrid.com/news/story",
            )
            decoder.assert_called_once()

    def test_google_news_decoder_rejects_non_club_domains(self):
        from unittest.mock import patch
        item = {
            "url": "https://news.google.com/rss/articles/CBMiTest?oc=5",
            "allowed_domains": ["realmadrid.com"],
            "title": "Official club story",
        }
        with patch("bot.gnewsdecoder", return_value={
            "success": True,
            "decoded_url": "https://example.com/fake",
        }):
            self.assertEqual(resolve_article_url(item), "")

    def test_relative_canonical_url_resolves_to_allowed_club_domain(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(
            '<link rel="canonical" href="/news/story"><a href="https://attacker.example/post">bad</a>',
            "html.parser",
        )
        self.assertEqual(
            allowed_article_candidates(soup, "https://www.realmadrid.com/en/news/", ["realmadrid.com"]),
            ["https://www.realmadrid.com/news/story"],
        )

    def test_official_subdomain_gets_club_name(self):
        source = {"name": "Official clubs", "domain_labels": {"realmadrid.com": "Официальный сайт «Реал Мадрид»"}}
        self.assertEqual(source_display_name(source, "news.realmadrid.com"), "Официальный сайт «Реал Мадрид»")

    def test_source_configuration_is_curated(self):
        root = Path(__file__).resolve().parents[1]
        sources = json.loads((root / "config" / "sources.json").read_text(encoding="utf-8"))
        self.assertEqual(len(sources), 5)
        club = sources[0]
        self.assertEqual(club["source_type"], "club_official")
        self.assertGreaterEqual(len(club["allowed_domains"]), 8)
        self.assertIn("realmadrid.com", club["allowed_domains"])
        self.assertIn("fcbarcelona.com", club["allowed_domains"])
        self.assertTrue(any(s["source_type"] == "transfer_insider" for s in sources))
        self.assertTrue(any(s["source_type"] == "transfer_media" for s in sources))

    def test_match_competitions_are_configured(self):
        root = Path(__file__).resolve().parents[1]
        competitions = json.loads(
            (root / "config" / "match_competitions.json").read_text(encoding="utf-8")
        )
        ids = {int(row["id"]) for row in competitions}
        self.assertTrue({1, 2, 3, 39, 61, 78, 135, 140, 848}.issubset(ids))


class DeduplicationTests(unittest.TestCase):
    def test_contract_renewal_is_classified_as_transfer(self):
        from bot import classify_category
        self.assertEqual(classify_category("Bayern Munich confirm new contract for Karl"), "Трансферы")

    def test_paraphrased_transfer_story_is_same_event(self):
        self.assertTrue(
            same_event(
                "Bayern Munich open to selling Karl for 60 million euros",
                "Bayern could part ways with Karl for 60m",
                "Трансферы",
            )
        )

    def test_different_player_is_not_same_transfer_event(self):
        self.assertFalse(
            same_event(
                "Bayern Munich open to selling Karl for 60 million euros",
                "Bayern Munich open to selling Musiala for 60 million euros",
                "Трансферы",
            )
        )

    def test_material_refutation_can_be_published_as_update(self):
        state = {
            "seen_urls": [],
            "seen_titles": ["Bayern Munich are considering selling Karl"],
            "seen_events": [
                {
                    "title": "Bayern Munich are considering selling Karl",
                    "source_type": "transfer_insider",
                    "category": "Трансферы",
                }
            ],
        }
        item = {
            "url": "https://example.com/refutation",
            "title": "Bayern опроверг информацию о продаже Карла",
            "category": "Трансферы",
            "source_type": "transfer_media",
        }
        self.assertFalse(is_duplicate_item(item, state))


    def test_official_club_transfer_confirmation_can_update_rumor(self):
        state = {
            "seen_urls": [],
            "seen_titles": ["Bayern could part ways with Karl for 60m"],
            "seen_events": [
                {
                    "title": "Bayern could part ways with Karl for 60m",
                    "source_type": "transfer_insider",
                    "category": "Трансферы",
                }
            ],
        }
        item = {
            "url": "https://fcbayern.com/official-confirmation",
            "title": "Bayern Munich officially confirm new contract for Karl",
            "category": "Трансферы",
            "source_type": "club_official",
        }
        self.assertFalse(is_duplicate_item(item, state))

    def test_same_url_is_always_duplicate(self):
        state = {
            "seen_urls": ["https://example.com/story"],
            "seen_titles": [],
            "seen_events": [],
        }
        item = {
            "url": "https://example.com/story",
            "title": "Bayern have confirmed a transfer",
            "category": "Трансферы",
            "source_type": "club_official",
        }
        self.assertTrue(is_duplicate_item(item, state))



class SourceFairnessTests(unittest.TestCase):
    def test_interleaves_sources_instead_of_exhausting_one_feed(self):
        from datetime import datetime, timezone
        stamp = datetime(2026, 12, 17, tzinfo=timezone.utc)
        items = [
            {"source": "Club A", "priority": 1.0, "published": stamp, "title": "A1"},
            {"source": "Club A", "priority": 1.0, "published": stamp, "title": "A2"},
            {"source": "Club A", "priority": 1.0, "published": stamp, "title": "A3"},
            {"source": "Insider", "priority": 1.4, "published": stamp, "title": "I1"},
            {"source": "Insider", "priority": 1.4, "published": stamp, "title": "I2"},
            {"source": "Romano", "priority": 1.35, "published": stamp, "title": "R1"},
        ]
        ordered = interleave_by_source(items)
        self.assertEqual(
            [item["title"] for item in ordered[:3]],
            ["I1", "R1", "A1"],
        )
        self.assertEqual(len(ordered), len(items))


class NewsRenderingTests(unittest.TestCase):
    def test_news_post_has_clean_title_body_and_attribution(self):
        item = {
            "title": "Реал Мадрид объявил о продлении контракта",
            "source": "Официальный сайт «Реал Мадрид»",
            "source_type": "club_official",
        }
        post = render_news_post(item, "Клуб подтвердил новое соглашение с футболистом.")
        self.assertIn("<b>Реал Мадрид объявил о продлении контракта</b>", post)
        self.assertIn("\n\nКлуб подтвердил", post)
        self.assertIn("Источник: <b>Официальный сайт", post)
        self.assertNotIn("#", post)
        self.assertNotIn("Читать дальше", post)
        self.assertNotIn("https://", post)

    def test_transfer_insider_attribution_is_named_without_link(self):
        item = {
            "title": "Manchester City are interested in midfielder",
            "source": "Дэвид Орнштейн — The Athletic",
            "source_type": "transfer_insider",
            "reporter_label": "Дэвид Орнштейн",
        }
        post = render_news_post(item, "Клуб рассматривает возможность трансфера игрока.")
        self.assertIn("По информации: <b>Дэвид Орнштейн</b>", post)
        self.assertNotIn("https://", post)


class MatchRenderingTests(unittest.TestCase):
    def sample_match(self):
        return {
            "fixture": {"id": 123, "status": {"short": "FT"}},
            "league": {"id": 140, "name": "La Liga"},
            "teams": {
                "home": {"name": "Barcelona"},
                "away": {"name": "Real Madrid"},
            },
            "goals": {"home": 1, "away": 2},
            "score": {"penalty": {"home": None, "away": None}},
            "events": [
                {
                    "time": {"elapsed": 25, "extra": None},
                    "type": "Goal",
                    "detail": "Normal Goal",
                    "team": {"name": "Barcelona"},
                    "player": {"name": "Robert Lewandowski"},
                    "assist": {"name": "Lamine Yamal"},
                },
                {
                    "time": {"elapsed": 54, "extra": None},
                    "type": "Goal",
                    "detail": "Normal Goal",
                    "team": {"name": "Real Madrid"},
                    "player": {"name": "Vinicius Junior"},
                    "assist": {"name": "Jude Bellingham"},
                },
                {
                    "time": {"elapsed": 82, "extra": 2},
                    "type": "Goal",
                    "detail": "Penalty",
                    "team": {"name": "Real Madrid"},
                    "player": {"name": "Kylian Mbappe"},
                    "assist": {"name": "-"},
                },
            ],
            "lineups": [
                {
                    "team": {"name": "Barcelona"},
                    "formation": "4-3-3",
                    "startXI": [{"player": {"name": "Robert Lewandowski"}}],
                    "substitutes": [{"player": {"name": "Ferran Torres"}}],
                },
                {
                    "team": {"name": "Real Madrid"},
                    "formation": "4-4-2",
                    "startXI": [{"player": {"name": "Vinicius Junior"}}],
                    "substitutes": [{"player": {"name": "Rodrygo"}}],
                },
            ],
        }

    def test_complete_result_contains_score_goals_assists_and_lineups(self):
        post = render_match_post(
            self.sample_match(),
            {"140": "Ла Лига"},
            [
                {
                    "player": {"name": "D. Costa", "type": "Missing Fixture", "reason": "Knee Injury"},
                    "team": {"name": "Bayern Munich"},
                }
            ],
        )
        self.assertIsNotNone(post)
        self.assertIn("<b>Барселона 1-2 Реал Мадрид</b>", post)
        self.assertIn("25′ Robert Lewandowski — голевая передача: Lamine Yamal", post)
        self.assertIn("82+2′ Kylian Mbappe (пенальти)", post)
        self.assertIn("Составы:", post)
        self.assertIn("Запасные", post)
        self.assertIn("Не сыграют", post)
        self.assertNotIn("https://", post)
        self.assertNotIn("#", post)

    def test_incomplete_goal_data_blocks_match_post(self):
        match = self.sample_match()
        match["events"] = match["events"][:2]
        self.assertIsNone(render_match_post(match, {"140": "Ла Лига"}))

    def test_nil_score_blocks_match_post(self):
        match = self.sample_match()
        match["goals"]["home"] = None
        self.assertIsNone(render_match_post(match, {"140": "Ла Лига"}))

    def test_goal_events_must_match_each_team_score(self):
        match = self.sample_match()
        match["events"][0]["team"]["name"] = "Real Madrid"
        self.assertIsNone(render_match_post(match, {"140": "Ла Лига"}))


if __name__ == "__main__":
    unittest.main()
