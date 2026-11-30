"""Lazy, minimal MCP client for the SearXNG search server.

Only used if a command or http_url is configured. Nothing is connected at
startup and no MCP tool schemas are sent to the model: web_search is the one
compact tool exposed to the model.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any


class MCPStdio:
    def __init__(self, command: str, args: list[str] | None = None, timeout: int = 30) -> None:
        self.timeout = timeout
        self._id = 0
        self.proc = subprocess.Popen(
            [command, *(args or [])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )

    def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self._id += 1
        request_id = self._id
        message = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params or {},
        }
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("MCP server closed stdout")
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if data.get("id") != request_id:
                continue
            if "error" in data:
                raise RuntimeError(f"MCP {method} error: {data['error']}")
            return data.get("result") or {}

    def start(self) -> None:
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pawlstep", "version": "0.1"},
            },
        )
        assert self.proc.stdin is not None
        self.proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        self.proc.stdin.flush()

    def tools(self) -> list[dict[str, Any]]:
        return list(self._request("tools/list", {}).get("tools") or [])

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        result = self._request("tools/call", {"name": name, "arguments": arguments})
        parts = [
            str(item.get("text", ""))
            for item in result.get("content", [])
            if item.get("type") == "text"
        ]
        return "\n".join(parts) or json.dumps(result, ensure_ascii=False)

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()


class MCPHttp:
    """For a JSON-response MCP endpoint. Does not handle SSE streams."""

    def __init__(self, url: str, timeout: int = 30) -> None:
        self.url = url
        self.timeout = timeout
        self._id = 0

    def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        import urllib.request

        self._id += 1
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        ).encode("utf-8")
        request = urllib.request.Request(
            self.url,
            data=payload,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
        if "error" in data:
            raise RuntimeError(f"MCP {method} error: {data['error']}")
        return data.get("result") or {}

    def start(self) -> None:
        return None

    def tools(self) -> list[dict[str, Any]]:
        return list(self._request("tools/list", {}).get("tools") or [])

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        result = self._request("tools/call", {"name": name, "arguments": arguments})
        parts = [
            str(item.get("text", ""))
            for item in result.get("content", [])
            if item.get("type") == "text"
        ]
        return "\n".join(parts) or json.dumps(result, ensure_ascii=False)

    def close(self) -> None:
        return None


def build_mcp(
    command: str,
    args: list[str],
    http_url: str,
    ssh_host: str = "",
    server_path: str = "",
    timeout: int = 30,
):
    if ssh_host and server_path:
        return MCPStdio("ssh", [ssh_host, "python3", server_path], timeout)
    if command:
        return MCPStdio(command, args, timeout)
    if http_url:
        return MCPHttp(http_url, timeout)
    return None
