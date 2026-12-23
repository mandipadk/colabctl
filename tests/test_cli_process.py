"""The ``cli`` transport against a real child process standing in for ``colab``."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from colabctl.errors import (
    CapacityUnavailableError,
    CLIError,
    ExecutionTimeoutError,
    RuntimeUnavailableError,
    TooManyAssignmentsError,
)
from colabctl.models import Accelerator, MachineShape, RuntimeSpec
from colabctl.transport.cli import ColabCliTransport
from colabctl.transport.cli.session_file import cli_session_names

STAND_IN = """#!{python}
import sys, time
args = sys.argv[3:]  # after --auth adc
if args[0] == "version":
    print("Version: {version}")
elif args[0] == "exec":
    code = sys.stdin.read()
    print("ARGS", *args)
    exec(code)
elif args[0] == "status":
    print("[colab] Session 'gone' not found.", file=sys.stderr); sys.exit(1)
elif args[0] == "new":
    print({new!r}, file=sys.stderr); sys.exit(1)
"""


def _colab(tmp_path: Path, *, version: str = "0.8.1", new: str = "") -> ColabCliTransport:
    path = tmp_path / "colab"
    path.write_text(STAND_IN.format(python=sys.executable, version=version, new=new))
    path.chmod(0o755)
    return ColabCliTransport(colab_bin=str(path))


async def test_output_streams_and_silence_is_allowed(tmp_path: Path) -> None:
    seen: list[tuple[str, float]] = []
    code = "print('first', flush=True)\ntime.sleep(1)\nprint('second')"
    result = await _colab(tmp_path).execute(
        "s", code, on_output=lambda o: seen.append((o.text, time.monotonic()))
    )
    assert "first" in result.text and "second" in result.text
    first = next(t for text, t in seen if "first" in text)
    second = next(t for text, t in seen if "second" in text)
    assert second - first > 0.8  # arrived as it was printed, not at the end
    limit = int(result.text.split("--timeout ")[1].split()[0])
    assert limit > 7 * 24 * 3600  # the tool's own limit on quiet code is out of the way


async def test_old_versions_are_called_without_the_option_and_warned_about(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    result = await _colab(tmp_path, version="0.5.7").execute("s", "pass")
    assert "--timeout" not in result.text
    assert "silent" in caplog.text or "prints nothing" in caplog.text


async def test_timeout_keeps_what_was_printed(tmp_path: Path) -> None:
    started = time.monotonic()
    with pytest.raises(ExecutionTimeoutError) as info:
        await _colab(tmp_path).execute(
            "s", "print('so far', flush=True)\ntime.sleep(60)", timeout=2
        )
    assert time.monotonic() - started < 10
    assert "so far" in info.value.partial_output


async def test_a_missing_session(tmp_path: Path) -> None:
    colab = _colab(tmp_path)
    assert await colab.status("gone") is None


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("[colab] Backend returned HTTP 503 while allocating A100.", CapacityUnavailableError),
        ("requests.HTTPError: 503 Server Error: Service Unavailable", CapacityUnavailableError),
        ("[colab] Allocation request for A100 timed out.", CapacityUnavailableError),
        ("[colab] Allocation refused (precondition failed).", TooManyAssignmentsError),
        ("something else", CLIError),
    ],
)
async def test_refused_allocations_are_told_apart(
    tmp_path: Path, message: str, expected: type[Exception]
) -> None:
    with pytest.raises(expected) as info:
        await _colab(tmp_path, new=message).allocate(RuntimeSpec(accelerator=Accelerator.A100))
    assert type(info.value) is expected


async def test_high_memory_needs_a_recent_version(tmp_path: Path) -> None:
    spec = RuntimeSpec(accelerator=Accelerator.T4, machine_shape=MachineShape.HIGH_RAM)
    with pytest.raises(CLIError, match=r"0\.8"):
        await _colab(tmp_path, version="0.7.6").allocate(spec)


async def test_exec_on_a_lost_session(tmp_path: Path) -> None:
    code = "print(\"[colab] Session 's' appears to be lost (404/401).\"); sys.exit(1)"
    with pytest.raises(RuntimeUnavailableError):
        await _colab(tmp_path).execute("s", code)


def test_session_file_yields_names_only(tmp_path: Path) -> None:
    path = tmp_path / "sessions.json"
    assert cli_session_names(path) == {}
    path.write_text('{"a": {"endpoint": "e1", "token": "secret"}, "b": 3}')
    assert cli_session_names(path) == {"e1": "a"}
    path.write_text("not json")
    assert cli_session_names(path) == {}
