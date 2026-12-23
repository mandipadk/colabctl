"""Every command and option shown in the docs and the agent skill exists."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import click
import pytest
import typer

from colabctl.cli import app

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "src" / "colabctl" / "_skills" / "colabctl"
PAGES = [
    ROOT / "README.md",
    *(ROOT / "docs" / f"{n}.md" for n in ("index", "backends", "deployment", "examples")),
    *sorted(SKILL.rglob("*.md")),
]


def _commands(text: str) -> list[str]:
    """``colabctl …`` lines of shell blocks, and inline ``colabctl …`` code."""
    found: list[str] = []
    for block in re.findall(r"```bash\n(.*?)```", text, re.S):
        for line in block.replace("\\\n", " ").splitlines():
            line = re.sub(r"\s#.*$", "", line)
            captured = re.search(r"\$\((colabctl .*)\)", line)  # ID=$(colabctl …)
            if match := captured or re.search(r"(?:^|\s)(colabctl .*)", line):
                found.append(match[1])
    prose = re.sub(r"```.*?```", "", text, flags=re.S)
    found += [c.replace("\n", " ") for c in re.findall(r"`(colabctl [^`]+)`", prose)]
    return found


def _problem(command: str) -> str | None:
    words = shlex.split(command.replace("\\|", " ").replace("[", " ").replace("]", " "))[1:]
    current: click.Command = typer.main.get_command(app)
    known = {o for p in current.params for o in p.opts}
    skip = False
    for word in words:
        if skip:  # the value of a global option such as -t
            skip = False
        elif word == "--":
            break
        elif word.startswith("-"):
            option = word.split("=")[0]
            if option not in known and option != "--help":
                return f"{current.name}: no option {option}"
            skip = option in ("-t", "--transport") and isinstance(current, click.Group)
        elif isinstance(current, click.Group):
            if not re.fullmatch(r"[a-z][a-z-]*", word):
                return None  # a placeholder such as <command>
            child = current.commands.get(word)
            if child is None:
                return f"no command {word!r}"
            current = child
            known |= {o for p in child.params for o in (*p.opts, *p.secondary_opts)}
    return None


@pytest.mark.parametrize("page", PAGES, ids=lambda p: str(p.relative_to(ROOT)))
def test_documented_commands_exist(page: Path) -> None:
    commands = _commands(page.read_text())
    problems = {c: p for c in commands if (p := _problem(c))}
    assert not problems


def test_the_check_notices_mistakes() -> None:
    assert _problem("colabctl stop -s NAME")
    assert _problem("colabctl nothing")
    assert _problem("colabctl -t native new --gpu T4") is None
