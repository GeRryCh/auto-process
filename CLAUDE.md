# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A CLI that turns **N audio tracks (≥2) + (optionally) a video** into
one synced, mastered clip for Instagram. Multiple mics of the same live performance are aligned to a
designated **primary** track, effected, LUFS-matched, mixed, loudness-normalized, then (if a video is
given) waveform-synced to the camera and muxed. No video → the mastered `.wav` is the output. Track
files and per-track knobs come **only** from a JSON config's `tracks[]` array + folder discovery —
there are no per-track CLI flags.

The code is a package under `src/autoproc/`; `auto_process.py` at the repo root is a **thin shim**
that puts `src/` on the path and calls `autoproc.cli:main`, so the documented invocation below still
works verbatim. `pip install -e .` (see `pyproject.toml`) also exposes an `auto-process` console script.

### Module layout — split by cohesion, not a strict audio/video line

| file | holds |
|------|-------|
| `src/autoproc/paths.py`   | repo-root-anchored `EQ_PRESET_DIR` / `CONFIG_DIR` / `CONFIG_AUTONAME` (presets + configs live at the **repo root**, not beside the package — the anchor walks 3 dirs up from `paths.py`). |
| `src/autoproc/dsp.py`     | pure-numpy/pedalboard DSP: `peak_normalize`, `lufs`, `find_track_offset`, `align_tracks`, `load_eq_preset`, `build_chain`, `apply_exciter`, `apply_autotune` (+ `note_to_pc`/`scale_pcs`/`_SCALES` for vocal pitch-correction, via librosa.pyin + psola), `to_stereo`, `slice_pad`. Nothing shells out. |
| `src/autoproc/media.py`   | ffmpeg/ffprobe glue + waveform sync: `run`, `make_proxy`, `media_duration`, `video_encode_args`, `loudnorm_wav`, `fade_af_vf`, `find_sync_offset`. |
| `src/autoproc/config.py`  | JSON processing-config parsing + `parse_timecode` (the `CONFIG_*` key sets, `load_config`, `_cfg_*`). |
| `src/autoproc/tracks.py`  | folder discovery + track binding: `discover`, `is_own_output`, `bind_tracks`, the `VIDEO_EXTS`/`OUTPUT_*` consts. |
| `src/autoproc/naming.py`  | output-name slugs + never-overwrite path: `config_slug`, `sgpt_slug`, `unique_path`. |
| `src/autoproc/cli.py`     | argparse + `main()` — the ordered pipeline orchestrator, plus the big pipeline docstring. **The "order matters" invariants all live here**; keep them together. |

## Running it — venv invocation is the sharp edge

**Always call the interpreter by absolute path: `./.venv/bin/python auto_process.py ...`**

The user's shell aliases `python`→`python3`, and pyenv shims (`~/.pyenv/shims`) win over `.venv/bin`
on PATH *even after* `source .venv/bin/activate`. `which python3` still resolves to the pyenv shim, so
an "activated" env silently runs the wrong interpreter → `ModuleNotFoundError: pyloudnorm`. The direct
path is immune to both the alias and the shims. Never run `auto_process.py` as a bare command (no
shebang interpreter selection) — the shell executes it as a script and errors on `import`.

The shim keeps `auto_process.py` runnable without any install (it injects `src/` onto the path). It's
still **not** a bare command — the shell would run it without selecting the venv interpreter and error
on `import`. Deps live only in `auto-process/.venv` (already has everything). Setup, if ever needed:
```bash
python3 -m venv .venv
./.venv/bin/pip install -e .     # reads pyproject.toml (deps + the `auto-process` entry point)
```

Requires `ffmpeg` + `ffprobe` on PATH (checked at startup). There is no test suite — verify changes
by running the tool on `../songs/wild-horses/` (two `.wav`s + an `IMG_*.MOV`) and measuring the output
with `ffmpeg -af loudnorm=print_format=summary` / `volumedetect`.

**When test-running, always pass `--no-video`** — audio-only WAV output skips the video re-encode/mux
(much faster) and the mastered `.wav` is all you need to measure loudness/spectrum. Only include the
video when the change touches video sync/cut/fade/mux itself.

## Pipeline architecture (order matters)

Everything happens in `main()` (in `src/autoproc/cli.py`); the numbered stages (see that module's
docstring + inline `# ---- N:` comments) run in this fixed order, and several correctness properties
depend on the ordering:

1. **peak-normalize** each track to `--headroom-db` (rescues 32-bit-float clipping).
2. **inter-track align** (`align_tracks`: per non-primary track `find_track_offset` FFT
   cross-correlation vs the **primary**, then a common head-trim so all start together; reduces to
   the old two-track trim for N=2). The mics arm at slightly different times; mixing at sample 0
   causes slapback.
3. **per-track effect chain**: **`apply_autotune` first** (if the track has an `autotune` spec:
   slight vocal pitch-correction, librosa.pyin F0 → snap to the nearest in-scale note → blend by
   `strength` → psola/Praat PSOLA resynthesis; runs on the raw aligned track, no added latency),
   then (`build_chain`) **EQ preset filters**, then compress/chorus/
   delay/reverb, then (if the track's `exciter` knob > 0) `apply_exciter` as a **parallel** tail.
   These are the **per-track** knobs only (`knob(spec, name)`, absent → 0). They do
   **not** inherit the global flags — the globals are a separate master-bus stage (6b).
4. **LUFS-match + per-track `balance`**: every track measured (`lufs()`, BS.1770 via pyloudnorm),
   pulled to a common `WORK_LUFS`; the primary stays there, each non-primary is offset by its own
   `balance` (percent of the primary's loudness; percent→dB is psychoacoustic, `10·log2(balance/100)`).
5. **mix** (sum, prevent clip) → `master_wav`.
6. **video sync** (`find_sync_offset`, BBC audio-offset-finder) — only when a video exists. Runs on
   the **pre-loudnorm** mix (cross-correlation is level-independent) so the cut can be taken on the
   camera clock *before* loudnorm.
6b. **global master-bus FX** (`build_chain(args.reverb, args.delay, args.chorus, args.compress)`,
   then global `apply_exciter(args.exciter)`): the global creative knobs applied **once** to the
   mixed sum — a real bus stage, not a per-track default. Runs on the already-carved region (stage
   7's `slice_pad` output when cutting), i.e. **after** the cut and **after** video sync (stage 6),
   so time-based FX (delay/reverb) can't smear the cross-correlation offset; **before** loudnorm so
   the target lands on the fully-effected clip. The exciter runs **after** the creative chain (so it
   excites the fully-effected sum). `--dry` zeroes all five. Skipped (no re-write) when every global
   knob **and** the exciter are 0.
7. **cut + loudnorm** (order matters): when cutting, `slice_pad` carves the kept region out of the
   mix on its OWN clock (camera `t` → master `t − offset`, both offset signs), the global bus FX
   (6b) is applied to that region, THEN `loudnorm_wav` normalizes **just that region** — two-pass
   linear for cuts (`two_pass=cutting`), single-pass dynamic for the full master. `--gain` dB then
   rides the final encode (post-loudnorm).
8. **final encode + fade** (`fade_af_vf`): fades on the OUTPUT clock (output starts at 0 → fade-in
   `st=0`, fade-out `st=out_dur−fade`). Cutting: audio is pre-cut (starts 0), video is frame-accurate
   **input**-seek (`-ss eff_start -i video … -t out_dur`), both aligned from 0. No cut: full master
   positioned onto the camera clock by `-itsoffset offset` (≥0) / input `-ss -offset` (<0), `-c:v copy`.

**Key ordering invariants — preserve these when editing:**
- EQ runs **before** the LUFS-match (stage 3 < stage 4), so per-track EQ boosts/cuts are
  auto-level-compensated — EQ never disturbs a track's `balance`. Don't move EQ after stage 4.
- **loudnorm runs AFTER the cut** (stage 7), on the kept region only, so a clip's loudness is set by
  its own content — not the whole take. Don't move loudnorm before the cut (that was the old bug: a
  quiet section came out several dB under target). Cuts use **two-pass linear** to hit the number;
  peak-limited passages still cap at the −1 dBTP ceiling (a physical limit, documented in README).
- **Global bus FX (6b) runs AFTER video sync, never before.** Global `delay`/`reverb` time-shift and
  smear the mix; running them before `find_sync_offset` (stage 6) would corrupt the camera offset.
  Keep 6b after sync and after the cut, before loudnorm. Don't fold the globals back into the
  per-track chain (stage 3) — that was the pre-line-9 shape where globals were per-track defaults.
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

- **Inter-track** (each mic vs the primary): `--track-offset` (2-track runs only) / `--no-track-align` /
  `--max-track-offset`. Stage 2.
- **Video** (the mix vs the camera audio): `--offset` / `--no-sync` / `--min-score`. Stage 6.

Cut times (`--cut-start`/`--cut-end`, stages 7–8) are a **third**, separate thing — they crop the
finished output on the camera timeline; they don't align anything.

## Input resolution

`bind_tracks(cfg_tracks, wavs_d, song_dir, cfg_path)` resolves the ordered track list + the
single primary, from folder discovery (`discover()` scans for `.wav`s + ≤1 video) and the config's
`tracks[]`:
- A `tracks[]` entry with **`name`** claims a file: absolute path → basename match among discovered
  wavs (append `.wav` if extensionless) → relative to `song_dir` → relative to the config's dir. A
  matched discovered wav is removed from the positional pool; two entries → same file is an error.
- Entries **without** `name` bind, in array order, to the remaining sorted wavs (too few → error).
- **Leftover** discovered wavs become default (empty-spec) tracks — a zero-config folder just
  processes every wav on the globals; a folder with more wavs than config entries keeps the extras.
- **Order/numbering** (1-based, `tr["idx"]`, used in prints + slug): config-array order first, then
  leftover wavs sorted. No filename primary/secondary sniffing anymore.
- **Primary**: exactly one; `"primary": true` marks it, else the first bound track. >1 → error.
  `balance` on the primary → error (it's percent of the primary's own loudness).
- **song_dir optional** when every entry has a resolvable `name`; ≥2 tracks must result.
- Bound tracks are dicts `{"idx", "path", "spec", "primary"}`, enriched with `"audio"` (stage 1)
  and `"wet"` (stage 2) as the pipeline runs.

`--track-offset` is guarded to **exactly-2-track** runs (errors otherwise). `--video` still overrides
video discovery; `--no-video` forces audio-only WAV.

Output: `<base>_master[_<suffix>].mp4` with video, `<base>_master[_<suffix>].wav` without,
unless `-o`/`--out` gives an exact path (which may overwrite). `<base>` = folder name (folder mode)
or the **primary** track's stem (no song_dir); `--name`/config `name` override. `--suffix` controls
the `<suffix>`: `config` (default) is a deterministic slug of non-default knobs (per-track tokens
keyed by index, `t1rev12-t2bal90`, no API call), `sgpt` asks the `sgpt` CLI for a name (silently
falls back to `config` if `sgpt`/network is unavailable), `none` drops the suffix. A run with
all-default knobs gets no suffix either way. Regardless of `--suffix`, `unique_path()` appends `-2`,
`-3`, … if the target already exists — **auto-named output is never overwritten**, only `-o` can clobber.

## EQ presets

`eq-presets/*.eq.json` — JSON `{"bands": [{type, freq_hz, gain_db?, q?}]}`. `load_eq_preset()`
resolves a bare name (`track1` → `eq-presets/track1.eq.json`) or a file path, and **branches on
`type`**: `highpass`/`lowpass` are first-order and take **only** `cutoff_frequency_hz` (passing
`gain_db`/`q` to them throws); `low_shelf`/`high_shelf`/`peak` take the full trio. Shelf/peak bands at
`gain_db == 0` are skipped, so a flat template is inert.

Selected per track via a config `tracks[]` entry's `eq` key (config-only, no CLI flag);
`--no-eq` bypasses every track. EQ is **tonal, not creative** —
`--dry` (which zeroes reverb/delay/chorus/compress) leaves EQ **on**.

## Vocal auto-pitch-correction (`autotune`)

A per-track config knob for **slight** vocal pitch-correction — a config-only object, no CLI knob
(only the global `--no-autotune` bypass). `apply_autotune(audio, sr, key, scale, strength, speed)`
in `dsp.py`: `librosa.pyin` tracks F0, each voiced frame snaps to the nearest note of `key`+`scale`
(pitch classes from `scale_pcs`), the correction is **blended** `corrected = f0 + strength·(target −
f0)` in semitone/log space, and psola (Praat PSOLA via `praat-parselmouth`) resynthesizes the shifted
pitch. **`strength` (0..1) is the "slight" lever** — 0.5 pulls each note halfway to pitch (subtle,
natural); 1.0 is full snap. `speed` (0..1) is the retune glide (1 = instant, lower = the pitch slides
into the corrected note over an EMA over the note target); it's secondary — leave at 1.0 unless note
transitions sound choppy. Mono is corrected directly, stereo per channel (preserves L/R).

- Runs at the **head of stage 3** (per-track chain), **before** EQ/creative FX and **before** the
  LUFS-match (stage 4), so any level change from resynthesis is auto-absorbed and can't disturb
  `balance` — same property EQ has. Praat PSOLA preserves the time axis (cross-correlating the
  autotuned vs raw primary confirms **lag ≈ 0**, ≤~9 samples), so a track head-aligned at stage 2
  stays aligned and the multi-mic mix doesn't comb-filter; output is also **pinned to the input
  length** (pad/truncate) so the per-track mix-length contract holds.
- **Corrective, not creative**: **not** gated by `--dry` (like EQ). `--no-autotune` bypasses it on
  every track. **Presence** of the knob is the on-switch — never run identity resynthesis on a track
  the user didn't ask to tune (PSOLA overlap-add is not transparent).
- Scales in `_SCALES` (dsp.py): `major`, `minor` (natural), `harmonic_minor`, `major_pentatonic`,
  `minor_pentatonic`, `chromatic`. `key` accepts sharps or flats (`C#`/`Db`, case-insensitive).
- pyin can mis-track on heavy **inter-mic bleed**; if it wobbles, the drop-in replacement for the
  pyin step is `torchcrepe` (CREPE). Deps `librosa` + `psola` (pulls `praat-parselmouth`, GPLv3) are
  in `pyproject.toml`. Iterate `strength`/`speed` on a **short sliced WAV** — pyin+psola run on the
  full pre-cut track and are slow.

## Config files (`--config`)

`configs/*.cfg.json` — JSON that sets **argparse defaults** for global knobs **and** carries the
`tracks[]` array. `resolve_config_path()` resolves a bare name (`warm` → `configs/warm.cfg.json`) or
a path; `load_config()` validates and returns a **tuple `(defaults {dest: value}, tracks [spec])`** —
the global knobs go to `ap.set_defaults()`, the tracks list flows straight to `bind_tracks` (it never
enters argparse). `load_config` **ignores any `_`-prefixed key**. A **top-level `name`** maps to the
`--name` dest (output basename, `<base>_master…`, overriding the folder/track default; `-o` still wins).
Per-track validation is `_cfg_track()`: keys `name`/`primary`/`sync`/`balance`/`reverb`/`delay`/`chorus`/
`compress`/`exciter`/`exciter_hz`/`eq`/`autotune`, only those present are kept in the spec. `autotune`
is the one **object-valued** knob (all others are float/str/bool): `_cfg_autotune()` validates
`{key, scale, strength?, speed?}` — `key` a note name, `scale` in `_SCALES`, strength/speed floats in
`[0,1]` (defaults 0.5 / 1.0). Its **presence** (not a nonzero amount) turns correction on, because
identity PSOLA resynthesis is not transparent — an absent knob must skip psola entirely.

- **Old-schema migration errors**: a top-level `balance` or a `track1`/`track2` section is a hard
  `sys.exit` pointing at the new `tracks[]` schema (they were the pre-multitrack shape).
- **Precedence = explicit CLI flag > config > built-in default** (for globals), done by a **double
  parse**: `main()` parses once (pass 1) only to learn `--config`/`song_dir`, resolves the config,
  calls `ap.set_defaults(**defaults)`, then **parses a second time** (pass 2) so config values are
  the new defaults and any flag actually passed on the CLI overrides them. Don't collapse this into a
  `parse_known_args()` pre-parser — `song_dir` is **positional**, so a partial pre-parser mis-binds it.
  The full grammar, parsed twice, binds correctly; all `type=` callables are pure so re-parsing is safe.
  Per-track knobs have **no CLI flag** and are **independent** of the globals: `knob(spec, name)`
  reads a track's own `reverb`/`delay`/`chorus`/`compress` (absent → 0, no inheritance). The global
  flags do **not** set a track's channel effect — they feed the master-bus stage (6b) instead. So a
  global flag and a per-track knob stack (channel FX + bus FX), they don't override each other.
- **Auto-discovery**: in folder mode, `<song_dir>/autoproc.json` is loaded automatically (the
  `CONFIG_AUTONAME` constant). Explicit `--config` wins over it. `discover()` never sees this file
  (it only globs `.wav`/video extensions).
- **Timecodes convert inside `load_config`**, not via argparse: `cut_start`/`cut_end` strings go
  through `parse_timecode` there, catching `ArgumentTypeError` → `sys.exit`. **Never** put a raw
  timecode string into `set_defaults` — argparse would run `type=parse_timecode` on the string
  default and blame `--cut-start` in the error, not the config file.
- **One-way booleans**: config `no_eq/dry/no_loudnorm/no_track_align/no_sync: true` become the flag
  default `True`; the CLI can't turn them back off (accepted — matches how the flags behave).
- **Excluded keys** (rejected, protects against typos): output/video paths (`song_dir`, `video`,
  `out`, `no_video`), `keep_temp`, `config`. Track **file paths** live inside `tracks[].name`, not
  as top-level keys.
- `config_slug(args, tracks)` takes the bound track list: per-track tokens are keyed by 1-based
  index (`t2bal90`, `t1eq-guitar-lead`) from each spec. Config-set globals differ from built-in
  defaults so they show up automatically. `--config` (which JSON file) is orthogonal to `--suffix
  config` (output-naming mode).

## Conventions

- Effect knobs are **percents** (0=off, 100=full), not raw params — `build_chain` maps percent→
  plugin values (e.g. compress % → ratio + makeup gain).
- **Exciter is a parallel harmonic generator, not an EQ.** `apply_exciter` highpasses a copy (@3 kHz),
  tanh-saturates it to *manufacture* new high harmonics, re-highpasses, and blends back (percent →
  drive + wet mix). A shelf EQ can only lift energy the mic captured; the exciter creates top-end from
  midrange content, so it's the lever for a dark source (off-axis/under-fabric lav mics) that recorded
  almost nothing above ~5 kHz. It is **not** in `build_chain` (that's a serial chain) — it runs as a
  separate tail per track (stage 3) and on the bus (stage 6b, after the creative FX). `exciter` is a
  per-track `tracks[]` knob **and** a global `--exciter` flag; both stack (channel + bus), like the
  other creative knobs. `--dry` disables it (unlike EQ). **Measure highs with FFT band sums (numpy
  `rfft`, hann window, energy per band), never biquad `highpass,lowpass` band filters** — the biquads'
  12 dB/oct skirts bleed himid (2–5 kHz) into the "air" band (8–16 kHz) and swamp real HF changes (a
  +5 dB shelf then reads as ~+1 dB, falsely "EQ does nothing"). Use rfft band energy for any
  before/after HF comparison; write scratch renders **outside** `song_dir` (or they get discovered as
  input tracks on the next run — only `*_master.*` names are excluded by `is_own_output`).
- All intermediate work happens in a `tempfile.mkdtemp(prefix="autoproc_")`; `--keep-temp` retains it
  (inside `song_dir`). Tool outputs (`*_master.*`, `autoproc_*/`) are gitignored — regenerable.
- Errors exit via `sys.exit("error: ...")` with a clear message, never a traceback.
