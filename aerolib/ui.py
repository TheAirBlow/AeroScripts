"""Rich output helpers shared by all scripts."""
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import (
    BarColumn, MofNCompleteColumn, Progress, SpinnerColumn, TaskProgressColumn,
    TextColumn, TimeElapsedColumn, TimeRemainingColumn,
)
from rich.theme import Theme

# Every color in the project goes through these purposes, so the look can be changed in one place.
THEME = Theme({
    "ok": "green",                  # success, savings, positive values
    "err": "bold red",              # errors, failures, negative values
    "warn": "yellow",               # warnings and findings that need attention
    "info": "cyan",                 # neutral information and progress
    "accent": "magenta",            # headers, borders and secondary highlights
    "path": "bright_blue",          # file paths and URLs
    "name": "bold",                 # names of things the user cares about
    "muted": "dim",                 # secondary text
    "table.header": "bold magenta",
})
console = Console(theme=THEME)
err_console = Console(stderr=True, theme=THEME)

def path(value):
    return f"[path]{escape(str(value))}[/path]"

def ok(message):
    console.print(f"[ok]✔[/ok] {message}")

def info(message):
    console.print(f"[info]•[/info] {message}")

def warn(message):
    err_console.print(f"[warn]![/warn] {message}")

def fail(message, code=1):
    err_console.print(f"[err]✖[/err] {message}")
    raise SystemExit(code)

def header(title, subtitle=None):
    body = f"[name]{escape(title)}[/name]" + (f"\n[muted]{escape(subtitle)}[/muted]" if subtitle else "")
    console.print(Panel.fit(body, border_style="accent", padding=(0, 2)))

def progress(**kwargs):
    """Progress bar with spinner, counts, elapsed time and ETA."""
    return Progress(
        SpinnerColumn(style="info"),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=None, complete_style="info", finished_style="ok"),
        TaskProgressColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
        **kwargs,
    )

def track(iterable, description, total=None):
    """Yields items from iterable while drawing a progress bar."""
    if total is None:
        total = len(iterable)
    with progress() as bar:
        task = bar.add_task(description, total=total)
        for item in iterable:
            yield item
            bar.advance(task)

def change(src, dst):
    console.print(f"{path(src)} [muted]→[/muted] {path(dst)}")
