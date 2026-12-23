"""``AutoTransport``: pick the right way to reach each session, so callers do not have to.

*New* runtimes are allocated through Google's official API. If this login is not set up for
it (no quota project, API not enabled), allocation falls back to the ``colab`` tool and says
so once. A refusal about the hardware or the account's limits is never retried elsewhere: the
other transport reaches the same allocator and would only blur the answer.

*Existing* sessions are always driven by the transport that created them, which colabctl
knows from its own records or from the ``colab`` tool's session file.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

from colabctl.errors import (
    ApiAccessError,
    ConfigurationError,
    RuntimeUnavailableError,
    SessionNotFoundError,
    UnsupportedOperationError,
)
from colabctl.models import ExecutionResult, RuntimeSpec, SessionInfo
from colabctl.observability import get_logger
from colabctl.state import RecordState, StateStore
from colabctl.transport.base import Capabilities, OutputCallback, TransportAdapter
from colabctl.transport.cli.adapter import CLIMissingError
from colabctl.transport.cli.session_file import cli_session_names

_log = get_logger("transport.auto")

#: Builds a transport by name (``api``, ``native`` or ``cli``).
TransportBuilder = Callable[[str], TransportAdapter]


class AutoTransport(TransportAdapter):
    """Routes each call to the ``api``, ``native`` or ``cli`` transport."""

    name = "auto"

    def __init__(self, build: TransportBuilder, *, state: StateStore | None = None) -> None:
        self._build = build
        self._state = state if state is not None else StateStore()
        self._built: dict[str, TransportAdapter] = {}
        self._owner: dict[str, str] = {}  # sessions allocated by this process

    def _get(self, transport: str) -> TransportAdapter:
        if transport not in self._built:
            self._built[transport] = self._build(transport)
        return self._built[transport]

    async def _owner_of(self, name: str) -> str | None:
        if name in self._owner:
            return self._owner[name]
        record = self._state.get_session(name)
        in_colab_tool = name in cli_session_names().values()
        if record is None or record.state is not RecordState.ACTIVE:
            return "cli" if in_colab_tool else None
        if in_colab_tool:
            # Both know the name. Records outlive their runtimes, so ask which one is running.
            live = {s.endpoint for s in await self.list_sessions()}
            if record.endpoint not in live:
                return "cli"
        return record.transport

    async def _for(self, name: str) -> TransportAdapter:
        owner = await self._owner_of(name)
        if owner is None:
            raise SessionNotFoundError(f"There is no session named {name!r} on this machine.")
        return self._get(owner)

    async def _optional(self, name: str, method: str) -> Callable[..., Any]:
        transport = await self._for(name)
        fn: Callable[..., Any] | None = getattr(transport, method, None)
        if fn is None:
            raise UnsupportedOperationError(
                f"Session {name!r} runs on the {transport.name!r} transport, which has no "
                f"{method.replace('_', '-')}. Sessions created with `-t api` do."
            )
        return fn

    # -- contract -----------------------------------------------------------

    @property
    def capabilities(self) -> Capabilities:
        caps = self._get("api").capabilities
        return caps.model_copy(
            update={
                "name": self.name,
                "caveats": [
                    "New runtimes use Google's official Colab API, falling back to the `colab` "
                    "tool if this login is not set up for it.",
                    *caps.caveats[1:],
                ],
            }
        )

    async def allocate(self, spec: RuntimeSpec) -> SessionInfo:
        in_colab_tool = spec.name in cli_session_names().values()
        if in_colab_tool and any(s.name == spec.name for s in await self.list_sessions()):
            raise ConfigurationError(
                f"A `colab` session named {spec.name!r} is already running. Use it, or pick "
                "another name."
            )
        try:
            info = await self._get("api").allocate(spec)
            self._owner[info.name] = "api"
            return info
        except ApiAccessError as exc:
            reason = exc
        _log.warning("%s Using the `colab` tool instead. %s", reason, reason.remediation or "")
        try:
            info = await self._get("cli").allocate(spec)
        except CLIMissingError:
            raise reason from None  # the fixable problem is the first one
        self._owner[info.name] = "cli"
        return info

    async def list_sessions(self) -> list[SessionInfo]:
        try:
            return await self._get("api").list_sessions()
        except ApiAccessError as exc:
            _log.info("auto: listing through the cli transport (%s)", exc)
            sessions = await self._get("cli").list_sessions()
        # The tool does not know the names of sessions it did not create, but we do.
        ours = {r.endpoint: r for r in self._state.list_sessions() if r.state is RecordState.ACTIVE}
        return [
            s.model_copy(update={"name": ours[s.endpoint].name, "transport": record.transport})
            if s.endpoint is not None and (record := ours.get(s.endpoint)) is not None
            else s
            for s in sessions
        ]

    async def status(self, name: str) -> SessionInfo | None:
        owner = await self._owner_of(name)
        return await self._get(owner).status(name) if owner is not None else None

    async def execute(
        self,
        name: str,
        code: str,
        *,
        timeout: float | None = None,
        on_output: OutputCallback | None = None,
    ) -> ExecutionResult:
        return await (await self._for(name)).execute(
            name, code, timeout=timeout, on_output=on_output
        )

    async def upload(self, name: str, local_path: Path, remote_path: str) -> None:
        await (await self._for(name)).upload(name, local_path, remote_path)

    async def download(self, name: str, remote_path: str, local_path: Path) -> None:
        await (await self._for(name)).download(name, remote_path, local_path)

    async def stop(self, name: str) -> None:
        if await self._owner_of(name) is None:
            # `sessions` shows runtimes made elsewhere by their endpoint; accept that here.
            try:
                await self._get("api").stop(name)
            except (RuntimeUnavailableError, ApiAccessError):
                raise SessionNotFoundError(f"There is no session named {name!r}.") from None
            return
        await (await self._for(name)).stop(name)
        self._owner.pop(name, None)

    async def aclose(self) -> None:
        for transport in self._built.values():
            await transport.aclose()

    # -- optional operations ------------------------------------------------

    async def keep_alive(self, name: str) -> None:
        await (await self._optional(name, "keep_alive"))(name)

    async def interrupt(self, name: str) -> None:
        await (await self._optional(name, "interrupt"))(name)

    async def attach(self, name: str) -> SessionInfo:
        info: SessionInfo = await (await self._optional(name, "attach"))(name)
        return info

    async def is_live(self, name: str) -> bool:
        """Whether the session's runtime still exists. Raises if that cannot be determined."""
        transport = await self._for(name)
        fn = getattr(transport, "is_live", None)
        if fn is not None:
            live: bool = await fn(name)
            return live
        return await transport.status(name) is not None

    async def gc(
        self,
        *,
        release_orphans: bool = False,
        prune_stale: bool = True,
        only: Collection[str] | None = None,
    ) -> Any:
        """Clean up records for every direct transport; see ``NativeColabTransport.gc``."""
        api: Any = self._get("api")
        report = await api.gc(release_orphans=release_orphans, prune_stale=prune_stale, only=only)
        if any(r.transport == "native" for r in self._state.list_sessions()):
            native: Any = self._get("native")
            other = await native.gc(release_orphans=False, prune_stale=prune_stale)
            report.pruned_records += other.pruned_records
            report.reconcile.live_tracked += other.reconcile.live_tracked
            report.reconcile.stale_sessions += other.reconcile.stale_sessions
        return report

    async def ccu_info(self) -> dict[str, Any]:
        api: Any = self._get("api")
        info: dict[str, Any] = await api.ccu_info()
        return info

    async def runtime_specs(self) -> list[Any]:
        api: Any = self._get("api")
        specs: list[Any] = await api.runtime_specs()
        return specs

    async def subscription(self) -> str:
        api: Any = self._get("api")
        tier: str = await api.subscription()
        return tier


__all__ = ["AutoTransport", "TransportBuilder"]
