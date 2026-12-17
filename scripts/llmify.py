#!/usr/bin/env aerolaunch
# Combines files and folders into one LLM-friendly markdown prompt on stdout.
import argparse
from pathlib import Path

from aerolib import config, ui
from aerolib.cli import run

NAME = "llmify"
DEFAULTS = {"ignore": [".git", "__pycache__", ".DS_Store", "venv", ".venv", ".env", ".idea", "LICENCE", "LICENSE"]}

def main():
    d = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Convert files into a single LLM-friendly prompt")
    parser.add_argument("paths", nargs="+", help="files and directories to include")
    parser.add_argument("-e", "--exclude", nargs="+", default=[], help="extra names to exclude (added to the config list)")
    args = parser.parse_args()

    ignore = set(d["ignore"]) | set(args.exclude)
    for path_str in args.paths:
        root = Path(path_str)
        if not root.exists():
            ui.fail(f"{ui.path(path_str)} does not exist")
        for p in sorted(root.rglob("*")) if root.is_dir() else [root]:
            if p.is_dir() or any(part in ignore for part in p.parts):
                continue
            content = p.read_text(encoding="utf-8", errors="replace").replace("```", "``\\`")
            print(f"`{p}`:\n```\n{content}\n```\n")

if __name__ == "__main__":
    run(main)
