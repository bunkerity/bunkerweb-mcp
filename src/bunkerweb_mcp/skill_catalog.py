"""Catalog of the bundled BunkerWeb skills and the operator's own, served as MCP resources."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml  # type: ignore[import-untyped]

SKILLS_DIR = Path(__file__).with_name("data") / "skills"
SKILL_URI_PREFIX = "skill://bunkerweb"

MAX_FILES = 512
MAX_BYTES = 16 * 1024 * 1024
_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)^---[ \t]*\r?$", re.DOTALL | re.MULTILINE)


@dataclass(frozen=True, slots=True)
class SkillFile:
    """One file of a skill, served verbatim."""

    uri: str
    text: str
    digest: str
    size: int
    mime_type: str


@dataclass(frozen=True, slots=True)
class SkillEntry:
    """A skill directory with its parsed ``SKILL.md`` frontmatter."""

    name: str
    uri: str
    frontmatter: dict[str, Any]
    files: tuple[SkillFile, ...]


def _frontmatter(skill: str, text: str) -> dict[str, Any]:
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise ValueError(f"{skill}: SKILL.md has no frontmatter at byte 0")
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ValueError(f"{skill}: invalid frontmatter YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{skill}: frontmatter is not a mapping")
    try:
        json.dumps(data)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{skill}: frontmatter is not JSON-serialisable: {exc}") from exc

    name = data.get("name")
    if not isinstance(name, str) or len(name) > 64 or not _NAME_RE.match(name) or name != skill:
        raise ValueError(f"{skill}: frontmatter name {name!r} is invalid or differs from the dir")
    description = data.get("description")
    if not isinstance(description, str) or not 1 <= len(description) <= 1024:
        raise ValueError(f"{skill}: description must be 1 to 1024 characters")
    return data


def _tree(skill: str, skill_dir: Path) -> Iterator[tuple[str, Path]]:
    """Yield ``(relative name, path)`` for each file of a bundled skill; refuse any symlink."""
    for path in sorted(skill_dir.rglob("*")):
        rel = path.relative_to(skill_dir).as_posix()
        if path.is_symlink():
            raise ValueError(f"{skill}: {rel} is a symlink")
        if not path.is_dir():
            yield rel, path


def _raise(exc: OSError) -> None:
    raise exc


def _confined_tree(skill: str, skill_dir: Path, confine: Path) -> Iterator[tuple[str, Path]]:
    """Yield ``(relative name, resolved path)`` for each file of an operator skill.

    Dot names are skipped. A link must resolve inside ``confine``; a linked folder is refused.
    """
    # os.walk, not rglob: rglob skips a folder it cannot read instead of failing.
    for top, dirs, names in os.walk(skill_dir, onerror=_raise):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in dirs + sorted(n for n in names if not n.startswith(".")):
            path = Path(top, name)
            rel = path.relative_to(skill_dir).as_posix()
            # realpath, not resolve(): before 3.13 resolve() raises RuntimeError on a link loop.
            real = Path(os.path.realpath(path))
            if not real.is_relative_to(confine):
                raise ValueError(f"{skill}: {rel} leaves the folder")
            if not real.is_dir():
                yield rel, real
            elif path.is_symlink():
                raise ValueError(f"{skill}: {rel} is a linked folder")


def _read_files(
    skill: str, skill_dir: Path, *, base_uri: str, confine: Path | None = None
) -> tuple[SkillFile, ...]:
    files: list[SkillFile] = []
    total = 0
    tree = _tree(skill, skill_dir) if confine is None else _confined_tree(skill, skill_dir, confine)
    for rel, path in tree:
        if not path.is_file():
            raise ValueError(f"{skill}: {rel} is not a regular file")
        if len(files) >= MAX_FILES:
            raise ValueError(f"{skill}: more than {MAX_FILES} files")
        raw = path.read_bytes()
        total += len(raw)
        if total > MAX_BYTES:
            raise ValueError(f"{skill}: more than {MAX_BYTES} bytes in total")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{skill}: {rel} is not valid UTF-8") from exc
        # The SDK refuses a raw "#" or "?" in an address; bundled names need no encoding.
        try:
            encoded = quote(rel, safe="/")
        except UnicodeEncodeError as exc:
            raise ValueError(f"{skill}: file name {rel!r} is not valid UTF-8") from exc
        # ponytail: UTF-8 text only; add blob resources when a skill ships a binary file
        mime = (
            "text/markdown"
            if rel.endswith(".md")
            else mimetypes.guess_type(encoded)[0] or "text/plain"
        )
        files.append(
            SkillFile(
                uri=f"{base_uri}/{encoded}",
                text=text,
                digest="sha256:" + hashlib.sha256(raw).hexdigest(),
                size=len(raw),
                mime_type=mime,
            )
        )
    return tuple(sorted(files, key=lambda f: f.uri))


def _entry(skill: str, skill_dir: Path, base_uri: str, confine: Path | None = None) -> SkillEntry:
    files = _read_files(skill, skill_dir, base_uri=base_uri, confine=confine)
    skill_md = next((f for f in files if f.uri == f"{base_uri}/SKILL.md"), None)
    if skill_md is None:
        raise ValueError(f"{skill}: no SKILL.md")
    return SkillEntry(
        name=skill,
        uri=skill_md.uri,
        frontmatter=_frontmatter(skill, skill_md.text),
        files=files,
    )


def load_skills(root: Path = SKILLS_DIR) -> tuple[SkillEntry, ...]:
    """Load every skill under ``root``; raise ``ValueError`` naming the offending skill dir."""

    entries: list[SkillEntry] = []
    for skill_dir in sorted(p for p in root.iterdir() if p.is_dir() or p.is_symlink()):
        skill = skill_dir.name
        if skill_dir.is_symlink():
            raise ValueError(f"{skill}: skill dir is a symlink")
        entries.append(_entry(skill, skill_dir, f"{SKILL_URI_PREFIX}/{skill}"))
    return tuple(entries)


def load_operator_skills(root: Path, reserved: Collection[str] = ()) -> tuple[SkillEntry, ...]:
    """Load the skills an operator keeps under ``root``, served as ``skill://<name>/``.

    Dot names and plain files beside the skill folders are ignored. Links are accepted while
    they resolve inside ``root``, as in a Kubernetes ConfigMap mount.

    Raises:
        ValueError: If a skill is invalid, leaves ``root`` or uses a ``reserved`` name.
        OSError: If a path cannot be read.
    """

    root = Path(os.path.realpath(root))
    entries: list[SkillEntry] = []
    for child in sorted(root.iterdir()):
        if child.name.startswith("."):
            continue
        skill = child.name
        skill_dir = Path(os.path.realpath(child))
        if not skill_dir.is_relative_to(root):
            raise ValueError(f"{skill}: leaves the folder")
        if skill_dir.is_file():
            continue
        if not skill_dir.is_dir():
            raise ValueError(f"{skill}: broken link or not a folder")
        if skill in reserved:
            raise ValueError(f"{skill}: a bundled skill already has this name")
        entries.append(_entry(skill, skill_dir, f"skill://{skill}", confine=root))
    if not entries:
        raise ValueError("no skill folder in it")
    return tuple(entries)
