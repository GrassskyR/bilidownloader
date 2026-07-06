#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "requests>=2.32",
#   "typer>=0.12",
#   "rich>=13.7",
#   "yt-dlp>=2025.1.0",
# ]
# ///
"""Back up all public uploaded videos for a single Bilibili UID.

Fetches the user's public upload list, downloads each video through yt-dlp,
saves metadata and thumbnails, and records per-BV progress in a JSON state
file so repeated runs skip completed videos and retry failed or new ones.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, Mapping, Sequence
from urllib.parse import urlparse

import requests
import typer
from rich.console import Console

# --------------------------------------------------------------------------- #
# Defaults and constants
# --------------------------------------------------------------------------- #

DEFAULT_OUTPUT = Path("./downloads")
DEFAULT_QUALITY = "best"
DEFAULT_PAGE_SIZE = 30
DEFAULT_LIST_SLEEP_SECONDS = 0.5
DEFAULT_ORDER = "pubdate"
DEFAULT_TID = 0

VALID_QUALITIES = {"best", "2160", "1440", "1080", "720", "480"}

STATE_VERSION = 1

BROWSER_UA = "Mozilla/5.0"

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
ARC_SEARCH_URL = "https://api.bilibili.com/x/space/wbi/arc/search"

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]


class FatalError(Exception):
    """A fatal error that should abort the run with exit code 2."""


# --------------------------------------------------------------------------- #
# Internal types
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Config:
    output: Path | None = None
    quality: str | None = None
    cookie: Path | None = None
    yt_dlp_args: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RuntimeOptions:
    uid: int
    output_root: Path
    quality: str
    cookie_path: Path | None
    yt_dlp_args: list[str]
    page_size: int = DEFAULT_PAGE_SIZE
    list_sleep_seconds: float = DEFAULT_LIST_SLEEP_SECONDS


@dataclass(frozen=True)
class WbiKeys:
    img_key: str
    sub_key: str


@dataclass(frozen=True)
class VideoItem:
    bvid: str
    aid: int | None
    title: str
    created: int | None
    pic: str | None
    description: str | None
    duration_text: str | None
    owner_mid: int | None
    author: str | None


@dataclass(frozen=True)
class PageResult:
    videos: list[VideoItem]
    total_count: int
    page_number: int
    page_size: int


@dataclass
class VideoRecord:
    bvid: str
    title: str
    status: Literal["pending", "completed", "failed"]
    first_seen_at: str
    updated_at: str
    created: int | None = None
    output_path: str | None = None
    last_error: str | None = None
    attempts: int = 0


@dataclass
class BackupState:
    version: int
    uid: int
    last_scan_at: str | None
    videos: dict[str, VideoRecord]


# --------------------------------------------------------------------------- #
# Time helpers
# --------------------------------------------------------------------------- #


def now_iso() -> str:
    """Local timezone ISO-8601 timestamp."""
    return datetime.now(timezone.utc).astimezone().isoformat()


# --------------------------------------------------------------------------- #
# Configuration and validation
# --------------------------------------------------------------------------- #


def load_config(config_arg: Path | None, cwd: Path) -> Config:
    """Load configuration from an explicit or default TOML file."""
    if config_arg is not None:
        path = config_arg
        if not path.exists():
            raise FatalError(f"Config file not found: {path}")
    else:
        path = cwd / "bilidownloader.toml"
        if not path.exists():
            return Config()

    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise FatalError(f"Failed to read config file {path}: {exc}") from exc

    output = data.get("output")
    quality = data.get("quality")
    cookie = data.get("cookie")
    yt_dlp_args = data.get("yt_dlp_args", [])

    if not isinstance(yt_dlp_args, list) or not all(
        isinstance(x, str) for x in yt_dlp_args
    ):
        raise FatalError("Config 'yt_dlp_args' must be a list of strings")

    return Config(
        output=Path(output) if output is not None else None,
        quality=str(quality) if quality is not None else None,
        cookie=Path(cookie) if cookie is not None else None,
        yt_dlp_args=list(yt_dlp_args),
    )


def merge_options(
    uid: int,
    config_data: Config,
    output_arg: Path | None,
    quality_arg: str | None,
    cookie_arg: Path | None,
) -> RuntimeOptions:
    """Merge CLI args over TOML config over built-in defaults."""
    output_root = output_arg or config_data.output or DEFAULT_OUTPUT
    quality = quality_arg or config_data.quality or DEFAULT_QUALITY
    cookie_path = cookie_arg or config_data.cookie

    return RuntimeOptions(
        uid=uid,
        output_root=output_root,
        quality=quality,
        cookie_path=cookie_path,
        yt_dlp_args=list(config_data.yt_dlp_args),
        page_size=DEFAULT_PAGE_SIZE,
        list_sleep_seconds=DEFAULT_LIST_SLEEP_SECONDS,
    )


def validate_options(options: RuntimeOptions) -> None:
    """Validate merged runtime options; raise FatalError on any problem."""
    if options.uid <= 0:
        raise FatalError(f"UID must be a positive integer, got {options.uid}")

    if options.quality not in VALID_QUALITIES:
        raise FatalError(
            f"Invalid quality '{options.quality}'. "
            f"Valid values: {', '.join(sorted(VALID_QUALITIES))}"
        )

    if options.cookie_path is not None and not options.cookie_path.exists():
        raise FatalError(f"Cookie file not found: {options.cookie_path}")


def ensure_external_tools() -> None:
    """Ensure ffmpeg and ffprobe are available; raise FatalError otherwise."""
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        raise FatalError(
            f"Required external tool(s) missing: {', '.join(missing)}. "
            "Install ffmpeg (which provides ffprobe) and ensure it is on PATH. "
            "See https://ffmpeg.org/download.html"
        )


# --------------------------------------------------------------------------- #
# HTTP and cookies
# --------------------------------------------------------------------------- #


def load_netscape_cookies(cookie_path: Path) -> requests.cookies.RequestsCookieJar:
    """Parse a Netscape-format cookie file into a RequestsCookieJar."""
    jar = requests.cookies.RequestsCookieJar()
    try:
        text = cookie_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FatalError(f"Failed to read cookie file {cookie_path}: {exc}") from exc

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            # "#HttpOnly_" prefixed lines are real cookies; handle them.
            if stripped.startswith("#HttpOnly_"):
                stripped = stripped[len("#HttpOnly_"):]
            else:
                continue
        parts = stripped.split("\t")
        if len(parts) != 7:
            continue
        domain, _flag, path, _secure, _expires, name, value = parts
        jar.set(name, value, domain=domain, path=path)
    return jar


def build_bilibili_session(cookie_path: Path | None) -> requests.Session:
    """Create a requests session with browser-like headers and optional cookies."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": BROWSER_UA,
            "Referer": "https://www.bilibili.com/",
        }
    )
    if cookie_path is not None:
        session.cookies.update(load_netscape_cookies(cookie_path))
    return session


# --------------------------------------------------------------------------- #
# WBI signing
# --------------------------------------------------------------------------- #


def get_wbi_keys(session: requests.Session) -> WbiKeys:
    """Fetch the current WBI img/sub keys from the nav API."""
    try:
        resp = session.get(NAV_URL, timeout=30)
    except requests.RequestException as exc:
        raise FatalError(f"WBI key request failed: {exc}") from exc

    try:
        data = resp.json()
    except ValueError as exc:
        raise FatalError(f"WBI key response is not valid JSON: {exc}") from exc

    if data.get("code") != 0:
        # nav returns code -101 when not logged in, but wbi_img is still present.
        wbi_img = (data.get("data") or {}).get("wbi_img")
        if not wbi_img:
            raise FatalError(
                f"WBI key request returned code {data.get('code')}: "
                f"{data.get('message')}"
            )

    try:
        wbi_img = data["data"]["wbi_img"]
        img_url = wbi_img["img_url"]
        sub_url = wbi_img["sub_url"]
    except (KeyError, TypeError) as exc:
        raise FatalError("WBI key response missing wbi_img fields") from exc

    img_key = Path(urlparse(img_url).path).stem
    sub_key = Path(urlparse(sub_url).path).stem
    return WbiKeys(img_key=img_key, sub_key=sub_key)


def get_mixin_key(raw: str) -> str:
    """Reorder the concatenated key by MIXIN_KEY_ENC_TAB, keep first 32 chars."""
    return "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]


def sign_wbi_params(
    params: Mapping[str, Any],
    keys: WbiKeys,
    now: int | None = None,
) -> dict[str, str]:
    """Sign query params with the WBI algorithm, returning wts and w_rid added."""
    mixin_key = get_mixin_key(keys.img_key + keys.sub_key)
    wts = int(time.time()) if now is None else now

    signed: dict[str, str] = {str(k): str(v) for k, v in params.items()}
    signed["wts"] = str(wts)

    # Sort by key ascending, strip forbidden characters from values.
    forbidden = "!'()*"
    cleaned = {
        key: "".join(ch for ch in value if ch not in forbidden)
        for key, value in sorted(signed.items())
    }

    query = urllib.parse.urlencode(cleaned, quote_via=urllib.parse.quote)
    w_rid = hashlib.md5((query + mixin_key).encode()).hexdigest()

    cleaned["w_rid"] = w_rid
    return cleaned


# --------------------------------------------------------------------------- #
# Bilibili listing
# --------------------------------------------------------------------------- #


def _parse_video_item(raw: Mapping[str, Any]) -> VideoItem:
    return VideoItem(
        bvid=str(raw["bvid"]),
        aid=raw.get("aid"),
        title=str(raw.get("title", "")),
        created=raw.get("created"),
        pic=raw.get("pic"),
        description=raw.get("description"),
        duration_text=raw.get("length"),
        owner_mid=raw.get("mid"),
        author=raw.get("author"),
    )


def fetch_video_page(
    session: requests.Session,
    uid: int,
    keys: WbiKeys,
    page_number: int,
    page_size: int,
) -> PageResult:
    """Fetch and parse a single page of the upload list."""
    params = {
        "mid": uid,
        "order": DEFAULT_ORDER,
        "tid": DEFAULT_TID,
        "pn": page_number,
        "ps": page_size,
    }
    signed = sign_wbi_params(params, keys)

    headers = {"Referer": f"https://space.bilibili.com/{uid}/video"}
    try:
        resp = session.get(ARC_SEARCH_URL, params=signed, headers=headers, timeout=30)
    except requests.RequestException as exc:
        raise FatalError(f"Upload list request failed: {exc}") from exc

    try:
        data = resp.json()
    except ValueError as exc:
        raise FatalError(f"Upload list response is not valid JSON: {exc}") from exc

    code = data.get("code")
    if code == -412:
        raise FatalError(
            "Upload list request blocked by risk control (code -412). "
            "Try again later, use a cookie, or add a proxy/sleep via yt_dlp_args."
        )
    if code != 0:
        raise FatalError(
            f"Upload list API error code {code}: {data.get('message')}"
        )

    body = data.get("data") or {}
    try:
        vlist = body["list"]["vlist"]
    except (KeyError, TypeError) as exc:
        raise FatalError("Upload list response missing data.list.vlist") from exc

    try:
        total_count = body["page"]["count"]
        pn = body["page"]["pn"]
        ps = body["page"]["ps"]
    except (KeyError, TypeError) as exc:
        raise FatalError("Upload list response missing data.page fields") from exc

    videos = [_parse_video_item(item) for item in vlist]
    return PageResult(
        videos=videos,
        total_count=int(total_count),
        page_number=int(pn),
        page_size=int(ps),
    )


def fetch_all_videos(
    session: requests.Session,
    uid: int,
    keys: WbiKeys,
    page_size: int,
    sleep_seconds: float,
) -> list[VideoItem]:
    """Fetch every page of the upload list, aborting on any page failure."""
    all_videos: list[VideoItem] = []
    page_number = 1
    while True:
        result = fetch_video_page(session, uid, keys, page_number, page_size)
        all_videos.extend(result.videos)

        # Stop once we've collected everything or a page returns nothing.
        if not result.videos:
            break
        if len(all_videos) >= result.total_count:
            break

        page_number += 1
        if sleep_seconds > 0:
            time.sleep(sleep_seconds)

    return all_videos


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #


def state_path_for(output_root: Path, uid: int) -> Path:
    return output_root / str(uid) / ".bilidownloader" / "state.json"


def video_output_dir(output_root: Path, uid: int) -> Path:
    return output_root / str(uid)


def _record_from_dict(raw: Mapping[str, Any]) -> VideoRecord:
    return VideoRecord(
        bvid=str(raw["bvid"]),
        title=str(raw.get("title", "")),
        status=raw.get("status", "pending"),
        first_seen_at=str(raw.get("first_seen_at", "")),
        updated_at=str(raw.get("updated_at", "")),
        created=raw.get("created"),
        output_path=raw.get("output_path"),
        last_error=raw.get("last_error"),
        attempts=int(raw.get("attempts", 0)),
    )


def load_state(path: Path, uid: int) -> BackupState:
    """Load state from disk, or return a fresh empty state if absent."""
    if not path.exists():
        return BackupState(version=STATE_VERSION, uid=uid, last_scan_at=None, videos={})

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FatalError(f"State file is invalid JSON: {path}: {exc}") from exc

    state_uid = data.get("uid")
    if state_uid != uid:
        raise FatalError(
            f"State file UID {state_uid} does not match requested UID {uid}: {path}"
        )

    videos = {
        bvid: _record_from_dict(rec)
        for bvid, rec in (data.get("videos") or {}).items()
    }
    return BackupState(
        version=int(data.get("version", STATE_VERSION)),
        uid=uid,
        last_scan_at=data.get("last_scan_at"),
        videos=videos,
    )


def save_state_atomic(path: Path, state: BackupState) -> None:
    """Write state to a temp file then atomically replace the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")

    payload = {
        "version": state.version,
        "uid": state.uid,
        "last_scan_at": state.last_scan_at,
        "videos": {
            bvid: {
                "bvid": rec.bvid,
                "title": rec.title,
                "created": rec.created,
                "status": rec.status,
                "first_seen_at": rec.first_seen_at,
                "updated_at": rec.updated_at,
                "output_path": rec.output_path,
                "last_error": rec.last_error,
                "attempts": rec.attempts,
            }
            for bvid, rec in state.videos.items()
        },
    }

    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def reconcile_state_with_scan(
    state: BackupState,
    scanned_videos: Sequence[VideoItem],
    scanned_at: str,
) -> None:
    """Add unseen videos as pending; leave existing records untouched."""
    for video in scanned_videos:
        if video.bvid not in state.videos:
            state.videos[video.bvid] = VideoRecord(
                bvid=video.bvid,
                title=video.title,
                status="pending",
                first_seen_at=scanned_at,
                updated_at=scanned_at,
                created=video.created,
            )
    state.last_scan_at = scanned_at


def videos_to_download(
    scanned_videos: Sequence[VideoItem],
    state: BackupState,
) -> list[VideoItem]:
    """Return scanned videos whose state is not completed."""
    selected: list[VideoItem] = []
    for video in scanned_videos:
        record = state.videos.get(video.bvid)
        if record is None or record.status != "completed":
            selected.append(video)
    return selected


# --------------------------------------------------------------------------- #
# yt-dlp
# --------------------------------------------------------------------------- #


def build_format_selector(quality: str) -> str:
    if quality == "best":
        return "bv*+ba/b"
    height = int(quality)
    return (
        f"bv*[height<={height}]+ba/b[height<={height}]/best[height<={height}]"
    )


def build_ytdlp_command(
    video: VideoItem,
    options: RuntimeOptions,
    output_dir: Path,
) -> list[str]:
    format_selector = build_format_selector(options.quality)
    output_template = str(
        output_dir / "%(upload_date)s - %(title)s [%(id)s].%(ext)s"
    )
    cookies_args = (
        ["--cookies", str(options.cookie_path)] if options.cookie_path else []
    )
    return [
        sys.executable,
        "-m",
        "yt_dlp",
        "--format",
        format_selector,
        "--output",
        output_template,
        "--write-info-json",
        "--write-thumbnail",
        "--no-write-playlist-metafiles",
        "--newline",
        *cookies_args,
        *options.yt_dlp_args,
        f"https://www.bilibili.com/video/{video.bvid}",
    ]


def run_ytdlp(command: list[str]) -> tuple[int, str | None]:
    """Run yt-dlp, streaming its output; return (exit_code, error_message)."""
    try:
        proc = subprocess.run(command, check=False)
    except OSError as exc:
        return 1, f"Failed to launch yt-dlp: {exc}"
    if proc.returncode != 0:
        return proc.returncode, f"yt-dlp exited with code {proc.returncode}"
    return 0, None


# --------------------------------------------------------------------------- #
# State transitions
# --------------------------------------------------------------------------- #


def mark_completed(
    state: BackupState,
    video: VideoItem,
    output_path: str | None,
    now: str,
) -> None:
    record = state.videos.get(video.bvid)
    if record is None:
        record = VideoRecord(
            bvid=video.bvid,
            title=video.title,
            status="completed",
            first_seen_at=now,
            updated_at=now,
            created=video.created,
        )
        state.videos[video.bvid] = record
    record.status = "completed"
    record.updated_at = now
    record.output_path = output_path
    record.last_error = None
    record.attempts += 1


def mark_failed(
    state: BackupState,
    video: VideoItem,
    error: str,
    now: str,
) -> None:
    record = state.videos.get(video.bvid)
    if record is None:
        record = VideoRecord(
            bvid=video.bvid,
            title=video.title,
            status="failed",
            first_seen_at=now,
            updated_at=now,
            created=video.created,
        )
        state.videos[video.bvid] = record
    record.status = "failed"
    record.updated_at = now
    record.last_error = error
    record.attempts += 1


# --------------------------------------------------------------------------- #
# Main workflow
# --------------------------------------------------------------------------- #


def run_backup(options: RuntimeOptions, console: Console) -> int:
    # 1. Validate. 2. Check external tools.
    validate_options(options)
    ensure_external_tools()

    # 3. Create video output directory.
    output_dir = video_output_dir(options.output_root, options.uid)
    output_dir.mkdir(parents=True, exist_ok=True)

    # 4-6. Session with headers and optional cookies.
    session = build_bilibili_session(options.cookie_path)

    # 7. Fetch WBI keys.
    console.print(f"[bold]Backing up UID[/bold] {options.uid}")
    console.print(f"[bold]Output:[/bold] {output_dir}")
    console.print("Fetching WBI keys...")
    keys = get_wbi_keys(session)

    # 8-9. Fetch all video pages (aborts on failure via FatalError).
    console.print("Scanning upload list...")
    scanned = fetch_all_videos(
        session,
        options.uid,
        keys,
        options.page_size,
        options.list_sleep_seconds,
    )
    console.print(f"Scanned [bold]{len(scanned)}[/bold] videos")

    # 10. Load state.
    state_path = state_path_for(options.output_root, options.uid)
    state = load_state(state_path, options.uid)

    # 11-12. Reconcile and save once.
    scanned_at = now_iso()
    reconcile_state_with_scan(state, scanned, scanned_at)
    save_state_atomic(state_path, state)

    # 13. Build download list.
    to_download = videos_to_download(scanned, state)
    skipped = len(scanned) - len(to_download)
    console.print(
        f"Skipping [bold]{skipped}[/bold] completed, "
        f"attempting [bold]{len(to_download)}[/bold] this run"
    )

    completed_this_run = 0
    failed_this_run = 0

    # 14. Download each selected video.
    try:
        for index, video in enumerate(to_download, start=1):
            console.print(
                f"[cyan][{index}/{len(to_download)}][/cyan] "
                f"{video.bvid} — {video.title}"
            )
            command = build_ytdlp_command(video, options, output_dir)
            exit_code, error = run_ytdlp(command)
            now = now_iso()
            if exit_code == 0:
                mark_completed(state, video, None, now)
                completed_this_run += 1
                console.print(f"  [green]✓ completed[/green] {video.bvid}")
            else:
                mark_failed(state, video, error or "unknown error", now)
                failed_this_run += 1
                console.print(f"  [red]✗ failed[/red] {video.bvid}: {error}")
            save_state_atomic(state_path, state)
    except KeyboardInterrupt:
        # Current record already saved with its true status; do not mark done.
        console.print("\n[yellow]Interrupted by user[/yellow]")
        _print_summary(
            console,
            options,
            output_dir,
            state_path,
            len(scanned),
            skipped,
            len(to_download),
            completed_this_run,
            failed_this_run,
        )
        return 1

    # 15. Summary.
    _print_summary(
        console,
        options,
        output_dir,
        state_path,
        len(scanned),
        skipped,
        len(to_download),
        completed_this_run,
        failed_this_run,
    )

    # 16. Exit code.
    return 1 if failed_this_run > 0 else 0


def _print_summary(
    console: Console,
    options: RuntimeOptions,
    output_dir: Path,
    state_path: Path,
    total_scanned: int,
    skipped: int,
    attempted: int,
    completed: int,
    failed: int,
) -> None:
    console.print()
    console.print("[bold]Summary[/bold]")
    console.print(f"  Total scanned:     {total_scanned}")
    console.print(f"  Skipped completed: {skipped}")
    console.print(f"  Attempted:         {attempted}")
    console.print(f"  Completed:         {completed}")
    console.print(f"  Failed:            {failed}")
    console.print(f"  Output directory:  {output_dir}")
    console.print(f"  State file:        {state_path}")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

app = typer.Typer(add_completion=False)


@app.command()
def main(
    uid: Annotated[int, typer.Argument(help="Bilibili user UID/mid")],
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Output directory")
    ] = None,
    quality: Annotated[
        str | None,
        typer.Option("--quality", "-q", help="best|2160|1440|1080|720|480"),
    ] = None,
    cookie: Annotated[
        Path | None, typer.Option("--cookie", help="Netscape cookie file")
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", help="TOML config file")
    ] = None,
) -> None:
    """Back up all public uploaded videos for one Bilibili UID."""
    console = Console()
    try:
        config_data = load_config(config, Path.cwd())
        options = merge_options(uid, config_data, output, quality, cookie)
        exit_code = run_backup(options, console)
    except FatalError as exc:
        console.print(f"[red]Fatal error:[/red] {exc}")
        raise typer.Exit(code=2)
    raise typer.Exit(code=exit_code)


if __name__ == "__main__":
    app()
