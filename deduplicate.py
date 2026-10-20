#!/usr/bin/env bash
""":"
if [ -L "$0" ]; then
    real_path=$(readlink -f "$0")
else
    real_path="$0"
fi

script_dir=$(dirname "$real_path")
venv_python="$script_dir/venv/bin/python"

if [ -x "$venv_python" ]; then
    exec "$venv_python" "$real_path" "$@"
else
    echo "[!] WARNING: venv does not exist, falling back to system Python installation." >&2
    echo "[!] Please run setup.sh in the Scripts directory to properly set everything up." >&2
    exec /usr/bin/env python3 "$real_path" "$@"
fi
"""

from concurrent.futures import ProcessPoolExecutor
from PIL import Image, ImageOps
from tqdm import tqdm
import numpy as np
import imagehash
import hashlib
import signal
import sys
import os

IMAGE_EXTS = ('.png', '.jpg', '.jpeg', '.bmp', '.webp')

def term(signum, frame):
    print("Exiting...")
    sys.exit(-1)
signal.signal(signal.SIGINT, term)

THRESHOLD = 8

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

def remove(file_path):
    os.remove(file_path)

if __name__ == "__main__":
    print("This will recursively DELETE duplicate files.")
    choice = input("Do you want to continue? [y/N] ").strip().lower()
    if choice != 'y':
        print("Cancelled by user")
        sys.exit(-1)

    paths = [os.path.join(root, name) for root, dirs, files in os.walk('.') for name in files]
    with ProcessPoolExecutor() as executor:
        results = list(tqdm(executor.map(process, paths, chunksize=16), total=len(paths), unit="file"))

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
            if ((pd <= THRESHOLD) & (dd <= THRESHOLD) & (rd < 0.02)).any():
                remove(r["path"])
                deleted += 1
                continue
            kept_phash[kept] = phash
            kept_dhash[kept] = dhash
            kept_ratio[kept] = ratio
            kept += 1

        unique += 1

    print(f"{deleted} duplicates of {unique} unique files deleted")
