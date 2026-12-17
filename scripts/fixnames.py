#!/usr/bin/env aerolaunch
# 1. fixes broken unicode filenames and directory names e.g. mojibake from incorrectly extracted archives
# 2. fixes uppercase extensions and forces them to lowercase to make sure everything works correctly with e.g. scompress
# 3. renames .jpe and .jfif to .jpeg for better compatibility
import argparse
import os
import uuid

from aerolib import ui
from aerolib.cli import confirm, run

SKIP_DIRS = {b".git", b".venv", b"__pycache__"}
EXT_ALIASES = {b".jpe": b".jpeg", b".jfif": b".jpeg"}

def is_utf8(name):
    try:
        name.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False

def rename(src, dst, dry_run):
    ui.change(os.fsdecode(src), os.fsdecode(dst))
    if not dry_run:
        os.rename(src, dst)

def main():
    parser = argparse.ArgumentParser(prog="fixnames", description="Fix mojibake filenames and uppercase extensions")
    parser.add_argument("path", nargs="?", default=".", help="directory to fix (default: .)")
    parser.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("-n", "--dry-run", action="store_true", help="show renames without doing them")
    args = parser.parse_args()

    if not args.dry_run and not confirm(f"This will recursively rename files under {os.path.abspath(args.path)}.", args.yes):
        ui.info("Cancelled")
        return

    for root, dirs, files in os.walk(os.fsencode(args.path), topdown=False):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for filename in files:
            path = os.path.join(root, filename)
            name, ext = os.path.splitext(filename)
            if not is_utf8(filename):
                filename = str(uuid.uuid4()).encode() + ext
                rename(path, os.path.join(root, filename), args.dry_run)
                path = os.path.join(root, filename)
                name = os.path.splitext(filename)[0]
            new_ext = EXT_ALIASES.get(ext.lower(), ext.lower())
            if ext != new_ext:
                rename(path, os.path.join(root, name + new_ext), args.dry_run)
        for dirname in dirs:
            if not is_utf8(dirname):
                rename(os.path.join(root, dirname), os.path.join(root, str(uuid.uuid4()).encode()), args.dry_run)

if __name__ == "__main__":
    run(main)
