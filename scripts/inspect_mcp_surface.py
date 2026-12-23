"""Inspect a running MCP server without calling application data tools."""

import argparse
import asyncio
import json
import os
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


def metrics(tools: list[Any]) -> dict[str, Any]:
    def size(value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

    return {
        "count": len(tools),
        "names": sorted(tool.name for tool in tools),
        "descriptor_bytes": size([tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]),
        "input_schema_bytes": size([tool.inputSchema for tool in tools]),
    }


async def inspect(url: str) -> None:
    headers = {"Accept": "application/json, text/event-stream"}
    if token := os.environ.get("MCP_INSPECT_TOKEN"):
        if not url.startswith(("https://", "http://127.0.0.1:", "http://localhost:")):
            raise ValueError("Use TLS or loopback for authenticated inspection")
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(
        headers=headers,
        timeout=httpx.Timeout(30, read=60),
    ) as client, streamable_http_client(url, http_client=client) as streams:
        read_stream, write_stream, _session_id = streams
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            page = await session.list_tools()
            tools = list(page.tools)
            while page.nextCursor:
                page = await session.list_tools(cursor=page.nextCursor)
                tools.extend(page.tools)
            resources = await session.list_resources()

    selected: dict[str, Any] = {}
    for tool in tools:
        if tool.name in {"capture_receipt", "create_receipt_draft_from_file", "open_expense_tracker"}:
            file_schema = tool.inputSchema.get("$defs", {}).get("OpenAIFileInput", {})
            selected[tool.name] = {
                "annotations": tool.annotations.model_dump() if tool.annotations else None,
                "meta": tool.meta,
                "file_properties": sorted(file_schema.get("properties", {})),
                "file_required": file_schema.get("required", []),
            }
    print(
        json.dumps(
            {
                "advertised": metrics(tools),
                "model_by_metadata": metrics([
                    tool for tool in tools if "model" in (tool.meta or {}).get("ui", {}).get("visibility", ["model"])
                ]),
                "resource_count": len(resources.resources),
                "resources": sorted(str(resource.uri) for resource in resources.resources),
                "selected": selected,
            },
            indent=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("url", nargs="?", default="http://127.0.0.1:8000/mcp")
    args = parser.parse_args()
    asyncio.run(inspect(args.url))


if __name__ == "__main__":
    main()
