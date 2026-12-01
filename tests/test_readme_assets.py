from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock
from xml.etree import ElementTree

import pytest

from bunkerweb_mcp.config import Settings
from bunkerweb_mcp.mcp_adapter import create_fastmcp_server
from bunkerweb_mcp.skill_catalog import load_skills
from bunkerweb_mcp.tools import Tools

ASSETS = Path(__file__).resolve().parents[1] / "docs" / "assets"


@pytest.mark.parametrize(
    "filename", ["stats.svg", "architecture-light.svg", "architecture-dark.svg"]
)
@pytest.mark.asyncio
async def test_readme_svg_counts(filename: str) -> None:
    svg = ElementTree.parse(ASSETS / filename).getroot()
    labels = [
        "".join(node.itertext()).strip() for node in svg.iter("{http://www.w3.org/2000/svg}text")
    ]
    # The README lists optional local-log and remote-search tools separately.
    settings = Settings(
        _env_file=None,
        SEARCH_MODE="disabled",
        MCP_ENABLE_SKILLS=False,
        MCP_READ_ONLY=False,
        BUNKERWEB_LOGS_PATH=None,
    )
    server = create_fastmcp_server(settings, Tools(Mock()))
    tools = str(len(await server.list_tools()))
    skills = str(len(load_skills()))

    if filename == "stats.svg":
        pairs = list(pairwise(labels))
        assert (tools, "API tools") in pairs
        assert (skills, "Agent Skills") in pairs
        accessible_labels = svg.attrib["aria-label"].split(", ")
        assert f"{tools} API tools" in accessible_labels
        assert f"{skills} Agent Skills" in accessible_labels
        return

    resources = sum(r.mime_type == "application/json" for r in await server.list_resources())
    assert f"{tools} API tools" in labels
    assert f"{skills} Agent Skills" in labels
    assert f"{resources} JSON resources" in labels
