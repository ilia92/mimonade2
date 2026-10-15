"""Run commands on rigs over SSH (uses the system ssh client and the service user's keys)."""

from __future__ import annotations

import subprocess


def run(user: str, host: str, port: int, command: str, options: list[str], timeout: float = 30.0
        ) -> tuple[bool, str]:
    argv = ["ssh", *options, "-p", str(port), f"{user}@{host}", command]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "ssh timeout"
    except OSError as e:
        return False, f"ssh failed: {e}"
    out = (r.stdout + r.stderr).strip()
    return r.returncode == 0, out[-2000:]
