#!/usr/bin/env aerolaunch
# requires: requests[socks]
# Downloads every URL from a list file in parallel, with resume, retries and per-host headers.
import argparse
import hashlib
import os
import signal
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from random import uniform
from threading import Lock, local
from time import sleep
from urllib.parse import parse_qs, urlparse

import requests
from requests.adapters import HTTPAdapter
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TransferSpeedColumn
from urllib3.exceptions import MaxRetryError, ProtocolError
from urllib3.util.retry import Retry

from aerolib import config, ui
from aerolib.cli import run

NAME = "bulkdl"
DEFAULTS = {
    "output_dir": "./files/",
    "max_workers": 10,
    "max_metadata_attempts": 20,
    "max_download_attempts": 80,
    "retry_sleep": 60.0,
    "max_retry_sleep": 120.0,
    "proxy": "",
    "trust_cache": False,
    "connect_timeout": 12.0,
    "read_timeout": 90.0,
    "user_agent": "Mozilla/5.0 (X11; Linux x86_64; rv:136.0) Gecko/20100101 Firefox/136.0",
    # Maps a host substring to the headers sent to matching hosts, e.g. { "example.com" = { "Referer" = "https://example.com/" } }
    "platform_headers": {},
}
SESSION_POOL_SIZE = 32
CHUNK_SIZE = 32768

# Statuses worth another try, anything else (404, 403, 410, ...) is permanent.
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

REASON_PATTERNS = (
    ("too many 429", "rate limited (429)"),
    ("connection refused", "connection refused"),
    ("connection reset", "connection reset"),
    ("connection aborted", "connection aborted"),
    ("broken pipe", "broken pipe"),
    ("incompleteread", "truncated response"),
    ("chunkedencoding", "truncated response"),
    ("connecttimeout", "connect timeout"),
    ("readtimeout", "read timeout"),
    ("timed out", "timeout"),
    ("temporary failure in name resolution", "dns failure"),
    ("name or service not known", "dns failure"),
    ("socks", "proxy error"),
    ("tunnel connection failed", "proxy error"),
    ("ssl", "tls error"),
)

def shorten(name):
    if len(name) < 25:
        return name
    return f"{name[:9]}^{name[-15:]}"

def root_cause(exc):
    """Peels the requests/urllib3 wrappers down to the exception that actually explains it."""
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        nxt = None
        if isinstance(current, MaxRetryError):
            nxt = current.reason
        elif isinstance(current, ProtocolError) and current.args and isinstance(current.args[-1], BaseException):
            nxt = current.args[-1]
        elif current.args and isinstance(current.args[0], BaseException):
            nxt = current.args[0]
        if nxt is None:
            break
        current = nxt
    return current

def brief_exception(exc):
    """A short phrase instead of the nested pool/url/retry dump."""
    root = root_cause(exc)
    text = " ".join(str(root).split())
    haystack = f"{type(root).__name__} {text}".lower()
    for needle, label in REASON_PATTERNS:
        if needle in haystack:
            return label
    if len(text) > 90:
        text = f"{text[:89]}..."
    return f"{type(root).__name__}: {text}" if text else type(root).__name__

def parse_retry_after(resp):
    value = resp.headers.get("retry-after")
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())

def get_content_length(resp):
    length = int(resp.headers.get("content-length", 0) or 0)
    if length > 0:
        return length
    content_range = resp.headers.get("content-range", "")
    if "/" in content_range:
        try:
            return int(content_range.rsplit("/", 1)[1])
        except ValueError:
            return 0
    return 0

class DoneCache:
    """Remembers the size of every completed download, keyed by a hash of its destination path.

    An entry is dropped as soon as the file is gone or its size no longer matches.
    """

    def __init__(self, file):
        self.file = file
        self.sizes = {}
        self.lock = Lock()
        if file.is_file():
            for line in file.read_text().splitlines():
                key, _, size = line.partition("\t")
                if size.isdigit():
                    self.sizes[key] = int(size)
        file.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def key(path):
        return hashlib.sha256(os.path.abspath(path).encode()).hexdigest()

    def is_done(self, path, trust=False):
        """True when the file was downloaded before. With trust, the file itself is never checked."""
        key = self.key(path)
        with self.lock:
            size = self.sizes.get(key)
            if size is None:
                return False
            if trust:
                return True
            try:
                if os.stat(path).st_size == size:
                    return True
            except FileNotFoundError:
                pass
            del self.sizes[key]
            self.rewrite()
            return False

    def set(self, path, size):
        key = self.key(path)
        with self.lock:
            if self.sizes.get(key) == size:
                return
            self.sizes[key] = size
            with self.file.open("a") as f:
                f.write(f"{key}\t{size}\n")

    def rewrite(self):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text("".join(f"{k}\t{v}\n" for k, v in self.sizes.items()))
        os.replace(tmp, self.file)

class Downloader:
    def __init__(self, args, urls):
        self.args = args
        self.urls = urls
        self.timeout = (args.connect_timeout, args.read_timeout)
        self.cache = DoneCache(config.CACHE_DIR / f"{NAME}.tsv")
        self.sessions = local()
        self.dest_lock = Lock()
        self.dest_paths = set()
        self.counts = {"downloaded": 0, "skipped": 0, "failed": 0}
        self.progress = Progress(
            TextColumn("[name]{task.fields[filename]}", justify="right"),
            BarColumn(bar_width=None),
            "[progress.percentage]{task.percentage:>3.1f}%",
            "•", DownloadColumn(), "•", TransferSpeedColumn(), "•",
            TextColumn("{task.fields[status]}", justify="right"),
            console=ui.console,
        )

    def count(self, outcome):
        with self.dest_lock:
            self.counts[outcome] += 1

    def log(self, message):
        # markup=False so brackets in filenames are not eaten as rich tags.
        self.progress.console.log(message, markup=False, _stack_offset=2)

    def position(self, index):
        return f"{index + 1}/{len(self.urls)}"

    def headers_for(self, netloc):
        headers = {"Accept": "*/*", "Connection": "close"}
        netloc = netloc.lower()
        for key, platform in self.args.platform_headers.items():
            if key in netloc:
                return {**headers, **platform}
        return {**headers, "User-Agent": self.args.user_agent}

    def build_session(self):
        session = requests.Session()
        session.headers = {}
        session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        if self.args.proxy:
            session.proxies.update({"http": self.args.proxy, "https": self.args.proxy})
        # urllib3 only papers over transport hiccups here. Statuses (429 above all) are handed back
        # to us instead of being retried blindly inside the pool, which turned every rate limit into
        # a RetryError with no backoff at all.
        retry = Retry(total=None, connect=2, read=1, status=0, other=0, backoff_factor=0.5, status_forcelist=(),
                      raise_on_status=False, respect_retry_after_header=True, allowed_methods=frozenset({"HEAD", "GET"}))
        adapter = HTTPAdapter(pool_connections=SESSION_POOL_SIZE, pool_maxsize=SESSION_POOL_SIZE, max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def get_session(self):
        if not hasattr(self.sessions, "session"):
            self.sessions.session = self.build_session()
        return self.sessions.session

    def backoff_delay(self, attempt, retry_after=None):
        """Exponential backoff with jitter, never longer than max_retry_sleep."""
        cap = self.args.max_retry_sleep
        if retry_after is not None:
            delay = min(retry_after, cap)
        else:
            ceiling = min(self.args.retry_sleep * (2 ** min(attempt - 1, 8)), cap)
            # Jitter the whole range so workers that failed together do not come back together.
            delay = uniform(ceiling * 0.5, ceiling)
        return min(delay + uniform(0.4, 1.8), cap)

    def log_failure(self, url, index, message, reason, attempt, limit, wait):
        self.log(f'{message} "{url.split("?")[0]}" ({self.position(index)}): {reason} (attempt {attempt}/{limit}, retrying in {wait:.0f}s)')

    def log_permanent(self, url, index, reason):
        self.log(f'Skipping "{url.split("?")[0]}" ({self.position(index)}): {reason}')

    def log_giveup(self, url, index, phase, attempts, reason):
        self.log(f'Giving up on {phase} after {attempts} attempts for "{url.split("?")[0]}" ({self.position(index)}): {reason}')

    def log_unhandled(self, url, index, exc):
        trace = traceback.extract_tb(exc.__traceback__)
        location = f"{os.path.basename(trace[-1].filename)}:{trace[-1].lineno} in {trace[-1].name}" if trace else "unknown location"
        self.log(f'Unhandled exception for "{url.split("?")[0]}" ({self.position(index)}): {brief_exception(exc)} @ {location}')
        if self.args.debug_traceback:
            self.log("".join(traceback.format_exception(exc)))

    def retry_wait(self, task_id, index, attempt, limit, delay):
        self.progress.update(task_id, status=f"{self.position(index)} retry {attempt}/{limit}")
        sleep(delay)
        self.progress.update(task_id, status=self.position(index))

    def metadata_probe(self, session, url, headers):
        try:
            head_resp = session.head(url, headers=headers, timeout=self.timeout)
            if head_resp.ok or head_resp.status_code not in (500, 502, 503, 504):
                return head_resp, "head"
            head_resp.close()
        except requests.RequestException:
            pass
        get_resp = session.get(url, headers={**headers, "Range": "bytes=0-0"}, stream=True, timeout=self.timeout)
        return get_resp, "range-get"

    def reserve_path(self, dest_path):
        """Picks a destination no other URL in this run uses, so reruns map to the same files."""
        with self.dest_lock:
            if dest_path in self.dest_paths:
                path, i = Path(dest_path), 1
                while (candidate := f"{path.parent}/{path.stem} ({i}){path.suffix}") in self.dest_paths:
                    i += 1
                dest_path = candidate
            self.dest_paths.add(dest_path)
        return dest_path

    def probe_length(self, session, url, index, base_headers, task_id):
        """Returns the file size (0 if unknown), or None when the URL should be dropped."""
        attempt = 0
        while True:
            attempt += 1
            retry_after = None
            try:
                resp, probe_type = self.metadata_probe(session, url, base_headers)
            except requests.RequestException as exc:
                reason = brief_exception(exc)
            else:
                if resp.ok:
                    length = get_content_length(resp)
                    resp.close()
                    return length
                status = resp.status_code
                reason = f"HTTP {status} from {probe_type}"
                retry_after = parse_retry_after(resp)
                resp.close()
                if status not in RETRYABLE_STATUS:
                    self.log_permanent(url, index, f"{reason}, not retryable")
                    return None
            if attempt >= self.args.max_metadata_attempts:
                self.log_giveup(url, index, "metadata", attempt, reason)
                return None
            wait = self.backoff_delay(attempt, retry_after)
            self.log_failure(url, index, "Metadata request failed for", reason, attempt, self.args.max_metadata_attempts, wait)
            self.retry_wait(task_id, index, attempt, self.args.max_metadata_attempts, wait)

    def stream_to_file(self, session, url, index, parsed, filename, dest_path, base_headers, task_id, start_from):
        """Downloads with resume and retries. Returns the final size, or None when it was skipped or gave up."""
        attempt = 0
        resp = None
        while True:
            attempt += 1
            retry_after = None
            made_progress = False
            try:
                resp = session.get(url, stream=True, headers={**base_headers, "Range": f"bytes={start_from}-"}, timeout=self.timeout)
            except requests.RequestException as exc:
                resp = None
                reason = brief_exception(exc)
            else:
                if start_from > 0 and resp.status_code == 200:
                    self.log(f'{parsed.netloc} ignored resume range for "{filename}", restarting from zero.')
                    start_from = 0
                    self.progress.update(task_id, completed=0)
                if resp.status_code == 416:
                    self.log(f'Skipped "{dest_path}" ({self.position(index)})')
                    resp.close()
                    self.count("skipped")
                    return None
                reason = None
                if not resp.ok:
                    status = resp.status_code
                    reason = f"HTTP {status}"
                    retry_after = parse_retry_after(resp)
                    resp.close()
                    resp = None
                    if status not in RETRYABLE_STATUS:
                        self.log_permanent(url, index, f"{reason}, not retryable")
                        self.count("failed")
                        return None
            if reason is None:
                with open(dest_path, "ab" if start_from > 0 else "wb") as f:
                    self.progress.start_task(task_id)
                    received = 0
                    try:
                        for data in resp.iter_content(CHUNK_SIZE):
                            if not data:
                                continue
                            self.progress.update(task_id, advance=len(data))
                            start_from += len(data)
                            received += len(data)
                            f.write(data)
                        resp.close()
                        return start_from
                    except requests.RequestException as exc:
                        reason = f"{parsed.netloc} broke the connection: {brief_exception(exc)}"
                    except Exception as exc:
                        reason = f"write/streaming error: {brief_exception(exc)}"
                    resp.close()
                    resp = None
                    made_progress = received > 0
            if attempt >= self.args.max_download_attempts:
                self.log_giveup(url, index, "download", attempt, reason)
                self.count("failed")
                return None
            wait = self.backoff_delay(attempt, retry_after)
            self.log_failure(url, index, "Download failed for", reason, attempt, self.args.max_download_attempts, wait)
            self.retry_wait(task_id, index, attempt, self.args.max_download_attempts, wait)
            if made_progress:
                # Bytes did arrive, so the transport works, start the backoff over.
                attempt = 0

    def download(self, index):
        task_id = None
        url = "<unknown>"
        try:
            url = self.urls[index].strip()
            parsed = urlparse(url)
            query = parse_qs(parsed.query)
            base_headers = self.headers_for(parsed.netloc)
            filename = query["f"][0] if "f" in query else Path(parsed.path).name
            if "prefix" in query:
                filename = os.path.join(query["prefix"][0], filename)
            dest_path = self.reserve_path(os.path.join(self.args.output_dir, filename))
            if self.cache.is_done(dest_path, self.args.trust_cache):
                self.count("skipped")
                return
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            task_id = self.progress.add_task("download", filename=shorten(os.path.basename(filename)), status=self.position(index), start=False)
            session = self.get_session()

            length = self.probe_length(session, url, index, base_headers, task_id)
            if length is None:
                self.count("failed")
                return
            if length > 0:
                self.progress.update(task_id, total=length)

            start_from = 0
            if os.path.isfile(dest_path):
                size = os.stat(dest_path).st_size
                if length > 0 and size >= length:
                    self.log(f'Skipped "{dest_path}" ({self.position(index)})')
                    self.cache.set(dest_path, size)
                    self.count("skipped")
                    return
                start_from = size
                self.progress.update(task_id, advance=start_from)

            final_size = self.stream_to_file(session, url, index, parsed, filename, dest_path, base_headers, task_id, start_from)
            if final_size is not None:
                self.cache.set(dest_path, final_size)
                self.count("downloaded")
                self.log(f'Downloaded "{dest_path}" ({self.position(index)})')
        except Exception as exc:
            self.count("failed")
            self.log_unhandled(url, index, exc)
        finally:
            if task_id is not None:
                self.progress.remove_task(task_id)

    def run(self):
        with self.progress:
            with ThreadPoolExecutor(max_workers=self.args.max_workers) as executor:
                list(executor.map(self.download, range(len(self.urls))))

def parse_args():
    cfg = config.load(NAME, DEFAULTS)
    parser = argparse.ArgumentParser(prog=NAME, description="Download every URL from a list file in parallel, with resume and retries")
    parser.add_argument("source", nargs="?", default="list.txt", help="file with one URL per line (default: %(default)s)")
    parser.add_argument("-o", "--output-dir", default=cfg["output_dir"], help="destination folder (default: %(default)s)")
    parser.add_argument("-j", "--max-workers", type=int, default=cfg["max_workers"], help="parallel downloads (default: %(default)s)")
    parser.add_argument("--max-metadata-attempts", type=int, default=cfg["max_metadata_attempts"], help="(default: %(default)s)")
    parser.add_argument("--max-download-attempts", type=int, default=cfg["max_download_attempts"], help="(default: %(default)s)")
    parser.add_argument("--retry-sleep", type=float, default=cfg["retry_sleep"], help="base backoff in seconds (default: %(default)s)")
    parser.add_argument("--max-retry-sleep", type=float, default=cfg["max_retry_sleep"], help="backoff cap in seconds (default: %(default)s)")
    parser.add_argument("-x", "--proxy", default=cfg["proxy"], help="proxy URL, e.g. socks5h://127.0.0.1:1080 (default: none)")
    parser.add_argument("--connect-timeout", type=float, default=cfg["connect_timeout"], help="(default: %(default)s)")
    parser.add_argument("--read-timeout", type=float, default=cfg["read_timeout"], help="(default: %(default)s)")
    parser.add_argument("--user-agent", default=cfg["user_agent"], help="User-Agent for hosts without platform headers")
    parser.add_argument("--trust-cache", action=argparse.BooleanOptionalAction, default=cfg["trust_cache"],
                        help="skip cached files even if they are missing or their size changed (default: %(default)s)")
    parser.add_argument("--debug-traceback", action="store_true", help="log full tracebacks of unexpected errors")
    args = parser.parse_args()
    args.platform_headers = cfg["platform_headers"]
    return args

def main():
    args = parse_args()
    source = Path(args.source)
    if not source.is_file():
        ui.fail(f"{ui.path(source)} not found")
    urls = [line for line in source.read_text().splitlines() if line.strip()]
    if not urls:
        ui.fail("The URL list is empty")

    ui.header("Bulk download", f"{len(urls)} URLs, {args.max_workers} workers -> {args.output_dir}")
    downloader = Downloader(args, urls)

    def interrupt(signum, frame):
        downloader.progress.stop()
        ui.err_console.print("[warn]Interrupted[/warn]")
        os._exit(130)

    signal.signal(signal.SIGINT, interrupt)
    downloader.run()
    c = downloader.counts
    ui.ok(f"{c['downloaded']} downloaded, {c['skipped']} skipped, {c['failed']} failed")

if __name__ == "__main__":
    run(main)
