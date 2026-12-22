"""HTTP API tests: auth, legacy hash_manager compatibility, v1 endpoints."""

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mimonade2.web import serve  # noqa: E402
from tests.fakes import FakePlug, FakeSRB  # noqa: E402
from tests.test_engine import make_app, rig, wait_for  # noqa: E402


class WebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srb, cls.plug = FakeSRB(), FakePlug()
        cls.app = make_app([rig("r1", cls.srb, cls.plug), rig("r2", cls.srb, cls.plug)], mode="off")
        cls.app.cfg.server.update({"listen": "127.0.0.1", "port": 0, "api_token": "tok"})
        cls.app.cfg.location.update({"latitude": 45.0, "longitude": 25.0})
        cls.app.poll_now()
        cls.srv = serve(cls.app)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srb.close()
        cls.plug.close()

    def req(self, method, path, body=None, token="tok"):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-API-Token"] = token
        r = urllib.request.Request(self.base + path, method=method, headers=headers,
                                   data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if resp.headers.get_content_type() == "application/json" else raw.decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_metrics_and_test_need_no_token(self):
        code, text = self.req("GET", "/metrics", token=None)
        self.assertEqual(code, 200)
        self.assertIn("mimonade2_rig_hashrate_hs", text)
        self.assertEqual(self.req("GET", "/test", token=None), (200, "Test PASS!"))

    def test_payouts_api(self):
        self.app.store.add_payouts("herominers", "XEL", "w", [(time.time() - 3600, 0.5)])
        code, body = self.req("GET", "/api/v1/payouts?days=2", token=None)
        self.assertEqual(code, 200)
        self.assertEqual(body["totals"], {"XEL": 0.5})
        self.assertEqual(body["payouts"][0]["count"], 1)
        self.assertEqual(self.req("GET", "/api/v1/payouts?group=week", token=None)[0], 400)
        _, text = self.req("GET", "/metrics", token=None)
        self.assertIn('mimonade2_pool_payouts_coins_total{pool="herominers",coin="XEL"} 0.5', text)

    def test_settings_api(self):
        code, body = self.req("GET", "/api/v1/settings", token=None)
        self.assertEqual(code, 200)
        keys = {s["key"] for s in body["settings"]}
        self.assertIn("autoheal.degraded_minor_after_s", keys)
        self.assertFalse(any("token" in k or "api_key" in k for k in keys))
        self.assertEqual(self.req("POST", "/api/v1/settings", {"values": {"autoheal.cooldown_s": 5}}, token="wrong")[0], 401)
        code, body = self.req("POST", "/api/v1/settings", {"values": {"autoheal.cooldown_s": 5}})
        self.assertEqual(code, 200, body)
        self.assertEqual(self.app.cfg.autoheal["cooldown_s"], 5)
        code, body = self.req("POST", "/api/v1/settings", {"values": {"autoheal.cooldown_s": -5}})
        self.assertEqual(code, 400)
        self.assertIn("at least", body["error"])
        code, body = self.req("DELETE", "/api/v1/settings")
        self.assertEqual(code, 200)
        self.assertEqual(self.app.cfg.autoheal["cooldown_s"], 0)   # file value from make_app

    def test_write_requires_token(self):
        code, body = self.req("POST", "/api/v1/autoheal", {"mode": "dry_run"}, token="wrong")
        self.assertEqual(code, 401)
        code, body = self.req("GET", "/rigstart?rig=r1", token=None)
        self.assertEqual(code, 401)

    def test_status(self):
        code, d = self.req("GET", "/api/v1/status", token=None)
        self.assertEqual(code, 200)
        self.assertEqual([r["name"] for r in d["rigs"]], ["r1", "r2"])
        self.assertEqual(d["rigs"][0]["condition"], "ok")
        self.assertNotIn("wallet", json.dumps(d["rigs"][0]["miner"]))

    def test_legacy_rigstart_shape(self):
        n = len(self.plug.switches)
        code, d = self.req("GET", "/rigstart?rig=r1")
        self.assertEqual(code, 200)
        self.assertEqual(set(d), {"ok", "code", "stdout", "stderr", "argv"})
        self.assertTrue(d["ok"])
        self.assertEqual(d["argv"], ["main.sh", "rigstart", "r1"])
        self.assertTrue(wait_for(lambda: len(self.plug.switches) == n + 1))
        code, d = self.req("POST", "/action/rigstart?rig=unknown")
        self.assertEqual(code, 400)
        self.assertIn("unknown rig", d["stderr"])

    def test_legacy_schedule_cycle(self):
        code, d = self.req("POST", "/schedule/create", {"action": "start", "time": "sunrise+10", "rigs": ["r1"]})
        self.assertEqual(code, 200, d)
        code, d = self.req("GET", "/schedule/list")
        self.assertIn("start", d["stdout"])
        job = d["stdout"].split("\t")[0]
        code, d = self.req("GET", f"/schedule/rm?job_id={job}")
        self.assertTrue(d["ok"])

    def test_v1_schedule_validation(self):
        code, d = self.req("POST", "/api/v1/schedules", {"action": "explode", "at": "10:00", "rigs": ["r1"]})
        self.assertEqual(code, 400)

    def test_mode_switch(self):
        code, d = self.req("POST", "/api/v1/autoheal", {"mode": "dry_run"})
        self.assertEqual((code, d["mode"]), (200, "dry_run"))
        self.req("POST", "/api/v1/autoheal", {"mode": "off"})

    def test_maintenance_api(self):
        self.assertEqual(self.req("POST", "/api/v1/rigs/r1/maintenance", {"minutes": 5}, token=None)[0], 401)
        code, d = self.req("POST", "/api/v1/rigs/r1/maintenance", {"minutes": 5, "reason": "GPU swap"})
        self.assertEqual((code, d["rigs"]), (200, ["r1"]))
        m = self.req("GET", "/api/v1/rigs/r1", token=None)[1]["maintenance"]
        self.assertEqual(m["reason"], "GPU swap")
        self.assertEqual(self.req("DELETE", "/api/v1/rigs/r1/maintenance")[0], 200)
        self.assertIsNone(self.req("GET", "/api/v1/rigs/r1", token=None)[1]["maintenance"])

    def test_budget_reset_api(self):
        self.assertEqual(self.req("POST", "/api/v1/rigs/r1/budget/reset", token=None)[0], 401)
        code, d = self.req("POST", "/api/v1/rigs/r1/budget/reset")
        self.assertEqual(code, 200)
        self.assertEqual(set(d["budget"]["r1"]), {"miner_restart", "soft_reboot", "power_cycle"})
        self.assertEqual(self.req("POST", "/api/v1/rigs/nope/budget/reset")[0], 404)
        st = self.req("GET", "/api/v1/rigs/r1", token=None)[1]
        self.assertIn("budget_limit", st)

    def test_passthrough_removed(self):
        self.assertEqual(self.req("GET", "/passthrough?arg=pinger")[0], 410)

    def test_status_page(self):
        code, html = self.req("GET", "/status", token=None)
        self.assertEqual(code, 200)
        self.assertIn("<title>Rig Status</title>", html)
        self.assertIn('href="/favicon.svg"', html)

    def test_favicon(self):
        code, svg = self.req("GET", "/favicon.svg", token=None)
        self.assertEqual(code, 200)
        self.assertIn("<svg", svg)


class TelegramLogicTest(unittest.TestCase):
    def test_commands_without_network(self):
        srb, plug = FakeSRB(), FakePlug()
        try:
            app = make_app([rig("r1", srb, plug)], mode="off")
            app.poll_now()
            bot = app.bot
            self.assertIn("Test PASS", bot.on_command("/test", [])[0])
            self.assertIn("r1", bot.on_command("/pinger", [])[0])
            text, buttons = bot.on_command("/rigstop", ["all"])
            self.assertIsNone(buttons)          # single rig: no confirmation needed
            self.assertIn("r1", text)
            self.assertIn("scheduled", bot.on_command("/schedule", ["start", "06:00", "r1"])[0])
            self.assertIn("#", bot.on_command("/schedule", ["list"])[0])
            self.assertIn("dry_run", bot.on_command("/autoheal", ["dry_run"])[0])
            self.assertIn("unknown rig", bot.on_command("/rigres", ["nope"])[0])
            self.assertIn("maintenance for", bot.on_command("/maint", ["r1", "30"])[0])
            self.assertTrue(app.actions.maintenance("r1")["until"] > time.time())
            self.assertIn("🛠", bot.on_command("/pinger", [])[0])
            self.assertIn("maintenance off", bot.on_command("/unmaint", ["r1"])[0])
            self.assertIn("none of those", bot.on_command("/unmaint", ["r1"])[0])
            self.assertIn("refilled", bot.on_command("/refill", ["r1"])[0])
            self.assertIn("unknown rig", bot.on_command("/refill", ["nope"])[0])
            time.sleep(0.1)
        finally:
            srb.close()
            plug.close()


if __name__ == "__main__":
    unittest.main()
