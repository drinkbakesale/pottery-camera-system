"""Filesystem confinement helpers.

Camera names, remote media paths and clip names are untrusted text.  Nothing
derived from them may leave the configured roots, and no external command is
ever built by string interpolation (all subprocess calls use argv lists).
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path, PurePosixPath

_RESERVED_WINDOWS = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_UNSAFE = re.compile(r"[^A-Za-z0-9 ._-]+")


def safe_name(name: str, fallback: str = "item", max_len: int = 64) -> str:
    """Make ``name`` safe as a single path component on every OS."""
    text = unicodedata.normalize("NFKC", str(name))
    text = _UNSAFE.sub("_", text)
    text = re.sub(r"_+", "_", text)
    text = re.sub(r"\s+", " ", text).strip(" ._")
    text = text[:max_len].strip(" ._")
    if not text or text.lower() in _RESERVED_WINDOWS or set(text) <= {"_", "-"}:
        return fallback
    return text


def validate_remote_path(remote_path: str) -> str:
    """Reject remote media paths that could escape a root if misused.

    The camera is trusted to hold footage, not to be bug-free: reject absolute
    paths, ``..``, backslashes, NULs/control characters and empty components.
    """
    if not isinstance(remote_path, str) or not remote_path:
        raise ValueError("remote path must be a non-empty string")
    if any(ord(c) < 32 or c == "\x7f" for c in remote_path):
        raise ValueError(f"remote path contains control characters: {remote_path!r}")
    if "\\" in remote_path or remote_path.startswith("/") or re.match(r"^[A-Za-z]:", remote_path):
        raise ValueError(f"remote path must be relative and use '/': {remote_path!r}")
    parts = remote_path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"remote path has empty or traversal components: {remote_path!r}")
    return remote_path


def safe_local_basename(remote_path: str) -> str:
    """Local file name for a remote path: sanitized basename, extension kept."""
    validate_remote_path(remote_path)
    base = PurePosixPath(remote_path).name
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    stem = safe_name(stem, fallback="media", max_len=80)
    ext = re.sub(r"[^A-Za-z0-9]", "", ext)[:8]
    return f"{stem}.{ext}" if ext else stem


def is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def confine(root: Path, *parts: str) -> Path:
    """Join ``parts`` under ``root``; raise if the *resolved* result escapes it
    (traversal, absolute components, or a symlink pointing outside)."""
    for part in parts:
        if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
            raise ValueError(f"unsafe path component: {part!r}")
    path = root.joinpath(*parts)
    if not is_within(root, path):
        raise ValueError(f"path escapes root {root}: {path}")
    return path
