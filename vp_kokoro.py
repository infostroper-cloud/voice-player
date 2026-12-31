"""Локальная нейросетевая озвучка через Kokoro-82M (StyleTTS2 ONNX, уровень Speechify).

Работает полностью на этом компьютере через onnxruntime, без зависимости от серверов Microsoft.
Модель (~138 МБ) и словарь ударений RUAccent автоматически скачиваются при первом выборе голоса.
"""
import importlib.util
import json
import os
import re
import threading
from functools import lru_cache
from pathlib import Path

import vp_piper

VOICE_PREFIX = "kokoro:"
KOKORO_DIR = Path.home() / ".voice-player" / "kokoro"
HF_REPO = "zaakirio/kokoro-ru"
SAMPLE_RATE = 24000
SENTENCE_PAUSE_S = 0.20
MP3_BITRATE = 128
MAX_IPA_LEN = 480

VOICE_LABELS = {
    "Света — на компьютере, женский (Kokoro)": VOICE_PREFIX + "sveta",
    "Маша — на компьютере, женский (Kokoro)": VOICE_PREFIX + "masha",
    "Дима — на компьютере, мужской (Kokoro)": VOICE_PREFIX + "dima",
}

_VOICE_FILES = {
    "sveta": ("onnx/model_quantized.onnx", "voices/sveta.bin"),
    "masha": ("onnx/model_quantized.onnx", "voices/masha.bin"),
    "dima": ("onnx/model_dima_quantized.onnx", "voices/dima.bin"),
}

_VOICE_FILES_GPU = {
    "sveta": ("onnx/model.onnx", "voices/sveta.bin"),
    "masha": ("onnx/model.onnx", "voices/masha.bin"),
    "dima": ("onnx/model_dima.onnx", "voices/dima.bin"),
}

_lock = vp_piper._lock
_g2p = None
_g2p_cuda = None
_sessions = {}
_styles = {}
_DEVICE_MODE = "auto"


def set_device_mode(mode: str) -> None:
    """Переключить режим вычислений для Kokoro (auto / gpu / cpu)."""
    global _DEVICE_MODE, _g2p, _g2p_cuda
    m = (mode or "auto").strip().lower()
    if m not in ("auto", "gpu", "cpu"):
        m = "auto"
    with _lock:
        if m != _DEVICE_MODE:
            _DEVICE_MODE = m
            _sessions.clear()
            _g2p = None
            _g2p_cuda = None


def is_local(voice: str) -> bool:
    return bool(voice) and voice.startswith(VOICE_PREFIX)


def is_available() -> bool:
    return all(
        importlib.util.find_spec(m) is not None
        for m in ("onnxruntime", "numpy", "piper", "lameenc", "ruaccent", "huggingface_hub")
    )


def _ensure_assets(name: str, use_gpu: bool = False) -> tuple:
    from huggingface_hub import hf_hub_download

    if name not in _VOICE_FILES:
        name = "sveta"
    table = _VOICE_FILES_GPU if use_gpu else _VOICE_FILES
    onnx_rel, style_rel = table[name]
    KOKORO_DIR.mkdir(parents=True, exist_ok=True)

    for fname in ("ru_g2p.py", "tokenizer.json", "kokoro-config.json"):
        target = KOKORO_DIR / fname
        if not target.is_file() or target.stat().st_size == 0:
            hf_hub_download(repo_id=HF_REPO, filename=fname, local_dir=str(KOKORO_DIR))

    onnx_path = KOKORO_DIR / onnx_rel
    if not onnx_path.is_file() or onnx_path.stat().st_size == 0:
        hf_hub_download(repo_id=HF_REPO, filename=onnx_rel, local_dir=str(KOKORO_DIR))

    style_path = KOKORO_DIR / style_rel
    if not style_path.is_file() or style_path.stat().st_size == 0:
        hf_hub_download(repo_id=HF_REPO, filename=style_rel, local_dir=str(KOKORO_DIR))

    return onnx_path, style_path


class _KokoroRuG2P:
    """RUAccent + ru_g2p + встроенный espeakbridge из piper (без misaki/phonemizer)."""

    def __init__(self, base_dir: Path, use_cuda: bool = False):
        import importlib.util as ilu
        from ruaccent import RUAccent

        spec = ilu.spec_from_file_location("_kokoro_ru_g2p", str(base_dir / "ru_g2p.py"))
        mod = ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self._mod = mod

        self._accent = RUAccent()
        loaded = False
        if use_cuda:
            try:
                self._accent.load(omograph_model_size="turbo3.1", use_dictionary=True, tiny_mode=True, device="CUDA")
                loaded = True
            except Exception:
                self._accent = RUAccent()
        if not loaded:
            self._accent.load(omograph_model_size="turbo3.1", use_dictionary=True, tiny_mode=True, device="CPU")
        mod._patch_token_type_ids(self._accent)

        tok_data = json.loads((base_dir / "tokenizer.json").read_text(encoding="utf-8"))
        self._vocab = tok_data["model"]["vocab"]
        self._cached_ids = lru_cache(maxsize=2048)(self._text_to_ids_uncached)

    def _phonemize_espeak(self, marked: str) -> str:
        from piper import espeakbridge

        vp_piper.ensure_espeak("ru")
        parts = []
        for ph, term, _eos in espeakbridge.get_phonemes(marked):
            ph = re.sub(r"\([^)]+\)", "", ph)
            parts.append(ph + term)
        return " ".join(p.strip() for p in parts if p.strip())

    def _accent_safe(self, text: str) -> str:
        """Безопасная расстановка ударений: режет длинные фразы на куски <= 240 символов,
        чтобы DistilBERT в RUAccent не падал на превышении лимита 512 токенов."""
        if not text:
            return text
        if len(text) <= 240:
            try:
                return self._accent.process_all(text)
            except Exception:
                return text
        words = text.split(" ")
        chunks, cur, cur_len = [], [], 0
        for w in words:
            if cur and cur_len + 1 + len(w) > 240:
                chunks.append(" ".join(cur))
                cur, cur_len = [w], len(w)
            else:
                cur.append(w)
                cur_len += (1 if cur_len else 0) + len(w)
        if cur:
            chunks.append(" ".join(cur))
        out = []
        for ch in chunks:
            try:
                out.append(self._accent.process_all(ch))
            except Exception:
                out.append(ch)
        return " ".join(out)

    def _text_to_ids_uncached(self, text: str) -> tuple:
        text = re.sub(r"(?m)^(\d{1,2})\.\s+", r"\1, ", text)  # «1. Текст» читаем плавно, без обрыва «Один.»
        spoken = vp_piper.speakable(text)
        bracketed = self._mod.RuG2P._brackets(spoken)
        marked = self._mod._plus_to_acute(self._accent_safe(bracketed))
        marked = self._mod.respell(marked.lower())
        ps = self._phonemize_espeak(marked)
        for old, new in self._mod.NORMALIZE.items():
            ps = ps.replace(old, new)
        ps = self._mod.lengthen_sch(self._mod.reduce_vowels(ps))
        ps = re.sub(r"\s+", " ", ps).strip()
        return tuple(self._vocab[c] for c in ps if c in self._vocab)

    def text_to_ids(self, text: str) -> list:
        return list(self._cached_ids(text))


def _get_engine(voice: str):
    global _g2p, _g2p_cuda
    import numpy as np
    if hasattr(vp_piper, "register_cuda_dlls"):
        vp_piper.register_cuda_dlls()
    import onnxruntime as ort
    ort.set_default_logger_severity(3)

    name = voice[len(VOICE_PREFIX):] if is_local(voice) else "sveta"
    if name not in _VOICE_FILES:
        name = "sveta"

    gpu_provs = []
    if _DEVICE_MODE != "cpu":
        avail = set(ort.get_available_providers())
        gpu_provs = [p for p in ("CUDAExecutionProvider", "DmlExecutionProvider", "CoreMLExecutionProvider") if p in avail]
    want_cuda = "CUDAExecutionProvider" in gpu_provs
    want_gpu = bool(gpu_provs)

    try:
        onnx_path, style_path = _ensure_assets(name, use_gpu=want_gpu)
    except Exception:
        want_gpu = False
        want_cuda = False
        gpu_provs = []
        onnx_path, style_path = _ensure_assets(name, use_gpu=False)

    if _g2p is None or _g2p_cuda != want_cuda:
        _g2p = _KokoroRuG2P(KOKORO_DIR, use_cuda=want_cuda)
        _g2p_cuda = want_cuda

    onnx_key = str(onnx_path)
    if onnx_key not in _sessions:
        # Мужская и женская модели чередуются даже между предложениями двух
        # воркеров. Их вытеснение здесь заставляло постоянно загружать 325 МБ.
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = min(4, max(2, (os.cpu_count() or 4) // 2))
        provs = (gpu_provs + ["CPUExecutionProvider"]) if gpu_provs else ["CPUExecutionProvider"]
        loaded_sess = None
        if gpu_provs:
            try:
                s = ort.InferenceSession(onnx_key, sess_options=opts, providers=provs)
                if any(p != "CPUExecutionProvider" for p in s.get_providers()):
                    loaded_sess = s
            except Exception:
                loaded_sess = None
        if loaded_sess is None:
            cpu_onnx_path, style_path = _ensure_assets(name, use_gpu=False)
            loaded_sess = ort.InferenceSession(
                str(cpu_onnx_path), sess_options=opts, providers=["CPUExecutionProvider"]
            )
        # Ключ запрошенной модели сохраняем и при CPU fallback: иначе следующий
        # вызов повторяет неудачную инициализацию GPU и снова загружает CPU.
        _sessions[onnx_key] = loaded_sess

    if name not in _styles:
        _styles[name] = np.fromfile(str(style_path), dtype=np.float32).reshape(-1, 256)

    return _g2p, _sessions[onnx_key], _styles[name]


_warmed_voices: set[str] = set()


def is_model_cached(voice: str) -> bool:
    """Проверить, скачаны ли файлы модели Kokoro на диск (чтобы прогрев не качал 325 МБ без спроса)."""
    name = voice[len(VOICE_PREFIX):] if is_local(voice) else "sveta"
    if name not in _VOICE_FILES:
        return False
    base_ok = all((KOKORO_DIR / f).is_file() and (KOKORO_DIR / f).stat().st_size > 0
                  for f in ("ru_g2p.py", "tokenizer.json", "kokoro-config.json"))
    if not base_ok:
        return False
    cpu_onnx, style_rel = _VOICE_FILES[name]
    gpu_onnx, _ = _VOICE_FILES_GPU[name]
    style_ok = (KOKORO_DIR / style_rel).is_file() and (KOKORO_DIR / style_rel).stat().st_size > 0
    onnx_ok = any((KOKORO_DIR / rel).is_file() and (KOKORO_DIR / rel).stat().st_size > 0
                  for rel in (cpu_onnx, gpu_onnx))
    return style_ok and onnx_ok


def preload(voice: str, *, run_warmup: bool = True) -> None:
    """Загрузить модель Kokoro заранее и прогреть ядра ONNX/CUDA на коротком буфере (0.15с старт)."""
    import numpy as np

    with _lock:
        g2p, sess, style_pack = _get_engine(voice)
        if not run_warmup or voice in _warmed_voices:
            return
        ids = g2p.text_to_ids("Ок.")[:16]
    if ids:
        try:
            input_names = {i.name for i in sess.get_inputs()}
            idx = min(max(len(ids) - 1, 0), len(style_pack) - 1)
            feed = {
                "input_ids": np.array([[0, *ids, 0]], dtype=np.int64),
                "style": style_pack[idx][None],
            }
            if "speed" in input_names:
                feed["speed"] = np.array([1.0], dtype=np.float32)
            sess.run(None, feed)
            _warmed_voices.add(voice)
        except Exception:
            pass


def _split_ids(ids: list, limit: int = MAX_IPA_LEN) -> list:
    if len(ids) <= limit:
        return [ids] if ids else []
    return [ids[i:i + limit] for i in range(0, len(ids), limit)]


def _master_audio(audio, np):
    """Мягкая студийная обработка: убрать DC-offset, смягчить резкие высокие, выровнять громкость."""
    if not np.isfinite(audio).all():
        raise ValueError("Kokoro: модель вернула NaN/Inf; повреждённое аудио не сохранено")
    if audio.size < 4:
        return audio
    audio = audio - float(np.mean(audio))
    # Лёгкое сглаживание резких espeak-сибилянтов (>7 кГц при 24 кГц)
    smoothed = audio.copy()
    smoothed[1:] = 0.88 * audio[1:] + 0.12 * audio[:-1]
    rms = float(np.sqrt(np.mean(smoothed * smoothed)))
    if rms > 1e-4:
        gain = min(2.4, max(0.7, 0.15 / rms))
        smoothed = smoothed * gain
    # Мягкий лимитер вместо жёсткого клиппинга
    norm = float(np.tanh(1.15))
    return (np.tanh(smoothed * 1.15) / norm) * 0.90


def synthesize(text: str, voice: str, mp3_path: Path, cancel_evt: threading.Event | None = None) -> list:
    """Синтезировать речь в mp3, положить PCM в оперативный кэш и вернуть тайминги предложений."""
    import lameenc
    import numpy as np

    try:
        from vp_player import put_pcm_cache as _put_pcm
    except Exception:
        _put_pcm = None

    marks, pcm = [], bytearray()
    f32_parts = []
    t = 0.0
    speed_arr = np.array([1.0], dtype=np.float32)

    with _lock:
        g2p, sess, style_pack = _get_engine(voice)
    input_names = {i.name for i in sess.get_inputs()}

    for sentence in vp_piper.split_sentences(text):
        if cancel_evt is not None and cancel_evt.is_set():
            raise RuntimeError("cancelled")
        # Лок держим ТОЛЬКО на G2P (RUAccent + espeakbridge ~2–5 мс), а тяжёлый ONNX sess.run
        # крутим без глобального лока — срочные реплики не ждут окончания длинного фонового куска!
        with _lock:
            ids = g2p.text_to_ids(sentence)
        if not ids:
            continue
        start = t
        for chunk_ids in _split_ids(ids):
            if cancel_evt is not None and cancel_evt.is_set():
                raise RuntimeError("cancelled")
            idx = min(max(len(chunk_ids) - 1, 0), len(style_pack) - 1)
            feed = {
                "input_ids": np.array([[0, *chunk_ids, 0]], dtype=np.int64),
                "style": style_pack[idx][None],
            }
            if "speed" in input_names:
                feed["speed"] = speed_arr
            audio = np.asarray(sess.run(None, feed)[0], dtype=np.float32).reshape(-1)
            if audio.size == 0:
                continue
            audio = _master_audio(audio, np)
            fade = min(96, audio.size // 4)
            if fade > 1:
                ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
                audio = audio.copy()
                audio[:fade] *= ramp
                audio[-fade:] *= ramp[::-1]
            f32_parts.append(audio)
            audio_i16 = np.clip(audio * 32767.0, -32768.0, 32767.0).astype("<i2")
            pcm += audio_i16.tobytes()
            t += audio_i16.size / SAMPLE_RATE
        if t > start:
            marks.append((start, t, sentence))
            pause_s = SENTENCE_PAUSE_S + (0.08 if sentence.rstrip().endswith(("?", "!")) else 0.0)
            gap = int(pause_s * SAMPLE_RATE)
            if gap > 0:
                f32_parts.append(np.zeros(gap, dtype=np.float32))
                pcm += b"\0\0" * gap
                t += gap / SAMPLE_RATE
            _warmed_voices.add(voice)

    if not pcm:
        raise RuntimeError("в тексте нечего озвучить")

    enc = lameenc.Encoder()
    enc.set_bit_rate(MP3_BITRATE)
    enc.set_in_sample_rate(SAMPLE_RATE)
    enc.set_channels(1)
    enc.set_quality(2)
    tmp = mp3_path.with_name(f"{mp3_path.name}.{threading.get_ident()}.tmp")
    tmp.write_bytes(bytes(enc.encode(bytes(pcm))) + bytes(enc.flush()))
    tmp.replace(mp3_path)
    if _put_pcm is not None and f32_parts:
        try:
            _put_pcm(mp3_path, np.concatenate(f32_parts), SAMPLE_RATE, 1)
        except Exception:
            pass
    return marks
