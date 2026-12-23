"""Uploading and downloading whole folders."""

from __future__ import annotations

import io
import shutil
import tarfile
from pathlib import Path

import pytest

from colabctl.errors import FileTransferError
from colabctl.sdk.client import ColabSession
from colabctl.transport import files
from conftest import LocalExecTransport


class LocalDisk(LocalExecTransport):
    """Runs code locally, and copies files instead of sending them."""

    async def upload(self, name: str, local_path: Path, remote_path: str) -> None:
        shutil.copyfile(local_path, remote_path)

    async def download(self, name: str, remote_path: str, local_path: Path) -> None:
        shutil.copyfile(remote_path, local_path)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ColabSession:
    monkeypatch.setattr(files, "_REMOTE_TMP", str(tmp_path / "remote-tmp"))
    return ColabSession(LocalDisk(), "s")


def _write(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)


def _names(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


async def test_round_trip_leaves_out_what_is_never_wanted(
    session: ColabSession, tmp_path: Path
) -> None:
    src = tmp_path / "src"
    _write(src, "train.py", "data/a b#c.csv", ".git/config", "pkg/__pycache__/x.pyc", "big.ckpt")
    (src / "empty").mkdir()
    await session.upload(src, str(tmp_path / "vm"), exclude=("*.ckpt",))
    assert _names(tmp_path / "vm") == {"train.py", "data/a b#c.csv"}
    assert (tmp_path / "vm" / "empty").is_dir()

    await session.download(str(tmp_path / "vm"), tmp_path / "back", recursive=True)
    assert _names(tmp_path / "back") == {"train.py", "data/a b#c.csv"}
    assert list((tmp_path / "remote-tmp").iterdir()) == []  # archives are cleaned up


async def test_downloading_a_folder_that_is_not_there(
    session: ColabSession, tmp_path: Path
) -> None:
    with pytest.raises(FileTransferError):
        await session.download(str(tmp_path / "missing"), tmp_path / "out", recursive=True)


def test_an_archive_cannot_write_outside_the_folder(tmp_path: Path) -> None:
    archive = tmp_path / "evil.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        member = tarfile.TarInfo("../escaped.txt")
        member.size = 1
        tar.addfile(member, io.BytesIO(b"x"))
    with pytest.raises(FileTransferError):
        files.unpack(archive, tmp_path / "out")
    assert not (tmp_path / "escaped.txt").exists()


async def test_links_are_followed(session: ColabSession, tmp_path: Path) -> None:
    real, shared = tmp_path / "real", tmp_path / "shared"
    _write(real, "a.txt")
    _write(shared, "b.txt")
    (real / "linked").symlink_to(shared)
    (real / "file.txt").symlink_to(shared / "b.txt")
    (real / "dead").symlink_to(tmp_path / "nowhere")
    (real / "loop").symlink_to(real)
    link = tmp_path / "link"
    link.symlink_to(real)

    await session.upload(link, str(tmp_path / "vm"))
    expected = {"a.txt", "linked/b.txt", "file.txt"}
    assert _names(tmp_path / "vm") == expected
    assert not (tmp_path / "vm" / "file.txt").is_symlink()

    await session.download(str(link), tmp_path / "back", recursive=True)
    assert _names(tmp_path / "back") == expected


async def test_an_upload_of_nothing_is_an_error(session: ColabSession, tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    with pytest.raises(FileTransferError, match="no files"):
        await session.upload(tmp_path / "empty", str(tmp_path / "vm"))
