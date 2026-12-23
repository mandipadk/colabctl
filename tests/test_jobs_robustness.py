"""Detached jobs: finished work stays finished, logs outlive the runtime, nothing leaks."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest

from colabctl.backends.base import JobSpec, JobState
from colabctl.errors import (
    CapacityUnavailableError,
    ConfigurationError,
    JobError,
    RuntimeUnavailableError,
    TransportError,
)
from colabctl.jobs.backend import DetachedColabBackend
from colabctl.models import Accelerator, ExecutionResult
from colabctl.state import StateStore
from conftest import LocalExecTransport


class Machine(LocalExecTransport):
    def __init__(self) -> None:
        super().__init__()
        self.gone = False
        self.out_of_stock: set[Accelerator] = set()
        self.allocated: list[Accelerator] = []
        self.break_launch = False
        self.list_fails = False

    async def allocate(self, spec):
        if spec.accelerator in self.out_of_stock:
            raise CapacityUnavailableError("none free")
        self.allocated.append(spec.accelerator)
        self.gone = False
        return await super().allocate(spec)

    async def list_sessions(self):
        if self.list_fails:
            raise TransportError("offline")
        return await super().list_sessions()

    async def execute(self, name, code, *, timeout=None, on_output=None) -> ExecutionResult:
        if self.gone:
            raise RuntimeUnavailableError("reclaimed")
        if self.break_launch:
            raise TransportError("connection reset")
        return await super().execute(name, code, timeout=timeout, on_output=on_output)


@pytest.fixture
def machine() -> Machine:
    return Machine()


@pytest.fixture
def store(tmp_path: Path) -> StateStore:
    return StateStore(home=tmp_path / "home")


@pytest.fixture
def backend(machine: Machine, store: StateStore, tmp_path: Path) -> DetachedColabBackend:
    return DetachedColabBackend(
        machine, state=store, root=str(tmp_path / "jobs"), poll_interval=0.05
    )


async def test_a_finished_job_is_never_run_again(
    backend: DetachedColabBackend, machine: Machine
) -> None:
    info = await backend.submit(JobSpec(code="print('done')", resumable=True))
    assert (await backend.result(info.id)).ok
    machine.gone = True
    assert (await backend.status(info.id)).state is JobState.SUCCEEDED
    result = await backend.result(info.id)  # from the local copy
    assert result.ok and result.exit_code == 0 and "done" in result.stdout
    assert "done" in await backend.logs(info.id)
    assert len(machine.allocated) == 1


async def test_a_cancelled_job_is_never_resumed(
    backend: DetachedColabBackend, machine: Machine
) -> None:
    info = await backend.submit(JobSpec(code="import time; time.sleep(60)", resumable=True))
    await backend.cancel(info.id)
    machine.gone = True
    assert (await backend.status(info.id)).state is JobState.CANCELLED
    assert len(machine.allocated) == 1


async def test_cancel_works_when_the_runtime_is_already_gone(
    backend: DetachedColabBackend, machine: Machine
) -> None:
    info = await backend.submit(JobSpec(code="import time; time.sleep(60)", resumable=True))
    await backend._runtime.cancel(machine_session(machine), info.id)
    machine.gone = True
    await backend.cancel(info.id)
    assert (await backend.status(info.id)).state is JobState.CANCELLED


def machine_session(machine: Machine) -> str:
    return next(iter(machine.sessions))


async def test_a_failed_launch_releases_the_runtime(
    backend: DetachedColabBackend, machine: Machine, store: StateStore
) -> None:
    machine.break_launch = True
    with pytest.raises(TransportError):
        await backend.submit(JobSpec(code="1"))
    assert machine.sessions == {} and store.list_jobs() == []


async def test_jobs_take_the_ladder_and_keep_it_for_a_resume(
    backend: DetachedColabBackend, machine: Machine, store: StateStore
) -> None:
    machine.out_of_stock = {Accelerator.A100}
    spec = JobSpec(
        code="print(1)",
        accelerator=Accelerator.A100,
        fallback_accelerators=[Accelerator.L4],
        resumable=True,
    )
    info = await backend.submit(spec)
    assert info.accelerator is Accelerator.L4
    machine.gone = True
    machine.out_of_stock = set()
    await backend.status(info.id)
    assert machine.allocated == [Accelerator.L4, Accelerator.A100]  # the first choice again
    await backend.result(info.id)


async def test_values_from_this_machine_reach_the_job_but_not_its_record(
    backend: DetachedColabBackend, store: StateStore, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("MY_TOKEN", "s3cret-value")
    code = "import os; print(len(os.environ['MY_TOKEN']), os.environ['PLAIN'])"
    spec = JobSpec(code=code, env={"PLAIN": "p"}, env_passthrough=["MY_TOKEN"])
    info = await backend.submit(spec)
    assert "12 p" in (await backend.result(info.id)).stdout
    saved = (tmp_path / "home" / "state.json").read_text()
    assert "MY_TOKEN" in saved and "s3cret-value" not in saved
    assert json.loads(saved)["jobs"][info.id]["env"] == {"PLAIN": "p"}


async def test_a_missing_variable_is_found_out_before_allocating(
    backend: DetachedColabBackend, machine: Machine
) -> None:
    with pytest.raises(ConfigurationError, match="NOT_SET_ANYWHERE"):
        await backend.submit(JobSpec(code="1", env_passthrough=["NOT_SET_ANYWHERE"]))
    assert machine.allocated == []


async def test_gc_does_not_fail_jobs_just_because_it_could_not_look(
    backend: DetachedColabBackend, machine: Machine
) -> None:
    info = await backend.submit(JobSpec(code="import time; time.sleep(5)"))
    machine.list_fails = True
    assert (await backend.gc_jobs()).reconciled == []
    await backend.cancel(info.id)


async def test_a_job_outlives_a_failed_autostop(
    backend: DetachedColabBackend, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(*args: object, **kwargs: object) -> None:
        raise JobError("cannot")

    monkeypatch.setattr("colabctl.jobs.backend.set_autostop", fails)
    info = await backend.submit(JobSpec(code="print('ok')", idle_timeout=600))
    assert "NOT release itself" in caplog.text
    assert (await backend.result(info.id)).ok


def _ago(store: StateStore, job_id: str, seconds: float) -> None:
    """Move everything recorded about a job into the past."""
    job = store.get_job(job_id)
    assert job is not None
    shift = timedelta(seconds=seconds)
    job.created_at -= shift
    for event in job.events:
        event.at -= shift
    if job.last_running_at is not None:
        job.last_running_at -= shift
    store.put_job(job)


@pytest.mark.parametrize("limit", ["idle_timeout", "max_lifetime"])
async def test_a_job_that_may_have_finished_is_not_run_again(
    backend: DetachedColabBackend, machine: Machine, store: StateStore, limit: str
) -> None:
    info = await backend.submit(JobSpec(code="print(1)", resumable=True, **{limit: 600}))
    _ago(store, info.id, 3600)
    machine.gone = True
    status = await backend.status(info.id)
    assert status.state is JobState.LOST and "job resume" in (status.detail or "")
    result = await backend.result(info.id)
    assert not result.ok and "may have finished" in (result.error or "")
    assert "log is not available" in result.stdout
    assert len(machine.allocated) == 1


async def test_a_lost_job_runs_again_when_asked(
    backend: DetachedColabBackend, machine: Machine, store: StateStore
) -> None:
    spec = JobSpec(code="print('again')", resumable=True, idle_timeout=600)
    info = await backend.submit(spec)
    _ago(store, info.id, 3600)
    machine.gone = True
    assert (await backend.status(info.id)).state is JobState.LOST
    machine.gone = False
    await backend.resume(info.id)
    result = await backend.result(info.id)
    assert result.ok and "again" in result.stdout
    assert len(machine.allocated) == 2


async def test_only_a_job_that_ended_can_be_asked_to_run_again(
    backend: DetachedColabBackend, machine: Machine
) -> None:
    info = await backend.submit(JobSpec(code="import time; time.sleep(60)"))
    with pytest.raises(JobError, match="not ended"):
        await backend.resume(info.id)
    await backend.cancel(info.id)


async def test_a_runtime_lost_before_its_limits_is_still_resumed(
    backend: DetachedColabBackend, machine: Machine
) -> None:
    info = await backend.submit(JobSpec(code="print(1)", resumable=True, idle_timeout=600))
    first, reclaimed = machine.execute, RuntimeUnavailableError("reclaimed")
    calls = {"n": 0}

    async def once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise reclaimed
        return await first(*args, **kwargs)

    machine.execute = once  # type: ignore[method-assign]
    assert (await backend.result(info.id)).ok
    assert len(machine.allocated) == 2


async def test_gc_does_not_call_a_job_failed_when_it_may_have_finished(
    backend: DetachedColabBackend, machine: Machine, store: StateStore
) -> None:
    info = await backend.submit(JobSpec(code="print(1)", idle_timeout=600))
    _ago(store, info.id, 3600)
    machine.sessions.clear()
    await backend.gc_jobs()
    assert store.get_job(info.id).state is JobState.LOST  # type: ignore[union-attr]


async def test_two_processes_do_not_both_restart_a_job(
    machine: Machine, store: StateStore, tmp_path: Path
) -> None:
    def process() -> DetachedColabBackend:
        return DetachedColabBackend(
            machine, state=store, root=str(tmp_path / "jobs"), poll_interval=0.02
        )

    one, two = process(), process()
    info = await one.submit(JobSpec(code="import time; time.sleep(0.2)", resumable=True))
    machine.gone = True
    allocate = machine.allocate

    async def slow(spec):
        await asyncio.sleep(0.1)
        return await allocate(spec)

    machine.allocate = slow  # type: ignore[method-assign]
    results = await asyncio.gather(one.result(info.id), two.result(info.id))
    assert all(r.ok for r in results)
    assert len(machine.allocated) == 2  # the first run, and one restart


async def test_logs_are_readable_after_the_runtime_is_gone(
    backend: DetachedColabBackend, machine: Machine, store: StateStore
) -> None:
    info = await backend.submit(JobSpec(code="print('one')\nprint('two')"))
    await backend.result(info.id)
    machine.gone = True
    text, end = await backend.log_tail(info.id, offset=0)
    assert text.split() == ["one", "two"]
    assert (await backend.log_tail(info.id, offset=4))[0].split() == ["two"]
    assert await backend.log_tail(info.id, offset=end) == ("", end)


async def test_a_log_that_was_never_saved_is_not_passed_off_as_empty(
    backend: DetachedColabBackend, machine: Machine, store: StateStore
) -> None:
    info = await backend.submit(JobSpec(code="print(1)"))
    await backend.result(info.id)
    job = store.get_job(info.id)
    assert job is not None
    job.final_log = None
    store.put_job(job)
    machine.gone = True
    assert "log is not available" in (await backend.result(info.id)).stdout


async def test_limits_are_checked_before_allocating(
    backend: DetachedColabBackend, machine: Machine
) -> None:
    with pytest.raises(ConfigurationError, match="at least"):
        await backend.submit(JobSpec(code="1", idle_timeout=5))
    assert machine.allocated == []
