#!/usr/bin/env python3
"""Apply a pending gateway change only when the goal loop is finished.

Why: bouncing the gateway mid-turn kills a working agent (Dev losing a
half-done debugging turn).  The goal judge logs one line per evaluation:

    hermes_cli.goals.manager: goal judge: verdict=<continue|wait|done|needs_user> reason=...

This watcher tails that log, and on a terminal verdict waits for the gateway
to report zero active agents (``active-work`` control verb), then either
hot-reloads plugins (no interruption at all) or restarts the gateway.

Usage:
  goal-gated-restart.py                       # wait for verdict=done, then reload-plugins
  goal-gated-restart.py --verdicts done,needs_user
  goal-gated-restart.py --mode restart        # full s6 restart instead of hot reload
  goal-gated-restart.py --dry-run --log FILE  # prove detection without acting
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import time

# The gateway home, NOT $HERMES_HOME: a profile shell exports its own profile
# home (e.g. /opt/data/profiles/shifu), whose control socket is not the one
# serving the chat agents.
HERMES_HOME = pathlib.Path(os.environ.get("GOAL_GATE_HOME", "/opt/data"))
SERVICE = "/run/hermes-service/gateway-default"
VERDICT_RE = re.compile(r"goal judge: verdict=([a-z_]+)")
RECEIPT = HERMES_HOME / "state" / "goal-gated-restart.json"


def log(msg: str) -> None:
    print(f"[goal-gate {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def active_agents(timeout: float = 10.0) -> int | None:
    """Live agent count from the gateway control socket; None when unreachable."""
    code = (
        "import sys,json,pathlib;sys.path.insert(0,'/opt/hermes');"
        "from gateway.control_socket import query_gateway_control;"
        f"r=query_gateway_control(pathlib.Path({str(HERMES_HOME)!r}),'active-work',timeout={timeout});"
        "print(json.dumps(r))"
    )
    try:
        out = subprocess.run(["/opt/hermes/.venv/bin/python", "-c", code],
                             capture_output=True, text=True, timeout=timeout + 15)
        if out.returncode != 0:
            return None
        return int(json.loads(out.stdout.strip().splitlines()[-1]).get("active_agents", 0))
    except Exception:
        return None


def tail(path: pathlib.Path):
    """Yield new lines from the current end of ``path`` (follows rotation)."""
    fh = None
    while True:
        if fh is None:
            try:
                fh = path.open("r", errors="replace")
                fh.seek(0, os.SEEK_END)
            except FileNotFoundError:
                time.sleep(2)
                continue
        line = fh.readline()
        if line:
            yield line
            continue
        if os.fstat(fh.fileno()).st_size < fh.tell():  # truncated/rotated
            fh.close()
            fh = None
            continue
        time.sleep(1.0)


def wait_idle(idle_timeout: float, poll: float = 5.0) -> bool:
    deadline = time.time() + idle_timeout
    while time.time() < deadline:
        n = active_agents()
        if n == 0:
            return True
        log(f"waiting for idle: {n} active agent(s)")
        time.sleep(poll)
    return False


def act(mode: str, dry_run: bool) -> dict:
    if mode == "reload":
        cmd = ["/opt/hermes/.venv/bin/python", "-c",
               "import sys,pathlib;sys.path.insert(0,'/opt/hermes');"
               "from gateway.control_socket import query_gateway_control;"
               f"print(json.dumps(query_gateway_control(pathlib.Path({str(HERMES_HOME)!r}),'reload-plugins')"
               ")[:200])"]
    else:
        cmd = ["/command/s6-svc", "-r", SERVICE]
    if dry_run:
        log(f"dry-run: would run {' '.join(cmd)}")
        return {"mode": mode, "dry_run": True}
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    log(f"{mode}: rc={out.returncode} {out.stdout.strip()[:160]} {out.stderr.strip()[:160]}")
    return {"mode": mode, "rc": out.returncode, "stdout": out.stdout[-400:], "stderr": out.stderr[-400:]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=str(HERMES_HOME / "logs" / "agent.log"))
    ap.add_argument("--verdicts", default="done",
                    help="comma list of judge verdicts that mean 'goal finished'")
    ap.add_argument("--mode", choices=["reload", "restart"], default="reload")
    ap.add_argument("--idle-timeout", type=float, default=1800)
    ap.add_argument("--max-wait", type=float, default=0, help="0 = no cap on waiting for the verdict")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    wanted = {v.strip() for v in args.verdicts.split(",") if v.strip()}
    path = pathlib.Path(args.log)
    log(f"armed: verdicts={sorted(wanted)} mode={args.mode} log={path}")

    start = time.time()
    for line in tail(path):
        if args.max_wait and time.time() - start > args.max_wait:
            log("max-wait reached, exiting without acting")
            return 2
        m = VERDICT_RE.search(line)
        if not m:
            continue
        verdict = m.group(1)
        log(f"saw verdict={verdict}")
        if verdict not in wanted:
            continue
        log(f"goal finished ({verdict}); waiting for an idle gateway")
        if not wait_idle(args.idle_timeout):
            log("gateway never went idle; NOT acting (change stays pending)")
            return 3
        result = act(args.mode, args.dry_run)
        RECEIPT.parent.mkdir(parents=True, exist_ok=True)
        RECEIPT.write_text(json.dumps({"ts": time.time(), "verdict": verdict,
                                       "result": result}, indent=1))
        log("done")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
