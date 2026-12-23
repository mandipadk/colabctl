"""Client for the official Colab API (``colaboratory.googleapis.com/v1beta``).

The API creates, lists, reads and deletes runtimes, and says which hardware an account may
use. Compared with the ``/tun/m/*`` protocol it is documented, answers in seconds, and gives a
machine-readable reason when it refuses. It returns the same runtime proxy URL and token, so
kernels and file transfer work unchanged; :class:`ColabApiClient` therefore only replaces the
allocation half of :class:`~colabctl.transport.native.client.ColabBackendClient`. Compute-unit
balance and keep-alive have no equivalent in the API yet and still use the older endpoints,
as Google's own CLI does.

Reference: https://developers.google.com/colab/api/reference/rest
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import BaseModel

from colabctl.errors import (
    AcceleratorUnavailableError,
    AllocationError,
    ApiAccessError,
    AuthError,
    CapacityUnavailableError,
    ColabctlError,
    QuotaExceededError,
    RuntimeUnavailableError,
    TooManyAssignmentsError,
    TransportError,
)
from colabctl.models import Accelerator, Assignment, MachineShape, RuntimeProxyInfo, Variant
from colabctl.observability import get_logger, retry_async
from colabctl.transport.native.client import ColabBackendClient, TokenProvider

_log = get_logger("transport.api")

API_DOMAIN = "https://colaboratory.googleapis.com"
API_VERSION = "v1beta"
#: Longest to hold up an exit for deleting a runtime that is no longer wanted.
_CLEANUP_TIMEOUT_S = 30.0
_CLEANUP_STEP_S = 1.0

#: Runtimes created here are named ``cc-<uuid>``, so they can be told apart from others.
RUNTIME_ID_PREFIX = "cc-"

_WAIT_STEP_S = 20
_CREATE_TIMEOUT_S = 300.0

_VARIANT_TO_WIRE = {
    Variant.DEFAULT: "VARIANT_CPU",
    Variant.GPU: "VARIANT_GPU",
    Variant.TPU: "VARIANT_TPU",
}
_VARIANT_FROM_WIRE = {wire: variant for variant, wire in _VARIANT_TO_WIRE.items()}
_SHAPE_TO_WIRE = {MachineShape.STANDARD: "SHAPE_STANDARD", MachineShape.HIGH_RAM: "SHAPE_HIGHMEM"}
_SHAPE_FROM_WIRE = {wire: shape for shape, wire in _SHAPE_TO_WIRE.items()}

# https://8080-gpu-t4-s-use1c0-abc123-c.us-east1.prod.r.colab.dev -> gpu-t4-s-use1c0-abc123
_ENDPOINT_IN_URL = re.compile(r"^https?://\d+-(?P<endpoint>[a-z0-9-]+)-[a-z0-9]+\.")

# google.rpc.Code values the API uses for a refused create.
_INVALID_ARGUMENT, _ALREADY_EXISTS, _PERMISSION_DENIED = 3, 6, 7
_RESOURCE_EXHAUSTED, _FAILED_PRECONDITION, _UNAVAILABLE = 8, 9, 14
_CODE_BY_STATUS = {
    "INVALID_ARGUMENT": _INVALID_ARGUMENT,
    "ALREADY_EXISTS": _ALREADY_EXISTS,
    "PERMISSION_DENIED": _PERMISSION_DENIED,
    "RESOURCE_EXHAUSTED": _RESOURCE_EXHAUSTED,
    "FAILED_PRECONDITION": _FAILED_PRECONDITION,
    "UNAVAILABLE": _UNAVAILABLE,
}


class RuntimeSpecInfo(BaseModel):
    """One kind of machine Colab offers, and whether this account may use it."""

    accelerator: Accelerator
    variant: Variant
    machine_shape: MachineShape
    eligible: bool


def runtime_id_for(notebook_id: uuid.UUID) -> str:
    """The API runtime id colabctl uses for a session's stored notebook id."""
    return f"{RUNTIME_ID_PREFIX}{notebook_id}"


def endpoint_from_url(url: str) -> str | None:
    """The tunnel endpoint embedded in a runtime proxy URL (needed for keep-alive)."""
    match = _ENDPOINT_IN_URL.match(url)
    return match.group("endpoint") if match else None


def _seconds_until(timestamp: str) -> int:
    # RFC 3339 with up to nanoseconds; datetime keeps microseconds.
    text = re.sub(r"(\.\d{6})\d+", r"\1", timestamp).replace("Z", "+00:00")
    return max(0, int((datetime.fromisoformat(text) - datetime.now(UTC)).total_seconds()))


def _accelerator(value: Any) -> Accelerator | None:
    try:
        return Accelerator(str(value or "NONE"))
    except ValueError:
        return None  # newer hardware than this version knows about


def assignment_from_runtime(runtime: dict[str, Any]) -> Assignment:
    """Map an API ``Runtime`` resource to the domain :class:`Assignment`."""
    runtime_id = str(runtime.get("name", "")).removeprefix("runtimes/")
    if not runtime_id:
        raise AllocationError("The Colab API returned a runtime without a name.")
    spec = runtime.get("runtimeSpec") or {}
    info = runtime.get("connectionInfo") or {}
    url = info.get("url", "")
    proxy = None
    if url and info.get("token"):
        expires = _seconds_until(info["expireTime"]) if info.get("expireTime") else 0
        proxy = RuntimeProxyInfo(token=info["token"], token_expires_in_seconds=expires, url=url)
    return Assignment(
        endpoint=endpoint_from_url(url) or runtime_id,
        accelerator=_accelerator(spec.get("accelerator")) or Accelerator.NONE,
        variant=_VARIANT_FROM_WIRE.get(spec.get("variant", ""), Variant.DEFAULT),
        machine_shape=_SHAPE_FROM_WIRE.get(spec.get("shape", ""), MachineShape.STANDARD),
        runtime_proxy_info=proxy,
        runtime_id=runtime_id,
    )


def _reason(status: dict[str, Any]) -> str:
    for detail in status.get("details") or []:
        if isinstance(detail, dict) and detail.get("reason"):
            return str(detail["reason"])
    return ""


def allocation_error(status: dict[str, Any], accelerator: Accelerator) -> AllocationError:
    """Turn a refused create (HTTP error body or failed operation) into a typed error."""
    code, reason = status.get("code"), _reason(status)
    if isinstance(status.get("status"), str):  # HTTP errors carry the canonical name instead
        code = _CODE_BY_STATUS.get(status["status"], code)
    # The message can carry the account's numeric id, which has no place in logs or bug reports.
    message = re.sub(r"gaiaID=\d+\s*", "", str(status.get("message", "no message")))
    detail = message + (f" [{reason}]" if reason else "")
    label = accelerator.label
    if "TOO_MANY" in reason or (code == _FAILED_PRECONDITION and not reason):
        return TooManyAssignmentsError(
            f"This account already has as many runtimes as it may run at once, so Colab "
            f"refused another ({label}): {detail}"
        )
    if "INELIGIBLE" in reason or code == _INVALID_ARGUMENT:
        return AcceleratorUnavailableError(
            f"This account cannot use a {label} runtime of that shape: {detail}",
            accelerator=accelerator.value,
        )
    if "QUOTA" in reason or "COMPUTE_UNIT" in reason or "BALANCE" in reason:
        return QuotaExceededError(f"Colab usage quota reached: {detail}")
    if reason == "NO_RUNTIMES" or code in (_RESOURCE_EXHAUSTED, _UNAVAILABLE):
        return CapacityUnavailableError(
            f"Colab has no {label} runtime for this account right now: {detail}",
            accelerator=accelerator.value,
        )
    return AllocationError(f"Colab could not create a {label} runtime: {detail}")


class ColabApiClient(ColabBackendClient):
    """Runtime allocation over the official API; everything else is inherited.

    Args:
        quota_project: callable returning the Google Cloud project to bill API quota to.
            User credentials are refused without one.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        token_provider: TokenProvider | None = None,
        quota_project: Callable[[], str | None] | None = None,
        api_domain: str = API_DOMAIN,
        **kwargs: Any,
    ) -> None:
        super().__init__(http, token_provider=token_provider, **kwargs)
        self._base = f"{api_domain.rstrip('/')}/{API_VERSION}"
        self._quota_project = quota_project

    # -- transport ----------------------------------------------------------

    async def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: object | None = None,
        timeout: float = 60.0,
    ) -> httpx.Response:
        """One API call. Safe to repeat: reads, deletes, and creates with a request id."""
        headers = await self._auth_headers()
        project = self._quota_project() if self._quota_project is not None else None
        if project:
            headers["X-Goog-User-Project"] = project

        async def _attempt() -> httpx.Response:
            r = await self._http.request(
                method,
                f"{self._base}/{path}",
                params=params,
                headers=headers,
                json=json_body,
                timeout=timeout,
            )
            if r.status_code in (500, 502, 504):
                raise TransportError(f"Colab API {method} {path}: HTTP {r.status_code}")
            return r

        try:
            response = await retry_async(_attempt, retry_on=(httpx.TransportError, TransportError))
        except httpx.TransportError as exc:
            raise TransportError(f"Colab API {method} {path}: {type(exc).__name__}") from exc
        if response.status_code == 401:
            raise AuthError("Google rejected the login (401): it has expired or lacks a scope.")
        return response

    @staticmethod
    def _status(response: httpx.Response) -> dict[str, Any]:
        try:
            error = response.json().get("error")
        except (ValueError, AttributeError):
            error = None
        if isinstance(error, dict):
            return error
        return {"code": response.status_code, "message": f"HTTP {response.status_code}"}

    def _check_access(self, response: httpx.Response) -> None:
        """Raise :class:`ApiAccessError` when the *login* may not use this API at all."""
        if response.status_code != 403:
            return
        status = self._status(response)
        reason = _reason(status)
        if "INELIGIBLE" in reason:
            return  # about the hardware, not the login
        message = str(status.get("message", ""))
        raise ApiAccessError(
            f"This login cannot use the official Colab API: {message}"
            + (f" [{reason}]" if reason else "")
        )

    async def _get(self, path: str, *, params: dict[str, str] | None = None) -> dict[str, Any]:
        response = await self._call("GET", path, params=params)
        self._check_access(response)
        if not response.is_success:
            raise TransportError(
                f"Colab API GET {path}: {self._status(response).get('message')} "
                f"(HTTP {response.status_code})"
            )
        body: dict[str, Any] = response.json()
        return body

    # -- account ------------------------------------------------------------

    async def subscription(self) -> str:
        """The account's plan: ``FREE``, ``PRO`` or ``PRO_PLUS``."""
        tier = str((await self._get("subscription")).get("tier", ""))
        return tier.removeprefix("SUBSCRIPTION_TIER_") or "UNKNOWN"

    async def runtime_specs(self) -> list[RuntimeSpecInfo]:
        """Every machine type Colab offers, with this account's eligibility."""
        specs: list[RuntimeSpecInfo] = []
        for item in (await self._get("runtimespecs")).get("runtimeSpecs", []):
            key = item.get("key") or {}
            accelerator = _accelerator(key.get("accelerator"))
            if accelerator is None:
                continue
            specs.append(
                RuntimeSpecInfo(
                    accelerator=accelerator,
                    variant=_VARIANT_FROM_WIRE.get(key.get("variant", ""), Variant.DEFAULT),
                    machine_shape=_SHAPE_FROM_WIRE.get(key.get("shape", ""), MachineShape.STANDARD),
                    eligible=bool(item.get("eligible")),
                )
            )
        return specs

    # -- runtimes -----------------------------------------------------------

    async def assign(
        self,
        *,
        accelerator: Accelerator = Accelerator.T4,
        notebook_id: uuid.UUID | None = None,
        machine_shape: MachineShape = MachineShape.STANDARD,
        runtime_version: str | None = None,
    ) -> Assignment:
        """Create a runtime and wait until it is ready.

        The request id makes retries of the same call return the same runtime, so a lost
        response cannot leave a second one running. If this is interrupted or loses the network
        while waiting, the runtime is deleted again: nobody else knows about it.
        """
        runtime_id = runtime_id_for(notebook_id or uuid.uuid4())
        started: list[str] = []  # the name of the create operation, once there is one
        try:
            return await self._create(
                runtime_id,
                started,
                accelerator=accelerator,
                machine_shape=machine_shape,
                runtime_version=runtime_version,
            )
        except (AllocationError, ApiAccessError):
            raise  # a definite refusal: there is no runtime
        except BaseException:
            await self._abandon(runtime_id, started[0] if started else None)
            raise

    async def _create(
        self,
        runtime_id: str,
        started: list[str],
        *,
        accelerator: Accelerator,
        machine_shape: MachineShape,
        runtime_version: str | None,
    ) -> Assignment:
        body: dict[str, Any] = {
            "runtimeSpec": {
                "variant": _VARIANT_TO_WIRE[Variant.for_accelerator(accelerator)],
                "accelerator": accelerator.value,
                "shape": _SHAPE_TO_WIRE[machine_shape],
            }
        }
        if runtime_version is not None:
            body["version"] = runtime_version
        response = await self._call(
            "POST",
            "runtimes",
            params={"runtimeId": runtime_id, "requestId": str(uuid.uuid4())},
            json_body=body,
        )
        self._check_access(response)
        if not response.is_success:
            raise allocation_error(self._status(response), accelerator)
        operation: dict[str, Any] = response.json()
        if operation.get("name"):
            started.append(operation["name"])
        try:
            return await self._finished(operation, runtime_id, accelerator)
        except ApiAccessError as exc:
            # The create was accepted, so this is not the "cannot use the API" that would make
            # a caller allocate a second runtime some other way.
            raise TransportError(f"Lost access to the Colab API while waiting: {exc}") from exc

    async def _finished(
        self, operation: dict[str, Any], runtime_id: str, accelerator: Accelerator
    ) -> Assignment:
        deadline = time.monotonic() + _CREATE_TIMEOUT_S
        while not operation.get("done"):
            if time.monotonic() > deadline:
                await self._abandon(runtime_id, operation["name"])
                raise CapacityUnavailableError(
                    f"Colab did not provide a {accelerator.label} runtime within "
                    f"{_CREATE_TIMEOUT_S:.0f}s.",
                    accelerator=accelerator.value,
                )
            operation = await self._get(
                f"{operation['name']}:wait", params={"timeout": f"{_WAIT_STEP_S}s"}
            )
        error = operation.get("error")
        if error:
            if error.get("code") == _ALREADY_EXISTS:
                return await self._runtime(runtime_id)
            raise allocation_error(error, accelerator)
        assignment = assignment_from_runtime(operation.get("response") or {})
        if assignment.runtime_proxy_info is None:
            return await self._runtime(runtime_id)
        return assignment

    async def _runtime(self, runtime_id: str) -> Assignment:
        response = await self._call("GET", f"runtimes/{runtime_id}")
        self._check_access(response)
        if response.status_code == 404:
            raise RuntimeUnavailableError("The runtime no longer exists; Colab has reclaimed it.")
        if not response.is_success:
            raise TransportError(f"Colab API: {self._status(response).get('message')}")
        return assignment_from_runtime(response.json())

    async def refresh_assignment(
        self, notebook_id: uuid.UUID, *, accelerator: Accelerator = Accelerator.T4
    ) -> Assignment:
        """Read the runtime again, which also returns a fresh proxy token."""
        return await self._runtime(runtime_id_for(notebook_id))

    async def list_assignments(self) -> list[Assignment]:
        """Every runtime on the account, however it was created."""
        body = await self._get("runtimes")
        return [assignment_from_runtime(r) for r in body.get("runtimes", [])]

    async def _abandon(self, runtime_id: str, operation: str | None) -> None:
        """Make sure that a runtime which was being created does not stay.

        Until the create has finished, the runtime cannot be deleted: the API says that it does
        not exist, and then it appears. So keep at it until the delete works or the create has
        failed. Never raises.
        """
        _log.warning("releasing the runtime that was being created; this can take a moment")

        async def until_gone() -> None:
            while True:
                with contextlib.suppress(ColabctlError, httpx.HTTPError):
                    # Asked before the delete: "no runtime" is only final once this is done.
                    status = await self._get(operation) if operation else {}
                    if status.get("error"):
                        return
                    response = await self._call("DELETE", f"runtimes/{runtime_id}")
                    if response.is_success or status.get("done"):
                        return
                await asyncio.sleep(_CLEANUP_STEP_S)

        try:
            await asyncio.wait_for(until_gone(), _CLEANUP_TIMEOUT_S)
        except (Exception, asyncio.CancelledError):
            _log.warning(
                "could not confirm that it is gone; check `colabctl sessions`, and if it is "
                "there, run `colabctl stop %s`",
                runtime_id,
            )

    async def _delete(self, runtime_id: str) -> None:
        response = await self._call(
            "DELETE", f"runtimes/{runtime_id}", params={"allowMissing": "true"}
        )
        self._check_access(response)
        if not response.is_success and response.status_code != 404:
            raise TransportError(
                f"Colab API could not delete the runtime: {self._status(response).get('message')}"
            )

    async def unassign(self, endpoint: str) -> None:
        """Delete the runtime with this endpoint or runtime id (fine if already gone)."""
        for assignment in await self.list_assignments():
            if endpoint in (assignment.endpoint, assignment.runtime_id):
                assert assignment.runtime_id is not None
                await self._delete(assignment.runtime_id)
                return


__all__ = [
    "API_DOMAIN",
    "RUNTIME_ID_PREFIX",
    "ColabApiClient",
    "RuntimeSpecInfo",
    "allocation_error",
    "assignment_from_runtime",
    "endpoint_from_url",
    "runtime_id_for",
]
