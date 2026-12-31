"""Публикация анонсов релизов и новостей в Telegram-канал проекта (@voiceplayer_ai).

Читает TELEGRAM_BOT_TOKEN и TELEGRAM_CHANNEL из ~/.voice-player-secrets.env
(с фолбэком на переменные окружения). Никаких секретов в репозитории не хранит.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SECRETS_FILE = Path.home() / ".voice-player-secrets.env"
ROOT = Path(__file__).resolve().parent.parent


def load_secrets() -> dict:
    """Прочитать пары KEY=VALUE из ~/.voice-player-secrets.env и окружения."""
    data = {}
    if SECRETS_FILE.is_file():
        for raw in SECRETS_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip()
    token = data.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    channel = data.get("TELEGRAM_CHANNEL") or os.environ.get("TELEGRAM_CHANNEL", "@voiceplayer_ai")
    return {"token": token, "channel": channel}


def tg_call(token: str, method: str, payload: dict | None = None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    if payload is None:
        req = urllib.request.Request(url)
    else:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram HTTP {e.code}: {err_body}") from e


def send_post(text: str, channel: str = "", parse_mode: str = "HTML", disable_preview: bool = False) -> dict:
    cfg = load_secrets()
    token = cfg["token"]
    chat_id = channel or cfg["channel"]
    if not token:
        raise RuntimeError(f"Не задан TELEGRAM_BOT_TOKEN (укажите в {SECRETS_FILE})")
    return tg_call(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": disable_preview,
        },
    )


def default_release_text(version: str) -> str:
    return (
        f"🎙 <b>VoicePlayer v{version} — мгновенный старт уровня Speechify (0.38 с), GPU-ускорение и мост Skydive</b>\n\n"
        "Вышло крупное обновление голосового плеера для ИИ-агентов! Что нового:\n\n"
        "⚡ <b>Мгновенный отклик 0.38 с (Speechify-архитектура)</b>\n"
        "Фоновый прогрев ONNX/CUDA сразу после открытия окна, прогрессивный микро-старт первой фразы (65 симв.) "
        "и прямая подача PCM 24 кГц из памяти в аудиопоток без лишнего декодирования MP3 с диска.\n\n"
        "🖥 <b>Режим GPU / CPU и выбор микрофона и динамиков</b>\n"
        "Ускорение Kokoro HD и Whisper на видеокарте NVIDIA CUDA с автопереключением на процессор, "
        "выбор аудиоустройств в Настройках и автовосстановление Bluetooth-наушников.\n\n"
        "🚀 <b>Быстрая озвучка для Skydive и экранных агентов</b>\n"
        "Глобальное окно <code>Ctrl+Alt+Q</code> (центрируется на мониторе под курсором), мгновенное чтение буфера "
        "<code>Ctrl+Alt+B</code>, CLI <code>vp-say</code> и локальный API <code>/api/say</code>.\n\n"
        "🎯 <b>Точное слоговое караоке и чистая речь для кода</b>\n"
        "Подсветка слов синхронизирована по слогам и паузам, а блоки кода озвучиваются аккуратной сводкой "
        "<i>«Блок кода на Python, N строк»</i>.\n\n"
        f"📥 Скачать: <a href=\"https://github.com/infostroper-cloud/voice-player/releases/tag/voice-player-v{version}\">"
        f"GitHub Releases (v{version})</a>\n"
        "🌐 Сайт: https://infostroper-cloud.github.io/voice-player/"
    )


def main():
    parser = argparse.ArgumentParser(description="Публикация постов в Telegram-канал VoicePlayer")
    parser.add_argument("--check", action="store_true", help="Проверить токен бота и доступ к каналу")
    parser.add_argument("--release", action="store_true", help="Опубликовать анонс текущей версии из VERSION")
    parser.add_argument("--text", type=str, default="", help="Текст сообщения (HTML)")
    parser.add_argument("--file", type=str, default="", help="Путь к файлу с текстом поста")
    parser.add_argument("--channel", type=str, default="", help="Переопределить канал/chat_id")
    args = parser.parse_args()

    cfg = load_secrets()
    if args.check:
        me = tg_call(cfg["token"], "getMe")
        ch = tg_call(cfg["token"], f"getChat?chat_id={urllib.parse.quote(args.channel or cfg['channel'])}")
        print("BOT:", me["result"]["username"], "CHANNEL:", ch["result"]["title"])
        return

    if args.release:
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        text = default_release_text(version)
    elif args.file:
        text = Path(args.file).read_text(encoding="utf-8").strip()
    elif args.text:
        text = args.text
    else:
        text = sys.stdin.read().strip()

    if not text:
        raise SystemExit("Пустой текст поста")

    res = send_post(text, channel=args.channel)
    msg = res.get("result", {})
    print(f"Опубликовано в {args.channel or cfg['channel']}: message_id={msg.get('message_id')}")


if __name__ == "__main__":
    main()
