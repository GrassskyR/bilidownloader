# Bilibili UID Public Video Backup Script Plan

## Summary

Implement a single-file `uv` Python CLI named `bilidownloader.py`.

The script backs up all public uploaded videos for one Bilibili UID. It fetches the user's public upload list itself, downloads each video through `yt-dlp`, saves video metadata and thumbnails, and records per-BV progress in a JSON state file so repeated runs skip completed videos and retry failed or new videos.

The repository is currently empty, so implementation starts from scratch.

External facts this plan depends on:

- Bilibili upload list API: `GET https://api.bilibili.com/x/space/wbi/arc/search`
- WBI key API: `GET https://api.bilibili.com/x/web-interface/nav`
- WBI signing requires `wts` and `w_rid`
- `yt-dlp` supports `--format`, `--output`, `--write-info-json`, `--write-thumbnail`, and `--cookies`
- `ffmpeg` and `ffprobe` are required external binaries for reliable audio/video merging

## File And Dependency Shape

Create one file:

```text
bilidownloader.py
```

Use PEP 723 `uv` script metadata at the top:

```python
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
```

Do not create a Python package for v1.
Do not create `pyproject.toml` for v1.

Example usage:

```bash
uv run bilidownloader.py 123456
uv run bilidownloader.py 123456 --output ./downloads --quality 1080
uv run bilidownloader.py 123456 --cookie ./cookies.txt
uv run bilidownloader.py 123456 --config ./bilidownloader.toml
```

Runtime requirements:

- `uv`
- Python `>=3.11`
- external `ffmpeg`
- external `ffprobe`

The script must check `ffmpeg` and `ffprobe` at startup with `shutil.which()`.
If either is missing, exit early with a clear installation message.
Do not attempt to install them automatically.

## Public CLI And Config

Use Typer for the CLI.

Command signature:

```python
def main(
    uid: Annotated[int, typer.Argument(help="Bilibili user UID/mid")],
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    quality: Annotated[str | None, typer.Option("--quality", "-q")] = None,
    cookie: Annotated[Path | None, typer.Option("--cookie")] = None,
    config: Annotated[Path | None, typer.Option("--config")] = None,
) -> None:
    ...
```

Configuration rules:

- If `--config` is provided, read that TOML file.
- If `--config` is provided and the file does not exist, exit with code `2`.
- If `--config` is not provided, try to read `./bilidownloader.toml`.
- If `./bilidownloader.toml` does not exist, ignore it and use defaults.
- CLI arguments override TOML values.
- TOML values override built-in defaults.

TOML schema:

```toml
output = "./downloads"
quality = "best"
cookie = "./cookies.txt"

yt_dlp_args = [
  "--proxy", "http://127.0.0.1:7890",
  "--sleep-requests", "1"
]
```

Built-in defaults:

```python
DEFAULT_OUTPUT = Path("./downloads")
DEFAULT_QUALITY = "best"
DEFAULT_PAGE_SIZE = 30
DEFAULT_LIST_SLEEP_SECONDS = 0.5
DEFAULT_ORDER = "pubdate"
DEFAULT_TID = 0
```

Accepted quality values:

```python
{"best", "2160", "1440", "1080", "720", "480"}
```

Merged runtime options type:

```python
@dataclass(frozen=True)
class RuntimeOptions:
    uid: int
    output_root: Path
    quality: str
    cookie_path: Path | None
    yt_dlp_args: list[str]
    page_size: int = 30
    list_sleep_seconds: float = 0.5
```

## External APIs

### Bilibili WBI Key API

Endpoint:

```http
GET https://api.bilibili.com/x/web-interface/nav
```

Headers:

```http
User-Agent: Mozilla/5.0
Referer: https://www.bilibili.com/
```

Cookie:

- Optional.
- If `--cookie` is provided, use that cookie file for this request.

Required response fields:

```python
json_data["code"] == 0
json_data["data"]["wbi_img"]["img_url"]
json_data["data"]["wbi_img"]["sub_url"]
```

Extract keys:

```python
img_key = Path(urlparse(img_url).path).stem
sub_key = Path(urlparse(sub_url).path).stem
```

### Bilibili Upload List API

Endpoint:

```http
GET https://api.bilibili.com/x/space/wbi/arc/search
```

Headers:

```http
User-Agent: Mozilla/5.0
Referer: https://space.bilibili.com/{uid}/video
```

Cookie:

- Optional.
- If `--cookie` is provided, use that cookie file for this request.

Unsigned query params:

```python
{
    "mid": uid,
    "order": "pubdate",
    "tid": 0,
    "pn": page_number,
    "ps": 30,
}
```

Signed query params:

```python
{
    "mid": uid,
    "order": "pubdate",
    "tid": 0,
    "pn": page_number,
    "ps": 30,
    "wts": unix_seconds,
    "w_rid": md5_signature,
}
```

Response handling:

- `code == 0`: parse page.
- `code == -412`: fatal error, likely request blocked or risk control.
- any other non-zero `code`: fatal API error including `code` and `message`.
- missing `data.list.vlist`: fatal schema error.
- missing `data.page.count`: fatal schema error.

Used response fields:

```python
data.list.vlist[].bvid
data.list.vlist[].aid
data.list.vlist[].title
data.list.vlist[].created
data.list.vlist[].pic
data.list.vlist[].description
data.list.vlist[].length
data.list.vlist[].mid
data.list.vlist[].author
data.page.count
data.page.pn
data.page.ps
```

### yt-dlp Invocation

Do not require a system `yt-dlp` command.
Use the `yt-dlp` Python dependency through the current interpreter:

```python
[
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
    *yt_dlp_args,
    f"https://www.bilibili.com/video/{bvid}",
]
```

Cookie args:

```python
cookies_args = ["--cookies", str(cookie_path)] if cookie_path else []
```

Output template:

```python
str(output_dir / "%(upload_date)s - %(title)s [%(id)s].%(ext)s")
```

Video URL:

```python
f"https://www.bilibili.com/video/{bvid}"
```

Quality mapping:

```python
def build_format_selector(quality: str) -> str:
    if quality == "best":
        return "bv*+ba/b"
    height = int(quality)
    return f"bv*[height<={height}]+ba/b[height<={height}]/best[height<={height}]"
```

## Internal Types

```python
@dataclass(frozen=True)
class Config:
    output: Path | None = None
    quality: str | None = None
    cookie: Path | None = None
    yt_dlp_args: list[str] = field(default_factory=list)
```

```python
@dataclass(frozen=True)
class WbiKeys:
    img_key: str
    sub_key: str
```

```python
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
```

```python
@dataclass(frozen=True)
class PageResult:
    videos: list[VideoItem]
    total_count: int
    page_number: int
    page_size: int
```

```python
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
```

```python
@dataclass
class BackupState:
    version: int
    uid: int
    last_scan_at: str | None
    videos: dict[str, VideoRecord]
```

## Function Signatures

Configuration and validation:

```python
def load_config(config_arg: Path | None, cwd: Path) -> Config:
    ...

def merge_options(
    uid: int,
    config_data: Config,
    output_arg: Path | None,
    quality_arg: str | None,
    cookie_arg: Path | None,
) -> RuntimeOptions:
    ...

def validate_options(options: RuntimeOptions) -> None:
    ...

def ensure_external_tools() -> None:
    ...
```

HTTP and cookies:

```python
def build_bilibili_session(cookie_path: Path | None) -> requests.Session:
    ...

def load_netscape_cookies(cookie_path: Path) -> requests.cookies.RequestsCookieJar:
    ...
```

WBI signing:

```python
def get_wbi_keys(session: requests.Session) -> WbiKeys:
    ...

def get_mixin_key(raw: str) -> str:
    ...

def sign_wbi_params(
    params: Mapping[str, Any],
    keys: WbiKeys,
    now: int | None = None,
) -> dict[str, str]:
    ...
```

Bilibili listing:

```python
def fetch_video_page(
    session: requests.Session,
    uid: int,
    keys: WbiKeys,
    page_number: int,
    page_size: int,
) -> PageResult:
    ...

def fetch_all_videos(
    session: requests.Session,
    uid: int,
    keys: WbiKeys,
    page_size: int,
    sleep_seconds: float,
) -> list[VideoItem]:
    ...
```

State:

```python
def state_path_for(output_root: Path, uid: int) -> Path:
    ...

def video_output_dir(output_root: Path, uid: int) -> Path:
    ...

def load_state(path: Path, uid: int) -> BackupState:
    ...

def save_state_atomic(path: Path, state: BackupState) -> None:
    ...

def reconcile_state_with_scan(
    state: BackupState,
    scanned_videos: Sequence[VideoItem],
    scanned_at: str,
) -> None:
    ...

def videos_to_download(
    scanned_videos: Sequence[VideoItem],
    state: BackupState,
) -> list[VideoItem]:
    ...
```

yt-dlp:

```python
def build_format_selector(quality: str) -> str:
    ...

def build_ytdlp_command(
    video: VideoItem,
    options: RuntimeOptions,
    output_dir: Path,
) -> list[str]:
    ...

def run_ytdlp(command: list[str]) -> tuple[int, str | None]:
    ...
```

State transitions:

```python
def mark_completed(
    state: BackupState,
    video: VideoItem,
    output_path: str | None,
    now: str,
) -> None:
    ...

def mark_failed(
    state: BackupState,
    video: VideoItem,
    error: str,
    now: str,
) -> None:
    ...
```

Main workflow:

```python
def run_backup(options: RuntimeOptions, console: Console) -> int:
    ...
```

## WBI Signing Details

Use this mixin table:

```python
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]
```

Algorithm:

1. Concatenate `img_key + sub_key`.
2. Reorder by `MIXIN_KEY_ENC_TAB`.
3. Keep first 32 characters as `mixin_key`.
4. Copy params.
5. Add `wts = int(time.time())`.
6. Sort params by key ascending.
7. Convert all values to strings.
8. Remove these characters from every value: `!'()*`
9. URL-encode sorted params using percent encoding with spaces as `%20`, not `+`.
10. Compute `w_rid = md5((encoded_query + mixin_key).encode()).hexdigest()`.
11. Return params plus `wts` and `w_rid`.

Implementation detail:

```python
urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
```

## State File Schema

State file path:

```text
<output>/<uid>/.bilidownloader/state.json
```

Example:

```json
{
  "version": 1,
  "uid": 123456,
  "last_scan_at": "2026-07-06T10:00:00+08:00",
  "videos": {
    "BVxxxx": {
      "bvid": "BVxxxx",
      "title": "example title",
      "created": 1700000000,
      "status": "completed",
      "first_seen_at": "2026-07-06T10:00:00+08:00",
      "updated_at": "2026-07-06T10:05:00+08:00",
      "output_path": null,
      "last_error": null,
      "attempts": 1
    }
  }
}
```

State rules:

- Missing state file means empty state with `version=1`.
- Existing state with a different `uid` is fatal.
- Invalid JSON state is fatal.
- On every successful scan, unseen BV records are added as `pending`.
- Existing `completed` records remain `completed`.
- Existing `failed` records are retried on the next run.
- Existing `pending` records are attempted.
- Completed records are skipped.
- After each video result, save state atomically.

Atomic save algorithm:

1. Create parent directory.
2. Write JSON to `state.json.tmp`.
3. Flush file.
4. `os.fsync()`.
5. `os.replace(tmp_path, state_path)`.

## Control Flow

`run_backup()` must execute in this order:

1. Validate UID, quality, config, output path, and cookie path.
2. Check `ffmpeg` and `ffprobe`.
3. Create video output directory: `<output>/<uid>`.
4. Create Bilibili `requests.Session`.
5. Add browser-like headers.
6. Load optional Netscape cookie file into the session.
7. Fetch WBI keys.
8. Fetch all video pages.
9. Abort before downloading if any page fails.
10. Load state from `<output>/<uid>/.bilidownloader/state.json`.
11. Reconcile scanned videos into state.
12. Save reconciled state once.
13. Build download list from scanned videos where state is not `completed`.
14. For each selected video:
    - show Rich video-level progress.
    - build yt-dlp command.
    - run yt-dlp.
    - if exit code is `0`, mark completed.
    - if exit code is non-zero, mark failed.
    - save state atomically.
15. Print summary:
    - total scanned
    - skipped completed
    - attempted this run
    - completed this run
    - failed this run
    - output directory
    - state file path
16. Return exit code.

Exit codes:

- `0`: no fatal error and no failed videos.
- `1`: one or more videos failed.
- `2`: validation, tooling, config, state, or API fatal error.

## Error Handling

Fatal errors:

- UID is invalid.
- quality is invalid.
- explicit `--config` path does not exist.
- provided cookie path does not exist.
- cookie file cannot be read.
- `ffmpeg` is missing.
- `ffprobe` is missing.
- WBI key request fails.
- upload list request fails.
- upload list response has non-zero API code.
- upload list response is missing required fields.
- state file is invalid JSON.
- state file UID differs from requested UID.

Non-fatal per-video errors:

- yt-dlp exits with non-zero code.
- yt-dlp download or merge fails.
- network error during yt-dlp execution.

Ctrl+C behavior:

- Let the current yt-dlp subprocess receive the interrupt.
- Do not mark the current video completed unless yt-dlp exits with code `0`.
- Keep already-saved completed/failed records.
- Exit non-zero.

## Progress And Output

Use Rich for high-level progress only.

Display:

- UID
- output directory
- number of scanned videos
- current video index
- current video title
- skipped/completed/failed counts

Do not parse yt-dlp percentage output in v1.
Let yt-dlp print its own download progress to stdout/stderr.

## Test Plan

Recommended test file:

```text
test_bilidownloader.py
```

Use `pytest` if tests are added.

Tests to implement:

- `test_config_default_path_absent_uses_defaults`
- `test_explicit_missing_config_is_fatal`
- `test_config_cli_overrides_toml`
- `test_quality_mapping_best`
- `test_quality_mapping_height`
- `test_quality_mapping_invalid`
- `test_wbi_signing_is_deterministic_with_fixed_timestamp`
- `test_parse_video_page_success`
- `test_parse_video_page_nonzero_code_is_fatal`
- `test_fetch_all_videos_aborts_on_page_failure`
- `test_missing_state_loads_empty_state`
- `test_state_wrong_uid_is_fatal`
- `test_state_roundtrip`
- `test_completed_videos_are_skipped`
- `test_failed_and_pending_videos_are_selected`
- `test_ytdlp_command_includes_cookie_when_present`
- `test_ytdlp_command_includes_configured_extra_args`
- `test_exit_code_zero_when_all_success`
- `test_exit_code_one_when_any_video_fails`
- `test_exit_code_two_for_fatal_validation_error`

Manual acceptance checks:

```bash
uv run bilidownloader.py <small_uid> --output /tmp/bili-test --quality 720
uv run bilidownloader.py <same_uid> --output /tmp/bili-test --quality 720
uv run bilidownloader.py <same_uid> --config ./bilidownloader.toml
```

Expected manual results:

- First run downloads videos.
- Second run skips completed videos.
- Failed videos are retried.
- New videos are detected after a fresh scan.
- Missing `ffmpeg` or `ffprobe` fails early.
- Invalid config fails with exit code `2`.

## Out Of Scope For v1

- Downloading favorites.
- Downloading collections.
- Downloading bangumi.
- Downloading private or login-only content as a primary target.
- Downloading subtitles.
- Downloading danmaku.
- Multi-UID config.
- Automatic ffmpeg installation.
- Publishing as a Python package.
