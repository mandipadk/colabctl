"""The scheduled health check names the cause of a failure."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from colabctl.errors import ApiAccessError, AuthError, CapacityUnavailableError, TransportError

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "canary" / "run.py"

pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="not part of the source archive")


@pytest.fixture(scope="module")
def canary():
    spec = importlib.util.spec_from_file_location("canary_run", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (CapacityUnavailableError("none"), "unavailable"),
        (AuthError("expired"), "login"),
        (ApiAccessError("no project"), "login"),
        (TransportError("HTTP 500"), "broken"),
        (RuntimeError("?"), "broken"),
    ],
)
def test_outcomes(canary, error: Exception, outcome: str) -> None:
    assert canary.outcome_of(error) == outcome


def _transports(monkeypatch, canary, *, error: Exception | None, notes: list[str]) -> None:
    class Quiet:
        async def aclose(self) -> None:
            return None

    async def exercise(transport, directory) -> None:
        if error is not None:
            raise error

    async def shapes(transport) -> list[str]:
        return notes

    for name in ("ColabApiTransport", "NativeColabTransport"):
        fake = type(name, (), {"create": staticmethod(lambda *a, **k: Quiet())})
        monkeypatch.setattr(canary, name, fake)

    class Login:
        quota_project_id = "project"

        async def token(self) -> str:
            return "t"

    monkeypatch.setattr(canary, "ADCAuthProvider", Login)
    monkeypatch.setattr(canary, "exercise", exercise)
    monkeypatch.setattr(canary, "check_shapes", shapes)


@pytest.mark.parametrize(
    ("error", "notes", "outcome", "code"),
    [
        (None, [], "healthy", 0),
        (CapacityUnavailableError("none"), [], "unavailable", 0),
        (None, ["new key"], "drift", 1),
        (AuthError("expired"), ["new key"], "login", 1),
        (TransportError("HTTP 500"), [], "broken", 1),
    ],
)
async def test_the_worst_outcome_decides(
    monkeypatch, tmp_path: Path, canary, error, notes, outcome: str, code: int
) -> None:
    _transports(monkeypatch, canary, error=error, notes=notes)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    assert await canary.main() == code
    assert (tmp_path / "out").read_text() == f"outcome={outcome}\n"
