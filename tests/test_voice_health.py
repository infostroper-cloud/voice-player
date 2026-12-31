import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import vp_voice_health as health


class VoiceHealth(unittest.TestCase):
    def test_only_verified_choices_without_substituting_unavailable_selection(self):
        voices = {'Working': 'b', 'Failed': 'd', 'Unknown': 'x'}
        records = {'b': {'status': 'ok', 'checked_at': time.time()},
                   'd': {'status': 'failed', 'checked_at': time.time()}}
        self.assertEqual(health.choices(voices, records, 'b'), ['Working'])
        self.assertEqual(health.choices(voices, records, 'd'), ['Working', 'Failed'])
        self.assertIn(health.label_for(voices, 'old-id'), health.choices(voices, records, 'old-id'))

    def test_expired_or_future_or_invalid_success_is_not_verified(self):
        for timestamp in (0, 100001, 'bad', float('nan'), None):
            self.assertFalse(health.recent_ok({'status': 'ok', 'checked_at': timestamp}, now=100000))
        self.assertTrue(health.recent_ok({'status': 'ok', 'checked_at': 99999}, now=100000))

    def test_probe_keeps_exact_voice_and_checks_real_file_before_success(self):
        voice = 'ru-RU-DmitryNeural'
        def synth(text, rate, path, actual):
            self.assertEqual(actual, voice)
            self.assertIn('Здравствуйте', text)
            path.write_bytes(b'test')
        def validate(path):
            self.assertEqual(path.read_bytes(), b'test')
            return {'audio_seconds': 1.0}
        with tempfile.TemporaryDirectory() as td:
            record = health.probe(voice, Path(td), synthesize=synth, validate=validate)
        self.assertTrue(health.recent_ok(record))

    def test_failed_probe_does_not_trust_a_previous_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td); (path/'probe.mp3').write_bytes(b'old')
            validate = Mock()
            result = health.probe('ru-RU-DmitryNeural', path,
                                  synthesize=Mock(side_effect=RuntimeError('NoAudioReceived')), validate=validate)
            self.assertEqual(result['status'], 'failed')
            validate.assert_not_called()

    def test_missing_local_model_does_not_download_or_synthesize(self):
        synth = Mock()
        with tempfile.TemporaryDirectory() as td, patch.object(health, 'local_assets_ready', return_value=False):
            result = health.probe('kokoro:dima', Path(td), synthesize=synth)
        self.assertEqual(result['status'], 'not_installed')
        synth.assert_not_called()

    def test_decoder_rejects_silent_nonfinite_and_short_files(self):
        import miniaudio
        for samples in ([0.0]*8000, [0.2]*8000+[float('nan')], [.2]*100):
            with patch.object(miniaudio, 'decode_file', return_value=SimpleNamespace(samples=samples)):
                with self.assertRaises(ValueError):
                    health.validate_audio(Path('test.mp3'))

    def test_state_survives_restart_and_corrupt_state_is_safe(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)/'state.json'
            data = {'voice': {'status': 'ok', 'checked_at': time.time()}}
            health.save(path, data)
            self.assertEqual(health.load(path), data)
            path.write_text('{broken', encoding='utf-8')
            self.assertEqual(health.load(path), {})

    def test_multilingual_voices_checked_with_russian_and_native_with_native_language(self):
        self.assertEqual(health.sample_text('en-US-BrianMultilingualNeural'), health.SAMPLES['ru'])
        self.assertEqual(health.sample_text('de-DE-ConradNeural'), health.SAMPLES['de'])

    def test_render_failure_revokes_previous_probe_without_changing_selection(self):
        import app
        voice = 'ru-RU-DmitryNeural'
        ui = SimpleNamespace(_voice=voice, _voice_health={voice:{'status':'ok','checked_at':time.time()}},
                             _refresh_voice_choices=Mock(), _set_status=Mock(), _net_offline=False)
        item = app.Item('failed','manual','test','','Текст','Текст',rendered_voice=voice,
                        audio_error='ConnectionClosedBeforeAudio: closed')
        with tempfile.TemporaryDirectory() as td, patch.object(app,'VOICE_HEALTH_FILE',Path(td)/'health.json'):
            app.VoicePlayerApp._on_render_done(ui,item)
        self.assertEqual(ui._voice, voice)
        self.assertFalse(health.recent_ok(ui._voice_health[voice]))
        ui._refresh_voice_choices.assert_called_once()


if __name__ == '__main__':
    unittest.main()
