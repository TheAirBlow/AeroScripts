#!/usr/bin/env aerolaunch
# requires: matplotlib
# Renders leaderboards, daily activity charts and top reacted messages from discord-stats output.
import argparse
import json
import logging
import re
import unicodedata
import warnings
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager  # noqa: E402
from rich import box  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.table import Table  # noqa: E402
from rich.console import Console  # noqa: E402

from aerolib import config, ui  # noqa: E402
from aerolib.cli import run  # noqa: E402

NAME = config.link_name(__file__)
DEFAULTS = {"emoji_font": "", "min_messages": 200, "reactions": ["✅", "💎", "🔥", "🥶"], "top_messages": 25}
DPI = 180

def snake_case(name):
    """Filesystem-safe name for a reaction; custom emoji fall back to their Unicode names."""
    if all(ord(ch) < 128 for ch in name):
        parts = re.sub(r"[^0-9a-zA-Z]+", "_", name)
    else:
        parts = "_".join(unicodedata.name(ch, ch).lower().replace(" ", "_") for ch in name)
    return re.sub(r"_+", "_", parts).strip("_").lower() or "unknown"

def format_value(v):
    if isinstance(v, float):
        if v == 0:
            return "0"
        return (f"{v:.6f}" if abs(v) < 1 else f"{v:.2f}").rstrip("0").rstrip(".")
    return f"{int(v)}"

def plot_leaderboard(values, title, label, outfile):
    """Horizontal bar chart of {name: value}, highest first."""
    if not values:
        return
    items = sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
    names = [f"{i + 1}. {name}" for i, (name, _) in enumerate(items)]
    vals = [v for _, v in items]
    vmax = max(vals) or 1.0
    fig, ax = plt.subplots(figsize=(9, max(4, 0.34 * len(items) + 2)), dpi=DPI)
    ax.barh(range(len(items)), vals)
    ax.set_yticks(range(len(items)))
    ax.set_yticklabels(names, fontsize=9)
    ax.invert_yaxis()
    ax.set_xlabel(label)
    ax.set_title(title, loc="left", pad=12, fontsize=12, fontweight="bold")
    for y, v in enumerate(vals):
        ax.text(v + vmax * 0.01, y, format_value(v), va="center", fontsize=8)
    for side in ("right", "top", "left"):
        ax.spines[side].set_visible(False)
    ax.grid(axis="x", linestyle=":", alpha=0.35)
    ax.margins(y=0)
    fig.subplots_adjust(left=0.25, right=0.97, top=0.96, bottom=0.03)
    fig.savefig(outfile, bbox_inches="tight")
    plt.close(fig)

def daily_series(counter):
    """Fills gaps in a {YYYY-MM-DD: count} mapping so the line has one point per day."""
    if not counter:
        return [], []
    parsed = {datetime.strptime(d, "%Y-%m-%d").date(): v for d, v in counter.items()}
    day, last = min(parsed), max(parsed)
    dates, values = [], []
    while day <= last:
        dates.append(datetime.combine(day, datetime.min.time()))
        values.append(parsed.get(day, 0))
        day += timedelta(days=1)
    return dates, values

def plot_daily(series_by_name, title, outfile, highlight=None):
    fig = plt.figure(figsize=(15, 5 if highlight else 4), dpi=DPI)
    for name, counter in series_by_name.items():
        dates, values = daily_series(counter)
        if dates:
            plt.plot(dates, values, alpha=0.25 if highlight else 1, linewidth=1 if highlight else 2)
    if highlight:
        dates, values = daily_series(highlight)
        plt.plot(dates, values, linewidth=3, label="Global")
        plt.legend()
    plt.title(title, loc="left", fontweight="bold")
    plt.xlabel("Date")
    plt.ylabel("Messages")
    plt.grid(alpha=0.3, linestyle=":")
    plt.tight_layout()
    fig.savefig(outfile)
    plt.close(fig)

def write_reaction_messages(reactions_data, reactions, top, outfile):
    """Writes the most reacted messages per reaction as boxed panels."""
    with open(outfile, "w", encoding="utf-8") as f:
        out = Console(file=f, width=100, color_system=None)
        for reaction in reactions:
            out.print(f"Top {top} messages for reaction {reaction}\n")
            messages = sorted(reactions_data.get(reaction, []), key=lambda m: -m["count"])[:top]
            for idx, m in enumerate(messages, 1):
                body = m["content"] + "".join(f"\n- {a}" for a in m["attachments"])
                out.print(Panel(body, title=f"#{idx} {m['author']} | {m['count']} reactions | {m['date']}",
                                title_align="left", box=box.ROUNDED))
            out.print()

def sentiment_percentages(stats):
    pct = {kind: {} for kind in ("positive", "neutral", "negative")}
    for author, data in stats.items():
        total = data["messages_total"] or 1
        for kind in pct:
            pct[kind][author] = data["sentiment"][kind] / total * 100
    return pct

def reaction_leaderboards(stats, sentiment_authors, reactions):
    totals, rpm, rpm_unique, peak = (defaultdict(Counter) for _ in range(4))
    for author, data in stats.items():
        msg_total = data.get("messages_total", 1) or 1
        for rxn, r in data["reactions"].items():
            if rxn not in reactions:
                continue
            totals[rxn][author] += r.get("total", 0)
            peak[rxn][author] = max(peak[rxn][author], r.get("max_in_single_message", 0))
            if author in sentiment_authors:
                rpm[rxn][author] += r.get("total", 0) / msg_total
                rpm_unique[rxn][author] += r.get("unique_msgs", 0) / msg_total
    return totals, rpm, rpm_unique, peak

def main():
    cfg = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Render charts from discord-stats output")
    parser.add_argument("input", nargs="?", default="stats.json", help="file from discord-stats (default: %(default)s)")
    parser.add_argument("-o", "--output", default="charts", help="output directory (default: %(default)s)")
    parser.add_argument("--emoji-font", default=cfg["emoji_font"], help="path to an emoji .ttf, e.g. NotoEmoji-Regular.ttf")
    parser.add_argument("--min-messages", type=int, default=cfg["min_messages"], help="ignore authors with fewer messages (default: %(default)s)")
    parser.add_argument("-r", "--reactions", nargs="+", default=cfg["reactions"], help="reactions to chart (default: %(default)s)")
    parser.add_argument("--top-messages", type=int, default=cfg["top_messages"], help="messages listed per reaction (default: %(default)s)")
    args = parser.parse_args()

    source = Path(args.input)
    if not source.exists():
        ui.fail(f"{ui.path(source)} not found. Run discord-stats first.")
    full = json.loads(source.read_text(encoding="utf-8"))

    logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
    warnings.filterwarnings("ignore", message="Glyph .* missing")
    if args.emoji_font:
        font_manager.fontManager.addfont(args.emoji_font)
    plt.rcParams["font.family"] = ["Noto Sans", "Noto Emoji", "DejaVu Sans"]

    out = Path(args.output)
    for sub in ("", "reactions", "messages"):
        (out / sub).mkdir(parents=True, exist_ok=True)

    all_stats = full.get("stats", {})
    stats = {a: s for a, s in all_stats.items() if s.get("messages_total", 0) >= args.min_messages}
    per_day_author = {a: s.get("messages_per_day", {}) for a, s in stats.items()}
    sentiment_stats = {a: s for a, s in stats.items() if "#" not in a}
    ui.header("Chat charts", f"{len(stats)} of {len(all_stats)} authors have at least {args.min_messages} messages")
    if not stats:
        ui.fail("No authors left after filtering, lower --min-messages")

    plot_leaderboard({a: s["messages_total"] for a, s in stats.items()}, "Messages Sent", "Messages", out / "messages_per_author.png")
    write_reaction_messages(full.get("reactions", {}), args.reactions, args.top_messages, out / "reaction_messages.txt")

    for kind, values in sentiment_percentages(sentiment_stats).items():
        plot_leaderboard(values, f"{kind.title()} Sentiment (%)", f"{kind.title()} %", out / f"sentiment_{kind}.png")

    totals, rpm, rpm_unique, peak = reaction_leaderboards(stats, sentiment_stats, args.reactions)
    for rxn in ui.track(sorted(totals), "Reaction leaderboards", total=len(totals)):
        name = snake_case(rxn)
        plot_leaderboard(totals[rxn], f"{rxn} — Total Reactions", "Reactions", out / "reactions" / f"{name}_total.png")
        plot_leaderboard(rpm[rxn], f"{rxn} — Reactions per message (RPM)", "RPM", out / "reactions" / f"{name}_rpm.png")
        plot_leaderboard(rpm_unique[rxn], f"{rxn} — Reactions per unique message (RPM Unique)", "RPM Unique", out / "reactions" / f"{name}_rpm_unique.png")
        plot_leaderboard(peak[rxn], f"{rxn} — Max Reactions on a single message", "Max Count", out / "reactions" / f"{name}_max.png")

    global_day = full.get("messages_per_day", {})
    plot_daily({"Global": global_day}, "Messages Sent Per Day (Global)", out / "messages_per_day.png")
    plot_daily(per_day_author, "Messages Per Day — All Users", out / "messages_per_day_all.png", highlight=global_day)
    for author, counter in ui.track(list(per_day_author.items()), "Per-user activity"):
        if counter:
            safe = re.sub(r"[^\w.-]+", "_", author)
            plot_daily({author: counter}, f"Messages Per Day — {author}", out / "messages" / f"{safe}_per_day.png")

    table = Table(title="Generated files", box=box.ROUNDED)
    table.add_column("Folder")
    table.add_column("Files", justify="right")
    for sub in ("", "reactions", "messages"):
        folder = out / sub
        table.add_row(str(folder), str(sum(1 for p in folder.iterdir() if p.is_file())))
    ui.console.print(table)

if __name__ == "__main__":
    run(main)
