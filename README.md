# auto_process — video + 2 tracks → synced, mastered clip

Takes a **song directory** holding one video and two `.wav` tracks, aligns the two tracks
to each other, applies per-track effects (each a percent knob), mixes, loudness-normalizes,
waveform-syncs the mix to the video, and muxes — replacing the camera audio without
re-encoding the picture.

The tool is **file-agnostic**: it discovers whatever 1 video + 2 `.wav` files are in the
directory. No filenames are hardcoded. Track 1 / Track 2 = the two `.wav` files **sorted
by filename**.

Built on the two design notes in `auto-process/`:
- effects & normalize → [pedalboard](https://github.com/spotify/pedalboard) + ffmpeg `loudnorm`
- waveform sync → [audio-offset-finder](https://github.com/adobe-research/audio-offset-finder) (BBC) cross-correlation + ffmpeg mux

## Input layout (promised, always)

```
songs/<name>/
    <anything>.MOV | .mp4      one video (its audio is the sync reference)
    <track A>.wav              32-bit float, mono or stereo
    <track B>.wav              32-bit float, mono or stereo
```

Exactly **one** video (`.mov .mp4 .m4v .mkv .avi`) and **exactly two** `.wav` files must be
present, or the tool exits with an error.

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
./.venv/bin/pip install pedalboard soundfile audio-offset-finder numpy
```

Verify:

```bash
./.venv/bin/python -c "import pedalboard, soundfile, numpy; \
from audio_offset_finder.audio_offset_finder import find_offset_between_files; print('ok')"
```

## 2. Run

```bash
./.venv/bin/python auto_process.py songs/wild-horses
# -> songs/wild-horses/wild-horses_master.mp4
```

Point it at any directory that follows the input layout:

```bash
./.venv/bin/python auto_process.py /path/to/any/song-dir -o /path/to/out.mp4
```

## Effect knobs — everything is a percent (0 = off, 100 = full)

| flag | effect | default |
|------|--------|---------|
| `--reverb N`   | reverb wet/dry mix          | 25 |
| `--delay N`    | echo/delay mix              | 0  |
| `--chorus N`   | chorus mix                  | 0  |
| `--compress N` | compression amount (+makeup)| 30 |
| `--gain N`     | track level in the mix      | 100 |

Global flags hit **both** tracks. Override one track with `--t1-*` / `--t2-*`:

```bash
# wet vocals on track 1, dry guitar on track 2, guitar quieter
./.venv/bin/python auto_process.py songs/wild-horses \
    --t1-reverb 45 --t1-delay 20 \
    --t2-reverb 8  --t2-gain 80
```

Preview the raw mix with **no** creative effects:

```bash
./.venv/bin/python auto_process.py songs/wild-horses --dry        # reverb/delay/chorus/compress all off
./.venv/bin/python auto_process.py songs/wild-horses --dry --no-loudnorm   # also skip the -14 LUFS pass
```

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

## Other flags

| flag | meaning |
|------|---------|
| `-o, --out FILE`    | output path (default `<dir>/<dir>_master.mp4`) |
| `--dry`             | disable all creative effects on both tracks (level-normalize + loudnorm still run) |
| `--no-loudnorm`     | skip the -14 LUFS loudness pass (keep the raw mix level) |
| `--lufs N`          | loudness target, default `-14` (Instagram/streaming) |
| `--headroom-db N`   | pre-effect peak-normalize target, default `-3` (rescues 32-bit float clipping) |
| `--offset SEC`      | manual video-sync offset (+ delays audio); skips auto-detect |
| `--no-sync`         | mux at zero offset |
| `--min-score N`     | warn if auto-sync confidence below this (default 8) |
| `--keep-temp`       | keep intermediate wavs |

> `--offset` / `--no-sync` are the **video** sync (mix vs camera). `--track-offset` /
> `--no-track-align` are the **inter-track** sync (the two mics vs each other). Different stages.

See all options: `./.venv/bin/python auto_process.py --help`

## Sync notes

Auto-detect returns a `standard_score`; **> 8** is a confident match. On `wild-horses`
it found the mic started ~35 s before the camera (`offset -34.960s`, score 10.9), trimmed
the master to match, and the muxed result verifies at **0.000 s residual**. If a clip ever
mis-syncs, re-run with a manual `--offset`.
