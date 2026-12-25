"""v4.12.0: partial-output poison chain — regression tests.

The "large files fail on CPU-only runs and never recover" chain:

  1. A big file's encode is interrupted — per-file timeout (24h default
     is reachable on CPU for long movies), OOM kill, power loss, or an
     externally truncated file.
  2. The partial output keeps complete stream headers: ffprobe reports
     the right codecs, and an MKV cut mid-write even reports its FULL
     claimed duration in the header.
  3. skip-existing therefore treats the partial as a finished archive —
     every later run SKIPs it, so no pipeline fix ever re-encodes it.

Fixes locked in here:
  - the ffmpeg and av1an TIMEOUT paths unlink the partial output (the
    v4.7.1 cleanup covered rc!=0 and STOP but missed timeout);
  - skip-existing verifies the output is COMPLETE (duration ratio plus a
    tail-packet probe — the only reliable truncation signal for
    Matroska, whose header duration lies);
  - the loudnorm analysis timeout scales with content duration (a flat
    120s cap degraded every source longer than ~1h40m to the static
    knob gain — loudnorm runs at ~40-90x realtime because it resamples
    to 192 kHz internally);
  - the SVT-AV1 preset mapping uses ceil to hit its four documented
    anchor points (round() snapped Medium(6) to preset 3 instead of 4,
    ~30% slower CPU encodes → more timeout exposure);
  - ffmpeg error snippets strip \\r progress-stat lines so the real
    error is shown for long encodes.
"""
from __future__ import annotations

import shutil
import subprocess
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


# ── SVT-AV1 preset mapping (ceil, not round) ────────────────────────────────

class TestSvtPresetMapping:
    def test_anchor_points(self):
        """8→0, 6→4, 4→7, 2→10 — the four documented anchors.

        round() snapped 6→3 (banker's rounding of 3.25): one preset
        slower than documented on the default CPU path.
        """
        for preset, expected in [(8, 0), (6, 4), (4, 7), (2, 10)]:
            args = _m._svtav1_ffmpeg_args(26, preset)
            assert args[args.index("-preset") + 1] == str(expected), (
                f"preset {preset} should map to svt preset {expected}, "
                f"got {args}"
            )

    def test_range_clamped(self):
        args = _m._svtav1_ffmpeg_args(26, 8)
        svt = int(args[args.index("-preset") + 1])
        assert 0 <= svt <= 13


# ── ffmpeg error tail strips progress-stat spam ─────────────────────────────

class TestFfmpegErrorTail:
    def test_drops_progress_lines(self):
        stderr = (
            "frame= 1000 fps= 10 q=30.0 size=    2048kB time=00:10:00.00\r"
            "frame= 1001 fps= 10 q=30.0 size=    2049kB time=00:10:00.04\r"
            "Error opening output file /out/x.mkv: No space left on device\r"
        )
        tail = _m._ffmpeg_error_tail(stderr)
        assert "No space left on device" in tail
        assert "frame=" not in tail

    def test_empty_stderr_safe(self):
        assert _m._ffmpeg_error_tail(None) == ""
        assert _m._ffmpeg_error_tail("") == ""


# ── timeout paths unlink the partial output ─────────────────────────────────

def _ffmpeg_worker(mock_env, tmp_path):
    worker = EncoderWorker(
        in_dir=tmp_path, out_dir=tmp_path,
        video_codec=VIDEO_CODECS[0], audio_profile=AUDIO_PROFILES[0],
        container=_m.CONTAINER_PROFILES[0], crf=26,
        preset_label="Medium (6)", delete_source=False, env=mock_env,
        extensions={".mkv"}, resolution=RESOLUTION_PRESETS[0],
        use_ffmpeg_fallback=True,
    )
    worker.encode_timeout = 86400
    return worker


class TestTimeoutCleanup:
    def test_ffmpeg_timeout_unlinks_partial(self, mock_env, tmp_path, monkeypatch):
        """ffmpeg timeout must remove the partial output — a truncated file
        still probes as the right codec and would be skip-existing'd
        forever (v4.7.1 covered rc!=0 and STOP, not timeout)."""
        worker = _ffmpeg_worker(mock_env, tmp_path)
        logs: list[str] = []
        worker.log_msg = capture_signal(logs)

        src = tmp_path / "big.mkv"
        src.write_bytes(b"\0" * 2048)
        out_f = tmp_path / "big_archived.mkv"
        out_f.write_bytes(b"\0" * 4096)  # the partial that must be removed

        def fake_stop_check(cmd, env=None, timeout=None, log_prefix="  "):
            return ("timeout", -9, "", "")

        monkeypatch.setattr(worker, "_run_with_stop_check", fake_stop_check)
        ok = worker._ffmpeg_fallback_encode(src, src, out_f)
        assert ok is False
        assert not out_f.exists(), "timeout left a partial output behind"
        assert any("timeout" in m for m in logs)

    def test_av1an_timeout_unlinks_partial(self, mock_env, tmp_path, monkeypatch):
        """Same contract on the av1an path."""
        worker = EncoderWorker(
            in_dir=tmp_path, out_dir=tmp_path,
            video_codec=VIDEO_CODECS[0], audio_profile=AUDIO_PROFILES[0],
            container=_m.CONTAINER_PROFILES[0], crf=26,
            preset_label="Medium (6)", delete_source=False, env=mock_env,
            extensions={".mkv"}, resolution=RESOLUTION_PRESETS[0],
            use_ffmpeg_fallback=False,
        )
        worker.encode_timeout = 86400
        worker.inline_scale = False
        worker._current_scale_filter = ""
        worker._gpu_encoder = None
        worker._gpu_api = None
        logs: list[str] = []
        worker.log_msg = capture_signal(logs)

        src = tmp_path / "big.mkv"
        src.write_bytes(b"\0" * 2048)
        out_f = tmp_path / "big_archived.mkv"
        out_f.write_bytes(b"\0" * 4096)

        def fake_stop_check(cmd, env=None, timeout=None, log_prefix="  "):
            return ("timeout", -9, "", "")

        monkeypatch.setattr(worker, "_run_with_stop_check", fake_stop_check)
        monkeypatch.setattr(worker, "_analyze_audio_loudness",
                            lambda fp: None)
        monkeypatch.setattr(_m, "_av1an_env", lambda: {})
        ok = worker._encode_one(src, src, out_f, 1)
        assert ok is False
        assert not out_f.exists(), "av1an timeout left a partial output behind"
        assert worker.fail_count == 1
        assert any("timeout" in m for m in logs)


# ── skip-existing completeness gate (real files) ────────────────────────────

@pytest.mark.skipif(not _has_ffmpeg(), reason="needs ffmpeg + ffprobe")
class TestSkipExistingCompleteness:
    def _make_output(self, tmp_path, name, duration=30):
        """Real AV1+Opus MKV written exactly the way the app writes it."""
        out = tmp_path / name
        subprocess.run(
            [
                shutil.which("ffmpeg"),
                "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=24:duration={duration}",
                "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
                "-c:v", "libsvtav1", "-preset", "8", "-crf", "40",
                "-c:a", "libopus", "-b:a", "64k", "-y", str(out),
            ],
            capture_output=True, text=True, timeout=120,
        )
        assert out.exists(), "ffmpeg failed to build test output"
        return out

    def test_complete_output_skips(self, mock_env, tmp_path):
        worker = EncoderWorker.__new__(EncoderWorker)
        worker.video_codec = VIDEO_CODECS[0]
        worker.audio_profile = AUDIO_PROFILES[0]
        worker.resolution = RESOLUTION_PRESETS[0]  # Original — no scaling
        worker.env = mock_env
        mock_env.ffprobe_path = shutil.which("ffprobe")
        logs: list[str] = []
        worker._vlog = lambda msg: logs.append(msg)

        src = tmp_path / "src.mkv"
        src.write_bytes(b"\0" * 1024)
        out = self._make_output(tmp_path, "movie_archived.mkv")
        assert worker._output_already_encoded(src, out) is True

    def test_truncated_output_reencodes(self, mock_env, tmp_path):
        """A partial file probes as the right codec AND (for MKV) claims the
        full duration in its header — skip-existing must still reject it."""
        worker = EncoderWorker.__new__(EncoderWorker)
        worker.video_codec = VIDEO_CODECS[0]
        worker.audio_profile = AUDIO_PROFILES[0]
        worker.resolution = RESOLUTION_PRESETS[0]
        worker.env = mock_env
        mock_env.ffprobe_path = shutil.which("ffprobe")
        logs: list[str] = []
        worker._vlog = lambda msg: logs.append(msg)

        src = tmp_path / "src.mkv"
        src.write_bytes(b"\0" * 1024)
        out = self._make_output(tmp_path, "movie_archived.mkv")
        size = out.stat().st_size
        # Truncate to 30% — the classic interrupted-encode leftover.
        data = out.read_bytes()[: int(size * 0.3)]
        out.write_bytes(data)

        assert worker._output_already_encoded(src, out) is False
        assert any("truncated" in m for m in logs)

    def test_truncated_faststart_mp4_reencodes(self, mock_env, tmp_path):
        """faststart MP4 keeps its intact moov when truncated: full claimed
        duration, no demuxer warning — only the tail-probe catches it."""
        ff = shutil.which("ffmpeg")
        out = tmp_path / "movie_archived.mp4"
        subprocess.run(
            [
                ff, "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=30",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "35",
                "-an", "-movflags", "+faststart", "-y", str(out),
            ],
            capture_output=True, text=True, timeout=120,
        )
        size = out.stat().st_size
        out.write_bytes(out.read_bytes()[: int(size * 0.3)])

        assert _m._output_is_complete(
            out, shutil.which("ffprobe"), src_duration=30.0
        ) is False

    def test_mid_write_mkv_reencodes(self, mock_env, tmp_path):
        """Simulate an encode killed mid-write: take a complete file's header
        (which claims the full duration) but only the first bytes of data —
        achieved by truncating a fully-written MKV (header duration is
        final, so this matches the killed-muxer state)."""
        out = self._make_output(tmp_path, "killed_archived.mkv", duration=30)
        size = out.stat().st_size
        out.write_bytes(out.read_bytes()[: int(size * 0.25)])
        assert _m._output_is_complete(
            out, shutil.which("ffprobe"), src_duration=30.0
        ) is False


# ── libopus rejects 5.1(side) — DTS/EAC3/AC3 movie sources ──────────────────

@pytest.mark.skipif(not _has_ffmpeg(), reason="needs ffmpeg + ffprobe")
class TestOpusSideLayoutGuard:
    def _dts_source(self, tmp_path):
        """H.264 + DTS 5.1 — decodes to channel_layout 5.1(side), which
        libopus rejects with EINVAL ("Invalid channel layout 5.1(side) for
        specified mapping family -1"), failing the whole file (rc=234)."""
        src = tmp_path / "movie.dts51.mkv"
        subprocess.run(
            [
                shutil.which("ffmpeg"),
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=8",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=8",
                "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "500k",
                "-c:a", "dts", "-b:a", "1536k", "-ac", "6", "-strict", "-2",
                "-y", str(src),
            ],
            capture_output=True, text=True, timeout=120,
        )
        assert src.exists(), "ffmpeg failed to build DTS test source"
        return src

    def _encode_with(self, tmp_path, src, audio_profile):
        in_dir = src.parent
        out_dir = tmp_path / "out"
        out_dir.mkdir(exist_ok=True)
        env = _m.EnvProbe()
        env.distro = _m.detect_distro()
        env.ffmpeg_path = shutil.which("ffmpeg")
        env.ffprobe_path = shutil.which("ffprobe")
        env.av1an_flags = {"concat_method": "ffmpeg"}
        env.ffmpeg_libs = {"libsvtav1": True, "libvpx": True, "libx265": True,
                           "libopus": True, "libvorbis": True, "flac": True}
        env.cpu = _m.CpuTopology(4, 8, 2, "Test")
        env.errors, env.warnings = [], []
        av1 = next(c for c in VIDEO_CODECS if c.label == "AV1 (SVT-AV1)")
        original = next(r for r in RESOLUTION_PRESETS if r.category == "original")
        worker = EncoderWorker(
            in_dir=in_dir, out_dir=out_dir, video_codec=av1,
            audio_profile=audio_profile,
            container=_m.CONTAINER_PROFILES[0], crf=40,
            preset_label="Faster (2)", delete_source=False, env=env,
            extensions={src.suffix}, resolution=original,
            use_ffmpeg_fallback=True,
        )
        logs: list[str] = []
        worker.log_msg = capture_signal(logs)
        worker.run()
        outputs = list(out_dir.rglob("*_archived.*"))
        return worker, outputs, logs

    def test_dts51_encodes_with_opus(self, tmp_path):
        """The exact reported failure: a movie with DTS 5.1 audio must
        encode to Opus, not die with rc=234 EINVAL."""
        src = self._dts_source(tmp_path)
        opus = next(a for a in AUDIO_PROFILES if a.label == "Opus (96k)")
        worker, outputs, logs = self._encode_with(tmp_path, src, opus)
        assert worker.success_count == 1 and worker.fail_count == 0, (
            "\n".join(logs)
        )
        probe = subprocess.run(
            [shutil.which("ffprobe"), "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name,channel_layout,sample_rate",
             "-of", "csv=p=0", str(outputs[0])],
            capture_output=True, text=True, timeout=30,
        )
        assert "opus" in probe.stdout
        assert "5.1" in probe.stdout

    def test_dts51_encodes_with_vorbis(self, tmp_path):
        """libvorbis accepts 5.1(side) natively — no guard needed, must
        keep working."""
        src = self._dts_source(tmp_path)
        vorbis = next(a for a in AUDIO_PROFILES if "Vorbis (128k)" in a.label)
        worker, outputs, logs = self._encode_with(tmp_path, src, vorbis)
        assert worker.success_count == 1 and worker.fail_count == 0, (
            "\n".join(logs)
        )


class TestOpusFilterChainConstruction:
    """Command-shape tests — no ffmpeg needed."""

    def _worker(self, mock_env):
        worker = EncoderWorker.__new__(EncoderWorker)
        worker.env = mock_env
        worker.verbose = False
        worker.audio_level_db = 0.0
        worker.crf = 26
        worker.preset_val = 6
        worker.video_codec = VIDEO_CODECS[0]
        worker.container = _m.CONTAINER_PROFILES[0]
        worker.resolution = RESOLUTION_PRESETS[0]
        worker._gpu_encoder = None
        worker._gpu_api = None
        worker.ffmpeg_threads = None
        worker.encode_timeout = 86400
        worker._stop = False
        logs: list[str] = []
        worker.log_msg = capture_signal(logs)
        worker._vlog = lambda msg: logs.append(msg)
        return worker

    def _encode_capturing_cmd(self, worker, monkeypatch, tmp_path):
        src = tmp_path / "m.mkv"
        src.write_bytes(b"\0" * 1024)
        out_f = tmp_path / "m_archived.mkv"
        seen = {}

        def fake_stop_check(cmd, env=None, timeout=None, log_prefix="  "):
            seen["cmd"] = cmd
            return ("ok", 0, "", "")

        monkeypatch.setattr(worker, "_run_with_stop_check", fake_stop_check)
        worker._ffmpeg_fallback_encode(src, src, out_f)
        return seen["cmd"]

    def test_opus_profile_gets_layout_filter(self, mock_env, tmp_path, monkeypatch):
        """The ffmpeg command for a libopus profile must carry the aformat
        layout normalizer."""
        mock_env.ffmpeg_path = "/usr/bin/ffmpeg"
        worker = self._worker(mock_env)
        worker.audio_profile = next(
            a for a in AUDIO_PROFILES if a.ffmpeg_encoder_name == "libopus")
        cmd = self._encode_capturing_cmd(worker, monkeypatch, tmp_path)
        assert "-af" in cmd
        af = cmd[cmd.index("-af") + 1]
        assert "aformat=channel_layouts=" in af
        assert "5.1" in af

    def test_vorbis_profile_gets_no_layout_filter(self, mock_env, tmp_path, monkeypatch):
        """libvorbis accepts side layouts — no filter must be injected."""
        mock_env.ffmpeg_path = "/usr/bin/ffmpeg"
        worker = self._worker(mock_env)
        worker.audio_profile = next(
            a for a in AUDIO_PROFILES if a.ffmpeg_encoder_name == "libvorbis")
        cmd = self._encode_capturing_cmd(worker, monkeypatch, tmp_path)
        assert "-af" not in cmd

    def test_volume_filter_composes_single_af(self, mock_env, tmp_path, monkeypatch):
        """Loudness gain + layout guard land in ONE comma-joined -af value
        (two -af args would make ffmpeg error on the duplicate option)."""
        mock_env.ffmpeg_path = "/usr/bin/ffmpeg"
        worker = self._worker(mock_env)
        worker.audio_profile = next(
            a for a in AUDIO_PROFILES if a.ffmpeg_encoder_name == "libopus")
        worker.audio_level_db = -14.0
        monkeypatch.setattr(worker, "_analyze_audio_loudness",
                            lambda fp: -2.0)
        cmd = self._encode_capturing_cmd(worker, monkeypatch, tmp_path)
        af_positions = [i for i, tok in enumerate(cmd) if tok == "-af"]
        assert len(af_positions) == 1, f"expected a single -af, got {cmd}"
        af = cmd[af_positions[0] + 1]
        assert "aformat=channel_layouts=" in af
        assert "volume=-2.0dB" in af


# ── loudnorm analysis timeout scales with duration ──────────────────────────

class TestLoudnormTimeoutScaling:
    def _worker(self, mock_env):
        worker = EncoderWorker.__new__(EncoderWorker)
        worker._stop = False
        worker.env = mock_env
        worker.audio_level_db = -14.0
        worker.verbose = False
        worker.log_msg = capture_signal([])
        return worker

    def _capture_run(self, monkeypatch, src_dur):
        """Patch ffprobe_duration + subprocess.run; return the timeout the
        analysis actually used."""
        seen = {}

        monkeypatch.setattr(
            _m, "ffprobe_duration", lambda path, bin_: src_dur,
        )

        loudnorm_json = (
            '[Parsed_loudnorm] {\n{"input_i": "-20.0", "input_tp": "-2.0",'
            ' "target_tp": "-1.5"}\n}\n'
        )

        def fake_run(cmd, **kwargs):
            seen["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr=loudnorm_json,
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        return seen

    def test_two_hour_file_gets_scaled_budget(self, mock_env, tmp_path,
                                              monkeypatch):
        """A 2h source needs ~140s of loudnorm even on a fast CPU (measured
        ~51x realtime) — the flat 120s cap always timed out exactly the
        movie cohort. The budget must scale: ≥300s for 7200s of content."""
        mock_env.ffmpeg_path = "/usr/bin/ffmpeg"
        mock_env.ffprobe_path = "/usr/bin/ffprobe"
        worker = self._worker(mock_env)
        seen = self._capture_run(monkeypatch, src_dur=7200.0)

        gain = worker._analyze_audio_loudness(tmp_path / "movie.mkv")
        assert gain is not None
        assert seen["timeout"] >= 300, (
            f"2h source must get a scaled analysis budget, got {seen['timeout']}s"
        )

    def test_short_file_keeps_default(self, mock_env, tmp_path, monkeypatch):
        mock_env.ffmpeg_path = "/usr/bin/ffmpeg"
        mock_env.ffprobe_path = "/usr/bin/ffprobe"
        worker = self._worker(mock_env)
        seen = self._capture_run(monkeypatch, src_dur=30.0)

        worker._analyze_audio_loudness(tmp_path / "clip.mkv")
        assert seen["timeout"] == 120

    def test_budget_bounded(self, mock_env, tmp_path, monkeypatch):
        """A 10-day source (pathological) must not produce an unbounded
        wait — the cap holds at 1800s."""
        mock_env.ffmpeg_path = "/usr/bin/ffmpeg"
        mock_env.ffprobe_path = "/usr/bin/ffprobe"
        worker = self._worker(mock_env)
        seen = self._capture_run(monkeypatch, src_dur=864000.0)

        worker._analyze_audio_loudness(tmp_path / "huge.mkv")
        assert seen["timeout"] <= 1800
