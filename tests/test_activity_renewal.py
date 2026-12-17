"""Local activity credentials are rotated by the appliance, never by a client."""
import datetime
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

from dashboard import activity_renewal as renewal
from test_dashboard import load_dashboard, ROOT


def expiry(days):
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)).isoformat()


class ActivityRenewalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "config/secrets/t3-activity.env"
        self.path.parent.mkdir(parents=True, mode=0o700)
        self.settings = dict(T3_ACTIVITY_URL=renewal.LOCAL_URL, T3_ACTIVITY_TOKEN="old",
                             T3_ACTIVITY_AUTO_RENEW="1", T3_ACTIVITY_ENVIRONMENT_ID="id",
                             T3_ACTIVITY_ENVIRONMENT="Local T3")
        self.original = "# Owner settings\n" + "".join(f"{k}={v}\n" for k, v in self.settings.items())
        self.path.write_text(self.original)
        self.path.chmod(0o600)
        self.verify = mock.Mock()
        self.issued = dict(token="fresh", expiresAt=expiry(30), scopes=["orchestration:read"])
        patch = mock.patch.object(renewal.subprocess, "run")
        self.run = patch.start()
        self.addCleanup(patch.stop)
        self.run.return_value.stdout = json.dumps(self.issued)

    def rotate(self, token="old"):
        return renewal.renew(self.root, "/bin/t3", token, self.verify)

    def test_initial_rotation_restart_and_next_window(self):
        self.assertEqual(self.rotate(), "fresh")
        self.assertEqual(self.verify.call_args_list, [mock.call("old", allow_expired=True),
                                                     mock.call("fresh", allow_expired=False)])
        self.assertEqual(self.run.call_args.args[0], [
            "/bin/t3", "auth", "session", "issue", "--base-dir", str(self.root / "agents/t3code"),
            "--scope", "orchestration:read", "--ttl", "30d", "--label", "Gravedecay activity", "--json"])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.read_text(), self.original.replace("=old", "=fresh") +
                         "T3_ACTIVITY_EXPIRES_AT=" + self.issued["expiresAt"] + "\n")
        self.assertEqual(self.rotate("fresh"), "fresh")
        self.run.assert_called_once()
        self.path.write_text(self.path.read_text().replace(self.issued["expiresAt"], expiry(2)))
        self.run.return_value.stdout = json.dumps(dict(self.issued, token="next"))
        self.assertEqual(self.rotate("fresh"), "next")
        self.assertEqual(self.path.read_text().count("T3_ACTIVITY_EXPIRES_AT="), 1)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_no_write_on_failure_or_manual_edit(self):
        self.verify.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            self.rotate()
        self.run.assert_not_called()
        self.verify.side_effect = None
        self.run.side_effect = subprocess.TimeoutExpired("t3", 30)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.rotate()
        self.run.side_effect = None
        for bad in (dict(scopes=["orchestration:read", "admin"]), dict(token="bad\nKEY=1"),
                    dict(expiresAt=expiry(-1)), dict(expiresAt=expiry(45))):
            self.run.return_value.stdout = json.dumps(dict(self.issued, **bad))
            with self.assertRaises(ValueError):
                self.rotate()
        self.run.return_value.stdout = json.dumps(self.issued)
        self.verify.side_effect = [None, TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.rotate()
        self.assertEqual(self.path.read_text(), self.original)
        self.verify.side_effect = lambda *a, **k: self.path.write_text("# disabled\n")
        with self.assertRaises(ValueError):
            self.rotate()
        self.assertEqual(self.path.read_text(), "# disabled\n")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_insecure_stale_disabled_or_ambiguous_file_never_issues(self):
        for body in (self.original.replace("=old", "=manual"), self.original.replace("=1\n", "=0\n"),
                     self.original.replace(renewal.LOCAL_URL, "https://other.ts.net"),
                     self.original + "T3_ACTIVITY_TOKEN=again\n"):
            self.path.write_text(body)
            with self.assertRaises(ValueError):
                self.rotate()
        self.path.write_text(self.original)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            self.rotate()
        self.path.chmod(0o600)
        self.path.parent.chmod(0o755)
        with self.assertRaises(ValueError):
            self.rotate()
        self.path.parent.chmod(0o700)
        self.path.rename(self.root / "other")
        self.path.symlink_to(self.root / "other")
        with self.assertRaises(OSError):
            self.rotate()
        self.run.assert_not_called()

    def test_only_local_owner_linux_dashboard_can_start_worker(self):
        for override in (dict(T3_ACTIVITY_AUTO_RENEW="0"), dict(GRAVEDECAY_PLATFORM="macos"),
                         dict(GRAVEDECAY_PLATFORM="container"), dict(GRAVEDECAY_BACKEND_TOKEN="workspace"),
                         dict(GRAVEDECAY_T3_BASE_DIR="/different"),
                         dict(T3_ACTIVITY_URL="https://peer.ts.net"), dict(T3_ACTIVITY_URL="http://127.0.0.1:42"), {}):
            dash = load_dashboard(dict(self.settings, **override))
            with mock.patch.object(dash.threading, "Thread") as thread:
                dash._start_activity_renewal()
                self.assertEqual(thread.return_value.start.called, not override)
        self.assertIn('dashboard/activity_renewal.py', (ROOT / "raise.sh").read_text())

    def test_worker_updates_live_feed_and_retries_without_logging_secrets(self):
        class EndCycle(Exception):
            pass

        dash = load_dashboard(self.settings)
        dash._ttl_cache["t3-activity"] = (0, "unauthorized")
        with mock.patch.dict(sys.modules, activity_renewal=renewal), \
                mock.patch.object(renewal, "renew") as rotate, \
                mock.patch.object(dash.time, "sleep", side_effect=EndCycle) as pause, \
                mock.patch.object(sys, "stderr", new_callable=io.StringIO) as errors:
            rotate.side_effect = ValueError("private-token")
            with self.assertRaises(EndCycle):
                dash._renew_activity()
            pause.assert_called_once_with(3600)
            self.assertEqual(dash.T3_ACTIVITY_TOKEN, "old")
            self.assertEqual(dash._activity_renewal_status, "failed")
            self.assertNotIn("private-token", errors.getvalue())
            rotate.side_effect = None
            rotate.return_value = "fresh"
            with self.assertRaises(EndCycle):
                dash._renew_activity()
            pause.assert_called_with(6 * 3600)
            self.assertEqual(dash.T3_ACTIVITY_TOKEN, "fresh")
            self.assertEqual(dash._activity_renewal_status, "ok")
            self.assertNotIn("t3-activity", dash._ttl_cache)

    def test_expired_is_distinct_from_revocation_and_never_accepted_for_new_session(self):
        dash = load_dashboard(self.settings)
        for reason, allow in (("session_expired", True), ("session_revoked", True), ("session_expired", False)):
            error = urllib.error.HTTPError("http://127.0.0.1", 401, "", {},
                io.BytesIO(json.dumps(dict(credentialFailureReason=reason)).encode()))
            with mock.patch.object(dash._T3_OPENER, "open", side_effect=error):
                if allow and reason == "session_expired":
                    self.assertIsNone(dash._activity_snapshot("old", allow_expired=True))
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        dash._activity_snapshot("old", allow_expired=allow)
