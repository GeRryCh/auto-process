# auto_process — video + 2 tracks → synced, mastered clip

Takes two `.wav` tracks and (optionally) a video, aligns the two tracks to each other,
applies per-track effects (each a percent knob), mixes, loudness-normalizes, and — when a
video is given — waveform-syncs the mix to it and muxes, replacing the camera audio without
re-encoding the picture. **With no video the output is the mastered `.wav` only.**

Two ways to point it at inputs:

- **Folder mode** — pass a **song directory**; it discovers the (up to 1) video + 2 `.wav`
  files inside. Roles come from the filenames: the `.wav` whose name contains **`primary`**
  is the reference, the one containing **`secondary`** is scaled by `--balance` (case-insensitive,
  e.g. `primary.wav` / `secondary.wav`, or `lead_primary.wav`). If those names aren't present,
  it falls back to **filename sort** (first = primary). The run prints which rule was used.
- **Explicit mode** — name inputs directly with `--track1` / `--track2` / `--video`
  (each overrides discovery). `--track1` is always the primary/reference. No directory needed.

Video is optional in both modes: none in the folder, or `--no-video`, or explicit tracks
without `--video` → audio-only `.wav` output.

Built on the two design notes in `auto-process/`:
- effects & normalize → [pedalboard](https://github.com/spotify/pedalboard) + ffmpeg `loudnorm`
- waveform sync → [audio-offset-finder](https://github.com/adobe-research/audio-offset-finder) (BBC) cross-correlation + ffmpeg mux

## Input layout (folder mode)

```
songs/<name>/
    <anything>.MOV | .mp4      up to one video (its audio is the sync reference)
    <track A>.wav              32-bit float, mono or stereo
    <track B>.wav              32-bit float, mono or stereo
```

Exactly **two** `.wav` files must be present. The video is **optional** — 0 or 1 (`.mov
.mp4 .m4v .mkv .avi`); with 2+ videos, pick one via `--video`. In explicit mode
(`--track1`/`--track2`) no directory is needed at all.

## 1. Install the environment (one time)

**System tools** — Python 3.9+ and ffmpeg:

```bash
# macOS (Homebrew)
brew install python ffmpeg

# Debian/Ubuntu
sudo apt install python3 python3-venv ffmpeg
```

Check they're on PATH:

```bash
python3 --version     # 3.9 or newer
ffmpeg -version
```

**Python deps** — into a project-local virtual environment (keeps global Python clean):

```bash
cd <this-project>
python3 -m venv .venv
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install pedalboard soundfile audio-offset-finder numpy pyloudnorm
```

Verify:

```bash
./.venv/bin/python -c "import pedalboard, soundfile, numpy, pyloudnorm; \
from audio_offset_finder.audio_offset_finder import find_offset_between_files; print('ok')"
```

### Two ways to invoke the venv

Every command below uses the **direct path** `./.venv/bin/python` — no activation needed,
safe in scripts. Alternatively **activate** the env once and then just call `python`:

```bash
source .venv/bin/activate        # prompt shows (.venv); `python`/`pip` now = venv
python auto_process.py songs/wild-horses
deactivate                       # exit the env
```

Both run the same interpreter. Check with `which python` → should end in `.venv/bin/python`.

## 2. Run

```bash
./.venv/bin/python auto_process.py songs/wild-horses
# -> songs/wild-horses/wild-horses_master.mp4
```

Point it at any directory that follows the input layout:

```bash
./.venv/bin/python auto_process.py /path/to/any/song-dir -o /path/to/out.mp4
```

**Explicit inputs** (no directory; `--track1` = primary/reference):

```bash
# with a video -> synced .mp4
./.venv/bin/python auto_process.py \
    --track1 lead.wav --track2 harmony.wav --video clip.mov -o out.mp4

# no video -> mastered .wav only
./.venv/bin/python auto_process.py --track1 lead.wav --track2 harmony.wav --balance 80
```

Force audio-only even when a folder has a video: add `--no-video`.

## Effect knobs — everything is a percent (0 = off, 100 = full)

| flag | effect | default |
|------|--------|---------|
| `--reverb N`   | reverb wet/dry mix          | 25 |
| `--delay N`    | echo/delay mix              | 0  |
| `--chorus N`   | chorus mix                  | 0  |
| `--compress N` | compression amount (+makeup)| 30 |

Global flags hit **both** tracks. Override one track's effects with `--t1-*` / `--t2-*`
(reverb/delay/chorus/compress only — level is set separately by `--balance`, below):

```bash
# wet vocals on track 1, dry guitar on track 2
./.venv/bin/python auto_process.py songs/wild-horses \
    --t1-reverb 45 --t1-delay 20 --t2-reverb 8
```

Preview the raw mix with **no** creative effects:

```bash
./.venv/bin/python auto_process.py songs/wild-horses --dry        # reverb/delay/chorus/compress all off
./.venv/bin/python auto_process.py songs/wild-horses --dry --no-loudnorm   # also skip the -14 LUFS pass
```

## EQ presets (per track)

Each track can load its own equalizer curve from a preset file. Presets live in
`auto-process/eq-presets/` and are selected **explicitly** per track:

```bash
# track1 = solo+guitar, track2 = flute+backvocals, each with a dedicated curve
./.venv/bin/python auto_process.py songs/wild-horses \
    --t1-eq track1 --t2-eq track2
```

`--t1-eq` / `--t2-eq` take either a **bare name** resolved against `eq-presets/`
(`track1` → `eq-presets/track1.eq.json`) or a full **file path**.

Presets that ship:
- **Neutral starters** (flat, all-0 dB — edit `gain_db` per song): `template`, `track1`, `track2`.
  A shelf/peak band left at `0 dB` is a no-op.
- **Tuned starters** for the two source types here (research-derived moderate curves, ±2–5 dB):
  - `guitar-lead` — acoustic guitar + lead vocal (**primary**): mud/box cuts, 3 kHz presence boost, air.
  - `flute-backing` — flute + backing vocal (**secondary**): higher HPF + a 3 kHz **dip** that mirrors
    the primary's boost, so the lead vocal stays intelligible; breath cut, modest air.

```bash
# the two recordings in this repo
./.venv/bin/python auto_process.py songs/wild-horses \
    --t1-eq guitar-lead --t2-eq flute-backing --balance 80
```

The tuned pair is designed to be **complementary** — the secondary yields the low foundation and the
3 kHz vocal pocket to the primary. All values are conservative starting points; sweep and back off
by ear.

### Preset format

JSON, a list of bands (`eq-presets/template.eq.json` documents every type):

```json
{
  "bands": [
    { "type": "highpass",   "freq_hz": 30,    "gain_db": 0, "q": 0.707 },
    { "type": "low_shelf",  "freq_hz": 120,   "gain_db": 0, "q": 0.707 },
    { "type": "peak",       "freq_hz": 400,   "gain_db": 0, "q": 1.0 },
    { "type": "peak",       "freq_hz": 3000,  "gain_db": 0, "q": 1.0 },
    { "type": "high_shelf", "freq_hz": 10000, "gain_db": 0, "q": 0.707 }
  ]
}
```

`type` ∈ `highpass | lowpass | low_shelf | high_shelf | peak`. **Highpass/lowpass** are
first-order (6 dB/oct) and use **only** `freq_hz`; **shelves/peaks** use `freq_hz` +
`gain_db` + `q` (`q` defaults `0.707`).

Two things worth knowing:
- **EQ is tonal, not creative** — `--dry` (which zeroes reverb/delay/chorus/compress)
  leaves EQ **on**. Use `--no-eq` to bypass EQ on both tracks.
- **EQ never fights `--balance`.** The EQ runs before the LUFS-match stage, so a boost or
  cut is auto-compensated in level — you can shape tone freely without re-tuning `--balance`.

## Config files — set any knob from JSON

Typing a long knob string every run (and per song) gets old. A **config file** is a JSON
alternative to the CLI flags — modeled on the EQ presets — that sets defaults for any
processing knob. **Explicit CLI flags still win**, so a config is your baseline and the
command line is the per-run override.

```bash
# a named config in configs/ (warm.cfg.json), then override reverb just this run
./.venv/bin/python auto_process.py songs/wild-horses --config warm --reverb 10
```

**How a config is found (first match wins):**
1. `--config <path>` — a literal file path, or
2. `--config <name>` — a bare name resolved against `configs/` (`warm` → `configs/warm.cfg.json`), or
3. **auto-discovery** — a file named `autoproc.json` sitting in the song folder is loaded
   automatically in folder mode. An explicit `--config` overrides it.

Copy `configs/template.cfg.json` (every knob at its default, fully commented) as a starting point.

```json
{
  "reverb": 40,
  "balance": 80,
  "cut_start": "0:05",
  "cut_end": "0:35",
  "track1": { "eq": "guitar-lead", "compress": 45 },
  "track2": { "eq": "flute-backing" }
}
```

A config may set any of these keys (each maps to the same-named flag): global effects
`reverb delay chorus compress`, `no_eq balance dry no_loudnorm lufs gain headroom_db`,
`no_track_align track_offset max_track_offset`, `offset no_sync min_score`,
`cut_start cut_end fade`, and `suffix`. Per-track `track1` / `track2` objects take
`reverb delay chorus compress` (override the globals for that track) and `eq` (an eq-preset
**name or path**, exactly like `--t1-eq`). A top-level `name` sets the output **basename**
(`<name>_master…`), overriding the folder/track-derived name (same as `--name`; `-o` still wins).
Any `_`-prefixed key — and `name` inside a track section — is ignored, so you can annotate freely.

Two things worth knowing:
- **Booleans are one-way.** Setting `"no_eq": true` (or `dry`, `no_loudnorm`, `no_track_align`,
  `no_sync`) in a config cannot be turned back off from the CLI — same as the flags themselves.
  Leave a boolean out (or `false`) to keep it toggleable per run.
- **`--config` and `--suffix config` are unrelated.** `--config` picks *this* JSON config file;
  `--suffix config` picks the *output-name* mode (a deterministic slug of non-default knobs). A
  config file can itself set `"suffix": "sgpt"` etc.
- **`cut_start` / `cut_end`** take seconds (`10`) or a clock string (`"0:05"`, `"1:02:03"`),
  same as the flags. Unknown keys and wrong types are rejected with a clear `error:` message.

## Balance — track2 loudness relative to track1

`--gain` was a linear mix-level multiplier, but peak level ≠ perceived loudness — a track
peak-normalized the same as another can still sound twice as loud. `--balance` instead measures
each track's **integrated loudness (LUFS)** after effects, matches both to a common working
level, then applies the requested offset:

| flag | meaning |
|------|---------|
| `--balance N` | track2 loudness as **%** of track1, default `100` (equal). `80` → track2 ~20% quieter (perceptually), `50` → half as loud, `>100` → track2 louder. |

The percent → dB mapping is psychoacoustic (`10·log2(balance/100)`), so the percent tracks
how loud it *sounds*, not raw amplitude: `--balance 80` = −3.2 dB, `--balance 50` = −10 dB.

```bash
# main track (track1) up front, second track sits at 80% of its loudness
./.venv/bin/python auto_process.py songs/wild-horses --compress 40 --balance 80
```

The log prints each track's measured LUFS and the dB actually applied, e.g.:
```
track1: -22.3 LUFS -> +4.3 dB
track2: -32.5 LUFS -> +11.3 dB (-3.2 dB balance, 80%)
```

Want the loudness matching to *ride on* the compressor instead of a flat gain? Increase
`--t2-compress` (or `--t1-compress`) — heavier compression narrows that track's dynamic range
before the LUFS match, so quiet passages get pulled up without the loud passages moving as much.

## Track alignment (automatic)

The two mics are rarely armed at the exact same instant, so one `.wav` starts a few tens of
milliseconds before the other. Because nearby mics also pick up each other's bleed, mixing
them at sample 0 overlays each instrument with a slightly-delayed copy of itself — an audible
slapback/echo. Before mixing, the tool cross-correlates the two tracks (FFT), measures that
offset, and trims the head of the late track so they start together.

This runs **automatically every time** — no manual step for normal input. On `wild-horses`
it detected `+0.083s` and trimmed the late track; residual after alignment was ~3 ms.

| flag | meaning |
|------|---------|
| *(default)*           | auto-detect + align the two tracks |
| `--no-track-align`    | skip alignment (mix at sample 0 — old behavior) |
| `--track-offset SEC`  | manual offset (+ = track 2 later); skips auto-detect |
| `--max-track-offset SEC` | if the detected offset exceeds this (default `2.0`), warn and do **not** shift — guards against a bogus correlation peak |

Manual `--track-offset` is only needed if the mics were fully isolated (no shared bleed, so
the correlation peak is weak) or the true offset is larger than `--max-track-offset`.

## Cutting & fades

Trim the output to a range and add a fade in/out at each end. Cut times are read on the
**raw camera-video timeline** — the timestamps a player shows while you scrub the original
`.MOV`. Note the good take's start/end there and pass them straight in; the tool keeps the
synced master audio aligned automatically (you never adjust for the sync offset yourself).

Cut times take **either plain seconds or a `mm:ss` clock** (also `hh:mm:ss`), so you can type
what the player shows:

```bash
# keep 1:15 – 1:45 of the camera clip (== --cut-start 75 --cut-end 105), default 0.75 s fades
./.venv/bin/python auto_process.py songs/wild-horses \
    --t1-eq guitar-lead --t2-eq flute-backing --cut-start 1:15 --cut-end 1:45
```

| flag | meaning |
|------|---------|
| `--cut-start TIME` | trim the output start, as seconds or `[hh:]mm:ss` (camera-video timeline; audio-only: master-audio timeline) |
| `--cut-end TIME`   | trim the output end, same units/timeline |
| `--fade SEC`       | fade in/out duration at head/tail (video to/from black + audio). Default **0.75 s when cutting**, otherwise off; `0` = off |

- Either cut bound may be given alone (`--cut-start` trims only the head, `--cut-end` only the tail).
- **A cut or a fade re-encodes the video** (a video fade can't stream-copy). The encode preserves
  the source look — a 10-bit HLG/HDR iPhone clip stays HEVC/HDR; other sources → 8-bit H.264.
  With **no cut and no `--fade`** the picture is stream-copied exactly as before (fast, lossless).
- **Audio-only mode** (`--no-video`) honors the same flags: the mastered `.wav` is trimmed and
  faded, with times on the master-audio timeline.
- **Loudness is measured on the cut region, not the whole song.** When you cut, the kept audio is
  carved out *first* and then loudness-normalized (two-pass linear) to the `--lufs` target — so a
  clip's level is set by its own content, independent of the rest of the take. A loud chorus lands
  at target; a quiet intro correctly sits lower. Peak-limited passages (sparse, high-transient
  material) can't reach the target without exceeding the −1 dBTP true-peak ceiling, so they stop a
  couple dB short — that's a physical limit, not the tool leaving level on the table. Push harder
  with heavier `--compress` (tames peaks so the average can rise) or a flat `--gain`.

## Other flags

| flag | meaning |
|------|---------|
| `--track1 FILE`     | primary/reference track (overrides folder discovery) |
| `--track2 FILE`     | secondary track, scaled by `--balance` (overrides discovery) |
| `--video FILE`      | video to sync+mux against (overrides discovery) |
| `--no-video`        | force audio-only WAV output even if a video is present |
| `-o, --out FILE`    | output path (default `<base>_master.mp4` with video, `<base>_master.wav` without) |
| `--t1-eq NAME|FILE` | EQ preset for track 1 (name in `eq-presets/` or a file path); tonal, unaffected by `--dry` |
| `--t2-eq NAME|FILE` | EQ preset for track 2 |
| `--no-eq`           | bypass EQ on both tracks even if `--t1-eq`/`--t2-eq` are given |
| `--dry`             | disable all creative effects on both tracks (EQ stays on; level-normalize + loudnorm still run) |
| `--no-loudnorm`     | skip the -14 LUFS loudness pass (keep the raw mix level) |
| `--lufs N`          | loudness target, default `-14` (the streaming/Instagram normalization target; use `-12` for a hotter master) |
| `--gain N`          | output gain in **dB** on the final master, after loudnorm (0 = unchanged; + pushes above the −14 target, may clip) |
| `--headroom-db N`   | pre-effect peak-normalize target, default `-3` (rescues 32-bit float clipping) |
| `--offset SEC`      | manual video-sync offset (+ delays audio); skips auto-detect |
| `--no-sync`         | mux at zero offset |
| `--min-score N`     | warn if auto-sync confidence below this (default 8) |
| `--cut-start TIME`  | trim output start, as seconds or `[hh:]mm:ss` (camera-video timeline; audio-only: master-audio timeline) |
| `--cut-end TIME`    | trim output end, same units/timeline |
| `--fade SEC`        | fade in/out at head/tail (video black + audio); default `0.75` when cutting, else off; `0` = off. A cut/fade re-encodes the video |
| `--keep-temp`       | keep intermediate wavs |

> `--offset` / `--no-sync` are the **video** sync (mix vs camera). `--track-offset` /
> `--no-track-align` are the **inter-track** sync (the two mics vs each other). Different stages.

See all options: `./.venv/bin/python auto_process.py --help`

## Sync notes

Auto-detect returns a `standard_score`; **> 8** is a confident match. On `wild-horses`
it found the mic started ~35 s before the camera (`offset -34.960s`, score 10.9), trimmed
the master to match, and the muxed result verifies at **0.000 s residual**. If a clip ever
mis-syncs, re-run with a manual `--offset`.
