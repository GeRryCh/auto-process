# Parameters reference

Every knob `auto_process.py` accepts, with its type, valid span, default, and what the
span *does*. Three surfaces set these: **CLI flags**, a **`--config` JSON** (globals +
top-level keys), and per-entry **`tracks[]`** objects. Precedence: **explicit CLI flag >
config > built-in default** for globals. Global effect knobs and the per-track `tracks[]`
knobs are **independent**, not override: a global effect is a **master-bus** stage on the
mixed sum (applied after every per-track effect + the cut, before loudnorm); a `tracks[]`
knob adds that effect on that one track's channel. They stack — they don't replace each other.

Effect knobs are **percents** (`0` = effect off/omitted, `100` = full) — not raw plugin
params; `build_chain` maps percent → plugin values (last column below).

## Global effect knobs (master-bus stage)

| CLI flag | config key / `tracks[]` key | type | span | default | percent → plugin |
|----------|-----------------------------|------|------|---------|------------------|
| `--reverb N`   | `reverb`   | float % | 0–100 | `0` | `Reverb` wet_level = N/100, dry = 1−N/100 (room_size 0.6, damping 0.4 fixed) |
| `--delay N`    | `delay`    | float % | 0–100 | `0` | `Delay` mix = N/100 (delay 0.28 s, feedback 0.35 fixed) |
| `--chorus N`   | `chorus`   | float % | 0–100 | `0` | `Chorus` mix = N/100 (rate 1 Hz, depth 0.4, centre 7 ms) |
| `--compress N` | `compress` | float % | 0–100 | `0` | `Compressor` ratio = 1 + 3·(N/100) → 1:1…4:1, makeup `Gain` = 2·(N/100) dB, threshold −18 dB fixed |
| `--exciter N`  | `exciter`  | float % | 0–100 | `0` | **parallel** harmonic exciter (not in `build_chain`): highpass @ `--exciter-hz`, tanh drive = 3 + 9·(N/100), re-highpass, blend `0.6·(N/100)` wet. GENERATES top-end air from midrange on a dark source — a shelf EQ can't. Runs **after** the creative chain on the bus |
| `--exciter-hz F` | `exciter_hz` | float Hz | any | `3000` | exciter crossover: only content **above** `F` is saturated to make harmonics. Sets the default for the bus **and** per-track exciters; a `tracks[]` `exciter_hz` overrides per channel. **Dark source → keep it LOW (~2500–3000): the saturation needs midrange energy to make harmonics from. Pushing it high (~8 kHz) excites near-silence and generates nothing.** |

`0` omits the effect entirely. Applied **once** to the mixed sum (the master bus), after
per-track effects + the cut and after video sync, before loudnorm; the exciter runs last of
the five (after reverb/delay/chorus/compress). `--dry` forces all five to 0 (EQ stays on).
For an effect on a single track's channel, set the same key in that track's `tracks[]` entry
instead (independent — see below); a global knob and a per-track knob **stack** (bus + channel).

## Global level / loudness knobs

| CLI flag | config key | type | span | default | meaning |
|----------|-----------|------|------|---------|---------|
| `--saturate N`    | `saturate`     | float % | 0–100 | `0` | master **full-band saturation**: `tanh(x·drive)/tanh(drive)` (drive = `6·(N/100)` dB). Manufactures harmonic **density/glue/warmth** across the **whole** mix (every level) — unlike `--exciter` (HF only) or `--clip` (peaks only). Runs at the **head** of the bus (before compress). Bus-only; harmonic tone colour → **disabled by `--dry`** |
| `--pcompress N`   | `pcompress`    | float % | 0–100 | `0` | master **parallel (NY) compression**: a hard-crushed copy (thr −30 / ratio 6 / +6 dB makeup) blended up to `0.5·(N/100)` under the unity dry mix. Density that **keeps transient punch** (the dry peaks survive on top), unlike pushing serial `--compress` harder. Runs after the creative chain + exciter, **before** `--clip`. Bus-only; **disabled by `--dry`** |
| `--clip N`        | `clip`         | float % | 0–100 | `0` | master **soft-clipper**: `ceiling·tanh(x·drive/ceiling)` (drive = `12·(N/100)` dB pre-gain, ceiling −1 dBTP). Rounds fast transient peaks in the **waveform** so the limiter after it rides gain far less → less pump/distortion, and inter-sample overshoot is tamed. Runs **just before** `--limit`. Pair with a **lower** `--limit` for clean density. Bus-only; not disabled by `--dry` |
| `--limit N`       | `limit`        | float % | 0–100 | `0` | master brickwall limiter **drive**: pre-gain = `12·(N/100)` dB into a `Limiter` @ −1 dBTP (release 100 ms). Crushes crest factor so loudnorm can reach a **louder** `lufs` target without clipping — the density/loudness lever a compressor's makeup gain can't provide. Sample-peak (feed `--clip` ahead of it to tame true-peak); bus-only; **not** disabled by `--dry` |
| `--lufs N`        | `lufs`         | float LUFS | any; usable ≈ −24…−9 | `-14.0` | target integrated loudness (loudnorm pass); IG delivers ≈ −14 |
| `--gain N`        | `gain`         | float dB   | any (±) | `0.0` | output gain applied **after** loudnorm; may push past the −1 dBTP ceiling and clip (loud-escape hatch) |
| `--headroom-db N` | `headroom_db`  | float dBFS | ≤ 0 | `-3.0` | pre-effect peak-normalize target; rescues 32-bit-float clipping |

Internal working loudness before mixing is `WORK_LUFS = −18.0` (not user-facing; every
track is pulled here, then `balance` offsets non-primary tracks).

**Getting louder — `clip` + `limit` + `lufs` together.** loudnorm for cuts is two-pass
**linear** (shifts a static gain, hard-capped at −1 dBTP), so lowering `lufs` **alone** just
undershoots: a mix peaking at −1 dBTP can't be lifted further. `clip` + `limit` first squash
the crest so the same target lands with headroom to spare, letting you set `lufs` to −10/−9
cleanly. Prefer **`clip` doing the peak work + a lighter `limit`** over a heavy `limit` alone
— a limiter driven hard (`limit 90` ≈ 11 dB) **pumps/distorts audibly** (it sounds like
clipping even when the true peak is safe), while the soft-clipper shaves those peaks smoothly.
`clip 50` + `limit 50` + `lufs -10` is a clean musical start (LRA ≈ 3–4); push both toward
`70…100` + `lufs -9` for aggressive density (still cleaner than `limit` alone). Note:
IG/Spotify/YouTube normalize playback to ≈ −14 LUFS, so the loudness win shows most on
**non-normalized** playback (phone-local, downloads); the density/glue survives normalization.

**The full density stack — `saturate` → `pcompress` → `clip` → `limit` → `lufs`.** To make a
thin voice+piano mix sit tight against the ceiling like a commercial master, crush the crest
factor FIRST (so loudnorm can raise the average without the peaks clipping), then raise `lufs`.
`saturate` adds harmonic body across the whole mix; `pcompress` fills the quiet gaps while
keeping transient punch; `clip`/`limit` shave the peaks. Measured (hands-up, both at −9 LUFS):
`saturate 40 pcompress 30` cut crest **9.5 → 8.5 dB** and LRA **3.1 → 2.6 LU**, leaving enough
peak headroom to then reach **−7 LUFS at −1.9 dB max** (`+ clip 70 limit 60 lufs -7`) — hugging
the ceiling, 7 dB louder than a −14 master. `saturate`/`pcompress` are `--dry`-gated (they add
harmonics/glue = tone), whereas `clip`/`limit`/`lufs` are pure level and always active.

## Inter-track alignment (stage 2)

| CLI flag | config key | type | span | default | meaning |
|----------|-----------|------|------|---------|---------|
| `--no-track-align`    | `no_track_align`   | bool  | true/false | `false` | skip alignment, mix every track at sample 0 |
| `--track-offset N`    | `track_offset`     | float s | any (±) | `None` (auto) | manual offset, **2-track runs only** (+ = non-primary later); skips auto-detect |
| `--max-track-offset N`| `max_track_offset` | float s | ≥ 0 | `2.0` | if a detected offset exceeds this, warn and do **not** shift that track |

## Video sync (stage 6)

| CLI flag | config key | type | span | default | meaning |
|----------|-----------|------|------|---------|---------|
| `--offset N`    | `offset`    | float s | any (±) | `None` (auto) | manual mix-vs-camera offset (+ delays audio); skips auto-detect |
| `--no-sync`     | `no_sync`   | bool    | true/false | `false` | mux at zero offset, no detection |
| `--min-score N` | `min_score` | float   | ≥ 0 | `8.0` | warn if auto-sync confidence (standard_score) is below this |

By default the sync cross-correlates the **whole mix** against the camera audio. A `tracks[]`
entry's `sync: true` narrows that reference to one track (see per-track keys) — use it when the
camera mic captured only that track.

## Output cut + fade (stages 7–8)

| CLI flag | config key | type | span | default | meaning |
|----------|-----------|------|------|---------|---------|
| `--cut-start T` | `cut_start` | timecode | `≥ 0` | `None` | trim output start; on the camera timeline (audio-only: master timeline) |
| `--cut-end T`   | `cut_end`   | timecode | `> cut_start` | `None` | trim output end; same timeline |
| `--fade N`      | `fade`      | float s | ≥ 0 | `None` → **0.75 when cutting**, else `0` | fade-in/out at output head/tail; `0` = off |

**Timecode format** (`cut_start`/`cut_end`): plain seconds (`75`, `75.5`) or clock
`[hh:]mm:ss` (`1:15`, `01:15`, `1:02:03`; last field may be fractional; max 3 fields).
A cut or `fade > 0` forces a video re-encode; neither → `-c:v copy`.

## Processing switches

| CLI flag | config key | type | span | default | meaning |
|----------|-----------|------|------|---------|---------|
| `--eq NAME`      | `eq`           | str  | eq-preset name/path | none | **master-bus** EQ preset applied ONCE to the mixed sum (stage 6b), at the **head** of the bus chain (before compress/exciter/clip/limit) — the tonal shaper for the whole mix (e.g. an air high-shelf for height), independent of and stacking with per-track `eq`. Bypassed by `--no-eq`. On a **dark** source a shelf only lifts what's there — pair it with `--exciter` (which *generates* the highs) |
| `--no-eq`        | `no_eq`        | bool | true/false | `false` | bypass EQ everywhere — every track's per-track preset **and** the master-bus `--eq` |
| `--no-autotune`  | `no_autotune`  | bool | true/false | `false` | bypass vocal pitch-correction on every track (each `tracks[].autotune`). Corrective like EQ → **NOT** turned off by `--dry`, only this flag |
| `--dry`          | `dry`          | bool | true/false | `false` | disable all creative effects (reverb/delay/chorus/compress + saturate/pcompress/exciter); level-norm + loudnorm + **EQ** + **autotune** still applied |
| `--no-loudnorm`  | `no_loudnorm`  | bool | true/false | `false` | skip the LUFS loudness pass (keep raw mix level) |

Config booleans are **one-way**: `true` in a config sets the flag default `True` and the
CLI cannot turn it back off.

## Input / output / naming

| CLI flag | config key | type | span | default | meaning |
|----------|-----------|------|------|---------|---------|
| `song_dir` (positional) | — (never in config) | path | — | — | folder with ≤1 video + ≥2 `.wav`s; optional if a config names all tracks |
| `--video PATH`  | — (excluded) | path | — | discovery | video to sync+mux (overrides discovery) |
| `--no-video`    | — (excluded) | bool | true/false | `false` | force audio-only `.wav` output even if a video is present |
| `-o`, `--out PATH` | — (excluded) | path | — | auto | exact output path; **may overwrite** (auto-named path never does) |
| `--name BASE`   | `name` (top-level) | str | — | folder / primary-track stem | output basename `<BASE>_master[_<suffix>]`; `-o` still wins |
| `--suffix MODE` | `suffix` | enum | `config` \| `sgpt` \| `none` | `config` | how the auto-name suffix is built: deterministic slug / `sgpt` LLM name / none |
| `--config NAME` | — (excluded) | path/name | — | `<song_dir>/autoproc.json` if present | processing-config JSON (bare name → `configs/<NAME>.cfg.json`) |
| `--keep-temp`   | — (excluded) | bool | true/false | `false` | keep the intermediate wavs (inside `song_dir`) |

Config-**excluded** keys (rejected as typos): `song_dir`, `video`, `out`, `no_video`,
`keep_temp`, `config`. Track file paths live in `tracks[].name`, never as a top-level key.

## Per-track keys (`tracks[]` entries)

Each `tracks[]` object; all keys optional. `_`-prefixed keys are ignored (annotations).
Unknown keys → error.

| key | type | span | default | meaning |
|-----|------|------|---------|---------|
| `name`      | str  | — | positional bind | a `.wav` path, or a basename matched among discovered wavs (`.wav` appended if extensionless). Resolution order: absolute → discovered basename → relative to `song_dir` → relative to config dir |
| `primary`   | bool | true/false | first bound track | marks the alignment + loudness reference; **exactly one** across all tracks (>1 → error) |
| `sync`      | bool | true/false | `false` (whole mix) | use **this track alone** as the video-sync reference (stage 6) instead of the mixed sum — for when the camera mic caught only this track. At most one (>1 → error); no effect without a video |
| `balance`   | float % | `> 0` | `100` | loudness as a percent of the **primary's** loudness; `10·log2(balance/100)` dB offset. **Not allowed on the primary** (→ error) |
| `reverb`    | float % | 0–100 | `0` | this track's channel reverb (independent of the global bus `--reverb`; absent → 0, no inheritance) |
| `delay`     | float % | 0–100 | `0` | this track's channel delay (independent of the global bus `--delay`) |
| `chorus`    | float % | 0–100 | `0` | this track's channel chorus (independent of the global bus `--chorus`) |
| `compress`  | float % | 0–100 | `0` | this track's channel compression (independent of the global bus `--compress`) |
| `exciter`   | float % | 0–100 | `0` | this track's channel harmonic exciter (parallel HF saturation; independent of the global bus `--exciter`, absent → 0). `--dry` disables it |
| `exciter_hz`| float Hz | any | `--exciter-hz` (3000) | this track's exciter crossover, overriding the global `--exciter-hz` for this channel only. Keep LOW (~2500–3000) on a dark source — high crossovers excite near-silence and make no harmonics |
| `eq`        | str  | — | none | an `eq-presets/` name (`guitar-lead` → `eq-presets/guitar-lead.eq.json`) or a path; bypassed by `--no-eq` |
| `autotune`  | object | `{key, scale, strength?, speed?}` | none | slight vocal pitch-correction on this track (stage 2 **head**, before EQ/FX). **Presence of the key turns it on** — there is no amount-of-0 bypass (identity resynthesis is not transparent, so an absent knob skips PSOLA entirely). Corrective like EQ → **NOT** disabled by `--dry`; bypassed globally by `--no-autotune` |

`balance = 100` → same loudness as primary; `50` → −10 dB; `200` → +10 dB. A track's `eq`
runs **before** the LUFS-match, so EQ boosts/cuts never disturb its `balance`.

### `autotune` object

| field | type | span | default | meaning |
|-------|------|------|---------|---------|
| `key`      | str (note) | `C, C#, Db, … B` | **required** | tonic of the scale to snap toward (case-insensitive; `#`/`b` both accepted) |
| `scale`    | str | `major`, `minor`, `harmonic_minor`, `major_pentatonic`, `minor_pentatonic`, `chromatic` | **required** | allowed pitch classes; each voiced note is pulled to the nearest in-scale note |
| `strength` | float | 0–1 | `0.5` | **primary lever** — fraction each note is pulled to pitch. `0.2` = subtle (natural, keeps the human wobble), `1.0` = full snap (hard/robotic). For a real vocal, keep low |
| `speed`    | float | 0–1 | `1.0` | retune glide. `1.0` = instant snap to the corrected note; lower = the pitch **slides** in over the note (`0.7` = gentle glide). Resets across unvoiced gaps |

How it works: `librosa.pyin` tracks F0 over the C2–C6 vocal range → each voiced frame snaps
to the nearest allowed pitch class → blended toward that by `strength` → PSOLA
(praat-parselmouth) resynthesizes the shifted pitch. Length-pinned to the input, so a
head-aligned track stays aligned. Runs **before** the LUFS-match, so any level change from
resynthesis is auto-absorbed and can't disturb `balance`. Mono is processed directly; stereo
per channel. Example: `"autotune": {"key": "A", "scale": "minor", "strength": 0.2, "speed": 0.7}`
— subtle A-minor correction with a gentle glide (the hands-up vocal setting).

## EQ preset band schema (`eq-presets/*.eq.json`)

`{"bands": [ {…}, … ]}`. Each band branches on `type`:

| `type` | required | optional | notes |
|--------|----------|----------|-------|
| `highpass` | `freq_hz` | — | first-order; `cutoff_frequency_hz` only — passing `gain_db`/`q` errors |
| `lowpass`  | `freq_hz` | — | first-order; cutoff only |
| `low_shelf`  | `freq_hz` | `gain_db` (dB, ±), `q` (default 0.707) | `gain_db == 0` → band skipped (inert) |
| `high_shelf` | `freq_hz` | `gain_db`, `q` | as above |
| `peak`       | `freq_hz` | `gain_db`, `q` | bell; as above |

`freq_hz` is any audio-band frequency (Hz); `q` default `0.707`. A template with all
`gain_db: 0` shelves/peaks is fully inert. EQ is **tonal, not creative** — `--dry` leaves
it on; only `--no-eq` bypasses it.
