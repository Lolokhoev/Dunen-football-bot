import json
import unittest
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from types import SimpleNamespace
import time
from pathlib import Path
from unittest.mock import Mock, patch
from bs4 import BeautifulSoup

from bot import (
    BAYERN_TEAM_ID,
    article_body_for_post,
    classify_category,
    editorial_excerpt,
    extract_article_image,
    extract_feed_image,
    configure_channel,
    clean_feed_summary,
    extract_known_people,
    fetch_source,
    get_goal_events,
    host_allowed,
    injury_lines,
    article_body_for_post,
    minimum_news_body_chars,
    interleave_by_source,
    is_bayern_fixture,
    is_bayern_item,
    is_duplicate_item,
    is_low_quality,
    is_allowed_highlightly_competition,
    is_highlightly_bayern_match,
    normalize_highlightly_match,
    normalize_highlightly_lineups,
    publish_bayern_matches_highlightly,
    get_highlightly_bayern_team_id,
    highlightly_matches_for_date,
    lineup_lines,
    make_source_line,
    parse_telegram_channel_html,
    player_name_ru,
    render_bayern_lineup_update,
    render_match_post,
    render_match_preview,
    render_news_post,
    render_news_photo_caption,
    send_telegram_photo,
    same_event,
    split_text_by_bytes,
    translate_text_to_russian,
)


def sample_people():
    root = Path(__file__).resolve().parents[1]
    return json.loads((root / "config" / "bayern_people.json").read_text(encoding="utf-8"))


class BayernScopeTests(unittest.TestCase):
    def setUp(self):
        self.people = sample_people()

    def test_accepts_official_bayern_news(self):
        item = {
            "title": "FC Bayern confirm new contract for Jamal Musiala",
            "summary": "The club announced the extension.",
            "source_type": "club_official",
        }
        self.assertTrue(is_bayern_item(item, self.people))

    def test_accepts_news_about_named_first_team_player(self):
        item = {
            "title": "Harry Kane returns to team training",
            "summary": "The striker took part in the session.",
            "source_type": "transfer_media",
        }
        self.assertTrue(is_bayern_item(item, self.people))

    def test_accepts_bayern_context_without_player_name(self):
        item = {
            "title": "Bayern Munich prepare for the Champions League fixture",
            "summary": "The team trained at Säbener Straße.",
            "source_type": "transfer_media",
        }
        self.assertTrue(is_bayern_item(item, self.people))

    def test_rejects_unrelated_real_madrid_news(self):
        item = {
            "title": "Real Madrid agree new contract with Vinicius Junior",
            "summary": "The Spanish club made the announcement.",
            "source_type": "transfer_media",
        }
        self.assertFalse(is_bayern_item(item, self.people))

    def test_rejects_news_about_other_club_even_if_source_is_bayern_dedicated(self):
        item = {
            "title": "Arsenal target a new midfielder",
            "summary": "A general transfer story.",
            "source_type": "club_media",
            "bayern_dedicated": True,
        }
        self.assertFalse(is_bayern_item(item, self.people))

    def test_rejects_womens_team(self):
        item = {
            "title": "Bayern Frauen announce new signing",
            "summary": "The women's team completed a transfer.",
            "source_type": "club_official",
        }
        self.assertFalse(is_bayern_item(item, self.people))

    def test_rejects_u19_academy(self):
        item = {
            "title": "Bayern U19 beat opponents in youth league",
            "summary": "The academy side won the match.",
            "source_type": "club_official",
        }
        self.assertFalse(is_bayern_item(item, self.people))

    def test_rejects_shop_and_merchandise(self):
        item = {
            "title": "FC Bayern launches new training wear in official store",
            "summary": "New products are available.",
            "source_type": "club_official",
        }
        self.assertFalse(is_bayern_item(item, self.people))

    def test_rejects_ticket_resale_legal_news_about_bayern(self):
        item = {
            "title": "Bayern Munich lose court case over ticket resale to Viagogo",
            "summary": "The dispute concerns commercial ticket trading, not football.",
            "source_type": "transfer_media",
        }
        self.assertFalse(is_bayern_item(item, self.people))

    def test_rejects_sek_security_incident_even_if_club_name_is_in_title(self):
        item = {
            "title": "FC Bayern: SEK operation! Unknown man threatens to set himself on fire",
            "summary": "Police and emergency services attended an incident near the training ground.",
            "source_type": "club_official",
        }
        self.assertFalse(is_bayern_item(item, self.people))

    def test_rejects_police_and_crime_incident_even_when_bayern_players_are_named(self):
        item = {
            "title": "Police rush to Säbener Strasse after masked man demands to speak with Joshua Kimmich",
            "summary": "Emergency services attended a police incident near the club training ground.",
            "source_type": "club_media",
            "bayern_dedicated": True,
        }
        self.assertFalse(is_bayern_item(item, self.people))


    def test_rejects_police_incident_terms_from_team_profile(self):
        profile = sample_people()
        self.assertIn("police", profile["exclude_terms"])
        self.assertIn("polizei", profile["exclude_terms"])

    def test_player_aliases_are_detected(self):
        names = extract_known_people("Bayern agree new deal with Kim Min-jae", self.people)
        self.assertTrue(names)

    def test_match_scope_requires_team_id_157(self):
        self.assertEqual(BAYERN_TEAM_ID, 157)


class FeedAndEditorialTests(unittest.TestCase):
    def test_read_more_is_removed_and_marked_incomplete(self):
        text, incomplete = clean_feed_summary("Bayern announced a new deal. Read more →")
        self.assertEqual(text, "Bayern announced a new deal.")
        self.assertTrue(incomplete)

    def test_complete_summary_is_retained(self):
        text, incomplete = clean_feed_summary(
            "FC Bayern announced a new contract. The player signed for three years."
        )
        self.assertFalse(incomplete)
        self.assertIn("three years", text)

    def test_ellipsis_is_marked_incomplete(self):
        _, incomplete = clean_feed_summary("Bayern announced that the player will...")
        self.assertTrue(incomplete)

    def test_rejects_german_lineup_live_ticker_and_merchandise_cards(self):
        self.assertTrue(is_low_quality({"title": "Aufstellung: FC Bayern vs. Bremen - Bundesliga"}))
        self.assertTrue(is_low_quality({"title": "Liveticker: FC Bayern vs. Bremen"}))
        self.assertTrue(is_low_quality({"title": "Trikotrahmen Neuer mit Unterschrift Limited Edition 90x70 cm"}))

    def test_accepts_complete_short_official_bayern_excerpt(self):
        item = {
            "source_type": "club_official",
            "title": "Bayern prepare for the final Bundesliga match",
            "summary": "The team completed its final training session and the coach expects a demanding match against Bremen.",
            "summary_incomplete": False,
            "url": "https://fcbayern.com/news/example",
        }
        with patch("bot.extract_article_text", return_value=""):
            body = article_body_for_post(item)
        self.assertGreaterEqual(len(body), 80)
        self.assertLess(len(body), 120)
        self.assertEqual(minimum_news_body_chars(item), 80)

    def test_official_photo_gallery_can_publish_with_a_short_editorial_caption(self):
        item = {
            "source_type": "club_official",
            "title": "Galerie: Abschlusstraining vor FC Bayern - Bremen",
            "summary": "",
            "summary_incomplete": True,
            "image_url": "https://img.fcbayern.com/news/training.jpg",
        }
        body = article_body_for_post(item)
        self.assertIn("Fotogalerie", body)
        self.assertTrue(item["gallery_post"])
        self.assertEqual(minimum_news_body_chars(item), 40)

    def test_rejects_shop_and_ticket_cards(self):
        self.assertTrue(is_low_quality({"title": "FC Bayern store launches new training wear"}))
        self.assertTrue(is_low_quality({"title": "Tickets on sale for Bayern home match"}))

    def test_rejects_live_and_fixture_cards(self):
        self.assertTrue(is_low_quality({"title": "Bayern live blog and match updates from Munich"}))
        self.assertTrue(is_low_quality({"title": "Bayern full fixture list for the new season"}))

    def test_classifies_bayern_transfer_news(self):
        self.assertEqual(
            classify_category("Bayern Munich confirm new contract for Jamal Musiala"),
            "Трансферы",
        )

    def test_classifies_injury_news(self):
        self.assertEqual(
            classify_category("Harry Kane ruled out with a knee injury"),
            "Состав и травмы",
        )

    def test_classifies_company_coach_news(self):
        self.assertEqual(
            classify_category("Vincent Kompany speaks before Bayern's next match"),
            "Тренерский штаб",
        )


class TransferDeduplicationTests(unittest.TestCase):
    def setUp(self):
        self.people = sample_people()

    def test_paraphrased_story_about_same_bayern_player_is_duplicate(self):
        self.assertTrue(
            same_event(
                "Bayern Munich open talks over new Jamal Musiala contract",
                "Jamal Musiala and Bayern close to agreeing contract extension",
                "Трансферы",
                self.people,
            )
        )

    def test_different_bayern_players_are_not_merged(self):
        self.assertFalse(
            same_event(
                "Bayern Munich discuss new contract with Jamal Musiala",
                "Bayern Munich consider sale of Harry Kane",
                "Трансферы",
                self.people,
            )
        )

    def test_duplicate_is_detected_after_titles_are_translated_to_russian(self):
        state = {
            "seen_urls": [],
            "seen_titles": ["Олисе и Урбиг вернутся в заявку на матч завтра"],
            "seen_events": [
                {
                    "title": "Олисе и Урбиг вернутся в заявку на матч завтра",
                    "source_title": "Olise and Urbig return to the Bayern squad tomorrow",
                    "source_type": "transfer_media",
                    "category": "Состав и травмы",
                    "summary": "Олисе и Урбиг снова доступны для матча после восстановления.",
                }
            ],
        }
        item = {
            "url": "https://example.com/second-outlet",
            "title": "Олисе и Урбиг вернутся в заявку на матч завтра",
            "source_title": "Olise and Urbig set to return to Bayern squad tomorrow",
            "summary": "Олисе и Урбиг снова доступны для матча после восстановления.",
            "category": "Состав и травмы",
            "source_type": "transfer_media",
        }
        self.assertTrue(is_duplicate_item(item, state, self.people))

    def test_denial_can_be_published_as_update(self):
        state = {
            "seen_urls": [],
            "seen_titles": ["Bayern consider selling Harry Kane"],
            "seen_events": [
                {
                    "title": "Bayern consider selling Harry Kane",
                    "source_type": "transfer_insider",
                    "category": "Трансферы",
                }
            ],
        }
        item = {
            "url": "https://example.com/denial",
            "title": "Bayern deny reports about Harry Kane exit",
            "category": "Трансферы",
            "source_type": "transfer_media",
        }
        self.assertFalse(is_duplicate_item(item, state, self.people))

    def test_same_url_is_always_duplicate(self):
        state = {"seen_urls": ["https://example.com/story"], "seen_titles": [], "seen_events": []}
        item = {
            "url": "https://example.com/story",
            "title": "Bayern confirm important new agreement",
            "category": "Трансферы",
            "source_type": "club_official",
        }
        self.assertTrue(is_duplicate_item(item, state, self.people))

    def test_official_bayern_confirmation_can_update_previous_report(self):
        state = {
            "seen_urls": [],
            "seen_titles": ["Bayern close to new contract with Jamal Musiala"],
            "seen_events": [
                {
                    "title": "Bayern close to new contract with Jamal Musiala",
                    "source_type": "transfer_insider",
                    "category": "Трансферы",
                }
            ],
        }
        item = {
            "url": "https://fcbayern.com/contract",
            "title": "FC Bayern officially confirm new contract with Jamal Musiala",
            "category": "Трансферы",
            "source_type": "club_official",
        }
        self.assertFalse(is_duplicate_item(item, state, self.people))


class TranslationTests(unittest.TestCase):
    def test_text_chunks_respect_utf8_byte_limit(self):
        chunks = split_text_by_bytes(("Бавария Мюнхен " * 120), max_bytes=440)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk.encode("utf-8")) <= 440 for chunk in chunks))

    def test_translation_records_daily_usage(self):
        state = {"translation_date": "", "translation_chars": 0}
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "responseStatus": 200,
            "responseData": {"translatedText": "Бавария Мюнхен продлила контракт с футболистом."},
        }
        with patch("bot.HTTP.get", return_value=response) as get:
            result = translate_text_to_russian(
                "Bayern Munich have extended a player's contract.",
                "en",
                state,
            )
        self.assertIn("Бавария", result)
        self.assertGreater(state["translation_chars"], 0)
        self.assertEqual(get.call_args.kwargs["params"]["langpair"], "en|ru")

    def test_german_translation_uses_de_ru_pair(self):
        state = {"translation_date": "", "translation_chars": 0}
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "responseStatus": 200,
            "responseData": {"translatedText": "Бавария Мюнхен выиграла матч."},
        }
        with patch("bot.HTTP.get", return_value=response) as get:
            result = translate_text_to_russian("Bayern München gewinnt das Spiel.", "de", state)
        self.assertIn("Бавария", result)
        self.assertEqual(get.call_args.kwargs["params"]["langpair"], "de|ru")


class TelegramInsiderTests(unittest.TestCase):
    def test_extracts_trusted_photo_from_fabrizio_public_telegram_post(self):
        html = """
        <div class="tgme_widget_message_wrap" data-post="FabrizioRomanoTG/12">
          <div class="tgme_widget_message">
            <div class="tgme_widget_message_photo_wrap"
                 style="background-image:url('https://cdn4.telesco.pe/file/bayern-photo.jpg')"></div>
            <div class="tgme_widget_message_text" dir="auto">
              Bayern Munich reach agreement with Jamal Musiala.<br>
              The club are now working on the final details of a new contract.
            </div>
            <a class="tgme_widget_message_date" href="https://t.me/FabrizioRomanoTG/12">
              <time datetime="2026-12-17T18:00:00+00:00"></time>
            </a>
          </div>
        </div>
        """
        rows = parse_telegram_channel_html(
            html.encode("utf-8"),
            {
                "name": "Fabrizio Romano",
                "reporter_label": "Фабрицио Романо",
                "language": "en",
                "include_keywords": ["agreement", "transfer", "contract"],
                "image_allowed_domains": ["telesco.pe", "t.me"],
                "image_credit": "Фабрицио Романо",
            },
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["image_url"], "https://cdn4.telesco.pe/file/bayern-photo.jpg")
        self.assertEqual(rows[0]["image_credit"], "Фабрицио Романо")

    def test_keeps_only_fabrizio_posts_about_bayern(self):
        html = """
        <div class="tgme_widget_message_wrap" data-post="FabrizioRomanoTG/10">
          <div class="tgme_widget_message">
            <div class="tgme_widget_message_text" dir="auto">
              Bayern Munich reach agreement with Jamal Musiala.<br>
              The club are now working on the final details of a new contract.
            </div>
            <a class="tgme_widget_message_date" href="https://t.me/FabrizioRomanoTG/10">
              <time datetime="2026-12-17T18:00:00+00:00"></time>
            </a>
          </div>
        </div>
        <div class="tgme_widget_message_wrap" data-post="FabrizioRomanoTG/11">
          <div class="tgme_widget_message">
            <div class="tgme_widget_message_text" dir="auto">
              Real Madrid agree new contract with Vinicius Junior.
              The Spanish club made the announcement.
            </div>
            <a class="tgme_widget_message_date" href="https://t.me/FabrizioRomanoTG/11">
              <time datetime="2026-12-17T17:00:00+00:00"></time>
            </a>
          </div>
        </div>
        """
        rows = parse_telegram_channel_html(
            html.encode("utf-8"),
            {
                "name": "Fabrizio Romano",
                "reporter_label": "Фабрицио Романо",
                "language": "en",
                "include_keywords": ["agreement", "transfer", "contract"],
            },
        )
        self.assertEqual(len(rows), 1)
        self.assertIn("Bayern Munich", rows[0]["title"])
        self.assertEqual(rows[0]["source_type"], "transfer_insider")
        self.assertTrue(rows[0]["telegram_full_post"])
        self.assertNotIn("https://", rows[0]["summary"])


class SourceConfigurationTests(unittest.TestCase):
    def test_all_sources_are_bayern_only(self):
        root = Path(__file__).resolve().parents[1]
        sources = json.loads((root / "config" / "sources.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(sources), 4)
        self.assertTrue(all(source.get("bayern_only") is True for source in sources))

    def test_official_bayern_rss_is_included(self):
        root = Path(__file__).resolve().parents[1]
        sources = json.loads((root / "config" / "sources.json").read_text(encoding="utf-8"))
        official = [source for source in sources if source["source_type"] == "club_official"]
        self.assertGreaterEqual(len(official), 2)
        self.assertTrue(all("fcbayern.com" in source["allowed_domains"] for source in official))
        self.assertTrue(any("fcbayern.com" in source["url"] for source in official))
        self.assertTrue(any("news.google.com" in source["url"] for source in official))

    def test_google_news_decoding_is_deferred_until_article_is_selected(self):
        profile = sample_people()
        entry = {
            "title": "Bayern Munich discuss new contract with Jamal Musiala",
            "link": "https://news.google.com/rss/articles/CBMiTest?oc=5",
            "published_parsed": time.struct_time((2026, 12, 17, 18, 0, 0, 4, 351, 0)),
            "summary": "Bayern Munich are discussing a long contract with Jamal Musiala and want to agree terms.",
            "source": {"href": "https://www.bild.de"},
        }
        parsed = SimpleNamespace(entries=[entry], bozo=False, bozo_exception=None)
        response = Mock()
        response.raise_for_status.return_value = None
        response.content = b"<rss/>"
        source = {
            "name": "BILD",
            "url": "https://news.google.com/rss/search?q=FC+Bayern",
            "language": "en",
            "source_type": "transfer_media",
            "allowed_domains": ["bild.de"],
            "include_keywords": ["contract"],
            "priority": 1.2,
            "bayern_only": True,
        }
        with patch("bot.HTTP.get", return_value=response), \
             patch("bot.feedparser.parse", return_value=parsed), \
             patch("bot.gnewsdecoder") as decoder:
            rows = fetch_source(source, profile)
        self.assertEqual(len(rows), 1)
        self.assertIn("Bayern Munich", rows[0]["title"])
        self.assertEqual(rows[0]["source_domain"], "bild.de")
        self.assertTrue(rows[0]["url"].startswith("https://news.google.com/"))
        decoder.assert_not_called()

    def test_curated_transfer_sources_are_included(self):
        root = Path(__file__).resolve().parents[1]
        sources = json.loads((root / "config" / "sources.json").read_text(encoding="utf-8"))
        names = {source["name"] for source in sources}
        self.assertIn("Фабрицио Романо — Telegram", names)
        self.assertTrue(any("BILD" in name for name in names))
        self.assertTrue(any("Sky Sports" in name for name in names))
        self.assertTrue(any("Plettenberg" in name for name in names))
        self.assertTrue(any("Christian Falk" in name for name in names))

    def test_team_profile_contains_bayern_identity_and_team_id(self):
        root = Path(__file__).resolve().parents[1]
        profile = json.loads((root / "config" / "bayern_people.json").read_text(encoding="utf-8"))
        self.assertEqual(profile["team_id"], 157)
        self.assertIn("FC Bayern", profile["club_terms"])
        self.assertIn("Harry Kane", profile["people"])
        self.assertIn("u19", profile["exclude_terms"])

    def test_kicker_bayern_team_feed_is_configured(self):
        root = Path(__file__).resolve().parents[1]
        sources = json.loads((root / "config" / "sources.json").read_text(encoding="utf-8"))
        kicker = next(row for row in sources if row["name"].startswith("kicker"))
        self.assertEqual(kicker["url"], "https://newsfeed.kicker.de/team/fc-bayern-muenchen")
        self.assertIn("kicker.de", kicker["allowed_domains"])

    def test_every_news_source_has_photo_credit_and_image_host_rules(self):
        root = Path(__file__).resolve().parents[1]
        sources = json.loads((root / "config" / "sources.json").read_text(encoding="utf-8"))
        image_sources = [row for row in sources if row.get("fetcher") != "telegram_public"]
        self.assertTrue(all(row.get("image_allowed_domains") for row in image_sources))
        self.assertTrue(all(row.get("image_credit") for row in image_sources))

    def test_only_bayern_competitions_are_configured(self):
        root = Path(__file__).resolve().parents[1]
        competitions = json.loads(
            (root / "config" / "match_competitions.json").read_text(encoding="utf-8")
        )
        names = {row["name"] for row in competitions}
        self.assertEqual(names, {"Бундеслига", "Кубок Германии", "Лига чемпионов УЕФА", "Суперкубок Германии"})
        self.assertTrue(all(row.get("aliases") for row in competitions))

    def test_official_social_accounts_are_listed(self):
        root = Path(__file__).resolve().parents[1]
        accounts = json.loads(
            (root / "config" / "official_accounts.json").read_text(encoding="utf-8")
        )
        platforms = {row["platform"] for row in accounts["accounts"]}
        self.assertTrue({"X", "Instagram", "YouTube", "WhatsApp"}.issubset(platforms))


class HighlightlyAdapterTests(unittest.TestCase):
    def sample_highlightly_match(self, status="Finished", score="2 - 1"):
        return {
            "id": 9981,
            "date": "2026-12-17T19:30:00.000Z",
            "homeTeam": {"id": 901, "name": "Bayern München", "type": "club"},
            "awayTeam": {"id": 902, "name": "Borussia Dortmund", "type": "club"},
            "league": {"id": 42, "season": 2026, "name": "Bundesliga"},
            "state": {
                "description": status,
                "clock": 90,
                "score": {"current": score, "penalties": ""},
            },
        }

    def test_detects_bayern_even_with_german_umlaut(self):
        self.assertTrue(is_highlightly_bayern_match(self.sample_highlightly_match()))

    def test_rejects_non_bayern_highlightly_fixture(self):
        match = self.sample_highlightly_match()
        match["homeTeam"]["name"] = "Real Madrid"
        match["awayTeam"]["name"] = "Borussia Dortmund"
        self.assertFalse(is_highlightly_bayern_match(match))

    def test_competition_alias_matches_highlightly_league_name(self):
        match = self.sample_highlightly_match()
        competitions = [
            {"name": "Бундеслига", "aliases": ["Bundesliga", "German Bundesliga"]}
        ]
        self.assertTrue(is_allowed_highlightly_competition(match, competitions))

    def test_normalizes_highlightly_goal_events_and_assists(self):
        match = self.sample_highlightly_match()
        detail = {
            **match,
            "events": [
                {
                    "team": {"id": 901, "name": "Bayern München"},
                    "time": "21'",
                    "type": "Goal",
                    "player": "H. Kane",
                    "assist": "M. Olise",
                },
                {
                    "team": {"id": 902, "name": "Borussia Dortmund"},
                    "time": "55'",
                    "type": "Goal",
                    "player": "S. Guirassy",
                    "assist": "J. Brandt",
                },
                {
                    "team": {"id": 901, "name": "Bayern München"},
                    "time": "84+1",
                    "type": "Penalty",
                    "player": "H. Kane",
                    "assist": "",
                },
            ],
        }
        normalized = normalize_highlightly_match(match, detail)
        self.assertIsNotNone(normalized)
        self.assertEqual(normalized["teams"]["home"]["id"], BAYERN_TEAM_ID)
        self.assertEqual(normalized["goals"], {"home": 2, "away": 1})
        self.assertEqual(len(get_goal_events(normalized["events"])), 3)
        post = render_match_post(normalized, {})
        self.assertIn("<b>Бавария 2-1 Боруссия Дортмунд</b>", post)
        self.assertIn("Харри Кейн", post)

    def test_scoreless_future_fixture_can_be_normalized_for_preview(self):
        match = self.sample_highlightly_match("Not started", "")
        normalized = normalize_highlightly_match(match)
        self.assertIsNotNone(normalized)
        self.assertEqual(normalized["goals"], {"home": 0, "away": 0})
        self.assertIn("Бавария", render_match_preview(normalized, {}))

    def test_finished_match_without_score_is_rejected(self):
        match = self.sample_highlightly_match("Finished", "")
        self.assertIsNone(normalize_highlightly_match(match))

    def test_resolves_and_caches_highlightly_provider_team_id(self):
        state = {}
        with patch("bot.highlightly_get", return_value=[
            {"id": 8888, "name": "Bayern München", "type": "club"}
        ]) as request, patch("bot.write_state") as save:
            team_id = get_highlightly_bayern_team_id("test-key", state)
        self.assertEqual(team_id, 8888)
        self.assertEqual(state["highlightly_team_id"], 8888)
        request.assert_called_once()


    def test_provider_short_name_aliases_translate_into_russian(self):
        self.assertEqual(player_name_ru("H. Kane"), "Харри Кейн")
        self.assertEqual(player_name_ru("M. Olise"), "Майкл Олисе")

    def test_cached_highlightly_team_id_avoids_an_extra_request(self):
        state = {"highlightly_team_id": 8888}
        with patch("bot.highlightly_get") as request:
            self.assertEqual(get_highlightly_bayern_team_id("test-key", state), 8888)
        request.assert_not_called()

    def test_match_lookup_uses_home_and_away_team_id_filters(self):
        with patch("bot.highlightly_get", return_value=[]) as request:
            result = highlightly_matches_for_date("2026-12-17", 8888, "test-key", {})
        self.assertEqual(result, [])
        self.assertEqual(request.call_count, 2)
        params = [call.args[1] for call in request.call_args_list]
        self.assertEqual({key for item in params for key in item if key.endswith("TeamId")}, {"homeTeamId", "awayTeamId"})
        self.assertTrue(all(item.get("date") == "2026-12-17" for item in params))


    def test_normalizes_highlightly_lineup_grid_and_bench(self):
        payload = {
            "homeTeam": {
                "id": 901,
                "name": "Bayern München",
                "formation": "4-2-3-1",
                "initialLineup": [
                    [{"name": "Manuel Neuer", "shirtNumber": 1, "position": "GK"}],
                    [{"name": "Dayot Upamecano", "jerseyNumber": 2, "position": "DEF"}],
                ],
                "substitutes": [{"name": "Jonas Urbig", "number": 40, "position": "Goalkeeper"}],
            },
            "awayTeam": {
                "id": 902,
                "name": "Borussia Dortmund",
                "formation": "4-3-3",
                "initialLineup": [[{"name": "Gregor Kobel", "number": 1, "position": "Goalkeeper"}]],
                "substitutes": [],
            },
        }
        lineups = normalize_highlightly_lineups(payload)
        self.assertEqual(len(lineups), 2)
        self.assertEqual(lineups[0]["team"]["id"], BAYERN_TEAM_ID)
        self.assertEqual(lineups[0]["startXI"][0]["player"]["name"], "Manuel Neuer")
        self.assertEqual(lineups[0]["startXI"][0]["player"]["number"], 1)
        self.assertEqual(lineups[0]["startXI"][0]["player"]["position"], "GK")
        normalized = normalize_highlightly_match(
            self.sample_highlightly_match("Not started", ""),
            None,
            payload,
        )
        post = render_bayern_lineup_update(normalized)
        self.assertIn("Вратарь:", post)
        self.assertIn("1. Мануэль Нойер", post)
        self.assertNotIn("Грегор Кобель", post)


class MatchPollingBudgetTests(unittest.TestCase):
    def test_fresh_empty_match_cache_does_not_spend_highlightly_requests(self):
        state = {
            "cached_bayern_fixtures": [],
            "last_match_list_poll_at": datetime.now(timezone.utc).isoformat(),
            "highlightly_requests": 4,
        }
        competitions = [
            {"name": "Бундеслига", "aliases": ["Bundesliga"]},
        ]
        with patch("bot.get_highlightly_bayern_team_id") as team_lookup, \
             patch("bot.highlightly_matches_for_date") as match_lookup, \
             patch("bot.write_state"):
            result = publish_bayern_matches_highlightly(
                state, "", "", "test-key", competitions, True
            )
        self.assertEqual(result, 0)
        team_lookup.assert_not_called()
        match_lookup.assert_not_called()
        self.assertEqual(state["highlightly_requests"], 4)

    def test_fresh_fixture_cache_skips_full_schedule_refresh(self):
        future = datetime.now(ZoneInfo("Europe/Berlin")) + timedelta(hours=48)
        state = {
            "cached_bayern_fixtures": [{
                "id": 123,
                "date": future.isoformat(),
                "homeTeam": {"name": "Bayern München"},
                "awayTeam": {"name": "Werder Bremen"},
                "league": {"name": "Bundesliga"},
                "state": {"description": "Not started", "score": {"current": ""}},
            }],
            "last_match_list_poll_at": datetime.now(timezone.utc).isoformat(),
            "highlightly_requests": 2,
            "seen_preview_fixture_ids": [],
        }
        competitions = [
            {"name": "Бундеслига", "aliases": ["Bundesliga"]},
        ]
        with patch("bot.get_highlightly_bayern_team_id") as team_lookup, \
             patch("bot.highlightly_matches_for_date") as match_lookup, \
             patch("bot.highlightly_get") as detail_lookup, \
             patch("bot.write_state"):
            result = publish_bayern_matches_highlightly(
                state, "", "", "test-key", competitions, True
            )
        self.assertEqual(result, 0)
        team_lookup.assert_not_called()
        match_lookup.assert_not_called()
        detail_lookup.assert_not_called()
        self.assertEqual(state["highlightly_requests"], 2)


class MatchReportingTests(unittest.TestCase):
    def sample_match(self):
        return {
            "fixture": {
                "id": 123,
                "date": "2026-12-17T19:30:00+00:00",
                "timestamp": 1797535800,
                "status": {"short": "FT"},
                "venue": {"name": "Allianz Arena"},
            },
            "league": {"id": 78, "name": "Bundesliga"},
            "teams": {
                "home": {"id": 157, "name": "Bayern Munich"},
                "away": {"id": 165, "name": "Borussia Dortmund"},
            },
            "goals": {"home": 2, "away": 1},
            "score": {"penalty": {"home": None, "away": None}},
            "events": [
                {
                    "time": {"elapsed": 21, "extra": None},
                    "type": "Goal",
                    "detail": "Normal Goal",
                    "team": {"id": 157, "name": "Bayern Munich"},
                    "player": {"name": "Harry Kane"},
                    "assist": {"name": "Michael Olise"},
                },
                {
                    "time": {"elapsed": 55, "extra": None},
                    "type": "Goal",
                    "detail": "Normal Goal",
                    "team": {"id": 165, "name": "Borussia Dortmund"},
                    "player": {"name": "Serhou Guirassy"},
                    "assist": {"name": "Julian Brandt"},
                },
                {
                    "time": {"elapsed": 84, "extra": 1},
                    "type": "Goal",
                    "detail": "Penalty",
                    "team": {"id": 157, "name": "Bayern Munich"},
                    "player": {"name": "Harry Kane"},
                    "assist": {"name": "-"},
                },
            ],
            "lineups": [
                {
                    "team": {"id": 157, "name": "Bayern Munich"},
                    "formation": "4-2-3-1",
                    "startXI": [{"player": {"name": "Manuel Neuer"}}],
                    "substitutes": [{"player": {"name": "Jonas Urbig"}}],
                },
                {
                    "team": {"id": 165, "name": "Borussia Dortmund"},
                    "formation": "4-3-3",
                    "startXI": [{"player": {"name": "Gregor Kobel"}}],
                    "substitutes": [{"player": {"name": "Alexander Meyer"}}],
                },
            ],
        }

    def test_finished_bayern_match_has_correct_russian_score_report(self):
        post = render_match_post(
            self.sample_match(),
            {"78": "Бундеслига"},
            [
                {
                    "fixture": {"id": 123},
                    "team": {"id": 157, "name": "Bayern Munich"},
                    "player": {"name": "Alphonso Davies", "type": "Missing Fixture", "reason": "Knee Injury"},
                },
                {
                    "fixture": {"id": 123},
                    "team": {"id": 165, "name": "Borussia Dortmund"},
                    "player": {"name": "Julian Brandt", "type": "Missing Fixture", "reason": "Knee Injury"},
                },
            ],
        )
        self.assertIsNotNone(post)
        self.assertIn("<b>Бавария 2-1 Боруссия Дортмунд</b>", post)
        self.assertIn("21′ Харри Кейн — ассист: Майкл Олисе", post)
        self.assertIn("84+1′ Харри Кейн (пенальти)", post)
        self.assertIn("Составы:", post)
        self.assertIn("Недоступные игроки «Баварии»:", post)
        self.assertIn("Альфонсо Дэвис", post)
        self.assertNotIn("Julian Brandt —", post)

    def test_non_bayern_match_is_rejected(self):
        match = self.sample_match()
        match["teams"]["home"] = {"id": 541, "name": "Real Madrid"}
        match["teams"]["away"] = {"id": 529, "name": "Barcelona"}
        self.assertIsNone(render_match_post(match, {"78": "Бундеслига"}))

    def test_non_bayern_fixture_is_not_selected(self):
        match = self.sample_match()
        match["teams"]["home"]["id"] = 165
        match["teams"]["away"]["id"] = 169
        self.assertFalse(is_bayern_fixture(match, {"78"}))

    def test_bayern_fixture_in_wrong_competition_is_rejected(self):
        match = self.sample_match()
        match["league"]["id"] = 140
        self.assertFalse(is_bayern_fixture(match, {"78", "81", "2", "529"}))

    def test_incomplete_goal_data_blocks_match_post(self):
        match = self.sample_match()
        match["events"] = match["events"][:2]
        self.assertIsNone(render_match_post(match, {"78": "Бундеслига"}))

    def test_goal_events_must_match_each_team_score(self):
        match = self.sample_match()
        match["events"][0]["team"]["id"] = 165
        self.assertIsNone(render_match_post(match, {"78": "Бундеслига"}))

    def test_bayern_preview_is_only_about_first_team(self):
        match = self.sample_match()
        match["fixture"]["status"]["short"] = "NS"
        post = render_match_preview(match, {"78": "Бундеслига"}, [])
        self.assertIn("Бавария — Боруссия Дортмунд", post)

    def test_bayern_lineup_update_contains_only_bayern_players(self):
        post = render_bayern_lineup_update(self.sample_match())
        self.assertIsNotNone(post)
        self.assertIn("Стартовый состав «Баварии»", post)
        self.assertIn("Мануэль Нойер", post)
        self.assertNotIn("Грегор Кобель", post)



class PhotoPublishingTests(unittest.TestCase):
    def test_extracts_image_from_rss_enclosure(self):
        entry = {
            "enclosures": [
                {"href": "https://img.fcbayern.com/news/photo.jpg", "type": "image/jpeg"}
            ]
        }
        image = extract_feed_image(
            entry,
            "https://fcbayern.com/news/story",
            ["fcbayern.com"],
        )
        self.assertEqual(image, "https://img.fcbayern.com/news/photo.jpg")

    def test_extracts_image_from_rss_content_html_and_lazy_attributes(self):
        entry = {
            "content": [
                {
                    "type": "text/html",
                    "value": '<div><img data-lazy-src="https://fcbayern.com/assets/gallery-photo.jpg" /></div>',
                }
            ]
        }
        self.assertEqual(
            extract_feed_image(entry, "https://fcbayern.com/news", ["fcbayern.com"]),
            "https://fcbayern.com/assets/gallery-photo.jpg",
        )

    def test_extracts_image_from_rss_html_summary(self):
        entry = {
            "summary": '<p>Story</p><img src="https://img.fcbayern.com/news/cover.webp">'
        }
        image = extract_feed_image(
            entry,
            "https://fcbayern.com/news/story",
            ["fcbayern.com"],
        )
        self.assertEqual(image, "https://img.fcbayern.com/news/cover.webp")

    def test_rejects_image_from_unapproved_host(self):
        entry = {
            "enclosures": [
                {"href": "https://random.example/ad.jpg", "type": "image/jpeg"}
            ]
        }
        image = extract_feed_image(entry, "https://fcbayern.com/story", ["fcbayern.com"])
        self.assertEqual(image, "")

    def test_extracts_open_graph_article_image(self):
        soup = BeautifulSoup(
            '<meta property="og:image" content="https://img.fcbayern.com/news/hero.jpg">',
            "html.parser",
        )
        image = extract_article_image(soup, "https://fcbayern.com/news/story", ["fcbayern.com"])
        self.assertEqual(image, "https://img.fcbayern.com/news/hero.jpg")

    def test_rejects_open_graph_image_from_unapproved_host(self):
        soup = BeautifulSoup(
            '<meta property="og:image" content="https://tracker.example/pixel.jpg">',
            "html.parser",
        )
        image = extract_article_image(soup, "https://fcbayern.com/news/story", ["fcbayern.com"])
        self.assertEqual(image, "")

    def test_photo_caption_has_news_body_source_and_photo_credit(self):
        item = {
            "title": "Бавария продлила контракт с Джамалом Мусиалой",
            "source": "FC Bayern",
            "source_type": "club_official",
            "category": "Главное",
            "image_credit": "FC Bayern",
        }
        caption = render_news_photo_caption(
            item,
            "Клуб подтвердил новое соглашение с футболистом. Контракт рассчитан на несколько сезонов.",
        )
        self.assertIn("Бавария продлила контракт", caption)
        self.assertIn("Клуб подтвердил", caption)
        self.assertIn("Официальный источник", caption)
        self.assertIn("Фото: <b>FC Bayern</b>", caption)
        self.assertEqual(caption.count("Бавария продлила контракт"), 1)
        self.assertIn("@DUNENFOOTBALL ❤️🤍", caption)
        self.assertLessEqual(len(caption), 1024)

    def test_photo_sender_calls_telegram_send_photo(self):
        with patch("bot.telegram_api") as api:
            send_telegram_photo(
                "token",
                "@DUNENFOOTBALL",
                "https://img.fcbayern.com/news/hero.jpg",
                "<b>Новость</b>",
            )
        api.assert_called_once_with(
            "token",
            "sendPhoto",
            {
                "chat_id": "@DUNENFOOTBALL",
                "photo": "https://img.fcbayern.com/news/hero.jpg",
                "caption": "<b>Новость</b>",
                "parse_mode": "HTML",
            },
        )

    def test_editorial_excerpt_stops_at_sentence_boundary(self):
        excerpt = editorial_excerpt(
            "The first sentence is short. The second sentence is also short. " + ("Long words " * 100),
            55,
        )
        self.assertTrue(excerpt.startswith("The first sentence"))
        self.assertTrue(excerpt.endswith("…"))
        self.assertLessEqual(len(excerpt), 55)

class ChannelBrandingTests(unittest.TestCase):
    def test_editorial_excerpt_preserves_clean_paragraph_breaks(self):
        excerpt = editorial_excerpt(
            "Олисе вернулся к тренировкам после повреждения. Это подтверждено клубом.\n\n"
            "Ожидается, что он сможет помочь команде в следующем матче.",
            500,
        )
        self.assertIn("\n\n", excerpt)
        self.assertTrue(excerpt.startswith("Олисе вернулся к тренировкам"))

    def test_already_set_title_and_description_are_treated_as_success(self):
        state = {"channel_branding_applied": False}
        with patch(
            "bot.telegram_api",
            side_effect=[None, RuntimeError("Telegram setChatDescription (400): chat description is not modified")],
        ), patch("bot.write_state"):
            configure_channel("token", "@DUNENFOOTBALL", state)
        self.assertTrue(state["channel_branding_applied"])

    def test_version_two_branding_updates_an_already_branded_channel(self):
        state = {"channel_branding_applied": True, "channel_branding_version": 1}
        calls = []
        def fake_api(token, method, payload):
            calls.append((method, payload))
            return {"ok": True}
        with patch("bot.telegram_api", side_effect=fake_api), patch("bot.write_state"):
            configure_channel("token", "@DUNENFOOTBALL", state)
        self.assertEqual([method for method, _ in calls], ["setChatTitle", "setChatDescription"])
        self.assertEqual(state["channel_branding_version"], 2)
        self.assertIn("Независимое русскоязычное фан-медиа", calls[1][1]["description"])
        self.assertIn("Не является официальным каналом FC Bayern", calls[1][1]["description"])

    def test_current_branding_version_is_not_updated_twice(self):
        state = {"channel_branding_applied": True, "channel_branding_version": 2}
        with patch("bot.telegram_api") as api:
            configure_channel("token", "@DUNENFOOTBALL", state)
        api.assert_not_called()

    def test_already_set_title_does_not_prevent_description_update(self):
        state = {"channel_branding_applied": False}
        calls = []
        def fake_api(token, method, payload):
            calls.append(method)
            if method == "setChatTitle":
                raise RuntimeError("Telegram setChatTitle (400): chat title is not modified")
            return {"ok": True}
        with patch("bot.telegram_api", side_effect=fake_api), patch("bot.write_state"):
            configure_channel("token", "@DUNENFOOTBALL", state)
        self.assertEqual(calls, ["setChatTitle", "setChatDescription"])
        self.assertTrue(state["channel_branding_applied"])


class RenderingAndFairnessTests(unittest.TestCase):
    def test_official_news_post_has_clean_title_body_and_attribution(self):
        item = {
            "title": "Бавария продлила контракт с Джамалом Мусиалой",
            "source": "FC Bayern",
            "source_type": "club_official",
        }
        post = render_news_post(item, "Клуб подтвердил новое соглашение с футболистом.")
        self.assertIn("<b>Бавария продлила контракт с Джамалом Мусиалой</b>", post)
        self.assertIn("\n\nКлуб подтвердил", post)
        self.assertIn("Официальный источник: <b>FC Bayern</b>", post)
        self.assertNotIn("#", post)
        self.assertNotIn("https://", post)
        self.assertNotIn("⚽", post)
        self.assertIn("🔴 BAYERN", post)
        self.assertIn("@DUNENFOOTBALL ❤️🤍", post)

    def test_transfer_post_discloses_no_official_club_confirmation(self):
        item = {
            "title": "Бавария обсуждает трансфер нового полузащитника",
            "source": "Фабрицио Романо",
            "source_type": "transfer_insider",
            "category": "Трансферы",
        }
        post = render_news_post(item, "По информации журналиста, клуб изучает возможность сделки.")
        self.assertIn("По информации: <b>Фабрицио Романо</b>", post)
        self.assertIn("официального подтверждения клуба нет", post)
        self.assertNotIn("https://", post)

    def test_interleave_balances_curated_sources(self):
        stamp = datetime(2026, 12, 17, tzinfo=timezone.utc)
        items = [
            {"source": "Bayern RSS", "priority": 1.5, "published": stamp, "title": "A1"},
            {"source": "Bayern RSS", "priority": 1.5, "published": stamp, "title": "A2"},
            {"source": "BILD", "priority": 1.2, "published": stamp, "title": "B1"},
            {"source": "Romano", "priority": 1.4, "published": stamp, "title": "R1"},
        ]
        items[2]["published"] = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
        ordered = interleave_by_source(items)
        self.assertEqual([row["source"] for row in ordered], ["Bayern RSS", "Bayern RSS", "Romano", "BILD"])


if __name__ == "__main__":
    unittest.main()
