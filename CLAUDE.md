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
5. **mix** (sum, prevent clip) → `master_wav`.
6. **video sync** (`find_sync_offset`, BBC audio-offset-finder) — only when a video exists. Runs on
   the **pre-loudnorm** mix (cross-correlation is level-independent) so the cut can be taken on the
   camera clock *before* loudnorm.
7. **cut + loudnorm** (order matters): when cutting, `slice_pad` carves the kept region out of the
   mix on its OWN clock (camera `t` → master `t − offset`, both offset signs), THEN `loudnorm_wav`
   normalizes **just that region** — two-pass linear for cuts (`two_pass=cutting`), single-pass
   dynamic for the full master. `--gain` dB then rides the final encode (post-loudnorm).
8. **final encode + fade** (`fade_af_vf`): fades on the OUTPUT clock (output starts at 0 → fade-in
   `st=0`, fade-out `st=out_dur−fade`). Cutting: audio is pre-cut (starts 0), video is frame-accurate
   **input**-seek (`-ss eff_start -i video … -t out_dur`), both aligned from 0. No cut: full master
   positioned onto the camera clock by `-itsoffset offset` (≥0) / input `-ss -offset` (<0), `-c:v copy`.

**Key ordering invariants — preserve these when editing:**
- EQ runs **before** the LUFS-match (stage 3 < stage 4), so per-track EQ boosts/cuts are
  auto-level-compensated — EQ never disturbs `--balance`. Don't move EQ after stage 4.
- **loudnorm runs AFTER the cut** (stage 7), on the kept region only, so a clip's loudness is set by
  its own content — not the whole take. Don't move loudnorm before the cut (that was the old bug: a
  quiet section came out several dB under target). Cuts use **two-pass linear** to hit the number;
  peak-limited passages still cap at the −1 dBTP ceiling (a physical limit, documented in README).
- `--gain` is applied at the final encode (stage 8), after loudnorm — it deliberately can push past
  the −1 dBTP ceiling and clip; that's the "make it louder than the target" escape hatch. It is
  appended to the **same** `-af` chain as the fade filters (`fade_af_vf`) — never emit a second
  `-af` (ffmpeg keeps only the last one, silently dropping the fades).
- **Cut times are on the raw-camera timeline; camera `t` maps to master `t − offset`.** The audio is
  pre-cut from the mix on that mapping (both offset signs) and the video is input-seeked to the same
  `eff_start`, so both output streams start at 0 and stay aligned — **never** feed a cut back through
  the offset a second time (double-compensation bug).
- A cut or `--fade > 0` forces a **video re-encode** (`video_encode_args` — HDR-preserving libx265
  for 10-bit sources, else libx264); with neither, the mux stays `-c:v copy` exactly as before.

## Two independent sync stages (don't conflate)

- **Inter-track** (the two mics vs each other): `--track-offset` / `--no-track-align` /
  `--max-track-offset`. Stage 2.
- **Video** (the mix vs the camera audio): `--offset` / `--no-sync` / `--min-score`. Stage 6.

Cut times (`--cut-start`/`--cut-end`, stages 7–8) are a **third**, separate thing — they crop the
finished output on the camera timeline; they don't align anything.

## Input resolution

Two modes, resolved at the top of `main()`:
- **Folder mode**: positional `song_dir` → `discover()` scans for exactly 2 `.wav` + ≤1 video.
  `classify_tracks()` assigns roles: filenames containing `primary`/`secondary` win; else filename
  sort (first = primary/track1).
- **Explicit mode**: `--track1`/`--track2`/`--video` override discovery; no directory needed.
  `--no-video` forces audio-only WAV even if a video is present.

Output: `<base>_master[_<suffix>].mp4` with video, `<base>_master[_<suffix>].wav` without,
unless `-o`/`--out` gives an exact path (which may overwrite). `--suffix` controls the
`<suffix>`: `config` (default) is a deterministic slug of non-default knobs (`rev40-bal80`,
no API call), `sgpt` asks the `sgpt` CLI for a name (silently falls back to `config` if
`sgpt`/network is unavailable), `none` drops the suffix. A run with all-default knobs gets
no suffix either way. Regardless of `--suffix`, `unique_path()` appends `-2`, `-3`, … if the
target already exists — **auto-named output is never overwritten**, only `-o` can clobber.

## EQ presets

`eq-presets/*.eq.json` — JSON `{"bands": [{type, freq_hz, gain_db?, q?}]}`. `load_eq_preset()`
resolves a bare name (`track1` → `eq-presets/track1.eq.json`) or a file path, and **branches on
`type`**: `highpass`/`lowpass` are first-order and take **only** `cutoff_frequency_hz` (passing
`gain_db`/`q` to them throws); `low_shelf`/`high_shelf`/`peak` take the full trio. Shelf/peak bands at
`gain_db == 0` are skipped, so a flat template is inert.

Selected per track via a config's `track1`/`track2` `eq` key (config-only, no CLI flag);
`--no-eq` bypasses both. EQ is **tonal, not creative** —
`--dry` (which zeroes reverb/delay/chorus/compress) leaves EQ **on**.

## Config files (`--config`)

`configs/*.cfg.json` — JSON that sets **argparse defaults** for any processing knob, the CLI-flag
alternative modeled on EQ presets. `resolve_config_path()` resolves a bare name (`warm` →
`configs/warm.cfg.json`) or a path; `load_config()` validates and returns a `{dest: value}` dict.
`load_config` **ignores any `_`-prefixed key** (top level and inside track sections). A **top-level
`name`** maps to the `--name` dest (output basename, `<base>_master…`, overriding the folder/track
default; `-o` still wins); a `name` **inside a track section** is ignored annotation.

- **Precedence = explicit CLI flag > config > built-in default**, done by a **double parse**:
  `main()` parses once (pass 1) only to learn `--config`/`song_dir`, resolves the config, calls
  `ap.set_defaults(**load_config(...))`, then **parses a second time** (pass 2) so config values
  are the new defaults and any flag actually passed on the CLI overrides them. Don't collapse this
  into a `parse_known_args()` pre-parser — `song_dir` is **positional**, so a partial pre-parser
  mis-binds it (e.g. `--track1 a.wav` gets `a.wav` swallowed as `song_dir`). The full grammar,
  parsed twice, binds correctly; all `type=` callables are pure so re-parsing is safe.
- **Auto-discovery**: in folder mode, `<song_dir>/autoproc.json` is loaded automatically (the
  `CONFIG_AUTONAME` constant). Explicit `--config` wins over it. `discover()` never sees this file
  (it only globs `.wav`/video extensions).
- **Timecodes convert inside `load_config`**, not via argparse: `cut_start`/`cut_end` strings go
  through `parse_timecode` there, catching `ArgumentTypeError` → `sys.exit`. **Never** put a raw
  timecode string into `set_defaults` — argparse would run `type=parse_timecode` on the string
  default and blame `--cut-start` in the error, not the config file.
- **One-way booleans**: config `no_eq/dry/no_loudnorm/no_track_align/no_sync: true` become the flag
  default `True`; the CLI can't turn them back off (accepted — matches how the flags behave).
- **Excluded keys** (rejected, protects against typos): input/output paths (`song_dir`,
  `track1/track2/video` file paths, `out`, `no_video`), `keep_temp`, `config`. Config's `track1`/
  `track2` are **effect sections** (`reverb/delay/chorus/compress/eq`), NOT the track *file paths*.
- `config_slug` needs no change: config-set values differ from built-in defaults, so the output
  suffix reflects them automatically. `--config` (which JSON file) is orthogonal to `--suffix
  config` (output-naming mode).

## Conventions

- Effect knobs are **percents** (0=off, 100=full), not raw params — `build_chain` maps percent→
  plugin values (e.g. compress % → ratio + makeup gain).
- All intermediate work happens in a `tempfile.mkdtemp(prefix="autoproc_")`; `--keep-temp` retains it
  (inside `song_dir`). Tool outputs (`*_master.*`, `autoproc_*/`) are gitignored — regenerable.
- Errors exit via `sys.exit("error: ...")` with a clear message, never a traceback.
