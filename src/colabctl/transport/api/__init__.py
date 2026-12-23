"""Transport over Google's official Colab API (enabled by default)."""

from __future__ import annotations

from colabctl.transport.api.adapter import ColabApiTransport
from colabctl.transport.api.client import ColabApiClient, RuntimeSpecInfo

__all__ = ["ColabApiClient", "ColabApiTransport", "RuntimeSpecInfo"]
