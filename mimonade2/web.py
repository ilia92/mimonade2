"""Built-in web server: /metrics, REST API (/api/v1 + legacy hash_manager paths), status page."""

from __future__ import annotations

import hmac
import json
import os
import re
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import metrics
from .util import log

STATIC_DIR = os.path.join(os.path.dirname(__file__), "web")


class Request:
    def __init__(self, method, path, query, body, params, headers):
        self.method, self.path, self.query, self.body, self.params, self.headers = (
            method, path, query, body, params, headers)

    def q(self, key, default=None):
        v = self.query.get(key)
        return v[0] if v else default

    def qlist(self, key) -> list[str]:
        return self.query.get(key) or []

    def b(self, key, default=None):
        return (self.body or {}).get(key, default) if isinstance(self.body, dict) else default


class Resp:
    def __init__(self, status=200, data=None, ctype="application/json", headers=None):
        self.status, self.data, self.ctype, self.headers = status, data, ctype, headers or {}


ROUTES: list[tuple[str, re.Pattern, callable, bool]] = []


def route(methods: str, pattern: str, write: bool = False):
    def deco(fn):
        for m in methods.split(","):
            ROUTES.append((m, re.compile(f"^{pattern}$"), fn, write))
        return fn
    return deco


def err(status: int, msg: str) -> Resp:
    return Resp(status, {"ok": False, "error": msg})


# ---------------------------------------------------------------- basic / metrics
@route("GET", "/metrics")
def _metrics(app, req):
    return Resp(200, metrics.render(app), "text/plain; version=0.0.4; charset=utf-8")


@route("GET", "/test")
def _test(app, req):
    return Resp(200, "Test PASS!", "text/plain; charset=utf-8")


@route("GET", "/")
def _root(app, req):
    return Resp(302, "", "text/plain", {"Location": "/status"})


@route("GET", "/healthz")
def _healthz(app, req):
    age = time.time() - app.poller.last_cycle_ts if app.poller.last_cycle_ts else None
    interval = float(app.cfg.poll["interval_s"])
    ok = age is not None and age < 4 * interval + 60
    return Resp(200 if ok else 503, {"ok": ok, "last_poll_age_s": age})


@route("GET", "/status")
def _status_page(app, req):
    with open(os.path.join(STATIC_DIR, "status.html"), encoding="utf-8") as f:
        return Resp(200, f.read(), "text/html; charset=utf-8")


@route("GET", "/favicon.svg")
def _favicon(app, req):
    with open(os.path.join(STATIC_DIR, "favicon.svg"), encoding="utf-8") as f:
        return Resp(200, f.read(), "image/svg+xml")


@route("GET", "/favicon.ico")
def _favicon_ico(app, req):
    return Resp(301, "", "text/plain", {"Location": "/favicon.svg"})


# ---------------------------------------------------------------- API v1 (read)
@route("GET", "/api/v1/status")
def _api_status(app, req):
    return Resp(200, app.status_dict())


@route("GET", "/api/v1/rigs")
def _api_rigs(app, req):
    return Resp(200, app.status_dict()["rigs"])


@route("GET", r"/api/v1/rigs/(?P<rig>[^/]+)")
def _api_rig(app, req):
    for r in app.status_dict()["rigs"]:
        if r["name"] == req.params["rig"]:
            return Resp(200, r)
    return err(404, "unknown rig")


@route("GET", r"/api/v1/rigs/(?P<rig>[^/]+)/history")
def _api_history(app, req):
    hours = min(24 * 30, float(req.q("hours", 24)))
    return Resp(200, app.store.samples(req.params["rig"], time.time() - hours * 3600, limit=10000))


@route("GET", "/api/v1/events")
def _api_events(app, req):
    return Resp(200, app.store.events(limit=min(1000, int(req.q("limit", 100))), rig=req.q("rig")))


@route("GET", "/api/v1/actions")
def _api_actions(app, req):
    return Resp(200, app.store.actions(limit=min(1000, int(req.q("limit", 100))), rig=req.q("rig")))


@route("GET", "/api/v1/incidents")
def _api_incidents(app, req):
    return Resp(200, app.engine.summary())


@route("GET", "/api/v1/budget")
def _api_budget(app, req):
    return Resp(200, {r.name: {a: app.actions.budget_left(r.name, a)
                               for a in ("miner_restart", "soft_reboot", "power_cycle")} for r in app.cfg.rigs})


@route("POST", r"/api/v1/rigs/(?P<rig>[^/]+)/budget/reset", write=True)
def _api_budget_reset(app, req):
    try:
        names = app.expand_rigs([req.params["rig"]])
    except ValueError as e:
        return err(404, str(e))
    return Resp(200, {"ok": True, "budget": {n: app.actions.reset_budget(n, by="api") for n in names}})


@route("GET", "/api/v1/economics")
def _api_eco(app, req):
    return Resp(200, app.economics.snapshot())


@route("GET", "/api/v1/payouts")
def _api_payouts(app, req):
    try:
        days = min(max(float(req.q("days", 30)), 0), 3660)
        tz = float(req.q("tz_offset", 0))
    except ValueError:
        return err(400, "days and tz_offset must be numbers")
    group = req.q("group", "day")
    if group not in ("day", "none"):
        return err(400, "group must be 'day' or 'none'")
    return Resp(200, app.economics.payouts(days, group, tz))


@route("GET", "/api/v1/schedules")
def _api_sched_list(app, req):
    return Resp(200, app.scheduler.list())


@route("GET", "/api/v1/autoheal")
def _api_ah(app, req):
    return Resp(200, {"mode": app.cfg.autoheal["mode"], "hold": app.engine.hold_reason})


@route("GET", "/api/v1/settings")
def _api_settings(app, req):
    return Resp(200, {"settings": app.settings.describe()})


# ---------------------------------------------------------------- API v1 (write)
@route("POST", "/api/v1/settings", write=True)
def _api_settings_set(app, req):
    values = req.b("values", req.body if isinstance(req.body, dict) else None)
    if not isinstance(values, dict) or not values:
        return err(400, 'body must be {"values": {"section.key": value, ...}} (null resets to the config file)')
    try:
        changes = app.settings.update(values, by="api")
    except ValueError as e:
        return err(400, str(e))
    return Resp(200, {"ok": True, "changes": changes, "settings": app.settings.describe()})


@route("DELETE", "/api/v1/settings", write=True)
def _api_settings_reset(app, req):
    try:
        changes = app.settings.reset_all(by="api")
    except ValueError as e:
        return err(400, str(e))
    return Resp(200, {"ok": True, "changes": changes, "settings": app.settings.describe()})


@route("POST", r"/api/v1/rigs/(?P<rig>[^/]+)/actions/(?P<action>[a-z_]+)", write=True)
def _api_action(app, req):
    try:
        names = app.expand_rigs([req.params["rig"]])
    except ValueError as e:
        return err(404, str(e))
    results = [app.actions.run(n, req.params["action"], source="api", level="manual").__dict__ for n in names]
    return Resp(200, {"ok": all(r["ok"] for r in results), "results": results})


@route("POST", r"/api/v1/rigs/(?P<rig>[^/]+)/mute", write=True)
def _api_mute(app, req):
    mins = float(req.b("minutes", req.q("minutes", 240)))
    for n in app.expand_rigs([req.params["rig"]]):
        app.engine.mute(n, mins * 60)
    return Resp(200, {"ok": True, "muted_minutes": mins})


@route("DELETE", r"/api/v1/rigs/(?P<rig>[^/]+)/mute", write=True)
def _api_unmute(app, req):
    for n in app.expand_rigs([req.params["rig"]]):
        app.engine.unmute(n)
    return Resp(200, {"ok": True})


@route("POST", r"/api/v1/rigs/(?P<rig>[^/]+)/maintenance", write=True)
def _api_maint_on(app, req):
    try:
        names = app.expand_rigs([req.params["rig"]])
        mins = req.b("minutes", req.q("minutes"))
        mins = float(mins) if mins not in (None, "", 0, "0") else None
    except ValueError as e:
        return err(400, str(e))
    reason = str(req.b("reason", req.q("reason", "")) or "")[:200]
    for n in names:
        app.actions.set_maintenance(n, True, minutes=mins, reason=reason, by="api")
    return Resp(200, {"ok": True, "rigs": names, "minutes": mins})


@route("DELETE", r"/api/v1/rigs/(?P<rig>[^/]+)/maintenance", write=True)
def _api_maint_off(app, req):
    try:
        names = app.expand_rigs([req.params["rig"]])
    except ValueError as e:
        return err(404, str(e))
    for n in names:
        app.actions.set_maintenance(n, False, by="api")
    return Resp(200, {"ok": True, "rigs": names})


@route("POST", r"/api/v1/rigs/(?P<rig>[^/]+)/ack", write=True)
def _api_ack(app, req):
    return Resp(200, {"ok": app.engine.ack(req.params["rig"])})


@route("POST", r"/api/v1/rigs/(?P<rig>[^/]+)/hide", write=True)
def _api_hide(app, req):
    if app.cfg.rig(req.params["rig"]) is None:
        return err(404, "unknown rig")
    app.set_hidden(req.params["rig"], True)
    return Resp(200, {"ok": True, "hidden": True})


@route("POST", r"/api/v1/rigs/(?P<rig>[^/]+)/unhide", write=True)
def _api_unhide(app, req):
    if app.cfg.rig(req.params["rig"]) is None:
        return err(404, "unknown rig")
    app.set_hidden(req.params["rig"], False)
    return Resp(200, {"ok": True, "hidden": False})


@route("POST", "/api/v1/schedules", write=True)
def _api_sched_create(app, req):
    try:
        s = app.scheduler.create(req.b("action", ""), _rigs_from(req) or ["all"], req.b("at", req.b("time", "")),
                                 days=req.b("days", "daily"), once=bool(req.b("once", True)), note=req.b("note", ""))
    except ValueError as e:
        return err(400, str(e))
    return Resp(201, s)


@route("DELETE", r"/api/v1/schedules/(?P<sid>all|\d+)", write=True)
def _api_sched_rm(app, req):
    return Resp(200, {"ok": True, "removed": app.scheduler.remove(req.params["sid"])})


@route("POST", "/api/v1/autoheal", write=True)
def _api_ah_set(app, req):
    try:
        app.set_autoheal_mode(req.b("mode", req.q("mode", "")))
    except ValueError as e:
        return err(400, str(e))
    return Resp(200, {"ok": True, "mode": app.cfg.autoheal["mode"]})


@route("POST", "/api/v1/poll", write=True)
def _api_poll(app, req):
    app.poll_now()
    return Resp(200, {"ok": True})


@route("POST", "/api/v1/config/reload", write=True)
def _api_reload(app, req):
    try:
        app.reload()
    except Exception as e:  # noqa: BLE001
        return err(400, f"reload failed: {e}")
    return Resp(200, {"ok": True, "rigs": len(app.cfg.rigs)})


@route("POST", r"/api/v1/custom/(?P<name>[A-Za-z0-9_-]+)", write=True)
def _api_custom(app, req):
    ok, out = app.run_custom(req.params["name"])
    return Resp(200 if ok else 500, {"ok": ok, "output": out})


@route("GET", "/api/v1/export", write=True)
def _api_export(app, req):
    return Resp(200, app.store.export_json())


# ---------------------------------------------------------------- legacy hash_manager API
LEGACY_VERBS = {"rigstart": "start", "rigstop": "stop", "rigres": "power_cycle", "softres": "soft_reboot"}


def _rigs_from(req) -> list[str]:
    rigs = list(req.qlist("rig"))
    for v in req.qlist("rigs"):
        rigs += [x for x in v.split(",") if x]
    body_rigs = req.b("rigs")
    if isinstance(body_rigs, list):
        rigs += [str(x) for x in body_rigs]
    elif isinstance(body_rigs, str):
        rigs += [x for x in body_rigs.replace(",", " ").split() if x]
    return [r.strip() for r in rigs if r.strip()]


def _legacy_resp(ok: bool, stdout: str, argv: list[str], stderr: str = "") -> Resp:
    return Resp(200 if ok else 400, {"ok": ok, "code": 0 if ok else 1, "stdout": stdout,
                                     "stderr": stderr, "argv": argv})


def _legacy_action(app, req, verb: str):
    rigs = _rigs_from(req)
    argv = ["main.sh", verb, *rigs]
    if not rigs:
        return _legacy_resp(False, "", argv, "no rigs given (use ?rig=NAME or ?rig=all)")
    try:
        names = app.expand_rigs(rigs)
    except ValueError as e:
        return _legacy_resp(False, "", argv, str(e))
    lines, ok = [], True
    for n in names:
        r = app.actions.run(n, LEGACY_VERBS[verb], source="api", level="manual")
        ok &= r.ok
        lines.append(f"{n}: {LEGACY_VERBS[verb]} {r.detail}")
    return _legacy_resp(ok, "\n".join(lines) + "\n", argv)


for _verb in LEGACY_VERBS:
    route("GET,POST", f"/{_verb}", write=True)(lambda app, req, v=_verb: _legacy_action(app, req, v))
    route("POST", f"/action/{_verb}", write=True)(lambda app, req, v=_verb: _legacy_action(app, req, v))


@route("GET", "/health")
def _legacy_health(app, req):
    return Resp(200, {"ok": True, "service": "mimonade2"})


@route("GET,POST", "/schedule/create", write=True)
def _legacy_sched_create(app, req):
    action = req.q("action") or req.b("action", "")
    at = req.q("time") or req.b("time", "")
    rigs = _rigs_from(req) or ["all"]
    argv = ["main.sh", "schedule", action, at, *rigs]
    try:
        s = app.scheduler.create(action, rigs, at, once=True)
    except ValueError as e:
        return _legacy_resp(False, "", argv, str(e))
    return _legacy_resp(True, f"job {s['id']} at {time.ctime(s['next_run']) if s['next_run'] else '?'}\n", argv)


@route("GET", "/schedule/list")
def _legacy_sched_list(app, req):
    lines = [f"{s['id']}\t{time.ctime(s['next_run']) if s['next_run'] else '-'}\t{s['action']}\t{' '.join(s['rigs'])}"
             for s in app.scheduler.list() if s["enabled"]]
    return _legacy_resp(True, "\n".join(lines) + ("\n" if lines else ""), ["main.sh", "schedule", "list"])


@route("GET,POST", "/schedule/rm", write=True)
def _legacy_sched_rm(app, req):
    jid = req.q("job_id") or req.b("job_id")
    argv = ["main.sh", "schedule", "rm", str(jid)]
    if not jid:
        return _legacy_resp(False, "", argv, "job_id required")
    try:
        n = app.scheduler.remove(jid)
    except ValueError:
        return _legacy_resp(False, "", argv, "invalid job_id")
    return _legacy_resp(n > 0, f"removed {n}\n", argv)


@route("GET,POST", "/passthrough", write=True)
def _legacy_passthrough(app, req):
    return err(410, "/passthrough was removed for security; use the explicit endpoints (/api/v1/...)")


# ---------------------------------------------------------------- server
def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "mimonade2"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # noqa: N802
            log.debug("http %s - " + fmt, self.client_address[0], *args)

        def _send(self, resp: Resp):
            data = resp.data
            if resp.ctype == "application/json":
                body = json.dumps(data, default=str).encode()
            else:
                body = (data or "").encode() if isinstance(data, str) else (data or b"")
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            cors = app.cfg.server.get("cors_origins", "")
            if cors:
                self.send_header("Access-Control-Allow-Origin", cors)
                self.send_header("Access-Control-Allow-Headers", "Authorization, X-API-Token, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            for k, v in resp.headers.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _authorized(self, query) -> bool:
            token = app.cfg.server.get("api_token") or ""
            if not token:
                return True
            given = self.headers.get("X-API-Token") or ""
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                given = auth[7:].strip()
            given = given or (query.get("token") or [""])[0]
            return hmac.compare_digest(given.encode(), token.encode())

        def _dispatch(self, method: str):
            parts = urllib.parse.urlsplit(self.path)
            path = parts.path.rstrip("/") or "/"
            query = urllib.parse.parse_qs(parts.query, keep_blank_values=False)
            body = None
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                raw = self.rfile.read(min(length, 1_000_000))
                try:
                    body = json.loads(raw) if raw.strip() else None
                except ValueError:
                    body = None     # e.g. Grafana webhook bodies: ignored like the old API did
            legacy = app.cfg.server.get("legacy_api", True)
            path_matched = False
            for m, rx, fn, write in ROUTES:
                mt = rx.match(path)
                if not mt:
                    continue
                path_matched = True
                if m != method:
                    continue
                if not legacy and not path.startswith(("/api/", "/metrics", "/status", "/healthz", "/test", "/favicon")) \
                        and path != "/":
                    return self._send(err(404, "legacy API disabled"))
                needs_auth = write or app.cfg.server.get("read_requires_token", False) and path.startswith("/api/")
                if needs_auth and not self._authorized(query):
                    return self._send(err(401, "missing or invalid API token"))
                try:
                    resp = fn(app, Request(method, path, query, body, mt.groupdict(), self.headers))
                except Exception as e:  # noqa: BLE001
                    log.exception("handler %s failed", path)
                    resp = err(500, f"internal error: {type(e).__name__}")
                return self._send(resp)
            if path_matched:
                return self._send(err(405, "method not allowed"))
            return self._send(err(404, "not found"))

        def do_GET(self):  # noqa: N802
            self._dispatch("GET")

        def do_HEAD(self):  # noqa: N802
            self._dispatch("GET")

        def do_POST(self):  # noqa: N802
            self._dispatch("POST")

        def do_DELETE(self):  # noqa: N802
            self._dispatch("DELETE")

        def do_OPTIONS(self):  # noqa: N802
            self._send(Resp(204, ""))

    return Handler


def serve(app) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((app.cfg.server["listen"], int(app.cfg.server["port"])), make_handler(app))
    srv.daemon_threads = True
    return srv
