#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Location: ./scripts/measure_catalog_tokens.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Measure the cold-start token cost of a tool catalog.

A client loads every tool definition from ``tools/list`` before the first user turn.
This script reports what that costs, per tool and in total, so a catalog can be
compared before and after curation. It is step 1 of the prototype plan in issue #7759.

Two input modes:

``--tools-list FILE``
    A captured ``tools/list`` result from the client that matters. Accepts either the
    JSON-RPC response or the bare result object. This mode is authoritative, because
    it counts exactly the bytes the client received.

``--db FILE``
    The gateway database. Rebuilds each wire payload the way
    ``transports/streamablehttp_transport.py::_to_mcp_tool`` does, for an offline
    estimate without a running gateway. Use ``--server-id`` to scope to one virtual
    server.

Token counts use ``tiktoken`` when it is installed, and a character heuristic
otherwise. The report names the method so the numbers are not misread.

Usage:
    python scripts/measure_catalog_tokens.py --db mcp.db
    python scripts/measure_catalog_tokens.py --db mcp.db --server-id <uuid> --top 10
    python scripts/measure_catalog_tokens.py --tools-list capture.json --json
"""

# Future
from __future__ import annotations

# Standard
import argparse
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

#: Average characters per token for JSON-heavy English text. Used only when tiktoken
#: is absent. Measured against tiktoken on tool schemas, which run punctuation-dense.
_CHARS_PER_TOKEN = 3.5

#: Wire field order from ``_to_mcp_tool``. ``None`` values never reach the client.
_WIRE_FIELDS = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")


def build_counter(force_heuristic: bool = False) -> Tuple[Callable[[str], int], str]:
    """Return a token counter and the name of the method it uses.

    Args:
        force_heuristic: Skip tiktoken even when it is installed.

    Returns:
        Tuple of the counting function and a human-readable method name.
    """
    if not force_heuristic:
        try:
            # Third-Party
            import tiktoken  # pylint: disable=import-outside-toplevel

            encoding = tiktoken.get_encoding("cl100k_base")
            return (lambda text: len(encoding.encode(text)), "tiktoken cl100k_base")
        except ImportError:
            pass
    return (lambda text: round(len(text) / _CHARS_PER_TOKEN), f"heuristic chars/{_CHARS_PER_TOKEN}")


def _wire_payload(record: Dict[str, Any]) -> Dict[str, Any]:
    """Return one MCP tool payload with empty fields dropped.

    Args:
        record: Raw field values for a single tool.

    Returns:
        The payload a client receives for that tool.
    """
    return {field: record[field] for field in _WIRE_FIELDS if record.get(field) is not None}


def load_from_capture(path: Path) -> List[Dict[str, Any]]:
    """Read tool payloads from a captured ``tools/list`` response.

    Args:
        path: File holding the JSON-RPC response or a bare result object.

    Returns:
        One payload per advertised tool.

    Raises:
        ValueError: If the file holds no ``tools`` array.
    """
    document = json.loads(path.read_text(encoding="utf-8"))
    container = document.get("result", document) if isinstance(document, dict) else document
    tools = container.get("tools") if isinstance(container, dict) else container
    if not isinstance(tools, list):
        raise ValueError(f"{path} holds no tools array")
    return tools


def load_from_db(path: Path, server_id: Optional[str], separator: str) -> List[Dict[str, Any]]:
    """Rebuild tool payloads from the gateway database.

    Args:
        path: SQLite database file.
        server_id: Optional virtual server to scope the catalog to.
        separator: Value of ``GATEWAY_TOOL_NAME_SEPARATOR``.

    Returns:
        One payload per enabled tool, in catalog order.
    """
    query = """
        SELECT t.custom_name_slug, t.gateway_id, g.name AS gateway_name, t.title,
               t.description, t.input_schema, t.output_schema, t.annotations
        FROM tools t
        LEFT JOIN gateways g ON g.id = t.gateway_id
    """
    parameters: List[Any] = []
    if server_id:
        query += " JOIN server_tool_association a ON a.tool_id = t.id AND a.server_id = ?"
        parameters.append(server_id)
    query += " WHERE t.enabled = 1 ORDER BY t.id"

    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(query, parameters).fetchall()
    finally:
        connection.close()

    payloads = []
    for row in rows:
        slug = _slugify(row["custom_name_slug"] or "")
        name = f"{_slugify(row['gateway_name'] or '')}{separator}{slug}" if row["gateway_id"] else slug
        payloads.append(
            _wire_payload(
                {
                    "name": name,
                    "title": row["title"],
                    "description": row["description"] or "",
                    "inputSchema": _decode(row["input_schema"]),
                    "outputSchema": _decode(row["output_schema"]),
                    "annotations": _decode(row["annotations"]) or None,
                }
            )
        )
    return payloads


def _slugify(value: str) -> str:
    """Return a lowercase hyphenated slug.

    Args:
        value: Raw name.

    Returns:
        The slug the gateway would compute for simple names.
    """
    return "-".join(part for part in value.lower().replace("_", "-").split() if part) or value.lower()


def _decode(value: Any) -> Any:
    """Return a JSON column as a Python value.

    Args:
        value: Column value, possibly a JSON string.

    Returns:
        The decoded value, or the input when it is not JSON text.
    """
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return value
    return value


def measure(payloads: List[Dict[str, Any]], counter: Callable[[str], int]) -> List[Dict[str, Any]]:
    """Return per-tool size measurements, heaviest first.

    Args:
        payloads: MCP tool payloads as sent to a client.
        counter: Token counting function.

    Returns:
        One record per tool with name, bytes, tokens and a per-field split.
    """
    measurements = []
    for payload in payloads:
        serialized = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        measurements.append(
            {
                "name": payload.get("name", "<unnamed>"),
                "bytes": len(serialized.encode("utf-8")),
                "tokens": counter(serialized),
                "description_tokens": counter(payload.get("description") or ""),
                "input_schema_tokens": counter(_compact(payload.get("inputSchema"))),
                "output_schema_tokens": counter(_compact(payload.get("outputSchema"))),
            }
        )
    return sorted(measurements, key=lambda item: item["tokens"], reverse=True)


def _compact(value: Any) -> str:
    """Return a JSON value serialized without whitespace.

    Args:
        value: Any JSON-serializable value, possibly absent.

    Returns:
        Compact JSON text, or an empty string when the value is absent.
    """
    return "" if value is None else json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def render(measurements: List[Dict[str, Any]], method: str, top: int) -> str:
    """Return the human-readable report.

    Args:
        measurements: Per-tool measurements, heaviest first.
        method: Name of the token counting method.
        top: How many of the heaviest tools to list.

    Returns:
        The formatted report.
    """
    if not measurements:
        return "No enabled tools matched."

    total = sum(item["tokens"] for item in measurements)
    count = len(measurements)
    heaviest = measurements[:top]
    heaviest_share = sum(item["tokens"] for item in heaviest) / total * 100 if total else 0.0
    output_share = sum(item["output_schema_tokens"] for item in measurements) / total * 100 if total else 0.0
    description_share = sum(item["description_tokens"] for item in measurements) / total * 100 if total else 0.0

    lines = [
        f"Catalog: {count} tools, {total} tokens, {sum(i['bytes'] for i in measurements)} bytes",
        f"Counting method: {method}",
        f"Mean per tool: {total / count:.0f} tokens",
        f"Heaviest {len(heaviest)} tools: {heaviest_share:.0f}% of the total",
        f"Field share: descriptions {description_share:.0f}%, output schemas {output_share:.0f}%",
        "",
        f"{'tokens':>8}  {'desc':>6}  {'in':>7}  {'out':>7}  name",
    ]
    for item in heaviest:
        lines.append(f"{item['tokens']:>8}  {item['description_tokens']:>6}  {item['input_schema_tokens']:>7}  {item['output_schema_tokens']:>7}  {item['name']}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    """Run the measurement and print the report.

    Args:
        argv: Command-line arguments, defaulting to ``sys.argv``.

    Returns:
        Process exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--tools-list", type=Path, help="Captured tools/list response")
    source.add_argument("--db", type=Path, help="Gateway SQLite database")
    parser.add_argument("--server-id", help="Scope the --db catalog to one virtual server")
    parser.add_argument("--separator", default="-", help="GATEWAY_TOOL_NAME_SEPARATOR value (default: -)")
    parser.add_argument("--top", type=int, default=15, help="How many heaviest tools to list (default: 15)")
    parser.add_argument("--heuristic", action="store_true", help="Skip tiktoken even when installed")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit measurements as JSON")
    arguments = parser.parse_args(argv)

    counter, method = build_counter(arguments.heuristic)
    try:
        if arguments.tools_list:
            payloads = load_from_capture(arguments.tools_list)
        else:
            payloads = load_from_db(arguments.db, arguments.server_id, arguments.separator)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    measurements = measure(payloads, counter)
    if arguments.as_json:
        print(json.dumps({"method": method, "tools": measurements}, indent=2))
    else:
        print(render(measurements, method, arguments.top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
