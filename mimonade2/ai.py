"""L2: an LLM agent that investigates an incident L1 could not fix.

Providers: Anthropic Messages API (raw HTTPS, stdlib only) or any
OpenAI-compatible chat-completions endpoint (e.g. a local Ollama gateway).

Safety: the agent may act only on the incident's rig, only through
Actions.run(source="ai") - i.e. the same per-rig daily budget, protection flags,
dry-run mode and locks as L1 - and at most `max_actions_per_incident` times.
"""

from __future__ import annotations

import json
import time

from .config import Rig
from .util import HttpError, http_json, log

SYSTEM_PROMPT = """You are the L2 on-call engineer for a small GPU mining farm (HiveOS rigs, \
Tasmota smart plugs that can power-cycle each rig). Deterministic L1 automation already tried \
the standard fixes for this incident and it is still open. Investigate with the tools, decide, \
and either take ONE well-justified recovery action or escalate to the owner.

Guidelines:
- Unneeded restarts are costly. Prefer doing nothing over a restart that is unlikely to help.
- A rig drawing ~0 W with the relay ON usually means PSU/breaker trouble or the rig shut itself \
down; one power cycle may help, repeated ones will not.
- If several rigs fail at the same time, suspect network, power or pool problems, not the rig.
- If the same fix already failed this incident, do not repeat it.
- Actions are budget-limited per day; the tool reply tells you what is left.
- Finish with a short plain-text summary (2-4 sentences): what you found, what you did, what \
the owner should check. Call escalate_to_owner when a human must act."""

TOOLS = [
    {"name": "get_rig_state", "description": "Current state of the incident rig: condition, hashrate vs "
     "target, per-GPU stats, plug power/relay, reachability, incident history, recent actions/events, "
     "remaining daily budgets.", "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_fleet_overview", "description": "Condition and hashrate of all rigs (to spot fleet-wide issues).",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_history", "description": "Hashrate/power/condition samples for the incident rig.",
     "input_schema": {"type": "object", "properties": {"hours": {"type": "number", "description": "1-48"}},
                      "required": ["hours"], "additionalProperties": False}},
    {"name": "get_miner_log", "description": "Tail of the miner log over SSH (only if SSH is enabled for the rig).",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "recheck", "description": "Poll the rig again right now and return the fresh state.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "run_action", "description": "Run a recovery action on the incident rig. Guarded by the daily "
     "budget and safety checks; may be refused.", "input_schema": {
        "type": "object", "properties": {
            "action": {"type": "string", "enum": ["miner_restart", "soft_reboot", "power_cycle", "power_on"]},
            "reason": {"type": "string"}},
        "required": ["action", "reason"], "additionalProperties": False}},
    {"name": "escalate_to_owner", "description": "Page the owner via Telegram with your diagnosis.",
     "input_schema": {"type": "object", "properties": {"message": {"type": "string"}},
                      "required": ["message"], "additionalProperties": False}},
]


class AI:
    def __init__(self, app):
        self.app = app

    @property
    def cfg(self) -> dict:
        return self.app.cfg.ai

    @property
    def enabled(self) -> bool:
        p = self.cfg.get("provider", "none")
        if p == "anthropic":
            return bool(self.cfg.get("api_key"))
        if p == "openai_compatible":
            return bool(self.cfg.get("base_url"))
        return False

    # ---- tools -----------------------------------------------------------
    def _tool(self, rig: Rig, inc: dict, name: str, args: dict, ctx: dict) -> str:
        app = self.app
        if name == "get_rig_state":
            st = app.poller.states.get(rig.name)
            return json.dumps({
                "state": st.to_dict() if st else None,
                "incident": {k: inc.get(k) for k in ("cond", "history", "opened", "steps", "notes")},
                "desired_on": app.actions.desired_on(rig.name),
                "budget_left_today": {a: app.actions.budget_left(rig.name, a)
                                      for a in ("miner_restart", "soft_reboot", "power_cycle")},
                "channels": {a: app.actions.channel(rig, a) for a in ("miner_restart", "soft_reboot", "power_cycle")},
                "recent_actions": app.store.actions(limit=10, rig=rig.name),
                "recent_events": app.store.events(limit=10, rig=rig.name),
                "autoheal_mode": app.cfg.autoheal["mode"],
            }, default=str)[:12000]
        if name == "get_fleet_overview":
            return json.dumps([{"rig": s.name, "condition": s.condition, "detail": s.detail,
                                "hashrate": s.hashrate, "pool": s.pool, "phase": (app.cfg.rig(s.name) or rig).phase}
                               for s in app.poller.snapshot().values()])
        if name == "get_history":
            hours = max(1.0, min(48.0, float(args.get("hours", 6))))
            rows = app.store.samples(rig.name, time.time() - hours * 3600)
            return json.dumps(rows[-200:])
        if name == "get_miner_log":
            if not rig.ssh:
                return "SSH is not enabled for this rig; no log available."
            from .collectors import ssh
            ok, out = ssh.run(rig.ssh_user, rig.ip, rig.ssh_port, rig.ssh_commands.get("logs") or app.cfg.ssh["commands"]["logs"],
                              app.cfg.ssh["options"], timeout=30)
            return out[-6000:] if ok else f"failed: {out[-500:]}"
        if name == "recheck":
            st = app.poller.poll_rig(rig)
            with app.poller.lock:
                app.poller.states[rig.name] = st
            return json.dumps(st.to_dict(), default=str)[:8000]
        if name == "run_action":
            if ctx["actions"] >= int(self.cfg.get("max_actions_per_incident", 2)):
                return "refused: action limit for this incident reached; escalate instead."
            action = args.get("action", "")
            res = app.actions.run(rig.name, action, source="ai", level="L2", incident=inc["id"],
                                  background=False, reason=str(args.get("reason", ""))[:300])
            if res.ok:
                ctx["actions"] += 1
                ctx["acted"] = True
                inc["steps"].append(f"{action}(ai)")
            return json.dumps({"ok": res.ok, "mode": res.mode, "detail": res.detail,
                               "budget_left": app.actions.budget_left(rig.name, action)})
        if name == "escalate_to_owner":
            ctx["escalated"] = str(args.get("message", ""))[:1500]
            return "owner will be paged"
        return f"unknown tool {name}"

    # ---- providers -------------------------------------------------------
    def _anthropic(self, rig: Rig, inc: dict, ctx: dict) -> str:
        c = self.cfg
        base = (c.get("base_url") or "https://api.anthropic.com").rstrip("/")
        headers = {"x-api-key": c["api_key"], "anthropic-version": "2023-06-01"}
        body_extra = {}
        if c.get("fallbacks", True):
            headers["anthropic-beta"] = "server-side-fallback-2026-07-01"
            body_extra["fallbacks"] = "default"
        messages = [{"role": "user", "content": self._brief(rig, inc)}]
        final = ""
        for _ in range(int(c.get("max_turns", 8))):
            body = {"model": c.get("model") or "claude-opus-5-5", "max_tokens": 16000,
                    "system": SYSTEM_PROMPT, "tools": TOOLS, "messages": messages,
                    "thinking": {"type": "adaptive"},
                    "output_config": {"effort": c.get("effort", "medium")}, **body_extra}
            resp = http_json(f"{base}/v1/messages", method="POST", body=body, headers=headers,
                             timeout=float(c.get("timeout_s", 120)))
            content = resp.get("content") or []
            messages.append({"role": "assistant", "content": content})   # keep full blocks (append-only)
            texts = [b.get("text", "") for b in content if b.get("type") == "text"]
            if texts:
                final = "\n".join(t for t in texts if t).strip() or final
            stop = resp.get("stop_reason")
            if stop == "tool_use":
                results = []
                for b in content:
                    if b.get("type") == "tool_use":
                        try:
                            out = self._tool(rig, inc, b["name"], b.get("input") or {}, ctx)
                            results.append({"type": "tool_result", "tool_use_id": b["id"], "content": out})
                        except Exception as e:  # noqa: BLE001
                            results.append({"type": "tool_result", "tool_use_id": b["id"],
                                            "content": f"error: {e}", "is_error": True})
                messages.append({"role": "user", "content": results})
                continue
            if stop == "refusal":
                return final or "model declined to handle this incident"
            return final or f"(stopped: {stop})"
        return final or "turn limit reached"

    def _openai(self, rig: Rig, inc: dict, ctx: dict) -> str:
        c = self.cfg
        base = c["base_url"].rstrip("/")
        headers = {"Authorization": f"Bearer {c['api_key']}"} if c.get("api_key") else {}
        tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                   "parameters": t["input_schema"]}} for t in TOOLS]
        messages = [{"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": self._brief(rig, inc)}]
        final = ""
        for _ in range(int(c.get("max_turns", 8))):
            resp = http_json(f"{base}/v1/chat/completions", method="POST", headers=headers,
                             body={"model": c.get("model"), "messages": messages, "tools": tools},
                             timeout=float(c.get("timeout_s", 120)))
            msg = ((resp.get("choices") or [{}])[0]).get("message") or {}
            messages.append(msg)
            if msg.get("content"):
                final = msg["content"].strip()
            calls = msg.get("tool_calls") or []
            if not calls:
                return final or "(no answer)"
            for call in calls:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    out = self._tool(rig, inc, fn.get("name", ""), args, ctx)
                except Exception as e:  # noqa: BLE001
                    out = f"error: {e}"
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": out})
        return final or "turn limit reached"

    def _brief(self, rig: Rig, inc: dict) -> str:
        return (f"Incident {inc['id']} on rig '{rig.name}': condition {inc['cond']} "
                f"(history {inc['history']}), open since {time.ctime(inc['opened'])}. "
                f"L1 already tried: {inc['steps'] or 'nothing'}. Notes: {inc['notes'][-5:]}. "
                "Investigate and decide.")

    def handle_incident(self, rig: Rig, inc: dict) -> tuple[str, bool]:
        ctx = {"actions": 0, "acted": False, "escalated": ""}
        try:
            if self.cfg["provider"] == "anthropic":
                summary = self._anthropic(rig, inc, ctx)
            else:
                summary = self._openai(rig, inc, ctx)
        except HttpError as e:
            log.warning("AI provider error: %s", e)
            summary = f"AI unavailable ({e}); escalating."
            ctx["escalated"] = summary
        if ctx["escalated"]:
            self.app.escalate(rig.name, f"🤖➡️🆘 <b>{rig.name}</b>: {ctx['escalated']}", buttons=[
                [("⚡ Power cycle", f"act:power_cycle:{rig.name}"), ("🔁 Soft reboot", f"act:soft_reboot:{rig.name}")],
                [("🔕 Mute 4h", f"mute:{rig.name}:14400"), ("✔ Ack", f"ack:{rig.name}")]])
            inc["escalated"] = inc.get("escalated", 0) + 1
            inc["escalated_ts"] = time.time()
        return summary, ctx["acted"]
