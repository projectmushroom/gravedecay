"""Plan and migrate an offline single-owner Linux appliance to a mounted data volume."""
import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile

FSTAB = Path("/etc/fstab")
BEGIN = "# BEGIN gravedecay storage"
END = "# END gravedecay storage"
LOCAL = {"btrfs", "ext4", "xfs"}
GIB = 1024**3


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def mounts():
    records = json.loads(output("findmnt", "--json", "--list", "-o",
                                "TARGET,FSTYPE,FSROOT,MAJ:MIN,OPTIONS,UUID"))
    return {Path(row["target"]): row for row in records["filesystems"]}


def persistent_mounts(volume, table):
    rows = json.loads(output("findmnt", "--fstab", "--evaluate", "--json",
                             "-o", "TARGET,UUID,OPTIONS"))["filesystems"]
    matches = [row for row in rows if row["target"] == str(volume)]
    require(len(matches) == 1 and volume in table and matches[0]["uuid"] == table[volume]["uuid"],
            "expected one matching fstab device for the data mount")
    flags = matches[0]["options"].split(",")
    require(not {"ro", "noexec", "noauto", "nofail", "bind", "rbind"}.intersection(flags),
            "data volume must be a required writable boot mount with exec")
    for flag in flags:
        if flag.startswith("subvol="):
            subvol = flag.partition("=")[2].lstrip("/")
            require(Path("/") / subvol == Path(table[volume]["fsroot"]),
                    "live Btrfs subvolume differs from fstab")
    return {Path(row["target"]) for row in rows if row["target"]}


def containing(path, table):
    return next(p for p in (path, *path.parents) if p in table)


def data_volume(path, table):
    system = {"boot", "efi", "usr", "etc", "bin", "lib", "lib64", "sbin", "root",
              "var", "home", "proc", "sys", "dev", "run", "tmp", "opt"}
    return (len(path.parts) > 1 and path.parts[1] not in system and path in table
            and table[path]["uuid"] and table[path]["uuid"] != table[Path("/")]["uuid"])


def candidates(table):
    for path, row in table.items():
        if (data_volume(path, table) and row["fstype"] in LOCAL
                and not {"ro", "noexec"}.intersection(row["options"].split(","))):
            try:
                yield shutil.disk_usage(path).free, path
            except OSError:
                continue


def paths(root, home, tools_only):
    items = {"runtime": home / ".t3/runtime", "node_modules": home / ".local/lib/node_modules",
             "cache": home / ".cache", "npm": home / ".npm"}
    if not tools_only:
        items.update(agents=root / "agents", diggers=root / "diggers", backups=root / "backups")
    return items


def safe(path):
    require(path.is_absolute() and re.fullmatch(r"/[A-Za-z0-9._/-]+", str(path))
            and path.resolve() == path, f"unsafe or symlinked path: {path}")


def protected(volume):
    # A parent snapshot does not cross a subvolume boundary.
    for config in Path("/etc/snapper/configs").glob("*"):
        values = {}
        for line in config.read_text().splitlines():
            key, _, value = line.partition("=")
            values[key] = value.strip('"')
        if (values.get("SUBVOLUME") == str(volume) and values.get("TIMELINE_CREATE") == "yes"
                and (volume / ".snapshots").is_dir()
                and subprocess.call(["systemctl", "is-active", "--quiet", "snapper-timeline.timer"]) == 0):
            return True
    return False


def trusted_parents(volume):
    for parent in (volume, *volume.parents):
        st = parent.stat()
        require(st.st_uid == 0 and not st.st_mode & 0o022, f"unsafe data mount parent: {parent}")


def validate(volume, items, table, persistent):
    safe(volume)
    require(data_volume(volume, table), "choose a mounted data volume")
    dest = table[volume]
    require(dest["fstype"] in LOCAL and dest["uuid"] and volume in persistent,
            "expected a persistent local ext4, XFS or Btrfs mount")
    require(not {"ro", "noexec"}.intersection(dest["options"].split(",")), "need writable exec mount")
    trusted_parents(volume)
    require(len(set(items.values())) == len(items), "duplicate source directories")
    for name, path in items.items():
        safe(path)
        require(not any(p in path.parents for p in items.values()), f"overlapping source: {path}")
        require(path != volume and volume not in path.parents and path not in volume.parents,
                f"overlapping target: {path}")
        require(not any(p == path or path in p.parents for p in set(table) | persistent), f"mount inside {path}")
        source = table[containing(path, table)]
        require(source["uuid"] != dest["uuid"], f"{path} is already on this device")
        if name in ("agents", "diggers", "backups") and source["fstype"] == "btrfs":
            require(dest["fstype"] == "btrfs" and protected(volume),
                    "Btrfs state requires a Snapper timeline on the destination; try --tools-only")
        if path.exists():
            require(path.is_dir(), f"expected directory: {path}")
            if source["fstype"] == "btrfs":
                require(not output("find", path, "-xdev", "-type", "d", "-inum", "256",
                                   "-print", "-quit"), f"subvolume at or under {path}")


def block(volume, items, uuid):
    rows = [BEGIN, f"# device {uuid} {volume}"]
    for name, path in items.items():
        rows.append(f"{volume}/gravedecay-data/{name} {path} none bind,x-systemd.requires-mounts-for={volume} 0 0")
    return "\n".join([*rows, END, ""])


def verify(text, table):
    require(text.count(BEGIN) == text.count(END) == 1, "missing or duplicate storage block")
    lines = text.split(BEGIN, 1)[1].split(END, 1)[0].strip().splitlines()
    require(len(lines) >= 5 and lines[0].startswith("# device "), "invalid storage block")
    _, _, uuid, target = lines[0].split()
    volume = Path(target)
    safe(volume)
    require(volume in table and table[volume]["uuid"] == uuid, f"wrong device at {target}")
    require(not {"ro", "noexec"}.intersection(table[volume]["options"].split(",")),
            f"wrong mount options at {target}")
    items = {}
    for line in lines[1:]:
        source, dest, _, _, _, _ = line.split()
        path = Path(dest)
        items[Path(source).name] = path
        expected = Path(table[volume]["fsroot"]) / Path(source).relative_to(volume)
        require(path in table and table[path]["maj:min"] == table[volume]["maj:min"]
                and Path(table[path]["fsroot"]) == expected and path.is_dir(),
                f"missing or incorrect bind mount: {dest}")
    tools = {"runtime", "node_modules", "cache", "npm"}
    require(set(items) in (tools, tools | {"agents", "diggers", "backups"})
            and block(volume, items, uuid) in text, "incomplete or altered mount definitions")
    return volume


def sync_tree(source, dest, check=False):
    cmd = ["rsync", "-aHAXS", "--numeric-ids"]
    if check:
        cmd += ["--dry-run", "--checksum", "--delete", "--itemize-changes"]
    changes = output(*cmd, "--", str(source) + "/", str(dest) + "/")
    require(not changes, f"copy differs at {source}")


def atomic_fstab(text, original):
    require(FSTAB.is_file() and not FSTAB.is_symlink(), "expected regular fstab")
    with tempfile.NamedTemporaryFile(dir=FSTAB.parent, mode="w", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            shutil.copystat(FSTAB, tmp)
            os.fsync(stream.fileno())
            subprocess.run(["findmnt", "--verify", "--tab-file", tmp], check=True)
            require(FSTAB.read_text() == original, "fstab changed during migration")
            os.replace(tmp, FSTAB)
        finally:
            tmp.unlink(missing_ok=True)


def switch(volume, items, uuid, original, release):
    # Copy only to a newly claimed directory. Never merge over previous data.
    store = volume / "gravedecay-data"
    store.mkdir(mode=0o700)
    (store / "fstab.before").write_text(original)
    with ExitStack() as handles:
        originals = {}
        for name, path in items.items():
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            handles.callback(os.close, fd)
            originals[name] = fd
            sync_tree(path, store / name)
        subprocess.run(["sync", "-f", store], check=True)
        for name, path in items.items():
            sync_tree(path, store / name, check=True)
        new = original.rstrip("\n") + "\n" + block(volume, items, uuid)
        with ExitStack() as undo:
            for name, path in items.items():
                require(os.path.samestat(path.stat(), os.fstat(originals[name])), "source changed")
                subprocess.run(["mount", "--bind", store / name, path], check=True)
                undo.callback(subprocess.run, ["umount", path], check=True)
            verify(new, mounts())
            atomic_fstab(new, original)
            undo.pop_all()
        directory = os.open(FSTAB.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        if release:
            # Open descriptors still refer to the original directories underneath
            # the mounts. Never remove through the now-live public paths.
            for name, fd in originals.items():
                old = Path(f"/proc/{os.getpid()}/fd/{fd}")
                require(not old.samefile(items[name]), "original is still visible")
                sync_tree(old, store / name, check=True)
            for fd in originals.values():
                for entry in os.listdir(fd):
                    if stat.S_ISDIR(os.stat(entry, dir_fd=fd, follow_symlinks=False).st_mode):
                        shutil.rmtree(f"/proc/self/fd/{fd}/{entry}")
                    else:
                        os.unlink(entry, dir_fd=fd)
        else:
            print("Originals retained beneath mounts. See docs/STORAGE.md before reclaiming space.")


@contextmanager
def offline(extra_writers=()):
    # Never stop the calling terminal, a running job, a collaborator or Docker.
    units = output("systemctl", "list-units", "--no-legend", "--plain", "--no-pager",
                   "--state=active,activating,deactivating", "gravedecay*", "t3code.service")
    active = {line.split()[0] for line in units.splitlines() if line.strip()}
    writers = {"gravedecay-backup.timer", "gravedecay-digest.timer", "gravedecay.service",
               "gravedecay-agents.service", "gravedecay-discord.service", "t3code.service"}
    busy = {name for name in active if name.startswith(("gravedecay-digger", "gravedecay-upgrade",
            "gravedecay-t3@", "gravedecay-dashboard@", "gravedecay-term@")) and name.endswith(".service")}
    busy |= active & {"gravedecay-backup.service", "gravedecay-digest.service"}
    require(not busy, f"stop active writers first: {sorted(busy)}")
    resume = sorted(active & (writers | set(extra_writers)))
    try:
        if resume:
            subprocess.run(["systemctl", "stop", *resume], check=True)
        yield
    finally:
        if resume:
            subprocess.run(["systemctl", "start", *resume], check=True)


def check_idle(uid, allow_server=False):
    # Stopping the scheduler alone does not quiesce independent tmux jobs.
    names = output("ps", "-eo", "uid=,comm=")
    busy = {name for user, name, *_ in map(str.split, names.splitlines()) if user == str(uid) and name in
            {"tmux", "tmux:", "codex", "claude", "npm", "t3"}}
    if allow_server:
        busy.discard("t3")
    require(not busy, f"stop owner sessions before migrating: {sorted(busy)}")


def ensure_sources(items, account):
    for name, path in items.items():
        if path.exists():
            continue
        # Only create the missing leaves under the existing owner home/root.
        missing = []
        parent = path
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for part in reversed(missing):
            part.mkdir(mode=0o700)
            if name != "diggers":
                os.chown(part, account.pw_uid, account.pw_gid)
            else:
                part.chmod(0o755)


def check_capacity(volume, items):
    total = sum(int(output("du", "-sxB1", path).split()[0]) for path in items.values())
    require(shutil.disk_usage(volume).free > total + 2 * GIB, "need copy size plus 2 GiB free")


def migrate(root, volume, tools_only, release):
    require(os.geteuid() == 0, "run migration as administrator from a trusted checkout")
    safe(root)
    safe(volume)
    account = pwd.getpwnam((root / "config/owner").read_text().strip())
    home = Path(account.pw_dir)
    require(account.pw_uid and home.stat().st_uid == root.stat().st_uid == account.pw_uid,
            "owner, root and home must agree")
    require(not any((root / entry).exists() for entry in ("config/workspaces.json", "workspaces")),
            "multi-user migration unsupported")
    safe(home)
    items = paths(root, home, tools_only)
    table = mounts()
    original = FSTAB.read_text()
    if BEGIN in original:
        verify(original, table)
        persistent_mounts(volume, table)
        require(volume in table and block(volume, items, table[volume]["uuid"]) in original,
                "different managed layout already installed")
        require(not release, "already configured; --release is only available during the initial move")
        print("Storage already configured")
        return
    require(END not in original, "incomplete storage block")
    require(shutil.which("rsync"), "install rsync first")
    persistent = persistent_mounts(volume, table)
    validate(volume, items, table, persistent)
    require(not release or shutil.rmtree.avoids_symlink_attacks, "need safe directory deletion")
    require(not (volume / "gravedecay-data").exists(), "inspect previous destination before retrying")
    check_idle(account.pw_uid, allow_server=True)
    with offline():
        check_idle(account.pw_uid)
        ensure_sources(items, account)
        check_capacity(volume, items)
        current = mounts()
        require(current.get(volume) == table[volume], "data mount changed")
        validate(volume, items, current, persistent)
        switch(volume, items, table[volume]["uuid"], original, release)
    print("Storage mounted and verified")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("plan").add_argument("--root", type=Path, default=Path("/srv/dev"))
    actions.add_parser("check")
    apply = actions.add_parser("migrate")
    apply.add_argument("volume", type=Path)
    apply.add_argument("--root", type=Path, default=Path("/srv/dev"))
    apply.add_argument("--tools-only", action="store_true")
    apply.add_argument("--release", action="store_true",
                       help="remove original files after verifying the persistent switch")
    args = parser.parse_args()
    if args.action == "plan":
        if shutil.which("lsblk"):
            subprocess.run(["lsblk", "-o", "NAME,TYPE,SIZE,FSTYPE,MOUNTPOINT"])
        table = mounts()
        safe(args.root)
        source = table[containing(args.root, table)]
        state = [table[containing(args.root / name, table)] for name in ("agents", "diggers", "backups")]
        print(f"Appliance root {args.root} uses {source['fstype']}.")
        print("Separate writable local mounts (migration also checks fstab and snapshot policy):")
        choices = sorted(candidates(table), reverse=True)
        if not choices:
            print("  No separate data mount found. Keeping the current layout.")
        for free, path in choices:
            kind = table[path]["fstype"]
            note = ""
            if any(row["fstype"] == "btrfs" for row in state):
                note = " (requires a Snapper timeline for state)" if kind == "btrfs" else " (--tools-only)"
            if free <= 2 * GIB:
                note = " (insufficient free space)"
            print(f"  {path} ({kind}, {free/GIB:.1f} GiB free){note}")
    elif args.action == "check":
        table = mounts()
        persistent_mounts(verify(FSTAB.read_text(), table), table)
        print("Managed storage mounts match fstab")
    else:
        with open("/run/gravedecay-storage.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            migrate(args.root, args.volume, args.tools_only, args.release)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"storage: {error}")
