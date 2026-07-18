# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`auto_process.py` — a single-file CLI that turns **two audio tracks + (optionally) a video** into
one synced, mastered clip for Instagram. Two mics of the same live performance are aligned to each
other, effected, LUFS-matched, mixed, loudness-normalized, then (if a video is given) waveform-synced
to the camera and muxed. No video → the mastered `.wav` is the output.

## Running it — venv invocation is the sharp edge

**Always call the interpreter by absolute path: `./.venv/bin/python auto_process.py ...`**

The user's shell aliases `python`→`python3`, and pyenv shims (`~/.pyenv/shims`) win over `.venv/bin`
on PATH *even after* `source .venv/bin/activate`. `which python3` still resolves to the pyenv shim, so
an "activated" env silently runs the wrong interpreter → `ModuleNotFoundError: pyloudnorm`. The direct
path is immune to both the alias and the shims. Never run `auto_process.py` as a bare command (no
shebang interpreter selection) — the shell executes it as a script and errors on `import`.

Deps live only in `auto-process/.venv` (already has everything). Setup, if ever needed:
```bash
python3 -m venv .venv
./.venv/bin/pip install pedalboard soundfile audio-offset-finder numpy pyloudnorm
```

Requires `ffmpeg` + `ffprobe` on PATH (checked at startup). There is no test suite — verify changes
by running the tool on `../songs/wild-horses/` (two `.wav`s + an `IMG_*.MOV`) and measuring the output
with `ffmpeg -af loudnorm=print_format=summary` / `volumedetect`.

## Pipeline architecture (order matters)

Everything happens in `main()`; the numbered stages (see the module docstring + inline `# ---- N:`
comments) run in this fixed order, and several correctness properties depend on the ordering:

1. **peak-normalize** each track to `--headroom-db` (rescues 32-bit-float clipping).
2. **inter-track align** (`find_track_offset` FFT cross-correlation → `align_pair` trims the late
   mic's head). The two mics arm at slightly different times; mixing at sample 0 causes slapback.
3. **per-track effect chain** (`build_chain`): **EQ preset filters first**, then compress/chorus/
   delay/reverb.
4. **LUFS-match + `--balance`**: both tracks measured (`lufs()`, BS.1770 via pyloudnorm), pulled to
   a common `WORK_LUFS`, then track2 offset by `--balance` (percent→dB is psychoacoustic,
   `10·log2(balance/100)`).
5. **mix** (sum, prevent clip).
6. **loudnorm** to `--lufs` (default −12), then `--gain` dB rides the **final encode** (post-loudnorm).
7. **video sync + mux** (`find_sync_offset`, BBC audio-offset-finder) — only when a video exists.
8. **cut + fade** (`cut_fade_filters`): `--cut-start`/`--cut-end` trim the output, `--fade` adds a
   fade in/out at head/tail (video to/from black + audio afade). Folded into the same final ffmpeg
   command as stages 6/7 (video) or the WAV encode (audio-only).

**Key ordering invariants — preserve these when editing:**
- EQ runs **before** the LUFS-match (stage 3 < stage 4), so per-track EQ boosts/cuts are
  auto-level-compensated — EQ never disturbs `--balance`. Don't move EQ after stage 4.
- `--gain` is applied at the final encode (stage 6), after loudnorm — it deliberately can push past
  the −1 dBTP ceiling and clip; that's the "make it louder than the target" escape hatch. It is now
  appended to the **same** `-af` chain as the fade filters (`cut_fade_filters`) — never emit a second
  `-af` (ffmpeg keeps only the last one, silently dropping the fades).
- **Cut times are on the raw-camera timeline, which equals the output clock.** The mux's
  `-itsoffset`/input-`-ss` has already shifted the master audio onto the camera clock, so a cut at
  time `t` is a plain output-level `-ss t` — **never subtract the sync offset** (`t - offset` is a
  double-compensation bug). Fade filter `st` values are on that same clock.
- A cut or `--fade > 0` forces a **video re-encode** (`video_encode_args` — HDR-preserving libx265
  for 10-bit sources, else libx264); with neither, the mux stays `-c:v copy` exactly as before.

## Two independent sync stages (don't conflate)

- **Inter-track** (the two mics vs each other): `--track-offset` / `--no-track-align` /
  `--max-track-offset`. Stage 2.
- **Video** (the mix vs the camera audio): `--offset` / `--no-sync` / `--min-score`. Stage 7.

Cut times (`--cut-start`/`--cut-end`, stage 8) are a **third**, separate thing — they crop the
finished output on the camera timeline; they don't align anything.

## Input resolution

Two modes, resolved at the top of `main()`:
- **Folder mode**: positional `song_dir` → `discover()` scans for exactly 2 `.wav` + ≤1 video.
  `classify_tracks()` assigns roles: filenames containing `primary`/`secondary` win; else filename
  sort (first = primary/track1).
- **Explicit mode**: `--track1`/`--track2`/`--video` override discovery; no directory needed.
  `--no-video` forces audio-only WAV even if a video is present.

Output: `<base>_master.mp4` with video, `<base>_master.wav` without, unless `-o` given.

## EQ presets

`eq-presets/*.eq.json` — JSON `{"bands": [{type, freq_hz, gain_db?, q?}]}`. `load_eq_preset()`
resolves a bare name (`track1` → `eq-presets/track1.eq.json`) or a file path, and **branches on
`type`**: `highpass`/`lowpass` are first-order and take **only** `cutoff_frequency_hz` (passing
`gain_db`/`q` to them throws); `low_shelf`/`high_shelf`/`peak` take the full trio. Shelf/peak bands at
`gain_db == 0` are skipped, so a flat template is inert.

Selected per track via `--t1-eq`/`--t2-eq`; `--no-eq` bypasses both. EQ is **tonal, not creative** —
`--dry` (which zeroes reverb/delay/chorus/compress) leaves EQ **on**.

## Conventions

- Effect knobs are **percents** (0=off, 100=full), not raw params — `build_chain` maps percent→
  plugin values (e.g. compress % → ratio + makeup gain).
- All intermediate work happens in a `tempfile.mkdtemp(prefix="autoproc_")`; `--keep-temp` retains it
  (inside `song_dir`). Tool outputs (`*_master.*`, `autoproc_*/`) are gitignored — regenerable.
- Errors exit via `sys.exit("error: ...")` with a clear message, never a traceback.
