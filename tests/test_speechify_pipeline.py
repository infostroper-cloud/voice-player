# -*- coding: utf-8 -*-
"""Тесты ускорений уровня Speechify: прямой кэш PCM без декодирования MP3,
микро-первый чанк для локальных голосов, слоговое караоке, голосовые сводки кода и отмена синтеза."""
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np
import app
import vp_layout
import vp_player
import vp_text
import vp_tts


class TestSpeechifyPipeline(unittest.TestCase):
    def test_in_memory_pcm_cache_bypasses_mp3_decode_on_play_and_append(self):
        with tempfile.TemporaryDirectory() as td:
            p0 = Path(td) / "part0.mp3"
            p1 = Path(td) / "part1.mp3"
            samples0 = np.linspace(-0.2, 0.2, 4800, dtype=np.float32)
            samples1 = np.linspace(0.2, -0.2, 4800, dtype=np.float32)
            vp_player.put_pcm_cache(p0, samples0, 24000, 1)
            vp_player.put_pcm_cache(p1, samples1, 24000, 1)

            player = vp_player.StreamPlayer.__new__(vp_player.StreamPlayer)
            player._lock = threading.RLock()
            player._stream = None
            player._sr = 24000
            player._ch = 1
            player._gen = 0
            player._src = None
            player._out = None
            player._out_pos = 0
            player._seg_src_start = 0
            player._stretched_up_to = 0
            player._tsm = None
            player._speed = 1.0
            player._target_speed = 1.0
            player._seek_req = None
            player._finished = False
            player._paused = False
            player._has = False
            player._speed_evt = threading.Event()
            player._pick_target_sr = lambda: 24000
            player._open_stream = Mock()

            with patch.object(vp_player._miniaudio, "decode_file") as decode_mock:
                player.load_and_play(p0, 1.0)
                gen = player.generation()
                ok = player.append_file(p1, gen)
                self.assertTrue(ok)
                decode_mock.assert_not_called()
                self.assertEqual(player._src.shape[0], 9600)

    def test_local_kokoro_uses_micro_first_chunk_for_instant_first_audio(self):
        text = "Первое короткое предложение сразу в эфир. " + (
            "Длинное продолжение ответа нейросети с подробным техническим разбором всех шагов. " * 10
        )
        item = app.Item("local-fast", "codex", "Codex", "", text, text)
        calls, on_part_counts = [], []

        def fake_synth(body, rate, path, voice):
            calls.append(body)
            Path(path).write_bytes(body.encode("utf-8"))
            return [(0.0, 1.0, body)], []

        with tempfile.TemporaryDirectory() as td:
            vp_tts.render_audio_blocking(
                item,
                voice="kokoro:masha",
                audio_dir=Path(td),
                synthesize_fn=fake_synth,
                on_part=lambda it: on_part_counts.append(len(it.parts_done)),
            )
        self.assertGreater(len(calls), 2)
        self.assertLessEqual(len(calls[0]), 65)
        self.assertEqual(on_part_counts[0], 1)
        self.assertTrue(item.audio_ready)

    def test_syllable_and_pause_weighted_word_marks(self):
        sent = "В 2026 году, синхронизация работает быстро."
        marks = vp_text._derive_word_marks(sent, [(0.0, 10.0, 0, len(sent))])
        by_word = {sent[a:b]: (e - s) for (s, e, a, b) in marks}
        # Предлог «В» должен занимать в несколько раз меньше времени, чем 4-значный год и 5-сложное слово
        self.assertLess(by_word["В"] * 3.0, by_word["2026"])
        self.assertLess(by_word["В"] * 3.5, by_word["синхронизация"])
        # Слово с запятой «году,» должно быть длиннее такого же 2-сложного слова без паузы
        w_pause = vp_text._spoken_word_weight("году,")
        w_plain = vp_text._spoken_word_weight("году")
        self.assertGreater(w_pause, w_plain + 0.7)

    def test_code_summary_checkboxes_and_file_links_cleaned_and_mapped(self):
        raw = (
            "Проверил [app.py](file:///D:/AI/projects/pro/voice-player/app.py) и file:///D:/AI/test_run.py:\n\n"
            "- [x] Первый пункт готов\n"
            "- [ ] Второй пункт в работе\n\n"
            "```python\n"
            "def hello():\n"
            "    return 42\n"
            "```\n\n"
            "Финал."
        )
        spoken = vp_text._clean_for_tts(raw, summarize_code=True)
        self.assertIn("Блок кода на Пайтон, 2 строки.", spoken)
        self.assertIn("app.py", spoken)
        self.assertIn("testrun.py", spoken)
        self.assertNotIn("file://", spoken)
        self.assertNotIn("[x]", spoken)
        self.assertNotRegex(spoken.lower(), r"\bикс\s+первый")

        segs = vp_layout.document_segments(
            spoken, raw, lambda s: vp_text._clean_for_tts(s, summarize_code=True)
        )
        code_seg = next(s for s in segs if s.get("style") == "code")
        self.assertGreater(code_seg["b"], code_seg["a"])
        self.assertIn("Блок кода", spoken[code_seg["a"]:code_seg["b"]])


if __name__ == "__main__":
    unittest.main()
