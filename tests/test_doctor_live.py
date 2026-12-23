"""``doctor``'s questions to Google, answered by fakes."""

from __future__ import annotations

from typing import Any

import pytest
from typer.testing import CliRunner

from colabctl import cli as cli_mod
from colabctl.auth.base import COLAB_SCOPES, AuthProvider, StaticTokenProvider
from colabctl.auth.diagnostics import DRIVE_FILE_SCOPE
from colabctl.doctor import Check, run_live_checks
from colabctl.errors import ApiAccessError, AuthError
from colabctl.models import Accelerator, MachineShape, RuntimeSpec, Variant
from colabctl.transport.api.client import RuntimeSpecInfo
from conftest import FakeTransport


class Google(FakeTransport):
    def __init__(self, *, access: bool = True, balance: float = 50.0) -> None:
        super().__init__()
        self.access = access
        self.balance = balance

    async def subscription(self) -> str:
        if not self.access:
            raise ApiAccessError("no quota project")
        return "PRO"

    async def runtime_specs(self) -> list[RuntimeSpecInfo]:
        return [
            RuntimeSpecInfo(
                accelerator=acc,
                variant=Variant.GPU,
                machine_shape=MachineShape.STANDARD,
                eligible=acc is not Accelerator.H100,
            )
            for acc in (Accelerator.T4, Accelerator.H100)
        ]

    async def ccu_info(self) -> dict[str, Any]:
        return {"currentBalance": self.balance, "consumptionRateHourly": 2.0}


async def _check(google: Google, *, scopes: tuple[str, ...] = COLAB_SCOPES) -> dict[str, Check]:
    async def info(token: str) -> dict[str, Any]:
        return {"email": "me@example.com", "scope": " ".join((*scopes, DRIVE_FILE_SCOPE))}

    checks = await run_live_checks(
        provider=StaticTokenProvider("t"), transport=google, fetch_token_info=info
    )
    assert google.closed
    return {c.name: c for c in checks}


async def test_all_well() -> None:
    google = Google()
    await google.allocate(RuntimeSpec(accelerator=Accelerator.T4, name="train"))
    checks = await _check(google)
    assert {c.status for c in checks.values()} == {"ok"}
    assert "PRO" in checks["colab-api"].detail
    assert "T4" in checks["gpus"].detail and "H100" not in checks["gpus"].detail
    assert "train (T4)" in checks["sessions"].detail
    assert "25.0h" in checks["compute-units"].detail


async def test_no_api_access_is_a_warning_with_the_fix() -> None:
    checks = await _check(Google(access=False))
    assert checks["colab-api"].status == "warn"
    assert "set-quota-project" in checks["colab-api"].detail
    assert "compute-units" in checks  # does not need the API


async def test_an_empty_balance_is_a_warning() -> None:
    assert (await _check(Google(balance=0)))["compute-units"].status == "warn"


async def test_a_login_without_the_colab_scope_fails_and_ends_there() -> None:
    checks = await _check(Google(), scopes=("openid",))
    assert set(checks) == {"login"} and checks["login"].status == "fail"


async def test_no_login_at_all() -> None:
    class NoLogin(AuthProvider):
        async def token(self) -> str:
            raise AuthError("No Google login found.")

    (check,) = await run_live_checks(provider=NoLogin(), transport=Google())
    assert check.status == "fail" and "colabctl auth login" in check.detail


@pytest.mark.parametrize(("status", "code"), [("ok", 0), ("warn", 0), ("fail", 1)])
def test_command_exit_code_and_json(monkeypatch, status: str, code: int) -> None:
    async def live() -> list[Check]:
        return [Check("login", status, "x")]

    monkeypatch.setattr("colabctl.doctor.run_live_checks", live)
    monkeypatch.setattr("colabctl.doctor.run_checks", lambda: [Check("a", "ok", "")])
    result = CliRunner().invoke(cli_mod.app, ["doctor", "--json"])
    assert result.exit_code == code
    assert f'"status": "{status}"' in result.output
