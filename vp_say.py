# -*- coding: utf-8 -*-
"""Быстрая локальная отправка текста в VoicePlayer (для Skydive, компьютер-юз агентов и CLI).

Примеры:
  python vp_say.py "Готово, я отметил нужную кнопку на экране"
  python vp_say.py --clip
  python vp_say.py --queue "Добавить в очередь без прерывания"
  echo Привет | python vp_say.py
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional
from uuid import uuid4

DEFAULT_PORTS = (3737, 3738, 3739, 3740, 3741)


def vp_home(home: Optional[Path] = None) -> Path:
    return (Path(home) if home is not None else Path.home()) / ".voice-player"


def discover_ports(home: Optional[Path] = None) -> list[int]:
    ports: list[int] = []
    pfile = vp_home(home) / "port.txt"
    try:
        if pfile.is_file():
            p = int(pfile.read_text(encoding="utf-8").strip())
            if 1024 <= p <= 65535:
                ports.append(p)
    except Exception:
        pass
    for p in DEFAULT_PORTS:
        if p not in ports:
            ports.append(p)
    return ports


def inbox_path(home: Optional[Path] = None) -> Path:
    return vp_home(home) / "say.txt"


def read_clipboard_text() -> str:
    """Прочитать текст из системного буфера обмена без внешних зависимостей."""
    if os.name == "nt":
        CF_UNICODETEXT = 13
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_int
        user32.GetClipboardData.argtypes = [ctypes.c_uint]
        user32.GetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = ctypes.c_int
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int
        for _ in range(5):
            if user32.OpenClipboard(None):
                try:
                    handle = user32.GetClipboardData(CF_UNICODETEXT)
                    if not handle:
                        return ""
                    ptr = kernel32.GlobalLock(handle)
                    if not ptr:
                        return ""
                    try:
                        return ctypes.wstring_at(ptr) or ""
                    finally:
                        kernel32.GlobalUnlock(handle)
                finally:
                    user32.CloseClipboard()
            time.sleep(0.03)
        return ""
    if sys.platform == "darwin":
        try:
            return subprocess.check_output(["pbpaste"], text=True, timeout=2)
        except Exception:
            return ""
    for cmd in (["wl-paste", "-n"], ["xclip", "-selection", "clipboard", "-o"]):
        try:
            return subprocess.check_output(cmd, text=True, timeout=2)
        except Exception:
            continue
    return ""


def write_inbox(
    text: str,
    *,
    author: str = "Skydive",
    source: str = "skydive",
    speak_now: bool = True,
    title: str = "",
    home: Optional[Path] = None,
) -> Path:
    """Записать реплику в локальный файл-дропбокс ~/.voice-player/say.txt (JSONL или plain text)."""
    target = inbox_path(home)
    target.parent.mkdir(parents=True, exist_ok=True)
    rec = json.dumps(
        {
            "text": text,
            "author": author,
            "source": source,
            "speak_now": bool(speak_now),
            "title": title,
            "time": time.strftime("%H:%M"),
        },
        ensure_ascii=False,
    )
    with open(target, "a", encoding="utf-8") as f:
        f.write(rec + "\n")
    return target


def consume_inbox(home: Optional[Path] = None) -> list[dict]:
    """Атомарно забрать и разобрать накопленные сообщения из ~/.voice-player/say.txt."""
    target = inbox_path(home)
    if not target.is_file():
        return []
    try:
        if target.stat().st_size == 0:
            return []
    except OSError:
        return []
    claim = target.with_name(f"say.{uuid4().hex[:8]}.reading")
    try:
        target.replace(claim)
    except OSError:
        return []
    try:
        raw = claim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raw = ""
    finally:
        try:
            claim.unlink(missing_ok=True)
        except OSError:
            pass
    stripped = raw.strip()
    if not stripped:
        return []
    out: list[dict] = []
    plain_lines: list[str] = []
    for line in stripped.splitlines():
        s = line.strip()
        if not s:
            if plain_lines:
                plain_lines.append("")
            continue
        if s.startswith("{") and s.endswith("}"):
            try:
                d = json.loads(s)
                if isinstance(d, dict) and str(d.get("text") or "").strip():
                    if plain_lines:
                        ptxt = "\n".join(plain_lines).strip()
                        if ptxt:
                            out.append({"text": ptxt, "author": "Skydive", "source": "skydive", "speak_now": True})
                        plain_lines.clear()
                    out.append(
                        {
                            "text": str(d.get("text")).strip(),
                            "author": str(d.get("author") or "Skydive"),
                            "source": str(d.get("source") or "skydive"),
                            "speak_now": bool(d.get("speak_now", True)),
                            "title": str(d.get("title") or ""),
                            "time": str(d.get("time") or ""),
                        }
                    )
                    continue
            except Exception:
                pass
        plain_lines.append(line)
    if plain_lines:
        ptxt = "\n".join(plain_lines).strip()
        if ptxt:
            out.append({"text": ptxt, "author": "Skydive", "source": "skydive", "speak_now": True})
    return out


def send_text(
    text: str,
    *,
    author: str = "Skydive",
    source: str = "skydive",
    speak_now: bool = True,
    title: str = "",
    home: Optional[Path] = None,
    port: Optional[int] = None,
    timeout: float = 1.8,
    allow_inbox_fallback: bool = True,
) -> dict:
    """Отправить текст в запущенный VoicePlayer по localhost HTTP (с фолбэком в ~/.voice-player/say.txt)."""
    clean = (text or "").strip()
    if not clean:
        return {"ok": False, "error": "empty text"}
    payload = json.dumps(
        {
            "text": clean,
            "author": author,
            "source": source,
            "speak_now": bool(speak_now),
            "title": title,
            "time": time.strftime("%H:%M"),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    ports = [int(port)] if port is not None else discover_ports(home)
    last_err = ""
    for p in ports:
        req = urllib.request.Request(
            f"http://127.0.0.1:{p}/api/say",
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                data = json.loads(body) if body else {}
                return {"ok": True, "via": "http", "port": p, **data}
        except (urllib.error.URLError, OSError, ValueError) as e:
            last_err = str(e)
            continue
    if allow_inbox_fallback:
        p_in = write_inbox(clean, author=author, source=source, speak_now=speak_now, title=title, home=home)
        return {"ok": True, "via": "inbox", "path": str(p_in)}
    return {"ok": False, "error": last_err or "VoicePlayer is not reachable"}


def main(argv: Optional[list[str]] = None) -> int:
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="vp-say", description="Мгновенная озвучка текста через VoicePlayer (Skydive / CLI)")
    ap.add_argument("text", nargs="*", help="Текст для озвучки")
    ap.add_argument("-c", "--clip", "--clipboard", dest="clip", action="store_true", help="Взять текст из буфера обмена")
    ap.add_argument("-f", "--file", help="Прочитать текст из UTF-8 файла")
    ap.add_argument("-q", "--queue", action="store_true", help="Только добавить в очередь (не прерывать текущее воспроизведение)")
    ap.add_argument("-a", "--author", default="Skydive", help="Имя автора в списке (по умолчанию: Skydive)")
    ap.add_argument("-s", "--source", default="skydive", help="Код источника (по умолчанию: skydive)")
    ap.add_argument("--title", default="", help="Заголовок реплики")
    ap.add_argument("--port", type=int, default=None, help="Явный порт HTTP VoicePlayer")
    args = ap.parse_args(argv)

    if args.clip:
        txt = read_clipboard_text()
    elif args.file:
        txt = Path(args.file).read_text(encoding="utf-8", errors="replace")
    elif args.text:
        txt = " ".join(args.text)
    elif not sys.stdin.isatty():
        txt = sys.stdin.read()
    else:
        ap.print_help()
        return 2

    res = send_text(
        txt,
        author=args.author,
        source=args.source,
        speak_now=(not args.queue),
        title=args.title,
        port=args.port,
    )
    if not res.get("ok"):
        print(f"vp-say error: {res.get('error')}", file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
