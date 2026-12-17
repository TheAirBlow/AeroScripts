#!/usr/bin/env aerolaunch
# requires: curl_cffi
# Counts how many messages you and each DM partner sent, and ranks your DMs.
import argparse
import json
import os
import time
from pathlib import Path

from curl_cffi import requests
from rich import box
from rich.markup import escape
from rich.table import Table

from aerolib import config, ui
from aerolib.cli import run

NAME = config.link_name(__file__)
DEFAULTS = {"token": "", "top": 15}
API = "https://discord.com/api/v9"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) discord/0.0.122 "
              "Chrome/138.0.7204.251 Electron/37.6.0 Safari/537.36")

def api_get(session, url, **params):
    """GET that waits out rate limits and Discord's 'search index not ready' replies."""
    while True:
        resp = session.get(f"{API}{url}", params=params or None)
        if resp.status_code in (202, 429):
            wait = float(resp.json().get("retry_after", 5)) + 0.25
            ui.console.print(f"[warn]Waiting {wait:.1f}s ({'rate limited' if resp.status_code == 429 else 'search index warming up'})[/warn]")
            time.sleep(wait)
            continue
        if resp.status_code == 401:
            ui.fail("Discord rejected the token")
        return resp

def count_messages(session, channel_id, author_id):
    resp = api_get(session, f"/channels/{channel_id}/messages/search", author_id=author_id)
    return resp.json().get("total_results", 0) if resp.status_code == 200 else 0

def load_previous(path):
    try:
        return {entry["id"]: entry for entry in json.loads(Path(path).read_text(encoding="utf-8"))}
    except (OSError, ValueError, KeyError):
        return {}

def show_table(entries, top):
    table = Table(title=f"Top {min(top, len(entries))} DMs by total messages", box=box.ROUNDED)
    table.add_column("#", justify="right", style="muted")
    table.add_column("User", style="name")
    table.add_column("Me", justify="right", style="accent")
    table.add_column("Them", justify="right", style="info")
    table.add_column("Total", justify="right", style="name")
    for rank, e in enumerate(entries[:top], 1):
        display, username = escape(e["display_name"]), escape(e["username"])
        name = display if display == username else f"{display} [muted]({username})[/muted]"
        table.add_row(str(rank), name, f"{e['me']:,}", f"{e['them']:,}", f"{e['total']:,}")
    ui.console.print(table)

def main():
    cfg = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Count messages in every DM and rank them")
    parser.add_argument("-t", "--token", default=cfg["token"] or os.environ.get("DISCORD_TOKEN", ""),
                        help="Discord user token (default: config 'token' or $DISCORD_TOKEN)")
    parser.add_argument("-o", "--output", default="dm_ranking.json", help="result file (default: %(default)s)")
    parser.add_argument("-n", "--limit", type=int, help="only scan the N most recent DMs")
    parser.add_argument("--resume", action="store_true", help="skip DMs already present in the output file")
    parser.add_argument("--top", type=int, default=cfg["top"], help="rows to show in the summary (default: %(default)s)")
    args = parser.parse_args()
    if not args.token:
        ui.fail(f"No token. Pass --token, set $DISCORD_TOKEN or run: aerocli config {NAME} set token ...")

    ui.header("DM ranking", "counts messages per DM through Discord's search API")
    session = requests.Session()
    session.headers.update({"Authorization": args.token, "User-Agent": USER_AGENT})

    me = api_get(session, "/users/@me").json()
    ui.ok(f"Signed in as [name]{escape(me['username'])}[/name]")
    channels = [c for c in api_get(session, "/users/@me/channels").json() if c["type"] == 1 and c.get("recipients")]
    channels.sort(key=lambda c: int(c.get("last_message_id") or 0), reverse=True)
    if args.limit:
        channels = channels[:args.limit]

    done = load_previous(args.output) if args.resume else {}
    todo = [c for c in channels if c["recipients"][0]["id"] not in done]
    ui.info(f"{len(channels)} DMs found, {len(todo)} to scan")

    results = dict(done)
    try:
        with ui.progress() as bar:
            task = bar.add_task("Scanning DMs", total=len(todo))
            for channel in todo:
                user = channel["recipients"][0]
                name = user.get("global_name") or user["username"]
                bar.update(task, description=f"Scanning [name]{escape(name)}[/name]")
                mine = count_messages(session, channel["id"], me["id"])
                theirs = count_messages(session, channel["id"], user["id"])
                if mine + theirs:
                    results[user["id"]] = {"id": user["id"], "username": user["username"], "display_name": name,
                                           "me": mine, "them": theirs, "total": mine + theirs}
                bar.advance(task)
    finally:
        entries = sorted(results.values(), key=lambda e: e["total"], reverse=True)
        Path(args.output).write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")

    ui.ok(f"Saved {len(entries)} entries to {ui.path(args.output)}")
    show_table(entries, args.top)

if __name__ == "__main__":
    run(main)
