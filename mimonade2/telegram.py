"""Telegram bot: alerts out, commands + inline buttons in. Only allow-listed chats are served."""

from __future__ import annotations

import html
import threading
import time

from .util import HttpError, fmt_duration, http_json, log

HELP = """<b>mimonade2</b> commands  (rigs: names separated by space, or <code>all</code>)
/status – fleet overview
/pinger [rigs] – short state table
/full [rigs] – detailed state (GPUs, power)
/cache – open incidents
/recheck – poll now and show problems
/rigstart rigs – power on (+ mark wanted ON)
/rigstop rigs – soft shutdown + power off (+ mark wanted OFF)
/rigres rigs – hard restart (shutdown, power cycle)
/softres rigs – soft reboot
/minerres rigs – restart miner only
/setzero rigs – reset plug energy counters
/schedule start|stop TIME rigs [daily|mon,tue..] – TIME: HH:MM, sunrise±min, sunset±min
/schedule list · /schedule rm ID|all
/mute rig [minutes] · /unmute rig · /ack rig
/maint rigs [minutes] · /unmaint rigs – maintenance: monitor only, never auto-restart
/hide rigs · /unhide rigs – park/restore machines (hidden from view + alerts)
/autoheal [off|dry_run|on]
/budget – remaining auto-restarts today
/refill rigs – refill the daily auto-restart budget
/power – power per rig and phase
/profit – revenue / cost / profit
/events – recent events
/custom NAME – run an allow-listed script
/test – bot check"""


def esc(s) -> str:
    return html.escape(str(s), quote=False)


class TelegramBot:
    def __init__(self, app):
        self.app = app
        self._offset = 0
        self._stop = threading.Event()

    @property
    def cfg(self) -> dict:
        return self.app.cfg.telegram

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled") and self.cfg.get("token") and self.cfg.get("chat_ids"))

    def _api(self, method: str, body: dict | None = None, timeout: float = 15.0):
        url = f"https://api.telegram.org/bot{self.cfg['token']}/{method}"
        return http_json(url, method="POST", body=body or {}, timeout=timeout)

    # ---- sending ---------------------------------------------------------
    def send(self, text: str, buttons=None, chat_id=None) -> bool:
        if not self.enabled:
            return False
        chat = chat_id or self.cfg["chat_ids"][0]
        markup = None
        if buttons and self.cfg.get("receive", True):
            markup = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        ok = True
        for i in range(0, len(text), 3900):
            body = {"chat_id": chat, "text": text[i:i + 3900], "parse_mode": "HTML",
                    "disable_web_page_preview": True}
            if markup and i + 3900 >= len(text):
                body["reply_markup"] = markup
            try:
                self._api("sendMessage", body)
            except HttpError as e:
                log.warning("telegram send failed: %s", str(e).replace(self.cfg["token"], "***"))
                ok = False
        return ok

    # ---- receiving -------------------------------------------------------
    def run_forever(self):
        log.info("telegram bot polling")
        while not self._stop.is_set():
            try:
                res = self._api("getUpdates", {"offset": self._offset, "timeout": 50,
                                               "allowed_updates": ["message", "callback_query"]}, timeout=60)
            except HttpError as e:
                log.warning("telegram poll: %s", str(e).replace(self.cfg["token"], "***"))
                self._stop.wait(10)
                continue
            for upd in (res or {}).get("result") or []:
                self._offset = max(self._offset, upd["update_id"] + 1)
                try:
                    self._handle(upd)
                except Exception:  # noqa: BLE001
                    log.exception("telegram update failed")

    def stop(self):
        self._stop.set()

    def _allowed(self, chat_id) -> bool:
        return str(chat_id) in {str(c) for c in self.cfg["chat_ids"]}

    def _handle(self, upd: dict):
        if "callback_query" in upd:
            cq = upd["callback_query"]
            chat = (cq.get("message") or {}).get("chat", {}).get("id")
            if not self._allowed(chat):
                return
            reply = self.on_callback(cq.get("data", ""), user=(cq.get("from") or {}).get("username", ""))
            try:
                self._api("answerCallbackQuery", {"callback_query_id": cq["id"], "text": reply[:190]})
            except HttpError:
                pass
            self.send(reply, chat_id=chat)
            return
        msg = upd.get("message") or {}
        chat = (msg.get("chat") or {}).get("id")
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        if not self._allowed(chat):
            log.warning("telegram: ignored command from non-allow-listed chat")
            return
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        reply, buttons = self.on_command(cmd, parts[1:])
        if reply:
            self.send(reply, buttons=buttons, chat_id=chat)

    # ---- logic (also unit-testable without Telegram) ---------------------
    def on_callback(self, data: str, user: str = "") -> str:
        app = self.app
        kind, _, rest = data.partition(":")
        if kind == "act":
            action, _, rig = rest.partition(":")
            res = app.actions.run(rig, action, source="telegram", level="L3")
            return f"{action} on {rig}: {res.detail}"
        if kind == "mute":
            rig, _, secs = rest.partition(":")
            app.engine.mute(rig, float(secs or 14400))
            return f"{rig} muted for {fmt_duration(float(secs or 14400))}"
        if kind == "maint":
            self.app.actions.set_maintenance(rest, True, by="telegram")
            return f"🛠 {rest} in maintenance – monitored only, /unmaint {rest} to resume auto-heal"
        if kind == "ack":
            return f"{rest} acknowledged" if app.engine.ack(rest) else f"no open incident on {rest}"
        if kind == "confirm":
            action, _, rigs = rest.partition(":")
            return self._do_actions(action, rigs.split(","), confirmed=True)[0]
        return "unknown button"

    def _do_actions(self, action: str, rigs: list[str], confirmed: bool = False):
        app = self.app
        try:
            names = app.expand_rigs(rigs)
        except ValueError as e:
            return str(e), None
        if not names:
            return "give rig names or 'all'", None
        if not confirmed and len(names) > 1 and action in ("stop", "power_cycle", "power_off", "soft_reboot"):
            return (f"⚠️ {action} on {len(names)} rigs ({', '.join(names)})?",
                    [[("Yes, do it", f"confirm:{action}:{','.join(names)}"[:64])]])
        lines = []
        for n in names:
            r = app.actions.run(n, action, source="telegram", level="manual")
            lines.append(f"{'▶️' if r.ok else '⛔'} {n}: {action} – {esc(r.detail)}")
            time.sleep(0.3)
        return "\n".join(lines), None

    def on_command(self, cmd: str, args: list[str]):
        app = self.app
        verb = {"/rigstart": "start", "/rigstop": "stop", "/rigres": "power_cycle",
                "/softres": "soft_reboot", "/minerres": "miner_restart", "/setzero": "reset_energy"}
        if cmd in ("/help", "/start"):
            return HELP, None
        if cmd == "/test":
            return "Test PASS! 🍋", None
        if cmd in verb:
            return self._do_actions(verb[cmd], args)
        if cmd == "/status":
            return app.text_status(), None
        if cmd in ("/pinger", "/full"):
            return app.text_rigs(args or ["all"], full=cmd == "/full"), None
        if cmd == "/cache":
            incs = app.engine.summary()
            if not incs:
                return "No open incidents. ✅", None
            return "\n".join(f"<b>{esc(i['rig'])}</b> {i['cond']} {i['level']} open "
                             f"{fmt_duration(time.time() - i['opened'])} tried: {', '.join(i['steps']) or '-'}"
                             for i in incs), None
        if cmd == "/recheck":
            app.poll_now()
            return app.text_rigs(["all"], problems_only=True) or "All rigs OK ✅", None
        if cmd == "/schedule":
            return self._schedule(args), None
        if cmd == "/mute" and args:
            mins = float(args[1]) if len(args) > 1 else 240
            for r in app.expand_rigs([args[0]]):
                app.engine.mute(r, mins * 60)
            return f"muted {args[0]} for {fmt_duration(mins * 60)}", None
        if cmd == "/unmute" and args:
            for r in app.expand_rigs([args[0]]):
                app.engine.unmute(r)
            return f"unmuted {args[0]}", None
        if cmd in ("/maint", "/maintenance") and args:
            mins = None
            if len(args) > 1 and args[-1].replace(".", "", 1).isdigit():
                mins, args = float(args[-1]), args[:-1]
            try:
                names = app.expand_rigs(args)
            except ValueError as e:
                return str(e), None
            for r in names:
                app.actions.set_maintenance(r, True, minutes=mins, by="telegram")
            until = f"for {fmt_duration(mins * 60)}" if mins else "until /unmaint"
            return (f"🛠 maintenance {until}: {', '.join(names)} – monitored only, no automatic "
                    f"restarts or schedules"), None
        if cmd in ("/unmaint", "/unmaintenance") and args:
            try:
                names = app.expand_rigs(args)
            except ValueError as e:
                return str(e), None
            done = [r for r in names if app.actions.set_maintenance(r, False, by="telegram")]
            return (f"maintenance off: {', '.join(done)} – auto-heal resumes after the boot grace"
                    if done else "none of those rigs were in maintenance"), None
        if cmd == "/ack" and args:
            return ("acknowledged" if app.engine.ack(args[0]) else "no open incident"), None
        if cmd in ("/hide", "/park") and args:
            done = [r for r in app.expand_rigs_any(args) if (app.set_hidden(r, True) or True)]
            return f"parked (hidden): {', '.join(done)}. /unhide to restore.", None
        if cmd in ("/unhide", "/unpark") and args:
            done = [r for r in app.expand_rigs_any(args) if (app.set_hidden(r, False) or True)]
            return f"un-parked (back under monitoring): {', '.join(done)}", None
        if cmd == "/autoheal":
            if args:
                try:
                    app.set_autoheal_mode(args[0])
                except ValueError as e:
                    return str(e), None
            return f"auto-heal mode: <b>{app.cfg.autoheal['mode']}</b>", None
        if cmd == "/budget":
            rows = []
            for r in app.active_rigs():
                b = {a: app.actions.budget_left(r.name, a) for a in ("miner_restart", "soft_reboot", "power_cycle")}
                rows.append(f"{esc(r.name)}: miner {b['miner_restart']} · soft {b['soft_reboot']} · hard {b['power_cycle']}"
                            + (" (protected)" if r.protected or not r.autoheal else ""))
            return "Auto-restart budget left today:\n" + "\n".join(rows) + "\n/refill rigs – refill", None
        if cmd in ("/refill", "/resetbudget") and args:
            try:
                names = app.expand_rigs(args)
            except ValueError as e:
                return str(e), None
            rows = []
            for n in names:
                b = app.actions.reset_budget(n, by="telegram")
                rows.append(f"{esc(n)}: miner {b['miner_restart']} · soft {b['soft_reboot']} · hard {b['power_cycle']}")
            return "🔋 budget refilled:\n" + "\n".join(rows), None
        if cmd == "/power":
            return app.text_power(), None
        if cmd == "/profit":
            return app.text_profit(), None
        if cmd == "/events":
            ev = app.store.events(limit=15)
            return "\n".join(f"{time.strftime('%d.%m %H:%M', time.localtime(e['ts']))} "
                             f"{esc(e['rig'] or '-')} {esc(e['message'])}" for e in ev) or "no events", None
        if cmd == "/custom" and args:
            ok, out = app.run_custom(args[0])
            return f"{'✅' if ok else '⛔'} {esc(out[-1500:])}", None
        return "Unknown command. /help", None

    def _schedule(self, args: list[str]) -> str:
        sch = self.app.scheduler
        if not args or args[0] == "list":
            items = sch.list()
            if not items:
                return "no schedules"
            return "\n".join(
                f"#{s['id']} {s['action']} {s['at']} {s['days']}{' once' if s['once'] else ''} "
                f"[{','.join(s['rigs'])}] next: "
                f"{time.strftime('%d.%m %H:%M', time.localtime(s['next_run'])) if s['next_run'] else '-'}"
                f"{'' if s['enabled'] else ' (done)'}" for s in items)
        if args[0] == "rm" and len(args) > 1:
            return f"removed {sch.remove(args[1])}"
        if args[0] in ("start", "stop") and len(args) >= 3:
            days, once, rigs = "daily", True, args[2:]
            if rigs and (rigs[-1] == "daily" or all(d[:3] in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
                                                    for d in rigs[-1].split(","))):
                days, once, rigs = rigs[-1], False, rigs[:-1]
            try:
                s = sch.create(args[0], rigs, args[1], days=days, once=once)
            except ValueError as e:
                return f"⛔ {esc(e)}"
            when = time.strftime('%d.%m %H:%M', time.localtime(s['next_run'])) if s['next_run'] else '?'
            return f"scheduled #{s['id']}: {s['action']} {','.join(s['rigs'])} at {s['at']} (next {when})"
        return "usage: /schedule start|stop TIME rigs [daily|mon,tue,..] · /schedule list · /schedule rm ID|all"

