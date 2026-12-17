#!/usr/bin/env aerolaunch
# requires: yt-dlp mutagen Pillow
# Downloads a YouTube Music playlist and writes metadata and cover art.
import argparse
import io
from pathlib import Path

import yt_dlp
from mutagen.id3 import ID3, TIT2, TPE1, APIC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image
from yt_dlp.utils import DownloadError

from rich.markup import escape

from aerolib import config, ui
from aerolib.cli import run

NAME = "ytmsync"
DEFAULTS = {
    "url": "https://music.youtube.com/playlist?list=LL",
    "output": ".",
    "proxy": "",
    "cookies_from_browser": "",
    "po_token": "",
    "metadata": False,
    "playlist": False,
    "video": False,
}

def add_metadata(video_path, thumb_path, title, author):
    with Image.open(thumb_path) as img:
        width, height = img.size
        min_dimension = min(width, height)
        left = (width - min_dimension) / 2
        top = (height - min_dimension) / 2
        right = (width + min_dimension) / 2
        bottom = (height + min_dimension) / 2
        cropped_img = img.crop((left, top, right, bottom))
        img_byte_arr = io.BytesIO()
        cropped_img.convert('RGB').save(img_byte_arr, format='JPEG')
        img_byte_arr = img_byte_arr.getvalue()

    if video_path.suffix == ".mp3":
        audio = MP3(video_path, ID3=ID3)
        audio['TIT2'] = TIT2(encoding=3, text=title)
        audio['TPE1'] = TPE1(encoding=3, text=author)
        audio['APIC'] = APIC(
            encoding=3,
            mime='image/jpeg',
            type=3,
            desc=u'Cover',
            data=img_byte_arr
        )

        audio.save()
    elif video_path.suffix == ".mp4":
        video = MP4(video_path)
        video['\xa9nam'] = title
        video['\xa9ART'] = author
        video['covr'] = [MP4Cover(img_byte_arr, imageformat=MP4Cover.FORMAT_JPEG)]
        video.save()

def build_options(args, cfg):
    args_youtube = {"player_client": ["web"], "lang": ["en"]}
    if cfg["po_token"]:
        args_youtube["po_token"] = [cfg["po_token"]]
    opts = {
        "js_runtimes": {"deno": {}},
        "remote_components": {"ejs:github"},
        "extractor_args": {"youtube": args_youtube},
        "writethumbnail": args.metadata,
        "extract_flat": True,
        "quiet": True,
        "outtmpl": {"default": f"{args.output}/%(id)s.%(ext)s", "thumbnail": f"{args.output}/%(id)s.%(ext)s"},
    }
    thumbnails = {"key": "FFmpegThumbnailsConvertor", "format": "png"}
    if args.video:
        opts.update({"format": "bestvideo+bestaudio/best", "postprocessors": [thumbnails], "merge_output_format": "mp4"})
    else:
        opts.update({"format": "bestaudio/best",
                     "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}, thumbnails]})
    if args.proxy:
        opts["proxy"] = args.proxy
    if args.cookies_from_browser:
        opts["cookiesfrombrowser"] = args.cookies_from_browser.split(",")
    return opts

def sync(args, opts):
    ext = "mp4" if args.video else "mp3"
    output = Path(args.output)
    counts = {"downloaded": 0, "skipped": 0, "failed": 0}
    with yt_dlp.YoutubeDL(opts) as ydl:
        with ui.console.status("Fetching playlist contents"):
            info = ydl.extract_info(args.url, download=False)
        title = info.get("title", "Unknown Title")
        entries = info["entries"]
        ui.ok(f"Found [name]{len(entries)}[/name] songs in [name]{escape(title)}[/name]")

        playlist = None
        if args.playlist:
            playlist = open(output / f"{title}.m3u8", "w")
            playlist.write("#EXTM3U\n")
        try:
            with ui.progress() as bar:
                task = bar.add_task("Syncing", total=len(entries))
                for entry in entries:
                    video_id = entry["id"]
                    video_title = entry.get("title", "Unknown Title")
                    video_author = entry.get("uploader", "Unknown Author")
                    label = escape(f"{video_author} - {video_title}")
                    bar.update(task, description=label)
                    sync_entry(ydl, entry, video_id, video_title, video_author, label, ext, output, playlist, args, counts)
                    bar.advance(task)
        finally:
            if playlist:
                playlist.close()
    ui.ok(f"Done: {counts['downloaded']} downloaded, {counts['skipped']} skipped, {counts['failed']} failed")

def sync_entry(ydl, entry, video_id, video_title, video_author, label, ext, output, playlist, args, counts):
    if "Private video" in video_title:
        ui.warn(f"{video_id} has been made private")
        counts["skipped"] += 1
        return
    video_path = output / f"{video_id}.{ext}"
    if playlist:
        playlist.write(f"{video_path.name}\n")
    if video_path.exists():
        counts["skipped"] += 1
        return
    try:
        ydl.download([entry["url"]])
    except DownloadError:
        ui.warn(f"Failed to download {video_id} ({label})")
        counts["failed"] += 1
        return
    if not video_path.exists():
        ui.fail("Download finished but the file is missing")
    if args.metadata:
        thumb_path = output / f"{video_id}.png"
        if not thumb_path.exists():
            ui.fail("The thumbnail was not downloaded")
        add_metadata(video_path, thumb_path, video_title, video_author)
        thumb_path.unlink()
    counts["downloaded"] += 1
    ui.console.print(f"[ok]↓[/ok] {label}")

def main():
    cfg = config.load(NAME, DEFAULTS)
    flag = argparse.BooleanOptionalAction
    parser = argparse.ArgumentParser(prog=NAME, description="Downloads youtube music playlist and appends metadata")
    parser.add_argument("url", nargs="?", default=cfg["url"], help="playlist URL (default: %(default)s)")
    parser.add_argument("-o", "--output", default=cfg["output"], help="output folder (default: %(default)s)")
    parser.add_argument("-x", "--proxy", default=cfg["proxy"], help="proxy to use when downloading")
    parser.add_argument("--cookies-from-browser", default=cfg["cookies_from_browser"], help="browser(s) to read cookies from, comma separated")
    parser.add_argument("-m", "--metadata", action=flag, default=cfg["metadata"], help="add id3v2 metadata and cover art")
    parser.add_argument("-p", "--playlist", action=flag, default=cfg["playlist"], help="generate an m3u8 playlist for VLC")
    parser.add_argument("-v", "--video", action=flag, default=cfg["video"], help="download video instead of audio")
    args = parser.parse_args()

    Path(args.output).mkdir(parents=True, exist_ok=True)
    sync(args, build_options(args, cfg))

if __name__ == "__main__":
    run(main)
