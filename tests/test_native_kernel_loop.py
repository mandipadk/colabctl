"""Hermetic tests for the kernel run loop, driven by a scripted websocket double.

``tests/test_integration_kernel.py`` covers the same behavior against a real Jupyter server;
these keep the important guarantees in the default suite.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import types

import pytest

from colabctl.errors import ConnectionLostError, ExecutionTimeoutError, KernelDiedError
from colabctl.transport.native import kernel as kernel_mod
from colabctl.transport.native.kernel import NativeKernel

pytest.importorskip("jupyter_kernel_client")


class _Channel:
    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()

    def get_msg(self, timeout=None):
        return self.q.get(timeout=timeout)


def _msg(kind: str, content: dict, parent: str | None = "m1") -> dict:
    return {
        "header": {"msg_type": kind},
        "parent_header": {"msg_id": parent} if parent else {},
        "content": content,
    }


class FakeWs:
    """Plays ``script`` onto the channels when code is submitted."""

    def __init__(self, script) -> None:
        self.iopub_channel, self.shell_channel = _Channel(), _Channel()
        self.connection_ready = threading.Event()
        self.connection_ready.set()
        self.submitted: list[tuple[str, dict]] = []
        self._script = script
        self.kernel_socket = None

    def execute(self, code, **kwargs):
        self.submitted.append((code, kwargs))
        self._script(self)
        return "m1"

    def out(self, text: str) -> None:
        self.iopub_channel.q.put(_msg("stream", {"name": "stdout", "text": text}))

    def state(self, value: str, parent: str | None = "m1") -> None:
        self.iopub_channel.q.put(_msg("status", {"execution_state": value}, parent))

    def finish(self, status: str = "ok") -> None:
        self.shell_channel.q.put(_msg("execute_reply", {"status": status, "execution_count": 3}))
        self.state("idle")


def _kernel(script) -> tuple[NativeKernel, FakeWs]:
    ws = FakeWs(script)
    k = NativeKernel("https://proxy", "tok", kernel_id="k1")
    k._client = types.SimpleNamespace(_manager=types.SimpleNamespace(client=ws))
    return k, ws


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(kernel_mod, "_POLL_S", 0.02)
    monkeypatch.setattr(kernel_mod, "_REPLAY_GRACE_S", 0.1)
    monkeypatch.setattr(kernel_mod, "_REPLY_GRACE_S", 0.1)
    monkeypatch.setattr(kernel_mod, "_REDIAL_DELAYS_S", (0.0, 0.0))


async def test_collects_and_streams_output():
    def script(ws):
        ws.state("busy")
        ws.out("a\n")
        ws.iopub_channel.q.put(_msg("stream", {"name": "stdout", "text": "other"}, "not-ours"))
        ws.out("b\n")
        ws.finish()

    k, ws = _kernel(script)
    seen: list[str] = []
    result = await k.execute("x", on_output=lambda o: seen.append(o.text))
    assert result.ok and result.text == "a\nb\n" and result.execution_count == 3
    assert seen == ["a\n", "b\n"]
    # A failure here must not discard code another process queued, and input() must not hang.
    assert ws.submitted[0][1] == {"allow_stdin": False, "stop_on_error": False}


async def test_missing_reply_still_returns_the_output():
    def script(ws):
        ws.state("busy")
        ws.out("done")
        ws.state("idle")

    k, _ = _kernel(script)
    assert (await k.execute("x")).text == "done"


async def test_timeout_interrupts_and_keeps_partial_output():
    def script(ws):
        ws.state("busy")
        ws.out("partial")

    k, ws = _kernel(script)
    interrupts: list[int] = []

    def interrupt():
        interrupts.append(1)
        ws.finish("error")

    k._interrupt_sync = interrupt
    with pytest.raises(ExecutionTimeoutError, match="was interrupted") as info:
        await k.execute("x", timeout=0.1)
    assert interrupts == [1]
    assert info.value.partial_output == "partial"


async def test_timeout_while_queued_never_interrupts():
    k, _ = _kernel(lambda ws: ws.state("busy", "someone-else"))
    k._interrupt_sync = lambda: pytest.fail("interrupted another process's code")
    with pytest.raises(ExecutionTimeoutError, match="has not started"):
        await k.execute("x", timeout=0.1)


async def test_ping_leaves_a_busy_kernel_alone():
    k, _ = _kernel(lambda ws: ws.state("busy"))
    k._interrupt_sync = lambda: pytest.fail("a keep-alive must never interrupt")
    await k.ping(timeout=0.1)


@pytest.mark.parametrize("state", ["restarting", "dead"])
async def test_kernel_death_raises(state):
    def script(ws):
        ws.state("busy")
        ws.out("epoch 1")
        ws.state(state, None)

    k, _ = _kernel(script)
    with pytest.raises(KernelDiedError) as info:
        await k.execute("x")
    assert info.value.partial_output == "epoch 1"


async def test_drop_resumes_with_fresh_credentials_and_no_resubmission():
    def script(ws):
        ws.state("busy")
        ws.out("1")
        ws.connection_ready.clear()

    k, ws = _kernel(script)
    creds: list[str] = []

    async def refresh():
        creds.append("called")
        return "https://proxy", "fresh"

    def redial():
        assert k._token == "fresh"
        ws.connection_ready.set()
        ws.out("2")
        ws.finish()
        return "busy"

    k.bind(refresh=refresh)
    k._redial_sync = redial
    result = await k.execute("x")
    assert result.text == "12"
    assert creds == ["called"]
    assert len(ws.submitted) == 1  # the code ran once


async def test_drop_with_nothing_replayed_says_so():
    def script(ws):
        ws.state("busy")
        ws.out("1")
        ws.connection_ready.clear()

    k, ws = _kernel(script)

    def redial():
        ws.connection_ready.set()
        return "idle"

    k._redial_sync = redial
    with pytest.raises(ConnectionLostError, match="output is lost") as info:
        await k.execute("x")
    assert info.value.partial_output == "1"


async def test_drop_that_cannot_be_restored_gives_up():
    def script(ws):
        ws.state("busy")
        ws.connection_ready.clear()

    k, _ = _kernel(script)

    def redial():
        raise OSError("no route")

    k._redial_sync = redial
    with pytest.raises(ConnectionLostError, match="no route"):
        await k.execute("x")


async def test_cancelling_interrupts_only_code_that_is_running():
    k, _ = _kernel(lambda ws: ws.state("busy"))
    interrupts: list[int] = []
    k._interrupt_sync = lambda: interrupts.append(1)
    task = asyncio.create_task(k.execute("x"))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert interrupts == [1]


def test_aborted_reply_is_not_reported_as_success():
    assert kernel_mod.outputs_to_result({"status": "aborted", "outputs": []}).status == "abort"


async def test_a_restart_before_the_call_is_not_the_death_of_its_code(caplog):
    k, ws = _kernel(lambda ws: (ws.out("fine"), ws.finish()))
    ws.state("restarting", parent=None)
    ws.out("someone else's output")
    assert (await k.execute("x")).text == "fine"
    assert "variables are gone" in caplog.text


async def test_interrupts_use_fresh_credentials():
    k, ws = _kernel(lambda ws: ws.state("busy"))
    used = []

    async def refresh():
        return "https://proxy", "new-token"

    def interrupt():
        used.append(k._token)
        ws.finish("error")

    k._refresh, k._interrupt_sync = refresh, interrupt
    with pytest.raises(ExecutionTimeoutError):
        await k.execute("x", timeout=0.05)
    assert used == ["new-token"]


async def test_not_found_with_an_expired_pass_is_not_a_dead_kernel(monkeypatch):
    """The proxy answers 404 once its token has expired, though the kernel is fine."""
    monkeypatch.setattr(kernel_mod, "_LINK_CHECK_S", 0.0)
    k, ws = _kernel(lambda ws: ws.state("busy"))
    renewed = []

    def not_found():
        raise KernelDiedError("The kernel no longer exists on the runtime.")

    def redial():
        renewed.append(1)
        if len(renewed) == 2:
            ws.out("finished")
            ws.finish()
        ws.connection_ready.set()
        return "busy"

    k._kernel_model, k._redial_sync = not_found, redial
    task = asyncio.create_task(k.execute("x"))
    await asyncio.sleep(0.05)
    ws.connection_ready.clear()  # a first drop, after which the checks begin
    assert (await asyncio.wait_for(task, 5)).text == "finished"
    assert len(renewed) == 2
