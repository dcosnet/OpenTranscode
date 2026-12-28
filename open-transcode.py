#!/usr/bin/env python3
"""OpenTranscode — open-source batch video transcoder (single file).

The whole application lives in this one module: title scrubbing, codec
and container profiles (AV1 / VP9 / x265 / Theora with its inverted
quality-scale wrapper), the QThread encoder worker (CPU / NVENC /
hybrid), the distro-aware environment probe, the from-git rebuild
builder, and the PySide6 media-console UI. Sections are laid out in
dependency order with external imports hoisted to the header.

Runs with nothing but Python + PySide6 on the box — no installation,
no package directory. The inlined build_parser / main / launch_gui
provide library/CLI access; executed directly, the script opens the
GUI and ignores arguments.

Author: Jeremy Anderson — https://dcos.net — info@dcos.net
License: AGPL-3.0
"""

__version__ = "4.14.4"
__author__ = "Jeremy Anderson"
__website__ = "https://dcos.net"
__email__ = "info@dcos.net"
__license__ = "AGPL-3.0"

import argparse
from collections.abc import Callable
import copy
import ctypes
import dataclasses
from dataclasses import dataclass, field
import hashlib
import io
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import site
import subprocess
import sys
import tempfile
import threading
import time

from PySide6.QtCore import (
    QThread, Signal, Qt, QTimer, Slot, QPointF, QRectF,
)
from PySide6.QtGui import (
    QFont, QColor, QPainter, QPen, QBrush, QPalette,
    QRadialGradient, QFontMetrics,
)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QComboBox, QCheckBox,
    QTextEdit, QFileDialog, QGroupBox, QStatusBar, QMessageBox,
    QStyleFactory,
)


# ════════════════════════════════════════════════════════════════════════════
# ═══ title_clean ═══
# ════════════════════════════════════════════════════════════════════════════
"""Title-artifact scrubbing for output filenames.

A release title describes the SOURCE encode (`Movie.x264.1080p.WEBRip.
x265-GRP.mkv`). After this tool re-encodes it, every codec and container
token in that title is wrong: the file is now whatever VIDEO/AUDIO/
CONTAINER say (typically AV1/Opus/MKV — Theora/OGV and the other
profiles equally). Carrying the stale tags forward misdescribes every
output in the archive.

``clean_title`` strips three artifact classes from a source stem:

  1. Codec/container tokens — video (x264 … theora), audio (aac …
     vorbis) and container (avi, webm, …), matched case-insensitively
     on token boundaries only, so `MP4Box`, `Aviator` or `H264file`
     survive untouched.
  2. This app's own output suffixes — ``_archived`` and ``_<w>x<h>``
     resolution markers, so re-encodes never stack suffixes.
  3. Separator residue — runs left behind where a token was removed
     collapse to their first separator, emptied bracket pairs go away,
     and leading/trailing separators are trimmed.

Pure function, no I/O, no internal dependencies — the scrub runs as one
compiled regex per artifact class (the token alternation is built from
the table, longest-first, so `svt-av1` matches before its `av1`
substring). Falls back to the unmodified stem when scrubbing would
empty it, so a file literally named `x264.mkv` still gets a valid
output name.
"""



# Token table — single source of truth for what a title may not claim.
TITLE_ARTIFACT_TOKENS: frozenset[str] = frozenset({
    # Video codecs (legacy and current — the title must never claim one)
    "x264", "h264", "h.264", "avc",
    "x265", "h265", "h.265", "hevc",
    "xvid", "divx", "theora", "dirac",
    "vp8", "vp9", "mpeg2", "mpeg4",
    "av1", "svt-av1", "svtav1",
    "vc1", "vc-1",
    # Audio codecs (output audio is the AUDIO profile's choice)
    "aac", "he-aac", "ac3", "eac3", "dts", "dtshd", "truehd",
    "atmos", "mp3", "flac", "opus", "vorbis",
    # Containers (output container is the CONTAINER profile's choice)
    "avi", "webm", "wmv", "mp4", "m4v", "mkv", "mov", "mpg", "mpeg",
    "ts", "vob", "ogv", "ogg", "flv", "m2ts",
})

_SEPARATOR_RUN = r"[._\- \[\]]+"

# A token matches only as a standalone word: the character before it
# must not be alphanumeric (releases bracket or dot their tags), and the
# character after it must not be either. Alternation is longest-first,
# so overlapping tokens (`svt-av1` ⊃ `av1`, `he-aac` ⊃ `aac`) resolve
# to the full tag.
_TOKEN_RE: re.Pattern[str] = re.compile(
    r"(?i)(?<![a-z0-9])("
    + "|".join(sorted(map(re.escape, TITLE_ARTIFACT_TOKENS), key=len, reverse=True))
    + r")(?![a-z0-9])"
)

# This app's own suffix artifacts at end-of-stem: `_<w>x<h>_archived`,
# `_archived`, or a bare `_<w>x<h>` marker.
_SUFFIX_RE: re.Pattern[str] = re.compile(r"_\d+x\d+_archived$|_archived$|_\d+x\d+$")

# Residue after token removal.
_COLLAPSE_RE: re.Pattern[str] = re.compile(r"([._\- \[\]])" + _SEPARATOR_RUN)
_EMPTY_BRACKETS_RE: re.Pattern[str] = re.compile(r"\[\s*\]")
_EDGE_RE: re.Pattern[str] = re.compile(r"^[._\- \[\]]+|[._\- \[\]]+$")


def clean_title(stem: str) -> str:
    """Return *stem* with codec/container/app-artifact tokens removed."""
    scrubbed = _SUFFIX_RE.sub("", stem)
    scrubbed = _TOKEN_RE.sub("", scrubbed)
    scrubbed = _EMPTY_BRACKETS_RE.sub("", scrubbed)
    scrubbed = _COLLAPSE_RE.sub(r"\1", scrubbed)
    scrubbed = _EDGE_RE.sub("", scrubbed).strip()
    return scrubbed or stem

# ════════════════════════════════════════════════════════════════════════════
# ═══ codec_profiles ═══
# ════════════════════════════════════════════════════════════════════════════
"""Codec / audio / container profile tables and helpers.

Data-driven configuration that replaces the v1 if/else codec chains.
Pure data + pure functions — no PySide6, no I/O, no internal package
dependencies. Safe to import from any context (incl. unit tests and
the CLI --version path).
"""


# ──────────────────────────────────────────────
#  CONFIG-DRIVEN PROFILES (replaces all if/else chains)
# ──────────────────────────────────────────────

@dataclass
class VideoCodecProfile:
    label: str                   # Display name in combo box
    av1an_encoder: str           # Encoder name passed to --encoder
    ffmpeg_encoder: str          # Encoder name for pure-ffmpeg fallback (e.g. "libsvtav1")
    container: str               # Default container extension (mkv or webm)
    crf_range: tuple[int, int]   # (min, max) valid CRF values
    default_crf: int
    # (crf, preset) -> av1an --video-params string. Passed to SvtAv1EncApp /
    # vpxenc / x265 as a CLI invocation, so ONLY CLI-accepted flags may
    # appear here. Thread capping lives in ffmpeg_vargs_fn (where
    # libsvtav1 is invoked as a library and accepts -threads) and in
    # EncoderWorker's --workers count (av1an's chunk-parallel knob).
    params_fn: Callable[[int, int], str]
    ffmpeg_vargs_fn: Callable[[int, int], list[str]]  # (crf, preset) -> ffmpeg -c:v args
    presets: list[str]           # Human-readable preset labels
    preset_map: dict[str, int]   # label -> internal preset value
    # v4.3.0: the codec_name ffprobe returns for files encoded with this
    # profile. Used by _output_already_encoded() to detect skip-existing.
    # av1 → "av1", vp9 → "vp9", hevc → "hevc". Verified against ffprobe
    # output for each encoder; this is the codec_name field in the video
    # stream's JSON, NOT the encoder_name (which would be "libsvtav1" etc).
    ffprobe_codec_name: str = ""
    # v4.6.0: hardware (NVENC) counterpart for this codec family. Empty
    # string = no hardware encoder exists for this family (VP9 has no
    # NVENC encoder). The GPU path is ffmpeg-only (av1an cannot drive
    # NVENC); EncoderWorker.resolve_gpu_encoder() only selects it when a
    # functional probe proved the encoder works on this system. The
    # ffprobe codec_name is IDENTICAL to the CPU encoder's (hevc_nvenc
    # also produces "hevc"), so skip-existing detection works across
    # GPU/CPU re-encodes of the same family.
    gpu_encoder: str = ""
    # (crf, preset) -> ffmpeg args for the NVENC encoder. Mirrors
    # ffmpeg_vargs_fn. None when gpu_encoder is empty.
    gpu_vargs_fn: Callable[[int, int], list[str]] | None = None
    # v4.8.0: GPU-profile support. *gpu_family* is the codec family key
    # used by GpuProfile.encoders ("av1"/"hevc"/"vp9"); *gpu_encoders_by_api*
    # maps a hardware API (nvenc/vaapi/qsv) to this profile's ffmpeg
    # encoder for that API. resolve_gpu_encoder() picks the entry matching
    # the selected GPU profile.
    gpu_family: str = ""
    gpu_encoders_by_api: dict[str, str] = field(default_factory=dict)
    # v4.9.0: True for codec families av1an cannot drive at all (Theora —
    # no av1an encoder exists). The UI forces the ffmpeg path for these
    # regardless of the av1an toggle, greys the combo entry out when
    # ffmpeg lacks the library, and resolve_gpu_encoder() stays on CPU
    # (empty gpu_family). params_fn must never be called on this path.
    ffmpeg_only: bool = False

@dataclass
class AudioProfile:
    label: str
    params: list[str]            # Tokens passed to --audio-params (joined with space)
    # v3 (OTC-012, SEI CERT STR09-C): the ffmpeg audio encoder name this
    # profile depends on, e.g. "libopus", "libvorbis", "flac", "libiamf".
    # Used by _check_combo_compatibility and _disable_unavailable_codecs
    # to look up the encoder directly in EnvProbe.ffmpeg_libs — replacing
    # the v2 substring match (`"libiamf" in ap.params`) which would
    # falsely match a hypothetical `-libiamf-mode` argument.
    # Empty string means "no ffmpeg encoder dependency" (rare; only used
    # by passthrough profiles that don't transcode audio).
    ffmpeg_encoder_name: str = ""
    # v4.3.0: the codec_name ffprobe returns for files encoded with this
    # profile. Used by _output_already_encoded() to detect skip-existing.
    # opus → "opus", vorbis → "vorbis", flac → "flac", iamf → "iamf".
    ffprobe_codec_name: str = ""

@dataclass
class ContainerProfile:
    label: str
    ext: str                     # e.g. "mkv", "webm"


def _av1_params(crf: int, preset: int) -> str:
    """SVT-AV1 encoder params for av1an's --video-params.

    av1an splits the --video-params value by whitespace (``split_whitespace()``)
    and passes each resulting token as a separate argument to SvtAv1EncApp.
    Therefore the string must contain space-separated ``--flag value`` pairs
    that SvtAv1EncApp can parse natively.

    Colon-separated ``key=value:key=value`` does NOT work because there are
    no whitespace boundaries for av1an to split on — the entire string reaches
    SvtAv1EncApp as one opaque argument, producing:
    ``Maybe missing spacing between tokens``.

    Thread capping is NOT injected here. SvtAv1EncApp (the standalone CLI
    av1an invokes per-chunk) uses `--lp N` (logical processors), not
    `--threads N`. Thread capping is handled via av1an's `--workers` flag
    (chunk-parallel count) and via `-threads` in the ffmpeg fallback path
    (where libsvtav1 is a library and accepts it).
    """
    return f"--preset {preset} --crf {crf} --keyint 240"


def _vp9_params(crf: int, preset: int) -> str:
    """VP9 encoder params for av1an's --video-params.

    av1an splits by whitespace, so we use space-separated --flag=value tokens
    that vpxenc parses natively.
    """
    cpu_used = max(0, 8 - preset)
    return f"--end-usage=q --cq-level={crf} --cpu-used={cpu_used}"


def _x265_params(crf: int, preset: int) -> str:
    """x265 encoder params for av1an's --video-params.

    av1an splits by whitespace, so we use space-separated --flag value tokens
    that x265 parses natively.
    """
    return f"--crf {crf} --preset {preset}"

def _svtav1_ffmpeg_args(crf: int, preset: int) -> list[str]:
    """FFmpeg args for SVT-AV1 (maps av1an preset=0..8 → svtav1 -preset 0..13)."""
    # av1an preset range 0-8 maps to SVT-AV1 preset range 0-13
    # Scale: 8→0, 6→4, 4→7, 2→10. ceil() matches all four anchor points —
    # round() snapped 6→3 (banker's rounding of 3.25), one preset slower
    # than documented and ~30% longer encodes on the CPU path.
    svt_preset = max(0, min(13, math.ceil((8 - preset) * 13 / 8)))
    return ["-c:v", "libsvtav1", "-preset", str(svt_preset), "-crf", str(crf),
            "-pix_fmt", "yuv420p10le", "-g", "240"]

def _vp9_ffmpeg_args(crf: int, preset: int) -> list[str]:
    """FFmpeg args for VP9 (maps av1an cpu-used 0..8 → -cpu-used 0..8)."""
    cpu_used = max(0, min(8, preset))
    return ["-c:v", "libvpx-vp9", "-crf", str(crf), "-b:v", "0",
            "-cpu-used", str(cpu_used), "-pix_fmt", "yuv420p", "-g", "240",
            "-row-mt", "1", "-tiles", "2x2"]

def _x265_ffmpeg_args(crf: int, preset: int) -> list[str]:
    """FFmpeg args for x265 (maps av1an preset 5..10 → x265 -preset)."""
    # av1an x265 preset range 5-10 maps to x265 preset names
    preset_names = {5: "slow", 7: "medium", 9: "fast", 10: "faster"}
    p = preset_names.get(preset, "medium")
    return ["-c:v", "libx265", "-preset", p, "-crf", str(crf),
            "-pix_fmt", "yuv420p10le", "-g", "240"]


# ── v4.6.0: NVENC (hardware) vargs ──
# NVENC quality control: -rc vbr + -cq N + -b:v 0 is the constant-quality
# mode that maps most closely to the CPU encoders' CRF (cq ≈ crf for HEVC
# and AV1 within ~±3). -b:v 0 removes the default bitrate cap so -cq
# actually governs quality. Presets are p1 (fastest) .. p7 (slowest/best)
# on all current NVENC generations; the legacy "slow/medium/fast" aliases
# are deprecated.
#
# Pixel format: 8-bit yuv420p. Pascal-generation cards (GTX 10xx) run
# HEVC Main10 at roughly half throughput, and the archival targets here
# are 8-bit phone/BluRay sources — 8-bit keeps the GPU path at full
# speed. ffmpeg auto-converts 10-bit sources to yuv420p.

def _nvenc_preset(preset: int) -> str:
    """Map the CPU preset tiers (lower value = slower/better) to NVENC
    p-presets. CPU preset values across profiles are 0..10 with 0/5 =
    slowest quality tiers; NVENC is fast enough that even p7 outruns any
    CPU encoder, so the whole range compresses to p3..p7."""
    if preset <= 6:
        return "p7"   # "Slow" tier → best NVENC quality
    if preset <= 8:
        return "p5"   # "Medium" tier
    return "p4"       # "Fast"/"Faster" tiers


def _hevc_nvenc_args(crf: int, preset: int) -> list[str]:
    """FFmpeg args for hevc_nvenc (x265/HEVC family hardware encoder).
    Quality block delegates to encoder_quality_args — one source for the
    NVENC tier mapping (smoke tests and encodes must not drift apart)."""
    return ["-c:v", "hevc_nvenc"] + encoder_quality_args(
        "nvenc", "hevc_nvenc", crf, preset)


def _h264_nvenc_args(crf: int, preset: int) -> list[str]:
    """FFmpeg args for h264_nvenc (hardware H.264 — compatibility target)."""
    return ["-c:v", "h264_nvenc"] + encoder_quality_args(
        "nvenc", "h264_nvenc", crf, preset)


def _av1_nvenc_args(crf: int, preset: int) -> list[str]:
    """FFmpeg args for av1_nvenc (AV1 family hardware encoder, RTX 40+)."""
    return ["-c:v", "av1_nvenc"] + encoder_quality_args(
        "nvenc", "av1_nvenc", crf, preset)


# ── v4.9.0: Theora (OGV) — the inverted quality-scale wrapper ──
#
# libtheora grades quality with -q:v 0..31 where HIGHER is better — the
# exact opposite of the CRF knob shared by every other codec family
# (lower = better). Rather than bolt a parallel quality system onto the
# UI, the worker and the skip-existing flow (all of which speak CRF),
# Theora keeps crf_range=(18, 52) exactly like AV1/VP9, and its encoder
# args are built through a translation wrapper that maps the knob value
# onto the q-scale. Verified empirically against this project's ffmpeg
# (libtheora via `ffmpeg -h encoder=libtheora` + size sweep): bitrate
# rises monotonically with -q:v and saturates from ~31 upward, so the
# map targets 0..31.
#
# Speed: libtheora has no x26x-style preset ladder, only -speed_level
# 0..2 (0 = slowest/best). The PRESET combo maps onto that directly.
# Pixel format: Theora is 4:2:0-only, so yuv420p is forced (10-bit and
# 422/444 sources are converted by ffmpeg automatically).

THEORA_Q_RANGE: tuple[int, int] = (0, 31)


def theora_quality_from_crf(crf: int, crf_lo: int = 18, crf_hi: int = 52) -> int:
    """Translate a shared-CRF-knob position into a libtheora -q:v value.

    Pure linear inversion with input clamping: the knob's best position
    (crf_lo) maps to the q-scale's best (31), the knob's worst (crf_hi)
    to 0. Every 2 knob steps (the knob's snap tick) drops q by ~1.8, so
    the default knob value of 26 lands at q 24 — high-quality archival
    territory, consistent with the other families' 4.8.2 defaults.
    """
    lo, hi = THEORA_Q_RANGE
    crf = max(crf_lo, min(crf_hi, crf))
    t = (crf - crf_lo) / (crf_hi - crf_lo)
    return round(hi - t * (hi - lo))


def _theora_av1an_forbidden(crf: int, preset: int) -> str:
    """params_fn guard — av1an has no Theora encoder.

    The UI forces the ffmpeg path for ``ffmpeg_only`` profiles before the
    chunk-parallel branch can ever run, so reaching this function means a
    regression; raise loudly instead of feeding av1an a ``--encoder ""``
    that fails deep in the chunk pipeline with an opaque CLI error.
    """
    raise RuntimeError(
        "Theora has no av1an encoder — encode via the ffmpeg path "
        "(profile is ffmpeg_only; chunk-parallel must be disabled for it)"
    )


def _theora_ffmpeg_args(crf: int, preset: int) -> list[str]:
    """FFmpeg args for libtheora (v4.9.0 OGV output target)."""
    speed = max(0, min(2, preset))  # -speed_level 0..2, clamp unknown presets
    return [
        "-c:v", "libtheora",
        "-q:v", str(theora_quality_from_crf(crf)),
        "-speed_level", str(speed),
        "-pix_fmt", "yuv420p",
    ]


VIDEO_CODECS: list[VideoCodecProfile] = [
    VideoCodecProfile(
        label="AV1 (SVT-AV1)",
        av1an_encoder="svt_av1",
        ffmpeg_encoder="libsvtav1",
        container="mkv",
        crf_range=(18, 52),
        # v4.8.2: CRF 32 delivers xvid-tier quality on grainy sources
        # (blocky shadows, smeared detail — observed in hybrid GPU+CPU
        # runs). 26 is the archival default; every -6 CRF buys roughly
        # +50% bitrate.
        default_crf=26,
        params_fn=_av1_params,
        ffmpeg_vargs_fn=_svtav1_ffmpeg_args,
        presets=["Slow (8)", "Medium (6)", "Fast (4)", "Faster (2)"],
        preset_map={"Slow (8)": 8, "Medium (6)": 6, "Fast (4)": 4, "Faster (2)": 2},
        ffprobe_codec_name="av1",  # v4.3.0: skip-existing detection
        # v4.6.0: av1_nvenc exists only on RTX 40+ (Ada) cards; on Pascal
        # (GTX 10xx) the functional probe fails and auto falls back to
        # the SVT-AV1 CPU encoder.
        gpu_encoder="av1_nvenc",
        gpu_vargs_fn=_av1_nvenc_args,
        gpu_family="av1",
        gpu_encoders_by_api={"nvenc": "av1_nvenc", "qsv": "av1_qsv",
                             "vaapi": "av1_vaapi"},
    ),
    VideoCodecProfile(
        label="VP9",
        av1an_encoder="vpx",
        ffmpeg_encoder="libvpx-vp9",
        container="webm",
        crf_range=(18, 52),
        # v4.8.2: cq-level is a 0-63 scale for libvpx-vp9; 32 sat mid-scale
        # and matched the same "sloppy" reports as AV1's old 32.
        default_crf=28,
        params_fn=_vp9_params,
        ffmpeg_vargs_fn=_vp9_ffmpeg_args,
        presets=["Slow (0)", "Medium (2)", "Fast (4)", "Faster (6)"],
        preset_map={"Slow (0)": 0, "Medium (2)": 2, "Fast (4)": 4, "Faster (6)": 6},
        ffprobe_codec_name="vp9",  # v4.3.0: skip-existing detection
        # v4.8.0: VP9 has no NVENC encoder; VAAPI (AMD/older Intel) can
        # encode it on some cards.
        gpu_family="vp9",
        gpu_encoders_by_api={"vaapi": "vp9_vaapi"},
    ),
    VideoCodecProfile(
        label="x265 (HEVC)",
        av1an_encoder="x265",
        ffmpeg_encoder="libx265",
        container="mkv",
        crf_range=(18, 40),
        # v4.8.2: 28 is ffmpeg's own default — fine for casual use, soft for
        # an archival target. 24 is the high-quality tier (≈ +60% bitrate).
        default_crf=24,
        params_fn=_x265_params,
        ffmpeg_vargs_fn=_x265_ffmpeg_args,
        presets=["Slow (5)", "Medium (7)", "Fast (9)", "Faster (10)"],
        preset_map={"Slow (5)": 5, "Medium (7)": 7, "Fast (9)": 9, "Faster (10)": 10},
        ffprobe_codec_name="hevc",  # v4.3.0: skip-existing detection
        # v4.6.0: hevc_nvenc works on every NVENC generation since Maxwell
        # GM206 (incl. the GTX 1070) — this is the family that benefits
        # most from GPU mode.
        gpu_encoder="hevc_nvenc",
        gpu_vargs_fn=_hevc_nvenc_args,
        gpu_family="hevc",
        gpu_encoders_by_api={"nvenc": "hevc_nvenc", "qsv": "hevc_qsv",
                             "vaapi": "hevc_vaapi"},
    ),
    # v4.9.0: Theora — the legacy open-source pairing (Ogg Theora +
    # Vorbis), kept alive for compatibility with old players/portals.
    # ffmpeg-only: av1an has no Theora encoder, no GPU exists for it, and
    # its -q:v quality scale is inverted relative to CRF (see the wrapper
    # section above). Native container is OGV; MKV can also hold it
    # (soft warning), MP4/WebM cannot (hard block — see compat rules).
    VideoCodecProfile(
        label="Theora (OGV)",
        av1an_encoder="",
        ffmpeg_encoder="libtheora",
        container="ogv",
        crf_range=(18, 52),
        default_crf=26,  # → -q:v 24 via theora_quality_from_crf
        params_fn=_theora_av1an_forbidden,
        ffmpeg_vargs_fn=_theora_ffmpeg_args,
        presets=["Best (0)", "Medium (1)", "Fast (2)"],
        preset_map={"Best (0)": 0, "Medium (1)": 1, "Fast (2)": 2},
        ffprobe_codec_name="theora",  # skip-existing detection
        gpu_family="",  # no hardware Theora encoder on any API
        ffmpeg_only=True,
    ),
]

AUDIO_PROFILES: list[AudioProfile] = [
    AudioProfile(label="Opus (96k)",  params=["-c:a", "libopus", "-b:a", "96k"],
                 ffmpeg_encoder_name="libopus", ffprobe_codec_name="opus"),
    AudioProfile(label="Opus (128k)", params=["-c:a", "libopus", "-b:a", "128k"],
                 ffmpeg_encoder_name="libopus", ffprobe_codec_name="opus"),
    AudioProfile(label="Opus (64k)",  params=["-c:a", "libopus", "-b:a", "64k"],
                 ffmpeg_encoder_name="libopus", ffprobe_codec_name="opus"),
    AudioProfile(label="Vorbis (128k)", params=["-c:a", "libvorbis", "-b:a", "128k"],
                 ffmpeg_encoder_name="libvorbis", ffprobe_codec_name="vorbis"),
    AudioProfile(label="Vorbis (192k)", params=["-c:a", "libvorbis", "-b:a", "192k"],
                 ffmpeg_encoder_name="libvorbis", ffprobe_codec_name="vorbis"),
    AudioProfile(label="FLAC (lossless)", params=["-c:a", "flac"],
                 ffmpeg_encoder_name="flac", ffprobe_codec_name="flac"),
    # IAMF — AOMedia Immersive Audio Model and Formats (RFC 9454 family).
    # Built on Opus internally; requires ffmpeg compiled with --enable-libiamf.
    # CANNOT be muxed into MKV/WebM — must use the MP4 container (see below).
    # The -strict experimental flag is harmless on ffmpeg builds where libiamf
    # is already stable, and required on builds where it's still flagged
    # experimental, so we always pass it for forward compatibility.
    AudioProfile(
        label="IAMF (128k)",
        params=["-c:a", "libiamf", "-b:a", "128k", "-strict", "experimental"],
        ffmpeg_encoder_name="libiamf",
        ffprobe_codec_name="iamf",
    ),
]

# v4.12.0: libopus rejects every "side" surround layout —
#   [libopus] Invalid channel layout 5.1(side) for specified mapping family -1
#   → "Conversion failed!" → the WHOLE file fails (rc=234).
# DTS, EAC3 and AC3 — the standard audio tracks on multi-GB movie rips —
# all decode to 5.1(side), which is exactly why big files failed while
# small AAC/phone files passed. ffmpeg does not auto-convert the layout
# for libopus, so an explicit aformat allow-list is prepended to the
# audio filter chain: swresample inserts the layout conversion
# (5.1(side)→5.1, 5.0→5.1, 6.1→7.1; 7.1 preserved), and inputs already
# in the list pass through untouched (no resampler, no quality loss).
# libvorbis and flac accept 5.1(side) natively and get no filter.
OPUS_LAYOUT_FILTER = "aformat=channel_layouts=mono|stereo|5.1|7.1"


def _audio_filter_chain(audio_profile: AudioProfile) -> list[str]:
    """Encoder-normalization filters that must lead the -af chain.

    Returns a (possibly empty) list of filter graph segments; the callers
    append the loudness volume filter and join with commas into a single
    -af argument.
    """
    if audio_profile.ffmpeg_encoder_name == "libopus":
        return [OPUS_LAYOUT_FILTER]
    return []

CONTAINER_PROFILES: list[ContainerProfile] = [
    ContainerProfile(label="MKV (Matroska)", ext="mkv"),
    ContainerProfile(label="WebM",           ext="webm"),
    # MP4 is required for IAMF audio (MKV/WebM cannot mux the IAMF codec).
    # Also useful as a more universally compatible output container.
    ContainerProfile(label="MP4",            ext="mp4"),
    # v4.9.0: OGV — the Ogg Theora container. Video must be Theora (the
    # Ogg muxer rejects every other video codec this app offers); audio
    # can be Vorbis, Opus or FLAC (all standard in Ogg), but not IAMF.
    ContainerProfile(label="OGV (Ogg)",      ext="ogv"),
]


# ──────────────────────────────────────────────────────────────────────────────
# FFMPEG_LIB_KEY_MAP — single source of truth (OTC-007, SEI CERT MSC04-C).
#
# Maps the `ffmpeg_encoder` field of a VideoCodecProfile (e.g. "libsvtav1",
# "libvpx-vp9") to the corresponding key in EnvProbe.ffmpeg_libs (which is
# populated by _probe_ffmpeg_libs()).
#
# v2 had this map duplicated in three call sites:
#   - _ffmpeg_fallback_encode (around line 2075)
#   - _probe_and_init status bar (around line 4309)
#   - _handle_vs_incompat fallback check (around line 4532)
# Adding a new codec required updating all three in sync — a classic
# MSC04-C violation. v3 hoists it to one module-level constant.
# ──────────────────────────────────────────────────────────────────────────────
FFMPEG_LIB_KEY_MAP: dict[str, str] = {
    "libsvtav1":  "libsvtav1",
    "libaom-av1": "libaom",
    "libvpx-vp9": "libvpx",
    "libx265":    "libx265",
    # v4.6.0: hardware encoders. These keys are populated by
    # _probe_ffmpeg_libs() alongside the software encoders, and — unlike
    # the compiled-in check — EncoderWorker additionally gates the GPU
    # path on env.gpu.functional (a real encode smoke test), because a
    # ffmpeg build can list an NVENC encoder that the installed driver
    # cannot open (NVENC API version mismatch).
    "hevc_nvenc": "hevc_nvenc",
    "h264_nvenc": "h264_nvenc",
    "av1_nvenc":  "av1_nvenc",
    # v4.8.0: hardware APIs for AMD (VAAPI) and Intel (QSV) profiles.
    "hevc_vaapi": "hevc_vaapi",
    "h264_vaapi": "h264_vaapi",
    "av1_vaapi":  "av1_vaapi",
    "vp9_vaapi":  "vp9_vaapi",
    "hevc_qsv":   "hevc_qsv",
    "h264_qsv":   "h264_qsv",
    "av1_qsv":    "av1_qsv",
    # v4.9.0: Theora (OGV target). Probed alongside the software encoders
    # by _probe_ffmpeg_libs(); a missing libtheora greys out the codec.
    "libtheora":  "libtheora",
}


def ffmpeg_lib_key_for(ffmpeg_encoder: str) -> str:
    """Look up the ffmpeg_libs key for a given ffmpeg encoder name.

    Returns the encoder name itself if no mapping is known — this preserves
    forward compatibility with encoders added after this map was last
    updated (the caller's .get() will then return False, which is the
    safe default for an unknown encoder).
    """
    return FFMPEG_LIB_KEY_MAP.get(ffmpeg_encoder, ffmpeg_encoder)


# ── Resolution presets ──
# Aspect ratios:
#   Standard 16:9  -> w/h = 1.778
#   Wide 21:9      -> w/h = 2.333
#   Ultrawide 32:9 -> w/h = 3.556

@dataclass
class ResolutionProfile:
    label: str              # Display label in dropdown, e.g. "1080p Wide (2560x1080)"
    category: str           # Grouping key: "standard", "wide", "ultrawide", "original"
    width: int | None    # None for "original" (no scaling)
    height: int | None   # None for "original"
    aspect_label: str       # "16:9", "21:9", "32:9", "Source"


RESOLUTION_PRESETS: list[ResolutionProfile] = [
    # ── Original (no scaling) ──
    ResolutionProfile("Original (No Scaling)", "original", None, None, "Source"),

    # ── Standard 16:9 ──
    ResolutionProfile("480p  ( 854x 480)",      "standard",   854,  480, "16:9"),
    ResolutionProfile("720p  (1280x 720)",      "standard",  1280,  720, "16:9"),
    ResolutionProfile("1080p (1920x1080)",      "standard",  1920, 1080, "16:9"),
    ResolutionProfile("2K    (2560x1440)",      "standard",  2560, 1440, "16:9"),
    ResolutionProfile("4K    (3840x2160)",      "standard",  3840, 2160, "16:9"),

    # ── Wide 21:9 ──
    ResolutionProfile("480p  Wide  ( 854x 366)",  "wide",   854,  366, "21:9"),
    ResolutionProfile("720p  Wide  (1280x 549)",  "wide",  1280,  549, "21:9"),
    ResolutionProfile("1080p Wide  (2560x1080)", "wide",  2560, 1080, "21:9"),
    ResolutionProfile("2K    Wide  (3440x1440)", "wide",  3440, 1440, "21:9"),
    ResolutionProfile("4K    Wide  (5120x2160)", "wide",  5120, 2160, "21:9"),

    # ── Ultrawide 32:9 ──
    ResolutionProfile("480p  UW    (1706x 480)",  "ultrawide", 1706,  480, "32:9"),
    ResolutionProfile("1080p UW    (3840x1080)", "ultrawide", 3840, 1080, "32:9"),
    ResolutionProfile("2K    UW    (5120x1440)", "ultrawide", 5120, 1440, "32:9"),
    ResolutionProfile("4K    UW    (7680x2160)", "ultrawide", 7680, 2160, "32:9"),
]


SUBTITLE_OPTIONS = [
    ("None",    None),
    ("English", "eng"),
]


def inline_scale_filter(resolution: ResolutionProfile) -> str:
    """The scale+pad chain every scaled encode path shares.

    scale with force_original_aspect_ratio=decrease fits the source
    INSIDE the target canvas; pad grows the frame to the full canvas
    with black bars. Both halves are required: scale alone emits a
    smaller-than-target frame for any source whose aspect ratio differs
    from the preset's, and _verify_output_resolution enforces the exact
    canvas — one builder for the ffmpeg, GPU and av1an paths so the
    three cannot drift apart again.
    """
    return (
        f"scale={resolution.width}:{resolution.height}:"
        f"force_original_aspect_ratio=decrease:force_divisible_by=2,"
        f"pad={resolution.width}:{resolution.height}:(ow-iw)/2:(oh-ih)/2"
    )


# v4.8.2: added .vob (DVD rips, MPEG-PS), .xvid (AVI/ASP rips) and .ogv
# (Ogg/Theora archives) — legacy sources exactly what this tool exists to
# re-encode; leaving them out of the filter meant they were silently skipped.
DEFAULT_INPUT_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".m4v", ".flv", ".wmv", ".webm", ".mpg", ".mpeg", ".vob", ".xvid", ".ogv"}

# ════════════════════════════════════════════════════════════════════════════
# ═══ cpu_topology ═══
# ════════════════════════════════════════════════════════════════════════════
"""CPU topology detection (physical cores, not hyperthreads).

Reads /sys/devices/system/cpu/* and falls back to ``lscpu``. Pure
stdlib; no internal package dependencies.
"""


# ──────────────────────────────────────────────
#  CPU TOPOLOGY (physical cores, not hyperthreads)
# ──────────────────────────────────────────────

@dataclass
class CpuTopology:
    physical_cores: int
    logical_threads: int
    threads_per_core: int
    model_name: str


def _read_sysfs_cores() -> (tuple[int, int]) | None:
    """
    Read /sys/devices/system/cpu/cpu*/topology/ to count unique
    (physical_package_id, core_id) pairs — i.e. physical cores.
    Returns (physical_cores, logical_threads) or None.
    """
    cpu_base = Path("/sys/devices/system/cpu")
    if not cpu_base.exists():
        return None

    unique_cores: set[tuple[str, str]] = set()
    logical = 0
    for cpu_dir in sorted(cpu_base.glob("cpu[0-9]*")):
        core_id_file = cpu_dir / "topology" / "core_id"
        pkg_id_file = cpu_dir / "topology" / "physical_package_id"
        if core_id_file.exists() and pkg_id_file.exists():
            try:
                pkg = pkg_id_file.read_text().strip()
                core = core_id_file.read_text().strip()
                unique_cores.add((pkg, core))
                logical += 1
            except (OSError, ValueError):
                # OSError: file vanished/permission; ValueError: UnicodeDecodeError
                pass
    if unique_cores and logical:
        return (len(unique_cores), logical)
    return None


def _read_lscpu_cores() -> (tuple[int, int]) | None:
    """Fallback: parse lscpu -p=CORE,SOCKET for unique physical cores."""
    if not shutil.which("lscpu"):
        return None
    try:
        res = subprocess.run(
            ["lscpu", "-p=CORE,SOCKET"],
            capture_output=True, text=True, timeout=5,
        )
        lines = [l.strip() for l in res.stdout.strip().splitlines() if l.strip() and not l.startswith("#")]
        if lines:
            unique = set(lines)
            return (len(unique), len(lines))
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def detect_cpu_topology() -> CpuTopology:
    """
    Detect physical CPU topology. Prefers /sys filesystem, falls back
    to lscpu, then estimates from os.cpu_count().
    """
    logical = os.cpu_count() or 1
    physical = logical

    # Try /sys first (most reliable)
    result = _read_sysfs_cores()
    if result:
        physical, logical = result
    else:
        # Try lscpu
        result = _read_lscpu_cores()
        if result:
            physical, logical = result
        else:
            # Estimate: assume 2 threads/core if cpu_count > 2 and is even
            if logical > 2 and logical % 2 == 0:
                physical = logical // 2

    tpc = logical // physical if physical > 0 else 1

    # Try to get CPU model name
    model = "Unknown CPU"
    model_file = Path("/proc/cpuinfo")
    if model_file.exists():
        for line in model_file.read_text(errors="replace").splitlines():
            if line.startswith("model name"):
                model = line.split(":", 1)[1].strip()
                break
    else:
        # Non-x86 / non-Linux: try lscpu
        if shutil.which("lscpu"):
            try:
                res = subprocess.run(["lscpu"], capture_output=True, text=True, timeout=5)
                for line in res.stdout.splitlines():
                    if "Model name" in line:
                        model = line.split(":", 1)[1].strip()
                        break
            except (OSError, subprocess.SubprocessError):
                pass

    return CpuTopology(
        physical_cores=physical,
        logical_threads=logical,
        threads_per_core=tpc,
        model_name=model,
    )

# ════════════════════════════════════════════════════════════════════════════
# ═══ distro_probe ═══
# ════════════════════════════════════════════════════════════════════════════
"""Linux distro detection and per-distro profile registry.

Replaces the v1 250-line if/elif chain with a tuple-of-dataclasses
table (``DISTRO_REGISTRY``). Adding a new distro is a one-row change.
Pure stdlib; no internal package dependencies.
"""


# ──────────────────────────────────────────────
#  DISTRO DETECTION & PROFILES
# ──────────────────────────────────────────────

@dataclass
class DistroProfile:
    family: str              # Base family: arch, debian, redhat, suse, nixos, unknown
    name: str                # Pretty name: "Arch Linux", "Fedora 40", etc.
    version_id: str          # e.g. "40", "15.6", "24.05"
    pkg_manager: str         # e.g. "pacman", "dnf", "zypper", "apt", "nix"
    install_cmd_template: str  # e.g. "sudo pacman -S {packages}"
    binary_extra_paths: list[str]  # Distro-specific dirs to search for binaries
    av1an_known_encoder_names: list[str]  # Names this distro's av1an build may accept
    ffmpeg_pkg: str          # Package name providing ffmpeg
    av1an_pkg: str           # Package name providing av1an
    notes: str               # Distro-specific quirks worth showing the user
    # Runtime dependency packages (key = generic name, value = distro package name)
    dep_pkgs: dict[str, str] = field(default_factory=dict)
    # Binaries that av1an invokes directly (not via ffmpeg)
    encoder_binaries: dict[str, list[str]] = field(default_factory=dict)
    # VSScript package name — on most distros this is bundled into 'vapoursynth',
    # but Debian/Ubuntu split it into a separate -script-dev package.
    # If set, this takes priority over dep_pkgs["vapoursynth"] for the VS check.
    vsscript_pkg: str = ""


def _read_os_release() -> dict[str, str]:
    """Parse /etc/os-release into a dict. Falls back to empty dict."""
    os_release = Path("/etc/os-release")
    fallback = Path("/usr/lib/os-release")
    target = os_release if os_release.exists() else fallback
    if not target.exists():
        return {}
    data = {}
    for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            key, _, val = line.partition("=")
            data[key.strip()] = val.strip().strip('"')
    return data


# ──────────────────────────────────────────────────────────────────────────────
# DISTRO_REGISTRY — data-driven distro detection (v3, OTC-014).
#
# v1/v2 had a 250-line if/elif chain in detect_distro() with one branch per
# distro family. Each branch constructed a DistroProfile with mostly-identical
# fields — a classic SEI CERT MSC04-C violation (no single source of truth).
#
# v3 collapses the chain into a tuple-of-dicts table. Each entry has:
#   ids:           tuple of distro_id strings that match this family
#   id_likes:      tuple of ID_LIKE substrings that also match this family
#   family:        base family name
#   pkg_manager:   package manager binary name
#   install_cmd:   template with {packages} placeholder
#   extra_paths:   list of distro-specific binary search paths
#   dep_pkgs:      map of generic name -> distro package name
#   notes:         distro-specific quirks string
#   vsscript_pkg:  (optional) separate VSScript package name
#
# Adding a new distro is now a single-table-row change — no code modification.
# The encoder_binaries field is identical across all distros and lives in the
# function body (it's the same dict literal every time).
# ──────────────────────────────────────────────────────────────────────────────

# encoder_binaries is identical for every distro — define once.
_ENCODER_BINARIES: dict[str, list[str]] = {
    "svt_av1": ["SvtAv1EncApp", "svt_av1"],
    "vpx": ["vpxenc"],
    "x265": ["x265"],
}

# Common av1an encoder names known across distros.
_AV1AN_KNOWN_ENCODERS: list[str] = ["svt_av1", "svt", "aom", "rav1e", "vpx", "x265"]


@dataclass(frozen=True)
class _DistroEntry:
    """One row in the DISTRO_REGISTRY table."""
    ids: tuple[str, ...]              # exact distro_id matches
    id_likes: tuple[str, ...]         # ID_LIKE substring matches
    family: str
    pkg_manager: str
    install_cmd: str                  # template with {packages}
    extra_paths: tuple[str, ...]
    dep_pkgs: dict[str, str]
    notes: str
    vsscript_pkg: str = ""


DISTRO_REGISTRY: tuple[_DistroEntry, ...] = (
    _DistroEntry(
        ids=("arch", "manjaro", "endeavouros", "garuda", "cachyos"),
        id_likes=("arch",),
        family="arch",
        pkg_manager="pacman",
        install_cmd="sudo pacman -S {packages}",
        extra_paths=("/usr/bin", "/usr/local/bin", "~/.local/bin", "~/.cargo/bin"),
        dep_pkgs={
            "vapoursynth": "vapoursynth",
            "svt-av1": "svt-av1",
            "x265": "x265",
            "vpx": "libvpx",
            "opus": "libopus",
            "vorbis": "libvorbis",
            "flac": "flac",
        },
        notes=(
            "Arch/Manjaro: av1an is in the AUR (yay -S av1an) or community repo. "
            "SVT-AV1 encoder name is typically 'svt_av1'. "
            "Cargo-installed av1an may live in ~/.cargo/bin."
        ),
    ),
    _DistroEntry(
        ids=("fedora",),
        id_likes=("fedora",),
        family="redhat",
        pkg_manager="dnf",
        install_cmd="sudo dnf install {packages}",
        extra_paths=("/usr/bin", "/usr/local/bin", "~/.cargo/bin"),
        dep_pkgs={
            "vapoursynth": "vapoursynth",
            "svt-av1": "svt-av1",
            "x265": "x265",
            "vpx": "libvpx-tools",
            "opus": "opus",
            "vorbis": "libvorbis",
            "flac": "flac",
        },
        notes=(
            "Fedora: av1an may require COPR enablement first: "
            "sudo dnf copr enable sergiomb/av1an  (or build from source). "
            "SVT-AV1 is in the main repos as 'svt-av1'. "
            "Ensure RPM Fusion is enabled for full codec support."
        ),
    ),
    _DistroEntry(
        ids=("rhel", "centos", "rocky", "almalinux", "ol"),
        id_likes=("rhel", "centos"),
        family="redhat",
        # RHEL-family: dnf if present, fall back to yum
        pkg_manager="",  # resolved at runtime in detect_distro()
        install_cmd="",  # resolved at runtime in detect_distro()
        extra_paths=("/usr/bin", "/usr/local/bin", "~/.cargo/bin"),
        dep_pkgs={
            "vapoursynth": "vapoursynth",
            "svt-av1": "svt-av1",
            "x265": "x265",
            "vpx": "libvpx-tools",
            "opus": "opus",
            "vorbis": "libvorbis",
            "flac": "flac",
        },
        notes=(
            "RHEL/CentOS/Rocky/Alma: av1an is NOT in default repos. "
            "Options: (1) cargo install av1an, (2) build from GitHub source, "
            "(3) use pre-built binary from releases. "
            "Enable EPEL + RPM Fusion for FFmpeg codec support."
        ),
    ),
    _DistroEntry(
        ids=("opensuse-leap", "opensuse-tumbleweed", "sles"),
        id_likes=("suse",),
        family="suse",
        pkg_manager="zypper",
        install_cmd="sudo zypper install {packages}",
        extra_paths=("/usr/bin", "/usr/local/bin", "~/.cargo/bin"),
        dep_pkgs={
            "vapoursynth": "vapoursynth",
            "svt-av1": "svt-av1",
            "x265": "x265",
            "vpx": "libvpx",
            "opus": "libopus",
            "vorbis": "libvorbis",
            "flac": "flac",
        },
        notes=(
            "openSUSE: av1an may be available via OBS (Open Build Service). "
            "Check: https://build.opensuse.org/package/show/multimedia:apps/av1an. "
            "Packman repo provides FFmpeg with full codec support."
        ),
    ),
    _DistroEntry(
        ids=("nixos",),
        id_likes=("nixos",),
        family="nixos",
        pkg_manager="nix",
        install_cmd="nix-shell -p {packages}",
        extra_paths=("/run/current-system/sw/bin", "~/.nix-profile/bin"),
        dep_pkgs={
            "vapoursynth": "vapoursynth",
            "svt-av1": "svt-av1",
            "x265": "x265",
            "vpx": "libvpx",
            "opus": "opus",
            "vorbis": "libvorbis",
            "flac": "flac",
        },
        notes=(
            "NixOS: Use 'nix-shell -p ffmpeg av1an' or add to configuration.nix. "
            "Binaries live under /run/current-system/sw/bin or ~/.nix-profile/bin. "
            "av1an CLI flags may differ from other distros depending on the nixpkgs channel."
        ),
    ),
    _DistroEntry(
        ids=("debian", "ubuntu", "linuxmint", "pop"),
        id_likes=("debian",),
        family="debian",
        pkg_manager="apt",
        install_cmd="sudo apt install {packages}",
        extra_paths=("/usr/bin", "/usr/local/bin", "~/.cargo/bin"),
        dep_pkgs={
            "vapoursynth": "vapoursynth",
            "svt-av1": "svtav1",
            "x265": "x265",
            "vpx": "libvpx-tools",
            "opus": "libopus-dev",
            "vorbis": "libvorbis-dev",
            "flac": "flac",
        },
        notes=(
            "Debian/Ubuntu: av1an is in the repos (apt install av1an). "
            "Debian repo builds may use 'svt' as encoder name instead of 'svt_av1'. "
            "VSScript is in a separate package: libvapoursynth-script-dev. "
            "For newer builds, consider cargo install av1an."
        ),
        vsscript_pkg="libvapoursynth-script-dev",
    ),
)


def _match_distro_entry(distro_id: str, id_like: list[str]) -> _DistroEntry | None:
    """Find the first DISTRO_REGISTRY entry whose ids or id_likes match.

    SEI CERT MSC04-C spirit: the matching logic is one flat loop over a
    table — no nested if/elif chain. Adding a new distro is a one-line
    table change in DISTRO_REGISTRY above; this function never needs
    modification.
    """
    for entry in DISTRO_REGISTRY:
        if distro_id in entry.ids:
            return entry
        if any(like in id_like for like in entry.id_likes):
            return entry
    return None


def detect_distro() -> DistroProfile:
    """
    Detect the running Linux distribution via /etc/os-release.
    Returns a DistroProfile with distro-specific package manager,
    install commands, binary search paths, and known quirks.

    v3 (OTC-014): the per-distro data lives in DISTRO_REGISTRY above.
    This function is now ~30 lines of glue instead of a 250-line
    if/elif chain.
    """
    info = _read_os_release()
    id_like = info.get("ID_LIKE", "").lower().split()
    distro_id = info.get("ID", "").lower()
    pretty = info.get("PRETTY_NAME", info.get("NAME", platform.system()))
    version = info.get("VERSION_ID", "?")

    entry = _match_distro_entry(distro_id, id_like)

    if entry is None:
        # Fallback: unknown distro
        return DistroProfile(
            family="unknown",
            name=pretty,
            version_id=version,
            pkg_manager="unknown",
            install_cmd_template="# Unknown distro — install ffmpeg and av1an manually",
            binary_extra_paths=["/usr/bin", "/usr/local/bin", "~/.cargo/bin", "~/.local/bin"],
            av1an_known_encoder_names=list(_AV1AN_KNOWN_ENCODERS),
            ffmpeg_pkg="ffmpeg",
            av1an_pkg="av1an",
            dep_pkgs={},
            encoder_binaries=dict(_ENCODER_BINARIES),
            notes="Unknown distro detected. Ensure ffmpeg and av1an are in PATH.",
        )

    # Resolve runtime-determined fields (RHEL family: dnf vs yum)
    pkg_manager = entry.pkg_manager
    install_cmd = entry.install_cmd
    if not pkg_manager:
        # RHEL/CentOS family: pick dnf if installed, else yum
        has_dnf = Path("/usr/bin/dnf").exists()
        pkg_manager = "dnf" if has_dnf else "yum"
        install_cmd = (
            "sudo dnf install {packages}" if has_dnf
            else "sudo yum install {packages}"
        )

    return DistroProfile(
        family=entry.family,
        name=pretty,
        version_id=version,
        pkg_manager=pkg_manager,
        install_cmd_template=install_cmd,
        binary_extra_paths=list(entry.extra_paths),
        av1an_known_encoder_names=(
            # Arch family includes the additional 'svt-av1' alias
            ["svt_av1", "svt", "svt-av1", "aom", "rav1e", "vpx", "x265"]
            if entry.family == "arch"
            else list(_AV1AN_KNOWN_ENCODERS)
        ),
        ffmpeg_pkg="ffmpeg",
        av1an_pkg="av1an",
        dep_pkgs=dict(entry.dep_pkgs),
        encoder_binaries=dict(_ENCODER_BINARIES),
        vsscript_pkg=entry.vsscript_pkg,
        notes=entry.notes,
    )

# ════════════════════════════════════════════════════════════════════════════
# ═══ license_registry ═══
# ════════════════════════════════════════════════════════════════════════════
"""License notice registry for third-party components.

Holds the single ``LicenseNotice`` table + helpers that filter the
notices down to the ones active in the running environment. Pure data
+ pure functions; the ``env`` parameter is duck-typed so this module
does not import ``EnvProbe`` (avoids a circular dependency).
"""


# ──────────────────────────────────────────────
#  LICENSE NOTICES — third-party components invoked by this application.
#
#  Each entry is a tuple of (tool name, SPDX identifier, short attribution,
#  full notice). The short form is used for the startup banner and the
#  pre-transcode summary; the full form is shown in the About dialog.
#
#  This application is a thin orchestration layer; it does not incorporate
#  the source code of any of these tools. The license obligations of each
#  tool therefore flow through to the end user independently, and this
#  registry exists to make those obligations visible at runtime.
# ──────────────────────────────────────────────

@dataclass(frozen=True)
class LicenseNotice:
    """Immutable descriptor for a third-party component license.

    SEI CERT MSC04-C spirit: secrets and licensing data are not duplicated
    across the codebase; the one source is this table.
    """
    name: str            # e.g. "FFmpeg"
    spdx: str            # e.g. "LGPL-2.1-or-later"
    home_url: str        # official upstream URL
    short: str           # one-line attribution shown in banners
    full: str            # multi-line notice shown in About dialog


LICENSE_NOTICES: tuple[LicenseNotice, ...] = (
    LicenseNotice(
        name="FFmpeg",
        spdx="LGPL-2.1-or-later (or GPL-2.0-or-later with --enable-gpl)",
        home_url="https://ffmpeg.org",
        short="FFmpeg (LGPL-2.1+, GPL build flags noted at runtime)",
        full=(
            "FFmpeg\n"
            "Copyright (c) FFmpeg developers\n"
            "Licensed under LGPL-2.1-or-later; the build's effective license\n"
            "may upgrade to GPL-2.0-or-later when --enable-gpl or any GPL-only\n"
            "library (libx264, libx265, libfdk-aac) is configured in.\n"
            "Source: https://ffmpeg.org\n"
            "License: https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html"
        ),
    ),
    LicenseNotice(
        name="av1an",
        spdx="GPL-3.0-or-later",
        home_url="https://github.com/master-of-zen/av1an",
        short="av1an (GPL-3.0+)",
        full=(
            "av1an — Av1an is a frame-parallel AV1/VP9/x265 encoder\n"
            "Copyright (c) master-of-zen and contributors\n"
            "Licensed under GPL-3.0-or-later.\n"
            "Source: https://github.com/master-of-zen/av1an\n"
            "License: https://www.gnu.org/licenses/gpl-3.0.html"
        ),
    ),
    LicenseNotice(
        name="VapourSynth",
        spdx="LGPL-2.1-or-later",
        home_url="https://www.vapoursynth.com",
        short="VapourSynth (LGPL-2.1+)",
        full=(
            "VapourSynth — a video processing framework\n"
            "Copyright (c) Fredrik Mellbin and contributors\n"
            "Licensed under LGPL-2.1-or-later.\n"
            "Source: https://github.com/vapoursynth/vapoursynth\n"
            "License: https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html"
        ),
    ),
    LicenseNotice(
        name="SVT-AV1",
        spdx="BSD-3-Clause AND PMK-2-Clause",
        home_url="https://gitlab.com/AOMediaCodec/SVT-AV1",
        short="SVT-AV1 (BSD-3-Clause, AOMedia)",
        full=(
            "SVT-AV1 — Scalable Video Technology for AV1\n"
            "Copyright (c) Alliance for Open Media and contributors\n"
            "Licensed under BSD-3-Clause and the AOMedia Patent License.\n"
            "Source: https://gitlab.com/AOMediaCodec/SVT-AV1\n"
            "License: https://opensource.org/license/bsd-3-clause"
        ),
    ),
    LicenseNotice(
        name="libvpx",
        spdx="BSD-3-Clause",
        home_url="https://github.com/webmproject/libvpx",
        short="libvpx / VP9 (BSD-3-Clause)",
        full=(
            "libvpx — VP8/VP9 codec library\n"
            "Copyright (c) The WebM Project authors\n"
            "Licensed under BSD-3-Clause.\n"
            "Source: https://github.com/webmproject/libvpx\n"
            "License: https://opensource.org/license/bsd-3-clause"
        ),
    ),
    LicenseNotice(
        name="x265",
        spdx="GPL-2.0-or-later (commercial license available)",
        home_url="https://bitbucket.org/multicoreware/x265_git",
        short="x265 / HEVC (GPL-2.0+)",
        full=(
            "x265 — HEVC encoder\n"
            "Copyright (c) MulticoreWare, Inc and contributors\n"
            "Licensed under GPL-2.0-or-later; a commercial license is\n"
            "available from MulticoreWare for non-GPL distribution.\n"
            "Source: https://bitbucket.org/multicoreware/x265_git\n"
            "License: https://www.gnu.org/licenses/old-licenses/gpl-2.0.html"
        ),
    ),
    LicenseNotice(
        name="libopus",
        spdx="BSD-3-Clause",
        home_url="https://opus-codec.org",
        short="libopus / Opus (BSD-3-Clause)",
        full=(
            "libopus — Opus audio codec (IETF RFC 6716)\n"
            "Copyright (c) Xiph.Org Foundation, Skype Limited, Mozilla,\n"
            "and contributors\n"
            "Licensed under BSD-3-Clause.\n"
            "Source: https://github.com/xiph/opus\n"
            "License: https://opensource.org/license/bsd-3-clause"
        ),
    ),
    LicenseNotice(
        name="libvorbis",
        spdx="BSD-3-Clause",
        home_url="https://xiph.org/vorbis",
        short="libvorbis / Vorbis (BSD-3-Clause)",
        full=(
            "libvorbis — Vorbis audio codec\n"
            "Copyright (c) Xiph.Org Foundation and contributors\n"
            "Licensed under BSD-3-Clause.\n"
            "Source: https://github.com/xiph/vorbis\n"
            "License: https://opensource.org/license/bsd-3-clause"
        ),
    ),
    LicenseNotice(
        name="libFLAC",
        spdx="BSD-3-Clause",
        home_url="https://xiph.org/flac",
        short="libFLAC / FLAC (BSD-3-Clause)",
        full=(
            "libFLAC — Free Lossless Audio Codec\n"
            "Copyright (c) Xiph.Org Foundation and contributors\n"
            "Licensed under BSD-3-Clause.\n"
            "Source: https://github.com/xiph/flac\n"
            "License: https://opensource.org/license/bsd-3-clause"
        ),
    ),
    LicenseNotice(
        name="libiamf",
        spdx="BSD-2-Clause",
        home_url="https://github.com/AOMediaCodec/libiamf",
        short="libiamf / IAMF (BSD-2-Clause, AOMedia)",
        full=(
            "libiamf — AOMedia Immersive Audio Model and Formats\n"
            "Copyright (c) Alliance for Open Media and contributors\n"
            "Licensed under BSD-2-Clause.\n"
            "Source: https://github.com/AOMediaCodec/libiamf\n"
            "License: https://opensource.org/license/bsd-2-clause"
        ),
    ),
    LicenseNotice(
        name="Qt / PySide6",
        spdx="LGPL-3.0-only (commercial available from The Qt Company)",
        home_url="https://www.qt.io",
        short="Qt / PySide6 (LGPL-3.0)",
        full=(
            "Qt — application framework\n"
            "Copyright (c) The Qt Company Ltd and contributors\n"
            "Licensed under LGPL-3.0-only; a commercial license is available.\n"
            "Source: https://www.qt.io\n"
            "License: https://www.gnu.org/licenses/lgpl-3.0.html"
        ),
    ),
    LicenseNotice(
        name="Python",
        spdx="PSF-2.0",
        home_url="https://www.python.org",
        short="Python (PSF License)",
        full=(
            "Python — programming language\n"
            "Copyright (c) Python Software Foundation\n"
            "Licensed under the PSF License Agreement.\n"
            "Source: https://www.python.org\n"
            "License: https://docs.python.org/3/license.html"
        ),
    ),
)


def active_license_notices(env) -> list[LicenseNotice]:
    """Return the subset of LICENSE_NOTICES that apply to the running
    environment. Determined by which tools / libraries env reports as
    present. Always includes FFmpeg, Python, and Qt (framework deps).

    Data-driven dispatch: avoids a per-tool if/elif chain by looking up
    each notice's presence in env attributes via a small table.
    """
    presence_rules: tuple[tuple[str, bool], ...] = (
        ("FFmpeg",        bool(getattr(env, "ffmpeg_path", None))),
        ("av1an",         bool(getattr(env, "av1an_path", None))),
        ("VapourSynth",   bool(getattr(env, "vs_version", None))),
        ("SVT-AV1",       bool(getattr(env, "av1an_flags", {}).get("svt_name"))),
        ("libvpx",        bool(getattr(env, "ffmpeg_libs", {}).get("libvpx"))),
        ("x265",          bool(getattr(env, "ffmpeg_libs", {}).get("libx265"))),
        ("libopus",       bool(getattr(env, "ffmpeg_libs", {}).get("libopus"))),
        ("libvorbis",     bool(getattr(env, "ffmpeg_libs", {}).get("libvorbis"))),
        ("libFLAC",       bool(getattr(env, "ffmpeg_libs", {}).get("flac"))),
        ("libiamf",       bool(getattr(env, "ffmpeg_libs", {}).get("libiamf"))),
        ("Qt / PySide6",  True),   # framework, always present
        ("Python",        True),
    )
    active_names = {name for name, present in presence_rules if present}
    return [n for n in LICENSE_NOTICES if n.name in active_names]


def license_banner_short(notices: list[LicenseNotice]) -> str:
    """One-line summary suitable for a status bar or log header."""
    return " | ".join(n.short for n in notices)


def license_banner_full(notices: list[LicenseNotice]) -> str:
    """Multi-line text block suitable for an About / Licenses dialog."""
    sep = "─" * 60
    blocks = [sep, "  OPEN SOURCE LICENSE ATTRIBUTIONS", sep]
    for n in notices:
        blocks.append(n.full)
        blocks.append(sep)
    blocks.append(
        "This application invokes these tools as external processes.\n"
        "Source code of each tool is NOT bundled with this application.\n"
        "For the full text of each license, follow the upstream URL cited\n"
        "above. Questions about redistribution rights should be directed\n"
        "to the upstream projects."
    )
    return "\n".join(blocks)

# ════════════════════════════════════════════════════════════════════════════
# ═══ gpu_profiles ═══
# ════════════════════════════════════════════════════════════════════════════
"""GPU capability profiles (v4.8.0) — combined card generations.

Cards within the same hardware-encoder generation are functionally
identical for transcoding, so the dropdown lists CAPABILITY CLASSES,
not individual SKUs: one Pascal entry covers the GTX 10-series, Tesla
P40/P4/P100 and mobile chips; one Turing entry covers RTX 20-series,
GTX 16-series, the Tesla T4 and the crypto-era CMP 30/40/50HX cards.

Oddballs are included with their real capabilities:
  - CMP 90HX is GA102-based (Ampere NVENC), but CMP 170HX is GA100-based
    and has NO NVENC at all (like A100/V100/H100 compute boards).
  - Intel Arc (QSV) and AMD RDNA (VAAPI) cover the rest of the trending
    list; RDNA 3 added AV1 encode, RDNA 1/2 and GCN can only encode
    H.264/HEVC.

Pure data + pure functions: no I/O, safe to import anywhere.
"""



# ──────────────────────────────────────────────
#  GPU PROFILES
# ──────────────────────────────────────────────

@dataclass(frozen=True)
class GpuProfile:
    key: str                    # stable id (CLI/UI)
    label: str                  # dropdown entry
    vendor: str                 # nvidia | amd | intel | none
    api: str                    # nvenc | vaapi | qsv | none
    # codec family → ffmpeg encoder name
    encoders: dict[str, str]
    # case-insensitive substrings matched against the detected GPU name
    # (nvidia-smi / lspci) for auto-detection. First match wins; lists
    # are ordered most-specific first.
    match: tuple[str, ...] = ()
    notes: str = ""
    # extra args that must come BEFORE -i (hardware device init)
    hw_device_args: tuple[str, ...] = ()
    # filter-chain fragment required before the encoder (vaapi hwupload)
    filter_tail: tuple[str, ...] = ()


# NVENC encoders by generation class. Quality control: -rc vbr -cq N
# (-b:v 0). 8-bit yuv420p everywhere — Pascal 10-bit HEVC runs at half
# speed and the archival targets here are 8-bit sources.
_NV = {"h264": "h264_nvenc", "hevc": "hevc_nvenc"}

GPU_PROFILES: list[GpuProfile] = [
    GpuProfile(
        key="nv-kepler-maxwell",
        label="NVIDIA Kepler / Maxwell 1.0 (GTX 600/700/800M) — H.264 only",
        vendor="nvidia", api="nvenc",
        encoders={"h264": "h264_nvenc"},
        match=("GTX 6", "GTX 7", "GT 7", "GTX 8", "GT 8", "840M", "860M", "750"),
        notes="First NVENC generations: H.264 only, no HEVC.",
    ),
    GpuProfile(
        key="nv-pascal",
        label="NVIDIA Pascal (GTX 10-series, TITAN Xp, Tesla P40/P4/P100) — H.264 + HEVC 8/10-bit",
        vendor="nvidia", api="nvenc",
        encoders=dict(_NV),
        match=("GTX 10", "1070", "1080", "1060", "1050", "TITAN Xp",
               "Tesla P40", "Tesla P4", "P100", "Quadro P"),
        notes="Pascal NVENC: HEVC Main/Main10. 10-bit runs at ~half speed.",
    ),
    GpuProfile(
        key="nv-turing",
        label="NVIDIA Turing (RTX 20-series, GTX 16-series, Tesla T4, CMP 30/40/50HX) — H.264 + HEVC + B-frames",
        vendor="nvidia", api="nvenc",
        encoders=dict(_NV),
        match=("RTX 20", "GTX 16", "2060", "2070", "2080", "1660", "1650",
               "Tesla T4", "CMP 30", "CMP 40", "CMP 50"),
        notes="Turing NVENC: first gen with HEVC B-frames; big quality jump.",
    ),
    GpuProfile(
        key="nv-compute",
        label="NVIDIA data-center compute (V100/A100/H100, CMP 170HX) — no NVENC (CPU path)",
        vendor="nvidia", api="none",
        encoders={},
        match=("V100", "A100", "H100", "B200", "GB200", "CMP 170"),
        notes="Compute boards ship without NVENC silicon. CMP 170HX is "
              "GA100-based — the fastest mining card that cannot hardware-encode.",
    ),
    GpuProfile(
        key="nv-ampere",
        label="NVIDIA Ampere (RTX 30-series, A10/A40/A2, CMP 90HX) — H.264 + HEVC (no AV1 encode)",
        vendor="nvidia", api="nvenc",
        encoders=dict(_NV),
        match=("RTX 30", "3090", "3080", "3070", "3060", "3050",
               "A10", "A40", "CMP 90"),
        notes="Ampere added AV1 DECODE but not encode — AV1 stays on CPU.",
    ),
    GpuProfile(
        key="nv-ada",
        label="NVIDIA Ada / Blackwell (RTX 40/50-series, L4/L40) — H.264 + HEVC + AV1 10-bit",
        vendor="nvidia", api="nvenc",
        encoders={"h264": "h264_nvenc", "hevc": "hevc_nvenc", "av1": "av1_nvenc"},
        match=("RTX 40", "RTX 50", "4090", "4080", "4070", "4060",
               "5090", "5080", "5070", "5060", "L4", "L40"),
        notes="Ada introduced AV1 NVENC; Blackwell doubles AV1 throughput.",
    ),
    GpuProfile(
        key="intel-arc",
        label="Intel Arc (Alchemist A-series, Battlemage B-series) — QSV: H.264 + HEVC + AV1",
        vendor="intel", api="qsv",
        encoders={"h264": "h264_qsv", "hevc": "hevc_qsv", "av1": "av1_qsv"},
        match=("Arc A", "Arc B", "A380", "A750", "A770", "B570", "B580"),
        notes="Arc media engines encode AV1 8/10-bit — best value encode card.",
    ),
    GpuProfile(
        key="intel-xe",
        label="Intel Iris / UHD integrated (Gen9–Xe) — QSV: H.264 + HEVC",
        vendor="intel", api="qsv",
        encoders={"h264": "h264_qsv", "hevc": "hevc_qsv"},
        match=("Iris", "UHD", "HD Graphics"),
        notes="Integrated media engines; HEVC 8/10-bit, no AV1 encode.",
    ),
    GpuProfile(
        key="amd-rdna3",
        label="AMD RDNA 3 (RX 7000-series) — VAAPI: H.264 + HEVC + AV1",
        vendor="amd", api="vaapi",
        encoders={"h264": "h264_vaapi", "hevc": "hevc_vaapi", "av1": "av1_vaapi"},
        match=("RX 7", "7900", "7800", "7700", "7600"),
        notes="RDNA 3 VCN: first AMD generation with AV1 encode.",
    ),
    GpuProfile(
        key="amd-rdna12",
        label="AMD RDNA 1/2 (RX 5000/6000-series) — VAAPI: H.264 + HEVC (AV1 decode only)",
        vendor="amd", api="vaapi",
        encoders={"h264": "h264_vaapi", "hevc": "hevc_vaapi"},
        # No bare "RX 5" here: it also matches Polaris (RX 580), which
        # belongs to amd-gcn below — the specific 4-digit RDNA1 model
        # numbers keep the registry order honest.
        match=("RX 6", "5500", "5600", "5700", "6800", "6700", "6600", "6500"),
        notes="RDNA 2 has AV1 decode only — AV1 encode stays on CPU.",
    ),
    GpuProfile(
        key="amd-gcn",
        label="AMD GCN 4/5 / Vega (RX 400/500, Vega 56/64) — VAAPI: H.264 + HEVC",
        vendor="amd", api="vaapi",
        encoders={"h264": "h264_vaapi", "hevc": "hevc_vaapi"},
        match=("RX 4", "RX 5", "Vega", "580", "570", "480", "470", "64", "56"),
        notes="The classic crypto-era mining cards (Polaris/Vega).",
    ),
    GpuProfile(
        key="cpu",
        label="None (CPU-only encode)",
        vendor="none", api="none",
        encoders={},
    ),
]

_GPU_PROFILES_BY_KEY: dict[str, GpuProfile] = {p.key: p for p in GPU_PROFILES}


def gpu_profile_by_key(key: str | None) -> GpuProfile | None:
    if not key:
        return None
    return _GPU_PROFILES_BY_KEY.get(key)


def match_gpu_profile(gpu_name: str) -> GpuProfile | None:
    """Best-effort auto-detection from a GPU name string (nvidia-smi or
    lspci output). Case-insensitive; first matching profile wins (the
    match lists are ordered most-specific first, and the compute boards
    are matched before the consumer generations they share names with —
    e.g. 'CMP 170HX' must not hit the Ampere 'A10' style entries)."""
    if not gpu_name:
        return None
    name = gpu_name.lower()
    for profile in GPU_PROFILES:
        for frag in profile.match:
            if frag.lower() in name:
                return profile
    return None


# ──────────────────────────────────────────────
#  FFMPEG ARG HELPERS (per hardware API)
# ──────────────────────────────────────────────

def encoder_for_family(profile: GpuProfile | None, family: str) -> str | None:
    """Hardware encoder name for a codec family on this profile, or None."""
    if not profile or profile.api == "none":
        return None
    return profile.encoders.get(family)


def resolve_vaapi_device() -> str:
    """First render node, or the classic fallback path. (Best-effort I/O —
    callers that need purity pass the result into encoder_pre_args.)"""
    import glob
    nodes = sorted(glob.glob("/dev/dri/renderD*"))
    return nodes[0] if nodes else "/dev/dri/renderD128"


def encoder_pre_args(profile: GpuProfile, vaapi_device: str | None = None) -> list[str]:
    """Args that must precede -i (hardware device initialisation)."""
    if profile.api == "vaapi":
        dev = vaapi_device or resolve_vaapi_device()
        return ["-vaapi_device", dev]
    if profile.api == "qsv":
        return ["-init_hw_device", "qsv=hw"]
    return []


def encoder_filter_chain(profile: GpuProfile) -> list[str]:
    """Filter args that upload software frames to the hardware surface
    format (VAAPI encoders only accept hw frames; -vaapi_device makes
    its device the default for hwupload)."""
    if profile.api == "vaapi":
        return ["-vf", "format=nv12,hwupload"]
    return []


def encoder_quality_args(api: str, encoder: str, crf: int, preset: int) -> list[str]:
    """Constant-quality args for a hardware encoder — single source for
    every caller (smoke tests and real encodes share it, so test quality
    tiers can never drift from encode quality tiers). NVENC maps the CPU
    preset tiers to p-presets via _nvenc_preset; QSV uses ffmpeg's named
    presets (veryfast … veryslow — no underscores); VAAPI uses CQP rate
    mode which has no preset knob."""
    if api == "nvenc":
        return ["-preset", _nvenc_preset(preset), "-tune", "hq", "-rc", "vbr",
                "-cq", str(crf), "-b:v", "0", "-pix_fmt", "yuv420p",
                "-g", "240"]
    if api == "qsv":
        p = "veryslow" if preset <= 6 else ("medium" if preset <= 8 else "veryfast")
        return ["-preset", p, "-global_quality", str(crf),
                "-pix_fmt", "yuv420p", "-g", "240"]
    if api == "vaapi":
        return ["-rc_mode", "CQP", "-qp", str(crf), "-g", "240"]
    return []

# ════════════════════════════════════════════════════════════════════════════
# ═══ ffprobe_utils ═══
# ════════════════════════════════════════════════════════════════════════════
"""ffprobe-backed validation and measurement helpers.

Three free functions:
  - ``ffprobe_validate``        — full stream-info JSON for a file.
  - ``ffprobe_duration``        — duration in seconds (or None).
  - ``_verify_output_resolution``— post-encode resolution check.
  - ``_identify_file_type``     — `file -b` output for a path (v5-03).

Pure stdlib (subprocess + json + shutil); no internal package dependencies.

v5-03: added ``_identify_file_type`` for invalid-file diagnostics.
"""


# ──────────────────────────────────────────────
#  FFPREPBE VALIDATION
# ──────────────────────────────────────────────

def ffprobe_validate(filepath: Path, ffprobe_bin: str) -> dict[str, object] | None:
    """Returns stream info dict or None if invalid/unreadable."""
    try:
        res = subprocess.run(
            [ffprobe_bin, "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", str(filepath)],
            capture_output=True, text=True, timeout=30,
        )
        if res.returncode != 0:
            return None
        return json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        # ValueError covers json.JSONDecodeError
        return None


def _safe_duration_from_info(info: dict | None) -> float | None:
    """Duration seconds from an ffprobe JSON dict, or None.

    ffprobe reports ``"duration": "N/A"`` for files it cannot measure;
    a bare ``float()`` on that raises ValueError and kills the worker
    thread. Every caller treats None as "unverifiable — don't block".
    """
    if not info:
        return None
    dur = (info.get("format") or {}).get("duration")
    if dur is None:
        return None
    try:
        return float(dur)
    except (TypeError, ValueError):
        return None


def ffprobe_duration(filepath: Path, ffprobe_bin: str) -> float | None:
    """Return media duration in seconds via ffprobe, or None on failure.

    Used by the EncoderWorker post-encode integrity check to compare source
    and output durations. Modeled after :func:`ffprobe_validate` — every
    failure path returns ``None`` so the caller can treat unverifiable
    durations as "skip the check" rather than crashing the worker thread.
    """
    try:
        res = subprocess.run(
            [ffprobe_bin, "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_entries", "format=duration",
             str(filepath)],
            capture_output=True, text=True, timeout=10,
        )
        if res.returncode != 0 or not res.stdout:
            return None
        data = json.loads(res.stdout)
        dur_str = (data.get("format") or {}).get("duration")
        if dur_str is None:
            return None
        return float(dur_str)
    except (OSError, subprocess.SubprocessError, ValueError):
        # ValueError covers json.JSONDecodeError and float() parse failures
        return None


def _probe_tail_packets(path: Path, ffprobe_bin: str,
                        seek_s: float, packet_count: int = 300,
                        ) -> tuple[float | None, bool]:
    """Read a small packet window starting at *seek_s* into the video stream.

    Returns ``(max_pts, premature_end)``:

      - ``max_pts`` — highest packet timestamp seen in the window (seconds),
        or None when no packet timestamp could be read.
      - ``premature_end`` — True when the demuxer reported the file ended
        before its claimed duration (ffprobe/ffmpeg emit
        "File ended prematurely" on truncated media).

    Seeking near the claimed end of a COMPLETE file returns packets with
    timestamps close to that end. On a TRUNCATED file the seek lands past
    the available data: the demuxer warns and packets come back from
    wherever data actually ends (typically near the start, because the
    seek fails outright). This is the only reliable truncation signal for
    Matroska — an MKV cut mid-write still reports the FULL duration in
    its header, so duration alone cannot detect a partial.

    *packet_count* defaults to 300 (≈ one 240-frame GOP plus margin): a
    seek to T lands on the previous keyframe, which can sit a full GOP
    before T, so the window must span the gap. Packet headers only — no
    decoding — so 300 reads cost ~100ms even on multi-GB files.
    """
    cmd = [
        ffprobe_bin,
        "-v", "warning",
        "-select_streams", "v:0",
        "-read_intervals", f"{max(0.0, seek_s):.3f}%+#{packet_count}",
        "-show_packets", "-show_entries", "packet=pts_time",
        "-of", "json", str(path),
    ]
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        # Probe failure is NOT evidence of truncation — treating it as
        # such (the v4.14.0 behavior) made a transient ffprobe error or
        # timeout force a full re-encode of a perfectly valid archive.
        # (None, False) = "unknown, don't block" — the same contract the
        # duration/resolution verifiers use.
        return (None, False)
    stderr = res.stderr or ""
    premature = (
        "ended prematurely" in stderr.lower()
        or "truncated" in stderr.lower()
    )
    max_pts: float | None = None
    try:
        data = json.loads(res.stdout or "")
        for pkt in data.get("packets", []):
            pts = pkt.get("pts_time")
            if pts is None:
                continue
            try:
                val = float(pts)
            except (TypeError, ValueError):
                continue
            if max_pts is None or val > max_pts:
                max_pts = val
    except (ValueError, AttributeError):
        return (None, premature)
    return (max_pts, premature)


def _output_is_complete(output_path: Path, ffprobe_bin: str,
                        src_duration: float | None) -> bool:
    """Heuristic completeness gate for an existing output file.

    Complements the codec-match check in ``_output_already_encoded``:
    a PARTIAL output (encode killed by timeout, OOM, power loss, or an
    externally truncated file) still carries complete stream headers, so
    ffprobe reports the right codecs — and Matroska even reports the full
    claimed duration. This gate seeks near the end and verifies data is
    actually there. Used to decide whether skip-existing may treat the
    file as a finished archive.
    """
    out_duration = ffprobe_duration(output_path, ffprobe_bin)
    if src_duration and out_duration and out_duration < 0.95 * src_duration:
        # Honest-duration containers (MP4 with an intact moov, WebM) expose
        # the truncation directly.
        return False
    # Seek ~3s before the claimed end (0.9x when the duration is unknown —
    # the GOP is 240 frames, so the nearest keyframe can sit up to ~10s
    # before the end; a 10% margin covers keyframe granularity).
    if out_duration and out_duration > 0:
        seek_s = out_duration - 3.0
        reference = out_duration
    elif src_duration and src_duration > 0:
        seek_s = 0.9 * src_duration
        reference = src_duration
    else:
        return True  # nothing comparable — keep codec-only behavior
    max_pts, premature = _probe_tail_packets(output_path, ffprobe_bin, seek_s)
    if premature:
        return False
    if max_pts is None:
        # No packets at the tail. Distinguish "data missing" from "probe
        # unverifiable" with a control probe at the head: packets exist at
        # the start but not near the claimed end → the tail data is gone
        # (observed on truncated faststart MP4, where the intact moov
        # still advertises the full duration and no warning is emitted).
        # Nothing readable anywhere → unverifiable, don't block the skip
        # (same "can't verify, don't block" contract as
        # _verify_output_resolution).
        head_pts, _ = _probe_tail_packets(output_path, ffprobe_bin, 0.0, 24)
        return head_pts is None
    return max_pts >= 0.9 * reference


def _ffmpeg_error_tail(stderr: str | None, max_chars: int = 300,
                       max_lines: int = 3) -> str:
    """Last informative lines of an ffmpeg stderr for user-facing errors.

    ffmpeg's stderr on a long encode ends with ``\\r``-separated progress
    stats (``frame= ... fps= ... time= ...``); taking the raw last-300
    chars surfaces a progress line, not the error. Stat lines are dropped
    before the tail is taken.
    """
    informative = [
        ln for ln in (stderr or "").splitlines()
        if ln and not ln.lstrip().startswith(("frame=", "size=", "[out#"))
    ]
    tail = "\n".join(informative[-max_lines:])
    return tail[-max_chars:]


def _verify_output_resolution(output_path: Path, ffprobe_bin: str, target_w: int, target_h: int) -> bool:
    """Verify that an encoded file actually has the requested output resolution.

    Returns True if the output matches (or is within 2px due to force_divisible_by=2),
    False otherwise.
    """
    try:
        res = subprocess.run(
            [ffprobe_bin, "-v", "quiet", "-print_format", "json",
             "-show_streams", "-select_streams", "v:0", str(output_path)],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode != 0:
            return True  # can't verify, don't block
        data = json.loads(res.stdout)
        streams = data.get("streams", [])
        if not streams:
            return True
        ow = int(streams[0].get("width", 0) or 0)
        oh = int(streams[0].get("height", 0) or 0)
        # Allow 2px tolerance (force_divisible_by=2 rounding)
        if abs(ow - target_w) <= 2 and abs(oh - target_h) <= 2:
            return True
        return False
    except (OSError, subprocess.SubprocessError, ValueError):
        # ValueError covers json.JSONDecodeError and int() parse failures
        return True  # can't verify, don't block


def _identify_file_type(file_path: Path) -> str:
    """Run `file` on the given path and return the type string.

    v5-03: Used by _validate_file to tell the user WHAT a file actually is
    when ffprobe can't read it. This immediately reveals:
      - "HTML document" -> failed yt-dlp download (YouTube error page saved as .mp4)
      - "ASCII text"    -> same as above (different yt-dlp version)
      - "data"          -> truncated, encrypted, or partial download
      - "ISO Media, MP4 Base Media v1" -> valid MP4 that ffprobe just can't parse (rare)

    Returns the first line of `file` output (minus the filename prefix),
    or an empty string if `file` is not available or fails.
    """
    file_bin = shutil.which("file")
    if not file_bin:
        return ""
    try:
        res = subprocess.run(
            [file_bin, "-b", str(file_path)],
            capture_output=True, text=True, timeout=5,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""

# ════════════════════════════════════════════════════════════════════════════
# ═══ temp_manager ═══
# ════════════════════════════════════════════════════════════════════════════
"""Temp directory management for intermediate encode files.

Owns the shared app cache dir, per-worker temp subdirs (v3-09 race
fix), private-dir mkdir (v3-09 umask defeat), and the per-source-path
hash naming helper. Pure stdlib; no internal package dependencies.
"""


# ──────────────────────────────────────────────
#  TEMP DIRECTORY MANAGEMENT
# ──────────────────────────────────────────────

_APP_CACHE_DIR: Path | None = None

def _get_app_temp_dir() -> Path:
    """Return the shared temp directory for all intermediate files.

    Priority:
      1. ``~/.cache/OpenTranscode/tmp/``  (XDG-compliant, persistent across reboots)
      2. ``/tmp/OpenTranscode/``           (fallback if home cache is unwritable)

    The directory is created on first call.  All temp intermediates
    (pre-scaled MKVs, av1an work dirs) go here so the user's video
    folders stay clean.

    v3 (OTC-013, SEI CERT FIO09-C): the directory is created with
    ``mode=0o700`` so that other users on the system cannot create
    symlinks inside it (which the cleanup sweep would then follow and
    delete arbitrary files). The mode is verified after creation in
    case the directory already existed with looser permissions.
    """
    global _APP_CACHE_DIR
    if _APP_CACHE_DIR is not None:
        return _APP_CACHE_DIR

    # Try XDG cache dir first
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "")
    if xdg_cache:
        candidate = Path(xdg_cache) / "OpenTranscode" / "tmp"
    else:
        candidate = Path.home() / ".cache" / "OpenTranscode" / "tmp"

    if _mkdir_private(candidate):
        _APP_CACHE_DIR = candidate
        return _APP_CACHE_DIR

    # Fallback: /tmp/OpenTranscode
    fallback = Path("/tmp/OpenTranscode")
    if _mkdir_private(fallback):
        _APP_CACHE_DIR = fallback
        return _APP_CACHE_DIR

    # Last resort: system temp
    _APP_CACHE_DIR = Path(tempfile.gettempdir()) / "OpenTranscode"
    _mkdir_private(_APP_CACHE_DIR)
    return _APP_CACHE_DIR


def _mkdir_private(path: Path) -> bool:
    """Create *path* (and parents) with mode 0o700.

    Returns True on success, False on OSError/PermissionError.

    SEI CERT FIO09-C: if the directory already existed with looser
    permissions (e.g. created by a previous version of this app, or by
    another user before us), we attempt to tighten the mode with
    os.chmod(). The chmod may fail silently if we don't own the dir —
    that's an accepted risk, logged but not fatal.
    """
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        # mkdir(mode=) is masked by umask; explicitly chmod to be sure
        os.chmod(path, 0o700)
        return True
    except (OSError, PermissionError):
        return False


def _worker_temp_dir(worker_pid: int, lane: str = "") -> Path:
    """Return a per-worker temp subdir named by PID (path only — no I/O).

    v3: each EncoderWorker gets its own subdir under the shared app temp
    dir, so the final cleanup sweep can safely nuke only this worker's
    intermediates without affecting a concurrent worker. The subdir is
    created on demand (mode=0o700, FIO09-C) by _ensure_temp_dir when the
    queue actually starts — constructing a worker (the dry-run probe,
    a cancelled start) must not leave directories behind.

    *lane* suffixes the dir ("gpu"/"cpu") for the hybrid scheduler's
    concurrent lanes — both run in the SAME process, so the PID alone
    does not separate them, and a lane finishing early must
    not sweep the other lane's intermediates out from under it.
    """
    base = _get_app_temp_dir()
    name = f"worker-{worker_pid}" + (f"-{lane}" if lane else "")
    return base / name


def _temp_path_for(file_path: Path, suffix: str = ".scaled_tmp.mkv",
                   worker_dir: Path | None = None) -> Path:
    """Build a unique temp path for *file_path* inside the app temp dir.

    Uses a short hash of the original absolute path to avoid collisions
    when files in different subdirs share the same stem.

    v3: if *worker_dir* is provided (per-worker subdir), the temp file
    lands there instead of the shared parent. This isolates concurrent
    workers' intermediates from each other.
    """
    tmp_dir = worker_dir if worker_dir is not None else _get_app_temp_dir()
    # Hash the absolute source path for uniqueness
    path_hash = hashlib.sha256(str(file_path.resolve()).encode()).hexdigest()[:12]
    return tmp_dir / f"{file_path.stem}.{path_hash}{suffix}"


# ════════════════════════════════════════════════════════════════════════════
# ═══ resume cache (v4.13.0) ═══
# ════════════════════════════════════════════════════════════════════════════
"""Resumable encoding: checkpoint segments that survive across runs.

A long CPU encode is written as N timed video segments plus one audio
file in ``~/.cache/OpenTranscode/resume/<key>/``. The key binds the
cache to the exact source (path, size, mtime) AND the exact encode
settings (codec, crf, preset, audio, container, scale), so a settings
change or a re-download invalidates it. On restart, finished segments
are validated (duration + tail completeness) and reused; interrupted or
missing ones re-encode; the pieces are concatenated with stream copy —
the expensive video encode never restarts from zero.

ffmpeg cannot append to a partial file, so segment checkpoints are the
only correct resume mechanism for a single encode. Segment boundaries
are exact-time re-encode cuts (``-ss S -t D``), which at a 240-frame
GOP are indistinguishable from the monolithic output.
"""

_RESUME_DIR: Path | None = None
_RESUME_MANIFEST = "manifest.json"
_RESUME_AUDIO = "audio.mkv"
_RESUME_GC_MAX_AGE_DAYS = 14

# ffmpeg's progress stats line: "... time=00:12:34.56 bitrate= ..."
_FFMPEG_TIME_RE = re.compile(r"time=(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")


def _fmt_hms(seconds: float | None) -> str:
    """Compact H:MM:SS / M:SS formatter for progress and ETA lines."""
    if seconds is None or seconds < 0:
        return "?"
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"


def _resume_root() -> Path:
    """Persistent resume cache root (unlike the worker temp dir, it is
    deliberately NOT swept at the end of a run)."""
    global _RESUME_DIR
    if _RESUME_DIR is not None:
        return _RESUME_DIR
    base = _get_app_temp_dir().parent / "resume"
    _mkdir_private(base)
    _RESUME_DIR = base
    return base


def _resume_settings_signature(encoder: str, crf: int, preset_val: int,
                                audio_encoder: str, container_ext: str,
                                scale_filter: str, audio_level_db: float,
                                ) -> str:
    """Identity of the encode SETTINGS — any change invalidates the cache."""
    parts = [
        encoder, str(crf), str(preset_val), audio_encoder, container_ext,
        scale_filter or "-", f"{audio_level_db:.2f}",
    ]
    return "|".join(parts)


def _resume_dir_for(source: Path, signature: str) -> Path:
    """Cache directory for this (source, settings) pair.

    Keyed on the source's CURRENT size and mtime in addition to the path
    and settings, so a file that changed on disk never resumes stale
    segments."""
    try:
        st = source.stat()
        stat_part = f"{st.st_size}|{st.st_mtime_ns}"
    except OSError:
        stat_part = "unknown"
    key = hashlib.sha256(
        f"{source.resolve()}|{stat_part}|{signature}".encode()
    ).hexdigest()[:24]
    return _resume_root() / key


def _resume_manifest_load(resume_dir: Path) -> dict | None:
    try:
        with open(resume_dir / _RESUME_MANIFEST, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _resume_manifest_save(resume_dir: Path, manifest: dict) -> None:
    try:
        # tmp + os.replace: a crash mid-json.dump would leave a
        # truncated manifest, which loads as None and silently orphans
        # every finished segment. The rename makes saves atomic.
        tmp_path = resume_dir / (_RESUME_MANIFEST + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=1)
        os.replace(tmp_path, resume_dir / _RESUME_MANIFEST)
    except OSError:
        pass  # cache persistence is best-effort; encode still works


def _resume_segment_plan(duration: float, segment_seconds: int) -> list[dict]:
    """Deterministic (start, dur) split — the segment list is derived, not
    stored per segment, so a partially-written manifest still yields the
    same plan."""
    segs = []
    start = 0.0
    while start < duration - 0.5:
        dur = min(segment_seconds, duration - start)
        segs.append({"index": len(segs), "start": round(start, 3),
                     "dur": round(dur, 3)})
        start += segment_seconds
    return segs


def _resume_segment_path(resume_dir: Path, index: int) -> Path:
    return resume_dir / f"seg_{index:04d}.mkv"


def _resume_gc(log_fn=None) -> int:
    """Drop resume caches that are old (or unreadable). Called at queue
    start — bounded work, keeps the cache from growing forever. Returns
    the number of directories removed."""
    removed = 0
    root = _resume_root()
    cutoff = time.time() - _RESUME_GC_MAX_AGE_DAYS * 86400
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if mtime >= cutoff:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        removed += 1
    if removed and log_fn is not None:
        try:
            log_fn(
                f"RESUME: cleaned {removed} checkpoint cache(s) older than "
                f"{_RESUME_GC_MAX_AGE_DAYS} days."
            )
        except (RuntimeError, OSError):
            pass
    return removed


def _resume_cache_stats() -> tuple[int, int]:
    """(checkpoint-set count, total bytes) currently held in the resume
    cache — the "what would abandoning free" report. Only reads."""
    root = _resume_root()
    count = 0
    total = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return (0, 0)
    for entry in entries:
        try:
            if entry.is_dir():
                count += 1
                for f in entry.rglob("*"):
                    if f.is_file():
                        total += f.stat().st_size
            elif entry.is_file():
                count += 1
                total += entry.stat().st_size
        except OSError:
            continue
    return (count, total)


def _resume_release_all() -> tuple[int, int]:
    """Delete EVERY resume checkpoint (the abandon-partials action).

    Returns (checkpoint sets removed, bytes freed) as measured before
    deletion. Only paths directly inside the resume root are touched —
    outputs and sources are never on this path. The caller is expected
    to gate this on no running queue: dropping an ACTIVE encode's cache
    mid-file would strand its segments (the worker would recreate them,
    but the partial work would be lost silently).
    """
    count, total = _resume_cache_stats()
    root = _resume_root()
    try:
        entries = list(root.iterdir())
    except OSError:
        return (0, 0)
    for entry in entries:
        try:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            continue
    return (count, total)

# ════════════════════════════════════════════════════════════════════════════
# ═══ keepawake ═══
# ════════════════════════════════════════════════════════════════════════════
"""Anti-sleep / anti-hibernate subsystem (v6-06).

Keeps the system awake during long transcodes using two complementary
approaches:

1. **systemd-inhibit** (preferred, available on all systemd Linux distros):
   Runs a "fork bomb" — a no-op child process held open for the duration
   of the transcode. systemd sees the inhibit handle and will NOT suspend
   or hibernate the system while it's active. This is the cleanest
   approach: no mouse movement, no screen-lock interference, no user
  -visible side effects.

2. **Periodic mouse nudge** (fallback / belt-and-suspenders):
   If ``xdotool`` is available, moves the mouse 1 pixel every 60 seconds
   (jitter, not constant movement — the user can still click STOP or
   close the window). This catches DEs that ignore systemd-inhibit
   (rare) and prevents screen-blanking timeouts. The movement is
   minimal: +1px right, then -1px left on the next tick, so the cursor
   ends up where it started.

The user sees a bright-red status banner in the UI while keep-awake is
active:

    ⚠ KEEP-AWAKE ACTIVE — system will not sleep | ETA: ~45 min | [STOP]

The banner is updated every 5 seconds with a fresh ETA. The user can
click STOP or the window close X at any time — both tear down the
keep-awake handles cleanly.

Design decisions:
- systemd-inhibit is the PRIMARY mechanism. Mouse nudging is secondary.
- Mouse nudging is OFF by default (opt-in via constructor flag) because
  it's visually intrusive. systemd-inhibit is always-on when available.
- The inhibit handle is held in a subprocess (not the main process) so
  it survives even if the GUI crashes — systemd cleans it up when the
  subprocess exits. The child sets PR_SET_PDEATHSIG so a SIGKILLed
  parent still takes it down (the one crash path systemd would NOT
  clean up after, since the child itself keeps running).
"""

# <linux/prctl.h> PR_SET_PDEATHSIG — "set the signal delivered when the
# parent thread dies". 1 on every Linux architecture OpenTranscode runs on.
_PR_SET_PDEATHSIG = 1


class KeepAwake:
    """Keep the system awake during a transcode.

    Usage::

        ka = KeepAwake(log_fn=worker.log_msg.emit)
        ka.start()
        try:
            # ... long encode ...
            while encoding:
                ka.update_eta(remaining_seconds)
                time.sleep(5)
        finally:
            ka.stop()  # releases inhibit + stops mouse nudging

    The ETA is displayed in the UI banner via ``update_eta()``.
    """

    def __init__(
        self,
        log_fn=None,
        enable_mouse_nudge: bool = False,
        nudge_interval: int = 60,
    ):
        self._log_fn = log_fn or (lambda msg: None)
        self._enable_mouse_nudge = enable_mouse_nudge and bool(shutil.which("xdotool"))
        self._nudge_interval = nudge_interval
        self._inhibit_proc: subprocess.Popen | None = None
        self._nudge_count = 0
        self._last_nudge = 0.0
        self._start_time = 0.0
        self._eta_seconds: float | None = None
        self._active = False

    def start(self) -> None:
        """Acquire systemd-inhibit handle. Safe to call multiple times."""
        if self._active:
            return
        self._active = True
        self._start_time = time.monotonic()
        self._acquire_inhibit()
        if self._enable_mouse_nudge:
            self._log_fn("KEEP-AWAKE: mouse nudging enabled (xdotool, every "
                         f"{self._nudge_interval}s)")
        else:
            self._log_fn("KEEP-AWAKE: mouse nudging disabled (xdotool not found "
                         "or not requested)")

    def stop(self) -> None:
        """Release the inhibit handle and stop nudging."""
        if not self._active:
            return
        self._active = False
        self._release_inhibit()
        if self._nudge_count > 0:
            self._log_fn(f"KEEP-AWAKE: stopped (mouse nudged {self._nudge_count} times)")

    def update_eta(self, remaining_seconds: float | None) -> None:
        """Update the ETA shown in the banner. None = unknown."""
        self._eta_seconds = remaining_seconds

    def tick(self) -> str | None:
        """Called periodically (e.g. every 5s) from the UI thread.

        Performs mouse nudge if interval has elapsed.
        Returns the current banner text, or None if keep-awake is not active.
        """
        if not self._active:
            return None
        now = time.monotonic()
        if self._enable_mouse_nudge and (now - self._last_nudge) >= self._nudge_interval:
            self._nudge_mouse()
            self._last_nudge = now
        return self.banner_text()

    def banner_text(self) -> str:
        """Return the bright-red banner text for the UI."""
        eta_str = self._format_eta(self._eta_seconds)
        elapsed = time.monotonic() - self._start_time
        elapsed_str = self._format_eta(elapsed)
        nudge_str = f" | mouse: {self._nudge_count}" if self._nudge_count > 0 else ""
        return (
            f"KEEP-AWAKE ACTIVE — system will not sleep | "
            f"elapsed: {elapsed_str} | ETA: {eta_str}{nudge_str}"
        )

    def _format_eta(self, seconds: float | None) -> str:
        if seconds is None:
            return "unknown"
        if seconds < 0:
            return "almost done"
        hours = int(seconds // 3600)
        mins = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        if hours > 0:
            return f"~{hours}h{mins:02d}m"
        if mins > 0:
            return f"~{mins}m{secs:02d}s"
        return f"~{secs}s"

    def _acquire_inhibit(self) -> None:
        """Fork a systemd-inhibit subprocess that holds the sleep/hibernate
        inhibit handle for the duration of the transcode.

        systemd-inhibit takes a command to run while inhibiting. We pass
        ``sleep infinity`` (the GNU coreutils builtin) as the held command —
        it does nothing, runs forever, and the inhibit handle stays active
        until we kill the subprocess.
        """
        inhibit_bin = shutil.which("systemd-inhibit")
        if not inhibit_bin:
            self._log_fn("KEEP-AWAKE: systemd-inhibit not found — "
                         "system may sleep during transcode")
            return
        # Resolved BEFORE fork: loading a shared library inside
        # preexec_fn (post-fork, pre-exec) can deadlock a threaded
        # parent. Here the child only performs the one prctl syscall.
        pdeathsig = None
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            if hasattr(libc, "prctl"):
                pdeathsig = lambda: libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
        except OSError:
            pdeathsig = None
        try:
            # --what=sleep:idle:handle-lid-switch — inhibit automatic
            #   sleep, idle suspend AND lid-close (a laptop user who
            #   shuts the lid mid-transcode must not suspend the queue)
            # --who=OpenTranscode — shown in `systemd-inhibit --list`
            # --why="Batch video transcode in progress" — shown in `systemd-inhibit --list`
            # --mode=block — block the action entirely (not just delay)
            self._inhibit_proc = subprocess.Popen(
                [
                    inhibit_bin,
                    "--what=sleep:idle:handle-lid-switch",
                    "--who=OpenTranscode",
                    "--why=Batch video transcode in progress",
                    "--mode=block",
                    "sleep", "infinity",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                # prctl(PR_SET_PDEATHSIG, SIGKILL): if THIS process is
                # SIGKILLed or hard-crashes, the kernel kills the
                # inhibit child too. Without it, a `sleep infinity`
                # holding the block lock outlives the app and the
                # machine never auto-suspends until reboot.
                preexec_fn=pdeathsig,
            )
            self._log_fn("KEEP-AWAKE: systemd-inhibit active (sleep/idle/lid blocked)")
        except (OSError, subprocess.SubprocessError) as e:
            self._log_fn(f"KEEP-AWAKE: failed to acquire systemd-inhibit: {e}")
            self._inhibit_proc = None

    def _release_inhibit(self) -> None:
        """Kill the systemd-inhibit subprocess to release the handle."""
        if self._inhibit_proc is None:
            return
        try:
            self._inhibit_proc.terminate()
            self._inhibit_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._inhibit_proc.kill()
            try:
                self._inhibit_proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass  # truly stuck — PDEATHSIG reaps it when we exit
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            try:
                self._inhibit_proc.wait(timeout=1)  # reap the exit status
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
            self._inhibit_proc = None
            self._log_fn("KEEP-AWAKE: systemd-inhibit released")

    def _nudge_mouse(self) -> None:
        """Move the mouse 1 pixel to prevent screen-blank.

        Uses xdotool. Alternates +1px right / -1px left so the cursor
        ends up where it started after every pair of nudges.
        """
        xdotool = shutil.which("xdotool")
        if not xdotool:
            return
        delta = 1 if (self._nudge_count % 2 == 0) else -1
        try:
            subprocess.run(
                [xdotool, "mousemove_relative", "--", str(delta), "0"],
                capture_output=True, timeout=0.5,
            )
            self._nudge_count += 1
        except (OSError, subprocess.SubprocessError):
            pass  # best-effort — don't crash the transcode over a nudge

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def has_inhibit(self) -> bool:
        return self._inhibit_proc is not None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *args):
        self.stop()


class SessionLog:
    """v4.13.0: append-only log file for a GUI session.

    The in-GUI log evaporates when the window closes — which is exactly
    how a "why did my batch fail" question becomes unanswerable after the
    fact. Every line shown in the UI is teed here, so a finished (or
    crashed) session leaves its full transcript on disk. Files rotate:
    only the newest *max_files* sessions are kept.

    Location: ``$XDG_STATE_HOME/OpenTranscode/logs/`` (default
    ``~/.local/state/OpenTranscode/logs/``), one file per session,
    ``session-YYYYmmdd-HHMMSS.log``.
    """

    def __init__(self, max_files: int = 10):
        self._max_files = max(1, max_files)
        self._fh = None
        self._path: Path | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    def start(self) -> Path | None:
        """Open a fresh session file (rotating old ones). Best-effort —
        an unwritable state dir disables persistence, not the app."""
        try:
            state_base = os.environ.get("XDG_STATE_HOME", "")
            base = (
                Path(state_base) if state_base
                else Path.home() / ".local" / "state"
            ) / "OpenTranscode" / "logs"
            base.mkdir(parents=True, exist_ok=True)
            old = sorted(base.glob("session-*.log"))
            for stale in old[: max(0, len(old) - (self._max_files - 1))]:
                stale.unlink(missing_ok=True)
            self._path = base / (
                "session-" + time.strftime("%Y%m%d-%H%M%S") + ".log"
            )
            self._fh = open(self._path, "a", encoding="utf-8")
        except OSError:
            self._fh = None
            self._path = None
        return self._path

    def write(self, line: str) -> None:
        if self._fh is None:
            return
        try:
            self._fh.write(line.rstrip("\n") + "\n")
            self._fh.flush()
        except OSError:
            self._fh = None  # disk full/removed — stop persisting silently

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

# ════════════════════════════════════════════════════════════════════════════
# ═══ env_probe ═══
# ════════════════════════════════════════════════════════════════════════════
"""Environment probe — distro-aware binary + library + av1an detection.

Combines the distro probe (``detect_distro``) and the CPU topology
probe (``detect_cpu_topology``) with binary path search, ffmpeg
library availability probing, av1an version/flag probing, runtime
dependency probing, and the av1an VSScript smoke test.

The smoke-test helpers (``_av1an_env``, ``_av1an_vsscript_smoke_test``,
``_detect_av1an_svt_encoder``) live here rather than in
``ffprobe_utils`` because they exercise av1an (not ffprobe) and are
called from both the GUI (``ui_window``) and the CLI dry-run
(``cli.run_dry_run``).
"""



# ──────────────────────────────────────────────
#  GPU PROBE (v4.6.0 — NVENC hardware encoding)
# ──────────────────────────────────────────────

# NVENC encoders we know how to drive, in preference order (best
# compression efficiency first). av1_nvenc only exists on RTX 40+; the
# functional smoke test below decides what is actually usable.
_NVENC_ENCODER_NAMES: tuple[str, ...] = ("av1_nvenc", "hevc_nvenc", "h264_nvenc")


@dataclass
class GpuInfo:
    """Result of the GPU/NVENC probe.

    ``encoders``   — encoder name → ffmpeg was BUILT with it (from
                     ``ffmpeg -encoders``).
    ``functional`` — encoder name → a real 0.2s NVENC encode SUCCEEDED.
                     This is the gate EncoderWorker uses: a ffmpeg build
                     can list hevc_nvenc while the installed driver is
                     too old for the NVENC API version it was compiled
                     against ("Driver does not support the required
                     nvenc API version") — only a live encode reveals
                     that.
    ``details``    — encoder name → first stderr line when the smoke
                     test failed (actionable diagnostics).
    """
    name: str = ""                                            # GPU model name via nvidia-smi/lspci, "" if unknown
    encoders: dict[str, bool] = field(default_factory=dict)
    functional: dict[str, bool] = field(default_factory=dict)
    details: dict[str, str] = field(default_factory=dict)
    # v4.8.0: the matched GpuProfile key from gpu_profiles (auto-detected
    # from the GPU name; the UI can override it).
    profile_key: str = ""

    @property
    def usable_encoders(self) -> list[str]:
        """Encoders that passed the live encode test, preference order.

        Covers every probed API, not just NVENC, so an AMD box with a
        working hevc_vaapi reports has_gpu=True and the startup banner
        names the hardware encoder it will use.
        """
        others = sorted(
            e for e, ok in self.functional.items()
            if ok and e not in _NVENC_ENCODER_NAMES
        )
        return [e for e in _NVENC_ENCODER_NAMES if self.functional.get(e, False)] + others

    @property
    def has_gpu(self) -> bool:
        return bool(self.usable_encoders)

    @property
    def first_failure_detail(self) -> str:
        """First non-empty failure detail (for user-facing warnings).

        NVENC details are checked first (driver-mismatch text is the one
        users can act on), then any other API's details.
        """
        for e in _NVENC_ENCODER_NAMES:
            d = self.details.get(e, "")
            if d:
                return d
        for d in self.details.values():
            if d:
                return d
        return ""


def _probe_gpu(ffmpeg_bin: str) -> GpuInfo:
    """Detect NVIDIA NVENC hardware encoders and verify they actually work.

    Two-stage probe:

      1. Compiled-in check — grep ``ffmpeg -encoders`` for the NVENC
         encoder names. Cheap; answers "could this ffmpeg ever do NVENC".
      2. Functional smoke test — for each compiled-in encoder, encode a
         0.2s 256x264 lavfi color source with ``-c:v <enc> -f null -``.
         Catches the real-world failure modes the compiled-in check
         cannot: NVIDIA driver too old for the ffmpeg build's NVENC API
         version, no /dev/nvidia* access, driver loaded but GPU dead.

    GPU model name is best-effort via nvidia-smi (display only).
    """
    info = GpuInfo()

    if not ffmpeg_bin:
        return info

    # --- Stage 1: compiled-in encoders ---
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=10,
        )
        encoders_out = res.stdout or ""
    except (OSError, subprocess.SubprocessError):
        encoders_out = ""

    for enc in _NVENC_ENCODER_NAMES:
        info.encoders[enc] = f" {enc} " in encoders_out

    compiled_in = [e for e in _NVENC_ENCODER_NAMES if info.encoders[e]]

    # --- GPU model name (display + profile auto-match) ---
    # v4.14.1: this runs regardless of whether THIS ffmpeg build lists
    # NVENC — an AMD/Intel box with an NVENC-less ffmpeg still needs its
    # name probed and its VAAPI/QSV encoders smoke-tested; the old early
    # return here disabled the entire GPU subsystem on those machines.
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        try:
            res = subprocess.run(
                [nvidia_smi, "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=5,
            )
            if res.returncode == 0 and res.stdout.strip():
                info.name = res.stdout.strip().splitlines()[0].strip()
        except (OSError, subprocess.SubprocessError):
            pass
    if not info.name:
        # No NVIDIA board (or driver down): identify AMD/Intel iGPU/dGPU
        # from the PCI bus for profile matching + VAAPI/QSV testing.
        info.name = _probe_pci_gpu_name()

    # --- v4.8.0: capability-class profile for this GPU ---
    matched = match_gpu_profile(info.name)
    if matched:
        info.profile_key = matched.key

        # The profile may claim hardware encoders this ffmpeg build
        # doesn't even list (e.g. AV1 on an Arc card with an old ffmpeg).
        for family, enc in matched.encoders.items():
            if enc not in info.encoders or not info.encoders[enc]:
                info.encoders[enc] = _ffmpeg_has_encoder(ffmpeg_bin, enc)

        # --- Stage 2 for the profile's hardware API ---
        if matched.api == "vaapi":
            results, details = _smoke_vaapi(ffmpeg_bin, matched)
        elif matched.api == "qsv":
            results, details = _smoke_qsv(ffmpeg_bin, matched)
        else:
            results, details = {}, {}
        info.functional.update(results)
        info.details.update(details)

    # --- Stage 2: functional smoke test per compiled-in encoder ---
    for enc in compiled_in:
        if enc in info.functional:
            continue  # already smoke-tested via the profile branch
        try:
            res = subprocess.run(
                [
                    ffmpeg_bin, "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi",
                    "-i", "color=c=black:s=256x256:d=0.2:r=24",
                    "-frames:v", "5",
                    "-c:v", enc, "-f", "null", "-",
                ],
                capture_output=True, text=True, timeout=20,
            )
            info.functional[enc] = res.returncode == 0
            if res.returncode != 0:
                # First stderr line with substance (nvenc errors are
                # prefixed "hevc_nvenc @ 0x...]" — keep them readable).
                for line in (res.stderr or "").splitlines():
                    line = line.strip()
                    if line:
                        # Strip the "name @ 0xADDR]" prefix for brevity.
                        line = re.sub(r"^\[[^]]+@\s*0x[0-9a-f]+\]\s*", "", line)
                        info.details[enc] = line[:160]
                        break
        except subprocess.TimeoutExpired:
            info.functional[enc] = False
            info.details[enc] = f"{enc} smoke test timed out after 20s"
        except (OSError, subprocess.SubprocessError) as e:
            info.functional[enc] = False
            info.details[enc] = str(e)[:160]

    return info


def _ffmpeg_has_encoder(ffmpeg_bin: str, enc: str) -> bool:
    """Compiled-in check for one encoder name (cheap -encoders grep)."""
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=10,
        )
        return f" {enc} " in (res.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def _probe_pci_gpu_name() -> str:
    """Best-effort non-NVIDIA GPU name via lspci (VGA/3D/Display class)."""
    lspci = shutil.which("lspci")
    if not lspci:
        return ""
    try:
        res = subprocess.run(
            [lspci], capture_output=True, text=True, timeout=10,
        )
        for line in (res.stdout or "").splitlines():
            low = line.lower()
            if any(k in low for k in (" vga ", " 3d ", " display ")):
                if "nvidia" not in low:  # nvidia handled via nvidia-smi
                    # "01:00.0 VGA compatible controller: AMD/ATI Navi 31
                    # [Radeon RX 7900 XTX]" — split on the LAST colon:
                    # earlier ones belong to the bus address and the
                    # class text, not the device description.
                    desc = line.rsplit(":", 1)[-1].strip()
                    return desc
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _smoke_vaapi(ffmpeg_bin: str, profile) -> tuple[dict[str, bool], dict[str, str]]:
    """Live-encode VAAPI encoders through the render node. VAAPI
    encoders only accept hardware surfaces, so the filter chain must
    upload the lavfi frames. Returns (functional, details) — details
    carries the first stderr line per failed encoder so the startup
    banner can say WHY VAAPI failed, like the NVENC path does."""
    results: dict[str, bool] = {}
    details: dict[str, str] = {}
    dev = resolve_vaapi_device()
    if not Path(dev).exists():
        for enc in profile.encoders.values():
            results[enc] = False
            details[enc] = f"no render node ({dev})"
        return results, details
    for enc in profile.encoders.values():
        try:
            cmd = (
                [ffmpeg_bin, "-hide_banner", "-loglevel", "error"]
                + encoder_pre_args(profile, vaapi_device=dev)
                + ["-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.2:r=24",
                   "-frames:v", "5"]
                + encoder_filter_chain(profile)
                + ["-c:v", enc]
                + encoder_quality_args(profile.api, enc, 28, 9)
                + ["-f", "null", "-"]
            )
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            results[enc] = res.returncode == 0
            if res.returncode != 0:
                for line in (res.stderr or "").splitlines():
                    line = line.strip()
                    if line:
                        line = re.sub(r"^\[[^]]+@\s*0x[0-9a-f]+\]\s*", "", line)
                        details[enc] = line[:160]
                        break
        except subprocess.TimeoutExpired:
            results[enc] = False
            details[enc] = f"{enc} smoke test timed out after 20s"
        except (OSError, subprocess.SubprocessError) as e:
            results[enc] = False
            details[enc] = str(e)[:160]
    return results, details


def _smoke_qsv(ffmpeg_bin: str, profile) -> tuple[dict[str, bool], dict[str, str]]:
    """Live-encode QSV encoders (qsv encoders upload system frames
    internally once a qsv device exists). Returns (functional, details)
    — same contract as _smoke_vaapi."""
    results: dict[str, bool] = {}
    details: dict[str, str] = {}
    for enc in profile.encoders.values():
        try:
            cmd = (
                [ffmpeg_bin, "-hide_banner", "-loglevel", "error"]
                + encoder_pre_args(profile)
                + ["-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.2:r=24",
                   "-frames:v", "5",
                   "-c:v", enc]
                + encoder_quality_args(profile.api, enc, 28, 9)
                + ["-f", "null", "-"]
            )
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            results[enc] = res.returncode == 0
            if res.returncode != 0:
                for line in (res.stderr or "").splitlines():
                    line = line.strip()
                    if line:
                        line = re.sub(r"^\[[^]]+@\s*0x[0-9a-f]+\]\s*", "", line)
                        details[enc] = line[:160]
                        break
        except subprocess.TimeoutExpired:
            results[enc] = False
            details[enc] = f"{enc} smoke test timed out after 20s"
        except (OSError, subprocess.SubprocessError) as e:
            results[enc] = False
            details[enc] = str(e)[:160]
    return results, details


# ──────────────────────────────────────────────
#  ENVIRONMENT PROBE (distro-aware, extended)
# ──────────────────────────────────────────────

@dataclass
class EnvProbe:
    distro: DistroProfile = field(default_factory=lambda: DistroProfile(
        family="unknown", name="Unknown", version_id="?",
        pkg_manager="unknown", install_cmd_template="",
        binary_extra_paths=[], av1an_known_encoder_names=[],
        ffmpeg_pkg="ffmpeg", av1an_pkg="av1an", notes=""
    ))
    av1an_path: str | None = None
    ffmpeg_path: str | None = None
    ffprobe_path: str | None = None
    # v3 (OTC-011, PEP 868): parameterized dict/list type hints.
    # av1an_flags values are sometimes str (flag name), sometimes bool
    # (has_chunk_method), sometimes int — keep as dict[str, object] for honesty.
    av1an_flags: dict[str, object] = field(default_factory=dict)
    av1an_version: str | None = None
    ffmpeg_version: str | None = None
    ffmpeg_libs: dict[str, bool] = field(default_factory=dict)  # lib name -> available
    runtime_deps: dict[str, bool] = field(default_factory=dict)  # dep name -> present
    missing_dep_pkgs: list[str] = field(default_factory=list)  # distro pkg names to install
    vs_version: str | None = None  # VapourSynth version string (for diagnostics)
    vs_script_lib: str | None = None  # path to libvapoursynth-script.so that passed
    cpu: CpuTopology = field(default_factory=lambda: CpuTopology(1, 1, 1, "Unknown"))
    # v4.6.0: GPU/NVENC probe result. EncoderWorker reads
    # env.gpu.functional[encoder_name] when the engine is auto/gpu.
    gpu: GpuInfo = field(default_factory=GpuInfo)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def dep_install_hint(self) -> str:
        """Generate a distro-specific install command for missing runtime deps."""
        if not self.missing_dep_pkgs or self.distro.family == "unknown":
            return ""
        return self.distro.install_cmd_template.format(packages=" ".join(self.missing_dep_pkgs))

    @property
    def install_hint(self) -> str:
        """Generate a distro-specific install command for missing packages."""
        missing = []
        if self.av1an_path is None:
            missing.append(self.distro.av1an_pkg)
        if self.ffmpeg_path is None:
            missing.append(self.distro.ffmpeg_pkg)
        if not missing:
            return ""
        return self.distro.install_cmd_template.format(packages=" ".join(missing))


def _find_binary(name: str, distro: DistroProfile) -> str | None:
    """
    Search for a binary in: (1) standard PATH via shutil.which, then
    (2) distro-specific extra paths (expanded ~). Returns first match.
    """
    # Standard PATH search
    found = shutil.which(name)
    if found:
        return found

    # Distro-specific extra paths
    for raw_path in distro.binary_extra_paths:
        expanded = Path(raw_path).expanduser()
        candidate = expanded / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    return None


def _probe_ffmpeg_libs(ffmpeg_bin: str) -> dict[str, bool]:
    """Check which encoder/decoder libraries ffmpeg was compiled with.
    Runs ffmpeg -encoders ONCE and greps for all known encoder names.
    Each entry: (key, [search_strings]) — any match = available.

    v4 STABILITY FIX: the v3 search strings for libsvtav1 and libaom were
    wrong. ffmpeg's `-encoders` output lists them as `libsvtav1` and
    `libaom-av1` (no underscore between svt/av1, hyphen between aom/av1) —
    NOT `libsvt_av1` / `libaom_av1`. This caused _probe_ffmpeg_libs to
    report False for both even when they were installed, which then caused
    _handle_vs_incompat to incorrectly tell the user "ffmpeg also lacks
    libsvtav1" and abort — even though ffmpeg actually had it. The e2e
    test test_probe_detects_ffmpeg_libs caught this.
    """
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-encoders"],
            capture_output=True, text=True, timeout=10,
        )
        output = res.stdout
    except (OSError, subprocess.SubprocessError):
        output = ""

    # v4: search strings match the EXACT names ffmpeg -encoders prints.
    # Verified against ffmpeg 7.x output:
    #   V..... libsvtav1            SVT-AV1(...) encoder (codec av1)
    #   V....D libaom-av1           libaom AV1 (codec av1)
    #   V....D libvpx-vp9           libvpx VP9 (codec vp9)
    # The trailing space in each search string anchors the match to the
    # encoder name boundary, preventing false positives like "libvpx_vp9"
    # matching "libvpx_vp9_decoder" (which doesn't exist, but defensive).
    # We also include the underscore variant as a fallback for older
    # ffmpeg builds that may have used that spelling.
    checks = [
        ("libsvtav1", ["libsvtav1 ", "libsvt_av1", "svt_av1 "]),
        ("libaom",    ["libaom-av1 ", "libaom_av1", "aom_av1 "]),
        ("libvpx",    ["libvpx-vp9 ", "libvpx_vp9", "vpx_vp9 "]),
        ("libx265",   ["libx265 "]),
        ("libopus",   ["libopus "]),
        ("libvorbis", ["libvorbis "]),
        ("flac",      ["flac "]),
        # v4.9.0: Theora (OGV output target) — probed like the audio
        # encoders because Theora has no av1an encoder; ffmpeg is its
        # only encode path, so a missing library means the target is
        # unusable (the UI greys the codec entry out).
        ("libtheora", ["libtheora "]),
        # v4.6.0: NVENC hardware encoders (compiled-in check only — the
        # live-encode gate is _probe_gpu()'s functional dict).
        ("hevc_nvenc", ["hevc_nvenc "]),
        ("h264_nvenc", ["h264_nvenc "]),
        ("av1_nvenc",  ["av1_nvenc "]),
    ]
    libs = {}
    for lib_name, search_strings in checks:
        libs[lib_name] = any(s in output for s in search_strings)
    return libs


def _probe_av1an_version(av1an_bin: str) -> str | None:
    """Extract av1an version string."""
    try:
        # Try --version first, fall back to parsing --help header
        for args in (["--version"], ["--help"]):
            res = subprocess.run(
                [av1an_bin] + args,
                capture_output=True, text=True, timeout=10,
            )
            output = res.stdout or res.stderr
            match = re.search(r"av1an\s+([\d.]+(?:-\w+)?)", output, re.IGNORECASE)
            if match:
                return match.group(1)
            if res.stdout.strip():  # If --version produced output but no version match
                return res.stdout.strip().splitlines()[0][:60]
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _probe_ffmpeg_version(ffmpeg_bin: str) -> str | None:
    """Extract ffmpeg version string."""
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-version"],
            capture_output=True, text=True, timeout=10,
        )
        first_line = res.stdout.splitlines()[0] if res.stdout else ""
        match = re.search(r"ffmpeg version (\S+)", first_line)
        return match.group(1) if match else first_line[:60]
    except (OSError, subprocess.SubprocessError):
        return None


def _probe_runtime_deps(
    distro: DistroProfile,
) -> tuple[dict[str, bool], list[str], str, str | None, str | None]:
    """Check runtime dependencies that av1an needs to function.
    Returns a 5-tuple:
    (deps_dict, missing_pkg_names, vs_detail, vs_version, vs_dlopen_warning)
    
    Checks:
      - VapourSynth + VSScript (av1an loads libvapoursynth-script.so via dlopen
        to get the VSScript API — without this it panics with
        'Failed to get VSScript API')
      - Encoder binaries that av1an invokes directly (svt_av1, x265, vpxenc)
    """
    deps: dict[str, bool] = {}
    missing_pkgs: list[str] = []

    # --- VapourSynth + VSScript (critical: av1an will panic without it) ---
    # av1an is a Rust binary that dlopen's libvapoursynth-script.so and calls
    # vsscript_init() / vsscript_createScript() / etc.  It does NOT use the
    # Python vapoursynth module.  The shared library and the VSScript API
    # library can be packaged separately on some distros (e.g. Debian has
    # libvapoursynth-script-dev).  We must check what av1an actually loads.
    #
    # IMPORTANT: We do NOT call vsscript_init() in our probe.  VSScript's init
    # internally calls Py_Initialize(), which crashes/fails when Python is
    # already running (our probe runs inside a Python subprocess).  Instead,
    # we verify the shared library exists AND can be dlopen'd (CDLL constructor
    # resolves all .so dependencies).  If it loads, it will work for av1an.
    vs_ok = False
    vs_detail = ""
    vs_ver_str = ""
    vs_lib_path = None

    # --- Step 1: Direct filesystem check (most reliable) ---
    # Check well-known install paths. Works even if ldconfig cache is stale.
    _vs_script_search = [
        "/usr/lib/libvapoursynth-script.so",
        "/usr/lib/libvapoursynth_script.so",
        "/usr/lib64/libvapoursynth-script.so",
        "/usr/lib/x86_64-linux-gnu/libvapoursynth-script.so",
        "/usr/local/lib/libvapoursynth-script.so",
    ]
    for p in _vs_script_search:
        if Path(p).is_file():
            vs_lib_path = p
            break

    # --- Step 2: Glob search on known lib dirs ---
    if not vs_lib_path:
        for lib_dir in ("/usr/lib", "/usr/lib64", "/usr/local/lib",
                        "/usr/lib/x86_64-linux-gnu"):
            d = Path(lib_dir)
            if d.is_dir():
                matches = list(d.glob("libvapoursynth-script.so*"))
                # Prefer unversioned .so over .so.0 (dev symlink)
                for m in sorted(matches, key=lambda p: p.name):
                    vs_lib_path = str(m)
                    break
                if vs_lib_path:
                    break

    # --- Step 3: ldconfig -p ---
    if not vs_lib_path:
        try:
            res = subprocess.run(
                ["ldconfig", "-p"], capture_output=True, text=True, timeout=5,
            )
            for line in res.stdout.splitlines():
                if "libvapoursynth-script" in line or "libvapoursynth_script" in line:
                    parts = line.split("=>")
                    if len(parts) >= 2:
                        vs_lib_path = parts[1].strip().split()[0]
                        break
        except (OSError, subprocess.SubprocessError):
            pass

    # --- Step 4: ctypes.util.find_library ---
    if not vs_lib_path:
        try:
            for name in ("vapoursynth-script", "vapoursynth_script"):
                found = ctypes.util.find_library(name)
                if found:
                    vs_lib_path = found
                    break
        except (OSError, subprocess.SubprocessError):
            pass

    # --- Step 5: Distro-specific package file listing ---
    if not vs_lib_path:
        pkg_query = {
            "arch":   ["pacman", "-Ql", "vapoursynth"],
            "debian": ["dpkg", "-L", "vapoursynth"],
            "redhat": ["rpm", "-ql", "vapoursynth"],
            "suse":   ["rpm", "-ql", "vapoursynth"],
        }
        query_cmd = pkg_query.get(distro.family)
        if query_cmd:
            try:
                res = subprocess.run(
                    query_cmd, capture_output=True, text=True, timeout=10,
                )
                for line in res.stdout.splitlines():
                    line = line.strip()
                    # Skip directory entries and grab .so files
                    if "libvapoursynth-script" in line and line.endswith(".so"):
                        vs_lib_path = line
                        break
                    if "libvapoursynth-script" in line and ".so." in line and not vs_lib_path:
                        vs_lib_path = line  # versioned .so as fallback
            except (OSError, subprocess.SubprocessError):
                pass

    # --- Step 6: dlopen smoke test (diagnostic only, NOT a gate) ---
    # We do NOT gate on dlopen success.  The library's constructor may call
    # Py_Initialize() which conflicts with our Python subprocess, causing a
    # silent segfault.  av1an loads this library in its own fresh Rust process
    # where no Python is running — so it works there even if our probe crashes.
    # We only use dlopen to produce an optional warning.
    vs_dlopen_warning = ""
    if vs_lib_path:
        try:
            _escaped = vs_lib_path.replace("'", "\\'")
            probe_code = (
                "import ctypes; "
                f"try: h = ctypes.CDLL('{_escaped}'); print('LOAD_OK') "
                f"except OSError as e: print(f'LOAD_FAIL|{{e}}') "
                f"except Exception as e: print(f'LOAD_OTHER|{{e}}') "
            )
            res = subprocess.run(
                [sys.executable, "-c", probe_code],
                capture_output=True, text=True, timeout=10,
            )
            out = res.stdout.strip()
            if out == "LOAD_OK":
                vs_ok = True
            elif out:
                vs_dlopen_warning = f"dlopen test failed: {out}"
                vs_ok = True  # file exists — let av1an try in its own process
            else:
                # subprocess produced no output — likely segfault in library
                # constructor (Py_Initialize conflict). File still exists.
                vs_dlopen_warning = "dlopen test produced no output (likely segfault in library constructor — not a problem for av1an)"
                vs_ok = True
        except subprocess.TimeoutExpired:
            vs_dlopen_warning = "dlopen test timed out (library may have hanging constructor)"
            vs_ok = True
        except (OSError, subprocess.SubprocessError) as e:
            vs_dlopen_warning = f"dlopen probe error: {e}"
            vs_ok = True

    # Final gate: library file was found on disk
    if vs_lib_path and not vs_ok:
        vs_ok = True  # file found on disk is sufficient

    if vs_ok:
        vs_detail = vs_lib_path or "found"
        # Try to get VapourSynth version from the core lib for diagnostics
        try:
            ver_probe = (
                "import ctypes, ctypes.util; "
                "_lib = ctypes.util.find_library('vapoursynth'); "
                "if not _lib: "
                "  import subprocess as _sp; "
                "  _r = _sp.run(['ldconfig','-p'], capture_output=True, text=True, timeout=5); "
                "  _m = [l.split('=>')[1].strip().split()[0] for l in _r.stdout.splitlines() "
                "       if 'libvapoursynth.so.' in l and 'script' not in l]; "
                "  _lib = _m[0] if _m else None; "
                "if _lib: "
                "  try: "
                "    _h = ctypes.CDLL(_lib); "
                "    _fn = _h.vapoursynth_version; "
                "    _fn.restype = ctypes.c_int; "
                "    print(_fn()) "
                "  except: pass "
            )
            res = subprocess.run(
                [sys.executable, "-c", ver_probe],
                capture_output=True, text=True, timeout=10,
            )
            ver_out = res.stdout.strip()
            if ver_out and ver_out.isdigit() and int(ver_out) > 0:
                vs_ver_str = f"R{ver_out}"
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        if not vs_detail:
            vs_detail = "libvapoursynth-script.so not found (checked filesystem, ldconfig, and package manager)"

    deps["vapoursynth"] = vs_ok
    if not vs_ok:
        # Determine which package(s) to suggest.
        # Most distros bundle VSScript into the main 'vapoursynth' package,
        # but some split it (Debian/Ubuntu: libvapoursynth-script-dev).
        # Use the dedicated vsscript_pkg field if set, else fall back to dep_pkgs.
        if distro.vsscript_pkg:
            missing_pkgs.append(distro.vsscript_pkg)
        elif "vapoursynth" in distro.dep_pkgs:
            missing_pkgs.append(distro.dep_pkgs["vapoursynth"])
        deps["vs_detail"] = False  # extra key for the diagnostic message
    else:
        deps["vs_detail"] = True

    # --- Encoder binaries (av1an invokes these directly, not via ffmpeg) ---
    for enc_key, binary_names in distro.encoder_binaries.items():
        found = False
        for bin_name in binary_names:
            if _find_binary(bin_name, distro) is not None:
                found = True
                break
        deps[enc_key] = found
        if not found:
            # Map encoder key to dep_pkgs key
            dep_key_map = {"svt_av1": "svt-av1", "vpx": "vpx", "x265": "x265"}
            dep_key = dep_key_map.get(enc_key, enc_key)
            if dep_key in distro.dep_pkgs:
                pkg_name = distro.dep_pkgs[dep_key]
                if pkg_name not in missing_pkgs:
                    missing_pkgs.append(pkg_name)

    # --- ffprobe (needed for input file validation) ---
    # Already checked in probe_environment() for the main binary, but let's
    # make sure the dep dict reflects it for consistency.
    # (ffprobe_path is set separately in probe_environment)

    return deps, missing_pkgs, vs_detail, vs_ver_str, vs_dlopen_warning


def probe_environment() -> EnvProbe:
    """
    Distro-aware binary detection + av1an flag compatibility probe +
    ffmpeg library availability check.
    """
    distro = detect_distro()
    result = EnvProbe(distro=distro)
    result.cpu = detect_cpu_topology()
    cpu = result.cpu

    result.warnings.append(f"Detected distro: {distro.name} (family={distro.family}, v{distro.version_id})")
    result.warnings.append(
        f"CPU: {cpu.model_name} — {cpu.physical_cores} physical cores x {cpu.threads_per_core} threads = {cpu.logical_threads} logical"
    )

    # --- Binary detection (distro-aware path search) ---
    for name, attr in [("av1an", "av1an_path"), ("ffmpeg", "ffmpeg_path"), ("ffprobe", "ffprobe_path")]:
        path = _find_binary(name, distro)
        if path is None:
            result.errors.append(f"Missing binary: {name}")
        else:
            setattr(result, attr, path)

    # --- Install hint for missing binaries ---
    if result.install_hint:
        result.warnings.append(f"Install command: {result.install_hint}")

    # --- FFmpeg version + library probe ---
    if result.ffmpeg_path:
        result.ffmpeg_version = _probe_ffmpeg_version(result.ffmpeg_path)
        if result.ffmpeg_version:
            result.warnings.append(f"FFmpeg version: {result.ffmpeg_version}")
        result.ffmpeg_libs = _probe_ffmpeg_libs(result.ffmpeg_path)

        # v4.6.0: GPU/NVENC probe — compiled-in check + live encode smoke
        # test. EncoderWorker gates the GPU path on env.gpu.functional;
        # this warning block surfaces the result (and the fix when the
        # driver is too old for the ffmpeg build's NVENC API).
        result.gpu = _probe_gpu(result.ffmpeg_path)
        gpu = result.gpu
        if gpu.has_gpu:
            result.warnings.append(
                f"GPU: {gpu.name or 'NVIDIA'} — NVENC ready: "
                f"{', '.join(gpu.usable_encoders)} (engine: Auto will use the GPU)"
            )
        elif gpu.encoders and any(gpu.encoders.values()):
            present = [e for e in _NVENC_ENCODER_NAMES if gpu.encoders.get(e)]
            detail = gpu.first_failure_detail
            result.warnings.append(
                f"GPU: NVENC encoder(s) {', '.join(present)} present in ffmpeg "
                f"but NOT usable — {detail or 'smoke test failed'}. "
                f"Auto engine will fall back to CPU."
            )
            if "API version" in detail or "minimum required Nvidia driver" in detail:
                result.warnings.append(
                    "  FIX: update the NVIDIA driver (the ffmpeg build's NVENC "
                    "API is newer than the installed driver supports), or use "
                    "an ffmpeg build matching the installed driver."
                )
        else:
            result.warnings.append(
                "GPU: no hardware encoder in this ffmpeg build — CPU encoding."
            )

        # Warn about missing AUDIO libs (video codecs are handled by av1an's own
        # encoder binaries — ffmpeg's video encoder list is irrelevant)
        audio_lib_warnings = {
            "Opus": "libopus",
            "Vorbis": "libvorbis",
            "FLAC": "flac",
        }
        for codec_label, lib_name in audio_lib_warnings.items():
            if not result.ffmpeg_libs.get(lib_name, False):
                result.warnings.append(f"FFmpeg missing encoder: {lib_name} ({codec_label} audio will not work)")
        # v4.9.0: Theora is a VIDEO codec in the same ffmpeg-only boat —
        # surface its absence at probe time instead of at encode time.
        if not result.ffmpeg_libs.get("libtheora", False):
            result.warnings.append(
                "FFmpeg missing encoder: libtheora (OGV/Theora output will not work)"
            )

    # --- Av1an version ---
    if result.av1an_path:
        result.av1an_version = _probe_av1an_version(result.av1an_path)
        if result.av1an_version:
            result.warnings.append(f"av1an version: {result.av1an_version}")

    # --- Av1an flag compatibility probe ---
    if result.av1an_path:
        try:
            help_out = subprocess.run(
                [result.av1an_path, "--help"],
                capture_output=True, text=True, timeout=15,
            ).stdout
            result.av1an_flags = {
                "worker": "--workers" if "--workers" in help_out else "-w",
                "video_params": "--video-params" if "--video-params" in help_out else "-v",
                "audio_params": "--audio-params" if "--audio-params" in help_out else "-a",
            }

            # Detect which encoder names this av1an build actually accepts.
            # Substring matching on --help is unreliable (e.g. "svt" appears in
            # descriptions but the real name may be "svtav1" or "svt_av1").
            # Instead, pass a bogus encoder name and parse the clap error which
            # lists all valid values.
            svt_name = _detect_av1an_svt_encoder(result.av1an_path)
            if svt_name:
                result.av1an_flags["svt_name"] = svt_name
                result.warnings.append(f"av1an SVT-AV1 encoder name: '{svt_name}'")
            else:
                # Absolute fallback — should rarely be needed
                result.av1an_flags["svt_name"] = "svt_av1"
                result.warnings.append("av1an SVT-AV1 encoder name: 'svt_av1' (fallback, not auto-detected)")

            # Check for chunk-method availability (differs by av1an version/distro)
            if "--chunk-method" in help_out:
                result.av1an_flags["has_chunk_method"] = True

            # Check for --temp flag (lets us relocate av1an work dir out of user folders)
            if "--temp" in help_out:
                result.av1an_flags["has_temp"] = True
                result.av1an_flags["temp_flag"] = "--temp"
            elif "-T" in help_out:
                result.av1an_flags["has_temp"] = True
                result.av1an_flags["temp_flag"] = "-T"

            # Check for -s/segments flag (newer av1an)
            if "-s" in help_out or "--scenes" in help_out:
                result.av1an_flags["has_scenes"] = True

            # Detect concat method: prefer mkvmerge, fall back to ffmpeg
            if shutil.which("mkvmerge"):
                result.av1an_flags["concat_method"] = "mkvmerge"
            else:
                result.av1an_flags["concat_method"] = "ffmpeg"

            # v4.0.0: Probe VapourSynth source plugins. When NONE of the
            # source plugins (lsmash, ffms2, bestsource, dgdecnv) are
            # installed, av1an falls back to the Hybrid chunk method —
            # which fails on phone-recorded MP4s with sparse keyframes
            # (the "works up until near the end, never saves chunks into
            # a full file" bug). Pre-setting chunk_method_override="select"
            # avoids the wasted first-attempt + retry on every file.
            #
            # The select method uses VapourSynth's select() filter to
            # extract frames one-by-one — slower than ffms2/bestsource
            # but reliable for any file VapourSynth can open.
            vs_plugins = _probe_vs_source_plugins()
            result.av1an_flags["vs_plugins"] = vs_plugins
            if vs_plugins:
                result.warnings.append(
                    f"VapourSynth source plugins: {', '.join(vs_plugins)} "
                    f"— av1an will auto-select a fast chunk method"
                )
            else:
                result.warnings.append(
                    "VapourSynth source plugins: NONE found — "
                    "forcing --chunk-method select (reliable but slower). "
                    "Install vapoursynth-{lsmash,ffms2,bestsource} for faster "
                    "chunk-parallel encoding."
                )
                result.av1an_flags["chunk_method_override"] = "select"

            # v4.6.0: ffmpeg ≥ 7 removed the -vsync option that av1an's
            # segment/hybrid chunk extraction passes to ffmpeg. On those
            # systems every segment-based chunk dies immediately with
            # "Unrecognized option 'vsync'." — the y4m pipe breaks and
            # each chunk fails 3x. The select override above already
            # avoids those methods when no plugins are installed; this
            # warning tells plugin-less users on new ffmpeg WHY av1an is
            # stuck on slow select.
            if not vs_plugins and result.ffmpeg_version:
                try:
                    ffmpeg_major = int(
                        re.match(r"[nN]?(\d+)", result.ffmpeg_version).group(1)
                    )
                except (AttributeError, ValueError):
                    ffmpeg_major = 0
                if ffmpeg_major >= 7:
                    result.warnings.append(
                        "av1an note: ffmpeg ≥ 7 removed the -vsync option av1an's "
                        "segment/hybrid chunk methods use — those methods fail "
                        "with \"Unrecognized option 'vsync'\". Chunking stays on "
                        "'select'. Install a VapourSynth source plugin "
                        "(bestsource/ffms2/lsmash) to escape slow select, or use "
                        "the default ffmpeg-only path."
                    )

        except (OSError, subprocess.SubprocessError) as e:
            result.errors.append(f"av1an probe failed: {e}")

    # --- Distro-specific notes ---
    if distro.notes:
        result.warnings.append(f"Distro note: {distro.notes}")

    # --- Runtime dependency probe (vapoursynth, encoder binaries) ---
    if result.av1an_path:
        deps, missing_pkgs, vs_detail, vs_ver, vs_dlopen_warn = _probe_runtime_deps(distro)
        result.runtime_deps = deps
        result.missing_dep_pkgs = missing_pkgs
        if deps.get("vapoursynth"):
            result.vs_version = vs_ver
            result.vs_script_lib = vs_detail

        # Log VapourSynth/VSScript with extra detail
        vs_status = "OK" if deps.get("vapoursynth") else "MISSING"
        result.warnings.append(f"Dependency: vapoursynth (VSScript API) = {vs_status}")
        if deps.get("vapoursynth"):
            # vs_detail is the library path on success
            result.warnings.append(f"  VSScript lib: {vs_detail}")
            if vs_dlopen_warn:
                result.warnings.append(f"  dlopen note: {vs_dlopen_warn}")
        else:
            # vs_detail is the failure reason
            result.warnings.append(f"  Reason: {vs_detail}")

        # Log encoder binary deps (skip vs_detail key)
        for dep_name, present in deps.items():
            if dep_name in ("vapoursynth", "vs_detail"):
                continue
            status = "OK" if present else "MISSING"
            result.warnings.append(f"Dependency: {dep_name} = {status}")

        if missing_pkgs:
            hint = result.dep_install_hint
            result.errors.append(
                f"Missing runtime dependencies: {', '.join(missing_pkgs)}"
            )
            if hint:
                result.errors.append(f"  FIX: {hint}")

    return result



def _detect_av1an_svt_encoder(av1an_bin: str) -> str | None:
    """Determine the exact encoder name av1an accepts for SVT-AV1.

    Strategy (in order):
      1. Run ``av1an --encoder __PROBE__`` and parse clap's error for
         ``[possible values: ...]``.
      2. Parse ``--help`` for ``[default: <name>]`` next to ``--encoder``.
      3. Regex fallback on the error output.
    """
    try:
        # --- Method 1: clap error with possible values ---
        res = subprocess.run(
            [av1an_bin, "--encoder", "__PROBE_TEST__"],
            capture_output=True, text=True, timeout=10,
        )
        stderr = res.stderr or ""
        stdout = res.stdout or ""
        combined = stderr + stdout

        m = re.search(r"\[possible values:\s*([^\]]+)\]", combined)
        if m:
            values = [v.strip().rstrip(',') for v in m.group(1).split()]
            for v in values:
                if "svt" in v.lower():
                    return v

        # --- Method 2: parse --help for encoder default value ---
        help_res = subprocess.run(
            [av1an_bin, "--help"],
            capture_output=True, text=True, timeout=10,
        )
        help_text = (help_res.stdout or "") + (help_res.stderr or "")
        # Look for pattern: --encoder <ENCODER> ... [default: svt-av1]
        m2 = re.search(
            r"--encoder\s+<ENCODER>.*?\[default:\s*(\S+?)\]",
            help_text, re.DOTALL,
        )
        if m2:
            return m2.group(1)

        # --- Method 3: regex fallback on the error output ---
        for line in combined.splitlines():
            for token in re.findall(r"\bsvt[a-z_-]*av1[a-z_-]*\b", line, re.IGNORECASE):
                return token
            for token in re.findall(r"\bsvtav1\b", line, re.IGNORECASE):
                return token

        return None
    except (OSError, subprocess.SubprocessError):
        return None


def _env_prepend_path(var: str, value: str, env: dict[str, str]) -> None:
    """Prepend *value* to a colon-joined env var, component-wise.

    A substring ``in`` check false-positives when an existing entry merely
    CONTAINS the new path (``/opt/home/u/.local/lib64`` contains
    ``/home/u/.local/lib``), silently skipping the prepend and shadowing
    the freshly built stack.
    """
    parts = [p for p in env.get(var, "").split(":") if p]
    if value in parts:
        return
    env[var] = ":".join([value] + parts)


def _av1an_env() -> dict[str, str]:
    """Build an env dict for subprocess that includes ~/.local/lib in LD_LIBRARY_PATH.

    When VapourSynth is built from git and installed to ~/.local/, the linker
    won't find libvapoursynth-script.so unless LD_LIBRARY_PATH points there.
    This function ensures every av1an invocation inherits that path.

    v4.7.1: the git VS stack is self-contained in the python user
    site-packages (module + libs + BestSource plugin), so the runtime env
    also gets that dir on LD_LIBRARY_PATH and the user site on PYTHONPATH —
    otherwise av1an loads the system VS and never sees the fresh stack.
    """
    env = os.environ.copy()
    _env_prepend_path(
        "LD_LIBRARY_PATH", str(Path.home() / ".local" / "lib"), env)
    try:
        user_site = Path(site.getusersitepackages())
        vs_dir = user_site / "vapoursynth"
        if vs_dir.is_dir() and (vs_dir / "libvsscript.so").exists():
            _env_prepend_path("LD_LIBRARY_PATH", str(vs_dir), env)
            _env_prepend_path("PYTHONPATH", str(user_site), env)
    except (AttributeError, OSError):
        pass
    return env


# v4.0.0: VapourSynth source plugin probe. Returns a list of available
# plugin names (e.g. ["lsmash", "ffms2", "bestsource"]). When the list
# is empty, av1an falls back to the Hybrid chunk method — which fails
# on phone-recorded MP4s with sparse keyframes. The caller uses this
# to decide whether to pre-set chunk_method_override="select".
_VS_PLUGIN_PROBE_PATHS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # (plugin_name, candidate .so filenames)
    # lsmash: imported as `havsfmt` / `lsmas` in VS; .so is libvslsmashsource.so
    ("lsmash",     ("libvslsmashsource.so",)),
    # ffms2: imported as `ffms2` in VS; .so is libffms2.so (sometimes libvffms2.so)
    ("ffms2",      ("libffms2.so", "libvffms2.so")),
    # bestsource: imported as `bestsource` / `bs` in VS
    ("bestsource", ("libbestsource.so", "libvsbestsource.so")),
    # dgdecnv: NVIDIA hardware-accelerated decoder
    ("dgdecnv",    ("libdgdecnv.so",)),
    # INDEXERS ONLY. vszip (resize/format) was listed here once — it
    # cannot index sources, so counting it made the probe report "fast
    # chunk method available" on boxes where av1an still had to fall
    # back to Hybrid (and fail) — the exact failure the probe exists to
    # prevent.
)


def _probe_vs_source_plugins() -> list[str]:
    """Probe for VapourSynth source plugins in standard locations.

    Searches (in order):
      1. ``$XDG_DATA_HOME/vapoursynth/`` (or ``~/.local/share/vapoursynth/``)
      2. ``~/.local/lib/vapoursynth/`` (user-installed plugins from source)
      3. ``/usr/lib/vapoursynth/`` (distro-installed plugins)
      4. ``/usr/local/lib/vapoursynth/`` (manually installed)
      5. ``/usr/lib/x86_64-linux-gnu/vapoursynth/`` (Debian multiarch)

    Returns a sorted list of available plugin names. Empty list = no
    source plugins found, which means av1an will fall back to Hybrid
    chunk method and likely fail on phone-recorded MP4s.

    Pure-stdlib (no vapoursynth Python bindings required). Best-effort:
    if a plugin is installed but not in these paths, this probe will
    miss it — but the av1an runtime will still detect it, and the
    v4.0.0 retry in _encode_one will still switch to select on first
    failure.
    """
    search_dirs: list[Path] = []
    xdg_data = os.environ.get("XDG_DATA_HOME", "")
    if xdg_data:
        search_dirs.append(Path(xdg_data) / "vapoursynth")
    else:
        search_dirs.append(Path.home() / ".local" / "share" / "vapoursynth")
    search_dirs.append(Path.home() / ".local" / "lib" / "vapoursynth")
    search_dirs.append(Path("/usr/lib/vapoursynth"))
    search_dirs.append(Path("/usr/local/lib/vapoursynth"))
    search_dirs.append(Path("/usr/lib/x86_64-linux-gnu/vapoursynth"))
    # v4.7.1: the git-built VapourSynth stack installs its plugins into
    # the python site-packages tree (module + libs + plugins/ are one
    # self-contained unit). Probe those dirs too.
    try:
        search_dirs.append(Path(site.getusersitepackages()) / "vapoursynth" / "plugins")
    except (AttributeError, OSError):
        pass
    try:
        for d in site.getsitepackages():
            search_dirs.append(Path(d) / "vapoursynth" / "plugins")
    except (AttributeError, OSError):
        pass

    found: set[str] = set()
    for d in search_dirs:
        if not d.is_dir():
            continue
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file():
                continue
            name_lower = entry.name.lower()
            for plugin_name, so_names in _VS_PLUGIN_PROBE_PATHS:
                for so_name in so_names:
                    if so_name in name_lower:
                        found.add(plugin_name)
                        break

    return sorted(found)


def _av1an_vsscript_smoke_test(
    av1an_bin: str,
    ffmpeg_bin: str,
    av1an_flags: dict,
    svt_name: str = "svt_av1",
    timeout: int = 30,
) -> tuple[bool, str]:
    """Pre-flight test: create a tiny video and try to run av1an on it.

    This catches 'Failed to get VSScript API' panics BEFORE the real queue
    starts.  File-existence checks for libvapoursynth-script.so pass even
    when the ABI is incompatible (av1an's Rust vapoursynth crate built
    against a different VS version).  Only actually invoking av1an reveals
    the mismatch.

    Returns (ok, detail_message).
      ok=True   -> av1an initialized VSScript successfully.
      ok=False  -> av1an panicked or failed; detail_message explains why.
    """

    with tempfile.TemporaryDirectory(prefix="av1an_smoke_") as tmpdir:
        test_in = Path(tmpdir) / "test_smoke.mkv"
        test_out = Path(tmpdir) / "test_smoke_out.mkv"

        # Create a 1-second 64x64 black video (video-only is enough to
        # trigger VSScript init in av1an — no audio needed).
        gen_cmd = [
            ffmpeg_bin,
            "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1:r=24",
            "-t", "1", "-pix_fmt", "yuv420p", "-an", "-y", str(test_in),
        ]
        try:
            res = subprocess.run(gen_cmd, capture_output=True, text=True, timeout=15)
            if res.returncode != 0:
                return False, f"ffmpeg test-video failed (rc={res.returncode}): {(res.stderr or '')[-200:]}"
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"Could not generate smoke test video: {e}"

        if not test_in.exists():
            return False, "Smoke test video was not created by ffmpeg"

        # Build minimal av1an command
        worker_flag = av1an_flags.get("worker", "--workers")
        vparams_flag = av1an_flags.get("video_params", "--video-params")
        cmd = [
            av1an_bin,
            "-i", str(test_in),
            worker_flag, "1",
            "--encoder", svt_name,
            vparams_flag, "--preset 8 --crf 40 --keyint 240",
            "-o", str(test_out),
        ]

        # Use chunk-method select if available (triggers VSScript init)
        if av1an_flags.get("has_chunk_method"):
            cmd.extend(["--chunk-method", "select"])

        # SEI CERT ERR01-C: catch only the specific exception types we
        # expect from subprocess.run; never swallow unrelated failures.
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                env=_av1an_env())
        except subprocess.TimeoutExpired:
            # Timeout is a real failure — av1an is hanging. Do NOT mask it.
            return False, f"SMOKE_TIMEOUT: av1an smoke test exceeded {timeout}s — likely hung in VSScript init or encoder spawn"
        except FileNotFoundError as e:
            return False, f"SMOKE_BIN_MISSING: {e}"
        except OSError as e:
            return False, f"SMOKE_OS_ERROR: {e}"

        stderr = res.stderr or ""
        stdout = res.stdout or ""

        # Success requires BOTH rc==0 AND the output file actually exists.
        # The previous code returned True on any non-VSScript failure, which
        # masked real bugs (missing encoder binary, concat failure, etc.)
        # and led to "chunks but never saves a file" symptoms in production.
        if res.returncode == 0 and test_out.exists():
            test_out.unlink(missing_ok=True)
            return True, "av1an VSScript init OK"

        # Classify the known failure modes by inspecting stderr.
        if "Failed to get VSScript API" in stderr:
            return False, "VSScript_API_INCOMPAT"

        if "invalid value" in stderr and "--encoder" in stderr:
            return False, f"INVALID_ENCODER: {stderr[-200:]}"

        if "No usable encoder found" in stderr:
            return False, f"ENCODER_BIN_MISSING: {stderr[-300:]}"

        # Unknown failure — return False so the caller can offer ffmpeg
        # fallback or rebuild. Include the FULL stderr (not just the tail)
        # so the user can see the actual error and the diagnostic patterns
        # below can match on it.
        combined = (stderr + "\n--- stdout ---\n" + stdout)[-1500:]
        return False, f"SMOKE_FAIL(rc={res.returncode}): {combined}"

# ════════════════════════════════════════════════════════════════════════════
# ═══ hybrid_scheduler ═══
# ════════════════════════════════════════════════════════════════════════════
"""Hybrid GPU+CPU batch scheduler (v4.7.0).

Splits a transcode queue between two concurrent lanes so the NVENC
engine and the CPU encoders work at the same time instead of leaving
28 Xeon threads idle while the GPU encode runs:

  - GPU lane: files encoded via the functional NVENC encoder
    (hevc_nvenc / av1_nvenc) through the single-pass ffmpeg path.
  - CPU lane: the remaining files through the family's software encoder
    (libx265 / libsvtav1 / libvpx) or av1an chunk-parallel if the user
    opted in — so "all three" (NVENC + software + chunk-parallel) run
    side by side when av1an is enabled.

Pure planning logic — no Qt, no I/O beyond the caller-provided file
sizes. The UI turns a HybridPlan into two EncoderWorker instances.

Scope note: lanes split FILES, never one file across encoders. Splitting
a single file between hevc_nvenc and libx265 chunks would produce
visibly inconsistent quality between scenes, and av1an cannot drive
NVENC at all (it spawns encoder CLI binaries only).
"""



# NVENC HEVC on a Pascal card runs several times faster than x265
# "faster" on 28 Xeon threads. Used only for load ESTIMATION (which lane
# gets the next file) — a wrong guess just skews the split slightly.
GPU_SPEED_RATIO_DEFAULT = 8

# Threads held back from the CPU lane so the GPU lane's decode / scale /
# mux processes stay responsive. The NVENC encode itself runs on the GPU
# silicon; the CPU side of a nvenc job is light.
HYBRID_CPU_RESERVE_THREADS = 2


@dataclass
class HybridPlan:
    """Result of planning a hybrid (GPU + CPU) queue split."""

    gpu_files: list[Path] = field(default_factory=list)
    cpu_files: list[Path] = field(default_factory=list)
    gpu_encoder: str = ""                 # e.g. "hevc_nvenc"
    cpu_budget_threads: int = 1           # CPU lane thread budget (logical - reserve)
    gpu_speed_ratio: int = GPU_SPEED_RATIO_DEFAULT

    @property
    def total_files(self) -> int:
        return len(self.gpu_files) + len(self.cpu_files)


def plan_hybrid(
    files: list[Path],
    gpu_encoder: str | None,
    gpu_functional: bool,
    logical_threads: int,
    sizes: dict[Path, int] | None = None,
    gpu_speed_ratio: int = GPU_SPEED_RATIO_DEFAULT,
    cpu_reserve: int = HYBRID_CPU_RESERVE_THREADS,
) -> HybridPlan | None:
    """Split *files* between the GPU and CPU lanes, or return None when a
    hybrid split cannot apply.

    Returns None when:
      - the codec family has no GPU encoder, or the live GPU probe failed
        (caller should fall back to a plain CPU queue), or
      - *files* is empty.

    Assignment is LPT (longest-processing-time first): files are sorted
    by size descending and each goes to the lane with the lower
    estimated load, where the GPU lane's per-file cost is size /
    gpu_speed_ratio. Both lanes then finish at roughly the same time.

    *sizes* maps files to byte sizes; missing entries fall back to the
    mean of the known sizes (or 10 MB when nothing is known) so a single
    unreadable file cannot skew the whole split.
    """
    if not gpu_encoder or not gpu_functional or not files:
        return None

    sizes = sizes or {}
    known = [s for s in sizes.values() if s]
    avg = sum(known) // len(known) if known else 10_000_000

    def size_of(f: Path) -> int:
        return sizes.get(f) or avg

    ratio = max(1, int(gpu_speed_ratio))
    gpu_files: list[Path] = []
    cpu_files: list[Path] = []
    gpu_load = 0.0
    cpu_load = 0.0

    for f in sorted(files, key=size_of, reverse=True):
        s = size_of(f)
        gpu_est = gpu_load + s / ratio
        cpu_est = cpu_load + s
        # Tie goes to the GPU lane — it finishes the file sooner and the
        # CPU lane keeps its current file longer.
        if gpu_est <= cpu_est:
            gpu_files.append(f)
            gpu_load = gpu_est
        else:
            cpu_files.append(f)
            cpu_load = cpu_est

    return HybridPlan(
        gpu_files=gpu_files,
        cpu_files=cpu_files,
        gpu_encoder=gpu_encoder,
        cpu_budget_threads=max(1, int(logical_threads) - cpu_reserve),
        gpu_speed_ratio=ratio,
    )

# ════════════════════════════════════════════════════════════════════════════
# ═══ encoder_worker ═══
# ════════════════════════════════════════════════════════════════════════════
"""EncoderWorker (QThread) — the per-file encode pipeline.

v3-05 split the former 515-line ``run()`` into five single-
responsibility methods (``run`` / ``_process_one_file`` /
``_validate_file`` / ``_prepare_input`` / ``_encode_one`` /
``_verify_and_finalize``). v3-07 added the STOP-button interrupt
(Popen + start_new_session + SIGTERM/SIGKILL on the process group).

Depends on:
  - ``codec_profiles``  — VideoCodecProfile, AudioProfile,
    ContainerProfile, ResolutionProfile, FFMPEG_LIB_KEY_MAP,
    ffmpeg_lib_key_for.
  - ``env_probe``       — EnvProbe (type), _av1an_env.
  - ``ffprobe_utils``   — ffprobe_validate, ffprobe_duration,
    _verify_output_resolution, _identify_file_type.
  - ``temp_manager``    — _temp_path_for, _worker_temp_dir.

"""




# ──────────────────────────────────────────────
#  ENCODER WORKER (QThread, from PySide6 ver, extended)
# ──────────────────────────────────────────────

def scan_input_files(in_dir: Path, extensions: set[str],
                     exclude_dir: Path | None = None) -> list[Path]:
    """Collect the transcodable files under *in_dir* (v4.7.0).

    Used by ``EncoderWorker.run()`` for the default whole-directory scan
    AND by the hybrid scheduler's pre-scan, which must partition the
    queue BEFORE the per-lane workers are constructed. Excludes leftover
    pre-scale intermediates from previous failed runs.

    *exclude_dir* (the queue's out_dir) keeps the scan from feeding this
    app's own outputs back in: a nested out_dir (in=/videos,
    out=/videos/av1) otherwise re-encodes every ``*_archived.mkv`` the
    previous run produced — and with delete-source on, eats the archive
    generation by generation.
    """
    exclude_resolved = exclude_dir.resolve() if exclude_dir is not None else None
    results: list[Path] = []
    for f in in_dir.rglob("*"):
        if not f.is_file():
            continue
        if f.suffix.lower() not in extensions:
            continue
        if f.name.endswith(".scaled_tmp.mkv"):
            continue
        if exclude_resolved is not None:
            try:
                f.resolve().relative_to(exclude_resolved)
                continue  # inside the output tree — not a source
            except ValueError:
                pass
        results.append(f)
    return sorted(results)


def selected_gpu_profile(env):
    """v4.8.0: the active GpuProfile — the UI's dropdown selection
    (env.av1an_flags["gpu_profile"]) when set, else the auto-matched
    profile from the probe (env.gpu.profile_key). None when neither."""
    flags = getattr(env, "av1an_flags", None) or {}
    key = flags.get("gpu_profile")
    if key and key != "auto":
        profile = gpu_profile_by_key(key)
        if profile is not None:
            return profile
    gpu_info = getattr(env, "gpu", None)
    if gpu_info is not None and getattr(gpu_info, "profile_key", ""):
        return gpu_profile_by_key(gpu_info.profile_key)
    return None


def resolve_gpu_encoder(engine: str, video_codec, env):
    """Decide whether this encode runs on the GPU.

    Returns ``(encoder_name, api)`` when the GPU path should be used —
    e.g. ``("hevc_nvenc", "nvenc")`` or ``("hevc_vaapi", "vaapi")`` — or
    ``(None, None)`` for the CPU path.

    Rules:
      - ``engine == "cpu"``              → always CPU (user forced CPU).
      - selected/matched GPU profile has
        no encoder for the codec family  → CPU (e.g. AV1 on Pascal,
                                          VP9 without VAAPI).
      - ``engine`` auto/gpu AND the
        functional probe passed for
        that encoder                     → the encoder.

    The gate is ``env.gpu.functional`` — a live encode test run by the
    env probe — NOT the compiled-in ``ffmpeg -encoders`` list, because a
    ffmpeg build can advertise a hardware encoder the installed driver
    is too old to open. Pure function; no I/O. Safe to call from the UI
    thread for a pre-flight status line.
    """
    if engine not in ("auto", "gpu"):
        return (None, None)
    profile = selected_gpu_profile(env)
    if profile is not None:
        family = getattr(video_codec, "gpu_family", "") or ""
        gpu_enc = profile.encoders.get(family)
        api = profile.api
    else:
        # No GPU profile context (older callers / no probe data): fall
        # back to the profile's NVENC encoder.
        gpu_enc = getattr(video_codec, "gpu_encoder", "") or ""
        api = "nvenc" if gpu_enc else None
    if not gpu_enc:
        return (None, None)
    gpu_info = getattr(env, "gpu", None)
    if gpu_info is not None and gpu_info.functional.get(gpu_enc, False):
        return (gpu_enc, api)
    return (None, None)


class EncoderWorker(QThread):
    log_msg       = Signal(str)
    progress_msg  = Signal(str, int, int)   # (filename, current, total)
    finished_queue = Signal(int, int)        # (success_count, fail_count)

    # v4.4.3/v4.6.0: class-level defaults for attributes normally set in
    # __init__. The mocked test suite builds workers via ``__new__``
    # (bypassing __init__) and calls non-Qt methods directly; without
    # these defaults those instances crash with AttributeError on
    # ``verbose`` / ``_current_total`` (the "AttributeError: no attribute
    # 'verbose'" class of bugs from the v4.4.3 changelog). Instance
    # assignment in __init__ shadows these harmlessly.
    verbose = False
    _current_idx = 0
    _current_total = 0
    _current_filename = ""
    # v4.13.0: same contract for the resume/progress/failure-summary
    # state (immutable defaults are class-safe; the mutable _fail_records
    # list is created lazily in _fail instead of shared here).
    _progress_total_seconds = None
    _progress_base_seconds = 0.0
    _active_resume_dir = None
    _current_scale_filter = ""
    resumable = True
    resume_segment_seconds = 600
    # Distinguishes the consecutive-failure auto-abort from a user STOP:
    # both set _stop, but the queue banner must not claim the user asked
    # for an abort the guard triggered on its own.
    _aborted_by_failures = False
    # Per-file ffprobe JSON cache (created lazily — never a class-level
    # mutable): the pre-scan, pre-flight validation and _validate_file
    # all probe the same file before any encoding starts; one subprocess
    # per file per (path, mtime), not three.
    _ffprobe_cache = None
    # Default so __new__-built (test) workers calling _validate_file
    # without a prior run() don't AttributeError — run() rebinds a
    # fresh dict per queue, so this default is never mutated in place.
    _file_res_map: dict = {}

    def __init__(
        self,
        in_dir: Path,
        out_dir: Path,
        video_codec: VideoCodecProfile,
        audio_profile: AudioProfile,
        container: ContainerProfile,
        crf: int,
        preset_label: str,
        delete_source: bool,
        env: EnvProbe,
        extensions: set[str],
        resolution: ResolutionProfile,
        audio_level_db: float = 0.0,
        use_ffmpeg_fallback: bool = False,
        subtitle_lang: str | None = None,
        force: bool = False,
        # v4.1.0: explicit overrides for the intelligent worker-count
        # computation. When None, EncoderWorker computes (worker_count,
        # threads_per_worker) from CPU topology so that
        # ``worker_count * threads_per_worker <= logical_threads - 1``
        # (i.e. no thread oversubscription → no hard lock). When set,
        # these take precedence — useful for troubleshooting or for
        # workloads where the auto-compute picks a suboptimal split.
        # Both can also be supplied via env.av1an_flags["max_workers"] /
        # ["threads_per_worker"] (set by the CLI's --max-workers /
        # --threads-per-worker flags) so the GUI doesn't need code changes
        # to honor them.
        max_workers: int | None = None,
        threads_per_worker: int | None = None,
        # v4.6.0: encode engine selection. "auto" uses the NVENC GPU
        # encoder when the selected codec family has one AND the env
        # probe's live encode test proved it works on this system;
        # otherwise (or with "cpu") the CPU encoders are used. "gpu"
        # requests GPU and falls back to CPU with a log line when the
        # hardware is unavailable. Resolved against env.av1an_flags
        # ["engine"] like the other CLI-plumbed flags.
        engine: str | None = None,
        # v4.7.0: hybrid-lane support. *file_subset* restricts this
        # worker to an explicit file list (the hybrid scheduler scans and
        # partitions the queue up front, then spawns a GPU-lane and a
        # CPU-lane worker with disjoint subsets). *lane* suffixes the
        # per-worker temp dir so one lane's cleanup sweep can never
        # delete the other lane's intermediates. *ffmpeg_threads* caps
        # the CPU lane's software ffmpeg encode (GPU jobs are capped by
        # NVENC silicon, not threads).
        file_subset: list[Path] | None = None,
        lane: str = "",
        ffmpeg_threads: int | None = None,
    ):
        super().__init__()
        self.in_dir = in_dir
        self.out_dir = out_dir
        self.video_codec = video_codec
        self.audio_profile = audio_profile
        self.container = container
        self.crf = crf
        self.preset_val = video_codec.preset_map.get(preset_label, 6)
        self.delete_source = delete_source
        self.env = env
        self.extensions = extensions
        self.resolution = resolution
        self.audio_level_db = audio_level_db
        self.use_ffmpeg_fallback = use_ffmpeg_fallback
        self.subtitle_lang = subtitle_lang
        # v5: force=True skips ffprobe validation and attempts encode even
        # for files ffprobe cannot read. Use for the 1% edge case where
        # ffprobe fails but the file is actually valid (rare codec, broken
        # container metadata, etc.). Default False — most "ffprobe can't
        # read" files are genuinely invalid (failed downloads, HTML saved
        # as .mp4, truncated files, etc.).
        self.force = force
        # v4.1.0: intelligent chunking overrides. Falls back to
        # env.av1an_flags if not explicitly passed (so the CLI flags
        # --max-workers / --threads-per-worker reach the GUI-spawned
        # worker without UI code changes).
        self.max_workers = max_workers if max_workers is not None else (
            env.av1an_flags.get("max_workers") if isinstance(
                env.av1an_flags.get("max_workers"), int
            ) else None
        )
        self.threads_per_worker_override = (
            threads_per_worker if threads_per_worker is not None else (
                env.av1an_flags.get("threads_per_worker") if isinstance(
                    env.av1an_flags.get("threads_per_worker"), int
                ) else None
            )
        )
        # v4.6.0: engine selection ("auto" | "gpu" | "cpu"). Falls back to
        # env.av1an_flags["engine"] when not passed explicitly (same
        # pattern as max_workers — lets the CLI reach the GUI-spawned
        # worker without ui_window changes). Resolved to a concrete
        # GPU/CPU decision in run() via resolve_gpu_encoder().
        self.engine = engine if engine in ("auto", "gpu", "cpu") else (
            env.av1an_flags.get("engine", "auto")
            if env.av1an_flags.get("engine") in ("auto", "gpu", "cpu")
            else "auto"
        )
        # Resolved in run(): NVENC encoder name when the GPU path is
        # active, None for CPU. _ffmpeg_fallback_encode and
        # _prepare_input read this (GPU mode implies the ffmpeg path —
        # av1an cannot drive NVENC — which also means no pre-scale
        # intermediate: the ffmpeg path scales inline).
        self._gpu_encoder: str | None = None
        self._gpu_api: str | None = None
        # v4.2.1: quiet mode by default. Tech-detail log lines (CMD:,
        # live tail of av1an/ffmpeg stderr, DIAGNOSIS blocks, resolution
        # map, pre-flight validation table, heartbeat) are gated behind
        # self.verbose. Default False = only per-file success/fail +
        # final summary. Pass --verbose (or set
        # env.av1an_flags["verbose"]=True) for the full tech dump.
        self.verbose = bool(env.av1an_flags.get("verbose", False))
        # v4.3.0: skip-existing detection. When True (default), the
        # worker probes the output file before encoding; if it already
        # exists with a matching video+audio codec (and matching
        # resolution when scaling was requested), the file is skipped
        # instead of re-encoded. Pass --force-reencode (or set
        # env.av1an_flags["skip_existing"]=False) to disable.
        self.skip_existing = bool(env.av1an_flags.get("skip_existing", True))
        # v4.4.0: per-file encode timeout (seconds). Default 86400s = 24h,
        # up from v4.0.0's 7200s = 2h. A 30GB 1080p BluRay rip at SVT-AV1
        # preset 6 (~5-10 fps) on a 2-hour movie takes 4-10 hours; the old
        # 2h timeout killed massive-file encodes partway through. The STOP
        # button handles user-initiated aborts; this timeout is just a
        # safety net for truly wedged processes. Configurable via --timeout.
        self.encode_timeout = int(env.av1an_flags.get("encode_timeout", 86400))
        # v4.4.4: inline_scale — when True and a target resolution is
        # selected, the scale filter is passed directly to av1an via
        # --ffmpeg-filter-args instead of pre-scaling to a CRF-16
        # intermediate. This skips the extra encode pass entirely (no
        # intermediate file → no disk space wasted) and is significantly
        # faster. The intermediate path remains the default because it
        # works with every chunk method and is robust against av1an/
        # VapourSynth filter-arg quirks on older builds. Toggle via the
        # "Inline scale (no intermediate)" UI checkbox or --inline-scale.
        self.inline_scale = bool(env.av1an_flags.get("inline_scale", False))
        # v4.13.0: resumable encoding — the CPU ffmpeg path encodes long
        # files as checkpointed segments in a persistent cache
        # (~/.cache/OpenTranscode/resume/), so an interrupted encode
        # (STOP, timeout, crash, power loss) finishes from where it left
        # off on the next run instead of starting over. Default ON;
        # disable with --no-resume or the UI checkbox. Only the CPU
        # ffmpeg path uses it (GPU encodes finish in minutes; av1an has
        # its own chunking).
        self.resumable = bool(env.av1an_flags.get("resumable", True))
        self.resume_segment_seconds = max(
            30, int(env.av1an_flags.get("resume_segment_seconds", 600))
        )
        # v4.13.0: per-file context for the live progress line. Total
        # duration (seconds) is stashed by _ffmpeg_fallback_encode before
        # the encode starts; _run_with_stop_check parses ffmpeg's
        # "time=" stats and emits percent/ETA lines against it. The base
        # is the already-done prefix when resuming segmented encodes.
        self._progress_total_seconds: float | None = None
        self._progress_base_seconds: float = 0.0
        # v4.13.0: failure-reason roll-up for the queue summary.
        self._fail_records: list[tuple[str, str]] = []
        # v4.13.0: active resume directory for the file being encoded
        # (set by _segmented_encode; removed after the output verifies).
        self._active_resume_dir: Path | None = None
        # Stashed per-file by _process_one_file so _encode_one can inject
        # the scale filter into av1an's --ffmpeg-filter-args without
        # changing its (recursively-called) signature.
        self._current_scale_filter: str = ""
        # Resolved at run() time — kept on self so _encode_one can read it
        # without changing its call signature (which is invoked recursively
        # by the y4m-pipe-break retry path).
        self._resolved_threads_per_worker = 0
        self._stop = False
        self._current_temps: list[Path] = []   # temps for the file currently being processed
        self._sources_to_delete: list[Path] = []  # sources deferred for deletion after final cleanup
        self.success_count = 0
        self.fail_count = 0
        # v4.3.0: tracks files skipped because the output already existed
        # with a matching codec. Reported in the final summary as
        # "Skipped: N" alongside Success/Failed.
        self.skipped_count = 0
        # v5-02: track consecutive failures with the same error pattern.
        # After 3 consecutive same-pattern failures, auto-abort the queue.
        self._consecutive_fail_count = 0
        # v3 (OTC-013, SEI CERT FIO09-C): each worker gets its own
        # per-PID subdir under the shared app temp dir, so the final
        # cleanup sweep can safely nuke only this worker's intermediates
        # without affecting a concurrent worker. The subdir is created
        # with mode=0o700 to prevent symlink attacks from other users.
        self.file_subset = file_subset
        self.lane = lane
        self.ffmpeg_threads = ffmpeg_threads
        self._temp_dir = _worker_temp_dir(os.getpid(), lane=lane)        # v6-06: KeepAwake instance — started in run(), stopped in finally.
        # mouse_nudge defaults to False (opt-in) to avoid surprising the
        # user with cursor movement. systemd-inhibit is always-on when
        # available (no visible side effects).
        self._keepawake = KeepAwake(
            log_fn=lambda msg: self.log_msg.emit(msg),
            enable_mouse_nudge=False,
        )
        self._encode_start_time = 0.0
        # v4.4.0: per-file context for combined status lines. Stashed
        # by _process_one_file so downstream methods can emit
        # "[N/total] filename — STATUS" without changing their signatures.
        self._current_idx = 0
        self._current_total = 0
        self._current_filename = ""

    def _status_prefix(self) -> str:
        """v4.4.0: Build the '[N/total] filename — ' prefix for combined status lines."""
        if self._current_total:
            return f"[{self._current_idx}/{self._current_total}] {self._current_filename} — "
        return f"{self._current_filename} — " if self._current_filename else ""

    def _vlog(self, msg: str) -> None:
        """Verbose-only log emit. No-op unless self.verbose is True.

        v4.2.1: the default log output is quiet — only per-file
        success/fail + final summary. All tech detail (CMD: lines,
        live tail of av1an/ffmpeg stderr, DIAGNOSIS blocks, resolution
        maps, pre-flight validation, heartbeats) goes through _vlog so
        it's suppressed by default. Pass --verbose to see it.
        """
        if self.verbose:
            self.log_msg.emit(msg)

    def _compute_intelligent_worker_count(self) -> tuple[int, int]:
        """Compute ``(worker_count, threads_per_worker)`` to prevent thread
        oversubscription on high-core-count machines.

        PROBLEM (v4.0.0 and earlier)
        ----------------------------
        ``run()`` set ``worker_count = max(1, physical_cores - 1)`` and
        passed no per-chunk thread cap to the encoder. SVT-AV1's default
        ``--threads 0`` means "use all logical cores," so each chunk-parallel
        worker spawned an SvtAv1EncApp process that grabbed every logical
        thread. On a 28-thread Xeon (14 physical cores), 13 workers × 28
        threads = ~364 active threads on 28 logical CPUs — the kernel
        scheduler drowns, I/O wait escalates, and the box hard-locks even
        though no single process is at fault. The 1-second STOP-button
        poll in ``_run_with_stop_check`` can't get scheduled, so even
        clicking STOP doesn't recover it.

        v4.0.0 made it WORSE for the phone-video workload because the
        ``--chunk-method select`` auto-override keeps the pipeline tighter
        (no Hybrid warm-up between chunks), so more SVT-AV1 instances hit
        full tilt at the same instant.

        SOLUTION
        --------
        Budget the total thread count to ``logical_threads - 1`` (one
        logical thread reserved for OS/UI), then split that budget across
        chunk-parallel workers. Each encoder instance gets
        ``--threads N`` so it can't grab more than its share.

        Algorithm
        ---------
        1. ``budget = max(1, logical_threads - 1)`` — leave 1 logical
           thread for OS / UI / av1an orchestrator.
        2. ``ideal_tpw = 4`` — empirical sweet spot for SVT-AV1, x265,
           and vpxenc. Beyond ~6 threads per encoder instance you hit
           memory-bandwidth contention and diminishing returns.
        3. ``target_workers = max(1, budget // ideal_tpw)``.
        4. Cap ``target_workers`` at ``max(1, physical_cores - 1)`` so
           chunk-parallel never exceeds the physical core count.
        5. ``threads_per_worker = max(1, budget // target_workers)``.
        6. Apply user overrides (``self.max_workers`` /
           ``self.threads_per_worker_override``) if provided.

        Examples
        --------
          4-core / 8-thread laptop:
            budget=7, target_workers=7//4=1, tpw=7//1=7  → 1×7 = 7
          8-core / 16-thread desktop:
            budget=15, target_workers=15//4=3, tpw=15//3=5 → 3×5 = 15
          14-core / 28-thread Xeon (the user's box):
            budget=27, target_workers=27//4=6, tpw=27//6=4 → 6×4 = 24
            (leaves 4 logical threads for OS/UI breathing room)
          32-core / 64-thread EPYC:
            budget=63, target_workers=63//4=15, tpw=63//15=4 → 15×4=60
          1-core / 2-thread VM:
            budget=1, target_workers=1, tpw=1 → 1×1 = 1

        Returns ``(worker_count, threads_per_worker)``. Both are ≥1.
        """
        physical = max(1, self.env.cpu.physical_cores)
        logical = max(1, self.env.cpu.logical_threads)

        # User override short-circuit (highest priority).
        if self.max_workers is not None and self.threads_per_worker_override is not None:
            wc = max(1, int(self.max_workers))
            tpw = max(1, int(self.threads_per_worker_override))
            return wc, tpw

        # Budget: leave 1 logical thread for OS / UI / av1an orchestrator.
        budget = max(1, logical - 1)

        # Ideal threads per encoder instance — empirical sweet spot.
        # v4.1.0 used 4; v4.1.1 bumped to 6 because SVT-AV1 with only 4
        # threads was too slow per-chunk, making the total throughput
        # feel "borked" even though the thread budget was correct.
        # With 6 threads per worker, SVT-AV1 has enough parallelism for
        # motion estimation while staying under the logical-thread budget.
        IDEAL_THREADS_PER_WORKER = 6

        # Target worker count from budget / ideal_tpw.
        target_workers = max(1, budget // IDEAL_THREADS_PER_WORKER)

        # Cap at physical_cores - 1 so chunk-parallel doesn't exceed
        # physical core count (avoids L3 cache thrash on chiplet CPUs).
        max_by_phys = max(1, physical - 1) if physical > 1 else 1
        target_workers = min(target_workers, max_by_phys)

        # Apply --max-workers override if provided (still cap by physical).
        if self.max_workers is not None:
            target_workers = min(max(1, int(self.max_workers)), max_by_phys)

        # Compute threads per worker.
        if self.threads_per_worker_override is not None:
            tpw = max(1, int(self.threads_per_worker_override))
        else:
            tpw = max(1, budget // target_workers)

        return target_workers, tpw

    def _run_with_stop_check(
        self,
        cmd: list[str],
        env: dict[str, str] | None = None,
        timeout: int = 86400,
        log_prefix: str = "  ",
    ) -> tuple[str, int, str, str]:
        """Run a subprocess with STOP-button support.

        Replaces ``subprocess.run(cmd, capture_output=True, text=True,
        timeout=7200)`` in the av1an and ffmpeg-fallback encode paths so
        that clicking STOP in the UI interrupts a running encode within
        ~1 second instead of waiting up to 2 hours for the per-file
        timeout to expire.

        Polls ``self._stop`` every ~1 second.  When STOP is requested,
        sends SIGTERM to the subprocess's *process group* (so av1an's
        child encoders — SvtAv1EncApp / vpxenc / x265 — die too, not just
        the av1an parent), waits 5s, then SIGKILLs the group if still
        alive.  Also enforces the overall ``timeout`` (7200s) limit.

        Two background drainer threads read stdout/stderr continuously
        into StringIO buffers.  This prevents the classic pipe-buffer
        deadlock: av1an's progress bar can easily exceed the ~64KB OS
        pipe buffer over a long encode, and without draining the child
        would block on ``write()`` and ``proc.poll()`` would never see
        it exit.  This is the same pattern ``subprocess.run`` uses
        internally via ``_communicate``.

        Returns a 4-tuple ``(status, returncode, stdout, stderr)`` where
        ``status`` is one of:

          - ``"ok"``      — process exited normally; caller inspects
                            ``returncode`` (0 = success) and uses
                            ``stdout`` / ``stderr`` for diagnostics.
          - ``"stop"``    — user requested STOP via the UI.  Caller must
                            NOT increment ``fail_count`` (a user abort is
                            not a transcode failure).  ``self._stop`` is
                            already True (set by the UI thread), so the
                            orchestrator's queue loop will break on the
                            next iteration and emit
                            "STOP: Aborted by user."
          - ``"timeout"`` — process exceeded ``timeout`` seconds.
                            Caller MUST increment ``fail_count`` (a
                            timeout is a failure) and emit the existing
                            user-visible TIMEOUT message.

        Raises ``OSError`` / ``subprocess.SubprocessError`` if the
        ``Popen`` constructor itself fails (e.g. ``FileNotFoundError``
        when the binary is missing) — the caller's existing ``except``
        clause handles these unchanged.
        """
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            # start_new_session=True puts the child in its own process
            # group (setsid).  We can then os.killpg() the whole group
            # to reach av1an's child encoders (SvtAv1EncApp / vpxenc /
            # x265), which a bare proc.terminate() would miss.
            start_new_session=True,
        )

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()

        # v4.1.1: live tail — emit each line of av1an's stdout/stderr
        # to the GUI log as it arrives, so the user sees progress in
        # real-time instead of staring at a frozen "Encoding: file.mp4"
        # message for 10+ minutes. The previous drainer read into a
        # StringIO buffer and only emitted on process exit, which made
        # v4.1.0's slower (capped-thread) encodes look "borked" even
        # though av1an was working fine underneath.
        #
        # Handles both \n (log lines) and \r (progress bar updates) as
        # line boundaries, so av1an's progress bar renders correctly.
        # Incomplete trailing data is buffered until the next read
        # completes the line.
        def _drain(stream, buf, emit_fn, prefix, progress_holder=None):
            """Read from stream into buf, emitting each complete line via
            emit_fn. Handles \\n and \\r as line boundaries."""
            pending = ""
            emit_dead = False
            try:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    buf.write(chunk)
                    # v4.13.0: track ffmpeg's encoded-position from the
                    # \r progress stats ("time=HH:MM:SS.ms") — the poll
                    # loop turns it into a percent/ETA line. Runs in
                    # quiet mode too; costs one regex per chunk.
                    if progress_holder is not None:
                        m = _FFMPEG_TIME_RE.search(chunk)
                        if m is not None:
                            h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
                            progress_holder["t"] = h * 3600 + mi * 60 + s
                    if emit_fn is None or emit_dead:
                        continue
                    pending += chunk
                    # Emit each complete line (delimited by \n or \r).
                    # av1an's progress bar uses \r; log lines use \n.
                    while True:
                        nl = pending.find('\n')
                        cr = pending.find('\r')
                        if nl == -1 and cr == -1:
                            break
                        if nl == -1:
                            pos = cr
                        elif cr == -1:
                            pos = nl
                        else:
                            pos = min(nl, cr)
                        line = pending[:pos]
                        pending = pending[pos + 1:]
                        stripped = line.rstrip()
                        if stripped:
                            try:
                                emit_fn(f"{prefix}{stripped}")
                            except (RuntimeError, OSError):
                                # Signal might be disconnected mid-encode
                                # if the GUI is closing. Stop EMITTING but
                                # keep draining — if this thread exits,
                                # the child blocks on a full pipe and the
                                # encode hangs until the timeout.
                                emit_dead = True
                                break
            except (OSError, ValueError):
                # Stream closed under us or process gone — stop reading.
                pass
            # Emit any remaining pending data (process exited mid-line).
            if emit_fn is not None and not emit_dead:
                stripped = pending.rstrip()
                if stripped:
                    try:
                        emit_fn(f"{prefix}{stripped}")
                    except (RuntimeError, OSError):
                        pass

        tail_prefix = f"{log_prefix}│ "
        # v4.2.1: gate live tail behind self.verbose. Default is quiet —
        # no per-frame ffmpeg/av1an output in the GUI log. The buffer
        # still captures everything for diagnostic purposes (returned
        # to caller as stdout/stderr).
        tail_emit = self.log_msg.emit if self.verbose else None
        progress_holder: dict = {"t": None}
        t_out = threading.Thread(
            target=_drain,
            args=(proc.stdout, stdout_buf, tail_emit, tail_prefix),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_drain,
            args=(proc.stderr, stderr_buf, tail_emit, tail_prefix,
                  progress_holder),
            daemon=True,
        )
        t_out.start()
        t_err.start()

        status = "ok"
        rc: int | None = None
        start_time = time.monotonic()
        last_progress_line = start_time
        # v4.1.1: heartbeat timer — emit a "still encoding" message every
        # 30 seconds so the user knows the process is alive even if av1an
        # isn't producing line-delimited output (e.g. during a long SVT-AV1
        # encode that only updates a \r progress bar, which the live tail
        # emits as a single line that might not change for minutes).
        last_heartbeat = start_time
        HEARTBEAT_INTERVAL = 30  # seconds
        while True:
            rc = proc.poll()
            if rc is not None:
                # Process exited — break and drain pipes below.
                break

            if self._stop:
                self.log_msg.emit(
                    f"{log_prefix}STOP: Aborting current encode, "
                    f"terminating subprocess..."
                )
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except (ProcessLookupError, OSError):
                    # Process already gone — nothing to signal.
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # SIGTERM didn't take effect within the grace period —
                    # escalate to SIGKILL on the whole group.
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except (ProcessLookupError, OSError):
                        pass
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        # Truly stuck (e.g. uninterruptible IO).  We've
                        # done what we can; the process will be reaped
                        # later.  Continue to pipe drainage.
                        pass
                status = "stop"
                self.log_msg.emit(f"{log_prefix}STOP: Subprocess terminated.")
                break

            if timeout > 0 and time.monotonic() - start_time > timeout:
                # Overall timeout — kill the process group.  The caller
                # logs the user-visible TIMEOUT message (it includes the
                # file name / "ffmpeg" context this helper doesn't know).
                # timeout <= 0 means "no timeout" (--timeout 0).
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                status = "timeout"
                break

            # v4.4.1: heartbeat gated behind --verbose. The user wants
            # just start + finish lines — no "still encoding" chatter
            # in between. If a 10-hour encode looks hung without the
            # heartbeat, they can run with --verbose to see it.
            now = time.monotonic()
            if self.verbose and now - last_heartbeat >= HEARTBEAT_INTERVAL:
                elapsed = int(now - start_time)
                self.log_msg.emit(
                    f"{log_prefix}... {elapsed}s elapsed"
                )
                last_heartbeat = now

            # v4.13.0: live progress — user-facing even in quiet mode.
            # A multi-hour encode that prints nothing between its start
            # banner and its status line looks hung. Parsed from
            # ffmpeg's own stats, throttled to one line per 30s, only
            # while the caller stashed a total duration (encodes; not
            # probes, pre-scales, or analyses).
            total = self._progress_total_seconds
            if (
                total is not None and total > 0
                and progress_holder["t"] is not None
                and now - last_progress_line >= HEARTBEAT_INTERVAL
            ):
                done = (self._progress_base_seconds or 0.0) + progress_holder["t"]
                pct = max(0.0, min(100.0, 100.0 * done / total))
                elapsed = now - start_time
                eta = (
                    elapsed * (1.0 - pct / 100.0) / (pct / 100.0)
                    if pct > 2 else None
                )
                eta_txt = f", ETA ~{_fmt_hms(eta)}" if eta is not None else ""
                self.log_msg.emit(
                    f"{log_prefix}{pct:5.1f}%  ({_fmt_hms(done)} / {_fmt_hms(total)}){eta_txt}"
                )
                last_progress_line = now

            time.sleep(1)

        # Wait for drainer threads to finish reading any remaining pipe
        # data, then close the pipes explicitly (defensive — __del__
        # would also close them, but explicit is better and avoids
        # ResourceWarning under -X dev).
        t_out.join(timeout=10)
        t_err.join(timeout=10)
        # Reap the child even on the "truly stuck" stop path — an
        # unreaped exit status leaks a zombie per stopped encode.
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
        try:
            proc.stderr.close()
        except (OSError, ValueError):
            pass

        return (
            status,
            rc if rc is not None else -1,
            stdout_buf.getvalue(),
            stderr_buf.getvalue(),
        )

    def _ffmpeg_fallback_encode(
        self,
        file_path: Path,
        encode_input: Path,
        output_f: Path,
    ) -> bool:
        """Encode a single file using pure ffmpeg (av1an fallback path).

        Used when av1an cannot initialize VapourSynth.  No chunk-parallel
        mode, but ffmpeg uses multithreaded encoding internally.

        Returns True on success, False on failure.
        """
        # Check if ffmpeg has the video encoder we need
        # v4.6.0: GPU mode swaps in the hardware encoder and its vargs.
        # v4.8.0: VAAPI/QSV APIs build their command shape (device init,
        # hwupload filter, quality args) from gpu_profiles; NVENC keeps
        # the original profile vargs.
        ffmpeg_enc = self._gpu_encoder or self.video_codec.ffmpeg_encoder
        v_args = (
            (self.video_codec.gpu_vargs_fn or self.video_codec.ffmpeg_vargs_fn)
            if self._gpu_encoder else self.video_codec.ffmpeg_vargs_fn
        )(self.crf, self.preset_val)
        hw_pre_args: list[str] = []
        hw_filter_args: list[str] = []
        if self._gpu_encoder and self._gpu_api in ("vaapi", "qsv"):
            profile = selected_gpu_profile(self.env)
            if profile is not None:
                hw_pre_args = encoder_pre_args(profile)
                hw_filter_args = encoder_filter_chain(profile)
                v_args = encoder_quality_args(
                    self._gpu_api, ffmpeg_enc, self.crf, self.preset_val
                )
        # v3: use the module-level FFMPEG_LIB_KEY_MAP (OTC-007).
        ffmpeg_lib_key = ffmpeg_lib_key_for(ffmpeg_enc)

        if not self.env.ffmpeg_libs.get(ffmpeg_lib_key, False):
            self.log_msg.emit(
                f"  FATAL: ffmpeg does not have '{ffmpeg_enc}' encoder. "
                f"Cannot fall back. Install a ffmpeg build with {ffmpeg_enc} support."
            )
            return False

        # Belt-and-suspenders: if a target resolution is set, inject -vf scale
        # directly into the ffmpeg command. This guarantees the output resolution
        # matches the dropdown even if the intermediate pre-scale was bypassed.
        # The pad half is NOT optional: scale with
        # force_original_aspect_ratio=decrease letterboxes geometrically but
        # still emits a smaller frame for mismatched aspect ratios, and
        # _verify_output_resolution enforces the exact target canvas — without
        # pad, a 4:3 source targeted at 16:9 encodes fully and then fails
        # verification.
        vf_scale_args: list[str] = []
        if self.resolution.width is not None and self.resolution.height is not None:
            if self._gpu_api == "vaapi":
                # v4.8.0: VAAPI scales ON the hardware — combine the
                # scalar with the hwupload upload in one chain (pad must
                # precede the format/hwupload pair: padding happens in
                # system memory).
                vf_scale_args = [
                    "-vf", (
                        f"{inline_scale_filter(self.resolution)},"
                        f"format=nv12,hwupload"
                    ),
                ]
                hw_filter_args = []
            else:
                vf_scale_args = ["-vf", inline_scale_filter(self.resolution)]

        # Audio args from profile. v4.12.0: libopus gets an aformat layout
        # normalizer prepended — see OPUS_LAYOUT_FILTER. The filter chain
        # composes with the loudness volume filter (single -af, comma-joined).
        audio_args = list(self.audio_profile.params)
        af_chain: list[str] = _audio_filter_chain(self.audio_profile)
        if abs(self.audio_level_db) > 0.01:
            per_file_gain = self._analyze_audio_loudness(file_path)
            if per_file_gain is not None and abs(per_file_gain) > 0.01:
                af_chain.append(f"volume={per_file_gain:+.1f}dB")
            else:
                static_db = f"{self.audio_level_db:+.1f}".replace("+", "")
                af_chain.append(f"volume={static_db}dB")
        if af_chain:
            audio_args.extend(["-af", ",".join(af_chain)])

        # Container-specific muxer flags. -movflags +faststart is MP4-only
        # (it relocates the moov atom for streaming); passing it for MKV or
        # WebM is silently ignored by ffmpeg but pollutes the command line
        # and confuses users reading the log. Apply it only when the
        # output container is MP4.
        mux_flags: list[str] = []
        if self.container.ext == "mp4":
            mux_flags = ["-movflags", "+faststart"]

        # v4.7.0: CPU lane thread cap in hybrid mode (the GPU lane's
        # NVENC job keeps ~2 threads for decode/mux). Never applied on
        # the GPU path — NVENC throughput is silicon-bound, not
        # thread-bound. Skipped when the cap is 0/unset.
        thread_args: list[str] = []
        if self._gpu_encoder is None and self.ffmpeg_threads:
            # v4.7.1: libx265 maps -threads to frame-threads, capped at
            # X265_MAX_FRAME_THREADS (16) — larger values abort the
            # encoder ("frameNumThreads must be [0 .. X265_MAX_FRAME_
            # THREADS)"). SVT-AV1 and libvpx accept the full budget.
            threads = self.ffmpeg_threads
            if ffmpeg_enc == "libx265":
                threads = min(threads, 16)
            thread_args = ["-threads", str(threads)]

        # v4.13.0: resumable segmented encode. Long CPU encodes write
        # checkpoint segments to a persistent cache, so an interrupted
        # run (STOP, timeout, crash, power loss) finishes from where it
        # left off instead of restarting a multi-hour encode. Falls
        # back to the monolithic encode below whenever the segmented
        # path is ineligible or its assembly fails.
        if (
            self.resumable
            and self._gpu_encoder is None
            and self.container.ext in ("mkv", "mp4", "webm")
            and self.audio_profile.ffmpeg_encoder_name != "libiamf"
            and self.env.ffprobe_path
        ):
            src_duration = ffprobe_duration(file_path, self.env.ffprobe_path)
            if src_duration and src_duration >= 2 * self.resume_segment_seconds:
                outcome, detail = self._segmented_encode(
                    file_path, encode_input, output_f, src_duration,
                    ffmpeg_enc, v_args, vf_scale_args, audio_args,
                    mux_flags, thread_args,
                )
                if outcome in ("done", "fail", "stop"):
                    return outcome == "done"
                # "unusable" — cache wiped by the segmented path; encode
                # monolithically.
                self._vlog(
                    f"  Resume: segmented path unavailable ({detail}) — "
                    f"encoding in one pass."
                )

        cmd = [self.env.ffmpeg_path] + hw_pre_args + [
            "-i", str(encode_input),
        ] + vf_scale_args + hw_filter_args + v_args + thread_args \
            + audio_args + mux_flags + [
            "-y",
            str(output_f),
        ]

        try:
            self._progress_total_seconds = (
                ffprobe_duration(file_path, self.env.ffprobe_path)
                if self.env.ffprobe_path else None
            )
            self._progress_base_seconds = 0.0
            result = self._run_with_stop_check(cmd, timeout=self.encode_timeout, log_prefix="  ")
            status, rc, stdout, stderr = result

            if status == "stop":
                # User requested STOP — do NOT count as failure.  The
                # caller (_process_one_file) guards the fail_count
                # increment with `if not self._stop`.  Remove partial
                # output so it isn't mistaken for a finished file.
                output_f.unlink(missing_ok=True)
                return False
            if status == "timeout":
                # Remove the partial output — a truncated file still probes
                # as the right codec, and skip-existing would treat it as a
                # finished archive on every later run (the "large file never
                # re-encodes" trap). This closes the gap the v4.7.1 rc!=0 /
                # STOP cleanup missed.
                output_f.unlink(missing_ok=True)
                self._fail(
                    f"{self._status_prefix()}FAIL: timeout (exceeded {self.encode_timeout}s limit)"
                )
                self.log_msg.emit(
                    f"  Long CPU encodes can exceed the limit — raise it with "
                    f"--timeout SECONDS (currently {self.encode_timeout}s)."
                )
                return False

            # status == "ok" — wrap in CompletedProcess so the downstream
            # returncode/stderr logic is byte-for-byte unchanged.
            res = subprocess.CompletedProcess(cmd, rc, stdout, stderr)

            if res.returncode == 0 and output_f.exists():
                src_size = file_path.stat().st_size
                out_size = output_f.stat().st_size
                ratio = out_size / src_size if src_size > 0 else 0

                # Integrity gate: 1KB absolute minimum. A valid container
                # header alone is ~1KB; anything below is definitely corrupt.
                # The duration check in _verify_and_finalize (≥95% of source
                # duration) is the real quality gate for high-bitrate sources.
                if out_size > 1024:
                    return True
                else:
                    self._fail(
                        f"{self._status_prefix()}FAIL: output only "
                        f"{ratio * 100:.1f}% of source (integrity gate)."
                    )
                    output_f.unlink(missing_ok=True)
                    return False
            else:
                stderr_snip = _ffmpeg_error_tail(res.stderr)
                self._fail(
                    f"{self._status_prefix()}FAIL: ffmpeg error "
                    f"(rc={res.returncode}): {stderr_snip.strip()}"
                )
                # v4.7.1: remove the partial output. Without this, a
                # failed encode left a truncated file that ffprobe can
                # still parse as the right codec — and skip-existing
                # would then treat it as a finished archive forever.
                output_f.unlink(missing_ok=True)
                return False
        except OSError as e:
            self._fail(f"{self._status_prefix()}FAIL: system error: {e}")
            return False
        finally:
            self._progress_total_seconds = None
            self._progress_base_seconds = 0.0

    # ── v4.13.0: resumable segmented encoding ──

    def _fail(self, message: str) -> None:
        """Emit a user-facing FAIL line and record its reason for the
        queue-end summary (deduped per file)."""
        self.log_msg.emit(message)
        reason = message.split("— ", 1)[-1].strip()
        if reason.upper().startswith("FAIL:"):
            reason = reason[5:].strip()
        reason = reason[:100] or "unknown"
        name = self._current_filename or "?"
        records = getattr(self, "_fail_records", None)
        if records is None:
            records = self._fail_records = []
        if not any(n == name and r == reason for n, r in records):
            records.append((name, reason))

    def _release_resume_cache(self) -> None:
        """Drop the checkpoint cache once its output verified — the resume
        data has served its purpose and only occupies disk afterwards."""
        resume_dir = getattr(self, "_active_resume_dir", None)
        self._active_resume_dir = None
        if resume_dir is None:
            return
        shutil.rmtree(resume_dir, ignore_errors=True)
        self._vlog(f"  Resume: checkpoints released ({resume_dir.name}).")

    def _resume_segment_valid(self, seg_path: Path, expected_dur: float) -> bool:
        """A finished segment is reusable only when its duration lands in
        range, its video codec matches the profile, and its tail is not
        truncated (a segment cut off mid-write still has valid headers)."""
        try:
            if not seg_path.exists() or seg_path.stat().st_size <= 1024:
                return False
        except OSError:
            return False
        if not self.env.ffprobe_path:
            return False
        dur = ffprobe_duration(seg_path, self.env.ffprobe_path)
        if dur is None or dur < 0.9 * expected_dur or dur > expected_dur + 2.0:
            return False
        info = ffprobe_validate(seg_path, self.env.ffprobe_path)
        vstream = (
            next((s for s in (info or {}).get("streams", [])
                  if s.get("codec_type") == "video"), None)
        )
        expected_codec = self.video_codec.ffprobe_codec_name
        if expected_codec and (
            vstream is None or vstream.get("codec_name") != expected_codec
        ):
            return False
        _, premature = _probe_tail_packets(
            seg_path, self.env.ffprobe_path,
            max(0.0, expected_dur - 1.5),
        )
        return not premature

    def _resume_audio_valid(self, audio_path: Path, src_duration: float) -> bool:
        try:
            if not audio_path.exists() or audio_path.stat().st_size <= 1024:
                return False
        except OSError:
            return False
        if not self.env.ffprobe_path:
            return False
        dur = ffprobe_duration(audio_path, self.env.ffprobe_path)
        if dur is None or dur < 0.95 * src_duration:
            return False
        info = ffprobe_validate(audio_path, self.env.ffprobe_path)
        astream = (
            next((s for s in (info or {}).get("streams", [])
                  if s.get("codec_type") == "audio"), None)
        )
        expected_codec = self.audio_profile.ffprobe_codec_name
        if expected_codec and (
            astream is None or astream.get("codec_name") != expected_codec
        ):
            return False
        return True

    def _segmented_encode(
        self,
        file_path: Path,
        encode_input: Path,
        output_f: Path,
        duration: float,
        ffmpeg_enc: str,
        v_args: list[str],
        vf_scale_args: list[str],
        audio_args: list[str],
        mux_flags: list[str],
        thread_args: list[str],
    ) -> tuple[str, str]:
        """Checkpoint-segmented encode with cross-run resume.

        Returns ``(outcome, detail)``:

          - ``("done", "")``    — output_f assembled and size-valid.
          - ``("stop", "")``    — user STOP; finished segments are kept
                                  for the next run (no fail_count bump —
                                  the caller honors self._stop).
          - ``("fail", reason)``— a segment (or the audio pass) failed
                                  hard; earlier segments are kept.
          - ``("unusable", r)`` — segmented path cannot apply or its
                                  assembly failed; cache wiped, caller
                                  falls back to the monolithic encode.
        """
        if not self.env.ffprobe_path:
            return ("unusable", "ffprobe unavailable")
        try:
            source_stat = file_path.stat()
        except OSError:
            return ("unusable", "cannot stat source")

        info = ffprobe_validate(file_path, self.env.ffprobe_path)
        has_audio = any(
            s.get("codec_type") == "audio"
            for s in (info or {}).get("streams", [])
        ) and bool(self.audio_profile.params)

        signature = _resume_settings_signature(
            ffmpeg_enc, self.crf, self.preset_val,
            self.audio_profile.ffmpeg_encoder_name or "-",
            self.container.ext, self._current_scale_filter,
            self.audio_level_db,
        )
        seg_plan = _resume_segment_plan(duration, self.resume_segment_seconds)
        resume_dir = _resume_dir_for(file_path, signature)
        manifest = _resume_manifest_load(resume_dir)
        if (
            manifest is None
            or manifest.get("signature") != signature
            or manifest.get("source_size") != source_stat.st_size
            or abs(float(manifest.get("duration", 0)) - duration) > 1.0
            or int(manifest.get("segment_seconds", 0)) != self.resume_segment_seconds
            or bool(manifest.get("has_audio")) != has_audio
        ):
            shutil.rmtree(resume_dir, ignore_errors=True)
            resume_dir.mkdir(parents=True, exist_ok=True)
            manifest = {
                "version": 1,
                "signature": signature,
                "source": str(file_path),
                "source_size": source_stat.st_size,
                "duration": duration,
                "segment_seconds": self.resume_segment_seconds,
                "has_audio": has_audio,
            }
            _resume_manifest_save(resume_dir, manifest)
        else:
            resume_dir.mkdir(parents=True, exist_ok=True)
        self._active_resume_dir = resume_dir

        # ── Audio: encoded once for the whole file (fast), reused across
        # interruptions. Cutting audio per-segment would risk boundary
        # glitches; one pass sidesteps them entirely.
        audio_path = resume_dir / _RESUME_AUDIO
        if has_audio and not self._resume_audio_valid(audio_path, duration):
            audio_path.unlink(missing_ok=True)
            audio_cmd = [
                self.env.ffmpeg_path,
                "-i", str(encode_input),
                "-map", "0:a:0", "-vn",
            ] + audio_args + ["-y", str(audio_path)]
            self._vlog(f"  Resume: encoding audio pass. CMD: {' '.join(audio_cmd)}")
            status, rc, _out, err = self._run_with_stop_check(
                audio_cmd, timeout=self.encode_timeout, log_prefix="  ",
            )
            if status == "stop":
                audio_path.unlink(missing_ok=True)
                return ("stop", "")
            if status == "timeout" or rc != 0 or not self._resume_audio_valid(
                    audio_path, duration):
                audio_path.unlink(missing_ok=True)
                detail = _ffmpeg_error_tail(err) if status == "ok" else "timeout"
                self._fail(
                    f"{self._status_prefix()}FAIL: audio pass failed ({detail.strip() or 'rc=' + str(rc)})"
                )
                return ("fail", "audio pass")

        # ── Video segments ──
        # Validate each segment ONCE; the pass below reads these results
        # instead of re-probing (that cost six ffprobe spawns per reused
        # segment before encoding resumed).
        seg_valid = {
            seg["index"]: self._resume_segment_valid(
                _resume_segment_path(resume_dir, seg["index"]), seg["dur"])
            for seg in seg_plan
        }
        reused = sum(1 for ok in seg_valid.values() if ok)
        if reused:
            self.log_msg.emit(
                f"  Resume: {reused}/{len(seg_plan)} segments already "
                f"encoded — continuing where the last run stopped."
            )
        for seg in seg_plan:
            if self._stop:
                return ("stop", "")
            seg_path = _resume_segment_path(resume_dir, seg["index"])
            if seg_valid[seg["index"]]:
                continue
            seg_path.unlink(missing_ok=True)
            seg_cmd = [
                self.env.ffmpeg_path,
                "-ss", f"{seg['start']:.3f}",
                "-i", str(encode_input),
                "-t", f"{seg['dur']:.3f}",
            ] + vf_scale_args + v_args + thread_args + [
                "-an", "-y", str(seg_path),
            ]
            self._vlog(f"  Resume: segment {seg['index'] + 1}/{len(seg_plan)} "
                       f"({seg['start']:.0f}s +{seg['dur']:.0f}s). CMD: {' '.join(seg_cmd)}")
            try:
                self._progress_base_seconds = seg["start"]
                self._progress_total_seconds = duration
                status, rc, _out, err = self._run_with_stop_check(
                    seg_cmd, timeout=self.encode_timeout, log_prefix="  ",
                )
            finally:
                self._progress_total_seconds = None
                self._progress_base_seconds = 0.0
            if status == "stop":
                seg_path.unlink(missing_ok=True)
                return ("stop", "")
            if status == "timeout":
                seg_path.unlink(missing_ok=True)
                self._fail(
                    f"{self._status_prefix()}FAIL: timeout on segment "
                    f"{seg['index'] + 1}/{len(seg_plan)} "
                    f"(exceeded {self.encode_timeout}s limit)"
                )
                self.log_msg.emit(
                    f"  Finished segments are kept — the next run resumes "
                    f"at segment {seg['index'] + 1}."
                )
                return ("fail", "segment timeout")
            if rc != 0 or not seg_path.exists():
                seg_path.unlink(missing_ok=True)
                detail = _ffmpeg_error_tail(err)
                self._fail(
                    f"{self._status_prefix()}FAIL: segment "
                    f"{seg['index'] + 1}/{len(seg_plan)} "
                    f"(rc={rc}): {detail.strip()}"
                )
                self.log_msg.emit(
                    f"  Finished segments are kept — the next run resumes "
                    f"at segment {seg['index'] + 1}."
                )
                return ("fail", "segment encode")
            _resume_manifest_save(resume_dir, manifest)

        # ── Assemble: stream-copy concat (+ audio, chapters) ──
        list_path = resume_dir / "concat.txt"
        try:
            with open(list_path, "w", encoding="utf-8") as fh:
                for seg in seg_plan:
                    fh.write(
                        f"file '{_resume_segment_path(resume_dir, seg['index'])}'\n"
                    )
        except OSError as e:
            shutil.rmtree(resume_dir, ignore_errors=True)
            self._active_resume_dir = None
            return ("unusable", f"cannot write concat list: {e}")

        assemble_cmd = [
            self.env.ffmpeg_path,
            "-f", "concat", "-safe", "0", "-i", str(list_path),
        ]
        if has_audio:
            assemble_cmd += ["-i", str(audio_path), "-map", "0:v:0",
                             "-map", "1:a:0", "-map_chapters", "1"]
        else:
            assemble_cmd += ["-map", "0:v:0"]
        assemble_cmd += ["-c", "copy"] + mux_flags + ["-y", str(output_f)]
        self._vlog(f"  Resume: assembling {len(seg_plan)} segments. CMD: {' '.join(assemble_cmd)}")
        status, rc, _out, err = self._run_with_stop_check(
            assemble_cmd, timeout=max(600, self.encode_timeout),
            log_prefix="  ",
        )
        if status == "stop":
            output_f.unlink(missing_ok=True)
            return ("stop", "")
        if status == "timeout" or rc != 0 or not output_f.exists() \
                or output_f.stat().st_size <= 1024:
            output_f.unlink(missing_ok=True)
            # Assembly is structural (stream copy) — a failure means the
            # segmented path does not fit this input/container. Discard
            # the cache and let the caller encode monolithically rather
            # than failing the file over copy-stage quirks.
            detail = _ffmpeg_error_tail(err) if status == "ok" else "timeout"
            self._vlog(f"  Resume: assembly failed ({detail.strip() or rc}).")
            shutil.rmtree(resume_dir, ignore_errors=True)
            self._active_resume_dir = None
            return ("unusable", f"assembly failed (rc={rc})")
        return ("done", "")

    def _ensure_temp_dir(self) -> Path:
        """Create this worker's private temp subdir (0700) on demand."""
        _mkdir_private(self._temp_dir)
        return self._temp_dir

    def run(self):
        # v4.1.0: intelligent worker count + per-chunk thread cap.
        # Replaces the v3 ``max(1, physical_cores - 1)`` heuristic that
        # produced 13 workers × auto (≈28) = 364 threads on a 28-thread
        # Xeon and drowned the kernel scheduler (hard lock).
        # _compute_intelligent_worker_count returns (worker_count,
        # threads_per_worker) such that
        #   worker_count * threads_per_worker <= logical_threads - 1
        # The threads_per_worker is stashed on self so _encode_one can
        # inject it into the encoder's --video-params (each SvtAv1EncApp
        # / vpxenc / x265 instance then respects its share).
        worker_count, threads_per_worker = self._compute_intelligent_worker_count()
        self._resolved_threads_per_worker = threads_per_worker
        phys = self.env.cpu.physical_cores
        logical = self.env.cpu.logical_threads

        # ── v4.6.0: engine resolution (GPU vs CPU) ──
        # GPU mode is a variant of the ffmpeg path: av1an invokes
        # encoder CLI binaries (SvtAv1EncApp / vpxenc / x265) and cannot
        # drive NVENC, so an active GPU encoder forces the single-pass
        # ffmpeg path. NVENC on even a GTX 1070 encodes 1080p at several
        # hundred fps — one ffmpeg process beats av1an's chunk-parallel
        # CPU workers, and chunking becomes unnecessary.
        self._gpu_encoder, self._gpu_api = resolve_gpu_encoder(
            self.engine, self.video_codec, self.env)
        if self._gpu_encoder:
            self.use_ffmpeg_fallback = True
            self.log_msg.emit(
                f"ENGINE: GPU ({self._gpu_encoder}, {self._gpu_api}) — "
                f"single-pass ffmpeg hardware encode; av1an chunk-parallel "
                f"not used."
            )
        elif self.engine == "gpu":
            gpu_enc = getattr(self.video_codec, "gpu_encoder", "") or ""
            if not gpu_enc and not getattr(self.video_codec, "gpu_family", ""):
                self.log_msg.emit(
                    f"ENGINE: GPU requested but {self.video_codec.label} has no "
                    f"hardware encoder — using CPU."
                )
            else:
                gpu = getattr(self.env, "gpu", None)
                detail = gpu.first_failure_detail if gpu is not None else ""
                self.log_msg.emit(
                    f"ENGINE: GPU requested but no usable hardware encoder for "
                    f"{self.video_codec.label} ({detail or 'unavailable'}) — using CPU."
                )

        # Collect all valid files first (for progress tracking)
        # Exclude our own temp intermediates from previous failed runs.
        if self.file_subset is not None:
            # v4.7.0: hybrid lane — the scheduler partitioned the queue.
            all_files = sorted(self.file_subset)
        else:
            all_files = scan_input_files(
                self.in_dir, self.extensions, exclude_dir=self.out_dir
            )
        total = len(all_files)

        if total == 0:
            self.log_msg.emit("INFO: No matching files found in source directory.")
            self.finished_queue.emit(0, 0)
            return

        # Create the per-worker temp dir only once a queue is really
        # running — see _worker_temp_dir (dry-run/cancelled starts must
        # not leave directories behind).
        self._ensure_temp_dir()

        # ── Mode banner ──
        # v4.2.1: mode banner is verbose-only. The user doesn't need
        # to know the worker math — they just need files to encode.
        # use_ffmpeg_fallback is set by the main thread's pre-flight check.
        if self.verbose:
            if self._gpu_encoder:
                self._vlog(
                    f"GPU encode: {self.video_codec.label} via "
                    f"{self._gpu_encoder} ({self._gpu_api.upper()}), CPU decode"
                )
            elif self.use_ffmpeg_fallback:
                self._vlog(
                    f"FFmpeg fallback: {self.video_codec.ffmpeg_encoder} on {phys} cores "
                    f"(single-pass, no chunk-parallel)"
                )
            else:
                # v4.1.0: show the thread budget so the user can verify the
                # intelligent worker math at a glance. e.g. on a 28-thread Xeon:
                #   "Chunk-parallel: 6 workers × 4 threads = 24 active
                #    (28 logical - 4 reserved for OS/UI)"
                active = worker_count * threads_per_worker
                reserved = logical - active
                self._vlog(
                    f"Chunk-parallel: {worker_count} workers × {threads_per_worker} threads "
                    f"= {active} active "
                    f"({logical} logical - {reserved} reserved for OS/UI)"
                )
                if self.max_workers is not None or self.threads_per_worker_override is not None:
                    self._vlog(
                        f"  (overrides: max_workers={self.max_workers!r}, "
                        f"threads_per_worker={self.threads_per_worker_override!r})"
                    )
        self.log_msg.emit(f"Found {total} file(s) to process.")
        self._vlog(f"Temp dir: {self._temp_dir}")
        # v4.13.0: prune stale resume caches before the queue starts, so
        # an abandoned batch does not pin disk forever.
        if self.resumable:
            _resume_gc(log_fn=lambda m: self.log_msg.emit(m))

        # ── Pre-scan: show each file's source → output resolution ──
        # v4.2.1: resolution map is verbose-only.
        needs_scale = (
            self.resolution.width is not None
            and self.resolution.height is not None
        )
        if self.verbose:
            if needs_scale:
                self._vlog(f"Output resolution: {self.resolution.width}x{self.resolution.height} ({self.resolution.aspect_label})")
            else:
                self._vlog("Output resolution: Original (no scaling)")
            self._vlog("─── FILE RESOLUTION MAP ───")
        self._file_res_map: dict[Path, tuple] = {}  # file -> (src_w, src_h, out_w, out_h)
        if self.env.ffprobe_path:
            for f in all_files:
                info = self._ffprobe_info(f)
                sw, sh = None, None
                if info:
                    for s in info.get("streams", []):
                        if s.get("codec_type") == "video":
                            sw = int(s.get("width", 0) or 0)
                            sh = int(s.get("height", 0) or 0)
                            break
                if sw and sh:
                    ow, oh = (self.resolution.width, self.resolution.height) if needs_scale else (sw, sh)
                    self._file_res_map[f] = (sw, sh, ow, oh)
                    if self.verbose:
                        arrow = "->" if needs_scale else "="
                        action = "" if needs_scale or sw == ow else " (no change)"
                        self._vlog(f"  {f.name:<40s} {sw:>5}x{sh:<5} {arrow} {ow:>5}x{oh}{action}")
                else:
                    self._file_res_map[f] = (None, None, self.resolution.width if needs_scale else None, self.resolution.height if needs_scale else None)
                    if self.verbose:
                        self._vlog(f"  {f.name:<40s} (unknown resolution)")
        else:
            if self.verbose:
                self._vlog("  (ffprobe unavailable — resolution map skipped)")
        if self.verbose:
            self._vlog("───────────────────────────")

        # ── v5-04: Pre-flight validation pass ──
        # Scan all files with ffprobe BEFORE the encode loop. Report how
        # many are valid vs invalid. This gives the user immediate feedback
        # ("46 files found, 0 valid, 46 invalid") instead of failing one
        # by one over 2 hours. If ALL files are invalid and force=False,
        # abort now — don't waste time entering the encode loop.
        if self.env.ffprobe_path and not self.force:
            valid_count = 0
            invalid_count = 0
            invalid_samples: list[str] = []
            for f in all_files:
                info = self._ffprobe_info(f)
                if info is None:
                    invalid_count += 1
                    if len(invalid_samples) < 3:
                        ft = _identify_file_type(f)
                        invalid_samples.append(f"  {f.name}: {ft}" if ft else f"  {f.name}: (file type unknown)")
                else:
                    has_video = any(s.get("codec_type") == "video" for s in info.get("streams", []))
                    duration = _safe_duration_from_info(info) or 0.0
                    if has_video and duration >= 0.5:
                        valid_count += 1
                    else:
                        invalid_count += 1
                        if len(invalid_samples) < 3:
                            reason = "no video stream" if not has_video else f"too short ({duration:.1f}s)"
                            invalid_samples.append(f"  {f.name}: {reason}")

            # The validation table is user-facing whenever anything is
            # invalid — the counts + samples ARE the actionable
            # diagnostic for the ABORT below. Clean runs (zero invalid)
            # print nothing and stay quiet.
            if invalid_count > 0:
                self.log_msg.emit("─── PRE-FLIGHT VALIDATION ───")
                self.log_msg.emit(f"  Valid files:   {valid_count}")
                self.log_msg.emit(f"  Invalid files: {invalid_count}")
                if invalid_samples:
                    self.log_msg.emit(f"  First {len(invalid_samples)} invalid:")
                    for s in invalid_samples:
                        self.log_msg.emit(s)
                self.log_msg.emit("─────────────────────────────")

            if valid_count == 0 and invalid_count > 0:
                self.log_msg.emit("")
                self.log_msg.emit(
                    f"ABORT: All {invalid_count} file(s) are invalid. "
                    f"Aborting queue — no files to encode."
                )
                self._vlog(
                    "  Common causes: (1) failed yt-dlp downloads (HTML saved as .mp4), "
                    "(2) files on a network mount that's not responding, "
                    "(3) wrong input directory."
                )
                self._vlog(
                    "  Run `file <filename>` on any file to see what it actually is."
                )
                self.fail_count = invalid_count
                self._final_cleanup_sweep()
                self.log_msg.emit(
                    f"QUEUE COMPLETE. Success: 0, Failed: {self.fail_count}."
                )
                self.finished_queue.emit(0, self.fail_count)
                return
            elif invalid_count > 0:
                # v4.2.1: keep the one-line skip notice (user-facing) but
                # drop the empty line — it just wastes vertical space.
                self.log_msg.emit(
                    f"  {invalid_count} invalid file(s) will be skipped."
                )

        scale_filter = inline_scale_filter(self.resolution) if needs_scale else ""

        # v6-06: Start keep-awake (systemd-inhibit + optional mouse nudge)
        self._encode_start_time = time.monotonic()
        self._keepawake.start()
        try:
            try:
                for idx, file_path in enumerate(all_files, 1):
                    if self._stop:
                        self.log_msg.emit(
                            "STOP: Aborted by user."
                            if not self._aborted_by_failures else
                            "ABORT: Stopped by consecutive-failure guard."
                        )
                        break

                    # v6-06: Update keep-awake ETA before each file.
                    # ETA = (avg time per file so far) × (remaining files)
                    processed = idx - 1
                    if processed > 0:
                        elapsed = time.monotonic() - self._encode_start_time
                        avg_per_file = elapsed / processed
                        remaining = total - processed
                        self._keepawake.update_eta(avg_per_file * remaining)
                    else:
                        self._keepawake.update_eta(None)  # unknown for first file

                    try:
                        self._process_one_file(file_path, idx, total, worker_count, needs_scale, scale_filter)
                    except Exception as exc:
                        # A worker thread has no caller to propagate to —
                        # an unhandled per-file error must not kill the
                        # queue (or the thread) silently.
                        self.fail_count += 1
                        self._fail_records.append(
                            (file_path.name, f"internal error: {exc!r}")
                        )
                        self.log_msg.emit(
                            f"{self._status_prefix()}FAIL: internal error — {exc!r}"
                        )
                        self._cleanup_current_temps()

            # ── Final cleanup pass: residual sweep ──
            # (runs even when the loop above raised — hence except/finally
            # below rather than a return inside the loop)
            finally:
                try:
                    self._final_cleanup_sweep()
                except Exception:
                    pass  # cleanup is best-effort; never mask the summary

            # ── Deferred source deletion (only after all cleanup is done) ──
            if self._sources_to_delete:
                deleted = 0
                for src in self._sources_to_delete:
                    try:
                        if src.exists():
                            src.unlink()
                            deleted += 1
                    except OSError:
                        # Best-effort: a single un-deletable source must not abort
                        # the rest of the deferred-deletion sweep.
                        pass
                self.log_msg.emit(f"CLEANED: Removed {deleted} source file(s).")
                self._sources_to_delete.clear()

            # v4.2.1: single final summary line — no mode prefix.
            # v4.3.0: include skipped count when > 0.
            if self.skipped_count > 0:
                self.log_msg.emit(
                    f"QUEUE COMPLETE. Success: {self.success_count}, "
                    f"Failed: {self.fail_count}, Skipped: {self.skipped_count}."
                )
            else:
                self.log_msg.emit(
                    f"QUEUE COMPLETE. Success: {self.success_count}, Failed: {self.fail_count}."
                )
            # v4.13.0: failure roll-up — the reason per failed file, so a
            # finished queue answers "why" without scrolling back through
            # the whole log.
            records = getattr(self, "_fail_records", None) or []
            if records:
                self.log_msg.emit("  Failed files:")
                shown = records[:10]
                for name, reason in shown:
                    self.log_msg.emit(f"    {name} — {reason}")
                if len(records) > len(shown):
                    self.log_msg.emit(
                        f"    (+{len(records) - len(shown)} more — see log above)"
                    )
        except Exception as exc:
            # Last resort: the UI's START/STOP/rebuild controls only
            # unlock when finished_queue arrives — swallowing this
            # exception without emitting would strand the window in
            # "RUNNING..." forever.
            self.log_msg.emit(f"INTERNAL ERROR: queue aborted — {exc!r}")
            self.fail_count += 1
        finally:
            # v6-06: Always stop keep-awake, even if the encode loop crashed.
            self._keepawake.stop()
            self.finished_queue.emit(self.success_count, self.fail_count)

    def _process_one_file(self, file_path, idx, total, worker_count, needs_scale, scale_filter):
        """Process a single file end-to-end (validate -> prepare -> encode -> verify).

        Extracted from run() so the per-file control flow is readable.  All
        `continue` statements from the original loop become early `return`s
        here.  The caller (run) simply iterates and re-checks `self._stop` at
        the top of each iteration.

        v4.4.0: the per-file banner is NOT emitted upfront. Instead, each
        terminal status (SKIP / OK / FAIL) emits a SINGLE combined line:
          [N/total] filename — SKIP (already av1/opus)
          [N/total] filename — OK: 1.6MB -> 1.3MB (81%)
          [N/total] filename — FAIL: <reason>
        This halves the log line count for skipped files and makes the
        status visible at a glance without scrolling. The heartbeat
        (every 30s) is the only thing emitted mid-encode.
        """
        self.progress_msg.emit(file_path.name, idx, total)
        # v4.4.0: stash idx/total on self so downstream methods
        # (_verify_and_finalize, _encode_one) can emit combined status
        # lines with the [N/total] filename prefix without changing
        # their call signatures.
        self._current_idx = idx
        self._current_total = total
        self._current_filename = file_path.name
        # v4.4.4: stash scale_filter so _encode_one can inject it into
        # av1an's --ffmpeg-filter-args when self.inline_scale is True.
        self._current_scale_filter = scale_filter or ""
        # v4.13.0: reset per-file context (live-progress totals, active
        # resume cache) — a stale value from the previous file must never
        # leak into this one's encode.
        self._progress_total_seconds = None
        self._progress_base_seconds = 0.0
        self._active_resume_dir = None

        # --- ffprobe pre-validation ---
        # _validate_file uses _status_prefix() for combined log lines,
        # which reads self._current_idx/_current_total set above.
        skip, info, src_w, src_h = self._validate_file(file_path)
        if skip:
            # v5-02: a skip is a failure for consecutive-failure tracking.
            self._check_consecutive_failures(file_path, accepted=False)
            return  # _validate_file already logged SKIP + incremented fail_count

        # --- Determine actual output resolution ---
        # v4.2.1: source/output resolution is verbose-only.
        if self.verbose and src_w and src_h:
            out_w, out_h = src_w, src_h
            if needs_scale:
                out_w, out_h = self.resolution.width, self.resolution.height
            self._vlog(f"  Source: {src_w}x{src_h}  ->  Output: {out_w}x{out_h}")
        elif self.verbose:
            if needs_scale:
                self._vlog(f"  Source: unknown  ->  Output: {self.resolution.width}x{self.resolution.height}")
            else:
                self._vlog(f"  Source: unknown  ->  Output: original")

        # --- Pre-scale / symlink + build output path ---
        prepared = self._prepare_input(file_path, src_w, src_h, needs_scale, scale_filter)
        if prepared is None:
            # v5-02: prepare failure counts for consecutive-failure tracking
            # (but not on a user STOP — same guard as the encode-failure
            # path below; a STOP is not a failure).
            if not self._stop:
                self._check_consecutive_failures(file_path, accepted=False)
            return  # _prepare_input already logged + cleaned up + incremented fail_count
        encode_input, output_f = prepared

        # v4.3.0: skip-existing detection. If the output file already
        # exists with a matching video+audio codec (and matching
        # resolution when scaling was requested), skip the encode
        # entirely. This is the default (--skip-existing); pass
        # --force-reencode to disable. A skip is NOT a failure — it's
        # treated as a successful no-op and tracked in skipped_count.
        # v4.4.0: moved ABOVE the disk-space check so skipped files
        # don't trigger disk-space warnings. A skipped file writes
        # nothing to disk, so warning about free space for it is noise
        # that buries the SKIP status the user actually needs to see.
        # Also: combined into a single log line with the [N/total] prefix.
        if self.skip_existing and self._output_already_encoded(file_path, output_f):
            self.skipped_count += 1
            vcodec = self.video_codec.ffprobe_codec_name or "?"
            acodec = self.audio_profile.ffprobe_codec_name or "?"
            self.log_msg.emit(
                f"[{idx}/{total}] {file_path.name} — SKIP (already {vcodec}/{acodec})"
            )
            # v5-02: a skip counts as a success for consecutive-failure
            # tracking — it's not a failure, and the queue shouldn't
            # auto-abort on a run of skips.
            self._check_consecutive_failures(file_path, accepted=True)
            # Clean up any temps _prepare_input may have created (symlinks
            # for av1an, pre-scaled intermediates). The output file
            # itself is NOT touched.
            self._cleanup_current_temps()
            # Defer source deletion if requested — a skip is a successful
            # transcode from the user's perspective (the output exists
            # and matches their codec selection).
            if self.delete_source:
                self._sources_to_delete.append(file_path)
            return

        # v4.4.0: disk space pre-check for massive files. Warns (does NOT
        # abort) if free space on the output/temp partition is less than
        # the source size. Skipped for files < 1 GB. Runs ONLY for files
        # we're actually about to encode (after the skip-existing check).
        self._check_disk_space(file_path, output_f, needs_scale)

        # v4.4.0: emit the per-file banner HERE (not at the top of
        # _process_one_file) so skipped files don't get a dangling
        # "[N/total] filename" line with no status. The heartbeat will
        # fire during the encode to show progress. The final OK/FAIL
        # status line at the end of the encode will repeat the prefix,
        # but that's fine — it's how the user matches status to file.
        self.log_msg.emit(f"[{idx}/{total}] {file_path.name}")

        # --- Encode ---
        encode_ok = self._encode_one(file_path, encode_input, output_f, worker_count)
        if not encode_ok:
            # ffmpeg fallback path: _ffmpeg_fallback_encode does NOT touch
            # _current_temps or fail_count, so we do both here to match the
            # original `else: self.fail_count += 1; self._cleanup_current_temps()`.
            # av1an path: _encode_one's `finally` already cleaned temps and
            # fail_count was incremented inside _encode_one.
            #
            # STOP exception: when the user clicked STOP mid-encode,
            # _run_with_stop_check returned "stop" and _ffmpeg_fallback_encode
            # returned False WITHOUT incrementing fail_count (a user abort is
            # not a transcode failure).  Honor that here by skipping the
            # fail_count increment when self._stop is set — temp cleanup
            # still runs so we don't leak intermediate files.
            if self.use_ffmpeg_fallback:
                if not self._stop:
                    self.fail_count += 1
                self._cleanup_current_temps()
            # v5-02: encode failure counts for consecutive-failure tracking
            # (but only if not a user STOP — a STOP is not a failure).
            if not self._stop:
                self._check_consecutive_failures(file_path, accepted=False)
            return

        # --- Post-encode verification + finalize ---
        accepted = self._verify_and_finalize(file_path, output_f, encode_input, needs_scale)
        if self.use_ffmpeg_fallback:
            # ffmpeg path always cleans up explicitly at every exit
            # (av1an path already cleaned up via _encode_one's `finally`).
            self._cleanup_current_temps()
        # v4.13.0: a verified output fulfills the resume data's purpose;
        # a REJECTED one means the segments cannot be trusted either.
        if accepted:
            self._release_resume_cache()
        elif getattr(self, "_active_resume_dir", None) is not None:
            shutil.rmtree(self._active_resume_dir, ignore_errors=True)
            self._active_resume_dir = None
        # accepted=True  -> success_count already incremented in _verify_and_finalize.
        # accepted=False -> fail_count already incremented + output unlinked there.

        # v5-02: check for consecutive failures with the same pattern.
        self._check_consecutive_failures(file_path, accepted)

    def _check_consecutive_failures(self, file_path: Path, accepted: bool):
        """v5-02: Track consecutive failures and auto-abort after 3.

        After 3 consecutive failures (regardless of pattern — if 3 files
        in a row fail, something is systematically wrong), auto-abort the
        queue with a clear message. The user can still click STOP to
        abort earlier.

        This prevents the scenario from the user's log: 46 files, all
        failing identically, processed one by one over ~2 hours. With
        this fix, the queue aborts after file 3.
        """
        if accepted:
            self._consecutive_fail_count = 0
            return

        self._consecutive_fail_count += 1
        if self._consecutive_fail_count >= 3 and not self._stop:
            self.log_msg.emit("")
            self.log_msg.emit(
                f"ABORT: {self._consecutive_fail_count} consecutive failures. "
                f"Auto-aborting queue — something is systematically wrong."
            )
            self.log_msg.emit(
                "  The remaining files will likely fail the same way. "
                "Fix the root cause (check the diagnostics above) and retry."
            )
            self.log_msg.emit(
                "  Common root causes: (1) all files are invalid (failed downloads), "
                "(2) av1an/encoder binary is broken, (3) out of disk space, "
                "(4) network mount is down."
            )
            self._stop = True
            # run()'s loop banner distinguishes this from a user STOP.
            self._aborted_by_failures = True

    def _ffprobe_info(self, file_path: Path):
        """ffprobe_validate with a per-worker (path, mtime) cache.

        The pre-scan, pre-flight validation and _validate_file all probe
        the same source file before any encoding starts; the cache turns
        three subprocess spawns per file into one. Anything the worker
        writes (outputs, segments) is probed directly, not through here.
        """
        if not self.env.ffprobe_path:
            return None
        try:
            mtime = file_path.stat().st_mtime
        except OSError:
            return ffprobe_validate(file_path, self.env.ffprobe_path)
        if self._ffprobe_cache is None:
            self._ffprobe_cache = {}
        key = (str(file_path), mtime)
        if key not in self._ffprobe_cache:
            self._ffprobe_cache[key] = ffprobe_validate(
                file_path, self.env.ffprobe_path
            )
        return self._ffprobe_cache[key]

    def _validate_file(self, file_path):
        """ffprobe pre-validation. Returns (skip, info, src_w, src_h).

        skip=True signals the caller to abandon this file — the SKIP log
        line and fail_count increment have already happened here.

        If ffprobe cannot read the file, SKIP it. The encode fails ~99%
        of the time when ffprobe fails (failed download, HTML saved as
        .mp4, truncated, etc.). The `force=True` constructor flag
        overrides this for the rare edge case (rare codec, broken
        container metadata where ffprobe fails but ffmpeg can decode).
        """
        # Reuse pre-scanned dimensions if available, otherwise probe now
        prescan = self._file_res_map.get(file_path)
        src_w, src_h = (prescan[0], prescan[1]) if prescan else (None, None)
        info = None
        if self.env.ffprobe_path:
            info = self._ffprobe_info(file_path)
        if info is None:
            if self.force:
                # User-facing: force skips the validation gate, so the
                # log must show WHICH files are attempting blind encodes
                # — a silent skip hides exactly the failure mode force
                # exists for.
                self.log_msg.emit(
                    f"{self._status_prefix()}WARN: ffprobe could not read "
                    f"{file_path.name} — attempting encode anyway (force=True)."
                )
            else:
                # Identify the file's actual type via `file` command. This
                # reveals "HTML document" (failed yt-dlp download) vs "data"
                # (truncated/encrypted) vs "ISO Media" (valid MP4 that ffprobe
                # just can't parse). Combined single-line status with prefix.
                file_type = _identify_file_type(file_path)
                self.log_msg.emit(f"{self._status_prefix()}SKIP: not a valid video (ffprobe could not read it)")
                if file_type and self.verbose:
                    self._vlog(f"  File type: {file_type}")
                    if "HTML" in file_type or "ASCII" in file_type or "text" in file_type:
                        self._vlog(
                            "  This looks like a text/HTML file, not a video. "
                            "Common cause: failed yt-dlp download (region-locked, "
                            "age-restricted, or removed video). Re-download the file."
                        )
                    elif "data" in file_type:
                        self._vlog(
                            "  File type is 'data' — possibly truncated, encrypted, "
                            "or a partial download. Verify the file plays in mpv/VLC."
                        )
                if self.verbose:
                    self._vlog(
                        "  (Use the Force checkbox to attempt encode anyway.)"
                    )
                self.fail_count += 1
                return (True, None, None, None)
        else:
            duration = _safe_duration_from_info(info) or 0.0
            has_video = any(s.get("codec_type") == "video" for s in info.get("streams", []))
            if not has_video:
                self.log_msg.emit(f"{self._status_prefix()}SKIP: no video stream")
                self.fail_count += 1
                return (True, None, None, None)
            if duration < 0.5:
                self.log_msg.emit(f"{self._status_prefix()}SKIP: too short ({duration:.1f}s)")
                self.fail_count += 1
                return (True, None, None, None)
            # Extract dims if pre-scan didn't have them
            if not src_w or not src_h:
                for s in info.get("streams", []):
                    if s.get("codec_type") == "video":
                        src_w = int(s.get("width", 0) or 0)
                        src_h = int(s.get("height", 0) or 0)
                        break
        return (False, info, src_w, src_h)

    def _prepare_input(self, file_path, src_w, src_h, needs_scale, scale_filter):
        """Pre-scale (if needed) and ensure the av1an work dir lands in temp.

        Returns (encode_input, output_f) on success, or None on failure
        (after logging + cleaning up current temps + incrementing fail_count).
        """
        # --- Pre-scale with ffmpeg if target resolution selected ---
        # ALL intermediates (scaled files, av1an work dirs) go to the app
        # temp directory so the user's video folders stay clean.
        encode_input = file_path

        # v4.6.0: pre-scale ONLY on the av1an path. The pure-ffmpeg path
        # (the default, and the only path NVENC can run on) scales inline
        # via the -vf args in _ffmpeg_fallback_encode — the intermediate
        # existed solely because VapourSynth source plugins choke on some
        # inputs ffmpeg handles fine. Skipping it on the ffmpeg path
        # removes the entire class of large-file failures: no 0.5-0.8x
        # source-size temp file, no extra full encode pass, and no
        # pre-scale timeout on long/high-bitrate sources.
        if needs_scale and not self.inline_scale and not self.use_ffmpeg_fallback:
            try:
                temp_scaled = _temp_path_for(file_path, ".scaled_tmp.mkv", worker_dir=self._temp_dir)
                self._current_temps.append(temp_scaled)
                # Use libx265 CRF 16 (visually lossless) for the intermediate —
                # NOT ffv1 (unsupported by VapourSynth source plugins: bestsource,
                # ffms2, lsmash — produces empty pipe → "Fatal: Failed to open
                # input file") and NOT CRF 0 (mathematically lossless → 2-4×
                # source size; a 20GB BluRay rip produced a 60-80GB intermediate
                # and crashed the encode with disk-exhaustion errors that
                # presented as cryptic "ffmpeg error (rc=234)" messages).
                # CRF 16 is transparent for archival purposes (~0.5-0.8× source
                # size) and HEVC-in-MKV is universally supported by every VS plugin.
                # For an even faster path that skips the intermediate entirely,
                # see the inline_scale option (passes scale filter to av1an via
                # --ffmpeg-filter-args).
                scale_cmd = [
                    self.env.ffmpeg_path,
                    "-i", str(file_path),
                    "-vf", scale_filter,
                    "-c:v", "libx265",
                    "-crf", "16",            # visually lossless — was 0 (mathematically lossless)
                    "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p",   # force 8-bit 4:2:0
                    "-y",
                    str(temp_scaled),
                ]
                # v4.2.1: Scaling notice is verbose-only.
                self._vlog(f"  Scaling {src_w or '?'}x{src_h or '?'} -> {self.resolution.width}x{self.resolution.height}...")
                # v4.6.0: run via _run_with_stop_check with the full
                # per-file timeout. The old flat
                # subprocess.run(timeout=1800) killed pre-scaling of
                # long/high-bitrate sources at exactly 30 minutes
                # ("FAIL: pre-scale error: Command ... timed out") — a
                # guaranteed large-file failure that also ignored the
                # STOP button for the whole intermediate pass.
                scale_status, scale_rc, _s_out, scale_err = self._run_with_stop_check(
                    scale_cmd, timeout=self.encode_timeout, log_prefix="  ",
                )
                if scale_status == "stop":
                    # User aborted — clean up the partial intermediate and
                    # bail WITHOUT counting a failure (a STOP is not an
                    # encode failure; the queue loop breaks next iteration).
                    self._cleanup_current_temps()
                    return None
                if scale_status == "timeout":
                    self._fail(
                        f"{self._status_prefix()}FAIL: pre-scale timeout "
                        f"(exceeded {self.encode_timeout}s limit)"
                    )
                    temp_scaled.unlink(missing_ok=True)
                    self._cleanup_current_temps()
                    self.fail_count += 1
                    return None
                if scale_status == "ok" and scale_rc == 0 and temp_scaled.exists():
                    encode_input = temp_scaled
                    scaled_size = temp_scaled.stat().st_size / 1_048_576
                    # v4.2.1: verbose-only
                    self._vlog(f"  Pre-scale OK ({scaled_size:.1f} MB intermediate)")
                else:
                    stderr_snip = _ffmpeg_error_tail(scale_err, max_chars=200)
                    # v4.2.1: keep user-facing FAIL but shorten; stderr verbose-only
                    self._fail(
                        f"{self._status_prefix()}FAIL: pre-scale failed (rc={scale_rc})"
                    )
                    if stderr_snip.strip():
                        self._vlog(f"  ffmpeg stderr: {stderr_snip.strip()}")
                    temp_scaled.unlink(missing_ok=True)
                    self._cleanup_current_temps()
                    self.fail_count += 1
                    return None
            except (OSError, subprocess.SubprocessError) as e:
                # v4.2.1: keep user-facing but shorten
                self._fail(f"{self._status_prefix()}FAIL: pre-scale error: {e}")
                self._cleanup_current_temps()
                self.fail_count += 1
                return None

        # --- Ensure av1an work dir lands in the temp directory ---
        # av1an creates its work dir as {input_path}.av1an by default.
        # We do NOT use av1an's --temp flag because it causes "Error: End of file"
        # during scene detection when the input file is in the same directory
        # as --temp (av1an 0.5.2-unstable).  Instead, we ensure the -i argument
        # always points into the temp dir (pre-scaled files already live there;
        # for no-scale we create a symlink).
        if not encode_input.is_relative_to(self._temp_dir):
            symlink_path = _temp_path_for(file_path, encode_input.suffix, worker_dir=self._temp_dir)
            try:
                symlink_path.unlink(missing_ok=True)
                symlink_path.symlink_to(file_path.resolve())
                self._current_temps.append(symlink_path)
                encode_input = symlink_path
            except OSError as e:
                self.log_msg.emit(
                    f"  WARN: Could not create symlink in temp dir: {e}. "
                    f"av1an work dir will be created next to source file."
                )
        # Track the work dir where av1an will actually create it
        av1an_work = Path(f"{encode_input}.av1an")
        self._current_temps.append(av1an_work)

        # --- Build output path (preserve directory structure) ---
        rel_path = file_path.relative_to(self.in_dir)
        target_dir = self.out_dir / rel_path.parent
        target_dir.mkdir(parents=True, exist_ok=True)

        ext = self.container.ext
        # v4.10.0: scrub stale codec/container tags (and this app's own
        # earlier suffixes) from the source stem — a title that still
        # says x264/webm on an AV1/MKV output misdescribes the archive.
        stem = clean_title(file_path.stem)
        if stem != file_path.stem:
            self._vlog(f"  Title: '{file_path.stem}' -> '{stem}'")
        # Always add resolution suffix when a target resolution is selected
        res_suffix = f"_{self.resolution.width}x{self.resolution.height}" if needs_scale else ""
        output_f = target_dir / f"{stem}{res_suffix}_archived.{ext}"

        return (encode_input, output_f)

    def _check_disk_space(self, file_path: Path, output_f: Path, needs_scale: bool) -> None:
        """v4.4.0: Warn if free disk space is less than the encode will need.

        v4.6.0: SEVERE warnings (free space below the source size on the
        partition we're about to write a big intermediate/output to) are
        now USER-FACING — they were verbose-only, so in the default quiet
        mode a batch that was going to die with "No space left on device"
        partway through gave zero advance notice. That silent failure was
        one of the "large files just fail" reports: small files fit in
        the remaining space, big ones didn't. Marginal advice (the 2-3x
        intermediate estimate) stays verbose-only.
        """
        try:
            src_size = file_path.stat().st_size
        except OSError:
            return  # can't stat source — skip the check
        if src_size < 1_073_741_824:  # < 1 GB — skip check for small files
            return
        src_gb = src_size / 1_073_741_824
        # Check output partition — severe when free < source size
        # (the encoded output is usually smaller, but the ffmpeg/av1an
        # buffer cache plus a same-partition temp can eat the difference).
        try:
            out_usage = shutil.disk_usage(output_f.parent)
            out_free_gb = out_usage.free / 1_073_741_824
            if out_free_gb < src_gb:
                self.log_msg.emit(
                    f"  WARN: low disk space on output ({out_free_gb:.1f} GB free, "
                    f"source is {src_gb:.1f} GB) — encode may fail partway through"
                )
            elif self.verbose and out_free_gb < src_gb * 2:
                self._vlog(
                    f"  WARN: output space getting tight ({out_free_gb:.1f} GB free, "
                    f"source is {src_gb:.1f} GB)"
                )
        except OSError:
            pass  # can't check — skip
        # When scaling on the av1an path, also check the temp partition
        # (the CRF-16 intermediate can be ~1x source size). The ffmpeg
        # path scales inline (no intermediate), so no temp warning there.
        if needs_scale and not self.use_ffmpeg_fallback:
            try:
                tmp_usage = shutil.disk_usage(self._temp_dir)
                tmp_free_gb = tmp_usage.free / 1_073_741_824
                # Severe: free temp space below the source size means the
                # intermediate will likely not fit → user-facing warning.
                if tmp_free_gb < src_gb:
                    self.log_msg.emit(
                        f"  WARN: low disk space on temp ({tmp_free_gb:.1f} GB free, "
                        f"source is {src_gb:.1f} GB) — the scale intermediate "
                        f"may not fit. Free space or enable 'Inline scale'."
                    )
                elif self.verbose and tmp_free_gb < src_gb * 2:
                    self._vlog(
                        f"  WARN: temp space getting tight ({tmp_free_gb:.1f} GB free, "
                        f"lossless intermediate may need ~{src_gb * 2:.1f} GB) — "
                        f"consider scaling to a smaller resolution or freeing space"
                    )
            except OSError:
                pass

    def _output_already_encoded(self, file_path: Path, output_f: Path) -> bool:
        """v4.3.0: Check if output_f already exists with a matching codec.

        Returns True (skip the encode) when ALL of the following hold:
          - output_f exists on disk
          - ffprobe can read it (not corrupt)
          - video stream codec_name matches self.video_codec.ffprobe_codec_name
          - audio stream codec_name matches self.audio_profile.ffprobe_codec_name
            (when both the profile and the file have an audio stream)
          - if scaling was requested, output resolution matches the target
          - v4.12.0: the output is COMPLETE — duration ≥95% of the source
            where both probe, and a tail-packet probe finds data near the
            claimed end (a partial file probes as the right codec, and an
            MKV cut mid-write reports its full claimed duration in the
            header, so codec matching alone cannot tell)

        Returns False (proceed with encode) otherwise — including when
        ffprobe is unavailable, the file is unreadable, or any codec
        mismatch is detected. In the False cases, the encode will
        overwrite the existing output (treats it as stale/corrupt).

        CRF/preset are NOT verified because they're encoder settings
        not reliably stored in container metadata. The user must use
        --force-reencode if they want to re-encode at a different CRF
        with the same codec.
        """
        if not output_f.exists():
            return False
        if not self.env.ffprobe_path:
            # Can't verify codec — be safe and re-encode.
            return False
        info = ffprobe_validate(output_f, self.env.ffprobe_path)
        if info is None:
            # File exists but unreadable — treat as needing re-encode.
            return False
        streams = info.get("streams", [])
        vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
        astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        if not vstream:
            return False
        # Video codec check.
        expected_v = self.video_codec.ffprobe_codec_name
        if expected_v and vstream.get("codec_name") != expected_v:
            return False
        # Audio codec check (only if both profile and file have audio).
        expected_a = self.audio_profile.ffprobe_codec_name
        if expected_a and astream:
            if astream.get("codec_name") != expected_a:
                return False
        # Resolution check (only when scaling was requested).
        if self.resolution.width is not None and self.resolution.height is not None:
            actual_w = int(vstream.get("width", 0) or 0)
            actual_h = int(vstream.get("height", 0) or 0)
            if actual_w != self.resolution.width or actual_h != self.resolution.height:
                return False
        # Completeness check: a PARTIAL output (encode killed by timeout,
        # OOM, power loss) still probes as the right codec — and an MKV cut
        # mid-write reports its full claimed duration in the header — so
        # codec matching alone would skip a truncated archive forever.
        # This is the "large files never re-encode after one bad run" trap.
        src_duration = (
            ffprobe_duration(file_path, self.env.ffprobe_path)
            if self.env.ffprobe_path else None
        )
        if not _output_is_complete(output_f, self.env.ffprobe_path, src_duration):
            self._vlog(
                f"  Existing output looks truncated (tail probe) — re-encoding."
            )
            return False
        return True

    def _can_ffmpeg_fallback(self) -> bool:
        """v6-01: Check if ffmpeg has the encoder for this codec.

        Returns True if ffmpeg can encode with this codec's ffmpeg_encoder
        (e.g. libsvtav1, libvpx-vp9, libx265), False otherwise.
        Used to decide whether to retry a failed av1an encode with ffmpeg.
        """
        ffmpeg_enc = self.video_codec.ffmpeg_encoder
        lib_key = ffmpeg_lib_key_for(ffmpeg_enc)
        return bool(self.env.ffmpeg_libs.get(lib_key, False))

    def _encode_one(self, file_path, encode_input, output_f, worker_count,
                    chunk_method=None):
        """Dispatch to ffmpeg fallback or av1an. Returns True if encode succeeded.

        ffmpeg fallback: delegates to _ffmpeg_fallback_encode (which itself
        performs the size >=5% integrity check and unlinks bad output).  No
        temp cleanup or fail_count increment happens here for this path —
        _process_one_file handles both at the call site, matching the original.

        av1an: builds and runs the av1an command, performs the size >=5% check
        inline, and wraps everything in try/except/finally so temps are always
        cleaned up via _cleanup_current_temps() — matching the original.  On
        every failure path here, fail_count is incremented inside this method.

        v4.0.0: *chunk_method* is an explicit override used by the y4m-pipe-break
        retry path. When None, the method falls back to
        ``env.av1an_flags["chunk_method_override"]`` (set by env_probe or by
        a previous retry) or av1an's auto-selection. When av1an fails with the
        "Failed to read y4m frame delimiter" pattern (Hybrid chunk method on
        phone-recorded MP4s with sparse keyframes), this method recursively
        retries with ``chunk_method="select"`` and caches that choice so
        subsequent files skip the wasted first attempt.
        """
        # ── Choose encode path: av1an or ffmpeg fallback ──
        if self.use_ffmpeg_fallback:
            # ── Pure ffmpeg encode path ──
            # v4.2.1: Mode banner is verbose-only.
            self._vlog(f"  Mode: ffmpeg ({self.video_codec.ffmpeg_encoder})")
            return self._ffmpeg_fallback_encode(
                file_path, encode_input, output_f,
            )

        # ── av1an encode path (original) ──
        # Resolve encoder name with probe data
        enc = self.video_codec.av1an_encoder
        if enc in ("svt_av1", "svt") and "svt_name" in self.env.av1an_flags:
            enc = self.env.av1an_flags["svt_name"]

        # Build params via config table (no if/else).
        # v4.1.2: do NOT inject --threads into av1an's --video-params.
        # SvtAv1EncApp (the standalone CLI av1an invokes per-chunk) does
        # not accept --threads — only --lp (logical processors). Injecting
        # --threads produced "Unprocessed tokens: --threads" → every
        # chunk failed 3x → no av1an output. Thread capping is done via
        # av1an's --workers flag (chunk-parallel count) and via -threads
        # in the ffmpeg fallback path (where libsvtav1 is a library).
        v_params = self.video_codec.params_fn(self.crf, self.preset_val)

        # Audio params: dual-pass normalization per file, or simple volume.
        # v4.12.0: libopus layout normalizer leads the chain (see
        # OPUS_LAYOUT_FILTER) — DTS/EAC3/AC3 sources decode to 5.1(side),
        # which libopus rejects outright.
        audio_parts = list(self.audio_profile.params)
        af_chain = _audio_filter_chain(self.audio_profile)
        if abs(self.audio_level_db) > 0.01:
            per_file_gain = self._analyze_audio_loudness(file_path)
            if per_file_gain is not None and abs(per_file_gain) > 0.01:
                af_chain.append(f"volume={per_file_gain:+.1f}dB")
            else:
                # Fallback to knob's static value if analysis failed
                static_db = f"{self.audio_level_db:+.1f}".replace("+", "")
                af_chain.append(f"volume={static_db}dB")
                # v4.2.1: verbose-only
                self._vlog(f"  Audio: static gain {self.audio_level_db:+.1f} dB (analysis unavailable)")
        if af_chain:
            audio_parts.extend(["-af", ",".join(af_chain)])

        audio_str = " ".join(audio_parts)

        cmd = [
            self.env.av1an_path,
            "-i", str(encode_input),
            self.env.av1an_flags.get("worker", "--workers"), str(worker_count),
        ]

        # Chunk method: explicit arg (retry) > env override > av1an auto.
        # v4.0.0: when av1an auto-selects Hybrid (default when no VS source
        # plugins are installed), phone-recorded MP4s with sparse keyframes
        # fail with "Failed to read y4m frame delimiter". The retry path
        # passes chunk_method="select" which uses VapourSynth's select()
        # filter — slower but reliable.
        effective_chunk_method = (
            chunk_method
            or self.env.av1an_flags.get("chunk_method_override")
        )
        if effective_chunk_method:
            cmd.extend(["--chunk-method", effective_chunk_method])
        # v4.2.1: chunk-method banner is verbose-only.
        self._vlog(
            f"  Chunking: {effective_chunk_method or 'auto'} "
            f"(av1an default if no override)"
        )

        # v4.4.4: inline scale — when enabled and a target resolution is
        # selected, pass the scale/pad filter chain directly to av1an via
        # --ffmpeg-filter-args. This skips the CRF-16 intermediate encode
        # entirely (zero temp disk usage for the scaling step) at the cost
        # of running the filter on every chunk-extraction pass. The
        # default (inline_scale=False) uses the pre-scale intermediate,
        # which is more robust across av1an/VapourSynth versions but
        # requires the extra encode pass and 0.5-0.8× source size of temp
        # disk space for the intermediate.
        if self.inline_scale and self._current_scale_filter:
            cmd.extend(["--ffmpeg-filter-args", self._current_scale_filter])
            self._vlog(
                f"  Inline scale: enabled (filter passed via "
                f"--ffmpeg-filter-args, no intermediate file)"
            )

        cmd.extend([
            "--encoder", enc,
            self.env.av1an_flags.get("video_params", "--video-params"), v_params,
            self.env.av1an_flags.get("audio_params", "--audio-params"), audio_str,
            "--concat", self.env.av1an_flags.get("concat_method", "ffmpeg"),
            "-o", str(output_f),
        ])

        # v4.2.1: CMD: line is verbose-only (debugging).
        self._vlog(f"  CMD: {' '.join(cmd)}")

        try:
            result = self._run_with_stop_check(
                cmd, env=_av1an_env(), timeout=self.encode_timeout, log_prefix="  ",
            )
            status, rc, stdout, stderr = result

            if status == "stop":
                # User requested STOP — do NOT increment fail_count (the
                # user explicitly chose to abort, it isn't a transcode
                # failure).  Remove partial output.  self._stop is already
                # True (set by the UI thread), so the orchestrator's
                # queue loop will break on the next iteration and emit
                # "STOP: Aborted by user."
                output_f.unlink(missing_ok=True)
                return False
            if status == "timeout":
                self.fail_count += 1
                # Remove the partial output (same rationale as the ffmpeg
                # timeout path — a truncated file probes as the right codec
                # and would be skip-existing'd forever).
                output_f.unlink(missing_ok=True)
                # v4.2.1: keep user-facing timeout message but shorten it.
                self._fail(f"{self._status_prefix()}FAIL: timeout (exceeded {self.encode_timeout}s limit)")
                self.log_msg.emit(
                    f"  Long CPU encodes can exceed the limit — raise it with "
                    f"--timeout SECONDS (currently {self.encode_timeout}s)."
                )
                return False

            # status == "ok" — wrap in CompletedProcess so the downstream
            # returncode check, diagnostic dump, and pattern matching are
            # byte-for-byte unchanged.
            res = subprocess.CompletedProcess(cmd, rc, stdout, stderr)

            if res.returncode == 0 and output_f.exists():
                src_size = file_path.stat().st_size
                out_size = output_f.stat().st_size
                ratio = out_size / src_size if src_size > 0 else 0

                # Integrity gate: 1KB absolute minimum. A valid container
                # header alone is ~1KB; anything below is definitely corrupt.
                # The duration check in _verify_and_finalize (≥95% of source
                # duration) is the real quality gate for high-bitrate sources.
                if out_size > 1024:
                    # Success — resolution/duration/subtitle/finalize happen
                    # in _verify_and_finalize (called by _process_one_file).
                    return True
                else:
                    self.fail_count += 1
                    self._fail(
                        f"{self._status_prefix()}FAIL: output too small ({out_size / 1024:.0f} KB)"
                    )
                    # Remove corrupt output
                    output_f.unlink(missing_ok=True)
                    return False
            else:
                stderr_full = res.stderr or ""
                # v4.6.0: scan stdout too. av1an routes chunk-retry
                # noise (encoder stderr dumps, FRAME MISMATCH lines)
                # to stdout, so pattern-matching on stderr alone missed
                # the biggest real-world failure mode (see the FRAME
                # MISMATCH pattern below).
                combined_out = stderr_full + "\n" + (res.stdout or "")
                # v6: Don't increment fail_count yet — we may retry with
                # ffmpeg fallback below. Only increment if the retry also
                # fails (or no retry is possible).
                # v4.4.2: move the FAIL line to _vlog. If the ffmpeg
                # fallback succeeds, the user sees OK. If it also fails,
                # the RETRY FAIL path emits a user-facing FAIL. This way
                # the user doesn't see a confusing "FAIL then OK" for
                # files that av1an choked on but ffmpeg handled.
                self._vlog(
                    f"{self._status_prefix()}av1an failed (exit code {res.returncode}) — attempting ffmpeg fallback"
                )
                self._vlog("  ─── av1an stderr (last 25 lines) ───")
                stderr_lines = stderr_full.splitlines()
                for line in stderr_lines[-25:]:
                    self._vlog(f"  {line}")
                self._vlog("  ────────────────────────────────────")

                # Detect known av1an crash patterns and provide actionable fixes.
                # Pattern table — add new patterns here, no nested ifs below.
                # SEI CERT MSC04-C spirit: single source of truth for diagnostics.
                #
                # v5-03: Added "missing field `streams`" pattern — this is
                # the error av1an emits when its internal ffprobe call
                # returns JSON without a streams field, i.e. the input file
                # is not a valid video. Also added `file` command output
                # to the diagnostic so the user immediately sees "HTML
                # document" (failed yt-dlp download) instead of guessing.
                error_patterns: tuple[tuple[str, str, tuple[str, ...], bool], ...] = (
                    (
                        "Failed to get VSScript API",
                        "av1an cannot initialize VapourSynth — the binary was "
                        "compiled against a different VapourSynth version than "
                        "what is currently installed.",
                        (
                            "  FIX (Arch): yay -S av1an  OR  cargo install av1an --force --locked",
                            "  FIX (Debian): sudo apt install vapoursynth libvapoursynth-script-dev av1an",
                            "  FIX (other): rebuild av1an against current VapourSynth",
                            "  VapourSynth R77+ changed the VSScript API; av1an must be recompiled.",
                        ),
                        True,  # stop queue — every file will hit the same crash
                    ),
                    (
                        "No usable encoder found",
                        "av1an cannot find the encoder binary (SvtAv1EncApp / vpxenc / x265).",
                        (
                            "  Verify the encoder is installed and in PATH.",
                            "  Arch: pacman -S svt-av1 libvpx-tools x265",
                            "  Debian: apt install svt-av1 libvpx-tools x265",
                        ),
                        True,
                    ),
                    # v6-02: av1an scene-detection panic — per-file, not systematic.
                    (
                        "split scores is not empty",
                        "av1an panicked during scene detection (known av1an bug). "
                        "This is a per-file issue — the video content triggered a "
                        "Rust panic in av1an's split module. Will retry with ffmpeg.",
                        (
                            "  This is an av1an internal bug, not a file corruption issue.",
                            "  The file is a valid video — ffmpeg can encode it directly.",
                        ),
                        False,  # don't stop queue — retry with ffmpeg fallback
                    ),
                    (
                        "missing field `streams`",
                        "av1an's internal ffprobe call could not parse this file — "
                        "the file is not a valid video container. This is NOT an "
                        "av1an or ffmpeg bug; the input file itself is invalid.",
                        (
                            "  The file is likely a failed yt-dlp download (HTML error",
                            "  page saved as .mp4), a truncated download, or not a video",
                            "  at all. Run `file <filename>` to confirm.",
                        ),
                        False,  # don't stop queue — other files may be valid
                    ),
                    (
                        "Invalid data found when processing input",
                        "ffmpeg cannot read this input file — the file is corrupt, "
                        "truncated, or not a valid video container.",
                        (
                            "  Run `file <filename>` to see what the file actually is.",
                            "  If it's 'HTML document' or 'ASCII text', it's a failed",
                            "  yt-dlp download — re-download the source video.",
                            "  If it's 'data', the file may be truncated or encrypted.",
                        ),
                        False,
                    ),
                    (
                        "Error: End of file",
                        "av1an hit EOF during scene detection — usually a VapourSynth "
                        "source plugin issue with the intermediate file.",
                        (
                            "  Try a different --chunk-method (override via env probe).",
                            "  If pre-scaling, ensure the intermediate is libx265 CRF 0 (not ffv1).",
                        ),
                        False,
                    ),
                    (
                        "could not open input",
                        "av1an cannot read this input file — possibly corrupt or "
                        "an unsupported codec for the VapourSynth source plugin.",
                        (
                            "  Try playing the file with ffplay to verify it's not corrupt.",
                            "  Run: ffmpeg -i <file> -f null -  to see the decode error.",
                        ),
                        False,
                    ),
                    # v4.0.0: y4m pipe break — Hybrid chunk method can't handle
                    # files with sparse keyframes. This is the "works up until
                    # near the end, never saves chunks into a full file" bug.
                    # The encoder prints a SUMMARY block (it ran briefly on
                    # partial data before the pipe broke), which looks like
                    # a "concat failure" but is not one. The
                    # retry path switches to --chunk-method select which
                    # extracts frames one-by-one via VapourSynth's select()
                    # filter, avoiding the keyframe-alignment issue.
                    (
                        "Failed to read y4m frame delimiter",
                        "av1an's chunk extractor produced a broken y4m pipe — "
                        "the source's keyframe layout doesn't align with scene "
                        "boundaries. This is the Hybrid chunk method's known "
                        "failure mode for phone-recorded MP4s with sparse "
                        "keyframes (only I-frames every 5-10s). The encoder "
                        "printed a SUMMARY block because it ran briefly on "
                        "partial data before the pipe broke — this is NOT a "
                        "concat failure.",
                        (
                            "  Will retry with --chunk-method select (VapourSynth",
                            "  select() filter), which extracts frames one-by-one",
                            "  and avoids the keyframe-alignment issue.",
                            "  This is per-file, not systematic — subsequent files",
                            "  use select automatically.",
                        ),
                        False,  # don't stop queue — retry with select chunk method
                    ),
                    # v4.6.0: ffmpeg ≥ 7 removed the -vsync option that
                    # av1an's segment/hybrid chunk extraction passes to
                    # ffmpeg. Every segment-based chunk dies immediately
                    # ("Unrecognized option 'vsync'." → empty y4m pipe →
                    # chunk fails 3x). Verified on ffmpeg 9.0.2 + av1an
                    # 0.5.2. select (or a VS source plugin method) is the
                    # only working chunking on these systems.
                    (
                        "Unrecognized option 'vsync'",
                        "av1an's segment/hybrid chunk extraction calls "
                        "`ffmpeg -vsync`, which ffmpeg 7+ removed. Every "
                        "segment-based chunk fails instantly on this system.",
                        (
                            "  FIX: install a VapourSynth source plugin so av1an",
                            "  stops using ffmpeg segmenting: bestsource/ffms2/",
                            "  lsmash (e.g. on Arch: vapoursynth-plugin-bs).",
                            "  Alternatively stay on the default ffmpeg-only path",
                            "  (it doesn't use av1an chunking at all).",
                        ),
                        False,  # per-file — the select override keeps other files working
                    ),
                    # v4.6.0: frame-count drift between av1an's chunk
                    # manifest and what the encoder actually produced.
                    # av1an retries the chunk 3x, then shuts the worker
                    # down with the baffling "encoder crashed: exit
                    # status: 0" (exit 0 because the encode itself
                    # succeeded — on partial data). This was the dominant
                    # large-file failure in the 2026-07-13 av1an log; without
                    # this entry it lands in "Unknown av1an failure".
                    (
                        "FRAME MISMATCH",
                        "av1an's chunk manifest expected a different frame count "
                        "than the encoder produced — chunk-extraction drift on "
                        "sources with sparse/irregular keyframes. The encode "
                        "itself exits 0 (it ran on partial data), which av1an "
                        "reports as 'encoder crashed: exit status: 0'.",
                        (
                            "  Will retry with --chunk-method select, which",
                            "  extracts exact frame ranges and cannot drift.",
                            "  This is per-file, not systematic — subsequent",
                            "  files use select automatically.",
                        ),
                        False,  # don't stop queue — retry with select chunk method
                    ),
                )
                diagnosis_emitted = False
                for marker, summary, fixes, stop_queue in error_patterns:
                    # v4.6.0: scan stdout + stderr (FRAME MISMATCH and
                    # encoder dumps land in stdout).
                    if marker.lower() in combined_out.lower():
                        # User-facing: a DIAGNOSIS explains a FAILED
                        # encode attempt — hiding it behind --verbose
                        # leaves a bare FAIL line (or a silent
                        # fallback rescue) with no root cause.
                        self.log_msg.emit("")
                        self.log_msg.emit(f"DIAGNOSIS: {summary}")
                        for fix in fixes:
                            self.log_msg.emit(fix)
                        # v5-03: run `file` on the input to tell the user
                        # what the file actually is. This is especially
                        # useful for "missing field streams" and "Invalid
                        # data found" — the user immediately sees "HTML
                        # document" instead of guessing.
                        if marker in ("missing field `streams`",
                                      "Invalid data found when processing input",
                                      "could not open input"):
                            file_type = _identify_file_type(file_path)
                            if file_type:
                                self._vlog(f"  File type: {file_type}")
                                if "HTML" in file_type or "ASCII" in file_type or "text" in file_type:
                                    self._vlog(
                                        "  → This is a TEXT file, not a video. "
                                        "Failed yt-dlp download — re-download the source."
                                    )
                                elif "data" in file_type and "ISO Media" not in file_type:
                                    self._vlog(
                                        "  → File type is 'data' — truncated, encrypted, "
                                        "or partial download."
                                    )
                        if stop_queue:
                            self._stop = True
                            # v4.2.1: STOP reason stays user-facing — the user
                            # needs to know why the queue aborted.
                            self.log_msg.emit(
                                f"  STOP: skipping remaining files ({marker} issue)"
                            )
                        diagnosis_emitted = True
                        break

                if not diagnosis_emitted:
                    # No known pattern matched — show the user where to look.
                    # v6-03: detect "encoder SUMMARY in stderr + non-zero exit"
                    # — the encoder succeeded but av1an failed to produce output.
                    # This is the "chunks but never saves a file" pattern caused
                    # by av1an's concat step failing.
                    # v4.0.0: only treat as concat failure when y4m break is NOT
                    # present. The y4m break pattern (above) emits its own
                    # diagnosis and triggers a retry with --chunk-method select.
                    # The SUMMARY block appears in both cases (encoder ran
                    # briefly before failing), so we must check for the y4m
                    # marker to avoid misdiagnosing chunk-extraction failures
                    # as concat failures.
                    # v4.2.1: all DIAGNOSIS verbose-only.
                    if ("SUMMARY" in stderr_full
                            and "Average Speed" in stderr_full
                            and "Failed to read y4m frame delimiter" not in combined_out
                            and "FRAME MISMATCH" not in combined_out):
                        self._vlog("")
                        self._vlog(
                            "DIAGNOSIS: SVT-AV1 encoder completed successfully (SUMMARY"
                            " block found in stderr), but av1an failed to produce the"
                            " output file. This is an av1an concat failure — the encoder"
                            " did its job but av1an's post-encode merge step crashed."
                        )
                        self._vlog(
                            "  This is a known av1an bug on short videos (1-2 scenes)"
                            " where concat of a single chunk fails. Will retry with"
                            " ffmpeg fallback."
                        )
                    else:
                        self._vlog("")
                        self._vlog(
                            "DIAGNOSIS: Unknown av1an failure. Inspect the full stderr above."
                        )
                        # v5-03: run `file` on the input as a fallback diagnostic.
                        file_type = _identify_file_type(file_path)
                        if file_type:
                            self._vlog(f"  File type: {file_type}")
                        self._vlog(
                            "  Common causes: (1) out of disk space in temp dir, "
                            "(2) AV1 concat failed silently — try installing mkvtoolnix, "
                            "(3) av1an version too old for --concat flag — check av1an --help, "
                            "(4) input file is not a valid video (run `file <filename>`)."
                        )

                # ── v4.0.0: y4m pipe break retry — switch to --chunk-method select ──
                # If av1an failed with the y4m break pattern AND we're not
                # already using select, retry with --chunk-method select. This
                # is faster than the ffmpeg fallback (chunk-parallel still
                # works) and produces identical-quality output (same encoder,
                # same params). Cache the working method so subsequent files
                # skip the wasted first attempt.
                #
                # FRAME MISMATCH (chunk-extraction drift, see the
                # error-pattern table) is, like the y4m break, a drift
                # symptom that select fixes; treated as unknown it would
                # go straight to the slow full-file ffmpeg fallback.
                #
                # NOTE: Do NOT clean up _current_temps before the retry —
                # encode_input (symlink or pre-scaled file) is in
                # _current_temps and the recursive _encode_one call needs it.
                # The finally block below will clean up everything after the
                # recursive call returns (its own finally clears the list
                # first; our finally then runs on an empty list — no-op).
                extraction_drift = (
                    "Failed to read y4m frame delimiter" in combined_out
                    or "FRAME MISMATCH" in combined_out
                    # ffmpeg >= 7 removed -vsync: segment/hybrid chunking
                    # dies instantly while select still works (it uses the
                    # ffmpeg frame server, not segmenting).
                    or "Unrecognized option 'vsync'" in combined_out
                )
                if (not self._stop and extraction_drift
                        and effective_chunk_method != "select"
                        and self.env.av1an_flags.get("has_chunk_method", True)):
                    # v4.2.1: RETRY messages are verbose-only — the user
                    # already saw "FAIL" and will see "SUCCESS" if the retry
                    # works. They don't need to know the retry is happening.
                    self._vlog("")
                    self._vlog(
                        f"  RETRY: Re-encoding {file_path.name} with "
                        f"--chunk-method select (slower but reliable for "
                        f"files with sparse keyframes)..."
                    )
                    output_f.unlink(missing_ok=True)
                    # Cache for subsequent files — avoids the wasted first attempt
                    self.env.av1an_flags["chunk_method_override"] = "select"
                    return self._encode_one(
                        file_path, encode_input, output_f, worker_count,
                        chunk_method="select",
                    )

                # ── v6-01: Per-file av1an→ffmpeg fallback ──
                # If av1an failed for this file AND it's NOT a systematic issue
                # (VSScript API, missing encoder — those set self._stop=True),
                # AND ffmpeg has the encoder for this codec, retry with ffmpeg.
                # This handles:
                #   - av1an concat failures (encoder succeeded but no output)
                #   - av1an scene-detection panics ("split scores is not empty")
                #   - Any other per-file av1an internal failure
                #
                # NOTE: Do NOT clean up _current_temps before the retry —
                # encode_input (symlink or pre-scaled file) is in _current_temps
                # and _ffmpeg_fallback_encode needs it. The finally block below
                # will clean up everything after the retry completes.
                if not self._stop and self._can_ffmpeg_fallback():
                    # User-facing one-liner: the file's encode path just
                    # changed (av1an → ffmpeg). Quiet mode would otherwise
                    # report only the eventual OK and hide that av1an is
                    # failing on this file at all.
                    self.log_msg.emit(
                        f"{self._status_prefix()}RETRY: ffmpeg fallback for "
                        f"{file_path.name} ({self.video_codec.ffmpeg_encoder})..."
                    )
                    # Remove any partial output av1an may have left
                    output_f.unlink(missing_ok=True)
                    # Retry with ffmpeg — _ffmpeg_fallback_encode does NOT
                    # increment fail_count on failure (the caller does that).
                    # If it succeeds, we return True WITHOUT incrementing
                    # fail_count — the file was saved, just via a different path.
                    fb_ok = self._ffmpeg_fallback_encode(
                        file_path, encode_input, output_f,
                    )
                    if fb_ok:
                        self._vlog(
                            f"  RETRY OK: ffmpeg fallback succeeded for {file_path.name}"
                        )
                        return True
                    else:
                        self.fail_count += 1
                        # v4.4.2: this is the ONLY user-facing FAIL for
                        # the av1an path — emitted when both av1an AND
                        # ffmpeg fallback failed. The user sees one line,
                        # not two.
                        self._fail(
                            f"{self._status_prefix()}FAIL: av1an + ffmpeg both failed"
                        )
                        self._vlog(
                            f"  RETRY FAIL: ffmpeg fallback also failed for {file_path.name}"
                        )
                        return False
                else:
                    # No retry possible — this is a systematic issue (stop_queue
                    # was set) or ffmpeg lacks the encoder.
                    self.fail_count += 1
                    # v4.4.2: emit user-facing FAIL here too.
                    self._fail(
                        f"{self._status_prefix()}FAIL: av1an (no ffmpeg fallback available)"
                    )
                    return False
        except (OSError, subprocess.SubprocessError) as e:
            self.fail_count += 1
            self._fail(f"{self._status_prefix()}FAIL: system error: {e}")
            return False
        finally:
            # Always clean this file's temps before moving to next
            self._cleanup_current_temps()

    def _verify_and_finalize(self, file_path, output_f, encode_input, needs_scale):
        """Post-encode verification + subtitle mux + source deletion deferral.

        Runs after a successful _encode_one.  Performs:
          - output resolution verification (if scaling was requested)
          - duration integrity check (>= 95% of source)
          - subtitle mux (if requested)
          - success_count increment + SUCCESS log
          - source deletion deferral (if delete_source is set)

        Returns True if the file was accepted, False if any check failed.
        On failure, fail_count is incremented and output_f is unlinked before
        returning False.  Temp cleanup is the caller's responsibility — it
        differs between the av1an path (already done in _encode_one's finally)
        and the ffmpeg fallback path (done explicitly in _process_one_file).
        """
        # Post-encode resolution verification
        if needs_scale and self.env.ffprobe_path:
            if not _verify_output_resolution(
                output_f, self.env.ffprobe_path,
                self.resolution.width, self.resolution.height,
            ):
                self.fail_count += 1
                self._fail(
                    f"{self._status_prefix()}FAIL: resolution verification failed "
                    f"(expected {self.resolution.width}x{self.resolution.height})"
                )
                output_f.unlink(missing_ok=True)
                return False
        src_size = file_path.stat().st_size
        out_size = output_f.stat().st_size
        ratio = out_size / src_size if src_size > 0 else 0

        # Duration integrity check (>= 95% of source)
        dur_ok = True
        dur_info = ""
        if self.env.ffprobe_path:
            src_dur = ffprobe_duration(file_path, self.env.ffprobe_path)
            out_dur = ffprobe_duration(output_f, self.env.ffprobe_path)
            if src_dur and out_dur:
                dur_ratio = out_dur / src_dur
                dur_ok = dur_ratio >= 0.95
                dur_info = f", duration {out_dur:.1f}s/{src_dur:.1f}s ({dur_ratio * 100:.0f}%)"

        if not dur_ok:
            self.fail_count += 1
            self._fail(f"{self._status_prefix()}FAIL: duration mismatch{dur_info}")
            output_f.unlink(missing_ok=True)
            return False

        # Mux subtitle if requested (needs source file intact)
        if self.subtitle_lang:
            self._mux_subtitle(file_path, output_f)

        self.success_count += 1
        # v4.2.1: keep user-facing SUCCESS but compact it. Was:
        #   "SUCCESS: filename (1.6MB -> 1.3MB, 81%, duration 15.0s/15.0s (100%))"
        # Now (verbose=False):
        #   "[N/total] filename — OK: 1.6MB -> 1.3MB (81%)"
        # v4.4.0: combined into single line with [N/total] prefix.
        # Verbose mode keeps the duration info on the same line.
        prefix = self._status_prefix()
        if self.verbose:
            self.log_msg.emit(
                f"{prefix}SUCCESS: {src_size / 1_048_576:.1f}MB -> {out_size / 1_048_576:.1f}MB "
                f"({ratio * 100:.0f}%{dur_info})"
            )
        else:
            self.log_msg.emit(
                f"{prefix}OK: {src_size / 1_048_576:.1f}MB -> {out_size / 1_048_576:.1f}MB "
                f"({ratio * 100:.0f}%)"
            )
        # Defer source deletion until after final cleanup
        if self.delete_source:
            self._sources_to_delete.append(file_path)
        return True

    def _cleanup_current_temps(self):
        """Remove all tracked temp files/dirs for the current file.

        Resilient: each removal is try/except'd individually so one bad path
        doesn't block the rest.  Clears the tracking list when done.
        """
        for tf in self._current_temps:
            try:
                if tf.is_dir() and not tf.is_symlink():
                    shutil.rmtree(str(tf), ignore_errors=True)
                elif tf.is_symlink() or tf.exists():
                    # is_symlink() first: a DANGLING link (its target
                    # already deleted) has exists() == False and was
                    # leaked until the end-of-queue sweep.
                    tf.unlink()
            except Exception:
                pass
        self._current_temps.clear()

    def _final_cleanup_sweep(self):
        """Residual sweep to catch any orphaned temp files.

        v3 (OTC-013): primary target is now the per-worker subdir
        (``~/.cache/OpenTranscode/tmp/worker-<pid>/``), NOT the shared
        app temp dir. This is safe because the subdir ONLY contains
        this worker's intermediates — a concurrent worker has its own
        subdir. The previous "nuclear" sweep of the entire app temp
        dir was a race-condition risk that this eliminates.
        Also scans in_dir/out_dir as a safety net for legacy temp files
        written by older versions that placed temps next to source files.
        """
        swept = 0

        # v3: sweep ONLY this worker's per-PID subdir, not the shared parent.
        # This is safe — the subdir contains only this worker's intermediates.
        if self._temp_dir.is_dir():
            for hit in self._temp_dir.iterdir():
                try:
                    if hit.is_dir():
                        shutil.rmtree(str(hit), ignore_errors=True)
                    else:
                        hit.unlink(missing_ok=True)
                    swept += 1
                except OSError:
                    # SEI CERT ERR01-C: narrow to OSError (file ops).
                    # Best-effort sweep must not crash on a single bad path.
                    pass

        # Safety-net sweep of user directories (for legacy temp files
        # written by older versions that placed temps next to source files).
        # ONLY this app's exact intermediate filename — broader globs
        # (an earlier version swept "*_encodes" and "*.av1an" here) matched
        # user files this app did not create, and in hybrid mode both
        # lanes share in_dir/out_dir, so a lane sweeping "*.av1an" at
        # queue end races the other lane's live av1an work dir.
        legacy_patterns = ["*.scaled_tmp.mkv"]
        for search_dir in (self.in_dir, self.out_dir):
            if not search_dir.is_dir():
                continue
            for pattern in legacy_patterns:
                for hit in search_dir.rglob(pattern):
                    try:
                        if hit.is_dir():
                            shutil.rmtree(str(hit), ignore_errors=True)
                        else:
                            hit.unlink(missing_ok=True)
                        swept += 1
                    except OSError:
                        pass
        # Also clean any orphans still in _current_temps (e.g. stop/crash mid-loop)
        self._cleanup_current_temps()
        # v3: remove the now-empty per-worker subdir itself.
        try:
            self._temp_dir.rmdir()
        except OSError:
            pass  # not empty / not ours — leave it
        if swept:
            self.log_msg.emit(f"CLEANUP: Swept {swept} residual temp file(s)/dir(s).")

    # ── Audio loudness analysis (dual-pass normalization) ──

    def _analyze_audio_loudness(self, file_path: Path) -> float | None:
        """Dual-pass loudnorm analysis for a single file.

        Pass 1: Run loudnorm in analysis-only mode to measure the file's current
        integrated loudness (I) and true peak (TP).

        Returns the dB gain to apply, or None if analysis fails (falls back to
        the knob's static value).
        """
        if not self.env.ffmpeg_path:
            return None
        if abs(self.audio_level_db) < 0.01:
            return None  # knob is at 0 — no normalization requested
        if self._stop:
            return None  # STOP was clicked — skip the (long) analysis pass
        # The av1an retry + ffmpeg-fallback paths can each re-enter here for
        # the SAME file; the gain for a given (file, target) never changes,
        # so measure once per file instead of re-decoding the full track.
        cache = getattr(self, "_loudness_cache", None)
        if cache is None:
            cache = self._loudness_cache = {}
        cached = cache.get((str(file_path), self.audio_level_db), False)
        if cached is not False:
            return cached

        target_lufs = self.audio_level_db  # knob value IS the target LUFS

        # v4.12.0: scale the analysis budget with the content. loudnorm
        # processes at ~40-90x realtime (it resamples to 192 kHz and runs
        # its dynamics processor on every sample), so a flat 120s cap
        # timed out every source longer than ~1h40m — exactly the movie
        # cohort — silently degrading them all to the static knob gain.
        # (Measured: 2h stereo AAC needs ~140s even on a 28-thread Xeon.)
        # 30x is a conservative floor; the cap bounds a wedged analysis.
        analysis_timeout = 120
        if self.env.ffprobe_path:
            duration = ffprobe_duration(file_path, self.env.ffprobe_path)
            if duration and duration > 0:
                analysis_timeout = min(1800, max(120, int(duration / 30) + 60))

        try:
            # Pass 1: analyze current loudness
            # v4.6.0: -vn skips video decoding — without it the analysis
            # decoded the ENTIRE video stream just to measure audio
            # loudness, which pushed long/large files past the 120s
            # timeout and silently degraded every big file to the static
            # knob gain.
            analysis_cmd = [
                self.env.ffmpeg_path,
                "-i", str(file_path),
                "-vn",
                "-af", (
                    f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11:"
                    f"print_format=json"
                ),
                "-f", "null", "-",
            ]
            res = subprocess.run(
                analysis_cmd, capture_output=True, text=True,
                timeout=analysis_timeout,
            )

            # Parse the JSON stats from stderr (loudnorm prints to stderr)
            stderr = res.stderr or ""

            # Find the JSON block
            json_match = re.search(r'\{[^{}]*"input_i"[^{}]*\}', stderr, re.DOTALL)
            if not json_match:
                cache[(str(file_path), self.audio_level_db)] = None
                return None

            stats = json.loads(json_match.group())

            input_i = float(stats.get("input_i", "-99"))
            input_tp = float(stats.get("input_tp", "-99"))
            target_tp = float(stats.get("target_tp", "-1.5"))

            # If file is already silent or near-silent, skip
            if input_i <= -70:
                cache[(str(file_path), self.audio_level_db)] = None
                return None

            # Compute the gain loudnorm would apply
            gain_db = target_lufs - input_i

            # Pass 2 concept: check if applying this gain would push peaks
            # above our ceiling. The ceiling is target_tp (default -1.5 dBTP).
            # We want 15% headroom below that ceiling.
            headroom_db = abs(target_tp) * 0.15
            peak_ceiling = target_tp + headroom_db

            # If the file's true peak + gain would exceed the ceiling, clamp
            projected_peak = input_tp + gain_db
            if projected_peak > peak_ceiling:
                gain_db = peak_ceiling - input_tp

            self.log_msg.emit(
                f"  Audio: {input_i:.1f} LUFS -> {target_lufs:.1f} LUFS "
                f"(gain {gain_db:+.1f} dB, peak {input_tp:.1f} -> "
                f"{input_tp + gain_db:.1f} dBTP)"
            )
            cache[(str(file_path), self.audio_level_db)] = gain_db
            return gain_db

        except (OSError, subprocess.SubprocessError, ValueError) as e:
            # ValueError covers json.JSONDecodeError and float() parse failures
            self.log_msg.emit(f"  Audio: loudnorm analysis failed ({e}), using knob value")
            return None

    # ── Subtitle extraction & muxing ──

    def _find_subtitle_stream(self, source: Path, lang: str) -> tuple[int | None, str]:
        """Find subtitle stream in source matching language code.
        Prefers forced disposition tracks. Returns (stream_index, codec_name)."""
        if not self.env.ffprobe_path:
            return (None, "")

        info = ffprobe_validate(source, self.env.ffprobe_path)
        if not info:
            return (None, "")

        forced_match = None
        any_match = None

        for stream in info.get("streams", []):
            if stream.get("codec_type") != "subtitle":
                continue
            tags = stream.get("tags", {})
            if tags.get("language", "").lower() != lang.lower():
                continue

            idx = stream.get("index")
            codec = stream.get("codec_name", "")
            disposition = stream.get("disposition", {})

            if disposition.get("forced") and forced_match is None:
                forced_match = (idx, codec)
            if any_match is None:
                any_match = (idx, codec)

        return forced_match if forced_match else (any_match or (None, ""))

    def _mux_subtitle(self, source: Path, output: Path):
        """Mux a subtitle track from source into the encoded output (soft sub).
        Uses stream copy for MKV; converts to WebVTT for WebM containers."""
        sub_idx, sub_codec = self._find_subtitle_stream(source, self.subtitle_lang)

        if sub_idx is None:
            self.log_msg.emit(f"  SUBS: No {self.subtitle_lang} subtitle found in {source.name}")
            return

        # WebM only supports WebVTT natively; MKV carries any subtitle codec
        is_webm = output.suffix.lower() == ".webm"
        sub_codec_flag = "copy" if not is_webm else "webvtt"

        tmp_out = output.with_suffix(output.suffix + ".submux_tmp")
        try:
            cmd = [
                self.env.ffmpeg_path,
                "-i", str(output),       # encoded output (video + audio)
                "-i", str(source),       # original source (subtitle source)
                "-map", "0",              # all streams from encoded output
                "-map", "-0:s",           # strip any subtitle from output
                "-map", f"1:{sub_idx}",   # subtitle from source
                "-c:v", "copy",
                "-c:a", "copy",
                "-c:s", sub_codec_flag,
                "-y",
                str(tmp_out),
            ]
            # Same stop/timeout harness as the encoders: a mux on a slow
            # network mount must answer the STOP button and the per-file
            # timeout, not block the worker indefinitely.
            status, rc, _out, err = self._run_with_stop_check(
                cmd, timeout=self.encode_timeout, log_prefix="  ",
            )

            if status == "ok" and rc == 0 and tmp_out.exists() and tmp_out.stat().st_size > 0:
                # os.replace is atomic — the unlink+rename pair it
                # replaces left no output behind if rename raised.
                os.replace(tmp_out, output)
                self.log_msg.emit(
                    f"  SUBS: Muxed {self.subtitle_lang} sub ({sub_codec}) into {output.name}"
                )
            else:
                tmp_out.unlink(missing_ok=True)
                tail = (err or "")[-200:]
                self.log_msg.emit(f"  SUBS WARN: Remux failed for {output.name}: {tail}")
        except (OSError, subprocess.SubprocessError) as e:
            tmp_out.unlink(missing_ok=True)
            self.log_msg.emit(f"  SUBS ERROR: {e}")

    def stop(self):
        self._stop = True

# ════════════════════════════════════════════════════════════════════════════
# ═══ source_builder ═══
# ════════════════════════════════════════════════════════════════════════════
"""SourceBuildWorker (QThread) — builds VS / av1an / ffmpeg from git.

Resolves VapourSynth/av1an ABI mismatches by compiling the affected
components from source. Installs to the user's home dir (no sudo for
the install step). v3-08 made this worker stop mutating
``os.environ`` directly — it carries its own ``_build_env`` snapshot.

v4.7.1: the rebuild is ALWAYS usable, even on a bare system. It
generates its own dependency tree: missing build tools and libraries
are installed via the distro package manager (arch/debian/redhat/suse)
before anything is compiled, and the VapourSynth build is followed by
a BestSource plugin build (submodules + vapoursynth dev headers from
the freshly installed VS) so av1an gets a fast, reliable chunk method
instead of the slow "select" fallback.
"""




# ──────────────────────────────────────────────
#  BUILD DEPENDENCY TREE (v4.7.1 — distro-aware)
# ──────────────────────────────────────────────

# Binaries the build needs. pkgconf/pkg-config and python/python3 are
# aliased — any one of each pair satisfies the check.
BUILD_TOOL_ALIASES: dict[str, tuple[str, ...]] = {
    "git": ("git",),
    "meson": ("meson",),
    "ninja": ("ninja",),
    "c++ compiler": ("g++", "c++", "clang++"),
    "make": ("make",),
    "pkg-config": ("pkg-config", "pkgconf"),
    "python3": ("python3",),
    "nasm": ("nasm",),
    "cmake": ("cmake",),
}

# Packages providing the toolchain + the libraries the builds link
# against (zimg is VapourSynth's one hard library dependency; rust is
# only needed for the av1an build).
BUILD_DEPS_BY_FAMILY: dict[str, list[str]] = {
    "arch":   ["base-devel", "meson", "ninja", "cmake", "nasm", "git",
               "python", "pkgconf", "zimg", "rust"],
    "debian": ["build-essential", "meson", "ninja-build", "cmake", "nasm",
               "git", "python3", "python3-dev", "pkg-config", "libzimg-dev",
               "cargo", "rustc"],
    "redhat": ["gcc", "gcc-c++", "make", "meson", "ninja-build", "cmake",
               "nasm", "git", "python3", "python3-devel",
               "pkgconf-pkg-config", "zimg-devel", "cargo", "rust"],
    "suse":   ["gcc", "gcc-c++", "make", "meson", "ninja", "cmake", "nasm",
               "git", "python3", "python3-devel", "pkg-config",
               "zimg-devel", "rust", "cargo"],
}

PKG_INSTALL_CMD: dict[str, list[str]] = {
    "arch":   ["pacman", "-S", "--needed", "--noconfirm"],
    "debian": ["apt-get", "install", "-y"],
    "redhat": ["dnf", "install", "-y"],
    "suse":   ["zypper", "--non-interactive", "install"],
}

MANUAL_DEP_NOTE = (
    "No automatic package install for this distro family. Install a C++ "
    "toolchain plus meson, ninja, cmake, nasm, git, python3, pkg-config, "
    "zimg development headers{rust} manually, then press REBUILD again."
)

# v4.8.0: per-GPU-profile build/runtime packages, on top of the base
# toolchain. nvidia needs nv-codec-headers at ffmpeg build time (the
# distro ffmpeg already ships nvenc; a matched git build needs the
# headers); vaapi/qsv need the driver + dev stacks for their vendor.
GPU_BUILD_PACKAGES: dict[str, dict[str, list[str]]] = {
    "nvenc": {
        "arch":   ["nv-codec-headers"],
        "debian": [],
        "redhat": [],
        "suse":   [],
    },
    "vaapi": {
        "arch":   ["libva", "libdrm", "mesa"],
        "debian": ["libva-dev", "libdrm-dev", "mesa-va-drivers"],
        "redhat": ["libva-devel", "libdrm-devel", "mesa-va-drivers"],
        "suse":   ["libva-devel", "libdrm-devel", "Mesa-libva"],
    },
    "qsv": {
        "arch":   ["libva", "intel-media-driver", "onevpl"],
        "debian": ["libva-dev", "intel-media-va-driver-non-free", "libvpl-dev"],
        "redhat": ["libva-devel", "intel-media-driver", "oneVPL-devel"],
        "suse":   ["libva-devel", "intel-media-driver", "oneVPL-devel"],
    },
}


def gpu_dep_packages(api: str, distro_family: str) -> list[str]:
    """Extra packages for a GPU hardware API on this distro (empty when
    the family has no packaged set — the log says so)."""
    return list(GPU_BUILD_PACKAGES.get(api, {}).get(distro_family, []))


@dataclass
class DepPlan:
    """What the rebuild needs, and how to get it on this distro."""
    packages: list[str] = field(default_factory=list)
    install_cmd: list[str] | None = None
    manual_note: str | None = None


def build_dep_plan(distro: DistroProfile, build_av1an: bool = True) -> DepPlan:
    """Pure: the package list + install command for this distro family.

    Works even when the environment probe failed — it only needs the
    distro family, which is detectable from /etc/os-release alone.
    """
    packages = list(BUILD_DEPS_BY_FAMILY.get(distro.family, []))
    if not build_av1an:
        for rust_pkg in ("rust", "rustc", "cargo"):
            if rust_pkg in packages:
                packages.remove(rust_pkg)
    install_cmd = PKG_INSTALL_CMD.get(distro.family)
    manual_note = None
    if not install_cmd or not packages:
        manual_note = MANUAL_DEP_NOTE.format(
            rust=" and Rust/cargo" if build_av1an else "")
    return DepPlan(packages=packages, install_cmd=install_cmd,
                   manual_note=manual_note)

# ──────────────────────────────────────────────
#  SOURCE BUILD WORKER — compile VS + av1an from git
# ──────────────────────────────────────────────

class SourceBuildWorker(QThread):
    """Builds VapourSynth and/or av1an from git to resolve ABI mismatches.

    Runs in a background thread.  Emits progress via log_msg.
    When done, emits build_done(success, message).

    Everything installs to the user's home directory (no sudo for install):
      VapourSynth → ~/.local/lib/  (av1an finds it via LD_LIBRARY_PATH)
      av1an       → ~/.cargo/bin/   (already in PATH)
    Only build-dependency installation (pacman -S) may need sudo.
    """
    log_msg    = Signal(str)
    build_done = Signal(bool, str)   # (success, detail)

    def __init__(self, build_vs: bool = True, build_av1an: bool = True,
                 build_ffmpeg_iamf: bool = False, gpu_profile_key: str = ""):
        super().__init__()
        self.build_vs = build_vs
        self.build_av1an = build_av1an
        self.build_ffmpeg_iamf = build_ffmpeg_iamf
        # v4.8.0: selected GPU capability profile — extends the dep tree
        # with the vendor's build/runtime packages.
        self.gpu_profile_key = gpu_profile_key
        self._stop = False
        # Private per-worker environment snapshot. Mutating os.environ is
        # process-global and leaks across threads/subsequent subprocesses;
        # _build_env is local to this worker and passed via env= to every
        # subprocess.run call below (see _run_cmd).
        self._build_env: dict[str, str] = os.environ.copy()

    def _extend_env(self, var: str, value: str, prepend: bool = False):
        """Add ``value`` to ``self._build_env[var]`` (NOT ``os.environ``).

        ``prepend=True`` places ``value`` first so it shadows any existing
        entry (e.g. ~/.local/bin must shadow /usr/bin, libiamf's
        PKG_CONFIG_PATH must shadow the system pkgconfig dir); default
        appends (e.g. extending PATH with ~/.cargo/bin). Idempotent per
        PATH-style component — a substring ``in`` check false-positives
        when an existing entry merely contains the new path
        (``/x/.local/lib-extra`` contains ``/x/.local/lib``) and would
        skip a needed prepend.
        """
        parts = [p for p in self._build_env.get(var, "").split(":") if p]
        if value in parts:
            return
        if prepend:
            parts.insert(0, value)
        else:
            parts.append(value)
        self._build_env[var] = ":".join(parts)

    def _run_cmd(self, cmd, cwd=None, timeout=600, label=""):
        """Run a command, log output, return (returncode, combined_output).

        Between commands the build honours stop(): a cancel (or window
        close) aborts at the next command boundary instead of running
        the remaining git clones/compiles to completion.
        """
        if self._stop:
            self.log_msg.emit("  (build stopped by request)")
            raise Exception("build stopped by request")
        self.log_msg.emit(f"  $ {' '.join(cmd[:6])}{'...' if len(cmd)>6 else ''}")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=timeout, cwd=cwd, env=self._build_env)
            # Log last few lines of stderr for diagnostics
            if r.stderr:
                for line in r.stderr.strip().splitlines()[-5:]:
                    self.log_msg.emit(f"    {line}")
            if r.returncode != 0 and r.stdout:
                for line in r.stdout.strip().splitlines()[-3:]:
                    self.log_msg.emit(f"    {line}")
            return r.returncode, (r.stdout or "") + (r.stderr or "")
        except subprocess.TimeoutExpired:
            self.log_msg.emit(f"  TIMEOUT ({timeout}s) running: {label or cmd[0]}")
            return -1, f"timeout after {timeout}s"
        except (OSError, subprocess.SubprocessError) as e:
            self.log_msg.emit(f"  ERROR: {e}")
            return -1, str(e)

    def _sudo_cmd(self, cmd, timeout=120, label=""):
        """Run a command with sudo (or pkexec as graphical fallback)."""
        # Try pkexec first (graphical polkit prompt — works in desktop sessions)
        pkexec = shutil.which("pkexec")
        if pkexec:
            return self._run_cmd([pkexec] + cmd, timeout=timeout, label=label or cmd[0])
        # Fall back to sudo (needs a terminal; may fail silently)
        return self._run_cmd(["sudo"] + cmd, timeout=timeout, label=label or cmd[0])

    def run(self):
        try:
            # ── v4.7.1: distro-aware dependency tree ──
            # The rebuild must work on a bare system: detect missing
            # tools/libraries and install them via the distro package
            # manager (one privilege prompt via pkexec/sudo) BEFORE
            # compiling anything.
            self.log_msg.emit("")
            self.log_msg.emit("=== Generating dependency tree ===")
            self._distro = detect_distro()
            self.log_msg.emit(
                f"  Distro: {self._distro.name} (family={self._distro.family})"
            )
            plan = build_dep_plan(self._distro, build_av1an=self.build_av1an)

            # v4.8.0: GPU-profile packages on top of the base toolchain.
            gpu_profile = gpu_profile_by_key(self.gpu_profile_key)
            if gpu_profile is not None and gpu_profile.api != "none":
                gpu_pkgs = gpu_dep_packages(gpu_profile.api, self._distro.family)
                if gpu_pkgs:
                    self.log_msg.emit(
                        f"  GPU profile {gpu_profile.key} ({gpu_profile.api}): "
                        f"+{len(gpu_pkgs)} package(s)"
                    )
                    plan.packages.extend(p for p in gpu_pkgs
                                         if p not in plan.packages)

            missing = self._missing_build_tools()
            zimg_ok = self._pkgconfig_exists("zimg")
            if zimg_ok:
                self.log_msg.emit("  OK: zimg (VapourSynth dependency)")
            else:
                missing.append("zimg (library, via pkg-config)")
            if self.build_av1an and not shutil.which("cargo"):
                missing.append("cargo (rust)")

            if missing:
                self.log_msg.emit(f"  Missing: {', '.join(missing)}")
                if plan.install_cmd:
                    self.log_msg.emit(
                        f"  Installing {len(plan.packages)} package(s) via "
                        f"{plan.install_cmd[0]} (privilege prompt possible)..."
                    )
                    rc, _ = self._sudo_cmd(
                        plan.install_cmd + plan.packages,
                        timeout=900, label=f"{plan.install_cmd[0]} build-deps",
                    )
                    if rc != 0:
                        self.log_msg.emit(
                            "  (install reported an error — continuing; "
                            "some packages may already be present)"
                        )
                else:
                    self.log_msg.emit(f"  {plan.manual_note}")
            else:
                self.log_msg.emit("  All build dependencies already installed.")

            # Re-verify the critical tools after install.
            still_missing = self._missing_build_tools()
            if still_missing:
                self.log_msg.emit(
                    f"  FATAL: still missing after install: {', '.join(still_missing)}. "
                    f"Install them manually and press REBUILD again."
                )
                self.build_done.emit(False, f"missing build tools: {still_missing}")
                return

            # Ensure cargo is in PATH after potential install.
            # NOTE: /root/.cargo/bin was dropped (OTC-015/v3-08) — root's
            # cargo dir is not readable by a non-root user. ~/.cargo/bin
            # covers the user's rustup install; /usr/bin is already in the
            # default PATH and is appended here only to match the original
            # mutation's intent (cargo from pacman lives there).
            self._extend_env("PATH", "/usr/bin")
            self._extend_env("PATH", str(Path.home() / ".cargo" / "bin"))
            # shutil.which consults os.environ["PATH"] only — the
            # ~/.cargo/bin entry just added to the BUILD env (a rustup
            # install on a GUI session whose PATH lacks it) must count,
            # matching _build_av1an's own lookup.
            _cargo_findable = (
                shutil.which("cargo")
                or (Path.home() / ".cargo" / "bin" / "cargo").exists()
                or (Path("/usr/bin/cargo")).exists()
            )
            if not _cargo_findable and self.build_av1an:
                self.log_msg.emit("  FATAL: cargo not found after deps install. Aborting.")
                self.build_done.emit(False, "Rust/cargo not available")
                return

            # ── Optional: ffmpeg build deps (libopus, libvorbis dev pkgs) ──
            if self.build_ffmpeg_iamf:
                self._install_ffmpeg_build_deps()

            # ── Build & install VapourSynth to ~/.local (NO sudo needed) ──
            if self.build_vs:
                self._build_vapoursynth()
                # v4.7.1: BestSource right after VS, compiled against the
                # fresh VS headers — gives av1an a fast chunk method.
                self._build_bestsource()

            # ── Build av1an to ~/.cargo/bin (NO sudo needed) ──
            if self.build_av1an:
                self._build_av1an()

            # ── Build libiamf + ffmpeg with --enable-libiamf to ~/.local ──
            if self.build_ffmpeg_iamf:
                self._build_libiamf()
                self._build_ffmpeg_with_iamf()

            # ── Ensure the runtime env can find the fresh VS stack ──
            # The git VapourSynth installs self-contained into the user
            # site-packages (module + libs + plugins). av1an dlopens
            # libvapoursynth-script from there, so both LD_LIBRARY_PATH
            # and PYTHONPATH must include it. (_extend_env is already
            # component-idempotent — no per-site guard needed.)
            self._extend_env(
                "LD_LIBRARY_PATH", str(Path.home() / ".local" / "lib"),
                prepend=True,
            )
            user_site = self._vs_user_site()
            if user_site and (user_site / "vapoursynth" / "libvsscript.so").exists():
                self._extend_env(
                    "LD_LIBRARY_PATH", str(user_site / "vapoursynth"),
                    prepend=True,
                )
                self._extend_env("PYTHONPATH", str(user_site), prepend=True)
                self.log_msg.emit(
                    f"  Runtime env: LD_LIBRARY_PATH/PYTHONPATH include {user_site / 'vapoursynth'}"
                )

            self.log_msg.emit("")
            self.log_msg.emit("=== Source build complete ===")
            self.build_done.emit(True, "Build and install completed (local ~/.local/).")

        except Exception as e:
            # SEI CERT ERR01-C: justified — this method orchestrates a long
            # multi-step build (git clone, meson, ninja, cargo install) whose
            # helper methods signal failure by `raise Exception(msg)` (15
            # sites). Catching Exception here converts any of those into a
            # user-facing build_done(False, ...) signal instead of crashing
            # the QThread. Narrowing would require refactoring all `raise
            # Exception(...)` call sites — out of scope for ERR01-C pass.
            self.log_msg.emit(f"BUILD FAILED: {e}")
            self.build_done.emit(False, str(e))

    def _missing_build_tools(self) -> list[str]:
        """Binaries from BUILD_TOOL_ALIASES that are not on PATH."""
        missing = []
        for label, candidates in BUILD_TOOL_ALIASES.items():
            if not any(shutil.which(c) for c in candidates):
                missing.append(label)
        return missing

    def _pkgconfig_exists(self, name: str) -> bool:
        rc, _ = self._run_cmd(
            ["pkg-config", "--exists", name],
            timeout=10, label=f"pkg-config {name}",
        )
        return rc == 0

    def _vs_user_site(self) -> Path | None:
        """The user site-packages dir of the system python3 — where the
        VapourSynth git install places its self-contained stack (module,
        libs, headers, plugins/)."""
        rc, out = self._run_cmd(
            ["python3", "-m", "site", "--user-site"],
            timeout=15, label="python3 -m site --user-site",
        )
        if rc == 0 and out.strip():
            return Path(out.strip().splitlines()[-1])
        return None

    def _build_bestsource(self):
        """Clone and build the BestSource VapourSynth plugin from git.

        BestSource gives av1an a fast, frame-accurate chunk source — the
        difference between 'select' (quadratic decoding, minutes per
        file) and normal chunk-parallel speed. Compiled against the
        vapoursynth headers of the JUST-INSTALLED git VS (via
        PYTHONPATH/PKG_CONFIG_PATH), so the plugin ABI always matches
        the VS that av1an will load. Requires the repo's libp2p
        submodule (initialized here).
        """
        self.log_msg.emit("")
        self.log_msg.emit("=== Building BestSource plugin from git ===")
        self.log_msg.emit("  Source: https://github.com/vapoursynth/bestsource")

        build_dir = Path("/tmp/bestsource-git-build")
        if build_dir.exists():
            shutil.rmtree(build_dir, ignore_errors=True)

        rc, out = self._run_cmd(
            ["git", "clone", "--depth", "1",
             "https://github.com/vapoursynth/bestsource.git",
             str(build_dir)],
            timeout=120, label="git clone bestsource",
        )
        if rc != 0:
            raise Exception(f"git clone bestsource failed: {out[-300:]}")

        # libp2p is a required submodule (R9+ builds source from it).
        rc, out = self._run_cmd(
            ["git", "submodule", "update", "--init", "--depth", "1"],
            cwd=str(build_dir), timeout=120, label="git submodule update",
        )
        if rc != 0:
            raise Exception(f"bestsource submodule init failed: {out[-300:]}")

        # Point meson/pkg-config at the freshly built VS stack.
        user_site = self._vs_user_site()
        if user_site and (user_site / "vapoursynth").is_dir():
            self._extend_env("PYTHONPATH", str(user_site), prepend=True)
            self._extend_env("PKG_CONFIG_PATH",
                             str(user_site / "vapoursynth" / "pkgconfig"),
                             prepend=True)
            self._extend_env("LD_LIBRARY_PATH",
                             str(user_site / "vapoursynth"), prepend=True)
        else:
            self.log_msg.emit(
                "  NOTE: git VapourSynth install not found in user "
                "site-packages — building against system vapoursynth."
            )

        self.log_msg.emit("  Configuring with meson (--prefix=~/.local)...")
        rc, out = self._run_cmd(
            ["meson", "setup", "build",
             f"--prefix={Path.home() / '.local'}", "--libdir=lib"],
            cwd=str(build_dir), timeout=180, label="meson setup bestsource",
        )
        if rc != 0:
            raise Exception(f"bestsource meson setup failed: {out[-500:]}")

        self.log_msg.emit("  Compiling BestSource (a minute or two)...")
        rc, out = self._run_cmd(
            ["ninja", "-C", "build", "-j", str(max(1, os.cpu_count() or 2))],
            cwd=str(build_dir), timeout=600, label="ninja bestsource",
        )
        if rc != 0:
            raise Exception(f"bestsource build failed: {out[-500:]}")

        rc, out = self._run_cmd(
            ["ninja", "-C", "build", "install"],
            cwd=str(build_dir), timeout=120, label="ninja install bestsource",
        )
        if rc != 0:
            raise Exception(f"bestsource install failed: {out[-500:]}")

        plugin = None
        if user_site:
            candidate = user_site / "vapoursynth" / "plugins" / "libbestsource.so"
            if candidate.exists():
                plugin = candidate
        if plugin:
            self.log_msg.emit(f"  BestSource plugin installed: {plugin}")
            self.log_msg.emit(
                "  av1an will now auto-select the fast 'bestsource' chunk "
                "method (restart the app so the probe sees it)."
            )
        else:
            self.log_msg.emit(
                "  WARNING: libbestsource.so not found at the expected "
                "user-site path — check the meson install log above."
            )

        shutil.rmtree(build_dir, ignore_errors=True)

    def _build_vapoursynth(self):
        """Clone, build, and install VapourSynth to ~/.local/ (no sudo needed)."""
        self.log_msg.emit("")
        self.log_msg.emit("=== Building VapourSynth from git ===")
        self.log_msg.emit("  Install target: ~/.local/ (no system-wide changes)")
        build_dir = Path("/tmp/vapoursynth-git-build")
        local_prefix = str(Path.home() / ".local")

        if build_dir.exists():
            self.log_msg.emit(f"  Cleaning old build directory...")
            shutil.rmtree(build_dir, ignore_errors=True)

        # Clone (shallow — faster)
        rc, out = self._run_cmd(
            ["git", "clone", "--depth", "1",
             "https://github.com/vapoursynth/vapoursynth.git",
             str(build_dir)],
            timeout=120, label="git clone vapoursynth",
        )
        if rc != 0:
            raise Exception(f"git clone VapourSynth failed: {out[-300:]}")

        # Meson setup — install to ~/.local so it doesn't touch system dirs
        self.log_msg.emit("  Configuring with meson (--prefix=~/.local)...")
        rc, out = self._run_cmd(
            ["meson", "setup", "build",
             f"--prefix={local_prefix}", "--libdir=lib"],
            cwd=str(build_dir), timeout=120, label="meson setup",
        )
        if rc != 0:
            raise Exception(f"meson setup failed: {out[-500:]}")

        # Build
        self.log_msg.emit("  Compiling VapourSynth (this may take a few minutes)...")
        rc, out = self._run_cmd(
            ["ninja", "-C", "build", "-j", str(max(1, os.cpu_count() or 2))],
            cwd=str(build_dir), timeout=900, label="ninja build",
        )
        if rc != 0:
            raise Exception(f"ninja build failed: {out[-500:]}")

        # Install to ~/.local/ — NO sudo needed (user owns this directory)
        self.log_msg.emit("  Installing VapourSynth to ~/.local/ ...")
        rc, out = self._run_cmd(
            ["ninja", "-C", "build", "install"],
            cwd=str(build_dir), timeout=120, label="ninja install",
        )
        if rc != 0:
            raise Exception(f"ninja install failed: {out[-500:]}")

        self.log_msg.emit(f"  VapourSynth installed to {local_prefix}/ (libs in {local_prefix}/lib/)")

        # Cleanup build directory
        shutil.rmtree(build_dir, ignore_errors=True)

    def _build_av1an(self):
        """Clone and build av1an from git. Installs to ~/.cargo/bin/ (no sudo needed)."""
        self.log_msg.emit("")
        self.log_msg.emit("=== Building av1an from git ===")
        self.log_msg.emit("  Install target: ~/.cargo/bin/ (no system-wide changes)")

        # Ensure cargo is in PATH
        cargo_bin = shutil.which("cargo")
        if not cargo_bin:
            # Common locations
            for p in [Path.home() / ".cargo" / "bin" / "cargo", "/usr/bin/cargo"]:
                if p.exists():
                    self._extend_env("PATH", str(p.parent))
                    cargo_bin = str(p)
                    break
        if not cargo_bin:
            raise Exception("cargo not found — cannot build av1an")

        self.log_msg.emit(f"  Using cargo at: {cargo_bin}")
        self.log_msg.emit("  Compiling av1an (this may take 10-30 minutes)...")

        rc, out = self._run_cmd(
            ["cargo", "install", "av1an",
             "--git", "https://github.com/master-of-zen/av1an",
             "--force", "--root", str(Path.home() / ".cargo")],
            timeout=3600, label="cargo install av1an",
        )
        if rc != 0:
            raise Exception(f"cargo install av1an failed: {out[-500:]}")

        new_av1an = Path.home() / ".cargo" / "bin" / "av1an"
        if new_av1an.exists():
            self.log_msg.emit(f"  av1an installed: {new_av1an}")
        else:
            self.log_msg.emit("  WARNING: av1an binary not found at expected path after build.")

    def _install_ffmpeg_build_deps(self):
        """Install ffmpeg build deps (libopus, libvorbis dev packages).

        Uses pkg-config to detect missing libraries, then installs the
        corresponding Arch/pacman packages. On other distros the user
        must install these manually; the log will name them.
        """
        self.log_msg.emit("")
        self.log_msg.emit("=== Checking ffmpeg build dependencies ===")

        # (pkg-config name, Arch package name, Debian package name)
        pkg_checks = [
            ("opus",   "opus",      "libopus-dev"),
            ("vorbis", "libvorbis", "libvorbis-dev"),
            ("ogg",    "libogg",    "libogg-dev"),
        ]
        missing_arch = []
        missing_debian = []
        for pc_name, arch_pkg, debian_pkg in pkg_checks:
            rc, _ = self._run_cmd(
                ["pkg-config", "--exists", pc_name],
                timeout=10, label=f"pkg-config {pc_name}",
            )
            if rc != 0:
                missing_arch.append(arch_pkg)
                missing_debian.append(debian_pkg)
                self.log_msg.emit(f"  Missing: {arch_pkg} (pkg-config {pc_name})")
            else:
                self.log_msg.emit(f"  OK: {pc_name}")

        if not missing_arch:
            self.log_msg.emit("  All ffmpeg build deps satisfied.")
            return

        # Try pacman (Arch) first since the rest of this app assumes Arch
        if shutil.which("pacman"):
            self.log_msg.emit(f"  Installing via pacman: {', '.join(missing_arch)}")
            rc, _ = self._sudo_cmd(
                ["pacman", "-S", "--needed", "--noconfirm"] + missing_arch,
                timeout=300, label="pacman ffmpeg-deps",
            )
            if rc != 0:
                self.log_msg.emit("  WARNING: pacman install failed — configure may fail.")
        elif shutil.which("apt-get"):
            self.log_msg.emit(f"  Installing via apt: {', '.join(missing_debian)}")
            rc, _ = self._sudo_cmd(
                ["apt-get", "install", "-y"] + missing_debian,
                timeout=300, label="apt ffmpeg-deps",
            )
            if rc != 0:
                self.log_msg.emit("  WARNING: apt install failed — configure may fail.")
        else:
            self.log_msg.emit(
                f"  No supported package manager found. Install manually: "
                f"{', '.join(missing_arch)} (Arch) or {', '.join(missing_debian)} (Debian)."
            )

    def _build_libiamf(self):
        """Clone, build, and install libiamf to ~/.local/ (no sudo needed).

        libiamf is the AOMedia Immersive Audio Model and Formats reference
        library. ffmpeg links against it via --enable-libiamf.
        """
        self.log_msg.emit("")
        self.log_msg.emit("=== Building libiamf from git ===")
        self.log_msg.emit("  Source: https://github.com/AOMediaCodec/libiamf")
        self.log_msg.emit("  Install target: ~/.local/ (no system-wide changes)")

        build_dir = Path("/tmp/libiamf-git-build")
        local_prefix = Path.home() / ".local"

        if build_dir.exists():
            shutil.rmtree(build_dir, ignore_errors=True)

        # Clone (shallow)
        self.log_msg.emit("  Cloning libiamf source (shallow)...")
        rc, out = self._run_cmd(
            ["git", "clone", "--depth", "1",
             "https://github.com/AOMediaCodec/libiamf.git",
             str(build_dir)],
            timeout=120, label="git clone libiamf",
        )
        if rc != 0:
            raise Exception(f"git clone libiamf failed: {out[-300:]}")

        # CMake configure
        cmake_build = build_dir / "build"
        cmake_build.mkdir(exist_ok=True)
        self.log_msg.emit(f"  Configuring with cmake (--prefix={local_prefix})...")
        rc, out = self._run_cmd(
            ["cmake", "-S", str(build_dir), "-B", str(cmake_build),
             f"-DCMAKE_INSTALL_PREFIX={local_prefix}",
             "-DCMAKE_BUILD_TYPE=Release",
             "-DBUILD_SHARED_LIBS=ON"],
            timeout=120, label="cmake configure libiamf",
        )
        if rc != 0:
            raise Exception(f"cmake configure libiamf failed:\n{out[-500:]}")

        # Build
        self.log_msg.emit("  Compiling libiamf...")
        rc, out = self._run_cmd(
            ["cmake", "--build", str(cmake_build), "-j",
             str(max(1, os.cpu_count() or 2))],
            timeout=600, label="cmake build libiamf",
        )
        if rc != 0:
            raise Exception(f"cmake build libiamf failed:\n{out[-500:]}")

        # Install
        self.log_msg.emit(f"  Installing libiamf to {local_prefix}/ ...")
        rc, out = self._run_cmd(
            ["cmake", "--install", str(cmake_build)],
            timeout=120, label="cmake install libiamf",
        )
        if rc != 0:
            raise Exception(f"cmake install libiamf failed:\n{out[-500:]}")

        # Make libiamf discoverable: PKG_CONFIG_PATH and LD_LIBRARY_PATH
        # (_extend_env is component-idempotent — no per-site guard needed)
        pc_dir = local_prefix / "lib" / "pkgconfig"
        if pc_dir.exists():
            self._extend_env("PKG_CONFIG_PATH", str(pc_dir), prepend=True)
            self.log_msg.emit(f"  Added {pc_dir} to PKG_CONFIG_PATH")

        self._extend_env("LD_LIBRARY_PATH", str(local_prefix / "lib"), prepend=True)

        self.log_msg.emit(f"  libiamf installed to {local_prefix}/")

        # Cleanup
        shutil.rmtree(build_dir, ignore_errors=True)

    def _build_ffmpeg_with_iamf(self):
        """Rebuild ffmpeg from source with libiamf (and IAMF's Opus dep).

        Strategy: detect the current ffmpeg's --enable-* configure flags,
        reuse them, and append --enable-libiamf. This preserves all
        existing functionality (libsvtav1, libvpx, libx265, etc.) while
        adding IAMF support.

        Installs to ~/.local/bin/ffmpeg so it shadows the system ffmpeg
        without overwriting it. The user must restart the app for the
        new ffmpeg to take effect (probe_environment re-runs on launch).
        """
        self.log_msg.emit("")
        self.log_msg.emit("=== Building ffmpeg from git with IAMF ===")
        self.log_msg.emit("  Install target: ~/.local/bin/ (shadows system ffmpeg)")

        # 1. Detect current ffmpeg configure flags
        ffmpeg_bin = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        self.log_msg.emit(f"  Probing current ffmpeg config: {ffmpeg_bin}")
        rc, out = self._run_cmd(
            [ffmpeg_bin, "-buildconf"],
            timeout=30, label="ffmpeg -buildconf",
        )
        if rc != 0:
            raise Exception(f"ffmpeg -buildconf failed:\n{out[-300:]}")

        # Parse --enable-* flags from output (one per line, sometimes with leading whitespace)
        enables = re.findall(r"--enable-[a-z0-9_-]+", out)
        # Dedupe while preserving order
        seen = set()
        enable_flags = []
        for e in enables:
            if e not in seen:
                seen.add(e)
                enable_flags.append(e)

        # Make sure libiamf and libopus are in the list (core requirements)
        if "--enable-libiamf" not in enable_flags:
            enable_flags.append("--enable-libiamf")
        if "--enable-libopus" not in enable_flags:
            enable_flags.append("--enable-libopus")

        self.log_msg.emit(f"  Configure flags ({len(enable_flags)}):")
        for f in enable_flags:
            self.log_msg.emit(f"    {f}")

        # 2. Clone ffmpeg source
        build_dir = Path("/tmp/ffmpeg-git-build")
        if build_dir.exists():
            shutil.rmtree(build_dir, ignore_errors=True)

        self.log_msg.emit("  Cloning ffmpeg source (shallow)...")
        rc, out = self._run_cmd(
            ["git", "clone", "--depth", "1",
             "https://git.ffmpeg.org/ffmpeg.git",
             str(build_dir)],
            timeout=300, label="git clone ffmpeg",
        )
        if rc != 0:
            # Fall back to GitHub mirror
            self.log_msg.emit("  Primary mirror failed, trying github mirror...")
            rc, out = self._run_cmd(
                ["git", "clone", "--depth", "1",
                 "https://github.com/FFmpeg/FFmpeg.git",
                 str(build_dir)],
                timeout=300, label="git clone ffmpeg (github)",
            )
            if rc != 0:
                raise Exception(f"git clone ffmpeg failed:\n{out[-300:]}")

        local_prefix = Path.home() / ".local"

        # Make sure pkg-config finds the freshly-built libiamf
        pc_dir = local_prefix / "lib" / "pkgconfig"
        existing_pkgs = self._build_env.get("PKG_CONFIG_PATH", "")
        if str(pc_dir) not in existing_pkgs:
            self._extend_env("PKG_CONFIG_PATH", str(pc_dir), prepend=True)

        # 3. Configure
        self.log_msg.emit("  Running ./configure (this may take a minute)...")
        configure_cmd = [
            "./configure",
            f"--prefix={local_prefix}",
            "--enable-shared",
            "--enable-pic",
            "--enable-version3",
        ] + enable_flags

        rc, out = self._run_cmd(
            configure_cmd,
            cwd=str(build_dir), timeout=300, label="ffmpeg configure",
        )
        if rc != 0:
            # Show the actual error — usually a missing -dev package
            raise Exception(
                "ffmpeg configure failed. This usually means a dev library\n"
                "is missing. Install the corresponding -dev package and retry.\n"
                f"Output:\n{out[-800:]}"
            )

        # 4. Build
        self.log_msg.emit("  Compiling ffmpeg (this may take 10-20 minutes)...")
        rc, out = self._run_cmd(
            ["make", "-j", str(max(1, os.cpu_count() or 2))],
            cwd=str(build_dir), timeout=2400, label="make ffmpeg",
        )
        if rc != 0:
            raise Exception(f"ffmpeg make failed:\n{out[-500:]}")

        # 5. Install to ~/.local
        self.log_msg.emit(f"  Installing ffmpeg to {local_prefix}/ ...")
        rc, out = self._run_cmd(
            ["make", "install"],
            cwd=str(build_dir), timeout=300, label="make install ffmpeg",
        )
        if rc != 0:
            raise Exception(f"make install ffmpeg failed:\n{out[-500:]}")

        # 6. Ensure ~/.local/bin is in PATH so new ffmpeg shadows system one
        local_bin = local_prefix / "bin"
        existing_path = self._build_env.get("PATH", "")
        if str(local_bin) not in existing_path:
            self._extend_env("PATH", str(local_bin), prepend=True)
            self.log_msg.emit(f"  Prepended {local_bin} to PATH (shadows system ffmpeg)")

        new_ffmpeg = local_bin / "ffmpeg"
        if new_ffmpeg.exists():
            self.log_msg.emit(f"  ffmpeg installed: {new_ffmpeg}")
            self.log_msg.emit(
                "  IMPORTANT: Restart the app for the new ffmpeg (with libiamf)\n"
                "  to be detected and used. The IAMF audio entry will then\n"
                "  be selectable (not greyed out)."
            )
        else:
            self.log_msg.emit("  WARNING: ffmpeg binary not found at expected path after build.")

        # Cleanup build dir (keep source for re-runs? No — disk is cheap, time isn't, but
        # a clean clone is more reliable than a stale tree.)
        shutil.rmtree(build_dir, ignore_errors=True)

    def stop(self):
        self._stop = True

# ════════════════════════════════════════════════════════════════════════════
# ═══ ui_theme ═══
# ════════════════════════════════════════════════════════════════════════════
"""MMD3 retro-futuristic media console Qt stylesheet (QSS string).

Brushed aluminum panels, amber/green LED displays, beveled metallic
group boxes, modernized with rounded corners, subtle glow, and
glassmorphism hints. Pure string constant — no imports at all.
"""

# ──────────────────────────────────────────────
#  MAIN WINDOW (merged UI from all 3)
# ──────────────────────────────────────────────

# ──────────────────────────────────────────────
#  RETRO-FUTURISTIC MEDIA CONSOLE THEME
# ──────────────────────────────────────────────
# Brushed aluminum, amber/green LED displays,
# beveled metallic panels, VU meters, spectrum bars.
# Modernized with: rounded corners, subtle glow, glassmorphism hints,
# information-dense DAW-style layout.

MMD3_QSS = """
/* ── Global ── */
QMainWindow, QWidget#central {
    background-color: #1a1a1e;
}

/* ── Group Boxes — brushed aluminum panels ── */
QGroupBox {
    font-family: 'Segoe UI', 'Ubuntu', sans-serif;
    font-size: 10px;
    font-weight: bold;
    color: #8a8a8a;
    border: 1px solid #3a3a40;
    border-radius: 8px;
    margin-top: 14px;
    padding: 14px 10px 10px 10px;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #2c2c32, stop:0.5 #27272c, stop:1 #222228);
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    padding: 2px 10px;
    color: #666;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #2c2c32, stop:1 #222228);
    border-radius: 4px;
}

/* ── Labels ── */
QLabel {
    color: #999;
    font-size: 10px;
    font-family: 'Segoe UI', 'Ubuntu', sans-serif;
}

/* ── Line Edits — recessed aluminum wells ── */
QLineEdit {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #18181c, stop:1 #141418);
    border: 1px solid #333;
    border-radius: 4px;
    padding: 5px 8px;
    color: #d4aa50;          /* amber LED */
    font-family: 'Consolas', 'DejaVu Sans Mono', 'Ubuntu Mono', monospace;
    font-size: 11px;
    selection-background-color: #d4aa50;
    selection-color: #000;
}
QLineEdit:focus {
    border-color: #d4aa50;
}

/* ── Combo Boxes ── */
QComboBox {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #1e1e24, stop:1 #1a1a20);
    border: 1px solid #3a3a40;
    border-radius: 4px;
    padding: 4px 8px;
    color: #c8c8c8;
    font-family: 'Segoe UI', 'Ubuntu', sans-serif;
    font-size: 11px;
    min-height: 24px;
}
QComboBox:hover {
    border-color: #555;
}
QComboBox:focus {
    border-color: #d4aa50;
}
QComboBox::drop-down {
    border: none;
    width: 22px;
}
QComboBox::down-arrow {
    image: none;
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-top: 6px solid #888;
    margin-right: 6px;
}
QComboBox QAbstractItemView {
    background: #1e1e24;
    border: 1px solid #3a3a40;
    border-radius: 4px;
    color: #c8c8c8;
    selection-background-color: #3a3a48;
    selection-color: #d4aa50;
    padding: 4px;
}
QComboBox item {
    min-height: 22px;
    padding: 2px 8px;
}

/* ── Buttons — beveled metallic (MMD3 transport style) ── */
QPushButton {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #404048, stop:0.15 #38383f,
                               stop:0.85 #2e2e35, stop:1 #28282e);
    border: 1px solid #4a4a52;
    border-bottom-color: #1a1a1e;
    border-radius: 5px;
    padding: 6px 16px;
    color: #d0d0d0;
    font-family: 'Segoe UI', 'Ubuntu', sans-serif;
    font-size: 11px;
    font-weight: bold;
}
QPushButton:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #4a4a54, stop:0.15 #424248,
                               stop:0.85 #363640, stop:1 #303038);
    border-color: #5a5a64;
    color: #fff;
}
QPushButton:pressed {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #28282e, stop:1 #3a3a42);
    border-bottom-color: #4a4a52;
    border-top-color: #1a1a1e;
}
QPushButton:disabled {
    background: #222228;
    border-color: #2a2a30;
    color: #555;
}

/* Primary action button — amber glow */
QPushButton#btnRun {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #3a3428, stop:0.15 #332e22,
                               stop:0.85 #2a261c, stop:1 #221e16);
    border: 1px solid #5a4a30;
    border-bottom-color: #1a1608;
    color: #d4aa50;
    font-size: 13px;
    letter-spacing: 2px;
}
QPushButton#btnRun:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #4a4030, stop:0.15 #423828,
                               stop:0.85 #3a3020, stop:1 #322a1a);
    border-color: #d4aa50;
    color: #f0d080;
}
QPushButton#btnRun:disabled {
    background: #22201a;
    border-color: #2a2820;
    color: #5a4a30;
}

/* Stop button — red danger */
QPushButton#btnStop {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #3a2222, stop:0.15 #321c1c,
                               stop:0.85 #2a1616, stop:1 #221010);
    border: 1px solid #5a3030;
    border-bottom-color: #1a0808;
    color: #e05050;
    font-size: 13px;
    letter-spacing: 2px;
}
QPushButton#btnStop:hover {
    border-color: #e05050;
    color: #ff7070;
}
QPushButton#btnStop:disabled {
    background: #221a1a;
    border-color: #2a2020;
    color: #5a3030;
}

/* Rebuild-from-git button — muted teal */
QPushButton#btnRebuild {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                               stop:0 #1e2e2e, stop:0.15 #1a2a2a,
                               stop:0.85 #162424, stop:1 #121e1e);
    border: 1px solid #2a5050;
    border-bottom-color: #0e1818;
    color: #50b0b0;
    font-size: 10px;
    letter-spacing: 1px;
}
QPushButton#btnRebuild:hover {
    border-color: #50b0b0;
    color: #70d0d0;
}
QPushButton#btnRebuild:disabled {
    background: #1a1e1e;
    border-color: #222828;
    color: #304040;
}

/* Browse buttons — small, subdued */
QPushButton#btnBrowse {
    font-size: 9px;
    padding: 4px 10px;
    letter-spacing: 1px;
}

/* ── Check Boxes ── */
QCheckBox {
    color: #999;
    font-size: 10px;
    spacing: 8px;
    font-family: 'Segoe UI', 'Ubuntu', sans-serif;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 3px;
    border: 1px solid #444;
    background: #1a1a1e;
}
QCheckBox::indicator:checked {
    background: #d4aa50;
    border-color: #b8903a;
}
QCheckBox#dangerCheck {
    color: #c05050;
    font-weight: bold;
}
QCheckBox#dangerCheck::indicator:checked {
    background: #c04040;
    border-color: #a03030;
}

/* ── Text Edit (log) — LED terminal display ── */
QTextEdit#logBox {
    background: #0a0a0c;
    border: 2px solid #1e1e24;
    border-radius: 6px;
    color: #40d060;          /* green phosphor LED */
    font-family: 'Consolas', 'DejaVu Sans Mono', 'Ubuntu Mono', monospace;
    font-size: 11px;
    padding: 8px;
}

/* ── Status Bar — LED readout strip ── */
QStatusBar {
    background: #0e0e12;
    border-top: 1px solid #2a2a30;
    font-family: 'Consolas', 'DejaVu Sans Mono', 'Ubuntu Mono', monospace;
    font-size: 10px;
    color: #d4aa50;
    padding: 2px 8px;
}
QStatusBar QLabel {
    color: #d4aa50;
    font-family: 'Consolas', 'DejaVu Sans Mono', 'Ubuntu Mono', monospace;
    font-size: 10px;
}

/* ── Tooltips ── */
QToolTip {
    background: #2a2a30;
    color: #c8c8c8;
    border: 1px solid #444;
    border-radius: 4px;
    padding: 6px;
    font-size: 10px;
}

/* ── Scrollbars — thin, dark ── */
QScrollBar:vertical {
    background: #141418;
    width: 10px;
    border-radius: 5px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #3a3a42;
    border-radius: 5px;
    min-height: 30px;
}
QScrollBar::handle:vertical:hover {
    background: #4a4a54;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar:horizontal {
    background: #141418;
    height: 10px;
    border-radius: 5px;
}
QScrollBar::handle:horizontal {
    background: #3a3a42;
    border-radius: 5px;
    min-width: 30px;
}
QScrollBar::handle:horizontal:hover {
    background: #4a4a54;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0;
}
"""

# ════════════════════════════════════════════════════════════════════════════
# ═══ radio_knob ═══
# ════════════════════════════════════════════════════════════════════════════
"""RadioKnob widget — retro radio-style rotary knob.

A self-contained PySide6 widget (arc range, tick marks, glowing
indicator dot). Has no internal package dependencies — only PySide6
and ``math`` from the stdlib — so it can be imported standalone.
"""



# ──────────────────────────────────────────────
#  RADIO KNOB WIDGET (oldschool rotary control)
# ──────────────────────────────────────────────

class RadioKnob(QWidget):
    """
    A retro radio-style rotary knob widget.
    Supports arc range, tick marks, and a glowing indicator dot.

    Rotation: 7 o'clock (min) to 5 o'clock (max) = 300 degrees.
    """
    valueChanged = Signal(float)

    def __init__(
        self,
        parent=None,
        min_val: float = 0.0,
        max_val: float = 100.0,
        default_val: float = 50.0,
        label: str = "",
        unit: str = "",
        color: tuple = (42, 130, 218),
        num_ticks: int = 17,
        num_labels: int = 0,
        snap_ticks: bool = False,
        compact: bool = False,
    ):
        super().__init__(parent)
        self.min_val = min_val
        self.max_val = max_val
        self._value = default_val
        self.label = label
        self.unit = unit
        self.color = QColor(*color)
        self.num_ticks = num_ticks
        # How many value labels to draw around the arc (0 = none). Text
        # is DERIVED from the values at the drawn positions — see
        # paintEvent.
        self.num_labels = num_labels
        self.snap_ticks = snap_ticks
        self._dragging = False
        self.compact = compact

        # Arc geometry: 300-degree sweep, centered at 12 o'clock
        self._arc_start = 210.0   # degrees (7 o'clock)
        self._arc_span = -300.0   # negative = clockwise

        # Scaling factor for compact mode (~70% of full size)
        s = 0.70 if compact else 1.0
        self._s = s
        self.setFixedSize(int(180 * s), int(210 * s))
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    # --- Public API ---

    def value(self) -> float:
        return self._value

    def setValue(self, v: float):
        v = max(self.min_val, min(self.max_val, v))
        if self.snap_ticks:
            v = self._snap(v)
        if v != self._value:
            self._value = v
            self.update()
            self.valueChanged.emit(v)

    def intValue(self) -> int:
        return int(round(self._value))

    def _snap(self, v: float) -> float:
        """Snap to nearest tick."""
        step = (self.max_val - self.min_val) / max(1, self.num_ticks - 1)
        return round((v - self.min_val) / step) * step + self.min_val

    def _val_to_angle(self, v: float) -> float:
        """Map value to angle in degrees (matching the conical gradient)."""
        ratio = (v - self.min_val) / (self.max_val - self.min_val) if self.max_val != self.min_val else 0
        return self._arc_start + ratio * self._arc_span  # goes from 210 -> -90

    def _angle_to_val(self, angle_deg: float) -> float:
        """Map angle back to value."""
        # Normalize angle relative to arc start
        ratio = (angle_deg - self._arc_start) / self._arc_span
        ratio = max(0.0, min(1.0, ratio))
        v = self.min_val + ratio * (self.max_val - self.min_val)
        if self.snap_ticks:
            v = self._snap(v)
        return v

    def _point_on_arc(self, cx: float, cy: float, r: float,
                      angle_qt: float) -> QPointF:
        """Point at *angle_qt* on a circle — Qt's drawArc frame.

        Qt angles: 0° = 3 o'clock, positive = counter-clockwise, and the
        widget's y axis points DOWN, so the position is
        (cx + r·cos θ, cy − r·sin θ). Ticks, the pointer, the glow dot
        and the arc itself all derive their positions from THIS one
        frame — an earlier version computed ticks/pointer/glow as
        (−sin θ, cos θ), a reflection that put the painted pointer at
        1 o'clock while the arc's active tip sat at 8 o'clock, and made
        the pointer sit opposite the cursor while dragging.
        """
        rad = math.radians(angle_qt)
        return QPointF(cx + r * math.cos(rad), cy - r * math.sin(rad))

    def _format_tick(self, v: float) -> str:
        """Label text for a tick value. The + sign appears only on scales
        that cross zero (the LUFS knob reads +6, not 6; CRF stays 18)."""
        if v > 0 and self.min_val < 0:
            return f"{v:+.0f}"
        return f"{v:.0f}"

    # --- Painting ---

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        s = self._s  # scale factor (0.7 for compact, 1.0 for full)

        cx = w / 2
        cy = h / 2 - 4 * s
        outer_r = 70 * s
        knob_r = 40 * s
        arc_w = max(1, int(8 * s))
        tick_w = max(1, 1.5 * s)
        bezel_pad = 6 * s

        # --- Outer bezel ring ---
        bezel_grad = QRadialGradient(cx, cy, outer_r + bezel_pad)
        bezel_grad.setColorAt(0.85, QColor(48, 48, 52))
        bezel_grad.setColorAt(1.0, QColor(26, 26, 30))
        p.setBrush(QBrush(bezel_grad))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(cx, cy), outer_r + bezel_pad, outer_r + bezel_pad)

        # --- Inactive arc (dark track) ---
        p.setPen(QPen(QColor(50, 50, 56), arc_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(QRectF(cx - outer_r, cy - outer_r, outer_r * 2, outer_r * 2),
                  int(self._arc_start * 16), int(self._arc_span * 16))

        # --- Active arc (colored fill up to current value) ---
        val_angle = self._val_to_angle(self._value)
        active_span = val_angle - self._arc_start
        if abs(active_span) > 0.5:
            arc_color = QColor(self.color)
            p.setPen(QPen(arc_color, arc_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(QRectF(cx - outer_r, cy - outer_r, outer_r * 2, outer_r * 2),
                      int(self._arc_start * 16), int(active_span * 16))

        # --- Tick marks ---
        for i in range(self.num_ticks):
            t = i / (self.num_ticks - 1) if self.num_ticks > 1 else 0
            tick_angle = self._val_to_angle(self.min_val + t * (self.max_val - self.min_val))
            outer_pt = self._point_on_arc(cx, cy, outer_r + 12 * s, tick_angle)
            inner_pt = self._point_on_arc(cx, cy, outer_r + 3 * s, tick_angle)
            p.setPen(QPen(QColor(130, 130, 130), tick_w))
            p.drawLine(inner_pt, outer_pt)

        # Tick labels (if requested). Label TEXT is derived from the tick
        # VALUE at each drawn position — a hand-written label list placed
        # at evenly-indexed ticks lied about both scales (the CRF knob
        # labeled tick 26 as "28" and tick 42 as "52"). Positions span
        # the whole arc INCLUDING both endpoint ticks.
        if self.num_labels:
            n_labels = min(self.num_labels, self.num_ticks)
            p.setFont(QFont("Sans", max(5, int(7 * s))))
            p.setPen(QColor(160, 160, 160))
            fm = QFontMetrics(p.font())
            for li in range(n_labels):
                t = (li / (n_labels - 1)) if n_labels > 1 else 0.0
                v = self.min_val + t * (self.max_val - self.min_val)
                tick_angle = self._val_to_angle(v)
                lpt = self._point_on_arc(cx, cy, outer_r + 24 * s, tick_angle)
                txt = self._format_tick(v)
                tw = fm.horizontalAdvance(txt)
                p.drawText(QPointF(lpt.x() - tw / 2, lpt.y() + 2 * s), txt)

        # --- Knob body (dark brushed aluminum) ---
        knob_grad = QRadialGradient(cx - 6 * s, cy - 6 * s, knob_r * 1.3)
        knob_grad.setColorAt(0.0, QColor(72, 72, 78))
        knob_grad.setColorAt(0.5, QColor(50, 50, 55))
        knob_grad.setColorAt(1.0, QColor(34, 34, 38))
        p.setBrush(QBrush(knob_grad))
        p.setPen(QPen(QColor(26, 26, 30), max(1, 1.5 * s)))
        p.drawEllipse(QPointF(cx, cy), knob_r, knob_r)

        # --- Inner shadow ring ---
        inner_shadow = QRadialGradient(cx, cy, knob_r - 2)
        inner_shadow.setColorAt(0.85, QColor(0, 0, 0, 0))
        inner_shadow.setColorAt(1.0, QColor(0, 0, 0, 60))
        p.setBrush(QBrush(inner_shadow))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(cx, cy), knob_r - 1, knob_r - 1)

        # --- Indicator line (pointer) ---
        ptr_angle = self._val_to_angle(self._value)
        ptr_len = knob_r - 8 * s
        ptr_pt = self._point_on_arc(cx, cy, ptr_len, ptr_angle)
        p.setPen(QPen(QColor(255, 255, 255, 220), max(1, 2.5 * s),
                     Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(cx, cy), ptr_pt)

        # --- Center cap dot ---
        cap_r = max(2, 5 * s)
        cap_grad = QRadialGradient(cx, cy, cap_r)
        cap_grad.setColorAt(0.0, QColor(60, 60, 65))
        cap_grad.setColorAt(1.0, QColor(30, 30, 34))
        p.setBrush(QBrush(cap_grad))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(cx, cy), cap_r, cap_r)

        # --- Glow dot at arc tip ---
        glow_r = max(3, 10 * s)
        glow_pt = self._point_on_arc(cx, cy, outer_r, ptr_angle)
        glow = QRadialGradient(glow_pt.x(), glow_pt.y(), glow_r * 1.2)
        glow.setColorAt(0.0, QColor(self.color.red(), self.color.green(), self.color.blue(), 200))
        glow.setColorAt(1.0, QColor(self.color.red(), self.color.green(), self.color.blue(), 0))
        p.setBrush(QBrush(glow))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(glow_pt, glow_r, glow_r)

        p.end()

        # --- Label + value text below knob ---
        p2 = QPainter(self)
        p2.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Value line (e.g. "32.0 CRF")
        val_font_sz = max(6, int(13 * s))
        p2.setFont(QFont("Consolas", val_font_sz, QFont.Weight.Bold))
        val_color = QColor(self.color.red(), self.color.green(), self.color.blue())
        p2.setPen(val_color)
        val_text = f"{self._value:.0f} {self.unit}" if self.unit else f"{self._value:.0f}"
        p2.drawText(QRectF(0, h - 38 * s, w, 20 * s), Qt.AlignmentFlag.AlignCenter, val_text)

        # Label line (e.g. "Quality")
        lbl_font_sz = max(5, int(9 * s))
        p2.setFont(QFont("Consolas", lbl_font_sz, QFont.Weight.Bold))
        p2.setPen(QColor(160, 160, 160))
        p2.drawText(QRectF(0, h - 18 * s, w, 16 * s), Qt.AlignmentFlag.AlignCenter, self.label)
        p2.end()

    # --- Input handling ---

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._update_from_mouse(event.position())

    def mouseMoveEvent(self, event):
        if self._dragging:
            self._update_from_mouse(event.position())

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        step = (self.max_val - self.min_val) / max(1, self.num_ticks - 1)
        if delta > 0:
            self.setValue(self._value + step)
        elif delta < 0:
            self.setValue(self._value - step)

    def _update_from_mouse(self, pos: QPointF):
        cx = self.width() / 2
        cy = self.height() / 2 - 4 * self._s
        dx = pos.x() - cx
        dy = pos.y() - cy
        # Qt drawArc frame (0° = 3 o'clock, CCW positive): atan2(−dy, dx)
        # because the widget's y axis points down.
        angle = math.degrees(math.atan2(-dy, dx))
        if angle < 0:
            angle += 360  # 0..360
        # Travel clockwise from the arc start (210°) to the click: 0 =
        # min endpoint, 300 = max endpoint, 300..360 = the dead zone at
        # the bottom of the dial.
        offset = (self._arc_start - angle) % 360
        span = abs(self._arc_span)
        if offset > span:
            # Dead zone — push to whichever end is closer. (An earlier
            # version compared against 510 here, a value angle can never
            # reach, so the max end was unreachable from the dead zone.)
            offset = span if (offset - span) < (360 - offset) else 0.0
        self.setValue(self._angle_to_val(self._arc_start - offset))

# ════════════════════════════════════════════════════════════════════════════
# ═══ ui_window ═══
# ════════════════════════════════════════════════════════════════════════════
"""OpenCodecMaster (QMainWindow) — the main GUI window.

The top-level window that wires together every other module: codec
profiles (combo boxes), env probe (startup), encoder worker (queue
execution), source builder (rebuild-from-git button), license notices
(About dialog), the MMD3 stylesheet, and the RadioKnob widget.

Also exposes ``launch_gui()``, which is the ``QApplication`` entry
point invoked by ``cli.main()`` and ``python -m opentranscode``.
"""




class OpenCodecMaster(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("OpenTranscode — dcos.net")
        self.resize(1100, 920)
        self.worker: EncoderWorker | None = None
        # v4.7.0: hybrid (GPU + CPU lanes) bookkeeping. *workers* holds
        # every active lane; _hybrid_pending/_hybrid_totals aggregate the
        # per-lane finished_queue signals into one summary.
        self.workers: list[EncoderWorker] = []
        self._hybrid_pending = 0
        self._hybrid_totals = [0, 0]
        # Idempotency set for _on_finished's safety-net double delivery
        # (finished_queue emit + QThread.finished — see _set_workers).
        self._finalized_workers: set[int] = set()
        self.env: EnvProbe | None = None
        # CLI overrides recorded by launch_gui(). The env probe runs
        # ~500ms after the event loop starts (QTimer at the bottom of
        # __init__), so at launch time there is no live EnvProbe to
        # write to — overrides land here and _probe_and_init applies
        # them to the real av1an_flags the moment the probe finishes.
        self._pending_av1an_flags: dict = {}
        self._pending_deletes: list[Path] = []

        # v4.13.0: session transcript — every _log line is teed to a file
        # so failures stay diagnosable after the window closes. Started
        # before the UI so construction-time messages are captured too.
        self._session_log = SessionLog()
        log_path = self._session_log.start()
        self._log_buffer: list[str] = []

        self._apply_mmd3_theme()
        self._build_ui()

        if log_path is not None:
            self._log(f"Session log: {log_path}")

        # Probe environment after UI is up
        QTimer.singleShot(500, self._probe_and_init)

    # ── UI Construction ──

    def _build_ui(self):
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 6, 10, 4)
        root.setSpacing(4)

        # ── Header ──
        header = QWidget()
        header_lay = QVBoxLayout(header)
        header_lay.setContentsMargins(0, 0, 0, 0)
        header_lay.setSpacing(0)

        title = QLabel("OpenTranscode")
        title.setFont(QFont("Segoe UI", 22, QFont.Weight.Bold))
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("color: #d4aa50; letter-spacing: 4px;")
        header_lay.addWidget(title)

        subtitle = QLabel('dcos.net  //  concurrent open-source transcoding')
        subtitle.setFont(QFont("Consolas", 8))
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setStyleSheet("color: #555; letter-spacing: 2px;")
        header_lay.addWidget(subtitle)

        accent = QWidget()
        accent.setFixedHeight(1)
        accent.setStyleSheet("background: qlineargradient(x1:0, y1:0, x2:1, y2:0,"
                               "stop:0 transparent, stop:0.15 #d4aa5044,"
                               "stop:0.5 #d4aa5088, stop:0.85 #d4aa5044, stop:1 transparent);")
        header_lay.addWidget(accent)

        root.addWidget(header)

        # ── Paths ──
        path_grp = QGroupBox("Paths")
        path_lay = QVBoxLayout(path_grp)
        path_lay.setSpacing(2)
        path_lay.setContentsMargins(10, 14, 10, 8)

        self.in_path_edit = QLineEdit(str(Path.home() / "Videos" / "INCOMING"))
        self.out_path_edit = QLineEdit(str(Path.home() / "Videos" / "ARCHIVE"))
        for label_text, line_edit in [
            ("IN:", self.in_path_edit),
            ("OUT:", self.out_path_edit),
        ]:
            row = QHBoxLayout()
            row.setSpacing(6)
            lbl = QLabel(label_text)
            lbl.setFixedWidth(28)
            lbl.setStyleSheet("color: #d4aa50; font-family: 'Consolas', monospace; font-weight: bold; font-size: 10px;")
            row.addWidget(lbl)
            row.addWidget(line_edit, 1)
            btn_browse = QPushButton("...")
            btn_browse.setObjectName("btnBrowse")
            btn_browse.setFixedSize(30, 22)
            btn_browse.setToolTip("Browse")
            btn_browse.clicked.connect(
                lambda checked, le=line_edit, is_dir=True: self._browse(le, is_dir)
            )
            row.addWidget(btn_browse)
            path_lay.addLayout(row)

        root.addWidget(path_grp)

        # ── Encoder Chain ──
        codec_grp = QGroupBox("Encoder Chain")
        codec_lay = QHBoxLayout(codec_grp)
        codec_lay.setSpacing(8)
        codec_lay.setContentsMargins(10, 14, 10, 8)

        for col_idx, (label, combo_items, slot) in enumerate([
            ("VIDEO", [vc.label for vc in VIDEO_CODECS], self._on_codec_changed),
            ("PRESET", [], None),
            ("AUDIO", [ap.label for ap in AUDIO_PROFILES], self._on_audio_changed),
            ("CONTAINER", [cp.label for cp in CONTAINER_PROFILES], self._on_container_changed),
            ("RESOLUTION", [], self._on_resolution_changed),
            ("SUBS", [so[0] for so in SUBTITLE_OPTIONS], None),
        ]):
            col = QVBoxLayout()
            col.setSpacing(1)
            lbl = QLabel(label)
            lbl.setStyleSheet("color: #666; font-size: 7px; letter-spacing: 1px;")
            col.addWidget(lbl)

            combo = QComboBox()
            combo.setFixedHeight(24)
            if combo_items:
                combo.addItems(combo_items)
            if slot:
                combo.currentIndexChanged.connect(slot)
            col.addWidget(combo)
            codec_lay.addLayout(col)

            if label == "VIDEO":
                self.codec_combo = combo
            elif label == "PRESET":
                self.preset_combo = combo
                self._populate_presets(0)
                self.preset_combo.setCurrentIndex(1)
            elif label == "AUDIO":
                self.audio_combo = combo
            elif label == "CONTAINER":
                self.container_combo = combo
            elif label == "RESOLUTION":
                self.resolution_combo = combo
                self._populate_resolution_combo()
            elif label == "SUBS":
                self.subs_combo = combo

        root.addWidget(codec_grp)

        # ── Side panel: compact knobs ──
        knobs_panel = QWidget()
        knobs_panel.setFixedWidth(170)
        knobs_lay = QVBoxLayout(knobs_panel)
        knobs_lay.setContentsMargins(6, 8, 6, 8)
        knobs_lay.setSpacing(6)
        knobs_lay.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)

        # CRF Knob — amber
        # default_val mirrors VIDEO_CODECS[0].default_crf (AV1, the initial
        # codec selection): the combo's changed-signal is only wired AFTER
        # the box is populated, so nothing refreshes the knob until the
        # user actually switches codecs.
        self.crf_knob = RadioKnob(
            min_val=18, max_val=52, default_val=VIDEO_CODECS[0].default_crf,
            label="Quality",
            unit="CRF",
            color=(212, 170, 80),
            num_ticks=18,
            num_labels=4,
            snap_ticks=True,
            compact=True,
        )
        self.crf_knob.valueChanged.connect(self._on_crf_knob_changed)
        knobs_lay.addWidget(self.crf_knob, 0, Qt.AlignmentFlag.AlignHCenter)

        # Volume Knob — green (dual-pass loudnorm target)
        self.vol_knob = RadioKnob(
            min_val=-20.0, max_val=6.0, default_val=0.0,
            label="LUFS",
            unit="dB",
            color=(64, 208, 96),
            num_ticks=27,
            num_labels=4,
            snap_ticks=True,
            compact=True,
        )
        self.vol_knob.setToolTip(
            "Dual-pass audio normalization target (EBU R128 LUFS).\n"
            "0 = off (pass-through).\n"
            "Each file is analyzed individually: loudnorm measures its\n"
            "current LUFS and true peak, then computes the exact gain\n"
            "to hit this target. If the gain would push peaks above\n"
            "-1.5 dBTP, gain is reduced to keep 15%% headroom.\n"
            "Common targets: -14 (streaming), -16 (broadcast), -23 (cinema)."
        )
        self.vol_knob.valueChanged.connect(self._on_vol_knob_changed)
        knobs_lay.addWidget(self.vol_knob, 0, Qt.AlignmentFlag.AlignHCenter)

        # ── Filter row (v4.8.2) ──
        # The FILTER field holds a long comma-separated extension list; when
        # it shared one row with four checkboxes and the GPU/ENGINE combos it
        # was squeezed into a sliver. It now gets its own line together with
        # the delete-source toggle; the remaining toggles and combos moved
        # down to the options row below.
        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        opt_lbl = QLabel("FILTER")
        opt_lbl.setFixedWidth(44)
        opt_lbl.setStyleSheet("color: #666; font-size: 7px; letter-spacing: 1px;")
        filter_row.addWidget(opt_lbl)
        self.ext_edit = QLineEdit(", ".join(sorted(DEFAULT_INPUT_EXTENSIONS)))
        self.ext_edit.setFixedHeight(22)
        self.ext_edit.setToolTip("File extensions to process. Separate with commas.")
        filter_row.addWidget(self.ext_edit, 1)

        self.del_check = QCheckBox("Delete source after verify")
        self.del_check.setObjectName("dangerCheck")
        self.del_check.setToolTip(
            "Sources are only deleted after all files finish and cleanup passes.\n"
            "If any file fails, you will be prompted before deletion."
        )
        filter_row.addWidget(self.del_check)

        # ── Options row ──
        opt_row = QHBoxLayout()
        opt_row.setSpacing(8)

        # v5-01: Force checkbox — skip ffprobe validation and attempt encode
        # even for files ffprobe cannot read. Use for the rare edge case where
        # ffprobe fails but the file is actually valid. Default OFF — most
        # "ffprobe can't read" files are genuinely invalid (failed downloads,
        # HTML saved as .mp4, truncated files, etc.).
        self.force_check = QCheckBox("Force (skip validation)")
        self.force_check.setToolTip(
            "Skip ffprobe pre-validation and attempt encode even for files\n"
            "ffprobe cannot read. Useful for the rare case where ffprobe\n"
            "fails but the file is actually valid (rare codec, broken\n"
            "container metadata). WARNING: with this enabled, invalid files\n"
            "(failed downloads, HTML, truncated) will waste the full\n"
            "per-file timeout before failing."
        )
        opt_row.addWidget(self.force_check)

        # v4.4.3: av1an toggle — UI equivalent of --use-av1an. Default OFF
        # (ffmpeg-only is the reliable default). When ON, the av1an chunk-
        # parallel encode path runs (requires VapourSynth + source plugins).
        # The user-facing label is "av1an (chunk-parallel)" so it's clear
        # what they're opting into without CLI flags.
        self.av1an_check = QCheckBox("av1an (chunk-parallel)")
        self.av1an_check.setToolTip(
            "Use av1an chunk-parallel encoding instead of single-pass ffmpeg.\n"
            "Faster on multi-core machines WITH working VapourSynth setup,\n"
            "but more fragile (y4m pipe breaks, concat failures on phone\n"
            "videos with sparse keyframes). Default OFF = ffmpeg-only,\n"
            "which is more reliable across distros."
        )
        opt_row.addWidget(self.av1an_check)

        # v4.4.4: inline-scale toggle — UI equivalent of --inline-scale.
        # Default OFF (use CRF-16 pre-scale intermediate, robust). When ON,
        # the scale/pad filter chain is passed directly to av1an via
        # --ffmpeg-filter-args, skipping the intermediate file entirely.
        # This eliminates the 0.5-0.8x source size temp file that was
        # crashing 10GB+ encodes with mysterious "ffmpeg error (rc=234)"
        # messages (lossless intermediate was filling the disk).
        self.inline_scale_check = QCheckBox("Inline scale (no intermediate)")
        self.inline_scale_check.setToolTip(
            "Skip the CRF-16 pre-scale intermediate file when a target\n"
            "resolution is selected. The scale/pad filter chain is passed\n"
            "directly to av1an via --ffmpeg-filter-args instead.\n\n"
            "ON  = no intermediate file, faster, no extra disk usage.\n"
            "      May fail on older av1an builds with filter-arg quirks.\n"
            "OFF = pre-scale to a CRF-16 (visually lossless) intermediate\n"
            "      file first, then encode. More robust but writes a\n"
            "      0.5-0.8x source size temp file and runs an extra pass.\n\n"
            "Recommendation: ON for large files (≥10GB) with scaling.\n"
            "Default OFF for compatibility."
        )
        opt_row.addWidget(self.inline_scale_check)

        # v4.13.0: resumable-encoding toggle — UI equivalent of
        # --no-resume (inverted: the box is the feature, the flag turns
        # it off). Default ON: long CPU encodes checkpoint every segment
        # so an interrupted run finishes where it left off.
        self.resume_check = QCheckBox("Resumable (checkpoints)")
        self.resume_check.setChecked(True)
        self.resume_check.setToolTip(
            "Encode long files as checkpointed segments (10-minute\n"
            "default). If the encode is interrupted — STOP, timeout,\n"
            "crash, power loss — the next run finishes from where it\n"
            "stopped instead of restarting a multi-hour encode.\n"
            "Checkpoints live in ~/.cache/OpenTranscode/resume/ and are\n"
            "deleted once the output verifies (or after 14 days unused).\n"
            "Applies to the CPU ffmpeg path for files longer than twice\n"
            "the segment length."
        )
        opt_row.addWidget(self.resume_check)

        # v4.6.0: ENGINE selector — Auto (GPU if available) / GPU / CPU.
        # Auto uses the NVENC hardware encoder for the selected codec
        # family when the environment probe's live encode test proved it
        # works (av1 → av1_nvenc on RTX 40+, hevc → hevc_nvenc on every
        # NVENC generation); otherwise it stays on the CPU encoders. GPU
        # mode runs through the single-pass ffmpeg path — av1an cannot
        # drive NVENC, and one NVENC process outruns chunk-parallel CPU
        # workers anyway.
        self.engine_combo = QComboBox()
        self.engine_combo.addItems([
            "Engine: Auto (GPU if available)",
            "Engine: GPU (NVENC)",
            "Engine: CPU",
            "Engine: Hybrid (GPU + CPU)",
        ])
        self.engine_combo.setToolTip(
            "Video encode engine.\n\n"
            "Auto — use the NVENC GPU encoder when the selected codec\n"
            "   family has one AND a live encode test proved it works on\n"
            "   this system; fall back to CPU otherwise (default).\n"
            "GPU — force NVENC (hevc_nvenc / av1_nvenc); falls back to\n"
            "   CPU with a log message when unavailable. GPU encodes run\n"
            "   via single-pass ffmpeg (av1an chunking is not used).\n"
            "CPU — force the software encoders (SVT-AV1 / VP9 / x265).\n"
            "Hybrid — run BOTH at once: the queue is split between a\n"
            "   GPU lane and a CPU lane (balanced by file size), so the\n"
            "   CPU cores are not idle while NVENC encodes. With av1an\n"
            "   enabled the CPU lane uses chunk-parallel too. GPU-lane\n"
            "   files get NVENC quality; CPU-lane files get software-\n"
            "   encoder quality. Needs 2+ encodable files.\n"
        )
        self.engine_combo.setFixedHeight(24)
        # v4.7.1: self.env is None (or absent) until _probe_and_init
        # runs AFTER _build_ui — the pre-select must not touch it here.
        _engine_flags = getattr(getattr(self, "env", None), "av1an_flags", None) or {}
        _engine_pref = _engine_flags.get("engine")
        _engine_index = {"auto": 0, "gpu": 1, "cpu": 2, "hybrid": 3}
        self.engine_combo.setCurrentIndex(_engine_index.get(_engine_pref, 0))

        # v4.8.0: GPU capability-profile dropdown. Entries combine whole
        # card generations (same silicon = same encoding behaviour) and
        # include data-center + crypto-era oddballs. "Auto-detect" uses
        # the probe's name match; a specific profile forces the API even
        # when auto-match fails. The rebuild-from-git dep tree extends
        # with the selected profile's packages.
        _GPU_PROFILES = GPU_PROFILES
        self.gpu_combo = QComboBox()
        self.gpu_combo.addItem("GPU: Auto-detect")
        for _gp in _GPU_PROFILES:
            self.gpu_combo.addItem(f"GPU: {_gp.label}")
        self.gpu_combo.setToolTip(
            "Hardware encoder capability class.\n"
            "Auto-detect matches your card via nvidia-smi/lspci and the\n"
            "live encode probe decides what actually works. Forcing a\n"
            "profile also extends the REBUILD FROM GIT dependency tree\n"
            "with that GPU's packages (nv-codec-headers / VAAPI / QSV)."
        )
        self.gpu_combo.setFixedHeight(24)
        _gpu_pref = _engine_flags.get("gpu_profile")
        _gpu_keys = ["auto"] + [_gp.key for _gp in _GPU_PROFILES]
        self.gpu_combo.setCurrentIndex(
            _gpu_keys.index(_gpu_pref) if _gpu_pref in _gpu_keys else 0
        )
        self.gpu_combo.currentIndexChanged.connect(self._on_gpu_profile_changed)
        # v4.8.1: ENGINE = CPU makes the GPU choice inert — grey it out.
        # The "None (CPU-only encode)" entry stays available for users
        # who have a GPU in the box but don't want encoding on it.
        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)
        self._update_gpu_combo_state()
        _gpu_lay = QVBoxLayout()
        _gpu_lay.setSpacing(1)
        _gpu_lbl = QLabel("GPU")
        _gpu_lbl.setStyleSheet("color: #666; font-size: 7px; letter-spacing: 1px;")
        _gpu_lay.addWidget(_gpu_lbl)
        _gpu_lay.addWidget(self.gpu_combo)
        opt_row.addLayout(_gpu_lay)
        _engine_lay = QVBoxLayout()
        _engine_lay.setSpacing(1)
        _engine_lbl = QLabel("ENGINE")
        _engine_lbl.setStyleSheet("color: #666; font-size: 7px; letter-spacing: 1px;")
        _engine_lay.addWidget(_engine_lbl)
        _engine_lay.addWidget(self.engine_combo)
        opt_row.addLayout(_engine_lay)
        root.addLayout(filter_row)
        root.addLayout(opt_row)

        # ── Log + Knobs: horizontal split ──
        mid_split = QHBoxLayout()
        mid_split.setSpacing(6)

        # Log: LED terminal (takes remaining space)
        self.log_box = QTextEdit()
        self.log_box.setObjectName("logBox")
        self.log_box.setReadOnly(True)
        mid_split.addWidget(self.log_box, 1)

        # Knobs panel on the right
        mid_split.addWidget(knobs_panel)

        root.addLayout(mid_split, 1)

        # ── Status Bar: LED readout ──
        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status_label = QLabel("  INITIALIZING...")
        self.status_label.setStyleSheet(
            "color: #d4aa50; font-family: 'Consolas', 'DejaVu Sans Mono', monospace; font-size: 10px;"
        )
        self.status.addWidget(self.status_label, 1)

        # ── Transport Buttons ──
        btn_lay = QHBoxLayout()
        btn_lay.setSpacing(8)

        self.btn_run = QPushButton("  >  ENCODE")
        self.btn_run.setObjectName("btnRun")
        self.btn_run.setFixedHeight(40)
        self.btn_run.setEnabled(False)
        self.btn_run.clicked.connect(self._start_process)
        btn_lay.addWidget(self.btn_run)

        self.btn_stop = QPushButton("  []  STOP")
        self.btn_stop.setObjectName("btnStop")
        self.btn_stop.setFixedHeight(40)
        self.btn_stop.clicked.connect(self._stop_process)
        self.btn_stop.setEnabled(False)
        btn_lay.addWidget(self.btn_stop)

        self.btn_rebuild = QPushButton("  <>  REBUILD FROM GIT")
        self.btn_rebuild.setObjectName("btnRebuild")
        self.btn_rebuild.setFixedHeight(40)
        self.btn_rebuild.setToolTip(
            "Compile VapourSynth + av1an + BestSource from git source.\n"
            "Resolves ABI/version mismatch when package managers\n"
            "install incompatible versions. ALWAYS available — even on a\n"
            "bare system: it first generates its own dependency tree\n"
            "(installs missing build tools + zimg via the distro package\n"
            "manager, one privilege prompt) and then builds everything\n"
            "into ~/.local / ~/.cargo (no system changes)."
        )
        self.btn_rebuild.clicked.connect(self._manual_rebuild)
        # v4.7.1: ALWAYS usable — the build generates its own dependency
        # tree, so it must not depend on a successful probe (a failed
        # probe is exactly when you need it).
        btn_lay.addWidget(self.btn_rebuild)

        self.btn_about = QPushButton("  ?  ABOUT / LICENSES")
        self.btn_about.setObjectName("btnAbout")
        self.btn_about.setFixedHeight(40)
        self.btn_about.setToolTip(
            "Show open-source license attributions for all\n"
            "third-party components invoked by this application."
        )
        self.btn_about.clicked.connect(self._show_license_dialog)
        btn_lay.addWidget(self.btn_about)

        # v4.14.0: RELEASE PARTIALS — abandon interrupted-encode
        # checkpoints on demand. Checkpoints free themselves when an
        # output verifies and expire after 14 days, but a deliberately
        # abandoned encode (settings changed, queue cancelled, disk
        # needed now) should not wait for the GC.
        self.btn_release = QPushButton("  x  RELEASE PARTIALS")
        self.btn_release.setObjectName("btnStop")
        self.btn_release.setFixedHeight(40)
        self.btn_release.setToolTip(
            "Delete every resumable-encode checkpoint (interrupted\n"
            "encodes saved in ~/.cache/OpenTranscode/resume/).\n"
            "Use this to abandon partial transcodes you do not want:\n"
            "the disk space comes back immediately and those files\n"
            "restart from zero if you ever encode them again.\n"
            "Finished outputs are NOT touched."
        )
        self.btn_release.clicked.connect(self._on_release_partials)
        btn_lay.addWidget(self.btn_release)
        root.addLayout(btn_lay)

        # ── Footer ──
        footer = QWidget()
        footer_lay = QHBoxLayout(footer)
        footer_lay.setContentsMargins(6, 4, 6, 2)
        footer_lay.setSpacing(0)

        link_lbl = QLabel(
            '<a href="http://git.dcos.net/dcosnet/OpenTranscode" '
            'style="color: #888; text-decoration: none;">Visit Homepage</a>'
        )
        link_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        link_lbl.setOpenExternalLinks(True)
        link_lbl.setStyleSheet("font-size: 8px;")
        footer_lay.addWidget(link_lbl)

        footer_lay.addStretch()

        copy_lbl = QLabel(
            'AGPL-3.0  |  Jeremy Anderson - <a href="http://dcos.net" '
            'style="color: #888; text-decoration: none;">dcos.net</a>  |  '
            '<a href="mailto:info@dcos.net" '
            'style="color: #888; text-decoration: none;">info@dcos.net</a>  (c) 2026'
        )
        copy_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        copy_lbl.setOpenExternalLinks(True)
        copy_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        copy_lbl.setStyleSheet("color: #555; font-size: 8px;")
        footer_lay.addWidget(copy_lbl)

        root.addWidget(footer)

    def _apply_mmd3_theme(self):
        self.setStyle(QStyleFactory.create("Fusion"))
        self.setStyleSheet(MMD3_QSS)
        # Palette as fallback for things QSS doesn't cover
        p = QPalette()
        p.setColor(QPalette.ColorRole.Window,          QColor(26, 26, 30))
        p.setColor(QPalette.ColorRole.WindowText,      QColor(200, 200, 200))
        p.setColor(QPalette.ColorRole.Base,            QColor(20, 20, 24))
        p.setColor(QPalette.ColorRole.AlternateBase,   QColor(40, 40, 46))
        p.setColor(QPalette.ColorRole.ToolTipBase,     QColor(30, 30, 36))
        p.setColor(QPalette.ColorRole.ToolTipText,     QColor(200, 200, 200))
        p.setColor(QPalette.ColorRole.Text,            QColor(200, 200, 200))
        p.setColor(QPalette.ColorRole.Button,          QColor(40, 40, 46))
        p.setColor(QPalette.ColorRole.ButtonText,      QColor(200, 200, 200))
        p.setColor(QPalette.ColorRole.Highlight,       QColor(212, 170, 80))
        p.setColor(QPalette.ColorRole.HighlightedText, QColor(0, 0, 0))
        QApplication.instance().setPalette(p)

    # ── Slots ──

    @Slot()
    def _on_codec_changed(self, idx: int):
        self._populate_presets(idx)
        profile = VIDEO_CODECS[idx]
        lo, hi = profile.crf_range
        self.crf_knob.min_val = lo
        self.crf_knob.max_val = hi
        self.crf_knob.setValue(float(profile.default_crf))
        # Auto-select best container via index lookup — no for-loop, no break.
        # next(..., None) returns the first match or None; the if guards the
        # block so we only touch container_combo when a match was found.
        match = next(
            (i for i, cp in enumerate(CONTAINER_PROFILES)
             if cp.ext == profile.container),
            None,
        )
        if match is not None:
            self.container_combo.blockSignals(True)
            self.container_combo.setCurrentIndex(match)
            self.container_combo.blockSignals(False)
        # Re-evaluate compatibility after auto-container change.
        self._check_combo_compatibility()

    def _populate_presets(self, codec_idx: int):
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        if 0 <= codec_idx < len(VIDEO_CODECS):
            self.preset_combo.addItems(VIDEO_CODECS[codec_idx].presets)
        self.preset_combo.blockSignals(False)

    @Slot()
    def _on_container_changed(self, idx: int):
        if idx >= 0:
            ext = CONTAINER_PROFILES[idx].ext
            self._log(f"Container set to: {ext}")
        self._check_combo_compatibility()

    @Slot()
    def _on_audio_changed(self, idx: int):
        if idx >= 0:
            self._log(f"Audio set to: {AUDIO_PROFILES[idx].label}")
        self._check_combo_compatibility()

    def _check_combo_compatibility(self) -> list[str]:
        """Check current video/audio/container combination for known
        incompatibilities. Logs every warning and returns the full list
        (empty if clean). Hard incompatibilities (which would fail at
        encode/mux time) are prefixed ``INCOMPATIBLE:`` and also block
        the Start button via _start_process. Soft warnings are prefixed
        ``WARNING:`` and only appear in the log.

        Safe to call during __init__ — every attribute is guarded.

        Refactored to table-driven dispatch: every rule is a tuple of
        (predicate, severity, message-fn), evaluated by a single loop.
        Adding a new rule is a one-line table change; no nested ifs.

        SEI CERT STR09-C spirit: predicates return plain bool, never None;
        messages are produced only when their predicate fires, so the
        severity prefix is always consistent with the predicate outcome.
        """
        # Resolve current selection with full defensive validation.
        # All four early returns return the same value ([]), so this
        # block reads as a flat guard rather than a nested decision tree.
        if not all(hasattr(self, attr) for attr in
                   ("codec_combo", "audio_combo", "container_combo")):
            return []

        codec_idx = self.codec_combo.currentIndex()
        audio_idx = self.audio_combo.currentIndex()
        container_idx = self.container_combo.currentIndex()

        if min(codec_idx, audio_idx, container_idx) < 0:
            return []

        if not (codec_idx < len(VIDEO_CODECS)
                and audio_idx < len(AUDIO_PROFILES)
                and container_idx < len(CONTAINER_PROFILES)):
            return []

        video_codec = VIDEO_CODECS[codec_idx]
        audio_profile = AUDIO_PROFILES[audio_idx]
        container = CONTAINER_PROFILES[container_idx]

        # ── Compatibility rule table ──
        # Each rule: (predicate, severity, message)
        # predicate: callable(video_codec, audio_profile, container) -> bool
        # severity:  "INCOMPATIBLE" or "WARNING"
        # message:   str (already-formatted)
        #
        # To add a new rule, append a tuple here. No code below changes.
        def _is_hevc(vc, _ap, c) -> bool:
            return vc.ffmpeg_encoder == "libx265" and c.ext == "webm"

        # v3 (OTC-012, SEI CERT STR09-C): compare against the
        # AudioProfile.ffmpeg_encoder_name field directly, not via
        # substring match on params (which could false-match a
        # hypothetical `-libiamf-mode` argument).
        def _is_iamf_non_mp4(_vc, ap, c) -> bool:
            return ap.ffmpeg_encoder_name == "libiamf" and c.ext != "mp4"

        def _is_vorbis_in_mp4(_vc, ap, c) -> bool:
            return ap.ffmpeg_encoder_name == "libvorbis" and c.ext == "mp4"

        def _is_flac_in_webm(_vc, ap, c) -> bool:
            return ap.ffmpeg_encoder_name == "flac" and c.ext == "webm"

        def _is_vp9_in_mp4(vc, _ap, c) -> bool:
            return vc.ffmpeg_encoder == "libvpx-vp9" and c.ext == "mp4"

        # v4.9.0: Theora/OGV pairing rules. Empirically verified against
        # ffmpeg 7.x: the mp4 muxer rejects Theora ("could not find tag"),
        # the webm muxer only takes VP8/VP9/AV1, and the ogg muxer only
        # takes Theora video (AV1→.ogv fails at header write). MKV+Theora
        # encodes fine but is an unusual pairing — soft warning only.
        def _is_theora_in_mp4_webm(vc, _ap, c) -> bool:
            return vc.ffmpeg_encoder == "libtheora" and c.ext in ("mp4", "webm")

        def _is_theora_in_mkv(vc, _ap, c) -> bool:
            return vc.ffmpeg_encoder == "libtheora" and c.ext == "mkv"

        def _is_non_theora_in_ogv(vc, _ap, c) -> bool:
            return c.ext == "ogv" and vc.ffmpeg_encoder != "libtheora"

        rules: tuple[tuple, ...] = (
            (_is_hevc,           "INCOMPATIBLE",
             "x265 (HEVC) cannot be muxed into WebM. Use MKV or MP4 instead."),
            (_is_iamf_non_mp4,   "INCOMPATIBLE",
             f"IAMF audio requires the MP4 container — cannot mux into "
             f"{container.ext.upper()}. Switch container to MP4."),
            (_is_vorbis_in_mp4,  "WARNING",
             "Vorbis in MP4 has limited player support. Consider Opus or MKV/WebM."),
            (_is_flac_in_webm,   "WARNING",
             "FLAC in WebM is rarely supported by players. Consider MKV instead."),
            (_is_vp9_in_mp4,     "WARNING",
             "VP9 in MP4 has uneven player support. WebM is the native VP9 container."),
            (_is_theora_in_mp4_webm, "INCOMPATIBLE",
             f"Theora cannot be muxed into {container.ext.upper()} — "
             f"the muxer rejects it. Use OGV (native) or MKV."),
            (_is_theora_in_mkv,  "WARNING",
             "Theora in MKV is valid but unusual — OGV is the native "
             "Theora container."),
            (_is_non_theora_in_ogv, "INCOMPATIBLE",
             "Ogg/OGV only muxes Theora video — switch the VIDEO codec to "
             "Theora or pick a different container."),
        )

        # Single-pass evaluation: build the warnings list by filtering
        # the rule table through each predicate. No nested if/elif.
        warnings: list[str] = [
            f"{severity}: {message}"
            for predicate, severity, message in rules
            if predicate(video_codec, audio_profile, container)
        ]

        for w in warnings:
            self._log(w)

        return warnings

    def _populate_resolution_combo(self):
        """Populate resolution dropdown with separator headers per category.

        Refactored with PEP 634/868 structural pattern matching: the
        category-transition decision is expressed as a single match
        statement instead of nested ifs. The match value is a 2-tuple
        of (current_category, previous_category); each case is a flat
        pattern, no nesting.
        """
        # Maps combo box position -> RESOLUTION_PRESETS index.
        # Separators occupy combo positions too, so we must track them.
        self._res_preset_indices: dict[int, int] = {}
        last_cat: str | None = None
        combo_pos = 0

        for i, rp in enumerate(RESOLUTION_PRESETS):
            # Single-level decision: insert separator only when transitioning
            # to a new category AND we are not on the first category.
            match (rp.category, last_cat):
                case (cat, prev) if cat != prev and prev is not None:
                    self.resolution_combo.insertSeparator(combo_pos)
                    combo_pos += 1  # separator takes a slot

            last_cat = rp.category
            self.resolution_combo.addItem(rp.label)
            self._res_preset_indices[combo_pos] = i
            combo_pos += 1

    def _get_current_resolution(self) -> ResolutionProfile:
        """Get the ResolutionProfile for the current combo selection, handling separators."""
        combo_idx = self.resolution_combo.currentIndex()
        preset_i = self._res_preset_indices.get(combo_idx)
        if preset_i is not None:
            return RESOLUTION_PRESETS[preset_i]
        return RESOLUTION_PRESETS[0]

    @Slot()
    def _on_resolution_changed(self, idx: int):
        rp = self._get_current_resolution()
        if rp.width is not None:
            self._log(
                f"Resolution: {rp.width}x{rp.height} ({rp.aspect_label}) — "
                f"files will be pre-scaled with ffmpeg before encoding."
            )
        else:
            self._log("Resolution: Original (no scaling).")

    @Slot(float)
    def _on_crf_knob_changed(self, val: float):
        direction = "higher quality" if val < 28 else ("balanced" if val < 38 else "smaller file")
        # v4.9.0: Theora's -q:v scale is inverted relative to the knob
        # (higher q = better); show the translated value so the number the
        # encoder will actually receive is never a mystery.
        codec_idx = getattr(self.codec_combo, "currentIndex", lambda: -1)()
        if 0 <= codec_idx < len(VIDEO_CODECS) and \
                VIDEO_CODECS[codec_idx].ffmpeg_encoder == "libtheora":
            self._log(
                f"CRF: {val:.0f} ({direction}) → Theora -q:v "
                f"{theora_quality_from_crf(int(round(val)))}"
            )
        else:
            self._log(f"CRF: {val:.0f} ({direction})")

    @Slot(float)
    def _on_vol_knob_changed(self, val: float):
        if abs(val) < 0.01:
            self._log("Audio normalization: OFF (pass-through)")
        else:
            direction = "louder" if val > 0 else "quieter"
            self._log(f"Audio normalization: {val:+.1f} dB ({direction})")


    @Slot()
    def _browse(self, line_edit: QLineEdit, is_dir: bool = True):
        if is_dir:
            path = QFileDialog.getExistingDirectory(self, "Select Directory")
            if path:
                line_edit.setText(path)

    def _log(self, msg: str):
        # v4.13.0: tee every line to the session log file so a finished
        # (or crashed) session leaves a diagnosable transcript on disk.
        session_log = getattr(self, "_session_log", None)
        if session_log is not None:
            session_log.write(msg)
        # Guard against signals (combo currentIndexChanged, knob valueChanged,
        # etc.) firing during __init__ before self.log_box has been
        # constructed. Without this, the first addItem() on any combo
        # triggers its slot, which calls _log(), which dereferences
        # self.log_box while it is still None -> AttributeError -> crashes
        # the app on launch. Also buffer messages so they aren't lost.
        if not hasattr(self, "log_box") or self.log_box is None:
            buffered = getattr(self, "_log_buffer", None)
            if buffered is None:
                buffered = self._log_buffer = []
            buffered.append(msg)
            return
        # Flush any messages that arrived before log_box existed.
        buffered = getattr(self, "_log_buffer", None)
        if buffered:
            for m in buffered:
                self.log_box.append(f"> {m}")
            self._log_buffer = []
        self.log_box.append(f"> {msg}")
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    # ── Environment Probe ──

    # Sentinel for "delete this key when the flags exist" — distinct
    # from every legit flag value (False, "", 0 must all survive).
    _FLAG_UNSET = object()

    def _set_cli_flag(self, key: str, value) -> None:
        """Record a CLI override for env.av1an_flags (launch-time safe).

        The probe has not run when launch_gui() executes, so overrides
        cannot touch a live EnvProbe yet. They land in the pending
        store; _probe_and_init flushes them into the real flags right
        after the probe finishes. Later calls overwrite earlier ones —
        the last CLI decision wins, exactly as if the writes had been
        direct.
        """
        self._pending_av1an_flags[key] = value

    def _clear_cli_flag(self, key: str) -> None:
        """Record a CLI override that REMOVES a probe-set flag
        (e.g. ``--chunk-method auto`` clearing the probe's
        ``chunk_method_override``)."""
        self._pending_av1an_flags[key] = self._FLAG_UNSET

    def _flush_cli_flags(self) -> None:
        """Apply pending CLI overrides onto the freshly probed env.

        The overrides are deliberately NOT cleared afterwards: the env is
        re-probed after a from-git rebuild, and a fresh probe would
        otherwise silently revert every --use-av1an/--verbose/--engine/
        --timeout... setting the session started with. Re-applying after
        each probe keeps the user's choices authoritative for the whole
        session; UI edits write through _set_cli_flag so they re-apply
        the same way.
        """
        flags = self.env.av1an_flags
        for key, value in self._pending_av1an_flags.items():
            if value is self._FLAG_UNSET:
                flags.pop(key, None)
            else:
                flags[key] = value

    def _probe_and_init(self):
        self.env = probe_environment()
        # CLI overrides (launch_gui) were recorded before this probe
        # existed — apply them to the live flags before anything reads
        # them. Runs even on probe errors: use_av1an/verbose/engine
        # remain meaningful for the failed-probe session too.
        self._flush_cli_flags()

        # --- Distro banner ---
        distro = self.env.distro
        self._log(f"Distro: {distro.name} (family={distro.family}, v{distro.version_id})")
        self._log(f"Package manager: {distro.pkg_manager}")

        # --- Warnings (info-level, not errors) ---
        for w in self.env.warnings:
            self._log(f"INFO: {w}")

        # --- Hard errors ---
        if not self.env.av1an_path:
            self._log("CRITICAL: 'av1an' not found in PATH or distro-specific paths.")
            if self.env.install_hint:
                self._log(f"  TRY: {self.env.install_hint}")
            self.status_label.setText(f"NOT READY — missing av1an ({distro.family})")
            return
        if not self.env.ffmpeg_path:
            self._log("CRITICAL: 'ffmpeg' not found in PATH or distro-specific paths.")
            if self.env.install_hint:
                self._log(f"  TRY: {self.env.install_hint}")
            self.status_label.setText(f"NOT READY — missing ffmpeg ({distro.family})")
            return

        if self.env.errors:
            for e in self.env.errors:
                self._log(f"ERROR: {e}")

        # If there are still errors after logging (e.g. missing runtime deps), block start
        if self.env.errors:
            dep_count = len(self.env.missing_dep_pkgs)
            if dep_count:
                self.status_label.setText(
                    f"NOT READY — {dep_count} runtime dep(s) missing. See log."
                )
                return

        # --- Probe results ---
        flag_info = ", ".join(f"{k}={v}" for k, v in self.env.av1an_flags.items() if k != "has_chunk_method" and k != "has_scenes")
        self._log(f"av1an: {self.env.av1an_path} (v{self.env.av1an_version or '?'})")
        if flag_info:
            self._log(f"  Flags: {flag_info}")

        if self.env.ffmpeg_version:
            self._log(f"ffmpeg: {self.env.ffmpeg_path} (v{self.env.ffmpeg_version})")

        # --- FFmpeg encoder library summary (audio-relevant only for our purposes) ---
        available_libs = [name for name, present in self.env.ffmpeg_libs.items() if present]
        missing_audio = [name for name, present in self.env.ffmpeg_libs.items()
                         if not present and name in ("libopus", "libvorbis", "flac")]
        if available_libs:
            self._log(f"  FFmpeg encoders available: {', '.join(available_libs)}")
        if missing_audio:
            self._log(f"  FFmpeg audio encoders MISSING: {', '.join(missing_audio)}")
            self._log(f"  Some audio codec options may fail. Check distro package: {distro.ffmpeg_pkg}")

        # --- Disable unavailable codec options in UI ---
        self._disable_unavailable_codecs()

        worker_count = max(1, self.env.cpu.physical_cores - 1)
        cpu = self.env.cpu
        self._log(
            f"Chunk-parallel mode: {worker_count} av1an workers "
            f"({cpu.physical_cores} physical cores, {cpu.logical_threads} logical, "
            f"{cpu.threads_per_core}T/core)"
        )

        self.btn_run.setEnabled(True)
        self.btn_run.setText("START PROCESSING")
        self.btn_rebuild.setEnabled(True)  # available after successful probe
        self.status_label.setText(self._status_summary(self.env))

        # --- License attribution banner (shown once after successful probe) ---
        # POSIX-friendly: log plain text, no escape codes, no decorative box chars
        # that might confuse terminals. Each tool is named with its SPDX id so
        # the user can audit obligations at a glance.
        self._show_license_banner()

    @staticmethod
    def _status_summary(env) -> str:
        """One-line post-probe status summary (distro | CPU | tool versions).

        SEI CERT MSC04-C: the summary is composed here and only here —
        the probe path and the post-rebuild path render identical bars.
        """
        fb_encs = [
            vc.ffmpeg_encoder for vc in VIDEO_CODECS
            if env.ffmpeg_libs.get(ffmpeg_lib_key_for(vc.ffmpeg_encoder), False)
        ]
        fb_info = f" | ffmpeg-fb:{'+'.join(fb_encs)}" if fb_encs else ""
        vs_info = f" | VS{env.vs_version}" if env.vs_version else ""
        cpu = env.cpu
        return (
            f"{env.distro.name} | {cpu.physical_cores}C/{cpu.logical_threads}T | "
            f"av1an v{env.av1an_version or '?'} | "
            f"ffmpeg v{env.ffmpeg_version or '?'}{vs_info}{fb_info}"
        )

    def _show_license_banner(self) -> None:
        """Log the active-component license summary once at startup.

        SEI CERT MSC04-C: license text lives in exactly one
        location (LICENSE_NOTICES); this method only formats it.
        """
        notices = active_license_notices(self.env)
        self._log("")
        self._log("=== Open Source License Attribution ===")
        self._log("This application invokes the following third-party tools.")
        self._log("Source code of these tools is NOT bundled; licenses flow")
        self._log("through from upstream. See About > Licenses for full text.")
        self._log("")
        for n in notices:
            self._log(f"  • {n.name} — {n.spdx}")
            self._log(f"      {n.home_url}")
        self._log("")
        self._log("End of license summary.")
        self._log("")

    def _show_license_dialog(self) -> None:
        """Open a modal dialog with the full license text.

        Triggered from the menu / button so the user can review the
        complete attribution text at any time.
        """
        notices = active_license_notices(self.env)
        text = license_banner_full(notices)
        dlg = QMessageBox(self)
        dlg.setWindowTitle("About — Open Source Licenses")
        dlg.setText("This application invokes the following open-source tools:")
        dlg.setInformativeText(text)
        dlg.setStandardButtons(QMessageBox.StandardButton.Ok)
        dlg.exec()

    def _show_pre_transcode_license_summary(self) -> None:
        """One-line license reminder logged at the start of each batch.

        Keeps the legal notice adjacent to the act of transcode, which is
        where redistribution-relevant output is produced.
        """
        notices = active_license_notices(self.env)
        self._log(f"LICENSES: {license_banner_short(notices)}")

    def _disable_unavailable_codecs(self):
        """Grey out combo entries whose FFmpeg library is missing.

        Scope rules (profiles are the source of truth — SEI CERT
        MSC04-C/STR09-C; the encoder each entry needs is read from the
        profile's own field, never from a parallel table):

        - AUDIO entries depend on their ``ffmpeg_encoder_name`` — every
          audio encode goes through ffmpeg.
        - VIDEO entries are disabled ONLY for ``ffmpeg_only`` families
          (Theora). The av1an-driven families (AV1/VP9/x265) keep their
          entries regardless of ffmpeg's encoder list because av1an
          invokes the encoder binaries directly; a missing ffmpeg lib
          merely removes the fallback there.

        One table drives both combos: rows are assembled by
        comprehension, applied by a single pass — no per-combo branching
        (step-down logic: assemble purely, apply once).
        """
        libs = self.env.ffmpeg_libs

        rows = (
            (self.audio_combo, [
                (idx, ap.ffmpeg_encoder_name,
                 "Use Rebuild from Git > ffmpeg + IAMF to enable.")
                for idx, ap in enumerate(AUDIO_PROFILES)
                if ap.ffmpeg_encoder_name
            ]),
            (self.codec_combo, [
                (idx, ffmpeg_lib_key_for(vc.ffmpeg_encoder),
                 f"This codec is ffmpeg-only — install a ffmpeg build "
                 f"with {vc.ffmpeg_encoder} support.")
                for idx, vc in enumerate(VIDEO_CODECS)
                if vc.ffmpeg_only
            ]),
        )

        for combo, entries in rows:
            for idx, lib_name, remedy in entries:
                if idx >= combo.count() or libs.get(lib_name, False):
                    continue  # not populated yet, or the library exists
                item = combo.model().item(idx)
                if item is not None:
                    item.setEnabled(False)
                    item.setToolTip(
                        f"DISABLED: FFmpeg missing {lib_name} encoder. {remedy}"
                    )
                # A disabled selection falls back to the first entry.
                if combo.currentIndex() == idx:
                    combo.setCurrentIndex(0)

    # ── Process Control ──

    def _parse_extensions(self) -> set[str]:
        """Parse the FILTER field into a normalized extension set.

        Empty parts (trailing/doubled commas) drop out before the dot
        prefix is applied, so they can never contribute a bare ".".
        Empty RESULT falls back to the default set — the filter is never
        allowed to select nothing.
        """
        parts = (p.strip().lower() for p in self.ext_edit.text().split(","))
        exts = {p if p.startswith(".") else f".{p}" for p in parts if p}
        return exts or DEFAULT_INPUT_EXTENSIONS

    @Slot()
    def _start_process(self):
        in_dir = Path(self.in_path_edit.text())
        out_dir = Path(self.out_path_edit.text())

        if not in_dir.is_dir():
            self._log(f"ERROR: Source directory does not exist: {in_dir}")
            return
        if in_dir == out_dir:
            self._log("ERROR: Source and output directories must be different.")
            return

        # ── Pre-flight: codec/container/audio compatibility check ──
        # Hard incompatibilities (prefixed "INCOMPATIBLE:") block the encode.
        warnings = self._check_combo_compatibility()
        hard_blocks = [w for w in warnings if w.startswith("INCOMPATIBLE")]
        if hard_blocks:
            self._log("ERROR: Aborting — incompatible combination selected.")
            QMessageBox.critical(
                self, "Incompatible Codec Combination",
                "The selected video/audio/container combination cannot be encoded:\n\n"
                + "\n".join(f"• {w.split(':', 1)[1].strip()}" for w in hard_blocks)
                + "\n\nFix the selection and try again."
            )
            return

        # Pre-transcode license reminder — adjacent to the act of transcode
        # so obligations are visible at the moment redistribution-relevant
        # output is produced.
        self._show_pre_transcode_license_summary()

        # If delete is enabled, collect files first for batch confirmation
        if self.del_check.isChecked():
            extensions = self._parse_extensions()
            candidates = [f for f in in_dir.rglob("*") if f.is_file() and f.suffix.lower() in extensions and not f.name.endswith(".scaled_tmp.mkv")]
            if candidates:
                total_size = sum(f.stat().st_size for f in candidates)
                reply = QMessageBox.question(
                    self, "Confirm Batch Delete",
                    f"This will delete {len(candidates)} source file(s) after successful transcode.\n"
                    f"Total size: {total_size / 1_073_741_824:.2f} GB\n\n"
                    f"Proceed?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    self._log("Cancelled: Delete not confirmed.")
                    return

        # ── v4.2.0: av1an is opt-in. Default is ffmpeg-only. ──
        # The av1an chunk-parallel path was too fragile across distros
        # (y4m pipe breaks, SvtAv1EncApp CLI quirks, VapourSynth plugin
        # issues, output buffering making it look hung). ffmpeg's
        # libsvtav1 is invoked as a library, accepts -threads correctly,
        # doesn't need VapourSynth, and produces immediate progress.
        # v4.4.3: the flag can come from the CLI (--use-av1an) OR from
        # the UI toggle (self.av1an_check). UI toggle takes precedence
        # so the user can flip it without restarting.
        cli_use_av1an = bool(self.env.av1an_flags.get("use_av1an", False))
        ui_use_av1an = (
            hasattr(self, "av1an_check") and self.av1an_check.isChecked()
        )
        use_av1an = ui_use_av1an or cli_use_av1an

        # v4.9.0: ffmpeg-only codec families (Theora) have no av1an
        # encoder — force the reliable ffmpeg path regardless of how the
        # user asked for chunk-parallel, and say so in the log.
        _codec_idx_pre = self.codec_combo.currentIndex()
        if (use_av1an and 0 <= _codec_idx_pre < len(VIDEO_CODECS)
                and VIDEO_CODECS[_codec_idx_pre].ffmpeg_only):
            use_av1an = False
            self._log(
                f"av1an: {VIDEO_CODECS[_codec_idx_pre].label} is ffmpeg-only "
                f"(no av1an encoder) — chunk-parallel disabled for this run."
            )

        # ── Pre-flight: av1an VSScript smoke test (main thread — can show dialogs) ──
        use_ffmpeg_fallback = False
        skip_encode = False
        if use_av1an and self.env.av1an_path and self.env.ffmpeg_path:
            self._log("Pre-flight: testing av1an + VapourSynth compatibility...")
            QApplication.processEvents()  # keep UI responsive
            svt_name = self.env.av1an_flags.get("svt_name", "svt_av1")
            ok, detail = _av1an_vsscript_smoke_test(
                self.env.av1an_path,
                self.env.ffmpeg_path,
                self.env.av1an_flags,
                svt_name=svt_name,
            )
            if not ok and "VSScript_API_INCOMPAT" in detail:
                # VSScript ABI mismatch detected — offer rebuild or fallback
                use_ffmpeg_fallback = self._handle_vs_incompat()
                if not use_ffmpeg_fallback:
                    # User chose rebuild or cancel — don't start encoding
                    return
            elif not ok and "INVALID_ENCODER" in detail:
                # Probe mismatch — re-detect the encoder name and retry once.
                self._log(f"  WARN: Encoder name probe mismatch. Re-detecting...")
                QApplication.processEvents()
                new_name = _detect_av1an_svt_encoder(self.env.av1an_path)
                if new_name:
                    self.env.av1an_flags["svt_name"] = new_name
                    self._log(f"  Re-detected SVT-AV1 encoder name: '{new_name}'")
                    # Retry smoke test with corrected name
                    ok2, detail2 = _av1an_vsscript_smoke_test(
                        self.env.av1an_path, self.env.ffmpeg_path,
                        self.env.av1an_flags, svt_name=new_name,
                    )
                    if ok2:
                        self._log("  OK: av1an + VapourSynth working correctly.")
                    else:
                        self._log(f"  FAIL: Still failing after re-detect: {detail2}")
                        return
                else:
                    self._log("  FAIL: Could not determine valid encoder name. Check av1an --help manually.")
                    return
            elif ok:
                self._log("  OK: av1an + VapourSynth working correctly.")
            else:
                # Smoke test failed for an unexpected reason (encoder binary
                # missing, concat method unsupported, av1an panicked, etc.).
                # Proceeding past it produces the "chunks but never saves a
                # file" symptom, because every file then fails at the same
                # point. Unknown smoke failures are therefore treated as
                # hard blocks and offer the user ffmpeg fallback if the
                # selected codec is available, otherwise abort.
                self._log(f"  FAIL: av1an smoke test failed:")
                for line in detail.splitlines()[:12]:
                    self._log(f"    {line}")
                # If ffmpeg has the matching encoder, offer fallback;
                # otherwise abort with an actionable message.
                codec_idx_pre = self.codec_combo.currentIndex()
                if 0 <= codec_idx_pre < len(VIDEO_CODECS):
                    vc = VIDEO_CODECS[codec_idx_pre]
                    lib_key = ffmpeg_lib_key_for(vc.ffmpeg_encoder)  # v3: OTC-007
                    if self.env.ffmpeg_libs.get(lib_key, False):
                        self._log(f"  FFmpeg has {vc.ffmpeg_encoder} — offering fallback.")
                        use_ffmpeg_fallback = self._handle_vs_incompat()
                        if not use_ffmpeg_fallback:
                            return
                    else:
                        self._log(
                            f"  ABORT: ffmpeg also lacks {vc.ffmpeg_encoder}. "
                            f"Install the encoder binary (e.g. SvtAv1EncApp, vpxenc, x265) "
                            f"or use the REBUILD FROM GIT button."
                        )
                        return
                else:
                    self._log("  ABORT: invalid codec selection.")
                    return
        elif not use_av1an:
            # v4.2.0: default path — skip av1an entirely, use ffmpeg.
            # This is the reliable path that works on any distro with
            # ffmpeg + libsvtav1/libvpx/libx265 installed. No VapourSynth
            # dependency, no chunk-method selection, no SvtAv1EncApp CLI
            # quirks. Single-pass ffmpeg per file.
            self._log("Encode mode: ffmpeg-only (default). Pass --use-av1an for chunk-parallel.")
            use_ffmpeg_fallback = True
        else:
            # use_av1an with NO av1an binary (and none of the smoke-test
            # branches above ran). Starting the queue here would build a
            # worker with use_ffmpeg_fallback=False and no av1an_path —
            # every file failing at spawn. Force the ffmpeg path, which
            # the encoder-availability check below then validates.
            self._log(
                "Encode mode: av1an requested but no av1an binary found — "
                "using ffmpeg-only."
            )
            use_ffmpeg_fallback = True

        codec_idx = self.codec_combo.currentIndex()
        audio_idx = self.audio_combo.currentIndex()
        container_idx = self.container_combo.currentIndex()

        # Safety: clamp codec_idx to valid range
        if not (0 <= codec_idx < len(VIDEO_CODECS)):
            self._log(f"ERROR: Invalid codec index {codec_idx}. Resetting to AV1 (SVT-AV1).")
            codec_idx = 0
            self.codec_combo.blockSignals(True)
            self.codec_combo.setCurrentIndex(0)
            self.codec_combo.blockSignals(False)

        selected_codec = VIDEO_CODECS[codec_idx]
        _enc_note = selected_codec.av1an_encoder or "none — ffmpeg-only codec"
        self._log(f"Codec: {selected_codec.label} (av1an encoder: {_enc_note})")

        # v4.6.0: read the ENGINE selector and surface the resolved engine
        # before the queue starts. The worker re-resolves against the same
        # probe data; this line tells the user what is about to happen.
        engine_sel = ("auto", "gpu", "cpu", "hybrid")[self.engine_combo.currentIndex()] \
            if hasattr(self, "engine_combo") else "auto"
        if hasattr(self, "engine_combo"):
            # Always write UI state (CLI --engine pre-selects the combo;
            # unchecking round-trips the same way as the other toggles).
            self.env.av1an_flags["engine"] = engine_sel
        gpu_preview, gpu_api = resolve_gpu_encoder(engine_sel, selected_codec, self.env)
        if gpu_preview:
            self._log(f"Engine: GPU — {gpu_preview} ({gpu_api} hardware encode)")
        elif engine_sel == "gpu":
            gpu_enc = selected_codec.gpu_encoder or "(none for this codec)"
            self._log(f"Engine: GPU requested but {gpu_enc} unavailable — will use CPU.")
        elif engine_sel == "hybrid":
            self._log("Engine: hybrid — GPU lane + CPU lane concurrently (splits the queue by size).")
        else:
            self._log("Engine: CPU (software encoders)")

        # v4.4.4: read the inline-scale checkbox into env.av1an_flags so
        # EncoderWorker.__init__'s fallback path picks it up (matches the
        # pattern used by --use-av1an, --verbose, --skip-existing, etc.).
        # Always write the UI state — this lets the user override a CLI
        # --inline-scale by unchecking the box. The CLI flag pre-checks
        # the box in launch_gui(), so the round-trip is consistent:
        #   CLI --inline-scale → checkbox pre-checked → re-read as True.
        if hasattr(self, "inline_scale_check"):
            self.env.av1an_flags["inline_scale"] = self.inline_scale_check.isChecked()
            if self.inline_scale_check.isChecked():
                self._log("Inline scale: enabled (no intermediate file for scaling).")
        # v4.13.0: resumable checkpoints — always write the UI state (the
        # CLI --no-resume pre-unchecks the box, so round-trips like the
        # other toggles).
        if hasattr(self, "resume_check"):
            self.env.av1an_flags["resumable"] = self.resume_check.isChecked()
            if not self.resume_check.isChecked():
                self._log("Resumable: disabled — interrupted encodes restart from zero.")

        # v4.7.0: kwargs shared by every lane of the queue (single
        # worker, or the GPU + CPU lanes in hybrid mode).
        common = dict(
            in_dir=in_dir,
            out_dir=out_dir,
            video_codec=selected_codec,
            audio_profile=AUDIO_PROFILES[audio_idx],
            container=CONTAINER_PROFILES[container_idx],
            crf=self.crf_knob.intValue(),
            preset_label=self.preset_combo.currentText(),
            delete_source=self.del_check.isChecked(),
            extensions=self._parse_extensions(),
            resolution=self._get_current_resolution(),
            audio_level_db=self.vol_knob.value(),
            subtitle_lang=SUBTITLE_OPTIONS[self.subs_combo.currentIndex()][1],
            force=self.force_check.isChecked(),  # v5-01
        )

        # ── v4.7.0: hybrid (GPU + CPU lanes run concurrently) ──
        if engine_sel == "hybrid":
            if self._start_hybrid(common, use_ffmpeg_fallback, use_av1an):
                self.btn_run.setEnabled(False)
                self.btn_run.setText("RUNNING...")
                self.btn_stop.setEnabled(True)
                self.btn_rebuild.setEnabled(False)
                self.btn_release.setEnabled(False)
                for w in self.workers:
                    w.start()
                return
            self._log("Hybrid unavailable — falling back to a single CPU queue.")
            engine_sel = "cpu"

        self.worker = EncoderWorker(
            **common,
            env=self.env,
            use_ffmpeg_fallback=use_ffmpeg_fallback,
            engine=engine_sel,  # v4.6.0: Auto/GPU/CPU engine selector
        )
        self._set_workers([self.worker])

        self.btn_run.setEnabled(False)
        self.btn_run.setText("RUNNING...")
        self.btn_stop.setEnabled(True)
        self.btn_rebuild.setEnabled(False)
        self.btn_release.setEnabled(False)
        self.worker.start()

    @Slot()
    def _on_engine_changed(self, index: int):
        """v4.8.1: ENGINE = CPU disables the GPU dropdown (the choice
        would have no effect); every other engine keeps it live."""
        self._update_gpu_combo_state()

    def _update_gpu_combo_state(self):
        cpu_only = self.engine_combo.currentIndex() == 2  # "Engine: CPU"
        self.gpu_combo.setEnabled(not cpu_only)
        self.gpu_combo.setToolTip(
            "ENGINE is CPU — the GPU choice has no effect."
            if cpu_only else
            "Hardware encoder capability class.\n"
            "Auto-detect matches your card via nvidia-smi/lspci and the\n"
            "live encode probe decides what actually works. Forcing a\n"
            "profile also extends the REBUILD FROM GIT dependency tree\n"
            "with that GPU's packages (nv-codec-headers / VAAPI / QSV).\n"
            "'None (CPU-only encode)' opts out even when a GPU exists."
        )

    @Slot()
    def _on_gpu_profile_changed(self, index: int):
        """v4.8.0: persist the GPU capability-profile selection so both
        the engine resolution and the rebuild dep tree pick it up.

        v4.14.1: the functional smoke results in env.gpu cover the
        AUTO-MATCHED profile only. When the user forces a DIFFERENT
        profile, its API's encoders get smoke-tested here — otherwise
        resolve_gpu_encoder treats the selection as non-functional (it
        never is, having never been tested) and silently encodes on the
        CPU despite the explicit selection.
        """
        if not getattr(self, "env", None):
            return  # UI build phase — env probe hasn't run yet
        if index <= 0:
            self.env.av1an_flags["gpu_profile"] = "auto"
            return
        profile = GPU_PROFILES[index - 1]
        self.env.av1an_flags["gpu_profile"] = profile.key
        self._log(f"GPU profile: {profile.key}")
        gpu = getattr(self.env, "gpu", None)
        if gpu is None or profile.key == gpu.profile_key:
            return  # same profile the probe already smoke-tested
        ffmpeg_bin = self.env.ffmpeg_path
        if not ffmpeg_bin or profile.api not in ("vaapi", "qsv"):
            return
        self._log(f"GPU profile: live-testing {profile.key} encoders...")
        if profile.api == "vaapi":
            results, details = _smoke_vaapi(ffmpeg_bin, profile)
        else:
            results, details = _smoke_qsv(ffmpeg_bin, profile)
        gpu.functional.update(results)
        gpu.details.update(details)
        ok = [e for e, works in results.items() if works]
        if ok:
            self._log(f"GPU profile: {profile.key} usable — {', '.join(ok)}")
        else:
            first = next((d for d in details.values() if d), "")
            self._log(
                f"GPU profile: {profile.key} encoders NOT usable"
                f"{f' — {first}' if first else ''} (falls back to CPU)"
            )

    def _set_workers(self, workers: list) -> None:
        """v4.7.0: register the active lane worker(s) and wire their
        signals. STOP iterates every lane; _on_finished aggregates the
        per-lane summaries into one.

        QThread.finished is wired alongside finished_queue as a safety
        net: the worker emits finished_queue on its normal exits (and
        from its last-resort except/finally), but a worker that dies
        before even entering that harness must still re-enable the
        transport — _on_finished is idempotent per worker, so a double
        delivery (normal emit + thread finish) is harmless.
        """
        self.workers = list(workers)
        self._hybrid_pending = len(self.workers)
        self._hybrid_totals = [0, 0]
        self._finalized_workers = set()
        for w in self.workers:
            w.log_msg.connect(self._log)
            w.progress_msg.connect(self._on_progress)
            w.finished_queue.connect(self._on_finished)
            w.finished.connect(
                lambda ok=0, fail=0, wr=w: self._on_finished(ok, fail, worker=wr)
            )

    def _start_hybrid(self, common: dict, use_ffmpeg_fallback: bool,
                      use_av1an: bool) -> bool:
        """v4.7.0: split the queue between a GPU lane (NVENC) and a CPU
        lane (software encoders, or av1an chunk-parallel when opted in —
        so NVENC + chunk workers + software can all run at once).

        Constructs both workers on success and returns True. Returns
        False (with a logged reason) when hybrid cannot apply; the caller
        falls back to a single-lane queue.
        """
        gpu_enc, _gpu_api = resolve_gpu_encoder("gpu", common["video_codec"], self.env)
        if not gpu_enc:
            self._log("Hybrid: no functional NVENC encoder for this codec family.")
            return False

        files = scan_input_files(
            common["in_dir"], common["extensions"],
            exclude_dir=common["out_dir"],
        )
        if len(files) < 2:
            self._log("Hybrid: fewer than 2 encodable files — one lane is faster than scheduling.")
            return False

        sizes: dict = {}
        for f in files:
            try:
                sizes[f] = f.stat().st_size
            except OSError:
                pass
        plan = plan_hybrid(
            files, gpu_enc, True, self.env.cpu.logical_threads, sizes=sizes,
        )
        if plan is None or not plan.gpu_files or not plan.cpu_files:
            self._log("Hybrid: size split degenerated to one lane — single lane is faster.")
            return False

        self._log(
            f"HYBRID: GPU lane = {len(plan.gpu_files)} file(s) via {gpu_enc} | "
            f"CPU lane = {len(plan.cpu_files)} file(s) "
            f"(budget {plan.cpu_budget_threads} threads"
            f"{', av1an chunk-parallel' if use_av1an else ''})"
        )
        self._log(
            "  Note: lanes use different encoders — GPU-lane files get NVENC "
            "quality, CPU-lane files get software-encoder quality."
        )

        # CPU lane budget: hold back threads for the GPU lane's
        # decode/scale/mux processes, then let the lane self-budget its
        # av1an workers / ffmpeg threads from the reduced topology.
        # copy.copy shares av1an_flags with the GPU lane — and workers
        # DO write runtime decisions into it (the select-fallback retry
        # sets chunk_method_override), so give the CPU lane its own dict.
        cpu_env = copy.copy(self.env)
        cpu_env.av1an_flags = dict(self.env.av1an_flags or {})
        cpu_env.cpu = dataclasses.replace(
            self.env.cpu, logical_threads=plan.cpu_budget_threads
        )

        gpu_worker = EncoderWorker(
            **common,
            env=self.env,
            use_ffmpeg_fallback=True,   # GPU runs via single-pass ffmpeg
            engine="gpu",
            file_subset=plan.gpu_files,
            lane="gpu",
        )
        cpu_worker = EncoderWorker(
            **common,
            env=cpu_env,
            use_ffmpeg_fallback=use_ffmpeg_fallback,
            engine="cpu",
            file_subset=plan.cpu_files,
            lane="cpu",
            ffmpeg_threads=plan.cpu_budget_threads,
        )
        self.worker = cpu_worker  # primary handle (back-compat)
        self._set_workers([gpu_worker, cpu_worker])
        return True

    def _handle_vs_incompat(self) -> bool:
        """Handle detected VSScript ABI incompatibility.

        Shows a dialog with options:
          1. Rebuild VapourSynth + av1an from git (resolves root cause)
          2. Use ffmpeg fallback (works now, no chunk-parallel)
          3. Cancel

        Returns True if we should use ffmpeg fallback (option 2),
                False if user cancelled or chose to rebuild (rebuild
                starts async and does NOT return here — the user
                will click ENCODE again after it completes).
        """
        self._log("  FAIL: av1an cannot initialize VSScript API.")
        self._log("  The av1an binary was compiled against a different VapourSynth version.")

        # Check ffmpeg fallback availability
        codec_idx = self.codec_combo.currentIndex()
        video_codec = VIDEO_CODECS[codec_idx]
        ffmpeg_enc = video_codec.ffmpeg_encoder
        ffmpeg_lib_key = ffmpeg_lib_key_for(ffmpeg_enc)  # v3: OTC-007
        fallback_possible = self.env.ffmpeg_libs.get(ffmpeg_lib_key, False)

        if fallback_possible:
            btn_rebuild = QPushButton("  Rebuild from Git  ")
            btn_rebuild.setObjectName("btnRebuild")
            btn_fallback = QPushButton("  Use ffmpeg Fallback  ")
            btn_fallback.setObjectName("btnRun")
            btn_cancel = QPushButton("  Cancel  ")
            btn_cancel.setObjectName("btnStop")

            dlg = QMessageBox(self)
            dlg.setWindowTitle("av1an + VapourSynth Version Mismatch")
            dlg.setText(
                "av1an cannot initialize VapourSynth — the installed versions\n"
                "have an ABI incompatibility (common with distro packages).\n\n"
                f"Choose how to proceed:"
            )
            dlg.setInformativeText(
                "• Rebuild from Git — compiles both from source (~10-30 min).\n"
                "  Fixes the root cause. Requires sudo for install.\n"
                f"• ffmpeg Fallback — encode with ffmpeg ({ffmpeg_enc}) now.\n"
                "  No chunk-parallel mode but output quality is identical."
            )
            dlg.addButton(btn_rebuild, QMessageBox.ButtonRole.AcceptRole)
            dlg.addButton(btn_fallback, QMessageBox.ButtonRole.YesRole)
            dlg.addButton(btn_cancel, QMessageBox.ButtonRole.RejectRole)

            dlg.exec()
            clicked = dlg.clickedButton()

            if clicked == btn_rebuild:
                self._log("")
                self._log("User chose: Rebuild VapourSynth + av1an from git.")
                self._start_git_rebuild()
                return False  # don't start encoding — user will retry after build
            elif clicked == btn_fallback:
                self._log("")
                self._log(f"FALLBACK: Switching to pure ffmpeg ({ffmpeg_enc}) encoding.")
                self._log(
                    "  Note: ffmpeg single-pass mode (no chunk-parallel). "
                    "Slower for large files but produces identical output."
                )
                self._log("  Use the REBUILD FROM GIT button to fix av1an for chunk-parallel mode.")
                self._log("")
                return True
            else:
                # Cancel
                self._log("Cancelled by user.")
                return False
        else:
            # No ffmpeg fallback available — offer rebuild or hard cancel
            btn_rebuild = QPushButton("  Rebuild from Git  ")
            btn_rebuild.setObjectName("btnRebuild")
            btn_cancel = QPushButton("  Cancel  ")
            btn_cancel.setObjectName("btnStop")

            dlg = QMessageBox(self)
            dlg.setWindowTitle("av1an + VapourSynth Version Mismatch")
            dlg.setText(
                "av1an cannot initialize VapourSynth — ABI incompatibility.\n\n"
                f"ffmpeg also lacks '{ffmpeg_enc}' — no fallback possible.\n"
                "You must rebuild to proceed."
            )
            dlg.setIcon(QMessageBox.Icon.Critical)
            dlg.addButton(btn_rebuild, QMessageBox.ButtonRole.AcceptRole)
            dlg.addButton(btn_cancel, QMessageBox.ButtonRole.RejectRole)

            dlg.exec()
            clicked = dlg.clickedButton()

            if clicked == btn_rebuild:
                self._log("")
                self._log("User chose: Rebuild VapourSynth + av1an from git (no fallback available).")
                self._start_git_rebuild()
            else:
                self._log("Cancelled by user.")
            return False

    def _start_git_rebuild(self, build_vs: bool = True, build_av1an: bool = True,
                           build_ffmpeg_iamf: bool = False):
        """Start the SourceBuildWorker thread."""
        components = []
        if build_vs: components.append("VapourSynth")
        if build_av1an: components.append("av1an")
        if build_ffmpeg_iamf: components.append("ffmpeg+libiamf")
        self._log(f"Starting source build ({' + '.join(components) if components else 'none'})...")
        self._log("Builds to ~/.local/ and ~/.cargo/bin/ — sudo only if build deps are missing.")
        if build_ffmpeg_iamf:
            self._log("  NOTE: ffmpeg build takes 10-20 min. App must be restarted after.")
        self.btn_run.setEnabled(False)
        self.btn_rebuild.setEnabled(False)
        self.btn_release.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.status_label.setText("Building from git... (see log)")

        self._build_worker = SourceBuildWorker(
            build_vs=build_vs, build_av1an=build_av1an,
            build_ffmpeg_iamf=build_ffmpeg_iamf,
            # env is None until the startup probe lands (~500 ms); the
            # rebuild button is live from construction, so a click in
            # that window must not raise into the slot.
            gpu_profile_key=(
                self.env.av1an_flags.get("gpu_profile", "auto")
                if self.env is not None else "auto"
            ),
        )
        self._build_worker.log_msg.connect(self._log)
        self._build_worker.build_done.connect(self._on_build_done)
        self._build_worker.start()

    @Slot(bool, str)
    def _on_build_done(self, success: bool, message: str):
        """Called when SourceBuildWorker finishes."""
        self._log("")
        if success:
            self._log(f"BUILD SUCCESS: {message}")
            self._log("Re-probing environment to pick up new binaries...")
            QApplication.processEvents()

            # Ensure LD_LIBRARY_PATH is set in the main process too.
            #
            # INTENTIONAL os.environ mutation (the ONE kept after the
            # v3-08 refactor). SourceBuildWorker does not mutate
            # os.environ — it accumulates env changes in its private
            # self._build_env dict and passes that to subprocess.run.
            # But that dict dies with the worker thread. The UI thread
            # must update its OWN os.environ so the next
            # probe_environment() call — which spawns ffmpeg/av1an
            # subprocesses that inherit os.environ — can dlopen the
            # freshly-built VapourSynth / libiamf shared libraries.
            # The writes mirror SourceBuildWorker.run's "runtime env"
            # block exactly: ~/.local/lib AND the VS user-site dir on
            # LD_LIBRARY_PATH, the user site on PYTHONPATH — copying
            # only the ~/.local half (the v4.14.0 behavior) left the
            # smoke test below unable to dlopen libvapoursynth-script,
            # sending successful builds down the "restart the app"
            # branch.
            def _env_prepend(var: str, value: str) -> None:
                parts = [p for p in os.environ.get(var, "").split(":") if p]
                if value in parts:
                    return
                os.environ[var] = ":".join([value] + parts)

            _env_prepend("LD_LIBRARY_PATH", str(Path.home() / ".local" / "lib"))
            try:
                user_site = site.getusersitepackages()
            except Exception:
                user_site = None
            if user_site:
                vs_dir = Path(user_site) / "vapoursynth"
                if (vs_dir / "libvsscript.so").exists():
                    _env_prepend("LD_LIBRARY_PATH", str(vs_dir))
                    _env_prepend("PYTHONPATH", str(user_site))

            # Re-probe environment with fresh data, then re-apply the
            # session's CLI/UI overrides — a bare probe would silently
            # revert --use-av1an / --verbose / --engine / --timeout to
            # defaults for the rest of the session.
            self.env = probe_environment()
            self._flush_cli_flags()

            # Run smoke test again to verify the fix
            if self.env.av1an_path and self.env.ffmpeg_path:
                svt_name = self.env.av1an_flags.get("svt_name", "svt_av1")
                ok, detail = _av1an_vsscript_smoke_test(
                    self.env.av1an_path,
                    self.env.ffmpeg_path,
                    self.env.av1an_flags,
                    svt_name=svt_name,
                )
                if ok:
                    self._log("VERIFIED: av1an + VapourSynth now working correctly!")
                    self._log("Click START PROCESSING to encode.")
                elif "INVALID_ENCODER" in detail:
                    # Re-probe encoder name with the fresh binary
                    self._log("  Re-detecting encoder name from fresh build...")
                    new_name = _detect_av1an_svt_encoder(self.env.av1an_path)
                    if new_name and new_name != svt_name:
                        self.env.av1an_flags["svt_name"] = new_name
                        self._log(f"  Corrected encoder name: '{svt_name}' -> '{new_name}'")
                        ok2, detail2 = _av1an_vsscript_smoke_test(
                            self.env.av1an_path, self.env.ffmpeg_path,
                            self.env.av1an_flags, svt_name=new_name,
                        )
                        if ok2:
                            self._log("VERIFIED: av1an + VapourSynth now working correctly!")
                            self._log("Click START PROCESSING to encode.")
                        else:
                            self._log(f"WARNING: Smoke test still fails: {detail2}")
                    else:
                        self._log(f"WARNING: Could not auto-fix encoder name. Smoke test: {detail}")
                else:
                    self._log(f"WARNING: Build completed but smoke test still fails: {detail}")
                    self._log("You may need to log out/in or restart the app for library changes to take effect.")

            # Update status bar (single source: _status_summary)
            self.status_label.setText(self._status_summary(self.env))
        else:
            self._log(f"BUILD FAILED: {message}")
            self._log("Try running the build manually in a terminal, or use ffmpeg fallback.")
            self.status_label.setText("Build failed — check log")

        # Gate START on the fresh probe, not unconditionally: a box whose
        # probe found no ffmpeg must keep START disabled (same rule as
        # _probe_and_init) instead of gaining a button that starts a
        # queue with no encoder behind it.
        self.btn_run.setEnabled(bool(self.env and self.env.ffmpeg_path))
        self.btn_rebuild.setEnabled(True)
        self.btn_release.setEnabled(True)

    @Slot()
    def _manual_rebuild(self):
        """Handle the REBUILD FROM GIT button click (manual trigger)."""
        btn_vs_av1an = QPushButton("  VapourSynth + av1an  ")
        btn_vs_av1an.setObjectName("btnRebuild")
        btn_vs_only = QPushButton("  VapourSynth only  ")
        btn_vs_only.setObjectName("btnRebuild")
        btn_av1an_only = QPushButton("  av1an only  ")
        btn_av1an_only.setObjectName("btnRebuild")
        btn_ffmpeg_iamf = QPushButton("  ffmpeg + IAMF  ")
        btn_ffmpeg_iamf.setObjectName("btnRebuild")
        btn_cancel = QPushButton("  Cancel  ")
        btn_cancel.setObjectName("btnStop")

        dlg = QMessageBox(self)
        dlg.setWindowTitle("Rebuild from Git")
        dlg.setText(
            "Select which components to rebuild from git source.\n\n"
            "• VapourSynth — installs to ~/.local (needs sudo for build deps)\n"
            "• av1an — builds via cargo, copies to ~/.cargo/bin (needs sudo for build deps)\n"
            "• ffmpeg + IAMF — builds libiamf + ffmpeg with --enable-libiamf,\n"
            "  installs to ~/.local/bin/ffmpeg (shadows system ffmpeg).\n"
            "  Required to use the IAMF audio codec. ~10-20 min build time.\n\n"
            "Build times: VapourSynth ~2-5 min, av1an ~10-30 min, ffmpeg ~10-20 min"
        )
        dlg.addButton(btn_vs_av1an, QMessageBox.ButtonRole.AcceptRole)
        dlg.addButton(btn_vs_only, QMessageBox.ButtonRole.YesRole)
        dlg.addButton(btn_av1an_only, QMessageBox.ButtonRole.NoRole)
        dlg.addButton(btn_ffmpeg_iamf, QMessageBox.ButtonRole.ActionRole)
        dlg.addButton(btn_cancel, QMessageBox.ButtonRole.RejectRole)

        dlg.exec()
        clicked = dlg.clickedButton()

        if clicked == btn_vs_av1an:
            self._start_git_rebuild(build_vs=True, build_av1an=True)
        elif clicked == btn_vs_only:
            self._start_git_rebuild(build_vs=True, build_av1an=False)
        elif clicked == btn_av1an_only:
            self._start_git_rebuild(build_vs=False, build_av1an=True)
        elif clicked == btn_ffmpeg_iamf:
            self._start_git_rebuild(build_vs=False, build_av1an=False,
                                    build_ffmpeg_iamf=True)

    @Slot(str, int, int)
    def _on_progress(self, filename: str, current: int, total: int):
        self.status_label.setText(f"Processing {current}/{total}: {filename}")

    @Slot(int, int)
    def _on_finished(self, ok: int, fail: int, worker=None):
        # v4.7.0: hybrid lanes finish independently — aggregate the
        # per-lane summaries and only finalize when the LAST lane exits.
        # The safety-net QThread.finished connection (see _set_workers)
        # can deliver a second callback for the same worker; the
        # finalized-worker set makes that a no-op instead of a
        # double-counted lane.
        if worker is not None:
            if id(worker) in self._finalized_workers:
                return
            self._finalized_workers.add(id(worker))
        if len(self.workers) > 1:
            self._hybrid_totals[0] += ok
            self._hybrid_totals[1] += fail
            self._hybrid_pending -= 1
            if self._hybrid_pending > 0:
                self._log(
                    f"Lane done — {ok} ok, {fail} failed. "
                    f"Waiting for the other lane..."
                )
                return
            ok, fail = self._hybrid_totals
            self._hybrid_totals = [0, 0]

        # Re-enable the whole transport row. When a queue starts, START,
        # REBUILD and RELEASE are all disabled together — leaving
        # REBUILD/RELEASE off here (the v4.14.0 behavior) locked both
        # for the rest of the session after the first finished batch.
        self.btn_run.setEnabled(True)
        self.btn_run.setText("START PROCESSING")
        self.btn_stop.setEnabled(False)
        self.btn_rebuild.setEnabled(True)
        self.btn_release.setEnabled(True)
        self.status_label.setText(f"Done — {ok} succeeded, {fail} failed")

        if fail > 0:
            self._log(f"WARNING: {fail} file(s) failed. Check log above for details.")
        if ok > 0:
            self._log(f"All {ok} file(s) archived successfully.")

    @Slot()
    def _on_release_partials(self):
        """v4.14.0: abandon interrupted-encode checkpoints on demand.

        Checkpoints self-release when an output verifies and expire after
        14 days; this button is for the deliberate "I'm not finishing
        these — give me the disk back now" case. Confirms with the size
        involved, and refuses while a queue is running (dropping an
        active encode's cache would strand its partial work silently).
        """
        if any(w.isRunning() for w in self.workers):
            self._log(
                "RELEASE: refused — a queue is running. STOP the queue "
                "first; deleting the active encode's checkpoints mid-file "
                "would strand its partial work."
            )
            return
        count, total = _resume_cache_stats()
        if count == 0:
            self._log(
                "RELEASE: no partial transcodes to abandon "
                "(resume cache is empty)."
            )
            return
        size_mb = total / 1_048_576
        reply = QMessageBox.question(
            self, "Release Partial Transcodes",
            f"Abandon {count} interrupted encode checkpoint set(s) "
            f"holding {size_mb:.1f} MB?\n\n"
            f"Those encodes will restart from zero if you ever run them "
            f"again. Finished outputs are not touched.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            self._log("RELEASE: cancelled — checkpoints kept.")
            return
        removed, freed = _resume_release_all()
        self._log(
            f"RELEASE: abandoned {removed} checkpoint set(s), "
            f"freed {freed / 1_048_576:.1f} MB. Interrupted files will "
            f"restart from zero on their next encode."
        )

    @Slot()
    def _stop_process(self):
        if any(w.isRunning() for w in self.workers):
            self._log("STOP: Exiting queue after current file finishes...")
            for w in self.workers:
                w.stop()
            self.btn_stop.setEnabled(False)

    def closeEvent(self, event):
        """Tear down worker threads before the window dies.

        Without this, closing the window mid-encode lets app.exec()
        return while EncoderWorker / SourceBuildWorker QThreads are
        still running — Qt then aborts the process ("QThread: Destroyed
        while thread is still running"), the workers' cleanup (deferred
        source deletion, temp sweep) never runs, and live ffmpeg/av1an
        children are orphaned. Ask the threads to stop, give them a
        bounded grace period, then close the session log and accept.
        """
        for w in getattr(self, "workers", []):
            try:
                if w.isRunning():
                    w.stop()
            except RuntimeError:
                pass
        deadline = time.monotonic() + 10
        for w in getattr(self, "workers", []):
            try:
                w.wait(max(0, int((deadline - time.monotonic()) * 1000)))
            except RuntimeError:
                pass
        build_worker = getattr(self, "_build_worker", None)
        if build_worker is not None:
            try:
                if build_worker.isRunning():
                    build_worker.stop()
                build_worker.wait(10000)
            except RuntimeError:
                pass
        log = getattr(self, "_session_log", None)
        if log is not None:
            log.close()
        super().closeEvent(event)




# ──────────────────────────────────────────────
#  GUI ENTRY POINT
# ──────────────────────────────────────────────

def launch_gui(argv: list[str] | None = None, force: bool = False,
               chunk_method: str | None = None,
               max_workers: int | None = None,
               threads_per_worker: int | None = None,
               use_av1an: bool = False,
               verbose: bool = False,
               skip_existing: bool = True,
               timeout: int = 86400,
               inline_scale: bool = False,
               engine: str = "auto",
               gpu_profile: str = "auto",
               resume: bool = True,
               resume_segment: int = 600) -> int:
    """Create the QApplication, show the OpenCodecMaster window, run the Qt event loop.

    This is the GUI entry point invoked by ``cli.main()`` when no
    ``--version`` / ``--dry-run`` / ``--verify-only`` flag is given,
    and by ``python -m opentranscode``. Returns the Qt event-loop
    exit code (0 on clean shutdown).

    v5-01: *force* pre-checks the "Force (skip validation)" checkbox
    in the UI. This is a convenience for users who want to skip ffprobe
    validation on launch (e.g. for the rare edge case where ffprobe
    fails but the file is actually valid). The checkbox can still be
    toggled manually in the UI.

    v4.0.0: *chunk_method* overrides av1an's chunk-method selection.
    When not None, the value is written to ``env.av1an_flags[
    "chunk_method_override"]`` after the environment probe runs.
    "auto" clears any override the probe set; other values ("select",
    "hybrid", "ffms2", etc.) force that method. Useful for forcing
    "select" to avoid the Hybrid chunk method's failure on phone-
    recorded MP4s with sparse keyframes (the "works up until near the
    end, never saves chunks into a full file" bug).

    v4.1.0: *max_workers* / *threads_per_worker* override the
    intelligent worker-count computation in EncoderWorker. When None,
    EncoderWorker derives them from CPU topology so
    ``worker_count * threads_per_worker <= logical_threads - 1``
    (preventing the thread-oversubscription hard-lock on high-core-
    count machines). When set, the values are stored on
    ``env.av1an_flags`` and picked up by EncoderWorker.__init__'s
    fallback path — no UI code changes needed beyond this
    launch_gui signature.

    v4.2.0: *use_av1an* opts INTO the av1an chunk-parallel path. The
    default is False (ffmpeg-only), which is more reliable across
    distros. av1an was too fragile: y4m pipe breaks on phone-recorded
    MP4s, SvtAv1EncApp CLI rejects --threads, VapourSynth plugin
    issues, output buffering making it look hung. ffmpeg's libsvtav1
    is invoked as a library, doesn't need VapourSynth, and produces
    immediate progress output. Pass use_av1an=True only if you have
    a known-good av1an+VapourSynth setup and want chunk-parallel.

    Equivalent to the v3 ``if __name__ == "__main__":`` block.
    """
    app = QApplication(sys.argv if argv is None else argv)
    window = OpenCodecMaster()
    if force and hasattr(window, "force_check"):
        window.force_check.setChecked(True)
    # v4.0.0: --chunk-method override. The override is recorded into
    # the window's pending store — the env probe runs ~500ms after the
    # event loop starts, so there is no live EnvProbe to write to here;
    # _probe_and_init applies the overrides the moment the probe lands.
    if chunk_method is not None:
        if chunk_method == "auto":
            window._clear_cli_flag("chunk_method_override")
            window._log(f"CLI override: chunk method = auto (cleared probe setting)")
        else:
            window._set_cli_flag("chunk_method_override", chunk_method)
            window._log(f"CLI override: chunk method = {chunk_method}")
    # v4.1.0: --max-workers / --threads-per-worker land in the same
    # pending store (EncoderWorker.__init__ picks them up via its
    # fallback path). The default (None on both) lets EncoderWorker
    # auto-compute from CPU topology.
    if max_workers is not None:
        window._set_cli_flag("max_workers", int(max_workers))
        window._log(f"CLI override: max_workers = {max_workers}")
    if threads_per_worker is not None:
        window._set_cli_flag("threads_per_worker", int(threads_per_worker))
        window._log(f"CLI override: threads_per_worker = {threads_per_worker}")
    # v4.2.0: --use-av1an. The default is False (ffmpeg-only). When
    # True, the av1an pre-flight + smoke test runs as before. When
    # False (default), the smoke test is skipped and use_ffmpeg_fallback
    # is set to True directly, short-circuiting the entire av1an code
    # path.
    window._set_cli_flag("use_av1an", bool(use_av1an))
    if not use_av1an:
        window._log("Encode mode: ffmpeg-only (default). Use --use-av1an for chunk-parallel.")
    else:
        window._log("Encode mode: av1an chunk-parallel (opt-in via --use-av1an).")
    # v4.2.1: --verbose. Default False = quiet log (per-file
    # success/fail + final summary). True = full tech detail (CMD:,
    # live tail, DIAGNOSIS blocks, etc.).
    window._set_cli_flag("verbose", bool(verbose))
    if verbose:
        window._log("Verbose log: enabled (CMD:, live tail, DIAGNOSIS, etc.).")
    # v4.3.0: --skip-existing. Default True = skip files whose output
    # already exists with a matching codec. --force-reencode sets this
    # to False.
    window._set_cli_flag("skip_existing", bool(skip_existing))
    if skip_existing:
        window._log("Skip-existing: enabled (use --force-reencode to disable).")
    else:
        window._log("Skip-existing: disabled (re-encoding all files).")
    # v4.4.0: --timeout. Default 86400s = 24h.
    window._set_cli_flag("encode_timeout", int(timeout))
    if timeout != 86400:
        window._log(f"Per-file timeout: {timeout}s")
    # v4.4.4: --inline-scale. Default False (use CRF-16 pre-scale
    # intermediate, robust). When True, the scale/pad filter chain is
    # passed directly to av1an via --ffmpeg-filter-args, skipping the
    # intermediate file entirely. Pre-checks the UI checkbox so the
    # user sees the state. The user can still toggle the checkbox
    # manually — the UI value is re-read at encode time in
    # _start_process.
    window._set_cli_flag("inline_scale", bool(inline_scale))
    if inline_scale and hasattr(window, "inline_scale_check"):
        window.inline_scale_check.setChecked(True)
        window._log("Inline scale: enabled via --inline-scale (no intermediate for scaling).")
    # v4.13.0: --no-resume / --resume-segment. Same round-trip contract:
    # the flag pre-unchecks the UI box, and the box is re-read at encode
    # time so a manual toggle still wins.
    window._set_cli_flag("resumable", bool(resume))
    window._set_cli_flag("resume_segment_seconds", int(resume_segment))
    if not resume and hasattr(window, "resume_check"):
        window.resume_check.setChecked(False)
        window._log("Resumable: disabled via --no-resume — interrupted encodes restart from zero.")
    if resume_segment != 600:
        window._log(f"Resume checkpoint segment: {resume_segment}s (via --resume-segment).")
    # v4.6.0: --engine (auto|gpu|cpu). "auto" (default) uses the NVENC
    # GPU encoder when the selected codec family has one and the live
    # encode test passed. Pre-selects the ENGINE combo so the user sees
    # the state; the combo is re-read at encode time, so the user can
    # still change it per run.
    if gpu_profile != "auto":
        window._set_cli_flag("gpu_profile", gpu_profile)
        if hasattr(window, "gpu_combo"):
            _gpu_keys = ["auto"] + [gp.key for gp in GPU_PROFILES]
            if gpu_profile in _gpu_keys:
                window.gpu_combo.setCurrentIndex(_gpu_keys.index(gpu_profile))
        window._log(f"GPU profile: {gpu_profile} (via --gpu-profile).")
    if engine in ("gpu", "cpu", "hybrid"):
        window._set_cli_flag("engine", engine)
        if hasattr(window, "engine_combo"):
            window.engine_combo.setCurrentIndex(
                {"gpu": 1, "cpu": 2, "hybrid": 3}[engine]
            )
        window._log(f"Engine: {engine.upper()} (via --engine).")
    else:
        window._set_cli_flag("engine", "auto")
        # The probe has not run yet at this point (it is a 500ms QTimer
        # inside app.exec()) — the GPU verdict lands in the log when
        # _probe_and_init completes.
        window._log("Engine: auto — GPU verdict follows the environment probe.")
    window.show()
    return sys.exit(app.exec())

# ════════════════════════════════════════════════════════════════════════════
# ═══ cli ═══
# ════════════════════════════════════════════════════════════════════════════
"""Command-line interface for opentranscode.

Provides these flags:
  - ``--version``      — print the package version and exit (0).
  - ``--dry-run``      — probe the environment, run the av1an VSScript
    smoke test if av1an is available, print a report, and exit. Does
    NOT launch the GUI and does NOT encode anything.
  - ``--verify-only PATH`` — re-verify an existing output file's size,
    resolution, and duration via ffprobe, without re-encoding.
  - ``--release``      — abandon every interrupted-encode checkpoint
    and exit (the CLI form of the RELEASE PARTIALS button).

With no flag, ``main()`` defers to ``launch_gui()``. Running the script
(``python open-transcode.py [flags]``) goes through ``main()``.
"""




def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="opentranscode",
        description="Open-source batch video transcoder (av1an + ffmpeg)",
    )
    parser.add_argument(
        "--version", action="store_true",
        help="Print version and exit",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Probe environment, run smoke test, print report — but do "
             "NOT launch GUI or encode anything",
    )
    parser.add_argument(
        "--verify-only", metavar="PATH",
        help="Re-verify an existing output file (size, resolution, "
             "duration checks) without re-encoding",
    )
    # v4.14.0: --release abandons every resumable-encode checkpoint and
    # exits — the CLI equivalent of the RELEASE PARTIALS button, for
    # reclaiming the disk without launching the GUI.
    parser.add_argument(
        "--release", action="store_true",
        help="Delete every interrupted-encode checkpoint "
             "(~/.cache/OpenTranscode/resume/) and exit. Abandoned files "
             "restart from zero on their next encode; finished outputs "
             "are not touched.",
    )
    # v5-01: --force pre-checks the "Force (skip validation)" checkbox in
    # the GUI. This is a convenience flag — the checkbox can also be toggled
    # manually in the UI.
    parser.add_argument(
        "--force", action="store_true",
        help="Pre-check the 'Force (skip validation)' checkbox in the GUI. "
             "Skips ffprobe pre-validation and attempts encode even for "
             "files ffprobe cannot read. WARNING: invalid files will waste "
             "the full per-file timeout before failing.",
    )
    # v4.0.0: --chunk-method overrides av1an's chunk-method selection. Useful
    # for debugging the "works up until near the end, never saves chunks
    # into a full file" bug (Hybrid chunk method on phone-recorded MP4s).
    # When set, the value is written to env.av1an_flags["chunk_method_override"]
    # before the GUI launches, so every EncoderWorker picks it up.
    parser.add_argument(
        "--chunk-method", metavar="METHOD",
        choices=["auto", "select", "hybrid", "segment", "ffms2",
                 "lsmash", "bestsource", "dgdecnv"],
        help="Force av1an to use a specific chunk method. 'select' is the "
             "most reliable (uses VapourSynth's select() filter) but slowest. "
             "'hybrid' (av1an's default when no VS plugins) fails on phone-"
             "recorded MP4s with sparse keyframes. 'ffms2'/'lsmash'/"
             "'bestsource' require the corresponding VapourSynth plugin. "
             "'auto' lets av1an decide (default).",
    )
    # v4.1.0: intelligent chunking overrides. When neither flag is given,
    # EncoderWorker computes (worker_count, threads_per_worker) from CPU
    # topology so worker_count * threads_per_worker <= logical_threads - 1.
    # This prevents the thread-oversubscription hard-lock that v4.0.0 hit
    # on high-core-count machines (13 workers × 28 threads = 364 threads
    # on 28 logical CPUs → kernel scheduler drowns).
    parser.add_argument(
        "--max-workers", type=int, metavar="N",
        help="Cap chunk-parallel worker count (av1an's --workers). When "
             "omitted, computed from CPU topology (budget // 4 threads per "
             "worker, capped at physical_cores - 1). Set lower than the "
             "auto-computed value if the box hard-locks even with the "
             "thread cap, or higher if you have fast storage and want "
             "more parallelism. Combine with --threads-per-worker to "
             "fully override the auto math.",
    )
    parser.add_argument(
        "--threads-per-worker", type=int, metavar="N",
        help="Per-encoder thread cap (passed to SvtAv1EncApp / vpxenc / "
             "x265 via --video-params --threads N). When omitted, computed "
             "as max(1, budget // worker_count). Default behavior caps "
             "total active threads at logical_threads - 1 (one for OS/UI). "
             "Set higher if you have few large files and want each chunk "
             "to use more cores; set to 1 for maximum chunk parallelism "
             "on memory-bandwidth-bound workloads.",
    )
    # v4.2.0: --use-av1an opts INTO the av1an chunk-parallel path. The
    # default is now ffmpeg-only — av1an was too fragile across distros
    # (y4m pipe breaks, SvtAv1EncApp CLI quirks like rejecting --threads,
    # VapourSynth plugin issues, output buffering making it look hung).
    # ffmpeg's libsvtav1 is invoked as a library, accepts -threads
    # correctly, doesn't need VapourSynth, and produces immediate progress
    # output. av1an is still available for users who specifically want
    # scene-detection-based chunk-parallel encoding.
    parser.add_argument(
        "--use-av1an", action="store_true",
        help="Use av1an chunk-parallel encoding (opt-in). Default is "
             "ffmpeg-only, which is more reliable across distros. av1an "
             "requires VapourSynth + source plugins (lsmash/ffms2/"
             "bestsource) for fast chunk-parallel; without them it "
             "falls back to the slow 'select' chunk method. Only use "
             "--use-av1an if you have a working av1an+VapourSynth setup "
             "and want scene-detection-based chunk-parallel encoding.",
    )
    # v4.2.1: --verbose re-enables the tech-detail log output that v4.2.1
    # suppressed by default. Default is quiet — just per-file success/fail
    # + final summary. --verbose brings back the CMD: lines, live tail of
    # av1an/ffmpeg stderr, DIAGNOSIS blocks, resolution map, pre-flight
    # validation table, and the 30s heartbeat.
    parser.add_argument(
        "--verbose", action="store_true",
        help="Verbose log output. Default is quiet — only per-file "
             "success/fail + final summary. --verbose brings back the "
             "CMD: lines, live tail of av1an/ffmpeg stderr (frame= 67 "
             "fps= 12 ...), DIAGNOSIS blocks, resolution map, pre-flight "
             "validation table, and the 30s heartbeat.",
    )
    # v4.3.0: --skip-existing is the default. When the output file
    # already exists AND its video+audio codec matches the selected
    # encoder (verified via ffprobe), the file is skipped instead of
    # re-encoded. --force-reencode disables this for users who want
    # to re-encode at a different CRF/preset with the same codec.
    parser.add_argument(
        "--skip-existing", dest="skip_existing", action="store_true",
        default=True,
        help="Skip files whose output already exists with a matching "
             "video+audio codec (default). Probes the output with "
             "ffprobe and compares codec_name against the selected "
             "encoder. Skipped files are reported in the final summary "
             "as 'Skipped: N' and do NOT count as success or failure.",
    )
    parser.add_argument(
        "--force-reencode", dest="skip_existing", action="store_false",
        help="Re-encode every file, even if the output already exists "
             "with a matching codec. Use this when you want to change "
             "CRF/preset at the same codec — the skip-existing check "
             "doesn't verify encoder settings, only the codec itself.",
    )
    # v4.4.0: --timeout sets the per-file encode timeout (seconds).
    # Default 86400s = 24h, up from v4.0.0's 7200s = 2h. A 30GB 1080p
    # BluRay rip at SVT-AV1 preset 6 takes 4-10 hours; the old 2h
    # timeout killed massive-file encodes partway through. The STOP
    # button handles user-initiated aborts; this is just a safety net
    # for truly wedged processes.
    parser.add_argument(
        "--timeout", type=int, metavar="SECONDS", default=86400,
        help="Per-file encode timeout in seconds (default 86400 = 24h). "
             "A 30GB BluRay rip at SVT-AV1 preset 6 can take 4-10 hours; "
             "the old default (7200s = 2h) killed massive-file encodes. "
             "The STOP button handles user-initiated aborts; this timeout "
             "is just a safety net for truly wedged processes. Set to 0 "
             "for no timeout (not recommended — a wedged encode would "
             "hang the queue forever).",
    )
    # v4.4.4: --inline-scale skips the CRF-16 pre-scale intermediate when
    # a target resolution is selected. Instead, the scale/pad filter chain
    # is passed directly to av1an via --ffmpeg-filter-args. This eliminates
    # the 0.5-0.8× source size temp file (a 20GB source produced a 60GB
    # lossless intermediate under the old CRF-0 code, crashing the encode
    # with disk-exhaustion errors that presented as "ffmpeg error (rc=234)").
    # Default OFF — the intermediate path is more robust against av1an/
    # VapourSynth filter-arg quirks on older builds. Enable when scaling
    # large files (≥10GB) to avoid wasting disk and an extra encode pass.
    parser.add_argument(
        "--inline-scale", action="store_true",
        help="Skip the CRF-16 pre-scale intermediate. When a target "
             "resolution is selected, the scale/pad filter chain is "
             "passed directly to av1an via --ffmpeg-filter-args instead "
             "of pre-scaling to a temp file. Eliminates the 0.5-0.8x "
             "source size intermediate (was the cause of mysterious "
             "'ffmpeg error (rc=234)' failures on 10GB+ sources). "
             "Default OFF — the intermediate path is more robust on "
             "older av1an/VapourSynth builds. Enable for large files "
             "with scaling to save disk + an extra encode pass.",
    )
    # v4.13.0: resumable encoding. Long CPU encodes checkpoint every
    # segment; an interrupted run (STOP, timeout, crash, power loss)
    # finishes from where it stopped instead of restarting from zero.
    # Checkpoints live in ~/.cache/OpenTranscode/resume/ and are deleted
    # once the output verifies (or after 14 days unused). --no-resume
    # restores the old restart-from-zero behavior.
    parser.add_argument(
        "--no-resume", dest="resume", action="store_false", default=True,
        help="Disable resumable checkpoint encoding (default: ON). With "
             "checkpoints, an interrupted encode finishes from where it "
             "stopped on the next run; without them it restarts from "
             "zero.",
    )
    parser.add_argument(
        "--resume-segment", type=int, metavar="SECONDS", default=600,
        help="Checkpoint segment length for resumable encoding "
             "(default 600 = 10 minutes). Smaller segments resume "
             "finer-grained but add concat overhead; the minimum is 30s.",
    )
    # v4.6.0: --engine selects the video encode engine. "auto" (default)
    # uses the NVENC hardware encoder for the selected codec family when
    # the environment probe's live encode test proved it works; "gpu"
    # forces NVENC (falls back to CPU with a log line); "cpu" forces the
    # software encoders. The GPU path runs via single-pass ffmpeg —
    # av1an cannot drive NVENC.
    parser.add_argument(
        "--engine", choices=["auto", "gpu", "cpu", "hybrid"], default="auto",
        help="Video encode engine (default: auto). 'auto' uses the NVENC "
             "GPU encoder (hevc_nvenc / av1_nvenc) when the selected "
             "codec family has one and a live encode test proved it "
             "works; falls back to CPU otherwise. 'gpu' forces NVENC. "
             "'cpu' forces the software encoders (SVT-AV1 / VP9 / "
             "x265). 'hybrid' splits the queue between a GPU lane and a "
             "CPU lane running CONCURRENTLY (balanced by file size, CPU "
             "lane budget reduced by the GPU lane's reserve) — with "
             "--use-av1an the CPU lane uses chunk-parallel, so NVENC + "
             "chunk workers + software all run at once. Needs 2+ "
             "encodable files and a functional GPU encoder; falls back "
             "to CPU otherwise. GPU encodes run via single-pass ffmpeg "
             "— av1an never drives NVENC.",
    )
    # v4.8.0: force a GPU capability profile (see the gpu_profiles
    # section for
    # the combined generation entries). "auto" matches the detected card.
    parser.add_argument(
        "--gpu-profile", default="auto",
        choices=["auto"] + [gp.key for gp in GPU_PROFILES],
        help="GPU capability profile (default: auto-detect from the "
             "installed card). Combined generation entries — e.g. "
             "nv-pascal covers the whole GTX 10-series + Tesla P40/P4/"
             "P100; nv-ada covers RTX 40/50. Forcing a profile extends "
             "the rebuild-from-git dependency tree with that GPU's "
             "packages. 'cpu' = ignore hardware.",
    )
    return parser


def run_dry_run(
    chunk_method: str | None = None,
    max_workers: int | None = None,
    threads_per_worker: int | None = None,
) -> int:
    """Run the dry-run: probe env + smoke test, print report, return exit code."""
    print(f"opentranscode {__version__} — dry-run environment probe")
    print("=" * 60)

    env = probe_environment()

    # v4.0.0: --chunk-method CLI override takes precedence over the
    # env_probe auto-detection. "auto" means "let av1an decide" (clears
    # any override the probe set).
    cli_chunk_method_note = ""
    if chunk_method is not None:
        if chunk_method == "auto":
            env.av1an_flags.pop("chunk_method_override", None)
            cli_chunk_method_note = " (CLI: auto — cleared probe setting)"
        else:
            env.av1an_flags["chunk_method_override"] = chunk_method
            cli_chunk_method_note = f" (CLI: {chunk_method})"

    # v4.1.0: --max-workers / --threads-per-worker are stored on
    # env.av1an_flags so EncoderWorker picks them up via __init__'s
    # fallback path (no UI code changes needed).
    if max_workers is not None:
        env.av1an_flags["max_workers"] = max_workers
    if threads_per_worker is not None:
        env.av1an_flags["threads_per_worker"] = threads_per_worker

    print(f"Distro:        {env.distro.name} (family={env.distro.family}, "
          f"v{env.distro.version_id})")
    print(f"CPU:           {env.cpu.model_name} — "
          f"{env.cpu.physical_cores} physical / {env.cpu.logical_threads} logical")
    print(f"av1an:         {env.av1an_path or 'NOT FOUND'}"
          + (f" (v{env.av1an_version})" if env.av1an_version else ""))
    print(f"ffmpeg:        {env.ffmpeg_path or 'NOT FOUND'}"
          + (f" (v{env.ffmpeg_version})" if env.ffmpeg_version else ""))
    print(f"ffprobe:       {env.ffprobe_path or 'NOT FOUND'}")
    print(f"VapourSynth:   {env.vs_version or 'NOT FOUND'}"
          + (f" ({env.vs_script_lib})" if env.vs_script_lib else ""))
    # v4.0.0: show VS source plugins + effective chunk method
    vs_plugins = env.av1an_flags.get("vs_plugins", [])
    if vs_plugins:
        print(f"VS plugins:    {', '.join(vs_plugins)}")
    else:
        print(f"VS plugins:    (none — Hybrid chunk method will fail on "
              f"phone-recorded MP4s)")
    effective_cm = env.av1an_flags.get("chunk_method_override")
    print(f"Chunk method:  {effective_cm or 'auto (av1an decides)'}{cli_chunk_method_note}")

    # v4.6.0: GPU/NVENC probe result (live encode test, not just the
    # compiled-in encoder list).
    gpu = getattr(env, "gpu", None)
    if gpu is None:
        print("GPU:           (probe unavailable)")
    elif gpu.has_gpu:
        print(f"GPU:           {gpu.name or 'NVIDIA'} — NVENC ready: "
              f"{', '.join(gpu.usable_encoders)}")
    elif any(gpu.encoders.values()):
        present = [e for e in ("av1_nvenc", "hevc_nvenc", "h264_nvenc")
                   if gpu.encoders.get(e)]
        print(f"GPU:           {', '.join(present)} present but NOT usable — "
              f"{gpu.first_failure_detail or 'smoke test failed'}")
    else:
        print("GPU:           none (CPU encoding)")

    # v4.1.0: show intelligent worker math so the user can verify the
    # chunk-parallel thread budget before launching a real encode.
    # We instantiate EncoderWorker without starting the QThread to read
    # the computed values — __init__ doesn't touch Qt, only sets attrs.
    try:
        from pathlib import Path
        # Use a stub in_dir/out_dir — run() is never called, only the
        # _compute_intelligent_worker_count method is invoked.
        probe_worker = EncoderWorker(
            in_dir=Path("/tmp"),
            out_dir=Path("/tmp"),
            video_codec=VIDEO_CODECS[0],
            audio_profile=AUDIO_PROFILES[0],
            container=CONTAINER_PROFILES[0],
            crf=30,
            preset_label="Medium (6)",
            delete_source=False,
            env=env,
            extensions={".mkv"},
            resolution=RESOLUTION_PRESETS[0],
            max_workers=max_workers,
            threads_per_worker=threads_per_worker,
        )
        wc, tpw = probe_worker._compute_intelligent_worker_count()
        active = wc * tpw
        reserved = max(0, env.cpu.logical_threads - active)
        overrides = []
        if max_workers is not None:
            overrides.append(f"--max-workers={max_workers}")
        if threads_per_worker is not None:
            overrides.append(f"--threads-per-worker={threads_per_worker}")
        override_note = f" (overrides: {', '.join(overrides)})" if overrides else " (auto)"
        print(f"Workers:       {wc} workers × {tpw} threads = {active} active"
              f" — {reserved} reserved for OS/UI{override_note}")
    except Exception as e:
        # Don't fail the dry-run if the worker probe hits an edge case.
        print(f"Workers:       (could not compute: {e})")

    print("ffmpeg libs:   " + ", ".join(
        f"{k}={'yes' if v else 'no'}" for k, v in sorted(env.ffmpeg_libs.items())
    ))
    if env.errors:
        print("\nERRORS:")
        for e in env.errors:
            print(f"  - {e}")
    if env.warnings:
        print("\nWARNINGS:")
        for w in env.warnings:
            print(f"  - {w}")

    # Smoke test only if av1an + ffmpeg are both present.
    if env.av1an_path and env.ffmpeg_path:
        print("\n--- av1an VSScript smoke test ---")
        svt_name = (env.av1an_flags or {}).get("svt_name", "svt_av1")
        ok, detail = _av1an_vsscript_smoke_test(
            env.av1an_path, env.ffmpeg_path, env.av1an_flags, svt_name,
        )
        print(f"  result: {'OK' if ok else 'FAIL'}")
        print(f"  detail: {detail}")
        if not ok:
            print("\nDry-run complete — smoke test FAILED.")
            return 1
    else:
        print("\nSmoke test skipped (av1an or ffmpeg not found).")

    print("\nDry-run complete.")
    return 0 if not env.errors else 1


def run_verify_only(path: str) -> int:
    """Re-verify an existing output file via ffprobe (no re-encode)."""
    import os


    target = Path(path)
    if not target.is_file():
        print(f"verify-only: file not found: {target}", file=sys.stderr)
        return 1

    ffprobe_bin = os.environ.get("FFPROBE_BIN", "ffprobe")
    info = ffprobe_validate(target, ffprobe_bin)
    if info is None:
        print(f"verify-only: ffprobe could not read {target}", file=sys.stderr)
        return 1

    size = target.stat().st_size
    duration = ffprobe_duration(target, ffprobe_bin)
    streams = info.get("streams", [])
    vstream = next((s for s in streams if s.get("codec_type") == "video"), {})
    width = vstream.get("width", "?")
    height = vstream.get("height", "?")

    print(f"file:      {target}")
    print(f"size:      {size} bytes ({size / 1024 / 1024:.2f} MiB)")
    print(f"duration:  {duration if duration is not None else '?'} s"
          if duration is not None else "duration:  ?")
    print(f"resolution: {width}x{height}")
    print("\nverify-only: OK" if size > 0 else "\nverify-only: FAIL (empty file)")
    return 0 if size > 0 else 1


def run_release() -> int:
    """v4.14.0: abandon every resumable-encode checkpoint and exit.

    The CLI equivalent of the RELEASE PARTIALS button — reclaims the
    checkpoint disk without launching the GUI. Safe by construction: it
    only touches paths inside the resume cache root.
    """
    count, total = _resume_cache_stats()
    if count == 0:
        print("release: no partial transcodes to abandon "
              "(resume cache is empty).")
        return 0
    removed, freed = _resume_release_all()
    print(f"release: abandoned {removed} interrupted-encode checkpoint "
          f"set(s), freed {freed / 1_048_576:.1f} MB.")
    print("  Those encodes restart from zero if run again. "
          "Finished outputs were not touched.")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns the process exit code.

    Arguments this parser does not know (Qt's own, such as ``-style`` or
    ``-platform``) are passed on to QApplication.
    """
    if argv is None:
        argv = sys.argv[1:]
    args, qt_args = build_parser().parse_known_args(argv)
    if args.version:
        print(f"opentranscode {__version__}")
        return 0
    if args.dry_run:
        return run_dry_run(
            chunk_method=args.chunk_method,
            max_workers=args.max_workers,
            threads_per_worker=args.threads_per_worker,
        )
    if args.verify_only:
        return run_verify_only(args.verify_only)
    if args.release:
        return run_release()
    # No flag (or --force) — launch GUI. --force pre-checks the Force
    # checkbox; the user can still toggle it in the UI.
    # --chunk-method sets env.av1an_flags["chunk_method_override"] before
    # the GUI launches so every EncoderWorker picks it up;
    # --max-workers / --threads-per-worker are stored on env.av1an_flags
    # the same way and read by EncoderWorker.__init__.
    return launch_gui(
        [sys.argv[0], *qt_args],
        force=args.force,
        chunk_method=args.chunk_method,
        max_workers=args.max_workers,
        threads_per_worker=args.threads_per_worker,
        use_av1an=args.use_av1an,
        verbose=args.verbose,
        skip_existing=args.skip_existing,
        timeout=args.timeout,
        inline_scale=args.inline_scale,
        engine=args.engine,
        gpu_profile=args.gpu_profile,
        resume=args.resume,
        resume_segment=args.resume_segment,
    )


# ── Entry point ──
# main() handles the CLI flags (--version / --dry-run / --verify-only /
# --release exit without a window); with none of those it opens the GUI
# through launch_gui, the one bootstrap path, so SessionLog ordering and
# window setup cannot drift between entry modes.
if __name__ == "__main__":
    sys.exit(main())
