"""Actual speech probes, independent of the UI, user text and playback queue."""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

MAX_AGE = 24 * 60 * 60
SAMPLES = {
    'ru': 'Здравствуйте. Проверяем голос: слова должны звучать ясно и спокойно.',
    'en': 'Hello. This is a voice check. The words should sound clear and natural.',
    'es': 'Hola. Esta es una prueba de voz. Las palabras deben sonar claras.',
    'zh': '你好。这是一段语音测试。希望声音清晰自然。',
    'hi': 'नमस्ते। यह आवाज की जांच है। शब्द साफ और स्वाभाविक होने चाहिए।',
    'ja': 'こんにちは。これは音声のテストです。自然で聞きやすい声を確認します。',
    'de': 'Guten Tag. Dies ist ein Sprachtest. Die Worte sollen klar klingen.',
    'fr': 'Bonjour. Ceci est un test de voix. Les mots doivent être clairs.',
}


def sample_text(voice: str) -> str:
    # Multilingual voices in this app are offered specifically for Russian.
    language = 'ru' if ':' in voice or 'Multilingual' in voice else voice[:2]
    return SAMPLES.get(language, SAMPLES['en'])


def recent_ok(record: dict | None, now: float | None = None) -> bool:
    if not isinstance(record, dict) or record.get('status') != 'ok':
        return False
    try:
        age = (time.time() if now is None else now) - float(record['checked_at'])
        return 0 <= age <= MAX_AGE
    except (KeyError, TypeError, ValueError):
        return False


def choices(voices: dict, records: dict, selected: str) -> list[str]:
    """Keep an unavailable selection visible; never substitute another ID."""
    labels = [label for label, voice in voices.items()
              if voice == selected or recent_ok(records.get(voice))]
    if selected and selected not in voices.values():
        labels.append(label_for(voices, selected))
    return labels


def label_for(voices: dict, voice: str) -> str:
    return next((label for label, value in voices.items() if value == voice),
                f'Сохранённый голос ({voice})')


def status_text(record: dict | None) -> str:
    if not record:
        return 'Не проверен'
    if record.get('status') == 'ok':
        return 'Проверен' if recent_ok(record) else 'Нужна новая проверка'
    return str(record.get('message') or 'Проверка не пройдена')


def load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return {key: value for key, value in data.items()
                if isinstance(key, str) and isinstance(value, dict)} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(path: Path, records: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


def failure_message(error: str) -> str:
    err = error.lower()
    if 'connectionclosedbeforeaudio' in err:
        return 'Сервис оборвал соединение'
    if 'incompleteaudio' in err:
        return 'Сервис прислал неполный звук'
    if 'noaudio' in err:
        return 'Сервис не вернул звук'
    if 'timeout' in err:
        return 'Сервис не ответил вовремя'
    if '403' in err or '429' in err:
        return 'Сервис отклонил запрос'
    return 'Проверка не пройдена: ' + error[:100]


def local_assets_ready(voice: str) -> bool:
    import vp_kokoro as kokoro
    import vp_piper as piper
    if piper.is_local(voice):
        model = piper.VOICES_DIR / (voice.split(':', 1)[1] + '.onnx')
        paths = [model, Path(str(model) + '.json')]
    elif kokoro.is_local(voice):
        name = voice.split(':', 1)[1]
        if name not in kokoro._VOICE_FILES:
            return False
        # All installed variants: checking must never trigger a model download.
        paths = [kokoro.KOKORO_DIR / rel for rel in (
            *kokoro._VOICE_FILES[name], *kokoro._VOICE_FILES_GPU[name],
            'ru_g2p.py', 'tokenizer.json', 'kokoro-config.json')]
    else:
        return True
    return all(p.is_file() and p.stat().st_size > 0 for p in paths)


def validate_audio(path: Path) -> dict:
    import miniaudio
    audio = miniaudio.decode_file(str(path), output_format=miniaudio.SampleFormat.FLOAT32,
                                 nchannels=1, sample_rate=24000)
    samples = audio.samples
    if len(samples) < 6000 or not all(math.isfinite(x) for x in samples):
        raise ValueError('Некорректные аудиоданные')
    peak = max(abs(x) for x in samples)
    if peak < 0.0001:
        raise ValueError('Вместо речи получена тишина')
    return {'audio_seconds': round(len(samples) / 24000, 3), 'peak': round(peak, 4)}


def probe(voice: str, directory: Path, *, synthesize=None, validate=None) -> dict:
    """A neutral, same-voice test. It never changes preferences or plays sound."""
    import vp_tts
    started = time.monotonic()
    previous_loop = getattr(vp_tts._tts_tls, 'loop', None)
    result = {'checked_at': time.time(), 'status': 'failed'}
    if not local_assets_ready(voice):
        return {**result, 'status': 'not_installed', 'message': 'Модель не установлена'}
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'probe.mp3'
    try:
        (synthesize or vp_tts._synthesize)(sample_text(voice), '+0%', path, voice)
        result.update((validate or validate_audio)(path))
        result.update(status='ok', message='Проверен')
    except Exception as exc:
        error = f'{type(exc).__name__}: {exc}'[:400]
        result.update(message=failure_message(error), error=error)
    finally:
        # This directory belongs to the caller; it is never the user audio cache.
        loop = getattr(vp_tts._tts_tls, 'loop', None)
        if loop is not None and loop is not previous_loop:
            loop.close()
            vp_tts._tts_tls.loop = None
    result['seconds'] = round(time.monotonic() - started, 3)
    return result
