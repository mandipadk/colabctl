"""``NativeColabTransport``: the custom, opt-in Colab transport.

Composes the verified ``/tun/m/*`` :class:`ColabBackendClient` with a Jupyter kernel to
implement the full :class:`TransportAdapter` contract: allocate a runtime, run code
(typed Jupyter outputs), transfer files, and tear down. Disabled by default per the
sanctioned-default provider-compatibility posture and offers an alternative to the CLI.

Every allocation is persisted to the
:class:`~colabctl.state.StateStore` (metadata) plus the secret store (the proxy token,
a credential), so a runtime created in one process can be *attached* from another —
``colabctl new`` then later ``exec -s NAME`` now works, ``stop`` never silently
no-ops, and ``gc`` reclaims orphaned assignments. Cold attach reconnects via the
GET-only :meth:`ColabBackendClient.refresh_assignment`, which reconnects to the same
runtime with a fresh token, or a cached token when one is still valid.

The backend client, kernel factory, state store, and secret store are all injected, so
the whole lifecycle is unit-testable with fakes (no network, no real keychain/home).
"""

from __future__ import annotations

import contextlib
import os
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from colabctl.auth.base import AuthProvider
from colabctl.errors import (
    ColabctlError,
    ConfigurationError,
    FileTransferError,
    KeepAliveError,
    KernelError,
    RuntimeUnavailableError,
    SessionNotFoundError,
    TransportError,
)
from colabctl.models import (
    Assignment,
    ExecutionResult,
    MachineShape,
    RuntimeProxyInfo,
    RuntimeSpec,
    SessionInfo,
    SessionStatus,
)
from colabctl.observability import get_logger
from colabctl.secrets.base import SecretStore
from colabctl.state import RecordState, StateStore, StoredSession, utcnow
from colabctl.transport.base import Capabilities, OutputCallback, TransportAdapter
from colabctl.transport.cli.session_file import cli_session_names
from colabctl.transport.native.client import ColabBackendClient
from colabctl.transport.native.contents import ContentsTransfer
from colabctl.transport.native.kernel import (
    KernelProtocol,
    default_kernel_factory,
)

KernelFactory = Callable[[str, str], KernelProtocol]

_log = get_logger("transport.native")

_NATIVE_ENV = "COLABCTL_ENABLE_NATIVE"
#: Reuse a cached proxy token only if it has comfortably more than this left, so a
#: token that would expire mid-use triggers a refresh instead.
_TOKEN_REUSE_MARGIN_S = 120.0
#: Budget for the keep-alive activity ping. Kernel executes queue behind a running
#: cell, so an unbounded ping would block the keep-alive loop for the cell's whole
#: duration. Bound it and let the caller treat timeout as "kernel busy".
_KEEPALIVE_PING_TIMEOUT_S = 30.0


def native_opt_in_enabled() -> bool:
    """True if the custom native transport has been explicitly enabled."""
    return os.environ.get(_NATIVE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def require_native_opt_in() -> None:
    """Raise unless the native transport has been opted into (env or allow_native)."""
    if not native_opt_in_enabled():
        raise ConfigurationError(
            "The custom native /tun/m/* transport is DISABLED BY DEFAULT. To opt in, set "
            f"{_NATIVE_ENV}=1 (or pass allow_native=True) and accept the higher fragility "
            "and provider-compatibility risk."
        )


def _try_default_secrets() -> SecretStore | None:
    """Best-effort secret store for caching proxy tokens (``None`` if unavailable).

    The proxy token is a credential, so when a backing store exists we cache it there
    (never in ``state.json``). If neither an OS keychain nor an encrypted-file passphrase
    is available, we return ``None`` and the attach path simply *refreshes* the token
    from the stored notebook id — so the ``secrets`` extra is an optimization, not a
    requirement, for cross-process attach.
    """
    if os.environ.get("COLABCTL_SECRET_PASSPHRASE"):
        with contextlib.suppress(Exception):
            from colabctl.secrets import EncryptedFileSecretStore

            return EncryptedFileSecretStore()
        return None
    with contextlib.suppress(Exception):
        import keyring  # noqa: F401  (probe: only use the keychain if it imports)

        from colabctl.secrets import KeyringSecretStore

        return KeyringSecretStore()
    return None


def _absolute(remote_path: str) -> str:
    """Resolve a relative remote path the way the runtime's own code would.

    Code on Colab runs in ``/content`` while the file API is rooted at ``/``, so a bare
    ``data.csv`` would land where no script looks for it. ``content/data.csv`` is kept as the
    long-standing spelling of ``/content/data.csv``.
    """
    if remote_path.startswith(("/", "content/")):
        return remote_path
    return f"/content/{remote_path.removeprefix('./')}"


@dataclass
class _Session:
    info: SessionInfo
    assignment: Assignment
    notebook_id: uuid.UUID | None = None
    kernel: KernelProtocol | None = None
    proxy_deadline: float | None = None  # time.time() when the proxy token expires


class ReconcileReport(BaseModel):
    """The diff between the server's live assignments and our local records."""

    orphan_endpoints: list[str] = []  # live on the server, and nothing we know of uses it
    #: Live runtimes that belong to someone else we can name, as ``{endpoint: owner}``: a
    #: session of Google's ``colab`` CLI, or one made through another colabctl transport.
    foreign: dict[str, str] = {}
    stale_sessions: list[str] = []  # active records whose runtime is gone
    live_tracked: list[str] = []  # endpoints both live on the server and tracked locally


class GcReport(BaseModel):
    """What :meth:`NativeColabTransport.gc` found and did."""

    reconcile: ReconcileReport
    released_orphans: list[str] = []
    pruned_records: list[str] = []


class NativeColabTransport(TransportAdapter):
    """Drive Colab through colabctl's own backend client + kernel, with durable state."""

    name = "native"

    def __init__(
        self,
        *,
        client: ColabBackendClient,
        kernel_factory: KernelFactory = default_kernel_factory,
        state: StateStore | None = None,
        secrets: SecretStore | None = None,
        account: str = "adc-default",
        authuser: int = 0,
        _owned_http: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client
        self._kernel_factory = kernel_factory
        self._owned_http = _owned_http
        self._contents = ContentsTransfer(client)
        self._sessions: dict[str, _Session] = {}
        self._state = state if state is not None else StateStore()
        self._secrets = secrets if secrets is not None else _try_default_secrets()
        self._account = account
        self._authuser = authuser

    @classmethod
    def create(
        cls,
        auth: AuthProvider,
        *,
        kernel_factory: KernelFactory = default_kernel_factory,
        timeout: float = 60.0,
        allow_native: bool = False,
        state: StateStore | None = None,
        secrets: SecretStore | None = None,
        account: str = "adc-default",
    ) -> NativeColabTransport:
        """Build a transport with a real HTTP client bound to ``auth``.

        Opt-in gated: requires ``allow_native=True`` or ``COLABCTL_ENABLE_NATIVE=1``
        (the custom path is disabled by default).
        """
        if not allow_native:
            require_native_opt_in()
        http = httpx.AsyncClient(timeout=timeout)
        client = ColabBackendClient(http, token_provider=auth.as_token_callable())
        return cls(
            client=client,
            kernel_factory=kernel_factory,
            state=state,
            secrets=secrets,
            account=account,
            _owned_http=http,
        )

    # -- contract -----------------------------------------------------------

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(
            name=self.name,
            interactive=True,
            streaming_output=True,  # incremental via kernel execute_interactive output_hook
            headless=True,
            selectable_accelerator=True,
            keepalive=True,
            file_transfer=True,
            notebook_execution=False,
            self_release=True,
            caveats=[
                "Custom /tun/m/* transport; opt-in and disabled by default.",
                "keep_alive() uses the tunnel keep-alive ping from google-colab-cli: "
                "GET /tun/m/<endpoint>/keep-alive/?authuser=0 with X-Colab-Tunnel: Google. "
                "It is headless, uses token authentication, and needs no kernel. It falls "
                "back to a kernel-activity ping if the tunnel ping is unavailable. Colab's "
                "runtime limits still apply, so long jobs need application checkpoints.",
                "The legacy RuntimeService keep-alive RPC stays unusable under token auth "
                "(401/403); the tunnel ping above is the working path.",
                "File transfer uses the Jupyter contents/files REST API over the runtime "
                "proxy (chunked upload, ranged download); no kernel message-size ceiling.",
            ],
        )

    async def allocate(self, spec: RuntimeSpec) -> SessionInfo:
        if spec.name is not None:
            await self._refuse_duplicate(spec.name)
        # Generate the notebook id ourselves (instead of letting the client mint and
        # discard one) so we can persist it — it is the seed for reattach + refresh.
        notebook_id = uuid.uuid4()
        extra: dict[str, Any] = {}
        if spec.machine_shape is not MachineShape.STANDARD:
            extra["machine_shape"] = spec.machine_shape
        if spec.runtime_version is not None:
            extra["runtime_version"] = spec.runtime_version
        assignment = await self._client.assign(
            accelerator=spec.accelerator, notebook_id=notebook_id, **extra
        )
        name = spec.name or assignment.endpoint
        info = self._info(name, assignment, SessionStatus.IDLE)
        self._sessions[name] = _Session(
            info=info,
            assignment=assignment,
            notebook_id=notebook_id,
            proxy_deadline=self._deadline(assignment),
        )
        self._persist(name, notebook_id, assignment)
        return info

    async def _refuse_duplicate(self, name: str) -> None:
        """Reusing a live session's name would orphan its runtime, so refuse."""
        record = self._state.get_session(name)
        if record is None or record.state is not RecordState.ACTIVE:
            return
        if any(a.endpoint == record.endpoint for a in await self._client.list_assignments()):
            raise ConfigurationError(
                f"A session named {name!r} is already running. Use it with "
                f"`colabctl exec -s {name}`, or stop it first with `colabctl stop {name}`."
            )

    def _info(self, name: str, a: Assignment, status: SessionStatus) -> SessionInfo:
        return SessionInfo(
            name=name,
            endpoint=a.endpoint,
            accelerator=a.accelerator,
            variant=a.variant,
            machine_shape=a.machine_shape,
            status=status,
            transport=self.name,
        )

    async def attach(self, name: str) -> SessionInfo:
        """Reconnect to a session created (possibly by another process) and recorded.

        Loads the persisted record, reconnects (cached token if still valid, else a
        GET-only refresh that mints a fresh one and verifies the runtime still exists),
        and returns its :class:`SessionInfo`. Raises :class:`RuntimeUnavailableError`
        if there is no active record or the runtime was reclaimed.
        """
        return (await self._ensure(name)).info

    async def refresh_token(self, name: str) -> bool:
        """Refresh the runtime-proxy token in place for a session (no disruptive re-assign).

        Uses the GET-only refresh primitive (same runtime, fresh token), so a
        long session's credential is renewed without tearing down the runtime or kernel.
        The live kernel keeps its existing connection; the fresh token is what subsequent
        reconnects and REST transfers use. Returns ``False`` if there is no notebook id to
        refresh from.
        """
        sess = await self._ensure(name)
        if sess.notebook_id is None:
            return False
        fresh = await self._client.refresh_assignment(
            sess.notebook_id, accelerator=sess.assignment.accelerator
        )
        sess.assignment = fresh
        sess.proxy_deadline = self._deadline(fresh)
        self._persist(name, sess.notebook_id, fresh)
        return True

    def seconds_until_proxy_expiry(self, name: str) -> float | None:
        """Seconds until this session's runtime-proxy token expires (None if unknown).

        Consults the in-memory deadline first, then the persisted wall-clock expiry, so
        a lifecycle manager can refresh/re-assign before the credential dies even across
        processes. See :meth:`ColabBackendClient.refresh_assignment` for the
        non-disruptive refresh operation.
        """
        sess = self._sessions.get(name)
        if sess is not None and sess.proxy_deadline is not None:
            return sess.proxy_deadline - time.time()
        record = self._state.get_session(name)
        if record is not None:
            return record.proxy_token_seconds_remaining()
        return None

    async def list_sessions(self) -> list[SessionInfo]:
        """List runtimes the server reports live, recovering their friendly names.

        Server truth (``/tun/m/assignments``) is the source of liveness; names are
        recovered from in-memory and persisted records (falling back to the endpoint),
        so a runtime shows under the name you gave it even from a fresh process.
        """
        assignments = await self._client.list_assignments()
        ours = {s.assignment.endpoint: (s.info.name, self.name) for s in self._sessions.values()}
        records = {
            r.endpoint: (r.name, r.transport)
            for r in self._state.list_sessions()
            if r.state is RecordState.ACTIVE
        }
        cli = {endpoint: (name, "cli") for endpoint, name in cli_session_names().items()}
        owners = {**cli, **records, **ours}
        sessions: list[SessionInfo] = []
        for a in assignments:
            name, transport = owners.get(a.endpoint, (a.endpoint, None))
            info = self._info(name, a, SessionStatus.UNKNOWN)
            sessions.append(info.model_copy(update={"transport": transport}))
        return sessions

    async def status(self, name: str) -> SessionInfo | None:
        """The session with its live kernel state, or ``None`` if it is not running."""
        if name not in self._sessions:
            record = self._state.get_session(name)
            if (
                record is None
                or record.transport != self.name
                or record.state is not RecordState.ACTIVE
            ):
                return None
        # A released machine answers for a little while longer, so its kernels alone prove nothing.
        if not await self.is_live(name):
            return None
        try:
            url, token = await self._proxy(name)
            kernels = await self._client.list_kernels(url, proxy_token=token)
        except RuntimeUnavailableError:
            return None
        except (TransportError, FileTransferError) as exc:
            _log.info("native: could not read kernel state for %s: %s", name, exc)
            state = SessionStatus.UNKNOWN
        else:
            busy = any(k.get("execution_state") == "busy" for k in kernels)
            state = SessionStatus.BUSY if busy else SessionStatus.IDLE
        sess = await self._ensure(name)
        sess.info = sess.info.model_copy(update={"status": state})
        return sess.info

    async def execute(
        self,
        name: str,
        code: str,
        *,
        timeout: float | None = None,
        on_output: OutputCallback | None = None,
    ) -> ExecutionResult:
        kernel = await self._kernel(name)
        return await kernel.execute(code, timeout=timeout, on_output=on_output)

    async def upload(self, name: str, local_path: Path, remote_path: str) -> None:
        proxy_url, proxy_token = await self._proxy(name)
        await self._contents.upload(
            proxy_url,
            proxy_token,
            local_path,
            _absolute(remote_path),
            renew=lambda: self._proxy(name),
        )

    async def download(self, name: str, remote_path: str, local_path: Path) -> None:
        proxy_url, proxy_token = await self._proxy(name)
        await self._contents.download(
            proxy_url,
            proxy_token,
            _absolute(remote_path),
            local_path,
            renew=lambda: self._proxy(name),
        )

    async def stop(self, name: str) -> None:
        """Release the runtime and forget it — never a silent no-op (the v0.2 leak bug).

        Resolves the endpoint from in-memory state, the persisted record, or (if the
        caller passed a raw endpoint) the live server list. If nothing matches, raises
        :class:`RuntimeUnavailableError` instead of pretending to have stopped something.
        The local record/token are removed only once release is confirmed.
        """
        sess = self._sessions.get(name)
        endpoint = sess.assignment.endpoint if sess is not None else None
        record = self._state.get_session(name)
        if endpoint is None and record is not None:
            endpoint = record.endpoint
        if endpoint is None:
            # Unknown locally — accept a raw endpoint only if it is actually live.
            if not any(a.endpoint == name for a in await self._client.list_assignments()):
                raise RuntimeUnavailableError(f"No such native session to stop: {name!r}")
            endpoint = name
        await self._release(endpoint)
        # Only now: if the release failed, the session must still be there to stop again.
        self._sessions.pop(name, None)
        if sess is not None and sess.kernel is not None:
            with contextlib.suppress(Exception):
                await sess.kernel.stop()
        self._delete_token(name)
        self._state.delete_session(name)

    async def keep_alive(self, name: str) -> None:
        """Keep the runtime's lease alive.

        Primary path: the **tunnel keep-alive ping** (the google-colab-cli recipe) — it
        works at the tunnel level under ordinary token auth, needs no kernel, and does not
        queue behind a running cell. Falls back to a best-effort kernel-activity ping when
        the endpoint isn't known locally or the tunnel ping is rejected. The legacy
        RuntimeService RPC is unusable under token authentication.

        The capability reports that the transport can send keep-alive activity, not that a
        runtime will remain allocated indefinitely. The ping is time-bounded so the
        keep-alive loop never blocks behind a busy kernel.
        """
        endpoint = self._endpoint_for(name)
        if endpoint is not None:
            try:
                await self._client.tunnel_keep_alive(endpoint)
                return
            except (KeepAliveError, httpx.HTTPError) as exc:
                _log.debug(
                    "native keep_alive: tunnel ping for %s failed (%s); "
                    "falling back to kernel activity",
                    name,
                    exc,
                )
        kernel = await self._kernel(name)
        ping = getattr(kernel, "ping", None)
        if ping is not None:  # never interrupts code that is running
            await ping(timeout=_KEEPALIVE_PING_TIMEOUT_S)
        else:
            await kernel.execute("None", timeout=_KEEPALIVE_PING_TIMEOUT_S)

    def _endpoint_for(self, name: str) -> str | None:
        record = self._state.get_session(name)
        return record.endpoint if record is not None else None

    async def is_live(self, name: str) -> bool | None:
        """Whether this session's runtime is still assigned server-side.

        ``True``/``False`` from the live ``/tun/m/assignments`` list; ``None`` when the
        endpoint cannot be resolved (no in-memory session and no stored record). The
        lifecycle manager uses this to distinguish *reclaimed* from a transient
        transport interruption before destroying a warm runtime.
        """
        sess = self._sessions.get(name)
        endpoint = sess.assignment.endpoint if sess is not None else None
        if endpoint is None:
            record = self._state.get_session(name)
            if record is not None and record.transport == self.name:
                endpoint = record.endpoint
        if endpoint is None:
            return None
        return any(a.endpoint == endpoint for a in await self._client.list_assignments())

    async def interrupt(self, name: str) -> None:
        """Interrupt the running cell on this session's kernel through REST.

        Lets an agent stop a runaway computation without killing the whole runtime
        (which the v0.2 transport could only do), including code another process started.
        """
        sess = await self._ensure(name)
        # The recorded kernel is the one the code is running on, whichever process started it.
        kernel_id = sess.kernel.kernel_id if sess.kernel is not None else None
        if kernel_id is None:
            record = self._state.get_session(name)
            kernel_id = record.kernel_id if record is not None else None
        if kernel_id is None:
            raise KernelError(f"Nothing has been run on session {name!r} yet.")
        url, token = await self._proxy(name)
        await self._client.interrupt_kernel(url, kernel_id, proxy_token=token)

    async def reconnect(self, name: str) -> None:
        """Re-dial this session's kernel after a dropped websocket (keeps in-kernel state).

        No-op if no kernel is connected yet. The server-side kernel survives a websocket
        drop, so this restores the connection without losing state; only
        idempotent work should be re-issued afterward.
        """
        sess = await self._ensure(name)
        if sess.kernel is not None:
            await sess.kernel.reconnect()

    async def ccu_info(self) -> object | None:
        """Best-effort compute-unit balance/usage from the backend (raw, undocumented shape).

        Surfaced by ``colabctl quota`` so a Colab Pro user can see their compute-unit
        standing before allocating an expensive accelerator.
        """
        return await self._client.ccu_info()

    async def reconcile(self) -> ReconcileReport:
        """Diff live server assignments against local records (no mutation)."""
        live = {a.endpoint for a in await self._client.list_assignments()}
        foreign = {
            endpoint: f"colab CLI session {name!r}"
            for endpoint, name in cli_session_names().items()
        }
        foreign |= {
            r.endpoint: f"{r.transport} session {r.name!r}"
            for r in self._state.list_sessions()
            if r.transport != self.name and r.state is RecordState.ACTIVE
        }
        active = {
            r.endpoint: r.name
            for r in self._state.list_sessions()
            if r.transport == self.name and r.state is RecordState.ACTIVE
        }
        return ReconcileReport(
            orphan_endpoints=sorted(live - set(active) - set(foreign)),
            foreign={
                ep: owner for ep, owner in sorted(foreign.items()) if ep in live - set(active)
            },
            stale_sessions=sorted(name for ep, name in active.items() if ep not in live),
            live_tracked=sorted(live & set(active)),
        )

    async def gc(
        self,
        *,
        release_orphans: bool = False,
        prune_stale: bool = True,
        only: Collection[str] | None = None,
    ) -> GcReport:
        """Reconcile and optionally clean up: release orphan runtimes, prune dead records.

        ``release_orphans`` unassigns server-side runtimes that nothing we know of is using.
        That can include a notebook open in a browser, which leaves no local trace, so ask
        before passing it, and pass what was agreed to as ``only``: others may have started since.
        Runtimes of other known tools are never touched. ``prune_stale`` drops
        local records whose runtime is gone. Default is the safe, non-destructive path
        (prune dead records only); the CLI surfaces ``--release-orphans`` explicitly.
        """
        report = await self.reconcile()
        released: list[str] = []
        if release_orphans:
            for endpoint in report.orphan_endpoints:
                if only is not None and endpoint not in only:
                    continue
                try:
                    await self._release(endpoint)
                    released.append(endpoint)
                except TransportError as exc:
                    _log.warning("native gc: could not release orphan %s: %s", endpoint, exc)
        pruned: list[str] = []
        if prune_stale:
            for stale in report.stale_sessions:
                self._sessions.pop(stale, None)
                self._delete_token(stale)
                self._state.delete_session(stale)
                pruned.append(stale)
        return GcReport(reconcile=report, released_orphans=released, pruned_records=pruned)

    async def aclose(self) -> None:
        for sess in list(self._sessions.values()):
            if sess.kernel is not None:
                with contextlib.suppress(Exception):
                    await sess.kernel.stop()
        self._sessions.clear()
        if self._owned_http is not None:
            await self._owned_http.aclose()

    # -- internals ----------------------------------------------------------

    @staticmethod
    def _deadline(assignment: Assignment) -> float | None:
        rpi = assignment.runtime_proxy_info
        if rpi is not None and rpi.token_expires_in_seconds:
            # Not the monotonic clock: that one stops while a laptop sleeps.
            return time.time() + rpi.token_expires_in_seconds
        return None

    async def _ensure(self, name: str) -> _Session:
        """Return the live in-memory session, attaching it from the store if needed."""
        sess = self._sessions.get(name)
        if sess is not None:
            return sess
        record = self._state.get_session(name)
        if record is None:
            raise SessionNotFoundError(f"No such {self.name} session: {name!r}")
        if record.transport != self.name:
            raise ConfigurationError(
                f"Session {name!r} was created with the {record.transport!r} transport. Use "
                f"`-t {record.transport}`, or leave `-t` out to have it chosen for you."
            )
        if record.state is not RecordState.ACTIVE:
            raise RuntimeUnavailableError(f"Session {name!r} was terminated.")
        sess = await self._attach_from_record(record)
        self._sessions[name] = sess
        return sess

    async def _attach_from_record(self, record: StoredSession) -> _Session:
        notebook_id = uuid.UUID(record.notebook_id)
        cached = self._load_token(record.name)
        if (
            cached
            and record.proxy_url
            and not record.proxy_token_expired(margin=_TOKEN_REUSE_MARGIN_S)
        ):
            # Fast path: reuse the cached, comfortably-unexpired token. Liveness is
            # verified lazily on first execute — a dead runtime surfaces as
            # RuntimeUnavailableError, which the lifecycle manager re-assigns around.
            remaining = record.proxy_token_seconds_remaining() or 0.0
            assignment = Assignment(
                endpoint=record.endpoint,
                accelerator=record.accelerator,
                variant=record.variant,
                machine_shape=record.machine_shape,
                runtime_proxy_info=RuntimeProxyInfo(
                    token=cached, token_expires_in_seconds=int(remaining), url=record.proxy_url
                ),
            )
        else:
            # Refresh: GET-only reattach mints a fresh token and confirms the runtime is
            # still live (raises RuntimeUnavailableError if it was reclaimed).
            assignment = await self._client.refresh_assignment(
                notebook_id, accelerator=record.accelerator
            )
            self._persist(record.name, notebook_id, assignment)
        info = self._info(record.name, assignment, SessionStatus.UNKNOWN)
        return _Session(
            info=info,
            assignment=assignment,
            notebook_id=notebook_id,
            proxy_deadline=self._deadline(assignment),
        )

    async def _proxy(self, name: str) -> tuple[str, str]:
        """The (proxy_url, proxy_token) for a session, renewed when close to expiring."""
        sess = await self._ensure(name)
        remaining = None if sess.proxy_deadline is None else sess.proxy_deadline - time.time()
        if remaining is not None and remaining < _TOKEN_REUSE_MARGIN_S:
            await self.refresh_token(name)
        rpi = sess.assignment.runtime_proxy_info
        if rpi is None:
            raise FileTransferError(
                f"Session {name!r} has no runtime proxy info; cannot transfer files."
            )
        return rpi.url, rpi.token

    async def _fresh_proxy(self, name: str) -> tuple[str, str]:
        """New credentials, which also proves the runtime still exists.

        Raises :class:`RuntimeUnavailableError` if it does not.
        """
        await self.refresh_token(name)
        return await self._proxy(name)

    async def _kernel(self, name: str) -> KernelProtocol:
        sess = await self._ensure(name)
        if sess.kernel is None:
            if sess.assignment.runtime_proxy_info is None:
                raise RuntimeUnavailableError(
                    f"Session {name!r} has no runtime proxy info; cannot connect kernel."
                )
            try:
                kernel = await self._connect_kernel(name, *await self._proxy(name))
            except (RuntimeUnavailableError, ConfigurationError):
                raise
            except Exception as exc:
                # A cached token hides whether the runtime is still there. Asking for a new
                # one settles it: this raises RuntimeUnavailableError if it was reclaimed.
                _log.info("native: kernel connection for %s failed (%s); refreshing", name, exc)
                credentials = await self._fresh_proxy(name)
                try:
                    kernel = await self._connect_kernel(name, *credentials)
                except Exception as again:
                    detail = str(again) if isinstance(again, ColabctlError) else ""
                    raise TransportError(
                        f"Could not connect to the kernel of session {name!r}: "
                        f"{detail or type(again).__name__}"
                    ) from again
            sess.kernel = kernel
            self._remember_kernel(name, kernel.kernel_id)
        return sess.kernel

    async def _connect_kernel(self, name: str, url: str, token: str) -> KernelProtocol:
        kernel = self._kernel_factory(url, token)
        bind = getattr(kernel, "bind", None)
        if bind is not None:
            record = self._state.get_session(name)
            bind(
                kernel_id=record.kernel_id if record is not None else None,
                refresh=lambda: self._fresh_proxy(name),
            )
        await kernel.start()
        return kernel

    def _remember_kernel(self, name: str, kernel_id: str | None) -> None:
        record = self._state.get_session(name)
        if record is not None and kernel_id is not None and record.kernel_id != kernel_id:
            self._state.put_session(record.model_copy(update={"kernel_id": kernel_id}))

    async def _release(self, endpoint: str) -> None:
        """Unassign a runtime, confirming it is gone before declaring success.

        Avoids both a false error when the runtime was already reclaimed and a silent
        leak when it is still live: on unassign failure we re-check the server list and
        only swallow the error if the endpoint is genuinely gone.
        """
        try:
            await self._client.unassign(endpoint)
        except TransportError:
            if any(a.endpoint == endpoint for a in await self._client.list_assignments()):
                raise
            _log.info(
                "native: unassign(%s) failed but runtime is gone; treated as released", endpoint
            )

    # -- persistence helpers ------------------------------------------------

    def _persist(self, name: str, notebook_id: uuid.UUID, assignment: Assignment) -> None:
        rpi = assignment.runtime_proxy_info
        token_ref = self._save_token(name, rpi.token) if rpi is not None else None
        expires_at = None
        if rpi is not None and rpi.token_expires_in_seconds:
            expires_at = utcnow() + timedelta(seconds=rpi.token_expires_in_seconds)
        previous = self._state.get_session(name)
        same_runtime = previous is not None and previous.endpoint == assignment.endpoint
        self._state.put_session(
            StoredSession(
                name=name,
                transport=self.name,
                notebook_id=str(notebook_id),
                endpoint=assignment.endpoint,
                proxy_url=rpi.url if rpi is not None else None,
                proxy_token_ref=token_ref,
                proxy_token_expires_at=expires_at,
                accelerator=assignment.accelerator,
                variant=assignment.variant,
                machine_shape=assignment.machine_shape,
                kernel_id=previous.kernel_id if previous and same_runtime else None,
                created_at=previous.created_at if previous and same_runtime else utcnow(),
                account=self._account,
                authuser=self._authuser,
            )
        )

    def _token_key(self, name: str) -> str:
        return f"{self.name}-proxy:{self._account}:{name}"

    def _save_token(self, name: str, token: str) -> str | None:
        if self._secrets is None:
            return None
        key = self._token_key(name)
        try:
            self._secrets.set(key, token)
            return key
        except Exception as exc:  # optional cache — never fail allocation on it
            _log.warning("native: could not cache proxy token in secret store: %s", exc)
            return None

    def _load_token(self, name: str) -> str | None:
        if self._secrets is None:
            return None
        try:
            return self._secrets.get(self._token_key(name))
        except Exception as exc:
            _log.warning("native: could not read cached proxy token: %s", exc)
            return None

    def _delete_token(self, name: str) -> None:
        if self._secrets is None:
            return
        with contextlib.suppress(Exception):
            self._secrets.delete(self._token_key(name))
