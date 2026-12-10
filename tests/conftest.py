"""Test configuration: make ``pottery`` importable from ``src`` when the package
has not been pip-installed, and share generated media between tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# A dependency environment prepared at <repo>/.venv (``uv sync``) may not be the
# running interpreter's own, and the interpreter may carry other versions of the
# pinned packages, so its site-packages goes first (pytest/pluggy are already
# imported by now and resolve their submodules via their own __path__), and is
# exported for ``python -m pottery`` subprocesses. No-op when .venv is absent.
for _sp in sorted(ROOT.glob(".venv/lib/python3*/site-packages")):
    if _sp.is_dir():
        if str(_sp) not in sys.path:
            sys.path.insert(0, str(_sp))
        _pp = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
        if str(_sp) not in _pp:
            os.environ["PYTHONPATH"] = os.pathsep.join([str(_sp)] + _pp)
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
sys.path.insert(0, str(Path(__file__).resolve().parent))


@pytest.fixture(scope="session")
def shared_media(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Real generated video reused by many tests (generation is the slow part)."""
    from pottery.demo import make_media

    return make_media(tmp_path_factory.mktemp("media"), ("active", "quiet"), seconds=60)
