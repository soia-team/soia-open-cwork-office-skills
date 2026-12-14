from __future__ import annotations

import base64
import email.header
import email.mime.multipart
import email.mime.text
import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from unittest.mock import patch


SCRIPT = Path(__file__).parents[1] / "skills/soia-cwork-imap-mail/scripts/imap_search.py"
SPEC = importlib.util.spec_from_file_location("imap_search", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def encode_mutf7(text: str) -> str:
    """Test helper to generate RFC 3501 Modified UTF-7 folder names."""
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        raw = "".join(buf).encode("utf-16-be")
        b64 = base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",")
        out.append(f"&{b64}-")
        buf.clear()

    for ch in text:
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def build_raw_email(
    *,
    subject: str,
    sender_name: str,
    sender_addr: str,
    to_addr: str = "user@example.com",
    date_header: str = "Mon, 10 Mar 2025 10:00:00 +0800",
    message_id: str = "<msg-1@example.com>",
    plain_body: str | None = None,
    html_body: str | None = None,
    header_charset: str = "utf-8",
    body_charset: str = "utf-8",
    attachment_text: str | None = None,
) -> bytes:
    if plain_body is not None and (html_body is not None or attachment_text is not None):
        msg: Any = email.mime.multipart.MIMEMultipart("alternative")
        msg.attach(email.mime.text.MIMEText(plain_body, "plain", body_charset))
        if html_body is not None:
            msg.attach(email.mime.text.MIMEText(html_body, "html", body_charset))
        if attachment_text is not None:
            att = email.mime.text.MIMEText(attachment_text, "plain", "utf-8")
            att.add_header("Content-Disposition", "attachment", filename="note.txt")
            msg.attach(att)
    elif html_body is not None:
        msg = email.mime.text.MIMEText(html_body, "html", body_charset)
    else:
        msg = email.mime.text.MIMEText(plain_body or "", "plain", body_charset)

    encoded_subject = str(email.header.Header(subject, header_charset))
    encoded_sender = f"{email.header.Header(sender_name, header_charset)} <{sender_addr}>"
    msg["Subject"] = encoded_subject
    msg["From"] = encoded_sender
    msg["To"] = to_addr
    msg["Date"] = date_header
    msg["Message-ID"] = message_id
    return msg.as_bytes()


class FakeIMAP4SSL:
    """In-memory mock for imaplib.IMAP4_SSL enforcing strict read-only assertions."""

    def __init__(
        self,
        *,
        folders: list[bytes],
        mailboxes: dict[str, dict[bytes, bytes]],
    ) -> None:
        self._folders = folders
        self._mailboxes = mailboxes
        self.logged_in: tuple[str, str] | None = None
        self.select_calls: list[tuple[str, bool]] = []
        self.search_calls: list[tuple[Any, tuple[str, ...]]] = []
        self.fetch_calls: list[tuple[bytes, str]] = []
        self.logged_out = False
        self._current_mailbox: str | None = None

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.logged_in = (user, password)
        return "OK", [b"LOGIN completed"]

    def list(self) -> tuple[str, list[bytes]]:
        return "OK", list(self._folders)

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        unquoted = mailbox.strip('"')
        self.select_calls.append((unquoted, readonly))
        if unquoted not in self._mailboxes:
            return "NO", [b"Mailbox does not exist"]
        self._current_mailbox = unquoted
        return "OK", [str(len(self._mailboxes[unquoted])).encode("ascii")]

    def search(self, charset: Any, *criteria: str) -> tuple[str, list[bytes]]:
        self.search_calls.append((charset, criteria))
        assert self._current_mailbox is not None
        ids = sorted(self._mailboxes[self._current_mailbox].keys(), key=lambda x: int(x))
        return "OK", [b" ".join(ids)]

    def fetch(self, msg_id: bytes, message_parts: str) -> tuple[str, list[Any]]:
        self.fetch_calls.append((msg_id, message_parts))
        assert self._current_mailbox is not None
        raw = self._mailboxes[self._current_mailbox][msg_id]
        return "OK", [(b"1 (BODY[] {100})", raw), b")"]

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return "BYE", [b"LOGOUT"]


class ImapMailUnitTests(unittest.TestCase):
    def test_decode_imap_mutf7_chinese_and_ampersand(self) -> None:
        sent_raw = encode_mutf7("已发送")
        drafts_raw = encode_mutf7("草稿箱")
        nested_raw = f"INBOX/{encode_mutf7('归档邮件')}"

        self.assertEqual(MODULE.decode_imap_mutf7(sent_raw), "已发送")
        self.assertEqual(MODULE.decode_imap_mutf7(drafts_raw), "草稿箱")
        self.assertEqual(MODULE.decode_imap_mutf7(nested_raw), "INBOX/归档邮件")
        self.assertEqual(MODULE.decode_imap_mutf7("R&-D"), "R&D")
        self.assertEqual(MODULE.decode_imap_mutf7("INBOX"), "INBOX")

    def test_decode_mime_header_utf8_and_gbk(self) -> None:
        utf8_subj = str(email.header.Header("2025年度调薪通知", "utf-8"))
        gbk_sender = f"{email.header.Header('人事部', 'gbk')} <hr@example.com>"

        self.assertEqual(MODULE.decode_mime_header(utf8_subj), "2025年度调薪通知")
        self.assertEqual(MODULE.decode_mime_header(gbk_sender), "人事部 <hr@example.com>")

    def test_extract_body_plain_preferred_and_html_fallback_and_truncation(self) -> None:
        raw_multi = build_raw_email(
            subject="测试正文",
            sender_name="示例用户",
            sender_addr="sender@example.com",
            plain_body="这是纯文本正文，包含调薪细节说明。",
            html_body="<html><body><p>HTML版本</p></body></html>",
            attachment_text="附件不应混入正文",
        )
        msg_multi = email.message_from_bytes(raw_multi)
        body_multi = MODULE.extract_body_text(msg_multi)
        self.assertIn("这是纯文本正文", body_multi)
        self.assertNotIn("HTML版本", body_multi)
        self.assertNotIn("附件不应混入正文", body_multi)

        raw_html = build_raw_email(
            subject="HTML邮件",
            sender_name="系统通知",
            sender_addr="noreply@example.com",
            html_body=(
                "<html><head><style>.a{color:red}</style><script>alert(1)</script></head>"
                "<body><h1>薪酬调整</h1><p>第一段内容&nbsp;&amp;&nbsp;第二段</p></body></html>"
            ),
        )
        msg_html = email.message_from_bytes(raw_html)
        body_html = MODULE.extract_body_text(msg_html)
        self.assertIn("薪酬调整", body_html)
        self.assertIn("第一段内容", body_html)
        self.assertNotIn("alert(1)", body_html)
        self.assertNotIn("color:red", body_html)

        excerpt, truncated = MODULE.truncate_text("一二三四五六七八九十", 6)
        self.assertTrue(truncated)
        self.assertEqual(excerpt, "一二三...")

    def test_list_folders_json_and_md_output(self) -> None:
        sent_raw = encode_mutf7("已发送")
        archive_raw = encode_mutf7("历史归档")
        fake_imap = FakeIMAP4SSL(
            folders=[
                b'(\\HasNoChildren) "/" "INBOX"',
                f'(\\HasNoChildren \\Sent) "/" "{sent_raw}"'.encode("ascii"),
                f'(\\Noselect \\HasChildren) "/" "{archive_raw}"'.encode("ascii"),
            ],
            mailboxes={},
        )

        stdout_json = io.StringIO()
        with (
            patch.dict(MODULE.os.environ, {"SOIA_IMAP_PASSWORD": "placeholder-code"}, clear=True),
            patch.object(MODULE.imaplib, "IMAP4_SSL", return_value=fake_imap),
            redirect_stdout(stdout_json),
        ):
            rc = MODULE.main(
                [
                    "--host",
                    "imap.example.com",
                    "--user",
                    "user@example.com",
                    "--list-folders",
                    "--format",
                    "json",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertTrue(fake_imap.logged_out)
        data = json.loads(stdout_json.getvalue())
        self.assertEqual(data["mode"], "list-folders")
        self.assertTrue(data["readonly"])
        self.assertEqual([f["name"] for f in data["folders"]], ["INBOX", "已发送", "历史归档"])
        self.assertFalse(data["folders"][2]["selectable"])

        stdout_md = io.StringIO()
        with (
            patch.dict(MODULE.os.environ, {"SOIA_IMAP_PASSWORD": "placeholder-code"}, clear=True),
            patch.object(MODULE.imaplib, "IMAP4_SSL", return_value=fake_imap),
            redirect_stdout(stdout_md),
        ):
            rc_md = MODULE.main(
                [
                    "--host",
                    "imap.example.com",
                    "--user",
                    "user@example.com",
                    "--list-folders",
                    "--format",
                    "md",
                ]
            )
        self.assertEqual(rc_md, 0)
        md_out = stdout_md.getvalue()
        self.assertIn("# IMAP 文件夹列表", md_out)
        self.assertIn("已发送", md_out)

    def test_search_readonly_filters_chinese_query_dates_and_body_excerpt(self) -> None:
        sent_raw = encode_mutf7("已发送")
        msg1 = build_raw_email(
            subject="2024年入职欢迎",
            sender_name="人事部",
            sender_addr="hr@example.com",
            date_header="Mon, 15 Jan 2024 09:00:00 +0800",
            message_id="<m1@example.com>",
            plain_body="欢迎加入团队。",
        )
        msg2 = build_raw_email(
            subject="2025年春季沟通纪要",
            sender_name="人事部",
            sender_addr="hr@example.com",
            date_header="Thu, 20 Mar 2025 14:30:00 +0800",
            message_id="<m2@example.com>",
            plain_body="本次沟通确认您的年度调薪方案将于下月生效，具体比例见附件说明。",
            body_charset="gbk",
            header_charset="gbk",
        )
        msg3 = build_raw_email(
            subject="2025年年度调薪确认函",
            sender_name="财务部",
            sender_addr="finance@example.com",
            date_header="Fri, 21 Mar 2025 16:00:00 +0800",
            message_id="<m3@example.com>",
            plain_body="财务侧已同步调整。",
        )
        fake_imap = FakeIMAP4SSL(
            folders=[
                b'(\\HasNoChildren) "/" "INBOX"',
                f'(\\HasNoChildren \\Sent) "/" "{sent_raw}"'.encode("ascii"),
                b'(\\Noselect) "/" "VirtualRoot"',
            ],
            mailboxes={
                "INBOX": {b"1": msg1, b"2": msg2, b"3": msg3},
                sent_raw: {},
            },
        )

        stdout = io.StringIO()
        with (
            patch.dict(MODULE.os.environ, {"SOIA_IMAP_PASSWORD": "placeholder-code"}, clear=True),
            patch.object(MODULE.imaplib, "IMAP4_SSL", return_value=fake_imap),
            redirect_stdout(stdout),
        ):
            rc = MODULE.main(
                [
                    "--host",
                    "imap.example.com",
                    "--user",
                    "user@example.com",
                    "--all-folders",
                    "--from",
                    "hr@example.com",
                    "--query",
                    "调薪",
                    "--since",
                    "2025-01-01",
                    "--before",
                    "2026-01-01",
                    "--include-body",
                    "--body-max-chars",
                    "16",
                    "--format",
                    "json",
                ]
            )

        self.assertEqual(rc, 0)
        # Strict read-only assertions
        self.assertTrue(fake_imap.select_calls)
        for _folder_name, readonly_flag in fake_imap.select_calls:
            self.assertTrue(readonly_flag)
        self.assertNotIn("VirtualRoot", [name for name, _ in fake_imap.select_calls])
        for _msg_id, fetch_spec in fake_imap.fetch_calls:
            self.assertEqual(fetch_spec, "(BODY.PEEK[])")
        # Server SEARCH uses ASCII-only date criteria (no UTF-8 charset)
        self.assertEqual(
            fake_imap.search_calls[0],
            (None, ("SINCE", "01-Jan-2025", "BEFORE", "01-Jan-2026")),
        )

        payload = json.loads(stdout.getvalue())
        self.assertTrue(payload["readonly"])
        self.assertEqual(payload["total_matched"], 1)
        matched = payload["messages"][0]
        self.assertEqual(matched["message_id"], "<m2@example.com>")
        self.assertEqual(matched["subject"], "2025年春季沟通纪要")
        self.assertTrue(matched["body_truncated"])
        self.assertTrue(matched["body_excerpt"].endswith("..."))
        self.assertLessEqual(len(matched["body_excerpt"]), 16)

    def test_search_markdown_output_and_chinese_folder_resolution(self) -> None:
        sent_raw = encode_mutf7("已发送")
        msg = build_raw_email(
            subject="项目复盘记录",
            sender_name="示例用户",
            sender_addr="user@example.com",
            date_header="Tue, 01 Apr 2025 11:00:00 +0800",
            message_id="<m-sent@example.com>",
            plain_body="已发送复盘正文内容。",
        )
        fake_imap = FakeIMAP4SSL(
            folders=[f'(\\HasNoChildren \\Sent) "/" "{sent_raw}"'.encode("ascii")],
            mailboxes={sent_raw: {b"1": msg}},
        )

        stdout = io.StringIO()
        with (
            patch.dict(MODULE.os.environ, {"SOIA_IMAP_PASSWORD": "placeholder-code"}, clear=True),
            patch.object(MODULE.imaplib, "IMAP4_SSL", return_value=fake_imap),
            redirect_stdout(stdout),
        ):
            rc = MODULE.main(
                [
                    "--host",
                    "imap.example.com",
                    "--user",
                    "user@example.com",
                    "--folder",
                    "已发送",
                    "--include-body",
                    "--format",
                    "md",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(fake_imap.select_calls, [(sent_raw, True)])
        md_out = stdout.getvalue()
        self.assertIn("# IMAP 邮件检索结果（命中 1 封）", md_out)
        self.assertIn("项目复盘记录", md_out)
        self.assertIn("> 已发送复盘正文内容。", md_out)

    def test_missing_credentials_returns_clear_error(self) -> None:
        stderr = io.StringIO()
        with (
            patch.dict(MODULE.os.environ, {}, clear=True),
            redirect_stderr(stderr),
        ):
            rc = MODULE.main(
                [
                    "--host",
                    "imap.example.com",
                    "--user",
                    "user@example.com",
                    "--list-folders",
                ]
            )

        self.assertEqual(rc, 2)
        self.assertIn("SOIA_IMAP_PASSWORD", stderr.getvalue())
        self.assertIn("--keychain-service", stderr.getvalue())

    def test_keychain_credential_fallback_never_echoes_secret(self) -> None:
        fake_imap = FakeIMAP4SSL(
            folders=[b'(\\HasNoChildren) "/" "INBOX"'],
            mailboxes={},
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        sentinel_secret = "keychain-only-placeholder"

        with (
            patch.dict(MODULE.os.environ, {}, clear=True),
            patch.object(
                MODULE.subprocess,
                "run",
                return_value=CompletedProcess(
                    ["security", "find-generic-password"],
                    0,
                    stdout=f"{sentinel_secret}\n",
                    stderr="",
                ),
            ) as mock_run,
            patch.object(MODULE.imaplib, "IMAP4_SSL", return_value=fake_imap),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            rc = MODULE.main(
                [
                    "--host",
                    "imap.example.com",
                    "--user",
                    "user@example.com",
                    "--keychain-service",
                    "soia-imap-test",
                    "--list-folders",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(fake_imap.logged_in, ("user@example.com", sentinel_secret))
        self.assertEqual(
            mock_run.call_args.args[0],
            ["security", "find-generic-password", "-s", "soia-imap-test", "-a", "user@example.com", "-w"],
        )
        self.assertNotIn(sentinel_secret, stdout.getvalue())
        self.assertNotIn(sentinel_secret, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
