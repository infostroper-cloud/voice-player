"""Regressions for vanished cache files and corrupt local synthesis; no audio device."""
import tempfile
import queue
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
import vp_kokoro
import vp_tts
import vp_player
import numpy as np


class MissingCache(unittest.TestCase):
    def test_click_missing_ready_file_requests_same_item_without_playing_or_skipping(self):
        with tempfile.TemporaryDirectory() as td:
            item = app.Item('missing', 'manual', 'a', '', 'Тест', 'Тест',
                            audio_path=Path(td) / 'missing.mp3', audio_ready=True,
                            render_revision=vp_tts.RENDER_REVISION,
                            played=True, parts_done=[Path(td) / 'missing.mp3'])
            ui = SimpleNamespace(queue_items=[item], _source_allows=lambda _: True,
                                 _prefetch_around=Mock(), _render_list=Mock(),
                                 _schedule_wave_anim=Mock(), player=Mock())
            app.VoicePlayerApp._play_index(ui, 0)
            self.assertFalse(item.audio_ready)
            self.assertFalse(item.played)
            self.assertEqual(item.parts_done, [])
            self.assertIsNone(item.audio_error)
            self.assertEqual(ui.current_idx, 0)
            self.assertFalse(ui.user_paused)
            ui._prefetch_around.assert_called_once_with(0)
            ui.player.load_and_play.assert_not_called()

    def test_old_cache_with_unreliable_voice_is_rebuilt_on_demand_without_deleting_it(self):
        with tempfile.TemporaryDirectory() as td:
            cached = Path(td) / 'old.mp3'
            cached.write_bytes(b'old mixed voice')
            item = app.Item('old', 'manual', 'a', '', 'Тест', 'Тест',
                            audio_path=cached, audio_ready=True, rendered_voice='ru-RU-DmitryNeural')
            ui = SimpleNamespace(queue_items=[item], _source_allows=lambda _: True,
                                 _prefetch_around=Mock(), _render_list=Mock(),
                                 _schedule_wave_anim=Mock(), player=Mock())
            app.VoicePlayerApp._play_index(ui, 0)
            self.assertFalse(item.audio_ready)
            self.assertEqual(cached.read_bytes(), b'old mixed voice')
            ui._prefetch_around.assert_called_once_with(0)


class KokoroSafety(unittest.TestCase):
    def test_alternating_voices_reuse_both_models(self):
        loaded = []
        def load(model, **kwargs):
            loaded.append(model)
            return SimpleNamespace(get_providers=lambda: ['CUDAExecutionProvider'])
        ort = SimpleNamespace(set_default_logger_severity=lambda _: None,
                              get_available_providers=lambda: ['CUDAExecutionProvider'],
                              SessionOptions=SimpleNamespace, InferenceSession=load)
        def assets(name, use_gpu=False):
            return Path(name + ('.gpu' if use_gpu else '.cpu')), Path(name + '.bin')
        with patch.dict(sys.modules, onnxruntime=ort), \
             patch.object(vp_kokoro.vp_piper, 'register_cuda_dlls'), \
             patch.object(vp_kokoro, '_ensure_assets', side_effect=assets), \
             patch.object(vp_kokoro, '_sessions', {}), \
             patch.object(vp_kokoro, '_styles', {'dima': object(), 'sveta': object()}), \
             patch.object(vp_kokoro, '_g2p', object()), \
             patch.object(vp_kokoro, '_g2p_cuda', True), \
             patch.object(vp_kokoro, '_DEVICE_MODE', 'gpu'):
            for name in ('dima', 'sveta', 'dima', 'sveta'):
                vp_kokoro._get_engine('kokoro:' + name)
        self.assertEqual(loaded, ['dima.gpu', 'sveta.gpu'])

    def test_nonfinite_audio_is_rejected_instead_of_becoming_silence_and_crackle(self):
        for value in (np.nan, np.inf, -np.inf):
            with self.subTest(value=value), self.assertRaises(ValueError):
                vp_kokoro._master_audio(np.array([0., .1, value, -.1], dtype=np.float32), np)

    def test_finite_audio_mastering_stays_finite_and_bounded(self):
        out = vp_kokoro._master_audio(np.sin(np.arange(1000) * .1).astype(np.float32), np)
        self.assertTrue(np.isfinite(out).all())
        self.assertLessEqual(float(np.abs(out).max()), 1.0)


class VoiceAndWorkerRecovery(unittest.TestCase):
    def test_cloud_access_rejection_does_not_launch_another_request(self):
        class Rejected(Exception):
            status = 403
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(sys.modules, {'edge_tts.exceptions': SimpleNamespace(EdgeTTSException=ValueError)}), \
             patch.object(vp_tts, '_synthesize_inproc', side_effect=Rejected('denied')), \
             patch('subprocess.Popen') as child:
            with self.assertRaises(Rejected):
                vp_tts._synthesize('Тест', '+0%', Path(td)/'test.mp3', 'ru-RU-DmitryNeural')
            child.assert_not_called()

    def test_child_uses_parents_library_path_and_keeps_selected_voice(self):
        import json
        edge_file = Path('isolated-edge-library/edge_tts/__init__.py').resolve()
        def child(args, **kwargs):
            self.assertEqual(args[-1], str(edge_file.parent.parent))
            self.assertEqual(args[-4], 'ru-RU-DmitryNeural')
            Path(args[4]).write_bytes(b'audio')
            Path(args[5]).write_text(json.dumps({'sents': [], 'words': []}))
            Path(args[8]).write_text('ok')
            return SimpleNamespace(poll=lambda: 0)
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(sys.modules, {'edge_tts': SimpleNamespace(__file__=str(edge_file)),
                                      'edge_tts.exceptions': SimpleNamespace(EdgeTTSException=ValueError)}), \
             patch.object(vp_tts, '_synthesize_inproc', side_effect=RuntimeError('event loop failure')), \
             patch('subprocess.Popen', side_effect=child):
            self.assertEqual(vp_tts._synthesize('Тест', '+0%', Path(td)/'test.mp3', 'ru-RU-DmitryNeural'), ([], []))

    def test_cloud_disconnect_status_names_voice_and_does_not_promise_auto_retry(self):
        item = app.Item('err', 'manual', 'a', '', 'Тест', 'Тест',
                        audio_error='ConnectionClosedBeforeAudio: closed',
                        rendered_voice='ru-RU-DmitryNeural')
        ui = SimpleNamespace(_set_status=Mock(), _net_offline=False)
        app.VoicePlayerApp._on_render_done(ui, item)
        status = ui._set_status.call_args.args[0]
        self.assertIn('Дмитрий', status)
        self.assertIn('повторите вручную', status)
        self.assertFalse(app.VoicePlayerApp._maybe_auto_retry(ui, item))

    def test_truncated_cloud_response_never_overwrites_existing_audio(self):
        class TruncatedStream:
            async def stream(self):
                yield {'type': 'audio', 'data': b'incomplete'}
                raise RuntimeError('IncompleteAudio')
        comm = Mock(return_value=TruncatedStream())
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(sys.modules, edge_tts=SimpleNamespace(Communicate=comm)):
            dest = Path(td) / 'keep.mp3'
            dest.write_bytes(b'previous complete audio')
            with self.assertRaisesRegex(RuntimeError, 'IncompleteAudio'):
                vp_tts._synthesize_inproc('Тест', '+0%', dest, 'ru-RU-DmitryNeural')
            self.assertEqual(dest.read_bytes(), b'previous complete audio')
            comm.assert_called_once()
            self.assertEqual(comm.call_args.args[1], 'ru-RU-DmitryNeural')
            self.assertEqual(comm.call_args.kwargs['max_retries'], 1)

    def test_cloud_start_is_short_and_delivered_before_background_requests(self):
        text = 'Проверяем длинный текст без потери слов и без ожидания всего документа. ' * 15
        item = app.Item('fast', 'manual', 'a', '', text, text)
        calls, ready = [], []
        def synth(body, rate, path, voice):
            if calls:
                self.assertTrue(ready, 'background request started before first playable part')
            calls.append(body)
            path.write_bytes(body.encode('utf-8'))
            return [(0, 1, body)], []
        with tempfile.TemporaryDirectory() as td:
            vp_tts.render_audio_blocking(item, voice='en-US-BrianMultilingualNeural', audio_dir=Path(td),
                                         synthesize_fn=synth, on_part=lambda it: ready.append(len(it.parts_done)))
        self.assertLessEqual(len(calls[0]), 60)
        self.assertTrue(all(len(part) <= 300 for part in calls))
        self.assertTrue(item.audio_ready)
        self.assertFalse(item.more_parts)

    def test_long_successful_transfer_has_time_to_finish(self):
        self.assertGreater(vp_tts._cloud_timeout_seconds('Текст ' * 45), 12)
        self.assertLessEqual(vp_tts._cloud_timeout_seconds('Текст ' * 1000), vp_tts.TTS_TIMEOUT_S)

    def test_pool_thread_releases_event_loop_after_synthesis(self):
        loop = Mock()
        with patch.object(vp_tts, '_tts_tls', SimpleNamespace(loop=loop)), \
             patch.object(vp_tts, '_synthesize_with_retries', side_effect=RuntimeError('network failure')):
            with self.assertRaisesRegex(RuntimeError, 'network failure'):
                vp_tts._synthesize_pool_part()
            loop.close.assert_called_once()
            self.assertIsNone(vp_tts._tts_tls.loop)

    def test_cloud_failure_never_changes_voice_or_repeats_outer_request(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.object(vp_tts, '_synthesize', side_effect=RuntimeError('NoAudioReceived')) as synth, \
             patch.object(vp_tts, '_find_local_fallback_voice', return_value='kokoro:dima') as fallback:
            with self.assertRaisesRegex(RuntimeError, 'NoAudioReceived'):
                vp_tts._synthesize_with_retries('Тест', '+0%', Path(td) / 'test.mp3',
                                                'ru-RU-DmitryNeural', 'test')
            synth.assert_called_once()
            fallback.assert_not_called()
            self.assertEqual(synth.call_args.args[-1], 'ru-RU-DmitryNeural')

    def test_no_audio_error_stays_visible_without_automatic_retry(self):
        item = app.Item('err', 'manual', 'a', '', 'Тест', 'Тест', audio_error='NoAudioReceived')
        self.assertFalse(app.VoicePlayerApp._maybe_auto_retry(SimpleNamespace(), item))

    def test_russian_kokoro_is_not_replaced_when_language_detection_is_enabled(self):
        item = app.Item('ru', 'manual', 'a', '', 'Привет, проверка русского голоса.', '')
        def synth(text, rate, dest, voice):
            self.assertEqual(voice, 'kokoro:dima')
            dest.write_bytes(b'audio')
            return [(0, 1, text)], []
        with tempfile.TemporaryDirectory() as td:
            vp_tts.render_audio_blocking(item, voice='kokoro:dima', auto_voice_lang=True,
                                         audio_dir=Path(td), synthesize_fn=synth)
        self.assertTrue(item.audio_ready)
        self.assertEqual(item.rendered_voice, 'kokoro:dima')

    def test_unexpected_render_failure_does_not_kill_worker(self):
        first = app.Item('bad', 'manual', 'a', '', 'Первый', '')
        second = app.Item('good', 'manual', 'a', '', 'Второй', '')
        work = queue.PriorityQueue()
        work.put((0, 0, first)); work.put((1, 1, second))
        stopped = threading.Event()
        ui = SimpleNamespace(stop_event=stopped, render_queue=work,
                             _render_seq_lock=threading.Lock(), _rendering_ids=set(),
                             _author_voices={}, _voice='kokoro:dima', player=object(),
                             _ui_after=Mock(), _schedule_wave_anim=Mock(),
                             _brief_mode_on=False, _auto_voice_lang_on=False,
                             root=SimpleNamespace(after=Mock()), _request_render=Mock(),
                             _maybe_auto_retry=lambda _: False)
        seen = []
        def render(item, **kwargs):
            seen.append(item.id)
            if item is first:
                raise RuntimeError('synthetic failure')
            stopped.set()
        with patch.object(app, 'render_audio_blocking', side_effect=render):
            app.VoicePlayerApp._render_worker_loop(ui)
        self.assertEqual(seen, ['bad', 'good'])
        self.assertIn('synthetic failure', first.audio_error)
        self.assertEqual(ui._rendering_ids, set())

    def test_output_format_recovery_opens_replacement_stream_once(self):
        # No real stream/thread/device: exercise only load_and_play's recovery.
        player = vp_player.StreamPlayer.__new__(vp_player.StreamPlayer)
        player._lock = threading.RLock()
        player._stream = None
        player._sr = 24000; player._ch = 1; player._gen = 0
        player._pick_target_sr = lambda: 24000
        player._open_stream = Mock(side_effect=[RuntimeError('unsupported format'), None])
        def decode(path, **kwargs):
            channels = kwargs['nchannels']
            return SimpleNamespace(samples=[0.] * 100 * channels, nchannels=channels,
                                   sample_rate=kwargs['sample_rate'])
        with patch.object(vp_player._miniaudio, 'decode_file', side_effect=decode), \
             patch.object(vp_player, '_np', np), \
             patch.object(vp_player, '_sd', SimpleNamespace(query_devices=lambda **kw: {'default_samplerate': 48000, 'max_output_channels': 2})):
            player.load_and_play('synthetic.mp3', 1.0)
        self.assertEqual(player._open_stream.call_count, 2)
        self.assertEqual(player._sr, 48000)


if __name__ == '__main__':
    unittest.main()
