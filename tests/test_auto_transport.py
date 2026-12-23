"""Choosing a transport: new runtimes through the API, existing ones through their creator."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from colabctl.errors import (
    ApiAccessError,
    CapacityUnavailableError,
    ConfigurationError,
    RuntimeUnavailableError,
    SessionNotFoundError,
    TooManyAssignmentsError,
    UnsupportedOperationError,
)
from colabctl.models import Accelerator, RuntimeSpec, SessionInfo
from colabctl.sdk.client import ColabClient, default_transport_name
from colabctl.state import StateStore, StoredSession
from colabctl.transport.auto import AutoTransport
from colabctl.transport.base import TransportAdapter
from colabctl.transport.cli.adapter import CLIMissingError
from conftest import FakeTransport


class Named(FakeTransport):
    def __init__(self, name: str, *, refuse: Exception | None = None) -> None:
        super().__init__()
        self.name = name
        self.refuse = refuse

    async def allocate(self, spec: RuntimeSpec):
        if self.refuse is not None:
            raise self.refuse
        return await super().allocate(spec)

    async def list_sessions(self):
        if isinstance(self.refuse, ApiAccessError):
            raise self.refuse
        return await super().list_sessions()


def _auto(tmp_path: Path, **children: TransportAdapter) -> AutoTransport:
    return AutoTransport(lambda name: children[name], state=StateStore(home=tmp_path / "s"))


def _colab_tool_has(name: str) -> None:
    Path(os.environ["COLABCTL_CLI_SESSIONS"]).write_text(json.dumps({name: {"endpoint": "e1"}}))


async def test_new_runtimes_use_the_api(tmp_path: Path) -> None:
    api = Named("api")
    auto = _auto(tmp_path, api=api)  # the cli transport is never even built
    info = await auto.allocate(RuntimeSpec(accelerator=Accelerator.T4, name="a"))
    await auto.execute(info.name, "1")
    assert api.executed == [("a", "1")]


async def test_falls_back_to_the_colab_tool_when_the_login_is_not_set_up(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cli = Named("cli")
    auto = _auto(tmp_path, api=Named("api", refuse=ApiAccessError("no project")), cli=cli)
    info = await auto.allocate(RuntimeSpec(name="a"))
    await auto.stop(info.name)
    assert cli.stopped == ["a"]
    assert "set-quota-project" in caplog.text  # says why, and how to fix it


@pytest.mark.parametrize(
    "refusal", [CapacityUnavailableError("busy"), TooManyAssignmentsError("x")]
)
async def test_never_falls_back_on_a_refusal_about_hardware_or_limits(
    tmp_path: Path, refusal: Exception
) -> None:
    cli = Named("cli")
    auto = _auto(tmp_path, api=Named("api", refuse=refusal), cli=cli)
    with pytest.raises(type(refusal)):
        await auto.allocate(RuntimeSpec(name="a"))
    assert cli.sessions == {}


async def test_without_the_colab_tool_the_first_problem_is_the_one_reported(tmp_path: Path) -> None:
    auto = _auto(
        tmp_path,
        api=Named("api", refuse=ApiAccessError("no project")),
        cli=Named("cli", refuse=CLIMissingError("not installed")),
    )
    with pytest.raises(ApiAccessError):
        await auto.allocate(RuntimeSpec(name="a"))


async def test_existing_sessions_go_to_the_transport_that_made_them(tmp_path: Path) -> None:
    api, native, cli = Named("api"), Named("native"), Named("cli")
    auto = _auto(tmp_path, api=api, native=native, cli=cli)
    StateStore(home=tmp_path / "s").put_session(
        StoredSession(name="old", endpoint="e", transport="native", notebook_id="n")
    )
    _colab_tool_has("theirs")
    await auto.execute("old", "1")
    await auto.execute("theirs", "2")
    assert native.executed == [("old", "1")]
    assert cli.executed == [("theirs", "2")]
    assert api.executed == []


async def test_unknown_session(tmp_path: Path) -> None:
    auto = _auto(tmp_path)
    with pytest.raises(RuntimeUnavailableError, match="no session named"):
        await auto.execute("nope", "1")
    assert await auto.status("nope") is None


async def test_optional_operation_missing_on_the_owner(tmp_path: Path) -> None:
    class NoInterrupt(Named):
        interrupt = None  # type: ignore[assignment]

    _colab_tool_has("theirs")
    auto = _auto(tmp_path, cli=NoInterrupt("cli"))
    with pytest.raises(UnsupportedOperationError, match="interrupt"):
        await auto.interrupt("theirs")


async def test_will_not_shadow_a_live_session_of_the_colab_tool(tmp_path: Path) -> None:
    api = Named("api")
    await api.allocate(RuntimeSpec(name="taken"))
    _colab_tool_has("taken")
    with pytest.raises(ConfigurationError, match="already running"):
        await _auto(tmp_path, api=api).allocate(RuntimeSpec(name="taken"))


def test_transport_choice_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    assert default_transport_name() == "auto"
    assert ColabClient().transport.name == "auto"
    monkeypatch.setenv("COLABCTL_TRANSPORT", "cli")
    assert ColabClient().transport.name == "cli"
    assert ColabClient(transport_name="api").transport.name == "api"
    with pytest.raises(ConfigurationError, match="auto, api, cli"):
        ColabClient(transport_name="carrier-pigeon")


def _recorded(tmp_path: Path, name: str, endpoint: str) -> None:
    StateStore(home=tmp_path / "s").put_session(
        StoredSession(name=name, endpoint=endpoint, transport="api", notebook_id="n")
    )


@pytest.mark.parametrize(("live", "owner"), [("e1", "cli"), ("ours", "api")])
async def test_a_name_both_sides_know_goes_to_the_one_that_is_running(
    tmp_path: Path, live: str, owner: str
) -> None:
    children = {"api": Named("api"), "cli": Named("cli")}
    children["api"].sessions["x"] = SessionInfo(name="x", endpoint=live)
    _recorded(tmp_path, "both", "ours")
    _colab_tool_has("both")
    await _auto(tmp_path, **children).execute("both", "1")
    assert children[owner].executed == [("both", "1")]


async def test_sessions_keep_their_names_when_listed_through_the_colab_tool(
    tmp_path: Path,
) -> None:
    cli = Named("cli")
    cli.sessions["?"] = SessionInfo(name="?", endpoint="ours")
    _recorded(tmp_path, "mine", "ours")
    auto = _auto(tmp_path, api=Named("api", refuse=ApiAccessError("no project")), cli=cli)
    (info,) = await auto.list_sessions()
    assert (info.name, info.transport) == ("mine", "api")


async def test_stop_accepts_the_endpoint_of_a_runtime_made_elsewhere(tmp_path: Path) -> None:
    api = Named("api")
    await _auto(tmp_path, api=api).stop("gpu-t4-s-abc")
    assert api.stopped == ["gpu-t4-s-abc"]


async def test_stop_says_when_there_is_no_such_session(tmp_path: Path) -> None:
    class Empty(Named):
        async def stop(self, name: str) -> None:
            raise RuntimeUnavailableError("no")

    with pytest.raises(SessionNotFoundError):
        await _auto(tmp_path, api=Empty("api")).stop("typo")


def test_another_way_to_log_in_means_the_colab_tool() -> None:
    assert ColabClient(auth_mode="oauth2").transport.name == "cli"
    assert ColabClient().transport.name == "auto"
