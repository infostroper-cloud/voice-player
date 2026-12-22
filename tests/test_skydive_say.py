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


if __name__ == "__main__":
    unittest.main()
