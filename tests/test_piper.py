import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vp_piper as p


class Speakable(unittest.TestCase):
    def test_no_latin_left(self):
        samples = [
            "Claude Code запустил API через GitHub и обновил README.",
            "Коммит c79775b отправлен в origin/main, версия Python 3.14.",
            "Файл app.py и voice_player-test, см. https://example.com/a?b=1",
            "myVariable, HTTPServer, v2, h264, x, QXZ",
            "The server returned an error, please check the logs.",
            "knight through schedule question make file cute",
        ]
        for s in samples:
            self.assertNotRegex(p.speakable(s), r"[A-Za-z]", s)

    def test_cyrillic_and_numbers_untouched(self):
        s = "Рендер занял 68,8 секунды, это на 52% быстрее!"
        self.assertEqual(p.speakable(s), s)

    def test_terms(self):
        self.assertIn("гитхаб", p.speakable("GitHub"))
        self.assertEqual(p.speakable("PNG"), "пи эн джи")
        self.assertEqual(p.speakable("c79775b"), "хэш")
        self.assertEqual(p.speakable("https://a.ru/x"), "ссылка")

    def test_split_keeps_source_text(self):
        got = p.split_sentences("Версия 3.14 готова. Файл app.py!\n| a | b |\n---\n")
        self.assertEqual(got, ["Версия 3.14 готова.", "Файл app.py!", "| a | b |"])


class VoiceIds(unittest.TestCase):
    def test_local_detection(self):
        self.assertTrue(p.is_local(p.DEFAULT_VOICE))
        self.assertFalse(p.is_local("en-US-BrianMultilingualNeural"))
        self.assertFalse(p.is_local(""))
        for v in p.VOICE_LABELS.values():
            self.assertTrue(re.fullmatch(r"piper:ru_RU-\w+-medium", v))


if __name__ == "__main__":
    unittest.main()
