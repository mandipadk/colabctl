"""Moving whole folders, on top of any transport's single-file upload and download.

A folder travels as one compressed archive that is unpacked at the other end. That is far
quicker than one request per file, and keeps empty folders and permissions.
"""

from __future__ import annotations

import fnmatch
import json
import tarfile
import tempfile
import uuid
from pathlib import Path
from typing import Any

from colabctl.errors import FileTransferError
from colabctl.transport.base import TransportAdapter

#: Never wanted on a runtime, and often enormous.
DEFAULT_EXCLUDES = (
    ".git",
    ".hg",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".ipynb_checkpoints",
    ".DS_Store",
)
_REMOTE_TMP = "/content/.colabctl/tmp"


def is_excluded(relative: str, patterns: tuple[str, ...]) -> bool:
    """Whether a pattern matches the path itself or any single part of it."""
    parts = relative.split("/")
    return any(
        fnmatch.fnmatch(relative, pattern) or any(fnmatch.fnmatch(part, pattern) for part in parts)
        for pattern in patterns
    )


#: Runs on both ends, so it uses only the standard library. Links are followed: the other machine
#: does not have what they point to. A link to a folder being visited is skipped, as are dead ones.
_ADD_TREE = """
import os
def add_tree(tar, folder, skip, relative='', above=()):
    real = os.path.realpath(folder)
    if real in above:
        return 0
    count = 0
    for name in sorted(os.listdir(folder)):
        path, inside = os.path.join(folder, name), relative + name
        if skip(inside) or not os.path.exists(path):
            continue
        if os.path.isdir(path):
            tar.add(path, arcname=inside, recursive=False)
            count += add_tree(tar, path, skip, inside + '/', (*above, real))
        elif os.path.isfile(path):
            tar.add(path, arcname=inside)
            count += 1
    return count
"""


def pack(folder: Path, archive: Path, *, exclude: tuple[str, ...] = ()) -> int:
    """Archive the contents of ``folder``; returns the number of files."""
    patterns = (*DEFAULT_EXCLUDES, *exclude)
    scope: dict[str, Any] = {}
    exec(_ADD_TREE, scope)
    with tarfile.open(archive, "w:gz", compresslevel=3, dereference=True) as tar:
        count: int = scope["add_tree"](tar, str(folder), lambda path: is_excluded(path, patterns))
    if count == 0:
        raise FileTransferError(f"{folder} has no files to upload.")
    return count


def unpack(archive: Path, folder: Path) -> None:
    """Extract into ``folder``, refusing anything that would land outside it."""
    folder.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(folder, filter="data")
    except tarfile.TarError as exc:
        raise FileTransferError(f"Could not unpack the downloaded folder: {exc}") from exc


def _isolated(source: str) -> str:
    # Keep our names out of the user's kernel.
    return f"exec({json.dumps(source)}, {{'__name__': 'colabctl'}})\n"


async def _run(transport: TransportAdapter, session: str, source: str, what: str) -> None:
    result = await transport.execute(session, _isolated(source))
    if not result.ok or "COLABCTL_FILES_OK" not in result.text:
        detail = f"{result.error.ename}: {result.error.evalue}" if result.error else result.text
        raise FileTransferError(f"{what} failed on the runtime: {detail.strip()[-300:]}")


def _remote_path(path: str) -> str:
    return path if path.startswith("/") else f"/content/{path.removeprefix('./')}"


async def upload_tree(
    transport: TransportAdapter,
    session: str,
    folder: Path,
    remote_path: str,
    *,
    exclude: tuple[str, ...] = (),
) -> int:
    """Copy the contents of ``folder`` into ``remote_path``; returns the number of files."""
    remote_archive = f"{_REMOTE_TMP}/{uuid.uuid4().hex}.tar.gz"
    await _run(
        transport,
        session,
        f"import os\nos.makedirs({_REMOTE_TMP!r}, exist_ok=True)\nprint('COLABCTL_FILES_OK')\n",
        "Preparing the upload",
    )
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "folder.tar.gz"
        count = pack(folder, archive, exclude=exclude)
        await transport.upload(session, archive, remote_archive)
    await _run(
        transport,
        session,
        "import os, tarfile\n"
        f"src, dst = {remote_archive!r}, {_remote_path(remote_path)!r}\n"
        "os.makedirs(dst, exist_ok=True)\n"
        "try:\n"
        "    with tarfile.open(src, 'r:gz') as t: t.extractall(dst, filter='data')\n"
        "finally:\n"
        "    os.remove(src)\n"
        "print('COLABCTL_FILES_OK')\n",
        "Unpacking the folder",
    )
    return count


async def download_tree(
    transport: TransportAdapter, session: str, remote_path: str, folder: Path
) -> None:
    """Copy the contents of the runtime folder ``remote_path`` into ``folder``."""
    remote_archive = f"{_REMOTE_TMP}/{uuid.uuid4().hex}.tar.gz"
    await _run(
        transport,
        session,
        f"{_ADD_TREE}\nimport tarfile\n"
        f"src, dst = {_remote_path(remote_path)!r}, {remote_archive!r}\n"
        "if not os.path.isdir(src): raise NotADirectoryError(src)\n"
        f"os.makedirs({_REMOTE_TMP!r}, exist_ok=True)\n"
        "with tarfile.open(dst, 'w:gz', compresslevel=3, dereference=True) as t:\n"
        "    add_tree(t, src, lambda path: '.colabctl' in path.split('/'))\n"
        "print('COLABCTL_FILES_OK')\n",
        "Packing the folder",
    )
    try:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "folder.tar.gz"
            await transport.download(session, remote_archive, archive)
            unpack(archive, folder)
    finally:
        await transport.execute(
            session,
            _isolated(
                f"import os\nos.path.exists({remote_archive!r}) and os.remove({remote_archive!r})\n"
            ),
        )


__all__ = ["DEFAULT_EXCLUDES", "download_tree", "is_excluded", "pack", "unpack", "upload_tree"]
