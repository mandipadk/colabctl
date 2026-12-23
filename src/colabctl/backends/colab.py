"""Colab as a batch :class:`Backend` (wraps a TransportAdapter).

Presents Colab's interactive transport through the unified job API: ``submit``
launches an in-process asyncio task that allocates a runtime, optionally pip-installs
requirements, runs the code, captures output, and releases the runtime. State/logs/
result read the in-memory job record.

Limitation: job tracking is in-process (if the host process dies, the record is lost).
Cross-process durability is the runtime-lifecycle manager's concern (checkpoint to
Drive/GCS); for the interactive, warm-GPU workflow use the SDK's ``ColabSession`` directly.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import dataclass, field

from colabctl.allocation import allocate_first
from colabctl.autostop import set_autostop
from colabctl.backends.base import (
    Backend,
    BackendCapabilities,
    JobInfo,
    JobResult,
    JobSpec,
    JobState,
)
from colabctl.errors import ColabctlError
from colabctl.models import SessionInfo
from colabctl.observability import get_logger
from colabctl.transport.base import TransportAdapter

_log = get_logger("backends.colab")


async def allocate_for(transport: TransportAdapter, spec: JobSpec) -> SessionInfo:
    """Allocate what a job asks for: its accelerator ladder, wait and machine shape."""
    from colabctl.sdk.client import build_specs

    ladder = list(dict.fromkeys([spec.accelerator, *spec.fallback_accelerators]))
    return await allocate_first(
        transport,
        build_specs(ladder, name=spec.name, high_mem=spec.high_mem, say=_log.warning),
        wait=spec.wait,
        on_progress=_log.warning,
    )


def _install_code(requirements: list[str]) -> str:
    pkgs = ", ".join(repr(r) for r in requirements)
    return (
        "import subprocess, sys\n"
        f"subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', {pkgs}], check=True)\n"
    )


#: Transports that use only Google's published tools and API.
SANCTIONED_POSTURE = {"cli": "sanctioned", "api": "sanctioned", "auto": "sanctioned"}


@dataclass
class _Job:
    info: JobInfo
    spec: JobSpec
    task: asyncio.Task[None] | None = None
    session: str | None = None
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    error: str | None = None
    logbuf: list[str] = field(default_factory=list)


class ColabBackend(Backend):
    """Run batch jobs on Colab via an interactive transport."""

    name = "colab"

    def __init__(self, transport: TransportAdapter) -> None:
        self._transport = transport
        self._jobs: dict[str, _Job] = {}

    @property
    def capabilities(self) -> BackendCapabilities:
        caps = self._transport.capabilities
        return BackendCapabilities(
            name=self.name,
            accelerators=["T4", "L4", "G4", "A100", "H100"],
            interactive=caps.interactive,
            streaming_logs=False,
            # This adapter keeps job records in memory. The separate detached-job backend
            # provides cross-process records for custom-transport Colab jobs.
            persistent=False,
            requires_account=True,
            tos_posture=SANCTIONED_POSTURE.get(self._transport.name, "gray-area"),
            notes=[
                f"via the {self._transport.name!r} transport",
                "Job records are in-process and do not survive the submitting process. "
                "Use the detached Colab job commands for cross-process records.",
                *caps.caveats,
            ],
        )

    async def submit(self, spec: JobSpec) -> JobInfo:
        job_id = f"colab-{uuid.uuid4().hex[:10]}"
        info = JobInfo(
            id=job_id, backend=self.name, state=JobState.PENDING, accelerator=spec.accelerator
        )
        job = _Job(info=info, spec=spec)
        self._jobs[job_id] = job
        job.task = asyncio.create_task(self._execute(job))
        return info

    async def status(self, job_id: str) -> JobInfo:
        return self._require(job_id).info

    async def logs(self, job_id: str) -> str:
        return "".join(self._require(job_id).logbuf)

    async def result(self, job_id: str) -> JobResult:
        job = self._require(job_id)
        if job.task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await job.task
        return JobResult(
            id=job_id,
            backend=self.name,
            state=job.info.state,
            exit_code=job.exit_code,
            stdout=job.stdout,
            stderr=job.stderr,
            error=job.error,
        )

    async def cancel(self, job_id: str) -> None:
        job = self._require(job_id)
        if job.task is not None and not job.task.done():
            job.task.cancel()
        job.info.state = JobState.CANCELLED

    async def aclose(self) -> None:
        for job in list(self._jobs.values()):
            if job.task is not None and not job.task.done():
                job.task.cancel()
        await self._transport.aclose()

    # -- internals ----------------------------------------------------------

    def _require(self, job_id: str) -> _Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise ColabctlError(f"No such job: {job_id!r}")
        return job

    async def _execute(self, job: _Job) -> None:
        job.info.state = JobState.RUNNING
        try:
            session = await allocate_for(self._transport, job.spec)
            job.session = session.name
            if job.spec.idle_timeout or job.spec.max_lifetime:
                await set_autostop(
                    self._transport,
                    session.name,
                    idle=job.spec.idle_timeout,
                    max_lifetime=job.spec.max_lifetime,
                )
            if job.spec.requirements:
                install = await self._transport.execute(
                    session.name, _install_code(job.spec.requirements), timeout=job.spec.timeout
                )
                if not install.ok:
                    job.error = "pip install failed: " + (install.stderr or install.text)[:400]
                    job.info.state = JobState.FAILED
                    return
            result = await self._transport.execute(
                session.name, job.spec.resolved_code(), timeout=job.spec.timeout
            )
            job.stdout = result.text
            job.stderr = result.stderr
            job.logbuf.append(result.text)
            if result.ok:
                job.info.state = JobState.SUCCEEDED
                job.exit_code = 0
            else:
                job.info.state = JobState.FAILED
                job.exit_code = 1
                if result.error is not None:
                    job.error = f"{result.error.ename}: {result.error.evalue}"
        except asyncio.CancelledError:
            job.info.state = JobState.CANCELLED
            raise
        except Exception as exc:
            # Any failure at all must end the job: one stuck in RUNNING would wait forever.
            job.info.state = JobState.FAILED
            job.error = str(exc) or type(exc).__name__
            partial = getattr(exc, "partial_output", "")
            if partial:
                job.stdout = partial
                job.logbuf.append(partial)
        finally:
            if job.session is not None:
                try:
                    await self._transport.stop(job.session)
                except Exception as exc:
                    _log.warning(
                        "could not release runtime %r: %s. Release it with `colabctl stop %s`.",
                        job.session,
                        exc,
                        job.session,
                    )
