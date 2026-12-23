"""Preparing a session for a script: arguments, environment, packages and files."""

from __future__ import annotations

import json
import os

from colabctl.errors import ConfigurationError, ExecutionError
from colabctl.sdk.client import ColabSession


def parse_env(items: list[str]) -> dict[str, str]:
    """``KEY=VALUE`` sets a value; a bare ``KEY`` passes on this machine's own."""
    env: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not key.isidentifier():
            raise ConfigurationError(f"--env must be KEY=VALUE or KEY, got {item!r}.")
        if not sep:
            if key not in os.environ:
                raise ConfigurationError(f"--env {key}: no such variable is set here.")
            value = os.environ[key]
        env[key] = value
    return env


def parse_mapping(item: str, *, option: str) -> tuple[str, str]:
    """Split ``SOURCE:DEST``; without a colon, DEST is the last part of SOURCE."""
    source, sep, dest = item.partition(":")
    if not source or (sep and not dest):
        raise ConfigurationError(f"{option} must be SOURCE or SOURCE:DEST, got {item!r}.")
    return source, dest or source.rstrip("/").rsplit("/", 1)[-1]


def build_prelude(
    *, script: str | None = None, args: list[str] | None = None, env: dict[str, str] | None = None
) -> str:
    """Kernel code that sets ``sys.argv`` and ``os.environ``; empty if neither is needed."""
    lines = []
    if script is not None:
        lines.append(f"sys.argv = {json.dumps([script, *(args or [])])}")
    if env:
        lines.append(f"os.environ.update({json.dumps(env)})")
    if not lines:
        return ""
    source = "\n".join(["import os, sys", *lines]) + "\n"
    prelude = f"exec({json.dumps(source)}, {{}})\n"
    if script is not None:  # scripts commonly locate things relative to themselves
        prelude += f"__file__ = {json.dumps(f'/content/{script}')}\n"
    return prelude


async def install(session: ColabSession, requirements: list[str]) -> None:
    """``pip install`` on the runtime, raising with pip's own words if it fails."""
    source = (
        "import subprocess, sys\n"
        f"r = subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', "
        f"*{json.dumps(requirements)}], capture_output=True, text=True)\n"
        "if r.returncode: raise RuntimeError(r.stderr[-1500:] or r.stdout[-1500:])\n"
    )
    result = await session.run(f"exec({json.dumps(source)}, {{}})\n")
    if not result.ok:
        detail = result.error.evalue if result.error else result.stderr
        raise ExecutionError(f"Installing {', '.join(requirements)} failed: {detail}")


__all__ = ["build_prelude", "install", "parse_env", "parse_mapping"]
