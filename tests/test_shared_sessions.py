"""Several processes using one direct-transport session, and safe stop and cleanup."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from colabctl.errors import ConfigurationError, KernelError, RuntimeUnavailableError, TransportError
from colabctl.models import RuntimeSpec, SessionStatus
from colabctl.state import StateStore, StoredSession
from colabctl.transport.native.adapter import NativeColabTransport
from test_native_attach import FakeClient, FakeKernel


class Kernel(FakeKernel):
    """Joins the kernel it is told to, else starts a new one."""

    count = 0
    fail_starts = 0

    def __init__(self) -> None:
        super().__init__()
        self._id: str | None = None
        self.refresh = None

    @property
    def kernel_id(self) -> str | None:
        return self._id

    def bind(self, *, kernel_id=None, refresh=None) -> None:
        self._id, self.refresh = kernel_id, refresh

    async def start(self) -> None:
        if Kernel.fail_starts:
            Kernel.fail_starts -= 1
            raise OSError("handshake refused")
        if self._id is None:
            Kernel.count += 1
            self._id = f"kernel-{Kernel.count}"
        self.started = True

    async def execute(self, code, *, timeout=None, on_output=None):
        from colabctl.models import ExecutionResult

        return ExecutionResult(status="ok")

    async def stop(self) -> None:
        return None


class Client(FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.kernel_state = "idle"
        self.unassign_fails = False

    async def list_kernels(self, proxy_url: str, *, proxy_token: str) -> list[dict]:
        return [{"id": "k", "execution_state": self.kernel_state}]

    async def unassign(self, endpoint: str) -> None:
        if self.unassign_fails:
            raise TransportError("HTTP 500")
        await super().unassign(endpoint)


@pytest.fixture
def client() -> Client:
    Kernel.count = Kernel.fail_starts = 0
    return Client()


def _process(client: Client, tmp_path: Path) -> NativeColabTransport:
    return NativeColabTransport(
        client=client,  # type: ignore[arg-type]
        kernel_factory=lambda url, token: Kernel(),
        state=StateStore(home=tmp_path / "home"),
    )


async def test_a_second_process_joins_the_same_kernel(client: Client, tmp_path: Path) -> None:
    first, second = _process(client, tmp_path), _process(client, tmp_path)
    await first.allocate(RuntimeSpec(name="s"))
    await first.execute("s", "x = 1")
    await second.execute("s", "print(x)")
    assert Kernel.count == 1


async def test_interrupt_reaches_code_another_process_started(
    client: Client, tmp_path: Path
) -> None:
    first, second = _process(client, tmp_path), _process(client, tmp_path)
    await first.allocate(RuntimeSpec(name="s"))
    with pytest.raises(KernelError, match="Nothing has been run"):
        await second.interrupt("s")
    await first.execute("s", "while True: pass")
    await second.interrupt("s")
    assert client.interrupts[0][1] == "kernel-1"
    assert Kernel.count == 1


async def test_status_reports_busy_idle_and_gone(client: Client, tmp_path: Path) -> None:
    t = _process(client, tmp_path)
    info = await t.allocate(RuntimeSpec(name="s"))
    client.kernel_state = "busy"
    status = await _process(client, tmp_path).status("s")
    assert status is not None and status.status is SessionStatus.BUSY
    client.reclaim(info.endpoint)
    client.kernel_state = "idle"  # a released machine keeps answering for a moment
    assert await _process(client, tmp_path).status("s") is None
    assert await t.status("never-existed") is None


async def test_a_failed_connection_is_retried_with_new_credentials(
    client: Client, tmp_path: Path
) -> None:
    t = _process(client, tmp_path)
    await t.allocate(RuntimeSpec(name="s"))
    Kernel.fail_starts = 1
    before = client.refresh_calls
    await t.execute("s", "1")
    assert client.refresh_calls == before + 1
    Kernel.fail_starts = 2
    with pytest.raises(TransportError, match="Could not connect"):
        await _process(client, tmp_path).execute("s", "1")


async def test_a_failed_connection_to_a_reclaimed_runtime_says_so(
    client: Client, tmp_path: Path
) -> None:
    t = _process(client, tmp_path)
    info = await t.allocate(RuntimeSpec(name="s"))
    client.reclaim(info.endpoint)
    Kernel.fail_starts = 1
    with pytest.raises(RuntimeUnavailableError):  # what makes a resumable job resume
        await t.execute("s", "1")


async def test_a_failed_stop_can_be_repeated(client: Client, tmp_path: Path) -> None:
    t = _process(client, tmp_path)
    info = await t.allocate(RuntimeSpec(name="s"))
    client.unassign_fails = True
    with pytest.raises(TransportError):
        await t.stop("s")
    client.unassign_fails = False
    await t.stop("s")
    assert client.unassigned == [info.endpoint]


async def test_a_live_name_cannot_be_reused(client: Client, tmp_path: Path) -> None:
    info = await _process(client, tmp_path).allocate(RuntimeSpec(name="s"))
    with pytest.raises(ConfigurationError, match="already running"):
        await _process(client, tmp_path).allocate(RuntimeSpec(name="s"))
    client.reclaim(info.endpoint)
    await _process(client, tmp_path).allocate(RuntimeSpec(name="s"))  # free again


async def test_cleanup_never_touches_runtimes_of_other_tools(
    client: Client, tmp_path: Path
) -> None:
    for endpoint in ("theirs", "api-made", "unknown"):
        client.add_orphan(endpoint)
    Path(os.environ["COLABCTL_CLI_SESSIONS"]).write_text(
        json.dumps({"training": {"endpoint": "theirs"}})
    )
    StateStore(home=tmp_path / "home").put_session(
        StoredSession(name="mine", endpoint="api-made", transport="api", notebook_id="n")
    )
    t = _process(client, tmp_path)
    names = {s.endpoint: (s.name, s.transport) for s in await t.list_sessions()}
    assert names["theirs"] == ("training", "cli") and names["api-made"] == ("mine", "api")

    report = await t.gc(release_orphans=True)
    assert client.unassigned == ["unknown"]
    assert set(report.reconcile.foreign) == {"theirs", "api-made"}


@pytest.mark.parametrize(
    ("given", "sent"),
    [("a.csv", "/content/a.csv"), ("content/a.csv", "content/a.csv"), ("/tmp/a", "/tmp/a")],
)
async def test_relative_paths_are_under_content(
    client: Client, tmp_path: Path, given: str, sent: str
) -> None:
    seen: list[str] = []

    class Files:
        async def upload(self, url, token, local, remote, **kw) -> None:
            seen.append(remote)

    t = _process(client, tmp_path)
    t._contents = Files()  # type: ignore[assignment]
    await t.allocate(RuntimeSpec(name="s"))
    await t.upload("s", tmp_path / "x", given)
    assert seen == [sent]
