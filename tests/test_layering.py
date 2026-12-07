"""C-24 / D-29: the layering contract in ``.importlinter`` holds, and it can fail.

``make lint`` runs ``lint-imports`` on the tree as it is. These tests run it
too, so the unit tier enforces the contract on its own, and then on copies of
the package with one forbidden import planted each — the import that existed
before D-29 where there was one — to prove every contract can go red.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CONTRACT = REPO / ".importlinter"


def _lint_imports(src: Path) -> subprocess.CompletedProcess[str]:
    """Run lint-imports against the ``companion`` package found in ``src``."""
    env = {**os.environ, "PYTHONPATH": str(src)}
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from importlinter.cli import lint_imports; "
            "sys.exit(lint_imports(config_filename=sys.argv[1], no_cache=True, no_logo=True))",
            str(CONTRACT),
        ],
        cwd=src,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_the_tree_keeps_the_contract() -> None:
    result = _lint_imports(REPO / "src")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 broken" in result.stdout


@pytest.mark.parametrize(
    ("module", "planted", "contract"),
    [
        # blockrm's own import before D-29: a core module reaching into a route module.
        (
            "blockrm.py",
            "from companion.routes.helpers import ALLOWED_DOMAINS as _OLD_HELPER_DOMAINS\n",
            "Core modules never import route modules",
        ),
        # routes/wiring's before D-29: a route module importing a sibling for a constant.
        (
            "routes/wiring.py",
            "from companion.routes.helpers import ALLOWED_DOMAINS as _OLD_HELPER_DOMAINS\n",
            "Route modules never import each other",
        ),
        ("domains.py", "import companion.includes as _planted\n", "domains imports nothing from companion"),
        # core -> server -> routes: the server's exemption from the first contract would hide it.
        ("wiring.py", "import companion.server as _planted\n", "Only the entry point imports the server"),
    ],
)
def test_a_planted_import_breaks_the_contract(tmp_path: Path, module: str, planted: str, contract: str) -> None:
    src = tmp_path / "src"
    shutil.copytree(REPO / "src" / "companion", src / "companion", ignore=shutil.ignore_patterns("__pycache__"))
    target = src / "companion" / module
    target.write_text(target.read_text(encoding="utf-8") + "\n" + planted, encoding="utf-8")

    result = _lint_imports(src)

    assert result.returncode != 0, result.stdout
    # One planted import can break more than one contract (a core module that
    # imports a route also links the route modules that import it); the one
    # named must be among them.
    broken = [line for line in result.stdout.splitlines() if " BROKEN" in line]
    assert any(line.startswith(contract) for line in broken), result.stdout
