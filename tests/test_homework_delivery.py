# ABOUTME: Exercises durable homework delivery through the gatherer's real main path.
# ABOUTME: Uses synthetic source pages and local HTTP responses without external calls.

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import edookit
import gather_updates
import homework_delivery as homework


INBOX = """
<div class="item assignment"
 onclick='window.location.href="/assignments/detail?assignment=123"'>
 <div class="object-name">DÚ</div>
 <div class="creator">Synthetic teacher</div>
 <div class="time">10. 12. 2026, 09:00</div>
</div>
"""
DETAIL = """
<span class="detail-object-name">DÚ</span>
<div class="ft_row"><span class="ft_c1">Instructions:</span>
 <div class="rich_content"><p>Přečti si zadanou stránku.</p>
 <p>Potom napiš větu.
Nepřekládat.</p></div></div>
<div class="ft_row"><span class="ft_c1">Deadline:</span>
 <span class="ft_c2">to 11. 12., 23:59</span></div>
<div class="ft_row"><span class="ft_c1">Course:</span>
 <span class="ft_c2"><a>Čj - Český jazyk</a>
 <span class="link_info">I.B, Synthetic recipient</span></span></div>
"""


class HomeworkMainTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix=".homework-test-", dir=".")
        self.addCleanup(self.directory.cleanup)
        self.directory_path = Path(self.directory.name)
        self.cookies_file = str(self.directory_path / "cookies.json")
        self.outbox = self.directory_path / "homework-outbox.json"
        self.cookies = {"seen_items": {"/messages/detail?message=8": "2026-12-10T08:00:00+01:00"}}
        self.at = datetime(2026, 12, 10, 10, tzinfo=homework.PRAGUE)
        self.env = {"HOMEWORK_WEBHOOK_URL": "http://renderer.test:8071/school/" + "s" * 43}
        self.config = {"smtp_host": "smtp.test", "target_language": "English"}
        self.inbox = INBOX
        self.detail = DETAIL
        self.broker_error = None
        self.published = []
        self.saves = []
        self.before_email = None

        stack = ExitStack()
        self.addCleanup(stack.close)
        self.stdout, self.stderr = io.StringIO(), io.StringIO()
        stack.enter_context(patch("tempfile.tempdir", str(self.directory_path.resolve())))
        stack.enter_context(redirect_stdout(self.stdout))
        stack.enter_context(redirect_stderr(self.stderr))
        stack.enter_context(patch.dict(os.environ, self.env, clear=True))
        stack.enter_context(patch("homework_delivery.now", side_effect=lambda: self.at))
        stack.enter_context(patch("gather_updates._now_in_prague", side_effect=lambda: self.at))
        stack.enter_context(patch("gather_updates.load_config", side_effect=lambda: dict(self.config)))
        stack.enter_context(patch("gather_updates.load_cookies", side_effect=lambda path: deepcopy(self.cookies)))
        self.keepalive = stack.enter_context(patch("gather_updates.keepalive"))
        self.fetch = stack.enter_context(patch("gather_updates.fetch_page", side_effect=self.page))
        stack.enter_context(patch("gather_updates.fetch_upcoming_events", return_value=[]))
        stack.enter_context(patch("gather_updates.translate_text", return_value="Translated email only"))
        stack.enter_context(patch("gather_updates.check_llm_config"))
        stack.enter_context(patch("gather_updates._send_alert_email"))
        self.email = stack.enter_context(patch("gather_updates.send_email", side_effect=self.send_email))
        stack.enter_context(patch("gather_updates.save_cookies", side_effect=self.save_cookies))
        self.transport = stack.enter_context(patch("homework_delivery.transport", side_effect=self.publish))

    def page(self, url, *args):
        if url.endswith("/overview/updates"):
            return self.inbox
        if "/assignments/detail?" in url:
            return self.detail
        if url == edookit.BASE_URL + "/":
            return ""
        self.fail(f"Unexpected source call: {url}")

    def publish(self, config, messages, timeout):
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 15)
        self.published.extend(deepcopy(messages))
        return ([] if self.broker_error else [message["id"] for message in messages],
                self.broker_error)

    def send_email(self, *args):
        if self.before_email:
            self.before_email()

    def save_cookies(self, cookies, path):
        self.cookies = deepcopy(cookies)
        self.saves.append(deepcopy(cookies))

    def run_main(self, *args):
        try:
            gather_updates.main([self.cookies_file, *args])
        except SystemExit as exc:
            return exc.code
        return 0

    def state(self):
        return json.loads(self.outbox.read_text())

    def packets(self):
        return [message["payload"] for message in self.published if message["id"] != "status"]

    def status(self):
        return [message["payload"] for message in self.published if message["id"] == "status"][-1]

    def test_absent_or_empty_host_preserves_email_and_creates_no_state(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                os.environ.clear()
                if value is not None:
                    os.environ["HOMEWORK_WEBHOOK_URL"] = value
                os.environ["HOMEWORK_TIMEOUT"] = "invalid-but-disabled"
                self.cookies["seen_items"].pop("/assignments/detail?assignment=123", None)
                self.assertEqual(self.run_main(), 0)
                self.assertIn("/assignments/detail?assignment=123", self.cookies["seen_items"])
                self.assertEqual(list(self.directory_path.iterdir()), [])
        self.assertEqual(self.email.call_count, 3)
        self.transport.assert_not_called()
        self.assertEqual(self.stderr.getvalue(), "")

    def test_outbox_precedes_email_and_failed_webhook_retries_on_no_new_items(self):
        def verify_durable_original():
            packet = self.state()["assignments"]["123"]["packet"]
            self.assertEqual(packet["instructions"], [
                "Přečti si zadanou stránku.", "Potom napiš větu.\nNepřekládat.",
            ])
            self.assertEqual(packet["course"], "Čj")
            self.assertNotIn("Synthetic", json.dumps(packet))
            self.assertNotIn("Translated", json.dumps(packet))
            self.assertEqual(self.saves, [])

        self.before_email = verify_durable_original
        self.broker_error = "homework-unavailable"
        self.assertEqual(self.run_main(), 1)
        original = self.packets()[0]
        self.assertIn("123", self.state()["assignments"])
        self.assertEqual(self.state()["receipts"], {})
        self.assertIn("/assignments/detail?assignment=123", self.cookies["seen_items"])
        self.assertEqual(self.status()["state"], "error")
        self.assertEqual(self.status()["outbox_pending"], 1)
        self.assertEqual(self.status()["source_checked_at"], self.at.isoformat())
        self.assertIn("homework-unavailable", self.stderr.getvalue())

        self.broker_error = None
        self.at += timedelta(hours=1)
        self.fetch.reset_mock()
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.email.call_count, 1)
        self.assertEqual(self.packets(), [original, original])
        self.assertEqual(self.state()["assignments"], {})
        self.assertIn("123", self.state()["receipts"])
        self.assertEqual(self.status()["state"], "ok")
        self.assertEqual(self.status()["outbox_pending"], 0)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertTrue(self.fetch.call_args.args[0].endswith("/overview/updates"))

    def test_email_failure_does_not_prevent_homework_or_refresh_acknowledged_packet(self):
        self.email.side_effect = RuntimeError("synthetic SMTP failure")
        self.assertEqual(self.run_main(), 1)
        original = self.packets()[0]
        self.assertEqual(self.state()["assignments"], {})
        self.assertEqual(self.state()["receipts"]["123"], {
            "packet_id": original["packet_id"],
            "display_expires_at": original["display_expires_at"],
        })
        self.assertNotIn("instructions", self.outbox.read_text())
        self.assertNotIn("Přečti", self.outbox.read_text())
        self.assertNotIn("/assignments/detail?assignment=123", self.cookies["seen_items"])
        self.assertEqual(self.status()["source_checked_at"], self.at.isoformat())
        self.assertIn("collector-failed", self.status()["error"])
        self.assertIn("email failed: synthetic SMTP failure", self.stderr.getvalue())

        self.at += timedelta(hours=1)
        self.email.side_effect = None
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.email.call_count, 2)
        self.assertEqual(self.packets(), [original])
        self.assertEqual(self.state()["assignments"], {})
        self.assertEqual(self.state()["receipts"]["123"]["packet_id"], original["packet_id"])
        self.assertIn("/assignments/detail?assignment=123", self.cookies["seen_items"])

    def test_oldest_pending_at_survives_new_items_and_retry_then_clears_after_receipt(self):
        source = INBOX.replace("10. 12. 2026", "24. 10. 2026")
        self.detail = DETAIL.replace("to 11. 12., 23:59", "to 25. 10., 23:59")
        self.inbox = source.replace("assignment=123", "assignment=124")
        self.at = datetime(2026, 10, 25, 2, 50, tzinfo=homework.PRAGUE, fold=0)
        self.broker_error = "homework-unavailable"
        self.assertEqual(self.run_main(), 1)
        original = self.state()["assignments"]["124"]["packet"]
        oldest = original["discovered_at"]
        self.assertEqual(self.status()["oldest_pending_at"], oldest)

        self.at = datetime(2026, 10, 25, 2, 10, tzinfo=homework.PRAGUE, fold=1)
        self.inbox = source
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.status()["outbox_pending"], 2)
        self.assertEqual(self.status()["oldest_pending_at"], oldest)
        self.assertEqual(self.state()["assignments"]["124"]["packet"], original)

        self.at = datetime(2026, 10, 25, 3, 10, tzinfo=homework.PRAGUE)
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.status()["oldest_pending_at"], oldest)
        self.assertEqual(self.email.call_count, 2)
        self.assertEqual(self.state()["assignments"]["124"]["packet"], original)

        self.broker_error = None
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.status()["outbox_pending"], 0)
        self.assertIsNone(self.status()["oldest_pending_at"])
        self.assertEqual(len(self.state()["receipts"]), 2)
        self.assertIn("homework-unavailable", self.stderr.getvalue())

    def test_outbox_enqueue_disk_error_sends_email_but_withholds_seen_assignment(self):
        save = homework.atomic_save
        writes = 0

        def fail_packet_write(path, state):
            nonlocal writes
            writes += 1
            if writes == 2:
                raise OSError("synthetic private disk detail")
            save(path, state)

        with patch("homework_delivery.atomic_save", side_effect=fail_packet_write):
            self.assertEqual(self.run_main(), 1)
        self.email.assert_called_once()
        self.assertNotIn("/assignments/detail?assignment=123", self.cookies["seen_items"])
        self.assertEqual(self.state()["assignments"], {})
        self.assertEqual(self.packets(), [])
        self.assertEqual(self.status()["outbox_pending"], 0)
        self.assertIn("homework-outbox-write-failed", self.status()["error"])
        self.assertNotIn("synthetic private", self.stderr.getvalue())
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.packets()), 1)
        self.assertIn("/assignments/detail?assignment=123", self.cookies["seen_items"])

    def test_ack_disk_error_retries_original_even_after_email_advances(self):
        save = homework.atomic_save
        writes = 0

        def fail_ack_write(path, state):
            nonlocal writes
            writes += 1
            if writes == 3:
                raise OSError("synthetic disk failure")
            save(path, state)

        with patch("homework_delivery.atomic_save", side_effect=fail_ack_write):
            self.assertEqual(self.run_main(), 1)
        original = self.packets()[0]
        self.assertIn("123", self.state()["assignments"])
        self.assertEqual(self.state()["receipts"], {})
        self.assertEqual(self.status()["outbox_pending"], 1)
        self.assertIn("homework-outbox-write-failed", self.stderr.getvalue())
        self.at += timedelta(hours=1)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.packets(), [original, original])
        self.assertEqual(self.state()["assignments"], {})
        self.assertIn("123", self.state()["receipts"])
        self.assertEqual(self.email.call_count, 1)

    def test_partial_receipts_persist_only_confirmed_packets_and_retry_remainder(self):
        self.inbox += INBOX.replace("assignment=123", "assignment=124")

        def partial_publish(config, messages, timeout):
            self.published.extend(deepcopy(messages))
            if messages[0]["id"] != "status":
                return ["123"], "homework-delivery-failed"
            return ["status"], None

        self.transport.side_effect = partial_publish
        self.assertEqual(self.run_main(), 1)
        self.assertNotIn("123", self.state()["assignments"])
        self.assertIn("123", self.state()["receipts"])
        self.assertIn("124", self.state()["assignments"])
        self.assertNotIn("124", self.state()["receipts"])
        self.assertEqual(self.status()["outbox_pending"], 1)
        self.transport.side_effect = self.publish
        self.assertEqual(self.run_main(), 0)
        self.assertEqual([packet["assignment_id"] for packet in self.packets()], ["123", "124", "124"])
        self.assertEqual(self.email.call_count, 1)
        self.assertIn("homework-delivery-failed", self.stderr.getvalue())

    def test_email_ledger_disk_failure_cannot_prevent_queued_homework_delivery(self):
        with patch("gather_updates.save_cookies", side_effect=OSError("synthetic ledger disk failure")):
            with self.assertRaisesRegex(OSError, "ledger disk failure"):
                self.run_main()
        self.email.assert_called_once()
        self.assertEqual(self.state()["assignments"], {})
        self.assertIn("123", self.state()["receipts"])
        self.assertEqual(len(self.packets()), 1)
        self.assertEqual(self.status()["state"], "error")
        self.assertIn("collector-failed", self.stderr.getvalue())

    def test_source_error_retries_pending_without_inventing_successful_check(self):
        self.broker_error = "homework-unavailable"
        self.assertEqual(self.run_main(), 1)
        original_check = self.status()["source_checked_at"]
        self.at += timedelta(hours=1)
        self.broker_error = None
        self.keepalive.side_effect = edookit.AuthError("synthetic expired session")
        self.fetch.reset_mock()
        self.assertEqual(self.run_main(), 1)
        self.fetch.assert_not_called()
        self.assertEqual(self.status()["source_checked_at"], original_check)
        self.assertEqual(self.status()["state"], "error")
        self.assertEqual(len(self.packets()), 2)
        self.assertEqual(self.packets()[0], self.packets()[1])
        self.assertIn("synthetic expired session", self.stderr.getvalue())

    def test_expired_outbox_is_discarded_not_republished_or_extended(self):
        self.broker_error = "homework-unavailable"
        self.assertEqual(self.run_main(), 1)
        self.at = datetime(2026, 12, 14, tzinfo=homework.PRAGUE)
        self.broker_error = None
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(len(self.packets()), 1)
        self.assertEqual(self.state()["assignments"], {})
        self.assertEqual(self.status()["outbox_pending"], 0)
        self.assertIsNone(self.status()["oldest_pending_at"])
        self.assertEqual(self.status()["state"], "ok")
        self.assertTrue(all(message["payload"] for message in self.published))
        self.assertIn("homework-unavailable", self.stderr.getvalue())

    def test_receipt_survives_email_retry_then_expires_without_extending_or_republishing(self):
        self.assertEqual(self.run_main(), 0)
        receipt = self.state()["receipts"]["123"]
        expiry = datetime.fromisoformat(receipt["display_expires_at"])
        self.at = expiry - timedelta(seconds=1)
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.state()["receipts"]["123"], receipt)
        self.at = expiry
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.state()["receipts"], {})
        self.assertEqual(self.state()["assignments"], {})
        self.assertEqual(len(self.packets()), 1)
        self.assertEqual(self.status()["outbox_pending"], 0)
        self.assertEqual(self.stderr.getvalue(), "")

    def test_changed_content_can_be_queued_after_receipt_without_resending_original(self):
        self.assertEqual(self.run_main(), 0)
        original = self.packets()[0]
        del self.cookies["seen_items"]["/assignments/detail?assignment=123"]
        self.detail = DETAIL.replace("Přečti si zadanou stránku.", "Napiš dvě věty.")
        self.broker_error = "homework-unavailable"
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.state()["receipts"]["123"]["packet_id"], original["packet_id"])
        pending = self.state()["assignments"]["123"]["packet"]
        self.assertNotEqual(pending["packet_id"], original["packet_id"])
        self.assertEqual(pending["display_expires_at"], original["display_expires_at"])
        self.broker_error = None
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.state()["assignments"], {})
        self.assertEqual(self.state()["receipts"]["123"]["packet_id"], pending["packet_id"])
        self.assertNotIn("instructions", self.outbox.read_text())
        self.assertEqual(self.packets(), [original, pending, pending])
        self.assertIn("homework-unavailable", self.stderr.getvalue())

    def test_invalid_assignment_retains_email_and_ledger_retry_without_inventing_expiry(self):
        for deadline in ("", "to 9. 12., 23:59", "not a deadline"):
            with self.subTest(deadline=deadline):
                self.detail = DETAIL.replace("to 11. 12., 23:59", deadline)
                self.assertEqual(self.run_main(), 1)
                self.assertNotIn("/assignments/detail?assignment=123", self.cookies["seen_items"])
                self.assertEqual(self.state()["assignments"], {})
                self.assertIn("homework-assignment-invalid", self.status()["error"])
        self.assertEqual(self.email.call_count, 3)
        self.assertEqual(self.packets(), [])
        self.assertIn("homework-assignment-invalid", self.stderr.getvalue())

    def test_unrelated_items_can_advance_when_assignment_cannot_be_queued(self):
        self.inbox += """
        <div class="item evaluation" onclick='window.location.href="/evaluation/detail?evaluationId=42"'>
         <div class="object-name">Hodnocení</div><div class="time">10. 12. 2026, 09:00</div>
        </div>"""
        self.detail = DETAIL.replace("to 11. 12., 23:59", "")
        original_page = self.fetch.side_effect
        self.fetch.side_effect = lambda url, *args: "" if "/evaluation/" in url else original_page(url, *args)
        self.assertEqual(self.run_main(), 1)
        self.assertIn("/evaluation/detail?evaluationId=42", self.cookies["seen_items"])
        self.assertNotIn("/assignments/detail?assignment=123", self.cookies["seen_items"])
        self.assertIn("homework-assignment-invalid", self.stderr.getvalue())

    def test_no_smtp_still_requires_durable_packet_before_seen_advance(self):
        self.config["smtp_host"] = ""
        with patch("homework_delivery.atomic_save", side_effect=OSError("disk full")):
            self.assertEqual(self.run_main(), 1)
        self.email.assert_not_called()
        self.assertNotIn("/assignments/detail?assignment=123", self.cookies["seen_items"])
        self.assertIn("homework-outbox-write-failed", self.stderr.getvalue())

    def test_corrupt_state_is_preserved_and_reported_without_losing_email(self):
        self.outbox.write_text('{"schema": 1, "assignments": {"123": {}}}')
        self.assertEqual(self.run_main(), 1)
        self.email.assert_called_once()
        self.assertNotIn("/assignments/detail?assignment=123", self.cookies["seen_items"])
        self.assertEqual(self.outbox.read_text(), '{"schema": 1, "assignments": {"123": {}}}')
        self.assertEqual(self.status()["outbox_pending"], None)
        self.assertIsNone(self.status()["oldest_pending_at"])
        self.assertEqual(self.status()["state"], "error")
        self.assertEqual(self.status()["source_checked_at"], self.at.isoformat())
        self.assertIn("homework-config-or-outbox-error", self.stderr.getvalue())

    def test_inbox_failure_preserves_last_successful_check_and_retries_outbox(self):
        self.broker_error = "homework-unavailable"
        self.assertEqual(self.run_main(), 1)
        original_check = self.status()["source_checked_at"]
        self.broker_error = None
        self.at += timedelta(hours=1)
        self.inbox = "<title>Přihlašovací</title>"
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.status()["source_checked_at"], original_check)
        self.assertEqual(self.status()["state"], "error")
        self.assertEqual(len(self.packets()), 2)
        self.assertEqual(self.email.call_count, 1)
        self.assertIn("Not authenticated", self.stderr.getvalue())

    def test_empty_inbox_is_success_not_a_homework_tombstone(self):
        self.inbox = ""
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.status()["state"], "ok")
        self.assertEqual(self.status()["source_checked_at"], self.at.isoformat())
        self.assertIsNone(self.status()["oldest_pending_at"])
        self.assertEqual(len(self.published), 1)
        self.assertEqual(self.packets(), [])
        self.email.assert_not_called()
        self.assertEqual(self.stderr.getvalue(), "")

    def test_corrupt_packet_is_not_republished_or_silently_removed(self):
        self.broker_error = "homework-unavailable"
        self.assertEqual(self.run_main(), 1)
        state = self.state()
        del state["assignments"]["123"]["packet"]["title"]
        self.outbox.write_text(json.dumps(state))
        damaged = self.outbox.read_text()
        self.broker_error = None
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.outbox.read_text(), damaged)
        self.assertEqual(len(self.packets()), 1)
        self.assertEqual(len(self.published), 3)
        self.assertEqual(self.status()["outbox_pending"], None)
        self.assertEqual(self.status()["state"], "error")
        self.assertIn("homework-config-or-outbox-error", self.stderr.getvalue())

    def test_course_without_a_subject_link_cannot_publish_recipient_identity(self):
        self.detail = DETAIL.replace(
            "<a>Čj - Český jazyk</a>", "Synthetic class and recipient")
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.packets()[0]["course"], "")
        self.assertNotIn("Synthetic", json.dumps(self.packets()[0]))

    def test_lock_contention_cannot_overwrite_durable_outbox(self):
        publisher = homework.HomeworkPublisher(self.cookies_file)
        try:
            publisher.source_checked()
            original_state = self.outbox.read_text()
            self.assertEqual(self.run_main(), 1)
            self.assertEqual(self.outbox.read_text(), original_state)
            self.email.assert_called_once()
            self.assertEqual(self.status()["outbox_pending"], None)
            self.assertEqual(self.status()["state"], "error")
            self.assertNotIn("/assignments/detail?assignment=123", self.cookies["seen_items"])
            self.assertIn("homework-config-or-outbox-error", self.stderr.getvalue())
        finally:
            publisher.lock.close()

    def test_invalid_webhook_config_is_sanitized_and_does_not_prevent_email(self):
        os.environ["HOMEWORK_WEBHOOK_URL"] = "mqtt://synthetic-user:synthetic-password@broker"
        self.assertEqual(self.run_main(), 1)
        self.email.assert_called_once()
        self.transport.assert_not_called()
        self.assertEqual(list(self.directory_path.iterdir()), [])
        self.assertNotIn("synthetic-password", self.stderr.getvalue())
        self.assertIn("homework-config-or-outbox-error", self.stderr.getvalue())

    def test_preview_modes_never_create_homework_state_or_publish(self):
        for flag in ("--dry-run", "--dry-run-html", "--prompt-for-date"):
            args = [flag, "2026-12-10"] if flag == "--prompt-for-date" else [flag]
            with self.subTest(flag=flag):
                self.assertEqual(self.run_main(*args), 0)
                self.assertEqual(list(self.directory_path.iterdir()), [])
        self.transport.assert_not_called()
        self.email.assert_not_called()
        self.assertEqual(self.saves, [])

    def test_producer_outbox_path_is_configurable(self):
        os.environ["HOMEWORK_OUTBOX_FILE"] = str(self.directory_path / "homework-state.json")
        self.assertEqual(self.run_main(), 0)
        self.assertFalse(self.outbox.exists())
        self.assertTrue((self.directory_path / "homework-state.json").is_file())


class AssignmentContentParserTests(unittest.TestCase):
    def instructions(self, content):
        html = (
            '<div class="ft_row"><span class="ft_c1">Instructions:</span>'
            f'<div class="rich_content">{content}</div></div>'
        )
        normal = edookit.parse_detail_page(html)
        literal = edookit.parse_detail_page(html, include_assignment_content=True)
        self.assertEqual(literal["description"], normal["description"])
        self.assertNotIn("paragraphs", normal)
        return literal["paragraphs"]

    def test_inline_emphasis_preserves_spaces_between_text_nodes(self):
        self.assertEqual(
            self.instructions("<p>Přečti si <strong>stranu5</strong> a <em>cvičení 2</em>.</p>"),
            ["Přečti si stranu5 a cvičení 2."],
        )

    def test_explicit_breaks_keep_calculations_separate_in_one_paragraph(self):
        for content in ("<p>12+3<br/>4+5<br>6-1</p>", "12+3<br/>4+5<br>6-1"):
            with self.subTest(content=content):
                self.assertEqual(self.instructions(content), ["12+3\n4+5\n6-1"])

    def test_inline_punctuation_does_not_gain_or_lose_spaces(self):
        self.assertEqual(
            self.instructions('<p>„<strong>Ahoj</strong>,“ napiš (<em>prosím</em>).</p>'),
            ["„Ahoj,“ napiš (prosím)."],
        )

    def test_multiline_paragraphs_preserve_internal_whitespace_and_boundaries(self):
        self.assertEqual(
            self.instructions(
                "<p>První řádek\n  druhý <strong>řádek</strong>.\nTřetí.</p>"
                "<p>Další <i>odstavec</i>!</p>"
            ),
            ["První řádek\n  druhý řádek.\nTřetí.", "Další odstavec!"],
        )


class DeadlineTests(unittest.TestCase):
    def test_school_year_normalization_and_explicit_years(self):
        cases = [
            ("2026-12-10", "to 5. 1., 15:30", "2027-01-05"),
            ("2027-01-10", "to 5. 7., 15:30", "2027-07-05"),
            ("2026-07-01", "to 31. 8., 15:30", "2026-08-31"),
            ("2026-08-01", "to 5. 8., 15:30", "2026-08-05"),
            ("2026-08-31", "to 31. 8., 15:30", "2026-08-31"),
            ("2026-09-01", "to 1. 9., 15:30", "2026-09-01"),
            ("2026-09-01", "to 31. 8., 15:30", "2027-08-31"),
            ("2026-07-01", "to 5. 7., 15:30", "2026-07-05"),
            ("2026-12-10", "to 5. 1. 2028, 15:30", "2028-01-05"),
            ("2026-08-31", "to 1. 9. 2026, 15:30", "2026-09-01"),
        ]
        for posted, text, expected in cases:
            with self.subTest(text=text, posted=posted):
                due, expiry = homework.deadline_times(
                    text, datetime.fromisoformat(posted).replace(tzinfo=homework.PRAGUE))
                self.assertEqual(due.date().isoformat(), expected)
                self.assertEqual((due.hour, due.minute, due.second), (15, 30, 0))
                self.assertEqual(expiry - due, timedelta(minutes=1))

    def test_rejects_deadlines_outside_posting_school_year_or_before_posting(self):
        for posted, text in [
            ("2026-12-10T10:00", "to 1. 9., 23:59"),
            ("2026-08-31T10:00", "to 1. 9., 23:59"),
            ("2026-08-31T10:00", "to 5. 1., 23:59"),
            ("2026-12-10T10:00", "to 10. 12., 09:59"),
            ("2026-12-10T10:00", "to 10. 12. 2025, 23:59"),
            ("2026-12-10T10:00", "to 29. 2., 23:59"),
            ("2026-03-01T10:00", "to 29. 3., 02:30"),
            ("2026-10-01T10:00", "to 25. 10., 02:30"),
        ]:
            with self.subTest(posted=posted, text=text):
                with self.assertRaises(ValueError):
                    homework.deadline_times(text, datetime.fromisoformat(posted).replace(tzinfo=homework.PRAGUE))

    def test_friday_last_minute_remains_visible_through_sunday_including_dst(self):
        cases = [
            ("2026-12-10", "to 11. 12., 23:59", "2026-12-14T00:00:00+01:00"),
            ("2026-03-26", "to 27. 3., 23:59", "2026-03-30T00:00:00+02:00"),
            ("2026-10-22", "to 23. 10., 23:59", "2026-10-26T00:00:00+01:00"),
            ("2026-12-10", "to 11. 12., 15:00", "2026-12-11T15:01:00+01:00"),
            ("2026-12-10", "to 12. 12., 23:59", "2026-12-13T00:00:00+01:00"),
            ("2026-12-10", "to 13. 12., 23:59", "2026-12-14T00:00:00+01:00"),
        ]
        for posted, text, expected in cases:
            with self.subTest(text=text):
                _, expiry = homework.deadline_times(
                    text, datetime.fromisoformat(posted).replace(tzinfo=homework.PRAGUE))
                self.assertEqual(expiry.isoformat(), expected)


class WebhookTransportTests(unittest.TestCase):
    def setUp(self):
        self.at = datetime(2026, 12, 10, 10, tzinfo=timezone.utc)
        self.config = homework.webhook_config({
            "HOMEWORK_WEBHOOK_URL": "http://renderer.test:8071/school/" + "s" * 43,
        })
        self.messages = [{
            "id": "123", "kind": "assignment",
            "payload": {"instructions": ["Přečti si."]},
            "expires_at": (self.at + timedelta(seconds=2, microseconds=1)).isoformat(),
        }]

    def server(self, status=200, body=b'{"accepted":true}', fail_after=None):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append((
                    self.path, self.headers,
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                ))
                code = 503 if fail_after is not None and len(requests) > fail_after else status
                self.send_response(code)
                self.send_header("Location", "/redirect-target")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.config["url"] = f"http://127.0.0.1:{server.server_port}/school/" + "s" * 43
        return requests

    def test_real_http_posts_original_json_without_additional_authentication(self):
        requests = self.server()
        with patch("homework_delivery.now", return_value=self.at):
            self.assertEqual(homework.publish_batch(self.config, self.messages), (["123"], None))
        path, headers, body = requests[0]
        self.assertEqual(path, "/school/" + "s" * 43)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertIsNone(headers["Authorization"])
        self.assertEqual(body, {
            "schema": 1, "kind": "assignment", "payload": self.messages[0]["payload"],
        })

    def test_rejections_redirects_and_missing_receipts_are_not_acknowledged(self):
        for status, body in [(503, b'{}'), (302, b'{}'), (200, b'{}'),
                             (200, b'{"accepted":false}'), (200, b'not JSON')]:
            with self.subTest(status=status, body=body):
                requests = self.server(status, body)
                with patch("homework_delivery.now", return_value=self.at):
                    acked, error = homework.publish_batch(self.config, self.messages)
                self.assertEqual(acked, [])
                self.assertIsNotNone(error)
                self.assertEqual(len(requests), 1)

    def test_partial_delivery_retains_confirmed_receipts(self):
        self.server(fail_after=1)
        with patch("homework_delivery.now", return_value=self.at):
            acked, error = homework.publish_batch(
                self.config, self.messages + [dict(self.messages[0], id="124")])
        self.assertEqual(acked, ["123"])
        self.assertIsNotNone(error)

    def test_expired_packet_is_not_posted(self):
        requests = self.server()
        with patch("homework_delivery.now", return_value=self.at + timedelta(seconds=3)):
            self.assertEqual(homework.publish_batch(self.config, self.messages), (["123"], None))
        self.assertEqual(requests, [])

    def test_worker_deadline_includes_dns_and_http_without_private_url_in_argv(self):
        with patch("homework_delivery.subprocess.run", side_effect=subprocess.TimeoutExpired("synthetic", 15)) as run:
            self.assertEqual(homework.transport(self.config, self.messages, 15), ([], "homework-unavailable"))
        self.assertEqual(run.call_args.kwargs["timeout"], 15)
        self.assertNotIn(self.config["url"], str(run.call_args.args))
        self.assertIn(self.config["url"], run.call_args.kwargs["input"])
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_invalid_urls_and_timeouts_are_rejected(self):
        invalid = [
            {"HOMEWORK_WEBHOOK_URL": "mqtt://broker"},
            {"HOMEWORK_WEBHOOK_URL": "http://user:password@broker/school/" + "s" * 43},
            {"HOMEWORK_WEBHOOK_URL": self.config["url"] + "?secret=no"},
            {"HOMEWORK_WEBHOOK_URL": self.config["url"] + "#fragment"},
            {"HOMEWORK_WEBHOOK_URL": self.config["url"].replace(":8071", ":0")},
            {"HOMEWORK_WEBHOOK_URL": self.config["url"].replace(":8071", ":65536")},
            {"HOMEWORK_WEBHOOK_URL": "http://bad\nhost/school/" + "s" * 43},
            {"HOMEWORK_WEBHOOK_URL": "http://broker/school/short"},
            {"HOMEWORK_TIMEOUT": "nan"}, {"HOMEWORK_TIMEOUT": "0"},
            {"HOMEWORK_TIMEOUT": "121"},
        ]
        for settings in invalid:
            with self.subTest(settings=settings):
                with self.assertRaises(ValueError):
                    homework.webhook_config({"HOMEWORK_WEBHOOK_URL": self.config["url"], **settings})


class AtomicOutboxTests(unittest.TestCase):
    def test_atomic_replace_failure_preserves_previous_durable_state_and_cleans_scratch(self):
        with tempfile.TemporaryDirectory(prefix=".homework-test-", dir=".") as directory:
            path = Path(directory) / "outbox.json"
            homework.atomic_save(path, {"original": True})
            with patch("homework_delivery.os.replace", side_effect=OSError("synthetic disk failure")):
                with self.assertRaises(OSError):
                    homework.atomic_save(path, {"replacement": True})
            self.assertEqual(json.loads(path.read_text()), {"original": True})
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
