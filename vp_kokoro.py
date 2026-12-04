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
    "★ Света HD — локальный (жен, Kokoro)": VOICE_PREFIX + "sveta",
    "★ Маша HD — локальный (жен, Kokoro)": VOICE_PREFIX + "masha",
    "★ Дима HD — локальный (муж, Kokoro)": VOICE_PREFIX + "dima",
}

_VOICE_FILES = {
    "sveta": ("onnx/model_quantized.onnx", "voices/sveta.bin"),
    "masha": ("onnx/model_quantized.onnx", "voices/masha.bin"),
    "dima": ("onnx/model_dima_quantized.onnx", "voices/dima.bin"),
}

_VOICE_FILES_GPU = {
    "sveta": ("onnx/model_fp16.onnx", "voices/sveta.bin"),
    "masha": ("onnx/model_fp16.onnx", "voices/masha.bin"),
    "dima": ("onnx/model_dima_fp16.onnx", "voices/dima.bin"),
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

    def _text_to_ids_uncached(self, text: str) -> tuple:
        text = re.sub(r"(?m)^(\d{1,2})\.\s+", r"\1, ", text)  # «1. Текст» читаем плавно, без обрыва «Один.»
        spoken = vp_piper.speakable(text)
        bracketed = self._mod.RuG2P._brackets(spoken)
        marked = self._mod._plus_to_acute(self._accent.process_all(bracketed))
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
        _sessions.clear()  # держим в памяти одну ONNX-модель (~160 МБ FP16 / ~138 МБ INT8)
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
            onnx_key = str(cpu_onnx_path)
            loaded_sess = ort.InferenceSession(
                onnx_key, sess_options=opts, providers=["CPUExecutionProvider"]
            )
        _sessions[onnx_key] = loaded_sess

    if name not in _styles:
        _styles[name] = np.fromfile(str(style_path), dtype=np.float32).reshape(-1, 256)

    return _g2p, _sessions[onnx_key], _styles[name]


def preload(voice: str) -> None:
    """Скачать и загрузить модель Kokoro заранее."""
    with _lock:
        _get_engine(voice)


def _split_ids(ids: list, limit: int = MAX_IPA_LEN) -> list:
    if len(ids) <= limit:
        return [ids] if ids else []
    return [ids[i:i + limit] for i in range(0, len(ids), limit)]


def _master_audio(audio, np):
    """Мягкая студийная обработка: убрать DC-offset, смягчить резкие высокие, выровнять громкость."""
    if audio.size < 4:
        return audio
    audio = np.nan_to_num(audio, nan=0.0, posinf=1.0, neginf=-1.0)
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


def synthesize(text: str, voice: str, mp3_path: Path) -> list:
    """Синтезировать речь в mp3 и вернуть тайминги предложений [(start, end, sentence)]."""
    import lameenc
    import numpy as np

    marks, pcm = [], bytearray()
    t = 0.0
    for sentence in vp_piper.split_sentences(text):
        with _lock:
            g2p, sess, style_pack = _get_engine(voice)
            input_names = {i.name for i in sess.get_inputs()}
            speed_arr = np.array([1.0], dtype=np.float32)
            ids = g2p.text_to_ids(sentence)
            if not ids:
                continue
            start = t
            for chunk_ids in _split_ids(ids):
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
                audio_i16 = np.clip(audio * 32767.0, -32768.0, 32767.0).astype("<i2")
                pcm += audio_i16.tobytes()
                t += audio_i16.size / SAMPLE_RATE
            if t > start:
                marks.append((start, t, sentence))
                pause_s = SENTENCE_PAUSE_S + (0.08 if sentence.rstrip().endswith(("?", "!")) else 0.0)
                gap = int(pause_s * SAMPLE_RATE)
                pcm += b"\0\0" * gap
                t += gap / SAMPLE_RATE

    if not pcm:
        raise RuntimeError("в тексте нечего озвучить")

    enc = lameenc.Encoder()
    enc.set_bit_rate(MP3_BITRATE)
    enc.set_in_sample_rate(SAMPLE_RATE)
    enc.set_channels(1)
    enc.set_quality(2)
    tmp = mp3_path.with_name(mp3_path.name + ".tmp")
    tmp.write_bytes(bytes(enc.encode(bytes(pcm))) + bytes(enc.flush()))
    tmp.replace(mp3_path)
    return marks
