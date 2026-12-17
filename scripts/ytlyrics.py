#!/usr/bin/env aerolaunch
# requires: requests[socks] beautifulsoup4 lxml pykakasi unidecode

import argparse
import base64
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import webbrowser
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from functools import lru_cache
from difflib import SequenceMatcher
from urllib.parse import quote, unquote, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup

from aerolib.cli import run as run_main

try:
    import pykakasi
    _KKS = pykakasi.kakasi()
except ImportError:
    _KKS = None
try:
    from unidecode import unidecode
except ImportError:
    unidecode = None

try:
    import lxml  # noqa: F401
    HTML_PARSER = "lxml"
except ImportError:
    HTML_PARSER = "html.parser"

from rich.panel import Panel
from rich.text import Text

from aerolib import config, ui

NAME = "ytlyrics"
DEFAULTS = {
    "target_language": "English",               # language the lyrics get translated INTO
    "target_language_code": "en",               # ISO code of the above; if the original is already this, no translation
    "proxy_url": "",                            # e.g. "http://user:pass@127.0.0.1:8080" or "socks5h://127.0.0.1:1080"
    "use_proxy_for_translation": False,         # also route the translation CLI through proxy_url (sets HTTPS_PROXY)
    "translation_backend": "claude",            # "codex" or "claude"
    "codex_bin": "codex",                       # executable name on PATH or full path
    "codex_model": "gpt-5.6-terra",             # "" = the model set in ~/.codex/config.toml
    "codex_effort": "low",                      # low / medium / high / xhigh ("" = Codex's default)
    "codex_timeout": 240,                       # seconds
    "codex_extra_args": [],
    "claude_bin": "claude",
    "claude_model": "opus",
    "claude_effort": "low",                     # low / medium / high / xhigh / max ("" = Claude Code's default)
    "claude_timeout": 240,
    "claude_extra_args": [],
    "auto_translate": True,
    "sync_scroll": True,                        # keep both panes scrolled to the same lyric line
    "require_url_match": True,                  # only accept pages that actually contain the YouTube video
    "unverified_min_meta_score": 0.85,          # only used when require_url_match is off
    "fallback_to_best_guess": True,             # if nothing is accepted, return the best unverified candidate
    "min_guess_score": 0.5,                     # 0..1: a best guess below this is treated as "nothing found"
    "min_linked_score": 0.65,                   # 0..1: unverified candidates sharing an artist profile link are accepted from here
    "source_priority": ["vocadb", "utaitedb", "touhoudb", "vocaloidlyrics", "mikuwiki", "linkcore", "genius", "petitlyrics", "lrclib"],
    "http_timeout": [5, 10],                    # [connect, read] seconds
    "user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
}

# ----------------------------------------------------------------------------- HTTP

SESSION = requests.Session()
SESSION.headers.update({"Accept-Language": "en-US,en;q=0.8,ja;q=0.6"})
_adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32,
                       max_retries=Retry(total=1, backoff_factor=0.3, status_forcelist=(502, 503, 504)))
SESSION.mount("https://", _adapter)
SESSION.mount("http://", _adapter)
def apply_config(cfg):
    """Publishes config values as UPPER_CASE module globals and refreshes the HTTP session."""
    globals().update({k.upper(): v for k, v in cfg.items()})
    globals()["HTTP_TIMEOUT"] = tuple(cfg["http_timeout"])
    SESSION.headers["User-Agent"] = cfg["user_agent"]
    SESSION.proxies = {"http": cfg["proxy_url"], "https": cfg["proxy_url"]} if cfg["proxy_url"] else {}

apply_config(config.load(NAME, DEFAULTS))

class ChallengeBlocked(Exception):
    pass

def get_json(url, /, **params):
    r = SESSION.get(url, params=params or None, timeout=HTTP_TIMEOUT)
    if r.status_code == 403 and r.headers.get("cf-mitigated") == "challenge":
        raise ChallengeBlocked("blocked by a Cloudflare challenge, skipping")
    if r.status_code in (204, 404) or not r.content:
        return None
    r.raise_for_status()
    return r.json()

def get_text(url, /, _headers=None, **params):
    r = SESSION.get(url, params=params or None, headers=_headers, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return r.text

def post_json(url, /, data=None, headers=None):
    r = SESSION.post(url, data=data, headers=headers, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return r.json()

def spawn(fn, *args):
    """Run fn in a daemon thread; blocking requests can never hold the process open."""
    fut = Future()

    def run():
        if not fut.set_running_or_notify_cancel():
            return
        try:
            fut.set_result(fn(*args))
        except BaseException as e:
            fut.set_exception(e)

    threading.Thread(target=run, daemon=True).start()
    return fut

# ----------------------------------------------------------------------------- text helpers

_YT_ID_RE = re.compile(r"(?:[?&]v=|/v/|youtu\.be/|/embed/|/shorts/|/live/|/e/)([A-Za-z0-9_-]{11})")

def extract_video_id(url):
    url = (url or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url):
        return url
    m = _YT_ID_RE.search(url)
    return m.group(1) if m else None

def page_has_video(text, vid):
    if not text or not vid:
        return False
    return re.search(r"(?<![A-Za-z0-9_-])" + re.escape(vid) + r"(?![A-Za-z0-9_-])", text) is not None

_BRACKETS = re.compile(r"[【\[\(（「『〔〈《].*?[】\]\)）」』〕〉》]")
_NOISE = re.compile(
    r"\b(?:official|music video|lyric video|lyrics?|mv|pv|hd|4k|full ver(?:sion)?|original(?: song)?|"
    r"cover|feat\.?|ft\.?|vocaloid|utau|synthv|audio)\b|オリジナル曲?|歌ってみた|公式"
)

def norm(s, strip_brackets=False):
    s = unicodedata.normalize("NFKC", s or "").lower()
    if strip_brackets:
        s = _BRACKETS.sub(" ", s)
    s = _NOISE.sub(" ", s)
    s = re.sub(r"[\W_]+", " ", s)
    return " ".join(s.split())

def _contains(short, long_):
    if len(short) < 2:
        return False
    if short.isascii():
        return f" {short} " in f" {long_} "
    return short in long_

def similarity(a, b):
    best = 0.0
    for sa in {norm(a), norm(a, True)}:
        for sb in {norm(b), norm(b, True)}:
            if not sa or not sb:
                continue
            if sa == sb:
                return 1.0
            short, long_ = sorted((sa, sb), key=len)
            if _contains(short, long_):
                best = max(best, 0.5 + 0.42 * len(short) / len(long_))  # a short title inside a long one is weak evidence
            ta, tb = set(sa.split()), set(sb.split())
            jac = len(ta & tb) / len(ta | tb) if ta and tb else 0.0
            best = max(best, SequenceMatcher(None, sa, sb).ratio(), jac)
    return max(best, cross_script_sim(a, b))

_LINK_PATTERNS = (
    ("twitter", re.compile(r"(?:twitter|x)\.com/@?(?!intent\b|share\b|i/|home\b|search\b)([A-Za-z0-9_]{1,15})(?![\w])", re.I)),
    ("yt", re.compile(r"youtube\.com/channel/(UC[\w-]{22})", re.I)),
    ("yt", re.compile(r"youtube\.com/@([\w.-]+)", re.I)),
    ("yt", re.compile(r"youtube\.com/(?:user|c)/([\w.-]+)", re.I)),
    ("nnd", re.compile(r"nicovideo\.jp/user/(\d+)", re.I)),
    ("ig", re.compile(r"instagram\.com/([\w.]+)", re.I)),
    ("pixiv", re.compile(r"pixiv\.net/(?:\w+/)?users/(\d+)", re.I)),
    ("sc", re.compile(r"soundcloud\.com/([\w-]+)", re.I)),
    ("bili", re.compile(r"space\.bilibili\.com/(\d+)", re.I)),
    ("bc", re.compile(r"([\w-]+)\.bandcamp\.com", re.I)),
)

def link_ids(text):
    """Normalized 'site:handle' identities found in any text or URL list."""
    return {f"{kind}:{m.group(1).lower()}" for kind, rx in _LINK_PATTERNS for m in rx.finditer(text or "")}

_JP_CHARS = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff\u3400-\u4dbf]")

@lru_cache(maxsize=4096)
def romanizations(s):
    """Latin-script readings of s (Japanese via kakasi, everything else via unidecode), squashed for comparison."""
    s = unicodedata.normalize("NFKC", s or "")
    if not s or s.isascii():
        return ()
    out = []
    if _KKS and _JP_CHARS.search(s):
        out.append(" ".join(x["hepburn"] for x in _KKS.convert(s)))
    if unidecode:
        out.append(unidecode(s))
    res = []
    for r in out:
        r = unicodedata.normalize("NFKD", norm(r))
        r = "".join(ch for ch in r if not unicodedata.combining(ch)).replace(" ", "")
        res.append(re.sub(r"ou|oo", "o", re.sub(r"uu", "u", r)))
    return tuple(dict.fromkeys(x for x in res if x))

def _squash(s):
    s = unicodedata.normalize("NFKD", norm(s, True) or norm(s))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).replace(" ", "")
    return re.sub(r"ou|oo", "o", re.sub(r"uu", "u", s))

def cross_script_sim(a, b):
    """Score a romanized string against a native-script one (and vice versa), capped below same-script matches."""
    if (a or "").isascii() and (b or "").isascii():
        return 0.0
    forms_a = set(romanizations(a)) | ({_squash(a)} if (a or "").isascii() else set())
    forms_b = set(romanizations(b)) | ({_squash(b)} if (b or "").isascii() else set())
    best = 0.0
    for x in forms_a:
        for y in forms_b:
            if not x or not y:
                continue
            if x == y:
                return 0.9
            short, long_ = sorted((x, y), key=len)
            if len(short) >= 4 and short in long_:
                best = max(best, 0.85)
            best = max(best, 0.9 * SequenceMatcher(None, x, y).ratio())
    return best

def best_sim(xs, ys):
    return max((similarity(x, y) for x in xs if x for y in ys if y), default=0.0)

def dedupe(items):
    seen, out = set(), []
    for x in items:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out

def tidy_lines(text):
    lines = [ln.rstrip() for ln in (text or "").replace("\r\n", "\n").split("\n")]
    text = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", text)

# ----------------------------------------------------------------------------- language helpers

NON_LATIN_LANGS = {"ja", "zh", "yue", "ko", "ru", "uk", "bg", "sr", "el", "th", "ar", "he", "hi", "fa"}
LANG_NAMES = {
    "ja": "Japanese", "zh": "Chinese", "yue": "Cantonese", "ko": "Korean", "en": "English",
    "es": "Spanish", "fr": "French", "de": "German", "it": "Italian", "pt": "Portuguese",
    "ru": "Russian", "uk": "Ukrainian", "id": "Indonesian", "th": "Thai", "vi": "Vietnamese",
    "tl": "Tagalog", "pl": "Polish", "nl": "Dutch", "sv": "Swedish", "fi": "Finnish",
}
HEADER_LANGS = {
    "japanese": "ja", "chinese": "zh", "mandarin": "zh", "cantonese": "yue", "korean": "ko",
    "english": "en", "spanish": "es", "french": "fr", "german": "de", "italian": "it",
    "portuguese": "pt", "russian": "ru", "ukrainian": "uk", "indonesian": "id", "thai": "th",
    "vietnamese": "vi", "tagalog": "tl", "filipino": "tl", "polish": "pl", "original": None,
}
ROMAN_HEADERS = ("romaji", "romanized", "romanization", "romanisation", "pinyin", "jyutping",
                 "romaja", "transliteration", "rōmaji")

def guess_script(text):
    c = {"latin": 0, "kana": 0, "han": 0, "hangul": 0, "cyrillic": 0, "other": 0}
    for ch in text:
        o = ord(ch)
        if ch.isascii():
            if ch.isalpha():
                c["latin"] += 1
        elif 0x3040 <= o <= 0x30FF or 0x31F0 <= o <= 0x31FF or 0xFF66 <= o <= 0xFF9F:
            c["kana"] += 1
        elif 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF:
            c["han"] += 1
        elif 0xAC00 <= o <= 0xD7AF or 0x1100 <= o <= 0x11FF or 0x3130 <= o <= 0x318F:
            c["hangul"] += 1
        elif 0x0400 <= o <= 0x04FF:
            c["cyrillic"] += 1
        elif ch.isalpha():
            c["latin" if "LATIN" in unicodedata.name(ch, "") else "other"] += 1
    total = sum(c.values()) or 1
    if c["kana"] / total > 0.05:
        return "ja"
    if c["hangul"] / total > 0.2:
        return "ko"
    if c["han"] / total > 0.2:
        return "zh"
    if c["cyrillic"] / total > 0.3:
        return "cyrillic"
    if c["latin"] / total > 0.7:
        return "latin"
    return "unknown"

_ROMAJI_WORD = re.compile(r"^(?:(?:[kstpgd](?=[kstpgd]))?(?:ch|sh|ts|ky|gy|ny|hy|by|py|my|ry|[kgszjtdnhbpmyrwf])?[aeiou]+|n)+$")

def looks_like_romaji(text):
    words = [w for w in re.findall(r"[a-zāīūēō]+", text.lower()) if len(w) >= 2]
    if len(words) < 15:
        return False
    return sum(bool(_ROMAJI_WORD.match(w)) for w in words) / len(words) > 0.7

# ----------------------------------------------------------------------------- candidates

@dataclass
class Candidate:
    source: str
    url: str
    title: str
    artist: str
    lyrics: str
    language: str = None
    url_verified: bool = False
    titles: list = field(default_factory=list)
    artists: list = field(default_factory=list)
    context_text: str = ""
    notes: str = ""
    meta_score: float = None
    accepted: bool = False
    reason: str = ""
    guess: bool = False
    author_ids: set = field(default_factory=set)
    author_linked: bool = False

class Cancelled(Exception):
    pass

class Context:
    def __init__(self, vid, log):
        self.vid = vid
        self.watch_url = f"https://www.youtube.com/watch?v={vid}"
        self._log = log
        self.cancel = threading.Event()
        self.blocked = set()
        self.blocked = set()
        self._oembed_f = spawn(self._oembed)
        self._db_f = {k: spawn(self._db, k) for k in DB_SITES if k in SOURCE_PRIORITY}
        self._lock = threading.Lock()
        self._ref = None

    def log(self, msg):
        if not self.cancel.is_set():
            self._log(msg)

    def json(self, url, /, **params):
        if self.cancel.is_set():
            raise Cancelled()
        return get_json(url, **params)

    def text(self, url, /, **params):
        if self.cancel.is_set():
            raise Cancelled()
        return get_text(url, **params)

    def post_json(self, url, /, data=None, headers=None):
        if self.cancel.is_set():
            raise Cancelled()
        return post_json(url, data=data, headers=headers)

    def _oembed(self):
        try:
            data = self.json("https://www.youtube.com/oembed", url=self.watch_url, format="json") or {}
            if data.get("author_name"):  # auto-generated music channels are called "<artist> - Topic"
                data["author_name"] = re.sub(r"\s*-\s*Topic$", "", data["author_name"], flags=re.I)
            if data:
                self.log(f"YouTube: {data.get('title')!r} by {data.get('author_name')!r}")
            return data
        except Exception as e:
            self.log(f"YouTube oEmbed failed ({e}); metadata checks will rely on DB data")
            return {}

    def _db(self, key):
        try:
            return fetch_db_song(DB_SITES[key], self.vid, self.json)
        except ChallengeBlocked as e:
            self.blocked.add(key)
            self.log(f"[{key}] {e}")
            return None
        except Exception as e:
            self.log(f"[{key}] lookup error: {e}")
            return None

    def oembed(self):
        try:
            return self._oembed_f.result(timeout=20)
        except Exception:
            return {}

    def db_song(self, key):
        f = self._db_f.get(key)
        try:
            return f.result(timeout=25) if f else None
        except Exception:
            return None

    def yt_reference(self):
        oe = self.oembed()
        return {
            "titles": [oe["title"]] if oe.get("title") else [],
            "artists": [oe["author_name"]] if oe.get("author_name") else [],
            "yt_title": oe.get("title", ""),
            "lang": None,
            "links": [],
            "author_ids": link_ids(oe.get("author_url")),
        }

    def _artist_ids(self, key, aid):
        try:
            art = self.json(f"{DB_SITES[key]}/api/artists/{aid}", fields="WebLinks") or {}
        except Exception:
            return set()
        return link_ids(" ".join(w.get("url") or "" for w in art.get("webLinks") or []))

    def reference(self):
        with self._lock:
            if self._ref is None:
                ref = self.yt_reference()
                jobs = []
                for key in self._db_f:
                    song = self.db_song(key)
                    if not song:
                        continue
                    ref["titles"] += song_names(song)
                    ref["artists"] += song_artists(song)
                    ref["links"] += [w.get("url") for w in song.get("webLinks") or [] if w.get("url")]
                    jobs += [(key, aid) for aid in song_artist_ids(song)[:3]]
                    if not ref["lang"]:
                        picked = pick_db_lyrics(song.get("lyrics") or [])
                        ref["lang"] = picked[1] if picked else None
                if jobs:
                    with ThreadPoolExecutor(len(jobs)) as tp:
                        for ids in tp.map(lambda ka: self._artist_ids(*ka), jobs):
                            ref["author_ids"] |= ids
                for k in ("titles", "artists", "links"):
                    ref[k] = dedupe(ref[k])
                self._ref = ref
            return self._ref

# ----------------------------------------------------------------------------- VocaDB family

DB_SITES = {
    "vocadb": "https://vocadb.net",
    "utaitedb": "https://utaitedb.net",
    "touhoudb": "https://touhoudb.com",
}
DB_FIELDS = "Artists,Lyrics,Names,PVs,WebLinks"
VOICEBANK_TYPES = {"vocaloid", "utau", "cevio", "synthesizerv", "othervoicesynthesizer", "neutrino",
                   "voisona", "newtype", "voiceroid", "acevirtualsinger", "aivoice", "othervocalist"}

def fetch_db_song(base, vid, fetch):
    song = fetch(f"{base}/api/songs/byPv", pvService="Youtube", pvId=vid, fields=DB_FIELDS, lang="Default")
    if not isinstance(song, dict) or not song.get("id"):
        return None
    if "lyrics" not in song:  # older deployments ignore `fields` on byPv
        song = fetch(f"{base}/api/songs/{song['id']}", fields=DB_FIELDS, lang="Default") or song
    return song

def song_names(song):
    return dedupe([song.get("defaultName"), song.get("name")] +
                  [n.get("value") for n in song.get("names") or []])

def song_artists(song):
    out = []
    for a in song.get("artists") or []:
        art = a.get("artist") or {}
        if (art.get("artistType") or "").lower() in VOICEBANK_TYPES:
            continue
        out.append(a.get("name") or art.get("name"))
    out += re.split(r"\s+feat\.\s+|,\s*", song.get("artistString") or "")[:1]
    return dedupe(out)

def song_artist_ids(song):
    return [a["artist"]["id"] for a in song.get("artists") or []
            if (a.get("artist") or {}).get("id")
            and (a["artist"].get("artistType") or "").lower() not in VOICEBANK_TYPES]

def pick_db_lyrics(lyrics):
    for l in lyrics:
        if (l.get("translationType") or "").lower() != "original":
            continue
        codes = l.get("cultureCodes") or ([l.get("cultureCode")] if l.get("cultureCode") else [])
        lang = next((c for c in codes if c), None)
        text = tidy_lines(l.get("value"))
        if not text:
            continue
        if lang and lang.split("-")[0] in NON_LATIN_LANGS and guess_script(text) == "latin":
            continue
        return text, lang or (guess_script(text) if guess_script(text) in ("ja", "ko", "zh") else None)
    return None

class DBSource:
    ref_kind = "yt"

    def __init__(self, key, label):
        self.key, self.label, self.base = key, label, DB_SITES[key]

    def find(self, ctx):
        song = ctx.db_song(self.key)
        if self.key in ctx.blocked:
            return []
        if song:
            return self._candidates([song], ctx, verified_by_pv=True)
        ctx.log(f"[{self.label}] no entry for this video, searching by name and artist")
        return self._candidates(self._search(ctx), ctx)

    def _search(self, ctx):
        ref = ctx.yt_reference()
        titles = search_titles(ref)[:2]
        artists = [a for a in ref["artists"] if a][:1]
        found = {}

        def add(items):
            for it in items or []:
                found.setdefault(it["id"], it)

        params = dict(fields=DB_FIELDS, lang="Default", maxResults=6, nameMatchMode="Auto")
        artist_ids = []
        for a in artists:
            data = ctx.json(f"{self.base}/api/artists", query=a, maxResults=3, nameMatchMode="Auto", lang="Default") or {}
            artist_ids += [x["id"] for x in data.get("items", []) if best_sim([x.get("name")], [a]) >= 0.8]
        queries = []
        for t in titles:
            if artist_ids:  # title + author
                queries.append(dict(query=t, artistId=artist_ids[:3], **params))
            queries.append(dict(query=t, **params))  # title only; the artist may be credited differently
        with ThreadPoolExecutor(max(1, len(queries))) as tp:
            for items in tp.map(lambda q: self._items(ctx, q), queries):
                add(items)
        scored = []
        for it in found.values():
            names = song_names(it)
            score = 0.7 * best_sim(names, ref["titles"]) + 0.3 * (best_sim(song_artists(it), ref["artists"]) if ref["artists"] else 0)
            if best_sim(names, ref["titles"]) >= 0.6:
                scored.append((score, it))
        return [it for _, it in sorted(scored, key=lambda x: -x[0])[:3]]

    def _items(self, ctx, params):
        try:
            return (ctx.json(f"{self.base}/api/songs", **params) or {}).get("items")
        except Exception as e:
            ctx.log(f"[{self.label}] search failed: {e}")
            return []

    def _candidates(self, songs, ctx, verified_by_pv=False):
        out = []
        for song in songs:
            pvs = song.get("pvs") or []
            verified = (any(p.get("pvId") == ctx.vid for p in pvs) if pvs else True) if verified_by_pv else \
                any(p.get("pvId") == ctx.vid for p in pvs)
            picked, note = pick_db_lyrics(song.get("lyrics") or []), ""
            if not picked and song.get("originalVersionId"):
                orig = ctx.json(f"{self.base}/api/songs/{song['originalVersionId']}", fields="Lyrics", lang="Default")
                picked = pick_db_lyrics((orig or {}).get("lyrics") or [])
                note = "lyrics from the original-version entry"
            if not picked:
                ctx.log(f"[{self.label}] {song.get('defaultName')!r} has no original-language lyrics")
                continue
            text, lang = picked
            out.append(Candidate(
                source=self.label, url=f"{self.base}/S/{song['id']}",
                title=song.get("defaultName") or song.get("name") or "", artist=song.get("artistString") or "",
                lyrics=text, language=lang, url_verified=verified,
                titles=song_names(song), artists=song_artists(song), notes=note,
            ))
        return out

# ----------------------------------------------------------------------------- MediaWiki lyric wikis

def _header_lang(h):
    if any(r in h for r in ROMAN_HEADERS):
        return None
    for word, code in HEADER_LANGS.items():
        if word in h:
            return code or "?"
    return None

def parse_wiki_lyrics(soup):
    for tag in soup.find_all(["rt", "rp"]):
        tag.decompose()
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 3:
            continue
        header = [c.get_text(" ", strip=True).lower() for c in rows[0].find_all(["th", "td"], recursive=False)]
        if not header or len(header) > 6:
            continue
        if not any(_header_lang(h) or any(r in h for r in ROMAN_HEADERS) for h in header):
            continue
        lang = _header_lang(header[0])  # first column must be the original, never a romanization
        if not lang:
            continue
        lines = []
        for tr in rows[1:]:
            cells = tr.find_all(["td", "th"], recursive=False)
            if not cells:
                continue
            for br in cells[0].find_all("br"):
                br.replace_with("\n")
            lines.append(cells[0].get_text().strip())
        text = tidy_lines("\n".join(lines))
        if not text:
            continue
        lang = None if lang == "?" else lang
        script = guess_script(text)
        if lang in NON_LATIN_LANGS and script == "latin":
            continue
        return text, lang or (script if script in ("ja", "ko", "zh") else None)
    return None, None

def wiki_producer(wikitext):
    """(display name, page to look up) of the first credited producer."""
    m = re.search(r"\|\s*producers?\s*=\s*([^\n]+)", wikitext or "", re.I)
    if not m:
        return "", ""
    first = re.split(r"<br\s*/?>|\n", m.group(1))[0]
    link = re.search(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", first)
    name = (link.group(2) or link.group(1)) if link else re.sub(r"\s*\(.*", "", first)
    name = re.sub(r"\s*\(.*?\)\s*$", "", name).strip()
    return name, (link.group(1).strip() if link else "")

def search_titles(ref):
    out = []
    for t in ref["titles"]:
        cleaned = " ".join(_BRACKETS.sub(" ", unicodedata.normalize("NFKC", t)).split())
        out.append(cleaned or t)
    return dedupe(out)

class MediaWikiSource:
    ref_kind = "full"

    def __init__(self, key, label, base, api_path="/api.php"):
        self.key, self.label, self.base = key, label, base
        self.api = base + api_path
        self.domain = urlparse(base).netloc

    def _exturl(self, query, ctx):
        data = ctx.json(self.api, action="query", list="exturlusage", euquery=query, euprotocol="https",
                        eulimit=10, eunamespace=0, format="json", formatversion=2) or {}
        return [p["title"] for p in data.get("query", {}).get("exturlusage", [])]

    def _search(self, q, ctx):
        data = ctx.json(self.api, action="query", list="search", srsearch=q, srlimit=4, srnamespace=0,
                        srprop="", format="json", formatversion=2) or {}
        return [p["title"] for p in data.get("query", {}).get("search", [])]

    def find(self, ctx):
        vid, order = ctx.vid, []
        with ThreadPoolExecutor(3) as tp:
            queries = [f"www.youtube.com/watch?v={vid}", f"youtu.be/{vid}", f"youtube.com/watch?v={vid}"]
            for titles in tp.map(lambda q: self._safe(self._exturl, q, ctx), queries):
                order += titles
        ref = ctx.reference()
        for link in ref["links"]:
            p = urlparse(link)
            if p.netloc.endswith(self.domain) and p.path.startswith("/wiki/"):
                order.append(unquote(p.path[6:]).replace("_", " "))
        if not order:
            for q in [vid] + search_titles(ref)[:2]:
                order += self._safe(self._search, q, ctx)
        order = dedupe(order)
        if not order:
            ctx.log(f"[{self.label}] no matching pages")
        cands = []
        for title in order[:6]:
            c = self._page(title, ctx)
            if c:
                cands.append(c)
                if c.url_verified:
                    break
        return cands

    @staticmethod
    def _safe(fn, arg, ctx):
        try:
            return fn(arg, ctx)
        except Cancelled:
            raise
        except Exception:
            return []

    def _page(self, title, ctx):
        data = ctx.json(self.api, action="parse", page=title, prop="text|wikitext", redirects=1,
                        disableeditsection=1, disablelimitreport=1, format="json", formatversion=2) or {}
        p = data.get("parse")
        if not p:
            return None
        html_, wikitext = p.get("text") or "", p.get("wikitext") or ""
        page_title = p.get("title") or title
        verified = page_has_video(wikitext, ctx.vid) or page_has_video(html_, ctx.vid)
        if not verified and REQUIRE_URL_MATCH and not FALLBACK_TO_BEST_GUESS:
            ctx.log(f"[{self.label}] '{page_title}' does not contain the video, skipped")
            return None
        soup = BeautifulSoup(html_, HTML_PARSER)
        page_text = soup.get_text(" ", strip=True)
        lyrics, lang = parse_wiki_lyrics(soup)
        if not lyrics:
            ctx.log(f"[{self.label}] '{page_title}' has no original-language lyrics table")
            return None
        titles = [page_title, re.sub(r"\s*\(.*\)\s*$", "", page_title)] + re.findall(r"\((.*?)\)", page_title)
        producer, producer_page = wiki_producer(wikitext)
        author_ids = set()
        if not verified and producer_page:
            try:
                pd = ctx.json(self.api, action="parse", page=producer_page, prop="wikitext", redirects=1,
                              format="json", formatversion=2) or {}
                author_ids = link_ids((pd.get("parse") or {}).get("wikitext"))
            except Cancelled:
                raise
            except Exception:
                pass
        return Candidate(
            source=self.label, url=f"{self.base}/wiki/{quote(page_title.replace(' ', '_'))}",
            title=page_title, artist=producer, lyrics=lyrics, language=lang, url_verified=verified,
            titles=dedupe(titles), context_text=page_text[:30000], author_ids=author_ids,
        )

# ----------------------------------------------------------------------------- MikuWiki (atwiki)

class MikuWikiSource:
    key, label, ref_kind = "mikuwiki", "MikuWiki", "full"
    base = "https://w.atwiki.jp/hmiku"

    def find(self, ctx):
        ref = ctx.reference()
        urls = []
        for link in ref["links"]:
            m = re.search(r"w\.atwiki\.jp/hmiku/pages/(\d+)\.html", link)
            if m:
                urls.append(f"{self.base}/pages/{m.group(1)}.html")
        for t in sorted(search_titles(ref), key=lambda t: t.isascii())[:3]:  # pages are named after the original title
            urls.append(f"{self.base}/?page={quote(t)}")
        cands = []
        for url in dedupe(urls)[:5]:
            c = self._page(url, ctx)
            if c:
                cands.append(c)
                if c.url_verified:
                    break
        if not cands:
            ctx.log(f"[{self.label}] no usable page")
        return cands

    def _page(self, url, ctx):
        try:
            html_ = ctx.text(url)
        except Cancelled:
            raise
        except Exception:
            return None
        soup = BeautifulSoup(html_, HTML_PARSER)
        body = soup.select_one("#wikibody")
        heading = next((h for h in body.find_all("h3") if "歌詞" in h.get_text()), None) if body else None
        if not heading:
            return None
        verified = page_has_video(html_, ctx.vid)
        if not verified and REQUIRE_URL_MATCH and not FALLBACK_TO_BEST_GUESS:
            ctx.log(f"[{self.label}] page does not contain the video, skipped")
            return None
        for tag in body.find_all(["rt", "rp"]):
            tag.decompose()
        info = " ".join(t.get_text(" ", strip=True) for t in heading.find_previous_siblings() if t.name not in ("h2",))
        author_links = " ".join(a.get("href", "") for a in heading.find_all_previous("a") if body in a.parents)
        parts = []
        for sib in heading.next_siblings:
            if getattr(sib, "name", None) in ("h2", "h3"):
                break
            if not getattr(sib, "name", None) or sib.name == "br":
                continue
            anchor = sib.find("a")
            if anchor and sib.get_text(strip=True) == anchor.get_text(strip=True):
                continue
            for node in sib.find_all(string=True):  # source newlines sit next to <br>, which would double-space every line
                node.replace_with(str(node).replace("\n", ""))
            for br in sib.find_all("br"):
                br.replace_with("\n")
            parts.append(sib.get_text())
        lyrics = tidy_lines("\n".join(parts))
        if not lyrics:
            ctx.log(f"[{self.label}] page has a lyrics heading but no lyrics")
            return None
        h2 = body.find("h2")
        title = h2.get_text(strip=True) if h2 else re.sub(r"\s*-\s*初音ミク Wiki.*$", "", soup.title.get_text(strip=True))
        credit = re.search(r"作[詞曲][：:]\s*([^\s　/、,・]+)", info)
        canon = soup.find("meta", property="og:url")
        script = guess_script(lyrics)
        return Candidate(
            source=self.label, url=(canon or {}).get("content") or url, title=title, artist=credit.group(1) if credit else "",
            lyrics=lyrics, language=script if script in ("ja", "ko", "zh") else None, url_verified=verified,
            titles=[title], context_text=soup.get_text(" ", strip=True)[:30000], author_ids=link_ids(author_links),
        )

# ----------------------------------------------------------------------------- PetitLyrics (unverified)

class PetitLyricsSource:
    key, label, ref_kind = "petitlyrics", "PetitLyrics", "full"
    base = "https://petitlyrics.com"

    def find(self, ctx):
        if REQUIRE_URL_MATCH and not FALLBACK_TO_BEST_GUESS:
            return []
        ref = ctx.reference()
        titles = sorted(search_titles(ref), key=lambda t: t.isascii())[:2]  # native-script names match best
        artists = sorted([a for a in ref["artists"] if a], key=lambda a: a.isascii())[:2] or [""]
        rows = {}
        for title, artist in [(t, a) for t in titles for a in artists][:3]:
            try:
                soup = BeautifulSoup(ctx.text(f"{self.base}/search_lyrics", title=title, artist=artist), HTML_PARSER)
            except Cancelled:
                raise
            except Exception as e:
                ctx.log(f"[{self.label}] search failed: {e}")
                continue
            for a in soup.find_all("a", href=re.compile(r"^/lyrics/\d+$")):
                row = a.find_parent("tr")
                t_el = row.select_one(".lyrics-list-title") if row else None
                a_el = row.select_one(".lyrics-list-artist") if row else None
                name = (t_el or a).get_text(strip=True)
                by = a_el.get_text(strip=True) if a_el else ""
                score = 0.7 * best_sim([name], ref["titles"]) + 0.3 * best_sim([by], ref["artists"])
                rows[a["href"]] = (score, name, by)
        if not rows:
            ctx.log(f"[{self.label}] no search results")
        cands = []
        for href, (score, name, by) in sorted(rows.items(), key=lambda kv: -kv[1][0])[:2]:
            if score < MIN_GUESS_SCORE:
                continue
            c = self._song(href, name, by, ctx)
            if c:
                cands.append(c)
        return cands

    def _song(self, href, name, by, ctx):
        page = f"{self.base}{href}"
        ctx.text(page)  # sets the session cookie the lyrics endpoint checks
        js = ctx.text(f"{self.base}/lib/pl-lib.js")
        tok = re.search(r"X-CSRF-Token'\s*,\s*'([0-9a-f]+)'", js)
        if not tok:
            ctx.log(f"[{self.label}] could not find the CSRF token, skipped")
            return None
        data = ctx.post_json(f"{self.base}/com/get_lyrics.ajax", data={"lyrics_id": href.rsplit("/", 1)[1]},
                             headers={"X-CSRF-Token": tok.group(1), "X-Requested-With": "XMLHttpRequest", "Referer": page})
        lines = []
        for item in data or []:
            try:
                lines.append(base64.b64decode(item.get("lyrics") or "").decode("utf-8", "replace"))
            except Exception:
                lines.append("")
        lyrics = tidy_lines("\n".join(lines))
        if not lyrics:
            return None
        return Candidate(source=self.label, url=page, title=name, artist=by, lyrics=lyrics,
                         titles=[name], artists=[by] if by else [])

# ----------------------------------------------------------------------------- LinkCore (TuneCore Japan)

class LinkCoreSource:
    """linkco.re has no search; TuneCore Japan's artist search leads to artist pages that list every song."""
    key, label, ref_kind = "linkcore", "LinkCore", "full"
    site = "https://www.tunecore.co.jp"

    @staticmethod
    def _next_data(html_):
        m = re.search(r"__NEXT_DATA__[^>]*>(.*?)</script>", html_, re.S)
        return json.loads(m.group(1)) if m else {}

    def find(self, ctx):
        if REQUIRE_URL_MATCH and not FALLBACK_TO_BEST_GUESS:
            return []
        ref = ctx.reference()
        names = sorted([a for a in ref["artists"] if a], key=lambda a: a.isascii())[:2]
        paths = []
        for name in names:
            try:
                html_ = ctx.text(f"{self.site}/artists", keyword=name)
            except Cancelled:
                raise
            except Exception as e:
                ctx.log(f"[{self.label}] artist search failed: {e}")
                continue
            paths += re.findall(r'href="(/artists(?:/[^"?]+|\?id=\d+))"', html_)[:3]
        songs = []
        for path in dedupe(paths)[:5]:
            try:
                art = self._next_data(ctx.text(self.site + path)).get("props", {}).get("pageProps", {}).get("artist") or {}
            except Cancelled:
                raise
            except Exception:
                continue
            ids = link_ids(" ".join((v or {}).get("url") or "" for v in (art.get("sns") or {}).values()))
            artist_names = dedupe([art.get("nameEn"), art.get("nameJa")])
            for rel in (art.get("releases") or []) + (art.get("featuringReleases") or []):
                h = (rel.get("linkcore") or {}).get("hash")
                for sg in rel.get("songs") or []:
                    names_ = dedupe([sg.get("nameEn"), sg.get("nameJa")])
                    score = best_sim(names_, ref["titles"])
                    if h and score >= 0.6:
                        songs.append((score, h, sg["id"], names_, artist_names, ids))
        if not songs:
            ctx.log(f"[{self.label}] no matching songs")
        cands, seen = [], set()
        for score, h, sid, names_, artist_names, ids in sorted(songs, key=lambda x: -x[0]):
            if sid in seen:
                continue
            seen.add(sid)
            if len(seen) > 2:
                break
            c = self._song(h, sid, names_, artist_names, ids, ctx)
            if c:
                cands.append(c)
        return cands

    def _song(self, h, sid, names_, artist_names, ids, ctx):
        url = f"https://linkco.re/{h}/songs/{sid}/lyrics"
        try:
            soup = BeautifulSoup(ctx.text(url), HTML_PARSER)
        except Cancelled:
            raise
        except Exception:
            return None
        box = soup.select_one(".lyric_text")
        lyrics = tidy_lines("\n".join(p.get_text() for p in box.find_all("p"))) if box else ""
        if not lyrics:
            ctx.log(f"[{self.label}] {names_[0]!r} has no lyrics published")
            return None
        script = guess_script(lyrics)
        return Candidate(source=self.label, url=url, title=names_[0], artist=artist_names[0] if artist_names else "",
                         lyrics=lyrics, language=script if script in ("ja", "ko", "zh") else None,
                         titles=names_, artists=artist_names, author_ids=ids)

# ----------------------------------------------------------------------------- Genius

class GeniusSource:
    key, label, ref_kind = "genius", "Genius", "full"

    def find(self, ctx):
        ref = ctx.reference()
        titles = search_titles(ref)
        producers = [a for a in ref["artists"][1:] if a] or ref["artists"][:1]
        queries = []
        if len(titles) > 1 and producers:
            queries.append(f"{titles[1]} {producers[0]}")      # DB default name + producer
        if titles:
            queries.append(titles[0])                           # cleaned YouTube title
            words = titles[0].split()
            for k in range(len(words) - 1, 0, -1):              # Genius often names the song differently past the first word(s)
                queries.append(" ".join([*ref["artists"][:1], *words[:k]]))
        hits = {}
        for q in dedupe(queries)[:5]:
            try:
                data = ctx.json("https://genius.com/api/search/multi", q=q, per_page=5) or {}
            except Cancelled:
                raise
            except Exception as e:
                ctx.log(f"[Genius] search failed: {e}")
                continue
            for sec in data.get("response", {}).get("sections", []):
                if sec.get("type") not in ("song", "top_hit"):
                    continue
                for h in sec.get("hits", []):
                    r = h.get("result") or {}
                    artist = (r.get("primary_artist") or {}).get("name", "")
                    if h.get("type") == "song" and not artist.lower().startswith("genius"):
                        hits[r["id"]] = r
        wants_inst = any("instrumental" in t.lower() for t in ref["titles"])
        ranked = sorted(hits.values(), key=lambda r: -(best_sim([r.get("title", "")], ref["titles"])
                                                       - (0.2 if "instrumental" in r.get("title", "").lower() and not wants_inst else 0)))
        cands = []
        for r in ranked[:3]:
            c = self._song(r, ctx)
            if c:
                cands.append(c)
                if c.url_verified:
                    break
        if not hits:
            ctx.log("[Genius] no search results")
        return cands

    def _song(self, r, ctx):
        song = (ctx.json(f"https://genius.com/api/songs/{r['id']}") or {}).get("response", {}).get("song") or r
        html_ = ctx.text(song.get("url") or r["url"])
        verified = page_has_video(json.dumps(song.get("media") or []), ctx.vid) or page_has_video(html_, ctx.vid)
        if not verified and REQUIRE_URL_MATCH and not FALLBACK_TO_BEST_GUESS:
            ctx.log(f"[Genius] '{song.get('full_title')}' does not contain the video, skipped")
            return None
        soup = BeautifulSoup(html_, HTML_PARSER)
        parts = []
        for box in soup.select('div[data-lyrics-container="true"]'):
            for junk in box.select('[data-exclude-from-selection="true"]'):
                junk.decompose()
            for br in box.find_all("br"):
                br.replace_with("\n")
            parts.append(box.get_text())
        lyrics = re.sub(r"\d*\s*Embed\s*$", "", tidy_lines("\n".join(parts)))
        if not lyrics:
            ctx.log(f"[Genius] '{song.get('full_title')}' exists but has no lyrics yet ({song.get('lyrics_state') or 'empty'})")
            return None
        pa = song.get("primary_artist") or {}
        artist = pa.get("name", "")
        author_ids = set()
        if not verified and pa.get("id"):
            try:
                ga = (ctx.json(f"https://genius.com/api/artists/{pa['id']}") or {}).get("response", {}).get("artist") or {}
                for kind, key in (("twitter", "twitter_name"), ("ig", "instagram_name")):
                    if ga.get(key):
                        author_ids.add(f"{kind}:{ga[key].lower().lstrip('@')}")
            except Cancelled:
                raise
            except Exception:
                pass
        return Candidate(
            source="Genius", url=song.get("url") or r["url"], title=song.get("title", ""), artist=artist,
            lyrics=lyrics, language=song.get("language"), url_verified=verified,
            titles=dedupe([song.get("title"), song.get("title_with_featured")]), artists=[artist],
            author_ids=author_ids,
        )

# ----------------------------------------------------------------------------- LRCLIB (unverified)

class LrclibSource:
    key, label, ref_kind = "lrclib", "LRCLIB", "full"

    def find(self, ctx):
        if REQUIRE_URL_MATCH and not FALLBACK_TO_BEST_GUESS:
            return []
        ref = ctx.reference()
        titles = search_titles(ref)
        if not titles:
            return []
        q = f"{titles[-1]} {ref['artists'][-1] if ref['artists'] else ''}".strip()
        results = ctx.json("https://lrclib.net/api/search", q=q) or []
        out = []
        for r in results[:3]:
            if r.get("plainLyrics"):
                out.append(Candidate(
                    source="LRCLIB", url=f"https://lrclib.net/api/get/{r['id']}", title=r.get("trackName", ""),
                    artist=r.get("artistName", ""), lyrics=tidy_lines(r["plainLyrics"]),
                    titles=[r.get("trackName", "")], artists=[r.get("artistName", "")],
                ))
        return out

# UTAU/CeVIO/SynthV Lyrics Wiki merged into Vocaloid Lyrics Wiki in 2022, and the combined wiki
# left Fandom for Miraheze in mid-2025 (Fandom's copy is now a dead "closed wiki" page), so a
# single MediaWikiSource now covers what used to be two separate sites.
SOURCES = {
    "vocadb": DBSource("vocadb", "VocaDB"),
    "utaitedb": DBSource("utaitedb", "UtaiteDB"),
    "touhoudb": DBSource("touhoudb", "TouhouDB"),
    "vocaloidlyrics": MediaWikiSource("vocaloidlyrics", "Vocaloid Lyrics Wiki",
                                       "https://vocaloidlyrics.miraheze.org", api_path="/w/api.php"),
    "mikuwiki": MikuWikiSource(),
    "linkcore": LinkCoreSource(),
    "genius": GeniusSource(),
    "petitlyrics": PetitLyricsSource(),
    "lrclib": LrclibSource(),
}

# ----------------------------------------------------------------------------- scoring + engine

def meta_score(c, ref):
    if not ref["titles"] and not ref["artists"]:
        return None
    t = best_sim(c.titles or [c.title], ref["titles"])
    ref_artists = [a for a in ref["artists"] if len(norm(a)) >= 2]
    a = None
    if c.context_text and ref_artists:
        page = norm(c.context_text)
        page_flat = page.replace(" ", "")
        found = [x for x in ref_artists
                 if _contains(norm(x), page) or any(len(r) >= 4 and r in page_flat for r in romanizations(x))]
        a = 1.0 if found else 0.0
        if found and not c.artist:
            c.artist = found[-1]
    elif c.artists and ref_artists:
        a = best_sim(c.artists, ref_artists)
        yt = norm(ref.get("yt_title", ""))
        if any(_contains(norm(x), yt) for x in c.artists if x):
            a = 1.0
    if c.author_linked:
        a = 1.0
    return round(t if a is None else 0.7 * t + 0.3 * a, 3)

_ROMANIZED_TITLE = re.compile(r"romani[sz]|romaji|romaja|pinyin|\(translation\)|english translation", re.I)
SOFT_REASONS = {"video URL not on page", "unverified, weak metadata match"}

def language_problem(c, ref_lang, ref_script=None):
    lang = (c.language or "").lower()
    if "latn" in lang or "roman" in lang or _ROMANIZED_TITLE.search(c.title or ""):
        return "romanized version"
    base = lang.split("-")[0] or (ref_lang or "").split("-")[0] or None
    ref_base = (ref_lang or "").split("-")[0] or None
    script = guess_script(c.lyrics)
    if base in NON_LATIN_LANGS and script == "latin":
        return "romanized / not in native script"
    if not c.url_verified and script == "latin":
        cand_script = guess_script(" ".join(x for x in [c.title, *c.titles] if x))
        if "ja" in (ref_script, cand_script) or "ko" in (ref_script, cand_script) or "zh" in (ref_script, cand_script):
            return "romanized / not in native script"  # unconfirmed hit for a CJK song with Latin-script lyrics
    if ref_base and lang and base != ref_base and ref_base in NON_LATIN_LANGS:
        return f"wrong language ({base}), probably a translation"
    if not base:
        if script == "latin" and looks_like_romaji(c.lyrics):
            return "looks like romaji"
        base = script if script in ("ja", "ko", "zh") else None
    c.language = base or c.language
    return ""

def evaluate(c, ref):
    c.author_linked = bool(c.author_ids & (ref.get("author_ids") or set()))
    c.meta_score = meta_score(c, ref)
    problem = language_problem(c, ref.get("lang"), guess_script(" ".join(ref["titles"] + ref["artists"])))
    if problem:
        return False, problem
    if not c.lyrics.strip():
        return False, "empty lyrics"
    if not c.url_verified and c.author_linked and (c.meta_score or 0) >= MIN_LINKED_SCORE:
        c.notes = (c.notes + "; " if c.notes else "") + "video not confirmed, but the artist matches by profile link"
        return True, ""
    if c.url_verified:
        return True, ""
    if REQUIRE_URL_MATCH:
        return False, "video URL not on page"
    return (c.meta_score or 0) >= UNVERIFIED_MIN_META_SCORE, "unverified, weak metadata match"

def run_source(src, ctx):
    try:
        cands = src.find(ctx) or []
        ref = ctx.yt_reference() if src.ref_kind == "yt" else ctx.reference()
    except Exception as e:
        ctx.log(f"[{src.label}] error: {e}")
        return []
    if src.ref_kind == "yt":
        ref = dict(ref, lang=None)
    for c in cands:
        c.accepted, c.reason = evaluate(c, ref)
        ctx.log(f"[{src.label}] {'ACCEPT' if c.accepted else 'reject'}: {c.title!r} "
                f"url_match={c.url_verified} meta={c.meta_score} lang={c.language}"
                + (f" ({c.reason})" if c.reason else ""))
    return cands

def pick_guess(results, ctx):
    pool = [c for res in results for c in res or [] if c.reason in SOFT_REASONS]
    if not pool:
        return None
    best = max(pool, key=lambda c: (c.url_verified or c.author_linked, c.meta_score or 0))  # ties keep source priority order
    if (best.meta_score or 0) < MIN_GUESS_SCORE:
        ctx.log(f"Closest candidate [{best.source}] {best.title!r} by {best.artist or 'unknown artist'!r} scored "
                f"{best.meta_score}, below MIN_GUESS_SCORE ({MIN_GUESS_SCORE}); not guessing")
        return None
    oe = ctx.oembed()
    best.guess = True
    best.notes = (f"BEST GUESS, not confirmed ({best.reason}"
                  + ("; artist matches by profile link" if best.author_linked else "")
                  + f"); YouTube video: {oe.get('title', '?')!r} by {oe.get('author_name', '?')!r}")
    ctx.log(f"No confident match, falling back to best guess: [{best.source}] {best.title!r} "
            f"by {best.artist or 'unknown artist'!r} ({best.reason}, meta={best.meta_score})")
    return best

def find_lyrics(url, log):
    vid = extract_video_id(url)
    if not vid:
        raise ValueError("That doesn't look like a YouTube URL.")
    ctx = Context(vid, log)
    try:
        sources = [SOURCES[k] for k in SOURCE_PRIORITY if k in SOURCES]
        futures = {spawn(run_source, s, ctx): i for i, s in enumerate(sources)}
        results = [None] * len(sources)
        verified = []  # (priority index, candidate)
        for f in as_completed(futures):
            i = futures[f]
            results[i] = f.result()
            verified += [(i, c) for c in results[i] if c.accepted and c.url_verified]
            if verified:  # a confirmed hit ends the search; slower sources are cancelled below
                idx, best = min(verified, key=lambda ic: (ic[0], -(ic[1].meta_score or 0)))
                ctx.log(f"[{best.source}] confirmed the video, stopping the remaining sources")
                return best
        for res in results:
            good = [c for c in res or [] if c.accepted]
            if good:
                return max(good, key=lambda c: c.meta_score or 0)  # nothing was URL-verified; keep source priority
        return pick_guess(results, ctx) if FALLBACK_TO_BEST_GUESS else None
    finally:
        ctx.cancel.set()  # in-flight workers stop at their next request and go quiet

# ----------------------------------------------------------------------------- translation

SYSTEM_PROMPT = (
    "You are an expert song lyrics translator. You output only the translated lyrics, "
    "with no commentary, notes, headings, or markdown."
)

TRANSLATION_PROMPT = """Translate the following {src} song lyrics into {tgt}.

Song: {title}{artist}

Guidelines:
- Stay faithful to the original meaning, imagery, emotion and tone. Do not add ideas, drop ideas, or explain anything.
- Write it the way a skilled native {tgt} lyricist would: natural, idiomatic phrasing that flows well when read aloud. Avoid stiff word-for-word or textbook phrasing, but never trade accuracy for style.
- Keep the song's structure exactly: one output line for each input line, in the same order, with blank lines in the same places. Do not merge or split lines.
- Keep repetition where the original repeats. Keep names and proper nouns as they are. Keep lines that are already in {tgt} unchanged. Keep section labels such as [Chorus] but translate them if needed.
- Where a line is ambiguous, choose the reading that best fits the context of the whole song.
- Use plain keyboard characters only: straight quotes (' and "), a normal hyphen (-) and three periods (...). Never use em dashes, en dashes, curly quotes, the ellipsis character, full-width punctuation, emoji or decorative symbols.
- Output ONLY the translated lyrics. No title, no preamble like "Here is the translation", no notes, no code fences.
- Do not deliberate or plan first. Start writing the translation immediately, line by line.

Lyrics:
<lyrics>
{lyrics}
</lyrics>"""

_PUNCT_MAP = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'", "\u00b4": "'", "`": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"', "\u00ab": '"', "\u00bb": '"',
    "\u2014": " - ", "\u2015": " - ", "\u2013": "-", "\u2012": "-", "\u2010": "-", "\u2011": "-", "\u2212": "-",
    "\u2026": "...", "\u00a0": " ", "\u2009": " ", "\u202f": " ", "\u200b": "", "\u2022": "-", "\u30fb": "-",
}
_FULLWIDTH_MAP = {"「": '"', "」": '"', "『": '"', "』": '"', "〜": "~", "～": "~", "\u3000": " "}

def clean_translation(text):
    text = re.sub(r"^\s*```[a-zA-Z]*\s*\n|\n\s*```\s*$", "", text.strip())
    text = re.sub(r"^\s*</?lyrics>\s*$", "", text, flags=re.M)
    table = dict(_PUNCT_MAP)
    if TARGET_LANGUAGE_CODE not in NON_LATIN_LANGS:
        table.update(_FULLWIDTH_MAP)
        text = unicodedata.normalize("NFKC", text)
    text = text.translate(str.maketrans(table))
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in text.split("\n")]
    return tidy_lines("\n".join(lines))

def backend():
    return {
        "codex": {"label": "Codex", "bin": CODEX_BIN, "model": CODEX_MODEL, "effort": CODEX_EFFORT,
                  "timeout": CODEX_TIMEOUT, "extra": CODEX_EXTRA_ARGS},
        "claude": {"label": "Claude Code", "bin": CLAUDE_BIN, "model": CLAUDE_MODEL, "effort": CLAUDE_EFFORT,
                   "timeout": CLAUDE_TIMEOUT, "extra": CLAUDE_EXTRA_ARGS},
    }[TRANSLATION_BACKEND]

def backend_label():
    b = backend()
    return f"{b['label']} ({b['model'] or 'default model'})"

def find_cli(name):
    exe = shutil.which(name) or (name if os.path.isfile(name) else None)
    if exe:
        return exe
    home = os.path.expanduser("~")
    for d in (f"{home}/.local/bin", f"{home}/.claude/local", f"{home}/.npm-global/bin", f"{home}/.bun/bin",
              "/usr/local/bin", "/opt/homebrew/bin"):
        exe = shutil.which(name, path=d)
        if exe:
            return exe
    shell = os.environ.get("SHELL")  # GUI launchers often lack the PATH set up in shell rc files
    if shell and os.name == "posix":
        try:
            out = subprocess.run([shell, "-ilc", f"command -v {shlex.quote(name)}"],
                                 capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL).stdout
            path = out.strip().splitlines()[-1] if out.strip() else ""
            return path if os.path.isfile(path) else None
        except Exception:
            return None
    return None

def ask_backend(prompt):
    """Run the configured CLI non-interactively and return its raw text answer."""
    b = backend()
    exe = find_cli(b["bin"])
    if not exe:
        raise RuntimeError(f"{b['label']} CLI '{b['bin']}' not found on PATH. "
                           f"Install it and run `{b['bin']}` once to log in.")
    env = os.environ.copy()
    if USE_PROXY_FOR_TRANSLATION and PROXY_URL:
        env["HTTPS_PROXY"] = env["HTTP_PROXY"] = PROXY_URL
    workdir = tempfile.gettempdir()
    out_path = None
    if TRANSLATION_BACKEND == "codex":
        fd, out_path = tempfile.mkstemp(prefix="ytlyrics-", suffix=".txt")
        os.close(fd)
        cmd = [exe, "exec", "--ephemeral", "--skip-git-repo-check", "--color", "never",
               "--sandbox", "read-only", "--cd", workdir, "--output-last-message", out_path,
               *(["--model", b["model"]] if b["model"] else []),
               *(["--config", f'model_reasoning_effort="{b["effort"]}"'] if b["effort"] else []),
               *b["extra"], "-"]
        stdin = f"{SYSTEM_PROMPT}\n\n{prompt}"  # Codex has no system-prompt flag
    else:
        cmd = [exe, "-p", *(["--model", b["model"]] if b["model"] else []), "--output-format", "text",
               *(["--effort", b["effort"]] if b["effort"] else []),
               "--system-prompt", SYSTEM_PROMPT, *b["extra"]]
        stdin = prompt
    try:
        proc = subprocess.run(
            cmd, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=b["timeout"], env=env, cwd=workdir,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or f"{b['label']} failed").strip()[:800])
        answer = ""
        if out_path:
            try:
                with open(out_path, encoding="utf-8", errors="replace") as f:
                    answer = f.read()
            except OSError:
                answer = proc.stdout
        else:
            answer = proc.stdout
        if not answer.strip():
            raise RuntimeError((proc.stderr or proc.stdout or f"{b['label']} returned nothing").strip()[:800])
        return answer
    finally:
        if out_path:
            try:
                os.unlink(out_path)
            except OSError:
                pass

def translate(c):
    base = (c.language or "").split("-")[0]
    prompt = TRANSLATION_PROMPT.format(
        src=LANG_NAMES.get(base, "original-language"), tgt=TARGET_LANGUAGE, title=c.title or "unknown",
        artist=f" by {c.artist}" if c.artist else "", lyrics=c.lyrics,
    )
    want = len(c.lyrics.splitlines())
    for attempt in (1, 2):
        out = clean_translation(ask_backend(prompt))
        if want < 8 or len(out.splitlines()) >= want * 0.5 or attempt == 2:  # far too short = the model refused, retry once
            return out

# ----------------------------------------------------------------------------- GUI

import tkinter as tk
from tkinter import ttk, font as tkfont
from tkinter.scrolledtext import ScrolledText

SETTINGS_FIELDS = [
    ("target_language", "Target language", None),
    ("target_language_code", "Language code", None),
    ("translation_backend", "Translation backend", ["claude", "codex"]),
    ("claude_model", "Claude model", None),
    ("claude_effort", "Claude effort", ["", "low", "medium", "high", "xhigh", "max"]),
    ("codex_model", "Codex model", None),
    ("codex_effort", "Codex effort", ["", "low", "medium", "high", "xhigh"]),
    ("proxy_url", "Proxy URL", None),
    ("use_proxy_for_translation", "Proxy for translation", None),
    ("auto_translate", "Auto-translate", None),
    ("sync_scroll", "Sync scroll", None),
    ("require_url_match", "Require video URL match", None),
    ("fallback_to_best_guess", "Fall back to best guess", None),
    ("min_guess_score", "Min guess score", None),
    ("source_priority", "Sources (comma separated)", None),
]

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("YouTube Lyrics Finder + Translator")
        self.geometry("1150x780")
        self.minsize(720, 480)
        self.q = queue.Queue()
        self.run_id = 0
        self.current = None
        self.text_font = tkfont.nametofont("TkTextFont").copy()
        self.text_font.configure(size=12)
        self._syncing = False
        self._build()
        self._prefill_from_clipboard()
        self.after(40, self._poll)

    def _bind_select_all(self):
        def text_all(e):
            e.widget.tag_add("sel", "1.0", "end-1c")
            return "break"

        def entry_all(e):
            e.widget.select_range(0, "end")
            e.widget.icursor("end")
            return "break"

        for seq in ("<Control-a>", "<Control-A>"):  # Tk on Linux maps Ctrl+A to "line start"
            self.bind_class("Text", seq, text_all)
            self.bind_class("Entry", seq, entry_all)
            self.bind_class("TEntry", seq, entry_all)

    def _build(self):
        self._bind_select_all()
        top = ttk.Frame(self, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        ttk.Label(top, text="YouTube URL:").pack(side="left")
        self.url_var = tk.StringVar()
        entry = ttk.Entry(top, textvariable=self.url_var)
        entry.pack(side="left", fill="x", expand=True, padx=6)
        entry.bind("<Return>", lambda _e: self.find())
        entry.focus_set()
        self.find_btn = ttk.Button(top, text="Find lyrics", command=self.find)
        self.find_btn.pack(side="left")
        self.tr_btn = ttk.Button(top, text="Translate", command=self.translate)
        self.tr_btn.pack(side="left", padx=(6, 0))
        ttk.Button(top, text="Settings", command=self._open_settings).pack(side="left", padx=(8, 0))

        info = ttk.Frame(self, padding=(10, 0, 10, 4))
        info.pack(fill="x")
        self.info_var = tk.StringVar(value=self._info_text())
        ttk.Label(info, textvariable=self.info_var).pack(side="left")
        self.link = tk.Label(info, text="", fg="#2a6fdb", cursor="hand2")
        self.link.pack(side="right")
        self.link.bind("<Button-1>", lambda _e: self.current and webbrowser.open(self.current.url))

        vpane = ttk.PanedWindow(self, orient="vertical")
        vpane.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        hpane = ttk.PanedWindow(vpane, orient="horizontal")
        self.orig_txt = self._panel(hpane, "Original lyrics", "Copy original")
        self.tr_txt = self._panel(hpane, f"{TARGET_LANGUAGE} translation", "Copy translation")
        vpane.add(hpane, weight=5)
        for src, dst in ((self.orig_txt, self.tr_txt), (self.tr_txt, self.orig_txt)):
            src.configure(yscrollcommand=lambda *a, src=src, dst=dst: (src.vbar.set(*a), self._sync_scroll(src, dst)))
        logf = ttk.Frame(vpane)
        ttk.Label(logf, text="Log").pack(anchor="w")
        self.log_txt = ScrolledText(logf, height=7, wrap="word", state="disabled")
        self.log_txt.pack(fill="both", expand=True)
        vpane.add(logf, weight=1)

        self.status_var = tk.StringVar(value="Paste a YouTube link and press Enter.")
        ttk.Label(self, textvariable=self.status_var, relief="sunken", anchor="w", padding=(6, 2)).pack(fill="x", side="bottom")

    def _panel(self, pane, title, copy_label):
        frame = ttk.Frame(pane)
        head = ttk.Frame(frame)
        head.pack(fill="x")
        ttk.Label(head, text=title).pack(side="left")
        txt = ScrolledText(frame, wrap="word", font=self.text_font, undo=True)
        ttk.Button(head, text=copy_label, command=lambda: self._copy(txt)).pack(side="right")
        txt.pack(fill="both", expand=True, pady=(2, 6))
        pane.add(frame, weight=1)
        return txt

    @staticmethod
    def _px(txt, start, end):
        return (txt.count(start, end, "ypixels") or (0,))[0]

    def _scroll_pos(self, txt):
        """Top of the view as a fractional logical line, measured in pixels so partial lines count."""
        line = int(txt.index("@0,0").split(".")[0])
        top = txt.yview()[0] * self._px(txt, "1.0", "end")
        height = self._px(txt, f"{line}.0", f"{line + 1}.0") or 1
        return line - 1 + min(max((top - self._px(txt, "1.0", f"{line}.0")) / height, 0), 1)

    def _sync_scroll(self, src, dst):
        """Scroll dst to src's position, scaling by logical line count when the two texts differ."""
        if self._syncing or not SYNC_SCROLL:
            return
        n_src = int(src.index("end-1c").split(".")[0])
        n_dst = int(dst.index("end-1c").split(".")[0])
        if n_src <= 1 or n_dst <= 1:
            return
        pos = self._scroll_pos(src) * (n_dst - 1) / (n_src - 1)
        line = min(int(pos), n_dst - 1) + 1
        total = self._px(dst, "1.0", "end")
        target = (self._px(dst, "1.0", f"{line}.0") + (pos - (line - 1)) * self._px(dst, f"{line}.0", f"{line + 1}.0")) / (total or 1)
        if abs(dst.yview()[0] - target) * total < 0.5:
            return
        self._syncing = True
        try:
            dst.yview_moveto(target)
            dst.update_idletasks()  # Tk fires yscrollcommand on redraw; flush it while the guard is up
        finally:
            self._syncing = False

    @staticmethod
    def _info_text():
        return (f"Target language: {TARGET_LANGUAGE}  |  backend: {backend_label()}"
                + (f"  |  proxy: {PROXY_URL}" if PROXY_URL else ""))

    def _open_settings(self):
        win = tk.Toplevel(self)
        win.title("Settings")
        win.transient(self)
        form = ttk.Frame(win, padding=12)
        form.pack(fill="both", expand=True)
        current = config.load(NAME, DEFAULTS)
        vars_ = {}
        for row, (key, label, choices) in enumerate(SETTINGS_FIELDS):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=2, padx=(0, 10))
            default = DEFAULTS[key]
            if isinstance(default, bool):
                var = tk.BooleanVar(value=current[key])
                ttk.Checkbutton(form, variable=var).grid(row=row, column=1, sticky="w")
            else:
                value = current[key]
                var = tk.StringVar(value=", ".join(map(str, value)) if isinstance(value, list) else str(value))
                if choices:
                    ttk.Combobox(form, textvariable=var, values=choices, state="readonly", width=38).grid(row=row, column=1, sticky="we")
                else:
                    ttk.Entry(form, textvariable=var, width=40).grid(row=row, column=1, sticky="we")
            vars_[key] = var

        def save():
            new = dict(current)
            for key, var in vars_.items():
                default = DEFAULTS[key]
                raw = var.get()
                new[key] = raw if isinstance(default, bool) else config.coerce(str(raw), default)
            try:
                config.save_overrides(NAME, new, DEFAULTS)
            except OSError as e:
                self.status_var.set(f"Could not save settings: {e}")
                return
            apply_config(new)
            self._sync_scroll(self.orig_txt, self.tr_txt)
            self.info_var.set(self._info_text())
            self.status_var.set(f"Settings saved to {config.path(NAME)}")
            win.destroy()

        buttons = ttk.Frame(form)
        buttons.grid(row=len(SETTINGS_FIELDS), column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text="Save", command=save).pack(side="right")
        form.columnconfigure(1, weight=1)

    def _prefill_from_clipboard(self):
        try:
            clip = self.clipboard_get().strip()
            if "youtu" in clip and extract_video_id(clip):
                self.url_var.set(clip)
        except tk.TclError:
            pass

    def _copy(self, txt):
        self.clipboard_clear()
        self.clipboard_append(txt.get("1.0", "end-1c"))
        self.status_var.set("Copied to clipboard.")

    @staticmethod
    def _set(txt, value):
        txt.delete("1.0", "end")
        txt.insert("1.0", value)
        txt.edit_reset()

    def _log(self, msg):
        self.log_txt.configure(state="normal")
        self.log_txt.insert("end", ("\n" if self.log_txt.index("end-1c") != "1.0" else "") + msg)
        self.log_txt.see("end")
        self.log_txt.configure(state="disabled")

    def find(self):
        url = self.url_var.get().strip()
        if not extract_video_id(url):
            self.status_var.set("That doesn't look like a YouTube URL.")
            return
        self.run_id += 1
        rid = self.run_id
        self.current = None
        self._set(self.orig_txt, "")
        self._set(self.tr_txt, "")
        self.link.configure(text="")
        self.tr_btn.configure(state="normal")  # a translation still running for the old lookup is discarded
        self._log(f"--- lookup {extract_video_id(url)} ---")
        self.status_var.set("Searching sources...")
        threading.Thread(target=self._find_worker, args=(rid, url), daemon=True).start()

    def _find_worker(self, rid, url):
        t0 = time.perf_counter()
        try:
            best = find_lyrics(url, lambda m: self.q.put(("log", rid, m)))
            self.q.put(("result", rid, (best, time.perf_counter() - t0)))
        except Exception as e:
            self.q.put(("error", rid, str(e)))

    def translate(self):
        text = tidy_lines(self.orig_txt.get("1.0", "end-1c"))
        if not text:
            self.status_var.set("Nothing to translate: paste lyrics on the left or find them first.")
            return
        rid = self.run_id
        self.tr_btn.configure(state="disabled")
        self._set(self.tr_txt, "")
        self.status_var.set(f"Translating with {backend_label()}...")
        cand = replace(self.current, lyrics=text) if self.current else Candidate("manual", "", "", "", text)

        def work():
            t0 = time.perf_counter()
            try:
                self.q.put(("translation", rid, (translate(cand), time.perf_counter() - t0)))
            except subprocess.TimeoutExpired:
                self.q.put(("tr_error", rid, f"{backend()['label']} timed out."))
            except Exception as e:
                self.q.put(("tr_error", rid, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        try:
            while True:
                kind, rid, payload = self.q.get_nowait()
                if rid != self.run_id:
                    continue
                try:
                    getattr(self, f"_on_{kind}")(payload)
                except Exception as e:  # one bad message must not kill the queue pump
                    self._log(f"UI error in {kind}: {e}")
        except queue.Empty:
            pass
        self.after(40, self._poll)

    def _on_log(self, msg):
        self._log(msg)

    def _on_error(self, msg):
        self.status_var.set(f"Error: {msg}")
        self._log(f"ERROR: {msg}")

    def _on_result(self, payload):
        best, secs = payload
        if not best:
            self.status_var.set(f"No verified lyrics found ({secs:.1f}s). See the log for rejected candidates.")
            return
        self.current = best
        self._set(self.orig_txt, best.lyrics)
        lang = best.language or "?"
        bits = [best.source, f"{best.title}" + (f" - {best.artist}" if best.artist else ""), f"lang: {lang}",
                "video URL verified" if best.url_verified else "URL NOT verified",
                f"match: {best.meta_score:.2f}" if best.meta_score is not None else "match: n/a"]
        if best.notes:
            self._log(best.notes)
        self.info_var.set("  |  ".join(bits))
        self.link.configure(text="Open source page")
        who = f"{best.title} by {best.artist or 'unknown artist'}"
        self.status_var.set(f"Best guess from {best.source} ({who}), not verified. {secs:.1f}s." if best.guess
                            else f"Found on {best.source} in {secs:.1f}s.")
        if lang.split("-")[0] == TARGET_LANGUAGE_CODE:
            self._set(self.tr_txt, f"(The original lyrics are already in {TARGET_LANGUAGE}.)")
        elif AUTO_TRANSLATE:
            self.translate()

    def _on_translation(self, payload):
        text, secs = payload
        self._set(self.tr_txt, text)
        self.tr_btn.configure(state="normal")
        self.status_var.set(f"Translated in {secs:.1f}s.")

    def _on_tr_error(self, msg):
        self.tr_btn.configure(state="normal")
        self.status_var.set("Translation failed (see log).")
        self._log(f"Translation error: {msg}")

def main():
    parser = argparse.ArgumentParser(prog=NAME, description="Find lyrics for a YouTube video and translate them")
    parser.add_argument("url", nargs="?", help="YouTube URL (omit to open the GUI)")
    parser.add_argument("-t", "--translate", action="store_true", help="translate the lyrics (CLI mode)")
    parser.add_argument("-b", "--backend", choices=["claude", "codex"], help="translation backend for this run")
    parser.add_argument("-l", "--language", help="target language name for this run")
    parser.add_argument("--language-code", help="target language ISO code for this run")
    args = parser.parse_args()

    overrides = {"translation_backend": args.backend, "target_language": args.language,
                 "target_language_code": args.language_code}
    cfg = config.load(NAME, DEFAULTS)
    cfg.update({k: v for k, v in overrides.items() if v})
    apply_config(cfg)

    if not args.url:
        App().mainloop()
        return
    best = find_lyrics(args.url, lambda m: ui.console.print(Text(m, style="muted")))
    if not best:
        ui.fail("No verified lyrics found")
    if best.guess:
        ui.warn(best.notes)
    ui.console.print(Panel(Text(best.lyrics), title=Text(f"{best.title} - {best.artist}", style="name"),
                           subtitle=Text(f"{best.source} | {best.language} | {best.url}", style="muted"), border_style="info"))
    if args.translate:
        if (best.language or "").split("-")[0] == TARGET_LANGUAGE_CODE:
            ui.info(f"The original lyrics are already in {TARGET_LANGUAGE}.")
        else:
            with ui.console.status(f"Translating with {backend_label()}"):
                translated = translate(best)
            ui.console.print(Panel(Text(translated), title=Text(f"{TARGET_LANGUAGE} translation", style="name"), border_style="ok"))

if __name__ == "__main__":
    run_main(main)
