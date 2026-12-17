"""Streaming file walks and bounded parallel maps, so large trees never sit in memory as one list."""
import os
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from aerolib import ui


def iter_files(root, skip_hidden=True):
    """Yields files below root lazily, one directory at a time, in sorted order."""
    stack = [str(root)]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as entries:
                entries = sorted(entries, key=lambda e: e.name)
        except OSError:
            continue
        subfolders = []
        for entry in entries:
            if skip_hidden and entry.name.startswith("."):
                continue
            if entry.is_dir(follow_symlinks=False):
                subfolders.append(entry.path)
            elif entry.is_file(follow_symlinks=False):
                yield Path(entry.path)
        stack.extend(reversed(subfolders))


def count_files(root, skip_hidden=True, match=None):
    """Counts files by walking directories, without keeping any list. match filters on the file name."""
    count = 0
    with ui.console.status("Counting files") as status:
        stack = [str(root)]
        while stack:
            folder = stack.pop()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if skip_hidden and entry.name.startswith("."):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False) and (match is None or match(entry.name)):
                            count += 1
            except OSError:
                continue
            status.update(f"Counting files ({count:,} found)")
    return count


def bounded_map(func, items, workers):
    """Like ThreadPoolExecutor.map, but pulls from items lazily and keeps at most 2*workers jobs in flight."""
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()
        for item in items:
            pending.add(pool.submit(func, item))
            if len(pending) >= workers * 2:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    yield future.result()
        for future in wait(pending).done:
            yield future.result()
