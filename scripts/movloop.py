#!/usr/bin/env aerolaunch
# requires: opencv-python numpy scikit-image
# Turns videos into seamless looping gifs by finding the frame closest to the first one.
import argparse
import datetime
import subprocess
from pathlib import Path

import cv2
import numpy as np
from skimage.metrics import structural_similarity as ssim

from aerolib import config, ui
from aerolib.cli import confirm, run
from aerolib.files import bounded_map, count_files, iter_files

NAME = "movloop"
DEFAULTS = {"jobs": 8, "max_seconds": 5, "width": 1080, "fps": 30}
VIDEO_EXTS = {".mp4", ".mkv", ".wmv", ".mov", ".webm"}


def shorten(name, limit=40):
    return name if len(name) <= limit else f"{name[:limit // 2 - 1]}…{name[-(limit // 2):]}"


def find_loop_point(path, cfg, report):
    """Returns (seconds, similarity) of the frame that best matches the first frame, or None."""
    video = cv2.VideoCapture(str(path))
    width = int(video.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(video.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = int(video.get(cv2.CAP_PROP_FPS))
    video.release()
    if not (width and height and fps):
        return None

    limit = fps * cfg.max_seconds
    process = subprocess.Popen(["ffmpeg", "-i", str(path), "-f", "image2pipe", "-pix_fmt", "rgb24", "-vcodec", "rawvideo", "-"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    best = first = None
    frames = 0
    while frames <= limit:
        image = process.stdout.read(width * height * 3)
        if len(image) != width * height * 3:
            break
        if frames % (fps / 10) == 0:
            frame = np.frombuffer(image, dtype=np.uint8).reshape((height, width, 3))
            if first is None:
                first = frame
            elif frames > fps / 2:
                score, _ = ssim(cv2.cvtColor(first, cv2.COLOR_BGR2GRAY), cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), full=True)
                if not best or score > best[1]:
                    best = (frames, score)
        frames += 1
        report(frames, limit)
    process.terminate()
    return (best[0] / fps, best[1]) if best else None


def make_loop(path, cfg, bar, overall):
    out = path.with_suffix(".gif")
    if out.exists():
        bar.advance(overall)
        return False
    task = bar.add_task(f"{shorten(path.name)}: analyzing", total=100)
    try:
        found = find_loop_point(path, cfg, lambda done, limit: bar.update(task, completed=min(100, done / limit * 100)))
        if not found:
            ui.warn(f"{ui.path(path)}: no loop point found")
            return False
        seconds, score = found
        end = datetime.timedelta(seconds=seconds)
        bar.update(task, description=f"{shorten(path.name)}: encoding", total=None)
        encoded = subprocess.call(["ffmpeg", "-i", str(path), "-filter:v", f"fps={cfg.fps},scale={cfg.width}:-2,setsar=1:1",
                                   "-to", str(end), "-y", str(out)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
        if encoded:
            ui.console.print(f"{ui.path(path)} [muted]→[/muted] {ui.path(out.name)} [muted](loops at {end}, similarity {score:.3f})[/muted]")
        else:
            ui.warn(f"{ui.path(path)}: ffmpeg failed")
        return encoded
    finally:
        bar.remove_task(task)
        bar.advance(overall)


def is_video(name):
    return Path(name).suffix.lower() in VIDEO_EXTS


def videos(inputs):
    """Yields the videos from the given files and folders, searching folders recursively."""
    for item in inputs:
        if item.is_dir():
            yield from (p for p in iter_files(item) if is_video(p.name))
        elif is_video(item.name):
            yield item


def main():
    cfg = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Generate looping gifs from videos")
    parser.add_argument("paths", nargs="*", type=Path, default=[Path(".")], help="videos or folders to search recursively (default: .)")
    parser.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("-n", "--dry-run", action="store_true", help="list the videos without converting them")
    parser.add_argument("-j", "--jobs", type=int, default=cfg["jobs"], help="parallel jobs (default: %(default)s)")
    parser.add_argument("-s", "--max-seconds", type=float, default=cfg["max_seconds"], help="search window in seconds (default: %(default)s)")
    parser.add_argument("-w", "--width", type=int, default=cfg["width"], help="output width (default: %(default)s)")
    parser.add_argument("--fps", type=int, default=cfg["fps"], help="output framerate (default: %(default)s)")
    args = parser.parse_args()

    if not args.dry_run and not confirm(
            "This will create a looping gif next to every video that has none yet, searching "
            + ", ".join(str(p.resolve()) for p in args.paths) + " recursively.", args.yes):
        ui.info("Cancelled")
        return

    if args.dry_run:
        pending = 0
        for path in videos(args.paths):
            if not path.with_suffix(".gif").exists():
                ui.console.print(f"{ui.path(path)} [muted]→[/muted] {ui.path(path.with_suffix('.gif').name)}")
                pending += 1
        ui.info(f"{pending} gif(s) would be created")
        return

    total = sum(count_files(p, match=is_video) if p.is_dir() else int(is_video(p.name)) for p in args.paths)
    if not total:
        ui.info("No videos found")
        return
    ui.info(f"Checking {total:,} video(s)")
    with ui.progress() as bar:
        overall = bar.add_task("Creating loops", total=total)
        created = sum(bool(done) for done in bounded_map(lambda path: make_loop(path, args, bar, overall), videos(args.paths), args.jobs))
    ui.ok(f"{created} of {total} video(s) turned into gifs")


if __name__ == "__main__":
    run(main)
