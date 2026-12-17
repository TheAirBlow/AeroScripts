#!/usr/bin/env aerolaunch
# requires: PyGithub
# Scans GitHub repos of users/orgs for swear words.
import argparse
import os
import re
import shutil
import subprocess
import tempfile

from github import Github
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax

from aerolib import config, ui
from aerolib.cli import run

NAME = "swearscan"
DEFAULTS = {
    "token": "",
    "context": 3,
    "keywords": [r"f[u*]ck", r"sh[i*]t", r"bitch", r"retard"],
    "ignore_ext": [".png", ".jpg", ".jpeg", ".zip", ".gz", ".exe", ".dll", ".pdf", ".mp4", ".pyc"],
}

def get_repos(gh, target_name):
    try:
        return gh.get_organization(target_name).get_repos()
    except Exception:
        try:
            return gh.get_user(target_name).get_repos()
        except Exception as e:
            ui.warn(f"Skipping {escape(target_name)}: {escape(str(e))}")
            return []

def scan_repo(repo, repo_path, pattern, context, ignore_ext):
    matches = 0
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d != ".git"]
        for file in files:
            if file.lower().endswith(ignore_ext):
                continue
            full_path = os.path.join(root, file)
            try:
                with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()
            except OSError:
                continue
            for idx, line in enumerate(lines):
                if not pattern.search(line):
                    continue
                start, end = max(0, idx - context), min(len(lines), idx + context + 1)
                snippet = Syntax("".join(lines[start:end]), Syntax.guess_lexer(file, "".join(lines[start:end])),
                                 line_numbers=True, start_line=start + 1, highlight_lines={idx + 1}, theme="ansi_dark")
                title = f"{repo.name}/{os.path.relpath(full_path, repo_path)}:{idx + 1}"
                ui.console.print(Panel(snippet, title=escape(title), title_align="left", border_style="warn"))
                matches += 1
    return matches

def main():
    cfg = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Scan GitHub repos for swear words across multiple users/orgs")
    parser.add_argument("targets", nargs="+", help="GitHub usernames or org names")
    parser.add_argument("-c", "--context", type=int, default=cfg["context"], help="lines of context to show (default: %(default)s)")
    args = parser.parse_args()

    token = cfg["token"] or os.environ.get("GITHUB_TOKEN")
    if not token:
        ui.fail(f"GitHub token required: set GITHUB_TOKEN or run 'aerocli config {NAME} set token ...'")

    gh = Github(token)
    pattern = re.compile(r"\b(" + "|".join(cfg["keywords"]) + r")\b", re.IGNORECASE)
    ignore_ext = tuple(cfg["ignore_ext"])
    work_dir = tempfile.mkdtemp()
    total = 0
    try:
        for target in args.targets:
            ui.console.rule(f"[name]{escape(target)}[/name]")
            for repo in get_repos(gh, target):
                if repo.fork:
                    continue
                repo_path = os.path.join(work_dir, repo.name)
                shutil.rmtree(repo_path, ignore_errors=True)
                auth_url = repo.clone_url.replace("https://", f"https://{token}@")
                with ui.console.status(f"Cloning [name]{escape(repo.full_name)}[/name]"):
                    clone = subprocess.run(["git", "clone", "--depth", "1", "--quiet", auth_url, repo_path], capture_output=True)
                if clone.returncode:
                    ui.warn(f"Could not clone {escape(repo.full_name)}")
                    continue
                found = scan_repo(repo, repo_path, pattern, args.context, ignore_ext)
                total += found
                ui.console.print(f"[ok]✔[/ok] {escape(repo.full_name)}: {found} match(es)" if found else f"[muted]✔ {escape(repo.full_name)}: clean[/muted]")
        ui.ok(f"{total} match(es) in total")
    finally:
        shutil.rmtree(work_dir)

if __name__ == "__main__":
    run(main)
