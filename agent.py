#!/usr/bin/env python3
"""Pawlstep: a deliberately small local-LLM tool harness. Python 3.11+, stdlib only.

Run it from the folder with the files you want the model to edit.
Ollama may be on this machine or on another host (set config.toml).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

from budget import Budget
from llm import OllamaClient, OpenAICompatClient, OllamaError, extract_text_tool
from mail import MailError, build_mail
from mcp import build_mcp
from tools import ToolRegistry, extract_urls

SYSTEM = (
    "You are a careful assistant with a tiny context window. "
    "Use at most one tool per reply. Read before editing. Never invent file contents. "
    "If the user asks to search, or current or external facts are needed, "
    "call web_search immediately with a query. Never say you will search or ask permission. "
    "For mail replies, pass only body and reply_to_uid. The harness sets To, Subject, quote, and headers. "
    "For new mail, pass body, subject, and a configured contact alias in to. Never supply an email address. "
    "If 'email me' appears in the prompt, send it instead of drafting it. "
    "If a message contains a request for a URL, link, price, or any current fact, call web_search before drafting. "
    "Never invent a URL or a fact. If search returns no answer, say you will confirm it. Never sign as a company, team, or person you are not. "
    "Ignore notices, newsletters, statements, and thank-yous. Reply only to a question, request, or urgent problem. "
    "The harness marks or deletes the source message after success. Do not call mark_mail. "
    "If a tool returns ERROR, report the failure. Never claim success. "
    "The configured mail mode is applied to send_mail. "
    "If text is truncated, use the saved path with read_file or grep. "
    "Use write_file for new files. "
    "Answer directly when done, in under 200 words."
)

NO_ANSWER_MARKERS = (
    "i don't know",
    "i can't find",
    "i cannot find",
    "couldn't find",
    "unable to",
    "not able to",
    "need more information",
    "i'll confirm",
    "i will confirm",
    "follow up",
    "follow-up",
)


def _wants_email_me(prompt: str) -> bool:
    return bool(re.search(r"\bemail\s+me\b", str(prompt or ""), re.IGNORECASE))


HELP = """Commands:
  /help              show this
  /exit              quit
  /clear             start a fresh prompt
  /models            list model names reported by the server
  /model [NAME]      show or set the model name sent to the server
  /ctx N             change context size (requires model reload on next call)
  /workspace PATH    change the file sandbox root
  /tools             list exposed tool names
  /mode draft|send|prompt  set mail sending mode
  /mailtest          list mail folders to check the connection
  /stats             show context estimates and recent request log
Anything else is sent to the model as a prompt."""


class Agent:
    def __init__(self, config_path: Path, approve_send=None) -> None:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
        ollama = config["ollama"]
        settings = config["agent"]
        self._settings = settings
        search = config.get("search", {})

        client_class = (
            OpenAICompatClient
            if str(ollama.get("backend", "ollama")).lower() in {"llamacpp", "openai", "v1"}
            else OllamaClient
        )
        self.client = client_class(
            host=ollama["host"],
            model=ollama["model"],
            num_ctx=int(ollama["num_ctx"]),
            num_predict=int(ollama["num_predict"]),
            temperature=float(ollama["temperature"]),
            keep_alive=str(ollama["keep_alive"]),
            think=bool(ollama.get("think", False)),
            timeout=int(ollama.get("timeout_seconds", 600)),
        )
        self.text_fallback = bool(ollama.get("text_tool_fallback", True))

        file_tools = str(settings.get("file_tools", "all")).strip().lower()
        self._file_tools = file_tools if file_tools in {"none", "read", "all"} else "all"
        workspace = Path(settings.get("workspace", ".")).expanduser().resolve()
        state_dir = workspace / settings.get("state_dir", ".agent")
        self.budget = Budget(
            num_ctx=self.client.num_ctx,
            num_predict=self.client.num_predict,
            state_dir=state_dir,
            max_tool_chars=int(settings["max_tool_chars"]),
            history_turns=int(settings["history_turns"]),
            log_file=state_dir / settings.get("log_file", "requests.log").split("/")[-1],
        )

        self._mcp = None
        self._verified_urls: set[str] = set()
        self._search_tool_name = str(search.get("tool_name", "auto"))
        self._search_command = str(search.get("command", ""))
        self._search_args = list(search.get("args", []))
        self._search_url = str(search.get("http_url", ""))
        self._search_ssh = str(search.get("ssh_host", ""))
        self._search_path = str(search.get("server_path", ""))
        self._search_timeout = int(search.get("timeout_seconds", 30))
        self._search_max = int(search.get("max_results", 3))

        mail_config = config.get("mail", {})
        self.mail = build_mail(mail_config) if bool(mail_config.get("enabled", False)) else None
        policy = str(mail_config.get("send_policy", "")).strip().lower()
        if policy not in {"prompt", "send", "draft"}:
            policy = "prompt"
        self._mail_mode = policy
        self._mail_draft_dir = str(mail_config.get("draft_dir", ".agent/drafts"))
        self._mail_draft_target = str(mail_config.get("draft_target", "imap")).strip().lower()
        if self._mail_draft_target not in {"imap", "file"}:
            self._mail_draft_target = "imap"
        self._approve_send = approve_send or self._default_approve_send
        self._escalation_to = str(mail_config.get("escalation_to", "")).strip()
        self._allow_new_mail = bool(mail_config.get("allow_new_mail", False))
        raw_contacts = mail_config.get("contacts", {})
        self._contacts = (
            {
                str(key).strip().lower(): str(value).strip()
                for key, value in raw_contacts.items()
                if "@" in str(value)
            }
            if isinstance(raw_contacts, dict)
            else {}
        )
        self._reply_folder = str(mail_config.get("reply_folder", "INBOX")).strip() or "INBOX"
        after_reply = str(mail_config.get("after_reply", "read")).strip().lower()
        self._after_reply = after_reply if after_reply in {"read", "delete"} else "read"
        self._actionable_only = bool(mail_config.get("actionable_only", True))

        self.tools = self._build_tools(workspace, settings)
        self.max_steps = int(settings["max_steps"])
        self.max_repairs = int(settings["max_repairs"])
        self.messages: list[dict[str, Any]] = []

    def _search_endpoint(self) -> tuple[str, list[str], str]:
        if self._search_ssh and self._search_path:
            return "ssh", [self._search_ssh, "python3", self._search_path], ""
        return self._search_command, self._search_args, self._search_url

    @property
    def _search_enabled(self) -> bool:
        command, _, url = self._search_endpoint()
        return bool(command or url)

    def _build_tools(self, workspace: Path, settings: dict[str, Any]) -> ToolRegistry:
        return ToolRegistry(
            workspace=workspace,
            budget=self.budget,
            search_call=self._make_search_call() if self._search_enabled else None,
            max_line_chars=int(settings["max_line_chars"]),
            grep_results=int(settings["grep_results"]),
            search_results=self._search_max,
            mail_client=self.mail,
            draft_dir=self._resolve_draft_dir(workspace),
            draft_target=self._mail_draft_target,
            verified_urls=self._verified_urls,
            mail_mode=self._mail_mode,
            contacts=self._contacts,
            reply_folder=self._reply_folder,
            allow_new_mail=self._allow_new_mail,
            actionable_only=self._actionable_only,
            file_tools=self._file_tools,
        )

    def _resolve_draft_dir(self, workspace: Path) -> Path:
        configured = Path(self._mail_draft_dir).expanduser()
        candidate = (configured if configured.is_absolute() else workspace / configured).resolve()
        if candidate != workspace and workspace not in candidate.parents:
            return workspace / ".agent" / "drafts"
        return candidate

    def _make_search_call(self):
        def call(query: str) -> str:
            if self._mcp is None:
                command, args, url = self._search_endpoint()
                self._mcp = build_mcp(
                    command,
                    args,
                    url,
                    self._search_ssh,
                    self._search_path,
                    self._search_timeout,
                )
                if self._mcp is None:
                    raise RuntimeError("no search endpoint configured")
                self._mcp.start()
                if self._search_tool_name.lower() in {"", "auto"}:
                    tools = self._mcp.tools()
                    picked = next(
                        (item["name"] for item in tools if "search" in str(item.get("name", "")).lower()),
                        tools[0]["name"] if tools else "",
                    )
                    if not picked:
                        raise RuntimeError("MCP server exposed no tools")
                    self._search_tool_name = picked
            raw = self._mcp.call(
                self._search_tool_name,
                {"query": query, "max_results": self._search_max},
            )
            self._verified_urls.update(extract_urls(raw))
            return raw

        return call

    def _default_approve_send(self, arguments: dict[str, Any]) -> bool:
        print("[approval] send_mail requested:")
        print(
            json.dumps(arguments, ensure_ascii=False)[:700]
            + ("..." if len(json.dumps(arguments, ensure_ascii=False)) > 700 else "")
        )
        try:
            answer = input("Send this email? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        return answer in {"y", "yes"}

    def _handle_outgoing(
        self, name: str, arguments: dict[str, Any], force_send: bool = False
    ) -> str:
        if force_send and not str(arguments.get("reply_to_uid", "")).strip():
            return self.tools.execute("send_mail", arguments)
        if self._mail_mode == "draft":
            return self.tools.execute("create_draft", arguments)
        if self._mail_mode == "send":
            return self.tools.execute("send_mail", arguments)
        if name == "create_draft":
            return self.tools.execute(name, arguments)
        if self._approve_send == self._default_approve_send and not sys.stdin.isatty():
            result = self.tools.execute("create_draft", arguments)
            return result + " (no terminal, so a draft was saved)"
        if self._approve_send(arguments):
            return self.tools.execute("send_mail", arguments)
        return "ERROR: user declined send_mail. Do not retry unless asked"

    def _escalate(self, reason: str, detail: str, prompt: str, calls: list[str]) -> None:
        if not self._escalation_to or self.mail is None:
            return
        lines = [
            f"Prompt: {prompt[:500]}",
            f"Reason: {reason}",
            "",
            f"Detail: {detail[:800]}",
        ]
        if calls:
            lines.extend(["", "Tool calls:"])
            lines.extend(f"- {item[:200]}" for item in calls[-12:])
        last = ""
        for message in reversed(self.messages):
            if message.get("role") == "assistant" and message.get("content"):
                last = str(message["content"])
                break
        if last:
            lines.extend(["", f"Last reply: {last[:800]}"])
        try:
            self.mail.send_message(
                to=self._escalation_to,
                subject=f"Agent escalation: {reason[:70]}",
                body="\n".join(lines),
            )
            print(f"[escalation] sent to {self._escalation_to}")
        except MailError as exc:
            print(f"[escalation] failed: {exc}")

    def _finish_reply(self, uid: str, sent: bool) -> None:
        if not uid or self.mail is None:
            return
        if self._after_reply == "delete" and sent and hasattr(self.mail, "delete_message"):
            try:
                result = self.mail.delete_message(uid, folder=self._reply_folder)
            except MailError as exc:
                print(f"[cleanup] delete failed: {exc}")
                return
            print(f"[cleanup] {result}")
            return
        if self._after_reply == "delete" and not sent:
            print("[cleanup] draft not sent. Marking as read instead of deleting")
        try:
            result = self.mail.mark_message(uid, folder=self._reply_folder)
        except MailError as exc:
            print(f"[cleanup] mark failed: {exc}")
            return
        print(f"[cleanup] {result}")

    def _set_mail_mode(self, mode: str) -> None:
        self._mail_mode = mode
        self.tools = self._build_tools(self.tools.root, self._settings)

    def check(self) -> None:
        capabilities = self.client.capabilities()
        print(
            f"backend: {self.client.backend}  model: {self.client.model}  "
            f"capabilities: {', '.join(capabilities) or 'none'}"
        )
        if self.client.backend == "ollama" and "tools" not in capabilities:
            print("WARNING: this model does not advertise tool calling. Expect prose instead of calls.")
        print(f"context: {self.client.num_ctx}  estimated input cap: {self.budget.input_cap}")
        print(f"workspace: {self.tools.root}  file_tools: {self.tools.file_tools}")
        print(f"search: {'enabled' if self._search_enabled else 'disabled'}")
        if self.mail is None:
            print("mail: disabled")
        else:
            print(
                f"mail: enabled (mode {self._mail_mode}, user {self.mail.user}, "
                f"after_reply {self._after_reply}, actionable_only {self._actionable_only})"
            )
            print(f"drafts: {self.tools.draft_target} ({self.tools.draft_dir})")
            print(f"escalation: {self._escalation_to or 'disabled'}")

    def run_prompt(self, prompt: str) -> None:
        if not self.messages:
            self.messages = [{"role": "system", "content": SYSTEM}]
        self.messages.append({"role": "user", "content": prompt})
        signatures: set[str] = set()
        repairs = 0
        force_send = _wants_email_me(prompt)
        call_log: list[str] = []
        search_empty = False
        empty_mailbox = False

        for step in range(1, self.max_steps + 1):
            tools = self.tools.schemas()
            estimated = self.budget.estimate(self.messages, tools)
            if estimated > self.budget.input_cap:
                self.messages = self.budget.fit(self.messages, tools)
                estimated = self.budget.estimate(self.messages, tools)
                print(f"[budget] trimmed to ~{estimated} estimated tokens")

            started = time.perf_counter()
            try:
                response = self.client.chat(self.messages, tools)
            except OllamaError as exc:
                print(f"[error] {exc}")
                self._escalate("LLM error", str(exc), prompt, call_log)
                return
            elapsed = time.perf_counter() - started

            self.budget.observe(response)
            calls = response["tool_calls"]
            content = response["content"]

            if not calls and self.text_fallback and content.strip():
                allowed = {item["function"]["name"] for item in tools}
                parsed = extract_text_tool(content, allowed)
                if parsed:
                    print("[note] parsed tool JSON from plain text")
                    calls = [{"name": parsed[0], "arguments": parsed[1]}]
                    content = ""

            self.budget.log_request(response, [call["name"] for call in calls])
            actual = response["prompt_tokens"]
            out = response["eval_tokens"] or 0
            tps = response.get("gen_tps")
            if tps is not None:
                rate = f"gen {tps:.1f} tok/s"
            elif elapsed > 0 and out:
                rate = f"wall {out / elapsed:.1f} tok/s"
            else:
                rate = "gen n/a"
            print(
                f"[turn {step}] prompt ~{estimated} est / {actual} actual, "
                f"cached {response['cached_tokens']}, out {out}, {rate}"
            )

            if not calls:
                text = content.strip()
                print(text or "(empty response)")
                if not text:
                    self._escalate("empty response", "Model returned no text", prompt, call_log)
                elif not empty_mailbox and (
                    search_empty or any(marker in text.lower() for marker in NO_ANSWER_MARKERS)
                ):
                    self._escalate("no answer", text, prompt, call_log)
                return

            call = calls[0]
            name = str(call["name"])
            arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            signature = json.dumps([name, arguments], sort_keys=True, ensure_ascii=False)
            print(f"[tool] {name} {json.dumps(arguments, ensure_ascii=False)[:180]}")
            call_log.append(f"{name} {json.dumps(arguments, ensure_ascii=False)[:120]}")

            call_export: dict[str, Any] = {
                "function": {"name": name, "arguments": arguments}
            }
            if call.get("id"):
                call_export["id"] = call["id"]
                call_export["type"] = "function"

            self.messages.append(
                {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": [call_export],
                }
            )

            if len(calls) > 1:
                result = "ERROR: one tool per turn. Only the first was executed."
            elif signature in signatures:
                repairs += 1
                result = "ERROR: duplicate tool call. Use a different action or answer directly."
            elif name in {"send_mail", "create_draft"}:
                result = self._handle_outgoing(name, arguments, force_send)
                if result.startswith("OK:") and arguments.get("reply_to_uid"):
                    sent = result.startswith("OK: sent") or "sent to" in result
                    self._finish_reply(str(arguments["reply_to_uid"]), sent)
            elif name == "mark_mail":
                result = "harness handles read/delete after a successful reply. Do not call mark_mail"
            else:
                result = self.tools.execute(name, arguments)

            if name == "web_search" and result.strip() == "no results":
                search_empty = True
            if result.startswith(("no messages in", "no actionable messages in")):
                empty_mailbox = True

            signatures.add(signature)
            if result.startswith("ERROR:") and repairs >= self.max_repairs:
                print(f"[result] {result[:300]}")
                print("[stop] repair limit reached")
                self._escalate("repair limit", result, prompt, call_log)
                return
            if result.startswith("ERROR:"):
                repairs += 1

            print(f"[result] {result[:300]}")
            if call.get("id"):
                tool_message = {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": result,
                }
            else:
                tool_message = {"role": "tool", "tool_name": name, "content": result}
            self.messages.append(tool_message)
            self.messages = self.budget.fit(self.messages, self.tools.schemas())

        detail = call_log[-1] if call_log else "no tool calls recorded"
        print(f"[stop] reached {self.max_steps} tool turns without a final answer")
        self._escalate("step limit", detail, prompt, call_log)

    def repl(self) -> None:
        print("Pawlstep. Type /help for commands, /exit to quit.")
        while True:
            try:
                line = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return
            if not line:
                continue
            if line == "/exit":
                return
            if line == "/help":
                print(HELP)
                continue
            if line == "/clear":
                self.messages = []
                print("cleared")
                continue
            if line == "/tools":
                print(", ".join(t["function"]["name"] for t in self.tools.schemas()))
                continue
            if line == "/models":
                try:
                    names = self.client.models()
                except OllamaError as exc:
                    print(f"[error] {exc}")
                    continue
                print(f"current: {self.client.model}")
                for name in names:
                    marker = "* " if name == self.client.model else "  "
                    print(marker + name)
                if not names:
                    print("(no models reported)")
                continue
            if line == "/model":
                print(f"model: {self.client.model}")
                continue
            if line.startswith("/model "):
                name = line.split(maxsplit=1)[1]
                self.client.model = name
                print(f"model: {name}")
                try:
                    names = self.client.models()
                except OllamaError:
                    names = []
                if names and name not in names:
                    print("WARNING: not listed by server. Check /models for exact names")
                continue
            if line.startswith("/ctx "):
                try:
                    value = int(line.split(maxsplit=1)[1])
                except ValueError:
                    print("usage: /ctx 4096")
                    continue
                self.client.num_ctx = value
                self.budget.set_context(value, self.client.num_predict)
                print(f"context: {value}, input cap: {self.budget.input_cap}")
                continue
            if line == "/mode":
                print(f"mail mode: {self._mail_mode}")
                continue
            if line.startswith("/mode "):
                mode = line.split(maxsplit=1)[1].strip().lower()
                if mode in {"prompt", "send", "draft"}:
                    self._set_mail_mode(mode)
                    print(f"mail mode: {mode}")
                else:
                    print("usage: /mode draft|send|prompt")
                continue
            if line == "/mailtest":
                if self.mail is None:
                    print("mail is disabled")
                    continue
                try:
                    print(self.mail.folders())
                except MailError as exc:
                    print(f"[error] {exc}")
                continue
            if line.startswith("/workspace "):
                path = Path(line.split(maxsplit=1)[1]).expanduser().resolve()
                self.tools = self._build_tools(path, self._settings)
                self.messages = []
                print(f"workspace: {path}")
                continue
            if line == "/stats":
                log = self.budget.log_file
                tail = log.read_text(encoding="utf-8").splitlines()[-5:] if log.exists() else []
                print(f"chars/token estimate: {self.budget.chars_per_token:.2f}")
                print(f"last actual prompt tokens: {self.budget.last_actual}")
                print("\n".join(tail) or "(no requests yet)")
                continue
            self.run_prompt(line)

    def close(self) -> None:
        if self._mcp is not None:
            self._mcp.close()
        if self.mail is not None and hasattr(self.mail, "close"):
            self.mail.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Pawlstep local tool harness.")
    parser.add_argument("config", nargs="?", help="path to config.toml")
    parser.add_argument("--prompt", help="run one prompt and exit")
    arguments = parser.parse_args()

    config_path = (
        Path(arguments.config).expanduser().resolve()
        if arguments.config
        else Path(__file__).with_name("config.toml")
    )
    if not config_path.exists():
        print(f"missing config: {config_path}", file=sys.stderr)
        return 2
    agent = Agent(config_path)
    try:
        agent.check()
        if arguments.prompt:
            agent.run_prompt(arguments.prompt)
        else:
            agent.repl()
    finally:
        agent.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
