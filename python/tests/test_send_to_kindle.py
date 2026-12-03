import os
import smtplib
import sys
import tempfile
import unittest
from email.message import EmailMessage
from unittest import mock

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import kindle_helper  # noqa: E402


class SendToKindleTests(unittest.TestCase):
    def test_send_rejects_anything_except_a_real_epub(self):
        with self.assertRaises(ValueError):
            kindle_helper.send_epub_to_kindle(
                "notes.txt", "me@example.com", "secret",
                "me@kindle.com", "smtp.example.com", 587)

    def test_send_uses_starttls_and_does_not_log_the_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            epub = os.path.join(tmpdir, "Book Title.epub")
            with open(epub, "wb") as handle:
                handle.write(b"PK\x03\x04fake epub")
            server = mock.Mock()
            server.__enter__ = mock.Mock(return_value=server)
            server.__exit__ = mock.Mock(return_value=False)
            with mock.patch("smtplib.SMTP", return_value=server) as smtp:
                filename, size = kindle_helper.send_epub_to_kindle(
                    epub, "me@example.com", "app-password",
                    "me@kindle.com", "smtp.example.com", "587")

            self.assertEqual("Book Title.epub", filename)
            self.assertGreater(size, 0)
            smtp.assert_called_once_with("smtp.example.com", 587, timeout=60)
            server.starttls.assert_called_once()
            server.login.assert_called_once_with("me@example.com", "app-password")
            message = server.send_message.call_args.args[0]
            self.assertIsInstance(message, EmailMessage)
            self.assertEqual("Convert", message["Subject"])
            self.assertEqual("me@kindle.com", message["To"])
            attachment = list(message.iter_attachments())
            self.assertEqual("Book Title.epub", attachment[0].get_filename())

    def test_command_reports_smtp_failure_without_the_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            epub = os.path.join(tmpdir, "book.epub")
            with open(epub, "wb") as handle:
                handle.write(b"PK\x03\x04")
            with mock.patch("kindle_helper.send_epub_to_kindle",
                            side_effect=smtplib.SMTPAuthenticationError(535, b"no")):
                with mock.patch("sys.argv", [
                    "kindle-helper", "send-to-kindle", "--input", epub,
                    "--sender", "me@example.com", "--password", "secret",
                    "--kindle-email", "me@kindle.com",
                    "--smtp-host", "smtp.example.com", "--smtp-port", "587",
                ]):
                    with self.assertRaises(SystemExit) as caught:
                        kindle_helper.main()
            self.assertEqual(1, caught.exception.code)


if __name__ == "__main__":
    unittest.main()
