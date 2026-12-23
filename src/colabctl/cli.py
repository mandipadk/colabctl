"""``colabctl`` command-line interface (Typer), built on the SDK.

Every command runs through the same :class:`ColabClient` the SDK exposes, so the
CLI and library behave identically. ``--transport`` chooses how Colab is reached; the
default works it out per session. The client factory is module-level so tests can
inject a fake transport.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import time
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import httpx
import typer

from colabctl import __version__
from colabctl.auth.base import ADC_LOGIN_SCOPES, AuthProvider
from colabctl.auth.diagnostics import COLABORATORY_SCOPE, DRIVE_FILE_SCOPE, scopes_of, token_info
from colabctl.autostop import format_duration, parse_duration
from colabctl.backends.base import Backend, JobResult, JobSpec
from colabctl.backends.factory import BACKEND_NAMES, build_backend, build_router
from colabctl.backends.router import BackendRouter
from colabctl.errors import ColabctlError, ConfigurationError, UnsupportedOperationError
from colabctl.models import (
    Accelerator,
    CcuInfo,
    ErrorOutput,
    ExecutionResult,
    MachineShape,
    Output,
    SessionInfo,
)
from colabctl.observability import show_warnings
from colabctl.scripts import build_prelude, install, parse_env, parse_mapping
from colabctl.sdk.client import (
    ColabClient,
    ColabSession,
    _resolve_accelerator,
    _resolve_ladder,
    default_transport_name,
)
from colabctl.spend import spend_report

if TYPE_CHECKING:
    from colabctl.jobs.backend import DetachedColabBackend

app = typer.Typer(
    name="colabctl",
    help="Programmatic control of Google Colab — run code, manage runtimes, sync files.",
    no_args_is_help=True,
    add_completion=False,
)

_T = TypeVar("_T")


@dataclass
class _State:
    transport: str
    auth: str
    colab_bin: str


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"colabctl {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    ctx: typer.Context,
    transport: str | None = typer.Option(
        None,
        "--transport",
        "-t",
        help="How to reach Colab: auto (default) | api | cli | native | browser. "
        "Also settable with COLABCTL_TRANSPORT.",
    ),
    auth: str = typer.Option("adc", "--auth", help="Auth strategy for the CLI transport"),
    colab_bin: str = typer.Option("colab", "--colab-bin", help="Path to the `colab` executable"),
    show_version: bool = typer.Option(
        False, "--version", callback=_print_version, is_eager=True, help="Show the version and exit"
    ),
) -> None:
    ctx.obj = _State(
        transport=(transport or default_transport_name()).lower(), auth=auth, colab_bin=colab_bin
    )
    show_warnings()
    _maybe_skill_hint()


def _maybe_skill_hint() -> None:
    """Once per colabctl version, suggest installing the Agent Skill (never write silently)."""
    import os

    if os.environ.get("COLABCTL_NO_SKILL_HINT"):
        return
    try:
        from colabctl import skills
        from colabctl.state import default_home

        if not skills.needs_hint():
            return
        marker = default_home() / f".skill-hint-{__version__}"
        if marker.exists():
            return
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        typer.secho(
            "tip: run `colabctl skill install` so AI agents (Claude Code) can discover "
            "colabctl's commands. Silence with COLABCTL_NO_SKILL_HINT=1.",
            fg=typer.colors.YELLOW,
            err=True,
        )
    except Exception:
        pass  # a hint must never break a command


def _make_client(state: _State) -> ColabClient:
    """Build a client for the chosen transport (patched in tests)."""
    return ColabClient(
        transport_name=state.transport, auth_mode=state.auth, colab_bin=state.colab_bin
    )


def _fail(message: str, hint: str | None = None) -> typer.Exit:
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    if hint:
        typer.secho(hint, fg=typer.colors.YELLOW, err=True)
    return typer.Exit(1)


def _run(coro: Coroutine[Any, Any, _T]) -> _T:
    try:
        return asyncio.run(coro)
    except ColabctlError as exc:
        raise _fail(str(exc), exc.remediation) from exc
    except httpx.TransportError as exc:
        raise _fail(
            f"could not reach the server ({type(exc).__name__}).", "Check the network and retry."
        ) from exc
    except KeyboardInterrupt:
        typer.secho("interrupted", fg=typer.colors.YELLOW, err=True)
        raise typer.Exit(130) from None


def _say(message: str) -> None:
    """A progress note: on stderr, so piped output stays clean."""
    typer.secho(f"[colabctl] {message}", fg=typer.colors.BRIGHT_BLACK, err=True)


def _fmt_session(info: SessionInfo) -> str:
    memory = " (high memory)" if info.machine_shape is MachineShape.HIGH_RAM else ""
    line = (
        f"[{info.name}] {info.endpoint} | Hardware: {info.hardware_label}{memory} "
        f"| Variant: {info.variant.value}"
    )
    if info.status.value != "UNKNOWN":
        line += f" | Status: {info.status.value}"
    return line


def _echo_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, default=str))


# Options shared by every command that allocates a runtime.
_GPU_HELP = "Accelerator, 'cpu', or a fallback ladder like 'A100,L4,T4'"
_WAIT = typer.Option(
    None, "--wait", help="If nothing asked for is free, keep trying this long (e.g. 30m, 2h)"
)
_HIGH_MEM = typer.Option(False, "--high-mem", help="High-memory machine (CPU, T4 and A100 only)")
_AUTOSTOP = typer.Option(
    None, "--autostop", help="Release the runtime once idle this long, even if this machine is off"
)
_MAX_LIFETIME = typer.Option(
    None, "--max-lifetime", help="Release the runtime after this long, busy or not (e.g. 6h)"
)
_JSON = typer.Option(False, "--json", help="Print machine-readable JSON")


def _seconds(text: str | None) -> int | None:
    return parse_duration(text) if text is not None else None


def _emit(result_text: str, stderr_text: str) -> None:
    if result_text:
        typer.echo(result_text, nl=not result_text.endswith("\n"))
    if stderr_text:
        typer.echo(stderr_text, err=True, nl=not stderr_text.endswith("\n"))


class _StreamPrinter:
    """An ``on_output`` callback that prints outputs live as they stream in.

    Records whether it printed anything, so the caller can fall back to a single buffered
    emit for transports that don't stream (then the output isn't lost or doubled).
    """

    def __init__(self) -> None:
        self.printed = False
        self.ended_line = True

    def __call__(self, output: Output) -> None:
        if isinstance(output, ErrorOutput):
            return  # reported once, at the end
        text = getattr(output, "text", None)
        if text is None:  # a displayed value: show its plain form, as a console would
            plain = getattr(output, "data", {}).get("text/plain")
            plain = "".join(plain) if isinstance(plain, list) else plain
            text = f"{plain}\n" if plain else None
        if not text:
            return
        self.printed = True
        self.ended_line = text.endswith("\n")
        typer.echo(text, nl=False, err=getattr(output, "name", "") == "stderr")


def _print_error(error: ErrorOutput) -> None:
    """The Python traceback as Python prints it (colours only on a terminal)."""
    text = "\n".join(error.traceback) or f"{error.ename}: {error.evalue}"
    typer.echo(text, err=True)


def _finish_run(result: ExecutionResult, printer: _StreamPrinter) -> None:
    """Finish a `run`/`exec`: if output streamed live, just cap it (and surface a concise
    error on failure); otherwise emit the buffered result once (non-streaming transports)."""
    if printer.printed:
        if not printer.ended_line:
            typer.echo("")
    else:
        _emit(result.text, result.stderr)
    if not result.ok and result.error:
        _print_error(result.error)
    if result.output_gap:
        _say("the connection dropped and was restored; some output may be missing above")
    if not result.ok:
        raise typer.Exit(1)


@app.command()
def version() -> None:
    """Print the colabctl version."""
    typer.echo(f"colabctl {__version__}")


skill_app = typer.Typer(
    name="skill",
    help="Install the colabctl Agent Skill so AI agents (Claude Code) can discover its commands.",
    no_args_is_help=True,
)
app.add_typer(skill_app, name="skill")


@skill_app.command("install")
def skill_install(
    scope: str = typer.Option("user", "--scope", help="'user' (~/.claude/skills) or 'project'"),
    project: bool = typer.Option(False, "--project", help="Shortcut for --scope project"),
    force: bool = typer.Option(False, "--force", help="Re-copy even if already up to date"),
) -> None:
    """Copy the bundled colabctl Agent Skill into a Claude Code skills directory."""
    from colabctl import skills

    sc = "project" if project else scope
    try:
        res = skills.install(sc, force=force)
    except (FileNotFoundError, ValueError) as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    if res.action == "current":
        typer.echo(f"colabctl skill already up to date at {res.path} (use --force to re-copy)")
        return
    typer.echo(f"{res.action} colabctl skill at {res.path}")
    typer.echo("Open a new Claude Code session to pick it up; the agent can then use colabctl.")


@skill_app.command("status")
def skill_status() -> None:
    """Show where the colabctl skill is installed and its version."""
    from colabctl import skills

    for sc in ("user", "project"):
        version = skills.installed_version(sc)
        label = f"v{version}" if version else "not installed"
        typer.echo(f"{sc:<8} {skills.target_dir(sc)}  ->  {label}")
    typer.echo(f"bundled  v{__version__}")


@skill_app.command("uninstall")
def skill_uninstall(
    scope: str = typer.Option("user", "--scope", help="'user' or 'project'"),
    project: bool = typer.Option(False, "--project", help="Shortcut for --scope project"),
) -> None:
    """Remove the installed colabctl skill."""
    from colabctl import skills

    sc = "project" if project else scope
    if skills.uninstall(sc):
        typer.echo(f"removed colabctl skill from {skills.target_dir(sc)}")
    else:
        typer.echo(f"no colabctl skill installed at {skills.target_dir(sc)}")


@app.command()
def cost(
    gpu: str = typer.Option("A100", "--gpu", help="Accelerator to price (T4/L4/A100/H100)"),
    spot: bool = typer.Option(False, "--spot", help="Show interruptible/spot rates instead"),
    allow: str | None = typer.Option(
        None, "--allow", help="Restrict to these backends (comma-separated)"
    ),
    live: bool = typer.Option(
        False, "--live", help="Pull fresh prices from the live market feed (ComputePrices)"
    ),
) -> None:
    """Estimate GPU cost per backend, cheapest first — the dry-run price view.

    Defaults to the offline static table (deterministic, the trusted routing floor); ``--live``
    overlays the cached, plausibility-guarded market feed. Never launches anything; prices are
    ranking estimates, not binding quotes.
    """
    from colabctl.cost import default_catalog

    accel = _resolve_accelerator(gpu, None, default=Accelerator.A100)
    backends = [n.strip() for n in allow.split(",") if n.strip()] if allow else None

    async def _go() -> None:
        rows = await default_catalog(live=live).per_backend(accel, spot=spot, backends=backends)
        tier = "spot" if spot else "on-demand"
        if not rows:
            typer.echo(f"No {tier} price data for {accel.value}.")
            return
        typer.echo(f"{accel.value} {tier} estimate ($/hr, cheapest first):")
        for r in rows:
            typer.echo(f"  {r.provider:<8} ${r.rate(spot=spot):>6.2f}/hr  [{r.source}]")

    _run(_go())


@app.command()
def spend(
    days: int | None = typer.Option(
        None, "--days", help="Only count spend in the last N days (default: all time)"
    ),
) -> None:
    """Show the cross-backend USD spend ledger (estimated)."""
    from datetime import timedelta

    from colabctl.state import StateStore, utcnow

    store = StateStore()
    since = (utcnow() - timedelta(days=days)) if days else None
    total = store.total_spend_usd(since=since)
    records = [r for r in store.list_spend() if since is None or r.at >= since]
    window = f" (last {days}d)" if days else ""
    typer.echo(f"estimated spend{window}: ${total:.2f} across {len(records)} allocation(s)")
    for r in records[-10:]:
        ts = r.at.strftime("%Y-%m-%d %H:%M")
        typer.echo(f"  {ts}  {r.backend:<8} {r.accelerator.value:<5} ${r.est_cost_usd:>6.2f}")


@app.command()
def audit(
    job: str | None = typer.Option(None, "--job", help="Only events for this job id"),
    days: int | None = typer.Option(None, "--days", help="Only events in the last N days"),
    limit: int = typer.Option(30, "--limit", help="Max events to show (most recent)"),
) -> None:
    """Show the append-only lifecycle+cost audit ledger (submit/resume/run/...)."""
    from datetime import timedelta

    from colabctl.state import StateStore, utcnow

    store = StateStore()
    since = (utcnow() - timedelta(days=days)) if days else None
    events = store.list_audit(job_id=job, since=since)
    cost = store.audit_cost_usd(job_id=job, since=since)
    scope = f" job={job}" if job else ""
    window = f" last {days}d" if days else ""
    typer.echo(f"audit{scope}{window}: {len(events)} event(s), ${cost:.2f} recorded cost")
    for e in events[-limit:]:
        ts = e.at.strftime("%Y-%m-%d %H:%M:%S")
        inc = f" inc{e.incarnation}" if e.incarnation is not None else ""
        money = f" ${e.cost_usd:.2f}" if e.cost_usd is not None else ""
        who = e.job_id or e.session_id or ""
        typer.echo(
            f"  {ts}  {e.action:<9}{inc} {(e.backend or ''):<8} {who}{money}"
            + (f"  — {e.detail}" if e.detail else "")
        )


@app.command()
def doctor(
    offline: bool = typer.Option(False, "--offline", help="Skip the checks that contact Google"),
    json_: bool = _JSON,
) -> None:
    """Find out why something will not run: login, API access, GPUs, balance, tools, state."""
    from colabctl.doctor import overall_status, run_checks, run_live_checks

    checks = run_checks()
    if not offline:
        checks = _run(run_live_checks()) + checks
    worst = overall_status(checks)
    if json_:
        _echo_json({"status": worst, "checks": [c.to_dict() for c in checks]})
    else:
        colors = {"ok": typer.colors.GREEN, "warn": typer.colors.YELLOW, "fail": typer.colors.RED}
        for c in checks:
            typer.secho(f"  [{c.status:^4}] {c.name:<13} {c.detail}", fg=colors.get(c.status))
        typer.secho(f"doctor: {worst}", fg=colors.get(worst))
    if worst == "fail":
        raise typer.Exit(1)


@app.command(name="spot-risk")
def spot_risk(
    gpu: str | None = typer.Option(None, "--gpu", help="One accelerator (default: all)"),
) -> None:
    """Spot interruption-rate + savings per accelerator (AWS EC2 reference, directional).

    Helps decide whether a GPU's spot tier is worth it: prefer high savings among accelerators
    whose interruption bucket is low. AWS-specific, so treat it as a directional reference for
    colabctl's own spot backends (RunPod/Vast), not a per-backend guarantee.
    """
    from colabctl.cost.risk import SpotRiskSource

    accel = _resolve_accelerator(gpu, None, default=Accelerator.A100) if gpu else None

    async def _go() -> None:
        rows = await SpotRiskSource().risk(accelerator=accel)
        if not rows:
            typer.echo("No spot-risk data (feed unreachable).")
            return
        typer.echo("spot interruption / savings (AWS EC2 reference, directional):")
        for r in rows:
            typer.echo(
                f"  {r.accelerator.value:<5} interruption {r.range_label:<7}  "
                f"savings ~{r.savings_pct}%  (n={r.samples})"
            )

    _run(_go())


def _latest_pypi_version() -> str | None:
    """The latest colabctl version on PyPI (None if unreachable). Patched in tests."""
    import urllib.request

    try:
        with urllib.request.urlopen("https://pypi.org/pypi/colabctl/json", timeout=10) as resp:
            return str(json.load(resp)["info"]["version"])
    except Exception:
        return None


def _upgrade_command(method: str) -> list[str]:
    """The upgrade command for the detected (or chosen) installer: pip or uv-tool."""
    sp, exe = sys.prefix.replace("\\", "/"), sys.executable.replace("\\", "/")
    use_uv = method == "uv" or (
        method == "auto"
        and shutil.which("uv") is not None
        and ("uv/tools" in sp or "uv/tools" in exe)  # a uv-tool-managed venv
    )
    if use_uv:
        return ["uv", "tool", "upgrade", "colabctl"]
    return [sys.executable, "-m", "pip", "install", "--upgrade", "colabctl"]


@app.command()
def update(
    check: bool = typer.Option(
        False, "--check", help="Only report whether a newer version exists; don't upgrade"
    ),
    method: str = typer.Option(
        "auto", "--method", help="Upgrade via: auto (detect) | pip | uv (uv tool)"
    ),
) -> None:
    """Upgrade colabctl to the latest version on PyPI."""
    current = __version__
    latest = _latest_pypi_version()
    typer.echo(f"installed: {current}")
    typer.echo(f"latest:    {latest or '(could not reach PyPI)'}")
    if latest is not None and latest == current:
        typer.echo("colabctl is up to date.")
        return
    if check:
        if latest is not None:
            typer.echo("a newer version is available; run `colabctl update` to upgrade.")
        return
    if latest is None:
        typer.secho("could not determine the latest version (PyPI unreachable).", err=True)
        raise typer.Exit(1)
    cmd = _upgrade_command(method)
    typer.echo("running: " + " ".join(cmd), err=True)
    raise typer.Exit(subprocess.call(cmd))


auth_app = typer.Typer(
    name="auth",
    help="Set up and inspect Colab/Drive credentials (ADC).",
    no_args_is_help=True,
)
app.add_typer(auth_app, name="auth")


def _adc_provider() -> AuthProvider:
    """Build the ADC auth provider (patched in tests)."""
    from colabctl.auth import ADCAuthProvider

    return ADCAuthProvider()


@auth_app.command("scopes")
def auth_scopes() -> None:
    """Print the gcloud ADC login command with the scopes colabctl needs."""
    typer.echo("gcloud auth application-default login --scopes=" + ",".join(ADC_LOGIN_SCOPES))


@auth_app.command("login")
def auth_login() -> None:
    """Run the gcloud ADC login with colabctl's scopes (one-time per machine)."""
    cmd = [
        "gcloud",
        "auth",
        "application-default",
        "login",
        "--scopes=" + ",".join(ADC_LOGIN_SCOPES),
    ]
    typer.echo("running: " + " ".join(cmd), err=True)
    try:
        code = subprocess.call(cmd)
    except FileNotFoundError as exc:
        typer.secho(
            "gcloud not found on PATH. Install the Google Cloud SDK, then run:",
            fg=typer.colors.RED,
            err=True,
        )
        typer.echo(" ".join(cmd))
        raise typer.Exit(1) from exc
    raise typer.Exit(code)


@auth_app.command("status")
def auth_status() -> None:
    """Show the ADC account, scopes, quota project, and Colab/Drive readiness."""

    async def _go() -> None:
        provider = _adc_provider()
        try:
            token = await provider.token()
        except ColabctlError as exc:
            typer.secho(f"ADC not available: {exc}", fg=typer.colors.RED, err=True)
            typer.echo("Set it up with:  colabctl auth login")
            raise typer.Exit(1) from exc
        info = await token_info(token)
        scopes = scopes_of(info)
        has_colab = COLABORATORY_SCOPE in scopes
        has_drive = DRIVE_FILE_SCOPE in scopes
        quota = provider.quota_project_id
        typer.echo(f"account:       {info.get('email', '(unknown)')}")
        typer.echo(f"colaboratory:  {'yes' if has_colab else 'NO  (Colab will refuse this login)'}")
        typer.echo(f"drive.file:    {'yes' if has_drive else 'NO  (Drive checkpoints will fail)'}")
        typer.echo(f"quota project: {quota or 'NOT SET  (the Colab and Drive APIs will refuse)'}")
        if not (has_colab and has_drive):
            typer.echo("→ fix scopes:  colabctl auth login")
        if quota is None:
            typer.echo("→ fix quota:   gcloud auth application-default set-quota-project PROJECT")
            typer.echo(
                "               PROJECT must be one this account can use, with the Colab API "
                "(colaboratory.googleapis.com) and, for checkpoints, the Drive API enabled. If "
                "gcloud reports a permission error on a different project, run "
                "`gcloud config unset billing/quota_project` first."
            )

    _run(_go())


@app.command()
def gpus(ctx: typer.Context, json_: bool = _JSON) -> None:
    """Show the accelerators Colab offers and which of them this account may use."""
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            transport: Any = client.transport
            if not hasattr(transport, "runtime_specs"):
                raise UnsupportedOperationError("`gpus` needs the official API (`-t api`).")
            tier, specs = await asyncio.gather(transport.subscription(), transport.runtime_specs())
        if json_:
            _echo_json({"tier": tier, "accelerators": [s.model_dump(mode="json") for s in specs]})
            return
        rows: dict[Accelerator, dict[MachineShape, bool]] = {}
        for spec in specs:
            rows.setdefault(spec.accelerator, {})[spec.machine_shape] = spec.eligible
        typer.echo(f"Colab plan: {tier.replace('_', ' ').title().replace(' Plus', '+')}")
        order = {a: i for i, a in enumerate(Accelerator)}
        for acc, shapes in sorted(rows.items(), key=lambda kv: order[kv[0]]):
            allowed = any(shapes.values())
            memory = "  (--high-mem available)" if shapes.get(MachineShape.HIGH_RAM) else ""
            typer.echo(f"  {acc.label:<5} {'yes' if allowed else 'not on this plan'}{memory}")
        typer.echo("'yes' means allowed, not necessarily free at this moment.")

    _run(_go())


@app.command()
def quota(ctx: typer.Context, json_: bool = _JSON) -> None:
    """Show Colab compute-unit balance, burn rate, runway, and entitled accelerators."""
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            info = await client.quota()
            if info is None:
                typer.echo(
                    f"The {client.transport.name!r} transport cannot read compute units; "
                    "`-t api` can."
                )
                return
            if json_:
                _echo_json(info)
                return
            ccu = CcuInfo.from_raw(info)
            lines: list[str] = []
            if ccu is not None:
                if ccu.current_balance is not None:
                    lines.append(f"balance:     {ccu.current_balance:.2f} compute units")
                if ccu.consumption_rate_hourly is not None:
                    lines.append(f"burn rate:   {ccu.consumption_rate_hourly:.2f} / hour")
                if ccu.runway_hours is not None:
                    lines.append(f"runway:      ~{ccu.runway_hours:.1f} hours")
                if ccu.assignments_count is not None:
                    lines.append(f"assignments: {ccu.assignments_count}")
                if ccu.eligible_gpus:
                    lines.append(f"GPUs:        {', '.join(ccu.eligible_gpus)}")
                if ccu.eligible_tpus:
                    lines.append(f"TPUs:        {', '.join(ccu.eligible_tpus)}")
                if ccu.ineligible_gpus:
                    lines.append(f"GPUs (n/a):  {', '.join(ccu.ineligible_gpus)}")
            if lines:
                for line in lines:
                    typer.echo(line)
            else:  # unknown shape — fall back to raw passthrough
                _echo_json(info)

    _run(_go())


async def _spend_guard(client: ColabClient, gpu: str, yes: bool) -> None:
    """Refuse an allocation that would likely fail on spend, unless ``yes``.

    No-op where the balance cannot be read: a guard must not be what stops a run.
    """
    try:
        ccu = CcuInfo.from_raw(await client.quota())
    except ColabctlError:
        return
    if ccu is None:
        return
    ladder = _resolve_ladder(gpu, None, default=Accelerator.T4)
    blockers, warnings = spend_report(ccu, ladder)
    for warning in warnings:
        typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW, err=True)
    if blockers and not yes:
        for blocker in blockers:
            typer.secho(f"blocked: {blocker}", fg=typer.colors.RED, err=True)
        typer.secho("Re-run with --yes to allocate anyway.", fg=typer.colors.YELLOW, err=True)
        raise typer.Exit(1)


@app.command()
def run(
    ctx: typer.Context,
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="Local .py file to run"),
    args: list[str] = typer.Argument(None, help="Arguments for the script, after `--`"),
    gpu: str = typer.Option("T4", "--gpu", help=_GPU_HELP),
    keep: bool = typer.Option(False, "--keep", help="Leave the runtime running afterwards"),
    name: str | None = typer.Option(None, "--name", "-s", help="Session name"),
    req: list[str] = typer.Option([], "--req", "-r", help="pip requirement (repeatable)"),
    env: list[str] = typer.Option(
        [], "--env", "-e", help="KEY=VALUE, or KEY to pass this machine's value (repeatable)"
    ),
    upload: list[str] = typer.Option(
        [], "--upload", help="File or folder to send first, as LOCAL[:REMOTE] (repeatable)"
    ),
    download: list[str] = typer.Option(
        [], "--download", help="File or folder to fetch at the end, as REMOTE[:LOCAL] (repeatable)"
    ),
    timeout: float | None = typer.Option(None, "--timeout", help="Execution timeout (seconds)"),
    wait: str | None = _WAIT,
    high_mem: bool = _HIGH_MEM,
    autostop: str | None = _AUTOSTOP,
    max_lifetime: str | None = _MAX_LIFETIME,
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the spend guard (allocate anyway)"),
) -> None:
    """Allocate a runtime, run a local file on it, then release it (unless --keep).

    Put the script's own arguments after `--`:
    `colabctl run train.py --gpu L4 -- --epochs 3`.
    """
    state: _State = ctx.obj

    async def _go() -> None:
        environ = parse_env(env)
        uploads = [parse_mapping(item, option="--upload") for item in upload]
        downloads = [parse_mapping(item, option="--download") for item in download]
        for local, _ in uploads:
            if not Path(local).exists():
                raise ConfigurationError(f"--upload: {local} does not exist.")
        async with _make_client(state) as client:
            await _spend_guard(client, gpu, yes)
            session = await client.allocate(
                gpu=gpu,
                name=name,
                keep=keep,
                wait=_seconds(wait),
                high_mem=high_mem,
                idle_timeout=_seconds(autostop),
                max_lifetime=_seconds(max_lifetime),
                on_progress=_say,
            )
            async with session:
                for local, remote in uploads:
                    _say(f"uploading {local}")
                    await session.upload(local, remote)
                if req:
                    _say(f"installing {', '.join(req)}")
                    await install(session, req)
                prelude = build_prelude(script=file.name, args=args, env=environ)
                await session.run(prelude)
                printer = _StreamPrinter()
                result: ExecutionResult | None = None
                try:
                    result = await session.run_file(file, timeout=timeout, on_output=printer)
                finally:
                    # Also after an error or a timeout: the runtime, with everything on it, is
                    # about to go. An error here must not hide the first one.
                    interrupted = isinstance(sys.exc_info()[1], asyncio.CancelledError)
                    for remote, local in [] if interrupted else downloads:
                        _say(f"downloading {remote}")
                        try:
                            await _download_any(session, remote, Path(local))
                        except ColabctlError as exc:
                            if result is not None and result.ok:
                                raise
                            _say(f"could not download {remote}: {exc}")
                if keep:
                    _say(
                        f"left running as {session.name}; release it: colabctl stop {session.name}"
                    )
                _finish_run(result, printer)

    _run(_go())


async def _download_any(session: ColabSession, remote: str, local: Path) -> None:
    """Fetch ``remote`` whether it is a file or a folder."""
    path = remote if remote.startswith("/") else f"/content/{remote}"
    kind = await session.run(f"print(__import__('os').path.isdir({path!r}))\n", timeout=60)
    await session.download(path, local, recursive="True" in kind.text)


@app.command(name="exec")
def exec_(
    ctx: typer.Context,
    session: str = typer.Option(..., "--session", "-s", help="Existing session name"),
    code: str | None = typer.Option(None, "--code", "-c", help="Code to run (else read stdin)"),
    file: Path | None = typer.Option(
        None, "--file", "-f", exists=True, dir_okay=False, help="Local .py file to run"
    ),
    env: list[str] = typer.Option(
        [], "--env", "-e", help="KEY=VALUE, or KEY to pass this machine's value (repeatable)"
    ),
    timeout: float | None = typer.Option(
        None, "--timeout", help="Interrupt the code after this many seconds"
    ),
) -> None:
    """Run code on an existing session (from --code, --file or stdin).

    Variables persist between calls, as in a notebook.
    """
    state: _State = ctx.obj
    if code is not None and file is not None:
        raise typer.BadParameter("give --code or --file, not both")
    if file is not None:
        source = file.read_text()
    else:
        source = code if code is not None else sys.stdin.read()

    async def _go() -> None:
        environ = parse_env(env)
        async with _make_client(state) as client:
            target = client.attach(session)
            if environ:
                await target.run(build_prelude(env=environ))
            printer = _StreamPrinter()
            result = await target.run(source, timeout=timeout, on_output=printer)
            _finish_run(result, printer)

    _run(_go())


@app.command()
def new(
    ctx: typer.Context,
    gpu: str = typer.Option("T4", "--gpu", help=_GPU_HELP),
    name: str | None = typer.Option(None, "--name", "-s", help="Session name"),
    wait: str | None = _WAIT,
    high_mem: bool = _HIGH_MEM,
    autostop: str | None = _AUTOSTOP,
    max_lifetime: str | None = _MAX_LIFETIME,
    runtime_version: str | None = typer.Option(
        None, "--runtime-version", help="Pin the Colab image, e.g. 2026.07"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the spend guard (allocate anyway)"),
    json_: bool = _JSON,
) -> None:
    """Allocate a runtime and leave it running (use it with `exec -s NAME`)."""
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            await _spend_guard(client, gpu, yes)
            session = await client.allocate(
                gpu=gpu,
                name=name,
                keep=True,
                wait=_seconds(wait),
                high_mem=high_mem,
                idle_timeout=_seconds(autostop),
                max_lifetime=_seconds(max_lifetime),
                runtime_version=runtime_version,
                on_progress=_say,
            )
            info = session.info
            if json_:
                _echo_json(info.summary() if info else {"name": session.name})
            else:
                typer.echo(_fmt_session(info) if info else f"[{session.name}] READY")

    _run(_go())


@app.command()
def autostop(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Session name"),
    idle: str | None = typer.Option(None, "--idle", help="Release once idle this long (e.g. 30m)"),
    max_lifetime: str | None = _MAX_LIFETIME,
    off: bool = typer.Option(False, "--off", help="Cancel automatic shutdown"),
) -> None:
    """Have a running session release itself when idle or too old.

    The timer runs on the runtime, so it works even if this machine is asleep or offline.
    """
    state: _State = ctx.obj
    limits = [_seconds(idle), _seconds(max_lifetime)] if not off else [None, None]
    if off == bool(idle or max_lifetime):
        raise typer.BadParameter("give --idle and/or --max-lifetime, or --off")

    async def _go() -> None:
        async with _make_client(state) as client:
            await client.attach(name).autostop(idle=limits[0], max_lifetime=limits[1])
        if off:
            typer.echo(f"{name} will no longer shut down by itself.")
            return
        when = [f"once idle for {format_duration(limits[0])}"] if limits[0] else []
        when += [f"{format_duration(limits[1])} from now at the latest"] if limits[1] else []
        typer.echo(f"{name} will release itself {' or '.join(when)}.")

    _run(_go())


@app.command()
def sessions(ctx: typer.Context, json_: bool = _JSON) -> None:
    """List every runtime on the account, whatever created it."""
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            items = await client.list_sessions()
        if json_:
            _echo_json([info.summary() for info in items])
            return
        if not items:
            typer.echo("No active sessions.")
        for info in items:
            typer.echo(_fmt_session(info))

    _run(_go())


@app.command()
def status(
    ctx: typer.Context, name: str = typer.Argument(..., help="Session name"), json_: bool = _JSON
) -> None:
    """Show one session's status (exits with 1 if it is not running)."""
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            info = await client.attach(name).status()
        if json_:
            _echo_json(info.summary() if info is not None else None)
        else:
            typer.echo(_fmt_session(info) if info is not None else f"Session {name!r} not found.")
        if info is None:
            raise typer.Exit(1)

    _run(_go())


@app.command()
def stop(ctx: typer.Context, names: list[str] = typer.Argument(..., help="Session names")) -> None:
    """Stop sessions and release their runtimes."""
    state: _State = ctx.obj

    async def _go() -> None:
        failed = False
        async with _make_client(state) as client:
            for name in names:
                try:
                    await client.attach(name).stop()
                except ColabctlError as exc:  # one failure must not leave the rest running
                    failed = True
                    typer.secho(f"error: {name}: {exc}", fg=typer.colors.RED, err=True)
                else:
                    typer.echo(f"Stopped {name}.")
        if failed:
            raise typer.Exit(1)

    _run(_go())


@app.command()
def upload(
    ctx: typer.Context,
    session: str = typer.Argument(..., help="Session name"),
    local: Path = typer.Argument(..., exists=True, help="Local file or folder"),
    remote: str = typer.Argument(..., help="Destination; relative paths are under /content"),
    exclude: list[str] = typer.Option(
        [], "--exclude", help="Glob pattern to leave out of a folder (repeatable)"
    ),
) -> None:
    """Upload a file or folder to a session's runtime.

    Folders leave out .git, virtual environments, node_modules and caches.
    """
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            await client.attach(session).upload(local, remote, exclude=tuple(exclude))
            typer.echo(f"Uploaded {local} -> {remote}")

    _run(_go())


@app.command()
def download(
    ctx: typer.Context,
    session: str = typer.Argument(..., help="Session name"),
    remote: str = typer.Argument(..., help="File or folder; relative paths are under /content"),
    local: Path = typer.Argument(..., help="Local destination"),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Download a whole folder"),
) -> None:
    """Download a file, or a folder with -r, from a session's runtime."""
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            await client.attach(session).download(remote, local, recursive=recursive)
            typer.echo(f"Downloaded {remote} -> {local}")

    _run(_go())


@app.command()
def keepalive(ctx: typer.Context, name: str = typer.Argument(...)) -> None:
    """Send a keep-alive to a session (`cli` sessions manage their own)."""
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            await client.attach(name).keep_alive()
            typer.echo(f"Keep-alive sent to {name}.")

    _run(_go())


@app.command()
def interrupt(ctx: typer.Context, name: str = typer.Argument(...)) -> None:
    """Interrupt whatever a session is running, without losing the runtime (not on `cli`)."""
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            await client.attach(name).interrupt()
            typer.echo(f"Interrupted {name}.")

    _run(_go())


@app.command()
def attach(ctx: typer.Context, name: str = typer.Argument(...)) -> None:
    """Check that a session created elsewhere is alive, and renew its credentials.

    Not a required step: `exec`, `upload` and the rest reconnect by themselves.
    """
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            fn = getattr(client.transport, "attach", None)
            if fn is None:
                raise UnsupportedOperationError(
                    f"The {client.transport.name!r} transport has no `attach`; use `status`."
                )
            typer.echo(_fmt_session(await fn(name)))

    _run(_go())


@app.command()
def gc(
    ctx: typer.Context,
    release_orphans: bool = typer.Option(
        False, "--release-orphans", help="Also stop the unknown runtimes, after confirmation"
    ),
    prune: bool = typer.Option(
        True, "--prune/--no-prune", help="Drop records whose runtime is gone"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask before stopping runtimes"),
) -> None:
    """Drop records of runtimes that are gone, and report runtimes nothing here knows about.

    An unknown runtime may be a leak, but it may also be a notebook open in a browser or work
    started from another machine, so it is only stopped if you ask.
    """
    state: _State = ctx.obj

    async def _go() -> None:
        async with _make_client(state) as client:
            transport: Any = client.transport
            if not hasattr(transport, "gc"):
                raise UnsupportedOperationError(
                    f"The {transport.name!r} transport keeps its own records; nothing to clean."
                )
            report = await transport.gc(release_orphans=False, prune_stale=prune)
            rec = report.reconcile
            typer.echo(
                f"reconcile: {len(rec.live_tracked)} tracked, {len(rec.foreign)} used elsewhere, "
                f"{len(rec.orphan_endpoints)} unknown, {len(rec.stale_sessions)} stale"
            )
            for endpoint, owner in rec.foreign.items():
                typer.echo(f"  in use  {endpoint} ({owner})")
            for name in report.pruned_records:
                typer.echo(f"  pruned stale record {name}")
            for endpoint in rec.orphan_endpoints:
                typer.echo(f"  unknown {endpoint}")
            if not rec.orphan_endpoints:
                return
            if not release_orphans:
                typer.echo("  re-run with --release-orphans to stop the unknown one(s).")
                return
            if not yes and not typer.confirm(
                "Stop them? Anything they are running, including a notebook open in a browser, "
                "will be lost"
            ):
                return
            report = await transport.gc(
                release_orphans=True, prune_stale=False, only=rec.orphan_endpoints
            )
            for endpoint in report.released_orphans:
                typer.echo(f"  released {endpoint}")

    _run(_go())


job_app = typer.Typer(
    name="job",
    help="Run batch jobs across configured backends.",
    no_args_is_help=True,
)
app.add_typer(job_app, name="job")

nb_app = typer.Typer(
    name="notebook",
    help="Run parameterized notebooks on a remote GPU (papermill-style).",
    no_args_is_help=True,
)
app.add_typer(nb_app, name="notebook")


def _parse_params(items: list[str]) -> dict[str, Any]:
    """Parse ``KEY=VALUE`` params; VALUE is JSON-decoded when possible (typed), else a string."""
    params: dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            raise typer.BadParameter(f"--param must be KEY=VALUE, got {item!r}")
        key, raw = item.split("=", 1)
        try:
            params[key] = json.loads(raw)
        except json.JSONDecodeError:
            params[key] = raw
    return params


@nb_app.command("run")
def notebook_run(
    ctx: typer.Context,
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="Local .ipynb to run"),
    param: list[str] = typer.Option([], "--param", "-p", help="KEY=VALUE parameter (repeatable)"),
    gpu: str = typer.Option("T4", "--gpu", help=_GPU_HELP),
    wait: str | None = _WAIT,
    high_mem: bool = _HIGH_MEM,
    detach: bool = typer.Option(False, "--detach", "-d", help="Submit as a durable detached job"),
    out: Path | None = typer.Option(None, "--out", help="Write the executed .ipynb here"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the spend guard"),
) -> None:
    """Inject parameters and run a notebook on a remote GPU (cell-by-cell, or --detach)."""
    from colabctl.notebook import executed_notebook, load_notebook, notebook_to_script, run_notebook

    state: _State = ctx.obj
    params = _parse_params(param)

    if detach:
        ladder = _resolve_ladder(gpu, None, default=Accelerator.T4)
        script = notebook_to_script(load_notebook(file), params)

        async def _go_detached() -> None:
            backend_obj = _make_detached_backend(state)
            try:
                info = await backend_obj.submit(
                    JobSpec(
                        code=script,
                        accelerator=ladder[0],
                        fallback_accelerators=ladder[1:],
                        wait=_seconds(wait),
                        high_mem=high_mem,
                    )
                )
                typer.echo(info.id)
                typer.echo(
                    f"[{info.id}] submitted; follow with `colabctl job logs -f {info.id}`", err=True
                )
            finally:
                await backend_obj.aclose()

        _run(_go_detached())
        return

    async def _go() -> None:
        async with _make_client(state) as client:
            await _spend_guard(client, gpu, yes)
            session = await client.allocate(
                gpu=gpu, wait=_seconds(wait), high_mem=high_mem, on_progress=_say
            )
            async with session:
                results = await run_notebook(session, file, parameters=params)
                for result in results:
                    _emit(result.text, result.stderr)
                if out is not None:
                    nb = executed_notebook(load_notebook(file), results, parameters=params)
                    out.write_text(json.dumps(nb, indent=1))
                    typer.echo(f"wrote executed notebook: {out}", err=True)
                failed = sum(1 for r in results if not r.ok)
                typer.echo(f"ran {len(results)} cell(s), {failed} failed", err=True)
                if failed:
                    raise typer.Exit(1)

    _run(_go())


def _make_backend(name: str, state: _State) -> Backend:
    """Build a backend by name (patched in tests)."""
    return build_backend(
        name, transport_name=state.transport, auth_mode=state.auth, colab_bin=state.colab_bin
    )


def _make_router(names: list[str], state: _State) -> BackendRouter:
    """Build a capability-routing, infra-failover router over named backends (patched in tests)."""
    return build_router(
        names, transport_name=state.transport, auth_mode=state.auth, colab_bin=state.colab_bin
    )


def _print_job_result(result: JobResult) -> None:
    _emit(result.stdout, result.stderr)
    typer.echo(f"[{result.backend}] {result.state.value}", err=True)
    if not result.ok:
        if result.error:
            typer.secho(f"error: {result.error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


async def _record_run_spend(
    result: JobResult, accelerator: Accelerator, *, spot: bool, hours: float
) -> None:
    """Append an estimated ``SpendRecord`` for a completed router run (best-effort).

    Closes the cost loop: ``job run`` → the ledger → ``colabctl spend`` and the cumulative
    budget cap. Estimates ``rate * wall-clock-hours`` from the catalog price of the backend
    that actually ran; never raises (ledger bookkeeping must not break a finished run).
    """
    try:
        from colabctl.cost import PriceCatalog
        from colabctl.state import AuditEvent, SpendRecord, StateStore

        price = await PriceCatalog().cheapest(accelerator, spot=spot, backends=[result.backend])
        if price is None:
            return
        est = price.rate(spot=spot) * max(hours, 1.0 / 3600.0)
        store = StateStore()
        store.record_spend(
            SpendRecord(
                backend=result.backend, accelerator=accelerator, est_cost_usd=est, hours=hours
            )
        )
        store.record_audit(
            AuditEvent(
                action="run",
                backend=result.backend,
                accelerator=accelerator,
                cost_usd=est,
                job_id=result.id,
                detail=result.state.value,
            )
        )
    except Exception:
        pass


def _make_detached_backend(state: _State) -> DetachedColabBackend:
    """Build the durable detached Colab backend (patched in tests)."""
    from colabctl.jobs.backend import DetachedColabBackend

    return DetachedColabBackend.create(auth_mode=state.auth, transport_name=state.transport)


@job_app.command(name="run")
def job_run(
    ctx: typer.Context,
    file: Path | None = typer.Argument(
        None, exists=True, dir_okay=False, help="Local .py file to run (or use --code)"
    ),
    code: str | None = typer.Option(None, "--code", "-c", help="Inline code (instead of a file)"),
    backend: str = typer.Option(
        "colab", "--backend", "-b", help=f"One of: {', '.join(BACKEND_NAMES)}"
    ),
    gpu: str = typer.Option("T4", "--gpu", help=_GPU_HELP + " (a ladder is Colab only)"),
    wait: str | None = _WAIT,
    high_mem: bool = _HIGH_MEM,
    autostop: str | None = _AUTOSTOP,
    max_lifetime: str | None = _MAX_LIFETIME,
    env: list[str] = typer.Option(
        [], "--env", "-e", help="KEY=VALUE, or KEY to pass this machine's value (repeatable)"
    ),
    requirement: list[str] = typer.Option([], "--req", "-r", help="pip requirement (repeatable)"),
    timeout: int | None = typer.Option(None, "--timeout", help="Job timeout (seconds)"),
    detach: bool = typer.Option(
        False, "--detach", "-d", help="Submit a durable detached job and return its id (colab only)"
    ),
    resumable: bool = typer.Option(
        False, "--resumable", help="Mark a detached job auto-resumable after a runtime re-assign"
    ),
    allow: str | None = typer.Option(
        None,
        "--allow",
        help="Comma-separated backends to fail over across on infra errors, e.g. "
        "'colab,modal,vertex'. --backend is tried first; the job is RE-RUN on the next "
        "backend if one fails to allocate, so use this only for idempotent jobs.",
    ),
    spot: bool = typer.Option(
        False,
        "--spot",
        help="Prefer the cheaper interruptible/spot tier where a backend offers one",
    ),
    cheapest: bool = typer.Option(
        False, "--cheapest", help="Route to the cheapest capable backend (use with --allow)"
    ),
    max_price: float | None = typer.Option(
        None,
        "--max-price",
        help="Refuse catalog entries pricier than this estimated $/hr",
    ),
    budget: float | None = typer.Option(
        None,
        "--budget",
        help="Refuse if local estimated spend plus this projected run would exceed $N",
    ),
    track: str | None = typer.Option(
        None,
        "--track",
        help="Experiment tracking: 'wandb' or 'mlflow' (creds from the secret store; run tagged "
        "with the job id; run URL captured into `colabctl audit`)",
    ),
) -> None:
    """Run a job on a backend, wait for it, and print the result.

    With ``--detach`` the job is launched on Colab as a durable detached process and the
    command returns its id immediately — poll it later (from any process) with
    ``colabctl job status/logs/result``.
    """
    state: _State = ctx.obj
    if (file is None) == (code is None):
        typer.secho("error: provide exactly one of FILE or --code", fg=typer.colors.RED, err=True)
        raise typer.Exit(2)
    try:
        accelerator, *fallbacks = _resolve_ladder(gpu, None, default=Accelerator.T4)
        # A detached job's record is a plain file, so values taken from this machine's
        # environment (tokens, usually) are recorded by name only and looked up when needed.
        passthrough = [item for item in env if "=" not in item] if detach else []
        environ = parse_env([item for item in env if item not in passthrough])
        parse_env(passthrough)  # fail now, not on the runtime
        waiting, idle, lifetime = _seconds(wait), _seconds(autostop), _seconds(max_lifetime)
    except ColabctlError as exc:
        raise _fail(str(exc)) from exc
    spec = JobSpec(
        code=code,
        script_path=str(file) if file is not None else None,
        accelerator=accelerator,
        fallback_accelerators=fallbacks,
        wait=waiting,
        high_mem=high_mem,
        idle_timeout=idle,
        max_lifetime=lifetime,
        env=environ,
        env_passthrough=passthrough,
        requirements=list(requirement),
        timeout=timeout,
        resumable=resumable,
        spot=spot,
        max_price_usd_hr=max_price,
        track=track,
    )

    if detach:
        if backend != "colab":
            typer.secho("error: --detach is only supported for the colab backend", err=True)
            raise typer.Exit(2)

        async def _go_detached() -> None:
            backend_obj = _make_detached_backend(state)
            try:
                info = await backend_obj.submit(spec)
                typer.echo(info.id)
                typer.echo(
                    f"[{info.id}] submitted ({info.detail}); follow with "
                    f"`colabctl job logs -f {info.id}`",
                    err=True,
                )
            finally:
                await backend_obj.aclose()

        _run(_go_detached())
        return

    # The cost-routing path (cheapest-first / fail-closed cap) needs the router too.
    use_router = bool(allow) or cheapest or max_price is not None or budget is not None

    async def _go() -> None:
        if use_router:
            names = [n.strip() for n in allow.split(",") if n.strip()] if allow else [backend]
            router = _make_router(names, state)
            try:
                # Fail-closed cumulative budget gate BEFORE launch: project the cheapest
                # eligible candidate's rate (1h) on top of the persisted ledger spend, and
                # refuse if it would breach --budget. Reads the durable ledger so a restart
                # can't reset cumulative spend and slip past the cap.
                if budget is not None:
                    from colabctl.allocation import AllocationGate
                    from colabctl.state import StateStore

                    ranked = await router.cost_ranked(
                        spec, prefer=backend, spot=spot, max_price_usd_hr=max_price
                    )
                    cheapest_row = ranked[0][1] if ranked and ranked[0][1] is not None else None
                    rate = cheapest_row.rate(spot=spot) if cheapest_row is not None else 0.0
                    AllocationGate(budget_usd=budget).authorize(
                        rate_usd_hr=rate,
                        spent_usd=StateStore().total_spend_usd(),
                        max_price_usd_hr=max_price,
                        what="job run",
                    )
                # --backend is the preferred first candidate; fail over to the rest on
                # infra errors (a ran-but-failed user job is never retried elsewhere).
                # With --cheapest/--max-price the candidate order becomes cost order and
                # over-cap backends are refused fail-closed.
                t0 = time.monotonic()
                result = await router.run(
                    spec,
                    prefer=backend,
                    fallback=True,
                    cheapest=cheapest,
                    spot=spot,
                    max_price_usd_hr=max_price,
                )
                await _record_run_spend(
                    result, accelerator, spot=spot, hours=(time.monotonic() - t0) / 3600.0
                )
                _print_job_result(result)
            finally:
                await router.aclose()
        else:
            backend_obj = _make_backend(backend, state)
            try:
                _print_job_result(await backend_obj.run(spec))
            finally:
                await backend_obj.aclose()

    _run(_go())


@job_app.command(name="status")
def job_status(ctx: typer.Context, job_id: str = typer.Argument(...), json_: bool = _JSON) -> None:
    """Show a detached job's current state (cross-process)."""
    state: _State = ctx.obj

    async def _go() -> None:
        backend_obj = _make_detached_backend(state)
        try:
            info = await backend_obj.status(job_id)
            if json_:
                _echo_json(info.model_dump(mode="json"))
            else:
                typer.echo(f"[{info.id}] {info.state.value} ({info.detail or ''})")
        finally:
            await backend_obj.aclose()

    _run(_go())


@job_app.command(name="history")
def job_history(ctx: typer.Context, job_id: str = typer.Argument(...)) -> None:
    """Show a detached job's state-transition timeline (when/why each change, incarnation)."""
    from colabctl.state import StateStore

    record = StateStore().get_job(job_id)
    if record is None:
        typer.secho(f"error: no such job: {job_id!r}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if not record.events:
        typer.echo(f"[{record.id}] no recorded transitions (state: {record.state.value})")
        return
    for ev in record.events:
        ts = ev.at.strftime("%Y-%m-%d %H:%M:%S")
        reason = f"  — {ev.reason}" if ev.reason else ""
        typer.echo(
            f"{ts}  inc{ev.incarnation}  {ev.from_state.value} -> {ev.to_state.value}{reason}"
        )


@job_app.command(name="logs")
def job_logs(
    ctx: typer.Context,
    job_id: str = typer.Argument(...),
    follow: bool = typer.Option(
        False, "--follow", "-f", help="Stream new output until the job ends"
    ),
) -> None:
    """Print a detached job's logs; ``--follow`` streams (and resumes by offset)."""
    state: _State = ctx.obj

    async def _go() -> None:
        backend_obj = _make_detached_backend(state)
        try:
            if not follow:
                typer.echo(await backend_obj.logs(job_id), nl=False)
                return
            if (await backend_obj.status(job_id)).state.is_terminal:
                typer.echo(await backend_obj.logs(job_id), nl=False)  # saved locally
                return
            offset = 0
            while True:
                text, offset = await backend_obj.log_tail(job_id, offset=offset)
                if text:
                    typer.echo(text, nl=False)
                if (await backend_obj.status(job_id)).state.is_terminal:
                    text, offset = await backend_obj.log_tail(job_id, offset=offset)
                    if text:
                        typer.echo(text, nl=False)
                    break
                await asyncio.sleep(1.0)
        finally:
            await backend_obj.aclose()

    _run(_go())


@job_app.command(name="result")
def job_result(ctx: typer.Context, job_id: str = typer.Argument(...)) -> None:
    """Wait for a detached job to finish and print its result."""
    state: _State = ctx.obj

    async def _go() -> None:
        backend_obj = _make_detached_backend(state)
        try:
            result = await backend_obj.result(job_id)
            _emit(result.stdout, "")
            typer.echo(f"[{result.id}] {result.state.value} exit={result.exit_code}", err=True)
            if not result.ok:
                raise typer.Exit(1)
        finally:
            await backend_obj.aclose()

    _run(_go())


@job_app.command(name="resume")
def job_resume(ctx: typer.Context, job_id: str = typer.Argument(...)) -> None:
    """Run a job that has ended again, on a new runtime. It starts from its own checkpoint."""
    state: _State = ctx.obj

    async def _go() -> None:
        backend = _make_detached_backend(state)
        try:
            info = await backend.resume(job_id)
        finally:
            await backend.aclose()
        typer.echo(f"[{info.id}] {info.state.value} ({info.detail})")

    _run(_go())


@job_app.command(name="cancel")
def job_cancel(ctx: typer.Context, job_id: str = typer.Argument(...)) -> None:
    """Cancel a running detached job (signals its process group)."""
    state: _State = ctx.obj

    async def _go() -> None:
        backend_obj = _make_detached_backend(state)
        try:
            await backend_obj.cancel(job_id)
            typer.echo(f"cancelled {job_id}")
        finally:
            await backend_obj.aclose()

    _run(_go())


@job_app.command(name="list")
def job_list(ctx: typer.Context, json_: bool = _JSON) -> None:
    """List detached jobs recorded in the local state store."""
    state: _State = ctx.obj

    async def _go() -> None:
        backend_obj = _make_detached_backend(state)
        try:
            jobs = await backend_obj.list_jobs()
            if json_:
                _echo_json([info.model_dump(mode="json") for info in jobs])
                return
            if not jobs:
                typer.echo("No detached jobs.")
                return
            for info in jobs:
                typer.echo(f"[{info.id}] {info.state.value} {info.accelerator.value}")
        finally:
            await backend_obj.aclose()

    _run(_go())


@job_app.command(name="gc")
def job_gc(
    ctx: typer.Context,
    ttl_hours: float = typer.Option(
        168.0, "--ttl-hours", help="Prune terminal job records older than this (default 7d)"
    ),
    reconcile: bool = typer.Option(
        True,
        "--reconcile/--no-reconcile",
        help="Mark non-resumable jobs whose runtime is gone as failed",
    ),
) -> None:
    """Reconcile job records against live runtimes and prune stale terminal records."""
    state: _State = ctx.obj

    async def _go() -> None:
        backend_obj = _make_detached_backend(state)
        try:
            report = await backend_obj.gc_jobs(ttl_hours=ttl_hours, reconcile=reconcile)
            for jid in report.reconciled:
                typer.echo(f"  reconciled {jid} -> FAILED (runtime gone)")
            for jid in report.pruned:
                typer.echo(f"  pruned terminal record {jid}")
            typer.echo(f"gc: {len(report.reconciled)} reconciled, {len(report.pruned)} pruned")
        finally:
            await backend_obj.aclose()

    _run(_go())


@job_app.command(name="rm")
def job_rm(ctx: typer.Context, job_id: str = typer.Argument(...)) -> None:
    """Delete a single job record from the local store (does not touch the runtime)."""
    from colabctl.state import StateStore

    if StateStore().delete_job(job_id):
        typer.echo(f"removed {job_id}")
    else:
        typer.secho(f"error: no such job: {job_id!r}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@job_app.command(name="backends")
def job_backends(ctx: typer.Context) -> None:
    """List available backends and their capabilities."""
    state: _State = ctx.obj
    for name in BACKEND_NAMES:
        caps = _make_backend(name, state).capabilities
        accels = ", ".join(sorted(set(caps.accelerators))) or "any"
        typer.echo(f"{name}: gpus=[{accels}] tos={caps.tos_posture} interactive={caps.interactive}")


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":
    main()
