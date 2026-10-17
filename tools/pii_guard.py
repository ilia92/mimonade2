#!/usr/bin/env python3
"""Block commits that contain secrets or installation-specific / personal data.

Generic checks (always): JWTs, bot tokens, API keys, private keys, long wallet-like
strings, LAN IPs outside the documentation range 10.0.0.x, e-mail addresses.

Local deny-list (optional, never committed): `.pii-denylist`, one literal per line
(rig names, hostnames, farm IDs, names, domains...). Generate it from a real config:
    python3 tools/pii_guard.py --init-from /etc/mimonade2/config.yaml

Usage:
    python3 tools/pii_guard.py            # scan staged changes (pre-commit hook)
    python3 tools/pii_guard.py --all      # scan every tracked file
    python3 tools/pii_guard.py --history  # scan all commits reachable from HEAD
"""

import argparse
import os
import re
import subprocess
import sys

ROOT = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip() or "."
DENYLIST = os.path.join(ROOT, ".pii-denylist")
SELF = "tools/pii_guard.py"

PATTERNS = [
    ("JWT", re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}")),
    ("Telegram bot token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("Anthropic/OpenAI key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("private IP", re.compile(r"\b(?:192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")),
    ("private IP", re.compile(r"\b10\.(?!0\.0\.)\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
    ("e-mail", re.compile(r"\b[A-Za-z0-9._%+-]+@(?!example\.(?:com|org)|anthropic\.com|users\.noreply\.github\.com)"
                          r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("wallet-like string", re.compile(r"\b(?:[a-z]{2,4}1[02-9ac-hj-np-z]{38,}|[13][a-km-zA-HJ-NP-Z1-9]{25,34}|"
                                      r"0x[a-fA-F0-9]{40}|[a-zA-Z0-9]{45,60})\b")),
    ("telegram chat id", re.compile(r"-100\d{10}(?<!-1000000000000)\b|(?<![\w-])-\d{9}\b")),
]
ALLOW_LINE = "pii-guard: allow"


def load_denylist() -> list[str]:
    if not os.path.exists(DENYLIST):
        return []
    with open(DENYLIST, encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]


def scan_text(name: str, text: str, deny: list[str]) -> list[str]:
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        if ALLOW_LINE in line:
            continue
        for label, rx in PATTERNS:
            m = rx.search(line)
            if m:
                hits.append(f"{name}:{i}: {label}: {m.group(0)[:12]}…")
        low = line.lower()
        for word in deny:
            w = word.lower()
            if re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", low):
                hits.append(f"{name}:{i}: deny-listed term ({word[:3]}…)")
    return hits


def git(*args) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          cwd=ROOT).stdout


def staged_files() -> list[str]:
    return [f for f in git("diff", "--cached", "--name-only", "--diff-filter=ACM").splitlines() if f]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--all", action="store_true")
    p.add_argument("--history", action="store_true")
    p.add_argument("--init-from", metavar="CONFIG")
    a = p.parse_args()

    if a.init_from:
        sys.path.insert(0, ROOT)
        from mimonade2 import config
        cfg = config.Config(__import__("yaml").safe_load(open(a.init_from)) if a.init_from.endswith(("yml", "yaml"))
                            else __import__("json").load(open(a.init_from)))
        terms = set()
        for r in cfg.rigs:
            terms.update(x for x in (r.name, r.ip, r.tasmota_ip, str(r.hive_farm_id or ""),
                                     str(r.hive_worker_id or "")) if x and len(x) >= 3)
        terms.update(str(c) for c in cfg.telegram.get("chat_ids") or [])
        with open(DENYLIST, "a", encoding="utf-8") as f:
            f.write("# generated - add personal names, hostnames, domains, wallets by hand\n")
            for t in sorted(terms):
                f.write(t + "\n")
        print(f"added {len(terms)} terms to {DENYLIST}")
        return 0

    deny = load_denylist()
    hits = []
    if a.history:
        for rev in git("rev-list", "HEAD").split():
            for f in git("ls-tree", "-r", "--name-only", rev).splitlines():
                if f == SELF:
                    continue
                content = git("show", f"{rev}:{f}")
                if "\0" not in content:    # skip binary files (images)
                    hits += scan_text(f"{rev[:8]}:{f}", content, deny)
    else:
        files = git("ls-files").splitlines() if a.all else staged_files()
        for f in files:
            if f == SELF or not os.path.isfile(os.path.join(ROOT, f)):
                continue
            content = git("show", f":{f}") if not a.all else open(os.path.join(ROOT, f), encoding="utf-8",
                                                                   errors="replace").read()
            if "\0" not in content:        # skip binary files (images)
                hits += scan_text(f, content, deny)
    if hits:
        print("pii-guard: possible secrets / personal data found:", file=sys.stderr)
        for h in sorted(set(hits)):
            print("  " + h, file=sys.stderr)
        print(f"Fix them, or mark a false positive with a '{ALLOW_LINE}' comment on that line.", file=sys.stderr)
        return 1
    print(f"pii-guard: clean ({'history' if a.history else 'all files' if a.all else 'staged files'}, "
          f"{len(deny)} deny-list terms)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
