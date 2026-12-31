import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import vp_layout as lay


RAW = """# Итог

Готово: **закройте плеер** и откройте заново. Файл `app.py` на месте.

- Первый пункт, см. [справку](https://example.com).
- **Второй** пункт

1. Шаг один
2. Шаг два

> Цитата тут

```python
print("код")
```

| Что | Цена |
|---|---|
| Болт | 10% |

---
Конец."""


class Inline(unittest.TestCase):
    def test_markup_removed_with_spans(self):
        text, spans = lay.parse_inline("А **жирно** и `код` и [ссылка](http://a.b) и *курсив*")
        self.assertEqual(text, "А жирно и код и ссылка и курсив")
        self.assertEqual([text[a:b] for a, b, _ in spans], ["жирно", "код", "курсив"])
        self.assertEqual([st for *_, st in spans], ["bold", "code", "italic"])

    def test_multiplication_star_is_not_italic(self):
        self.assertEqual(lay.parse_inline("2*3*4")[0], "2*3*4")

    def test_snake_case_kept(self):
        self.assertEqual(lay.parse_inline("my_var_name")[0], "my_var_name")


class Document(unittest.TestCase):
    def setUp(self):
        self.text = app._clean_for_tts(RAW)
        self.segs = lay.document_segments(self.text, RAW, app._clean_for_tts)

    def test_layout_survives(self):
        kinds = [s["style"] if s["kind"] == "text" else "table" for s in self.segs]
        for style in ("heading", "gap", "para", "list", "quote", "code", "table", "rule"):
            self.assertIn(style, kinds)
        shown = "\n".join(s.get("display", "") for s in self.segs)
        self.assertIn('print("код")', shown)
        self.assertIn("•  Первый пункт", shown)
        self.assertIn("1.  Шаг один", shown)
        self.assertNotIn("**", shown)

    def test_code_is_not_spoken_and_has_no_range(self):
        code = next(s for s in self.segs if s.get("style") == "code")
        self.assertEqual(code["a"], code["b"])

    def test_positions_map_to_same_word(self):
        for seg in self.segs:
            if seg["kind"] != "text" or seg["a"] == seg["b"]:
                continue
            word = self.text[seg["a"]:seg["b"]].split()[0].strip(".,:")
            pos = lay.spoken_to_shown(seg, seg["a"] + self.text[seg["a"]:seg["b"]].index(word))
            self.assertEqual(seg["display"][pos:pos + len(word)], word)

    def test_click_roundtrip(self):
        seg = next(s for s in self.segs if s.get("style") == "para" and "закройте" in s["display"])
        pos = seg["display"].index("закройте")
        char = lay.shown_to_spoken(seg, pos)
        self.assertEqual(self.text[char:char + 8], "закройте")

    def test_order_is_monotonic(self):
        ends = [s["b"] for s in self.segs]
        self.assertEqual(ends, sorted(ends))

    def test_unrelated_raw_falls_back_to_text(self):
        segs = lay.document_segments("Совсем другой текст озвучки.", "файл.ogg", app._clean_for_tts)
        self.assertEqual(segs[0]["display"], "Совсем другой текст озвучки.")

    def test_plain_text_lines_and_paragraphs(self):
        raw = "Первый абзац.\n\nВторой абзац.\nТретья строка."
        segs = lay.document_segments(app._clean_for_tts(raw), raw, app._clean_for_tts)
        self.assertEqual([s["display"] for s in segs], ["Первый абзац.", "", "Второй абзац.", "Третья строка."])


class Dictionary(unittest.TestCase):
    RAW = "Claude Code обновил **ЛМК** и файл README, ЛМК готов.\n\n- Пункт про Claude"

    def setUp(self):
        self._saved = dict(app._PRONOUNCE)
        app._PRONOUNCE.clear()
        app._PRONOUNCE.update({"Claude": "клод", "ЛМК": "эл-эм-ка"})
        self.addCleanup(lambda: (app._PRONOUNCE.clear(), app._PRONOUNCE.update(self._saved)))
        self.text = app._clean_for_tts(self.RAW)
        self.segs = lay.document_segments(self.text, self.RAW, app._clean_for_tts)

    def test_voice_uses_dictionary(self):
        self.assertIn("клод", self.text)
        self.assertIn("эл-эм-ка", self.text)
        self.assertNotIn("Claude", self.text)

    def test_screen_keeps_original_words(self):
        shown = "\n".join(s["display"] for s in self.segs)
        self.assertIn("Claude Code", shown)
        self.assertIn("ЛМК", shown)
        self.assertNotIn("клод", shown)
        self.assertNotIn("эл-эм-ка", shown)
        self.assertNotIn("клод", lay.plain_text(self.RAW))

    def test_highlight_covers_the_replaced_word(self):
        seg = self.segs[0]
        for spoken, shown in (("клод", "Claude"), ("эл-эм-ка", "ЛМК")):
            a = self.text.index(spoken)
            x0 = lay.spoken_to_shown(seg, a)
            x1 = lay.spoken_to_shown(seg, a + len(spoken), end=True)
            self.assertEqual(seg["display"][x0:x1], shown)

    def test_neighbour_word_highlight_is_exact(self):
        seg = self.segs[0]
        a = self.text.index("обновил")
        self.assertEqual(seg["display"][lay.spoken_to_shown(seg, a):lay.spoken_to_shown(seg, a + 7, end=True)], "обновил")


class PlainText(unittest.TestCase):
    def test_no_markup_no_code(self):
        got = lay.plain_text("# Итог\n\n**Жирно** и `код`\n\n```\nprint(1)\n```\n\n| А | Б |\n|---|---|\n| 1 | 2 |")
        self.assertEqual(got, "Итог\nЖирно и код\nА Б\n1 2")


if __name__ == "__main__":
    unittest.main()
