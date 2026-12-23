"""Native Jupyter kernel client + output normalization.

Wraps ``jupyter-kernel-client`` (the same library the official CLI uses) against
a Colab runtime-proxy URL/token, using the verified header recipe. The
output-normalization functions (raw nbformat dict → typed :class:`Output`) and the
file-transfer code builders/parsers are pure and unit-tested offline; the live
kernel connection is exercised only against a real runtime.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import queue
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

import httpx

from colabctl.errors import (
    ConnectionLostError,
    ExecutionTimeoutError,
    FileTransferError,
    KernelDiedError,
    KernelError,
    RuntimeUnavailableError,
)
from colabctl.models import (
    DisplayDataOutput,
    ErrorOutput,
    ExecuteResultOutput,
    ExecutionResult,
    Output,
    StreamOutput,
)
from colabctl.observability import get_logger
from colabctl.transport.base import OutputCallback
from colabctl.transport.native.client import CLIENT_AGENT, ColabBackendClient

_log = get_logger("transport.native.kernel")

_T = TypeVar("_T")

#: A fresh runtime can take a while to answer its first kernel request.
_KERNEL_START_TIMEOUT_S = 60.0

# Markers framing a base64 file payload printed by the download helper.
_B64_BEGIN = "<<<COLABCTL_B64>>>"
_B64_END = "<<<COLABCTL_END>>>"

#: Default cap on cumulative interactive stream output retained in an ExecutionResult
#: (detached jobs spool to the VM, so this only bounds in-memory interactive execs).
DEFAULT_MAX_STREAM_CHARS = 5_000_000


# --- pure output mapping (offline-tested) -----------------------------------


def _as_text(value: Any) -> str:
    if isinstance(value, list):
        return "".join(str(v) for v in value)
    return str(value)


def normalize_output(raw: dict[str, Any]) -> Output | None:
    """Map one nbformat-style output dict to a typed :class:`Output` (or ``None``)."""
    kind = raw.get("output_type")
    if kind == "stream":
        name = raw.get("name", "stdout")
        return StreamOutput(
            name="stderr" if name == "stderr" else "stdout",
            text=_as_text(raw.get("text", "")),
        )
    if kind == "execute_result":
        return ExecuteResultOutput(
            data=dict(raw.get("data", {})),
            metadata=dict(raw.get("metadata", {})),
            execution_count=raw.get("execution_count"),
        )
    if kind == "display_data":
        return DisplayDataOutput(
            data=dict(raw.get("data", {})),
            metadata=dict(raw.get("metadata", {})),
        )
    if kind == "error":
        return ErrorOutput(
            ename=raw.get("ename", ""),
            evalue=raw.get("evalue", ""),
            traceback=list(raw.get("traceback", [])),
        )
    return None


def outputs_to_result(reply: dict[str, Any]) -> ExecutionResult:
    """Build an :class:`ExecutionResult` from a kernel ``execute`` reply dict."""
    outputs: list[Output] = []
    for raw in reply.get("outputs", []):
        mapped = normalize_output(raw)
        if mapped is not None:
            outputs.append(mapped)
    status = reply.get("status")
    if status == "aborted":  # the protocol's spelling: skipped because an earlier cell failed
        status = "abort"
    if status not in ("ok", "error", "abort"):
        status = "error" if any(isinstance(o, ErrorOutput) for o in outputs) else "ok"
    return ExecutionResult(
        status=status,
        execution_count=reply.get("execution_count"),
        outputs=outputs,
    )


def cap_stream_output(result: ExecutionResult, max_chars: int) -> ExecutionResult:
    """Bound the cumulative *stream* text in ``result`` to ``max_chars`` (head + tail kept).

    Returns ``result`` unchanged when under the cap or when ``max_chars`` is non-positive.
    Otherwise the stream outputs are merged into a single stdout stream holding the head
    and tail with an honest ``…[N chars truncated]…`` marker between them, so a runaway
    interactive execution cannot exhaust the client's memory. Non-stream outputs
    (results, errors) are preserved; live ``on_output`` streaming is unaffected.
    """
    if max_chars <= 0:
        return result
    stream_total = sum(len(o.text) for o in result.outputs if isinstance(o, StreamOutput))
    if stream_total <= max_chars:
        return result
    combined = "".join(o.text for o in result.outputs if isinstance(o, StreamOutput))
    half = max_chars // 2
    dropped = len(combined) - 2 * half
    capped = f"{combined[:half]}\n…[{dropped} chars truncated]…\n{combined[-half:]}"
    new_outputs: list[Output] = []
    merged = False
    for output in result.outputs:
        if isinstance(output, StreamOutput):
            if not merged:
                new_outputs.append(StreamOutput(name="stdout", text=capped))
                merged = True
        else:
            new_outputs.append(output)
    return result.model_copy(update={"outputs": new_outputs})


# --- file-transfer code builders/parsers (offline-tested) -------------------


def build_upload_code(remote_path: str, b64data: str) -> str:
    """Code that writes a base64-encoded blob to ``remote_path`` on the VM."""
    return (
        "import base64, pathlib\n"
        f"_p = pathlib.Path({json.dumps(remote_path)})\n"
        "_p.parent.mkdir(parents=True, exist_ok=True)\n"
        f"_p.write_bytes(base64.b64decode({json.dumps(b64data)}))\n"
        "print('COLABCTL_UPLOAD_OK')\n"
    )


def build_download_code(remote_path: str) -> str:
    """Code that prints ``remote_path``'s bytes as a marker-framed base64 string."""
    begin, end = json.dumps(_B64_BEGIN), json.dumps(_B64_END)
    return (
        "import base64\n"
        f"with open({json.dumps(remote_path)}, 'rb') as _f:\n"
        "    _d = _f.read()\n"
        f"print({begin} + base64.b64encode(_d).decode() + {end})\n"
    )


def parse_b64_payload(text: str) -> bytes:
    """Extract and decode the base64 payload framed by the download markers."""
    start = text.find(_B64_BEGIN)
    end = text.find(_B64_END, start + len(_B64_BEGIN)) if start != -1 else -1
    if start == -1 or end == -1:
        raise FileTransferError("Download payload markers not found in kernel output.")
    encoded = text[start + len(_B64_BEGIN) : end].strip()
    try:
        return base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise FileTransferError("Could not decode downloaded payload.") from exc


# --- kernel protocol + live implementation ----------------------------------


class KernelProtocol(Protocol):
    """What the native transport needs from a kernel (so it can be faked in tests).

    A kernel may also offer ``bind`` (reuse a known server-side kernel, refresh credentials on
    reconnect) and ``ping`` (activity that never interrupts running code); the transport uses
    them when present.
    """

    @property
    def kernel_id(self) -> str | None: ...
    async def start(self) -> None: ...
    async def execute(
        self, code: str, *, timeout: float | None = None, on_output: OutputCallback | None = None
    ) -> ExecutionResult: ...
    async def restart(self) -> None: ...
    async def reconnect(self) -> None: ...
    async def stop(self) -> None: ...


#: Returns the current ``(proxy_url, proxy_token)``, refreshed if it was about to expire.
CredentialRefresher = Callable[[], Awaitable[tuple[str, str]]]

#: Longest single wait for a message. Bounds how quickly a deadline, a dropped connection, or
#: a cancelled caller is noticed; messages themselves wake the loop immediately.
_POLL_S = 0.5
#: After the kernel reports idle, how long to wait for the matching reply message.
_REPLY_GRACE_S = 5.0
#: After interrupting a cell that passed its deadline, how long to wait for it to unwind.
_INTERRUPT_GRACE_S = 10.0
#: Waits before each attempt to restore a dropped connection.
_REDIAL_DELAYS_S = (0.0, 1.0, 2.0, 5.0, 10.0, 20.0)
#: After a reconnect to a kernel that is already idle, how long to wait for replayed output.
_REPLAY_GRACE_S = 5.0
#: ``/content``, as the Jupyter server spells it (relative to its root, ``/``).
_WORKING_DIR = "content"
#: While a cell is silent, how often to confirm that the link and the kernel are both alive.
_LINK_CHECK_S = 5.0
#: Websocket ping interval, and how long a missing pong is tolerated. A laptop that sleeps
#: leaves a connection that is dead without ever closing; only pings reveal it.
_PING_INTERVAL_S = 20
_PONG_GRACE_S = 15.0
_DEAD_STATES = frozenset({"restarting", "autorestarting", "dead"})


class _DeadlinePassed(Exception):
    """The caller's timeout elapsed while the cell was still running."""


class _Dropped(Exception):
    """The websocket closed while the cell was still running."""


@dataclass
class _Cell:
    """One in-flight execute request; survives a reconnect."""

    msg_id: str
    on_output: OutputCallback | None = None
    outputs: list[dict[str, Any]] = field(default_factory=list)
    reply: dict[str, Any] | None = None
    started: bool = False
    idle: bool = False
    resumed: bool = False
    idle_checks: int = 0
    cancelled: threading.Event = field(default_factory=threading.Event)

    def as_reply(self) -> dict[str, Any]:
        content = self.reply or {}
        return {
            "outputs": self.outputs,
            "status": content.get("status"),
            "execution_count": content.get("execution_count"),
        }

    @property
    def text(self) -> str:
        return outputs_to_result(self.as_reply()).text


class NativeKernel:
    """Live Jupyter kernel over a Colab runtime proxy.

    ``jupyter-kernel-client`` supplies the connection and message channels. The wait loop is
    ours, because the library's own ``execute_interactive`` neither stops at its deadline nor
    notices a connection that closes while a cell is silent:

    * a **timeout** interrupts the cell and raises :class:`ExecutionTimeoutError`;
    * a **dropped connection** is re-dialled under the same Jupyter session, so the server
      replays the output produced in between and the run carries on;
    * a **dead kernel** (usually out of memory) raises :class:`KernelDiedError`.

    The library is synchronous; calls run in a worker thread.
    """

    def __init__(
        self,
        url: str,
        token: str,
        *,
        kernel_id: str | None = None,
        max_stream_chars: int = DEFAULT_MAX_STREAM_CHARS,
        refresh: CredentialRefresher | None = None,
    ) -> None:
        self._url = url
        self._token = token
        self._kernel_id = kernel_id
        self._max_stream_chars = max_stream_chars
        self._refresh = refresh
        self._lock = asyncio.Lock()
        # Typed Any (not Any | None) so the lazy jupyter-kernel-client object's
        # attributes don't trip mypy's union-attr check in the sync helpers.
        self._client: Any = None

    @property
    def kernel_id(self) -> str | None:
        """The server-side kernel id (known once started) — used for interrupt/reconnect."""
        return self._kernel_id

    def bind(
        self, *, kernel_id: str | None = None, refresh: CredentialRefresher | None = None
    ) -> None:
        """Point at an existing server-side kernel and supply a credential refresher.

        Call before :meth:`start`. If the kernel no longer exists, a new one is started.
        """
        if kernel_id is not None:
            self._kernel_id = kernel_id
        if refresh is not None:
            self._refresh = refresh

    async def start(self) -> None:
        if self._client is None:
            self._client = await asyncio.to_thread(self._build_and_start)

    async def execute(
        self,
        code: str,
        *,
        timeout: float | None = None,
        on_output: OutputCallback | None = None,
    ) -> ExecutionResult:
        return await self._execute(code, timeout, on_output, interrupt_on_timeout=True)

    async def ping(self, *, timeout: float) -> None:
        """Touch the kernel. A busy kernel is left alone: that is already activity."""
        with contextlib.suppress(ExecutionTimeoutError):
            await self._execute("None", timeout, None, interrupt_on_timeout=False)

    async def _execute(
        self,
        code: str,
        timeout: float | None,
        on_output: OutputCallback | None,
        *,
        interrupt_on_timeout: bool,
    ) -> ExecutionResult:
        if self._client is None:
            await self.start()
        async with self._lock:  # one reader at a time: cells share the message queues
            deadline = None if timeout is None else time.monotonic() + timeout
            if not self._ws.connection_ready.is_set():
                await self._redial(None)  # dropped while idle; nothing in flight to lose
            self._drop_old_messages()
            # stop_on_error=False: a failure here must not discard code another process has
            # queued on the same kernel. allow_stdin=False: input() raises instead of hanging.
            msg_id = await asyncio.to_thread(
                self._ws.execute, code, allow_stdin=False, stop_on_error=False
            )
            cell = _Cell(msg_id=msg_id, on_output=on_output)
            try:
                await self._drive(cell, deadline)
            except _DeadlinePassed:
                raise await self._timed_out(cell, timeout, interrupt_on_timeout) from None
            except asyncio.CancelledError:
                # The caller gave up (Ctrl-C): stop the remote cell too, but only if it is
                # ours that is running, and never hold up the exit for it.
                if cell.started and not cell.idle:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await asyncio.wait_for(self._interrupt(), 8)
                raise
        result = outputs_to_result(cell.as_reply()).model_copy(update={"output_gap": cell.resumed})
        return cap_stream_output(result, self._max_stream_chars)

    async def restart(self) -> None:
        if self._client is not None:
            await asyncio.to_thread(self._client.restart)

    async def reconnect(self) -> None:
        """Reconnect to the same server-side kernel after a dropped websocket.

        The kernel survives a websocket drop (``_own_kernel=False``), so we tear down
        the dead client connection and rebuild against the retained ``kernel_id``;
        in-kernel state is preserved. Requires a known kernel id (start the kernel first).
        Note: callers must only re-issue *idempotent* work after a reconnect; a
        reconnect cannot know whether code sent before the drop already ran.
        """
        if self._kernel_id is None:
            raise KernelError("cannot reconnect: no kernel id retained (start the kernel first).")
        _log.warning("native kernel: reconnecting to kernel %s", self._kernel_id)
        await asyncio.to_thread(self._reconnect_sync)

    async def stop(self) -> None:
        if self._client is not None:
            await asyncio.to_thread(self._stop_sync)
            self._client = None

    # -- run loop -----------------------------------------------------------

    @property
    def _ws(self) -> Any:
        return self._client._manager.client

    async def _drive(self, cell: _Cell, deadline: float | None) -> None:
        """Wait for ``cell`` to finish, restoring the connection as often as needed."""
        while True:
            try:
                await self._in_thread(cell, self._pump, cell, deadline)
                return
            except _Dropped:
                _log.warning("native kernel: connection dropped mid-run; reconnecting")
                state = await self._redial(cell)
                cell.resumed = True
                if state == "idle" and not await self._replayed(cell):
                    raise ConnectionLostError(
                        "The connection dropped and the code finished before it could be "
                        "restored, so its remaining output is lost.",
                        partial_output=cell.text,
                    ) from None

    async def _in_thread(self, cell: _Cell, fn: Callable[..., _T], *args: Any) -> _T:
        """``asyncio.to_thread``, but cancelling the caller also ends the worker promptly."""
        try:
            return await asyncio.to_thread(fn, *args)
        except asyncio.CancelledError:
            cell.cancelled.set()
            raise

    async def _replayed(self, cell: _Cell) -> bool:
        """After reconnecting to an idle kernel: did the server replay the end of the cell?"""
        try:
            await self._in_thread(cell, self._pump, cell, time.monotonic() + _REPLAY_GRACE_S)
        except (_DeadlinePassed, _Dropped):
            return False
        return True

    async def _redial(self, cell: _Cell | None) -> str | None:
        """Restore the websocket; returns the kernel's current execution state."""
        last: Exception | None = None
        for delay in _REDIAL_DELAYS_S:
            await asyncio.sleep(delay)
            try:
                if self._refresh is not None:
                    self._url, self._token = await self._refresh()
                return await asyncio.to_thread(self._redial_sync)
            except (RuntimeUnavailableError, KernelDiedError):
                raise  # definite: the runtime or the kernel is gone
            except Exception as exc:
                last = exc
                _log.info("native kernel: reconnect failed (%s); will retry", exc)
        raise ConnectionLostError(
            f"The connection to the runtime was lost and could not be restored: {last}",
            partial_output=cell.text if cell is not None else "",
        ) from last

    async def _timed_out(
        self, cell: _Cell, timeout: float | None, interrupt: bool
    ) -> ExecutionTimeoutError:
        """Build the timeout error, first stopping the cell if it is the one running."""
        if not cell.started:
            return ExecutionTimeoutError(
                f"The kernel was still busy with other code after {timeout:g}s, so this code "
                "has not started. It stays queued and will run when the kernel is free."
            )
        if not interrupt:
            return ExecutionTimeoutError(f"No reply within {timeout:g}s.")
        stopped = False
        with contextlib.suppress(Exception):
            await self._interrupt()
            await self._in_thread(cell, self._pump, cell, time.monotonic() + _INTERRUPT_GRACE_S)
            stopped = True
        outcome = "and was interrupted" if stopped else "and has not responded to an interrupt"
        return ExecutionTimeoutError(
            f"The code ran past its {timeout:g}s timeout {outcome}.",
            partial_output=cell.text,
        )

    # -- sync internals (run in a thread) -----------------------------------

    def _drop_old_messages(self) -> None:
        """Discard what arrived while nothing was waiting: other clients' output, mostly.

        A restart among it happened before the code about to run, so it must not be mistaken for
        the death of that code.
        """
        restarted = False
        with contextlib.suppress(queue.Empty):
            while True:
                msg = self._ws.iopub_channel.get_msg(timeout=0)
                state = (msg.get("content") or {}).get("execution_state")
                restarted = restarted or state in _DEAD_STATES
        if restarted:
            _log.warning("the kernel restarted since the last call; its variables are gone")

    def _pump(self, cell: _Cell, deadline: float | None) -> None:
        """Read messages until ``cell`` is complete, its deadline passes, or the link drops."""
        ws = self._ws
        next_check = time.monotonic() + _LINK_CHECK_S
        while not cell.idle:
            if cell.cancelled.is_set():
                return
            wait = _POLL_S
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _DeadlinePassed
                wait = min(wait, remaining)
            # Read the flag first: anything received before the close is already queued.
            connected = ws.connection_ready.is_set()
            try:
                msg = ws.iopub_channel.get_msg(timeout=wait if connected else 0.05)
            except queue.Empty:
                if not connected:
                    raise _Dropped from None
                if time.monotonic() >= next_check:
                    self._check_link(cell)
                    next_check = time.monotonic() + _LINK_CHECK_S
                continue
            cell.idle_checks = 0
            self._on_iopub(cell, msg)
        self._collect_reply(cell)

    def _check_link(self, cell: _Cell) -> None:
        """During silence: is this a long-running cell, or have we stopped hearing it?"""
        ws = self._ws
        sock = ws.kernel_socket
        pinged = getattr(sock, "last_ping_tm", 0) or 0
        ponged = getattr(sock, "last_pong_tm", 0) or 0
        if pinged and ponged < pinged and time.time() - pinged > _PONG_GRACE_S:
            _log.warning("native kernel: no answer to pings; treating the connection as dead")
            with contextlib.suppress(Exception):
                sock.close()
            ws.connection_ready.clear()
            raise _Dropped
        if not cell.resumed:
            return
        # The end of the cell may have been sent into the old connection. If the kernel stays
        # idle and nothing arrives, it was, and waiting longer would never end.
        with contextlib.suppress(httpx.HTTPError):
            try:
                idle = self._kernel_model().get("execution_state") == "idle"
            except KernelDiedError:
                # The proxy also says "not found" when the token has expired. Reconnecting gets
                # a new one, and then the answer can be trusted.
                raise _Dropped from None
            cell.idle_checks = cell.idle_checks + 1 if idle else 0
        if cell.idle_checks >= 2:
            raise ConnectionLostError(
                "The connection dropped just as the code finished, so its remaining output and "
                "final status are lost.",
                partial_output=cell.text,
            )

    def _on_iopub(self, cell: _Cell, msg: dict[str, Any]) -> None:
        kind = msg["header"]["msg_type"]
        content = msg.get("content") or {}
        if kind == "status" and content.get("execution_state") in _DEAD_STATES:
            raise KernelDiedError(
                "The kernel died while this code was running, most often because it ran out "
                "of memory.",
                partial_output=cell.text,
            )
        if (msg.get("parent_header") or {}).get("msg_id") != cell.msg_id:
            return
        cell.started = True
        if kind == "status":
            cell.idle = content.get("execution_state") == "idle"
            return
        from jupyter_kernel_client.client import output_hook

        for index in sorted(output_hook(cell.outputs, msg) or []):
            if cell.on_output is None or index >= len(cell.outputs):
                continue
            mapped = normalize_output(cell.outputs[index])
            if mapped is not None:
                cell.on_output(mapped)

    def _collect_reply(self, cell: _Cell) -> None:
        """The reply carries the status and count; outputs are already complete without it."""
        end = time.monotonic() + _REPLY_GRACE_S
        while cell.reply is None and (left := end - time.monotonic()) > 0:
            try:
                msg = self._ws.shell_channel.get_msg(timeout=left)
            except queue.Empty:
                return
            if (msg.get("parent_header") or {}).get("msg_id") == cell.msg_id:
                cell.reply = msg.get("content") or {}

    def _build_and_start(self) -> Any:
        import jupyter_kernel_client as jkc

        client = jkc.KernelClient(
            server_url=self._url,
            token=self._token,
            kernel_id=self._kernel_id,
            client_kwargs={
                "subprotocol": jkc.JupyterSubprotocol.DEFAULT,
                "extra_params": ColabBackendClient.proxy_ws_params(self._token),
                "ping_interval": _PING_INTERVAL_S,
            },
            headers=ColabBackendClient.proxy_kernel_headers(self._token),
        )
        # Don't let closing the client tear down the kernel; we manage lifecycle.
        client._own_kernel = False
        # New kernels start where Colab notebooks do, so that relative paths mean the same.
        client.start(path=_WORKING_DIR, timeout=_KERNEL_START_TIMEOUT_S)
        if getattr(client, "id", None):
            self._kernel_id = client.id
        if not client._manager.client.connection_ready.is_set():
            with contextlib.suppress(Exception):
                client._manager.client.stop_channels()
            raise KernelError("Could not open a connection to the runtime's kernel.")
        return client

    def _redial_sync(self) -> str | None:
        """Open a new websocket for the same kernel *and* the same Jupyter session.

        Keeping the session id is what makes the server replay messages sent while we were
        away; building a new client would start a new session and lose them.
        """
        manager, ws = self._client._manager, self._ws
        headers = ColabBackendClient.proxy_kernel_headers(self._token)
        model = self._kernel_model()
        if ws.kernel_socket is not None:
            with contextlib.suppress(Exception):
                ws.kernel_socket.close()
        manager.token = ws.token = self._token
        ws._headers = {**(ws._headers or {}), **headers}
        # Channels cache the socket they were created with, so drop them; queues are kept.
        ws._shell_channel = ws._iopub_channel = ws._stdin_channel = None
        ws._hb_channel = ws._control_channel = None
        ws.connection_ready.clear()
        ws.start_channels()
        if not ws.connection_ready.is_set():
            raise KernelError("websocket did not open")
        return model.get("execution_state")

    def _kernel_model(self) -> dict[str, Any]:
        response = httpx.get(
            f"{self._url.rstrip('/')}/api/kernels/{self._kernel_id}",
            headers={
                **ColabBackendClient.proxy_kernel_headers(self._token),
                "Authorization": f"token {self._token}",
            },
            timeout=15,
        )
        if response.status_code == 404:
            raise KernelDiedError("The kernel no longer exists on the runtime.")
        response.raise_for_status()
        model: dict[str, Any] = response.json()
        return model

    async def _interrupt(self) -> None:
        """Interrupt the kernel, with fresh credentials: they last an hour, code may run longer."""
        if self._refresh is not None:
            with contextlib.suppress(Exception):
                self._url, self._token = await self._refresh()
        await asyncio.to_thread(self._interrupt_sync)

    def _interrupt_sync(self) -> None:
        headers = ColabBackendClient.proxy_kernel_headers(self._token)
        httpx.post(
            f"{self._url.rstrip('/')}/api/kernels/{self._kernel_id}/interrupt",
            headers={**headers, "Authorization": f"token {self._token}"},
            timeout=15,
        ).raise_for_status()

    def _reconnect_sync(self) -> None:
        with contextlib.suppress(Exception):
            if self._client is not None:
                self._stop_sync()
        self._client = self._build_and_start()  # reuses self._kernel_id

    def _stop_sync(self) -> None:
        client = self._ws
        client.stop_channels()
        if getattr(client, "kernel_socket", None):
            client.kernel_socket.close()


def default_kernel_factory(url: str, token: str) -> KernelProtocol:
    """Factory the native transport uses to build live kernels (overridable in tests)."""
    return NativeKernel(url, token)


__all__ = [
    "CLIENT_AGENT",
    "DEFAULT_MAX_STREAM_CHARS",
    "KernelProtocol",
    "NativeKernel",
    "build_download_code",
    "build_upload_code",
    "cap_stream_output",
    "default_kernel_factory",
    "normalize_output",
    "outputs_to_result",
    "parse_b64_payload",
]
