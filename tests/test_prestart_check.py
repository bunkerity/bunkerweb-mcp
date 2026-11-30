"""The image checks its startup guard once, before uvicorn spawns workers (BW-2709).

With ``--workers N`` each worker imports ``bunkerweb_mcp.main`` and dies on the fail-closed
guard, and uvicorn's supervisor respawns it forever. The Dockerfile CMD therefore imports the
module once in the shell and only then ``exec``s uvicorn. These tests run that real pre-start
command, taken from the Dockerfile, in a clean environment.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parent.parent / "Dockerfile"


def _prestart_command() -> str:
    """Return the part of the image CMD that runs before uvicorn."""
    match = re.search(r"^CMD (\[.*\])$", DOCKERFILE.read_text(), re.MULTILINE)
    assert match, "Dockerfile has no exec-form CMD"
    argv = json.loads(match.group(1))
    assert argv[:2] == ["sh", "-c"]
    prestart, sep, launch = argv[2].partition(" && ")
    assert sep, "CMD has no pre-start check before uvicorn"
    assert launch.startswith("exec uvicorn "), "uvicorn must replace the shell"
    return prestart


def _run_prestart(tmp_path: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    # Explicit env: no token, writes on, no override, so the guard sees an unauthenticated server.
    env = {
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "SEARCH_MODE": "disabled",
        **extra,
    }
    return subprocess.run(
        ["sh", "-c", _prestart_command()],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_prestart_refuses_without_token(tmp_path: Path) -> None:
    refused = _run_prestart(tmp_path)
    assert refused.returncode != 0
    assert refused.stderr.count("Refusing to start the HTTP server") == 1


def test_prestart_passes_with_token(tmp_path: Path) -> None:
    allowed = _run_prestart(tmp_path, BUNKERWEB_WEBSOCKET_TOKEN="x" * 32)
    assert allowed.returncode == 0, allowed.stderr
