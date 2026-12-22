"""Storage selection, managed bind identity, and isolated migration tests."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("layout", ROOT / "libexec/storage-layout.py")
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)


def row(uuid="system", kind="ext4", device="8:1", fsroot="/", opts="rw"):
    return {"uuid": uuid, "fstype": kind, "maj:min": device, "fsroot": fsroot, "options": opts}


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.volume = Path("/mnt/grave-test")
        self.table = {Path("/"): row(), self.volume: row("data", device="8:2")}
        self.items = layout.paths(Path("/srv/grave-test"), Path("/home/grave-test"), False)
        self.trust = patch.object(layout, "trusted_parents")
        self.trust.start()
        self.addCleanup(self.trust.stop)

    def validate(self, extra=()):
        layout.validate(self.volume, self.items, self.table, {self.volume, *extra})

    def test_selection_skips_system_readonly_same_device_and_network(self):
        self.table.update({Path("/boot"): row("boot"), Path("/mnt/shared"): row("remote", "nfs"),
                           Path("/mnt/noexec"): row("other", opts="rw,noexec"),
                           Path("/mnt/readonly"): row("other", opts="ro"), Path("/srv"): row()})
        with patch.object(shutil, "disk_usage") as usage:
            usage.return_value.free = 123
            self.assertEqual(list(layout.candidates(self.table)), [(123, self.volume)])
        self.validate()

    def test_require_separate_persistent_mount(self):
        with self.assertRaisesRegex(ValueError, "persistent"):
            layout.validate(self.volume, self.items, self.table, set())
        for invalid in (Path("/"), Path("/boot"), Path("/mnt/not-mounted"), Path("/mnt/a/../b")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                layout.validate(invalid, self.items, self.table, {invalid})
        self.table[self.volume]["uuid"] = "system"
        with self.assertRaises(ValueError):
            self.validate()

    def test_refuse_submounts_and_overlapping_sources(self):
        child = self.items["agents"] / "nested"
        with self.assertRaisesRegex(ValueError, "mount inside"):
            self.validate([child])
        self.table[child] = row()
        with self.assertRaisesRegex(ValueError, "mount inside"):
            self.validate()
        del self.table[child]
        self.items["runtime"] = child
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.validate()

    def test_persistent_device_and_boot_flags(self):
        entry = {"target": str(self.volume), "uuid": "data", "options": "defaults"}
        with patch.object(layout, "output") as out:
            out.return_value = json.dumps({"filesystems": [entry]})
            self.assertEqual(layout.persistent_mounts(self.volume, self.table), {self.volume})
            for changes in ({"uuid": "other"}, {"options": "noauto"}, {"options": "subvol=other"},
                            {"options": "rw,nofail"}, {"options": "bind"}):
                out.return_value = json.dumps({"filesystems": [{**entry, **changes}]})
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    layout.persistent_mounts(self.volume, self.table)

    def test_capacity_includes_reserve(self):
        with patch.object(layout, "output", return_value="1000 source"), patch.object(shutil, "disk_usage") as usage:
            usage.return_value.free = 2 * layout.GIB + 6999
            with self.assertRaisesRegex(ValueError, "2 GiB"):
                layout.check_capacity(self.volume, self.items)
            usage.return_value.free += 2
            layout.check_capacity(self.volume, self.items)

    def test_no_snapshot_downgrade(self):
        self.table[Path("/")]["fstype"] = "btrfs"
        with self.assertRaisesRegex(ValueError, "Snapper"):
            self.validate()
        tools = layout.paths(Path("/srv/grave-test"), Path("/home/grave-test"), True)
        self.assertFalse({"agents", "diggers", "backups"} & tools.keys())
        layout.validate(self.volume, tools, self.table, {self.volume})
        self.table[self.volume]["fstype"] = "btrfs"
        with patch.object(layout, "protected", return_value=False) as timeline:
            with self.assertRaisesRegex(ValueError, "Snapper"):
                self.validate()
            timeline.return_value = True
            self.validate()

    def test_check_requires_exact_device_and_bind_root(self):
        self.table[self.volume]["fsroot"] = "/@data"
        text = layout.block(self.volume, self.items, "data")
        for name, dest in self.items.items():
            self.table[dest] = row("data", device="8:2", fsroot=f"/@data/gravedecay-data/{name}")
        with patch.object(Path, "is_dir", return_value=True):
            layout.verify(text, self.table)
            for broken in ("", text + text, text.replace("data ", "other ", 1)):
                with self.assertRaises(ValueError):
                    layout.verify(broken, self.table)
            dest = self.items["agents"]
            self.table[dest]["fsroot"] = "/@data/gravedecay-data/cache"
            with self.assertRaisesRegex(ValueError, "incorrect bind"):
                layout.verify(text, self.table)
            del self.table[dest]
            with self.assertRaisesRegex(ValueError, "incorrect bind"):
                layout.verify(text, self.table)

    def test_offline_refuses_jobs_and_resumes_only_previous_services(self):
        with patch.object(layout, "output", return_value="gravedecay-backup.service loaded active") as out, \
                patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "writers"), layout.offline():
                self.fail("busy migration")
            run.assert_not_called()
            out.return_value = "t3code.service loaded active\nunrelated.service loaded active"
            with self.assertRaisesRegex(ValueError, "full"), layout.offline():
                raise ValueError("full")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [["systemctl", op, "t3code.service"] for op in ("stop", "start")])

    def test_owner_processes(self):
        with patch.object(layout, "output", return_value="42 tmux: server\n43 bash"):
            layout.check_idle(43)
            with self.assertRaisesRegex(ValueError, "owner sessions"):
                layout.check_idle(42)

    def test_unsafe_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp)
            (parent / "alias").symlink_to(parent, target_is_directory=True)
            for path in (parent / "alias/cache", parent / "has spaces", Path("../tmp")):
                with self.assertRaisesRegex(ValueError, "unsafe"):
                    layout.safe(path)

    def test_cli_plan_is_read_only(self):
        if not shutil.which("findmnt"):
            self.skipTest("Linux findmnt needed")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "scripts").mkdir()
            shutil.copy(spec.origin, root / "scripts")
            conf = root / "grave.conf"
            conf.write_text(f"GRAVE_ROOT={root}\n")
            cmd = [ROOT / "bin/grave", "storage"]
            env = dict(os.environ, GRAVE_CONF=str(conf))
            self.assertIn("Separate writable", subprocess.check_output(cmd, text=True, env=env))
            self.assertNotEqual(subprocess.run([*cmd, "migrate"], env=env, capture_output=True).returncode, 0)

    def test_switch_in_private_namespace(self):
        if not all(shutil.which(tool) for tool in ("unshare", "findmnt", "mount", "rsync")):
            self.skipTest("Linux mount tools and rsync needed")
        cmd = ["unshare", "-Urnm", "--propagation", "private"]
        if subprocess.run([*cmd, "true"], capture_output=True).returncode:
            self.skipTest("unprivileged user namespaces unavailable")
        with tempfile.TemporaryDirectory() as temp:
            subprocess.run([*cmd, sys.executable, __file__, "--fixture", temp], check=True)


def fixture(base):
    # Real copies, checksums, mountinfo, fstab verification and bind/umount.
    # tmpfs has no UUID. No real block device, systemd or host fstab is touched.
    subprocess.run(["mount", "-t", "tmpfs", "tmpfs", base], check=True)
    real_mounts = layout.mounts
    run = subprocess.run
    for mode in ("rollback", "retain", "release"):
        volume = base / mode
        volume.mkdir()
        run(["mount", "-t", "tmpfs", "tmpfs", volume], check=True)
        items = layout.paths(base / (mode + "-dev"), base / (mode + "-home"), True)
        for path in items.values():
            path.mkdir(parents=True)
            (path / "dir").mkdir()
            (path / "dir/file").write_text("keep me")
            (path / "link").symlink_to("dir/file")
        layout.FSTAB = base / "fstab"
        original = "# fixture\n"
        layout.FSTAB.write_text(original)

        def table():
            records = real_mounts()
            records[volume]["uuid"] = "fixture"
            return records

        def local_run(args, **kwargs):
            if args == ["systemctl", "daemon-reload"]:
                return
            return run(args, **kwargs)

        with patch.object(layout, "mounts", table), patch.object(subprocess, "run", local_run):
            if mode == "rollback":
                with patch.object(layout, "atomic_fstab", side_effect=OSError("fixture failure")):
                    try:
                        layout.switch(volume, items, "fixture", original, False)
                    except OSError as exc:
                        assert str(exc) == "fixture failure"
                    else:
                        raise AssertionError("expected failure")
                assert layout.FSTAB.read_text() == original
                assert not set(items.values()).intersection(table())
            else:
                layout.switch(volume, items, "fixture", original, mode == "release")
                layout.verify(layout.FSTAB.read_text(), table())
            for path in items.values():
                assert (path / "link").read_text() == "keep me"
                if mode != "rollback":
                    run(["umount", path], check=True)
                assert (path / "dir/file").exists() == (mode != "release")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fixture"]:
        fixture(Path(sys.argv[2]))
    else:
        unittest.main()
