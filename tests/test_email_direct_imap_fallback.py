from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

_TMP = Path(tempfile.mkdtemp(prefix="qoder-email-direct-imap-"))
os.environ["HERMES_EMAIL_WATCHDOG_STATE_ROOT"] = str(_TMP)
os.environ.pop("EMAIL_WATCHDOG_CONFIG", None)

import email_watch  # noqa: E402


ACCOUNT = {
    "id": "gmail",
    "label": "Gmail",
    "name": "Gmail",
    "email": "user@example.test",
    "direct_imap": True,
    "himalaya_config": "/tmp/config_gmail.toml",
    "himalaya_account": "gmail",
}


class _RaisingSession:
    def __init__(self, exc):
        self.exc = exc

    def list_recent(self, size):
        raise self.exc


class DirectImapTransientFallbackTests(unittest.TestCase):
    def test_transport_classifier(self):
        for text in (
            "ImapSessionError('[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol')",
            "connection reset by peer",
            "timed out",
            "connection refused",
            "tls handshake eof",
            "stream error",
        ):
            self.assertTrue(email_watch._is_transient_direct_imap_error(RuntimeError(text)), text)
        for text in (
            "mailbox parse failure: unknown envelope format",
            "search failed: BAD",
            "invalid uid",
            "",
        ):
            self.assertFalse(email_watch._is_transient_direct_imap_error(RuntimeError(text)), text)

    def test_transient_direct_imap_failure_skips_himalaya_fallback(self):
        exc = RuntimeError(
            "ImapSessionError('[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1029)')"
        )
        with patch.object(email_watch, "_imap_session_for", return_value=_RaisingSession(exc)), \
             patch.object(email_watch, "list_himalaya_backfill",
                          side_effect=AssertionError("himalaya fallback must not run on transient transport errors")):
            with self.assertRaises(RuntimeError) as ctx:
                email_watch.check_account(ACCOUNT)
        self.assertIn("UNEXPECTED_EOF", str(ctx.exception))

    def test_non_transient_direct_imap_failure_still_falls_back(self):
        exc = RuntimeError("mailbox parse failure: unknown envelope format")
        with patch.object(email_watch, "_imap_session_for", return_value=_RaisingSession(exc)), \
             patch.object(email_watch, "list_himalaya_backfill", return_value=[]) as fallback:
            alerts = email_watch.check_account(ACCOUNT)
        self.assertEqual(alerts, [])
        fallback.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
