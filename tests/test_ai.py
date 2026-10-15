"""L2 agent loop against a fake Anthropic Messages endpoint (no network, no cost)."""

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tests.fakes import FakePlug, FakeSRB  # noqa: E402
from tests.test_engine import make_app, rig, wait_for  # noqa: E402


class FakeAnthropic:
    """Turn 1: ask for rig state. Turn 2: request a power cycle. Turn 3: summary."""

    def __init__(self):
        self.requests = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append({"headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                n = len(fake.requests)
                if n == 1:
                    resp = {"stop_reason": "tool_use", "content": [
                        {"type": "text", "text": "Checking the rig."},
                        {"type": "tool_use", "id": "tu_1", "name": "get_rig_state", "input": {}}]}
                elif n == 2:
                    resp = {"stop_reason": "tool_use", "content": [
                        {"type": "tool_use", "id": "tu_2", "name": "run_action",
                         "input": {"action": "power_cycle", "reason": "miner stuck at 0 hash"}}]}
                else:
                    resp = {"stop_reason": "end_turn", "content": [
                        {"type": "text", "text": "Power-cycled the rig; check the PSU if it recurs."}]}
                data = json.dumps(resp).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


class AITest(unittest.TestCase):
    def test_l2_loop_acts_within_budget(self):
        srb, plug, fake = FakeSRB(), FakePlug(), FakeAnthropic()
        try:
            # L1 cannot do anything (empty ladder) -> L2 takes over
            app = make_app([rig("r1", srb, plug)], ladders={"miner_down": []})
            app.cfg.ai.update({"provider": "anthropic", "api_key": "test-key", "base_url": fake.url})
            app.poll_now()
            srb.hashrate = 0
            app.poll_now()
            self.assertTrue(wait_for(lambda: plug.switches == [False, True], 15), plug.switches)
            self.assertTrue(wait_for(lambda: any(e["kind"] == "ai" for e in app.store.events()), 5))
            first = fake.requests[0]
            self.assertEqual(first["headers"]["x-api-key"], "test-key")
            self.assertEqual(first["headers"]["anthropic-version"], "2023-06-01")
            self.assertEqual(first["body"]["model"], "claude-opus-5-5")
            self.assertEqual(first["body"]["thinking"], {"type": "adaptive"})
            self.assertEqual(first["body"]["fallbacks"], "default")
            # the full assistant content is echoed back, followed by the tool_result
            second = fake.requests[1]["body"]["messages"]
            self.assertEqual(second[1]["role"], "assistant")
            self.assertEqual(second[2]["content"][0]["type"], "tool_result")
            self.assertEqual(second[2]["content"][0]["tool_use_id"], "tu_1")
            acts = app.store.actions(rig="r1")
            self.assertEqual(acts[0]["source"], "ai")
            self.assertEqual(app.actions.budget_left("r1", "power_cycle"), 2)
        finally:
            srb.close()
            plug.close()
            fake.srv.shutdown()

    def test_ai_respects_protected_rig(self):
        srb, plug = FakeSRB(), FakePlug()
        try:
            app = make_app([rig("r1", srb, plug, protected=True)])
            app.poll_now()
            res = app.actions.run("r1", "power_cycle", source="ai", background=False)
            self.assertFalse(res.ok)
            self.assertEqual(plug.switches, [])
        finally:
            srb.close()
            plug.close()


if __name__ == "__main__":
    unittest.main()
