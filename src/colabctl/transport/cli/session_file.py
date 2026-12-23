"""Read-only view of the sessions Google's ``colab`` CLI is tracking.

Both tools share one account, so a runtime colabctl has no record of may well belong to a
``colab`` session that is hard at work. Knowing those lets colabctl show their names and,
more importantly, never mistake one for a leak.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def default_session_file() -> Path:
    """Where the ``colab`` CLI keeps its sessions (``$COLABCTL_CLI_SESSIONS`` overrides)."""
    override = os.environ.get("COLABCTL_CLI_SESSIONS")
    if override:
        return Path(override)
    return Path.home() / ".config" / "colab-cli" / "sessions.json"


def cli_session_names(path: Path | None = None) -> dict[str, str]:
    """``{endpoint: session name}`` for the CLI's sessions; empty if there are none.

    The file also holds access tokens; only the names and endpoints are read out of it.
    """
    try:
        raw = json.loads((path or default_session_file()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        entry["endpoint"]: name
        for name, entry in raw.items()
        if isinstance(entry, dict) and isinstance(entry.get("endpoint"), str)
    }


__all__ = ["cli_session_names", "default_session_file"]
