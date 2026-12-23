#!/usr/bin/env python3
"""Check that colabctl's direct Colab transports still work against the real service.

For each of the official API (``api``) and the ``/tun/m/*`` protocol (``native``) this
allocates a CPU runtime, runs code, round-trips a file, and releases it. It also compares the
shape of the raw protocol responses with the reviewed fixture under ``tests/fixtures``.

The outcome names the cause, because each needs a different reaction:

* ``healthy``: everything works.
* ``unavailable``: Colab would not hand out a runtime. Says nothing about colabctl; exit 0.
* ``login``: the stored credentials were refused. Renew them; the code is fine.
* ``drift``: everything works, but a response changed shape.
* ``broken``: an operation failed.

Run manually with::

    uv run --extra native python .github/canary/run.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

from colabctl.auth import ADCAuthProvider
from colabctl.drift import compare_structural_snapshot, structural_snapshot
from colabctl.errors import ApiAccessError, AuthError, CapacityUnavailableError
from colabctl.models import Accelerator, RuntimeSpec
from colabctl.state import StateStore
from colabctl.transport.api import ColabApiTransport
from colabctl.transport.native import NativeColabTransport
from colabctl.transport.native.client import ASSIGNMENTS_PATH, COLAB_DOMAIN

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE = REPO_ROOT / "tests" / "fixtures" / "colab_protocol_baseline.json"
#: Worst last; the overall outcome is the worst one seen.
SEVERITY = ("healthy", "unavailable", "drift", "login", "broken")


def outcome_of(error: BaseException) -> str:
    """What kind of problem an exception is."""
    if isinstance(error, CapacityUnavailableError):
        return "unavailable"
    if isinstance(error, (AuthError, ApiAccessError)):
        return "login"
    return "broken"


async def exercise(transport: NativeColabTransport, directory: Path) -> None:
    """One runtime's whole life, always released at the end."""
    name = f"canary-{uuid.uuid4().hex[:8]}"
    await transport.allocate(RuntimeSpec(accelerator=Accelerator.NONE, name=name))
    try:
        result = await transport.execute(name, "print(6 * 7)", timeout=60)
        if "42" not in result.text:
            raise RuntimeError(f"unexpected output: {result.text!r}")
        source, back = directory / f"{name}.bin", directory / f"{name}.out"
        source.write_bytes(os.urandom(4096))
        await transport.upload(name, source, "canary file.bin")
        await transport.download(name, "canary file.bin", back)
        if back.read_bytes() != source.read_bytes():
            raise RuntimeError("a file came back different")
    finally:
        await transport.stop(name)


async def check_shapes(transport: NativeColabTransport) -> list[str]:
    """Differences between today's raw responses and the reviewed ones."""
    client = transport._client
    fingerprints, skeletons = structural_snapshot(
        {
            "assignments": await client._request_json("GET", f"{COLAB_DOMAIN}{ASSIGNMENTS_PATH}"),
            "ccu-info": await client.ccu_info(),
        }
    )
    same, notes = compare_structural_snapshot(
        fingerprints, skeletons, json.loads(BASELINE.read_text())
    )
    return [] if same else notes


async def main() -> int:
    """Run every check, print what was found, and return the exit code."""
    results: dict[str, Any] = {}
    outcomes = ["healthy"]
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        auth = ADCAuthProvider()
        transports: dict[str, NativeColabTransport] = {
            "api": ColabApiTransport.create(auth, state=StateStore(home=directory / "api")),
            "native": NativeColabTransport.create(
                auth, state=StateStore(home=directory / "native"), allow_native=True
            ),
        }
        for name, transport in transports.items():
            try:
                await auth.token()
                if name == "api" and not auth.quota_project_id:
                    results[name] = "skipped: set the COLABCTL_QUOTA_PROJECT secret to check it"
                    continue
                await exercise(transport, directory)
                results[name] = "healthy"
            except Exception as exc:
                outcomes.append(outcome_of(exc))
                results[name] = f"{outcomes[-1]}: {type(exc).__name__}: {str(exc)[:400]}"
        try:
            notes = await check_shapes(transports["native"])
            outcomes.append("drift" if notes else "healthy")
            results["shapes"] = notes or "unchanged"
        except Exception as exc:
            outcomes.append(outcome_of(exc))
            results["shapes"] = f"{outcomes[-1]}: {type(exc).__name__}: {str(exc)[:400]}"
        for transport in transports.values():
            await transport.aclose()

    overall = max(outcomes, key=SEVERITY.index)
    print(json.dumps(results, indent=2, default=str))
    print(f"\nCANARY {overall.upper()}", flush=True)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"outcome={overall}\n")
    return 0 if overall in ("healthy", "unavailable") else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
