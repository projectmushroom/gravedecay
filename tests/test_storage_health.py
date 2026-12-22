"""Exercise storage protection without mounting or filling a real disk."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("storage", ROOT / "libexec/storage-health.py")
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)


class StorageTests(unittest.TestCase):
    def test_btrfs_pressure_despite_available_data_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            uuid = "12345678-abcd-1234-a123-000000000000"
            meta = Path(tmp) / uuid / "allocation/metadata"
            meta.mkdir(parents=True)
            (meta / "bytes_used").write_text("284")
            (meta / "total_bytes").write_text("302")
            with patch.object(subprocess, "check_output", return_value="btrfs " + uuid):
                pool = storage.metadata(Path(tmp), Path(tmp))
            self.assertEqual(storage.pressure(*pool, 75, 90), ("fail", 95))
            with patch.object(subprocess, "check_output", return_value="ext4 " + uuid):
                self.assertIsNone(storage.metadata(Path(tmp), Path(tmp)))

    def test_mount_failure_and_recovery_notify_only_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "logs").mkdir()
            (root / "scripts").symlink_to(ROOT / "libexec")
            (root / "backups").mkdir()
            conf = root / "grave.conf"
            base = f'GRAVE_ROOT="{root}"\nBACKUP_DIR="$GRAVE_ROOT/backups"\n'
            conf.write_text(base + 'STORAGE_MOUNTS=("$GRAVE_ROOT/backups")\n')
            def cli(*args):
                return subprocess.run([ROOT / "bin/grave", "storage-check", *args],
                                      env=dict(os.environ, GRAVE_CONF=str(conf)),
                                      capture_output=True, text=True)
            self.assertNotEqual(cli("--mounts").returncode, 0)
            for _ in range(2):
                self.assertEqual(cli("--notify").returncode, 0)
            conf.write_text(base)
            self.assertEqual(cli("--mounts").returncode, 0)
            self.assertEqual(cli("--notify").returncode, 0)
            titles = [json.loads(line)["title"] for line in
                      (root / "logs/notifications.jsonl").read_text().splitlines()]
            self.assertEqual(titles, ["Storage critical", "Storage recovered"])

    def test_reserve_grows_with_last_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            backups = Path(tmp)
            stamp = "20260101-010101"
            (backups / ".last-backup").write_text(stamp)
            (backups / stamp).mkdir()
            manifest = {"artifacts": {"a": {"size": 123}, "b": {"size": 200}}}
            (backups / stamp / "manifest.json").write_text(json.dumps(manifest))
            self.assertEqual(storage.previous_size(backups), 323)
            (backups / ".last-backup").write_text("../invalid")
            self.assertEqual(storage.previous_size(backups), 0)

    def test_no_partial_cleanup_on_verification_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ".incomplete-20250101-010101.abcDEF"
            folder.mkdir()
            os.utime(folder, (1, 1))
            with self.assertRaises(subprocess.CalledProcessError):
                storage.prune(Path(tmp), "20260202-020202", 7)
            self.assertTrue(folder.exists())
