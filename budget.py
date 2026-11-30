"""Context budgeting for a very small window.

Ollama has no /api/tokenize endpoint, so we estimate from characters before a
request and calibrate the estimate from prompt_eval_count after each response.
The real numbers are logged. The estimate is only a guard against truncation.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class Budget:
    def __init__(
        self,
        num_ctx: int,
        num_predict: int,
        state_dir: Path,
        max_tool_chars: int,
        history_turns: int,
        log_file: Path,
    ) -> None:
        self.num_ctx = num_ctx
        self.input_cap = max(512, num_ctx - num_predict - 96)
        self.state_dir = state_dir
        self.max_tool_chars = max_tool_chars
        self.history_turns = history_turns
        self.log_file = log_file
        self.chars_per_token = 3.5
        self.last_blob_chars = 0
        self.last_estimate = 0
        self.last_actual: int | None = None
        self.serial = 0
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)

    def set_context(self, num_ctx: int, num_predict: int) -> None:
        self.num_ctx = num_ctx
        self.input_cap = max(512, num_ctx - num_predict - 96)

    def _blob(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> str:
        return json.dumps(messages, ensure_ascii=False) + json.dumps(tools, ensure_ascii=False)

    def estimate(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        """Conservative pre-request estimate, including template overhead."""
        blob = self._blob(messages, tools)
        self.last_blob_chars = len(blob)
        self.last_estimate = int(len(blob) / self.chars_per_token) + 48
        return self.last_estimate

    def observe(self, response: dict[str, Any]) -> None:
        """Calibrate against the server's real prompt token count."""
        actual = response.get("prompt_tokens")
        if not actual or not self.last_blob_chars:
            return
        self.last_actual = int(actual)
        ratio = self.last_blob_chars / max(int(actual), 1)
        self.chars_per_token = max(2.5, min(5.0, 0.7 * self.chars_per_token + 0.3 * ratio))

    def log_request(self, response: dict[str, Any], tool_names: list[str]) -> None:
        tps = response.get("gen_tps")
        tps_text = f"{tps:.1f}" if tps is not None else "-"
        line = (
            f"{time.strftime('%Y-%m-%dT%H:%M:%S')} "
            f"est={self.last_estimate} actual={self.last_actual} "
            f"cached={response.get('cached_tokens', 0)} "
            f"out={response.get('eval_tokens')} "
            f"tps={tps_text} "
            f"tools={','.join(tool_names) or '-'}\n"
        )
        with self.log_file.open("a", encoding="utf-8") as handle:
            handle.write(line)

    def _stash(self, text: str, label: str) -> str:
        self.serial += 1
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in label)[:32]
        name = f"{self.serial:04d}-{safe}.txt"
        path = self.state_dir / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def compact_result(self, text: str, label: str) -> str:
        """Keep a short head/tail in context. Put the full result on disk."""
        text = text or ""
        if len(text) <= self.max_tool_chars:
            return text
        path = self._stash(text, label)
        keep_head = max(40, self.max_tool_chars - 220)
        head = text[:keep_head]
        tail = text[-160:]
        return (
            f"{head}\n... [truncated. Full output: {path}] ...\n{tail}"
        )

    def fit(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Drop oldest messages and shrink tool results until under the cap."""
        messages = list(messages)
        if len(messages) <= 2:
            return messages

        note = "[Earlier turns trimmed. Full transcript: " + str(self.state_dir / "dropped.log") + "]"
        while len(messages) > 3 and self.estimate(messages, tools) > self.input_cap:
            index = next(
                (i for i, m in enumerate(messages[1:], start=1)
                 if not (m.get("role") == "system" and m.get("content") == note)),
                1,
            )
            dropped = messages.pop(index)
            try:
                with (self.state_dir / "dropped.log").open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(dropped, ensure_ascii=False) + "\n")
            except OSError:
                pass
            if not any(m.get("role") == "system" and m.get("content") == note for m in messages):
                messages.insert(1, {"role": "system", "content": note})

        # Last resort: replace old tool payloads with file pointers.
        for message in messages[1:]:
            if self.estimate(messages, tools) <= self.input_cap:
                break
            if message.get("role") == "tool" and len(str(message.get("content", ""))) > 300:
                message["content"] = (
                    "[old tool result removed. See " + str(self.state_dir) + "]"
                )
        return messages
