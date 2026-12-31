import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vp_updater as u


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        p = mock.patch.object(u, "home_dir", lambda: Path(self.td.name) / ".voice-player")
        p.start()
        self.addCleanup(p.stop)

    def make(self, version, healthy=False, attempts=0):
        d = u.versions_dir() / version
        d.mkdir(parents=True)
        (d / "app.py").write_text("")
        (d / "VERSION").write_text(version)
        if healthy:
            (d / ".healthy").write_text("ok")
        if attempts:
            (d / ".attempts").write_text(str(attempts))
        return d


class Choice(Base):
    def test_version_order_is_numeric(self):
        self.make("1.9.0")
        d = self.make("1.10.0")
        self.assertEqual(u.best_installed((1, 0, 0)), d)

    def test_own_newer_wins(self):
        self.make("1.1.0")
        self.assertIsNone(u.best_installed((1, 2, 0)))
        self.assertIsNone(u.best_installed((1, 1, 0)))

    def test_rollback_after_failed_starts(self):
        good = self.make("1.1.0", healthy=True)
        bad = self.make("1.2.0", attempts=u.MAX_ATTEMPTS)
        self.assertEqual(u.best_installed(), good)
        self.assertFalse(u.is_usable(bad))

    def test_new_version_gets_a_chance(self):
        self.make("1.1.0", healthy=True)
        new = self.make("1.2.0", attempts=u.MAX_ATTEMPTS - 1)
        self.assertEqual(u.best_installed(), new)

    def test_healthy_is_not_rolled_back_by_counter(self):
        d = self.make("1.2.0", healthy=True, attempts=9)
        self.assertEqual(u.best_installed(), d)

    def test_note_start_counts_only_installed(self):
        d = self.make("1.2.0")
        u._note_start(d)
        u._note_start(d)
        self.assertFalse(u.is_usable(d))
        dev = Path(self.td.name) / "dev"
        dev.mkdir()
        u._note_start(dev)
        self.assertFalse((dev / ".attempts").exists())

    def test_prune_keeps_newest_and_current(self):
        for v in ("1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0"):
            self.make(v)
        u._prune(keep=("1.0.0",))
        self.assertEqual(sorted(d.name for d in u.versions_dir().iterdir()), ["1.0.0", "1.2.0", "1.3.0", "1.4.0"])


class Install(Base):
    def zip_with(self, entries):
        p = Path(self.td.name) / "a.zip"
        with zipfile.ZipFile(p, "w") as z:
            for n, c in entries.items():
                z.writestr(n, c)
        return p

    def test_rejects_path_escape(self):
        p = self.zip_with({"../evil.py": "x", "VERSION": "1.0.0"})
        with self.assertRaises(RuntimeError):
            u.install_zip(p)
        self.assertEqual(list(u.versions_dir().iterdir()), [])

    def test_failed_self_test_leaves_nothing(self):
        p = self.zip_with({"VERSION": "1.5.0", "requirements.txt": "", "app.py": "raise SystemExit(3)"})
        with mock.patch.object(u, "_install_requirements"), self.assertRaises(RuntimeError):
            u.install_zip(p)
        self.assertEqual(list(u.versions_dir().iterdir()), [])

    def test_good_install_is_visible(self):
        p = self.zip_with({"VERSION": "1.5.0", "requirements.txt": "", "app.py": ""})
        with mock.patch.object(u, "_install_requirements"):
            d = u.install_zip(p)
        self.assertEqual(u.best_installed(), d)
        self.assertTrue((u.home_dir() / "launch.pyw").exists())


class Release(Base):
    def test_filters_foreign_and_draft(self):
        rels = [{"tag_name": "tesco-v9.0.0", "assets": []},
                {"tag_name": "voice-player-v2.0.0", "draft": True},
                {"tag_name": "voice-player-v1.10.0"},
                {"tag_name": "voice-player-v1.9.0"}]
        import json
        with mock.patch.object(u, "_get", lambda *a, **k: json.dumps(rels).encode()):
            self.assertEqual(u.latest_release("t")["tag_name"], "voice-player-v1.10.0")

    def test_up_to_date_downloads_nothing(self):
        app = Path(self.td.name) / "app"
        app.mkdir()
        (app / "VERSION").write_text("1.10.0")
        with mock.patch.object(u, "_token", lambda: "t"), \
             mock.patch.object(u, "latest_release", lambda t: {"tag_name": "voice-player-v1.10.0", "assets": []}), \
             mock.patch.object(u, "install_zip") as inst:
            self.assertEqual(u.check_and_install(app), "")
        inst.assert_not_called()

    def test_bad_checksum_rejected(self):
        app = Path(self.td.name) / "app"
        app.mkdir()
        (app / "VERSION").write_text("1.0.0")
        rel = {"tag_name": "voice-player-v1.1.0",
               "assets": [{"name": "voice-player-1.1.0.zip", "url": "z"}, {"name": "voice-player-1.1.0.zip.sha256", "url": "s"}]}
        with mock.patch.object(u, "_token", lambda: "t"), mock.patch.object(u, "latest_release", lambda t: rel), \
             mock.patch.object(u, "_get", lambda url, *a, **k: b"data" if url == "z" else b"00  x"), \
             mock.patch.object(u, "install_zip") as inst, self.assertRaises(RuntimeError):
            u.check_and_install(app)
        inst.assert_not_called()

    def test_public_release_works_without_token(self):
        app = Path(self.td.name) / "app"
        app.mkdir()
        (app / "VERSION").write_text("1.10.0")
        with mock.patch.object(u, "_token", lambda: ""), \
             mock.patch.object(u, "latest_release", lambda t: {"tag_name": "voice-player-v1.10.0", "assets": []}), \
             mock.patch.object(u, "install_zip") as inst:
            self.assertEqual(u.check_and_install(app), "")
        inst.assert_not_called()

    def test_supporter_key_roundtrip(self):
        import app as vp_app
        key = vp_app.generate_supporter_key("pilot-user@example.com")
        self.assertTrue(vp_app.verify_supporter_key(key))
        self.assertTrue(vp_app.verify_supporter_key(key.lower()))
        self.assertFalse(vp_app.verify_supporter_key(key[:-1] + ("0" if key[-1] != "0" else "1")))
        self.assertFalse(vp_app.verify_supporter_key("invalid-key"))


if __name__ == "__main__":
    unittest.main()
