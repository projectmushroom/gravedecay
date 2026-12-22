"""Btrfs maintenance contracts. No host service, Docker or mount changes."""
from contextlib import nullcontext
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import call, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("btrfs_init", ROOT / "libexec/btrfs-init.py")
init = importlib.util.module_from_spec(spec)
spec.loader.exec_module(init)


class BtrfsInitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "srv/dev"
        (self.root / "config").mkdir(parents=True)
        (self.root / "config/owner").write_text("fixture")
        docker = self.base / "var/lib/docker"
        docker.mkdir(parents=True)
        self.conf = self.base / "grave.conf"
        self.original = f'GRAVE_ROOT="{self.root}"\nCHECK_SNAPPER=0 # opt-in\nCHECK_DOCKER_SUBVOL=0\n'
        self.conf.write_text(self.original)
        self.fstab = self.base / "fstab"
        self.fstab.write_text("# existing\n")
        self.configs = self.base / "snapper"
        self.configs.mkdir()
        self.mock(init, "CONF", self.conf)
        self.mock(init, "SNAPPER", self.configs)
        self.mock(init, "DOCKER", docker)
        self.mock(init.layout, "FSTAB", self.fstab)
        self.run = self.mock(init, "run")
        self.table = {Path("/"): dict(fstype="btrfs", uuid="fixture-uuid", options="rw,nosuid,nodev")}
        self.mock(init.layout, "mounts", return_value=self.table)
        self.mock(init.layout, "check_idle")
        self.mock(init.layout, "offline", return_value=nullcontext())
        self.mock(init.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=self.root.stat().st_uid))
        self.mock(init.shutil, "which", return_value="/mock")
        self.mock(init, "output", return_value="")

    def mock(self, *args, **kwargs):
        action = patch.object(*args, **kwargs)
        self.addCleanup(action.stop)
        return action.start()

    def provision(self):
        init.provision(self.root, "srv", self.conf.read_text())

    def test_ext4_appliance_noop(self):
        self.table[Path("/")]["fstype"] = "ext4"
        self.provision()
        self.run.assert_not_called()
        self.assertEqual(self.conf.read_text(), self.original)

    def test_conflicting_policy_and_docker_policy_refused(self):
        for name, path in (("srv", "/unrelated"), ("other", self.root), ("docker", init.DOCKER)):
            config = self.configs / name
            config.write_text(f'SUBVOLUME="{path}"\n')
            with self.assertRaises(ValueError):
                init.validate_snapper(self.root, "srv")
            config.unlink()
        self.run.assert_not_called()

    def test_reuses_subvolumes_and_activates_flags_only_after_verification(self):
        if not self.root.stat().st_uid:
            self.skipTest("requires non-root fixture owner")
        self.mock(init, "subvolume", return_value=True)
        self.mock(init, "check_docker")
        self.mock(init, "configure")
        migrate = self.mock(init, "migrate")
        verify = self.mock(init, "check_snapper", side_effect=ValueError("timer inactive"))
        with self.assertRaisesRegex(ValueError, "inactive"):
            self.provision()
        self.assertEqual(self.conf.read_text(), self.original)
        verify.side_effect = None
        self.provision()
        saved = self.conf.read_text()
        self.assertIn("CHECK_SNAPPER=1", saved)
        self.assertIn("CHECK_DOCKER_SUBVOL=1", saved)
        self.provision()
        self.assertEqual(self.conf.read_text(), saved)
        migrate.assert_not_called()

    def test_split_storage_enables_only_applicable_check(self):
        init.enable_checks(self.original, False)
        self.assertIn("CHECK_SNAPPER=1", self.conf.read_text())
        self.assertIn("CHECK_DOCKER_SUBVOL=0", self.conf.read_text())
        with self.assertRaisesRegex(ValueError, "changed"):
            init.enable_checks(self.original, True)

    def test_idle_docker_not_started_and_active_units_resumed_on_error(self):
        with init.stop_docker():
            pass
        self.run.assert_not_called()
        units = "docker.socket loaded active\ndocker.service loaded active"
        init.output.side_effect = [units, json.dumps({"DockerRootDir": str(init.DOCKER)})]
        with self.assertRaisesRegex(ValueError, "copy"), init.stop_docker():
            raise ValueError("copy failed")
        self.assertEqual(self.run.call_args_list, [
            call("systemctl", verb, "docker.socket", "docker.service") for verb in ("stop", "start")])

    def test_live_restore_refused_before_stop(self):
        init.output.side_effect = ["docker.service loaded active", json.dumps(
            {"DockerRootDir": str(init.DOCKER), "LiveRestoreEnabled": True})]
        with self.assertRaisesRegex(ValueError, "live restore"), init.stop_docker():
            self.fail("must refuse before copy")
        self.run.assert_not_called()

    def test_rollback_on_fstab_failure(self):
        self.mock(init, "check_source")
        self.mock(init, "stage", return_value="UUID=fixture /somewhere btrfs subvolid=271 0 0")
        self.mock(init.layout, "sync_tree")
        self.mock(Path, "samefile", return_value=True)
        self.mock(init.layout, "atomic_fstab", side_effect=OSError("fstab failed"))
        with self.assertRaisesRegex(OSError, "fstab failed"):
            init.migrate([self.root, init.DOCKER], self.table)
        self.assertEqual(self.run.call_args_list[-2:], [call("umount", init.DOCKER), call("umount", self.root)])
        self.assertEqual(self.fstab.read_text(), "# existing\n")

    def test_stage_uses_verified_reflinks_and_persistent_device_identity(self):
        init.output.return_value = "276"
        verify = self.mock(init.layout, "sync_tree")
        row = init.stage(self.root, self.table)
        verify.assert_called_once_with(self.root, init.destination(self.root), check=True)
        self.assertIn(f"UUID=fixture-uuid {self.root} btrfs subvolid=276,nodev,nosuid", row)
        self.assertIn("--reflink=always", self.run.call_args_list[1].args)

    def test_existing_staging_and_nested_mount_are_never_covered(self):
        self.mock(init.layout, "trusted_parents")
        self.table[self.root / "agents"] = self.table[Path("/")]
        with self.assertRaisesRegex(ValueError, "nested mounts"):
            init.check_source(self.root, self.table)
        del self.table[self.root / "agents"]
        init.destination(self.root).parent.mkdir()
        with self.assertRaisesRegex(ValueError, "previous staging"):
            init.check_source(self.root, self.table)

    def test_doctor_requires_correct_timeline_and_excluded_docker(self):
        self.mock(init, "subvolume", return_value=True)
        cli = self.mock(init, "snapper", return_value=f"docker,{init.DOCKER}\n")
        with self.assertRaisesRegex(ValueError, "Docker data"):
            init.check_docker(self.table)
        policy = f"SUBVOLUME,{self.root}\nTIMELINE_CREATE,yes\nTIMELINE_CLEANUP,yes\nTIMELINE_LIMIT_HOURLY,10"
        for wrong in (policy.replace("yes", "no"), policy.replace(str(self.root), "/"), policy.replace(",10", ",0")):
            cli.return_value = wrong
            with self.assertRaisesRegex(ValueError, "hourly"):
                init.check_snapper(self.root, "srv", self.table)
        cli.return_value = policy
        init.output.return_value = "{ OnCalendar=*-*-* 00:00:00 ; next_elapse=(null) }"
        with self.assertRaisesRegex(ValueError, "hourly"):
            init.check_snapper(self.root, "srv", self.table)
        init.output.return_value = "{ OnCalendar=*-*-* *:00:00 ; next_elapse=(null) }"
        init.check_snapper(self.root, "srv", self.table)
        self.run.assert_any_call("systemctl", "is-active", "--quiet", "snapper-timeline.timer")
        self.run.assert_any_call("systemctl", "is-enabled", "--quiet", "snapper-cleanup.timer")
