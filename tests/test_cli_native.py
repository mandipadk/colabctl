"""CLI wiring for the native-only commands: `gc` and `attach`."""

from __future__ import annotations

import asyncio
from pathlib import Path

from typer.testing import CliRunner

from colabctl import cli as cli_mod
from colabctl.models import RuntimeSpec
from colabctl.sdk.client import ColabClient
from colabctl.state import StateStore
from colabctl.transport.native.adapter import NativeColabTransport
from conftest import FakeTransport
from test_native_attach import FakeClient, FakeKernel

runner = CliRunner()


def _native(tmp_path: Path) -> tuple[ColabClient, FakeClient, NativeColabTransport]:
    fake = FakeClient()

    def factory(url: str, token: str) -> FakeKernel:
        return FakeKernel()

    transport = NativeColabTransport(
        client=fake,  # type: ignore[arg-type]
        kernel_factory=factory,  # type: ignore[arg-type]
        state=StateStore(home=tmp_path / "home"),
        secrets=None,
    )
    return ColabClient(transport=transport), fake, transport


def test_gc_rejects_non_native(monkeypatch) -> None:
    monkeypatch.setattr(
        cli_mod, "_make_client", lambda state: ColabClient(transport=FakeTransport())
    )
    result = runner.invoke(cli_mod.app, ["gc"])
    assert result.exit_code == 1
    assert "'fake' transport" in result.output


def test_attach_rejects_non_native(monkeypatch) -> None:
    monkeypatch.setattr(
        cli_mod, "_make_client", lambda state: ColabClient(transport=FakeTransport())
    )
    result = runner.invoke(cli_mod.app, ["attach", "x"])
    assert result.exit_code == 1
    assert "'fake' transport" in result.output


def test_gc_releases_orphan(monkeypatch, tmp_path) -> None:
    client, fake, _ = _native(tmp_path)
    fake.add_orphan("gpu-orphan")
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: client)
    result = runner.invoke(cli_mod.app, ["gc", "--release-orphans", "--yes"])
    assert result.exit_code == 0
    assert "gpu-orphan" in result.output
    assert "gpu-orphan" in fake.unassigned


def test_gc_asks_before_stopping_unknown_runtimes(monkeypatch, tmp_path) -> None:
    client, fake, _ = _native(tmp_path)
    fake.add_orphan("gpu-orphan")
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: client)
    result = runner.invoke(cli_mod.app, ["gc", "--release-orphans"], input="n\n")
    assert result.exit_code == 0
    assert "will be lost" in result.output
    assert fake.unassigned == []


def test_gc_default_reports_orphan_without_releasing(monkeypatch, tmp_path) -> None:
    client, fake, _ = _native(tmp_path)
    fake.add_orphan("gpu-orphan")
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: client)
    result = runner.invoke(cli_mod.app, ["gc"])
    assert result.exit_code == 0
    assert "--release-orphans" in result.output  # hint shown
    assert fake.unassigned == []  # nothing released by default


def test_attach_prints_recovered_session(monkeypatch, tmp_path) -> None:
    client, _, transport = _native(tmp_path)
    asyncio.run(transport.allocate(RuntimeSpec(name="job1")))
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: client)
    result = runner.invoke(cli_mod.app, ["attach", "job1"])
    assert result.exit_code == 0
    assert "job1" in result.output


def test_interrupt_command_delegates(monkeypatch) -> None:
    t = FakeTransport()
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=t))
    result = runner.invoke(cli_mod.app, ["interrupt", "j"])
    assert result.exit_code == 0
    assert t.interrupts == ["j"]
    assert "Interrupted j" in result.output


def test_quota_command_prints_friendly_fields(monkeypatch) -> None:
    class _Ccu(FakeTransport):
        async def ccu_info(self):
            return {"currentBalance": 42.0, "consumptionRateHourly": 2.0, "eligibleGpus": ["T4"]}

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=_Ccu()))
    result = runner.invoke(cli_mod.app, ["quota"])
    assert result.exit_code == 0
    assert "balance:     42.00" in result.output
    assert "runway:      ~21.0 hours" in result.output
    assert "GPUs:        T4" in result.output


def test_quota_command_unknown_shape_falls_back_to_raw(monkeypatch) -> None:
    class _Ccu(FakeTransport):
        async def ccu_info(self):
            return {"somethingNew": 7}

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=_Ccu()))
    result = runner.invoke(cli_mod.app, ["quota"])
    assert result.exit_code == 0
    assert "somethingNew" in result.output  # raw passthrough


class _ZeroBalance(FakeTransport):
    async def ccu_info(self):
        return {"currentBalance": 0.0}


def test_spend_guard_blocks_zero_balance(monkeypatch, tmp_path) -> None:
    script = tmp_path / "go.py"
    script.write_text("print(1)")
    monkeypatch.setattr(
        cli_mod, "_make_client", lambda state: ColabClient(transport=_ZeroBalance())
    )
    result = runner.invoke(cli_mod.app, ["run", str(script), "--gpu", "A100"])
    assert result.exit_code == 1
    assert "blocked:" in result.output and "balance" in result.output


def test_spend_guard_yes_overrides(monkeypatch, tmp_path) -> None:
    script = tmp_path / "go.py"
    script.write_text("print(1)")
    t = _ZeroBalance()
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=t))
    result = runner.invoke(cli_mod.app, ["run", str(script), "--gpu", "A100", "--yes"])
    assert result.exit_code == 0  # allocated + ran despite zero balance
    assert t.executed  # the file actually ran


def test_quota_command_non_native(monkeypatch) -> None:
    monkeypatch.setattr(
        cli_mod, "_make_client", lambda state: ColabClient(transport=FakeTransport())
    )
    result = runner.invoke(cli_mod.app, ["quota"])
    assert result.exit_code == 0
    assert "'fake' transport" in result.output


def test_too_many_assignments_never_suggests_releasing_unknown_runtimes(monkeypatch) -> None:
    from colabctl.errors import TooManyAssignmentsError

    class _Boom(FakeTransport):
        async def list_sessions(self):
            raise TooManyAssignmentsError("412: too many assignments")

    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=_Boom()))
    result = runner.invoke(cli_mod.app, ["sessions"])
    assert result.exit_code == 1
    assert "colabctl sessions" in result.output
    assert "release-orphans" not in result.output  # those may be someone's live work


def test_exec_streams_output_without_duplicating(monkeypatch) -> None:
    # FakeTransport streams the output via on_output; the CLI must print it live and NOT
    # also emit the buffered result, so it appears exactly once (not doubled).
    transport = FakeTransport(execute_text="HELLO_STREAM")
    monkeypatch.setattr(cli_mod, "_make_client", lambda state: ColabClient(transport=transport))
    result = runner.invoke(cli_mod.app, ["exec", "-s", "foo", "-c", "print(1)"])
    assert result.exit_code == 0
    assert result.output.count("HELLO_STREAM") == 1
