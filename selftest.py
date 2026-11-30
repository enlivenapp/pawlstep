#!/usr/bin/env python3
"""Offline checks for the parts that do not need Ollama. Run: python3 selftest.py"""

from __future__ import annotations

import tempfile
from pathlib import Path

from budget import Budget
from mail import MailError, build_mail, is_actionable
from tools import ToolRegistry, apply_unified_diff, extract_urls


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    print(f"ok - {label}")


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "hello.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        (root / "other.md").write_text("beta appears here\n", encoding="utf-8")

        budget = Budget(4096, 512, root / ".agent", 200, 2, root / ".agent" / "log.txt")
        tools = ToolRegistry(root, budget, None, 240, 12, 3)

        check(is_actionable("rob@example.com", "Install", "Can you send a link?"), "question is actionable")
        check(not is_actionable("rob@example.com", "FYI", "Thanks for the info."), "thank-you ignored")
        check(
            not is_actionable("no-reply@example.com", "Question", "Can you help?"),
            "automatic sender ignored",
        )
        check(is_actionable("rob@example.com", "FYI", "URGENT: site is down"), "urgent problem actionable")

        none_tools = ToolRegistry(root, budget, None, 240, 12, 3, file_tools="none")
        none_names = {item["function"]["name"] for item in none_tools.schemas()}
        check(not none_names & {"read_file", "grep", "edit_file", "write_file"}, "file tools hidden in none mode")
        check(none_tools.execute("read_file", {"path": "hello.txt"}).startswith("ERROR:"), "read_file rejected in none mode")
        read_tools = ToolRegistry(root, budget, None, 240, 12, 3, file_tools="read")
        read_names = {item["function"]["name"] for item in read_tools.schemas()}
        check({"read_file", "grep"} <= read_names and "edit_file" not in read_names, "read mode exposes reads only")
        check("write_file" not in read_names, "write_file hidden in read mode")
        check(tools.execute("read_file", {"path": ".agent/requests.log"}).startswith("ERROR:"), "hidden directory blocked")
        all_names = {item["function"]["name"] for item in tools.schemas()}
        check("write_file" in all_names, "all mode exposes write_file")

        result = tools.execute("write_file", {"path": "created.txt", "content": "new file\n"})
        check(result.startswith("OK: created"), "write_file creates new file")
        check((root / "created.txt").read_text() == "new file\n", "created file contents")
        check(
            tools.execute("write_file", {"path": "created.txt", "content": "again"}).startswith("ERROR:"),
            "write_file refuses overwrite",
        )
        check(
            tools.execute("write_file", {"path": "created.txt", "content": "again", "overwrite": True}).startswith("OK: updated"),
            "write_file overwrite with flag",
        )
        check(
            tools.execute("write_file", {"path": ".agent/new.txt", "content": "x"}).startswith("ERROR:"),
            "write_file hidden directory blocked",
        )

        diff = "--- a/hello.txt\n+++ b/hello.txt\n@@ -1,3 +1,3 @@\n alpha\n-beta\n+BETA\n gamma\n"
        patched = apply_unified_diff("alpha\nbeta\ngamma\n", diff)
        check("BETA" in patched, "apply unified diff")
        check(
            tools.execute("edit_file", {"path": "hello.txt", "diff": diff}).startswith("OK:"),
            "unified diff edit via tool",
        )

        result = tools.execute("edit_file", {"path": "hello.txt", "old": "gamma", "new": "GAMMA"})
        check(result.startswith("OK:"), "exact-string edit")
        check("GAMMA" in (root / "hello.txt").read_text(), "edit written to disk")
        backup = list((root / ".agent" / "backups").glob("hello.txt.*.bak"))
        check(len(backup) == 1, "backup created")

        result = tools.execute("edit_file", {"path": "hello.txt", "old": "missing", "new": "x"})
        check(result.startswith("ERROR:"), "missing text rejected")

        result = tools.execute("read_file", {"path": "hello.txt", "start": 2, "end": 3})
        check("BETA" in result and "GAMMA" in result, "read_file slice")

        result = tools.execute("grep", {"pattern": "(?i)beta", "limit": 10})
        check("hello.txt:2" in result and "other.md:1" in result, "grep recursive")

        result = tools.execute("read_file", {"path": "../outside.txt"})
        check(result.startswith("ERROR:"), "path escape blocked")

        result = tools.execute("bogus", {})
        check(result.startswith("ERROR:"), "unknown tool rejected")

        long_result = budget.compact_result("x" * 1000, "read")
        check("truncated" in long_result and len(long_result) < 1000, "tool result compaction")
        check(bool(list((root / ".agent").glob("*-read.txt"))), "full result stashed")

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ]
        budget.input_cap = 90
        trimmed = budget.fit(messages, tools.schemas())
        check(len(trimmed) < len(messages) and trimmed[-1]["content"] == "u2", "history trimming keeps latest prompt")

        class FakeMail:
            user = "agent@example.com"
            draft_disclaimer = "-- \nAI-generated draft. Review before sending."
            send_disclaimer = "-- \nAI-generated message."

            def __init__(self):
                self.saved = []
                self.sent = []
                self.marked = []

            def folders(self) -> str:
                return "INBOX\nArchive"

            def list_messages(self, folder="INBOX", limit=10, unread_only=False, actionable_only=True) -> str:
                return "UID 1 | sender@example.com | subject | date"

            def read_message(self, uid, folder="INBOX") -> str:
                return f"UID {uid}\nSubject: subject\n\nbody"

            def reply_context(self, uid, folder="INBOX"):
                return {
                    "from": "Rob W <sender@example.com>",
                    "to_address": "sender@example.com",
                    "subject": "test",
                    "date": "Mon, 1 Jan 2024 00:00:00 +0000",
                    "message_id": "<orig@example.com>",
                    "references": "<older@example.com>",
                    "quote": "> original line",
                    "actionable": True,
                }

            def mark_message(self, uid, folder="INBOX") -> str:
                self.marked.append((uid, folder))
                return f"OK: marked UID {uid} in {folder} as read"

            def save_draft(self, to, subject, body, cc="", in_reply_to="", references="") -> str:
                self.saved.append((to, subject, body, cc, in_reply_to, references))
                return "OK: draft saved in IMAP folder Drafts"

            def send_message(self, to, subject, body, cc="", in_reply_to="", references="") -> str:
                self.sent.append((to, subject, body, cc, in_reply_to, references))
                return f"OK: sent to {to}"

        fake = FakeMail()
        mail_tools = ToolRegistry(
            root,
            budget,
            None,
            240,
            12,
            3,
            mail_client=fake,
            contacts={"x": "x@example.com"},
            allow_new_mail=True,
        )
        names = [item["function"]["name"] for item in mail_tools.schemas()]
        check(
            {"send_mail", "create_draft", "read_mail"} <= set(names),
            "mail tools exposed",
        )
        check("mark_mail" not in set(names), "cleanup tool hidden from model")
        send_names = [
            item["function"]["name"]
            for item in ToolRegistry(root, budget, None, 240, 12, 3, mail_client=fake, mail_mode="send").schemas()
        ]
        check("send_mail" in send_names and "create_draft" not in send_names, "send mode hides create_draft")
        draft_names = [
            item["function"]["name"]
            for item in ToolRegistry(root, budget, None, 240, 12, 3, mail_client=fake, mail_mode="draft").schemas()
        ]
        check("create_draft" in draft_names and "send_mail" not in draft_names, "draft mode hides send_mail")
        disabled = ToolRegistry(
            root, budget, None, 240, 12, 3, mail_client=fake, contacts={"x": "x@example.com"}
        )
        disabled_props = disabled.schemas()[-2]["function"]["parameters"]["properties"]
        check("to" not in disabled_props and "subject" not in disabled_props, "new mail fields hidden when disabled")
        check(
            disabled.execute("create_draft", {"to": "x", "subject": "s", "body": "b"}).startswith("ERROR: new mail is disabled"),
            "new mail rejected when disabled",
        )
        check("UID 1" in mail_tools.execute("list_mail", {"limit": 5}), "list_mail works")
        check("UID 7" in mail_tools.execute("read_mail", {"uid": "7"}), "read_mail works")
        check(not fake.marked, "read_mail does not mark seen")
        draft_result = mail_tools.execute("create_draft", {"to": "x", "subject": "test", "body": "b"})
        check("IMAP folder Drafts" in draft_result, "create_draft uses IMAP Drafts")
        check(fake.saved[-1][0] == "x@example.com", "contact alias resolves to address")
        unknown = mail_tools.execute(
            "create_draft", {"to": "bad@example.com", "subject": "test", "body": "b"}
        )
        check(unknown.startswith("ERROR: unknown contact alias"), "unconfigured address rejected")
        reply_result = mail_tools.execute(
            "create_draft",
            {
                "to": "wrong@example.com",
                "subject": "Wrong subject",
                "body": "Thanks",
                "reply_to_uid": "7",
            },
        )
        check(reply_result.startswith("OK:"), "reply draft works")
        _to, _subject, reply_body, _cc, in_reply_to, references = fake.saved[-1]
        check(_to == "sender@example.com", "reply address comes from original")
        check(_subject == "Re: test", "reply subject comes from original")
        check("> original line" in reply_body, "reply quotes original")
        check("On Mon, 1 Jan 2024" in reply_body, "reply labels original")
        check("AI-generated draft" in reply_body, "draft disclaimer appended")
        check(in_reply_to == "<orig@example.com>", "reply sets In-Reply-To")
        check("<older@example.com>" in references, "reply carries References")
        check("<orig@example.com>" in references, "reply adds original Message-ID")

        class QuietMail(FakeMail):
            def reply_context(self, uid, folder="INBOX"):
                result = super().reply_context(uid, folder)
                result["actionable"] = False
                return result

        quiet_tools = ToolRegistry(root, budget, None, 240, 12, 3, mail_client=QuietMail())
        quiet = quiet_tools.execute("create_draft", {"body": "Thanks", "reply_to_uid": "7"})
        check(quiet.startswith("ERROR: message is not actionable"), "non-actionable reply rejected")

        guarded = ToolRegistry(
            root,
            budget,
            lambda _query: "https://good.example/install",
            240,
            12,
            3,
            mail_client=fake,
            verified_urls=extract_urls("https://good.example/install"),
            contacts={"x": "x@example.com"},
            allow_new_mail=True,
        )
        bad_url = guarded.execute(
            "create_draft",
            {"to": "x", "subject": "s", "body": "See https://bad.example/install"},
        )
        check(bad_url.startswith("ERROR: unverified URL"), "unverified URL rejected")
        check(len(fake.saved) == 2, "blocked draft not saved")
        good_url = guarded.execute(
            "create_draft",
            {"to": "x", "subject": "s", "body": "See https://good.example/install"},
        )
        check(good_url.startswith("OK:"), "verified URL allowed")
        saved_before = len(fake.saved)
        placeholder = guarded.execute(
            "create_draft",
            {"to": "x", "subject": "s", "body": "Best,\n[Your Name]"},
        )
        check(placeholder.startswith("ERROR: placeholder"), "placeholder rejected")
        check(len(fake.saved) == saved_before, "blocked placeholder draft not saved")
        reference = guarded.execute(
            "create_draft",
            {"to": "x", "subject": "s", "body": "See [1] for details"},
        )
        check(reference.startswith("OK:"), "numbered reference allowed")
        file_tools = ToolRegistry(
            root,
            budget,
            None,
            240,
            12,
            3,
            mail_client=FakeMail(),
            draft_target="file",
            contacts={"x": "x@example.com"},
            allow_new_mail=True,
        )
        check(
            file_tools.execute("create_draft", {"to": "x", "subject": "test", "body": "b"}).startswith("OK: local draft saved to"),
            "file draft mode works",
        )
        check(len(list((root / ".agent" / "drafts").glob("*.eml"))) == 1, "draft file written")
        check(
            mail_tools.execute("send_mail", {"to": "x", "subject": "s", "body": "b"}).startswith("OK:"),
            "send_mail works",
        )
        check("AI-generated message" in fake.sent[-1][2], "send disclaimer appended")
        check(
            mail_tools.execute("send_mail", {"to": "x\nBcc: y@z", "subject": "s", "body": "b"}).startswith("ERROR:"),
            "send_mail rejects bad arguments",
        )

        try:
            build_mail({"enabled": True, "user": ""})
        except MailError:
            check(True, "mail without user rejected")
        else:
            check(False, "mail without user rejected")

        print("all self-tests passed")


if __name__ == "__main__":
    main()
