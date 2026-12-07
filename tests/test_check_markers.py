"""`make check-markers` fails closed (hactl-companion #188).

The gate greps the tree for unresolved oracle markers. It used to read
`git grep`'s exit status as a plain if: 0 meant "markers found", anything else
meant "clean". Outside a git checkout `git grep` exits 128 ("not a git
repository"), so the gate passed without having looked at a single file — the
one answer a gate must never give when it could not do its job.

Each case runs the real Makefile target in a scratch directory, so the test
pins the recipe as `make` executes it, not a re-implementation of it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import TREE_ROOT

# Spelled in two halves so this file does not itself trip the gate it tests.
MARKER = "[NEEDS " + "ORACLE: does HA do this?]"


def _run(directory: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    # Never let git find a repository above the scratch directory (the test
    # tree itself may live inside one).
    env["GIT_CEILING_DIRECTORIES"] = str(directory.parent)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    return subprocess.run(
        ["make", "-s", "check-markers"], cwd=directory, env=env, capture_output=True, text=True, check=False
    )


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    if shutil.which("make") is None or shutil.which("git") is None:
        pytest.fail("make and git are required to test the check-markers gate")
    directory = tmp_path / "tree"
    directory.mkdir()
    shutil.copy(TREE_ROOT / "Makefile", directory / "Makefile")
    (directory / "clean.py").write_text("x = 1\n", encoding="utf-8")
    return directory


def _git_init(directory: Path) -> None:
    subprocess.run(["git", "init", "-q", str(directory)], check=True, capture_output=True)


def test_outside_a_git_checkout_the_gate_fails(scratch: Path) -> None:
    """It cannot enumerate the files, so it must not report them clean."""
    (scratch / "notes.md").write_text(f"{MARKER}\n", encoding="utf-8")
    result = _run(scratch)
    assert result.returncode != 0, f"check-markers passed outside a git checkout:\n{result.stdout}{result.stderr}"
    assert "could not enumerate" in result.stdout + result.stderr


def test_a_clean_checkout_passes(scratch: Path) -> None:
    _git_init(scratch)
    result = _run(scratch)
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_marker_in_an_untracked_file_fails(scratch: Path) -> None:
    _git_init(scratch)
    (scratch / "notes.md").write_text(f"{MARKER}\n", encoding="utf-8")
    result = _run(scratch)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "unresolved [NEEDS" in result.stdout + result.stderr
