"""End-to-end tests of polling, classification and the L1 ladder against fake devices."""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mimonade2 import config  # noqa: E402
from mimonade2.app import App  # noqa: E402
from tests.fakes import FakePlug, FakeSRB  # noqa: E402


def make_app(rigs, **autoheal):
    ah = {"mode": "on", "debounce_polls": 1, "min_problem_s": 0, "shutdown_wait_s": 0, "power_off_s": 0,
          "boot_grace_s": 0, "cooldown_s": 0, "wake_stagger_s": 0, "wait_after": {"miner_restart": 0, "soft_reboot": 0,
                                                              "power_cycle": 0, "power_on": 0}}
    ah.update(autoheal)
    cfg = config.Config({
        "storage": {"path": ":memory:"},
        "poll": {"timeout_s": 2, "ping": False},
        "hive": {"enabled": False},
        "economics": {"enabled": False},
        "autoheal": ah,
        "rigs": rigs,
    })
    assert not cfg.validate(), cfg.validate()
    return App(cfg)


def rig(name, srb, plug, **kw):
    d = {"name": name, "ip": "127.0.0.1", "miner": "srbminer", "miner_port": srb.port,
         "target_hash": "780M", "tasmota": {"ip": plug.addr}, "phase": "1"}
    d.update(kw)
    return d


def wait_for(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.fakes = []

    def tearDown(self):
        for f in self.fakes:
            f.close()

    def dev(self, **kw):
        srb, plug = FakeSRB(**{k: v for k, v in kw.items() if k in ("hashrate", "pool")}), FakePlug()
        self.fakes += [srb, plug]
        return srb, plug

    def test_healthy_rig_no_action(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug)])
        for _ in range(3):
            app.poll_now()
        self.assertEqual(app.poller.states["r1"].condition, "ok")
        self.assertEqual(plug.switches, [])
        self.assertEqual(app.engine.summary(), [])

    def test_hung_rig_power_cycled_then_budget_exhausted(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug)], budget={"miner_restart": 3, "soft_reboot": 1, "power_cycle": 2})
        app.poll_now()                       # first sight: running -> desired ON
        srb.up = False                       # miner API dead, ping disabled -> reachability unknown
        app.cfg.poll["ping"] = True          # 127.0.0.1 answers ping -> host up -> miner_down
        srb.close()
        self.fakes.remove(srb)
        app.cfg.rigs[0].ip = "127.0.0.1"
        app.poll_now()
        st = app.poller.states["r1"]
        self.assertIn(st.condition, ("miner_down", "hung"))
        # miner_restart has no channel (no ssh/hive) -> power_cycle is chosen
        self.assertTrue(wait_for(lambda: plug.switches == [False, True]), plug.switches)
        acts = app.store.actions(rig="r1")
        self.assertEqual(acts[0]["action"], "power_cycle")
        self.assertEqual(app.actions.budget_left("r1", "power_cycle"), 1)

    def test_dry_run_never_touches_plug(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug)], mode="dry_run")
        app.poll_now()
        srb.hashrate = 0
        for _ in range(4):
            app.poll_now()
        self.assertEqual(plug.switches, [])
        acts = app.store.actions(rig="r1")
        self.assertTrue(acts and all(a["mode"] in ("dry_run", "refused") for a in acts))
        self.assertTrue(any(a["action"] == "power_cycle" and a["mode"] == "dry_run" for a in acts))

    def test_budget_limits_hard_restarts(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug)], budget={"miner_restart": 0, "soft_reboot": 0, "power_cycle": 1})
        app.poll_now()
        srb.hashrate = 0                     # miner up, 0 hash -> miner_down
        app.poll_now()
        self.assertTrue(wait_for(lambda: len(plug.switches) == 2))
        inc = app.engine.incidents["r1"]
        inc["steps"].clear()                 # pretend a new incident wants another cycle
        inc["last_action"] = ""
        app.poll_now()
        time.sleep(0.3)
        self.assertEqual(len(plug.switches), 2, "second power cycle must be refused by the budget")
        self.assertEqual(app.actions.budget_left("r1", "power_cycle"), 0)
        # manual refill: earlier automatic actions stop counting, history is kept
        self.assertEqual(app.actions.reset_budget("r1", by="test")["power_cycle"], 1)
        self.assertTrue(any(a["action"] == "power_cycle" for a in app.store.actions(rig="r1")))
        inc["steps"].clear()
        inc["last_action"] = ""
        app.poll_now()
        self.assertTrue(wait_for(lambda: len(plug.switches) == 4), "refilled budget allows another cycle")
        self.assertEqual(app.actions.budget_left("r1", "power_cycle"), 0)

    def test_small_degradation_only_notifies(self):
        srb, plug = self.dev(hashrate=700e6)   # -10%: degraded (>5%) but below the 30% action threshold
        app = make_app([rig("r1", srb, plug)])
        for _ in range(4):
            app.poll_now()
        self.assertEqual(app.poller.states["r1"].condition, "degraded")
        self.assertEqual(plug.switches, [])
        self.assertIn("r1", app.engine.incidents)

    def _soft_recorder(self, app):
        calls = []
        app.actions.channel = lambda r, a: "ssh" if a in ("miner_restart", "soft_reboot", "shutdown") else (
            "tasmota" if a in ("power_on", "power_off", "power_cycle", "reset_energy") else "internal")
        app.actions._soft = lambda r, a: (calls.append(a), (True, "fake"))[1]
        return calls

    def test_small_degradation_soft_restarts_when_reachable(self):
        srb, plug = self.dev(hashrate=700e6)   # -10%
        app = make_app([rig("r1", srb, plug)], degraded_minor_after_s=0)
        calls = self._soft_recorder(app)
        esc = []
        app.escalate = lambda rig, text, buttons=None: esc.append(text)
        for _ in range(8):
            app.poll_now()
            wait_for(lambda: not app.actions.busy("r1"), 5)
            app.store.delete("boot_until:r1")
        self.assertEqual(calls[:1], ["soft_reboot"])
        self.assertTrue(wait_for(lambda: plug.switches == [False, True]), plug.switches)
        self.assertEqual([a["action"] for a in reversed(app.store.actions(rig="r1"))],
                         ["soft_reboot", "power_cycle"])
        self.assertTrue(any("restarts did not restore" in t for t in esc), esc)

    def test_small_degradation_no_soft_channel_power_cycles(self):
        srb, plug = self.dev(hashrate=700e6)   # no ssh/hive: soft steps skipped, plug still works
        app = make_app([rig("r1", srb, plug)], degraded_minor_after_s=0)
        app.poll_now()
        app.poll_now()
        self.assertTrue(wait_for(lambda: plug.switches == [False, True]), plug.switches)

    def test_small_degradation_ladder_disabled_only_notifies(self):
        srb, plug = self.dev(hashrate=700e6)
        app = make_app([rig("r1", srb, plug)], degraded_minor_after_s=0, ladders={"degraded_minor": []})
        esc = []
        app.escalate = lambda rig, text, buttons=None: esc.append(text)
        for _ in range(4):
            app.poll_now()
        self.assertEqual(plug.switches, [])
        self.assertEqual(esc, [])

    def test_small_degradation_waits_minor_after(self):
        srb, plug = self.dev(hashrate=700e6)
        app = make_app([rig("r1", srb, plug)], degraded_minor_after_s=3600, degraded_action_after_s=0)
        for _ in range(3):
            app.poll_now()
        time.sleep(0.3)
        self.assertEqual(plug.switches, [], "small dip must wait degraded_minor_after_s")

    def test_recovery_resolves_incident(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug)], mode="off")
        app.poll_now()
        srb.hashrate = 0
        app.poll_now()
        self.assertIn("r1", app.engine.incidents)
        srb.hashrate = 780e6
        app.poll_now()
        self.assertNotIn("r1", app.engine.incidents)
        self.assertTrue(any(e["kind"] == "incident_resolved" for e in app.store.events()))

    def test_mass_event_holds_all_restarts(self):
        rigs, plugs = [], []
        for i in range(4):
            srb, plug = self.dev()
            rigs.append(rig(f"r{i}", srb, plug))
            plugs.append((srb, plug))
        app = make_app(rigs)
        app.poll_now()
        for srb, _ in plugs:
            srb.hashrate = 0
        app.poll_now()
        app.poll_now()
        time.sleep(0.3)
        self.assertTrue(app.engine.hold_reason)
        self.assertTrue(all(p.switches == [] for _, p in plugs))

    def test_mass_event_lifted_while_one_rig_still_hashes(self):
        rigs, devs = [], []
        for i in range(4):
            srb, plug = self.dev(pool=f"pool{i}:1")
            rigs.append(rig(f"r{i}", srb, plug))
            devs.append((srb, plug))
        app = make_app(rigs)
        app.poll_now()
        for srb, _ in devs[1:]:
            srb.hashrate = 0          # 3/4 down, but r0 still hashes: not an external outage
        app.poll_now()
        self.assertEqual(app.engine.hold_reason, "")
        self.assertTrue(wait_for(lambda: all(p.switches == [False, True] for _, p in devs[1:])),
                        [p.switches for _, p in devs])
        self.assertEqual(devs[0][1].switches, [])

    def test_relay_off_is_switched_on_despite_mass_hold(self):
        rigs, devs = [], []
        for i in range(4):
            srb, plug = self.dev()
            rigs.append(rig(f"r{i}", srb, plug))
            devs.append((srb, plug))
        app = make_app(rigs)
        app.poll_now()
        for srb, plug in devs[:3]:
            srb.hashrate = 0
        devs[3][1].relay = False
        devs[3][0].hashrate = 0
        app.poll_now()
        self.assertTrue(app.engine.hold_reason)
        self.assertTrue(wait_for(lambda: devs[3][1].switches == [True]), devs[3][1].switches)
        self.assertTrue(all(p.switches == [] for _, p in devs[:3]))

    def test_power_outage_wakes_rigs_staggered(self):
        rigs, devs = [], []
        for i in range(4):
            srb, plug = self.dev()
            rigs.append(rig(f"r{i}", srb, plug))
            devs.append((srb, plug))
        app = make_app(rigs, wake_stagger_s=3600, boot_grace_s=600)
        sent = []
        app.notify = lambda text, buttons=None: sent.append(text)
        app.poll_now()                        # all running => desired ON
        for srb, plug in devs:                # mains blip: plugs reboot with the relay OFF
            srb.hashrate, plug.relay = 0, False
            plug.uptime_s, plug.restart_reason = 60, "Power On"
        app.poll_now()
        self.assertTrue(any("Power outage" in t for t in sent), sent)
        self.assertEqual(app.engine.hold_reason, "")
        self.assertTrue(wait_for(lambda: devs[0][1].switches == [True]))
        self.assertEqual([p.switches for _, p in devs[1:]], [[], [], []])   # one per stagger window
        app.engine._last_power_ts = 0
        app.poll_now()
        self.assertTrue(wait_for(lambda: devs[1][1].switches == [True]))
        app.poll_now()                        # same outage: announced only once
        self.assertEqual(sum("Power outage" in t for t in sent), 1)

    def test_pool_outage_holds(self):
        a_srb, a_plug = self.dev(pool="pool.x:1")
        b_srb, b_plug = self.dev(pool="pool.x:1")
        c_srb, c_plug = self.dev(pool="other:1")
        d_srb, d_plug = self.dev(pool="other2:1")
        d_srb2, d_plug2 = self.dev(pool="other3:1")
        app = make_app([rig("a", a_srb, a_plug), rig("b", b_srb, b_plug), rig("c", c_srb, c_plug),
                        rig("d", d_srb, d_plug), rig("e", d_srb2, d_plug2)], mass_event_min_rigs=3,
                       mass_event_fraction=0.6)
        app.poll_now()
        a_srb.hashrate = b_srb.hashrate = 0
        app.poll_now()
        time.sleep(0.3)
        self.assertEqual(a_plug.switches, [])
        self.assertEqual(b_plug.switches, [])

    def test_first_sight_off_rig_is_not_powered_on(self):
        srb, plug = self.dev()
        plug.relay = False
        srb.close()
        self.fakes.remove(srb)
        app = make_app([rig("r1", srb, plug)])
        for _ in range(3):
            app.poll_now()
        self.assertEqual(app.poller.states["r1"].condition, "off_intended")
        self.assertEqual(plug.switches, [])

    def test_relay_off_unexpectedly_is_switched_on(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug)])
        app.poll_now()                       # desired ON
        plug.relay = False                   # e.g. mains blip with PowerOnState=0
        app.poll_now()
        self.assertTrue(wait_for(lambda: plug.switches == [True]), plug.switches)

    def test_protected_rig_escalates_only(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug, protected=True)])
        app.poll_now()
        srb.hashrate = 0
        app.poll_now()
        app.poll_now()
        time.sleep(0.2)
        self.assertEqual(plug.switches, [])
        self.assertTrue(any(e["kind"] == "escalation" for e in app.store.events()))

    def test_autoheal_actions_allow_list(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug, autoheal_actions=["soft_reboot"],
                            ssh={"enabled": True, "user": "admin",
                                 "commands": {"soft_reboot": "sudo -n systemctl reboot"}})])
        r1 = app.cfg.rig("r1")
        self.assertEqual(r1.ssh_commands, {"soft_reboot": "sudo -n systemctl reboot"})
        ok, why = app.actions.can(r1, "power_cycle", "autoheal")
        self.assertFalse(ok)
        self.assertIn("not allowed", why)
        self.assertFalse(app.actions.can(r1, "miner_restart", "ai")[0])
        self.assertTrue(app.actions.can(r1, "soft_reboot", "autoheal")[0])
        self.assertTrue(app.actions.can(r1, "power_cycle", "api")[0])   # manual commands are not limited
        sent = []
        app.actions._soft = lambda rg, action: (sent.append((rg.name, action)), (True, "ok"))[1]
        app.poll_now()
        srb.hashrate = 0                     # miner_down: ladder skips miner_restart/power_cycle
        app.poll_now()
        app.poll_now()
        self.assertTrue(wait_for(lambda: sent == [("r1", "soft_reboot")]), sent)
        self.assertEqual(plug.switches, [])

    def test_autoheal_actions_validation(self):
        cfg = config.Config({"rigs": [{"name": "r1", "ip": "1.2.3.4", "autoheal_actions": ["reboot"],
                                       "ssh": {"commands": {"nope": "x"}}}]})
        errs = " ".join(cfg.validate())
        self.assertIn("autoheal_actions", errs)
        self.assertIn("ssh.commands", errs)

    def test_manual_stop_guard_when_plug_unreachable(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug)])
        app.poll_now()
        plug.up = False
        res = app.actions.run("r1", "stop", source="api", background=False)
        self.assertFalse(res.ok)
        self.assertIn("refusing", res.detail)
        self.assertTrue(app.actions.desired_on("r1"))

    def test_maintenance_monitors_but_never_acts(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug)])
        app.poll_now()
        app.actions.set_maintenance("r1", True, by="test")
        srb.hashrate = 0
        plug.relay = False                   # even a relay that is off is left alone
        for _ in range(3):
            app.poll_now()
        time.sleep(0.2)
        self.assertEqual(plug.switches, [])
        self.assertEqual(app.poller.states["r1"].condition, "relay_off")     # still monitored
        self.assertEqual(len(app.engine.summary()), 1)                        # incident tracked
        self.assertFalse(any(e["kind"] == "escalation" for e in app.store.events()))
        self.assertTrue(app.status_dict()["rigs"][0]["maintenance"])
        # schedules are refused too, manual actions still work
        self.assertFalse(app.actions.run("r1", "stop", source="schedule", background=False).ok)
        self.assertTrue(app.actions.run("r1", "power_on", source="api", background=False).ok)
        from mimonade2 import metrics
        self.assertIn('mimonade2_rig_maintenance{rig="r1"} 1', metrics.render(app))

    def test_maintenance_end_resumes_autoheal(self):
        srb, plug = self.dev()
        app = make_app([rig("r1", srb, plug)])
        app.poll_now()
        app.actions.set_maintenance("r1", True, minutes=0.001)       # expires almost immediately
        plug.relay = False
        time.sleep(0.1)
        app.poll_now()                       # expiry announced, then the ladder runs again
        self.assertFalse(app.actions.in_maintenance("r1"))
        self.assertTrue(any("maintenance mode OFF" in e["message"] for e in app.store.events()))
        self.assertTrue(wait_for(lambda: plug.switches == [True]), plug.switches)

    def test_maintenance_rig_does_not_trigger_fleet_hold(self):
        rigs, devs = [], []
        for i in range(2):
            srb, plug = self.dev()
            devs.append((srb, plug))
            rigs.append(rig(f"r{i}", srb, plug))
        app = make_app(rigs, mass_event_min_rigs=1, mass_event_fraction=0.5, mass_event_unless_hashing=False)
        app.poll_now()
        app.actions.set_maintenance("r0", True)
        devs[0][0].hashrate = 0
        app.poll_now()
        self.assertEqual(app.engine.hold_reason, "")


if __name__ == "__main__":
    unittest.main()


class HiddenRigTest(unittest.TestCase):
    def setUp(self):
        self.fakes = []

    def tearDown(self):
        for f in self.fakes:
            f.close()

    def dev(self):
        srb, plug = FakeSRB(), FakePlug()
        self.fakes += [srb, plug]
        return srb, plug

    def test_hidden_rig_excluded_and_restorable(self):
        s1, p1 = self.dev()
        s2, p2 = self.dev()
        app = make_app([rig("r1", s1, p1), rig("r2", s2, p2, hidden=True)])
        app.poll_now()
        # config-hidden rig is not polled, not in status, not in metrics
        self.assertIn("r1", app.poller.states)
        self.assertNotIn("r2", app.poller.states)
        names = [r["name"] for r in app.status_dict()["rigs"]]
        self.assertEqual(names, ["r1"])
        self.assertEqual(app.status_dict()["parked"], ["r2"])
        self.assertEqual(app.expand_rigs(["all"]), ["r1"])          # bulk ops skip parked
        self.assertEqual(app.expand_rigs_any(["all"]), ["r1", "r2"])
        from mimonade2 import metrics
        self.assertNotIn('rig="r2"', metrics.render(app))

    def test_runtime_hide_unhide(self):
        s1, p1 = self.dev()
        app = make_app([rig("r1", s1, p1)])
        app.poll_now()
        self.assertFalse(app.is_hidden("r1"))
        app.set_hidden("r1", True)
        self.assertTrue(app.is_hidden("r1"))
        app.poll_now()
        self.assertNotIn("r1", app.poller.states)                  # dropped from monitoring
        self.assertEqual(app.status_dict()["rigs"], [])
        app.set_hidden("r1", False)
        app.poll_now()
        self.assertIn("r1", app.poller.states)                     # restored
