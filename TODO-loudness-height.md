# TODO — density / height / loudness improvements

Investigation of what the current mastering chain is missing for **density**,
**height** (top-end air), and **loudness**. Findings ranked by leverage. Each item
is a discrete change; the config-only tuning at the end sits on top of the code work.

## Measured baseline (2026-07-21)

Latest render `hands-up_master_com25-lim90-t1rev8-t1com30-t1eq-lav2-sol-2.wav`
(`compress 25` / `limit 90` / `lufs -10`), measured with
`ffmpeg -af loudnorm=print_format=summary`:

| metric | value | reading |
|--------|-------|---------|
| Input Integrated | **−10.0 LUFS** | hits the `lufs -10` target exactly |
| Input True Peak  | **−2.3 dBTP**  | **1.3 dB UNDER** the −1 ceiling — free loudness on the table |
| Input LRA        | **3.3 LU**     | already heavily compressed (little dynamic range left) |

Takeaway: the limiter+loudnorm chain is *not* clipping and *not* undershooting the
integrated target — but it leaves **1.3 dB of true-peak headroom unused**, so a
louder target is reachable cleanly, and the remaining wins are **tone/height**
(where the thinness lives), not raw gain.

---

## 1. Master-bus EQ — the missing "height" lever  [DONE — but source-limited]

**Shipped:** global `--eq` / config `eq` string key → `bus-air` preset (high-shelf
10 kHz +2.5, peak 14 kHz +1.5), applied at the head of the bus chain (stage 6b),
honors `--no-eq`. FFT-verified lift: air +1.7 dB, top +3.1 dB.

**BUT (measured):** the mix holds only **0.01% of energy in the air band** (dark lav,
no captured HF). The shelf lifts near-silence → audibly marginal. Confirms **#2
(exciter crossover) is the actual height lever** — only the exciter GENERATES the
missing harmonics; keep bus EQ to lift them once they exist. Original writeup below.

---

### (original) Master-bus EQ — the missing "height" lever  [HIGH]

**Problem:** `eq` is a **per-track** key only (`tracks[].eq` → `load_eq_preset`).
There is **no way to shelf the mixed sum.** Air/height (8–16 kHz) on the whole mix
cannot be lifted after the mix — you can only EQ vocals and piano separately, each
before the LUFS-match. No global tonal shaping of the bus.

**Fix:** add a global `--eq` / config `eq` that loads an `eq-presets/` preset and
runs it on the bus at stage 6b (alongside the other master-bus FX). This is the
single biggest missing tool for "height" — one high-shelf on the sum lifts air
across everything at once.

**Touches:** `cli.py` (arg + stage 6b application, before/after the creative
chain — decide order vs exciter), `config.py` (`eq` as a global string key, add to
a new string-key set), `naming.py` (slug token, e.g. `buseq-<name>`), `PARAMETERS.md`.

**Open decision:** bus EQ before or after the bus exciter? Recommend **EQ first,
then exciter** (excite the already-shaped top), matching the per-track order.

---

## 2. Exciter crossover exposed — but LOW is right for a dark source  [DONE — insight flipped]

**Shipped:** global `--exciter-hz` (default 3000) + per-track `exciter_hz`, threaded
into `apply_exciter(hp_hz=...)` for both bus and channel.

**Insight flipped by measurement.** The plan guessed "push crossover HIGH (~8 kHz)
for air." **Wrong for a dark source.** Clean A/B (no-eq, exciter 80):
- @8000 Hz: air +0.3 dB (nothing — no signal up there to saturate)
- @2500 Hz: **presence +3.9, air +4.8, top +5.4 dB**

The exciter makes harmonics from whatever passes its highpass; a dark lav has energy
only in the **himid (~2–5 kHz)**, whose harmonics land up in presence/air. So keep the
crossover **LOW (~2500–3000)** — that's where the material is. High crossover excites
near-silence. The knob still matters (tune per source); the default 3000 is right here.
Original (wrong-direction) writeup below.

---

### (original) Exciter is fixed at 3 kHz — makes presence, not air  [HIGH]

**Problem:** `apply_exciter(..., hp_hz=3000.0)` highpasses @ 3 kHz before
saturating. The generated harmonics start at 3 kHz — that is **presence** (3–8 kHz),
not **air** (8–16 kHz). For a genuinely dark lav source you want a *second*, higher
crossover to manufacture true top-octave air without harshening the presence region.

**Fix options:**
- (a) Expose `hp_hz` as a knob (per-track + global), so a high setting (~8 kHz)
  targets air specifically.
- (b) Two-band exciter: a presence band (~3 kHz) and an air band (~8–10 kHz) with
  independent amounts.

Recommend **(a)** first (small, composable); revisit (b) if one band can't do both.

**Touches:** `dsp.py` (`apply_exciter` already takes `hp_hz`; thread it from a
knob), `cli.py`, `config.py`, `naming.py`, `PARAMETERS.md`.

---

## 3. Soft-clipper before the limiter — density without pump  [DONE]

**Shipped:** `apply_softclip` (tanh `ceiling·tanh(x·drive/ceiling)`, drive `12·(N/100)` dB)
+ global `--clip` / config `clip`, running in stage 6b **just before** `apply_limiter`.
Rounds transient peaks in the waveform so the limiter rides gain far less. **Hypothesis**
(not yet ear-confirmed): the `limit 90` = 10.8 dB drive is what the user heard as "clips"
(the `-3` render measured −1.3 dBTP — no digital overflow, so the artifact is limiter
pump/distortion, not sample clipping). `clip 50 + limit 50` replaces `limit 90` in the
config as the candidate fix; measures −14 LUFS / −6.8 dBTP (peak-safe — but that does NOT
prove the audible artifact is gone; only a listening test can). A/B set rendered to
`songs/hands-up-audition/` for the user to adjudicate. Also tames inter-sample peaks
(partial #4b). Original writeup below.

---

### (original) Soft-clipper before the limiter — density without pump  [MED]

**Problem:** `limit 90` = 10.8 dB pre-gain straight into pedalboard `Limiter`.
A limiter alone at that drive **pumps** (audible level breathing on transients).
The standard loudness recipe is **soft-clip transient peaks first, then limit** —
the clipper shaves the fast peaks (inaudible on short transients), so the limiter
does far less gain-riding → more density, less pump.

**Fix:** add a `--clip N` bus stage (tanh/cubic soft-clip at a ceiling) ahead of
`apply_limiter` in stage 6b. Percent → clip drive.

**Touches:** `dsp.py` (new `apply_softclip`), `cli.py` (stage 6b, before limiter),
`config.py` (`clip` num key), `naming.py`, `PARAMETERS.md`.

**Note:** overlaps with #4 — a soft-clipper is also the cleanest way to tame
inter-sample peaks. Consider building #3 and #4 together.

---

## 4. True-peak headroom is unused — reach a louder target  [MED]

**Problem (measured):** loudnorm's linear two-pass caps at `TP=-1.0`, but the
current render lands at **−2.3 dBTP** — 1.3 dB of ceiling is never used. The
integrated target (`-10`) is the binding constraint, not the peak. Pedalboard
`Limiter` is **sample-peak**, not true-peak, so it holds sample peaks at −1 while
true peaks sit lower/higher unpredictably; loudnorm then makes the mix quieter than
it could be.

**Fix:** two independent levers —
- (a) **Cheap:** just push `lufs` to −9 (headroom measured to exist). Config-only,
  no code. Verify TP stays ≤ −1 after.
- (b) **Proper:** make `apply_limiter` true-peak aware (oversample, or feed a
  soft-clipper #3 to kill inter-sample peaks) so the −1 dBTP ceiling is actually
  filled and the integrated target can rise safely.

Recommend **(a) immediately** (free 1.3 dB is sitting there), **(b)** as part of #3.

**DONE (4a):** hands-up `lufs -9`. Remeasured: **−9.0 LUFS, TP −1.3 dBTP** (safe,
under −1). +1 dB louder, no clipping. (4b still open — build with #3.)

---

## 5. Config drift — hands-up/autoproc.json vs its own `_comment`  [DONE 2026-07-21]

**Resolved.** Audition verdict: **variant C won** (clip50 + limit50 + exciter50, bus-air,
lufs -14). This confirms the clip/limit fix killed the "clips" artifact (C is built on the
new chain, not old limit90) AND the user wants the exciter's height. Config updated to
match C (`exciter: 50` added back — now ear-confirmed, not a blind change) and the stale
`_comment` rewritten to describe the actual chain + the audition decision. Reproduced:
render measures −14.0 LUFS / −6.8 dBTP / 3.1 LU, matching C exactly.

**Update (after #6/#7 landed):** config progressed past C. A density-push audition (E/F/G)
followed, and **variant G won** — `pcompress 30 + clip 70 + limit 60 + lufs -7`, **no
saturation** (G was A/B'd vs F-with-saturation; sat not needed here). Config now:
`compress 25, pcompress 30, clip 70, limit 60, exciter 50, eq bus-air, lufs -7`.
Reproduced from config alone: **−7.0 LUFS / −1.0 dBTP / max −1.1 dB / LRA 2.7** — hugs the
−1 ceiling. Loudness win is phone-local/download; IG normalizes to ~−14 so the durable
gain is the density/glue.

De-esser gate (#9): exciter50 still on AND now hard limiting (clip70/limit60) — watch for
sibilance harshness. Not reported spitty yet, so #9 stays unbuilt unless the user flags it.

---

### (original) Config drift — hands-up/autoproc.json vs its own `_comment`  [LOW]

**Problem:** `songs/hands-up/autoproc.json` `_comment` claims the base is
"sex-on-fire monitoring setup (bus compress50/reverb12/exciter40/gain1.5)" but the
actual keys are `compress 25` / `limit 90` / `lufs -10` — **no bus reverb, no bus
exciter, no gain**. The **global exciter (a height lever) is currently unused.**
`limit` was also raised 50 → 90 since the comment was written.

**Fix:** after the code work lands, retune hands-up deliberately and rewrite the
`_comment` to match. Candidate direction (validate by ear + FFT):
- `lufs -9` (claim the free 1.3 dB — item 4a)
- global bus `eq` = a gentle air high-shelf (item 1)
- global `exciter` ~20–30 targeting ~8 kHz once #2 lands (real air)
- reconsider `limit 90` → ~60–70 once a soft-clipper (#3) shares the load
- keep `compress 25` bus glue

**Touches:** `songs/hands-up/autoproc.json` only. Do last, on top of new levers.

---

## 6. Full-band bus saturation — density/glue, not just HF  [DONE 2026-07-21]

**Shipped:** `apply_saturate` (`tanh(x·drive)/tanh(drive)`, drive 0..6 dB) + global
`--saturate` / config `saturate`, at the HEAD of stage 6b (before the EQ/compress
chain). Full-band harmonic density — every level, not just peaks (`clip`) or highs
(`exciter`). Gated by `--dry` (harmonic tone colour, like the exciter). Slug token
`sat<N>`. Measured with #7 below.

---

### (original) Full-band bus saturation — density/glue, not just HF

**Problem:** the only harmonic generator in the chain is the exciter, and it only
saturates **above** its crossover (himid up). The lows/mids get no harmonic
enrichment — no tape/console-style "thickness" or "glue" across the whole mix. The
`clip` soft-clipper is a hard-knee peak shaver, not a full-range warmth tool.

**Fix:** add a `--saturate N` bus knob — gentle tanh (or arctangent) saturation at
**low drive**, run on the **whole** bus **before** the compressor (stage 6b, ahead of
`build_chain`). Percent → drive. Distinct from `clip` (which sits after the creative
chain, right before the limiter, as a peak-shaver): saturation is a tone/density
generator, clip is a peak tool. **Biggest untapped density lever.**

**Touches:** `dsp.py` (new `apply_saturate`, or generalize `apply_softclip` with a
lower default ceiling + no-ceiling mode), `cli.py` (stage 6b, before creative chain),
`config.py` (`saturate` num key), `naming.py` (slug token), `PARAMETERS.md`.

**Decision:** keep separate from `clip`, or one knob with two placements? Recommend
**separate** — they do different jobs at different points in the chain.

---

## 7. Parallel (New York) bus compression — dense but punchy  [DONE 2026-07-21]

**Shipped:** `apply_parallel_compress` (crushed copy — Compressor thr −30 / ratio 6 /
+6 dB makeup — blended up to 0.5·wet under unity dry) + global `--pcompress` / config
`pcompress`, in stage 6b AFTER the creative chain + exciter, BEFORE clip. Density that
keeps transient punch. Gated by `--dry`. Slug token `pco<N>`.

**Measured (6 + 7 together, hands-up, vs plain, both loudnorm'd to −9 LUFS):**
- `--saturate 40 --pcompress 30`: crest **9.5 → 8.5 dB**, LRA **3.1 → 2.6 LU** — denser,
  more consistent, and peaks sit LOWER (−2.9 vs −1.9 dBTP) so there's headroom to push
  louder.
- Cashing that headroom (`saturate 40 pcompress 30 clip 70 limit 60 lufs -7`): lands
  **−7.0 LUFS / −1.7 dBTP / max −1.9 dB** — hugs the −1 ceiling like a commercial master,
  7 dB louder than the shipped −14 config, still peak-safe. Rendered as audition
  `F_pushed-lufs7.wav`; density-only version is `E_sat40-pc30.wav`.

**Ear-confirm pending:** the numbers are clean; the user must A/B E/F for distortion +
whether the density/loudness push sounds good before it goes in the config.

---

### (original) Parallel (New York) bus compression — dense but punchy

**Problem:** bus `compress` is **serial** — it squashes transients to build density,
which costs punch (that's the LRA-3.3 flatness in the baseline). No way to get
density **and** keep transient life.

**Fix:** add a `--pcompress N` bus knob — crush a **copy** of the mix hard (high ratio,
low threshold), blend it **under** the dry mix at a mix percentage (~20–40%). Density
rises, dry transients survive on top. Runs in stage 6b. Percent → blend amount (fixed
aggressive ratio internally, or expose separately later).

**Touches:** `dsp.py` (new `apply_parallel_compress` — pedalboard Compressor on a copy,
weighted sum with dry), `cli.py` (stage 6b), `config.py` (`pcompress` num key),
`naming.py`, `PARAMETERS.md`.

**Note:** overlaps conceptually with serial `compress`; document that they stack
(serial glue + parallel density) and are independent knobs.

---

## 8. Stereo width — perceived size, mono-safe  [NEW, not started]

**Problem:** both lavs are mono → the mix is effectively **dual-mono**, zero stereo
width. Nothing feels "big"/wide. But the target is Instagram, often played on a
**mono** phone speaker — any width trick MUST mono-sum cleanly (no hollowing/phase
cancellation).

**Fix (mono-safe only):** a Mid/Side widener — boost the Side signal's level (and/or a
high-shelf on Side only) so width lives in the highs where it's safe, leaving Mid
(the mono sum) untouched. `--width N` bus knob, stage 6b. **Avoid** Haas/delay-based
widening (cancels in mono). Cheapest zero-code stand-in: a touch more per-track/bus
stereo **reverb** (the tail is the width) — try that first before building the M/S tool.

**Touches:** `dsp.py` (new `apply_width` — L/R → M/S, scale S, back to L/R; verify the
mono sum M is bit-unchanged), `cli.py` (stage 6b), `config.py` (`width` num key),
`naming.py`, `PARAMETERS.md`.

**Test:** always check the **mono fold-down** (sum L+R) after — that's what IG plays.

---

## 9. De-esser — only if the exciter makes sibilance harsh  [NEW, conditional]

**Problem:** the exciter saturates everything above its crossover, **including
sibilance** ("s"/"t"/"sh"). On a vocal that can turn into harsh, spitty highs. There
is **no de-esser** anywhere in the chain to tame it.

**Fix:** a narrow-band dynamic cut in the ~5–8 kHz sibilance region — either a
per-track `deess` knob (vocals only, in stage 3) or a bus `--deess`. Detect energy in
band, duck it when it spikes.

**Gate:** only build this **if** audition variant **C (exciter on)** wins the listen
AND sounds spitty. If C loses, or C is clean, skip — don't add a tool for a problem
that isn't there.

**Touches:** `dsp.py` (new `apply_deess`), `cli.py` (per-track stage 3 or bus 6b),
`config.py`, `naming.py`, `PARAMETERS.md`.

---

## Suggested order

**Done (code):** items 1, 2, 3 shipped; 4a shipped-then-reverted by ear.

**Blocking gate:** user auditions `songs/hands-up-audition/` A/B/C/D and picks a
direction. Everything below keys off that verdict (esp. #5 retune and #9 de-esser gate).

Order once the audition verdict is in:
1. **low-end high-pass** in `bus-air` (item under #4b discussion; free, config-only, do first).
2. **6** — full-band bus saturation (biggest untapped density lever).
3. **7** — parallel bus compression (density + punch).
4. **8** — stereo width, M/S mono-safe (start with the reverb stand-in).
5. **5** — retune hands-up config + fix its stale `_comment` on top of the new levers.
6. **4b** — true-peak-aware limiter oversampling (smallest audible payoff, do last).
7. **9** — de-esser **only if** audition C wins and sounds spitty.

## Constraints (from CLAUDE.md — don't violate)

- Test-run with `--no-video` (audio-only, fast) unless the change touches video sync/cut/fade/mux.
- Measure HF with **FFT band sums** (numpy rfft, hann), **never** biquad `highpass,lowpass` bands (skirts bleed).
- Write scratch renders **outside** `song_dir` (else discovered as input tracks).
- **Do NOT edit** the shared `lav2-solo-vocal.eq.json` (sex-on-fire uses it) — make a variant.
- Bus FX stay at stage 6b (after video sync, before loudnorm) — never fold globals into the per-track chain.
