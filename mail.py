"""Minimal IMAP/SMTP mail client. Standard library only.

Reads are non-destructive (BODY.PEEK). The mark_message tool sets \\Seen explicitly.
Replies quote the original and carry In-Reply-To/References. Sends are plain
EmailMessage over SMTP/SMTP_SSL. If ssh_host is set, local ports are forwarded
to the mail server, so the same config works on one machine or across a LAN.
"""

from __future__ import annotations

import imaplib
import os
import re
import smtplib
import socket
import subprocess
import textwrap
import time
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default as email_policy
from email.utils import formatdate, parseaddr
from pathlib import Path
from typing import Any


class MailError(RuntimeError):
    pass


def _header(message: Any, name: str, limit: int = 160) -> str:
    value = str(message.get(name, "") or "").replace("\r", " ").replace("\n", " ")
    return value[:limit]


def _safe_folder(folder: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._/&+ -]+", folder):
        raise MailError(f"invalid folder name: {folder}")
    return folder


def _safe_uid(uid: str) -> str:
    value = str(uid).strip()
    if not re.fullmatch(r"\d+", value):
        raise MailError(f"invalid UID: {uid}")
    return value


def _unquote_mailbox(value: bytes) -> str:
    text = value.decode("utf-8", "replace").strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    return text.replace('\\"', '"').replace("\\\\", "\\")


def _fetch_bytes(conn: Any, uid: str, spec: str) -> bytes:
    typ, data = conn.fetch(uid, spec)
    if typ != "OK":
        raise MailError(f"fetch failed for UID {uid}: {data}")
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            return item[1]
    return b""


def _body_text(message: Any, limit: int) -> str:
    parts: list[str] = []
    for part in message.walk():
        if part.get_content_type() != "text/plain":
            continue
        if part.get_content_disposition() == "attachment":
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        charset = part.get_content_charset() or "utf-8"
        parts.append(payload.decode(charset, errors="replace"))
    body = "\n\n".join(parts).strip() or "[no text/plain body]"
    return body[:limit]


def _quote_text(text: str, limit: int) -> str:
    lines: list[str] = []
    for raw in text.splitlines():
        wrapped = textwrap.wrap(
            raw, width=70, break_long_words=False, break_on_hyphens=False
        ) or [""]
        lines.extend("> " + part for part in wrapped)
    return "\n".join(lines)[:limit]


AUTO_SENDER_RE = re.compile(
    r"(no[-_.]?reply|donotreply|mailer-daemon|postmaster|bounce|notification)",
    re.IGNORECASE,
)
AUTO_SUBJECT_RE = re.compile(
    r"(newsletter|notification|digest|automated|do not reply|no reply)",
    re.IGNORECASE,
)
REQUEST_RE = re.compile(
    r"(?:\?|\b(?:how|what|when|where|why|who|can you|could you|would you|will you|"
    r"do you|does|is it|are there|please (?:provide|send|help|tell|explain|check|confirm)|"
    r"need (?:help|assistance|a link|instructions|information)|provide me|send me|"
    r"tell me|assist me)\b)",
    re.IGNORECASE,
)
URGENT_RE = re.compile(
    r"\b(urgent|asap|emergency|outage|critical|failed|failure|broken)\b",
    re.IGNORECASE,
)


def is_actionable(sender: str, subject: str, body: str) -> bool:
    sender = str(sender or "")
    subject = str(subject or "")
    body = str(body or "")
    if AUTO_SENDER_RE.search(sender) or AUTO_SUBJECT_RE.search(subject):
        return False
    text = f"{subject}\n{body}"
    return bool(URGENT_RE.search(text) or REQUEST_RE.search(text))


def build_mail(config: dict[str, Any]) -> "MailClient":
    if not str(config.get("user", "")).strip():
        raise MailError("mail.user is required when mail is enabled")
    return MailClient(
        host=str(config.get("host", "127.0.0.1")),
        user=str(config.get("user", "")),
        password_env=str(config.get("password_env", "")),
        password_file=str(config.get("password_file", "")),
        imap_port=int(config.get("imap_port", 993)),
        smtp_port=int(config.get("smtp_port", 465)),
        imap_ssl=bool(config.get("imap_ssl", True)),
        smtp_ssl=bool(config.get("smtp_ssl", True)),
        imap_starttls=bool(config.get("imap_starttls", False)),
        smtp_starttls=bool(config.get("smtp_starttls", False)),
        ssh_host=str(config.get("ssh_host", "")),
        local_imap_port=int(config.get("local_imap_port", 10993)),
        local_smtp_port=int(config.get("local_smtp_port", 10465)),
        timeout=int(config.get("timeout", 30)),
        max_body_chars=int(config.get("max_body_chars", 4000)),
        draft_disclaimer=str(config.get("draft_disclaimer", "")),
        send_disclaimer=str(config.get("send_disclaimer", "")),
        quote_chars=int(config.get("quote_chars", 2000)),
    )


class MailClient:
    def __init__(
        self,
        host: str,
        user: str,
        password_env: str = "",
        password_file: str = "",
        imap_port: int = 993,
        smtp_port: int = 465,
        imap_ssl: bool = True,
        smtp_ssl: bool = True,
        imap_starttls: bool = False,
        smtp_starttls: bool = False,
        ssh_host: str = "",
        local_imap_port: int = 10993,
        local_smtp_port: int = 10465,
        timeout: int = 30,
        max_body_chars: int = 4000,
        draft_disclaimer: str = "",
        send_disclaimer: str = "",
        quote_chars: int = 2000,
    ) -> None:
        self.host = host
        self.user = user
        self.password_env = password_env
        self.password_file = password_file
        self.imap_port = imap_port
        self.smtp_port = smtp_port
        self.imap_ssl = imap_ssl
        self.smtp_ssl = smtp_ssl
        self.imap_starttls = imap_starttls
        self.smtp_starttls = smtp_starttls
        self.ssh_host = ssh_host
        self.local_imap_port = local_imap_port
        self.local_smtp_port = local_smtp_port
        self.timeout = timeout
        self.max_body_chars = max_body_chars
        self.draft_disclaimer = draft_disclaimer
        self.send_disclaimer = send_disclaimer
        self.quote_chars = quote_chars
        self._tunnel: subprocess.Popen[bytes] | None = None

    def _password(self) -> str:
        if self.password_env:
            value = os.environ.get(self.password_env)
            if not value:
                raise MailError(f"environment variable {self.password_env} is empty")
            return value
        if self.password_file:
            path = Path(self.password_file).expanduser()
            try:
                return path.read_text(encoding="utf-8").rstrip("\r\n")
            except OSError as exc:
                raise MailError(f"cannot read password file: {exc}") from exc
        raise MailError("no password configured")

    def _endpoints(self) -> tuple[tuple[str, int], tuple[str, int]]:
        if self.ssh_host:
            return (
                ("127.0.0.1", self.local_imap_port),
                ("127.0.0.1", self.local_smtp_port),
            )
        return (self.host, self.imap_port), (self.host, self.smtp_port)

    def _ensure_tunnel(self) -> None:
        if not self.ssh_host or self._tunnel is not None:
            return
        command = [
            "ssh",
            "-N",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            f"{self.local_imap_port}:{self.host}:{self.imap_port}",
            "-L",
            f"{self.local_smtp_port}:{self.host}:{self.smtp_port}",
            self.ssh_host,
        ]
        self._tunnel = subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        deadline = time.time() + self.timeout
        for endpoint in self._endpoints():
            while time.time() < deadline:
                if self._tunnel.poll() is not None:
                    raise MailError("ssh tunnel exited. Check ssh_host and port forwards")
                try:
                    with socket.create_connection(endpoint, timeout=1):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise MailError(f"ssh tunnel did not open {endpoint[0]}:{endpoint[1]}")

    def _imap(self) -> Any:
        self._ensure_tunnel()
        host, port = self._endpoints()[0]
        if self.imap_ssl:
            conn = imaplib.IMAP4_SSL(host, port, timeout=self.timeout)
        else:
            conn = imaplib.IMAP4(host, port, timeout=self.timeout)
            if self.imap_starttls:
                conn.starttls()
        try:
            conn.login(self.user, self._password())
        except Exception:
            try:
                conn.logout()
            except Exception:
                pass
            raise
        return conn

    def _smtp(self) -> Any:
        self._ensure_tunnel()
        host, port = self._endpoints()[1]
        if self.smtp_ssl:
            conn = smtplib.SMTP_SSL(host, port, timeout=self.timeout)
        else:
            conn = smtplib.SMTP(host, port, timeout=self.timeout)
            if self.smtp_starttls:
                conn.starttls()
        try:
            conn.login(self.user, self._password())
        except Exception:
            try:
                conn.quit()
            except Exception:
                pass
            raise
        return conn

    def folders(self) -> str:
        conn = self._imap()
        try:
            typ, data = conn.list()
            if typ != "OK":
                raise MailError(f"folder list failed: {data}")
            return "\n".join(item.decode("utf-8", "replace") for item in data or [])
        finally:
            try:
                conn.close()
            except Exception:
                pass
            conn.logout()

    def list_messages(
        self,
        folder: str = "INBOX",
        limit: int = 10,
        unread_only: bool = False,
        actionable_only: bool = True,
    ) -> str:
        folder = _safe_folder(str(folder))
        conn = self._imap()
        try:
            typ, _ = conn.select(f'"{folder}"', readonly=True)
            if typ != "OK":
                raise MailError(f"cannot select folder: {folder}")
            criteria = "UNSEEN" if unread_only else "ALL"
            typ, data = conn.uid("SEARCH", None, criteria)
            if typ != "OK":
                raise MailError(f"search failed: {data}")
            uids = [item.decode() for item in (data[0].split() if data and data[0] else [])]
            lines: list[str] = []
            for uid in uids:
                raw = _fetch_bytes(conn, uid, "(BODY.PEEK[])")
                message = BytesParser(policy=email_policy).parsebytes(raw)
                sender = _header(message, "From")
                subject = _header(message, "Subject")
                if actionable_only and not is_actionable(
                    sender, subject, _body_text(message, self.max_body_chars)
                ):
                    continue
                lines.append(
                    f"UID {uid} | {sender} | "
                    f"{subject} | {_header(message, 'Date', 40)}"
                )
                if len(lines) >= limit:
                    break
            empty = "no actionable messages in" if actionable_only else "no messages in"
            return "\n".join(lines) or f"{empty} {folder}"
        finally:
            try:
                conn.close()
            except Exception:
                pass
            conn.logout()

    def read_message(self, uid: str, folder: str = "INBOX") -> str:
        uid = _safe_uid(uid)
        folder = _safe_folder(str(folder))
        conn = self._imap()
        try:
            typ, _ = conn.select(f'"{folder}"', readonly=True)
            if typ != "OK":
                raise MailError(f"cannot select folder: {folder}")
            raw = _fetch_bytes(conn, uid, "(BODY.PEEK[])")
            if not raw:
                raise MailError(f"no message with UID {uid}")
            message = BytesParser(policy=email_policy).parsebytes(raw)
            header = "\n".join(
                f"{name}: {_header(message, name, 300)}"
                for name in ("From", "To", "Subject", "Date", "CC")
                if message.get(name)
            )
            body = _body_text(message, self.max_body_chars)
            return f"UID {uid}\n{header}\n\n{body}"
        finally:
            try:
                conn.close()
            except Exception:
                pass
            conn.logout()

    def reply_context(self, uid: str, folder: str = "INBOX") -> dict[str, str]:
        uid = _safe_uid(uid)
        folder = _safe_folder(str(folder))
        conn = self._imap()
        try:
            typ, _ = conn.select(f'"{folder}"', readonly=True)
            if typ != "OK":
                raise MailError(f"cannot select folder: {folder}")
            raw = _fetch_bytes(conn, uid, "(BODY.PEEK[])")
            if not raw:
                raise MailError(f"no message with UID {uid}")
            message = BytesParser(policy=email_policy).parsebytes(raw)
            sender = _header(message, "From", 160)
            subject = _header(message, "Subject", 200)
            body = _body_text(message, self.max_body_chars)
            to_address = parseaddr(sender)[1]
            return {
                "from": sender,
                "to_address": to_address,
                "subject": subject,
                "date": _header(message, "Date", 80),
                "message_id": _header(message, "Message-ID", 200),
                "references": _header(message, "References", 400),
                "quote": _quote_text(body[: self.quote_chars], self.quote_chars),
                "actionable": is_actionable(to_address, subject, body),
            }
        finally:
            try:
                conn.close()
            except Exception:
                pass
            conn.logout()

    def mark_message(self, uid: str, folder: str = "INBOX") -> str:
        uid = _safe_uid(uid)
        folder = _safe_folder(str(folder))
        conn = self._imap()
        try:
            typ, _ = conn.select(f'"{folder}"', readonly=False)
            if typ != "OK":
                raise MailError(f"cannot select folder: {folder}")
            typ, data = conn.uid("STORE", uid, "+FLAGS", r"(\Seen)")
            if typ != "OK":
                raise MailError(f"could not mark UID {uid}: {data}")
            return f"OK: marked UID {uid} in {folder} as read"
        finally:
            try:
                conn.close()
            except Exception:
                pass
            conn.logout()

    def delete_message(self, uid: str, folder: str = "INBOX") -> str:
        uid = _safe_uid(uid)
        folder = _safe_folder(str(folder))
        conn = self._imap()
        try:
            typ, _ = conn.select(f'"{folder}"', readonly=False)
            if typ != "OK":
                raise MailError(f"cannot select folder: {folder}")
            typ, data = conn.uid("STORE", uid, "+FLAGS", r"(\Deleted)")
            if typ != "OK":
                raise MailError(f"could not delete UID {uid}: {data}")
            try:
                typ, data = conn.uid("EXPUNGE")
                if typ != "OK":
                    conn.expunge()
            except Exception:
                conn.expunge()
            return f"OK: deleted UID {uid} in {folder}"
        finally:
            try:
                conn.close()
            except Exception:
                pass
            conn.logout()

    def find_drafts_folder(self) -> str:
        conn = self._imap()
        try:
            typ, data = conn.list()
            if typ != "OK":
                raise MailError(f"folder list failed: {data}")
            marked: list[str] = []
            named: list[str] = []
            for item in data or []:
                line = item.decode("utf-8", "replace") if isinstance(item, bytes) else str(item)
                match = re.match(r'^\(([^)]*)\)\s+"([^"]+)"\s+(.+)$', line)
                if not match:
                    continue
                attributes, _delimiter, mailbox = match.groups()
                name = _unquote_mailbox(mailbox.encode())
                lowered = name.lower()
                if "\\drafts" in attributes.lower():
                    marked.append(name)
                if lowered in {"drafts", "draft", "inbox.drafts"} or "draft" in lowered:
                    named.append(name)
            for name in marked + named:
                return name
            raise MailError("no Drafts folder found on the mail server")
        finally:
            try:
                conn.close()
            except Exception:
                pass
            conn.logout()

    def save_draft(
        self,
        to: str,
        subject: str,
        body: str,
        cc: str = "",
        in_reply_to: str = "",
        references: str = "",
    ) -> str:
        for name, value in (("to", to), ("subject", subject), ("cc", cc)):
            if "\n" in value or "\r" in value:
                raise MailError(f"{name} must not contain line breaks")
        folder = self.find_drafts_folder()
        message = EmailMessage(policy=email_policy)
        message["From"] = self.user
        message["To"] = to
        if cc:
            message["Cc"] = cc
        message["Subject"] = subject
        message["Date"] = formatdate(localtime=True)
        if in_reply_to:
            message["In-Reply-To"] = in_reply_to
        if references:
            message["References"] = references
        message.set_content(body)
        conn = self._imap()
        try:
            typ, data = conn.append(f'"{folder}"', "(\\Draft \\Seen)", None, message.as_bytes())
            if typ != "OK":
                raise MailError(f"draft append failed: {data}")
        finally:
            try:
                conn.close()
            except Exception:
                pass
            conn.logout()
        return f"OK: draft saved in IMAP folder {folder}"

    def send_message(
        self,
        to: str,
        subject: str,
        body: str,
        cc: str = "",
        in_reply_to: str = "",
        references: str = "",
    ) -> str:
        for name, value in (("to", to), ("subject", subject), ("cc", cc)):
            if "\n" in value or "\r" in value:
                raise MailError(f"{name} must not contain line breaks")
        recipients = [item.strip() for item in f"{to},{cc}".split(",") if item.strip()]
        if not recipients or any("@" not in item for item in recipients):
            raise MailError("recipient addresses look invalid")
        message = EmailMessage(policy=email_policy)
        message["From"] = self.user
        message["To"] = to
        if cc:
            message["Cc"] = cc
        message["Subject"] = subject
        message["Date"] = formatdate(localtime=True)
        if in_reply_to:
            message["In-Reply-To"] = in_reply_to
        if references:
            message["References"] = references
        message.set_content(body)
        conn = self._smtp()
        try:
            conn.send_message(message, from_addr=self.user, to_addrs=recipients)
        finally:
            try:
                conn.quit()
            except Exception:
                pass
        return f"OK: sent to {', '.join(recipients)}"

    def close(self) -> None:
        if self._tunnel is not None and self._tunnel.poll() is None:
            self._tunnel.terminate()
        self._tunnel = None
