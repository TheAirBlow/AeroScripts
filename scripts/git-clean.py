#!/usr/bin/env aerolaunch
# Runs 'git clean -Xdf' in every git repository below a directory.
import argparse
import os
import subprocess
from pathlib import Path

from rich.markup import escape
from rich.panel import Panel

from aerolib import ui
from aerolib.cli import confirm, run

def find_repos(root, max_depth):
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        if ".git" in dirnames or ".git" in filenames:
            yield Path(dirpath)
        dirnames[:] = [d for d in dirnames if d != ".git"] if max_depth is None or depth < max_depth else []

def main():
    parser = argparse.ArgumentParser(prog="git-clean", description="Recursively clean ignored files from git repositories")
    parser.add_argument("path", nargs="?", default=".", help="directory to search (default: .)")
    parser.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("-n", "--dry-run", action="store_true", help="only list what would be removed")
    parser.add_argument("-d", "--max-depth", type=int, default=None, help="how deep to look for repositories")
    args = parser.parse_args()

    root = Path(args.path)
    if not args.dry_run and not confirm(f"This will remove ALL .gitignored files from every git repository under {root.resolve()}.", args.yes):
        ui.info("Cancelled")
        return

    flags = "-Xdn" if args.dry_run else "-Xdf"
    repos = removed = 0
    with ui.progress() as bar:
        task = bar.add_task("Looking for repositories", total=None)
        for repo in find_repos(root, args.max_depth):
            repos += 1
            bar.update(task, description=f"Cleaning {escape(repo.name)}")
            result = subprocess.run(["git", "-C", str(repo), "clean", flags], capture_output=True, text=True)
            lines = [line for line in result.stdout.splitlines() if line]
            if result.returncode:
                ui.warn(f"{ui.path(repo)}: {escape(result.stderr.strip())}")
            elif lines:
                removed += len(lines)
                ui.console.print(Panel("\n".join(escape(line) for line in lines), title=str(repo), title_align="left", border_style="muted"))
            bar.advance(task)
    if not repos:
        ui.info("No git repositories found")
        return
    ui.ok(f"{removed} item(s) {'would be removed' if args.dry_run else 'removed'} in {repos} repositories")

if __name__ == "__main__":
    run(main)
