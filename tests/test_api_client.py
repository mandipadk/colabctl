"""The official Colab API client, against a scripted server that follows its documented shapes."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from colabctl.errors import (
    AcceleratorUnavailableError,
    AllocationError,
    ApiAccessError,
    AuthError,
    CapacityUnavailableError,
    QuotaExceededError,
    RuntimeUnavailableError,
    TooManyAssignmentsError,
    TransportError,
)
from colabctl.models import Accelerator, MachineShape
from colabctl.transport.api.client import (
    ColabApiClient,
    allocation_error,
    endpoint_from_url,
    runtime_id_for,
)

NOTEBOOK = uuid.UUID("11111111-2222-3333-4444-555555555555")
RUNTIME_ID = runtime_id_for(NOTEBOOK)
URL = "https://8080-gpu-t4-s-use1c0-abc123-c.us-east1.prod.r.colab.dev"


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_: float) -> None:
        return None

    monkeypatch.setattr("asyncio.sleep", instant)


def _runtime(runtime_id: str = RUNTIME_ID, *, accelerator: str = "T4") -> dict:
    return {
        "name": f"runtimes/{runtime_id}",
        "runtimeSpec": {
            "variant": "VARIANT_GPU",
            "accelerator": accelerator,
            "shape": "SHAPE_HIGHMEM",
        },
        "connectionInfo": {
            "url": URL,
            "token": "proxy-token",
            "expireTime": (datetime.now(UTC) + timedelta(hours=1))
            .isoformat()
            .replace("+00:00", "123Z"),  # the server sends nanoseconds
        },
    }


def _error(http: int, status: str, reason: str | None = None) -> httpx.Response:
    details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    return httpx.Response(
        http,
        json={
            "error": {
                "code": http,
                "status": status,
                "message": "refused",
                "details": details if reason else [],
            }
        },
    )


class Server:
    """Answers from ``routes`` (``"METHOD path-suffix"``) and records every request."""

    def __init__(self, **routes: Callable[[httpx.Request], httpx.Response]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/v1beta/")
        kind = "wait" if path.endswith(":wait") else request.method.lower()
        return self.routes[kind](request)


def _client(server: Server, *, project: str | None = "my-project") -> ColabApiClient:
    async def token() -> str:
        return "user-token"

    return ColabApiClient(
        httpx.AsyncClient(transport=httpx.MockTransport(server)),
        token_provider=token,
        quota_project=lambda: project,
    )


async def test_create_waits_for_the_operation_and_returns_the_runtime() -> None:
    polls = iter([{"name": "operations/op", "done": False}, {"done": True, "response": _runtime()}])
    server = Server(
        post=lambda r: httpx.Response(200, json={"name": "operations/op"}),
        wait=lambda r: httpx.Response(200, json=next(polls)),
    )
    a = await _client(server).assign(
        accelerator=Accelerator.T4, notebook_id=NOTEBOOK, machine_shape=MachineShape.HIGH_RAM
    )
    assert a.endpoint == "gpu-t4-s-use1c0-abc123"  # what keep-alive needs
    assert a.runtime_id == RUNTIME_ID
    assert a.machine_shape is MachineShape.HIGH_RAM
    assert a.runtime_proxy_info is not None
    assert 3500 < a.runtime_proxy_info.token_expires_in_seconds <= 3600

    create = server.requests[0]
    assert create.url.params["runtimeId"] == RUNTIME_ID
    assert uuid.UUID(create.url.params["requestId"])  # makes a retry of the POST harmless
    assert create.headers["X-Goog-User-Project"] == "my-project"
    assert create.headers["Authorization"] == "Bearer user-token"
    assert json.loads(create.content)["runtimeSpec"] == {
        "variant": "VARIANT_GPU",
        "accelerator": "T4",
        "shape": "SHAPE_HIGHMEM",
    }


async def test_a_lost_create_response_is_retried_with_the_same_request_id() -> None:
    attempts = {"n": 0}

    def post(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ReadTimeout("lost", request=request)
        return httpx.Response(200, json={"done": True, "response": _runtime()})

    server = Server(post=post)
    await _client(server).assign(notebook_id=NOTEBOOK)
    ids = {r.url.params["requestId"] for r in server.requests}
    assert len(server.requests) == 2 and len(ids) == 1


async def test_already_exists_returns_the_existing_runtime() -> None:
    server = Server(
        post=lambda r: httpx.Response(200, json={"done": True, "error": {"code": 6}}),
        get=lambda r: httpx.Response(200, json=_runtime()),
    )
    assert (await _client(server).assign(notebook_id=NOTEBOOK)).runtime_id == RUNTIME_ID


def _because(reason: str) -> dict:
    return {"details": [{"reason": reason}]}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"code": 9, "details": [{"reason": "TOO_MANY_ACTIVE_RUNTIMES"}]}, TooManyAssignmentsError),
        (
            {"code": 7, "details": [{"reason": "INELIGIBLE_RUNTIME_SPEC"}]},
            AcceleratorUnavailableError,
        ),
        ({"code": 3}, AcceleratorUnavailableError),
        ({"code": 8}, CapacityUnavailableError),
        ({"code": 14}, CapacityUnavailableError),
        ({"code": 9, **_because("NO_RUNTIMES")}, CapacityUnavailableError),
        ({"code": 503, "status": "UNAVAILABLE"}, CapacityUnavailableError),
        ({"code": 429, "status": "RESOURCE_EXHAUSTED"}, CapacityUnavailableError),
        ({"code": 8, **_because("QUOTA_EXCEEDED")}, QuotaExceededError),
        ({"code": 13}, AllocationError),
    ],
)
def test_refusals_become_typed_errors(status: dict, expected: type[Exception]) -> None:
    assert type(allocation_error(status, Accelerator.A100)) is expected


async def test_a_refusal_during_the_operation_is_raised() -> None:
    failed = {"done": True, "error": {"code": 8, "message": "none left"}}
    server = Server(post=lambda r: httpx.Response(200, json=failed))
    with pytest.raises(CapacityUnavailableError, match="A100") as info:
        await _client(server).assign(accelerator=Accelerator.A100)
    assert info.value.accelerator == "A100"


async def test_ineligible_hardware_is_not_mistaken_for_a_login_problem() -> None:
    server = Server(post=lambda r: _error(403, "PERMISSION_DENIED", "INELIGIBLE_RUNTIME_SPEC"))
    with pytest.raises(AcceleratorUnavailableError):
        await _client(server).assign(accelerator=Accelerator.H100)


async def test_no_quota_project_is_an_access_error_and_sends_no_header() -> None:
    server = Server(get=lambda r: _error(403, "PERMISSION_DENIED", "SERVICE_DISABLED"))
    with pytest.raises(ApiAccessError, match="SERVICE_DISABLED") as info:
        await _client(server, project=None).subscription()
    assert "X-Goog-User-Project" not in server.requests[0].headers
    assert "set-quota-project" in (info.value.remediation or "")


async def test_expired_login() -> None:
    server = Server(get=lambda r: httpx.Response(401, json={}))
    with pytest.raises(AuthError):
        await _client(server).runtime_specs()


async def test_refresh_reports_a_reclaimed_runtime() -> None:
    server = Server(get=lambda r: _error(404, "NOT_FOUND"))
    with pytest.raises(RuntimeUnavailableError):
        await _client(server).refresh_assignment(NOTEBOOK)


async def test_unassign_finds_the_runtime_by_endpoint() -> None:
    server = Server(
        get=lambda r: httpx.Response(200, json={"runtimes": [_runtime("other-id")]}),
        delete=lambda r: httpx.Response(200, json={}),
    )
    client = _client(server)
    await client.unassign("gpu-t4-s-use1c0-abc123")
    assert server.requests[-1].url.path.endswith("runtimes/other-id")
    count = len(server.requests)
    await client.unassign("someone-elses")  # unknown: nothing is deleted
    assert [r.method for r in server.requests[count:]] == ["GET"]


async def test_specs_skip_hardware_this_version_does_not_know() -> None:
    def spec(accelerator: str, eligible: bool) -> dict:
        key = {"variant": "VARIANT_GPU", "accelerator": accelerator, "shape": "SHAPE_STANDARD"}
        return {"key": key, "eligible": eligible}

    body = {"runtimeSpecs": [spec("L4", True), spec("Z9000", True), spec("H100", False)]}
    server = Server(get=lambda r: httpx.Response(200, json=body))
    specs = await _client(server).runtime_specs()
    assert [(s.accelerator.value, s.eligible) for s in specs] == [("L4", True), ("H100", False)]


def test_endpoint_from_url() -> None:
    assert endpoint_from_url(URL) == "gpu-t4-s-use1c0-abc123"
    assert endpoint_from_url("https://example.com/") is None


def test_the_account_id_is_left_out_of_messages() -> None:
    # As Colab words it, when it will not hand out another runtime.
    message = "assign quota exhausted (gaiaID=123456789 variant=DEFAULT): no backends available"
    error = allocation_error({"message": message, **_because("NO_RUNTIMES")}, Accelerator.NONE)
    assert isinstance(error, CapacityUnavailableError)
    assert "123456789" not in str(error) and "variant=DEFAULT" in str(error)


class SlowCreate(Server):
    """As the real API does: a runtime being created cannot be deleted, and then it is there."""

    def __init__(self, wait: Callable[[httpx.Request], httpx.Response], *, polls: int = 3) -> None:
        self.exists = False
        self.polls = polls
        super().__init__(post=self._post, wait=wait, get=self._get, delete=self._delete)

    def _post(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"name": "operations/op"})

    def _get(self, request: httpx.Request) -> httpx.Response:
        self.polls -= 1
        if self.polls == 0:
            self.exists = True
        return httpx.Response(200, json={"name": "operations/op", "done": self.polls <= 0})

    def _delete(self, request: httpx.Request) -> httpx.Response:
        if not self.exists:
            missing_ok = request.url.params.get("allowMissing") == "true"
            return httpx.Response(200, json={}) if missing_ok else _error(404, "NOT_FOUND")
        self.exists = False
        return httpx.Response(200, json={})

    @property
    def leaked(self) -> bool:
        return self.exists or self.polls > 0


def _raises(error: BaseException) -> Callable[[httpx.Request], httpx.Response]:
    def wait(request: httpx.Request) -> httpx.Response:
        raise error

    return wait


@pytest.mark.parametrize("error", [asyncio.CancelledError(), RuntimeError("bug")])
async def test_an_interrupted_create_leaves_no_runtime(error: BaseException) -> None:
    server = SlowCreate(_raises(error))
    with pytest.raises(type(error)):
        await _client(server).assign(notebook_id=NOTEBOOK)
    assert not server.leaked


async def test_a_create_that_takes_too_long_leaves_no_runtime(monkeypatch) -> None:
    monkeypatch.setattr("colabctl.transport.api.client._CREATE_TIMEOUT_S", -1.0)
    server = SlowCreate(lambda r: httpx.Response(200, json={"name": "operations/op"}))
    with pytest.raises(CapacityUnavailableError):
        await _client(server).assign(notebook_id=NOTEBOOK)
    assert not server.leaked


async def test_losing_access_after_the_create_is_not_a_reason_to_try_another_way() -> None:
    server = SlowCreate(lambda r: _error(403, "PERMISSION_DENIED", "SERVICE_DISABLED"))
    with pytest.raises(TransportError) as info:
        await _client(server).assign(notebook_id=NOTEBOOK)
    assert not isinstance(info.value, ApiAccessError)  # that would allocate a second one
    assert not server.leaked


async def test_an_interrupted_create_that_was_refused_ends_at_once() -> None:
    server = SlowCreate(_raises(asyncio.CancelledError()))
    server.routes["get"] = lambda r: httpx.Response(200, json={"done": True, "error": {"code": 9}})
    with pytest.raises(asyncio.CancelledError):
        await _client(server).assign(notebook_id=NOTEBOOK)
    assert "DELETE" not in [r.method for r in server.requests]


async def test_a_runtime_that_may_have_been_left_is_named(monkeypatch, caplog) -> None:
    monkeypatch.setattr("colabctl.transport.api.client._CLEANUP_TIMEOUT_S", 0.0)
    with pytest.raises(asyncio.CancelledError):
        await _client(SlowCreate(_raises(asyncio.CancelledError()))).assign(notebook_id=NOTEBOOK)
    assert f"colabctl stop {RUNTIME_ID}" in caplog.text


async def test_a_refused_create_deletes_nothing() -> None:
    server = Server(post=lambda r: _error(403, "PERMISSION_DENIED", "INELIGIBLE_RUNTIME_SPEC"))
    with pytest.raises(AcceleratorUnavailableError):
        await _client(server).assign(notebook_id=NOTEBOOK)
    assert [r.method for r in server.requests] == ["POST"]
