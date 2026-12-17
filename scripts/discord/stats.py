#!/usr/bin/env aerolaunch
# requires: torch transformers datasets
# Turns DiscordChatExporter CSV files into message, reaction and sentiment statistics.
import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

from rich import box
from rich.markup import escape
from rich.table import Table

from aerolib import config, ui
from aerolib.cli import run

NAME = config.link_name(__file__)
DEFAULTS = {"model": "tabularisai/multilingual-sentiment-analysis", "batch_size": 64, "top_messages": 50}
REACTION_RE = re.compile(r"\s*(.+?)\s*\((\d+)\)\s*$")
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

@lru_cache(maxsize=10000)
def parse_reactions(raw):
    """Parses 'emoji (count), emoji (count)' into [(emoji, count)]."""
    out = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            m = REACTION_RE.match(part)
            out.append((m.group(1).strip(), int(m.group(2))) if m else (part, 1))
    return out

def find_csvs(inputs):
    files = []
    for item in inputs:
        path = Path(item)
        files += sorted(path.rglob("*.csv")) if path.is_dir() else [path]
    return files

class Collected:
    def __init__(self):
        self.messages = defaultdict(list)
        self.rxn_counts = defaultdict(Counter)
        self.rxn_presence = defaultdict(Counter)
        self.rxn_max = defaultdict(Counter)
        self.rxn_top = defaultdict(list)
        self.per_day = Counter()
        self.per_day_author = defaultdict(Counter)

    def add_row(self, row):
        author = (row.get("Author") or row.get("AuthorID") or "Unknown").strip()
        text = (row.get("Content") or "").strip()
        date_raw = (row.get("Date") or "").strip()
        day = DATE_RE.match(date_raw)
        if text:
            self.messages[author].append(text)
            if day:
                self.per_day[day.group(1)] += 1
                self.per_day_author[author][day.group(1)] += 1
        reactions = parse_reactions(row.get("Reactions") or "")
        attachments = row["Attachments"].split(",") if row.get("Attachments") else []
        for label in {label for label, _ in reactions}:
            self.rxn_presence[label][author] += 1
        for label, count in reactions:
            self.rxn_counts[label][author] += count
            self.rxn_max[label][author] = max(self.rxn_max[label][author], count)
            self.rxn_top[label].append({"author": author, "count": count, "date": date_raw,
                                        "content": text, "attachments": attachments})

    @property
    def total_messages(self):
        return sum(len(v) for v in self.messages.values())

def read_csvs(files):
    data = Collected()
    for path in ui.track(files, "Reading CSV files"):
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                data.add_row(row)
    return data

def classify_sentiment(messages, model, batch_size):
    """Returns {author: Counter(label)} using a transformers text-classification model."""
    import torch
    from datasets import Dataset
    from transformers import pipeline
    from transformers.pipelines.pt_utils import KeyDataset

    device = 0 if torch.cuda.is_available() else ("mps" if torch.backends.mps.is_available() else -1)
    with ui.console.status(f"Loading [name]{escape(model)}[/name] on {'GPU' if device == 0 else 'MPS' if device == 'mps' else 'CPU'}"):
        pipe = pipeline("text-classification", model=model, device=device, truncation=True, padding=True, max_length=512)
        if device == 0:
            pipe.model = pipe.model.half()

    records = [{"author": a, "text": t} for a, texts in messages.items() for t in texts]
    dataset = Dataset.from_list(records)
    counts = defaultdict(Counter)
    outputs = pipe(KeyDataset(dataset, "text"), batch_size=batch_size if device != -1 else 8, truncation=True, padding=True)
    for output, sample in ui.track(zip(outputs, dataset), "Analyzing sentiment", total=len(dataset)):
        counts[sample["author"]][output["label"]] += 1
    return counts

def compile_stats(data, sentiment):
    stats = {}
    for author, texts in data.messages.items():
        c = sentiment.get(author, Counter())
        stats[author] = {
            "messages_total": len(texts),
            "sentiment": {"positive": c["Positive"] + c["Very Positive"], "neutral": c["Neutral"],
                          "negative": c["Negative"] + c["Very Negative"]},
            "reactions": {},
            "messages_per_day": dict(data.per_day_author.get(author, {})),
        }
    for label, counts in data.rxn_counts.items():
        for author, total in counts.items():
            if author in stats:
                stats[author]["reactions"][label] = {
                    "total": total, "unique_msgs": data.rxn_presence[label][author],
                    "max_in_single_message": data.rxn_max[label][author]}
    return stats

def top_reaction_messages(data, limit):
    return {label: sorted(msgs, key=lambda m: m["count"], reverse=True)[:limit] for label, msgs in data.rxn_top.items()}

def show_summary(stats, top, with_sentiment):
    table = Table(title=f"Top {top} authors", box=box.ROUNDED)
    table.add_column("Author", style="name")
    table.add_column("Messages", justify="right", style="name")
    if with_sentiment:
        table.add_column("Positive", justify="right", style="ok")
        table.add_column("Neutral", justify="right", style="muted")
        table.add_column("Negative", justify="right", style="err")
    for author, s in sorted(stats.items(), key=lambda kv: -kv[1]["messages_total"])[:top]:
        total = s["messages_total"] or 1
        sentiment = s["sentiment"]
        shares = [f"{sentiment[k] / total:.0%}" for k in ("positive", "neutral", "negative")] if with_sentiment else []
        table.add_row(escape(author), f"{s['messages_total']:,}", *shares)
    ui.console.print(table)

def main():
    cfg = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Analyze DiscordChatExporter CSV files")
    parser.add_argument("inputs", nargs="*", default=["."], help="CSV files or directories to scan recursively (default: .)")
    parser.add_argument("-o", "--output", default="stats.json", help="result file (default: %(default)s)")
    parser.add_argument("--model", default=cfg["model"], help="sentiment model (default: %(default)s)")
    parser.add_argument("--batch-size", type=int, default=cfg["batch_size"], help="GPU batch size (default: %(default)s)")
    parser.add_argument("--top-messages", type=int, default=cfg["top_messages"], help="most reacted messages kept per reaction (default: %(default)s)")
    parser.add_argument("--no-sentiment", action="store_true", help="skip the sentiment model (fast, no GPU needed)")
    parser.add_argument("--top", type=int, default=10, help="authors shown in the summary (default: %(default)s)")
    args = parser.parse_args()

    ui.header("Chat statistics", "message counts, reactions and sentiment per author")
    files = find_csvs(args.inputs)
    if not files:
        ui.fail("No CSV files found")
    data = read_csvs(files)
    if not data.total_messages:
        ui.fail("No messages found in the CSV files")
    ui.ok(f"Loaded [name]{data.total_messages:,}[/name] messages from {len(files)} file(s) by {len(data.messages):,} authors")

    sentiment = {} if args.no_sentiment else classify_sentiment(data.messages, args.model, args.batch_size)
    stats = compile_stats(data, sentiment)
    result = {"messages_per_day": dict(data.per_day), "reactions": top_reaction_messages(data, args.top_messages), "stats": stats}
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    ui.ok(f"Saved results to {ui.path(args.output)}")
    show_summary(stats, args.top, not args.no_sentiment)

if __name__ == "__main__":
    run(main)
