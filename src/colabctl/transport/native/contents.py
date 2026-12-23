"""Chunked file transfer over the runtime's Jupyter Contents and Files REST APIs.

This replaces the kernel-base64 path, which is capped near the websocket message limit
(~10 MiB) and carries the whole payload as a code literal, with the proxy REST surface.

* **Upload** uses the Jupyter contents *chunked-PUT* protocol (the exact contract
  JupyterLab uses): one PUT per chunk, ``chunk`` field = ``1, 2, …`` for all but the
  last and ``-1`` for the last (omitted entirely for a single-chunk file). Memory is
  bounded by the chunk size regardless of file size, and a final size check guards
  integrity.
* **Download** streams ranged GETs from the ``/files/`` handler when the proxy supports
  HTTP Range (bounded memory), and falls back to a single contents GET (base64) when it
  does not — so it is correct everywhere and streaming where possible.

Unit tests exercise chunked uploads and ranged downloads beyond a single request against
a faithful API simulator.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from colabctl.errors import FileTransferError
from colabctl.observability import retry_async
from colabctl.transport.native.client import ColabBackendClient

#: ``on_progress(bytes_done, total_bytes)``; total may be 0 if unknown.
ProgressCallback = Callable[[int, int], None]

_DEFAULT_CHUNK = 4 * 1024 * 1024  # 4 MiB per request


def _url_path(remote_path: str) -> str:
    """The path as the contents API wants it: rooted at ``/``, percent-encoded."""
    return quote(remote_path.lstrip("/"))


def _ceil_div(n: int, d: int) -> int:
    return -(-n // d)


#: Returns the proxy's (url, token), renewed if need be. Asked before every request, because
#: tokens last an hour and a large transfer can take longer.
ProxyAccess = Callable[[], Awaitable[tuple[str, str]]]


def _fixed(url: str, token: str) -> ProxyAccess:
    async def access() -> tuple[str, str]:
        return url, token

    return access


class ContentsTransfer:
    """Move files between the local machine and a runtime via its Jupyter proxy."""

    def __init__(self, client: ColabBackendClient, *, chunk_size: int = _DEFAULT_CHUNK) -> None:
        self._client = client
        self._chunk = chunk_size

    async def _send(
        self, access: ProxyAccess, method: str, path: str, **kwargs: Any
    ) -> httpx.Response:
        url, token = await access()
        return await self._client.proxy_request(method, url, path, proxy_token=token, **kwargs)

    # -- upload -------------------------------------------------------------

    async def upload(
        self,
        proxy_url: str,
        proxy_token: str,
        local_path: Path,
        remote_path: str,
        *,
        on_progress: ProgressCallback | None = None,
        renew: ProxyAccess | None = None,
    ) -> None:
        access = renew or _fixed(proxy_url, proxy_token)
        size = local_path.stat().st_size
        path = _url_path(remote_path)
        nchunks = max(1, _ceil_div(size, self._chunk))
        sent = 0
        with local_path.open("rb") as f:
            for index in range(nchunks):
                data = f.read(self._chunk)
                body: dict[str, object] = {
                    "type": "file",
                    "format": "base64",
                    "content": base64.b64encode(data).decode(),
                }
                if nchunks > 1:
                    body["chunk"] = -1 if index == nchunks - 1 else index + 1
                resp = await self._send(
                    access,
                    "PUT",
                    f"/api/contents/{path}",
                    json_body=body,
                )
                if resp.status_code not in (200, 201):
                    raise FileTransferError(
                        f"upload chunk {index + 1}/{nchunks} of {remote_path} failed: "
                        f"HTTP {resp.status_code} {resp.text[:200]!r}"
                    )
                sent += len(data)
                if on_progress is not None:
                    on_progress(sent, size)
        await self._verify_size(access, path, expected=size)

    async def _verify_size(self, access: ProxyAccess, path: str, *, expected: int) -> None:
        """Best-effort integrity check: the server's reported file size matches what we sent."""
        resp = await self._send(
            access,
            "GET",
            f"/api/contents/{path}",
            params={"content": "0"},
        )
        if resp.status_code != 200:
            return  # the PUTs already succeeded; metadata is a bonus, not a gate
        try:
            actual = resp.json().get("size")
        except (ValueError, AttributeError):
            return
        if isinstance(actual, int) and actual != expected:
            raise FileTransferError(
                f"upload of {path} size mismatch: sent {expected} bytes, server has {actual}."
            )

    # -- download -----------------------------------------------------------

    async def download(
        self,
        proxy_url: str,
        proxy_token: str,
        remote_path: str,
        local_path: Path,
        *,
        on_progress: ProgressCallback | None = None,
        renew: ProxyAccess | None = None,
    ) -> None:
        # Write beside the target and rename at the end, so a failed download never leaves a
        # truncated file under the real name (or destroys a good one).
        partial = local_path.with_name(local_path.name + ".part")
        try:
            await self._download(
                renew or _fixed(proxy_url, proxy_token), remote_path, partial, on_progress
            )
            partial.replace(local_path)
        finally:
            partial.unlink(missing_ok=True)

    async def _download(
        self,
        access: ProxyAccess,
        remote_path: str,
        local_path: Path,
        on_progress: ProgressCallback | None,
    ) -> None:
        path = _url_path(remote_path)
        if await self._download_ranged(access, path, local_path, on_progress):
            return
        # Fallback: a single contents GET returning the file as base64.
        resp = await self._send(
            access,
            "GET",
            f"/api/contents/{path}",
            params={"content": "1", "type": "file", "format": "base64"},
        )
        if resp.status_code != 200:
            raise FileTransferError(
                f"download of {remote_path} failed: HTTP {resp.status_code} {resp.text[:200]!r}"
            )
        try:
            content = resp.json().get("content", "")
        except ValueError as exc:
            raise FileTransferError(f"download of {remote_path}: response was not JSON.") from exc
        data = base64.b64decode(content)
        local_path.write_bytes(data)
        if on_progress is not None:
            on_progress(len(data), len(data))

    async def _download_ranged(
        self,
        access: ProxyAccess,
        path: str,
        local_path: Path,
        on_progress: ProgressCallback | None,
    ) -> bool:
        """Stream the file via ranged ``/files/`` GETs; return False to signal fallback."""
        first = await self._send(
            access,
            "GET",
            f"/files/{path}",
            headers={"Range": f"bytes=0-{self._chunk - 1}"},
        )
        if first.status_code == 200:  # no Range support, but the whole body came back
            local_path.write_bytes(first.content)
            if on_progress is not None:
                on_progress(len(first.content), len(first.content))
            return True
        if first.status_code != 206:  # route absent / not-found → let the caller fall back
            return False
        total = self._content_range_total(first)
        with local_path.open("wb") as out:
            out.write(first.content)
            done = len(first.content)
            if on_progress is not None and total is not None:
                on_progress(done, total)
            while total is not None and done < total:
                end = min(done + self._chunk, total) - 1
                resp = await retry_async(
                    lambda start=done, stop=end: self._send(  # type: ignore[misc]
                        access,
                        "GET",
                        f"/files/{path}",
                        headers={"Range": f"bytes={start}-{stop}"},
                    )
                )
                if resp.status_code != 206 or not resp.content:
                    raise FileTransferError(
                        f"download of {path} stopped at byte {done} of {total}: "
                        f"HTTP {resp.status_code}"
                    )
                out.write(resp.content)
                done += len(resp.content)
                if on_progress is not None and total is not None:
                    on_progress(done, total)
        return True

    @staticmethod
    def _content_range_total(resp: httpx.Response) -> int | None:
        # e.g. "Content-Range: bytes 0-1048575/5242880" → 5242880
        header = resp.headers.get("Content-Range", "")
        if "/" in header:
            tail = header.rsplit("/", 1)[1].strip()
            if tail.isdigit():
                return int(tail)
        return None


__all__ = ["ContentsTransfer", "ProgressCallback"]
