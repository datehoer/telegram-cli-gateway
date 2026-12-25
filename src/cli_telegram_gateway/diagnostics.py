"""Read-only native probes. Never expose a config dump, stderr or account identifiers."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .config import Config
from .i18n import tr


def safe_label(value: Any) -> str | None:
    if (
        isinstance(value, str)
        and re.fullmatch(r"[\w./:+() -]{1,160}", value)
        and "://" not in value
    ):
        return value
    return None


def safe_preview(text: str) -> str:
    if re.search(
        r"(?i)token|secret|password|passwd|credentials?|api[_-]?key|bearer|authorization|"
        r"private key|\.env\b|cookie|\bdsn\b|\w+://\S+@|\bsk-[\w-]{12,}|\b\d{6,}:[\w-]{20,}",
        text,
    ):
        return tr("Sensitive preview hidden")
    return text


def _read(command: tuple[str, ...], *args: str) -> str:
    try:
        result = subprocess.run(
            [*command, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
            text=True,
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (
        result.stdout if not result.returncode and len(result.stdout) <= 524288 else ""
    )


def cli_versions(config: Config) -> str:
    rows = [tr("Installed CLI versions (new processes)")]
    for cli in config.enabled_clis:
        version = re.search(
            r"\b\d+\.\d+\.\d+(?:-[\w.]+)?", _read(config.cli_commands[cli], "--version")
        )
        rows.append(f"{cli} · {version[0] if version else tr('Unavailable')}")
        if cli == "claude" and version:
            rows.append(claude_auth(config.cli_commands[cli]))
    return "\n".join(rows)


def claude_auth(command: tuple[str, ...]) -> str:
    try:
        result = subprocess.run(
            [*command, "auth", "status", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
        state = json.loads(result.stdout).get("loggedIn")
        if type(state) is bool:
            return tr("Claude: signed in") if state else tr("Claude: sign-in required")
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        pass
    return tr("Claude: login status unavailable")


def pi_profile_model(command: tuple[str, ...]) -> str | None:
    # Report only explicit agent defaults. Project trust, session history and
    # automatic provider choice still belong to Pi.
    directory = os.environ.get("PI_CODING_AGENT_DIR", "~/.pi/agent")
    for index, arg in enumerate(command):
        if arg == "--agent-dir" and index + 1 < len(command):
            directory = command[index + 1]
        elif arg.startswith("--agent-dir="):
            directory = arg.split("=", 1)[1]
    path = Path(directory).expanduser() / "settings.json"
    try:
        if not path.is_file() or path.stat().st_size > 524288:
            return None
        settings = json.loads(path.read_bytes())
        model = safe_label(settings.get("defaultModel"))
        provider = safe_label(settings.get("defaultProvider"))
        if model and provider and "/" not in model:
            return safe_label(f"{provider}/{model}")
        return model
    except (ValueError, OSError, AttributeError):
        return None


def dsh_model(command: tuple[str, ...]) -> str | None:
    dump = _read(command, "--profile", "headless", "--dump-config")
    matches = re.findall(r"""(?m)^    model: ["']?([\w./-]{1,160})["']? *$""", dump)
    return matches[0] if len(matches) == 1 else None


def agy_quota(command: tuple[str, ...]) -> list[str]:
    lines = []
    try:
        groups = json.loads(_read(command, "usage", "--json"))["command"]["data"][
            "groups"
        ]
        for group in groups[:8]:
            for bucket in group["buckets"][:8]:
                name = safe_label(bucket.get("name")) or safe_label(group.get("name"))
                remaining = bucket.get("remaining_fraction")
                if name and type(remaining) in (int, float) and 0 <= remaining <= 1:
                    lines.append(
                        tr(
                            "{name} · {remaining:.0%} remaining",
                            name=name,
                            remaining=remaining,
                        )
                    )
    except (KeyError, AttributeError, TypeError, ValueError):
        pass
    return lines[:10] or [
        tr("Account quota: temporarily unavailable; try again later.")
    ]
