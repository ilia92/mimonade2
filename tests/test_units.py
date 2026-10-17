import datetime as dt
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mimonade2 import config, legacy, scheduler  # noqa: E402
from mimonade2.collectors.miners import MinerStats  # noqa: E402
from mimonade2.collectors import pools  # noqa: E402
from mimonade2.collectors.pools import coin_for  # noqa: E402
from mimonade2.collectors.tasmota import PlugStats  # noqa: E402
from mimonade2.health import classify  # noqa: E402
from mimonade2.poller import RigState  # noqa: E402
from mimonade2.util import fmt_hash, parse_hashrate, redact  # noqa: E402

AH = config.DEFAULTS["autoheal"]


def st(hashrate=None, target=100e6, miner_ok=True, relay=True, power=500.0, reachable=None, plug=True):
    s = RigState(name="r")
    s.hashrate = hashrate
    s.target = target
    s.miner = MinerStats(ok=miner_ok, hashrate=hashrate or 0)
    s.reachable = True if miner_ok else reachable
    s.plug = PlugStats(ok=True, relay=relay, power=power) if plug else None
    return s


class ClassifyTest(unittest.TestCase):
    rig = config.Rig(name="r", target_hash=100e6, tasmota_ip="x")

    def c(self, s, desired=True, boot_until=0):
        return classify(self.rig, s, desired, boot_until, AH)[0]

    def test_truth_table(self):
        self.assertEqual(self.c(st(hashrate=100e6)), "ok")
        self.assertEqual(self.c(st(hashrate=96e6)), "ok")
        self.assertEqual(self.c(st(hashrate=80e6)), "degraded")
        self.assertEqual(self.c(st(hashrate=0)), "miner_down")
        self.assertEqual(self.c(st(hashrate=None, miner_ok=False, reachable=True)), "miner_down")
        self.assertEqual(self.c(st(hashrate=None, miner_ok=False, reachable=False)), "hung")
        self.assertEqual(self.c(st(hashrate=None, miner_ok=False, reachable=None)), "unknown")
        self.assertEqual(self.c(st(hashrate=None, miner_ok=False, reachable=False, power=3)), "no_power")
        self.assertEqual(self.c(st(hashrate=None, relay=False)), "relay_off")
        self.assertEqual(self.c(st(hashrate=None, relay=False), desired=False), "off_intended")
        self.assertEqual(self.c(st(hashrate=0), boot_until=9e12), "booting")

    def test_low_power_reading_ignored_while_hashing(self):
        self.assertEqual(self.c(st(hashrate=100e6, power=0)), "ok")

    def test_power_only_rig(self):
        r = config.Rig(name="p", target_hash=0, tasmota_ip="x")
        self.assertEqual(classify(r, st(hashrate=None, miner_ok=False), True, 0, AH)[0], "ok")


class UtilTest(unittest.TestCase):
    def test_parse_hashrate(self):
        self.assertEqual(parse_hashrate("780M"), 780e6)
        self.assertEqual(parse_hashrate("1.5 GH/s"), 1.5e9)
        self.assertEqual(parse_hashrate(0), 0.0)
        self.assertIsNone(parse_hashrate("auto"))
        with self.assertRaises(ValueError):
            parse_hashrate("lots")

    def test_fmt_and_redact(self):
        self.assertEqual(fmt_hash(785.88e6), "785.88 MH/s")
        self.assertEqual(redact("http://h:8/p?password=secret&wallet=x"), "http://h:8/p")
        self.assertEqual(coin_for("pearlhash", {}), "PRL")


class ConfigTest(unittest.TestCase):
    def test_validation(self):
        cfg = config.Config({"rigs": [{"name": "a", "ip": "10.0.0.1"}, {"name": "a", "ip": "10.0.0.2"},
                                      {"name": "bad name", "ip": "1.1.1.1"}, {"name": "all", "ip": "1.1.1.1"}],
                             "autoheal": {"mode": "yolo"}})
        errs = " ".join(cfg.validate())
        self.assertIn("duplicate", errs)
        self.assertIn("must match", errs)
        self.assertIn("reserved", errs)
        self.assertIn("autoheal.mode", errs)

    def test_env_secret(self):
        os.environ["T_SECRET"] = "s3"
        cfg = config.Config({"hive": {"token": "env:T_SECRET"}})
        self.assertEqual(cfg.hive["token"], "s3")


class SchedulerTest(unittest.TestCase):
    def test_sun_times_plausible(self):
        # mid-latitude (45N, 25E) around the equinox: sunrise ~04:30 UTC, sunset ~16:45 UTC
        rise, sset = scheduler.sun_times(dt.date(2026, 3, 20), 45.0, 25.0)
        self.assertTrue(4 <= rise.hour <= 5, rise)
        self.assertTrue(16 <= sset.hour <= 17, sset)
        self.assertEqual(scheduler.sun_times(dt.date(2026, 6, 21), 80.0, 0.0), (None, None))

    def test_spec_validation_and_next_run(self):
        self.assertEqual(scheduler.validate_spec("Sunset - 15"), "sunset-15")
        with self.assertRaises(ValueError):
            scheduler.validate_spec("25:00")
        nr = scheduler.next_run("06:30", "daily", 45, 25)
        self.assertGreater(nr, dt.datetime.now().timestamp())
        self.assertEqual(scheduler.parse_days("mon,fri"), [0, 4])


class LegacyImportTest(unittest.TestCase):
    def test_merge(self):
        with tempfile.TemporaryDirectory() as d:
            m, h = os.path.join(d, "m"), os.path.join(d, "h")
            os.makedirs(m)
            os.makedirs(h)
            with open(os.path.join(m, "translator.conf"), "w") as f:
                f.write('hive_api_key="s3cr3t-hive"\nserver_port="9091"\n')
            with open(os.path.join(m, "workers.txt"), "w") as f:
                f.write("#name hash fa mid ip cur res phase comment\n"
                        "rig-a  100 11 21 10.0.0.11 flux 10.0.0.41 1 NV\n"
                        "rig-p  0   0  0  0         flux 10.0.0.49 hs\n"
                        "#rig-x 1 1 1 10.0.0.99 x 10.0.0.98 1\n")
            with open(os.path.join(h, "manager.conf"), "w") as f:
                f.write('telegram_api_key="s3cr3t-tg"\nchat_id="-123"\ncoordinate_latitude="N45.5"\n'
                        'coordinate_longitude="W10.25"\nmessages_giveup=3\n')
            with open(os.path.join(h, "workers.txt"), "w") as f:
                f.write("rig-a 100 11 21 10.0.0.12 lol 10.0.0.41 --exclude\n")
            cfg, secrets = legacy.build(m, h)
        names = [r["name"] for r in cfg["rigs"]]
        self.assertEqual(names, ["rig-a", "rig-p"])
        a = cfg["rigs"][0]
        self.assertEqual(a["ip"], "10.0.0.12")          # hash_manager wins
        self.assertEqual(a["phase"], "1")
        self.assertFalse(a["autoheal"])                 # --exclude
        self.assertEqual(cfg["rigs"][1]["target_hash"], 0)
        self.assertEqual(secrets, {"MIMONADE2_HIVE_TOKEN": "s3cr3t-hive", "MIMONADE2_TELEGRAM_TOKEN": "s3cr3t-tg"})
        self.assertEqual(cfg["location"], {"latitude": 45.5, "longitude": -10.25})
        self.assertEqual(cfg["telegram"]["alert_repeat_limit"], 3)
        self.assertNotIn("s3cr3t", legacy.dump_yaml(cfg))
        self.assertEqual(cfg["rigs"][1]["miner"], "none")
        os.environ.update(secrets)   # secrets reach the service via its EnvironmentFile
        self.assertFalse(config.Config(cfg).validate())


class NetworkEstimateTest(unittest.TestCase):
    WTM = {"coins": {
        "Quantus": {"tag": "QUANTUS", "block_time": "14.4697", "block_reward": 0.3, "block_reward24": 0.3,
                    "difficulty": 4.3e14, "difficulty24": 4.3e14, "nethash": 29713706008734, "lagging": False},
        "Qubitcoin": {"tag": "QTC", "block_time": "682.0", "block_reward": 50.0, "difficulty": 4.8e15,
                      "difficulty24": 4.8e15, "nethash": 7144574050025, "lagging": False},
        "Stale": {"tag": "STL", "block_time": "60", "block_reward": 1, "nethash": 1e9, "lagging": True},
    }}

    def setUp(self):
        self._orig = pools.http_json
        pools.http_json = lambda url, **kw: self.WTM

    def tearDown(self):
        pools.http_json = self._orig

    def test_quantus_mapping_avoids_tag_collision(self):
        net = pools.fetch_network({"QUAN", "QTC", "STL"}, {})
        # miners report Quantus as QTC; WhatToMine's "QTC" tag is Qubitcoin - must not be used
        self.assertEqual(net["QTC"]["block_time"], 14.4697)
        self.assertEqual(net["QUAN"], net["QTC"])
        self.assertNotIn("STL", net)    # lagging data is skipped

    def test_daily_coins(self):
        net = pools.fetch_network({"QUAN"}, {})["QUAN"]
        # 786 MH/s on a ~29.7 TH/s network: ~0.0474 QUAN/day (WhatToMine's own calculator: ~0.048)
        self.assertAlmostEqual(pools.network_daily_coins(786e6, net), 0.0474, places=3)
        self.assertAlmostEqual(pools.network_daily_coins(786e6, net, fee=0.01), 0.0474 * 0.99, places=3)


class MetricsFormatTest(unittest.TestCase):
    def test_exposition_is_valid(self):
        from tests.test_engine import make_app, rig
        from tests.fakes import FakePlug, FakeSRB
        srb, plug = FakeSRB(), FakePlug()
        try:
            app = make_app([rig("rig-1", srb, plug)])
            app.poll_now()
            from mimonade2 import metrics
            text = metrics.render(app)
        finally:
            srb.close()
            plug.close()
        line_re = re.compile(r'^[a-zA-Z_:][a-zA-Z0-9_:]*(\{[^}]*\})? -?[0-9.eE+-]+(?:inf|nan)?$')
        seen_families, current = [], None
        for line in text.strip().splitlines():
            if line.startswith("# TYPE"):
                fam = line.split()[2]
                self.assertNotIn(fam, seen_families, f"family {fam} emitted twice")
                seen_families.append(fam)
                current = fam
                continue
            if line.startswith("#"):
                continue
            self.assertRegex(line, line_re)
        self.assertIn('mimonade2_rig_hashrate_hs{rig="rig-1",phase="1",coin="QTC"} 780000000', text)
        self.assertIn('rig_1{rigs="hash", currency="qtc"} 780', text)    # legacy, sanitised name
        self.assertIn('issue_rig_1{issues="is_issue"} 0', text)
        self.assertIn('sonoff_rig_1{sonoffs="power", phaseP="1"} 800', text)
        self.assertIsNotNone(current)


if __name__ == "__main__":
    unittest.main()
