"""Owner-only restic replication over noninteractive, pinned tailnet SFTP."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

STAMP = re.compile(r"[0-9]{8}-[0-9]{6}")
ID = re.compile(r"[0-9a-f]{64}")
PREFIX = "gravedecay-"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def credentials(root, repo):
    match = re.fullmatch(r"sftp:[a-z_][a-z0-9_-]*@([0-9.]+):(/[a-zA-Z0-9_./-]+)", repo)
    require(match and ipaddress.ip_address(match[1]) in ipaddress.ip_network("100.64.0.0/10")
            and ".." not in Path(match[2]).parts,
            "set BACKUP_REMOTE to sftp:user@tailnet-ip:/absolute/path")
    base = root / "config/secrets/remote"
    require(base.resolve() == base and re.fullmatch(r"/[a-zA-Z0-9._/-]+", str(base)),
            "use a direct absolute secrets path without spaces")
    for path in (base, base / "password", base / "identity", base / "known_hosts"):
        info = path.lstat()
        require(info.st_uid == os.geteuid() and
                ((path == base and stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700)
                 or (path != base and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                     and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size)),
                f"check ownership, type and mode of remote/{path.name}")
    return base


def restic(args, *command, cwd=None):
    base = credentials(args.root, args.repo)
    ssh = ("-F /dev/null -oBatchMode=yes -oIdentitiesOnly=yes -oIdentityAgent=none "
           "-oStrictHostKeyChecking=yes -oGlobalKnownHostsFile=/dev/null "
           f"-oUserKnownHostsFile={base}/known_hosts -i {base}/identity "
           "-oConnectTimeout=20 -oServerAliveInterval=30 -oServerAliveCountMax=3")
    # Never inherit an ambient RESTIC_PASSWORD_COMMAND, repository or SSH agent.
    proc = subprocess.run(["restic", "--json", "--no-cache", "-r", args.repo,
                           "--password-file", str(base / "password"), "-o", "sftp.args=" + ssh,
                           *command], env={"PATH": os.environ["PATH"], "HOME": str(Path.home())},
                          cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, timeout=6 * 3600)
    require(proc.returncode == 0,
            f"restic {command[0]} failed (exit {proc.returncode}). Check the pinned SSH key, "
            "repository password, connectivity, space and locks using docs/RECOVERY.md")
    return proc.stdout


def verify(path):
    subprocess.run([sys.executable, "-I", Path(__file__).with_name("backup-integrity.py"),
                    "verify", path], check=True)


def record(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as file:
        try:
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
            os.replace(file.name, path)
        finally:
            Path(file.name).unlink(missing_ok=True)


def snapshots(args):
    for row in json.loads(restic(args, "snapshots")) or []:
        for tag in row.get("tags") or []:
            stamp = tag[len(PREFIX):]
            if tag.startswith(PREFIX) and STAMP.fullmatch(stamp) and ID.fullmatch(row["id"]):
                yield stamp, row["id"]


def fetch(args):
    matches = [sid for stamp, sid in snapshots(args) if stamp == args.stamp]
    require(len(matches) == 1, "expected exactly one matching remote snapshot. Check remote-list")
    dest = args.backups / args.stamp
    require(not os.path.lexists(dest), "backup already exists. Refusing to overwrite")
    with tempfile.TemporaryDirectory(dir=args.backups, prefix=".retrieval-") as temp:
        staged = Path(temp) / "backup"
        staged.mkdir(mode=0o700)
        restic(args, "restore", matches[0], "--target", str(staged), "--verify")
        verify(staged)
        require(not os.path.lexists(dest), "destination changed during restore")
        staged.rename(dest)
    print(f"Retrieved and verified {dest}. Use grave restore {args.stamp} to inspect it.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("backups", type=Path)
    parser.add_argument("repo")
    parser.add_argument("days", type=int)
    parser.add_argument("action", choices=("push", "fetch", "init", "list", "status"))
    parser.add_argument("stamp", nargs="?", default="")
    args = parser.parse_args()
    os.umask(0o077)
    require(os.geteuid() == args.root.stat().st_uid, "run as the appliance owner")
    require(args.days > 0, "BACKUP_REMOTE_MAX_AGE_DAYS must be positive")
    marker = args.backups / ".last-remote"
    failed = args.backups / ".remote-failed"
    if args.action == "status":
        credentials(args.root, args.repo)
        require(shutil.which("restic") and shutil.which("ssh"), "install restic and OpenSSH")
        require(not failed.exists(), "last remote upload failed. Check backup service logs and retry")
        require(marker.is_file() and not marker.is_symlink(), "no successful remote backup yet")
        data = json.loads(marker.read_text())
        require(data["repo"] == args.repo and ID.fullmatch(data["id"])
                and STAMP.fullmatch(data["stamp"]) and 0 <= time.time() - data["time"] < 86400 * args.days,
                "remote backup stale or destination changed")
        print("Last remote upload", data["stamp"], data["id"])
    elif args.action == "init":
        restic(args, "init")
        print("Remote repository initialized")
    elif args.action == "list":
        for stamp, sid in sorted(snapshots(args), reverse=True):
            print(stamp, sid)
    else:
        require(STAMP.fullmatch(args.stamp), "expected YYYYMMDD-HHMMSS")
        if args.action == "fetch":
            fetch(args)
            return
        try:
            source = args.backups / args.stamp
            verify(source)
            result = restic(args, "backup", "--tag", PREFIX + args.stamp, ".", cwd=source)
            summary = json.loads(result.strip().splitlines()[-1] or "{}") if result.strip() else {}
            sid = summary.get("snapshot_id", "")
            require(summary.get("message_type") == "summary" and re.fullmatch(r"[0-9a-f]{8,64}", sid),
                    "restic did not confirm a completed snapshot")
            matches = [full for stamp, full in snapshots(args) if stamp == args.stamp and full.startswith(sid)]
            require(len(matches) == 1, "snapshot missing or ambiguous after upload")
            sid = matches[0]
            record(marker, {"repo": args.repo, "stamp": args.stamp, "id": sid, "time": time.time()})
        except Exception:
            record(failed, {"stamp": args.stamp})
            raise
        failed.unlink(missing_ok=True)
        print("Remote upload confirmed", args.stamp, sid)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        sys.exit(f"remote backup: {exc}")
