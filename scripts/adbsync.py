#!/usr/bin/env aerolaunch
# requires: adbutils
# Mirrors a local directory onto a directory on an Android device over ADB.
import argparse
import os
import shlex
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

from adbutils import adb
from rich.markup import escape
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TimeRemainingColumn, TransferSpeedColumn

from aerolib import config, ui
from aerolib.cli import confirm, run

NAME = "adbsync"
DEFAULTS = {"device": "", "jobs": 4, "inline_limit": 60000}
DONE_MARKER = "adbsync-done"

class ProgressReader:
    """File wrapper that reports the number of bytes read."""

    def __init__(self, file, callback):
        self.file = file
        self.callback = callback

    def read(self, size=-1):
        data = self.file.read(size)
        self.callback(len(data))
        return data

def list_remote(device, target):
    """Returns {relative path: size} for every file below target, using one find call that batches stat."""
    root = PurePosixPath(str(target))
    output = device.shell(["find", str(target), "-type", "f", "-exec", "stat", "-c", "%s %n", "{}", "+"])
    files = {}
    for line in output.splitlines():
        size, _, path = line.partition(" ")
        if size.isdigit() and path:
            files[PurePosixPath(path).relative_to(root).as_posix()] = int(size)
    return files

def list_local(source):
    return {p.relative_to(source).as_posix(): p for p in source.rglob("*") if p.is_file()}

def plan(local, remote):
    """Splits the work into files to delete from the device and files to push (missing or different size)."""
    stale = sorted(set(remote) - set(local))
    push = sorted(rel for rel, path in local.items() if remote.get(rel) != path.stat().st_size)
    return stale, push

def build_delete_script(target, stale, remote):
    """Builds a shell script that removes the stale files by walking the tree with relative cd's.

    Folders whose files are all stale are removed with a single rm -rf instead of file by file.
    """
    def ancestors(rel):
        return PurePosixPath(rel).parents[:-1]

    total, stale_total = Counter(), Counter()
    for rel in remote:
        total.update(ancestors(rel))
    for rel in stale:
        stale_total.update(ancestors(rel))
    dead = {folder for folder, count in total.items() if stale_total[folder] == count}

    ops = {}
    def entry(folder):
        return ops.setdefault(folder, {"files": [], "dirs": []})

    for folder in dead:
        if not any(parent in dead for parent in folder.parents):
            entry(folder.parent)["dirs"].append(folder.name)
    for rel in stale:
        path = PurePosixPath(rel)
        if not any(parent in dead for parent in path.parents):
            entry(path.parent)["files"].append(path.name)

    lines = [f"cd {shlex.quote(str(target))} || exit 1"]
    current = ()
    for folder in sorted(ops, key=lambda f: f.parts):
        parts = folder.parts
        common = 0
        while common < min(len(current), len(parts)) and current[common] == parts[common]:
            common += 1
        step = "/".join([".."] * (len(current) - common) + list(parts[common:]))
        if step:
            lines.append(f"cd {shlex.quote('./' + step if step.startswith('-') else step)} || exit 1")
        current = parts
        if ops[folder]["files"]:
            lines.append("rm -f -- " + " ".join(shlex.quote(n) for n in sorted(ops[folder]["files"])))
        if ops[folder]["dirs"]:
            lines.append("rm -rf -- " + " ".join(shlex.quote(n) for n in sorted(ops[folder]["dirs"])))
    lines.append(f"echo {DONE_MARKER}")
    return "\n".join(lines) + "\n"

def run_script(device, script, inline_limit):
    """Runs the script as a single shell command when small, otherwise pushes it to the device first."""
    if len(script.encode()) <= inline_limit:
        return device.shell(script)
    remote = f"/data/local/tmp/adbsync-{os.getpid()}.sh"
    device.sync.push(script.encode(), remote)
    try:
        return device.shell(["sh", remote])
    finally:
        device.shell(["rm", "-f", remote])

def main():
    cfg = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Syncs a local directory with a remote ADB device")
    parser.add_argument("source", type=Path, help="directory on the local machine")
    parser.add_argument("target", type=PurePosixPath, help="directory on the remote device")
    parser.add_argument("-d", "--device", default=cfg["device"] or None, help="ADB serial (default: first connected device)")
    parser.add_argument("-j", "--jobs", type=int, default=cfg["jobs"], help="parallel ADB connections (default: %(default)s)")
    parser.add_argument("--inline-limit", type=int, default=cfg["inline_limit"],
                        help="delete scripts up to this many bytes run inline, larger ones are pushed first (default: %(default)s)")
    parser.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("-n", "--dry-run", action="store_true", help="show what would change without touching the device")
    args = parser.parse_args()

    if not args.dry_run and not confirm(f"This will make {args.target} on the device match {args.source.resolve()}, deleting files that are not in it.", args.yes):
        ui.info("Cancelled")
        return

    device = adb.device(serial=args.device)
    ui.header("ADB sync", f"{device.serial}: {args.source} -> {args.target}")

    device.shell(["mkdir", "-p", str(args.target)])
    with ui.console.status("Reading the device"):
        remote = list_remote(device, args.target)
    with ui.console.status("Reading local files"):
        local = list_local(args.source)
    stale, push = plan(local, remote)
    ui.info(f"{len(remote):,} files on the device, {len(local):,} local: {len(stale):,} to delete, {len(push):,} to push")

    if args.dry_run:
        for rel in stale:
            ui.console.print(f"[err]-[/err] {escape(rel)}")
        for rel in push:
            ui.console.print(f"[ok]+[/ok] {escape(rel)}")
        return

    def remote_path(rel):
        return str(args.target / rel)

    if stale:
        script = build_delete_script(args.target, stale, remote)
        with ui.console.status(f"Deleting {len(stale):,} files ({len(script):,} byte script)"):
            output = run_script(device, script, args.inline_limit)
        if DONE_MARKER not in output:
            ui.warn(f"The delete script stopped early: {escape(output)}")

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        if push:
            with Progress(TextColumn("[progress.description]{task.description}"), BarColumn(bar_width=None),
                          DownloadColumn(), TransferSpeedColumn(), TimeRemainingColumn(), console=ui.console) as bar:
                overall = bar.add_task("Transferring", total=sum(local[rel].stat().st_size for rel in push))

                def send(rel):
                    with local[rel].open("rb") as f:
                        device.sync.push(ProgressReader(f, lambda n: bar.advance(overall, n)), remote_path(rel))

                list(pool.map(send, push))
    ui.ok("Sync complete")

if __name__ == "__main__":
    run(main)
