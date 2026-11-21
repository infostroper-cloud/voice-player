# -*- coding: utf-8 -*-
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import vp_piper
import vp_text
import vp_tts


class TestPronunciationV2(unittest.TestCase):
    def test_versions_currencies_and_multipliers(self):
        out = vp_text._smart_normalize("Релиз v1.2.24 стоит $12 или €10, ускорение 2.5×, около ~15 мс.")
        self.assertIn("версия 1.2.24", out)
        self.assertIn("12 долларов", out)
        self.assertIn("10 евро", out)
        self.assertIn("2.5 икс", out)
        self.assertIn("около 15 миллисекунд", out)

    def test_yo_restoration_and_abbreviations(self):
        out = vp_text._smart_normalize("Крон включен, файл сохранен, т.е. см. кол-во и т.н. 100K строк.")
        self.assertIn("включён", out)
        self.assertIn("сохранён", out)
        self.assertIn("то есть", out)
        self.assertIn("смотри", out)
        self.assertIn("количество", out)
        self.assertIn("так называемый", out)
        self.assertIn("100 тысяч", out)

    def test_piper_speakable_versions_and_terms(self):
        out = vp_piper.speakable("Обновлён webhook и PKCE для v1.2.24, rebase прошёл.")
        self.assertIn("версия 1 точка 2 точка 24" if "точка" in out else "версия 1.2.24", out)
        self.assertIn("вебхук", out)
        self.assertIn("пи кей си и", out)
        self.assertIn("ребейз", out)

    def test_brief_text_keeps_outcome_and_short_text_unchanged(self):
        short = "Короткий ответ: всё работает."
        self.assertEqual(vp_text.brief_text(short), short)
        long_msg = (
            "Начинаю проверку проекта и всех зависимостей в репозитории. "
            "Просмотрен первый промежуточный каталог с временными артефактами и логами. "
            "Просмотрен второй промежуточный каталог с резервными файлами и кэшем. "
            "Просмотрен третий промежуточный каталог со старыми логами и сборками. "
            "Просмотрен четвёртый промежуточный каталог для анализа структуры модулей. "
            "Просмотрен пятый промежуточный каталог с конфигурациями и тестами. "
            "Итог: все 87 тестов пройдены успешно, ошибка рендера исправлена. "
            "Следующий шаг: перезапустите плеер."
        )
        b = vp_text.brief_text(long_msg, max_sentences=4, max_chars=450)
        self.assertLess(len(b), len(long_msg))
        self.assertIn("Начинаю проверку", b)
        self.assertIn("87 тестов пройдены успешно", b)
        self.assertIn("перезапустите плеер", b)

    def test_render_audio_blocking_brief_mode(self):
        long_msg = "Первое предложение. " + ("Промежуточная строка с деталями. " * 20) + "Итог: готово."
        captured = []

        def fake_synth(text, rate, mp3_path, voice):
            captured.append(text)
            Path(mp3_path).write_bytes(b"ID3test")
            return []

        item = SimpleNamespace(
            id="brief-test", text=long_msg, parts_done=[], parts_fed=0,
            audio_path=None, audio_ready=False, audio_error="", more_parts=False,
            marks=[], rendered_voice="", deleted=False, source="codex",
        )
        with tempfile.TemporaryDirectory() as td:
            vp_tts.render_audio_blocking(
                item, voice="en-US-BrianMultilingualNeural",
                audio_dir=Path(td), synthesize_fn=fake_synth, brief=True,
            )
        self.assertTrue(captured)
        self.assertLess(len(captured[0]), len(long_msg))

    def test_auto_voice_lang_switches_russian_piper_to_english_when_enabled(self):
        seen_voices = []

        def fake_synth(text, rate, mp3_path, voice):
            seen_voices.append(voice)
            Path(mp3_path).write_bytes(b"ID3test")
            return []

        for flag in (False, True):
            item = SimpleNamespace(
                id=f"lang-{flag}", text="Hello world, all unit tests passed cleanly.",
                parts_done=[], parts_fed=0, audio_path=None, audio_ready=False,
                audio_error="", more_parts=False, marks=[], rendered_voice="",
                deleted=False, source="codex",
            )
            with tempfile.TemporaryDirectory() as td:
                vp_tts.render_audio_blocking(
                    item, voice="piper:ru_RU-dmitri-medium",
                    audio_dir=Path(td), synthesize_fn=fake_synth, auto_voice_lang=flag,
                )
        self.assertEqual(seen_voices[0], "piper:ru_RU-dmitri-medium")
        self.assertNotEqual(seen_voices[1], "piper:ru_RU-dmitri-medium")

    def test_cyrillic_abbrev_case_sensitive_keeps_preposition_po(self):
        out = vp_text._apply_pronounce(
            "Все файлы сверены по списку и ПО обновлено.",
            vp_text.DEFAULT_PRONOUNCE,
        )
        self.assertIn("по списку", out)
        self.assertIn("пэ-о обновлено", out)

    def test_inline_code_numbers_and_empty_brackets_cleaned(self):
        cleaned = vp_text._clean_for_tts(
            "Плюс `ffmpeg` на 120–200 символов (   ), вместо 2,000, путь `D:\\OneDrive\\audio`."
        )
        self.assertIn("ffmpeg", cleaned)
        self.assertIn("120 — 200", cleaned)
        self.assertIn("2000", cleaned)
        self.assertIn("audio", cleaned)
        self.assertNotIn("(", cleaned)

    def test_prosody_ranges_versions_and_sha256(self):
        vp_text._PRONOUNCE.update(vp_text.DEFAULT_PRONOUNCE)
        cleaned = vp_text._clean_for_tts("Сценарий 3.0 проверен от 120–200 символов по SHA-256.")
        self.assertIn("3 ноль", cleaned)
        self.assertIn("от 120 до 200", cleaned)
        self.assertIn("ша двести пятьдесят шесть", cleaned)

    def test_kokoro_master_audio_normalizes_and_clips(self):
        import numpy as np
        import vp_kokoro
        raw = np.array([0.05, -0.05, 0.2, -0.2, 0.1, -0.1], dtype=np.float32)
        out = vp_kokoro._master_audio(raw, np)
        self.assertEqual(out.shape, raw.shape)
        self.assertLessEqual(float(np.max(np.abs(out))), 0.91)


if __name__ == "__main__":
    unittest.main()
