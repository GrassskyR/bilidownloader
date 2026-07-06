"""Tests for bilidownloader.py.

Run with: uv run --with pytest pytest test_bilidownloader.py
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

# Load the single-file script as a module. Register it in sys.modules before
# executing so dataclass field(default_factory=...) type resolution works.
_spec = importlib.util.spec_from_file_location(
    "bilidownloader", Path(__file__).with_name("bilidownloader.py")
)
bd = importlib.util.module_from_spec(_spec)
sys.modules["bilidownloader"] = bd
_spec.loader.exec_module(bd)


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def test_config_default_path_absent_uses_defaults(tmp_path):
    config = bd.load_config(None, tmp_path)
    assert config == bd.Config()


def test_explicit_missing_config_is_fatal(tmp_path):
    with pytest.raises(bd.FatalError):
        bd.load_config(tmp_path / "nope.toml", tmp_path)


def test_config_cli_overrides_toml(tmp_path):
    toml = tmp_path / "bilidownloader.toml"
    toml.write_text(
        'output = "./from_toml"\n'
        'quality = "720"\n'
        'cookie = "./toml_cookie.txt"\n'
        'yt_dlp_args = ["--proxy", "http://x"]\n'
    )
    config = bd.load_config(None, tmp_path)
    options = bd.merge_options(
        uid=1,
        config_data=config,
        output_arg=Path("./from_cli"),
        quality_arg="1080",
        cookie_arg=None,
    )
    # CLI wins for output and quality; cookie falls back to TOML.
    assert options.output_root == Path("./from_cli")
    assert options.quality == "1080"
    assert options.cookie_path == Path("./toml_cookie.txt")
    assert options.yt_dlp_args == ["--proxy", "http://x"]


# --------------------------------------------------------------------------- #
# Quality mapping
# --------------------------------------------------------------------------- #


def test_quality_mapping_best():
    assert bd.build_format_selector("best") == "bv*+ba/b"


def test_quality_mapping_height():
    assert (
        bd.build_format_selector("1080")
        == "bv*[height<=1080]+ba/b[height<=1080]/best[height<=1080]"
    )


def test_quality_mapping_invalid():
    options = bd.RuntimeOptions(
        uid=1,
        output_root=Path("."),
        quality="9999",
        cookie_path=None,
        yt_dlp_args=[],
    )
    with pytest.raises(bd.FatalError):
        bd.validate_options(options)


# --------------------------------------------------------------------------- #
# WBI signing
# --------------------------------------------------------------------------- #


def test_wbi_signing_is_deterministic_with_fixed_timestamp():
    keys = bd.WbiKeys(img_key="a" * 32, sub_key="b" * 32)
    params = {"mid": 123, "pn": 1, "ps": 30}
    first = bd.sign_wbi_params(params, keys, now=1700000000)
    second = bd.sign_wbi_params(params, keys, now=1700000000)
    assert first == second
    assert first["wts"] == "1700000000"
    assert len(first["w_rid"]) == 32


# --------------------------------------------------------------------------- #
# Page parsing
# --------------------------------------------------------------------------- #


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, payloads):
        self._payloads = list(payloads)
        self.calls = 0

    def get(self, url, params=None, headers=None, timeout=None):
        payload = self._payloads[self.calls]
        self.calls += 1
        return _FakeResp(payload)


def _page_payload(bvids, count, pn, ps=30):
    return {
        "code": 0,
        "data": {
            "list": {
                "vlist": [
                    {"bvid": b, "aid": 1, "title": f"t-{b}", "created": 100,
                     "pic": "", "description": "", "length": "1:00",
                     "mid": 1, "author": "x"}
                    for b in bvids
                ]
            },
            "page": {"count": count, "pn": pn, "ps": ps},
        },
    }


def test_parse_video_page_success():
    session = _FakeSession([_page_payload(["BV1", "BV2"], count=2, pn=1)])
    keys = bd.WbiKeys(img_key="a" * 32, sub_key="b" * 32)
    result = bd.fetch_video_page(session, uid=1, keys=keys, page_number=1, page_size=30)
    assert [v.bvid for v in result.videos] == ["BV1", "BV2"]
    assert result.total_count == 2


def test_parse_video_page_nonzero_code_is_fatal():
    session = _FakeSession([{"code": -400, "message": "bad"}])
    keys = bd.WbiKeys(img_key="a" * 32, sub_key="b" * 32)
    with pytest.raises(bd.FatalError):
        bd.fetch_video_page(session, uid=1, keys=keys, page_number=1, page_size=30)


def test_fetch_all_videos_aborts_on_page_failure():
    session = _FakeSession(
        [
            _page_payload(["BV1"], count=5, pn=1),
            {"code": -412, "message": "blocked"},
        ]
    )
    keys = bd.WbiKeys(img_key="a" * 32, sub_key="b" * 32)
    with pytest.raises(bd.FatalError):
        bd.fetch_all_videos(session, uid=1, keys=keys, page_size=1, sleep_seconds=0)


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #


def test_missing_state_loads_empty_state(tmp_path):
    state = bd.load_state(tmp_path / "state.json", uid=42)
    assert state.version == 1
    assert state.uid == 42
    assert state.videos == {}


def test_state_wrong_uid_is_fatal(tmp_path):
    path = tmp_path / "state.json"
    state = bd.BackupState(version=1, uid=1, last_scan_at=None, videos={})
    bd.save_state_atomic(path, state)
    with pytest.raises(bd.FatalError):
        bd.load_state(path, uid=999)


def test_state_roundtrip(tmp_path):
    path = tmp_path / "state.json"
    state = bd.BackupState(version=1, uid=7, last_scan_at="now", videos={})
    video = bd.VideoItem(
        bvid="BV1", aid=1, title="hello", created=100, pic=None,
        description=None, duration_text=None, owner_mid=None, author=None,
    )
    bd.mark_completed(state, video, output_path="/tmp/x", now="2026-01-01")
    bd.save_state_atomic(path, state)
    loaded = bd.load_state(path, uid=7)
    assert loaded.videos["BV1"].status == "completed"
    assert loaded.videos["BV1"].output_path == "/tmp/x"
    assert loaded.videos["BV1"].attempts == 1


def _item(bvid):
    return bd.VideoItem(
        bvid=bvid, aid=1, title=f"t-{bvid}", created=100, pic=None,
        description=None, duration_text=None, owner_mid=None, author=None,
    )


def test_completed_videos_are_skipped():
    state = bd.BackupState(version=1, uid=1, last_scan_at=None, videos={})
    videos = [_item("BV1"), _item("BV2")]
    bd.reconcile_state_with_scan(state, videos, "now")
    bd.mark_completed(state, videos[0], None, "now")
    selected = bd.videos_to_download(videos, state)
    assert [v.bvid for v in selected] == ["BV2"]


def test_failed_and_pending_videos_are_selected():
    state = bd.BackupState(version=1, uid=1, last_scan_at=None, videos={})
    videos = [_item("BV1"), _item("BV2"), _item("BV3")]
    bd.reconcile_state_with_scan(state, videos, "now")  # all pending
    bd.mark_failed(state, videos[1], "boom", "now")
    selected = bd.videos_to_download(videos, state)
    assert {v.bvid for v in selected} == {"BV1", "BV2", "BV3"}


# --------------------------------------------------------------------------- #
# yt-dlp command
# --------------------------------------------------------------------------- #


def test_ytdlp_command_includes_cookie_when_present(tmp_path):
    cookie = tmp_path / "cookies.txt"
    cookie.write_text("")
    options = bd.RuntimeOptions(
        uid=1, output_root=tmp_path, quality="best",
        cookie_path=cookie, yt_dlp_args=[],
    )
    cmd = bd.build_ytdlp_command(_item("BV1"), options, tmp_path)
    assert "--cookies" in cmd
    assert str(cookie) in cmd


def test_ytdlp_command_includes_configured_extra_args(tmp_path):
    options = bd.RuntimeOptions(
        uid=1, output_root=tmp_path, quality="best",
        cookie_path=None, yt_dlp_args=["--proxy", "http://127.0.0.1:7890"],
    )
    cmd = bd.build_ytdlp_command(_item("BV1"), options, tmp_path)
    assert "--proxy" in cmd
    assert "http://127.0.0.1:7890" in cmd
    assert cmd[-1] == "https://www.bilibili.com/video/BV1"


# --------------------------------------------------------------------------- #
# Exit codes
# --------------------------------------------------------------------------- #


def test_exit_code_zero_when_all_success(tmp_path, monkeypatch):
    _patch_backup(monkeypatch, exit_codes=[0, 0])
    options = _backup_options(tmp_path)
    code = bd.run_backup(options, bd.Console())
    assert code == 0


def test_exit_code_one_when_any_video_fails(tmp_path, monkeypatch):
    _patch_backup(monkeypatch, exit_codes=[0, 1])
    options = _backup_options(tmp_path)
    code = bd.run_backup(options, bd.Console())
    assert code == 1


def test_exit_code_two_for_fatal_validation_error(tmp_path):
    options = bd.RuntimeOptions(
        uid=-1, output_root=tmp_path, quality="best",
        cookie_path=None, yt_dlp_args=[],
    )
    with pytest.raises(bd.FatalError):
        bd.run_backup(options, bd.Console())


def _backup_options(tmp_path):
    return bd.RuntimeOptions(
        uid=1, output_root=tmp_path, quality="best",
        cookie_path=None, yt_dlp_args=[],
    )


def _patch_backup(monkeypatch, exit_codes):
    """Stub out external tools, network, and yt-dlp for run_backup tests."""
    monkeypatch.setattr(bd, "ensure_external_tools", lambda: None)
    monkeypatch.setattr(bd, "build_bilibili_session", lambda cookie: object())
    monkeypatch.setattr(
        bd, "get_wbi_keys", lambda session: bd.WbiKeys("a" * 32, "b" * 32)
    )
    monkeypatch.setattr(
        bd, "fetch_all_videos",
        lambda *a, **k: [_item("BV1"), _item("BV2")],
    )

    codes = iter(exit_codes)

    def fake_run(command):
        code = next(codes)
        return (code, None if code == 0 else f"yt-dlp exited with code {code}")

    monkeypatch.setattr(bd, "run_ytdlp", fake_run)
