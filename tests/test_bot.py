import unittest

from bot import is_low_quality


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


if __name__ == "__main__":
    unittest.main()
