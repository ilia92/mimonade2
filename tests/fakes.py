"""In-process fake devices (Tasmota plug, SRBMiner API) for end-to-end tests."""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Server:
    def __init__(self, handler_cls):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.srv.fake = self
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def addr(self) -> str:
        return f"127.0.0.1:{self.port}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakePlug(_Server):
    """Tasmota POW: /cm?cmnd=Status 0 | Power On | Power Off."""

    def __init__(self, relay=True, power=800.0):
        self.relay, self.power, self.voltage = relay, power, 230.0
        self.switches: list[bool] = []
        self.up = True
        self.uptime_s, self.restart_reason = 86400, "Software/System restart"
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                if not fake.up:
                    self.send_response(500)
                    self.end_headers()
                    return
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                cmnd = (q.get("cmnd") or [""])[0]
                if cmnd == "Power On":
                    fake.relay = True
                    fake.switches.append(True)
                    body = {"POWER": "ON"}
                elif cmnd == "Power Off":
                    fake.relay = False
                    fake.switches.append(False)
                    body = {"POWER": "OFF"}
                else:
                    p = fake.power if fake.relay else 0
                    body = {"Status": {"Power": int(fake.relay)},
                            "StatusSTS": {"POWER": "ON" if fake.relay else "OFF", "UptimeSec": fake.uptime_s},
                            "StatusPRM": {"RestartReason": fake.restart_reason},
                            "StatusSNS": {"ENERGY": {"Total": 100.5, "Today": 1.2, "Power": p,
                                                     "Voltage": fake.voltage, "Current": p / 230, "Factor": 0.97}}}
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        super().__init__(H)


class FakeSRB(_Server):
    def __init__(self, hashrate=780e6, pool="pool.example.com:1234", wallet="WALLET.rig"):
        self.hashrate, self.pool, self.wallet, self.up = hashrate, pool, wallet, True
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                if not fake.up:
                    self.send_response(503)
                    self.end_headers()
                    return
                body = {
                    "miner_version": "3.7.5", "mining_time": 3600,
                    "gpu_devices": [{"id": 0, "device": "gpu0", "model": "test_gpu", "temperature": 55,
                                     "fan_speed_rpm": 1500, "asic_power": 120}],
                    "algorithms": [{"name": "quantus", "pool": {"pool": fake.pool, "wallet": fake.wallet},
                                    "shares": {"accepted": 10, "rejected": 1},
                                    "hashrate": {"1min": fake.hashrate, "gpu": {"gpu0": fake.hashrate,
                                                                                "total": fake.hashrate}}}],
                }
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        super().__init__(H)
