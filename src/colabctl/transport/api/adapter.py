"""``ColabApiTransport``: Colab through Google's official API.

Allocation goes through :class:`~colabctl.transport.api.client.ColabApiClient`; kernels, file
transfer, cross-process sessions and cleanup are the ones the custom transport already uses,
because the API hands out the same runtime proxy. It is enabled by default: the API is
documented and public. It needs a login with a Google Cloud quota project.
"""

from __future__ import annotations

import httpx

from colabctl.auth.base import AuthProvider
from colabctl.secrets.base import SecretStore
from colabctl.state import StateStore
from colabctl.transport.api.client import ColabApiClient, RuntimeSpecInfo
from colabctl.transport.base import Capabilities
from colabctl.transport.native.adapter import KernelFactory, NativeColabTransport
from colabctl.transport.native.kernel import default_kernel_factory


class ColabApiTransport(NativeColabTransport):
    """Drive Colab through the official ``colaboratory.googleapis.com`` API."""

    name = "api"
    _client: ColabApiClient

    @classmethod
    def create(
        cls,
        auth: AuthProvider,
        *,
        kernel_factory: KernelFactory = default_kernel_factory,
        timeout: float = 60.0,
        allow_native: bool = True,
        state: StateStore | None = None,
        secrets: SecretStore | None = None,
        account: str = "adc-default",
    ) -> ColabApiTransport:
        """Build a transport with a real HTTP client bound to ``auth``."""
        http = httpx.AsyncClient(timeout=timeout)
        client = ColabApiClient(
            http,
            token_provider=auth.as_token_callable(),
            quota_project=lambda: auth.quota_project_id,
        )
        return cls(
            client=client,
            kernel_factory=kernel_factory,
            state=state,
            secrets=secrets,
            account=account,
            _owned_http=http,
        )

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(
            name=self.name,
            interactive=True,
            streaming_output=True,
            headless=True,
            selectable_accelerator=True,
            keepalive=True,
            file_transfer=True,
            notebook_execution=False,
            self_release=True,
            caveats=[
                "Allocation uses Google's official Colab API (v1beta), which needs a login with "
                "a Google Cloud quota project.",
                "The API has no compute-unit balance or keep-alive yet; those two calls use the "
                "same older endpoints as Google's own colab CLI.",
                "Colab's idle and lifetime limits still apply; long jobs need checkpoints.",
            ],
        )

    async def runtime_specs(self) -> list[RuntimeSpecInfo]:
        """Every machine type Colab offers, with this account's eligibility."""
        return await self._client.runtime_specs()

    async def subscription(self) -> str:
        """The account's plan: ``FREE``, ``PRO`` or ``PRO_PLUS``."""
        return await self._client.subscription()


__all__ = ["ColabApiTransport"]
