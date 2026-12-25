"""v4.13.0: resumable encodes + usability upgrades — regression tests.

Locked in here:

  - checkpoint segments persist an interrupted encode across runs (the
    audio pass and finished segments are reused; the encode continues
    from the first missing segment and the cache is released once the
    output verifies);
  - a truncated segment (crash mid-write) is detected and re-encoded,
    never trusted;
  - the resume cache is keyed on source identity AND encode settings;
    stale caches are GC'd by age;
  - --no-resume / --resume-segment CLI flags and launch_gui plumbing;
  - live-progress parsing helpers (ffmpeg "time=" regex, H:MM:SS fmt);
  - SessionLog rotation for the persistent transcript;
  - the failure-reason roll-up used by the queue summary.
"""
from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from conftest import capture_signal
from conftest import load_program_module

_m = load_program_module()
EncoderWorker = _m.EncoderWorker
VIDEO_CODECS = _m.VIDEO_CODECS
AUDIO_PROFILES = _m.AUDIO_PROFILES
RESOLUTION_PRESETS = _m.RESOLUTION_PRESETS


def _has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


# ── CLI / launch plumbing ───────────────────────────────────────────────────

class TestResumeCli:
    def test_defaults_on(self):
        args = _m.build_parser().parse_args([])
        assert args.resume is True
        assert args.resume_segment == 600

    def test_no_resume_flag(self):
        args = _m.build_parser().parse_args(["--no-resume"])
        assert args.resume is False

    def test_resume_segment_flag(self):
        args = _m.build_parser().parse_args(["--resume-segment", "90"])
        assert args.resume_segment == 90

    def test_launch_gui_signature(self):
        sig = inspect.signature(_m.launch_gui)
        assert sig.parameters["resume"].default is True
        assert sig.parameters["resume_segment"].default == 600

    def test_worker_reads_env_flags(self, mock_env):
        mock_env.av1an_flags["resumable"] = False
        mock_env.av1an_flags["resume_segment_seconds"] = 90
        worker = EncoderWorker(
            in_dir=Path("/tmp"), out_dir=Path("/tmp"),
            video_codec=VIDEO_CODECS[0], audio_profile=AUDIO_PROFILES[0],
            container=_m.CONTAINER_PROFILES[0], crf=26,
            preset_label="Medium (6)", delete_source=False, env=mock_env,
            extensions={".mkv"}, resolution=RESOLUTION_PRESETS[0],
        )
        assert worker.resumable is False
        assert worker.resume_segment_seconds == 90

    def test_segment_seconds_floor(self, mock_env):
        """Below 30s the clamp applies — finer granularity only buys
        concat overhead."""
        mock_env.av1an_flags["resume_segment_seconds"] = 5
        worker = EncoderWorker(
            in_dir=Path("/tmp"), out_dir=Path("/tmp"),
            video_codec=VIDEO_CODECS[0], audio_profile=AUDIO_PROFILES[0],
            container=_m.CONTAINER_PROFILES[0], crf=26,
            preset_label="Medium (6)", delete_source=False, env=mock_env,
            extensions={".mkv"}, resolution=RESOLUTION_PRESETS[0],
        )
        assert worker.resume_segment_seconds == 30


# ── segment plan + cache keying + GC ────────────────────────────────────────

class TestSegmentPlan:
    def test_plan_splits_with_short_tail(self):
        plan = _m._resume_segment_plan(75, 30)
        assert [(s["index"], s["start"], s["dur"]) for s in plan] == [
            (0, 0.0, 30.0), (1, 30.0, 30.0), (2, 60.0, 15.0),
        ]

    def test_plan_single_segment(self):
        plan = _m._resume_segment_plan(20, 30)
        assert len(plan) == 1 and plan[0]["dur"] == 20.0

    def test_plan_drops_subhalf_second_residue(self):
        plan = _m._resume_segment_plan(60.4, 30)
        assert [s["start"] for s in plan] == [0.0, 30.0]


class TestResumeKeying:
    def test_same_source_same_settings_same_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        src = tmp_path / "movie.mkv"
        src.write_bytes(b"\0" * 2048)
        sig = "libsvtav1|26|6|libopus|mkv|-|0.00"
        assert _m._resume_dir_for(src, sig) == _m._resume_dir_for(src, sig)

    def test_settings_change_invalidates(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        src = tmp_path / "movie.mkv"
        src.write_bytes(b"\0" * 2048)
        a = _m._resume_dir_for(src, "libsvtav1|26|6|libopus|mkv|-|0.00")
        b = _m._resume_dir_for(src, "libsvtav1|30|6|libopus|mkv|-|0.00")
        assert a != b

    def test_source_content_change_invalidates(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        src = tmp_path / "movie.mkv"
        src.write_bytes(b"\0" * 2048)
        sig = "libsvtav1|26|6|libopus|mkv|-|0.00"
        before = _m._resume_dir_for(src, sig)
        src.write_bytes(b"\0" * 4096)  # re-download / edit
        after = _m._resume_dir_for(src, sig)
        assert before != after

    def test_gc_removes_stale_caches(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        root = tmp_path / "resume"
        root.mkdir()
        fresh = root / "fresh"
        fresh.mkdir()
        (fresh / "manifest.json").write_text("{}")
        stale = root / "stale"
        stale.mkdir()
        (stale / "manifest.json").write_text("{}")
        old = time.time() - 20 * 86400
        os.utime(stale, (old, old))
        removed = _m._resume_gc()
        assert removed == 1
        assert fresh.exists() and not stale.exists()


# ── live progress helpers ───────────────────────────────────────────────────

class TestProgressHelpers:
    def test_time_regex(self):
        m = _m._FFMPEG_TIME_RE.search(
            "frame= 120 fps= 12 q=30.0 size= 1024kB time=00:12:34.56 bitrate=..."
        )
        assert m is not None and m.group(1) == "00" and m.group(2) == "12"
        h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
        assert h * 3600 + mi * 60 + s == pytest.approx(754.56)

    def test_time_regex_hours(self):
        m = _m._FFMPEG_TIME_RE.search("time=1:02:03.12")
        assert m is not None
        assert int(m.group(1)) == 1 and int(m.group(2)) == 2

    def test_fmt_hms(self):
        assert _m._fmt_hms(65) == "1:05"
        assert _m._fmt_hms(3725) == "1:02:05"
        assert _m._fmt_hms(None) == "?"
        assert _m._fmt_hms(-1) == "?"


# ── SessionLog ──────────────────────────────────────────────────────────────

class TestSessionLog:
    def test_write_and_rotation(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        # session files are named by wall-clock second — force distinct
        # stamps so five sessions in one test produce five files.
        fake_clock = {"stamp": 0}

        def fake_strftime(fmt):
            fake_clock["stamp"] += 1
            return f"fake-{fake_clock['stamp']:04d}"

        monkeypatch.setattr(_m.time, "strftime", fake_strftime)
        last_path = None
        for i in range(5):
            sl = _m.SessionLog(max_files=3)
            path = sl.start()
            if path is None:
                pytest.skip("state dir unwritable")
            sl.write(f"line {i}")
            sl.close()
            last_path = path
        base = last_path.parent
        remaining = sorted(base.glob("session-*.log"))
        assert len(remaining) <= 3, (
            f"rotation should cap at max_files, found {remaining}"
        )
        assert "line 4" in last_path.read_text()
        # keep-3 means the 3rd-newest session survives, the two oldest rotate
        assert any("line 2" in p.read_text() for p in remaining)
        assert not any("line 0" in p.read_text() for p in remaining)

    def test_unwritable_state_disables_not_crashes(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "nope"))
        # read-only parent → start() returns None, write() is a no-op
        (tmp_path / "nope").mkdir()
        os.chmod(tmp_path / "nope", 0o500)
        sl = _m.SessionLog()
        try:
            sl.start()
            sl.write("hello")  # must not raise
            assert sl.path is None or sl.path.exists()
        finally:
            os.chmod(tmp_path / "nope", 0o700)


# ── failure roll-up ─────────────────────────────────────────────────────────

class TestFailureRecords:
    def test_fail_records_and_dedup(self, mock_env):
        worker = EncoderWorker.__new__(EncoderWorker)
        worker.log_msg = capture_signal([])
        worker._current_filename = "movie.mkv"
        worker._fail("[1/2] movie.mkv — FAIL: timeout (exceeded 86400s limit)")
        worker._fail("[1/2] movie.mkv — FAIL: timeout (exceeded 86400s limit)")
        worker._current_filename = "other.mkv"
        worker._fail("[2/2] other.mkv — FAIL: ffmpeg error (rc=234): boom")
        records = worker._fail_records
        assert len(records) == 2
        assert records[0] == ("movie.mkv", "timeout (exceeded 86400s limit)")
        assert records[1][0] == "other.mkv"
        assert "boom" in records[1][1]


# ── real-encode resume (needs ffmpeg) ───────────────────────────────────────

@pytest.mark.skipif(not _has_ffmpeg(), reason="needs ffmpeg + ffprobe")
class TestResumeEndToEnd:
    SEG_SECONDS = 30
    DURATION = 75  # → 3 segments (30 + 30 + 15)

    def _source(self, tmp_path):
        src = tmp_path / "in" / "movie.mkv"
        src.parent.mkdir(exist_ok=True)
        subprocess.run(
            [
                shutil.which("ffmpeg"),
                "-f", "lavfi",
                "-i", f"testsrc2=size=320x240:rate=24:duration={self.DURATION}",
                "-f", "lavfi", f"-i", f"sine=frequency=440:duration={self.DURATION}",
                "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "300k",
                "-c:a", "aac", "-y", str(src),
            ],
            capture_output=True, text=True, timeout=300,
        )
        assert src.exists(), "could not build test source"
        return src

    def _worker(self, tmp_path, monkeypatch):
        # isolate the persistent resume cache per test
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        env = _m.EnvProbe()
        env.distro = _m.detect_distro()
        env.ffmpeg_path = shutil.which("ffmpeg")
        env.ffprobe_path = shutil.which("ffprobe")
        env.av1an_flags = {
            "concat_method": "ffmpeg",
            "resumable": True,
            "resume_segment_seconds": self.SEG_SECONDS,
        }
        env.ffmpeg_libs = {"libsvtav1": True, "libvpx": True, "libx265": True,
                           "libopus": True, "libvorbis": True, "flac": True}
        env.cpu = _m.CpuTopology(4, 8, 2, "Test")
        env.errors, env.errors = [], []
        env.warnings = []
        out_dir = tmp_path / "out"
        out_dir.mkdir(exist_ok=True)
        worker = EncoderWorker(
            in_dir=(tmp_path / "in"), out_dir=out_dir,
            video_codec=VIDEO_CODECS[0], audio_profile=AUDIO_PROFILES[0],
            container=_m.CONTAINER_PROFILES[0], crf=40,
            preset_label="Faster (2)", delete_source=False, env=env,
            extensions={".mkv"}, resolution=RESOLUTION_PRESETS[0],
            use_ffmpeg_fallback=True,
        )
        logs: list[str] = []
        worker.log_msg = capture_signal(logs)
        worker.progress_msg = MagicMock()
        return worker, logs

    def test_full_run_then_cache_released(self, tmp_path, monkeypatch):
        src = self._source(tmp_path)
        worker, logs = self._worker(tmp_path, monkeypatch)
        worker.run()
        assert worker.success_count == 1 and worker.fail_count == 0, "\n".join(logs)
        out = next((tmp_path / "out").rglob("*_archived.mkv"), None)
        assert out is not None
        probe = subprocess.run(
            [shutil.which("ffprobe"), "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,codec_name", "-of", "json",
             str(out)],
            capture_output=True, text=True, timeout=30,
        )
        data = json.loads(probe.stdout)
        assert float(data["format"]["duration"]) >= 0.95 * self.DURATION
        codecs = {(s["codec_type"], s["codec_name"]) for s in data["streams"]}
        assert ("video", "av1") in codecs and ("audio", "opus") in codecs
        # verified output → cache released
        assert not (tmp_path / "resume").exists() or \
            not any((tmp_path / "resume").iterdir())

    def test_interrupted_run_resumes(self, tmp_path, monkeypatch):
        """The headline feature: STOP on the 2nd video segment keeps the
        audio pass + 1st segment; the next run continues from there."""
        src = self._source(tmp_path)
        resume_root = tmp_path / "resume"

        w1, logs1 = self._worker(tmp_path, monkeypatch)
        real = w1._run_with_stop_check
        calls = {"video": 0}

        def interrupting(cmd, env=None, timeout=None, log_prefix="  "):
            joined = " ".join(cmd)
            if "seg_000" in joined:
                calls["video"] += 1
                if calls["video"] == 2:
                    return ("stop", -9, "", "")
            return real(cmd, env=env, timeout=timeout, log_prefix=log_prefix)

        w1._run_with_stop_check = interrupting
        w1.run()
        assert calls["video"] >= 2, "segmented path did not run"
        key_dir = next(d for d in resume_root.iterdir() if d.is_dir())
        segs = sorted(p.name for p in key_dir.iterdir())
        assert "seg_0000.mkv" in segs, f"first segment lost: {segs}"
        assert "audio.mkv" in segs and "manifest.json" in segs
        assert "seg_0001.mkv" not in segs, "interrupted segment must be removed"

        time.sleep(1.1)  # distinct mtimes between runs
        w2, logs2 = self._worker(tmp_path, monkeypatch)
        w2.run()
        assert w2.success_count == 1 and w2.fail_count == 0, "\n".join(logs2)
        assert any("1/3 segments already encoded" in m for m in logs2), (
            "second run did not reuse the finished segment"
        )
        out = next((tmp_path / "out").rglob("*_archived.mkv"), None)
        assert out is not None
        probe = subprocess.run(
            [shutil.which("ffprobe"), "-v", "error", "-show_entries",
             "format=duration", "-of", "csv=p=0", str(out)],
            capture_output=True, text=True, timeout=30,
        )
        assert float(probe.stdout.strip()) >= 0.95 * self.DURATION
        # completed + verified → cache released
        assert not any(resume_root.iterdir())

    def test_truncated_segment_is_reencoded_not_trusted(self, tmp_path, monkeypatch):
        """A segment cut off mid-write (hard crash) must fail validation."""
        src = self._source(tmp_path)
        worker, logs = self._worker(tmp_path, monkeypatch)
        worker.run()  # full encode to populate... then simulate a crash:
        # rebuild the cache: re-run after removing the OUTPUT and
        # truncating a segment is not possible post-release, so test the
        # validator directly against a truncated real segment.
        # Produce one real segment first.
        resume_root = tmp_path / "resume"
        resume_root.mkdir(exist_ok=True)
        seg = resume_root / "seg_0000.mkv"
        subprocess.run(
            [
                shutil.which("ffmpeg"),
                "-ss", "0", "-i", str(src), "-t", str(self.SEG_SECONDS),
                "-c:v", "libsvtav1", "-preset", "10", "-crf", "40",
                "-pix_fmt", "yuv420p10le", "-g", "240", "-an", "-y", str(seg),
            ],
            capture_output=True, text=True, timeout=300,
        )
        assert seg.exists()
        assert worker._resume_segment_valid(seg, self.SEG_SECONDS) is True
        truncated = resume_root / "seg_truncated.mkv"
        data = seg.read_bytes()
        truncated.write_bytes(data[: int(len(data) * 0.4)])
        assert worker._resume_segment_valid(truncated, self.SEG_SECONDS) is False

    def test_timeout_keeps_earlier_segments(self, tmp_path, monkeypatch):
        """A segment hitting the per-file timeout must not discard the
        finished ones — that is the resume value the timeout preserves."""
        src = self._source(tmp_path)
        resume_root = tmp_path / "resume"
        w1, logs1 = self._worker(tmp_path, monkeypatch)
        real = w1._run_with_stop_check
        calls = {"video": 0}

        def timing_out(cmd, env=None, timeout=None, log_prefix="  "):
            joined = " ".join(cmd)
            if "seg_000" in joined:
                calls["video"] += 1
                if calls["video"] == 3:
                    Path(joined.split()[-1]).unlink(missing_ok=True)
                    return ("timeout", -9, "", "")
            return real(cmd, env=env, timeout=timeout, log_prefix=log_prefix)

        w1._run_with_stop_check = timing_out
        w1.run()
        assert w1.fail_count == 1
        key_dir = next(d for d in resume_root.iterdir() if d.is_dir())
        segs = sorted(p.name for p in key_dir.iterdir())
        assert "seg_0000.mkv" in segs and "seg_0001.mkv" in segs, segs
        assert "seg_0002.mkv" not in segs


# ── v4.14.0: release/abandon partials ───────────────────────────────────────

class TestReleasePartials:
    def _populate(self, root: Path) -> None:
        for i in range(2):
            d = root / f"key{i}"
            d.mkdir(parents=True)
            (d / "manifest.json").write_text('{"v": 1}')
            (d / "seg_0000.mkv").write_bytes(b"\0" * (1024 * (i + 1)))
        (root / "stray.log").write_text("x")  # root-level stray counts too

    def test_stats_counts_sets_and_bytes(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        root = tmp_path / "resume"
        root.mkdir()
        assert _m._resume_cache_stats() == (0, 0)
        self._populate(root)
        count, total = _m._resume_cache_stats()
        assert count == 3  # two key dirs + the stray file
        # 1KB + 2KB segments + manifests + stray
        assert total >= 3 * 1024

    def test_release_all_empties_cache_and_reports(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        root = tmp_path / "resume"
        root.mkdir()
        self._populate(root)
        removed, freed = _m._resume_release_all()
        assert removed == 3
        assert freed >= 3 * 1024
        assert root.exists() and not any(root.iterdir())

    def test_release_only_touches_resume_root(self, tmp_path, monkeypatch):
        """Safety: sibling directories survive the purge."""
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        root = tmp_path / "resume"
        root.mkdir()
        self._populate(root)
        sibling = tmp_path / "important_outputs"
        sibling.mkdir()
        (sibling / "movie_archived.mkv").write_bytes(b"\0" * 2048)
        _m._resume_release_all()
        assert (sibling / "movie_archived.mkv").exists()

    def test_cli_release_flag_parses(self):
        args = _m.build_parser().parse_args(["--release"])
        assert args.release is True
        args = _m.build_parser().parse_args([])
        assert args.release is False

    def test_run_release_reports(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        root = tmp_path / "resume"
        root.mkdir()
        self._populate(root)
        rc = _m.run_release()
        out = capsys.readouterr().out
        assert rc == 0
        assert "abandoned 3" in out
        assert not any(root.iterdir())

    def test_run_release_empty_cache(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        (tmp_path / "resume").mkdir()
        rc = _m.run_release()
        out = capsys.readouterr().out
        assert rc == 0
        assert "no partial transcodes" in out

    def test_main_dispatches_release(self, tmp_path, monkeypatch, capsys):
        """main(['--release']) runs the purge and exits without a GUI."""
        monkeypatch.setattr(_m, "_RESUME_DIR", tmp_path / "resume")
        root = tmp_path / "resume"
        root.mkdir()
        self._populate(root)
        rc = _m.main(["--release"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "abandoned" in out
        assert not any(root.iterdir())
