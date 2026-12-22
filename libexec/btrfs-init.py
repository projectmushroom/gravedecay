"""Opt-in Snapper setup on an installed single-owner Linux appliance."""
import argparse
import csv
from contextlib import contextmanager, ExitStack
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import tempfile

spec = importlib.util.spec_from_file_location("layout", Path(__file__).with_name("storage-layout.py"))
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)
require, output = layout.require, layout.output
CONF = Path("/etc/gravedecay/grave.conf")
DOCKER = Path("/var/lib/docker")
SNAPPER = Path("/etc/snapper/configs")
TIMERS = ("snapper-timeline.timer", "snapper-cleanup.timer")


def run(*args):
    subprocess.run(args, check=True)


def setting(text, key, default=None):
    values = re.findall(rf"^{key}=([^\s#]+)", text, re.M)
    require(len(values) <= 1, f"duplicate {key}")
    return values[0].strip("\"'") if values else default


def enable_checks(original, docker):
    keys = ["CHECK_SNAPPER"] + (["CHECK_DOCKER_SUBVOL"] if docker else [])
    new = original
    for key in keys:
        if setting(original, key) is None:
            new += f"\n{key}=1\n"
        else:
            new = re.sub(rf"^{key}=.*$", key + "=1", new, flags=re.M)
    require(CONF.read_text() == original, "configuration changed during provisioning")
    if new == original:
        return
    with tempfile.NamedTemporaryFile(dir=CONF.parent, mode="w", delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(new)
            file.flush()
            shutil.copystat(CONF, tmp)
            os.fsync(file.fileno())
            os.replace(tmp, CONF)
        finally:
            tmp.unlink(missing_ok=True)


def btrfs(path, table):
    return table[layout.containing(path, table)]["fstype"] == "btrfs"


def subvolume(path, table):
    return btrfs(path, table) and path.is_dir() and path.stat().st_ino == 256


def snapper(*args):
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    return output(*prefix, "snapper", *args)


def check_docker(table):
    require(subvolume(DOCKER, table), "Docker data must be a Btrfs subvolume")
    rows = snapper("--csvout", "--no-headers", "list-configs")
    for _, target in csv.reader(rows.splitlines()):
        path = Path(target)
        require(path != DOCKER and DOCKER not in path.parents,
                "Docker data must not have a Snapper configuration")


def check_snapper(root, name, table):
    require(subvolume(root, table), "appliance root must be a Btrfs subvolume")
    rows = snapper("--csvout", "--no-headers", "-c", name, "get-config")
    settings = dict(csv.reader(rows.splitlines()))
    require(settings.get("SUBVOLUME") == str(root)
            and settings.get("TIMELINE_CREATE") == settings.get("TIMELINE_CLEANUP") == "yes"
            and int(settings.get("TIMELINE_LIMIT_HOURLY", "0").split("-")[-1]) > 0,
            "expected hourly Snapper timeline and cleanup for the appliance root")
    for timer in TIMERS:
        run("systemctl", "is-enabled", "--quiet", timer)
        run("systemctl", "is-active", "--quiet", timer)
    calendar = output("systemctl", "show", "snapper-timeline.timer", "-p", "TimersCalendar", "--value")
    require("OnCalendar=*-*-* *:00:00 " in calendar or "OnCalendar=hourly " in calendar,
            "expected the standard hourly snapper-timeline.timer schedule")
    snapper("-c", name, "list")


def configure(root, name):
    if not (SNAPPER / name).exists():
        run("snapper", "-c", name, "create-config", "-f", "btrfs", root)
    values = (SNAPPER / name).read_text()
    require(setting(values, "SUBVOLUME") == str(root), "Snapper config points elsewhere")
    options = []
    for key in ("TIMELINE_CREATE", "TIMELINE_CLEANUP"):
        if setting(values, key) != "yes":
            options.append(key + "=yes")
    if int(setting(values, "TIMELINE_LIMIT_HOURLY", "0").split("-")[-1]) <= 0:
        options.append("TIMELINE_LIMIT_HOURLY=24")
    if options:
        run("snapper", "-c", name, "set-config", *options)
    run("systemctl", "enable", "--now", *TIMERS)


def validate_snapper(root, name):
    for config in SNAPPER.glob("*"):
        value = setting(config.read_text(), "SUBVOLUME")
        if not value:
            continue
        target = Path(value)
        require((config.name == name) == (target == root),
                "existing Snapper config conflicts with GRAVE_ROOT or SNAPPER_CONFIG")
        require(target != DOCKER and DOCKER not in target.parents,
                "remove the Docker Snapper policy before provisioning")
    require((SNAPPER / name).exists() or not os.path.lexists(root / ".snapshots"),
            "inspect the existing .snapshots directory first")


@contextmanager
def stop_docker():
    active = output("systemctl", "list-units", "--state=active,activating,deactivating",
                    "--no-legend", "--plain", "--no-pager", "docker.service", "docker.socket")
    units = [line.split()[0] for line in active.splitlines() if line.strip()]
    if "docker.service" in units:
        info = json.loads(output("docker", "--host", "unix:///var/run/docker.sock",
                                 "info", "--format", "{{json .}}"))
        require(info["DockerRootDir"] == str(DOCKER), "custom Docker root unsupported")
        require(not info.get("LiveRestoreEnabled"), "disable Docker live restore first")
    try:
        if units:
            run("systemctl", "stop", *units)
        yield
    finally:
        if units:
            run("systemctl", "start", *units)


def destination(path):
    return path.parent / (".gravedecay-" + path.name) / "data"


def check_source(path, table):
    layout.safe(path)
    layout.trusted_parents(path.parent)
    require(path.is_dir() and path not in table, f"refusing to cover an existing mount at {path}")
    require(not any(path in mount.parents for mount in table), f"nested mounts under {path}")
    require(not os.path.lexists(destination(path).parent), f"inspect previous staging for {path}")
    require(not output("find", path, "-xdev", "-type", "d", "-inum", "256", "-print", "-quit"),
            f"nested subvolumes under {path}. Migrate these explicitly")
    source = table[layout.containing(path, table)]
    require(source["fstype"] == "btrfs" and source["uuid"]
            and "ro" not in source["options"].split(","), f"unwritable Btrfs at {path}")


def stage(path, table):
    dest = destination(path)
    dest.parent.mkdir(mode=0o700)
    run("btrfs", "subvolume", "create", dest)
    # Keep the original intact. Require shared extents rather than silently
    # allocating another full copy on a potentially small system disk.
    run("cp", "-a", "--reflink=always", "--", str(path) + "/.", dest)
    run("sync", "-f", dest)
    layout.sync_tree(path, dest, check=True)
    subvol = int(output("btrfs", "inspect-internal", "rootid", dest))
    source = table[layout.containing(path, table)]
    flags = set(source["options"].split(",")) & {"noexec", "nodev", "nosuid", "noatime", "nodiratime"}
    options = ",".join([f"subvolid={subvol}", *sorted(flags)])
    return f"UUID={source['uuid']} {path} btrfs {options} 0 0"


def migrate(paths, table):
    original = layout.FSTAB.read_text()
    configured = {Path(p) for p in output("findmnt", "--fstab", "-nro", "TARGET").splitlines()}
    for path in paths:
        require(path not in configured and not any(path in p.parents for p in configured),
                f"fstab already manages a mount at or inside {path}")
        check_source(path, table)
    rows = {path: stage(path, table) for path in paths}
    text = original.rstrip("\n") + "\n"
    with ExitStack() as rollback:
        for path, row in rows.items():
            source, _, _, options, _, _ = row.split()
            layout.sync_tree(path, destination(path), check=True)
            run("mount", "-t", "btrfs", "-o", options, source, path)
            rollback.callback(run, "umount", path)
            require(path.samefile(destination(path)), f"wrong Btrfs mount at {path}")
            text += f"# gravedecay Btrfs {path}\n{row}\n"
        layout.atomic_fstab(text, original)
        rollback.pop_all()
    run("systemctl", "daemon-reload")


def provision(root, name, original):
    table = layout.mounts()
    if not btrfs(root, table):
        print("GRAVE_ROOT is not on Btrfs. No storage changes made.")
        return
    layout.safe(root)
    require(root.is_dir() and root != DOCKER and DOCKER not in root.parents and root not in DOCKER.parents,
            "expected separate appliance and Docker directories")
    owner = pwd.getpwnam((root / "config/owner").read_text().strip())
    require(owner.pw_uid and root.stat().st_uid == owner.pw_uid, "check appliance ownership")
    require(setting(original, "MULTI_USER", "0") == "0" and not (root / "config/workspaces.json").exists(),
            "multi-user provisioning unsupported")
    require(setting(original, "DOCKER_ROOTLESS", "0") == "0", "rootless Docker unsupported")
    daemon = Path("/etc/docker/daemon.json")
    if daemon.exists():
        require(json.loads(daemon.read_text()).get("data-root", str(DOCKER)) == str(DOCKER),
                "custom Docker root unsupported")
    layout.safe(DOCKER)
    require(DOCKER.is_dir(), "expected an initialized Docker data directory")
    for tool in ("btrfs", "snapper", "rsync"):
        require(shutil.which(tool), f"install {tool} first")
    validate_snapper(root, name)
    docker = btrfs(DOCKER, table)
    paths = [p for p in (root, DOCKER) if btrfs(p, table) and not subvolume(p, table)]
    require(not any(root in p.parents and p != root / ".snapshots" for p in table),
            "GRAVE_ROOT contains mounts outside its snapshot. Inspect the layout first")
    if not docker:
        print("Docker data is on another filesystem. Leaving it unchanged.")
    if paths:
        layout.check_idle(owner.pw_uid, allow_server=True)
        with ExitStack() as stack:
            stack.enter_context(layout.offline({"gravedecay-net.service", "gravedecay-term.service",
                                                "gravedecay-gamewatch.service", "gravedecay-keepalive.service",
                                                "gravedecay-storage.timer"}))
            # Containers may bind files under GRAVE_ROOT even when their own
            # layer store is already isolated or uses another filesystem.
            stack.enter_context(stop_docker())
            layout.check_idle(owner.pw_uid)
            migrate(paths, layout.mounts())
    # Once mounts are persistent a failure here is resumable. Do not undo
    # the mounts or enable doctor flags for an incomplete Snapper setup.
    if docker:
        check_docker(layout.mounts())
    configure(root, name)
    check_snapper(root, name, layout.mounts())
    enable_checks(original, docker)
    print("Snapper timeline verified. Original directories retained under any new mounts.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "check-docker", "check-snapper"))
    parser.add_argument("--root", type=Path)
    parser.add_argument("--config", default="srv")
    args = parser.parse_args()
    if args.action == "check-docker":
        return check_docker(layout.mounts())
    if args.action == "check-snapper":
        return check_snapper(args.root, args.config, layout.mounts())
    require(os.geteuid() == 0 and CONF.is_file() and not CONF.is_symlink(),
            "run as administrator after installing the appliance")
    original = CONF.read_text()
    name = setting(original, "SNAPPER_CONFIG", "srv")
    require(re.fullmatch(r"[A-Za-z0-9_-]+", name), "invalid Snapper configuration name")
    root = Path(setting(original, "GRAVE_ROOT", ""))
    layout.safe(root)
    with open("/run/gravedecay-storage.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        provision(root, name, original)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"Btrfs provisioning: {exc}")
