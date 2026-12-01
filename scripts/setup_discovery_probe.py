#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Location: ./scripts/setup_discovery_probe.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Build a throwaway discovery probe from REST tools that address the gateway itself.

This is step 2 of the prototype plan in issue #7759. It answers one question before
any gateway code changes: can a model find a tool by search, read its schema, and
call it, instead of loading the whole catalog up front?

THROWAWAY INSTANCES ONLY. The probe is not a feature and must not reach a shared or
production gateway. Two reasons:

* The probe tools carry one static bearer token, so every call they make runs as that
  principal rather than the caller. Layer 1 scoping and RBAC apply to the token, not
  to whoever drives the model.
* The gateway must run with ``SSRF_ALLOW_LOCALHOST=true`` to address itself, which
  removes a guard that exists for good reason.

Use a throwaway database and a low-privilege token, and delete the probe afterwards.

The probe registers three REST tools and one virtual server:

``probe_search_tools``
    ``GET /v1/search`` scoped to tools. Returns ids and names only, because the
    search route carries no descriptions.
``probe_describe_tool``
    ``GET /v1/tools/{tool_id}``, trimmed to name, description and input schema.
``probe_call_tool``
    ``POST /rpc`` with the legacy ``method=<tool name>`` envelope.

Usage:
    export MCPGATEWAY_BEARER_TOKEN=$(python -m mcpgateway.utils.create_jwt_token \\
        --username admin@example.com --exp 10080)
    python scripts/setup_discovery_probe.py
    python scripts/setup_discovery_probe.py --delete
"""

# Future
from __future__ import annotations

# Standard
import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.request

#: Name of the virtual server that carries the probe tools.
SERVER_NAME = "discovery-probe"

#: Marker applied to every object this script creates, so teardown is unambiguous.
PROBE_TAG = "discovery-probe"


def _request(base_url: str, token: str, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
    """Call the gateway API and return the decoded response.

    Args:
        base_url: Gateway base URL.
        token: Bearer token for the API call.
        method: HTTP method.
        path: Path below the base URL.
        body: Optional JSON body.

    Returns:
        The decoded response, or None for an empty body.

    Raises:
        RuntimeError: If the gateway answers with an error status.
    """
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"{base_url}{path}", data=payload, method=method)  # nosec B310 - operator-supplied gateway URL
    request.add_header("Authorization", f"Bearer {token}")
    if payload is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310 - operator-supplied gateway URL
            text = response.read().decode("utf-8")
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"{method} {path} failed: {error.code} {detail}") from error
    return json.loads(text) if text else None


def tool_definitions(gateway_url: str, probe_token: str) -> List[Dict[str, Any]]:
    """Return the three probe tool payloads.

    Args:
        gateway_url: URL the probe tools call back to.
        probe_token: Static bearer token the probe tools carry.

    Returns:
        One ``ToolCreate`` body per probe tool.
    """
    auth = {"auth_type": "bearer", "auth_token": probe_token}
    return [
        {
            "name": "probe_search_tools",
            "displayName": "Search tools",
            "integration_type": "REST",
            "request_type": "GET",
            "url": f"{gateway_url}/v1/search?entity_types=tools",
            "description": "Find tools by keyword. Returns an id and a name for each match. Call probe_describe_tool with an id to read what the tool does before you call it.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "Keywords to search for"},
                    "limit": {"type": "integer", "description": "Maximum matches to return", "default": 10},
                },
                "required": ["q"],
            },
            "jsonpath_filter": 'response.items.map(i, {"id": i.id, "name": i.name})',
            "tags": [PROBE_TAG],
            **auth,
        },
        {
            "name": "probe_describe_tool",
            "displayName": "Describe tool",
            "integration_type": "REST",
            "request_type": "GET",
            "url": f"{gateway_url}/v1/tools/{{tool_id}}",
            "description": "Read one tool's description and input schema, using an id from probe_search_tools. Call this before probe_call_tool so the arguments match the schema.",
            "input_schema": {
                "type": "object",
                "properties": {"tool_id": {"type": "string", "description": "Tool id from probe_search_tools"}},
                "required": ["tool_id"],
            },
            "jsonpath_filter": '{"name": response.name, "description": response.description, "inputSchema": response.inputSchema}',
            "tags": [PROBE_TAG],
            **auth,
        },
        {
            "name": "probe_call_tool",
            "displayName": "Call tool",
            "integration_type": "REST",
            "request_type": "POST",
            "url": f"{gateway_url}/rpc",
            "description": 'Run a tool that probe_search_tools found. Send the name from probe_describe_tool as "method", and the tool arguments as "params".',
            "input_schema": {
                "type": "object",
                "properties": {
                    "jsonrpc": {"type": "string", "const": "2.0"},
                    "id": {"type": "integer"},
                    "method": {"type": "string", "description": "Name of the tool to run"},
                    "params": {"type": "object", "description": "Arguments for that tool"},
                },
                "required": ["jsonrpc", "id", "method", "params"],
            },
            "jsonpath_filter": "response.result",
            "tags": [PROBE_TAG],
            **auth,
        },
    ]


def _find_tool_id(base_url: str, token: str, name: str) -> Optional[str]:
    """Return the id of an existing probe tool.

    Args:
        base_url: Gateway base URL.
        token: Bearer token for the API call.
        name: Tool name to look for.

    Returns:
        The tool id, or None when the tool does not exist.
    """
    for tool in _request(base_url, token, "GET", "/v1/tools?include_inactive=true") or []:
        if tool.get("customName") == name or tool.get("originalName") == name or tool.get("name") == name:
            return tool.get("id")
    return None


def create(base_url: str, token: str, gateway_url: str, probe_token: str) -> Dict[str, Any]:
    """Register the probe tools and the virtual server that carries them.

    Args:
        base_url: Gateway base URL for API calls.
        token: Bearer token for API calls.
        gateway_url: URL the probe tools call back to.
        probe_token: Static bearer token the probe tools carry.

    Returns:
        Summary with the tool ids and the virtual server id.
    """
    tool_ids = []
    for definition in tool_definitions(gateway_url, probe_token):
        existing = _find_tool_id(base_url, token, definition["name"])
        if existing:
            print(f"  tool {definition['name']} exists, reusing {existing}")
            tool_ids.append(existing)
            continue
        created = _request(base_url, token, "POST", "/v1/tools", {"tool": definition})
        print(f"  created tool {definition['name']} -> {created['id']}")
        tool_ids.append(created["id"])

    for server in _request(base_url, token, "GET", "/v1/servers") or []:
        if server.get("name") == SERVER_NAME:
            print(f"  server {SERVER_NAME} exists, reusing {server['id']}")
            return {"tools": tool_ids, "server": server["id"]}

    body = {
        "name": SERVER_NAME,
        "description": "Throwaway discovery probe for issue #7759. Not a feature.",
        "associated_tools": tool_ids,
        "tags": [PROBE_TAG],
    }
    created = _request(base_url, token, "POST", "/v1/servers", {"server": body})
    print(f"  created server {SERVER_NAME} -> {created['id']}")
    return {"tools": tool_ids, "server": created["id"]}


def delete(base_url: str, token: str) -> None:
    """Remove the probe virtual server and its tools.

    Args:
        base_url: Gateway base URL.
        token: Bearer token for API calls.
    """
    for server in _request(base_url, token, "GET", "/v1/servers") or []:
        if server.get("name") == SERVER_NAME:
            _request(base_url, token, "DELETE", f"/v1/servers/{server['id']}")
            print(f"  deleted server {server['id']}")
    for definition in tool_definitions("http://unused", "unused"):
        tool_id = _find_tool_id(base_url, token, definition["name"])
        if tool_id:
            _request(base_url, token, "DELETE", f"/v1/tools/{tool_id}")
            print(f"  deleted tool {definition['name']}")


def main(argv: Optional[List[str]] = None) -> int:
    """Create or delete the discovery probe.

    Args:
        argv: Command-line arguments, defaulting to ``sys.argv``.

    Returns:
        Process exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:4444", help="Gateway base URL (default: http://127.0.0.1:4444)")
    parser.add_argument("--gateway-url", help="URL the probe tools call back to (default: --base-url)")
    parser.add_argument("--delete", action="store_true", help="Remove the probe instead of creating it")
    arguments = parser.parse_args(argv)

    token = os.environ.get("MCPGATEWAY_BEARER_TOKEN", "")
    if not token:
        print("error: set MCPGATEWAY_BEARER_TOKEN", file=sys.stderr)
        return 1

    try:
        if arguments.delete:
            print("Deleting discovery probe")
            delete(arguments.base_url, token)
        else:
            print("Creating discovery probe. Throwaway instances only.")
            summary = create(arguments.base_url, token, arguments.gateway_url or arguments.base_url, token)
            print(f"\nPoint an MCP client at {arguments.base_url}/servers/{summary['server']}/mcp")
    except RuntimeError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
