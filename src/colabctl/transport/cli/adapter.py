"""``ColabCliTransport`` — the sanctioned-default transport over ``google-colab-cli``.

Invokes the ``colab`` executable as an async subprocess and parses its human
stdout via :mod:`colabctl.transport.cli.parser`. Auth defaults to ``adc``. This
transport is intentionally a *thin* adapter:
all output understanding lives in the (golden-tested) parser, and the heavier,
structured-output path lives in the native transport.
"""

from __future__ import annotations

import asyncio
import codecs
import os
import shutil
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

from colabctl.errors import (
    CLIError,
    ExecutionTimeoutError,
    FileTransferError,
    RuntimeUnavailableError,
)
from colabctl.models import (
    Accelerator,
    ExecutionResult,
    MachineShape,
    RuntimeSpec,
    SessionInfo,
    StreamOutput,
)
from colabctl.observability import get_logger
from colabctl.transport.base import Capabilities, OutputCallback, TransportAdapter
from colabctl.transport.cli import parser

_DEFAULT_PROCESS_TIMEOUT = 300.0  # seconds; allocation can take a while
#: ``colab exec`` gives up on a cell after a period of silence (30s by default, 10s before
#: v0.6, where it cannot be changed). Long quiet work is normal, so ask for practically never.
_NO_SILENCE_LIMIT_S = 30 * 24 * 3600
_EXEC_TIMEOUT_SINCE = (0, 6)
_HIGH_MEM_SINCE = (0, 8)
_log = get_logger("transport.cli")


class CLIMissingError(CLIError):
    """google-colab-cli is not installed."""

    code = "CLI_MISSING"


class _ProcessTimeoutError(CLIError):
    """The ``colab`` process outlived its time budget."""


def _not_found(out: str, err: str) -> bool:
    text = f"{out}\n{err}"
    return ("not found" in text and "[colab] Session" in text) or "appears to be lost" in text


class ColabCliTransport(TransportAdapter):
    """Drive Colab through the official ``google-colab-cli``."""

    name = "cli"

    def __init__(
        self,
        *,
        colab_bin: str = "colab",
        auth: str = "adc",
        config_path: str | None = None,
        process_timeout: float = _DEFAULT_PROCESS_TIMEOUT,
    ) -> None:
        self._bin = colab_bin
        self._auth = auth
        self._config_path = config_path
        self._process_timeout = process_timeout
        self._probed = False
        self._version: tuple[int, ...] = ()

    # -- contract -----------------------------------------------------------

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(
            name=self.name,
            interactive=True,
            streaming_output=True,
            headless=True,
            selectable_accelerator=True,
            keepalive=False,
            file_transfer=True,
            notebook_execution=True,
            caveats=[
                "The `colab` tool keeps its own sessions alive; there is no keep-alive to call.",
                "No machine-readable output; stdout is parsed as printed by google-colab-cli "
                f"{parser.OLDEST_CLI_VERSION} to {parser.PINNED_CLI_VERSION}.",
                "Rich outputs (images, dataframes) are not structured via the CLI — "
                "use the api transport for typed Jupyter outputs.",
            ],
        )

    async def allocate(self, spec: RuntimeSpec) -> SessionInfo:
        name = spec.name or f"cc-{uuid.uuid4().hex[:8]}"
        args = ["new", "-s", name, *self._accelerator_args(spec.accelerator)]
        if spec.machine_shape is MachineShape.HIGH_RAM:
            await self._ensure_probed()
            if self._version < _HIGH_MEM_SINCE:
                raise CLIError(
                    "This version of google-colab-cli cannot allocate high-memory machines. "
                    "Upgrade it to 0.8 or newer, or use `-t api`."
                )
            args.append("--high-mem")
        rc, out, err = await self._run(args)
        if rc != 0:
            parser.raise_for_known_errors(stdout=out, stderr=err, returncode=rc, argv=args)
            raise CLIError(
                f"`colab new` failed (exit {rc})", argv=args, returncode=rc, stdout=out, stderr=err
            )
        _, ready = parser.parse_new_output(out)
        if not ready:
            raise CLIError(
                "`colab new` did not report 'Session READY.'",
                argv=args,
                returncode=rc,
                stdout=out,
                stderr=err,
            )
        info = await self.status(name)
        if info is None:
            # Allocation succeeded but status didn't echo it back — synthesize a
            # minimal record so the caller still has a handle.
            return SessionInfo(
                name=name,
                endpoint="",
                accelerator=spec.accelerator,
                variant=spec.variant,
            )
        return info

    async def list_sessions(self) -> list[SessionInfo]:
        rc, out, err = await self._run(["sessions"])
        if rc != 0:
            raise CLIError(
                f"`colab sessions` failed (exit {rc})",
                argv=["sessions"],
                returncode=rc,
                stdout=out,
                stderr=err,
            )
        return parser.parse_sessions_output(out)

    async def status(self, name: str) -> SessionInfo | None:
        rc, out, err = await self._run(["status", "-s", name])
        if rc != 0 and _not_found(out, err):
            return None
        if rc != 0:
            raise CLIError(
                f"`colab status` failed (exit {rc})",
                argv=["status", "-s", name],
                returncode=rc,
                stdout=out,
                stderr=err,
            )
        # Match by name only: another session's status is worse than none.
        return next((s for s in parser.parse_status_output(out) if s.name == name), None)

    async def execute(
        self,
        name: str,
        code: str,
        *,
        timeout: float | None = None,
        on_output: OutputCallback | None = None,
    ) -> ExecutionResult:
        # The CLI reads code from stdin and prints program output with no structured framing,
        # so it is captured as plain stdout. (Typed outputs come from the api transport.)
        await self._ensure_probed()
        args = ["exec", "-s", name]
        if self._version >= _EXEC_TIMEOUT_SINCE:
            args += ["--timeout", str(_NO_SILENCE_LIMIT_S)]
        printed: list[str] = []

        def on_chunk(stream: str, text: str) -> None:
            if stream == "stdout":
                printed.append(text)
            if on_output is not None:
                on_output(StreamOutput(name=stream, text=text))

        try:
            rc, out, err = await self._run(
                args, stdin=code.encode(), timeout=timeout or float("inf"), on_chunk=on_chunk
            )
        except _ProcessTimeoutError as exc:
            raise ExecutionTimeoutError(
                f"The code ran past its {timeout:g}s timeout. It may still be running: the "
                f"`colab` tool cannot interrupt it, so stop the session if it should not be.",
                partial_output="".join(printed),
            ) from exc
        if rc != 0 and _not_found(out, err):
            raise RuntimeUnavailableError(f"Session {name!r} is not running.")
        outputs: list[StreamOutput] = []
        if out:
            outputs.append(StreamOutput(name="stdout", text=out))
        if err:
            outputs.append(StreamOutput(name="stderr", text=err))
        return ExecutionResult(status="ok" if rc == 0 else "error", outputs=list(outputs))

    async def upload(self, name: str, local_path: Path, remote_path: str) -> None:
        args = ["upload", "-s", name, str(local_path), remote_path]
        rc, out, err = await self._run(args)
        if rc != 0 or not parser.parse_upload_ok(out):
            raise FileTransferError(f"upload failed (exit {rc}): {(err or out).strip()[-300:]}")

    async def download(self, name: str, remote_path: str, local_path: Path) -> None:
        args = ["download", "-s", name, remote_path, str(local_path)]
        rc, out, err = await self._run(args)
        if rc != 0 or not parser.parse_download_ok(out):
            raise FileTransferError(f"download failed (exit {rc}): {(err or out).strip()[-300:]}")

    async def stop(self, name: str) -> None:
        args = ["stop", "-s", name]
        rc, out, err = await self._run(args)
        if rc != 0 and _not_found(out, err):
            return  # already gone, which is what was asked for
        if rc != 0:
            raise CLIError(
                f"`colab stop` failed (exit {rc})",
                argv=args,
                returncode=rc,
                stdout=out,
                stderr=err,
            )

    # -- internals ----------------------------------------------------------

    @staticmethod
    def _accelerator_args(accelerator: Accelerator) -> list[str]:
        if accelerator is Accelerator.NONE:
            return []
        if accelerator.is_tpu:
            return ["--tpu", accelerator.value.lower()]
        return ["--gpu", accelerator.value]

    def _global_args(self) -> list[str]:
        args = ["--auth", self._auth]
        if self._config_path is not None:
            args += ["--config", self._config_path]
        return args

    async def _ensure_probed(self) -> None:
        """Probe `colab version` once; warn (don't fail) if it drifts from the pin."""
        if self._probed:
            return
        self._probed = True
        try:
            _, out, _ = await self._run(["version"])
        except CLIError:
            return  # never block real work on a failed probe
        version = parser.parse_version(out)
        self._version = parser.version_tuple(version)
        if version and self._version < _EXEC_TIMEOUT_SINCE:
            _log.warning(
                "google-colab-cli %s drops any code that prints nothing for 10 seconds. Upgrade "
                "it with `uv tool upgrade google-colab-cli`, or use `-t api`.",
                version,
            )
        elif version and not parser.is_tested_version(version):
            _log.warning(
                "google-colab-cli %s differs from the versions colabctl was tested with "
                "(%s to %s); if something is misread, install %s.",
                version,
                parser.OLDEST_CLI_VERSION,
                parser.PINNED_CLI_VERSION,
                parser.PINNED_CLI_VERSION,
            )

    def _resolve_bin(self) -> str:
        """Resolve the ``colab`` executable: colabctl's own environment first, then PATH.

        ``colabctl[cli]`` depends on google-colab-cli, so the copy installed beside colabctl
        is the version it was tested with, whereas one on PATH can be years apart. (An
        installed tool's own scripts are usually not on PATH, hence looking next to
        ``sys.executable``.) A path given explicitly is used as is.
        """
        if self._bin == Path(self._bin).name:
            sibling = Path(sys.executable).parent / self._bin
            if sibling.exists():
                return str(sibling)
        return shutil.which(self._bin) or self._bin  # missing: a friendly CLIError below

    async def _run(
        self,
        args: list[str],
        *,
        stdin: bytes | None = None,
        timeout: float | None = None,
        on_chunk: Callable[[str, str], None] | None = None,
    ) -> tuple[int, str, str]:
        if args and args[0] != "version":
            await self._ensure_probed()
        argv = [self._resolve_bin(), *self._global_args(), *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "PYTHONUNBUFFERED": "1"},  # so output can be streamed
            )
        except FileNotFoundError as exc:
            raise CLIMissingError(
                f"`{self._bin}` (google-colab-cli) isn't installed, and the `cli` transport "
                "drives Colab through it. Either install it alongside colabctl:\n"
                '    uv tool install "colabctl[all]"\n'
                "or use a transport that needs no external binary:\n"
                "    colabctl -t api ...        # Google's official Colab API\n"
                "    colabctl -t browser ...    # a logged-in Colab tab",
                argv=argv,
            ) from exc

        collected: dict[str, list[str]] = {"stdout": [], "stderr": []}

        async def _read(name: str, stream: asyncio.StreamReader | None) -> None:
            assert stream is not None
            decode = codecs.getincrementaldecoder("utf-8")(errors="replace").decode
            while chunk := await stream.read(65536):
                text = decode(chunk)
                collected[name].append(text)
                if on_chunk is not None and text:
                    on_chunk(name, text)

        async def _talk() -> int:
            if stdin is not None:
                assert proc.stdin is not None
                try:
                    proc.stdin.write(stdin)
                    await proc.stdin.drain()
                    proc.stdin.close()
                except (BrokenPipeError, ConnectionResetError):
                    pass  # it exited without reading; its exit code says why
            await asyncio.gather(_read("stdout", proc.stdout), _read("stderr", proc.stderr))
            return await proc.wait()

        budget = timeout if timeout is not None else self._process_timeout
        try:
            returncode = await asyncio.wait_for(
                _talk(), timeout=None if budget == float("inf") else budget
            )
        except TimeoutError as exc:
            raise _ProcessTimeoutError(
                f"`colab {args[0]}` timed out after {budget:g}s", argv=argv
            ) from exc
        finally:
            if proc.returncode is None:  # timed out or cancelled: never leave it behind
                proc.kill()
                await proc.wait()
        return returncode, "".join(collected["stdout"]), "".join(collected["stderr"])
