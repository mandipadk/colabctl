"""``DetachedColabBackend`` for cross-process Colab jobs.

The durable counterpart to the synchronous :class:`~colabctl.backends.colab.ColabBackend`:
``submit`` allocates a runtime, launches the work as a **detached supervised process**
(see :mod:`colabctl.jobs`), persists a :class:`~colabctl.state.StoredJob`, and returns —
leaving the runtime running. ``status``/``logs``/``result``/``cancel`` then work from
**any process** by reading the record and reattaching the session through the custom transport.

It deliberately does **not** release the runtime on completion: the job's logs live on
the VM, and the runtime is a reusable resource. Teardown is the caller's explicit act
(``colabctl stop`` / ``gc``). The synchronous ``ColabBackend`` (allocate→run→release) is
kept untouched for the fire-and-forget ``run_job`` path.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from filelock import Timeout as LockTimeout

from colabctl.allocation import DEFAULT_MAX_ATTEMPTS, AllocationGate
from colabctl.autostop import check_limits, set_autostop
from colabctl.backends.base import (
    Backend,
    BackendCapabilities,
    JobInfo,
    JobResult,
    JobSpec,
    JobState,
)
from colabctl.backends.colab import SANCTIONED_POSTURE, allocate_for
from colabctl.errors import (
    AllocationError,
    ColabctlError,
    ConfigurationError,
    JobError,
    RuntimeUnavailableError,
)
from colabctl.fsutil import FileLock
from colabctl.jobs.codes import DEFAULT_JOBS_ROOT
from colabctl.jobs.runtime import KernelJobRuntime, LaunchResult, job_state_from
from colabctl.models import SessionInfo
from colabctl.observability import correlation_context, get_logger
from colabctl.state import AuditEvent, JobEvent, StateStore, StoredJob, utcnow
from colabctl.transport.base import TransportAdapter

_log = get_logger("jobs.backend")


@dataclass
class JobGcReport:
    """What a ``gc_jobs`` pass did: which records it reconciled to LOST and which it pruned."""

    reconciled: list[str] = field(default_factory=list)  # marked LOST (their runtime is gone)
    pruned: list[str] = field(default_factory=list)  # terminal records deleted past the TTL


_LOG_CHUNK = 65536
#: Clock differences and slow starts to allow for when a runtime may have released itself.
_RELEASE_MARGIN_S = 60
#: How often a waiting client records that the job is still running.
_NOTE_RUNNING_EVERY_S = 60
#: How much of a finished job's log is kept in the local record.
_FINAL_LOG_MAX = 1_000_000


class _ResumeInProgress(JobError):
    """Another colabctl process is already restarting this job."""


class DetachedColabBackend(Backend):
    """Submit detached jobs to Colab and manage them durably across processes."""

    name = "colab"

    def __init__(
        self,
        transport: TransportAdapter,
        *,
        state: StateStore | None = None,
        root: str = DEFAULT_JOBS_ROOT,
        poll_interval: float = 2.0,
        max_incarnations: int = DEFAULT_MAX_ATTEMPTS,
        gate: AllocationGate | None = None,
    ) -> None:
        self._transport = transport
        self._state = state if state is not None else StateStore()
        self._runtime = KernelJobRuntime(transport, root=root)
        self._poll_interval = poll_interval
        self._max_incarnations = max_incarnations
        self._gate = gate if gate is not None else AllocationGate()

    @classmethod
    def create(
        cls,
        *,
        auth_mode: str = "adc",
        allow_native: bool = False,
        transport_name: str | None = None,
        state: StateStore | None = None,
        root: str = DEFAULT_JOBS_ROOT,
        poll_interval: float = 2.0,
    ) -> DetachedColabBackend:
        """Build over the chosen transport (default: whichever suits each session).

        The state store is shared between the transport (session records) and this
        backend (job records) so both halves of a reattach resolve from one file.
        """
        from colabctl.auth import ADCAuthProvider
        from colabctl.sdk.client import ColabClient, default_transport_name
        from colabctl.transport.api import ColabApiTransport
        from colabctl.transport.auto import AutoTransport
        from colabctl.transport.native import NativeColabTransport

        shared = state if state is not None else StateStore()

        def build(name: str) -> TransportAdapter:
            if name == "api":
                return ColabApiTransport.create(ADCAuthProvider(), state=shared)
            if name == "native":
                return NativeColabTransport.create(
                    ADCAuthProvider(), allow_native=allow_native, state=shared
                )
            return ColabClient(transport_name=name, auth_mode=auth_mode).transport

        chosen = (transport_name or default_transport_name()).lower()
        if chosen == "auto" and auth_mode != "adc":
            chosen = "cli"  # only the `colab` tool has other ways to log in
        transport = AutoTransport(build, state=shared) if chosen == "auto" else build(chosen)
        return cls(transport, state=shared, root=root, poll_interval=poll_interval)

    @property
    def capabilities(self) -> BackendCapabilities:
        caps = self._transport.capabilities
        return BackendCapabilities(
            name=self.name,
            accelerators=["T4", "L4", "G4", "A100", "H100"],
            interactive=caps.interactive,
            streaming_logs=True,  # logs spool on the VM; we tail them by offset
            persistent=True,  # jobs survive the submitting process (state store)
            requires_account=True,
            tos_posture=SANCTIONED_POSTURE.get(self._transport.name, "gray-area"),
            notes=[
                f"detached jobs via the {self._transport.name!r} transport",
                "The runtime is left running after a job completes (its logs live on "
                "it); release it with `colabctl stop` / `gc` when done.",
                *caps.caveats,
            ],
        )

    # -- Backend contract ---------------------------------------------------

    @staticmethod
    def _local_env(names: list[str]) -> dict[str, str]:
        missing = [n for n in names if n not in os.environ]
        if missing:
            raise ConfigurationError(
                f"The job needs {', '.join(missing)} from this machine's environment, and it is "
                "not set here."
            )
        return {n: os.environ[n] for n in names}

    def _apply_tracking(
        self,
        track: str | None,
        job_id: str,
        *,
        base_env: dict[str, str],
        base_reqs: list[str],
        code: str,
    ) -> tuple[dict[str, str], str, list[str]]:
        """Resolve tracking env (creds from the secret store — re-resolved per launch, never
        persisted), wrap the script with the autolog preamble/postamble, and add the lib."""
        env = dict(base_env or {})
        reqs = list(base_reqs or [])
        if track:
            from colabctl.secrets import default_secret_store
            from colabctl.tracking import (
                requirements_for,
                resolve_tracking_env,
                tracking_postamble,
                tracking_preamble,
            )

            env.update(resolve_tracking_env(track, job_id, secret_get=default_secret_store().get))
            reqs += requirements_for(track)
            code = f"{tracking_preamble(track)}\n{code}\n{tracking_postamble(track)}"
        return env, code, reqs

    async def submit(self, spec: JobSpec) -> JobInfo:
        job_id = f"colab-{uuid.uuid4().hex[:10]}"
        # Everything that can fail without a runtime comes first.
        check_limits(idle=spec.idle_timeout, max_lifetime=spec.max_lifetime)
        env, script, reqs = self._apply_tracking(
            spec.track,
            job_id,
            base_env={**spec.env, **self._local_env(spec.env_passthrough)},
            base_reqs=list(spec.requirements),
            code=spec.resolved_code(),
        )
        session, launched = await self._allocate_and_launch(
            spec, job_id, script=script, requirements=reqs, env=env
        )
        self._state.put_job(
            StoredJob(
                id=job_id,
                session_name=session.name,
                backend=self.name,
                state=JobState.RUNNING,
                accelerator=spec.accelerator,
                fallback_accelerators=list(spec.fallback_accelerators),
                wait=spec.wait,
                high_mem=spec.high_mem,
                idle_timeout=spec.idle_timeout,
                max_lifetime=spec.max_lifetime,
                requirements=list(spec.requirements),
                code=spec.resolved_code(),
                timeout=spec.timeout,
                resumable=spec.resumable,
                env=dict(spec.env or {}),
                env_passthrough=list(spec.env_passthrough),
                track=spec.track,
                max_incarnations=self._max_incarnations,
                remote_dir=launched.remote_dir,
                pid=launched.pid,
                events=[
                    JobEvent(
                        from_state=JobState.PENDING,
                        to_state=JobState.RUNNING,
                        incarnation=1,
                        reason="submitted",
                    )
                ],
            )
        )
        self._state.record_audit(
            AuditEvent(
                action="submit",
                backend=self.name,
                accelerator=spec.accelerator,
                job_id=job_id,
                session_id=session.name,
                incarnation=1,
                detail="detached job submitted" + (" (resumable)" if spec.resumable else ""),
            )
        )
        return JobInfo(
            id=job_id,
            backend=self.name,
            state=JobState.RUNNING,
            accelerator=session.accelerator,
            detail=f"detached on {session.name}",
        )

    async def _allocate_and_launch(
        self,
        spec: JobSpec,
        job_id: str,
        *,
        script: str,
        requirements: list[str],
        env: dict[str, str],
    ) -> tuple[SessionInfo, LaunchResult]:
        """Get a runtime and start the job on it, releasing the runtime if that fails."""
        session = await allocate_for(self._transport, spec)
        try:
            launched = await self._runtime.launch(
                session.name,
                job_id,
                script=script,
                requirements=requirements,
                timeout=spec.timeout,
                env=env,
            )
            if spec.idle_timeout or spec.max_lifetime:
                try:
                    await set_autostop(
                        self._transport,
                        session.name,
                        idle=spec.idle_timeout,
                        max_lifetime=spec.max_lifetime,
                    )
                except ColabctlError as exc:  # the job is running; that matters more
                    _log.warning(
                        "job %s: its runtime will NOT release itself (%s); when the job is done, "
                        "run `colabctl stop %s`",
                        job_id,
                        exc,
                        session.name,
                    )
        except BaseException:
            # Nobody has the job id yet, so nobody could find and stop this runtime.
            with contextlib.suppress(Exception):
                await self._transport.stop(session.name)
            raise
        return session, launched

    async def status(self, job_id: str) -> JobInfo:
        job = self._require(job_id)
        if job.state.is_terminal:
            # Settled. Asking the runtime again could only fail, or, for a resumable job whose
            # runtime has since gone, run finished work a second time.
            return JobInfo(
                id=job_id,
                backend=self.name,
                state=job.state,
                accelerator=job.accelerator,
                detail=(
                    self._lost_message(job)
                    if job.state is JobState.LOST
                    else f"finished on {job.session_name}"
                ),
            )
        try:
            snapshot = await self._poll_or_resume(job)
        except _ResumeInProgress as exc:
            return JobInfo(
                id=job_id,
                backend=self.name,
                state=JobState.PENDING,
                accelerator=job.accelerator,
                detail=str(exc),
            )
        if job.state is JobState.LOST:
            return await self.status(job_id)
        state = job_state_from(snapshot)
        self._persist_state(
            job, state, snapshot.get("exit_code"), reason=self._terminal_reason(snapshot, state)
        )
        if state.is_terminal:
            await self._save_final_log(job)
        return JobInfo(
            id=job_id,
            backend=self.name,
            state=state,
            accelerator=job.accelerator,
            detail=f"on {job.session_name}",
        )

    async def logs(self, job_id: str) -> str:
        """Full log so far — prior incarnations (stitched, with boundary markers) followed by
        the current runtime's live log. Use :meth:`log_tail` to follow the current runtime."""
        job = self._require(job_id)
        if job.final_log is not None:
            return job.final_log
        data, _ = await self._drain(job, offset=0)
        return job.archived_log + data.decode(errors="replace")

    async def _save_final_log(self, job: StoredJob) -> None:
        """Keep a finished job's log locally: its runtime will not be around for long."""
        if job.final_log is not None or job.state is JobState.LOST:
            return
        try:
            data, end = await self._drain(job, offset=0)
        except ColabctlError as exc:
            _log.warning("job %s: could not save its log locally: %s", job.id, exc)
            return
        text = job.archived_log + data.decode(errors="replace")
        if len(text) > _FINAL_LOG_MAX:
            text = (
                f"[colabctl] earlier output not kept; showing the last {_FINAL_LOG_MAX} "
                f"characters\n{text[-_FINAL_LOG_MAX:]}"
            )
        job.final_log, job.final_log_end = text, end
        self._state.put_job(job)

    async def log_tail(self, job_id: str, *, offset: int | None = None) -> tuple[str, int]:
        """Incremental log read from ``offset`` (default: the persisted one), persisting the offset.

        This is what ``--follow`` uses: the client keeps the offset, so a disconnect or
        a fresh process resumes exactly where it left off.
        """
        job = self._require(job_id)
        start = job.log_offset if offset is None else offset
        if job.final_log is not None:
            text, job.log_offset = self._saved_tail(job, start)
            self._state.put_job(job)
            return text, job.log_offset
        data, new_offset = await self._drain(job, offset=start)
        job.log_offset = new_offset
        self._state.put_job(job)
        return data.decode(errors="replace"), new_offset

    @staticmethod
    def _saved_tail(job: StoredJob, start: int) -> tuple[str, int]:
        """:meth:`log_tail` from the local copy. Offsets count the bytes of the last run."""
        assert job.final_log is not None
        text = job.final_log.removeprefix(job.archived_log).encode()
        end = job.final_log_end if job.final_log_end is not None else len(text)
        if start >= end:
            return "", end
        # Only the end may have been kept, so count from there.
        return text[max(0, len(text) - (end - start)) :].decode(errors="replace"), end

    def _capture_lineage(self, job: StoredJob, text: str) -> None:
        """Record a tracking run's id/URL (printed by the job) into the audit ledger, once."""
        try:
            import json as _json

            from colabctl.tracking import parse_lineage

            lineage = parse_lineage(text)
            already = any(e.action == "lineage" for e in self._state.list_audit(job_id=job.id))
            if lineage and not already:
                self._state.record_audit(
                    AuditEvent(
                        action="lineage",
                        backend=self.name,
                        job_id=job.id,
                        detail=_json.dumps({"track": job.track, **lineage}),
                    )
                )
        except Exception:
            pass  # lineage bookkeeping must never break result()

    async def result(self, job_id: str) -> JobResult:
        job = self._require(job_id)
        if not job.state.is_terminal:
            await self._poll_until_terminal(job)
        state, exit_code = job.state, job.exit_code
        await self._save_final_log(job)
        if job.final_log is not None:
            text = job.final_log
        else:
            text = job.archived_log + "[colabctl] the log is not available: the runtime is gone\n"
        if job.track:
            self._capture_lineage(job, text)
        error = text[-400:] if state is JobState.FAILED and text else None
        if state is JobState.LOST:
            error = self._lost_message(job)
        return JobResult(
            id=job_id,
            backend=self.name,
            state=state,
            exit_code=exit_code,
            stdout=text,
            error=error,
        )

    async def cancel(self, job_id: str) -> None:
        job = self._require(job_id)
        if job.state.is_terminal:
            return
        try:
            await self._runtime.cancel(self._session(job), job_id)
        except (JobError, RuntimeUnavailableError) as exc:
            _log.info("job %s: nothing left to signal (%s)", job_id, exc)
        self._persist_state(job, JobState.CANCELLED, None)
        await self._save_final_log(job)

    async def list_jobs(self) -> list[JobInfo]:
        """All known jobs for this backend (from the store), without probing the runtime."""
        return [
            JobInfo(id=j.id, backend=self.name, state=j.state, accelerator=j.accelerator)
            for j in self._state.list_jobs()
            if j.backend == self.name
        ]

    async def gc_jobs(self, *, ttl_hours: float = 168.0, reconcile: bool = True) -> JobGcReport:
        """Reconcile job records against live sessions and prune stale terminal records.

        Without this, records accumulate forever and a job whose runtime was reclaimed lies
        ``RUNNING`` indefinitely. ``reconcile`` marks a **non-resumable** job whose session is
        gone as ``FAILED``, or ``LOST`` if the runtime may have released itself after the job
        finished — resumable jobs are left alone since they recover on the next poll. Terminal
        records whose last transition is older than ``ttl_hours`` are then deleted.
        """
        report = JobGcReport()
        live_names: set[str] = set()
        if reconcile:
            try:
                live_names = {s.name for s in await self._transport.list_sessions()}
            except ColabctlError as exc:
                # Not knowing what is live is no reason to declare every job dead.
                _log.warning("skipping reconciliation: could not list sessions (%s)", exc)
                reconcile = False
        cutoff = utcnow() - timedelta(hours=ttl_hours)
        for job in [j for j in self._state.list_jobs() if j.backend == self.name]:
            if (
                reconcile
                and not job.state.is_terminal
                and not job.resumable
                and (job.session_name is None or job.session_name not in live_names)
            ):
                released = self._may_have_released_itself(job)
                self._persist_state(
                    job,
                    JobState.LOST if released else JobState.FAILED,
                    None,
                    reason="runtime gone (reconciled by gc)",
                )
                report.reconciled.append(job.id)
            elif job.state.is_terminal:
                last = job.events[-1].at if job.events else job.created_at
                if last < cutoff:
                    self._state.delete_job(job.id)
                    report.pruned.append(job.id)
        return report

    async def remove_job(self, job_id: str) -> bool:
        """Delete a single job record (does not touch the runtime)."""
        return self._state.delete_job(job_id)

    async def aclose(self) -> None:
        await self._transport.aclose()

    # -- internals ----------------------------------------------------------

    def _require(self, job_id: str) -> StoredJob:
        job = self._state.get_job(job_id)
        if job is None:
            raise ColabctlError(f"No such job: {job_id!r}")
        return job

    @staticmethod
    def _session(job: StoredJob) -> str:
        if job.session_name is None:
            raise ColabctlError(f"Job {job.id!r} has no session to reattach to.")
        return job.session_name

    @staticmethod
    def _terminal_reason(snapshot: dict[str, object], state: JobState) -> str | None:
        if state is JobState.FAILED and snapshot.get("runner_alive") is False:
            return "runner process died"
        return None

    def _persist_state(
        self, job: StoredJob, state: JobState, exit_code: object, *, reason: str | None = None
    ) -> None:
        if state != job.state:
            job.events.append(
                JobEvent(
                    from_state=job.state,
                    to_state=state,
                    incarnation=job.incarnations,
                    reason=reason,
                )
            )
        job.state = state
        if isinstance(exit_code, int):
            job.exit_code = exit_code
        self._state.put_job(job)

    async def _poll_until_terminal(self, job: StoredJob) -> dict[str, object]:
        while True:
            try:
                snapshot = await self._poll_or_resume(job)
            except _ResumeInProgress:
                await asyncio.sleep(self._poll_interval)
                self._reload(job)
                continue
            if job.state is JobState.LOST:
                return snapshot
            state = job_state_from(snapshot)
            if state.is_terminal:
                self._persist_state(
                    job,
                    state,
                    snapshot.get("exit_code"),
                    reason=self._terminal_reason(snapshot, state),
                )
                return snapshot
            await asyncio.sleep(self._poll_interval)

    async def _poll_or_resume(self, job: StoredJob) -> dict[str, object]:
        """Poll the job; if the runtime was reclaimed and the job is resumable, relaunch.

        ``RuntimeUnavailableError`` is the transport's definite "runtime gone" signal
        (native ``refresh_assignment`` raises it when the assignment is no longer live).
        For a ``resumable`` job we re-allocate a fresh runtime and relaunch the same
        spec. The workload is expected to resume from its own external checkpoint.
        Non-resumable jobs surface the error so the caller decides.

        A runtime that was set to release itself may be gone *because* the job finished.
        Running finished work again would cost time and money, so that job becomes ``LOST``
        and only :meth:`resume` runs it again.
        """
        try:
            snapshot = await self._runtime.poll(self._session(job), job.id)
        except RuntimeUnavailableError:
            if self._may_have_released_itself(job):
                self._persist_state(
                    job, JobState.LOST, None, reason="runtime gone; it may have released itself"
                )
                return {}
            if not job.resumable:
                raise
            await self._resume(job)
            snapshot = await self._runtime.poll(self._session(job), job.id)
        if job_state_from(snapshot) is JobState.RUNNING:
            now, noted = utcnow(), job.last_running_at
            job.last_running_at = now
            if noted is None or (now - noted).total_seconds() >= _NOTE_RUNNING_EVERY_S:
                self._state.put_job(job)
        return snapshot

    @staticmethod
    def _may_have_released_itself(job: StoredJob) -> bool:
        """Could one of the job's own limits, rather than Colab, have ended its runtime?"""
        now = utcnow()
        started = next(
            (e.at for e in reversed(job.events) if e.to_state is JobState.RUNNING), job.created_at
        )
        if job.max_lifetime and (now - started).total_seconds() >= (
            job.max_lifetime - _RELEASE_MARGIN_S
        ):
            return True
        # An idle release needs the job to have ended and the idle time to have passed since.
        seen = max(started, job.last_running_at or started)
        return bool(job.idle_timeout) and (now - seen).total_seconds() >= (
            (job.idle_timeout or 0) - _RELEASE_MARGIN_S
        )

    @staticmethod
    def _lost_message(job: StoredJob) -> str:
        return (
            "The runtime is gone. It was set to release itself, so the job may have finished "
            "first; its result was not collected in time. Check anything it saved elsewhere, or "
            f"run it again with `colabctl job resume {job.id}`."
        )

    def _reload(self, job: StoredJob) -> None:
        """Take over what another process has recorded since ``job`` was read."""
        fresh = self._require(job.id)
        for field_name in type(job).model_fields:
            setattr(job, field_name, getattr(fresh, field_name))

    async def resume(self, job_id: str) -> JobInfo:
        """Run a job that ended again, on a new runtime, because the caller asked to."""
        job = self._require(job_id)
        if not job.state.is_terminal:
            raise JobError(f"Job {job_id!r} is {job.state.value}; it has not ended.")
        await self._resume(job, asked=True)
        return await self.status(job_id)

    async def _resume(self, job: StoredJob, *, asked: bool = False) -> None:
        """Relaunch on a new runtime, unless another process is doing or has done so."""
        if job.code is None:
            raise JobError(f"Job {job.id!r} has no stored code to relaunch.")
        try:
            with FileLock(self._state.home / "locks" / f"{job.id}.lock", timeout=0):
                known = job.incarnations
                self._reload(job)
                if job.incarnations == known and (asked or not job.state.is_terminal):
                    await self._relaunch(job, asked=asked)
        except LockTimeout:
            raise _ResumeInProgress(
                f"Another colabctl process is restarting job {job.id!r} on a new runtime."
            ) from None

    async def _relaunch(self, job: StoredJob, *, asked: bool) -> None:
        assert job.code is not None
        # Bound the re-allocation: refuse (and mark the job failed) once the incarnation
        # cap is hit, and back off between attempts — so a flapping runtime can't loop
        # allocating paid GPUs forever. ``_resume`` only runs on RuntimeUnavailableError
        # (a "runtime gone" signal), never on a user-code failure, so this never retries a
        # deterministically-broken job.
        try:
            if not asked:
                await self._gate.before_attempt(
                    job.incarnations + 1, job.max_incarnations, what=f"job {job.id!r}"
                )
        except AllocationError:
            job.events.append(
                JobEvent(
                    from_state=job.state,
                    to_state=JobState.FAILED,
                    incarnation=job.incarnations,
                    reason="exceeded max incarnations",
                )
            )
            job.state = JobState.FAILED
            self._state.put_job(job)
            raise
        # Bind the job's correlation ids so every log line during the reclaim→re-allocate
        # (transport, retry/backoff) is attributable to this job + incarnation, not just the
        # one line that names it — the 12h cross-reassignment debugging case.
        with correlation_context(job_id=job.id, incarnation=str(job.incarnations + 1)):
            _log.warning(
                "job %s: runtime reclaimed, re-assigning (incarnation %d/%d)",
                job.id,
                job.incarnations + 1,
                job.max_incarnations,
            )
            # Re-apply tracking on resume (creds re-resolved from the secret store, not persisted).
            env, script, reqs = self._apply_tracking(
                job.track,
                job.id,
                base_env={**job.env, **self._local_env(job.env_passthrough)},
                base_reqs=job.requirements,
                code=job.code,
            )
            request = JobSpec(
                code=job.code,
                accelerator=job.accelerator,
                fallback_accelerators=job.fallback_accelerators,
                wait=job.wait,
                high_mem=job.high_mem,
                idle_timeout=job.idle_timeout,
                max_lifetime=job.max_lifetime,
                timeout=job.timeout,
            )
            session, launched = await self._allocate_and_launch(
                request, job.id, script=script, requirements=reqs, env=env
            )
        prior_state = job.state
        if job.final_log is not None:
            job.archived_log = job.final_log
        job.final_log = job.final_log_end = job.exit_code = job.last_running_at = None
        # Record the incarnation boundary in the stitched log so the re-assign is visible
        # and the prior runtime's logs aren't silently replaced by a fresh-from-zero view.
        why = "ended" if asked else "runtime reclaimed"
        job.archived_log += (
            f"\n--- [colabctl] incarnation {job.incarnations} {why}; "
            f"resuming as incarnation {job.incarnations + 1} ---\n"
        )
        job.session_name = session.name
        job.pid = launched.pid
        job.remote_dir = launched.remote_dir
        job.log_offset = 0  # the new runtime starts a fresh log
        job.incarnations += 1
        job.events.append(
            JobEvent(
                from_state=prior_state,
                to_state=JobState.RUNNING,
                incarnation=job.incarnations,
                reason="run again on request" if asked else "runtime reclaimed; re-assigned",
            )
        )
        job.state = JobState.RUNNING
        self._state.put_job(job)
        self._state.record_audit(
            AuditEvent(
                action="resume",
                backend=self.name,
                accelerator=job.accelerator,
                job_id=job.id,
                session_id=session.name,
                incarnation=job.incarnations,
                detail="run again on request"
                if asked
                else "runtime reclaimed; auto-resumed from checkpoint",
            )
        )

    async def _drain(self, job: StoredJob, *, offset: int) -> tuple[bytes, int]:
        """Read the log from ``offset`` to EOF, returning the bytes and the end offset."""
        session = self._session(job)
        chunks: list[bytes] = []
        cursor = offset
        while True:
            data, new_offset = await self._runtime.tail(
                session, job.id, offset=cursor, max_bytes=_LOG_CHUNK
            )
            if data:
                chunks.append(data)
            if new_offset == cursor:  # no progress → reached EOF
                return b"".join(chunks), new_offset
            cursor = new_offset


__all__ = ["DetachedColabBackend"]
