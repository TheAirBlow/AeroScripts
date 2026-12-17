#!/usr/bin/env aerolaunch
# Recursively shrinks images, gifs and videos. Defaults come from the scompress config.
import argparse
import os
import subprocess
import tempfile
from pathlib import Path
from threading import Lock

from rich import box
from rich.filesize import decimal
from rich.table import Table

from aerolib import config, ui
from aerolib.cli import confirm, run
from aerolib.files import bounded_map, count_files, iter_files

NAME = "scompress"
DEFAULTS = {
    "jobs": 8,
    "image_max": "1920x1080",
    "image_quality": 90,
    "gif_max": "4800x1620",
    "gif_delay": 4,
    "video_max_width": 1080,
    "video_max_height": 2400,
    "video_codec": "hevc_nvenc",
    "audio_codec": "aac",
}
IMAGE_EXTS = {".png", ".jpg", ".jpe", ".jpeg", ".jfif"}
VIDEO_EXTS = {".mp4", ".mov", ".wmv", ".mkv", ".webm"}
KINDS = ("images", "gifs", "videos")

def sh(cmd):
    return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0

def tmp_path(directory, suffix):
    fd, name = tempfile.mkstemp(dir=directory, suffix=suffix)
    os.close(fd)
    return Path(name)

def compress_image(path, cfg):
    out = path.with_suffix(".webp")
    tmp = tmp_path(path.parent, ".png")
    try:
        ok = (sh(["magick", str(path), "-resize", cfg.image_max + ">", str(tmp)])
              and sh(["cwebp", "-q", str(cfg.image_quality), "-m", "0", "-quiet", "-mt", str(tmp), "-o", str(out)]))
    finally:
        tmp.unlink(missing_ok=True)
    return out if ok else None

def compress_gif(path, cfg):
    out = path.with_suffix(".webp")
    return out if sh(["magick", str(path), "-resize", cfg.gif_max + ">", "-delay", str(cfg.gif_delay), str(out)]) else None

def compress_video(path, cfg):
    out = path.with_suffix(".mp4")
    w, h = cfg.video_max_width, cfg.video_max_height
    scale = f"scale='min({w},iw*min({w}/iw,{h}/ih))':'min({h},ih*min({w}/iw,{h}/ih))'"
    tmp = tmp_path(path.parent, ".mp4")
    try:
        if not sh(["ffmpeg", "-y", "-i", str(path), "-vf", scale, "-c:v", cfg.video_codec, "-c:a", cfg.audio_codec, str(tmp)]):
            return None
        os.replace(tmp, out)
        return out
    finally:
        tmp.unlink(missing_ok=True)

COMPRESSORS = {"images": compress_image, "gifs": compress_gif, "videos": compress_video}

def kind_of(path):
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXTS:
        return "images"
    if ext == ".gif":
        return "gifs"
    return "videos" if ext in VIDEO_EXTS else None

def process(kind, path, cfg):
    """Compresses one file and removes the original on success. Returns (old size, new size) or None."""
    before = path.stat().st_size
    out = COMPRESSORS[kind](path, cfg)
    if out is None:
        ui.warn(f"Failed: {ui.path(path)}")
        return None
    after = out.stat().st_size
    if out != path:
        path.unlink()
    return before, after

def parse_args():
    d = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Recursively compress images, gifs and videos")
    parser.add_argument("path", nargs="?", default=".", help="directory to process (default: .)")
    parser.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("-n", "--dry-run", action="store_true", help="list files without touching them")
    parser.add_argument("--skip", nargs="+", choices=KINDS, default=[], help="kinds to leave alone")
    parser.add_argument("-j", "--jobs", type=int, default=d["jobs"], help="parallel image jobs (default: %(default)s)")
    parser.add_argument("--image-max", default=d["image_max"], help="max image size WxH (default: %(default)s)")
    parser.add_argument("--image-quality", type=int, default=d["image_quality"], help="webp quality (default: %(default)s)")
    parser.add_argument("--gif-max", default=d["gif_max"], help="max gif size WxH (default: %(default)s)")
    parser.add_argument("--gif-delay", type=int, default=d["gif_delay"], help="gif frame delay in ticks (default: %(default)s)")
    parser.add_argument("--video-max-width", type=int, default=d["video_max_width"], help="(default: %(default)s)")
    parser.add_argument("--video-max-height", type=int, default=d["video_max_height"], help="(default: %(default)s)")
    parser.add_argument("--video-codec", default=d["video_codec"], help="ffmpeg video encoder (default: %(default)s)")
    parser.add_argument("--audio-codec", default=d["audio_codec"], help="ffmpeg audio encoder (default: %(default)s)")
    return parser.parse_args()

def show_summary(results):
    table = Table(title="Compression results", box=box.ROUNDED)
    table.add_column("Kind")
    table.add_column("Files", justify="right")
    table.add_column("Failed", justify="right", style="err")
    table.add_column("Before", justify="right")
    table.add_column("After", justify="right")
    table.add_column("Saved", justify="right", style="ok")
    for kind, outcomes in results.items():
        done = [o for o in outcomes if o]
        before, after = sum(o[0] for o in done), sum(o[1] for o in done)
        saved = f"{decimal(before - after)} ({1 - after / before:.0%})" if before else "-"
        table.add_row(kind, str(len(done)), str(len(outcomes) - len(done)), decimal(before), decimal(after), saved)
    ui.console.print(table)

def main():
    args = parse_args()
    root = Path(args.path)
    if not args.dry_run and not confirm(
            f"This will recursively compress all images, gifs and videos under {root.resolve()} and delete the originals.", args.yes):
        ui.info("Cancelled")
        return

    wanted = {kind for kind in KINDS if kind not in args.skip}

    def targets():
        for path in iter_files(root):
            kind = kind_of(path)
            if kind in wanted:
                yield kind, path

    if args.dry_run:
        total = 0
        for kind, path in targets():
            ui.console.print(f"[info]{kind[:-1]:<6}[/info] {ui.path(path)}")
            total += 1
        ui.info(f"{total} file(s) would be compressed")
        return

    total = count_files(root, match=lambda name: kind_of(name) in wanted)
    if not total:
        ui.info("Nothing to compress")
        return
    ui.info(f"Compressing {total:,} file(s)")

    results = {kind: [] for kind in KINDS}
    heavy = Lock()  # gifs and videos run one at a time, images in parallel
    with ui.progress() as bar:
        task = bar.add_task("Compressing", total=total)

        def job(item):
            kind, path = item
            if kind == "images":
                outcome = process(kind, path, args)
            else:
                with heavy:
                    outcome = process(kind, path, args)
            results[kind].append(outcome)
            bar.advance(task)

        for _ in bounded_map(job, targets(), args.jobs):
            pass
    show_summary({k: v for k, v in results.items() if v})

if __name__ == "__main__":
    run(main)
