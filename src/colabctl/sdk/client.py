"""The colabctl SDK: ``ColabClient`` + ``ColabSession``.

The developer-facing async API over the :class:`TransportAdapter` contract. By default new
runtimes come from Google's official Colab API and existing sessions are reached through
whichever transport created them (``auto``); pass ``transport_name="api"``, ``"cli"``,
``"native"`` or ``"browser"`` to insist on one. Batch providers use the separate
:class:`~colabctl.backends.base.Backend` interface.

Example::

    async with ColabClient() as colab:
        async with await colab.allocate(gpu="T4") as session:
            result = await session.run("import torch; print(torch.cuda.get_device_name(0))")
            print(result.text)
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

from colabctl.allocation import allocate_first
from colabctl.autostop import DEFAULT_OWNED_IDLE_S, check_limits, in_use, set_autostop
from colabctl.errors import ColabctlError, ConfigurationError, UnsupportedOperationError
from colabctl.models import (
    HIGH_RAM_ACCELERATORS,
    Accelerator,
    ExecutionResult,
    MachineShape,
    RuntimeSpec,
    SessionInfo,
)
from colabctl.observability import get_logger
from colabctl.transport.base import OutputCallback, TransportAdapter
from colabctl.transport.files import download_tree, upload_tree

_log = get_logger("sdk")

#: Names accepted by ``--transport`` / ``$COLABCTL_TRANSPORT`` / ``transport_name=``.
TRANSPORT_NAMES = ("auto", "api", "cli", "native", "browser")


def default_transport_name() -> str:
    """``$COLABCTL_TRANSPORT`` if set, else ``auto``."""
    return os.environ.get("COLABCTL_TRANSPORT", "").strip().lower() or "auto"


def _resolve_accelerator(
    gpu: str | None, accelerator: Accelerator | None, default: Accelerator
) -> Accelerator:
    if accelerator is not None:
        return accelerator
    if gpu is not None:
        if gpu.strip().lower() in ("cpu", "none"):
            return Accelerator.NONE
        try:
            return Accelerator(gpu.strip().upper())
        except ValueError as exc:
            raise ConfigurationError(
                f"Unknown accelerator {gpu!r}. Valid: CPU, "
                + ", ".join(a.value for a in Accelerator if a is not Accelerator.NONE)
            ) from exc
    return default


def _resolve_ladder(
    gpu: str | None, accelerator: Accelerator | None, default: Accelerator
) -> list[Accelerator]:
    """Parse a single accelerator or a comma-separated *preference ladder*.

    ``"A100,L4,T4"`` → ``[A100, L4, T4]`` (order preserved, dups dropped): allocate tries
    each in turn so a stockout on the first falls through to the next, instead of failing.
    """
    if accelerator is not None:
        return [accelerator]
    if gpu is not None and "," in gpu:
        ladder: list[Accelerator] = []
        for part in gpu.split(","):
            acc = _resolve_accelerator(part.strip(), None, default)
            if acc not in ladder:
                ladder.append(acc)
        return ladder
    return [_resolve_accelerator(gpu, accelerator, default)]


def build_specs(
    ladder: list[Accelerator],
    *,
    name: str | None = None,
    high_mem: bool = False,
    runtime_version: str | None = None,
    say: Callable[[str], None] | None = None,
) -> list[RuntimeSpec]:
    """One allocation request per accelerator, applying high memory where Colab offers it."""
    specs = []
    for acc in ladder:
        high = high_mem and acc in HIGH_RAM_ACCELERATORS
        if high_mem and not high and say is not None:
            say(f"{acc.label} machines come in one size only; ignoring high memory for it")
        specs.append(
            RuntimeSpec(
                accelerator=acc,
                name=name,
                machine_shape=MachineShape.HIGH_RAM if high else MachineShape.STANDARD,
                runtime_version=runtime_version,
            )
        )
    return specs


class ColabSession:
    """A handle to one live runtime. Usable as an async context manager.

    On ``async with`` exit the session is stopped unless it was opened with
    ``keep=True`` (``owns=False``).
    """

    def __init__(
        self,
        transport: TransportAdapter,
        name: str,
        *,
        info: SessionInfo | None = None,
        owns: bool = False,
    ) -> None:
        self._transport = transport
        self._name = name
        self._info = info
        self._owns = owns

    @property
    def name(self) -> str:
        return self._name

    @property
    def info(self) -> SessionInfo | None:
        return self._info

    async def run(
        self,
        code: str,
        *,
        timeout: float | None = None,
        on_output: OutputCallback | None = None,
    ) -> ExecutionResult:
        """Execute ``code`` on the runtime and return the collected result."""
        return await self._transport.execute(self._name, code, timeout=timeout, on_output=on_output)

    async def run_file(
        self,
        path: str | Path,
        *,
        timeout: float | None = None,
        on_output: OutputCallback | None = None,
    ) -> ExecutionResult:
        """Execute a local Python file's contents on the runtime."""
        code = Path(path).read_text()
        return await self.run(code, timeout=timeout, on_output=on_output)

    async def upload(
        self,
        local_path: str | Path,
        remote_path: str,
        *,
        exclude: tuple[str, ...] = (),
    ) -> None:
        """Upload a file, or a whole folder (``exclude`` takes glob patterns to leave out)."""
        local = Path(local_path)
        async with in_use(self._transport, self._name):
            if local.is_dir():
                await upload_tree(self._transport, self._name, local, remote_path, exclude=exclude)
            else:
                await self._transport.upload(self._name, local, remote_path)

    async def download(
        self, remote_path: str, local_path: str | Path, *, recursive: bool = False
    ) -> None:
        """Download a file, or with ``recursive`` a whole folder into ``local_path``."""
        async with in_use(self._transport, self._name):
            if recursive:
                await download_tree(self._transport, self._name, remote_path, Path(local_path))
            else:
                await self._transport.download(self._name, remote_path, Path(local_path))

    async def autostop(self, *, idle: int | None = None, max_lifetime: int | None = None) -> None:
        """Have the runtime release itself after ``idle`` seconds of no activity and/or
        ``max_lifetime`` seconds in total. With neither, cancel any earlier setting.

        It runs on the runtime, so it works even if this machine is asleep or offline.
        """
        await set_autostop(self._transport, self._name, idle=idle, max_lifetime=max_lifetime)

    async def status(self) -> SessionInfo | None:
        info = await self._transport.status(self._name)
        if info is not None:
            self._info = info
        return info

    async def keep_alive(self) -> None:
        """Send a keep-alive (the ``cli`` transport manages its own)."""
        fn = getattr(self._transport, "keep_alive", None)
        if fn is None:
            raise UnsupportedOperationError(
                f"The {self._transport.name!r} transport manages keep-alive itself."
            )
        await fn(self._name)

    async def interrupt(self) -> None:
        """Interrupt the running cell without killing the runtime (not on ``cli``)."""
        fn = getattr(self._transport, "interrupt", None)
        if fn is None:
            raise UnsupportedOperationError(
                f"The {self._transport.name!r} transport cannot interrupt a running cell."
            )
        await fn(self._name)

    async def stop(self) -> None:
        await self._transport.stop(self._name)

    async def __aenter__(self) -> ColabSession:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self._owns:
            return
        if exc is not None:
            # The body already failed; don't let a cleanup error mask the original
            # exception (the runtime release is best-effort here).
            with contextlib.suppress(Exception):
                await self.stop()
        else:
            await self.stop()


class ColabClient:
    """Entry point to drive Colab. Build once; allocate/attach sessions from it."""

    def __init__(
        self,
        transport: TransportAdapter | None = None,
        *,
        transport_name: str | None = None,
        auth_mode: str = "adc",
        colab_bin: str = "colab",
    ) -> None:
        self._transport = transport or self._build_transport(
            (transport_name or default_transport_name()).lower(),
            auth_mode=auth_mode,
            colab_bin=colab_bin,
        )

    @staticmethod
    def _build_transport(name: str, *, auth_mode: str, colab_bin: str) -> TransportAdapter:
        if name == "auto" and auth_mode != "adc":
            name = "cli"  # only the `colab` tool has other ways to log in
        if name == "auto":
            from colabctl.transport.auto import AutoTransport

            return AutoTransport(
                lambda child: ColabClient._build_transport(
                    child, auth_mode=auth_mode, colab_bin=colab_bin
                )
            )
        if name == "api":
            from colabctl.auth import ADCAuthProvider
            from colabctl.transport.api import ColabApiTransport

            return ColabApiTransport.create(ADCAuthProvider())
        if name == "cli":
            from colabctl.transport.cli import ColabCliTransport

            return ColabCliTransport(auth=auth_mode, colab_bin=colab_bin)
        if name == "native":
            from colabctl.auth import ADCAuthProvider
            from colabctl.transport.native import NativeColabTransport

            return NativeColabTransport.create(ADCAuthProvider())
        if name == "browser":
            from colabctl.transport.browser import BrowserBridgeTransport

            return BrowserBridgeTransport()
        raise ConfigurationError(
            f"Unknown transport {name!r}. Choose from: {', '.join(TRANSPORT_NAMES)}."
        )

    @property
    def transport(self) -> TransportAdapter:
        return self._transport

    async def allocate(
        self,
        *,
        gpu: str | None = None,
        accelerator: Accelerator | None = None,
        name: str | None = None,
        keep: bool = False,
        wait: float | None = None,
        high_mem: bool = False,
        idle_timeout: int | None = None,
        max_lifetime: int | None = None,
        runtime_version: str | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> ColabSession:
        """Allocate a runtime and return a :class:`ColabSession`.

        Args:
            gpu: an accelerator, ``"cpu"``, or a comma-separated *preference ladder* such as
                ``"A100,L4,T4"``: each is tried in order, moving on when one is out of stock
                or not available to this account.
            keep: leave the runtime running when the context exits. If not, and no other limit
                is given, the runtime also releases itself after an idle hour, in case this
                program never gets to.
            wait: if everything asked for is out of stock, keep trying for this many seconds.
            high_mem: ask for the high-memory machine where Colab offers one.
            idle_timeout: have the runtime release itself after this many idle seconds.
            max_lifetime: have the runtime release itself after this many seconds in total.
            runtime_version: pin the Colab image, e.g. ``"2026.07"`` (official API only).
            on_progress: called with a short line about each fallback or wait.
        """
        check_limits(idle=idle_timeout, max_lifetime=max_lifetime)
        ladder = _resolve_ladder(gpu, accelerator, default=Accelerator.T4)
        specs = build_specs(
            ladder,
            name=name,
            high_mem=high_mem,
            runtime_version=runtime_version,
            say=on_progress,
        )
        info = await allocate_first(self._transport, specs, wait=wait, on_progress=on_progress)
        session = ColabSession(self._transport, info.name, info=info, owns=not keep)
        try:
            await self._arm_autostop(session, idle_timeout, max_lifetime, owned=not keep)
        except BaseException:
            # It was asked to be self-releasing and is not: do not leave it running unnoticed.
            with contextlib.suppress(Exception):
                await session.stop()
            raise
        return session

    async def _arm_autostop(
        self, session: ColabSession, idle: int | None, lifetime: int | None, *, owned: bool
    ) -> None:
        if idle is not None or lifetime is not None:
            await session.autostop(idle=idle, max_lifetime=lifetime)
        elif owned and self._transport.capabilities.self_release:
            # Nobody asked, but this runtime is ours to release, and we may never get to.
            try:
                await session.autostop(idle=DEFAULT_OWNED_IDLE_S)
            except ColabctlError as exc:
                _log.info("could not set the automatic-shutdown backstop: %s", exc)

    def attach(self, name: str) -> ColabSession:
        """Attach to an existing session by name (never auto-stops it)."""
        return ColabSession(self._transport, name, owns=False)

    async def list_sessions(self) -> list[SessionInfo]:
        return await self._transport.list_sessions()

    async def quota(self) -> object | None:
        """Best-effort Colab compute-unit info (``None`` on ``cli`` and ``browser``).

        The shape is undocumented, so it is returned as-is for the caller to surface.
        """
        fn = getattr(self._transport, "ccu_info", None)
        if fn is None:
            return None
        result: object | None = await fn()
        return result

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def __aenter__(self) -> ColabClient:
        # The browser transport needs an async handshake (open a Colab tab, complete MCP)
        # before use; other transports have no start() and are ready immediately.
        start = getattr(self._transport, "start", None)
        if start is not None:
            await start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()
