"""Runtimes that shut themselves down.

A runtime left on burns compute units until Colab reclaims it, and the usual cause is that the
machine which would have released it went to sleep, crashed, or lost its network. So the
watching happens on the runtime itself: a small detached process that hands the machine back
once it has been idle, or alive, for too long.

*Idle* means that no kernel is executing code, no detached colabctl job is running, no client
is transferring files (see :func:`in_use`), and that all of this has been true for the whole
idle period. The process uses only the standard library and
the same local endpoint as ``google.colab.runtime.unassign()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import httpx

from colabctl.errors import ColabctlError, ConfigurationError, JobError
from colabctl.transport.base import TransportAdapter

#: Applied to runtimes that colabctl is meant to release itself (``run``, ``@remote``, one-shot
#: MCP calls), as a backstop for when the client never gets the chance. Generous, because a program
#: may do an hour's work of its own between two calls.
DEFAULT_OWNED_IDLE_S = 60 * 60

_MIN_S = 60
_DIR = "/content/.colabctl/autostop"
#: Written now and then by clients using the runtime in ways its kernels do not notice.
ALIVE_PATH = f"{_DIR}/alive"
_ALIVE_EVERY_S = 30.0

WATCHER_SOURCE = r"""
import calendar, glob, json, os, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "config.json")) as f:
    CONFIG = json.load(f)


def kernels():
    ip, port = os.environ.get("COLAB_JUPYTER_IP"), os.environ.get("KMP_TARGET_PORT")
    urls = ["http://%s:%s" % (ip, port)] if ip and port else []
    for base in urls + ["http://localhost:8080"]:
        try:
            with urllib.request.urlopen(base + "/api/kernels", timeout=10) as r:
                return json.load(r)
        except Exception:
            continue
    return None


def when(stamp):
    return calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))


def job_running():
    for d in glob.glob(os.path.join(CONFIG["jobs_root"], "*")):
        if os.path.exists(os.path.join(d, "exit_code")):
            continue
        try:
            with open(os.path.join(d, "pid")) as f:
                os.kill(int(f.read().strip()), 0)
            return True
        except Exception:
            continue
    return False


def release():
    addr = os.environ["TBE_RUNTIME_ADDR"]
    req = urllib.request.Request("http://%s/unassign" % addr, data=b"", method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def main():
    started = last_used = time.time()
    while True:
        time.sleep(CONFIG["poll"])
        now = time.time()
        found = kernels()
        if found is None or job_running():
            last_used = now  # cannot tell, or busy: never release on a guess
        else:
            for k in found:
                if k.get("execution_state") == "busy":
                    last_used = now
                elif k.get("last_activity"):
                    last_used = max(last_used, when(k["last_activity"]))
        try:
            last_used = max(last_used, min(now, os.path.getmtime(os.path.join(HERE, "alive"))))
        except OSError:
            pass
        idle, life = CONFIG.get("idle"), CONFIG.get("max_lifetime")
        if (life and now - started >= life) or (idle and now - last_used >= idle):
            try:
                release()
            except Exception as exc:
                sys.stderr.write("release failed: %r\n" % exc)
                sys.stderr.flush()


main()
"""

_DURATION = re.compile(r"(?P<n>\d+(?:\.\d+)?)(?P<unit>[smhd]?)")
_UNIT_S = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str | int | float) -> int:
    """``"90"``, ``"45s"``, ``"30m"``, ``"2h"`` or ``"1h30m"`` in seconds."""
    if isinstance(text, (int, float)):
        return int(text)
    cleaned = text.strip().lower().replace(" ", "")
    parts = list(_DURATION.finditer(cleaned))
    if not parts or "".join(p.group(0) for p in parts) != cleaned:
        raise ConfigurationError(f"{text!r} is not a duration. Use forms like 45s, 30m, 2h, 1h30m.")
    return int(sum(float(p["n"]) * _UNIT_S[p["unit"]] for p in parts))


def format_duration(seconds: float) -> str:
    """The short form ``parse_duration`` accepts, e.g. ``1h30m``."""
    left = int(seconds)
    text = ""
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        count, left = divmod(left, size)
        if count:
            text += f"{count}{unit}"
    return text or "0s"


def build_autostop_code(
    *,
    idle: int | None = None,
    max_lifetime: int | None = None,
    jobs_root: str | None = None,
) -> str:
    """Code that replaces any existing watcher; with no limits it only removes it."""
    lines = [
        "import json, os, signal, subprocess, sys",
        f"_d = {json.dumps(_DIR)}",
        "os.makedirs(_d, exist_ok=True)",
        "_pf = os.path.join(_d, 'pid')",
        "try: os.kill(int(open(_pf).read()), signal.SIGTERM)",
        "except Exception: pass",
    ]
    if idle is None and max_lifetime is None:
        return _isolated([*lines, "print('AUTOSTOP off')"])
    from colabctl.jobs.codes import DEFAULT_JOBS_ROOT  # jobs also use this module

    config = {
        "idle": idle,
        "max_lifetime": max_lifetime,
        "jobs_root": jobs_root or DEFAULT_JOBS_ROOT,
        "poll": min(30, max(5, min(v for v in (idle, max_lifetime) if v) // 10)),
    }
    lines += [
        "if not os.environ.get('TBE_RUNTIME_ADDR'):",
        "    raise RuntimeError('this runtime cannot release itself')",
        f"open(os.path.join(_d, 'watch.py'), 'w').write({json.dumps(WATCHER_SOURCE)})",
        f"open(os.path.join(_d, 'config.json'), 'w').write({json.dumps(json.dumps(config))})",
        "_p = subprocess.Popen([sys.executable, os.path.join(_d, 'watch.py')],",
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,",
        "    stderr=open(os.path.join(_d, 'log.txt'), 'a'), start_new_session=True)",
        "open(_pf, 'w').write(str(_p.pid))",
        "print('AUTOSTOP on')",
    ]
    return _isolated(lines)


def _isolated(lines: list[str]) -> str:
    """Run in a namespace of its own: the session's kernel belongs to the user's code."""
    source = "\n".join(lines) + "\n"
    return f"exec({json.dumps(source)}, {{'__name__': 'colabctl'}})\n"


def check_limits(*, idle: int | None, max_lifetime: int | None) -> None:
    """Refuse limits that are too short to be meant. Call before allocating anything."""
    for label, value in (("idle time", idle), ("lifetime", max_lifetime)):
        if value is not None and value < _MIN_S:
            raise ConfigurationError(f"The {label} limit must be at least {_MIN_S} seconds.")


@contextlib.asynccontextmanager
async def in_use(
    transport: TransportAdapter, session: str, *, every: float = _ALIVE_EVERY_S
) -> AsyncIterator[None]:
    """Count the runtime as in use while the block runs.

    A file transfer is invisible to the runtime's kernels, so without this a long one could be
    cut off by the idle limit. Short blocks cost nothing.
    """

    async def beat() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stamp = Path(tmp) / "alive"
            stamp.write_text("")
            while True:
                await asyncio.sleep(every)
                with contextlib.suppress(ColabctlError, httpx.HTTPError, OSError):
                    await transport.upload(session, stamp, ALIVE_PATH)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def set_autostop(
    transport: TransportAdapter,
    session: str,
    *,
    idle: int | None = None,
    max_lifetime: int | None = None,
) -> None:
    """Arm (or, with no limits, disarm) the watcher on a running session."""
    check_limits(idle=idle, max_lifetime=max_lifetime)
    result = await transport.execute(
        session, build_autostop_code(idle=idle, max_lifetime=max_lifetime), timeout=60
    )
    if not result.ok or "AUTOSTOP" not in result.text:
        detail = result.error.evalue if result.error else result.text[:200]
        raise JobError(f"Could not set automatic shutdown on {session!r}: {detail}")


__all__ = [
    "DEFAULT_OWNED_IDLE_S",
    "WATCHER_SOURCE",
    "build_autostop_code",
    "check_limits",
    "format_duration",
    "in_use",
    "parse_duration",
    "set_autostop",
]
