#!/usr/bin/env aerolaunch
# requires: Pillow numpy ImageHash
# Deletes duplicate files by sha256 and near-duplicate images by perceptual hash.
import argparse
from concurrent.futures import ProcessPoolExecutor
from PIL import Image, ImageOps
import numpy as np
import imagehash
import hashlib
import os

from aerolib import config
from aerolib import ui
from aerolib.cli import confirm, run
from aerolib.files import count_files, iter_files

IMAGE_EXTS = ('.png', '.jpg', '.jpeg', '.bmp', '.webp')

NAME = "deduplicate"
DEFAULTS = {"threshold": 8, "ratio_tolerance": 0.02}

def hash_file(file_path):
    hasher = hashlib.sha256()
    with open(file_path, 'rb') as f:
        for block in iter(lambda: f.read(1048576), b""):
            hasher.update(block)
    return hasher.hexdigest()

def hash_image(file_path):
    with Image.open(file_path) as img:
        w, h = img.size
        if img.getexif().get(0x0112, 1) in (5, 6, 7, 8):
            w, h = h, w
        # JPEGs decode straight at reduced scale, way faster than full-res decode
        img.draft('RGB', (512, 512))
        img = ImageOps.exif_transpose(img)
        img.thumbnail((256, 256))
        if img.mode in ('RGBA', 'LA', 'P', 'PA'):
            img = img.convert('RGBA')
            bg = Image.new('RGB', img.size, (255, 255, 255))
            bg.paste(img, mask=img.getchannel('A'))
            img = bg
        else:
            img = img.convert('RGB')
        phash = imagehash.phash(img, hash_size=16).hash.flatten()
        dhash = imagehash.dhash(img, hash_size=16).hash.flatten()
        return phash, dhash, w, h

def process(file_path):
    info = {"path": file_path, "sha": hash_file(file_path), "size": os.path.getsize(file_path), "img": None}
    if file_path.lower().endswith(IMAGE_EXTS):
        try:
            info["img"] = hash_image(file_path)
        except Exception:
            pass
    return info

def is_discarded(file_path):
    return any(part.startswith('.discarded') for part in file_path.split(os.sep))

def main():
    cfg = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Delete duplicate files and near-duplicate images")
    parser.add_argument("path", nargs="?", default=".", help="directory to deduplicate (default: .)")
    parser.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("-n", "--dry-run", action="store_true", help="list duplicates without deleting them")
    parser.add_argument("-t", "--threshold", type=int, default=cfg["threshold"], help="max perceptual hash distance (default: %(default)s)")
    parser.add_argument("--ratio-tolerance", type=float, default=cfg["ratio_tolerance"], help="max aspect ratio difference (default: %(default)s)")
    args = parser.parse_args()

    if not args.dry_run and not confirm(f"This will recursively DELETE duplicate files under {os.path.abspath(args.path)}.", args.yes):
        ui.info("Cancelled")
        return

    def remove(file_path):
        if args.dry_run:
            ui.console.print(f"[warn]duplicate[/warn] {ui.path(file_path)}")
        else:
            os.remove(file_path)

    total = count_files(args.path, skip_hidden=False)
    with ProcessPoolExecutor() as executor:
        paths = (str(p) for p in iter_files(args.path, skip_hidden=False))
        results = list(ui.track(executor.map(process, paths, chunksize=16), "Hashing files", total=total))

    results.sort(key=lambda r: (is_discarded(r["path"]), (r["img"][2] * r["img"][3]) if r["img"] else 0, r["size"]), reverse=True)

    seen_sha = set()
    kept_phash = np.empty((len(results), 256), dtype=bool)
    kept_dhash = np.empty((len(results), 256), dtype=bool)
    kept_ratio = np.empty(len(results))
    kept = deleted = unique = 0

    for r in results:
        if r["sha"] in seen_sha:
            remove(r["path"])
            deleted += 1
            continue
        seen_sha.add(r["sha"])

        if r["img"]:
            phash, dhash, w, h = r["img"]
            ratio = w / h
            pd = (kept_phash[:kept] != phash).sum(axis=1)
            dd = (kept_dhash[:kept] != dhash).sum(axis=1)
            rd = np.abs(kept_ratio[:kept] - ratio) / ratio
            if ((pd <= args.threshold) & (dd <= args.threshold) & (rd < args.ratio_tolerance)).any():
                remove(r["path"])
                deleted += 1
                continue
            kept_phash[kept] = phash
            kept_dhash[kept] = dhash
            kept_ratio[kept] = ratio
            kept += 1

        unique += 1

    ui.ok(f"{deleted} duplicate(s) {'found' if args.dry_run else 'deleted'}, {unique} unique file(s) kept")

if __name__ == "__main__":
    run(main)
