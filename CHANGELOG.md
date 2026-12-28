# Changelog

All notable changes to OpenTranscode. Versions follow semantic versioning.

## [4.14.4] — 2026-12-26

### Changed
- CHANGELOG: the 4.14.2 wording entry is reworded.

## [4.14.3] — 2026-12-26

### Fixed
- **LICENSE carries the license.** The file held only the AGPL title, the
  FSF copyright line and the "this program is free software" notice,
  pointing to gnu.org for the terms. The AGPL requires the full text to
  travel with the program; LICENSE is now the complete GNU Affero General
  Public License version 3. The project stays AGPL-3.0-or-later, as
  pyproject.toml and the README state.

## [4.14.2] — 2026-12-19

### Fixed
- **The command line works.** Running `open-transcode.py` always opened
  the GUI and handed every argument to Qt, so the documented flags
  (`--version`, `--dry-run`, `--verify-only`, `--release`, `--engine`,
  `--use-av1an`, `--timeout`, ...) had no effect and `--version` opened a
  window. The script now runs through `main()`: the exit-only flags print
  and exit, the rest set the GUI's starting options, and arguments the
  parser does not know (`-style`, `-platform`) still reach Qt.

### Changed
- Comments state what the code does; OGV/WebM are the *native*
  containers in the compatibility messages.
- README: CLI section describes the script itself.

## [4.14.1] — 2026-09-30

### Fixed — production hardening pass

A full review of the single file (encoder worker, GPU probe, UI
lifecycle, CLI) turned up latent defects the mock-based suite could not
see; this release fixes them without changing the single-file design or
any default behavior.

**Encoding correctness**
- **Scaled ffmpeg/GPU encodes of aspect-mismatched sources no longer
  fail verification.** The default encode path scaled with
  `force_original_aspect_ratio=decrease` but never padded, so a 4:3
  source targeted at 1080p produced a 1440×1080 frame that the ±2px
  resolution gate rejected — a full encode wasted per file, on every
  run. All paths (ffmpeg, GPU/VAAPI, segmented resume, av1an pre-scale
  and inline-scale) now build their filter from one
  `inline_scale_filter()` helper: scale + pad to the exact canvas.
- **`--timeout 0` now means "no timeout"** as documented, instead of
  killing every encode after one second.
- **Intel QSV hardware encoding works.** The preset map emitted
  `very_fast` (underscore); ffmpeg only accepts `veryfast` — every QSV
  smoke test failed and QSV silently fell back to CPU. The NVENC preset
  table is also consolidated into `encoder_quality_args()` so smoke
  tests and encodes cannot drift apart.
- `float("N/A")` on ffprobe durations ("duration": "N/A" is legal
  ffprobe output) crashed the worker thread; parsing goes through
  `_safe_duration_from_info()`.

**Robustness / hang elimination**
- The live-tail drainer threads now keep draining after a log emit
  fails. They used to exit, leaving the encode's pipes undrained —
  the child then blocked on a full pipe and the queue hung until the
  24h timeout.
- `run()` is exception-safe end to end: a per-file internal error is
  logged and counted, the queue continues, and `finished_queue` is
  emitted from a `finally` — the UI can no longer stay stuck in
  "RUNNING..." because a worker raised. The UI additionally wires
  `QThread.finished` as a belt-and-braces reset.
- The subtitle mux runs through the same stop/timeout harness as the
  encoders and finalizes with an atomic `os.replace` (the old
  unlink+rename pair destroyed a verified encode if the rename raised).
- The loudness analysis pass honours STOP and caches its per-file gain
  (retries used to re-decode the full audio track up to 3× per file).
- `scan_input_files()` excludes the output tree: a nested out_dir
  previously re-encoded the previous run's own `*_archived.mkv`
  outputs — generation after generation.
- The legacy cleanup sweep only removes this app's exact
  `*.scaled_tmp.mkv` intermediates; the old `*_encodes` / `*.av1an`
  globs could delete user files and race the other hybrid lane.
- Reused resume segments are probed once, not twice, before encoding
  resumes; the resume manifest is written atomically (tmp + rename).
- A tail-packet probe failure no longer counts as "file truncated" —
  a transient ffprobe error forced a full re-encode of a valid archive.
- `KeepAwake`'s systemd-inhibit child sets `PR_SET_PDEATHSIG` (a
  hard-crashed app previously left `sleep infinity` holding the block
  lock until reboot), actually inhibits lid-close as its comment
  claimed, and cannot raise out of `stop()`.
- Stopped/killed children are reaped (no zombie per STOP); broken
  temp symlinks are cleaned up.

**GPU probe honesty**
- The probe no longer bails before AMD/Intel detection when the ffmpeg
  build lacks NVENC — VAAPI/QSV testing was unreachable on exactly
  those machines. `usable_encoders`/`has_gpu`/failure details cover
  every API, so a working `hevc_vaapi` box reports "GPU ready" instead
  of "no hardware encoder".
- Forcing a GPU profile in the UI live-tests that profile's encoders
  (previously the selection was silently treated as non-functional
  because only the auto-matched profile was ever smoke-tested).
- lspci GPU names parse from the last colon (the bus address was
  leaking into the name); `RX 580`-class Polaris cards match
  `amd-gcn` instead of RDNA; `vszip` no longer counts as a source
  indexer; VAAPI/QSV smoke failures carry their first stderr line
  into the startup banner.

**UI lifecycle**
- REBUILD FROM GIT and RELEASE PARTIALS re-enable after a queue
  finishes (both were dead for the rest of the session after the first
  batch).
- Closing the window stops and joins encoder/build threads and closes
  the session log — no more "QThread: Destroyed while thread is still
  running" aborts or orphaned ffmpeg children.
- A finished from-git rebuild no longer drops the session's CLI flags
  (`--use-av1an`, `--verbose`, engine, timeout, ...) on its re-probe,
  applies the same runtime env the build worker set (VapourSynth
  user-site libs), and gates START on the fresh probe.
- REBUILD can be cancelled: `SourceBuildWorker.stop()` is now honoured
  between build commands.
- Hybrid lanes get separate `av1an_flags` dicts (one lane's runtime
  select-fallback leaked into the other).
- The RadioKnob widget uses one angle convention for the arc, ticks,
  pointer and drag mapping (the painted pointer used to sit mirrored
  from the arc and opposite the cursor), the dead-zone snap can reach
  both ends, and tick labels are derived from the values at their
  positions — the CRF knob labeled tick 26 as "28" and tick 42 as "52".

**Housekeeping**
- Duplicate header imports collapsed; dead code removed
  (`EnvProbe.ready`, unused loudnorm flag scaffolding, the write-only
  resume "progress" field, unreachable launch branch); per-file ffprobe
  results are cached (three probes per file → one); the worker temp
  dir is created when a queue starts, not at construction (dry-runs no
  longer leave directories behind); colon-joined env vars are compared
  per component, not by substring; `scripts/build-ffmpeg-nvenc-matched.sh`
  resolves the newest matching nv-codec-headers tag instead of
  hardcoding a patch level.
- README: stale `opentranscode/` package-layout references corrected;
  `--gpu-profile` and `--inline-scale` documented in the CLI table.

## [4.14.0] — 2026-09-29

### Added — RELEASE PARTIALS: abandon checkpoints on demand

Resumable checkpoints free themselves when an output verifies and expire
after 14 days — but an encode you deliberately abandon (settings
changed, queue cancelled, disk needed now) should not squat on the disk
until the GC runs; a 4K movie's checkpoints can be tens of GB.

- **UI: "x RELEASE PARTIALS" button** in the transport row. Reports how
  many checkpoint sets are held and how much space they occupy, confirms
  ("Those encodes will restart from zero if you ever run them again.
  Finished outputs are not touched."), then deletes the lot. Disabled
  while a queue runs, and the handler refuses if a worker is live —
  dropping an ACTIVE encode's cache mid-file would strand its partial
  work silently.
- **CLI: `--release`** does the same and exits (usable over ssh to
  reclaim space without launching the GUI): prints sets + MB freed.
- Safety by construction: only paths inside
  `~/.cache/OpenTranscode/resume/` are touched — outputs, sources, and
  worker temp dirs are never on that path.

### Tests
- `tests/test_resume_features.py` (+7): stats count sets and bytes,
  release empties the cache and reports, sibling directories survive
  (safety), `--release` parsing, `run_release()` output for populated
  and empty caches, and `main(['--release'])` dispatch without a GUI.

## [4.13.0] — 2026-09-29

### Added — resumable transcodes (finish where it left off)

**Long CPU encodes now checkpoint their progress, so an interrupted run
— STOP, per-file timeout, crash, OOM kill, power loss — finishes from
where it stopped on the next run instead of restarting a multi-hour
encode from zero.** ffmpeg cannot append to a partial file, so the CPU
ffmpeg path encodes eligible files as timed video segments (default
10-minute checkpoints) plus one audio pass, all in a persistent cache
(`~/.cache/OpenTranscode/resume/<key>/`):

- The cache key binds the source (path, size, mtime) AND the exact
  encode settings (encoder, CRF, preset, audio profile, container,
  scale, loudness target) — a settings change or a re-downloaded file
  never resumes stale segments.
- Finished segments are validated before reuse (duration in range,
  video codec matches, tail not truncated — a segment cut off mid-write
  still has valid headers, so the same completeness probe as
  skip-existing applies). Invalid or missing segments re-encode; the
  audio pass is likewise validated and re-encoded once if stale.
- Assembly is stream-copy concat (+ audio, chapters from source), so
  the finished output is byte-equivalent in substance to a monolithic
  encode — at a 240-frame GOP, 10-minute boundaries are invisible.
- The cache is released the moment the output verifies (or is wiped if
  verification rejects it), and unused caches are GC'd after 14 days.
- Per-segment timeout means the 24h safety net now applies to each
  checkpoint, not the whole file — a timeout keeps every finished
  segment and the next run resumes at the failed one.
- Eligibility: CPU ffmpeg path (GPU encodes finish in minutes; av1an
  has its own chunking), containers MKV/MP4/WebM (OGV/IAMF excluded),
  sources with duration ≥ 2× the segment length; everything else falls
  back to the monolithic encode unchanged. An assembly failure wipes
  the cache and falls back to monolithic rather than failing the file.
- Controls: on by default; `--no-resume` or the "Resumable
  (checkpoints)" UI checkbox (pre-unchecked by the flag);
  `--resume-segment SECONDS` (default 600, floor 30).

Verified end-to-end with real encodes: interrupt on segment 2 →
segment 1 + audio survive → the next run logs "Resume: 1/3 segments
already encoded", completes, and releases the cache; a segment timeout
keeps earlier segments; a truncated (crash-mid-write) segment fails
validation and is re-encoded.

### Added — quality-of-use upgrades

- **Live encode progress, even in quiet mode.** ffmpeg's `time=` stats
  are parsed during the encode and one line per 30s shows percent,
  position/total, and ETA — `21.0%  (0:21 / 1:40), ETA ~3:45`. A
  multi-hour encode no longer looks hung between its start banner and
  its status line. During a resumed encode the percentage accounts for
  the already-finished segments.
- **Session log file.** Every line shown in the UI is teed to
  `~/.local/state/OpenTranscode/logs/session-<timestamp>.log`
  (rotating, last 10 kept; the path is announced in the log at
  launch). A finished or crashed session finally leaves a diagnosable
  transcript — the "no evidence after the fact" problem behind this
  whole debugging saga.
- **Failure roll-up at QUEUE COMPLETE.** The summary now lists each
  failed file with its reason (`movie.mkv — timeout (exceeded 86400s
  limit)`), capped at 10 with a pointer to the log — no more scrolling
  back through hundreds of lines to collect the causes.

### Tests
- `tests/test_resume_features.py` (23): CLI/launch plumbing, segment
  plan math, cache keying (source + settings + content changes), GC by
  age, progress regex and H:MM:SS formatting, SessionLog write +
  rotation + unwritable-state safety, failure-record dedupe, and real
  ffmpeg end-to-end: full run releases the cache, interrupt → resume
  reuses the finished segment, timeout keeps earlier segments,
  truncated segment re-encoded.

## [4.12.0] — 2026-09-29

### Fixed — libopus rejects DTS/EAC3/AC3 surround audio (the movie-file killer)

**Root cause of "≥1.7GB files fail": audio codec, not size.** DTS, EAC3
and AC3 — the standard audio tracks on multi-GB movie rips — all decode
to the `5.1(side)` channel layout, and libopus rejects every side layout
outright:

```
[libopus] Invalid channel layout 5.1(side) for specified mapping family -1.
[aost#0:1/libopus] Terminating thread with return code -22 (Invalid argument)
Conversion failed!   → whole file FAILS, rc=234
```

ffmpeg does not auto-insert the layout conversion for libopus, so with
the default Opus profile every movie with DTS/EAC3/AC3 audio failed
while small AAC/phone files passed — reading exactly like a
"large files fail" size bug. (Verified with the project ffmpeg build
9.0.2: a generated DTS 5.1 source reproduced the hard failure; a real
2.0GB H.264+AAC source encoded fine, confirming size itself was never
the trigger.) The old last-300-chars error snippet showed a progress
line for these failures, hiding the actual reason.

Fix: the audio filter chain now leads with
`aformat=channel_layouts=mono|stereo|5.1|7.1` for libopus profiles
(`OPUS_LAYOUT_FILTER`). swresample inserts the layout conversion
(5.1(side)→5.1, 5.0→5.1, 6.1→7.1; 7.1 preserved; mono/stereo inputs
pass through untouched — no resampler, no quality loss). libvorbis and
FLAC accept 5.1(side) natively and get no filter. The guard composes
with the loudness volume filter into a single comma-joined `-af` on
both the ffmpeg and av1an paths. Verified end-to-end: DTS 5.1, EAC3
5.1, and DVD-VOB (MPEG-2 + AC3 5.1(side) + nav stream) sources now
encode to Opus 5.1 48kHz.

### Fixed — the "large files still fail on CPU-only runs" poison chain

Reported symptom: on a machine with no usable GPU encoder (CPU-only,
ffmpeg path), files around 1.7GB and larger fail while smaller ones
succeed. Investigation with real >1.7GB and 2-hour sources showed the
encode pipeline itself is size-clean (a 2.0GB source encoded OK); the
failures come from an interruption + skip-existing chain that only the
long/big cohort ever hits:

1. **The per-file TIMEOUT path left the partial output on disk** (the
   v4.7.1 partial-output cleanup covered the rc!=0 and STOP paths but
   missed timeout). A 24h timeout is reachable on CPU for long movies —
   the 4.8.2 quality defaults (CRF 26) plus a one-preset-too-slow SVT
   mapping (below) push multi-hour sources right up against it; OOM
   kills and power loss leave the same residue.
2. **skip-existing then treats the partial as a finished archive
   forever.** A truncated output still probes as the right codecs, and
   an MKV cut mid-write reports its FULL claimed duration in the header
   (verified against a live mid-encode file) — so the codec/duration
   checks pass and every later run prints "SKIP (already av1/opus)" on
   a broken file. No pipeline fix re-encodes it; to the user the large
   files "still fail" across versions.

Fixes:

- **Timeout paths now unlink the partial output** (ffmpeg and av1an),
  with an actionable FAIL message pointing at `--timeout SECONDS`.
- **skip-existing is truncation-aware.** `_output_already_encoded`
  gains a completeness gate: duration ≥95% of source where both probe,
  plus a tail-packet probe (`_probe_tail_packets` seeks ~3s before the
  claimed end and verifies data is actually there). The tail probe is
  the only reliable truncation signal for Matroska — verified against
  complete outputs, an externally truncated MKV, a live mid-write MKV,
  and a truncated faststart MP4 (whose intact moov advertises the full
  duration with no demuxer warning; caught via a head-vs-tail control
  probe). Truncated leftovers are now re-encoded instead of skipped,
  healing runs whose outputs were already poisoned.
- **SVT-AV1 preset mapping uses ceil()** to hit its four documented
  anchor points (8→0, 6→4, 4→7, 2→10). Python's banker's rounding
  snapped Medium(6) to SVT preset 3 instead of the documented 4 —
  roughly 30% slower encodes on the default CPU path, which is exactly
  what pushed long movies toward the timeout. Verified empirically:
  same machine, 2h source, preset 4 finishes materially faster.
- **Loudnorm analysis budget scales with content duration.** The flat
  120s cap timed out on every source longer than ~1h40m (measured: a
  2h stereo-AAC source needs ~140s even on a 28-thread Xeon at 51x
  realtime — the filter resamples to 192 kHz internally), silently
  degrading the whole movie cohort to the static knob gain. The budget
  is now `max(120, duration/30 + 60)`, capped at 1800s.
- **ffmpeg error snippets strip progress-stat lines.** The old
  last-300-chars of stderr on a long encode was a `frame= ... time=`
  progress line, hiding the actual error ("No space left on device"
  and friends). `_ffmpeg_error_tail` drops `frame=`/`size=` lines
  before taking the tail.

### Tests
- `tests/test_partial_output_poison.py` (18): preset-mapping anchors,
  error-tail filtering, timeout-path unlink on both encode paths,
  truncation-aware skip-existing against real complete/truncated/
  mid-write MKV and faststart-MP4 files, loudnorm budget scaling
  (2h ≥300s, short file keeps 120s, pathological cap 1800s), and the
  libopus layout guard — a real DTS 5.1 source encoding to Opus 5.1
  (and via Vorbis, which must stay filter-free), plus command-shape
  tests (filter present for Opus, absent for Vorbis, loudness volume
  composed into a single `-af`).

## [4.11.0] — 2026-09-27

### Changed — the application is one file
- **``open-transcode.py`` is the program — the ``opentranscode/``
  package directory is removed.** One copy, no synchronization
  obligation, no drift possible. The file is fully self-contained
  (every module's logic inlined in dependency order, external imports
  hoisted) and carries the project metadata (version, author,
  contact, license) itself. It keeps the original direct-GUI entry:
  ``python open-transcode.py`` opens the window and ignores CLI
  arguments, exactly as the launcher always did. The inlined
  ``build_parser`` / ``main`` / ``launch_gui`` remain for library
  access (and the test suite exercises them).
- **Test suite loads the single module**: conftest exposes
  ``load_program_module()`` (registered once per session in
  ``sys.modules`` — one module instance shared by fixtures and direct
  callers). All tests that previously imported ``opentranscode.*``
  now resolve symbols from the single module; string-form
  monkeypatch targets follow it. ``test_package_structure`` pins the
  arrangement: the package directory must NOT reappear, and a stray
  ``import opentranscode`` inside the program file fails the build.
- **pyproject.toml is metadata + tool config only** — no build
  system, no console script, nothing to pip-install. pytest
  configuration stays in pytest.ini.
- The launch-crash fix (CLI overrides via the pending store flushed
  after the async env probe) is part of the single file; README and
  architecture docs describe the one-file layout.

## [4.10.0] — 2026-09-26

### Fixed — GUI launch crash (AttributeError on every launch via main())
- ``launch_gui()`` wrote CLI overrides onto ``window.env.av1an_flags``
  immediately — but the environment probe runs ~500ms after the event
  loop starts (async by design, so the GPU live-encode test never
  freezes the UI), so ``env`` was still ``None`` and every GUI launch
  through ``main()`` died with ``AttributeError: 'NoneType' object
  has no attribute 'av1an_flags'``. Both entry paths were affected
  (``python -m opentranscode``; the standalone launcher once it routed
  through ``main()`` for CLI-flag support). The original 4.8.1
  standalone never hit it only because its entry point bypassed
  ``launch_gui`` entirely.
- Fix: overrides now land in the window's pending store
  (``_set_cli_flag`` / ``_clear_cli_flag``) and ``_probe_and_init``
  flushes them into the live ``av1an_flags`` the moment the probe
  finishes — including a delete sentinel so ``--chunk-method auto``
  still clears probe-set overrides. Falsy values (``False``, ``0``,
  ``""``) survive the flush. The auto-engine status line no longer
  claims a GPU verdict before the probe has run. Verified by driving
  the real ``launch_gui`` offscreen on both entry paths and asserting
  the flags landed; hermetic semantics pinned in
  ``tests/test_launch_env_pending.py`` and covered by launcher parity.

### Added — title-artifact scrubbing for output filenames
- **New `title_clean.py` module.** Output names drop the source
  release's stale claims before the app's own markers are appended:
  `Movie.x264.1080p.WEBRip.x265-GRP.mkv` archives as
  `Movie.1080p.WEBRip.GRP_archived.mkv`. A title that still says
  x264/h.265/webm on an AV1/Opus/MKV (or Theora/OGV) output
  misdescribes the archive.
- Scrub classes: codec tags (video, audio, container — matched on
  token boundaries so `MP4Box`/`Aviator` pass through), this app's
  own earlier suffixes (`_archived`, `_<w>x<h>` — re-encodes never
  stack markers), and separator residue (runs collapse to their
  first separator, emptied brackets drop, edges trim). A stem that
  scrubs to nothing keeps its original name. Title rewrites log under
  `--verbose`.

### QA pass — production readiness (multi-discipline review)
- **Standalone launcher synchronized + parity-guarded.**
  ``open-transcode.py`` remains the self-contained single-file
  distribution (runs with only Python + PySide6 — verified by
  executing it in an isolated directory with the package absent). It
  is rebuilt from the current package sources, so it now carries every
  4.8.2–4.10.0 change the old copy had drifted past (CRF defaults,
  Theora/OGV, title scrubbing, the filter row, the QA refactors below).
  New ``tests/test_launcher_parity.py`` compares the two artifacts —
  profile tables, encoder-arg builders, the Theora quality map, title
  scrubbing, and the UI compat rules — and fails the build if either
  copy changes without the other.
- **Behavioral drift between the two copies resolved** (the old
  launcher and package had diverged; the package now carries the
  user-facing behavior and the launcher mirrors it):
  - Force-mode validation overrides now log a user-facing WARN per
    file (were verbose-only — a silent skip of the validation gate).
  - The PRE-FLIGHT VALIDATION table prints whenever any file is
    invalid (was verbose-only; clean runs stay quiet).
  - av1an failure DIAGNOSIS blocks are user-facing again (they explain
    a failed encode attempt), and the av1an→ffmpeg fallback retry
    logs one user-facing line — quiet mode previously reported only
    the eventual OK, hiding per-file av1an failures entirely.
  - The y4m-guard assertion in the retry tests matches the
    `combined_out` (stderr+stdout) check both copies now use.
- **Deduplicated the post-probe status bar** (SEI CERT MSC04-C): the
  probe path and the post-rebuild path now compose their line through
  one `_status_summary()` helper (previously two hand-maintained
  copies), with the fallback-encoder scan as a comprehension.
- **Unified availability gating** (`_disable_unavailable_codecs`):
  audio and ffmpeg-only video entries now come from one row table
  assembled from the profile tables, applied by a single pass — no
  per-combo branching (profiles remain the single source of truth).
- **`_parse_extensions`** drops its accumulation loop for a
  comprehension; empty parts (trailing/doubled commas) now filter out
  before dot-prefixing and can never contribute a bare `.`.
- **Comment voice**: restore-flavored wording ("restores", "brought
  back") is gone from code and docs; comments state decisions, not
  history. Runtime degradation wording ("falls back to") is retained
  deliberately — it describes the graceful step-down paths.
- **Metadata**: author contact standardized to Jeremy Anderson /
  dcos.net / info@dcos.net across `__init__`, pyproject, the UI footer
  and the README; pyproject version un-stuck from 4.8.1 to match the
  release.
- **Docs**: README re-derives from the source — codec/container lists,
  version example, libtheora requirement, title-scrub section,
  architecture tree, test counts, coding-standards additions
  (Unix-philosophy step-down, comment voice), project contact. The
  source code is the source of truth; docs describe it.

## [4.9.0] — 2026-09-26

### Added — OGV output target (Theora) with the inverted quality-scale wrapper
- **New "Theora (OGV)" video codec + "OGV (Ogg)" container.** The legacy
  open-source pairing (Ogg Theora + Vorbis/Opus/FLAC) is now a first-class
  output target for compatibility with old players/portals.
- **Quality-knob wrapper (`theora_quality_from_crf`)** — libtheora grades
  quality with `-q:v 0..31` where HIGHER is better, the exact opposite of
  the CRF knob every other codec family uses. Theora keeps the shared
  knob and its 18-52 scale; the encoder args translate through a linear
  inversion (knob 18 → q 31 best, 52 → q 0, default 26 → q 24). The
  mapped value is echoed in the log when the knob moves so the number
  libtheora actually receives is never a mystery. Scale and saturation
  verified empirically against the project ffmpeg build.
- **PRESET combo maps onto libtheora's real `-speed_level 0..2`**
  (Best/Medium/Fast; out-of-range values clamp instead of erroring).
- **ffmpeg-only by construction**: av1an has no Theora encoder, so the
  chunk-parallel path is force-disabled for the codec (log explains
  why), and the `params_fn` guard raises a clear RuntimeError if a
  regression ever reaches it. No GPU family — every engine selection
  resolves to CPU for Theora.
- **Availability gating**: libtheora is probed with the other encoder
  libraries; a missing library logs a probe warning and greys out the
  codec entry in the UI (it has no av1an fallback, so it would only
  fail at encode time).
- **Container-compatibility rules** (all verified with live ffmpeg 7.x
  mux attempts): Theora + MP4/WebM → INCOMPATIBLE (the muxers reject
  it); Theora + MKV → WARNING (valid but OGV is the native container — a real
  encode was confirmed to work); any other video codec + OGV →
  INCOMPATIBLE (the Ogg muxer only takes Theora video). Opus, Vorbis
  and FLAC all mux cleanly into OGG; IAMF stays INCOMPATIBLE via the
  existing non-MP4 rule.
- Skip-existing detection works for the target (`ffprobe` reports
  codec_name `theora`).

## [4.8.2] — 2026-09-26

### Changed — FILTER gets its own line in the UI
- **The extension filter row was split off the options row.** The
  FILTER field holds a long comma-separated extension list; sharing a
  single row with four checkboxes and the GPU/ENGINE combos squeezed it
  into a sliver. It now sits on its own line (with the delete-source
  toggle), and Force / av1an / inline-scale / GPU / ENGINE moved down
  to a second options row.

### Changed — archival-quality default CRF values
- **AV1 (SVT-AV1) 32 → 26, VP9 32 → 28, x265 28 → 24.** The old
  defaults produced xvid-tier output (blocky shadows, smeared grain)
  on every engine path, since CPU (`-crf`), NVENC (`-cq`), QSV
  (`-global_quality`) and VAAPI all take their quality number from the
  same CRF knob. The knob's start position follows the AV1 profile
  default (26). Expect roughly +50-60% bitrate versus 4.8.1 defaults;
  turn the knob up if you want the smaller files back.

### Added — legacy source extensions in the default filter
- **.vob (DVD rips), .xvid (AVI/ASP rips) and .ogv (Ogg/Theora
  archives) are now in `DEFAULT_INPUT_EXTENSIONS`** — legacy formats
  this tool exists to re-encode were silently skipped before. There is
  still no .ogv OUTPUT target: the Ogg muxer only takes Theora video,
  and there is no Theora encoder profile (VP9/AV1/HEVC cannot be
  muxed into Ogg), so old .ogv files re-encode to MKV/WebM instead.

## [4.8.1] — 2026-09-25

### Changed — GPU dropdown / ENGINE interaction
- **ENGINE = CPU now disables the GPU dropdown** (greyed out with an
  explanatory tooltip) — the choice would have no effect there.
- **"None (CPU-only encode)" remains an explicit option** in the GPU
  dropdown for the opposite case: a GPU present in the box that the
  user doesn't want encoding on (e.g. it's the display card). The two
  controls can no longer contradict each other: GPU engines + "None"
  resolve to the CPU path by design, and CPU engine ignores the GPU
  choice entirely.

## [4.8.0] — 2026-09-25

### Added — GPU capability profiles (combined generations, incl. oddballs)
- **New `gpu_profiles.py` + GPU dropdown** (UI, next to ENGINE; CLI
  `--gpu-profile`). Entries combine whole card generations into single
  capability classes — same silicon, same encoding behaviour:
  - NVIDIA Kepler/Maxwell (H.264 only), Pascal (GTX 10-series + Tesla
    P40/P4/P100 — H.264+HEVC 8/10-bit), Turing (RTX 20 / GTX 16 /
    Tesla T4 / **CMP 30/40/50HX** — +B-frames), Ampere (RTX 30 /
    A10/A40 / **CMP 90HX** — no AV1 encode), Ada/Blackwell (RTX 40/50,
    L4/L40 — +AV1 10-bit).
  - Oddballs: **NVIDIA data-center compute (V100/A100/H100, CMP
    170HX) has NO NVENC silicon** — the profile routes to CPU instead
    of failing. CMP 170HX is GA100-based: the fastest mining card that
    cannot hardware-encode.
  - Intel Arc (QSV: H.264+HEVC+AV1) and Iris/UHD; AMD RDNA 3 (VAAPI:
    +AV1 encode), RDNA 1/2, and the crypto-era GCN 4/5 + Vega cards.
- **Auto-detection**: the probe matches the detected GPU name
  (nvidia-smi / lspci, vendor-aware) to a profile; the live encode
  smoke test decides what actually works. VAAPI encodes via
  `-vaapi_device` + `hwupload`, QSV via `-init_hw_device qsv=hw`.
- **Profile-driven encoding**: `resolve_gpu_encoder()` now returns
  (encoder, api) and the ffmpeg command is built per API (device init
  args, hwupload filter chains, per-API quality args — nvenc
  `-rc vbr -cq`, QSV `-global_quality`, VAAPI `-rc_mode CQP`).
- **Rebuild-from-git builds for the selected GPU profile**: the dep
  tree extends with the vendor's packages (arch: nv-codec-headers /
  libva+libdrm+mesa / intel-media-driver+onevpl; debian/redhat/suse
  equivalents), so pressing REBUILD on a bare system generates the GPU
  dependency tree too.
- Forced profiles let a user pin a capability class even when name
  auto-match fails; "Auto-detect" stays the default.

## [4.7.1] — 2026-09-25

### Added — always-usable REBUILD FROM GIT (self-generating dep tree)
- **The REBUILD FROM GIT button is now ALWAYS enabled.** It no longer
  depends on a successful environment probe — a failed probe (missing
  binaries, broken VSScript, missing av1an) is exactly when the rebuild
  is needed, so the button works from first launch on a bare system.
- **The build generates its own dependency tree.** Instead of the old
  pacman-only toolchain list, `build_dep_plan()` maps the detected distro
  family to the right package set and installer: arch (pacman), debian
  (apt-get), redhat (dnf), suse (zypper) — including the previously
  missing **zimg** (VapourSynth's one hard library dependency, which
  made the meson step fail on bare systems), meson/ninja/cmake/nasm and
  rust for av1an. Unsupported families get an explicit manual-install
  note. Critical tools are re-verified after install; the build aborts
  with the exact list if anything is still missing.
- **BestSource plugin now builds from git as part of the VapourSynth
  rebuild** (cloned with its libp2p submodule, compiled against the
  freshly installed git-VS headers via PYTHONPATH/PKG_CONFIG_PATH, into
  the user site-packages plugins dir). This closes the av1an chunking
  gap: with BestSource present, av1an auto-selects the fast chunk
  method instead of quadratic-decode `select`. The full chain was
  verified live on this machine: VS git (Core R80) → BestSource →
  `av1an --chunk-method bestsource` → rc=0 output.
- **Runtime env follows the git stack**: `_av1an_env()` and the plugin
  probe now include the python user-site vapoursynth dir (module + libs
  + plugins), so av1an loads the freshly built VS instead of the system
  one after a rebuild.

## [4.7.0] — 2026-09-25

### Added — Hybrid GPU + CPU scheduling
- **New engine: Hybrid (UI ENGINE combo / `--engine hybrid`).** The
  queue is scanned once, then split between two CONCURRENT lanes: a GPU
  lane (NVENC via single-pass ffmpeg) and a CPU lane (the family's
  software encoder, or av1an chunk-parallel when opted in — so NVENC +
  chunk workers + software encoders can all run at the same time on
  multi-core boxes with an NVIDIA card).
- **LPT load balancing** (`hybrid_scheduler.plan_hybrid`): files sorted
  by size descending, each assigned to the lane with the lower
  estimated load using a GPU:CPU speed ratio (default 8:1) — both lanes
  finish at roughly the same time.
- **CPU lane thread budget**: the CPU lane's topology is reduced by a
  2-thread reserve for the GPU lane's decode/scale/mux before the
  intelligent worker math runs; the lane's software ffmpeg encodes are
  additionally capped with `-threads N`. NVENC jobs are never
  thread-capped (silicon-bound).
- **Per-lane temp dirs** (`worker-<pid>-gpu` / `worker-<pid>-cpu`):
  both lanes share one process, so the PID alone no longer separates
  them — a lane finishing early can no longer sweep the other lane's
  intermediates.
- STOP stops both lanes; the final summary aggregates both lanes'
  results. Hybrid needs 2+ encodable files and a functional GPU encoder
  and otherwise falls back to a single CPU queue with a logged reason.
  Lanes split FILES, never one file across encoders (mixed-encoder
  chunks would produce visibly inconsistent quality within a file, and
  av1an cannot drive NVENC).

### Fixed — during hybrid hardening
- **libx265 rejects large `-threads` values** ("frameNumThreads must be
  [0 .. X265_MAX_FRAME_THREADS)"): the CPU lane's injected thread cap is
  clamped to 16 for libx265; SVT-AV1 and libvpx keep the full budget.
- **Failed ffmpeg encodes now delete their partial output.** A failed
  encode used to leave a truncated file that ffprobe still parses as the
  right codec/resolution — skip-existing would then treat it as a
  finished archive forever. The output is unlinked on the ffmpeg error
  path (the av1an and STOP paths already cleaned up).

### Fixed — launcher crash on STARTUP
- `OpenCodecMaster._build_ui()` read `self.env.av1an_flags` while
  pre-selecting the ENGINE combo, but `env` is None/absent until
  `_probe_and_init` runs after the UI build — instantiating the window
  crashed with `AttributeError: ... has no attribute 'env'` (launcher)
  or on `NoneType` (package). The pre-select now reads defensively.
  Verified by offscreen-instantiating the real launcher window.

### Tests
- `tests/test_hybrid_scheduler.py` (19): LPT split, degenerate cases,
  thread budget, `file_subset` end-to-end, per-lane temp dirs, ffmpeg
  thread cap (CPU yes / GPU no), `scan_input_files`, CLI `--engine
  hybrid`, launcher parity.

## [4.6.0] — 2026-09-25

### Overview
GPU (NVENC) encoding with auto GPU/CPU engine selection, the root-cause
fix for the av1an chunking failures on ffmpeg 7+, and the remaining
large-file failure modes (pre-scale timeout, silent disk exhaustion,
whole-video loudnorm decode).

### Added — GPU (NVENC) support + auto engine
- **Engine selector** (UI: Auto/GPU/CPU combo; CLI: `--engine
  {auto,gpu,cpu}`). Auto uses the NVENC hardware encoder for the
  selected codec family (x265 → `hevc_nvenc`, AV1 → `av1_nvenc` on
  RTX 40+) when it actually works; VP9 has no NVENC encoder and stays
  on CPU. GPU encodes run via single-pass ffmpeg with `-rc vbr -cq N`
  (CPU decode), so av1an chunk-parallel is not needed — one NVENC
  process outruns chunk-parallel CPU workers.
- **`env_probe.GpuInfo` + `_probe_gpu()`**: two-stage NVENC probe —
  compiled-in encoder list, then a LIVE encode smoke test per encoder.
  The live gate catches the real-world failure mode where ffmpeg lists
  `hevc_nvenc` but the installed NVIDIA driver is older than the NVENC
  API the build targets ("Driver does not support the required nvenc
  API version. Required: 13.1 Found: 13.0" — observed on GTX 1070 +
  driver 580 + ffmpeg 9.0.2), reports the driver fix, and the engine
  falls back to CPU automatically.
- Skip-existing is engine-agnostic: `hevc_nvenc` outputs the same
  ffprobe codec_name (`hevc`) as libx265, so switching engines never
  re-encodes finished files.
- `--dry-run` prints the GPU verdict (usable encoders or the exact
  failure detail).
- **`scripts/build-ffmpeg-nvenc-matched.sh`** — fixes the
  driver/ffmpeg NVENC API mismatch without touching the system:
  builds ffmpeg against the nv-codec-headers gen the installed driver
  actually provides (e.g. 580 driver → gen 13.0) with the distro
  build's exact feature set, installing to `~/.local` with
  `--enable-rpath` (critical — without rpath the binary silently
  loads the distro libavcodec and keeps demanding the newer API).
  Verified on GTX 1070 + driver 580.178 + ffmpeg 9.0.2: hevc_nvenc
  and h264_nvenc functional, av1_nvenc correctly reported as
  unavailable (no Pascal AV1 hardware) and auto stays on SVT-AV1.

### Fixed — av1an chunking (root cause on ffmpeg 7+)
- **ffmpeg ≥ 7 removed `-vsync`, which av1an's segment/hybrid chunk
  extraction passes to ffmpeg.** Every segment-based chunk died
  instantly ("Unrecognized option 'vsync'" → broken y4m pipe → chunk
  fails 3×) — this produced the y4m pipe-break storm in the 2026-07-13
  av1an log. Verified end-to-end on ffmpeg 9.0.2 + av1an 0.5.2:
  `select` still works (it uses the ffmpeg frame server, not
  segmenting), so the plugin-less `select` override remains, the
  failure is now diagnosed with an actionable block (install
  bestsource/ffms2/lsmash, or stay on the ffmpeg-only path), and the
  select retry now also triggers on it.
- **FRAME MISMATCH ("encoder crashed: exit status: 0")** — chunk
  manifest vs encoded frame-count drift on sparse-keyframe sources
  (20 worker shutdowns in the same log) fell through to "Unknown av1an
  failure". Now a recognized per-file pattern that retries with
  `select` (exact frame ranges can't drift). Diagnostics now scan
  av1an's stdout too, since FRAME MISMATCH lines land there.

### Fixed — large-file failures
- **The ffmpeg path no longer pre-scales.** The CRF-16 intermediate
  existed only for VapourSynth source-plugin compatibility; the
  ffmpeg/GPU path scales inline via `-vf`. This removes the whole
  class of failures: the 0.5-0.8× source-size temp file, the extra
  full encode pass, and the flat **1800s pre-scale timeout** that
  killed long/high-bitrate sources at exactly 30 minutes. The av1an
  path keeps the intermediate but now runs under the per-file timeout
  with STOP-button support ("FAIL: pre-scale timeout" on expiry).
- **Severe disk-space warnings are user-facing.** "free < source size"
  on the output or temp partition was verbose-only — quiet mode gave
  zero notice before "No space left on device". Marginal advice stays
  verbose-only.
- **Loudnorm analysis is audio-only (`-vn`).** It previously decoded
  the entire video stream to measure audio loudness, pushing large
  files past the 120s analysis timeout and silently degrading them to
  the static knob gain.

### Tests
- `tests/test_gpu_engine.py` (32): GpuInfo, the live-encode GPU gate
  (driver-mismatch case included), the resolve matrix, NVENC vargs,
  CLI `--engine`, worker engine plumbing, launcher parity.
- `tests/test_large_file_fixes.py` (11): pre-scale gating + timeout +
  STOP handling, user-facing disk-space warnings, `-vn` loudnorm,
  FRAME MISMATCH / vsync select retries.
- Harness: EncoderWorker has class-level defaults for `verbose` /
  `_current_*` so `__new__`-built test instances match the v4.4.3
  contract; tests replace the Qt signal with `conftest.capture_signal()`
  instead of patching read-only `SignalInstance` attributes (fixes all
  24 order-dependent failures on machines with a real PySide6).

## [4.5.0] — 2026-07-26 (master)

### Overview
Master release consolidating the v4.4.4 large-file fix with all prior
v4.4.x stability work. Targets the **"every large file fails"** symptom
reported on files from 1.1GB to 20GB, where the lossless pre-scale
intermediate was exhausting the temp partition and presenting as cryptic
`ffmpeg error (rc=234)` messages (the `rc=234` was a truncated 300-char
stderr snippet — the real error was "No space left on device").

### Fixed — "ffmpeg error (rc=234)" on 10GB+ source files with scaling
- **Pre-scale intermediate changed from CRF 0 to CRF 16.** The old CRF-0
  (mathematically lossless) libx265 intermediate produced 2-4× source
  size temp files: a 20GB BluRay rip generated a 60-80GB intermediate,
  exhausted the temp partition, and crashed. CRF 16 is visually lossless
  for archival purposes and produces 0.5-0.8× source size intermediates
  (a 20GB source → ~10-15GB intermediate instead of 60GB). The single
  1.6GB→768MB file that succeeded in the user's batch was the only one
  small enough that the lossless intermediate fit on disk.
- **New `--inline-scale` flag** skips the pre-scale intermediate
  entirely. The scale/pad filter chain is passed directly to av1an via
  `--ffmpeg-filter-args`. Zero intermediate file, one fewer encode pass.
  Toggleable via the new "Inline scale (no intermediate)" checkbox in
  the UI options row. Default OFF — the intermediate path is more
  robust against av1an/VapourSynth filter-arg quirks on older builds.
  Enable when scaling large files (≥10GB) to save disk and time.
- The disk-space pre-check (`_check_disk_space`) now correctly handles
  the inline-scale path: no intermediate is created, so the 2-3× source
  temp-space warning is suppressed.

### Carried forward from v4.4.x
- v4.4.3: `AttributeError: 'EncoderWorker' object has no attribute 'verbose'`
  crash on START in the launcher script. Added UI toggle for av1an
  (checkbox in the options row, equivalent to `--use-av1an`).
- v4.4.2: Live tail of av1an/ffmpeg stderr was spamming the log in
  quiet mode. "FAIL: av1an exit code 1" appeared even when the ffmpeg
  fallback succeeded (confusing "FAIL then OK" double-status).
- v4.4.1: Default log output reduced to two lines per file (start
  banner + finish status). Heartbeat and disk-space warnings require
  `--verbose`.
- v4.4.0: Per-file timeout raised from 2h to 24h (configurable via
  `--timeout`). 5%-of-source integrity check replaced with absolute
  1KB minimum (false-positived on high-bitrate BluRay sources). Disk-
  space pre-check warns (not aborts) when free space < source size.

### Tests added
- `tests/test_inline_scale.py` (13 tests): verifies the CLI flag, the
  `launch_gui` signature, the `EncoderWorker.inline_scale` attribute
  flow, the `_prepare_input` gating, the `_encode_one`
  `--ffmpeg-filter-args` injection, the CRF-16 (not CRF-0) intermediate,
  and that the launcher script mirror stays in sync.

### Files touched in v4.4.4 (carried into 4.5.0)
- `opentranscode/encoder_worker.py` — CRF 16 + `inline_scale` gate +
  `--ffmpeg-filter-args` injection in av1an cmd.
- `open-transcode.py` — mirror of all the above (launcher script).
- `opentranscode/cli.py` — `--inline-scale` flag.
- `opentranscode/ui_window.py` — UI checkbox + `launch_gui` signature +
  state plumbing through `env.av1an_flags["inline_scale"]`.
- `opentranscode/__init__.py` — `launch_gui` wrapper signature updated.

### Upgrade notes
- Default behavior for files **without** a target resolution is
  unchanged — no intermediate is created either way.
- Default behavior for files **with** a target resolution is now
  CRF-16 intermediate (was CRF-0). Output quality is unchanged for
  archival purposes; intermediate size drops ~60-75%.
- For maximum speed on large files with scaling, enable `--inline-scale`
  or check the "Inline scale (no intermediate)" box in the UI. Test on
  a small file first if you're on an older av1an build (pre-0.5.2) to
  confirm `--ffmpeg-filter-args` is accepted.

## [4.4.4] — 2026-07-26

### Fixed — "ffmpeg error (rc=234)" on 10GB+ source files with scaling
- **Pre-scale intermediate changed from CRF 0 to CRF 16.** The old CRF-0
  (mathematically lossless) libx265 intermediate produced 2-4× source
  size temp files: a 20GB BluRay rip generated a 60-80GB intermediate,
  exhausted the temp partition, and crashed with cryptic
  `ffmpeg error (rc=234)` messages (the rc=234 came from a truncated
  300-char stderr snippet — the real error was "No space left on
  device"). CRF 16 is visually lossless for archival purposes and
  produces 0.5-0.8× source size intermediates (a 20GB source →
  ~10-15GB intermediate instead of 60GB).
- **New `--inline-scale` flag** skips the pre-scale intermediate
  entirely. The scale/pad filter chain is passed directly to av1an via
  `--ffmpeg-filter-args`. Zero intermediate file, one fewer encode pass.
  Toggleable via the new "Inline scale (no intermediate)" checkbox in
  the UI options row. Default OFF — the intermediate path is more
  robust against av1an/VapourSynth filter-arg quirks on older builds.
  Enable when scaling large files (≥10GB) to save disk and time.
- The disk-space pre-check (`_check_disk_space`) now correctly handles
  the inline-scale path: no intermediate is created, so the 2-3× source
  temp-space warning is suppressed.

### Tests added
- `tests/test_inline_scale.py` (13 tests): verifies the CLI flag, the
  `launch_gui` signature, the `EncoderWorker.inline_scale` attribute
  flow, the `_prepare_input` gating, the `_encode_one`
  `--ffmpeg-filter-args` injection, the CRF-16 (not CRF-0) intermediate,
  and that the launcher script mirror stays in sync.

## [4.4.3] — 2026-07-25

### Fixed
- `AttributeError: 'EncoderWorker' object has no attribute 'verbose'` crash
  on START in the launcher script's `EncoderWorker.__init__`. The launcher
  script now sets `self.verbose` from `env.av1an_flags["verbose"]`, matching
  the package's behavior.

### Added
- UI toggle for av1an: a new "av1an (chunk-parallel)" checkbox in the
  options row. Default OFF = ffmpeg-only. The CLI flag `--use-av1an`
  still works; the UI toggle takes precedence when set.

### Changed
- Documentation terminology: `open-transcode.py` is consistently called
  "the launcher script" (not "single-file script"). It mirrors the
  16-module `opentranscode/` package; calling it "single-file" was
  misleading.

## [4.4.2] — 2026-07-25

### Fixed
- Live tail of av1an/ffmpeg stderr (`│ Encoding: 1373/1376 Frames @ 51.70 fps...`)
  was spamming the log in quiet mode in the launcher script. The package
  had this gated behind `--verbose` since v4.1.1; the launcher script
  now matches.
- "FAIL: av1an exit code 1" appeared in the log even when the ffmpeg
  fallback succeeded, producing a confusing "FAIL then OK" double-status.
  The av1an failure line now goes to `_vlog` (verbose only); the user
  sees only the final outcome (OK or `FAIL: av1an + ffmpeg both failed`).

## [4.4.1] — 2026-07-25

### Changed
- Default log output reduced to two lines per file: start banner + finish
  status. Heartbeat (`... 30s elapsed`) and disk-space warnings now
  require `--verbose`. The user asked for "start + finish, nothing else";
  this delivers exactly that.

## [4.4.0] — 2026-07-25

### Added — massive-file support (30GB+ BluRay rips)
- **Per-file timeout raised from 2h to 24h**, configurable via
  `--timeout SECONDS`. A 30GB 1080p BluRay rip at SVT-AV1 preset 6
  takes 4-10 hours; the old 2h timeout killed massive-file encodes
  partway through.
- **5%-of-source integrity check replaced with absolute 1KB minimum**.
  The old check false-positived on high-bitrate sources (50GB BluRay →
  5% = 2.5GB, but valid AV1 at CRF 32 produces 1-2GB for a 2-hour movie).
  The real integrity gate is the duration check (≥95% of source).
- **Disk-space pre-check** warns (not aborts) if free space < source size.
  When scaling, also checks the temp partition (lossless intermediate
  can be 2-3x source size).

### Changed — log noise reduction
- Combined `[N/total] filename` banner + status into a single line:
  `[1/180] filename.mkv — OK: 1.6MB -> 1.3MB (81%)` (was two lines).
- Disk-space warnings no longer fire for skipped files (the check now
  runs after the skip-existing check).

## [4.3.0] — 2026-07-25

### Added — skip-existing detection
- Probes the output file with ffprobe before encoding. If the output
  exists with a matching video+audio codec (and matching resolution when
  scaling is requested), the file is skipped. Default ON; use
  `--force-reencode` to disable.
- Added `ffprobe_codec_name` field to `VideoCodecProfile` and
  `AudioProfile` (av1/vp9/hevc, opus/vorbis/flac/iamf).
- Final summary now includes `Skipped: N` count.

### Fixed — heartbeat regression
- v4.2.1 gated the 30-second heartbeat behind `--verbose`, causing the
  "hangs on first transcode, forever timer" symptom in quiet mode. The
  heartbeat is now always user-facing (one line per 30 seconds during
  long encodes). The live tail of `frame= 67 fps= 12...` stays gated.

## [4.2.1] — 2026-07-25

### Changed — quiet mode by default
- Tech-detail log lines gated behind `--verbose`. Default output is
  two lines per file: start banner + finish status.
- Gated: CMD: lines, live tail of av1an/ffmpeg stderr, DIAGNOSIS blocks,
  resolution map, pre-flight validation table, heartbeat, disk-space
  warnings, RETRY messages, file-type detection details.

## [4.2.0] — 2026-07-25

### Changed — ffmpeg is the default encode path
- av1an chunk-parallel was too fragile across distros (y4m pipe breaks,
  SvtAv1EncApp CLI rejects `--threads`, VapourSynth plugin issues,
  output buffering making it look hung). The default encode path is now
  ffmpeg-only. av1an is opt-in via `--use-av1an`.
- The av1an pre-flight smoke test is skipped entirely when av1an is
  not requested. `_on_run_clicked` sets `use_ffmpeg_fallback = True`
  directly, short-circuiting the av1an code path.

## [4.1.2] — 2026-07-25

### Fixed
- Removed the `--threads N` injection into av1an's `--video-params`
  string (introduced in v4.1.0). `SvtAv1EncApp` (the standalone CLI
  av1an invokes per-chunk) does not accept `--threads` — only `--lp`
  (logical processors). The result was `Unprocessed tokens: --threads`
  → every chunk failed 3x → no av1an output. Thread capping now lives
  in av1an's `--workers` flag (chunk-parallel count) and in `-threads`
  for the ffmpeg fallback path (where libsvtav1 is a library).
- `params_fn` signature returned to `(crf, preset) -> str` (v4.0.0 form).

## [4.1.1] — 2026-07-25

### Added
- **Live progress tail** — av1an's stdout/stderr emits to the GUI log
  as it arrives (handles both `\n` log lines and `\r` progress bar
  updates as line boundaries).
- **30-second heartbeat** — `... still encoding (Xs elapsed)` every
  30 seconds so the user knows the encode is alive.

### Changed
- `IDEAL_THREADS_PER_WORKER` raised from 4 to 6 for better per-chunk
  SVT-AV1 throughput. On a 28-thread Xeon, the split changed from
  6×4=24 to 4×6=24 (same total, better per-chunk latency).

## [4.1.0] — 2026-07-25

### Added — intelligent chunking
- `_compute_intelligent_worker_count()` computes `(worker_count,
  threads_per_worker)` such that `worker_count * threads_per_worker <=
  logical_threads - 1`. Prevents thread oversubscription on high-core-
  count machines (13 workers × 28 threads = 364 active on 28 logical CPUs
  → kernel scheduler drowned → hard lock).
- Per-encoder `--threads N` cap injected into `--video-params`.
- CLI flags `--max-workers N` and `--threads-per-worker N` for overrides.

## [4.0.0] — 2026-07-25

### Fixed — "works up until near the end, never saves chunks into a full file"
- av1an auto-selects the Hybrid chunk method when no VapourSynth source
  plugins are installed. Hybrid fails on phone-recorded MP4s with sparse
  keyframes (scene boundaries rarely align with I-frames → segment muxer
  splits mid-GOP → decoder errors → y4m pipe breaks → encoder reads EOF
  → every chunk fails after 3 retries → no output file).
- `env_probe` now probes for VapourSynth source plugins (`lsmash`,
  `ffms2`, `bestsource`, `dgdecnv`). When none are found, pre-sets
  `chunk_method_override = "select"` to avoid the wasted first attempt.
- `_encode_one` accepts a `chunk_method` parameter for retry. When av1an
  fails with the y4m break pattern, it recursively retries with
  `--chunk-method select` and caches that choice for subsequent files.
- `--chunk-method {auto,select,hybrid,segment,ffms2,lsmash,bestsource,dgdecnv}`
  CLI flag for forcing a specific chunk method.

### Package split
- Refactored the monolithic `open-transcode.py` into a 16-module
  `opentranscode/` package. The launcher script is preserved for
  backwards compatibility and as the test target for mocked tests.
- `pyproject.toml` for `pip install -e .` and `python -m build`.

---

[4.5.0]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.5.0
[4.4.4]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.4.4
[4.4.3]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.4.3
[4.4.2]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.4.2
[4.4.1]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.4.1
[4.4.0]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.4.0
[4.3.0]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.3.0
[4.2.1]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.2.1
[4.2.0]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.2.0
[4.1.2]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.1.2
[4.1.1]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.1.1
[4.1.0]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.1.0
[4.0.0]: https://git.dcos.net/dcosnet/OpenTranscode/releases/tag/v4.0.0
