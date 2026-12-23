"""Integration rig: drive the native kernel against a real local Jupyter server.

Validates the `NativeKernel` path (jupyter-kernel-client over the standard
/api/kernels + channels protocol) end-to-end **without a Colab account** — a plain
Jupyter server speaks the same protocol; the Colab-specific proxy headers/params are
harmless extras a vanilla server ignores.

Opt-in: skipped unless `COLABCTL_INTEGRATION=1`, and skipped if the integration deps
aren't installed. Run with:

    COLABCTL_INTEGRATION=1 uv run --extra native --extra integration \
        pytest tests/test_integration_kernel.py -v
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

pytestmark = pytest.mark.integration

if not os.environ.get("COLABCTL_INTEGRATION"):
    pytest.skip("integration rig disabled (set COLABCTL_INTEGRATION=1)", allow_module_level=True)

pytest.importorskip("jupyter_server")
pytest.importorskip("jupyter_kernel_client")
pytest.importorskip("ipykernel")

from colabctl.errors import ExecutionTimeoutError, KernelDiedError  # noqa: E402
from colabctl.transport.native.kernel import NativeKernel  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def jupyter_server():
    token = "colabctl-itest-token"
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "jupyter_server",
            f"--ServerApp.token={token}",
            f"--ServerApp.port={port}",
            "--ServerApp.ip=127.0.0.1",
            "--ServerApp.open_browser=False",
            "--ServerApp.disable_check_xsrf=True",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                req = urllib.request.Request(
                    f"{url}/api", headers={"Authorization": f"token {token}"}
                )
                with urllib.request.urlopen(req, timeout=1):
                    break
            except Exception:
                if proc.poll() is not None:
                    pytest.skip("jupyter server failed to start")
                time.sleep(0.3)
        else:
            pytest.skip("jupyter server did not come up in time")
        yield url, token
    finally:
        # Its own process group, so that kernels a slow shutdown leaves behind go with it.
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


async def test_native_kernel_executes_on_real_jupyter(jupyter_server):
    url, token = jupyter_server
    kernel = NativeKernel(url, token)
    try:
        result = await kernel.execute("print(6 * 7)")
        assert result.ok
        assert "42" in result.text
    finally:
        await kernel.stop()


async def test_native_kernel_streams_outputs(jupyter_server):
    url, token = jupyter_server
    seen: list[str] = []
    kernel = NativeKernel(url, token)
    try:
        await kernel.execute(
            "for i in range(3): print(i)",
            on_output=lambda o: seen.append(getattr(o, "text", "")),
        )
        assert "".join(seen)  # outputs streamed via the hook
    finally:
        await kernel.stop()


@pytest.fixture
async def kernel(jupyter_server):
    k = NativeKernel(*jupyter_server)
    try:
        yield k
    finally:
        await k.stop()


async def test_silent_cell_longer_than_the_library_default_timeout(kernel):
    # jupyter-kernel-client defaults to 10s; the result of a longer cell must not be lost.
    result = await kernel.execute("import time; time.sleep(11); print('done')")
    assert result.ok
    assert result.text == "done\n"


async def test_timeout_interrupts_the_cell_and_keeps_partial_output(kernel):
    started = time.monotonic()
    with pytest.raises(ExecutionTimeoutError) as info:
        await kernel.execute(
            "import time\nprint('before', flush=True)\ntime.sleep(30)\nprint('after')", timeout=1.5
        )
    assert time.monotonic() - started < 8
    assert info.value.partial_output.startswith("before")
    assert "interrupted" in str(info.value)
    # The kernel is free again and keeps its state.
    assert (await kernel.execute("print(time.__name__)", timeout=5)).text == "time\n"


async def test_dropped_connection_mid_cell_resumes_with_no_output_lost(kernel):
    await kernel.execute("import time")
    seen: list[str] = []

    async def drop_soon():
        await asyncio.sleep(1.2)
        kernel._ws.kernel_socket.close()

    dropper = asyncio.create_task(drop_soon())
    result = await kernel.execute(
        "for i in range(6):\n    print(i, flush=True); time.sleep(0.6)",
        on_output=lambda o: seen.append(o.text),
    )
    await dropper
    assert result.ok
    assert result.text.split() == [str(i) for i in range(6)]
    assert "".join(seen).split() == [str(i) for i in range(6)]


async def test_dropped_connection_between_cells_is_transparent(kernel):
    await kernel.execute("x = 41")
    kernel._ws.kernel_socket.close()
    await asyncio.sleep(0.5)
    assert (await kernel.execute("print(x + 1)")).text == "42\n"


async def test_kernel_death_is_reported_not_waited_for(kernel):
    with pytest.raises(KernelDiedError):
        await kernel.execute("import os; os._exit(1)", timeout=30)


async def test_second_client_shares_variables_through_the_kernel_id(jupyter_server, kernel):
    await kernel.execute("shared = 7")
    other = NativeKernel(*jupyter_server, kernel_id=kernel.kernel_id)
    try:
        assert (await other.execute("print(shared)")).text == "7\n"
    finally:
        await other.stop()


async def test_unknown_kernel_id_starts_a_new_kernel(jupyter_server):
    k = NativeKernel(*jupyter_server, kernel_id="00000000-0000-0000-0000-000000000000")
    try:
        assert (await k.execute("print(1)")).text == "1\n"
        assert k.kernel_id != "00000000-0000-0000-0000-000000000000"
    finally:
        await k.stop()


async def test_timeout_while_queued_does_not_interrupt_the_other_cell(jupyter_server, kernel):
    await kernel.execute("import time")
    other = NativeKernel(*jupyter_server, kernel_id=kernel.kernel_id)
    try:
        await other.start()
        running = asyncio.create_task(kernel.execute("time.sleep(4); print('finished')"))
        await asyncio.sleep(1)
        with pytest.raises(ExecutionTimeoutError, match="has not started"):
            await other.execute("print('late')", timeout=1)
        assert (await running).text == "finished\n"
    finally:
        await other.stop()


async def test_cancelling_the_caller_interrupts_the_cell(kernel):
    await kernel.execute("import time")
    task = asyncio.create_task(kernel.execute("time.sleep(30)"))
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await kernel.execute("print('free')", timeout=5)).text == "free\n"


async def test_input_fails_instead_of_hanging(kernel):
    result = await kernel.execute("input('? ')", timeout=10)
    assert not result.ok
