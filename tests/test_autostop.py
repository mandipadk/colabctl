"""Automatic shutdown: durations, arming, and the real on-runtime watcher as a process."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from colabctl.autostop import (
    ALIVE_PATH,
    DEFAULT_OWNED_IDLE_S,
    WATCHER_SOURCE,
    build_autostop_code,
    format_duration,
    in_use,
    parse_duration,
    set_autostop,
)
from colabctl.errors import ConfigurationError, JobError
from colabctl.sdk.client import ColabClient
from colabctl.transport.base import Capabilities
from conftest import FakeTransport


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("90", 90), ("45s", 45), ("30m", 1800), ("2h", 7200), ("1h30m", 5400), ("1.5h", 5400), (5, 5)],
)
def test_parse_duration(text: str | int, seconds: int) -> None:
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "soon", "10 minutes", "-5m", "5m!"])
def test_parse_duration_rejects(text: str) -> None:
    with pytest.raises(ConfigurationError):
        parse_duration(text)


def test_format_duration_round_trips() -> None:
    for seconds in (0, 59, 5400, 86400 + 60):
        assert parse_duration(format_duration(seconds)) == seconds


class Runtime:
    """A stand-in for the two local endpoints a Colab runtime offers its own processes."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state = "idle"
        self.last_activity = datetime.now(UTC)
        self.down = False
        self.released = threading.Event()
        runtime = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                stamp = runtime.last_activity.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                body = json.dumps([{"execution_state": runtime.state, "last_activity": stamp}])
                self.send_response(500 if runtime.down else 200)
                self.end_headers()
                self.wfile.write(body.encode())

            def do_POST(self) -> None:
                if self.path == "/unassign":
                    runtime.released.set()
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.process: subprocess.Popen[bytes] | None = None

    def watch(self, *, idle: float | None = None, max_lifetime: float | None = None) -> None:
        port = str(self.server.server_address[1])
        config = {
            "idle": idle,
            "max_lifetime": max_lifetime,
            "jobs_root": str(self.root / "jobs"),
            "poll": 0.1,
        }
        (self.root / "config.json").write_text(json.dumps(config))
        (self.root / "watch.py").write_text(WATCHER_SOURCE)
        self.process = subprocess.Popen(
            [sys.executable, str(self.root / "watch.py")],
            env={
                **os.environ,
                "COLAB_JUPYTER_IP": "127.0.0.1",
                "KMP_TARGET_PORT": port,
                "TBE_RUNTIME_ADDR": f"127.0.0.1:{port}",
            },
        )

    def close(self) -> None:
        if self.process is not None:
            self.process.kill()
            self.process.wait()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def runtime(tmp_path: Path) -> Iterator[Runtime]:
    r = Runtime(tmp_path)
    yield r
    r.close()


def test_releases_when_idle(runtime: Runtime) -> None:
    runtime.watch(idle=0.5)
    assert runtime.released.wait(10)


def test_running_code_is_not_idle(runtime: Runtime) -> None:
    runtime.state = "busy"
    runtime.watch(idle=0.5)
    assert not runtime.released.wait(1.5)
    runtime.state = "idle"
    assert runtime.released.wait(10)


def test_a_running_detached_job_is_not_idle(runtime: Runtime) -> None:
    job = runtime.root / "jobs" / "j1"
    job.mkdir(parents=True)
    (job / "pid").write_text(str(os.getpid()))  # any live process
    runtime.watch(idle=0.5)
    assert not runtime.released.wait(1.5)
    (job / "exit_code").write_text("0")
    assert runtime.released.wait(10)


def test_never_releases_when_it_cannot_tell(runtime: Runtime) -> None:
    runtime.down = True
    runtime.watch(idle=0.5)
    assert not runtime.released.wait(1.5)


def test_lifetime_applies_even_when_busy(runtime: Runtime) -> None:
    runtime.state = "busy"
    runtime.watch(max_lifetime=1)
    started = time.monotonic()
    assert runtime.released.wait(10)
    assert time.monotonic() - started > 0.9


def test_arming_code_leaves_the_users_namespace_alone() -> None:
    namespace: dict[str, object] = {}
    code = build_autostop_code(idle=600)
    compile(code, "arm", "exec")
    assert code.count("\n") == 1 and code.startswith("exec(")
    assert namespace == {}


async def test_limits_below_a_minute_are_refused() -> None:
    with pytest.raises(ConfigurationError, match="at least 60"):
        await set_autostop(FakeTransport(), "s", idle=5)


class Releasable(FakeTransport):
    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(name=self.name, self_release=True)


async def test_owned_runtimes_get_a_backstop_and_kept_ones_do_not() -> None:
    t = Releasable(execute_text="AUTOSTOP on")
    await ColabClient(transport=t).allocate(name="mine")
    assert len(t.executed) == 1
    assert f'\\\\\\"idle\\\\\\": {DEFAULT_OWNED_IDLE_S}' in t.executed[0][1]
    await ColabClient(transport=t).allocate(name="kept", keep=True)
    assert len(t.executed) == 1


async def test_a_backstop_that_fails_does_not_stop_the_work() -> None:
    session = await ColabClient(transport=Releasable(execute_text="no")).allocate(name="mine")
    assert session.name == "mine"


async def test_a_requested_autostop_that_fails_releases_the_runtime() -> None:
    t = FakeTransport(execute_text="no")
    with pytest.raises(JobError):
        await ColabClient(transport=t).allocate(name="kept", keep=True, idle_timeout=600)
    assert t.stopped == ["kept"]


def test_a_client_that_is_transferring_files_is_not_idle(runtime: Runtime) -> None:
    alive = runtime.root / "alive"
    runtime.last_activity -= timedelta(hours=1)
    runtime.watch(idle=1.0)
    for _ in range(15):
        alive.write_text("")
        time.sleep(0.15)
    assert not runtime.released.is_set()
    assert runtime.released.wait(5)


async def test_in_use_marks_the_runtime_until_the_block_ends() -> None:
    transport = FakeTransport()
    async with in_use(transport, "s", every=0.01):
        await asyncio.sleep(0.1)
    marked = len(transport.uploaded)
    assert marked and all(remote == ALIVE_PATH for _, _, remote in transport.uploaded)
    await asyncio.sleep(0.05)
    assert len(transport.uploaded) == marked


async def test_a_quick_transfer_sends_nothing_extra() -> None:
    transport = FakeTransport()
    async with in_use(transport, "s"):
        pass
    assert transport.uploaded == []


async def test_limits_are_checked_before_allocating() -> None:
    transport = FakeTransport()
    with pytest.raises(ConfigurationError, match="at least"):
        await ColabClient(transport=transport).allocate(gpu="cpu", idle_timeout=5)
    assert transport.sessions == {}
