"""Runtime-editable settings: validation, persistence, reset, reload."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mimonade2 import config  # noqa: E402
from mimonade2.app import App  # noqa: E402
from mimonade2.settings import SCHEMA, coerce, get  # noqa: E402


def make(path=":memory:", file_path=None, **autoheal):
    raw = {"storage": {"path": path}, "hive": {"enabled": False}, "economics": {"enabled": False},
           "poll": {"ping": False}, "autoheal": autoheal, "rigs": [{"name": "r1", "ip": "127.0.0.1"}]}
    return App(config.Config(raw, file_path))


class SettingsTest(unittest.TestCase):
    def test_schema_keys_exist_in_defaults(self):
        cfg = config.Config({})
        for k in SCHEMA:
            self.assertIsNotNone(get(cfg, k), k)

    def test_coerce(self):
        self.assertEqual(coerce("autoheal.min_problem_s", "120"), 120)
        self.assertEqual(coerce("autoheal.ladders.degraded_minor", "soft_reboot, power_cycle"),
                         ["soft_reboot", "power_cycle"])
        self.assertEqual(coerce("autoheal.ladders.degraded_minor", ""), [])
        self.assertIs(coerce("poll.ping", "false"), False)
        self.assertEqual(coerce("telegram.daily_digest", ""), "")
        for k, v in [("autoheal.min_problem_s", -1), ("autoheal.min_problem_s", "abc"), ("autoheal.min_problem_s", 1.5),
                     ("autoheal.ladders.hung", "reboot_now"), ("autoheal.ladders.hung", "power_cycle power_cycle"),
                     ("telegram.daily_digest", "25:00"), ("hive.use_for_hashrate", "always"),
                     ("server.api_token", "x"), ("telegram.token", "x")]:
            with self.assertRaises(ValueError, msg=(k, v)):
                coerce(k, v)

    def test_update_applies_and_persists_and_resets(self):
        app = make(degraded_minor_after_s=300)
        changes = app.settings.update({"autoheal.degraded_minor_after_s": 120, "poll.interval_s": "15"})
        self.assertEqual(len(changes), 2)
        self.assertEqual(app.cfg.autoheal["degraded_minor_after_s"], 120)
        self.assertEqual(app.cfg.poll["interval_s"], 15)
        d = {s["key"]: s for s in app.settings.describe()}
        self.assertTrue(d["autoheal.degraded_minor_after_s"]["overridden"])
        self.assertEqual(d["autoheal.degraded_minor_after_s"]["file_value"], 300)
        # setting it back to the file value drops the override
        app.settings.update({"poll.interval_s": 30})
        self.assertNotIn("poll.interval_s", app.settings.overrides())
        app.settings.update({"autoheal.degraded_minor_after_s": None})
        self.assertEqual(app.cfg.autoheal["degraded_minor_after_s"], 300)
        self.assertEqual(app.settings.overrides(), {})

    def test_invalid_batch_changes_nothing(self):
        app = make()
        before = app.cfg.autoheal["min_problem_s"]
        with self.assertRaises(ValueError):
            app.settings.update({"autoheal.min_problem_s": 10, "autoheal.ladders.hung": "bogus"})
        self.assertEqual(app.cfg.autoheal["min_problem_s"], before)
        self.assertEqual(app.settings.overrides(), {})

    def test_overrides_survive_restart_and_reload(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "state.db")
            cfgfile = os.path.join(d, "config.json")
            with open(cfgfile, "w") as f:
                json.dump({"storage": {"path": db}, "hive": {"enabled": False}, "economics": {"enabled": False},
                           "rigs": [{"name": "r1", "ip": "127.0.0.1"}]}, f)
            app = App(config.load(cfgfile))
            app.settings.update({"autoheal.budget.power_cycle": 7, "autoheal.ladders.degraded_minor": []})
            app.set_autoheal_mode("on")
            app.reload()
            self.assertEqual(app.cfg.autoheal["budget"]["power_cycle"], 7)
            self.assertEqual(app.cfg.autoheal["ladders"]["degraded_minor"], [])
            self.assertEqual(app.cfg.autoheal["mode"], "on")
            app.store.close() if hasattr(app.store, "close") else None
            app2 = App(config.load(cfgfile))          # "restart"
            self.assertEqual(app2.cfg.autoheal["budget"]["power_cycle"], 7)
            self.assertEqual(app2.cfg.autoheal["mode"], "on")
            app2.settings.reset_all()
            self.assertEqual(app2.cfg.autoheal["budget"]["power_cycle"], 3)
            self.assertEqual(app2.cfg.autoheal["ladders"]["degraded_minor"], ["soft_reboot", "power_cycle"])


if __name__ == "__main__":
    unittest.main()
