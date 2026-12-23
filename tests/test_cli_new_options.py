"""Command-line features around allocation, scripts, folders and JSON output."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from colabctl import __version__
from colabctl import cli as cli_mod
from colabctl.backends.base import JobInfo, JobState
from colabctl.errors import (
    CapacityUnavailableError,
    ConfigurationError,
    ExecutionTimeoutError,
    KernelDiedError,
    TransportError,
)
from colabctl.models import (
    Accelerator,
    ErrorOutput,
    ExecuteResultOutput,
    ExecutionResult,
    RuntimeSpec,
    StreamOutput,
)
from colabctl.observability import get_logger
from colabctl.scripts import build_prelude, parse_env, parse_mapping
from colabctl.sdk import ColabClient
from conftest import FakeTransport

runner = CliRunner()


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> FakeTransport:
    t = FakeTransport(execute_text="AUTOSTOP COLABCTL_FILES_OK out\n")
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=t))
    return t


@pytest.fixture
def script(tmp_path: Path) -> Path:
    path = tmp_path / "train.py"
    path.write_text("print('training')")
    return path


def test_version_option() -> None:
    result = runner.invoke(cli_mod.app, ["--version"])
    assert result.exit_code == 0 and __version__ in result.output


def test_run_passes_arguments_environment_and_packages(
    transport: FakeTransport, script: Path, monkeypatch
) -> None:
    monkeypatch.setenv("TOKEN_HERE", "abc")
    args = ["run", str(script), "--gpu", "L4", "-e", "A=1", "-e", "TOKEN_HERE", "-r", "einops"]
    result = runner.invoke(cli_mod.app, [*args, "--", "--epochs", "3"])
    assert result.exit_code == 0, result.output
    install, prelude, main = [code for _, code in transport.executed]
    assert "einops" in install
    assert '\\"train.py\\", \\"--epochs\\", \\"3\\"' in prelude and "abc" in prelude
    assert main == "print('training')"
    assert transport.stopped  # released afterwards


def test_run_sends_and_fetches_files(transport: FakeTransport, script: Path, tmp_path) -> None:
    data = tmp_path / "data.csv"
    data.write_text("1")
    out = tmp_path / "model.pt"
    result = runner.invoke(
        cli_mod.app,
        ["run", str(script), "--upload", str(data), "--download", f"out/model.pt:{out}"],
    )
    assert result.exit_code == 0, result.output
    assert transport.uploaded[0][2] == "data.csv"
    assert out.exists()


def test_run_checks_its_files_before_allocating(transport: FakeTransport, script: Path) -> None:
    result = runner.invoke(cli_mod.app, ["run", str(script), "--upload", "/no/such/thing"])
    assert result.exit_code == 1 and "does not exist" in result.output
    assert transport.stopped == [] and transport.executed == []


def test_new_with_autostop_and_json(transport: FakeTransport) -> None:
    result = runner.invoke(
        cli_mod.app, ["new", "--gpu", "cpu", "-s", "a", "--autostop", "30m", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["hardware"] == "CPU"
    assert "1800" in transport.executed[0][1]


def test_out_of_stock_tells_you_what_to_do(monkeypatch) -> None:
    class Empty(FakeTransport):
        async def allocate(self, spec: RuntimeSpec):
            raise CapacityUnavailableError("Colab has no A100 runtime free right now")

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=Empty()))
    result = runner.invoke(cli_mod.app, ["new", "--gpu", "A100"])
    assert result.exit_code == 1
    assert "--wait 30m" in result.output and "--gpu A100,L4,T4" in result.output


def test_autostop_command(transport: FakeTransport) -> None:
    runner.invoke(cli_mod.app, ["new", "--gpu", "cpu", "-s", "a"])
    result = runner.invoke(cli_mod.app, ["autostop", "a", "--idle", "1h", "--max-lifetime", "6h"])
    assert "once idle for 1h or 6h from now at the latest" in result.output
    assert runner.invoke(cli_mod.app, ["autostop", "a", "--off"]).exit_code == 0
    assert runner.invoke(cli_mod.app, ["autostop", "a"]).exit_code == 2
    assert runner.invoke(cli_mod.app, ["autostop", "a", "--off", "--idle", "1h"]).exit_code == 2


def test_stop_carries_on_after_a_failure(monkeypatch) -> None:
    class Stubborn(FakeTransport):
        async def stop(self, name: str) -> None:
            if name == "a":
                raise TransportError("HTTP 500")
            await super().stop(name)

    t = Stubborn()
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=t))
    result = runner.invoke(cli_mod.app, ["stop", "a", "b"])
    assert result.exit_code == 1 and t.stopped == ["b"]


def test_sessions_json(transport: FakeTransport) -> None:
    runner.invoke(cli_mod.app, ["new", "--gpu", "L4", "-s", "a"])
    listed = json.loads(runner.invoke(cli_mod.app, ["sessions", "--json"]).output)
    assert listed[0]["name"] == "a" and listed[0]["accelerator"] == "L4"


def test_a_network_failure_is_not_a_traceback(monkeypatch) -> None:
    class Offline(FakeTransport):
        async def list_sessions(self):
            raise httpx.ConnectError("no route")

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=Offline()))
    result = runner.invoke(cli_mod.app, ["sessions"])
    assert result.exit_code == 1 and "could not reach the server" in result.output


def test_a_balance_that_cannot_be_read_does_not_block_work(monkeypatch) -> None:
    class NoBalance(FakeTransport):
        async def ccu_info(self):
            raise TransportError("HTTP 500")

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=NoBalance()))
    assert runner.invoke(cli_mod.app, ["new", "--gpu", "A100"]).exit_code == 0


def test_a_lost_moment_of_output_is_mentioned(monkeypatch) -> None:
    class Bumpy(FakeTransport):
        async def execute(self, name, code, *, timeout=None, on_output=None):
            return ExecutionResult(
                status="ok", outputs=[StreamOutput(name="stdout", text="x")], output_gap=True
            )

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=Bumpy()))
    result = runner.invoke(cli_mod.app, ["exec", "-s", "a", "-c", "1"])
    assert result.exit_code == 0 and "may be missing" in result.output


def test_values_and_tracebacks_read_as_python_prints_them(monkeypatch) -> None:
    class Fails(FakeTransport):
        async def execute(self, name, code, *, timeout=None, on_output=None):
            outputs = [
                StreamOutput(name="stdout", text="before\n"),
                ExecuteResultOutput(data={"text/plain": "42"}),
                ErrorOutput(
                    ename="ValueError", evalue="bad", traceback=["Traceback", "\x1b[31mhere"]
                ),
            ]
            for output in outputs:
                on_output(output)
            return ExecutionResult(status="error", outputs=outputs)

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=Fails()))
    result = runner.invoke(cli_mod.app, ["exec", "-s", "a", "-c", "1"])
    assert result.exit_code == 1
    assert result.output == "before\n42\nTraceback\nhere\n"


def test_gpus_needs_the_api(transport: FakeTransport) -> None:
    result = runner.invoke(cli_mod.app, ["gpus"])
    assert result.exit_code == 1 and "-t api" in result.output


def test_parse_env_and_mapping(monkeypatch) -> None:
    monkeypatch.setenv("HERE", "yes")
    assert parse_env(["A=1=2", "HERE", "E="]) == {"A": "1=2", "HERE": "yes", "E": ""}
    for bad in ("NOT_SET_ANYWHERE", "bad-name=1", "=x"):
        with pytest.raises(ConfigurationError):
            parse_env([bad])
    assert parse_mapping("a/b/", option="--upload") == ("a/b/", "b")
    assert parse_mapping("a:b/c", option="--upload") == ("a", "b/c")
    with pytest.raises(ConfigurationError):
        parse_mapping("a:", option="--upload")


def test_prelude_runs_and_defines_nothing() -> None:
    import os
    import sys

    argv, namespace = sys.argv, {}
    try:
        exec(build_prelude(script="s.py", args=["--a b"], env={"COLABCTL_T": "1"}), namespace)
        assert namespace.pop("__file__") == "/content/s.py"
        assert sys.argv == ["s.py", "--a b"] and os.environ.pop("COLABCTL_T") == "1"
    finally:
        sys.argv = argv
    assert set(namespace) == {"__builtins__"}
    assert build_prelude() == ""


def test_job_run_builds_the_whole_request(monkeypatch, script: Path) -> None:
    seen = []

    class Backend:
        async def submit(self, spec):
            from colabctl.backends.base import JobInfo, JobState

            seen.append(spec)
            return JobInfo(id="j", backend="colab", state=JobState.RUNNING)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(cli_mod, "_make_detached_backend", lambda state: Backend())
    monkeypatch.setenv("HF_TOKEN", "secret")
    args = ["job", "run", str(script), "--detach", "--gpu", "A100,L4", "--wait", "1h"]
    result = runner.invoke(cli_mod.app, [*args, "--autostop", "30m", "-e", "HF_TOKEN", "-e", "A=1"])
    assert result.exit_code == 0, result.output
    (spec,) = seen
    assert spec.accelerator is Accelerator.A100
    assert spec.fallback_accelerators == [Accelerator.L4]
    assert (spec.wait, spec.idle_timeout) == (3600, 1800)
    assert spec.env == {"A": "1"} and spec.env_passthrough == ["HF_TOKEN"]


@pytest.mark.parametrize(
    "error", [ExecutionTimeoutError("too long"), KernelDiedError("out of memory")]
)
def test_run_still_fetches_files_when_the_code_does_not_end_well(
    monkeypatch, script: Path, tmp_path: Path, error: Exception
) -> None:
    class Ends(FakeTransport):
        async def execute(self, name, code, **kwargs):
            if "training" in code:
                raise error
            return await super().execute(name, code, **kwargs)

    t = Ends()
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=t))
    out = tmp_path / "ckpt"
    result = runner.invoke(cli_mod.app, ["run", str(script), "--download", f"ckpt:{out}"])
    assert result.exit_code == 1 and str(error) in result.output
    assert out.exists() and t.stopped


def test_gc_releases_only_what_was_confirmed(monkeypatch) -> None:
    calls = []

    class Gc(FakeTransport):
        async def gc(self, **kwargs):
            calls.append(kwargs)
            reconcile = SimpleNamespace(
                live_tracked=[], foreign={}, orphan_endpoints=["e1"], stale_sessions=[]
            )
            return SimpleNamespace(reconcile=reconcile, pruned_records=[], released_orphans=["e1"])

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=Gc()))
    assert runner.invoke(cli_mod.app, ["gc", "--release-orphans"], input="y\n").exit_code == 0
    assert calls[1]["release_orphans"] and calls[1]["only"] == ["e1"]


def test_warnings_reach_the_person_at_the_keyboard(monkeypatch) -> None:
    class Warns(FakeTransport):
        async def list_sessions(self):
            get_logger("test").warning("read me")
            get_logger("test").info("not me")
            return []

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=Warns()))
    result = runner.invoke(cli_mod.app, ["sessions"])
    assert "read me" in result.stderr and "not me" not in result.output
    assert "read me" not in result.stdout


def test_job_resume_command(monkeypatch) -> None:
    class Backend:
        async def resume(self, job_id):
            return JobInfo(id=job_id, backend="colab", state=JobState.RUNNING, detail="again")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(cli_mod, "_make_detached_backend", lambda state: Backend())
    result = runner.invoke(cli_mod.app, ["job", "resume", "j1"])
    assert result.exit_code == 0 and "[j1] RUNNING" in result.output
