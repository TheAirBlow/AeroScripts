#!/usr/bin/env aerolaunch
# Recursively renames files to their MD5 hash.
import argparse
import hashlib
import shutil
from pathlib import Path

from aerolib import config
from aerolib import ui
from aerolib.cli import confirm, run
from aerolib.files import count_files, iter_files

NAME = "hashify"
DEFAULTS = {"prefix": "sus_"}

def compute_hash(path):
    digest = hashlib.md5()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as e:
        ui.warn(f"Cannot read {ui.path(path)}: {e}")
        return None
    return digest.hexdigest()

def main():
    d = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Recursively renames files to their MD5 hash")
    parser.add_argument("path", nargs="?", default=".", help="directory to process (default: .)")
    parser.add_argument("-y", "--yes", "--skip-warning", dest="yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("-f", "--flat", action="store_true", help="flatten the directory structure into PATH")
    parser.add_argument("-n", "--dry-run", action="store_true", help="show renames without doing them")
    parser.add_argument("--prefix", default=d["prefix"], help="filename prefix (default: %(default)r)")
    args = parser.parse_args()

    root = Path(args.path).resolve()
    if not args.dry_run and not confirm(f"This will recursively rename and move ALL files under {root}.", args.yes):
        ui.info("Cancelled")
        return

    for path in ui.track(iter_files(root, skip_hidden=False), "Hashing files", total=count_files(root, skip_hidden=False)):
        if not path.exists():
            continue
        file_hash = compute_hash(path)
        if not file_hash:
            continue
        new_path = (root if args.flat else path.parent) / f"{args.prefix}{file_hash}{path.suffix}"
        if path == new_path:
            continue
        ui.change(path.relative_to(root), new_path.relative_to(root))
        if not args.dry_run:
            try:
                shutil.move(path, new_path)
            except OSError as e:
                ui.warn(f"Cannot move {ui.path(path)}: {e}")

if __name__ == "__main__":
    run(main)
