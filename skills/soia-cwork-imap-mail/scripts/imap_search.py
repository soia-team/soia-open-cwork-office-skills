#!/usr/bin/env python3
"""Strictly read-only IMAP4-SSL mail search and folder inspection CLI.

Security guarantees:
- Always selects mailboxes with ``readonly=True`` and fetches with ``BODY.PEEK[]``
  so messages are never marked as seen, modified, moved, deleted, or sent.
- Reads credentials only from an environment variable (default ``SOIA_IMAP_PASSWORD``)
  or macOS Keychain via ``security find-generic-password -w``.
- Never writes credentials to disk and never prints passwords to stdout or stderr.
"""

from __future__ import annotations

import argparse
import base64
import email
import email.header
import email.message
import email.utils
import html
import imaplib
import json
import os
import re
import ssl
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime
from html.parser import HTMLParser
from typing import Any, Sequence


SKILL_NAME = "soia-cwork-imap-mail"
DEFAULT_PORT = 993
DEFAULT_FOLDER = "INBOX"
DEFAULT_PASSWORD_ENV = "SOIA_IMAP_PASSWORD"
DEFAULT_LIMIT = 20
DEFAULT_BODY_MAX_CHARS = 500
DEFAULT_TIMEOUT = 30

MONTH_NAMES_EN = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

LIST_LINE_RE = re.compile(
    r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:\\.|[^"\\])*"|NIL)\s+(?P<name>.+)$'
)


class ImapSkillError(RuntimeError):
    """Base error for controlled, user-facing CLI failures."""


class CredentialError(ImapSkillError):
    """Raised when IMAP credentials cannot be resolved."""


@dataclass(frozen=True)
class FolderInfo:
    name: str
    raw_name: str
    delimiter: str
    flags: tuple[str, ...]

    @property
    def selectable(self) -> bool:
        return not any(flag.lower() == r"\noselect" for flag in self.flags)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "raw_name": self.raw_name,
            "delimiter": self.delimiter,
            "flags": list(self.flags),
            "selectable": self.selectable,
        }


class _HTMLTextExtractor(HTMLParser):
    """Minimal stdlib HTML-to-text extractor skipping script and style blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in {"script", "style"}:
            self._skip_depth += 1
        elif lower in {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower in {"p", "div", "li", "tr"}:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self._chunks))
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def strip_html(raw_html: str) -> str:
    """Convert HTML content to clean plain text."""
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def decode_imap_mutf7(value: str) -> str:
    """Decode IMAP Modified UTF-7 (RFC 3501 section 5.1.3) folder names."""
    if not value or "&" not in value:
        return value

    out: list[str] = []
    i = 0
    length = len(value)
    while i < length:
        ch = value[i]
        if ch != "&":
            out.append(ch)
            i += 1
            continue

        dash = value.find("-", i + 1)
        if dash == -1:
            out.append(value[i:])
            break

        if dash == i + 1:
            out.append("&")
            i = dash + 1
            continue

        encoded = value[i + 1 : dash].replace(",", "/")
        padding = (-len(encoded)) % 4
        try:
            raw_bytes = base64.b64decode(encoded + ("=" * padding), validate=True)
            out.append(raw_bytes.decode("utf-16-be"))
        except Exception:
            out.append(value[i : dash + 1])
        i = dash + 1

    return "".join(out)


def _unquote_imap_string(token: str) -> str:
    token = token.strip()
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        inner = token[1:-1]
        return inner.replace(r'\"', '"').replace(r"\\", "\\")
    return token


def _quote_imap_mailbox(raw_name: str) -> str:
    """Quote mailbox name for IMAP SELECT when needed."""
    if raw_name.startswith('"') and raw_name.endswith('"'):
        return raw_name
    escaped = raw_name.replace("\\", r"\\").replace('"', r'\"')
    return f'"{escaped}"'


def parse_list_line(line: bytes | str) -> FolderInfo | None:
    """Parse one IMAP LIST response line into FolderInfo."""
    if isinstance(line, bytes):
        text = line.decode("ascii", errors="replace").strip()
    else:
        text = line.strip()
    if not text:
        return None

    match = LIST_LINE_RE.match(text)
    if not match:
        return None

    flags_raw = match.group("flags").strip()
    flags = tuple(flag for flag in flags_raw.split() if flag)
    delim_raw = match.group("delim")
    delimiter = "" if delim_raw == "NIL" else _unquote_imap_string(delim_raw)
    raw_name = _unquote_imap_string(match.group("name"))
    decoded_name = decode_imap_mutf7(raw_name)
    return FolderInfo(
        name=decoded_name,
        raw_name=raw_name,
        delimiter=delimiter,
        flags=flags,
    )


def _normalize_charset(charset: str | None) -> str:
    if not charset:
        return "utf-8"
    lowered = charset.strip().lower()
    if lowered in {"gb2312", "gbk", "gb_2312-80", "csgb2312", "x-gbk"}:
        return "gb18030"
    if lowered in {"unknown-8bit", "x-unknown"}:
        return "utf-8"
    return lowered


def decode_mime_header(raw_value: str | None) -> str:
    """Decode RFC 2047 MIME-encoded email headers safely."""
    if not raw_value:
        return ""
    parts: list[str] = []
    for chunk, charset in email.header.decode_header(raw_value):
        if isinstance(chunk, bytes):
            encoding = _normalize_charset(charset)
            try:
                parts.append(chunk.decode(encoding, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def _decode_payload_bytes(payload: bytes, charset: str | None) -> str:
    candidates = [_normalize_charset(charset), "utf-8", "gb18030", "latin-1"]
    seen: set[str] = set()
    for enc in candidates:
        if enc in seen:
            continue
        seen.add(enc)
        try:
            return payload.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", errors="replace")


def extract_body_text(msg: email.message.Message) -> str:
    """Extract plain text body, preferring text/plain with text/html fallback."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disposition = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue
            content_type = part.get_content_type().lower()
            if content_type not in {"text/plain", "text/html"}:
                continue
            payload = part.get_payload(decode=True)
            if not isinstance(payload, bytes):
                continue
            decoded = _decode_payload_bytes(payload, part.get_content_charset())
            if content_type == "text/plain":
                plain_parts.append(decoded)
            else:
                html_parts.append(decoded)
    else:
        content_type = msg.get_content_type().lower()
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            decoded = _decode_payload_bytes(payload, msg.get_content_charset())
            if content_type == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)
        elif isinstance(payload, str):
            if content_type == "text/html":
                html_parts.append(payload)
            else:
                plain_parts.append(payload)

    if plain_parts:
        text = "\n".join(part.strip() for part in plain_parts if part.strip())
    elif html_parts:
        text = "\n".join(strip_html(part) for part in html_parts if part.strip())
    else:
        text = ""

    return re.sub(r"\r\n?", "\n", text).strip()


def truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Truncate text cleanly to max_chars, returning (excerpt, was_truncated)."""
    if max_chars <= 0:
        return "", bool(text)
    if len(text) <= max_chars:
        return text, False
    if max_chars <= 3:
        return text[:max_chars], True
    return text[: max_chars - 3].rstrip() + "...", True


def parse_iso_date(value: str, flag_name: str) -> date:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ImapSkillError(
            f"Invalid {flag_name} date {value!r}; expected YYYY-MM-DD."
        ) from exc


def format_imap_date(target: date) -> str:
    return f"{target.day:02d}-{MONTH_NAMES_EN[target.month - 1]}-{target.year}"


def parse_message_date(raw_date: str | None) -> tuple[str, date | None]:
    if not raw_date:
        return "", None
    try:
        parsed = email.utils.parsedate_to_datetime(raw_date)
    except (TypeError, ValueError, IndexError):
        return raw_date.strip(), None
    if parsed is None:
        return raw_date.strip(), None
    return parsed.isoformat(), parsed.date()


def read_keychain_password(service: str, account: str) -> str:
    """Read a generic password from macOS Keychain without echoing it."""
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except FileNotFoundError as exc:
        raise CredentialError(
            "macOS 'security' CLI not found; provide credentials via environment variable instead."
        ) from exc
    except subprocess.SubprocessError as exc:
        raise CredentialError(
            f"Failed to query Keychain for service {service!r}."
        ) from exc

    if proc.returncode != 0:
        raise CredentialError(
            f"Keychain lookup failed for service {service!r} and account {account!r} "
            f"(exit code {proc.returncode})."
        )

    secret = proc.stdout.rstrip("\r\n")
    if not secret:
        raise CredentialError(
            f"Keychain entry for service {service!r} and account {account!r} is empty."
        )
    return secret


def resolve_password(
    *,
    password_env: str,
    keychain_service: str | None,
    keychain_account: str | None,
    user: str,
) -> str:
    """Resolve IMAP password from env var first, then optional macOS Keychain."""
    env_value = os.environ.get(password_env, "")
    if env_value:
        return env_value

    if keychain_service:
        account = keychain_account or user
        return read_keychain_password(keychain_service, account)

    raise CredentialError(
        f"Missing IMAP credentials: set environment variable {password_env} "
        "or pass --keychain-service (and optional --keychain-account)."
    )


def build_search_criteria(since_date: date | None, before_date: date | None) -> list[str]:
    """Build ASCII-safe IMAP SEARCH criteria compatible with domestic enterprise servers."""
    criteria: list[str] = []
    if since_date is not None:
        criteria.extend(["SINCE", format_imap_date(since_date)])
    if before_date is not None:
        criteria.extend(["BEFORE", format_imap_date(before_date)])
    if not criteria:
        criteria.append("ALL")
    return criteria


def _extract_raw_message_bytes(fetch_data: Any) -> bytes | None:
    if not isinstance(fetch_data, list):
        return None
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def list_folders(imap: imaplib.IMAP4_SSL) -> list[FolderInfo]:
    """List and decode all IMAP folders."""
    status, data = imap.list()
    if status != "OK":
        raise ImapSkillError(f"IMAP LIST failed with status {status!r}.")
    folders: list[FolderInfo] = []
    for entry in data or []:
        if isinstance(entry, (bytes, str)):
            parsed = parse_list_line(entry)
            if parsed is not None:
                folders.append(parsed)
    return folders


def _resolve_target_folders(
    imap: imaplib.IMAP4_SSL,
    *,
    folder: str,
    all_folders: bool,
) -> list[FolderInfo]:
    if all_folders:
        return [item for item in list_folders(imap) if item.selectable]

    if folder.isascii():
        return [FolderInfo(name=folder, raw_name=folder, delimiter="/", flags=())]

    available = list_folders(imap)
    for item in available:
        if item.name == folder or item.raw_name == folder:
            return [item]

    raise ImapSkillError(
        f"Folder {folder!r} not found. Run --list-folders to inspect available folders."
    )


def search_messages(
    imap: imaplib.IMAP4_SSL,
    *,
    folder: str = DEFAULT_FOLDER,
    all_folders: bool = False,
    from_filter: str | None = None,
    query: str | None = None,
    since_date: date | None = None,
    before_date: date | None = None,
    limit: int = DEFAULT_LIMIT,
    include_body: bool = False,
    body_max_chars: int = DEFAULT_BODY_MAX_CHARS,
) -> dict[str, Any]:
    """Search IMAP folders strictly in read-only mode."""
    targets = _resolve_target_folders(imap, folder=folder, all_folders=all_folders)
    criteria = build_search_criteria(since_date, before_date)
    from_needle = from_filter.lower() if from_filter else None
    query_needle = query.lower() if query else None

    matched: list[dict[str, Any]] = []
    searched_folders: list[str] = []
    skipped_folders: list[dict[str, str]] = []

    for target in targets:
        if limit > 0 and len(matched) >= limit:
            break

        status, _ = imap.select(_quote_imap_mailbox(target.raw_name), readonly=True)
        if status != "OK":
            skipped_folders.append({"folder": target.name, "reason": f"SELECT failed ({status})"})
            continue

        searched_folders.append(target.name)
        search_status, search_data = imap.search(None, *criteria)
        if search_status != "OK" or not search_data or not search_data[0]:
            continue

        raw_ids = search_data[0].split()
        for msg_id in reversed(raw_ids):
            if limit > 0 and len(matched) >= limit:
                break

            fetch_status, fetch_data = imap.fetch(msg_id, "(BODY.PEEK[])")
            if fetch_status != "OK":
                continue

            raw_bytes = _extract_raw_message_bytes(fetch_data)
            if raw_bytes is None:
                continue

            msg = email.message_from_bytes(raw_bytes)
            subject = decode_mime_header(msg.get("Subject"))
            sender = decode_mime_header(msg.get("From"))
            recipient = decode_mime_header(msg.get("To"))
            message_id = decode_mime_header(msg.get("Message-ID"))
            date_iso, msg_date = parse_message_date(msg.get("Date"))

            if since_date is not None and (msg_date is None or msg_date < since_date):
                continue
            if before_date is not None and (msg_date is None or msg_date >= before_date):
                continue
            if from_needle and from_needle not in sender.lower():
                continue

            body_text: str | None = None
            if query_needle:
                if query_needle not in subject.lower():
                    body_text = extract_body_text(msg)
                    if query_needle not in body_text.lower():
                        continue

            record: dict[str, Any] = {
                "folder": target.name,
                "seq_id": msg_id.decode("ascii", errors="replace"),
                "message_id": message_id,
                "date": date_iso,
                "from": sender,
                "to": recipient,
                "subject": subject,
            }

            if include_body:
                if body_text is None:
                    body_text = extract_body_text(msg)
                excerpt, truncated = truncate_text(body_text, body_max_chars)
                record["body_excerpt"] = excerpt
                record["body_truncated"] = truncated

            matched.append(record)

    return {
        "searched_folders": searched_folders,
        "skipped_folders": skipped_folders,
        "total_matched": len(matched),
        "messages": matched,
    }


def format_markdown(payload: dict[str, Any]) -> str:
    """Render structured result payload as clean Markdown."""
    mode = payload.get("mode")
    lines: list[str] = []

    if mode == "list-folders":
        folders = payload.get("folders", [])
        lines.append(f"# IMAP 文件夹列表（共 {len(folders)} 个）")
        lines.append("")
        lines.append(f"- 主机：`{payload.get('host')}` | 账号：`{payload.get('user')}` | 模式：`readonly`")
        lines.append("")
        lines.append("| 文件夹 | 原始编码名 | 可选 | 标记 |")
        lines.append("|---|---|---|---|")
        for item in folders:
            flags_str = ", ".join(item.get("flags", [])) or "-"
            selectable = "是" if item.get("selectable") else "否"
            name = str(item.get("name", "")).replace("|", "\\|")
            raw_name = str(item.get("raw_name", "")).replace("|", "\\|")
            lines.append(f"| {name} | `{raw_name}` | {selectable} | `{flags_str}` |")
        return "\n".join(lines)

    messages = payload.get("messages", [])
    lines.append(f"# IMAP 邮件检索结果（命中 {len(messages)} 封）")
    lines.append("")
    searched = ", ".join(payload.get("searched_folders", [])) or "-"
    lines.append(f"- 主机：`{payload.get('host')}` | 账号：`{payload.get('user')}` | 模式：`readonly`")
    lines.append(f"- 已检索文件夹：{searched}")
    if payload.get("skipped_folders"):
        skipped = ", ".join(
            f"{item['folder']} ({item['reason']})" for item in payload["skipped_folders"]
        )
        lines.append(f"- 跳过文件夹：{skipped}")
    lines.append("")

    if not messages:
        lines.append("_未找到符合条件的邮件。_")
        return "\n".join(lines)

    for idx, msg in enumerate(messages, start=1):
        subject = msg.get("subject") or "(无主题)"
        lines.append(f"## {idx}. {subject}")
        lines.append(f"- **文件夹**：{msg.get('folder', '')}")
        lines.append(f"- **时间**：{msg.get('date') or '-'}")
        lines.append(f"- **发件人**：{msg.get('from') or '-'}")
        if msg.get("to"):
            lines.append(f"- **收件人**：{msg.get('to')}")
        if msg.get("message_id"):
            lines.append(f"- **Message-ID**：`{msg.get('message_id')}`")
        if "body_excerpt" in msg:
            excerpt = msg.get("body_excerpt") or "(空正文)"
            quoted = "\n".join(f"> {row}" for row in excerpt.splitlines())
            lines.append("- **正文摘录**：")
            lines.append("")
            lines.append(quoted)
        lines.append("")

    return "\n".join(lines).rstrip()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="imap_search.py",
        description="Strictly read-only IMAP4-SSL folder listing and email search tool.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("SOIA_IMAP_HOST", ""),
        help="IMAP server hostname (or env SOIA_IMAP_HOST), e.g. imap.example.com.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("SOIA_IMAP_PORT", str(DEFAULT_PORT))),
        help=f"IMAP SSL port (default: {DEFAULT_PORT}, or env SOIA_IMAP_PORT).",
    )
    parser.add_argument(
        "--user",
        default=os.environ.get("SOIA_IMAP_USER", ""),
        help="IMAP login username / email address (or env SOIA_IMAP_USER).",
    )
    parser.add_argument(
        "--password-env",
        default=DEFAULT_PASSWORD_ENV,
        help=f"Environment variable holding the IMAP password/app-code (default: {DEFAULT_PASSWORD_ENV}).",
    )
    parser.add_argument(
        "--keychain-service",
        default=None,
        help="Optional macOS Keychain service name used if the password env var is unset.",
    )
    parser.add_argument(
        "--keychain-account",
        default=None,
        help="Optional macOS Keychain account name (defaults to --user).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Network socket timeout in seconds (default: {DEFAULT_TIMEOUT}).",
    )
    parser.add_argument(
        "--list-folders",
        action="store_true",
        help="List all IMAP folders (with Modified UTF-7 decoding) and exit.",
    )
    parser.add_argument(
        "--folder",
        default=DEFAULT_FOLDER,
        help=f"Target folder name to search (default: {DEFAULT_FOLDER}).",
    )
    parser.add_argument(
        "--all-folders",
        action="store_true",
        help="Search across all selectable folders instead of a single --folder.",
    )
    parser.add_argument(
        "--from",
        dest="from_filter",
        default=None,
        help="Case-insensitive substring filter on decoded From header.",
    )
    parser.add_argument(
        "--query",
        default=None,
        help="Case-insensitive keyword filter on decoded Subject or plain-text body (UTF-8 / Chinese safe).",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Include messages on or after YYYY-MM-DD.",
    )
    parser.add_argument(
        "--before",
        default=None,
        help="Include messages strictly before YYYY-MM-DD.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Maximum number of matching messages to return (default: {DEFAULT_LIMIT}).",
    )
    parser.add_argument(
        "--include-body",
        action="store_true",
        help="Include plain-text body excerpt for each matched message.",
    )
    parser.add_argument(
        "--body-max-chars",
        type=int,
        default=DEFAULT_BODY_MAX_CHARS,
        help=f"Maximum characters for --include-body excerpt (default: {DEFAULT_BODY_MAX_CHARS}).",
    )
    parser.add_argument(
        "--format",
        choices=("json", "md"),
        default="json",
        help="Output format: json or md (default: json).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        if not args.host:
            raise ImapSkillError("Missing IMAP host: pass --host or set SOIA_IMAP_HOST.")
        if not args.user:
            raise ImapSkillError("Missing IMAP user: pass --user or set SOIA_IMAP_USER.")
        if args.port <= 0 or args.port > 65535:
            raise ImapSkillError(f"Invalid --port {args.port}; expected 1..65535.")
        if args.limit < 0:
            raise ImapSkillError(f"Invalid --limit {args.limit}; expected >= 0.")

        since_date = parse_iso_date(args.since, "--since") if args.since else None
        before_date = parse_iso_date(args.before, "--before") if args.before else None
        if since_date and before_date and since_date >= before_date:
            raise ImapSkillError("--since must be earlier than --before.")

        secret = resolve_password(
            password_env=args.password_env,
            keychain_service=args.keychain_service,
            keychain_account=args.keychain_account,
            user=args.user,
        )

        context = ssl.create_default_context()
        imap = imaplib.IMAP4_SSL(
            host=args.host,
            port=args.port,
            ssl_context=context,
            timeout=args.timeout,
        )
        try:
            login_status, _ = imap.login(args.user, secret)
            if login_status != "OK":
                raise ImapSkillError(f"IMAP login failed with status {login_status!r}.")

            if args.list_folders:
                folders = list_folders(imap)
                payload: dict[str, Any] = {
                    "mode": "list-folders",
                    "host": args.host,
                    "user": args.user,
                    "readonly": True,
                    "total_folders": len(folders),
                    "folders": [item.as_dict() for item in folders],
                }
            else:
                result = search_messages(
                    imap,
                    folder=args.folder,
                    all_folders=args.all_folders,
                    from_filter=args.from_filter,
                    query=args.query,
                    since_date=since_date,
                    before_date=before_date,
                    limit=args.limit,
                    include_body=args.include_body,
                    body_max_chars=args.body_max_chars,
                )
                payload = {
                    "mode": "search",
                    "host": args.host,
                    "user": args.user,
                    "readonly": True,
                    **result,
                }
        finally:
            try:
                imap.logout()
            except Exception:
                pass

    except ImapSkillError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except (imaplib.IMAP4.error, OSError, ssl.SSLError) as exc:
        print(f"IMAP error: {exc}", file=sys.stderr)
        return 1

    if args.format == "md":
        print(format_markdown(payload))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
