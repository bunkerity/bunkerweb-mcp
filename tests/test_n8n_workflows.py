"""The n8n example workflows page the list tools and authenticate with a Bearer credential.

The merge/format Code nodes are run as written in the workflow JSON, under ``node``, against
fixtures shaped like the ``/rpc`` replies of the paged list tools. Nothing here re-implements
their logic.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from bunkerweb_mcp.client import BunkerWebClient
from bunkerweb_mcp.config import Settings
from bunkerweb_mcp.tools import Tools

WORKFLOWS = Path(__file__).resolve().parent.parent / "n8n-workflows"
AGENT = "BunkerWeb AI Agent - MCP Integration.json"
LIST_SERVICES = "MCP-Tool-ListServices.json"
LIST_BANS = "MCP-Tool-ListBans.json"

# Reads stdin ``{code, items}``, runs the node's code as n8n does ("Run Once for All Items") and
# prints the returned items. ``$input.item`` mirrors n8n: the first item only.
RUNNER = r"""
const fs = require('fs');
const { code, items } = JSON.parse(fs.readFileSync(0, 'utf8'));
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const wrapped = items.map((json) => ({ json }));
const $input = {
  all: () => wrapped,
  first: () => wrapped[0],
  last: () => wrapped[wrapped.length - 1],
  item: wrapped[0],
};
new AsyncFunction('$input', code)($input).then(
  (out) => process.stdout.write(JSON.stringify(out)),
  (err) => { process.stderr.write(String(err && err.stack || err)); process.exit(1); },
);
"""

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")


def _load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((WORKFLOWS / name).read_text(encoding="utf-8"))
    return data


def _nodes(workflow: dict[str, Any], node_type: str) -> list[dict[str, Any]]:
    return [n for n in workflow["nodes"] if n["type"] == node_type]


def _code(workflow_name: str) -> str:
    codes = _nodes(_load(workflow_name), "n8n-nodes-base.code")
    assert len(codes) == 1, f"{workflow_name}: expected one Code node"
    return str(codes[0]["parameters"]["jsCode"])


def _run(workflow_name: str, pages: list[dict[str, Any]], tmp_path: Path) -> dict[str, Any]:
    """Run the Code node over one n8n item per page and return the single output item's json."""
    runner = tmp_path / "runner.js"
    runner.write_text(RUNNER, encoding="utf-8")
    payload = json.dumps({"code": _code(workflow_name), "items": pages})
    done = subprocess.run(
        ["node", str(runner)], input=payload, capture_output=True, text=True, timeout=60, check=True
    )
    out = json.loads(done.stdout)
    items = out if isinstance(out, list) else [out]
    assert len(items) == 1
    result: dict[str, Any] = items[0]["json"]
    return result


def _page(
    data: Any, *, total: int, offset: int, returned: int, request_id: str = "req-1"
) -> dict[str, Any]:
    """One ``/rpc`` reply: what the HTTP Request node emits for a page."""
    next_offset = offset + returned if offset + returned < total else None
    return {
        "id": request_id,
        "result": {
            "status": "success",
            "data": data,
            "total": total,
            "returned": returned,
            "next_offset": next_offset,
        },
    }


def _service(name: str) -> dict[str, Any]:
    return {"id": name, "method": "api", "is_draft": False, "creation_date": "2026-11-27T10:00:00Z"}


def _ban(ip: str) -> dict[str, Any]:
    return {"ip": ip, "reason": "test", "exp": 7200, "service": None}


def _instance(bans: list[dict[str, Any]]) -> dict[str, Any]:
    return {"status": "success", "data": bans}


# --- services -------------------------------------------------------------------------------


@needs_node
def test_list_services_merges_every_page_once(tmp_path: Path) -> None:
    names = [f"svc{n}.example.com" for n in range(1, 6)]
    pages = [
        _page([_service(n) for n in names[:3]], total=5, offset=0, returned=3),
        _page([_service(n) for n in names[3:]], total=5, offset=3, returned=2),
    ]

    out = _run(LIST_SERVICES, pages, tmp_path)

    assert [s["id"] for s in out["services"]] == names
    assert out["count"] == 5
    assert out["total"] == 5
    for name in names:
        assert out["message"].count(f"**{name}**") == 1
    assert out["message"].startswith("Services BunkerWeb configurés (5)")


@needs_node
def test_list_services_single_page_still_parses(tmp_path: Path) -> None:
    pages = [_page([_service("a.example.com")], total=1, offset=0, returned=1)]

    out = _run(LIST_SERVICES, pages, tmp_path)

    assert [s["id"] for s in out["services"]] == ["a.example.com"]
    assert (out["count"], out["total"]) == (1, 1)


@needs_node
def test_list_services_empty(tmp_path: Path) -> None:
    out = _run(LIST_SERVICES, [_page([], total=0, offset=0, returned=0)], tmp_path)

    assert out["services"] == []
    assert out["message"] == "Aucun service BunkerWeb configuré."


@needs_node
def test_list_services_says_so_when_the_last_page_is_missing(tmp_path: Path) -> None:
    """Pagination that stopped early must show up in the answer, not pass for a full list."""
    first = _page(
        [_service("a.example.com"), _service("b.example.com")], total=5, offset=0, returned=2
    )

    out = _run(LIST_SERVICES, [first], tmp_path)

    assert out["count"] == 2
    assert out["total"] == 5
    assert out["complete"] is False
    assert "2 sur 5" in out["message"]


# --- bans -----------------------------------------------------------------------------------


@needs_node
def test_list_bans_merges_pages_and_keeps_instances(tmp_path: Path) -> None:
    # Bans count across instances in sorted instance order; the window of 2 splits instance A.
    pages = [
        _page(
            {"bw-a": _instance([_ban("10.0.0.1"), _ban("10.0.0.2")]), "bw-b": _instance([])},
            total=5,
            offset=0,
            returned=2,
        ),
        _page(
            {"bw-a": _instance([_ban("10.0.0.3")]), "bw-b": _instance([_ban("10.0.1.1")])},
            total=5,
            offset=2,
            returned=2,
        ),
        _page(
            {"bw-a": _instance([]), "bw-b": _instance([_ban("10.0.1.2")])},
            total=5,
            offset=4,
            returned=1,
        ),
    ]

    out = _run(LIST_BANS, pages, tmp_path)

    by_ip = {b["ip"]: b["instance"] for b in out["bans"]}
    assert by_ip == {
        "10.0.0.1": "bw-a",
        "10.0.0.2": "bw-a",
        "10.0.0.3": "bw-a",
        "10.0.1.1": "bw-b",
        "10.0.1.2": "bw-b",
    }
    assert len(out["bans"]) == 5
    assert out["count"] == 5
    assert out["total"] == 5
    for ip in by_ip:
        assert out["message"].count(f"**{ip}**") == 1
    assert out["message"].startswith("IPs bannies (5)")


@needs_node
def test_list_bans_single_page_still_parses(tmp_path: Path) -> None:
    pages = [_page({"bw-a": _instance([_ban("10.0.0.1")])}, total=1, offset=0, returned=1)]

    out = _run(LIST_BANS, pages, tmp_path)

    assert [(b["ip"], b["instance"]) for b in out["bans"]] == [("10.0.0.1", "bw-a")]
    assert (out["count"], out["total"]) == (1, 1)


@needs_node
def test_list_bans_empty(tmp_path: Path) -> None:
    pages = [_page({"bw-a": _instance([])}, total=0, offset=0, returned=0)]

    out = _run(LIST_BANS, pages, tmp_path)

    assert out["bans"] == []
    assert out["message"] == "Aucune IP bannie actuellement."


@needs_node
@pytest.mark.parametrize("with_bans", [False, True])
def test_list_bans_reports_failed_instances(tmp_path: Path, with_bans: bool) -> None:
    data = {"bw-b": {"status": "error", "msg": "unreachable"}}
    if with_bans:
        data["bw-a"] = _instance([_ban("10.0.0.1")])
    count = int(with_bans)
    page = _page(data, total=count, offset=0, returned=count)
    page["result"]["status"] = "partial" if with_bans else "error"

    out = _run(LIST_BANS, [page], tmp_path)

    assert out["success"] is False
    assert out["complete"] is False
    assert "bw-b" in out["message"]
    assert "Aucune IP bannie actuellement" not in out["message"]
    assert [ban["ip"] for ban in out["bans"]] == (["10.0.0.1"] if with_bans else [])


def _real_list_bans_page(
    monkeypatch: pytest.MonkeyPatch, status_code: int, body: Any
) -> dict[str, Any]:
    """One ``/rpc`` reply built by the real client, ``list_bans`` handler and paging code.

    Only BunkerWeb's HTTP answer is faked. The tool result goes into ``result`` exactly as the
    server returns it for a successful call.
    """
    settings = Settings(CACHE_ENABLED=False, SEARCH_MODE="disabled", MCP_ENABLE_SKILLS=False)
    monkeypatch.setattr("bunkerweb_mcp.tools.ban_handlers.get_settings", lambda: settings)

    async def call() -> dict[str, Any]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(status_code, json=body)),
            base_url="http://testserver",
        ) as http:
            client = BunkerWebClient(
                Settings.model_validate({"BUNKERWEB_BASE_URL": "http://t"}), client=http
            )
            tool = Tools(client).get_tool("list_bans")
            assert tool is not None
            result: dict[str, Any] = await tool({})
            return result

    return {"id": "req-1", "result": asyncio.run(call())}


@needs_node
def test_list_bans_502_with_every_instance_down_is_not_reported_as_no_bans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What BunkerWeb answers with 502 when no instance responds (routers/bans.py).
    page = _real_list_bans_page(monkeypatch, 502, {"status": "error", "msg": "internal error"})
    assert page["result"]["status"] == "error"

    out = _run(LIST_BANS, [page], tmp_path)

    assert out["success"] is False
    assert out["complete"] is False
    assert out["bans"] == []
    assert "Aucune IP bannie actuellement" not in out["message"]
    assert "error" in out["message"]


@needs_node
def test_list_bans_502_with_one_instance_down_keeps_the_bans_but_is_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The 502 map holds only the instance that answered; the unreachable one is absent.
    body = {"bw-a": _instance([_ban("10.0.0.1"), _ban("10.0.0.2")])}
    page = _real_list_bans_page(monkeypatch, 502, body)
    assert page["result"]["status"] == "partial"

    out = _run(LIST_BANS, [page], tmp_path)

    assert out["success"] is False
    assert out["complete"] is False
    assert [(b["ip"], b["instance"]) for b in out["bans"]] == [
        ("10.0.0.1", "bw-a"),
        ("10.0.0.2", "bw-a"),
    ]
    assert "Aucune IP bannie actuellement" not in out["message"]
    assert "partial" in out["message"]


@needs_node
def test_list_bans_502_when_every_instance_responded_and_one_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # BunkerWeb also answers 502 when every instance responds and one of them answers HTTP 500.
    body = {
        "bw-a": _instance([_ban("10.0.0.1")]),
        "bw-b": {"status": "error", "msg": "internal error"},
    }
    page = _real_list_bans_page(monkeypatch, 502, body)

    out = _run(LIST_BANS, [page], tmp_path)

    assert (out["success"], out["complete"]) == (False, False)
    assert [ban["ip"] for ban in out["bans"]] == ["10.0.0.1"]
    assert "la liste des bans est incomplète" in out["message"]
    assert "n'a pas répondu" not in out["message"]
    assert "internal error" in out["message"]


@needs_node
def test_list_bans_502_with_nothing_usable_says_no_instance_returned_its_bans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = _real_list_bans_page(monkeypatch, 502, {"status": "error", "msg": "internal error"})

    out = _run(LIST_BANS, [page], tmp_path)

    assert "aucune instance n'a renvoyé ses bans" in out["message"]
    assert "internal error" in out["message"]
    assert "n'a pas répondu" not in out["message"]


@needs_node
def test_list_bans_502_with_one_empty_instance_and_one_failed_is_partial_not_none_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One instance answers with no bans, the other fails: the list is incomplete, not "nothing came back".
    body = {"bw-a": _instance([]), "bw-b": {"status": "error", "msg": "internal error"}}
    page = _real_list_bans_page(monkeypatch, 502, body)
    assert page["result"]["status"] == "partial"

    out = _run(LIST_BANS, [page], tmp_path)

    assert (out["success"], out["complete"], out["count"]) == (False, False, 0)
    assert "la liste des bans est incomplète" in out["message"]
    assert "aucune instance n'a renvoyé ses bans" not in out["message"]


@needs_node
def test_list_bans_200_from_the_real_handler_is_still_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = _real_list_bans_page(monkeypatch, 200, {"bw-a": _instance([_ban("10.0.0.1")])})

    out = _run(LIST_BANS, [page], tmp_path)

    assert (out["success"], out["complete"], out["count"]) == (True, True, 1)


@needs_node
def test_list_bans_says_so_when_the_last_page_is_missing(tmp_path: Path) -> None:
    first = _page({"bw-a": _instance([_ban("10.0.0.1")])}, total=3, offset=0, returned=1)

    out = _run(LIST_BANS, [first], tmp_path)

    assert out["count"] == 1
    assert out["total"] == 3
    assert out["complete"] is False
    assert "1 sur 3" in out["message"]


# --- paging and authentication wiring -------------------------------------------------------


def _mcp_calls(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    """HTTP Request nodes that call the MCP server."""
    return [
        n
        for n in _nodes(workflow, "n8n-nodes-base.httpRequest")
        if "bw-mcp" in n["parameters"]["url"] or "mcpUrl" in n["parameters"]["url"]
    ]


@pytest.mark.parametrize("name", [LIST_SERVICES, LIST_BANS])
def test_paged_workflows_follow_next_offset_until_null(name: str) -> None:
    (call,) = _mcp_calls(_load(name))
    paging = call["parameters"]["options"]["pagination"]["pagination"]

    assert paging["paginationMode"] == "updateAParameterInEachRequest"
    assert paging["paginationCompleteWhen"] == "other"
    assert "next_offset" in paging["completeExpression"]
    assert paging["limitPagesFetched"] is True
    (parameter,) = paging["parameters"]["parameters"]
    assert parameter["type"] == "body"
    assert "next_offset" in parameter["value"]


# n8n resolves ``paginationOptions.request`` before the first request with ``$response = {}``
# (packages/core/.../request-helpers/pagination.ts), so the expression must survive that.
EXPR_RUNNER = r"""
const fs = require('fs');
const { expr, response, json } = JSON.parse(fs.readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(new Function('$response', '$json', 'return ' + expr)(response, json)));
"""


@needs_node
@pytest.mark.parametrize("name", [LIST_SERVICES, LIST_BANS])
def test_pagination_offset_is_zero_before_the_first_response(name: str, tmp_path: Path) -> None:
    (call,) = _mcp_calls(_load(name))
    (parameter,) = call["parameters"]["options"]["pagination"]["pagination"]["parameters"][
        "parameters"
    ]
    match = re.fullmatch(r"=\{\{(.*)\}\}", parameter["value"], re.DOTALL)
    assert match, parameter["value"]
    runner = tmp_path / "expr.js"
    runner.write_text(EXPR_RUNNER, encoding="utf-8")

    def evaluate(response: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps({"expr": match.group(1), "response": response, "json": {}})
        done = subprocess.run(
            ["node", str(runner)], input=payload, capture_output=True, text=True, timeout=60
        )
        assert done.returncode == 0, done.stderr
        result: dict[str, Any] = json.loads(done.stdout)
        return result

    assert evaluate({})["offset"] == 0
    assert evaluate({"body": {"result": {"next_offset": 100}}})["offset"] == 100


def test_every_mcp_call_uses_a_header_auth_credential() -> None:
    checked = 0
    for path in sorted(WORKFLOWS.glob("*.json")):
        for node in _mcp_calls(_load(path.name)):
            where = f"{path.name}: {node['name']}"
            parameters = node["parameters"]
            assert parameters.get("authentication") == "genericCredentialType", where
            assert parameters.get("genericAuthType") == "httpHeaderAuth", where
            credential = node["credentials"]["httpHeaderAuth"]
            assert credential["name"], where
            assert not parameters.get("sendHeaders"), f"{where}: no header-borne token"
            checked += 1
    # Twelve sub-workflows plus the agent's generic MCP node.
    assert checked == 13


def test_no_workflow_carries_a_token() -> None:
    for path in sorted(WORKFLOWS.glob("*.json")):
        text = path.read_text(encoding="utf-8")
        assert "x-mcp-token" not in text.lower(), path.name
        assert not re.search(r"bearer\s+\S", text, re.IGNORECASE), path.name
        assert "?token=" not in text, path.name


def test_workflows_are_valid_json_with_unchanged_node_types() -> None:
    allowed = {
        "n8n-nodes-base.executeWorkflowTrigger",
        "n8n-nodes-base.httpRequest",
        "n8n-nodes-base.code",
        "n8n-nodes-base.set",
        "@n8n/n8n-nodes-langchain.agent",
        "@n8n/n8n-nodes-langchain.chatTrigger",
        "@n8n/n8n-nodes-langchain.toolWorkflow",
        "@n8n/n8n-nodes-langchain.lmChatAzureOpenAi",
        "@n8n/n8n-nodes-langchain.memoryBufferWindow",
    }
    for path in sorted(WORKFLOWS.glob("*.json")):
        for node in _load(path.name)["nodes"]:
            assert node["type"] in allowed, f"{path.name}: {node['type']}"
