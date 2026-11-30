"""Server clients. Standard library only.

OllamaClient uses Ollama's native /api/chat (context set per request).
OpenAICompatClient uses llama.cpp's /v1/chat/completions (context is fixed at
server startup, so num_ctx here only informs the local budget).

Both return the same shape:
    {content, thinking, tool_calls, prompt_tokens, cached_tokens, eval_tokens}

Deliberately non-streaming: it removes the partial tool-call accumulation bug
and keeps the loop small. Prefix caching still works as long as the server
keeps the model loaded.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any


class OllamaError(RuntimeError):
    pass


def _get_json(url: str, timeout: int) -> dict[str, Any]:
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise OllamaError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise OllamaError(f"cannot reach {url}: {exc.reason}") from exc


def _post_json(url: str, payload: dict[str, Any], timeout: int) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise OllamaError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise OllamaError(f"cannot reach {url}: {exc.reason}") from exc


def _arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {"_raw": value}
        except json.JSONDecodeError:
            return {"_raw": value}
    return {}


def _tps(count: Any, duration_ns: Any) -> float | None:
    try:
        seconds = float(duration_ns) / 1e9
        return float(count) / seconds if seconds > 0 else None
    except (TypeError, ValueError):
        return None


class OllamaClient:
    backend = "ollama"

    def __init__(
        self,
        host: str,
        model: str,
        num_ctx: int,
        num_predict: int,
        temperature: float,
        keep_alive: str,
        think: bool = False,
        timeout: int = 600,
    ) -> None:
        self.host = host.rstrip("/")
        self.model = model
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self.temperature = temperature
        self.keep_alive = keep_alive
        self.think = think
        self.timeout = timeout

    def capabilities(self) -> list[str]:
        data = _post_json(self.host + "/api/show", {"model": self.model}, self.timeout)
        return list(data.get("capabilities") or [])

    def models(self) -> list[str]:
        data = _get_json(self.host + "/api/tags", self.timeout)
        return list(
            dict.fromkeys(
                str(item["name"])
                for item in (data.get("models") or [])
                if isinstance(item, dict) and item.get("name")
            )
        )

    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": self.think,
            "keep_alive": self.keep_alive,
            "options": {
                "num_ctx": self.num_ctx,
                "num_predict": self.num_predict,
                "temperature": self.temperature,
            },
        }
        if tools:
            payload["tools"] = tools

        data = _post_json(self.host + "/api/chat", payload, self.timeout)
        message = data.get("message") or {}
        calls = [
            {
                "name": (raw.get("function") or {}).get("name"),
                "arguments": _arguments((raw.get("function") or {}).get("arguments")),
            }
            for raw in (message.get("tool_calls") or [])
            if (raw.get("function") or {}).get("name")
        ]
        return {
            "content": message.get("content") or "",
            "thinking": message.get("thinking") or "",
            "tool_calls": calls,
            "prompt_tokens": data.get("prompt_eval_count"),
            "cached_tokens": data.get("prompt_eval_cached_count", 0),
            "eval_tokens": data.get("eval_count"),
            "done_reason": data.get("done_reason"),
            "prompt_tps": _tps(data.get("prompt_eval_count"), data.get("prompt_eval_duration")),
            "gen_tps": _tps(data.get("eval_count"), data.get("eval_duration")),
        }


class OpenAICompatClient:
    """For llama-server, LM Studio, or any OpenAI-compatible local endpoint."""

    backend = "llamacpp"

    def __init__(
        self,
        host: str,
        model: str,
        num_ctx: int,
        num_predict: int,
        temperature: float,
        keep_alive: str = "",
        think: bool = False,
        timeout: int = 600,
    ) -> None:
        self.base = host.rstrip("/")
        if not self.base.endswith("/v1"):
            self.base += "/v1"
        self.model = model
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self.temperature = temperature
        self.think = think
        self.timeout = timeout

    def capabilities(self) -> list[str]:
        # /v1/models is a reachability check. Tool calling is exercised by chat().
        self.models()
        return ["tools"]

    def models(self) -> list[str]:
        data = _get_json(self.base + "/models", self.timeout)
        return list(
            dict.fromkeys(
                str(item["id"])
                for item in (data.get("data") or [])
                if isinstance(item, dict) and item.get("id")
            )
        )

    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "temperature": self.temperature,
            "max_tokens": self.num_predict,
        }
        if not self.think:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        if tools:
            payload["tools"] = tools

        data = _post_json(self.base + "/chat/completions", payload, self.timeout)
        choices = data.get("choices") or []
        if not choices:
            raise OllamaError(f"empty choices from {self.base}: {str(data)[:300]}")
        message = choices[0].get("message") or {}

        calls = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") or {}
            if function.get("name"):
                calls.append(
                    {
                        "name": function["name"],
                        "arguments": _arguments(function.get("arguments")),
                        "id": raw.get("id"),
                    }
                )

        usage = data.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        timings = data.get("timings") or {}
        return {
            "content": message.get("content") or "",
            "thinking": message.get("reasoning_content") or "",
            "tool_calls": calls,
            "prompt_tokens": usage.get("prompt_tokens"),
            "cached_tokens": details.get("cached_tokens", 0),
            "eval_tokens": usage.get("completion_tokens"),
            "done_reason": choices[0].get("finish_reason"),
            "prompt_tps": timings.get("prompt_per_second"),
            "gen_tps": timings.get("predicted_per_second"),
        }


def extract_text_tool(content: str, valid_names: set[str]) -> tuple[str, dict[str, Any]] | None:
    """Fallback for models that print tool JSON instead of emitting tool_calls.

    Only accepts a JSON object containing `name` and `arguments` whose name is
    in the registry. Returns (name, arguments).
    """
    stripped = content.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-z]*\s*|\s*```$", "", stripped, flags=re.I).strip()

    candidates = [stripped]
    first = stripped.find("{")
    if first >= 0:
        candidates.append(stripped[first:])

    for candidate in candidates:
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        name = obj.get("name")
        arguments = obj.get("arguments")
        if name in valid_names and isinstance(arguments, dict):
            return str(name), arguments
    return None
