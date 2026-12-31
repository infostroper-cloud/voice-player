"""Аудиоплееры VoicePlayer: StreamPlayer (miniaudio + audiotsm + sounddevice), MciPlayer и AfPlayer."""
import ctypes
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from uuid import uuid4

_winmm = ctypes.windll.winmm if os.name == "nt" else None
_logger = None


def set_logger(fn) -> None:
    global _logger
    _logger = fn


def log_line(msg: str) -> None:
    if _logger is not None:
        _logger(msg)


def mci(cmd: str) -> tuple[int, str]:
    if _winmm is None:
        return (1, "MCI is Windows-only")
    buf = ctypes.create_unicode_buffer(512)
    err = _winmm.mciSendStringW(cmd, buf, 511, None)
    return (err, buf.value)


class MciPlayer:
    def __init__(self):
        self._lock = threading.Lock()
        self._alias: Optional[str] = None
        self._paused = False
        self._volume = 1.0

    def _close(self):
        if self._alias:
            mci(f'close {self._alias}')
            self._alias = None
            self._paused = False

    def load_and_play(self, path: Path, speed: float = 1.0):
        with self._lock:
            self._close()
            alias = f"vp_{uuid4().hex[:8]}"
            err, reply = mci(f'open "{path}" type mpegvideo alias {alias}')
            if err != 0:
                err, reply = mci(f'open "{path}" alias {alias}')
                if err != 0:
                    raise RuntimeError(f"MCI open error {err}: {reply}")
            self._alias = alias
            self._paused = False
            mci(f'setaudio {alias} volume to {int(max(0.0, min(1.0, self._volume)) * 1000)}')
            err, reply = mci(f'play {alias}')
            if err != 0:
                raise RuntimeError(f"MCI play error {err}: {reply}")

    def pause(self):
        with self._lock:
            if self._alias and not self._paused:
                mci(f'pause {self._alias}'); self._paused = True

    def resume(self):
        with self._lock:
            if self._alias and self._paused:
                mci(f'resume {self._alias}'); self._paused = False

    def stop(self):
        with self._lock:
            self._close()

    def set_volume(self, v: float):
        with self._lock:
            self._volume = max(0.0, min(1.0, v))
            if self._alias:
                mci(f'setaudio {self._alias} volume to {int(self._volume * 1000)}')

    def is_paused(self) -> bool:
        return self._paused

    def is_playing(self) -> bool:
        with self._lock:
            if not self._alias:
                return False
            err, reply = mci(f'status {self._alias} mode')
            return err == 0 and reply.strip().lower() == "playing"

    def has_track(self) -> bool:
        return self._alias is not None

    def is_finished(self) -> bool:
        with self._lock:
            if not self._alias:
                return False
            err, reply = mci(f'status {self._alias} mode')
            return err == 0 and reply.strip().lower() in ("stopped", "not ready")

    def set_speed(self, mult: float):
        pass  # MCI не умеет менять темп на лету — заглушка для совместимости интерфейса

    def duration(self) -> float:
        with self._lock:
            if not self._alias:
                return 0.0
            err, reply = mci(f'status {self._alias} length')
            try: return int(reply) / 1000.0 if err == 0 else 0.0
            except ValueError: return 0.0

    def position(self) -> float:
        with self._lock:
            if not self._alias:
                return 0.0
            err, reply = mci(f'status {self._alias} position')
            try: return int(reply) / 1000.0 if err == 0 else 0.0
            except ValueError: return 0.0

    def seek(self, seconds: float):
        with self._lock:
            if not self._alias:
                return
            mci(f'seek {self._alias} to {int(max(0.0, seconds) * 1000)}')
            mci(f'play {self._alias}')
            self._paused = False

    def envelope(self, buckets: int = 500):
        return None   # MCI не даёт PCM — waveform недоступна


# ---- потоковый плеер с мгновенной регулировкой скорости (тон сохраняется) ----
# Бэкенд: miniaudio (декод mp3) + audiotsm WSOLA (time-stretch) + sounddevice (вывод).
_np = None
_miniaudio = None
_sd = None
_wsola = None
_ArrayReader = None
_ArrayWriter = None
_STREAM_IMPORT_ERR = ""
try:
    import numpy as _np
    import miniaudio as _miniaudio
    import sounddevice as _sd
    from audiotsm import wsola as _wsola
    from audiotsm.io.array import ArrayReader as _ArrayReader, ArrayWriter as _ArrayWriter
    _STREAM_OK = True
except Exception as _e:  # библиотек нет — останемся на MCI / AfPlayer
    _STREAM_OK = False
    _STREAM_IMPORT_ERR = str(_e)

# Быстрый in-memory кэш готовых PCM-чанков (уровень Speechify: нулевая задержка без декодирования MP3 с диска).
_PCM_CACHE_LOCK = threading.Lock()
_PCM_CACHE: dict[str, tuple] = {}
_PCM_CACHE_MAX = 10


def put_pcm_cache(path, samples_f32, sample_rate: int, channels: int = 1) -> None:
    """Положить свежий float32 PCM-буфер в оперативный кэш для мгновенного старта StreamPlayer."""
    if _np is None or path is None:
        return
    try:
        key = os.path.abspath(str(path))
        arr = _np.asarray(samples_f32, dtype=_np.float32).reshape(-1, int(channels)).copy()
        if arr.shape[0] == 0:
            return
        with _PCM_CACHE_LOCK:
            if key in _PCM_CACHE:
                _PCM_CACHE.pop(key, None)
            _PCM_CACHE[key] = (arr, int(sample_rate), int(channels))
            while len(_PCM_CACHE) > _PCM_CACHE_MAX:
                oldest = next(iter(_PCM_CACHE))
                _PCM_CACHE.pop(oldest, None)
    except Exception:
        pass


def get_pcm_cache(path, target_sr: int, target_ch: int = 1):
    """Забрать PCM из памяти за ~0.02 мс, если частота и число каналов совпадают."""
    if _np is None or path is None:
        return None
    try:
        key = os.path.abspath(str(path))
        with _PCM_CACHE_LOCK:
            rec = _PCM_CACHE.get(key)
        if rec is None:
            return None
        arr, sr, ch = rec
        if sr == int(target_sr) and ch == int(target_ch):
            return arr.copy()
    except Exception:
        pass
    return None



class AfPlayer:
    """Нативный аудиоплеер для macOS (afplay) и Linux (aplay/ffplay/mpv) без внешних C-библиотек."""
    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._paused = False
        self._volume = 1.0
        self._speed = 1.0
        self._cur_path = None
        self._start_time = 0.0
        self._duration = 0.0

    def load_and_play(self, path: Path, speed: float = 1.0):
        with self._lock:
            self.stop()
            self._cur_path = Path(path)
            self._speed = max(0.5, min(2.5, speed))
            self._start_time = time.time()
            # Попробуем оценить длительность через ffprobe или miniaudio
            self._duration = 0.0
            if _MINIAUDIO_OK:
                try:
                    info = _ma.get_file_info(str(path))
                    self._duration = float(info.duration)
                except Exception:
                    pass
            cmd = []
            if sys.platform == "darwin":
                # afplay встроен в macOS: поддерживает темп -r и громкость -v (шкала 0..1)
                cmd = ["/usr/bin/afplay", "-r", f"{self._speed:g}", "-v", f"{self._volume:g}", str(path)]
            elif shutil.which("mpv"):
                cmd = ["mpv", "--no-video", f"--speed={self._speed:g}", f"--volume={int(self._volume*100)}", str(path)]
            elif shutil.which("ffplay"):
                cmd = ["ffplay", "-nodisp", "-autoexit", "-af", f"atempo={self._speed:g},volume={self._volume:g}", str(path)]
            elif shutil.which("aplay"):
                cmd = ["aplay", "-q", str(path)]
            if cmd:
                try:
                    self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception as e:
                    log_line(f"AfPlayer popen error: {e}")
                    self._proc = None

    def pause(self):
        with self._lock:
            if self._proc and self._proc.poll() is None and not self._paused:
                try:
                    self._proc.send_signal(signal.SIGSTOP)
                    self._paused = True
                except Exception:
                    pass

    def resume(self):
        with self._lock:
            if self._proc and self._proc.poll() is None and self._paused:
                try:
                    self._proc.send_signal(signal.SIGCONT)
                    self._paused = False
                except Exception:
                    pass

    def stop(self):
        with self._lock:
            if self._proc:
                try:
                    if self._proc.poll() is None:
                        self._proc.terminate()
                        self._proc.wait(timeout=0.3)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None
            self._paused = False

    def set_volume(self, v: float):
        self._volume = max(0.0, min(1.0, v))

    def is_paused(self) -> bool:
        return self._paused

    def is_playing(self) -> bool:
        with self._lock:
            if not self._proc:
                return False
            return self._proc.poll() is None and not self._paused

    def has_track(self) -> bool:
        return self._cur_path is not None

    def is_finished(self) -> bool:
        with self._lock:
            if not self._proc:
                return True
            return self._proc.poll() is not None

    def set_speed(self, mult: float):
        self._speed = max(0.5, min(2.5, mult))
        if self.is_playing() and self._cur_path:
            self.load_and_play(self._cur_path, self._speed)

    def duration(self) -> float:
        return self._duration

    def position(self) -> float:
        if self._start_time > 0 and self.is_playing():
            return (time.time() - self._start_time) * self._speed
        return 0.0


_SKIP_AUDIO_NAMES = (
    "переназначение звуковых",
    "первичный звуковой",
    "первичный драйвер записи",
    "microsoft sound mapper",
    "primary sound",
)


def list_audio_devices(kind: str = "output", refresh: bool = False) -> list[str]:
    """Вернуть чистый список уникальных имён аудиоустройств (kind='output'|'input')."""
    if _sd is None:
        return []
    if refresh:
        try:
            _sd._terminate()
            _sd._initialize()
        except Exception:
            pass
    ch_key = "max_output_channels" if kind == "output" else "max_input_channels"
    seen: list[str] = []
    try:
        devs = _sd.query_devices()
        # Сначала собираем DirectSound/WASAPI (у них полные, не обрезанные до 31 символа имена)
        def _api_prio(d):
            api = str(_sd.query_hostapis(d["hostapi"]).get("name") or "").lower()
            if "directsound" in api:
                return 0
            if "wasapi" in api:
                return 1
            if "mme" in api:
                return 2
            return 3
        for d in sorted(devs, key=_api_prio):
            if int(d.get(ch_key) or 0) <= 0:
                continue
            api = str(_sd.query_hostapis(d["hostapi"]).get("name") or "").lower()
            if "wdm-ks" in api:
                continue
            name = re.sub(r"[\r\n]+", " ", str(d.get("name") or "")).strip() if "re" in globals() else str(d.get("name") or "").replace("\r", " ").replace("\n", " ").strip()
            low = name.lower()
            if not name or any(low.startswith(s) for s in _SKIP_AUDIO_NAMES):
                continue
            if any(low == x.lower() or x.lower().startswith(low[:20]) or low.startswith(x[:20].lower()) for x in seen):
                continue
            seen.append(name)
    except Exception:
        return []
    return seen


def find_audio_device_index(kind: str, name: str, min_channels: int = 1):
    """Найти индекс sounddevice для устройства по имени (предпочитая DirectSound/WASAPI)."""
    target = (name or "").strip().lower()
    if not target or _sd is None:
        return None
    ch_key = "max_output_channels" if kind == "output" else "max_input_channels"
    prefix = target[:18]
    try:
        devs = _sd.query_devices()
        cands = []
        for idx, d in enumerate(devs):
            if int(d.get(ch_key) or 0) < min_channels:
                continue
            dname = str(d.get("name") or "").strip().lower()
            if not dname:
                continue
            if dname == target or (len(prefix) >= 8 and (dname.startswith(prefix) or target.startswith(dname[:18]))):
                api = str(_sd.query_hostapis(d["hostapi"]).get("name") or "").lower()
                exact = 0 if dname == target else 1
                api_prio = 0 if "directsound" in api else (1 if "wasapi" in api else (2 if "mme" in api else 3))
                cands.append((exact, api_prio, idx))
        if cands:
            cands.sort()
            return cands[0][2]
    except Exception:
        pass
    return None


class StreamPlayer:
    """Плеер с time-stretch: скорость 0.5–2.0× меняется на лету без пересоздания файла
    и без изменения высоты голоса. Тяжёлый стретч идёт инкрементально (сначала 6 с,
    далее чанками по 15 с в фоновом воркере), поэтому ни UI, ни старт не тормозят."""

    _PLAY_SR = 24000
    _PLAY_CH = 1
    _HEAD_STRETCH_S = 6
    _CHUNK_STRETCH_S = 15

    def __init__(self):
        self._lock = threading.RLock()
        self._stream = None
        self._device = None       # рабочий индекс устройства вывода (None = по умолчанию)
        self._preferred_device_name = ""  # имя выбранного пользователем устройства вывода
        self._src = None          # исходный PCM (N, ch) float32
        self._sr = self._PLAY_SR
        self._ch = self._PLAY_CH
        self._out = None          # обработанный сегмент (M, ch) для текущей скорости
        self._out_pos = 0
        self._seg_src_start = 0   # позиция в исходнике, с которой начат текущий сегмент
        self._stretched_up_to = 0 # конец обработанного префикса в кадрах исходника
        self._tsm = None          # потоковый экземпляр WSOLA для бесшовной склейки чанков
        self._speed = 1.0
        self._target_speed = 1.0
        self._volume = 1.0
        self._paused = False
        self._has = False
        self._finished = False
        self._seek_req = None      # запрос перемотки (кадр исходника) для воркера
        self._gen = 0              # номер загруженного трека: дозагрузка не попадёт в чужой
        # воркер перестройки сегмента (скорость + перемотка + фоновый хвост)
        self._speed_evt = threading.Event()
        self._shutdown = False
        threading.Thread(target=self._speed_worker, daemon=True, name="stream-speed").start()

    # ---------- DSP ----------
    @staticmethod
    def _make_wsola(channels: int, speed: float):
        # Параметры под 24 kHz речь: tolerance=300 (12.5 мс) покрывает полный период
        # основного тона мужского/женского голоса (~80-250 Гц) и убирает тремор.
        return _wsola(channels=channels, speed=speed, frame_length=1200, synthesis_hop=300, tolerance=300)

    @staticmethod
    def _stretch(frames, speed, tsm=None, flush: bool = True):
        if abs(speed - 1.0) < 1e-3:
            if frames is None or frames.shape[0] == 0:
                return frames
            return frames.copy()
        ch = int(frames.shape[1]) if (frames is not None and frames.ndim == 2) else 1
        if tsm is None:
            if frames is None or frames.shape[0] == 0:
                return frames
            tsm = StreamPlayer._make_wsola(ch, speed)
        writer = _ArrayWriter(channels=ch)
        if frames is not None and frames.shape[0] > 0:
            reader = _ArrayReader(frames.T.copy())     # (ch, N)
            tsm.run(reader, writer, flush=flush)
        elif flush:
            finished = False
            while not finished:
                _, finished = tsm.flush_to(writer)
            tsm.clear()
        return writer.data.T.copy()                  # (M, ch)

    def _src_pos_now(self) -> int:
        return self._seg_src_start + int(self._out_pos * self._speed)

    def _speed_worker(self):
        while not self._shutdown:
            self._speed_evt.wait()
            if self._shutdown:
                break
            self._speed_evt.clear()
            time.sleep(0.04)                         # коалесцируем серию сдвигов ползунка
            with self._lock:
                if self._src is None:
                    continue
                total = self._src.shape[0]
                target = self._target_speed
                seek = self._seek_req
                self._seek_req = None
                sr = self._sr
                src = self._src
                gen = self._gen
                if seek is not None:
                    is_reanchor = True
                    src_start = max(0, min(int(seek), total))
                    chunk_end = (total if abs(target - 1.0) < 1e-3
                                 else min(total, src_start + sr * self._HEAD_STRETCH_S))
                    seg_start = src_start
                    tsm = self._make_wsola(src.shape[1], target) if abs(target - 1.0) >= 1e-3 else None
                elif abs(target - self._speed) >= 1e-3:
                    is_reanchor = True
                    src_start = max(0, min(self._src_pos_now(), total))
                    chunk_end = (total if abs(target - 1.0) < 1e-3
                                 else min(total, src_start + sr * self._HEAD_STRETCH_S))
                    seg_start = src_start
                    tsm = self._make_wsola(src.shape[1], target) if abs(target - 1.0) >= 1e-3 else None
                elif self._stretched_up_to < total:
                    is_reanchor = False
                    src_start = self._stretched_up_to
                    chunk_end = (total if abs(target - 1.0) < 1e-3
                                 else min(total, src_start + sr * self._CHUNK_STRETCH_S))
                    seg_start = self._seg_src_start
                    tsm = self._tsm
                    self._tsm = None
                    if tsm is None and abs(target - 1.0) >= 1e-3:
                        tsm = self._make_wsola(src.shape[1], target)
                else:
                    continue
            flushed = (chunk_end >= total)
            try:
                chunk_out = self._stretch(src[src_start:chunk_end], target, tsm=tsm, flush=flushed)
            except Exception:
                continue
            with self._lock:
                if self._gen != gen or self._src is None:
                    continue
                if self._seek_req is not None or abs(self._target_speed - target) >= 1e-3:
                    self._speed_evt.set()
                    continue
                if is_reanchor:
                    self._out = chunk_out
                    self._out_pos = 0
                    self._seg_src_start = src_start
                    self._stretched_up_to = chunk_end
                    self._tsm = (None if flushed else tsm)
                    self._speed = target
                    self._finished = False
                    if self._stretched_up_to < self._src.shape[0]:
                        self._speed_evt.set()
                else:
                    if (abs(self._speed - target) < 1e-3
                            and self._seg_src_start == seg_start
                            and self._stretched_up_to == src_start):
                        if self._out is None or self._out.shape[0] == 0:
                            self._out = chunk_out
                        elif chunk_out is not None and chunk_out.shape[0] > 0:
                            self._out = _np.concatenate((self._out, chunk_out))
                        self._stretched_up_to = chunk_end
                        self._tsm = (None if flushed else tsm)
                        self._finished = False
                        if self._stretched_up_to < self._src.shape[0]:
                            self._speed_evt.set()
                    else:
                        self._speed_evt.set()

    # ---------- аудио-колбэк (поток PortAudio) ----------
    def _callback(self, outdata, frames, time_info, status):
        # Колбэк PortAudio — НИКОГДА не должен бросать исключение (иначе аварийный стоп/краш).
        try:
            with self._lock:
                if self._paused or self._out is None:
                    outdata.fill(0); return
                chunk = self._out[self._out_pos:self._out_pos + frames]
                n = chunk.shape[0]
                if n > 0:
                    _np.multiply(chunk, self._volume, out=outdata[:n])
                    _np.clip(outdata[:n], -1.0, 1.0, out=outdata[:n])
                if n < frames:
                    outdata[n:] = 0
                    if self._src is None or self._stretched_up_to >= self._src.shape[0]:
                        self._finished = True
                self._out_pos += n
        except Exception:
            try: outdata.fill(0)
            except Exception: pass

    # ---------- API (совместим с MciPlayer) ----------
    def set_volume(self, v: float):
        with self._lock:
            self._volume = max(0.0, min(1.0, float(v)))

    def set_speed(self, mult: float):
        mult = max(0.5, min(2.0, float(mult)))
        with self._lock:
            self._target_speed = mult
            if self._src is None:
                self._speed = mult
                return
        self._speed_evt.set()                         # будим воркер — мгновенно, без тяжёлой работы

    def seek(self, seconds: float):
        with self._lock:
            if self._src is None:
                return
            self._seek_req = int(max(0.0, seconds) * self._sr)
            self._paused = False
        self._speed_evt.set()

    def duration(self) -> float:
        with self._lock:
            return (self._src.shape[0] / self._sr) if self._src is not None else 0.0

    def position(self) -> float:
        with self._lock:
            if self._src is None:
                return 0.0
            total = self._src.shape[0]
            return min(self._src_pos_now(), total) / self._sr

    def envelope(self, buckets: int = 500):
        """Огибающая амплитуды исходника по бакетам (0..1) — для отрисовки waveform."""
        with self._lock:
            src = self._src
        if src is None or src.shape[0] == 0:
            return None
        try:
            mono = src.mean(axis=1) if src.ndim == 2 else src
            n = mono.shape[0]
            step = max(1, n // buckets)
            usable = (n // step) * step
            arr = _np.abs(mono[:usable]).reshape(-1, step).max(axis=1)
            peak = float(arr.max()) or 1.0
            return (arr / peak)
        except Exception:
            return None

    def _pick_target_sr(self) -> int:
        if sys.platform == "darwin":
            try:
                dev_info = _sd.query_devices(kind="output")
                dsr = int(dev_info.get("default_samplerate") or 0)
                if dsr >= 22050:
                    return dsr
            except Exception:
                pass
        return self._PLAY_SR

    def load_and_play(self, path, speed: float = 1.0):
        target_sr = self._pick_target_sr()
        cached_pcm = get_pcm_cache(path, target_sr, self._PLAY_CH)
        if cached_pcm is not None:
            pcm = cached_pcm
            dec_sr = target_sr
            dec_ch = self._PLAY_CH
        else:
            dec = _miniaudio.decode_file(
                str(path),
                output_format=_miniaudio.SampleFormat.FLOAT32,
                nchannels=self._PLAY_CH,
                sample_rate=target_sr,
            )
            pcm = _np.array(dec.samples, dtype=_np.float32).reshape(-1, dec.nchannels)
            dec_sr = dec.sample_rate
            dec_ch = dec.nchannels
        speed = max(0.5, min(2.0, float(speed)))
        total = pcm.shape[0]
        if abs(speed - 1.0) < 1e-3:
            head_end = total
            tsm = None
            out0 = pcm.copy()
        else:
            head_end = min(total, dec_sr * self._HEAD_STRETCH_S)
            tsm = self._make_wsola(dec_ch, speed)
            out0 = self._stretch(pcm[:head_end], speed, tsm=tsm, flush=(head_end >= total))
        with self._lock:
            # Переиспользуем ОДИН поток на всю сессию (формат унифицирован до 24 kHz mono):
            # пересоздаём только если формат изменился или поток неактивен (сон/смена устройства CoreAudio).
            st_active = False
            if self._stream is not None:
                try:
                    st_active = bool(self._stream.active)
                except Exception:
                    st_active = False
            need_new = (self._stream is None or not st_active
                        or self._sr != dec_sr or self._ch != dec_ch)
            self._src = pcm; self._sr = dec_sr; self._ch = dec_ch
            self._speed = speed; self._target_speed = speed
            self._out = out0; self._out_pos = 0; self._seg_src_start = 0
            self._stretched_up_to = head_end
            self._tsm = (None if head_end >= total else tsm)
            self._seek_req = None
            self._finished = False; self._paused = False; self._has = True
            self._gen += 1
            cur_gen = self._gen
        if need_new:
            try:
                self._open_stream(dec_sr, dec_ch)
            except Exception:
                fallback_sr = None
                fallback_ch = dec_ch
                try:
                    dev_info = _sd.query_devices(kind="output")
                    dsr = int(dev_info.get("default_samplerate") or 0)
                    if dsr > 0 and dsr != dec_sr:
                        fallback_sr = dsr
                    if int(dev_info.get("max_output_channels") or 0) >= 2 and dec_ch == 1:
                        fallback_ch = 2
                except Exception:
                    pass
                if not fallback_sr and fallback_ch == dec_ch:
                    fallback_sr = 44100 if dec_sr != 44100 else 48000
                    fallback_ch = 2
                fallback_sr = fallback_sr or dec_sr
                dec2 = _miniaudio.decode_file(
                    str(path),
                    output_format=_miniaudio.SampleFormat.FLOAT32,
                    nchannels=fallback_ch,
                    sample_rate=fallback_sr,
                )
                pcm2 = _np.array(dec2.samples, dtype=_np.float32).reshape(-1, dec2.nchannels)
                total2 = pcm2.shape[0]
                if abs(speed - 1.0) < 1e-3:
                    head_end2 = total2
                    tsm2 = None
                    out2 = pcm2.copy()
                else:
                    head_end2 = min(total2, dec2.sample_rate * self._HEAD_STRETCH_S)
                    tsm2 = self._make_wsola(dec2.nchannels, speed)
                    out2 = self._stretch(pcm2[:head_end2], speed, tsm=tsm2, flush=(head_end2 >= total2))
                with self._lock:
                    if self._gen != cur_gen:
                        return
                    self._src = pcm2; self._sr = dec2.sample_rate; self._ch = dec2.nchannels
                    self._out = out2; self._out_pos = 0; self._seg_src_start = 0
                    self._stretched_up_to = head_end2
                    self._tsm = (None if head_end2 >= total2 else tsm2)
                    head_end, total = head_end2, total2
                self._open_stream(dec2.sample_rate, dec2.nchannels)
        if head_end < total:
            self._speed_evt.set()

    def generation(self) -> int:
        with self._lock:
            return self._gen

    def append_file(self, path, gen: int) -> bool:
        """Дописать продолжение в конец играющего трека (длинная реплика озвучивается частями)."""
        with self._lock:
            target_sr = self._sr or self._PLAY_SR
            target_ch = self._ch or self._PLAY_CH
        cached_pcm = get_pcm_cache(path, target_sr, target_ch)
        if cached_pcm is not None:
            pcm = cached_pcm
            dec_sr = target_sr
            dec_ch = target_ch
        else:
            dec = _miniaudio.decode_file(
                str(path),
                output_format=_miniaudio.SampleFormat.FLOAT32,
                nchannels=target_ch,
                sample_rate=target_sr,
            )
            pcm = _np.array(dec.samples, dtype=_np.float32).reshape(-1, dec.nchannels)
            dec_sr = dec.sample_rate
            dec_ch = dec.nchannels
        with self._lock:
            if self._src is None or gen != self._gen or dec_sr != self._sr or dec_ch != self._ch:
                return False
            speed = self._speed
            can_stretch_eagerly = (abs(speed - 1.0) >= 1e-3 and self._stretched_up_to == self._src.shape[0])
        extra = self._stretch(pcm, speed) if can_stretch_eagerly else None
        with self._lock:
            if self._src is None or gen != self._gen:
                return False
            old_len = self._src.shape[0]
            self._src = _np.concatenate((self._src, pcm))
            self._finished = False
            if (abs(self._speed - 1.0) < 1e-3 and abs(self._target_speed - self._speed) < 1e-3
                    and self._seek_req is None and self._stretched_up_to == old_len):
                self._out = _np.concatenate((self._out, pcm))
                self._stretched_up_to = self._src.shape[0]
            elif (extra is not None and abs(speed - self._speed) < 1e-3
                  and self._seek_req is None and self._stretched_up_to == old_len):
                self._out = _np.concatenate((self._out, extra))
                self._stretched_up_to = self._src.shape[0]
            else:                                  # хвост ещё дотягивается или скорость/позиция меняются
                self._speed_evt.set()
            return True

    def set_preferred_device(self, name: str):
        """Установить предпочитаемое устройство вывода по имени (пустая строка = системное)."""
        clean = (name or "").strip()
        with self._lock:
            changed = (clean != self._preferred_device_name)
            self._preferred_device_name = clean
            if changed:
                self._device = None
        if changed:
            self._close_stream()

    def _try_start_stream(self, device, sr: int, ch: int, kw: dict):
        st = _sd.OutputStream(device=device, samplerate=sr, channels=ch,
                              dtype="float32", callback=self._callback, **kw)
        st.start()
        return st

    def _open_stream(self, sr: int = None, ch: int = None):
        self._close_stream()
        with self._lock:
            sr = sr or self._sr
            ch = ch or self._ch
            dev = self._device
            pref_name = self._preferred_device_name
        if dev is None and pref_name:
            dev = find_audio_device_index("output", pref_name, min_channels=ch)
        kw = {"blocksize": 2048}
        if sys.platform == "darwin":
            # На macOS CoreAudio: увеличенный буфер (2048 фреймов ≈ 46 мс при 44.1 kHz)
            # исключает треск/хрип из-за пауз GIL при работе Tkinter и TTS.
            kw["latency"] = "high"
        st = None
        last_err = None
        try:
            st = self._try_start_stream(dev, sr, ch, kw)
        except Exception as e:
            last_err = e
            # В Windows при смене/сне Bluetooth-наушников (WH-1000XM4 и др.)
            # MME часто даёт error 32; переинициализируем PortAudio и пробуем
            # то же устройство через DirectSound / WASAPI.
            try:
                _sd._terminate()
                _sd._initialize()
            except Exception:
                pass
            with self._lock:
                self._device = None
            try:
                st = self._try_start_stream(None, sr, ch, kw)
                dev = None
            except Exception as e2:
                last_err = e2
                try:
                    def_name = ""
                    try:
                        def_name = str(_sd.query_devices(kind="output").get("name") or "")
                    except Exception:
                        pass
                    prefix = def_name[:18].lower()
                    all_devs = _sd.query_devices()
                    # Приоритет: то же устройство в DirectSound/WASAPI, затем прочие DirectSound/WASAPI
                    def _rank(item):
                        idx, d = item
                        api = str(_sd.query_hostapis(d["hostapi"]).get("name") or "").lower()
                        name = str(d.get("name") or "").lower()
                        same = 0 if (prefix and prefix in name) else 1
                        api_prio = 0 if "directsound" in api else (1 if "wasapi" in api else 2)
                        return (same, api_prio, idx)
                    cands = sorted(
                        [(i, d) for i, d in enumerate(all_devs) if int(d.get("max_output_channels") or 0) >= ch],
                        key=_rank,
                    )
                    for idx, _d in cands:
                        try:
                            st = self._try_start_stream(idx, sr, ch, kw)
                            dev = idx
                            log_line(f"StreamPlayer fallback device={idx} ({_d.get('name')})")
                            break
                        except Exception:
                            continue
                except Exception:
                    pass
        if st is None:
            raise last_err
        with self._lock:
            self._stream = st
            self._device = dev

    def _close_stream(self):
        with self._lock:
            st = self._stream
            self._stream = None
        if st is not None:
            # ВАЖНО: закрываем поток ВНЕ self._lock и с таймаутом, иначе PortAudio
            # может зависнуть в abort() при отключении устройства или выходе.
            def _abort_close():
                try:
                    st.abort()
                    st.close()
                except Exception:
                    pass
            t = threading.Thread(target=_abort_close, daemon=True)
            t.start()
            t.join(0.4)

    def pause(self):
        with self._lock:
            if self._has and not self._paused:
                self._paused = True

    def resume(self):
        with self._lock:
            if self._has and self._paused:
                self._paused = False

    def stop(self):
        # На macOS закрываем аудиопоток при остановке, чтобы CoreAudio не держал устройство
        # и не протухал при сне/переключении AirPods; на Windows переиспользуем поток.
        with self._lock:
            self._src = None; self._out = None; self._tsm = None
            self._stretched_up_to = 0; self._seek_req = None
            self._has = False; self._paused = False
            self._finished = False; self._out_pos = 0
        if sys.platform == "darwin":
            self._close_stream()

    def is_playing(self) -> bool:
        with self._lock:
            return self._has and not self._paused and not self._finished

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def has_track(self) -> bool:
        with self._lock:
            return self._has

    def is_finished(self) -> bool:
        with self._lock:
            return self._has and self._finished

    def shutdown(self):
        self._shutdown = True
        self._speed_evt.set()
        self.stop()
        self._close_stream()


