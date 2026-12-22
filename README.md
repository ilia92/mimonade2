<p align="center">
  <img src="mimonade2/web/favicon.svg" width="112" height="112" alt="mimonade2 logo">
</p>

<h1 align="center">mimonade2</h1>

Mining rig **monitor, manager and auto-healer** for small GPU farms (HiveOS rigs + Tasmota smart plugs).
It consolidates two older tools, *mimonade* (Prometheus exporter) and *hash_manager* (Telegram bot, REST API,
restarts and schedules), into one service, and adds escalation-based auto-recovery.

* **Zero dependencies.** Pure Python standard library (3.10+). No pip, no venv, no database server.
  State lives in one local file (Python's built-in `sqlite3`). PyYAML is used for the config if present,
  otherwise use a JSON config.
* **Local first.** Hashrate comes from the miner APIs on the LAN, power from the plugs, and restarts go
  over SSH or the plug. HiveOS is optional (see [Hive outages](#what-happens-when-hiveos-is-down)).
* **One web server.** It serves `/metrics`, the REST API, a status page and the old API paths.

## Features

| Area | What you get |
|---|---|
| Monitoring | Miner APIs: SRBMiner, WildRig-Multi, lolMiner, TeamRedMiner, Rigel, BzMiner (auto-detected). Per-GPU hashrate, temperature, fan and power; shares; pool. Plug power, voltage, current and energy. Ping. Optional HiveOS fallback. |
| Health | Conditions: `ok`, `degraded`, `miner_down`, `hung`, `no_power`, `relay_off`, `off_intended`, `booting`, `unknown`. Debounced, with power-aware diagnosis. |
| Auto-heal (L1) | A per-condition ladder, least invasive first: miner restart, then **hard power cycle**, then soft reboot as fallback. Each step has a per-rig daily budget (default 3 miner restarts / **1 soft / 3 hard**), recovery windows, cooldowns and `off`/`dry_run`/`on` modes. The budget resets at local midnight, or on demand per rig (🔋 Refill on the status page, `/refill` in Telegram). |
| AI (L2) | Optional LLM agent (Anthropic API or any OpenAI-compatible endpoint). It investigates with tools and can act, using the **same guards and budget** as L1. |
| You (L3) | Telegram escalation with buttons: power cycle, soft reboot, mute, ack, maintenance. Repeated until acknowledged (configurable). |
| Safety | No restarts during fleet-wide events (network, power or pool outage). Protected rigs. **Maintenance mode** per rig (monitored and alerted, but never restarted, power-cycled or scheduled automatically; optional auto-end after N minutes). Intent tracking (a stopped rig is never "healed"). Rigs not running at first start are treated as *stopped on purpose*. "Plug unreachable" guard on stop. |
| Control | REST API, Telegram bot (allow-listed chats only), CLI, status page. Schedules with `HH:MM`/`sunrise±N`/`sunset±N`, once or on weekdays. |
| Economics | Coin, pool and wallet discovered from the miners (wallet from the Hive flight sheet when the miner API has none, e.g. WildRig). Pool earnings (HeroMiners payouts, pearlhash.xyz hourly epochs); for pools without an API, an estimate from network hashrate and block reward (WhatToMine). CoinGecko prices, electricity cost from plug power, profit, uptime and efficiency per rig. |
| Grafana | Three new dashboards (fleet, rig detail, economics — incl. payouts-per-day bar charts) plus the legacy metric names for existing dashboards. |
| Ops | systemd `Type=notify` with watchdog, SIGHUP reload, daily Telegram digest, JSON export of all state. |

## Status page

`http://<host>:<port>/status` shows fleet health, hashrate, power and profit, one card per rig (hashrate vs
target, per-GPU temperatures, plug state, remaining restart budget, open incidents) with the actions next to
it, plus economics, schedules and recent events. Problems sort first, filters and search narrow the list,
and it has light and dark themes and works on a phone. It refreshes every 15 s.

![Status page](docs/status-page.png)

**⚙ Settings** (header button) edits almost every tunable at runtime: auto-heal thresholds and timings,
budgets, ladders (add / remove / reorder steps), outage safety, polling, history, alerts, economics, AI
and location. Each value shows the config-file value next to it. Saved changes are stored as overrides in
the state DB, apply on the next poll without a restart, survive restarts and `reload`, and "reset to config
file" drops them again. Secrets, the listen address, the rigs and the SSH commands stay in the config file.
Saving needs the API token, like every other write.

## Escalation: how a problem is handled

```
problem seen ──► debounce (N polls and T minutes) ──► mass event / pool outage? ──► pause, page owner (L3)
                                              │
                                              ▼
               L1 ladder for the condition (skips steps with no channel or no budget left)
                 miner_down: miner_restart ─► power_cycle ─► soft_reboot
                 hung / degraded(≥30% for 10 min): power_cycle ─► soft_reboot
                 degraded(5–30% for 5 min, host reachable): soft_reboot ─► power_cycle
                 no_power: power_cycle (once)   relay_off: power_on (never paused)
               power steps are staggered fleet-wide (wake_stagger_s) to spare the breaker
               wait for the recovery window after each step
                                              │ still broken
                                              ▼
               L2 AI (if configured): investigate, maybe one guarded action
                                              │ still broken
                                              ▼
               L3 Telegram: diagnosis + what was tried + buttons
```

Small degradations (5–30 % below target), e.g. one GPU dropped out: if one lasts `degraded_minor_after_s`
and the host still answers, the `degraded_minor` ladder tries a soft reboot, then a power
cycle (graceful shutdown first) - each step only if the previous one did not help, within the daily budgets.
That wait applies before the first step only; then `wait_after` paces the steps.
Typical timeline: soft reboot ~5 min after the dip, power cycle ~10 min after the reboot, alert ~15 min later.
Tune with `min_problem_s`, `degraded_minor_after_s`, `wait_after` and `boot_grace_s`. If nothing helps you get one L3 alert (no AI round).
Unreachable hosts and `degraded_minor: []` only notify.

Per rig, `autoheal_actions: [soft_reboot]` limits what auto-heal and the AI may do on that rig: ladder steps
that are not listed are skipped. For example, a `hung` rig whose ladder has only `power_cycle` goes straight to
the Telegram alert. Manual commands are not limited. Rigs that do not run HiveOS can override the SSH commands
per rig (`ssh.commands.soft_reboot: sudo -n /usr/bin/systemctl reboot`). See `config.example.yaml`.

## What happens when HiveOS is down?

Nothing important. mimonade2 reads hashrate from the miners on the LAN and power from the plugs, and it
restarts rigs over SSH or the plug. A Hive outage shows up as `mimonade2_hive_up 0` plus one notice.
It **never** marks rigs down. You only lose the Hive hashrate fallback and the Hive command channel.
The old exporter reported every rig as down when Hive was unreachable.

## Install

```bash
git clone <repo-url> && cd mimonade2
sudo ./deploy/install.sh                  # runs as system user "mimonade2"
# or, to use an existing user's SSH keys for rig access:
sudo ./deploy/install.sh --user someuser
sudoedit /etc/mimonade2/config.yaml       # see config.example.yaml
sudoedit /etc/mimonade2/mimonade2.env     # secrets: MIMONADE2_HIVE_TOKEN=..., MIMONADE2_TELEGRAM_TOKEN=...
sudo systemctl enable --now mimonade2
```

Try it without installing:

```bash
python3 -m mimonade2 --config ./config.yaml check-config
python3 -m mimonade2 --config ./config.yaml serve
```

### Migrating from mimonade + hash_manager

```bash
python3 -m mimonade2 import-legacy --mimonade-dir /path/to/mimonade \
    --hash-manager-dir /path/to/hash_manager2 --out config.yaml --env-out mimonade2.env
```

This merges both `workers.txt` files and both `.conf` files. Secrets go to the env file (mode 600), and
`--exclude` becomes `autoheal: false`. Targets default to `auto`, a median learned over 1 day (`storage.target_learn_days`). Use
`--keep-targets` to convert the old MH values instead.

Suggested cut-over:
1. Run mimonade2 on another port (e.g. 9095) with `autoheal.mode: dry_run` and `telegram.enabled: false`.
   Compare its `/metrics` with the old exporter.
2. Stop the old exporter and switch mimonade2 to port 9091. Prometheus and the old dashboards keep working
   through the legacy metrics.
3. Stop the old bot and API. Enable `telegram` in mimonade2 (same bot token; only one process can poll it).
   Point the Grafana JSON datasource used by the start/stop buttons at port 9091. The old paths
   (`/rigstart?rig=X`, …) work unchanged; send the token as `X-API-Token`.
4. Review the dry-run decisions in Telegram and `/status` for a few days, then set `autoheal.mode: on`
   (Telegram `/autoheal on`).

## API

Write calls need the token (`Authorization: Bearer …` or `X-API-Token: …`). Reads are open unless
`read_requires_token` is set.

| Method | Path | Purpose |
|---|---|---|
| GET | `/metrics` | Prometheus |
| GET | `/status` | status page |
| GET | `/healthz` | service health (503 if polling stalls) |
| GET | `/api/v1/status` | everything: fleet, rigs, incidents, economics |
| GET | `/api/v1/rigs[/NAME][/history?hours=24]` | rig state / samples |
| POST | `/api/v1/rigs/{NAME\|all}/actions/{start\|stop\|power_cycle\|soft_reboot\|miner_restart\|power_on\|power_off\|shutdown\|reset_energy}` | actions |
| POST/DELETE | `/api/v1/rigs/NAME/mute` (`{"minutes":240}`) | mute alerts + auto-heal |
| POST/DELETE | `/api/v1/rigs/{NAME\|all}/maintenance` (`{"minutes":120,"reason":"GPU swap"}`, minutes optional) | maintenance mode: monitor only, no automatic actions |
| POST | `/api/v1/rigs/{NAME\|all}/budget/reset` | refill today's auto-heal budget (earlier actions stop counting; history is kept) |
| POST | `/api/v1/rigs/NAME/ack` | acknowledge an escalation |
| GET/POST | `/api/v1/autoheal` (`{"mode":"on"}`) | mode |
| GET/POST/DELETE | `/api/v1/settings` (`{"values":{"autoheal.min_problem_s":180,"autoheal.ladders.degraded_minor":["soft_reboot","power_cycle"]}}`, `null` = back to the config file; DELETE resets all) | runtime settings |
| GET/POST/DELETE | `/api/v1/schedules[/ID\|all]` (`{"action":"stop","at":"sunset-15","rigs":["all"],"days":"mon,tue","once":false}`) | schedules |
| GET | `/api/v1/events`, `/api/v1/actions`, `/api/v1/incidents`, `/api/v1/budget`, `/api/v1/economics` | history |
| GET | `/api/v1/payouts?days=30&group=day\|none&tz_offset=0` | pool payouts recorded by mimonade2 (pools only report recent history, so they are kept in state.db): per day (calendar day at `tz_offset` hours from UTC) or one entry per payout; fiat at the current coin price |
| POST | `/api/v1/poll`, `/api/v1/config/reload`, `/api/v1/custom/NAME` | maintenance |

Legacy paths with the same response shape (`{ok,code,stdout,stderr,argv}`):
`/rigstart /rigstop /rigres /softres` (GET/POST, `?rig=a&rig=b`, `?rigs=a,b` or `{"rigs":[…]}`),
`/action/<verb>`, `/schedule/create|list|rm`, `/health`, `/test`.
`/passthrough` was removed because it allowed arbitrary commands.

## Telegram

`/status /pinger /full /cache /recheck /rigstart /rigstop /rigres /softres /minerres /setzero /schedule
/mute /unmute /maint /unmaint /ack /autoheal /budget /refill /power /profit /events /custom /help`. Commands from chats not in
`telegram.chat_ids` are ignored. Actions on several rigs ask for confirmation.

## CLI

```bash
python3 -m mimonade2 status | pinger [rigs] | full [rigs] | recheck | cache | budget | refill rigs | events
python3 -m mimonade2 rigstart|rigstop|rigres|softres|minerres|setzero RIG… (or all)
python3 -m mimonade2 autoheal [off|dry_run|on]
python3 -m mimonade2 maint RIG… [--minutes 120] [--reason "GPU swap"]  ·  unmaint RIG…
python3 -m mimonade2 schedule stop sunset-10 all --days mon,tue,wed --repeat
```

## Metrics

New metrics use the `mimonade2_` prefix: per rig `rig_hashrate_hs`, `rig_target_hashrate_hs`,
`rig_condition{condition}`, `rig_condition_code`, `rig_power_watts`, `rig_voltage_volts`,
`rig_current_amps`, `rig_energy_kwh_total`, `rig_relay_on`, `rig_maintenance`, `restart_budget_remaining`,
`rig_profit_per_day`, `rig_uptime_ratio`; per GPU `gpu_temp_celsius`, `gpu_hashrate_hs`, `gpu_power_watts`;
`actions_total`, `coin_price`, `pool_*` and `hive_up`. With `legacy_metrics: true`, the old
`<rig>{rigs="hash"}`, `sonoff_<rig>{sonoffs=…}` and `issue_<rig>{issues="is_issue"}` series are exported too.

Dashboards live in `grafana/`. Import them and pick your Prometheus datasource. The payout charts on the
economics dashboard read `GET /api/v1/payouts` through the Infinity datasource
(`yesoreyeram-infinity-datasource`): pick it, and set `mimonade2 URL` to the address Grafana's server
reaches mimonade2 on (e.g. `http://<docker-bridge-ip>:9091` from a Docker container) and the day offset to UTC
(e.g. `2` for EET). To change them, edit
`tools/gen_dashboards.py` and regenerate.

## Notes on hard restarts

A power cycle only brings a rig back if its BIOS is set to **power on after AC loss**. Check that on
every rig. Also set Tasmota `PowerOnState 3` (relay back to its last state after a mains outage), so
running rigs come back on and stopped ones stay off. If a plug still comes back OFF, mimonade2 reports
`relay_off` and switches it on. That works even during a fleet-wide pause, because a plug that answers
means the mains is back.

**Power outages.** When `power_outage_min_plugs` plugs report a fresh boot with restart reason
"Power On", mimonade2 sends one ⚡ notice and starts a recovery window (`outage_recovery_s`). During that
window there is no fleet-wide pause: every rig that should run is woken (relay on, then the normal
ladder), one power action every `wake_stagger_s`. Each rig gets its boot grace counted from when its
plug came back.

**Fleet-wide pause.** A mass event pauses auto-heal only when no monitored rig is hashing. If even one
rig still hashes, power, network and pool are evidently fine, so the others are healed as usual
(`mass_event_unless_hashing: false` restores the old behaviour). A whole phase without power still
pauses.

## Development

```bash
python3 -m unittest discover -s tests -t .     # 51 tests, fake plugs/miners/LLM; no network
python3 tools/gen_dashboards.py
git config core.hooksPath .githooks            # pre-commit secret/PII guard
python3 tools/pii_guard.py --init-from /etc/mimonade2/config.yaml   # local deny-list (git-ignored)
```

Never commit real configuration: rig names, IPs, wallets, tokens and chat IDs belong only in
`/etc/mimonade2/`.

## License

MIT
