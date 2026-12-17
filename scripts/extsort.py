#!/usr/bin/env aerolaunch
# Moves every file under a directory into a top-level folder named after its extension.
import argparse
import shutil
from pathlib import Path

from aerolib import ui
from aerolib.cli import confirm, run
from aerolib.files import count_files, iter_files

def target_folder(path):
    return path.suffix.lstrip(".").lower() or "noext"

def free_name(folder, name):
    dest = folder / name
    n = 1
    while dest.exists():
        dest = folder / f"{Path(name).stem}_{n}{Path(name).suffix}"
        n += 1
    return dest

def main():
    parser = argparse.ArgumentParser(prog="extsort", description="Sort files recursively into folders by extension")
    parser.add_argument("path", nargs="?", default=".", help="directory to sort (default: .)")
    parser.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("-n", "--dry-run", action="store_true", help="show moves without doing them")
    args = parser.parse_args()

    root = Path(args.path).resolve()
    if not args.dry_run and not confirm(f"This will recursively move all files under {root} into folders named after their extension.", args.yes):
        ui.info("Cancelled")
        return

    moved = 0
    folders = set()
    total = count_files(root)
    for path in ui.track(iter_files(root), "Scanning" if args.dry_run else "Sorting files", total=total):
        folder = root / target_folder(path)
        if path.parent == folder:
            continue
        if args.dry_run:
            ui.change(path.relative_to(root), f"{folder.name}/")
            continue
        folder.mkdir(exist_ok=True)
        shutil.move(path, free_name(folder, path.name))
        moved += 1
        folders.add(folder)
    if not args.dry_run:
        ui.ok(f"Moved {moved} file(s) into {len(folders)} folder(s)")

if __name__ == "__main__":
    run(main)
