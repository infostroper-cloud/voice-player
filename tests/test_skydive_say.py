# -*- coding: utf-8 -*-
import json
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import vp_board
import vp_say


class _FakeApp:
    def __init__(self):
        self.calls = []

    def api_enqueue(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(id=f"item-{len(self.calls)}")


class TestSkydiveSay(unittest.TestCase):
    def setUp(self):
        self.fake_app = _FakeApp()
        vp_board._HookHandler.app = self.fake_app
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), vp_board._HookHandler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_vp_say_send_text_over_http(self):
        pfile = self.home / ".voice-player" / "port.txt"
        pfile.parent.mkdir(parents=True, exist_ok=True)
        pfile.write_text(str(self.port), encoding="utf-8")

        res = vp_say.send_text("Я отметил кнопку сохранения на экране.", home=self.home)
        self.assertTrue(res["ok"])
        self.assertEqual(res["via"], "http")
        self.assertEqual(res["port"], self.port)
        self.assertTrue(res["speak_now"])
        self.assertEqual(len(self.fake_app.calls), 1)
        call = self.fake_app.calls[0]
        self.assertEqual(call["author"], "Skydive")
        self.assertEqual(call["source"], "skydive")
        self.assertTrue(call["speak_now"])
        self.assertIn("кнопку сохранения", call["text"])

    def test_http_say_plain_text_and_get_query(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/say",
            data="Простой текст без JSON".encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as r:
            data = json.loads(r.read().decode("utf-8"))
        self.assertTrue(data["queued"])
        self.assertTrue(data["speak_now"])

        q = urllib.parse.urlencode({"text": "Через GET запрос", "queue": "1"})
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/say?{q}", timeout=2) as r2:
            data2 = json.loads(r2.read().decode("utf-8"))
        self.assertTrue(data2["queued"])
        self.assertFalse(data2["speak_now"])
        self.assertEqual(len(self.fake_app.calls), 2)
        self.assertEqual(self.fake_app.calls[0]["text"], "Простой текст без JSON")
        self.assertEqual(self.fake_app.calls[1]["text"], "Через GET запрос")

    def test_inbox_fallback_and_atomic_consume(self):
        # Порт заведомо закрыт -> сообщение уходит в say.txt
        res = vp_say.send_text(
            "Сообщение через локальный inbox",
            home=self.home,
            port=65431,
            timeout=0.2,
            allow_inbox_fallback=True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["via"], "inbox")

        # Плюс пользователь или скрипт дописал обычную строку без JSON
        with open(vp_say.inbox_path(self.home), "a", encoding="utf-8") as f:
            f.write("Обычная строка из файла\n")

        recs = vp_say.consume_inbox(self.home)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["text"], "Сообщение через локальный inbox")
        self.assertEqual(recs[0]["author"], "Skydive")
        self.assertEqual(recs[1]["text"], "Обычная строка из файла")
        # Повторное чтение пустое (файл атомарно очищен)
        self.assertEqual(vp_say.consume_inbox(self.home), [])

    def test_cli_main_sends_to_port(self):
        rc = vp_say.main(["--port", str(self.port), "Проверка", "CLI", "Skydive"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake_app.calls[-1]["text"], "Проверка CLI Skydive")

    def test_open_quick_say_builds_entry_and_buttons_in_both_themes(self):
        import tkinter as tk
        from tkinter import ttk
        import app as vp_app

        root = tk.Tk()
        root.withdraw()
        try:
            enqueued = []
            for theme_name in ("Тёмная", "Светлая"):
                stub = SimpleNamespace(
                    root=root,
                    prefs={"accent": "#7ee2b8"},
                    _quick_say_win=None,
                    _top_hwnd=lambda w: w.winfo_id(),
                    _apply_window_titlebar_theme=lambda *a: None,
                    _clipboard_rich=lambda: "Из буфера обмена",
                    api_enqueue=lambda **kw: enqueued.append(kw),
                )
                stub.colors = vp_app.VoicePlayerApp._palette(stub, theme_name)
                vp_app.VoicePlayerApp._open_quick_say(stub)
                root.update_idletasks()

                win = stub._quick_say_win
                self.assertIsNotNone(win)
                self.assertTrue(win.winfo_exists())
                self.assertTrue(getattr(win, "_ready", False))
                self.assertTrue(hasattr(win, "_entry"))
                self.assertTrue(win._entry.winfo_exists())
                self.assertEqual(win._entry.winfo_manager(), "pack")

                buttons = [
                    child
                    for frame in win.winfo_children()
                    if isinstance(frame, tk.Frame)
                    for child in frame.winfo_children()
                    if isinstance(child, ttk.Button)
                ]
                self.assertEqual(len(buttons), 4)

                # Проверяем отправку текста по кнопке «Озвучить»
                win._entry.insert("1.0", f"Тест окна {theme_name}")
                buttons[0].invoke()
                self.assertIsNone(stub._quick_say_win)
                self.assertEqual(enqueued[-1]["text"], f"Тест окна {theme_name}")
                self.assertEqual(enqueued[-1]["source"], "skydive")
                self.assertTrue(enqueued[-1]["speak_now"])
        finally:
            try:
                root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
