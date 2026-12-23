"""``colabctl doctor`` preflight health checks.

Answers "why can't I get a GPU / why won't this run" *before* you burn time.

:func:`run_checks` looks only at this machine: credentials file, the ``colab`` tool, which
backends are configured, the state store, the agent skill. :func:`run_live_checks` asks
Google: whether the login works and has the right scopes, whether it may use the Colab API,
which GPUs the plan includes, how many compute units are left and what is running now.

Neither allocates anything, and neither raises: every problem becomes a check with a fix.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from colabctl.auth.diagnostics import COLABORATORY_SCOPE, DRIVE_FILE_SCOPE, scopes_of, token_info
from colabctl.errors import ApiAccessError
from colabctl.models import CcuInfo
from colabctl.state import default_home

if TYPE_CHECKING:
    from colabctl.auth.base import AuthProvider


@dataclass
class Check:
    """One health check result. ``status`` is ``ok`` | ``warn`` | ``fail``."""

    name: str
    status: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


#: Paid backends and the env var / credential file that indicates they're configured.
_BACKEND_HINTS: dict[str, tuple[str, Path | None]] = {
    "modal": ("MODAL_TOKEN_ID", Path.home() / ".modal.toml"),
    "vertex": ("GOOGLE_CLOUD_PROJECT", None),
    "runpod": ("RUNPOD_API_KEY", None),
    "vast": ("VAST_API_KEY", None),
    "hf": ("HF_TOKEN", None),
    "kaggle": ("KAGGLE_KEY", Path.home() / ".kaggle" / "kaggle.json"),
}


def _adc_check() -> Check:
    adc = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or str(
        Path.home() / ".config" / "gcloud" / "application_default_credentials.json"
    )
    if Path(adc).exists():
        return Check("auth-adc", "ok", f"ADC credentials present ({adc})")
    return Check(
        "auth-adc", "warn", "no ADC credentials found — run `colabctl auth login` for Colab/Drive"
    )


def _colab_binary_check() -> Check:
    from colabctl.transport.cli import ColabCliTransport, parser

    found = ColabCliTransport()._resolve_bin()
    if not Path(found).exists():
        return Check(
            "colab-binary",
            "ok",
            "google-colab-cli not installed; only needed for `-t cli`",
        )
    try:
        proc = subprocess.run([found, "version"], capture_output=True, text=True, timeout=30)
        version = parser.parse_version(proc.stdout)
    except (OSError, subprocess.TimeoutExpired):
        version = None
    if version is None:
        return Check("colab-binary", "warn", f"{found} did not report a version")
    if parser.version_tuple(version) < (0, 6):
        return Check(
            "colab-binary",
            "warn",
            f"v{version} drops code that is silent for 10 seconds — "
            "`uv tool upgrade google-colab-cli`",
        )
    if not parser.is_tested_version(version):
        return Check(
            "colab-binary",
            "warn",
            f"v{version} is newer than the tested v{parser.PINNED_CLI_VERSION}",
        )
    return Check("colab-binary", "ok", f"v{version} ({found})")


def _backends_check() -> Check:
    configured = [
        name
        for name, (env, path) in _BACKEND_HINTS.items()
        if os.environ.get(env) or (path is not None and path.exists())
    ]
    listed = ", ".join(["colab", *configured]) if configured else "colab (others not configured)"
    return Check("backends", "ok", f"configured: {listed}")


def _state_store_check(home: Path) -> Check:
    corrupt = list(home.glob("state.json.corrupt-*")) if home.exists() else []
    if corrupt:
        return Check(
            "state-store",
            "warn",
            f"{len(corrupt)} quarantined corrupt document(s) in {home} — run `colabctl job gc`",
        )
    return Check("state-store", "ok", str(home))


def _skill_check() -> Check:
    from colabctl import __version__

    try:
        from colabctl import skills

        version = skills.installed_version("user")
    except Exception:  # pragma: no cover - defensive
        version = None
    if version and version != __version__:
        return Check(
            "agent-skill",
            "warn",
            f"v{version} describes an older colabctl — `colabctl skill install` updates it",
        )
    if version:
        return Check("agent-skill", "ok", f"installed v{version}")
    return Check(
        "agent-skill",
        "warn",
        "not installed — `colabctl skill install` lets AI agents (Claude Code) discover colabctl.",
    )


def run_checks(*, home: Path | None = None) -> list[Check]:
    """Run all preflight checks and return their results (offline, never raises)."""
    h = home or default_home()
    return [
        _adc_check(),
        _colab_binary_check(),
        _backends_check(),
        _state_store_check(h),
        _skill_check(),
    ]


async def _login_check(provider: AuthProvider, fetch: Callable[[str], Awaitable[Any]]) -> Check:
    info = await fetch(await provider.token())
    scopes = scopes_of(info)
    if COLABORATORY_SCOPE not in scopes:
        return Check("login", "fail", "the login lacks the Colab scope — `colabctl auth login`")
    who = info.get("email", "signed in")
    if DRIVE_FILE_SCOPE not in scopes:
        return Check("login", "ok", f"{who} (no Drive scope, so no Drive checkpoints)")
    return Check("login", "ok", str(who))


async def _api_check(transport: Any) -> Check:
    try:
        tier = await transport.subscription()
    except ApiAccessError as exc:
        return Check("colab-api", "warn", f"{exc} {exc.remediation} Falling back to `colab`.")
    return Check("colab-api", "ok", f"official API works; plan: {tier}")


async def _gpu_check(transport: Any) -> Check:
    specs = await transport.runtime_specs()
    allowed = sorted({s.accelerator.value for s in specs if s.eligible and s.accelerator.is_gpu})
    if not allowed:
        return Check("gpus", "warn", "this plan includes no GPUs")
    return Check(
        "gpus",
        "ok",
        f"your plan allows {', '.join(allowed)}. Being allowed one does not mean one is free: "
        "use a ladder (`--gpu A100,L4,T4`) or `--wait 30m`",
    )


async def _balance_check(transport: Any) -> Check:
    ccu = CcuInfo.from_raw(await transport.ccu_info())
    if ccu is None or ccu.current_balance is None:
        return Check("compute-units", "warn", "Colab did not report a balance")
    text = f"{ccu.current_balance:.1f} left"
    if ccu.consumption_rate_hourly:
        text += f", using {ccu.consumption_rate_hourly:.2f}/hour"
    if ccu.runway_hours is not None:
        text += f" (~{ccu.runway_hours:.1f}h)"
    low = ccu.current_balance <= 0 or (ccu.runway_hours is not None and ccu.runway_hours < 1)
    return Check("compute-units", "warn" if low else "ok", text)


async def _sessions_check(transport: Any) -> Check:
    running = await transport.list_sessions()
    if not running:
        return Check("sessions", "ok", "none running")
    names = ", ".join(f"{s.name} ({s.hardware_label})" for s in running)
    return Check(
        "sessions", "ok", f"{len(running)} running: {names}. These count towards Colab's limit"
    )


async def run_live_checks(
    *,
    provider: AuthProvider | None = None,
    transport: Any = None,
    fetch_token_info: Callable[[str], Awaitable[Any]] = token_info,
) -> list[Check]:
    """Ask Google about the login, API access, GPUs, balance and running sessions."""
    if provider is None:
        from colabctl.auth import ADCAuthProvider

        provider = ADCAuthProvider()
    if transport is None:
        from colabctl.transport.api import ColabApiTransport

        transport = ColabApiTransport.create(provider)

    async def attempt(name: str, check: Awaitable[Check], *, bad: str = "warn") -> Check:
        try:
            return await check
        except Exception as exc:
            hint = getattr(exc, "remediation", None)
            detail = str(exc) or type(exc).__name__
            return Check(name, bad, f"{detail} {hint}" if hint else detail)

    try:
        checks = [await attempt("login", _login_check(provider, fetch_token_info), bad="fail")]
        if checks[0].status == "fail":
            return checks  # nothing else can work, and every message would say so
        checks.append(await attempt("colab-api", _api_check(transport)))
        if checks[1].status == "ok":
            checks.append(await attempt("gpus", _gpu_check(transport)))
            checks.append(await attempt("sessions", _sessions_check(transport)))
        checks.append(await attempt("compute-units", _balance_check(transport)))
        return checks
    finally:
        await transport.aclose()


def overall_status(checks: list[Check]) -> str:
    """The worst status across ``checks`` (``fail`` > ``warn`` > ``ok``)."""
    statuses = {c.status for c in checks}
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "ok"


__all__ = ["Check", "overall_status", "run_checks", "run_live_checks"]
