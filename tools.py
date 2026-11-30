"""Four small tools with strict arguments and a path sandbox."""

from __future__ import annotations

import os
import re
import time
from email.message import EmailMessage
from email.policy import default as email_policy
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Callable

from budget import Budget
from mail import MailError

SKIP_DIRS = {".git", ".agent", "node_modules", "__pycache__", ".venv", "venv"}
MAX_FILE_BYTES = 2_000_000
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE)
PLACEHOLDER_RE = re.compile(
    r"(?:\[\s*(?:your|insert|name|company|email|phone|address|link|url|date|title|text|recipient|sender)\b[^\]\n]{0,60}\]"
    r"|\{\{\s*(?:your|insert|name)[^}\n]{0,60}\}\}"
    r"|<\s*(?:your|insert|name)\b[^<>\n]{0,60}>"
    r"|\b(?:TODO|TBD)\b)",
    re.IGNORECASE,
)


class ToolError(ValueError):
    pass


def extract_urls(text: str) -> set[str]:
    found: set[str] = set()
    for match in URL_RE.findall(text or ""):
        cleaned = match.rstrip(".,\u003b:!?)]}>\"'").rstrip("/")
        if cleaned:
            found.add(cleaned.lower())
    return found


def _require_str(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{key} must be a non-empty string")
    return value


def _optional_int(args: dict[str, Any], key: str, default: int | None = None) -> int | None:
    value = args.get(key, default)
    if value is not None and type(value) is not int:
        raise ToolError(f"{key} must be an integer")
    return value


def _reply_subject(original: str) -> str:
    subject = re.sub(r"\s+", " ", str(original or "")).strip()
    if not subject:
        return "Re:"
    if subject.lower().startswith("re:"):
        return subject
    return f"Re: {subject}"


def apply_unified_diff(original: str, diff: str) -> str:
    """Apply a small unified diff (context, -, +, @@ hunks) without external deps."""
    lines = original.splitlines(keepends=True)
    diff_lines = diff.splitlines()
    output: list[str] = []
    position = 0
    index = 0

    while index < len(diff_lines):
        line = diff_lines[index]
        if not line.startswith("@@"):
            index += 1
            continue
        match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if not match:
            raise ToolError("malformed hunk header")
        start = int(match.group(1)) - 1
        if start < position or start > len(lines):
            raise ToolError("hunk out of range or out of order")
        output.extend(lines[position:start])
        position = start
        index += 1

        while index < len(diff_lines) and not diff_lines[index].startswith("@@"):
            hunk_line = diff_lines[index]
            if hunk_line.startswith("\\"):
                index += 1
                continue
            if hunk_line.startswith("+"):
                output.append(hunk_line[1:] + "\n")
            elif hunk_line.startswith("-"):
                if position >= len(lines) or lines[position].rstrip("\r\n") != hunk_line[1:]:
                    raise ToolError(f"expected {hunk_line[1:]!r} at line {position + 1}")
                position += 1
            elif hunk_line.startswith(" ") or hunk_line == "":
                expected = hunk_line[1:] if hunk_line else ""
                if position >= len(lines) or lines[position].rstrip("\r\n") != expected:
                    raise ToolError(f"expected {expected!r} at line {position + 1}")
                output.append(lines[position])
                position += 1
            else:
                raise ToolError("malformed diff line")
            index += 1

    output.extend(lines[position:])
    return "".join(output)


class ToolRegistry:
    def __init__(
        self,
        workspace: Path,
        budget: Budget,
        search_call: Callable[[str], str] | None,
        max_line_chars: int,
        grep_results: int,
        search_results: int,
        mail_client: Any | None = None,
        draft_dir: Path | None = None,
        draft_target: str = "imap",
        verified_urls: set[str] | None = None,
        mail_mode: str = "prompt",
        contacts: dict[str, str] | None = None,
        reply_folder: str = "INBOX",
        allow_new_mail: bool = False,
        actionable_only: bool = True,
        file_tools: str = "all",
    ) -> None:
        self.root = workspace.resolve()
        if not self.root.is_dir():
            raise ToolError(f"workspace is not a directory: {self.root}")
        self.budget = budget
        self.search_call = search_call
        self.max_line_chars = max_line_chars
        self.grep_results = grep_results
        self.search_results = search_results
        self.mail = mail_client
        self.draft_dir = draft_dir or (self.root / ".agent" / "drafts")
        self.draft_target = draft_target
        self.verified_urls = verified_urls
        self.mail_mode = mail_mode
        self.contacts = {
            str(key).strip().lower(): str(value).strip()
            for key, value in (contacts or {}).items()
            if "@" in str(value)
        }
        self.reply_folder = reply_folder or "INBOX"
        self.allow_new_mail = allow_new_mail
        self.actionable_only = actionable_only
        self.file_tools = file_tools if file_tools in {"none", "read", "all"} else "all"

    @property
    def has_search(self) -> bool:
        return self.search_call is not None

    @property
    def has_mail(self) -> bool:
        return self.mail is not None

    def schemas(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read numbered lines of a file. Path is relative to the workspace.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "start": {"type": "integer", "description": "First line, 1-based"},
                            "end": {"type": "integer", "description": "Last line, inclusive"},
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "grep",
                    "description": "Search file contents for a regex. Returns path:line:text.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string"},
                            "path": {"type": "string", "description": "File or directory, default workspace"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["pattern"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "edit_file",
                    "description": "Replace exact text (old must occur once), or supply a unified diff.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "old": {"type": "string", "description": "Exact text to replace"},
                            "new": {"type": "string", "description": "Replacement text"},
                            "diff": {"type": "string", "description": "Unified diff instead of old/new"},
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Create a file. Set overwrite to true to replace an existing file.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                            "overwrite": {"type": "boolean", "description": "Allow replacing an existing file"},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
        ]
        if self.has_search:
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "web_search",
                        "description": "Search the web via SearXNG. Returns a few short results.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string"},
                            },
                            "required": ["query"],
                        },
                    },
                }
            )
        if self.has_mail:
            outgoing_properties: dict[str, Any] = {
                "body": {"type": "string", "description": "Your answer text only"},
                "reply_to_uid": {"type": "string", "description": "UID of the message you are answering"},
            }
            if self.allow_new_mail:
                outgoing_properties.update(
                    {
                        "to": {"type": "string", "description": "Configured contact alias, for new mail only"},
                        "subject": {"type": "string", "description": "Subject, for new mail only"},
                    }
                )
            mail_tools = [
                {
                    "type": "function",
                    "function": {
                        "name": "mail_folders",
                            "description": "List available mailbox folders.",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "list_mail",
                            "description": "List recent messages in a mailbox folder.",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "folder": {"type": "string"},
                                    "limit": {"type": "integer", "description": "1-20"},
                                    "unread_only": {"type": "boolean"},
                                },
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "read_mail",
                            "description": "Read one message by UID without marking it seen.",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "uid": {"type": "string"},
                                    "folder": {"type": "string"},
                                },
                                "required": ["uid"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "create_draft",
                            "description": "Save a draft in IMAP Drafts. Pass body and reply_to_uid only. The harness sets recipient, subject, quote, and headers.",
                            "parameters": {
                                "type": "object",
                                "properties": outgoing_properties,
                                "required": ["body"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "send_mail",
                            "description": "Send an email. Pass body and reply_to_uid only. The harness sets recipient, subject, quote, and headers.",
                            "parameters": {
                                "type": "object",
                                "properties": outgoing_properties,
                                "required": ["body"],
                            },
                        },
                    },
            ]
            outgoing = {
                "draft": {"create_draft"},
                "send": {"send_mail"},
            }.get(self.mail_mode, {"create_draft", "send_mail"})
            tools.extend(
                item
                for item in mail_tools
                if item["function"]["name"] not in {"create_draft", "send_mail"}
                or item["function"]["name"] in outgoing
            )
        allowed_files = {
            "none": set(),
            "read": {"read_file", "grep"},
            "all": {"read_file", "grep", "edit_file", "write_file"},
        }[self.file_tools]
        file_names = {"read_file", "grep", "edit_file", "write_file"}
        return [
            item
            for item in tools
            if item["function"]["name"] not in file_names
            or item["function"]["name"] in allowed_files
        ]

    def validate(self, name: str, args: dict[str, Any]) -> str | None:
        names = {
            "read_file": None,
            "grep": None,
            "edit_file": None,
            "write_file": None,
        }
        names = {
            name
            for name in names
            if name
            in {
                "none": set(),
                "read": {"read_file", "grep"},
                "all": {"read_file", "grep", "edit_file", "write_file"},
            }[self.file_tools]
        }
        names.add("web_search")
        if self.has_mail:
            names |= {
                "mail_folders",
                "list_mail",
                "read_mail",
                "create_draft",
                "send_mail",
            }
        if name not in names:
            return f"unknown tool: {name}"
        if not isinstance(args, dict):
            return "arguments must be an object"
        try:
            if name == "read_file":
                _require_str(args, "path")
                for key in ("start", "end"):
                    value = _optional_int(args, key)
                    if value is not None and value < 1:
                        return f"{key} must be >= 1"
            elif name == "grep":
                _require_str(args, "pattern")
                if "path" in args:
                    _require_str(args, "path")
                limit = _optional_int(args, "limit")
                if limit is not None and not 1 <= limit <= 100:
                    return "limit must be between 1 and 100"
            elif name == "edit_file":
                _require_str(args, "path")
                if "diff" not in args:
                    old = _require_str(args, "old")
                    if not isinstance(args.get("new", ""), str):
                        return "new must be a string"
                    if not old:
                        return "old must not be empty"
            elif name == "write_file":
                _require_str(args, "path")
                if not isinstance(args.get("content"), str):
                    return "content must be a string"
                if "overwrite" in args and not isinstance(args["overwrite"], bool):
                    return "overwrite must be a boolean"
            elif name == "web_search":
                if not self.has_search:
                    return "web_search is disabled"
                _require_str(args, "query")
            elif name == "list_mail":
                if not self.has_mail:
                    return "mail is disabled"
                if "folder" in args:
                    _require_str(args, "folder")
                limit = _optional_int(args, "limit", 10)
                if limit is not None and not 1 <= limit <= 20:
                    return "limit must be between 1 and 20"
                if "unread_only" in args and type(args["unread_only"]) is not bool:
                    return "unread_only must be a boolean"
            elif name == "read_mail":
                if not self.has_mail:
                    return "mail is disabled"
                _require_str(args, "uid")
                if "folder" in args:
                    _require_str(args, "folder")
            elif name == "mark_mail":
                if not self.has_mail:
                    return "mail is disabled"
                uid = _require_str(args, "uid")
                if not uid.isdigit():
                    return "uid must be digits"
                if "folder" in args:
                    _require_str(args, "folder")
            elif name in {"create_draft", "send_mail"}:
                if not self.has_mail:
                    return "mail is disabled"
                body = _require_str(args, "body")
                if len(body) > 8000:
                    return "body must be at most 8000 characters"
                reply_to_uid = str(args.get("reply_to_uid", "")).strip()
                if not reply_to_uid:
                    if not self.allow_new_mail:
                        return "new mail is disabled. Use reply_to_uid"
                    _require_str(args, "to")
                    _require_str(args, "subject")
                for key in ("to", "cc", "subject", "in_reply_to", "reply_to_uid", "reply_folder"):
                    value = args.get(key, "")
                    if not isinstance(value, str):
                        return f"{key} must be a string"
                    if "\n" in value or "\r" in value:
                        return f"{key} must not contain line breaks"
                if reply_to_uid and not reply_to_uid.isdigit():
                    return "reply_to_uid must be digits"
            elif name == "mail_folders" and not self.has_mail:
                return "mail is disabled"
        except ToolError as exc:
            return str(exc)
        return None

    def _resolve(self, path: str) -> Path:
        candidate = (self.root / path).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise ToolError(f"path escapes workspace: {path}")
        if candidate != self.root:
            parents = candidate.relative_to(self.root).parts[:-1]
            if any(part in SKIP_DIRS or part.startswith(".") for part in parents):
                raise ToolError(f"path is in a skipped directory: {path}")
        return candidate

    def execute(self, name: str, args: dict[str, Any]) -> str:
        error = self.validate(name, args)
        if error:
            return f"ERROR: {error}"
        try:
            if name == "read_file":
                return self._read(args)
            if name == "grep":
                return self._grep(args)
            if name == "edit_file":
                return self._edit(args)
            if name == "write_file":
                return self._write_file(args)
            if name == "web_search":
                assert self.search_call is not None
                return self._search(args)
            if name == "mail_folders":
                return self._mail_folders()
            if name == "list_mail":
                return self._list_mail(args)
            if name == "read_mail":
                return self._read_mail(args)
            if name == "mark_mail":
                return self._mark_mail(args)
            if name == "create_draft":
                return self._create_draft(args)
            if name == "send_mail":
                return self._send_mail(args)
        except (ToolError, MailError, OSError, re.error) as exc:
            return f"ERROR: {exc}"
        return f"ERROR: unknown tool {name}"

    def _read(self, args: dict[str, Any]) -> str:
        path = self._resolve(_require_str(args, "path"))
        if not path.is_file():
            return f"ERROR: no such file: {args['path']}"
        if path.stat().st_size > MAX_FILE_BYTES:
            return "ERROR: file too large. Use grep to locate a section first"
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        start = int(args.get("start", 1))
        end = int(args.get("end", len(lines)))
        start = max(1, start)
        end = min(len(lines), end)
        if start > end:
            return "ERROR: start is after end"
        chosen = lines[start - 1 : end]
        width = len(str(end))
        rendered = "\n".join(
            f"{number:>{width}} | {line[: self.max_line_chars]}"
            for number, line in enumerate(chosen, start=start)
        )
        result = rendered or "(file is empty)"
        header = f"{args['path']} lines {start}-{end} of {len(lines)}\n"
        return self.budget.compact_result(header + result, "read")

    def _grep(self, args: dict[str, Any]) -> str:
        pattern = re.compile(_require_str(args, "pattern"))
        target = self._resolve(args.get("path", "."))
        if not target.exists():
            return f"ERROR: no such path: {target}"
        limit = min(int(args.get("limit", self.grep_results)), 100)
        matches: list[str] = []
        scanned = 0
        if target.is_file():
            paths = [target]
        else:
            paths = []
            for base, dirs, files in os.walk(target):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
                for filename in files:
                    if filename.startswith("."):
                        continue
                    paths.append(Path(base) / filename)
        for path in paths:
            if len(matches) >= limit:
                break
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "\x00" in text:
                continue
            scanned += 1
            for number, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    relative = path.resolve().relative_to(self.root)
                    matches.append(f"{relative}:{number}: {line[: self.max_line_chars]}")
                    if len(matches) >= limit:
                        break
        if not matches:
            return f"no matches for {args['pattern']!r} in {scanned} files"
        return f"matches ({len(matches)} in {scanned} files):\n" + "\n".join(matches)

    def _edit(self, args: dict[str, Any]) -> str:
        path = self._resolve(_require_str(args, "path"))
        if not path.is_file():
            return f"ERROR: no such file: {args['path']}"
        original = path.read_text(encoding="utf-8", errors="replace")
        if "diff" in args:
            updated = apply_unified_diff(original, _require_str(args, "diff"))
        else:
            old = _require_str(args, "old")
            new = args.get("new", "")
            count = original.count(old)
            if count != 1:
                return f"ERROR: old text occurs {count} times. It must be exactly 1"
            updated = original.replace(old, new, 1)
        if updated == original:
            return "ERROR: edit produced no change"
        backups = self.budget.state_dir / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        backup = backups / f"{path.name}.{int(os.times().elapsed)}.bak"
        backup.write_text(original, encoding="utf-8")
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(updated, encoding="utf-8")
        os.replace(temporary, path)
        return f"OK: updated {args['path']} (backup: {backup})"

    def _write_file(self, args: dict[str, Any]) -> str:
        path = self._resolve(_require_str(args, "path"))
        content = args["content"]
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            return "ERROR: content too large. Use a smaller file"
        overwrite = bool(args.get("overwrite", False))
        backup: Path | None = None
        if path.exists():
            if not path.is_file():
                return f"ERROR: path exists and is not a file: {args['path']}"
            if not overwrite:
                return f"ERROR: file already exists: {args['path']}. Use edit_file or set overwrite to true"
            backups = self.budget.state_dir / "backups"
            backups.mkdir(parents=True, exist_ok=True)
            backup = backups / f"{path.name}.{int(os.times().elapsed)}.bak"
            backup.write_text(path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(content, encoding="utf-8")
        os.replace(temporary, path)
        if backup is not None:
            return f"OK: updated {args['path']} (backup: {backup})"
        return f"OK: created {args['path']}"

    def _search(self, args: dict[str, Any]) -> str:
        assert self.search_call is not None
        raw = self.search_call(_require_str(args, "query"))
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        chosen = lines[: self.search_results]
        result = "\n".join(line[:200] for line in chosen) or "no results"
        return self.budget.compact_result(result, "search")

    def _mail_folders(self) -> str:
        assert self.mail is not None
        return self.budget.compact_result(self.mail.folders(), "mail")

    def _list_mail(self, args: dict[str, Any]) -> str:
        assert self.mail is not None
        result = self.mail.list_messages(
            folder=str(args.get("folder", "INBOX")),
            limit=min(int(args.get("limit", 10)), 20),
            unread_only=bool(args.get("unread_only", False)),
            actionable_only=self.actionable_only,
        )
        return self.budget.compact_result(result, "mail")

    def _read_mail(self, args: dict[str, Any]) -> str:
        assert self.mail is not None
        result = self.mail.read_message(
            uid=_require_str(args, "uid"),
            folder=str(args.get("folder", "INBOX")),
        )
        return self.budget.compact_result(result, "mail")

    def _mark_mail(self, args: dict[str, Any]) -> str:
        assert self.mail is not None
        return self.mail.mark_message(
            uid=_require_str(args, "uid"),
            folder=self.reply_folder,
        )

    def _mail_payload(
        self, args: dict[str, Any], disclaimer: str
    ) -> tuple[str, str, str, str, str, str]:
        assert self.mail is not None
        body = _require_str(args, "body")
        if self.verified_urls is not None:
            unknown = sorted(extract_urls(body) - set(self.verified_urls))
            if unknown:
                raise ToolError(
                    "unverified URL in message text: "
                    + ", ".join(unknown[:3])
                    + ". Call web_search first, or omit the URL."
                )
        placeholder = PLACEHOLDER_RE.search(body)
        if placeholder:
            raise ToolError(
                f"placeholder in message text: {placeholder.group(0)!r}. Replace it before sending."
            )

        cc = ""
        in_reply_to = ""
        references = ""
        reply_to_uid = str(args.get("reply_to_uid", "")).strip()
        if reply_to_uid:
            context = self.mail.reply_context(reply_to_uid, folder=self.reply_folder)
            if str(context.get("actionable", "true")).lower() in {"false", "0", "no"}:
                raise ToolError("message is not actionable. Do not reply")
            to = parseaddr(str(context.get("to_address") or context.get("from", "")))[1]
            if "@" not in to:
                raise ToolError("original message has no usable reply address")
            subject = _reply_subject(str(context.get("subject", "")))
            message_id = str(context.get("message_id", ""))
            if message_id:
                in_reply_to = message_id
                refs = [item for item in (context.get("references", ""), message_id) if item]
                references = " ".join(dict.fromkeys(refs))
            quote = str(context.get("quote", ""))
            if quote:
                who = context.get("from") or "the original sender"
                when = context.get("date") or "an earlier date"
                body = f"{body.rstrip()}\n\nOn {when}, {who} wrote:\n{quote}"
        else:
            if not self.allow_new_mail:
                raise ToolError("new mail is disabled. Use reply_to_uid")
            requested = str(args.get("to", "")).strip()
            to = self.contacts.get(requested.lower(), "")
            if not to and requested in self.contacts.values():
                to = requested
            aliases = ", ".join(sorted(self.contacts)) or "none configured"
            if not to:
                raise ToolError(f"unknown contact alias {requested!r}. Configured aliases: {aliases}")
            subject = _require_str(args, "subject")

        if disclaimer and disclaimer.strip() not in body:
            body = f"{body.rstrip()}\n\n{disclaimer}"
        return to, subject, body, cc, in_reply_to, references

    def _create_draft(self, args: dict[str, Any]) -> str:
        assert self.mail is not None
        values = self._mail_payload(args, str(getattr(self.mail, "draft_disclaimer", "")))
        if self.draft_target == "imap" and hasattr(self.mail, "save_draft"):
            try:
                return self.mail.save_draft(*values)
            except MailError as exc:
                local = self._write_local_draft(*values)
                return f"OK: IMAP draft failed ({exc}). Local copy saved to {local}"

        local = self._write_local_draft(*values)
        return f"OK: local draft saved to {local}"

    def _write_local_draft(
        self,
        to: str,
        subject: str,
        body: str,
        cc: str,
        in_reply_to: str,
        references: str = "",
    ) -> str:
        assert self.mail is not None
        message = EmailMessage(policy=email_policy)
        message["From"] = str(getattr(self.mail, "user", ""))
        message["To"] = to
        if cc:
            message["Cc"] = cc
        message["Subject"] = subject
        if in_reply_to:
            message["In-Reply-To"] = in_reply_to
        if references:
            message["References"] = references
        message.set_content(body)

        self.draft_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", subject).strip("-")[:40] or "draft"
        path = self.draft_dir / f"{int(time.time() * 1_000_000)}-{slug}.eml"
        path.write_bytes(message.as_bytes())
        try:
            shown = path.resolve().relative_to(self.root)
        except ValueError:
            shown = path.resolve()
        return str(shown)

    def _send_mail(self, args: dict[str, Any]) -> str:
        assert self.mail is not None
        values = self._mail_payload(args, str(getattr(self.mail, "send_disclaimer", "")))
        return self.mail.send_message(*values)
