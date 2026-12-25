#!/usr/bin/env python3
"""Guard the host release tool with a bounded, gateway-specific idle check."""

import argparse
import fcntl
import json
import os
import runpy
import subprocess
import time
from pathlib import Path

UNIT = "telegram-cli-gateway.service"
STATE = Path("/var/lib/telegram-gateway-live/state")
HOST_TOOL = "/usr/local/sbin/activate-live-release"


def idle_records(folder: Path) -> bool:
    try:
        state = json.loads((folder / "state.json").read_bytes())
        if not isinstance(state, dict) or state.get("in_flight") != {}:
            return False
        return all(
            state.get(field, {}) == {} for field in ("queues", "receipts", "deliveries")
        )
    except (OSError, ValueError):
        return False


def idle(folder: Path, pid: int) -> bool:
    if not idle_records(folder):
        return False
    try:
        proc = Path("/proc") / str(pid)
        if (proc / "cwd").resolve(strict=True) != Path(
            "/srv/live/telegram-gateway"
        ).resolve(strict=True):
            return False
        if (proc / "cwd/scripts/activate_gateway.py").is_file():
            return (folder / "polling-paused").read_text().strip() == str(pid)
        # Legacy releases have no drain marker. Require quiet pollers and no command
        # children beyond the two configured resident backends on this host.
        tasks = list((proc / "task").iterdir())
        if not tasks or len(tasks) > 9:
            return False
        for task in tasks:
            for child in (task / "children").read_text().split():
                if (Path("/proc") / child / "comm").read_text().strip() not in {
                    "codex",
                    "agy",
                }:
                    return False
        return True
    except (OSError, ValueError):
        return False


def systemctl(*args):
    return subprocess.check_output(
        ["systemctl", "--user", *args], text=True, timeout=45
    ).strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("release", type=Path, nargs="?")
    parser.add_argument("--timeout", type=int, default=3600)
    args = parser.parse_args()
    if UNIT in Path("/proc/self/cgroup").read_text():
        raise SystemExit("Run in a separate systemd user unit")
    pid = int(systemctl("show", UNIT, "-p", "MainPID", "--value"))
    if pid <= 1:
        raise SystemExit("No running gateway")
    deadline = time.monotonic() + args.timeout

    def wait_for_idle(folder, unit):
        if folder != STATE or unit != UNIT:
            raise RuntimeError("Unexpected deployment target")
        quiet_since = None
        pause = folder / "pause-polling"
        requested = 0.0
        while time.monotonic() < deadline:
            if int(systemctl("show", unit, "-p", "MainPID", "--value")) != pid:
                raise RuntimeError("Gateway already changed")
            if (Path("/proc") / str(pid) / "cwd/scripts/activate_gateway.py").is_file():
                if not requested and not idle_records(folder):
                    time.sleep(2)
                    continue
                if not requested:
                    (folder / "polling-paused").unlink(missing_ok=True)
                    requested = time.monotonic()
                    pause.write_text(f"{pid} {time.time() + 120}")
                elif quiet_since is None and time.monotonic() - requested > 70:
                    raise TimeoutError("Pollers did not drain")
            if not idle(folder, pid):
                quiet_since = None
            elif quiet_since is None:
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since >= 30:
                systemctl("freeze", unit)
                if idle(folder, pid):
                    return
                systemctl("thaw", unit)
                quiet_since = None
            time.sleep(2)
        raise TimeoutError("No stable idle window; gateway left running")

    with (Path(os.environ["XDG_RUNTIME_DIR"]) / "activate-telegram-gateway.lock").open(
        "a"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            if args.release is None:
                wait_for_idle(STATE, UNIT)
                systemctl("restart", UNIT)
            else:
                # Reuse the installed tool's sealed-release validation, cutover and
                # rollback. Override only its wait predicate in this invocation.
                activate = runpy.run_path(HOST_TOOL)["activate"]
                activate.__globals__.update(
                    SYSTEM_SERVICE=False, wait_for_idle=wait_for_idle
                )
                activate("telegram-gateway", args.release.resolve(strict=True))
            new_pid = int(systemctl("show", UNIT, "-p", "MainPID", "--value"))
            if (
                new_pid <= 1
                or new_pid == pid
                or systemctl("is-active", UNIT) != "active"
            ):
                raise RuntimeError("Gateway restart did not complete")
            if (
                Path("/proc") / str(new_pid) / "cwd/scripts/activate_gateway.py"
            ).is_file():
                for _ in range(180):
                    if (
                        int(systemctl("show", UNIT, "-p", "MainPID", "--value"))
                        != new_pid
                    ):
                        raise RuntimeError(
                            "Gateway changed while checking poller readiness"
                        )
                    try:
                        if (STATE / "pollers-ready").read_text().strip() == str(
                            new_pid
                        ):
                            break
                    except OSError:
                        pass
                    time.sleep(1)
                else:
                    raise TimeoutError(
                        "Gateway started but pollers did not confirm readiness"
                    )
            print("Gateway active and pollers started", flush=True)
        finally:
            (STATE / "pause-polling").unlink(missing_ok=True)
            if systemctl("show", UNIT, "-p", "FreezerState", "--value") == "frozen":
                systemctl("thaw", UNIT)


if __name__ == "__main__":
    main()
