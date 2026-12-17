#!/usr/bin/env aerolaunch
# requires: Pillow
# Renders the dmrank output as leaderboard images.
import argparse
import json
import math
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from aerolib import config, ui
from aerolib.cli import run

NAME = config.link_name(__file__)
DEFAULTS = {"chunk_size": 25, "wilson_z": 12.0, "font": ""}

ROW_HEIGHT, HEADER_HEIGHT, FOOTER_HEIGHT = 45, 70, 55
PADDING, COLUMN_SPACING = 40, 40
BG, HEADER_BG, FOOTER_BG, ALT_ROW = (49, 51, 56), (30, 31, 34), (20, 21, 24), (43, 45, 49)
TEXT, ACCENT, FOOTER_PAGE = (219, 222, 225), (88, 101, 242), (140, 143, 150)
COLUMNS = ["#", "Username", "Display Name", "Me", "Them", "Diff", "Total", "Score"]
COLUMN_COLORS = {"#": ACCENT, "Username": (255, 255, 255), "Display Name": (180, 180, 180), "Me": (255, 165, 0),
                 "Them": (0, 255, 255), "Diff": (255, 105, 180), "Total": (255, 215, 0), "Score": (144, 238, 144)}
MODES = {
    "me": "DM Leaderboards (sorted by messages sent by me)",
    "them": "DM Leaderboards (sorted by messages sent by them)",
    "total": "DM Leaderboards (sorted by messages sent in total)",
    "yap": "DM Leaderboards (sorted by 'yappiness score' with higher sample count being more trusted)",
}
FONT_CANDIDATES = ["NotoSansCJK-Regular.ttc", "NotoSansCJKjp-Regular.otf", "NotoSans-Regular.ttf", "DejaVuSans.ttf"]

def find_font(configured):
    """Returns a font file path, preferring the configured one and CJK-capable fonts."""
    candidates = ([configured] if configured else []) + FONT_CANDIDATES
    if shutil.which("fc-match"):
        match = subprocess.run(["fc-match", "-f", "%{file}", "Noto Sans CJK JP"], capture_output=True, text=True)
        candidates.insert(1 if configured else 0, match.stdout.strip())
    for name in candidates:
        try:
            ImageFont.truetype(name, 10)
            return name
        except OSError:
            continue
    return None

def wilson_lower_bound(successes, total, z):
    if total <= 0:
        return 0.0
    phat = successes / total
    denom = 1 + z * z / total
    center = phat + z * z / (2 * total)
    adj = z * math.sqrt((phat * (1 - phat) + z * z / (4 * total)) / total)
    return (center - adj) / denom

def format_row(rank, entry, z):
    me, them = entry.get("me", 0), entry.get("them", 0)
    ratio = me / them if them else (0.0 if not me else math.inf)
    ratio_text = "∞x" if math.isinf(ratio) else f"{ratio:.2f}x"
    score = round(wilson_lower_bound(them, entry.get("total", 0), z) * 1000)
    return {"#": str(rank), "Username": str(entry.get("username", "N/A")),
            "Display Name": str(entry.get("display_name", "N/A")), "Me": f"{me:,}", "Them": f"{them:,}",
            "Diff": f"{me - them:+,} ({ratio_text})", "Total": f"{entry.get('total', 0):,}", "Score": str(score)}

def sort_modes(data, z):
    return {
        "me": sorted(data, key=lambda e: e.get("me", 0), reverse=True),
        "them": sorted(data, key=lambda e: e.get("them", 0), reverse=True),
        "total": sorted(data, key=lambda e: e.get("total", 0), reverse=True),
        "yap": sorted(data, key=lambda e: wilson_lower_bound(e.get("them", 0), e.get("total", 0), z), reverse=True),
    }

def render_page(rows, mode, page, pages, widths, img_width, fonts):
    font, header_font, footer_font = fonts
    height = HEADER_HEIGHT + len(rows) * ROW_HEIGHT + FOOTER_HEIGHT
    img = Image.new("RGB", (img_width, height), BG)
    draw = ImageDraw.Draw(img)

    draw.rectangle([0, 0, img_width, HEADER_HEIGHT], fill=HEADER_BG)
    x = PADDING
    for title in COLUMNS:
        draw.text((x, 20), title, font=header_font, fill=ACCENT)
        x += widths[title]

    for i, row in enumerate(rows):
        y = HEADER_HEIGHT + i * ROW_HEIGHT
        if i % 2 == 0:
            draw.rectangle([0, y, img_width, y + ROW_HEIGHT], fill=ALT_ROW)
        x = PADDING
        for title in COLUMNS:
            draw.text((x, y + 10), row[title], font=font, fill=COLUMN_COLORS[title])
            x += widths[title]

    footer_y = HEADER_HEIGHT + len(rows) * ROW_HEIGHT
    text_y = footer_y + (FOOTER_HEIGHT - 16) // 2 - 10
    draw.rectangle([0, footer_y, img_width, footer_y + FOOTER_HEIGHT], fill=FOOTER_BG)
    draw.text((PADDING, text_y), MODES[mode], font=footer_font, fill=TEXT)
    page_text = f"Page {page}/{pages}"
    draw.text((img_width - PADDING - footer_font.getlength(page_text), text_y), page_text, font=footer_font, fill=FOOTER_PAGE)
    return img

def main():
    cfg = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Render DM ranking images")
    parser.add_argument("input", nargs="?", default="dm_ranking.json", help="file from discord-dmrank (default: %(default)s)")
    parser.add_argument("-o", "--output", default="dm_ranking", help="output directory (default: %(default)s)")
    parser.add_argument("-m", "--modes", nargs="+", choices=list(MODES), default=list(MODES), help="sort orders to render (default: all)")
    parser.add_argument("-c", "--chunk-size", type=int, default=cfg["chunk_size"], help="rows per image (default: %(default)s)")
    parser.add_argument("--font", default=cfg["font"], help="font file with the glyphs your usernames need")
    parser.add_argument("--wilson-z", type=float, default=cfg["wilson_z"], help="confidence for the yappiness score (default: %(default)s)")
    args = parser.parse_args()

    source = Path(args.input)
    if not source.exists():
        ui.fail(f"{ui.path(source)} not found. Run discord-dmrank first.")
    data = json.loads(source.read_text(encoding="utf-8"))
    if not data:
        ui.fail("The ranking file is empty")

    font_path = find_font(args.font)
    if font_path:
        fonts = tuple(ImageFont.truetype(font_path, size) for size in (20, 22, 20))
    else:
        ui.warn("No TrueType font found, using Pillow's default. Pass --font for CJK or emoji names.")
        fonts = (ImageFont.load_default(),) * 3
    font, header_font, footer_font = fonts

    z = args.wilson_z
    ordered = {mode: rows for mode, rows in sort_modes(data, z).items() if mode in args.modes}
    table_rows = {mode: [format_row(i + 1, e, z) for i, e in enumerate(rows)] for mode, rows in ordered.items()}

    widths = {c: header_font.getlength(c) for c in COLUMNS}
    for rows in table_rows.values():
        for row in rows:
            for c in COLUMNS:
                widths[c] = max(widths[c], font.getlength(row[c]))
    widths = {c: w + COLUMN_SPACING for c, w in widths.items()}
    pages = math.ceil(len(data) / args.chunk_size)
    footer_width = max(int(footer_font.getlength(MODES[m]) + footer_font.getlength(f"Page {pages}/{pages}") + COLUMN_SPACING + PADDING * 2)
                       for m in ordered)
    img_width = max(int(sum(widths.values()) + PADDING), footer_width)

    jobs = [(mode, p) for mode in ordered for p in range(pages)]
    for mode, p in ui.track(jobs, "Rendering", total=len(jobs)):
        rows = table_rows[mode][p * args.chunk_size:(p + 1) * args.chunk_size]
        target = Path(args.output) / mode
        target.mkdir(parents=True, exist_ok=True)
        render_page(rows, mode, p + 1, pages, widths, img_width, fonts).save(target / f"leaderboard_{p + 1}.png")
    ui.ok(f"Wrote {len(jobs)} image(s) to {ui.path(Path(args.output).resolve())}")

if __name__ == "__main__":
    run(main)
